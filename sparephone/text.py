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


_CODE_WORDS = re.compile(r"(?i)\b(code|codes|verification|verify|otp|one[- ]time|passcode|pass code|pin|"
                         r"2fa|two[- ]factor|security|login|log in|sign[- ]in|confirm\w*|authenticat\w*)\b")
_CODE = re.compile(r"(?<![\w$€£.,:/-])(?:\d[ -]?){3,7}\d(?![\w%.,:/-])|\b(?=[A-Z0-9]*\d)[A-Z0-9]{6,8}\b")


def mask_codes(text: str) -> str:
    """Hide one-time codes: in a message that talks about codes, verification,
    PINs or logins, replace 4-8 digit groups (and 6-8 char upper-case
    alphanumeric codes) with [code hidden]. Amounts, dates, times and phone
    numbers in other messages are left alone."""
    if not text or not _CODE_WORDS.search(text):
        return text
    return _CODE.sub("[code hidden]", text)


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
