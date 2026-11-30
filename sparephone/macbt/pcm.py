"""Pure PCM for the Mac call audio path. Standard library only.

Nothing here opens a file, a socket or a device, and nothing is ever stored beyond the bounded buffers named
below; call audio must never reach disk or a log (the strict source scan in the Mac tests holds this module to
that). No locks are held across a filter run.

* `Interpolator` (8 kHz to 16 kHz) and `Decimator` (16 kHz to 8 kHz): a 31-tap half-band filter (Blackman
  window). The even outputs of the interpolator copy the input; the odd ones use 16 symmetric taps (8 products
  after folding). State carries across chunks, so chunk boundaries change no output sample, and an odd byte at
  the end of a chunk is carried to the next, so 16-bit samples never misalign. Latency: 8 input samples
  (interpolator) and 15 input samples (decimator), about 1 ms each.
* `Framer`: cuts a byte stream into whole frames of a fixed size.
* `UplinkRing`: the agent's speech at 8 kHz, waiting for the transport. Cushion rules copied from the Linux
  `TxCushion` so the agent's flush and barge-in arithmetic carries over: each burst is primed with 150 ms; a
  burst shorter than that plays after 150 ms with no new data. Cap 30 s, oldest dropped and counted. A flush
  advances a generation, so audio read before the flush and appended after it is discarded.
"""
import array
import math
import sys
import threading

HALF_TAPS = 8                       # odd taps on each side of the centre: 1, 3, ... 15
_BIG_ENDIAN = sys.byteorder == "big"


def _odd_taps():
    """c(m) for m = 1, 3, ..., 15: a Blackman-windowed sinc(m/2), scaled so the odd taps of each side sum to 0.25
    (so a constant input comes out unchanged: the decimator's centre tap of 0.5 plus both sides makes 1.0)."""
    raw = []
    for j in range(HALF_TAPS):
        m = 2 * j + 1
        window = 0.42 + 0.5 * math.cos(math.pi * m / 16) + 0.08 * math.cos(2 * math.pi * m / 16)
        raw.append(math.sin(math.pi * m / 2) / (math.pi * m / 2) * window)
    scale = 0.25 / sum(raw)
    return tuple(c * scale for c in raw)


C = _odd_taps()


def _samples(data):
    out = array.array("h")
    out.frombytes(data)
    if _BIG_ENDIAN:
        out.byteswap()
    return out


def _bytes(samples):
    out = array.array("h", samples)
    if _BIG_ENDIAN:
        out.byteswap()
    return out.tobytes()


def _clip(value):
    v = int(round(value))
    return 32767 if v > 32767 else -32768 if v < -32768 else v


class _Stream:
    """Odd-byte carry and a sample history shared by the two filters."""

    PAST = FUTURE = 0

    def __init__(self):
        self.reset()

    def reset(self):
        self.carry = b""
        self.buf = [0] * self.PAST       # history before the first sample reads as silence
        self.pos = self.PAST             # index in buf of the next sample to produce an output for

    def _take(self, data):
        data = self.carry + bytes(data)
        even = len(data) & ~1
        self.carry = data[even:]
        if even:
            self.buf.extend(_samples(data[:even]))


class Interpolator(_Stream):
    """8 kHz s16le in, 16 kHz s16le out (two output samples per input sample)."""
    PAST, FUTURE = HALF_TAPS - 1, HALF_TAPS

    def feed(self, data):
        self._take(data)
        buf, pos, out = self.buf, self.pos, []
        while pos + self.FUTURE < len(buf):
            odd = 0.0
            for j in range(HALF_TAPS):
                odd += C[j] * (buf[pos - j] + buf[pos + 1 + j])
            out.append(buf[pos])
            out.append(_clip(2 * odd))
            pos += 1
        drop = pos - self.PAST
        if drop > 0:
            del buf[:drop]
            pos -= drop
        self.pos = pos
        return _bytes(out)


