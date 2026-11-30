"""Fixes from the reviews of the result-contract release: each test below failed, by its own assertion, before the fix.

S1 the status page keeps its call history after a long uptime; S2 the pager and the wizard move an expired cursor
forward instead of asking again and again; S3 recent_calls survives a burst of events; S4 an allowlisted caller is
shown as allowlisted; plus the oversize request's answer carrying a retry word.
"""
import sys
import tempfile
import threading
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import calllog, events, pager, server  # noqa: E402
from sparephone.wizard.system import RealSystem  # noqa: E402

import test_pager as TP  # noqa: E402
import test_wizard_real as TW  # noqa: E402


class TestS1TheStatusPageKeepsItsHistory(unittest.TestCase):
    def bus(self, n, keep=5):
        bus = events.EventBus(keep=keep)
        for i in range(n):
            bus.emit("call.ended", call_id=f"c{i}")
        return bus

    def test_a_reader_that_has_seen_nothing_gets_the_oldest_buffered_event_not_an_expiry(self):
        bus = self.bus(20)
        ev, cursor, expired = bus.wait_cursor(["call.ended"], 0, 0)
        self.assertFalse(expired, "since=0 means 'from the beginning', which is the oldest event still buffered")
        self.assertEqual((ev or {}).get("seq"), 16)
        self.assertEqual(cursor, (ev or {}).get("seq"))

    def test_a_cursor_that_fell_out_of_the_buffer_is_still_expired(self):
        bus = self.bus(20)
        ev, cursor, expired = bus.wait_cursor(["call.ended"], 3, 0)
        self.assertEqual((ev, cursor, expired), (None, 20, True))

    def test_a_cursor_ahead_of_the_service_is_still_expired(self):
        bus = self.bus(3)
        self.assertEqual(bus.wait_cursor(["call.ended"], 99, 0), (None, 3, True))

    def test_since_zero_on_an_empty_bus_just_waits(self):
        ev, cursor, expired = events.EventBus().wait_cursor(["call.ended"], 0, 0)
        self.assertEqual((ev, cursor, expired), (None, 0, False))


def finished_call(log, cid="c1", **incoming):
    t = 1000.0
    log.feed({"seq": 1, "type": "call.incoming", "call_id": cid, "time": t, **incoming})
    log.feed({"seq": 2, "type": "call.active", "call_id": cid, "time": t + 1, "ours": True})
    log.feed({"seq": 3, "type": "call.ended", "call_id": cid, "time": t + 9})


class TestS3AndS4RecentCalls(unittest.TestCase):
    def test_who_is_owner_allowlisted_hidden_or_unknown_for_an_incoming_call(self):
        for fields, want in (({"caller_is_owner": True, "caller_known": True}, "owner"),
                             ({"caller_known": True}, "allowlisted"),
                             ({"caller_known": False}, "unknown"),
                             ({"caller_hidden": True}, "unknown"),
                             ({}, "unknown")):
            with self.subTest(fields):
                log = calllog.CallLog()
                finished_call(log, **fields)
                self.assertEqual([c["who"] for c in log.recent(now=1100.0)], [want])

    def test_recent_does_not_fail_when_a_call_ends_while_it_is_being_read(self):
        """The service reads recent_calls from a request thread while the event bus feeds the log from another."""
        log = calllog.CallLog()
        for i in range(3):
            finished_call(log, cid=f"c{i}")
        started = []

        class Busy(deque):
            def __iter__(inner):
                if not started:
                    started.append(1)
                    other = threading.Thread(target=finished_call, args=(log,), kwargs={"cid": "late"}, daemon=True)
                    other.start()
                    other.join(0.5)            # with a lock the writer waits here; without one it runs now
                return super().__iter__()

        for name in ("done", "done_at"):
            setattr(log, name, Busy(getattr(log, name), maxlen=calllog.KEEP_CALLS))
        try:
            got = log.recent(now=1100.0)
        except RuntimeError as e:
            self.fail(f"recent() raised while a call ended: {e}")
        self.assertEqual(len(got), 3)


class TestS2ExpiredCursors(unittest.TestCase):
    def test_the_pager_moves_an_expired_cursor_forward(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = TP.Rig(tmp.name, answers=["answer"])
        real = r.service.request
        state = {"expired": False}

        def request(op, args=None, timeout=None, path=None):
            if op == "wait_for_event" and not state["expired"]:
                state["expired"] = True
                r.service.log.append((op, dict(args or {})))
                return {"status": "ok", "event": None, "timed_out": False, "cursor_expired": True, "event_seq": 40}
            return real(op, args, timeout, path)
        r.service.request = request
        r.run_json()
        waits = [a for op, a in r.service.log if op == "wait_for_event"]
        self.assertGreaterEqual(len(waits), 2)
        self.assertEqual(waits[1].get("since"), 40, "the second wait must start from the cursor the service gave")

    def test_the_wizard_moves_an_expired_cursor_forward(self):
        stand_in = TW.TestCallAgainstAStandInService("test_nobody_answers_hangs_up_and_says_unanswered")
        srv = stand_in.serve(wait_for_event=[
            {"status": "ok", "event": None, "timed_out": False, "cursor_expired": True, "event_seq": 50},
            {"status": "ok", "event": {"type": "call.active", "seq": 51}}])
        stand_in.addCleanup  # the stand-in's cleanups run below
        try:
            stand_in.go()
            waits = [o["args"] for o in srv.ops if o["op"] == "wait_for_event"]
            self.assertGreaterEqual(len(waits), 2)
            self.assertEqual(waits[1].get("since"), 50, "the second wait must start from the cursor the service gave")
        finally:
            stand_in.doCleanups()


class TestAnOversizeRequestSaysWhatToDo(unittest.TestCase):
    def test_the_refusal_carries_a_retry_word(self):
        sent = []
        handler = server._Handler.__new__(server._Handler)
        handler.connection = mock.Mock()
        handler.rfile = [b"x" * (server.MAX_LINE + 1)]
        handler._reply = sent.append
        with mock.patch.object(server, "peer_uid", return_value=__import__("os").getuid()):
            handler.handle()
        self.assertEqual([(r.get("status"), r.get("retry")) for r in sent], [("invalid_argument", "never")])


if __name__ == "__main__":
    unittest.main()
