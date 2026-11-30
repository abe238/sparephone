"""MCP stdio front, in process, against a fake service that returns contract-shaped results: the tool
contract, result shaping, failure classification, validation and the loop's robustness. The subprocess
tests are in test_mcp_stdio.py."""
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import client, events, mcp_server as M  # noqa: E402


def rpc(mid, method, params=None):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def tool(mid, name, args=None):
    return rpc(mid, "tools/call", {"name": name, "arguments": args or {}})


def server(request=None, version="2025-11-25"):
    s = M.Server(request=request or (lambda op, args: {"status": "ok"}))
    s.handle(rpc(0, "initialize", {"protocolVersion": version}))
    return s


def text_of(resp):
    return json.loads(resp["result"]["content"][0]["text"])


class TestResultShape(unittest.TestCase):
    def call(self, res, name="phone_dial", args=None, version="2025-11-25"):
        s = server(lambda op, a: res, version)
        return s.handle(tool(1, name, args or {"call_id": "k1"}))["result"]

    def body(self, *a, **kw):
        return json.loads(self.call(*a, **kw)["content"][0]["text"])

    def test_text_is_pure_json_and_structured_content_is_the_same_object(self):
        r = self.call({"status": "ok", "call_id": "k1", "event_seq": 3})
        self.assertTrue(r["content"][0]["text"].startswith("{"))
        self.assertEqual(json.loads(r["content"][0]["text"]), r["structuredContent"])
        self.assertEqual(r["structuredContent"]["event_seq"], 3)
        old = self.call({"status": "ok"}, version="2025-03-26")          # before structuredContent existed
        self.assertNotIn("structuredContent", old)
        self.assertEqual(json.loads(old["content"][0]["text"]), {"status": "ok"})

    def test_is_error_is_true_exactly_for_the_failing_statuses(self):
        for st in ("error", "unavailable", "invalid_argument", "timeout", "unknown", "blocked_by_policy",
                   "rate_limited", "not_sent"):
            self.assertTrue(self.call({"status": st, "retry": "never"})["isError"], st)
        self.assertFalse(self.call({"status": "ok"})["isError"])

    def test_a_duplicate_is_as_bad_as_the_result_it_stands_for(self):
        ok = self.call({"status": "duplicate", "stored": {"status": "ok", "call_id": "k1"}})
        self.assertFalse(ok["isError"])
        for stored in ({"status": "unknown"}, {"status": "blocked_by_policy", "rule": "not_on_allowlist"},
                       {"status": "not_sent"}, None, {}):
            r = self.call({"status": "duplicate", "stored": stored})
            self.assertTrue(r["isError"], stored)
            self.assertEqual(json.loads(r["content"][0]["text"]).get("stored"), stored)      # the outcome is shown

    def test_an_empty_wait_is_not_an_error_and_a_wait_that_ran_out_of_time_is(self):
        empty = self.call({"status": "ok", "event": None, "timed_out": True, "event_seq": 9},
                          "phone_wait_for_event", {})
        self.assertFalse(empty["isError"])
        lost = self.call({"status": "timeout", "retry": "inspect"}, "phone_hangup", {})
        self.assertTrue(lost["isError"])

    def test_every_result_shape_fits_the_tools_output_schema(self):
        shapes = [{"status": "duplicate", "stored": None}, {"status": "duplicate", "stored": {"status": "ok"}},
                  {"status": "no_call"}, {"status": "sent"}, {"status": "timeout", "event_seq": 3},
                  {"status": "rate_limited", "retry_after_s": 12.5, "rule": "rate_limited"}, "garbage", None]
        for name in M.BY_NAME:
            for shape in shapes:
                res = json.loads(self.call(shape, name, {"call_id": "a", "request_id": "b", "text": "x",
                                                         "digits": "1"}) ["content"][0]["text"])
                self.assertIsNone(M.validate(M.BY_NAME[name]["outputSchema"], res), (name, shape, res))

    def test_every_non_ok_result_says_what_to_do_next(self):
        for st in M.STATUS_WORDS[1:]:
            self.assertIn(self.body({"status": st})["retry"], M.RETRY_WORDS, st)
        keep = self.body({"status": "rate_limited", "retry": "wait", "retry_after_s": 60})
        self.assertEqual((keep["retry"], keep["retry_after_s"]), ("wait", 60))
        self.assertEqual(self.body({"status": "error", "retry": "maybe"})["retry"], "inspect")

    def test_a_status_outside_the_contract_becomes_error_and_keeps_its_word_as_the_rule(self):
        res = self.body({"status": "no_call", "detail": "no owned call"})
        self.assertEqual((res["status"], res["rule"], res["detail"]), ("error", "no_call", "no owned call"))
        self.assertIn(res["retry"], M.RETRY_WORDS)

    def test_a_timeout_from_the_service_is_kept_as_it_is(self):
        # Outcome unknown, with a retry word: it is never turned into an empty wait.
        for name in ("phone_hangup", "phone_wait_for_event"):
            self.assertEqual(self.body({"status": "timeout", "retry": "inspect"}, name, {})["status"], "timeout")


