"""Texts on the Mac backend, over Bumble's virtual controllers (work package 3, slow).

`Texts` (sparephone/macbt/texts.py) runs on the real link of `BtSession`: the hands-free link comes up as in the
session tests, the phone's message server is `fakemas.FakeMas`, and every hostile switch is one test. Nothing
here opens USB or a radio; every number is a made-up 555-01xx number and every address a virtual one.

Run: mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_texts_virtual
"""
import asyncio
import logging
import time
import unittest
from unittest import mock

import fakemas as FM
import test_session_virtual as T

from sparephone import text as shared_text
from sparephone.macbt import lifecycle as M
from sparephone.macbt import loop as L
from sparephone.macbt import mapc, obex
from sparephone.macbt import texts as X

SECRET = "marker-482913-zq"
FAST = dict(packet_timeout=0.4, open_budget=3.0, sdp_timeout=2.0, pn_timeout=0.5, close_wait=0.3)


class SpyJob(L.Job):
    """Records how many requests the fake phone had seen when the first Put byte was about to leave."""

    def __init__(self, mas, acts=True):
        super().__init__(acts)
        self.mas, self.at = mas, None

    def mark_sent(self):
        self.at = len(self.mas.requests)
        super().mark_sent()


class TextsRig(T.Rig):
    mas_kw = {}
    texts_kw = {}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mas = FM.FakeMas(self.rig, **self.mas_kw).install()
        self.addCleanup(self.mas.stop)
        self.texts = X.Texts(lambda: self.session.link, **{**FAST, **self.texts_kw})
        self.mas.add_message(0x10, "+12065550142", "Your code is 482913", "20261121T101500")
        self.mas.add_message(0x11, "+12065550143", "second text", "20261120T090000", read=True)
        self.mas.add_message(0x12, "+12065550144", "oldest", "20261119T080000")

    async def asyncTearDown(self):
        with_suppress = asyncio.gather(self.texts.close(), return_exceptions=True)
        await with_suppress
        await super().asyncTearDown()

    # ----- helpers -----

    async def up(self):
        self.start()
        await self.ready()

    def read_job(self):
        return L.Job(False)

    async def list(self, count=20, folder="inbox"):
        return await self.texts.list(self.read_job(), folder, count)

    def kinds(self):
        return [k for k, _ in self.mas.requests]

    def status(self):
        return self.texts.status()

    async def assert_link_untouched(self):
        """A texts fault never touches the call link: still READY, nothing tripped, the AT channel still answers."""
        self.assertEqual(self.mgr.state, M.READY)
        self.assertIsNone(self.link.tripped)
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await T.until(lambda: self.phone.count("AT+CLCC") > before, what="a call list read after the texts fault")


