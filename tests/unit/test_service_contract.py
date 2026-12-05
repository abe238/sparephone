"""The service contract: one result shape, fail-closed state, typed client failures, argument checks at the
boundary, code masking, event cursors, status history, contacts and create-only config.
Everything is written to temp dirs only; numbers are fictional (555-01xx)."""
import json
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import client, policy, status as S, text  # noqa: E402
from sparephone.events import EventBus  # noqa: E402
from sparephone import store  # noqa: E402
from sparephone.store import Ledger, RateLimiter  # noqa: E402
from fakes import OWNER, STRANGER  # noqa: E402
from test_core import ServiceCase, write_cfg  # noqa: E402

PHARMACY = "+12065550142"


def state_file(case, name):
    return Path(case.tmp.name) / "state" / name


def damage(case, name, body="{not json"):
    p = state_file(case, name)
    p.write_text(body)
    os.chmod(p, 0o600)
    return p


# ---------- 1. damaged state fails closed ----------

class TestDamagedStateFailsClosed(ServiceCase):
    def assert_refused(self, r, filename):
        self.assertEqual(r["status"], S.UNAVAILABLE, r)
        self.assertEqual(r.get("rule"), "state_unreadable", r)
        self.assertEqual(r.get("retry"), "never", r)
        self.assertIn(filename, r.get("detail", ""))

    def test_a_damaged_rate_file_refuses_a_text_and_is_kept(self):
        p = damage(self, "rates.json")
        r = self.svc.op_send_sms("owner", "hello", "d1")
        self.assert_refused(r, "rates.json")
        self.assertFalse(any(a[0] == "push" for a in self.be.log), "nothing was sent")
        self.assertEqual(p.read_text(), "{not json", "the damaged file is never overwritten")
        copies = list(p.parent.glob("rates.json.damaged-*"))
        self.assertTrue(copies, "a copy is kept for the owner to inspect")
        self.assertEqual(copies[0].read_text(), "{not json")

    def test_a_damaged_rate_file_refuses_a_dial(self):
        damage(self, "rates.json")
        self.assert_refused(self.svc.op_dial("owner", "d2"), "rates.json")
        self.assertFalse(any(a[0] == "dial" for a in self.be.log))

    def test_a_rate_file_of_the_wrong_shape_is_damaged_too(self):
        for body in ("[1, 2]", '{"call": "x"}', '{"call": [1, "a"]}', "", "null"):
            with self.subTest(body=body):
                damage(self, "rates.json", body)
                self.assert_refused(self.svc.op_send_sms("owner", "hi", "s" + str(abs(hash(body)) % 999)),
                                    "rates.json")

    def test_a_damaged_ledger_does_not_let_a_used_key_act_again(self):
        self.assertEqual(self.svc.op_send_sms("owner", "hello", "used-1")["status"], S.OK)
        damage(self, "ledger.json")
        r = self.svc.op_send_sms("owner", "hello", "used-1")
        self.assert_refused(r, "ledger.json")
        self.assertEqual(sum(1 for a in self.be.log if a[0] == "push"), 1)

    def test_a_ledger_of_the_wrong_shape_is_damaged_too(self):
        for body in ("[]", '{"k": 5}', '{"k": {"t": "x", "result": {}}}', '{"k": {"t": 1}}'):
            with self.subTest(body=body):
                damage(self, "ledger.json", body)
                self.assert_refused(self.svc.op_dial("owner", "w1"), "ledger.json")

    def test_status_says_unknown_instead_of_a_full_allowance(self):
        damage(self, "rates.json")
        st = self.svc.op_status()
        self.assertEqual(st["calls_left_this_hour"], "unknown")
        self.assertEqual(st["sms_left_this_hour"], "unknown")
        self.assertIn("rates.json", st.get("state_unreadable"))

    def test_absent_files_are_initialized_and_a_fixed_file_resumes(self):
        self.assertEqual(self.svc.op_status()["state_unreadable"], [])
        p = damage(self, "rates.json")
        self.assert_refused(self.svc.op_send_sms("owner", "hi", "a1"), "rates.json")
        p.unlink()                                     # the owner inspected it and removed it
        self.assertEqual(self.svc.op_send_sms("owner", "hi", "a2")["status"], S.OK)

    def test_the_store_classes_raise_and_never_reset(self):
        StateUnreadable = getattr(store, "StateUnreadable", None)
        self.assertIsNotNone(StateUnreadable, "store has no StateUnreadable")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.json"
            p.write_text("garbage")
            rl = RateLimiter(p)
            with self.assertRaises(StateUnreadable):
                rl.take("call", 4)
            self.assertIsNone(rl.remaining("call", 4))
            self.assertEqual(p.read_text(), "garbage")
            q = Path(d) / "l.json"
            q.write_text("garbage")
            lg = Ledger(q)
            for fn in (lambda: lg.get("a"), lambda: lg.claim("a"), lambda: lg.record("a", {"status": "ok"})):
                with self.assertRaises(StateUnreadable):
                    fn()
            self.assertEqual(q.read_text(), "garbage")


# ---------- 2. idempotency and quota ordering ----------

