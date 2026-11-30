"""A scriptable iPhone message server (the Message Access Server, MAS) for the texts tests. Test-only.

It sits on `fakephone.PhoneRig`'s phone device next to the hands-free audio gateway:

* publishes a MAS service record (RFCOMM channel, instance, message types, version, optional features and PSM);
* accepts the Mac's RFCOMM channel in BOTH multiplexer roles. Bumble's own acceptor drops every odd DLCI, which is
  the direction bit of a responder, so this class replaces `Multiplexer.on_mcc_pn` for its own channel on its own
  device (test-only; the vendored tree is not touched). It is STRICT: a DLCI whose direction bit does not match the
  other side's role is answered with DM, as a direction-correct phone would. So the stock `open_dlc` is refused
  when the phone started the multiplexer. That strictness is our reading of RFCOMM (spec 5.4, and the Linux
  kernel's `__session_dir`/`__dlci`); only the real phone can show that iOS reads it the same way;
* speaks the OBEX server side of Connect, SetPath, Get (listing and message), Put and Disconnect, with a message
  store (555-01xx numbers only) and a record of every request it saw (`requests`: kind and folder or handle only);
* has hostile switches. `override[kind]` is a callable `(fake, ctx) -> list of byte strings or None` that replaces
  one reply; `delay[kind]` and `silent[kind]` slow or mute it; `mute_pn`, `refuse_dlc`, `listing_override`,
  `bmessage_override`, `bad_length`, `flood()` and `drop_acl()` cover the rest.

Request kinds: connect, setpath, listing, message, get_cont, put (non-final), put_final, disconnect, abort.
"""
import asyncio
import urllib.parse
from unittest import mock
from xml.sax.saxutils import quoteattr

import fakephone as F  # noqa: F401  (puts the probe and the vendored Bumble on sys.path)

from bumble import core, rfcomm, sdp

MAS_UUID = bytes.fromhex("bb582b40420c11dbb0de0800200c9a66")
CID = 0x01020304

CONTINUE, SUCCESS = 0x90, 0xA0
BAD_REQUEST, FORBIDDEN, NOT_FOUND = 0xC0, 0xC3, 0xC4


def mas_record(handle, channel, *, instance=0, types=0x02, version=0x0102, features=None, psm=None):
    attrs = [
        sdp.ServiceAttribute(sdp.SDP_SERVICE_RECORD_HANDLE_ATTRIBUTE_ID, sdp.DataElement.unsigned_integer_32(handle)),
        sdp.ServiceAttribute(sdp.SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID,
                             sdp.DataElement.sequence([sdp.DataElement.uuid(core.BT_MESSAGE_ACCESS_SERVER_SERVICE)])),
        sdp.ServiceAttribute(sdp.SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID, sdp.DataElement.sequence([
            sdp.DataElement.sequence([sdp.DataElement.uuid(core.BT_MESSAGE_ACCESS_PROFILE_SERVICE),
                                      sdp.DataElement.unsigned_integer_16(version)])])),
        sdp.ServiceAttribute(0x0315, sdp.DataElement.unsigned_integer_8(instance)),
        sdp.ServiceAttribute(0x0316, sdp.DataElement.unsigned_integer_8(types)),
    ]
    protocols = [sdp.DataElement.sequence([sdp.DataElement.uuid(core.BT_L2CAP_PROTOCOL_ID)])]
    if channel is not None:
        protocols.append(sdp.DataElement.sequence([sdp.DataElement.uuid(core.BT_RFCOMM_PROTOCOL_ID),
                                                   sdp.DataElement.unsigned_integer_8(channel)]))
    protocols.append(sdp.DataElement.sequence([sdp.DataElement.uuid(core.BT_OBEX_PROTOCOL_ID)]))
    attrs.append(sdp.ServiceAttribute(sdp.SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID, sdp.DataElement.sequence(protocols)))
    if features is not None:
        attrs.append(sdp.ServiceAttribute(0x0317, sdp.DataElement.unsigned_integer_32(features)))
    if psm is not None:
        attrs.append(sdp.ServiceAttribute(0x0200, sdp.DataElement.unsigned_integer_16(psm)))
    return attrs


def packet(code, headers=b"", extra=b""):
    body = extra + headers
    return bytes([code]) + (3 + len(body)).to_bytes(2, "big") + body


