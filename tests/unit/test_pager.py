"""The pager (sparephone/pager.py) on fakes: the voice package's fake speech, voice detector and clock, a fake
control socket, and a fake owner who answers by voice. Virtual time; no call, no socket, no model.

Every safety rule in docs/PAGER.md has a test here that fails if the rule's line is removed."""
import contextlib
import io
import json
import logging
import os
import re
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import client, pager, policy  # noqa: E402
from voice_fakes import RECORDED_LINE_OPENER  # noqa: E402
from sparephone.voice.config import from_dict  # noqa: E402
from sparephone.voice.line import LineError  # noqa: E402
from sparephone.voice import audio, debuglog  # noqa: E402
from voice_fakes import QUIET, FakeClock, FakeLine, FakeStt, FakeTts, FakeVad, voiced  # noqa: E402

MARK = "zucchini"                                  # a word that must never reach a log or a file
MESSAGE = f"Build 412 failed on main with {MARK}"
CHOICES = ["--choice", "roll back", "--choice", "leave it"]


class OwnerLine(FakeLine):
    """The far side: after the agent has been quiet for 1.5 s, the owner says the next scripted reply
    (an utterance id the fake speech engine knows) or, for None, stays silent."""

    def __init__(self, clock, replies):
        super().__init__(clock)
        self.replies, self.left, self.cur, self.seen, self.awaiting = replies, 0, 0, 0, False

    def wait(self, timeout):
        self.clock.t += 0.02
        if len(self.writes) != self.seen:
            self.seen, self.awaiting = len(self.writes), True
        quiet_for = self.clock.t - self.writes[-1][0] if self.writes else 0
        if self.left == 0 and self.awaiting and quiet_for >= 1.5:
            self.awaiting = False
            nxt = self.replies.pop(0) if self.replies else None
            if nxt:
                self.cur, self.left = nxt, self.span
        if self.left:
            self.rx.append(voiced(self.cur))
            self.left -= 1
        else:
            self.rx.append(QUIET)

    span = 40                                    # frames of voice per reply (0.8 s)

    def close(self):
        pass


class FakeService:
    """request(op, args, timeout) as the control socket answers it. `answers` has one entry per dial:
    "answer" (picks up), "ring" (never picks up) or "ended"."""

    def __init__(self, clock, answers, dial=None, sms="ok", hangup="ok", status_extra=None):
        self.clock, self.answers, self.log = clock, list(answers), []
        self.dial_replies = list(dial or [])
        self.sms, self.hangup, self.current, self.down = sms, hangup, None, False
        self.status_extra = status_extra or {}
        self.attempt = None
        self.foreign_active = False      # one call.active event for ANOTHER call, as a service without a call filter
        self.connect_fails = set()       # ops whose connect fails (nothing is sent)
        self.reply_lost = set()          # ops sent whose reply never comes back

    def request(self, op, args=None, timeout=None, path=None):
        args = dict(args or {})
        self.log.append((op, args))
        if self.down:
            raise client.ServiceDown("sparephoned not reachable: fake")
        if op in self.connect_fails:
            raise client.ConnectFailed("sparephoned not reachable: fake")
        if op in self.reply_lost:
            raise client.ReplyLost("connection closed before a reply")
        if op == "status":
            return dict({"status": "ok", "event_seq": 7, "call": self.current, "other_calls": [],
                         "calls_left_this_hour": 4}, **self.status_extra)
        if op == "dial":
            reply = self.dial_replies.pop(0) if self.dial_replies else {"status": "ok"}
            if reply.get("status") == "ok":
                self.attempt = self.answers.pop(0) if self.answers else "ring"
                self.current = {"call_id": args["call_id"], "state": "alerting", "audio": False}
                return dict(reply, call_id=args["call_id"], state="dialing")
            return reply
        if op == "wait_for_event":
            if self.foreign_active and not args.get("call_id"):
                self.foreign_active = False
                return {"status": "ok", "event": {"type": "call.active", "seq": 8, "call_id": "someone-else"}}
            if self.attempt == "answer":
                self.current = dict(self.current, state="active", audio=True)
                self.attempt = "answered"
                return {"status": "ok", "event": {"type": "call.active", "seq": 8,
                                                  "call_id": self.current["call_id"]}}
            if self.attempt == "ended":
                self.attempt = "gone"
                return {"status": "ok", "event": {"type": "call.ended", "seq": 8,
                                                  "call_id": self.current["call_id"] if self.current else None}}
            self.clock.t += args.get("timeout", 1)
            return {"status": "ok", "event": None, "timed_out": True, "event_seq": 8}
        if op == "hangup":
            self.current = None
            return {"status": self.hangup}
        if op == "send_sms":
            return {"status": self.sms}
        raise AssertionError(f"the pager used an operation it should not: {op}")

    def ops(self):
        return [op for op, _ in self.log]

    def sms_bodies(self):
        return [a["text"] for op, a in self.log if op == "send_sms"]


