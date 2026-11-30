"""Seeded, bounded fuzzing of the parsers that read the phone's bytes (texts, Mac backend).

Every input must end in a result or in the module's own violation type, never in another exception, and each
parse must be fast. The seed is fixed, so a failure reproduces; raise ROUNDS locally for a longer soak.

Run: mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_texts_fuzz
"""
import asyncio
import random
import time
import unittest

from sparephone import text as shared_text
from sparephone.macbt import mapc, obex

ROUNDS = 300
SLOW = 0.5          # seconds for one parse; the measured worst on a busy Mac is a few milliseconds

LISTING = (b'<?xml version="1.0"?><MAP-msg-listing version="1.0">'
           b'<msg handle="0000000000000010" subject="hi" datetime="20261121T101500" sender_name="" '
           b'sender_addressing="+12065550142" type="SMS_GSM" size="19" read="no"/>'
           b'<msg handle="11" datetime="20261120T090000" sender_addressing="+12065550143" type="SMS_GSM" size="5" '
           b'read="yes"/></MAP-msg-listing>')
HOSTILE_LISTINGS = [
    b'<!DOCTYPE a [<!ENTITY x "y">]><MAP-msg-listing/>',
    b'<?xml version="1.0" encoding="nope"?><MAP-msg-listing/>',
    b'<?xml version="1.0" encoding="utf-7"?><MAP-msg-listing/>',
    b'<MAP-msg-listing>' + b'<msg handle="1"/>' * 300 + b'</MAP-msg-listing>',
    b'<MAP-msg-listing><msg handle="1">' + b'x' * 5000 + b'</msg></MAP-msg-listing>',
    b'<MAP-msg-listing><msg handle="FFFFFFFFFFFFFFFF"/></MAP-msg-listing>',
    b'<MAP-msg-listing>' + b' ' * 65000 + b'</MAP-msg-listing>',
]


def mutate(rng, data, n=None):
    b = bytearray(data)
    for _ in range(n if n is not None else rng.randint(1, 8)):
        op = rng.random()
        if not b or op < 0.3:
            b.insert(rng.randrange(len(b) + 1), rng.randrange(256))
        elif op < 0.55:
            del b[rng.randrange(len(b))]
        elif op < 0.8:
            b[rng.randrange(len(b))] = rng.randrange(256)
        else:
            i = rng.randrange(len(b))
            b[i:i] = b[i:i + rng.randint(1, 40)] * rng.randint(1, 20)
    return bytes(b)


def noise(rng, limit):
    return bytes(rng.randrange(256) for _ in range(rng.randint(0, limit)))


class FuzzCase(unittest.TestCase):
    def drive(self, name, fn, inputs, allowed):
        worst = 0.0
        for data in inputs:
            start = time.monotonic()
            try:
                fn(data)
            except allowed:
                pass
            except Exception as error:                    # any other class is a parser leak
                self.fail("%s raised %s for %r" % (name, type(error).__name__, data[:60]))
            worst = max(worst, time.monotonic() - start)
        self.assertLess(worst, SLOW, name)


