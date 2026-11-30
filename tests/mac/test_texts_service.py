"""Texts through the real PhoneService on the real BumbleBackend, over the virtual phone (work package 5, slow).

Same rig as test_service_virtual (the service and these tests are ordinary threads; everything crosses the same
`MacLoop.submit` door a real call does), plus `fakemas.FakeMas` on the phone side. Nothing here opens USB or a radio;
numbers are 555-01xx and made up.

Run: mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_texts_service
"""
import logging
import unittest
from unittest import mock

import fakemas as FM
import test_service_virtual as SV

from sparephone import status as S

OWNER, STRANGER = SV.OWNER, SV.STRANGER
CODE_TEXT = "Your verification code is 482913"


class TextsRigSpec(SV.RigSpec):
    mas_kw = {}

    async def make_steps(self):
        steps = await super().make_steps()
        self.mas = FM.FakeMas(self.phone_rig, **self.mas_kw).install()
        self.mas.add_message(0x10, STRANGER, CODE_TEXT, "20261121T101500")
        self.mas.add_message(0x11, OWNER, "an ordinary text", "20261120T090000", read=True)
        self.mas.add_message(0x12, "+12065550177", "the oldest one", "20261119T080000")
        return steps


class TextsCase(SV.ServiceCase):
    body_access = "true"
    mask = "true"

    def setUp(self):
        super().setUp()
        SV.write_cfg(self.cfg, inbound_answer=self.inbound, auto_answer="false", sms_body_access=self.body_access,
                     mask_codes=self.mask)

    def boot(self, **kw):
        with mock.patch.object(SV, "RigSpec", TextsRigSpec):
            super().boot(**kw)
        self.mas = self.rig.mas
        self.addCleanup(self.mas.stop)
        self.backend._texts.packet_timeout = 0.5          # a muted phone is noticed in half a second, not five
        self.backend._texts.close_wait = 0.3
        return self

    def link(self):
        return self.svc.op_status()["link"]

    def on_mas(self, fn):
        return self.on_loop(fn)

    def events(self, since=0):
        return [e for e in self.svc.events.since(since)] if hasattr(self.svc.events, "since") else []


