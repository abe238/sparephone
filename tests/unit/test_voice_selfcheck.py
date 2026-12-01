"""The speech self check: `voice --check`, `page --check-speech` and the agent's start-up push a known clip through
the call's own path and fail unless it works. `voice --check` and the agent's start-up also ask the model one fixed
question through the call's own path. Fakes only; no model, no server, no files."""
import contextlib
import io
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "unit"))
from sparephone import pager  # noqa: E402
from sparephone.voice import brain, cli, config, engines, selfcheck, stt, tts  # noqa: E402
from sparephone.voice.audio import FRAME_BYTES  # noqa: E402
from sparephone.voice.interfaces import BrainEvent, SttEvent  # noqa: E402

try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False


class ThreadBound:
    """An engine whose work must run on the thread that built it, like Parakeet on newer MLX, but WITHOUT the fix."""
    engine_note = "bound (test)"

    def __init__(self):
        self.born = threading.get_ident()

    def open(self):
        def work(pcm):
            if threading.get_ident() != self.born:
                raise RuntimeError("There is no Stream(cpu, 1) in current thread.")
            return "ok"
        return stt.ThreadedSttStream(work)


class Good:
    engine_note = "good (test)"

    def __init__(self):
        self.frames = 0

    def open(self):
        outer = self

        class S(stt.ThreadedSttStream):
            def feed(self, frame):
                outer.frames += 1
                assert len(frame) <= FRAME_BYTES
                super().feed(frame)
        return S(lambda pcm: "")


class Hangs:
    engine_note = "hangs (test)"

    def open(self):
        gate = threading.Event()
        self.gate = gate
        return stt.ThreadedSttStream(lambda pcm: gate.wait(5) and "")


class FakeTtsStream:
    def __init__(self, audio=b"\x01\x00" * 800, fail=False):
        self.audio, self.failed, self.done, self.pushed, self.cancelled = audio, fail, False, [], False

    def push(self, text):
        self.pushed.append(text)

    def finish(self):
        pass

    def read(self, n):
        out, self.audio = self.audio[:n], self.audio[n:]
        if not self.audio and not self.failed:
            self.done = True
        return out

    def cancel(self):
        self.cancelled = True


class FakeTts:
    engine_note = "faketts (test)"

    def __init__(self, **kw):
        self.kw = kw

    def open(self):
        self.stream = FakeTtsStream(**self.kw)
        return self.stream


REPLY = "Yes, zucchini, I can hear you."               # the model's words: must never reach a printed line
HOST = "model-box.example"                            # a made-up host for the model server: must never reach one either


class FakeBrainStream:
    def __init__(self, events, delay_s=0.0):
        self.events, self.ready_at, self.cancelled = list(events), time.monotonic() + delay_s, False

    def poll(self):
        if time.monotonic() < self.ready_at:
            return []
        out, self.events = self.events, []
        return out

    def cancel(self):
        self.cancelled = True


class FakeBrain:
    """Scripted like the session's fake: one list of events (and a delay before them) per start(); the last one repeats."""

    def __init__(self, *scripts, model="test-model", delays=(0.0,)):
        self.scripts = scripts or ([BrainEvent("text", REPLY), BrainEvent("done")],)
        self.model, self.delays, self.calls, self.streams = model, delays, [], []

    def start(self, system, messages):
        n = len(self.calls)
        self.calls.append((system, messages))
        self.streams.append(FakeBrainStream(self.scripts[min(n, len(self.scripts) - 1)], self.delays[min(n, len(self.delays) - 1)]))
        return self.streams[-1]


class PrimedBrain(FakeBrain):
    def prime(self, system, messages):
        raise AssertionError("the self check asks through start, as a call's turn does")


def voice_cfg(**kw):
    return config.from_dict(dict({"owner_name": "Pat Example", "callback_number": "five five five, zero one zero zero"}, **kw))


def ollama_with(post):
    b = brain.OllamaBrain("gemma-test", "http://127.0.0.1:11434")
    b.url = f"http://{HOST}:11434"                    # as if the model server were on another machine
    b._post = post
    return b


