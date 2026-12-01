"""Contract tests; run with python3 tools/test_x4_tools.py (stdlib only)."""

import email.parser
import email.policy
import http.server
import importlib
import io
import json
import os
from datetime import date, datetime
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
from urllib.parse import parse_qs, urlsplit


# Import the scripts as public modules without leaving bytecode in the repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))


def setUpModule():
    for patcher in (
        mock.patch("socket.socket", side_effect=AssertionError("Network forbidden")),
        mock.patch("socket.create_connection", side_effect=AssertionError("Network forbidden")),
        mock.patch.dict(sys.modules, {"serial": None}),
    ):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class FakeCrossInk:
    """An in-memory HTTP device whose files survive a simulated disconnect."""

    def __init__(self):
        self.files = {}
        self.directories = {"/", "/.crosspoint"}
        self.requests = []
        self.uploads = []
        self.settings = []
        self.failures = {}  # (method, decoded path) -> HTTP status
        device = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", content_type="text/plain"):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlsplit(self.path)
                path = parse_qs(url.query).get("path", [""])[0]
                device.requests.append(("GET", url.path, path))
                if ("GET", path) in device.failures:
                    self.reply(device.failures["GET", path])
                elif url.path == "/api/files":
                    if path not in device.directories:
                        self.reply(404)
                        return
                    prefix = path.rstrip("/") + "/"
                    entries = []
                    for name in sorted(device.directories | device.files.keys()):
                        if not name.startswith(prefix):
                            continue
                        child = name[len(prefix):]
                        if not child or "/" in child:
                            continue
                        entries.append({"name": child, "size": len(device.files.get(name, b"")),
                                        "isDirectory": name in device.directories, "isEpub": False})
                    self.reply(200, json.dumps(entries).encode(), "application/json")
                elif url.path == "/download" and path in device.files:
                    self.reply(200, device.files[path], "application/octet-stream")
                else:
                    self.reply(404)

            def do_POST(self):
                url = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if url.path == "/api/settings":
                    device.requests.append(("POST", url.path, ""))
                    device.settings.append(json.loads(body))
                    self.reply(200, b"{}", "application/json")
                    return
                if url.path == "/upload":
                    path = parse_qs(url.query).get("path", [""])[0]
                    device.requests.append(("POST", url.path, path))
                    if ("POST", path) in device.failures:
                        self.reply(device.failures["POST", path])
                        return
                    message = email.parser.BytesParser(policy=email.policy.default).parsebytes(
                        b"Content-Type: " + self.headers.get("Content-Type", "").encode()
                        + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
                    )
                    if path not in device.directories or not message.is_multipart():
                        self.reply(400)
                        return
                    for part in message.iter_parts():
                        if part.get_param("name", header="content-disposition") != "file":
                            continue
                        filename = part.get_filename()
                        payload = part.get_payload(decode=True)
                        device.uploads.append((path, filename, payload))
                        device.files[path.rstrip("/") + "/" + filename] = payload
                        self.reply(200, b"{}", "application/json")
                        return
                    self.reply(400)
                    return
                form = parse_qs(body.decode(), keep_blank_values=True)
                path = form.get("path", [""])[0]
                device.requests.append(("POST", url.path, path))
                if ("POST", path) in device.failures:
                    self.reply(device.failures["POST", path])
                elif url.path == "/delete":
                    if path in device.files:
                        del device.files[path]
                        self.reply(200, b"{}", "application/json")
                    else:
                        self.reply(404)
                elif url.path == "/mkdir":
                    name = form.get("name", [""])[0]
                    if path not in device.directories or not name:
                        self.reply(400)
                        return
                    device.directories.add(path.rstrip("/") + "/" + name)
                    self.reply(200, b"{}", "application/json")
                else:
                    self.reply(404)

        self.handler = Handler
        self.base_url = "http://crossink.invalid"
        self.stopped = False

    def urlopen(self, request, timeout=None):
        if self.stopped:
            raise urllib.error.URLError("device disconnected")
        handler = self.handler.__new__(self.handler)
        handler.path = request.full_url
        handler.headers = email.parser.Parser().parsestr(
            "\n".join(f"{key}: {value}" for key, value in request.header_items()))
        handler.rfile = io.BytesIO(request.data or b"")
        handler.headers["Content-Length"] = str(len(request.data or b""))
        response = io.BytesIO()

        def reply(status, body=b"", content_type="text/plain"):
            if status >= 400:
                raise urllib.error.HTTPError(request.full_url, status, "fake error", {}, None)
            response.write(body)

        handler.reply = reply
        getattr(handler, "do_" + request.get_method())()
        response.seek(0)
        return response

    def stop(self):
        self.stopped = True

    def book(self, folder, history=None, title="Test Book"):
        prefix = "/.crosspoint/" + folder
        self.directories.add(prefix)
        if history is not None:
            self.files[prefix + "/dictionary_history.txt"] = history.encode("utf-8")
        if title is not None:
            encoded = title.encode("utf-8")
            self.files[prefix + "/book.bin"] = struct.pack("<BIHHI", 1, 0, 0, 0, len(encoded)) + encoded


class DeviceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.device = FakeCrossInk()
        self.addCleanup(self.device.stop)
        self.enterContext(mock.patch("urllib.request.urlopen", side_effect=self.device.urlopen))

    def rows(self):
        path = self.data_dir / "lookups.tsv"
        return path.read_bytes() if path.exists() else b""

    def cursors(self):
        return json.loads((self.data_dir / "lookup-cursors.json").read_text(encoding="utf-8"))


