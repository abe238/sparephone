"""In-memory call audio: a beep, then the caller's own audio echoed back two seconds late.

Nothing is sent but silence, and nothing is echoed or measured, until mark_active() says the call is
answered and active. The iPhone may play its ring tone over the audio link before the answer; that
must neither use up the beep nor count as the caller's signal.

Audio is never written to disk and never logged. For mSBC the echo re-sends the caller's coded
frames with fresh H2 headers, so no live codec is needed. Only the beep (encoded before the call)
and the after-call analysis use ffmpeg.
"""
import asyncio
import collections

from probe import msbc

UNIT = msbc.UNIT_SECONDS
CVSD_UNIT_BYTES = 120  # 7.5 ms of 8 kHz 16-bit mono
MAX_STORED_UNITS = 20000  # about 150 s; a call is at most 60 s
CATCH_UP_LIMIT = 0.1  # if the output clock falls this far behind, re-anchor instead of bursting
BEEP_DELAY = 2.0  # seconds after the call becomes active before the beep starts. 0.3 was too early on the
# first real call (2026-11-27): the caller heard the echo but not the beep, so the cellular audio path
# was not open yet when it played.


class EchoDelay:
    """FIFO whose items become due a fixed delay after they were pushed. Bounded."""

    def __init__(self, delay, max_items=int(2.6 / UNIT) + 50):
        self.delay = delay
        self.items = collections.deque()
        self.max_items = max_items

    def push(self, now, item):
        self.items.append((now, item))
        while len(self.items) > self.max_items:
            self.items.popleft()

    def pop_due(self, now):
        if self.items and now - self.items[0][0] >= self.delay:
            return self.items.popleft()[1]
        return None


