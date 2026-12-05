"""sparephone voice: run the voice agent against the phone service.

  bin/sparephone voice              wait for an active call, talk on it, then wait for the next one
  bin/sparephone voice --once       one call, then exit
  bin/sparephone voice --check      read the config, build the engines, run the speech self check (a test tone through
                                    the call's own speech to text path, a two word sentence through text to speech),
                                    ask the model one short fixed question the way a call does (it must start to answer
                                    within brain_timeout_s; with the Claude brain this is one short paid request) and
                                    report the service preconditions (service answers, what auto_answer means for joining, audio sockets),
                                    join no call; exits nonzero when anything is missing or the self check fails, and with no voice.toml says what to create
  bin/sparephone voice --fetch-ultra   download the Parakeet Ultra model once (Mac; the one step that uses the network)
  bin/sparephone voice --write-default-config   write a minimal voice.toml for the engines on this machine
                                    (mode 0600, never overwrites)

It never dials, answers or changes policy: calls start and are accepted through `sparephone call` and `sparephone answer` or the MCP tools,
under the service's own rules. It joins a call that is already active, and nothing else. One opt-in exception: with
inbound_brief set in voice.toml and the service's auto_answer off, it asks the service to answer a ringing call from the
owner (or, with inbound_callers = "allowlist", from the allowlist) and talks with that brief (sparephone/voice/inbound.py). Prints one line of
numbers per reply (no words).
"""
import argparse
import ipaddress
import os
import sys
import time
import urllib.parse
from pathlib import Path

from ..commands import doc_ref, launcher
from . import config as cfgmod
from . import debuglog
from .brain import CLI_TOKEN_VAR, ClaudeBrain, ClaudeCliBrain, OllamaBrain
from .line import LineError, ServiceLine, active_call, refuse_auto_answer
from .session import CallSession, State, TranscriptFile
from . import engines as enginemod
from . import selfcheck
from .vad import make_vad
from .. import client, paths


NO_AUDIO_NOTE = ("no call audio: audio-rx.sock closed before any audio arrived. The call audio sockets exist "
                 "only while an owned call has its audio attached (on both the Linux and the Mac route).")


class SystemClock:
    def now(self):
        return time.monotonic()


def build_engines(cfg):
    """(stt, brain, tts, vad, native_end_call) from the config. Each import is lazy: an engine you do not
    use needs none of its packages. Raises enginemod.Unavailable (with the install lines) for a speech engine
    that cannot run here. Each speech engine carries .engine_note, which engine it is and why."""
    if cfg.brain == "none":
        raise ValueError("brain = none is for the pager, which uses no model; the voice agent needs claude, claude-cli or ollama")
    stt, tts = enginemod.pick_speech(cfg)
    if cfg.brain == "claude":
        brain, native = ClaudeBrain(cfg.claude_model, cfg.claude_effort), True
    elif cfg.brain == "claude-cli":
        brain, native = ClaudeCliBrain(cfg.claude_cli_model, cfg.claude_cli_path, effort=cfg.claude_effort), False
    else:
        brain, native = OllamaBrain(cfg.ollama_model, cfg.ollama_url, remote_ok=cfg.ollama_remote_ok), False
    return stt.engine, brain, tts.engine, make_vad(cfg.vad), native


def engine_line(engines):
    notes = [getattr(engines[0], "engine_note", None), getattr(engines[2], "engine_note", None)]
    return f"engines: stt={notes[0]}; tts={notes[1]}" if all(notes) else ""


def brain_check(cfg, engines):
    """[(level, text)] for the model, the shape selfcheck.check_engines returns: one real exchange, first text only."""
    brain = engines[1]
    try:
        ok, text = selfcheck.check_brain(brain, cfg, engines[4])
    finally:
        close_brain(brain)                         # the claude command's process: the check's, not a call's
    if cfg.brain == "claude-cli":                  # its own fixed words (brain.CliFailure), never the command's text
        words = getattr(brain, "last_failure", None)
        if not ok and words:
            text = f"brain claude-cli ({getattr(brain, 'model', '')}) failed its self check ({words})"
        elif ok:
            text += " (one short request on your subscription that carries the call's instructions)"
    out = [("ok" if ok else "FAIL", text)]
    where = brain_leaves_machine(cfg)
    if where:
        out.append(("info", where))                # fixed words, never the address: the owner sees it at every check
    if cfg.brain == "claude-cli" and not os.environ.get(CLI_TOKEN_VAR):
        out.append(("info", CLAUDE_CLI_ACCOUNT_NOTE))
    return out