class LookupTests(DeviceTest):
    def setUp(self):
        super().setUp()
        self.lookups = importlib.import_module("x4_lookups")

    def run_lookups(self):
        return self.lookups.run(self.device.base_url, self.data_dir)

    def test_repeat_run_and_appended_records_import_once(self):
        self.device.book("epub_123", "alpha|D\nmissing|X\nbeta|T\n", "A Book")
        self.assertEqual(self.run_lookups(), 2)
        expected = b"alpha\tD\tA Book\tepub_123\nbeta\tT\tA Book\tepub_123\n"
        self.assertEqual(self.rows(), expected)
        self.assertEqual(self.cursors()["epub_123"], 3)
        # Load again to prove the cursor is on disk rather than only in module memory.
        self.lookups = importlib.reload(self.lookups)
        self.assertEqual(self.run_lookups(), 0)
        self.assertEqual(self.rows(), expected)
        path = "/.crosspoint/epub_123/dictionary_history.txt"
        self.device.files[path] += b"gamma|Y\ndelta|S\n"
        self.assertEqual(self.run_lookups(), 2)
        expected += b"gamma\tY\tA Book\tepub_123\ndelta\tS\tA Book\tepub_123\n"
        self.assertEqual(self.rows(), expected)
        self.assertEqual(self.cursors()["epub_123"], 5)
        self.assertEqual(self.run_lookups(), 0)
        self.assertEqual(self.rows(), expected)

    def test_truncation_resets_cursor_without_importing_old_lines(self):
        self.device.book("epub_1", "one|D\ntwo|T\nthree|S\n")
        self.assertEqual(self.run_lookups(), 3)
        before = self.rows()
        path = "/.crosspoint/epub_1/dictionary_history.txt"
        self.device.files[path] = b"replacement|D\n"
        self.assertEqual(self.run_lookups(), 0)
        self.assertEqual(self.cursors()["epub_1"], 1)
        self.assertEqual(self.rows(), before)
        self.device.files[path] += b"new|Y\n"
        self.assertEqual(self.run_lookups(), 1)
        self.assertEqual(self.rows(), before + b"new\tY\tTest Book\tepub_1\n")
        self.device.files[path] = b""
        self.assertEqual(self.run_lookups(), 0)
        self.assertEqual(self.cursors()["epub_1"], 0)

    def test_interrupted_final_line_is_neither_imported_nor_counted(self):
        self.device.book("epub_2", "complete|D\ninterrupted|T")
        self.assertEqual(self.run_lookups(), 1)
        self.assertEqual(self.cursors()["epub_2"], 1)
        before = self.rows()
        self.assertEqual(self.run_lookups(), 0)
        self.assertEqual(self.rows(), before)
        self.device.files["/.crosspoint/epub_2/dictionary_history.txt"] += b"\n"
        self.assertEqual(self.run_lookups(), 1)
        self.assertEqual(self.rows(), before + b"interrupted\tT\tTest Book\tepub_2\n")
        self.assertEqual(self.cursors()["epub_2"], 2)
        self.assertEqual(self.run_lookups(), 0)

    def test_only_matching_directories_are_downloaded_and_hidden_files_enabled(self):
        self.device.book("epub_42", "valid|D\n")
        self.device.book("epub_7")  # Missing dictionary history is an ordinary 404.
        for folder in ("epub_", "epub_1x", "epub_-2", "other_3"):
            self.device.book(folder, "wrong|D\n")
        self.device.files["/.crosspoint/epub_99"] = b"not a directory"
        self.assertEqual(self.run_lookups(), 1)
        self.assertEqual(self.rows(), b"valid\tD\tTest Book\tepub_42\n")
        self.assertIn({"showHiddenFiles": 1}, self.device.settings)
        settings_index = self.device.requests.index(("POST", "/api/settings", ""))
        list_index = self.device.requests.index(("GET", "/api/files", "/.crosspoint"))
        self.assertLess(settings_index, list_index)
        history_requests = {path for method, endpoint, path in self.device.requests
                            if method == "GET" and endpoint == "/download"
                            and path.endswith("/dictionary_history.txt")}
        self.assertEqual(history_requests, {
            "/.crosspoint/epub_42/dictionary_history.txt",
            "/.crosspoint/epub_7/dictionary_history.txt",
        })

    def test_last_pipe_split_utf8_and_escaped_output(self):
        self.device.book("epub_8", "a|b\t界\\c|D\nabsent|X\n", "Title\tline\n世界\\end")
        self.assertEqual(self.run_lookups(), 1)
        self.assertEqual(self.rows(),
                         "a|b\\t界\\\\c\tD\tTitle\\tline\\n世界\\\\end\tepub_8\n".encode())
        self.assertEqual(self.cursors()["epub_8"], 2)
        self.assertIn(("GET", "/download", "/.crosspoint/epub_8/book.bin"), self.device.requests)

    def test_missing_or_unparseable_book_title_falls_back_to_folder(self):
        bad_books = (None, b"", b"\x01\x00", struct.pack("<BIHHI", 1, 0, 0, 0, 100) + b"short",
                     struct.pack("<BIHHI", 1, 0, 0, 0, 1) + b"\xff")
        for number, book in enumerate(bad_books):
            folder = "epub_{}".format(number)
            self.device.book(folder, "word|D\n", title=None)
            if book is not None:
                self.device.files["/.crosspoint/" + folder + "/book.bin"] = book
        self.assertEqual(self.run_lookups(), len(bad_books))
        self.assertEqual(set(self.rows().splitlines()), {
            "word\tD\tepub_{0}\tepub_{0}".format(number).encode()
            for number in range(len(bad_books))
        })


