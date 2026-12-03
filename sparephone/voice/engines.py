"""Choosing the speech engines from voice.toml, for both the talk agent (cli.py) and the pager (pager.py).

stt = "auto" | "parakeet" | "whisper" | "vosk" | "ultra" | "remote"   tts = "auto" | "http" | "phonon" | "flite"
pager_stt = "auto" | "whisper" | "parakeet" | "vosk" | "ultra"  (the pager's ear; auto: whisper when it is here, else whatever `stt` gives)

An engine named in the file is the engine used: if it cannot load, that is an error that says why and what to
install, never a quiet swap. Only "auto" tries a list, and it records what it tried so that `--check`, the
talk agent's start-up line and the pager can say which engine is active and why. "ultra" (Parakeet Ultra through a Swift
helper, docs/SETUP-MAC.md) comes first in the voice agent's auto list when it can run (Apple silicon, helper built,
model folder complete), else it is left out; the pager and the voice agent read the same `stt` setting unless
`pager_stt` says otherwise (below). "remote" (a speech server on another machine of the owner's, stt_remote.py) is never in
an auto list: only `stt = "remote"` with `stt_remote_ok = true` selects it, and it wraps the engine auto would pick here
as its fallback. Every import is lazy: the
package imports, and every test passes, with none of the optional engines installed.
"""
import http.client
import importlib.util
import os
import platform
import shutil
import socket
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path


class Unavailable(Exception):
    """An engine cannot run here. The text is fixed wording written by us (never caller words): what is
    missing and the exact lines that fix it. It always starts with 'not available:'."""


@dataclass
class Picked:
    engine: object
    name: str
    why: str            # one line: "set in voice.toml" or what auto tried


PROBE_TIMEOUT_S = 0.75      # how long start-up waits for a speech server's health check, once, never per sentence
PARAKEET_NEED = "needs Apple silicon and the parakeet_mlx package"
ULTRA_NEED = "needs an Apple silicon Mac"
ULTRA_NO_HELPER = "the helper is not built here (see the Mac setup guide)"
ULTRA_NO_MODEL = ("no complete Parakeet Ultra model folder named parakeet-ultra "
                  "(fetch it with  sparephone voice --fetch-ultra  or set ultra_model in voice.toml; see the Mac setup guide)")
ULTRA_MODEL_PARTS = ("Encoder.mlmodelc", "Decoder.mlmodelc", "JointDecisionv3.mlmodelc", "Preprocessor.mlmodelc")
# FluidAudio (measured with the helper): the folder must be NAMED parakeet-ultra and hold the marker file below, or it
# refuses to load it offline, whatever else is inside.
ULTRA_MODEL_DIR = "parakeet-ultra"
ULTRA_MODEL_MARKER = ".fluidaudio-revision"
# Measured on real calls on a Mac (2026-11-30): equal accuracy to the MLX Parakeet on identical turns, about 0.1 s a turn
# against about 1.2 s, on the Neural Engine so it never stalls beside a local model on the GPU, no text on 120 silence
# and noise clips. That is why auto tries it first once it can run.
ULTRA_AUTO_WHY = "the fastest ear here: Parakeet Ultra on the Neural Engine, ready to run"
FLITE_INSTALL = ("install flite with your package manager, for example  sudo pacman -S flite  or  "
                 "sudo apt install flite  (steps: docs/SPEECH-LINUX.md)")


def probe_server(url, strict=True, timeout=None):
    """Is a speech server answering at `url` (its health address)? Returns (ok, detail), one short GET, no body
    sent, no token, no words. strict: only a 200 counts (the Phonon server). Not strict (a generic server whose
    health address we do not know): any answer below 500 counts, because something is listening and speaking HTTP."""
    from .tts import _open_connection
    timeout = PROBE_TIMEOUT_S if timeout is None else timeout
    u = urllib.parse.urlsplit(url)
    t0 = time.monotonic()
    try:
        conn = _open_connection(u, timeout)
        try:
            conn.request("GET", u.path or "/")
            code = conn.getresponse().status
        finally:
            conn.close()
    except socket.timeout:
        return False, f"did not answer within {timeout:g} s"
    except (OSError, http.client.HTTPException):
        return False, "no answer"
    ms = round((time.monotonic() - t0) * 1000)
    if code == 200 or (not strict and code < 500):
        return True, f"answered in {ms} ms"
    return False, f"answered with status {code}, not 200" if strict else f"answered with status {code}"


def _hostport(url):
    u = urllib.parse.urlsplit(url)
    return f"{u.hostname}:{u.port}" if u.port else (u.hostname or "")


