"""Unit tests for policy, store, text, events and PhoneService (fake backend).
Run: python3 -m unittest discover -s tests/unit
Everything is written to temp dirs only."""
import os
import sys
import tempfile
import json
import logging
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import policy, status as S, text  # noqa: E402
from sparephone.events import EventBus  # noqa: E402
from sparephone.service import PhoneService  # noqa: E402
from sparephone.store import Ledger, RateLimiter  # noqa: E402
from fakes import OWNER, STRANGER, FakeBackend  # noqa: E402


def write_cfg(path, **over):
    policy.write_config(path, OWNER)
    if over:
        body = Path(path).read_text()
        for k, v in over.items():
            line = f"{k} = {v}\n"
            body = "\n".join(l for l in body.splitlines() if not l.startswith(k + " ")) + "\n" + line
        Path(path).write_text(body)
        os.chmod(path, 0o600)


class TestPolicy(unittest.TestCase):
    def test_dial_validator(self):
        self.assertEqual(policy.validate_dial("+1 (206) 555-0100"), "+12065550100")
        for bad, rule in [("911", "emergency_number"), ("112", "emergency_number"),
                          ("+911", "emergency_number"), ("**21*5550100#", "dial_format"),
                          ("#31#5550100", "dial_format"), ("555", "dial_length"),
                          ("+1234567890123456", "dial_length"), ("12a4567", "dial_format"), ("", "dial_format")]:
            with self.assertRaises(policy.PolicyError) as cm:
                policy.validate_dial(bad)
            self.assertEqual(cm.exception.rule, rule, bad)

    def test_dtmf_validator(self):
        self.assertEqual(policy.validate_dtmf("1234#*AD"), "1234#*AD")
        for bad in ["", "12x", "1" * 33, None, "12 3"]:
            with self.assertRaises(policy.PolicyError):
                policy.validate_dtmf(bad)

    def test_mask_never_shows_more_than_two_digits(self):
        self.assertEqual(policy.mask(OWNER), "…00")

    def test_config_must_be_private(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            write_cfg(p)
            self.assertTrue(policy.load_config(p).loaded)
            os.chmod(p, 0o644)
            cfg = policy.load_config(p)
            self.assertFalse(cfg.loaded)
            self.assertIn("0600", cfg.problem)
            self.assertFalse(policy.load_config(Path(d) / "missing.toml").loaded)

    def test_malformed_booleans_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            for key, val in [("sms_body_access", '"false"'), ("auto_answer", '"yes"'),
                             ("calls_per_hour", '"4"'), ("calls_per_hour", "true")]:
                write_cfg(p, **{key: val})
                cfg = policy.load_config(p)
                self.assertFalse(cfg.loaded, (key, val))
                self.assertFalse(cfg.sms_body_access)

    def test_resolve_allowlist(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            write_cfg(p)
            cfg = policy.load_config(p)
            self.assertEqual(cfg.resolve("owner"), OWNER)
            # National form resolves to the allowlist entry from config, never the caller's string.
            self.assertEqual(cfg.resolve("2065550100"), OWNER)
            self.assertEqual(cfg.resolve("12065550100"), OWNER)
            for prefixed in ["+442065550100", "+332065550100", "02065550100", "+12065550100999",
                             "442065550100"]:
                with self.assertRaises(policy.PolicyError, msg=prefixed) as cm:
                    cfg.resolve(prefixed)
                self.assertEqual(cm.exception.rule, "not_on_allowlist", prefixed)
                self.assertFalse(cfg.is_known(prefixed), prefixed)
            self.assertTrue(cfg.is_known("2065550100"))
            with self.assertRaises(policy.PolicyError) as cm:
                cfg.resolve(STRANGER)
            self.assertEqual(cm.exception.rule, "not_on_allowlist")
            with self.assertRaises(policy.PolicyError) as cm:
                policy.Config().resolve("owner")
            self.assertEqual(cm.exception.rule, "no_config")


class TestPickDevice(unittest.TestCase):
    def test_prefers_connected_pairing(self):
        from sparephone.backend_dbus import pick_device
        a = {"Name": "TestPhone", "Paired": True, "Connected": False, "Address": "A"}
        b = {"Name": "TestPhone", "Paired": True, "Connected": True, "Address": "B"}
        other = {"Name": "Shokz", "Paired": True, "Connected": True, "Address": "C"}
        from fakes import configured_phone_name
        with configured_phone_name("TestPhone"):
            self.assertEqual(pick_device([a, b, other]), "B")
            self.assertEqual(pick_device([a]), "A")
            with self.assertRaises(RuntimeError):
                pick_device([a, dict(a, Address="D")])          # two pairings, neither connected


class TestStore(unittest.TestCase):
    def test_rate_limit_persists_and_slides(self):
        with tempfile.TemporaryDirectory() as d:
            now = [1000.0]
            rl = RateLimiter(Path(d) / "r.json", clock=lambda: now[0])
            self.assertTrue(rl.take("call", 2))
            self.assertTrue(rl.take("call", 2))
            self.assertFalse(rl.take("call", 2))
            rl2 = RateLimiter(Path(d) / "r.json", clock=lambda: now[0])   # "restart"
            self.assertFalse(rl2.take("call", 2))
            now[0] += 3601
            self.assertTrue(rl2.take("call", 2))
            self.assertEqual(oct(os.stat(Path(d) / "r.json").st_mode & 0o777), "0o600")

    def test_ledger_claim_once(self):
        with tempfile.TemporaryDirectory() as d:
            lg = Ledger(Path(d) / "l.json")
            self.assertTrue(lg.claim("a"))
            self.assertFalse(Ledger(Path(d) / "l.json").claim("a"))
            lg.record("a", {"status": "ok"})
            self.assertEqual(lg.get("a"), {"status": "ok"})


class TestText(unittest.TestCase):
    def test_bmessage_length_and_stuffing(self):
        b = text.build_bmessage(OWNER, "héllo\nEND:MSG\nBEGIN:VCARD")
        self.assertIn("\r\n END:MSG\r\n", b)
        self.assertIn("\r\n BEGIN:VCARD\r\n", b)
        self.assertEqual(b.count("END:MSG\r\nEND:BBODY"), 1)
        body = b[b.index("BEGIN:MSG"):b.index("END:BBODY")]
        length = int(b.split("LENGTH:")[1].split("\r\n")[0])
        self.assertEqual(length, len(body.encode()))

    def test_bmessage_rejects_bad_input(self):
        for bad in ["", "a\x00b", "a‮b", "x" * 1001]:
            with self.assertRaises(text.TextError):
                text.build_bmessage(OWNER, bad)
        with self.assertRaises(policy.PolicyError):
            text.build_bmessage("911", "hi")

    def test_mask_codes(self):
        self.assertEqual(text.mask_codes("Your verification code is 618721."),
                         "Your verification code is [code hidden].")
        self.assertEqual(text.mask_codes("RedPocket: Your confirmation code is 635960. If you"),
                         "RedPocket: Your confirmation code is [code hidden]. If you")
        self.assertEqual(text.mask_codes("Use G-482913 to sign in"), "Use G-[code hidden] to sign in")
        keep = "Lunch at 12:30 on 11/21, costs $15.50, call 206-555-0100"
        self.assertEqual(text.mask_codes(keep), keep)

    def test_sanitize_inbound_invisibles(self):
        self.assertEqual(text.sanitize_inbound("o\ufe0fk\U000e0100\u3164!"), "ok!")

    def test_sanitize_inbound(self):
        self.assertEqual(text.sanitize_inbound("a‮b​c\U000e0041d\x07e\nf"), "abcd e\nf")


class TestEvents(unittest.TestCase):
    def test_wait_since_and_timeout(self):
        bus = EventBus()
        bus.emit("call.active", call_id="x")
        self.assertIsNone(bus.wait(["call.active"], timeout=0.05))       # only new events
        self.assertEqual(bus.wait(["call.active"], since=0, timeout=0)["call_id"], "x")
        threading.Timer(0.05, lambda: bus.emit("sms.received", id="m1")).start()
        self.assertEqual(bus.wait(["sms.received"], timeout=2)["id"], "m1")


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.cfg = d / "config.toml"
        write_cfg(self.cfg)
        self.be = FakeBackend()
        self.svc = PhoneService(self.be, config_path=self.cfg, state_dir=d / "state",
                                state_file=d / "call-state.json", dtmf_delay=0.05, dtmf_gap=0.01)
        self.svc.caller_id_wait = 0.3       # tests that need the real 2 s set it
        self.svc.withheld_decline_grace = 0.3
        self.svc._check_routing()            # as start() does: rule_loaded is known before any op
        self.poller = threading.Thread(target=self._poll, daemon=True)
        self.stopping = False
        self.poller.start()

    def _poll(self):
        while not self.stopping:
            self.svc.poll_calls_once()
            time.sleep(0.02)

    def tearDown(self):
        self.stopping = True
        self.poller.join()
        self.tmp.cleanup()


class TestCalls(ServiceCase):
    def test_dial_owner_then_duplicate_call_id(self):
        r = self.svc.op_dial("owner", "c1")
        self.assertEqual(r["status"], S.OK)
        self.assertIn(("dial", OWNER), self.be.log)
        r2 = self.svc.op_dial("owner", "c1")
        self.assertEqual(r2["status"], S.DUPLICATE)
        self.assertEqual(sum(1 for a in self.be.log if a[0] == "dial"), 1)
        self.assertNotIn(OWNER, repr(r) + repr(r2))

    def test_dial_blocked(self):
        self.assertEqual(self.svc.op_dial(STRANGER, "c2")["rule"], "not_on_allowlist")
        self.assertEqual(self.svc.op_dial("911", "c3")["rule"], "emergency_number")
        self.assertEqual(self.svc.op_dial("owner", "")["status"], S.INVALID_ARGUMENT)
        self.assertFalse(any(a[0] == "dial" for a in self.be.log))

    def test_busy_when_any_call_exists(self):
        write_cfg(self.cfg, inbound_answer='"any"')     # allowed, so it rings (not declined)
        self.be.ring(STRANGER)
        time.sleep(0.1)
        self.assertEqual(self.svc.op_dial("owner", "c4")["status"], S.BUSY)

    def test_rate_limit(self):
        write_cfg(self.cfg, calls_per_hour=1)
        self.assertEqual(self.svc.op_dial("owner", "r1")["status"], S.OK)
        path = next(iter(self.be.calls))
        self.be.drop(path)
        time.sleep(0.1)
        self.assertEqual(self.svc.op_dial("owner", "r2")["status"], S.RATE_LIMITED)

    def test_active_starts_audio_and_end_cleans_up(self):
        self.svc.op_dial("owner", "c5")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        ev = self.svc.events.wait(["audio.ready"], since=0, timeout=2)
        self.assertEqual(ev["call_id"], "c5")
        self.assertTrue(os.path.exists(self.svc.state_file))
        r = self.svc.op_hangup()
        self.assertEqual(r["status"], S.OK)
        self.assertTrue(r["hangup_confirmed"])
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=2))
        time.sleep(0.1)
        self.assertIn(("audio_stop",), self.be.log)
        self.assertFalse(os.path.exists(self.svc.state_file))

    def test_hangup_never_touches_a_call_we_do_not_own(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')   # allowed, so it rings (not declined)
        self.be.ring(OWNER)          # an inbound call nobody answered via the service
        time.sleep(0.1)
        self.assertEqual(self.svc.op_hangup()["status"], S.NO_CALL)
        self.assertFalse(any(a[0].startswith("hangup") for a in self.be.log))

    def test_hangup_all_fallback_only_when_ours_is_the_only_call(self):
        self.be.hangup_fails = True
        self.svc.op_dial("owner", "c6")
        self.assertEqual(self.svc.op_hangup()["status"], S.OK)
        self.assertIn(("hangup_all",), self.be.log)

    def test_dtmf_waits_and_sends_one_digit_at_a_time(self):
        self.assertEqual(self.svc.op_send_dtmf("12")["status"], S.NO_CALL)
        self.svc.op_dial("owner", "c7")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["call.active"], since=0, timeout=2)
        r = self.svc.op_send_dtmf("12#")
        self.assertEqual(r["status"], S.OK)
        self.assertEqual([a[1] for a in self.be.log if a[0] == "tone"], ["1", "2", "#"])
        self.assertEqual(self.svc.op_send_dtmf("12x")["status"], S.INVALID_ARGUMENT)


class TestReviewFixes(ServiceCase):
    """Regression tests for the PR #1 review (must-fix 3, 4, 5)."""

    def test_unknown_dial_holds_protection_until_ttl_then_releases(self):
        self.svc.pending_ttl = 0.4
        self.be.dial_creates_call = False             # Dial accepted, no call ever appears
        r = self.svc.op_dial("owner", "u1")
        self.assertEqual(r["status"], S.UNKNOWN)
        self.assertNotIn(("audio_stop",), self.be.log)  # the Dial may still be queued
        self.assertIsNotNone(self.svc.audio)
        time.sleep(0.6)
        self.assertIsNone(self.svc.pending_dial)
        self.assertIn(("audio_stop",), self.be.log)
        self.be.dial_creates_call = True
        manual = self.be.ring(OWNER)
        self.be.set_state(manual, "dialing")          # the owner dials by hand on the phone
        time.sleep(0.1)
        self.assertIsNone(self.svc.owned)
        self.assertEqual(self.svc.op_send_dtmf("1")["status"], S.NO_CALL)
        self.be.drop(manual)
        time.sleep(0.1)
        self.assertEqual(self.svc.op_dial("owner", "u2")["status"], S.OK)   # not stuck busy

    def test_late_appearing_call_keeps_protection(self):
        """Review 2, item 1: a poll that does not show the new call yet must not tear down."""
        self.be.dial_delay = 0.3                      # several polls before GetCalls shows it
        self.assertEqual(self.svc.op_dial("owner", "late")["status"], S.OK)
        self.assertNotIn(("audio_stop",), self.be.log)
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.assertNotIn(("audio_stop",), self.be.log)
        self.svc.op_hangup()

    def test_owned_call_without_audio_fails_closed(self):
        self.svc.op_dial("owner", "noaudio")
        with self.svc.lock:
            self.svc.audio = None                     # protection lost somehow
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=3))
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))

    def test_drift_keeps_hanging_up_until_gone(self):
        self.svc.op_dial("owner", "drift")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["audio.ready"], since=0, timeout=3)
        self.be.hangup_noop = True                    # the first hang-ups do nothing
        self.be.uplink_drifted = True
        self.svc.events.wait(["call.audio_failed"], since=0, timeout=3)
        time.sleep(2.5)
        self.assertGreaterEqual(sum(1 for a in self.be.log if a[0] == "hangup"), 2)
        self.be.hangup_noop = False
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=10))

    def test_drift_check_runs_while_getcalls_fails(self):
        self.svc.op_dial("owner", "drift2")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["audio.ready"], since=0, timeout=3)
        self.be.calls_fail = True
        self.be.uplink_drifted = True
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=3))
        self.be.calls_fail = False

    def test_auto_answer_unknown_result_is_released_not_hung_up(self):
        """Was test_auto_answer_unknown_result_hangs_up. Review 2026-11-28, service
        13a: an accepted Answer that is not active after the full 3 s is released
        like a timed-out one, so auto-answer has no claim left to hang up."""
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self.be.answer_no_effect = True               # Answer accepted but the call never goes active
        p = self.be.ring(STRANGER)
        time.sleep(4.5)
        self.assertEqual(self.be.log.count(("answer", p)), 1)
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertNotIn(("hangup_all",), self.be.log)
        self.assertIsNone(self.svc.owned)
        ev = [e for e in list(self.svc.events.events) if e["type"] == "call.released"]
        self.assertEqual([e["reason"] for e in ev], ["answer_not_active"])

    def test_shutdown_during_pending_dial_keeps_state(self):
        self.be.dial_creates_call = False
        self.svc.pending_ttl = 30
        threading.Thread(target=self.svc.op_dial, args=("owner", "sd"), daemon=True).start()
        time.sleep(0.3)
        self.svc.shutdown()
        self.assertTrue(os.path.exists(self.svc.state_file))    # kept for the guard
        # 1d: under 1c our audio is stopped first (the sinks are permanent and the
        # phone's streams never autoconnect, so there is no fallback to guard
        # against); before 1c the per-call sinks had to stay up here.
        self.assertIsNone(self.svc.audio)

    def test_dial_timeout_that_still_lands_is_unknown_and_ended(self):
        """2b-1: a timed-out Dial whose call appears is unknown to the caller and ended."""
        self.be.dial_raises = TimeoutError("D-Bus call timed out")   # the call still happens
        r = self.svc.op_dial("owner", "t1")
        self.assertEqual(r["status"], S.UNKNOWN, r)
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))
        self.assertTrue(any(a[0] == "hangup" for a in self.be.log))

    def test_dial_timeout_whose_call_appears_late_is_ended(self):
        self.be.dial_raises = TimeoutError("late")
        self.be.dial_creates_call = False
        r = self.svc.op_dial("owner", "t3")
        self.assertEqual(r["status"], S.UNKNOWN)
        p = self.be.ring(OWNER)                          # the Dial lands after the wait
        self.be.set_state(p, "dialing")
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))
        self.assertIn(("hangup", p), self.be.log)

    def test_our_dial_with_a_number_that_fills_in_later_is_adopted(self):
        """2b-2: adoption used to happen only on the first poll that listed the call."""
        self.be.dial_creates_call = False
        threading.Thread(target=self.svc.op_dial, args=("owner", "late-num"), daemon=True).start()
        time.sleep(0.2)
        p = self.be.ring("")                             # first sighting: no number yet
        self.be.set_state(p, "dialing")
        time.sleep(0.3)
        self.assertIsNone(self.svc.owned)
        with self.be.lock:
            self.be.calls[p]["number"] = OWNER           # the number appears a poll later
        time.sleep(0.3)
        self.assertEqual(self.svc.owned and self.svc.owned["call_id"], "late-num")
        self.svc.op_hangup()

    def test_international_prefix_forms_match(self):
        self.assertTrue(policy.same_number("011" + OWNER[1:], OWNER))
        self.assertTrue(policy.same_number("00" + OWNER[1:], OWNER))
        self.be.dial_creates_call = False
        threading.Thread(target=self.svc.op_dial, args=("owner", "intl"), daemon=True).start()
        time.sleep(0.2)
        p = self.be.ring("011" + OWNER[1:])
        self.be.set_state(p, "alerting")
        time.sleep(0.3)
        self.assertEqual(self.svc.owned and self.svc.owned["call_id"], "intl")
        self.svc.op_hangup()

    def test_window_ending_with_a_numberless_call_is_reported_not_touched(self):
        self.be.dial_creates_call = False
        self.svc.pending_ttl = 0.3
        r = self.svc.op_dial("owner", "nonum")
        self.assertEqual(r["status"], S.UNKNOWN)
        p = self.be.ring("")
        self.be.set_state(p, "active")
        ev = self.svc.events.wait(["call.unclaimed"], since=0, timeout=3)
        self.assertEqual(ev and ev["call_id"], "nonum")
        self.assertTrue(self.svc.op_status()["unclaimed_call"])
        time.sleep(0.3)
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertIsNone(self.svc.owned)

    def test_dial_timeout_after_the_call_was_already_adopted_is_ended(self):
        """Review: on the real phone the call appears ~1 s after Dial, NoReply comes
        at 6 s; by then the poller has adopted the call without the end flag."""
        self.be.dial_block = 0.6                         # several polls see and adopt the call
        self.be.dial_raises = TimeoutError("NoReply")
        r = self.svc.op_dial("owner", "late-noreply")
        self.assertEqual(r["status"], S.UNKNOWN, r)
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))
        self.assertTrue(any(a[0] == "hangup" for a in self.be.log))

    def _assert_released_not_ended(self, p):
        self.assertIsNotNone(self.svc.events.wait(["call.released"], since=0, timeout=5))
        time.sleep(0.6)
        self.assertNotIn(("hangup", p), self.be.log)      # rule two: never ended
        self.assertIn(p, self.be.calls)                   # still up
        self.assertIsNone(self.svc.owned)
        self.assertIsNone(self.svc.audio)                 # our audio torn down

    def test_answer_timeout_after_the_call_went_active_is_released(self):
        """Final read (rule two): a timed-out Answer whose call goes active may be a
        person answering on the handset; it used to be hung up. 'answer_block':
        the call goes active while Answer is still blocked."""
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.be.answer_block = 0.6
        self.be.answer_raises = TimeoutError("NoReply")
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        self._assert_released_not_ended(p)

    def test_answer_timeout_that_still_answers_is_released(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.be.answer_raises = TimeoutError("NoReply")  # the fake still answers
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        self._assert_released_not_ended(p)

    def test_answer_timeout_then_a_person_answers_later_is_released(self):
        """The reader's script: Answer times out, nothing for 3 s, then the call goes
        active (a person on the handset): released, never hung up."""
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.be.answer_raises = TimeoutError("NoReply")
        self.be.answer_no_effect = True                   # our Answer does nothing ...
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        self.be.set_state(p, "active")                    # ... a person answers later
        self._assert_released_not_ended(p)

    def test_dial_timeout_without_a_call_is_unknown_not_error(self):
        self.be.dial_raises = TimeoutError("D-Bus call timed out")
        self.be.dial_creates_call = False
        r = self.svc.op_dial("owner", "t2")
        self.assertEqual(r["status"], S.UNKNOWN)
        self.assertEqual(self.svc.op_dial("owner", "t2")["status"], S.DUPLICATE)

    def test_answer_timeout_is_unknown(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.ring(OWNER)
        time.sleep(0.1)
        self.be.answer_raises = TimeoutError("D-Bus call timed out")
        self.assertIn(self.svc.op_answer()["status"], (S.UNKNOWN, S.OK))
        self.assertNotEqual(self.svc.op_answer()["status"], S.ERROR)

    def test_audio_prepared_before_dial(self):
        self.svc.op_dial("owner", "a1")
        kinds = [a[0] for a in self.be.log]
        self.assertLess(kinds.index("audio_prepare"), kinds.index("dial"))

    def test_audio_prepare_failure_means_no_dial(self):
        self.be.prepare_raises = RuntimeError("pactl failed")
        r = self.svc.op_dial("owner", "a2")
        self.assertEqual(r["status"], S.ERROR)
        self.assertFalse(any(a[0] == "dial" for a in self.be.log))

    def test_uplink_move_failure_hangs_up(self):
        self.be.attach_raises = RuntimeError("uplink not on call_tx.monitor")
        self.svc.op_dial("owner", "a3")
        ev = self.svc.events.wait(["call.audio_failed"], since=0, timeout=3)
        self.assertIsNotNone(ev)
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))
        self.assertTrue(any(a[0] == "hangup" for a in self.be.log))
        self.assertEqual(self.be.calls, {})

    def test_attach_grace_comes_from_the_backend_when_it_sets_one(self):
        # The Mac route links ~5 s after an incoming answer: a 5 s grace hung up a real call
        from sparephone.backend_bumble import BumbleBackend
        from sparephone.service import ATTACH_GRACE
        self.assertEqual(self.svc.attach_grace, ATTACH_GRACE)        # FakeBackend sets none
        self.assertGreaterEqual(BumbleBackend.attach_grace, 14.0)
        from sparephone.macbt.sco import NO_STREAMS_SECONDS
        from sparephone.voice.talk import AUDIO_WAIT_S
        self.assertGreaterEqual(NO_STREAMS_SECONDS, BumbleBackend.attach_grace)   # routing must not cut the grace short
        self.assertGreater(AUDIO_WAIT_S, BumbleBackend.attach_grace)              # nor the voice agent's own wait
        be = FakeBackend()
        be.attach_grace = 15.0
        d = Path(self.tmp.name)
        svc = PhoneService(be, config_path=self.cfg, state_dir=d / "state2", state_file=d / "cs2.json")
        self.assertEqual(svc.attach_grace, 15.0)

    def test_uplink_never_attached_hangs_up_after_grace(self):
        self.be.attach_ready = False                    # streams never show up
        self.svc.attach_grace = 0.3
        self.svc.op_dial("owner", "a4")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=3))
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))

    def test_uplink_drift_during_call_hangs_up(self):
        """Seen live: restoring the default source dragged the uplink onto the laptop mic."""
        self.svc.op_dial("owner", "a5")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.uplink_drifted = True
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=3))
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))

    def test_ring_prepares_silent_source_before_answer(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.2)
        self.assertIn(("audio_prepare",), self.be.log)       # at ring, before any answer
        self.assertFalse(any(a[0] == "answer" for a in self.be.log))
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.assertEqual(sum(1 for a in self.be.log if a[0] == "audio_prepare"), 1)
        self.svc.op_hangup()

    def test_ring_prepare_torn_down_if_never_answered(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.2)
        self.be.drop(p)
        time.sleep(0.2)
        self.assertIn(("audio_stop",), self.be.log)
        self.assertIsNone(self.svc.audio)

    def test_no_ring_prepare_when_answering_is_off(self):
        self.be.ring(STRANGER)
        time.sleep(0.2)
        self.assertNotIn(("audio_prepare",), self.be.log)

    def test_failed_answer_prepare_leaves_no_stale_state(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.prepare_raises = RuntimeError("default source did not switch")
        p = self.be.ring(STRANGER)
        time.sleep(0.2)
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.ERROR)
        self.assertIn("did not switch", r["detail"])     # the message, not just the type
        self.be.drop(p)
        time.sleep(0.3)
        self.assertFalse(os.path.exists(self.svc.state_file))

    def test_getcalls_failure_keeps_ownership_and_audio(self):
        self.svc.op_dial("owner", "g1")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["audio.ready"], since=0, timeout=2)
        self.be.calls_fail = True                      # one GetCalls hiccup
        time.sleep(0.2)
        self.assertIsNotNone(self.svc.owned)
        self.assertNotIn(("audio_stop",), self.be.log)
        self.be.calls_fail = False
        time.sleep(0.1)
        self.assertEqual(self.svc.op_hangup()["status"], S.OK)


