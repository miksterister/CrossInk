#!/usr/bin/env python3
"""Sync the X4 once each time it is plugged in. Run every minute by launchd
(tools/com.michael.x4-sync.plist).

- Finds the X4 by USB vendor/product id (ESP32-C3 USB Serial/JTAG), so other
  /dev/cu.usbmodem* devices (the Arduino R4) are never sent file commands.
- One sync per plug-in: a state file remembers that this connection is done;
  it is cleared as soon as the X4 is gone (unplugged or asleep).
- Off the Home screen the X4 refuses file transfers: say so once, retry next run.
- Every outcome is a macOS notification; details go to the launchd log.
"""

import json
import pathlib
import subprocess
import sys
import time

import x4_lookups
import x4_sync
import x4_usb

X4_IDS = {(0x303A, 0x1001)}   # Espressif USB Serial/JTAG (the X4's ESP32-C3)
STATE = x4_lookups.DEFAULT_DATA_DIR / "autosync.json"


def find_x4() -> str | None:
    from serial.tools import list_ports
    for p in sorted(list_ports.comports(), key=lambda p: p.device):
        if (p.vid, p.pid) in X4_IDS and p.device.startswith("/dev/cu."):
            return p.device
    return None


def load_state(path: pathlib.Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def save_state(path: pathlib.Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


def notify(text: str):
    print(time.strftime("%F %T"), text, flush=True)
    script = f'display notification {json.dumps(text)} with title "X4 sync"'
    subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def flashing() -> bool:
    """A firmware upload (esptool, via pio) owns the serial port: sending sync commands
    into it would break the flash."""
    return subprocess.run(["pgrep", "-f", "esptool"], capture_output=True).returncode == 0


def tick(port_finder=find_x4, sync=None, state_path: pathlib.Path = STATE, say=notify,
         is_flashing=flashing) -> str:
    """One launchd run. Returns what happened: absent, flashing, done, synced, not_home or failed."""
    if is_flashing():
        return "flashing"
    state = load_state(state_path)
    port = port_finder()
    if port is None:
        if state:
            save_state(state_path, {})   # unplugged or asleep: the next connection syncs again
        return "absent"
    if state.get("synced"):
        return "done"

    try:
        if sync is None:
            dev = x4_usb.X4Usb(port)
            try:
                grades, cards, words = x4_sync.run_usb(dev)
            finally:
                dev.close()
        else:
            grades, cards, words = sync(port)
    except Exception as e:   # noqa: BLE001 — every failure must reach a notification
        if "not_on_home" in str(e):
            if not state.get("told_home"):
                say("Go to the Home screen on the X4 to sync.")
            save_state(state_path, {"told_home": True})
            return "not_home"
        if not state.get("told_error"):
            say(f"Sync failed: {e}. Grades stay on the X4.")
        save_state(state_path, {"told_error": True})
        return "failed"

    save_state(state_path, {"synced": True, "at": int(time.time())})
    extra = f", {words} words to WordDex" if words else ""
    say(f"Synced: {grades} grades in, {cards} cards out{extra}. You can unplug.")
    return "synced"


if __name__ == "__main__":
    print(time.strftime("%F %T"), tick(), flush=True) if "-v" in sys.argv else tick()
