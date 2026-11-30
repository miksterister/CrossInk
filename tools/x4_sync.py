#!/usr/bin/env python3
"""x4 sync (WP3): grades -> Lingua, Lingua due cards -> X4, then lookups (WP1).

Grades are never deleted from the device before Lingua has accepted them.
Reader must be in File Transfer > Join a Network; address from X4_HOST.
Standard library only.
"""

import json
import pathlib
import sys
import urllib.error
import uuid

import x4_lookups
from x4_lookups import escape, request

# --- Lingua hooks -----------------------------------------------------------
# OPEN QUESTION (spec): which Lingua command/endpoint exports due cards and
# imports grades, and which deck (Repaso v1 or Mingala v2) goes first.
# Replace these two stubs once that is decided.


def lingua_import_grades(text: str) -> int:
    """Hand grades.tsv text (unix_time\\tcard_id\\tagain|good lines) to Lingua.
    Return the number accepted; raise on any failure."""
    raise NotImplementedError("Lingua grade import is not wired yet (open question in the design spec)")


def lingua_due_cards() -> list[dict]:
    """Return Lingua's due cards in review order: dicts with card_id, front, back, hint."""
    raise NotImplementedError("Lingua due-card export is not wired yet (open question in the design spec)")


# ---------------------------------------------------------------------------


def due_tsv(cards: list[dict]) -> bytes:
    lines = []
    for c in cards:
        fields = [c["card_id"], c["front"], c["back"], c.get("hint") or ""]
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
    root = json.loads(request(base_url, "GET", "/api/files", query={"path": "/"}) or b"[]")
    if not any(e.get("name") == "review" and e.get("isDirectory") for e in root):
        request(base_url, "POST", "/mkdir", form={"name": "review", "path": "/"})
    upload(base_url, "/review", "due.tsv", due_tsv(cards))

    # 3. Lookups.
    lookups = x4_lookups.run(base_url, data_dir)
    return grades_imported, len(cards), lookups


def main() -> int:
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