class TestKeyAndQuotaOrder(ServiceCase):
    def test_two_concurrent_sends_with_one_key_act_once_and_charge_once(self):
        write_cfg(self.cfg, sms_per_hour=2)
        gate, seen = threading.Barrier(2, timeout=5), []
        real_get = self.svc.ledger.get

        def get(key):
            n = len(seen)
            seen.append(key)
            if n < 2:                                  # both requests pass the duplicate check before either claims
                gate.wait()
            return real_get(key)
        self.svc.ledger.get = get
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.svc.op_send_sms("owner", "hi", "same"))) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(sorted(r["status"] for r in out), [S.DUPLICATE, S.OK], out)
        self.assertEqual(sum(1 for a in self.be.log if a[0] == "push"), 1)
        self.assertEqual(self.svc.rates.remaining("sms", 2), 1, "one send, one quota slot")

    def test_a_refused_claim_gives_the_reservation_back(self):
        write_cfg(self.cfg, sms_per_hour=3)
        self.svc.ledger.claim = lambda key: False
        r = self.svc.op_send_sms("owner", "hi", "x1")
        self.assertEqual(r["status"], S.DUPLICATE)
        self.assertEqual(self.svc.rates.remaining("sms", 3), 3)

    def test_a_repeated_key_is_not_rate_limited(self):
        write_cfg(self.cfg, sms_per_hour=1)
        self.assertEqual(self.svc.op_send_sms("owner", "hi", "k1")["status"], S.OK)
        r = self.svc.op_send_sms("owner", "hi", "k1")
        self.assertEqual(r["status"], S.DUPLICATE)
        self.assertEqual(self.svc.op_send_sms("owner", "hi", "k2")["status"], S.RATE_LIMITED)

    def test_keyed_results_publish_the_24_hour_lifetime(self):
        r = self.svc.op_send_sms("owner", "hi", "life-1")
        self.assertEqual(r.get("key_expires_s"), 86400)
        d = self.svc.op_send_sms("owner", "hi", "life-1")
        self.assertEqual(d["status"], S.DUPLICATE)
        self.assertIn("key_expires_s", d)
        self.assertTrue(0 < (d.get("key_expires_s") or 0) <= 86400)
        c = self.svc.op_dial("owner", "life-2")
        self.assertEqual(c.get("key_expires_s"), 86400)
        self.assertNotIn("key_expires_s", self.svc.op_status())


# ---------- 3. typed client failures ----------

class OneShotServer:
    def __init__(self, behavior):
        self.dir = tempfile.mkdtemp(prefix="sp")
        self.path = os.path.join(self.dir, "c.sock")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(2)
        self.behavior = behavior
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            conn, _ = self.srv.accept()
        except OSError:
            return
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        if self.behavior == "close":
            conn.close()
        elif self.behavior == "garbage":
            conn.sendall(b"not json\n")
            conn.close()
        elif self.behavior == "hang":
            time.sleep(1.0)
            conn.close()

    def close(self):
        self.srv.close()
        import shutil
        shutil.rmtree(self.dir, True)


class TestTypedClientFailures(unittest.TestCase):
    def classes(self):
        cf, rl = getattr(client, "ConnectFailed", None), getattr(client, "ReplyLost", None)
        self.assertIsNotNone(cf, "client has no ConnectFailed")
        self.assertIsNotNone(rl, "client has no ReplyLost")
        return cf, rl

    def test_nothing_listening_is_connect_failed(self):
        cf, _ = self.classes()
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(cf) as cm:
                client.request("status", path=os.path.join(d, "none.sock"))
        self.assertEqual(cm.exception.phase, "connect")
        self.assertIsInstance(cm.exception, client.ServiceDown)

    def test_a_lost_reply_is_reply_lost(self):
        _, rl = self.classes()
        for behavior in ("close", "garbage"):
            with self.subTest(behavior):
                srv = OneShotServer(behavior)
                self.addCleanup(srv.close)
                with self.assertRaises(rl) as cm:
                    client.request("send_sms", {"text": "x"}, path=srv.path, timeout=5)
                self.assertEqual(cm.exception.phase, "reply")
                self.assertIsInstance(cm.exception, client.ServiceDown)

    def test_no_reply_before_the_timeout_is_reply_lost(self):
        _, rl = self.classes()
        srv = OneShotServer("hang")
        self.addCleanup(srv.close)
        with self.assertRaises(rl):
            client.request("dial", {}, path=srv.path, timeout=0.2)

    def test_classify_failure(self):
        cf, rl = self.classes()
        classify = getattr(client, "classify_failure", None)
        self.assertIsNotNone(classify, "client has no classify_failure")
        r = classify(cf("sparephoned not reachable"), True)
        self.assertEqual((r["status"], r.get("retry")), (S.UNAVAILABLE, "same_id"))
        self.assertEqual(r.get("rule"), "service_unreachable")
        r = classify(rl("connection closed before a reply"), True)
        self.assertEqual((r["status"], r.get("retry")), (S.UNKNOWN, "inspect"))
        # a failure with no phase is treated as a lost reply: the safe reading for a mutation
        r = classify(client.ServiceDown("x"), True)
        self.assertEqual((r["status"], r.get("retry")), (S.UNKNOWN, "inspect"))
        # a read can always be repeated
        r = classify(rl("lost"), False)
        self.assertEqual((r["status"], r.get("retry")), (S.UNAVAILABLE, "wait"))
        r = classify(cf("down"), False)
        self.assertEqual((r["status"], r.get("retry")), (S.UNAVAILABLE, "wait"))
        for r in (classify(cf("x"), True), classify(rl("x"), True)):
            self.assertTrue(r.get("detail"))
            self.assertNotIn("Traceback", repr(r))


