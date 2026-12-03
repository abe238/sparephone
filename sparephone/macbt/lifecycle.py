"""The link lifecycle of the Mac backend: states, failure classes, reconnect schedule, stop paths.

`LinkManager` owns the state machine and the transport. The Bluetooth session (connection race, secure link,
DLC, SLC, call tracking) is injected as a coroutine function `session_fn(env)` that WP3 supplies; here it is
faked in tests. Bumble and the probe are imported lazily and only inside `BumbleSteps`, the thin real
implementation of the hardware steps. Nothing in this module opens a device by itself: the manager calls
`steps.open_transport` only after the arming checks passed in the backend.
"""
import asyncio
import collections
import logging
import os
import re
import threading
import time
from pathlib import Path

from . import calltrace
from . import loop as macloop
from . import runtime
from .calls import HiddenCallerGate

log = logging.getLogger("sparephone.macbt")

# ----- states (spec 3.1) -----

NO_TRANSPORT, PREFLIGHT, ADAPTER_ABSENT = "NO_TRANSPORT", "PREFLIGHT", "ADAPTER_ABSENT"
OPENING_USB, FIRMWARE, POWERED = "OPENING_USB", "FIRMWARE", "POWERED"
CONNECTING, SECURING, HF_CHANNEL, SLC, READY = "CONNECTING", "SECURING", "HF_CHANNEL", "SLC", "READY"
LINK_LOST, HOLD_OFF, STOPPING, STOPPED, FATAL = "LINK_LOST", "HOLD_OFF", "STOPPING", "STOPPED", "FATAL"

ALL_STATES = (NO_TRANSPORT, PREFLIGHT, ADAPTER_ABSENT, OPENING_USB, FIRMWARE, POWERED, CONNECTING, SECURING,
              HF_CHANNEL, SLC, READY, LINK_LOST, HOLD_OFF, STOPPING, STOPPED, FATAL)
SESSION_STATES = (CONNECTING, SECURING, HF_CHANNEL, SLC, READY)
DLC_STATES = (CONNECTING, SECURING, HF_CHANNEL)
TERMINAL = (ADAPTER_ABSENT, FATAL)

ACTIONS = {
    ADAPTER_ABSENT: "plug the adapter in, then start the service",
    FATAL: "unplug and replug the adapter, then start the service by hand",
}

BACKOFF = (1, 2, 5, 10, 20, 30, 60)    # seconds; the last value repeats
BACKOFF_RESET_AFTER = 60.0             # READY must have held this long to reset the schedule
HOLD_OFF_FIRST, HOLD_OFF_MAX, HOLD_OFF_WINDOW = 120.0, 900.0, 3600.0
TRIP_CEILING, TRIP_WINDOW = 3, 3600.0  # more than 3 guard trips in an hour is FATAL
AUTH_CEILING = 3                       # consecutive authentication or encryption failures
OPEN_TIMEOUT, POWER_TIMEOUT, SCAN_TIMEOUT, CLOSE_TIMEOUT = 60.0, 60.0, 5.0, 8.0
CLOSE_EXIT_GRACE = 2.0                 # after CLOSE_TIMEOUT a close that is still running gets this long before the process exits
SESSION_CLEANUP_TIMEOUT = 11.0         # SCO disconnect 3 s plus ACL disconnect 8 s; with scan off (3 s) and close (8 s) this is the 22 s stop budget
PENDING_COMMAND_LIMIT = 15.0
FATAL_HANGUP_TIMEOUT = 2.0             # the one AT+CHUP before a USB-fault shutdown
FATAL_HANGUP_WAIT = FATAL_HANGUP_TIMEOUT + 0.5   # what the manager waits for that step to finish (a USB-fault shutdown with a claimed call is that much longer; shutdown() cancels it, so the stop budget above holds)

FAULT_TEXT_MAX = 150                   # the matched driver message kept in the FATAL line (the latch keeps 200 of the whole reason)

USB_CLASS_NAMES = frozenset({"USBError", "ForbiddenUsbCall", "TransportLostError", "CommandTimeoutError"})


class AdapterAbsent(Exception):
    """Raised by steps when the adapter is not plugged in."""