class SyncTests(DeviceTest):
    GRADES = b"1700000000\tabc\tgood\n0\tdef\tagain\n"
    GRADE_PATH = "/review/grades.tsv"

    def setUp(self):
        super().setUp()
        self.sync = importlib.import_module("x4_sync")
        self.device.directories.add("/review")
        self.device.files[self.GRADE_PATH] = self.GRADES

    def assert_grades_untouched(self):
        self.assertEqual(self.device.files[self.GRADE_PATH], self.GRADES)
        self.assertNotIn(("POST", "/delete", self.GRADE_PATH), self.device.requests)

    def assert_sync_fails(self):
        with self.assertRaises((Exception, SystemExit)) as caught:
            self.sync.run(self.device.base_url, self.data_dir)
        if isinstance(caught.exception, SystemExit):
            self.assertNotIn(caught.exception.code, (None, 0))

    def test_lingua_failure_preserves_grades(self):
        with mock.patch.object(self.sync, "lingua_import_grades", side_effect=RuntimeError("Lingua down")) as importer, \
                mock.patch.object(self.sync, "lingua_due_cards") as due:
            self.assert_sync_fails()
        importer.assert_called_once_with(self.GRADES.decode())
        due.assert_not_called()
        self.assert_grades_untouched()

    def test_connection_failure_after_download_preserves_device_grades(self):
        def import_and_disconnect(text):
            self.assertEqual(text, self.GRADES.decode())
            self.device.stop()
            return 2

        with mock.patch.object(self.sync, "lingua_import_grades", side_effect=import_and_disconnect) as importer, \
                mock.patch.object(self.sync, "lingua_due_cards", return_value=[]):
            self.assert_sync_fails()
        importer.assert_called_once_with(self.GRADES.decode())
        self.assert_grades_untouched()

    def test_grade_download_http_failure_preserves_grades(self):
        self.device.failures["GET", self.GRADE_PATH] = 503
        with mock.patch.object(self.sync, "lingua_import_grades") as importer, \
                mock.patch.object(self.sync, "lingua_due_cards", return_value=[]):
            self.assert_sync_fails()
        importer.assert_not_called()
        self.assert_grades_untouched()

    def test_upload_contract_state_reset_order_and_lookup_integration(self):
        self.device.files["/review/due.tsv"] = b"stale"
        self.device.files["/review/state.bin"] = b"stale state"
        self.device.files["/review/again.bin"] = b"stale again"
        self.device.book("epub_9", "lookup|D\n", "Book")
        cards = [{"card_id": "42-r-0", "front": "a\tb\nc\\d 世界", "back": "答\n\t\\", "hint": "h\t\n\\"},
                 {"card_id": "9-p-1", "front": "plain", "back": "back", "hint": ""}]

        def import_grades(text):
            self.assertEqual(text, self.GRADES.decode())
            self.assert_grades_untouched()
            return 2

        def get_due():
            self.assertNotIn(self.GRADE_PATH, self.device.files)
            return cards

        with mock.patch.object(self.sync, "lingua_import_grades", side_effect=import_grades) as importer, \
                mock.patch.object(self.sync, "lingua_due_cards", side_effect=get_due) as due:
            self.assertEqual(self.sync.run(self.device.base_url, self.data_dir), (2, 2, 1))
        importer.assert_called_once_with(self.GRADES.decode())
        due.assert_called_once_with()
        expected = "42-r-0\ta\\tb\\nc\\\\d 世界\t答\\n\\t\\\\\th\\t\\n\\\\\n9-p-1\tplain\tback\t\n".encode()
        self.assertEqual(self.device.uploads, [("/review", "due.tsv", expected)])
        self.assertEqual(self.device.files["/review/due.tsv"], expected)
        self.assertNotIn("/review/state.bin", self.device.files)
        self.assertNotIn("/review/again.bin", self.device.files)
        self.assertNotIn(self.GRADE_PATH, self.device.files)
        self.assertEqual(self.rows(), b"lookup\tD\tBook\tepub_9\n")
        requests = self.device.requests
        download = requests.index(("GET", "/download", self.GRADE_PATH))
        grade_delete = requests.index(("POST", "/delete", self.GRADE_PATH))
        upload = requests.index(("POST", "/upload", "/review"))
        self.assertLess(download, grade_delete)
        self.assertNotIn(("POST", "/delete", "/review/due.tsv"), requests)
        for path in ("/review/state.bin", "/review/again.bin"):
            deletion = requests.index(("POST", "/delete", path))
            self.assertLess(grade_delete, deletion)
            self.assertLess(deletion, upload)
        state_delete = requests.index(("POST", "/delete", "/review/state.bin"))
        self.assertEqual(requests[state_delete + 1], ("POST", "/delete", "/review/again.bin"))
        self.assertEqual(requests[upload + 1:upload + 4], [
            ("POST", "/delete", "/review/my/state.bin"),
            ("POST", "/delete", "/review/my/again.bin"),
            ("POST", "/delete", "/review/my/due.tsv"),
        ])
        self.assertLess(upload, requests.index(("GET", "/api/files", "/.crosspoint")))
        self.assertNotIn(("POST", "/mkdir", "/"), requests)

    def test_missing_review_directory_and_404_files_are_allowed(self):
        self.device.directories.remove("/review")
        del self.device.files[self.GRADE_PATH]
        cards = [{"card_id": "1-r-0", "front": "f", "back": "b", "hint": ""}]
        with mock.patch.object(self.sync, "lingua_import_grades") as importer, \
                mock.patch.object(self.sync, "lingua_due_cards", return_value=cards):
            self.assertEqual(self.sync.run(self.device.base_url, self.data_dir), (0, 1, 0))
        importer.assert_not_called()
        self.assertIn("/review", self.device.directories)
        self.assertEqual(self.device.uploads, [("/review", "due.tsv", b"1-r-0\tf\tb\t\n")])
        requests = self.device.requests
        listing = requests.index(("GET", "/api/files", "/"))
        mkdir = requests.index(("POST", "/mkdir", "/"))
        upload = requests.index(("POST", "/upload", "/review"))
        self.assertLess(listing, mkdir)
        self.assertLess(mkdir, upload)
        self.assertNotIn(("POST", "/delete", "/review/due.tsv"), requests)
        for path in ("/review/state.bin", "/review/again.bin"):
            self.assertLess(requests.index(("POST", "/delete", path)), upload)
        self.assertNotIn(("POST", "/delete", self.GRADE_PATH), requests)

    def test_split_deck_uploads_follow_all_pictures_and_reset_each_folder(self):
        cards = [
            {"card_id": "my59-r-2", "front": "မင်္ဂလာ", "back": "hello", "hint": "မြန်မာ"},
            {"card_id": "12-r-3", "front": "hola", "back": "hello", "hint": ""},
        ]
        with mock.patch.object(self.sync, "lingua_import_grades", return_value=2), \
                mock.patch.object(self.sync, "lingua_due_cards", return_value=cards), \
                mock.patch.object(self.sync, "render_picture", return_value=b"BM-fake") as render, \
                mock.patch.object(self.sync, "wifi_mkdir", wraps=self.sync.wifi_mkdir) as mkdir:
            self.assertEqual(self.sync.run(self.device.base_url, self.data_dir), (2, 2, 0))
        self.assertEqual(render.call_args_list, [
            mock.call("မင်္ဂလာ", self.sync.PICTURE_SIZES["front"]),
            mock.call("မြန်မာ", self.sync.PICTURE_SIZES["hint"]),
        ])
        mkdir.assert_any_call(self.device.base_url, "/review", "my")
        uploads = self.device.uploads
        self.assertEqual(len(uploads), 4)
        self.assertEqual(uploads[-2], ("/review", "due.tsv", b"12-r-3\thola\thello\t\n"))
        self.assertEqual(uploads[-1][:2], ("/review/my", "due.tsv"))
        deck = uploads[-1][2].decode().splitlines()
        self.assertEqual(len(deck), 1)
        burmese = deck[0].split("\t")
        self.assertEqual(burmese[0], "my59-r-2")
        self.assertEqual(burmese[2], "hello")
        for field in (burmese[1], burmese[3]):
            self.assertTrue(field.startswith("img:"))
        self.assertEqual(uploads[:-2], [
            ("/review/img", field[4:], b"BM-fake") for field in (burmese[1], burmese[3])
        ])
        for folder, _, payload in uploads[-2:]:
            self.assertEqual(self.device.files[f"{folder}/due.tsv"], payload)
        requests = self.device.requests
        reset = requests.index(("POST", "/delete", "/review/state.bin"))
        self.assertEqual(requests[reset:reset + 8], [
            ("POST", "/delete", "/review/state.bin"),
            ("POST", "/delete", "/review/again.bin"),
            ("POST", "/upload", "/review"),
            ("POST", "/delete", "/review/my/state.bin"),
            ("POST", "/delete", "/review/my/again.bin"),
            ("GET", "/api/files", "/review"),
            ("POST", "/mkdir", "/review"),
            ("POST", "/upload", "/review/my"),
        ])
        for folder in ("/review", "/review/my"):
            self.assertNotIn(("POST", "/delete", f"{folder}/due.tsv"), requests)
        self.assertLess(requests.index(("POST", "/upload", "/review/img")), reset)

    def test_empty_wifi_decks_upload_repaso_and_remove_mingala(self):
        for folder in ("/review", "/review/my"):
            for name in ("state.bin", "again.bin", "due.tsv"):
                self.device.files[f"{folder}/{name}"] = b"stale"
        with mock.patch.object(self.sync, "lingua_import_grades", return_value=2), \
                mock.patch.object(self.sync, "lingua_due_cards", return_value=[]), \
                mock.patch.object(self.sync, "wifi_mkdir", wraps=self.sync.wifi_mkdir) as mkdir:
            self.assertEqual(self.sync.run(self.device.base_url, self.data_dir), (2, 0, 0))
        mkdir.assert_called_once_with(self.device.base_url, "/", "review")
        self.assertEqual(self.device.uploads, [("/review", "due.tsv", b"")])
        self.assertEqual(self.device.files["/review/due.tsv"], b"")
        self.assertNotIn("/review/my/due.tsv", self.device.files)
        requests = self.device.requests
        reset = requests.index(("POST", "/delete", "/review/state.bin"))
        self.assertEqual(requests[reset:reset + 6], [
            ("POST", "/delete", "/review/state.bin"),
            ("POST", "/delete", "/review/again.bin"),
            ("POST", "/upload", "/review"),
            ("POST", "/delete", "/review/my/state.bin"),
            ("POST", "/delete", "/review/my/again.bin"),
            ("POST", "/delete", "/review/my/due.tsv"),
        ])
        self.assertNotIn(("POST", "/delete", "/review/due.tsv"), requests)