class AudioEngine:
    def __init__(self, codec, send, now, ffmpeg="ffmpeg", beep_seconds=1.0, echo_delay=2.0, beep_hz=440):
        self.codec = codec  # "msbc" or "cvsd"
        self.send = send
        self.now = now
        self.ffmpeg = ffmpeg
        self.beep_seconds = beep_seconds
        self.echo = EchoDelay(echo_delay)
        self.beep_hz = beep_hz
        self.stop = False
        # inbound bookkeeping
        self.reassembler = msbc.MsbcReassembler()
        self.in_frames = []
        self.in_pcm = bytearray()
        self.cvsd_pending = bytearray()
        self.in_packets = 0
        self.in_bytes = 0
        self.in_bad_status = 0
        self.first_in = None
        self.last_in = None
        self.longest_gap = 0.0
        # outbound bookkeeping
        self.tick = 0
        self.sent_units = 0
        self.late_ticks = 0
        self.h2 = msbc.H2Writer()
        self.beep_units = []
        self.silence = None
        # call window (set by mark_active / mark_end)
        self.active_time = None
        self.end_time = None
        self.beep_from = None
        self.active_frame_index = 0
        self.active_pcm_offset = 0
        self.pre_active_packets = 0
        self.framing_base = (0, 0, 0, 0)

    # -- preparation (uses ffmpeg for mSBC, before the call) --
    def prepare(self):
        if self.codec == "msbc":
            beep = msbc.tone_pcm(self.beep_hz, self.beep_seconds, msbc.RATE)
            self.beep_units = msbc.encode_frames(beep, self.ffmpeg)
            self.silence = msbc.encode_frames(bytes(msbc.RATE * 2 // 5), self.ffmpeg)[-1]
        else:
            beep = msbc.tone_pcm(self.beep_hz, self.beep_seconds, 8000)
            self.beep_units = [beep[i : i + CVSD_UNIT_BYTES].ljust(CVSD_UNIT_BYTES, b"\0")
                               for i in range(0, len(beep), CVSD_UNIT_BYTES)]
            self.silence = bytes(CVSD_UNIT_BYTES)

    # -- call window --
    def mark_active(self, t=None):
        """The call is answered and active: from here on the beep is sent, the echo runs and the
        inbound counters measure the call. Idempotent."""
        if self.active_time is not None:
            return
        self.active_time = self.now() if t is None else t
        self.pre_active_packets = self.in_packets
        self.in_packets = self.in_bytes = self.in_bad_status = 0
        self.first_in = self.last_in = None
        self.longest_gap = 0.0
        self.cvsd_pending.clear()
        self.framing_base = self._framing_totals()
        self.active_frame_index = len(self.in_frames)
        self.active_pcm_offset = len(self.in_pcm)
        self.beep_from = self.tick + round(BEEP_DELAY / UNIT)

    def _framing_totals(self):
        r = self.reassembler
        return (r.units, r.resyncs, r.seq_gaps, r.dropped_bytes)

    def framing_stats(self):
        """(units, resyncs, seq_gaps, dropped_bytes) of the mSBC reassembler within the call window."""
        return tuple(now - base for now, base in zip(self._framing_totals(), self.framing_base))

    def mark_end(self):
        if self.end_time is None:
            self.end_time = self.now()

    def call_seconds(self):
        if self.active_time is None:
            return 0.0
        return (self.end_time if self.end_time is not None else self.now()) - self.active_time

    def longest_gap_total(self):
        """Longest silence inside the call window: between packets, from the start of the call to the
        first packet, and from the last packet to the end. A link that dies mid-call is a long gap."""
        if self.active_time is None:
            return self.longest_gap
        end = self.end_time if self.end_time is not None else self.now()
        if self.first_in is None:
            return end - self.active_time
        return max(self.longest_gap, self.first_in - self.active_time, end - self.last_in)

    # -- inbound --
    def on_sco_packet(self, packet):
        """Sink for HCI SCO data packets: needs .data and .packet_status (0 means correctly received)."""
        t = self.now()
        if self.last_in is not None:
            self.longest_gap = max(self.longest_gap, t - self.last_in)
        if self.first_in is None:
            self.first_in = t
        self.last_in = t
        self.in_packets += 1
        data = bytes(packet.data)
        self.in_bytes += len(data)
        if int(packet.packet_status) != 0:
            self.in_bad_status += 1
            self.reassembler.mark_loss()
            self.cvsd_pending.clear()
            return
        if self.codec == "msbc":
            for frame in self.reassembler.feed(data):
                if len(self.in_frames) < MAX_STORED_UNITS:
                    self.in_frames.append(frame)
                if self.active_time is not None:
                    self.echo.push(t, frame)
        else:
            if len(self.in_pcm) < MAX_STORED_UNITS * CVSD_UNIT_BYTES:
                self.in_pcm.extend(data)
            self.cvsd_pending.extend(data)
            while len(self.cvsd_pending) >= CVSD_UNIT_BYTES:
                if self.active_time is not None:
                    self.echo.push(t, bytes(self.cvsd_pending[:CVSD_UNIT_BYTES]))
                del self.cvsd_pending[:CVSD_UNIT_BYTES]

    # -- outbound --
    def next_unit(self):
        """The payload for the next 7.5 ms tick: silence until the call is active, then the beep,
        then due echo, else silence."""
        payload = None
        if self.beep_from is not None:
            if self.beep_from <= self.tick < self.beep_from + len(self.beep_units):
                payload = self.beep_units[self.tick - self.beep_from]
            else:
                payload = self.echo.pop_due(self.now())
        if payload is None:
            payload = self.silence
        self.tick += 1
        return self.h2.wrap(payload) if self.codec == "msbc" else payload

    async def run_output(self):
        next_time = self.now()
        while not self.stop:
            delay = next_time - self.now()
            if delay > 0:
                await asyncio.sleep(delay)
            elif -delay > CATCH_UP_LIMIT:
                self.late_ticks += 1
                next_time = self.now()
            self.send(self.next_unit())
            self.sent_units += 1
            next_time += UNIT

    # -- after the call --
    def inbound_pcm(self):
        """Decode the caller audio of the call window held in memory. Returns (pcm, sample_rate)."""
        if self.codec == "msbc":
            return msbc.decode_frames(self.in_frames[self.active_frame_index:], self.ffmpeg), msbc.RATE
        return bytes(self.in_pcm[self.active_pcm_offset:]), 8000

    def nominal_bytes_per_second(self):
        return 8000 if self.codec == "msbc" else 16000

    def audio_seconds(self):
        return 0.0 if self.first_in is None else self.last_in - self.first_in
