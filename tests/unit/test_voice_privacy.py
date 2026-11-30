"""What the voice agent writes down: nothing by default, and never a phone number."""
import logging
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone.voice.session import TranscriptFile  # noqa: E402
from voice_fakes import Sim, say  # noqa: E402

CALLER_WORDS = "my secret word is pineapple and my number is 206 555 0142."
MODEL_WORDS = "Understood, zucchini noted."


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class TestNoWordsInLogs(unittest.TestCase):
    def test_nothing_from_the_transcript_reaches_a_log_line(self):
        h = Capture()
        root = logging.getLogger()
        old = root.level
        root.addHandler(h)
        root.setLevel(logging.DEBUG)
        try:
            sim = Sim(texts={1: CALLER_WORDS, 2: "Wait, stop that."},
                      brain=lambda n: say(MODEL_WORDS, "Here is a long second sentence for you.", "And a third one too.",
                                          end=(n == 3)))
            sim.start()
            sim.run(3000)
            sim.speak(3100, 4500, 1)
            sim.run(7000)
            sim.speak(7000, 8500, 2)           # an interruption, a failure path and an ordinary ending
            sim.run(60000)
        finally:
            root.removeHandler(h)
            root.setLevel(old)
        self.assertGreater(len(h.lines), 5, "the session should log its steps")
        blob = "\n".join(h.lines)
        for secret in ("pineapple", "zucchini", "206", "0142", "Hello, this is a test opening", "second sentence"):
            self.assertNotIn(secret, blob)

    def test_no_transcript_file_unless_asked(self):
        d = tempfile.mkdtemp()
        cwd = os.getcwd()
        os.chdir(d)
        try:
            sim = Sim(texts={1: CALLER_WORDS})
            sim.start()
            sim.run(3000)
            sim.speak(3100, 4500)
            sim.run(9000)
            self.assertEqual(os.listdir(d), [])
        finally:
            os.chdir(cwd)

    def test_transcript_file_is_private_and_scrubs_numbers(self):
        d = tempfile.mkdtemp()
        path = Path(d) / "t.txt"
        sim = Sim(texts={1: CALLER_WORDS}, brain=lambda n: say(MODEL_WORDS))
        sim.session.transcript = TranscriptFile(str(path))
        sim.start()
        sim.run(3000)
        sim.speak(3100, 4500)
        sim.run(9000)
        sim.session.transcript.close()
        text = path.read_text()
        self.assertIn("pineapple", text)
        self.assertIn("zucchini", text)
        self.assertNotIn("0142", text)
        self.assertIn("[number]", text)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertNotIn("test opening", text, "the opening holds the owner's callback number: marker only")
        self.assertIn("agent: [opening sentence]", text)


    def test_an_existing_wide_transcript_file_is_tightened(self):
        d = tempfile.mkdtemp()
        path = Path(d) / "t.txt"
        path.write_text("")
        os.chmod(path, 0o644)
        TranscriptFile(str(path)).close()
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