def fake_claude(texts=(), raises=None):
    calls = []

    class Stream:
        text_stream = iter(texts)

        def __enter__(s):
            return s

        def __exit__(s, *a):
            return False

        def get_final_message(s):
            return types.SimpleNamespace(stop_reason="end_turn", content=[])

    def make(**kw):
        calls.append(kw)
        if raises:
            raise raises
        return Stream()
    return types.SimpleNamespace(messages=types.SimpleNamespace(stream=make)), calls


class TestBrainCheck(unittest.TestCase):
    def test_a_model_that_answers_passes_with_the_fixed_line_and_no_reply_text(self):
        b, cfg = FakeBrain(), voice_cfg(brain="ollama", goal="book a table")
        ok, text = selfcheck.check_brain(b, cfg, False)
        self.assertTrue(ok, text)
        self.assertRegex(text, r"^brain ollama \(test-model\) answered, first text in \d+\.\d s$")
        self.assertNotIn("zucchini", text)
        self.assertNotIn("tokens", text)                         # a local model costs nothing

    def test_it_asks_the_way_a_call_does_and_cancels_at_the_first_text(self):
        b, cfg = FakeBrain(), voice_cfg(brain="ollama", goal="book a table")
        selfcheck.check_brain(b, cfg, False)
        self.assertEqual(b.calls, [(config.system_prompt(cfg, False), [{"role": "user", "content": selfcheck.BRAIN_TURN}])])
        self.assertTrue(b.streams[0].cancelled)

    def test_the_claude_brain_makes_one_exchange_and_says_it_uses_tokens(self):
        client, calls = fake_claude([REPLY, " More."])
        cfg = voice_cfg()
        ok, text = selfcheck.check_brain(brain.ClaudeBrain("claude-test", client=client), cfg, True)
        self.assertTrue(ok, text)
        self.assertRegex(text, r"^brain claude \(claude-test\) answered, first text in \d+\.\d s \(one short request that carries the call's instructions\)$")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["system"][0]["text"], config.system_prompt(cfg, True))
        self.assertEqual([t["name"] for t in calls[0]["tools"]], ["end_call"])     # the same request a call's turn makes

    def test_no_text_in_time_is_a_timeout_and_the_stream_is_cancelled(self):
        b = FakeBrain([])
        ok, text = selfcheck.check_brain(b, voice_cfg(brain_timeout_s=0.2), True)
        self.assertEqual((ok, text), (False, "brain claude (test-model) failed its self check (timed out after 0.2 s)"))
        self.assertTrue(b.streams[0].cancelled)
        self.assertEqual(len(b.calls), 1)                        # no second try for a brain without a prime()

    def test_a_server_that_is_not_there_is_not_reachable_and_its_address_is_not_printed(self):
        def post(payload):
            raise urllib.error.URLError(ConnectionRefusedError(f"cannot connect to {HOST}"))
        ok, text = selfcheck.check_brain(ollama_with(post), voice_cfg(brain="ollama"), False)
        self.assertEqual((ok, text), (False, "brain ollama (gemma-test) failed its self check (not reachable)"))

    def test_a_missing_model_is_model_not_found(self):
        def post(payload):
            raise urllib.error.HTTPError(f"http://{HOST}:11434/api/chat", 404, f"not found at {HOST}", {}, io.BytesIO())
        ok, text = selfcheck.check_brain(ollama_with(post), voice_cfg(brain="ollama"), False)
        self.assertEqual((ok, text), (False, "brain ollama (gemma-test) failed its self check (model not found)"))

    def test_other_failures_get_fixed_words_or_the_type_name_never_the_message(self):
        E = urllib.error
        for err, want in ((E.URLError(TimeoutError(HOST)), "timed out"), (TimeoutError(HOST), "timed out"),
                          (E.HTTPError(f"http://{HOST}", 401, HOST, {}, io.BytesIO()), "the API key was refused"),
                          (E.HTTPError(f"http://{HOST}", 500, HOST, {}, io.BytesIO()), "the model server answered with error 500"),
                          (ConnectionResetError(HOST), "not reachable"), (KeyError(HOST), "KeyError"),
                          (None, "the model gave no reply")):
            self.assertEqual(selfcheck._brain_reason(err, "ollama"), want)
            if isinstance(err, E.HTTPError):
                err.close()

    def test_claude_without_a_key_says_so(self):
        client, _ = fake_claude(raises=TypeError(f"Could not resolve authentication method for {HOST}"))
        b = brain.ClaudeBrain("claude-test", client=client)
        with mock.patch.dict(os.environ):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
            ok, text = selfcheck.check_brain(b, voice_cfg(), True)
        self.assertEqual((ok, text), (False, "brain claude (claude-test) failed its self check (no API key: set ANTHROPIC_API_KEY)"))
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "placeholder"}):
            ok, text = selfcheck.check_brain(b, voice_cfg(), True)
        self.assertEqual((ok, text), (False, "brain claude (claude-test) failed its self check (TypeError)"))

    def test_a_reply_with_no_words_or_a_bare_failure_fails(self):
        cfg = voice_cfg()
        self.assertIn("(answered with no text)", selfcheck.check_brain(FakeBrain([BrainEvent("text", " "), BrainEvent("done")]), cfg, True)[1])
        self.assertIn("(the model gave no reply)", selfcheck.check_brain(FakeBrain([BrainEvent("failed")]), cfg, True)[1])

    def test_a_start_that_raises_fails_with_the_type_name_only(self):
        class Bad:
            model = "m"

            def start(self, system, messages):
                raise RuntimeError(f"secret words about {HOST}")
        ok, text = selfcheck.check_brain(Bad(), voice_cfg(brain="ollama"), False)
        self.assertEqual((ok, text), (False, "brain ollama (m) failed its self check (RuntimeError)"))

    def test_a_local_model_that_was_still_loading_is_judged_on_a_second_run(self):
        """A call primes the model while the opening plays, so the first request of a cold model is not a call's turn."""
        b = PrimedBrain(delays=(1.0, 0.0))
        ok, text = selfcheck.check_brain(b, voice_cfg(brain="ollama", brain_timeout_s=0.5), False, load_s=10)
        self.assertTrue(ok, text)
        self.assertRegex(text, r"answered, first text in \d+\.\d s \(the first run took \d+\.\d s while the model loaded\)$")
        self.assertEqual(len(b.calls), 2)
        self.assertTrue(all(st.cancelled for st in b.streams))

    def test_a_local_model_that_stays_slow_fails_on_the_second_run(self):
        b = PrimedBrain(delays=(0.6, 5.0))
        ok, text = selfcheck.check_brain(b, voice_cfg(brain="ollama", brain_timeout_s=0.3), False, load_s=10)
        self.assertEqual((ok, text), (False, "brain ollama (test-model) failed its self check (timed out after 0.3 s)"))

    def test_a_warm_local_model_is_asked_once(self):
        b = PrimedBrain()
        self.assertTrue(selfcheck.check_brain(b, voice_cfg(brain="ollama"), False)[0])
        self.assertEqual(len(b.calls), 1)


