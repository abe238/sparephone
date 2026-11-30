"""The local status page: the allowlisted view, the web rules, the never-hang rule.
No live service: a fake request function, and a real unix socket that never answers."""
import http.client
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import client, statuspage  # noqa: E402

NUMBER, ADDRESS, TEXT = "+15550100123", "AA:BB:CC:DD:EE:FF", "meet me at the secret place"


def full_status(**over):
    st = {"status": "ok", "version": "9.9",
          "link": {"state": "ready", "telephony": True, "card": True, "stopped_for_good": False,
                   "attended_only": True, "address": ADDRESS, "phone_name": "Test Phone", "backend": "bumble"},
          "call": {"call_id": "c1", "direction": "incoming", "state": "active", "audio": True,
                   "caller_is_owner": True, "number": NUMBER},
          "other_calls": [{"state": "waiting", "call_id": "c2", "number": NUMBER}],
          "pairing": {"address": ADDRESS}, "audio_watch": {"note": TEXT},
          "config_loaded": True, "config_problem": None, "inbound_answer": "allowlist", "auto_answer": False,
          "sms_body_access": True, "calls_left_this_hour": 3, "sms_left_this_hour": 9, "sms_text": TEXT,
          "routing": {"ok": True, "detail": ADDRESS}, "event_seq": 7, "owner": NUMBER}
    st.update(over)
    return st


def ev(seq, type_, cid, t, **kw):
    return dict({"seq": seq, "type": type_, "call_id": cid, "time": t}, **kw)


class FakeService:
    """request(op, args, timeout=) over a status dict and a list of events."""

    def __init__(self, status=None, events=()):
        self.status, self.events, self.asked = status or full_status(), list(events), []

    def __call__(self, op, args=None, timeout=60.0, **_):
        self.asked.append((op, args, timeout))
        if op == "status":
            return self.status
        if op == "wait_for_event":
            for e in self.events:
                if e["seq"] > args["since"] and e["type"] in args["types"]:
                    return {"status": "ok", "event": e}
            return {"status": "timeout", "event_seq": 0}
        raise AssertionError(op)


LIMITS = {"calls_per_hour": 4, "sms_per_hour": 10, "inbound_answer": "allowlist", "auto_answer": False,
          "owner": NUMBER, "allowlist": [NUMBER]}


class TestAllowlist(unittest.TestCase):
    def test_nothing_sensitive_survives_by_value_and_keys_are_fixed(self):
        log = statuspage.CallLog()
        log.feed(ev(1, "call.incoming", "c1", 100.0, caller_known=True, caller_hidden=False,
                    caller_is_owner=True, number=NUMBER, text=TEXT))
        log.feed(ev(2, "call.active", "c1", 101.0, number=NUMBER))
        log.feed(ev(3, "call.ended", "c1", 131.0, number=NUMBER, address=ADDRESS))
        view = statuspage.reduce_status(full_status(), log, LIMITS, 150.0)
        dumped = json.dumps(view)
        for secret in (NUMBER, NUMBER[-4:], ADDRESS, "Test Phone", TEXT, "bumble", "9.9", "c1", "c2"):
            self.assertNotIn(secret, dumped)
        self.assertEqual(set(view), {"reachable", "link", "attended_only", "routing_ok", "call",
                                     "calls_left_this_hour", "recent_calls", "limits",
                                     "keep_awake", "debug", "speech"})
        self.assertEqual(set(view["call"]), {"direction", "state", "duration_s"})
        self.assertEqual(set(view["limits"]), {"calls_per_hour", "sms_per_hour", "inbound_answer", "auto_answer"})
        self.assertEqual(set(view["recent_calls"][0]), {"direction", "result", "duration_s", "who"})

    def test_a_field_added_to_the_service_later_does_not_reach_the_page(self):
        view = statuspage.reduce_status(full_status(brand_new={"text": TEXT}), statuspage.CallLog(), LIMITS, 1.0)
        self.assertNotIn(TEXT, json.dumps(view))

    def test_hostile_values_in_allowed_fields_are_dropped(self):
        st = full_status(calls_left_this_hour=NUMBER, inbound_answer=TEXT)
        st["call"]["state"] = ADDRESS
        st["link"]["attended_only"] = TEXT
        limits = dict(LIMITS, inbound_answer=TEXT, calls_per_hour=NUMBER, auto_answer=TEXT)
        view = statuspage.reduce_status(st, statuspage.CallLog(), limits, 1.0)
        dumped = json.dumps(view)
        for secret in (NUMBER, ADDRESS, TEXT):
            self.assertNotIn(secret, dumped)
        self.assertEqual(view["call"]["state"], "unknown")
        self.assertIsNone(view["attended_only"])
        self.assertIsNone(view["calls_left_this_hour"])
        self.assertEqual(view["limits"], {"calls_per_hour": None, "sms_per_hour": 10,
                                          "inbound_answer": None, "auto_answer": None})

    def test_link_states(self):
        for link, want in (({"telephony": True}, "connected"), ({"telephony": False}, "disconnected"),
                           ({"telephony": True, "stopped_for_good": True}, "stopped"), ("junk", "disconnected")):
            v = statuspage.reduce_status(full_status(link=link), statuspage.CallLog(), {}, 1.0)
            self.assertEqual(v["link"], want)

    def test_no_call(self):
        v = statuspage.reduce_status(full_status(call=None), statuspage.CallLog(), {}, 1.0)
        self.assertIsNone(v["call"])


