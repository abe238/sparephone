"""The hands-free side of the Mac backend: `ServiceHf` (a hardened HfProtocol) and `AtChannel` (one AT job at a time).

Imports Bumble and the probe, so nothing outside `sparephone/macbt/` and `sparephone/backend_bumble.py` may import
this module at module level. Spec sections 4.1 to 4.6.

* `ServiceHf` vets EVERY line from the phone before anything else touches it, routes status codes and data codes
  by exact rule, never uses Bumble's `run()` or `handle_unsolicited`, and keeps the late-reply quarantine.
* `AtChannel` runs jobs (a CLCC read, a decision, an acting command) with no other job in between, checks the
  three pre-write conditions, moves the caller's `Job` to SENT immediately before the acting write, and turns
  timeouts into the right outcome (quarantine, retry once, trip).

Every exception text here is fixed. Peer bytes never appear in one.
"""
import asyncio
import collections
import logging
import re
import time

from . import at as atmod
from . import runtime
from .loop import SENT, BackendBusy, BackendNotReady

runtime.add_probe_path()
from probe import hf as probe_hf  # noqa: E402  (puts the vendored Bumble tree on sys.path)
from bumble import hfp  # noqa: E402

log = logging.getLogger("sparephone.macbt")

# ----- spec 4.5 -----

QUEUE_SIZE = 8
RECENT_CHUNKS = 8
QUARANTINE_SECONDS = 5.0
CLCC_RETRY_DELAY = 1.0
# (command prefix, seconds per line, seconds in total). The first prefix that matches wins.
DEADLINES = (
    ("AT+CLCC", 2.0, 3.0),        # 1 and 2 at first; a ringing iPhone took just over 1 s on the first live call
    ("ATD", 3.0, 4.0),
    ("ATA", 2.0, 3.0),
    ("AT+CHUP", 2.0, 3.0),
    ("AT+VTS", 2.0, 3.0),
    ("AT+CLIP=1", 2.0, 3.0),
    ("AT+VGS", 2.0, 3.0),
)
DEFAULT_DEADLINE = (1.0, 4.0)
QUARANTINE_COMMANDS = ("ATD", "ATA", "AT+CHUP", "AT+VTS")   # a late status code may still come for these

_CALL_INDICATORS = (hfp.AgIndicator.CALL, hfp.AgIndicator.CALL_SETUP, hfp.AgIndicator.CALL_HELD)
_BRSF = re.compile(rb"[0-9]{1,5}")
_KNOWN_STATUS = frozenset(hfp.STATUS_CODES)


# ----- exceptions (all refusals unless noted; texts are fixed) -----


class GuardTripped(RuntimeError):
    """The session was reset by a safety check. Nothing was sent."""
    before_push = True
    refusal_reason = "the phone link was reset by a safety check; nothing was sent"

    def __init__(self, what=""):
        super().__init__(what or self.refusal_reason)


class PhoneRefused(RuntimeError):
    """The phone answered an AT command with ERROR (or another status code). `status` is one of the known
    status code names, never peer text."""

    def __init__(self, status="ERROR"):
        self.status = status if status in _KNOWN_STATUS else "ERROR"
        super().__init__(f"the phone answered {self.status}")
        self.refusal_reason = f"the phone answered {self.status}"


class CallListInconsistent(BackendBusy):
    """The call list contradicts the phone's own indicators. Nothing was sent; re-read in 0.3 s."""
    refusal_reason = "the call list does not match the phone's indicators; nothing was sent"

    def __init__(self):
        super().__init__(self.refusal_reason)


_VALUE = re.compile(rb"([0-9]{1,4})(?:-([0-9]{1,4}))?")


def _parse_supported(params):
    """The +CIND test response as a list of value sets, or None when its shape is not the plain one (the
    probe's cind_response_ok then trips the guard)."""
    try:
        out = []
        for indicator in params:
            values = set()
            for text in indicator[1]:
                match = _VALUE.fullmatch(text)
                low, high = int(match.group(1)), int(match.group(2) or match.group(1))
                if high - low > probe_hf.CIND_MAX_RANGE:
                    return None
                values.update(range(low, high + 1))
            out.append(values)
        return out or None
    except Exception:
        return None


def deadline_for(cmd, table=DEADLINES):
    for prefix, per_line, total in table:
        if cmd.startswith(prefix):
            return per_line, total
    return DEFAULT_DEADLINE