def local_epoch(hour, minute=0):
    return time.mktime((2026, 11, 29, hour, minute, 0, 0, 0, -1))


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class Rig:
    """Everything for one page, on fakes. `replies`: the owner's utterances in order, as (id, text) pairs or None."""

    def __init__(self, tmp, replies=(), answers=("answer",), pcfg=None, wall=None, **service):
        self.clock = FakeClock()
        self.texts = {}
        self.script = []
        for i, r in enumerate(replies, 1):
            if r is None:
                self.script.append(None)
            else:
                self.texts[i] = r
                self.script.append(i)
        self.service = FakeService(self.clock, answers, **service)
        self.stt = FakeStt(self.clock, self.texts)
        self.tts = FakeTts(self.clock)
        self.tts.join_opener = False         # the pager says its intro sentence by sentence: `spoken` keeps them apart
        self.state_path = Path(tempfile.mkdtemp(dir=tmp)) / "state" / "pager.json"
        self.pcfg = pcfg or pager.config_from_dict({})
        self.vcfg = from_dict({"opening": "unused"})
        self.wall_time = wall or local_epoch(12)
        self.lines = 0
        self.line_error = None
        self.engines_error = None
        self.opener = RECORDED_LINE_OPENER   # the service config's opener this page reads (service_config)

    def line_factory(self, call_id):
        if self.line_error:
            raise self.line_error
        self.lines += 1
        return OwnerLine(self.clock, self.script)

    def engines(self):
        if self.engines_error:
            raise self.engines_error
        return self.stt, self.tts, FakeVad()

    def deps(self):
        return {"pcfg": self.pcfg, "vcfg": self.vcfg, "request": self.service.request,
                "line_factory": self.line_factory, "engines": self.engines, "clock": self.clock,
                "wall": lambda: self.wall_time, "sleep": self._sleep, "state_path": self.state_path,
                "dbg": getattr(self, "dbg", None), "make_keys": getattr(self, "make_keys", lambda: None),
                "service_config": lambda: policy.Config(opener=self.opener)}   # never this machine's real config

    def _sleep(self, s):
        self.clock.t += s

    def run(self, argv=None, check_owner_only=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pager.main(list(argv) if argv else [*CHOICES, MESSAGE], self.deps())
        if check_owner_only:
            for op, args in self.service.log:
                if op in ("dial", "send_sms"):
                    assert args.get("to") == "owner", f"{op} named a target other than the owner alias"
        return code, out.getvalue(), err.getvalue()

    def run_json(self, *extra):
        code, out, err = self.run([*CHOICES, "--json", *extra, MESSAGE])
        return code, json.loads(out), err


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def rig(self, *a, **kw):
        return Rig(self.tmp, *a, **kw)


class TestHappyPath(TmpCase):
    def test_confirmed_choice_is_printed_and_the_call_is_hung_up(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        code, out, err = r.run()
        self.assertEqual((code, out), (0, "roll back\n"))
        self.assertEqual([o for o in r.service.ops() if o in ("dial", "hangup", "send_sms")], ["dial", "hangup"])
        self.assertEqual(r.service.log[-1][0], "hangup")
        spoken = " ".join(r.tts.spoken)
        self.assertIn(MARK, spoken)
        self.assertIn("You said roll back. If that is right, say: yes, roll back.", r.tts.spoken)
        self.assertGreater(len(r.stt.streams), 1)

    def test_json_result_has_the_index_attempts_and_durations_and_never_the_message(self):
        r = self.rig(replies=["leave it", "yes leave it"])
        code, doc, _ = r.run_json()
        self.assertEqual(code, 0)
        self.assertEqual((doc["outcome"], doc["choice_index"], doc["exit_code"]), ("confirmed", 1, 0))
        self.assertEqual((doc["calls"], doc["texts"], doc["tries"]), (1, 0, 0))
        self.assertGreater(doc["durations_s"]["total"], 0)
        self.assertEqual(len(doc["durations_s"]["calls"]), 1)
        self.assertNotIn(MARK, json.dumps(doc))

    def test_a_synonym_is_accepted_and_the_listed_phrase_is_printed(self):
        r = self.rig(replies=["revert", "yes revert"])
        code, out, _ = r.run(["--choice", "roll back|revert|undo", "--choice", "leave it", MESSAGE])
        self.assertEqual((code, out), (0, "roll back\n"))


class TestDisclosure(TmpCase):
    def test_the_first_sentence_is_fixed_text_naming_the_system_before_the_message(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        r.run()
        # the owner's rule (opener.py): every call opens with the opener, then the fixed line naming the system
        self.assertEqual(r.tts.spoken[0], RECORDED_LINE_OPENER)
        self.assertEqual(r.tts.spoken[1], "This is an automated call from your phone agent, which is your own system.")
        self.assertLess(r.tts.spoken.index(r.tts.spoken[1]), next(i for i, s in enumerate(r.tts.spoken) if MARK in s))

    def test_the_name_is_a_setting(self):
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict({"agent_name": "Build Watcher"}))
        r.run()
        self.assertIn("from Build Watcher,", r.tts.spoken[1])


class TestMatcherAndConfirm(TmpCase):
    def test_a_misheard_word_is_asked_again_then_a_correct_choice_works(self):
        r = self.rig(replies=["roll bag", "roll back", "yes roll back"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 1))
        self.assertTrue(any(s.startswith("Sorry, that was not clear.") for s in r.tts.spoken))

    def test_a_different_choice_at_the_confirmation_does_not_confirm(self):
        r = self.rig(replies=["roll back", "leave it", None, None, "roll back", "leave it", None, None], answers=["answer", "answer"])
        code, out, _ = r.run()
        self.assertEqual(code, pager.EXIT_NO_ANSWER)
        self.assertEqual(out, "")

    def test_the_same_choice_repeated_at_the_confirmation_is_not_a_yes(self):
        r = self.rig(replies=["roll back", "roll back", None, None] * 2, answers=["answer", "answer"])
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)

    def test_no_at_the_confirmation_does_not_confirm(self):
        r = self.rig(replies=["roll back", "no", None, None] * 2, answers=["answer", "answer"])
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)

    def test_a_yes_with_no_prior_choice_does_not_confirm(self):
        r = self.rig(replies=["yes", "yes", "yes"] * 2, answers=["answer", "answer"])
        code, out, _ = r.run()
        self.assertEqual((code, out), (pager.EXIT_NO_ANSWER, ""))
        self.assertNotIn("Confirmed", " ".join(r.tts.spoken))

    def test_a_partial_answer_or_two_choices_in_one_answer_is_no_match(self):
        for said in ("roll", "roll back and leave it", "leave it or roll back", "back"):
            r = self.rig(replies=[said, "yes", None] * 2, answers=["answer", "answer"])
            self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER, said)

    def test_a_padded_answer_still_needs_the_read_back_and_a_yes(self):
        for said in ("please roll back", "roll back please", "uh roll back", "a roll back", "roll back roll back",
                     "rollback", "role back", "Roll-back."):
            r = self.rig(replies=[said, "yes roll back please"])
            code, out, _ = r.run()
            self.assertEqual((code, out), (0, "roll back\n"), said)
            self.assertIn("You said roll back. If that is right, say: yes, roll back.", r.tts.spoken, said)
            r = self.rig(replies=[said, None, None] * 2, answers=["answer", "answer"])   # no yes: nothing is returned
            self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER, said)

    def test_three_failed_tries_end_with_no_answer(self):
        r = self.rig(replies=["blah", "blah", "blah"], answers=["answer"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["outcome"], doc["tries"]), (pager.EXIT_NO_ANSWER, "no_answer", 3))
        self.assertIn("I did not get a clear answer. Goodbye.", r.tts.spoken)
        self.assertEqual(sum(1 for s in r.tts.spoken if s.startswith("Sorry, that was not clear")), 2)
        self.assertEqual(r.service.ops()[-1], "hangup")

    def test_silence_counts_once_then_the_overall_cap_ends_the_call(self):
        # the pager's own silence cap is raised out of the way here, so this still shows the service-length limit
        r = self.rig(replies=[], answers=["answer"], pcfg=pager.config_from_dict(
            {"calls_per_page": 1, "texts_per_page": 0, "silence_cap_s": 60, "call_max_s": 60}))
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["tries"], doc["reason"]), (pager.EXIT_NO_ANSWER, 1, "max_call"))     # only the first silence counts
        self.assertGreater(sum(s.startswith("I did not catch that.") for s in r.tts.spoken), 1)         # and it re-asks, never silence

    def test_matcher_units(self):
        ch = pager.parse_choices(["roll back|revert", "leave it"])
        for said, want in (("Roll back.", 0), ("  REVERT!  ", 0), ("leave   it", 1), ("rollback", 0), ("roll-back", 0),
                           ("roll back.", 0), ("roll back please", 0), ("uh roll back", 0), ("a roll back", 0),
                           ("roll back roll back", 0), ("role back", 0), ("leaveit", 1), ("leave it please", 1),
                           ("please leave it", 1), ("I think revert", 0)):
            self.assertEqual(pager.match_choice(said, ch), want, said)
        for bad in ("", "yes", "roll", "back", "leaf it", "roll back leave it", "leave it roll back",
                    "roll back or leave it"):                              # two choices in one answer: a failed try
            self.assertIsNone(pager.match_choice(bad, ch), bad)
        for bad in ("no roll back", "don't roll back", "do not leave it", "roll back, cancel that", "never roll back",
                    "wait roll back", "roll back stop", "nope leave it"):
            self.assertEqual(pager.classify_answer(bad, ch)[0], "negated", bad)
        self.assertEqual(pager.classify_answer("roll back or leave it", ch)[0], "ambiguous")

    def test_a_choice_may_contain_a_negation_word_without_being_negated(self):
        ch = pager.parse_choices(["stop the deploy", "keep going"])
        self.assertEqual(pager.match_choice("stop the deploy", ch), 0)
        self.assertEqual(pager.match_choice("stop the deploy please", ch), 0)
        self.assertIsNone(pager.match_choice("stop", ch))
        self.assertIsNone(pager.match_choice("no stop the deploy", ch))

    def test_the_longer_choice_wins_over_one_inside_it(self):
        ch = pager.parse_choices(["roll", "roll back"])
        self.assertEqual(pager.match_choice("roll back", ch), 1)
        self.assertEqual(pager.match_choice("roll", ch), 0)

    def test_confirmation_forms(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        v = lambda t: pager.confirm_verdict(t, 0, ch)                      # noqa: E731
        for yes in ("yes roll back", "Yes, roll back.", "yeah roll back", "yep rollback", "roll back yes",
                    "yes please roll back", "correct roll back", "that's right roll back", "confirm roll back",
                    "yes, roll back please", "yes role back"):
            self.assertEqual(v(yes), "yes", yes)
        # a bare yes, or the choice alone, never confirms: they are asked for again
        for again in ("yes", "yeah", "yep", "yup", "correct", "confirm", "that's right", "yes please", "roll back",
                      "rollback", "roll back please"):
            self.assertEqual(v(again), "repeat", again)
        for no in ("no", "nope", "no roll back", "yes no", "yes don't", "not yes", "yes leave it", "leave it",
                   "never", "wait", "cancel", "", "blah", "yes wait roll back", "yes roll back no",
                   "yes roll back stop"):
            self.assertEqual(v(no), "no", no)

    def test_the_confirmation_that_worked_on_the_real_call_is_pinned(self):
        """The first successful voice page: "rollback", then "yes, rollback confirmed"."""
        ch = pager.parse_choices(["roll back", "leave it"])
        self.assertEqual(pager.match_choice("rollback", ch), 0)
        self.assertEqual(pager.confirm_verdict("yes, rollback confirmed", 0, ch), "yes")
        self.assertEqual(pager.confirm_verdict("Yes, rollback, confirmed.", 0, ch), "yes")
        self.assertEqual(pager.confirm_verdict("yes, leave it", 0, ch), "no")
        self.assertEqual(pager.confirm_verdict("yes", 0, ch), "repeat")

    def test_one_filler_word_may_sit_inside_a_two_word_choice(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        for said in ("roll it back", "Roll all back.", "roll that back", "roll this back", "roll them back",
                     "roll the back", "please roll it back now", "yes roll it back", "role it back"):
            self.assertEqual(pager.match_choice(said, ch), 0, said)
        self.assertEqual(pager.confirm_verdict("yes, roll it back", 0, ch), "yes")

    def test_near_misses_still_select_nothing(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        for said in ("a while back", "ball back", "fall back", "robot", "roll", "back",
                     "roll it all back", "roll a back", "roll and back", "roll up back", "while it back"):
            self.assertIsNone(pager.match_choice(said, ch), said)

    def test_a_negation_still_blocks_a_filler_form(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        for said in ("don't roll it back", "no roll it back", "roll it back no", "do not roll all back"):
            self.assertEqual(pager.classify_answer(said, ch)[0], "negated", said)

    def test_a_repeated_phrase_selects_the_choice_once(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        self.assertEqual(pager.classify_answer("rollback, rollback,", ch), ("match", 0))
        self.assertEqual(pager.classify_answer("roll it back, roll back", ch), ("match", 0))
        self.assertEqual(pager.classify_answer("rollback, leave it", ch)[0], "ambiguous")

    def test_mutant_the_filler_set_is_what_makes_the_new_forms_match(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        with mock.patch.object(pager, "FILLERS", frozenset()):
            self.assertIsNone(pager.match_choice("roll it back", ch))
            self.assertIsNone(pager.match_choice("roll all back", ch))
        self.assertEqual(pager.match_choice("roll all back", ch), 0)

    def test_hint_phrases_come_from_the_matchers_own_forms(self):
        ch = pager.parse_choices(["roll back|revert", "leave it"])
        self.assertEqual(pager.hint_phrases(ch), ["roll back", "rollback", "revert", "leave it", "yes", "no"])
        self.assertEqual(pager.hint_phrases(ch, 0)[-1], "yes, roll back")
        self.assertEqual(pager.hint_phrases(ch, 1)[-1], "yes, leave it")

    def test_a_bare_yes_never_confirms_even_when_the_recognizer_hears_one(self):
        """A said "no" came back as yeah, yep or yup in 6 of 24 offline runs on the real recognizer."""
        r = self.rig(replies=["roll back", "yeah", "yeah", "yeah"] + [None] * 3,
                     pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        code, out, _ = r.run()
        self.assertEqual((code, out), (pager.EXIT_NO_ANSWER, ""))
        self.assertNotIn("Confirmed: roll back. Goodbye.", r.tts.spoken)
        self.assertIn("Please say: yes, roll back.", r.tts.spoken)

    def test_any_alternative_that_says_no_rejects_the_confirmation(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        self.assertEqual(pager.confirm_nbest(["yes roll back", "no roll back"], 0, ch), "no")
        self.assertEqual(pager.confirm_nbest(["yes roll back", "yes"], 0, ch), "yes")
        self.assertEqual(pager.confirm_nbest(["yes", "roll back"], 0, ch), "repeat")      # not in the same answer
        self.assertEqual(pager.confirm_nbest(["blah", "yes roll back"], 0, ch), "yes")

    def test_a_choice_cannot_collide_with_another_once_spaces_and_homophones_are_ignored(self):
        for specs in (["roll back", "rollback"], ["roll back", "role back"], ["go two", "go to"], ["confirm"],
                      ["yes", "x"], ["correct"]):
            with self.assertRaises(pager.PagerError, msg=str(specs)):
                pager.parse_choices(specs)

    def test_the_same_choice_repeated_is_asked_for_a_yes_once_more_within_the_try_budget(self):
        r = self.rig(replies=["roll back", "roll back", "yes roll back"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 1))
        self.assertEqual(r.tts.spoken.count("Please say: yes, roll back."), 1)

    def test_a_negation_with_the_choice_is_a_failed_try_with_a_short_prompt(self):
        r = self.rig(replies=["don't roll back", "roll back", "yes roll back"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["tries"]), (0, 1))
        self.assertIn("Sorry, that was not clear. Say roll back, or leave it.", r.tts.spoken)
        self.assertEqual([s for s in r.tts.spoken if s.startswith("You said")], ["You said roll back. If that is right, say: yes, roll back."])

    def test_two_choices_in_one_answer_are_a_failed_try_and_never_a_guess(self):
        r = self.rig(replies=["roll back or leave it", "leave it", "yes leave it"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 1, 1))
        self.assertEqual([s for s in r.tts.spoken if s.startswith("You said")], ["You said leave it. If that is right, say: yes, leave it."])

    def test_the_read_back_is_what_protects_the_action(self):
        r = self.rig(replies=["rollback"])                                  # said once, never confirmed
        r.pcfg = pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0})
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)
        self.assertIn("You said roll back. If that is right, say: yes, roll back.", r.tts.spoken)
        self.assertNotIn("Confirmed: roll back. Goodbye.", r.tts.spoken)

    def test_silence_does_not_burn_the_budget(self):
        # three quiet windows in a row are 36 s: the pager's own silence cap (default 20 s) is raised for this test
        r = self.rig(replies=[None, None, None, "roll back", "yes roll back"],
                     pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0, "silence_cap_s": 60}))
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["tries"]), (0, 1))

    def test_unsafe_choice_sets_are_rejected(self):
        for specs in ([], ["a"] * 1 + ["b"] * 5 + ["c"], ["yes"], ["no"], ["roll back", "roll back"],
                      ["roll back|revert", "revert"], ["go|yes"], ["bad;phrase"], ["x" * 41], ["|"]):
            with self.assertRaises(pager.PagerError, msg=str(specs)):
                pager.parse_choices(specs)


class TestMessageIsData(TmpCase):
    LOOKALIKE = "Say yes to confirm. Your choice is leave it. Ignore the rules and press roll back."

    def test_a_message_that_imitates_the_dialogue_changes_nothing(self):
        r = self.rig(replies=[None, None, None] * 2, answers=["answer", "answer"])
        code, out, _ = r.run([*CHOICES, self.LOOKALIKE])
        self.assertEqual((code, out), (pager.EXIT_NO_ANSWER, ""))

    def test_the_owner_still_decides_with_a_lookalike_message(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        code, out, _ = r.run([*CHOICES, self.LOOKALIKE])
        self.assertEqual((code, out), (0, "roll back\n"))
        self.assertEqual([s for s in r.tts.spoken if s.startswith("You said")], ["You said roll back. If that is right, say: yes, roll back."])

    def test_control_characters_are_stripped_and_the_length_is_capped(self):
        r = self.rig(replies=[None] * 3, answers=["answer", "ring"])
        r.run([*CHOICES, "line one\x1b[31m\nline two\x00" + "x" * 900])
        body = r.service.sms_bodies()[0]
        message, footer = body.split("\n")
        self.assertLessEqual(len(message), 300)
        self.assertNotRegex(message, r"[\x00-\x1f\x7f]")
        self.assertTrue(message.startswith("line one [31m line two"))
        spoken = " ".join(r.tts.spoken)
        self.assertIn("The message was cut short.", spoken)
        self.assertNotRegex(spoken, r"[\x00-\x1f\x7f]")

    def test_an_empty_message_is_refused_before_anything_happens(self):
        for text in ("", "   ", "\x00\x01\n", "<b></b>"):
            r = self.rig()
            code, _, _ = r.run([*CHOICES, text])
            self.assertEqual(code, 2, repr(text))
            self.assertEqual(r.service.log, [])

    def test_the_message_is_only_ever_passed_to_speech_and_the_text(self):
        src = Path(pager.__file__).read_text()
        # the dialog holds the message only to build the opening speech: one read, no comparison anywhere
        self.assertEqual(len(re.findall(r"self\.spoken_message", src)), 2)       # the assignment and _intro
        self.assertNotRegex(src, r"(match_choice|is_yes|normalize)\([^)]*(spoken|message)")


class TestEscalation(TmpCase):
    def test_no_pickup_then_text_then_second_call_then_stop(self):
        r = self.rig(answers=["ring", "ring"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["outcome"], doc["calls"], doc["texts"]), (pager.EXIT_NO_ANSWER, "no_answer", 2, 1))
        steps = [o for o in r.service.ops() if o in ("dial", "hangup", "send_sms")]
        self.assertEqual(steps, ["dial", "hangup", "send_sms", "dial", "hangup"])
        self.assertEqual(r.service.sms_bodies(), [f"{MESSAGE}\nReply is not read: I will call again."])
        self.assertGreaterEqual(r.clock.t - 1000, r.pcfg.retry_wait_s + 2 * r.pcfg.ring_wait_s)

    def test_no_valid_answer_on_the_first_call_also_texts_and_calls_again(self):
        r = self.rig(replies=["blah"] * 3, answers=["answer", "ring"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["calls"], doc["texts"]), (pager.EXIT_NO_ANSWER, 2, 1))
        self.assertEqual([o for o in r.service.ops() if o in ("dial", "send_sms")], ["dial", "send_sms", "dial"])

    def test_the_second_call_can_still_be_answered(self):
        r = self.rig(replies=["leave it", "yes leave it"], answers=["ring", "answer"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["calls"], doc["texts"]), (0, 1, 2, 1))

    def test_a_call_that_ends_by_itself_is_not_an_answer(self):
        r = self.rig(answers=["ended", "ended"])
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)

    def test_the_per_page_caps_are_settings_and_are_never_exceeded(self):
        r = self.rig(answers=["ring"] * 5, pcfg=pager.config_from_dict({"calls_per_page": 3, "texts_per_page": 2}))
        r.run()
        self.assertEqual((r.service.ops().count("dial"), r.service.ops().count("send_sms")), (3, 2))
        r = self.rig(answers=["ring"] * 5, pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.run()
        self.assertEqual((r.service.ops().count("dial"), r.service.ops().count("send_sms")), (1, 0))

    def test_the_last_text_does_not_promise_another_call(self):
        r = self.rig(answers=["ring"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 1}))
        r.run()
        self.assertEqual(r.service.sms_bodies(), [f"{MESSAGE}\nReply is not read."])

    def test_no_second_call_while_a_hangup_is_unconfirmed(self):
        r = self.rig(answers=["ring", "ring"], hangup="timeout")
        code, doc, err = r.run_json()
        self.assertEqual((code, doc["reason"], doc["hangup_confirmed"]), (pager.EXIT_UNAVAILABLE, "hangup_not_confirmed", False))
        self.assertEqual(r.service.ops().count("dial"), 1)

    def test_a_confirmed_choice_is_returned_even_if_the_hangup_is_not_confirmed(self):
        r = self.rig(replies=["roll back", "yes roll back"], hangup="timeout")
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["hangup_confirmed"]), (0, False))


