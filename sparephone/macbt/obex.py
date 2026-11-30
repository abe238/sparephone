"""A small OBEX client for the phone's message service (texts on the Mac backend, design section 2).

Pure: no Bumble, no sockets, no logging. The client runs over two async callables, `send(bytes)` and
`receive() -> bytes`, one request at a time (no SRM, no session, no authentication, no L2CAP mode).

The phone is hostile input. Every length, count and depth below is checked before it is used, and every
error carries a FIXED text: nothing the phone sent (a header value, a body, a number) is ever put into an
exception, a repr or a log line. A violation (`ObexViolation`) is the phone breaking the protocol or our
limits; a timeout or a closed channel is not.

Limits (design 3.1): our advertised packet length 4096; peer maximum 255 to 65535; 16 headers per packet;
Unicode headers 512 bytes or less; 32 application parameters; 32 Get continuations; object size capped by the caller.
"""
import asyncio

MAX_PACKET = 4096                     # what we advertise and the largest packet we accept
MIN_PEER_PACKET, MAX_PEER_PACKET = 255, 65535
MAX_HEADERS = 16
MAX_UNICODE_BYTES = 512
MAX_TLV_ENTRIES = 32
MAX_GET_PACKETS = 32                  # continuation answers per Get
MAX_FINAL_CONTINUES = 4               # Continue answers to a Put's final packet that we will answer with an empty final packet

OP_CONNECT, OP_DISCONNECT, OP_PUT, OP_PUT_FINAL = 0x80, 0x81, 0x02, 0x82
OP_GET_FINAL, OP_SETPATH, OP_ABORT = 0x83, 0x85, 0xFF
CODE_CONTINUE, CODE_SUCCESS = 0x90, 0xA0

H_NAME, H_TYPE, H_LENGTH, H_TARGET, H_WHO = 0x01, 0x42, 0xC3, 0x46, 0x4A
H_CONNECTION_ID, H_APP_PARAMS, H_BODY, H_END_OF_BODY = 0xCB, 0x4C, 0x48, 0x49

TAG_FEATURES = 0x29


class ObexError(Exception):
    """Base. str() is always fixed text."""


