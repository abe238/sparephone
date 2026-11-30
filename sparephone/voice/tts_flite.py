"""Text to speech with flite (the small offline synthesizer most Linux distributions package). No GPU, no server.

Nothing reaches disk. flite is run as `flite [-voice NAME] -t TEXT -o /dev/stdout` with a pipe on standard
output and the audio is read from the pipe. Why this exact form, from flite's own source (main/flite_main.c,
src/synth/flite.c, src/speech/cst_wave_io.c):
- `-t TEXT` synthesizes one utterance and saves it with one sequential write (cst_wave_save_riff): a RIFF WAV
  header followed by 16 bit mono samples. That works on a pipe.
- Text read from a file or from standard input (`-f -`) takes another path that first writes an empty WAV and
  then reopens the output to append and seek: that cannot work on a pipe. So the text is one argument, never
  standard input. The argument list is passed to the program directly (no shell). The words are visible to
  other local users in the process list while flite runs, for about a second per sentence.
- Because versions differ, the engine runs one short test sentence when it is built and refuses to load unless
  a WAV arrives on the pipe. It never falls back to a temporary file.

The voice and rate match the service's own greeting (backend_dbus.render_speech): flite's default voice and
default speed. `tts_voice` may name another built-in voice (letters, digits and underscores only: a path or an
address would let flite read a file or fetch one).

Bounds: the text is cleaned and capped, the program gets a deadline, and the audio it may write is capped.
Ceiling: flite writes its WAV only after the whole sentence is synthesized, so the first audio arrives after
the synthesis finishes (a fraction of a second per sentence); the caller can still cut it off at any moment.
The resampler is linear interpolation in pure Python: fine for speech, not for music.
"""
import re
import shutil
import struct
import subprocess
import threading
import unicodedata

from .audio import RATE, Resampler  # noqa: F401  (Resampler lives in audio.py; re-exported here)
from .engines import FLITE_INSTALL, Unavailable
from .tts import SentenceTtsStream

MAX_TEXT_CHARS = 400
MAX_OUTPUT_BYTES = 8 * 1024 * 1024        # one sentence is far below this; about 4 minutes of 16 kHz audio
TIMEOUT_S = 20.0
CHUNK = 3200                              # 100 ms of 16 kHz audio
_VOICE_OK = re.compile(r"[A-Za-z0-9_]{1,32}")


class FliteError(RuntimeError):
    pass


def clean_text(text):
    """Control and format characters (newlines, escapes, bidi marks, zero width) become spaces, the length is
    capped. The result is passed as one argument; nothing here is interpreted by a shell."""
    out = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text or "")
    return " ".join(out.split())[:MAX_TEXT_CHARS]


def _read_exact(stream, n):
    got = b""
    while len(got) < n:
        b = stream.read(n - len(got))
        if not b:
            break
        got += b
    return got


def read_riff_header(stream):
    """Consume a RIFF WAVE header from a byte stream and return (sample_rate, data_bytes or None). Accepts only
    16 bit mono PCM. data_bytes is None when the writer did not know the length (0 or 0xFFFFFFFF)."""
    head = _read_exact(stream, 12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise FliteError("flite did not write a WAV to the pipe")
    rate = None
    for _ in range(16):
        h = _read_exact(stream, 8)
        if len(h) < 8:
            raise FliteError("the WAV ended before its audio")
        cid, size = h[:4], struct.unpack("<I", h[4:])[0]
        if cid == b"data":
            if rate is None:
                raise FliteError("the WAV had no format chunk")
            return rate, (None if size in (0, 0xFFFFFFFF) else size)
        if size > 4096:
            raise FliteError("the WAV header is not what flite writes")
        body = _read_exact(stream, size + (size & 1))
        if cid == b"fmt ":
            if len(body) < 16:
                raise FliteError("the WAV format chunk is cut short")
            fmt, ch, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            if (fmt, ch, bits) != (1, 1, 16) or not 4000 <= rate <= 48000:
                raise FliteError("flite wrote audio that is not 16 bit mono PCM")
    raise FliteError("the WAV header is not what flite writes")


class FliteTts:
    def __init__(self, voice="", timeout_s=TIMEOUT_S, popen=None, which=None, probe=True):
        if voice and not _VOICE_OK.fullmatch(voice):
            raise Unavailable("not available: tts_voice for flite is a built-in voice name "
                              "(letters, digits, underscores), not a path or an address")
        self._exe = (which or shutil.which)("flite")
        if not self._exe:
            raise Unavailable(f"not available: flite is not installed; {FLITE_INSTALL}")
        self.voice, self.timeout_s, self._popen = voice, timeout_s, popen or subprocess.Popen
        self._procs = set()
        self._lock = threading.Lock()
        self.first_audio_ms = []                  # one number per sentence spoken, see SentenceTtsStream
        if probe:
            self._probe()

    def _probe(self):
        try:
            got = sum(len(c) for c in self._synth("Test.", threading.Event()))
        except (FliteError, OSError, ValueError, RuntimeError) as e:
            raise Unavailable("not available: this flite cannot write audio to a pipe "
                              f"({type(e).__name__}: {e}). It needs `flite -t TEXT -o /dev/stdout` to produce "
                              "a WAV; no temporary file is used instead.") from None
        if got == 0:
            raise Unavailable("not available: flite wrote no audio for a test sentence")

    def open(self):
        return SentenceTtsStream(self._synth, self._cancel, sink=self.first_audio_ms)

    def _cancel(self):
        with self._lock:
            procs = list(self._procs)
        for p in procs:
            _kill(p)

    def _synth(self, text, cancelled):
        text = clean_text(text)
        if not text:
            return
        argv = [self._exe]
        if self.voice:
            argv += ["-voice", self.voice]
        argv += ["-t", text, "-o", "/dev/stdout"]
        proc = self._popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           shell=False)
        hit = threading.Event()

        def deadline():
            hit.set()
            _kill(proc)
        timer = threading.Timer(self.timeout_s, deadline)
        timer.daemon = True
        with self._lock:
            self._procs.add(proc)
        timer.start()
        try:
            rate, size = read_riff_header(proc.stdout)
            if size is not None and size > MAX_OUTPUT_BYTES:
                raise FliteError("flite announced more audio than the cap")
            conv = None if rate == RATE else Resampler(rate)
            left, total = size, 0
            while True:
                n = CHUNK if left is None else min(CHUNK, left)
                if n == 0:
                    break
                chunk = proc.stdout.read(n)
                if not chunk:
                    if cancelled.is_set():
                        return
                    if hit.is_set():
                        raise FliteError("flite took too long")
                    if left is not None:
                        raise FliteError("flite's audio was cut short")
                    break
                total += len(chunk)
                if total > MAX_OUTPUT_BYTES:
                    raise FliteError("flite wrote more audio than the cap")
                if left is not None:
                    left -= len(chunk)
                out = conv.feed(chunk) if conv else chunk
                if out:
                    yield out
            if hit.is_set():
                raise FliteError("flite took too long")
            if proc.wait() != 0 and not cancelled.is_set():
                raise FliteError("flite exited with an error")
        finally:
            timer.cancel()
            _kill(proc)
            with self._lock:
                self._procs.discard(proc)
            try:
                proc.stdout.close()
            except Exception:
                pass


def _kill(proc):
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass
