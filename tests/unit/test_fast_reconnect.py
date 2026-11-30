"""The audio watch's fast path (sparephone/fast_reconnect.py): two Bluetooth
connect requests before the WirePlumber restart. Every rule in the module's
docstring has a test here, plus the same-as-before proof: with the fast path
off, absent or failing, the restart decisions are those of the old watch."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import audio_watch as aw  # noqa: E402
from sparephone import fast_reconnect as fr  # noqa: E402
from sparephone.policy import load_config  # noqa: E402
from test_audio_watch import FakeIO, run  # noqa: E402
from test_boot_audio import facts, status  # noqa: E402

NEW = dict(rule_loaded=None, emergency_window=False, streams_calls=0, no_streams_calls=0)


def f(card=False, telephony=False, rule=None, connected=True, calls=None, **over):
    st = status(card=card, telephony=telephony, **dict(NEW, rule_loaded=rule, **over))
    return facts(status=st, phone_connected=connected, calls=(0 if telephony and calls is None else calls))


NO_CARD = f()
TEL = f(telephony=True)                       # hands-free is up, still no card
USABLE = f(card=True, telephony=True, rule=True)


class FakeFast:
    def __init__(self, on=True, replies=None):
        self.on, self.replies = on, dict(replies or {})
        self.requests, self.t, self.trial = [], 0.0, fr.fresh_trial(0)

    def enabled(self):
        return self.on

    def sleep(self, s):
        self.t += s

    def monotonic(self):
        return self.t

    def connect_profile(self, uuid):
        self.requests.append(uuid)
        r = self.replies.get(uuid, "ok")
        if isinstance(r, Exception):
            raise r
        return r

    def trial_read(self):
        return json.loads(json.dumps(self.trial))

    def trial_write(self, t):
        self.trial = t


def go(seq, fast, state=None, now=1000.0):
    io = FakeIO(seq)
    st = state if state is not None else aw.fresh_state("b")
    aw.step(io, st, now, recheck_wait=0, poll=0, fast=fast)
    return io, st


class TestGuardWithoutTheAgentGateway(unittest.TestCase):
    """Review 2026-11-28, linux-audio G: without the phone's gateway
    (telephony false) another phone's call, or a call list that could not be
    read, must stop the fast sequence too, whatever the card says."""

    def test_another_phones_call_stops_the_sequence(self):
        for card in (True, False):
            for calls in (1, 3):
                self.assertEqual(fr.guard(f(card=card, calls=calls)), "gateway_call", (card, calls))

    def test_an_unread_list_stops_the_sequence(self):
        for card in (True, False):
            unread = dict(f(card=card), calls_unread=True)
            self.assertEqual(fr.guard(unread), "gateways_unread", card)

    def test_no_call_lets_it_go_on(self):
        for card in (True, False):
            self.assertIsNone(fr.guard(f(card=card, calls=0)), card)
            self.assertIsNone(fr.guard(f(card=card)), card)


class TestTheSequence(unittest.TestCase):
    def test_hands_free_then_media_then_usable_with_no_restart(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, NO_CARD, TEL, USABLE], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG, fr.A2DP_SOURCE])
        self.assertEqual(io.restarts, [])
        self.assertIsNone(st["first_seen"])
        self.assertEqual(st["actions"], [])                    # nothing for the gaps, the order or the cap
        self.assertEqual(st["fast"]["conn"]["method"], "fast")
        self.assertIsNone(st["fast"]["since"])
        self.assertEqual(len(fast.trial["fast_s"]), 1)
        self.assertTrue(any("FAST OK usable" in l and "hands-free: ok; media: ok" in l for l in io.lines), io.lines)

    def test_a_busy_reply_is_not_a_failure_the_state_decides(self):
        fast = FakeFast(replies={fr.A2DP_SOURCE: "br-connection-busy"})
        io, st = go([NO_CARD, NO_CARD, TEL, TEL, TEL, USABLE], fast)
        self.assertEqual(st["fast"]["conn"]["method"], "fast")
        self.assertEqual(fast.requests, [fr.HFP_AG, fr.A2DP_SOURCE])         # no resend
        self.assertTrue(any("media: br-connection-busy" in l for l in io.lines))

    def test_media_is_sent_only_once_telephony_is_up_and_never_alone(self):
        fast = FakeFast()
        io, st = go([NO_CARD], fast)                                         # hands-free never comes up
        self.assertEqual(fast.requests, [fr.HFP_AG])
        self.assertTrue(any("FAST FAILED" in l for l in io.lines))
        self.assertEqual(st["first_seen"], 1000.0)                           # the restart keeps its clock
        self.assertEqual(fast.trial["fast_failed"], 1)
        self.assertLessEqual(fast.t, fr.AGE_WAIT_S + fr.HFP_BUDGET_S + fr.POLL_S)

    def test_the_budget_is_fixed(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, TEL], fast)                           # telephony, never a card
        self.assertEqual(fast.requests, [fr.HFP_AG, fr.A2DP_SOURCE])
        self.assertTrue(any("FAST FAILED not usable 20 s" in l for l in io.lines), io.lines)
        self.assertLessEqual(fast.t, fr.AGE_WAIT_S + fr.BUDGET_S + fr.POLL_S)
        self.assertEqual(io.restarts, [])                                    # not in this run

    def test_a_request_that_raises_sends_no_media_and_fails(self):
        fast = FakeFast(replies={fr.HFP_AG: TimeoutError()})
        io, st = go([NO_CARD], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])
        self.assertTrue(any("hands-free: raised TimeoutError" in l for l in io.lines))
        self.assertEqual(st["first_seen"], 1000.0)

    def test_the_phone_leaving_mid_sequence_stops_it(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, f(connected=False)], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])
        self.assertTrue(any("FAST stopped (phone_not_connected" in l for l in io.lines), io.lines)
        self.assertEqual(io.restarts, [])
        self.assertEqual(fast.trial["fast_failed"], 0)

    def test_a_call_appearing_after_hands_free_stops_it_before_media(self):
        fast = FakeFast()
        ringing = f(telephony=True, calls=1)
        io, st = go([NO_CARD, NO_CARD, ringing], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])
        self.assertTrue(any("FAST stopped (calls_unread" in l for l in io.lines), io.lines)
        up = f(telephony=True, call={"state": "active"})
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, up], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])
        self.assertTrue(any("FAST stopped (call_up" in l for l in io.lines), io.lines)

    def test_the_connection_must_be_three_seconds_old_and_a_card_by_then_is_a_no_op(self):
        fast = FakeFast()
        io, st = go([NO_CARD, USABLE], fast)                                 # the card came by itself
        self.assertEqual(fast.requests, [])
        self.assertEqual(fast.t, fr.AGE_WAIT_S)
        self.assertTrue(any("FAST not needed or not allowed" in l for l in io.lines))

    def test_one_attempt_per_no_card_episode(self):
        fast = FakeFast()
        io, st = go([NO_CARD], fast)
        n = len(fast.requests)
        go([NO_CARD], fast, st, now=1015.0)
        self.assertEqual(len(fast.requests), n)
        go([USABLE], fast, st, now=1030.0)                                   # the card is back: a new episode next time
        self.assertFalse(st["fast"]["tried"])

    def test_no_second_attempt_when_the_wait_starts_over_inside_one_episode(self):
        fast = FakeFast()
        io, st = go([NO_CARD], fast)                                         # tried, failed
        n = len(fast.requests)
        go([facts(status=None)], fast, st, now=1015.0)                       # a decline resets first_seen
        self.assertIsNone(st["first_seen"])
        io, st = go([NO_CARD], fast, st, now=1030.0)                         # WAITING again, same episode
        self.assertEqual(len(fast.requests), n)

    def test_usable_needs_the_card_telephony_and_the_routing_rule(self):
        for almost in (f(card=True, telephony=True, rule=False), f(card=True, telephony=True, rule=None),
                       f(card=True, telephony=False, rule=True)):
            self.assertFalse(fr.usable(almost))
        self.assertTrue(fr.usable(USABLE))
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, TEL, f(card=True, telephony=True, rule=False)], fast)
        self.assertTrue(any("FAST FAILED" in l for l in io.lines))
        self.assertNotEqual((st["fast"]["conn"] or {}).get("method"), "fast")

    def test_a_run_that_died_mid_sequence_is_not_a_failed_restart(self):
        st = aw.fresh_state("b")
        fr.fstate(st)["since"] = 990.0
        io, st = go([USABLE], FakeFast(), st)
        self.assertTrue(any("previous run ended during a fast reconnect" in l for l in io.lines))
        self.assertEqual(st["actions"], [])
        self.assertIsNone(st["acting_since"])

    def test_an_error_inside_the_sequence_never_escapes(self):
        fast = FakeFast()
        fast.sleep = mock.Mock(side_effect=RuntimeError("x"))
        io, st = go([NO_CARD], fast)
        self.assertTrue(any("FAST FAILED (RuntimeError)" in l for l in io.lines))
        self.assertIsNone(st["fast"]["since"])


class TestWhenItMayRun(unittest.TestCase):
    def _none_sent(self, seq, fast):
        io, st = go(seq, fast)
        self.assertEqual(fast.requests, [])
        self.assertEqual(fast.t, 0.0)
        return io, st

    def test_nothing_is_sent_when_the_setting_is_off(self):
        self._none_sent([NO_CARD], FakeFast(on=False))

    def test_on_by_default_in_a_valid_config_and_off_without_one(self):
        self.assertIs(load_config("/nonexistent").fast_reconnect, False)     # no config: off
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('owner = "+12025550100"\n')
            p.chmod(0o600)
            self.assertIs(load_config(p).fast_reconnect, True)               # valid, key absent: on
            p.write_text('owner = "+12025550100"\nfast_reconnect = false\n')
            self.assertIs(load_config(p).fast_reconnect, False)              # the switch
            p.write_text('owner = "+12025550100"\ncalls_per_hour = "many"\n')
            self.assertIs(load_config(p).fast_reconnect, False)              # an invalid config: off
            p.write_text('owner = "+12025550100"\n')
            p.chmod(0o644)
            self.assertIs(load_config(p).fast_reconnect, False)              # wrong mode: not loaded, off

    def test_not_in_the_emergency_window_or_when_the_service_cannot_say(self):
        self._none_sent([f(emergency_window=True)], FakeFast())
        old = facts()                                                        # an older service: no extras
        self._none_sent([old], FakeFast())

    def test_not_when_decide_declines(self):
        for seq in ([f(call={"state": "incoming"})], [f(connected=False)], [f(connected=None)],
                    [facts(status=None)],
                    [facts(status=status(telephony=True, **NEW), calls=None)]):    # the call list did not read
            self._none_sent(seq, FakeFast())

    def test_hands_free_already_up_without_a_card_still_gets_both_requests_in_order(self):
        fast = FakeFast()                                                    # seen 2026-11-28: telephony, no card
        io, st = go([TEL, TEL, TEL, USABLE], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG, fr.A2DP_SOURCE])
        self.assertEqual(st["fast"]["conn"]["method"], "fast")

    def test_the_setting_is_read_from_the_owner_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('owner = "+12025550100"\nfast_reconnect = true\n')
            p.chmod(0o600)
            self.assertIs(load_config(p).fast_reconnect, True)
            p.write_text('owner = "+12025550100"\nfast_reconnect = "yes"\n')
            self.assertIs(load_config(p).fast_reconnect, False)              # an invalid config is not "on"


class TestSameAsBefore(unittest.TestCase):
    """The old watch (fast=None) against the new one with the fast path off,
    not allowed, and failing: the same restarts at the same times, and the
    same lines apart from the FAST ones."""
    SEQS = {
        "card missing, restart works": [NO_CARD] * 3 + [USABLE],
        "card back before the confirm": [NO_CARD, USABLE, NO_CARD, NO_CARD, NO_CARD, USABLE],
        "restart fails, then the full restart": [NO_CARD] * 12,
        "a call is up": [f(call={"state": "active"})] * 4,
        "phone away then back": [f(connected=False), NO_CARD, NO_CARD, NO_CARD, USABLE],
    }

    def _play(self, seq, fast, after_card):
        st, out = aw.fresh_state("b"), []
        for i, facts_ in enumerate(seq):
            io = FakeIO([facts_], after_card=after_card)
            aw.step(io, st, 1000.0 + 15 * i, recheck_wait=0, poll=0, fast=fast)
            lines = [l for l in io.lines if " FAST " not in l]
            out.append((i, io.restarts, lines, st["first_seen"], json.dumps(st["actions"]), st["capped"]))
        return out

    def test_restart_decisions_are_identical(self):
        for name, seq in self.SEQS.items():
            for after_card in (True, False):
                old = self._play(seq, None, after_card)
                for label, fast in (("setting off", FakeFast(on=False)),
                                    ("fast path fails", FakeFast())):
                    with self.subTest(case=name, fast=label, after_card=after_card):
                        self.assertEqual(self._play(seq, fast, after_card), old)

    def test_the_longest_run_still_fits_the_unit_timeout(self):
        unit = (Path(__file__).resolve().parents[2] / "systemd" / "sparephone-audio-watch.service").read_text()
        timeout = int(next(l for l in unit.splitlines() if l.startswith("TimeoutStartSec=")).split("=")[1])
        self.assertGreaterEqual(timeout, fr.WORST_CASE_S + 30)
        self.assertGreaterEqual(aw.WORST_CASE_S, fr.WORST_CASE_S)
        self.assertGreater(aw.STALE_S, fr.WORST_CASE_S + 15)                 # a fast run plus one interval is not "stale"


class TestTheEvidence(unittest.TestCase):
    def _fast_connection(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, NO_CARD, TEL, USABLE], fast)
        go([USABLE], fast, st, now=1015.0)                                   # the counters are first read here
        return fast, st

    def test_a_no_audio_call_on_a_fast_connection_is_one_strike(self):
        fast, st = self._fast_connection()
        bad = f(card=True, telephony=True, rule=True, no_streams_calls=1)
        io, st = go([bad], fast, st, now=1100.0)
        self.assertTrue(st["fast"]["off"])
        self.assertTrue(st["fast"]["problem"])
        line = next(l for l in io.lines if "CALL_NO_AUDIO" in l)
        self.assertIn("method=fast", line)
        self.assertIn("fast: 1, restart: 0, unknown: 0", line)
        self.assertEqual(sum("WARNING" in l for l in io.lines), 1)
        self.assertEqual(io.restarts, [])                                    # no restart is claimed as a repair
        # the next reconnect: no requests, the ordinary restart on its schedule
        n = len(fast.requests)
        go([f(connected=False, no_streams_calls=1)], fast, st, now=1200.0)
        self.assertFalse(st["fast"]["problem"])                              # the phone reconnecting clears it
        r = []
        for i in range(4):
            io, st = go([f(no_streams_calls=1)], fast, st, now=1215.0 + 15 * i)
            r += io.restarts
        self.assertEqual(len(fast.requests), n)
        self.assertEqual(r, [aw.WP_ONLY])
        self.assertEqual(st["fast"]["conn"]["method"], "restart")

    def test_the_problem_is_in_the_status_summary_with_the_fixed_text(self):
        fast, st = self._fast_connection()
        io, st = go([f(card=True, telephony=True, rule=True, no_streams_calls=1)], fast, st, now=1100.0)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watch.json"
            aw.save(p, st, 1100.0)
            s = aw.summary(p, 1101.0)
            self.assertEqual(s["problem"], "calls may have no audio until the phone reconnects")
            self.assertTrue(s["fast_path_off"])
            self.assertEqual(s["connection_recovered_by"], "fast")

    def test_a_later_call_with_audio_clears_the_problem_but_not_the_switch(self):
        fast, st = self._fast_connection()
        go([f(card=True, telephony=True, rule=True, no_streams_calls=1)], fast, st, now=1100.0)
        go([f(card=True, telephony=True, rule=True, no_streams_calls=1, streams_calls=1)], fast, st, now=1115.0)
        self.assertFalse(st["fast"]["problem"])
        self.assertTrue(st["fast"]["off"])
        self.assertEqual(fast.trial["calls"]["fast"], {"ok": 1, "no": 1})

    def test_the_same_failure_on_a_restart_connection_is_logged_and_changes_no_mode(self):
        fast, st = FakeFast(on=False), aw.fresh_state("b")
        for i in range(3):
            io, st = go([NO_CARD], fast, st, now=1000.0 + 15 * i)
        self.assertEqual(st["fast"]["conn"]["method"], "restart")
        go([USABLE], fast, st, now=1060.0)
        io, st = go([f(card=True, telephony=True, rule=True, no_streams_calls=1)], fast, st, now=1100.0)
        self.assertIn("method=restart", next(l for l in io.lines if "CALL_NO_AUDIO" in l))
        self.assertFalse(st["fast"]["off"])
        self.assertTrue(st["fast"]["problem"])
        self.assertFalse(any("fast path is off" in l for l in io.lines))
        self.assertEqual(fast.trial["calls"]["restart"]["no"], 1)

    def test_a_service_restart_enables_the_fast_path_again(self):
        fast, st = self._fast_connection()
        go([f(card=True, telephony=True, rule=True, no_streams_calls=1)], fast, st, now=1100.0)
        io, st = go([USABLE], fast, st, now=1115.0)                          # counters back at zero
        self.assertFalse(st["fast"]["off"])
        self.assertTrue(any("enabled again" in l for l in io.lines))

    def test_a_restart_on_the_same_connection_does_not_relabel_it(self):
        st = aw.fresh_state("b")
        fr.label(st, "fast", 10.0)
        fr.label(st, "restart", 20.0)
        fr.label(st, "unknown", 30.0)
        self.assertEqual(st["fast"]["conn"], {"method": "fast", "recovered": 10.0})

    def test_a_card_we_did_not_bring_back_is_labeled_unknown(self):
        io, st = go([USABLE], FakeFast())
        self.assertEqual(st["fast"]["conn"]["method"], "unknown")

    def test_a_card_that_comes_back_late_after_our_restart_is_still_that_restart(self):
        fast, st = FakeFast(on=False), aw.fresh_state("b")
        for i in range(3):                                                   # FIRED on the third run, result: no card yet
            io = FakeIO([NO_CARD], after_card=False)
            aw.step(io, st, 1000.0 + 15 * i, recheck_wait=0, poll=0, fast=fast)
        self.assertIsNone(st["fast"]["conn"])
        go([USABLE], fast, st, now=1060.0)
        self.assertEqual(st["fast"]["conn"]["method"], "restart")
        st["fast"]["conn"] = None
        go([USABLE], fast, st, now=1030.0 + fr.LATE_RESTART_S + 1)           # much later: not ours
        self.assertEqual(st["fast"]["conn"]["method"], "unknown")

    def test_a_fast_connection_that_ends_soon_is_counted_and_its_life_is_logged(self):
        fast, st = self._fast_connection()
        io, st = go([f(connected=False)], fast, st, now=1040.0)
        self.assertTrue(any("FAST connection ended after" in l for l in io.lines), io.lines)
        self.assertEqual(fast.trial["fast_dropped_soon"], 1)
        fast, st = self._fast_connection()
        go([f(connected=False)], fast, st, now=5000.0)
        self.assertEqual(fast.trial["fast_dropped_soon"], 0)

    def test_the_numbers_line(self):
        t = fr.fresh_trial(0)
        self.assertIn("fast recoveries: 0 (failed: 0); seconds to usable min/median/max: none", fr.numbers(t))
        t["fast_s"], t["fast_failed"], t["fast_dropped_soon"] = [3.0, 7.1, 4.0], 1, 2
        t["calls"]["fast"] = {"ok": 5, "no": 1}
        line = fr.numbers(t)
        self.assertIn("fast recoveries: 3 (failed: 1)", line)
        self.assertIn("min/median/max: 3.0/4.0/7.1", line)
        self.assertIn("fast 5/1, restart 0/0, unknown 0/0", line)
        self.assertIn("ended within 60 s: 2", line)
        self.assertNotIn("\n", line)

    def test_a_broken_trial_file_never_stops_the_watch(self):
        fast = FakeFast()
        fast.trial_write = mock.Mock(side_effect=OSError())
        io, st = go([NO_CARD, NO_CARD, NO_CARD, TEL, USABLE], fast)
        self.assertEqual(st["fast"]["conn"]["method"], "fast")
        self.assertTrue(any("could not update the trial numbers" in l for l in io.lines))


class RaisingFast:
    """Every method of the fast path's io raises."""
    def __getattr__(self, name):
        def boom(*a, **k):
            raise RuntimeError(name)
        return boom


