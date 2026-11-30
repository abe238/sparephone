"""The pacing and resampling core of Mac call audio, behind one small interface.

A `Pacer` turns the agent's 16 kHz speech into paced 8 kHz link units and the phone's 8 kHz audio into 16 kHz
socket frames. It is a plain state machine: it owns NO clock, thread or timer. The caller passes `now` and the
transport's current backlog and gets back the units to submit. That is what lets a second implementation (a native
helper that owns a real-time clock, say) replace the pure-Python one without touching a caller: pick it by name with
the one setting `SPAREPHONE_MAC_PACER` (read by the SCO handler; default `python`), register it in `REGISTRY`, and
run it through tests/unit/test_macbt_pacer_contract.py, which every implementation must pass.

Permission is NOT the pacer's business. The bridge decides whether to call it at all; the pacer never sees a call
serial and never knows why it is asked to flush. Nothing here touches a file, a socket or a device, and nothing
is logged: call audio must never reach disk or a log.
"""
import logging
import math
import threading

from . import pcm

log = logging.getLogger("sparephone.macbt")

UNIT_BYTES = 48                 # 3 ms of 8 kHz s16le mono: one packet's data on the USB transport
BYTES_PER_MS = 16               # 8000 samples/s * 2 bytes / 1000
TARGET_MS = 30.0                # top the transport's backlog up to this much audio ...
BUDGET_MS = 45.0                # ... and never let it exceed this (queue plus transfers in flight)
MAX_UNITS_PER_PULL = 20
FRAME_BYTES = 640               # 20 ms of 16 kHz s16le mono, what the sockets carry
MAX_UNIT_BYTES = 960            # the largest unit an implementation must accept (20 ms of 8 kHz audio)


def _finite(*values):
    """Every time and backlog the caller passes must be a finite number: a NaN or infinity raises ValueError BEFORE
    any state changes."""
    for value in values:
        if not math.isfinite(value):
            raise ValueError("a time or backlog must be a finite number")


