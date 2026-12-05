"""sparephone talk --listen-only (sparephone/voice/listen.py) on fakes: the far end talks on its own schedule (nothing
is said to it), the fake ear reads it, virtual time. No call, no socket, no network, no model."""
import json
import logging
import math
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone.voice import listen, talk  # noqa: E402
from sparephone.voice.session import CallSession  # noqa: E402
from test_voice_session import ROW2_PHRASES, ROW3, ROW6  # noqa: E402
from test_voice_talk import TalkCase  # noqa: E402
from voice_fakes import QUIET, FakeLine, voiced  # noqa: E402

# Row 8's own words are not in this repo; this hold line is built from the hold phrases the task names.
HOLD = ("Thank you for calling. Your call is important to us. Please remain on the line and your call will be answered "
        "by the next available representative.")
PERSON = "Hello, Rain Pros, this is Dave."


def tone_frame(i, hz=1000, amp=8000):
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * hz * (i * 320 + n) / 16000))) for n in range(320))


class Far(FakeLine):
    """The far side, unprompted: `script` is [(start_s, seconds, utterance id or "tone")] from the answer; it hangs up
    at `hang_up_s` (None: never). It never waits for the caller: nothing is said to it."""

    def __init__(self, clock, script, hang_up_s=None):
        super().__init__(clock)
        self.t0, self.script, self.hang_up_s, self.keys, self.closed_ = clock.t, script, hang_up_s, [], False

    def wait(self, timeout):
        self.clock.t += 0.02
        t = self.clock.t - self.t0
        frame = QUIET
        for start, secs, sid in self.script:
            if start <= t < start + secs:
                frame = tone_frame(int(t / 0.02)) if sid == "tone" else voiced(sid)
        self.rx.append(frame)

    def closed(self):
        return self.gone or (self.hang_up_s is not None and self.clock.t - self.t0 >= self.hang_up_s)

    def press_key(self, digit):
        self.keys.append(digit)

    def close(self):
        self.closed_ = True


class ListenCase(TalkCase):
    def listen(self, script, texts, hang_up_s=None, *extra):
        deps = self.deps(texts=texts)
        self.far = None

        def line_factory(cid):
            self.far = Far(self.clock, script, hang_up_s)
            self.lines.append(self.far)
            return self.far
        deps["line_factory"] = line_factory
        self.logs = []
        handler = logging.Handler(level=logging.DEBUG)
        handler.emit = lambda rec: self.logs.append(rec.getMessage())
        root = logging.getLogger("sparephone")
        old = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self.one("--listen-only", *extra, deps=deps)
        finally:
            root.removeHandler(handler)
            root.setLevel(old)
        return self.result()

    def assert_silent(self):
        self.assertEqual(self.tts.streams, [], "no speech engine stream was ever opened")
        self.assertEqual(self.tts.spoken, [])
        self.assertEqual(self.brainf.calls, [], "no model request")
        for line in self.lines:
            self.assertEqual(line.writes, [], "nothing written to the line")
            self.assertEqual(line.flushes, [])
            self.assertEqual(getattr(line, "keys", []), [], "no key pressed")
        self.assertTrue({op for op, _ in self.svc.log} <= {"status", "dial", "wait_for_event", "hangup"},
                        sorted({op for op, _ in self.svc.log}))

    def recordings(self):
        return list((self.dir / "state" / "talk" / "recordings").rglob("*")) if (
            self.dir / "state" / "talk" / "recordings").exists() else []


class TestLabels(ListenCase):
    def test_row_8_hold_text_is_hold(self):
        r = self.listen([(1.0, 8.0, 1)], {1: HOLD})
        self.assertEqual(r["mode"], "listen")
        self.assertEqual(r["trusted"]["label"], "hold")       # judged live, in memory
        self.assertEqual(r["untrusted"]["turns"], [], "a listen-only call never says the opener: no words kept")
        self.assert_silent()

    def test_row_2_mailbox_greeting_is_voicemail_and_nothing_is_kept(self):
        # the owner's rule (opener.py, 2026-12-04): nothing heard before the opener played is recorded, and a
        # listen-only call never says it: the label is judged live, no far.wav and no turn text is written
        r = self.listen([(0.8, 9.0, 1)], {1: ROW2_PHRASES})
        t = r["trusted"]
        self.assertEqual((t["label"], t["kept"], t["recording_folder"]), ("voicemail", False, None))
        self.assertAlmostEqual(t["first_words_s"], 0.8, delta=0.4)
        self.assertEqual(r["untrusted"]["turns"], [])
        self.assertNotIn("Sorry I missed", json.dumps(r))
        self.assertEqual(self.recordings(), [], "no far.wav, no folder")
        self.assert_silent()

    def test_row_3_screen_offers_key_1_and_none_is_sent(self):
        r = self.listen([(1.0, 3.0, 1)], {1: ROW3})
        t = r["trusted"]
        self.assertEqual((t["label"], t["key_offered"], t["key_pressed"]), ("screen", True, False))
        self.assertEqual(self.far.keys, [])
        self.assertEqual(self.svc.ops("send_dtmf"), [])
        self.assert_silent()

    def test_row_6_zip_menu_is_menu_with_a_data_prompt(self):
        r = self.listen([(1.0, 7.0, 1)], {1: ROW6})
        t = r["trusted"]
        self.assertEqual((t["label"], t["data_prompt"], t["key_offered"]), ("menu", True, False))
        self.assert_silent()

    def test_silence_for_40_s_is_silence(self):
        r = self.listen([], {})
        t = r["trusted"]
        self.assertEqual((t["label"], t["first_words_s"], t["end_reason"]), ("silence", None, "listen_time_up"))
        self.assertAlmostEqual(t["duration_s"], 40, delta=2)
        self.assertEqual(len(self.far.hangups), 1)
        self.assert_silent()

    def test_a_repeated_greeting_is_flagged(self):
        r = self.listen([(1.0, 6.0, 1), (9.0, 6.0, 2)], {1: HOLD, 2: HOLD})
        self.assertTrue(r["trusted"]["repeated"])
        self.assertEqual(r["trusted"]["turn_count"], 2)

    def test_a_beep_is_detected_with_its_time(self):
        r = self.listen([(1.0, 6.0, 1), (8.0, 0.5, "tone")], {1: ROW2_PHRASES})
        beeps = r["trusted"]["beeps"]
        self.assertEqual(len(beeps), 1)
        self.assertAlmostEqual(beeps[0]["at_s"], 8.0, delta=0.1)
        self.assertEqual(beeps[0]["hz"], 1000)

    def test_far_hang_up_ends_the_listen_early(self):
        r = self.listen([(1.0, 6.0, 1)], {1: ROW2_PHRASES}, hang_up_s=10.0)
        self.assertEqual(r["trusted"]["end_reason"], "far_hung_up")
        self.assertLess(r["trusted"]["duration_s"], 15)

    def test_no_answer_is_ringing_no_answer(self):
        deps = self.deps(answer="ring")
        self.one("--listen-only", deps=deps)
        r = self.result()
        self.assertEqual((r["mode"], r["trusted"]["label"]), ("listen", "ringing_no_answer"))
        self.assertEqual(self.rc, talk.EXIT_FAILED)