class SlowIO(FakeIO):
    """Each gather takes `cost` seconds of the fast path's clock."""
    def __init__(self, seq, fast, cost):
        super().__init__(seq)
        self.fast, self.cost = fast, cost

    def gather(self):
        self.fast.t += self.cost
        return super().gather()


class TestReviewOf14(unittest.TestCase):
    """The independent review of PR #14 (2026-11-28): each finding as a test."""
    BAD = dict(card=True, telephony=True, rule=True, no_streams_calls=1)

    def _fast_ok(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, NO_CARD, TEL, USABLE], fast)
        go([USABLE], fast, st, now=1015.0)
        return fast, st

    def test_b1a_a_later_restart_on_the_same_connection_keeps_the_fast_label_and_the_strike(self):
        fast, st = self._fast_ok()
        fast.on = False                                  # e.g. the cap, or the setting turned off meanwhile
        r = []
        for i in range(3):                               # the card is lost again, the phone connected throughout
            io, st = go([NO_CARD], fast, st, now=1030.0 + 15 * i)
            r += io.restarts
        self.assertEqual(r, [aw.WP_ONLY])
        self.assertEqual(st["fast"]["conn"]["method"], "fast")
        io, st = go([f(**self.BAD)], fast, st, now=1100.0)
        self.assertIn("method=fast", next(l for l in io.lines if "CALL_NO_AUDIO" in l))
        self.assertTrue(st["fast"]["off"])

    def test_b1b_a_card_that_comes_late_after_a_failed_attempt_is_still_fast(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, TEL], fast)       # both requests sent, the budget expires
        self.assertTrue(any("FAST FAILED" in l for l in io.lines))
        go([USABLE], fast, st, now=1030.0)
        self.assertEqual(st["fast"]["conn"]["method"], "fast")
        io, st = go([f(**self.BAD)], fast, st, now=1100.0)
        self.assertTrue(st["fast"]["off"])

    def test_b1b_a_silent_call_before_any_card_is_seen_after_our_requests_is_fast_too(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, TEL], fast)       # requests sent, no card, no label yet
        self.assertIsNone(st["fast"]["conn"])
        io, st = go([f(telephony=True, no_streams_calls=1)], fast, st, now=1030.0)
        self.assertIn("method=fast", next(l for l in io.lines if "CALL_NO_AUDIO" in l))
        self.assertTrue(st["fast"]["off"])

    def test_b1c_a_silent_call_and_a_disconnect_in_one_interval_still_strike(self):
        fast, st = self._fast_ok()
        io, st = go([f(connected=False, no_streams_calls=1)], fast, st, now=1100.0)
        self.assertIn("method=fast", next(l for l in io.lines if "CALL_NO_AUDIO" in l))
        self.assertTrue(st["fast"]["off"])
        self.assertIsNone(st["fast"]["conn"])            # and the disconnect is handled after it

    def test_b1_only_a_seen_disconnect_ends_the_fast_label(self):
        fast, st = self._fast_ok()
        go([f(connected=None, card=True, telephony=True, rule=True)], fast, st, now=1030.0)   # unreadable: kept
        self.assertEqual(st["fast"]["conn"]["method"], "fast")
        go([f(connected=False)], fast, st, now=1045.0)
        self.assertIsNone(st["fast"]["conn"])
        self.assertFalse(st["fast"]["touched"])

    def test_s1_the_emergency_window_is_checked_at_every_read(self):
        fast = FakeFast()
        io, st = go([NO_CARD, f(emergency_window=True)], fast)               # opens during the 3 s wait
        self.assertEqual(fast.requests, [])
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, f(telephony=True, emergency_window=True)], fast)   # after hands-free
        self.assertEqual(fast.requests, [fr.HFP_AG])
        self.assertTrue(any("FAST stopped (emergency_window" in l for l in io.lines), io.lines)
        missing = facts(status=status(telephony=True, rule_loaded=None, streams_calls=0, no_streams_calls=0),
                        calls=0)                                             # the field is gone: not "closed"
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, missing], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])

    def test_s2_no_media_request_with_a_call_in_the_list_even_when_the_card_is_there(self):
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, f(card=True, telephony=True, rule=None, calls=1)], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])
        self.assertTrue(any("FAST stopped (calls_unread" in l for l in io.lines), io.lines)
        fast = FakeFast()
        unread = facts(status=status(card=True, telephony=True, **NEW), calls=None)
        io, st = go([NO_CARD, NO_CARD, unread], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])                         # unread is not "empty"
        fast = FakeFast()
        io, st = go([NO_CARD, NO_CARD, f(card=True, telephony=True, other_calls=[{"state": "incoming"}])], fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])

    def _play(self, seq, fast, state=None, damage=None):
        st, out = state or aw.fresh_state("b"), []
        for i, facts_ in enumerate(seq):
            if damage is not None:
                st["fast"] = damage
            io = FakeIO([facts_], after_card=(i % 2 == 0))
            aw.step(io, st, 1000.0 + 15 * i, recheck_wait=0, poll=0, fast=fast)
            lines = [l for l in io.lines if " FAST " not in l and "fast path error ignored" not in l]
            out.append((io.restarts, lines, st["first_seen"], json.dumps(st["actions"]), st["capped"]))
        return out

    def test_s3_a_broken_fast_path_never_stops_the_restart(self):
        seq = [NO_CARD] * 14 + [USABLE, NO_CARD, NO_CARD, NO_CARD]
        old = self._play(seq, None)
        self.assertTrue(any(r for r, *_ in old))
        self.assertEqual(self._play(seq, RaisingFast()), old)
        for damage in (None, "x", [], {"conn": "x", "attempts": 5, "seen_no": "a"}):
            with self.subTest(damage=damage):
                self.assertEqual(self._play(seq, FakeFast(on=False), damage=damage), old)
                self.assertEqual(self._play(seq, FakeFast(), damage=damage), old)

    def test_s4_slow_reads_cannot_stretch_the_budgets(self):
        fast = FakeFast()
        io = SlowIO([NO_CARD, NO_CARD, TEL, USABLE], fast, cost=12.0)        # 12 s per read
        st = aw.fresh_state("b")
        aw.step(io, st, 1000.0, recheck_wait=0, poll=0, fast=fast)
        self.assertEqual(fast.requests, [fr.HFP_AG])                         # telephony seen after 8 s: no media
        self.assertFalse(any("FAST OK" in l for l in io.lines), io.lines)
        fast = FakeFast()
        io = SlowIO([NO_CARD, NO_CARD, TEL, TEL, TEL, USABLE], fast, cost=5.5)    # usable at the read ending at 25 s
        st = aw.fresh_state("b")
        aw.step(io, st, 1000.0, recheck_wait=0, poll=0, fast=fast)
        self.assertFalse(any("FAST OK" in l for l in io.lines), io.lines)    # usable only after 20 s: not counted
        self.assertTrue(any("FAST FAILED" in l for l in io.lines))
        self.assertLessEqual(fast.t, fr.WORST_CASE_S)

    def test_s5_a_flapping_phone_is_capped_and_gets_restarts_again(self):
        fast, st, requests, restarts, t = FakeFast(), aw.fresh_state("b"), [], [], 1000.0
        for flap in range(6):                                                # fast OK, then the card is lost 30 s later
            for seq in ([NO_CARD, NO_CARD, NO_CARD, TEL, USABLE], [USABLE]):
                io, st = go(seq, fast, st, now=t)
                restarts += io.restarts
                t += 15
        self.assertEqual(len(fast.requests), 2 * fr.CAP_FAILS)               # three recoveries, then no more
        self.assertEqual(fast.trial["fast_dropped_soon"], fr.CAP_FAILS)
        for i in range(3):                                                   # and the restart does the repair
            io, st = go([NO_CARD], fast, st, now=t + 15 * i)
            restarts += io.restarts
        self.assertEqual(restarts, [aw.WP_ONLY])
        self.assertEqual(len(fast.requests), 2 * fr.CAP_FAILS)

    def test_s5_failed_attempts_count_toward_the_cap_and_it_lifts_after_an_hour(self):
        fast, st, t = FakeFast(), aw.fresh_state("b"), 1000.0
        for i in range(5):
            io, st = go([NO_CARD, NO_CARD, TEL], fast, st, now=t)            # fails
            go([f(connected=False)], fast, st, now=t + 15)                   # a new episode
            t += 30
        self.assertEqual(fast.requests.count(fr.HFP_AG), fr.CAP_FAILS)
        self.assertEqual(sum("FAST CAPPED" in l for l in io.lines), 0)       # said once, earlier
        io, st = go([NO_CARD, NO_CARD, NO_CARD, TEL, USABLE], fast, st, now=t + fr.CAP_WINDOW_S)
        self.assertEqual(fast.requests.count(fr.HFP_AG), fr.CAP_FAILS + 1)

    def test_s6_only_a_plain_error_word_is_logged(self):
        for word, out in (("ok", "ok"), ("br-connection-busy", "br-connection-busy"),
                          ("dev_AA_BB_CC_DD_EE_FF", "error"), ("/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "error"),
                          ("aabbccddeeff", "error"), ("aa-bb-cc-dd-ee-ff", "error"), ("AABBCCDDEEFF", "error"),
                          ("+12025550100", "error"), ("", "error"), ("x" * 60, "error"), (None, "error")):
            self.assertEqual(fr.reply_word(word), out, word)
        fast = FakeFast(replies={fr.HFP_AG: "dev_AA_BB_CC_DD_EE_FF", fr.A2DP_SOURCE: "AABBCCDDEEFF"})
        io, st = go([NO_CARD, NO_CARD, TEL, USABLE], fast)
        for l in io.lines:
            self.assertNotIn("AA", l.replace("FAST", "").replace("WAITING", ""))

    def test_d1_the_no_audio_problem_is_shown_with_the_no_card_problem_not_instead_of_it(self):
        fast, st = self._fast_ok()
        go([f(**self.BAD)], fast, st, now=1100.0)
        st["first_seen"] = 1100.0                                            # and the card is missing again
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watch.json"
            aw.save(p, st, 1160.0)
            problem = aw.summary(p, 1161.0)["problem"]
            self.assertIn("connected without an audio card for 61 s", problem)
            self.assertTrue(problem.endswith("; " + fr.NO_AUDIO_PROBLEM))
            st["capped"] = True
            aw.save(p, st, 1160.0)
            self.assertIn("stopped acting", aw.summary(p, 1161.0)["problem"])
            self.assertIn(fr.NO_AUDIO_PROBLEM, aw.summary(p, 1161.0)["problem"])

    def test_the_strike_is_one_line_at_warning_priority(self):
        fast, st = self._fast_ok()
        io, st = go([f(**self.BAD)], fast, st, now=1100.0)
        lines = [l for l in io.lines if "CALL_NO_AUDIO" in l or "fast path is off" in l]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("<4>sparephone-audio-watch: WARNING CALL_NO_AUDIO"))
        self.assertIn("the fast path is off until the service restarts", lines[0])


