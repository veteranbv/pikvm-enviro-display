"""
Shared core client for PiKVM Pico W displays (MicroPython >= 1.25).

Provides:
- WiFi connection with automatic reconnect
- NTP clock synchronization (required for TLS certificate validity checks)
- Verified HTTPS client (ssl.SSLContext + DER CA bundle, zero socket leaks)
- PiKVM /api/switch polling and port/LED control (auto-detects port count)
- Optional remote config JSON pull with local flash cache
- Optional SHA-256 verified pull-based OTA with atomic staging and rollback
- Optional Uptime Kuma (or generic HTTPS) push heartbeat
"""

import errno
import gc
import hashlib
import json
import machine
import network
import ntptime
import os
import select
import socket
import ssl
import time
import ubinascii

import boot

REMOTE_CONFIG_CACHE = "remote_config.json"
DEFAULT_NTP_SERVERS = ("time.cloudflare.com", "time.google.com", "pool.ntp.org")
NTP_INTERVAL_MS = 43200000
NTP_RETRY_MS = 600000
CONNECT_TIMEOUT_MS = 5000
RESPONSE_TIMEOUT_MS = 8000
MAX_HEADER_BYTES = 8192
WIFI_BACKOFF_MIN_MS = 2000
WIFI_BACKOFF_MAX_MS = 30000
WIFI_RECONNECT_AFTER_FAILURES = 10
WIFI_STALE_BACKOFF_MIN_MS = 30000
WIFI_STALE_BACKOFF_MAX_MS = 300000
OTA_MAX_ATTEMPTS = 3


def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def _write(path, text):
    with open(path, "w") as f:
        f.write(text)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _feed(wdt_cb):
    if wdt_cb is not None:
        wdt_cb()


def _wait(sock, event):
    poller = select.poll()
    poller.register(sock, event)
    return poller.poll(250)


def _parse_url(url):
    """Parse http(s)://host[:port]/path into (scheme, host, port, path)."""
    if not isinstance(url, str) or "\r" in url or "\n" in url:
        raise ValueError("Invalid URL")
    if url.startswith("https://"):
        scheme = "https"
        rest = url[8:]
        default_port = 443
    elif url.startswith("http://"):
        scheme = "http"
        rest = url[7:]
        default_port = 80
    else:
        raise ValueError("Unsupported URL scheme: " + url)

    slash = rest.find("/")
    if slash == -1:
        hostport = rest
        path = "/"
    else:
        hostport = rest[:slash]
        path = rest[slash:]

    colon = hostport.find(":")
    if colon != -1:
        host = hostport[:colon]
        port = int(hostport[colon + 1:])
    else:
        host = hostport
        port = default_port

    if not host or " " in host or "/" in host or not (1 <= port <= 65535):
        raise ValueError("Invalid host or port in URL: " + url)

    return scheme, host, port, path


def _has_auth_header(headers):
    if not headers:
        return False
    for k in headers:
        if str(k).lower() == "authorization":
            return True
    return False


def _parse_response_headers(header_bytes):
    """Parse HTTP response status and optional Content-Length. Raises ValueError if malformed."""
    lines = header_bytes.split(b"\r\n")
    if not lines:
        raise ValueError("Empty HTTP response")
    parts = lines[0].split(b" ")
    if (
        len(parts) < 2
        or not parts[0].startswith(b"HTTP/")
        or len(parts[1]) != 3
        or any(b < 48 or b > 57 for b in parts[1])
    ):
        raise ValueError("Malformed HTTP status line")
    status = int(parts[1].decode("utf-8"))
    content_length = None
    for line in lines[1:]:
        colon = line.find(b":")
        if colon == -1:
            continue
        if line[:colon].strip().lower() == b"content-length":
            raw_val = line[colon + 1:].strip()
            if not raw_val or any(b < 48 or b > 57 for b in raw_val):
                raise ValueError("Invalid Content-Length")
            val = int(raw_val.decode("utf-8"))
            if content_length is not None and content_length != val:
                raise ValueError("Conflicting Content-Length")
            content_length = val
    return status, content_length


