"""The simulated phone backend: the shapes the service expects, the call states, the texts, the audio sockets and
the fictional-numbers rule. Temp dirs only; no real phone, Bluetooth or keys."""
import ast
import inspect
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import backend_sim as B  # noqa: E402
from sparephone.backend_bumble import BumbleBackend  # noqa: E402
from sparephone.service import CallsUnavailable  # noqa: E402
from sparephone.text import build_bmessage  # noqa: E402

CALL_STATES = {"dialing", "alerting", "active", "held", "incoming", "waiting"}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def world(scenario=None):
    clock = Clock()
    b = B.SimBackend(scenario, clock=clock)

    def advance(seconds):
        clock.t += seconds
        b.pump()
    return b, advance


def methods_service_calls():
    src = (ROOT / "sparephone" / "service.py").read_text()
    return sorted(set(re.findall(r"self\.backend\.(\w+)\(", src)))


def dbus_params():
    """Parameter names of every DBusBackend method, read from the source (importing it needs dbus)."""
    tree = ast.parse((ROOT / "sparephone" / "backend_dbus.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DBusBackend")
    return {f.name: [a.arg for a in f.args.args if a.arg != "self"]
            for f in cls.body if isinstance(f, ast.FunctionDef)}


class TestInterface(unittest.TestCase):
    def test_every_method_the_service_calls_exists_with_the_real_parameter_names(self):
        wanted = methods_service_calls()
        self.assertGreaterEqual(len(wanted), 15)                  # the scan found the interface
        real = dbus_params()
        for name in wanted:
            with self.subTest(method=name):
                self.assertTrue(callable(getattr(B.SimBackend, name, None)), f"SimBackend.{name} is missing")
                mine = [p for p in inspect.signature(getattr(B.SimBackend, name)).parameters if p != "self"]
                self.assertEqual(mine, real[name], "differs from backend_dbus.py")
                theirs = [p for p in inspect.signature(getattr(BumbleBackend, name)).parameters if p != "self"]
                self.assertEqual(mine, theirs, "differs from backend_bumble.py")

    def test_return_shapes(self):
        b, advance = world()
        self.assertEqual(b.get_calls(), [])
        link = b.link_status()
        for key in ("telephony", "card", "obex", "map_session"):
            self.assertIs(link[key], True)
        self.assertIs(link["simulated"], True)
        self.assertEqual(link["backend"], "sim")
        self.assertIn("SIMULATED", link["note"])
        self.assertTrue({"agent_active", "pairable", "discoverable"} <= set(b.pairing_status()))
        self.assertIs(b.pairing_status()["simulated"], True)
        rep = b.routing_check()
        for key in ("ok", "violation", "call_streams", "unpinned", "unrecognized", "bad_links", "bad_feeders",
                    "default_bad", "problems", "checked_at", "rule_loaded"):
            self.assertIn(key, rep)
        self.assertIs(rep["ok"], True)
        self.assertIs(rep["rule_loaded"], True)
        self.assertIs(rep["simulated"], True)
        h = b.audio_prepare()
        for attr in ("modules", "prev_source", "relinks", "started", "attached"):
            self.assertTrue(hasattr(h, attr), attr)
        self.assertIs(b.audio_started(h), False)
        self.assertIs(b.audio_alive(h), True)
        self.assertEqual(b.audio_flush(h), 0.0)
        self.assertIsNone(b.audio_keep_level(h))
        self.assertIsNone(b.map_reset())
        self.assertEqual(b.map_list("inbox", 5), [])
        self.assertEqual(b.map_list("sent", 5), [])
        b.close()

    def test_routing_check_reports_missing_streams_like_the_real_one(self):
        from sparephone.links import NO_STREAMS
        b, advance = world()
        self.assertEqual(b.routing_check(call_active=True)["problems"], [NO_STREAMS])
        self.assertFalse(b.routing_check(call_active=True)["ok"])

    def test_closed_phone_says_calls_unavailable(self):
        b, _ = world()
        b.close()
        with self.assertRaises(CallsUnavailable):
            b.get_calls()


class TestFictionalNumbers(unittest.TestCase):
    def test_default_scenario_is_all_fictional(self):
        sc = B.load_scenario()
        every = set(sc["numbers"]) | {e["incoming_call"]["from"] for e in sc["events"] if "incoming_call" in e}
        every |= {e["text"]["from"] for e in sc["events"] if "text" in e}
        every |= {t["text"]["from"] for t in sc["triggers"]} | {t["number"] for t in sc["triggers"] if "number" in t}
        self.assertTrue(every)
        for n in every:
            self.assertRegex(n, B.FICTIONAL.pattern)
            self.assertRegex(n, r"^\+1\d{3}55501\d\d$")

    def test_scenario_with_a_real_looking_number_is_refused(self):
        for bad in ("+14155551234", "+12065550200", "+12065559999", "2065550142", "+1206555014"):
            with self.subTest(number=bad), self.assertRaises(B.ScenarioError):
                B.load_scenario({"numbers": {bad: {"dial": "answer"}}})

    def test_backend_refuses_to_dial_text_or_ring_outside_the_range(self):
        b, _ = world()
        with self.assertRaisesRegex(RuntimeError, "fictional"):
            b.dial("+14155551234")
        with self.assertRaises(RuntimeError):
            b.ring("+14155551234")
        with self.assertRaises(RuntimeError):
            b.receive_text("+14155551234", "hi")
        with self.assertRaises(RuntimeError) as cm:
            b.map_push(build_bmessage("+14155551234", "hi"), 5)
        self.assertTrue(cm.exception.before_push)              # definitely not sent: the service says not_sent
        self.assertIn("SIMULATED", cm.exception.refusal_reason)
        self.assertEqual(b.get_calls(), [])

    def test_unknown_scenario_keys_are_errors_not_silent(self):
        for bad in ({"colour": 1}, {"numbers": {B.PHARMACY: {"dail": "answer"}}},
                    {"numbers": {B.PHARMACY: {"dial": "teleport"}}}, {"audio": {"mode": "music"}},
                    {"events": [{"at": 1}]}, {"events": [{"at": 1, "text": {"from": B.PHARMACY, "body": "x"},
                                                          "incoming_call": {"from": B.PHARMACY}}]},
                    {"triggers": [{"when": "sometime", "text": {"from": B.PHARMACY, "body": "x"}}]},
                    {"events": [{"at": -1, "text": {"from": B.PHARMACY, "body": "x"}}]}):
            with self.subTest(bad=bad), self.assertRaises(B.ScenarioError):
                B.load_scenario(bad)

    def test_scenario_file_and_the_documented_example(self):
        d = tempfile.mkdtemp()
        try:
            path = Path(d) / "s.json"
            path.write_text(json.dumps({"name": "mine", "numbers": {B.PHARMACY: {"dial": "busy"}}}))
            self.assertEqual(B.load_scenario(path)["name"], "mine")
            path.write_text("{not json")
            with self.assertRaises(B.ScenarioError):
                B.load_scenario(path)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        doc = (ROOT / "docs" / "SIMULATED.md").read_text()
        blocks = re.findall(r"```json\n(.*?)```", doc, re.S)
        self.assertTrue(blocks, "docs/SIMULATED.md has no json example")
        for block in blocks:
            B.load_scenario(json.loads(block))


class TestCalls(unittest.TestCase):
    def test_dial_answered_goes_dialing_alerting_active(self):
        b, advance = world()
        b.dial(B.PHARMACY)
        [c] = b.get_calls()
        self.assertEqual((c["state"], c["number"]), ("dialing", B.PHARMACY))
        self.assertEqual(set(c), {"path", "state", "number"})
        advance(0.6)
        self.assertEqual(b.get_calls()[0]["state"], "alerting")
        advance(3.1)
        self.assertEqual(b.get_calls()[0]["state"], "active")
        self.assertEqual(b.dialed, [B.PHARMACY])

    def test_busy_and_no_answer_end_the_call(self):
        b, advance = world()
        b.dial(B.TAXI)
        advance(0.6)
        self.assertEqual(b.get_calls()[0]["state"], "alerting")
        advance(1.1)
        self.assertEqual(b.get_calls(), [])
        b.dial(B.DENTIST)
        advance(0.6)
        advance(11)
        self.assertEqual(len(b.get_calls()), 1)
        advance(1.5)
        self.assertEqual(b.get_calls(), [])

    def test_incoming_rings_is_answered_or_gives_up(self):
        b, advance = world()
        path = b.ring(B.PHARMACY, ring_seconds=5)
        self.assertEqual(b.get_calls(), [{"path": path, "state": "incoming", "number": B.PHARMACY}])
        b.answer(path)
        self.assertEqual(b.get_calls()[0]["state"], "active")
        advance(10)                                             # an answered call does not give up
        self.assertEqual(len(b.get_calls()), 1)
        b2, advance2 = world()
        b2.ring(B.PHARMACY, ring_seconds=5)
        advance2(5.1)
        self.assertEqual(b2.get_calls(), [])

    def test_hidden_caller_has_no_number_and_a_second_call_waits(self):
        b, _ = world()
        b.ring(B.PHARMACY, hidden=True)
        self.assertEqual(b.get_calls()[0]["number"], "")
        b.hangup_all()
        a = b.ring(B.PHARMACY)
        b.answer(a)
        waiting = b.ring(B.OWNER)
        states = {c["path"]: c["state"] for c in b.get_calls()}
        self.assertEqual(states[waiting], "waiting")
        with self.assertRaises(RuntimeError):
            b.answer(waiting)                                  # a waiting call is never answered here

    def test_answer_refuses_a_call_that_is_not_ringing(self):
        b, _ = world()
        with self.assertRaises(RuntimeError):
            b.answer("/sim/nothing")

    def test_hangup_ends_and_is_quiet_when_gone(self):
        b, _ = world()
        path = b.ring(B.PHARMACY)
        b.hangup(path)
        self.assertEqual(b.get_calls(), [])
        b.hangup(path)

    def test_far_side_lines_are_text_with_a_running_index_and_hang_up_after(self):
        sc = {"numbers": {B.PHARMACY: {"dial": "answer", "ring_seconds": 1, "hang_up_after": 6,
                                       "far_side": [{"at": 1, "say": "one"}, {"at": 3, "say": "two"}]}}}
        b, advance = world(sc)
        b.dial(B.PHARMACY)
        advance(0.6)
        advance(1.1)
        self.assertEqual(b.link_status()["far_side_lines"], [])
        advance(1.1)
        advance(2.0)
        lines = b.link_status()["far_side_lines"]
        self.assertEqual([(x["n"], x["text"], x["simulated"]) for x in lines], [(1, "one", True), (2, "two", True)])
        advance(4)
        self.assertEqual(b.get_calls(), [])

    def test_dtmf(self):
        b, _ = world()
        with self.assertRaises(RuntimeError):
            b.send_tone("1")                                   # no active call
        b.answer(b.ring(B.PHARMACY))
        b.send_tone("1")
        b.send_tone("#")
        with self.assertRaises(RuntimeError):
            b.send_tone("E")
        self.assertEqual(b.tones_sent, ["1", "#"])


class TestTexts(unittest.TestCase):
    def test_inbox_listing_body_and_order(self):
        b, _ = world()
        one = b.receive_text(B.PHARMACY, "first")
        two = b.receive_text(B.PHARMACY, "second")
        msgs = b.map_list("inbox", 5)
        self.assertEqual([m["id"] for m in msgs], [two, one])
        self.assertEqual(set(msgs[0]), {"id", "timestamp", "sender", "size", "read", "type"})
        self.assertEqual(msgs[0]["sender"], B.PHARMACY)
        self.assertEqual(msgs[0]["size"], len("second"))
        self.assertEqual(b.map_list("inbox", 1)[0]["id"], two)
        self.assertEqual(b.map_get_body(one), "first")
        with self.assertRaises(KeyError):
            b.map_get_body("nope")
        self.assertEqual(b.map_list("deleted", 5), [])

    def test_push_lands_in_sent_and_fires_the_trigger_once_due(self):
        b, advance = world()
        self.assertEqual(b.map_push(build_bmessage(B.VERIFY, "send code"), 5), "complete")
        sent = b.map_list("sent", 5)
        self.assertEqual(len(sent), 1)
        self.assertEqual(b.map_get_body(sent[0]["id"]), "send code")
        self.assertEqual(b.map_list("inbox", 5), [])
        advance(2.9)
        self.assertEqual(b.map_list("inbox", 5), [])
        advance(0.2)
        [m] = b.map_list("inbox", 5)
        self.assertEqual(m["sender"], B.VERIFY)
        self.assertIn("SIMULATED", b.map_get_body(m["id"]))
        b.map_push(build_bmessage(B.PHARMACY, "no trigger here"), 5)
        advance(10)
        self.assertEqual(len(b.map_list("inbox", 5)), 1)

    def test_manual_trigger_and_push_outcome_knob(self):
        b, advance = world()
        self.assertEqual(b.trigger("code"), 1)
        self.assertEqual(b.trigger("nothing"), 0)
        advance(2.1)
        self.assertEqual(len(b.map_list("inbox", 5)), 1)
        b.push_outcome = "error"
        self.assertEqual(b.map_push(build_bmessage(B.PHARMACY, "x"), 5), "error")

    def test_timeline_events_run_from_start(self):
        sc = {"events": [{"at": 5, "incoming_call": {"from": B.PHARMACY, "ring_seconds": 10}},
                         {"at": 8, "text": {"from": B.PHARMACY, "body": "hello"}}]}
        b, advance = world(sc)
        b.start(timeline=True)
        self.assertEqual(b.get_calls(), [])
        advance(5.1)
        self.assertEqual(b.get_calls()[0]["state"], "incoming")
        advance(3)
        self.assertEqual(len(b.map_list("inbox", 5)), 1)
        b.close()


class TestAudio(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sp-", dir="/tmp")
        self.env = mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": self.dir})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def connect(self, path):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(3)
        s.connect(str(path))
        return s

    def frame(self, s):
        data = b""
        while len(data) < B.FRAME_BYTES:
            data += s.recv(B.FRAME_BYTES - len(data))
        return data

    def attached(self, scenario):
        b = B.SimBackend(scenario)
        b.start()
        h = b.audio_prepare()
        self.assertFalse(b.audio_attach(h, None))               # no active call: not linked
        self.assertFalse(h.started)
        b.answer(b.ring(B.PHARMACY))
        self.assertTrue(b.audio_attach(h, None))
        self.assertTrue(b.audio_started(h) and h.attached)
        self.assertTrue(b.audio_attach(h, None))                # called every poll; stays true
        return b, h

    def test_silence_and_tone_modes(self):
        from sparephone import paths
        for mode in ("silence", "tone"):
            with self.subTest(mode=mode):
                b, h = self.attached({"numbers": {B.PHARMACY: {"dial": "answer"}}, "audio": {"mode": mode}})
                rx = self.connect(paths.audio_rx_socket())
                time.sleep(0.1)
                pcm = [self.frame(rx) for _ in range(3)]
                self.assertTrue(all(len(f) == B.FRAME_BYTES for f in pcm))
                loud = any(any(f) for f in pcm)
                self.assertEqual(loud, mode == "tone")
                rx.close()
                b.audio_stop(h)
                b.close()

    def test_synth_frame_follows_the_script(self):
        clock = Clock()
        b = B.SimBackend({"numbers": {B.PHARMACY: {"dial": "answer", "far_side": [{"at": 0, "say": "hi", "seconds": 1}]}},
                          "audio": {"mode": "script"}}, clock=clock)
        self.assertFalse(any(b.synth_frame(0)))
        b.answer(b.ring(B.PHARMACY))
        b.pump()
        self.assertTrue(any(b.synth_frame(0)))                  # speaking
        clock.t += 1.5
        self.assertFalse(any(b.synth_frame(1)))                 # line over: silence again

    def test_tx_socket_takes_agent_speech_and_stop_removes_the_sockets(self):
        from sparephone import paths
        b, h = self.attached({"numbers": {B.PHARMACY: {"dial": "answer"}}})
        tx = self.connect(paths.audio_tx_socket())
        tx.sendall(bytes(1280))
        deadline = time.monotonic() + 3
        while h.tx_bytes < 1280 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(h.tx_bytes, 1280)
        tx.close()
        for sock in (paths.audio_rx_socket(), paths.audio_tx_socket()):
            self.assertTrue(os.path.exists(sock))
            self.assertEqual(oct(os.stat(sock).st_mode & 0o777), "0o600")
        b.audio_stop(h)
        for sock in (paths.audio_rx_socket(), paths.audio_tx_socket()):
            self.assertFalse(os.path.exists(sock))
        self.assertFalse(b.audio_attach(h, None))               # never restarts once stopped
        self.assertFalse(os.path.exists(paths.audio_rx_socket()))
        b.play_greeting(h, "hello")
        self.assertEqual(b.agent_lines, ["hello"])
        b.close()

    def test_stop_before_start_binds_nothing(self):
        from sparephone import paths
        b = B.SimBackend()
        h = b.audio_prepare()
        b.audio_stop(h)
        h.start()
        self.assertFalse(h.started)
        self.assertFalse(os.path.exists(paths.audio_rx_socket()))
        b.close()

    def test_close_stops_every_thread_it_started(self):
        before = {t.name for t in threading.enumerate() if t.name.startswith("sim-")}
        b, h = self.attached({"numbers": {B.PHARMACY: {"dial": "answer"}}})
        self.assertTrue({t.name for t in threading.enumerate() if t.name.startswith("sim-")} - before)
        b.close()
        time.sleep(0.3)
        self.assertEqual({t.name for t in threading.enumerate() if t.name.startswith("sim-")} - before, set())


if __name__ == "__main__":
    unittest.main()
