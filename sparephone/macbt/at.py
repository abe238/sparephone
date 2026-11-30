"""AT command rules for the Mac backend: pure functions, no Bumble, no I/O.

Three jobs:

* the allowlist of commands the service may write (`check_service_at`), with a self-contained
  second check on every dial string that does not rely on `sparephone.policy`;
* builders for the two commands that carry caller-chosen data (`dial_command`, `vts_command`);
* `vet`, which judges one parsed response line from the phone before anything else touches it.

Every reason a function returns or raises is fixed text. Peer bytes never appear in it.
"""
import re
from dataclasses import dataclass

from .. import policy


class DisallowedAtCommand(Exception):
    """A command that is not on the allowlist. Nothing was written."""


class DialRefused(Exception):
    """The number may not be dialed. Nothing was sent (before_push), so a retry is safe."""
    before_push = True

    def __init__(self, reason="that number may not be dialed"):
        super().__init__(reason)
        self.refusal_reason = reason


# A frozen copy of policy.EMERGENCY (policy.py), so the last check before a dial string reaches the
# phone does not depend on a module that someone may loosen. tests/unit/test_macbt_at.py asserts that
# this is a superset of policy.EMERGENCY.
EMERGENCY_COPY = frozenset("""
000 08 100 101 102 103 104 106 108 110 111 112 113 115 117 118 119 120 122 123
124 125 127 128 131 132 133 140 150 155 160 166 190 191 192 193 194 197 199 911
933 988 999 1122 1515 15 16 17 18 19 911911 112112
""".split())

MIN_DIAL_DIGITS = 7

# The probe's list (mac/bumble-probe/probe/hf.py ALLOWED_AT), copied with [0-9] in place of \d so a
# non-ASCII digit never matches, plus the four commands phase 1 adds. Full match only.
_ATD = re.compile(r"ATD(\+?)([0-9]{7,15});")
ALLOWED_AT = tuple(
    re.compile(p)
    for p in (
        r"AT\+BRSF=[0-9]{1,5}",
        r"AT\+BAC=[12](,[12])?",
        r"AT\+CIND=\?",
        r"AT\+CIND\?",
        r"AT\+CMER=3,,,1",
        r"AT\+BCS=[12]",
        r"ATA",
        r"AT\+CHUP",
        r"AT\+VGS=(1[0-5]|[0-9])",
        r"AT\+CLIP=1",
        r"AT\+CLCC",
        r"AT\+VTS=[0-9*#A-D]",
    )
)


def check_service_at(cmd):
    """Return cmd if the service may write it, else raise DisallowedAtCommand.

    ATD is the one command with a free part, so it gets its own second check on the digits: with
    leading zeros stripped there must be at least 7 left, and they must not be an emergency number.
    """
    if not isinstance(cmd, str):
        raise DisallowedAtCommand("AT command is not on the allowlist")
    dial = _ATD.fullmatch(cmd)
    if dial:
        digits = dial.group(2)
        stripped = digits.lstrip("0")
        if len(stripped) < MIN_DIAL_DIGITS or digits in EMERGENCY_COPY or stripped in EMERGENCY_COPY:
            raise DisallowedAtCommand("dial string refused")
        return cmd
    if not any(p.fullmatch(cmd) for p in ALLOWED_AT):
        raise DisallowedAtCommand("AT command is not on the allowlist")
    return cmd


_DIAL_NUMBER = re.compile(r"\+?[0-9]{7,15}")


def dial_command(number):
    """Build 'ATD<number>;' for a number the policy allows, or raise DialRefused.

    The number is never put into an exception message.
    """
    try:
        n = policy.validate_dial(number)
    except Exception:
        raise DialRefused("that number is not dialable") from None
    if policy.is_emergency(n):
        raise DialRefused("that number may not be dialed")
    if not _DIAL_NUMBER.fullmatch(n):
        raise DialRefused("that number is not dialable")
    try:
        return check_service_at("ATD" + n + ";")
    except DisallowedAtCommand:
        raise DialRefused("that number may not be dialed") from None


def vts_command(digit):
    """Build 'AT+VTS=<digit>' for one tone, or raise DisallowedAtCommand."""
    return check_service_at("AT+VTS=" + digit if isinstance(digit, str) else None)


# --- response vetting ----------------------------------------------------------------------

MAX_LINE = 256
MAX_TEXT_FIELD = 64
MAX_CLCC_LINES = 7
STATUS_CODES = ("OK", "ERROR", "+CME ERROR")
TERMINAL_CODES = ("BUSY", "NO CARRIER", "NO ANSWER", "DELAYED", "BLACKLISTED")

