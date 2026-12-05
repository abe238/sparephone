"""The voice replay tool on fakes: synthesized recordings, a fake speech to text, the echo brain, a fake voice.
No network, no model, no audio device; WAVs are written to temp dirs and deleted."""
import array
import json
import math
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sparephone.voice import replay  # noqa: E402
from sparephone.voice.audio import FRAME_BYTES, RATE  # noqa: E402
from sparephone.voice.config import from_dict  # noqa: E402
from sparephone.voice.interfaces import SttEvent  # noqa: E402
from sparephone.voice.vad import EnergyVad  # noqa: E402

OPENING = "Hello, this is a test opening."


def tone(ms, amp=4000):
    n = RATE * ms // 1000
    return array.array("h", (int(amp * math.sin(2 * math.pi * 300 * i / RATE)) for i in range(n))).tobytes()


def quiet(ms):
    return bytes(RATE * 2 * ms // 1000)


def write_wav(path, pcm):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)


class FakeSttStream:
    def __init__(self, stt):
        self.stt, self.ready_at, self.cancelled, self.word = stt, None, False, None

    def feed(self, frame):
        pass

    def finish(self):
        self.word = self.stt.words[min(self.stt.n, len(self.stt.words) - 1)]
        self.stt.n += 1
        self.ready_at = self.stt.clock.now() + 0.2

    def poll(self):
        if self.cancelled or self.ready_at is None or self.stt.clock.now() < self.ready_at:
            return []
        self.ready_at = None
        return [SttEvent("final", self.word)]

    def cancel(self):
        self.cancelled = True


class FakeStt:
    """Returns the next word in `words` for each stream the session finishes."""

    def __init__(self, clock, words):
        self.clock, self.words, self.n = clock, words, 0

    def open(self):
        return FakeSttStream(self)


def cfg():
    return from_dict(dict(owner_name="Pat Example", callback_number="five five five", opening=OPENING))


def run(source, words, brain_delay=0.3, **kw):
    clock = replay.SimClock()
    return replay.replay(cfg(), FakeStt(clock, words), replay.EchoBrain(clock, brain_delay), replay.FakeTts(clock),
                         EnergyVad(), source, clock=clock, **kw)


def turn_dir(td, bursts_ms):
    for i, ms in enumerate(bursts_ms, 1):
        write_wav(Path(td) / f"turn-{i:02d}.wav", quiet(200) + tone(ms) + quiet(200))
    return replay.turn_files(td)


class TestTimeline(unittest.TestCase):
    def test_two_spoken_turns_are_handed_over_with_words_and_replies(self):
        with tempfile.TemporaryDirectory() as td:
            wav = Path(td) / "call.wav"
            # the opening takes about 1.8 s of agent speech, so the caller starts after it, as they would live
            write_wav(wav, quiet(3000) + tone(1200) + quiet(5000) + tone(1000) + quiet(5000))
            rep = run(replay.TimelineSource(replay.read_wav_frames(wav)), ["first thing", "second thing"])
        turns = [t for t in rep["turns"] if not t["cancelled"]]
        self.assertEqual([t["transcript"] for t in turns], ["first thing", "second thing"])
        self.assertTrue(all(t["brain_asked"] and t["reply"] == "Okay, I understand." for t in turns))
        self.assertTrue(2400 <= turns[0]["start_ms"] <= 3000, turns[0])   # caller starts at 3000; the turn keeps ~500 ms before
        self.assertTrue(1100 <= turns[0]["voiced_ms"] <= 1300, turns[0])
        self.assertEqual(rep["turns_answered"], 2)
        self.assertEqual(rep["sentences_spoken"], 4)          # the opening (the opener, then the rest) + two replies
        self.assertEqual(rep["failures"], [])
        self.assertEqual(rep["replay_stopped"], "replay_input_ended")

    def test_a_cough_is_not_a_turn(self):
        with tempfile.TemporaryDirectory() as td:
            wav = Path(td) / "call.wav"
            write_wav(wav, quiet(3000) + tone(100) + quiet(4000))
            rep = run(replay.TimelineSource(replay.read_wav_frames(wav)), ["x"])
        self.assertEqual(rep["turns"], [])

    def test_wrong_format_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.wav"
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(8000)
                w.writeframes(quiet(100))
            with self.assertRaises(ValueError):
                replay.read_wav_frames(p)

    def test_slow_brain_shows_up_as_reply_latency(self):
        with tempfile.TemporaryDirectory() as td:
            wav = Path(td) / "call.wav"
            write_wav(wav, quiet(3000) + tone(1200) + quiet(9000))
            frames = replay.read_wav_frames(wav)
            fast = run(replay.TimelineSource(frames), ["hello"], brain_delay=0.3)
            slow = run(replay.TimelineSource(frames), ["hello"], brain_delay=2.5)
        f, s = fast["turns"][0], slow["turns"][0]
        self.assertLess(f["reply_latency_ms"], 2000)
        self.assertGreaterEqual(s["brain_first_text_ms"], 2500)
        self.assertGreaterEqual(s["reply_latency_ms"], f["reply_latency_ms"] + 2000)