# ---------- 4. arguments are checked at the boundary ----------

class TestArgumentValidation(ServiceCase):
    def refused(self, op, argument, **args):
        r = self.svc.dispatch({"op": op, "args": args})
        self.assertEqual(r["status"], S.INVALID_ARGUMENT, (op, args, r))
        self.assertEqual(r.get("argument"), argument, (op, args, r))
        self.assertEqual(r.get("retry"), "never")
        self.assertEqual(self.be.log, [], "nothing reached the phone")

    def test_an_empty_id_is_invalid_never_treated_as_omitted(self):
        for op in ("answer", "hangup", "audio_flush"):
            self.refused(op, "call_id", call_id="")
        self.refused("send_dtmf", "call_id", digits="12", call_id="")
        self.refused("wait_for_event", "call_id", call_id="")
        self.refused("dial", "call_id", to="owner", call_id="")
        self.refused("send_sms", "request_id", to="owner", text="hi", request_id="")

    def test_ids_are_one_to_64_characters_from_a_safe_set(self):
        self.refused("dial", "call_id", to="owner", call_id="x" * 65)
        for bad in ("has space", "semi;colon", "a/b", "new\nline", "é", "x\x00"):
            self.refused("hangup", "call_id", call_id=bad)
            self.refused("send_sms", "request_id", to="owner", text="hi", request_id=bad)
        for good in ("c1", "page-ab12", "setup-0f", "in-12", "A_b.c-d", "x" * 64):
            r = self.svc.dispatch({"op": "hangup", "args": {"call_id": good}})
            self.assertNotEqual(r["status"], S.INVALID_ARGUMENT, good)

    def test_types_are_checked_and_the_argument_is_named(self):
        self.refused("read_sms", "include_body", include_body="false")
        self.refused("read_sms", "include_body", include_body=1)
        self.refused("read_sms", "count", count="3")
        self.refused("read_sms", "count", count=True)
        self.refused("read_sms", "count", count=2.5)
        self.refused("read_sms", "folder", folder=5)
        self.refused("read_sms", "message_id", message_id="")
        self.refused("read_sms", "message_id", message_id=7)
        self.refused("send_sms", "text", to="owner", text=123, request_id="t1")
        self.refused("send_sms", "to", to=["owner"], text="hi", request_id="t2")
        self.refused("dial", "to", to=5, call_id="t3")
        self.refused("send_dtmf", "digits", digits=123)
        self.refused("send_dtmf", "digits", digits="")
        self.refused("send_dtmf", "digits", digits="1" * 33)
        self.refused("send_dtmf", "digits", digits="12x")
        self.refused("wait_for_event", "types", types="call.active")
        self.refused("wait_for_event", "types", types=[5])
        self.refused("wait_for_event", "since", since="3")
        self.refused("wait_for_event", "since", since=True)
        self.refused("wait_for_event", "since", since=-1)
        self.refused("wait_for_event", "boot_id", boot_id=5)

    def test_a_string_false_never_reads_bodies(self):
        write_cfg(self.cfg, sms_body_access="true")
        self.be.inbox = [{"id": "m1", "sender": OWNER, "size": 3}]
        r = self.svc.dispatch({"op": "read_sms", "args": {"include_body": "false"}})
        self.assertEqual(r["status"], S.INVALID_ARGUMENT)
        self.assertNotIn("'body':", repr(r))

    def test_keypad_digits_accept_the_full_set(self):
        self.assertEqual(self.svc.dispatch({"op": "send_dtmf", "args": {"digits": "0123456789*#ABCD"}})["status"],
                         S.NO_CALL)                       # valid digits, but there is no call


# ---------- 5. one-time code masking ----------

MUST_HIDE = [
    ("482913", "[code hidden]"),
    ("G-482913", "G-[code hidden]"),
    ("Your code: 482 913", "Your code: [code hidden]"),
    ("Votre code de vérification est 482913.", "Votre code de vérification est [code hidden]."),
    ("Tu código es 4829", "Tu código es [code hidden]"),
    ("Ihr Bestätigungscode lautet 48291357", "Ihr Bestätigungscode lautet [code hidden]"),
    ("验证码：482913，请勿泄露", "验证码：[code hidden]，请勿泄露"),
    ("رمز التحقق ٤٨٢٩١٣", "رمز التحقق [code hidden]"),
    ("認証コード 482913 を入力", "認証コード [code hidden] を入力"),
    ("Use 8HX4K2 to log in", "Use [code hidden] to log in"),
    ("AB12CD34 is your key", "[code hidden] is your key"),
    ("Code: 123456. Do not share.", "Code: [code hidden]. Do not share."),
    ("PIN 4829", "PIN [code hidden]"),
    ("G-482913 is your Google verification code", "G-[code hidden] is your Google verification code"),
    ("<#> 482913 is your code", "<#> [code hidden] is your code"),
    ("Your code is 482-913", "Your code is [code hidden]"),
    ("Confirmation 99887766", "Confirmation [code hidden]"),
    ("４８２９１３", "[code hidden]"),
    ("Your one-time code is 482913 and expires in 10 minutes",
     "Your one-time code is [code hidden] and expires in 10 minutes"),
    ("Lunch at 12:30. Your code is 482913.", "Lunch at 12:30. Your code is [code hidden]."),
    # a code next to another number (the second masker showed all of these; the first one hid them)
    ("Your code is 482913, 5 minutes", "Your code is [code hidden], 5 minutes"),
    ("Ihr Code lautet 482913, 5 Minuten gueltig", "Ihr Code lautet [code hidden], 5 Minuten gueltig"),
    ("Your verification code is 482913 120 seconds left", "Your verification code is [code hidden] 120 seconds left"),
    ("Your verification code: 482913 10:30", "Your verification code: [code hidden] 10:30"),
    ("Your login code 482913 12/05", "Your login code [code hidden] 12/05"),
    ("Your backup codes: 4829 1234 5678 9012", "Your backup codes: [code hidden] [code hidden]"),
    ("PIN: 1234, 5678", "PIN: [code hidden], [code hidden]"),
    ("Code 4829 - 5 min", "Code [code hidden] - 5 min"),
    ("Your code is 482913 2026", "Your code is [code hidden] [code hidden]"),
    ("Your code is 123-4567", "Your code is [code hidden]"),
    ("Your code 482913 (5 min)", "Your code [code hidden] (5 min)"),
]

