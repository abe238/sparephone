"""The recorded-line opener: the first sentence of every call, said by code, never by a model (the owner's
permanent rule, 2026-12-04). Nothing heard before it has finished playing is kept in any form (audio, turn audio,
transcripts, heard logs, voicemail audio, far taps): it may be listened to live, never recorded.

The sentence is a per-install setting: the service config key `opener` (config.toml, policy.load_config), default
DEFAULT_OPENER. It must say it is an AI and that the line is recorded (check()). Nothing here reads a config file:
every helper takes the sentence as an argument, so a missed call site fails loudly instead of saying a default.

Where each consumer gets it (docs/SERVICE.md, "The opener"): the service from its own Config (the greeting); every
client tool (talk, voice, inbound, pager, rehearse, replay) from policy.load_config() on this machine, read in its
CLI entry (the voice agent at each call), the same way talk already looks up contact names.

    python3 -m sparephone.opener      prints {"opener": ...} as this machine's service config sets it
"""
import json
import re
import sys

DEFAULT_OPENER = "Hi, this is an AI assistant on a recorded line."
OPENER_MAX = 120

_AI = re.compile(r"\bAI\b", re.I)
_RECORDED_LINE = re.compile(r"\brecorded\s+line\b", re.I)
_END = ".!?"


def check(text) -> str:
    """The opener as it will be said (spacing tidied), or ValueError with the fixed reason. One sentence ending in
    . ! or ? with none of those inside it, at most OPENER_MAX characters, the whole word AI and the words "recorded
    line" (case aside), no digits. The session and the pager push it as its own sentence and compare it whole."""
    if not isinstance(text, str):
        raise ValueError("must be text in quotes")
    said = " ".join(text.split())
    if not said:
        raise ValueError("must not be empty")
    if len(said) > OPENER_MAX:
        raise ValueError(f"at most {OPENER_MAX} characters")
    if not all(c.isprintable() for c in said):
        raise ValueError("printable characters only")
    if any(c.isdigit() for c in said):
        raise ValueError("no digits")
    if said[-1] not in _END or any(c in _END for c in said[:-1]):
        raise ValueError("one sentence, ending in . ! or ?")
    if not _AI.search(said):
        raise ValueError("must say it is an AI (the word AI)")
    if not _RECORDED_LINE.search(said):
        raise ValueError("must say \"recorded line\"")
    return said


def _norm(text):
    return " ".join(str(text or "").split()).lower()


def starts_with_opener(text, opener) -> bool:
    """Does `text` begin with `opener` (case and spacing aside)?"""
    return _norm(text).startswith(_norm(opener))


def without_opener(text, opener) -> str:
    """`text` with a leading `opener` taken off (for checks that must judge the owner's own words only)."""
    text = str(text or "").strip()
    if not starts_with_opener(text, opener):
        return text
    words = len(str(opener).split())
    return " ".join(text.split()[words:])


_FIRST_SENTENCE = re.compile(r"(\S.*?[.!?])(?:\s+|$)", re.S)


def without_openers(text, opener) -> str:
    """`text` with a leading `opener` taken off, then any further leading sentence that check() accepts (an earlier
    opener, the default one, any sentence that is itself an opener). Code says the configured opener; a greeting or
    an opening written with another one in front would make callers hear two, and that one's "recorded" would count
    for the owner's own notice. When nothing more comes off, the result is exactly without_opener's."""
    rest = without_opener(text, opener)
    for _ in range(8):                         # a handful at most; a sentence that is not an opener ends it
        m = _FIRST_SENTENCE.match(rest)
        if not m:
            break
        try:
            check(m.group(1))
        except ValueError:
            break
        rest = rest[m.end():].strip()
    return rest


def with_opener(text, opener) -> str:
    """`text` with `opener` in front, exactly once. Idempotent."""
    text = str(text or "").strip()
    if starts_with_opener(text, opener):
        return text
    return f"{opener} {text}".strip()


def main(argv=None):
    """Print this machine's configured opener as JSON. Reads the service config only; places no call."""
    from . import policy
    cfg = policy.load_config()
    out = {"opener": cfg.opener, "config_loaded": cfg.loaded}
    if not cfg.loaded:
        out["config_problem"] = cfg.problem
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