class TestHumanCallsAreNeverTouched(ServiceCase):
    """Review batch 2: the service never hangs up a call a person placed or
    answered on the handset; it reports it (call.foreign) and leaves it alone."""

    def test_hand_dialed_call_is_reported_not_ended(self):
        p = self.be.ring(OWNER)
        self.be.set_state(p, "dialing")
        self.assertIsNotNone(self.svc.events.wait(["call.foreign"], since=0, timeout=2))
        self.be.set_state(p, "active")
        time.sleep(0.4)
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertNotIn(("hangup_all",), self.be.log)

    def test_call_answered_on_the_phone_is_left_alone(self):
        write_cfg(self.cfg, inbound_answer='"any"')     # allowed, so it rings (not declined)
        p = self.be.ring(STRANGER)
        time.sleep(0.1)
        self.be.set_state(p, "active")
        time.sleep(0.4)
        self.assertNotIn(("hangup", p), self.be.log)

    def test_hidden_outgoing_call_survives_going_active(self):
        """Review 6: the exemption used to end when the call went active."""
        p = self.be.ring("")
        self.be.set_state(p, "dialing")
        time.sleep(0.2)
        self.be.set_state(p, "active")
        time.sleep(0.4)
        self.assertNotIn(("hangup", p), self.be.log)

    def test_emergency_callback_answered_on_handset_is_left_alone(self):
        """Review 8: a callback from an ordinary number, answered by a person."""
        write_cfg(self.cfg, inbound_answer='"any"')     # allowed, so it rings (not declined)
        p = self.be.ring("911")
        self.be.set_state(p, "dialing")
        time.sleep(0.2)
        self.be.drop(p)
        cb = self.be.ring("+12065550123")
        time.sleep(0.1)
        self.be.set_state(cb, "active")
        time.sleep(0.4)
        self.assertNotIn(("hangup", cb), self.be.log)

    def test_handset_dial_inside_pending_window_is_not_adopted(self):
        """Review 7: a 911 (or any other number) dialed by hand while our Dial is pending."""
        self.be.dial_creates_call = False
        self.svc.pending_ttl = 2
        threading.Thread(target=self.svc.op_dial, args=("owner", "pend"), daemon=True).start()
        time.sleep(0.2)
        for number in ("911", STRANGER, ""):
            p = self.be.ring(number)
            self.be.set_state(p, "dialing")
            time.sleep(0.2)
            self.assertIsNone(self.svc.owned, number)
            self.assertEqual(self.svc.op_hangup()["status"], S.NO_CALL)
            self.assertNotIn(("hangup", p), self.be.log)
            self.be.drop(p)
            time.sleep(0.1)

    def test_our_dial_first_seen_active_is_adopted(self):
        """Review: GetCalls failing while it rang must not make us hang up our own call."""
        self.be.dial_creates_call = False
        threading.Thread(target=self.svc.op_dial, args=("owner", "seenactive"), daemon=True).start()
        time.sleep(0.2)
        p = self.be.ring(OWNER)
        self.be.set_state(p, "active")
        time.sleep(0.3)
        self.assertEqual(self.svc.owned and self.svc.owned["call_id"], "seenactive")
        self.assertNotIn(("hangup", p), self.be.log)

    def test_emergency_caller_is_never_answered(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        p = self.be.ring("911")
        time.sleep(0.5)
        self.assertNotIn(("answer", p), self.be.log)
        self.assertIn(self.svc.op_answer()["rule"], ("emergency_caller", "emergency_window"))

    def test_hangup_all_never_used_when_another_call_exists(self):
        self.be.hangup_fails = True
        self.svc.op_dial("owner", "hall")
        other = self.be.ring(STRANGER)          # a second call nobody owns
        time.sleep(0.1)
        self.svc.op_hangup()
        self.assertNotIn(("hangup_all",), self.be.log)

    def test_waiting_call_that_becomes_incoming_gets_an_id(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        self.be.set_state(p, "waiting")
        time.sleep(0.1)
        self.be.set_state(p, "incoming")
        ev = self.svc.events.wait(["call.incoming"], since=0, timeout=2)
        self.assertTrue(ev and ev["call_id"])
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.OK)
        time.sleep(0.4)
        self.assertNotIn(("hangup", p), self.be.log)      # used to be hung up (failing None == None)

    def test_call_ended_normally_is_not_kept_for_readoption(self):
        self.svc.op_dial("owner", "normal")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["audio.ready"], since=0, timeout=3)
        self.be.drop(path)
        time.sleep(0.3)
        self.assertIsNone(self.svc.lost_owned)
        self.assertIn(("audio_stop",), self.be.log)

    def _drop_and_return(self, number, state="active"):
        self.svc.op_dial("owner", "keep")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["audio.ready"], since=0, timeout=3)
        self.be.calls_fail = True
        time.sleep(0.2)
        with self.be.lock:
            c = self.be.calls.pop(path)
        self.be.calls_fail = False
        time.sleep(0.8)
        with self.be.lock:
            self.be.calls["/fake/call99"] = dict(c, number=number, state=state)

    def test_our_call_reappearing_after_a_link_drop_is_readopted(self):
        self._drop_and_return(OWNER)
        ev = self.svc.events.wait(["call.readopted"], since=0, timeout=2)
        self.assertEqual(ev and ev["call_id"], "keep")
        time.sleep(0.5)
        self.assertNotIn(("audio_stop",), self.be.log)
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.assertEqual(self.svc.op_hangup("keep")["status"], S.OK)

    def test_a_different_call_after_a_link_drop_is_not_readopted(self):
        """Review: re-adoption used to compare nothing about the call."""
        self._drop_and_return(STRANGER)
        time.sleep(0.4)
        self.assertIsNone(self.svc.owned)
        self.assertNotIn(("hangup", "/fake/call99"), self.be.log)

    def test_link_flap_after_our_own_hangup_is_not_readopted(self):
        self.svc.op_dial("owner", "flap")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["audio.ready"], since=0, timeout=3)
        self.be.calls_fail = True
        self.svc.hangup_requested = "flap"
        with self.be.lock:
            c = self.be.calls.pop(path)
        time.sleep(0.2)
        self.be.calls_fail = False
        time.sleep(0.3)
        with self.be.lock:
            self.be.calls["/fake/call98"] = c
        time.sleep(0.4)
        self.assertIsNone(self.svc.owned)


class TestIsEmergency(unittest.TestCase):
    def test_numbers(self):
        for n in ("911", "+911", "112", "0112", "988", "311", "61016", "999"):
            self.assertTrue(policy.is_emergency(n), n)
        for n in ("", "+12065550100", "2065550100"):
            self.assertFalse(policy.is_emergency(n), n)


class TestRuleLoaded(ServiceCase):
    """1c: no dial or answer while WirePlumber has not loaded the routing rule."""

    def test_no_dial_without_the_rule(self):
        self.be.rule_loaded = False
        time.sleep(0.3)                                  # a poll sees it
        r = self.svc.op_dial("owner", "nr1")
        self.assertEqual((r["status"], r.get("rule")), (S.UNAVAILABLE, "routing_rule_not_loaded"))
        self.assertFalse(any(a[0] == "dial" for a in self.be.log))

    def test_no_answer_and_no_decline_without_the_rule(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self.be.rule_loaded = False
        time.sleep(0.3)
        p = self.be.ring(STRANGER)
        time.sleep(0.5)
        self.assertNotIn(("answer", p), self.be.log)
        self.assertNotIn(("hangup", p), self.be.log)     # left ringing, not sent to voicemail
        self.assertEqual(self.svc.op_answer()["rule"], "routing_rule_not_loaded")

    def test_unknown_rule_state_blocks_like_missing(self):
        """1e: None (no card, a card without form-factor, no address) used to let
        dial and answer through."""
        self.be.rule_loaded = None
        time.sleep(0.3)
        r = self.svc.op_dial("owner", "nr3")
        self.assertEqual((r["status"], r.get("rule")), (S.UNAVAILABLE, "routing_rule_not_loaded"))
        self.assertFalse(any(a[0] == "dial" for a in self.be.log))


class TestPairingStatus(ServiceCase):
    def test_status_shows_the_pairing_agent_and_pairable_state(self):
        self.be.bt_agent = True
        p = self.svc.op_status()["pairing"]
        self.assertEqual(p, {"agent_active": True, "pairable": False, "discoverable": False})


class TestRoutingEveryPoll(ServiceCase):
    """Batch 1b: the service's own routing check (mutants 8a-8d, 6c survived)."""

    def test_unsafe_with_no_call_raises_one_event_then_recovers(self):
        self.be.routing_unsafe = True
        time.sleep(0.2)
        st = self.svc.op_status()
        self.assertFalse(st["routing"]["ok"])
        self.assertIsNotNone(st["routing"]["age_s"])
        evs = [e for e in self.svc.events.events if e["type"] == "routing.unsafe"]
        self.assertEqual(len(evs), 1)                  # once, not every poll
        self.be.routing_unsafe = False
        self.assertIsNotNone(self.svc.events.wait(["routing.safe"], since=0, timeout=2))

    def test_raising_check_is_reported_unsafe(self):
        self.be.routing_raises = RuntimeError("pw-dump failed")
        time.sleep(0.2)
        r = self.svc.op_status()["routing"]
        self.assertFalse(r["ok"])
        self.assertTrue(r.get("unreadable"))
        self.be.routing_raises = None

    def test_check_runs_while_getcalls_fails(self):
        self.be.calls_fail = True
        n0 = getattr(self.be, "routing_calls", 0)
        time.sleep(0.3)
        self.assertGreater(self.be.routing_calls, n0)
        self.be.calls_fail = False

    def _active_owned_call(self, cid):
        self.svc.op_dial("owner", cid)
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        return path

    def test_one_unreadable_read_does_not_end_a_call_two_in_a_row_do(self):
        self.svc.call_poll = 10                        # drive polls by hand below
        self.stopping = True
        self.poller.join()
        path = self._active_owned_call_manual("ur")
        self.be.routing_raises = RuntimeError("one slow pw-dump")
        self.svc.poll_calls_once()
        self.be.routing_raises = None
        self.svc.poll_calls_once()
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.be.routing_raises = RuntimeError("still failing")
        self.svc.poll_calls_once()
        self.svc.poll_calls_once()
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=1))

    def _active_owned_call_manual(self, cid):
        t = threading.Thread(target=self.svc.op_dial, args=("owner", cid))
        t.start()
        for _ in range(50):
            self.svc.poll_calls_once()
            if self.svc.owned:
                break
            time.sleep(0.02)
        t.join()
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        for _ in range(10):
            self.svc.poll_calls_once()
        self.assertTrue(self.svc.audio_attached)
        return path

    def test_a_definite_violation_acts_at_once(self):
        self.stopping = True
        self.poller.join()
        self._active_owned_call_manual("viol")
        self.be.uplink_drifted = True
        self.svc.poll_calls_once()
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=1))
        self.be.uplink_drifted = False

    def test_active_call_with_no_identified_streams_is_unsafe(self):
        import sparephone.service as sm
        old = sm.ACTIVE_STREAMS_GRACE
        sm.ACTIVE_STREAMS_GRACE = 0.1
        try:
            self.be.no_streams = True
            self._active_owned_call("nostreams")
            self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=3))
        finally:
            sm.ACTIVE_STREAMS_GRACE = old
            self.be.no_streams = False

    def test_an_edge_process_dying_fails_the_call_closed_and_tears_down(self):
        """1c B: a held pw-link (or the player/recorder) exiting early ends the call."""
        self._active_owned_call("edge")
        self.be.edge_died = True
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=3))
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))
        time.sleep(0.3)
        self.assertIn(("audio_stop",), self.be.log)
        self.be.edge_died = False

    def test_failing_level_keeper_never_ends_the_call_and_runs_after_the_check(self):
        self._active_owned_call("level")
        self.be.level_fails = True
        time.sleep(0.4)
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.assertIn(("keep_level",), self.be.log)
        self.be.level_fails = False
        self.svc.op_hangup()


class TestFreshReads(ServiceCase):
    """2b should-fix: dial and answer act on a fresh call list."""

    def test_no_dial_while_the_call_list_cannot_be_read(self):
        self.be.calls_fail = True
        r = self.svc.op_dial("owner", "fr1")
        self.be.calls_fail = False
        self.assertEqual(r["status"], S.UNAVAILABLE)
        self.assertFalse(any(a[0] == "dial" for a in self.be.log))

    def test_an_already_active_call_is_not_claimed(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.stopping = True
        self.poller.join()
        p = self.be.ring(STRANGER)
        self.svc.poll_calls_once()                        # the service sees it ringing
        self.be.set_state(p, "active")                    # a person answers on the handset
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.NO_CALL)
        self.assertIn("a person answered", r["detail"])
        self.assertIsNone(self.svc.owned)
        self.assertNotIn(("answer", p), self.be.log)


class TestCallIdentity(ServiceCase):
    """2b-4: ownership is path + number + direction, and no hang-up on stale data."""

    def _own_active(self, cid):
        self.svc.op_dial("owner", cid)
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        return path

    def test_a_different_call_at_our_path_is_not_ours(self):
        path = self._own_active("id1")
        with self.be.lock:                               # the path is reused by a stranger's call
            self.be.calls[path] = {"state": "active", "number": STRANGER}
        self.assertIsNotNone(self.svc.events.wait(["call.identity_changed"], since=0, timeout=2))
        self.assertIsNone(self.svc.owned)
        self.assertEqual(self.svc.op_hangup()["status"], S.NO_CALL)
        self.assertNotIn(("hangup", path), self.be.log)

    def test_no_hangup_while_the_call_list_cannot_be_read(self):
        path = self._own_active("id2")
        self.be.calls_fail = True
        self.svc._hangup_path(path, dict(self.svc.owned))
        self.assertNotIn(("hangup", path), self.be.log)
        self.be.calls_fail = False
        self.svc.op_hangup()

    def test_no_hangup_to_a_path_that_became_an_emergency_call(self):
        path = self._own_active("id3")
        self.stopping = True                             # freeze the cached list
        self.poller.join()
        with self.be.lock:
            self.be.calls[path] = {"state": "active", "number": "911"}
        self.svc._hangup_path(path, dict(self.svc.owned))
        self.assertNotIn(("hangup", path), self.be.log)

    def test_decline_rereads_before_acting(self):
        self.stopping = True                             # freeze the poller: the cache stays stale
        self.poller.join()
        p = self.be.ring(STRANGER)
        self.svc.poll_calls_once = lambda: None
        with self.svc.lock:
            self.svc.calls = {p: {"path": p, "state": "incoming", "number": STRANGER, "inbound_id": "in-x",
                                  "seen_seq": 1}}
        self.assertTrue(self.svc._same_ringing_call(p, "in-x", 1))   # the same call: only the re-read stops it
        with self.be.lock:                               # the phone now shows an emergency number
            self.be.calls[p]["number"] = "911"
        self.svc._decline(p, "in-x", STRANGER, "not_on_allowlist", attempts=1, seen_seq=1)
        self.assertNotIn(("hangup", p), self.be.log)

    def test_identity_change_tears_down_audio_and_clears_state(self):
        path = self._own_active("id5")
        with self.be.lock:
            self.be.calls[path] = {"state": "active", "number": STRANGER}
        self.assertIsNotNone(self.svc.events.wait(["call.identity_changed"], since=0, timeout=2))
        time.sleep(0.2)
        self.assertIn(("audio_stop",), self.be.log)
        self.assertIsNone(self.svc.audio)
        f = Path(self.svc.state_file)                     # cleared: no owned path (or removed)
        self.assertTrue(not f.exists() or json.loads(f.read_text())["owned_path"] is None)

    def test_first_seen_marker_must_match(self):
        owned = {"number": OWNER, "direction": "outgoing", "seen_seq": 3}
        c = {"state": "active", "number": OWNER}
        self.assertTrue(PhoneService._same_call(dict(owned), c, {"seen_seq": 3}))
        self.assertFalse(PhoneService._same_call(dict(owned), c, {"seen_seq": 4}))


