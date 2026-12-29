"""Regression tests for TLS fail-closed auth, WiFi OSError/backoff, Content-Length framing, and repo hygiene."""

import binascii
import contextlib
import errno
import hashlib
import importlib
import io
import json
import os
import ssl
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

WATCHDOG_MS = 8000


class _Display:
    def __init__(self, display=None):
        self.shown = []

    def get_bounds(self):
        return 240, 240

    def clear(self):
        self.shown = []

    def text(self, text, *args):
        self.shown.append(text)

    def __getattr__(self, _name):
        return lambda *args, **kwargs: 0


def _load(name):
    def reset():
        sys.modules["machine"].resets += 1

    stubs = {
        "picographics": {"PicoGraphics": _Display, "DISPLAY_ENVIRO_PLUS": 1},
        "config": {},
        "machine": {"resets": 0, "reset": reset, "WDT": lambda timeout=8000: None},
        "network": {"STA_IF": 0, "WLAN": lambda _mode: None},
        "ntptime": {},
        "ubinascii": {"b2a_base64": binascii.b2a_base64, "hexlify": binascii.hexlify},
    }
    for module_name, attributes in stubs.items():
        if module_name not in sys.modules:
            module = types.ModuleType(module_name)
            module.__dict__.update(attributes)
            sys.modules[module_name] = module
    return importlib.import_module(name)


pikvm_client = _load("pikvm_client")
main = _load("main")


class _Clock:
    def __init__(self):
        self.ms = 0
        self.fed_at = 0
        self.longest = 0

    def feed(self):
        self.longest = max(self.longest, self.ms - self.fed_at)
        self.fed_at = self.ms

    def wait(self, ms):
        self.ms += ms


class _StrictContentLengthSocket:
    """Delivers chunks and fails immediately if the client reads past the declared Content-Length."""

    def __init__(self, chunks, fail_after_chunks=True):
        self.chunks = list(chunks)
        self.fail_after_chunks = fail_after_chunks
        self.reads = 0
        self.closed = False

    def read(self, size):
        self.reads += 1
        if not self.chunks:
            if self.fail_after_chunks:
                raise AssertionError("Client attempted to read past Content-Length")
            return b""
        head = self.chunks[0]
        if len(head) <= size:
            return self.chunks.pop(0)
        self.chunks[0] = head[size:]
        return head[:size]

    def close(self):
        self.closed = True


class _ErrorSocket:
    """Raises an OSError at the chosen socket operation."""

    def __init__(self, fail_on):
        self.fail_on = fail_on
        self.closed = False
        self.blocking = True

    def setblocking(self, flag):
        self.blocking = flag

    def connect(self, _addr):
        if self.fail_on == "connect":
            raise OSError(errno.ECONNRESET, "connect reset")

    def write(self, data):
        if self.fail_on == "write":
            raise OSError(errno.ECONNRESET, "write reset")
        return len(data)

    def read(self, _size):
        if self.fail_on == "read_headers":
            raise OSError(errno.ECONNRESET, "header read reset")
        if self.fail_on == "read_body":
            self.fail_on = "read_body_now"
            return b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nabc"
        if self.fail_on == "read_body_now":
            raise OSError(errno.ECONNRESET, "body read reset")
        return b""

    def close(self):
        self.closed = True


