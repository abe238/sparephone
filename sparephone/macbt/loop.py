"""The asyncio loop thread of the Mac backend, the per-call Job, and the two watchdogs. No Bumble import.

Everything Bumble touches runs on one loop thread. The synchronous service talks to it only through
MacLoop.submit, whose contract is: TimeoutError means exactly "the acting bytes left the Mac".
"""
import asyncio
import collections
import concurrent.futures
import logging
import os
import threading
import time

log = logging.getLogger("sparephone.macbt")

PENDING, SENT, ABANDONED = "pending", "sent", "abandoned"

SETTLE_WAIT = 0.5             # how long the sync side waits for a SETTLED job's future (a loop iteration or two)
SUBMIT_GRACE = 1.5            # seconds the sync side waits beyond the caller's own timeout
STALL_LIMIT = 30.0            # a loop that has not ticked for this long is dead
HEARTBEAT_EVERY = 5.0
TICK_EVERY = 1.0
SUSPECT_WINDOW = 600.0        # two stuck acting or reading calls inside this window are USB class
STALE_TICKS = 3               # a loop whose heartbeat is older than this many ticks may be stuck
CLOSE_DEADLINE = 30.0
PHASE_SECONDS = 120.0

# Exception classes that mean "the USB layer failed", matched by name so this module never imports usb1.
USB_EXCEPTION_NAMES = frozenset({"USBError", "ForbiddenUsbCall"})


class BackendBusy(RuntimeError):
    """The phone link is busy and nothing was sent. A refusal: the caller may try again later."""
    before_push = True
    refusal_reason = "the phone link is busy; nothing was sent"

    def __init__(self, what=""):
        super().__init__(what or self.refusal_reason)


class BackendNotReady(RuntimeError):
    """The link is not READY (or a trip ended the session): nothing was sent. A refusal."""
    before_push = True

    def __init__(self, reason="the phone link is not ready"):
        super().__init__(reason)
        self.refusal_reason = reason


def exception_chain(exc, limit=16):
    """The exception, its causes and contexts, and the members of exception groups (bounded, cycle safe)."""
    seen, out, stack = set(), [], [exc]
    while stack and len(out) < limit:
        item = stack.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        out.append(item)
        stack.append(item.__cause__)
        stack.append(item.__context__)
        stack.extend(getattr(item, "exceptions", ()) or ())
    return out


def chain_matches(exc, names):
    """True when any exception in the chain, or any class in its MRO, has one of `names`."""
    for item in exception_chain(exc):
        for cls in type(item).__mro__:
            if cls.__name__ in names:
                return cls.__name__
    return None


class Job:
    """One submitted backend call. The state moves under a lock, so the sync side and the loop agree on
    whether the acting bytes were (or can still be) written."""

    def __init__(self, acts=False):
        self.acts = acts
        self.lock = threading.Lock()
        self._state = PENDING
        self.expired = False          # the sync side gave up on a SENT job: its caller has been told "unknown"
        self.settled = False          # the body took an irreversible local step (confirmed a claim): never expire

    @property
    def state(self):
        with self.lock:
            return self._state

    @property
    def abandoned(self):
        return self.state == ABANDONED

    def mark_sent(self):
        """Called by the AtChannel worker immediately before it writes an acting command. If the caller
        already gave up, nothing may be written: raise BackendBusy."""
        with self.lock:
            if self._state == ABANDONED:
                raise BackendBusy()
            self._state = SENT

    def abandon_if_pending(self):
        """The sync side's expiry: True when it abandoned the job (nothing was sent)."""
        with self.lock:
            if self._state == PENDING:
                self._state = ABANDONED
                return True
            return False