class TestFailures(unittest.TestCase):
    def run_down(self, name, args, message, kind=None):
        calls = []
        kind = kind or (client.ConnectFailed if "not reachable" in message else client.ReplyLost)

        def down(op, a):
            calls.append(op)
            raise kind(message)
        r = server(down).handle(tool(1, name, args))["result"]
        return json.loads(r["content"][0]["text"]), r["isError"], calls

    def test_a_mutating_call_dropped_midway_is_unknown_inspect_and_never_replayed(self):
        for msg in ("connection closed before a reply", "no reply before the client timeout",
                    "bad reply before a reply could be read"):
            res, err, calls = self.run_down("phone_send_sms", {"text": "x", "request_id": "r"}, msg)
            self.assertEqual((res["status"], res["retry"], err), ("unknown", "inspect", True), msg)
            self.assertEqual(calls, ["send_sms"], msg)

    def test_a_service_that_was_never_reached_is_unavailable_and_safe_to_repeat(self):
        res, err, _ = self.run_down("phone_dial", {"call_id": "k"}, "sparephoned not reachable: No such file")
        self.assertEqual((res["status"], res["retry"], err), ("unavailable", "same_id", True))
        res, _, _ = self.run_down("phone_read_sms", {}, "sparephoned not reachable: refused")
        self.assertEqual((res["status"], res["retry"]), ("unavailable", "wait"))
        self.assertNotIn("No such file", json.dumps(res))      # no paths or system text in what an agent sees

    def test_the_answer_is_exactly_what_client_classify_failure_says(self):
        for kind, name, args in ((client.ConnectFailed, "phone_dial", {"call_id": "k"}),
                                 (client.ReplyLost, "phone_dial", {"call_id": "k"}),
                                 (client.ReplyLost, "phone_read_sms", {})):
            with self.subTest(kind=kind.__name__, tool=name):
                res, _, _ = self.run_down(name, args, "x", kind)
                want = client.classify_failure(kind("x"), name == "phone_dial")
                self.assertEqual({k: res.get(k) for k in want}, want)

    def test_a_read_only_call_that_failed_is_unavailable_not_unknown(self):
        res, _, _ = self.run_down("phone_read_sms", {}, "connection closed before a reply")
        self.assertEqual((res["status"], res["retry"]), ("unavailable", "wait"))