class UsbFault(Exception):
    """A session or step reports a USB-class failure. The reason is fixed text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class LinkEnded(Exception):
    """The session ended. kind: "lost" (an ordinary Bluetooth loss), "trip" (a guard trip), "auth"
    (authentication or encryption failed), "hold_off" (rejected foreign call audio and dropped the link)."""

    def __init__(self, kind, reason):
        super().__init__(reason)
        self.kind, self.reason = kind, reason


def classify_exception(exc):
    """("usb", reason) or ("bt", reason). Reasons are fixed text: only class names, never peer bytes."""
    found = macloop.chain_matches(exc, USB_CLASS_NAMES)
    if found:
        return "usb", f"USB-class error ({found})"
    return "bt", f"Bluetooth error ({type(exc).__name__})"


# ----- log watchers (spec 3.4) -----

# (name, logger, substring, kind). kind: usb = FATAL at the first sighting; bt = a session trip each time;
# sco = one lost outgoing audio packet, tolerated up to a ceiling (below); count = only counted. Names double as the keys check_controller uses ("not found").
PATTERNS = (
    ("usb_resubmit", "bumble.transport.usb", "Failed to re-submit transfer", "usb"),
    # The two SCO lines stand BEFORE the general ones they would also match (the first hit wins).
    ("sco_out_error", "bumble.transport.usb", "SCO OUT transfer not completed", "sco"),
    ("sco_submit_error", "bumble.transport.usb", "exception while submitting SCO transfer", "sco"),
    ("usb_incomplete", "bumble.transport.usb", "transfer not completed", "usb"),
    ("usb_event_hook", "bumble.transport.usb", "!!! Exception in event hook", "usb"),
    ("usb_event_loop", "bumble.transport.usb", "!!! Exception while handling events", "usb"),
    ("usb_command_hook", "bumble.transport.usb", "!!! Exception in command hook", "usb"),
    ("usb_submit", "bumble.transport.usb", "exception while submitting", "usb"),  # command/ACL and SCO senders
    ("hci_timeout", "bumble.device", "timed out", "usb"),
    ("not found", "bumble.drivers.rtk", "not found", "usb"),
    ("sink_on_packet", "bumble.transport.usb", "Exception in sink.on_packet", "bt"),
    ("loaded FW image", "bumble.drivers.rtk", "loaded FW image", "count"),
    ("iso_error", None, "ISO packet status error", "count"),
)


# One outgoing SCO packet that the host could not send is 3 ms of audio, not a broken adapter. An isochronous
# transfer is never retried by USB; the stack itself (the vendored transport's sco_transfer_callback and
# process_sco_queue) logs the line, puts the transfer back in its pool and keeps sending. Treating the first such
# line as a USB-class fault ended three real calls on 2026-11-30 (twice status=1, the generic transfer error;
# once LIBUSB_ERROR_OTHER on submit) and demanded a replug each time, with the adapter still answering HCI.
# So these lines are counted and tolerated while they stay rare. They are FATAL, as before, when:
#   the line says the device is gone, or carries a transfer status other than 1 (timeout, stall, overflow);
#   more than SCO_ERROR_CEILING of them arrive within SCO_ERROR_WINDOW seconds (a pipe that stays broken).
# Ceiling: 5 packets in 10 s is 15 ms of audio lost. The upgrade path is the per-call audio trace: with the
# real distribution of these errors on healthy calls, the ceiling can be set from data instead of judgment.
SCO_ERROR_CEILING, SCO_ERROR_WINDOW = 5, 10.0
_SCO_STATUS = re.compile(r"status=(\d+)")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")                  # the vendored transport colors some of its lines
SCO_STATUS_NO_DEVICE = "5"                                # libusb TRANSFER_NO_DEVICE: the callback prints the number, not the name


def sco_error_is_fatal(text):
    """True for a SCO error line that must not be tolerated: device gone, or a status other than the generic error."""
    if "NO_DEVICE" in text:
        return True
    if "exception while submitting" in text:               # only the one submit error seen on a live call is tolerated
        return "LIBUSB_ERROR_OTHER" not in text
    m = _SCO_STATUS.search(text)
    return m is not None and m.group(1) != "1"


class PatternCounter(logging.Handler):
    """Bounded replacement for the probe's LogCapture: per-pattern counters, the last 50 masked messages,
    and a callback the first time a USB-class pattern appears. Attach it to the ROOT logger once (a second
    attachment on a child logger would deliver every record twice); it filters by logger name itself."""

    def __init__(self, on_usb=None, on_bt=None, patterns=PATTERNS, recent=50, clock=time.monotonic):
        super().__init__(level=logging.INFO)
        self.clock = clock
        self._sco_errors = collections.deque(maxlen=SCO_ERROR_CEILING + 1)   # times of the latest tolerated errors
        self.on_usb = on_usb or (lambda reason: None)
        self.on_bt = on_bt or (lambda reason: None)
        self.patterns = tuple(patterns)
        self.counters = {name: 0 for name, *_ in self.patterns}
        self.recent = collections.deque(maxlen=recent)
        self._lock = threading.Lock()
        self._fired = set()
        self.attached = False
        self.device_gone = False    # a USB log line said the device is gone (nothing can be written to it any more)

    def attach(self):
        root = logging.getLogger()
        if not self.attached:
            root.addHandler(self)
            self.attached = True
        for logger_name in {p[1] for p in self.patterns if p[1]}:
            logger = logging.getLogger(logger_name)
            if logger.getEffectiveLevel() > logging.INFO:
                logger.setLevel(logging.INFO)
        return self

    def detach(self):
        if self.attached:
            logging.getLogger().removeHandler(self)
            self.attached = False

    def count(self, name):
        with self._lock:
            return self.counters.get(name, 0)

    def emit(self, record):
        try:
            text = _ANSI.sub("", record.getMessage())       # no escape byte reaches a reason, a checkpoint, the latch or the log
            name = record.name
            hit = None
            for pattern in self.patterns:
                pname, logger, needle, kind = pattern
                if logger and not (name == logger or name.startswith(logger + ".")):
                    continue
                if needle in text:
                    hit = pattern
                    break
            if hit is None:
                return
            pname, _logger, _needle, kind = hit
            with self._lock:
                self.counters[pname] += 1
                masked = runtime.mask(text)
                self.recent.append(masked[:200])
                first = pname not in self._fired
                self._fired.add(pname)
            if kind == "sco":
                found = _SCO_STATUS.search(text)
                if "NO_DEVICE" in text or (found is not None and found.group(1) == SCO_STATUS_NO_DEVICE):
                    self.device_gone = True
                now = self.clock()
                with self._lock:
                    self._sco_errors.append(now)
                    dense = (len(self._sco_errors) > SCO_ERROR_CEILING
                             and now - self._sco_errors[0] <= SCO_ERROR_WINDOW)
                    by_text = sco_error_is_fatal(text)
                    fatal = (by_text or dense) and "sco" not in self._fired
                    if fatal:
                        self._fired.add("sco")
                if fatal:
                    self.on_usb(f"driver log: {pname}{' (repeated)' if dense and not by_text else ''}: {masked[:FAULT_TEXT_MAX]}")
                return
            if kind == "usb" and "LIBUSB_ERROR_NO_DEVICE" in text:
                self.device_gone = True
            if kind == "usb" and first:
                # The WHOLE matched message (masked, bounded) rides along: it says the direction ("SCO OUT") and the
                # status or error name, which the pattern name alone loses. Which patterns are fatal is unchanged.
                self.on_usb(f"driver log: {pname}: {masked[:FAULT_TEXT_MAX]}")
            elif kind == "bt":
                self.on_bt(f"driver log: {pname}")
        except Exception:  # a log handler must never raise
            pass


class PendingCommandWatch:
    """Heartbeat probe: an HCI command left pending for more than `limit` seconds means the controller
    stopped answering (USB class). `get_host` returns Device.host or None."""

    def __init__(self, get_host, limit=PENDING_COMMAND_LIMIT, clock=time.monotonic):
        self.get_host, self.limit, self.clock = get_host, limit, clock
        self._since = None

    def __call__(self):
        host = self.get_host()
        if host is None or getattr(host, "pending_command", None) is None:
            self._since = None
            return None
        now = self.clock()
        if self._since is None:
            self._since = now
            return None
        if now - self._since > self.limit:
            return "an HCI command has had no answer for over 15 s"
        return None


# ----- what a session sees -----


class SessionEnv:
    """Handed to `session_fn`. The session reports its phases through enter(); the manager then toggles
    page scan and tracks the state. `connection` and `on_dlc` are set by the session."""

    def __init__(self, mgr, epoch):
        self.mgr, self.epoch = mgr, epoch
        self.device, self.address, self.transport = mgr.device, mgr.address, mgr.transport
        self.connection = None
        self.on_dlc = None
        self.cleaning = False       # the session's cleanup is running: the manager waits for it, never cancels it again

    def set_connection(self, connection):
        self.connection = connection

    async def enter(self, state):
        await self.mgr._enter_session_state(self, state)

    async def ready(self):
        await self.enter(READY)

    def trip(self, reason):
        """Thread-safe: ask the manager to end this session as a guard trip."""
        self.mgr.request_trip(reason, self.epoch)


# ----- the manager -----


class LinkManager:
    def __init__(self, steps, session_fn, *, checkpoint, latch, gate=None, clock=time.monotonic, sleep=None,
                 exit_fn=None, arm_heartbeat=None, phase_timer_factory=None, counter=None):
        self.steps, self.session_fn = steps, session_fn
        self._cp = checkpoint
        self.latch = latch
        self.gate = gate if gate is not None else HiddenCallerGate()
        self.clock = clock
        self._sleep = sleep or asyncio.sleep
        self._exit_fn = exit_fn
        self._arm_heartbeat = arm_heartbeat
        self._phase_timer_factory = phase_timer_factory
        self.counter = counter if counter is not None else PatternCounter()
        self.counter.on_usb, self.counter.on_bt = self.fail_usb, self._pattern_trip
        self._lock = threading.RLock()
        self._state = NO_TRANSPORT
        self._since = clock()
        self.history = collections.deque([NO_TRANSPORT], maxlen=200)
        self.stop_reason, self.stop_class = "", ""
        # bring-up products
        self.transport = self.device = self.address = None
        self.previous_latch = None
        # session bookkeeping
        self.epoch = 0
        self.reconnects = 0
        self.trips = collections.deque(maxlen=16)
        self.hold_offs = collections.deque(maxlen=16)
        self.hf_drops_for_foreign_audio = 0
        self.stray_dlcs = 0
        self.auth_failures = 0
        self.backoff_index = 0
        self.ready_at = None
        self.env = None
        self._scan_on = False
        self._session_task = None
        self._main = None
        self._aloop = None
        self._trip_reason = None
        self._trip_event = None
        self._closing = False
        self._usb_faulted = False
        self._fault_latched = False     # set under the lock when FATAL is latched: run() drives the fatal cleanup from it
        self._latch_touched = False
        self._close_task = None
        self._native_close = None
        self._hangup_task = None
        self.opens = 0
        self.phase_timer = None

    # ----- state -----

    @property
    def state(self):
        with self._lock:
            return self._state

    def _set(self, state):
        with self._lock:
            old = self._state
            if old == state or old in (FATAL, STOPPED):
                return      # FATAL and STOPPED absorb: a thread latched FATAL between a caller's check and this write
            self._state = state
            self._since = self.clock()
            self.history.append(state)
        if old == READY:
            self.gate.lost()
        if state == READY:
            self.ready_at = self.clock()
            self.gate.ready(self.clock())
        self.checkpoint(f"state {state}")

    def status(self):
        with self._lock:
            state = self._state
            now = self.clock()
            trips_hour = sum(1 for t in self.trips if now - t <= TRIP_WINDOW)
            return {
                "state": state,
                "telephony": state == READY,
                "card": state == READY,
                "stopped_for_good": state in TERMINAL,
                "stop_reason": self.stop_reason,
                "stop_class": self.stop_class,
                "action": ACTIONS.get(state, ""),
                "since_s": round(now - self._since, 1),
                "reconnects": self.reconnects,
                "guard_trips_hour": trips_hour,
                "iso_errors": self.counter.count("iso_error"),
                "sco_out_errors": self.counter.count("sco_out_error") + self.counter.count("sco_submit_error"),
                "hf_drops_for_foreign_audio": self.hf_drops_for_foreign_audio,
                "codec": "cvsd",
            }

    def checkpoint(self, text):
        """The one checkpoint writer. A text beginning REFUSED (usbguard's hook) is a USB-class fault."""
        began = time.perf_counter()
        try:
            self._cp(text)
        except Exception:
            pass
        elapsed = time.perf_counter() - began
        if str(text).startswith("REFUSED"):
            self.fail_usb("a forbidden USB call was refused")
        try:                                                  # after the safety logic, and never able to disturb it
            calltrace.note_checkpoint(elapsed * 1000.0)       # the write plus its disk sync, as the audio sees it
        except Exception:
            pass

    # ----- failing -----

    def fail_usb(self, reason):
        """Thread-safe. USB class: never retried, one transport close, FATAL, and the latch."""
        self._usb_faulted = True
        self._fatal(reason, "usb")

    def _fatal(self, reason, stop_class, force=False):
        with self._lock:
            if self._state == FATAL or (self._closing and not force):
                return
            self._state = FATAL
            self._fault_latched = True
            self._since = self.clock()
            self.stop_reason, self.stop_class = reason, stop_class
            self.history.append(FATAL)
            touched = self._latch_touched
        self.gate.lost()
        self.checkpoint(f"FATAL {stop_class}: {reason}")
        log.error("the Bluetooth link went FATAL (%s): %s", stop_class, reason)  # fixed text; service.log shows why
        if touched:
            try:
                self.latch.stop(reason)
            except Exception:
                self.checkpoint("the latch could not be written")
        try:
            calltrace.report_active("fatal")     # the call's pacing numbers, after the latch (the safety record comes first)
        except Exception:
            pass
        self._call_on_loop(self._after_fatal)

    def _call_on_loop(self, fn):
        aloop = self._aloop
        if aloop is None:
            return
        try:
            aloop.call_soon_threadsafe(fn)
        except RuntimeError:
            pass

    def _device_gone(self):
        """A fault that means the adapter is gone: nothing more can be written to it."""
        terminated = getattr(getattr(self.transport, "source", None), "terminated", None)
        done = getattr(terminated, "done", None)
        # The IN-transfer log line latches FATAL before the transport reports that it ended, so the future is
        # asked as well as the reason, and again at the moment of writing.
        return (self.counter.device_gone or "TransportLostError" in self.stop_reason
                or self.stop_reason == "the USB transport terminated" or (done is not None and bool(done())))

    def _after_fatal(self):
        """Choice 3A: a USB-class fault with a claimed live call first writes the one AT+CHUP (the state is already
        FATAL, so no other job is admitted), then the existing shutdown below. With no claimed call this is the
        existing shutdown at once."""
        note = getattr(self.session_fn, "note_fatal", None)
        if note is not None:
            try:
                note()      # always, in every state: every record is reported (also when the shutdown has begun)
            except Exception:
                pass
        begin = getattr(self.session_fn, "begin_fatal_hangup", None)
        coro = None
        if begin is not None and self.stop_class == "usb" and not self._closing and self._hangup_task is None:
            try:
                coro = begin(send=not self._device_gone(), gone=self._device_gone)
            except Exception:
                coro = None
        if coro is None:
            self._cancel_after_fatal()
            return
        self._hangup_task = asyncio.ensure_future(self._hangup_then_cancel(coro))

    async def _hangup_then_cancel(self, coro):
        try:
            await asyncio.wait_for(coro, FATAL_HANGUP_WAIT)
        except Exception:
            pass
        finally:
            self._cancel_after_fatal()

    def _cancel_after_fatal(self):
        # The session task is not cancelled here: main's handler (below, in _session_loop) cancels it once, so the
        # session cleanup (SCO teardown, hang-up drain, ACL disconnect) runs to its end instead of being aborted by a
        # second cancellation (the S-A review finding).
        main = self._main
        if main is not None and not main.done() and not self._closing:
            main.cancel()

    def request_trip(self, reason, epoch=None):
        """Thread-safe: end the current session as a guard trip (a driver log pattern, or the session)."""
        with self._lock:
            if self._state not in SESSION_STATES and self._state != READY:
                return
            if epoch is not None and epoch != self.epoch:
                return
            self._trip_reason = reason
        self._call_on_loop(self._cancel_session)

    def _pattern_trip(self, reason):
        if self.state == READY:
            self.request_trip(reason, self.epoch)

    def _cancel_session(self):
        task = self._session_task
        env = self.env
        if task is not None and not task.done() and not (env is not None and env.cleaning):
            task.cancel()
            event = self._trip_event
            if event is not None:
                event.set()

    # ----- incoming DLC gate (spec 3.1) -----

    def on_incoming_dlc(self, dlc):
        """Hand a DLC to the current session only while CONNECTING, SECURING or HF_CHANNEL and only when its
        ACL is the current epoch's connection. Everything else is disconnected and counted."""
        env = self.env
        try:
            mine = (self.state in DLC_STATES and env is not None and env.on_dlc is not None
                    and env.connection is not None
                    and dlc.multiplexer.l2cap_channel.connection is env.connection)
        except Exception:
            mine = False
        if mine:
            env.on_dlc(dlc)
            return
        self.stray_dlcs += 1
        try:
            asyncio.ensure_future(dlc.disconnect())
        except Exception:
            pass

    # ----- session state changes and page scan -----

    async def _enter_session_state(self, env, state):
        if state not in SESSION_STATES:
            raise ValueError("not a session state")
        if env.epoch != self.epoch or self._closing or self.state in TERMINAL:
            return
        want_scan = state == CONNECTING
        await self._set_scan(want_scan)
        if self._closing or self.state in TERMINAL:
            return                      # the await above may have let a fault or a stop in
        self._set(state)

    async def _set_scan(self, on):
        if self._scan_on == on or self.device is None:
            return
        try:
            await asyncio.wait_for(self.steps.set_page_scan(self.device, on), SCAN_TIMEOUT)
            self._scan_on = on
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # An HCI command that cannot complete means the controller stopped answering: USB class.
            self.fail_usb(f"page scan change failed ({type(error).__name__})")
            raise UsbFault("page scan change failed")

    # ----- run -----

    def _phase_timer(self):
        if self._phase_timer_factory is not None:
            return self._phase_timer_factory(macloop.PHASE_SECONDS)
        import os
        return macloop.PhaseTimer(macloop.PHASE_SECONDS, self.checkpoint, self.latch.stop,
                                  self._exit_fn or os._exit)

    async def run(self):
        """The whole life of the manager: bring-up, then sessions until a stop. Never returns normally
        while sessions can still run."""
        self._aloop = asyncio.get_running_loop()
        self._main = asyncio.current_task()
        self.counter.attach()
        try:
            if await self._bring_up():
                await self._session_loop()
        except asyncio.CancelledError:
            if not self._fault_latched:
                raise
            if hasattr(self._main, "uncancel"):
                self._main.uncancel()
        if self._fault_latched or self.state in (FATAL, ADAPTER_ABSENT):
            self._closing = True
            hangup = self._hangup_task
            if hangup is not None and not hangup.done():
                await asyncio.wait({hangup}, timeout=FATAL_HANGUP_WAIT)     # the AT+CHUP leaves before the close
            await self._close_once()
        self.counter.detach()

    async def _bring_up(self):
        self._set(PREFLIGHT)
        try:
            self.steps.preflight(self)
        except Exception as error:
            reason = str(error) if type(error).__name__ == "RuntimeSetupError" else f"preflight failed ({type(error).__name__})"
            self._fatal(reason, "config")
            return False
        try:
            present = self.steps.adapter_present()
        except Exception as error:
            reason = str(error) if type(error).__name__ == "RuntimeSetupError" else f"adapter check failed ({type(error).__name__})"
            self._fatal(reason, "config")
            return False
        if not present:
            self.stop_reason, self.stop_class = "the adapter is not plugged in", "adapter"
            self._set(ADAPTER_ABSENT)
            return False

        self.previous_latch = self.latch.read()
        self._set(OPENING_USB)
        self.phase_timer = self._phase_timer()
        self.phase_timer.start()
        try:
            # Latch BEFORE the open, synced: a crash inside the open must leave evidence.
            self.latch.write("opening")
            self._latch_touched = True
            self.opens += 1
            self.transport = await asyncio.wait_for(self.steps.open_transport(self), OPEN_TIMEOUT)
            self.latch.write("open")
            self._watch_transport(self.transport)

            self._set(FIRMWARE)
            self.device = self.steps.create_device(self, self.on_incoming_dlc)
            await asyncio.wait_for(self.steps.power_on(self.device), POWER_TIMEOUT)
            problem = runtime.firmware_gate(self.previous_latch, self.counter.count("loaded FW image") > 0)
            if problem:
                raise UsbFault(problem)
            self.steps.check_controller(self.device)

            self._set(POWERED)
            self.address = await asyncio.wait_for(self.steps.load_bond(self.device), POWER_TIMEOUT)
            await self._set_scan_off_at_boot()
        except asyncio.CancelledError:
            # An asynchronous FATAL (a log watcher, the transport) cancels bring-up: the phase timer must
            # not outlive it and exit the process 120 s later.
            self._cancel_phase_timer()
            raise
        except UsbFault as fault:
            self._usb_faulted = True
            self._fatal(fault.reason, "usb")
            self._cancel_phase_timer()
            return False
        except Exception as error:
            kind, reason = classify_exception(error)
            if type(error).__name__ == "RuntimeSetupError":
                kind, reason = "config", str(error)
            stage = self.state
            if kind == "usb":
                self._usb_faulted = True
            self._fatal(f"{stage}: {reason}", "usb" if stage in (OPENING_USB, FIRMWARE) else kind)
            self._cancel_phase_timer()
            return False
        self._cancel_phase_timer()
        if self._arm_heartbeat is not None:
            self._arm_heartbeat([PendingCommandWatch(lambda: getattr(self.device, "host", None), clock=self.clock)])
        return True

    async def _set_scan_off_at_boot(self):
        self._scan_on = True            # unknown until proven off: force the write
        await self._set_scan(False)

    def _cancel_phase_timer(self):
        if self.phase_timer is not None:
            self.phase_timer.cancel()

    def _watch_transport(self, transport):
        terminated = getattr(getattr(transport, "source", None), "terminated", None)
        add = getattr(terminated, "add_done_callback", None)
        if add is not None:
            add(lambda _fut: self.fail_usb("the USB transport terminated"))

    async def _session_loop(self):
        while not self._closing and self.state not in TERMINAL:
            self.epoch += 1
            if self.epoch > 1:
                self.reconnects += 1
            self.env = env = SessionEnv(self, self.epoch)
            self._trip_reason = None
            self.ready_at = None
            try:
                await self._enter_session_state(env, CONNECTING)
            except UsbFault:
                return
            task = self._session_task = asyncio.ensure_future(self.session_fn(env))
            self._trip_event = asyncio.Event()
            waiter = asyncio.ensure_future(self._trip_event.wait())
            try:
                await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if not task.done():
                    # A trip was requested and the session was cancelled: its cleanup has a budget.
                    await asyncio.wait({task}, timeout=SESSION_CLEANUP_TIMEOUT)
            except asyncio.CancelledError:
                if not task.cancelling() and not env.cleaning:   # a cleanup already running (trip or natural end) is not cancelled again
                    task.cancel()
                await asyncio.wait({task}, timeout=SESSION_CLEANUP_TIMEOUT)
                raise
            finally:
                waiter.cancel()
            if not task.done():
                self.fail_usb("the session did not end after a trip")
                return
            if self.state in TERMINAL or self._closing:
                return
            kind, reason = self._outcome(task)
            held = self.clock() - self.ready_at if self.ready_at is not None else 0.0
            reached_ready = self.ready_at is not None
            if reached_ready:
                self.auth_failures = 0
            if held >= BACKOFF_RESET_AFTER:
                self.backoff_index = 0
            try:
                await self._set_scan(False)
            except UsbFault:
                return
            if self.state in TERMINAL or self._closing:
                return
            if kind == "usb":
                self.fail_usb(reason)
                return
            if kind == "trip":
                self.trips.append(self.clock())
                now = self.clock()
                if sum(1 for t in self.trips if now - t <= TRIP_WINDOW) > TRIP_CEILING:
                    self._fatal("the phone keeps sending data the guard refuses", "bluetooth")
                    return
            elif kind == "auth":
                self.auth_failures += 1
                if self.auth_failures >= AUTH_CEILING:
                    self._fatal("the phone refused the stored key; pair again with the probe's pair stage", "bluetooth")
                    return
            self._set(LINK_LOST)
            self.checkpoint(f"link ended: {kind}: {reason}")
            if kind == "hold_off":
                delay = self._hold_off_delay()
                self.hf_drops_for_foreign_audio += 1
                self._set(HOLD_OFF)
            else:
                delay = BACKOFF[min(self.backoff_index, len(BACKOFF) - 1)]
                self.backoff_index += 1
                cap = getattr(self.session_fn, "reconnect_cap", None)    # a stranded agent call shortens the wait
                limit = cap(self.clock()) if cap is not None else None
                if limit is not None:
                    delay = min(delay, limit)
            await self._sleep(delay)

    def _hold_off_delay(self):
        now = self.clock()
        self.hold_offs.append(now)
        repeats = sum(1 for t in self.hold_offs if now - t <= HOLD_OFF_WINDOW)
        return min(HOLD_OFF_FIRST * (2 ** (repeats - 1)), HOLD_OFF_MAX)

    def _outcome(self, task):
        """(kind, reason) of a finished session task. Reasons are fixed text."""
        error = None if task.cancelled() else task.exception()
        # USB class first: a USB fault is never downgraded to a trip.
        if isinstance(error, UsbFault):
            return "usb", error.reason
        if error is not None:
            kind, reason = classify_exception(error)
            if kind == "usb":
                return "usb", reason
        # A requested trip counts whatever the session did with the cancellation (swallowed it, or its
        # cleanup raised LinkEnded("lost") or another error).
        if self._trip_reason is not None:
            return "trip", self._trip_reason
        if task.cancelled():
            return "lost", "the session was cancelled"
        if error is None:
            return "lost", "the link ended"
        if isinstance(error, LinkEnded):
            return error.kind if error.kind in ("lost", "trip", "auth", "hold_off") else "lost", error.reason
        kind, reason = classify_exception(error)
        return ("usb", reason) if kind == "usb" else ("lost", reason)

    # ----- stop (spec 8.2) -----

    async def _close_once(self):
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._do_close())
        return await asyncio.shield(self._close_task)

    async def _do_close(self):
        """scan off (3 s), then ONE transport close (8 s). The latch says closed_clean only if the close
        succeeded and no USB fault was ever seen."""
        if self.transport is None:
            return True
        try:
            await asyncio.wait_for(self.steps.scan_off(self.device), 3.0)
        except Exception:
            self.checkpoint("could not switch scan off before closing")
        try:
            # One task owns the native teardown through the interface release. The deadline only bounds how long we WAIT
            # for it: a cancelled close would leave the adapter claimed (the vendored close marks itself closed before its
            # first await, so nothing could ever finish it).
            if self._native_close is None:
                self._native_close = asyncio.ensure_future(self.steps.close_transport(self.transport))
            await asyncio.wait_for(asyncio.shield(self._native_close), CLOSE_TIMEOUT)
        except Exception as error:
            self.checkpoint(f"close failed: {type(error).__name__}")
            self._usb_faulted = True
            self._fatal("the transport close failed", "usb", force=True)
            if isinstance(error, asyncio.TimeoutError) and not self._native_close.done():
                await self._exit_if_close_hangs()
            return False
        self.checkpoint("transport closed")
        if not self._usb_faulted and self.state != FATAL:
            try:
                self.latch.write("closed_clean")
            except Exception:
                self.checkpoint("the latch could not be written")
        return True

    async def _exit_if_close_hangs(self):
        """The close outlived its deadline and is still running: give it CLOSE_EXIT_GRACE more, then leave through the
        existing latched process-exit path (latch, then exit 4, as the shutdown deadline does), because a live process
        that holds the adapter is the worse outcome."""
        task = self._native_close
        try:
            await asyncio.wait_for(asyncio.shield(task), CLOSE_EXIT_GRACE)
            return
        except Exception:
            pass
        reason = "the transport close did not finish"
        self.checkpoint(f"{reason}; exiting without a clean close")
        try:
            calltrace.report_active("exit without a clean close")
        except Exception:
            pass
        try:
            self.latch.stop(reason)
        finally:
            (self._exit_fn or os._exit)(4)

    async def shutdown(self):
        """Stop path: cancel the session (it disconnects SCO then ACL in its own cleanup), scan off, one
        transport close, latch, STOPPED. Terminal states keep their state. Idempotent."""
        with self._lock:
            if self._state not in TERMINAL and self._state != STOPPED:
                self._closing = True
                if self._state != NO_TRANSPORT:
                    self._set(STOPPING)
            else:
                self._closing = True
        hangup = self._hangup_task
        if hangup is not None and not hangup.done():
            hangup.cancel()         # a running fatal hang-up must not outlive the stop budget or race the close
        main = self._main
        if main is not None and not main.done() and main is not asyncio.current_task():
            main.cancel()
            await asyncio.wait({main}, timeout=SESSION_CLEANUP_TIMEOUT)
        ok = await self._close_once()
        if ok and self.state == STOPPING:
            self._set(STOPPED)
        elif self.state == NO_TRANSPORT:
            self._set(STOPPED)
        self.counter.detach()
        return ok


