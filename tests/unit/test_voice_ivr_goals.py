"""IVR goals (brief menu_goals and ivr_say, off unless set), the language menu, and ringback (tone.ToneGate). A billing
call to a big company (Ziply Fiber, m1201-ziply-1) and a key press that rang through (Gravity, 2026-12-01).
Fakes, virtual time."""
import math
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone.voice import session as session_mod  # noqa: E402
from sparephone.voice.config import CallBrief  # noqa: E402
from sparephone.voice import talk  # noqa: E402
from sparephone.voice.talk import brief_from_dict  # noqa: E402
from sparephone.voice.text import ivr_kind, language_menu, screen_choice  # noqa: E402
from sparephone.voice.tone import ToneGate  # noqa: E402
from test_voice_session import CALLBACK, FACTS, FQ, MESSAGE, ROW2_FELICIA, ROW3, a_brief, keyed  # noqa: E402
from voice_fakes import RECORDED_LINE_OPENER as OP, OPENING, QUIET, Sim, voiced  # noqa: E402

KEYPAD = "For new service press 1. For billing press 2. For technical support press 3."
ZIPLY_KEYPAD = "Thank you for calling Ziply Fiber. " + KEYPAD
TELL_ME = "Please tell me briefly why you're calling."
ACCOUNT = "Please enter or say your account number."
JORDAN = "Thanks for calling Ziply, this is Jordan."
LANGUAGE = "To continue in English, please stay on the line. Para continuar en espanol, presione 9."
FEW_WORDS = "Please tell me in a few words what you're calling about."
GOALS = ["billing", "billing question", "account", "speak to a representative", "agent"]
SAY = ["billing question", "representative"]
FACT_VALUES = tuple(FACTS.values())
SAM = "Gravity Waterproofing, this is Sam."
GARBLE = {i: "mm" for i in range(3, 256)}          # the ear's garble of anything that is not a scheduled utterance


def ring_frame(i):
    """20 ms of North American ringback: 440 Hz + 480 Hz together."""
    return b"".join(struct.pack("<h", int(4000 * math.sin(2 * math.pi * 440 * (i * 320 + n) / 16000)
                                          + 4000 * math.sin(2 * math.pi * 480 * (i * 320 + n) / 16000)))
                    for n in range(320))