def service_hf_configuration():
    """Spec 4.2: the probe's CVSD-only set plus caller-id presentation and enhanced call status. No codec
    negotiation, no three-way calling, nothing that makes HfProtocol send a command off the allowlist."""
    base = probe_hf.hf_configuration("cvsd")
    features = list(base.supported_hf_features) + [hfp.HfFeature.CLI_PRESENTATION_CAPABILITY,
                                                  hfp.HfFeature.ENHANCED_CALL_STATUS]
    return hfp.HfConfiguration(supported_hf_features=features, supported_hf_indicators=[],
                               supported_audio_codecs=[hfp.AudioCodec.CVSD])


# ----- the hardened protocol object -----


class ServiceHf(probe_hf.HardenedHf):
    """HardenedHf for the service: a wider allowlist, a full line vet, exact routing, no run().

    Callbacks (all optional, all called inside try/except: a raising listener trips the guard):
      on_fail(reason)       the guard tripped (first time only)
      on_indicator(state)   a +CIEV was validated and applied
      on_ring()             RING
      on_clip(info)         a validated +CLIP (atmod.ClipInfo)
      on_terminal(code)     BUSY, NO CARRIER, NO ANSWER, DELAYED or BLACKLISTED with no ATD pending
    chup_gate() -> bool     whether the guard may write AT+CHUP when it trips (the session's chup_on_trip)
    """

    check = staticmethod(atmod.check_service_at)

    def __init__(self, dlc, configuration, *, clock=time.monotonic):
        self.clock = clock
        self.on_fail = self.on_indicator = self.on_ring = self.on_clip = self.on_terminal = None
        self.chup_gate = None
        self.on_chup_write = None       # callable(): the guard is about to write its own AT+CHUP (the session notes it per claim)
        self.pre_write = None           # callable(cmd): asked under the command lock right before a command's bytes leave; raises to refuse
        self._pending_command = None
        self.call_events = 0            # RING and call-related +CIEV, counted at READ time (the abort rule)
        self.counts = collections.Counter()
        self.supported = None           # per indicator, the set of values the phone said it may report
        self._clcc_seen = set()
        self._quarantine_until = 0.0
        self._late_allowed = 0
        # The expired AT+CLCC (4.6): "drain" discards its remaining rows and its one status code; "watch" means the
        # retry was written before that status code arrived, so any further CLCC line or status code with nothing
        # pending marks the retry's reply as possibly mixed with the old one.
        self.clcc_phase = None
        self.clcc_lines = 0             # lines of the expired reply read since the drain began
        self.clcc_mixed = False
        self.clcc_done = None           # asyncio.Event, set when the expired reply's status code is read
        self.call_events_applied = 0    # call_events when the last AT+CLCC applied was started (chup_gate reads it)
        self._drain_seen = set()
        self._recent = collections.deque(maxlen=RECENT_CHUNKS)   # shapes only, for the trip report
        super().__init__(dlc, configuration)

    # The base constructor assigns hangup_on_fail = False and its _fail() sends AT+CHUP when it is truthy. Here
    # the session decides, at the moment of the trip, whether that is allowed (confirmed sole owned call).
    @property
    def hangup_on_fail(self):
        gate = self.chup_gate
        if gate is None:
            return False
        try:
            return bool(gate())
        except Exception:
            return False

    @hangup_on_fail.setter
    def hangup_on_fail(self, _value):
        pass

    def send_chup_once(self):
        """The guard's own AT+CHUP: the session is told first, so the claim it targets is marked as hung up on whatever
        happens to the link next (a repeat on the next link could end a call that is no longer ours)."""
        if self.chup_sent:
            return
        if self.on_chup_write is not None:
            try:
                self.on_chup_write()
            except Exception:
                pass
        super().send_chup_once()

    # The base class assigns pending_command inside Bumble's command lock, immediately before it writes the command:
    # that is the one place a last check can sit between "the lock is mine" and "the bytes are out".
    @property
    def pending_command(self):
        return self._pending_command

    @pending_command.setter
    def pending_command(self, value):
        if value is not None and self.pre_write is not None:
            self.pre_write(value)
        self._pending_command = value

    # ----- quarantine (4.6) -----

    def enter_quarantine(self, seconds):
        """After an ATD, ATA, AT+CHUP or AT+VTS timed out: exactly one late status code is tolerated."""
        self._quarantine_until = self.clock() + seconds
        self._late_allowed = 1

    @property
    def quarantine_open(self):
        return self.clock() < self._quarantine_until

    def begin_clcc_drain(self):
        """After an AT+CLCC timeout: its late rows and its one status code are read and discarded."""
        self.clcc_phase, self.clcc_lines, self.clcc_mixed = "drain", 0, False
        self.clcc_done = asyncio.Event()
        self._drain_seen = set()

    def watch_clcc_retry(self):
        """The retry is about to be written and the expired reply is not finished: flag any line that follows."""
        if self.clcc_phase == "drain":
            self.clcc_phase = "watch"

    def end_clcc_drain(self):
        self.clcc_phase = None
        self.clcc_lines, self.clcc_mixed = 0, False     # nothing of this read survives into the next one

    # ----- the five hooks -----

    def _route_code(self, cmd):
        """Which data code a pending command may carry (spec 4.4); everything else carries status codes only."""
        if cmd == "AT+CLCC":
            return "+CLCC"
        if cmd in ("AT+CIND=?", "AT+CIND?"):
            return "+CIND"
        if cmd.startswith("AT+BRSF="):
            return "+BRSF"
        return None

    def _routes_status(self, cmd, code):
        if code in atmod.STATUS_CODES:        # OK, ERROR, +CME ERROR
            return True
        return code in hfp.STATUS_CODES and cmd.startswith("ATD")   # BUSY and friends answer a dial only

    def _indicator_state(self, params):
        return self.ag_indicators[int(params[0]) - 1]

    def _vet(self, raw, response):
        response.code, response.parameters = atmod.normalize(raw, response.code, response.parameters)
        code, params, pending = response.code, response.parameters, self.pending_command
        quarantine = self.clock() < self._quarantine_until and self._late_allowed > 0
        indicators = self.supported
        seen = self._clcc_seen if (pending == "AT+CLCC" and code == "+CLCC") else None
        draining = self.clcc_phase is not None and pending is None
        if draining:
            quarantine = quarantine or code in atmod.STATUS_CODES     # the expired reply's one status code
            if code == "+CLCC":
                seen = self._drain_seen                               # still vetted: duplicate index, eighth row
        reason = atmod.vet(raw, code, params, pending=pending, indicators=indicators, clcc_seen=seen,
                           quarantine=quarantine)
        if reason is not None:
            return reason
        if code == "+CIND" and pending == "AT+CIND=?":
            # Bumble's initiate_slc builds AgIndicatorState(description, index, values, 0) with the arguments in the
            # wrong order (supported_values receives the index and current_status the value set), so the real
            # supported values are kept here, from the same line, before it is consumed.
            self.supported = _parse_supported(params)
        if code == "+BRSF" and pending is not None and pending.startswith("AT+BRSF="):
            if not (isinstance(params, list) and len(params) == 1 and isinstance(params[0], bytes)
                    and _BRSF.fullmatch(params[0])):
                return "feature report malformed"
        if draining and (code == "+CLCC" or code in atmod.STATUS_CODES):
            self.clcc_lines += 1
            if self.clcc_phase == "watch":
                self.clcc_mixed = True        # the retry is already out: its reply may hold the old one's lines
            elif code != "+CLCC":
                self.clcc_phase = None        # the boundary: the expired request is finished
                self.clcc_done.set()
        elif code in atmod.STATUS_CODES and pending is None:
            self._late_allowed -= 1           # vet only let it through because the quarantine allowed one
        if code == "RING":
            self.call_events += 1
        elif code == "+CIEV":
            state = self._indicator_state(params)   # vet proved the index is in range
            state.current_status = int(params[1])   # applied now, at read time, so it orders with CLCC lines
            if state.indicator in _CALL_INDICATORS:
                self.call_events += 1
        return None

    async def execute_command(self, cmd, timeout=1.0, response_type=hfp.AtResponseType.NONE, total=None):
        self._clcc_seen = set()               # vet mutates it: one fresh set per command
        return await super().execute_command(cmd, timeout, response_type, total=total)

    def _read_at(self, data):
        self._recent.append(atmod.line_shape(data))
        super()._read_at(data)

    def _fail(self, reason):
        first = self.failure is None
        super()._fail(reason)
        if first:
            # Shapes only (letters and digits replaced), so a rejected line can be diagnosed from the log.
            pending = atmod.command_name(self.pending_command)
            log.error("guard trip detail: pending %s; last chunks from the phone, oldest first: %s",
                      pending, " | ".join(self._recent) or "none")
        if first and self.on_fail is not None:
            try:
                self.on_fail(reason)
            except Exception:
                log.error("the guard callback failed")

    # ----- helpers -----

    def indicator(self, kind):
        """Current value of an AG indicator (hfp.AgIndicator), or None when the list does not have it."""
        for state in self.ag_indicators:
            if state.indicator == kind:
                return state.current_status
        return None

    def drain(self):
        """Drop whatever is left in the response queue (a late line must never answer the next command)."""
        while not self.response_queue.empty():
            try:
                self.response_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def _notify(self, fn, *args):
        if fn is None:
            return
        try:
            fn(*args)
        except Exception as error:
            self._fail(f"handler: {type(error).__name__}")

    # ----- the unsolicited loop (Bumble's run() and handle_unsolicited are never used) -----

    async def handle_unsolicited(self):
        item = await self.unsolicited_queue.get()
        if not item:
            raise hfp.HfProtocol.HfLoopTermination()
        code, params = item.code, item.parameters
        if code == "+CIEV":
            self._notify(self.on_indicator, self._indicator_state(params))
        elif code == "RING":
            self._notify(self.on_ring)
        elif code == "+CLIP":
            self._notify(self.on_clip, atmod.parse_clip(params))
        elif code in atmod.STATUS_CODES:
            self.counts["late_status"] += 1    # tolerated by the quarantine and discarded here
        elif code in atmod.TERMINAL_CODES:
            self.counts["terminal"] += 1
            self._notify(self.on_terminal, code)
        elif code == "+BCS":
            self.counts["bcs"] += 1            # CVSD only in phase 1: ignored, never answered
        elif code in ("+VGS", "+VGM", "+BSIR"):
            self.counts["volume_or_ring_mode"] += 1
        else:
            self.counts["unhandled"] += 1

    async def run_unsolicited(self):
        """Runs until the channel closes or the guard trips. The whole body is guarded."""
        try:
            while True:
                await self.handle_unsolicited()
        except hfp.HfProtocol.HfLoopTermination:
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._fail(f"handler: {type(error).__name__}")


