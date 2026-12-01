#!/usr/bin/env python3
"""x4 sync (WP3): grades -> Lingua, Lingua due cards -> X4, then lookups (WP1).

Grades are never deleted from the device before Lingua has accepted them.
Wi-Fi (default): reader in File Transfer > Join a Network; address from X4_HOST.
USB: `x4_sync.py --usb [PORT]` with the reader plugged in on its Home screen
(needs pyserial; grades + cards only). Otherwise standard library only.
"""

import json
import os
import pathlib
import sys
import time
import urllib.error
import uuid
from datetime import date, datetime, timedelta

import x4_lookups
from x4_lookups import escape, request

# --- Lingua hooks (Repaso, lingua v2) ---------------------------------------
# Cards come from /api/pool (the iPhone app's offline path) and grades go back
# through /api/sync. A card id carries everything a grade event needs:
# "<item_id>-<r|p>-<reps>". reps is Lingua's expected_reps guard, so replaying
# a grade (or grading a card the phone already graded) comes back stale
# instead of counting twice. A new word is "<item_id>-n-0": showing it on the
# X4 introduces it (a "seen" event, like the phone's present card), whatever
# button was pressed.

REPASO_URL = os.environ.get("REPASO_URL", "http://127.0.0.1:8379")
SKILL_CODES = {"recognize": "r", "produce": "p"}
NEW_CODE = "n"
HORIZON_DAYS = 14       # dated deck: /api/pool?client=x4 (max 21), 12 cards a day incl. 3 new
GRADE_NAMES = {"good": "got_it", "again": "nope"}
SYNC_BATCH = 500        # lingua_core.api.SYNC_MAX_EVENTS
MAX_LINE_BYTES = 1000   # firmware ReviewTsv kMaxLineBytes is 1024; longer lines are skipped


def card_id(card: dict) -> str:
    if card["type"] == "present":
        return f"{card['item_id']}-{NEW_CODE}-0"
    return f"{card['item_id']}-{SKILL_CODES[card['skill']]}-{card['reps']}"


def grade_event(line: str, now: float) -> dict | None:
    """One grades.tsv line → a /api/sync grade event, or None if it is not ours."""
    parts = line.split("\t")
    if len(parts) != 3 or parts[2] not in GRADE_NAMES:
        return None
    stamp, cid, grade = parts
    try:
        item, code, reps = cid.split("-")
        t = int(stamp) or now   # no RTC on the X4: 0 means "graded before this sync"
        if code == NEW_CODE:
            return {"op": "seen", "item_id": int(item), "at": datetime.fromtimestamp(t).isoformat()}
        skill = {v: k for k, v in SKILL_CODES.items()}[code]
        return {"op": "grade", "item_id": int(item), "skill": skill, "reps": int(reps),
                "grade": GRADE_NAMES[grade], "at": datetime.fromtimestamp(t).isoformat()}
    except (ValueError, KeyError, OverflowError, OSError):
        return None


def lingua_import_grades(text: str) -> int:
    """Hand grades.tsv text (unix_time\\tcard_id\\tagain|good lines) to Repaso.
    Return the number accepted; raise on any failure that a retry could fix.
    Per-event errors and stale grades are final, so they are reported, not raised."""
    now = time.time()
    lines = [ln for ln in text.split("\n") if ln.strip()]
    events = [grade_event(ln, now) for ln in lines]
    bad = [ln for ln, ev in zip(lines, events) if ev is None]
    events = [ev for ev in events if ev is not None]
    accepted = stale = errors = 0
    for at in range(0, len(events), SYNC_BATCH):
        raw = request(REPASO_URL, "POST", "/api/sync", json_body={"events": events[at:at + SYNC_BATCH]})
        if raw is None:
            raise OSError("Repaso has no /api/sync (404)")
        for res in json.loads(raw)["results"]:
            if "error" in res:
                errors += 1
            elif res.get("stale"):
                stale += 1
            else:
                accepted += 1
    if bad or stale or errors:
        print(f"x4 sync: {len(bad)} unreadable grade lines, {stale} stale, {errors} rejected by Repaso",
              file=sys.stderr)
    return accepted


def _front_back(card: dict) -> tuple[str, str] | None:
    if card["type"] == "produce":     # gloss (or cloze sentence) → the Spanish
        return card["gloss"], card["display"]
    if card["type"] in ("recognize", "listen", "present"):
        return card["display"], card.get("answer_gloss") or card.get("gloss") or ""
    return None   # choice, minimal_pair, retell: they need the phone


def lingua_due_cards() -> list[dict]:
    """Repaso's offline pool for HORIZON_DAYS days as a dated deck: dicts with
    card_id, front, back, hint, due. `due` is the unix time of local midnight on
    the card's day (pool `day` 0 = today), so the X4 compares plain numbers and
    needs no time zones. Sorted by due; Lingua's order is kept within a day."""
    raw = request(REPASO_URL, "GET", "/api/pool", query={"days": HORIZON_DAYS, "client": "x4"})
    if raw is None:
        raise OSError("Repaso has no /api/pool (404)")
    cards = []
    for c in json.loads(raw)["cards"]:
        fb = _front_back(c) if c.get("type") == "present" or c.get("skill") in SKILL_CODES else None
        if fb is None:
            continue
        front, back = fb
        note = (c.get("note") or "").strip()
        card = {"card_id": card_id(c), "front": front, "back": f"{back} — {note}" if note else back,
                "hint": c.get("hint") or "", "due": local_midnight(int(c.get("day") or 0))}
        if len(due_tsv([card])) > MAX_LINE_BYTES:
            card["back"] = back   # ponytail: drop the example sentence before the firmware drops the card
        cards.append(card)
    cards.sort(key=lambda c: c["due"])   # stable: Lingua's order within a day
    return cards


