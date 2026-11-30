"""sparephone.macbt.obex: the OBEX codec and the client state machine (texts on the Mac, work package 1).

Pure: no Bumble, no I/O. The client runs over two async callables, so a scripted peer is a list of byte strings.
Every byte string here is hand-written from the OBEX layout (opcode, 2-byte length, headers), not produced by
the code under test. Nothing here is a real number or address.
"""
import asyncio
import logging
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import obex  # noqa: E402

MAS = bytes.fromhex("bb582b40420c11dbb0de0800200c9a66")
CID = bytes.fromhex("cb00000001")          # Connection ID header, value 1
SECRET = "hunter2-marker-4815162342"      # stands for a body or a number; must never reach a log or a message


def hexb(text):
    return bytes.fromhex(text.replace(" ", ""))


def connect_ok(maxlen=0x1000, who=MAS, conn=1):
    headers = b""
    if conn is not None:
        headers += b"\xcb" + conn.to_bytes(4, "big")
    if who is not None:
        headers += b"\x4a\x00\x13" + who
    body = b"\x10\x00" + maxlen.to_bytes(2, "big") + headers
    return b"\xa0" + (3 + len(body)).to_bytes(2, "big") + body


def resp(code, headers=b"", extra=b""):
    body = extra + headers
    return bytes([code]) + (3 + len(body)).to_bytes(2, "big") + body


def hdr_bytes(hid, value):
    return bytes([hid]) + (3 + len(value)).to_bytes(2, "big") + value


def body_hdr(data, end=False):
    return hdr_bytes(0x49 if end else 0x48, data)


class Peer:
    """A scripted phone: `sent` records what the client wrote; `incoming` feeds what it reads."""

    def __init__(self):
        self.sent = []
        self.incoming = asyncio.Queue()
        self.closed = False

    async def send(self, data):
        self.sent.append(bytes(data))

    async def receive(self):
        return await self.incoming.get()

    def feed(self, *chunks):
        for chunk in chunks:
            self.incoming.put_nowait(chunk)


def run(coro):
    return asyncio.run(coro)


def client_for(peer, **kw):
    kw.setdefault("packet_timeout", 0.2)
    kw.setdefault("abort_wait", 0.1)
    return obex.ObexClient(peer.send, peer.receive, **kw)