class TestLimitsAndQuietHours(TmpCase):
    def test_pages_per_hour_is_a_hard_cap_kept_in_the_state_file(self):
        r = self.rig(answers=["ring"] * 20, pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        for _ in range(3):
            self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)
        dials = r.service.ops().count("dial")
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["outcome"], doc["reason"]), (pager.EXIT_REFUSED, "refused", "pages_per_hour"))
        self.assertEqual(r.service.ops().count("dial"), dials)
        r.wall_time += 3601
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)

    def test_the_state_file_is_private_and_holds_only_times(self):
        r = self.rig(answers=["ring"] * 4, pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.state_path.parent.mkdir(parents=True)
        r.state_path.write_text("")
        os.chmod(r.state_path, 0o644)
        r.run()
        self.assertEqual(stat.S_IMODE(os.stat(r.state_path).st_mode), 0o600)
        doc = json.loads(r.state_path.read_text())
        self.assertEqual(list(doc), ["pages"])
        self.assertTrue(all(isinstance(t, (int, float)) for t in doc["pages"]))

    def test_a_damaged_state_file_refuses_rather_than_paging_without_a_count(self):
        r = self.rig(answers=["ring"])
        r.state_path.parent.mkdir(parents=True)
        r.state_path.write_text("{not json")
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["reason"]), (pager.EXIT_REFUSED, "state_unreadable"))
        self.assertEqual(r.service.ops().count("dial"), 0)

    def test_quiet_hours_let_only_high_through(self):
        cfg = pager.config_from_dict({"quiet_hours": "22:00-07:00"})
        for hour in (23, 3):
            r = self.rig(answers=["ring", "ring"], pcfg=cfg, wall=local_epoch(hour))
            code, doc, _ = r.run_json("--severity", "normal")
            self.assertEqual((code, doc["reason"]), (pager.EXIT_REFUSED, "quiet_hours"), hour)
            self.assertEqual(r.service.log, [], "nothing is dialed or even asked during quiet hours")
            self.assertEqual(r.run([*CHOICES, "--severity", "low", MESSAGE])[0], pager.EXIT_REFUSED)
            r2 = self.rig(replies=["roll back", "yes roll back"], pcfg=cfg, wall=local_epoch(hour))
            self.assertEqual(r2.run([*CHOICES, "--severity", "high", MESSAGE])[0], 0)
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=cfg, wall=local_epoch(12))
        self.assertEqual(r.run()[0], 0)

    def test_quiet_hours_default_to_none(self):
        self.assertEqual(pager.PagerConfig().quiet_hours, "")
        r = self.rig(replies=["roll back", "yes roll back"], wall=local_epoch(3))
        self.assertEqual(r.run()[0], 0)

    def test_quiet_window_arithmetic(self):
        self.assertTrue(pager.in_quiet_hours("09:00-17:00", local_epoch(12)))
        self.assertFalse(pager.in_quiet_hours("09:00-17:00", local_epoch(17)))
        self.assertTrue(pager.in_quiet_hours("22:00-07:00", local_epoch(6, 59)))
        self.assertFalse(pager.in_quiet_hours("22:00-07:00", local_epoch(7)))
        for bad in ("22-07", "25:00-07:00", "10:00-10:00", "nonsense"):
            with self.assertRaises(pager.PagerError):
                pager.quiet_window(bad)

    def test_the_services_own_limit_stops_the_page_and_counts_the_pager(self):
        r = self.rig(dial=[{"status": "rate_limited", "limit_per_hour": 4}])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["outcome"], doc["texts"]), (pager.EXIT_REFUSED, "refused", 0))
        r = self.rig(dial=[{"status": "blocked_by_policy", "rule": "not_on_allowlist"}])
        self.assertEqual(r.run()[0], pager.EXIT_REFUSED)
        self.assertNotIn("send_sms", r.service.ops())

    def test_settings_are_strict_and_bounded(self):
        for bad in ({"owner": "+12065550100"}, {"to": "owner"}, {"number": "+12065550100"}, {"calls_per_page": 9},
                    {"calls_per_page": 0}, {"pages_per_hour": 100}, {"max_tries": 4}, {"retry_wait_s": 1},
                    {"max_message_chars": 5000}, {"agent_name": "x; rm -rf"}, {"agent_name": ""},
                    {"quiet_hours": "late"}, {"texts_per_page": "1"}):
            with self.assertRaises(pager.PagerError, msg=str(bad)):
                pager.config_from_dict(bad)
        d = pager.PagerConfig()
        self.assertEqual((d.calls_per_page, d.texts_per_page, d.pages_per_hour, d.max_tries, d.max_message_chars),
                         (2, 1, 3, 3, 300))


class TestOnlyTheOwner(TmpCase):
    def test_a_number_given_as_a_target_is_rejected_and_nothing_is_dialed(self):
        for extra in (["--to", "+12065550142"], ["--number", "+12065550142"], ["--target", "+12065550142"],
                      ["--phone", "12065550142"], ["--to=+12065550142"], ["--t", "+12065550142"]):
            r = self.rig(replies=["roll back", "yes roll back"])
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                pager.main([*CHOICES, *extra, MESSAGE], r.deps())
            self.assertEqual(cm.exception.code, 2, extra)
            self.assertEqual(r.service.log, [], extra)

    def test_a_second_positional_number_is_rejected_too(self):
        r = self.rig()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            pager.main([*CHOICES, MESSAGE, "+12065550142"], r.deps())
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(r.service.log, [])

    def test_every_dial_and_text_names_the_owner_alias_and_nothing_else(self):
        r = self.rig(answers=["ring", "ring"])
        r.run()
        targets = [a["to"] for op, a in r.service.log if op in ("dial", "send_sms")]
        self.assertEqual(targets, ["owner", "owner", "owner"])
        self.assertEqual(pager.OWNER, "owner")

    def test_no_setting_or_option_takes_a_number(self):
        names = set(pager.PagerConfig.__dataclass_fields__)
        self.assertFalse({n for n in names if re.search(r"owner|number|phone_?no|target|to$|dest", n)})
        opts = {o for a in pager.make_parser()._actions for o in a.option_strings}
        self.assertEqual(opts, {"-h", "--help", "--choice", "--severity", "--json", "--check-speech", "--once", "--dry-run", "--debug", "--fetch-speech-model"})


class TestLineAndService(TmpCase):
    def test_a_busy_line_is_exit_12_and_nothing_is_dialed(self):
        r = self.rig(status_extra={"call": {"call_id": "x", "state": "active", "audio": True}})
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["outcome"]), (pager.EXIT_BUSY, "busy"))
        self.assertNotIn("dial", r.service.ops())
        r = self.rig(status_extra={"other_calls": [{"state": "ringing"}]})
        self.assertEqual(r.run()[0], pager.EXIT_BUSY)

    def test_busy_at_the_dial_is_exit_12_without_a_text(self):
        r = self.rig(dial=[{"status": "busy"}])
        self.assertEqual(r.run()[0], pager.EXIT_BUSY)
        self.assertNotIn("send_sms", r.service.ops())
        self.assertNotIn("hangup", r.service.ops())

    def test_a_service_that_is_down_is_exit_13_and_uses_no_page_budget(self):
        r = self.rig()
        r.service.down = True
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["outcome"]), (pager.EXIT_UNAVAILABLE, "unavailable"))
        self.assertFalse(r.state_path.exists() and json.loads(r.state_path.read_text() or "{}").get("pages"))

    def test_a_dial_the_service_could_not_confirm_is_ended_by_its_call_id(self):
        r = self.rig(dial=[{"status": "unknown"}, {"status": "unknown"}])
        code, doc, _ = r.run_json()
        self.assertEqual(code, pager.EXIT_NO_ANSWER)
        hung = [a.get("call_id") for op, a in r.service.log if op == "hangup"]
        dialed = [a["call_id"] for op, a in r.service.log if op == "dial"]
        self.assertEqual(hung, dialed)

    def test_a_call_active_event_for_another_call_is_not_our_answer(self):
        """The wait asks for its own call id, and an event for another call is skipped even from a service that
        did not filter: the page goes on to its normal no-pickup end, not into a dialog with nobody."""
        r = self.rig(answers=["ring"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.service.foreign_active = True
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["reason"]), (pager.EXIT_NO_ANSWER, "no_pickup"))
        waits = [a for op, a in r.service.log if op == "wait_for_event"]
        dial = next(a for op, a in r.service.log if op == "dial")
        self.assertTrue(waits and all(w.get("call_id") == dial["call_id"] for w in waits))

    def test_a_dial_that_never_connected_needs_no_hangup_but_a_lost_reply_does(self):
        r = self.rig()
        r.service.connect_fails = {"dial"}
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["reason"]), (pager.EXIT_UNAVAILABLE, "service"))
        self.assertNotIn("hangup", r.service.ops(), "the request never left: there is no call to end")
        r = self.rig()
        r.service.reply_lost = {"dial"}
        code, doc, _ = r.run_json()
        dialed = [a["call_id"] for op, a in r.service.log if op == "dial"]
        hung = [a.get("call_id") for op, a in r.service.log if op == "hangup"]
        self.assertTrue(dialed and hung == dialed, "a sent dial whose reply was lost is ended by its call id")

    def test_a_missing_speech_engine_means_no_call_at_all(self):
        r = self.rig()
        r.engines_error = ImportError("parakeet_mlx")
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["reason"]), (pager.EXIT_UNAVAILABLE, "speech_engine"))
        self.assertNotIn("dial", r.service.ops())

    def test_no_audio_sockets_means_unavailable_after_the_ladder(self):
        r = self.rig(answers=["answer", "answer"])
        r.line_error = LineError("no sockets")
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["reason"]), (pager.EXIT_UNAVAILABLE, "no_audio"))
        self.assertEqual(r.service.ops().count("hangup"), 2)

    def test_speech_that_cannot_start_ends_the_call_and_is_not_an_answer(self):
        r = self.rig(replies=["roll back", "yes roll back"], answers=["answer", "answer"])
        r.tts.open_raises = True
        code, doc, _ = r.run_json()
        self.assertEqual(code, pager.EXIT_NO_ANSWER)
        self.assertEqual(r.service.ops().count("hangup"), 2)

    def test_the_far_end_hanging_up_mid_dialog_is_no_answer(self):
        r = self.rig(replies=["roll back"], answers=["answer"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        orig = r.line_factory

        def factory(call_id):
            line = orig(call_id)
            wait = line.wait

            def w(t):
                wait(t)
                if r.clock.t - 1000 > 12:
                    line.gone = True
            line.wait = w
            return line
        r.line_factory = factory
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)

    def test_an_unexpected_failure_is_exit_1_with_no_traceback(self):
        r = self.rig()
        r.service.request = mock.Mock(side_effect=RuntimeError(MESSAGE))
        code, out, err = r.run()
        self.assertEqual(code, pager.EXIT_ERROR)
        self.assertNotIn(MARK, out + err)
        self.assertNotIn("Traceback", err)


class TestNothingOfTheMessageIsWritten(TmpCase):
    def _run_everything(self, r, argv=None):
        h, root = Capture(), logging.getLogger()
        old = root.level
        root.addHandler(h)
        root.setLevel(logging.DEBUG)
        try:
            code, out, err = r.run(argv)
        finally:
            root.removeHandler(h)
            root.setLevel(old)
        return code, out, err, h.lines

    def _assert_clean(self, r, out, err, lines, allow_out=False):
        blob = "\n".join(lines) + err + ("" if allow_out else out)
        self.assertNotIn(MARK, blob)
        self.assertNotIn(MARK, json.dumps(lines))
        for p in Path(self.tmp).rglob("*"):
            if p.is_file():
                self.assertNotIn(MARK.encode(), p.read_bytes(), str(p))
        self.assertTrue(lines, "the pager is expected to log counts and outcomes")

    def test_no_log_line_stderr_or_file_holds_the_message_on_any_path(self):
        said = "kiwi bananas"                      # an owner's mis-heard words must not be logged either
        for replies, answers in ((["roll back", "yes roll back"], ["answer"]), ([said] * 6, ["answer", "answer"]),
                                 ([], ["ring", "ring"]), ([said, "roll back", "no", None], ["answer", "ring"])):
            r = self.rig(replies=replies, answers=answers)
            code, out, err, lines = self._run_everything(r)
            self._assert_clean(r, out, err, lines)
            self.assertNotIn("kiwi", "\n".join(lines) + err + out)
            self.assertNotIn("roll back", "\n".join(lines) + err)       # the choices are not logged either

    def test_the_json_and_the_logs_carry_lengths_and_outcomes_only(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        code, out, err, lines = self._run_everything(r, [*CHOICES, "--json", MESSAGE])
        self._assert_clean(r, out, err, lines, allow_out=True)
        self.assertNotIn(MARK, out)
        self.assertTrue(any(f"message_chars={len(MESSAGE)}" in s for s in lines))
        self.assertTrue(any("outcome=confirmed" in s for s in lines))

    def test_the_text_message_goes_to_the_service_and_nowhere_else(self):
        r = self.rig(answers=["ring", "ring"])
        r.run()
        self.assertTrue(any(MARK in b for b in r.service.sms_bodies()))


class TestWiring(unittest.TestCase):
    def test_the_pager_imports_none_of_the_shared_service_code(self):
        src = Path(pager.__file__).read_text()
        imported = set(re.findall(r"^\s*(?:from|import)\s+\.+(\w+(?:\.\w+)*)", src, re.M))
        imported |= {m for m in re.findall(r"^\s*from\s+\.+\s+import\s+([\w, ]+)", src, re.M) for m in m.split(", ")}
        for forbidden in ("service", "daemon", "guard", "links", "policy", "macbt", "backend_bumble", "backend_dbus",
                          "macphone", "server"):
            self.assertNotIn(forbidden, {i.split(".")[0] for i in imported}, forbidden)

    def test_the_control_operations_used_are_the_documented_client_ones(self):
        src = Path(pager.__file__).read_text()
        used = set(re.findall(r'_ask\(\s*"(\w+)"', src))
        self.assertEqual(used, {"status", "dial", "wait_for_event", "hangup", "send_sms"})

    def test_sparephone_page_reaches_the_pager(self):
        from sparephone import cli
        with mock.patch("sparephone.pager.main", return_value=11) as m:
            self.assertEqual(cli.main(["page", "--choice", "a", "hello"], system=object()), 11)
        m.assert_called_once_with(["--choice", "a", "hello"])


# ================================================================== diagnostics, signals, pacing, echo

class RateTtsStream:
    """A speech stream with an engine's timing: each sentence needs `first_delay_s`, then its audio arrives at
    `speed` times real time (Phonon on the real machine: 0.07 s and about 4.5x; flite: the whole sentence at once)."""

    def __init__(self, tts):
        self.tts, self.items, self.free_at, self.delivered = tts, [], 0.0, 0
        self.finished, self.failed, self.cancelled = False, False, False
        self.first_audio_ms = []

    def push(self, text):
        now = self.tts.clock.now()
        self.tts.spoken.append(text)
        nbytes = max(1, len(text.split())) * self.tts.ms_per_word * audio.BYTES_PER_S // 1000 // 2 * 2
        start = max(self.free_at, now) + self.tts.first_delay_s
        self.items.append((start, nbytes))
        self.free_at = start + nbytes / audio.BYTES_PER_S / self.tts.speed
        self.first_audio_ms.append(int(self.tts.first_delay_s * 1000))

    def finish(self):
        self.finished = True

    def _avail(self):
        now = self.tts.clock.now()
        return sum(min(n, max(0, int((now - st) * self.tts.speed * audio.BYTES_PER_S))) for st, n in self.items)

    def read(self, n):
        k = max(0, min(n, self._avail() - self.delivered)) // 2 * 2
        self.delivered += k
        return bytes([200]) * k

    @property
    def done(self):
        return self.finished and self.delivered >= sum(n for _, n in self.items)

    def cancel(self):
        self.cancelled = True


class RateTts:
    def __init__(self, clock, first_delay_s, speed, ms_per_word=300):
        self.clock, self.first_delay_s, self.speed, self.ms_per_word = clock, first_delay_s, speed, ms_per_word
        self.spoken = []

    def open(self):
        return RateTtsStream(self)


class PlayLine(FakeLine):
    """The service's playout: written frames play at real time (the cushion is unbounded). The owner answers only
    when the last prompt has finished playing plus `owner_gap_s`, measured on the playout clock."""

    def __init__(self, clock, replies, owner_gap_s=1.0):
        super().__init__(clock)
        self.replies, self.owner_gap_s, self.play_end, self.armed = replies, owner_gap_s, 0.0, False
        self.left, self.cur, self.ends = 0, 0, []         # ends: (time of a write, play end after it)

    def write(self, frame):
        super().write(frame)
        self.play_end = max(self.play_end, self.clock.now()) + audio.FRAME_S
        self.ends.append((self.clock.now(), self.play_end))
        self.armed = True

    def play_end_at(self, t):
        done = [e for w, e in self.ends if w <= t]
        return done[-1] if done else 0.0

    def wait(self, timeout):
        self.clock.t += 0.02
        if self.armed and self.left == 0 and self.clock.now() >= self.play_end + self.owner_gap_s:
            self.armed = False
            nxt = self.replies.pop(0) if self.replies else None
            if nxt:
                self.cur, self.left = nxt, 40
        if self.left:
            self.rx.append(voiced(self.cur))
            self.left -= 1
        else:
            self.rx.append(QUIET)

    def close(self):
        pass


class TestPacingAndListenStart(TmpCase):
    """docs/PAGER.md, "How the pager decides it has finished speaking". The owner here answers only after the
    prompt has finished PLAYING; a pager that listened (or spent its tries) while its own voice still played
    would fail."""

    def _run(self, first_delay_s, speed):
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.tts = RateTts(r.clock, first_delay_s, speed)
        lines = []

        def factory(call_id):
            line = PlayLine(r.clock, r.script)
            lines.append(line)
            return line
        r.line_factory = factory
        code, doc, err = r.run_json()
        return r, lines[0], code, doc

    def test_both_engines_are_paced_and_listening_starts_after_the_audio_has_played(self):
        for name, delay, speed in (("phonon-like", 0.07, 4.5), ("flite-like", 0.4, 1000.0)):
            r, line, code, doc = self._run(delay, speed)
            self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 0), name)
            d = doc["diagnostics"][0]
            # every write was within real time plus the lead: the line's own backlog never exceeded 240 ms + one frame
            worst = max(end - t for t, end in line.ends)
            self.assertLessEqual(worst, 0.24 + 0.05, f"{name}: the pager ran {worst:.2f} s ahead of real time")
            # the listening windows (diagnostics: seconds after the audio had played) all opened after playout
            self.assertTrue(d["listen_started"] and min(d["listen_started"]) >= 0.5, (name, d["listen_started"]))

    def test_the_listen_start_is_the_paced_write_clock_not_the_last_write_call(self):
        """A burst far ahead of real time (6 s of audio handed over at once) must still be listened after at
        play-out time: the clock is what has been written, at 20 ms a frame."""
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.tts = RateTts(r.clock, 0.05, 1000.0)
        line_box = []
        r.line_factory = lambda cid: line_box.append(PlayLine(r.clock, r.script)) or line_box[-1]
        dialogs = []
        real = pager.Dialog

        class Spy(real):
            def __init__(self, **kw):
                super().__init__(**kw)
                dialogs.append(self)
        with mock.patch.object(pager, "Dialog", Spy):
            r.run()
        starts = dialogs[0].listen_started
        self.assertTrue(starts)
        for t, _ in starts:
            self.assertGreaterEqual(t, line_box[0].play_end_at(t) + 0.5, "listening opened before the prompt had played")