def hdr(hid, value):
    if hid >> 6 == 1:
        return bytes([hid]) + (3 + len(value)).to_bytes(2, "big") + value
    if hid >> 6 == 3:
        return bytes([hid]) + value.to_bytes(4, "big")
    raise ValueError(hid)


class Request:
    """One parsed request: kind, headers (id -> value) and the raw fixed bytes."""

    def __init__(self, opcode, body):
        self.opcode, self.extra, self.headers, self.body = opcode, b"", {}, b""
        if opcode == 0x80:
            self.extra, body = body[:4], body[4:]
        elif opcode == 0x85:
            self.extra, body = body[:2], body[2:]
        pos = 0
        while pos < len(body):
            hid, kind = body[pos], body[pos] >> 6
            if kind in (0, 1):
                length = int.from_bytes(body[pos + 1:pos + 3], "big")
                value = body[pos + 3:pos + length]
                if kind == 0:
                    value = value[:-2].decode("utf-16-be") if value else ""
                pos += length
            elif kind == 2:
                value, pos = body[pos + 1], pos + 2
            else:
                value, pos = int.from_bytes(body[pos + 1:pos + 5], "big"), pos + 5
            self.headers[hid] = value
            if hid in (0x48, 0x49):
                self.body += value
        self.first = 0x01 in self.headers or 0x42 in self.headers
        self.type = self.headers.get(0x42, b"").rstrip(b"\x00").decode("ascii", "replace")
        self.name = self.headers.get(0x01)


