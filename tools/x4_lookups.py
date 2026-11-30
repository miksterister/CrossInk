#!/usr/bin/env python3
"""Import X4 dictionary lookups into ~/local-ai-stack/data/x4/lookups.tsv (WP1).

The reader must be in File Transfer > Join a Network. Address from X4_HOST
(default crosspoint.local). Standard library only.
"""

import json
import os
import pathlib
import re
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_DATA_DIR = pathlib.Path.home() / "local-ai-stack/data/x4"
FOLDER_RE = re.compile(r"epub_\d+")
TIMEOUT = 20


def base_url_from_env() -> str:
    return "http://" + os.environ.get("X4_HOST", "crosspoint.local")


def request(base_url, method, path, query=None, form=None, json_body=None, body=None, headers=None):
    """Returns the response bytes, or None on 404. Raises on any other failure."""
    url = base_url + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = dict(headers or {})
    if json_body is not None:
        body = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def download(base_url, sd_path):
    return request(base_url, "GET", "/download", query={"path": sd_path})


def escape(field: str) -> str:
    return field.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def complete_lines(data: bytes) -> list[str]:
    # A reset during an append can leave a final line without '\n': not a record yet.
    text = data.decode("utf-8", errors="replace")
    return text.split("\n")[:-1]


def book_title(base_url, folder) -> str:
    data = download(base_url, f"/.crosspoint/{folder}/book.bin")
    try:
        # u8 version, u32 lutOffset, u16 spineCount, u16 tocCount, then u32 len + title bytes.
        (length,) = struct.unpack_from("<I", data, 9)
        title = data[13 : 13 + length].decode("utf-8")
        if len(title.encode()) == length and title.strip():
            return title
    except (TypeError, struct.error, UnicodeDecodeError):
        pass
    return folder


def run(base_url: str, data_dir: pathlib.Path) -> int:
    data_dir = pathlib.Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    cursor_path = data_dir / "lookup-cursors.json"
    cursors = json.loads(cursor_path.read_text()) if cursor_path.exists() else {}

    request(base_url, "POST", "/api/settings", json_body={"showHiddenFiles": 1})
    listing = json.loads(request(base_url, "GET", "/api/files", query={"path": "/.crosspoint"}) or b"[]")
    folders = sorted(e["name"] for e in listing if e.get("isDirectory") and FOLDER_RE.fullmatch(e["name"]))

    imported = 0
    for folder in folders:
        data = download(base_url, f"/.crosspoint/{folder}/dictionary_history.txt")
        if data is None:
            continue
        lines = complete_lines(data)
        cursor = cursors.get(folder, 0)
        if len(lines) <= cursor:
            # Fewer lines than the cursor: entries were deleted on the device. Import nothing.
            cursors[folder] = len(lines)
            continue

        rows = []
        for line in lines[cursor:]:
            word, sep, status = line.rpartition("|")
            if sep and word and status and status != "X":
                rows.append((word, status))
        if rows:
            title = book_title(base_url, folder)
            # Rows are written before the cursor moves: a crash re-imports, never loses.
            with open(data_dir / "lookups.tsv", "a", encoding="utf-8") as out:
                for word, status in rows:
                    out.write("\t".join(escape(f) for f in (word, status, title, folder)) + "\n")
            imported += len(rows)
        cursors[folder] = len(lines)

    tmp = cursor_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cursors, indent=1, sort_keys=True))
    os.replace(tmp, cursor_path)
    return imported


def main() -> int:
    try:
        n = run(base_url_from_env(), DEFAULT_DATA_DIR)
    except (urllib.error.URLError, OSError) as e:
        print(f"x4_lookups: cannot reach the reader ({e}). Is it in File Transfer > Join a Network?", file=sys.stderr)
        return 1
    print(f"lookups imported: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
