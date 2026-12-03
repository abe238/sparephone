"""Voicemail: after the auto-answer greeting, a tone, then the caller's message is recorded (docs/SERVICE.md, "Voicemail").

The service side is small and stdlib only: the tone, the far-side tap the backends hand out, and one Recording that
writes message.wav, then greeting.wav (the notice as played), then meta.json. It RECEIVES only: nothing here writes into the call except the tone, which goes
through the same player as the greeting. The microphone is never involved.

Transcription is NOT done by the service. `sparephone voicemail transcribe ID` runs the local speech engine from the
voice config on a saved message, in its own process, and writes transcript.txt beside it.

Storage, one folder per message (the folder name is the message id):
    <state>/voicemail/                       0700
        20261201T093012Z-in-3/               0700   UTC start time, then the service's call id
            message.wav                      0600   16 kHz mono 16 bit; written as message.wav.part, renamed when complete
            greeting.wav                     0600   the greeting and the tone exactly as played (the recorded notice)
            meta.json                        0600   written LAST, through a temp file and a rename
            transcript.txt                   0600   only after `sparephone voicemail transcribe ID`
The call id alone repeats after every service start (in-1, in-2, ...), so it never names the folder by itself. A folder
is created with an exclusive mkdir: a message never overwrites another.

meta.json never holds a number: `caller` is the contact NAME when the number is one of the owner's contacts, "owner"
for the owner, and the literal "number" for anyone else (a hidden caller included)."""
import argparse
import array
import io
import json
import logging
import math
import os
import queue
import re
import sys
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

from . import paths
from .policy import same_number

log = logging.getLogger("sparephone")

RATE = 16000
FRAME_BYTES = 640                       # 20 ms of 16 kHz mono s16le, as on audio-rx.sock
FRAME_S = FRAME_BYTES / (RATE * 2)
BEEP_HZ, BEEP_S, BEEP_AMP = 1000, 0.4, 8000
SPEECH_RMS = 500                        # the voice agent's energy floor (voice/vad.py EnergyVad): above line echo
SPEECH_MIN_FRAMES = 10                  # 0.2 s of speech in all before "silence after speech" may end a message
NO_SPEECH_S = 8.0                       # nothing said at all for this long: the message ends
TAP_FRAMES = 500                        # a tap holds at most 10 s of audio; past that, new chunks are dropped
ENDED_BY = ("hangup", "silence", "max", "safety", "error")
ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9-]{1,40}$")
MESSAGE, PART, META, TRANSCRIPT = "message.wav", "message.wav.part", "meta.json", "transcript.txt"
GREETING = "greeting.wav"
# A rendered greeting with less VOICED audio than this per character of its text was cut off. Voiced: 20 ms frames at
# SPEECH_RMS or more, so silence padding does not count. Measured with flite: about 0.061 s a character in all, of
# which 0.035 to 0.040 s is voiced; the first 4.1 s of a 100-character render has 2.58 s voiced, under this floor
# (2.8 s). It catches gross truncation, not a missing word. Characters as spoken: whitespace runs count as one. With
# voicemail on, the speech server's render is refused below it, and voicemail does not record after a greeting that
# played less; with voicemail off it plays no part.
GREETING_S_PER_CHAR = 0.028


def spoken_len(text):
    """Characters of `text` as spoken: each run of whitespace (an indented line break too) counts as one space."""
    return len(" ".join((text or "").split()))


def greeting_floor_s(text):
    return GREETING_S_PER_CHAR * spoken_len(text)


def voiced_s(pcm):
    """Seconds of 16 kHz mono s16le `pcm` in 20 ms frames whose RMS reaches SPEECH_RMS (the recorder's speech floor)."""
    n = sum(1 for i in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES) if rms(pcm[i:i + FRAME_BYTES]) >= SPEECH_RMS)
    return n * FRAME_S


def greeting_whole(text, pcm):
    """True when `pcm` (the greeting as rendered or played) has at least the floor's voiced length for `text`."""
    return isinstance(pcm, (bytes, bytearray)) and voiced_s(pcm) >= greeting_floor_s(text)


def folder(state=None):
    return Path(state or paths.state_dir()) / "voicemail"