class TestHangupNeverOnStaleData(ServiceCase):
    """1e: the two remaining stale-data hang-up paths."""

    def _hp(self, p):
        """_hangup_path with whichever signature the code under test has (so the
        same test can be run against the code before 1e)."""
        import inspect
        if len(inspect.signature(self.svc._hangup_path).parameters) >= 2:
            return self.svc._hangup_path(p, dict(self.svc.owned))
        return self.svc._hangup_path(p)

    def _own_active(self, cid):
        self.svc.op_dial("owner", cid)
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        return p

    def test_a_running_hangup_stops_when_ownership_is_dropped(self):
        p = self._own_active("hs1")
        self.be.hangup_noop = True                       # the phone ignores our hang-ups
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("r", self.svc.op_hangup()))
        t.start()
        time.sleep(0.4)
        with self.be.lock:                               # the path is now a stranger's call
            self.be.calls[p] = {"state": "active", "number": STRANGER}
        self.assertIsNotNone(self.svc.events.wait(["call.identity_changed"], since=0, timeout=2))
        n_at_change = sum(1 for a in self.be.log if a == ("hangup", p))
        t.join(10)
        self.assertEqual(res["r"]["status"], S.NO_CALL)
        self.assertLessEqual(sum(1 for a in self.be.log if a == ("hangup", p)), n_at_change + 0,
                             "hang-ups kept going to a call that is no longer ours")

    def test_an_empty_fresh_number_never_matches(self):
        p = self._own_active("hs2")
        self.stopping = True
        self.poller.join()
        with self.be.lock:
            self.be.calls[p]["number"] = ""
        self.assertFalse(self._hp(p))
        self.assertNotIn(("hangup", p), self.be.log)

    def test_no_hangup_all_on_a_list_read_before_a_slow_hangup(self):
        p = self._own_active("hs3")
        self.stopping = True
        self.poller.join()
        self.be.hangup_block = 0.5
        self.be.hangup_fails = True
        self.be.during_hangup = lambda: self.be.set_state(self.be.ring("911"), "dialing")   # a person dials 911
        self._hp(p)
        self.assertNotIn(("hangup_all",), self.be.log)
        self.assertTrue(any(c["number"] == "911" for c in self.be.calls.values()))


class TestRefusalsClearStateAndNoReadoptionOfAnsweredCalls(ServiceCase):
    """1e item 6."""

    def _state_owned_path(self):
        f = Path(self.svc.state_file)
        return json.loads(f.read_text()).get("owned_path") if f.exists() else None

    def test_a_refused_answer_leaves_no_owned_path_in_the_state(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.stopping = True
        self.poller.join()
        p = self.be.ring(STRANGER)
        self.svc.poll_calls_once()
        self.be.set_state(p, "active")                    # a person answered on the handset
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.NO_CALL)
        self.assertIsNone(self._state_owned_path())

    def test_refusal_while_the_list_is_unreadable_clears_the_state_too(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.stopping = True
        self.poller.join()
        p = self.be.ring(STRANGER)
        self.svc.poll_calls_once()
        self.be.calls_fail = True
        r = self.svc.op_answer()
        self.be.calls_fail = False
        self.assertEqual(r["status"], S.UNAVAILABLE)
        self.assertIsNone(self._state_owned_path())

    def test_a_callback_answered_on_the_handset_is_not_readopted(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="false")   # the owner just rings
        self.svc.op_dial("owner", "ra1")
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.calls_fail = True                         # the link drops ...
        time.sleep(0.3)
        self.be.drop(ours)
        self.be.calls_fail = False
        time.sleep(0.3)
        cb = self.be.ring(OWNER)                          # ... the owner calls back,
        time.sleep(0.3)
        self.be.set_state(cb, "active")                   # a person answers on the handset
        time.sleep(0.6)
        self.assertIsNone(self.svc.events.wait(["call.readopted"], since=0, timeout=0))
        self.assertIsNone(self.svc.owned)
        self.assertNotIn(("hangup", cb), self.be.log)


class TestDetachWhileAPersonsCallIsActive(ServiceCase):
    """2b-3: our held call plus a person's active call: none of our audio attached."""

    def test_detach_then_reattach(self):
        self.svc.op_dial("owner", "held")
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.set_state(ours, "held")
        write_cfg(self.cfg, inbound_answer='"any"')
        person = self.be.ring(STRANGER)
        self.be.set_state(person, "active")              # answered on the handset
        self.assertIsNotNone(self.svc.events.wait(["audio.detached"], since=0, timeout=2))
        self.assertIn(("audio_stop",), self.be.log)
        self.assertIsNone(self.svc.audio)
        time.sleep(0.3)
        self.assertNotIn(("hangup", person), self.be.log)
        self.assertNotIn(("hangup", ours), self.be.log)      # our held call is not ended either
        since = self.svc.events.latest_seq()
        self.be.drop(person)
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=since, timeout=3))
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.svc.op_hangup()


class TestFailClosedWithoutCallList(ServiceCase):
    """Peer review: with GetCalls failing (no hang-up can be sent) and the check
    reporting a bad link, all our edges and the player are gone within one poll."""

    def test_edges_and_player_gone_within_one_poll(self):
        self.svc.op_dial("owner", "fc1")
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.stopping = True                             # drive polls by hand
        self.poller.join()
        self.be.calls_fail = True
        self.be.graph_state = "mic"                      # a bad link onto the uplink
        self.svc.poll_calls_once()                       # ONE poll
        self.assertIn(("audio_stop",), self.be.log)
        self.assertIsNone(self.svc.audio)
        self.assertFalse(self.svc.audio_attached)
        self.assertNotIn(("hangup", p), self.be.log)     # nothing sent on an unreadable list
        self.be.calls_fail = False
        self.be.graph_state = "pinned"
        for _ in range(40):                              # the list comes back: hung up
            self.svc.poll_calls_once()
            if ("hangup", p) in self.be.log:
                break
            time.sleep(0.05)
        self.assertIn(("hangup", p), self.be.log)


class TestStatusAfterTheLinkIsStoppedForGood(ServiceCase):
    """Hardware 2026-11-29: after the injected USB fault the log said the hang-up was confirmed, yet status kept
    showing the call active. With the link stopped for good the call list cannot be read, so the last view is
    only a memory: status must say so, never "active"."""

    def active_call(self):
        self.svc.op_dial("owner", "sf1")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.stopping = True
        self.poller.join()
        self.svc.poll_calls_once()
        return path

    def stop_for_good(self, fatal_hangup):
        self.be.calls_fail = True
        stopped = {"telephony": False, "card": False, "stopped_for_good": True, "state": "FATAL"}
        if fatal_hangup is not None:
            stopped["fatal_hangup"] = fatal_hangup
        self.be.link_status = lambda: stopped

    def test_a_confirmed_hangup_shows_as_the_last_known_state_not_active(self):
        self.active_call()
        self.assertEqual(self.svc.op_status()["call"]["state"], "active")
        self.stop_for_good({"confirmed": True, "after_s": 0.2})
        self.svc.poll_calls_once()
        call = self.svc.op_status()["call"]
        self.assertEqual(call["state"], "unknown_after_fault")
        self.assertEqual((call["last_known_state"], call["audio"]), ("active", False))
        self.assertEqual((call["hangup_confirmed"], call["hangup_after_s"]), (True, 0.2))
        self.assertEqual(self.svc.op_watch_status()["call"]["state"], "unknown_after_fault")

    def test_an_unconfirmed_or_unattempted_hangup_says_so(self):
        self.active_call()
        self.stop_for_good({"confirmed": False, "after_s": None})
        call = self.svc.op_status()["call"]
        self.assertEqual((call["state"], call["hangup_confirmed"], call["hangup_after_s"]),
                         ("unknown_after_fault", False, None))

    def test_a_link_that_is_not_stopped_keeps_reporting_the_call_as_before(self):
        self.active_call()
        self.be.calls_fail = True                       # a link loss that may heal: the last view stands
        self.svc.poll_calls_once()
        call = self.svc.op_status()["call"]
        self.assertEqual(call["state"], "active")
        self.assertNotIn("hangup_confirmed", call)

    def test_a_stopped_link_never_hangs_up_or_dials_on_the_stale_entry(self):
        self.active_call()
        self.stop_for_good({"confirmed": True, "after_s": 0.2})
        for _ in range(5):
            self.svc.poll_calls_once()
        self.assertFalse(any(a[0].startswith("hangup") for a in self.be.log), self.be.log)


class TestCallerIdWait(ServiceCase):
    """1e (rule two): a ringing call listed before its caller ID arrives used to
    be decided at once: the owner was declined in allowlist mode, and an
    emergency caller was declined before its number (and the window) came."""

    def setUp(self):
        super().setUp()
        self.svc.caller_id_wait = 2.0

    def _ring_then_number(self, number, after=0.6):
        p = self.be.ring("")                             # listed with no number yet
        time.sleep(after)
        with self.be.lock:
            self.be.calls[p]["number"] = number          # the caller ID arrives
        return p

    def test_owner_whose_number_arrives_late_is_not_declined(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="false")
        p = self._ring_then_number(OWNER)
        time.sleep(1.0)
        self.assertNotIn(("hangup", p), self.be.log)
        ev = self.svc.events.wait(["call.incoming"], since=0, timeout=1)
        self.assertTrue(ev and ev["caller_known"] and not ev["caller_hidden"])

    def test_emergency_caller_whose_number_arrives_late_is_untouched_and_opens_the_window(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        p = self._ring_then_number("911")
        time.sleep(1.0)
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertNotIn(("answer", p), self.be.log)
        self.assertTrue(self.svc.in_emergency_window())

    def test_no_caller_id_within_the_bound_is_withheld(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        t0 = time.monotonic()
        p = self.be.ring("")
        ev = self.svc.events.wait(["call.declined"], since=0, timeout=5)
        self.assertIsNotNone(ev)
        self.assertGreaterEqual(time.monotonic() - t0, 1.9)   # not before the wait
        inc = self.svc.events.wait(["call.incoming"], since=0, timeout=0)
        self.assertTrue(inc["caller_hidden"])
        self.assertIn(("hangup", p), self.be.log)

    def test_an_emergency_number_arriving_after_the_wait_is_not_declined(self):
        """Final read (rule two): 911 arriving at 2.5 s was declined at 2.2 s as a
        withheld caller, and the window never opened."""
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        self.svc.withheld_decline_grace = 2.0
        p = self._ring_then_number("911", after=2.5)
        time.sleep(2.5)
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertTrue(self.svc.in_emergency_window())

    def test_a_withheld_caller_is_still_declined_after_the_grace(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        self.svc.withheld_decline_grace = 1.0
        t0 = time.monotonic()
        p = self.be.ring("")
        self.assertIsNotNone(self.svc.events.wait(["call.declined"], since=0, timeout=8))
        self.assertGreaterEqual(time.monotonic() - t0, 2.9)    # 2 s wait + 1 s grace
        self.assertIn(("hangup", p), self.be.log)

    def test_answer_waits_for_the_caller_id(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.ring("")
        time.sleep(0.2)
        self.assertEqual(self.svc.op_answer().get("rule"), "caller_id_pending")

    def test_a_waiting_call_that_turns_incoming_is_not_declined(self):
        write_cfg(self.cfg, inbound_answer='"off"')
        self.svc.caller_id_wait = 0.3
        person = self.be.ring(OWNER)
        self.be.set_state(person, "active")              # a person's call
        w = self.be.ring(STRANGER)
        self.be.set_state(w, "waiting")
        time.sleep(0.6)
        self.be.drop(person)                             # it ends; the waiting one rings
        self.be.set_state(w, "incoming")
        time.sleep(1.0)
        self.assertNotIn(("hangup", w), self.be.log)


class TestAnswerChecksRightBefore(ServiceCase):
    """1e: the routing report and the policy are consulted immediately before
    Answer is sent, on the fresh record."""

    def test_no_answer_while_routing_is_a_violation(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.1)
        self.be.graph_state = "mic"                       # bad, but no poll has acted yet
        self.svc.routing_unsafe = False
        r = self.svc.op_answer()
        self.be.graph_state = "pinned"
        self.assertEqual(r.get("rule"), "routing_not_safe")
        self.assertNotIn(("answer", p), self.be.log)
        self.assertIsNone(self.svc.owned)

    def test_no_answer_when_the_fresh_number_is_an_emergency_one(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.stopping = True
        self.poller.join()
        p = self.be.ring(STRANGER)
        self.svc.poll_calls_once()                        # seen ringing with a stranger's number
        time.sleep(0.05)
        with self.be.lock:
            self.be.calls[p]["number"] = "911"            # the fresh record differs
        r = self.svc.op_answer()
        self.assertEqual(r.get("rule"), "emergency_caller")
        self.assertNotIn(("answer", p), self.be.log)


class TestRefusedAnswerTearsDown(ServiceCase):
    def test_refused_answer_stops_started_audio(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.1)
        self.be.answer_raises = RuntimeError("refused")
        self.be.answer_no_effect = True
        orig = self.be.answer

        def answer_after_audio_started(path):            # polls start our processes meanwhile
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not getattr(self.svc.audio, "started", False):
                time.sleep(0.02)
            return orig(path)
        self.be.answer = answer_after_audio_started
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.ERROR)
        self.assertIsNone(self.svc.owned)
        self.assertIn(("audio_stop",), self.be.log)
        self.assertIsNone(self.svc.audio)


class TestStillLinked(ServiceCase):
    """1d: after attach, the links are checked every poll; not linked beyond the
    grace fails the call closed (a reopened audio link used to give silence
    reported as audio: true)."""

    def test_unlinked_after_attach_fails_closed_after_the_grace(self):
        self.svc.op_dial("owner", "sl1")
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        t0 = time.monotonic()
        self.be.graph_state = "unlinked"                 # the edges are gone, nothing bad linked
        ev = self.svc.events.wait(["call.audio_failed"], since=0, timeout=6)
        self.assertIsNotNone(ev)
        self.assertGreater(time.monotonic() - t0, 2.5)  # not at once: the grace applies
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=5))

    def test_a_brief_unlinked_read_is_tolerated(self):
        self.svc.op_dial("owner", "sl2")
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.graph_state = "unlinked"
        time.sleep(0.8)
        self.be.graph_state = "pinned"
        time.sleep(3.0)
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.svc.op_hangup()


class TestEmergencyFirst(unittest.TestCase):
    """Mutant m11 survived: swap the order in _answer_refusal and nothing failed.
    An emergency or short-number caller is refused as emergency_caller in EVERY
    mode, before any other rule (off, call waiting, allowlist)."""

    def test_emergency_caller_is_the_rule_in_every_mode(self):
        from sparephone import policy
        for mode in ("off", "allowlist", "any"):
            cfg = mock.Mock(loaded=True, inbound_answer=mode)
            for busy in (False, True):
                self.assertEqual(PhoneService._answer_refusal(cfg, {"number": "911"}, busy),
                                 "emergency_caller", (mode, busy))
        cfg = mock.Mock(loaded=False, inbound_answer="off")
        self.assertEqual(PhoneService._answer_refusal(cfg, {"number": "112"}, False), "emergency_caller")


class TestAudioFlush(ServiceCase):
    def test_flush_needs_an_owned_call_with_audio(self):
        self.assertEqual(self.svc.op_audio_flush()["status"], S.NO_CALL)
        self.svc.op_dial("owner", "fl1")
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        r = self.svc.dispatch({"op": "audio_flush", "args": {}})
        self.assertEqual((r["status"], r["dropped_s"]), (S.OK, 0.25))
        self.assertIn(("audio_flush",), self.be.log)
        self.svc.op_hangup()


class TestQueuedSpeechNeverReachesTheNextCall(ServiceCase):
    """Read of da53778: a reused audio handle carried the previous call's queued
    reply into the next call."""

    def test_ending_a_call_drops_its_queued_speech(self):
        self.svc.op_dial("owner", "q1")
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.log.clear()
        self.be.drop(p)                                   # the call ends
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=0, timeout=3))
        time.sleep(0.4)
        self.assertIn(("audio_flush",), self.be.log)

    def test_a_new_call_on_a_reused_handle_starts_with_an_empty_queue(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="false")
        self.svc.op_dial("owner", "q2")
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        handle = self.svc.audio
        ring = self.be.ring(STRANGER)                     # another call rings meanwhile
        self.be.drop(ours)                                # ours ends: the handle may be kept
        time.sleep(0.5)
        self.be.log.clear()
        real_attach = self.be.audio_attach

        def logged_attach(h, rep=None):                  # log EVERY attach call (the fake logs only the first)
            self.be.log.append(("attach_call",))
            return real_attach(h, rep)
        self.be.audio_attach = logged_attach
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.OK)
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        flush_at = [i for i, a in enumerate(self.be.log) if a == ("audio_flush",)]
        attach_at = [i for i, a in enumerate(self.be.log) if a == ("attach_call",)]
        self.assertIs(self.svc.audio, handle, "the handle was not reused: this test proves nothing")
        self.assertTrue(flush_at, "the reused handle's queue was not dropped")
        self.assertTrue(attach_at)
        self.assertLess(flush_at[0], attach_at[0])          # dropped before the new call's edges
        self.svc.op_hangup()


class TestFailedSpeechDropFailsClosed(ServiceCase):
    def test_a_failed_drop_stops_the_handle_and_a_fresh_one_is_used(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="false")
        self.svc.op_dial("owner", "fd1")
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        old = self.svc.audio
        ring = self.be.ring(STRANGER)
        self.be.audio_flush = lambda h: (_ for _ in ()).throw(RuntimeError("cannot drop"))
        self.be.drop(ours)                                 # ours ends: the drop fails
        time.sleep(0.6)
        self.assertIn(("audio_stop",), self.be.log)        # the old handle is stopped
        self.assertIsNot(self.svc.audio, old)
        self.be.audio_flush = lambda h: 0.0
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.assertIsNot(self.svc.audio, old)              # the new call never uses the old queue
        self.assertNotIn(("hangup", ring), self.be.log)
        self.svc.op_hangup()


class TestDetachWhileAPersonDials(ServiceCase):
    def test_a_person_dialing_while_ours_is_active_detaches_our_audio(self):
        self.svc.op_dial("owner", "pd1")
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        person = self.be.ring("911")
        self.be.set_state(person, "dialing")             # a person dials 911 on the handset
        self.assertIsNotNone(self.svc.events.wait(["audio.detached"], since=0, timeout=2))
        self.assertIsNone(self.svc.audio)
        self.assertNotIn(("hangup", person), self.be.log)
        self.assertNotIn(("hangup", ours), self.be.log)


class TestDetachedResets(ServiceCase):
    def test_our_call_ending_while_detached_does_not_leak_into_the_next(self):
        self.svc.op_dial("owner", "d1")
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.set_state(ours, "held")
        person = self.be.ring(STRANGER)
        self.be.set_state(person, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.detached"], since=0, timeout=2))
        self.be.drop(ours)                               # ours ends while detached
        time.sleep(0.3)
        self.be.drop(person)
        time.sleep(0.3)
        self.assertFalse(self.svc.detached)
        since = self.svc.events.latest_seq()
        self.assertEqual(self.svc.op_dial("owner", "d2")["status"], S.OK)
        p2 = next(p for p in self.be.calls)
        self.be.set_state(p2, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=since, timeout=3))
        self.svc.op_hangup()


class TestDecline(ServiceCase):
    """1c E (the owner's decision): a ringing call the service may not answer is declined."""

    def test_disallowed_ringing_call_is_declined(self):
        p = self.be.ring(STRANGER)                       # inbound_answer is off
        ev = self.svc.events.wait(["call.declined"], since=0, timeout=2)
        self.assertEqual(ev and ev["rule"], "inbound_answer_off")
        self.assertIn(("hangup", p), self.be.log)

    def test_allowlist_declines_a_stranger_and_rings_for_the_owner(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        p = self.be.ring(STRANGER)
        self.assertIsNotNone(self.svc.events.wait(["call.declined"], since=0, timeout=2))
        self.assertIn(("hangup", p), self.be.log)
        since = self.svc.events.latest_seq()
        o = self.be.ring(OWNER)
        time.sleep(0.4)
        self.assertNotIn(("hangup", o), self.be.log)
        self.assertIsNone(self.svc.events.wait(["call.declined"], since=since, timeout=0))

    def test_emergency_caller_is_never_declined(self):
        p = self.be.ring("911")
        time.sleep(0.5)
        self.assertNotIn(("hangup", p), self.be.log)

    def test_waiting_call_is_reported_not_touched(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.ring(OWNER)
        time.sleep(0.1)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        w = self.be.ring(STRANGER)                       # a second call while ours is up
        self.assertIsNotNone(self.svc.events.wait(["call.waiting"], since=0, timeout=2))
        time.sleep(0.3)
        self.assertNotIn(("hangup", w), self.be.log)
        self.assertNotIn(("answer", w), self.be.log)
        self.svc.op_hangup()

    def test_after_an_emergency_call_nothing_is_declined_or_answered_for_an_hour(self):
        """1c E: a dispatcher's callback comes from an ordinary or withheld number."""
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        e = self.be.ring("911")
        self.be.set_state(e, "dialing")                  # a person dials 911 on the handset
        self.assertIsNotNone(self.svc.events.wait(["emergency.window"], since=0, timeout=2))
        self.be.drop(e)
        time.sleep(0.2)
        for caller in ("+12065550123", ""):              # the callback: ordinary or withheld
            cb = self.be.ring(caller)
            time.sleep(0.5)
            self.assertNotIn(("hangup", cb), self.be.log, caller)
            self.assertNotIn(("answer", cb), self.be.log, caller)
            self.assertEqual(self.svc.op_answer()["rule"], "emergency_window")
            self.be.drop(cb)
            time.sleep(0.2)
        self.assertIsNotNone(self.svc.op_status()["emergency_window_until"])
        # survives a restart
        d = Path(self.tmp.name)
        svc2 = PhoneService(self.be, config_path=self.cfg, state_dir=d / "state", state_file=d / "cs2.json")
        self.assertTrue(svc2.in_emergency_window())

    def test_the_window_is_bounded_and_an_unreadable_file_fails_shut(self):
        f = self.svc.emergency_file
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"until": 1e18}))         # a clock that ran far ahead
        self.assertLessEqual(self.svc.emergency_until(), time.time() + self.svc.emergency_window + 1)
        for junk in ("garbage", '{"until": "x"}', "[1]"):
            f.write_text(junk)
            self.assertTrue(self.svc.in_emergency_window(), junk)   # unreadable: open (safe side)
        f.unlink()
        self.assertFalse(self.svc.in_emergency_window())  # missing: no window

    def test_decline_resumes_after_the_window(self):
        self.svc.emergency_window = 0.3
        e = self.be.ring("911")
        time.sleep(0.2)
        self.be.drop(e)
        time.sleep(0.5)                                  # the window is over
        p = self.be.ring(STRANGER)
        self.assertIsNotNone(self.svc.events.wait(["call.declined"], since=0, timeout=2))

    def test_failed_decline_is_retried(self):
        self.be.hangup_noop = True
        p = self.be.ring(STRANGER)
        time.sleep(1.8)
        self.assertGreaterEqual(sum(1 for a in self.be.log if a == ("hangup", p)), 2)
        self.be.hangup_noop = False


