"""The voice agent answering an incoming call with an inbound brief (sparephone/voice/inbound.py) on fakes: the talk
tests' fake caller, speech, model and clock, and a fake control socket. Virtual time; no call, no socket, no model.

The real control socket is patched to fail in every test: nothing here can reach a running service."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import client  # noqa: E402
from voice_fakes import with_opener  # noqa: E402
from sparephone.voice import cli as vcli, inbound, talk, talk_store  # noqa: E402
from sparephone.voice.config import ConfigError, from_dict  # noqa: E402
from test_voice_talk import Brain, Callee  # noqa: E402
from voice_fakes import FakeClock, FakeStt, FakeTts, FakeVad, say  # noqa: E402

OPENING = "Hi, this is Pat Example's AI assistant. Pat cannot take your call right now. May I take a message?"
CALLBACK = "Thank you. I will pass your message to Pat."
INBOUND_BRIEF = f'''caller = "an AI assistant answering the phone for Pat Example"
opening = "{OPENING}"
ask = "Take a message for Pat: ask the caller's name, the reason for the call and a good time to call back."
collect = ["name", "reason", "callback time"]
callback_line = "{CALLBACK}"
max_call_s = 120
'''
EXTRACT = json.dumps({"status": "callback", "summary": "Sam asked Pat to call back about the invoice.",
                      "collected": {"name": "Sam", "reason": "the invoice", "callback time": "after lunch"}})


def turns(n):
    return {1: say("Thanks. May I have your name?"), 2: say("And when is a good time to call back?")}.get(n) \
        or say("Thank you.", "Goodbye.", end=True)


class Service:
    """The control socket for one incoming call `in-1`: wait_for_event reports it ringing once; answer picks it up
    (or replies `answer_reply`); status shows it active with audio once answered."""

    def __init__(self, clock, *, owner=True, known=True, auto_answer=False, answer_reply=None):
        self.clock, self.log, self.current = clock, [], None
        self.owner, self.known, self.auto_answer, self.answer_reply = owner, known, auto_answer, answer_reply
        self.rang = False

    def request(self, op, args=None, timeout=None, path=None):
        args = dict(args or {})
        self.log.append((op, args))
        if op == "status":
            return {"status": "ok", "event_seq": 7, "call": self.current, "auto_answer": self.auto_answer,
                    "other_calls": [], "config_loaded": True}
        if op == "wait_for_event":
            if not self.rang:
                self.rang = True
                return {"status": "ok", "event_seq": 8, "event": {
                    "type": "call.incoming", "seq": 8, "call_id": "in-1", "caller_known": self.known,
                    "caller_hidden": False, "caller_is_owner": self.owner}}
            self.clock.t += args.get("timeout", 1)
            return {"status": "ok", "event": None, "timed_out": True, "event_seq": 8}
        if op == "answer":
            if self.answer_reply is not None:
                return self.answer_reply
            self.current = {"call_id": args["call_id"], "state": "active", "audio": True, "direction": "incoming"}
            return {"status": "ok", "call_id": args["call_id"], "state": "active"}
        if op == "hangup":
            self.current = None
            return {"status": "ok"}
        raise AssertionError(f"inbound used an operation it should not: {op}")

    def ops(self, op):
        return [a for o, a in self.log if o == op]


class InboundCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        env = {"SPAREPHONE_STATE": str(self.dir / "state"), "SPAREPHONE_RUNTIME": str(self.dir / "run"),
               "SPAREPHONE_CONFIG": str(self.dir / "config.toml"), "SPAREPHONE_VOICE_CONFIG": str(self.dir / "voice.toml")}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(client, "request", side_effect=AssertionError("real socket"))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.clock = FakeClock()
        self.brief_path = self.write("inbound.toml", INBOUND_BRIEF)

    def write(self, name, text, mode=0o600):
        p = self.dir / name
        p.write_text(text)
        os.chmod(p, mode)
        return p

    def make(self, callers="owner", first=None, span=None, **svc):
        self.svc = Service(self.clock, **svc)
        self.stt = FakeStt(self.clock, {1: first or "Hi, this is Sam calling for Pat.", 2: "Sam.", 3: "After lunch is fine."})
        self.brainf = Brain(self.clock, turns, EXTRACT)
        self.lines, self.out, self.err = [], [], []

        def line_factory(cid):
            line = Callee(self.clock, (1, 2, 3))
            if span:
                line.span = span           # frames of 20 ms the caller's turns last
            self.lines.append(line)
            return line

        def sleep(s):
            self.clock.t += s
        self.store = talk_store.Store(self.dir / "state" / "talk").ensure()
        return inbound.Inbound(inbound.load_inbound_brief(self.brief_path), from_dict({"opening": "unused"}),
                               (self.stt, self.brainf, FakeTts(self.clock), FakeVad(), True), self.store,
                               request=self.svc.request, line_factory=line_factory, clock=self.clock,
                               wall=lambda: 1_800_000_000 + self.clock.t, sleep=sleep, out=self.out.append,
                               err=self.err.append, callers=callers)

    def status(self):
        return self.svc.request("status")


class TestAnswering(InboundCase):
    def test_the_owner_calling_is_answered_greeted_first_and_hung_up_with_a_result(self):
        ib = self.make()
        path = ib.step(self.status())
        self.assertIsNotNone(path)
        self.assertEqual(self.svc.ops("answer"), [{"call_id": "in-1"}])
        line = self.lines[0]
        # the agent speaks first: the caller (Callee) only talks after the agent's first write
        self.assertTrue(line.writes, "the opening was spoken")
        self.assertTrue(self.brainf.calls, "the model was asked after the caller spoke")
        self.assertEqual(self.svc.ops("hangup"), [{"call_id": "in-1"}], "our call id, hung up once at the end")
        self.assertIsNone(self.svc.current)
        r = json.loads(Path(path).read_text())
        t = r["trusted"]
        self.assertEqual((t["direction"], t["call_id"], t["number_hash"], t["caller_is_owner"]),
                         ("incoming", "in-1", None, True))
        self.assertTrue(t["opening_completed"])
        first = r["untrusted"]["transcript"][0]
        self.assertEqual((first["who"], first["kind"]), ("agent", "opening"))
        self.assertLess(first["t"], 1.0, "we answered: the opening is said at once, not after listening first")
        self.assertNotEqual(t["far_end_kind"], "not_a_person", "a person who called in is not taken for a machine")
        self.assertFalse(t["recorded"])
        self.assertEqual(r["untrusted"]["collected"]["name"], "Sam")
        self.assertTrue(Path(path).name.startswith("inbound-") and Path(path).parent.name == "results")
        self.assertEqual(oct(Path(path).stat().st_mode & 0o777), "0o600")
        self.assertTrue(any("in-1" in x for x in self.out))

    def test_a_caller_who_talks_long_or_says_message_words_is_heard_not_hung_up_on(self):
        # the outbound screens (voicemail phrase, 12 s long turn, call screen) would end these calls with nothing kept
        for first, span in (("I wanted to tell Pat that the invoice from last week was wrong and we must talk soon.", 750),
                            ("Hi, please leave a message after the tone.", None), ("To speak to Pat press 1.", None)):
            with self.subTest(first=first[:30]):
                path = self.make(first=first, span=span).step(self.status())
                t = json.loads(Path(path).read_text())["trusted"]
                self.assertEqual((t["far_end_kind"], t["decided_by"]), ("person", "model"))
                self.assertEqual(len(self.brainf.extractions), 1, "the message was read by the model")

    def test_a_caller_who_is_not_the_owner_is_not_answered_by_default(self):
        ib = self.make(owner=False, known=True)
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(self.svc.ops("answer"), [])
        self.assertEqual(self.lines, [])

    def test_allowlist_mode_answers_a_known_caller_and_never_an_unknown_one(self):
        ib = self.make(callers="allowlist", owner=False, known=True)
        self.assertIsNotNone(ib.step(self.status()))
        ib = self.make(callers="allowlist", owner=False, known=False)
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(self.svc.ops("answer"), [])

    def test_auto_answer_on_or_unknown_means_never_answering(self):
        for aa in (True, None):
            with self.subTest(auto_answer=aa):
                ib = self.make(auto_answer=aa)
                self.assertIsNone(ib.step(self.status()))
                self.assertEqual([o for o, _ in self.svc.log if o != "status"], [], "no event wait, no answer")

    def test_a_call_already_owned_is_left_alone(self):
        ib = self.make()
        self.svc.current = {"call_id": "out-1", "state": "active", "audio": True, "direction": "outgoing"}
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(self.svc.ops("answer"), [])

    def test_an_answer_the_service_refuses_is_not_retried_and_nothing_is_hung_up(self):
        ib = self.make(answer_reply={"status": "blocked_by_policy", "rule": "caller_not_on_allowlist"})
        self.assertIsNone(ib.step(self.status()))
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(len(self.svc.ops("answer")), 1)
        self.assertEqual(self.svc.ops("hangup"), [], "the service said no: no call of ours exists")
        self.assertEqual(self.lines, [])

    def test_a_call_someone_else_answered_is_left_up(self):
        ib = self.make(answer_reply={"status": "duplicate", "already_answered": True})
        self.svc.current = None
        orig = self.svc.request

        def req(op, args=None, **kw):
            reply = orig(op, args, **kw)
            if op == "answer":             # answered through `sparephone answer` a moment before us
                self.svc.current = {"call_id": "in-1", "state": "active", "audio": True, "direction": "incoming"}
            return reply
        ib.request = req
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(self.svc.ops("hangup"), [])

    def test_an_unknown_answer_hangs_up_our_call_even_without_audio(self):
        ib = self.make(answer_reply={"status": "unknown", "rule": "answer_not_active"})
        orig = self.svc.request

        def req(op, args=None, **kw):
            reply = orig(op, args, **kw)
            if op == "answer":
                self.svc.current = {"call_id": "in-1", "state": "active", "audio": False, "direction": "incoming"}
            return reply
        ib.request = req
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(self.svc.ops("hangup"), [{"call_id": "in-1"}])
        self.assertEqual(self.lines, [])

    def test_no_reply_to_the_answer_checks_status_and_leaves_a_call_that_is_not_ours(self):
        ib = self.make()
        orig = self.svc.request

        def req(op, args=None, **kw):
            if op == "answer":
                self.svc.log.append((op, dict(args or {})))
                raise client.ServiceDown("no reply")
            return orig(op, args, **kw)
        ib.request = req
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(self.svc.ops("hangup"), [])

    def test_no_audio_hangs_up_and_writes_a_result(self):
        ib = self.make()
        orig = self.svc.request

        def no_audio(op, args=None, **kw):
            reply = orig(op, args, **kw)
            if op == "answer" and self.svc.current:
                self.svc.current = dict(self.svc.current, audio=False)
            return reply
        ib.request = no_audio
        path = ib.step(self.status())
        self.assertEqual(json.loads(Path(path).read_text())["trusted"]["status"], "no_audio")
        self.assertEqual(self.svc.ops("hangup"), [{"call_id": "in-1"}])
        self.assertEqual(self.lines, [])

    def test_the_hourly_cap(self):
        ib = self.make()
        ib.answered_at = [self.clock.now()] * inbound.ANSWERS_PER_HOUR
        self.assertIsNone(ib.step(self.status()))
        self.assertEqual(self.svc.ops("answer"), [])
        self.assertTrue(any("last hour" in x for x in self.err))


class TestAgainstTheRealService(InboundCase):
    """The service side is the real PhoneService (sparephone/service.py) on the repo's FakeBackend: its status,
    wait_for_event, answer and hangup ops, its allowlist and its own event of the ringing call. Only the call audio
    (the caller) is the talk tests' fake line."""

    def setUp(self):
        super().setUp()
        from fakes import OWNER, STRANGER, FakeBackend
        from sparephone import policy
        from sparephone.service import PhoneService
        self.OWNER, self.STRANGER = OWNER, STRANGER
        cfg = self.dir / "config.toml"
        policy.write_config(cfg, OWNER, inbound_answer="allowlist")
        self.be = FakeBackend()
        self.real = PhoneService(self.be, config_path=cfg, state_dir=self.dir / "svc-state",
                                 state_file=self.dir / "call-state.json")
        self.real.caller_id_wait = 0.3
        self.real._check_routing()
        self.stopping = False

        def poll():
            while not self.stopping:
                self.real.poll_calls_once()
                time.sleep(0.02)
        self.poller = threading.Thread(target=poll, daemon=True)
        self.poller.start()
        self.addCleanup(self.poller.join)
        self.addCleanup(setattr, self, "stopping", True)

    def request(self, op, args=None, timeout=None, path=None):
        self.log.append(op)
        return getattr(self.real, "op_" + op)(**(args or {}))

    def run_one(self, number, callers="owner"):
        ib = self.make(callers=callers)
        self.log = []
        ib.request = self.request
        status = self.request("status")
        self.assertIs(status["auto_answer"], False)
        self.be.ring(number)
        path = None
        for _ in range(4):                 # wall-clock waits for the service's own threads: bounded
            path = ib.step(self.request("status"), timeout=1.0)
            if path is not None or "answer" in self.log:
                break
        return path

    def test_the_owner_ringing_is_answered_talked_to_and_hung_up(self):
        path = self.run_one(self.OWNER)
        self.assertIsNotNone(path, "answered through the real answer op")
        t = json.loads(Path(path).read_text())["trusted"]
        self.assertEqual((t["direction"], t["caller_is_owner"], t["far_end_kind"]), ("incoming", True, "person"))
        self.assertIn("hangup", self.log)
        self.assertIsNone(self.request("status")["call"], "the service owns no call afterwards")
        self.assertNotIn(self.OWNER.replace("+", ""), Path(path).read_text().replace("+", ""))

    def test_a_stranger_is_never_answered_even_in_allowlist_mode(self):
        self.assertIsNone(self.run_one(self.STRANGER, callers="allowlist"))
        self.assertNotIn("answer", self.log)
        self.assertFalse(any(a[0] == "answer" for a in self.be.log))


