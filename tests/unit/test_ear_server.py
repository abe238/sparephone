"""The ear server (sparephone/voice/ear_server.py) with a FAKE engine: protocol, every 400, 403, bind refusal, 503 when
busy, hints only to engines that take them, and no words in the log. No model, no network beyond 127.0.0.1."""
import base64
import http.client
import json
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone.voice import ear_server as es  # noqa: E402
from sparephone.voice.interfaces import SttEvent  # noqa: E402

SECRET = "zebra-secret-words"
HINT = "hint-phrase-xyz"


class FakeStream:
    def __init__(self, engine, hints=None):
        self.engine, self.hints, self.pcm, self.done = engine, hints, b"", False

    def feed(self, pcm):
        self.pcm += pcm

    def finish(self):
        self.engine.calls.append((len(self.pcm), self.hints))
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        time.sleep(self.engine.delay)
        self.done = True

    def poll(self):
        if not self.done:
            return []
        if self.engine.fail:
            return [SttEvent("error", why="RuntimeError")]
        return [SttEvent("final", getattr(self.engine, "text", SECRET))]


class FakeEngine:
    def __init__(self, delay=0.0, fail=False):
        self.delay, self.fail, self.calls = delay, fail, []

    def open(self):
        return FakeStream(self)


class FakeHintEngine(FakeEngine):
    takes_hints = True
    hints = "auto"

    def open_pager(self, nbest=1, hints=()):
        return FakeStream(self, tuple(hints))


def logged(cm, n, timeout_s=2.0):
    """Wait until `n` log lines are captured. The server writes its reply and only then logs (_finish), so under a
    loaded CPU the line can arrive after the client has its answer (seen in full-suite runs, 2026-12-01)."""
    end = time.monotonic() + timeout_s
    while len(cm.output) < n and time.monotonic() < end:
        time.sleep(0.01)


def pcm_b64(n_samples=1600):
    return base64.b64encode(b"\x01\x00" * n_samples).decode()


class Rig:
    def __init__(self, engine, allow=()):
        self.engine = engine
        self.server = es.EarServer(("127.0.0.1", 0), es.EngineAdapter(engine, "fake"), allow)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"} if headers is None else headers
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data)

    def post(self, obj, **kw):
        return self.call("POST", "/v1/transcribe", json.dumps(obj) if not isinstance(obj, (bytes, str)) else obj, **kw)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    engine_cls = FakeEngine

    def setUp(self):
        self.rig = Rig(self.engine_cls())
        self.addCleanup(self.rig.stop)


class TestProtocol(Base):
    def test_health(self):
        status, body = self.rig.call("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "engine": "fake", "ready": True, "max_audio_s": 30, "version": 1})

    def test_transcribe_happy_path_echoes_id(self):
        status, body = self.rig.post({"pcm_b64": pcm_b64(16000), "id": "abc"})
        self.assertEqual(status, 200)
        self.assertEqual((body["text"], body["engine"], body["used_hints"], body["rechecked"], body["audio_ms"],
                          body["id"]), (SECRET, "fake", False, False, 1000, "abc"))
        self.assertIsInstance(body["ms"], int)

    def test_id_is_left_out_when_not_sent(self):
        self.assertNotIn("id", self.rig.post({"pcm_b64": pcm_b64()})[1])

    def test_other_paths_are_404(self):
        self.assertEqual(self.rig.call("GET", "/nope")[0], 404)
        self.assertEqual(self.rig.post({"pcm_b64": pcm_b64()}, headers=None)[0], 200)
        c = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=5)
        c.request("POST", "/v1/other", body=b"{}", headers={"Content-Type": "application/json"})
        self.assertEqual(c.getresponse().status, 404)
        c.close()


