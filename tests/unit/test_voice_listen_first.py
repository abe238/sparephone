"""Listen first (session.py listen_first, on by default in sparephone talk): nothing is said on answer until the far side
speaks or LISTEN_FIRST_S of quiet passes; the first words decide. Fakes, virtual time."""
import json
import math
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone.voice import session as session_mod  # noqa: E402
from test_voice_listen import Far, ListenCase  # noqa: E402
from test_voice_session import (AMBIGUOUS, CALLBACK, DANA, FACTS, FQ, FQ_SAID, MESSAGE, RAIN, ROW2_FELICIA, ROW3, ROW5,  # noqa: E402
                                ROW6, ROW8, a_brief, keyed)
from test_voice_session import TestFirstQuestion  # noqa: E402
from voice_fakes import RECORDED_LINE_OPENER as OP, OPENING, QUIET, Sim, say, voiced  # noqa: E402

DAVE = "Hello, Rain Pros, this is Dave."
HOLD_SHORT = "Please hold while we connect your call to the next available representative."
MARIA = "Thank you for holding, this is Maria, how can I help you?"
# Linux gate on ee60182 (2026-12-01): row 8's greeting as the ear cut it at its pauses, no label on the call
ROW8_PIECES = ("Calling Washington Landscaping.",
               "For quality assurance and training purposes, your call may be monitored or recorded.",
               HOLD_SHORT)


def tone_frame(i, hz=1000, amp=8000):
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * hz * (i * 320 + n) / 16000))) for n in range(320))