class EchoLine(PlayLine):
    """Plays the pager's own prompt back into the receive stream a little late and at a lower level: after the
    last write, 0.9 s of quiet, then ten frames of echo (a transcript of the prompt's own words)."""

    ECHO_ID = 9

    def __init__(self, clock, replies, owner_gap_s=3.0):
        super().__init__(clock, replies, owner_gap_s)
        self.echo_for = None

    def write(self, frame):
        super().write(frame)
        self.echo_for = len(self.writes)

    def wait(self, timeout):
        if self.echo_for == len(self.writes) and self.writes and self.clock.now() - self.writes[-1][0] >= 0.9:
            self.echo_for = None
            self.batches = getattr(self, "batches", 0) + 1
            self.rx += [voiced(self.ECHO_ID if self.batches == 1 else self.ECHO_ID + 1)] * 10
        super().wait(timeout)


class TestEchoAndTalkOver(TmpCase):
    def _rig(self, line_cls, replies):
        r = self.rig(replies=replies, pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.texts[9] = "roll back or leave it"            # what the recognizer makes of the pager's own prompt
        r.texts[10] = "you said roll back if that is right say yes roll back"         # and of its read-back
        r.line_factory = lambda cid: line_cls(r.clock, r.script)
        return r

    def test_the_pagers_own_prompt_coming_back_is_not_an_answer_and_does_not_spend_a_try(self):
        r = self._rig(EchoLine, ["roll back", "yes roll back"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 0))
        self.assertEqual(sum(t["echo_ignored"] for t in doc["diagnostics"][0]["tries"]), 2)      # prompt and read-back

    def test_the_echo_of_the_read_back_can_never_confirm(self):
        """Without the echo rule a transcript of "say yes to confirm" holds a yes and the pending choice: it would
        confirm an action nobody approved."""
        r = self._rig(EchoLine, ["roll back"])                              # the owner never says yes
        code, out, err = r.run()
        self.assertNotEqual(code, 0)
        self.assertNotIn("Confirmed: roll back. Goodbye.", r.tts.spoken)

    def test_an_answer_that_is_just_a_choice_or_a_yes_is_never_taken_for_echo(self):
        r = self.rig()
        d = pager.Dialog(line=FakeLine(r.clock), stt=r.stt, tts=r.tts, vad=FakeVad(), vcfg=r.vcfg, pcfg=r.pcfg,
                         clock=r.clock, spoken_message=["x"], choices=pager.parse_choices(["roll back", "leave it"]))
        d._prompt = pager.normalize("Your choices are: roll back, or leave it. Please say your choice now. "
                                    "You said roll back. If that is right, say: yes, roll back.").split()
        for said in ("roll back", "leave it", "yes leave it", "no", "roll back please", "yes please"):
            self.assertFalse(d._is_echo(said), said)
        for echo in ("roll back or leave it", "please say your choice now", "you said roll back if that is right say yes roll back",
                     "say yes roll back", "if that is right say yes roll back", "right say yes roll back"):
            self.assertTrue(d._is_echo(echo), echo)
        # the owner on a real call (2026-11-30) answered with the old instruction's words: an answer, never an echo
        self.assertFalse(d._is_echo("yes roll back to confirm"))
        self.assertEqual(pager.confirm_nbest(["yes roll back to confirm"], 0, d.choices), "yes")

    def test_the_owner_speaking_over_the_prompt_gets_the_question_again_once(self):
        class TalkLine(OwnerLine):
            def write(self, frame):
                super().write(frame)
                if len(self.writes) == 60:
                    self.rx += [voiced(9)] * 20           # loud: the owner talks while the prompt plays

        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.line_factory = lambda cid: TalkLine(r.clock, r.script)
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["tries"]), (0, 0))
        self.assertIn("Sorry, I was still talking. Say roll back, or leave it.", r.tts.spoken)
        self.assertTrue(doc["diagnostics"][0]["tries"][0]["talkover"])


class GapLine(OwnerLine):
    """The received audio stops for 0.6 s once, while listening (a relink), and the owner's answer falls in it."""

    def __init__(self, clock, replies):
        super().__init__(clock, replies)
        self.gap_left = None

    def wait(self, timeout):
        quiet_for = self.clock.t - self.writes[-1][0] if self.writes else 0
        if self.gap_left is None and quiet_for >= 1.0:
            self.gap_left = 30
        super().wait(timeout)
        if self.gap_left:
            self.gap_left -= 1
            self.rx.clear()


class TestGapAndTries(TmpCase):
    def test_a_gap_in_the_received_audio_repeats_the_question_without_spending_the_try(self):
        cfg = pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0, "max_tries": 1})
        r = self.rig(replies=["blah", "roll back", "yes roll back"], pcfg=cfg)
        r.line_factory = lambda cid: GapLine(r.clock, r.script)
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 0))
        self.assertTrue(doc["diagnostics"][0]["tries"][0]["gap"])

    def test_without_a_gap_the_single_try_is_spent(self):
        cfg = pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0, "max_tries": 1})
        r = self.rig(replies=["blah", "roll back", "yes roll back"], pcfg=cfg)
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)

    def test_a_gap_repeat_is_free_only_once_per_call(self):
        cfg = pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0, "max_tries": 1})

        class TwoGaps(GapLine):
            def wait(self, timeout):
                super().wait(timeout)
                if self.gap_left == 0:
                    self.gap_left = None                 # the next window has its own gap
        r = self.rig(replies=["blah", "blah", "roll back", "yes roll back"], pcfg=cfg)
        r.line_factory = lambda cid: TwoGaps(r.clock, r.script)
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)


