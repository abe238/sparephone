"""Speech to text with Parakeet Ultra: a small Swift helper (mac/ultra-stt, FluidAudio on Core ML) that this module
starts once and talks to over its stdin and stdout. The voice agent's `stt = "auto"` picks it first on Apple silicon once the helper is built and the model is complete (engines.py); `stt = "ultra"` names it.

Protocol, version 1 (the helper's own header, mac/ultra-stt/Sources/ultra-stt/main.swift, says the same):
  helper -> us   one JSON line {"ready":true,"proto":1,"load_s":N} once the model is loaded and warm, or
                 {"error":"<code>"} and exit when it cannot start. Codes are fixed words.
  us -> helper   per utterance: 4 bytes little-endian byte count, then that many bytes of 16 kHz mono s16le PCM.
  helper -> us   one JSON line per utterance: {"text":"..."} (an empty text is a real "heard nothing") or {"error":"<code>"}.
  stdin closes   the helper exits, so no helper outlives the agent.

The engine is built, and waits for "ready", when the agent starts or `voice --check` runs, never on the first utterance.
The model is a local folder; nothing is downloaded here or in the helper.

Failure handling. A helper that died, timed out, spoke nonsense or answered with an error is NOT an empty transcript:
the caller gets an UltraError (the stream turns it into an "error" event), never "". What happens next depends on how
it failed, so that everything fits inside the session's 8 s limit for one answer:
  the helper ended (crashed, was killed)   restart it once, within RESTART_TIMEOUT_S, and send the utterance again;
  the helper took too long                 kill it and raise: a retry could not finish in time. The next utterance
                                           starts a fresh helper;
  the helper answered {"error": ...}       raise and keep the helper: it is healthy, and the same audio would fail again;
  the helper answered nonsense             kill it and raise.
There is deliberately no fallback to another engine: a named engine that cannot run is an error that says so (engines.py).
Audio shorter than MIN_SAMPLES is a real "heard nothing" and returns "" without asking the helper, as the Whisper engine
does: the helper pads short audio with silence, and a click must never come back as a word.

Privacy: the transcript goes to the caller and nowhere else. Helper stderr is discarded, this module logs nothing, and
no error text carries words or paths. The debug log (debuglog.py, only when the owner turned it on) is written by the
session and the pager, as for every engine.
"""
import json
import queue
import struct
import subprocess
import threading

from .engines import Unavailable
from .stt import ThreadedSttStream

PROTO = 1
READY_TIMEOUT_S = 120.0          # first load on a machine can compile the Core ML models; later loads take about a second
CALL_TIMEOUT_S = 6.0             # one utterance (it takes about 0.1 s); under the session's stt_timeout_s of 8 s
RESTART_TIMEOUT_S = 10.0         # a restart DURING a call: the model is already compiled, so a load takes about a second.
                                 # The 120 s above would hold the lock, and every later utterance, for two minutes
MIN_SAMPLES = 1600               # 0.1 s at 16 kHz, the Whisper engine's floor: shorter audio is "heard nothing"
MAX_PCM_BYTES = 60 * 32000       # the helper accepts far more; a minute of speech is a bug upstream, not a turn

_START_FAILED = {
    "model_missing": "the model folder is missing",
    "model_load_failed": "the model folder could not be loaded (is it a complete Parakeet Ultra download?)",
    "warmup_failed": "the model loaded but its first test run failed",
    "usage": "the helper was started with the wrong arguments",
}


class UltraError(Exception):
    """The helper failed for this utterance. Fixed wording; never the caller's words."""


class _Ended(UltraError):
    """The helper process ended (not a timeout, not a reply): the one failure worth a restart and a second try."""


class _Refused(UltraError):
    """The helper answered with an error line: it is alive and healthy, so it is kept."""


class _Proc:
    """One running helper and a thread that turns its stdout lines into a queue (None marks the end of stdout)."""

    def __init__(self, argv, env):
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  env=env)
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for raw in iter(self.p.stdout.readline, b""):
                self.lines.put(raw)
        except (OSError, ValueError):
            pass
        self.lines.put(None)

    def kill(self):
        try:
            self.p.kill()
        except OSError:
            pass

    def close(self, wait_s=3.0):
        """End it the polite way (close stdin: the helper exits), then the hard way."""
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            self.kill()
            self.p.wait()
        for f in (self.p.stdout,):
            try:
                f.close()
            except OSError:
                pass


