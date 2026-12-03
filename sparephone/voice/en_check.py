"""Is a transcript English? The ear server's `parakeet+en` engine asks this of Parakeet's text before it decides to
re-transcribe the same audio with an English-only Whisper, and again of Whisper's text before it uses it.

Parakeet v3 is multilingual and has no language pin; on phone audio it drifts ("čtyři" for "sure", "Zachodam",
"Neibert" for a weekday). A text is SUSPECT when it has a letter outside ASCII, or when it is one or two words and
not all of them are common English, or when fewer than half of its words are common English. Digits, symbols and
single ASCII letters are language neutral and count as English ("$100", "12", a spelled "T o x").

"Common English" is the 5000 words in en_common.txt (provenance in its header and in NOTICE), plus the same words
with a regular ending (-s, -es, -ies, -ed, -ing, -ly, -er, -est) or a contraction ('s, 're, 've, 'll, 'd, 'm,
n't). Ceiling: a fixed list calls a short name or a rare word suspect ("Raul", "Brindlecrest Drainage"; a longer
sentence around them is fine); a suspect turn only costs one recheck, and `choose` keeps Parakeet's plain-ASCII
text when Whisper's is not English and no shorter.

Known miss: a drift that lands on common English words ("None features" for a weekday) is not suspect.
"""
import re
from pathlib import Path

from .stt_whisper import INVENTED, _norm

WORDS_FILE = Path(__file__).with_name("en_common.txt")
HALLUCINATION_MAX_MS = 1500        # a stock Whisper phrase on a turn shorter than this is taken as invented
_TOKEN = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
_CONTRACTIONS = ("n't", "'s", "'re", "'ve", "'ll", "'d", "'m")
_NT_BASE = {"ca": "can", "wo": "will", "sha": "shall", "ai": "am"}
_words = None


def common_words():
    global _words
    if _words is None:
        _words = frozenset(line.strip() for line in WORDS_FILE.read_text(encoding="utf-8").splitlines()
                           if line.strip() and not line.startswith("#"))
    return _words


def tokens(text):
    """The word tokens of `text`, lowercased, curly apostrophes made straight."""
    return _TOKEN.findall((text or "").lower().replace("’", "'"))


def has_foreign_letters(text):
    """True when `text` has a letter outside ASCII (č, ä, Á, any non-Latin script)."""
    return any(c.isalpha() and ord(c) > 127 for c in text or "")


def _bases(w):
    """`w` and the forms it may come from by one regular ending or contraction."""
    out = [w]
    for c in _CONTRACTIONS:
        if w.endswith(c) and len(w) > len(c):
            b = w[:-len(c)]
            out.append(_NT_BASE.get(b, b) if c == "n't" else b)
            w = out[-1]
            break
    if w.endswith("ies") and len(w) > 4:
        out.append(w[:-3] + "y")
    for suf in ("es", "s", "ed", "ing", "ly", "er", "est"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            b = w[:-len(suf)]
            out += [b, b + "e"]
            if len(b) >= 4 and b[-1] == b[-2]:          # stopped -> stop, running -> run
                out.append(b[:-1])
    return out


def is_common(word):
    """True for a common English word (or a regular form of one). A token with a digit, or one ASCII letter (a
    spelled email or name), is neutral and counts."""
    w = word.lower().replace("’", "'")
    if any(c.isdigit() for c in w) or (len(w) == 1 and w.isascii()):
        return True
    words = common_words()
    return any(b in words for b in _bases(w))


def english_share(text):
    """(number of word tokens, number that are common English)."""
    ts = tokens(text)
    return len(ts), sum(1 for t in ts if is_common(t))


def suspect(text):
    """True when `text` may not be English (the rules are in the module docstring). Empty text is not suspect."""
    n, ok = english_share(text)
    if n == 0:
        return False
    if has_foreign_letters(text):
        return True
    if n <= 2 and ok < n:
        return True
    return ok * 2 < n


def stock_hallucination(text, audio_ms, primary=""):
    """True when `text` is one of Whisper's stock inventions ("Thank you.", "Thanks for watching"; the list is
    stt_whisper.INVENTED, the one the pager's Whisper engine already uses) on a turn under HALLUCINATION_MAX_MS, or
    on a longer turn when Parakeet's text shares none of its words. Why the second rule: on today's recordings
    medium Whisper said "Thank you." for most stretches of line noise, at any length; a caller who really says
    "thank you" is heard as English by Parakeet, so such a turn is never rechecked in the first place."""
    said = _norm(text)
    if said not in INVENTED:
        return False
    return audio_ms < HALLUCINATION_MAX_MS or not set(said.split()) & set(tokens(primary))


def choose(primary, recheck, audio_ms):
    """The text to return after a recheck. `primary` is Parakeet's suspect text, `recheck` Whisper's (English only).
    Whisper's text wins when it is English and not a stock invention. Otherwise the shorter of the two, where text
    with a letter outside ASCII counts as empty, so a drift into another language never comes back as words and
    the session asks the caller to repeat. A tie keeps Parakeet's text (a short name both engines heard)."""
    recheck = (recheck or "").strip()
    if recheck and stock_hallucination(recheck, audio_ms, primary):
        recheck = ""
    if recheck and not suspect(recheck):
        return recheck
    p = "" if has_foreign_letters(primary) else (primary or "").strip()
    r = "" if has_foreign_letters(recheck) else recheck
    return p if len(tokens(p)) <= len(tokens(r)) else r