class CodecTests(unittest.TestCase):
    def test_header_encodings_by_the_top_two_bits(self):
        self.assertEqual(obex.encode_header(0x01, "ab"), hexb("01 00 09 00 61 00 62 00 00"))      # unicode, NUL ended
        self.assertEqual(obex.encode_header(0x01, ""), hexb("01 00 03"))                           # empty name = root
        self.assertEqual(obex.encode_header(0x42, b"x\x00"), hexb("42 00 05 78 00"))              # byte sequence
        self.assertEqual(obex.encode_header(0x97, 1), hexb("97 01"))                               # one byte
        self.assertEqual(obex.encode_header(0xCB, 1), hexb("cb 00 00 00 01"))                      # four bytes

    def test_parse_headers_round_trip(self):
        data = (obex.encode_header(0x01, "inbox") + obex.encode_header(0x42, b"x-bt/message\x00")
                + obex.encode_header(0xCB, 7) + obex.encode_header(0x97, 1))
        got = obex.parse_headers(data)
        self.assertEqual([(h.id, h.value) for h in got],
                         [(0x01, "inbox"), (0x42, b"x-bt/message\x00"), (0xCB, 7), (0x97, 1)])

    def test_header_repr_never_shows_the_value(self):
        h = obex.parse_headers(obex.encode_header(0x48, SECRET.encode()))[0]
        self.assertNotIn(SECRET, repr(h))
        self.assertNotIn(SECRET, str(h))

    def test_unicode_must_be_even_and_nul_terminated(self):
        for bad in (hexb("01 00 06 00 61 00"),            # odd payload: 3 bytes
                    hexb("01 00 08 00 61 00 62 00"),      # odd payload: 5 bytes
                    hexb("01 00 09 00 61 00 62 00 63"),   # even payload, no 0x0000 at the end
                    hexb("01 00 07 00 61 00 62")):        # even payload, no 0x0000 at the end
            with self.assertRaises(obex.ObexViolation):
                obex.parse_headers(bad)

    def test_unicode_header_over_512_bytes_is_refused(self):
        with self.assertRaises(obex.ObexViolation):
            obex.parse_headers(b"\x01" + (3 + 514).to_bytes(2, "big") + b"\x00a" * 256 + b"\x00\x00")

    def test_header_lengths_must_agree_with_the_packet(self):
        for bad in (hexb("42 00 02"),                       # shorter than its own prefix
                    hexb("42 00 09 41 42"),                 # longer than the data
                    hexb("cb 00 00"),                       # four-byte value truncated
                    hexb("97"),                             # one-byte value missing
                    hexb("42")):                            # no length at all
            with self.assertRaises(obex.ObexViolation):
                obex.parse_headers(bad)

    def test_seventeen_headers_is_too_many_sixteen_is_fine(self):
        one = obex.encode_header(0x97, 1)
        self.assertEqual(len(obex.parse_headers(one * 16)), 16)
        with self.assertRaises(obex.ObexViolation):
            obex.parse_headers(one * 17)

    def test_application_parameters_tlv(self):
        data = obex.encode_tlv([(0x01, (20).to_bytes(2, "big")), (0x02, b"\x00\x00")])
        self.assertEqual(data, hexb("01 02 00 14 02 02 00 00"))
        self.assertEqual(obex.parse_tlv(data, {0x01: 2, 0x02: 2}), [(1, b"\x00\x14"), (2, b"\x00\x00")])

    def test_tlv_lying_lengths_are_refused_and_unknown_tags_skipped_by_length(self):
        sizes = {0x01: 2}
        with self.assertRaises(obex.ObexViolation):
            obex.parse_tlv(hexb("01 03 00 14 00"), sizes)        # known tag, wrong size
        with self.assertRaises(obex.ObexViolation):
            obex.parse_tlv(hexb("01 02 00"), sizes)               # truncated value
        with self.assertRaises(obex.ObexViolation):
            obex.parse_tlv(hexb("55"), sizes)                     # tag without a length
        self.assertEqual(obex.parse_tlv(hexb("55 03 aa bb cc 01 02 00 14"), sizes), [(0x55, b"\xaa\xbb\xcc"), (1, b"\x00\x14")])
        with self.assertRaises(obex.ObexViolation):
            obex.parse_tlv(hexb("55 00") * 33, sizes)             # 33 entries; 32 is the cap
        self.assertEqual(len(obex.parse_tlv(hexb("55 00") * 32, sizes)), 32)

    def test_packet_reader_reassembles_split_frames(self):
        packet = connect_ok()
        reader = obex.PacketReader(4096)
        out = []
        for i in range(len(packet)):                              # one byte at a time
            reader.feed(packet[i:i + 1])
            got = reader.next()
            if got is not None:
                out.append(got)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], 0xA0)
        self.assertEqual(out[0][1], packet[3:])

    def test_packet_reader_length_field_is_checked_as_soon_as_it_arrives(self):
        for bad in (hexb("a0 00 00"), hexb("a0 00 02"), hexb("a0 10 01"), hexb("a0 ff ff")):
            reader = obex.PacketReader(4096)
            reader.feed(bad)                                      # three bytes only: enough to refuse
            with self.assertRaises(obex.ObexViolation):
                reader.next()

    def test_packet_reader_refuses_a_flood_without_a_packet_boundary(self):
        reader = obex.PacketReader(4096)
        with self.assertRaises(obex.ObexViolation):
            reader.feed(b"\xa0\x0f\xff" + b"\x00" * 9000)         # 4095 declared, far more sent -> second packet junk
            while reader.next() is not None:
                pass

    def test_response_final_bit_must_be_set(self):
        with self.assertRaises(obex.ObexViolation):
            obex.parse_response(0x20, b"")                        # success without the final bit
        with self.assertRaises(obex.ObexViolation):
            obex.parse_response(0x10, b"")                        # continue without the final bit
        self.assertEqual(obex.parse_response(0xA0, b"").code, 0xA0)

    def test_connect_response_needs_seven_bytes(self):
        with self.assertRaises(obex.ObexViolation):
            obex.parse_response(0xA0, b"\x10\x00\x10", connect=True)
        self.assertEqual(obex.parse_response(0xA0, b"\x10\x00\x10\x00", connect=True).extra, b"\x10\x00\x10\x00")


