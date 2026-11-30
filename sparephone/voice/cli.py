"""sparephone voice: run the voice agent against the phone service.

  bin/sparephone voice              wait for an active call, talk on it, then wait for the next one
  bin/sparephone voice --once       one call, then exit
  bin/sparephone voice --check      read the config, build the engines and report the service preconditions
                                    (service answers, auto_answer off, audio sockets), join no call; exits nonzero
                                    when anything is missing, and with no voice.toml says what to create
  bin/sparephone voice --write-default-config   write a minimal voice.toml for the engines on this machine
                                    (mode 0600, never overwrites)

It never dials, answers or changes policy: calls start and are accepted through phonectl or the MCP tools,
under the service's own rules. It joins a call that is already active, and nothing else. Prints one line of
numbers per reply (no words).
"""
import argparse
import sys
import time
from pathlib import Path

from . import config as cfgmod
from . import debuglog
from .brain import ClaudeBrain, OllamaBrain
from .line import LineError, ServiceLine, active_call, refuse_auto_answer
from .session import CallSession, State, TranscriptFile
from . import engines as enginemod
from .vad import make_vad
from .. import client, paths


NO_AUDIO_NOTE = ("no call audio: audio-rx.sock closed before any audio arrived. The call audio sockets exist "
                 "only on the Linux route while a call is active.")


class SystemClock:
    def now(self):
        return time.monotonic()


def build_engines(cfg):
    """(stt, brain, tts, vad, native_end_call) from the config. Each import is lazy: an engine you do not
    use needs none of its packages. Raises enginemod.Unavailable (with the install lines) for a speech engine
    that cannot run here. Each speech engine carries .engine_note, which engine it is and why."""
    if cfg.brain == "none":
        raise ValueError("brain = none is for the pager, which uses no model; the voice agent needs claude or ollama")
    stt, tts = enginemod.pick_speech(cfg)
    if cfg.brain == "claude":
        brain, native = ClaudeBrain(cfg.claude_model, cfg.claude_effort), True
    else:
        brain, native = OllamaBrain(cfg.ollama_model, cfg.ollama_url), False
    return stt.engine, brain, tts.engine, make_vad(cfg.vad), native


def engine_line(engines):
    notes = [getattr(engines[0], "engine_note", None), getattr(engines[2], "engine_note", None)]
    return f"engines: stt={notes[0]}; tts={notes[1]}" if all(notes) else ""


def write_default_config(path=None):
    """--write-default-config: create a minimal voice.toml for the engines found on this machine. Never
    overwrites. Returns the exit code."""
    path = Path(path) if path else cfgmod.config_path()
    stt, tts = enginemod.suggest()
    try:
        cfgmod.write_default(path, stt, tts)
    except FileExistsError:
        print(f"voice config: {path} already exists; it was not changed", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"voice config: cannot write {path}: {type(e).__name__}", file=sys.stderr)
        return 2
    print(f"wrote {path} (mode 0600) with stt = {stt} and tts = {tts}")
    if stt == "auto":
        print("no speech-to-text package is installed yet: see docs/SPEECH-LINUX.md for the exact lines")
    return 0


def run_call(cfg, engines, call_id, out=print, dbglog=None):
    stt, brain, tts, vad, native = engines
    line = ServiceLine(call_id, max_backlog_ms=cfg.rx_backlog_max_ms, keep_ms=cfg.rx_keep_ms,
                       audio_gone_s=cfg.audio_gone_s, detach_max_s=cfg.detach_max_s)
    transcript = session = None
    try:
        transcript = TranscriptFile(cfg.transcript_file) if cfg.transcript_file else None
        session = CallSession(line=line, stt=stt, brain=brain, tts=tts, vad=vad, cfg=cfg, clock=SystemClock(),
                              native_end_call=native, transcript=transcript,
                              dbg=dbglog.for_call(call_id) if dbglog is not None else None)
        if dbglog is not None:
            dbglog.record(call_id, "call_start", stt=cfg.stt, brain=cfg.brain, tts=cfg.tts, vad=cfg.vad,
                          settings=debuglog.mask_config(vars(cfg)))
        session.start()
        while session.state is not State.ENDED:
            line.wait(0.02)
            session.step()
    finally:
        if session is None or session.state is not State.ENDED:    # an unexpected error: never leave the call up in silence
            try:
                line.hangup()
            except Exception:
                pass
        line.close()
        if dbglog is not None:
            dbglog.close()
        if transcript:
            transcript.close()
    for t in session.turns:
        out(f"turn {t.index} first_word_ms={t.first_word_ms} endpoint_ms={t.endpoint_ms} stt_ms={t.stt_ms} "
            f"brain_first_text_ms={t.brain_first_text_ms} tts_first_audio_ms={t.tts_first_audio_ms} "
            f"outcome={t.outcome}")
    out("stats " + " ".join(f"{k}={v}" for k, v in session.stats().items()))
    if session.end_reason == "far_end" and not getattr(line, "heard_audio", True):
        out(NO_AUDIO_NOTE)                     # the same plain message as a failed connect
    out(f"call ended reason={session.end_reason}")


