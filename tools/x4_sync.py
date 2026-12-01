#!/usr/bin/env python3
"""x4 sync (WP3): grades -> Lingua, Lingua due cards -> X4, then lookups (WP1).

Grades are never deleted from the device before Lingua has accepted them.
Wi-Fi (default): reader in File Transfer > Join a Network; address from X4_HOST.
USB: `x4_sync.py --usb [PORT]` with the reader plugged in on its Home screen
(needs pyserial; grades + cards only). Otherwise standard library only.
"""

import hashlib
import io
import json
import os
import re
import pathlib
import sys
import time
import urllib.error
import urllib.request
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
MINGALA_URL = os.environ.get("MINGALA_URL", "http://127.0.0.1:8378")
# Card id prefix -> lingua server. Mingala (Burmese) runs the same lingua core as
# Repaso, so its cards and grades take the same path; "my59-p-2" is Mingala item 59.
SOURCES = {"": REPASO_URL, "my": MINGALA_URL}
SKILL_CODES = {"recognize": "r", "produce": "p"}
NEW_CODE = "n"
HORIZON_DAYS = 14       # dated deck: /api/pool?client=x4 (max 21), 12 cards a day incl. 3 new
GRADE_NAMES = {"good": "got_it", "again": "nope"}
SYNC_BATCH = 500        # lingua_core.api.SYNC_MAX_EVENTS
MAX_LINE_BYTES = 1000   # firmware ReviewTsv kMaxLineBytes is 1024; longer lines are skipped
WORDDEX_URL = os.environ.get("WORDDEX_URL", "http://127.0.0.1:8377")
WORDDEX_PATH = "/review/worddex.tsv"   # src/util/WordDexQueue.h

# The X4's fonts have no Burmese and its renderer can't shape it (vowel signs that
# draw before their consonant, stacked letters), so a card field with Burmese in it
# is drawn here as a 1-bit BMP and shipped as "img:<name>" (ReviewActivity draws it).
MYANMAR = re.compile("[\u1000-\u109f\ua9e0-\ua9ff\uaa60-\uaa7f]")
PICTURE_FONT = "/System/Library/Fonts/Supplemental/Myanmar Sangam MN.ttc"   # shapes Burmese, has Latin
PICTURE_BOLD, PICTURE_REGULAR = 1, 0   # faces in the .ttc: script lines bold (regular is thin on e-ink)
PICTURE_WIDTH = 440   # X4 portrait width 480 minus 2 × theme contentSidePadding (20)
PICTURE_SIZES = {"front": 34, "back": 28, "hint": 22}   # px; roughly the X4's UI_12 / UI_10 / small fonts
IMG_DIR = "/review/img"
# One deck folder per source (ReviewActivity picks between them); grades.tsv stays shared.
DECK_DIRS = {"": "/review", "my": "/review/my"}


def split_decks(cards: list[dict]) -> dict[str, list[dict]]:
    """{deck folder: its cards}, every folder present (an empty list = remove that deck)."""
    return {folder: [c for c in cards if split_source(c["card_id"])[0] == prefix]
            for prefix, folder in DECK_DIRS.items()}


def card_id(card: dict, prefix: str = "") -> str:
    if card["type"] == "present":
        return f"{prefix}{card['item_id']}-{NEW_CODE}-0"
    return f"{prefix}{card['item_id']}-{SKILL_CODES[card['skill']]}-{card['reps']}"


def split_source(cid: str) -> tuple[str, str]:
    """"my59-p-2" -> ("my", "59-p-2"); a Repaso id has no prefix."""
    m = re.match(r"[A-Za-z]*", cid)
    return m.group(0), cid[m.end():]


def grade_event(line: str, now: float) -> dict | None:
    """One grades.tsv line → a /api/sync grade event, or None if it is not ours."""
    parts = line.split("\t")
    if len(parts) != 3 or parts[2] not in GRADE_NAMES:
        return None
    stamp, cid, grade = parts
    try:
        item, code, reps = split_source(cid)[1].split("-")
        t = int(stamp) or now   # no RTC on the X4: 0 means "graded before this sync"
        if code == NEW_CODE:
            return {"op": "seen", "item_id": int(item), "at": datetime.fromtimestamp(t).isoformat()}
        skill = {v: k for k, v in SKILL_CODES.items()}[code]
        return {"op": "grade", "item_id": int(item), "skill": skill, "reps": int(reps),
                "grade": GRADE_NAMES[grade], "at": datetime.fromtimestamp(t).isoformat()}
    except (ValueError, KeyError, OverflowError, OSError):
        return None