class EncodeTests(unittest.TestCase):
    def test_connect_request_is_byte_exact(self):
        peer = Peer()
        peer.feed(connect_ok())
        client = client_for(peer)
        run(client.connect(MAS))
        self.assertEqual(peer.sent[0], hexb("80 00 1a 10 00 10 00 46 00 13") + MAS)

    def test_connect_with_features_adds_application_parameter_0x29(self):
        peer = Peer()
        peer.feed(connect_ok())
        client = client_for(peer)
        run(client.connect(MAS, features=0))
        self.assertEqual(peer.sent[0], hexb("80 00 23 10 00 10 00 46 00 13") + MAS + hexb("4c 00 09 29 04 00 00 00 00"))

    def test_setpath_root_and_folder_are_byte_exact(self):
        peer = Peer()
        peer.feed(connect_ok(), resp(0xA0), resp(0xA0))
        client = client_for(peer)

        async def go():
            await client.connect(MAS)
            await client.set_path("")
            await client.set_path("telecom")
        run(go())
        self.assertEqual(peer.sent[1], hexb("85 00 0d 02 00 cb 00 00 00 01 01 00 03"))
        self.assertEqual(peer.sent[2], hexb("85 00 1d 02 00 cb 00 00 00 01 01 00 13 00 74 00 65 00 6c 00 65 00 63 00 6f 00 6d 00 00"))

    def test_get_request_is_byte_exact(self):
        peer = Peer()
        peer.feed(connect_ok(), resp(0xA0, body_hdr(b"<x/>", end=True)))
        client = client_for(peer)

        async def go():
            await client.connect(MAS)
            return await client.get("x-bt/MAP-msg-listing", "inbox", hexb("01 02 00 05 02 02 00 00"), 65536)
        got = run(go())
        self.assertEqual(got.body, b"<x/>")
        self.assertEqual(peer.sent[1],
                         hexb("83 00 3a") + CID + hexb("01 00 0f 00 69 00 6e 00 62 00 6f 00 78 00 00")
                         + hexb("42 00 18") + b"x-bt/MAP-msg-listing\x00" + hexb("4c 00 0b 01 02 00 05 02 02 00 00"))

    def test_put_single_packet_is_final_with_end_of_body(self):
        peer = Peer()
        peer.feed(connect_ok(), resp(0xA0))
        client = client_for(peer)

        async def go():
            await client.connect(MAS)
            return await client.put("x-bt/message", "outbox", hexb("0b 01 00 0c 01 01 14 01 01"), b"HELLO")
        self.assertEqual(run(go()), 0xA0)
        want = (CID + hexb("01 00 11 00 6f 00 75 00 74 00 62 00 6f 00 78 00 00") + hexb("42 00 10") + b"x-bt/message\x00"
                + hexb("4c 00 0c 0b 01 00 0c 01 01 14 01 01") + hexb("49 00 08") + b"HELLO")
        self.assertEqual(peer.sent[1], hexb("82") + (3 + len(want)).to_bytes(2, "big") + want)

    def test_disconnect_and_abort_are_byte_exact(self):
        peer = Peer()
        peer.feed(connect_ok(), resp(0xA0), resp(0xA0))
        client = client_for(peer)

        async def go():
            await client.connect(MAS)
            await client.abort()
            await client.disconnect()
        run(go())
        self.assertEqual(peer.sent[1], hexb("ff 00 08") + CID)
        self.assertEqual(peer.sent[2], hexb("81 00 08") + CID)


