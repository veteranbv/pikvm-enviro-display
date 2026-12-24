#!/usr/bin/env python3
"""Check the firmware sources, and ota/manifest.json against its release tag.

MANAGED_FILES in src/boot.py is the only list of files an OTA may replace.
The manifest, the updater, and the rollback supervisor all have to follow it.

Displays install the files that the manifest names. Its links point at a
version tag, so a change on main reaches a display only with the next release.

    python3 tools/check_manifest.py           check (CI does this)
    python3 tools/check_manifest.py v2.0.3    write the manifest from that tag
"""

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOT = ROOT / "src" / "boot.py"
CLIENT = ROOT / "src" / "pikvm_client.py"
MAIN = ROOT / "src" / "main.py"
MANIFEST = ROOT / "ota" / "manifest.json"
RAW_URL = "https://raw.githubusercontent.com/veteranbv/pikvm-enviro-display/{tag}/src/{name}"
# Published before releases had tags. Its links point at main.
UNTAGGED = "2.0.2"


def die(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def literal(text, name):
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    die("No %s assignment. Add it as a literal at the top level of its file." % name)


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


def check_sources():
    managed = literal(BOOT.read_text(), "MANAGED_FILES")
    if not isinstance(managed, tuple) or not managed or not all(isinstance(n, str) for n in managed):
        die("MANAGED_FILES in src/boot.py must be a tuple of filename strings.")
    if "boot.py" not in managed:
        die(
            "MANAGED_FILES omits boot.py, so a bad OTA of the supervisor cannot roll back "
            "(commit c86b934). Add boot.py to MANAGED_FILES in src/boot.py."
        )
    if "config.py" in managed:
        die("config.py holds device secrets and must not be in MANAGED_FILES.")
    for name in managed:
        if not (ROOT / "src" / name).is_file():
            die("MANAGED_FILES lists %s but src/%s does not exist." % (name, name))
    pending = literal(BOOT.read_text(), "PENDING_FILE")
    if pending != ".ota_pending":
        die('PENDING_FILE in src/boot.py must be ".ota_pending".')

    version = literal(MAIN.read_text(), "VERSION")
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


def source(tag, name):
    shown = subprocess.run(
        ["git", "show", f"refs/tags/{tag}:src/{name}"], cwd=ROOT, capture_output=True
    )
    if shown.returncode:
        die(f"No src/{name} at tag {tag}. Push the tag first, then run: git fetch --tags")
    return shown.stdout


def released(tag):
    version = literal(source(tag, "main.py"), "VERSION")
    if tag != f"v{version}":
        die(
            f"src/main.py at tag {tag} says VERSION {version}. "
            "A display would install that release again and again."
        )
    files = {}
    for name in literal(source(tag, "boot.py"), "MANAGED_FILES"):
        digest = hashlib.sha256(source(tag, name)).hexdigest()
        files[name] = {"url": RAW_URL.format(tag=tag, name=name), "sha256": digest}
    return {"version": version, "files": files}


def main():
    check_sources()
    if len(sys.argv) > 1:
        MANIFEST.write_text(json.dumps(released(sys.argv[1]), indent=2) + "\n")
        return
    manifest = json.loads(MANIFEST.read_text())
    version = manifest["version"]
    if version != UNTAGGED and manifest != released(f"v{version}"):
        die(
            f"ota/manifest.json does not match tag v{version}. "
            f"Run: python3 tools/check_manifest.py v{version}"
        )


if __name__ == "__main__":
    main()