MUST_KEEP = [
    "",
    "Lunch at 12:30 on 11/21, costs $15.50, call 206-555-0100",
    "Total: $1,500.00 charged",
    "Paid 1500 USD today",
    "€4829 received",
    "Meeting 2026-11-30 at 9",
    "Call me at (206) 555-0100",
    "Call +1 206 555 0100",
    "Call 555-0100",
    "See you at 7:45pm",
    "Version 3.14.159 is out",
    "I have 3 apples and 12 pears",
    "Posted 11.30.2026",
    "Time 14:30:15",
    "Card ending 1234567890123456",
    "Rate is 12.5% today",
]


class TestCodeMasking(ServiceCase):
    def hide(self, body):
        fn = getattr(text, "hide_codes", None)
        self.assertIsNotNone(fn, "text has no hide_codes")
        return fn(body)

    def test_a_body_that_is_only_a_code_is_hidden(self):
        for body, want in MUST_HIDE:
            with self.subTest(body=body):
                out, n = self.hide(body)
                self.assertEqual(out, want)
                self.assertGreaterEqual(n, 1)
                self.assertEqual(text.mask_codes(body), want)

    def test_plain_numbers_are_left_alone(self):
        for body in MUST_KEEP:
            with self.subTest(body=body):
                out, n = self.hide(body)
                self.assertEqual((out, n), (body, 0))
                self.assertEqual(text.mask_codes(body), body)

    def test_there_are_enough_real_shaped_cases(self):
        self.assertGreaterEqual(len(MUST_HIDE) + len(MUST_KEEP), 25)

    def test_the_result_says_which_message_was_masked(self):
        write_cfg(self.cfg, sms_body_access="true")
        bodies = {"m1": "482913", "m2": "Lunch at 12:30", "m3": "Votre code est 4829"}
        self.be.inbox = [{"id": k, "sender": OWNER, "size": len(v)} for k, v in bodies.items()]
        self.be.map_get_body = lambda mid: bodies[mid]
        r = self.svc.op_read_sms(include_body=True)
        self.assertEqual(r.get("masking_enabled"), True)
        self.assertNotIn("codes_masked", r)
        by_id = {m["id"]: m for m in r["messages"]}
        self.assertEqual(by_id["m1"]["body"], "[code hidden]")
        self.assertIs(by_id["m1"].get("code_masked"), True)
        self.assertEqual(by_id["m2"]["body"], "Lunch at 12:30")
        self.assertIs(by_id["m2"].get("code_masked"), False)
        self.assertIs(by_id["m3"].get("code_masked"), True)

    def test_with_masking_off_the_text_is_raw_and_the_flags_say_so(self):
        write_cfg(self.cfg, sms_body_access="true", mask_codes="false")
        self.be.inbox = [{"id": "m1", "sender": OWNER, "size": 6}]
        self.be.map_get_body = lambda mid: "482913"
        r = self.svc.op_read_sms(include_body=True)
        self.assertEqual(r["messages"][0]["body"], "482913")
        self.assertIs(r["messages"][0]["code_masked"], False)
        self.assertIs(r.get("masking_enabled"), False)

    def test_metadata_only_reads_say_no_bodies_and_no_masking_claim(self):
        self.be.inbox = [{"id": "m1", "sender": OWNER, "size": 6}]
        r = self.svc.op_read_sms()
        self.assertIs(r.get("bodies_included"), False)
        self.assertIn("masking_enabled", r)
        self.assertNotIn("code_masked", r["messages"][0])

    def test_message_id_reads_exactly_one_message_under_the_same_gates(self):
        self.be.inbox = [{"id": "m1", "sender": OWNER, "size": 6}, {"id": "m2", "sender": OWNER, "size": 6}]
        bodies = {"m1": "482913", "m2": "other"}
        self.be.map_get_body = lambda mid: bodies[mid]
        self.assertEqual(self.svc.op_read_sms(message_id="m2", include_body=True)["rule"], "sms_body_access_off")
        write_cfg(self.cfg, sms_body_access="true")
        r = self.svc.op_read_sms(message_id="m1", include_body=True)
        self.assertEqual([m["id"] for m in r["messages"]], ["m1"])
        self.assertEqual(r["messages"][0]["body"], "[code hidden]")
        r = self.svc.op_read_sms(message_id="m2")
        self.assertEqual([m["id"] for m in r["messages"]], ["m2"])
        self.assertNotIn("body", r["messages"][0])
        r = self.svc.op_read_sms(message_id="nope", include_body=True)
        self.assertEqual((r["status"], r["messages"]), (S.OK, []))