class LazyAndListTests(TextsRig):
    async def test_nothing_opens_until_the_first_text_operation(self):
        await self.up()
        await asyncio.sleep(0.2)
        self.assertEqual((self.mas.requests, self.mas.dlc_opens, self.mas.pn_seen), ([], 0, []))
        st = self.status()
        self.assertEqual((st["texts_state"], st["map_session"], st["texts_trips_hour"]), ("closed", False, 0))

    async def test_list_returns_the_linux_shape_newest_first_and_opens_one_session(self):
        await self.up()
        out = await self.list()
        self.assertEqual([m["id"] for m in out], ["message16", "message17", "message18"])
        self.assertEqual(out[0], {"id": "message16", "timestamp": "20261121T101500", "sender": "+12065550142",
                                  "size": 19, "read": False, "type": "sms-gsm"})
        self.assertEqual(self.kinds(), ["connect", "setpath", "setpath", "setpath", "listing"])
        self.assertEqual([d for k, d in self.mas.requests if k == "setpath"], ["", "telecom", "msg"])
        st = self.status()
        self.assertEqual((st["texts_state"], st["map_session"], st["texts_mux_role"]), ("open", True, "initiator"))
        self.assertEqual(st["texts_record"]["channel"], self.mas.channel)
        await self.list()
        self.assertEqual((self.mas.dlc_opens, self.kinds().count("connect")), (1, 1))      # the session is reused

    async def test_the_count_is_asked_for_and_the_other_folders_work(self):
        await self.up()
        self.mas.add_message(0x20, "+12065550145", "sent one", folder="sent")
        self.assertEqual(len(await self.list(count=2)), 2)
        self.assertEqual([m["id"] for m in await self.list(folder="sent")], ["message32"])

    async def test_the_features_parameter_is_sent_only_when_the_record_asks(self):
        await self.up()
        await self.list()
        self.assertIsNone(self.mas.connect_params)

    async def test_the_phone_dlci_has_the_direction_bit_of_our_role(self):
        await self.up()
        await self.list()
        self.assertEqual(self.mas.pn_seen[-1], (self.mas.channel << 1, "RESPONDER"))     # we started the multiplexer: 0

    async def test_get_body_returns_the_raw_text_for_a_listed_id_only(self):
        await self.up()
        with self.assertRaises(KeyError) as ctx:
            await self.texts.get_body(self.read_job(), "message16")
        self.assertEqual(ctx.exception.args[0], "unknown message id; list first")
        self.assertEqual(self.mas.requests, [])                                          # nothing was opened for it
        await self.list()
        self.assertEqual(await self.texts.get_body(self.read_job(), "message16"), "Your code is 482913")
        self.assertIn(("message", "10"), self.mas.requests)
        with self.assertRaises(KeyError):
            await self.texts.get_body(self.read_job(), "message999")

    async def test_a_message_that_is_gone_is_not_a_session_fault(self):
        await self.up()
        await self.list()
        del self.mas.folders["inbox"][0x10]
        with self.assertRaises(X.TextsUnavailable):
            await self.texts.get_body(self.read_job(), "message16")
        self.assertEqual(self.status()["texts_state"], "open")
        self.assertEqual(self.status()["texts_trips_hour"], 0)

    async def test_a_damaged_bmessage_costs_that_message_only(self):
        await self.up()
        await self.list()
        self.mas.bmessage_override = b"BEGIN:BMSG\r\nBEGIN:BBODY\r\nENCODING:BASE64\r\nEND:BMSG\r\n"
        with self.assertRaises(mapc.TextsBodyError):
            await self.texts.get_body(self.read_job(), "message16")
        self.mas.bmessage_override = None
        self.assertEqual(await self.texts.get_body(self.read_job(), "message17"), "second text")
        st = self.status()
        self.assertEqual((st["texts_state"], st["texts_trips_hour"], self.mas.dlc_opens), ("open", 0, 1))

    async def test_an_untrue_length_is_tolerated_and_counted(self):
        await self.up()
        await self.list()
        self.mas.bad_length = True
        self.assertEqual(await self.texts.get_body(self.read_job(), "message16"), "Your code is 482913")
        self.assertEqual(self.status()["texts_length_mismatches"], 1)

    async def test_a_text_can_be_read_and_sent_during_a_call(self):
        await self.up()
        self.phone.ring("+12065550101")
        await T.until(lambda: self.session.snapshot_state()[0] is not None and len(self.calls()) == 1, what="a ringing call")
        self.phone.answer_on_handset()
        await T.until(lambda: any(c["state"] == "active" for c in self.calls()), what="an active call")
        before = [c for c in self.phone.at_log if c.startswith(("ATD", "ATA", "AT+CHUP"))]
        self.assertEqual(len(await self.list()), 3)
        self.assertEqual(await self.texts.push(L.Job(True), shared_text.build_bmessage("+12065550100", "during a call"), 35),
                         "complete")
        self.assertEqual([c for c in self.phone.at_log if c.startswith(("ATD", "ATA", "AT+CHUP"))], before)
        self.assertTrue(any(c["state"] == "active" for c in self.calls()))
        await self.assert_link_untouched()