def close_brain(brain):
    """End a brain's per-call resources (the claude command's process). Brains without close() have none."""
    close = getattr(brain, "close", None)
    if close is not None:
        try:
            close()
        except Exception:
            pass


GATE_RETRY_S = 2.0
GATE_RETRY_WORDS = ("rate limited", "timed out", "not reachable")      # selfcheck's fixed reasons that may pass a moment later
REMOTE_OLLAMA_NOTE = "the model runs on another machine: the conversation text leaves this computer"
CLAUDE_NOTE = "the model is Claude: the conversation text leaves this computer for the Claude API"
CLAUDE_CLI_NOTE = ("the model is Claude through your claude login (your subscription): the conversation text leaves "
                   "this computer for Anthropic")
CLAUDE_CLI_ACCOUNT_NOTE = ("the claude command adds your account's email address and a few details of this computer to "
                           "what the model reads; to keep them out set CLAUDE_CODE_OAUTH_TOKEN (claude setup-token)")


def brain_leaves_machine(cfg):
    """The fixed note for a brain that is not on this machine, or None. Never contains the address."""
    if cfg.brain == "claude":
        return CLAUDE_NOTE
    if cfg.brain == "claude-cli":
        return CLAUDE_CLI_NOTE
    if cfg.brain != "ollama":
        return None
    host = urllib.parse.urlsplit(cfg.ollama_url or "").hostname or ""
    try:
        local = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    return None if local else REMOTE_OLLAMA_NOTE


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
        print(f"no speech-to-text package is installed yet: see {doc_ref('docs/SPEECH-LINUX.md')} for the exact lines")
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
        if session is not None:
            session._warm_ear(False)           # an error path never reaches the session's own end: stop the ear's keep-warm
        close_brain(brain)                     # one claude command process per call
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
        out.append(("info", AUTO_ANSWER_NOTE))     # not a FAIL: only incoming calls are refused, at the join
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


def fetch_ultra_model(config=None):
    """--fetch-ultra: no call, no service, no voice.toml needed (its ultra_model, if any, names the folder)."""
    from . import ultra_fetch
    try:
        try:
            cfg = cfgmod.load(config)
        except cfgmod.MissingConfig:
            cfg = cfgmod.VoiceConfig()
        ultra_fetch.fetch_ultra(cfg)
    except (cfgmod.ConfigError, enginemod.Unavailable) as e:
        print(f"voice: {e}", file=sys.stderr)
        return 2
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="sparephone voice", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="voice.toml path (default: next to the service config)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--debug", action="store_true",
                   help="debug logging for this run; `sparephone debug on` keeps it on for 24 h")
    p.add_argument("--check", action="store_true")
    p.add_argument("--write-default-config", action="store_true",
                   help="create a minimal voice.toml for the engines on this machine (mode 0600; never overwrites)")
    p.add_argument("--fetch-ultra", action="store_true",
                   help="download the Parakeet Ultra model once (Mac only; the one step that uses the network)")
    a = p.parse_args(argv)
    if a.write_default_config:
        return write_default_config(a.config)
    if a.fetch_ultra:
        return fetch_ultra_model(a.config)
    try:
        cfg = cfgmod.load(a.config)
    except cfgmod.MissingConfig as e:
        where = f" --config {a.config}" if a.config else ""
        print(f"voice config: {e}. Create one with:  {launcher()} voice{where} --write-default-config  "
              f"(then see {doc_ref('docs/SPEECH-LINUX.md')})", file=sys.stderr)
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
        results = selfcheck.check_engines(engines[0], engines[2]) + brain_check(cfg, engines) + preconditions() + inbound_check(cfg)
        for level, text in results:
            print(f"{level}: {text}")
        return 1 if any(level == "FAIL" for level, _ in results) else 0
    if line_:
        print(line_, file=sys.stderr)
    failed = selfcheck.failures(selfcheck.check_engines(engines[0], engines[2]))   # before waiting for a call, not during one
    what = "voice engines"
    if not failed:                                 # the model last: with Claude it is one short paid request
        what = "voice model"
        failed = selfcheck.failures(brain_check(cfg, engines))
        if failed and any(w in failed[0] for w in GATE_RETRY_WORDS):
            time.sleep(GATE_RETRY_S)               # one blip (rate limit, timeout, not reachable) must not refuse the start
            failed = selfcheck.failures(brain_check(cfg, engines))
    if failed:
        print(f"{what}: {failed[0]}. The agent did not start; run  {launcher()} voice --check", file=sys.stderr)
        return 2
    dbg_line = debuglog.banner(a.debug)
    if dbg_line:
        print(dbg_line, file=sys.stderr)
    try:
        cfg = cfgmod.with_service_opener(cfg, cfgmod.service_opener())   # the service config's opener (opener.py)
        inbound = make_inbound(cfg, engines)       # None unless voice.toml sets inbound_brief
    except Exception as e:                         # TalkError, StoreError, ValueError: fixed words, never the brief's text
        print(f"inbound brief: {e}. The agent did not start", file=sys.stderr)
        return 2
    warned = object()                          # call_id of the refused call already reported: one line per call
    while True:
        refused = None
        try:
            reply = client.request("status", timeout=5)
            call = active_call(lambda *_a, **_k: reply)
            if call:                           # only a call we could join is judged: a ringing one is not refused yet
                refused = call.get("call_id")
                refuse_auto_answer(reply)      # auto_answer on and not an outgoing call: do not join (below)
        except client.ServiceDown as e:
            print(f"waiting for the phone service: {e}", file=sys.stderr)
            call = reply = None
        except LineError as e:
            call = None
            if warned != refused:
                print(str(e), file=sys.stderr)
                warned = refused
            if a.once:
                return 2
        if call:
            try:
                cfg = cfgmod.with_service_opener(cfg, cfgmod.service_opener())   # the service config's, at each call
                run_call(cfg, engines, call["call_id"], dbglog=debuglog.open_log(a.debug))     # read again at each call
            except LineError as e:
                print(str(e), file=sys.stderr)
            if a.once:
                return 0
            while _still_active():
                time.sleep(1)                  # do not rejoin the call that just ended
        elif inbound is not None and reply is not None:
            if inbound.step(reply) is not None:     # waits up to 1 s for a ringing call; a served one is hung up
                if a.once:
                    return 0
                while _still_active():
                    time.sleep(1)
        else:
            time.sleep(1)