class TestCallLog(unittest.TestCase):
    def run_events(self, *events):
        log = statuspage.CallLog()
        for e in events:
            log.feed(e)
        return list(log.done)

    def test_results_and_labels(self):
        done = self.run_events(
            ev(1, "call.incoming", "a", 10, caller_hidden=False, caller_is_owner=True),
            ev(2, "call.active", "a", 11, ours=True), ev(3, "call.ended", "a", 71, ours=True),
            ev(4, "call.incoming", "b", 80, caller_hidden=False, caller_is_owner=False),
            ev(5, "call.declined", "b", 81), ev(6, "call.ended", "b", 82),
            ev(7, "call.incoming", "c", 90, caller_hidden=True, caller_is_owner=False),
            ev(8, "call.ended", "c", 95),
            ev(9, "call.dialing", "d", 100, ours=True), ev(10, "call.ended", "d", 130),
            ev(11, "call.dialing", "e", 140, ours=True), ev(12, "call.active", "e", 145), ev(13, "call.ended", "e", 150))
        got = [(r["direction"], r["result"], r["duration_s"], r["who"]) for r in done]
        self.assertEqual(got, [("out", "completed", 5, "owner"), ("out", "no_answer", 0, "owner"),
                               ("in", "missed", 0, "hidden"), ("in", "declined", 0, "stranger"),
                               ("in", "answered", 60, "owner")])

    def test_owners_own_handset_call_is_not_listed(self):
        done = self.run_events(ev(1, "call.dialing", "x", 1, ours=False), ev(2, "call.active", "x", 2),
                               ev(3, "call.ended", "x", 9))
        self.assertEqual(done, [])

    def test_only_the_last_five_and_hidden_then_known_updates(self):
        events = []
        for i in range(8):
            events += [ev(3 * i + 1, "call.incoming", f"k{i}", i * 10, caller_hidden=True, caller_is_owner=False),
                       ev(3 * i + 2, "call.incoming", f"k{i}", i * 10 + 1, caller_hidden=False, caller_is_owner=True),
                       ev(3 * i + 3, "call.ended", f"k{i}", i * 10 + 2)]
        done = self.run_events(*events)
        self.assertEqual(len(done), 5)
        self.assertTrue(all(r["who"] == "owner" for r in done))

    def test_current_call_duration_comes_from_the_active_event(self):
        log = statuspage.CallLog()
        log.feed(ev(1, "call.dialing", "c1", 100, ours=True))
        v = statuspage.reduce_status(full_status(call={"call_id": "c1", "direction": "outgoing", "state": "dialing"}),
                                     log, {}, 110.0)
        self.assertIsNone(v["call"]["duration_s"])
        log.feed(ev(2, "call.active", "c1", 105))
        v = statuspage.reduce_status(full_status(call={"call_id": "c1", "direction": "outgoing", "state": "active"}),
                                     log, {}, 110.0)
        self.assertEqual((v["call"]["direction"], v["call"]["duration_s"]), ("outgoing", 5))


