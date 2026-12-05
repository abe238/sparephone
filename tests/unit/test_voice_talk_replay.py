"""The session gate tool (sparephone/voice/talk_replay.py) on synthetic audio: no recording, no engine, no phone."""
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone.voice import talk_replay as tr  # noqa: E402
from sparephone.voice.config import CallBrief, from_dict  # noqa: E402
from voice_fakes import FakeStt, FakeVad, voiced, QUIET  # noqa: E402


def frames(spans, total_ms):
    """[(start_ms, end_ms, id)] of voice in silence, 20 ms frames."""
    out = []
    for t in range(0, total_ms, 20):
        sid = next((i for a, b, i in spans if a <= t < b), None)
        out.append(voiced(sid) if sid else QUIET)
    return out


class Watch:
    def __init__(self, events):
        self.events = events


class TestChecks(unittest.TestCase):
    def session(self, **kw):
        return types.SimpleNamespace(**{"callback_said": False, "_callback_begun": False, "end_reason": None, **kw})

    def line(self, times):
        return types.SimpleNamespace(write_times=times)

    def test_callee_speech_with_no_answer_for_four_seconds_is_flagged(self):
        runs = [(10.0, 11.0, 800)]
        v = tr.check(Watch([]), self.line([5.0, 5.02]), self.session(), runs, 30.0, 2.0)
        self.assertEqual(len(v["unanswered"]), 1)
        v = tr.check(Watch([]), self.line([12.0, 12.02]), self.session(), runs, 30.0, 2.0)
        self.assertEqual(v["unanswered"], [], "answered 1 s later")

    def test_speech_over_the_agents_own_speech_or_at_the_very_end_is_not_flagged(self):
        talking = [9.0 + i * 0.02 for i in range(200)]               # the agent speaks 9 to 13 s
        self.assertEqual(tr.check(Watch([]), self.line(talking), self.session(), [(10.0, 11.0, 800)], 30.0, 2.0)["unanswered"], [])
        self.assertEqual(tr.check(Watch([]), self.line([]), self.session(), [(27.0, 28.0, 800)], 30.0, 2.0)["unanswered"], [])

    def test_a_turn_handed_again_with_no_new_words_is_flagged(self):
        ev = [(10.0, "brain_in", {"user": "do we need a permit"}), (12.0, "brain_in", {"user": "do we need a permit"}),
              (15.0, "brain_in", {"user": "do we need a permit for the yard"})]
        v = tr.check(Watch(ev), self.line([]), self.session(), [], 30.0, 2.0)
        self.assertEqual(len(v["rehanded"]), 1)
        ev.insert(1, (11.0, "join_words", {}))            # the probe heard words: a legitimate hand-over
        self.assertEqual(tr.check(Watch(ev), self.line([]), self.session(), [], 30.0, 2.0)["rehanded"], [])

    def test_a_question_answered_with_no_words_heard_is_flagged(self):
        ev = [(10.0, "said", {"text": "Is there a fee?", "source": "brain"})]
        runs = [(12.0, 13.0, 700)]
        v = tr.check(Watch(ev), self.line([10.0]), self.session(), runs, 40.0, 2.0)
        self.assertEqual(len(v["uncaptured"]), 1)
        ev.append((14.0, "heard", {"text": "No fee."}))
        self.assertEqual(tr.check(Watch(ev), self.line([10.0]), self.session(), runs, 40.0, 2.0)["uncaptured"], [])

    def test_words_heard_before_the_opener_played_still_count_as_heard(self):
        """A heard event for a turn begun before the opener played carries no text (pre_opener), only its word count:
        the words were heard and used live, so the question was answered."""
        ev = [(10.0, "said", {"text": "Is there a fee?", "source": "brain"}),
              (14.0, "heard", {"pre_opener": True, "words": 2})]
        runs = [(12.0, 13.0, 700)]
        self.assertEqual(tr.check(Watch(ev), self.line([10.0]), self.session(), runs, 40.0, 2.0)["uncaptured"], [])
        ev[1] = (14.0, "heard", {"pre_opener": True, "words": 0})       # no words at all: still flagged
        self.assertEqual(len(tr.check(Watch(ev), self.line([10.0]), self.session(), runs, 40.0, 2.0)["uncaptured"]), 1)

    def test_a_last_statement_with_no_callback_is_flagged_unless_the_callee_hung_up(self):
        ev = [(10.0, "said", {"text": "Abe will confirm.", "source": "brain"})]
        self.assertEqual(len(tr.check(Watch(ev), self.line([]), self.session(), [], 40.0, 2.0)["ending"]), 1)
        self.assertEqual(tr.check(Watch(ev), self.line([]), self.session(_callback_begun=True), [], 40.0, 2.0)["ending"], [])
        hung = self.session()
        hung.end_reason = "far_end"
        self.assertEqual(tr.check(Watch(ev), self.line([]), hung, [], 40.0, 2.0)["ending"], [])