_CODE = re.compile(r"\+?[A-Z][A-Z0-9 ]{0,31}")
_NUMBER = re.compile(rb"\+?[0-9*#]{0,32}")
_INT2 = re.compile(rb"[0-9]{1,2}")
_INT3 = re.compile(rb"[0-9]{1,3}")
_DIGIT = re.compile(rb"[0-9]")


_KEPT = frozenset(b'+:,"; -=?()*#')


def line_shape(data, limit=96):
    """The shape of bytes from the phone, safe to log: every letter becomes A or a and every digit 9, so no
    name and no number survives. Punctuation and the line ends stay, which is what a framing fault shows in."""
    try:
        out = []
        for b in bytes(data[:limit]):
            if 65 <= b <= 90:
                out.append("A")
            elif 97 <= b <= 122:
                out.append("a")
            elif 48 <= b <= 57:
                out.append("9")
            elif b == 13:
                out.append("\\r")
            elif b == 10:
                out.append("\\n")
            elif b in _KEPT:
                out.append(chr(b))
            else:
                out.append("^" if b < 32 else "~" if b >= 127 else ".")
        return "len=%d [%s]%s" % (len(data), "".join(out), "..." if len(data) > limit else "")
    except Exception:
        return "len=? [unreadable]"


def _is_empty(params):
    return params == [] or params == [b""]


def _scalars(params):
    return isinstance(params, list) and len(params) <= 16 and all(isinstance(p, bytes) for p in params)


def _num(value, pattern, lo, hi):
    if not pattern.fullmatch(value):
        return None
    n = int(value)
    return n if lo <= n <= hi else None


_VOLUME_EQUALS = re.compile(rb"\+(VG[SM])=([0-9]{1,2})")


def normalize(raw, code, params):
    """An iPhone reports its speaker volume as '+VGS=7' where the specification's other form is '+VGS: 7', and
    the microphone volume the same way ('+VGM=7'; a report that changes no state, and refusing it would cost a
    link reset). Bumble splits a line at the colon, so the '=' form arrives as the code '+VGS=7' with no
    parameters. This turns exactly that whole line (judged on the raw bytes, so nothing may follow it) into the
    usual pair; vet still judges the range. Everything else is returned unchanged."""
    if isinstance(code, str) and _is_empty(params) and isinstance(raw, (bytes, bytearray)):
        match = _VOLUME_EQUALS.fullmatch(bytes(raw))
        if match:
            return "+" + match.group(1).decode(), [match.group(2)]
    return code, params


def command_name(cmd):
    """The fixed name of an AT command for a log line ('ATD', 'AT+VTS'): never its argument."""
    match = re.match(r"AT(\+[A-Z]{1,8}|[A-Z])", cmd) if isinstance(cmd, str) else None
    return match.group(0) if match else "none"


def vet(raw, code, params, *, pending=None, indicators=None, clcc_seen=None, quarantine=False):
    """Judge one response line. Returns None to accept it or a fixed reason string to trip the guard.

    raw         the line's bytes as received (for the length cap only)
    code        the parsed code, e.g. '+CLIP'
    params      the parsed parameter list (Bumble's AtResponse.parameters)
    pending     the command currently waiting for its answer, or None
    indicators  the supported values of each AG indicator in order, e.g. [{0, 1}, {0, 1, 2, 3}],
                or None when the list is not known yet
    clcc_seen   a set of the idx values already seen in the current AT+CLCC reply; vet adds to it
                and refuses a duplicate or an eighth line. None skips that check.
    quarantine  True while a late status code is expected (4.6): a stray OK or ERROR is tolerated

    Never raises for peer data.
    """
    try:
        return _vet(raw, code, params, pending, indicators, clcc_seen, quarantine)
    except Exception:
        return "response check failed"