class ConnectTests(unittest.TestCase):
    def connect(self, *chunks, **kw):
        peer = Peer()
        peer.feed(*chunks)
        client = client_for(peer, **kw)
        run(client.connect(MAS))
        return client, peer

    def test_forbidden_at_connect_is_a_refusal_with_the_code(self):
        with self.assertRaises(obex.ObexRefused) as ctx:
            self.connect(resp(0xC3))
        self.assertEqual(ctx.exception.code, 0xC3)

    def test_peer_maximum_below_255_or_above_65535_field_is_a_violation(self):
        with self.assertRaises(obex.ObexViolation):
            self.connect(connect_ok(maxlen=254))
        client, _ = self.connect(connect_ok(maxlen=255))
        self.assertEqual(client.send_max, 255)
        client, _ = self.connect(connect_ok(maxlen=65535))
        self.assertEqual(client.send_max, 4096)               # never larger than what we advertise

    def test_connection_id_is_required(self):
        with self.assertRaises(obex.ObexViolation):
            self.connect(connect_ok(conn=None))

    def test_a_wrong_who_is_a_violation_a_missing_one_is_tolerated(self):
        with self.assertRaises(obex.ObexViolation):
            self.connect(connect_ok(who=bytes(16)))
        self.connect(connect_ok(who=None))

    def test_a_connect_response_that_is_too_short_is_a_violation(self):
        with self.assertRaises(obex.ObexViolation):
            self.connect(resp(0xA0, b"", extra=b"\x10\x00"))

    def test_silence_is_a_timeout_not_a_violation(self):
        with self.assertRaises(obex.ObexTimeout):
            self.connect(packet_timeout=0.05)

    def test_a_closed_channel_is_reported_as_closed(self):
        peer = Peer()

        async def receive():
            raise obex.ObexClosed()
        client = obex.ObexClient(peer.send, receive, packet_timeout=0.2)
        with self.assertRaises(obex.ObexClosed):
            run(client.connect(MAS))

    def test_a_second_packet_nobody_asked_for_is_a_violation(self):
        with self.assertRaises(obex.ObexViolation):
            self.connect(connect_ok() + resp(0xA0))            # two packets for one request