class RingSim(Sim):
    """Sim whose span id "ring" plays ringback."""

    def run(self, until_ms):
        while self.ms < until_ms and self.session.state.value != "ended":
            self.ms += 20
            self.clock.t = self.t0 + self.ms / 1000
            sid = next((i for a, b, i in self.spans if a <= self.ms < b), 0)
            frame = ring_frame(self.ms // 20) if sid == "ring" else (voiced(sid) if sid else QUIET)
            self.line.rx.append(frame)
            self.session.step()


def ivr(texts, key=True, cls=Sim, names=("Ziply Fiber",), **kw):
    brief = dict(facts=FACTS, first_question=FQ, voicemail_message=MESSAGE, callback_line=CALLBACK)
    brief.update(kw)
    sim = cls(texts=texts, brief=a_brief(**brief))
    sim.session.listen_first = True
    sim.session.screen_names = names
    if key:
        keyed(sim)
    return sim


def no_fact(test, sim):
    for line in sim.tts.spoken:
        for v in FACT_VALUES:
            test.assertNotIn(v, line)


class TestText(unittest.TestCase):
    def test_goal_presses_billing_and_old_rule_without_goals(self):
        self.assertEqual(screen_choice(KEYPAD, (), ("billing",)), "2")
        self.assertEqual(screen_choice(ZIPLY_KEYPAD, ("Ziply Fiber",), GOALS), "2")
        self.assertEqual(screen_choice(ZIPLY_KEYPAD, ("Ziply Fiber",)), "1", "no goals: today's rule, unchanged")
        self.assertIsNone(screen_choice(KEYPAD))

    def test_goals_override_screen_bad_but_never_screen_never_or_data(self):
        menu = "For account changes press 1. For a manager press 2."
        self.assertIsNone(screen_choice(menu))
        self.assertEqual(screen_choice(menu, (), ("account",)), "1")
        self.assertIsNone(screen_choice("For billing press 2. For emergencies press 3.", (), ("billing",)))
        self.assertIsNone(screen_choice("Please enter your account number, or for billing press 2.", (), ("billing",)))
        self.assertEqual(screen_choice("Please say or press. For billing press 2.", (), ("billing",)), "2")

    def test_classifiers(self):
        self.assertEqual(ivr_kind(TELL_ME), "speech")
        self.assertEqual(ivr_kind(ACCOUNT), "data")
        self.assertIsNone(ivr_kind(JORDAN))
        self.assertIsNone(ivr_kind("Thanks for calling Ziply, this is Jordan, tell me how I can help."))
        self.assertIsNone(ivr_kind("Sure, how can I help?"), "a short weak invitation is a person's")
        self.assertEqual(ivr_kind("Sure, how can I help?", established=True), "speech")
        self.assertTrue(language_menu(LANGUAGE))
        self.assertFalse(language_menu(TELL_ME))

    def test_brief_keys_validated_and_passed_through(self):
        self.assertEqual(a_brief(menu_goals=GOALS, ivr_say=SAY).ivr_say, SAY)
        for bad in (dict(ivr_say=["press 2"]), dict(ivr_say=["option two"]), dict(ivr_say=["{address}"]),
                    dict(ivr_say=["a", "b", "c", "d"]), dict(menu_goals=["x"] * 9), dict(menu_goals="billing")):
            with self.assertRaises(ValueError, msg=str(bad)):
                a_brief(**bad)
        b = brief_from_dict(dict(caller="an AI assistant calling for Pat Example", opening="Hi, this is an AI assistant.",
                                 ask="Ask about the bill.", callback_line=CALLBACK, menu_goals=GOALS, ivr_say=SAY))
        self.assertEqual((b.call.menu_goals, b.call.ivr_say), (GOALS, SAY))
        sim = Sim(brief=b.call)
        self.assertEqual((sim.session.brief.menu_goals, sim.session.brief.ivr_say), (GOALS, SAY))

    def test_ringback_is_a_tone_and_a_voice_is_not(self):
        g = ToneGate()
        self.assertGreater(sum(g.feed(ring_frame(i)) for i in range(50)), 40)
        g = ToneGate()

        def vowel(i, f0=220):
            return b"".join(struct.pack("<h", int(sum(1500 / k * math.sin(2 * math.pi * k * f0 * (i * 320 + n) / 16000 + k)
                                                      for k in range(1, 20)))) for n in range(320))
        self.assertEqual(sum(g.feed(vowel(i)) for i in range(50)), 0, "a 220 Hz voice has a harmonic at 440 only")


class TestKeypad(unittest.TestCase):
    def test_keypad_ivr_with_billing_goal_presses_2(self):
        sim = ivr({1: ZIPLY_KEYPAD}, menu_goals=["billing"])
        sim.speak(1000, 7000, 1)
        sim.start()
        sim.run(9000)
        self.assertEqual((sim.line.keys, sim.tts.spoken), (["2"], []))

    def test_without_goals_today_s_behavior(self):
        sim = ivr({1: ZIPLY_KEYPAD})
        sim.speak(1000, 7000, 1)
        sim.start()
        sim.run(9000)
        self.assertEqual((sim.line.keys, sim.tts.spoken), (["1"], []), "the company's name picks new service, as before")


class TestSpeechIvr(unittest.TestCase):
    def test_tell_me_gets_billing_question_then_representative_then_holds(self):
        sim = ivr({1: TELL_ME}, menu_goals=GOALS, ivr_say=SAY)
        for start in (1000, 12000, 24000, 36000):
            sim.speak(start, start + 2500, 1)
        sim.start()
        sim.run(10000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question"])
        sim.run(22000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question", "representative"])
        sim.run(60000)
        s = sim.session
        self.assertEqual(sim.tts.spoken, [OP, "billing question", "representative"], "exhausted: silent")
        self.assertIsNotNone(s.hold_since)
        self.assertEqual((s.ivr_said, sim.line.keys, s.listen_first_class, sim.brain.calls), (2, [], "ivr", []))
        self.assertFalse(s.hold_queue, "an IVR is not reported as a hold queue")

    def test_ivr_say_max_three(self):
        sim = ivr({1: TELL_ME}, ivr_say=["billing question", "representative", "agent"])
        for start in range(1000, 60000, 11000):
            sim.speak(start, start + 2500, 1)
        sim.start()
        sim.run(70000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question", "representative", "agent"])

    def test_account_prompt_gets_silence_for_8_s_then_representative(self):
        sim = ivr({1: TELL_ME, 2: ACCOUNT}, menu_goals=GOALS, ivr_say=SAY)
        sim.speak(1000, 3500, 1)
        sim.speak(10000, 12500, 2)
        sim.start()
        sim.run(10000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question"])
        writes = len(sim.line.writes)
        sim.run(12500 + 8000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question"], "8 s of silence")
        self.assertEqual(len(sim.line.writes), writes)
        sim.run(26000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question", "representative"])
        self.assertEqual(sim.line.keys, [], "never a digit")
        no_fact(self, sim)

    def test_account_prompt_first_with_goals_only_uses_the_fallback(self):
        sim = ivr({1: ACCOUNT}, menu_goals=GOALS)
        sim.speak(1000, 3500, 1)
        sim.start()
        sim.run(20000)
        self.assertEqual((sim.tts.spoken, sim.line.keys), ([OP, "representative"], []))
        self.assertNotEqual(sim.session.state.value, "ended", "no quiet hang-up with goals")

    def test_then_jordan_gets_the_opening_and_his_how_can_i_help_gets_the_call(self):
        sim = ivr({1: TELL_ME, 2: JORDAN, 3: "Sure, how can I help?"}, menu_goals=GOALS, ivr_say=SAY)
        sim.speak(1000, 3500, 1)
        sim.speak(12000, 14000, 2)
        sim.start()
        sim.run(20000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question", OPENING])
        no_fact(self, sim)
        sim.speak(sim.ms + 300, sim.ms + 1500, 3)
        sim.run(sim.ms + 10000)
        self.assertNotIn("representative", sim.tts.spoken, "a person's 'how can I help' is no IVR prompt")
        self.assertGreater(len(sim.tts.spoken), 2, "the call goes on")

    def test_ivr_chatter_then_account_prompt_no_message_no_key_no_fact(self):
        sim = ivr({1: TELL_ME, 2: "Okay, billing. One moment.", 3: ACCOUNT}, menu_goals=GOALS, ivr_say=SAY)
        sim.speak(1000, 3500, 1)
        sim.speak(9000, 10500, 2)
        sim.speak(13000, 15500, 3)
        sim.start()
        sim.run(40000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question", "representative"])
        self.assertNotIn(MESSAGE, sim.tts.spoken)
        self.assertEqual(sim.line.keys, [])
        no_fact(self, sim)

    def test_ziply_language_menu_then_few_words_twice(self):
        sim = ivr({1: LANGUAGE, 2: FEW_WORDS}, menu_goals=GOALS, ivr_say=SAY)
        sim.speak(1000, 5500, 1)
        sim.speak(15000, 18000, 2)
        sim.speak(30000, 33000, 2)
        sim.start()
        sim.run(14000)
        s = sim.session
        self.assertEqual(sim.tts.spoken, [], "silence through the language menu")
        self.assertIsNone(s.hold_since, "a language menu is no hold")
        sim.run(28000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question"])
        sim.run(40000)
        self.assertEqual(sim.tts.spoken, [OP, "billing question", "representative"])
        self.assertEqual(sim.line.keys, [])

    def test_language_menu_without_goals_is_no_hold_either(self):
        sim = ivr({1: LANGUAGE}, key=False)
        sim.speak(1000, 5500, 1)
        sim.start()
        sim.run(12000)
        self.assertEqual((sim.tts.spoken, sim.session.hold_since), ([], None))


class TestRingback(unittest.TestCase):
    def test_key_then_ringback_then_sam_gets_silence_then_the_opening(self):
        sim = ivr({**GARBLE, 1: ROW3, 2: SAM}, cls=RingSim)
        sim.speak(1000, 4000, 1)
        for on in (5000, 11000):                 # 2 s on, 4 s off, 10 s in all
            sim.speak(on, on + 2000, "ring")
        sim.speak(16500, 18500, 2)
        sim.start()
        sim.run(16400)
        self.assertEqual(sim.line.keys, ["1"])
        self.assertEqual(sim.tts.spoken, [], "silent through the ringing")
        self.assertGreater(sim.session._tones.tone_frames, 150)
        sim.run(24000)
        self.assertEqual(sim.tts.spoken, [OPENING])

    def test_ringback_then_voicemail_gets_the_message_after_the_greeting(self):
        sim = ivr({**GARBLE, 1: ROW2_FELICIA}, key=False, cls=RingSim)
        for on in (500, 6500):
            sim.speak(on, on + 2000, "ring")
        sim.speak(10500, 22500, 1)
        sim.start()
        sim.run(10400)
        self.assertEqual(sim.tts.spoken, [], "no opening into the ringing")
        sim.run(60000)
        self.assertEqual(sim.tts.spoken, [OP, MESSAGE, CALLBACK])
        self.assertGreaterEqual(sim.first_write_ms(), 22500)

    def test_a_stray_short_garbled_turn_after_a_key_gets_no_reply(self):
        sim = ivr({1: ROW3, 2: "mm the"}, key=True)
        sim.speak(1000, 4000, 1)
        sim.speak(6000, 6600, 2)
        sim.start()
        sim.run(12000)
        self.assertEqual((sim.line.keys, sim.tts.spoken), (["1"], []))


class TestMoreIvr(unittest.TestCase):
    def test_a_menu_with_911_gets_no_key_and_no_message_but_a_silent_hold(self):
        sim = ivr({1: "If this is an emergency, hang up and dial 911. For billing press 2."}, menu_goals=GOALS, ivr_say=SAY)
        sim.speak(1000, 5000, 1)
        sim.start()
        sim.run(40000)
        self.assertEqual((sim.line.keys, sim.tts.spoken), ([], []))
        self.assertIsNotNone(sim.session.hold_since)

    def test_a_sub_menu_after_the_key_that_names_no_goal_holds_silently(self):
        sim = ivr({1: KEYPAD, 2: "For a payment press 1. For a payment plan press 2."}, menu_goals=["billing"], ivr_say=SAY)
        sim.speak(1000, 6000, 1)
        sim.speak(9000, 13000, 2)
        sim.start()
        sim.run(60000)
        self.assertEqual(sim.line.keys, ["2"])
        self.assertNotIn(MESSAGE, sim.tts.spoken)
        self.assertNotIn(OPENING, sim.tts.spoken)

    def test_a_keypad_menu_inside_a_plain_hold_gets_its_key(self):
        sim = ivr({1: "Your call is important to us. Please hold.", 2: KEYPAD}, menu_goals=["billing"])
        sim.speak(1000, 4000, 1)
        sim.speak(10000, 15000, 2)
        sim.start()
        sim.run(20000)
        self.assertEqual((sim.line.keys, sim.tts.spoken), (["2"], []))

    def test_data_prompt_first_uses_representative_agent_billing(self):
        sim = ivr({1: ACCOUNT}, menu_goals=GOALS, ivr_say=["billing question", "representative", "agent"])
        for start in (1000, 14000, 27000):
            sim.speak(start, start + 2500, 1)
        sim.start()
        sim.run(50000)
        self.assertEqual(sim.tts.spoken, [OP, "representative", "agent", "billing"])
        self.assertEqual(sim.line.keys, [])

    def test_language_words_in_a_voicemail_greeting_keep_the_voicemail_path(self):
        self.assertFalse(language_menu("You've reached Rain Pros. Para espanol, oprima dos. Please leave a message "
                                       "after the tone."))
        self.assertFalse(language_menu("Para espanol oprima nueve. Please hold for the next available representative."))


class TestMachineRecording(unittest.TestCase):
    """far.wav before the notice: a machine's turns heard after the call's opener played are kept once classed; a
    person's never, until the notice played. Since the owner's rule (opener.py, 2026-12-04) nothing heard before the
    opener played is kept at all, a machine's prompt included."""

    def recorded(self, texts, spans, until, **kw):
        sim = ivr(texts, **kw)
        s = sim.session
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rec = talk.Recorder(sim.line, tmp.name)
        drain = sim.cfg.drain_ms / 1000
        rec.far_gate = lambda: s.notice_at is not None and sim.clock.now() >= s.notice_at + drain
        rec.far_marks = lambda: s.far_marks
        rec.opener_played = s.opener_played          # as talk wires it
        s.line = rec
        far = []
        real_put = rec._put

        def put(name, data):
            if name == "far":
                far.append((sim.clock.now(), {data[i] for i in range(0, len(data), 640)}))
            real_put(name, data)
        rec._put = put
        for a, b, i in spans:
            sim.speak(a, b, i)
        sim.start()
        sim.run(until)
        rec.stop()
        return sim, far, drain

    def test_an_ivr_call_keeps_the_prompts_and_never_the_person_before_the_notice(self):
        sim, far, drain = self.recorded({1: TELL_ME, 2: JORDAN, 3: "Sure, what's up?"},
                                        [(1000, 3500, 1), (12000, 14000, 2), (20000, 21500, 3)], 30000,
                                        menu_goals=GOALS, ivr_say=SAY)
        self.assertEqual(sim.tts.spoken[:3], [OP, "billing question", OPENING])
        notice = sim.session.notice_at + drain
        self.assertFalse(any(1 in ids for _, ids in far), "the IVR prompt, heard before the opener, is never kept")
        self.assertFalse([t for t, ids in far if 2 in ids], "Jordan's words before the notice are never kept")
        self.assertFalse([t for t, _ in far if 12.0 <= t - sim.t0 < notice - sim.t0 - 0.03],
                         "no far audio between his first word and the end of the notice")
        self.assertTrue(any(3 in ids for _, ids in far), "after the notice he is recorded")

    def test_a_person_answering_is_not_recorded_before_the_notice(self):
        sim, far, drain = self.recorded({1: "Hello, Ziply billing, this is Jordan."}, [(1000, 3000, 1)], 12000, key=False)
        self.assertEqual(sim.tts.spoken[:1], [OPENING])
        self.assertFalse([t for t, ids in far if 1 in ids])

    def test_the_ivr_prompt_text_is_never_stored_as_the_greeting(self):
        """Fails before the owner's rule (opener.py): the IVR prompts heard before the opening were kept, scrubbed,
        under the result's "greeting". They are heard before the opener played: judged live, never stored."""
        sim, far, _ = self.recorded({1: TELL_ME}, [(1000, 3500, 1), (12000, 14500, 1), (24000, 26500, 1)], 40000,
                                    menu_goals=GOALS, ivr_say=SAY)
        greeting, rest = talk.split_greeting(sim.session.transcript_log)
        self.assertEqual(greeting, [])
        brief = talk.Brief(call=sim.session.brief, opening=OPENING, record=True, objection_line="")
        stored = talk.stored_transcript(rest, brief, True)
        self.assertFalse([e for e in stored if e["who"] == "callee"], "no prompt text before the opener in the result")


if __name__ == "__main__":
    unittest.main()
