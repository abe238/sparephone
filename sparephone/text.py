"""SMS text handling: a safe bMessage builder and an inbound sanitizer.

Builder technique: tether's bmessage.cpp (MIT) — reject control characters and
vCard delimiters, space-stuff BEGIN:/END: lines, LENGTH in UTF-8 bytes of the
whole BEGIN:MSG block. Rewritten here, not copied.
Sanitizer technique: ECHO pdu.c (GPL) and pinky's policy (Apache-2.0) — strip
bidi overrides, zero-width characters and the Unicode Tag block, which are used
to hide prompt injections.
"""
import re
import unicodedata

from .policy import validate_dial

MAX_SMS_CHARS = 1000

_BIDI = dict.fromkeys(map(ord, "‪‫‬‭‮⁦⁧⁨⁩‎‏؜"))
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿᠎"))


class TextError(ValueError):
    pass


def sanitize_inbound(text: str) -> str:
    """Make a received SMS body safe to hand to a model."""
    text = (text or "").translate(_BIDI).translate(_ZERO_WIDTH)
    out = []
    for ch in text:
        cp = ord(ch)
        if 0xE0000 <= cp <= 0xE007F:        # Unicode Tag block
            continue
        if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF or cp in (0x115F, 0x1160, 0x3164, 0xFFA0, 0x034F):
            continue                        # variation selectors, fillers, grapheme joiner
        if ch in "\n\t":
            out.append(ch)
        elif unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs"):
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


# One-time code detector. With masking on it fails toward hiding: no cue word is needed, so a body that is
# nothing but a code is hidden too, in any language. A run of digits is cut into pieces (one number each) and every
# piece is judged alone, so a code next to another number ("482913, 5 minutes", "482913 10:30", "PIN: 1234, 5678")
# is still hidden. It hides
#   - a standalone piece of 4 to 8 digits (any script's digits; one space or hyphen inside is allowed, "482 913",
#     "482-913"), and
#   - a standalone 6 to 8 character upper-case A-Z/0-9 token that has a digit and a letter ("8HX4K2"),
# unless the piece itself plainly shows the digits are something else: an amount (a currency sign before it or a
# currency word or % after it), a decimal or version number, a date, a time, or a phone number (9 or more digits, a
# "(206)" area code, "206 555 0100", a leading "+", or the fictional local "555-0100" form).
# Floor: when the body also has a cue word (code, PIN, login, ...), everything the first masker hid is hidden too,
# so this masker never shows what that one hid (tests/unit/test_text_masker_differential.py runs both). Ceiling: a
# code written out in words ("four eight two") or split by letters is not found, a plain 4-digit year or a
# 6-character order code is hidden too, and when two short groups follow a long one with no cue word
# ("4829 13") the short one stays. An owner who needs the raw text sets mask_codes = false.
_RUN = re.compile(r"[+(]?\d(?:[\d ().,:/\-]*\d)?")
_TOKEN = re.compile(r"\d(?:[\d.,:/\-]*\d)?")                 # one number: digits joined by tight punctuation
_PHONE = re.compile(r"\(\d{3}\)\s*\d{3}[ -]\d{4}|(?<!\d)\d{3} \d{3} \d{4}(?!\d)")
_CURRENCY_BEFORE = "$€£¥₹₩₽"
_CURRENCY_AFTER = re.compile(r"\s*(?:[$€£¥₹₩₽%]|(?:usd|eur|gbp|cad|aud|mxn|jpy|cny|chf|inr|brl|dollars?|euros?|pesos?|"
                             r"pounds?|yen)\b)", re.I)
_DATE = re.compile(r"^\d{1,4}([-/.])\d{1,2}\1\d{1,4}$")
_ALNUM_CODE = re.compile(r"(?<![A-Za-z0-9])(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{6,8}(?![A-Za-z0-9])")
# The first masker's rule, kept as a floor (see above).
_CUE_WORDS = re.compile(r"(?i)\b(code|codes|verification|verify|otp|one[- ]time|passcode|pass code|pin|"
                        r"2fa|two[- ]factor|security|login|log in|sign[- ]in|confirm\w*|authenticat\w*)\b")
_CUE_CODE = re.compile(r"(?<![\w$€£.,:/-])(?:\d[ -]?){3,7}\d(?![\w%.,:/-])|\b(?=[A-Z0-9]*\d)[A-Z0-9]{6,8}\b")
HIDDEN = "[code hidden]"