class GetTests(unittest.TestCase):
    def session(self, *chunks, **kw):
        peer = Peer()
        peer.feed(connect_ok(), *chunks)
        client = client_for(peer, **kw)
        run(client.connect(MAS))
        return client, peer

    def get(self, client, cap=65536):
        return run(client.get("x-bt/message", "1f", None, cap))

    def test_continuation_collects_bodies_and_sends_only_the_connection_id(self):
        client, peer = self.session(resp(0x90, body_hdr(b"AAA")), resp(0x90, body_hdr(b"BBB")),
                                    resp(0xA0, body_hdr(b"CC", end=True)))
        self.assertEqual(self.get(client).body, b"AAABBBCC")
        self.assertEqual(peer.sent[2], hexb("83 00 08") + CID)
        self.assertEqual(peer.sent[3], hexb("83 00 08") + CID)

    def test_responses_split_across_frames_are_reassembled(self):
        whole = resp(0xA0, body_hdr(b"HELLO", end=True))
        client, _ = self.session(whole[:2], whole[2:5], whole[5:])
        self.assertEqual(self.get(client).body, b"HELLO")

    def test_endless_continuation_is_aborted_after_32(self):
        client, peer = self.session(*[resp(0x90, body_hdr(b"x")) for _ in range(40)], resp(0xA0))
        with self.assertRaises(obex.ObexViolation):
            self.get(client)
        self.assertEqual(peer.sent[-1][0], 0xFF)               # an Abort went out
        self.assertLessEqual(len([p for p in peer.sent if p[0] == 0x83]), 1 + 32)

    def test_an_object_over_the_cap_is_aborted(self):
        big = b"z" * 1000
        client, peer = self.session(*[resp(0x90, body_hdr(big)) for _ in range(5)], resp(0xA0))
        with self.assertRaises(obex.ObexViolation):
            self.get(client, cap=3000)
        self.assertEqual(peer.sent[-1][0], 0xFF)

    def test_a_declared_length_over_the_cap_is_refused_at_once(self):
        client, peer = self.session(resp(0x90, obex.encode_header(0xC3, 10 ** 6) + body_hdr(b"x")))
        with self.assertRaises(obex.ObexViolation):
            self.get(client, cap=65536)
        self.assertEqual(peer.sent[-1][0], 0xFF)

    def test_a_wrong_connection_id_in_a_response_is_a_violation(self):
        client, _ = self.session(resp(0xA0, obex.encode_header(0xCB, 2) + body_hdr(b"x", end=True)))
        with self.assertRaises(obex.ObexViolation):
            self.get(client)

    def test_not_found_and_forbidden_are_refusals_with_codes(self):
        for code in (0xC4, 0xC3, 0xD3, 0xE7):
            client, _ = self.session(resp(code))
            with self.assertRaises(obex.ObexRefused) as ctx:
                self.get(client)
            self.assertEqual(ctx.exception.code, code)

    def test_a_response_without_the_final_bit_is_a_violation(self):
        client, _ = self.session(resp(0x10, body_hdr(b"x")))
        with self.assertRaises(obex.ObexViolation):
            self.get(client)

    def test_srm_headers_over_rfcomm_are_ignored(self):
        client, _ = self.session(resp(0xA0, obex.encode_header(0x97, 1) + body_hdr(b"ok", end=True)))
        self.assertEqual(self.get(client).body, b"ok")

    def test_unknown_headers_are_skipped(self):
        client, _ = self.session(resp(0xA0, hdr_bytes(0x7E, b"??") + body_hdr(b"ok", end=True)))
        self.assertEqual(self.get(client).body, b"ok")

    def test_a_listing_response_carries_its_application_parameters_back(self):
        client, _ = self.session(resp(0xA0, hdr_bytes(0x4C, hexb("12 02 00 03")) + body_hdr(b"x", end=True)))
        self.assertEqual(self.get(client).app_params, hexb("12 02 00 03"))

    def test_truncated_packet_then_silence_times_out(self):
        whole = resp(0xA0, body_hdr(b"HELLO", end=True))
        client, _ = self.session(whole[:-2])
        with self.assertRaises(obex.ObexTimeout):
            self.get(client)

    def test_the_gate_is_asked_before_every_request(self):
        seen = []
        client, peer = self.session(resp(0x90, body_hdr(b"A")), resp(0xA0, body_hdr(b"B", end=True)))

        def gate():
            seen.append(len(peer.sent))
        client.gate = gate
        self.get(client)
        self.assertEqual(seen, [1, 2])

    def test_a_gate_that_raises_stops_before_the_request_is_written(self):
        client, peer = self.session(resp(0xA0))

        def gate():
            raise RuntimeError("abandoned")
        client.gate = gate
        with self.assertRaises(RuntimeError):
            self.get(client)
        self.assertEqual(len(peer.sent), 1)                    # only the Connect


