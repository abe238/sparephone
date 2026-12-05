"""One call-audio bridge per call serial and audio-link generation.

A `Bridge` joins the SCO link to the two audio sockets through a `Pacer`. It never decides alone whether audio
may flow: every pacing tick (3 ms, on the event loop) it asks `assess()`, which reads the live call state and
answers OPEN, SUSPEND or RETIRE, and it publishes that as ONE flag (`Gate`) that the pump thread, the tx thread
and the sink read.

* SUSPENSION (reopenable): a call event, a failed, inconsistent or stale call list, or a held call. The flag
  closes, the uplink buffer and any speech still unread in the transmit socket are dropped, the downlink is reset.
  It reopens only on a consistent verdict for the same call serial and link generation.
* RETIREMENT (permanent for this bridge): stop, the claim no longer confirmed or gone, the link going down, an
  isochronous error, an inbound stall, a USB fault, teardown, and a second listed call, a call-setup indicator or a
  moved list index (the tracker can hand this serial to a different call, so a reopening on the serial alone could
  put the agent into a person's call). Both sockets close at once. A retired bridge is never
  reused; the next call or link gets a new bridge, new buffers and new sockets.

What the far side hears whenever the flag is closed is the phase 1 silence, which keeps running underneath.

Threads: the sink runs on the loop thread and does constant work (count, note the time, queue the raw bytes). The
receive pump thread resamples and sends frames, checking the flag before each frame. The sockets' tx thread feeds
the pacer, checking the flag. The pacing tick runs on the loop thread. Nothing here opens a file, and nothing
reaches a log but fixed text and counts: call audio must never be stored.
"""
import asyncio
import collections
import logging
import threading

from . import calltrace
from . import pacer as pacermod
from . import qos

log = logging.getLogger("sparephone.macbt")

OPEN, SUSPEND, RETIRE = "open", "suspend", "retire"
TICK_S = 0.003                  # pacing wake (assumed, design 5.3)
VALID_S = 0.25                  # a flag the loop has not refreshed this long reads as closed (a stalled loop)
STALL_S = 1.0                   # no inbound packet this long after permission opened: retire (assumed, 5.1)
RX_QUEUE_S = 0.5                # raw downlink queue: 500 ms of 8 kHz audio, oldest dropped (assumed, 5.6)
BYTES_PER_S = 16000
BYTES_PER_MS = 16
USB_INFLIGHT_MS = 12.0          # four OUT transfers in flight, 3 USB frames each (design 2)
MODEL_CAP_MS = 100.0
SIZE_KINDS = 16                 # distinct inbound packet sizes recorded


class Gate:
    """The one permission flag for a (serial, generation). Transitions are locked; reads are lock-free."""
    SUSPENDED, OPENED, RETIRED = "suspended", "open", "retired"

    def __init__(self, clock):
        self.clock = clock
        self._lock = threading.Lock()
        self.state = self.SUSPENDED
        self.reason = ""
        self.deadline = 0.0
        self.opened_at = None
        self.suspensions = 0
        self.retirements = 0

    def is_open(self, now=None):
        return self.state == self.OPENED and (self.clock() if now is None else now) <= self.deadline

    @property
    def retired(self):
        return self.state == self.RETIRED

    def permit(self, now):
        """Open (or refresh) the flag. Never reopens a retired gate. True when it just opened."""
        with self._lock:
            if self.state == self.RETIRED:
                return False
            self.deadline = now + VALID_S
            if self.state == self.OPENED:
                return False
            self.state, self.reason, self.opened_at = self.OPENED, "", now
            return True

    def suspend(self, why):
        with self._lock:
            if self.state != self.OPENED:
                if self.state == self.SUSPENDED:
                    self.reason = why
                return False
            self.state, self.reason = self.SUSPENDED, why
            self.suspensions += 1
            return True

    def retire(self, why):
        with self._lock:
            if self.state == self.RETIRED:
                return False
            self.state, self.reason = self.RETIRED, why
            self.retirements += 1
            return True