class TestBadRequests(Base):
    def bad(self, obj, **kw):
        status, body = self.rig.post(obj, **kw)
        self.assertEqual((status, body["error"]), (400, "bad_request"), body)
        self.assertTrue(body["detail"])

    def test_bad_json(self):
        self.bad("{not json")

    def test_not_an_object(self):
        self.bad("[1]")

    def test_bad_base64(self):
        self.bad({"pcm_b64": "!!!not base64!!!"})

    def test_missing_audio_field(self):
        self.bad({})

    def test_odd_byte_count(self):
        self.bad({"pcm_b64": base64.b64encode(b"\x00\x00\x00").decode()})

    def test_empty_audio(self):
        self.bad({"pcm_b64": ""})

    def test_over_30_seconds(self):
        self.bad({"pcm_b64": pcm_b64(16000 * 30 + 1)})

    def test_exactly_30_seconds_is_fine(self):
        self.assertEqual(self.rig.post({"pcm_b64": pcm_b64(16000 * 30)})[0], 200)

    def test_body_over_2_mb_is_refused_from_the_header_without_reading_it(self):
        c = http.client.HTTPConnection("127.0.0.1", self.rig.port, timeout=10)
        c.putrequest("POST", "/v1/transcribe")
        c.putheader("Content-Type", "application/json")
        c.putheader("Content-Length", str(2 * 1024 * 1024 + 1))
        c.endheaders()                                   # the body is never sent
        r = c.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["error"]), (400, "bad_request"))
        c.close()

    def test_wrong_content_type(self):
        self.bad({"pcm_b64": pcm_b64()}, headers={"Content-Type": "text/plain"})

    def test_bad_hints(self):
        for hints in ("rollback", [1], ["x" * 65], ["a"] * 65, {"a": 1}):
            with self.subTest(hints=hints):
                self.bad({"pcm_b64": pcm_b64(), "hints": hints})

    def test_hint_limits_are_inclusive(self):
        self.assertEqual(self.rig.post({"pcm_b64": pcm_b64(), "hints": ["x" * 64] * 64})[0], 200)

    def test_bad_id(self):
        self.bad({"pcm_b64": pcm_b64(), "id": "x" * 65})
        self.bad({"pcm_b64": pcm_b64(), "id": 5})


class TestEngineFailure(unittest.TestCase):
    def test_engine_error_is_500_with_the_class_name_only(self):
        rig = Rig(FakeEngine(fail=True))
        self.addCleanup(rig.stop)
        status, body = rig.post({"pcm_b64": pcm_b64()})
        self.assertEqual((status, body), (500, {"error": "engine", "detail": "RuntimeError"}))


class TestAllowlist(unittest.TestCase):
    def test_a_source_not_on_the_list_gets_403_before_the_body(self):
        rig = Rig(FakeEngine())
        self.addCleanup(rig.stop)
        rig.server.allow = {es.ipaddress.ip_address("100.64.0.1")}      # the test client is 127.0.0.1
        self.assertEqual(rig.call("GET", "/v1/health"), (403, {"error": "forbidden"}))
        self.assertEqual(rig.post({"pcm_b64": pcm_b64()}), (403, {"error": "forbidden"}))
        self.assertEqual(rig.engine.calls, [])

    def test_a_listed_source_is_served(self):
        rig = Rig(FakeEngine(), allow=es.parse_allow(["127.0.0.1"]))
        self.addCleanup(rig.stop)
        self.assertEqual(rig.call("GET", "/v1/health")[0], 200)


class TestBinding(unittest.TestCase):
    def test_refusals(self):
        for addr in ("0.0.0.0", "::", "192.0.2.10", "localhost", ""):
            with self.subTest(addr=addr), self.assertRaises(ValueError):
                es.check_bind(addr)

    def test_accepted(self):
        for addr in ("127.0.0.1", "::1", "100.64.0.1"):
            with self.subTest(addr=addr):
                es.check_bind(addr)

    def test_main_refuses_wildcard_and_missing_allow(self):
        self.assertEqual(es.main(["--bind", "0.0.0.0"]), 2)
        self.assertEqual(es.main(["--bind", "100.64.0.1"]), 2)        # tailnet address, no --allow
        self.assertEqual(es.main(["--bind", "127.0.0.1", "--allow", "nonsense"]), 2)


class TestBusy(unittest.TestCase):
    def test_a_third_waiting_request_gets_503(self):
        rig = Rig(FakeEngine(delay=0.6))
        self.addCleanup(rig.stop)
        results = []

        def go():
            results.append(rig.post({"pcm_b64": pcm_b64()})[0])
        ts = []
        for _ in range(3):                    # one running, two waiting
            t = threading.Thread(target=go)
            t.start()
            ts.append(t)
            time.sleep(0.05)
        status, body = rig.post({"pcm_b64": pcm_b64()})
        self.assertEqual((status, body), (503, {"error": "busy"}))
        for t in ts:
            t.join(10)
        self.assertEqual(sorted(results), [200, 200, 200])
        self.assertEqual(rig.post({"pcm_b64": pcm_b64()})[0], 200)      # the slots came back


