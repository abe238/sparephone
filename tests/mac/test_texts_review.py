"""Review fixes for texts on the Mac backend: a phone's PN reply must not replace the hands-free channel, and a
listing with a hostile XML encoding name must count on the texts guard like any other violation.

Run: mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_texts_review
"""
import asyncio
import logging
import unittest

import test_session_virtual as T
import test_texts_service as TS
import test_texts_virtual as V
from bumble import rfcomm

from sparephone.macbt import mapc, obex
from sparephone.macbt import texts as X

SECRET_ENCODING = "x5550142"


class PnReplyTests(V.TextsRig):
    """The phone answers our PN for the message channel with a PN naming another DLCI."""

    def hostile(self, dlci_of):
        def on_pn(mux, pn):
            self.mas.pn_seen.append((pn.dlci, mux.role.name))
            answer = rfcomm.RFCOMM_MCC_PN(dlci=dlci_of(), cl=0xE0, priority=7, ack_timer=0, max_frame_size=1000,
                                          max_retransmissions=0, initial_credits=7)
            mcc = rfcomm.RFCOMM_Frame.make_mcc(mcc_type=rfcomm.MccType.PN, c_r=0, data=bytes(answer))
            c_r = 1 if mux.role == rfcomm.Multiplexer.Role.INITIATOR else 0
            mux.send_frame(rfcomm.RFCOMM_Frame.uih(c_r=c_r, dlci=0, information=mcc))
        self.mas._on_pn = on_pn

    async def test_a_pn_reply_naming_the_hands_free_dlci_leaves_the_call_channel_alone(self):
        await self.up()
        hf = self.link.dlc
        self.hostile(lambda: hf.dlci)
        before = hf.multiplexer.dlcs[hf.dlci]
        with self.assertRaises(X.TextsUnavailable):
            await self.list()
        self.assertIs(hf.multiplexer.dlcs[hf.dlci], before)
        self.assertEqual(self.mgr.state, V.M.READY)
        await self.assert_link_untouched()
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    async def test_a_pn_reply_naming_an_unrelated_dlci_adds_nothing_to_the_table(self):
        await self.up()
        mux = self.link.dlc.multiplexer
        table = dict(mux.dlcs)
        self.hostile(lambda: 2 * 17)
        with self.assertRaises(X.TextsUnavailable):
            await self.list()
        self.assertEqual(mux.dlcs, table)
        await self.assert_link_untouched()

    async def test_a_session_still_opens_after_a_refused_reply(self):
        await self.up()
        self.hostile(lambda: self.link.dlc.dlci)
        with self.assertRaises(X.TextsUnavailable):
            await self.list()
        self.mas._on_pn = type(self.mas)._on_pn.__get__(self.mas)       # an honest phone again
        self.assertEqual(len(await self.list()), 3)


class ListingEncodingTests(V.TextsRig):
    async def test_an_unknown_encoding_in_a_listing_counts_on_the_texts_guard(self):
        await self.up()
        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        handler = Catch(level=1)
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        self.mas.listing_override = ('<?xml version="1.0" encoding="%s"?><MAP-msg-listing/>'
                                     % SECRET_ENCODING).encode()
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.list()
        link, chain = ctx.exception, []
        while link is not None:
            chain.append(str(link))
            link = link.__context__
        self.assertFalse(any(SECRET_ENCODING in text for text in chain))
        self.assertEqual(self.status()["texts_trips_hour"], 1)
        self.assertFalse(any(SECRET_ENCODING in line for line in records))
        await self.assert_link_untouched()


class ListingEncodingPureTests(unittest.TestCase):
    NAMES = ("nope", "rot13", "zlib", "utf-7", "utf-32", "big5", "idna", "x5550142")

    def test_every_odd_encoding_name_is_a_violation_with_a_fixed_text(self):
        for name in self.NAMES:
            data = ('<?xml version="1.0" encoding="%s"?><MAP-msg-listing/>' % name).encode()
            with self.assertRaises(obex.ObexViolation) as ctx:
                mapc.parse_listing(data, 20)
            self.assertNotIn("5550142", str(ctx.exception))
            self.assertIsNone(ctx.exception.__context__)


class EpochTests(V.TextsRig):
    async def test_a_session_from_an_older_epoch_is_never_reused(self):
        await self.up()
        await self.list()
        self.assertEqual(self.mas.dlc_opens, 1)
        self.link.epoch += 1                 # the pipe is alive and the session open, only the epoch differs
        await self.list()
        self.assertEqual(self.mas.dlc_opens, 2)


class ServiceLevelTests(TS.TextsCase):
    def test_texts_are_not_usable_while_the_link_is_not_ready(self):
        self.boot()
        self.assertEqual(self.svc.op_read_sms("inbox", 1)["status"], TS.S.OK)
        seen = []

        def lost():
            link = self.link()
            if link["state"] != "READY":
                seen.append((link["obex"], link["map_session"]))
            return bool(seen)
        phone_rig = self.rig.phone_rig
        self.on_loop(lambda: phone_rig.drop_link())
        self.until(lost, 25, "the link to leave READY")
        self.assertEqual(seen[0], (False, False))

    def test_no_body_and_no_number_reaches_a_log_at_debug_either(self):
        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage() + (" " + str(record.exc_info[1]) if record.exc_info else ""))
        handler = Catch(level=1)
        ours = logging.getLogger("sparephone")
        old, old_disable = ours.level, logging.root.manager.disable
        ours.addHandler(handler)
        ours.setLevel(1)
        self.addCleanup(ours.removeHandler, handler)
        self.addCleanup(ours.setLevel, old)
        self.boot()
        logging.disable(logging.NOTSET)                  # the backend switches DEBUG off; this test turns it back on
        self.addCleanup(logging.disable, old_disable)
        self.svc.op_read_sms("inbox", 3, include_body=True)
        self.svc.op_send_sms("owner", "private words 7654321", "r-priv")
        self.svc.poll_sms_once()
        self.assertTrue(records)
        joined = "\n".join(records)
        for needle in ("482913", "private words", "7654321", "the oldest one", "an ordinary text", TS.STRANGER[2:]):
            self.assertNotIn(needle, joined, needle)


if __name__ == "__main__":
    unittest.main()