class SplitDeckTests(unittest.TestCase):
    def setUp(self):
        self.sync = importlib.import_module("x4_sync")

    def test_folders_and_card_order(self):
        self.assertEqual(self.sync.DECK_DIRS, {"": "/review", "my": "/review/my"})
        self.assertEqual(list(self.sync.DECK_DIRS.values()), ["/review", "/review/my"])
        cards = [{"card_id": cid} for cid in ("my59-r-2", "12-r-3", "my1-n-0", "2-p-1")]
        decks = self.sync.split_decks(cards)
        self.assertEqual(list(decks), ["/review", "/review/my"])
        self.assertEqual(decks, {"/review": [cards[1], cards[3]], "/review/my": [cards[0], cards[2]]})
        self.assertEqual([c["card_id"] for c in cards], ["my59-r-2", "12-r-3", "my1-n-0", "2-p-1"])

    def test_empty_and_single_source_keep_both_folders(self):
        repaso = {"card_id": "12-r-3"}
        mingala = {"card_id": "my59-r-2"}
        for cards, expected in (
            ([], {"/review": [], "/review/my": []}),
            ([repaso], {"/review": [repaso], "/review/my": []}),
            ([mingala], {"/review": [], "/review/my": [mingala]}),
        ):
            with self.subTest(cards=cards):
                decks = self.sync.split_decks(cards)
                self.assertEqual(decks, expected)
                self.assertEqual(list(decks), ["/review", "/review/my"])


class LocalMidnightTests(unittest.TestCase):
    def test_today_brackets_current_time_and_returns_int(self):
        sync = importlib.import_module("x4_sync")
        now = time.time()
        today, tomorrow = sync.local_midnight(0), sync.local_midnight(1)
        self.assertIs(type(today), int)
        self.assertIs(type(tomorrow), int)
        self.assertLessEqual(today, now)
        self.assertLess(now, tomorrow)
        self.assertIn(tomorrow - today, (82800, 86400, 90000))

    @unittest.skipUnless(hasattr(time, "tzset"), "requires stdlib time.tzset")
    def test_mktime_local_midnights_across_dst(self):
        sync = importlib.import_module("x4_sync")
        self.addCleanup(time.tzset)
        with mock.patch.dict(os.environ, {"TZ": "EST5EDT,M3.2.0/2,M11.1.0/2"}):
            time.tzset()
            for today, seconds in ((date(2026, 3, 8), 82800),
                                   (date(2026, 6, 15), 86400),
                                   (date(2026, 11, 1), 90000)):
                with self.subTest(today=today), mock.patch.object(sync, "date", wraps=date) as dates:
                    dates.today.return_value = today
                    stamps = [sync.local_midnight(n) for n in (-1, 0, 1, 2)]
                    for stamp in stamps:
                        self.assertIs(type(stamp), int)
                        self.assertEqual(time.localtime(stamp)[3:6], (0, 0, 0))
                    self.assertEqual(stamps[2] - stamps[1], seconds)
                    for first, second in zip(stamps, stamps[1:]):
                        self.assertIn(second - first, (82800, 86400, 90000))
                    expected = time.mktime((today.year, today.month, today.day, 0, 0, 0, 0, 0, -1))
                    self.assertEqual(stamps[1], int(expected))
        time.tzset()


class WordDexCaptureTests(unittest.TestCase):
    def setUp(self):
        self.sync = importlib.import_module("x4_sync")
        self.enterContext(mock.patch.object(self.sync, "WORDDEX_URL", "https://worddex.invalid"))
        self.urlopen = self.enterContext(mock.patch("x4_sync.urllib.request.urlopen"))

    def test_malformed_lines_drop_without_http(self):
        for line in ("", "1700000000", "word without tabs", "0\t", "0\t \tBook\tAuthor"):
            with self.subTest(line=line):
                self.assertEqual(self.sync.worddex_capture(line), "drop")
        self.urlopen.assert_not_called()

    def test_success_posts_exact_url_method_and_stripped_json(self):
        cases = (
            ("1700000000\t niño \t A Book \t An Author ", "A Book", "An Author"),
            ("0\t niño ", "", ""),
            ("0\t niño \t Title ", "Title", ""),
            ("0\t niño \t \t ", "", ""),
        )
        for status in (200, 201, 204):
            for line, title, author in cases:
                with self.subTest(status=status, line=line):
                    self.urlopen.reset_mock()
                    response = self.urlopen.return_value.__enter__.return_value
                    response.status = status
                    response.read.return_value = b""
                    self.assertEqual(self.sync.worddex_capture(line), "sent")
                    self.urlopen.assert_called_once()
                    request = self.urlopen.call_args.args[0]
                    self.assertEqual(request.full_url, "https://worddex.invalid/api/capture")
                    self.assertEqual(request.get_method(), "POST")
                    self.assertEqual(request.get_header("Content-type"), "application/json")
                    self.assertEqual(json.loads(request.data), {
                        "word": "niño", "sourceType": "Book",
                        "sourceTitle": title, "sourceAuthor": author,
                    })
                    response.read.assert_called_once_with()

    def test_http_errors_retry_untrusted_or_temporary_failures_and_drop_final_rejections(self):
        cases = (
            (400, {}, b"bad request", "retry"),
            (502, {}, b"No definition found", "retry"),
            (503, {}, b"unavailable", "retry"),
            (503, {"X-WordDex": "1"}, b"No definition found", "retry"),
            (502, {"X-WordDex": "1"}, b"lookup service unavailable", "retry"),
            (502, {"X-WordDex": "1"}, b'{"error": "No definition found for word"}', "drop"),
            (400, {"X-WordDex": "1"}, b"bad request", "drop"),
            (404, {"X-WordDex": "1"}, b"not found", "drop"),
        )
        for status, headers, body, expected in cases:
            with self.subTest(status=status, headers=headers, body=body):
                self.urlopen.reset_mock()
                self.urlopen.side_effect = urllib.error.HTTPError(
                    "https://worddex.invalid/api/capture", status, "failure", headers, io.BytesIO(body))
                with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
                    self.assertEqual(self.sync.worddex_capture("0\tword\tBook\tAuthor"), expected)
                self.urlopen.assert_called_once()

    def test_connection_errors_retry(self):
        for error in (urllib.error.URLError("offline"), ConnectionRefusedError("refused"),
                      TimeoutError("timed out"), OSError("connection lost")):
            with self.subTest(error=error):
                self.urlopen.reset_mock()
                self.urlopen.side_effect = error
                self.assertEqual(self.sync.worddex_capture("0\tword"), "retry")
                self.urlopen.assert_called_once()


class WordDexSendTests(unittest.TestCase):
    def setUp(self):
        self.sync = importlib.import_module("x4_sync")
        self.capture = self.enterContext(mock.patch.object(self.sync, "worddex_capture"))

    def test_blank_lines_are_ignored(self):
        self.assertEqual(self.sync.worddex_send("\n \t \n\n"), (0, []))
        self.capture.assert_not_called()

    def test_sends_in_order_and_discards_drop_lines(self):
        lines = ["0\tfirst", "invalid", "1\tsecond"]
        self.capture.side_effect = ["sent", "drop", "sent"]
        self.assertEqual(self.sync.worddex_send("\n" + "\n \t \n".join(lines) + "\n"), (2, []))
        self.assertEqual(self.capture.call_args_list, [mock.call(line) for line in lines])

    def test_retry_keeps_current_and_later_lines_without_more_capture_calls(self):
        lines = ["0\tfirst", "invalid", "1\tsecond", "2\t third \t Book ", "bad"]
        self.capture.side_effect = ["sent", "drop", "retry"]
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            self.assertEqual(self.sync.worddex_send("\n \n".join(lines) + "\n"), (1, lines[2:]))
        self.assertEqual(self.capture.call_args_list, [mock.call(line) for line in lines[:3]])

    def test_first_line_retry_keeps_every_nonblank_line(self):
        lines = ["0\tfirst", "1\tsecond", "2\tthird"]
        self.capture.side_effect = ["retry"]
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO):
            self.assertEqual(self.sync.worddex_send("\n".join(lines)), (0, lines))
        self.capture.assert_called_once_with(lines[0])