class TestHints(unittest.TestCase):
    def test_hint_capable_engine_gets_them(self):
        rig = Rig(FakeHintEngine())
        self.addCleanup(rig.stop)
        status, body = rig.post({"pcm_b64": pcm_b64(), "hints": [HINT, "other"]})
        self.assertEqual((status, body["used_hints"]), (200, True))
        self.assertEqual(rig.engine.calls[0][1], (HINT, "other"))

    def test_no_hints_sent_means_not_used(self):
        rig = Rig(FakeHintEngine())
        self.addCleanup(rig.stop)
        self.assertFalse(rig.post({"pcm_b64": pcm_b64()})[1]["used_hints"])

    def test_engine_without_hints_ignores_them(self):
        rig = Rig(FakeEngine())
        self.addCleanup(rig.stop)
        body = rig.post({"pcm_b64": pcm_b64(), "hints": [HINT]})[1]
        self.assertFalse(body["used_hints"])
        self.assertIsNone(rig.engine.calls[0][1])

    def test_whisper_style_engine_with_hints_off_reports_false(self):
        e = FakeHintEngine()
        e.hints = "off"
        rig = Rig(e)
        self.addCleanup(rig.stop)
        self.assertFalse(rig.post({"pcm_b64": pcm_b64(), "hints": [HINT]})[1]["used_hints"])


class TestPrivacy(Base):
    def test_no_text_or_hints_in_the_log_and_one_line_per_request(self):
        with self.assertLogs("ear_server", level="DEBUG") as cm:
            self.rig.post({"pcm_b64": pcm_b64(), "hints": [HINT], "id": "idval"})
            logged(cm, 1)
            self.rig.post("{bad")
            logged(cm, 2)
            self.rig.call("GET", "/v1/health")
            logged(cm, 3)
        text = "\n".join(cm.output)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(HINT, text)
        self.assertEqual(len(cm.output), 3)
        self.assertIn("audio_ms=100", cm.output[0])
        self.assertIn("rechecked=0", cm.output[0])
        self.assertIn("status=200", cm.output[0])
        self.assertIn("status=400", cm.output[1])
        self.assertIn("127.0.0.1", cm.output[0])


class FakeWhisper:
    """Stands in for stt_whisper.WhisperStt: only the _heard call the hybrid makes."""

    def __init__(self, text):
        self.text, self.calls = text, []

    def _heard(self, pcm, voice_s=None, prompt=None):
        from sparephone.voice.interfaces import Heard
        self.calls.append((len(pcm), voice_s, prompt))
        return Heard(self.text)


class TestHybrid(unittest.TestCase):
    def rig(self, parakeet_text, whisper_text):
        engine = FakeEngine()
        engine.text = parakeet_text
        whisper = FakeWhisper(whisper_text)
        adapter = es.HybridAdapter(es.EngineAdapter(engine, "parakeet"), whisper)
        rig = Rig(engine)
        rig.server.adapter = adapter
        self.addCleanup(rig.stop)
        return rig, whisper

    def test_english_turn_is_not_rechecked(self):
        rig, whisper = self.rig("I can come on Thursday.", "never used")
        body = rig.post({"pcm_b64": pcm_b64(16000)})[1]
        self.assertEqual((body["text"], body["rechecked"], body["engine"]), ("I can come on Thursday.", False, "parakeet+en"))
        self.assertEqual(whisper.calls, [])

    def test_drift_is_rechecked_and_english_wins(self):
        rig, whisper = self.rig("\u010dty\u0159i", "Sure.")
        body = rig.post({"pcm_b64": pcm_b64(16000)})[1]
        self.assertEqual((body["text"], body["rechecked"]), ("Sure.", True))
        self.assertEqual(whisper.calls, [(32000, None, "")])          # the same audio, no prompt

    def test_drift_with_a_stock_phrase_on_a_short_turn_is_empty(self):
        rig, _ = self.rig("Zachodam.", "Thank you.")
        body = rig.post({"pcm_b64": pcm_b64(16000)})[1]
        self.assertEqual((body["text"], body["rechecked"]), ("", True))

    def test_log_line_has_rechecked_and_no_words(self):
        rig, _ = self.rig("Neibert.", "Neither.")
        with self.assertLogs("ear_server", level="DEBUG") as cm:
            rig.post({"pcm_b64": pcm_b64(16000)})
            logged(cm, 1)
        self.assertEqual(len(cm.output), 1)
        self.assertIn("rechecked=1", cm.output[0])
        for word in ("Neibert", "Neither"):
            self.assertNotIn(word, cm.output[0])