# ---------- 6. one result shape ----------

class TestResultShape(ServiceCase):
    def test_sent_is_gone_a_sent_text_is_ok_with_sent_true(self):
        self.assertFalse(hasattr(S, "SENT"))
        self.assertNotIn("sent", S.ALL)
        r = self.svc.op_send_sms("owner", "hello", "ok1")
        self.assertEqual((r["status"], r.get("sent")), (S.OK, True))
        self.assertNotIn("retry", r)
        self.assertNotIn("note", r)

    def test_not_sent_and_unknown_carry_their_retry_word_and_no_note(self):
        self.be.push_outcome = "error_before_push"
        r = self.svc.op_send_sms("owner", "hi", "n1")
        self.assertEqual((r["status"], r.get("retry")), (S.NOT_SENT, "new_id"))
        self.assertNotIn("note", r)
        self.assertNotIn("sent", r)
        self.be.push_outcome = "timeout"
        r = self.svc.op_send_sms("owner", "hi", "n2")
        self.assertEqual((r["status"], r.get("retry")), (S.UNKNOWN, "inspect"))
        self.assertNotIn("note", r)

    def test_policy_errors_keep_their_explanation(self):
        r = self.svc.op_dial("12a4567", "p1")
        self.assertEqual((r["status"], r.get("rule")), (S.BLOCKED_BY_POLICY, "dial_format"))
        self.assertTrue(r.get("detail"))
        self.assertEqual(r.get("retry"), "never")
        r = self.svc.op_dial("+12065", "p2")
        self.assertEqual(r.get("rule"), "dial_length")
        self.assertIn("7-15", str(r.get("detail")))
        r = self.svc.op_send_sms("12a4567", "hi", "p3")
        self.assertEqual((r.get("rule"), bool(r.get("detail"))), ("dial_format", True))
        self.cfg.chmod(0o644)
        r = self.svc.op_dial("owner", "p4")
        self.assertEqual(r.get("rule"), "no_config")
        self.assertIn("0600", str(r.get("detail")))
        r = self.svc.op_send_sms("owner", "hi", "p5")
        self.assertEqual(r.get("rule"), "no_config")
        self.assertIn("0600", str(r.get("detail")))

    def test_rate_limited_has_its_rule_and_a_wait(self):
        write_cfg(self.cfg, sms_per_hour=1)
        self.assertEqual(self.svc.op_send_sms("owner", "hi", "r1")["status"], S.OK)
        r = self.svc.op_send_sms("owner", "hi", "r2")
        self.assertEqual((r["status"], r.get("rule"), r.get("retry")), (S.RATE_LIMITED, "rate_limited", "wait"))
        self.assertIn("retry_after_s", r)
        self.assertTrue(0 < (r.get("retry_after_s") or 0) <= 3600)
        self.assertEqual(r["limit_per_hour"], 1)
        write_cfg(self.cfg, calls_per_hour=1)
        self.assertEqual(self.svc.op_dial("owner", "r3")["status"], S.OK)
        self.be.drop(next(iter(self.be.calls)))
        time.sleep(0.1)
        r = self.svc.op_dial("owner", "r4")
        self.assertEqual((r["status"], r.get("rule"), r.get("retry")), (S.RATE_LIMITED, "rate_limited", "wait"))
        self.assertIn("retry_after_s", r)
        self.assertTrue((r.get("retry_after_s") or 0) > 0)

    def test_every_result_that_is_not_ok_has_exactly_one_known_retry_word(self):
        words = {"never", "new_id", "same_id", "inspect", "wait"}
        for status in S.ALL - {S.OK}:
            r = S.result(status)
            self.assertIn(r.get("retry"), words, status)
        self.assertNotIn("retry", S.result(S.OK))

    def test_a_duplicate_carries_stored_and_the_retry_that_fits_it(self):
        self.assertEqual(self.svc.op_send_sms("owner", "hi", "dup1")["status"], S.OK)
        d = self.svc.op_send_sms("owner", "hi", "dup1")
        self.assertEqual((d["status"], (d.get("stored") or {}).get("status"), d.get("retry")), (S.DUPLICATE, S.OK, "never"))
        self.be.push_outcome = "timeout"
        self.svc.op_send_sms("owner", "hi", "dup2")
        d = self.svc.op_send_sms("owner", "hi", "dup2")
        self.assertEqual(((d.get("stored") or {}).get("status"), d.get("retry")), (S.UNKNOWN, "inspect"))

    def test_an_unavailable_before_the_key_is_used_may_be_repeated_with_the_same_key(self):
        self.be.calls_fail = True
        r = self.svc.op_dial("owner", "u1")
        self.assertEqual((r["status"], r.get("retry")), (S.UNAVAILABLE, "same_id"))
        self.be.calls_fail = False
        self.assertEqual(self.svc.op_dial("owner", "u1")["status"], S.OK)


# ---------- 7. events and waits ----------