class UltraStt:
    def __init__(self, command, model_dir, ready_timeout_s=READY_TIMEOUT_S, call_timeout_s=CALL_TIMEOUT_S, env=None):
        """command: the helper as an argument list (a path to the built binary in real use)."""
        self._argv = list(command) + ["--model", str(model_dir)]
        self._env = env
        self._ready_timeout_s = ready_timeout_s
        self._call_timeout_s = call_timeout_s
        self._lock = threading.Lock()          # one utterance at a time; also guards restarts
        self._proc = None
        self.load_s = None
        self._start()                          # raises Unavailable when the helper cannot become ready

    # -- starting ---------------------------------------------------------------------------------------------
    def _start(self, timeout_s=None):
        timeout_s = self._ready_timeout_s if timeout_s is None else timeout_s
        try:
            proc = _Proc(self._argv, self._env)
        except OSError:
            raise Unavailable("not available: ultra (the helper could not be started; build it again: docs/SETUP-MAC.md)") from None
        watchdog = threading.Timer(timeout_s, proc.kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            line = proc.lines.get()            # the watchdog's kill ends stdout, which puts None here
        finally:
            watchdog.cancel()
        msg = _parse(line)
        if msg is None:
            proc.close(0)
            raise Unavailable("not available: ultra (the helper did not become ready within "
                              f"{timeout_s:g} s or ended before saying so; docs/SETUP-MAC.md)")
        if msg.get("ready") is True and msg.get("proto") == PROTO:
            self._proc = proc
            self.load_s = msg.get("load_s") if isinstance(msg.get("load_s"), (int, float)) else None
            return
        proc.close(0)
        if msg.get("ready") is True:
            raise Unavailable("not available: ultra (the helper speaks a different protocol version; build it again: docs/SETUP-MAC.md)")
        why = _START_FAILED.get(msg.get("error"), "the helper reported an error")
        raise Unavailable(f"not available: ultra ({why}; docs/SETUP-MAC.md)")

    @property
    def detail(self):
        return f"Parakeet Ultra helper ready, model loaded in {self.load_s:.1f} s" if self.load_s is not None else "Parakeet Ultra helper ready"

    def close(self):
        with self._lock:
            if self._proc is not None:
                self._proc.close()
                self._proc = None

    # -- the interface ----------------------------------------------------------------------------------------
    def open(self):
        return ThreadedSttStream(self._transcribe)

    def _transcribe(self, pcm):
        pcm = pcm[:len(pcm) // 2 * 2]
        if len(pcm) > MAX_PCM_BYTES:
            raise UltraError("the utterance is too long for the helper")
        if len(pcm) < MIN_SAMPLES * 2:
            return ""
        with self._lock:
            try:
                return self._exchange(pcm)
            except _Refused:
                raise                          # a healthy helper said no: keep it, do not send the same audio again
            except _Ended:
                self._drop()                   # it died: restart once, then send this utterance again
            except UltraError:
                self._drop()                   # too slow or nonsense: no second try, the next utterance starts fresh
                raise
            try:
                return self._exchange(pcm)
            except _Refused:
                raise
            except UltraError:
                self._drop()
                raise

    def _drop(self):
        if self._proc is not None:
            self._proc.kill()
            self._proc.close(0)
            self._proc = None

    def _exchange(self, pcm):
        if self._proc is None:
            try:
                self._start(min(self._ready_timeout_s, RESTART_TIMEOUT_S))
            except Unavailable:
                raise UltraError("the helper could not be restarted") from None
        proc = self._proc
        # One watchdog covers the write and the read: killing the helper unblocks both.
        timed_out = []
        watchdog = threading.Timer(self._call_timeout_s, lambda: (timed_out.append(1), proc.kill()))
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                proc.p.stdin.write(struct.pack("<I", len(pcm)) + pcm)
                proc.p.stdin.flush()
            except (OSError, ValueError):
                if timed_out:
                    raise UltraError("the helper took too long") from None
                raise _Ended("the helper stopped before it could be sent the audio") from None
            line = proc.lines.get()
        finally:
            watchdog.cancel()
        if line is None:
            if timed_out:
                raise UltraError("the helper took too long")
            raise _Ended("the helper ended during the utterance")
        msg = _parse(line)
        if msg is None or not isinstance(msg, dict):
            raise UltraError("the helper sent a reply that is not understood")
        if "error" in msg:
            raise _Refused("the helper could not transcribe the utterance")
        text = msg.get("text")
        if not isinstance(text, str):
            raise UltraError("the helper sent a reply that is not understood")
        return text.strip()


def _parse(line):
    if line is None:
        return None
    try:
        msg = json.loads(line)
    except ValueError:
        return {}
    return msg if isinstance(msg, dict) else {}
