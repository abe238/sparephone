"""mSBC framing for HFP over a transparent eSCO link, plus the ffmpeg pipe codec and PCM helpers.

Unit on the air: 2-byte H2 header (0x01, then 0x08/0x38/0xC8/0xF8 for sequence 0..3), a
57-byte mSBC frame starting 0xAD, and one padding byte: 60 bytes per 7.5 ms. Standard library only.
"""
import array
import math
import subprocess

H2_SECOND = (0x08, 0x38, 0xC8, 0xF8)
FRAME_LEN = 57
UNIT_LEN = 60
SYNC = 0xAD
RATE = 16000
UNIT_SECONDS = 0.0075  # 120 samples of 16 kHz audio per frame

FFMPEG_ENCODE = [
    "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", "16000", "-ac", "1", "-i", "pipe:0",
    "-c:a", "sbc", "-msbc", "1", "-f", "sbc", "pipe:1",
]
FFMPEG_DECODE = [
    "-hide_banner", "-loglevel", "error", "-f", "sbc", "-i", "pipe:0",
    "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1",
]


class H2Writer:
    """Wraps 57-byte frames into 60-byte units with a rolling sequence number."""

    def __init__(self):
        self.seq = 0

    def wrap(self, frame):
        if len(frame) != FRAME_LEN or frame[0] != SYNC:
            raise ValueError("not a 57-byte mSBC frame")
        unit = bytes((0x01, H2_SECOND[self.seq])) + bytes(frame) + b"\x00"
        self.seq = (self.seq + 1) % 4
        return unit


class MsbcReassembler:
    """Rebuilds 60-byte units from SCO packets of any size. Resynchronizes after loss."""

    def __init__(self):
        self.buf = bytearray()
        self.last_seq = None
        self.units = 0
        self.resyncs = 0
        self.dropped_bytes = 0
        self.seq_gaps = 0

    def mark_loss(self):
        """A packet arrived with a bad status or was missed: drop partial data and resync."""
        if self.buf:
            self.dropped_bytes += len(self.buf)
        self.buf.clear()
        self.last_seq = None
        self.resyncs += 1

    def _find_sync(self):
        buf = self.buf
        start = 0
        while True:
            i = buf.find(b"\x01", start)
            if i < 0 or i + 2 >= len(buf):
                return i
            if buf[i + 1] in H2_SECOND and buf[i + 2] == SYNC:
                return i
            start = i + 1

    def feed(self, data):
        """Add packet bytes; return the list of complete 57-byte frames now available."""
        self.buf.extend(data)
        frames = []
        while True:
            i = self._find_sync()
            if i < 0:
                self.dropped_bytes += len(self.buf)
                self.buf.clear()
                break
            if i > 0:
                self.dropped_bytes += i
                self.resyncs += 1
                self.last_seq = None
                del self.buf[:i]
            if len(self.buf) < UNIT_LEN:
                break
            seq = H2_SECOND.index(self.buf[1])
            if self.last_seq is not None and seq != (self.last_seq + 1) % 4:
                self.seq_gaps += 1
            self.last_seq = seq
            frames.append(bytes(self.buf[2 : 2 + FRAME_LEN]))
            del self.buf[:UNIT_LEN]
            self.units += 1
        return frames


# --- ffmpeg pipes ------------------------------------------------------------


def _run_ffmpeg(args, data, ffmpeg):
    try:
        done = subprocess.run([ffmpeg, *args], input=data, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"ffmpeg failed to run: {error}")
    if done.returncode != 0:
        raise RuntimeError("ffmpeg exited with an error")
    return done.stdout


def encode_frames(pcm, ffmpeg="ffmpeg"):
    """16 kHz mono s16le PCM -> list of 57-byte mSBC frames."""
    out = _run_ffmpeg(FFMPEG_ENCODE, pcm, ffmpeg)
    if not out or len(out) % FRAME_LEN:
        raise RuntimeError("ffmpeg mSBC encoder output is not a whole number of 57-byte frames")
    frames = [out[i : i + FRAME_LEN] for i in range(0, len(out), FRAME_LEN)]
    if any(f[0] != SYNC for f in frames):
        raise RuntimeError("ffmpeg mSBC frame does not start with 0xAD")
    return frames


def decode_frames(frames, ffmpeg="ffmpeg"):
    """List of 57-byte mSBC frames -> 16 kHz mono s16le PCM."""
    if not frames:
        return b""
    return _run_ffmpeg(FFMPEG_DECODE, b"".join(frames), ffmpeg)


# --- PCM helpers -------------------------------------------------------------


def tone_pcm(freq, seconds, rate, amplitude=0.3):
    peak = int(32767 * amplitude)
    n = int(rate * seconds)
    samples = array.array("h", (int(peak * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)))
    return samples.tobytes()


def rms(pcm):
    """RMS of little-endian int16 PCM, in LSB units."""
    if len(pcm) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def signal_windows(pcm, rate, skip_seconds=0.0, floor=200.0, window_seconds=0.1):
    """Count 100 ms windows (after skip_seconds) whose RMS is at or above floor.

    Returns (windows_total, windows_above_floor, max_rms).
    """
    step = int(rate * window_seconds) * 2
    start = int(rate * skip_seconds) * 2
    total = above = 0
    peak = 0.0
    for i in range(start, len(pcm) - step + 1, step):
        level = rms(pcm[i : i + step])
        total += 1
        peak = max(peak, level)
        if level >= floor:
            above += 1
    return total, above, peak