# ----- one job at a time -----


class AtTx:
    """What a job body sees: `clcc()` and `send()`. One per job."""

    def __init__(self, channel, job):
        self.channel, self.job = channel, job
        self.mark = None          # hf.call_events when the CLCC read began (the abort rule)
        self.sent = False         # True once the acting write was released (the job is SENT)
        self.written = False      # True once the last look before the bytes passed: they are leaving now

    async def clcc(self):
        """A fresh AT+CLCC, folded into the tracker. Returns the listed calls (Call objects). Raises
        CallListInconsistent (a BackendBusy: nothing sent) when the list contradicts the indicators."""
        ch = self.channel
        self.mark = ch.hf.call_events
        entries = await ch._read_clcc(self.job)
        calls = ch.apply_clcc(entries) if ch.apply_clcc is not None else []
        if calls is None:
            raise CallListInconsistent()
        ch.hf.call_events_applied = self.mark     # the cached list is as new as the read began
        return calls

    async def send(self, cmd, *, acting=True, response_type=hfp.AtResponseType.NONE, before_write=None, on_write=None):
        """Write one command and wait for its status. `acting=True` releases the caller's Job to SENT
        immediately before the write and aborts first if a call event arrived since the CLCC read.

        An acting write is asked once more at the real write, under the protocol's command lock, from the same
        synchronous step that puts the bytes on the channel (a fault, a shutdown, a handset call event or an
        abandoned job in the gap between the first check and that step, a task switch away, can no longer slip
        through): the channel's pre-write conditions (guard, epoch, seal, the manager's state including STOPPING,
        the job), then no call event since the CLCC read, then `before_write()` if given; any refusal raises and
        nothing is sent. `on_write()` runs there too, once the bytes are certain to leave.
        Ceiling: a fault latched by another thread in the instructions between that look and the channel write is
        not seen (a USB fault has already failed the adapter by then)."""
        ch = self.channel
        ch._writable(self.job)
        if acting:
            if self.mark is not None and ch.hf.call_events != self.mark:
                raise BackendBusy("the call state changed; nothing was sent")
            self.job.mark_sent()
            self.sent = True
        per_line, total = ch.deadline(cmd)
        if acting or before_write is not None:
            def last_look(_cmd):
                try:
                    if acting:
                        ch._writable(self.job)
                        if self.job.expired:
                            raise BackendBusy("the caller gave up; nothing was sent")
                        if self.mark is not None and ch.hf.call_events != self.mark:
                            raise BackendBusy("the call state changed; nothing was sent")
                    if before_write is not None and not before_write():
                        raise BackendBusy("the call state changed; nothing was sent")
                except BaseException:
                    self.sent = False         # nothing left: a claim made for this write never existed
                    raise
                self.written = True
                if on_write is not None:
                    on_write()
            ch.hf.pre_write = last_look
        try:
            return await ch.hf.execute_command(cmd, per_line, response_type, total=total)
        except asyncio.TimeoutError:
            ch._after_timeout(cmd)
            raise
        except hfp.HfpProtocolError as error:
            raise PhoneRefused(error.error_name) from None
        finally:
            ch.hf.pre_write = None
            ch.hf.drain()