class PutTests(unittest.TestCase):
    def session(self, *chunks, maxlen=0x1000):
        peer = Peer()
        peer.feed(connect_ok(maxlen=maxlen), *chunks)
        client = client_for(peer)
        run(client.connect(MAS))
        return client, peer

    def test_a_long_body_is_split_at_the_packet_length_and_only_the_last_is_final(self):
        client, peer = self.session(resp(0x90), resp(0x90), resp(0xA0), maxlen=300)
        data = bytes(range(256)) * 3                           # 768 bytes
        got = run(client.put("x-bt/message", "outbox", b"", data))
        self.assertEqual(got, 0xA0)
        puts = peer.sent[1:]
        self.assertEqual([p[0] for p in puts], [0x02, 0x02, 0x82])
        self.assertTrue(all(len(p) <= 300 for p in puts))
        self.assertTrue(all(int.from_bytes(p[1:3], "big") == len(p) for p in puts))
        joined = b""
        for packet in puts:
            for h in obex.parse_headers(packet[3:]):
                if h.id in (0x48, 0x49):
                    joined += h.value
        self.assertEqual(joined, data)
        self.assertEqual(obex.parse_headers(puts[-1][3:])[-1].id, 0x49)

    def test_the_first_packet_carries_the_headers_the_later_ones_only_the_connection_id(self):
        client, peer = self.session(resp(0x90), resp(0xA0), maxlen=300)
        run(client.put("x-bt/message", "outbox", b"", b"q" * 400))
        first = [h.id for h in obex.parse_headers(peer.sent[1][3:])]
        later = [h.id for h in obex.parse_headers(peer.sent[2][3:])]
        self.assertEqual(first[:3], [0xCB, 0x01, 0x42])
        self.assertEqual(later, [0xCB, 0x49])

    def test_mark_sent_runs_once_right_before_the_first_byte_leaves(self):
        marks = []
        client, peer = self.session(resp(0x90), resp(0xA0), maxlen=300)
        client.before_first_put_byte = lambda: marks.append(len(peer.sent))
        run(client.put("x-bt/message", "outbox", b"", b"q" * 400))
        self.assertEqual(marks, [1])                           # one packet (the Connect) had been sent

    def test_before_first_put_byte_raising_stops_everything(self):
        client, peer = self.session(resp(0xA0))

        def stop():
            raise RuntimeError("abandoned")
        client.before_first_put_byte = stop
        with self.assertRaises(RuntimeError):
            run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertEqual(len(peer.sent), 1)

    def test_a_non_final_packet_must_be_answered_continue(self):
        client, _ = self.session(resp(0xC3), maxlen=300)
        with self.assertRaises(obex.ObexRefused) as ctx:
            run(client.put("x-bt/message", "outbox", b"", b"q" * 400))
        self.assertEqual(ctx.exception.code, 0xC3)
        self.assertTrue(ctx.exception.packets_sent >= 1)

    def test_success_to_a_non_final_packet_is_a_violation(self):
        client, _ = self.session(resp(0xA0), maxlen=300)
        with self.assertRaises(obex.ObexViolation):
            run(client.put("x-bt/message", "outbox", b"", b"q" * 400))

    def test_a_refusal_of_the_final_packet_is_reported_with_its_code(self):
        client, _ = self.session(resp(0xC3))
        with self.assertRaises(obex.ObexRefused) as ctx:
            run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertEqual((ctx.exception.code, ctx.exception.packets_sent), (0xC3, 1))

    def test_continue_then_success_after_the_final_packet_is_a_success(self):
        """Some phones answer the final packet with Continue and finish on an empty final packet."""
        client, peer = self.session(resp(0x90), resp(0xA0))
        self.assertEqual(run(client.put("x-bt/message", "outbox", b"", b"hi")), 0xA0)
        self.assertEqual([p[0] for p in peer.sent[1:]], [0x82, 0x82])
        self.assertEqual(obex.parse_headers(peer.sent[2][3:])[-1].id, 0x49)          # an empty End-of-Body, nothing else
        self.assertEqual(client.put_facts["final_code"], 0xA0)
        self.assertEqual(client.put_facts["continues_after_final"], 1)
        self.assertFalse(client.in_flight)

    def test_a_phone_that_never_stops_asking_for_more_is_a_violation(self):
        client, _ = self.session(*[resp(0x90)] * 8)
        with self.assertRaises(obex.ObexViolation):
            run(client.put("x-bt/message", "outbox", b"", b"hi"))

    def test_put_facts_say_whether_a_handle_came_back_and_hold_no_content(self):
        handle = obex.encode_header(0x01, "0000000000000007")
        client, _ = self.session(resp(0xA0, handle))
        run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertEqual(client.put_facts, {"packets": 1, "bytes": 2, "final_code": 0xA0, "handle_returned": True,
                                            "continues_after_final": 0})
        client, _ = self.session(resp(0xA0))
        run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertIs(client.put_facts["handle_returned"], False)
        client, _ = self.session(resp(0xA0, obex.encode_header(0x01, "")))             # an empty Name is no handle
        run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertIs(client.put_facts["handle_returned"], False)

    def test_put_facts_survive_a_refusal_and_a_silence(self):
        client, _ = self.session(resp(0xC3))
        with self.assertRaises(obex.ObexRefused):
            run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertEqual((client.put_facts["final_code"], client.put_facts["bytes"]), (0xC3, 2))
        client, _ = self.session()
        with self.assertRaises(obex.ObexTimeout):
            run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertEqual((client.put_facts["final_code"], client.put_facts["bytes"], client.put_facts["packets"]), (None, 2, 1))

    def test_silence_after_the_final_packet_is_a_timeout(self):
        client, _ = self.session()
        with self.assertRaises(obex.ObexTimeout):
            run(client.put("x-bt/message", "outbox", b"", b"hi"))