class TestLive(unittest.TestCase):
    ADDR = "AA:BB:CC:DD:EE:FF"
    OBJS = {"data": [{f"/org/bluez/hci0/dev_{ADDR.replace(':', '_')}": {"org.bluez.Device1": {
        "Name": {"data": "TestPhone"}, "Paired": {"data": True}, "Connected": {"data": True}}}}]}

    def _run(self, rc, err=""):
        calls = []

        def fake(cmd, **kw):
            calls.append((cmd, kw))
            if "GetManagedObjects" in cmd:
                return mock.Mock(returncode=0, stdout=json.dumps(self.OBJS), stderr="")
            return mock.Mock(returncode=rc, stdout="", stderr=err)
        with mock.patch("sparephone.fast_reconnect.subprocess.run", side_effect=fake):
            return fr.LiveFast(Path("/nonexistent/t.json")).connect_profile(fr.HFP_AG), calls

    def test_the_reply_word_and_the_timeout(self):
        from fakes import configured_phone_name
        with configured_phone_name("TestPhone"):
            word, calls = self._run(0)
            self.assertEqual(word, "ok")
            self.assertEqual(calls[-1][0][-4:], ["org.bluez.Device1", "ConnectProfile", "s", fr.HFP_AG])
            self.assertTrue(all(kw.get("timeout") for _, kw in calls))
            word, _ = self._run(1, "Call failed: br-connection-busy\n")
            self.assertEqual(word, "br-connection-busy")
            word, _ = self._run(1, f"Call failed: something about {self.ADDR}\n")
            self.assertNotIn(":", word)                                          # nothing address-shaped survives
            self.assertNotIn("EE", word.upper().replace("FF", ""))

    def test_no_phone_raises_and_is_reported_as_raised(self):
        objs = {"data": [{}]}
        with mock.patch("sparephone.fast_reconnect.subprocess.run",
                        return_value=mock.Mock(returncode=0, stdout=json.dumps(objs), stderr="")):
            with self.assertRaises(LookupError):
                fr.LiveFast(Path("/nonexistent/t.json")).connect_profile(fr.HFP_AG)

    def test_no_line_carries_an_address(self):
        fast = FakeFast(replies={fr.A2DP_SOURCE: "br-connection-busy"})
        io, st = go([NO_CARD, NO_CARD, TEL, USABLE], fast)
        import re
        for l in io.lines:
            self.assertIsNone(re.search(r"([0-9A-Fa-f]{2}[:_]){5}[0-9A-Fa-f]{2}", l), l)

    def test_the_numbers_are_in_the_status_summary(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "watch.json"
            aw.save(p, aw.fresh_state("b"), 100.0)
            self.assertIn("fast recoveries: 0", aw.summary(p, 101.0)["fast_numbers"])
            t = fr.fresh_trial(0)
            t["fast_s"] = [2.5, 3.7]
            fr.LiveFast(Path(d) / "trial.json").trial_write(t)
            self.assertIn("fast recoveries: 2", aw.summary(p, 101.0)["fast_numbers"])
            (Path(d) / "trial.json").write_text("not json")
            self.assertIn("fast recoveries: 0", aw.summary(p, 101.0)["fast_numbers"])   # never raises

    def test_the_numbers_command_is_read_only(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("sparephone.paths.state_dir", return_value=Path(d)), \
                mock.patch("builtins.print") as pr:
            self.assertEqual(aw.main(["--numbers"]), 0)
            self.assertIn("fast recoveries: 0", pr.call_args[0][0])
            self.assertEqual(list(Path(d).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