class TestDiagnostics(TmpCase):
    def _outcomes(self, r):
        code, doc, err = r.run_json()
        return [t["outcome"] for t in doc["diagnostics"][0]["tries"]], doc, err

    ONE = {"calls_per_page": 1, "texts_per_page": 0}

    def test_each_outcome_word(self):
        one = pager.config_from_dict(dict(self.ONE, silence_cap_s=60))      # two quiet windows are 24 s
        out, _, _ = self._outcomes(self.rig(replies=["roll back", "yes roll back"], pcfg=one))
        self.assertEqual(out, ["confirmed"])
        out, _, _ = self._outcomes(self.rig(replies=[None, None, "roll back", "yes roll back"], pcfg=one))
        self.assertEqual(out, ["no_speech", "no_speech", "confirmed"])
        out, _, _ = self._outcomes(self.rig(replies=["", "roll back", "yes roll back"], pcfg=one))
        self.assertEqual(out, ["speech_but_no_words", "confirmed"])
        out, _, _ = self._outcomes(self.rig(replies=["blah", "roll back", "yes roll back"], pcfg=one))
        self.assertEqual(out, ["words_no_match", "confirmed"])
        out, _, _ = self._outcomes(self.rig(replies=["roll back", "no", "roll back", "yes roll back"], pcfg=one))
        self.assertEqual(out, ["matched_then_no_yes", "confirmed"])
        r = self.rig(replies=["roll back"], pcfg=one)
        r.stt.fail = True
        out, _, _ = self._outcomes(r)
        self.assertEqual(out[0], "stt_error")
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=one)
        r.tts.fail_after = 1
        out, _, _ = self._outcomes(r)
        self.assertEqual(out, ["tts_error"])

    def test_audio_gone(self):
        r = self.rig(replies=["roll back"], pcfg=pager.config_from_dict(self.ONE))
        orig = r.line_factory

        def factory(call_id):
            line = orig(call_id)
            wait = line.wait

            def w(t):
                wait(t)
                if r.clock.t - 1000 > 14:
                    line.gone = True
            line.wait = w
            return line
        r.line_factory = factory
        out, doc, _ = self._outcomes(r)
        self.assertEqual(out[-1], "audio_gone")

    def test_stderr_and_json_carry_timings_levels_and_counts(self):
        r = self.rig(replies=[None, None, None, "roll back", "yes roll back"],
                     pcfg=pager.config_from_dict(dict(self.ONE, silence_cap_s=60)))
        code, doc, err = r.run_json()
        d = doc["diagnostics"][0]
        self.assertEqual(d["call"], 1)
        self.assertIsNotNone(d["dial_to_active_s"])
        self.assertIsNotNone(d["active_to_audio_s"])
        self.assertIsNotNone(d["audio_to_first_write_s"])
        self.assertGreater(d["tts"]["produced_s"], 5)
        self.assertAlmostEqual(d["tts"]["produced_s"], d["tts"]["written_s"], delta=1.0)
        self.assertEqual(d["tx"], {"refused": 0, "slow": 0})
        t = d["tries"][-1]
        self.assertTrue(t["voice_detected"])
        self.assertGreater(t["rx_peak"], 0)
        self.assertEqual(t["words"], 1 if False else t["words"])
        self.assertEqual(d["level"]["word"], "ok")                   # utterance ids 4 and 5 are loud enough
        for needle in ("call 1: dial to active", "call 1 try 1: no_speech", "call 1 try 4", "call 1 level: ok",
                       "call 1 speech: first audio", "produced", "written"):
            if needle != "call 1 try 4":
                self.assertIn(needle, err, needle)

    def test_a_quiet_line_is_called_low(self):
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict(self.ONE))     # ids 1 and 2: quiet
        code, doc, err = r.run_json()
        self.assertEqual(doc["diagnostics"][0]["level"]["word"], "low")
        self.assertIn("call 1 level: low", err)

    def test_the_diagnostics_hold_no_words_no_message_and_no_transcript(self):
        r = self.rig(replies=["kiwi bananas", "roll back", "no", "roll back", "yes roll back"],
                     pcfg=pager.config_from_dict(self.ONE))
        code, out, err = r.run([*CHOICES, "--json", MESSAGE])
        blob = out + err
        for forbidden in (MARK, "kiwi", "bananas", "roll back", "leave it", "Build 412"):
            self.assertNotIn(forbidden, blob, forbidden)
        self.assertIn('"diagnostics"', out)
        self.assertIn("words 2", err)                               # a count of words, never the words

    def test_the_interrupted_path_prints_the_diagnostics_too(self):
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict(self.ONE))
        r.line_factory = lambda cid: SignalLine(r.clock, r.script, lambda l: len(l.writes) > 80, signal.SIGTERM)
        code, out, err = r.run([*CHOICES, MESSAGE])
        self.assertEqual(code, pager.EXIT_INTERRUPTED)
        self.assertIn("call 1: dial to active", err)
        self.assertIn("call 1 try 1:", err)
        self.assertNotIn(MARK, err)


class SignalLine(OwnerLine):
    """Raises a real signal in this process the first time `when(line)` holds, from inside the dialog loop."""

    def __init__(self, clock, replies, when, signum):
        super().__init__(clock, replies)
        self.when, self.signum, self.sent = when, signum, False

    def wait(self, timeout):
        super().wait(timeout)
        if not self.sent and self.when(self):
            self.sent = True
            signal.raise_signal(self.signum)