class TestPersonIsNotKept(ListenCase):
    def test_a_person_is_hung_up_on_and_nothing_is_kept(self):
        r = self.listen([(1.0, 1.5, 1), (5.0, 3.0, 2)], {1: PERSON, 2: "Hello? Anyone there?"})
        t = r["trusted"]
        self.assertEqual(t["label"], "human")
        self.assertNotIn("untrusted", r)
        self.assertEqual(set(t) - {"call_id", "to_label", "number_hash", "consent", "started", "duration_s", "listen_s",
                                   "label", "end_reason", "first_words_s", "do_not_call", "do_not_call_written"}, set())
        self.assertAlmostEqual(t["first_words_s"], 1.0, delta=0.4)
        hung = self.far.hangups[0] - self.far.t0
        self.assertLessEqual(hung - 2.5, 1.0, "hung up within about 1 s of the words that were a person")
        self.assertEqual(self.recordings(), [], "no far.wav, no folder")
        everything = self.state_bytes().decode("utf-8", "replace") + "\n".join(self.out + self.err + self.logs)
        for word in ("Dave", "Rain Pros", "Anyone"):
            self.assertNotIn(word, everything)
        self.assert_silent()

    def test_a_person_after_a_machine_drops_the_machine_too(self):
        r = self.listen([(1.0, 3.0, 1), (6.0, 1.5, 2)], {1: ROW3, 2: PERSON})
        self.assertEqual(r["trusted"]["label"], "human")
        self.assertEqual(self.recordings(), [])
        self.assertNotIn("press", self.state_bytes().decode("utf-8", "replace"))

    def test_stop_calling_from_a_person_goes_on_the_do_not_call_list(self):
        r = self.listen([(1.0, 2.0, 1)], {1: "Stop calling this number."})
        self.assertEqual(r["trusted"]["label"], "human")
        self.assertTrue(r["trusted"]["do_not_call_written"])
        self.assertNotIn("Stop calling", self.state_bytes().decode("utf-8", "replace"))


class TestSpeakingIsImpossible(unittest.TestCase):
    def test_the_mute_line_refuses_every_sound(self):
        line = listen.MuteLine(FakeLine(None))
        for call in (lambda: line.write(b"\0" * 640), line.flush, lambda: line.press_key("1"),
                     lambda: line.audio_flush, lambda: line._request):
            with self.assertRaises(listen.SpeakingForbidden):
                call()
        self.assertEqual(line.read_frames(), [])

    def test_the_talking_path_refuses_to_run_in_listen_mode(self):
        t = talk.Talk(None, None, None, None, request=None, line_factory=None, clock=None, wall=None, local=None,
                      sleep=None, out=None, err=None, listen_s=40.0)
        with self.assertRaises(listen.SpeakingForbidden):
            t._talk("x", "owner", "h", "agreed", 0, 0, None)

    def test_the_person_check_is_the_sessions_own(self):
        self.assertIs(listen.PersonCheck._turn_kind, CallSession._turn_kind)


class TestCommandLine(ListenCase):
    def test_listen_s_needs_listen_only_and_a_range(self):
        self.assertEqual(self.one("--listen-s", "20"), talk.EXIT_USAGE)
        self.assertEqual(self.one("--listen-only", "--listen-s", "1"), talk.EXIT_USAGE)

    def test_dry_run_says_listen_only(self):
        self.one("--listen-only", "--dry-run")
        self.assertEqual(self.rc, talk.EXIT_OK)
        self.assertTrue(any("listen only" in x for x in self.out))

    def test_guards_still_apply(self):
        self.local = self.local.replace(hour=20)
        self.assertEqual(self.one("--listen-only"), talk.EXIT_REFUSED)
        self.assertEqual(self.svc.ops("dial"), [])


if __name__ == "__main__":
    unittest.main()
