"""The self check for the speech engines: push a known clip through the exact path a call uses and say what happened.

`--check` used to print "ok" after only constructing the engines. A Parakeet that loaded on one thread and failed on
the thread a call uses passed it, then answered "Sorry, I had trouble with that" on a real call. So the check now does
the work a call does: speech to text opens a stream, feeds frames, finishes and polls, on a thread other than the one
that built the engine (a call transcribes on its own thread); text to speech speaks a two-word sentence and must
return audio. A failure names the engine and the exception's type name, never audio, words or transcript text.

Wording, because it matters: the clip is a synthetic tone (no spoken clip ships in this repo), so the speech check
proves "ran without error and returned in time", not "heard the expected words".

The voice agent's model gets the same treatment (check_brain): the check passed on a machine where no model was
reachable, and the first sign would have been silence on a live call. One real exchange goes through brain.start with
the call's own system prompt, and it passes when a first piece of text is back within brain_timeout_s. The line says
fixed words only: never the reply, never the address of the model server. The pager uses no model and has no such check.
"""
import math
import os
import struct
import threading
import time
import urllib.error

from .audio import BYTES_PER_S, FRAME_BYTES, RATE
from .config import system_prompt

STT_TIMEOUT_S = 60.0      # the first transcription may be slow (a model warming up); a hang is still a failure
# The second run must take under this. Measured on a Mac: a warm Parakeet takes 0.2 s for a 5 s utterance, so a 1 s clip
# is far under 1 s; a cold or contended engine took 1.3 s to 8 s and made a real call's first turn time out. 2.0 s
# is a clear margin over warm and still under what a caller notices as a stall. It was measured on Parakeet, so it
# FAILS only an engine with the keep-warm hooks (call_started); any other engine (Whisper base.en takes about 2 s per
# window on a loaded laptop) gets both times printed as information and is not failed on time.
SLOW_STT_S = 2.0
TTS_TIMEOUT_S = 20.0
TTS_SENTENCE = "hello there"
POLL_S = 0.02
BRAIN_TURN = "Hello, can you hear me?"    # the one fixed user turn; nothing from a caller or the owner
# A local model that is not loaded yet took 8.8 s to answer its first request (brain.py, prime), over the default
# brain_timeout_s. A call never pays that: the session primes the model while the opening plays. So a brain with a
# prime() gets this long on its first run, and when that run was slower than brain_timeout_s a second run is the one judged.
BRAIN_LOAD_S = 60.0


def tone(seconds=1.0, hz=440, level=0.3):
    """16 kHz mono 16-bit PCM of a steady tone: the known clip. Deterministic, nothing stored or shipped."""
    n = int(RATE * seconds)
    return struct.pack(f"<{n}h", *(int(32767 * level * math.sin(2 * math.pi * hz * i / RATE)) for i in range(n)))


def _name(engine):
    """The engine's short name from the note engines.py left on it ("parakeet (auto)" -> "parakeet")."""
    note = getattr(engine, "engine_note", "") or ""
    return note.split(" ", 1)[0] or type(engine).__name__


def _on_other_thread(fn, timeout_s):
    """Run fn on a fresh thread (never the one that built the engine). Returns (result, exception type name, timed_out)."""
    box = {}

    def go():
        try:
            box["value"] = fn()
        except Exception as e:
            box["error"] = type(e).__name__
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout_s)
    return box.get("value"), box.get("error"), t.is_alive()


def _stt_run(engine, pcm, timeout_s):
    stream = engine.open()
    try:
        for i in range(0, len(pcm), FRAME_BYTES):
            stream.feed(pcm[i:i + FRAME_BYTES])
        stream.finish()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            for ev in stream.poll():
                if ev.kind in ("final", "error"):
                    return ev
            time.sleep(POLL_S)
        return None
    finally:
        stream.cancel()


def _stt_twice(engine, pcm, timeout_s):
    """[(event or None, seconds)] for up to two runs of the clip; stops after a run that did not answer with a final."""
    runs = []
    for _ in range(2):
        t0 = time.monotonic()
        ev = _stt_run(engine, pcm, timeout_s)
        runs.append((ev, time.monotonic() - t0))
        if ev is None or ev.kind != "final":
            break
    return runs


