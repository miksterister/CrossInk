"""Contract tests; run with python3 tools/test_x4_tools.py (stdlib only)."""

import email.parser
import email.policy
import http.server
import importlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit


# Import the scripts as public modules without leaving bytecode in the repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))


class FakeCrossInk:
    """A device whose files survive even when its HTTP listener is stopped."""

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

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base_url = "http://127.0.0.1:{}".format(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.stopped = False

    def stop(self):
        if not self.stopped:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=2)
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
        self.device.book("epub_9", "lookup|D\n", "Book")
        cards = [{"card_id": "abc", "front": "a\tb\nc\\d 世界", "back": "答\n\t\\", "hint": "h\t\n\\"},
                 {"card_id": "Z_9-", "front": "plain", "back": "back", "hint": ""}]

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
        expected = "abc\ta\\tb\\nc\\\\d 世界\t答\\n\\t\\\\\th\\t\\n\\\\\nZ_9-\tplain\tback\t\n".encode()
        self.assertEqual(self.device.uploads, [("/review", "due.tsv", expected)])
        self.assertEqual(self.device.files["/review/due.tsv"], expected)
        self.assertNotIn("/review/state.bin", self.device.files)
        self.assertNotIn(self.GRADE_PATH, self.device.files)
        self.assertEqual(self.rows(), b"lookup\tD\tBook\tepub_9\n")
        requests = self.device.requests
        download = requests.index(("GET", "/download", self.GRADE_PATH))
        grade_delete = requests.index(("POST", "/delete", self.GRADE_PATH))
        upload = requests.index(("POST", "/upload", "/review"))
        self.assertLess(download, grade_delete)
        for path in ("/review/due.tsv", "/review/state.bin"):
            deletion = requests.index(("POST", "/delete", path))
            self.assertLess(grade_delete, deletion)
            self.assertLess(deletion, upload)
        self.assertLess(upload, requests.index(("GET", "/api/files", "/.crosspoint")))
        self.assertNotIn(("POST", "/mkdir", "/"), requests)

    def test_missing_review_directory_and_404_files_are_allowed(self):
        self.device.directories.remove("/review")
        del self.device.files[self.GRADE_PATH]
        cards = [{"card_id": "one", "front": "f", "back": "b", "hint": ""}]
        with mock.patch.object(self.sync, "lingua_import_grades") as importer, \
                mock.patch.object(self.sync, "lingua_due_cards", return_value=cards):
            self.assertEqual(self.sync.run(self.device.base_url, self.data_dir), (0, 1, 0))
        importer.assert_not_called()
        self.assertIn("/review", self.device.directories)
        self.assertEqual(self.device.uploads, [("/review", "due.tsv", b"one\tf\tb\t\n")])
        requests = self.device.requests
        listing = requests.index(("GET", "/api/files", "/"))
        mkdir = requests.index(("POST", "/mkdir", "/"))
        upload = requests.index(("POST", "/upload", "/review"))
        self.assertLess(listing, mkdir)
        self.assertLess(mkdir, upload)
        for path in ("/review/due.tsv", "/review/state.bin"):
            self.assertLess(requests.index(("POST", "/delete", path)), upload)
        self.assertNotIn(("POST", "/delete", self.GRADE_PATH), requests)


if __name__ == "__main__":
    unittest.main()
