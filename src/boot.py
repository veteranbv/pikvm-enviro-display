"""
OTA boot supervisor for PiKVM Pico W displays.

If a freshly applied OTA update crashes or reboots before main.py marks the
boot healthy (clearing .ota_pending), this supervisor automatically restores
the .bak copies on the next boot so a bad release cannot brick the device.

Every step replaces a file with one rename. The power can fail at any point
without leaving a file missing.
"""

import os

PENDING_FILE = ".ota_pending"
TARGET_FILE = ".ota_target"
FAILED_FILE = ".ota_failed"
MANAGED_FILES = ("boot.py", "pikvm_client.py", "main.py")


def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def _rollback():
    print("[BOOT] Previous OTA did not become healthy; rolling back")
    for name in MANAGED_FILES:
        new_file = name + ".new"
        if _exists(new_file):
            try:
                os.remove(new_file)
            except OSError:
                pass
        bak = name + ".bak"
        if _exists(bak):
            try:
                os.rename(bak, name)
                print("[BOOT] Restored", name)
            except OSError as e:
                print("[BOOT] Rollback error for", name, ":", e)
    try:
        os.remove(PENDING_FILE)
    except OSError:
        pass


def _note_failure():
    """One line per failed start. The updater gives up on a version after a few."""
    try:
        with open(TARGET_FILE, "r") as f:
            version = f.read().strip()
        with open(FAILED_FILE, "a") as f:
            f.write(version + "\n")
    except OSError:
        pass


def _start_watchdog():
    """A release that fails while loading ends at the prompt. This restarts the board, and the next boot rolls back."""
    try:
        import config
        import machine

        if getattr(config, "ENABLE_WATCHDOG", True):
            machine.WDT(timeout=8388)
    except Exception as e:
        print("[BOOT] No watchdog:", e)


def check_ota_state():
    if not _exists(PENDING_FILE):
        return
    try:
        with open(PENDING_FILE, "r") as f:
            state = f.read().strip()
    except OSError:
        return

    if state in ("booted", "applying"):
        if state == "booted":
            _note_failure()
        _rollback()
    else:
        try:
            with open(PENDING_FILE, "w") as f:
                f.write("booted")
        except OSError:
            pass
        _start_watchdog()


if __name__ == "__main__":
    check_ota_state()