def check_stt(engine, timeout_s=STT_TIMEOUT_S, pcm=None, slow_s=None):
    """(ok, one line). ok only when the call path returns a "final" event in time on both runs of the clip and the
    second run (the first may be a model warming up) takes under slow_s."""
    name = _name(engine)
    slow_s = SLOW_STT_S if slow_s is None else slow_s
    runs, err, hung = _on_other_thread(lambda: _stt_twice(engine, pcm or tone(), timeout_s), 2 * timeout_s + 5)
    if err:
        return False, f"speech to text engine {name} failed its self check ({err})"
    if hung or not runs or runs[-1][0] is None:
        return False, f"speech to text engine {name} failed its self check (no answer within {timeout_s:g} s)"
    ev = runs[-1][0]
    if ev.kind != "final":
        return False, f"speech to text engine {name} failed its self check ({ev.why or 'error'})"
    first_s, second_s = runs[0][1], runs[1][1]
    if second_s > slow_s and hasattr(engine, "call_started"):
        return False, f"speech to text engine {name} failed its self check (answered but too slowly: {second_s:.1f} s)"
    return True, (f"speech to text engine {name} ran a 1 s test tone through the call path without error, "
                  f"first run {first_s:.1f} s, second run {second_s:.1f} s "
                  "(a tone: the words it hears are not checked)")


def _tts_run(engine, timeout_s):
    stream = engine.open()
    got = 0
    try:
        stream.push(TTS_SENTENCE)
        stream.finish()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            chunk = stream.read(BYTES_PER_S)
            got += len(chunk)
            if getattr(stream, "failed", False):
                return got, "failed"
            if stream.done:
                return got, "done"
            if not chunk:
                time.sleep(POLL_S)
        return got, "timeout"
    finally:
        stream.cancel()


def check_tts(engine, timeout_s=TTS_TIMEOUT_S):
    """(ok, one line). ok only when a two-word sentence comes back as audio before the time is up."""
    name = _name(engine)
    res, err, hung = _on_other_thread(lambda: _tts_run(engine, timeout_s), timeout_s + 5)
    if err:
        return False, f"text to speech engine {name} failed its self check ({err})"
    if hung or res is None or res[1] == "timeout":
        return False, f"text to speech engine {name} failed its self check (no audio within {timeout_s:g} s)"
    got, state = res
    if state == "failed" or got == 0:
        return False, f"text to speech engine {name} failed its self check (no audio came back; is the speech server running?)"
    return True, f"text to speech engine {name} spoke a two word test sentence and returned audio"


def _brain_run(brain, system, timeout_s):
    """One exchange through the call's path, cancelled at the first text. Returns (state, seconds, exception or None),
    state "text", "empty", "failed" or "timeout". The reply's words are dropped here and go nowhere."""
    t0 = time.monotonic()
    stream = None
    try:
        stream = brain.start(system, [{"role": "user", "content": BRAIN_TURN}])
        while time.monotonic() - t0 < timeout_s:
            for ev in stream.poll():
                if ev.kind == "text" and ev.text.strip():
                    return "text", time.monotonic() - t0, None
                if ev.kind == "failed":
                    return "failed", time.monotonic() - t0, getattr(stream, "error", None)
                if ev.kind == "done":
                    return "empty", time.monotonic() - t0, None
            time.sleep(POLL_S)
        return "timeout", timeout_s, None
    except Exception as e:
        return "failed", time.monotonic() - t0, e
    finally:
        if stream is not None:
            stream.cancel()                    # the first text is the answer: do not wait for, or pay for, the rest