class PushTests(TextsRig):
    async def test_a_push_is_sent_whole_and_mark_sent_runs_after_the_session_is_up(self):
        await self.up()
        bmsg = shared_text.build_bmessage("+12065550100", "hello from the Mac")
        job = SpyJob(self.mas)
        self.assertEqual(await self.texts.push(job, bmsg, 35), "complete")
        self.assertEqual(self.mas.sent, [bmsg.encode()])
        self.assertEqual((job.state, job.at), ("sent", 4))             # connect and three SetPaths, no Put yet

    async def test_a_long_text_goes_in_several_packets_and_arrives_intact(self):
        self.mas.peer_max = 300
        await self.up()
        bmsg = shared_text.build_bmessage("+12065550100", "x" * 1000)
        self.assertEqual(await self.texts.push(SpyJob(self.mas), bmsg, 35), "complete")
        self.assertEqual(self.mas.sent, [bmsg.encode()])
        self.assertGreaterEqual(self.kinds().count("put") + self.kinds().count("put_final"), 5)

    async def test_forbidden_at_connect_is_a_refusal_before_anything_is_sent(self):
        self.mas.override["connect"] = lambda f, r: [FM.packet(FM.FORBIDDEN)]
        await self.up()
        job = L.Job(True)
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.texts.push(job, shared_text.build_bmessage("+12065550100", "hi"), 35)
        self.assertTrue(ctx.exception.before_push)
        self.assertIn("Show Notifications", ctx.exception.refusal_reason)
        self.assertEqual(job.state, "pending")                          # mark_sent never ran
        self.assertEqual(self.mas.sent, [])
        st = self.status()
        self.assertEqual((st["texts_state"], st["texts_trips_hour"]), ("refused_by_phone", 0))
        await self.assert_link_untouched()

    async def test_after_the_first_put_byte_only_success_is_complete(self):
        await self.up()
        bmsg = shared_text.build_bmessage("+12065550100", "hi")
        self.mas.override["put_final"] = lambda f, r: [FM.packet(FM.FORBIDDEN)]
        job = L.Job(True)
        self.assertEqual(await self.texts.push(job, bmsg, 35), "error")        # unknown to the service, never not_sent
        self.assertEqual(job.state, "sent")
        self.assertEqual(self.status()["texts_state"], "refused_by_phone")

    async def test_silence_after_the_put_is_a_timeout_never_a_refusal(self):
        await self.up()
        self.mas.silent["put_final"] = 1
        job = L.Job(True)
        started = time.monotonic()
        self.assertEqual(await self.texts.push(job, shared_text.build_bmessage("+12065550100", "hi"), 35), "timeout")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((job.state, self.status()["texts_state"], self.status()["texts_trips_hour"]), ("sent", "closed", 0))
        await self.assert_link_untouched()

    # ----- the phone's answer to the push, case by case (2026-11-29: a text that arrived was reported unknown) -----

    def last_push(self):
        return self.status()["texts_last_push"]

    async def push_hi(self):
        bmsg = shared_text.build_bmessage("+12065550100", "hi")
        return bmsg, await self.texts.push(L.Job(True), bmsg, 35)

    async def test_success_with_a_handle_is_complete_and_the_facts_say_so(self):
        await self.up()
        self.mas.override["put_final"] = lambda f, r: [FM.packet(FM.SUCCESS, obex.encode_header(0x01, "0000000000000007"))]
        bmsg, outcome = await self.push_hi()
        self.assertEqual(outcome, "complete")
        facts = self.last_push()
        self.assertEqual((facts["outcome"], facts["code_class"], facts["handle_returned"], facts["bytes_sent"]),
                         ("complete", "success", True, len(bmsg.encode())))
        self.assertIsInstance(facts["duration_s"], float)
        self.assertNotIn("0000000000000007", repr(self.status()))

    async def test_success_without_a_handle_is_complete_too(self):
        await self.up()
        bmsg, outcome = await self.push_hi()
        self.assertEqual(outcome, "complete")
        facts = self.last_push()
        self.assertEqual((facts["outcome"], facts["code_class"], facts["handle_returned"], facts["bytes_sent"]),
                         ("complete", "success", False, len(bmsg.encode())))

    async def test_success_with_an_empty_name_is_complete_without_a_handle(self):
        await self.up()
        self.mas.override["put_final"] = lambda f, r: [FM.packet(FM.SUCCESS, obex.encode_header(0x01, ""))]
        self.assertEqual((await self.push_hi())[1], "complete")
        self.assertIs(self.last_push()["handle_returned"], False)

    async def test_continue_then_success_is_complete(self):
        await self.up()
        answers = []

        def reply(f, r):
            answers.append(1)
            return [FM.packet(FM.CONTINUE)] if len(answers) == 1 else [FM.packet(FM.SUCCESS)]
        self.mas.override["put_final"] = reply
        self.assertEqual((await self.push_hi())[1], "complete")
        self.assertEqual(len(answers), 2)
        self.assertEqual(self.last_push()["code_class"], "success")

    async def test_silence_after_the_whole_body_is_a_timeout_and_the_facts_say_the_body_was_sent(self):
        await self.up()
        self.mas.silent["put_final"] = 1
        bmsg, outcome = await self.push_hi()
        self.assertEqual(outcome, "timeout")
        facts = self.last_push()
        self.assertEqual((facts["outcome"], facts["code_class"], facts["handle_returned"], facts["bytes_sent"]),
                         ("timeout", None, False, len(bmsg.encode())))

    async def test_a_refusal_after_the_body_is_an_error_with_its_class(self):
        await self.up()
        self.mas.override["put_final"] = lambda f, r: [FM.packet(FM.BAD_REQUEST)]
        self.assertEqual((await self.push_hi())[1], "error")
        facts = self.last_push()
        self.assertEqual((facts["outcome"], facts["code_class"]), ("error", "refusal"))

    async def test_a_refusal_before_the_first_byte_is_recorded_as_not_pushed(self):
        await self.up()
        self.mas.override["connect"] = lambda f, r: [FM.packet(FM.FORBIDDEN)]
        with self.assertRaises(X.TextsUnavailable):
            await self.push_hi()
        facts = self.last_push()
        self.assertEqual((facts["outcome"], facts["bytes_sent"]), ("before_push", 0))

    async def test_losing_the_link_in_the_middle_of_a_put_is_unknown(self):
        await self.up()
        self.mas.override["put_final"] = lambda f, r: (f.drop_acl(), [])[1]
        job = L.Job(True)
        with self.assertRaises(TimeoutError):
            await self.texts.push(job, shared_text.build_bmessage("+12065550100", "hi"), 35)
        self.assertEqual(job.state, "sent")

    async def test_a_job_abandoned_before_the_first_byte_sends_nothing(self):
        await self.up()
        job = L.Job(True)
        job.abandon_if_pending()
        with self.assertRaises(L.BackendBusy):
            await self.texts.push(job, shared_text.build_bmessage("+12065550100", "hi"), 35)
        self.assertEqual(self.mas.sent, [])
        self.assertEqual(self.mas.requests, [])

    async def test_a_push_over_the_size_limit_is_refused_before_anything_opens(self):
        await self.up()
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.texts.push(L.Job(True), "x" * 9000, 35)
        self.assertTrue(ctx.exception.before_push)
        self.assertEqual(self.mas.requests, [])