class HardeningTest(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        self.wlan = types.SimpleNamespace(isconnected=lambda: True)
        for target, name, value in (
            (sys.modules["network"], "WLAN", lambda _mode: self.wlan),
            (time, "ticks_ms", lambda: self.clock.ms),
            (time, "ticks_diff", lambda a, b: a - b),
            (time, "ticks_add", lambda a, b: a + b),
            (time, "sleep_ms", self.clock.wait),
        ):
            patch = mock.patch.object(target, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def _client(self, **cfg):
        base = {
            "WIFI_SSID": "lab-wifi",
            "WIFI_PASSWORD": "wifi-password",
            "PIKVM_HOST": "pikvm.example.local",
            "PIKVM_USER": "admin",
            "PIKVM_PASS": "secret-pass",
        }
        base.update(cfg)
        return pikvm_client.PiKVMClient(types.SimpleNamespace(**base), "2.0.2", self.clock.feed)

    # --- SEC-16: TLS verification & credential protection ---

    def test_credentials_refused_over_http_or_unverified_tls(self):
        client = self._client()
        cases = (
            ("cleartext http", "http://pikvm.example.local/api/switch", {"Authorization": "Basic dGVzdA=="}, True),
            (
                "lowercase header http",
                "http://pikvm.example.local/api/switch",
                {"authorization": "Basic dGVzdA=="},
                True,
            ),
            ("verify False", "https://pikvm.example.local/api/switch", {"Authorization": "Basic dGVzdA=="}, False),
            ("verify None", "https://pikvm.example.local/api/switch", {"Authorization": "Basic dGVzdA=="}, None),
            ("verify 0", "https://pikvm.example.local/api/switch", {"Authorization": "Basic dGVzdA=="}, 0),
        )
        for label, url, headers, verify in cases:
            with self.subTest(label):
                with mock.patch.object(
                    pikvm_client.PiKVMClient, "_open_socket", side_effect=AssertionError("socket opened")
                ) as open_sock:
                    result = client.http_request("GET", url, headers=headers, verify=verify, ca_file="ca.der")
                self.assertEqual(result, (None, None))
                open_sock.assert_not_called()

    def test_pikvm_api_methods_refuse_disabled_or_none_tls_verify(self):
        for bad_verify in (False, None, 0, ""):
            with self.subTest(PIKVM_TLS_VERIFY=bad_verify):
                client = self._client(PIKVM_TLS_VERIFY=bad_verify)
                with mock.patch.object(
                    pikvm_client.PiKVMClient, "_open_socket", side_effect=AssertionError("socket opened")
                ) as open_sock:
                    self.assertEqual(client.poll_pikvm(), (None, None, 8, None))
                    self.assertFalse(client.set_port(1))
                    self.assertFalse(client.set_port_led(1, True))
                open_sock.assert_not_called()

    def test_load_ssl_context_fails_closed_on_none_missing_or_empty_ca(self):
        Path("empty.der").write_bytes(b"")
        for verify, ca_file in (
            (True, None),
            (True, "missing.der"),
            (True, "empty.der"),
            (None, "missing.der"),
            ("", "missing.der"),
            (0, "missing.der"),
        ):
            with self.subTest(verify=verify, ca_file=ca_file):
                with self.assertRaises(OSError):
                    pikvm_client._load_ssl_context(verify, ca_file)

    def test_load_ssl_context_enforces_cert_required_and_sni(self):
        der_bytes = b"\x30\x82\x01\x00fake-der-ca"
        Path("ca_pikvm.der").write_bytes(der_bytes)
        fake_ctx = mock.Mock()
        fake_ctx.verify_mode = None
        fake_tls = mock.Mock()
        fake_tls.write.return_value = 999
        fake_tls.read.side_effect = [b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"]
        fake_ctx.wrap_socket.return_value = fake_tls
        raw_sock = mock.Mock()
        with (
            mock.patch.object(pikvm_client.ssl, "SSLContext", return_value=fake_ctx) as ctx_cls,
            mock.patch.object(pikvm_client.socket, "socket", return_value=raw_sock),
            mock.patch.object(pikvm_client.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("192.0.2.10", 443))]),
        ):
            status, body = self._client().http_request(
                "GET",
                "https://pikvm.example.local/api/switch",
                headers={"Authorization": "Basic YWRtaW46cGFzcw=="},
                verify=True,
                ca_file="ca_pikvm.der",
            )
        self.assertEqual((status, body), (200, b"{}"))
        ctx_cls.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        self.assertEqual(fake_ctx.verify_mode, ssl.CERT_REQUIRED)
        fake_ctx.load_verify_locations.assert_called_once_with(cadata=der_bytes)
        fake_ctx.wrap_socket.assert_called_once_with(
            raw_sock,
            server_hostname="pikvm.example.local",
            do_handshake_on_connect=False,
        )
        fake_tls.close.assert_called_once()

    def test_url_and_header_crlf_rejected(self):
        client = self._client()
        with mock.patch.object(
            pikvm_client.PiKVMClient, "_open_socket", side_effect=AssertionError("socket opened")
        ) as open_sock:
            self.assertEqual(client.http_request("GET", "https://pikvm.example.local/\r\nX-Inject: 1"), (None, None))
            self.assertEqual(
                client.http_request("GET", "https://pikvm.example.local/", headers={"X-Test": "a\r\nb"}),
                (None, None),
            )
            self.assertEqual(client.http_request("GET", "https:///api/switch"), (None, None))
        open_sock.assert_not_called()

    # --- SEC-21: Repository hygiene (zero private homelab IPs) ---

    def test_no_private_homelab_ip_in_repo_files(self):
        forbidden_prefix = "10." + "222."
        scan_paths = [
            ROOT / "README.md",
            ROOT / "config.example.py",
            *(ROOT / "src").glob("*.py"),
            *(ROOT / "tools").glob("*.py"),
            *(ROOT / "ota").glob("*.json"),
            *(ROOT / "tests").glob("*.py"),
        ]
        offenders = []
        for path in scan_paths:
            if path.is_file() and forbidden_prefix in path.read_text(encoding="utf-8"):
                offenders.append(str(path.relative_to(ROOT)))
        self.assertEqual(offenders, [], "Private homelab IP prefix found in tracked files")

    # --- P1-9: Boot Wi-Fi OSError handling ---

    def test_init_survives_wlan_oserror_and_recovers_in_ensure_wifi(self):
        created = []

        class _Wlan:
            def __init__(self):
                self.connected = False

            def isconnected(self):
                return self.connected

            def active(self, _on):
                pass

            def disconnect(self):
                self.connected = False

            def connect(self, _ssid, _pw):
                self.connected = True

            def ifconfig(self, *_args):
                return ("192.0.2.50", "255.255.255.0", "192.0.2.1", "192.0.2.1")

        def wlan_factory(_mode):
            if not created:
                created.append("failed")
                raise OSError("CYW43 init failure")
            w = _Wlan()
            created.append(w)
            return w

        with mock.patch.object(sys.modules["network"], "WLAN", wlan_factory):
            client = self._client()
            self.assertIsNone(client.wlan)
            self.assertTrue(client.ensure_wifi())
            self.assertIsNotNone(client.wlan)
            self.assertTrue(client.wlan.isconnected())

    def test_ensure_wifi_catches_oserror_at_every_stage(self):
        stages = ("isconnected", "active", "ifconfig", "connect", "poll_isconnected")
        for stage in stages:
            with self.subTest(stage=stage):
                self.clock.ms = self.clock.fed_at = self.clock.longest = 0
                calls = {"isconnected": 0}

                class _FailingWlan:
                    def isconnected(self):
                        calls["isconnected"] += 1
                        if stage == "isconnected":
                            raise OSError("status failure")
                        if stage == "poll_isconnected" and calls["isconnected"] >= 2:
                            raise OSError("poll status failure")
                        return False

                    def active(self, _on):
                        if stage == "active":
                            raise OSError("active failure")

                    def disconnect(self):
                        pass

                    def ifconfig(self, *_args):
                        if stage == "ifconfig":
                            raise OSError("ifconfig failure")
                        return None

                    def connect(self, _ssid, _pw):
                        if stage == "connect":
                            raise OSError("connect failure")

                client = self._client(STATIC_IP="192.0.2.50", GATEWAY="192.0.2.1", DNS="192.0.2.1")
                client.wlan = _FailingWlan()
                self.assertFalse(client.ensure_wifi(max_attempts=3))
                self.assertGreater(client.wifi_backoff_ms, 0)
                self.assertLess(self.clock.longest, WATCHDOG_MS)

    def test_startup_survives_wifi_oserror_and_recovers(self):
        attempts = [OSError("CYW43 init failure"), OSError("radio busy"), False, True]
        shown = []

        def factory(_cfg, _ver, feed):
            def ensure():
                outcome = attempts.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                feed()
                return outcome

            return types.SimpleNamespace(
                ensure_wifi=ensure,
                sync_ntp=lambda force=False: True,
                fetch_remote_config=lambda: False,
                check_ota=lambda status_cb=None: False,
            )

        def watchdog(timeout):
            self.assertEqual(timeout, WATCHDOG_MS)
            return types.SimpleNamespace(feed=self.clock.feed)

        with mock.patch.object(main, "render_status", lambda title, sub="", ok=True: shown.append((title, sub, ok))):
            main.startup(watchdog, factory, lambda s: self.clock.wait(s * 1000))
        self.assertEqual(attempts, [])
        self.assertEqual(shown.count(("NO WIFI", "RETRYING", False)), 3)
        self.assertLess(self.clock.longest, WATCHDOG_MS)

    def test_wifi_connected_helper_handles_none_and_oserror(self):
        self.assertFalse(main._wifi_connected(types.SimpleNamespace(wlan=None)))
        bad_wlan = types.SimpleNamespace(isconnected=mock.Mock(side_effect=OSError("CYW43 err")))
        self.assertFalse(main._wifi_connected(types.SimpleNamespace(wlan=bad_wlan)))
        good_wlan = types.SimpleNamespace(isconnected=lambda: True)
        self.assertTrue(main._wifi_connected(types.SimpleNamespace(wlan=good_wlan)))

    # --- P1-10: Runtime Wi-Fi disconnect recovery & bounded backoff ---

    def test_runtime_disconnect_reconnects_with_bounded_backoff(self):
        class _FlakyWlan:
            def __init__(self):
                self.connected = True
                self.can_connect = False
                self.connect_calls = 0

            def isconnected(self):
                return self.connected

            def active(self, _on):
                pass

            def disconnect(self):
                self.connected = False

            def connect(self, _ssid, _pw):
                self.connect_calls += 1
                if self.can_connect:
                    self.connected = True

            def ifconfig(self):
                return ("192.0.2.50", "255.255.255.0", "192.0.2.1", "192.0.2.1")

        wlan = _FlakyWlan()
        client = self._client()
        client.wlan = wlan

        self.assertTrue(client.ensure_wifi(max_attempts=1))
        self.assertEqual(wlan.connect_calls, 0)

        # Link drops; verify exponential backoff 2s -> 4s -> 8s -> 16s -> 30s -> 30s cap
        wlan.connected = False
        expected_backoffs = [2000, 4000, 8000, 16000, 30000, 30000]
        for idx, expected_backoff in enumerate(expected_backoffs, start=1):
            self.assertFalse(client.ensure_wifi(max_attempts=1))
            self.assertEqual(wlan.connect_calls, idx)
            self.assertEqual(client.wifi_backoff_ms, expected_backoff)
            # Immediate retry during cooldown must not hammer radio
            self.clock.wait(expected_backoff - 1)
            self.assertFalse(client.ensure_wifi(max_attempts=1))
            self.assertEqual(wlan.connect_calls, idx)
            self.clock.wait(1)

        # AP recovers; next attempt succeeds and resets backoff
        wlan.can_connect = True
        self.assertTrue(client.ensure_wifi(max_attempts=1))
        self.assertEqual(client.wifi_backoff_ms, 0)
        self.assertIsNone(client.next_wifi_ms)

    def test_stale_wifi_link_forces_reassociation_with_backoff(self):
        class _StaleWlan:
            def __init__(self):
                self.connect_calls = 0

            def isconnected(self):
                return True

            def active(self, _on):
                pass

            def disconnect(self):
                pass

            def connect(self, _ssid, _pw):
                self.connect_calls += 1

            def ifconfig(self):
                return ("192.0.2.50", "255.255.255.0", "192.0.2.1", "192.0.2.1")

        wlan = _StaleWlan()
        client = self._client()
        client.wlan = wlan
        client.http_request = lambda *_args, **_kwargs: (None, None)

        # First 9 transport failures do not disturb WiFi
        for _ in range(pikvm_client.WIFI_RECONNECT_AFTER_FAILURES - 1):
            self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 0)

        # 10th consecutive transport failure triggers bounded reassociation
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 1)
        self.assertEqual(client.stale_reconnect_backoff_ms, pikvm_client.WIFI_STALE_BACKOFF_MIN_MS)

        # Cooldown suppresses immediate re-triggers until 30s passes
        self.clock.wait(pikvm_client.WIFI_STALE_BACKOFF_MIN_MS - 1)
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 1)

        # After cooldown elapses, reassociation retries with doubled backoff
        self.clock.wait(1)
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 2)
        self.assertEqual(client.stale_reconnect_backoff_ms, pikvm_client.WIFI_STALE_BACKOFF_MIN_MS * 2)

        # Any HTTP response clears consecutive failure counter and backoff
        client.http_request = lambda *_args, **_kwargs: (200, b'{"ok": false}')
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(client.consecutive_net_failures, 0)
        self.assertEqual(client.stale_reconnect_backoff_ms, 0)
        self.assertIsNone(client.next_stale_reconnect_ms)

    def test_main_loop_recovers_after_persistent_wifi_disconnect(self):
        class _Stop(BaseException):
            pass

        class _LoopWlan:
            def __init__(self):
                self.connected = True
                self.can_connect = False
                self.connect_calls = 0

            def isconnected(self):
                return self.connected

            def active(self, _on):
                pass

            def disconnect(self):
                self.connected = False

            def connect(self, _ssid, _pw):
                self.connect_calls += 1
                if self.can_connect:
                    self.connected = True

            def ifconfig(self):
                return ("192.0.2.50", "255.255.255.0", "192.0.2.1", "192.0.2.1")

        wlan = _LoopWlan()
        client = self._client(POLL_INTERVAL_MS=1000)
        client.wlan = wlan
        poll_count = {"n": 0}
        shown = []
        payload = json.dumps(
            {
                "ok": True,
                "result": {
                    "summary": {"active_port": 2, "active_id": "1.3"},
                    "model": {"ports": [{"id": "1.3", "name": "node-3"}] + [{"id": "x", "name": ""}] * 7},
                },
            }
        ).encode("utf-8")

        def fake_http(_method, _url, *_args, **_kwargs):
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return 200, payload
            return 200, payload

        client.http_request = fake_http
        client.sync_ntp = lambda force=False: True

        def tick_sleep(ms):
            self.clock.wait(ms)
            if self.clock.ms == 1500:
                wlan.connected = False  # Drop WiFi after first healthy poll
            elif self.clock.ms >= 15000 and not wlan.can_connect:
                wlan.can_connect = True  # Restore AP after disconnect + backoff
            elif self.clock.ms >= 35000:
                raise _Stop

        with (
            mock.patch.object(main, "startup", lambda *_: (client, self.clock.feed)),
            mock.patch.object(main.machine, "WDT", None, create=True),
            mock.patch.object(main, "render_status", lambda title, sub="", ok=True: shown.append(title)),
            mock.patch.object(main, "render", lambda port, *rest, **kw: shown.append(("PORT", port))),
            mock.patch.object(main, "animate_change", lambda: None),
            mock.patch.object(time, "sleep_ms", tick_sleep),
            self.assertRaises(_Stop),
        ):
            main.main()

        self.assertGreaterEqual(wlan.connect_calls, 2, "client never retried WiFi association")
        self.assertEqual(shown, [("PORT", 2), "NO WIFI", ("PORT", 2)])

    # --- P1-11: Content-Length bounded reads & zero socket leaks ---

    def test_http_request_stops_at_content_length_without_eof(self):
        cases = (
            (
                "single chunk keep-alive",
                [b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}'],
                (200, b'{"ok":true}'),
                1,
            ),
            (
                "split headers and body keep-alive",
                [b"HTTP/1.1 200 OK\r\ncontent-length: 11\r\n\r\n", b'{"ok":', b"true}"],
                (200, b'{"ok":true}'),
                3,
            ),
            (
                "multi-kb body keep-alive",
                [b"HTTP/1.1 200 OK\r\nContent-Length: 2050\r\n\r\n", b"a" * 1024, b"b" * 1024, b"cc"],
                (200, b"a" * 1024 + b"b" * 1024 + b"cc"),
                4,
            ),
            (
                "zero content length",
                [b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"],
                (200, b""),
                1,
            ),
            (
                "204 no content without header",
                [b"HTTP/1.1 204 No Content\r\n\r\n"],
                (204, b""),
                1,
            ),
            (
                "trailing bytes after content length truncated to exact length",
                [b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}EXTRA'],
                (200, b'{"ok":true}'),
                1,
            ),
        )
        for label, chunks, expected, max_reads in cases:
            with self.subTest(label):
                sock = _StrictContentLengthSocket(chunks, fail_after_chunks=True)
                with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", return_value=sock):
                    got = self._client().http_request("GET", "http://pikvm.invalid/api/switch")
                self.assertEqual(got, expected)
                self.assertLessEqual(sock.reads, max_reads)
                self.assertTrue(sock.closed)

    def test_http_request_rejects_truncated_malformed_and_oversized_responses(self):
        cases = (
            ("truncated body", [b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nshort"]),
            ("non-numeric Content-Length", [b"HTTP/1.1 200 OK\r\nContent-Length: abc\r\n\r\nhi"]),
            ("negative Content-Length", [b"HTTP/1.1 200 OK\r\nContent-Length: -5\r\n\r\nhi"]),
            (
                "conflicting Content-Length",
                [b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 5\r\n\r\nhi"],
            ),
            ("malformed status line", [b"NOTHTTP\r\n\r\nhi"]),
            ("oversized headers", [b"HTTP/1.1 200 OK\r\n" + b"X-Pad: " + b"a" * 9000]),
        )
        for label, chunks in cases:
            with self.subTest(label):
                sock = _StrictContentLengthSocket(chunks, fail_after_chunks=False)
                with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", return_value=sock):
                    got = self._client().http_request("GET", "http://pikvm.invalid/api/switch")
                self.assertEqual(got, (None, None))
                self.assertTrue(sock.closed, "socket leaked on malformed/truncated response")

    def test_download_verified_file_stops_at_content_length_and_cleans_up_truncation(self):
        body = b"print('hello world')\n" * 80
        digest = hashlib.sha256(body).hexdigest()
        header = ("HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body)).encode("ascii")

        sock = _StrictContentLengthSocket([header, body[:500], body[500:]], fail_after_chunks=True)
        with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", return_value=sock):
            ok = self._client()._download_verified_file("http://ota.invalid/main.py", "main.py.new", digest, True, None)
        self.assertTrue(ok)
        self.assertTrue(sock.closed)
        self.assertEqual(Path("main.py.new").read_bytes(), body)
        Path("main.py.new").unlink()

        trunc_sock = _StrictContentLengthSocket([header, body[:100]], fail_after_chunks=False)
        with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", return_value=trunc_sock):
            ok = self._client()._download_verified_file("http://ota.invalid/main.py", "main.py.new", digest, True, None)
        self.assertFalse(ok)
        self.assertTrue(trunc_sock.closed)
        self.assertFalse(Path("main.py.new").exists(), "partial OTA file left behind after truncation")

    def test_sockets_always_closed_on_network_errors(self):
        for fail_on in ("connect", "write", "read_headers", "read_body"):
            with self.subTest(caller="http_request", fail_on=fail_on):
                sock = _ErrorSocket(fail_on)
                with (
                    mock.patch.object(pikvm_client.socket, "socket", return_value=sock),
                    mock.patch.object(
                        pikvm_client.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("192.0.2.1", 80))]
                    ),
                ):
                    self.assertEqual(self._client().http_request("GET", "http://pikvm.invalid/"), (None, None))
                self.assertTrue(sock.closed, "socket leaked in http_request on " + fail_on)

            with self.subTest(caller="_download_verified_file", fail_on=fail_on):
                sock = _ErrorSocket(fail_on)
                with (
                    mock.patch.object(pikvm_client.socket, "socket", return_value=sock),
                    mock.patch.object(
                        pikvm_client.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("192.0.2.1", 80))]
                    ),
                ):
                    self.assertFalse(
                        self._client()._download_verified_file("http://ota.invalid/f", "f.new", "0" * 64, True, None)
                    )
                self.assertTrue(sock.closed, "socket leaked in _download_verified_file on " + fail_on)
                self.assertFalse(Path("f.new").exists())


if __name__ == "__main__":
    unittest.main()