# ----- the real hardware steps (NOT exercised without hardware) -----


class BumbleSteps:
    """The thin real implementation of the steps LinkManager calls. Every method here either reads files,
    runs a read-only system tool (ioreg), or acts through Bumble and the probe's reviewed functions. Never
    unit tested against a device: only the manager's use of it is tested, with fakes."""

    def __init__(self, state_dir, hf_config_factory=None):
        self.state_dir = Path(state_dir)
        self.hf_config_factory = hf_config_factory
        self.info = None
        self.ctx = None

    @staticmethod
    def _refuse_in_tests():
        if runtime.TEST_ONLY or runtime.USB_BLOCKED:
            raise runtime.RuntimeSetupError("USB is blocked for tests in this process")

    def preflight(self, mgr):
        self._refuse_in_tests()
        runtime.setup_masking()
        self.info = runtime.static_preflight(self.state_dir)
        from probe import stages
        stages.prepare_environment(self.state_dir, self.info.cfg, mgr.checkpoint)  # libusb, guards, no open

    def adapter_present(self):
        """False when no adapter is plugged in (ADAPTER_ABSENT). Otherwise the probe's own rule before an open
        (preflight.check_usb_devices, read now, not at the last preflight): a second adapter, another program
        holding it exclusively, or a driver on an interface raises RuntimeSetupError, and nothing is opened."""
        from probe import preflight
        from probe.util import ProbeError
        devices = preflight.parse_ioreg_usb(preflight.run_ioreg())
        if not any((d["vid"], d["pid"]) == (preflight.VID, preflight.PID) for d in devices):
            return False
        cfg = (self.info.cfg if self.info is not None else None) or {}
        try:
            preflight.check_usb_devices(devices, cfg.get("allow_interface_children", False))
        except ProbeError as error:
            raise runtime.RuntimeSetupError(str(error)) from None
        return True

    async def open_transport(self, mgr):
        self._refuse_in_tests()
        from probe import preflight, usbguard
        from bumble.transport import open_transport
        mgr.checkpoint(f"usb registry before the open: {preflight.snapshot_now()}")
        usbguard.enable_usb(mgr.checkpoint, None, expected_id=usbguard.ADAPTER_ID)
        return await open_transport(self.info.moniker)

    def create_device(self, mgr, acceptor):
        from types import SimpleNamespace
        from probe import preflight, stages
        from probe.util import ProbeError
        # The transport is open and nothing has been sent: before the firmware download (power_on), this process
        # must own the adapter and both interfaces it claimed. The manager closes the transport on the fault.
        try:
            _dongle, waited = preflight.require_owned_after_open(os.getpid(), stages.claimed_interfaces(self.info.moniker),
                                                                 note=mgr.checkpoint)
        except ProbeError as error:
            raise UsbFault(str(error)) from None
        mgr.checkpoint(f"ownership after open: this process holds the adapter exclusively (seen after {waited:.2f} s)")
        from probe.pairing import refuse_everything
        if self.hf_config_factory is None:
            raise runtime.RuntimeSetupError("no hands-free configuration was provided")
        self.ctx = SimpleNamespace(state=self.state_dir, transport=mgr.transport, stage="call", cp=mgr.checkpoint,
                                   fw_log=mgr.counter, args=None)
        device, _keys = stages.make_device(self.ctx, connectable=False)
        device.pairing_config_factory = refuse_everything().factory
        stages.register_hf(device, self.hf_config_factory(), acceptor)
        return device

    async def power_on(self, device):
        await device.power_on()

    def check_controller(self, device):
        from probe import stages
        stages.check_controller(self.ctx, device.host)

    async def load_bond(self, device):
        from probe import stages
        address, _name = await stages.bonded_address(device)
        return address

    async def set_page_scan(self, device, on):
        await device.set_connectable(bool(on))

    async def scan_off(self, device):
        from probe import stages
        await stages.scan_off(self.ctx)

    async def close_transport(self, transport):
        await transport.close()