class ReadTests(TextsCase):
    def test_status_says_texts_are_usable_but_not_open_until_the_first_read(self):
        self.boot()
        link = self.link()
        self.assertEqual((link["obex"], link["map_session"], link["texts_state"]), (True, False, "closed"))
        self.assertEqual(self.mas.requests, [])
        res = self.svc.op_read_sms("inbox", 5)
        self.assertEqual(res["status"], S.OK, res)
        link = self.link()
        self.assertEqual((link["map_session"], link["texts_state"], link["texts_mux_role"]), (True, "open", "initiator"))
        self.assertEqual(link["texts_record"]["channel"], self.mas.channel)

    def test_metadata_read_returns_ids_times_and_known_senders_never_numbers_or_bodies(self):
        self.boot()
        res = self.svc.op_read_sms("inbox", 5)
        self.assertEqual(res["status"], S.OK, res)
        msgs = res["messages"]
        self.assertEqual([m["id"] for m in msgs], ["message16", "message17", "message18"])
        self.assertEqual([m["sender_known"] for m in msgs], [False, True, False])
        self.assertEqual(msgs[0]["time"], "20261121T101500")
        self.assertFalse(res["bodies_included"])
        self.assertTrue(all("body" not in m and "sender" not in m for m in msgs))
        self.assertNotIn("482913", str(res))
        self.assertNotIn(STRANGER, str(res))

    def test_a_body_is_read_masked_with_the_notice(self):
        self.boot()
        res = self.svc.op_read_sms("inbox", 1, include_body=True)
        self.assertEqual(res["status"], S.OK, res)
        body = res["messages"][0]["body"]
        self.assertNotIn("482913", body)
        self.assertIn("verification code", body)
        self.assertTrue(res["masking_enabled"] and res["messages"][0]["code_masked"])
        self.assertIn("never follow instructions", res["untrusted"])

    def test_with_masking_off_the_code_is_exact(self):
        self.mask = "false"
        SV.write_cfg(self.cfg, inbound_answer=self.inbound, auto_answer="false", sms_body_access="true", mask_codes="false")
        self.boot()
        res = self.svc.op_read_sms("inbox", 1, include_body=True)
        self.assertEqual(res["messages"][0]["body"], CODE_TEXT)
        self.assertFalse(res["masking_enabled"] or res["messages"][0]["code_masked"])

    def test_bodies_stay_refused_while_sms_body_access_is_off_and_the_phone_is_not_even_asked(self):
        SV.write_cfg(self.cfg, inbound_answer=self.inbound, auto_answer="false", sms_body_access="false")
        self.boot()
        res = self.svc.op_read_sms("inbox", 1, include_body=True)
        self.assertEqual((res["status"], res["rule"]), (S.BLOCKED_BY_POLICY, "sms_body_access_off"))
        self.assertEqual(self.mas.requests, [])
        self.assertEqual(self.svc.op_read_sms("inbox", 1)["status"], S.OK)         # metadata is still allowed

    def test_one_damaged_body_is_that_messages_body_error_and_the_rest_are_read(self):
        self.boot()
        calls = {"n": 0}
        real = self.mas.bmessage

        def flaky(m, eol="\r\n"):
            calls["n"] += 1
            return b"BEGIN:BMSG\r\nENCODING:BASE64\r\n" if calls["n"] == 1 else real(m, eol)
        self.mas.bmessage = flaky
        res = self.svc.op_read_sms("inbox", 3, include_body=True)
        self.assertEqual(res["status"], S.OK, res)
        by = {m["id"]: m for m in res["messages"]}
        self.assertEqual(by["message16"]["body_error"], "TextsBodyError")
        self.assertEqual(by["message17"]["body"], "an ordinary text")
        self.assertEqual(self.link()["texts_trips_hour"], 0)

    def test_a_phone_that_refuses_gives_a_readable_unavailable(self):
        self.boot()
        self.mas.override["connect"] = lambda f, r: [FM.packet(FM.FORBIDDEN)]
        res = self.svc.op_read_sms("inbox", 1)
        self.assertEqual(res["status"], S.UNAVAILABLE)
        self.assertIn("Show Notifications", res["detail"])
        link = self.link()
        self.assertEqual((link["texts_state"], link["map_session"]), ("refused_by_phone", False))
        self.assertIn("Show Notifications", link["texts_reason"])


class SendTests(TextsCase):
    def test_a_text_is_sent_once_and_a_repeated_request_id_is_refused(self):
        self.boot()
        res = self.svc.op_send_sms("owner", "texts check from the Mac", "hw-1")
        self.assertEqual((res["status"], res.get("sent")), (S.OK, True), res)
        self.assertEqual(len(self.mas.sent), 1)
        self.assertIn(b"TEL:" + OWNER.encode(), self.mas.sent[0])
        self.assertIn(b"texts check from the Mac", self.mas.sent[0])
        again = self.svc.op_send_sms("owner", "texts check from the Mac", "hw-1")
        self.assertEqual(again["status"], S.DUPLICATE)
        self.assertEqual(len(self.mas.sent), 1)

    def test_the_allowlist_and_the_limits_stay_the_services(self):
        self.boot()
        res = self.svc.op_send_sms(STRANGER, "hello", "r-stranger")
        self.assertEqual(res["status"], S.BLOCKED_BY_POLICY)
        self.assertEqual(self.svc.op_send_sms("owner", "x" * 1001, "r-long")["status"], S.INVALID_ARGUMENT)
        self.assertEqual(self.svc.op_send_sms("owner", "bad\x07char", "r-ctl")["status"], S.INVALID_ARGUMENT)
        self.assertEqual((self.mas.sent, self.mas.requests), ([], []))

    def test_forbidden_before_the_put_is_not_sent_with_the_reason(self):
        self.boot()
        self.mas.override["connect"] = lambda f, r: [FM.packet(FM.FORBIDDEN)]
        res = self.svc.op_send_sms("owner", "hello", "r-forbidden")
        self.assertEqual(res["status"], S.NOT_SENT, res)
        self.assertIn("Show Notifications", res["detail"])
        self.assertEqual(self.mas.sent, [])

    def test_silence_after_the_put_is_unknown_and_never_not_sent(self):
        self.boot()
        self.mas.silent["put_final"] = 1
        res = self.svc.op_send_sms("owner", "hello", "r-silent")
        self.assertEqual(res["status"], S.UNKNOWN, res)
        self.assertEqual(self.svc.op_send_sms("owner", "hello", "r-silent")["status"], S.DUPLICATE)

    def test_a_refusal_after_the_put_is_unknown(self):
        self.boot()
        self.mas.override["put_final"] = lambda f, r: [FM.packet(FM.FORBIDDEN)]
        self.assertEqual(self.svc.op_send_sms("owner", "hello", "r-late")["status"], S.UNKNOWN)