def inbound_check(cfg, request=None, service_opener=None):
    """--check, only when inbound_brief is set: the brief loads (mode 0600 and the brief checks; never its text), and
    whether the service's auto_answer lets the agent answer. The brief is judged with the service config's opener,
    the one make_inbound uses at the real start, so --check and the start agree."""
    if not cfg.inbound_brief:
        return []
    from . import inbound as inboundmod
    try:
        inboundmod.load_inbound_brief(cfg.inbound_brief, (service_opener or cfgmod.service_opener)())
    except Exception as e:
        return [("FAIL", f"inbound brief: {e}")]
    out = [("ok", f"inbound brief loads; incoming calls answered for: {cfg.inbound_callers}")]
    try:
        aa = (request or client.request)("status", timeout=5).get("auto_answer")
    except client.ServiceDown:
        aa = None
    if aa is not False:
        out.append(("info", INBOUND_OFF_NOTE))
    return out


def make_inbound(cfg, engines, request=None):
    """The inbound answerer when voice.toml names inbound_brief, else None. The brief is checked now, at start."""
    if not cfg.inbound_brief:
        return None
    from . import inbound as inboundmod, talk, talk_store
    brief = inboundmod.load_inbound_brief(cfg.inbound_brief, cfg.opener)
    store = talk_store.Store().ensure()
    return inboundmod.Inbound(
        brief, cfg, engines, store, request=request or client.request,
        line_factory=lambda cid: ServiceLine(cid, max_backlog_ms=cfg.rx_backlog_max_ms, keep_ms=cfg.rx_keep_ms,
                                             audio_gone_s=cfg.audio_gone_s, detach_max_s=cfg.detach_max_s),
        clock=talk._Clock(), wall=time.time, sleep=time.sleep,
        out=lambda line: print(line, flush=True), err=lambda line: print(line, file=sys.stderr, flush=True),
        callers=cfg.inbound_callers, service_opener=cfgmod.service_opener)


AUTO_ANSWER_NOTE = ("auto_answer = true in the service config: outgoing calls are served. Incoming calls keep the "
                    "service's greeting and are not joined.")


INBOUND_OFF_NOTE = ("inbound_brief is set, but the service's auto_answer is not off: incoming calls are not answered "
                    "by the agent (set auto_answer = false in the service config for that)")


def _still_active():
    try:
        return active_call() is not None
    except client.ServiceDown:
        return False


if __name__ == "__main__":
    sys.exit(main())