def _have_module(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def ultra_helper_path(cfg):
    """The helper binary: ultra_helper in voice.toml, else where `swift build -c release` in mac/ultra-stt puts it."""
    if cfg.ultra_helper:
        return Path(os.path.expanduser(cfg.ultra_helper))
    return Path(__file__).resolve().parents[2] / "mac" / "ultra-stt" / ".build" / "release" / "ultra-stt"


def ultra_model_path(cfg):
    """The model folder: ultra_model in voice.toml, else <state folder>/models/parakeet-ultra. Never downloaded here."""
    if cfg.ultra_model:
        return Path(os.path.expanduser(cfg.ultra_model))
    from .. import paths
    return paths.state_dir() / "models" / ULTRA_MODEL_DIR


def ultra_model_complete(model):
    """Is `model` a folder the helper will load: named parakeet-ultra, marker file, all four parts. Shared with the fetch."""
    return (model.name == ULTRA_MODEL_DIR and (model / ULTRA_MODEL_MARKER).is_file()
            and all((model / part).is_dir() for part in ULTRA_MODEL_PARTS))


def ultra_reason(cfg, system=None, machine=None):
    """None when the helper and the model folder are in place, else fixed wording (no path) for why not."""
    if (system or platform.system()) != "Darwin" or (machine or platform.machine()) != "arm64":
        return ULTRA_NEED
    helper = ultra_helper_path(cfg)
    if not (helper.is_file() and os.access(helper, os.X_OK)):
        return ULTRA_NO_HELPER
    if not ultra_model_complete(ultra_model_path(cfg)):
        return ULTRA_NO_MODEL
    return None


def _make_stt(name, cfg, probe=False):
    if name == "parakeet":
        if not (_have_module("parakeet_mlx") and _have_module("mlx")):
            raise Unavailable(f"not available: parakeet ({PARAKEET_NEED}; it is not installed here)")
        from .stt import ParakeetStt
        try:
            return ParakeetStt()
        except ImportError as e:
            raise Unavailable(f"not available: parakeet (the package {e.name} could not be imported)") from None
    if name == "whisper":
        from .stt_whisper import WhisperStt
        return WhisperStt(cfg.whisper_model, cfg.whisper_threads, cfg.whisper_compute, cfg.whisper_beam,
                          cfg.whisper_prompt, cfg.whisper_no_speech, cfg.whisper_min_logprob,
                          hints=cfg.whisper_hints)
    if name == "vosk":
        from .stt_vosk import VoskStt
        return VoskStt(cfg.vosk_model, grammar=cfg.vosk_grammar)
    if name == "ultra":
        why = ultra_reason(cfg)
        if why:
            raise Unavailable(f"not available: ultra ({why})")
        from .stt_ultra import UltraStt
        eng = UltraStt([str(ultra_helper_path(cfg))], ultra_model_path(cfg))        # waits for the helper's ready line
        eng.pick_note = ULTRA_AUTO_WHY      # only an auto pick reads it
        return eng
    if name == "remote":
        return _make_remote_stt(cfg)
    raise Unavailable(f"not available: unknown speech to text engine {name}")


def _make_remote_stt(cfg):
    """The remote ear plus its local fallback (what `auto` picks here, built now). One health GET at start names the
    server's engine on the engines line; it never fails the build (the self check is the gate). Never the address."""
    from .stt_remote import RemoteStt, describe_local
    if not cfg.stt_remote_url:
        raise Unavailable("not available: remote (set stt_remote_url in voice.toml)")
    try:
        local = _pick("speech-to-text", "auto", _stt_order(cfg), _make_stt, cfg, note=False)
    except Unavailable as e:
        raise Unavailable("not available: remote (it needs a local engine to fall back on, and none works here)\n  "
                          + str(e)) from None
    try:
        eng = RemoteStt(cfg.stt_remote_url, local.engine, remote_ok=cfg.stt_remote_ok, timeout_s=cfg.stt_remote_timeout_s,
                        prompt=cfg.whisper_prompt, local_name=describe_local(local.name, cfg))
    except ValueError as e:
        raise Unavailable(f"not available: remote ({e})") from None
    eng.describe()
    return eng


def _make_tts(name, cfg, probe=False, probe_fn=None):
    """probe True (only "auto" asks for it): ask the speech server for its health once, and refuse to be built when
    it does not answer, so the next choice in the list gets its turn. A named engine is never probed."""
    if name == "flite":
        from .tts_flite import FliteTts
        return FliteTts(voice=cfg.tts_voice)
    if name in ("phonon", "http"):
        from .tts import HttpTts, PhononTts
        try:
            if name == "phonon":
                eng = PhononTts(cfg.tts_phonon_url, cfg.tts_voice, remote_ok=cfg.tts_remote_ok)
                health, strict = eng.health_url, True
            else:
                eng = HttpTts(cfg.tts_url, cfg.tts_voice, cfg.tts_cancel_url, remote_ok=cfg.tts_remote_ok)
                u = urllib.parse.urlsplit(cfg.tts_url)
                health, strict = u._replace(path="/health", query="", fragment="").geturl(), False
        except ValueError as e:
            raise Unavailable(f"not available: {name} ({e})") from None
        if probe:
            ok, detail = (probe_fn or probe_server)(health, strict=strict)
            where = _hostport(health)
            if not ok:
                raise Unavailable(f"not available: no {name} speech server answered at {where} ({detail})")
            eng.pick_note = f"{name} speech server at {where} {detail}"
        return eng
    raise Unavailable(f"not available: unknown text to speech engine {name}")


def _auto_stt():
    """parakeet (Apple silicon only), then whisper when its package and its model are here, then vosk. Whisper
    comes before Vosk because the small Vosk model mishears short answers over a phone line (docs/SPEECH-LINUX.md)."""
    return ["parakeet", "whisper", "vosk"]


def _stt_order(cfg, system=None, ultra=None):
    """The voice agent's auto order: Parakeet Ultra first when it can run here right now (the one availability check,
    `_stt_reason`: Apple silicon, helper built, complete model folder), else `_auto_stt()` unchanged. An Ultra that
    cannot run is left out, so the tried list and every other platform read exactly as before. The pager never calls
    this: its own auto picks Whisper first and only then falls back to what `stt` gives."""
    if _stt_reason(cfg, "ultra", system, ultra=ultra) is None:
        return ["ultra"] + _auto_stt()
    return _auto_stt()


def _auto_tts(system):
    """(engine, probe) in the order auto tries them. A speech server comes first because its voice is far better
    than flite's; it must answer a health check at start. On a Mac the generic http server stays first, and an
    unanswered http is still the last choice (unchanged: nothing running is then reported when a call speaks).
    Elsewhere flite, which needs no server, comes before that last http."""
    if system == "Darwin":
        return [("http", True), ("phonon", True), ("http", False)]
    return [("phonon", True), ("http", True), ("flite", False), ("http", False)]


def _tag(picked):
    """Leave the choice on the engine itself, so a caller that only holds the engine can still say which one
    is active and why."""
    detail = getattr(picked.engine, "detail", "")
    if detail:
        picked.why += f"; {detail}"
    try:
        picked.engine.engine_note = f"{picked.name} ({picked.why})"
    except AttributeError:
        pass
    return picked


def _pick(kind, wanted, order, make, cfg, note=True):
    if wanted != "auto":
        try:
            return _tag(Picked(make(wanted, cfg), wanted, "set in voice.toml"))
        except Unavailable:
            raise
        except ImportError as e:
            raise Unavailable(f"not available: {wanted} (the package {e.name} is not installed)") from None
    tried = []
    for item in order:
        name, probe = item if isinstance(item, tuple) else (item, False)
        try:
            eng = make(name, cfg, probe)
        except Unavailable as e:
            tried.append(f"{name}: {e}")
            continue
        except ImportError as e:
            tried.append(f"{name}: not available: the package {e.name} is not installed")
            continue
        why = "auto" if not tried else "auto, after " + "; ".join(t.split("\n")[0] for t in tried)
        if note and getattr(eng, "pick_note", ""):
            why += f"; {eng.pick_note}"
        return _tag(Picked(eng, name, why))
    raise Unavailable(f"not available: no {kind} engine works here. Tried:\n  " + "\n  ".join(tried))


def pick_stt(cfg, note=True):
    return _pick("speech-to-text", cfg.stt, _stt_order(cfg), _make_stt, cfg, note)


def pick_pager_stt(cfg):
    """The pager's ear. A named `pager_stt` is obeyed like `stt` (cannot run: an error that says so). "auto": Whisper
    when its package and model are here, because it is the one ear that takes the page's phrases as hints (Parakeet
    wrote "Raw back" and "Well back" for "rollback" on a real page call); otherwise whatever `stt` resolves to."""
    if cfg.pager_stt != "auto":
        return _pick("speech-to-text", cfg.pager_stt, [], _make_stt, cfg)
    if _stt_reason(cfg, "whisper", have_module=_have_module) is None:
        try:
            return _tag(Picked(_make_stt("whisper", cfg), "whisper", "auto, the pager prefers whisper"))
        except Unavailable:
            pass
    return pick_stt(cfg, note=False)       # the pick note says "fastest ear" for the voice agent, not for the pager


def pick_tts(cfg, system=None):
    return _pick("text-to-speech", cfg.tts, _auto_tts(system or platform.system()), _make_tts, cfg)


def pick_speech(cfg, system=None, pager=False):
    """(stt Picked, tts Picked). Both are tried even if the first fails, so one message lists everything
    that is missing. pager True: the ear comes from `pager_stt` (pick_pager_stt) instead of `stt`."""
    problems, stt, tts = [], None, None
    try:
        stt = pick_pager_stt(cfg) if pager else pick_stt(cfg)
    except Unavailable as e:
        problems.append(f"speech to text: {e}")
    try:
        tts = pick_tts(cfg, system)
    except Unavailable as e:
        problems.append(f"text to speech: {e}")
    if problems:
        raise Unavailable("\n".join(problems))
    return stt, tts


def describe(stt, tts):
    return f"engines: stt={stt.name} ({stt.why}); tts={tts.name} ({tts.why})"


def suggest(system=None, which=None):
    """The engine names to write into a fresh voice.toml: always "auto". Auto picks the best recognizer that is
    installed at each start (so installing Whisper later needs no edit) and finds a speech server first, falling
    back to flite; a pinned name would hide a better engine installed later. No probing, no model loading."""
    return "auto", "auto"


def _stt_reason(cfg, name, system=None, have_module=_have_module, model_folder=None, ultra=None):
    """None when the speech to text engine `name` could run here (packages and model folders looked for, nothing
    loaded), else the fixed wording for why not. The one place that knows what "whisper is available" means."""
    if model_folder is None:
        from .stt_whisper import resolve_model as model_folder
    if name == "parakeet":
        return None if have_module("parakeet_mlx") and have_module("mlx") else PARAKEET_NEED
    if name == "whisper":
        if not have_module("faster_whisper"):
            return "the faster-whisper package is not installed"
        if model_folder(cfg.whisper_model) is None:
            return "no Whisper model on this machine (run page --fetch-speech-model)"
        return None
    if name == "vosk":
        if not have_module("vosk"):
            return "the vosk package is not installed"
        if not cfg.vosk_model or not os.path.isdir(os.path.expanduser(cfg.vosk_model)):
            return "no Vosk model folder (vosk_model in voice.toml)"
        return None
    if name == "ultra":
        return (ultra or (lambda: ultra_reason(cfg, system)))()
    if name == "remote":                   # settings only, no request; and a local engine must be there to fall back on
        if not cfg.stt_remote_url:
            return "set stt_remote_url in voice.toml"
        from .stt_remote import LEAVES, NOUN, SETTING
        from .tts import _endpoint
        try:
            _endpoint(cfg.stt_remote_url, cfg.stt_remote_ok, noun=NOUN, setting=SETTING, leaves=LEAVES)
        except ValueError as e:
            return str(e)
        if all(_stt_reason(cfg, n, system, have_module, model_folder, ultra) for n in _stt_order(cfg, system, ultra)):
            return "no local engine to fall back on"
        return None
    return f"unknown speech to text engine {name}"


def availability(cfg, system=None, have_module=_have_module, model_folder=None, probe=None, ultra=None):
    """What `auto` (or the engine named in voice.toml) would pick RIGHT NOW, and the first reason each other engine
    gives, without loading a model or building an engine: a package is looked for (find_spec, no import), a model
    folder is looked for, a speech server gets its one health GET. For status rows, never for choosing.
    Returns {"stt"|"tts": {"pick": name or None, "named": bool, "last_resort": bool, "unavailable": {name: reason}}}.
    Reasons are fixed wording: no path, no address and no model name in them."""
    if model_folder is None:
        from .stt_whisper import resolve_model as model_folder

    def stt_reason(name, last=False):
        return _stt_reason(cfg, name, system, have_module, model_folder, ultra)

    def tts_reason(name, last):
        if name == "flite":
            return None if shutil.which("flite") else "flite is not installed"
        try:
            _make_tts(name, cfg, probe=not last, probe_fn=probe)
        except Unavailable as e:
            return str(e).split("\n")[0].removeprefix("not available: ")
        return None

    def walk(order, reason, wanted):
        out = {"pick": None, "named": wanted != "auto", "last_resort": False, "unavailable": {}}
        for item in ([wanted] if wanted != "auto" else order):
            name, last = item if isinstance(item, tuple) else (item, False)
            why = reason(name, last)
            if why is None:
                if out["pick"] is None:
                    out["pick"], out["last_resort"] = name, bool(last)
                continue
            out["unavailable"].setdefault(name, why)
        return out

    system = system or platform.system()
    tts_order = [(n, probed is False) for n, probed in _auto_tts(system)]
    stt = walk(_stt_order(cfg, system, ultra), stt_reason, cfg.stt)
    if cfg.pager_stt != "auto":
        pager = walk([], stt_reason, cfg.pager_stt)
    else:
        pager = walk(["whisper"], stt_reason, "auto")
        pager = pager if pager["pick"] else stt
    return {"stt": stt, "pager": pager, "tts": walk(tts_order, tts_reason, cfg.tts)}
