"""USB contracts using only stdlib fakes; run: python3 tools/test_x4_usb.py."""

import itertools
import io
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import x4_sync
import x4_usb


LOG = b"[123] [INF] something\n"


def frame(command, path, extra=b""):
    encoded = path.encode("utf-8")
    return b"CMND" + command + struct.pack("<H", len(encoded)) + encoded + extra


class FakeSerial:
    def __init__(self, incoming=b"", on_write=None):
        self.incoming = incoming
        self.on_write = on_write
        self.writes = []
        self.closed = False

    def write(self, data):
        assert isinstance(data, bytes)
        self.writes.append(data)
        if self.on_write:
            self.on_write(data)
        return len(data)

    def read(self, n):
        if n == 0:
            return b""
        if not self.incoming:
            return b""
        # Exercise partial reads of size, payload, and CRC too.
        result = self.incoming[:min(n, 7)]
        self.incoming = self.incoming[len(result):]
        return result

    def readline(self):
        result = b""
        while not result.endswith(b"\n"):
            result += self.read(1)
        return result

    def close(self):
        self.closed = True


class OfflineTest(unittest.TestCase):
    def setUp(self):
        # Fail immediately if a test accidentally reaches real serial or networking.
        for patcher in (
            mock.patch.dict(sys.modules, {"serial": None}),
            mock.patch("socket.socket", side_effect=AssertionError("Network forbidden")),
            mock.patch("socket.create_connection", side_effect=AssertionError("Network forbidden")),
            mock.patch("x4_sync.request", side_effect=AssertionError("Network forbidden")),
            mock.patch("x4_lookups.request", side_effect=AssertionError("Network forbidden")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class UsbTests(OfflineTest):
    def setUp(self):
        super().setUp()
        # Let ignored/unrecognized replies time out without real waiting.
        self.enterContext(mock.patch("x4_usb.time.time", side_effect=itertools.count(step=0.01)))

    def test_usb_error_is_oserror(self):
        self.assertTrue(issubclass(x4_usb.UsbError, OSError))

    def test_read_binary_and_empty_files_with_logs(self):
        path = "/review/é.tsv"
        for data in (bytes(range(256)) * 3, b""):
            with self.subTest(size=len(data)):
                ser = FakeSerial(LOG + b"READY\n" + struct.pack("<I", len(data))
                                 + data + struct.pack("<I", zlib.crc32(data)))
                self.assertEqual(x4_usb.X4Usb(ser=ser).read(path), data)
                self.assertEqual(ser.writes, [frame(b"T", path)])
                self.assertEqual(ser.incoming, b"")

    def test_read_missing_file(self):
        ser = FakeSerial(LOG + b"ERR:fopen\n")
        self.assertIsNone(x4_usb.X4Usb(ser=ser).read("/missing"))
        self.assertEqual(ser.writes, [frame(b"T", "/missing")])

    def test_read_other_errors(self):
        for reply in (b"ERR:not_on_home", b"ERR:read"):
            with self.subTest(reply=reply):
                with self.assertRaises(x4_usb.UsbError):
                    x4_usb.X4Usb(ser=FakeSerial(LOG + reply + b"\n")).read("/file")

    def test_read_crc_mismatch(self):
        data = b"grades"
        ser = FakeSerial(b"READY\n" + struct.pack("<I", len(data)) + data
                         + struct.pack("<I", zlib.crc32(data) ^ 1))
        with self.assertRaises(x4_usb.UsbError):
            x4_usb.X4Usb(ser=ser).read("/file")

    def test_set_clock_decimal_frame_returns_ok_and_errors_ignoring_logs(self):
        for epoch in (0, 1800000000, 2147483648):
            for reply in ("OK", "ERR:clock_rejected", "ERR:unknown_cmd", "ERR:not_on_home"):
                with self.subTest(epoch=epoch, reply=reply):
                    ser = FakeSerial(LOG + b"another log line\n" + LOG + reply.encode() + b"\n")
                    self.assertEqual(x4_usb.X4Usb(ser=ser).set_clock(epoch), reply)
                    self.assertEqual(ser.writes, [frame(b"C", str(epoch))])
                    self.assertEqual(ser.incoming, b"")

    def test_remove_success_and_errors(self):
        for reply in (b"OK", b"ERR:not_found", b"ERR:not_on_home", b"ERR:remove"):
            with self.subTest(reply=reply):
                ser = FakeSerial(LOG + reply + b"\n")
                dev = x4_usb.X4Usb(ser=ser)
                if reply in (b"OK", b"ERR:not_found"):
                    dev.remove("/review/é.tsv")
                else:
                    with self.assertRaises(x4_usb.UsbError):
                        dev.remove("/review/é.tsv")
                self.assertEqual(ser.writes, [frame(b"R", "/review/é.tsv")])

    def test_mkdir_success_and_errors(self):
        for reply in (b"OK", b"ERR:mkdir", b"READY", b"unexpected"):
            with self.subTest(reply=reply):
                ser = FakeSerial(LOG + reply + b"\n")
                dev = x4_usb.X4Usb(ser=ser)
                if reply == b"OK":
                    dev.mkdir("/review")
                else:
                    with self.assertRaises(x4_usb.UsbError):
                        dev.mkdir("/review")
                self.assertEqual(ser.writes, [frame(b"K", "/review")])

    def upload(self, data, final=b"OK"):
        expected = [frame(b"W", "/review/é.tsv", struct.pack("<I", len(data)))]
        chunks = [data[i:i + 256] for i in range(0, len(data), 256)]
        expected += chunks + [struct.pack("<I", zlib.crc32(data))]
        ser = FakeSerial()

        def respond(payload):
            index = len(ser.writes) - 1
            # A subsequent write cannot precede consuming READY or the previous ACK.
            self.assertEqual(ser.incoming, b"")
            self.assertLess(index, len(expected))
            self.assertEqual(payload, expected[index])
            if index == 0:
                ser.incoming = LOG + b"READY\n"
            elif index <= len(chunks):
                ser.incoming = b"\x06"
            else:
                ser.incoming = LOG + final + b"\n"

        ser.on_write = respond
        return ser, expected

    def test_write_chunks_crc_and_ack_order(self):
        data = bytes(i % 256 for i in range(600))
        ser, expected = self.upload(data)
        x4_usb.X4Usb(ser=ser).write("/review/é.tsv", data)
        self.assertEqual(ser.writes, expected)
        self.assertEqual([len(chunk) for chunk in ser.writes[1:-1]], [256, 256, 88])
        self.assertEqual(b"".join(ser.writes[1:-1]), data)
        self.assertEqual(ser.incoming, b"")

    def test_write_empty_file(self):
        ser, expected = self.upload(b"")
        x4_usb.X4Usb(ser=ser).write("/review/é.tsv", b"")
        self.assertEqual(ser.writes, expected)
        self.assertEqual(ser.incoming, b"")

    def test_write_rejects_non_ready(self):
        for reply in (b"ERR:not_on_home", b"OK", b"unexpected"):
            with self.subTest(reply=reply):
                ser = FakeSerial(LOG + reply + b"\n")
                with self.assertRaises(x4_usb.UsbError):
                    x4_usb.X4Usb(ser=ser).write("/file", b"data")
                self.assertEqual(ser.writes, [frame(b"W", "/file", struct.pack("<I", 4))])

    def test_write_rejects_non_ok_final_reply(self):
        for reply in (b"ERR:crc", b"READY", b"unexpected"):
            with self.subTest(reply=reply):
                ser, expected = self.upload(b"data", final=reply)
                with self.assertRaises(x4_usb.UsbError):
                    x4_usb.X4Usb(ser=ser).write("/review/é.tsv", b"data")
                self.assertEqual(ser.writes, expected)

    def test_close(self):
        ser = FakeSerial()
        x4_usb.X4Usb(ser=ser).close()
        self.assertTrue(ser.closed)

    def test_find_port_sorted_and_missing(self):
        with mock.patch("x4_usb.glob.glob", return_value=["/dev/cu.usbmodem9", "/dev/cu.usbmodem1"]) as glob:
            self.assertEqual(x4_usb.find_port(), "/dev/cu.usbmodem1")
            glob.assert_called_once_with("/dev/cu.usbmodem*")
        with mock.patch("x4_usb.glob.glob", return_value=[]):
            with self.assertRaises(x4_usb.UsbError):
                x4_usb.find_port()


class SyncTests(OfflineTest):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name)
        self.dev = mock.Mock(spec=["set_clock", "read", "remove", "mkdir", "write"])
        self.dev.set_clock.return_value = "OK"
        self.files = {}
        self.dev.read.side_effect = self.files.get
        self.now = 1800000000.75
        self.enterContext(mock.patch("x4_sync.time.time", return_value=self.now))
        self.importer = self.enterContext(mock.patch("x4_sync.lingua_import_grades"))
        self.due = self.enterContext(mock.patch("x4_sync.lingua_due_cards", return_value=[]))

    def test_backup_import_delete_then_upload(self):
        for grades in ("0\t1-r-0\tgood\né\n".encode(), b""):
            with self.subTest(grades=grades), tempfile.TemporaryDirectory() as directory:
                data_dir = Path(directory) / "backup"
                self.dev.reset_mock()
                self.files["/review/grades.tsv"] = grades
                cards = [{"card_id": "2-r-0", "front": "niño", "back": "child", "hint": ""}]
                self.due.return_value = cards

                def import_grades(text):
                    backups = list(data_dir.glob("grades-*.tsv"))
                    self.assertEqual(len(backups), 1)
                    self.assertEqual(backups[0].read_bytes(), grades)
                    self.assertEqual(text, grades.decode("utf-8"))
                    self.assertEqual(self.dev.mock_calls, [mock.call.set_clock(int(self.now)), mock.call.read("/review/grades.tsv")])
                    return 7

                self.importer.side_effect = import_grades
                self.assertEqual(x4_sync.run_usb(self.dev, data_dir), (7, 1, 0))
                self.assertEqual(self.dev.mock_calls, [
                    mock.call.set_clock(int(self.now)),
                    mock.call.read("/review/grades.tsv"),
                    mock.call.remove("/review/grades.tsv"),
                    mock.call.read(x4_sync.WORDDEX_PATH),
                    mock.call.mkdir("/review"),
                    mock.call.remove("/review/state.bin"),
                    mock.call.remove("/review/again.bin"),
                    mock.call.mkdir("/review"),
                    mock.call.write("/review/due.tsv", x4_sync.due_tsv(cards)),
                    mock.call.remove("/review/my/state.bin"),
                    mock.call.remove("/review/my/again.bin"),
                    mock.call.remove("/review/my/due.tsv"),
                ])

    def test_clock_warning_for_every_non_ok_reply_continues_sync(self):
        cards = [{"card_id": "1-r-0", "front": "hola", "back": "hello", "due": 1800000000}]
        self.due.return_value = cards
        for reply in ("OK", "ERR:clock_rejected", "ERR:unknown_cmd", "READY", "", None):
            with self.subTest(reply=reply):
                self.dev.reset_mock()
                self.dev.set_clock.return_value = reply
                with mock.patch.object(sys, "stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual(x4_sync.run_usb(self.dev, self.data_dir), (0, 1, 0))
                self.assertEqual(self.dev.mock_calls, [
                    mock.call.set_clock(int(self.now)),
                    mock.call.read("/review/grades.tsv"),
                    mock.call.read(x4_sync.WORDDEX_PATH),
                    mock.call.mkdir("/review"),
                    mock.call.remove("/review/state.bin"),
                    mock.call.remove("/review/again.bin"),
                    mock.call.mkdir("/review"),
                    mock.call.write("/review/due.tsv", x4_sync.due_tsv(cards)),
                    mock.call.remove("/review/my/state.bin"),
                    mock.call.remove("/review/my/again.bin"),
                    mock.call.remove("/review/my/due.tsv"),
                ])
                if reply == "OK":
                    self.assertEqual(stderr.getvalue(), "")
                else:
                    self.assertTrue(stderr.getvalue().strip())
                    self.assertIn("clock", stderr.getvalue().lower())

    def test_import_failure_preserves_device_and_backup(self):
        grades = b"0\t1-r-0\tagain\n"
        self.files["/review/grades.tsv"] = grades
        failure = RuntimeError("import failed")
        self.importer.side_effect = failure
        with self.assertRaises(RuntimeError) as raised:
            x4_sync.run_usb(self.dev, self.data_dir)
        self.assertIs(raised.exception, failure)
        self.importer.assert_called_once_with(grades.decode())
        self.assertEqual(self.dev.mock_calls, [mock.call.set_clock(int(self.now)), mock.call.read("/review/grades.tsv")])
        self.due.assert_not_called()
        backups = list(self.data_dir.glob("grades-*.tsv"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), grades)

    def test_burmese_pictures_are_written_before_due_deck(self):
        self.due.return_value = [
            {"card_id": "my59-r-2", "front": "မင်္ဂလာ", "back": "hello", "hint": "မြန်မာ"},
            {"card_id": "12-r-3", "front": "hola", "back": "hello", "hint": ""},
        ]
        with mock.patch("x4_sync.render_picture", return_value=b"BM-fake") as render:
            self.assertEqual(x4_sync.run_usb(self.dev, self.data_dir), (0, 2, 0))
        self.assertEqual(render.call_args_list, [
            mock.call("မင်္ဂလာ", x4_sync.PICTURE_SIZES["front"]),
            mock.call("မြန်မာ", x4_sync.PICTURE_SIZES["hint"]),
        ])
        writes = self.dev.write.call_args_list
        self.assertEqual(len(writes), 4)
        self.assertEqual(writes[-2].args[0], "/review/due.tsv")
        self.assertEqual(writes[-1].args[0], "/review/my/due.tsv")
        deck = writes[-1].args[1].decode("utf-8").splitlines()
        burmese = deck[0].split("\t")
        self.assertEqual(burmese[0], "my59-r-2")
        self.assertTrue(burmese[1].startswith("img:"))
        self.assertTrue(burmese[3].startswith("img:"))
        self.assertEqual(len(deck), 1)
        self.assertEqual(writes[-2].args[1], b"12-r-3\thola\thello\t\n")
        self.assertEqual(writes[:-2], [mock.call(f"/review/img/{field[4:]}", b"BM-fake")
                                     for field in (burmese[1], burmese[3])])
        self.assertIn(mock.call.mkdir(x4_sync.IMG_DIR), self.dev.mock_calls)
        self.assertNotIn(mock.call("/review/due.tsv"), self.dev.remove.call_args_list)
        self.assertNotIn(mock.call("/review/my/due.tsv"), self.dev.remove.call_args_list)
        self.assertEqual(self.dev.mock_calls[3:], [
            mock.call.mkdir("/review"),
            mock.call.mkdir(x4_sync.IMG_DIR),
            *[mock.call.write(*call.args) for call in writes[:-2]],
            mock.call.remove("/review/state.bin"),
            mock.call.remove("/review/again.bin"),
            mock.call.mkdir("/review"),
            mock.call.write(*writes[-2].args),
            mock.call.remove("/review/my/state.bin"),
            mock.call.remove("/review/my/again.bin"),
            mock.call.mkdir("/review/my"),
            mock.call.write(*writes[-1].args),
        ])

    def test_missing_grades_and_zero_cards_only_clear_old_deck(self):
        with mock.patch("x4_sync.worddex_send") as send:
            self.assertEqual(x4_sync.run_usb(self.dev, self.data_dir), (0, 0, 0))
        send.assert_not_called()
        self.importer.assert_not_called()
        self.due.assert_called_once_with()
        self.assertEqual(list(self.data_dir.iterdir()), [self.data_dir / "x4-pictures.json"])
        self.assertEqual((self.data_dir / "x4-pictures.json").read_text(), "[]")
        self.assertEqual(self.dev.mock_calls, [
            mock.call.set_clock(int(self.now)),
            mock.call.read("/review/grades.tsv"),
            mock.call.read(x4_sync.WORDDEX_PATH),
            mock.call.remove("/review/state.bin"),
            mock.call.remove("/review/again.bin"),
            mock.call.remove("/review/due.tsv"),
            mock.call.remove("/review/my/state.bin"),
            mock.call.remove("/review/my/again.bin"),
            mock.call.remove("/review/my/due.tsv"),
        ])

    def test_only_mingala_cards_remove_repaso_deck_and_write_mingala(self):
        cards = [{"card_id": "my59-r-2", "front": "hello", "back": "greeting", "hint": ""}]
        self.due.return_value = cards
        self.assertEqual(x4_sync.run_usb(self.dev, self.data_dir), (0, 1, 0))
        self.assertEqual(self.dev.mock_calls, [
            mock.call.set_clock(int(self.now)),
            mock.call.read("/review/grades.tsv"),
            mock.call.read(x4_sync.WORDDEX_PATH),
            mock.call.mkdir("/review"),
            mock.call.remove("/review/state.bin"),
            mock.call.remove("/review/again.bin"),
            mock.call.remove("/review/due.tsv"),
            mock.call.remove("/review/my/state.bin"),
            mock.call.remove("/review/my/again.bin"),
            mock.call.mkdir("/review/my"),
            mock.call.write("/review/my/due.tsv", b"my59-r-2\thello\tgreeting\t\n"),
        ])

    def test_worddex_backup_and_rewrite_only_kept_line_before_due_cards(self):
        lines = ["0\thola\tBook\tAuthor", "1\tniño\tBook\tAuthor", "2\tadiós\tBook\tAuthor"]
        words = ("\n".join(lines) + "\n").encode()
        self.files[x4_sync.WORDDEX_PATH] = words
        self.files["/review/grades.tsv"] = b"0\t1-r-0\tgood\n"
        self.importer.return_value = 1

        def send(text):
            backups = list(self.data_dir.glob("worddex-*.tsv"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), words)
            self.assertEqual(text, words.decode())
            self.importer.assert_called_once_with("0\t1-r-0\tgood\n")
            self.assertEqual(self.dev.mock_calls, [
                mock.call.set_clock(int(self.now)),
                mock.call.read("/review/grades.tsv"),
                mock.call.remove("/review/grades.tsv"),
                mock.call.read(x4_sync.WORDDEX_PATH),
            ])
            self.due.assert_not_called()
            return 2, [lines[2]]

        def due():
            self.dev.write.assert_called_once_with(x4_sync.WORDDEX_PATH, (lines[2] + "\n").encode())
            return []

        self.due.side_effect = due
        with mock.patch("x4_sync.worddex_send", side_effect=send) as sender:
            self.assertEqual(x4_sync.run_usb(self.dev, self.data_dir), (1, 0, 2))
        sender.assert_called_once_with(words.decode())
        self.assertEqual(self.dev.mock_calls, [
            mock.call.set_clock(int(self.now)),
            mock.call.read("/review/grades.tsv"),
            mock.call.remove("/review/grades.tsv"),
            mock.call.read(x4_sync.WORDDEX_PATH),
            mock.call.remove(x4_sync.WORDDEX_PATH),
            mock.call.mkdir("/review"),
            mock.call.write(x4_sync.WORDDEX_PATH, (lines[2] + "\n").encode()),
            mock.call.remove("/review/state.bin"),
            mock.call.remove("/review/again.bin"),
            mock.call.remove("/review/due.tsv"),
            mock.call.remove("/review/my/state.bin"),
            mock.call.remove("/review/my/again.bin"),
            mock.call.remove("/review/my/due.tsv"),
        ])

    def test_worddex_all_sent_removes_file_without_rewriting(self):
        words = b"0\tone\tBook\tAuthor\n1\ttwo\tBook\tAuthor\n2\tthree\tBook\tAuthor\n"
        self.files[x4_sync.WORDDEX_PATH] = words
        with mock.patch("x4_sync.worddex_send", return_value=(3, [])) as send:
            self.assertEqual(x4_sync.run_usb(self.dev, self.data_dir), (0, 0, 3))
        send.assert_called_once_with(words.decode())
        backups = list(self.data_dir.glob("worddex-*.tsv"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), words)
        self.assertEqual(self.dev.remove.call_args_list, [
            mock.call(x4_sync.WORDDEX_PATH),
            mock.call("/review/state.bin"),
            mock.call("/review/again.bin"),
            mock.call("/review/due.tsv"),
            mock.call("/review/my/state.bin"),
            mock.call("/review/my/again.bin"),
            mock.call("/review/my/due.tsv"),
        ])
        self.dev.mkdir.assert_not_called()
        self.dev.write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