class TestEmergencyFileCannotBeWritten(ServiceCase):
    """Review 2026-11-28, service #5: a failed write of the emergency file used
    to raise inside the poll. The window never opened and every poll aborted
    while the emergency call was listed, so our audio stayed attached to it."""

    def _stop_poller(self):
        self.stopping = True
        self.poller.join()

    def _block_the_tmp_file(self):
        # A directory where the temp file goes: os.open fails, also for root.
        os.mkdir(f"{self.svc.emergency_file}.tmp")

    def _window_events(self):
        with self.svc.events.cond:
            return [e for e in self.svc.events.events if e["type"] == "emergency.window"]

    def test_the_window_opens_and_the_poll_goes_on_and_detaches_our_audio(self):
        self.svc.op_dial("owner", "ef1")
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self._stop_poller()
        self._block_the_tmp_file()
        person = self.be.ring("911")
        self.be.set_state(person, "dialing")             # a person dials 911 on the handset
        self.svc.poll_calls_once()                       # must not raise
        self.assertTrue(self.svc.in_emergency_window())
        self.assertEqual(len(self._window_events()), 1)
        self.assertIn(person, self.svc.calls)            # the poll ran to its end
        self.assertIsNotNone(self.svc.events.wait(["audio.detached"], since=0, timeout=0))
        self.assertIsNone(self.svc.audio)
        self.assertNotIn(("hangup", person), self.be.log)
        self.assertNotIn(("hangup", ours), self.be.log)
        self.assertFalse(self.svc.emergency_file.exists())

    def test_a_damaged_file_never_raises_into_the_poll(self):
        """Re-verify of item 5: float() of a huge stored end is OverflowError and a deeply
        nested file is RecursionError; neither was caught, so every poll aborted."""
        self._stop_poller()
        self.svc.emergency_file.write_text('{"until": 1' + "0" * 400 + "}")
        person = self.be.ring("911")
        self.be.set_state(person, "dialing")
        self.svc.poll_calls_once()                       # must not raise
        self.assertIn(person, self.svc.calls)            # the poll ran to its end
        self.assertTrue(self.svc.in_emergency_window())
        self.assertGreater(self.svc.emergency_until(), time.time())
        with mock.patch("sparephone.service.json.load", side_effect=RecursionError("too deep")):
            self.assertGreater(self.svc.emergency_until(), time.time())   # unreadable: open, no raise
            self.svc.poll_calls_once()

    def test_the_write_is_tried_again_on_every_poll_after_the_call_has_ended(self):
        self._stop_poller()
        self._block_the_tmp_file()
        person = self.be.ring("911")
        self.be.set_state(person, "dialing")
        self.svc.poll_calls_once()
        self.assertFalse(self.svc.emergency_file.exists())
        with self.be.lock:
            self.be.calls.clear()                        # the emergency call is over
        self.svc.poll_calls_once()                       # still failing: no raise, still open
        self.assertTrue(self.svc.in_emergency_window())
        end = self.svc.emergency_until()
        os.rmdir(f"{self.svc.emergency_file}.tmp")       # the fault clears
        self.svc.poll_calls_once()
        self.assertTrue(self.svc.emergency_file.exists())
        self.assertAlmostEqual(json.loads(self.svc.emergency_file.read_text())["until"], end, delta=2)
        self.assertEqual(len(self._window_events()), 1)  # the retry opens no second window
        before = self.svc.emergency_file.stat().st_mtime_ns
        self.svc.poll_calls_once()                       # saved: not written again
        self.assertEqual(self.svc.emergency_file.stat().st_mtime_ns, before)

    def test_a_failed_write_is_logged_once_and_the_event_is_sent_once(self):
        self._stop_poller()
        self._block_the_tmp_file()
        e = self.be.ring("911")
        self.be.set_state(e, "dialing")
        with self.assertLogs("sparephone", level="ERROR") as logs:
            for _ in range(5):
                self.svc.poll_calls_once()
        self.assertEqual(len([l for l in logs.output if "emergency-window file" in l]), 1, logs.output)
        self.assertEqual(len(self._window_events()), 1)
        self.assertTrue(self.svc.in_emergency_window())

    def test_a_failed_rename_keeps_the_window_too(self):
        self._stop_poller()
        real = os.replace

        def replace(src, dst, *a, **k):
            if str(dst) == str(self.svc.emergency_file):
                raise OSError("no space left")
            return real(src, dst, *a, **k)
        e = self.be.ring("911")
        self.be.set_state(e, "dialing")
        with mock.patch("sparephone.service.os.replace", replace):
            self.svc.poll_calls_once()
        self.assertIn(e, self.svc.calls)
        self.assertTrue(self.svc.in_emergency_window())

    def test_the_window_is_open_before_the_file_is_written(self):
        self._stop_poller()
        real, seen = os.replace, []

        def replace(src, dst, *a, **k):
            seen.append(self.svc.in_emergency_window())   # what another thread would read now
            return real(src, dst, *a, **k)
        self.be.ring("911")
        with mock.patch("sparephone.service.os.replace", replace):
            self.svc.poll_calls_once()
        self.assertEqual(seen, [True])

    def test_with_the_write_failing_a_callback_is_neither_declined_nor_answered(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self._block_the_tmp_file()
        e = self.be.ring("911")
        self.be.set_state(e, "dialing")
        self.assertIsNotNone(self.svc.events.wait(["emergency.window"], since=0, timeout=2))
        self.assertTrue(self.poller.is_alive())
        self.be.drop(e)
        time.sleep(0.2)
        cb = self.be.ring(STRANGER)
        time.sleep(0.6)
        self.assertTrue(self.poller.is_alive())          # no poll raised
        self.assertNotIn(("hangup", cb), self.be.log)
        self.assertNotIn(("answer", cb), self.be.log)
        self.assertEqual(self.svc.op_answer()["rule"], "emergency_window")
        self.assertIsNotNone(self.svc.op_status()["emergency_window_until"])

    def test_the_write_is_tried_again_once_it_can_work_and_then_survives_a_restart(self):
        self._stop_poller()
        self._block_the_tmp_file()
        e = self.be.ring("911")
        self.be.set_state(e, "dialing")
        self.svc.poll_calls_once()
        self.assertFalse(self.svc.emergency_file.exists())
        os.rmdir(f"{self.svc.emergency_file}.tmp")       # the fault is gone
        self.svc.poll_calls_once()                       # the call is still listed
        self.assertTrue(self.svc.emergency_file.exists())
        self.assertEqual(len(self._window_events()), 1)  # still one window, one event
        d = Path(self.tmp.name)
        svc2 = PhoneService(self.be, config_path=self.cfg, state_dir=d / "state", state_file=d / "cs2.json")
        self.assertTrue(svc2.in_emergency_window())

    def test_the_memory_window_is_bounded_and_ends(self):
        self._stop_poller()
        self._block_the_tmp_file()
        self.svc.emergency_window = 0.3
        e = self.be.ring("911")
        self.be.set_state(e, "dialing")
        self.svc.poll_calls_once()
        self.assertTrue(self.svc.in_emergency_window())
        self.assertLessEqual(self.svc.emergency_until(), time.time() + 0.3)
        self.be.drop(e)
        self.svc.poll_calls_once()
        time.sleep(0.4)
        self.assertFalse(self.svc.in_emergency_window())  # over: declining may resume
        self.svc._emergency_mem = 1e18                    # a clock that ran far ahead
        self.assertLessEqual(self.svc.emergency_until(), time.time() + 0.3 + 1)

    def test_the_file_rules_are_unchanged(self):
        self._stop_poller()
        f = self.svc.emergency_file
        self.assertFalse(self.svc.in_emergency_window())  # missing, nothing seen: no window
        f.write_text("garbage")
        self.assertTrue(self.svc.in_emergency_window())   # unreadable: open (safe side)
        f.unlink()
        self.assertFalse(self.svc.in_emergency_window())
        e = self.be.ring("911")                           # a working write still persists
        self.svc.poll_calls_once()
        self.assertGreater(json.loads(f.read_text())["until"], time.time() + 3000)
        self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)

    # Second review of the fix: the states below were not covered.

    def _dial_911_and_poll(self):
        e = self.be.ring("911")
        self.be.set_state(e, "dialing")
        self.svc.poll_calls_once()
        return e

    def test_an_old_expired_file_and_a_failed_write(self):
        # Nothing deletes emergency.json, so an old expired file is the usual state.
        self._stop_poller()
        self.svc.emergency_file.write_text(json.dumps({"until": time.time() - 10}))
        self.assertFalse(self.svc.in_emergency_window())
        self._block_the_tmp_file()
        e = self._dial_911_and_poll()
        self.assertTrue(self.svc.in_emergency_window())
        self.assertIn(e, self.svc.calls)
        self.assertEqual(len(self._window_events()), 1)

    def test_an_old_unreadable_file_and_a_failed_write(self):
        self._stop_poller()
        f = self.svc.emergency_file
        f.write_text("garbage")
        old = time.time() - 7200
        os.utime(f, (old, old))
        self.assertFalse(self.svc.in_emergency_window())  # its hour is over
        self._block_the_tmp_file()
        e = self._dial_911_and_poll()
        self.assertTrue(self.svc.in_emergency_window())
        self.assertIn(e, self.svc.calls)
        self.assertEqual(len(self._window_events()), 1)

    def _an_end_that_is_not_a_number(self, text, blocked):
        self._stop_poller()
        f = self.svc.emergency_file
        f.write_text(text)
        old = time.time() - 7200                          # an old file: only a sighting may open
        os.utime(f, (old, old))
        self.assertFalse(self.svc.in_emergency_window())
        if blocked:
            self._block_the_tmp_file()
        e = self._dial_911_and_poll()
        self.assertTrue(self.svc.in_emergency_window())
        self.assertIn(e, self.svc.calls)
        until = self.svc.emergency_until()
        self.assertTrue(time.time() + 3000 < until <= time.time() + 3600, until)

    def test_a_nan_end_does_not_keep_the_window_shut(self):
        self._an_end_that_is_not_a_number('{"until": NaN}', False)

    def test_a_nan_text_end_does_not_keep_the_window_shut(self):
        self._an_end_that_is_not_a_number('{"until": "nan"}', False)

    def test_a_nan_end_and_a_failed_write(self):
        self._an_end_that_is_not_a_number('{"until": NaN}', True)

    def test_a_nan_text_end_and_a_failed_write(self):
        self._an_end_that_is_not_a_number('{"until": "nan"}', True)

    def test_a_fresh_file_with_an_end_that_is_not_a_number_counts_as_unreadable(self):
        self._stop_poller()
        for text in ('{"until": NaN}', '{"until": "nan"}'):
            self.svc.emergency_file.write_text(text)
            self.assertTrue(self.svc.in_emergency_window(), text)   # open (safe side)
            self.assertLessEqual(self.svc.emergency_until(), time.time() + 3600)

    def test_the_retry_never_shortens_the_window_of_an_unreadable_file(self):
        self._stop_poller()
        self._block_the_tmp_file()
        self._dial_911_and_poll()                         # the write fails, the call stays listed
        self.svc._emergency_mem -= 1800                   # as if that was 30 minutes ago
        os.rmdir(f"{self.svc.emergency_file}.tmp")        # the fault is gone
        self.svc.emergency_file.write_text("garbage")     # and the file got damaged meanwhile
        before = self.svc.emergency_until()
        self.assertGreater(before, time.time() + 3500)    # unreadable: open for one window
        self.svc.poll_calls_once()                        # the retry
        self.assertGreaterEqual(self.svc.emergency_until(), before - 1)
        self.assertEqual(len(self._window_events()), 1)

    def test_the_retry_never_closes_a_window_an_unreadable_file_holds_open(self):
        self._stop_poller()
        self._block_the_tmp_file()
        self.svc.emergency_window = 0.3
        e = self._dial_911_and_poll()
        self.be.drop(e)
        self.svc.poll_calls_once()
        time.sleep(0.4)                                   # that window is over, never saved
        self.assertFalse(self.svc.in_emergency_window())
        os.rmdir(f"{self.svc.emergency_file}.tmp")
        self.svc.emergency_window = 3600
        self.svc.emergency_file.write_text("garbage")
        self.assertTrue(self.svc.in_emergency_window())
        self._dial_911_and_poll()
        self.assertTrue(self.svc.in_emergency_window())
        self.assertGreater(self.svc.emergency_until(), time.time() + 3500)

    def test_after_a_good_retry_the_file_is_left_alone_and_a_new_failure_is_logged(self):
        self._stop_poller()
        self._block_the_tmp_file()
        self._dial_911_and_poll()
        os.rmdir(f"{self.svc.emergency_file}.tmp")
        self.svc.poll_calls_once()                        # the retry works
        real, writes = os.replace, []

        def replace(src, dst, *a, **k):
            writes.append(str(dst))
            return real(src, dst, *a, **k)
        with mock.patch("sparephone.service.os.replace", replace):
            for _ in range(3):
                self.svc.poll_calls_once()                # the call is still listed
        self.assertNotIn(str(self.svc.emergency_file), writes)
        self.svc.emergency_file.write_text(json.dumps({"until": time.time() - 10}))
        self.svc._emergency_mem = 0.0                     # as if that window ended long ago
        self._block_the_tmp_file()
        with self.assertLogs("sparephone", level="ERROR") as logs:
            self.svc.poll_calls_once()
        self.assertEqual(len([l for l in logs.output if "emergency-window file" in l]), 1, logs.output)
        self.assertTrue(self.svc.in_emergency_window())

    def test_a_failure_while_writing_the_content_keeps_the_window_too(self):
        # The full-disk shape: the file opens, the write fails.
        self._stop_poller()

        class Full:
            def __init__(self, fd):
                self.fd = fd

            def __enter__(self):
                return self

            def __exit__(self, *a):
                os.close(self.fd)

            def write(self, _):
                raise OSError(28, "no space left on device")
        with mock.patch("sparephone.service.os.fdopen", lambda fd, *a, **k: Full(fd)):
            e = self._dial_911_and_poll()
        self.assertIn(e, self.svc.calls)
        self.assertTrue(self.svc.in_emergency_window())
        self.assertFalse(self.svc.emergency_file.exists())


class TestInbound(ServiceCase):
    def test_answer_off_by_default(self):
        self.be.ring(OWNER)
        ev = self.svc.events.wait(["call.incoming"], since=0, timeout=2)
        self.assertTrue(ev["caller_known"])
        self.assertNotIn(OWNER, repr(ev))
        self.assertEqual(self.svc.op_answer()["rule"], "inbound_answer_off")
        self.assertFalse(any(a[0] == "answer" for a in self.be.log))

    def test_answer_allowlist_mode(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        stranger = self.be.ring(STRANGER)
        ev = self.svc.events.wait(["call.declined"], since=0, timeout=2)
        self.assertEqual(ev and ev["rule"], "caller_not_on_allowlist")
        since = self.svc.events.latest_seq()
        self.be.ring("")
        ev = self.svc.events.wait(["call.declined"], since=since, timeout=2)
        self.assertEqual(ev and ev["rule"], "caller_hidden")
        time.sleep(0.2)
        self.be.ring(OWNER)
        time.sleep(0.1)
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.OK)
        self.assertEqual(self.svc.op_hangup(r["call_id"])["status"], S.OK)