class OpenTests(TextsRig):
    async def test_dm_to_the_channel_means_another_device_holds_it(self):
        self.mas.refuse_dlc = True
        await self.up()
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.list()
        self.assertIn("another device", str(ctx.exception))
        st = self.status()
        self.assertEqual((st["texts_state"], st["texts_trips_hour"]), ("held_elsewhere", 0))
        self.assertEqual(self.link.dlc.multiplexer.state.name, "CONNECTED")
        self.mas.refuse_dlc = False
        self.assertEqual(len(await self.list()), 3)
        self.assertEqual(self.status()["texts_state"], "open")
        await self.assert_link_untouched()

    async def test_a_phone_that_never_answers_the_pn_leaves_the_multiplexer_usable(self):
        self.mas.mute_pn = True
        await self.up()
        mux = self.link.dlc.multiplexer
        with self.assertRaises(X.TextsUnavailable):
            await self.list()
        self.assertEqual((mux.state.name, mux.open_pn, mux.open_result), ("CONNECTED", None, None))
        with self.assertRaises(X.TextsUnavailable):                      # not "open already in progress"
            await self.list()
        self.assertEqual(self.status()["texts_trips_hour"], 0)
        await self.assert_link_untouched()
        self.mas.mute_pn = False
        self.assertEqual(len(await self.list()), 3)

    async def test_forbidden_at_a_folder_step_gives_the_same_reason(self):
        self.mas.override["setpath"] = lambda f, r: [FM.packet(FM.FORBIDDEN)] if r.name == "telecom" else None
        await self.up()
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.list()
        self.assertIn("Show Notifications", str(ctx.exception))
        self.assertEqual(self.status()["texts_state"], "refused_by_phone")
        self.mas.override.clear()
        self.assertEqual(len(await self.list()), 3)

    async def test_a_record_without_an_rfcomm_channel_is_unavailable_and_opens_nothing(self):
        await self.up()
        self.mas.stop()
        records = dict(self.rig.phone.sdp_service_records)
        records[0x00010002] = FM.mas_record(0x00010002, None, psm=0x1001)
        self.rig.phone.sdp_service_records = records
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.list()
        self.assertIn("RFCOMM", str(ctx.exception))
        self.assertEqual((self.mas.pn_seen, self.status()["texts_trips_hour"]), ([], 0))

    async def test_a_slow_open_survives_a_job_that_gives_up(self):
        self.mas.delay["connect"] = 0.3
        await self.up()
        self.texts.list_budget = 0.12
        with self.assertRaises(X.TextsUnavailable):
            await self.list()
        self.texts.list_budget = 5.0
        self.assertEqual(len(await self.list()), 3)
        self.assertEqual((self.mas.dlc_opens, self.kinds().count("connect")), (1, 1))

    async def test_not_ready_means_no_attempt(self):
        await self.up()
        silent = X.Texts(lambda: None, **FAST)
        with self.assertRaises(L.BackendNotReady):
            await silent.list(L.Job(False), "inbox", 5)
        self.assertEqual(self.mas.pn_seen, [])