class TestDescriptors(unittest.TestCase):
    def test_eight_tools_in_a_fixed_order(self):
        self.assertEqual([t["name"] for t in M.TOOLS], [
            "phone_status", "phone_dial", "phone_answer", "phone_hangup", "phone_send_dtmf",
            "phone_send_sms", "phone_read_sms", "phone_wait_for_event"])
        self.assertFalse(any("approve" in t["name"] for t in M.TOOLS))

    def test_descriptions_are_at_most_three_short_sentences_without_the_old_promise(self):
        for t in M.TOOLS:
            d = t["description"]
            self.assertLessEqual(len(re.findall(r"[.!?](?:\s|$)", d)), 3, d)
            self.assertLessEqual(len(d), 260, d)
            self.assertNotIn("never dials again", d)
        self.assertIn("a repeated key within 24 hours never acts twice", M.BY_NAME["phone_dial"]["description"])
        self.assertIn("a repeated key within 24 hours never acts twice", M.BY_NAME["phone_send_sms"]["description"])

    def test_event_enum_is_derived_from_the_event_module(self):
        enum = M.BY_NAME["phone_wait_for_event"]["inputSchema"]["properties"]["types"]["items"]["enum"]
        self.assertEqual(sorted(enum), sorted(events.TYPES))
        self.assertEqual(len(enum), len(set(enum)))
        self.assertIn("call.foreign", enum)       # one the old description never listed

    def test_the_text_limit_matches_the_service_and_the_server_imports_no_policy(self):
        from sparephone import text
        self.assertEqual(M.MAX_SMS_CHARS, text.MAX_SMS_CHARS)
        self.assertEqual(M.BY_NAME["phone_send_sms"]["inputSchema"]["properties"]["text"]["maxLength"],
                         text.MAX_SMS_CHARS)
        src = (ROOT / "sparephone" / "mcp_server.py").read_text()
        self.assertNotRegex(src, r"(?m)^(from \.(text|policy)|import tomllib)")

    def test_schemas_carry_the_limits_of_the_contract(self):
        props = lambda n: M.BY_NAME[n]["inputSchema"]["properties"]            # noqa: E731
        for name, field in (("phone_dial", "call_id"), ("phone_send_sms", "request_id"), ("phone_hangup", "call_id"),
                            ("phone_answer", "call_id"), ("phone_send_dtmf", "call_id"),
                            ("phone_read_sms", "message_id"), ("phone_wait_for_event", "call_id")):
            self.assertEqual((props(name)[field]["minLength"], props(name)[field]["maxLength"]), (1, 64), (name, field))
        self.assertEqual(M.BY_NAME["phone_dial"]["inputSchema"]["required"], ["call_id"])
        self.assertEqual(M.BY_NAME["phone_send_sms"]["inputSchema"]["required"], ["text", "request_id"])
        self.assertEqual(M.BY_NAME["phone_send_dtmf"]["inputSchema"]["required"], ["digits"])
        self.assertEqual(props("phone_send_dtmf")["digits"]["pattern"], "^[0-9*#A-D]{1,32}$")
        for t in M.TOOLS:
            self.assertIs(t["inputSchema"]["additionalProperties"], False, t["name"])

    def test_annotations_say_what_each_tool_does(self):
        a = {t["name"]: t["annotations"] for t in M.TOOLS}
        for name in ("phone_status", "phone_read_sms", "phone_wait_for_event"):
            self.assertIs(a[name]["readOnlyHint"], True, name)
            self.assertNotIn("destructiveHint", a[name])
        for name in ("phone_dial", "phone_answer", "phone_hangup", "phone_send_dtmf", "phone_send_sms"):
            self.assertIs(a[name]["readOnlyHint"], False, name)
            self.assertEqual({"destructiveHint", "idempotentHint", "openWorldHint"} - set(a[name]), set(), name)
            self.assertIs(a[name]["openWorldHint"], True, name)           # they reach people outside
        # keyed tools are idempotent (a repeated key acts once); tones are not: each call plays them again
        self.assertIs(a["phone_dial"]["idempotentHint"], True)
        self.assertIs(a["phone_send_sms"]["idempotentHint"], True)
        self.assertIs(a["phone_send_dtmf"]["idempotentHint"], False)
        # answering with no call_id takes whatever rings next, so a retry can pick up a different call
        self.assertIs(a["phone_answer"]["idempotentHint"], False)
        # texts and caller events come from outside: the honest value is the open world
        for name in ("phone_read_sms", "phone_wait_for_event"):
            self.assertIs(a[name]["openWorldHint"], True, name)
        self.assertIs(a["phone_status"]["openWorldHint"], False)
        self.assertIs(a["phone_hangup"]["destructiveHint"], True)         # it ends something that cannot resume
        self.assertIs(a["phone_send_sms"]["destructiveHint"], False)

    def test_examples_fit_their_own_schemas(self):
        for t in M.TOOLS:
            args, result = t["example"]
            self.assertIsNone(M.validate(t["inputSchema"], args), t["name"])
            self.assertIsNone(M.validate(t["outputSchema"], result), t["name"])
            self.assertIn(result["status"], M.STATUS_WORDS)