class TestEventsAndWaits(ServiceCase):
    def test_the_bus_filters_by_call_id(self):
        bus = EventBus()
        bus.emit("call.active", call_id="a")
        bus.emit("call.active", call_id="b")
        ev = bus.wait(["call.active"], since=0, timeout=0, call_id="b")
        self.assertEqual(ev["call_id"], "b")
        self.assertIsNone(bus.wait(["call.active"], since=0, timeout=0, call_id="zzz"))

    def test_no_event_is_ok_with_timed_out_and_the_cursor(self):
        r = self.svc.op_wait_for_event(types=["sms.received"], timeout=0.05)
        self.assertEqual((r["status"], r.get("event"), r.get("timed_out")), (S.OK, None, True))
        self.assertEqual(r.get("event_seq"), self.svc.events.latest_seq())
        self.assertNotIn("retry", r)
        r = self.svc.op_wait_for_event(types=["sms.received"], timeout=-5)
        self.assertEqual((r["status"], r.get("timed_out")), (S.OK, True))

    def test_an_event_result_has_its_own_seq_and_is_not_timed_out(self):
        self.svc.events.emit("sms.received", id="m1")
        r = self.svc.op_wait_for_event(types=["sms.received"], since=0, timeout=0)
        self.assertEqual((r["status"], (r.get("event") or {}).get("id")), (S.OK, "m1"))
        self.assertEqual(r.get("event_seq"), (r.get("event") or {}).get("seq"))
        self.assertFalse(r.get("timed_out"))

    def test_the_wait_filters_by_call_id(self):
        self.svc.events.emit("call.active", call_id="a1")
        self.svc.events.emit("call.active", call_id="b1")
        r = self.svc.op_wait_for_event(types=["call.active"], since=0, timeout=0, call_id="b1")
        self.assertEqual((r.get("event") or {}).get("call_id"), "b1")
        r = self.svc.op_wait_for_event(types=["call.active"], since=0, timeout=0, call_id="c1")
        self.assertIsNone(r.get("event"))

    def test_the_timeout_cursor_is_read_under_the_event_lock(self):
        """An event that lands right after the wait gave up must still be seen by a client that resumes from
        the returned cursor. The wait is wrapped so that one matching event arrives just after it returns, as in
        the race; a cursor read separately afterwards would already count that event as seen."""
        bus, fired = self.svc.events, []

        def late(fn):
            def wrapped(*a, **k):
                res = fn(*a, **k)
                if not fired:
                    fired.append(bus.emit("sms.received", id="late"))
                return res
            return wrapped
        bus.wait = late(bus.wait)
        if hasattr(bus, "wait_cursor"):
            bus.wait_cursor = late(bus.wait_cursor)
        r = self.svc.op_wait_for_event(types=["sms.received"], timeout=0.05)
        self.assertTrue(r.get("timed_out"))
        self.assertEqual(len(fired), 1, "the wait ran")
        again = self.svc.op_wait_for_event(types=["sms.received"], since=r["event_seq"], timeout=0)
        self.assertEqual((again.get("event") or {}).get("id"), "late")

    def test_an_expired_cursor_is_reported_not_skipped(self):
        bus = EventBus(keep=3)
        for i in range(6):
            bus.emit("call.active", call_id=f"c{i}")
        ev, cursor, expired = bus.wait_cursor(["call.active"], since=1, timeout=0)
        self.assertTrue(expired)
        self.assertEqual(cursor, 6)
        ev, cursor, expired = bus.wait_cursor(["call.active"], since=4, timeout=0)
        self.assertFalse(expired)
        self.assertEqual(ev["seq"], 5)
        ev, cursor, expired = bus.wait_cursor(["call.active"], since=99, timeout=0)   # from a longer-lived service
        self.assertTrue(expired)
        self.assertEqual(cursor, 6)

    def test_the_wait_reports_an_expired_cursor_and_a_changed_boot(self):
        self.svc.events.emit("call.active", call_id="a")
        r = self.svc.op_wait_for_event(types=["call.active"], since=500, timeout=0)
        self.assertEqual((r["status"], r.get("cursor_expired"), r.get("event")), (S.OK, True, None))
        self.assertEqual(r.get("event_seq"), self.svc.events.latest_seq())
        r = self.svc.op_wait_for_event(types=["call.active"], since=0, timeout=0, boot_id="old-boot")
        self.assertIs(r.get("cursor_expired"), True)
        self.assertIs(r.get("boot_changed"), True)
        self.assertEqual(r.get("boot_id"), self.svc.boot_id)
        r = self.svc.op_wait_for_event(types=["call.active"], since=0, timeout=0, boot_id=self.svc.boot_id)
        self.assertEqual((r.get("event") or {}).get("call_id"), "a")
        self.assertFalse(r.get("cursor_expired"))

    def test_dial_returns_the_cursor_from_before_the_action(self):
        before = self.svc.events.latest_seq()
        r = self.svc.op_dial("owner", "e1")
        self.assertEqual(r["status"], S.OK)
        self.assertEqual(r.get("event_seq"), before)
        w = self.svc.op_wait_for_event(types=["call.dialing", "call.alerting", "call.active"],
                                       since=r["event_seq"], timeout=0, call_id="e1")
        self.assertEqual((w.get("event") or {}).get("call_id"), "e1", "the first event of the call is not missed")
        d = self.svc.op_dial("owner", "e1")
        self.assertEqual(d["stored"].get("event_seq"), before)


# ---------- 8. status: recent calls and contacts ----------

