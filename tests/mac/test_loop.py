"""sparephone.macbt.loop: MacLoop.submit and the Job states, the heartbeat, the phase timer, the close deadline.
No Bumble, no USB. Timeouts are shortened through the constructor, never by patching."""
import asyncio
import threading
import time
import unittest

from sparephone.macbt import loop as L
from sparephone.service import CallsUnavailable


class Recorder:
    def __init__(self):
        self.lines, self.exits, self.latch_reasons, self.faults = [], [], [], []
        self.exited = threading.Event()

    def cp(self, text):
        self.lines.append(text)

    def exit_fn(self, code):
        self.exits.append(code)
        self.exited.set()

    def latch(self, reason):
        self.latch_reasons.append(reason)

    def fault(self, reason):
        self.faults.append(reason)


def make(rec, **kw):
    kw.setdefault("grace", 0.05)
    return L.MacLoop(rec.cp, rec.exit_fn, latch=rec.latch, on_usb_fault=rec.fault, **kw)


class SubmitTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()
        self.ml = make(self.rec)
        self.addCleanup(self.ml.stop, 2)

    def test_runs_on_a_thread_named_bumble_loop(self):
        async def who(job):
            return threading.current_thread().name
        self.assertEqual(self.ml.submit(who, timeout=1), "bumble-loop")

    def test_result_and_exception_pass_through(self):
        async def ok(job, x):
            return x + 1

        async def bad(job):
            raise ValueError("no")
        self.assertEqual(self.ml.submit(ok, 1, timeout=1), 2)
        with self.assertRaises(ValueError):
            self.ml.submit(bad, timeout=1)

    def test_a_timeout_error_raised_by_the_job_is_not_mistaken_for_expiry(self):
        async def own(job):
            raise TimeoutError("the job's own")
        with self.assertRaises(TimeoutError) as caught:
            self.ml.submit(own, timeout=1, acts=True)
        self.assertEqual(str(caught.exception), "the job's own")
        self.assertEqual(self.rec.faults, [])

    def test_expiry_while_pending_is_busy_and_nothing_is_ever_written(self):
        """The interleaving case: the job is still in its pre-send CLCC when the caller gives up. A write
        attempted later must refuse."""
        wire = []
        release = threading.Event()
        outcome = []

        async def acting(job):
            while not release.is_set():          # the "pre-send CLCC" taking too long
                await asyncio.sleep(0.01)
            try:
                job.mark_sent()
                wire.append("ATD")
            except L.BackendBusy as error:
                outcome.append(type(error).__name__)

        with self.assertRaises(L.BackendBusy) as caught:
            self.ml.submit(acting, timeout=0.1, acts=True)
        self.assertTrue(caught.exception.before_push)
        release.set()
        deadline = time.time() + 2
        while not outcome and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(wire, [])
        self.assertEqual(outcome, ["BackendBusy"])
        self.assertEqual(self.rec.faults, [])        # a busy link is not a stuck loop

    def test_expiry_after_the_write_is_a_timeout_and_the_job_is_not_cancelled(self):
        wire, finished = [], threading.Event()

        async def acting(job):
            job.mark_sent()
            wire.append("ATD")
            await asyncio.sleep(0.4)             # the phone is slow to answer
            finished.set()

        with self.assertRaises(TimeoutError):
            self.ml.submit(acting, timeout=0.1, acts=True)
        self.assertEqual(wire, ["ATD"])
        self.assertTrue(finished.wait(2), "a SENT job must be left to finish, never cancelled")

    def test_sent_and_not_acting_is_calls_unavailable(self):
        async def reading(job):
            job.mark_sent()
            await asyncio.sleep(0.3)
        with self.assertRaises(CallsUnavailable):
            self.ml.submit(reading, timeout=0.05, acts=False)

    def test_two_stuck_calls_in_ten_minutes_are_usb_class(self):
        async def stuck(job):
            job.mark_sent()
            await asyncio.sleep(0.3)
        for _ in range(2):
            with self.assertRaises(TimeoutError):
                self.ml.submit(stuck, timeout=0.02, acts=True)
        self.assertEqual(len(self.rec.faults), 1)    # the second one trips it, the first does not

    def test_a_slow_call_with_a_live_heartbeat_is_not_a_suspect(self):
        """A live heartbeat proves the loop is running: a SENT call that outlasts its window is a slow phone."""
        rec = Recorder()
        ml = make(rec, tick=0.05, check_every=100)
        self.addCleanup(ml.stop, 2)
        ml.arm_heartbeat()

        async def slow(job):
            job.mark_sent()
            await asyncio.sleep(0.4)
        time.sleep(0.2)
        for _ in range(3):
            with self.assertLogs("sparephone.macbt", "WARNING") as logged:     # the skip leaves evidence
                with self.assertRaises(TimeoutError):
                    ml.submit(slow, timeout=0.02, acts=True)
            self.assertIn("slow phone", logged.output[0])
            time.sleep(0.45)
        self.assertEqual(rec.faults, [])
        self.assertFalse(ml.loop_may_be_stuck())

    def test_a_job_that_expires_while_sent_is_marked_expired(self):
        seen = []

        async def slow(job):
            job.mark_sent()
            seen.append(job)
            await asyncio.sleep(0.3)
        with self.assertRaises(TimeoutError):
            self.ml.submit(slow, timeout=0.02, acts=True)
        self.assertTrue(seen[0].expired)

    def test_a_settled_job_is_finished_not_expired_when_its_window_ends_in_the_gap(self):
        """The body confirmed (job.settled, under the lock) but the future is not done yet: the sync side must not
        say TimeoutError and must not mark the job expired, or the service releases a call the Mac now owns."""
        gate = threading.Event()
        seen = []

        async def body(job):
            job.mark_sent()
            with job.lock:
                job.settled = True
            seen.append(job)
            while not gate.is_set():
                await asyncio.sleep(0.01)     # the gap: confirmed, future not done
            return "done"
        threading.Timer(0.15, gate.set).start()
        self.assertEqual(self.ml.submit(body, timeout=0.02, acts=True), "done")
        self.assertFalse(seen[0].expired)

    def test_a_settled_job_whose_future_never_completes_still_returns_normally(self):
        """The wait for a settled job is bounded; the body's effect is done, so the call returns (None)."""
        self.ml.settle_wait = 0.05

        async def body(job):
            job.mark_sent()
            with job.lock:
                job.settled = True
            await asyncio.sleep(5)
        self.assertIsNone(self.ml.submit(body, timeout=0.02, acts=True))

    def test_two_calls_that_outlast_a_stalled_loop_are_still_usb_class(self):
        """The stuck-loop path stays: the loop thread is blocked (no tick), so two suspects end in a fault."""
        rec = Recorder()
        ml = make(rec, tick=0.05, check_every=100)
        self.addCleanup(ml.stop, 2)
        ml.arm_heartbeat()
        time.sleep(0.2)

        async def blocked(job):
            job.mark_sent()
            time.sleep(0.6)               # blocks the loop thread, as a hung libusb call would
        for _ in range(2):
            with self.assertRaises(TimeoutError):
                ml.submit(blocked, timeout=0.3, acts=True)
            time.sleep(0.5)               # let the blocked loop come back before the next call
            self.assertTrue(ml.thread.is_alive())
        self.assertEqual(len(rec.faults), 1)

    def test_a_cancelled_sent_call_on_a_live_loop_is_not_a_suspect_either(self):
        rec = Recorder()
        ml = make(rec, tick=0.05, check_every=100)
        self.addCleanup(ml.stop, 2)
        ml.arm_heartbeat()
        time.sleep(0.2)
        job = L.Job(True)
        job.mark_sent()
        for _ in range(2):
            with self.assertRaises(TimeoutError):
                ml._cancelled(job, True)
        self.assertEqual(rec.faults, [])

    def test_suspects_outside_the_window_do_not_add_up(self):
        now = [0.0]
        rec = Recorder()
        ml = make(rec, clock=lambda: now[0], suspect_window=600)
        self.addCleanup(ml.stop, 2)
        ml.note_loop_suspect()
        now[0] = 601.0
        ml.note_loop_suspect()
        self.assertEqual(rec.faults, [])
        now[0] = 602.0
        ml.note_loop_suspect()
        self.assertEqual(len(rec.faults), 1)

    def test_submit_to_a_stopped_loop_is_not_ready(self):
        rec = Recorder()
        ml = make(rec)
        ml.stop(2)

        async def never(job):
            raise AssertionError("must not run")
        with self.assertRaises(L.BackendNotReady) as caught:
            ml.submit(never, timeout=0.1)
        self.assertTrue(caught.exception.before_push)
        self.assertTrue(caught.exception.refusal_reason)

    def test_job_states(self):
        job = L.Job(acts=True)
        self.assertEqual(job.state, L.PENDING)
        job.mark_sent()
        self.assertEqual(job.state, L.SENT)
        self.assertFalse(job.abandon_if_pending())     # too late: the bytes left
        other = L.Job()
        self.assertTrue(other.abandon_if_pending())
        with self.assertRaises(L.BackendBusy):
            other.mark_sent()
        self.assertEqual(other.state, L.ABANDONED)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()
        self.ml = make(self.rec)
        self.addCleanup(self.ml.stop, 2)

    def call_handler(self, exc):
        self.ml._handle_exception(self.ml.loop, {"message": "x", "exception": exc})

    def test_usb_error_in_the_chain_is_usb_class(self):
        class USBError(Exception):
            pass
        try:
            try:
                raise USBError("io")
            except USBError as inner:
                raise RuntimeError("wrapper") from inner
        except RuntimeError as outer:
            self.call_handler(outer)
        self.assertEqual(len(self.rec.faults), 1)
        self.assertNotIn("io", self.rec.faults[0])

    def test_forbidden_usb_call_is_usb_class_and_other_errors_are_only_logged(self):
        class ForbiddenUsbCall(Exception):
            pass
        self.call_handler(ForbiddenUsbCall("x"))
        self.assertEqual(len(self.rec.faults), 1)
        self.call_handler(ValueError("12065550100"))
        self.assertEqual(len(self.rec.faults), 1)

    def test_the_handler_never_raises(self):
        self.ml._handle_exception(self.ml.loop, {"message": "m"})