class TestInboundModes(ServiceCase):
    def test_any_mode_answers_strangers_and_hidden(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.1)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.svc.op_hangup()
        self.be.ring("")
        time.sleep(0.1)
        self.assertEqual(self.svc.op_answer().get("rule"), "caller_id_pending")   # 1e: wait first
        time.sleep(self.svc.caller_id_wait + 0.3)        # no caller ID came: a withheld caller
        self.assertEqual(self.svc.op_answer()["status"], S.OK)

    def test_call_waiting_never_answered_even_in_any_mode(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.ring(OWNER)
        time.sleep(0.1)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)     # the service's own call
        self.be.ring(STRANGER)
        time.sleep(0.1)
        self.assertIn(self.svc.op_answer()["rule"], ("call_waiting_not_answered",))

    def test_bad_mode_rejected(self):
        write_cfg(self.cfg, inbound_answer='"everyone"')
        self.assertFalse(policy.load_config(self.cfg).loaded)

    def test_auto_answer_greets_then_hangs_up(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="true")
        self.svc.ring_delay = 0.05
        since = self.svc.events.latest_seq()
        self.be.ring(OWNER)
        ev = self.svc.events.wait(["call.greeted"], since=since, timeout=5)
        self.assertTrue(ev and ev["spoke"])
        self.assertIsNotNone(self.svc.events.wait(["call.ended"], since=since, timeout=5))
        kinds = [a[0] for a in self.be.log]
        self.assertLess(kinds.index("answer"), kinds.index("greeting"))
        self.assertLess(kinds.index("greeting"), kinds.index("hangup"))

    def test_auto_answer_respects_mode(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self.be.ring(STRANGER)
        time.sleep(0.5)
        self.assertFalse(any(a[0] == "answer" for a in self.be.log))


class TestSms(ServiceCase):
    def test_send_states_and_idempotency(self):
        r = self.svc.op_send_sms("owner", "hello", "m1")
        self.assertEqual((r["status"], r["sent"]), (S.OK, True))
        self.assertEqual(self.svc.op_send_sms("owner", "hello", "m1")["status"], S.DUPLICATE)
        self.assertEqual(sum(1 for a in self.be.log if a[0] == "push"), 1)
        self.be.push_outcome = "error"                  # 1e: failed after acceptance: may be on the phone
        self.assertEqual(self.svc.op_send_sms("owner", "hi", "m2")["status"], S.UNKNOWN)
        self.be.push_outcome = "timeout"
        self.assertEqual(self.svc.op_send_sms("owner", "hi", "m3")["status"], S.UNKNOWN)
        self.assertEqual(self.svc.op_send_sms(STRANGER, "hi", "m4")["rule"], "not_on_allowlist")
        self.assertEqual(self.svc.op_send_sms("owner", "a\x00", "m5")["status"], S.INVALID_ARGUMENT)
        self.assertNotIn("hello", (Path(self.tmp.name) / "state" / "ledger.json").read_text())

    def test_read_metadata_only_and_body_gate(self):
        self.be.inbox = [{"id": "m9", "timestamp": "20261121T184926", "sender": OWNER, "size": 22,
                          "read": False, "type": "sms-gsm"}]
        r = self.svc.op_read_sms()
        self.assertEqual(r["messages"][0]["sender_known"], True)
        self.assertEqual(r["messages"][0]["sender_is_owner"], True)
        self.assertNotIn("body", r["messages"][0])
        self.assertNotIn(OWNER, repr(r))
        self.assertEqual(self.svc.op_read_sms(include_body=True)["rule"], "sms_body_access_off")
        write_cfg(self.cfg, sms_body_access="true")
        r = self.svc.op_read_sms(include_body=True)
        self.assertEqual(r["messages"][0]["body"], "hi there")

    def _pushes(self):
        sent = []
        orig = self.be.map_push
        self.be.map_push = lambda bmsg, timeout: (sent.append(bmsg), orig(bmsg, timeout))[1]
        return sent

    def _drain(self):
        while self.svc.forward_once():
            pass

    def test_texts_are_not_forwarded_unless_the_config_says_so(self):
        sent = self._pushes()
        self.be.inbox = [{"id": "old", "sender": OWNER, "size": 3}]
        self.svc.poll_sms_once()
        self.be.inbox.insert(0, {"id": "new", "sender": STRANGER, "size": 5})
        self.svc.poll_sms_once()
        self._drain()
        self.assertEqual(sent, [])

    def test_a_new_text_is_forwarded_to_the_owner_once_with_its_own_cap(self):
        write_cfg(self.cfg, forward_texts="true", forward_per_hour="2")
        sent = self._pushes()
        self.be.inbox = [{"id": "old", "sender": STRANGER, "size": 3}]
        self.svc.poll_sms_once()                        # first start: baseline, nothing forwarded
        self._drain()
        self.assertEqual(sent, [])
        self.be.inbox.insert(0, {"id": "new", "sender": STRANGER, "size": 5})
        self.svc.poll_sms_once()
        self.svc.poll_sms_once()                        # seen: never forwarded twice
        self._drain()
        self.assertEqual(len(sent), 1)
        self.assertIn("Text from " + STRANGER + ": hi there", sent[0])
        self.assertEqual(self.svc.rates.remaining("sms", 10), 10)     # the agent's own 10 an hour are untouched
        self.be.inbox.insert(0, {"id": "mine", "sender": OWNER, "size": 2})
        self.svc.poll_sms_once()                        # the owner's own text would loop back: not forwarded
        self._drain()
        self.assertEqual(len(sent), 1)
        for i in range(3):
            self.be.inbox.insert(0, {"id": f"n{i}", "sender": STRANGER, "size": 2})
        self.svc.poll_sms_once()                        # cap of 2 an hour: one more goes, the rest wait to retry
        self._drain()
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(self.svc.fwd_queue), 2)

    def test_a_sender_with_format_characters_is_still_forwarded_and_codes_are_kept(self):
        write_cfg(self.cfg, forward_texts="true")
        sent = self._pushes()
        self.be.map_get_body = lambda mid: "Your code is 482913"
        self.be.inbox = []
        self.svc.poll_sms_once()
        self.be.inbox = [{"id": "z", "sender": "Mom \U0001F469\u200d\U0001F467\u200e\x85", "size": 5}]
        self.svc.poll_sms_once()
        self._drain()
        self.assertEqual(len(sent), 1)
        self.assertIn("482913", sent[0])

    def test_one_failing_forward_does_not_lose_the_rest(self):
        write_cfg(self.cfg, forward_texts="true")
        sent = self._pushes()
        self.be.inbox = []
        self.svc.poll_sms_once()
        calls = []

        def body(mid):
            calls.append(mid)
            if mid == "a":
                raise RuntimeError("link blip")
            return "hello"
        self.be.map_get_body = body
        self.be.inbox = [{"id": "a", "sender": STRANGER, "size": 1}, {"id": "b", "sender": STRANGER, "size": 1}]
        self.svc.poll_sms_once()
        self._drain()
        self.assertEqual(len(sent), 1)                  # b went; a waits to be tried again
        self.assertEqual([it["m"]["id"] for it in self.svc.fwd_queue], ["a"])

    def test_an_agent_request_id_cannot_block_a_forward(self):
        write_cfg(self.cfg, forward_texts="true")
        sent = self._pushes()
        self.be.inbox = []
        self.svc.poll_sms_once()
        import hashlib
        rid = "fwd-" + hashlib.sha1(b"q").hexdigest()[:20]
        self.assertEqual(self.svc.op_send_sms("owner", "hi", rid)["status"], S.OK)
        self.be.inbox = [{"id": "q", "sender": STRANGER, "size": 1}]
        self.svc.poll_sms_once()
        self._drain()
        self.assertEqual(len(sent), 2)

    def test_forward_config_is_checked(self):
        write_cfg(self.cfg, forward_per_hour="0")
        self.assertFalse(policy.load_config(self.cfg).loaded)
        write_cfg(self.cfg, forward_texts="true", allowlist='["+12065550142"]')
        self.assertEqual(policy.load_config(self.cfg).problem, "invalid config (forward_texts)")

    def test_the_listed_ids_survive_the_seen_trim(self):
        self.svc.sms_seen = {f"message{i}" for i in range(100, 1021)}
        current = {f"message{i}" for i in range(1001, 1021)}
        self.svc._save_sms_seen(current)
        import json as _j
        kept = set(_j.loads(Path(self.svc.sms_seen_file).read_text()))
        self.assertTrue(current <= kept)
        self.assertLessEqual(len(kept), 500)

    def test_poll_backfills_silently_then_notifies(self):
        self.be.inbox = [{"id": "old", "sender": OWNER, "size": 3}]
        self.svc.poll_sms_once()
        self.assertIsNone(self.svc.events.wait(["sms.received"], since=0, timeout=0))
        self.be.inbox.insert(0, {"id": "new", "sender": STRANGER, "size": 5})
        self.svc.poll_sms_once()
        ev = self.svc.events.wait(["sms.received"], since=0, timeout=0)
        self.assertEqual((ev["id"], ev["sender_known"], ev["length"]), ("new", False, 5))

    def test_sms_loop_survives_map_reset_failure(self):
        self.be.map_down = True

        def boom():
            raise RuntimeError("reset failed")
        self.be.map_reset = boom
        self.svc.sms_poll = 0.01
        t = threading.Thread(target=self.svc._sms_loop, daemon=True)
        t.start()
        time.sleep(0.3)
        self.assertTrue(t.is_alive())
        self.assertFalse(self.svc.op_status()["sms_poll_ok"])
        self.svc.stop.set()
        t.join(2)

    def test_texts_during_an_outage_are_still_reported(self):
        self.be.inbox = [{"id": "a", "sender": OWNER, "size": 3}]
        self.svc.poll_sms_once()                      # baseline
        self.be.map_down = True
        for _ in range(3):
            self.svc.poll_sms_once()                  # outage, session reset
        self.be.map_down = False
        self.be.inbox.insert(0, {"id": "b", "sender": OWNER, "size": 4})
        self.svc.poll_sms_once()
        ev = self.svc.events.wait(["sms.received"], since=0, timeout=0)
        self.assertEqual(ev and ev["id"], "b")

    def test_texts_while_the_service_was_down_are_reported(self):
        self.be.inbox = [{"id": "a", "sender": OWNER, "size": 3}]
        self.svc.poll_sms_once()                      # baseline, saved to disk
        d = Path(self.tmp.name)
        svc2 = PhoneService(self.be, config_path=self.cfg, state_dir=d / "state",
                            state_file=d / "call-state.json")       # a restart
        self.be.inbox.insert(0, {"id": "b", "sender": OWNER, "size": 4})
        svc2.poll_sms_once()
        ev = svc2.events.wait(["sms.received"], since=0, timeout=0)
        self.assertEqual(ev and ev["id"], "b")
        self.assertNotIn("hello", (d / "state" / "sms_seen.json").read_text())

    def test_map_reset_after_three_failures(self):
        self.be.map_down = True
        for _ in range(3):
            self.svc.poll_sms_once()
        self.assertEqual(self.be.resets, 1)


class TestDispatch(ServiceCase):
    def test_unknown_op_and_bad_args(self):
        self.assertEqual(self.svc.dispatch({"op": "approve"})["status"], S.INVALID_ARGUMENT)
        self.assertEqual(self.svc.dispatch({"op": "dial", "args": {"nope": 1}})["status"], S.INVALID_ARGUMENT)
        self.assertEqual(self.svc.dispatch({"op": "status"})["status"], S.OK)

    def test_wait_caps_timeout(self):
        t = time.monotonic()
        r = self.svc.dispatch({"op": "wait_for_event", "args": {"types": ["sms.received"], "timeout": 0.1}})
        self.assertEqual((r["status"], r["timed_out"], r["event"]), (S.OK, True, None))
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(self.svc.dispatch({"op": "wait_for_event", "args": {"types": ["bogus"]}})["status"],
                         S.INVALID_ARGUMENT)

    def test_op_that_is_not_a_string_never_acts(self):
        """Review 2026-11-28, service: a list for op raised TypeError. It is refused, and nothing is done."""
        args = {"to": "owner", "call_id": "c1"}
        for op in (["dial"], {"dial": 1}, ("dial",), 7, 1.5, None, True, b"dial"):
            self.assertEqual(self.svc.dispatch({"op": op, "args": args})["status"], S.INVALID_ARGUMENT, repr(op))
        self.assertEqual(self.be.log, [])
        # The control: the same args with the op as a string do reach the backend.
        self.assertEqual(self.svc.dispatch({"op": "dial", "args": args})["status"], S.OK)
        self.assertIn(("dial", OWNER), self.be.log)

    def test_bad_wait_timeout_is_refused_before_the_op_runs(self):
        """Review 2026-11-28, service #11: the deadline was computed from the raw timeout outside any try."""
        ran = []
        self.svc.op_wait_for_event = lambda types=None, timeout=30, since=None, call_id=None, boot_id=None: ran.append(timeout) or S.result(S.OK)
        for bad in ("abc", [1], {}, [], "", None, float("nan"), 10 ** 400, "nan"):
            self.assertEqual(self.svc.dispatch({"op": "wait_for_event", "args": {"timeout": bad}})["status"],
                             S.INVALID_ARGUMENT, repr(bad))
        self.assertEqual(ran, [])
        # Still accepted: numbers, a number in a string, and no timeout at all.
        for good in (0, 0.1, "0.1", -5, float("inf"), False):
            self.assertEqual(self.svc.dispatch({"op": "wait_for_event", "args": {"timeout": good}})["status"],
                             S.OK, repr(good))
        self.assertEqual(self.svc.dispatch({"op": "wait_for_event"})["status"], S.OK)
        self.assertEqual(len(ran), 7)

    def test_wait_itself_refuses_a_timeout_that_is_no_number(self):
        for bad in ("abc", [1], None, float("nan"), 10 ** 400):
            self.assertEqual(self.svc.op_wait_for_event(timeout=bad)["status"], S.INVALID_ARGUMENT, repr(bad))
        r = self.svc.op_wait_for_event(types=["sms.received"], timeout=-5)
        self.assertEqual((r["status"], r["timed_out"]), (S.OK, True))

    def test_wait_is_never_longer_than_max_wait_or_shorter_than_zero(self):
        """Second review of item 7: nothing pinned the 50 s cap, so a client could hold an op thread for hours."""
        from sparephone.service import MAX_WAIT
        for asked, want in ((10 ** 9, MAX_WAIT), (float("inf"), MAX_WAIT), (MAX_WAIT + 1, MAX_WAIT),
                            (7, 7), (-5, 0), (float("-inf"), 0)):
            self.assertEqual(self.svc._wait_seconds(asked), want, repr(asked))
        got = []
        self.svc.events.wait_cursor = lambda types, since, timeout, call_id=None: got.append(timeout) or (None, 0, False)
        self.assertTrue(self.svc.op_wait_for_event(timeout=10 ** 9)["timed_out"])
        self.assertTrue(self.svc.op_wait_for_event(timeout=-5)["timed_out"])
        self.assertEqual(got, [MAX_WAIT, 0])

    WRONG_CALL_IDS = ([], {}, 0, 0.0, False, ["x"], {"a": 1}, 7, 1.5, True, float("nan"))

    def _refused(self, op, **args):
        """Every call_id that is not a string is invalid_argument for this op; the falsy ones were taken as
        'no call_id given' and acted (second review of item 7)."""
        for bad in self.WRONG_CALL_IDS:
            r = self.svc.dispatch({"op": op, "args": dict(args, call_id=bad)})
            self.assertEqual(r["status"], S.INVALID_ARGUMENT, f"{op} {bad!r}")

    def test_answer_with_a_call_id_that_is_not_a_string_never_answers(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        path = self.be.ring(OWNER)
        time.sleep(0.5)                                  # past the caller-ID wait
        self._refused("answer")
        self.assertEqual([a for a in self.be.log if a[0] == "answer"], [])
        # The control: null means no call_id, and that answers the one ringing call.
        self.assertEqual(self.svc.dispatch({"op": "answer", "args": {"call_id": None}})["status"], S.OK)
        self.assertIn(("answer", path), self.be.log)

    def _own_active_call(self, call_id):
        self.assertEqual(self.svc.op_dial("owner", call_id)["status"], S.OK)
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not (self.svc.owned and self.svc.owned["active_at"]):
            time.sleep(0.05)
        self.assertIsNotNone(self.svc.owned["active_at"])
        return path

    def test_hangup_with_a_call_id_that_is_not_a_string_never_hangs_up(self):
        path = self._own_active_call("h1")
        self._refused("hangup")
        self.assertEqual([a for a in self.be.log if a[0].startswith("hangup")], [])
        self.assertIn(path, self.be.calls)
        self.assertEqual(self.svc.dispatch({"op": "hangup", "args": {"call_id": "h1"}})["status"], S.OK)
        self.assertIn(("hangup", path), self.be.log)

    def test_tones_and_flush_with_a_call_id_that_is_not_a_string_do_nothing(self):
        self._own_active_call("t1")

        def done():                                      # the service may flush on its own when a call starts
            return [a[0] for a in self.be.log if a[0] in ("tone", "audio_flush")]
        before = done()
        self._refused("send_dtmf", digits="1")
        self._refused("audio_flush")
        self.assertEqual(done(), before)
        self.assertEqual(self.svc.dispatch({"op": "send_dtmf", "args": {"digits": "1", "call_id": "t1"}})["status"],
                         S.OK)
        self.assertEqual(self.svc.dispatch({"op": "audio_flush", "args": {"call_id": "t1"}})["status"], S.OK)
        self.assertEqual(done(), before + ["tone", "audio_flush"])
        self.svc.op_hangup()


class TestAudioWatchInStatus(ServiceCase):
    """The peer read: a person or a monitor must see, in status, when the phone
    is connected without a card for long, or the watch gave up."""

    def test_status_reports_the_watch(self):
        from sparephone import audio_watch as aw
        st = self.svc.op_status()
        self.assertEqual(st["audio_watch"], {"installed": False, "problem": None})
        p = Path(self.tmp.name) / "state" / "audio-watch" / "watch.json"
        s = aw.fresh_state("b")
        s["first_seen"] = time.time() - 100
        aw.save(p, s, time.time())
        st = self.svc.op_status()
        self.assertTrue(st["audio_watch"]["installed"])
        self.assertIn("without an audio card", st["audio_watch"]["problem"])


class TestRuleTwoAfterTheMeasuredTest(ServiceCase):
    """fix-later-2, first batch (read-da53778): an Answer that timed out, a
    delayed withheld decline at a reused path, a caller ID inside the grace."""
    _ring_then_number = TestCallerIdWait._ring_then_number

    def _timed_out_claim(self, auto=False):
        """A ringing allowed call whose Answer will time out with no effect
        (op_answer returns unknown and releases it at the timeout)."""
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true" if auto else "false")
        self.svc.ring_delay = 0.05
        self.be.answer_raises = TimeoutError("NoReply")
        self.be.answer_no_effect = True
        p = self.be.ring(STRANGER)
        return p

    def test_auto_answer_does_not_end_a_call_whose_answer_timed_out(self):
        """It used to Hangup the call (a decline while ringing, or ending the call a
        person had just answered on the handset)."""
        p = self._timed_out_claim(auto=True)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and ("answer", p) not in self.be.log:
            time.sleep(0.05)
        self.assertIn(("answer", p), self.be.log)
        time.sleep(4.0)                                   # op_answer's 3 s wait, then auto-answer acts
        self.assertNotIn(("hangup", p), self.be.log)      # still ringing: left for the handset
        self.be.set_state(p, "active")                    # a person answers
        time.sleep(0.6)
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertIn(p, self.be.calls)
        self.assertIsNotNone(self.svc.events.wait(["call.released"], since=0, timeout=0))

    def test_hangupall_is_not_sent_once_the_claim_is_released_meanwhile(self):
        """The second check, after a per-call Hangup that blocked and failed: a
        release meanwhile (now: at an Answer timeout) means the call is not ours."""
        path = TestCallIdentity._own_active(self, "flag1")
        self.stopping = True
        time.sleep(0.1)
        self.be.hangup_block, self.be.hangup_fails = 0.1, True
        cid = self.svc.owned["call_id"]
        self.be.during_hangup = lambda: self.svc._release_at_timeout(cid, path)
        self.assertFalse(self.svc._hangup_path(path, dict(self.svc.owned)))
        self.assertNotIn(("hangup_all",), self.be.log)
        self.assertIsNone(self.svc.owned)

    def test_shutdown_after_a_released_answer_hangs_nothing_up(self):
        p = self._timed_out_claim()
        time.sleep(0.4)
        self.assertEqual(self.svc.op_answer()["status"], S.UNKNOWN)
        self.stopping = True
        time.sleep(0.1)
        self.svc.shutdown()
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertNotIn(("hangup_all",), self.be.log)
        self.assertFalse(os.path.exists(self.svc.state_file))    # nothing left for the guard to end

    def test_no_audio_of_ours_stays_on_a_released_call(self):
        """After the Answer timeout, nothing of ours is linked while the call rings,
        so a person answering on the handset never has our player on the call."""
        p = self._timed_out_claim()
        time.sleep(0.4)
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        time.sleep(0.5)                                   # several polls while it rings
        self.assertFalse(self.svc.audio_attached)
        self.assertTrue(self.svc.audio is None or not self.be.audio_started(self.svc.audio))
        self.assertEqual(self.be.calls[p]["state"], "incoming")

    def test_a_delayed_withheld_decline_never_hits_a_new_call_at_the_same_path(self):
        """Probe scen2 reuse: the first call's decline thread hung up a second
        numberless call at the reused path before its own caller-ID wait."""
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        self.svc.withheld_decline_grace = 1.0
        path = "/fake/reused"
        with self.be.lock:
            self.be.calls[path] = {"state": "incoming", "number": ""}
        time.sleep(0.5)                                   # decided withheld at 0.3 s, decline sleeping
        self.be.drop(path)                                # the caller gives up
        time.sleep(0.2)                                   # a poll sees it gone
        t_second = time.monotonic()
        with self.be.lock:
            self.be.calls[path] = {"state": "incoming", "number": ""}
        own_deadline = t_second + self.svc.caller_id_wait + self.svc.withheld_decline_grace
        while time.monotonic() < own_deadline - 0.15:
            self.assertNotIn(("hangup", path), self.be.log, "declined before its own wait and grace")
            time.sleep(0.02)
        ev = self.svc.events.wait(["call.declined"], since=0, timeout=3)
        self.assertIsNotNone(ev)                          # its own decision still declines it
        self.assertEqual(ev["call_id"], "in-2")

    def test_a_delayed_withheld_decline_respects_a_window_opened_meanwhile(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        self.svc.withheld_decline_grace = 0.8
        p = self.be.ring("")
        time.sleep(0.5)                                   # decided withheld, decline sleeping
        self.svc._note_emergency()                        # e.g. an emergency call seen meanwhile
        time.sleep(1.0)
        self.assertNotIn(("hangup", p), self.be.log)

    def test_the_owner_whose_id_arrives_inside_the_grace_is_auto_answered(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self.svc.withheld_decline_grace = 1.5
        p = self._ring_then_number(OWNER, after=0.6)      # after the 0.3 s wait, inside the grace
        ev = self.svc.events.wait(["call.greeted"], since=0, timeout=8)
        self.assertIsNotNone(ev, "not auto-answered")
        self.assertIn(("answer", p), self.be.log)
        self.assertIsNone(self.svc.events.wait(["call.declined"], since=0, timeout=0))
        incs = [e for e in list(self.svc.events.events) if e["type"] == "call.incoming"]
        self.assertEqual([e["caller_hidden"] for e in incs], [True, False])
        self.assertTrue(incs[1]["caller_known"])

    def _incoming_events(self):
        return [e for e in list(self.svc.events.events) if e["type"] == "call.incoming"]

    def test_call_incoming_never_repeats_once_the_decline_was_sent(self):
        """The peer's contract: a repeated call.incoming only for a call still
        ringing and neither answered nor declined. (This one also passes on
        f35b545, which never repeated the event; it guards the new re-decision.)"""
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self.be.hangup_noop = True                        # the phone keeps listing it a moment
        p = self.be.ring("")
        self.assertIsNotNone(self.svc.events.wait(["call.declined"], since=0, timeout=3))
        with self.be.lock:
            self.be.calls[p]["number"] = OWNER            # the ID lands after the decline went out
        time.sleep(0.5)
        self.assertEqual(len(self._incoming_events()), 1)
        self.assertNotIn(("answer", p), self.be.log)

    def test_a_withheld_decline_does_nothing_once_the_call_was_re_decided(self):
        """Pins the exclusive claim by itself (peer's mutant: it was hidden behind
        the fresh-number check). Re-decided on a caller ID that the next read no
        longer shows: the withheld decline must still not act."""
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        self.stopping = True
        time.sleep(0.1)
        p = self.be.ring("")
        with self.svc.lock:
            self.svc.calls = {p: {"path": p, "state": "incoming", "number": "", "inbound_id": "in-w",
                                  "seen_seq": 7}}
            self.svc.withheld = {}                        # a re-decision already claimed it
        self.svc._decline(p, "in-w", "", "caller_hidden", attempts=1, seen_seq=7)
        self.assertNotIn(("hangup", p), self.be.log)
        with self.svc.lock:
            self.svc.withheld = {p: 7}                    # control: still withheld, it acts
        self.svc._decline(p, "in-w", "", "caller_hidden", attempts=1, seen_seq=7)
        self.assertIn(("hangup", p), self.be.log)

    def test_answer_on_an_answered_call_says_already_and_sends_nothing(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="false")
        p = self.be.ring(OWNER)
        time.sleep(0.4)
        first = self.svc.op_answer()
        self.assertEqual(first["status"], S.OK)
        again = self.svc.op_answer(first["call_id"])
        self.assertEqual(again["status"], S.DUPLICATE)
        self.assertTrue(again.get("already_answered"))
        self.assertEqual(self.be.log.count(("answer", p)), 1)
        self.assertEqual(self.svc.op_answer()["status"], S.DUPLICATE)   # without a call_id too

    def test_status_and_answer_say_a_released_call_is_not_answered_again(self):
        """Release at the timeout (item 5): no claim holds the line. status shows
        the ringing call in other_calls with answer_timed_out; answer is refused
        with rule answer_timed_out and sends nothing; dial is busy only because a
        call exists (no released-claim reason any more)."""
        p = self._timed_out_claim()
        time.sleep(0.4)
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        self.assertTrue(r["released"])
        self.assertEqual((r["rule"], r["state"]), ("answer_timed_out", "ringing"))
        st = self.svc.op_status()
        self.assertIsNone(st["call"])
        self.assertEqual(st["other_calls"], [{"state": "incoming", "call_id": r["call_id"],
                                              "answer_timed_out": True}])
        d = self.svc.op_dial("owner", "busy1")
        self.assertEqual(d["status"], S.BUSY)
        self.assertNotIn("reason", d)
        for a in (self.svc.op_answer(), self.svc.op_answer(r["call_id"])):
            self.assertEqual(a["status"], S.BLOCKED_BY_POLICY)
            self.assertEqual(a["rule"], "answer_timed_out")
        self.assertEqual(self.be.log.count(("answer", p)), 1)

    def test_a_disallowed_id_arriving_inside_the_grace_is_declined_at_once(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"')
        self.svc.withheld_decline_grace = 3.0
        t0 = time.monotonic()
        p = self._ring_then_number(STRANGER, after=0.6)
        ev = self.svc.events.wait(["call.declined"], since=0, timeout=2)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["rule"], "caller_not_on_allowlist")
        self.assertLess(time.monotonic() - t0, 2.0)       # not after the 3 s grace
        self.assertIn(("hangup", p), self.be.log)


class TestReleaseAtTheTimeout(ServiceCase):
    """Item 5 (peer-accepted): a timed-out Answer's claim is dropped AT the
    timeout, with no hang-up, whatever state the call is in; a ringing call is
    remembered so nothing of ours answers or declines it again while it rings.
    One test per row of the PR's same-as-before table."""

    def _ring(self, number=STRANGER):
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(number)
        time.sleep(0.4)                                   # decided (caller ID in)
        self.be.answer_raises = TimeoutError("NoReply")
        return p

    def _released(self):
        return [e for e in list(self.svc.events.events) if e["type"] == "call.released"]

    def _no_hangup(self, p):
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertNotIn(("hangup_all",), self.be.log)

    def test_row_ringing_released_at_once_and_remembered(self):
        p = self._ring()
        self.be.answer_no_effect = True
        t0 = time.monotonic()
        r = self.svc.op_answer()
        self.assertLess(time.monotonic() - t0, 1.0)       # no 3 s wait with a claim held
        self.assertEqual((r["status"], r["state"], r["released"]), (S.UNKNOWN, "ringing", True))
        self.assertIsNone(self.svc.owned)
        self.assertEqual(self._released()[-1]["state"], "ringing")
        self.assertEqual(self._released()[-1]["reason"], "answer_timed_out")
        self.assertIn(p, self.svc.answer_timed_out)
        time.sleep(0.4)                                   # polls while it rings
        self.assertFalse(self.svc.audio_attached)
        self.assertEqual(self.be.calls[p]["state"], "incoming")
        self._no_hangup(p)
        with open(self.svc.state_file) if os.path.exists(self.svc.state_file) else open(os.devnull) as f:
            txt = f.read()
        self.assertNotIn("release_on_active", txt)        # the guard's key is gone
        self.assertNotIn(p, txt)

    def test_row_ringing_then_a_person_answers_is_foreign_never_ended(self):
        p = self._ring()
        self.be.answer_no_effect = True
        self.svc.op_answer()
        self.be.set_state(p, "active")
        ev = self.svc.events.wait(["call.foreign"], since=0, timeout=2)
        self.assertIsNotNone(ev)
        time.sleep(0.3)
        self.assertNotIn(p, self.svc.answer_timed_out)    # memory gone once it stops ringing
        self.assertIsNone(self.svc.owned)
        self.assertFalse(self.svc.audio_attached)
        self._no_hangup(p)

    def test_row_went_active_before_the_timeout_was_noticed(self):
        """The fake answers, then blocks: polls see it active while Answer is
        still in flight. Released as active, never hung up, not remembered,
        reported once (call.released, not call.foreign as well)."""
        p = self._ring()
        self.be.answer_block = 0.6
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["state"]), (S.UNKNOWN, "active"))
        self.assertIsNone(self.svc.owned)
        self.assertNotIn(p, self.svc.answer_timed_out)
        time.sleep(0.4)
        self.assertFalse(self.svc.audio_attached)
        self.assertIsNone(self.svc.events.wait(["call.foreign"], since=0, timeout=0))
        self._no_hangup(p)

    def test_row_already_gone(self):
        """The caller gave up while Answer was blocked."""
        p = self._ring()
        self.be.answer_no_effect = True
        self.be.answer_block = 0.6
        threading.Timer(0.1, lambda: self.be.drop(p)).start()
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        self.assertIn(r["state"], ("gone",))
        self.assertIsNone(self.svc.owned)
        self.assertEqual(self.svc.answer_timed_out, {})
        self._no_hangup(p)

    def test_row_a_second_call_waiting(self):
        """A call starts waiting while Answer is blocked: the first is released
        and remembered, the waiting one is never touched or remembered."""
        p = self._ring()
        self.be.answer_no_effect = True
        self.be.answer_block = 0.6

        def wait_call():
            with self.be.lock:
                self.be.calls["/fake/w"] = {"state": "waiting", "number": OWNER}
        threading.Timer(0.1, wait_call).start()
        r = self.svc.op_answer()
        self.assertEqual(r["state"], "ringing")
        self.assertEqual(set(self.svc.answer_timed_out), {p})
        time.sleep(0.4)
        for q in (p, "/fake/w"):
            self._no_hangup(q)
        self.assertEqual(self.be.log.count(("answer", "/fake/w")), 0)

    def test_a_reused_path_does_not_block_a_new_ringing_call(self):
        p = self._ring()
        self.be.answer_no_effect = True
        self.svc.op_answer()
        self.assertIn(p, self.svc.answer_timed_out)
        self.be.drop(p)
        time.sleep(0.2)                                   # a poll sees it gone
        self.assertNotIn(p, self.svc.answer_timed_out)
        with self.be.lock:                                # a new call at the same path
            self.be.calls[p] = {"state": "incoming", "number": OWNER}
        time.sleep(0.4)
        self.be.answer_raises, self.be.answer_no_effect = None, False
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.OK)

    def test_a_new_call_at_the_path_back_to_back_is_told_apart_only_by_its_number(self):
        """No poll in between: the real poll gives the new call the old one's
        first-seen marker and call_id (setdefault from prev), so only a
        differing known number separates them. A different caller can be
        answered; a hidden or same-number caller stays blocked (fails safe,
        SERVICE.md)."""
        p = self._ring()
        self.be.answer_no_effect = True
        r = self.svc.op_answer()
        self.assertIn(p, self.svc.answer_timed_out)
        with self.be.lock:                                # same path, a hidden caller, one swap
            self.be.calls[p] = {"state": "incoming", "number": ""}
        time.sleep(0.2)
        with self.svc.lock:
            self.assertEqual(self.svc.calls[p]["inbound_id"], r["call_id"])   # inherited
        self.assertEqual(self.svc.op_answer()["rule"], "answer_timed_out")   # stays blocked
        with self.be.lock:                                # a different known caller, one swap
            self.be.calls[p] = {"state": "incoming", "number": OWNER}
        time.sleep(0.2)
        self.assertNotIn(p, self.svc.answer_timed_out)
        self.be.answer_raises, self.be.answer_no_effect = None, False
        self.assertEqual(self.svc.op_answer()["status"], S.OK)

    def test_memory_matcher_fields(self):
        p = self._ring()
        self.be.answer_no_effect = True
        self.svc.op_answer()
        with self.svc.lock:
            c = dict(self.svc.calls[p])
            self.assertTrue(self.svc._timed_out_here(p, c))
            self.assertTrue(self.svc._timed_out_here(p, dict(c, state="waiting")))
            self.assertTrue(self.svc._timed_out_here(p, dict(c, number="")))   # a number not known
            self.assertFalse(self.svc._timed_out_here(p, dict(c, number=OWNER)))
            self.assertFalse(self.svc._timed_out_here(p, dict(c, inbound_id="in-99")))
            self.assertFalse(self.svc._timed_out_here(p, dict(c, seen_seq=c["seen_seq"] + 1)))
            self.assertFalse(self.svc._timed_out_here(p, dict(c, state="active")))

    def test_waiting_then_ringing_again_is_still_not_answered(self):
        """Review B: a second call becomes active, the released call waits, the
        second ends and it rings again with the same call_id."""
        p = self._ring()
        self.be.answer_no_effect = True
        r = self.svc.op_answer()
        with self.be.lock:
            self.be.calls[p]["state"] = "waiting"
            self.be.calls["/fake/other"] = {"state": "active", "number": OWNER}
        time.sleep(0.3)
        self.assertIn(p, self.svc.answer_timed_out)
        with self.be.lock:
            del self.be.calls["/fake/other"]
            self.be.calls[p]["state"] = "incoming"
        time.sleep(0.3)
        a = self.svc.op_answer(r["call_id"])
        self.assertEqual((a["status"], a.get("rule")), (S.BLOCKED_BY_POLICY, "answer_timed_out"))
        self.assertEqual(self.be.log.count(("answer", p)), 1)

    def test_a_released_call_is_never_re_adopted_after_a_link_drop(self):
        """Review A (red first): Answer blocked; one poll cannot read the calls;
        the next shows the claim gone (kept for re-adoption); Answer times out;
        the call reappears active with the same number (a person picked up, or
        our Answer landed). It must stay not ours and never be hung up."""
        p = self._ring()
        self.be.answer_no_effect = True
        self.be.answer_block = 0.8
        threading.Timer(0.1, lambda: setattr(self.be, "calls_fail", True)).start()

        def drop():
            self.be.drop(p)
            self.be.calls_fail = False
        threading.Timer(0.3, drop).start()
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        with self.be.lock:                                # back, active, same number
            self.be.calls[p] = {"state": "active", "number": STRANGER}
        time.sleep(1.0)
        self._no_hangup(p)
        self.assertIsNone(self.svc.events.wait(["call.readopted"], since=0, timeout=0))
        self.assertIsNone(self.svc.owned)
        self.assertIsNone(self.svc.lost_owned)

    def test_the_release_stops_our_audio_and_writes_the_state_at_once(self):
        """No poll after the release: the release itself stops the audio and
        rewrites the state file (a crash in the next poll must not let the guard
        hang up the released call)."""
        p = self._ring()
        self.be.answer_no_effect = True
        self.stopping = True
        self.poller.join()
        n_stop = self.be.log.count(("audio_stop",))
        self.svc.op_answer()
        self.assertGreater(self.be.log.count(("audio_stop",)), n_stop)
        self.assertIsNone(self.svc.audio)
        with open(self.svc.state_file) as f:
            st = json.load(f)
        self.assertIsNone(st["owned_path"])

    def test_auto_answer_does_not_answer_or_decline_it_again(self):
        """A re-decision (e.g. a late caller ID) on the released call does nothing:
        no second Answer, no decline, no repeated call.incoming."""
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self.be.answer_raises = TimeoutError("NoReply")
        self.be.answer_no_effect = True
        p = self.be.ring(STRANGER)
        self.assertIsNotNone(self.svc.events.wait(["call.released"], since=0, timeout=5))
        n_inc = len([e for e in list(self.svc.events.events) if e["type"] == "call.incoming"])
        with self.svc.lock:
            self.svc._act_on_incoming(p, dict(self.svc.calls[p]), STRANGER,
                                      self.svc.calls[p]["inbound_id"], dict(self.svc.calls), self.svc.config())
        time.sleep(0.5)
        self.assertEqual(self.be.log.count(("answer", p)), 1)
        self._no_hangup(p)
        self.assertEqual(len([e for e in list(self.svc.events.events) if e["type"] == "call.incoming"]), n_inc)
        with self.svc.lock:                               # a pending decline thread is stopped too
            self.assertFalse(self.svc._same_ringing_call(p, self.svc.calls[p]["inbound_id"],
                                                          self.svc.calls[p]["seen_seq"]))

    def test_hangup_after_the_release_sends_nothing(self):
        p = self._ring()
        self.be.answer_no_effect = True
        r = self.svc.op_answer()
        self.assertEqual(self.svc.op_hangup(r["call_id"])["status"], S.NO_CALL)
        self.svc.shutdown()
        self._no_hangup(p)


