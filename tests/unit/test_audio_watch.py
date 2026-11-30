"""audio_watch: the timer WORKAROUND that brings the phone's card back after
WirePlumber loses it (every phone reconnect on 0.5.18). Every rule the peer
read asked for has a test here: confirm over two runs, recheck before
acting, wireplumber first then the full restart, the rate limit, the cap,
quiet when healthy, and the status summary."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import audio_watch as aw  # noqa: E402
from test_boot_audio import facts, status  # noqa: E402

NO_CARD = facts()
HEALTHY = facts(status=status(card=True, telephony=True), calls=0)


class FakeIO:
    def __init__(self, seq, after_card=True):
        self.seq = list(seq)
        self.checkpoints = []
        self.restarts = []
        self.lines = []
        self.saved = 0
        self.after_card = after_card

    def gather(self):
        return self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]

    def restart(self, services):
        self.restarts.append(list(services))

    def save_logs(self):
        self.saved += 1

    def status_after(self):
        v = self.after_card.pop(0) if isinstance(self.after_card, list) else self.after_card
        return status(card=v, telephony=True)

    def checkpoint(self, state):
        self.checkpoints.append(json.loads(json.dumps(state)))

    def log(self, line):
        self.lines.append(line)


def run(io, state, now, recheck_wait=0):
    return aw.step(io, state, now, recheck_wait=recheck_wait, poll=0)


class TestStep(unittest.TestCase):
    def setUp(self):
        self.st = aw.fresh_state("boot1")

    def test_quiet_when_healthy(self):
        io = FakeIO([HEALTHY])
        for t in range(0, 300, 30):
            run(io, self.st, t)
        self.assertEqual(len(io.lines), 1)                 # one line on the first state, then silence
        self.assertEqual(io.restarts, [])

    def test_acts_only_when_seen_on_two_runs_confirm_apart(self):
        io = FakeIO([NO_CARD])
        run(io, self.st, 0)
        self.assertEqual(io.restarts, [])
        self.assertTrue(io.lines[-1].startswith(aw.TAG + " WAITING"))
        run(io, self.st, aw.CONFIRM_S - 1)                  # not long enough yet
        self.assertEqual(io.restarts, [])
        run(io, self.st, aw.CONFIRM_S)
        self.assertEqual(io.restarts, [aw.WP_ONLY])        # wireplumber alone first
        self.assertEqual(io.saved, 1)
        self.assertTrue(io.lines[-1].startswith(aw.TAG + " RESULT card=True"))

    def test_a_card_in_between_resets_the_wait(self):
        io = FakeIO([NO_CARD, HEALTHY, NO_CARD])
        run(io, self.st, 0)
        run(io, self.st, 30)                                # healthy: first_seen cleared
        run(io, self.st, 60)                                # no card again: waits anew
        self.assertEqual(io.restarts, [])

    def test_recheck_immediately_before_acting(self):
        ring = facts(status=status(other_calls=[{"state": "incoming", "call_id": "in-1"}]))
        io = FakeIO([NO_CARD, NO_CARD, ring])               # the ring appears on the recheck
        run(io, self.st, 0)
        run(io, self.st, 30)
        self.assertEqual(io.restarts, [])
        self.assertIn("call_up", io.lines[-1])

    def test_every_decline_guard_applies(self):
        for f in (facts(status=None), facts(status=status(call={"call_id": "x"})),
                  facts(phone_connected=False), facts(status=status(telephony=True), calls=None)):
            st = aw.fresh_state("b")
            io = FakeIO([f])
            for t in (0, 30, 60, 90):
                run(io, st, t)
            self.assertEqual(io.restarts, [], f)

    def _until_action(self, io, t, n, limit=4000):
        """Run every 30 s from t until io has n restarts; return the time of the last."""
        while len(io.restarts) < n and t < limit:
            run(io, self.st, t)
            t += 30
        return t - 30

    def test_fallback_after_a_failed_wireplumber_restart_is_quick_but_not_sooner_than_60_s(self):
        io = FakeIO([NO_CARD], after_card=False)
        t1 = self._until_action(io, 0, 1)
        self.assertEqual(io.restarts, [aw.WP_ONLY])
        t2 = self._until_action(io, t1 + 30, 2)
        self.assertEqual(io.restarts[-1], aw.FULL)          # the fallback: the full restart
        self.assertGreaterEqual(t2 - t1, aw.FALLBACK_AFTER_S)
        self.assertLessEqual(t2 - t1, 90)
        for t in range(t2 + 30, t2 + aw.GAP_AFTER_INCIDENT_S, 30):   # the long gap after the incident
            run(io, self.st, t)
        self.assertEqual(len(io.restarts), 2)
        self.assertEqual(sum("RATE_LIMITED" in l for l in io.lines), 1)

    def test_the_long_gap_applies_after_a_fallback_that_worked(self):
        io = FakeIO([NO_CARD], after_card=False)
        t1 = self._until_action(io, 0, 1)
        io.after_card = True                                 # the fallback works
        t2 = self._until_action(io, t1 + 30, 2)
        self.assertEqual(io.restarts[-1], aw.FULL)
        for t in range(t2 + 30, t2 + aw.GAP_AFTER_INCIDENT_S, 30):
            run(io, self.st, t)
        self.assertEqual(len(io.restarts), 2)

    def test_short_gap_after_a_successful_action(self):
        """A phone dropping twice in ten minutes must not lose calls for ten minutes."""
        io = FakeIO([NO_CARD], after_card=True)
        t1 = self._until_action(io, 0, 1)
        for t in range(t1 + 30, t1 + aw.GAP_AFTER_OK_S, 30):          # inside the short gap
            run(io, self.st, t)
        self.assertEqual(len(io.restarts), 1)
        t2 = self._until_action(io, t1 + aw.GAP_AFTER_OK_S, 2)
        self.assertLessEqual(t2 - t1, aw.GAP_AFTER_OK_S + 60)
        self.assertEqual(io.restarts[-1], aw.WP_ONLY)       # a success: wireplumber alone again

    def test_cap_after_three_failures_in_an_hour_until_a_card_is_seen(self):
        io = FakeIO([NO_CARD], after_card=False)
        t = 0
        while len(io.restarts) < aw.CAP_FAILS and t < 4000:
            run(io, self.st, t)
            t += 30
        self.assertEqual(len(io.restarts), aw.CAP_FAILS)
        self.assertTrue(self.st["capped"])
        self.assertTrue(any("CAP REACHED" in l for l in io.lines))
        for _ in range(200):                                # never acts again while capped
            run(io, self.st, t)
            t += 30
        self.assertEqual(len(io.restarts), aw.CAP_FAILS)
        io.seq = [HEALTHY]
        run(io, self.st, t)
        self.assertFalse(self.st["capped"])
        self.assertTrue(any("cap cleared" in l for l in io.lines))

    def test_failed_save_or_restart_is_logged_never_silent(self):
        io = FakeIO([NO_CARD])

        def fail(*a):
            raise OSError("x")
        io.save_logs = fail
        io.restart = fail
        run(io, self.st, 0)
        run(io, self.st, 30)
        self.assertTrue(any("could not save the log (OSError)" in l for l in io.lines))
        self.assertTrue(any("RESTART FAILED (OSError)" in l for l in io.lines))
        self.assertTrue(any(l.startswith(aw.TAG + " RESULT") for l in io.lines))

    def test_the_log_is_saved_after_the_result_and_even_when_the_restart_fails(self):
        """Saving first delayed every repair by about 12 s (measured 2026-11-28). The journal keeps the
        lines from before the restart, so the save comes last, after the status has been cleared."""
        for restart_fails in (False, True):
            io = FakeIO([NO_CARD], after_card=not restart_fails)
            order = []

            def restart(services, order=order, fails=restart_fails):
                order.append("restart")
                if fails:
                    raise OSError("x")

            io.restart = restart
            io.save_logs = lambda order=order, io=io: order.append(("save", len(io.checkpoints)))
            st = aw.fresh_state("boot1")
            run(io, st, 0)
            run(io, st, 30)
            self.assertEqual(order, ["restart", ("save", 2)])       # both checkpoints written before the save
            self.assertIsNone(io.checkpoints[-1]["acting_since"])

    def test_waiting_and_fired_say_how_many_other_bluetooth_cards_exist(self):
        """Peer: the first drop while other Bluetooth audio is connected then proves
        the address match live, in the journal. A count only, never a name."""
        f = facts()
        f["status"]["link"]["other_bt_cards"] = 1
        io = FakeIO([f])
        run(io, self.st, 0)
        run(io, self.st, aw.CONFIRM_S)
        waiting = [l for l in io.lines if " WAITING " in l][0]
        fired = [l for l in io.lines if " FIRED " in l][0]
        self.assertTrue(waiting.endswith("(other bluetooth cards: 1)"), waiting)
        self.assertTrue(fired.endswith("(other bluetooth cards: 1)"), fired)

    def test_an_unknown_count_says_so(self):
        io = FakeIO([NO_CARD])                              # the fake status has no count
        run(io, self.st, 0)
        self.assertTrue(io.lines[-1].endswith("(other bluetooth cards: unknown)"), io.lines[-1])

    def test_no_line_carries_an_address(self):
        io = FakeIO([NO_CARD])
        run(io, self.st, 0)
        run(io, self.st, 30)
        for l in io.lines:
            self.assertNotRegex(l, r"([0-9A-F]{2}:){5}[0-9A-F]{2}")


    def test_a_card_seen_closes_a_failed_incident(self):
        """Peer nit: a failed wireplumber restart, then the card back by other
        means, then lost again later: wireplumber alone again, not the full."""
        io = FakeIO([NO_CARD], after_card=False)
        t1 = self._until_action(io, 0, 1)
        io.seq = [HEALTHY]
        run(io, self.st, t1 + 30)                           # the card is back by itself
        io.seq = [NO_CARD]
        io.after_card = True
        self._until_action(io, t1 + 60, 2)
        self.assertEqual(io.restarts[-1], aw.WP_ONLY)

    def test_state_is_written_before_and_after_acting(self):
        io = FakeIO([NO_CARD])
        run(io, self.st, 0)
        run(io, self.st, aw.CONFIRM_S)
        self.assertEqual(len(io.checkpoints), 2)
        self.assertIsNotNone(io.checkpoints[0]["acting_since"])     # before: status can say "repairing"
        self.assertIsNone(io.checkpoints[1]["acting_since"])        # after: cleared at once
        self.assertIsNone(io.checkpoints[1]["first_seen"])
        self.assertTrue(io.checkpoints[1]["actions"][-1]["ok"])

    def test_the_result_is_taken_as_soon_as_the_card_is_back(self):
        io = FakeIO([NO_CARD], after_card=[False, False, True, True])
        run(io, self.st, 0)
        run(io, self.st, aw.CONFIRM_S, recheck_wait=10)    # poll=0: no real waiting
        self.assertTrue(io.lines[-1].startswith(aw.TAG + " RESULT card=True"))
        self.assertEqual(io.after_card, [True])             # stopped polling once the card was there


    def _died_mid_action(self, services, t):
        """The state a run leaves when it is killed after its first checkpoint."""
        self.st["first_seen"] = t - aw.CONFIRM_S
        self.st["acting_since"] = t
        self.st["acting_services"] = list(services)

    def test_a_run_that_died_mid_action_is_recorded_and_status_clears(self):
        self._died_mid_action(aw.WP_ONLY, 100)
        io = FakeIO([HEALTHY])
        run(io, self.st, 130)
        self.assertIsNone(self.st["acting_since"])
        self.assertIn(aw.TAG + " previous run ended during a restart (wireplumber); counted as failed", io.lines)
        self.assertEqual(self.st["actions"][-1], {"t": 100, "ok": False, "services": aw.WP_ONLY, "closed": True})
        p = Path(tempfile.mkdtemp()) / "w.json"
        aw.save(p, self.st, 130)
        self.assertIsNone(aw.summary(p, 131)["problem"])

    def test_the_died_action_counts_for_the_gap_and_the_fallback_order(self):
        self._died_mid_action(aw.WP_ONLY, 100)
        io = FakeIO([NO_CARD])
        run(io, self.st, 110)                              # within FALLBACK_AFTER_S of the died action
        run(io, self.st, 140)
        self.assertEqual(io.restarts, [])                   # not at once
        t = self._until_action(io, 170, 1)
        self.assertGreaterEqual(t - 100, aw.FALLBACK_AFTER_S)
        self.assertEqual(io.restarts[-1], aw.FULL)          # the died WP-only restart counts as failed

    def test_the_died_action_counts_for_the_cap(self):
        self.st["actions"] = [{"t": 0, "ok": False, "services": aw.WP_ONLY},
                              {"t": 60, "ok": False, "services": aw.FULL}]
        self._died_mid_action(aw.WP_ONLY, 700)
        io = FakeIO([NO_CARD], after_card=False)
        run(io, self.st, 710)
        self.assertTrue(self.st["capped"])                  # three failures in the hour
        self.assertEqual(io.restarts, [])

    def test_the_acting_problem_names_the_services(self):
        p = Path(tempfile.mkdtemp()) / "w.json"
        self._died_mid_action(aw.FULL, 1000)
        aw.save(p, self.st, 1000)
        self.assertIn("pipewire pipewire-pulse wireplumber", aw.summary(p, 1001)["problem"])


class TestStateAndSummary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "watch.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_new_boot_resets_the_state(self):
        st = aw.fresh_state("boot1")
        st["capped"] = True
        aw.save(self.p, st, 100)
        self.assertTrue(aw.load(self.p, "boot1")["capped"])
        self.assertFalse(aw.load(self.p, "boot2")["capped"])

    def test_summary_problems(self):
        self.assertEqual(aw.summary(self.p, 0), {"installed": False, "problem": None})
        st = aw.fresh_state("b")
        aw.save(self.p, st, 1000)
        self.assertIsNone(aw.summary(self.p, 1010)["problem"])
        self.assertIsNone(aw.summary(self.p, 1000 + aw.WORST_CASE_S + 30)["problem"])  # a long acting run is not "stale"
        self.assertIn("has not run", aw.summary(self.p, 1000 + aw.STALE_S + 1)["problem"])
        st["first_seen"] = 1000
        aw.save(self.p, st, 1050)
        self.assertIn("without an audio card", aw.summary(self.p, 1060)["problem"])
        st["capped"] = True
        aw.save(self.p, st, 1070)
        self.assertIn("stopped acting", aw.summary(self.p, 1080)["problem"])
        self.assertEqual(oct(self.p.stat().st_mode & 0o777), "0o600")

    def test_summary_while_acting(self):
        st = aw.fresh_state("b")
        st["first_seen"] = 1000
        st["acting_since"] = 1040
        aw.save(self.p, st, 1040)
        self.assertIn("restarting", aw.summary(self.p, 1045)["problem"])

    def test_a_blind_watch_is_a_problem_after_a_while(self):
        """Peer read of b904cd9: with the address or pactl unreadable the watch
        declines no_card_field every run; status must not look healthy."""
        io = FakeIO([facts(status=status(card=None))])
        st = aw.fresh_state("b")
        aw.step(io, st, 1000, recheck_wait=0, poll=0)
        aw.step(io, st, 1015, recheck_wait=0, poll=0)
        self.assertEqual(st["last_code"], "no_card_field")
        aw.save(self.p, st, 1015)
        self.assertIsNone(aw.summary(self.p, 1016)["problem"])           # a moment is fine
        aw.save(self.p, st, 1000 + aw.BLIND_S + 1)
        self.assertIn("cannot tell", aw.summary(self.p, 1000 + aw.BLIND_S + 2)["problem"])
        io.seq = [HEALTHY]
        aw.step(io, st, 1200, recheck_wait=0, poll=0)                   # sight again clears it
        aw.save(self.p, st, 1200)
        self.assertIsNone(aw.summary(self.p, 1201)["problem"])

    def test_a_hands_free_call_list_that_stays_unreadable_is_a_problem_too(self):
        """Re-verify of linux-audio G: the watch declines while the gateways cannot be read
        (another phone's call could be up). If that never clears it must not look healthy."""
        self.assertIn("gateways_unread", aw.BLIND_CODES)
        st = aw.fresh_state("b")
        st.update(last_code="gateways_unread", code_since=100.0)
        aw.save(self.p, st, 100.0 + aw.BLIND_S + 5)
        self.assertIn("cannot tell", aw.summary(self.p, 100.0 + aw.BLIND_S + 6)["problem"])

    def test_unreadable_status_for_long_is_a_problem_too(self):
        io = FakeIO([facts(status=None)])
        st = aw.fresh_state("b")
        aw.step(io, st, 0, recheck_wait=0, poll=0)
        aw.save(self.p, st, aw.BLIND_S + 5)
        self.assertIn("cannot tell", aw.summary(self.p, aw.BLIND_S + 6)["problem"])

    def test_summary_never_raises_on_garbage(self):
        self.p.write_text("{not json")
        self.assertFalse(aw.summary(self.p, 0)["installed"])


class TestUnit(unittest.TestCase):
    def test_two_runs_fit_inside_the_confirm_window(self):
        """CONFIRM_S must be reachable on the second run after the first no-card run."""
        timer = (Path(__file__).resolve().parents[2] / "systemd" / "sparephone-audio-watch.timer").read_text()
        every = int(next(l for l in timer.splitlines() if l.startswith("OnUnitInactiveSec=")).split("=")[1])
        self.assertEqual(every, 15)
        self.assertLessEqual(aw.CONFIRM_S, 2 * every)
        self.assertGreater(aw.CONFIRM_S, every)             # never acts on a single run

    def test_the_unit_timeout_covers_the_worst_case(self):
        unit = (Path(__file__).resolve().parents[2] / "systemd" / "sparephone-audio-watch.service").read_text()
        timeout = int(next(l for l in unit.splitlines() if l.startswith("TimeoutStartSec=")).split("=")[1])
        self.assertGreaterEqual(timeout, aw.WORST_CASE_S + 30)


if __name__ == "__main__":
    unittest.main()