def _vet(raw, code, params, pending, indicators, clcc_seen, quarantine):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_LINE:
        return "response line too long"
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return "response code malformed"
    cind_test = code == "+CIND" and pending == "AT+CIND=?"
    if not cind_test and not _scalars(params):
        return "response parameters malformed"
    if cind_test:
        return None  # nested lists are expected here; the probe's cind_response_ok judges this one
    n = len(params)

    if code in STATUS_CODES:
        if pending is None and not quarantine:
            return "stray status reply"
        if code != "+CME ERROR" and not _is_empty(params):
            return "status reply with parameters"
        return None
    if code in TERMINAL_CODES:
        return None if _is_empty(params) else "status reply with parameters"
    if code == "RING":
        return None if _is_empty(params) else "RING with parameters"

    if code == "+CIEV":
        if n != 2 or not indicators:
            return "indicator report malformed"
        index = _num(params[0], _INT2, 1, len(indicators))
        if index is None:
            return "indicator index out of range"
        value = _num(params[1], _INT2, 0, 99)
        if value is None or value not in indicators[index - 1]:
            return "indicator value out of range"
        return None

    if code == "+CIND":
        if pending == "AT+CIND?":
            if not indicators or n != len(indicators):
                return "indicator read malformed"
            for supported, value in zip(indicators, params):
                v = _num(value, _INT2, 0, 99)
                if v is None or v not in supported:
                    return "indicator read value out of range"
        return None

    if code == "+CLIP":
        if not 2 <= n <= 6:
            return "caller id malformed"
        if not _NUMBER.fullmatch(params[0]) or not _INT3.fullmatch(params[1]):
            return "caller id malformed"
        if any(len(p) > MAX_TEXT_FIELD for p in params[2:5]):
            return "caller id field too long"
        if n == 6 and params[5] != b"" and params[5] not in (b"0", b"1", b"2"):
            return "caller id validity malformed"
        return None

    if code == "+CLCC":
        if not 5 <= n <= 10:
            return "call list line malformed"
        idx = _num(params[0], _DIGIT, 1, 7)
        if idx is None:
            return "call list index out of range"
        if (_num(params[1], _DIGIT, 0, 1) is None or _num(params[2], _DIGIT, 0, 5) is None
                or _num(params[3], _DIGIT, 0, 9) not in (0, 1, 2, 9) or _num(params[4], _DIGIT, 0, 1) is None):
            return "call list line malformed"
        if n > 5 and not _NUMBER.fullmatch(params[5]):
            return "call list number malformed"
        # An iPhone lists an INCOMING caller who hides the number with an empty number AND an empty type.
        hidden = n > 6 and params[1] == b"1" and params[5] == b"" and params[6] == b""
        if n > 6 and not (_INT3.fullmatch(params[6]) or hidden):
            return "call list number type malformed"
        if any(len(p) > MAX_TEXT_FIELD for p in params[7:]):
            return "call list field too long"
        if clcc_seen is not None:
            if idx in clcc_seen or len(clcc_seen) >= MAX_CLCC_LINES:
                return "call list reply malformed"
            clcc_seen.add(idx)
        return None

    if code in ("+VGS", "+VGM"):
        if n != 1 or _num(params[0], _INT2, 0, 15) is None:
            return "volume report malformed"
        return None
    if code == "+BSIR":
        if n != 1 or _num(params[0], _DIGIT, 0, 1) is None:
            return "in-band ring report malformed"
        return None
    if code == "+BCS":
        if n != 1 or _num(params[0], _DIGIT, 1, 3) is None:
            return "codec report malformed"
        return None
    return None  # a well-formed code we do not handle: ignored and counted by the caller


# --- parsed forms --------------------------------------------------------------------------

INCOMING, OUTGOING = "incoming", "outgoing"
STATES = {0: "active", 1: "held", 2: "dialing", 3: "alerting", 4: "incoming", 5: "waiting"}


@dataclass(frozen=True)
class ClccEntry:
    idx: int
    direction: str          # "incoming" (dir 1, mobile terminated) or "outgoing" (dir 0)
    stat: int
    state: str              # from STATES
    mode: int
    mpty: int
    number: str             # "" when the line carries none; a leading + added for type 145
    number_type: int | None


@dataclass(frozen=True)
class ClipInfo:
    number: str
    number_type: int
    withheld: bool          # validity 1 or 2; absent, empty or 0 is valid


def display_number(number, number_type):
    """The number as the service sees it: a type-145 (international) number gets its leading +."""
    if number and not number.startswith("+") and number_type == 145:
        return "+" + number
    return number


def parse_clcc(params):
    """One vetted +CLCC line to a ClccEntry. ValueError (fixed text) if it is not valid."""
    problem = vet(b"", "+CLCC", params)
    if problem:
        raise ValueError(problem)
    number = params[5].decode("ascii") if len(params) > 5 else ""
    number_type = int(params[6]) if len(params) > 6 and params[6] else None
    stat = int(params[2])
    return ClccEntry(
        idx=int(params[0]), direction=INCOMING if params[1] == b"1" else OUTGOING, stat=stat,
        state=STATES[stat], mode=int(params[3]), mpty=int(params[4]),
        number=display_number(number, number_type), number_type=number_type,
    )


def parse_clip(params):
    """One vetted +CLIP line to a ClipInfo. ValueError (fixed text) if it is not valid."""
    problem = vet(b"", "+CLIP", params)
    if problem:
        raise ValueError(problem)
    number_type = int(params[1])
    withheld = len(params) == 6 and params[5] in (b"1", b"2")
    return ClipInfo(number=display_number(params[0].decode("ascii"), number_type),
                    number_type=number_type, withheld=withheld)