class ToneSim(Sim):
    """Sim whose span id "tone" plays a 1 kHz tone."""

    def run(self, until_ms):
        while self.ms < until_ms and self.session.state.value != "ended":
            self.ms += 20
            self.clock.t = self.t0 + self.ms / 1000
            sid = next((i for a, b, i in self.spans if a <= self.ms < b), 0)
            frame = tone_frame(self.ms // 20) if sid == "tone" else (voiced(sid) if sid else QUIET)
            self.line.rx.append(frame)
            self.session.step()


def lf(texts, key=False, cls=Sim, **kw):
    sim = cls(texts=texts, brief=a_brief(**dict(dict(facts=FACTS, first_question=FQ, voicemail_message=MESSAGE,
                                                     callback_line=CALLBACK), **kw)))
    sim.session.listen_first = True
    sim.session.screen_names = ("Rain Pros",)
    if key:
        keyed(sim)
    return sim


class TestMachines(unittest.TestCase):
    def test_row_2_permadry_mailbox_gets_the_message_after_the_greeting_and_no_description(self):
        sim = lf({1: ROW2_FELICIA})
        sim.speak(800, 12000, 1)
        sim.start()
        sim.run(40000)
        s = sim.session
        self.assertEqual(sim.tts.spoken, [OP, MESSAGE, CALLBACK], "no opening, no description: the opener alone, the message, the callback")
        self.assertGreaterEqual(sim.first_write_ms(), 12000 + 1500, "never over the greeting; 1.5 s of quiet first")
        self.assertEqual((s.listen_first_class, sim.brain.calls), ("voicemail", []))

    def test_row_5_carrier_gets_the_message_after_record_your_message(self):
        sim = lf({1: ROW5})
        sim.speak(600, 7000, 1)
        sim.start()
        sim.run(30000)
        self.assertEqual(sim.tts.spoken[:2], [OP, MESSAGE])
        self.assertGreaterEqual(sim.first_write_ms(), 7000)

    def test_a_beep_after_the_greeting_starts_the_message_sooner(self):
        sim = lf({1: ROW2_FELICIA}, cls=ToneSim)
        sim.speak(800, 9000, 1)
        sim.speak(9500, 10000, "tone")
        sim.start()
        sim.run(30000)
        self.assertTrue(sim.session.beep_heard)
        self.assertEqual(sim.tts.spoken[:2], [OP, MESSAGE])
        self.assertLess(sim.first_write_ms(), 10000 + 1500)
        self.assertGreaterEqual(sim.first_write_ms(), 10000)

    def test_row_3_screen_gets_key_1_and_nothing_said_before_it(self):
        sim = lf({1: ROW3}, key=True)
        sim.speak(1000, 4000, 1)
        sim.start()
        sim.run(6000)
        self.assertEqual(sim.line.keys, ["1"])
        self.assertEqual(sim.tts.spoken, [])
        self.assertEqual(sim.session.listen_first_class, "screen")

    def test_row_4_menu_gets_key_1(self):
        sim = lf({1: RAIN}, key=True)
        sim.speak(1000, 7000, 1)
        sim.start()
        sim.run(9000)
        self.assertEqual(sim.line.keys, ["1"])
        self.assertEqual(sim.tts.spoken, [])

    def test_row_6_zip_line_is_a_quiet_hang_up_no_message_no_key(self):
        sim = lf({1: ROW6}, key=True)
        sim.speak(1000, 7000, 1)
        sim.start()
        sim.run(20000)
        s = sim.session
        self.assertEqual((sim.tts.spoken, sim.line.keys), ([], []))
        self.assertEqual((s.listen_first_class, s.not_a_person_rule, s.state.value), ("data_prompt", "data_prompt", "ended"))
        self.assertTrue(sim.line.hangups)

    def test_row_8_hold_then_dana_gets_the_opening(self):
        sim = lf({1: ROW8, 2: DANA})
        sim.speak(1000, 8000, 1)
        sim.speak(30000, 32500, 2)
        sim.start()
        sim.run(29000)
        self.assertEqual(sim.tts.spoken, [], "a silent wait")
        sim.run(36000)
        self.assertEqual(sim.tts.spoken, [OPENING])
        self.assertEqual(sim.session.listen_first_class, "hold")

    def test_max_call_in_a_hold_leaves_the_message_and_the_callback(self):
        sim = lf({1: ROW8}, max_call_s=60)
        sim.speak(1000, 8000, 1)
        sim.start()
        sim.run(120000)
        self.assertEqual(sim.tts.spoken, [OP, MESSAGE, CALLBACK])


class TestPeople(unittest.TestCase):
    def test_dave_gets_the_opening_then_the_call(self):
        sim = lf({1: DAVE, 2: "Sure, go ahead."})
        sim.speak(1000, 2500, 1)
        sim.start()
        sim.run(8000)
        self.assertEqual(sim.tts.spoken[:1], [OPENING])
        self.assertEqual(sim.session.listen_first_class, "human")
        sim.speak(sim.ms + 300, sim.ms + 1200, 2)
        sim.run(sim.ms + 8000)
        self.assertIn(FQ_SAID, sim.tts.spoken, "then the call: the description")
        texts = [e["text"] for e in sim.session.transcript_log if e["who"] == "callee"]
        self.assertNotIn(DAVE, texts, "a person's words before the notice are not logged")
        self.assertFalse(any(DAVE in m["content"] for _, msgs in sim.brain.calls for m in msgs))

    def test_six_seconds_of_silence_get_the_opening(self):
        sim = lf({})
        sim.start()
        sim.run(5800)
        self.assertEqual(sim.tts.spoken, [])
        sim.run(7000)
        self.assertEqual(sim.tts.spoken, [OPENING])
        self.assertEqual(sim.session.listen_first_class, "silence")

    def test_hello_while_we_were_silent_gets_the_opening_within_1_s(self):
        sim = lf({1: "Hello?"})
        sim.speak(2000, 2500, 1)
        sim.start()
        sim.run(5000)
        self.assertEqual(sim.tts.spoken[:1], [OPENING])
        self.assertLessEqual(sim.first_write_ms() - 2500, 1000)

    def test_an_unknown_line_gets_the_check_then_yes_gets_the_opening(self):
        sim = lf({1: AMBIGUOUS, 2: "Yes."})
        sim.speak(1000, 6000, 1)
        sim.speak(9500, 10000, 2)
        sim.start()
        sim.run(14000)
        self.assertEqual(sim.tts.spoken[:3], [OP, "Hi, is this Rain Pros?", OPENING])

    def test_without_listen_first_nothing_changes(self):
        sim = Sim(texts={1: "Hello?"}, brief=a_brief())
        sim.start()
        sim.run(200)
        self.assertEqual(sim.tts.spoken, [OPENING])
        self.assertFalse(sim.session.listen_first)


class TestNoHumanTextBeforeTheNotice(ListenCase):
    """Through sparephone talk with record = true: Dave's first words come before our notice."""

    def test_dave_is_not_kept_and_his_first_audio_is_not_recorded(self):
        brief = self.write("rec.toml", self.brief.read_text() + "record = true\n")
        deps = self.deps(texts={1: DAVE, 2: "Which flat?"})

        def line_factory(cid):
            self.far = Far(self.clock, [(1.0, 1.5, 1), (12.0, 1.0, 2)], hang_up_s=30.0)
            self.lines.append(self.far)
            return self.far
        deps["line_factory"] = line_factory
        self.run_talk("pharmacy", "--brief", str(brief), "--consent", "known_contact", "--id", "t-one", deps=deps)
        r = self.result()
        self.assertEqual(r["trusted"]["listen_first"], "human")
        self.assertEqual(r["untrusted"]["greeting"], [])
        everything = self.state_bytes()
        self.assertNotIn(b"Dave", everything)
        self.assertNotIn(b"Rain Pros", everything)
        self.assertTrue(r["trusted"]["recorded"])
        far = Path(r["trusted"]["recording_folder"]) / "far.wav"
        self.assertNotIn(b"\x01" * 640, far.read_bytes(), "no audio of the first words, heard before the notice")
        self.assertIn(b"\x02" * 640, far.read_bytes(), "the recording runs after the notice")
        self.assertTrue(self.far.writes, "the opening was said")

    def test_a_machine_greeting_is_never_stored(self):
        """The owner's rule (opener.py, 2026-12-04): a machine's words heard before the opener played are judged live
        (the voicemail label) and never stored, not even under "greeting"."""
        deps = self.deps(texts={1: ROW2_FELICIA})

        def line_factory(cid):
            self.far = Far(self.clock, [(1.0, 9.0, 1)], hang_up_s=40.0)
            self.lines.append(self.far)
            return self.far
        deps["line_factory"] = line_factory
        self.one(deps=deps)
        r = self.result()
        self.assertEqual(r["trusted"]["listen_first"], "voicemail")
        self.assertEqual(r["untrusted"]["greeting"], [])
        self.assertNotIn("Sorry I missed", json.dumps(r))

    def test_constants(self):
        self.assertEqual((session_mod.LISTEN_FIRST_S, session_mod.HOLD_MAX_S), (6.0, 300.0))


class TestLinuxGate(unittest.TestCase):
    """Fails on ee60182: the check and the opening were said while row 8's greeting still played; a hold went to
    voicemail; first_question went over a callee's question."""

    def hold_then_maria(self, pieces, label=True):
        texts = {i + 1: t for i, t in enumerate(pieces)}
        texts[9], texts[8] = MARIA, "Yes, sure."
        sim = lf(texts)
        if not label:
            sim.session.screen_names = ()
        at = 1000
        for i, t in enumerate(pieces):
            ms = 250 * len(t.split())
            sim.speak(at, at + ms, i + 1)
            at += ms + 1200                      # a pause past the end-of-turn quiet and the ear: a turn ends here
        greeting_end = at - 1200
        sim.speak(greeting_end + 20000, greeting_end + 23000, 9)
        sim.start()
        sim.run(greeting_end + 19000)
        self.assertEqual(sim.tts.spoken, [], "nothing said over the greeting or into the hold")
        self.assertEqual(sim.session.listen_first_class, "hold")
        self.assertFalse(sim.session.voicemail_left)
        sim.run(greeting_end + 27000)
        self.assertEqual(sim.tts.spoken, [OPENING], "Maria hears the opening")
        sim.speak(sim.ms + 500, sim.ms + 1200, 8)
        sim.run(sim.ms + 9000)
        self.assertIn(FQ_SAID, sim.tts.spoken, "then the description on her next turn")
        self.assertNotIn(MESSAGE, sim.tts.spoken)

    def test_row_8_full_text_in_pieces_holds_then_opens_to_maria(self):
        for label in (True, False):
            with self.subTest(label=label):
                self.hold_then_maria(ROW8_PIECES, label)

    def test_the_short_hold_sentence_holds_then_opens_to_maria(self):
        self.hold_then_maria((HOLD_SHORT,))

    def test_row_8_full_text_as_one_turn_holds(self):
        self.hold_then_maria((ROW8,))

    def test_no_line_is_said_while_a_long_greeting_plays(self):
        sim = lf({1: ROW8_PIECES[0], 2: ROW8_PIECES[1], 3: AMBIGUOUS})
        sim.session.screen_names = ()
        sim.speak(1000, 2000, 1)
        sim.speak(3200, 7000, 2)                 # 1.2 s pauses: each piece is read as its own turn
        sim.speak(8200, 12000, 3)
        sim.start()
        sim.run(12000)
        self.assertEqual(sim.line.writes, [], "nothing written while the far side plays its pieces")
        # Row 7 (2026-12-01): a far side that spoke is never left in silence. Without a label there is no check, so
        # a whole greeting we cannot class gets the opening LISTEN_TURN_END_S after its last voiced frame (it used to
        # wait the full 6 s of quiet).
        sim.run(12000 + 1400)
        self.assertEqual(sim.tts.spoken, [], "nothing until the greeting has been quiet LISTEN_TURN_END_S")
        sim.run(12000 + 2600)
        self.assertEqual(sim.tts.spoken, [OPENING])

    def test_the_check_comes_only_after_a_whole_unclassed_greeting(self):
        sim = lf({1: ROW8_PIECES[0], 2: AMBIGUOUS, 3: "Yes."})
        sim.speak(1000, 2000, 1)
        sim.speak(3200, 7000, 2)
        sim.start()
        sim.run(7000 + 1400)
        self.assertEqual(sim.tts.spoken, [])
        sim.run(7000 + 2600)
        self.assertEqual(sim.tts.spoken, [OP, "Hi, is this Rain Pros?"])


ROW7_CHECK = "Hi, is this Innovation Excavation?"


class TestRow7NoSilence(unittest.TestCase):
    """Row 7, 2026-12-01: answered at 0 s, one short unclassed turn at about 3.5 s (1.3 s), our check, a 1.26 s reply
    over the check's tail, then 5 s of silence from us and the far end hung up at 15 s. Fails on 2081e7a."""

    def sim(self, reply, reply_text):
        texts = {1: "Innovation.", 2: reply_text} if reply_text is not None else {1: "Innovation."}
        sim = lf(texts)
        sim.session.screen_names = ("Innovation Excavation",)
        sim.speak(3500, 4800, 1)
        if reply is not None:
            sim.speak(reply[0], reply[1], 2 if reply_text is not None else 3)   # id 3: voiced, the ear has no words
        return sim

    def check_end_ms(self):
        """When our check stops being spoken, on this timeline with nothing after it (the fakes are deterministic)."""
        sim = self.sim(None, None)
        sim.start()
        while sim.ms < 15000 and not (sim.tts.spoken == [OP, ROW7_CHECK] and sim.session.sp is None):
            sim.run(sim.ms + 20)
        self.assertEqual(sim.tts.spoken, [OP, ROW7_CHECK], "the short unclassed turn gets the check")
        return sim.ms

    def opening_after(self, reply_text, overlap_ms=600):
        end = self.check_end_ms()
        reply = (end - overlap_ms, end - overlap_ms + 1260)     # 1.26 s, begun inside the check's last 1 s
        sim = self.sim(reply, reply_text)
        sim.start()
        said_at = None
        while sim.ms < 15000 and sim.state != "ended":
            sim.run(sim.ms + 20)
            if said_at is None and OPENING in sim.tts.spoken:
                said_at = sim.ms
        return sim, reply, said_at

    def assert_opening_within_2_s(self, reply_text):
        sim, reply, said_at = self.opening_after(reply_text)
        self.assertEqual(sim.tts.spoken[:3], [OP, ROW7_CHECK, OPENING], "the reply to our check gets the opening")
        self.assertLessEqual(said_at - reply[1], session_mod.NO_SILENCE_S * 1000, "never 2 s of silence after their reply")
        self.assertNotIn(MESSAGE, sim.tts.spoken)
        self.assertEqual(sim.tts.spoken.count(ROW7_CHECK), 1)

    def test_row_7_reply_over_the_checks_tail_gets_the_opening_within_2_s(self):
        for overlap in (300, 600, 1000):
            with self.subTest(overlap_ms=overlap):
                sim, reply, said_at = self.opening_after("That's us, innovation excavation.", overlap)
                self.assertEqual(sim.tts.spoken[:3], [OP, ROW7_CHECK, OPENING])
                self.assertLessEqual(said_at - reply[1], 2000)

    def test_a_short_reply_inside_the_checks_last_second_is_not_lost(self):
        """Fails on 2081e7a and a0229b9: the end of the check reset the turn tracker (_maybe_finished), so a reply said
        over the check's last second was erased; 6 s later the check counted as unanswered and the person got the
        voicemail message."""
        end = self.check_end_ms()
        sim = self.sim((end - 800, end - 200), "Yes it is.")
        sim.start()
        sim.run(end + 2000)
        self.assertEqual(sim.tts.spoken[:3], [OP, ROW7_CHECK, OPENING], "their yes was heard")
        sim.run(30000)
        self.assertNotIn(MESSAGE, sim.tts.spoken)

    def test_no_label_unclassed_greeting_gets_the_opening_within_2_s(self):
        sim = self.sim(None, None)
        sim.session.screen_names = ()
        sim.start()
        said_at = None
        while sim.ms < 15000 and said_at is None:
            sim.run(sim.ms + 20)
            if OPENING in sim.tts.spoken:
                said_at = sim.ms
        self.assertEqual(sim.tts.spoken, [OPENING])
        self.assertLessEqual(said_at - 4800, 2000, "no 6 s of silence after a turn we could not class")

    def test_a_garbled_reply_gets_the_opening(self):
        self.assert_opening_within_2_s("Zachodam")

    def test_an_empty_text_reply_gets_the_opening(self):
        self.assert_opening_within_2_s(None)

    def test_a_reply_begun_after_the_check_gets_the_opening(self):
        sim, reply, said_at = self.opening_after("Zachodam", overlap_ms=-300)
        self.assertEqual(sim.tts.spoken[:3], [OP, ROW7_CHECK, OPENING])
        self.assertLessEqual(said_at - reply[1], 2000)

    def test_a_voicemail_greeting_after_the_check_still_gets_the_message(self):
        vm = "Hi, you've reached innovation excavation, please leave a message after the tone."
        end = self.check_end_ms()
        sim = self.sim((end + 300, end + 5300), vm)
        sim.start()
        sim.run(40000)
        self.assertEqual(sim.tts.spoken, [OP, ROW7_CHECK, MESSAGE, CALLBACK], "no opening over a voicemail greeting")
        self.assertEqual(sim.session.listen_first_class, "voicemail")

    def test_an_unanswered_check_waits_6_s_of_quiet_after_it_ends(self):
        end = self.check_end_ms()
        sim = self.sim(None, None)
        sim.start()
        sim.run(end + 5800)
        self.assertEqual(sim.tts.spoken, [OP, ROW7_CHECK], "no machine path before 6 s of quiet after the check")
        sim.run(end + 15000)
        self.assertEqual(sim.tts.spoken[:3], [OP, ROW7_CHECK, MESSAGE], "then the machine path, as before")

    def test_never_two_checks(self):
        end = self.check_end_ms()
        sim = self.sim((end - 600, end + 660), "Zachodam")
        sim.stt.texts[4] = AMBIGUOUS
        sim.speak(end + 6000, end + 9000, 4)                    # an unclassed turn after the opening
        sim.start()
        sim.run(end + 20000)
        spoken = sim.tts.spoken
        self.assertEqual(spoken.count(ROW7_CHECK), 1)
        self.assertFalse(any(s.startswith("Hi, is this") or s == session_mod.CHECK_LINE_NO_NAME for s in spoken[2:]),
                         spoken)
        self.assertIn(OPENING, spoken)


class TestHoldNoSilence(unittest.TestCase):
    """Washington, 2026-12-01: the hold message twice (10.4 s, 10.5 s), then a 3.06 s turn, most likely a person; we
    stayed silent (no positive person signal) and they hung up 7 s later."""

    def run_hold(self, third):
        sim = lf({1: ROW8, 2: ROW8, 3: third})
        sim.speak(1000, 11400, 1)
        sim.speak(13000, 23500, 2)
        sim.speak(25000, 28060, 3)
        sim.start()
        said_at = None
        while sim.ms < 40000 and sim.state != "ended":
            sim.run(sim.ms + 20)
            if said_at is None and OPENING in sim.tts.spoken:
                said_at = sim.ms
        return sim, said_at

    def test_a_turn_after_the_hold_message_twice_gets_the_opening_within_2_s(self):
        for third in ("Hi, this is Washington, how can I help you?", "Zachodam", "Washington Landscaping office.",
                      "Mm."):
            with self.subTest(third=third):
                sim, said_at = self.run_hold(third)
                self.assertEqual(sim.session.listen_first_class, "hold")
                self.assertEqual(sim.tts.spoken[:1], [OPENING])
                self.assertLessEqual(said_at - 28060, session_mod.NO_SILENCE_S * 1000)
                self.assertNotIn(MESSAGE, sim.tts.spoken)

    def test_the_hold_message_again_in_pieces_is_not_a_person(self):
        sim = lf({1: ROW8, 2: ROW8_PIECES[0], 3: ROW8_PIECES[1], 4: ROW8_PIECES[2], 5: "[Music]"})
        sim.speak(1000, 11400, 1)
        sim.speak(14000, 15000, 2)
        sim.speak(16500, 20000, 3)
        sim.speak(21500, 25000, 4)
        sim.speak(27000, 30000, 5)
        sim.start()
        sim.run(40000)
        self.assertEqual(sim.tts.spoken, [], "a silent wait through the announcement's pieces and the music")


class TestFirstQuestionYields(TestFirstQuestion):
    """After the opening, a question to us goes to the model first; first_question comes on the next turn."""

    def test_who_is_this_is_answered_by_the_model_then_first_question(self):
        for first in ("Yeah. Who is this?", "What is this about"):
            with self.subTest(first=first):
                sim, recs = self.call(first, "Okay.", brain=lambda n: say("Pat Example asked me to call about a drain."))
                self.turn(sim, 1)
                self.settle(sim)
                self.assertNotIn(FQ_SAID, sim.tts.spoken)
                self.assertEqual(len(sim.brain.calls), 1)
                self.assertEqual(sim.brain.calls[0][1][-1]["content"], first)
                self.assertIn("Pat Example asked me to call about a drain.", sim.tts.spoken)
                self.turn(sim, 2)
                self.settle(sim)
                self.assertIn(FQ_SAID, sim.tts.spoken)

    def test_an_invitation_still_gets_first_question(self):
        sim, recs = self.call("Hi, how can I help you?")
        self.turn(sim, 1)
        self.settle(sim)
        self.assertEqual(sim.tts.spoken[1:2], [FQ_SAID])


if __name__ == "__main__":
    unittest.main()
