"""Cut the power at every file step of an update. The board must start with one complete version."""

import builtins
import contextlib
import importlib
import io
import json
import os
import runpy
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
FILES = ("boot.py", "pikvm_client.py", "main.py")


def _load_client():
    import binascii

    def count_reset():
        sys.modules["machine"].resets += 1

    # The other test files use these stubs too when this file is loaded first.
    stubs = {
        "machine": {"resets": 0, "reset": count_reset, "WDT": lambda timeout=8000: None},
        "network": {"STA_IF": 0, "WLAN": lambda _mode: None},
        "ntptime": {},
        "ubinascii": {"b2a_base64": binascii.b2a_base64, "hexlify": binascii.hexlify},
    }
    for name, attributes in stubs.items():
        if name not in sys.modules:
            module = types.ModuleType(name)
            module.__dict__.update(attributes)
            sys.modules[name] = module
    return importlib.import_module("pikvm_client")


pikvm_client = _load_client()


class PowerCut(BaseException):
    pass


class Reset(BaseException):
    pass


def reset():
    raise Reset


class Power:
    """Counts file changes and cuts the power at the chosen one."""

    def __init__(self, cut_at=None):
        self.steps, self.cut_at = 0, cut_at
        self.real = {"open": open, "rename": os.rename, "remove": os.remove}

    def step(self):
        self.steps += 1
        if self.steps == self.cut_at:
            raise PowerCut

    def change(self, name):
        def run(*args):
            self.step()
            return self.real[name](*args)

        return run

    def open(self, path, mode="r", *args, **kwargs):
        if mode[0] in "wa" and not os.path.isabs(path):
            self.step()  # Cut before the file exists.
            handle = self.real["open"](path, mode, *args, **kwargs)
            try:
                self.step()  # Cut while it is still empty or unchanged.
            except PowerCut:
                handle.close()
                raise
            return handle
        return self.real["open"](path, mode, *args, **kwargs)

    @contextlib.contextmanager
    def on(self):
        with (
            mock.patch.object(builtins, "open", self.open),
            mock.patch.object(os, "rename", self.change("rename")),
            mock.patch.object(os, "remove", self.change("remove")),
        ):
            yield


class PowerCutTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        self.watchdogs = []
        wlan = types.SimpleNamespace(isconnected=lambda: True)
        config = types.ModuleType("config")
        for target, name, value in (
            (sys.modules["machine"], "reset", reset),
            (sys.modules["machine"], "WDT", lambda timeout: self.watchdogs.append(timeout)),
            (sys.modules["network"], "WLAN", lambda _mode: wlan),
            (time, "sleep_ms", lambda _ms: None),
        ):
            patch = mock.patch.object(target, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.dict(sys.modules, config=config)
        patch.start()
        self.addCleanup(patch.stop)
        self.config = config
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def install(self, version, leftovers=None):
        for entry in os.listdir():
            os.remove(entry)
        for name in FILES:
            Path(name).write_text("%s %s" % (version, name))
            if leftovers:
                Path(name + ".bak").write_text("%s %s" % (leftovers, name))

    def versions(self):
        """The version of each file. A missing file raises FileNotFoundError."""
        return [Path(name).read_text().split(" ")[0] for name in FILES]

    def boot(self):
        runpy.run_path(str(ROOT / "src" / "boot.py"), run_name="__main__")

    def update(self, running="2", offered="3", names=FILES, downloads=True):
        """The running version checks for updates. True if it installed one and restarted."""
        client = pikvm_client.PiKVMClient(
            types.SimpleNamespace(OTA_MANIFEST_URL="https://ota.invalid/manifest.json"), running
        )
        files = {n: {"url": "https://ota.invalid/" + n, "sha256": "0"} for n in names}
        manifest = json.dumps({"version": offered, "files": files}).encode()
        client.http_request = lambda *args, **kwargs: (200, manifest)

        def download(url, destination, *args, **kwargs):
            with open(destination, "w") as handle:
                handle.write("%s %s" % (offered, url.rsplit("/", 1)[1]))
            return downloads

        client._download_verified_file = download
        try:
            self.assertFalse(client.check_ota(), "went on without a restart")
            return False
        except Reset:
            return True

    def cut_everywhere(self, prepare, action):
        """Repeat prepare() and action(), each time with the cut one step later."""
        cuts = 0
        for leftovers in (None, "1"):
            for cut_at in range(1, 200):
                self.install("2", leftovers)
                prepare()
                try:
                    with Power(cut_at).on():
                        action()
                    break
                except PowerCut:
                    cuts += 1
                for start in (1, 2, 3):
                    with self.subTest(leftovers=leftovers, cut_at=cut_at, start=start):
                        self.versions()
                        self.boot()
                        self.assertEqual(len(set(self.versions())), 1, self.versions())
        return cuts

    def test_a_cut_during_the_update(self):
        self.assertGreater(self.cut_everywhere(lambda: None, self.update), 20)

    def test_a_cut_while_the_new_version_is_confirmed(self):
        def prepare():
            self.update()
            self.boot()

        cuts = self.cut_everywhere(prepare, pikvm_client.PiKVMClient.mark_healthy)
        self.assertGreater(cuts, 5)

    def test_a_cut_during_the_rollback(self):
        def prepare():
            self.update()
            self.boot()

        self.assertGreater(self.cut_everywhere(prepare, self.boot), 5)

    def test_a_release_that_never_gets_healthy_is_tried_three_times(self):
        self.install("2")
        for attempt in range(3):
            self.assertTrue(self.update(), attempt)
            self.boot()
            self.assertEqual(self.versions(), ["3"] * 3)
            self.boot()
            self.assertEqual(self.versions(), ["2"] * 3)
        self.assertFalse(self.update())
        pikvm_client.PiKVMClient.mark_healthy()  # The old version runs fine.
        self.assertFalse(self.update(), "offered again after the old version was healthy")
        self.assertTrue(self.update(offered="4"), "the next release is a new chance")
        self.boot()
        pikvm_client.PiKVMClient.mark_healthy()
        self.boot()
        self.assertEqual(self.versions(), ["4"] * 3)
        self.assertEqual(sorted(os.listdir()), sorted((*FILES, ".ota_target")))

    def test_a_rollback_ignores_backups_of_an_older_update(self):
        self.install("2", leftovers="1")
        self.update(names=("main.py",))
        self.boot()
        self.boot()
        self.assertEqual(self.versions(), ["2"] * 3)

    def test_the_next_release_does_not_replace_the_last_good_backup(self):
        for named in (True, False):  # 2.0.2 does not write .ota_target when it installs a release.
            with self.subTest(named=named):
                self.install("2")
                self.update()
                if not named:
                    os.remove(".ota_target")
                self.boot()  # 3 runs and never gets healthy.
                self.assertTrue(self.update(running="3", offered="4"), "restarts")
                self.assertFalse([name for name in os.listdir() if name.endswith(".new")])
                self.boot()
                self.assertEqual(self.versions(), ["2"] * 3)
                self.assertEqual(pikvm_client.PiKVMClient._failed_starts("3"), int(named))
                self.assertTrue(self.update(offered="4"))
                self.boot()
                self.assertEqual(self.versions(), ["4"] * 3)
                self.boot()  # 4 does not get healthy either.
                self.assertEqual(self.versions(), ["2"] * 3)

    def test_a_cut_while_the_next_release_is_offered(self):
        def prepare():
            self.update()
            self.boot()

        cuts = self.cut_everywhere(prepare, lambda: self.update(running="3", offered="4"))
        self.assertGreater(cuts, 5)

    def test_a_next_release_that_cannot_be_downloaded_changes_nothing(self):
        self.install("2")
        self.update()
        self.boot()
        self.assertFalse(self.update(running="3", offered="4", downloads=False))
        self.assertEqual(self.versions(), ["3"] * 3)
        pikvm_client.PiKVMClient.mark_healthy()
        self.boot()
        self.assertEqual(self.versions(), ["3"] * 3)

    def test_a_release_that_reports_the_old_version_gets_to_run(self):
        """It was installed again on every start and never reached its first poll."""
        self.install("2")
        self.assertTrue(self.update())
        self.boot()
        self.assertFalse(self.update(running="2", offered="3"))
        pikvm_client.PiKVMClient.mark_healthy()
        self.boot()
        self.assertEqual(self.versions(), ["3"] * 3)

    def test_a_failed_swap_is_rolled_back_and_tried_three_times(self):
        real_rename = os.rename
        for failing in FILES:

            def rename(source, target):
                if target == failing:
                    raise OSError(5, "flash error")
                real_rename(source, target)

            self.install("2")
            for attempt in range(3):
                with self.subTest(failing=failing, attempt=attempt):
                    with mock.patch.object(os, "rename", rename):
                        self.assertTrue(self.update(), "must restart, not go on polling")
                    self.boot()
                    self.assertEqual(self.versions(), ["2"] * 3)
                    pikvm_client.PiKVMClient.mark_healthy()
            self.assertFalse(self.update())

    def test_a_power_cut_is_not_the_fault_of_the_release(self):
        self.install("2")
        Path(".ota_target").write_text("3")
        Path(".ota_pending").write_text("applying")
        self.boot()
        self.assertFalse(Path(".ota_failed").exists())

    def test_only_the_first_start_of_a_release_gets_the_early_watchdog(self):
        self.install("2")
        self.boot()
        self.assertEqual(self.watchdogs, [], "a normal start")
        self.update()
        self.boot()
        self.assertEqual(len(self.watchdogs), 1, "a release that cannot load has to restart")
        self.assertLessEqual(self.watchdogs[0], 8388, "the RP2040 maximum")
        self.boot()
        self.assertEqual(len(self.watchdogs), 1, "the rollback")
        self.config.ENABLE_WATCHDOG = False
        self.update()
        self.boot()
        self.assertEqual(len(self.watchdogs), 1, "turned off in config.py")

    def test_a_full_flash_leaves_the_running_version_alone(self):
        self.install("2")
        with mock.patch.object(
            pikvm_client.PiKVMClient, "_back_up", side_effect=OSError(28, "no space")
        ):
            self.assertFalse(self.update())
        self.assertEqual(sorted(os.listdir()), sorted(FILES))
        self.assertEqual(self.versions(), ["2"] * 3)


if __name__ == "__main__":
    unittest.main()
