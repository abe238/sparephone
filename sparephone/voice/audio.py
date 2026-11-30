"""Line format: raw 16 kHz mono s16le PCM, cut into 20 ms frames (the phone service's audio sockets)."""
import array
import sys

RATE = 16000
FRAME_MS = 20
FRAME_S = FRAME_MS / 1000
FRAME_BYTES = RATE * 2 * FRAME_MS // 1000          # 640
BYTES_PER_S = RATE * 2


def pcm_ms(nbytes):
    return nbytes * 1000 // BYTES_PER_S


def silence(ms):
    return bytes(BYTES_PER_S * ms // 1000 // 2 * 2)


def rms(frame):
    """Root mean square of an s16le frame (pure Python: audioop is gone in Python 3.13)."""
    if len(frame) < 2:
        return 0
    a = array.array("h")
    a.frombytes(frame[:len(frame) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return int((sum(x * x for x in a) / len(a)) ** 0.5)


class Resampler:
    """Streaming linear-interpolation resampler for 16 bit mono: bytes in at `src_rate`, bytes out at RATE."""

    def __init__(self, src_rate, dst_rate=RATE):
        self._step = src_rate / dst_rate          # source samples advanced per output sample
        self._pos = 0.0
        self._tail = array.array("h")
        self._odd = b""

    def feed(self, data):
        data = self._odd + data
        self._odd = data[len(data) // 2 * 2:]
        a = array.array("h")
        a.frombytes(data[:len(data) // 2 * 2])
        if sys.byteorder == "big":
            a.byteswap()
        buf = self._tail + a
        out, pos, n = array.array("h"), self._pos, len(buf)
        while pos + 1 < n:
            i = int(pos)
            out.append(int(buf[i] + (buf[i + 1] - buf[i]) * (pos - i)))
            pos += self._step
        k = int(pos)
        self._tail, self._pos = buf[k:], pos - k
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()
