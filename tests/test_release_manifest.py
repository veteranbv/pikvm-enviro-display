"""The manifest names a tag, so a change on main does not break an update."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("boot.py", "pikvm_client.py", "main.py")


class ReleaseManifest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="release-manifest-")
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        for name in ("src", "ota", "tools"):
            (self.repo / name).mkdir()
        shutil.copy(ROOT / "tools/check_manifest.py", self.repo / "tools")
        self.manifest = self.repo / "ota/manifest.json"
        self.git("init", "-q")
        for name in NAMES[:2]:
            shutil.copy(ROOT / "src" / name, self.repo / "src")
        self.commit("9.1.0")
        self.git("tag", "v9.1.0")

    def git(self, *args):
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
        )

    def commit(self, version):
        (self.repo / "src/main.py").write_text(f'VERSION = "{version}"\n')
        self.git("add", ".")
        self.git("commit", "-q", "--allow-empty", "-m", version)

    def tool(self, *args):
        run = subprocess.run(
            [sys.executable, "tools/check_manifest.py", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
        )
        return run.returncode, run.stderr

    def test_manifest_stays_valid_while_main_moves_on(self):
        self.assertEqual(self.tool("v9.1.0"), (0, ""))
        written = json.loads(self.manifest.read_text())
        self.assertEqual(written["version"], "9.1.0")
        self.assertEqual(tuple(written["files"]), NAMES)
        for name in NAMES:
            entry = written["files"][name]
            self.assertTrue(entry["url"].endswith(f"/v9.1.0/src/{name}"), entry["url"])
            digest = hashlib.sha256((self.repo / "src" / name).read_bytes()).hexdigest()
            self.assertEqual(entry["sha256"], digest)
        with (self.repo / "src/pikvm_client.py").open("a") as client:
            client.write("# changed after the release\n")
        self.commit("9.2.0")
        self.assertEqual(self.tool(), (0, ""))

    def test_manifest_that_does_not_match_its_tag_is_refused(self):
        self.tool("v9.1.0")
        good = self.manifest.read_text()
        digest = json.loads(good)["files"]["main.py"]["sha256"]
        for bad in (good.replace("/v9.1.0/", "/main/"), good.replace(digest, "0" * 64)):
            self.manifest.write_text(bad)
            code, message = self.tool()
            self.assertEqual(code, 1)
            self.assertIn("does not match tag v9.1.0", message)

    def test_release_needs_a_pushed_tag(self):
        self.commit("9.2.0")
        self.git("branch", "v9.2.0")  # A branch of that name is not a release.
        self.manifest.write_text(json.dumps({"version": "9.2.0", "files": {}}))
        for args in ((), ("v9.2.0",)):
            code, message = self.tool(*args)
            self.assertEqual(code, 1)
            self.assertIn("Push the tag first", message)

    def test_tag_with_another_version_is_refused(self):
        self.git("tag", "v9.2.0")
        code, message = self.tool("v9.2.0")
        self.assertEqual(code, 1)
        self.assertIn("says VERSION 9.1.0", message)
        self.assertFalse(self.manifest.exists())

    def test_managed_file_that_does_not_exist_is_refused(self):
        (self.repo / "src/pikvm_client.py").unlink()
        (self.repo / "src/main.py").unlink()
        code, message = self.tool()
        self.assertEqual(code, 1)
        self.assertIn("src/pikvm_client.py does not exist", message)


if __name__ == "__main__":
    unittest.main()