class TestAnswerAcceptedButNotActive(ServiceCase):
    """Review 2026-11-28, service 13a: the phone accepts Answer but the call
    does not go active in time. The service cannot tell a later pick-up on the
    handset from its own Answer landing late, so the call is given up exactly
    as at an Answer timeout: no hang-up, no audio of ours, not answered again."""

    def _ring(self, number=STRANGER):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.svc.answer_active_wait = 0.5                 # the real wait is 3 s
        p = self.be.ring(number)
        time.sleep(0.4)                                   # decided (caller ID in)
        self.be.answer_no_effect = True                   # accepted, the call rings on
        return p

    def _released(self):
        return [e for e in list(self.svc.events.events) if e["type"] == "call.released"]

    def _no_hangup(self, p):
        self.assertNotIn(("hangup", p), self.be.log)
        self.assertNotIn(("hangup_all",), self.be.log)

    def test_a_later_pick_up_on_the_handset_gets_no_audio_of_ours(self):
        """The finding (red first on the old code: still owned, audio attached)."""
        p = self._ring()
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        self.assertIsNone(self.svc.owned)                 # not held with no time limit
        self.be.set_state(p, "active")                    # a person picks up on the handset
        self.assertIsNotNone(self.svc.events.wait(["call.foreign"], since=0, timeout=2))
        time.sleep(0.5)
        self.assertIsNone(self.svc.owned)
        self.assertFalse(self.svc.audio_attached)
        self.assertIsNone(self.svc.audio)
        self._no_hangup(p)

    def test_the_result_says_released_and_the_call_rings_on(self):
        p = self._ring()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["released"], r["rule"], r["state"]),
                         (S.UNKNOWN, True, "answer_not_active", "ringing"))
        self.assertIn("released", r["detail"])
        ev = self._released()
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["reason"], ev[0]["state"], ev[0]["call_id"]),
                         ("answer_not_active", "ringing", r["call_id"]))
        time.sleep(0.4)                                   # polls while it rings
        self.assertEqual(self.be.calls[p]["state"], "incoming")
        self.assertFalse(self.svc.audio_attached)
        self.assertEqual(self.svc.op_status()["other_calls"][0]["answer_timed_out"], True)
        self._no_hangup(p)

    def test_the_release_stops_our_audio_and_writes_the_state_at_once(self):
        """No poll after the release (a crash in the next poll must not let the
        guard hang up the released call)."""
        p = self._ring()
        self.stopping = True
        self.poller.join()
        n_stop = self.be.log.count(("audio_stop",))
        self.svc.op_answer()
        self.assertGreater(self.be.log.count(("audio_stop",)), n_stop)
        self.assertIsNone(self.svc.audio)
        self.assertIsNone(self.svc.owned)
        with open(self.svc.state_file) as f:
            txt = f.read()
        self.assertIsNone(json.loads(txt)["owned_path"])
        self.assertNotIn(p, txt)

    def test_it_is_not_answered_again_while_it_rings(self):
        p = self._ring()
        r = self.svc.op_answer()
        self.be.answer_no_effect = False                  # a second Answer would connect it
        for cid in (None, r["call_id"]):
            a = self.svc.op_answer(cid)
            self.assertEqual((a["status"], a.get("rule")), (S.BLOCKED_BY_POLICY, "answer_timed_out"))
        self.assertEqual(self.be.log.count(("answer", p)), 1)
        self.assertEqual(self.be.calls[p]["state"], "incoming")

    def test_hangup_and_shutdown_after_the_release_send_nothing(self):
        p = self._ring()
        r = self.svc.op_answer()
        self.assertEqual(self.svc.op_hangup(r["call_id"])["status"], S.NO_CALL)
        self.svc.shutdown()
        self._no_hangup(p)

    def test_auto_answer_releases_it_and_never_hangs_up_or_declines(self):
        """Auto-answer used to hang such a call up; the hang-up could land on a
        call a person had just picked up on the handset."""
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="true")
        self.svc.ring_delay = 0.05
        self.svc.answer_active_wait = 0.5
        self.be.answer_no_effect = True
        p = self.be.ring(STRANGER)
        self.assertIsNotNone(self.svc.events.wait(["call.released"], since=0, timeout=5))
        time.sleep(0.3)
        self.be.set_state(p, "active")                    # a person picks up
        time.sleep(1.0)
        self.assertEqual(self.be.log.count(("answer", p)), 1)
        self.assertNotIn(("greeting",), [x[:1] for x in self.be.log])
        self.assertIsNone(self.svc.owned)
        self.assertFalse(self.svc.audio_attached)
        self._no_hangup(p)

    def test_a_call_that_ends_during_the_wait_is_reported_gone(self):
        p = self._ring()
        threading.Timer(0.2, lambda: self.be.drop(p)).start()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["released"], r["state"]), (S.UNKNOWN, True, "gone"))
        self.assertIsNone(self.svc.owned)
        self.assertEqual(self.svc.answer_timed_out, {})
        self._no_hangup(p)

    def test_an_answer_that_goes_active_inside_the_wait_is_still_ours(self):
        """What must still work: a slow but in-time Answer is answered, owned,
        gets audio, and is ended by our own hang-up."""
        p = self._ring()
        self.svc.answer_active_wait = 3.0
        threading.Timer(0.5, lambda: self.be.set_state(p, "active")).start()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["state"]), (S.OK, "active"))
        self.assertNotIn("released", r)
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.assertEqual(self.svc.owned["call_id"], r["call_id"])
        self.assertTrue(self.svc.audio_attached)
        self.assertEqual(self._released(), [])
        self.assertEqual(self.svc.answer_timed_out, {})
        self.assertEqual(self.svc.op_hangup(r["call_id"])["status"], S.OK)
        self.assertIn(("hangup", p), self.be.log)

    def test_a_call_seen_active_by_the_deadline_is_never_released(self):
        """The last look is at or after the deadline: a call that polls already
        show active is ours, however the wait loop was timed (red on the first
        version of the fix: released as active, a silent line)."""
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.be.answer_block = 0.3                        # active, seen by polls, before Answer returns
        self.svc.answer_active_wait = 0
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["state"]), (S.OK, "active"))
        self.assertEqual(self.svc.owned["call_id"], r["call_id"])
        self.assertEqual(self._released(), [])
        self._no_hangup(p)

    def test_the_default_wait_is_three_seconds(self):
        self.assertEqual(PhoneService(self.be, config_path=self.cfg, state_dir=Path(self.tmp.name) / "s2",
                                      state_file=Path(self.tmp.name) / "cs2.json").answer_active_wait, 3.0)

    # --- second review of the fix (2026-11-28) ---

    def test_a_call_that_goes_active_between_the_last_look_and_the_release_is_kept(self):
        """The last look and the release are one step under the lock: a call that
        a poll shows active before the release takes the lock is ours, not
        released as "active" with a silent line (red before: unknown, released)."""
        p = self._ring()
        release = self.svc._release_at_timeout

        def late(*a, **kw):
            self.be.set_state(p, "active")                # after the last look ...
            time.sleep(0.2)                               # ... and a poll has seen it
            return release(*a, **kw)
        self.svc._release_at_timeout = late
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["state"]), (S.OK, "active"))
        self.assertNotIn("released", r)
        self.assertEqual(self.svc.owned["call_id"], r["call_id"])
        self.assertEqual(self._released(), [])
        self.assertEqual(self.svc.answer_timed_out, {})
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.assertEqual(self.svc.op_hangup(r["call_id"])["status"], S.OK)
        self.assertIn(("hangup", p), self.be.log)

    def test_the_deadline_decision_is_made_on_a_fresh_read(self):
        """Polls are stalled, so the snapshot still says ringing, but our Answer
        made the call live. A fresh read at the deadline sees it: answered, not
        released as "ringing" (red before: unknown, released, state ringing)."""
        p = self._ring()
        self.be.answer_no_effect = False                  # our Answer lands
        self.stopping = True
        self.poller.join()                                # no poll from here on
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["state"]), (S.OK, "active"))
        self.assertEqual(self.svc.owned["call_id"], r["call_id"])
        self.assertEqual(self._released(), [])
        self._no_hangup(p)

    def test_an_unreadable_list_at_the_deadline_is_read_again_before_releasing(self):
        """The reviewer's sequence: the call list cannot be read from just before
        our Answer lands until after the 3 s. The call is live and ours; it must
        not be released as "ringing" and left as a silent line nobody ends (red
        before: unknown, released, ringing; hangup no_call)."""
        p = self._ring()
        self.be.answer_no_effect = False
        self.svc.answer_unreadable_wait = 3.0
        answer = self.be.answer

        def answer_during_an_outage(path):
            self.be.calls_fail = True
            time.sleep(0.1)
            answer(path)                                  # the call goes active on the phone
        self.be.answer = answer_during_an_outage
        threading.Timer(1.2, lambda: setattr(self.be, "calls_fail", False)).start()   # after the 0.5 s wait
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["state"]), (S.OK, "active"))
        self.assertEqual(self.svc.owned["call_id"], r["call_id"])
        self.assertEqual(self._released(), [])
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.assertTrue(self.svc.audio_attached)
        self.assertEqual(self.svc.op_hangup(r["call_id"])["status"], S.OK)
        self.assertIn(("hangup", p), self.be.log)

    def test_a_list_unreadable_for_the_whole_extra_wait_ends_in_a_release_that_says_so(self):
        """The claim never outlives the two waits. Nothing is sent, and the result
        says the state is the last one seen, not a fresh one."""
        p = self._ring()
        self.svc.answer_unreadable_wait = 0.4
        answer = self.be.answer

        def answer_then_outage(path):
            answer(path)                                  # accepted, no effect
            self.be.calls_fail = True
        self.be.answer = answer_then_outage
        t0 = time.monotonic()
        r = self.svc.op_answer()
        self.assertGreaterEqual(time.monotonic() - t0, 0.9)          # 0.5 s + 0.4 s
        self.assertEqual((r["status"], r["released"], r["rule"], r["state"]),
                         (S.UNKNOWN, True, "answer_not_active", "ringing"))
        self.assertIs(r["calls_unreadable"], True)
        self.assertIsNone(self.svc.owned)
        self.assertIsNone(self.svc.audio)
        self.be.calls_fail = False
        self.be.set_state(p, "active")                    # a person picks up
        self.assertIsNotNone(self.svc.events.wait(["call.foreign"], since=0, timeout=2))
        time.sleep(0.3)
        self.assertIsNone(self.svc.owned)
        self.assertFalse(self.svc.audio_attached)
        self._no_hangup(p)

    def test_a_readable_list_adds_no_wait_and_no_unreadable_mark(self):
        p = self._ring()
        self.svc.answer_unreadable_wait = 30
        t0 = time.monotonic()
        r = self.svc.op_answer()
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual((r["status"], r["state"]), (S.UNKNOWN, "ringing"))
        self.assertNotIn("calls_unreadable", r)
        self._no_hangup(p)

    def test_a_call_lost_in_a_link_drop_during_the_wait_is_not_readopted_and_hung_up(self):
        """The call vanishes around a link drop while we wait, so it is kept for
        re-adoption. The release clears that record: when the call comes back
        active (a person picked up) it is not made ours again, failed closed and
        hung up."""
        p = self._ring()
        self.svc.answer_active_wait = 1.0
        saved = {}

        def vanish():
            with self.be.lock:
                saved.update(self.be.calls.pop(p))
            self.be.calls_fail = False
        threading.Timer(0.3, lambda: setattr(self.be, "calls_fail", True)).start()
        threading.Timer(0.45, vanish).start()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["released"], r["state"]), (S.UNKNOWN, True, "gone"))
        back = "/fake/call-back"
        with self.be.lock:
            self.be.calls[back] = dict(saved, state="active")        # it is back, and live
        time.sleep(1.5)
        self._no_hangup(back)
        self._no_hangup(p)
        self.assertEqual([e for e in list(self.svc.events.events) if e["type"] == "call.readopted"], [])
        self.assertIsNone(self.svc.owned)
        self.assertFalse(self.svc.audio_attached)
        self.assertIsNone(self.svc.lost_owned)

    def test_a_fresh_read_never_answers_for_a_claim_that_is_gone(self):
        """A poll saw the call vanish in a link drop (the claim is gone, the call
        is kept for re-adoption), polls then stall, and at the deadline the call
        is back, active, at the same path. Ok would mean "ours" with nothing
        owned (red before: ok/active, and the next poll re-adopted it and hung
        it up)."""
        p = self._ring()
        self.svc.answer_active_wait = 1.0
        saved = {}

        def vanish():
            with self.be.lock:
                saved.update(self.be.calls.pop(p))
            self.be.calls_fail = False

        def back_active():
            with self.be.lock:
                self.be.calls[p] = dict(saved, state="active")       # a person picked up
        threading.Timer(0.3, lambda: setattr(self.be, "calls_fail", True)).start()
        threading.Timer(0.45, vanish).start()
        threading.Timer(0.7, lambda: setattr(self, "stopping", True)).start()   # polls stall
        threading.Timer(0.85, back_active).start()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["released"], r["state"]), (S.UNKNOWN, True, "gone"))
        for _ in range(5):                                # polls run again
            self.svc.poll_calls_once()
            time.sleep(0.05)
        self._no_hangup(p)
        self.assertEqual([e for e in list(self.svc.events.events) if e["type"] == "call.readopted"], [])
        self.assertIsNone(self.svc.owned)
        self.assertFalse(self.svc.audio_attached)

    def test_a_poll_view_never_answers_for_a_claim_that_is_gone(self):
        """Before the deadline the wait reads the poll's view. The claim is gone
        (dropped or released by something else) while that view shows an active
        call at the path: ok would mean "ours" with nothing owned (red before:
        ok/active on the first look)."""
        p = self._ring()
        self.svc.answer_active_wait = 0.3
        answer = self.be.answer

        def answer_then_lose_the_claim(path):
            answer(path)                                  # accepted, no effect on the phone
            with self.svc.lock:
                self.svc._disown()
                self.svc.calls[p] = dict(self.svc.calls[p], state="active")
        self.be.answer = answer_then_lose_the_claim
        self.stopping = True
        self.poller.join()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["released"], r["rule"]), (S.UNKNOWN, True, "answer_not_active"))
        self.assertIsNone(self.svc.owned)
        self._no_hangup(p)

    def test_a_different_number_active_at_the_path_is_not_our_answer(self):
        """Paths are reused. Polls are stalled; at the deadline the path shows an
        active call with another known number: not the call we answered."""
        p = self._ring()
        answer = self.be.answer

        def answer_then_swap(path):
            answer(path)                                  # accepted, no effect
            with self.be.lock:
                self.be.calls[p] = {"state": "active", "number": OWNER}
        self.be.answer = answer_then_swap
        self.stopping = True
        self.poller.join()
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["released"], r["rule"]), (S.UNKNOWN, True, "answer_not_active"))
        self.assertIsNone(self.svc.owned)
        self.assertIsNone(self.svc.audio)
        self._no_hangup(p)

    def test_the_backend_is_told_the_answer_was_given_up_before_audio_stops(self):
        """The Mac backend keeps a confirmed answer claim, and keeps that call's
        audio link up (silent) on a plain audio_stop. It is told first that the
        call was given up, so the link is dropped as at a timeout."""
        p = self._ring()
        self.svc.op_answer()
        self.assertEqual(self.be.log.count(("answer_given_up", p)), 1)
        i = self.be.log.index(("answer_given_up", p))
        self.assertIn(("audio_stop",), self.be.log[i:])
        self.assertNotIn(("audio_stop",), self.be.log[self.be.log.index(("answer", p)):i])

    def test_a_backend_that_cannot_take_the_give_up_does_not_stop_the_release(self):
        p = self._ring()
        self.be.given_up_raises = RuntimeError("link down")
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r["released"]), (S.UNKNOWN, True))
        self.assertIsNone(self.svc.owned)
        self.assertIsNone(self.svc.audio)
        self._no_hangup(p)

    def test_a_kept_call_or_a_timed_out_answer_sends_no_give_up(self):
        p = self._ring()
        self.be.answer_no_effect = False
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.assertNotIn(("answer_given_up", p), self.be.log)
        self.svc.op_hangup()
        time.sleep(0.3)
        p2 = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.be.answer_raises = TimeoutError("NoReply")   # the backend already knows: its own timeout
        self.assertEqual(self.svc.op_answer()["rule"], "answer_timed_out")
        self.assertNotIn(("answer_given_up", p2), self.be.log)