class ObexViolation(ObexError):
    """The phone broke the protocol or one of our limits. `reason` is a fixed phrase from this module."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class ObexRefused(ObexError):
    """The phone answered with a refusal code. `packets_sent` is how many request packets of a Put had left."""

    def __init__(self, code, packets_sent=0):
        super().__init__(f"the phone refused the request (OBEX code 0x{code:02x})")
        self.code, self.packets_sent = code, packets_sent


class ObexTimeout(ObexError):
    def __init__(self):
        super().__init__("the phone did not answer in time")


class ObexClosed(ObexError):
    def __init__(self):
        super().__init__("the message channel closed")


class Header:
    """One OBEX header. The repr never shows the value."""
    __slots__ = ("id", "value")

    def __init__(self, hid, value):
        self.id, self.value = hid, value

    def __repr__(self):
        size = len(self.value) if isinstance(self.value, (bytes, str)) else 0
        return f"Header(0x{self.id:02x}, {type(self.value).__name__}, size {size})"

    __str__ = __repr__


def encode_header(hid, value):
    kind = hid >> 6
    if kind == 0:                                       # Unicode text, 2-byte length, UTF-16BE, NUL ended
        payload = b"" if value == "" else value.encode("utf-16-be") + b"\x00\x00"
        return bytes([hid]) + (3 + len(payload)).to_bytes(2, "big") + payload
    if kind == 1:                                       # byte sequence
        return bytes([hid]) + (3 + len(value)).to_bytes(2, "big") + bytes(value)
    if kind == 2:
        return bytes([hid, value])
    return bytes([hid]) + value.to_bytes(4, "big")


def parse_headers(data, limit=MAX_HEADERS):
    """All headers of `data`, which must be consumed exactly."""
    out, pos, end = [], 0, len(data)
    while pos < end:
        if len(out) >= limit:
            raise ObexViolation("the phone sent too many headers")
        hid, kind = data[pos], data[pos] >> 6
        if kind in (0, 1):
            if pos + 3 > end:
                raise ObexViolation("the phone sent a truncated header")
            length = int.from_bytes(data[pos + 1:pos + 3], "big")
            if length < 3 or pos + length > end:
                raise ObexViolation("the phone sent a header with a bad length")
            payload = bytes(data[pos + 3:pos + length])
            if kind == 0:
                payload = _unicode(payload)
            out.append(Header(hid, payload))
            pos += length
        elif kind == 2:
            if pos + 2 > end:
                raise ObexViolation("the phone sent a truncated header")
            out.append(Header(hid, data[pos + 1]))
            pos += 2
        else:
            if pos + 5 > end:
                raise ObexViolation("the phone sent a truncated header")
            out.append(Header(hid, int.from_bytes(data[pos + 1:pos + 5], "big")))
            pos += 5
    return out


def _unicode(payload):
    if payload == b"":
        return ""
    if len(payload) % 2 or len(payload) > MAX_UNICODE_BYTES or payload[-2:] != b"\x00\x00":
        raise ObexViolation("the phone sent a malformed text header")
    try:
        return payload[:-2].decode("utf-16-be")
    except UnicodeDecodeError:
        raise ObexViolation("the phone sent a malformed text header") from None


def encode_tlv(entries):
    return b"".join(bytes([tag, len(value)]) + bytes(value) for tag, value in entries)


def parse_tlv(data, sizes):
    """Application parameters: (tag, length, value). A tag in `sizes` must have exactly that length; other tags are
    skipped by their own length. At most 32 entries."""
    out, pos = [], 0
    while pos < len(data):
        if len(out) >= MAX_TLV_ENTRIES:
            raise ObexViolation("the phone sent too many parameters")
        if pos + 2 > len(data):
            raise ObexViolation("the phone sent a truncated parameter")
        tag, length = data[pos], data[pos + 1]
        if pos + 2 + length > len(data):
            raise ObexViolation("the phone sent a truncated parameter")
        if tag in sizes and sizes[tag] != length:
            raise ObexViolation("the phone sent a parameter with the wrong size")
        out.append((tag, bytes(data[pos + 2:pos + 2 + length])))
        pos += 2 + length
    return out


def encode_packet(opcode, headers=b"", extra=b""):
    body = extra + headers
    return bytes([opcode]) + (3 + len(body)).to_bytes(2, "big") + body


class PacketReader:
    """Reassembles packets from stream chunks. The length field is judged as soon as its three bytes are in."""

    def __init__(self, max_packet=MAX_PACKET):
        self.max_packet = max_packet
        self._buf = bytearray()

    def feed(self, data):
        if len(self._buf) + len(data) > 2 * self.max_packet:
            raise ObexViolation("the phone sent more data than one packet allows")
        self._buf += data

    def pending(self):
        return len(self._buf)

    def next(self):
        """(code, rest) for one whole packet, or None when more bytes are needed."""
        if len(self._buf) < 3:
            return None
        length = int.from_bytes(self._buf[1:3], "big")
        if length < 3 or length > self.max_packet:
            raise ObexViolation("the phone sent a packet with a bad length")
        if len(self._buf) < length:
            return None
        code, rest = self._buf[0], bytes(self._buf[3:length])
        del self._buf[:length]
        return code, rest


class Response:
    __slots__ = ("code", "extra", "headers")

    def __init__(self, code, extra, headers):
        self.code, self.extra, self.headers = code, extra, headers

    def __repr__(self):
        return f"Response(0x{self.code:02x}, {len(self.headers)} headers)"

    def first(self, hid):
        for h in self.headers:
            if h.id == hid:
                return h.value
        return None


def parse_response(code, body, connect=False):
    if not code & 0x80:
        raise ObexViolation("the phone answered without the final bit")
    extra = b""
    if connect and code == CODE_SUCCESS:
        if len(body) < 4:
            raise ObexViolation("the phone sent a short connect answer")
        extra, body = body[:4], body[4:]
    elif connect:
        extra, body = b"", (body[4:] if len(body) >= 4 else b"")      # a refusal may omit the fixed fields
    return Response(code, extra, parse_headers(body))


class GetResult:
    __slots__ = ("body", "app_params")

    def __init__(self, body, app_params):
        self.body, self.app_params = body, app_params

    def __repr__(self):
        return f"GetResult({len(self.body)} bytes)"


class ObexClient:
    """One OBEX connection. `gate` (a callable) runs before every request is written and may raise to stop an
    abandoned operation. `before_first_put_byte` runs once, right before the first byte of a Put leaves."""

    def __init__(self, send, receive, *, packet_timeout=5.0, abort_wait=2.0, max_packet=MAX_PACKET):
        self._send, self._receive = send, receive
        self.packet_timeout, self.abort_wait, self.max_packet = packet_timeout, abort_wait, max_packet
        self._reader = PacketReader(max_packet)
        self.connection_id = None
        self.send_max = 255
        self.gate = None
        self.before_first_put_byte = None
        self.put_facts = None        # numbers about the last Put (never content): see put()
        self.in_flight = False       # a request has left and its operation has not ended cleanly (answered or refused)

    # ----- plumbing -----

    def _gate(self):
        if self.gate is not None:
            self.gate()

    def _cid(self):
        return b"" if self.connection_id is None else encode_header(H_CONNECTION_ID, self.connection_id)

    async def _response(self, connect=False, timeout=None):
        loop = asyncio.get_running_loop()
        end = loop.time() + (self.packet_timeout if timeout is None else timeout)
        while True:
            got = self._reader.next()
            if got is not None:
                break
            remaining = end - loop.time()
            if remaining <= 0:
                raise ObexTimeout()
            try:
                chunk = await asyncio.wait_for(self._receive(), remaining)
            except asyncio.TimeoutError:
                raise ObexTimeout() from None
            self._reader.feed(chunk)
        if self._reader.pending():
            raise ObexViolation("the phone sent data nobody asked for")
        response = parse_response(got[0], got[1], connect=connect)
        cid = response.first(H_CONNECTION_ID)
        if cid is not None and self.connection_id is not None and cid != self.connection_id:
            raise ObexViolation("the phone answered with another connection id")
        return response

    async def _request(self, packet, connect=False, gated=True, timeout=None):
        if gated:
            self._gate()
        if self._reader.pending():
            raise ObexViolation("the phone sent data nobody asked for")
        if len(packet) > max(self.send_max, MIN_PEER_PACKET):
            raise ObexViolation("a request does not fit the phone's packet length")
        self.in_flight = True
        await self._send(packet)
        return await self._response(connect, timeout)

    async def _abort_then(self, violation):
        try:
            await self.abort()
        except Exception:
            pass
        raise violation

    # ----- operations -----

    async def connect(self, target, features=None):
        headers = encode_header(H_TARGET, target)
        if features is not None:
            headers += encode_header(H_APP_PARAMS, encode_tlv([(TAG_FEATURES, features.to_bytes(4, "big"))]))
        packet = encode_packet(OP_CONNECT, headers, b"\x10\x00" + self.max_packet.to_bytes(2, "big"))
        response = await self._request(packet, connect=True)
        if response.code != CODE_SUCCESS:
            self.in_flight = False
            raise ObexRefused(response.code)
        peer_max = int.from_bytes(response.extra[2:4], "big")
        if peer_max < MIN_PEER_PACKET or peer_max > MAX_PEER_PACKET:
            raise ObexViolation("the phone announced an impossible packet length")
        cid = response.first(H_CONNECTION_ID)
        if not isinstance(cid, int):
            raise ObexViolation("the phone gave no connection id")
        who = response.first(H_WHO)
        if who is not None and who != target:
            raise ObexViolation("the phone answered as another service")
        self.connection_id, self.send_max = cid, min(peer_max, self.max_packet)
        self.in_flight = False

    async def set_path(self, name):
        """An empty name goes to the root. Flag 0x02: never create a folder."""
        packet = encode_packet(OP_SETPATH, self._cid() + encode_header(H_NAME, name), b"\x02\x00")
        response = await self._request(packet)
        self.in_flight = False
        if response.code != CODE_SUCCESS:
            raise ObexRefused(response.code)

    async def get(self, type_, name, app_params, max_object, max_packets=MAX_GET_PACKETS):
        headers = self._cid()
        if name is not None:
            headers += encode_header(H_NAME, name)
        headers += encode_header(H_TYPE, type_.encode("ascii") + b"\x00")
        if app_params:
            headers += encode_header(H_APP_PARAMS, app_params)
        response = await self._request(encode_packet(OP_GET_FINAL, headers))
        body, params, continuations = bytearray(), b"", 0
        while True:
            if response.code not in (CODE_CONTINUE, CODE_SUCCESS):
                self.in_flight = False
                raise ObexRefused(response.code)
            for h in response.headers:
                if h.id in (H_BODY, H_END_OF_BODY):
                    body += h.value
                    if len(body) > max_object:
                        await self._abort_then(ObexViolation("the phone sent more than the size limit"))
                elif h.id == H_LENGTH and h.value > max_object:
                    await self._abort_then(ObexViolation("the phone announced more than the size limit"))
                elif h.id == H_APP_PARAMS and len(params) + len(h.value) <= 256:
                    params += h.value
            if response.code == CODE_SUCCESS:
                self.in_flight = False
                return GetResult(bytes(body), params)
            continuations += 1
            if continuations > max_packets:
                await self._abort_then(ObexViolation("the phone kept the answer going for too long"))
            response = await self._request(encode_packet(OP_GET_FINAL, self._cid()))

    async def put(self, type_, name, app_params, data):
        """Returns the final code (always Success; anything else raises). Calls `before_first_put_byte` once."""
        first = self._cid() + encode_header(H_NAME, name) + encode_header(H_TYPE, type_.encode("ascii") + b"\x00")
        if app_params:
            first += encode_header(H_APP_PARAMS, app_params)
        later = self._cid()
        room_first = self.send_max - 3 - len(first) - 3
        room_later = self.send_max - 3 - len(later) - 3
        if room_first <= 0 or room_later <= 0:
            raise ObexViolation("a request does not fit the phone's packet length")
        chunks, pos, room = [], 0, room_first
        while True:
            chunks.append(bytes(data[pos:pos + room]))
            pos += room
            room = room_later
            if pos >= len(data):
                break
        self._gate()
        facts = self.put_facts = {"packets": 0, "bytes": 0, "final_code": None, "handle_returned": False,
                                  "continues_after_final": 0}
        for index, chunk in enumerate(chunks):
            last = index == len(chunks) - 1
            headers = (first if index == 0 else later) + encode_header(H_END_OF_BODY if last else H_BODY, chunk)
            packet = encode_packet(OP_PUT_FINAL if last else OP_PUT, headers)
            if index == 0:
                if self.before_first_put_byte is not None:
                    self.before_first_put_byte()
                facts["packets"], facts["bytes"] = 1, len(chunk)
                response = await self._request(packet, gated=False)
            else:
                facts["packets"] += 1
                facts["bytes"] += len(chunk)
                response = await self._request(packet)
            if last:
                # Some phones answer the final packet with Continue and finish on an empty final packet. Allow a few
                # such rounds (the body is whole by now); a phone that keeps asking is a violation.
                while response.code == CODE_CONTINUE:
                    if facts["continues_after_final"] >= MAX_FINAL_CONTINUES:
                        raise ObexViolation("the phone asked for more after the last packet")
                    facts["continues_after_final"] += 1
                    facts["packets"] += 1
                    response = await self._request(encode_packet(OP_PUT_FINAL, self._cid() + encode_header(H_END_OF_BODY, b"")))
                facts["final_code"] = response.code
                # A Name header on the answer is the new message's handle; an empty one is none. Only its presence is kept.
                facts["handle_returned"] = bool(response.first(H_NAME))
                if response.code != CODE_SUCCESS:
                    self.in_flight = False
                    raise ObexRefused(response.code, packets_sent=facts["packets"])
                self.in_flight = False
                return response.code
            if response.code == CODE_SUCCESS:
                raise ObexViolation("the phone finished before the last packet")
            if response.code != CODE_CONTINUE:
                self.in_flight = False
                raise ObexRefused(response.code, packets_sent=index + 1)

    async def abort(self):
        """Best effort: send Abort, wait a moment for any answer. Never raises."""
        try:
            await self._send(encode_packet(OP_ABORT, self._cid()))
            await self._response(timeout=self.abort_wait)
        except Exception:
            pass

    async def disconnect(self):
        """Best effort. Never raises."""
        try:
            await self._send(encode_packet(OP_DISCONNECT, self._cid()))
            await self._response(timeout=self.abort_wait)
        except Exception:
            pass