class InboundRig(TextsRig):
    """The phone starts the RFCOMM multiplexer, so the Mac is the responder and its DLCI must be odd."""

    async def up(self):
        from bumble.device import Device
        real = Device.connect

        async def never(device, *a, **k):
            if device is self.rig.mac:
                await asyncio.sleep(3600)
            return await real(device, *a, **k)

        patcher = mock.patch.object(Device, "connect", never)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start(listen=False)
        await T.until(lambda: self.mgr.state == M.CONNECTING, what="CONNECTING")
        await asyncio.sleep(0.2)
        await self.rig.connect_in(open_dlc=True)
        await self.ready()
        self.assertEqual(self.link.direction, "incoming")


class DirectionTests(InboundRig):
    async def test_the_message_channel_opens_with_the_responders_odd_dlci(self):
        await self.up()
        self.assertEqual(len(await self.list()), 3)
        self.assertEqual(self.mas.pn_seen[-1], ((self.mas.channel << 1) | 1, "INITIATOR"))
        self.assertEqual(self.status()["texts_mux_role"], "responder")
        self.assertEqual(await self.texts.get_body(self.read_job(), "message16"), "Your code is 482913")
        self.assertEqual(await self.texts.push(SpyJob(self.mas), shared_text.build_bmessage("+12065550100", "hi"), 35),
                         "complete")

    async def test_the_stock_open_dlc_is_refused_by_a_direction_correct_phone(self):
        """The blocker this opener exists for: Bumble's open_dlc always sends channel << 1."""
        from bumble import core
        await self.up()
        mux = self.link.dlc.multiplexer
        with self.assertRaises(core.ConnectionError):
            await mux.open_dlc(self.mas.channel)
        self.assertEqual(mux.state.name, "CONNECTED")
        self.assertEqual(self.mas.pn_seen[-1], (self.mas.channel << 1, "INITIATOR"))
        self.assertEqual(len(await self.list()), 3)                       # ours is accepted on the same multiplexer

    async def test_both_roles_survive_a_reconnect(self):
        await self.up()
        self.assertEqual(len(await self.list()), 3)
        await self.texts.close()
        self.assertEqual((self.status()["texts_state"], self.mas.disc_seen), ("closed", 1))
        self.assertEqual(len(await self.list()), 3)
        self.assertEqual(self.mas.dlc_opens, 2)


