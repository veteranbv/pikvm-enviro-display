"""
OTA boot supervisor for PiKVM Pico W displays.

If a freshly applied OTA update crashes or reboots before main.py marks the
boot healthy (clearing .ota_pending), this supervisor automatically restores
the .bak copies on the next boot so a bad release cannot brick the device.
"""

import os

PENDING_FILE = ".ota_pending"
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
        bak = name + ".bak"
        if _exists(bak):
            try:
                if _exists(name):
                    os.remove(name)
                os.rename(bak, name)
                print("[BOOT] Restored", name)
            except OSError as e:
                print("[BOOT] Rollback error for", name, ":", e)
    try:
        os.remove(PENDING_FILE)
    except OSError:
        pass


def check_ota_state():
    if not _exists(PENDING_FILE):
        return
    try:
        with open(PENDING_FILE, "r") as f:
            state = f.read().strip()
    except OSError:
        return

    if state == "booted":
        _rollback()
    else:
        try:
            with open(PENDING_FILE, "w") as f:
                f.write("booted")
        except OSError:
            pass


if __name__ == "__main__":
    check_ota_state()