class ParserFuzz(FuzzCase):
    def test_listing(self):
        rng = random.Random(1)

        def check(data):
            for entry in mapc.parse_listing(data, 20):
                self.assertEqual(set(entry), {"id", "timestamp", "sender", "size", "read", "type"})
                self.assertLessEqual(len(entry["sender"]), 64)
                self.assertIsNotNone(mapc.handle_name(entry["id"]))
        inputs = [mutate(rng, LISTING) for _ in range(ROUNDS)] + HOSTILE_LISTINGS
        inputs += [mutate(rng, h, 3) for h in HOSTILE_LISTINGS for _ in range(10)]
        self.drive("parse_listing", check, inputs, obex.ObexViolation)

    def test_bmessage_bytes_and_str(self):
        rng = random.Random(2)
        seed = shared_text.build_bmessage("+12065550100", "hello there\nline two").encode()
        inputs = [mutate(rng, seed) for _ in range(ROUNDS)] + [noise(rng, 300) for _ in range(50)]
        inputs += [b"BEGIN:BMSG\r\n" + b"BEGIN:BENV\r\n" * 5000, b"\n" * 65000, b"\r" * 65000]

        def check(data):
            self.assertIsInstance(mapc.parse_bmessage_ex(data)[0], str)
        self.drive("parse_bmessage", check, inputs, mapc.TextsBodyError)
        self.drive("parse_bmessage(str)", check, [x.decode("utf-8", "replace") for x in inputs[:100]],
                   mapc.TextsBodyError)

    def test_application_parameters(self):
        rng = random.Random(3)
        seed = bytes([0x0D, 1, 0, 0x12, 2, 0, 5, 0x19, 3, 0x41, 0x42, 0x43])
        inputs = [mutate(rng, seed) for _ in range(ROUNDS)] + [noise(rng, 200) for _ in range(100)]
        self.drive("check_response_params", mapc.check_response_params, inputs, obex.ObexViolation)

    def test_headers(self):
        rng = random.Random(4)
        seed = (obex.encode_header(0x01, "outbox") + obex.encode_header(0x42, b"x-bt/message\x00")
                + obex.encode_header(0xCB, 7) + bytes([0x97, 1]) + obex.encode_header(0x48, b"abc"))
        inputs = [mutate(rng, seed) for _ in range(ROUNDS)] + [noise(rng, 600) for _ in range(100)]
        self.drive("parse_headers", obex.parse_headers, inputs, obex.ObexViolation)

    def test_packet_reader_and_response(self):
        rng = random.Random(5)
        headers = obex.encode_header(0x01, "outbox") + obex.encode_header(0xCB, 7) + obex.encode_header(0x48, b"abc")
        seed = obex.encode_packet(0xA0, headers, b"\x10\x00\x10\x00") + obex.encode_packet(0x90, headers)

        def check(data):
            reader, pos = obex.PacketReader(), 0
            while pos < len(data):
                step = rng.randint(1, 50)
                reader.feed(data[pos:pos + step])
                pos += step
                while True:
                    got = reader.next()
                    if got is None:
                        break
                    obex.parse_response(got[0], got[1], connect=rng.random() < 0.3)
        inputs = [mutate(rng, seed) for _ in range(ROUNDS)] + [noise(rng, 3000) for _ in range(50)]
        self.drive("PacketReader", check, inputs, obex.ObexViolation)

    def test_service_record_selection(self):
        rng = random.Random(6)
        values = [None, -1, 0, 1, 30, 31, 2 ** 40, True, "1", 1.5, 0x0101, 0x1001, 0xFFFF]
        for _ in range(ROUNDS):
            records = [{k: rng.choice(values) for k in ("channel", "psm", "instance", "types", "version", "features")}
                       for _ in range(rng.randint(0, 6))]
            if rng.random() < 0.1:
                records = rng.choice([None, "x", {}, [1], [[]]])
            try:
                self.assertTrue(1 <= mapc.select_record(records)["channel"] <= 30)
            except mapc.MapRecordError:
                pass

    def test_obex_client_against_a_hostile_responder(self):
        rng = random.Random(7)
        ok = obex.encode_header(0xCB, 1)
        seeds = [obex.encode_packet(0xA0, ok + obex.encode_header(0x4A, mapc.MAS_UUID), b"\x10\x00\x10\x00"),
                 obex.encode_packet(0xA0, ok), obex.encode_packet(0x90, ok + obex.encode_header(0x48, b"x" * 100)),
                 obex.encode_packet(0xA0, ok + obex.encode_header(0x49, LISTING))]

        async def one():
            queue = [mutate(rng, rng.choice(seeds), rng.randint(0, 4)) for _ in range(40)]

            async def send(_):
                pass

            async def receive():
                if not queue:
                    await asyncio.sleep(10)
                return queue.pop(0)
            client = obex.ObexClient(send, receive, packet_timeout=0.01, abort_wait=0.01)
            try:
                await client.connect(mapc.MAS_UUID)
                await client.set_path("telecom")
                got = await client.get(mapc.LISTING_TYPE, "inbox", mapc.listing_params(20), mapc.MAX_LISTING_BYTES)
                self.assertLessEqual(len(got.body), mapc.MAX_LISTING_BYTES)
                await client.put(mapc.MESSAGE_TYPE, "outbox", mapc.push_params(), b"z" * 600)
            except obex.ObexError:
                pass

        async def many():
            for _ in range(150):
                await one()
        asyncio.run(many())


if __name__ == "__main__":
    unittest.main()