class RepasoHookTests(unittest.TestCase):
    NOW = 1800000000

    def setUp(self):
        self.sync = importlib.import_module("x4_sync")
        request_patch = mock.patch.object(self.sync, "request")
        self.request = request_patch.start()
        self.addCleanup(request_patch.stop)
        time_patch = mock.patch.object(self.sync.time, "time", return_value=self.NOW)
        self.clock = time_patch.start()
        fixed_date = self.enterContext(mock.patch.object(self.sync, "date", wraps=date))
        fixed_date.today.return_value = date(2026, 6, 15)
        self.addCleanup(time_patch.stop)
        url_patch = mock.patch.object(self.sync, "REPASO_URL", "https://repaso.invalid")
        url_patch.start()
        self.addCleanup(url_patch.stop)
        self.enterContext(mock.patch.object(self.sync, "SOURCES", {"": "https://repaso.invalid"}))

    def midnight(self, day=0):
        return int(time.mktime((2026, 6, 15 + day, 0, 0, 0, 0, 0, -1)))

    def pool_card(self, **overrides):
        card = {"item_id": 42, "skill": "recognize", "reps": 3, "day": 0,
                "type": "recognize", "display": "hola", "gloss": "hello"}
        card.update(overrides)
        return card

    def due_cards(self, cards):
        self.request.return_value = json.dumps({"cards": cards}).encode()
        return self.sync.lingua_due_cards()

    def test_card_id_encodes_item_skill_and_reps(self):
        for skill, code in (("recognize", "r"), ("produce", "p")):
            for item, reps in ((42, 3), (1, 0), (123456, 99)):
                with self.subTest(skill=skill, item=item, reps=reps):
                    self.assertEqual(self.sync.card_id(self.pool_card(
                        item_id=item, skill=skill, reps=reps)), f"{item}-{code}-{reps}")
        self.request.assert_not_called()

    def test_due_cards_request_and_front_back_mapping(self):
        cards = self.due_cards([
            self.pool_card(answer_gloss="greeting", note="an example", hint="saludo"),
            self.pool_card(item_id=43, skill="produce", type="produce", answer_gloss="ignored"),
            self.pool_card(item_id=44, type="listen", answer_gloss="greeting"),
            self.pool_card(item_id=45, answer_gloss=""),
            self.pool_card(item_id=46, type="listen", answer_gloss=None, hint=None, note=""),
        ])
        self.request.assert_called_once_with(
            "https://repaso.invalid", "GET", "/api/pool", query={"days": 14, "client": "x4"})
        self.assertEqual(self.sync.HORIZON_DAYS, 14)
        self.assertEqual(cards, [
            {"card_id": "42-r-3", "front": "hola", "back": "greeting — an example", "hint": "saludo", "due": self.midnight()},
            {"card_id": "43-p-3", "front": "hello", "back": "hola", "hint": "", "due": self.midnight()},
            {"card_id": "44-r-3", "front": "hola", "back": "greeting", "hint": "", "due": self.midnight()},
            {"card_id": "45-r-3", "front": "hola", "back": "hello", "hint": "", "due": self.midnight()},
            {"card_id": "46-r-3", "front": "hola", "back": "hello", "hint": "", "due": self.midnight()},
        ])

    def test_due_cards_filters_and_sorts_by_due_stably_within_each_day(self):
        rejected = [self.pool_card(**change) for change in (
            {"skill": "listen"}, {"skill": "unknown"}, {"skill": None},
            {"type": "choice"}, {"type": "unknown"},
            {"type": "presently", "skill": None},
        )]
        for card_type in ("recognize", "produce", "listen"):
            card = self.pool_card()
            card["type"] = card_type
            del card["skill"]
            rejected.append(card)
        kept = [self.pool_card(item_id=item, day=day)
                for item, day in ((7, 3), (2, 0), (9, 1), (1, -1), (8, None), (6, 1))]
        missing_day = self.pool_card(item_id=5)
        del missing_day["day"]
        cards = self.due_cards(kept[:2] + rejected + kept[2:] + [missing_day])
        self.assertEqual([card["card_id"] for card in cards],
                         [f"{item}-r-3" for item in (1, 2, 8, 5, 9, 6, 7)])
        self.assertEqual([card["due"] for card in cards],
                         [self.midnight(day) for day in (-1, 0, 0, 0, 1, 1, 3)])

    def test_present_cards_ignore_skill_and_reps_and_map_front_back(self):
        for skill in ("recognize", "produce", "unknown", None):
            for answer in ("greeting", "", None):
                with self.subTest(skill=skill, answer=answer):
                    card = self.pool_card(type="present", skill=skill, reps=99, day=3,
                                          answer_gloss=answer, note=" an example ", hint="saludo")
                    self.assertEqual(self.sync.card_id(card), "42-n-0")
                    self.assertEqual(self.due_cards([card]), [
                        {"card_id": "42-n-0", "front": "hola",
                         "back": (answer or "hello") + " — an example", "hint": "saludo",
                         "due": self.midnight(3)}])
        card = {"item_id": 43, "type": "present", "display": "adiós", "gloss": "goodbye"}
        self.assertEqual(self.due_cards([card]), [
            {"card_id": "43-n-0", "front": "adiós", "back": "goodbye", "hint": "", "due": self.midnight()}])

    def test_due_cards_note_limit_uses_encoded_bytes_and_includes_hint(self):
        for card_type, prefix in ((card_type, prefix)
                                  for card_type in ("recognize", "present")
                                  for prefix in ("", "界" * 20, "x" + "\t\n\\" * 20)):
            for size in (999, 1000, 1001):
                with self.subTest(card_type=card_type, prefix=prefix, size=size):
                    expected = {"card_id": "42-n-0" if card_type == "present" else "42-r-3", "front": "hola",
                                "back": "hello — " + prefix, "hint": "a\thint", "due": self.midnight()}
                    note = prefix + "x" * (size - len(self.sync.due_tsv([expected])))
                    expected["back"] = "hello — " + note
                    self.assertEqual(len(self.sync.due_tsv([expected])), size)
                    cards = self.due_cards([self.pool_card(type=card_type, note=note, hint="a\thint")])
                    if size > 1000:
                        expected["back"] = "hello"
                    self.assertEqual(cards, [expected])

    def test_due_tsv_optional_fifth_field_and_escaping(self):
        base = {"card_id": "42-r-3", "front": "a\tb", "back": "c\nd", "hint": "h\\i"}
        for due in (None, 0, False, "", 1800000000):
            with self.subTest(due=due):
                card = dict(base, due=due)
                expected = "42-r-3\ta\\tb\tc\\nd\th\\\\i"
                if due:
                    expected += "\t" + str(due)
                self.assertEqual(self.sync.due_tsv([card]), (expected + "\n").encode())
        self.assertEqual(self.sync.due_tsv([base]), b"42-r-3\ta\\tb\tc\\nd\th\\\\i\n")
        self.assertEqual(self.sync.due_tsv([]), b"")

    def test_due_cards_empty_pool(self):
        self.assertEqual(self.due_cards([]), [])

    def test_due_cards_404_raises(self):
        self.request.return_value = None
        with self.assertRaises(OSError):
            self.sync.lingua_due_cards()

    def test_grade_event_maps_fields_and_local_timestamp(self):
        for code, skill in (("r", "recognize"), ("p", "produce")):
            for word, grade in (("good", "got_it"), ("again", "nope")):
                for stamp in (1700000000, 0):
                    with self.subTest(code=code, word=word, stamp=stamp):
                        self.assertEqual(self.sync.grade_event(f"{stamp}\t42-{code}-3\t{word}", self.NOW),
                                         {"op": "grade", "item_id": 42, "skill": skill, "reps": 3,
                                          "grade": grade,
                                          "at": datetime.fromtimestamp(stamp or self.NOW).isoformat()})
        self.request.assert_not_called()

    def test_grade_event_rejects_unreadable_lines(self):
        lines = ("", "0\t42-r-3", "0\t42-r-3\tgood\textra", "0\t42-r-3\teasy",
                 "0\tes001\tgood", "0\t42-x-3\tgood", "bad\t42-r-3\tgood",
                 "1.5\t42-r-3\tgood", "0\titem-r-3\tgood", "0\t42-r-reps\tgood",
                 "0\t42-r-1.5\tgood", "0\t42-r\tgood", "0\t42-r-3-extra\tgood",
                 "0\t42-n-0\teasy", "bad\t42-n-0\tgood", "0\titem-n-0\tgood")
        for line in lines:
            with self.subTest(line=line):
                self.assertIsNone(self.sync.grade_event(line, self.NOW))
        self.request.assert_not_called()

    def test_grade_event_new_cards_are_seen_regardless_of_grade_or_reps(self):
        for word in ("good", "again"):
            for reps in ("0", "99", "anything", "1.5", ""):
                for stamp in (1700000000, 0):
                    with self.subTest(word=word, reps=reps, stamp=stamp):
                        self.assertEqual(self.sync.grade_event(f"{stamp}\t42-n-{reps}\t{word}", self.NOW),
                                         {"op": "seen", "item_id": 42,
                                          "at": datetime.fromtimestamp(stamp or self.NOW).isoformat()})
        self.request.assert_not_called()

    def test_import_posts_seen_events_for_both_buttons(self):
        self.request.return_value = json.dumps({"results": [{}, {}]}).encode()
        self.assertEqual(self.sync.lingua_import_grades(
            "0\t42-n-0\tgood\n1700000000\t43-n-anything\tagain\n"), 2)
        self.request.assert_called_once_with("https://repaso.invalid", "POST", "/api/sync", json_body={
            "events": [{"op": "seen", "item_id": item,
                        "at": datetime.fromtimestamp(stamp).isoformat()}
                       for item, stamp in ((42, self.NOW), (43, 1700000000))]})

    def test_import_posts_events_skips_bad_lines_and_reports_results(self):
        self.request.return_value = json.dumps({"results": [
            {}, {"stale": False}, {"stale": True}, {"error": "rejected"},
        ]}).encode()
        text = "\n \t \nunreadable\n0\t42-r-3\tgood\n1700000000\t43-p-0\tagain\n0\t44-r-1\tgood\n0\t45-p-2\tagain\n"
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(self.sync.lingua_import_grades(text), 2)
        self.clock.assert_called_once_with()
        self.request.assert_called_once_with("https://repaso.invalid", "POST", "/api/sync", json_body={
            "events": [
                {"op": "grade", "item_id": item, "skill": skill, "reps": reps, "grade": grade,
                 "at": datetime.fromtimestamp(stamp).isoformat()}
                for item, skill, reps, grade, stamp in (
                    (42, "recognize", 3, "got_it", self.NOW),
                    (43, "produce", 0, "nope", 1700000000),
                    (44, "recognize", 1, "got_it", self.NOW),
                    (45, "produce", 2, "nope", self.NOW),
                )
            ]})
        for message in ("1 unreadable", "1 stale", "1 rejected"):
            self.assertIn(message, stderr.getvalue())

    def test_import_batches_at_most_500_events_without_loss(self):
        for count in (500, 501, 1001):
            with self.subTest(count=count):
                self.request.reset_mock()
                self.request.side_effect = lambda *args, **kwargs: json.dumps({
                    "results": [{} for event in kwargs["json_body"]["events"]]
                }).encode()
                text = "\n".join(f"0\t{item}-r-0\tgood" for item in range(count))
                with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(self.sync.lingua_import_grades(text), count)
                self.assertEqual(stderr.getvalue(), "")
                batches = []
                for call in self.request.call_args_list:
                    self.assertEqual(call.args, ("https://repaso.invalid", "POST", "/api/sync"))
                    batches.append(call.kwargs["json_body"]["events"])
                self.assertEqual([len(batch) for batch in batches],
                                 [min(500, count - start) for start in range(0, count, 500)])
                self.assertEqual([event["item_id"] for batch in batches for event in batch], list(range(count)))

    def test_import_blank_or_unreadable_input_does_not_request(self):
        for text, diagnostic in (("\n \t \n", ""), ("bad\n\n0\tes001\tgood\n", "2 unreadable")):
            with self.subTest(text=text):
                with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(self.sync.lingua_import_grades(text), 0)
                if diagnostic:
                    self.assertIn(diagnostic, stderr.getvalue())
                else:
                    self.assertEqual(stderr.getvalue(), "")
        self.request.assert_not_called()

    def test_import_404_raises(self):
        self.request.return_value = None
        with self.assertRaises(OSError):
            self.sync.lingua_import_grades("0\t42-r-3\tgood")

    def test_import_request_exceptions_propagate(self):
        for failure in (OSError("offline"), RuntimeError("request failed")):
            with self.subTest(failure=failure):
                self.request.side_effect = failure
                with self.assertRaises(type(failure)) as caught:
                    self.sync.lingua_import_grades("0\t42-r-3\tgood")
                self.assertIs(caught.exception, failure)