def lingua_import_grades(text: str) -> int:
    """Hand grades.tsv text (unix_time\\tcard_id\\tagain|good lines) to Repaso and
    Mingala, each grade to the server its card id names. Return the number accepted;
    raise on any failure that a retry could fix (a replay comes back stale, so
    re-sending grades one server already took is harmless). Per-event errors and
    stale grades are final, so they are reported, not raised."""
    now = time.time()
    lines = [ln for ln in text.split("\n") if ln.strip()]
    by_source: dict[str, list[dict]] = {}
    bad = 0
    for ln in lines:
        ev = grade_event(ln, now)
        prefix = split_source(ln.split("\t")[1])[0] if ev else None
        if ev is None or prefix not in SOURCES:
            bad += 1
        else:
            by_source.setdefault(prefix, []).append(ev)
    accepted = stale = errors = 0
    for prefix, events in by_source.items():
        for at in range(0, len(events), SYNC_BATCH):
            raw = request(SOURCES[prefix], "POST", "/api/sync", json_body={"events": events[at:at + SYNC_BATCH]})
            if raw is None:
                raise OSError(f"{SOURCES[prefix]} has no /api/sync (404)")
            for res in json.loads(raw)["results"]:
                if "error" in res:
                    errors += 1
                elif res.get("stale"):
                    stale += 1
                else:
                    accepted += 1
    if bad or stale or errors:
        print(f"x4 sync: {bad} unreadable grade lines, {stale} stale, {errors} rejected by lingua",
              file=sys.stderr)
    return accepted


def _front_back(card: dict) -> tuple[str, str] | None:
    if card["type"] == "produce":     # gloss (or cloze sentence) → the Spanish
        return card["gloss"], card["display"]
    if card["type"] in ("recognize", "listen", "present"):
        return card["display"], card.get("answer_gloss") or card.get("gloss") or ""
    return None   # choice, minimal_pair, retell: they need the phone


def _pool(base_url: str) -> list[dict]:
    try:
        raw = request(base_url, "GET", "/api/pool", query={"days": HORIZON_DAYS, "client": "x4"})
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        # ponytail: a lingua server started before client=x4 existed caps days at 4; restart it for 14
        raw = request(base_url, "GET", "/api/pool", query={"days": 4})
    if raw is None:
        raise OSError(f"{base_url} has no /api/pool (404)")
    return json.loads(raw)["cards"]


def lingua_due_cards() -> list[dict]:
    """Repaso's and Mingala's offline pools for HORIZON_DAYS days as one dated
    deck: dicts with card_id, front, back, hint, due. `due` is the unix time of
    local midnight on the card's day (pool `day` 0 = today), so the X4 compares
    plain numbers and needs no time zones. Sorted by due; within a day Spanish
    comes first, then Burmese, each in Lingua's order."""
    cards = []
    for prefix, base_url in SOURCES.items():
        for c in _pool(base_url):
            card = _deck_card(c, prefix)
            if card:
                cards.append(card)
    cards.sort(key=lambda c: c["due"])   # stable: Lingua's order within a day
    return cards


def _deck_card(c: dict, prefix: str) -> dict | None:
    fb = _front_back(c) if c.get("type") == "present" or c.get("skill") in SKILL_CODES else None
    if fb is None:
        return None
    front, back = fb
    # Mingala's romanization goes on its own line under the script, on whichever side shows it.
    reading, display = (c.get("reading") or "").strip(), c.get("display") or ""
    if reading and reading != display and MYANMAR.search(display):
        if front == display:
            front = f"{display}\n{reading}"
        elif back == display:
            back = f"{display}\n{reading}"
    note = (c.get("note") or "").strip()
    sep = "\n" if MYANMAR.search(back) else " — "   # a picture can break lines; the X4's text can't
    card = {"card_id": card_id(c, prefix), "front": front, "back": f"{back}{sep}{note}" if note else back,
            "hint": c.get("hint") or "", "due": local_midnight(int(c.get("day") or 0))}
    if len(due_tsv([card])) > MAX_LINE_BYTES:
        card["back"] = back   # ponytail: drop the example sentence before the firmware drops the card
    return card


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