class HeartbeatTests(unittest.TestCase):
    def test_not_armed_until_asked_even_if_the_loop_is_blocked(self):
        rec = Recorder()
        ml = make(rec, tick=0.02, check_every=0.05, stall_limit=0.1)
        self.addCleanup(ml.stop, 2)
        self.assertIsNone(ml.heartbeat)
        time.sleep(0.3)
        self.assertEqual(rec.exits, [])

    def test_a_stalled_loop_writes_the_latch_then_exits_3(self):
        rec = Recorder()
        ml = make(rec, tick=0.02, check_every=0.05, stall_limit=0.2)
        self.addCleanup(ml.stop, 1)
        ml.arm_heartbeat()
        time.sleep(0.2)
        self.assertEqual(rec.exits, [], "a healthy loop must not trip it")
        block = threading.Event()
        ml.call_soon(lambda: block.wait(2))        # blocks the loop thread like a libusb call would
        self.assertTrue(rec.exited.wait(3))
        block.set()
        self.assertEqual(rec.exits, [3])
        self.assertEqual(rec.latch_reasons, ["watchdog: event loop stalled"])
        self.assertTrue(any("stalled" in line for line in rec.lines))

    def test_arming_twice_starts_one_heartbeat(self):
        rec = Recorder()
        ml = make(rec, tick=0.02, check_every=0.05, stall_limit=5)
        self.addCleanup(ml.stop, 2)
        ml.arm_heartbeat()
        first = ml.heartbeat
        ml.arm_heartbeat()
        self.assertIs(ml.heartbeat, first)

    def test_check_is_deterministic_with_an_injected_clock(self):
        rec = Recorder()
        now = [100.0]
        hb = L.Heartbeat(lambda: 100.0, rec.cp, rec.latch, rec.exit_fn, rec.fault, stall_limit=30, clock=lambda: now[0])
        self.assertIsNone(hb.check())
        now[0] = 130.5
        self.assertEqual(hb.check(), "watchdog: event loop stalled")
        self.assertEqual(rec.exits, [3])
        self.assertIsNone(hb.check())              # fires once
        self.assertEqual(rec.exits, [3])

    def test_a_probe_reason_is_a_usb_fault_not_an_exit_and_fires_once(self):
        rec = Recorder()
        hb = L.Heartbeat(lambda: time.monotonic(), rec.cp, rec.latch, rec.exit_fn, rec.fault,
                         probes=[lambda: "pending too long"])
        hb.check()
        hb.check()
        self.assertEqual(rec.faults, ["pending too long"])
        self.assertEqual(rec.exits, [])

    def test_a_raising_probe_is_ignored(self):
        rec = Recorder()

        def bad():
            raise RuntimeError("x")
        hb = L.Heartbeat(lambda: time.monotonic(), rec.cp, rec.latch, rec.exit_fn, rec.fault, probes=[bad])
        hb.check()
        self.assertEqual(rec.faults, [])