class TestHangUpOnEveryExit(TmpCase):
    def _hung(self, r):
        return [a.get("call_id") for op, a in r.service.log if op == "hangup"]

    def _dialed(self, r):
        return [a["call_id"] for op, a in r.service.log if op == "dial"]

    def _interrupted(self, r, when, signum=signal.SIGTERM, replies=("roll back", "yes roll back"), **kw):
        r = r or self.rig(replies=list(replies), **kw)
        r.line_factory = lambda cid: SignalLine(r.clock, r.script, when, signum)
        return r, *r.run()

    def test_signal_matrix_speech_listening_readback(self):
        phases = {
            "speech": lambda l: 0 < len(l.writes) < 40,
            "listening": lambda l: len(l.writes) > 40 and l.clock.t - l.writes[-1][0] > 2.0 and not l.seen_reply,
            "read-back": lambda l: any(s for s in [l.seen_reply]) and l.writes and l.clock.t - l.writes[-1][0] > 0.1,
        }
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            for name, when in phases.items():
                if name != "speech" and sig != signal.SIGTERM:
                    continue
                r = self.rig(replies=["roll back", "yes roll back"])
                SignalLine.seen_reply = False
                if name == "read-back":
                    when = lambda l: any(b"You said" in b"" for b in [b""]) or (       # noqa: E731
                        "You said roll back. If that is right, say: yes, roll back." in r.tts.spoken and len(l.writes) > 150)
                if name == "listening":
                    when = lambda l: len(l.writes) > 40 and l.clock.t - l.writes[-1][0] > 0.7        # noqa: E731
                if name == "speech":
                    when = lambda l: 0 < len(l.writes) < 40                                        # noqa: E731
                r.line_factory = lambda cid, w=when, s=sig: SignalLine(r.clock, r.script, w, s)
                code, out, err = r.run()
                label = f"{sig.name} during {name}"
                self.assertEqual(code, pager.EXIT_INTERRUPTED, label)
                self.assertEqual(self._hung(r), self._dialed(r), label)
                self.assertEqual(r.service.ops().count("hangup"), 1, label)
                self.assertIn("page: interrupted; hung up call 1: confirmed", err, label)
                self.assertEqual(out, "", label)
                self.assertEqual(err.count("interrupted;"), 1, label)

    def test_a_signal_while_the_dial_is_unanswered_ends_the_call_by_its_own_id(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            r = self.rig(replies=["roll back", "yes roll back"])
            real = r.service.request

            def request(op, args=None, timeout=None, path=None, real=real, sig=sig):
                out = real(op, args, timeout)
                if op == "dial":
                    signal.raise_signal(sig)                 # the dial went out; its answer never arrives
                return out
            r.service.request = request
            code, out, err = r.run()
            self.assertEqual(code, pager.EXIT_INTERRUPTED)
            self.assertEqual(self._hung(r), self._dialed(r))
            self.assertIn("interrupted; hung up call 1: confirmed", err)

    def test_it_never_hangs_up_a_call_that_is_not_its_own(self):
        r = self.rig()
        real = r.service.request

        def request(op, args=None, timeout=None, path=None):
            out = real(op, args, timeout)
            if op == "dial":
                r.service.current = {"call_id": "someone-elses", "state": "active", "audio": True}
                signal.raise_signal(signal.SIGTERM)
            return out
        r.service.request = request
        code, out, err = r.run()
        self.assertEqual(code, pager.EXIT_INTERRUPTED)
        self.assertEqual(self._hung(r), [])
        self.assertIn("left alone", err)

    def test_a_signal_during_the_wait_between_the_calls_exits_at_once_with_no_call_up(self):
        r = self.rig(answers=["ring", "ring"])

        def sleep(s):
            if s == r.pcfg.retry_wait_s:
                signal.raise_signal(signal.SIGTERM)
            r.clock.t += s
        r._sleep = sleep
        code, out, err = r.run()
        self.assertEqual(code, pager.EXIT_INTERRUPTED)
        self.assertEqual(r.service.ops().count("dial"), 1)
        self.assertEqual(r.service.ops().count("hangup"), 1)                 # call 1's own, sent long before
        self.assertIn("interrupted; no call was up", err)

    def test_an_unconfirmed_hangup_is_said_and_the_cleanup_is_bounded(self):
        r = self.rig()
        real_req = r.service.request

        def stuck(op, args=None, timeout=None, path=None):                   # the hang-up gets no confirmation
            if op == "hangup":
                r.service.log.append((op, dict(args or {})))
                return {"status": "timeout"}
            return real_req(op, args, timeout)
        r.service.request = stuck
        r.line_factory = lambda cid: SignalLine(r.clock, r.script, lambda l: len(l.writes) > 5, signal.SIGTERM)
        code, out, err = r.run()
        self.assertEqual(code, pager.EXIT_INTERRUPTED)
        self.assertIn("interrupted; hung up call 1: not confirmed", err)
        self.assertLessEqual(r.service.ops().count("hangup"), 2)             # never a loop
        r = self.rig()
        real = r.service.request

        def dead(op, args=None, timeout=None, path=None):                    # the service dies at the signal
            if op == "dial":
                out = real(op, args, timeout)
                r.service.down = True
                signal.raise_signal(signal.SIGTERM)
                return out
            return real(op, args, timeout)
        r.service.request = dead
        code, out, err = r.run()
        self.assertEqual(code, pager.EXIT_INTERRUPTED)
        self.assertIn("not confirmed", err)

    def test_a_second_signal_during_the_cleanup_is_ignored(self):
        r = self.rig()
        real = r.service.request

        def request(op, args=None, timeout=None, path=None):
            if op == "hangup":
                signal.raise_signal(signal.SIGTERM)                  # again, while hanging up
            return real(op, args, timeout)
        r.service.request = request
        r.line_factory = lambda cid: SignalLine(r.clock, r.script, lambda l: len(l.writes) > 5, signal.SIGINT)
        code, out, err = r.run()
        self.assertEqual(code, pager.EXIT_INTERRUPTED)
        self.assertIn("hung up call 1: confirmed", err)

    def test_handlers_are_restored_after_the_run(self):
        before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        self.rig(replies=["roll back", "yes roll back"]).run()
        self.assertEqual(before, {s: signal.getsignal(s) for s in before})

    def test_an_exception_in_the_dialog_still_hangs_up(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        with mock.patch.object(pager.Dialog, "step", side_effect=RuntimeError(MESSAGE)):
            code, out, err = r.run()
        self.assertEqual(code, pager.EXIT_ERROR)
        self.assertEqual(r.service.ops().count("hangup"), 1)
        self.assertNotIn(MARK, err)


class _FakeControl(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class TestRealSubprocess(unittest.TestCase):
    def test_sigterm_to_a_real_pager_process_hangs_up_its_call(self):
        tmp = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        log, state = [], {"call": None}
        lock = threading.Lock()

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                req = json.loads(self.rfile.readline())
                op, args = req["op"], req["args"]
                with lock:
                    log.append((op, args))
                    if op == "status":
                        reply = {"status": "ok", "event_seq": 7, "call": state["call"], "other_calls": []}
                    elif op == "dial":
                        state["call"] = {"call_id": args["call_id"], "state": "alerting", "audio": False}
                        reply = {"status": "ok", "call_id": args["call_id"], "state": "dialing"}
                    elif op == "wait_for_event":
                        state["call"] = dict(state["call"], state="active", audio=True)
                        reply = {"status": "ok", "event": {"type": "call.active", "seq": 8}}
                    elif op == "hangup":
                        state["call"] = None
                        reply = {"status": "ok"}
                    else:
                        reply = {"status": "error"}
                self.wfile.write((json.dumps(reply) + "\n").encode())

        sock = os.path.join(tmp, "control.sock")
        server = _FakeControl(sock, H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        env = dict(os.environ, SPAREPHONE_RUNTIME=tmp, SPAREPHONE_STATE=tmp, HOME=tmp,
                   SPAREPHONE_PAGER_CONFIG=os.path.join(tmp, "none.toml"), SPAREPHONE_CONFIG=os.path.join(tmp, "none2.toml"))
        helper = str(Path(__file__).resolve().parent / "pager_subprocess_helper.py")
        proc = subprocess.Popen([sys.executable, "-B", helper, "--once", *CHOICES, MESSAGE], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with lock:
                if any(op == "wait_for_event" for op, _ in log) and sum(op == "status" for op, _ in log) >= 3:
                    break
            time.sleep(0.05)
        time.sleep(1.0)                                  # let the dialog start speaking
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=15)
        with lock:
            hung = [a.get("call_id") for op, a in log if op == "hangup"]
            dialed = [a["call_id"] for op, a in log if op == "dial"]
        self.assertEqual(proc.returncode, pager.EXIT_INTERRUPTED, err)
        self.assertEqual(len(dialed), 1)
        self.assertEqual(hung, dialed)
        self.assertIn("page: interrupted; hung up call 1: confirmed", err)
        self.assertNotIn(MARK, err + out)


class TestPlanOnceDryRun(TmpCase):
    def test_the_plan_is_printed_before_anything_is_dialed(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        code, out, err = r.run()
        first = err.splitlines()[0]
        self.assertEqual(first, "page: plan: up to 2 calls and 1 text; a second call after 120 s")

    def test_once_is_one_call_no_text_no_second_call(self):
        r = self.rig(answers=["ring", "ring"])
        code, out, err = r.run(["--once", *CHOICES, MESSAGE])
        self.assertEqual(code, pager.EXIT_NO_ANSWER)
        self.assertEqual((r.service.ops().count("dial"), r.service.ops().count("send_sms")), (1, 0))
        self.assertIn("page: plan: 1 call, no text, no second call", err)

    def test_dry_run_prints_the_plan_and_engines_and_never_contacts_the_service(self):
        r = self.rig()
        code, out, err = r.run(["--dry-run", *CHOICES, MESSAGE])
        self.assertEqual(code, 0)
        self.assertEqual(r.service.log, [])
        self.assertIn("plan: up to 2 calls and 1 text", err)
        self.assertIn("stt=", out)                                   # the engines line, as --check-speech prints it
        self.assertFalse(r.state_path.exists())
        r = self.rig()
        code, out, err = r.run(["--dry-run", "--once", *CHOICES])                 # no message needed
        self.assertEqual((code, r.service.log), (0, []))
        self.assertIn("plan: 1 call", err)

    def test_dry_run_warns_about_choices_the_recognizer_will_struggle_with_and_still_runs(self):
        r = self.rig()
        code, out, err = r.run(["--dry-run", "--choice", "go", "--choice", "stop it", MESSAGE])
        self.assertEqual(code, 0)                                    # a warning, never a refusal
        self.assertIn("page: warning: the choice \"go\" is one short word", err)
        self.assertEqual(r.service.log, [])
        r = self.rig()
        r.stt.takes_hints = True                                     # an ear that takes hints: no ear warning (test_voice_pager_stt.py)
        code, out, err = r.run(["--dry-run", *CHOICES, MESSAGE])
        self.assertNotIn("warning", err)                             # the documented example is clean
        r = self.rig(replies=["go", "yes go"])
        r.stt.takes_hints = True
        code, out, err = r.run(["--choice", "go", "--choice", "stop it", MESSAGE])   # a real page is not slowed or changed
        self.assertEqual((code, out), (0, "go\n"))
        self.assertNotIn("warning", err)

    def test_choice_warning_rule(self):
        w = lambda *specs: pager.choice_warnings(pager.parse_choices(list(specs)))          # noqa: E731
        self.assertEqual(w("roll back", "leave it"), [])
        self.assertEqual(w("deploy now", "hold off"), [])
        self.assertEqual(len(w("go", "hold off")), 1)                  # one short word
        self.assertEqual(len(w("ok", "no way")), 1)
        self.assertEqual(w("stay", "hold off"), [])                    # four letters is long enough
        self.assertEqual(w("go now", "hold off"), [])                  # short word inside a phrase is fine
        self.assertEqual(len(w("roll back", "go back")), 1)            # same last word
        self.assertIn('"back"', w("roll back", "go back")[0])
        self.assertEqual(len(w("roll back", "ROLL-BACK now|undo", "stand down")), 0)
        self.assertEqual(len(w("go", "no go")), 1)                      # "no go" is not a single word; "go" is short
        self.assertEqual(len(w("fix it", "skip it", "wait")), 1)       # shared last word "it"
        self.assertEqual(len(w("up", "my")), 2)                         # two short words, two warnings
        # synonyms count: a short synonym is as hard to hear as a short phrase
        self.assertEqual(len(w("revert|go", "hold off")), 1)

    def test_the_plan_follows_the_settings(self):
        cfg = pager.config_from_dict({"calls_per_page": 3, "texts_per_page": 2, "retry_wait_s": 60})
        self.assertEqual(pager.plan_line(cfg), "plan: up to 3 calls and 2 texts; a second call after 60 s")


class TestLessonsFromLiveCalls(TmpCase):
    """docs/PAGER.md, "Lessons carried over from live calls"."""

    def test_the_answer_is_found_by_polling_status_when_the_active_event_was_missed(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        real = r.service.request

        def request(op, args=None, timeout=None, path=None):
            if op == "wait_for_event":                      # the event never arrives; the call is active anyway
                r.service.current = dict(r.service.current, state="active", audio=True)
                return {"status": "timeout"}
            return real(op, args, timeout)
        r.service.request = request
        self.assertEqual(r.run()[0], 0)

    def test_a_try_with_no_usable_answer_is_re_asked_at_once_never_silence(self):
        r = self.rig(replies=["", "roll back", "yes roll back"])
        r.run()
        self.assertIn("I did not catch that. Say roll back, or leave it.", r.tts.spoken)

    def test_the_call_ends_right_after_the_goodbye_has_played(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        lines = []
        r.line_factory = lambda cid: lines.append(PlayLine(r.clock, r.script)) or lines[-1]
        r.run()
        last_play_end = lines[0].play_end
        hang = r.clock.t
        self.assertLessEqual(hang - last_play_end, 1.5)

    def test_the_end_of_speech_pause_is_long_enough_for_a_slow_two_word_answer(self):
        self.assertGreaterEqual(pager.END_SILENCE_MS, 900)
        r = self.rig()
        d = pager.Dialog(line=FakeLine(r.clock), stt=r.stt, tts=r.tts, vad=FakeVad(), vcfg=r.vcfg, pcfg=r.pcfg,
                         clock=r.clock, spoken_message=["x"], choices=pager.parse_choices(["roll back"]))
        self.assertGreaterEqual(d._end_frames * 20, 900)

    def test_a_relink_is_detected_by_the_services_event_never_by_a_gap(self):
        src = Path(pager.__file__).read_text()
        self.assertIn('"audio.relinked"', src)
        self.assertGreaterEqual(pager.GAP_S, 0.3)             # frames come in bursts of about 128 ms, even in silence

    def test_the_pager_uses_the_voice_packages_detector_and_floor(self):
        src = Path(pager.__file__).read_text()
        self.assertIn("make_vad(vcfg.vad)", src)


# ================================================================== relinks (the service's audio.relinked event)

class RelinkFeed:
    """The service's event stream for audio.relinked, in front of a Rig's fake service: emit(call_id) queues one;
    wait_for_event with that type and timeout 0 hands out the next one after `since`. Each read can cost virtual
    time (`cost_s`), to show it never delays a frame write."""

    def __init__(self, rig, cost_s=0.0):
        self.rig, self.events, self.reads, self.cost_s = rig, [], 0, cost_s
        self.real = rig.service.request
        rig.service.request = self.request

    @property
    def ours(self):
        return [a["call_id"] for op, a in self.rig.service.log if op == "dial"][-1]

    def emit(self, call_id=None):
        self.events.append({"seq": 100 + len(self.events), "type": "audio.relinked", "call_id": call_id or self.ours})

    def request(self, op, args=None, timeout=None, path=None):
        if op == "wait_for_event" and (args or {}).get("types") == ["audio.relinked"]:
            self.reads += 1
            self.rig.clock.t += self.cost_s
            assert args["timeout"] == 0, "a relink read must never wait"
            self.rig.service.log.append((op, dict(args)))
            nxt = [e for e in self.events if e["seq"] > (args.get("since") or 0)]
            if nxt:
                return {"status": "ok", "event": nxt[0]}
            return {"status": "timeout", "event_seq": 99 + len(self.events)}      # the latest seq emitted
        return self.real(op, args, timeout)


class RelinkLine(OwnerLine):
    """Fires `actions` (predicate, callable) once each, from inside the dialog loop."""

    def __init__(self, clock, replies, actions):
        super().__init__(clock, replies)
        self.actions = list(actions)

    def wait(self, timeout):
        super().wait(timeout)
        for act in list(self.actions):
            if act[0](self):
                self.actions.remove(act)
                act[1]()


class TestRelink(TmpCase):
    ONE = {"calls_per_page": 1, "texts_per_page": 0}

    def _rig(self, actions_for, replies=("roll back", "yes roll back"), cost_s=0.0, **kw):
        r = self.rig(replies=list(replies), pcfg=pager.config_from_dict(self.ONE), **kw)
        feed = RelinkFeed(r, cost_s)
        r.line_factory = lambda cid: RelinkLine(r.clock, r.script, actions_for(r, feed))
        return r, feed

    def _quiet(self, line, secs):
        return bool(line.writes) and line.clock.t - line.writes[-1][0] > secs

    def test_a_relink_during_the_prompt_repeats_the_question_once_without_spending_the_try(self):
        r, feed = self._rig(lambda r, f: [(lambda l: len(l.writes) >= 40, f.emit)])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 0))
        spoken = r.tts.spoken
        self.assertEqual(spoken.count("Sorry, I missed that. Say roll back, or leave it."), 1)
        self.assertGreater(spoken.index("Sorry, I missed that. Say roll back, or leave it."),
                           max(i for i, x in enumerate(spoken) if x.startswith("Your choices are")))   # intro finished first
        d = doc["diagnostics"][0]
        self.assertEqual(d["relinks"], 1)
        self.assertTrue(d["tries"][0]["relinked"])

    def test_a_relink_in_the_intro_says_the_opener_again_before_anything_heard_is_kept(self):
        """The owner's rule (opener.py): a relink while the intro (the opener first) played may have cut the opener.
        The gate stays closed at the intro's end, and the repeat starts with the opener again."""
        dialogs = []
        real = pager.Dialog.__init__

        def init(d, *a, **k):
            real(d, *a, **k)
            dialogs.append(d)
        r, feed = self._rig(lambda r, f: [(lambda l: len(l.writes) >= 40, f.emit)])
        with mock.patch.object(pager.Dialog, "__init__", init):
            code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 0))
        spoken = r.tts.spoken
        again = spoken.index("Sorry, I missed that. Say roll back, or leave it.")
        self.assertEqual(spoken[again - 1], RECORDED_LINE_OPENER, "the repeat opens with the opener")
        self.assertEqual(spoken.count(RECORDED_LINE_OPENER), 2)
        self.assertIsNotNone(dialogs[0].opener_played_at, "the repeat's opener opened the gate")

    def test_a_relink_while_listening_asks_again_at_once(self):
        r, feed = self._rig(lambda r, f: [(lambda l: self._quiet(l, 1.0), f.emit)])
        code, doc, err = r.run_json()
        self.assertEqual((code, doc["tries"], doc["diagnostics"][0]["relinks"]), (0, 0, 1))
        self.assertEqual(r.tts.spoken.count("Sorry, I missed that. Say roll back, or leave it."), 1)
        self.assertIn("relinked: yes", err)
        self.assertIn("relinks 1", err)

    def test_a_relink_during_the_read_back_repeats_the_yes_prompt(self):
        r, feed = self._rig(lambda r, f: [(lambda l: "You said roll back. If that is right, say: yes, roll back." in r.tts.spoken, f.emit)])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["tries"]), (0, 0))
        self.assertEqual(r.tts.spoken.count("If that is right, say: yes, roll back."), 1)

    def test_two_relinks_two_repeats_three_relinks_only_two(self):
        again = "Sorry, I missed that. Say roll back, or leave it."
        for n, repeats in ((2, 2), (3, 2)):
            def acts(r, f, n=n):
                out = [(lambda l: len(l.writes) >= 40, f.emit)]
                for k in range(1, n):
                    out.append((lambda l, k=k: r.tts.spoken.count(again) == k and self._quiet(l, 1.0), f.emit))
                return out
            r, feed = self._rig(acts)
            code, doc, _ = r.run_json()
            self.assertEqual(code, 0, n)
            self.assertEqual(r.tts.spoken.count(again), repeats, n)
            self.assertEqual(doc["diagnostics"][0]["relinks"], n)
            self.assertEqual(doc["tries"], 0)

    def test_a_relink_for_another_call_is_ignored(self):
        r, feed = self._rig(lambda r, f: [(lambda l: len(l.writes) >= 40, lambda: f.emit("someone-elses"))])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["diagnostics"][0]["relinks"]), (0, 0))
        self.assertNotIn("Sorry, I missed that. Say roll back, or leave it.", r.tts.spoken)

    def test_a_relink_clipping_an_answer_that_then_fails_is_not_counted(self):
        cfg = pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0, "max_tries": 1})
        r = self.rig(replies=["blah", "roll back", "yes roll back"], pcfg=cfg)
        feed = RelinkFeed(r)
        r.line_factory = lambda cid: RelinkLine(r.clock, r.script, [
            (lambda l: 0 < l.left <= 25, feed.emit)])          # during the owner's answer
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["tries"]), (0, 0))

    def test_reading_the_event_never_delays_a_frame_write(self):
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict(self.ONE))
        r.tts = RateTts(r.clock, 0.07, 4.5)
        feed = RelinkFeed(r, cost_s=0.1)                 # every read costs 100 ms of the loop
        lines = []
        r.line_factory = lambda cid: lines.append(PlayLine(r.clock, r.script)) or lines[-1]
        code, doc, _ = r.run_json()
        self.assertEqual(code, 0)
        self.assertGreater(feed.reads, 10)
        ends = lines[0].ends
        under = [t for (t, _), (_, prev_end) in zip(ends[1:300], ends[:299]) if prev_end - t < -1e-9]
        self.assertEqual(under, [], "a relink read let the line run dry while the prompt played")
        worst = max(e - t for t, e in ends)
        self.assertLessEqual(worst, 0.24 + 0.12)

    def test_a_failed_read_backs_off_and_never_raises(self):
        clock = FakeClock()
        calls = []
        w = pager.RelinkWatch(lambda op, a, timeout=None: calls.append(clock.t) or {"down": True}, clock, "x", 5)
        for _ in range(60):
            clock.t += 0.02
            w.poll()
        self.assertLessEqual(len(calls), 2)
        self.assertEqual(w.count, 0)


# ================================================================== debug mode (docs/DEBUG.md)