class TestBrainLeavesMachineNote(unittest.TestCase):
    def cfg(self, **kw):
        return config.from_dict(dict({"opening": "x"}, **kw))

    def test_a_local_ollama_gets_no_note(self):
        for url in ("http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434"):
            self.assertIsNone(cli.brain_leaves_machine(self.cfg(brain="ollama", ollama_url=url)), url)

    def test_a_remote_ollama_gets_the_fixed_note_without_the_address(self):
        c = self.cfg(brain="ollama", ollama_remote_ok=True, ollama_url="http://100.64.0.7:11434")
        note = cli.brain_leaves_machine(c)
        self.assertEqual(note, cli.REMOTE_OLLAMA_NOTE)
        self.assertNotIn("100.64", note)
        with mock.patch.object(selfcheck, "check_brain", return_value=(True, "brain ollama (m) answered")):
            lines = cli.brain_check(c, (None, None, None, None, False))
        self.assertEqual(lines, [("ok", "brain ollama (m) answered"), ("info", cli.REMOTE_OLLAMA_NOTE)])

    def test_claude_gets_its_note_and_the_pager_brain_none_gets_nothing(self):
        self.assertEqual(cli.brain_leaves_machine(self.cfg(brain="claude")), cli.CLAUDE_NOTE)
        self.assertIsNone(cli.brain_leaves_machine(self.cfg(brain="none")))