class TestCallerIsOwner(ServiceCase):
    """The Mac loop unlocks tools only for the owner: call.incoming and
    status.call carry caller_is_owner (the owner, not merely allowlisted). The
    number itself never leaves the service."""

    def _incoming(self):
        ev = self.svc.events.wait(["call.incoming"], since=0, timeout=3)
        self.assertIsNotNone(ev)
        return ev

    def test_the_owner_is_owner(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="false")
        self.be.ring(OWNER)
        ev = self._incoming()
        self.assertIs(ev["caller_is_owner"], True)
        self.assertTrue(ev["caller_known"])
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.OK)
        self.assertIs(self.svc.op_status()["call"]["caller_is_owner"], True)
        dump = json.dumps(list(self.svc.events.events)) + json.dumps(self.svc.op_status())
        self.assertNotIn(OWNER.lstrip("+"), dump)

    def test_an_allowlisted_caller_is_known_but_not_owner(self):
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="false",
                  allowlist=f'["owner", "{STRANGER}"]')
        self.be.ring(STRANGER)
        ev = self._incoming()
        self.assertTrue(ev["caller_known"])
        self.assertIs(ev["caller_is_owner"], False)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.assertIs(self.svc.op_status()["call"]["caller_is_owner"], False)

    def test_withheld_and_strangers_are_not_owner(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="false")
        self.be.ring("")
        ev = self._incoming()
        self.assertTrue(ev["caller_hidden"])
        self.assertIs(ev["caller_is_owner"], False)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)       # "any" answers a hidden caller
        self.assertIs(self.svc.op_status()["call"]["caller_is_owner"], False)

    def test_an_outgoing_call_has_no_caller_is_owner(self):
        self.svc.op_dial("owner", "out1")
        self.assertIsNotNone(self.svc.events.wait(["call.dialing"], since=0, timeout=3))
        self.assertIsNone(self.svc.op_status()["call"]["caller_is_owner"])


class TestStaleFailingNeverDisablesProtection(ServiceCase):
    """Peer read of batch 1: self.failing was cleared only when an owned call
    ended. A release, a dropped claim or an identity change left it set, and
    _reconcile_audio then skipped the timed-out-claim stop and the detach for
    every later call until restart."""

    def _next_call_still_detaches(self):
        self.be.routing_unsafe = False
        self.be.hangup_noop = False
        with self.be.lock:
            self.be.calls.clear()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (self.svc.calls or self.svc.owned):
            time.sleep(0.05)
        since = self.svc.events.latest_seq()
        self.assertEqual(self.svc.op_dial("owner", f"next-{since}")["status"], S.OK)
        ours = next(iter(self.be.calls))
        self.be.set_state(ours, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=since, timeout=3))
        self.be.set_state(ours, "held")
        person = self.be.ring(STRANGER)
        self.be.set_state(person, "active")              # a person's call on the handset
        self.assertIsNotNone(self.svc.events.wait(["audio.detached"], since=since, timeout=2),
                             "our audio stayed on beside a person's active call")
        self.assertIsNone(self.svc.audio)

    def test_fail_closed_then_released_answer_timeout(self):
        """The peer's chained script: routing unsafe while Answer is blocked,
        audio_failed, then the timed-out Answer's call is released."""
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.be.hangup_noop = True                       # the fail-closed hang-up does not land
        self.be.answer_block = 0.8
        self.be.answer_raises = TimeoutError("NoReply")
        threading.Timer(0.2, lambda: setattr(self.be, "routing_unsafe", True)).start()
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.UNKNOWN)
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.assertIsNotNone(self.svc.events.wait(["call.released"], since=0, timeout=2))
        self.assertFalse(self.svc.owned and self.svc.owned.get("failing"))
        self.be.answer_block, self.be.answer_raises = 0, None
        self._next_call_still_detaches()

    def test_fail_closed_then_dropped_claim(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.hangup_noop = True
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        with self.svc.lock:
            self.svc.owned = {"path": p, "call_id": "in-1", "number": STRANGER, "direction": "incoming",
                              "active_at": None, "seen_seq": self.svc.calls[p]["seen_seq"]}
            owned = dict(self.svc.owned)
        self.svc._fail_closed(owned, "test: routing unsafe")
        self.svc._drop_claim("in-1")
        self.assertFalse(self.svc.owned and self.svc.owned.get("failing"))
        self._next_call_still_detaches()

    def test_fail_closed_then_identity_change(self):
        self.svc.op_dial("owner", "first")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.hangup_noop = True
        self.be.routing_unsafe = True
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=2))
        with self.be.lock:                               # the path now holds a different call
            self.be.calls[path] = {"state": "active", "number": STRANGER}
        self.assertIsNotNone(self.svc.events.wait(["call.identity_changed"], since=0, timeout=2))
        self.assertFalse(self.svc.owned and self.svc.owned.get("failing"))
        self._next_call_still_detaches()

    def test_the_marker_lives_on_the_record_and_cannot_outlive_it(self):
        """Item 4: no marker beside the record any more; a new owned call starts
        unmarked whatever happened to the last one."""
        self.assertFalse(hasattr(self.svc, "failing"))
        self._next_call_still_detaches()

    def test_a_readopted_call_does_not_copy_the_marker(self):
        """Same as before (SERVICE.md): the marker was cleared when the call
        vanished, so a re-adopted call started unmarked; it still does."""
        self.svc.op_dial("owner", "lost1")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        self.be.hangup_noop = True
        with self.svc.lock:
            owned = dict(self.svc.owned)
        self.svc._fail_closed(owned, "test")
        self.assertTrue(self.svc.owned.get("failing"))
        time.sleep(0.1)
        self.assertEqual(self.svc.hangup_requested, "lost1")   # normally a failing call is never kept ...
        self.svc.hangup_requested = None                 # ... except in the moment before its hang-up starts
        self.be.calls_fail = True                        # a link drop ...
        time.sleep(0.2)
        self.be.calls_fail = False
        self.be.drop(path)                               # ... and the call vanished with it
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and self.svc.lost_owned is None:
            time.sleep(0.02)
        self.assertIsNotNone(self.svc.lost_owned)
        self.assertNotIn("failing", self.svc.lost_owned[0])


class TestOwnHangupIsNotARoutingAlarm(ServiceCase):
    """Seen live in cases 1 and 3 of the measured test and again on 2026-11-28:
    at the service's own hang-up the phone closes its call streams a moment
    before the call leaves active, and routing.unsafe "a call is active but no
    call streams are identified" was raised for about 0.5 s."""

    def _own_active(self, cid):
        self.svc.op_dial("owner", cid)
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=3))
        time.sleep(svc_grace(self) + 0.2)                 # past ACTIVE_STREAMS_GRACE
        return path

    def test_streams_gone_right_after_our_hangup_raise_no_alarm(self):
        path = self._own_active("h1")
        since = self.svc.events.latest_seq()
        self.be.hangup_noop = True                       # the call stays active a moment
        self.assertTrue(self.svc._hangup_path(path, dict(self.svc.owned)))
        self.be.no_streams = True                        # the phone closed its streams first
        time.sleep(1.0)
        self.assertIsNone(self.svc.events.wait(["routing.unsafe"], since=since, timeout=0))
        self.assertFalse(self.svc.routing_unsafe)

    def test_streams_gone_without_our_hangup_still_alarm(self):
        self._own_active("h2")
        since = self.svc.events.latest_seq()
        self.be.no_streams = True                        # nobody hung up: that is unsafe
        self.assertIsNotNone(self.svc.events.wait(["routing.unsafe"], since=since, timeout=2))

    def test_the_quiet_window_is_short(self):
        path = self._own_active("h3")
        since = self.svc.events.latest_seq()
        self.be.hangup_noop = True
        self.svc._hangup_path(path, dict(self.svc.owned))
        self.be.no_streams = True
        ev = self.svc.events.wait(["routing.unsafe"], since=since, timeout=self.svc_hangup_grace() + 2)
        self.assertIsNotNone(ev, "a call still active long after our hang-up with no streams must alarm")

    def test_any_other_problem_during_our_hangup_still_alarms(self):
        path = self._own_active("h4")
        since = self.svc.events.latest_seq()
        self.be.hangup_noop = True
        self.svc._hangup_path(path, dict(self.svc.owned))
        self.be.no_streams = True
        self.be.graph_state = "mic"                      # a real violation at the same time
        self.assertIsNotNone(self.svc.events.wait(["routing.unsafe"], since=since, timeout=2))

    def svc_hangup_grace(self):
        from sparephone import service
        return service.HANGUP_STREAMS_GRACE


def svc_grace(case):
    from sparephone import service
    return service.ACTIVE_STREAMS_GRACE


class TestOutageLogWording(ServiceCase):
    """Wording only (Mac hardware run, 2026-11-29): the unreadable-list error
    repeated every 10 s for a whole outage, and a call that had been ours a
    minute before was announced as one the service "did not place or answer"."""

    def _hang(self, snap):
        with self.assertLogs("sparephone", level="INFO") as got:
            logging.getLogger("sparephone").info("marker")
            self.assertFalse(self.svc._hangup_path("/fake/call1", snap))
        return [(r.levelname, r.getMessage()) for r in got.records if r.getMessage() != "marker"]

    def test_the_unreadable_list_is_an_error_once_per_outage_then_info(self):
        snap = {"path": "/fake/call1", "call_id": "x", "number": OWNER}
        self.be.calls_fail = True
        first = self._hang(snap)
        self.assertEqual([l for l, _ in first], ["ERROR"])
        self.assertIn("could not be read", first[0][1])
        self.assertEqual(self._hang(snap), [])                       # inside the 10 s: no line at all
        self.svc._unread_log_at -= 11
        again = self._hang(snap)
        self.assertEqual([l for l, _ in again], ["INFO"])
        self.assertIn("still", again[0][1])
        self.be.calls_fail = False                                   # the list reads again
        with self.assertLogs("sparephone", level="INFO"):
            logging.getLogger("sparephone").info("marker")
            self.svc._hangup_path("/fake/call1", snap)               # already gone: True, nothing logged
        self.be.calls_fail = True
        self.assertEqual([l for l, _ in self._hang(snap)], ["ERROR"])   # a new outage: an error again

    def _foreign_line(self, lost_number):
        self.stopping = True
        self.poller.join()                                           # joining again is harmless
        if lost_number:
            self.svc.lost_owned = ({"call_id": "old", "number": lost_number, "direction": "outgoing"},
                                   time.monotonic() - 60)            # far outside the re-adoption window
        p = self.be.ring(OWNER)
        self.be.set_state(p, "active")
        with self.assertLogs("sparephone", level="WARNING") as got:
            self.svc.poll_calls_once()
        self.assertIsNone(self.svc.owned)                            # never taken back
        self.assertIsNotNone(self.svc.events.wait(["call.foreign"], since=0, timeout=0))
        self.assertNotIn(("hangup", p), self.be.log)
        return " ".join(r.getMessage() for r in got.records)

    def test_a_call_lost_in_a_link_drop_and_back_too_late_is_named_as_that(self):
        text = self._foreign_line(OWNER)
        self.assertIn("lost in a link drop", text)
        self.assertNotIn("did not place or answer", text)
        self.assertNotIn(OWNER.lstrip("+"), text)

    def _ending_then_back(self, number_back, age=0.0):
        """Our hang-up meets an unreadable list (the Mac's audio-died path: a hang-up
        was requested, so no lost-call record is written), then a call is up."""
        self.stopping = True
        self.poller.join()
        self.be.calls_fail = True
        self.assertFalse(self.svc._hangup_path("/fake/gone", {"path": "/fake/gone", "call_id": "x", "number": OWNER}))
        self.be.calls_fail = False
        self.assertIsNone(self.svc.lost_owned)
        if age:
            self.svc._ending_unread = (self.svc._ending_unread[0], self.svc._ending_unread[1] - age)
        p = self.be.ring(number_back)
        self.be.set_state(p, "active")
        with self.assertLogs("sparephone", level="WARNING") as got:
            self.svc.poll_calls_once()
        self.assertIsNone(self.svc.owned)                            # the action is unchanged: left alone
        self.assertIsNotNone(self.svc.events.wait(["call.foreign"], since=0, timeout=0))
        self.assertNotIn(("hangup", p), self.be.log)
        return " ".join(r.getMessage() for r in got.records)

    def test_a_call_we_were_ending_when_the_link_dropped_is_named_as_that(self):
        text = self._ending_then_back(OWNER)
        self.assertIn("was ending when the link dropped", text)
        self.assertNotIn("did not place or answer", text)
        self.assertNotIn(OWNER.lstrip("+"), text)

    def test_another_number_or_a_later_call_keeps_the_old_wording(self):
        self.assertIn("did not place or answer", self._ending_then_back(STRANGER))

    def test_the_same_number_long_after_the_outage_keeps_the_old_wording(self):
        self.assertIn("did not place or answer", self._ending_then_back(OWNER, age=31))

    def test_any_other_call_keeps_the_old_wording(self):
        for lost in (None, STRANGER):
            with self.subTest(lost=lost):
                text = self._foreign_line(lost)
                self.assertIn("did not place or answer", text)
                self.be.calls.clear()
                self.svc.poll_calls_once()
                self.svc.lost_owned = None


class TestGreetingVoiceSetting(unittest.TestCase):
    def cfg(self, extra=""):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            write_cfg(p)
            p.write_text(p.read_text() + extra)
            os.chmod(p, 0o600)
            return policy.load_config(p)

    def test_auto_by_default_flite_on_request_anything_else_is_a_config_problem(self):
        self.assertEqual(self.cfg().greeting_voice, "auto")
        self.assertEqual(self.cfg('greeting_voice = "flite"\n').greeting_voice, "flite")
        bad = self.cfg('greeting_voice = "robot"\n')
        self.assertFalse(bad.loaded)
        self.assertEqual(bad.problem, "invalid config (greeting_voice)")