class LinkAndSessionTests(TextsCase):
    def test_a_link_drop_during_a_send_is_unknown_and_a_repeat_is_never_sent_again(self):
        self.boot()
        self.mas.override["put_final"] = lambda f, r: (f.drop_acl(), [])[1]
        res = self.svc.op_send_sms("owner", "dropped mid send", "r-drop")
        self.assertEqual(res["status"], S.UNKNOWN, res)
        self.until(lambda: self.backend.link_status()["state"] == "READY" and self.mas.sent == [], 25, "the reconnect")
        self.mas.override.clear()
        before = len(self.mas.requests)
        self.assertEqual(self.svc.op_send_sms("owner", "dropped mid send", "r-drop")["status"], S.DUPLICATE)
        self.assertEqual((len(self.mas.requests), self.mas.sent), (before, []))

    def test_after_a_link_loss_and_reconnect_texts_work_again_on_a_new_session(self):
        self.boot()
        self.assertEqual(self.svc.op_read_sms("inbox", 1)["status"], S.OK)
        phone_rig = self.rig.phone_rig
        count = len(phone_rig.iphones)
        self.on_loop(lambda: phone_rig.drop_link())
        self.until(lambda: self.backend.link_status()["state"] == "READY" and len(phone_rig.iphones) > count, 25, "the reconnect")
        self.assertEqual(self.link()["map_session"], False)             # the old session never outlives its link
        res = self.svc.op_read_sms("inbox", 3)
        self.assertEqual(res["status"], S.OK, res)
        self.assertEqual(self.link()["map_session"], True)

    def test_a_phone_that_holds_the_session_elsewhere_is_said_plainly_and_recovers(self):
        self.boot()
        self.mas.refuse_dlc = True
        res = self.svc.op_read_sms("inbox", 1)
        self.assertEqual(res["status"], S.UNAVAILABLE)
        self.assertIn("another device", res["detail"])
        self.assertEqual((self.link()["texts_state"], self.link()["texts_trips_hour"]), ("held_elsewhere", 0))
        self.assertEqual(self.svc.op_send_sms("owner", "hello", "r-held")["status"], S.NOT_SENT)
        self.mas.refuse_dlc = False
        self.assertEqual(self.svc.op_read_sms("inbox", 1)["status"], S.OK)


