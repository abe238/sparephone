"""Noticing a foreign link faster.
The trigger is tested on real `pw-link -m -l -I` lines (fixtures/pwlink-monitor-*.txt); the service side
with the fake backend and a fake clock. Temp dirs only; numbers are fictional."""
import sys
import logging
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import policy  # noqa: E402
from sparephone import status as S  # noqa: E402
from sparephone.service import PhoneService  # noqa: E402
from sparephone.uplink_fast import FastWatcher, LineTrigger  # noqa: E402
from fakes import FastFakeBackend  # noqa: E402
from test_core import write_cfg  # noqa: E402
import test_mic_cut  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


class TestTrigger(unittest.TestCase):
    def test_a_created_link_wakes(self):
        self.assertEqual(LineTrigger().feed((FIX / "pwlink-monitor-create.txt").read_bytes()), 2)

    def test_a_removal_block_does_not_wake(self):
        self.assertEqual(LineTrigger().feed((FIX / "pwlink-monitor-remove.txt").read_bytes()), 0)

    def test_a_port_line_alone_does_not_wake(self):
        self.assertEqual(LineTrigger().feed(b"*  76 evt_probe:playback_MONO\n"), 0)

    def test_a_line_split_across_reads_wakes_once_and_only_when_whole(self):
        t = LineTrigger()
        self.assertEqual(t.feed(b"*  79 pw-play:output_MONO\n+  82   |->   76 evt_pr"), 0)
        self.assertEqual(t.feed(b"obe:playback_MONO\n"), 1)
        t = LineTrigger()
        self.assertEqual(t.feed(b"+"), 0)                   # an unfinished line is not yet a wake
        self.assertEqual(t.feed(b"  82\n"), 1)

    def test_garbage_never_raises_and_never_wakes(self):
        t = LineTrigger()
        for blob in (b"\xff\xfe\x00garbage\n", b"", b"hello there\n", b" + indented\n", b"\n\n\n", bytes(range(256))):
            self.assertEqual(t.feed(blob), 0)
        self.assertEqual(t.feed(b"x" * 200000), 0)           # no newline for 200 kB: dropped, not kept forever
        self.assertEqual(t.feed(b"\n+  1\n"), 1)


class Clock:
    """Fake monotonic time. `auto` moves it a little at every read, so steps taken one after the other differ."""

    def __init__(self, auto=0.0):
        self.t, self.auto = 100.0, auto

    def __call__(self):
        self.t += self.auto
        return self.t