class PhaseTimerTests(unittest.TestCase):
    def test_expiry_writes_the_latch_and_exits_3(self):
        rec = Recorder()
        timer = L.PhaseTimer(0.05, rec.cp, rec.latch, rec.exit_fn)
        timer.start()
        self.assertTrue(rec.exited.wait(2))
        self.assertEqual(rec.exits, [3])
        self.assertEqual(len(rec.latch_reasons), 1)

    def test_cancel_keeps_it_quiet(self):
        rec = Recorder()
        timer = L.PhaseTimer(0.05, rec.cp, rec.latch, rec.exit_fn)
        timer.start()
        timer.cancel()
        time.sleep(0.2)
        self.assertEqual(rec.exits, [])


class ShutdownTests(unittest.TestCase):
    def test_clean_shutdown_runs_the_coroutine_stops_the_loop_and_cancels_the_deadline(self):
        rec = Recorder()
        ml = make(rec)
        ran = []

        async def closer(job):
            ran.append(job.acts)
        self.assertTrue(ml.shutdown(closer, deadline=0.3, timeout=1))
        self.assertEqual(ran, [True])
        time.sleep(0.5)
        self.assertEqual(rec.exits, [])
        self.assertFalse(ml.thread.is_alive())

    def test_shutdown_is_idempotent(self):
        rec = Recorder()
        ml = make(rec)
        count = []

        async def closer(job):
            count.append(1)
        ml.shutdown(closer, deadline=1, timeout=1)
        ml.shutdown(closer, deadline=1, timeout=1)
        self.assertEqual(count, [1])

    def test_a_hung_close_hits_the_hard_deadline_with_exit_4_and_the_latch(self):
        rec = Recorder()
        ml = make(rec)
        self.addCleanup(ml.stop, 1)
        done = threading.Event()

        async def hang(job):
            await asyncio.sleep(3)

        t = threading.Thread(target=lambda: (ml.shutdown(hang, deadline=0.2, timeout=2), done.set()))
        t.start()
        self.assertTrue(rec.exited.wait(2))
        self.assertEqual(rec.exits, [4])
        self.assertEqual(rec.latch_reasons, ["close timed out"])
        t.join(10)

    def test_a_failing_close_still_stops_the_loop(self):
        rec = Recorder()
        ml = make(rec)

        async def bad(job):
            raise RuntimeError("x")
        self.assertFalse(ml.shutdown(bad, deadline=1, timeout=1))
        self.assertFalse(ml.thread.is_alive())


    def test_a_hung_close_at_the_shipped_ratio_still_exits_4(self):
        # deadline (0.3) > timeout + grace (0.25): the timer alone would be cancelled first.
        rec = Recorder()
        ml = make(rec)
        self.addCleanup(ml.stop, 1)

        async def hang(job):
            await asyncio.sleep(3)
        self.assertFalse(ml.shutdown(hang, deadline=0.3, timeout=0.2))
        self.assertEqual(rec.exits, [4])
        self.assertEqual(rec.latch_reasons, ["close timed out"])


class CancelledJobTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()
        self.ml = make(self.rec)
        self.addCleanup(self.ml.stop, 2)

    def _cancel_after(self, mark, acts):
        started = threading.Event()
        holder = {}

        async def work(job):
            holder["task"] = asyncio.current_task()
            if mark:
                job.mark_sent()
            started.set()
            await asyncio.sleep(10)

        def canceller():
            started.wait(2)
            self.ml.loop.call_soon_threadsafe(holder["task"].cancel)
        threading.Thread(target=canceller, daemon=True).start()
        return self.ml.submit(work, timeout=5, acts=acts)

    def test_a_cancelled_sent_acting_job_is_a_timeout_error(self):
        with self.assertRaises(TimeoutError):
            self._cancel_after(True, True)

    def test_a_cancelled_sent_reading_job_is_calls_unavailable(self):
        with self.assertRaises(CallsUnavailable):
            self._cancel_after(True, False)

    def test_a_cancelled_pending_job_is_a_refusal_and_never_sends_later(self):
        with self.assertRaises(L.BackendBusy):
            self._cancel_after(False, True)


class ChainTests(unittest.TestCase):
    def test_cycles_and_groups_are_bounded(self):
        a, b = ValueError("a"), ValueError("b")
        a.__context__, b.__context__ = b, a
        self.assertEqual(len(L.exception_chain(a)), 2)
        self.assertIsNone(L.chain_matches(a, {"USBError"}))

    def test_matches_a_subclass_by_mro_name(self):
        class USBError(Exception):
            pass

        class USBErrorIO(USBError):
            pass
        self.assertEqual(L.chain_matches(USBErrorIO(), {"USBError"}), "USBError")


if __name__ == "__main__":
    unittest.main()
