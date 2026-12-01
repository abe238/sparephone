"""A per-call record of how the outgoing call audio was paced, written ONCE to the service log when the call's audio ends.

Why it exists: a USB isochronous fault in the middle of a call left no evidence of what the pacing loop, the software
queue or the checkpoint writer were doing just before it. This module keeps NUMBERS ONLY (counts, milliseconds,
queue depths) while a bridge runs and turns them into a few log lines when the bridge retires, when the manager goes
FATAL, or when the process is told to stop. It never holds, copies or logs audio, a phone number or a device address.

Cost on the audio path, per pacing tick (loop thread): `late` is one clock read, one bisect on a 5-tuple, two list
increments and a few compares; `queue` is one clock read and the same kind of work. Both write into lists that were
allocated once in `__init__` (the only allocation is an occasional float object). Nothing is logged, locked or written
to disk until `report`, which runs after the audio is retired. `note_checkpoint` takes a lock, but checkpoints are a
handful per call.

Threads: `late`, `queue` and `sent` are called from the loop thread only. `note_checkpoint` may come from any thread.
`report` may run on any thread (the loop, the service thread, a libusb log thread) while the loop still ticks: the
ring is read without a lock, which at worst shows one slot that is a tick out of date. Reporting is guarded to run once.
"""
import bisect
import logging
import threading

log = logging.getLogger("sparephone.macbt")

LATE_EDGES_MS = (1.0, 3.0, 6.0, 12.0, 30.0)         # buckets: <1, 1-3, 3-6, 6-12, 12-30, 30 and over
LATE_LABELS = ("<1", "1-3", "3-6", "6-12", "12-30", ">30")
SLOT_S = 0.1                                        # ring resolution
SLOTS = 30                                          # 3 seconds
DEPTH_CAP = 64                                      # queue depths above this are counted as this

_active = None
_active_lock = threading.Lock()


class CallTrace:
    def __init__(self, clock):
        self.clock = clock
        self.t0 = clock()
        self._reported = False
        self._rep_lock = threading.Lock()
        # ticks
        self.ticks = 0
        self.late_hist = [0] * (len(LATE_EDGES_MS) + 1)
        self.late_max = 0.0
        # software queue (only ticks where the transport probe answered)
        self.probed = 0
        self.queued0 = 0
        self.depth = [0] * (DEPTH_CAP + 1)
        # what the bridge wrote
        self.sent_bytes = 0
        self.paced_ticks = 0
        self.first_pace = self.last_pace = None
        # checkpoints written while the audio was up
        self._cp_lock = threading.Lock()
        self.cp_n = 0
        self.cp_total_ms = self.cp_max_ms = 0.0
        # the last 3 s: per slot the id (slot number since t0), max lateness, min queue depth (-1: none), checkpoint ms
        self._sid = [-1] * SLOTS
        self._slate = [0.0] * SLOTS
        self._sq = [-1] * SLOTS
        self._scp = [0.0] * SLOTS
        self.start_line = ""

    # ------------------------------------------------------------------ the audio path (cheap, no logging)

    def _slot(self, now):
        sid = int((now - self.t0) / SLOT_S)
        i = sid % SLOTS
        if self._sid[i] != sid:
            self._sid[i], self._slate[i], self._sq[i], self._scp[i] = sid, 0.0, -1, 0.0
        return i

    def late(self, ms):
        """One pacing tick woke `ms` after it was due."""
        if ms < 0.0:
            ms = 0.0
        self.ticks += 1
        self.late_hist[bisect.bisect_right(LATE_EDGES_MS, ms)] += 1
        if ms > self.late_max:
            self.late_max = ms
        i = self._slot(self.clock())
        if ms > self._slate[i]:
            self._slate[i] = ms

    def queue(self, queued):
        """The software SCO queue held `queued` packets when the tick looked; None when the probe had no answer."""
        if queued is None:
            return
        self.probed += 1
        if queued == 0:
            self.queued0 += 1
        self.depth[queued if queued < DEPTH_CAP else DEPTH_CAP] += 1
        i = self._slot(self.clock())
        if self._sq[i] < 0 or queued < self._sq[i]:
            self._sq[i] = queued

    def sent(self, nbytes, now):
        """The bridge submitted `nbytes` of paced audio at `now` (a tick that submitted nothing is still a paced tick)."""
        self.paced_ticks += 1
        self.sent_bytes += nbytes
        if self.first_pace is None:
            self.first_pace = now
        self.last_pace = now

    def note_checkpoint(self, ms):
        """Any thread: a checkpoint write and its disk sync took `ms`."""
        with self._cp_lock:
            self.cp_n += 1
            self.cp_total_ms += ms
            if ms > self.cp_max_ms:
                self.cp_max_ms = ms
        i = self._slot(self.clock())
        self._scp[i] += ms

    # ------------------------------------------------------------------ the dump (after the audio, once)

    def depth_stats(self):
        """(min, median, max) of the sampled queue depths, or None."""
        if not self.probed:
            return None
        lo = next(d for d, n in enumerate(self.depth) if n)
        hi = max(d for d, n in enumerate(self.depth) if n)
        half, seen = (self.probed + 1) // 2, 0
        for d, n in enumerate(self.depth):
            seen += n
            if seen >= half:
                return lo, d, hi

    def ring(self):
        """[(late_max_ms, queue_min or -1, checkpoint_ms)] for the last SLOTS slots, oldest first, empty slots included."""
        live = [s for s in self._sid if s >= 0]
        if not live:
            return []
        last = max(live)
        out = []
        for sid in range(max(0, last - SLOTS + 1), last + 1):
            i = sid % SLOTS
            out.append((self._slate[i], self._sq[i], self._scp[i]) if self._sid[i] == sid else (0.0, -1, 0.0))
        return out

    def start(self, **facts):
        """Log what this call's pacing is made of, one line, so two calls can be compared. Numbers and fixed words only.
        `alt` (the USB alternate setting) is not visible to this code, so it says so rather than guess."""
        try:
            log.info("%s", "call audio trace start: " + " ".join(f"{k}={v}" for k, v in facts.items()) + " alt=unknown")
        except Exception:
            pass

    def lines(self, why, extra=None):
        extra = extra or {}
        wall_ms = (self.clock() - self.t0) * 1000.0
        pace_ms = 0.0 if self.first_pace is None else (self.last_pace - self.first_pace) * 1000.0
        audio_ms = self.sent_bytes / 16.0
        out = [f"call audio trace end ({why}): wall_ms={wall_ms:.0f} ticks={self.ticks} paced_ticks={self.paced_ticks} "
               f"sent_bytes={self.sent_bytes} sent_audio_ms={audio_ms:.0f} paced_ms={pace_ms:.0f} "
               f"drift_ms={audio_ms - pace_ms:.0f}"]
        out.append("call audio trace tick lateness ms: " + " ".join(
            f"{label}={n}" for label, n in zip(LATE_LABELS, self.late_hist)) + f" max={self.late_max:.1f}")
        stats = self.depth_stats()
        shape = "min=n/a median=n/a max=n/a" if stats is None else "min=%d median=%d max=%d" % stats
        out.append(f"call audio trace queue packets: probed={self.probed} queued0={self.queued0} "
                   f"out_empty={extra.get('out_empty', 'n/a')} {shape}")
        out.append(f"call audio trace checkpoints during audio: n={self.cp_n} total_ms={self.cp_total_ms:.1f} "
                   f"max_ms={self.cp_max_ms:.1f}")
        out.append("call audio trace inbound: " + " ".join(
            f"{key}={extra.get(key, 'n/a')}" for key in ("rx_packets", "rx_bad_packets", "rx_odd_length", "iso_retired")))
        slots = self.ring()
        cells = [f"{late:.0f}/{q}/{cp:.0f}" for late, q, cp in slots]
        out.append("call audio trace last 3 s in 100 ms slots, oldest first, each late_max_ms/queue_min/checkpoint_ms:")
        for start in range(0, len(cells), 15):
            out.append("call audio trace  " + " ".join(cells[start:start + 15]))
        return out

    def report(self, why, extra=None):
        """Log the trace once (the second and later calls do nothing). Returns True when this call wrote it."""
        with self._rep_lock:
            if self._reported:
                return False
            self._reported = True
        try:
            for line in self.lines(why, extra):
                log.info("%s", line)
        except Exception:
            pass                                   # a trace must never break a teardown
        return True


# ----- the one active trace (a call has one bridge; the manager and the checkpoint writer reach it from here) -----


def activate(trace):
    global _active
    with _active_lock:
        _active = trace


def deactivate(trace):
    global _active
    with _active_lock:
        if _active is trace:
            _active = None


def note_checkpoint(ms):
    trace = _active
    if trace is not None:
        trace.note_checkpoint(ms)


def report_active(why):
    """Best effort, any thread: write the trace of the call whose audio is up, if any (FATAL, a stop)."""
    trace = _active
    if trace is not None:
        try:
            extra = trace.extra_fn() if getattr(trace, "extra_fn", None) is not None else None
        except Exception:
            extra = None
        trace.report(why, extra)