class Outbound:
    """The transport's way in. Both the silence sender and the bridge submit through it, so the backlog it reports
    counts everything. With a transport probe (the USB transport's outbound queue) the backlog is read from the
    transport; with none (the virtual tests) it is a leaky bucket, and `source` says which."""

    def __init__(self, send, clock, probe=None):
        self._send, self.clock, self._probe = send, clock, probe
        self._level_ms, self._at = 0.0, None
        self.submitted_bytes = 0
        self.source = "model"                         # what the LAST tick read; the counters report source_summary()
        self.ticks = {"transport": 0, "model": 0}
        self.probe_misses = {"no_sink": 0, "no_queue": 0, "size_zero": 0}   # why the probe found no transport queue
        self.packet_bytes = 0
        self.last_queued = None                       # packets the transport queue held at the last tick; None: no probe answer

    def source_summary(self):
        """transport when every tick read the transport, model when none did, mixed otherwise (the last tick's label
        alone read "model" after a link teardown although the whole call had read the transport)."""
        transport, model = self.ticks["transport"], self.ticks["model"]
        return "mixed" if transport and model else "transport" if transport else "model"

    def unit_bytes(self, default):
        """The transport's packet data size when it is known (a unit then fills exactly one packet)."""
        found = self._probe() if self._probe is not None else None
        return found[1] if found and 2 <= found[1] <= 255 and found[1] % 2 == 0 else default

    def send(self, sdu):
        self._send(sdu)
        self.submitted_bytes += len(sdu)
        self._add(len(sdu) * 1000.0 / BYTES_PER_S)

    def _add(self, ms):
        now = self.clock()
        self._drain(now)
        self._level_ms = min(MODEL_CAP_MS, self._level_ms + ms)

    def _drain(self, now):
        if self._at is not None:
            self._level_ms = max(0.0, self._level_ms - (now - self._at) * 1000.0)
        self._at = now

    def outstanding_ms(self, now):
        found = self._probe() if self._probe is not None else None
        if found:
            queued, size = found
            self.last_queued = queued                 # trace only; the return value below is unchanged
            self.source = "transport"
            self.ticks["transport"] += 1
            return queued * size * 1000.0 / BYTES_PER_S + USB_INFLIGHT_MS
        self.source = "model"
        self.last_queued = None
        self.ticks["model"] += 1
        miss = getattr(self._probe, "miss", None) if self._probe is not None else None
        if miss in self.probe_misses:
            self.probe_misses[miss] += 1
        self._drain(now)
        return self._level_ms