class TestRealServiceSequences(unittest.TestCase):
    """Event sequences the real service produces: it emits one event per state change."""

    def test_late_number_dial_is_listed(self):
        # first dialing has ours=False and no call_id (number not known yet); later events say ours=True
        log = statuspage.CallLog()
        for e in (ev(1, "call.dialing", None, 100, ours=False), ev(2, "call.active", "late", 105, ours=True),
                  ev(3, "call.ended", "late", 125, ours=True)):
            log.feed(e)
        self.assertEqual([(r["direction"], r["result"], r["duration_s"], r["who"]) for r in log.done],
                         [("out", "completed", 20, "owner")])

    def test_first_seen_alerting_is_listed_and_timed(self):
        log = statuspage.CallLog()
        log.feed(ev(1, "call.alerting", "alrt", 100, ours=True))
        log.feed(ev(2, "call.active", "alrt", 104, ours=True))
        self.assertEqual(log.active_for("alrt"), 104)
        log.feed(ev(3, "call.ended", "alrt", 110, ours=True))
        self.assertEqual([(r["result"], r["duration_s"]) for r in log.done], [("completed", 6)])

    def test_handset_call_still_not_listed_when_alerting_or_active(self):
        log = statuspage.CallLog()
        for e in (ev(1, "call.alerting", "h", 1, ours=False), ev(2, "call.active", "h", 2),
                  ev(3, "call.ended", "h", 3)):
            log.feed(e)
        self.assertEqual(list(log.done), [])

    def test_alerting_is_requested_from_the_service(self):
        self.assertIn("call.alerting", statuspage.CALL_EVENTS)

    def test_non_finite_event_time_is_ignored(self):
        log = statuspage.CallLog()
        log.feed(ev(1, "call.dialing", "i", 1, ours=True))
        log.feed(ev(2, "call.active", "i", float("-inf")))
        log.feed(ev(3, "call.ended", "i", 5))          # was int(inf) -> OverflowError
        self.assertEqual([r["duration_s"] for r in log.done], [0])

    def test_history_survives_event_seq_past_a_million(self):
        base = 1_000_000
        svc = FakeService(events=[ev(base + 1, "call.dialing", "d", 1, ours=True), ev(base + 2, "call.ended", "d", 3)])
        svc.status = full_status(event_seq=base + 2)
        now = [0.0]
        s = statuspage.Source(request=svc, limits=lambda: dict(LIMITS), clock=lambda: now[0])
        self.assertEqual(len(s.view()["recent_calls"]), 1)
        n = len(svc.asked)
        now[0] += 5
        self.assertEqual(len(s.view()["recent_calls"]), 1)     # not reset as a restart
        self.assertLess(len(svc.asked) - n, 5)                 # cursor moved; no 200-request loop


class TestWhatTheAgentDid(unittest.TestCase):
    """B1: the list shows what the agent did, not what a person did on the handset afterwards."""

    def run_events(self, *events):
        log = statuspage.CallLog()
        for e in events:
            log.feed(e)
        return [(r["direction"], r["result"], r["duration_s"], r["who"]) for r in log.done], log

    def test_a_call_the_service_released_and_a_person_answered_is_released_not_answered(self):
        done, log = self.run_events(
            ev(1, "call.incoming", "r", 10, caller_hidden=False, caller_is_owner=True),
            ev(2, "call.released", "r", 12, reason="answer_timed_out", state="incoming"),
            ev(3, "call.active", "r", 14, ours=False), ev(4, "call.ended", "r", 74, ours=False))
        self.assertEqual(done, [("in", "released", 0, "owner")])
        self.assertEqual(log.open, {})

    def test_an_active_event_that_is_not_ours_does_not_count_even_before_the_release(self):
        done, _ = self.run_events(
            ev(1, "call.incoming", "r", 10, caller_hidden=False, caller_is_owner=True),
            ev(2, "call.active", "r", 14, ours=False), ev(3, "call.released", "r", 15, reason="gone", state="active"),
            ev(4, "call.ended", "r", 74, ours=False))
        self.assertEqual(done, [("in", "released", 0, "owner")])

    def test_an_inbound_call_the_agent_answered_is_still_answered_with_a_duration(self):
        done, _ = self.run_events(
            ev(1, "call.incoming", "a", 10, caller_hidden=False, caller_is_owner=True),
            ev(2, "call.active", "a", 11, ours=True), ev(3, "call.ended", "a", 71, ours=True))
        self.assertEqual(done, [("in", "answered", 60, "owner")])

    def test_released_events_are_requested_from_the_service(self):
        self.assertIn("call.released", statuspage.CALL_EVENTS)

    def test_to_owner_labels_an_outgoing_call_and_never_shows_a_number(self):
        done, _ = self.run_events(
            ev(1, "call.dialing", "o1", 1, ours=True, to_owner=True, number=NUMBER), ev(2, "call.ended", "o1", 3, ours=True),
            ev(3, "call.dialing", "o2", 5, ours=True, to_owner=False, number=NUMBER), ev(4, "call.ended", "o2", 7, ours=True),
            ev(5, "call.dialing", "o3", 9, ours=True), ev(6, "call.ended", "o3", 11, ours=True))
        self.assertEqual([d[3] for d in reversed(done)], ["owner", "allowlisted", "owner"])
        self.assertNotIn(NUMBER, json.dumps(done))

    def test_to_owner_on_a_later_event_labels_a_call_first_seen_without_it(self):
        done, _ = self.run_events(ev(1, "call.alerting", "o", 1, ours=True), ev(2, "call.active", "o", 2, ours=True, to_owner=False),
                                  ev(3, "call.ended", "o", 5, ours=True))
        self.assertEqual(done, [("out", "completed", 3, "allowlisted")])