class TestStatusHistoryAndContacts(ServiceCase):
    def test_one_implementation_of_the_call_history(self):
        from sparephone import calllog, statuspage
        self.assertIs(statuspage.CallLog, calllog.CallLog)

    def test_recent_calls_are_number_free_and_age_stamped(self):
        self.assertEqual(self.svc.op_status()["recent_calls"], [])
        self.svc.op_dial("owner", "h1")
        path = next(iter(self.be.calls))
        self.be.set_state(path, "active")
        self.svc.events.wait(["call.active"], since=0, timeout=2)
        self.svc.op_hangup()
        self.svc.events.wait(["call.ended"], since=0, timeout=2)
        calls = self.svc.op_status()["recent_calls"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(calls[0]), {"direction", "result", "duration_s", "who", "age_s"})
        self.assertEqual((calls[0]["direction"], calls[0]["who"]), ("out", "owner"))
        self.assertIn(calls[0]["result"], ("completed", "no_answer"))
        self.assertGreaterEqual(calls[0]["age_s"], 0)
        self.assertNotIn(OWNER, repr(calls))

    def test_an_unknown_caller_is_labelled_unknown_and_only_five_are_kept(self):
        for i in range(7):
            cid = f"in-{i}"
            self.svc.events.emit("call.incoming", call_id=cid, caller_is_owner=False, caller_hidden=False)
            self.svc.events.emit("call.ended", call_id=cid, ours=False)
        calls = self.svc.op_status()["recent_calls"]
        self.assertEqual(len(calls), 5)
        self.assertEqual({c["who"] for c in calls}, {"unknown"})
        self.assertEqual({c["result"] for c in calls}, {"missed"})

    def test_contacts_lists_names_never_numbers(self):
        self.assertEqual(self.svc.op_status()["contacts"], [])
        cfg_with_contacts(self.cfg, {"pharmacy": PHARMACY, "dr-lee": "+12065550143"}, ["owner", "pharmacy"])
        st = self.svc.op_status()
        self.assertEqual(st.get("contacts"), ["dr-lee", "pharmacy"])
        self.assertNotIn("12065550142", repr(st))
        self.assertNotIn("12065550143", repr(st))


# ---------- 9. contacts ----------

def cfg_with_contacts(path, contacts, allowlist):
    write_cfg(path, allowlist=json.dumps(allowlist))
    with open(path, "a") as f:
        f.write("\n[contacts]\n" + "".join(f'{k} = "{v}"\n' for k, v in contacts.items()))
    os.chmod(path, 0o600)


class TestContacts(ServiceCase):
    def test_a_contact_name_resolves_like_owner_and_dials(self):
        cfg_with_contacts(self.cfg, {"pharmacy": PHARMACY}, ["owner", "pharmacy"])
        cfg = policy.load_config(self.cfg)
        self.assertTrue(cfg.loaded, cfg.problem)
        self.assertEqual(cfg.resolve("pharmacy"), PHARMACY)
        self.assertEqual(cfg.resolve(PHARMACY), PHARMACY, "the number itself passes the same check")
        r = self.svc.op_dial("pharmacy", "ct1")
        self.assertEqual(r["status"], S.OK, r)
        self.assertIn(("dial", PHARMACY), self.be.log)
        self.assertNotIn("12065550142", repr(r))

    def test_a_contact_is_reachable_only_when_it_is_on_the_allowlist(self):
        cfg_with_contacts(self.cfg, {"pharmacy": PHARMACY}, ["owner"])
        cfg = policy.load_config(self.cfg)
        self.assertTrue(cfg.loaded, cfg.problem)
        with self.assertRaises(policy.PolicyError) as cm:
            cfg.resolve("pharmacy")
        self.assertEqual(cm.exception.rule, "not_on_allowlist")
        r = self.svc.op_dial("pharmacy", "ct2")
        self.assertEqual((r["status"], r.get("rule")), (S.BLOCKED_BY_POLICY, "not_on_allowlist"))
        self.assertFalse(any(a[0] == "dial" for a in self.be.log))

    def test_a_contact_name_that_is_not_defined_is_refused_with_a_hint(self):
        cfg_with_contacts(self.cfg, {"pharmacy": PHARMACY}, ["owner", "pharmacy"])
        r = self.svc.op_dial("pharmcy", "ct3")
        self.assertEqual((r["status"], r.get("rule")), (S.BLOCKED_BY_POLICY, "dial_format"))
        self.assertTrue(r.get("detail"))

    def test_bad_contact_names_and_numbers_make_the_config_invalid(self):
        for name in ("owner", "OWNER", "has space", "a.b", "x" * 33, "12345", "-", "é"):
            with self.subTest(name=name):
                cfg_with_contacts(self.cfg, {name: PHARMACY}, ["owner"])
                self.assertFalse(policy.load_config(self.cfg).loaded)
        for number in ("911", "abc", "+12065", ""):
            with self.subTest(number=number):
                cfg_with_contacts(self.cfg, {"pharmacy": number}, ["owner"])
                self.assertFalse(policy.load_config(self.cfg).loaded)
        cfg_with_contacts(self.cfg, {"a-b_9": PHARMACY, "X": "+12065550143"}, ["owner"])
        self.assertTrue(policy.load_config(self.cfg).loaded)
        write_cfg(self.cfg, allowlist='["owner", "ghost"]')
        self.assertFalse(policy.load_config(self.cfg).loaded)

    def test_a_text_to_a_contact_works_and_a_text_from_one_is_known(self):
        cfg_with_contacts(self.cfg, {"pharmacy": PHARMACY}, ["owner", "pharmacy"])
        r = self.svc.op_send_sms("pharmacy", "hello", "ct4")
        self.assertEqual((r["status"], r.get("sent")), (S.OK, True))
        self.be.inbox = [{"id": "m1", "sender": PHARMACY, "size": 3}]
        msg = self.svc.op_read_sms()["messages"][0]
        self.assertTrue(msg["sender_known"])
        self.assertFalse(msg["sender_is_owner"])    # a contact, not the owner

    def test_no_number_in_any_result_or_log_line(self):
        records = []

        class H(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        h = H(logging.DEBUG)
        root = logging.getLogger()
        old = root.level
        root.addHandler(h)
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(h), root.setLevel(old)))
        cfg_with_contacts(self.cfg, {"pharmacy": PHARMACY}, ["owner", "pharmacy"])
        results = [self.svc.op_dial("pharmacy", "ct5"), self.svc.op_hangup(),
                   self.svc.op_send_sms("pharmacy", "hello", "ct6"), self.svc.op_send_sms(STRANGER, "x", "ct7"),
                   self.svc.op_status(), self.svc.op_dial(PHARMACY, "ct8")]
        blob = repr(results) + "\n".join(records)
        for number in ("12065550142", "12065550100", "12065550199"):
            self.assertNotIn(number, blob)


