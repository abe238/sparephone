"""The armed service keeps a masked, timestamped copy of its log in the state folder."""
import logging
import os
import stat
import tempfile
import unittest
from pathlib import Path

from sparephone.macbt import runtime


class SessionLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = logging.getLogger()
        self.before = list(self.root.handlers)
        self.level = self.root.level
        self.root.setLevel(logging.INFO)
        self.addCleanup(self._restore)

    def _restore(self):
        for handler in list(self.root.handlers):
            if handler not in self.before:
                self.root.removeHandler(handler)
                handler.close()
        self.root.setLevel(self.level)

    def test_the_file_is_private_timestamped_and_masked(self):
        path = runtime.add_session_log(self.tmp.name)
        logging.getLogger("sparephone.test").info("caller +12025550123 rang")
        for handler in self.root.handlers:
            handler.flush()
        self.assertEqual(path, Path(self.tmp.name) / runtime.SESSION_LOG_FILE)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        text = path.read_text()
        self.assertIn("rang", text)
        self.assertNotIn("12025550123", text)
        # N1: the date and the time of day to the millisecond both survive; only the message is masked
        self.assertRegex(text, r"(?m)^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO sparephone\.test: ")

    def test_hostile_strings_never_show_a_number_or_an_address_and_the_timestamp_stays(self):
        path = runtime.add_session_log(self.tmp.name)
        log = logging.getLogger("sparephone.test")
        hostile = ["ATD5550123;", "C5550123", "5550123a", "fe5550123", "tel:+1-206-555-0123.", "x00:11:22:33:44:55x",
                   "_00-11-22-33-44-55_", "a00_11_22_33_44_55b", "peer 00:11:22:33:44:55/P"]
        for text in hostile:
            log.info("got %s here", text)
        try:
            raise ValueError("bad 5550123 at 00:11:22:33:44:55")
        except ValueError:
            log.exception("failed")
        for handler in self.root.handlers:
            handler.flush()
        text = path.read_text()
        for needle in ("5550123", "555-0123", "11:22:33", "11-22-33", "11_22_33"):
            self.assertNotIn(needle, text)
        stamped = [line for line in text.splitlines() if " INFO sparephone.test: got " in line]
        self.assertEqual(len(stamped), len(hostile))
        for line in stamped:
            self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO ")

    def test_adding_it_twice_adds_one_handler_and_masking_still_holds(self):
        runtime.setup_masking()
        runtime.add_session_log(self.tmp.name)
        count = len(self.root.handlers)
        runtime.add_session_log(self.tmp.name)
        self.assertEqual(len(self.root.handlers), count)
        self.assertTrue(runtime.masking_ok())
        runtime.setup_masking()                      # a later setup keeps the timestamp pattern
        logging.getLogger("sparephone.test").info("again")
        for handler in self.root.handlers:
            handler.flush()
        self.assertRegex((Path(self.tmp.name) / runtime.SESSION_LOG_FILE).read_text(), r"\d\d:\d\d:\d\d,\d{3} INFO")

    def test_the_armed_build_adds_it(self):
        source = (Path(runtime.__file__).resolve().parents[1] / "backend_bumble.py").read_text()
        armed = source.index("self._armed_parts()")
        self.assertIn("runtime.add_session_log(state_dir)", source[armed:armed + 200])


if __name__ == "__main__":
    unittest.main()