class TestLiveCheck(unittest.TestCase):
    """The replay must end the way the live call did (2026-12-02: not_a_person with 0 turns passed a 10-turn person call)."""
    live = {"end_reason": "model_end_call", "far_end_kind": "person", "turns": 10}

    def rep(self, **kw):
        return {"end_reason": "model_end_call", "far_end_kind": "person", "turns": 10, **kw}

    def test_the_same_outcome_passes(self):
        self.assertEqual(tr.live_check(self.rep(end_reason="goodbye", turns=5), self.live), [])

    def test_the_replay_that_took_the_person_for_a_machine_fails_all_three_ways(self):
        v = tr.live_check(self.rep(end_reason="not_a_person", far_end_kind="not_a_person", turns=0), self.live)
        self.assertEqual(len(v), 3, v)

    def test_each_difference_alone_is_flagged(self):
        self.assertEqual(len(tr.live_check(self.rep(end_reason="not_a_person"), self.live)), 1)
        self.assertEqual(len(tr.live_check(self.rep(far_end_kind="unknown"), self.live)), 1)
        self.assertEqual(len(tr.live_check(self.rep(turns=4), self.live)), 1)

    def test_an_end_outside_both_classes_is_not_compared_and_half_the_turns_is_fine(self):
        self.assertEqual(tr.live_check(self.rep(end_reason="max_call", turns=5), self.live), [])

    def test_a_live_machine_call_replayed_as_a_machine_passes(self):
        live = {"end_reason": "not_a_person", "far_end_kind": "not_a_person", "turns": 0}
        self.assertEqual(tr.live_check(self.rep(end_reason="not_a_person", far_end_kind="unknown", turns=0), live), [])


class TestVadJudgesEnergyWarns(unittest.TestCase):
    """Voice is judged as the session's VAD heard it; energy only warns where the two disagree (2026-12-01: a mumble
    energy called 360 ms, the VAD 160 ms, failed the gate)."""

    def flags(self, start_s, voiced_ms, total_s=30.0):
        f = [False] * int(total_s * 50)
        for k in range(int(start_s * 50), int(start_s * 50) + voiced_ms // 20):
            f[k] = True
        return f

    def check(self, runs):
        return tr.check(Watch([]), types.SimpleNamespace(write_times=[5.0]), types.SimpleNamespace(
            callback_said=False, _callback_begun=False, end_reason=None), runs, 30.0, 2.0)

    def test_a_fragment_the_vad_drops_is_a_warning_not_a_violation(self):
        energy = tr.runs_of(self.flags(10.0, 360))
        vad = self.flags(10.0, 160)
        self.assertEqual(self.check(tr.runs_of(vad))["unanswered"], [])
        w = tr.vad_dropped(energy, vad)
        self.assertEqual(len(w), 1)
        self.assertIn("10.0-10.4 s", w[0])
        self.assertIn("160 ms", w[0])

    def test_an_answer_the_vad_keeps_is_still_a_violation_with_no_warning(self):
        energy = tr.runs_of(self.flags(10.0, 400))
        vad = self.flags(10.0, 400)
        self.assertEqual(len(self.check(tr.runs_of(vad))["unanswered"]), 1)
        self.assertEqual(tr.vad_dropped(energy, vad), [])

    def test_seen_vad_keeps_the_sessions_verdict_on_each_recorded_frame(self):
        a, b, c = voiced(1), voiced(3), voiced(1)
        seen = tr.SeenVad(types.SimpleNamespace(is_speech=lambda f: f[0] == 1), 3)
        for i, f in enumerate((a, b, c)):
            seen.expect(i, f)
            seen.is_speech(QUIET)                      # another frame judged first (a handed tail): not this one's
            seen.is_speech(f)
            seen.is_speech(a)                          # judged again later: the first verdict stays
        self.assertEqual(seen.flags, [True, False, True])


class TestReplay(unittest.TestCase):
    def test_a_short_call_runs_through_the_real_session_and_passes(self):
        import tempfile
        import wave
        rx = frames([(1000, 1800, 1), (24000, 25000, 2)], 40000)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "rx.wav"
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"".join(rx))
            brief = types.SimpleNamespace(call=CallBrief(caller="an AI assistant calling for Pat", ask="Ask about the flat.",
                                                         callback_line="You can reach Pat later."),
                                          opening="Hi, this is an AI assistant calling for Pat. Is now a good time?",
                                          hints=())
            vcfg = from_dict({"opening": "x"})

            class Stt:
                def __init__(self):
                    self.inner = None

                def open(self):
                    return self.inner.open()
            stt = Stt()
            import sparephone.voice.talk_replay as mod
            orig = mod.SimClock

            def clock():
                c = orig()
                stt.inner = FakeStt(c, {1: "Yes.", 2: "No, it is taken."})
                return c
            mod.SimClock = clock
            try:
                report = tr.replay(str(p), brief, vcfg, stt, FakeVad(), ["Is the flat still free?", "Thanks, Pat will call."],
                                   ms_per_char=40)
            finally:
                mod.SimClock = orig
        # "Yes." was heard before the opener played (listen first): used live, its words never logged (opener.py)
        self.assertEqual([h[1] for h in report["heard"]][:2], ["", "No, it is taken."])
        self.assertTrue(report["passed"], report["violations"])
        self.assertEqual(report["warnings"], [])


if __name__ == "__main__":
    unittest.main()