def render_picture(text: str, size: int) -> bytes:
    """`text` as a centred, word-wrapped 1-bit BMP, cropped to the ink. Each "\n" starts a
    new line; a pure-Burmese line is bold at `size`, any line with Latin letters (the
    romanization, a note) regular and smaller, so the script stays the main thing."""
    from PIL import Image, ImageDraw, ImageFont

    def face(index: int, px: int):
        return ImageFont.truetype(PICTURE_FONT, px, index=index, layout_engine=ImageFont.Layout.RAQM)

    script, latin = face(PICTURE_BOLD, size), face(PICTURE_REGULAR, int(size * 0.8))
    lines: list[tuple[str, object, int]] = []   # (text, font, line height)
    for para in text.split("\n"):
        burmese = bool(MYANMAR.search(para)) and not re.search("[A-Za-z]", para)
        font, line_h = (script, int(size * 1.7)) if burmese else (latin, int(size * 1.35))   # Burmese stacks marks
        start = len(lines)
        for word in para.split():
            if len(lines) > start and font.getlength(f"{lines[-1][0]} {word}") <= PICTURE_WIDTH:
                lines[-1] = (f"{lines[-1][0]} {word}", font, line_h)
            else:
                lines.append((word, font, line_h))
    width = max([PICTURE_WIDTH] + [int(f.getlength(ln)) + 1 for ln, f, _ in lines])   # wider: the X4 scales it down
    im = Image.new("1", (width, max(sum(h for *_, h in lines), 1)), 1)
    draw = ImageDraw.Draw(im)
    y = 0
    for ln, font, line_h in lines:
        draw.text(((width - font.getlength(ln)) / 2, y + line_h * 0.15), ln, font=font, fill=0)
        y += line_h
    box = im.convert("L").point(lambda v: 255 - v).getbbox()
    if box:
        im = im.crop((max(box[0] - 2, 0), max(box[1] - 2, 0), min(box[2] + 2, width), min(box[3] + 2, im.height)))
    out = io.BytesIO()
    im.save(out, "BMP")
    return out.getvalue()


def picture_fields(cards: list[dict]) -> dict[str, bytes]:
    """Replace every card field containing Burmese with "img:<name>"; returns {name: BMP bytes}.
    Names are content hashes, so the same text is one file however many cards use it."""
    pictures = {}
    for card in cards:
        for field, size in PICTURE_SIZES.items():
            text = card.get(field) or ""
            if not MYANMAR.search(text):
                continue
            name = hashlib.sha1(f"{size}\t{text}".encode()).hexdigest()[:16] + ".bmp"
            if name not in pictures:
                pictures[name] = render_picture(text, size)
            card[field] = f"img:{name}"
    return pictures


def push_pictures(pictures: dict[str, bytes], write, remove, mkdir, data_dir: pathlib.Path) -> None:
    """Write this deck's pictures to IMG_DIR and remove the last deck's leftovers. There
    is no directory listing over USB, so data_dir/x4-pictures.json remembers what is there.
    Every picture is rewritten each sync: a lost file never leaves a blank card behind."""
    manifest = data_dir / "x4-pictures.json"
    try:
        old = set(json.loads(manifest.read_text()))
    except (OSError, ValueError):
        old = set()
    if pictures:
        mkdir()
    for name, data in pictures.items():
        write(name, data)
    for name in sorted(old - pictures.keys()):   # after the writes: the old deck keeps its pictures longer
        remove(f"{IMG_DIR}/{name}")
    data_dir.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(sorted(pictures)))


def upload(base_url: str, folder: str, filename: str, data: bytes) -> None:
    boundary = uuid.uuid4().hex
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    request(base_url, "POST", "/upload", query={"path": folder}, body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})


def wifi_mkdir(base_url: str, parent: str, name: str) -> None:
    """Create parent/name unless it exists (the web server answers 400 to an existing folder)."""
    entries = json.loads(request(base_url, "GET", "/api/files", query={"path": parent}) or b"[]")
    if not any(e.get("name") == name and e.get("isDirectory") for e in entries):
        request(base_url, "POST", "/mkdir", form={"name": name, "path": parent})


def run(base_url: str, data_dir: pathlib.Path) -> tuple[int, int, int]:
    # 1. Grades first; delete them only after Lingua reports success.
    grades_imported = 0
    grades = x4_lookups.download(base_url, "/review/grades.tsv")
    if grades is not None:
        grades_imported = lingua_import_grades(grades.decode("utf-8", errors="replace"))
        request(base_url, "POST", "/delete", form={"path": "/review/grades.tsv"})

    # 2. Push the new deck: pictures first, then the deck replaces the old one (see run_usb).
    cards = lingua_due_cards()
    wifi_mkdir(base_url, "/", "review")
    push_pictures(picture_fields(cards),
                  write=lambda name, data: upload(base_url, IMG_DIR, name, data),
                  remove=lambda path: request(base_url, "POST", "/delete", form={"path": path}),
                  mkdir=lambda: wifi_mkdir(base_url, "/review", "img"),
                  data_dir=data_dir)
    for folder, deck in split_decks(cards).items():
        request(base_url, "POST", "/delete", form={"path": f"{folder}/state.bin"})   # the old offset belongs to the old deck
        request(base_url, "POST", "/delete", form={"path": f"{folder}/again.bin"})
        if folder != "/review" and not deck:
            request(base_url, "POST", "/delete", form={"path": f"{folder}/due.tsv"})
            continue
        if folder != "/review":
            wifi_mkdir(base_url, "/review", folder.rsplit("/", 1)[1])
        upload(base_url, folder, "due.tsv", due_tsv(deck))

    # 3. Lookups.
    lookups = x4_lookups.run(base_url, data_dir)
    return grades_imported, len(cards), lookups


