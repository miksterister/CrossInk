"""Isolated autosync tests: python3 tools/test_x4_autosync.py."""

import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import x4_autosync


class TickTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state_path = Path(temporary.name) / "autosync.json"
        self.port = "/dev/cu.fake-x4"
        self.port_finder = Mock(return_value=self.port)
        self.sync = Mock(return_value=(17, 29, 0))
        self.say = Mock()
        # Fail immediately if a test ever escapes its injected dependencies.
        for target in ("x4_autosync.x4_usb.X4Usb", "x4_autosync.subprocess.run"):
            guard = patch(target, side_effect=AssertionError("External side effect"))
            guard.start()
            self.addCleanup(guard.stop)

    def tick(self):
        return x4_autosync.tick(
            port_finder=self.port_finder,
            sync=self.sync,
            state_path=self.state_path,
            say=self.say,
            is_flashing=lambda: False,
        )

    def test_flashing_skips_without_touching_the_port_or_state(self):
        self.write_state({"told_home": True})
        finder = Mock(side_effect=AssertionError("port opened while flashing"))
        result = x4_autosync.tick(port_finder=finder, sync=self.sync, state_path=self.state_path,
                                  say=self.say, is_flashing=lambda: True)
        self.assertEqual(result, "flashing")
        self.assertEqual(x4_autosync.load_state(self.state_path), {"told_home": True})

    def write_state(self, state):
        self.state_path.write_text(json.dumps(state))

    def read_state(self):
        return json.loads(self.state_path.read_text())

    def test_absent_resets_nonempty_state(self):
        self.port_finder.return_value = None
        for state in ({"synced": True, "at": 123}, {"told_home": True}, {"told_error": True}):
            with self.subTest(state=state):
                self.write_state(state)
                self.assertEqual(self.tick(), "absent")
                self.assertEqual(self.read_state(), {})
        self.sync.assert_not_called()
        self.say.assert_not_called()

    def test_absent_preserves_missing_or_empty_state(self):
        self.port_finder.return_value = None
        self.assertEqual(self.tick(), "absent")
        self.assertFalse(self.state_path.exists())
        for content in ("", "{}"):
            with self.subTest(content=content):
                self.state_path.write_text(content)
                with patch.object(x4_autosync, "save_state") as save:
                    self.assertEqual(self.tick(), "absent")
                    save.assert_not_called()
                self.assertEqual(self.state_path.read_text(), content)
        self.sync.assert_not_called()
        self.say.assert_not_called()

    def test_synced_connection_is_done(self):
        state = {"synced": True, "at": 123}
        self.write_state(state)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.read_state(), state)
        self.sync.assert_not_called()
        self.say.assert_not_called()

    def test_success_saves_timestamp_and_announces_counts(self):
        with patch.object(x4_autosync.time, "time", return_value=1700000000.75):
            self.assertEqual(self.tick(), "synced")
        self.port_finder.assert_called_once_with()
        self.sync.assert_called_once_with(self.port)
        self.assertEqual(self.read_state(), {"synced": True, "at": 1700000000})
        self.assertIs(type(self.read_state()["at"]), int)
        self.say.assert_called_once_with("Synced: 17 grades in, 29 cards out. You can unplug.")
        self.assertEqual(self.tick(), "done")
        self.sync.assert_called_once_with(self.port)
        self.say.assert_called_once()

    def test_success_announces_words_sent_to_worddex(self):
        self.sync.return_value = (17, 29, 3)
        self.assertEqual(self.tick(), "synced")
        self.sync.assert_called_once_with(self.port)
        self.assertTrue(self.read_state()["synced"])
        self.say.assert_called_once_with(
            "Synced: 17 grades in, 29 cards out, 3 words to WordDex. You can unplug.")

    def test_default_sync_announces_worddex_count_and_closes_device(self):
        with patch("x4_autosync.x4_usb.X4Usb") as device, \
                patch("x4_autosync.x4_sync.run_usb", return_value=(2, 5, 4)) as sync:
            self.assertEqual(x4_autosync.tick(
                port_finder=self.port_finder, state_path=self.state_path, say=self.say, is_flashing=lambda: False), "synced")
        device.assert_called_once_with(self.port)
        sync.assert_called_once_with(device.return_value)
        device.return_value.close.assert_called_once_with()
        self.say.assert_called_once_with(
            "Synced: 2 grades in, 5 cards out, 4 words to WordDex. You can unplug.")

    def test_failures_retry_and_notify_once_until_unplugged(self):
        cases = (
            ("ERR:not_on_home: busy", "not_home", "told_home", "Home screen"),
            ("transfer timed out", "failed", "told_error", "transfer timed out"),
        )
        for error, result, flag, message in cases:
            with self.subTest(error=error):
                self.write_state({})
                self.sync.reset_mock()
                self.say.reset_mock()
                self.sync.side_effect = RuntimeError(error)
                self.port_finder.return_value = self.port
                for _ in range(3):
                    self.assertEqual(self.tick(), result)
                    self.assertEqual(self.read_state(), {flag: True})
                self.assertEqual(self.sync.call_args_list, [((self.port,),)] * 3)
                self.say.assert_called_once()
                self.assertIn(message, self.say.call_args.args[0])

                self.port_finder.return_value = None
                self.assertEqual(self.tick(), "absent")
                self.assertEqual(self.read_state(), {})
                self.assertEqual(self.sync.call_count, 3)
                self.say.assert_called_once()

                self.port_finder.return_value = self.port
                self.assertEqual(self.tick(), result)
                self.assertEqual(self.sync.call_count, 4)
                self.assertEqual(self.say.call_count, 2)
                self.assertIn(message, self.say.call_args.args[0])
                self.sync.side_effect = None
                self.assertEqual(self.tick(), "synced")
                self.assertTrue(self.read_state()["synced"])
                self.assertNotIn(flag, self.read_state())

    def test_unplugging_allows_another_successful_sync(self):
        self.assertEqual(self.tick(), "synced")
        self.port_finder.return_value = None
        self.assertEqual(self.tick(), "absent")
        self.say.assert_called_once()
        self.port_finder.return_value = self.port
        self.assertEqual(self.tick(), "synced")
        self.assertEqual(self.sync.call_count, 2)
        self.assertEqual(self.say.call_count, 2)

    def test_corrupt_state_is_treated_as_empty(self):
        self.state_path.write_text("{not JSON")
        self.assertEqual(self.tick(), "synced")
        self.sync.assert_called_once_with(self.port)
        self.assertTrue(self.read_state()["synced"])
        self.say.assert_called_once()