class TestLinuxShapedStatus(unittest.TestCase):
    """B4: on Linux the link has no stopped_for_good and no attended_only."""

    def test_the_page_tolerates_their_absence(self):
        link = {"state": "ready", "telephony": True, "card": True, "backend": "dbus"}
        v = statuspage.reduce_status(full_status(link=link), statuspage.CallLog(), {}, 1.0)
        self.assertEqual(v["link"], "connected")
        self.assertIsNone(v["attended_only"])
        v = statuspage.reduce_status(full_status(link={"telephony": False, "card": False}), statuspage.CallLog(), {}, 1.0)
        self.assertEqual((v["link"], v["attended_only"]), ("disconnected", None))


class TestNewStatusFields(unittest.TestCase):
    """B2: boot_id, calls_per_hour, sms_per_hour, call.active_for_s."""

    def source(self, svc, limits, clock):
        return statuspage.Source(request=svc, limits=limits, clock=clock)

    def test_a_new_boot_id_resets_the_history_even_when_event_seq_kept_climbing(self):
        svc = FakeService(events=[ev(5, "call.dialing", "d", 1, ours=True), ev(6, "call.ended", "d", 3)])
        svc.status = full_status(event_seq=6, boot_id="boot-a")
        now = [0.0]
        s = self.source(svc, lambda: dict(LIMITS), lambda: now[0])
        self.assertEqual(len(s.view()["recent_calls"]), 1)
        svc.events, svc.status = [], full_status(event_seq=9, boot_id="boot-b")   # restarted: seq is above our cursor
        now[0] += 5
        self.assertEqual(s.view()["recent_calls"], [])

    def test_the_same_boot_id_keeps_the_history(self):
        svc = FakeService(events=[ev(5, "call.dialing", "d", 1, ours=True), ev(6, "call.ended", "d", 3)])
        svc.status = full_status(event_seq=6, boot_id="boot-a")
        now = [0.0]
        s = self.source(svc, lambda: dict(LIMITS), lambda: now[0])
        s.view()
        now[0] += 5
        self.assertEqual(len(s.view()["recent_calls"]), 1)

    def test_without_boot_id_event_seq_going_backwards_still_resets(self):
        svc = FakeService(events=[ev(5, "call.dialing", "d", 1, ours=True), ev(6, "call.ended", "d", 3)])
        svc.status = full_status(event_seq=6)
        now = [0.0]
        s = self.source(svc, lambda: dict(LIMITS), lambda: now[0])
        s.view()
        svc.events, svc.status = [], full_status(event_seq=0)
        now[0] += 5
        self.assertEqual(s.view()["recent_calls"], [])

    def test_a_numeric_boot_id_works_the_same(self):
        svc = FakeService(events=[ev(5, "call.dialing", "d", 1, ours=True), ev(6, "call.ended", "d", 3)])
        svc.status = full_status(event_seq=6, boot_id=111)
        now = [0.0]
        s = self.source(svc, lambda: dict(LIMITS), lambda: now[0])
        self.assertEqual(len(s.view()["recent_calls"]), 1)
        svc.events, svc.status = [], full_status(event_seq=9, boot_id=222)
        now[0] += 5
        self.assertEqual(s.view()["recent_calls"], [])

    def test_the_restart_that_first_brings_boot_id_is_still_caught_by_event_seq(self):
        svc = FakeService(events=[ev(5, "call.dialing", "d", 1, ours=True), ev(6, "call.ended", "d", 3)])
        svc.status = full_status(event_seq=6)                       # an older service: no boot_id
        now = [0.0]
        s = self.source(svc, lambda: dict(LIMITS), lambda: now[0])
        self.assertEqual(len(s.view()["recent_calls"]), 1)
        svc.events, svc.status = [], full_status(event_seq=0, boot_id="boot-a")   # upgraded and restarted
        now[0] += 5
        self.assertEqual(s.view()["recent_calls"], [])

    def test_the_page_says_a_second_waiting_call_is_not_shown(self):
        self.assertIn("A second, waiting call is not shown", (ROOT / "sparephone" / "statuspage.html").read_text())
        self.assertIn("a second, waiting call is", statuspage.__doc__)

    def test_when_status_has_the_limits_the_config_file_is_not_opened(self):
        opened = []
        svc = FakeService(status=full_status(calls_per_hour=2, sms_per_hour=6, inbound_answer="any", auto_answer=True))
        s = self.source(svc, lambda: opened.append(1) or dict(LIMITS), time.monotonic)
        v = s.view()
        self.assertEqual(opened, [])
        self.assertEqual(v["limits"], {"calls_per_hour": 2, "sms_per_hour": 6, "inbound_answer": "any", "auto_answer": True})

    def test_without_them_the_config_is_the_source_as_before(self):
        opened = []
        s = self.source(FakeService(), lambda: opened.append(1) or dict(LIMITS), time.monotonic)
        v = s.view()
        self.assertEqual(opened, [1])
        self.assertEqual(v["limits"]["calls_per_hour"], 4)

    def test_one_field_alone_is_laid_over_the_config(self):
        s = self.source(FakeService(status=full_status(calls_per_hour=9)), lambda: dict(LIMITS), time.monotonic)
        v = s.view()
        self.assertEqual((v["limits"]["calls_per_hour"], v["limits"]["sms_per_hour"]), (9, 10))

    def test_the_services_active_for_s_is_the_call_duration(self):
        call = {"call_id": "c1", "direction": "incoming", "state": "active", "active_for_s": 42.7}
        v = statuspage.reduce_status(full_status(call=call), statuspage.CallLog(), {}, 1.0)
        self.assertEqual(v["call"]["duration_s"], 42)
        call["active_for_s"] = "x"
        v = statuspage.reduce_status(full_status(call=call), statuspage.CallLog(), {}, 1.0)
        self.assertIsNone(v["call"]["duration_s"])