class FakeMas:
    def __init__(self, rig, *, channel_record=True, types=0x02, version=0x0102, features=None, psm=None, instance=0,
                 chunk=1500, listing_params=True, strict_direction=True):
        self.rig = rig
        self.record_kw = dict(types=types, version=version, features=features, psm=psm, instance=instance)
        self.channel_record = channel_record
        self.chunk, self.listing_params, self.strict_direction = chunk, listing_params, strict_direction
        self.folders = {"inbox": {}, "sent": {}, "outbox": {}, "deleted": {}}
        self.requests = []             # (kind, detail): detail is a folder or a handle, never a body
        self.sent = []                 # complete bMessages (bytes) pushed to the outbox
        self.override, self.delay, self.silent = {}, {}, {}
        self.mute_pn = self.refuse_dlc = False
        self.listing_override = self.bmessage_override = None
        self.bad_length = False
        self.ignore_count = False
        self.peer_max = 0x1000
        self.pn_seen = []              # (dlci, our_role_name) of every PN command for our channel
        self.dlc = None
        self.dlc_opens = self.disc_seen = self.aborts = self.bad_cid = 0
        self.connected = False
        self.connect_params = None
        self.path = []
        self._rx = bytearray()
        self._pending = None           # [bytes, position, kind]
        self._put = bytearray()
        self.channel = None
        self.server = None
        self._patch = None

    # ----- the store -----

    def add_message(self, handle, sender, text, datetime="20261121T101500", read=False, type_="SMS_GSM", folder="inbox"):
        self.folders[folder][handle] = {"sender": sender, "text": text, "datetime": datetime, "read": read, "type": type_}

    def listing_xml(self, folder, count):
        rows = sorted(self.folders[folder].items(), key=lambda kv: kv[1]["datetime"], reverse=True)
        if not self.ignore_count:
            rows = rows[:count]
        parts = ['<?xml version="1.0"?><MAP-msg-listing version="1.0">']
        for handle, m in rows:
            parts.append("<msg handle=%s subject=%s datetime=%s sender_name=%s sender_addressing=%s recipient_name=\"\" "
                         "recipient_addressing=\"\" type=%s size=%s text=\"yes\" reception_status=\"complete\" "
                         "attachment_size=\"0\" priority=\"no\" read=%s sent=\"no\" protected=\"no\"/>" % (
                             quoteattr(format(handle, "016X")), quoteattr(m["text"][:20]), quoteattr(m["datetime"]),
                             quoteattr(""), quoteattr(m["sender"]), quoteattr(m["type"]),
                             quoteattr(str(len(m["text"].encode()))), quoteattr("yes" if m["read"] else "no")))
        parts.append("</MAP-msg-listing>")
        return "".join(parts).encode()

    def bmessage(self, m, eol="\r\n"):
        body = f"BEGIN:MSG{eol}{m['text']}{eol}END:MSG{eol}"
        length = 7 if self.bad_length else len(body.encode())
        return (f"BEGIN:BMSG{eol}VERSION:1.0{eol}STATUS:{'READ' if m['read'] else 'UNREAD'}{eol}TYPE:{m['type']}{eol}"
                f"FOLDER:telecom/msg/inbox{eol}BEGIN:VCARD{eol}VERSION:2.1{eol}N:{eol}TEL:{m['sender']}{eol}END:VCARD{eol}"
                f"BEGIN:BENV{eol}BEGIN:VCARD{eol}VERSION:2.1{eol}N:{eol}TEL:+12065550100{eol}END:VCARD{eol}"
                f"BEGIN:BBODY{eol}CHARSET:UTF-8{eol}LENGTH:{length}{eol}{body}END:BBODY{eol}END:BENV{eol}END:BMSG{eol}"
                ).encode()

    # ----- install -----

    def install(self):
        phone = self.rig.phone
        self.server = phone.l2cap_channel_manager.servers[rfcomm.RFCOMM_PSM].handler.__self__
        self.channel = self.server.listen(self._on_dlc)
        records = dict(phone.sdp_service_records)
        records[0x00010002] = mas_record(0x00010002, self.channel if self.channel_record else None, **self.record_kw)
        phone.sdp_service_records = records
        real, fake = rfcomm.Multiplexer.on_mcc_pn, self

        def patched(mux, c_r, pn):
            device = getattr(getattr(mux.l2cap_channel, "connection", None), "device", None)
            if not c_r or device is not fake.rig.phone or (pn.dlci >> 1) != fake.channel:
                return real(mux, c_r, pn)
            fake._on_pn(mux, pn)

        self._patch = mock.patch.object(rfcomm.Multiplexer, "on_mcc_pn", patched)
        self._patch.start()
        return self

    def stop(self):
        if self._patch is not None:
            self._patch.stop()
            self._patch = None

    def _on_pn(self, mux, pn):
        role = mux.role
        self.pn_seen.append((pn.dlci, role.name))
        if self.mute_pn:
            return
        wanted = 1 if role == rfcomm.Multiplexer.Role.INITIATOR else 0     # the other side's direction bit
        if (self.strict_direction and (pn.dlci & 1) != wanted) or self.refuse_dlc:
            mux.send_frame(rfcomm.RFCOMM_Frame.dm(c_r=1, dlci=pn.dlci))
            return
        max_frame, credits = self.server.dlc_configs[self.channel]
        dlc = rfcomm.DLC(mux, dlci=pn.dlci, tx_max_frame_size=pn.max_frame_size, tx_initial_credits=pn.initial_credits,
                         rx_max_frame_size=max_frame, rx_initial_credits=credits)
        mux.dlcs[pn.dlci] = dlc
        dlc.on(dlc.EVENT_OPEN, lambda: self._on_dlc(dlc))
        dlc.accept()

    def _on_dlc(self, dlc):
        self.dlc = dlc
        self.dlc_opens += 1
        self.connected, self.path, self._pending, self._rx, self._put = False, [], None, bytearray(), bytearray()
        original = dlc.on_disc_frame

        def on_disc(frame):
            self.disc_seen += 1
            original(frame)
        dlc.on_disc_frame = on_disc
        dlc.sink = self._on_data

    # ----- hostile helpers -----

    def flood(self, n):
        self.dlc.write(b"\x00" * n)

    def drop_acl(self):
        return asyncio.ensure_future(self.rig.drop_link())

    def close_from_phone(self):
        """The phone closes the message channel on its side (RFCOMM DISC)."""
        return asyncio.ensure_future(self.dlc.disconnect())

    # ----- the OBEX server -----

    def _on_data(self, data):
        self._rx += data
        while len(self._rx) >= 3:
            length = int.from_bytes(self._rx[1:3], "big")
            if len(self._rx) < length:
                return
            opcode, body = self._rx[0], bytes(self._rx[3:length])
            del self._rx[:length]
            asyncio.ensure_future(self._respond(opcode, body))

    async def _respond(self, opcode, body):
        request = Request(opcode, body)
        kind = self._kind(request)
        delay = self.delay.get(kind, 0)
        if delay:
            await asyncio.sleep(delay)
        if self.silent.get(kind, 0) > 0:
            self.silent[kind] -= 1
            self.requests.append((kind, "silent"))
            return
        override = self.override.get(kind)
        chunks = override(self, request) if override else None
        if chunks is None:
            chunks = self._reply(kind, request)
        for chunk in chunks:
            if self.dlc is None or self.dlc.state != rfcomm.DLC.State.CONNECTED:
                return
            self.dlc.write(chunk)

    def _kind(self, r):
        if r.opcode == 0x80:
            return "connect"
        if r.opcode == 0x81:
            return "disconnect"
        if r.opcode == 0xFF:
            return "abort"
        if r.opcode == 0x85:
            return "setpath"
        if r.opcode == 0x02:
            return "put"
        if r.opcode == 0x82:
            return "put_final"
        if r.opcode == 0x83:
            if r.type == "x-bt/MAP-msg-listing":
                return "listing"
            if r.type == "x-bt/message":
                return "message"
            return "get_cont"
        return "unknown"

    def _reply(self, kind, r):
        detail = r.name if kind in ("listing", "setpath") else ""
        if kind == "message" and r.name:
            detail = r.name
        self.requests.append((kind, detail or ""))
        if kind == "connect":
            if r.headers.get(0x46) != MAS_UUID:
                return [packet(NOT_FOUND)]
            self.connected = True
            self.connect_params = r.headers.get(0x4C)
            return [packet(SUCCESS, hdr(0xCB, CID) + hdr(0x4A, MAS_UUID),
                           b"\x10\x00" + self.peer_max.to_bytes(2, "big"))]
        if not self.connected:
            return [packet(BAD_REQUEST)]
        if r.headers.get(0xCB) != CID:
            self.bad_cid += 1
            return [packet(BAD_REQUEST)]
        if kind == "disconnect":
            self.connected = False
            return [packet(SUCCESS)]
        if kind == "abort":
            self.aborts += 1
            self._pending, self._put = None, bytearray()
            return [packet(SUCCESS)]
        if kind == "setpath":
            return [self._setpath(r)]
        if kind == "listing":
            if r.name not in self.folders or self.path != ["telecom", "msg"]:
                return [packet(NOT_FOUND)]
            params = r.headers.get(0x4C, b"")
            count = int.from_bytes(params[2:4], "big") if params[:1] == b"\x01" else 20
            data = self.listing_override if self.listing_override is not None else self.listing_xml(r.name, count)
            return self._begin_get(data, listing=True)
        if kind == "message":
            try:
                handle = int(r.name, 16)
            except (TypeError, ValueError):
                return [packet(BAD_REQUEST)]
            for rows in self.folders.values():
                if handle in rows:
                    data = self.bmessage_override if self.bmessage_override is not None else self.bmessage(rows[handle])
                    return self._begin_get(data)
            return [packet(NOT_FOUND)]
        if kind == "get_cont":
            return self._next_chunk()
        if kind in ("put", "put_final"):
            if r.first and (r.type != "x-bt/message" or r.name != "outbox"):
                return [packet(BAD_REQUEST)]
            self._put += r.body
            if kind == "put":
                return [packet(CONTINUE)]
            self.sent.append(bytes(self._put))
            self._put = bytearray()
            return [packet(SUCCESS)]
        return [packet(BAD_REQUEST)]

    def _setpath(self, r):
        flags = r.extra[:1]
        if r.name == "":
            self.path = []
            return packet(SUCCESS)
        want = ["telecom", "msg"]
        if r.name == (want[len(self.path)] if len(self.path) < 2 else None) and flags == b"\x02":
            self.path.append(r.name)
            return packet(SUCCESS)
        return packet(NOT_FOUND)

    def _begin_get(self, data, listing=False):
        self._pending = [bytes(data), 0, listing]
        return self._next_chunk()

    def _next_chunk(self):
        if self._pending is None:
            return [packet(BAD_REQUEST)]
        data, pos, listing = self._pending
        room = max(1, min(self.chunk, self.peer_max_for_client() - 16))
        piece = data[pos:pos + room]
        extra_headers = b""
        if pos == 0 and listing and self.listing_params:
            extra_headers = hdr(0x4C, bytes([0x0D, 1, 0, 0x12, 2]) + min(len(data), 65535).to_bytes(2, "big"))
        self._pending[1] = pos + len(piece)
        if self._pending[1] >= len(data):
            self._pending = None
            return [packet(SUCCESS, extra_headers + hdr(0x49, piece))]
        return [packet(CONTINUE, extra_headers + hdr(0x48, piece))]

    def peer_max_for_client(self):
        return 0x1000