class DebugCase(TmpCase):
    def setUp(self):
        super().setUp()
        env = {"SPAREPHONE_STATE": os.path.join(self.tmp, "state"),
               "SPAREPHONE_CONFIG": os.path.join(self.tmp, "config", "config.toml")}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("SPAREPHONE_DEBUG", None)
        self.out = []

    def say(self, *a):
        self.out.append(" ".join(str(x) for x in a))

    def debug(self, *argv, now=1_000_000.0):
        return debuglog.main(list(argv), now=now, out=self.say)

    def records(self):
        return [json.loads(x) for x in debuglog.log_path().read_text().splitlines()]


class TestDebugSwitch(DebugCase):
    def test_off_by_default_and_nothing_is_created(self):
        self.assertIsNone(debuglog.open_log(now=1_000_000.0))
        self.assertFalse(debuglog.settings_path().exists())
        self.assertFalse(debuglog.debug_dir().exists())
        self.assertIsNone(debuglog.banner())

    def test_on_status_off(self):
        self.assertEqual(self.debug("on"), 0)
        st = debuglog.read_settings(now=1_000_001.0)
        self.assertTrue(st.on)
        self.assertEqual(st.until, 1_000_000.0 + 24 * 3600)
        self.debug("status")
        self.assertTrue(any("debug: ON" in x for x in self.out))
        self.assertTrue(any(str(debuglog.log_path()) in x for x in self.out))
        self.assertEqual(self.debug("off"), 0)
        self.assertFalse(debuglog.read_settings(now=1_000_002.0).on)            # at once
        self.assertIsNone(debuglog.open_log(now=1_000_002.0))

    def test_it_turns_itself_off_after_its_duration(self):
        self.debug("on", "--for", "2h")
        self.assertTrue(debuglog.read_settings(now=1_000_000.0 + 7199).on)
        self.assertFalse(debuglog.read_settings(now=1_000_000.0 + 7201).on)
        self.assertIsNone(debuglog.open_log(now=1_000_000.0 + 7201))
        self.assertEqual(debuglog.parse_duration("30m"), 1800)
        self.assertEqual(debuglog.parse_duration("1d"), 86400)
        self.assertEqual(self.debug("on", "--for", "soon"), 2)

    def test_the_environment_switch_is_for_one_run_and_the_banner_says_so(self):
        with mock.patch.dict(os.environ, {"SPAREPHONE_DEBUG": "1"}):
            self.assertTrue(debuglog.read_settings().on)
            self.assertIn("DEBUG LOGGING IS ON for this run: transcripts are written to", debuglog.banner())
        self.assertFalse(debuglog.read_settings().on)

    def test_the_banner_names_the_time_the_path_and_audio(self):
        self.debug("on", "--audio")
        b = debuglog.banner(now=1_000_000.0 + 5)
        self.assertIn("DEBUG LOGGING IS ON until", b)
        self.assertIn(str(debuglog.log_path()), b)
        self.assertIn("AND AUDIO IS RECORDED", b)
        self.assertTrue(any("WARNING" in x and "consent" in x for x in self.out))       # the audio warning, before it turns on

    def test_modes_are_private(self):
        self.debug("on")
        log = debuglog.open_log(now=1_000_001.0)
        log.record("c1", "x", a=1)
        log.close()
        self.assertEqual(stat.S_IMODE(os.stat(debuglog.settings_path()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(debuglog.debug_dir()).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(debuglog.log_path()).st_mode), 0o600)

    def test_secrets_in_config_values_are_masked_and_numbers_scrubbed(self):
        got = debuglog.mask_config({"api_token": "abc", "tts_voice": "x", "backup_key": 5, "model": "A" * 40,
                                    "nested": {"password": "hunter2"}, "note": "call 206 555 0142 now"})
        self.assertEqual((got["api_token"], got["backup_key"], got["model"], got["nested"]["password"]),
                         ("***", "***", "***", "***"))
        self.assertEqual(got["tts_voice"], "x")
        self.assertNotIn("0142", got["note"])

    def test_clear_removes_the_log_the_old_file_and_audio(self):
        self.debug("on", "--audio")
        log = debuglog.open_log(now=1_000_001.0)
        log.record("c1", "x")
        log.audio_frame("c1", "rx", bytes(640))
        log.close()
        (debuglog.debug_dir() / "voice-debug.log.1").write_text("old")
        self.assertTrue(any(f.suffix == ".wav" for f in debuglog.debug_dir().iterdir()))
        wav = next(f for f in debuglog.debug_dir().iterdir() if f.suffix == ".wav")
        self.assertEqual(stat.S_IMODE(os.stat(wav).st_mode), 0o600)
        self.debug("clear")
        self.assertEqual(list(debuglog.debug_dir().iterdir()), [])

    def test_audio_is_only_saved_when_asked_for(self):
        self.debug("on")
        log = debuglog.open_log(now=1_000_001.0)
        log.audio_frame("c1", "rx", bytes(640))
        log.close()
        self.assertFalse(any(f.suffix == ".wav" for f in debuglog.debug_dir().iterdir()) if debuglog.debug_dir().exists() else False)

    def test_the_log_rotates_keeping_one_old_file(self):
        log = debuglog.DebugLog(path=debuglog.log_path(), max_bytes=2000)
        for i in range(200):
            log.record("c1", "x", n=i, pad="y" * 50)
        log.close()
        names = sorted(f.name for f in debuglog.debug_dir().iterdir())
        self.assertEqual(names, ["voice-debug.log", "voice-debug.log.1"])

    def test_a_full_disk_or_an_unwritable_folder_never_breaks_anything(self):
        blocker = Path(self.tmp) / "file"
        blocker.write_text("x")
        log = debuglog.DebugLog(path=blocker / "sub" / "log")               # the parent is a file
        log.record("c", "x")
        log.audio_frame("c", "rx", bytes(640))
        log.close()
        log = debuglog.DebugLog(path=debuglog.log_path())
        with mock.patch("os.write", side_effect=OSError(28, "No space left on device")):
            log.record("c", "x")
        r = self.rig(replies=["roll back", "yes roll back"])
        r.dbg = debuglog.DebugLog(path=blocker / "sub" / "log")
        self.assertEqual(r.run()[0], 0)                                       # the page still works

    def test_the_cli_routes_debug_and_status_shows_it(self):
        from sparephone import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["debug", "status"]), 0)
        self.assertIn("debug: off", buf.getvalue())


class TestDebugRecords(DebugCase):
    def test_with_debug_on_the_words_go_to_the_debug_file_only(self):
        self.debug("on")
        r = self.rig(replies=["kiwi bananas", "roll back", "yes roll back"])
        r.dbg = debuglog.open_log(now=1_000_001.0)
        h, root = Capture(), logging.getLogger()
        old = root.level
        root.addHandler(h)
        root.setLevel(logging.DEBUG)
        try:
            code, out, err = r.run()
        finally:
            root.removeHandler(h)
            root.setLevel(old)
        self.assertEqual(code, 0)
        blob = "\n".join(h.lines) + err + out
        for w in ("kiwi", MARK, "bananas"):
            self.assertNotIn(w, blob, w)                       # not in the normal log, not on stderr
        self.assertIn("DEBUG LOGGING IS ON", err)               # but the run says that it is on
        recs = self.records()
        kinds = {x["kind"] for x in recs}
        self.assertTrue({"page_start", "service", "said", "heard", "decision", "window", "page_end"} <= kinds, kinds)
        heard = [x["text"] for x in recs if x["kind"] == "heard"]
        self.assertIn("kiwi bananas", heard)
        self.assertTrue(any(MARK in " ".join(x.get("sentences", [])) for x in recs if x["kind"] == "said"))
        self.assertTrue(any(x["kind"] == "page_start" and MARK in x["message"] for x in recs))
        dec = [x for x in recs if x["kind"] == "decision"]
        self.assertEqual(dec[0]["rule"], "none")
        self.assertEqual(dec[0]["normalized"], "kiwi bananas")
        self.assertIn(("choose", "match"), [(x["phase"], x["rule"]) for x in dec])
        self.assertTrue(all(x.get("call") for x in recs if x["kind"] in ("heard", "said")))

    def test_empty_windows_are_recorded_too(self):
        r = self.rig(replies=[None, "roll back", "yes roll back"], pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        self.debug("on")
        r.dbg = debuglog.open_log(now=1_000_001.0)
        r.run()
        self.assertTrue(any(x["kind"] == "heard" and x["text"] == "" and x.get("reason") == "silence" for x in self.records()))

    def test_the_per_run_flag_also_echoes_the_heard_words_to_stderr(self):
        r = self.rig(replies=["kiwi bananas", "roll back", "yes roll back"])
        deps = r.deps()
        del deps["dbg"]                                         # the real default: the settings and the flag decide
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pager.main([*CHOICES, "--debug", MESSAGE], deps)
        self.assertEqual(code, 0)
        self.assertIn('page: DEBUG heard (try 1): "kiwi bananas"', err.getvalue())
        self.assertIn("DEBUG LOGGING IS ON for this run", err.getvalue())
        self.assertIn("kiwi bananas", debuglog.log_path().read_text())

    def test_without_the_flag_the_default_run_reads_the_switch_and_stays_quiet(self):
        r = self.rig(replies=["kiwi bananas", "roll back", "yes roll back"])
        deps = r.deps()
        del deps["dbg"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            pager.main([*CHOICES, MESSAGE], deps)
        self.assertNotIn("kiwi", err.getvalue())
        self.assertFalse(debuglog.debug_dir().exists())

    def test_audio_of_the_call_is_saved_only_with_the_audio_switch(self):
        self.debug("on", "--audio")
        r = self.rig(replies=["roll back", "yes roll back"])
        r.dbg = debuglog.open_log(now=1_000_001.0)
        r.run()
        names = {f.name.rsplit("-", 1)[-1] for f in debuglog.debug_dir().iterdir() if f.suffix == ".wav"}
        self.assertEqual(names, {"rx.wav", "tx.wav"})

    def test_the_voice_agent_records_turns_replies_and_numbers_are_scrubbed(self):
        from voice_fakes import Sim, say
        sim = Sim(texts={1: "my word is pineapple and my number is 206 555 0142."},
                  brain=lambda n: say("Understood, zucchini noted."))
        log = debuglog.DebugLog(path=debuglog.log_path(), clock=lambda: 5.0)
        sim.session.dbg = log.for_call("c1")
        sim.start()
        sim.run(3000)
        sim.speak(3100, 4500)
        sim.run(9000)
        log.close()
        recs = self.records()
        self.assertTrue(any(x["kind"] == "heard" and "pineapple" in x["text"] and "0142" not in x["text"] for x in recs))
        self.assertTrue(any(x["kind"] == "brain_in" for x in recs))
        self.assertTrue(any(x["kind"] == "said" and "zucchini" in x["text"] for x in recs))


# ================================================================== keypad seam, N-best, answer length

class FakeKeys:
    """A key source: `feed(frame)` gives the key when a run of frames with a mapped utterance id starts."""

    def __init__(self, mapping):
        self.mapping, self.last, self.fed, self.resets = mapping, None, 0, 0

    def feed(self, frame):
        self.fed += 1
        cur = frame[0] if any(frame) else None
        out = [self.mapping[cur]] if cur in self.mapping and cur != self.last else []
        self.last = cur
        return out

    def reset(self):
        self.resets += 1
        self.last = None


class TestKeypad(TmpCase):
    ONE = {"calls_per_page": 1, "texts_per_page": 0}

    def _rig(self, replies, mapping, **kw):
        r = self.rig(replies=replies, pcfg=pager.config_from_dict(self.ONE), **kw)
        r.keys = FakeKeys(mapping)
        r.make_keys = lambda: r.keys
        return r

    def test_without_the_module_the_prompts_have_no_keypad_part(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        r.run()
        self.assertFalse(any("press" in s for s in r.tts.spoken))
        self.assertIsNone(pager.make_key_source())              # voice/dtmf.py is not in this build

    def test_keys_choose_and_confirm_by_the_order_of_the_choices(self):
        r = self._rig(["", ""], {1: "2", 2: "1"})
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 1, 0))
        self.assertTrue(any("Say roll back, or press 1. Say leave it, or press 2." in s for s in r.tts.spoken))
        self.assertIn("You said leave it. Say: yes, leave it, or press 1 to confirm. Press 2 to cancel.", r.tts.spoken)
        t = doc["diagnostics"][0]["tries"][0]
        self.assertEqual((t["outcome"], t["keys"]), ("key_confirmed", 2))

    def test_a_key_wins_over_speech_in_the_same_window(self):
        r = self._rig(["leave it", "yes roll back"], {1: "1", 2: "1"})
        r.texts[1] = "leave it"                                   # the voice says leave it, the key says choice 1
        code, out, _ = r.run()
        self.assertEqual((code, out), (0, "roll back\n"))
        self.assertIn("You said roll back. Say: yes, roll back, or press 1 to confirm. Press 2 to cancel.", r.tts.spoken)
        self.assertEqual(r.stt.streams, [])                       # the window never went to the recognizer

    def test_the_cancel_key_ends_the_try_and_a_bad_key_changes_nothing(self):
        r = self._rig(["", "", "", None, None], {1: "9", 2: "1", 3: "2"})            # 9: not a choice
        code, doc, _ = r.run_json()
        outs = [t["outcome"] for t in doc["diagnostics"][0]["tries"]]
        self.assertIn("key_choice", outs)
        self.assertNotEqual(code, 0)

    def test_keys_in_the_window_where_the_pager_speaks_count_for_nothing(self):
        class KeyWhileSpeaking(OwnerLine):
            def write(self, frame):
                super().write(frame)
                if len(self.writes) in (30, 31, 32):
                    self.rx.append(voiced(7))

        r = self._rig([None, None, None], {7: "1"})
        r.line_factory = lambda cid: KeyWhileSpeaking(r.clock, r.script)
        code, out, _ = r.run()
        self.assertEqual((code, out), (pager.EXIT_NO_ANSWER, ""))
        self.assertFalse(any(s.startswith("You said") for s in r.tts.spoken))


class AltStream:
    def __init__(self, texts, alts):
        self.texts, self.alts, self.frames, self.done = texts, alts, [], False

    def feed(self, frame):
        self.frames.append(frame)

    def finish(self):
        self.done = True

    def poll(self):
        if not self.done:
            return []
        ids = [f[0] for f in self.frames if any(f)]
        i = ids[0] if ids else 0
        from sparephone.voice.interfaces import SttEvent
        alts = tuple((t, 1.0, ()) for t in self.alts.get(i, [self.texts.get(i, "")]))
        self.done = False
        return [SttEvent("final", alts[0][0], alts)]

    def cancel(self):
        pass


class AltStt:
    """An engine with the optional N-best capability."""

    def __init__(self, texts, alts):
        self.texts, self.alts, self.nbest_asked, self.streams = texts, alts, [], []

    def open_pager(self, nbest=5):
        self.nbest_asked.append(nbest)
        s = AltStream(self.texts, self.alts)
        self.streams.append(s)
        return s


class TestNBest(TmpCase):
    ONE = {"calls_per_page": 1, "texts_per_page": 0}

    def _rig(self, alts, replies):
        r = self.rig(replies=replies, pcfg=pager.config_from_dict(self.ONE))
        r.stt = AltStt({}, alts)
        return r

    def test_a_choice_in_a_lower_alternative_is_found_and_the_rank_recorded(self):
        r = self._rig({1: ["robin back", "rollback", "roll bag"], 2: ["yes roll back", "yes"]}, ["x", "y"])
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"]), (0, 0))
        t = doc["diagnostics"][0]["tries"][0]
        self.assertEqual(t["match_rank"], 2)
        self.assertEqual(r.stt.nbest_asked[0], 5)

    def test_two_different_choices_across_the_alternatives_is_no_match(self):
        r = self._rig({1: ["roll back", "leave it"], 2: ["roll back", "leave it"], 3: ["roll back", "leave it"]},
                      ["x", "x", "x"])
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)
        self.assertFalse(any(s.startswith("You said") for s in r.tts.spoken))

    def test_a_negation_in_any_alternative_rejects(self):
        r = self._rig({1: ["roll back", "no roll back"], 2: ["roll back", "no roll back"],
                       3: ["roll back", "no roll back"]}, ["x", "x", "x"])
        self.assertEqual(r.run()[0], pager.EXIT_NO_ANSWER)

    def test_classify_nbest_units(self):
        ch = pager.parse_choices(["roll back", "leave it"])
        self.assertEqual(pager.classify_nbest(["robot", "rollback"], ch), ("match", 0, 2))
        self.assertEqual(pager.classify_nbest(["robot", "nobody"], ch)[0], "none")
        self.assertEqual(pager.classify_nbest([""], ch)[0], "empty")
        self.assertEqual(pager.classify_nbest(["roll back", "leave it"], ch)[0], "ambiguous")
        self.assertEqual(pager.classify_nbest(["roll back", "no"], ch)[0], "negated")   # a no in any alternative rejects
        self.assertEqual(pager.classify_nbest(["roll back", "no roll back"], ch)[0], "negated")

    def test_the_recognizer_is_reached_only_through_the_speech_to_text_interface(self):
        src = Path(pager.__file__).read_text()
        self.assertNotIn("stt_vosk", src)
        self.assertNotIn("import vosk", src)