class PythonPacer:
    """The default implementation: standard library only (pcm.py). Thread rules: `feed_uplink` and `flush_uplink`
    may be called from any thread (the tx socket thread and the control thread); `pull_uplink` and `feed_downlink`
    each from one thread at a time, and `reset_downlink` from any. Every call returns without blocking beyond a short lock."""

    name = "python"

    def __init__(self, *, unit_bytes=UNIT_BYTES, target_ms=TARGET_MS, budget_ms=BUDGET_MS):
        if not (isinstance(unit_bytes, int) and 2 <= unit_bytes <= MAX_UNIT_BYTES and unit_bytes % 2 == 0
                and math.isfinite(target_ms) and math.isfinite(budget_ms) and 0 < target_ms <= budget_ms <= 1000):
            raise ValueError("invalid pacer parameters (unit_bytes even, 2 to 960; 0 < target_ms <= budget_ms <= 1000)")
        self.unit_bytes = unit_bytes
        self.unit_ms = unit_bytes / BYTES_PER_MS
        self.target_ms, self.budget_ms = target_ms, budget_ms
        self._ring = pcm.UplinkRing()
        self._dec = pcm.Decimator()
        self._dec_lock = threading.Lock()
        self._interp = pcm.Interpolator()
        self._framer = pcm.Framer(FRAME_BYTES)
        self._down_lock = threading.Lock()
        self._lock = threading.Lock()
        self._c = {"tx_units": 0, "tx_silence_units": 0, "out_empty": 0, "out_backlog_max_ms": 0.0,
                   "rx_frames_out": 0}
        self._closed = False

    # ------------------------------------------------------------------ uplink (agent to phone)

    def generation(self):
        return self._ring.generation

    def feed_uplink(self, generation, pcm16k, now):
        """Speech from the agent (16 kHz s16le, any length; an odd byte is carried). `generation` was read from
        `generation()` right after the bytes were read from the socket: data older than the last flush is discarded
        BEFORE it touches the filter and its bytes are counted in `tx_stale_bytes` (the bytes handed in). Returns False
        when it was, and after `close()`. Zero bytes change nothing (they are not an arrival)."""
        _finite(now)
        with self._dec_lock:             # one critical section with flush_uplink: no stale chunk can reach a reset filter
            if self._closed:
                return False
            if generation != self._ring.generation:
                self._ring.note_stale(len(pcm16k))
                return False
            if not pcm16k:
                return True
            return self._ring.append(generation, self._dec.feed(pcm16k), now)

    def pull_uplink(self, now, outstanding_ms):
        """The units to submit now: exactly as many whole units of `unit_bytes` as keep the transport's backlog at
        or below the target (never above the budget), speech where there is speech and silence units where there is
        not. `outstanding_ms` is what the transport already holds. An empty backlog is counted."""
        _finite(now, outstanding_ms)
        room = self.target_ms - outstanding_ms
        n = int((room + 1e-9) // self.unit_ms)
        n = max(0, min(n, MAX_UNITS_PER_PULL))
        while n and outstanding_ms + n * self.unit_ms > self.budget_ms:
            n -= 1
        units, silent = [], 0
        for _ in range(n):
            chunk = self._ring.take(self.unit_bytes, now)
            if chunk is None:
                chunk, silent = bytes(self.unit_bytes), silent + 1
            units.append(chunk)
        with self._lock:
            if outstanding_ms <= 0:
                self._c["out_empty"] += 1
            self._c["tx_units"] += n
            self._c["tx_silence_units"] += silent
            peak = outstanding_ms + n * self.unit_ms
            if peak > self._c["out_backlog_max_ms"]:
                self._c["out_backlog_max_ms"] = peak
        return units

    def flush_uplink(self):
        """Drop everything not yet handed out and advance the generation. Returns the seconds dropped. What was
        already returned by `pull_uplink` is the caller's to account for (it is at most the budget)."""
        with self._dec_lock:             # the generation changes inside the same lock that guards a feed
            self._dec.reset()
            return self._ring.flush()

    # ------------------------------------------------------------------ downlink (phone to agent)

    def feed_downlink(self, pcm8k):
        """Audio from the phone (8 kHz s16le, any length). Returns the whole 640-byte frames now available."""
        with self._down_lock:
            frames = self._framer.feed(self._interp.feed(pcm8k))
        if frames:
            with self._lock:
                self._c["rx_frames_out"] += len(frames)
        return frames

    def reset_downlink(self):
        """Forget the filter state, the odd byte and any partial frame (a suspension, a new stream)."""
        with self._down_lock:
            self._interp.reset()
            self._framer.clear()

    # ------------------------------------------------------------------ bookkeeping

    def counters(self):
        ring = self._ring
        with self._lock:
            out = dict(self._c)
        out.update(tx_underruns=ring.underruns, tx_dropped_s=ring.dropped_bytes / ring.BYTES_PER_S,
                   tx_flushed_s=ring.flushed_bytes / ring.BYTES_PER_S, tx_stale_bytes=ring.stale_bytes,
                   tx_flushes=ring.flushes, tx_queued_s=ring.queued_s(), tx_primes=ring.primes)
        return out

    def close(self):
        """Idempotent. The first close is also a flush: the queue is dropped, `tx_flushes` counts it and the generation
        changes; a repeat does nothing."""
        with self._dec_lock:
            if not self._closed:
                self._closed = True
                self._dec.reset()
                self._ring.flush()
        self.reset_downlink()


REGISTRY = {"python": PythonPacer}

# What the status reports (design: the internal project notes (not published), "Selecting an implementation"). Counts and fixed
# text only. `reason` is a fixed sentence from pacer_native.unavailable_reason(), never a path and never audio.
_status = {"requested": "python", "active": "python", "fallbacks": 0, "reason": ""}
_status_lock = threading.Lock()
_logged_fallback = False


def _register_native():
    """Add "native" to REGISTRY when its library is present and valid. Returns (usable, fixed reason text)."""
    try:
        from . import pacer_native
        if pacer_native.register(REGISTRY):
            return True, ""
        return False, pacer_native.unavailable_reason() or "library not usable"
    except Exception:
        return False, "the native pacer module could not be loaded"


def resolve(name="python"):
    """The pacer name the caller will actually run, decided ONCE at start-up. `native` asked for but missing or
    mismatched logs one fixed line, is counted in `status()["fallbacks"]` (every time it is asked), and the Python pacer
    runs instead; the service never fails because of an optional helper. An unknown name raises ValueError."""
    global _logged_fallback
    reason = ""
    active = name
    if name == "native" and "native" not in REGISTRY:
        usable, reason = _register_native()
        if not usable:
            active = "python"
            with _status_lock:
                first, _logged_fallback = not _logged_fallback, True
            if first:
                log.warning("the native pacer was requested but cannot be used (%s); using the Python pacer", reason)
    if active not in REGISTRY:
        raise ValueError(f"unknown pacer {name!r}; choose one of {sorted(REGISTRY)}")
    with _status_lock:
        _status.update(requested=name, active=active, reason=reason)
        if active != name:
            _status["fallbacks"] += 1
    return active


def status():
    """{"requested", "active", "fallbacks", "reason"}: which pacer runs, and why it is not the one asked for."""
    with _status_lock:
        return dict(_status)


def make(name="python", **kwargs):
    """The pacer called `name`. An unknown name raises ValueError (checked at start-up, never mid-call). Asking for
    `native` directly (not through `resolve`) raises ValueError when its library cannot be used."""
    if name == "native" and "native" not in REGISTRY:
        _register_native()
    try:
        return REGISTRY[name](**kwargs)
    except KeyError:
        raise ValueError(f"unknown pacer {name!r}; choose one of {sorted(REGISTRY)}") from None