class MingalaHookTests(unittest.TestCase):
    NOW = 1800000000

    def setUp(self):
        self.sync = importlib.import_module("x4_sync")
        self.sources = {"": "https://repaso.invalid", "my": "https://mingala.invalid"}
        self.enterContext(mock.patch.object(self.sync, "SOURCES", self.sources))
        self.request = self.enterContext(mock.patch.object(self.sync, "request"))
        self.enterContext(mock.patch.object(self.sync.time, "time", return_value=self.NOW))

    def test_source_prefix_and_card_ids(self):
        self.assertEqual(self.sync.split_source("my59-p-2"), ("my", "59-p-2"))
        self.assertEqual(self.sync.split_source("59-p-2"), ("", "59-p-2"))
        card = {"type": "produce", "item_id": 59, "skill": "produce", "reps": 2}
        self.assertEqual(self.sync.card_id(card, "my"), "my59-p-2")
        self.assertEqual(self.sync.card_id(card), "59-p-2")
        self.assertEqual(self.sync.card_id(dict(card, type="present"), "my"), "my59-n-0")
        self.request.assert_not_called()

    def test_grade_event_accepts_prefixed_id(self):
        self.assertEqual(self.sync.grade_event("0\tmy59-p-2\tgood", self.NOW), {
            "op": "grade", "item_id": 59, "skill": "produce", "reps": 2,
            "grade": "got_it", "at": datetime.fromtimestamp(self.NOW).isoformat(),
        })
        self.request.assert_not_called()

    def test_import_routes_each_source_and_reports_unknown_prefix(self):
        self.request.side_effect = [b'{"results": [{}]}', b'{"results": [{}, {}]}']
        text = "0\t12-r-3\tgood\n0\tmy59-p-2\tgood\n0\tzz5-r-1\tgood\n0\tmy60-r-0\tagain\n"
        at = datetime.fromtimestamp(self.NOW).isoformat()
        with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(self.sync.lingua_import_grades(text), 3)
        self.assertIn("1 unreadable", stderr.getvalue())
        self.assertEqual(self.request.call_args_list, [
            mock.call(self.sources[""], "POST", "/api/sync", json_body={"events": [
                {"op": "grade", "item_id": 12, "skill": "recognize", "reps": 3, "grade": "got_it", "at": at},
            ]}),
            mock.call(self.sources["my"], "POST", "/api/sync", json_body={"events": [
                {"op": "grade", "item_id": 59, "skill": "produce", "reps": 2, "grade": "got_it", "at": at},
                {"op": "grade", "item_id": 60, "skill": "recognize", "reps": 0, "grade": "nope", "at": at},
            ]}),
        ])

    def test_import_propagates_failure_from_either_server(self):
        for index in (0, 1):
            with self.subTest(server=index):
                self.request.reset_mock()
                failure = OSError("server offline")
                self.request.side_effect = [b'{"results": [{}]}'] * index + [failure]
                with self.assertRaises(OSError) as raised:
                    self.sync.lingua_import_grades("0\t12-r-3\tgood\n0\tmy59-p-2\tgood\n")
                self.assertIs(raised.exception, failure)
                self.assertEqual([call.args[0] for call in self.request.call_args_list],
                                 list(self.sources.values())[:index + 1])

    def test_pool_requests_x4_horizon(self):
        cards = [{"item_id": 59}]
        self.request.return_value = json.dumps({"cards": cards}).encode()
        self.assertEqual(self.sync._pool(self.sources["my"]), cards)
        self.request.assert_called_once_with(
            self.sources["my"], "GET", "/api/pool", query={"days": self.sync.HORIZON_DAYS, "client": "x4"})

    def test_pool_retries_400_with_legacy_days_only(self):
        base = self.sources["my"]
        cards = [{"item_id": 59}]
        self.request.side_effect = [urllib.error.HTTPError(base, 400, "old server", {}, None),
                                    json.dumps({"cards": cards}).encode()]
        self.assertEqual(self.sync._pool(base), cards)
        self.assertEqual(self.request.call_args_list, [
            mock.call(base, "GET", "/api/pool", query={"days": self.sync.HORIZON_DAYS, "client": "x4"}),
            mock.call(base, "GET", "/api/pool", query={"days": 4}),
        ])

    def test_pool_other_http_errors_propagate_without_retry(self):
        for code in (401, 404, 500):
            with self.subTest(code=code):
                self.request.reset_mock()
                failure = urllib.error.HTTPError(self.sources["my"], code, "failure", {}, None)
                self.request.side_effect = failure
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    self.sync._pool(self.sources["my"])
                self.assertIs(raised.exception, failure)
                self.request.assert_called_once()

    def test_pool_none_response_raises(self):
        self.request.return_value = None
        with self.assertRaises(OSError):
            self.sync._pool(self.sources["my"])
        self.request.assert_called_once()

    def test_due_cards_merge_stably_by_day_and_append_reading(self):
        common = {"type": "recognize", "skill": "recognize", "reps": 2,
                  "display": "လွမ်းတယ်", "gloss": "I miss you"}
        repaso = [dict(common, item_id=item, day=day, display="hola", gloss="hello")
                  for item, day in ((12, 1), (13, 0), (14, 0))]
        mingala = [dict(common, item_id=59, day=1, reading="a yan lwan deh"),
                   dict(common, item_id=60, day=0),
                   dict(common, item_id=61, day=0, reading="I miss you")]
        self.request.side_effect = [json.dumps({"cards": cards}).encode() for cards in (repaso, mingala)]
        cards = self.sync.lingua_due_cards()
        self.assertEqual([card["card_id"] for card in cards],
                         ["13-r-2", "14-r-2", "my60-r-2", "my61-r-2", "12-r-2", "my59-r-2"])
        self.assertEqual([card["due"] for card in cards],
                         [self.sync.local_midnight(day) for day in (0, 0, 0, 0, 1, 1)])
        self.assertEqual([card["front"] for card in cards],
                         ["hola", "hola", "လွမ်းတယ်", "လွမ်းတယ်\nI miss you", "hola",
                          "လွမ်းတယ်\na yan lwan deh"])
        self.assertEqual([card["back"] for card in cards],
                         ["hello", "hello", "I miss you", "I miss you", "hello", "I miss you"])
        self.assertEqual([call.args[0] for call in self.request.call_args_list], list(self.sources.values()))

    def test_deck_card_reading_follows_myanmar_display_for_each_card_type(self):
        for card_type in ("recognize", "listen", "present", "produce"):
            with self.subTest(card_type=card_type):
                card = self.sync._deck_card({
                    "item_id": 59, "type": card_type, "skill": "produce" if card_type == "produce" else "recognize",
                    "reps": 2, "display": "လွမ်းတယ်", "reading": "a yan lwan deh",
                    "gloss": "miss", "answer_gloss": "I miss you",
                }, "my")
                if card_type == "produce":
                    self.assertEqual((card["front"], card["back"]), ("miss", "လွမ်းတယ်\na yan lwan deh"))
                else:
                    self.assertEqual((card["front"], card["back"]), ("လွမ်းတယ်\na yan lwan deh", "I miss you"))

    def test_deck_card_omits_reading_when_absent_identical_or_not_myanmar(self):
        for card_type in ("recognize", "produce"):
            for display, reading_fields in (
                ("လွမ်းတယ်", {}),
                ("လွမ်းတယ်", {"reading": None}),
                ("လွမ်းတယ်", {"reading": ""}),
                ("လွမ်းတယ်", {"reading": "လွမ်းတယ်"}),
                ("hola", {"reading": "oh la"}),
            ):
                with self.subTest(card_type=card_type, display=display, reading=reading_fields):
                    card = self.sync._deck_card({
                        "item_id": 59, "type": card_type, "skill": card_type, "reps": 2,
                        "display": display, "gloss": "hello", **reading_fields,
                    }, "my")
                    expected = ("hello", display) if card_type == "produce" else (display, "hello")
                    self.assertEqual((card["front"], card["back"]), expected)

    def test_deck_card_note_separator_depends_on_back_script(self):
        for prefix, card_type, display, gloss, reading, expected_back in (
            ("my", "produce", "လွမ်းတယ်", "miss", "a yan lwan deh", "လွမ်းတယ်\na yan lwan deh\nnote"),
            ("my", "produce", "လွမ်းတယ်", "miss", None, "လွမ်းတယ်\nnote"),
            ("my", "recognize", "လွမ်းတယ်", "miss", "a yan lwan deh", "miss — note"),
            ("my", "recognize", "hello", "မင်္ဂလာ", None, "မင်္ဂလာ\nnote"),
            ("", "recognize", "hola", "hello", None, "hello — note"),
            ("", "produce", "hola", "hello", None, "hola — note"),
        ):
            with self.subTest(prefix=prefix, card_type=card_type, reading=reading, gloss=gloss):
                card = self.sync._deck_card({
                    "item_id": 59, "type": card_type, "skill": card_type, "reps": 2,
                    "display": display, "gloss": gloss, "reading": reading, "note": "note",
                }, prefix)
                self.assertEqual(card["back"], expected_back)


