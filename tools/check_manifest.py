#!/usr/bin/env python3
"""Check ota/manifest.json against the firmware sources.

MANAGED_FILES in src/boot.py is the only list of files an OTA may replace.
The manifest, the updater, and the rollback supervisor all have to follow it.
"""

import ast
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOT = ROOT / "src" / "boot.py"
CLIENT = ROOT / "src" / "pikvm_client.py"
MAIN = ROOT / "src" / "main.py"
MANIFEST = ROOT / "ota" / "manifest.json"
RAW_URL = (
    "https://raw.githubusercontent.com/veteranbv/pikvm-enviro-display/main/src/{name}"
)
WRITE_CMD = "python3 tools/check_manifest.py --write"


def die(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def assignment(path, name):
    tree = ast.parse(path.read_text(), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    die("%s has no %s assignment. Add it as a literal in that file." % (path.relative_to(ROOT), name))


def assigned_names(path):
    tree = ast.parse(path.read_text(), filename=str(path))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return names, tree


def uses_boot_attr(tree, attr):
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == attr:
            if isinstance(node.value, ast.Name) and node.value.id == "boot":
                return True
    return False


def imports_module(tree, module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module:
                    return True
        if isinstance(node, ast.ImportFrom) and node.module == module:
            return True
    return False


def load_sources():
    managed = assignment(BOOT, "MANAGED_FILES")
    if not isinstance(managed, tuple) or not managed or not all(isinstance(n, str) for n in managed):
        die("MANAGED_FILES in src/boot.py must be a tuple of filename strings.")
    if "boot.py" not in managed:
        die(
            "MANAGED_FILES omits boot.py, so a bad OTA of the supervisor cannot roll back "
            "(commit c86b934). Add boot.py to MANAGED_FILES in src/boot.py."
        )
    if "config.py" in managed:
        die("config.py holds device secrets and must not be in MANAGED_FILES.")
    pending = assignment(BOOT, "PENDING_FILE")
    if pending != ".ota_pending":
        die('PENDING_FILE in src/boot.py must be ".ota_pending".')

    version = assignment(MAIN, "VERSION")
    if not isinstance(version, str) or not version.strip():
        die('VERSION in src/main.py must be a non-empty string.')

    names, tree = assigned_names(CLIENT)
    own_list = names.intersection({"OTA_ALLOWED_FILES", "MANAGED_FILES", "PENDING_FILE"})
    if own_list:
        die(
            "src/pikvm_client.py defines %s. Delete it and use boot.MANAGED_FILES and boot.PENDING_FILE."
            % ", ".join(sorted(own_list))
        )
    if not imports_module(tree, "boot"):
        die("src/pikvm_client.py must import boot.")
    if not uses_boot_attr(tree, "MANAGED_FILES") or not uses_boot_attr(tree, "PENDING_FILE"):
        die("src/pikvm_client.py must use boot.MANAGED_FILES and boot.PENDING_FILE.")

    boot_tree = ast.parse(BOOT.read_text(), filename=str(BOOT))
    if imports_module(boot_tree, "pikvm_client"):
        die("src/boot.py must not import pikvm_client. The supervisor has to run when that file is the broken update.")

    return managed, version


def expected_manifest(managed, version):
    files = {}
    for name in managed:
        path = ROOT / "src" / name
        if not path.is_file():
            die("MANAGED_FILES lists %s but src/%s does not exist." % (name, name))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        files[name] = {"url": RAW_URL.format(name=name), "sha256": digest}
    return {"version": version, "files": files}


def main():
    write = "--write" in sys.argv[1:]
    managed, version = load_sources()
    expected = expected_manifest(managed, version)
    actual = json.loads(MANIFEST.read_text()) if MANIFEST.is_file() else None
    if actual != expected:
        if not write:
            die(
                "ota/manifest.json does not match src (version, file set, url, or sha256).\n"
                "MANAGED_FILES in src/boot.py is the file list. VERSION in src/main.py is the version.\n"
                "Fix the sources, then run: %s" % WRITE_CMD
            )
        MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST.write_text(json.dumps(expected, indent=2) + "\n")
        print("wrote %s" % MANIFEST.relative_to(ROOT))
        return
    if write:
        print("%s already matches" % MANIFEST.relative_to(ROOT))


if __name__ == "__main__":
    main()