class TestSettings(InboundCase):
    def test_off_by_default_and_nothing_is_built(self):
        cfg = from_dict({"opening": "Hi."})
        self.assertEqual((cfg.inbound_brief, cfg.inbound_callers), ("", "owner"))
        self.assertIsNone(vcli.make_inbound(cfg, None))
        self.assertEqual(vcli.inbound_check(cfg), [])

    def test_set_it_builds_an_answerer_with_its_state_in_the_talk_folder(self):
        cfg = from_dict({"opening": "Hi.", "inbound_brief": str(self.brief_path), "inbound_callers": "allowlist"})
        ib = vcli.make_inbound(cfg, None, request=lambda *a, **k: {})
        self.assertEqual((ib.callers, ib.brief.opening, ib.vcfg.opening), ("allowlist", OPENING, with_opener(OPENING)))
        self.assertEqual(ib.store.root, self.dir / "state" / "talk")
        self.assertEqual([lvl for lvl, _ in vcli.inbound_check(cfg, lambda *a, **k: {"auto_answer": False})], ["ok"])

    def test_callers_is_a_choice(self):
        with self.assertRaises(ConfigError):
            from_dict({"opening": "Hi.", "inbound_callers": "any"})

    def test_a_recording_inbound_brief_is_refused(self):
        p = self.write("rec.toml", INBOUND_BRIEF + "record = true\n")
        with self.assertRaises(talk.TalkError):
            inbound.load_inbound_brief(p)
        self.assertEqual(vcli.inbound_check(from_dict({"opening": "Hi.", "inbound_brief": str(p)}))[0][0], "FAIL")

    def test_a_world_readable_brief_is_refused(self):
        p = self.write("wide.toml", INBOUND_BRIEF, mode=0o644)
        with self.assertRaises(talk.TalkError):
            inbound.load_inbound_brief(p)

    def test_the_example_brief_in_docs_loads(self):
        src = Path(__file__).resolve().parents[2] / "docs" / "examples" / "inbound-brief.example.toml"
        p = self.write("example.toml", src.read_text())
        inbound.load_inbound_brief(p)

    def test_check_says_when_auto_answer_keeps_the_agent_from_answering(self):
        def req(aa):
            return lambda op, timeout=None: {"status": "ok", "auto_answer": aa, "call": None}
        cfg = from_dict({"opening": "Hi.", "inbound_brief": str(self.brief_path)})
        for aa in (True, None):
            self.assertIn(("info", vcli.INBOUND_OFF_NOTE), vcli.inbound_check(cfg, req(aa)))
        self.assertNotIn(("info", vcli.INBOUND_OFF_NOTE), vcli.inbound_check(cfg, req(False)))
        self.assertEqual(vcli.inbound_check(from_dict({"opening": "Hi."}), req(True)), [], "not set: no line, no read")


if __name__ == "__main__":
    unittest.main()