class TestSttCheck(unittest.TestCase):
    def test_the_tone_is_one_second_of_call_audio(self):
        self.assertEqual(len(selfcheck.tone()), 32000)

    def test_a_working_engine_passes_and_says_it_was_a_tone(self):
        eng = Good()
        ok, text = selfcheck.check_stt(eng, 10)
        self.assertTrue(ok, text)
        self.assertIn("without error", text)
        self.assertIn("not checked", text)
        self.assertEqual(eng.frames, 100)                        # the clip runs twice: the second run is the one that is timed

    def test_an_engine_that_errors_on_the_call_thread_fails_naming_the_engine_and_the_exception(self):
        ok, text = selfcheck.check_stt(ThreadBound(), 10)
        self.assertFalse(ok)
        self.assertIn("bound", text)
        self.assertIn("RuntimeError", text)
        self.assertNotIn("Stream(cpu", text)                     # the exception's type name, never its text

    def test_an_engine_that_answers_too_late_fails(self):
        eng = Hangs()
        ok, text = selfcheck.check_stt(eng, 0.3)
        eng.gate.set()
        self.assertFalse(ok)
        self.assertIn("no answer within 0.3 s", text)

    def test_an_open_that_raises_fails(self):
        class Bad:
            engine_note = "bad (x)"

            def open(self):
                raise OSError("secret words")
        ok, text = selfcheck.check_stt(Bad(), 5)
        self.assertEqual((ok, "OSError" in text, "secret" in text), (False, True, False))

    @unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: the Parakeet engine cannot run here")
    def test_the_real_parakeet_engine_passes_from_another_thread(self):
        """The bug itself: built on this thread, used from the self check's thread."""
        from test_voice_stt_memory import ThreadBoundModel, fake_mlx_modules
        mods = fake_mlx_modules()
        mods["parakeet_mlx"].from_pretrained = lambda name: ThreadBoundModel()
        with mock.patch.dict(sys.modules, mods):
            ok, text = selfcheck.check_stt(stt.ParakeetStt(), 10)
        self.assertTrue(ok, text)


class TestTtsCheck(unittest.TestCase):
    def test_audio_back_passes(self):
        e = FakeTts()
        ok, text = selfcheck.check_tts(e, 5)
        self.assertTrue(ok, text)
        self.assertEqual(e.stream.pushed, ["hello there"])
        self.assertTrue(e.stream.cancelled)

    def test_a_failed_or_silent_engine_fails(self):
        self.assertFalse(selfcheck.check_tts(FakeTts(fail=True, audio=b""), 5)[0])
        self.assertFalse(selfcheck.check_tts(FakeTts(audio=b""), 5)[0])

    def test_a_named_http_engine_with_no_server_fails(self):
        """tts = "http" built the way engines.py builds it, pointed at a port nothing listens on (loopback only)."""
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                              # nothing listens here now
        eng = tts.HttpTts(f"http://127.0.0.1:{port}/speak")
        eng.engine_note = "http (set in voice.toml)"
        ok, text = selfcheck.check_tts(eng, 5)
        self.assertFalse(ok)
        self.assertIn("http", text)

    def test_a_mac_with_auto_and_nothing_listening_is_a_failed_check_not_an_ok(self):
        """auto falls back to an unprobed http on a Mac; the self check is what turns that into a failure."""
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cfg = types.SimpleNamespace(tts="auto", tts_url=f"http://127.0.0.1:{port}/speak", tts_phonon_url=f"http://127.0.0.1:{port}",
                                    tts_voice="", tts_cancel_url="", tts_remote_ok=False)
        picked = engines.pick_tts(cfg, system="Darwin")
        self.assertEqual(picked.name, "http")                   # the unprobed last resort, as before
        ok, _ = selfcheck.check_tts(picked.engine, 5)
        self.assertFalse(ok)


class TestWiring(unittest.TestCase):
    def test_check_engines_reports_both_and_failures_filters(self):
        res = selfcheck.check_engines(Good(), FakeTts(audio=b""))
        self.assertEqual([lvl for lvl, _ in res], ["ok", "FAIL"])
        self.assertEqual(len(selfcheck.failures(res)), 1)


class VoiceCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        path = Path(self._tmp.name) / "voice.toml"
        path.write_text('owner_name = "Pat Example"\ncallback_number = "five five five, zero one zero zero"\nbrain = "ollama"\n')
        self.path = path
        p = mock.patch.dict(os.environ, {"SPAREPHONE_VOICE_CONFIG": str(path)})
        p.start()
        self.addCleanup(p.stop)

    def run_cli(self, engs, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "build_engines", lambda cfg: engs), \
                mock.patch.object(cli, "preconditions", lambda: [("ok", "fine")]), \
                mock.patch.object(cli.client, "request", side_effect=AssertionError("must not reach the service")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_check_fails_when_the_engine_fails_its_self_check(self):
        code, out, _ = self.run_cli((ThreadBound(), FakeBrain(), FakeTts(), None, False), "--check")
        self.assertEqual(code, 1)
        self.assertIn("FAIL: speech to text engine bound failed its self check (RuntimeError)", out)

    def test_check_passes_with_working_engines(self):
        code, out, _ = self.run_cli((Good(), FakeBrain(), FakeTts(), None, False), "--check")
        self.assertEqual(code, 0, out)
        self.assertIn("ok: speech to text engine good ran", out)
        self.assertIn("ok: text to speech engine faketts spoke", out)
        self.assertRegex(out, r"(?m)^ok: brain ollama \(test-model\) answered, first text in \d+\.\d s$")
        self.assertNotIn("zucchini", out)

    def unreachable(self):
        def post(payload):
            raise urllib.error.URLError(ConnectionRefusedError(f"cannot connect to {HOST}"))
        return ollama_with(post)

    def test_check_fails_when_the_model_is_not_reachable_and_prints_no_address(self):
        code, out, err = self.run_cli((Good(), self.unreachable(), FakeTts(), None, False), "--check")
        self.assertEqual(code, 1)
        self.assertIn("FAIL: brain ollama (gemma-test) failed its self check (not reachable)", out)
        self.assertIn("ok: speech to text engine good ran", out)   # the other checks still report
        self.assertNotIn(HOST, out + err)

    def test_check_fails_when_the_model_does_not_answer_in_time(self):
        with open(self.path, "a") as f:
            f.write("brain_timeout_s = 0.2\n")
        code, out, _ = self.run_cli((Good(), FakeBrain([]), FakeTts(), None, False), "--check")
        self.assertEqual(code, 1)
        self.assertIn("FAIL: brain ollama (test-model) failed its self check (timed out after 0.2 s)", out)

    def test_the_agent_refuses_to_start_when_the_model_is_not_reachable(self):
        code, out, err = self.run_cli((Good(), self.unreachable(), FakeTts(), None, False), "--once")
        self.assertEqual(code, 2)
        self.assertIn("voice model: brain ollama (gemma-test) failed its self check (not reachable). The agent did not start", err)
        self.assertNotIn(HOST, out + err)

    def gate(self, *answers):
        """Run the start gate with brain_check answering in turn; returns (code or the exception, calls, sleeps)."""
        calls, sleeps = [], []

        def fake(cfg, engines):
            calls.append(1)
            return [answers[min(len(calls), len(answers)) - 1]]
        with mock.patch.object(cli, "brain_check", fake), mock.patch.object(cli.time, "sleep", sleeps.append):
            try:
                code = self.run_cli((Good(), FakeBrain(), FakeTts(), None, False), "--once")[0]
            except AssertionError as e:                    # run_cli's "must not reach the service": the gate let it through
                code = e
        return code, len(calls), sleeps

    def test_one_passing_blip_does_not_refuse_the_start(self):
        for reason in ("rate limited", "timed out after 8 s", "not reachable"):
            with self.subTest(reason=reason):
                code, calls, sleeps = self.gate(("FAIL", f"brain claude (m) failed its self check ({reason})"),
                                                ("ok", "brain claude (m) answered, first text in 0.5 s"))
                self.assertIsInstance(code, AssertionError)        # past the gate, on to waiting for a call
                self.assertEqual((calls, sleeps), (2, [cli.GATE_RETRY_S]))

    def test_a_failure_that_stays_refuses_after_one_retry_and_others_are_not_retried(self):
        code, calls, sleeps = self.gate(("FAIL", "brain ollama (m) failed its self check (not reachable)"))
        self.assertEqual((code, calls, sleeps), (2, 2, [cli.GATE_RETRY_S]))
        code, calls, sleeps = self.gate(("FAIL", "brain ollama (m) failed its self check (model not found)"))
        self.assertEqual((code, calls, sleeps), (2, 1, []))

    def test_the_start_check_does_not_ask_the_model_when_a_speech_engine_already_failed(self):
        b = FakeBrain()
        code, _, err = self.run_cli((ThreadBound(), b, FakeTts(), None, False), "--once")
        self.assertEqual((code, b.calls), (2, []))
        self.assertIn("speech to text engine bound", err)

    def test_a_failing_tts_fails_the_check(self):
        code, out, _ = self.run_cli((Good(), FakeBrain(), FakeTts(audio=b""), None, False), "--check")
        self.assertEqual(code, 1)
        self.assertIn("FAIL: text to speech engine faketts", out)

    def test_the_agent_refuses_to_start_before_waiting_for_a_call(self):
        code, out, err = self.run_cli((ThreadBound(), FakeBrain(), FakeTts(), None, False), "--once")
        self.assertEqual(code, 2)
        self.assertIn("The agent did not start", err)
        self.assertIn("RuntimeError", err)
        self.assertEqual(out, "")


class PagerCheck(unittest.TestCase):
    def run_pager(self, engs):
        out, err = io.StringIO(), io.StringIO()
        deps = {"vcfg": types.SimpleNamespace(pager_stt="vosk"), "engines": lambda: engs}   # named: the missing-hints exit does not apply
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pager.main(["--check-speech"], deps)
        return code, out.getvalue(), err.getvalue()

    def test_a_failing_engine_exits_13(self):
        code, out, _ = self.run_pager((ThreadBound(), FakeTts(), None))
        self.assertEqual(code, pager.EXIT_UNAVAILABLE)
        self.assertIn("FAIL: speech to text engine bound failed its self check (RuntimeError)", out)

    def test_working_engines_exit_0(self):
        code, out, _ = self.run_pager((Good(), FakeTts(), None))
        self.assertEqual(code, 0, out)
        self.assertIn("page: ok: speech to text engine good ran", out)


class DebugReason(unittest.TestCase):
    """A failed reply leaves its reason word and the exception's type name in the debug log, nothing else."""

    def run_failed_call(self, why):
        from test_voice_session import opened
        from voice_fakes import FakeSttStream, Sim
        recs = []

        class Erroring(FakeSttStream):
            def poll(self):
                return [SttEvent("error", why=why)] if self.ready_at and self.stt.clock.now() >= self.ready_at else []
        sim = opened(Sim(texts={1: "Hello there."}))
        sim.stt.open = lambda: Erroring(sim.stt)
        sim.session.dbg = types.SimpleNamespace(record=lambda kind, **f: recs.append((kind, f)), audio=lambda *a: None,
                                           turn_wav=lambda f: None)
        sim.speak(3100, 4000, 1)
        sim.run(3100 + 900 + 3000)
        return [f for k, f in recs if k == "reply_failed"]

    def test_stt_error_carries_the_reason_word_and_the_type_name(self):
        got = self.run_failed_call("RuntimeError")
        self.assertEqual([(f["why"], f["error"]) for f in got][:1], [("stt", "RuntimeError")])

    def test_the_debug_entry_holds_no_transcript_text(self):
        got = self.run_failed_call("RuntimeError")
        self.assertNotIn("Hello", repr(got))

    def test_the_stt_stream_keeps_the_exception_type_on_the_error_event(self):
        def boom(pcm):
            raise ValueError("words that must not leak")
        s = stt.ThreadedSttStream(boom)
        s.finish()
        for _ in range(500):
            evs = s.poll()
            if evs:
                break
            threading.Event().wait(0.01)
        self.assertEqual((evs[0].kind, evs[0].why, evs[0].text), ("error", "ValueError", ""))


if __name__ == "__main__":
    unittest.main()
