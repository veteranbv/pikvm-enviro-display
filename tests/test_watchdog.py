"""The hardware watchdog has to be alive before the first network call."""

import sys
import types
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))


class _Display:
    def __init__(self, display=None):
        pass

    def get_bounds(self):
        return (240, 240)

    def create_pen(self, *args):
        return 1

    def __getattr__(self, name):
        def method(*args, **kwargs):
            return 0

        return method


if "picographics" not in sys.modules:
    picographics = types.ModuleType("picographics")
    picographics.PicoGraphics = _Display
    picographics.DISPLAY_ENVIRO_PLUS = 1
    sys.modules["picographics"] = picographics

if "config" not in sys.modules:
    sys.modules["config"] = types.ModuleType("config")

if "machine" not in sys.modules:
    machine = types.ModuleType("machine")
    machine.WDT = lambda timeout=8000: None
    sys.modules["machine"] = machine

if "network" not in sys.modules:
    network = types.ModuleType("network")
    network.STA_IF = 0

    class _WLAN:
        def __init__(self, mode):
            pass

    network.WLAN = _WLAN
    sys.modules["network"] = network

if "ntptime" not in sys.modules:
    sys.modules["ntptime"] = types.ModuleType("ntptime")

if "ubinascii" not in sys.modules:
    import binascii

    ubinascii = types.ModuleType("ubinascii")
    ubinascii.hexlify = binascii.hexlify
    ubinascii.b2a_base64 = binascii.b2a_base64
    sys.modules["ubinascii"] = ubinascii

import main

config = sys.modules["config"]


class _Client:
    def __init__(self, config, version, wdt_cb=None):
        self.wdt_cb = wdt_cb

    def ensure_wifi(self):
        self.wdt_cb()
        return True

    def sync_ntp(self, force=False):
        self.wdt_cb()
        return True

    def fetch_remote_config(self):
        self.wdt_cb()
        return False

    def check_ota(self, status_cb=None):
        self.wdt_cb()
        return False


class _Watchdog:
    def __init__(self, timeout):
        self.timeout = timeout
        self.feeds = 0

    def feed(self):
        self.feeds += 1


class WatchdogTest(unittest.TestCase):
    def tearDown(self):
        if hasattr(config, "ENABLE_WATCHDOG"):
            del config.ENABLE_WATCHDOG

    def test_startup_feeds_the_watchdog_during_connect(self):
        created = []

        def factory(timeout):
            watchdog = _Watchdog(timeout)
            created.append(watchdog)
            return watchdog

        main.startup(factory, _Client, lambda seconds: None)
        self.assertEqual(len(created), 1, "startup did not arm the watchdog")
        self.assertEqual(created[0].timeout, 8000)
        self.assertGreaterEqual(
            created[0].feeds,
            1,
            "WiFi, NTP, and OTA ran before the watchdog existed, so a hung boot never resets. "
            "Arm machine.WDT before the first client call in startup().",
        )

    def test_disabled_watchdog_is_not_created(self):
        config.ENABLE_WATCHDOG = False
        created = []

        def factory(timeout):
            created.append(timeout)
            return _Watchdog(timeout)

        main.startup(factory, _Client, lambda seconds: None)
        self.assertEqual(created, [])


if __name__ == "__main__":
    unittest.main()