class InFlightTests(unittest.TestCase):
    """`in_flight` tells the owner whether the phone may still be inside an operation (then the channel must be closed)."""

    def session(self, *chunks):
        peer = Peer()
        peer.feed(connect_ok(), *chunks)
        client = client_for(peer)
        run(client.connect(MAS))
        return client

    def test_clean_ends_leave_nothing_in_flight(self):
        client = self.session(resp(0xA0, body_hdr(b"x", end=True)), resp(0xC4), resp(0xA0), resp(0xC3))
        self.assertFalse(client.in_flight)
        run(client.get("x-bt/message", "1", None, 100))
        self.assertFalse(client.in_flight)
        with self.assertRaises(obex.ObexRefused):
            run(client.get("x-bt/message", "1", None, 100))
        self.assertFalse(client.in_flight)
        run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertFalse(client.in_flight)
        with self.assertRaises(obex.ObexRefused):
            run(client.put("x-bt/message", "outbox", b"", b"hi"))
        self.assertFalse(client.in_flight)

    def test_a_timeout_or_a_violation_or_a_stop_between_packets_leaves_it_in_flight(self):
        client = self.session()
        with self.assertRaises(obex.ObexTimeout):
            run(client.get("x-bt/message", "1", None, 100))
        self.assertTrue(client.in_flight)
        client = self.session(resp(0x90, body_hdr(b"a")))
        calls = []

        def gate():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("abandoned")
        client.gate = gate
        with self.assertRaises(RuntimeError):
            run(client.get("x-bt/message", "1", None, 100))
        self.assertTrue(client.in_flight)

    def test_a_gate_that_stops_before_anything_is_written_is_not_in_flight(self):
        client = self.session()

        def gate():
            raise RuntimeError("abandoned")
        client.gate = gate
        with self.assertRaises(RuntimeError):
            run(client.get("x-bt/message", "1", None, 100))
        self.assertFalse(client.in_flight)


class PrivacyTests(unittest.TestCase):
    def test_no_log_record_or_exception_text_carries_a_body_or_number(self):
        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage() + " " + (str(record.exc_info[1]) if record.exc_info else ""))

        handler = Catch(level=1)
        root = logging.getLogger()
        old = root.level
        root.addHandler(handler)
        root.setLevel(1)
        texts = []
        try:
            payload = SECRET.encode() + b" %s %d {0} +12065550142"
            hostile = (resp(0x90, body_hdr(payload)) * 40,                     # endless continuation
                       resp(0xA0, hdr_bytes(0x01, payload)),                   # odd unicode with the secret inside
                       b"\xa0\xff\xff" + payload,                              # oversized length then secret
                       resp(0xC3, body_hdr(payload)))                          # refusal carrying the secret
            for chunk in hostile:
                peer = Peer()
                peer.feed(connect_ok(), chunk)
                client = client_for(peer)
                try:
                    run(client.connect(MAS))
                    run(client.get("x-bt/message", "1f", None, 65536))
                except obex.ObexError as error:
                    texts.append(str(error) + repr(error))
        finally:
            root.removeHandler(handler)
            root.setLevel(old)
        self.assertTrue(texts)
        joined = " ".join(texts + records)
        for needle in (SECRET, "12065550142", "%s", "{0}"):
            self.assertNotIn(needle, joined)


if __name__ == "__main__":
    unittest.main()