class TestRecheckModel(unittest.TestCase):
    def cache(self, *names):
        """A temp Hugging Face cache holding `names`, and an empty temp state folder (hermetic: never the real ones)."""
        import os
        import tempfile
        from unittest import mock
        from sparephone import envcompat
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d)
        for n in names:
            snap = Path(d, "hub", f"models--Systran--faster-whisper-{n}", "snapshots", "abc")
            snap.mkdir(parents=True)
            (snap / "model.bin").write_bytes(b"")
        env = {"HF_HUB_CACHE": os.path.join(d, "hub"), envcompat.new_name("STATE"): os.path.join(d, "state")}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        return d

    def test_small_en_first_then_medium(self):
        self.cache("medium", "small.en")
        self.assertEqual(es.resolve_recheck_model()[0], "small.en")

    def test_medium_when_small_en_is_missing(self):
        d = self.cache("medium")
        name, path = es.resolve_recheck_model()
        self.assertEqual(name, "medium")
        self.assertTrue(path.startswith(d))

    def test_none_when_neither_is_here(self):
        self.cache("base.en")
        self.assertIsNone(es.resolve_recheck_model())


class FakeTurbo:
    """Parakeet and turbo stand-ins for TurboGateAdapter, run on a real stt.OwnThread (no model)."""

    def __init__(self, pk="I can come Thursday.", tu="Thursday works.", delay=0.0, fail=False):
        self.pk, self.tu, self.delay, self.fail, self.prompts = pk, tu, delay, fail, []

    def parakeet(self, pcm):
        return self.pk

    def turbo(self, pcm, prompt):
        self.prompts.append(prompt)
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("turbo broke")
        return self.tu