class TestTurns(unittest.TestCase):
    def test_a_three_turn_conversation_completes_and_ends_on_bye(self):
        with tempfile.TemporaryDirectory() as td:
            files = turn_dir(td, [1200, 1000, 900])
            src = replay.TurnsSource([replay.read_wav_frames(f) for f in files], gap_s=0.7)
            rep = run(src, ["hello there", "that is all", "goodbye now"], mode="turns")
        self.assertEqual(rep["end_reason"], "model_end_call")
        self.assertTrue(rep["session_ended"])
        self.assertEqual([t["transcript"] for t in rep["turns"]], ["hello there", "that is all", "goodbye now"])
        self.assertEqual(rep["turns_answered"], 3)
        self.assertEqual(rep["turns"][2]["reply"], "Goodbye.")
        self.assertEqual(rep["failures"], [])
        self.assertEqual(rep["sentences_spoken"], 5)          # the opener is its own sentence of the opening

    def test_each_turn_waits_for_the_agent_to_finish_plus_the_gap(self):
        with tempfile.TemporaryDirectory() as td:
            files = turn_dir(td, [1200, 1000])
            src = replay.TurnsSource([replay.read_wav_frames(f) for f in files], gap_s=2.0)
            rep = run(src, ["one", "two"], mode="turns")
        a, b = rep["turns"][0], rep["turns"][1]
        # the reply "Okay, I understand." (19 chars) plays 1140 ms; the next turn must start after it and the 2 s gap
        self.assertGreater(b["start_ms"], a["end_ms"] + 1100 + 2000 - 300 - 100)
        self.assertEqual(rep["turns_answered"], 2)

    def test_a_folder_without_turn_files_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                replay.turn_files(td)