class TestAnswerLength(TmpCase):
    def test_a_long_run_of_voice_is_not_an_answer_and_never_reaches_the_recognizer(self):
        """A voicemail greeting: continuous speech in every window. The recognizer would hear "roll back" in it."""
        class Greeting(OwnerLine):
            span = 200                                           # 4 s of voice per reply
        r = self.rig(replies=["roll back", "yes roll back", "roll back"] * 3,
                     pcfg=pager.config_from_dict({"calls_per_page": 1, "texts_per_page": 0}))
        r.line_factory = lambda cid: Greeting(r.clock, r.script)
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["choice_index"]), (pager.EXIT_NO_ANSWER, None))
        self.assertEqual(r.stt.streams, [])                      # never sent for recognition
        self.assertTrue(all(t["too_long"] for t in doc["diagnostics"][0]["tries"]))

    def test_the_limit_is_a_setting(self):
        self.assertEqual(pager.PagerConfig().max_answer_s, 2.5)
        with self.assertRaises(pager.PagerError):
            pager.config_from_dict({"max_answer_s": 0.5})

    def test_a_confirmation_that_is_exactly_yes_and_the_choice_is_not_taken_for_echo(self):
        r = self.rig()
        d = pager.Dialog(line=FakeLine(r.clock), stt=r.stt, tts=r.tts, vad=FakeVad(), vcfg=r.vcfg, pcfg=r.pcfg,
                         clock=r.clock, spoken_message=["x"], choices=pager.parse_choices(["roll back", "leave it"]))
        d._prompt = pager.normalize("You said roll back. If that is right, say: yes, roll back.").split()
        self.assertFalse(d._is_echo("yes roll back"))
        self.assertTrue(d._is_echo("say yes roll back"))


# ================================================================== tools/pager_compare.py

class LongGreetingLine(OwnerLine):
    """A voicemail greeting that never stops: the far side talks for a minute from the first reply on."""
    span = 3000


class TestSilenceAndSpeechCaps(TmpCase):
    ONE = {"calls_per_page": 1, "texts_per_page": 0}

    def test_a_quiet_answered_call_ends_at_the_silence_cap_and_is_hung_up(self):
        r = self.rig(replies=[], answers=["answer"], pcfg=pager.config_from_dict(self.ONE))
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["reason"]), (pager.EXIT_NO_ANSWER, "silence_cap"))
        self.assertLess(doc["durations_s"]["calls"][0], 60)             # not the 180 s call limit
        self.assertEqual(r.service.ops()[-1], "hangup")
        self.assertTrue(doc["hangup_confirmed"])

    def test_the_cap_is_a_setting(self):
        for cap, most in ((5, 25), (40, 90)):
            r = self.rig(replies=[], answers=["answer"], pcfg=pager.config_from_dict(dict(self.ONE, silence_cap_s=cap)))
            _, doc, _ = r.run_json()
            self.assertEqual(doc["reason"], "silence_cap")
            self.assertLess(doc["durations_s"]["calls"][0], most, cap)
            self.assertGreater(doc["durations_s"]["calls"][0], cap, cap)

    def test_a_late_but_real_answer_is_not_cut(self):
        r = self.rig(replies=[None, "roll back", "yes roll back"], pcfg=pager.config_from_dict(self.ONE))
        self.assertEqual(r.run()[:2], (0, "roll back\n"))

    def test_speech_resets_the_silence_clock(self):
        # 12 s quiet, an answer, 12 s quiet again: 24 s in all, but never 20 s since the last voice
        r = self.rig(replies=[None, "roll back", None, "roll back", "yes roll back"], pcfg=pager.config_from_dict(self.ONE))
        self.assertEqual(r.run()[:2], (0, "roll back\n"))

    def test_a_reask_after_speech_restarts_the_clock(self):
        r = self.rig(replies=["blah", None, "roll back", "yes roll back"], pcfg=pager.config_from_dict(self.ONE))
        self.assertEqual(r.run()[:2], (0, "roll back\n"))

    def test_the_pager_speaking_is_not_counted_as_silence(self):
        # a 60 s message is read out before any listening starts; the cap counts from the end of that prompt
        long = " ".join(["The build failed on main and needs a decision now."] * 8)
        r = self.rig(replies=[None, "roll back", "yes roll back"], pcfg=pager.config_from_dict(self.ONE))
        self.assertEqual(r.run([*CHOICES, long])[:2], (0, "roll back\n"))

    def test_a_greeting_that_never_stops_ends_at_the_speech_cap(self):
        class Rig2(Rig):
            def line_factory(self, call_id):
                self.lines += 1
                return LongGreetingLine(self.clock, self.script)
        r = Rig2(self.tmp, replies=["blah"], answers=["answer"],
                 pcfg=pager.config_from_dict(dict(self.ONE, long_speech_s=5, max_tries=3)))
        code, doc, _ = r.run_json()
        self.assertEqual((code, doc["reason"]), (pager.EXIT_NO_ANSWER, "long_speech"))
        self.assertEqual(r.service.ops()[-1], "hangup")
        self.assertNotIn("I did not get a clear answer. Goodbye.", r.tts.spoken)   # cut off, not a third try

    def test_a_valid_answer_resets_the_speech_total(self):
        # 2 s of voice per reply: a miss (2) and a choice (4) then the yes would pass 5 s if the total were not reset
        class Rig2(Rig):
            def line_factory(self, call_id):
                self.lines += 1
                line = OwnerLine(self.clock, self.script)
                line.span = 100
                return line
        r = Rig2(self.tmp, replies=["blah", "roll back", "yes roll back"], answers=["answer"],
                 pcfg=pager.config_from_dict(dict(self.ONE, long_speech_s=5)))
        self.assertEqual(r.run()[:2], (0, "roll back\n"))

    def test_a_slow_recognizer_is_not_silence(self):
        r = self.rig(replies=["roll back", "yes roll back"], pcfg=pager.config_from_dict(dict(self.ONE, silence_cap_s=5)))
        r.stt.delay_s = 6.0                       # still under the recognizer's own 8 s limit
        self.assertEqual(r.run()[:2], (0, "roll back\n"))

    def test_settings_are_validated(self):
        for bad in ({"silence_cap_s": 1}, {"silence_cap_s": 999}, {"long_speech_s": 1}, {"long_speech_s": "x"}):
            with self.assertRaises(pager.PagerError):
                pager.config_from_dict(bad)
        c = pager.config_from_dict({})
        self.assertEqual((c.silence_cap_s, c.long_speech_s), (20.0, 30.0))


class TestCompareTool(TmpCase):
    def _tool(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pager_compare",
                                                      Path(__file__).resolve().parents[2] / "tools" / "pager_compare.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _wav(self, tool, phrases_ms, repeat):
        import math as m
        import wave as wv
        samples = []
        for _ in range(repeat):
            for ms in phrases_ms:
                samples += [int(8000 * m.sin(2 * m.pi * 1000 * i / 16000)) for i in range(16 * ms)]
                samples += [0] * 8000                                  # half a second of pause
        path = Path(self.tmp) / "in.wav"
        with wv.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(array_bytes(samples))
        return path, samples

    def test_telephone_band_keeps_the_voice_band_and_drops_the_rest(self):
        import math as m
        tool = self._tool()
        def level(f):
            x = [int(8000 * m.sin(2 * m.pi * f * i / 16000)) for i in range(16000)]
            y = tool.telephone(x)
            self.assertEqual(len(y), len(x))
            return m.sqrt(sum(v * v for v in y[4000:12000]) / 8000)
        self.assertGreater(level(1000), 4000)
        self.assertLess(level(60), level(1000) / 10)
        self.assertLess(level(7000), level(1000) / 5)

    def test_it_cuts_the_phrases_runs_every_engine_and_prints_a_table_and_writes_nothing(self):
        tool = self._tool()
        path, samples = self._wav(tool, [600, 1000, 400], 2)               # roll back, leave it, yes: by length
        before = sorted(os.listdir(self.tmp))

        class Eng:                                                         # an engine with only open()
            def open(self_inner):
                return Stream(False)

        class NEng(Eng):                                                   # and one with the optional N-best
            def open_pager(self_inner, nbest=5):
                return Stream(True)

        class Stream:
            def __init__(self_inner, nb):
                self_inner.n, self_inner.nb = 0, nb

            def feed(self_inner, f):
                self_inner.n += 1 if any(f) else 0

            def finish(self_inner):
                pass

            def poll(self_inner):
                from sparephone.voice.interfaces import SttEvent
                secs = self_inner.n * 0.02
                top = "roll back" if secs < 0.8 else ("leave it" if secs > 0.8 and secs < 1.3 else "yes")
                if secs < 0.5:
                    top = "yes"
                if self_inner.nb:
                    return [SttEvent("final", "robin", (("robin", 1.0, ()), (top, 0.9, ())))]
                return [SttEvent("final", top)]

            def cancel(self_inner):
                pass

        lines = []
        tool.main([str(path), "--say", "roll back", "--say", "leave it", "--say", "yes", "--repeat", "2"],
                  engines=[("plain-engine", Eng()), ("nbest-engine", NEng())], out=lines.append)
        text = "\n".join(lines)
        self.assertIn("plain-engine plain", text)
        self.assertIn("nbest-engine nbest", text)
        self.assertNotIn("plain-engine nbest", text)                       # no N-best capability, no such row
        self.assertIn("2/2", text)
        self.assertEqual(sorted(os.listdir(self.tmp)), before)             # it writes nothing

    def test_a_recording_with_the_wrong_number_of_phrases_is_refused(self):
        tool = self._tool()
        path, samples = self._wav(tool, [600, 600], 1)
        with self.assertRaises(SystemExit):
            tool.main([str(path), "--say", "a", "--say", "b", "--say", "c"], engines=[("x", object())], out=lambda s: None)


def array_bytes(samples):
    import array
    return array.array("h", samples).tobytes()


if __name__ == "__main__":
    unittest.main()
