"""Briefed calls, mid-call (Abe's test call as a contractor, 2026-12-01): an empty answer gets a repair line, a held
end_call gets the callback line within a second, a missing recap is said by code, and the callee's own email may be
read back. Fakes and virtual time, as test_voice_session."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone.voice import recap  # noqa: E402
from sparephone.voice.guards import emails_in, forbidden, mask_emails  # noqa: E402
from sparephone.voice.session import (REPAIR_LINE, UNCLEAR_NOTE)  # noqa: E402
from test_voice_session import CALLBACK, a_brief, opened  # noqa: E402
from voice_fakes import OPENING, Sim, say  # noqa: E402

QUESTION = "Are you licensed, bonded and insured?"
MOVE_ON = "Sorry, the line is unclear. I'll note that for Pat."


def until(sim, cond, limit_ms):
    """Run in steps until cond(sim); the time (ms) it first held, or None."""
    while sim.ms < limit_ms and sim.state != "ended":
        if cond(sim):
            return sim.ms
        sim.run(sim.ms + 20)
    return sim.ms if cond(sim) else None


def bursts(sim, after_ms):
    """[(first write ms, last write ms)] of the agent's audio after `after_ms`, split at gaps over 100 ms."""
    out = []
    for t in (sim.rel(t) for t, _ in sim.line.writes if sim.rel(t) > after_ms):
        if out and t - out[-1][1] <= 100:
            out[-1][1] = t
        else:
            out.append([t, t])
    return out