class TestValidator(unittest.TestCase):
    def bad(self, name, args):
        return M.validate(M.BY_NAME[name]["inputSchema"], args)

    def test_types_are_checked_not_truthiness(self):
        for v in ("false", "true", 0, 1, None, [], "", "no"):
            self.assertEqual(self.bad("phone_read_sms", {"include_body": v})[0], "include_body", repr(v))
        self.assertIsNone(self.bad("phone_read_sms", {"include_body": False}))
        self.assertEqual(self.bad("phone_read_sms", {"count": True})[0], "count")      # bool is not a number
        self.assertEqual(self.bad("phone_read_sms", {"count": 2.5})[0], "count")
        self.assertIsNone(self.bad("phone_read_sms", {"count": 3.0}))
        self.assertEqual(self.bad("phone_wait_for_event", {"timeout": float("nan")})[0], "timeout")
        self.assertEqual(self.bad("phone_wait_for_event", {"types": ["call.active", "call.active"]})[0], "types")

    def test_ids_and_digits(self):
        self.assertEqual(self.bad("phone_dial", {"call_id": ""})[0], "call_id")
        self.assertEqual(self.bad("phone_dial", {"call_id": 7})[0], "call_id")
        self.assertIsNone(self.bad("phone_dial", {"call_id": "a" * 64}))
        self.assertEqual(self.bad("phone_send_dtmf", {"digits": "12\n"})[0], "digits")
        self.assertEqual(self.bad("phone_send_dtmf", {"digits": "1e"})[0], "digits")
        self.assertIsNone(self.bad("phone_send_dtmf", {"digits": "0123456789*#ABCD"}))

    def test_a_tool_call_with_a_bad_argument_never_reaches_the_service(self):
        calls = []
        s = server(lambda op, a: calls.append(op) or {"status": "ok"})
        r = s.handle(tool(1, "phone_read_sms", {"include_body": "false"}))["result"]
        res = json.loads(r["content"][0]["text"])
        self.assertEqual((res["status"], res.get("argument"), r["isError"]), ("invalid_argument", "include_body", True))
        self.assertNotIn("field", res, "one name for the bad argument, the same as the service uses")
        self.assertEqual(calls, [])