class TestSource(unittest.TestCase):
    def source(self, svc, clock=None):
        return statuspage.Source(request=svc, limits=lambda: dict(LIMITS), clock=clock or time.monotonic)

    def test_builds_history_from_events_and_caches_for_a_second(self):
        svc = FakeService(events=[ev(1, "call.dialing", "d", 1, ours=True), ev(2, "call.ended", "d", 3)])
        s = self.source(svc)
        v = s.view()
        self.assertEqual(v["recent_calls"][0]["result"], "no_answer")
        n = len(svc.asked)
        self.assertIs(s.view(), v)
        self.assertEqual(len(svc.asked), n)

    def test_service_restart_clears_the_history(self):
        svc = FakeService(events=[ev(5, "call.dialing", "d", 1, ours=True), ev(6, "call.ended", "d", 3)])
        svc.status = full_status(event_seq=6)
        now = [0.0]
        s = self.source(svc, clock=lambda: now[0])
        self.assertEqual(len(s.view()["recent_calls"]), 1)
        svc.events, svc.status = [], full_status(event_seq=0)
        now[0] += 5
        self.assertEqual(s.view()["recent_calls"], [])

    def test_down_service_gives_unreachable(self):
        def down(op, args=None, timeout=0):
            raise client.ServiceDown("sparephoned not reachable: nope")
        self.assertEqual(self.source(down).view(), {"reachable": False})

    def test_error_status_gives_unreachable(self):
        self.assertEqual(self.source(FakeService(status={"status": "error"})).view(), {"reachable": False})

    def test_a_service_that_accepts_and_never_answers_does_not_hang(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "s.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(4)
        held = []

        def accept_and_stay_silent():
            try:
                for _ in range(4):
                    held.append(srv.accept())
            except OSError:
                pass                              # the listener was closed at the end of the test
        threading.Thread(target=accept_and_stay_silent, daemon=True).start()
        s = statuspage.Source(request=lambda op, args=None, timeout=60.0: client.request(op, args, path=path, timeout=timeout),
                              limits=lambda: {})
        t0 = time.monotonic()
        v = s.view()
        took = time.monotonic() - t0
        srv.close()
        self.assertEqual(v, {"reachable": False})
        self.assertLess(took, statuspage.SERVICE_TIMEOUT + 1.5)

    def test_event_drain_is_bounded_per_refresh(self):
        events = [ev(i + 1, "call.incoming", f"k{i}", i, caller_hidden=True) for i in range(statuspage.MAX_DRAIN + 50)]
        svc = FakeService(events=events)
        self.source(svc).view()
        self.assertLessEqual(len(svc.asked), statuspage.MAX_DRAIN + 2)

    def test_budget_stops_the_drain_but_keeps_status(self):
        now = [0.0]
        def slow(op, args=None, timeout=60.0):
            now[0] += 3.0                       # each reply takes 3 s of the fake clock
            return FakeService(events=[ev(1, "call.incoming", "k", 1, caller_hidden=True)])(op, args, timeout)
        v = self.source(slow, clock=lambda: now[0]).view()
        self.assertTrue(v["reachable"])


class Web:
    """A real server on a free port with a fake service behind it."""

    def __init__(self, svc=None):
        self.srv = statuspage.StatusServer((statuspage.HOST, 0),
                                           statuspage.Source(request=svc or FakeService(), limits=lambda: dict(LIMITS)))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def get(self, path="/", method="GET", headers=None, host="default"):
        c = http.client.HTTPConnection(statuspage.HOST, self.port, timeout=5)
        h = {} if headers is None else dict(headers)
        if host == "default":
            h["Host"] = f"127.0.0.1:{self.port}"
        elif host is not None:
            h["Host"] = host
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in h.items():
            c.putheader(k, v)
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, body)
        c.close()
        return out

    def token(self):
        return re.search(rb'name="status-token" content="([^"]+)"', self.get()[2]).group(1).decode()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestWeb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = Web()

    @classmethod
    def tearDownClass(cls):
        cls.web.close()

    def test_binds_only_loopback_ipv4(self):
        for host in ("0.0.0.0", "::", "::1", "localhost", "192.168.1.20", ""):
            with self.assertRaises(ValueError):
                statuspage.StatusServer((host, 0))
        self.assertEqual(self.web.srv.server_address[0], "127.0.0.1")

    def test_no_bind_option_exists(self):
        with self.assertRaises(SystemExit):
            statuspage.main(["--bind", "0.0.0.0"])
        with self.assertRaises(SystemExit):
            statuspage.main(["--host", "0.0.0.0"])

    def test_only_get(self):
        for m in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "TRACE"):
            for path in ("/", "/api/status"):
                code, hdrs, _ = self.web.get(path, method=m, headers={"X-Status-Token": self.web.token()})
                self.assertEqual(code, 405, (m, path))
                self.assertNotIn("access-control-allow-origin", hdrs)

    def test_host_header_rule(self):
        tok = {"X-Status-Token": self.web.token()}
        p = self.web.port
        for host in ("evil.example", f"evil.example:{p}", "127.0.0.1", f"127.0.0.1:{p + 1}", f"localhost:{p + 1}",
                     f"127.0.0.1.evil.example:{p}", f"[::1]:{p}", None):
            for path in ("/", "/api/status"):
                self.assertEqual(self.web.get(path, headers=tok, host=host)[0], 403, (host, path))
        for host in (f"127.0.0.1:{p}", f"localhost:{p}"):
            self.assertEqual(self.web.get("/", host=host)[0], 200)
            self.assertEqual(self.web.get("/api/status", headers=tok, host=host)[0], 200)

    def test_no_cors_headers_anywhere(self):
        for path, h in (("/", {}), ("/api/status", {"X-Status-Token": self.web.token()}), ("/nope", {}),
                        ("/api/status", {"Origin": "https://evil.example", "X-Status-Token": self.web.token()})):
            _, hdrs, _ = self.web.get(path, headers=h)
            self.assertFalse([k for k in hdrs if k.startswith("access-control-")], path)

    def test_security_headers_and_csp(self):
        code, hdrs, body = self.web.get("/")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs["x-content-type-options"], "nosniff")
        self.assertEqual(hdrs["referrer-policy"], "no-referrer")
        self.assertEqual(hdrs["cache-control"], "no-store")
        csp = hdrs["content-security-policy"]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertNotIn("http:", csp)
        self.assertNotIn("*", csp)
        # the one inline script and style are allowed by hash, and the hash is of what is served
        import base64, hashlib
        for tag, directive in (("script", "script-src"), ("style", "style-src")):
            inner = re.search(rb"<%s>(.*?)</%s>" % (tag.encode(), tag.encode()), body, re.S).group(1)
            digest = "'sha256-" + base64.b64encode(hashlib.sha256(inner).digest()).decode() + "'"
            self.assertIn(f"{directive} {digest}", csp)
        self.assertEqual(len(re.findall(rb"<script", body)), 1)

    def test_page_makes_no_external_requests_and_builds_no_html(self):
        html = statuspage.HTML_PATH.read_text()
        self.assertEqual(re.findall(r"(?:src|href)=[\"']?https?:", html), [])
        self.assertNotIn("url(http", html)
        self.assertNotIn("@import", html)
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("eval(", html)
        self.assertIn("Reachable from this machine only", html)
        self.assertIn("prefers-color-scheme:dark", html)

    def test_page_has_no_controls_that_act(self):
        html = statuspage.HTML_PATH.read_text()
        self.assertNotIn("<form", html)
        self.assertNotRegex(html, r"method:\s*[\"'](?!GET)")
        buttons = re.findall(r"<button[^>]*>", html)
        self.assertEqual(len(buttons), 2)
        self.assertTrue(all("disabled" in b for b in buttons))
        self.assertIn("Coming later", html)
        self.assertIn("confirmed in the terminal", html)

    def test_token_required_and_per_run(self):
        self.assertEqual(self.web.get("/api/status")[0], 403)
        self.assertEqual(self.web.get("/api/status", headers={"X-Status-Token": "wrong"})[0], 403)
        self.assertEqual(self.web.get("/api/status?token=" + self.web.token())[0], 403)
        self.assertEqual(self.web.get("/api/status", headers={"X-Status-Token": self.web.token()})[0], 200)
        other = Web()
        try:
            self.assertNotEqual(other.token(), self.web.token())
            self.assertEqual(other.get("/api/status", headers={"X-Status-Token": self.web.token()})[0], 403)
        finally:
            other.close()
        self.assertGreaterEqual(len(self.web.token()), 32)

    def test_json_is_small_and_has_no_secrets(self):
        code, hdrs, body = self.web.get("/api/status", headers={"X-Status-Token": self.web.token()})
        self.assertEqual(code, 200)
        self.assertEqual(hdrs["content-type"], "application/json")
        self.assertLess(len(body), 2048)
        for secret in (NUMBER, ADDRESS, TEXT):
            self.assertNotIn(secret.encode(), body)
        self.assertTrue(json.loads(body)["reachable"])

    def test_unknown_path_and_small_error_bodies(self):
        code, _, body = self.web.get("/etc/passwd")
        self.assertEqual(code, 404)
        self.assertLess(len(body), 100)

    def test_service_down_is_a_clear_state_not_a_hang(self):
        def down(op, args=None, timeout=0):
            raise client.ServiceDown("sparephoned not reachable: refused")
        w = Web(down)
        try:
            t0 = time.monotonic()
            code, _, body = w.get("/api/status", headers={"X-Status-Token": w.token()})
            self.assertEqual((code, json.loads(body)), (200, {"reachable": False}))
            self.assertLess(time.monotonic() - t0, 2)
        finally:
            w.close()

    def test_a_client_that_sends_nothing_does_not_block_others(self):
        s = socket.create_connection((statuspage.HOST, self.web.port))
        try:
            self.assertEqual(self.web.get("/")[0], 200)
        finally:
            s.close()


class TestRegister(unittest.TestCase):
    def test_register_adds_web_with_port(self):
        import argparse
        p = argparse.ArgumentParser()
        sub = p.add_subparsers(dest="cmd")
        statuspage.register(sub)
        a = p.parse_args(["web", "--port", "9123"])
        self.assertEqual((a.cmd, a.port), ("web", 9123))
        self.assertTrue(callable(a.func))
        self.assertEqual(p.parse_args(["web"]).port, statuspage.DEFAULT_PORT)


if __name__ == "__main__":
    unittest.main()
