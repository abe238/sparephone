"""MAP on the Mac backend: request shapes, the listing parser, the bMessage reader, ids and the record check
(texts, design sections 1.2, 3.2, 3.3 and 4.6).

Pure: no Bumble, no I/O, no logging. This is where a stranger's bytes are parsed, so:

* the listing goes through the standard library's expat with every declaration refused (a DOCTYPE with an
  internal subset, an ENTITY, an ELEMENT, an ATTLIST), no external entity handler, and hard caps on elements,
  attributes, depth and character data. No tree is built and the `subject` preview is never copied out;
* the bMessage goes through a strict line reader. A defect costs that one message (`TextsBodyError`), nothing more;
* every exception carries a FIXED text. Nothing from the input is ever put in one.
"""
import re
import xml.parsers.expat as expat

from .obex import ObexViolation, parse_tlv

MAS_UUID = bytes.fromhex("bb582b40420c11dbb0de0800200c9a66")
LISTING_TYPE = "x-bt/MAP-msg-listing"
MESSAGE_TYPE = "x-bt/message"

# MAP application parameter tags and their fixed sizes (design 2.2). 0x19 (MSETime) is text and not listed.
PARAM_SIZES = {0x01: 2, 0x02: 2, 0x0A: 1, 0x0B: 1, 0x0C: 1, 0x0D: 1, 0x0E: 1, 0x0F: 1, 0x12: 2, 0x14: 1, 0x29: 4}

MAX_LISTING_BYTES = 64 * 1024
MAX_MESSAGE_BYTES = 64 * 1024
MAX_LISTING_ELEMENTS = 256
MAX_ATTRIBUTES = 32
MAX_ATTRIBUTE_CHARS = 512
MAX_LISTING_CHARS = 4096
MAX_SENDER_CHARS = 64
MAX_LINES, MAX_LINE_CHARS = 4096, 8 * 1024
MAX_BENV_DEPTH, MAX_VCARDS, MAX_PARTS, MAX_LENGTH_DIGITS = 3, 8, 8, 6

_HANDLE = re.compile(r"[0-9A-Fa-f]{1,16}")
_DATETIME = re.compile(r"[0-9]{8}T[0-9]{6}(Z|[+-][0-9]{4})?")
_SIZE = re.compile(r"[0-9]{1,10}")
_ID = re.compile(r"message([0-9]{1,20})")
_TYPES = {"EMAIL": "email", "SMS_GSM": "sms-gsm", "SMS_CDMA": "sms-cdma", "MMS": "mms", "IM": "im"}
_TYPE_BITS = ((0x01, "email"), (0x02, "sms-gsm"), (0x04, "sms-cdma"), (0x08, "mms"), (0x10, "im"))


class TextsBodyError(Exception):
    """One message body could not be read. str() is a fixed phrase."""


class MapRecordError(Exception):
    """The phone's message service record is unusable. str() is a fixed phrase."""


# ----- requests -----

def _tlv(*entries):
    return bytes(b for tag, value in entries for b in (tag, len(value), *value))


def listing_params(count):
    """MaxListCount and ListStartOffset 0: the shape obexd sent (design 1.2)."""
    return _tlv((0x01, int(count).to_bytes(2, "big")), (0x02, b"\x00\x00"))


def message_params():
    return _tlv((0x0A, b"\x00"), (0x14, b"\x01"))                       # Attachment off, Charset UTF-8


def push_params():
    return _tlv((0x0B, b"\x00"), (0x0C, b"\x01"), (0x14, b"\x01"))     # Transparent off, Retry on, UTF-8


def check_response_params(raw):
    """Validate the application parameters of a listing or message answer. Returns [(tag, value)]."""
    return parse_tlv(raw, PARAM_SIZES)


# ----- ids -----

def message_id(handle_hex):
    """obexd's name for a message: `message<decimal of the 64-bit handle>` (design 1.2)."""
    return "message%d" % int(handle_hex, 16)


def handle_name(mid):
    """The Name header for GetMessage: the handle in lower-case hex without padding, or None for an id that is not ours."""
    m = _ID.fullmatch(mid) if isinstance(mid, str) and mid.isascii() else None
    if m is None:
        return None
    value = int(m.group(1))
    return None if value >= 1 << 64 else format(value, "x")


# ----- the listing -----

def _refuse(text):
    return ObexViolation(text)