class TestRepairLine(unittest.TestCase):
    def call(self, texts, stt_delay=0.2):
        sim = opened(Sim(texts={1: "Hello?", **texts}, stt_delay=stt_delay,
                         brain=lambda n: say(QUESTION) if n == 1 else say("Thanks. What is your fee?"),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        until(sim, lambda s: s.session.turns and s.session.turns[0].outcome == "spoken", 12000)
        return sim

    def test_an_empty_answer_after_a_question_gets_the_repair_line_within_two_seconds(self):
        sim = self.call({2: ""})
        t = sim.ms + 700
        sim.speak(t, t + 500, 2)                          # "yes", 500 ms voiced, the ear returns nothing
        said = until(sim, lambda s: REPAIR_LINE in s.tts.spoken, t + 10000)
        self.assertIsNotNone(said, "the agent said nothing")
        until(sim, lambda s: bursts(s, t), t + 10000)
        first = bursts(sim, t)[0][0]
        self.assertLessEqual(first - (t + 500), 2000)
        self.assertEqual(len(sim.brain.calls), 1, "a fixed line, never the model")

    def test_an_unusable_answer_gets_it_too(self):
        sim = self.call({2: "[Music]"})
        t = sim.ms + 700
        sim.speak(t, t + 500, 2)
        self.assertIsNotNone(until(sim, lambda s: REPAIR_LINE in s.tts.spoken, t + 4000))

    def test_two_repairs_then_the_move_on_line_and_the_model_goes_on(self):
        sim = self.call({2: "", 3: "", 4: ""})
        for n in (2, 3):
            t = sim.ms + 700
            sim.speak(t, t + 500, n)
            until(sim, lambda s, k=n - 1: s.tts.spoken.count(REPAIR_LINE) == k, t + 6000)
            until(sim, lambda s: s.state == "listening" and s.session.sp is None, t + 8000)
        self.assertEqual(sim.tts.spoken.count(REPAIR_LINE), 2)
        t = sim.ms + 700
        sim.speak(t, t + 500, 4)
        until(sim, lambda s: len(s.brain.calls) == 2, t + 10000)
        self.assertEqual(sim.tts.spoken.count(REPAIR_LINE), 2)
        self.assertIn(MOVE_ON, sim.tts.spoken)
        self.assertEqual(sim.brain.calls[1][1][-1], {"role": "user", "content": UNCLEAR_NOTE})
        self.assertNotIn(UNCLEAR_NOTE, str(sim.session.transcript_log), "a note, never logged as the callee's words")

    def test_words_reset_the_count(self):
        sim = self.call({2: "", 3: "Yes, we are.", 4: ""})
        for n in (2, 3, 4):
            t = sim.ms + 700
            sim.speak(t, t + 600, n)
            until(sim, lambda s: s.state == "listening" and s.session.sp is None and not s.session.tracker.active
                  and s.ms > t + 1500, t + 10000)
        self.assertEqual(sim.tts.spoken.count(REPAIR_LINE), 2)
        self.assertNotIn(MOVE_ON, sim.tts.spoken)

    def test_a_yes_begun_under_a_questions_tail_is_an_answer(self):
        sim = opened(Sim(texts={1: "Hello?", 2: "Yes."}, brain=lambda n: say(QUESTION) if n == 1 else say("Good."),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        t = until(sim, lambda s: s.session.sp is not None and s.session.sp.kind == "reply" and s.session.sp.started, 12000)
        sim.speak(t + 1300, t + 1900, 2)                 # five words, 1.5 s: "Yes." straddles the end, too short to cut
        sim.run(t + 8000)
        self.assertEqual(sim.line.flushes, [])
        self.assertEqual(sim.session.guard_stats()["backchannels_dropped"], 0)
        self.assertEqual(sim.brain.calls[1][1][-1]["content"], "Yes.")

    def test_a_slower_ear_within_bound(self):
        sim = self.call({2: ""}, stt_delay=1.2)          # 0.6 s end of turn + 1.2 s ear + first audio: under 2 s
        t = sim.ms + 700
        sim.speak(t, t + 500, 2)
        until(sim, lambda s: bursts(s, t), t + 10000)
        self.assertLessEqual(bursts(sim, t)[0][0] - (t + 500), 2000)

    def test_no_voiced_audio_keeps_the_still_there_line(self):
        sim = self.call({})
        t = sim.ms
        sim.run(t + 25000)
        self.assertNotIn(REPAIR_LINE, sim.tts.spoken)
        self.assertIn(sim.cfg.still_there_line, sim.tts.spoken)

    def test_an_ordinary_call_keeps_the_two_empty_turns_rule(self):
        sim = opened(Sim(texts={1: "Hello?", 2: ""}))
        sim.speak(3100, 3800, 1)
        sim.run(9000)
        sim.speak(9500, 10000, 2)
        sim.run(13000)
        self.assertNotIn(REPAIR_LINE, sim.tts.spoken)


class TestCallbackAfterEndCall(unittest.TestCase):
    def held(self, texts=None, brain=None):
        """The model ends the call in its first reply, which asks nothing: held (session._may_end)."""
        sim = opened(Sim(texts={1: "Hello?", **(texts or {})},
                         brain=brain or (lambda n: say("Abe will confirm.", end=True)),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        until(sim, lambda s: s.session.turns and s.session.turns[0].outcome == "spoken", 12000)
        return sim

    def gap(self, sim):
        b = bursts(sim, 3800)
        return b[1][0] - b[0][1]                          # the final reply's last frame to the callback's first

    def test_a_held_end_call_gets_the_callback_within_a_second_of_the_line_ending(self):
        sim = self.held()
        sim.run(sim.ms + 15000)
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        self.assertEqual((sim.state, sim.session.end_reason, sim.session.callback_said),
                         ("ended", "model_end_call_unanswered", True))
        # the last frame is heard lead_ms after it was written: the callback's first frame within 1 s of that
        self.assertLessEqual(self.gap(sim), 1000 + sim.cfg.lead_ms)

    def test_an_honored_end_call_gets_it_at_once_as_before(self):
        sim = opened(Sim(texts={1: "Hello?", 2: "Yes, that works."},
                         brain=lambda n: say("Can you come Friday?") if n == 1 else say("Abe will confirm.", end=True),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        sim.speak(7500, 8200, 2)
        sim.run(30000)
        self.assertEqual(sim.session.end_reason, "model_end_call")
        b = bursts(sim, 8200)
        self.assertLessEqual(b[-1][0] - b[-2][1], 1000)

    def test_a_statement_in_the_window_still_gets_the_callback(self):
        sim = self.held({2: "Okay, sounds good."})
        t = sim.ms + 200
        sim.speak(t, t + 900, 2)
        sim.run(t + 15000)
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        self.assertEqual(len(sim.brain.calls), 1, "no model reply to it")

    def test_an_empty_turn_in_the_window_gets_the_callback_not_the_repair(self):
        sim = self.held({2: ""})
        t = sim.ms + 200
        sim.speak(t, t + 900, 2)
        sim.run(t + 15000)
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        self.assertNotIn(REPAIR_LINE, sim.tts.spoken)

    def test_a_question_in_the_window_gets_a_normal_reply(self):
        sim = self.held({2: "Wait, what time works for him?"},
                        brain=lambda n: say("Abe will confirm.", end=True) if n == 1 else say("Any weekday morning."))
        t = sim.ms + 200
        sim.speak(t, t + 900, 2)
        until(sim, lambda s: len(s.brain.calls) == 2, t + 6000)
        self.assertEqual(sim.brain.calls[1][1][-1]["content"], "Wait, what time works for him?")
        self.assertNotIn(CALLBACK, sim.tts.spoken)


class TestCodeRecap(unittest.TestCase):
    TURN = "Yes, I can come out Thursday at noon. There's no fee for that. We use our own crew."

    def call(self, final, facts=None):
        sim = opened(Sim(texts={1: "Hello?", 2: self.TURN},
                         brain=lambda n: say("When could you visit?") if n == 1 else say(*final, end=True),
                         brief=a_brief(callback_line=CALLBACK, **({"facts": facts} if facts else {}))))
        sim.speak(3100, 3800, 1)
        sim.speak(7500, 9500, 2)
        sim.run(40000)
        return sim

    def test_a_missing_recap_is_said_by_code_then_the_callback(self):
        sim = self.call(["Abe will confirm."], facts={"address": "12 Elm Street"})
        line = "To recap: a visit Thursday at noon, no fee, your own crew. Pat will confirm."
        self.assertEqual(sim.tts.spoken[-3:], ["Abe will confirm.", line, CALLBACK])
        self.assertEqual((sim.state, sim.session.end_reason, sim.session.callback_said, sim.session.recap_said),
                         ("ended", "model_end_call", True, True))
        self.assertNotIn("Elm", line)
        self.assertEqual(len(sim.brain.calls), 2, "code, never the model")

    def test_the_models_goodbye_is_never_said_before_the_code_recap(self):
        # live laptop call m1202-solo-linux-6: heard "Thank you, goodbye.", then the code recap, then the callback line
        sim = self.call(["Abe will confirm the visit with you.", "Thank you, goodbye."])
        line = "To recap: a visit Thursday at noon, no fee, your own crew. Pat will confirm."
        self.assertEqual(sim.tts.spoken[-3:], ["Abe will confirm the visit with you.", line, CALLBACK])
        self.assertNotIn("Thank you, goodbye.", sim.tts.spoken)
        self.assertEqual(sim.session.dropped_by, {}, "not a guard drop")
        self.assertEqual(sim.session.sign_offs_dropped, 1)
        self.assertNotIn("goodbye", sim.session.history[-1]["content"].lower(), "never in the history either")

    def test_a_held_end_call_loses_its_goodbye_too(self):
        sim = opened(Sim(texts={1: self.TURN}, brain=lambda n: say("Abe will confirm.", "Thanks, bye.", end=True),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 5100, 1)
        sim.run(30000)
        line = "To recap: a visit Thursday at noon, no fee, your own crew. Pat will confirm."
        self.assertEqual(sim.tts.spoken[-3:], ["Abe will confirm.", line, CALLBACK])
        self.assertEqual(sim.session.end_reason, "model_end_call_unanswered")

    def test_with_no_code_recap_the_goodbye_is_said_as_before(self):
        # nothing to recap (TestCallbackLine), or the reply recaps itself: the goodbye, then the callback line
        sim = opened(Sim(texts={1: "Hello?"}, brain=lambda n: say("Abe will confirm.", "Thanks, bye.", end=True),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        sim.run(25000)
        self.assertEqual(sim.tts.spoken[-3:], ["Abe will confirm.", "Thanks, bye.", CALLBACK])
        sim = self.call(["So Thursday at noon, no fee, your own crew.", "Thank you, goodbye."])
        self.assertEqual(sim.tts.spoken[-2:], ["Thank you, goodbye.", CALLBACK])
        self.assertEqual(sim.session.sign_offs_dropped, 0)

    def test_a_callback_line_with_its_own_goodbye_gets_no_second_one(self):
        # live inbound call in-1 (2026-12-02): "... I'll pass that along, goodbye." then "... Goodbye." from the line
        bye = "Thank you. I'll pass your message to Abe. Goodbye."
        for final in (["Abe will confirm.", "Thanks, bye."], ["Abe will confirm, goodbye."]):
            with self.subTest(final):
                sim = opened(Sim(texts={1: "Hello?"}, brain=lambda n: say(*final, end=True),
                                 brief=a_brief(callback_line=bye)))
                sim.speak(3100, 3800, 1)
                sim.run(25000)
                self.assertEqual(sim.tts.spoken[-2:], ["Abe will confirm.", bye])
                self.assertEqual(sim.session.sign_offs_dropped, 1)

    def test_the_sign_off_splitter(self):
        from sparephone.voice.text import ends_in_sign_off, split_sign_off
        self.assertEqual(split_sign_off("I'll pass that along, goodbye."), ("I'll pass that along.", "Goodbye."))
        self.assertEqual(split_sign_off("Abe will confirm, thank you, bye!"), ("Abe will confirm.", "Thank you, bye!"))
        for s in ("Thank you, goodbye.", "Thanks, Maria: what time works?", "Got it, a meeting on Thursday.",
                  "Okay, thanks, bye.", "No commas here."):
            self.assertIsNone(split_sign_off(s), s)
        self.assertTrue(ends_in_sign_off("Thank you. I'll pass your message to Abe. Goodbye."))
        self.assertFalse(ends_in_sign_off("You can reach Pat at five five five, zero one zero zero."))
        self.assertFalse(ends_in_sign_off("Thank you. I will pass your message to Pat."))

    def test_a_goodbye_in_a_normal_turn_is_said_in_order(self):
        for final in (["Thank you."], ["Got it.", "Thank you."], ["Thank you.", "What day works?"],
                      ["Got it.", "Thank you.", "What day works?"]):
            with self.subTest(final):
                sim = opened(Sim(texts={1: "Hello?"}, brain=lambda n: say(*final),
                                 brief=a_brief(callback_line=CALLBACK)))
                sim.speak(3100, 3800, 1)
                until(sim, lambda s: s.session.turns and s.session.turns[0].outcome != "pending", 12000)
                self.assertEqual(sim.session.turns[0].outcome, "spoken")
                self.assertEqual(sim.tts.spoken[-len(final):], final)
                self.assertEqual(sim.session.sign_offs_dropped, 0)

    def test_the_sign_off_matcher(self):
        from sparephone.voice.text import is_sign_off
        for s in ("Thank you, goodbye.", "Thanks!", "Thank you so much.", "Bye now.", "Have a great day.",
                  "Thank you for your time, have a good day!", "Take care.", "Okay, thanks, bye.", "Bye for now."):
            self.assertTrue(is_sign_off(s), s)
        for s in ("Abe will confirm, thank you, goodbye.", "Thank you for that.", "Okay.", "Good.", "",
                  "Thank you, what time works?", "Have a look at the roof."):
            self.assertFalse(is_sign_off(s), s)

    def test_a_reply_with_its_recap_gets_none(self):
        sim = self.call(["So Thursday at noon, no fee, your own crew.", "Abe will confirm."])
        self.assertFalse(sim.session.recap_said)
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)

    def test_call_to_confirm_is_no_recap(self):
        sim = self.call(["Abe will call to confirm."])
        self.assertTrue(sim.session.recap_said)

    def test_a_cut_final_reply_still_gets_the_callback(self):
        sim = opened(Sim(texts={1: "Hello?", 2: "Yes, that works.", 3: "Okay, okay, thanks a lot."},
                         brain=lambda n: say("Can you come Friday?") if n == 1 else
                         say("Thank you very much for your time today.", "Abe will confirm.", end=True),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.session.resumed["backchannels_ignored"] = 2   # RESUME_MAX used up earlier in the call
        sim.speak(3100, 3800, 1)
        sim.speak(7500, 8200, 2)
        t = until(sim, lambda s: len(s.brain.calls) == 2 and s.state == "speaking", 20000)
        sim.speak(t + 1500, t + 3000, 3)                 # talks over the final reply: it is cut
        sim.run(t + 20000)
        self.assertTrue(sim.line.flushes, "the reply was cut")
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        self.assertEqual(len(sim.brain.calls), 2)

    def test_a_spoken_range_is_recapped_as_a_range(self):
        got = recap.items(["eight to twelve thousand dollars."])
        self.assertEqual([p for _, p, _ in got], ["a range of eight to twelve thousand dollars"])

    def test_no_visit_from_a_refusal(self):
        self.assertEqual(recap.items(["I can't do Thursday."]), [])

    def test_nothing_collected_means_no_recap(self):
        self.assertEqual(recap.items(["Yes.", "Hello?"]), [])
        self.assertIsNone(recap.recap_line([]))

    def test_the_items(self):
        got = recap.items(["Thursday at noon works.", "The trip charge is $75.", "About 4,500 dollars for the job.",
                           "We subcontract the roofing.", "It's mike@acme.com."])
        self.assertEqual([p for _, p, _ in got], ["a visit Thursday at noon", "a fee of $75", "a price of 4,500 dollars",
                                                  "a subcontractor", "email mike at acme dot com"])


class TestCalleeEmail(unittest.TestCase):
    def call(self, sentence):
        sim = opened(Sim(texts={1: "Hello?", 2: "Sure, it's mike@acme.com."},
                         brain=lambda n: say("What email should we use?") if n == 1 else say(sentence, "Thank you."),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        sim.speak(7500, 8800, 2)
        sim.run(16000)
        return sim

    def test_the_callees_own_email_may_be_read_back(self):
        sim = self.call("Your email is mike@acme.com.")
        self.assertIn("Your email is mike@acme.com.", sim.tts.spoken)
        self.assertEqual(sim.session.dropped_by, {})

    def test_another_email_is_still_dropped(self):
        sim = self.call("You can also write to owner@gmail.com.")
        self.assertNotIn("You can also write to owner@gmail.com.", sim.tts.spoken)
        # dropped each time the model says it (the quiet after "Thank you." asks the model once more: QUIET_NOTE)
        self.assertEqual(set(sim.session.dropped_by), {"email"})
        self.assertGreaterEqual(sim.session.dropped_by["email"], 1)

    def test_the_guard_helpers(self):
        self.assertEqual(emails_in("mike at acme dot com, or bob@x.org."), {"mike@acme.com", "bob@x.org"})
        # the ear's mixed form, spoken "at" with a written dot (live laptop call m1202-solo-linux-6)
        self.assertEqual(emails_in("jobs at example.com."), {"jobs@example.com"})
        self.assertEqual(emails_in("jobs at example.com"), {"jobs@example.com"})
        # live call m1203-solo-linux-10: the ear put a comma after each spoken part
        self.assertEqual(emails_in("Sure, it's jobs, at, example, dot com."), {"jobs@example.com"})
        self.assertEqual(emails_in("jobs at example, dot com"), {"jobs@example.com"})
        self.assertIsNone(forbidden(mask_emails("Got it, jobs at example dot com.", {"jobs@example.com"})))
        self.assertEqual(emails_in("We are at home, so call us."), set())
        self.assertIsNone(forbidden(mask_emails("Your email is mike@acme.com?", {"mike@acme.com"})))
        self.assertEqual(forbidden(mask_emails("Mail owner@gmail.com and mike@acme.com.", {"mike@acme.com"})), "email")
        # a misheard local part corrected by the model, at the same domain, may be read back; another address may not
        self.assertIsNone(forbidden(mask_emails("Got it, jobs at example dot com.", {"jox@example.com"})))
        self.assertEqual(forbidden(mask_emails("Write to jobs@example.org.", {"jox@example.com"})), "email")
        self.assertEqual(forbidden(mask_emails("Write to else.test@other.test.", {"bob@other.test"})), "email")


class TestListenFirstShape(unittest.TestCase):
    """As sparephone talk runs a call (listen_first, first_question, facts, a callback line)."""

    def test_repair_then_recap_then_callback(self):
        from test_voice_listen_first import DAVE, lf
        from test_voice_session import FQ_SAID
        sim = lf({1: DAVE, 2: "Sure, go ahead.", 3: "", 4: "Yes, Thursday at noon, no fee, our own crew."},
                 )
        sim.brain.script = lambda n: say("Abe will confirm.", end=True)
        sim.speak(1000, 2500, 1)
        sim.start()
        until(sim, lambda s: s.session._opening_done and s.state == "listening", 12000)
        sim.speak(sim.ms + 300, sim.ms + 1200, 2)
        until(sim, lambda s: FQ_SAID in s.tts.spoken and s.state == "listening" and s.session.sp is None, sim.ms + 12000)
        t = sim.ms + 500
        sim.speak(t, t + 500, 3)                          # the answer to the description comes back empty
        self.assertIsNotNone(until(sim, lambda s: REPAIR_LINE in s.tts.spoken, t + 2600))
        until(sim, lambda s: s.state == "listening" and s.session.sp is None, t + 8000)
        t = sim.ms + 500
        sim.speak(t, t + 2000, 4)
        sim.run(t + 30000)
        self.assertEqual(sim.tts.spoken[-2:], ["To recap: a visit Thursday at noon, no fee, your own crew. Pat will confirm.",
                                               CALLBACK])
        self.assertNotIn("Example Lane", sim.tts.spoken[-2])


if __name__ == "__main__":
    unittest.main()


RECAP = ("So to recap, about ten thousand dollars as a ballpark, no visit fee, and a visit Thursday at noon "
         "with your own crew. Abe will confirm the visit time with you.")


class TestEndingWithoutEndCall(unittest.TestCase):
    """An owner test call (2026-12-01, call 4): the model's last reply was the recap, with no end_call, then 18.7 s of
    dead air until the callee spoke, and the callee hung up without the callback line. A recap that asks nothing is
    now a held end_call that asks nothing; any other reply that asks nothing ends the call after QUIET_END_S of quiet."""

    def call(self, last, texts=None):
        """The callee answers the first question; the model's second reply is `last`, with no end_call."""
        sim = opened(Sim(texts={1: "Hello?", 2: "Thursday at noon, no fee, about ten thousand dollars, my own crew.",
                                **(texts or {})},
                         brain=lambda n: say("What day works for a visit?") if n == 1 else say(last),
                         brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        until(sim, lambda s: len(s.session.turns) >= 1 and s.session.turns[0].outcome == "spoken", 12000)
        t = until(sim, lambda s: s.state == "listening", 20000)
        sim.speak(t + 800, t + 2800, 2)
        until(sim, lambda s: len(s.session.turns) >= 2 and s.session.turns[1].outcome == "spoken", t + 20000)
        return sim, t + 2800

    def test_a_recap_with_no_end_call_gets_the_callback_at_once(self):
        sim, after = self.call(RECAP)
        sim.run(sim.ms + 15000)
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        self.assertEqual((sim.state, sim.session.end_reason, sim.session.callback_said),
                         ("ended", "model_end_call_unanswered", True))
        b = bursts(sim, after)
        self.assertLessEqual(b[-1][0] - b[-2][1], 1000 + sim.cfg.lead_ms, "not 18.7 s of dead air")
        self.assertNotIn(sim.cfg.still_there_line, sim.tts.spoken)
        self.assertFalse(sim.session.recap_said, "the model's recap counts: no second, code recap")

    def test_a_reply_naming_the_callees_facts_is_a_recap_too(self):
        sim, after = self.call("Thursday at noon with no visit fee, and Abe will confirm with you.")
        sim.run(sim.ms + 15000)
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        b = bursts(sim, after)
        self.assertLessEqual(b[-1][0] - b[-2][1], 1000 + sim.cfg.lead_ms)

    def test_a_question_after_the_recap_keeps_the_call(self):
        sim, after = self.call(RECAP, texts={3: "Wait, what was the address again?"})
        t = until(sim, lambda s: s.state == "listening", sim.ms + 20000)
        sim.speak(t + 100, t + 1500, 3)                   # begun inside the FINAL_GAP_S window
        sim.run(t + 8000)
        self.assertEqual(len(sim.brain.calls), 3, "the question reached the model")

    def test_quiet_after_a_statement_ends_with_the_callback_after_four_seconds(self):
        sim, after = self.call("Got it, thanks, I'll pass that to Abe.")
        sim.run(sim.ms + 30000)
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        self.assertNotIn(sim.cfg.still_there_line, sim.tts.spoken)
        self.assertTrue(sim.session.recap_said, "the model recapped nothing: code says the recap, then the callback")
        b = bursts(sim, after)
        gap = b[1][0] - b[0][1]                           # the model's reply to the code recap
        self.assertGreaterEqual(gap, 4000)
        self.assertLessEqual(gap, 4000 + sim.cfg.drain_ms + sim.cfg.lead_ms + 1000)

    def test_the_reply_after_the_quiet_nudge_loses_its_goodbye(self):
        sim, after = self.call("Got it, I'll pass that to Abe.")
        sim.brain.script = lambda n: say("Got it, I'll pass that to Abe.", "Thank you, goodbye.")   # the nudge's reply
        sim.run(sim.ms + 30000)
        self.assertEqual(sim.tts.spoken[-3], "Got it, I'll pass that to Abe.")
        self.assertTrue(sim.tts.spoken[-2].startswith("To recap:"))
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)
        self.assertNotIn("Thank you, goodbye.", sim.tts.spoken)

    def test_a_nudge_reply_that_asks_keeps_its_thanks(self):
        # review finding: a question after the nudge arms no quiet end, so no code recap follows and the thanks stays
        sim, after = self.call("Got it, I'll pass that to Abe.")
        sim.brain.script = lambda n: say("What day works for the visit?", "Thank you.")
        sim.run(sim.ms + 30000)
        self.assertIn("Thank you.", sim.tts.spoken)
        self.assertEqual(sim.session.guard_stats()["sign_offs_dropped"], 0)

    def test_the_callee_speaking_in_the_quiet_window_keeps_the_call(self):
        sim, after = self.call("Got it, thanks, I'll pass that to Abe.", texts={3: "One more thing about the permit."})
        t = until(sim, lambda s: s.state == "listening", sim.ms + 20000)
        sim.speak(t + 2500, t + 4000, 3)
        sim.run(t + 10000)
        self.assertEqual(len(sim.brain.calls), 3)
        self.assertNotIn(CALLBACK, sim.tts.spoken)

    def test_a_reply_that_invites_more_or_asks_never_arms_the_quiet_end(self):
        for last in ("Take your time, I'll wait.", "Tell me more.", "Which day works best for you?"):
            with self.subTest(last):
                sim, after = self.call(last)
                sim.run(sim.ms + 12000)
                self.assertNotIn(CALLBACK, sim.tts.spoken)


class TestReviewFindings(unittest.TestCase):
    """Five bugs an independent review found in the 2026-12-01 changes, each reproduced first."""

    def statement_call(self, last="Got it, thanks, I'll pass that to Abe.", texts=None):
        return TestEndingWithoutEndCall.call(self, last, texts)

    def test_a_join_after_a_note_keeps_the_callees_earlier_answer(self):
        # UNCLEAR_NOTE (and QUIET_NOTE) went through _commit(note=True) without moving _commit_log_at: a join after it
        # deleted the callee's previous answer from the transcript
        from sparephone.voice.session import REPAIR_LINE

        def brain(n):
            return [say(QUESTION), say("What is your fee?"), say("Thanks.", delay=5.0)][n - 1] if n <= 3 else say("Got it.")
        sim = opened(Sim(texts={1: "Hello?", 2: "Yes, fully insured.", 3: "", 4: "", 5: "", 6: "hang on, it's Tuesday"},
                         brain=brain, brief=a_brief(callback_line=CALLBACK)))
        sim.speak(3100, 3800, 1)
        until(sim, lambda s: s.session.turns and s.session.turns[0].outcome == "spoken", 12000)
        t = sim.ms + 700
        sim.speak(t, t + 600, 2)
        until(sim, lambda s: len(s.brain.calls) == 2, t + 6000)
        until(sim, lambda s: s.state == "listening" and s.session.sp is None, t + 10000)
        for n in (3, 4):
            t = sim.ms + 700
            sim.speak(t, t + 500, n)
            until(sim, lambda s, k=n - 2: s.tts.spoken.count(REPAIR_LINE) == k, t + 6000)
            until(sim, lambda s: s.state == "listening" and s.session.sp is None, t + 8000)
        t = sim.ms + 700
        sim.speak(t, t + 500, 5)
        until(sim, lambda s: len(s.brain.calls) == 3, t + 10000)
        t = sim.ms + 100
        sim.speak(t, t + 900, 6)                          # joins while the model thinks about the note
        until(sim, lambda s: len(s.brain.calls) == 4, t + 10000)
        self.assertIn(("callee", "Yes, fully insured."), [(e["who"], e["text"]) for e in sim.session.transcript_log])

    def test_a_dropped_click_does_not_cancel_the_quiet_end(self):
        from test_voice_session import debug_records
        sim, after = self.statement_call()
        recs = debug_records(sim)
        t = until(sim, lambda s: s.state == "listening" and s.session.sp is None, sim.ms + 20000)
        sim.speak(t + 1500, t + 1680, 9)                  # 180 ms: a turn starts, then is dropped as noise
        sim.run(t + 8000)
        self.assertIn("quiet_nudge", [k for k, f in recs], "the quiet after the statement still reached the model")

    def test_a_detach_rearms_the_quiet_end_whole(self):
        from test_voice_session import debug_records
        sim, after = self.statement_call()
        recs = debug_records(sim)
        t = until(sim, lambda s: s.state == "listening" and s.session.sp is None, sim.ms + 20000)
        sim.run(t + 1000)
        sim.line.detached = True
        sim.run(t + 6000)                                 # the deadline passes while detached
        sim.line.detached = False
        back = sim.ms
        sim.run(back + 1000)
        self.assertNotIn("quiet_nudge", [k for k, f in recs], "not at once on the reattach")
        sim.run(back + 6000)
        self.assertIn("quiet_nudge", [k for k, f in recs], "QUIET_END_S after the audio came back")

    def test_an_answer_that_repeats_the_questions_words_is_heard_not_dropped_as_echo(self):
        import test_voice_session as TS
        case = TS.TestTailHandover()
        end = case.reply_end()
        sim, recs = case.sim("Free for next month works.")
        sim.speak(end - 700, end - 100, 2)
        sim.run(end + 8000)
        self.assertNotIn("tail_echo_dropped", [k for k, f in recs])
        self.assertEqual(len(sim.brain.calls), 2)

    def test_echo_that_cancelled_the_final_window_still_gets_the_callback(self):
        # a run handed over from under the recap cancelled the FINAL_GAP_S window (final_window_turn), then was dropped
        # as the recap's own words: the owed callback was never said and the call sat in "Are you still there?"
        def mk(texts):
            sim = opened(Sim(texts={1: "Hello?", 2: "Thursday at noon, no fee, about ten thousand dollars, my own crew.",
                                    **texts},
                             brain=lambda n: say("What day works for a visit?") if n == 1 else say(RECAP),
                             brief=a_brief(callback_line=CALLBACK)))
            sim.speak(3100, 3800, 1)
            until(sim, lambda s: len(s.session.turns) >= 1 and s.session.turns[0].outcome == "spoken", 12000)
            t = until(sim, lambda s: s.state == "listening", 20000)
            sim.speak(t + 800, t + 2800, 2)
            return sim, t
        sim, t = mk({})
        until(sim, lambda s: len(s.session.turns) >= 2 and s.state == "speaking" and s.session.sp is not None
              and s.session.sp.kind == "reply", t + 20000)
        end = until(sim, lambda s: s.state != "speaking", t + 30000)   # the recap's last frame written
        sim2, _ = mk({3: "Abe will confirm the visit time with you."})
        sim2.speak(end - 700, end - 100, 3)                             # its echo, under the recap's tail
        sim2.run(end + 40000)
        self.assertEqual(sim2.tts.spoken[-1], CALLBACK)
        self.assertNotIn(sim2.cfg.still_there_line, sim2.tts.spoken)


class TestNoEarlyEnd(unittest.TestCase):
    """Live call m1202-solo-pro-local-1 (a local model on CPU): after four turns the callee's turn was misheard as
    "Thanks, everybody.", the model said "The owner will be in touch." with end_call, and the call ended at 88 s with
    almost nothing of the brief's collect list gathered. Such an end_call is now dropped once: the call goes on."""
    COLLECT = ["visit day", "site visit fee", "own crew", "price range"]

    def call(self, last_turn, answer="Yes, it needs a visit.", collect=None, later=None):
        def brain(n):
            if n == 1:
                return say("Can you tell me about the job?")
            if n == 2:
                return say("When could you visit?")
            if n == 3:
                return say("The owner will be in touch.", end=True)
            return later(n) if later else say("Abe will confirm.", end=True)
        sim = opened(Sim(texts={1: "Hello?", 2: answer, 3: last_turn}, brain=brain,
                         brief=a_brief(callback_line=CALLBACK, collect=collect or self.COLLECT)))
        sim.speak(3100, 3800, 1)
        for i in (2, 3):
            t = until(sim, lambda s, i=i: len(s.session.turns) >= i - 1 and s.session.turns[i - 2].outcome == "spoken"
                      and s.state == "listening", 60000)
            sim.speak(t + 500, t + 1500, i)
        return sim

    def test_an_early_end_on_a_short_unclear_turn_is_dropped_once(self):
        from sparephone.voice.session import QUIET_NOTE
        sim = self.call("Thanks, everybody.")
        until(sim, lambda s: len(s.brain.calls) == 4, sim.ms + 30000)
        self.assertEqual(len(sim.brain.calls), 4, "the call went on: the model was asked again")
        self.assertEqual(sim.brain.calls[3][1][-1]["content"], QUIET_NOTE)
        self.assertEqual(sim.session.end_calls_suppressed, 1)
        sim.run(sim.ms + 30000)                           # the second end_call is honored: never trapped
        self.assertEqual((sim.state, sim.session.end_reason), ("ended", "model_end_call"))
        self.assertEqual(sim.tts.spoken[-1], CALLBACK)

    def test_only_once_a_call(self):
        # the callee speaks again after the dropped reply, as short and unclear: the model's second end_call is honored
        sim = self.call("Thanks, everybody.")
        sim.stt.texts[4] = "Okay, thanks."
        t = until(sim, lambda s: len(s.session.turns) >= 3 and s.session.turns[2].outcome == "spoken"
                  and s.state == "listening", sim.ms + 20000)
        sim.speak(t + 500, t + 1500, 4)
        sim.run(sim.ms + 30000)
        self.assertEqual(sim.brain.calls[3][1][-1]["content"], "Okay, thanks.")
        self.assertEqual((sim.state, sim.session.end_reason, len(sim.brain.calls)), ("ended", "model_end_call", 4))
        self.assertEqual(sim.session.end_calls_suppressed, 1)

    def test_the_dropped_replys_goodbye_is_not_said(self):
        sim = opened(Sim(texts={1: "Hello?", 2: "Yes, it needs a visit.", 3: "Thanks, everybody."},
                         brain=lambda n: [say("Can you tell me about the job?"), say("When could you visit?"),
                                          say("The owner will be in touch.", "Thank you, goodbye.", end=True)][n - 1]
                         if n <= 3 else say("What day works for a visit?"),
                         brief=a_brief(callback_line=CALLBACK, collect=self.COLLECT)))
        sim.speak(3100, 3800, 1)
        for i in (2, 3):
            t = until(sim, lambda s, i=i: len(s.session.turns) >= i - 1 and s.session.turns[i - 2].outcome == "spoken"
                      and s.state == "listening", 60000)
            sim.speak(t + 500, t + 1500, i)
        until(sim, lambda s: len(s.brain.calls) == 4, sim.ms + 30000)
        self.assertEqual(len(sim.brain.calls), 4)
        self.assertNotIn("Thank you, goodbye.", sim.tts.spoken)
        self.assertNotIn("goodbye", sim.session.history[-2]["content"].lower())

    def test_a_clear_leave_is_honored_at_once(self):
        for turn in ("Okay, bye.", "Please stop calling me.", "You have the wrong number.", "Not interested.",
                     "Sorry, I have to go."):
            with self.subTest(turn):
                sim = self.call(turn)
                sim.run(sim.ms + 30000)
                self.assertEqual((sim.state, sim.session.end_reason, len(sim.brain.calls)),
                                 ("ended", "model_end_call", 3))
                self.assertEqual(sim.session.end_calls_suppressed, 0)

    def test_a_covered_brief_or_a_one_item_brief_ends_as_before(self):
        for kw in ({"answer": "Thursday at noon, no fee, our own crew, about ten thousand dollars."},
                   {"answer": "Thursday at noon works."}, {"collect": ["rent"]}):
            with self.subTest(kw):
                sim = self.call("Okay, thanks.", **kw)
                sim.run(sim.ms + 30000)
                self.assertEqual((sim.state, sim.session.end_reason, len(sim.brain.calls)),
                                 ("ended", "model_end_call", 3))
                self.assertEqual(sim.session.end_calls_suppressed, 0)