class FindX4Tests(unittest.TestCase):
    def test_filters_usb_ids_and_callout_devices(self):
        x4 = SimpleNamespace(device="/dev/cu.usbmodem-x4", vid=0x303A, pid=0x1001)
        others = [
            SimpleNamespace(device="/dev/cu.arduino", vid=0x2341, pid=0x1001),
            SimpleNamespace(device="/dev/cu.wrong-product", vid=0x303A, pid=0x9999),
            SimpleNamespace(device="/dev/tty.usbmodem-x4", vid=0x303A, pid=0x1001),
            SimpleNamespace(device="/dev/cu.unknown", vid=None, pid=None),
        ]
        # Provide only the enumeration API; pyserial need not be installed.
        serial = ModuleType("serial")
        serial.tools = ModuleType("serial.tools")
        serial.tools.list_ports = ModuleType("serial.tools.list_ports")
        serial.tools.list_ports.comports = Mock()
        modules = {
            "serial": serial,
            "serial.tools": serial.tools,
            "serial.tools.list_ports": serial.tools.list_ports,
        }
        with patch.dict(sys.modules, modules):
            with patch("serial.tools.list_ports.comports") as comports:
                for ports, expected in ((others + [x4], x4.device), (others, None), ([], None)):
                    with self.subTest(devices=[p.device for p in ports]):
                        comports.reset_mock()
                        comports.return_value = ports
                        self.assertEqual(x4_autosync.find_x4(), expected)
                        comports.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