class Decimator(_Stream):
    """16 kHz s16le in, 8 kHz s16le out (one output sample per two input samples)."""
    PAST, FUTURE = 2 * HALF_TAPS - 1, 2 * HALF_TAPS - 1

    def feed(self, data):
        self._take(data)
        buf, pos, out = self.buf, self.pos, []
        while pos + self.FUTURE < len(buf):
            acc = 0.5 * buf[pos]
            for j in range(HALF_TAPS):
                acc += C[j] * (buf[pos + 2 * j + 1] + buf[pos - 2 * j - 1])
            out.append(_clip(acc))
            pos += 2
        drop = pos - self.PAST
        if drop > 0:
            del buf[:drop]
            pos -= drop
        self.pos = pos
        return _bytes(out)


class Framer:
    """Whole frames of `size` bytes out of a byte stream; the remainder waits for the next feed."""

    def __init__(self, size=640):
        self.size = size
        self.pending = bytearray()

    def feed(self, data):
        self.pending += data
        frames = []
        while len(self.pending) >= self.size:
            frames.append(bytes(self.pending[:self.size]))
            del self.pending[:self.size]
        return frames

    def clear(self):
        self.pending.clear()


class UplinkRing:
    """The agent's speech at 8 kHz s16le, between the tx thread (append) and the pacer (take).

    `take(n, now)` returns exactly n bytes of speech, or None when the unit must be silence (priming, idle or
    dry). `flush()` returns the seconds dropped and advances `generation`; `append(generation, data)` discards
    data carrying an older generation (a writer that read before the flush and appends after it)."""

    BYTES_PER_S = 16000
    PREBUF_S = 0.15
    CAP_S = 30.0
    UNDERRUN_WINDOW_S = 0.25        # speech that resumes this soon after the ring ran dry was one burst that starved

    def __init__(self, *, prebuf_s=PREBUF_S, cap_s=CAP_S):
        self.lock = threading.Lock()
        self.prime_bytes = int(prebuf_s * self.BYTES_PER_S) & ~1
        self.prebuf_s = prebuf_s
        self.cap_bytes = int(cap_s * self.BYTES_PER_S) & ~1
        self.pending = bytearray()
        self.generation = 0
        self.playing = False
        self.last_data = None
        # counters
        self.primes = 0
        self.underruns = 0           # the ring ran dry and the agent's speech resumed within UNDERRUN_WINDOW_S
        self._dry_at = None
        self.dropped_bytes = 0       # overflow beyond the cap, oldest first
        self.stale_bytes = 0         # data appended with an old generation, discarded
        self.flushed_bytes = 0
        self.flushes = 0

    def append(self, generation, data, now):
        """Queue speech. False when `generation` is not current (the data is discarded and counted)."""
        data = bytes(data[:len(data) & ~1])
        with self.lock:
            if generation != self.generation:
                self.stale_bytes += len(data)
                return False
            if self._dry_at is not None:
                if now - self._dry_at <= self.UNDERRUN_WINDOW_S:
                    self.underruns += 1
                self._dry_at = None
            self.pending += data
            self.last_data = now
            over = len(self.pending) - self.cap_bytes
            if over > 0:
                del self.pending[:over]
                self.dropped_bytes += over
        return True

    def note_stale(self, n):
        """Count `n` bytes the pacer discarded as stale before they reached the filter (the bytes it was handed)."""
        with self.lock:
            self.stale_bytes += n

    def take(self, n, now):
        n &= ~1
        with self.lock:
            if not self.playing:
                ready = len(self.pending) >= self.prime_bytes
                short = bool(self.pending) and self.last_data is not None and now - self.last_data >= self.prebuf_s
                if not (ready or short):
                    return None
                self.playing = True
                self.primes += 1
            if not self.pending:
                self.playing = False        # ran dry: the next audio primes again
                if self._dry_at is None:
                    self._dry_at = now
                return None
            chunk = bytes(self.pending[:n])
            del self.pending[:len(chunk)]
            if len(chunk) < n:
                chunk += bytes(n - len(chunk))      # the tail of a burst, padded with silence
                self.playing = False
                self._dry_at = now
            return chunk

    def flush(self):
        """Drop everything queued. Returns the seconds dropped."""
        with self.lock:
            dropped = len(self.pending)
            self.pending.clear()
            self.generation += 1
            self.playing = False
            self.last_data = None
            self._dry_at = None
            self.flushed_bytes += dropped
            self.flushes += 1
        return dropped / self.BYTES_PER_S

    def queued_s(self):
        with self.lock:
            return len(self.pending) / self.BYTES_PER_S