def parse_listing(data, count):
    """The newest `count` entries of a MAP messages listing, in the Linux backend's dictionary shape. Raises
    ObexViolation (fixed text) for any hostile or malformed listing."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_LISTING_BYTES:
        raise _refuse("the listing is larger than the size limit")
    parser = expat.ParserCreate()
    parser.buffer_text = False
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    state = {"depth": 0, "elements": 0, "chars": 0, "seen": set(), "entries": []}

    def start_doctype(_name, _system, _public, has_internal_subset):
        if has_internal_subset:
            raise _refuse("the listing declares its own definitions")

    def declaration(*_args):
        raise _refuse("the listing declares its own definitions")

    def start(name, attrs):
        state["depth"] += 1
        depth = state["depth"]
        if len(attrs) > MAX_ATTRIBUTES or any(len(v) > MAX_ATTRIBUTE_CHARS for v in attrs.values()):
            raise _refuse("a listing element has too many or too long attributes")
        if depth == 1:
            if name != "MAP-msg-listing":
                raise _refuse("the listing has an unexpected root")
        elif depth == 2:
            state["elements"] += 1
            if state["elements"] > MAX_LISTING_ELEMENTS:
                raise _refuse("the listing has too many elements")
            if name == "msg":
                state["entries"].append(_entry(attrs, state["seen"]))
        else:
            raise _refuse("the listing is nested deeper than allowed")

    def end(_name):
        state["depth"] -= 1

    def chars(text):
        state["chars"] += len(text.strip())
        if state["chars"] > MAX_LISTING_CHARS:
            raise _refuse("the listing has too much text")

    parser.StartDoctypeDeclHandler = start_doctype
    parser.EntityDeclHandler = declaration
    parser.ElementDeclHandler = declaration
    parser.AttlistDeclHandler = declaration
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    bad = False
    try:
        parser.Parse(bytes(data), True)
    except expat.ExpatError:
        bad = True
    except (LookupError, ValueError, UnicodeError):     # the document names an encoding Python cannot use
        bad = True
    if bad:                                             # raised outside the handler: nothing is chained to it
        raise _refuse("the listing is not well formed")
    entries = state["entries"]
    entries.sort(key=lambda m: m["timestamp"], reverse=True)
    return entries[:max(0, int(count))]


def _entry(attrs, seen):
    handle = attrs.get("handle", "")
    if not _HANDLE.fullmatch(handle):
        raise _refuse("a listed message has no usable handle")
    value = int(handle, 16)
    if value in seen:
        raise _refuse("a message handle appears twice")
    seen.add(value)
    stamp = attrs.get("datetime", "")
    size = attrs.get("size", "")
    sender = _clean(attrs.get("sender_addressing", "")) or _clean(attrs.get("sender_name", ""))
    return {"id": message_id(handle), "timestamp": stamp if _DATETIME.fullmatch(stamp) else "", "sender": sender,
            "size": int(size) if _SIZE.fullmatch(size) else 0, "read": attrs.get("read") == "yes",
            "type": _TYPES.get(attrs.get("type", ""), "")}


def _clean(text):
    """A sender: at most 64 characters (else empty), without control characters."""
    if len(text) > MAX_SENDER_CHARS:
        return ""
    return "".join(ch for ch in text if ch >= " " and ch != "\x7f")


# ----- the bMessage -----

class BMessageInfo:
    __slots__ = ("length_mismatch", "parts")

    def __init__(self, length_mismatch, parts):
        self.length_mismatch, self.parts = length_mismatch, parts

    def __repr__(self):
        return f"BMessageInfo(length_mismatch={self.length_mismatch}, parts={self.parts})"


def _bad(reason):
    return TextsBodyError(reason)


def _lines(text):
    """(content, eol) pairs. A line ends at LF; a CR just before it belongs to the terminator."""
    out, pos = [], 0
    while pos < len(text):
        nl = text.find("\n", pos)
        if nl < 0:
            out.append((text[pos:], ""))
            break
        end = nl - 1 if nl > pos and text[nl - 1] == "\r" else nl
        out.append((text[pos:end], text[end:nl + 1]))
        pos = nl + 1
        if len(out) > MAX_LINES + 1:
            break
    return out


def parse_bmessage_ex(data):
    """(text, BMessageInfo) for a fetched bMessage (bytes or str). The text is exactly what lies between BEGIN:MSG
    and END:MSG, line ends included, as the Linux backend returns it; several parts are joined in order. Any
    structural defect raises TextsBodyError (fixed text)."""
    if isinstance(data, (bytes, bytearray)):
        if len(data) > MAX_MESSAGE_BYTES:
            raise _bad("the message is larger than the size limit")
        text = bytes(data).decode("utf-8", errors="replace")
    elif isinstance(data, str):
        if len(data) > MAX_MESSAGE_BYTES or len(data.encode("utf-8", "replace")) > MAX_MESSAGE_BYTES:
            raise _bad("the message is larger than the size limit")
        text = data
    else:
        raise _bad("the message is not text")
    lines = _lines(text)
    if len(lines) > MAX_LINES or any(len(c) > MAX_LINE_CHARS for c, _ in lines):
        raise _bad("the message has too many or too long lines")
    stack, parts, vcards, bbodies = [], [], 0, 0
    current, declared, counted = None, None, 0
    started = ended = False
    for content, eol in lines:
        if current is not None:                                  # inside BEGIN:MSG ... END:MSG
            counted += len((content + eol).encode("utf-8", "replace"))
            if content == "END:MSG":
                # the last line's own terminator belongs to END:MSG, not to the text
                parts.append("".join(c + e for c, e in current[:-1]) + (current[-1][0] if current else ""))
                current = None
            else:
                current.append((content, eol))
            continue
        if ended:
            if content != "":
                raise _bad("the message has data after its end")
            continue
        if not started:
            if content != "BEGIN:BMSG":
                raise _bad("the message does not start as a message")
            started = True
            stack.append("BMSG")
            continue
        top = stack[-1]
        if top == "VCARD":
            if content == "END:VCARD":
                stack.pop()
            elif content.startswith("BEGIN:"):
                raise _bad("the message nests a card inside a card")
            continue
        if content == "BEGIN:VCARD":
            vcards += 1
            if vcards > MAX_VCARDS:
                raise _bad("the message has too many cards")
            stack.append("VCARD")
        elif content == "BEGIN:BENV":
            if top not in ("BMSG", "BENV") or stack.count("BENV") >= MAX_BENV_DEPTH:
                raise _bad("the message is nested wrongly or too deeply")
            stack.append("BENV")
        elif content == "BEGIN:BBODY":
            bbodies += 1
            if top != "BENV" or bbodies > 1:
                raise _bad("the message body is placed wrongly")
            stack.append("BBODY")
        elif content == "BEGIN:MSG":
            if top != "BBODY" or len(parts) >= MAX_PARTS:
                raise _bad("the message text is placed wrongly or in too many parts")
            current = []
            counted += len((content + eol).encode("utf-8", "replace"))
        elif content in ("END:BBODY", "END:BENV", "END:BMSG"):
            if top != content[4:]:
                raise _bad("the message closes a section it did not open")
            stack.pop()
            ended = content == "END:BMSG"
        elif content.startswith(("BEGIN:", "END:")):
            raise _bad("the message has an unknown section")
        else:
            key, sep, value = content.partition(":")
            if not sep:
                raise _bad("the message has a line that is not a property")
            if top == "BBODY":
                key, value = key.strip().upper(), value.strip()
                if key == "LENGTH":
                    if not re.fullmatch(r"[0-9]{1,%d}" % MAX_LENGTH_DIGITS, value):
                        raise _bad("the message length is not a plain number")
                    declared = int(value)
                elif key == "ENCODING" and value.upper() not in ("", "8BIT"):
                    raise _bad("the message uses an encoding that was not asked for")
                elif key == "CHARSET" and value.upper() not in ("", "UTF-8"):
                    raise _bad("the message uses a character set that was not asked for")
    if not ended or stack or current is not None:
        raise _bad("the message is cut short")
    if not parts:
        raise _bad("the message has no text")
    return "".join(parts), BMessageInfo(declared is not None and declared != counted, len(parts))


def parse_bmessage(data):
    return parse_bmessage_ex(data)[0]


# ----- the service record -----

def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def select_record(records):
    """The Message Access record to use, from plain values: a list of 1 to 4 dicts with channel, psm, instance, types,
    version and features. Raises MapRecordError (fixed text)."""
    if not isinstance(records, (list, tuple)) or not 1 <= len(records) <= 4:
        raise MapRecordError("the phone offers no usable message service (wrong number of records)")
    for r in records:
        if (not isinstance(r, dict) or not _int(r.get("types")) or r.get("channel") is not None and not _int(r["channel"])
                or r.get("psm") is not None and not _int(r["psm"])):
            raise MapRecordError("the phone's message service record is malformed")
    sms = [r for r in records if r["types"] & 0x02]
    if not sms:
        raise MapRecordError("the phone's message service does not carry texts")
    usable = [r for r in sms if r.get("channel") is not None and 1 <= r["channel"] <= 30]
    if not usable:
        raise MapRecordError("the phone's message service has no RFCOMM channel (OBEX over L2CAP is not built)")
    r = usable[0]
    psm, version = r.get("psm"), r.get("version")
    return {"channel": r["channel"], "psm_offered": psm is not None and (psm & 0x0101) == 0x0001,
            "version": f"{version >> 8}.{version & 0xff}" if _int(version) and 0 <= version <= 0xFFFF else "",
            "features": r.get("features") if _int(r.get("features")) else None,
            "instance": r.get("instance") if _int(r.get("instance")) else 0,
            "types": [name for bit, name in _TYPE_BITS if r["types"] & bit]}