class AtChannel:
    """A bounded queue and one worker. `current()` says whether the session epoch is still alive;
    `apply_clcc(entries)` folds a CLCC result in and returns the listed calls, or None when it contradicts the
    indicators; `on_trip(reason, timeout)` asks the session to end the link as a guard trip."""

    def __init__(self, hf, *, current=lambda: True, apply_clcc=None, on_trip=None, deadlines=DEADLINES,
                 quarantine_seconds=QUARANTINE_SECONDS, retry_delay=CLCC_RETRY_DELAY):
        self.hf, self.current, self.apply_clcc = hf, current, apply_clcc
        self.on_trip = on_trip or (lambda reason, timeout=False: None)
        self.deadlines, self.quarantine_seconds, self.retry_delay = deadlines, quarantine_seconds, retry_delay
        self._queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._worker_task = None
        self._current = None
        self.failed = None            # a fixed reason once closed or tripped
        self._sealed = None           # (the one job still admitted, a fixed reason): set by seal()
        self.resync_needed = False    # set by a quarantine: the next read must be an AT+CLCC

    def deadline(self, cmd):
        return deadline_for(cmd, self.deadlines)

    def start(self):
        if self._worker_task is None:
            self._worker_task = asyncio.ensure_future(self._worker())
        return self

    @property
    def idle(self):
        return self._current is None and self._queue.empty()

    # ----- admission -----

    def seal(self, job, reason):
        """After a USB fault: from now on only `job` is admitted. Every queued job is
        rejected at once (BackendNotReady, nothing sent). The one running now is NOT cancelled (a cancelled AT+CLCC
        leaves its reply unread and the guard would read it as a stray status); instead `_writable` refuses it any
        further write, so nothing but `job` writes after the fault. Safe to call twice."""
        if self._sealed is None:
            self._sealed = (job, reason)
        self._reject_queued(reason)

    def _reject_queued(self, reason):
        while True:
            try:
                _job, _body, fut = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not fut.done():
                fut.set_exception(BackendNotReady(reason))

    @property
    def sealed(self):
        return self._sealed is not None

    def _problem(self, job, admitting):
        """Why `job` may not be queued or may not write now, or None. Only admission asks about a quarantine: a job
        already running is let finish its own read (the three pre-write conditions, 4.5, are the rest)."""
        if self._sealed is not None and job is not self._sealed[0]:
            return BackendNotReady(self._sealed[1])
        if self.failed is not None:
            return BackendNotReady(self.failed)
        if self.hf.failure is not None:
            return GuardTripped()
        if not self.current():
            return BackendNotReady("the phone link ended; nothing was sent")
        if admitting and self.hf.quarantine_open:
            return BackendBusy("the phone link is settling after a timeout; nothing was sent")
        if job.abandoned:
            return BackendBusy("the caller gave up; nothing was sent")
        return None

    async def run(self, job, body):
        """Queue `body(tx)` and return its result. Raises a refusal (nothing sent) for a full queue, a failed
        session, a quarantine or an abandoned job."""
        problem = self._problem(job, True)
        if problem is not None:
            raise problem
        fut = asyncio.get_running_loop().create_future()
        try:
            self._queue.put_nowait((job, body, fut))
        except asyncio.QueueFull:
            raise BackendBusy("the phone link is busy; nothing was sent") from None
        return await fut

    def _writable(self, job):
        """The pre-write conditions (4.5): no guard failure, the epoch is current, the job is not abandoned.
        After a seal only the sealed job may write, whatever else is still running."""
        problem = self._problem(job, False)
        if problem is not None:
            raise problem

    # ----- the worker -----

    async def _worker(self):
        while True:
            job, body, fut = await self._queue.get()
            if fut.done():
                continue
            problem = self._problem(job, True)
            if problem is not None:
                fut.set_exception(problem)
                continue
            task = self._current = asyncio.ensure_future(body(AtTx(self, job)))
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                task.cancel()
                if not fut.done():
                    fut.set_exception(self._cancelled_error(job))
                raise
            finally:
                self._current = None
            if fut.done():
                continue
            if task.cancelled():
                fut.set_exception(self._cancelled_error(job))
            elif task.exception() is not None:
                fut.set_exception(task.exception())
            else:
                fut.set_result(task.result())

    @staticmethod
    def _cancelled_error(job):
        """A cancelled job is never a refusal once the acting bytes may have left."""
        if job.acts and job.state == SENT:
            return TimeoutError("the link ended while the command was in flight; it may have been sent")
        return BackendNotReady("the phone link ended; nothing was sent")

    def close(self, reason):
        """No more jobs: every queued one is rejected (BackendNotReady, nothing sent) and the running one is
        cancelled (a SENT acting job then reads as TimeoutError). Safe to call twice."""
        if self.failed is None:
            self.failed = reason
        self._reject_queued(reason)
        if self._current is not None:
            self._current.cancel()

    async def stop(self):
        self.close(self.failed or "the phone link ended")
        task, self._worker_task = self._worker_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ----- reading the call list (4.6) -----

    async def _read_clcc(self, job):
        """AT+CLCC with one retry: a timeout drains the queue, waits, and tries once more; a second timeout
        trips the guard. Returns parsed entries."""
        hf = self.hf
        per_line, total = self.deadline("AT+CLCC")
        responses = None
        try:
            for attempt in (1, 2):
                self._writable(job)
                try:
                    responses = await hf.execute_command("AT+CLCC", per_line, hfp.AtResponseType.MULTIPLE,
                                                         total=total)
                    break
                except asyncio.TimeoutError:
                    # hf._routed is a base-class private attribute of the probe's HardenedHf (mac/bumble-probe/probe/hf.py),
                    # reset per execute_command: it counts the lines routed to the command that just expired, so here it
                    # says whether any of the expired reply arrived before the deadline.
                    heard = hf._routed > 0
                    hf.drain()
                    if attempt == 1:
                        # The reply may only be late. Its rows and its one status code are read and discarded, and
                        # the retry waits for that boundary: up to retry_delay when nothing arrives, up to twice
                        # that once the reply has started. If the reply started and its status code never comes,
                        # the retry is NOT written (the old tail would answer it): the guard trips. When nothing
                        # arrived the retry goes out under watch: a late line that follows it means its reply
                        # cannot be trusted.
                        hf.begin_clcc_drain()
                        outcome = await self._await_expired_reply(heard)
                        if outcome == "stuck":
                            self.on_trip("AT+CLCC reply never finished", True)
                            raise GuardTripped("the phone stopped answering; the link is being reset") from None
                        hf.watch_clcc_retry()
                        continue
                    self.on_trip("AT+CLCC timed out twice", True)
                    raise GuardTripped("the phone stopped answering; the link is being reset") from None
                except hfp.HfpProtocolError as error:
                    raise PhoneRefused(error.error_name) from None
                finally:
                    hf.drain()
            if hf.clcc_phase == "watch":
                await asyncio.sleep(self.retry_delay)        # the old reply's tail, if any, lands in this window
                self._writable(job)
                if hf.clcc_mixed:
                    self.on_trip("AT+CLCC reply mixed with an expired one", True)
                    raise GuardTripped("the phone sent two call list replies; the link is being reset") from None
        finally:
            hf.end_clcc_drain()
        try:
            entries = [atmod.parse_clcc(r.parameters) for r in responses if r.code == "+CLCC"]
        except ValueError:
            self.on_trip("call list line malformed", False)
            raise GuardTripped("the phone sent a call list the guard refuses") from None
        self.resync_needed = False
        return entries

    async def _await_expired_reply(self, heard):
        """Wait for the expired reply's status code. Returns "done" (read), "silent" (nothing of it arrived within
        the retry delay) or "stuck" (part of it arrived and the status code did not within twice the delay)."""
        hf = self.hf
        for _ in range(2):
            try:
                await asyncio.wait_for(hf.clcc_done.wait(), self.retry_delay)
                return "done"
            except asyncio.TimeoutError:
                pass
            if not (heard or hf.clcc_lines):
                return "silent"           # nothing at all arrived: the existing retry delay is all it gets
        return "stuck"

    def _after_timeout(self, cmd):
        if cmd.startswith(QUARANTINE_COMMANDS):
            self.hf.enter_quarantine(self.quarantine_seconds)
            self.resync_needed = True