class Heartbeat(threading.Thread):
    """Checks every `every` seconds that the loop ticked. A stall writes a checkpoint and the latch, then
    exits the process: a blocked libusb call cannot be interrupted from Python. `probes` are callables
    returning a reason string when something else is wrong (a command pending too long); those go to
    `on_usb_fault` instead and never exit."""

    def __init__(self, last_tick, checkpoint, latch, exit_fn, on_usb_fault, *, stall_limit=STALL_LIMIT,
                 every=HEARTBEAT_EVERY, clock=time.monotonic, probes=()):
        super().__init__(name="bumble-heartbeat", daemon=True)
        self.last_tick, self.checkpoint, self.latch = last_tick, checkpoint, latch
        self.exit_fn, self.on_usb_fault = exit_fn, on_usb_fault
        self.stall_limit, self.every, self.clock = stall_limit, every, clock
        self.probes = list(probes)
        self.fired = False
        self._halt = threading.Event()
        self._probe_fired = set()

    def run(self):
        while not self._halt.wait(self.every):
            self.check()

    def stop(self):
        self._halt.set()

    def check(self):
        """One heartbeat. Returns the stall reason when it exited, else None. Public so tests drive it."""
        if self.fired or self._halt.is_set():
            return None
        stalled = self.clock() - self.last_tick()
        if stalled > self.stall_limit:
            self.fired = True
            reason = "watchdog: event loop stalled"
            try:
                self.checkpoint(f"{reason} for over {int(self.stall_limit)}s; exiting without a clean close")
                if self.latch is not None:
                    self.latch(reason)
            finally:
                self.exit_fn(3)
            return reason
        for index, probe in enumerate(self.probes):
            try:
                reason = probe()
            except Exception:
                reason = None
            if reason and index not in self._probe_fired:
                self._probe_fired.add(index)
                self.on_usb_fault(reason)
        return None


class PhaseTimer:
    """The only watchdog until POWERED: the blocking usb1 open, claim and alternate-setting calls run on
    the loop thread, so the heartbeat cannot be armed yet. Expiry exits the process."""

    def __init__(self, seconds, checkpoint, latch, exit_fn=os._exit):
        self.seconds, self.checkpoint, self.latch, self.exit_fn = seconds, checkpoint, latch, exit_fn
        self.timer = threading.Timer(seconds, self._fire)
        self.timer.daemon = True
        self.fired = False

    def _fire(self):
        self.fired = True
        reason = "watchdog: startup phase timer expired"
        try:
            self.checkpoint(f"{reason} after {self.seconds}s; exiting without a clean close")
            if self.latch is not None:
                self.latch(reason)
        finally:
            self.exit_fn(3)

    def start(self):
        self.timer.start()

    def cancel(self):
        self.timer.cancel()