def local_midnight(days_ahead: int) -> int:
    """Unix time of local midnight `days_ahead` days from today (DST-safe)."""
    d = date.today() + timedelta(days=days_ahead)
    return int(time.mktime((d.year, d.month, d.day, 0, 0, 0, 0, 0, -1)))


# ---------------------------------------------------------------------------


def due_tsv(cards: list[dict]) -> bytes:
    lines = []
    for c in cards:
        fields = [c["card_id"], c["front"], c["back"], c.get("hint") or ""]
        if c.get("due"):
            fields.append(str(int(c["due"])))   # 5th field; firmware before the dated deck ignores it
        lines.append("\t".join(escape(str(f)) for f in fields) + "\n")
    return "".join(lines).encode("utf-8")


def upload(base_url: str, folder: str, filename: str, data: bytes) -> None:
    boundary = uuid.uuid4().hex
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    request(base_url, "POST", "/upload", query={"path": folder}, body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})


def run(base_url: str, data_dir: pathlib.Path) -> tuple[int, int, int]:
    # 1. Grades first; delete them only after Lingua reports success.
    grades_imported = 0
    grades = x4_lookups.download(base_url, "/review/grades.tsv")
    if grades is not None:
        grades_imported = lingua_import_grades(grades.decode("utf-8", errors="replace"))
        request(base_url, "POST", "/delete", form={"path": "/review/grades.tsv"})

    # 2. Push the new deck; the old offset belongs to the old deck.
    cards = lingua_due_cards()
    request(base_url, "POST", "/delete", form={"path": "/review/due.tsv"})
    request(base_url, "POST", "/delete", form={"path": "/review/state.bin"})
    request(base_url, "POST", "/delete", form={"path": "/review/again.bin"})
    root = json.loads(request(base_url, "GET", "/api/files", query={"path": "/"}) or b"[]")
    if not any(e.get("name") == "review" and e.get("isDirectory") for e in root):
        request(base_url, "POST", "/mkdir", form={"name": "review", "path": "/"})
    upload(base_url, "/review", "due.tsv", due_tsv(cards))

    # 3. Lookups.
    lookups = x4_lookups.run(base_url, data_dir)
    return grades_imported, len(cards), lookups


def run_usb(dev, data_dir: pathlib.Path = x4_lookups.DEFAULT_DATA_DIR) -> tuple[int, int]:
    """Same order as run(), over USB serial (dev: x4_usb.X4Usb). No lookups:
    /.crosspoint is a protected path over USB, so those stay on the Wi-Fi sync."""
    clock = dev.set_clock(int(time.time()))   # first: grades written from now on carry real times
    if clock != "OK":
        print(f"x4 sync (usb): clock not set ({clock}); the X4 shows the whole deck until it is", file=sys.stderr)
    grades_imported = 0
    grades = dev.read("/review/grades.tsv")
    if grades is not None:
        # keep a copy on the Mac first: the device copy goes once Repaso has it
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / time.strftime("grades-%Y%m%d-%H%M%S.tsv")).write_bytes(grades)
        grades_imported = lingua_import_grades(grades.decode("utf-8", errors="replace"))
        dev.remove("/review/grades.tsv")

    cards = lingua_due_cards()
    dev.remove("/review/due.tsv")
    dev.remove("/review/state.bin")
    dev.remove("/review/again.bin")
    if cards:   # no cards = no due.tsv, which Review shows as "no deck"
        dev.mkdir("/review")
        dev.write("/review/due.tsv", due_tsv(cards))
    return grades_imported, len(cards)


def main_usb(port: str | None) -> int:
    import x4_usb
    try:
        dev = x4_usb.X4Usb(port)
        try:
            g, c = run_usb(dev)
        finally:
            dev.close()
    except (urllib.error.URLError, OSError) as e:
        print(f"x4 sync (usb): failed ({e}); grades.tsv stays on the device until Repaso has it.",
              file=sys.stderr)
        return 1
    print(f"grades imported: {g} · cards pushed: {c} · lookups: Wi-Fi sync only")
    return 0


def main() -> int:
    if "--usb" in sys.argv:
        i = sys.argv.index("--usb")
        port = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
        return main_usb(port)
    try:
        g, c, n = run(x4_lookups.base_url_from_env(), x4_lookups.DEFAULT_DATA_DIR)
    except NotImplementedError as e:
        print(f"x4 sync: {e}", file=sys.stderr)
        return 2
    except (urllib.error.URLError, OSError) as e:
        print(f"x4 sync: failed ({e}); grades.tsv stays on the device until Lingua has it.", file=sys.stderr)
        return 1
    print(f"grades imported: {g} · cards pushed: {c} · lookups imported: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