def _brain_reason(err, kind):
    """Fixed words for why the exchange failed, chosen from the exception's type and status code. Never the
    exception's own text: a urllib error carries the address of the model server."""
    if err is None:
        return "the model gave no reply"
    if isinstance(err, urllib.error.HTTPError):
        err.close()                            # its socket, else a ResourceWarning that names the server
    names = {c.__name__ for c in type(err).__mro__}
    status = getattr(err, "status_code", None) or getattr(err, "code", None)    # the anthropic package; urllib's HTTPError
    if status == 404:
        return "model not found"
    if status == 401:
        return "the API key was refused"
    if status == 403:
        return "access refused"
    if status == 429:
        return "rate limited"
    if isinstance(status, int):
        return f"the model server answered with error {status}"
    if kind == "claude" and not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return "no API key: set ANTHROPIC_API_KEY"
    if names & {"TimeoutError", "APITimeoutError"} or isinstance(getattr(err, "reason", None), TimeoutError):
        return "timed out"
    if names & {"URLError", "ConnectionError", "APIConnectionError"}:
        return "not reachable"
    return type(err).__name__


def check_brain(brain, cfg, native_end_call, load_s=None):
    """(ok, one line). ok only when the model answers a short fixed turn, asked the way a call asks (brain.start with the
    call's system prompt), with a first piece of text within cfg.brain_timeout_s. The Claude brain makes exactly one
    request (short, but it carries the call's whole instructions); a brain with a prime() may make two (BRAIN_LOAD_S)."""
    name = f"brain {cfg.brain} ({getattr(brain, 'model', '') or 'no model name'})"
    limit = cfg.brain_timeout_s
    system = system_prompt(cfg, native_end_call)
    waited = max(limit, BRAIN_LOAD_S if load_s is None else load_s) if hasattr(brain, "prime") else limit
    state, took, err = _brain_run(brain, system, waited)
    loaded_s = None
    if state == "text" and took > limit:           # only a brain with a prime() gets here: that was the model loading
        loaded_s, waited = took, limit
        state, took, err = _brain_run(brain, system, limit)
    if state == "timeout":
        return False, f"{name} failed its self check (timed out after {waited:g} s)"
    if state == "empty":
        return False, f"{name} failed its self check (answered with no text)"
    if state == "failed":
        return False, f"{name} failed its self check ({_brain_reason(err, cfg.brain)})"
    return True, (f"{name} answered, first text in {took:.1f} s"
                  + (f" (the first run took {loaded_s:.1f} s while the model loaded)" if loaded_s is not None else "")
                  + (" (one short request that carries the call's instructions)" if cfg.brain == "claude" else ""))


REMOTE_STT_NOTE = "speech to text runs on another machine of yours: the caller's audio leaves this computer"


def check_stt_server(engine):
    """(ok, one line) for an ear on a speech server (stt = "remote"): GET /v1/health must say ready, protocol 1. The
    tone through check_stt cannot tell, because a failed turn falls back to the local engine and still passes."""
    name = _name(engine)
    h = engine.health()
    if not h.get("ok"):
        return False, f"speech to text engine {name} failed its server check (the server: {h.get('why') or 'no answer'})"
    if h.get("version") != 1:
        return False, f"speech to text engine {name} failed its server check (protocol version is not 1)"
    if not h.get("ready"):
        return False, f"speech to text engine {name} failed its server check (the server's {h['engine']} is not ready)"
    return True, (f"speech to text engine {name}: the server's {h['engine']} is ready, health answered in {h['ms']} ms; "
                  f"a failed turn falls back to {getattr(engine, 'local_name', 'the local engine')}")


def check_engines(stt_engine, tts_engine):
    """[(level, text)] for both engines, level "ok" or "FAIL" (plus "info" for audio that leaves this computer), the
    shape voice --check already prints."""
    out = []
    for fn, engine in ((check_stt, stt_engine), (check_tts, tts_engine)):
        ok, text = fn(engine)
        out.append(("ok" if ok else "FAIL", text))
        if fn is check_stt and callable(getattr(engine, "health", None)):
            ok, text = check_stt_server(engine)
            out.append(("ok" if ok else "FAIL", text))
            if getattr(engine, "leaves_machine", True):
                out.append(("info", REMOTE_STT_NOTE))      # fixed words, never the address
    return out


def failures(results):
    return [text for level, text in results if level == "FAIL"]
