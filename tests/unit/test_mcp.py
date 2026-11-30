"""MCP stdio front: protocol handling and the no-replay rule (no live service)."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import client, mcp_server  # noqa: E402


class TestMcp(unittest.TestCase):
    def test_initialize_echoes_protocol_and_lists_tools(self):
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(r["result"]["protocolVersion"], "2024-11-05")
        names = {t["name"] for t in mcp_server.handle({"id": 2, "method": "tools/list"})["result"]["tools"]}
        self.assertIn("phone_dial", names)
        self.assertFalse(any("approve" in n for n in names))
        self.assertIsNone(mcp_server.handle({"method": "notifications/initialized"}))
        self.assertEqual(mcp_server.handle({"id": 3, "method": "ping"})["result"], {})

    def test_bad_params_and_protocol(self):
        self.assertIn("error", mcp_server.handle({"id": 9, "method": "tools/call", "params": [1]}))
        r = mcp_server.handle({"id": 10, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
        self.assertEqual(r["result"]["protocolVersion"], mcp_server.DEFAULT_PROTOCOL)

    def test_client_timeout_on_mutating_tool_is_unknown(self):
        def slow(op, args):
            raise client.ServiceDown("no reply before the client timeout")
        r = mcp_server.handle({"id": 11, "method": "tools/call",
                               "params": {"name": "phone_send_dtmf", "arguments": {"digits": "1"}}}, slow)
        self.assertIn("status: unknown", r["result"]["content"][0]["text"])

    def test_status_line_first(self):
        fake = lambda op, args: {"status": "blocked_by_policy", "rule": "not_on_allowlist"}
        r = mcp_server.handle({"id": 4, "method": "tools/call",
                               "params": {"name": "phone_dial", "arguments": {"call_id": "x"}}}, fake)
        text = r["result"]["content"][0]["text"]
        self.assertTrue(text.startswith("status: blocked_by_policy\n"))
        self.assertFalse(r["result"]["isError"])

    def test_mutating_call_dropped_midway_is_unknown_and_not_replayed(self):
        calls = []

        def dropping(op, args):
            calls.append(op)
            raise client.ServiceDown("connection closed before a reply")

        r = mcp_server.handle({"id": 5, "method": "tools/call",
                               "params": {"name": "phone_send_sms",
                                          "arguments": {"text": "x", "request_id": "r"}}}, dropping)
        self.assertIn("status: unknown", r["result"]["content"][0]["text"])
        self.assertEqual(calls, ["send_sms"])

    def test_tool_name_that_is_not_a_string_is_an_error_and_calls_nothing(self):
        """Review 2026-11-28, service #12: a list for the tool name raised TypeError and the process exited."""
        calls = []
        fake = lambda op, args: calls.append(op) or {"status": "ok"}
        for name in (["phone_dial"], {"phone_dial": 1}, 7, None, True):
            r = mcp_server.handle({"id": 20, "method": "tools/call",
                                   "params": {"name": name, "arguments": {"call_id": "x"}}}, fake)
            self.assertEqual((r["id"], r["error"]["code"]), (20, -32602), repr(name))
        self.assertEqual(calls, [])
        # The control: the same call with the name as a string reaches the service.
        mcp_server.handle({"id": 21, "method": "tools/call",
                           "params": {"name": "phone_dial", "arguments": {"call_id": "x"}}}, fake)
        self.assertEqual(calls, ["dial"])

    def test_odd_protocol_version_and_method_are_answered(self):
        r = mcp_server.handle({"id": 22, "method": "initialize", "params": {"protocolVersion": ["2024-11-05"]}})
        self.assertEqual(r["result"]["protocolVersion"], mcp_server.DEFAULT_PROTOCOL)
        self.assertEqual(mcp_server.handle({"id": 23, "method": ["tools/call"]})["error"]["code"], -32601)

    def _main(self, text):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(text)), mock.patch.object(sys, "stdout", out):
            self.assertEqual(mcp_server.main(), 0)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_main_answers_a_crash_and_keeps_serving(self):
        marker = "MARKER-from-the-request"

        def handle(msg, request=None):
            if msg.get("method") == "boom":
                raise RuntimeError(marker)
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}
        text = "".join(json.dumps(m) + "\n" for m in (
            {"jsonrpc": "2.0", "id": 30, "method": "boom"},
            {"jsonrpc": "2.0", "method": "boom"},                 # a notification: never answered
            {"jsonrpc": "2.0", "id": 31, "method": "ping"}))
        err = io.StringIO()
        with mock.patch.object(mcp_server, "handle", handle), mock.patch.object(sys, "stderr", err):
            replies = self._main(text)
        self.assertEqual(len(replies), 2)
        self.assertEqual((replies[0]["id"], replies[0]["error"]["code"]), (30, -32603))
        self.assertNotIn(marker, json.dumps(replies[0]) + err.getvalue())
        self.assertEqual((replies[1]["id"], replies[1]["result"]), (31, {}))

    def test_main_survives_a_tool_name_that_is_a_list(self):
        replies = self._main('{"jsonrpc": "2.0", "id": 40, "method": "tools/call", "params": {"name": ["x"]}}\n'
                             '{"jsonrpc": "2.0", "id": 41, "method": "ping"}\n')
        self.assertEqual([r["id"] for r in replies], [40, 41])
        self.assertIn("error", replies[0])
        self.assertEqual(replies[1]["result"], {})

    # The tests below run main() with real lines. They use only ping and a recorder in place of handle:
    # main() calls handle with the real client, so a real tool name here could reach a running service.
    PING = '{"jsonrpc": "2.0", "id": %d, "method": "ping"}\n'

    def _main_bytes(self, data):
        out, err = io.StringIO(), io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            self.assertEqual(mcp_server.main(), 0)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_main_survives_a_deeply_nested_line(self):
        """Second review of item 7: json.loads raised RecursionError, which is no ValueError, and main() exited."""
        deep = "[" * 100000 + "]" * 100000 + "\n"
        for run in (self._main, lambda text: self._main_bytes(text.encode())):
            replies = run(self.PING % 50 + deep + self.PING % 51)
            # What the deep line itself gets depends on the interpreter (older ones cannot
            # parse it: -32700; newer ones parse a list, which is no request: no reply).
            # What must hold on every one: the loop goes on, and nothing else is answered.
            ids = [r["id"] for r in replies]
            self.assertIn(ids, ([50, None, 51], [50, 51]))
            if len(replies) == 3:
                self.assertEqual(replies[1]["error"]["code"], -32700)

    def test_main_survives_an_id_it_cannot_write_back(self):
        """Second review of item 7: a deeply nested id parses, and writing the reply raised RecursionError."""
        seen = []
        real = mcp_server.handle

        def handle(msg, *a, **kw):
            seen.append(msg.get("method"))
            return real(msg, *a, **kw)
        deep_id = '{"a":' * 30000 + "1" + "}" * 30000
        lines = (self.PING % 60 + '{"jsonrpc": "2.0", "method": "ping", "id": ' + deep_id + "}\n"
                 + '{"jsonrpc": "2.0", "method": "ping", "id": [1]}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": {"a": 1}}\n' + self.PING % 61)
        with mock.patch.object(mcp_server, "handle", handle):
            replies = self._main(lines)
        self.assertEqual([r["id"] for r in replies], [60, None, None, None, 61])
        # The deep id: -32600 where the interpreter can parse it, -32700 where it cannot.
        self.assertIn(replies[1]["error"]["code"], (-32600, -32700))
        for r in replies[2:4]:
            self.assertEqual(r["error"]["code"], -32600)
        self.assertEqual(seen, ["ping", "ping"])          # a request with such an id is never handled

    def test_true_false_and_non_finite_numbers_are_not_ids(self):
        """Re-verify of item 7: bool is an int in Python, and NaN/Infinity were echoed as non-JSON tokens."""
        seen = []
        real = mcp_server.handle

        def handle(msg, *a, **kw):
            seen.append(msg.get("method"))
            return real(msg, *a, **kw)
        lines = (self.PING % 70
                 + '{"jsonrpc": "2.0", "method": "tools/call", "id": true, "params": {"name": "phone_hangup"}}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": false}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": NaN}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": Infinity}\n'
                 + '{"jsonrpc": "2.0", "method": "ping", "id": 1.5}\n' + self.PING % 71)
        with mock.patch.object(mcp_server, "handle", handle):
            replies = self._main(lines)
        self.assertEqual([r["id"] for r in replies], [70, None, None, None, None, 1.5, 71])
        for r in replies[1:5]:
            self.assertEqual(r["error"]["code"], -32600)
        self.assertEqual(seen, ["ping", "ping", "ping"])  # the tools/call with id true never ran

    def test_main_answers_a_reply_it_cannot_write(self):
        def handle(msg, request=None):
            if msg.get("method") == "odd":
                return {"jsonrpc": "2.0", "id": msg["id"], "result": {"x": {1, 2}}}     # a set: not JSON
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}
        err = io.StringIO()
        with mock.patch.object(mcp_server, "handle", handle), mock.patch.object(sys, "stderr", err):
            replies = self._main('{"jsonrpc": "2.0", "id": 65, "method": "odd"}\n' + self.PING % 66)
        self.assertEqual((replies[0]["id"], replies[0]["error"]["code"]), (None, -32603))
        self.assertEqual((replies[1]["id"], replies[1]["result"]), (66, {}))

    def test_main_survives_bytes_that_are_not_utf8(self):
        """Second review of item 7: UnicodeDecodeError left the stdin loop and main() exited with no reply.
        A line with a bad byte is refused whole, never repaired and handled."""
        seen = []

        def handle(msg, request=None):
            seen.append(msg.get("id"))
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}
        data = ((self.PING % 70).encode() + b"\xff\xfe\n"
                + b'{"jsonrpc": "2.0", "id": 71, "method": "ping", "params": {"x": "a\xffb"}}\n'
                + (self.PING % 72).encode())
        with mock.patch.object(mcp_server, "handle", handle):
            replies = self._main_bytes(data)
        self.assertEqual([r["id"] for r in replies], [70, None, None, 72])
        self.assertEqual([r["error"]["code"] for r in replies[1:3]], [-32700, -32700])
        self.assertEqual(seen, [70, 72])

    def test_stdout_is_protocol_only_when_service_is_down(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"SPAREPHONE_RUNTIME": d, "PATH": os.environ["PATH"]}
            msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "phone_status", "arguments": {}}}]
            p = subprocess.run([str(ROOT / "bin" / "sparephone"), "mcp"], env=env, text=True,
                               input="".join(json.dumps(m) + "\n" for m in msgs),
                               capture_output=True, timeout=20)
            lines = p.stdout.splitlines()
            self.assertEqual(len(lines), 2, p.stderr)
            for line in lines:
                json.loads(line)
            self.assertIn("status: unavailable", json.loads(lines[1])["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
