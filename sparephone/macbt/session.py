"""The Bluetooth session of the Mac backend: connection race, secure link, hands-free channel, call list, claims.

`BtSession` is the `session_fn` the LinkManager (lifecycle.py) calls once per link epoch. It also owns the
call operations (`dial`, `answer`, `hangup`, `hangup_all`, `send_tone`), each a coroutine that takes the
caller's `Job` and runs on the loop thread, and a thread-safe read side (`snapshot_state`, `status_extras`).
Spec sections 3.2, 4.4 to 4.6, 5.1 to 5.5.

Audio is not here. The session calls an injected `sco_handler` (default: `RejectAllScoHandler`):

    on_link_up(link)               after READY (optional)
    on_request(link, link_type)    a synchronous connection request arrived (SYNC callback; must return at once)
    async teardown(link)           before the ACL is disconnected; bounded by SCO_DOWN_TIMEOUT

`link` is the per-epoch `Link` object (below), which carries everything an audio handler needs.

Every failure text is fixed. Peer bytes never reach an exception or a log line.
"""
import asyncio
import logging
import threading
import time

from .. import policy
from . import at as atmod
from . import calls as callsmod
from . import lifecycle
from . import loop as macloop
from .calls import CallSnapshot
from .hf import (AtChannel, CallListInconsistent, GuardTripped, PhoneRefused, ServiceHf, hfp,
                 service_hf_configuration)
from .lifecycle import LinkEnded, UsbFault
from .loop import BackendBusy, BackendNotReady

log = logging.getLogger("sparephone.macbt")

HANGUP_GHOST_WINDOW = 3.0       # after our AT+CHUP, a call missing from the list is gone, not a ghost
ESTABLISH_WINDOW = 25.0
CONNECT_TIMEOUT = 20.0
REPAGE_PAUSE = 3.0             # a page that failed early is repeated after this long, inside the same window
PAGE_MARGIN = 1.0              # every page's own timer ends this long before the window does, so the page cancels itself
MIN_REPAGE = 5.0               # a repeated page is not started with less than this left (the controller's page timeout is ~5 s)
FATAL_ORPHAN_TEXT = "a call may still be up on the phone; hang up by hand"
FATAL_SEALED_TEXT = "the phone link is stopping after a USB fault; nothing was sent"
STRANDED_RECONNECT_MAX = 5.0   # while an agent's call is stranded after a loss, at most this long between attempts
DLC_WAIT = 8.0
OPEN_STEP_TIMEOUT = 20.0
SLC_TIMEOUT = 30.0
SECURE_TIMEOUT = 45.0
# The manager allows SESSION_CLEANUP_TIMEOUT (11 s) for everything below; spec 4.6 says SCO 3 s plus ACL 8 s,
# which is exactly 11 s and would race the manager's own timeout. Shaved to leave a margin.
TASKS_STOP_TIMEOUT = 0.5
CHUP_DRAIN_TIMEOUT = 0.5       # a trip's AT+CHUP must leave before the ACL goes
SCO_DOWN_TIMEOUT = 2.5
ACL_DISCONNECT_TIMEOUT = 6.5   # all steps timing out: 0.5 + 0.5 + 0.5 + 2.5 + 6.5 = 10.5 s, a real margin under 11 s
TIMEOUT_TRIP_GRACE = 1.0       # a command that times out within this long of an ACL loss is a loss, not a trip
REFRESH_MIN_GAP = 0.2
REFRESH_BUSY = 1.0
REFRESH_IDLE = 10.0
REFRESH_GHOST = 0.25
REFRESH_RETRY = 0.3
INITIAL_CLCC_TRIES = 6
CALL_SECONDS_NOTE = "the call list could not be read consistently"


class EstablishFailed(Exception):
    """Neither our page nor the phone's page produced a connection in the window. Fixed text."""


# ----- the connection race (3.2) -----


def forget_dead_accepts(device, address):
    """Bumble cleans `classic_pending_accepts` only on `except Exception`, and a cancelled accept raises a
    BaseException: the entry is left behind and the next accept(address) raises 'already pending'. Drop an
    entry whose futures are all finished, and cancel then drop one that still has a live future (a later
    connection request would resolve it and nobody would answer it)."""
    pending = device.classic_pending_accepts.get(address)
    if pending is None:
        return False
    for future in list(pending):
        if not future.done():
            future.cancel()
    device.classic_pending_accepts.pop(address, None)
    return True


async def establish(device, address, window=ESTABLISH_WINDOW, connect_timeout=CONNECT_TIMEOUT):
    """Race our page against the phone's, for the BONDED address only (never accept() without one). Returns
    (connection, "outgoing" | "incoming"). Raises EstablishFailed, or a USB-class error unchanged."""
    from bumble.core import PhysicalTransport

    loop = asyncio.get_running_loop()
    deadline = loop.time() + window

    async def page():
        """One page in flight at a time. A page that fails early with a Bluetooth error (the phone's Bluetooth is
        off) is repeated after REPAGE_PAUSE while the window has time left: the phone does not reconnect by itself,
        and listening alone for the rest of the window wasted it. A USB-class error is raised unchanged.

        No page is in flight when the window ends. The vendored connect() cancels the controller's page only when its
        own timer runs out (the timer starts after the command status), never when this task is cancelled at the window
        end. So each page's timer is set to end PAGE_MARGIN before the window, and a repeated page is not started when
        that leaves less than MIN_REPAGE: the accept then listens out the rest of the window."""
        while True:
            try:
                timeout = max(0.1, min(connect_timeout, deadline - loop.time() - PAGE_MARGIN))
                return await device.connect(address, transport=PhysicalTransport.BR_EDR, timeout=timeout)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if (macloop.chain_matches(error, lifecycle.USB_CLASS_NAMES)
                        or deadline - loop.time() - REPAGE_PAUSE - PAGE_MARGIN < MIN_REPAGE):
                    raise
                log.warning("outgoing connection attempt failed (%s); paging again", type(error).__name__)
                await asyncio.sleep(REPAGE_PAUSE)

    tasks = {
        asyncio.ensure_future(page()): "outgoing",
        asyncio.ensure_future(device.accept(address, timeout=window)): "incoming",
    }
    pending, won, usb_error = set(tasks), [], None
    try:
        # A USB-class error ends the race at once.
        while pending and not won and usb_error is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            done, pending = await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.cancelled():
                    continue
                error = task.exception()
                if error is None:
                    won.append((task.result(), tasks[task]))
                else:
                    log.warning("%s connection attempt failed (%s)", tasks[task], type(error).__name__)
                    if usb_error is None and macloop.chain_matches(error, lifecycle.USB_CLASS_NAMES):
                        usb_error = error
    finally:
        for task in pending:
            task.cancel()
        losers = await asyncio.gather(*pending, return_exceptions=True)
        forget_dead_accepts(device, address)
        # Every connection but the winner's is given back (on a USB-class error, the winner's too).
        keep = won[0][0] if won and usb_error is None else None
        for result in [c for c, _ in won] + list(losers):
            if hasattr(result, "disconnect") and result is not keep:
                try:
                    await asyncio.wait_for(result.disconnect(), 3)
                except Exception:
                    pass
    if usb_error is not None:
        raise usb_error
    if not won:
        raise EstablishFailed("the bonded phone did not connect")
    return won[0]