class MacLoop:
    """One asyncio loop in a daemon thread named bumble-loop. Never asyncio.run."""

    def __init__(self, checkpoint, exit_fn=os._exit, *, latch=None, on_usb_fault=None, clock=time.monotonic,
                 tick=TICK_EVERY, check_every=HEARTBEAT_EVERY, stall_limit=STALL_LIMIT, grace=SUBMIT_GRACE,
                 suspect_window=SUSPECT_WINDOW, settle_wait=SETTLE_WAIT):
        self.settle_wait = settle_wait
        self.checkpoint, self.exit_fn, self.latch = checkpoint, exit_fn, latch
        self.on_usb_fault = on_usb_fault or (lambda reason: None)
        self.clock, self.tick, self.check_every = clock, tick, check_every
        self.stall_limit, self.grace, self.suspect_window = stall_limit, grace, suspect_window
        self.last_tick = clock()
        self.heartbeat = None
        self._suspects = collections.deque(maxlen=8)
        self._shutdown_lock = threading.Lock()
        self._shutdown_started = False
        self.loop = asyncio.new_event_loop()
        self.loop.set_exception_handler(self._handle_exception)
        self._running = threading.Event()
        self.thread = threading.Thread(target=self._run, name="bumble-loop", daemon=True)
        self.thread.start()
        if not self._running.wait(10):
            raise RuntimeError("the Bluetooth loop thread did not start")

    # ----- thread body and backstop handler -----

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self._running.set)
        try:
            self.loop.run_forever()
        finally:
            self._running.clear()

    def _handle_exception(self, _loop, context):
        """Backstop only: Bumble catches and logs most handler errors, so the log watchers classify. This
        never re-raises and never puts peer bytes in the log (class names only)."""
        exc = context.get("exception")
        found = chain_matches(exc, USB_EXCEPTION_NAMES) if exc is not None else None
        if found:
            self.on_usb_fault(f"a USB error reached the event loop ({found})")
            return
        kind = type(exc).__name__ if exc is not None else "none"
        log.error("event loop reported a problem (exception class %s)", kind)

    @property
    def alive(self):
        return self.thread.is_alive() and self._running.is_set()

    def call_soon(self, fn, *args):
        """Thread-safe. False when the loop is already closed."""
        try:
            self.loop.call_soon_threadsafe(fn, *args)
            return True
        except RuntimeError:
            return False

    # ----- heartbeat -----

    async def _ticker(self):
        while True:
            self.last_tick = self.clock()
            await asyncio.sleep(self.tick)

    def arm_heartbeat(self, probes=()):
        """Called once at POWERED. Idempotent."""
        if self.heartbeat is not None:
            return
        self.last_tick = self.clock()
        self.call_soon(lambda: asyncio.ensure_future(self._ticker()))
        self.heartbeat = Heartbeat(lambda: self.last_tick, self.checkpoint, self.latch, self.exit_fn,
                                   self.on_usb_fault, stall_limit=self.stall_limit, every=self.check_every,
                                   clock=self.clock, probes=probes)
        self.heartbeat.start()

    # ----- the sync side's door -----

    def loop_may_be_stuck(self):
        """True unless the loop has ticked within STALE_TICKS ticks. A live heartbeat proves the loop is running,
        so a call that outlasted its window is then a slow phone (Bluetooth class), not a stuck loop. With no
        heartbeat armed there is no proof of life, so the answer is True (the pre-POWERED behavior)."""
        return self.heartbeat is None or self.clock() - self.last_tick > STALE_TICKS * self.tick

    def note_loop_suspect(self):
        """Record that a SENT call outlasted its window, but only when the loop itself looks stuck. Without that
        check a slow phone (a call list that needs its retry, then a slow acting command) outlasts the window
        legitimately, and two of those in 10 minutes ended in FATAL, which reads as a USB fault. A loop that
        really is stuck stops ticking and ends in the 30 s heartbeat exit instead."""
        if not self.loop_may_be_stuck():
            log.warning("a call outlasted its window on a live loop; counted as a slow phone")
            return
        now = self.clock()
        self._suspects.append(now)
        recent = [t for t in self._suspects if now - t <= self.suspect_window]
        if len(recent) >= 2:
            self.on_usb_fault("two backend calls stopped answering within 10 minutes")

    def submit(self, coro_fn, *args, timeout, acts=False):
        """Run `coro_fn(job, *args)` on the loop and wait for it.

        PENDING at expiry: the job is abandoned and BackendBusy is raised; nothing is ever written later.
        SENT at expiry: TimeoutError if `acts` (the bytes may have left), else CallsUnavailable.
        A SENT job is never cancelled.
        """
        job = Job(acts)
        abandoned = False
        coro = coro_fn(job, *args)
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        except RuntimeError:
            coro.close()
            raise BackendNotReady("the Bluetooth loop is stopped")
        try:
            return fut.result(timeout + self.grace)
        except concurrent.futures.TimeoutError:
            pass
        except (concurrent.futures.CancelledError, asyncio.CancelledError):
            # The task was cancelled (a stop or a trip). By state: bytes that left read as TimeoutError.
            return self._cancelled(job, acts)
        settled = False
        with job.lock:
            if fut.done():
                finished = True
            elif job.settled:
                # The body already confirmed its claim (under this lock); the future needs a few loop iterations
                # to complete. Expiring now would tell the service "unknown" about a call the Mac keeps.
                finished = False
                settled = True
            else:
                finished = False
                if job._state == PENDING:
                    job._state = ABANDONED
                    abandoned = True
                else:
                    abandoned = False
                    job.expired = job._state == SENT
        if finished:
            try:
                return fut.result()  # the job's own result or its own exception (a TimeoutError of its own, say)
            except (concurrent.futures.CancelledError, asyncio.CancelledError):
                return self._cancelled(job, acts)
        if settled:
            try:
                return fut.result(self.settle_wait)
            except concurrent.futures.TimeoutError:
                # Ceiling: the body's effect is done and the future should complete within iterations; if the
                # loop cannot even do that, the heartbeat owns the stall. The call still returns, so the two
                # sides agree (only answer() settles, and its result is None).
                return None
            except (concurrent.futures.CancelledError, asyncio.CancelledError):
                return self._cancelled(job, acts)
        if abandoned:
            raise BackendBusy("the phone link is busy; nothing was sent")
        self.note_loop_suspect()
        if acts:
            raise TimeoutError("the phone did not answer in time; the command may have been sent")
        from sparephone.service import CallsUnavailable  # lazily, as backend_dbus does
        raise CallsUnavailable("the phone link did not answer in time")

    def _cancelled(self, job, acts):
        """A cancelled task is never a refusal once the acting bytes may have left."""
        with job.lock:
            sent = job._state == SENT
            if job._state == PENDING:
                job._state = ABANDONED
        if sent:
            self.note_loop_suspect()
            if acts:
                raise TimeoutError("the link ended while the command was in flight; it may have been sent")
            from sparephone.service import CallsUnavailable
            raise CallsUnavailable("the phone link ended while the call was in flight")
        raise BackendBusy("the phone link ended before anything was sent")

    # ----- stop -----

    async def _cancel_all(self):
        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=2.0)
        self.loop.stop()

    def stop(self, join=5.0):
        # The heartbeat goes first: a stopped loop must never read as a stall.
        if self.heartbeat is not None:
            self.heartbeat.stop()
        # Cancel what is left, so closing the loop does not log "task destroyed but pending".
        if not self.call_soon(lambda: asyncio.ensure_future(self._cancel_all())):
            return
        self.thread.join(join)
        if not self.thread.is_alive():
            try:
                self.loop.close()
            except RuntimeError:
                pass

    def shutdown(self, coro_fn, *args, deadline=CLOSE_DEADLINE, timeout=22.0):
        """The backend's close(): idempotent; a hard deadline that exits the process (4) after writing the
        latch; then `coro_fn` under submit, then loop stop and join. Returns False when the coroutine
        failed or timed out (the process still stops its loop)."""
        with self._shutdown_lock:
            if self._shutdown_started:
                return True
            self._shutdown_started = True

        fired = []

        def expired():
            if fired:
                return
            fired.append(True)
            reason = "close timed out"
            try:
                self.checkpoint(reason)
                if self.latch is not None:
                    self.latch(reason)
            finally:
                self.exit_fn(4)

        timer = threading.Timer(deadline, expired)
        timer.daemon = True
        timer.start()
        ok, hung = True, False
        try:
            self.submit(coro_fn, *args, timeout=timeout, acts=True)
        except BaseException as error:
            ok = False
            # Not an answer in time (BackendBusy / TimeoutError / CallsUnavailable): the close is hung, so the
            # deadline's work (latch text, exit 4) runs now. The 30 s timer alone could never fire at the
            # shipped ratio (timeout + grace + join < deadline).
            hung = isinstance(error, (BackendBusy, TimeoutError)) or type(error).__name__ == "CallsUnavailable"
            log.error("shutdown did not finish cleanly (%s)", type(error).__name__)
        try:
            self.stop(5.0)
        finally:
            timer.cancel()
        if hung or self.thread.is_alive():
            expired()
        return ok