def _url_encode_value(value):
    """Minimal percent-encoder for query parameter values."""
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"
    out = []
    for ch in str(value):
        if ch in safe:
            out.append(ch)
        else:
            for b in ch.encode("utf-8"):
                out.append("%%%02X" % b)
    return "".join(out)


def _load_ssl_context(verify, ca_file):
    """Build an SSLContext. Fail closed unless verify is explicitly False."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if verify is False:
        if hasattr(ctx, "check_hostname"):
            ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if not ca_file or not _exists(ca_file):
        raise OSError("TLS verification enabled but CA file missing: " + str(ca_file))
    with open(ca_file, "rb") as f:
        ca_der = f.read()
    if not ca_der:
        raise OSError("TLS verification enabled but CA file empty: " + str(ca_file))
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cadata=ca_der)
    return ctx


class PiKVMClient:
    """Manages WiFi, NTP, verified TLS, PiKVM API, remote config, OTA, and heartbeats."""

    def __init__(self, config, version, wdt_cb=None):
        self.config = config
        self.version = version
        self.wdt_cb = wdt_cb
        try:
            self.wlan = network.WLAN(network.STA_IF)
        except OSError as e:
            print("[WIFI] Init error:", e)
            self.wlan = None
        self.next_ntp_ms = None
        self.next_wifi_ms = None
        self.wifi_backoff_ms = 0
        self.consecutive_net_failures = 0
        self.next_stale_reconnect_ms = None
        self.stale_reconnect_backoff_ms = 0
        self.total_ports = getattr(config, "TOTAL_PORTS", 8)
        self.server_ips = self._normalize_server_ips(getattr(config, "SERVER_IPS", {}))
        self.poll_interval_ms = getattr(config, "POLL_INTERVAL_MS", 2000)
        self._load_cached_remote_config()

    @staticmethod
    def _normalize_server_ips(raw):
        out = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                try:
                    out[int(k)] = str(v)
                except (ValueError, TypeError):
                    pass
        return out

    def _load_cached_remote_config(self):
        if not getattr(self.config, "REMOTE_CONFIG_URL", None) or not _exists(REMOTE_CONFIG_CACHE):
            return
        try:
            with open(REMOTE_CONFIG_CACHE, "r") as f:
                data = json.load(f)
            self._apply_remote_config(data)
            print("[CFG] Loaded cached remote config")
        except Exception as e:
            print("[CFG] Cache load error:", e)

    def _apply_remote_config(self, data):
        if not isinstance(data, dict):
            return
        if "server_ips" in data and isinstance(data["server_ips"], dict):
            self.server_ips = self._normalize_server_ips(data["server_ips"])
        if "poll_interval_ms" in data:
            try:
                val = int(data["poll_interval_ms"])
                if 500 <= val <= 60000:
                    self.poll_interval_ms = val
            except (ValueError, TypeError):
                pass

    # --- WiFi & NTP ---

    def _schedule_wifi_retry(self):
        self.wifi_backoff_ms = min(
            WIFI_BACKOFF_MAX_MS,
            self.wifi_backoff_ms * 2 if self.wifi_backoff_ms else WIFI_BACKOFF_MIN_MS,
        )
        self.next_wifi_ms = time.ticks_add(time.ticks_ms(), self.wifi_backoff_ms)

    def ensure_wifi(self, max_attempts=20, reconnect=False):
        """Ensure WiFi is connected, reconnecting with backoff if dropped."""
        _feed(self.wdt_cb)
        try:
            if self.wlan is None:
                self.wlan = network.WLAN(network.STA_IF)
            if not reconnect and self.wlan.isconnected():
                self.next_wifi_ms = None
                self.wifi_backoff_ms = 0
                return True
        except OSError as e:
            print("[WIFI] Status error:", e)
            self._schedule_wifi_retry()
            return False

        now = time.ticks_ms()
        if not reconnect and self.next_wifi_ms is not None and time.ticks_diff(self.next_wifi_ms, now) > 0:
            return False

        try:
            hostname = getattr(self.config, "HOSTNAME", None)
            if hostname:
                try:
                    network.hostname(hostname)
                except (ValueError, OSError):
                    pass

            self.wlan.active(True)
            try:
                self.wlan.disconnect()
            except Exception:
                pass
            static_ip = getattr(self.config, "STATIC_IP", None)
            gateway = getattr(self.config, "GATEWAY", None)
            dns = getattr(self.config, "DNS", gateway)
            if static_ip and gateway and dns:
                # Set before connecting: isconnected() stays False until the board has an address.
                self.wlan.ifconfig((static_ip, getattr(self.config, "SUBNET", "255.255.255.0"), gateway, dns))
            self.wlan.connect(self.config.WIFI_SSID, self.config.WIFI_PASSWORD)

            for _ in range(max_attempts):
                _feed(self.wdt_cb)
                if self.wlan.isconnected():
                    self.next_wifi_ms = None
                    self.wifi_backoff_ms = 0
                    print("[WIFI] Connected:", self.wlan.ifconfig())
                    return True
                time.sleep_ms(500)
        except OSError as e:
            print("[WIFI] Connection error:", e)
            self._schedule_wifi_retry()
            return False

        print("[WIFI] Connection failed")
        self._schedule_wifi_retry()
        return False

    def sync_ntp(self, force=False):
        """Sync RTC via NTP so TLS certificate validity dates verify accurately."""
        now = time.ticks_ms()
        if not force and self.next_ntp_ms is not None and time.ticks_diff(self.next_ntp_ms, now) > 0:
            return time.gmtime()[0] >= 2025

        servers = getattr(self.config, "NTP_SERVERS", DEFAULT_NTP_SERVERS)
        for host in servers:
            _feed(self.wdt_cb)
            try:
                ntptime.host = host
                ntptime.timeout = 4
                ntptime.settime()
                if time.gmtime()[0] >= 2025:
                    self.next_ntp_ms = time.ticks_add(time.ticks_ms(), NTP_INTERVAL_MS)
                    print("[NTP] Synced via", host, time.gmtime()[:6])
                    return True
            except Exception as e:
                print("[NTP] Failed", host, ":", e)
        self.next_ntp_ms = time.ticks_add(time.ticks_ms(), NTP_RETRY_MS)
        return time.gmtime()[0] >= 2025

    # --- Low-level HTTPS ---

    def _connect(self, sock, addr):
        """Connect within CONNECT_TIMEOUT_MS. A blocking connect to a silent host outlasts the watchdog."""
        sock.setblocking(False)
        try:
            sock.connect(addr)
        except OSError as e:
            if e.errno != errno.EINPROGRESS:
                raise
            start = time.ticks_ms()
            events = None
            while not events:
                if time.ticks_diff(time.ticks_ms(), start) >= CONNECT_TIMEOUT_MS:
                    raise OSError(errno.ETIMEDOUT)
                _feed(self.wdt_cb)
                events = _wait(sock, select.POLLOUT)
            if events[0][1] != select.POLLOUT:
                raise OSError(errno.ECONNREFUSED)

    def _send(self, sock, data):
        """Write all data. On a TLS socket the first write does the handshake."""
        start = time.ticks_ms()
        while data:
            _feed(self.wdt_cb)
            sent = sock.write(data)
            if sent:
                data = data[sent:]
            elif time.ticks_diff(time.ticks_ms(), start) >= RESPONSE_TIMEOUT_MS:
                raise OSError(errno.ETIMEDOUT)
            else:
                _wait(sock, select.POLLOUT)

    def _open_socket(self, scheme, host, port, verify, ca_file, request):
        """Connect and send the request. The socket never blocks, so a silent server cannot outlast the watchdog."""
        gc.collect()
        _feed(self.wdt_cb)
        addr = socket.getaddrinfo(host, port)[0][-1]
        sock = raw_sock = socket.socket()
        try:
            self._connect(raw_sock, addr)
            _feed(self.wdt_cb)
            if scheme == "https":
                ctx = _load_ssl_context(verify, ca_file)
                sock = ctx.wrap_socket(raw_sock, server_hostname=host, do_handshake_on_connect=False)
            self._send(sock, request)
            return sock
        except Exception:
            # After a failed handshake the TLS socket no longer closes the one below it.
            for opened in (sock, raw_sock):
                try:
                    opened.close()
                except Exception:
                    pass
            gc.collect()
            raise

    def _read(self, sock, size):
        """Read size bytes, fewer only at the end. A blocking read of a silent server outlasts the watchdog."""
        data = b""
        start = time.ticks_ms()
        while len(data) < size:
            _feed(self.wdt_cb)
            chunk = sock.read(size - len(data))
            if chunk:
                data += chunk
            elif chunk is not None:
                break
            elif time.ticks_diff(time.ticks_ms(), start) >= RESPONSE_TIMEOUT_MS:
                raise OSError(errno.ETIMEDOUT)
            else:
                _wait(sock, select.POLLIN)
        return data

    def _read_headers(self, sock):
        """Read HTTP response headers up to MAX_HEADER_BYTES. Returns (status, content_length, body_start)."""
        buf = b""
        start = time.ticks_ms()
        while True:
            sep = buf.find(b"\r\n\r\n")
            if sep != -1:
                status, content_length = _parse_response_headers(buf[:sep])
                return status, content_length, buf[sep + 4:]
            if len(buf) >= MAX_HEADER_BYTES:
                raise ValueError("HTTP headers too large")
            if time.ticks_diff(time.ticks_ms(), start) >= RESPONSE_TIMEOUT_MS:
                raise OSError(errno.ETIMEDOUT)
            _feed(self.wdt_cb)
            chunk = sock.read(min(512, MAX_HEADER_BYTES - len(buf)))
            if chunk:
                buf += chunk
            elif chunk is not None:
                raise EOFError("Connection closed before headers")
            else:
                _wait(sock, select.POLLIN)

    def _read_body(self, sock, content_length, body_start, on_chunk):
        """Stream HTTP body chunks to on_chunk(), bounded by Content-Length when present."""
        if content_length is not None:
            if len(body_start) > content_length:
                body_start = body_start[:content_length]
            if body_start:
                on_chunk(body_start)
            remaining = content_length - len(body_start)
            while remaining > 0:
                want = min(1024, remaining)
                chunk = self._read(sock, want)
                if len(chunk) < want:
                    raise EOFError("Truncated HTTP body")
                if len(chunk) > want:
                    chunk = chunk[:want]
                on_chunk(chunk)
                remaining -= len(chunk)
            return

        if body_start:
            on_chunk(body_start)
        while True:
            chunk = self._read(sock, 1024)
            if not chunk:
                break
            on_chunk(chunk)

    def http_request(self, method, url, headers=None, verify=True, ca_file=None):
        """Perform an HTTP/1.0 request. Returns (status_code, body_bytes) or (None, None)."""
        sock = None
        host = url
        path = ""
        try:
            scheme, host, port, path = _parse_url(url)
            if _has_auth_header(headers) and (scheme != "https" or verify is not True):
                print("[TLS] Refusing credentials without verified HTTPS")
                return None, None
            if scheme == "https" and verify is not False and time.gmtime()[0] < 2025:
                if not self.sync_ntp(force=True):
                    print("[TLS] Refusing verified request without valid clock")
                    return None, None

            req = [
                "%s %s HTTP/1.0" % (method, path),
                "Host: %s" % host,
                "User-Agent: pikvm-pico/%s" % self.version,
                "Connection: close",
            ]
            if headers:
                for k, v in headers.items():
                    ks, vs = str(k), str(v)
                    if "\r" in ks or "\n" in ks or "\r" in vs or "\n" in vs:
                        raise ValueError("Invalid control character in header")
                    req.append("%s: %s" % (ks, vs))
            request = ("\r\n".join(req) + "\r\n\r\n").encode("utf-8")
            sock = self._open_socket(scheme, host, port, verify, ca_file, request)

            status, content_length, body_start = self._read_headers(sock)
            if method == "HEAD" or status in (204, 304):
                content_length = 0

            chunks = []
            self._read_body(sock, content_length, body_start, chunks.append)
            return status, b"".join(chunks)
        except Exception as e:
            print("[HTTP]", method, host, path, "error:", e)
            return None, None
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            gc.collect()

    def _download_verified_file(self, url, dest_path, expected_sha256, verify, ca_file):
        """Stream an HTTPS file directly to flash while computing SHA-256."""
        sock = None
        try:
            scheme, host, port, path = _parse_url(url)
            if scheme == "https" and verify is not False and time.gmtime()[0] < 2025:
                if not self.sync_ntp(force=True):
                    return False

            req = (
                "GET %s HTTP/1.0\r\n"
                "Host: %s\r\n"
                "User-Agent: pikvm-pico/%s\r\n"
                "Connection: close\r\n\r\n"
            ) % (path, host, self.version)
            sock = self._open_socket(scheme, host, port, verify, ca_file, req.encode("utf-8"))

            status, content_length, body_start = self._read_headers(sock)
            if status != 200:
                print("[OTA] HTTP", status, "for", url)
                return False

            h = hashlib.sha256()
            with open(dest_path, "wb") as f:
                def write_chunk(data):
                    f.write(data)
                    h.update(data)

                self._read_body(sock, content_length, body_start, write_chunk)

            digest = ubinascii.hexlify(h.digest()).decode("utf-8")
            if digest != expected_sha256.lower():
                print("[OTA] SHA256 mismatch for", dest_path, "got", digest)
                try:
                    os.remove(dest_path)
                except OSError:
                    pass
                return False
            return True
        except Exception as e:
            print("[OTA] Download error:", e)
            try:
                os.remove(dest_path)
            except OSError:
                pass
            return False
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            gc.collect()

    # --- PiKVM API ---

    def _pikvm_auth_headers(self):
        auth_str = self.config.PIKVM_USER + ":" + self.config.PIKVM_PASS
        creds = ubinascii.b2a_base64(auth_str.encode("utf-8")).decode("utf-8").strip()
        return {"Authorization": "Basic " + creds}

    def _pikvm_tls_opts(self):
        verify = getattr(self.config, "PIKVM_TLS_VERIFY", True)
        ca_file = getattr(self.config, "PIKVM_CA_FILE", "ca_pikvm.der")
        return verify, ca_file

    def _note_transport_failure(self):
        self.consecutive_net_failures += 1
        if self.consecutive_net_failures < WIFI_RECONNECT_AFTER_FAILURES:
            return
        if self.wlan is None or not hasattr(self.wlan, "connect"):
            return
        now = time.ticks_ms()
        if self.next_stale_reconnect_ms is not None and time.ticks_diff(self.next_stale_reconnect_ms, now) > 0:
            return
        print("[WIFI] Reassociating after", self.consecutive_net_failures, "failed polls")
        self.ensure_wifi(reconnect=True)
        self.stale_reconnect_backoff_ms = min(
            WIFI_STALE_BACKOFF_MAX_MS,
            self.stale_reconnect_backoff_ms * 2 if self.stale_reconnect_backoff_ms else WIFI_STALE_BACKOFF_MIN_MS,
        )
        self.next_stale_reconnect_ms = time.ticks_add(time.ticks_ms(), self.stale_reconnect_backoff_ms)

    def poll_pikvm(self):
        """Poll PiKVM /api/switch. Returns (port, name, total_ports, ping_ms) or (None, None, total_ports, None)."""
        if not self.ensure_wifi():
            return None, None, self.total_ports, None

        t0 = time.ticks_ms()
        verify, ca_file = self._pikvm_tls_opts()
        url = "https://%s/api/switch" % self.config.PIKVM_HOST
        status, body = self.http_request("GET", url, self._pikvm_auth_headers(), verify=verify, ca_file=ca_file)
        ping_ms = time.ticks_diff(time.ticks_ms(), t0)

        if status is None:
            self._note_transport_failure()
            return None, None, self.total_ports, None

        self.consecutive_net_failures = 0
        self.next_stale_reconnect_ms = None
        self.stale_reconnect_backoff_ms = 0

        if status != 200 or not body:
            return None, None, self.total_ports, None

        try:
            data = json.loads(body.decode("utf-8"))
        except Exception as e:
            print("[PIKVM] JSON error:", e)
            return None, None, self.total_ports, None

        if not data or not data.get("ok"):
            return None, None, self.total_ports, None

        result = data.get("result", {})
        summary = result.get("summary", {})
        port = summary.get("active_port")
        active_id = summary.get("active_id")
        ports = result.get("model", {}).get("ports", [])
        if ports:
            self.total_ports = len(ports)

        if port is None:
            return None, None, self.total_ports, None

        name = None
        if active_id:
            for p in ports:
                if p.get("id") == active_id:
                    name = p.get("name") or None
                    break

        return port, name, self.total_ports, ping_ms

    def set_port(self, port):
        if not self.ensure_wifi():
            return False
        verify, ca_file = self._pikvm_tls_opts()
        url = "https://%s/api/switch/set_active?port=%d" % (self.config.PIKVM_HOST, port)
        status, _ = self.http_request("POST", url, self._pikvm_auth_headers(), verify=verify, ca_file=ca_file)
        return status == 200

    def set_port_led(self, port, state):
        if not self.ensure_wifi():
            return False
        verify, ca_file = self._pikvm_tls_opts()
        state_str = "1" if state else "0"
        url = "https://%s/api/switch/set_port_params?port=%d&led=%s" % (self.config.PIKVM_HOST, port, state_str)
        status, _ = self.http_request("POST", url, self._pikvm_auth_headers(), verify=verify, ca_file=ca_file)
        return status == 200

    # --- Remote Config, OTA, Heartbeat ---

    def fetch_remote_config(self):
        """Fetch optional remote config JSON and cache it to flash."""
        url = getattr(self.config, "REMOTE_CONFIG_URL", None)
        if not url or not self.ensure_wifi():
            return False

        verify = getattr(self.config, "PUBLIC_TLS_VERIFY", True)
        ca_file = getattr(self.config, "REMOTE_CONFIG_CA_FILE", getattr(self.config, "PUBLIC_CA_FILE", "ca_public.der"))
        status, body = self.http_request("GET", url, verify=verify, ca_file=ca_file)
        if status != 200 or not body:
            return False

        try:
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            self._apply_remote_config(data)
            with open(REMOTE_CONFIG_CACHE, "w") as f:
                json.dump(data, f)
            print("[CFG] Remote config updated")
            return True
        except Exception as e:
            print("[CFG] Remote config parse error:", e)
            return False

    @staticmethod
    def _failed_starts(version):
        try:
            with open(boot.FAILED_FILE, "r") as f:
                return f.read().split("\n").count(version)
        except OSError:
            return 0

    @staticmethod
    def _count_failure(version):
        try:
            with open(boot.FAILED_FILE, "a") as f:
                f.write(version + "\n")
        except OSError:
            pass

    @staticmethod
    def _unconfirmed_release():
        """The release that was installed and has not been healthy yet, or None."""
        if not _exists(boot.PENDING_FILE):
            return None
        try:
            with open(boot.TARGET_FILE, "r") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _back_up(self, names):
        """Copy the running files to .bak. A copy leaves the original in place if the power fails."""
        for name in boot.MANAGED_FILES:
            _remove(name + ".bak")
        for name in names:
            if not _exists(name):
                continue
            with open(name, "rb") as source, open(name + ".bak", "wb") as copy:
                while True:
                    _feed(self.wdt_cb)
                    chunk = source.read(1024)
                    if not chunk:
                        break
                    copy.write(chunk)

    def check_ota(self, status_cb=None):
        """Check OTA manifest; if a newer version is available, verify SHA-256, stage, and reboot."""
        url = getattr(self.config, "OTA_MANIFEST_URL", None)
        if not url or not self.ensure_wifi():
            return False

        verify = getattr(self.config, "PUBLIC_TLS_VERIFY", True)
        ca_file = getattr(self.config, "OTA_CA_FILE", getattr(self.config, "PUBLIC_CA_FILE", "ca_public.der"))
        status, body = self.http_request("GET", url, verify=verify, ca_file=ca_file)
        if status != 200 or not body:
            return False

        try:
            manifest = json.loads(body.decode("utf-8"))
        except Exception as e:
            print("[OTA] Manifest JSON error:", e)
            return False

        target_ver = str(manifest.get("version", "")).strip()
        files = manifest.get("files", {})
        if not target_ver or target_ver == self.version or not isinstance(files, dict) or not files:
            return False

        unconfirmed = self._unconfirmed_release()
        if unconfirmed == target_ver:
            print("[OTA]", target_ver, "is installed and waits for a healthy poll")
            return False

        if self._failed_starts(target_ver) >= OTA_MAX_ATTEMPTS:
            print("[OTA] Skipping", target_ver, "because it did not become healthy")
            return False

        print("[OTA] Update available:", self.version, "->", target_ver)
        if status_cb:
            status_cb("OTA " + target_ver)

        staged = []
        for name, meta in files.items():
            if name not in boot.MANAGED_FILES:
                print("[OTA] Skipping disallowed file:", name)
                continue
            file_url = meta.get("url")
            sha256 = meta.get("sha256")
            if not file_url or not sha256:
                self._cleanup_staged(staged)
                return False
            tmp = name + ".new"
            if not self._download_verified_file(file_url, tmp, sha256, verify=verify, ca_file=ca_file):
                self._cleanup_staged(staged)
                return False
            staged.append((name, tmp))

        if not staged:
            return False

        if unconfirmed is not None:
            # The .bak files are the last good release. Restart so boot.py restores it. It then installs this one.
            print("[OTA]", unconfirmed, "never got healthy, rolling back before", target_ver)
            self._cleanup_staged(staged)
            time.sleep_ms(300)
            machine.reset()
            return True

        try:
            self._back_up([name for name, _ in staged])
        except OSError as e:
            print("[OTA] Backup error:", e)
            self._cleanup_staged(staged)
            return False

        _write(boot.TARGET_FILE, target_ver)
        _write(boot.PENDING_FILE, "applying")
        try:
            for name, tmp in staged:
                os.rename(tmp, name)
            _write(boot.PENDING_FILE, "new")
            print("[OTA] Applied", target_ver, "- rebooting")
        except Exception as e:
            # Restart so boot.py restores the old files. A healthy poll would confirm the mix.
            print("[OTA] Install error, rolling back:", e)
            self._count_failure(target_ver)
        time.sleep_ms(300)
        machine.reset()
        return True

    @staticmethod
    def _cleanup_staged(staged):
        for _, tmp in staged:
            _remove(tmp)

    @staticmethod
    def mark_healthy():
        """Confirm the running release. The marker goes first: while it exists, boot.py restores every .bak it finds."""
        if _exists(boot.PENDING_FILE):
            _remove(boot.PENDING_FILE)
            _remove(boot.FAILED_FILE)
            print("[OTA] Boot confirmed healthy")
        for name in boot.MANAGED_FILES:
            _remove(name + ".bak")

    def send_heartbeat(self, port, ping_ms=None):
        """Send an optional Uptime Kuma push heartbeat over verified HTTPS."""
        base_url = getattr(self.config, "HEARTBEAT_URL", None)
        if not base_url or not self.ensure_wifi():
            return False

        sep = "&" if "?" in base_url else "?"
        msg = _url_encode_value("v%s port=%s" % (self.version, port + 1 if port is not None and port >= 0 else "none"))
        url = "%s%sstatus=up&msg=%s" % (base_url, sep, msg)
        if ping_ms is not None:
            url += "&ping=%d" % max(0, int(ping_ms))

        verify = getattr(self.config, "PUBLIC_TLS_VERIFY", True)
        ca_file = getattr(self.config, "HEARTBEAT_CA_FILE", getattr(self.config, "PUBLIC_CA_FILE", "ca_public.der"))
        status, _ = self.http_request("GET", url, verify=verify, ca_file=ca_file)
        return status == 200