def beep_pcm(hz=BEEP_HZ, secs=BEEP_S, amp=BEEP_AMP):
    """The tone after the greeting: a sine with 10 ms ramps (no click), s16le mono at 16 kHz."""
    n, ramp = int(RATE * secs), int(RATE * 0.01)
    out = array.array("h", bytes(2 * n))
    for i in range(n):
        g = min(1.0, i / ramp, (n - 1 - i) / ramp)
        out[i] = int(amp * g * math.sin(2 * math.pi * hz * i / RATE))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def rms(frame):
    a = array.array("h", frame[: len(frame) & ~1])
    if sys.byteorder != "little":
        a.byteswap()
    return math.sqrt(sum(v * v for v in a) / len(a)) if a else 0.0


def caller_label(cfg, number):
    """"owner", a contact NAME, or "number". Never the digits."""
    number = number or ""
    if number and cfg.is_owner(number):
        return "owner"
    for name, n in sorted((getattr(cfg, "contacts", None) or {}).items()):
        if number and same_number(number, n):
            return name
    return "number"


class FarTap:
    """The far side of one call, handed to the voicemail recorder by a backend (CallAudio, SimAudio). The backend's
    pump calls push(chunk) and never waits: a full tap drops the chunk. end() (at audio stop) wakes the reader with
    b"". read(timeout) returns a chunk, None when nothing came in time, or b"" once ended."""

    def __init__(self, on_close=None):
        self._q = queue.Queue(maxsize=TAP_FRAMES)
        self._on_close = on_close
        self.ended = False
        self.dropped = 0

    def push(self, chunk):
        if self.ended:
            return
        try:
            self._q.put_nowait(bytes(chunk))
        except queue.Full:
            self.dropped += 1

    def end(self):
        self.ended = True
        try:
            self._q.put_nowait(b"")
        except queue.Full:
            pass                               # read() sees `ended` once the queue drains

    def read(self, timeout=0.1):
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return b"" if self.ended else None

    def close(self):
        self.ended = True
        cb, self._on_close = self._on_close, None
        if cb:
            try:
                cb(self)
            except Exception:
                pass