class Bridge:
    def __init__(self, serial, generation, *, clock, assess, outbound, pacer, iso_probe=None, on_retire=None,
                 stall_s=STALL_S, trace=None):
        self.serial, self.generation = serial, generation
        self.clock, self.assess, self.outbound, self.pacer = clock, assess, outbound, pacer
        self.iso_probe, self.on_retire, self.stall_s = iso_probe, on_retire, stall_s
        self.iso_base = iso_probe() if iso_probe is not None else 0
        self.gate = Gate(clock)
        self.trace = trace if trace is not None else calltrace.CallTrace(clock)
        self.trace.extra_fn = self._trace_extra
        self.sockets = None
        self.handle = None
        self._cond = threading.Condition()
        self._queue = collections.deque()
        self._queued = 0
        self._cap = int(RX_QUEUE_S * BYTES_PER_S)
        self._pump = None
        self._qos_done = False
        self._bound_max = self._over_budget_max = 0.0
        self.last_rx = None
        self.bound_idx = None                         # the call's list index at the first assessment (sco._assess)
        self._first_len = None
        self._sizes = {}
        self._c = collections.Counter({key: 0 for key in (
            "rx_packets", "rx_frames", "rx_frames_gated", "rx_bad_packets", "rx_odd_length", "rx_discarded_packets",
            "rx_queue_dropped_chunks", "sink_errors", "iso_retired", "rx_stalled", "openings", "tx_dropped_closed_bytes")})

    # ------------------------------------------------------------------ attach

    def attach_sockets(self, sockets):
        self.sockets = sockets

    @property
    def retired(self):
        return self.gate.retired

    @property
    def driving(self):
        """True while this bridge, not the silence sender, feeds the transport."""
        return self.gate.is_open()

    # ------------------------------------------------------------------ the sink (loop thread, constant work)

    def on_packet(self, packet):
        """Count, note the time, queue the raw bytes. Never raises. Inbound DSP happens on the pump thread."""
        try:
            now = self.clock()
            data = packet.data
            size = len(data)
            self.last_rx = now
            c = self._c
            c["rx_packets"] += 1
            if size in self._sizes or len(self._sizes) < SIZE_KINDS:
                self._sizes[size] = self._sizes.get(size, 0) + 1
            bad = int(packet.packet_status) != 0
            if bad:
                c["rx_bad_packets"] += 1
            elif self._first_len is None:
                self._first_len = size
            elif size != self._first_len:
                c["rx_odd_length"] += 1
            if not self.gate.is_open(now):
                c["rx_discarded_packets"] += 1
                return
            raw = bytes(size) if bad else bytes(data)
            with self._cond:
                self._queue.append(raw)
                self._queued += len(raw)
                while self._queued > self._cap and len(self._queue) > 1:
                    self._queued -= len(self._queue.popleft())
                    c["rx_queue_dropped_chunks"] += 1
                self._cond.notify()
        except Exception:
            self._c["sink_errors"] += 1
            self.retire("sink error")

    # ------------------------------------------------------------------ the receive pump (its own thread)

    def start_pump(self):
        if self._pump is None and not self.retired:
            self._pump = threading.Thread(target=self._pump_loop, daemon=True, name="audio-rx-pump")
            self._pump.start()

    def _pump_loop(self):
        qos.set_audio_qos()
        while True:
            with self._cond:
                while not self._queue and not self.retired:
                    self._cond.wait(0.5)
                if self.retired:
                    return
                chunk = self._queue.popleft()
                self._queued -= len(chunk)
            try:
                self.pump_chunk(chunk)
            except Exception:
                # A dead pump would leave the agent deaf while the stall watch (which only sees packets arrive) stays
                # healthy and the call goes on: retire instead, so the service hangs up (design review note).
                self._c["sink_errors"] += 1
                self.retire("pump error")
                return

    def pump_chunk(self, chunk):
        """Resample one chunk and send each whole frame while permission holds (checked before every frame)."""
        if not self.gate.is_open():
            self._c["rx_frames_gated"] += 1
            return
        for frame in self.pacer.feed_downlink(chunk):
            if not self.gate.is_open() or self.sockets is None:
                self._c["rx_frames_gated"] += 1
                continue
            self.sockets.broadcast(frame)
            self._c["rx_frames"] += 1
            taps = getattr(self.handle, "taps", None)
            if taps:                                  # the voicemail recorder (backend_bumble.audio_far_tap); never waits
                for tap in list(taps):
                    tap.push(frame)

    # ------------------------------------------------------------------ the agent's speech (tx socket thread)

    def feed_speech(self, data):
        """The generation is read FIRST, right after the bytes were read, then the flag; the loop closes the flag and
        then flushes, so audio read before a flush is either gated or discarded as stale."""
        generation = self.pacer.generation()
        now = self.clock()
        if not self.gate.is_open(now):
            self._c["tx_dropped_closed_bytes"] += len(data)
            return
        self.pacer.feed_uplink(generation, data, now)

    def flush(self):
        """audio_flush: drop what is queued; returns seconds dropped. What the transport already holds (at most the
        budget) still plays."""
        if self.retired:
            return 0.0
        dropped = self.pacer.flush_uplink()
        self._flush_socket()
        return dropped

    def _flush_socket(self):
        flush = getattr(self.sockets, "flush_tx", None)       # speech already sent but not yet read must not play after it
        if flush is not None:
            flush()

    # ------------------------------------------------------------------ the pacing tick (loop thread)

    async def run(self):
        """The pacing task. Ends when the bridge retires."""
        loop = asyncio.get_running_loop()
        if not self._qos_done:
            self._qos_done = True
            qos.set_audio_qos()                       # the thread that paces call audio (this one)
        self._trace_start()
        nxt = loop.time()
        try:
            await self._run_ticks(loop, nxt)
        finally:
            calltrace.deactivate(self.trace)          # the dump itself belongs to retire (or the FATAL path)

    async def _run_ticks(self, loop, nxt):
        while not self.retired:
            try:
                self.trace.late((loop.time() - nxt) * 1000.0)     # how late this tick woke (0 for the first)
            except Exception:
                pass                                              # a trace failure never reaches the audio path
            self.tick()
            nxt += TICK_S
            delay = nxt - loop.time()
            if delay < -0.1:                          # far behind: re-anchor, never burst
                nxt = loop.time()
                delay = 0.0
            await asyncio.sleep(max(0.0, delay))

    def tick(self):
        if self.retired:
            return
        now = self.clock()
        if self.iso_probe is not None and self.iso_probe() != self.iso_base:
            self._c["iso_retired"] += 1
            self.retire("isochronous error")
            return
        try:
            verdict, why = self.assess()
        except Exception:
            verdict, why = RETIRE, "assessment failed"
        if verdict == RETIRE:
            self.retire(why)
            return
        if verdict == SUSPEND:
            self.suspend(why)
            return
        if self.gate.permit(now):
            self.pacer.reset_downlink()               # a fresh downlink: nothing stale comes out
            self._c["openings"] += 1
        opened = self.gate.opened_at if self.gate.opened_at is not None else now
        seen = self.last_rx if self.last_rx is not None and self.last_rx >= opened else opened
        if now - seen > self.stall_s:
            self._c["rx_stalled"] += 1
            self.retire("inbound stall")
            return
        self._pace(now)

    def _pace(self, now):
        outstanding = self.outbound.outstanding_ms(now)
        try:
            added_ms = 0.0
            sent = 0
            for unit in self.pacer.pull_uplink(now, outstanding):
                self.outbound.send(unit)
                added_ms += len(unit) / BYTES_PER_MS
                sent += len(unit)
            try:
                self.trace.queue(getattr(self.outbound, "last_queued", None))
            except Exception:
                pass
            try:
                self.trace.sent(sent, now)
            except Exception:
                pass
            # The 45 ms bound is about what this bridge puts on top of the transport. A backlog already above the budget
            # (silence the sender queued, or a transport that stopped draining at a link loss) is not the bridge's: it
            # has its own figure.
            if outstanding > pacermod.BUDGET_MS:
                self._over_budget_max = max(self._over_budget_max, outstanding)
            else:
                self._bound_max = max(self._bound_max, outstanding + added_ms)
        except Exception as error:
            log.warning("call audio send failed (%s)", type(error).__name__)
            self.retire("send failed")

    def suspend(self, why):
        if self.gate.suspend(why):                    # the flag first, then the buffers
            self.pacer.flush_uplink()
            self._flush_socket()
            self.pacer.reset_downlink()
            with self._cond:
                self._queue.clear()
                self._queued = 0
            log.info("call audio suspended (%s)", why)

    def retire(self, why):
        """Permanent. Thread-safe and idempotent: the loop, the service thread and the log thread may all call it."""
        if not self.gate.retire(why):
            return
        with self._cond:
            self._queue.clear()
            self._queued = 0
            self._cond.notify_all()
        try:
            self.pacer.close()
        finally:
            if self.sockets is not None:
                self.sockets.close()
        log.info("call audio retired (%s)", why)
        if self.on_retire is not None:
            try:
                self.on_retire(self, why)
            except Exception:
                pass
        try:                                          # last: nothing the trace does may skip the bank above
            calltrace.deactivate(self.trace)
            self.trace.report(why, self._trace_extra())
        except Exception:
            pass

    # ------------------------------------------------------------------ the per-call trace (calltrace.py)

    def _trace_start(self):
        """Once, when the pacing task starts: log what this call's pacing is made of (so two calls can be compared) and
        let the manager's checkpoint writer and FATAL path reach the trace. The packet size is the transport's
        (Outbound.unit_bytes); the alternate setting is not visible from here, so it is not claimed."""
        try:
            calltrace.activate(self.trace)
            pacer = self.pacer
            pkt = getattr(pacer, "unit_bytes", None)
            self.trace.start(pkt_bytes=pkt, pkt_ms=None if pkt is None else pkt / BYTES_PER_MS,
                             target_ms=getattr(pacer, "target_ms", None), budget_ms=getattr(pacer, "budget_ms", None),
                             tick_ms=TICK_S * 1000.0, pacer=getattr(pacer, "name", "?"))
        except Exception:
            pass

    def _trace_extra(self):
        c = self.counters()
        return {key: c.get(key, "n/a") for key in ("out_empty", "rx_packets", "rx_bad_packets", "rx_odd_length",
                                                   "iso_retired")}

    # ------------------------------------------------------------------ counters (numbers only)

    def counters(self):
        out = dict(self._c)
        out["rx_packet_sizes"] = dict(self._sizes)
        out.update(self.pacer.counters())
        if self.sockets is not None:
            out.update(self.sockets.counters())
        out.update(out_backlog_max_ms=self._bound_max, out_backlog_over_budget_max_ms=self._over_budget_max,
                   out_probe_no_sink=self.outbound.probe_misses["no_sink"],
                   out_probe_no_queue=self.outbound.probe_misses["no_queue"],
                   out_probe_size_zero=self.outbound.probe_misses["size_zero"])
        out.update(suspensions=self.gate.suspensions, retirements=self.gate.retirements,
                   out_source=self.outbound.source_summary(),
                   out_ticks_transport=self.outbound.ticks["transport"], out_ticks_model=self.outbound.ticks["model"],
                   tx_submitted_bytes=self.outbound.submitted_bytes)
        return out
