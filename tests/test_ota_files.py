"""OTA replaces a file only when boot.py can restore it."""

import contextlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

# pikvm_client imports the MicroPython modules at import time. The tests never
# open a socket. They replace the network methods on the instance.
if "ubinascii" not in sys.modules:
    import binascii

    ubinascii = types.ModuleType("ubinascii")
    ubinascii.hexlify = binascii.hexlify
    ubinascii.b2a_base64 = binascii.b2a_base64
    sys.modules["ubinascii"] = ubinascii

if "machine" not in sys.modules:
    machine = types.ModuleType("machine")
    machine.resets = 0

    def reset():
        machine.resets += 1

    machine.reset = reset
    machine.WDT = lambda timeout=8000: None
    sys.modules["machine"] = machine
else:
    machine = sys.modules["machine"]

if "network" not in sys.modules:
    network = types.ModuleType("network")
    network.STA_IF = 0

    class WLAN:
        def __init__(self, mode):
            self.mode = mode

        def isconnected(self):
            return False

    network.WLAN = WLAN
    sys.modules["network"] = network

if "ntptime" not in sys.modules:
    sys.modules["ntptime"] = types.ModuleType("ntptime")

import boot
import pikvm_client


class OtaFilesTest(unittest.TestCase):
    def test_manifest_matches_boot_list(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "check_manifest.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            result.returncode,
            0,
            result.stderr or result.stdout,
        )

    def test_unhealthy_second_boot_restores_every_replaced_file(self):
        published = json.loads((ROOT / "ota" / "manifest.json").read_text())
        published_names = list(published["files"])
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            original = {}
            for name in published_names:
                payload = ("old " + name).encode()
                (tmp / name).write_bytes(payload)
                original[name] = payload
            (tmp / "config.py").write_bytes(b"secret")

            files = {}
            for name in published_names + ["config.py"]:
                files[name] = {
                    "url": "https://example.invalid/src/" + name,
                    "sha256": "unused",
                }
            body = json.dumps({"version": "9.9.9", "files": files}).encode()

            class Config:
                OTA_MANIFEST_URL = "https://example.invalid/ota/manifest.json"

            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                if not hasattr(__import__("time"), "sleep_ms"):
                    __import__("time").sleep_ms = lambda ms: None
                machine.resets = 0
                client = pikvm_client.PiKVMClient(Config(), "2.0.0")
                client.ensure_wifi = lambda max_attempts=20: True
                client.http_request = lambda method, url, headers=None, verify=True, ca_file=None: (
                    200,
                    body,
                )

                def download(url, dest_path, expected_sha256, verify, ca_file):
                    with open(dest_path, "wb") as handle:
                        handle.write(b"new " + os.path.basename(dest_path).encode())
                    return True

                client._download_verified_file = download
                with contextlib.redirect_stdout(io.StringIO()):
                    applied = client.check_ota()
                changed = {
                    name
                    for name in published_names + ["config.py"]
                    if (tmp / name).read_bytes() != (b"secret" if name == "config.py" else original[name])
                }
                self.assertTrue(applied)
                self.assertEqual(machine.resets, 1)
                self.assertEqual(set(changed), set(published_names))
                self.assertEqual((tmp / "config.py").read_bytes(), b"secret")

                updated = {name: (tmp / name).read_bytes() for name in changed}
                self._run_boot(tmp)
                pending = (tmp / boot.PENDING_FILE).read_text().strip()
                self.assertEqual(pending, "booted")
                for name in changed:
                    self.assertEqual((tmp / name).read_bytes(), updated[name], name)

                self._run_boot(tmp)
                for name in changed:
                    self.assertEqual(
                        (tmp / name).read_bytes(),
                        original[name],
                        "%s was replaced by OTA and not restored. "
                        "MANAGED_FILES in src/boot.py is the only file list, and rollback must walk it."
                        % name,
                    )
                self.assertFalse((tmp / boot.PENDING_FILE).exists())
                self.assertEqual((tmp / "config.py").read_bytes(), b"secret")
            finally:
                os.chdir(cwd)

    def test_importing_supervisor_does_not_roll_back(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            for name in boot.MANAGED_FILES:
                (tmp / name).write_bytes(b"new")
                (tmp / (name + ".bak")).write_bytes(b"old")
            (tmp / boot.PENDING_FILE).write_text("booted")
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                importlib.reload(boot)
            finally:
                os.chdir(cwd)
            for name in boot.MANAGED_FILES:
                self.assertEqual(
                    (tmp / name).read_bytes(),
                    b"new",
                    "import boot rolled %s back. Keep check_ota_state() under if __name__ == '__main__'."
                    % name,
                )

    def test_readme_copy_steps_match_firmware_files(self):
        readme = (ROOT / "README.md").read_text()
        copy_blocks = [
            block
            for block in re.findall(r"```bash\n(.*?)```", readme, re.S)
            if "mpremote cp src/" in block
        ]
        self.assertTrue(copy_blocks, "README.md has no mpremote cp src/ block.")
        required = ["src/boot.py", "src/pikvm_client.py", "src/main.py", "src/config.py"]
        for block in copy_blocks:
            missing = [name for name in required if name not in block]
            self.assertFalse(
                missing,
                "README.md mpremote block omits %s. One install block must copy every firmware file."
                % ", ".join(missing),
            )

        trees = [
            block
            for block in re.findall(r"```text\n(.*?)```", readme, re.S)
            if "pikvm-enviro-display/" in block
        ]
        self.assertEqual(len(trees), 1, "README.md needs one project-structure tree.")
        for name in ("boot.py", "pikvm_client.py", "main.py", "config.py", "manifest.json"):
            self.assertIn(name, trees[0], "Project structure omits %s." % name)

    def test_verified_tls_fails_closed_without_ca(self):
        with self.assertRaises(OSError):
            pikvm_client._load_ssl_context(True, None)
        with self.assertRaises(OSError):
            pikvm_client._load_ssl_context(True, "missing-ca.der")

    def test_swap_crash_keeps_pending_marker_for_rollback(self):
        name = "main.py"
        original = b"old main"
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / name).write_bytes(original)

            class Config:
                OTA_MANIFEST_URL = "https://example.invalid/ota/manifest.json"

            body = json.dumps({
                "version": "9.9.9",
                "files": {
                    name: {
                        "url": "https://example.invalid/src/" + name,
                        "sha256": "unused",
                    }
                },
            }).encode()
            renames = {"n": 0}
            real_rename = pikvm_client.os.rename

            def rename(src, dst):
                renames["n"] += 1
                if renames["n"] == 1:
                    real_rename(src, dst)
                    return
                raise OSError("power loss")

            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                if not hasattr(__import__("time"), "sleep_ms"):
                    __import__("time").sleep_ms = lambda ms: None
                client = pikvm_client.PiKVMClient(Config(), "2.0.2")
                client.ensure_wifi = lambda max_attempts=20: True
                client.http_request = lambda method, url, headers=None, verify=True, ca_file=None: (
                    200,
                    body,
                )

                def download(url, dest_path, expected_sha256, verify, ca_file):
                    with open(dest_path, "wb") as handle:
                        handle.write(b"new main")
                    return True

                client._download_verified_file = download
                pikvm_client.os.rename = rename
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(OSError):
                        client.check_ota()
            finally:
                pikvm_client.os.rename = real_rename
                os.chdir(cwd)

            pending = tmp / boot.PENDING_FILE
            self.assertTrue(
                pending.is_file(),
                "Write %s before replacing files. A crash mid-swap must still be able to roll back."
                % boot.PENDING_FILE,
            )
            self.assertEqual(pending.read_text().strip(), "new")
            self.assertEqual((tmp / (name + ".bak")).read_bytes(), original)

            restored = False
            for _ in range(2):
                self._run_boot(tmp)
                if (tmp / name).is_file() and (tmp / name).read_bytes() == original and not pending.exists():
                    restored = True
                    break
            self.assertTrue(
                restored,
                "A crash mid-swap left %s unrestored. The pending marker has to be written before the rename."
                % name,
            )

    def _run_boot(self, tmp):
        result = subprocess.run(
            [sys.executable, str(SRC / "boot.py")],
            cwd=tmp,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