class HostilePhoneTests(TextsRig):
    async def violates(self, expect_open_after=True):
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.list()
        self.assertTrue(str(ctx.exception))
        return ctx.exception

    async def check_fault_contained(self, trips=1):
        st = self.status()
        self.assertEqual(st["texts_trips_hour"], trips)
        await self.assert_link_untouched()
        await T.until(lambda: self.mas.disc_seen >= 1, what="the message channel closed by us")

    async def test_an_oversized_packet_closes_only_the_message_channel(self):
        self.mas.override["listing"] = lambda f, r: [b"\xa0\xff\xff" + b"x" * 40]
        await self.up()
        await self.violates()
        await self.check_fault_contained()
        self.mas.override.clear()
        self.assertEqual(len(await self.list()), 3)                       # a fresh channel works
        self.assertEqual(self.mas.dlc_opens, 2)

    async def test_each_protocol_violation_is_one_trip_and_never_a_call_trip(self):
        cases = {
            "length below 3": lambda f, r: [b"\xa0\x00\x02"],
            "final bit missing": lambda f, r: [FM.packet(0x20)],
            "wrong connection id": lambda f, r: [FM.packet(FM.SUCCESS, FM.hdr(0xCB, 9) + FM.hdr(0x49, b"<x/>"))],
            "odd unicode": lambda f, r: [FM.packet(FM.SUCCESS, bytes([0x01, 0x00, 0x06, 0x00, 0x61, 0x00]))],
            "17 headers": lambda f, r: [FM.packet(FM.SUCCESS, b"\x97\x01" * 17)],
            "lying parameter": lambda f, r: [FM.packet(FM.SUCCESS, FM.hdr(0x4C, bytes([0x01, 0x03, 0, 0])) + FM.hdr(0x49, b"<x/>"))],
            "two packets for one request": lambda f, r: [FM.packet(FM.SUCCESS, FM.hdr(0x49, b"<x/>")) * 2],
        }
        await self.up()
        for n, (name, fn) in enumerate(cases.items(), 1):
            self.mas.override["listing"] = fn
            await self.texts.close()
            self.texts = X.Texts(lambda: self.session.link, **{**FAST, **self.texts_kw})
            with self.subTest(name):
                with self.assertRaises(X.TextsUnavailable):
                    await self.list()
                self.assertEqual(self.status()["texts_trips_hour"], 1)
                self.assertIsNone(self.link.tripped)
        await self.assert_link_untouched()

    async def test_an_endless_continuation_is_aborted_and_counted(self):
        self.mas.override["listing"] = lambda f, r: [FM.packet(FM.CONTINUE, FM.hdr(0x48, b"x" * 10))]
        self.mas.override["get_cont"] = lambda f, r: [FM.packet(FM.CONTINUE, FM.hdr(0x48, b"x" * 10))]
        await self.up()
        await self.violates()
        self.assertLessEqual(self.kinds().count("get_cont"), 33)
        self.assertGreaterEqual(self.mas.aborts, 1)
        await self.check_fault_contained()

    async def test_a_listing_over_64_kib_is_aborted(self):
        self.mas.listing_override = b"<MAP-msg-listing>" + b" " * 70000 + b"</MAP-msg-listing>"
        await self.up()
        await self.violates()
        self.assertGreaterEqual(self.mas.aborts, 1)
        await self.check_fault_contained()

    async def test_a_listing_with_a_declared_entity_is_one_trip(self):
        self.mas.listing_override = (b'<?xml version="1.0"?><!DOCTYPE MAP-msg-listing [<!ENTITY a "' + SECRET.encode()
                                     + b'">]><MAP-msg-listing><msg handle="1" sender_addressing="&a;"/></MAP-msg-listing>')
        await self.up()
        exc = await self.violates()
        self.assertNotIn(SECRET, str(exc))
        await self.check_fault_contained()

    async def test_a_wrong_who_in_the_connect_answer_is_a_trip(self):
        self.mas.override["connect"] = lambda f, r: [FM.packet(FM.SUCCESS, FM.hdr(0xCB, FM.CID) + FM.hdr(0x4A, bytes(16)),
                                                              b"\x10\x00\x10\x00")]
        await self.up()
        await self.violates()
        await self.check_fault_contained()

    async def test_data_nobody_asked_for_is_a_trip(self):
        await self.up()
        await self.list()
        self.mas.flood(300)
        await T.until(lambda: self.status()["texts_trips_hour"] == 1, what="the unsolicited data counted")
        await T.until(lambda: self.status()["map_session"] is False, what="the session closed")
        self.assertEqual(len(await self.list()), 3)
        await self.assert_link_untouched()

    async def test_the_fourth_trip_in_an_hour_switches_texts_off_and_calls_go_on(self):
        self.mas.override["listing"] = lambda f, r: [b"\xa0\xff\xff"]
        await self.up()
        for _ in range(3):
            await self.violates()
        self.assertEqual(self.status()["texts_state"], "closed")
        await self.violates()                                              # the 4th is over the ceiling (more than 3)
        st = self.status()
        self.assertEqual((st["texts_state"], st["texts_trips_hour"], st["obex"]), ("off", 4, False))
        self.assertIn("off until the service restarts", st["texts_reason"])
        opens = self.mas.dlc_opens
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.list()
        self.assertIn("off until the service restarts", str(ctx.exception))
        with self.assertRaises(X.TextsUnavailable) as ctx:
            await self.texts.push(L.Job(True), shared_text.build_bmessage("+12065550100", "hi"), 35)
        self.assertTrue(ctx.exception.before_push)
        self.assertEqual(self.mas.dlc_opens, opens)                        # nothing was even attempted
        await self.assert_link_untouched()

    async def test_the_phone_closing_its_side_is_not_a_violation(self):
        await self.up()
        await self.list()
        await self.mas.close_from_phone()
        await T.until(lambda: self.status()["map_session"] is False, what="the closed channel noticed")
        self.assertEqual(len(await self.list()), 3)
        self.assertEqual((self.status()["texts_trips_hour"], self.mas.dlc_opens), (0, 2))

    async def test_losing_the_link_in_the_middle_of_a_listing_is_a_plain_failure(self):
        self.mas.override["listing"] = lambda f, r: (f.drop_acl(), [])[1]
        await self.up()
        with self.assertRaises(X.TextsUnavailable):
            await self.list()
        self.assertEqual(self.status()["texts_trips_hour"], 0)

    async def test_a_usb_class_error_is_not_ours_to_swallow(self):
        class USBError(Exception):
            pass
        await self.up()
        with mock.patch.object(obex.ObexClient, "get", side_effect=USBError("boom")):
            with self.assertRaises(USBError):
                await self.list()
        self.assertEqual(self.status()["texts_trips_hour"], 0)

    async def test_an_abandoned_read_stops_before_its_next_request(self):
        self.mas.listing_override = self.mas.listing_xml("inbox", 20) + b" " * 600
        self.mas.chunk = 200
        self.mas.delay["get_cont"] = 0.1
        await self.up()
        job = L.Job(False)
        task = asyncio.ensure_future(self.texts.list(job, "inbox", 20))
        await T.until(lambda: "listing" in self.kinds(), what="the listing request")
        job.abandon_if_pending()
        with self.assertRaises(L.BackendBusy):
            await task
        seen = self.kinds().count("get_cont")
        await asyncio.sleep(0.4)
        self.assertEqual(self.kinds().count("get_cont"), seen)              # nothing more was asked
        self.assertLessEqual(seen, 2)
        await T.until(lambda: self.status()["map_session"] is False, what="the half-read session closed")
        self.mas.delay.clear()
        self.mas.listing_override = None
        self.assertEqual(len(await self.list()), 3)
        self.assertEqual(self.mas.dlc_opens, 2)

    async def test_reset_closes_politely_and_the_next_read_reopens(self):
        await self.up()
        await self.list()
        await self.texts.close()
        st = self.status()
        self.assertEqual((st["texts_state"], st["map_session"], self.mas.disc_seen), ("closed", False, 1))
        self.assertEqual(self.kinds().count("disconnect"), 1)
        await self.list()
        self.assertEqual(self.mas.dlc_opens, 2)


