"""Drive the real main loop with a stand-in display and a fake PiKVM."""

import contextlib
import importlib
import io
import json
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class Display:
    """Remembers the text on the screen."""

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


def _load_main():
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
    for name, attributes in stubs.items():
        if name not in sys.modules:
            module = types.ModuleType(name)
            module.__dict__.update(attributes)
            sys.modules[name] = module
    return importlib.import_module("main")


main = _load_main()


class PowerOff(BaseException):
    """Ends main(), which catches Exception."""


class DisplayTest(unittest.TestCase):
    def run_main(self, port, seconds, offline=()):
        """Run main() from power-on. PiKVM does not answer between the two offline seconds."""
        clock = {"ms": 0}
        self.screen, self.heartbeats = Display(), []

        def sleep_ms(ms):
            clock["ms"] += ms
            if clock["ms"] >= seconds * 1000:
                raise PowerOff

        def request(_client, _method, url, *args, **kwargs):
            parts = urlsplit(url)
            if parts.hostname == "kuma.invalid":
                self.heartbeats.append((clock["ms"] // 1000, parse_qs(parts.query)["msg"][0]))
                return 200, b"{}"
            if offline and offline[0] * 1000 <= clock["ms"] < offline[1] * 1000:
                return None, None
            summary = {"active_port": port, "active_id": ""}
            result = {"summary": summary, "model": {"ports": [{"id": "1.1", "name": ""}] * 8}}
            return 200, json.dumps({"ok": True, "result": result}).encode()

        config = types.SimpleNamespace(
            PIKVM_HOST="pikvm.invalid", PIKVM_USER="admin", PIKVM_PASS="secret",
            HEARTBEAT_URL="https://kuma.invalid/push", ENABLE_WATCHDOG=False,
        )  # fmt: skip
        wlan = types.SimpleNamespace(isconnected=lambda: True)
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                (main, "display", self.screen),
                (main, "config", config),
                (sys.modules["network"], "WLAN", lambda _mode: wlan),
                (sys.modules["machine"], "WDT", None),
                (time, "sleep_ms", sleep_ms),
                (time, "ticks_ms", lambda: clock["ms"]),
                (time, "ticks_diff", lambda a, b: a - b),
                (time, "ticks_add", lambda a, b: a + b),
                (main.PiKVMClient, "http_request", request),
                (main.PiKVMClient, "sync_ntp", lambda *args, **kwargs: True),
                (main.PiKVMClient, "_load_cached_remote_config", lambda _self: None),
            ):
                stack.enter_context(mock.patch.object(target, name, value, create=True))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.suppress(PowerOff))
            main.main()

    def test_the_heartbeat_stops_while_pikvm_is_offline(self):
        self.run_main(3, seconds=100, offline=(30, 999))
        self.assertIn("OFFLINE", self.screen.shown)
        self.assertEqual([second for second, _ in self.heartbeats], [0])

        self.run_main(3, seconds=400, offline=(30, 200))
        self.assertIn("4 / 8", self.screen.shown)
        self.assertEqual([second for second, _ in self.heartbeats], [0, 200, 260, 320, 380])

    def test_the_active_port_is_shown_and_reported(self):
        self.run_main(3, seconds=5)
        self.assertEqual(self.screen.shown, ["PORT 4", "4 / 8"])
        self.assertTrue(self.heartbeats[0][1].endswith("port=4"))

    def test_no_active_port_is_not_shown_as_port_0(self):
        # PiKVM reports -1 while no port is active.
        self.run_main(-1, seconds=5)
        self.assertEqual(self.screen.shown, ["NO PORT", "- / 8"])
        self.assertTrue(self.heartbeats[0][1].endswith("port=none"))


if __name__ == "__main__":
    unittest.main()