class TestStatusForADisplay(ServiceCase):
    """Fields a read-only display needs (status page read, 2026-11-29): a value
    that changes when the service starts again, the hourly limits, how long the
    call has been active, and whether a call the service dialed went to the
    owner. Nothing here carries a number."""

    def _events(self, typ):
        return [e for e in list(self.svc.events.events) if e["type"] == typ]

    def _until(self, fn, what):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            if fn():
                return
            time.sleep(0.02)
        self.fail(what)

    def test_the_boot_id_is_stable_in_one_run_and_new_in_the_next(self):
        a, b = self.svc.op_status()["boot_id"], self.svc.op_status()["boot_id"]
        self.assertEqual(a, b)
        self.assertRegex(a, r"^[0-9a-f]{16}$")
        d = Path(self.tmp.name)
        other = PhoneService(FakeBackend(), config_path=self.cfg, state_dir=d / "state2",
                             state_file=d / "call-state2.json")
        self.assertNotEqual(other.op_status()["boot_id"], a)

    def test_the_hourly_limits_are_in_status_and_none_without_a_config(self):
        write_cfg(self.cfg, calls_per_hour=7, sms_per_hour=3)
        st = self.svc.op_status()
        self.assertEqual((st["calls_per_hour"], st["sms_per_hour"]), (7, 3))
        self.cfg.unlink()
        st = self.svc.op_status()
        self.assertEqual((st["calls_per_hour"], st["sms_per_hour"]), (None, None))

    def test_active_for_s_is_none_until_active_then_counts(self):
        self.svc.op_dial("owner", "d1")
        self._until(lambda: self.svc.op_status()["call"], "the dialed call")
        self.assertIsNone(self.svc.op_status()["call"]["active_for_s"])
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self._until(lambda: self.svc.op_status()["call"]["active_for_s"] is not None, "active")
        with self.svc.lock:
            self.svc.owned["active_at"] -= 42
        self.assertEqual(self.svc.op_status()["call"]["active_for_s"], 42)

    def test_a_call_dialed_to_the_owner_says_so_on_each_of_its_events(self):
        self.svc.op_dial("owner", "d1")
        self._until(lambda: self._events("call.dialing"), "dialing")
        p = next(iter(self.be.calls))
        self.be.set_state(p, "active")
        self._until(lambda: self._events("call.active"), "active")
        self.be.drop(p)
        self._until(lambda: self._events("call.ended"), "ended")
        for typ in ("call.dialing", "call.active", "call.ended"):
            ev = self._events(typ)[-1]
            self.assertIs(ev["ours"], True, typ)
            self.assertIs(ev["to_owner"], True, typ)

    def test_a_call_dialed_to_another_allowed_number_is_not_to_the_owner(self):
        write_cfg(self.cfg, allowlist=f'["owner", "{STRANGER}"]')
        self.assertEqual(self.svc.op_dial(STRANGER, "d2")["status"], S.OK)
        self._until(lambda: self._events("call.dialing"), "dialing")
        self.assertIs(self._events("call.dialing")[-1]["to_owner"], False)

    def test_calls_the_service_did_not_dial_carry_no_to_owner(self):
        write_cfg(self.cfg, inbound_answer='"any"', auto_answer="false")
        p = self.be.ring(OWNER)                           # incoming, then answered: ours, but not dialed
        self._until(lambda: self._events("call.incoming"), "incoming")
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self._until(lambda: self._events("call.active"), "active")
        self.be.drop(p)
        self._until(lambda: self._events("call.ended"), "ended")
        q = self.be.ring(STRANGER)                        # a handset call that is not ours at all
        self.be.set_state(q, "dialing")
        self._until(lambda: len(self._events("call.dialing")) >= 1, "foreign dialing")
        for ev in list(self.svc.events.events):
            self.assertNotIn("to_owner", ev, ev["type"])

    def test_no_new_field_carries_a_number(self):
        self.svc.op_dial("owner", "d1")
        self._until(lambda: self._events("call.dialing"), "dialing")
        dump = json.dumps(list(self.svc.events.events)) + json.dumps(self.svc.op_status())
        self.assertNotIn(OWNER.lstrip("+"), dump)


class TestWatchStatus(ServiceCase):
    """A lighter status for the audio watch (every 15 s): only what decide()
    reads, without the pairing read and the watch's own summary."""
    FIELDS = ("status", "link", "call", "other_calls", "unclaimed_call")
    # for the watch's fast path only (fast_reconnect.py); not part of the full status
    EXTRAS = ("rule_loaded", "emergency_window", "streams_calls", "no_streams_calls")

    def _agree(self):
        full = self.svc.dispatch({"op": "status"})
        light = self.svc.dispatch({"op": "watch_status"})
        self.assertEqual(sorted(light), sorted(self.FIELDS + self.EXTRAS))
        for k in self.FIELDS:
            self.assertEqual(light[k], full[k], k)
        return light

    def test_the_two_forms_agree_idle_ringing_and_in_a_call(self):
        self._agree()
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.assertTrue(self._agree()["other_calls"])
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.assertIsNotNone(self._agree()["call"])

    def test_it_skips_the_pairing_read(self):
        calls = []
        self.be.pairing_status = lambda: calls.append(1) or {}
        self.svc.dispatch({"op": "watch_status"})
        self.assertEqual(calls, [])

    def test_the_extras_for_the_fast_path(self):
        light = self.svc.dispatch({"op": "watch_status"})
        self.assertEqual(light["rule_loaded"], self.svc.routing.get("rule_loaded"))
        self.assertIs(light["emergency_window"], False)
        self.assertEqual((light["streams_calls"], light["no_streams_calls"]), (0, 0))

    def test_a_call_that_gets_its_audio_is_counted(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.ring(STRANGER)
        time.sleep(0.4)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.svc.audio_attached:
            time.sleep(0.05)
        self.assertTrue(self.svc.audio_attached)
        self.assertEqual(self.svc.streams_calls, 1)
        self.assertEqual(self.svc.no_streams_calls, 0)
        with self.svc.lock:                              # a re-attach inside the same call
            owned, handle = dict(self.svc.owned), self.svc.audio
            self.svc.audio_attached = False
        self.svc._try_attach(owned, handle)
        self.assertTrue(self.svc.audio_attached)
        self.assertEqual(self.svc.streams_calls, 1)      # still one call with audio

    def test_a_call_with_audio_and_a_call_without_streams_are_counted_once_each(self):
        from sparephone.links import NO_STREAMS
        owned = {"call_id": "c1", "direction": "outgoing", "active_at": None, "t0": time.monotonic()}
        with self.svc.lock:
            self.svc.owned = dict(owned, path="/x", number=None)
        self.svc.routing = {"ok": False, "problems": [NO_STREAMS]}
        self.svc._fail_closed(owned, "routing unsafe: problems")
        self.svc._fail_closed(owned, "routing unsafe: problems")          # the same call again
        self.assertEqual(self.svc.no_streams_calls, 1)
        owned2 = dict(owned, call_id="c2")
        with self.svc.lock:
            self.svc.owned = dict(owned2, path="/y", number=None)
        self.svc.routing = {"ok": False, "bad_links": ["x"]}              # another reason: not counted
        self.svc._fail_closed(owned2, "routing unsafe: bad_links")
        self.assertEqual(self.svc.no_streams_calls, 1)
        self.assertEqual(self.svc.dispatch({"op": "watch_status"})["no_streams_calls"], 1)


class TestHangupRetryAndThread(ServiceCase):
    def _answered(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        path = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        return path

    def _hangups(self, path):
        return sum(1 for e in self.be.log if e == ("hangup", path))

    def test_an_ignored_hang_up_is_repeated_after_the_retry_interval(self):
        path = self._answered()
        self.be.hangup_noop = True
        self.svc.hangup_retry = 0.2
        t = threading.Thread(target=self.svc.op_hangup, daemon=True)
        t.start()
        time.sleep(0.75)
        n = self._hangups(path)
        self.assertGreaterEqual(n, 3)                    # at 0, 0.2, 0.4, 0.6 s
        self.assertLessEqual(n, 5)
        self.be.hangup_noop = False
        t.join(3)
        self.assertNotIn(path, self.be.calls)

    def test_the_default_interval_is_one_second(self):
        from sparephone import service as service_mod
        self.assertEqual(service_mod.HANGUP_RETRY, 1.0)
        self.assertEqual(self.svc.hangup_retry, 1.0)
        path = self._answered()
        self.be.hangup_noop = True
        t = threading.Thread(target=self.svc.op_hangup, daemon=True)
        t.start()
        time.sleep(0.75)
        self.assertEqual(self._hangups(path), 1)
        self.be.hangup_noop = False
        t.join(4)

    def test_a_hang_up_thread_of_an_earlier_call_does_not_delay_this_calls(self):
        release = threading.Event()
        old = threading.Thread(target=release.wait, daemon=True)     # an earlier call's hang-up, still blocked
        old.start()
        self.svc.hangup_thread, self.svc.hangup_thread_call = old, "earlier"
        path = self._answered()
        owned = dict(self.svc.owned)
        self.svc._keep_failing(owned, None)
        self.assertIsNot(self.svc.hangup_thread, old)
        self.assertEqual(self.svc.hangup_thread_call, owned["call_id"])
        deadline = time.monotonic() + 3
        while path in self.be.calls and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertNotIn(path, self.be.calls)            # the current call was hung up at once
        mine = self.svc.hangup_thread
        self.svc.hangup_thread = blocked = threading.Thread(target=release.wait, daemon=True)
        blocked.start()
        self.svc._keep_failing(owned, None)              # the same call, a hang-up already running: no second one
        self.assertIs(self.svc.hangup_thread, blocked)
        release.set()
        self.assertIsNotNone(mine)


class TestTonesOnlyIntoOurOnlyActiveCall(ServiceCase):
    """Whole-codebase review 2026-11-28, service #1: SendTones has no call
    argument, so a tone goes to whichever call is active. Tones are sent only
    while ours is the only call the phone lists and it is active, checked on a
    fresh read before every digit."""
    def _ours_active(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        ours = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.be.set_state(ours, "active")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not (self.svc.owned and self.svc.owned["active_at"]):
            time.sleep(0.05)
        self.assertIsNotNone(self.svc.owned["active_at"])
        return ours

    def _tones(self):
        return [e for e in self.be.log if e[0] == "tone"]

    def test_no_tone_into_a_persons_active_call_while_ours_is_held(self):
        ours = self._ours_active()
        person = self.be.ring(OWNER)                     # a second call, taken on the handset
        self.be.set_state(ours, "held")
        self.be.set_state(person, "active")
        r = self.svc.op_send_dtmf("12")
        self.assertEqual(self._tones(), [])
        self.assertEqual(r["status"], S.BLOCKED_BY_POLICY)
        self.assertEqual(r["rule"], "not_the_only_active_call")
        self.assertEqual(r["digits_sent"], 0)

    def test_no_tone_while_another_call_is_listed_even_if_ours_is_active(self):
        ours = self._ours_active()
        self.be.ring(OWNER)                              # waiting: a tap on the handset can swap them
        r = self.svc.op_send_dtmf("1")
        self.assertEqual(self._tones(), [])
        self.assertEqual(r["status"], S.BLOCKED_BY_POLICY)

    def test_it_stops_between_digits_when_a_second_call_appears(self):
        self._ours_active()
        self.svc.dtmf_gap = 0.3
        out = {}
        t = threading.Thread(target=lambda: out.update(self.svc.op_send_dtmf("123")), daemon=True)
        t.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self._tones():
            time.sleep(0.01)
        self.be.ring(OWNER)
        t.join(5)
        self.assertEqual(self._tones(), [("tone", "1")])
        self.assertEqual(out["status"], S.BLOCKED_BY_POLICY)
        self.assertEqual(out["digits_sent"], 1)

    def test_an_unreadable_call_list_sends_nothing(self):
        self._ours_active()
        self.be.calls_fail = True
        r = self.svc.op_send_dtmf("1")
        self.be.calls_fail = False
        self.assertEqual(self._tones(), [])
        self.assertEqual(r["status"], S.UNAVAILABLE)

    def test_our_only_active_call_still_gets_its_tones(self):
        self._ours_active()
        r = self.svc.op_send_dtmf("12")
        self.assertEqual(r["status"], S.OK)
        self.assertEqual(self._tones(), [("tone", "1"), ("tone", "2")])

    def test_a_timed_out_tone_is_unknown_and_the_rest_are_not_sent(self):
        """linux-audio #1: the digit in flight may still be played. The answer is
        unknown, the digit is not counted as sent, and no further digit goes out."""
        self._ours_active()
        self.be.tone_raises = TimeoutError("org.freedesktop.DBus.Error.NoReply")
        r = self.svc.op_send_dtmf("123")
        self.assertEqual(r["status"], S.UNKNOWN)
        self.assertEqual(r["digits_sent"], 0)
        self.assertEqual(self._tones(), [("tone", "1")])

    def test_a_refused_tone_is_an_error(self):
        self._ours_active()
        self.be.tone_raises = RuntimeError("refused")
        r = self.svc.op_send_dtmf("12")
        self.assertEqual(r["status"], S.ERROR)
        self.assertEqual(self._tones(), [("tone", "1")])


if __name__ == "__main__":
    unittest.main()


class TestAnswerPreparingIsNotFailedClosed(ServiceCase):
    """Review 2026-11-28, service #2: op_answer claimed the call and only then
    prepared its audio. A poll during a slow prepare saw an owned call with no
    audio handle and failed it closed: the allowed caller the person asked to
    answer was hung up while still ringing."""

    def _slow_prepare(self, seconds):
        orig = self.be.audio_prepare

        def slow():
            time.sleep(seconds)                          # several polls pass meanwhile
            return orig()
        self.be.audio_prepare = slow

    def _hangups(self):
        return [x for x in self.be.log if x[0] in ("hangup", "hangup_all")]

    def test_answer_with_no_ring_time_handle_is_not_hung_up(self):
        """The ring-time prepare failed, so Answer has to prepare by itself."""
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.prepare_raises = RuntimeError("sinks not ready yet")
        p = self.be.ring(OWNER)
        time.sleep(0.5)                                  # caller ID wait over, ring prepare failed
        self.assertIsNone(self.svc.audio)
        self.be.prepare_raises = None
        self._slow_prepare(0.4)
        r = self.svc.op_answer()
        self.assertEqual(self._hangups(), [])
        self.assertEqual(r["status"], S.OK, r)
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.assertEqual(self.be.calls[p]["state"], "active")
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=2))
        self.assertEqual(self.svc.owned["path"], p)

    def test_answer_waiting_for_the_ring_time_prepare_is_not_hung_up(self):
        """The ring-time prepare is still running: Answer waits for it."""
        write_cfg(self.cfg, inbound_answer='"any"')
        self._slow_prepare(0.8)
        p = self.be.ring(OWNER)
        time.sleep(0.4)                                  # caller ID wait over, ring prepare running
        self.assertIsNone(self.svc.audio)
        r = self.svc.op_answer()
        self.assertEqual(self._hangups(), [])
        self.assertEqual(r["status"], S.OK, r)
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.assertEqual(self.be.calls[p]["state"], "active")
        self.assertEqual(self.be.log.count(("audio_prepare",)), 1)

    # ----- the edges of the fix -----

    def _ring_with_no_handle(self, number=OWNER):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.be.prepare_raises = RuntimeError("sinks not ready yet")
        p = self.be.ring(number)
        time.sleep(0.5)
        self.be.prepare_raises = None
        self.assertIsNone(self.svc.audio)
        return p

    def _after_prepare(self, then):
        """Run `then` once, on the answering thread, between the prepare and the claim."""
        orig, answering = self.svc._prepare_audio, threading.get_ident()

        def prepare():
            orig()
            if threading.get_ident() == answering:
                self.svc._prepare_audio = orig
                then()
        self.svc._prepare_audio = prepare

    def _slow_fresh_read(self):
        """The answering thread's own call-list read takes a few polls, so a
        wrongly claimed call would be acted on by a poll before it is dropped."""
        orig, answering = self.be.get_calls, threading.get_ident()

        def get_calls():
            if threading.get_ident() == answering:
                time.sleep(0.3)
            return orig()
        self.be.get_calls = get_calls

    def _wait(self, cond, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not cond():
            time.sleep(0.02)
        return cond()

    def _nothing_sent(self):
        self.assertEqual([x for x in self.be.log if x[0] in ("answer", "hangup", "hangup_all")], [])
        self.assertIsNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=0))
        self.assertIsNone(self.svc.owned)

    def test_a_person_answering_during_the_prepare_is_never_claimed(self):
        """Rule one: the person picks up on the handset while our prepare runs.
        A poll removes the unused handle; the call must not become ours (owned,
        active and without a handle, it would be hung up)."""
        p = self._ring_with_no_handle()

        def person_answers():
            self.be.set_state(p, "active")
            self.assertTrue(self._wait(lambda: self.svc.audio is None))   # a poll saw it and tore down
        self._after_prepare(person_answers)
        self._slow_fresh_read()
        r = self.svc.op_answer()
        time.sleep(0.3)
        self.assertEqual(r["status"], S.NO_CALL, r)
        self.assertIn("a person answered it", r["detail"])
        self._nothing_sent()
        self.assertEqual(self.be.calls[p]["state"], "active")
        self.assertIsNone(self.svc.audio)

    def test_a_caller_giving_up_during_the_prepare_is_not_claimed(self):
        p = self._ring_with_no_handle()

        def caller_gives_up():
            self.be.drop(p)
            self.assertTrue(self._wait(lambda: p not in self.svc.calls))
        self._after_prepare(caller_gives_up)
        self._slow_fresh_read()
        r = self.svc.op_answer()
        self.assertEqual(r["status"], S.NO_CALL, r)
        self._nothing_sent()
        self.assertTrue(self._wait(lambda: self.svc.audio is None))

    def test_a_new_call_at_the_same_path_is_not_claimed(self):
        """The call asked about ended during the prepare and another rings at
        the reused path: that one gets its own decision."""
        p = self._ring_with_no_handle()

        def other_call_at_the_path():
            self.be.drop(p)
            self.assertTrue(self._wait(lambda: p not in self.svc.calls))
            with self.be.lock:
                self.be.calls[p] = {"state": "incoming", "number": STRANGER}
            self.assertTrue(self._wait(lambda: self.svc.calls.get(p, {}).get("inbound_id") == "in-2"))
        self._after_prepare(other_call_at_the_path)
        r = self.svc.op_answer("in-1")
        self.assertEqual(r["status"], S.NO_CALL, r)
        self._nothing_sent()
        self.assertEqual(self.be.calls[p]["state"], "incoming")

    def test_no_claim_without_the_audio_handle(self):
        """An owned call never starts without its handle, even while it rings."""
        p = self._ring_with_no_handle()
        self._after_prepare(self.svc._stop_audio)
        self._slow_fresh_read()
        r = self.svc.op_answer()
        time.sleep(0.3)
        self.assertEqual(r["status"], S.ERROR, r)
        self._nothing_sent()
        self.assertEqual(self.be.calls[p]["state"], "incoming")

    def test_a_failed_prepare_refuses_and_leaves_the_call_ringing(self):
        p = self._ring_with_no_handle()
        self.be.prepare_raises = RuntimeError("sinks missing")
        r = self.svc.op_answer()
        time.sleep(0.3)
        self.assertEqual(r["status"], S.ERROR, r)
        self.assertIn("not answering", r["detail"])
        self._nothing_sent()
        self.assertEqual(self.be.calls[p]["state"], "incoming")

    def test_a_refused_answer_prepares_nothing(self):
        """Rule two: a ringing call released at an Answer timeout had our audio
        torn down. A later answer is refused before any new prepare."""
        write_cfg(self.cfg, inbound_answer='"any"')
        p = self.be.ring(STRANGER)
        time.sleep(0.4)
        self.be.answer_raises, self.be.answer_no_effect = TimeoutError("NoReply"), True
        self.assertEqual(self.svc.op_answer()["status"], S.UNKNOWN)
        self.assertIsNone(self.svc.audio)
        prepares = self.be.log.count(("audio_prepare",))
        r = self.svc.op_answer()
        self.assertEqual((r["status"], r.get("rule")), (S.BLOCKED_BY_POLICY, "answer_timed_out"))
        time.sleep(0.2)
        self.assertEqual(self.be.log.count(("audio_prepare",)), prepares)
        self.assertIsNone(self.svc.audio)
        self.assertEqual(self.be.calls[p]["state"], "incoming")

    def test_an_owned_call_without_a_handle_still_fails_closed(self):
        """The rule that stays: once the call is ours, no handle means hang up,
        ringing or active."""
        p = self._ring_with_no_handle()
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.assertIsNotNone(self.svc.events.wait(["audio.ready"], since=0, timeout=2))
        self.svc._stop_audio()
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=2))
        self.assertTrue(self._wait(lambda: p not in self.be.calls))
        self.assertIn(("hangup", p), self.be.log)

    def test_an_owned_ringing_call_without_a_handle_still_fails_closed(self):
        p = self._ring_with_no_handle()
        self.be.answer_no_effect = True                  # Answer accepted, the call keeps ringing
        orig = self.be.answer

        def answer_then_lose_the_handle(path):
            orig(path)
            self.svc._stop_audio()
        self.be.answer = answer_then_lose_the_handle
        self.svc.op_answer()
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=0, timeout=2))
        self.assertTrue(self._wait(lambda: p not in self.be.calls))
