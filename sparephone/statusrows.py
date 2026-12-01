"""The three rows `sparephone status`, the status page and `sparephone doctor` share: Keep awake, Debug logging and
Speech. Plain text, fixed wording written here: nothing the service or a file said is passed through, so no row can
carry a phone number, an address, a transcript, a path or a secret. Speech is a cheap look (package present, model
folder present, a speech server's health address answering): no engine is built and no model is loaded.
"""
import re
import sys
import tomllib

from .keep_awake import MODES
from .voice import config as voicecfg
from .voice import debuglog, engines


def keep_awake_text(view, os_name, setting=None):
    """`view` is the service's status.keep_awake (None where it holds no lock), `os_name` "linux", "mac" or other."""
    if os_name != "linux":
        return "not used on this computer (Linux only)"
    if not isinstance(view, dict):
        return "not reported by the service" + (f" (setting: {setting})" if setting in MODES else "")
    mode = view.get("mode")
    if mode not in MODES:
        return "not reported by the service"
    if view.get("held") is True:
        return f"{mode}: held (a closed lid will not suspend this computer)"
    if mode == "off":
        return "off: nothing is held"
    problem = view.get("problem") if isinstance(view.get("problem"), str) else ""
    if "refused" in problem:
        why = "the system refused the lid-switch request"
    elif "power source" in problem:
        why = "the power source could not be read"
    elif view.get("on_mains") is False:
        why = "on battery"
    else:
        why = "no reason reported"
    return f"{mode}: not held ({why})"


def debug_text(now=None, env=None):
    """One line from debuglog.status_lines (the same function the status command always used)."""
    lines = debuglog.status_lines(now, env)
    parts = [lines[0].removeprefix("debug: ")]
    for line in lines[1:]:
        if line.startswith("until: "):
            parts.append("until " + line.removeprefix("until: "))
        elif line.startswith("audio recording: "):
            parts.append("audio recording " + ("on" if line.endswith("ON") else "off"))
        elif line.startswith("log: "):
            m = re.search(r"\((\d+) bytes\)\s*$", line)
            parts.append(f"log {m.group(1)} bytes" if m else "log size unknown")
    return ", ".join(parts)


def speech_text_from(av):
    """The result of engines.availability as one line."""
    out = []
    for kind in ("stt", "tts"):
        d = av[kind]
        head = d["pick"] or "none"
        if d.get("last_resort"):
            head += " (last choice: nothing else answered)"
        rest = "; ".join(f"{name}: {why}" for name, why in d["unavailable"].items())
        # With an engine picked, the others were only passed over: say so, or the row reads as if the
        # engine in use were the one that is missing.
        label = "also tried" if d["pick"] else "not available"
        out.append(f"{kind}: {head}" + (f" [{label}: {rest}]" if rest else ""))
        pager = av.get("pager") if kind == "stt" else None
        if pager and (pager["pick"] != d["pick"] or pager["pick"] not in (None, "whisper")):
            out.append(f"pager ear: {pager['pick'] or 'none'}"
                       + ("" if pager["pick"] in (None, "whisper") else " (cannot take the page's phrases as hints: install Whisper)"))
    note = ""
    if not av["stt"]["pick"] or not av["tts"]["pick"]:
        # No path here: the row is shown on the status page. The hint is enough to explain a "none"
        # on a machine whose engines live in a virtual environment.
        note = " (checked in the Python that ran this; a virtual environment may have more)"
    return "; ".join(out) + note


def _voice_cfg():
    """voice.toml for the engine settings, or the defaults when it is missing or unreadable. Never raises."""
    try:
        with open(voicecfg.config_path(), "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    data.setdefault("opening", "unused")
    try:
        return voicecfg.from_dict(data)
    except voicecfg.ConfigError:
        return voicecfg.from_dict({"opening": "unused"})


def speech_text(cfg=None):
    try:
        return speech_text_from(engines.availability(cfg or _voice_cfg()))
    except Exception as e:                                   # a row must never break the screen it is on
        return f"could not be checked ({type(e).__name__})"


def os_name():
    return "linux" if sys.platform.startswith("linux") else "mac" if sys.platform == "darwin" else "other"


def page_rows():
    """What the status page adds from this machine (the service does not know them)."""
    try:
        debug = debug_text()
    except Exception:
        debug = None
    return {"debug": debug, "speech": speech_text()}
