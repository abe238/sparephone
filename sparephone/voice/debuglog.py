"""Debug mode: the owner's one switch that writes down what the pager and the voice agent heard and said.

By default NOTHING heard or said is written anywhere. `sparephone debug on` (or SPAREPHONE_DEBUG=1 for one run,
or --debug on the page and talk commands) turns on a log of transcripts, sentences, matcher decisions, levels and
timings, in one file: <state dir>/debug/voice-debug.log (folder 0700, file 0600, append, one JSON line per
record, rotated at 20 MB keeping one old file). `debug on --audio` also saves the received and sent audio of
each call as WAV files beside it. Debug turns itself off after its duration (default 24 h).

This is the ONLY module under sparephone/voice/ that writes a file for the debug log (tests/unit/
test_voice_stt_memory.py lists it as the one extra exception): it writes only when the owner turned debug on, and
every write is best effort, so a full disk or an unwritable folder never breaks a call.

Phone numbers are masked as everywhere else (voice.text.scrub_numbers: 6 or more digits). Config values whose
name or look is a secret are masked. A later option could record numbers too; it is not built.
"""
import json
import os
import re
import sys
import time
import wave
from pathlib import Path

from .. import envcompat, paths
from .text import scrub_numbers

MAX_BYTES = 20 * 1024 * 1024
DEFAULT_FOR_S = 24 * 3600
ENV = "SPAREPHONE_DEBUG"          # the old SPAREPHONE_DEBUG still works, through envcompat
TURN_AUDIO_ENV = "DEBUG_TURN_AUDIO"   # SPAREPHONE_DEBUG_TURN_AUDIO (see turn_wav)
_SECRET_NAME = re.compile(r"token|key|secret|passw|auth|bearer|credential", re.I)
_SECRET_LOOK = re.compile(r"[A-Za-z0-9+/_=-]{28,}")
AUDIO_WARNING = ("WARNING: audio recording is on. Recordings of a call include the other person's voice. In some "
                 "places recording a call needs everyone's consent. Use this for testing with your own voice only. "
                 "`sparephone debug clear` deletes the recordings.")


def debug_dir():
    return paths.state_dir() / "debug"


def log_path():
    return debug_dir() / "voice-debug.log"


def settings_path():
    return paths.config_file().with_name("debug.toml")


class Settings:
    def __init__(self, on=False, until=None, audio=False, source="off"):
        self.on, self.until, self.audio, self.source = on, until, audio, source


def read_settings(now=None, env=None):
    """The debug switch as it stands: the environment override (one run), else debug.toml (until it expires)."""
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    if (envcompat.get("DEBUG", env) or "").strip().lower() in ("1", "on", "true", "yes"):
        return Settings(True, None, False, "environment")
    try:
        text = settings_path().read_text()
    except OSError:
        return Settings()
    until = re.search(r"^until\s*=\s*([0-9.]+)", text, re.M)
    audio = re.search(r"^audio\s*=\s*(true|false)", text, re.M)
    if not until or float(until.group(1)) <= now:
        return Settings(source="expired" if until else "off")
    return Settings(True, float(until.group(1)), bool(audio and audio.group(1) == "true"), "file")


def _write_private(path, data, mode="w"):
    path = Path(path)
    paths.ensure_private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, mode) as f:
        f.write(data)


def set_on(duration_s=DEFAULT_FOR_S, audio=False, now=None):
    now = time.time() if now is None else now
    _write_private(settings_path(), f"until = {now + duration_s:.0f}\naudio = {'true' if audio else 'false'}\n")


def set_off():
    try:
        settings_path().unlink()
    except FileNotFoundError:
        pass


def mask_config(values):
    """A copy of a settings mapping that is safe to write: secret-named or secret-looking values become ***."""
    out = {}
    for k, v in (values or {}).items():
        if isinstance(v, dict):
            out[k] = mask_config(v)
        elif _SECRET_NAME.search(str(k)) or (isinstance(v, str) and _SECRET_LOOK.fullmatch(v)):
            out[k] = "***"
        else:
            out[k] = scrub_numbers(v) if isinstance(v, str) else v
    return out


def _clean(v):
    if isinstance(v, str):
        return scrub_numbers(v)
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    return v


