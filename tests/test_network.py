"""A host that does not answer must not stop the board. The watchdog fires after 8 seconds."""

import contextlib
import errno
import hashlib
import importlib
import io
import os
import socket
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


class Display:
    def __init__(self, display=None):
        pass

    def get_bounds(self):
        return 240, 240

    def __getattr__(self, _name):
        return lambda *args, **kwargs: 0


def _load(name):
    import binascii

    def reset():
        sys.modules["machine"].resets += 1

    # The other test files use these stubs too when this file is loaded first.
    stubs = {
        "picographics": {"PicoGraphics": Display, "DISPLAY_ENVIRO_PLUS": 1},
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


class Clock:
    """Fake board time. Remembers the longest gap between two watchdog feeds."""

    def __init__(self):
        self.ms = self.fed_at = self.longest = 0

    def feed(self):
        self.longest = max(self.longest, self.ms - self.fed_at)
        self.fed_at = self.ms

    def wait(self, ms):
        self.ms += ms


class SilentSocket:
    """A host that is switched off: the connect never finishes."""

    def __init__(self, clock):
        self.clock, self.blocking, self.closed = clock, True, False

    def setblocking(self, flag):
        self.blocking = flag

    def connect(self, _addr):
        if self.blocking:
            self.clock.wait(60000)
            raise OSError(errno.ETIMEDOUT, "timed out")
        # Two arguments: with one, CPython leaves errno empty. MicroPython sets it.
        raise OSError(errno.EINPROGRESS, "in progress")

    def close(self):
        self.closed = True


class SlowSocket:
    """A server whose answer arrives in pieces, one every 2 seconds."""

    def __init__(self, clock, pieces):
        self.clock, self.pieces, self.buffer = clock, list(pieces), b""
        self.closed, self.next_at = False, 2000

    def read(self, size):
        while self.pieces and self.pieces[0] is not None and self.clock.ms >= self.next_at:
            self.buffer += self.pieces.pop(0)
            self.next_at += 2000
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data or (None if self.pieces else b"")

    def close(self):
        self.closed = True


class HandshakeSocket:
    """TLS as MicroPython does it: write() returns None until the handshake is done. ready=None: the server is silent."""

    def __init__(self, clock, ready):
        self.clock, self.ready, self.closed = clock, ready, False
        self.received, self.answer = b"", b"HTTP/1.0 200 OK\r\n\r\nbody"

    def wrap_socket(self, _raw, server_hostname, do_handshake_on_connect=True):
        self.hostname = server_hostname
        if do_handshake_on_connect:
            self.clock.wait(60000 if self.ready is None else self.ready)
        return self

    def write(self, data):
        if self.ready is None or self.clock.ms < self.ready:
            return None
        self.received += data[:30]
        return len(data[:30])

    def read(self, size):
        data, self.answer = self.answer[:size], self.answer[size:]
        return data

    def close(self):
        self.closed = True


class NetworkTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ntp = types.SimpleNamespace(asked=0, answers=True)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)

        def settime():
            self.ntp.asked += 1
            if not self.ntp.answers:
                self.clock.wait(4000)
                raise OSError(errno.ETIMEDOUT)

        wlan = types.SimpleNamespace(isconnected=lambda: True)
        for target, name, value in (
            (sys.modules["network"], "WLAN", lambda _mode: wlan),
            (sys.modules["ntptime"], "settime", settime),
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

    def client(self, **config):
        config = {"PIKVM_HOST": "pikvm.invalid", "PIKVM_USER": "a", "PIKVM_PASS": "b", **config}
        return pikvm_client.PiKVMClient(types.SimpleNamespace(**config), "1.0", self.clock.feed)

    def test_a_silent_host_is_offline_before_the_watchdog_fires(self):
        sock = SilentSocket(self.clock)
        poller = types.SimpleNamespace(register=lambda *a: None)
        poller.poll = lambda ms: self.clock.wait(ms) or []

        def lookup(_host, _port):
            self.clock.wait(7000)  # DNS retries cannot feed the watchdog.
            return [(0, 0, 0, "", ("192.0.2.1", 443))]

        with (
            mock.patch.object(pikvm_client.socket, "socket", lambda: sock),
            mock.patch.object(pikvm_client.socket, "getaddrinfo", lookup),
            mock.patch.object(pikvm_client.select, "poll", lambda: poller),
        ):
            port = self.client().poll_pikvm()[0]
        self.clock.feed()
        self.assertIsNone(port)
        self.assertTrue(sock.closed)
        self.assertLess(self.clock.longest, WATCHDOG_MS)
        self.assertEqual(self.clock.ms, 7000 + 5000, "the connect gives up after 5 seconds")

    def test_a_server_that_goes_silent_is_given_up(self):
        head = b"HTTP/1.0 200 OK\r\n\r\n"
        long = [head] + [b"x" * 700] * 30
        cases = {  # Each piece arrives 2 seconds after the one before it. None: the server says nothing more.
            "no answer": ([None], (None, None), 8000),
            "half an answer": ([head + b'{"ok"', None], (None, None), 8000),
            "one byte at a time": ([head] + [b"."] * 60, (None, None), 8000),
            "slow": ([head, b"a", b"b"], (200, b"ab"), 6000),
            "long": (long, (200, b"x" * 21000), 62000),
        }
        for name, (pieces, answer, took) in cases.items():
            for download in (False, True):
                with self.subTest(name, download=download):
                    self.clock.ms = self.clock.fed_at = self.clock.longest = 0
                    sock = SlowSocket(self.clock, pieces)
                    poller = mock.Mock(poll=self.clock.wait)
                    with (
                        mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", lambda *a: sock),
                        mock.patch.object(pikvm_client.select, "poll", lambda: poller),
                    ):
                        if download:
                            digest = hashlib.sha256(answer[1] or b"").hexdigest()
                            got = self.client()._download_verified_file("http://a.invalid/f", "f.new", digest, True, None)
                            self.assertIs(got, answer[0] == 200)
                            self.assertIs(Path("f.new").exists(), answer[0] == 200)
                            Path("f.new").unlink(missing_ok=True)
                        else:
                            self.assertEqual(self.client().http_request("GET", "http://a.invalid/f"), answer)
                    poller.register.assert_called_with(sock, pikvm_client.select.POLLIN)
                    self.assertTrue(sock.closed)
                    self.clock.feed()
                    self.assertLess(self.clock.longest, 1000, "the watchdog was not fed")
                    self.assertLessEqual(self.clock.ms, took + 2000)

    def test_a_server_that_goes_silent_in_the_handshake_is_given_up(self):
        poller = mock.Mock(poll=self.clock.wait)
        for ready, answer in ((None, (None, None)), (6000, (200, b"body"))):
            with self.subTest(ready=ready):
                self.clock.ms = self.clock.fed_at = self.clock.longest = 0
                tls, raw = HandshakeSocket(self.clock, ready), mock.Mock()
                with (
                    mock.patch.object(pikvm_client.socket, "socket", lambda: raw),
                    mock.patch.object(pikvm_client.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", None)]),
                    mock.patch.object(pikvm_client.select, "poll", lambda: poller),
                    mock.patch.object(pikvm_client, "_load_ssl_context", lambda *a: tls),
                ):
                    self.assertEqual(self.client().http_request("GET", "https://pikvm.invalid/x"), answer)
                self.clock.feed()
                self.assertLess(self.clock.longest, 1000, "the watchdog was not fed")
                self.assertEqual(self.clock.ms, 8000 if ready is None else 6000)
                self.assertTrue(tls.closed)
                self.assertEqual(tls.hostname, "pikvm.invalid")
                if ready is None:
                    raw.close.assert_called_with()
                else:
                    self.assertTrue(tls.received.startswith(b"GET /x HTTP/1.0\r\nHost: pikvm.invalid\r\n"))
                    self.assertTrue(tls.received.endswith(b"Connection: close\r\n\r\n"))

    def test_a_static_address_needs_no_dhcp_server(self):
        class Wlan:
            """The Pico W counts as connected once it has joined the WiFi and has an address."""

            joined, address = False, None

            def ifconfig(self, address=None):
                self.address = address or self.address
                return self.address

            def connect(self, _ssid, _password):
                self.joined = True

            def isconnected(self):
                return self.joined and self.address is not None

            def active(self, _on):
                pass

            def disconnect(self):
                self.joined = False

        wifi = {"WIFI_SSID": "s", "WIFI_PASSWORD": "p"}
        static = {"STATIC_IP": "192.0.2.5", "SUBNET": "255.255.255.128", "GATEWAY": "192.0.2.1", "DNS": "192.0.2.2"}
        for config, address in (
            (static, ("192.0.2.5", "255.255.255.128", "192.0.2.1", "192.0.2.2")),
            ({"STATIC_IP": "192.0.2.5", "GATEWAY": "192.0.2.1"}, ("192.0.2.5", "255.255.255.0", "192.0.2.1", "192.0.2.1")),
            ({**static, "STATIC_IP": None}, None),
            ({"STATIC_IP": "192.0.2.5"}, None),
        ):
            with self.subTest(config=config):
                client = self.client(**wifi, **config)
                client.wlan = Wlan()
                self.assertIs(client.ensure_wifi(), address is not None)
                self.assertEqual(client.wlan.address, address)

    def test_connect_to_real_sockets(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            address = server.getsockname()
            with socket.socket() as sock:
                self.client()._connect(sock, address)
                self.assertFalse(sock.getblocking(), "a silent server would block the handshake")
                self.assertEqual(sock.getpeername(), address)
        with socket.socket() as sock, self.assertRaises(OSError):
            self.client()._connect(sock, address)

    def test_a_connect_that_fails_at_once_is_not_waited_for(self):
        sock = SilentSocket(self.clock)
        sock.connect = mock.Mock(side_effect=OSError(errno.EHOSTUNREACH, "no route"))
        with self.assertRaises(OSError) as caught:
            self.client()._connect(sock, None)
        self.assertEqual(caught.exception.errno, errno.EHOSTUNREACH)

    def test_an_unreachable_time_server_is_not_asked_on_every_poll(self):
        client = self.client()
        client.sync_ntp(force=True)
        self.clock.wait(11 * 3600 * 1000)
        client.sync_ntp()
        self.assertEqual(self.ntp.asked, 1, "synced again before 12 hours")
        self.ntp.answers = False
        self.clock.wait(3600 * 1000)
        for _ in range(100):
            self.assertTrue(client.sync_ntp(), "the clock is still set")
            self.clock.wait(2000)
        self.assertEqual(self.ntp.asked, 4, "one round of three servers in 200 seconds")
        self.ntp.answers = True
        self.clock.wait(600 * 1000)
        client.sync_ntp()
        self.assertEqual(self.ntp.asked, 5, "tried again after 10 minutes")

    def test_a_reply_that_is_not_an_object_keeps_the_cached_config(self):
        client = self.client(REMOTE_CONFIG_URL="https://config.invalid/c.json")
        for body, accepted in ((b'{"server_ips": {"0": "host-a"}}', True), (b"[]", False)):
            client.http_request = lambda *a, body=body, **k: (200, body)
            self.assertIs(client.fetch_remote_config(), accepted)
        self.assertEqual(self.client(REMOTE_CONFIG_URL="https://config.invalid/c.json").server_ips, {0: "host-a"})
        local = self.client(SERVER_IPS={0: "host-b"})
        self.assertEqual(local.server_ips, {0: "host-b"}, "without a URL config.py decides")

    def test_a_lost_wifi_is_not_shown_as_an_offline_pikvm(self):
        class Stop(BaseException):
            pass

        polls = [(False, None), (False, None), (True, None), (True, None), (True, 2), (False, None)]
        client = mock.Mock(poll_interval_ms=0, server_ips={}, total_ports=8)

        def poll():
            if not polls:
                raise Stop
            client.wlan.isconnected.return_value, port = polls.pop(0)
            return port, None, 8, 5

        client.poll_pikvm = poll
        shown = []
        with (
            mock.patch.object(main, "startup", lambda *steps: (client, self.clock.feed)),
            mock.patch.object(main.machine, "WDT", None, create=True),
            mock.patch.object(main, "render_status", lambda title, subtitle="", ok=True: shown.append(title)),
            mock.patch.object(main, "render", lambda port, *rest, **ok: shown.append(port)),
            mock.patch.object(main, "animate_change", lambda *args: None),
            self.assertRaises(Stop),
        ):
            main.main()
        self.assertEqual(shown, ["NO WIFI", "OFFLINE", 2, "NO WIFI"])

    def test_a_failed_update_does_not_stay_on_the_screen(self):
        class Stop(BaseException):
            pass

        polls = [2, 2, None, None]
        client = mock.Mock(poll_interval_ms=0, server_ips={}, total_ports=8)
        client.wlan.isconnected.return_value = True
        shown = []

        def poll():
            if not polls:
                raise Stop
            return polls.pop(0), None, 8, 5

        client.poll_pikvm = poll
        client.check_ota = lambda status_cb: status_cb("OTA 9.9.9")
        with (
            mock.patch.object(main, "startup", lambda *steps: (client, self.clock.feed)),
            mock.patch.object(main.machine, "WDT", None, create=True),
            mock.patch.object(main.config, "OTA_CHECK_INTERVAL_MS", 0, create=True),
            mock.patch.object(main, "render_status", lambda title, subtitle="", ok=True: shown.append(title)),
            mock.patch.object(main, "render", lambda port, *rest, **more: shown.append(port)),
            self.assertRaises(Stop),
        ):
            main.main()
        self.assertEqual(shown, [2, "UPDATING", 2, "UPDATING", "OFFLINE", "UPDATING", "OFFLINE", "UPDATING"])

    def start(self, wifi=(True,), **steps):
        """Run startup() with a client whose steps take the given time or raise."""
        answers = list(wifi)

        def factory(_config, _version, feed):
            def step(name):
                def run(*args, **kwargs):
                    feed()
                    result = steps.get(name)
                    if isinstance(result, Exception):
                        raise result
                    return True

                return run

            client = types.SimpleNamespace(
                **{n: step(n) for n in ("sync_ntp", "fetch_remote_config", "check_ota")}
            )
            client.ensure_wifi = lambda: feed() or answers.pop(0)
            return client

        watchdogs = []

        def watchdog(timeout):
            watchdogs.append(timeout)
            return types.SimpleNamespace(feed=self.clock.feed)

        main.startup(watchdog, factory, lambda seconds: self.clock.wait(seconds * 1000))
        return watchdogs

    def test_the_watchdog_runs_before_the_first_network_call(self):
        self.assertEqual(self.start(wifi=(False, False, True)), [WATCHDOG_MS])
        self.assertGreater(self.clock.fed_at, 0, "startup did not feed the watchdog")
        self.assertLess(self.clock.longest, WATCHDOG_MS)

    def test_the_watchdog_can_be_turned_off(self):
        with mock.patch.object(main.config, "ENABLE_WATCHDOG", False, create=True):
            self.assertEqual(self.start(), [])

    def test_a_failed_update_check_does_not_end_the_program(self):
        for step in ("fetch_remote_config", "check_ota"):
            with self.subTest(step=step):
                self.start(**{step: AttributeError("'list' object has no attribute 'get'")})


if __name__ == "__main__":
    unittest.main()