class TestExpect(unittest.TestCase):
    def report(self):
        with tempfile.TemporaryDirectory() as td:
            files = turn_dir(td, [1200, 1000])
            src = replay.TurnsSource([replay.read_wav_frames(f) for f in files])
            return run(src, ["Book a table.", "For two, please!"], mode="turns")

    def test_matching_expectations_pass_ignoring_case_and_punctuation(self):
        rep = self.report()
        self.assertEqual(replay.check_expectations(
            rep, {"turns": ["book a table", "for two please"], "min_turns_answered": 2}), [])

    def test_wrong_words_too_few_answers_and_wrong_end_each_fail(self):
        rep = self.report()
        bad = replay.check_expectations(rep, {"turns": ["book a chair"], "min_turns_answered": 3, "end_reason": "far_end"})
        self.assertEqual(len(bad), 3, bad)
        self.assertIn("turn 1", bad[0])
        self.assertEqual(len(replay.check_expectations(rep, {"turns": ["a", "b", "c"]})), 3)

    def test_a_turn_can_be_pinned_by_words_in_order_and_by_whether_the_brain_was_asked(self):
        rep = self.report()
        ok = {"turns": [{"contains": ["book", "table"], "brain_asked": True}, {"contains": ["FOR", "please"]}],
              "brain_asked": 2, "max_failures": 0, "note": "ignored"}
        self.assertEqual(replay.check_expectations(rep, ok), [])
        bad = replay.check_expectations(rep, {"turns": [{"contains": ["table", "book"]}, {"contains": ["two", "three"]},
                                                        ], "brain_asked": 1})
        self.assertEqual(len(bad), 3, bad)                                        # wrong order, a missing word, the count
        self.assertEqual(len(replay.check_expectations(rep, {"turns": [{"brain_asked": False}]})), 1)

    def test_an_empty_turn_must_be_a_real_empty_result_and_errors_count_as_failures(self):
        rep = self.report()
        t = rep["turns"][0]
        t.update(transcript="", brain_asked=False)
        empty = {"turns": [{"transcript": "", "brain_asked": False}], "brain_asked": 1, "max_failures": 0}
        self.assertEqual(replay.check_expectations(rep, empty), [])
        t.update(transcript=None)                                                 # no final at all is not "heard nothing"
        self.assertEqual(len(replay.check_expectations(rep, empty)), 1)
        t.update(transcript="", stt_error=True)
        bad = replay.check_expectations(rep, empty)
        self.assertEqual(len(bad), 2, bad)                                        # the turn, and max_failures
        self.assertIn("max_failures", bad[1])
        self.assertEqual(replay.check_expectations(rep, {"turns": [""]}), [])     # the string form: words only, as before

    def test_the_shipped_expectation_files_parse_and_hold_no_audio(self):
        d = Path(__file__).resolve().parent / "fixtures" / "voice_replay"
        self.assertEqual([p.name for p in d.iterdir() if not p.name.endswith(".expect.json")], [])
        for p in d.glob("*.expect.json"):
            self.assertIsInstance(json.loads(p.read_text()).get("turns"), list, p.name)

    def test_main_exits_zero_on_pass_and_nonzero_on_fail(self):
        with tempfile.TemporaryDirectory() as td:
            turn_dir(td, [1200])
            ok, no = Path(td) / "ok.json", Path(td) / "no.json"
            ok.write_text(json.dumps({"turns": ["hello"], "min_turns_answered": 1}))
            no.write_text(json.dumps({"turns": ["goodbye"]}))
            clock = replay.SimClock()

            def build(c, a, _clock):
                return FakeStt(clock, ["Hello"]), replay.EchoBrain(clock), replay.FakeTts(clock), EnergyVad(), True

            def go(expect):
                with mock.patch.object(replay, "_build_real", build), mock.patch.object(replay, "SimClock", lambda: clock), \
                        mock.patch("sparephone.voice.config.load", lambda p: cfg()), \
                        mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                    clock.__init__()
                    return replay.main([td, "--mode", "turns", "--expect", str(expect)])

            self.assertEqual(go(ok), 0)
            self.assertEqual(go(no), 1)

    def test_out_narrows_an_existing_wider_file_to_0600(self):
        import os
        import stat
        with tempfile.TemporaryDirectory() as td:
            turn_dir(td, [1200])
            out = Path(td) / "report.json"
            out.write_text("old")
            os.chmod(out, 0o644)
            clock = replay.SimClock()

            def build(c, a, _clock):
                return FakeStt(clock, ["Hello"]), replay.EchoBrain(clock), replay.FakeTts(clock), EnergyVad(), True
            with mock.patch.object(replay, "_build_real", build), mock.patch.object(replay, "SimClock", lambda: clock), \
                    mock.patch("sparephone.voice.config.load", lambda p: cfg()), \
                    mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                clock.__init__()
                replay.main([td, "--mode", "turns", "--out", str(out)])
            self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
            self.assertNotEqual(out.read_text(), "old")


def setUpModule():
    # main() reads the opener from the service config (config.service_opener): never this machine's real one
    from unittest import mock as _mock
    from sparephone.opener import DEFAULT_OPENER
    p = _mock.patch("sparephone.voice.config.service_opener", lambda load_config=None: DEFAULT_OPENER)
    p.start()
    unittest.addModuleCleanup(p.stop)


if __name__ == "__main__":
    unittest.main()