class FeaturesTests(TextsRig):
    mas_kw = dict(features=0x0008001F, psm=0x1001, version=0x0102)

    async def test_the_features_parameter_is_sent_when_the_record_asks_and_the_record_is_reported(self):
        await self.up()
        await self.list()
        self.assertEqual(self.mas.connect_params, bytes([0x29, 4, 0, 0, 0, 0]))
        rec = self.status()["texts_record"]
        self.assertEqual((rec["version"], rec["psm_offered"], rec["features"], rec["types"]),
                         ("1.2", True, 0x0008001F, ["sms-gsm"]))


class PrivacyTests(TextsRig):
    """Bodies, numbers and hostile bytes never reach a log record or an exception text, at any level."""

    NUMBER = "+12065550177"

    async def run_everything(self):
        self.mas.add_message(0x30, self.NUMBER, f"body {SECRET} 4829137 %s %d {{0}}", "20261122T101500")
        await self.up()
        texts = []

        async def attempt(coro):
            try:
                await coro
            except BaseException as error:           # noqa: BLE001 - every outcome is checked
                texts.append(str(error) + repr(error))

        await attempt(self.list())
        await attempt(self.texts.get_body(self.read_job(), "message48"))
        await attempt(self.texts.push(L.Job(True), shared_text.build_bmessage(self.NUMBER, f"out {SECRET}"), 35))
        self.mas.bmessage_override = f"BEGIN:BMSG\r\nTEL:{self.NUMBER}\r\n{SECRET}\r\n".encode()
        await attempt(self.texts.get_body(self.read_job(), "message48"))
        self.mas.bmessage_override = None
        for fn in (lambda f, r: [b"\xa0\xff\xff" + SECRET.encode()],
                   lambda f, r: [FM.packet(FM.SUCCESS, FM.hdr(0x42, SECRET.encode() + self.NUMBER.encode()) + b"\x97\x01" * 17)],
                   lambda f, r: [FM.packet(FM.FORBIDDEN, FM.hdr(0x48, SECRET.encode()))]):
            self.mas.override["listing"] = fn
            await attempt(self.list())
        self.mas.override.clear()
        self.mas.listing_override = (f'<MAP-msg-listing><msg handle="1" sender_addressing="{self.NUMBER}" subject="{SECRET}"/>'
                                     f'<x><y/></x></MAP-msg-listing>').encode()
        await attempt(self.list())
        self.mas.flood(50)
        await asyncio.sleep(0.2)
        await self.texts.close()
        return texts

    async def test_nothing_private_reaches_a_log_or_an_exception_text(self):
        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                try:
                    msg = record.getMessage()
                except Exception:                      # a bad %-format would itself be a finding
                    msg = "UNFORMATTABLE " + repr(record.msg) + repr(record.args)
                records.append((record.name, record.levelno, msg + (" " + str(record.exc_info[1]) if record.exc_info else "")))

        handler = Catch(level=1)
        root = logging.getLogger()
        old_level, old_disable = root.level, logging.root.manager.disable
        root.addHandler(handler)
        root.setLevel(1)
        logging.disable(logging.NOTSET)
        try:
            texts = await self.run_everything()
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
            logging.disable(old_disable)
        self.assertTrue(texts)
        ours = [r for r in records if r[0].startswith("sparephone")]
        self.assertTrue(ours, "the texts code logged nothing at all (a violation should leave one fixed line)")
        needles = (SECRET, "4829137", "12065550177", SECRET.encode().hex(), "%s %d")
        for needle in needles:
            self.assertFalse([r for r in ours if needle in r[2]], f"{needle!r} reached a sparephone log record")
            self.assertFalse([t for t in texts if needle in t], f"{needle!r} reached an exception text")
        # as in production, Bumble's DEBUG output (which prints RFCOMM payload in hex) is switched off: nothing above
        # WARNING from any logger may carry private data either
        for needle in needles:
            self.assertFalse([r for r in records if r[1] >= logging.INFO and needle in r[2]],
                             f"{needle!r} reached a log record at INFO or above")


if __name__ == "__main__":
    unittest.main()