class TestTurboGate(unittest.TestCase):
    def rig(self, fake, timeout_s=1.5):
        from sparephone.voice.stt import OwnThread
        rig = Rig(FakeEngine())
        rig.server.adapter = es.TurboGateAdapter(fake.parakeet, fake.turbo, OwnThread(), timeout_s)
        self.addCleanup(rig.stop)
        return rig

    def test_turbo_text_with_the_hints_for_the_question_type(self):
        fake = FakeTurbo()
        rig = self.rig(fake)
        status, body = rig.post({"pcm_b64": pcm_b64(), "qtype": "day_time", "hints": ["client words"]})
        self.assertEqual(status, 200)
        self.assertEqual((body["text"], body["engine"], body["engine_used"], body["gate_text_empty"], body["used_hints"]),
                         ("Thursday works.", "parakeet+turbo", "turbo", False, False))
        self.assertEqual(fake.prompts, [es.TYPE_HINTS["day_time"]])          # the server's hints, never the client's

    def test_every_qtype_maps_to_its_own_hints_and_unknown_is_free(self):
        from sparephone.voice.text import QTYPES
        self.assertEqual(set(QTYPES), set(es.TYPE_HINTS))
        fake = FakeTurbo()
        rig = self.rig(fake)
        for q in QTYPES:
            rig.post({"pcm_b64": pcm_b64(), "qtype": q})
        for junk in ("bogus", 7, None, ["yes_no"]):
            self.assertEqual(rig.post({"pcm_b64": pcm_b64(), "qtype": junk})[0], 200)
        rig.post({"pcm_b64": pcm_b64()})
        self.assertEqual(fake.prompts, [es.TYPE_HINTS[q] for q in QTYPES] + [es.TYPE_HINTS["free"]] * 5)
        self.assertEqual(es.TYPE_HINTS["yes_no"], "Yes. No. Sure. Yeah. Correct. There's no fee.")   # the bakeoff's string

    def test_parakeet_hears_nothing_then_empty_and_turbo_never_runs(self):
        for pk in ("", "  ", "Um.", "Hmm.", "[noise]"):           # fillers that are not a yes/no backchannel
            fake = FakeTurbo(pk=pk, tu="Yeah.")
            body = self.rig(fake).post({"pcm_b64": pcm_b64(), "qtype": "yes_no"})[1]
            self.assertEqual((body["text"], body["gate_text_empty"], body["engine_used"]), ("", True, "none"), pk)
            self.assertEqual(fake.prompts, [])

    def test_yes_no_backchannel_is_not_gated_away(self):
        cases = [("Mhm.", "", "Mm-hmm.", "parakeet"),             # turbo empty: Parakeet's, normalized
                 ("mm-hmm", "Thank you.", "Mm-hmm.", "parakeet"),  # turbo stock phrase: Parakeet's
                 ("Uh-huh.", ".", "Uh-huh.", "parakeet"),
                 ("Yep", "Okay.", "Yep.", "parakeet"),
                 ("uh-uh", "", "Uh-uh.", "parakeet"),
                 ("Nope.", "", "Nope.", "parakeet"),
                 ("Mhm.", "Yes.", "Yes.", "turbo"),               # turbo heard real words: turbo wins
                 ("Yeah.", "Yeah, that's right.", "Yeah, that's right.", "turbo")]
        for pk, tu, want, used in cases:
            fake = FakeTurbo(pk=pk, tu=tu)
            body = self.rig(fake).post({"pcm_b64": pcm_b64(), "qtype": "yes_no"})[1]
            self.assertEqual((body["text"], body["engine_used"], body["gate_text_empty"]), (want, used, False), pk)
            self.assertEqual(fake.prompts, [es.TYPE_HINTS["yes_no"]])

    def test_a_refused_turn_gets_one_turbo_pass_without_a_hint(self):
        """2026-12-02, call 5: turbo with the free hint gave a stock phrase and Parakeet's text was not English."""
        class Prompted(FakeTurbo):
            def turbo(self, pcm, prompt):
                self.prompts.append(prompt)
                return "Thank you." if prompt else self.retry

        fake = Prompted(pk="Zachodam.")
        fake.retry = "We're done."
        body = self.rig(fake).post({"pcm_b64": pcm_b64(), "qtype": "free"})[1]
        self.assertEqual((body["text"], body["engine_used"], body["dropped"]), ("We're done.", "turbo", "not_english"))
        self.assertEqual(fake.prompts, [es.TYPE_HINTS["free"], ""])
        fake = Prompted(pk="Zachodam.")
        fake.retry = "Thank you."                        # the retry's stock phrase is dropped the same way
        body = self.rig(fake).post({"pcm_b64": pcm_b64(), "qtype": "free"})[1]
        self.assertEqual((body["text"], body["engine_used"]), ("", "none"))
        fake = Prompted(pk="No.")                        # Parakeet's English is used: no second turbo pass
        fake.retry = "x"
        body = self.rig(fake).post({"pcm_b64": pcm_b64(), "qtype": "free"})[1]
        self.assertEqual((body["text"], body["engine_used"]), ("No.", "parakeet"))
        self.assertEqual(len(fake.prompts), 1)

    def test_backchannel_on_other_questions_keeps_the_gate(self):
        for q in ("free", "day_time", None):
            fake = FakeTurbo(pk="Mhm.", tu="Yeah.")
            body = self.rig(fake).post({"pcm_b64": pcm_b64(), "qtype": q})[1]
            self.assertEqual((body["text"], body["gate_text_empty"], body["engine_used"]), ("", True, "none"), q)
            self.assertEqual(fake.prompts, [])
        body = self.rig(FakeTurbo(pk="Yeah.", tu="Thank you.")).post({"pcm_b64": pcm_b64(), "qtype": "free"})[1]
        self.assertEqual(body["text"], "")                                 # today's stock-phrase rule, unchanged

    def test_backchannel_with_slow_turbo_returns_the_normalized_parakeet_text(self):
        body = self.rig(FakeTurbo(pk="mhm", delay=0.4), timeout_s=0.1).post({"pcm_b64": pcm_b64(), "qtype": "yes_no"})[1]
        self.assertEqual((body["text"], body["engine_used"]), ("Mm-hmm.", "parakeet"))

    def test_a_longer_turn_is_not_a_backchannel(self):
        self.assertIsNone(es.backchannel("Mhm, yes."))
        self.assertIsNone(es.backchannel("yeah yeah"))
        self.assertEqual(es.backchannel("Mm-hmm."), "Mm-hmm.")

    def test_stock_phrase_rule(self):
        cases = [("Zachodam.", "Thank you.", ""),               # stock, no shared word: dropped
                 ("Okay, thank you.", "Thank you.", "Thank you."),  # stock, shares a word: kept
                 ("OK.", "Okay.", "Okay."),                       # ok and okay are the same word
                 ("jest", "Yes.", "Yes."),                        # not a stock phrase: turbo wins
                 ("Bye now", "Bye.", "Bye."),
                 ("dva", "Bye-bye.", ""),
                 ("words", ".", "words"),                         # turbo heard nothing: Parakeet's plain English
                 ("Zachodam.", ".", ""),                          # ...but never Parakeet's non-English text
                 ("No.", "Thank you.", "No."),                    # 2026-12-02: a short answer under the free hint
                 ("Okay.", "Thank you.", ""),                     # Parakeet's own stock phrase stays empty
                 ("en", "Thank you.", ""),                        # the bakeoff's non-speech turns stay empty
                 ("Yeah.", "Thank you.", "")]                     # a lone backchannel is not an answer here
        for pk, tu, want in cases:
            self.assertEqual(es.gate_rule(pk, tu)[0], want, (pk, tu))
        self.assertEqual(es.gate_rule("Zachodam.", "Thank you."), ("", "none"))
        self.assertEqual(es.gate_rule("No.", "Thank you."), ("No.", "parakeet"))
        self.assertEqual([es.fallback_refusal(t) for t in ("Okay.", "Yeah.", "Zachodam.", "No.")],
                         ["stock", "backchannel", "not_english", "none"])
        self.assertEqual(es.gate_rule("", "Yes."), ("", "none"))

    def test_slow_turbo_falls_back_to_parakeet_and_the_next_request_still_answers(self):
        fake = FakeTurbo(pk="parakeet words", tu="turbo words", delay=0.4)
        rig = self.rig(fake, timeout_s=0.1)
        body = rig.post({"pcm_b64": pcm_b64()})[1]
        self.assertEqual((body["text"], body["engine_used"], body["gate_text_empty"]), ("parakeet words", "parakeet", False))
        fake.delay = 0.0
        body = rig.post({"pcm_b64": pcm_b64()})[1]                          # waits for the late turbo, then answers
        self.assertEqual((body["text"], body["engine_used"]), ("turbo words", "turbo"))

    def test_failing_turbo_falls_back_to_parakeet(self):
        body = self.rig(FakeTurbo(pk="parakeet words", fail=True)).post({"pcm_b64": pcm_b64()})[1]
        self.assertEqual((body["text"], body["engine_used"]), ("parakeet words", "parakeet"))

    def test_log_has_qtype_and_engine_used_and_no_words(self):
        rig = self.rig(FakeTurbo(pk="parakeet secret", tu=SECRET))
        with self.assertLogs("ear_server", level="DEBUG") as cm:
            rig.post({"pcm_b64": pcm_b64(), "qtype": "number"})
            logged(cm, 1)
            rig.post({"pcm_b64": pcm_b64(), "qtype": "evil words here"})
            logged(cm, 2)
        text = "\n".join(cm.output)
        for word in (SECRET, "parakeet secret", "evil", es.TYPE_HINTS["number"]):
            self.assertNotIn(word, text)
        self.assertIn("qtype=number engine_used=turbo status=200", cm.output[0])
        self.assertIn("qtype=free engine_used=turbo status=200", cm.output[1])

    def test_old_engines_ignore_qtype_and_reply_as_before(self):
        rig = Rig(FakeEngine())
        self.addCleanup(rig.stop)
        status, body = rig.post({"pcm_b64": pcm_b64(), "qtype": "yes_no", "future_field": 1})
        self.assertEqual((status, body["text"]), (200, SECRET))
        self.assertNotIn("engine_used", body)
        self.assertNotIn("gate_text_empty", body)

    def test_missing_model_fails_at_start_with_a_plain_message(self):
        import os
        import tempfile
        from unittest import mock
        from sparephone.voice.engines import Unavailable
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d)
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": d}):
            with self.assertRaises(Unavailable) as cm:
                es.build_turbo_gate()
        self.assertIn("never downloaded", str(cm.exception))
        self.assertIn(es.TURBO_REPO, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