class DebugLog:
    """One run's writer. record() never raises. `echo` (the per-run flag) also sends heard words to stderr."""

    def __init__(self, path=None, clock=time.time, max_bytes=MAX_BYTES, audio=False, echo=False):
        self.path = Path(path) if path else log_path()
        self.clock, self.max_bytes, self.audio, self.echo = clock, max_bytes, audio, echo
        self._fd = None
        self._wavs = {}
        self._files = []
        self._turn_n = 0

    def _open(self):
        paths.ensure_private_dir(self.path.parent)
        if self._fd is not None and os.fstat(self._fd).st_size >= self.max_bytes:
            os.close(self._fd)
            self._fd = None
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        if self._fd is None:
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.fchmod(self._fd, 0o600)
            if os.fstat(self._fd).st_size >= self.max_bytes:
                self._fd = None
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
                return self._open()
        return self._fd

    def record(self, call_id, kind, **fields):
        try:
            line = json.dumps({"t": round(self.clock(), 3), "call": call_id, "kind": kind, **_clean(fields)},
                              ensure_ascii=False, default=str) + "\n"
            os.write(self._open(), line.encode())
        except Exception:                      # best effort: a full disk or a bad folder never breaks a call
            self._fd = None

    def for_call(self, call_id, echo_out=None):
        return DebugCall(self, call_id, echo_out)

    # ---- audio (only when `debug on --audio`) ----
    def audio_frame(self, call_id, direction, frame):
        if not self.audio:
            return
        try:
            key = (call_id, direction)
            w = self._wavs.get(key)
            if w is None:
                p = self.path.parent / f"{re.sub(r'[^A-Za-z0-9_-]', '_', str(call_id))}-{direction}.wav"
                paths.ensure_private_dir(p.parent)
                fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.fchmod(fd, 0o600)
                f = os.fdopen(fd, "wb")
                w = wave.open(f, "wb")
                self._files.append(f)          # wave closes only a file it opened by name: this one is closed in close()
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                self._wavs[key] = w
            w.writeframes(frame)
        except Exception:
            pass

    def turn_wav(self, frames, env=None):
        """Diagnosis switch: write one turn's audio, exactly as handed to speech to text, to turn-NN.wav in the
        folder named by SPAREPHONE_DEBUG_TURN_AUDIO (it must already exist; mode 0600, 16 kHz mono 16 bit). Off
        unless that variable is set. This log's own existence means debug is on. Best effort, never raises."""
        try:
            folder = envcompat.get(TURN_AUDIO_ENV, os.environ if env is None else env)
            if not folder or not os.path.isdir(folder):
                return
            while True:
                self._turn_n += 1
                try:
                    fd = os.open(os.path.join(folder, f"turn-{self._turn_n:02d}.wav"),
                                 os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    break
                except FileExistsError:             # another call or run already used this number: never overwrite
                    continue
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"".join(frames))
        except Exception:
            pass

    def close(self):
        for w in self._wavs.values():
            try:
                w.close()
            except Exception:
                pass
        self._wavs.clear()
        for f in self._files:
            try:
                f.close()
            except Exception:
                pass
        self._files.clear()
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


class DebugCall:
    """A DebugLog bound to one call id."""

    def __init__(self, log, call_id, echo_out=None):
        self.log, self.call_id, self.echo_out = log, call_id, echo_out

    def record(self, kind, **fields):
        self.log.record(self.call_id, kind, **fields)

    def audio(self, direction, frame):
        self.log.audio_frame(self.call_id, direction, frame)

    def turn_wav(self, frames):
        self.log.turn_wav(frames)

    def echo_heard(self, try_no, text):
        """--debug on the command line: the heard words also go to this process's stderr."""
        if self.log.echo:
            (self.echo_out or (lambda s: print(s, file=sys.stderr)))(f'DEBUG heard (try {try_no}): "{text}"')


def open_log(per_run=False, now=None, env=None, clock=time.time):
    """The run's DebugLog, or None when debug is off. `per_run` is the --debug flag: on for this run, with the
    heard words also echoed to stderr."""
    st = read_settings(now, env)
    if not (st.on or per_run):
        return None
    return DebugLog(clock=clock, audio=st.audio, echo=per_run)


def banner(per_run=False, now=None, env=None):
    """The start-up line when debug is on, or None."""
    st = read_settings(now, env)
    if not (st.on or per_run):
        return None
    until = ("until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(st.until))) if st.until else "for this run"
    line = f"DEBUG LOGGING IS ON {until}: transcripts are written to {log_path()}"
    if st.audio:
        line += " AND AUDIO IS RECORDED"
    return line


def status_lines(now=None, env=None):
    st = read_settings(now, env)
    p = log_path()
    size = p.stat().st_size if p.exists() else 0
    lines = [f"debug: {'ON' if st.on else 'off'}" + (f" ({st.source})" if st.on or st.source == "expired" else "")]
    if st.on and st.until:
        lines.append("until: " + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.until)))
    if st.on:
        lines.append("audio recording: " + ("ON" if st.audio else "off"))
    lines.append(f"log: {p} ({size} bytes)")
    return lines


def clear():
    """Remove the debug log, its old file and any audio. Returns the number of files removed."""
    n = 0
    d = debug_dir()
    if d.is_dir():
        for f in d.iterdir():
            if f.is_file() and (f.name.startswith("voice-debug.log") or f.suffix == ".wav"):
                try:
                    f.unlink()
                    n += 1
                except OSError:
                    pass
    return n


def tail(n=40):
    try:
        return log_path().read_text().splitlines()[-n:]
    except OSError:
        return []


def parse_duration(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", text.strip().lower())
    if not m:
        raise ValueError("a duration looks like 30m, 2h or 1d")
    return float(m.group(1)) * {"": 3600, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def main(argv, now=None, out=print):
    """sparephone debug on [--for 2h] [--audio] | off | status | show [-n N] | clear"""
    if not argv or argv[0] not in ("on", "off", "status", "show", "clear"):
        out("usage: sparephone debug on [--for 2h] [--audio] | off | status | show [-n N] | clear")
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "on":
        dur, audio, i = DEFAULT_FOR_S, False, 0
        while i < len(rest):
            if rest[i] == "--audio":
                audio = True
            elif rest[i] == "--for" and i + 1 < len(rest):
                i += 1
                try:
                    dur = parse_duration(rest[i])
                except ValueError as e:
                    out(f"debug: {e}")
                    return 2
            else:
                out(f"debug on: unknown option {rest[i]}")
                return 2
            i += 1
        if audio:
            out(AUDIO_WARNING)
        set_on(dur, audio, now)
        out("debug logging is on. It records what is heard and said. It turns itself off after "
            f"{dur / 3600:g} h; `sparephone debug off` stops it now.")
    elif cmd == "off":
        set_off()
        out("debug logging is off. The log stays until `sparephone debug clear`.")
    elif cmd == "status":
        for line in status_lines(now):
            out(line)
    elif cmd == "show":
        n = int(rest[1]) if len(rest) == 2 and rest[0] == "-n" and rest[1].isdigit() else 40
        for line in tail(n):
            out(line)
    else:
        out(f"removed {clear()} debug file(s)")
    return 0