class TestDispatch(unittest.TestCase):
    def test_unknown_tool_and_bad_params_are_protocol_errors(self):
        s = server()
        for name in (["phone_dial"], {"x": 1}, 7, None, True, "nope"):
            r = s.handle(rpc(20, "tools/call", {"name": name, "arguments": {"call_id": "x"}}))
            self.assertEqual((r["id"], r["error"]["code"]), (20, -32602), repr(name))
        self.assertEqual(s.handle(rpc(21, "tools/call", [1]))["error"]["code"], -32602)
        self.assertEqual(s.handle(rpc(22, "tools/call", {"name": "phone_status", "arguments": [1]}))["error"]["code"],
                         -32602)
        self.assertEqual(s.handle(rpc(23, "bogus"))["error"]["code"], -32601)
        self.assertEqual(s.handle({"jsonrpc": "2.0", "id": 24, "method": ["tools/call"]})["error"]["code"], -32601)
        self.assertIsNone(s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_an_unknown_protocol_version_is_answered_with_one_we_have(self):
        s = M.Server(request=lambda op, a: {"status": "ok"})
        for asked in ("1999-01-01", ["2024-11-05"], None, "2026-07-28"):
            r = s.handle(rpc(1, "initialize", {"protocolVersion": asked}))
            self.assertEqual(r["result"]["protocolVersion"], M.DEFAULT_PROTOCOL, asked)

    def test_a_request_cancelled_while_it_runs_gets_no_reply(self):
        gate = threading.Event()

        def slow(op, a):
            gate.wait(10)
            return {"status": "ok"}
        out = io.StringIO()
        s = M.Server(request=slow)
        s.out = out
        s.handle(rpc(0, "initialize", {}))
        try:
            s.dispatch(tool(5, "phone_hangup"))
            s.dispatch({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}})
        finally:
            gate.set()
            s.drain(5)
        self.assertEqual(out.getvalue(), "", "the cancelled call is answered with nothing")

    def test_a_cancel_for_a_request_that_is_not_running_is_forgotten(self):
        """A stale cancel must not swallow the reply to a later request that reuses the id."""
        out = io.StringIO()
        s = M.Server(request=lambda op, a: {"status": "ok"})
        s.out = out
        s.dispatch({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
        s.dispatch(rpc(9, "ping"))
        self.assertEqual([json.loads(x)["id"] for x in out.getvalue().splitlines()], [9])

    def test_too_many_requests_in_flight_are_refused_not_queued(self):
        gate = threading.Event()

        def slow(op, a):
            gate.wait(10)
            return {"status": "ok"}
        out = io.StringIO()
        s = M.Server(request=slow)
        s.out = out
        s.handle(rpc(0, "initialize", {}))
        try:
            for i in range(M.MAX_IN_FLIGHT + 1):
                s.dispatch(tool(100 + i, "phone_hangup"))
            replies = [json.loads(x) for x in out.getvalue().splitlines()]
            self.assertEqual(len(replies), 1)
            res = json.loads(replies[0]["result"]["content"][0]["text"])
            self.assertEqual((res["status"], res["rule"], res["retry"]), ("unavailable", "too_many_requests", "wait"))
            self.assertEqual(replies[0]["result"]["structuredContent"], res)       # same shape as any other result
            self.assertIsNone(M.validate(M.BY_NAME["phone_hangup"]["outputSchema"], res))
        finally:
            gate.set()
            s.drain(5)


class TestLoop(unittest.TestCase):
    """serve() with real lines. A recorder stands in for the service."""
    PING = '{"jsonrpc": "2.0", "id": %d, "method": "ping"}\n'

    def run_lines(self, data, request=None):
        out = io.StringIO()
        s = M.Server(request=request or (lambda op, a: {"status": "ok"}))
        stdin = io.TextIOWrapper(io.BytesIO(data if isinstance(data, bytes) else data.encode()), encoding="utf-8")
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(s.serve(stdin, out), 0)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_a_crash_is_answered_without_quoting_the_request_and_serving_goes_on(self):
        marker = "MARKER-from-the-request"
        real = M.Server.route

        def route(self, msg):
            if msg.get("method") == "boom":
                raise RuntimeError(marker)
            return real(self, msg)
        text = "".join(json.dumps(m) + "\n" for m in (
            {"jsonrpc": "2.0", "id": 30, "method": "boom"}, {"jsonrpc": "2.0", "method": "boom"},
            {"jsonrpc": "2.0", "id": 31, "method": "ping"}))
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(M.Server, "route", route), mock.patch.object(sys, "stderr", err):
            M.Server().serve(io.StringIO(text), out)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(len(replies), 2)
        self.assertEqual((replies[0]["id"], replies[0]["error"]["code"]), (30, -32603))
        self.assertNotIn(marker, json.dumps(replies) + err.getvalue())
        self.assertEqual((replies[1]["id"], replies[1]["result"]), (31, {}))

    def test_deeply_nested_lines_and_ids_do_not_end_the_loop(self):
        deep = "[" * 100000 + "]" * 100000 + "\n"
        replies = self.run_lines(self.PING % 50 + deep + self.PING % 51)
        # What the deep line gets depends on the interpreter (-32700 where it cannot be parsed; a list that is
        # no request before initialize otherwise). What must hold: the loop goes on and the pings are answered.
        self.assertEqual([r["id"] for r in replies if r["id"] is not None], [50, 51])
        deep_id = '{"a":' * 30000 + "1" + "}" * 30000
        lines = (self.PING % 60 + '{"jsonrpc": "2.0", "method": "ping", "id": ' + deep_id + "}\n"
                 + '{"jsonrpc": "2.0", "method": "ping", "id": [1]}\n' + self.PING % 61)
        replies = self.run_lines(lines)
        self.assertEqual([r["id"] for r in replies], [60, None, None, 61])
        self.assertIn(replies[1]["error"]["code"], (-32600, -32700))
        self.assertEqual(replies[2]["error"]["code"], -32600)

    def test_true_false_and_non_finite_numbers_are_not_ids(self):
        seen = []

        def request(op, a):
            seen.append(op)
            return {"status": "ok"}
        lines = (self.PING % 70
                 + '{"jsonrpc": "2.0", "method": "tools/call", "id": true, "params": {"name": "phone_hangup"}}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": false}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": NaN}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": Infinity}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": 1.5}\n' + self.PING % 71)
        replies = self.run_lines(lines, request)
        self.assertEqual([r["id"] for r in replies], [70, None, None, None, None, 1.5, 71])
        for r in replies[1:5]:
            self.assertEqual(r["error"]["code"], -32600)
        self.assertEqual(seen, [])                 # the tools/call with id true never ran

    def test_a_reply_that_cannot_be_written_is_answered_and_serving_goes_on(self):
        out = io.StringIO()
        s = M.Server()
        s.out = out
        with mock.patch.object(sys, "stderr", io.StringIO()):
            s.write({"jsonrpc": "2.0", "id": 65, "result": {"x": {1, 2}}})       # a set: not JSON
            s.write({"jsonrpc": "2.0", "id": 66, "result": {}})
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual((replies[0]["id"], replies[0]["error"]["code"]), (None, -32603))
        self.assertEqual(replies[1]["id"], 66)

    def test_bytes_that_are_not_utf8_are_refused_whole(self):
        data = ((self.PING % 70).encode() + b"\xff\xfe\n"
                + b'{"jsonrpc": "2.0", "id": 71, "method": "ping", "params": {"x": "a\xffb"}}\n'
                + (self.PING % 72).encode())
        out = io.StringIO()
        with mock.patch.object(sys, "stderr", io.StringIO()):
            M.Server().serve(io.BytesIO(data), out)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [70, None, None, 72])
        self.assertEqual([r["error"]["code"] for r in replies[1:3]], [-32700, -32700])

    def test_replies_are_whole_lines_even_when_many_threads_write(self):
        out = io.StringIO()
        s = M.Server()
        s.out = out
        threads = [threading.Thread(target=s.write, args=({"jsonrpc": "2.0", "id": i, "result": {"pad": "x" * 500}},))
                   for i in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        lines = out.getvalue().splitlines()
        self.assertEqual(sorted(json.loads(x)["id"] for x in lines), list(range(40)))


class TestSimGate(unittest.TestCase):
    def test_a_simulated_session_refuses_when_the_runtime_folder_changes(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as other:
            calls = []

            def request(op, a):
                calls.append(op)
                return {"status": "ok", "link": {"simulated": True}}
            s = M.Server(request=request, sim_runtime=d)
            s.handle(rpc(0, "initialize", {}))
            with mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": d}):
                self.assertEqual(text_of(s.handle(tool(1, "phone_status")))["status"], "ok")
            with mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": other}):
                r = s.handle(tool(2, "phone_hangup"))
                res = text_of(r)
                self.assertEqual((res.get("status"), res.get("rule")), ("unavailable", "not_simulated"))
                self.assertTrue(r["result"]["isError"])
            self.assertNotIn("hangup", calls)


if __name__ == "__main__":
    unittest.main()
