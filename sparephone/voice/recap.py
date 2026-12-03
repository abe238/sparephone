"""The recap a briefed call's code says when the model ended the call without one (session._end_with_callback).

Built only from the callee's own words on this call (transcript_log's callee turns), never from the model or the
brief's facts: the visit day and time, a site visit fee, a price, whose crew does the work, and an email address. Small
word rules, like guards.py: a fact they miss is left out of the recap, never guessed. Later mentions win.
"""
import re

from .guards import _email_hits
from .text import normalize

_NUM_WORDS = ("zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
              "seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand")
_MONEY = re.compile(r"\$\s?\d[\d,]*(?:\.\d{2})?|\b\d[\d,]*(?:\.\d{2})?\s*(?:dollars|bucks)\b"
                    rf"|\b(?:(?:{_NUM_WORDS}|and)[\s-]+)*(?:{_NUM_WORDS})[\s-]+(?:dollars|bucks)\b", re.I)
_DAY = r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday|today|tomorrow)"
_TIME = (r"(noon|midnight|\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|o'?clock)?"
         r"|(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)(?:[ -](?:thirty|fifteen|forty[ -]five))?"
         r"(?:\s*(?:a\.?m\.?|p\.?m\.?|o'?clock))?|in the (?:morning|afternoon|evening))")
_VISIT = re.compile(rf"\b{_DAY}\b(?:,?\s+(?:at|around|by|about)\s+{_TIME})?", re.I)
_FEE = re.compile(r"\b(?:fee|charge|trip charge|service call)\b", re.I)
_NO_FEE = re.compile(r"\b(?:no (?:fee|charge|trip charge)|(?:it'?s|that'?s|is) free|for free|free of charge|"
                     r"(?:don'?t|do not|won'?t|will not) charge|no cost|waive)", re.I)
_OWN_CREW = re.compile(r"\b(?:(?:our|my) own (?:crew|guys|team|people)|in[- ]house|(?:our|my) (?:crew|guys|team))\b", re.I)
_SUBS = re.compile(r"\bsub ?contract", re.I)
_RANGE_LOW = re.compile(rf"\b(\$?\d[\d,]*|{_NUM_WORDS})\s+(?:to|through|or)\s+$", re.I)
_RECAP_WORDS = re.compile(r"\b(?:recap|summar)", re.I)
_NOT = re.compile(r"\b(?:can'?t|cannot|won'?t|not|unable|no good|doesn'?t work)\b", re.I)


def _clauses(text):
    return [c for c in re.split(r"(?<=[.?!;])\s+", text or "") if c.strip()]


def items(callee_texts):
    """The facts in the callee's turns: an ordered dict-like list of (kind, phrase, keys), keys being the words a reply
    that mentions the fact holds (for has_recap). Kinds: visit, fee, price, crew, email."""
    got = {}
    for text in callee_texts:
        for c in _clauses(text):
            m = None
            for m in _VISIT.finditer(c):
                pass
            if m is not None and not _NOT.search(c[:m.start()]):   # "I can't do Thursday" is no visit
                day, time = m.group(1).lower(), m.group(2)
                got["visit"] = (f"a visit {day.capitalize() if day not in ('today', 'tomorrow') else day}"
                                + (f" at {time.lower()}" if time else ""), {day})
            money = [x.group(0) for x in _MONEY.finditer(c)]
            if _FEE.search(c) and _NO_FEE.search(c):
                got["fee"] = ("no fee", {"fee"})
            elif _FEE.search(c) and money:
                got["fee"] = (f"a fee of {money[-1]}", _keys(money[-1]))
            elif money:
                low = _RANGE_LOW.search(c[:c.rfind(money[-1])])      # "eight to twelve thousand dollars": a range
                if low:
                    got["price"] = (f"a range of {low.group(1)} to {money[-1]}", _keys(money[-1]) | {low.group(1).lower()})
                else:
                    got["price"] = (f"a price of {money[-1]}", _keys(money[-1]))
            if _SUBS.search(c):
                got["crew"] = ("a subcontractor", {"subcontract"})
            elif _OWN_CREW.search(c):
                got["crew"] = ("your own crew", {"crew"})
            hits = _email_hits(c)
            if hits:
                local, domain = hits[-1][2].split("@", 1)
                got["email"] = (f"email {local} at {domain.replace('.', ' dot ')}", {hits[-1][2]})
    return [(k, got[k][0], got[k][1]) for k in ("visit", "fee", "price", "crew", "email") if k in got]


def _keys(money):
    return {w for w in normalize(money).split() if w not in ("dollars", "bucks", "and")} or {normalize(money)}


def has_recap(reply, facts):
    """The reply recaps the facts: it says recap, summary or "to confirm", or it names at least two of them (the only
    one, when there is one). A fact counts when one of its key words or its email address is in the reply."""
    if not facts:
        return True
    if _RECAP_WORDS.search(reply or ""):
        return True
    words = set(normalize(reply).split())
    mails = {e for _, _, e in _email_hits(reply or "")}
    named = sum(1 for _, _, keys in facts if keys & words or keys & mails or any(k in normalize(reply) for k in keys if " " in k))
    return named >= min(2, len(facts))


def recap_line(facts, owner=""):
    """"To recap: a visit Thursday at noon, no fee, your own crew." plus "<owner> will confirm." with an owner name;
    None without a fact."""
    if not facts:
        return None
    line = "To recap: " + ", ".join(p for _, p, _ in facts) + "."
    return f"{line} {owner} will confirm." if owner else line