class PictureTests(unittest.TestCase):
    def setUp(self):
        self.sync = importlib.import_module("x4_sync")
        self.enterContext(mock.patch.object(self.sync, "request", side_effect=AssertionError("Network forbidden")))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name) / "data"

    def test_render_picture_newline_adds_height_and_preserves_one_bit_bmp(self):
        if not Path(self.sync.PICTURE_FONT).is_file():
            self.skipTest("Myanmar font missing")
        size = self.sync.PICTURE_SIZES["front"]
        heights = []
        for text in ("မင်္ဂလာ", "မင်္ဂလာ\nmingala"):
            with self.subTest(text=text):
                data = self.sync.render_picture(text, size)
                self.assertEqual(data[:2], b"BM")
                self.assertEqual(struct.unpack_from("<H", data, 28)[0], 1)
                heights.append(abs(struct.unpack_from("<i", data, 22)[0]))
        self.assertGreater(heights[1], heights[0])

    def test_render_picture_uses_bold_script_and_smaller_regular_latin(self):
        if not Path(self.sync.PICTURE_FONT).is_file():
            self.skipTest("Myanmar font missing")
        from PIL import ImageFont

        truetype = ImageFont.truetype
        calls = []

        def record_truetype(font, size, *args, **kwargs):
            calls.append((kwargs.get("index", 0), size))
            return truetype(font, size, *args, **kwargs)

        size = self.sync.PICTURE_SIZES["front"]
        with mock.patch.object(ImageFont, "truetype", side_effect=record_truetype):
            self.sync.render_picture("မင်္ဂလာ\nmingala", size)
        self.assertIn((self.sync.PICTURE_BOLD, size), calls)
        self.assertTrue(any(index == self.sync.PICTURE_REGULAR and px < size for index, px in calls), calls)

    def test_picture_fields_render_deduplicate_and_preserve_latin(self):
        if not Path(self.sync.PICTURE_FONT).is_file():
            self.skipTest("Myanmar font missing")
        text = "မင်္ဂလာ"
        latin = {"front": "hola", "back": "hello", "hint": "greeting"}
        cards = [{"front": text, "back": text, "hint": text},
                 {"front": text, "back": "hello", "hint": "Latin hint"},
                 dict(latin), {"front": "Latin \u1000", "back": "Latin \u109f", "hint": "hint"}]
        pictures = self.sync.picture_fields(cards)
        self.assertEqual(len(pictures), 5)
        self.assertEqual(cards[0]["front"], cards[1]["front"])
        self.assertNotEqual(cards[0]["front"], cards[0]["back"])
        self.assertEqual(len(set(cards[0].values())), 3)
        self.assertEqual(cards[1]["back"], "hello")
        self.assertEqual(cards[1]["hint"], "Latin hint")
        self.assertEqual(cards[2], latin)
        for card, fields in ((cards[0], ("front", "back", "hint")),
                             (cards[1], ("front",)), (cards[3], ("front", "back"))):
            for field in fields:
                with self.subTest(field=field, card=card):
                    self.assertRegex(card[field], r"^img:[0-9a-f]{16}\.bmp$")
                    self.assertIn(card[field][4:], pictures)
        for name, data in pictures.items():
            with self.subTest(name=name):
                self.assertEqual(data[:2], b"BM")
                self.assertEqual(struct.unpack_from("<H", data, 28)[0], 1)
                width = struct.unpack_from("<i", data, 18)[0]
                self.assertGreater(width, 0)
                self.assertLessEqual(width, self.sync.PICTURE_WIDTH)

    def test_push_pictures_rewrites_current_and_removes_only_stale_names(self):
        write, remove, mkdir = mock.Mock(), mock.Mock(), mock.Mock()
        manifest = self.data_dir / "x4-pictures.json"
        first = {"b.bmp": b"BM-b", "a.bmp": b"BM-a"}
        self.sync.push_pictures(first, write, remove, mkdir, self.data_dir)
        mkdir.assert_called_once_with()
        remove.assert_not_called()
        self.assertEqual(write.call_args_list, [mock.call(name, data) for name, data in first.items()])
        self.assertEqual(json.loads(manifest.read_text()), ["a.bmp", "b.bmp"])

        write.reset_mock()
        remove.reset_mock()
        mkdir.reset_mock()
        current = {"c.bmp": b"BM-c", "b.bmp": b"BM-b"}
        operations = mock.Mock()
        for name, callback in (("mkdir", mkdir), ("write", write), ("remove", remove)):
            operations.attach_mock(callback, name)
        with mock.patch.object(Path, "write_text", autospec=True, side_effect=Path.write_text) as save:
            operations.attach_mock(save, "save")
            self.sync.push_pictures(current, write, remove, mkdir, self.data_dir)
        self.assertEqual(operations.mock_calls, [
            mock.call.mkdir(),
            *[mock.call.write(name, data) for name, data in current.items()],
            mock.call.remove(f"{self.sync.IMG_DIR}/a.bmp"),
            mock.call.save(manifest, json.dumps(["b.bmp", "c.bmp"])),
        ])
        mkdir.assert_called_once_with()
        remove.assert_called_once_with(f"{self.sync.IMG_DIR}/a.bmp")
        self.assertEqual(write.call_args_list, [mock.call(name, data) for name, data in current.items()])
        self.assertEqual(json.loads(manifest.read_text()), ["b.bmp", "c.bmp"])

        write.reset_mock()
        remove.reset_mock()
        mkdir.reset_mock()
        self.sync.push_pictures({}, write, remove, mkdir, self.data_dir)
        mkdir.assert_not_called()
        write.assert_not_called()
        self.assertEqual(remove.call_args_list, [mock.call(f"{self.sync.IMG_DIR}/{name}")
                                                for name in ("b.bmp", "c.bmp")])
        self.assertEqual(json.loads(manifest.read_text()), [])

    def test_push_pictures_unreadable_manifest_is_empty(self):
        manifest = self.data_dir / "x4-pictures.json"
        self.data_dir.mkdir()
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                write, remove, mkdir = mock.Mock(), mock.Mock(), mock.Mock()
                manifest.write_text("{invalid JSON")
                if unreadable:
                    with mock.patch.object(Path, "read_text", side_effect=OSError("unreadable")):
                        self.sync.push_pictures({"a.bmp": b"BM-a"}, write, remove, mkdir, self.data_dir)
                else:
                    self.sync.push_pictures({"a.bmp": b"BM-a"}, write, remove, mkdir, self.data_dir)
                remove.assert_not_called()
                mkdir.assert_called_once_with()
                write.assert_called_once_with("a.bmp", b"BM-a")
                self.assertEqual(json.loads(manifest.read_text()), ["a.bmp"])


if __name__ == "__main__":
    unittest.main()