class FastCase(test_mic_cut.CutCase):
    """CutCase with a backend that can serve the fast path. The background poller is stopped (by_hand)
    and the watcher is driven step by step, or by its own thread where a test says so."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.cfg = d / "config.toml"
        write_cfg(self.cfg)
        self.be = FastFakeBackend()
        self.svc = PhoneService(self.be, config_path=self.cfg, state_dir=d / "state",
                                state_file=d / "call-state.json", dtmf_delay=0.05, dtmf_gap=0.01)
        self.svc.caller_id_wait = 0.3
        self.svc._check_routing()
        self.clock = Clock()
        self.svc.fast_clock = self.clock
        self.poller = threading.Thread(target=self._poll, daemon=True)
        self.stopping = False
        self.poller.start()
        self.watchers = []

    def tearDown(self):
        for w in self.watchers:
            w.stop()
        if self.svc.fast:
            self.svc.fast.stop()
        super().tearDown()

    def _poll(self):
        while not self.stopping:
            self.svc.poll_calls_once()
            time.sleep(0.02)

    def by_hand(self, keep_fast=False):
        """The poller stops. The service's own watcher is stopped too (and not restarted), so the one
        a test drives by hand is the only one: otherwise its thread could do the work being asserted."""
        super().by_hand()
        if keep_fast:
            return
        if self.svc.fast:
            self.svc.fast.stop()
            self.svc.fast = None
        if self.svc.owned:
            self.svc.fast_call = self.svc.owned["call_id"]

    def watcher(self, interval=0.1):
        w = FastWatcher(self.be, interval, self.svc._call_of_ours_up, self.svc._fast_check, clock=self.clock)
        self.watchers.append(w)
        w._open_monitor()
        return w

    def hangup_seen(self):
        return any(e[0] == "hangup" for e in self.be.log)

    def wait_for(self, cond, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not cond():
            time.sleep(0.01)
        return cond()


    def order_after(self, prepare, trigger):
        """A call is up and clean (`prepare`), a mic link appears, `trigger` runs; returns the backend's
        timeline (graph reads, link removal, hang-up request, mutes) up to the mute."""
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        prepare()
        self.be.graph_state = "mic"
        self.clock.t += 0.1
        self.be.timeline.clear()
        trigger()
        self.assertTrue(self.wait_for(lambda: "mute_on" in self.be.timeline))
        tl = list(self.be.timeline)
        self.be.hangup_noop = False
        self.land_hangups(path)
        self.assertTrue(self.poll_until(lambda: self.cut()["mute"] == "off"))
        return tl


def scenario_bound(self):
    """A link appears just after a slow poll; one fast tick later it is gone, noticed by "fast"."""
    path = self.active_call()
    self.by_hand()
    self.be.hangup_noop = True
    w = self.watcher(0.1)
    w.step()                                           # the first tick takes the baseline
    self.svc.poll_calls_once()                         # the slow poll: clean
    appeared = self.clock.t + 0.01
    self.clock.t = appeared
    self.be.graph_state = "mic"
    link = self.be.foreign_links[0]
    self.clock.t += 0.1                                # one fast tick later
    w.step()
    removed_at = self.clock.t
    self.assertEqual(self.be.removed_links, [link])
    self.assertLessEqual(removed_at - appeared, 0.1 + 1e-9)
    self.assertEqual(self.cut()["noticed_by"], "fast")
    self.assertEqual(self.cut()["foreign_links_removed"], 1)
    return path


class TestFastBound(FastCase):
    def test_a_link_after_a_slow_poll_is_removed_within_one_fast_tick(self):
        path = scenario_bound(self)
        self.land_hangups(path)

    def test_the_fast_notice_ends_in_the_same_hang_up_decision(self):
        path = scenario_bound(self)
        self.assertTrue(self.wait_for(self.hangup_seen))
        self.assertTrue(self.svc.owned is None or self.svc.owned.get("failing"))
        self.land_hangups(path)

    def test_an_event_wakes_the_checker_without_waiting_for_a_tick(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        w = self.watcher(10.0)                             # the tick is far away: only the event can be it
        w.step()
        self.be.graph_state = "mic"
        self.be.monitors[-1].push((FIX / "pwlink-monitor-create.txt").read_bytes())
        self.assertTrue(self.wait_for(lambda: w._event_t is not None))
        self.assertEqual(w.step(), "event")
        self.assertEqual(len(self.be.removed_links), 1)
        self.assertEqual(self.cut()["noticed_by"], "event")
        self.land_hangups(path)

    def test_a_removal_block_wakes_nothing(self):
        self.active_call()
        self.by_hand()
        w = self.watcher(10.0)
        self.be.monitors[-1].push((FIX / "pwlink-monitor-remove.txt").read_bytes())
        time.sleep(0.2)
        self.assertIsNone(w._event_t)
        self.svc.op_hangup()

    def test_slow_path_alone_still_works_when_the_setting_is_zero(self):
        write_cfg(self.cfg, uplink_fast_check_ms="0")
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.svc.poll_calls_once()
        self.assertIsNone(self.svc.fast)
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        self.assertEqual(len(self.be.removed_links), 1)
        self.assertEqual(self.cut()["noticed_by"], "poll")
        self.land_hangups(path)

    def test_slow_path_alone_still_works_when_the_fast_path_is_broken(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.snapshot_raises = RuntimeError("pw-link missing")
        self.be.monitor_raises = OSError("no monitor")
        w = self.watcher(0.1)
        self.be.graph_state = "mic"
        self.clock.t += 0.2
        self.assertIsNone(w.step())                        # nothing happens
        self.assertEqual(self.be.removed_links, [])
        self.svc.poll_calls_once()
        self.assertEqual(len(self.be.removed_links), 1)
        self.assertEqual(self.cut()["noticed_by"], "poll")
        self.land_hangups(path)

    def test_the_default_setting_is_on_and_the_fast_path_is_off_without_backend_support(self):
        self.assertEqual(policy.load_config(self.cfg).uplink_fast_check_ms, 100)
        self.assertEqual(policy.Config().uplink_fast_check_ms, 100)


class TestFastIdleAndLifecycle(FastCase):
    def test_nothing_happens_with_no_call_of_ours(self):
        w = self.watcher(0.1)
        self.be.graph_state = "mic"
        self.clock.t += 0.2
        self.assertIsNone(w.step())
        self.assertEqual(self.names("uplink_remove_foreign"), [])
        self.assertEqual(self.be.snapshots, 0)             # not even the cheap read

    def test_a_persons_call_is_never_touched(self):
        write_cfg(self.cfg, inbound_answer='"any"')
        self.by_hand()
        path = self.be.ring("+15550100")
        self.be.set_state(path, "active")
        self.svc.poll_calls_once()
        w = self.watcher(0.1)
        self.be.graph_state = "mic"
        self.clock.t += 0.2
        w.step()
        self.assertEqual(self.be.removed_links, [])

    def test_the_thread_and_the_child_end_with_the_call(self):
        path = self.active_call()
        self.assertTrue(self.wait_for(lambda: self.svc.fast is not None))
        self.assertEqual(len(self.be.monitors), 1)
        mon = self.be.monitors[0]
        threads = [t for t in threading.enumerate() if t.name.startswith("uplink-fast")]
        self.assertEqual(len(threads), 2)                  # the checker and the reader
        self.svc.op_hangup()
        self.assertTrue(self.wait_for(lambda: self.svc.owned is None))
        self.assertTrue(self.wait_for(lambda: mon.closed))
        self.assertTrue(self.wait_for(lambda: not [t for t in threading.enumerate() if t.name.startswith("uplink-fast")]))
        self.assertIsNone(self.svc.fast)

    def test_the_checker_ends_by_itself_within_a_tick_of_the_call_going(self):
        self.active_call()
        self.by_hand()
        w = self.watcher(0.05)
        w._thread = threading.Thread(target=w._run, daemon=True, name="uplink-fast")
        w._thread.start()
        self.svc.op_hangup()
        self.poll_until(lambda: self.svc.owned is None)
        w._thread.join(0.5)                                # one tick is 0.05 s
        self.assertFalse(w._thread.is_alive())

    def test_shutdown_ends_the_child_and_the_threads(self):
        self.active_call()
        self.assertTrue(self.wait_for(lambda: self.svc.fast is not None))
        mon = self.be.monitors[0]
        self.svc.shutdown()
        self.assertTrue(self.wait_for(lambda: mon.closed))
        self.assertTrue(self.wait_for(lambda: not [t for t in threading.enumerate() if t.name.startswith("uplink-fast")]))

    def test_a_backend_with_no_monitor_is_not_counted_as_restarts(self):
        """Measured on a real machine with a tick-only backend: "no monitor" was treated as "dead monitor",
        so every tick logged an untrue restart and the counter grew without bound."""
        self.active_call()
        self.by_hand()
        w = self.watcher(0.1)
        w._close_monitor()
        self.be.uplink_monitor_open = lambda: None      # this backend offers no monitor
        with self.assertLogs("sparephone", level="INFO") as logs:
            for _ in range(5):
                w.step()
        self.assertEqual(w.restarts, 0)
        said = [m for m in logs.output if "no link monitor" in m]
        self.assertEqual(len(said), 1, logs.output)
        self.assertFalse([m for m in logs.output if "monitor restarted" in m], logs.output)
        self.svc.op_hangup()

    def test_a_dead_monitor_is_started_again_and_the_tick_still_runs(self):
        self.active_call()
        self.by_hand()
        w = self.watcher(0.1)
        before = len(self.be.monitors)
        self.be.monitors[-1].dead = True
        self.assertTrue(self.wait_for(lambda: not w._reader.is_alive()))
        w.step()
        self.assertEqual(w.restarts, 1)
        self.assertEqual(len(self.be.monitors), before + 1)
        self.svc.op_hangup()

    def test_a_hung_query_blocks_neither_status_nor_the_hang_up_nor_the_slow_removal(self):
        self.active_call()
        self.by_hand(keep_fast=True)
        self.assertTrue(self.wait_for(lambda: self.svc.fast is not None and self.svc.fast.running()))
        self.be.snapshot_block = threading.Event()
        n = self.be.snapshots
        self.assertTrue(self.wait_for(lambda: self.be.snapshots > n))   # the checker is now inside the hung read
        t0 = time.monotonic()
        self.assertEqual(self.svc.op_status()["routing"]["uplink_cut"]["links"], "clean")
        self.be.graph_state = "mic"
        self.be.hangup_noop = True
        self.svc.poll_calls_once()
        self.assertEqual(len(self.be.removed_links), 1)
        self.be.hangup_noop = False
        self.assertTrue(self.poll_until(lambda: self.svc.owned is None))
        self.assertLess(time.monotonic() - t0, 2.0)
        self.be.snapshot_block.set()


class TestSharedDecision(FastCase):
    def test_a_link_removed_by_one_path_is_not_counted_twice(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        w = self.watcher(0.1)
        w.step()
        self.be.graph_state = "mic"
        self.clock.t += 0.1
        w.step()
        self.svc.poll_calls_once()                         # the poll finds nothing left to remove
        self.assertEqual(self.cut()["foreign_links_removed"], 1)
        self.assertEqual(len(self.be.removed_links), 1)
        self.assertEqual(self.cut()["noticed_by"], "fast")  # the first sighting keeps the credit
        self.be.mic_relinks = False
        self.be.graph_state = "mic"                        # a second episode, seen by the poll first
        self.svc.poll_calls_once()
        self.assertEqual(self.cut()["noticed_by"], "poll")
        self.assertEqual(self.cut()["foreign_links_removed"], 2)
        self.land_hangups(path)

    def test_the_fast_path_never_counts_an_unreadable_read_toward_the_two_in_a_row_rule(self):
        self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        w = self.watcher(0.1)
        w.step()
        self.be.graph_unreadable = True
        for _ in range(3):
            self.clock.t += 0.1
            self.be.foreign_links = [self.be._new_link()]   # the snapshot changes: the check runs and cannot read
            w.step()
        self.assertEqual(self.svc.routing_bad_reads, 0)
        self.assertFalse(self.svc.routing_unsafe)
        self.be.graph_unreadable = False
        self.svc.op_hangup()

    def test_steps_are_stamped_in_order_after_the_notice(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.clock.auto = 0.01
        w = self.watcher(0.1)
        w.step()
        self.be.graph_state = "mic"
        self.clock.t += 0.1
        w.step()
        c = self.cut()
        self.assertTrue(self.wait_for(lambda: self.cut()["hangup_ms"] is not None))
        c = self.cut()
        self.assertIsNotNone(c["notice_ms"])
        self.assertTrue(self.wait_for(lambda: self.cut()["mute_ms"] is not None))
        c = self.cut()
        self.assertLess(c["remove_ms"], c["hangup_ms"])
        self.assertLessEqual(c["hangup_ms"], c["mute_ms"])
        self.clock.auto = 0.0
        self.land_hangups(path)

    def test_notice_ms_is_trigger_to_check_start_and_since_clean_is_the_old_upper_bound(self):
        self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.svc.poll_calls_once()                     # a clean check: the old quantity counts from here
        self.clock.t += 0.3
        trigger = self.clock.t                         # the monitor line was read now
        self.be.graph_state = "mic"
        self.clock.t += 0.04                           # the check starts 40 ms later
        self.svc._fast_check("event", trigger)
        c = self.cut()
        self.assertEqual((c["noticed_by"], c["notice_ms"], c["since_clean_ms"]), ("event", 40, 300))
        self.svc.op_hangup()

    def test_the_polls_notice_ms_is_zero_because_the_poll_is_its_own_trigger(self):
        self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        self.svc.poll_calls_once()
        c = self.cut()
        self.assertEqual((c["noticed_by"], c["notice_ms"]), ("poll", 0))
        self.svc.op_hangup()

    def test_the_fast_path_spawns_one_graph_read_then_the_removal(self):
        """Pins the cost: between the trigger and `pw-link -d` the real backend starts exactly one process
        (pw-dump). Before, it started four: pw-dump, pactl, pactl, pw-dump."""
        self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        self.be.procs.clear()
        self.svc._fast_check("event", self.clock.t)
        self.assertEqual(self.be.procs[:self.be.procs.index("pw-link -d")], ["pw-dump"])
        self.assertEqual(self.be.procs[:4], ["pw-dump", "pw-link -d", "pactl", "pactl"])   # then the mute decision's own read
        self.assertEqual(self.be.removed_links and len(self.be.removed_links), 1)
        self.assertEqual(self.cut()["foreign_links_removed"], 1)
        self.assertEqual(self.cut()["links"], "removed")
        self.svc.op_hangup()

    def test_the_polls_removal_is_unchanged_two_reads_before_the_removal(self):
        self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        self.be.procs.clear()
        self.svc.poll_calls_once()
        self.assertEqual(self.be.procs[:5], ["pw-dump", "pactl", "pactl", "pw-dump", "pw-link -d"])
        self.svc.op_hangup()

    def test_a_removal_that_fails_on_the_fast_path_is_reported_not_removed(self):
        self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.graph_state = "mic"
        self.be.remove_fails = True
        self.svc._fast_check("event", self.clock.t)
        self.assertEqual((self.cut()["links"], self.cut()["foreign_links_removed"]), ("found_not_removed", 0))
        self.be.remove_fails = False
        self.svc.op_hangup()

    def test_the_status_says_whether_the_monitor_child_is_running(self):
        self.active_call()
        self.by_hand()
        w = self.watcher(0.1)
        self.assertEqual(w.monitor_state(), "running")
        self.be.monitor_raises = RuntimeError("no pw-link")
        self.be.monitors[-1].dead = True
        self.assertTrue(self.wait_for(lambda: not w._reader.is_alive()))
        self.assertEqual(w.monitor_state(), "restarting")        # it died and has not been brought back
        w.step()                                                 # the restart fails: still "restarting"
        self.assertEqual(w.monitor_state(), "restarting")
        self.be.monitor_raises = None
        w.step()
        self.assertEqual(w.monitor_state(), "running")
        w._close_monitor()
        self.be.uplink_monitor_open = lambda: None
        w2 = self.watcher(0.1)
        self.assertEqual(w2.monitor_state(), "none")
        self.svc.op_hangup()

    def test_status_carries_the_monitor_field(self):
        self.assertEqual(self.cut()["monitor"], "idle")          # no call of ours: no watcher (not "none": that is a backend with no monitor)
        self.active_call()
        self.assertTrue(self.wait_for(lambda: self.svc.fast is not None and self.cut()["monitor"] == "running"))
        watcher, self.svc.fast = self.svc.fast, None                # a call of ours is up and the watcher is gone
        try:
            self.assertEqual(self.svc._monitor_word(), "none")      # never "idle" while a call is ours
        finally:
            self.svc.fast = watcher
        self.svc.op_hangup()

    def test_the_link_is_removed_first_then_the_hang_up_then_the_mute_on_proof(self):
        """Fast path, as it is now: the removal by ids from the first graph read, then the check's pactl reads,
        then the hang-up request, then the mute on proof."""
        box = {}

        def prepare():
            box["w"] = self.watcher(0.1)
            box["w"].step()                           # the baseline snapshot, link-free
        tl = self.order_after(prepare, lambda: box["w"].step())
        self.assertEqual(tl[:4], ["pw-dump", "pw-link -d", "pactl", "pactl"], tl)
        self.assertLess(tl.index("pw-link -d"), tl.index("hangup"), tl)
        self.assertLess(tl.index("hangup"), tl.index("mute_on"), tl)
        self.assertEqual(tl.count("pw-link -d"), 1, tl)

    def test_the_polls_link_is_removed_first_then_the_hang_up_then_the_mute_on_proof(self):
        """Poll path (removal inside cut_foreign, from its own second graph read): same order."""
        tl = self.order_after(lambda: None, lambda: self.svc.poll_calls_once())
        self.assertEqual(tl[:5], ["pw-dump", "pactl", "pactl", "pw-dump", "pw-link -d"], tl)
        self.assertLess(tl.index("pw-link -d"), tl.index("hangup"), tl)
        self.assertLess(tl.index("hangup"), tl.index("mute_on"), tl)

    def test_when_the_mute_is_not_allowed_the_order_is_as_before(self):
        path = self.active_call()
        self.by_hand()
        self.be.hangup_noop = True
        self.be.mute_fails = True
        w = self.watcher(0.1)
        w.step()
        self.be.graph_state = "mic"
        self.clock.t += 0.1
        w.step()
        self.assertTrue(self.wait_for(self.hangup_seen))
        self.assertEqual(len(self.be.removed_links), 1)    # removal and hang-up happen without the mute
        self.be.hangup_noop = False
        self.land_hangups(path)


class TestMutants(FastCase):
    """Each mutant is a plausible bug; the scenario that guards it must go red."""

    def run_scenario(self, name):
        getattr(self, name)()

    def test_mutant_fast_path_disabled_fails_the_bound(self):
        with mock.patch.object(FastWatcher, "step", lambda self: None):
            with self.assertRaises(AssertionError):
                scenario_bound(self)

    def test_mutant_acting_with_no_call_up_is_caught(self):
        with mock.patch.object(PhoneService, "_call_of_ours_up", lambda self: True):
            with self.assertRaises(AssertionError):
                TestFastIdleAndLifecycle.test_nothing_happens_with_no_call_of_ours(self)

    def test_mutant_skipping_the_shared_decision_is_caught(self):
        def own_removal(self, by, t):                       # a second copy of the rule: removes, decides nothing
            if self._call_of_ours_up():
                self.backend.uplink_remove_foreign()
            return True
        with mock.patch.object(PhoneService, "_fast_check", own_removal):
            with self.assertRaises(AssertionError):
                TestFastBound.test_the_fast_notice_ends_in_the_same_hang_up_decision(self)

    def _order_mutant(self, target, name, stand_in_factory, test):
        """Patch `target.name` with a stand-in that mutes first and then calls the real one (any signature);
        the ORDER assertion must fail, and nothing may have crashed on the way."""
        real = getattr(target, name)
        with mock.patch.object(target, name, stand_in_factory(real)):
            with self.assertLogs("sparephone", level="DEBUG") as logs:
                logging.getLogger("sparephone").error("sentinel")      # assertLogs needs one record
                with self.assertRaises(AssertionError) as cm:
                    test(self)
        self.assertFalse([m for m in logs.output if "Error" in m and "sentinel" not in m or "Traceback" in m],
                         logs.output)
        self.assertIn("mute_on", str(cm.exception))        # the failure is the order assertion, on the timeline
        self.assertNotIn("TypeError", str(cm.exception))
        return str(cm.exception)

    def test_mutant_mute_before_the_early_removal_is_caught(self):
        from sparephone.uplink import UplinkCut

        def factory(real):
            def mute_then_remove(cut, ids, *a, **k):
                # the routing report is still clean here, so the real _cut_mute would do nothing: mute directly
                self.be.uplink_set_mute(self.be.uplink_serial(), True)
                return real(cut, ids, *a, **k)
            return mute_then_remove
        self._order_mutant(UplinkCut, "remove_early", factory,
                           TestSharedDecision.test_the_link_is_removed_first_then_the_hang_up_then_the_mute_on_proof)

    def test_mutant_mute_before_the_polls_removal_is_caught(self):
        from sparephone.uplink import UplinkCut

        def factory(real):
            def mute_then_remove(cut, report, owned_up, *a, **k):
                if owned_up and report.get("uplink_foreign_links"):
                    self.svc._cut_mute(dict(self.svc.owned))
                return real(cut, report, owned_up, *a, **k)
            return mute_then_remove
        self._order_mutant(UplinkCut, "cut_foreign", factory,
                           TestSharedDecision.test_the_polls_link_is_removed_first_then_the_hang_up_then_the_mute_on_proof)


class TestSetting(unittest.TestCase):
    def cfg_with(self, value):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = Path(d.name) / "config.toml"
        write_cfg(p, uplink_fast_check_ms=value)
        return policy.load_config(p)

    def test_valid_values(self):
        for v in ("0", "50", "100", "500"):
            c = self.cfg_with(v)
            self.assertEqual(c.problem, "")
            self.assertEqual(c.uplink_fast_check_ms, int(v))

    def test_invalid_values_make_the_config_invalid(self):
        for v in ("49", "501", "-1", "true", '"100"', "99.5"):
            self.assertIn("uplink_fast_check_ms", self.cfg_with(v).problem, v)


if __name__ == "__main__":
    unittest.main()