def _utc_stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def wav_bytes(pcm):
    """16 kHz mono 16 bit PCM as a whole WAV file, in memory."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm[: len(pcm) & ~1])
    return buf.getvalue()


def _write_private(path, data):
    """`data` at `path`, 0600, through a temp name and a rename: a reader sees the old file or the whole new one."""
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Recording:
    """One message. feed() each chunk of the far side; it returns "silence" or "max" when the message is over, else
    None. idle() is the same verdict when no audio came (wall clock as a backstop). close(ended_by) closes the WAV,
    renames it to message.wav, writes greeting.wav (the notice as played, held in memory until then: never fed, so it
    counts toward no limit) and meta.json last. close() is safe to call once whatever happened before."""

    def __init__(self, root, call_id, caller, max_s, silence_s, clock=time.time, mono=time.monotonic, greeting=None):
        root = paths.ensure_private_dir(root)
        self.started = clock()
        self.call_id, self.caller = str(call_id), caller
        self.max_s, self.silence_s = float(max_s), float(silence_s)
        self._mono = mono
        base, n = f"{_utc_stamp(self.started)}-{re.sub(r'[^A-Za-z0-9-]', '-', self.call_id)[:32]}", 1
        while True:                            # exclusive: a message never replaces another
            self.id = base if n == 1 else f"{base}-{n}"
            self.dir = root / self.id
            try:
                os.mkdir(self.dir, 0o700)
                break
            except FileExistsError:
                n += 1
        os.chmod(self.dir, 0o700)
        fd = os.open(self.dir / PART, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self._f = os.fdopen(fd, "wb")
        self._w = wave.open(self._f, "wb")
        self._w.setnchannels(1)
        self._w.setsampwidth(2)
        self._w.setframerate(RATE)
        self.frames = 0                        # 20 ms frames written
        self.speech_frames = 0
        self.silent_run = 0                    # frames since the last speech frame
        self._carry = b""
        self._t0 = mono()
        self._last_speech = None               # monotonic time of the last speech frame
        self.closed = False
        self.meta = None
        self._greeting = greeting              # 16 kHz mono s16le, or None (no notice to keep)

    @property
    def duration_s(self):
        return round(self.frames * FRAME_S, 2)

    @property
    def spoke(self):
        return self.speech_frames >= SPEECH_MIN_FRAMES

    def feed(self, chunk):
        data = self._carry + chunk
        whole = len(data) - len(data) % FRAME_BYTES
        self._carry = data[whole:]
        for i in range(0, whole, FRAME_BYTES):
            why = self.verdict()
            if why:
                return why
            frame = data[i:i + FRAME_BYTES]
            self._w.writeframesraw(frame)
            self.frames += 1
            if rms(frame) >= SPEECH_RMS:
                self.speech_frames += 1
                self.silent_run = 0
                self._last_speech = self._mono()
            else:
                self.silent_run += 1
        return self.verdict()

    def idle(self):
        return self.verdict()

    def verdict(self):
        """Audio time (frames written) or wall time, whichever is further: frames fed faster than real time end
        the message on their own clock, and a far side that sends nothing still ends it on time."""
        now = self._mono()
        t = max(self.frames * FRAME_S, now - self._t0)
        if t >= self.max_s:
            return "max"
        if not self.spoke:
            return "silence" if t >= NO_SPEECH_S else None
        quiet = max(self.silent_run * FRAME_S, now - self._last_speech)
        return "silence" if quiet >= self.silence_s else None

    def discard(self):
        """Close and delete everything written so far (the part file and the folder): nothing of this message is kept,
        and close() after it does nothing. Never raises: each step is tried on its own, so the part file goes even
        when another step fails; what could not be deleted is logged with the folder id for the owner to delete."""
        if self.closed:
            return
        self.closed = True
        for step in (self._w.close, self._f.close):
            try:
                step()
            except Exception as e:
                log.warning("voicemail %s: closing the discarded message failed (%s)", self.id, type(e).__name__)
        names = [PART]
        try:
            names += [n for n in os.listdir(self.dir) if n != PART]
        except Exception as e:
            log.warning("voicemail %s: listing the discarded message failed (%s)", self.id, type(e).__name__)
        for name in names:
            try:
                os.unlink(self.dir / name)
            except FileNotFoundError:
                pass
            except Exception as e:
                log.error("voicemail %s: could not delete %s of a discarded message (%s); delete the folder %s by hand",
                          self.id, name, type(e).__name__, self.id)
        try:
            os.rmdir(self.dir)
        except Exception as e:
            log.error("voicemail %s: could not remove the folder of a discarded message (%s); delete the folder %s by "
                      "hand", self.id, type(e).__name__, self.id)

    def close(self, ended_by):
        if self.closed:
            return self.meta
        self.closed = True
        try:
            self._w.close()                    # writes the header's final sizes; leaves our file object open
            self._f.flush()
            os.fsync(self._f.fileno())
        finally:
            self._f.close()
        os.replace(self.dir / PART, self.dir / MESSAGE)
        g = self._greeting
        if g is not None:                      # a failure here leaves no meta.json: a message without its notice is not complete
            _write_private(self.dir / GREETING, wav_bytes(g))
        self.meta = {"id": self.id, "call_id": self.call_id, "started": _iso(self.started),
                     "duration_s": self.duration_s, "caller": self.caller,
                     "ended_by": ended_by if ended_by in ENDED_BY else "error", "speech": self.spoke,
                     "greeting_file": GREETING if g is not None else None,
                     "greeting_s": round(len(g) // 2 / RATE, 2) if g is not None else None}
        _write_private(self.dir / META, (json.dumps(self.meta, indent=1) + "\n").encode())
        return self.meta


# ---------------------------------------------------------------- reading the folder (the commands, status)

def _meta(d):
    try:
        with open(d / META) as f:
            m = json.load(f)
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


def _complete(root):
    """Complete messages (a folder with meta.json), newest first, read one at a time."""
    try:
        names = sorted((n for n in os.listdir(root) if ID_RE.match(n)), reverse=True)
    except OSError:
        return
    for n in names:
        m = _meta(Path(root) / n)
        if m is not None:
            yield dict(m, id=n)


def messages(root):
    return list(_complete(root))


def latest(root):
    """(id, started) of the newest complete message, or (None, None). For status: reads one meta.json."""
    for m in _complete(root):
        return m["id"], m.get("started")
    return None, None


def message_dir(root, ident):
    """The folder of message `ident`, or None. The id is checked before it becomes a path."""
    if not isinstance(ident, str) or not ID_RE.match(ident):
        return None
    d = Path(root) / ident
    return d if (d / META).is_file() else None


def local_stt(voice_cfg):
    """The local speech-to-text engine from the voice config. A config that names the remote ear gets the local
    choice instead: a voicemail never leaves this computer. Imported here only, so the service never loads it."""
    import dataclasses
    from .voice import engines
    if getattr(voice_cfg, "stt", "auto") == "remote":
        voice_cfg = dataclasses.replace(voice_cfg, stt="auto")
    return engines.pick_stt(voice_cfg, note=False)


def transcribe_pcm(stt, pcm, timeout=900.0, sleep=time.sleep):
    stream = stt.open()
    for i in range(0, len(pcm), FRAME_BYTES):
        stream.feed(pcm[i:i + FRAME_BYTES])
    stream.finish()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for ev in stream.poll():
            if ev.kind == "final":
                return ev.text.strip()
            if ev.kind == "error":
                raise RuntimeError(f"the speech engine failed ({ev.why or 'no reason given'})")
        sleep(0.05)
    stream.cancel()
    raise TimeoutError("the speech engine gave no transcript in time")


def transcribe(root, ident, make_stt=None):
    """Write transcript.txt (0600) beside message `ident`; returns the text."""
    d = message_dir(root, ident)
    if d is None:
        raise LookupError(ident)
    with wave.open(str(d / MESSAGE), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise ValueError("message.wav is not 16 kHz mono 16 bit")
        pcm = w.readframes(w.getnframes())
    if make_stt is None:
        from .voice import config as vconfig
        make_stt = lambda: local_stt(vconfig.load()).engine       # noqa: E731
    text = transcribe_pcm(make_stt(), pcm)
    _write_private(d / TRANSCRIPT, (text + "\n").encode())
    return text


# ---------------------------------------------------------------- `sparephone voicemail`

def _parser():
    from .commands import Parser, launcher
    L = launcher()
    p = Parser("voicemail", "Messages callers left after the auto-answer greeting (docs/SERVICE.md, \"Voicemail\"). "
                            "Reads the state folder only; the service is not asked.",
               [f"{L} voicemail list", f"{L} voicemail show 20261201T093012Z-in-3",
                f"{L} voicemail transcribe 20261201T093012Z-in-3"],
               usage="sparephone voicemail list | show ID | transcribe ID")
    sub = p.add_subparsers(dest="verb", metavar="list|show|transcribe", parser_class=argparse.ArgumentParser)
    sub.add_parser("list", help="newest first: id, when, caller, seconds", allow_abbrev=False)
    for verb, what in (("show", "print the message's details and its transcript"),
                       ("transcribe", "run the local speech engine from the voice config on the message; "
                                      "writes transcript.txt beside it")):
        s = sub.add_parser(verb, help=what, allow_abbrev=False)
        s.add_argument("id", metavar="ID")
    return p


def _row(m):
    g = f"  greeting {m.get('greeting_s', '?')} s kept" if m.get("greeting_file") else ""
    return f"{m['id']}  {m.get('started', '?')}  {m.get('caller', '?')}  {m.get('duration_s', '?')} s{g}"


def main(argv, root=None, make_stt=None, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    p = _parser()
    a = p.parse_args(argv)                     # help and usage errors exit here, before any folder is read
    if not a.verb:
        p.print_help(err)
        return 2
    root = Path(root) if root else folder()
    if a.verb == "list":
        rows = messages(root)
        if not rows:
            print("no messages", file=out)
        for m in rows:
            print(_row(m), file=out)
        return 0
    d = message_dir(root, a.id)
    if d is None:
        print(f"no message {a.id!r} (see: sparephone voicemail list)", file=err)
        return 1
    if a.verb == "show":
        m = _meta(d) or {}
        for k in ("id", "call_id", "started", "duration_s", "caller", "ended_by", "greeting_file", "greeting_s"):
            print(f"{k}: {m.get(k)}", file=out)
        try:
            text = (d / TRANSCRIPT).read_text().strip()
            print("transcript:\n" + (text or "(no words heard)"), file=out)
        except OSError:
            print(f"transcript: none yet (run: sparephone voicemail transcribe {a.id})", file=out)
        return 0
    try:
        text = transcribe(root, a.id, make_stt)
    except Exception as e:                     # an engine that is missing or failed: say so plainly
        print(f"not transcribed: {e}", file=err)
        return 5
    print(f"wrote {d / TRANSCRIPT}", file=out)
    print(text or "(no words heard)", file=out)
    return 0