def preconditions(request=None):
    """What must hold before the agent can join a call, read from the service's status, joining nothing.
    Returns [(level, text)], level "ok", "info" or "FAIL"."""
    request = request or client.request
    try:
        reply = request("status", timeout=5)
    except client.ServiceDown as e:
        return [("FAIL", f"the phone service is not reachable: {e}")]
    out = [("ok", "the phone service answers")]
    if reply.get("config_loaded") is False:
        out.append(("FAIL", f"the service config is not loaded: {reply.get('config_problem') or 'unknown problem'}"))
    aa = reply.get("auto_answer")
    if aa is True:
        out.append(("FAIL", "auto_answer = true in the service config: " + AUTO_ANSWER_SHORT))
    elif aa is False:
        out.append(("ok", "auto_answer is off"))
    else:
        out.append(("info", "status does not say whether auto_answer is on"))
    call = reply.get("call") or {}
    if call.get("state") == "active" and call.get("audio"):
        socks = [paths.audio_rx_socket(), paths.audio_tx_socket()]
        missing = [p.name for p in socks if not p.exists()]
        out.append(("FAIL", f"a call is active but {', '.join(missing)} does not exist: this route does not "
                            "carry agent audio") if missing else ("ok", "a call is active and its audio sockets exist"))
    else:
        out.append(("info", "no active call with audio now (the agent joins one when it starts)"))
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog="sparephone voice", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="voice.toml path (default: next to the service config)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--debug", action="store_true",
                   help="debug logging for this run (docs/DEBUG.md); `sparephone debug on` keeps it on for 24 h")
    p.add_argument("--check", action="store_true")
    p.add_argument("--write-default-config", action="store_true",
                   help="create a minimal voice.toml for the engines on this machine (mode 0600; never overwrites)")
    a = p.parse_args(argv)
    if a.write_default_config:
        return write_default_config(a.config)
    try:
        cfg = cfgmod.load(a.config)
    except cfgmod.MissingConfig as e:
        where = f" --config {a.config}" if a.config else ""
        launcher = "bin/sparephone" if (Path(__file__).resolve().parents[2] / "bin" / "sparephone").is_file() else "sparephone"
        print(f"voice config: {e}. Create one with:  {launcher} voice{where} --write-default-config  "
              "(then see docs/SPEECH-LINUX.md)", file=sys.stderr)
        return 2
    except cfgmod.ConfigError as e:
        print(f"voice config: {e}", file=sys.stderr)
        return 2
    try:
        engines = build_engines(cfg)
    except enginemod.Unavailable as e:
        print(f"voice engines: {e}", file=sys.stderr)
        return 2
    except ImportError as e:
        print(f"an engine needs a package that is not installed: {e.name}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"voice config: {e}", file=sys.stderr)
        return 2
    line_ = engine_line(engines)
    if a.check:
        print(f"ok: stt={cfg.stt} brain={cfg.brain} tts={cfg.tts} vad={cfg.vad}")
        if line_:
            print(line_)
        results = preconditions()
        for level, text in results:
            print(f"{level}: {text}")
        return 1 if any(level == "FAIL" for level, _ in results) else 0
    if line_:
        print(line_, file=sys.stderr)
    dbg_line = debuglog.banner(a.debug)
    if dbg_line:
        print(dbg_line, file=sys.stderr)
    first = True
    warned = False
    while True:
        try:
            reply = client.request("status", timeout=5)
            call = active_call(lambda *_a, **_k: reply)
            refuse_auto_answer(reply)          # at start: exit; later, at join: do not join (below)
        except client.ServiceDown as e:
            print(f"waiting for the phone service: {e}", file=sys.stderr)
            call = None
        except LineError as e:
            if first:
                print(str(e), file=sys.stderr)
                return 2
            call = None
            if not warned:
                print(str(e), file=sys.stderr)
                warned = True
            if a.once:
                return 2
        first = False
        if call:
            try:
                run_call(cfg, engines, call["call_id"], dbglog=debuglog.open_log(a.debug))     # read again at each call
            except LineError as e:
                print(str(e), file=sys.stderr)
            if a.once:
                return 0
            while _still_active():
                time.sleep(1)                  # do not rejoin the call that just ended
        else:
            time.sleep(1)


AUTO_ANSWER_SHORT = ("its own greeting would talk over the agent and it hangs up after about half a second. "
                     "Set auto_answer = false and restart the service.")


def _still_active():
    try:
        return active_call() is not None
    except client.ServiceDown:
        return False


if __name__ == "__main__":
    sys.exit(main())