def _is_code_run(run: str) -> bool:
    """One number (a token, or two short groups joined by one space): is it a one-time code?"""
    digits = sum(ch.isdigit() for ch in run)
    if not 4 <= digits <= 8:
        return False                       # too short to be a code, or too long (a phone or card number)
    if ":" in run or "," in run:
        return False                       # a time, or a number with thousands separators
    if "." in run or "/" in run:
        return False                       # a decimal, a version, a date
    if _DATE.match(run):
        return False
    groups = re.split(r"[ -]", run)
    if "-" in run and groups == ["555", groups[-1]] and len(groups[-1]) == 4:
        return False                       # the fictional local phone form 555-0100
    if any(g == "" for g in groups):
        return False                       # double separators: not one code
    return True


def _digit_spans(text: str):
    """(start, end) of every one-time code made of digits, each judged alone."""
    spans = []
    for m in _RUN.finditer(text):
        run, base = m.group(0), m.start()
        if run[0] == "+":
            continue                       # +1 206 ...: a phone number
        phones = [(p.start() + base, p.end() + base) for p in _PHONE.finditer(run)]
        toks = [t for t in ((base + t.start(), base + t.end()) for t in _TOKEN.finditer(run))
                if not any(a <= t[0] < b for a, b in phones)]
        i = 0
        while i < len(toks):
            start, end = toks[i]
            tok = text[start:end]
            nxt = toks[i + 1] if i + 1 < len(toks) else None
            if (nxt and tok.isdigit() and len(tok) < 4 and text[nxt[0]:nxt[1]].isdigit()
                    and text[end:nxt[0]] in (" ", "-") and 4 <= len(tok) + nxt[1] - nxt[0] <= 8):
                end, tok, i = nxt[1], text[start:nxt[1]], i + 1      # "482 913": two short groups, one code
            i += 1
            if start and text[start - 1] in _CURRENCY_BEFORE:
                continue                   # an amount
            if _CURRENCY_AFTER.match(text[end:end + 12]):
                continue
            if _is_code_run(tok):
                spans.append((start, end))
    return spans


def _hidden_spans(text: str):
    """The merged (start, end) spans that hide_codes replaces."""
    spans = _digit_spans(text) + [(m.start(), m.end()) for m in _ALNUM_CODE.finditer(text)]
    if _CUE_WORDS.search(text):
        spans += [(m.start(), m.end()) for m in _CUE_CODE.finditer(text)]
    merged = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def hide_codes(text: str):
    """(text with one-time codes replaced by [code hidden], how many were hidden)."""
    if not text:
        return text, 0
    merged = _hidden_spans(text)
    out, last = [], 0
    for start, end in merged:
        out += [text[last:start], HIDDEN]
        last = end
    out.append(text[last:])
    return "".join(out), len(merged)


def mask_codes(text: str) -> str:
    """Hide one-time codes (see the notes above): the text only."""
    return hide_codes(text)[0]


def check_outbound(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise TextError("empty")
    if len(text) > MAX_SMS_CHARS:
        raise TextError("too_long")
    for ch in text:
        if ch in "\n\t":
            continue
        if unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cs"):
            raise TextError("control_character")
    return text


def build_bmessage(number: str, text: str) -> str:
    number = validate_dial(number)
    text = check_outbound(text)
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        # A body line starting with BEGIN: or END: could close the envelope early.
        if re.match(r"(?i)^(BEGIN|END):", line):
            line = " " + line
        lines.append(line)
    body = "BEGIN:MSG\r\n" + "\r\n".join(lines) + "\r\nEND:MSG\r\n"
    return ("BEGIN:BMSG\r\nVERSION:1.0\r\nSTATUS:UNREAD\r\nTYPE:SMS_GSM\r\n"
            "FOLDER:telecom/msg/outbox\r\n"
            "BEGIN:VCARD\r\nVERSION:2.1\r\nN:\r\nTEL:\r\nEND:VCARD\r\n"
            "BEGIN:BENV\r\nBEGIN:VCARD\r\nVERSION:2.1\r\nN:\r\nTEL:" + number + "\r\nEND:VCARD\r\n"
            "BEGIN:BBODY\r\nCHARSET:UTF-8\r\nLENGTH:" + str(len(body.encode("utf-8"))) + "\r\n"
            + body + "END:BBODY\r\nEND:BENV\r\nEND:BMSG\r\n")


def parse_bmessage_body(bmsg: str) -> str:
    """Extract the text between BEGIN:MSG and END:MSG of a fetched message."""
    m = re.search(r"BEGIN:MSG\r?\n(.*?)\r?\nEND:MSG", bmsg, re.S)
    return m.group(1) if m else ""