def worddex_capture(line: str) -> str:
    """POST one saved word ("<time>\t<word>\t<title>\t<author>") to WordDex's /api/capture.
    Returns "sent", "drop" (malformed, or WordDex has no definition for it) or "retry"
    (WordDex not running or not answering: the word waits on the X4)."""
    fields = line.split("\t")
    if len(fields) < 2 or not fields[1].strip():
        return "drop"
    title = fields[2].strip() if len(fields) > 2 else ""
    author = fields[3].strip() if len(fields) > 3 else ""
    body = json.dumps({"word": fields[1].strip(), "sourceType": "Book",
                       "sourceTitle": title, "sourceAuthor": author}).encode()
    req = urllib.request.Request(WORDDEX_URL + "/api/capture", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        return "sent"
    except urllib.error.HTTPError as e:
        # Only WordDex's own answers are final (it sets X-WordDex); 503 and a lookup outage retry.
        text = e.read().decode("utf-8", errors="replace")
        if not e.headers.get("X-WordDex") or e.code == 503:
            return "retry"
        if e.code == 502 and "No definition found" not in text:
            return "retry"
        print(f"x4 sync: WordDex refused {fields[1]!r} ({e.code} {text.strip()})", file=sys.stderr)
        return "drop"
    except (urllib.error.URLError, OSError):
        return "retry"


def worddex_send(text: str) -> tuple[int, list[str]]:
    """Send saved words in order. Returns (sent, lines to keep on the X4). Once WordDex
    stops answering, the rest are kept untried."""
    sent, keep = 0, []
    for line in (l for l in text.split("\n") if l.strip()):
        result = "retry" if keep else worddex_capture(line)
        if result == "sent":
            sent += 1
        elif result == "retry":
            keep.append(line)
    if keep:
        print(f"x4 sync: WordDex not reachable at {WORDDEX_URL}; {len(keep)} word(s) wait on the X4",
              file=sys.stderr)
    return sent, keep


def run_usb(dev, data_dir: pathlib.Path = x4_lookups.DEFAULT_DATA_DIR) -> tuple[int, int, int]:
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

    words_sent = 0
    words = dev.read(WORDDEX_PATH)
    if words is not None:
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / time.strftime("worddex-%Y%m%d-%H%M%S.tsv")).write_bytes(words)
        words_sent, keep = worddex_send(words.decode("utf-8", errors="replace"))
        dev.remove(WORDDEX_PATH)
        if keep:
            dev.mkdir("/review")
            dev.write(WORDDEX_PATH, ("\n".join(keep) + "\n").encode())

    cards = lingua_due_cards()
    pictures = picture_fields(cards)
    if cards:
        dev.mkdir("/review")
    # Pictures first, while the old deck stays in place: the slow part never leaves the X4
    # without a deck (Home hides Review when due.tsv is missing as it opens, which is what
    # happened 12-01 with a delete-first order), and the new deck never names a picture
    # that is not on the card yet. A write replaces its file in one step.
    push_pictures(pictures, write=lambda name, data: dev.write(f"{IMG_DIR}/{name}", data),
                  remove=dev.remove, mkdir=lambda: dev.mkdir(IMG_DIR), data_dir=data_dir)
    for folder, deck in split_decks(cards).items():
        dev.remove(f"{folder}/state.bin")   # the old offset and repeats belong to the old deck
        dev.remove(f"{folder}/again.bin")
        if deck:
            dev.mkdir(folder)
            dev.write(f"{folder}/due.tsv", due_tsv(deck))
        else:   # no cards = no due.tsv, which Review shows as "no deck" (or skips at the pick)
            dev.remove(f"{folder}/due.tsv")
    return grades_imported, len(cards), words_sent


def main_usb(port: str | None) -> int:
    import x4_usb
    try:
        dev = x4_usb.X4Usb(port)
        try:
            g, c, w = run_usb(dev)
        finally:
            dev.close()
    except (urllib.error.URLError, OSError) as e:
        print(f"x4 sync (usb): failed ({e}); grades.tsv stays on the device until Repaso has it.",
              file=sys.stderr)
        return 1
    print(f"grades imported: {g} · cards pushed: {c} · words to WordDex: {w}")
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