class TestAKeyKeepsItsTwentyFourHours(unittest.TestCase):
    def test_recording_the_result_does_not_restart_the_clock(self):
        now = [1000.0]
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(Path(d) / "ledger.json", clock=lambda: now[0])
            self.assertTrue(ledger.claim("dial:k1"))
            now[0] += 3600
            ledger.record("dial:k1", {"status": "ok"})
            entry = ledger.entry("dial:k1")
            self.assertIsNotNone(entry)
            self.assertEqual(entry[1], Ledger.TTL - 3600, "the key was claimed an hour ago; its day does not restart")
            now[0] += Ledger.TTL - 3600
            self.assertIsNone(ledger.entry("dial:k1"), "24 hours after the claim the key is forgotten")


# ---------- 10. init-config never replaces a live policy ----------

class TestCreateConfig(unittest.TestCase):
    def test_create_is_create_only_and_atomic(self):
        create = getattr(policy, "create_config", None)
        self.assertIsNotNone(create, "policy has no create_config")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "config.toml"
            create(p, OWNER, calls_per_hour=0, sms_per_hour=0)
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
            cfg = policy.load_config(p)
            self.assertTrue(cfg.loaded, cfg.problem)
            self.assertEqual((cfg.calls_per_hour, cfg.sms_per_hour), (0, 0))
            before = p.read_bytes()
            with self.assertRaises(policy.PolicyError) as cm:
                create(p, "+12065550177")
            self.assertEqual(cm.exception.rule, "config_exists")
            self.assertTrue(cm.exception.detail)
            self.assertEqual(p.read_bytes(), before, "the live policy is untouched")
            self.assertEqual(sorted(x.name for x in p.parent.iterdir()), ["config.toml"], "no temp file left")

    def test_create_refuses_any_existing_entry_even_a_broken_one(self):
        create = getattr(policy, "create_config", None)
        self.assertIsNotNone(create, "policy has no create_config")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text("this is not toml = = =")
            with self.assertRaises(policy.PolicyError):
                create(p, OWNER)
            self.assertEqual(p.read_text(), "this is not toml = = =")
            q = Path(d) / "link.toml"
            q.symlink_to(Path(d) / "nowhere.toml")
            with self.assertRaises(policy.PolicyError):
                create(q, OWNER)

    def test_two_racing_creators_one_wins(self):
        create = getattr(policy, "create_config", None)
        self.assertIsNotNone(create, "policy has no create_config")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            wins, losses = [], []

            def go(n):
                try:
                    create(p, f"+1206555017{n}")
                    wins.append(n)
                except policy.PolicyError:
                    losses.append(n)
            ts = [threading.Thread(target=go, args=(n,)) for n in range(5)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
            self.assertEqual((len(wins), len(losses)), (1, 4))
            self.assertTrue(policy.load_config(p).loaded)

    def test_the_racing_creators_all_pass_the_exists_check_and_the_link_still_lets_one_win(self):
        """Every thread gets past the early existence check before any of them writes, so the atomic link is the only
        thing left that can keep a second config from replacing the first."""
        barrier = threading.Barrier(5, timeout=10)
        real = os.path.lexists

        def lexists(path):
            answer = real(path)
            barrier.wait()
            return answer
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            wins, losses = [], []

            def go(n):
                try:
                    policy.create_config(p, f"+1206555017{n}")
                    wins.append(n)
                except policy.PolicyError:
                    losses.append(n)
            with mock.patch.object(policy.os.path, "lexists", lexists):
                ts = [threading.Thread(target=go, args=(n,)) for n in range(5)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(15)
            self.assertEqual((len(wins), len(losses)), (1, 4))
            self.assertEqual(policy.load_config(p).owner, f"+1206555017{wins[0]}" if wins else None)

    def test_write_config_still_replaces_for_callers_that_mean_it(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            policy.write_config(p, OWNER)
            policy.write_config(p, "+12065550177", calls_per_hour=2)
            cfg = policy.load_config(p)
            self.assertEqual((cfg.owner, cfg.calls_per_hour), ("+12065550177", 2))


if __name__ == "__main__":
    unittest.main()