# ----- default audio handler: refuse everything -----


class RejectAllScoHandler:
    """Phase 1 default: every synchronous connection request is rejected (HCI reason 0x0D, limited resources).
    WP4's real handler replaces this and decides from the claims."""

    def __init__(self, send_timeout=2.0):
        self.send_timeout = send_timeout
        self.requests = 0
        self.rejected = 0
        self.failures = 0

    def on_link_up(self, link):
        pass

    def on_request(self, link, link_type):
        self.requests += 1
        link.spawn(self._reject(link))

    async def _reject(self, link):
        from bumble import hci

        command = hci.HCI_Reject_Synchronous_Connection_Request_Command(
            bd_addr=link.connection.peer_address, reason=hci.HCI_CONNECTION_REJECTED_DUE_TO_LIMITED_RESOURCES_ERROR)
        try:
            await asyncio.wait_for(link.device.send_async_command(command), self.send_timeout)
            self.rejected += 1
        except Exception as error:
            self.failures += 1
            log.warning("rejecting an audio link request failed (%s)", type(error).__name__)

    async def teardown(self, link):
        pass


# ----- the per-epoch link -----


class Link:
    """Everything about one connection epoch. Created by BtSession; handed to the sco_handler.

    Public for audio code: connection, device, hf, channel, tracker, book, session, epoch, env, now(), gate,
    ready, degraded, current(), calls(), request_refresh(), fresh_calls(cap), clcc_listeners, spawn(coro),
    end_session(kind, reason), trip(reason, timeout=False).
    """

    def __init__(self, session, env):
        self.session, self.env, self.epoch = session, env, env.epoch
        self.device, self.address = env.device, env.address
        self.tracker, self.book = session.tracker, session.book
        self.now = env.mgr.clock
        self.gate = session.gate if session.gate is not None else env.mgr.gate
        self.connection = self.direction = self.dlc = self.hf = self.channel = None
        self.ready = self.degraded = self.closing = self.acl_down = self.slc_done = False
        self.after_slc_done = self.was_ready = False
        self.lost_at = self.loss_view = None   # (monotonic, wall) when this link's end was FIRST seen, and the calls then
        self.last_rows = ()           # the ClccEntry rows of the last list applied (the tracker keeps pinned numbers)
        self.tripped = None
        self.chup_inflight = False    # an AT+CHUP of this service is written and not yet answered
        self.chup_at = None           # link.now() when this service sent an AT+CHUP the phone has not refused (cleared on any failure)
        self.chup_serials = frozenset()   # tracker serials of the calls that AT+CHUP was aimed at: only they are excused
        self.audio_excuse = False     # the phone's one request for the call our AT+CHUP is ending is still excused (sco.py)
        self._excuse_seen_idle = False   # since the excuse was armed the call indicator showed no call
        self.last_ok = False          # the last call list read was consistent; false until the first CLCC applies
        self.last_taken = None        # when the last real CLCC was applied (the snapshot's taken_at)
        self.ended = asyncio.Event()
        self.end_kind, self.end_reason = None, ""
        self.dlc_future = asyncio.get_running_loop().create_future()
        self.refresh_event = asyncio.Event()
        self.clcc_listeners = []
        self._tasks = set()
        self._timers = []
        self._unsolicited = None
        self._refresher = None

    # ----- small helpers -----

    def current(self):
        """True while this epoch may still act: not closing, not ended, still the manager's epoch, and the manager is
        not FATAL or STOPPED (read at the last pre-write point, so a fault from any thread is seen even before the
        loop runs its seal). The one sealed hang-up of a USB fault is the exception: it is the job FATAL admits.
        STOPPING counts: shutdown() sets it before it cancels anything, and a job already past its first check must
        not write after that."""
        if (self.env.mgr.state in (lifecycle.FATAL, lifecycle.STOPPING, lifecycle.STOPPED)
                and not (self.channel is not None and self.channel.sealed)):
            return False
        return not self.closing and not self.ended.is_set() and self.env.epoch == self.env.mgr.epoch

    def calls(self):
        return self.tracker.calls()

    def request_refresh(self):
        self.refresh_event.set()

    def spawn(self, coro):
        """A task the link owns: cancelled in cleanup before the audio teardown. Exceptions are logged by class."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def done(t):
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("a session task failed (%s)", type(t.exception()).__name__)

        task.add_done_callback(done)
        return task

    def end_session(self, kind, reason):
        """End this epoch (first call wins): kind is "lost", "trip", "auth" or "hold_off" (LinkEnded kinds).
        Safe from any callback on the loop thread."""
        if self.ended.is_set():
            return
        self.note_loss()
        self.end_kind, self.end_reason = kind, reason
        self.ended.set()
        self.request_refresh()

    def note_loss(self):
        """The first time the loss is seen: stamp both clocks and keep what the tracker knew (for "was it active")."""
        if self.lost_at is None:
            self.lost_at = (self.now(), self.session.wall())
            self.loss_view = (self.tracker.call_ind, self.tracker.calls(listed_only=True))

    def _ended_error(self):
        return LinkEnded(self.end_kind or "lost", self.end_reason or "the link ended")

    def trip(self, reason, timeout=False):
        """A guard trip. Sends stop at once. A TIMEOUT trip waits TIMEOUT_TRIP_GRACE for an ACL loss that
        would explain it (then it is a loss, not a trip); a guard trip ends the session now."""
        if self.ended.is_set() or self.closing:
            return
        self.tripped = reason
        self._stop_channel(reason)
        if timeout:
            self._timers.append(asyncio.get_running_loop().call_later(TIMEOUT_TRIP_GRACE, self.end_session, "trip", reason))
        else:
            self.end_session("trip", reason)

    def _stop_channel(self, reason):
        if self.channel is not None:
            self.channel.close(reason)

    async def _step(self, coro, timeout=None):
        """Await `coro`, but stop at once when the session ends. Raises LinkEnded for an end, TimeoutError."""
        task = asyncio.ensure_future(coro)
        waiter = asyncio.ensure_future(self.ended.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            waiter.cancel()
            raise
        waiter.cancel()
        if task in done:
            return task.result()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if self.ended.is_set():
            raise self._ended_error()
        raise asyncio.TimeoutError()

    async def _settle(self, text):
        """A setup step failed with a timeout trip pending: wait out the ACL-loss grace (an ACL loss then wins and
        the end is a loss; otherwise it is a counted trip), then turn it into what the manager expects."""
        if self.tripped is not None and not self.ended.is_set():
            try:
                await asyncio.wait_for(self.ended.wait(), TIMEOUT_TRIP_GRACE + 0.5)
            except asyncio.TimeoutError:
                pass
        return self._lost_or(None, text)

    def _lost_or(self, error, text, kind="lost"):
        """Turn a step's exception into what the manager expects. USB-class errors pass through unchanged."""
        if isinstance(error, (LinkEnded, UsbFault)):
            return error
        if error is not None:
            log.info("a session step failed (%s)", type(error).__name__)
        if macloop.chain_matches(error, lifecycle.USB_CLASS_NAMES):
            return error
        if self.ended.is_set():
            return self._ended_error()
        if self.hf is not None and self.hf.failure is not None:
            return LinkEnded("trip", self.hf.failure)
        return LinkEnded(kind, text)

    # ----- events -----

    def on_dlc(self, dlc):
        """The manager's acceptor (only called while CONNECTING, SECURING or HF_CHANNEL on our connection)."""
        if self.dlc_future.done():
            self.spawn(_quiet(dlc.disconnect()))
            return
        self.dlc_future.set_result(dlc)

    def _on_disconnection(self, _reason=None):
        self.acl_down = True
        self._stop_channel("the phone link ended")
        self.end_session("lost", "the phone link ended")

    def _on_sco_request(self, link_type):
        try:
            self.session.sco_handler.on_request(self, link_type)
        except Exception as error:
            log.error("the audio handler failed (%s)", type(error).__name__)
            self.trip("audio handler failed")

    def _hf_failed(self, reason):
        self.trip(reason)

    def _hf_ring(self):
        self.end_excuse()               # a new ring is a new call
        self.request_refresh()

    def arm_excuse(self):
        self.audio_excuse, self._excuse_seen_idle = True, False

    def end_excuse(self):
        self.audio_excuse = False

    def clear_hangup(self):
        """Our AT+CHUP was refused, cut off or never written: it excuses nothing."""
        self.chup_at, self.chup_serials = None, frozenset()
        self.audio_excuse = False

    def _hf_indicator(self, state):
        kind = state.indicator
        if self.audio_excuse:           # a new call setup, or a call coming back after ours was seen gone, ends the excuse
            if kind == hfp.AgIndicator.CALL_SETUP and state.current_status in (1, 2, 3):
                self.end_excuse()
            elif kind == hfp.AgIndicator.CALL:
                if state.current_status == 0:
                    self._excuse_seen_idle = True
                elif state.current_status == 1 and self._excuse_seen_idle:
                    self.end_excuse()
        if kind == hfp.AgIndicator.CALL:
            self.tracker.note_indicators(call=state.current_status)
        elif kind == hfp.AgIndicator.CALL_SETUP:
            self.tracker.note_indicators(callsetup=state.current_status)
        elif kind == hfp.AgIndicator.CALL_HELD:
            self.tracker.note_indicators(callheld=state.current_status)
        if kind in (hfp.AgIndicator.CALL, hfp.AgIndicator.CALL_SETUP, hfp.AgIndicator.CALL_HELD):
            self.request_refresh()

    def _hf_clip(self, info):
        number = "" if info.withheld else info.number
        if self.tracker.note_clip(number):
            self.publish(True)
        else:
            self.request_refresh()     # a CLIP that beat its call is discarded (spec); a refresh lets the CLCC speak

    def _hf_terminal(self, _code):
        self.request_refresh()

    def _chup_on_trip(self):
        """May the guard write AT+CHUP as it trips? Only for a confirmed (or bound) call we own that is the only
        call, not preexisting and not an emergency number (spec 4.6). A call event read since the last applied
        call list (the same count the acting abort rule uses) means the cached list may be stale: no AT+CHUP."""
        if self.channel is not None and self.channel.sealed:
            return False      # after a USB fault only the one sealed hang-up may write; the guard adds none
        if not (self.current() and self.last_ok):
            return False      # the same gate as every acting write: the manager's state (FATAL, STOPPING, STOPPED), the epoch, and a list that was read consistently
        return self._chup_allowed() and not self.hangup_out()     # a second AT+CHUP could end a call that is not ours

    def mark_chup_written(self, serials):
        """An AT+CHUP aimed at these calls is being written (any writer): their claims remember it, so a loss record made
        from them is never ended a second time. An unbound dial claim is marked too when there is a call to hang up on."""
        found = False
        for serial in serials:
            claim = self.book.claim_for(serial)
            if claim is not None:
                claim.chup_written = found = True
        if serials and not found:
            for claim in self.book.claims:
                if claim.kind == callsmod.DIAL and claim.serial is None:
                    claim.chup_written = True

    def _guard_chup_written(self):
        self.mark_chup_written([c.serial for c in self.tracker.calls(listed_only=True)])

    def hangup_out(self):
        """Is a hang-up of this service still out for the call that is up now? True while an AT+CHUP of ours is written
        and unanswered, or for HANGUP_GHOST_WINDOW after the phone accepted it while that call is still listed. A hang-up
        or decline of an EARLIER call on this link is not one: the fatal hang-up (choice 3A) is skipped only for this."""
        calls = self.tracker.calls(listed_only=True)
        if len(calls) != 1 or calls[0].serial not in self.chup_serials:
            return False
        return self.hangup_window()

    def hangup_window(self):
        """An AT+CHUP of this service is written and unanswered, or was accepted within HANGUP_GHOST_WINDOW."""
        return self.chup_inflight or (self.chup_at is not None and self.now() - self.chup_at <= HANGUP_GHOST_WINDOW)

    def _chup_allowed(self):
        hf = self.hf
        if hf is not None and hf.call_events != hf.call_events_applied:
            return False
        return self._claimed_sole_call()

    def _claimed_sole_call(self):
        """The only call, confirmed (or bound) and ours, not preexisting, not an emergency number."""
        calls = self.tracker.calls(listed_only=True)
        if len(calls) != 1:
            return False
        call = calls[0]
        if call.preexisting or policy.is_emergency(call.number):
            return False
        category, claim = callsmod.categorize(call, calls, self.book, self.now())
        if callsmod._in_doubt(claim, call):
            return False      # the tracker may have handed our serial to the person's call: no hang-up, no tones
        return category in (callsmod.CLAIM_CONFIRMED, callsmod.DIAL_BOUND)

    def seal_for_fatal(self):
        """Latch the channel: from now on only the returned job (the one AT+CHUP) is admitted. Sync, loop thread."""
        job = macloop.Job(True)
        self.channel.seal(job, FATAL_SEALED_TEXT)
        return job

    async def fatal_hangup(self, job, timeout, gone=None):
        """Choice 3A: after a USB-class fault, write AT+CHUP once on the control channel and wait at most `timeout`
        for the phone to report no call. Nothing else is admitted or sent, and there is no retry. The decision to write
        is asked again at the last moment, under the protocol's command lock: the device may have gone, the link or its
        epoch ended, the last list been refused, or a call event arrived. True only when the call indicators then show
        no call: an OK from the phone alone is not evidence that the call ended."""
        channel, hf = self.channel, self.hf

        def allowed():
            return (not (gone is not None and gone()) and self.current() and not self.acl_down and self.last_ok
                    and self._chup_allowed())

        async def body(tx):
            if allowed():
                serials = [c.serial for c in self.tracker.calls(listed_only=True)]
                await tx.send("AT+CHUP", acting=True, before_write=allowed,
                              on_write=lambda: self.mark_chup_written(serials))

        task = asyncio.ensure_future(channel.run(job, body))
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        try:
            while loop.time() < end:
                if job.state == macloop.SENT:
                    if hf.indicator(hfp.AgIndicator.CALL) == 0 and hf.indicator(hfp.AgIndicator.CALL_SETUP) == 0:
                        return True
                elif task.done():
                    return False
                await asyncio.sleep(0.05)
            return False
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ----- the call list -----

    def apply_clcc(self, entries):
        """Fold a CLCC result in (called inside an AtChannel job). Returns the listed calls, or None when the list
        contradicts the indicators (the snapshot is then marked not ok and re-read in 0.3 s)."""
        hf = self.hf
        ok = self.tracker.apply_clcc(entries, call=hf.indicator(hfp.AgIndicator.CALL),
                                     callsetup=hf.indicator(hfp.AgIndicator.CALL_SETUP),
                                     callheld=hf.indicator(hfp.AgIndicator.CALL_HELD))
        if not ok:
            self.publish(False, fresh=True)
            return None
        now = self.now()
        for old, new in self.tracker.renamed:
            self.book.rebind(old, new)                 # a claim follows its call when a ringing row loses its number
        listed = self.tracker.calls(listed_only=True)
        self.book.bind(listed, now)                    # BEFORE any categorize or decision (WP1 note)
        self.book.prune(self.tracker.calls(), now)
        self.last_rows, self.after_slc_done = tuple(entries), True
        if not any(c.serial in self.chup_serials for c in self.tracker.calls()):
            self.end_excuse()           # a consistent list that no longer holds the call our AT+CHUP was aimed at, ghost included
        record = self.book.judge(entries, listed, now, self.session.wall(), self.indicators())
        if record is not None:
            self.spawn(self._end_dropped_call(record))
        self.publish(True, fresh=True)
        for listener in list(self.clcc_listeners):
            try:
                listener(listed)
            except Exception as error:
                log.error("a call list listener failed (%s)", type(error).__name__)
        return listed

    def indicators(self):
        """(call, callsetup, callheld) as of the list applied last."""
        t = self.tracker
        return (t.call_ind, t.callsetup_ind, t.callheld_ind)

    def publish(self, ok=None, *, fresh=False):
        """Store a snapshot. Only a real CLCC apply (`fresh=True`) sets the ok flag and the time; any other
        publish (READY, a CLIP) reuses the last ones, so it can never turn an unread list into an ok one."""
        if fresh:
            self.last_ok, self.last_taken = bool(ok), self.now()
        elif self.last_taken is None:
            self.last_taken = self.now()
        calls = self.tracker.calls()
        if self.chup_at is not None and self.now() - self.chup_at <= HANGUP_GHOST_WINDOW:
            # After our own accepted AT+CHUP a call it was aimed at, missing from the list, is gone, not flickering:
            # a ghost here made the service's decline retry hang up a call that was already over (CallGone after a
            # good decline). Any other call keeps its ghost, and so does every call when the CHUP was refused.
            calls = tuple(c for c in calls if c.listed or c.serial not in self.chup_serials)
        snap = CallSnapshot.make(calls, self.last_taken, self.epoch, self.last_ok)
        self.session._store(snap, self.ready, self.degraded)

    async def fresh_calls(self, cap=1.0):
        """A fresh CLCC for audio code: None when the channel is busy, or on any trouble within `cap` seconds.
        Never queues behind an acting command."""
        if self.channel is None or not self.channel.idle or self.degraded or not self.slc_done:
            return None     # not during the SLC: a list applied there binds records to a serial new_epoch then replaces (P-F4)

        async def body(tx):
            return await tx.clcc()

        try:
            return await asyncio.wait_for(self.channel.run(macloop.Job(False), body), cap)
        except Exception:
            return None

    async def _end_dropped_call(self, record):
        """The link-loss rules (spec 5.4): the first list of this link showed the call a LossRecord is about. Read a
        fresh list and write the one AT+CHUP only if the record may still be ended on it (calls.LossRecord.may_end)."""
        async def body(tx):
            await tx.clcc()                       # judges every record again on the fresh list
            if record not in self.book.losses:
                return                            # the call is gone
            if not record.may_end(self.last_rows, self.now(), self.session.wall(), self.indicators()):
                record.report_only = True
                return
            record.written = True                 # claimed before the write: a cut after it is never retried
            serials = {record.serial} if record.serial is not None else ()
            self.chup_at, self.chup_serials, self.chup_inflight = self.now(), frozenset(serials), True
            self.arm_excuse()
            try:
                await tx.send("AT+CHUP", acting=True)
            except BaseException:
                record.written = tx.written
                self.clear_hangup()                                   # a refused or cut hang-up excuses nothing
                raise
            finally:
                self.chup_inflight = False
            log.info("ended an agent's call that survived a link drop")

        try:
            await self.channel.run(macloop.Job(True), body)
        except Exception as error:
            log.warning("could not end a surviving call (%s)", type(error).__name__)
            if not (self.closing or self.tripped is not None or self.ended.is_set()):
                record.report_only = True         # this link will not try again; a cut-off link leaves it to the next
        finally:
            self.session._sync()
            self.request_refresh()

    async def _refresher_loop(self):
        """Coalesced CLCC reads: at most one per 0.2 s; every 1 s while a call exists, 10 s when idle."""
        loop = asyncio.get_running_loop()
        last = -1e9
        retry = False
        while not self.closing:
            if retry:
                delay = REFRESH_RETRY
            elif any(not c.listed for c in self.tracker.calls()):
                delay = REFRESH_GHOST          # a call is on its way out: confirm quickly (two reads drop it)
            elif not self.last_ok:
                delay = REFRESH_RETRY          # the last list was never consistent: keep asking
            elif (self.tracker.calls() or self.tracker.callsetup_ind not in (None, 0)
                  or self.tracker.call_ind not in (None, 0)):
                delay = REFRESH_BUSY
            else:
                delay = REFRESH_IDLE
            if self.channel.resync_needed:
                delay = min(delay, REFRESH_MIN_GAP)
            if not self.refresh_event.is_set() or retry:
                try:
                    await asyncio.wait_for(self.refresh_event.wait(), delay)
                except asyncio.TimeoutError:
                    pass
            self.refresh_event.clear()
            retry = False
            wait = last + REFRESH_MIN_GAP - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            if self.closing or self.ended.is_set():
                return
            last = loop.time()

            async def body(tx):
                return await tx.clcc()

            try:
                await self.channel.run(macloop.Job(False), body)
            except CallListInconsistent:
                retry = True
            except BackendBusy:
                retry = True          # busy or settling after a timeout: try again shortly
            except (BackendNotReady, GuardTripped):
                if self.closing or self.ended.is_set():
                    return
                retry = True
            except PhoneRefused:
                self.publish(False)
                retry = True
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.error("the call list refresher failed (%s)", type(error).__name__)
                self.trip("call list refresher failed")
                return

    # ----- the epoch -----

    async def run(self):
        """Bring the link up and hold it. Only ever leaves by raising (LinkEnded, UsbFault, or a cancellation)."""
        env = self.env
        env.on_dlc = self.on_dlc
        try:
            connection, direction = await establish(self.device, self.address)
        except asyncio.CancelledError:
            raise
        except EstablishFailed as error:
            raise LinkEnded("lost", str(error)) from None
        except Exception as error:
            raise self._lost_or(error, "no connection to the phone") from None
        self.connection, self.direction = connection, direction
        env.set_connection(connection)
        connection.on("disconnection", self._on_disconnection)
        connection.on("sco_request", self._on_sco_request)
        if connection.handle not in self.device.connections:
            self._on_disconnection()
            raise self._ended_error()

        await env.enter(lifecycle.SECURING)
        try:
            await self._step(self.session.secure(connection), SECURE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except LinkEnded:
            raise
        except asyncio.TimeoutError:
            raise LinkEnded("lost", "securing the link timed out") from None
        except Exception as error:
            problem = self._lost_or(error, "the link could not be authenticated and encrypted", kind="auth")
            raise problem from None

        await env.enter(lifecycle.HF_CHANNEL)
        await self._open_channel()
        await env.enter(lifecycle.SLC)
        await self._start_hf()
        self.ready = self.was_ready = True
        await env.ready()
        self.publish(True)
        try:
            self.session.sco_handler.on_link_up(self)
        except Exception as error:
            log.error("the audio handler failed (%s)", type(error).__name__)
            self.trip("audio handler failed")
        await self.ended.wait()
        raise self._ended_error()

    async def _open_channel(self):
        """Whoever opened the link opens the hands-free channel. Wait for the phone's channel only when the PHONE
        opened the link; otherwise (or after the wait) open ours."""
        from bumble import rfcomm

        dlc = None
        try:
            if self.direction == "incoming":
                dlc = await self._step(asyncio.shield(self.dlc_future), DLC_WAIT)
            elif self.dlc_future.done():
                dlc = self.dlc_future.result()
        except asyncio.TimeoutError:
            pass
        except LinkEnded:
            raise
        if dlc is None:
            try:
                found = await self._step(hfp.find_ag_sdp_record(self.connection), OPEN_STEP_TIMEOUT)
                if found is None:
                    raise LinkEnded("lost", "the phone offers no hands-free audio gateway record")
                mux = await self._step(rfcomm.Client(self.connection).start(), OPEN_STEP_TIMEOUT)
                dlc = await self._step(mux.open_dlc(found[0]), OPEN_STEP_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                raise self._lost_or(error, "the hands-free channel could not be opened") from None
        self.dlc = dlc

    async def _start_hf(self):
        hf = self.hf = ServiceHf(self.dlc, self.session.hf_config_factory(), clock=self.now)
        hf.on_fail, hf.chup_gate, hf.on_chup_write = self._hf_failed, self._chup_on_trip, self._guard_chup_written
        hf.on_indicator, hf.on_ring, hf.on_clip, hf.on_terminal = (
            self._hf_indicator, self._hf_ring, self._hf_clip, self._hf_terminal)
        self.channel = AtChannel(hf, current=self.current, apply_clcc=self.apply_clcc, on_trip=self.trip,
                                 **self.session.channel_options).start()
        try:
            await self._step(hf.initiate_slc(), SLC_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise self._lost_or(error, "the hands-free setup failed") from None
        self.slc_done = True
        self.degraded = not hf.supports_ag_feature(hfp.AgFeature.ENHANCED_CALL_STATUS)
        self._unsolicited = self.spawn(hf.run_unsolicited())
        self._unsolicited.add_done_callback(self._unsolicited_done)
        self.tracker.new_epoch()
        self.tracker.note_indicators(call=hf.indicator(hfp.AgIndicator.CALL),
                                     callsetup=hf.indicator(hfp.AgIndicator.CALL_SETUP),
                                     callheld=hf.indicator(hfp.AgIndicator.CALL_HELD))
        for command in ("AT+CLIP=1", "AT+VGS=15"):
            await self._plain_command(command)
        if not self.degraded:
            await self._first_calls()
        if not self.degraded:
            self._refresher = self.spawn(self._refresher_loop())

    async def _plain_command(self, command):
        """A non-acting setup command. ERROR is tolerated (the CLCC carries the numbers anyway)."""
        async def body(tx):
            await tx.send(command, acting=False)

        try:
            await self._step(self.channel.run(macloop.Job(False), body), SLC_TIMEOUT)
        except PhoneRefused:
            log.warning("the phone refused a setup command")
        except asyncio.TimeoutError:
            self.trip("a setup command timed out", timeout=True)
            raise await self._settle("a setup command timed out") from None
        except asyncio.CancelledError:
            raise
        except (GuardTripped, BackendBusy, BackendNotReady):
            raise await self._settle("the link failed during setup") from None

    async def _first_calls(self):
        """The first AT+CLCC of the epoch: whatever it lists is preexisting. A CLCC the phone refuses (ERROR)
        means a degraded READY: no call list, every acting method refuses."""
        async def body(tx):
            return await tx.clcc()

        for attempt in range(INITIAL_CLCC_TRIES):
            try:
                await self._step(self.channel.run(macloop.Job(False), body), SLC_TIMEOUT)
                return
            except CallListInconsistent:
                await asyncio.sleep(REFRESH_RETRY)
            except PhoneRefused:
                self.degraded = True
                log.warning("the phone gives no call list; ready without call control")
                return
            except asyncio.TimeoutError:
                self.trip("the first call list timed out", timeout=True)
                raise await self._settle("the first call list timed out") from None
            except asyncio.CancelledError:
                raise
            except (GuardTripped, BackendBusy, BackendNotReady):
                raise await self._settle("the link failed during setup") from None
        log.warning(CALL_SECONDS_NOTE)    # READY anyway: get_calls raises until the refresher reads it consistently

    def _unsolicited_done(self, task):
        """The HF unsolicited loop ended for any reason while the link is live: a guard trip (spec 3.4)."""
        if self.closing or self.ended.is_set():
            return
        # A channel the phone closed is not a guard failure: the ACL usually follows, so give it the grace a
        # timeout gets. A guard failure (hf.failure set) has already tripped through on_fail.
        self.trip("the hands-free loop ended", timeout=self.hf is not None and self.hf.failure is None)

    async def cleanup(self):
        """Always runs, also after a cancellation. Budget: under SESSION_CLEANUP_TIMEOUT (11 s) in total."""
        self.note_loss()
        self.closing = True
        self.ready = False
        self.session._set_ready(False)
        for timer in self._timers:
            timer.cancel()
        if self.channel is not None:
            self.channel.close("the phone link ended")
        tasks = [t for t in self._tasks]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=TASKS_STOP_TIMEOUT)
        if self.channel is not None:
            try:
                await asyncio.wait_for(self.channel.stop(), TASKS_STOP_TIMEOUT)
            except Exception as error:
                log.warning("the call channel did not stop cleanly (%s)", type(error).__name__)
        if self.hf is not None and self.hf.chup_sent and self.dlc is not None and not self.acl_down:
            try:
                await asyncio.wait_for(self.dlc.drain(), CHUP_DRAIN_TIMEOUT)    # let the hang-up leave first
            except Exception as error:
                log.warning("the hang-up did not drain before the disconnect (%s)", type(error).__name__)
        try:
            await asyncio.wait_for(self.session.sco_handler.teardown(self), SCO_DOWN_TIMEOUT)
        except Exception as error:
            log.warning("audio teardown did not finish cleanly (%s)", type(error).__name__)
        self.env.on_dlc = None
        connection = self.connection
        if connection is not None and not self.acl_down and connection.handle in self.device.connections:
            try:
                await asyncio.wait_for(connection.disconnect(), ACL_DISCONNECT_TIMEOUT)
            except asyncio.TimeoutError:
                raise UsbFault("the ACL disconnect timed out") from None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning("the ACL disconnect failed (%s)", type(error).__name__)


async def _quiet(awaitable):
    try:
        await awaitable
    except Exception:
        pass


# ----- the session object -----


class BtSession:
    """The `session_fn` for LinkManager, plus the call operations and the thread-safe read side.

    One instance per process. `tracker` and `book` live across epochs (the claim book carries the end-only
    claims over a link loss; the tracker is cleared at every SLC). `clock` (monotonic) is what `taken_at` uses.
    """

    def __init__(self, *, sco_handler=None, secure=None, hf_config_factory=service_hf_configuration, gate=None,
                 channel_options=None, tracker=None, book=None, wall=time.time):
        self.sco_handler = sco_handler if sco_handler is not None else RejectAllScoHandler()
        self._secure = secure
        self.hf_config_factory = hf_config_factory
        self.gate = gate
        self.channel_options = dict(channel_options or {})
        self.tracker = tracker if tracker is not None else callsmod.CallTracker()
        self.book = book if book is not None else callsmod.ClaimBook()
        self.clock = None
        self.wall = wall                # the wall clock; the loss window holds on it too (a sleeping Mac stops `clock`)
        self._link = None
        self._snap_lock = threading.Lock()
        self._snapshot = None
        self._losses = ()               # book.loss_times(): what the status and the reconnect cap derive from
        self._fatal = False             # the manager went FATAL: every record is reported with the fixed reason
        self._fatal_claim = False       # ... and a claimed call was up on the live link, hang-up not confirmed
        self._fatal_hangup_result = None  # {"confirmed", "after_s"} once a USB-fault hang-up was decided, else None
        self._ready = False
        self._degraded = False

    async def secure(self, connection):
        if self._secure is not None:
            return await self._secure(connection)
        from probe import stages        # imported late: it needs the probe path and Bumble
        return await stages.secure_link(connection)

    # ----- thread-safe read side -----

    def _store(self, snap, ready, degraded):
        with self._snap_lock:
            self._snapshot, self._ready, self._degraded = snap, ready, degraded
            self._losses = self.book.loss_times()

    def _sync(self):
        with self._snap_lock:
            self._losses = self.book.loss_times()

    def _set_ready(self, ready):
        with self._snap_lock:
            self._ready = ready

    def snapshot_state(self):
        """(CallSnapshot or None, ready, degraded), consistent. Feed it to calls.snapshot_problem(...)."""
        with self._snap_lock:
            return self._snapshot, self._ready, self._degraded

    def reconnect_cap(self, now):
        """The longest the manager may wait between connection attempts right now, or None: while a record is inside
        its window on both clocks (support item C). Derived from the records' first-seen loss times."""
        wall = self.wall()
        with self._snap_lock:
            losses = self._losses
        return STRANDED_RECONNECT_MAX if any(not callsmod.window_over(a, w, now, wall) for a, w in losses) else None

    def note_fatal(self):
        """Loop thread, whenever the manager goes FATAL in any state (also during a reconnect or a shutdown): every
        record is reported with the fixed reason, and so is a claimed call up on the live link until its hang-up is confirmed."""
        link = self._link
        with self._snap_lock:
            self._fatal = True
            self._fatal_claim = link is not None and link._claimed_sole_call()

    def begin_fatal_hangup(self, send=True, gone=None):
        """Loop thread, USB-class FATAL. None when no claimed live call is up on a live link. Otherwise a coroutine that
        writes the one AT+CHUP; it writes nothing (the report from note_fatal stands) when the device is gone, the last
        list was not valid, or a hang-up of ours for this call is out. `gone()` is asked again at the moment of writing."""
        link = self._link
        if (link is None or link.closing or link.ended.is_set() or link.acl_down or not link.ready
                or link.degraded or link.channel is None or link.hf is None or link.hf.failure is not None
                or not link._claimed_sole_call()):
            return None
        serial = link.tracker.calls(listed_only=True)[0].serial
        send = send and link.last_ok and not link.hangup_out() and link._chup_allowed()
        job = link.seal_for_fatal()         # latched before anything else can be admitted
        return self._fatal_hangup(link, job, send, gone, serial)

    def _note_fatal_hangup(self, confirmed, after_s):
        """What status shows once the link is stopped for good: the call list can no longer be read, so the service's
        last view of the call is only a memory, and this says how its hang-up ended."""
        with self._snap_lock:
            self._fatal_hangup_result = {"confirmed": bool(confirmed), "after_s": after_s}

    async def _fatal_hangup(self, link, job, send, gone, serial):
        if not send:
            self._note_fatal_hangup(False, None)           # a call was claimed but nothing was written
            return
        started = time.monotonic()
        try:
            confirmed = await link.fatal_hangup(job, lifecycle.FATAL_HANGUP_TIMEOUT, gone)
        except Exception as error:
            log.warning("the hang-up before the USB shutdown failed (%s)", type(error).__name__)
            self._note_fatal_hangup(False, round(time.monotonic() - started, 2))
            return
        self._note_fatal_hangup(confirmed, round(time.monotonic() - started, 2))
        # The hardware session writes this number down: a phone slower than FATAL_HANGUP_TIMEOUT leaves orphaned_call yes
        # although the call may be gone.
        log.info("the hang-up before the USB shutdown was %s after %.2f s",
                 "confirmed" if confirmed else "not confirmed", time.monotonic() - started)
        if confirmed:
            self.book.discard(self.book.claim_for(serial))
            with self._snap_lock:
                self._fatal_claim = False

    def status_extras(self):
        with self._snap_lock:
            reported = bool(self._losses) or self._fatal_claim
            snap = self._snapshot
            now = (self.clock or time.monotonic)()
            if snap is None:
                view = "none"
            elif callsmod.snapshot_problem(snap, now, ready=self._ready, degraded=self._degraded) is None:
                view = "current"
            else:
                view = f"stale since {max(0, int(now - snap.taken_at))} s"
            return {"orphaned_call": reported, "degraded": self._degraded, "call_view": view,
                    "orphaned_reason": FATAL_ORPHAN_TEXT if self._fatal and reported else "",
                    "fatal_hangup": dict(self._fatal_hangup_result) if self._fatal_hangup_result else None}

    # ----- the session function -----

    async def __call__(self, env):
        self.clock = env.mgr.clock
        link = self._link = Link(self, env)
        self.tracker.new_epoch()        # nothing of the last epoch is visible while this one sets up (the audio handler reads it)
        try:
            await link.run()
        finally:
            env.cleaning = True         # from here the manager waits for the cleanup and never cancels it again
            try:
                await link.cleanup()
            finally:
                self._finish(link)

    def _finish(self, link):
        self._link = None
        link.note_loss()
        self.book.on_link_lost(*link.lost_at, link.loss_view)      # idempotent; stamped when the loss was first seen
        with self._snap_lock:
            self._ready = False
        self._sync()

    @property
    def link(self):
        return self._link

    # ----- operations (loop thread; each takes the caller's Job) -----

    def _need(self):
        link = self._link
        if link is None or not link.ready or not link.current():
            raise BackendNotReady("the phone link is not ready")
        if link.degraded:
            raise BackendNotReady("the phone gives no call list")
        return link

    @staticmethod
    def _claim_failed(book, claim, tx, error):
        """An exception between the claim and the answer: before the write the claim never existed; after it the
        claim stays (the bytes may have left)."""
        if not tx.sent:
            book.discard(claim)

    async def dial(self, job, number):
        command = atmod.dial_command(number)          # DialRefused before anything else; nothing sent
        link = self._need()
        book = link.book

        async def body(tx):
            calls = await tx.clcc()
            if calls:
                raise BackendBusy("a call is up on the phone; nothing was sent")
            claim = book.add_dial(number, link.now())
            try:
                await tx.send(command, acting=True)
            except PhoneRefused:
                book.discard(claim)
                raise atmod.DialRefused("the phone refused the dial") from None
            except TimeoutError:
                raise                                  # the claim is kept: the call may be dialing
            except BaseException:
                self._claim_failed(book, claim, tx, None)
                raise
            # As in answer(): a late OK after the caller was told "unknown" must not make the call ours for audio.
            with job.lock:
                if not job.expired:
                    book.confirm(claim, link.now())
                    job.settled = True                 # submit now treats this job as finished, never expired

        try:
            return await link.channel.run(job, body)
        finally:
            link.request_refresh()

    async def answer(self, job, path):
        link = self._need()
        book = link.book

        async def body(tx):
            calls = await tx.clcc()
            call = next((c for c in calls if c.path == path), None)
            decision = callsmod.decide("answer", call, calls, book, link.now())
            if not decision.allowed:
                raise decision.error("answer")
            claim = book.add_answer(call, link.now())
            try:
                await tx.send("ATA", acting=True)
            except PhoneRefused:
                book.discard(claim)
                raise callsmod.AnswerRefused("the phone refused to answer") from None
            except TimeoutError:
                book.release_only(claim)               # the call may be answered; we may not use its audio
                raise
            except BaseException:
                self._claim_failed(book, claim, tx, None)
                raise
            # The caller's window may have ended while ATA was in flight: the service then released the call
            # (rule two), so a late OK must not make it ours. The check and the confirm are one step under the
            # job's lock, as the expiry is.
            with job.lock:
                if job.expired:
                    book.release_only(claim)
                else:
                    book.confirm(claim, link.now())
                    job.settled = True                 # submit now treats this job as finished, never expired

        try:
            return await link.channel.run(job, body)
        finally:
            link.request_refresh()

    async def answer_given_up(self, job, path):
        """The service released the call at `path` after ATA OK (not active in time): its answer claim becomes
        release-only, as after an ATA timeout. Local only: no AT command, and it works on a link that is not
        ready (the claim book is still the one audio decisions read)."""
        link = self._link
        return link is not None and link.book.give_up_answer(path)

    async def hangup(self, job, path):
        link = self._need()

        async def body(tx):
            calls = await tx.clcc()
            call = next((c for c in calls if c.path == path), None)
            now = link.now()
            decision = callsmod.decide("hangup", call, calls, link.book, now, hidden_ok=link.gate.allows_decline(now))
            if not decision.allowed:
                raise decision.error("hangup")
            await self._chup_marked(tx, link, now, {call.serial} if call is not None else ())

        try:
            return await link.channel.run(job, body)
        finally:
            link.request_refresh()

    async def hangup_all(self, job):
        link = self._need()

        async def body(tx):
            calls = await tx.clcc()
            decision = callsmod.decide("hangup_all", None, calls, link.book, link.now())
            if not decision.allowed:
                raise decision.error("hangup_all")
            await self._chup_marked(tx, link, link.now(), {c.serial for c in calls if c.listed})

        try:
            return await link.channel.run(job, body)
        finally:
            link.request_refresh()

    async def _chup_marked(self, tx, link, now, serials):
        """Send AT+CHUP with the marker set (an audio link may drop before the OK arrives) and clear it on every
        failure path: a refused, timed-out, tripped or cancelled CHUP excuses nothing."""
        link.chup_at, link.chup_serials, link.chup_inflight = now, frozenset(serials), True
        link.arm_excuse()
        try:
            await self._chup(tx, on_write=lambda: link.mark_chup_written(serials))
        except BaseException:
            link.clear_hangup()
            raise
        finally:
            link.chup_inflight = False

    @staticmethod
    async def _chup(tx, on_write=None):
        try:
            await tx.send("AT+CHUP", acting=True, on_write=on_write)
        except PhoneRefused:
            raise callsmod.HangupRefused("the phone refused to end the call") from None

    async def send_tone(self, job, digit, path=None):
        command = atmod.vts_command(digit)              # DisallowedAtCommand before anything else
        link = self._need()

        async def body(tx):
            calls = await tx.clcc()
            call = next((c for c in calls if c.path == path), None) if path else (calls[0] if len(calls) == 1 else None)
            decision = callsmod.decide("send_tone", call, calls, link.book, link.now())
            if not decision.allowed:
                raise decision.error("send_tone")
            try:
                await tx.send(command, acting=True)
            except PhoneRefused:
                raise callsmod.ToneRefused("the phone refused the tone") from None

        try:
            return await link.channel.run(job, body)
        finally:
            link.request_refresh()