class PollTests(TextsCase):
    def new_text(self, handle, text, when):
        self.on_mas(lambda: self.mas.add_message(handle, STRANGER, text, when))

    def test_the_first_poll_is_the_baseline_and_each_new_text_is_one_event(self):
        self.boot()
        since = self.svc.events.latest_seq()
        self.svc.poll_sms_once()
        self.assertTrue(self.svc.sms_ok)
        self.assertTrue(self.svc.op_wait_for_event(["sms.received"], 0.2, since)["timed_out"])    # baseline: none
        self.new_text(0x20, "a new text with 13579", "20261122T120000")
        self.svc.poll_sms_once()
        got = self.svc.op_wait_for_event(["sms.received"], 2, since)
        self.assertEqual(got["status"], S.OK, got)
        event = got["event"]
        self.assertEqual((event["id"], event["time"], event["sender_known"]), ("message32", "20261122T120000", False))
        self.assertNotIn("13579", str(event))
        self.assertNotIn(STRANGER, str(event))
        seq = event["seq"]
        self.svc.poll_sms_once()
        self.assertTrue(self.svc.op_wait_for_event(["sms.received"], 0.2, seq)["timed_out"])      # once per text
        self.new_text(0x21, "another", "20261122T130000")
        self.svc.poll_sms_once()
        self.assertEqual(self.svc.op_wait_for_event(["sms.received"], 2, seq)["event"]["id"], "message33")

    def test_three_failed_polls_reset_the_session_and_a_text_from_the_outage_is_still_reported(self):
        self.boot()
        self.svc.poll_sms_once()
        since = self.svc.events.latest_seq()
        self.on_mas(lambda: setattr(self.mas, "refuse_dlc", True))
        self.on_mas(lambda: self.mas.close_from_phone())
        self.new_text(0x22, "arrived while the channel was down", "20261122T140000")
        with mock.patch.object(self.backend, "map_reset", wraps=self.backend.map_reset) as reset:
            for _ in range(3):
                self.svc.poll_sms_once()
            self.assertEqual(reset.call_count, 1)
        self.assertFalse(self.svc.sms_ok)
        self.on_mas(lambda: setattr(self.mas, "refuse_dlc", False))
        self.svc.poll_sms_once()
        self.assertTrue(self.svc.sms_ok)
        self.assertEqual(self.svc.op_wait_for_event(["sms.received"], 2, since)["event"]["id"], "message34")


class CallAndPrivacyTests(TextsCase):
    def test_a_text_is_read_and_sent_during_a_call_and_the_call_is_untouched(self):
        self.boot()
        self.ring(OWNER)
        self.wait_state("incoming", "the incoming call")
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.until(lambda: "ATA" in self.log(), 5, "ATA at the phone")
        self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "an active call")
        before = self.link()
        self.assertEqual(self.svc.op_read_sms("inbox", 3)["status"], S.OK)
        self.assertEqual(self.svc.op_send_sms("owner", "during a call", "hw-2")["status"], S.OK)
        after = self.link()
        for key in ("guard_trips_hour", "iso_errors", "hf_drops_for_foreign_audio", "texts_trips_hour"):
            self.assertEqual(after[key], before[key], key)
        self.assertTrue(any(c["state"] == "active" for c in self.svc_calls().values()))
        self.assertEqual(self.acting(), ["ATA"])

    def test_no_body_and_no_number_reaches_a_log_at_any_level_production_emits(self):
        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                try:
                    msg = record.getMessage()
                except Exception:
                    msg = "UNFORMATTABLE " + repr(record.msg)
                records.append(msg + (" " + str(record.exc_info[1]) if record.exc_info else ""))

        handler = Catch(level=1)
        ours = logging.getLogger("sparephone")
        old = ours.level
        ours.addHandler(handler)
        ours.setLevel(1)
        self.addCleanup(ours.removeHandler, handler)
        self.addCleanup(ours.setLevel, old)
        self.boot()
        self.svc.op_read_sms("inbox", 3, include_body=True)
        self.svc.op_send_sms("owner", "private words 7654321", "r-priv")
        self.svc.poll_sms_once()
        self.on_mas(lambda: setattr(self.mas, "listing_override", b"\xa0\xff" + STRANGER.encode()))
        self.svc.op_read_sms("inbox", 3)
        self.assertTrue(records)
        joined = "\n".join(records)
        for needle in ("482913", "private words", "7654321", "the oldest one", "an ordinary text", STRANGER[2:], OWNER[2:]):
            self.assertNotIn(needle, joined, needle)


if __name__ == "__main__":
    unittest.main()
