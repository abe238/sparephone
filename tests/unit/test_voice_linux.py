"""The Linux speech engines (flite for text to speech, Vosk for speech to text), the engine selection that
chooses them, and the entry points that report what is missing. No flite, no Vosk, no model and no audio device
are needed: flite is a fake process, Vosk is a fake module in sys.modules that mirrors the documented classes
(vosk-api python/vosk/__init__.py). The REAL engines were not run by these tests."""
import builtins
import contextlib
import io
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import pager  # noqa: E402
from sparephone.voice import audio, cli, engines, stt, stt_vosk, tts, tts_flite  # noqa: E402
from sparephone.voice import config as cfgmod  # noqa: E402
from voice_fakes import FakeVad  # noqa: E402
from test_pager import CHOICES, MESSAGE, Rig  # noqa: E402


def wav(rate, pcm, declared=None, channels=1, bits=16, fmt=1):
    size = len(pcm) if declared is None else declared
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE" + b"fmt " + struct.pack("<I", 16)
            + struct.pack("<HHIIHH", fmt, channels, rate, rate * 2, 2, bits) + b"data" + struct.pack("<I", size) + pcm)


class Pipe:
    """A readable stdout. `block_after` bytes, the next read waits until kill() (a flite that stalls)."""

    def __init__(self, data, block_after=None):
        self.data, self.pos, self.block_after = data, 0, block_after
        self.gate = threading.Event()
        self.closed = False

    def read(self, n):
        if self.block_after is not None and self.pos >= self.block_after:
            self.gate.wait(5)
            return b""
        end = len(self.data) if self.block_after is None else min(len(self.data), self.block_after)
        out = self.data[self.pos:min(self.pos + n, end)]
        self.pos += len(out)
        return out

    def close(self):
        self.closed = True


class Proc:
    def __init__(self, data, rc=0, block_after=None):
        self.stdout, self.returncode, self.killed = Pipe(data, block_after), rc, False
        self._rc = rc

    def poll(self):
        return None if (self.stdout.block_after is not None and not self.killed) else self._rc

    def wait(self, timeout=None):
        return self._rc

    def kill(self):
        self.killed = True
        self.stdout.gate.set()


class Popen:
    """Records every call; hands out the next prepared process."""

    def __init__(self, *procs):
        self.procs, self.calls = list(procs), []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return self.procs.pop(0) if len(self.procs) > 1 else self.procs[0]


def collect(stream, secs=3.0):
    """Push nothing more, finish, and read everything the stream produces."""
    stream.finish()
    end = threading.Event()
    out, t = b"", 0.0
    while t < secs and not (stream.done or stream.failed):
        out += stream.read(1 << 20)
        end.wait(0.005)
        t += 0.005
    return out + stream.read(1 << 20)


def make_flite(popen, **kw):
    return tts_flite.FliteTts(popen=popen, which=lambda name: "/usr/bin/flite", **kw)


TONE = struct.pack("<8h", 0, 1000, 2000, 3000, 2000, 1000, 0, -1000)


class TestFlite(unittest.TestCase):
    def speak(self, popen, text="Hello there.", **kw):
        eng = make_flite(popen, probe=False, **kw)
        s = eng.open()
        s.push(text)
        return eng, s, collect(s)

    def test_command_is_exactly_flite_text_to_stdout_without_a_shell(self):
        p = Popen(Proc(wav(16000, TONE)))
        _, _, out = self.speak(p, "Hello there.")
        argv, kw = p.calls[0]
        self.assertEqual(argv, ["/usr/bin/flite", "-t", "Hello there.", "-o", "/dev/stdout"])
        self.assertFalse(kw["shell"])
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertIs(kw["stdout"], subprocess.PIPE)
        self.assertEqual(out, TONE)

    def test_a_riff_at_16k_passes_through_and_the_sentence_is_marked(self):
        p = Popen(Proc(wav(16000, TONE * 500)))
        _, s, out = self.speak(p)
        self.assertEqual(out, TONE * 500)
        self.assertEqual(s.sentence_bytes, [len(TONE) * 500])
        self.assertTrue(s.done)

    def test_a_riff_at_8k_is_resampled_to_16k_in_memory(self):
        flat = struct.pack("<400h", *([1200] * 400))
        p = Popen(Proc(wav(8000, flat)))
        _, _, out = self.speak(p)
        samples = struct.unpack("<%dh" % (len(out) // 2), out)
        self.assertAlmostEqual(len(samples), 800, delta=3)
        self.assertEqual(set(samples), {1200})

    def test_resampling_keeps_the_shape_of_a_ramp(self):
        r = tts_flite.Resampler(8000)
        out = struct.unpack("<6h", r.feed(struct.pack("<4h", 0, 100, 200, 300)))
        self.assertEqual(list(out), [0, 50, 100, 150, 200, 250])

    def test_raw_audio_with_no_riff_is_refused_not_played(self):
        p = Popen(Proc(TONE * 100))
        _, s, out = self.speak(p)
        self.assertEqual(out, b"")
        self.assertTrue(s.failed)

    def test_audio_that_is_not_16_bit_mono_pcm_is_refused(self):
        for bad in (wav(16000, TONE, channels=2), wav(16000, TONE, bits=8), wav(16000, TONE, fmt=3)):
            _, s, out = self.speak(Popen(Proc(bad)))
            self.assertTrue(s.failed)
            self.assertEqual(out, b"")

    def test_oversized_output_is_cut_off_and_fails(self):
        with mock.patch.object(tts_flite, "MAX_OUTPUT_BYTES", 6400):
            _, s, _ = self.speak(Popen(Proc(wav(16000, bytes(100000)))))        # header says too much
            self.assertTrue(s.failed)
            _, s, out = self.speak(Popen(Proc(wav(16000, bytes(100000), declared=0))))   # length unknown, then too much
            self.assertTrue(s.failed)
            self.assertLessEqual(len(out), 6400)

    def test_a_stalled_flite_times_out_and_is_killed(self):
        proc = Proc(wav(16000, TONE * 10), block_after=44)          # the header arrives, then nothing
        _, s, out = self.speak(Popen(proc), timeout_s=0.05)
        self.assertTrue(s.failed)
        self.assertTrue(proc.killed)

    def test_flite_that_exits_with_an_error_fails(self):
        _, s, _ = self.speak(Popen(Proc(wav(16000, TONE), rc=1)))
        self.assertTrue(s.failed)

    def test_audio_cut_short_fails(self):
        _, s, _ = self.speak(Popen(Proc(wav(16000, TONE * 10, declared=len(TONE) * 20))))
        self.assertTrue(s.failed)

    def test_interrupting_mid_stream_stops_and_kills_flite(self):
        data = wav(16000, bytes(64000))
        proc = Proc(data, block_after=44 + 6400)
        eng = make_flite(Popen(proc), probe=False)
        s = eng.open()
        s.push("A long sentence.")
        got, t = b"", 0
        while len(got) < 3200 and t < 3:
            got += s.read(3200)
            threading.Event().wait(0.005)
            t += 0.005
        self.assertGreaterEqual(len(got), 3200)
        s.cancel()
        deadline = 0
        while not proc.killed and deadline < 200:
            threading.Event().wait(0.01)
            deadline += 1
        self.assertTrue(proc.killed)
        self.assertFalse(s.failed)                       # an interruption is not a failure
        self.assertEqual(s.read(1 << 20), b"")

    def test_control_characters_are_stripped_and_the_text_is_capped(self):
        p = Popen(Proc(wav(16000, TONE)))
        self.speak(p, "a\x00b\x1b[31m\nc‮d \x7f")
        self.assertEqual(p.calls[0][0][2], "a b [31m c d")
        p = Popen(Proc(wav(16000, TONE)))
        self.speak(p, "word " * 500)
        self.assertEqual(len(p.calls[0][0][2]), tts_flite.MAX_TEXT_CHARS)

    def test_text_that_cleans_to_nothing_starts_no_process(self):
        p = Popen(Proc(wav(16000, TONE)))
        _, s, out = self.speak(p, "\x00\x01 \n")
        self.assertEqual((p.calls, out), ([], b""))
        self.assertTrue(s.done)

    def test_a_text_that_looks_like_a_flag_is_still_one_argument(self):
        p = Popen(Proc(wav(16000, TONE)))
        self.speak(p, "-o /etc/passwd; rm -rf /")
        argv = p.calls[0][0]
        self.assertEqual(argv[1:3], ["-t", "-o /etc/passwd; rm -rf /"])
        self.assertEqual(argv.count("-o"), 1)

    def test_a_voice_is_a_plain_name_never_a_path_or_address(self):
        p = Popen(Proc(wav(16000, TONE)))
        self.speak(p, "Hi.", voice="slt")
        self.assertEqual(p.calls[0][0][:3], ["/usr/bin/flite", "-voice", "slt"])
        for bad in ("../x", "http://example.invalid/v.flitevox", "a b", "file:///x"):
            with self.assertRaises(engines.Unavailable):
                make_flite(Popen(Proc(b"")), voice=bad, probe=False)

    def test_flite_not_installed_says_so_and_how_to_install(self):
        with self.assertRaises(engines.Unavailable) as cm:
            tts_flite.FliteTts(which=lambda name: None)
        self.assertIn("not available: flite is not installed", str(cm.exception))
        self.assertIn("pacman -S flite", str(cm.exception))

    def test_a_flite_that_cannot_write_to_a_pipe_is_unavailable_with_no_fallback(self):
        p = Popen(Proc(b""))
        with self.assertRaises(engines.Unavailable) as cm:
            make_flite(p)
        self.assertIn("not available", str(cm.exception))
        self.assertIn("pipe", str(cm.exception))
        self.assertEqual([c[0][-1] for c in p.calls], ["/dev/stdout"])          # one probe, nothing else tried

    def test_a_working_flite_passes_the_start_up_probe(self):
        p = Popen(Proc(wav(16000, TONE)))
        make_flite(p)
        self.assertEqual(len(p.calls), 1)

    def test_synthesis_writes_no_file(self):
        real = builtins.open

        def guarded(f, mode="r", *a, **k):
            if any(c in str(mode) for c in "wax+"):
                raise AssertionError(f"write-mode open during synthesis: {f!r}")
            return real(f, mode, *a, **k)

        def boom(*a, **k):
            raise AssertionError("a temporary file was created")
        with mock.patch.object(tempfile, "mkstemp", boom), mock.patch.object(tempfile, "NamedTemporaryFile", boom), \
                mock.patch.object(builtins, "open", guarded):
            _, _, out = self.speak(Popen(Proc(wav(8000, TONE * 50))))
        self.assertTrue(out)


class FakeVosk:
    """Mirrors the documented binding: Model(path), KaldiRecognizer(model, rate[, grammar]), AcceptWaveform,
    Result, FinalResult, SetLogLevel, Model.vosk_model_find_word. Audio is recognized by its first non-zero byte
    (an utterance id, like voice_fakes.voiced); `says` maps id to text."""

    def __init__(self, says, vocab=None, closed_unknown="[unk]", grammar_refused=False, alternatives=None):
        self.says, self.vocab = says, vocab
        self.alternatives = alternatives or {}          # id -> [texts], best first (the real N-best result shape)
        self.max_alternatives, self.words = [], []
        self.closed_unknown, self.grammar_refused = closed_unknown, grammar_refused
        self.models, self.recognizers, self.levels = [], [], []
        outer = self

        class Model:
            def __init__(self, *args, **kw):
                if kw or len(args) != 1:
                    raise AssertionError("Model() must be given exactly one path (no path or lang downloads a model)")
                outer.models.append(args[0])

            def vosk_model_find_word(self, word):
                if outer.vocab is None:
                    return 1 if word.isalpha() or "'" in word else -1
                return 1 if word in outer.vocab else -1

        class KaldiRecognizer:
            def __init__(self, model, rate, grammar=None):
                if grammar is not None and outer.grammar_refused:
                    raise Exception("Failed to create a recognizer")
                self.rate, self.grammar, self.ids, self.nbest = rate, grammar, [], 0
                outer.recognizers.append(self)

            def SetMaxAlternatives(self, n):
                self.nbest = n
                outer.max_alternatives.append(n)

            def SetWords(self, on):
                outer.words.append(on)

            def AcceptWaveform(self, data):
                for b in data:
                    if b and b not in self.ids:
                        self.ids.append(b)
                return 0

            def _text(self):
                words = " ".join(outer.says.get(i, "") for i in self.ids).strip()
                if self.grammar is not None:
                    phrases = json.loads(self.grammar)
                    if words and words not in phrases:
                        return outer.closed_unknown if outer.closed_unknown != "keep" else words
                return words

            def Result(self):
                return json.dumps({"text": ""})

            def FinalResult(self):
                if self.nbest > 1 and self.ids and self.ids[0] in outer.alternatives:
                    # the real shape: NO top-level "text"; a score per alternative, not a probability
                    return json.dumps({"alternatives": [{"confidence": 190.0 - i, "text": t, "result": []}
                                                        for i, t in enumerate(outer.alternatives[self.ids[0]])]})
                return json.dumps({"text": self._text()})

        self.module = types.ModuleType("vosk")
        self.module.Model, self.module.KaldiRecognizer = Model, KaldiRecognizer
        self.module.SetLogLevel = self.levels.append

    def installed(self):
        return mock.patch.dict(sys.modules, {"vosk": self.module})


def frames(i, n=5):
    return [bytes([i]) * audio.FRAME_BYTES] * n


def listen(stream, utterance):
    for f in utterance:
        stream.feed(f)
    stream.finish()
    end = threading.Event()
    for _ in range(600):
        ev = stream.poll()
        if ev:
            return ev[0]
        end.wait(0.005)
    raise AssertionError("no result")


class VoskCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.model_dir = self._tmp.name


class TestVosk(VoskCase):
    def make(self, fake, **kw):
        with fake.installed():
            return stt_vosk.VoskStt(self.model_dir, **kw)

    def test_general_mode_is_free_transcription_from_memory(self):
        fake = FakeVosk({1: "hello there"})
        e = self.make(fake)
        ev = listen(e.open(), frames(1))
        self.assertEqual((ev.kind, ev.text), ("final", "hello there"))
        self.assertEqual(fake.models, [self.model_dir])
        self.assertEqual(fake.levels, [-1])
        self.assertIsNone(fake.recognizers[-1].grammar)
        self.assertEqual(fake.recognizers[-1].rate, 16000)

    def test_transcription_writes_no_file(self):
        fake = FakeVosk({1: "hello"})
        e = self.make(fake)
        real = builtins.open

        def guarded(f, mode="r", *a, **k):
            if any(c in str(mode) for c in "wax+"):
                raise AssertionError(f"write-mode open: {f!r}")
            return real(f, mode, *a, **k)

        def boom(*a, **k):
            raise AssertionError("temporary file")
        with mock.patch.object(tempfile, "mkstemp", boom), mock.patch.object(tempfile, "NamedTemporaryFile", boom), \
                mock.patch.object(builtins, "open", guarded):
            self.assertEqual(listen(e.open(), frames(1)).text, "hello")

    def test_closed_mode_is_off_unless_the_setting_is_on(self):
        fake = FakeVosk({1: "roll back"})
        e = self.make(fake)
        listen(e.open_closed(["roll back", "yes"]), frames(1))
        self.assertIsNone(fake.recognizers[-1].grammar)

    def test_closed_mode_passes_the_list_and_the_unknown_token(self):
        fake = FakeVosk({1: "roll back"})
        e = self.make(fake, grammar=True)
        ev = listen(e.open_closed(["yes", "roll back", "yes"]), frames(1))
        self.assertEqual(ev.text, "roll back")
        self.assertEqual(json.loads(fake.recognizers[-1].grammar), ["roll back", "yes", "[unk]"])

    def test_out_of_list_speech_stays_unknown_and_is_not_forced_onto_a_phrase(self):
        fake = FakeVosk({1: "launch the missiles"})
        e = self.make(fake, grammar=True)
        self.assertEqual(listen(e.open_closed(["roll back", "yes"]), frames(1)).text, "")

    def test_a_listed_phrase_next_to_an_unknown_one_is_unknown_not_the_phrase(self):
        # without the rule the result would read "roll back" once "[unk]" is dropped
        fake = FakeVosk({1: "roll back [unk]"}, closed_unknown="keep")
        e = self.make(fake, grammar=True)
        self.assertEqual(listen(e.open_closed(["roll back", "roll back [unk]"]), frames(1)).text, "")

    def test_a_model_that_refuses_a_grammar_falls_back_to_general_mode(self):
        fake = FakeVosk({1: "roll back"}, grammar_refused=True)
        e = self.make(fake, grammar=True)
        self.assertEqual(listen(e.open_closed(["roll back"]), frames(1)).text, "roll back")

    def test_words_the_model_does_not_know_are_named_before_a_call(self):
        fake = FakeVosk({}, vocab={"roll", "back", "yes", "no"})
        e = self.make(fake, grammar=True)
        e.check_closed(["roll back", "yes"])
        with self.assertRaises(engines.Unavailable) as cm:
            e.check_closed(["roll back", "build 412"])
        self.assertIn("build", str(cm.exception))
        self.assertIn("412", str(cm.exception))
        self.make(fake, grammar=False).check_closed(["412"])             # closed mode off: nothing to check

    def test_missing_model_setting_folder_package_and_a_broken_model(self):
        fake = FakeVosk({})
        with fake.installed():
            with self.assertRaises(engines.Unavailable) as cm:
                stt_vosk.VoskStt("")
            self.assertIn("vosk_model is not set", str(cm.exception))
            with self.assertRaises(engines.Unavailable) as cm:
                stt_vosk.VoskStt(os.path.join(self.model_dir, "nope"))
            self.assertIn("no Vosk model folder", str(cm.exception))
            self.assertIn("pip install vosk", str(cm.exception))
            self.assertEqual(fake.models, [])                             # never tried to load it
            fake.module.Model = mock.Mock(side_effect=Exception("Failed to create a model"))
            with self.assertRaises(engines.Unavailable) as cm:
                stt_vosk.VoskStt(self.model_dir)
            self.assertIn("could not load the model", str(cm.exception))
        with mock.patch.dict(sys.modules, {"vosk": None}):               # import vosk -> ImportError
            with self.assertRaises(engines.Unavailable) as cm:
                stt_vosk.VoskStt(self.model_dir)
        self.assertIn("not available: the vosk package is not installed", str(cm.exception))
        self.assertIn("vosk-model-small-en-us-0.15", str(cm.exception))

    def test_an_error_from_the_recognizer_is_an_error_event(self):
        fake = FakeVosk({1: "x"})
        e = self.make(fake)
        fake.module.KaldiRecognizer = mock.Mock(side_effect=Exception("boom"))
        self.assertEqual(listen(e.open(), frames(1)).kind, "error")


class TestSelection(VoskCase):
    def machine(self, stack, modules=(), flite=False, system="Linux"):
        stack.enter_context(mock.patch.object(engines, "_have_module", lambda n: n in modules))
        stack.enter_context(mock.patch("shutil.which", lambda n: "/usr/bin/flite" if flite and n == "flite" else None))
        stack.enter_context(mock.patch.object(subprocess, "Popen", Popen(Proc(wav(16000, TONE)))))
        stack.enter_context(mock.patch("platform.system", lambda: system))
        stack.enter_context(mock.patch.object(engines, "ultra_reason", lambda *a, **k: "no helper"))     # never this Mac's real helper
        # No speech server answers on these machines (the real ports must never be asked in a unit test).
        stack.enter_context(mock.patch.object(engines, "probe_server", lambda *a, **k: (False, "no answer")))

    def cfg(self, **kw):
        return cfgmod.from_dict({"opening": "x", **kw})

    def test_a_machine_with_nothing_says_what_to_install_for_each_engine(self):
        with contextlib.ExitStack() as st:
            self.machine(st)
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_speech(self.cfg(tts="flite"))
        msg = str(cm.exception)
        self.assertIn("speech to text: not available", msg)
        self.assertIn("parakeet", msg)
        self.assertIn("pip install vosk", msg)
        self.assertIn("text to speech: not available: flite is not installed", msg)

    def test_only_flite_gives_a_tts_and_a_clear_stt_problem(self):
        with contextlib.ExitStack() as st:
            self.machine(st, flite=True)
            self.assertEqual(engines.pick_tts(self.cfg()).name, "flite")
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_speech(self.cfg())
        self.assertIn("speech to text", str(cm.exception))
        self.assertNotIn("text to speech", str(cm.exception))

    def test_both_installed_picks_vosk_and_flite_and_says_why(self):
        fake = FakeVosk({})
        with contextlib.ExitStack() as st, fake.installed():
            self.machine(st, modules={"vosk"}, flite=True)
            s, t = engines.pick_speech(self.cfg(vosk_model=self.model_dir))
        self.assertEqual((s.name, t.name), ("vosk", "flite"))
        self.assertIn("auto, after parakeet: not available", s.why)
        self.assertTrue(t.why.startswith("auto, after phonon: not available: no phonon speech server answered"), t.why)
        self.assertIn("stt=vosk (auto, after parakeet", engines.describe(s, t))
        self.assertTrue(s.engine.engine_note.startswith("vosk (auto"))

    def test_a_named_engine_is_never_swapped_for_another(self):
        fake = FakeVosk({})
        with contextlib.ExitStack() as st, fake.installed():
            self.machine(st, modules={"vosk"}, flite=True)
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_stt(self.cfg(stt="parakeet"))
            self.assertIn("parakeet", str(cm.exception))
            with self.assertRaises(engines.Unavailable):
                engines.pick_stt(self.cfg(stt="vosk"))                   # no vosk_model set: an error, not auto
        with contextlib.ExitStack() as st:
            self.machine(st, flite=False)
            with self.assertRaises(engines.Unavailable):
                engines.pick_tts(self.cfg(tts="flite"))                  # not quietly http

    def test_on_a_mac_auto_tts_stays_http_and_parakeet_wins_when_it_loads(self):
        class Dummy:
            pass
        with contextlib.ExitStack() as st:
            self.machine(st, modules={"parakeet_mlx", "mlx"}, flite=True, system="Darwin")
            st.enter_context(mock.patch.object(stt, "ParakeetStt", Dummy))
            s, t = engines.pick_speech(self.cfg())
        self.assertEqual((s.name, t.name, s.why), ("parakeet", "http", "auto"))

    def test_off_a_mac_with_no_flite_auto_tts_keeps_the_http_default_and_says_so(self):
        with contextlib.ExitStack() as st:
            self.machine(st)
            t = engines.pick_tts(self.cfg())
        self.assertEqual(t.name, "http")
        self.assertIn("flite: not available", t.why)

    def test_suggest_writes_what_is_installed(self):
        with contextlib.ExitStack() as st:
            self.machine(st, modules={"vosk"}, flite=True)
            self.assertEqual(engines.suggest(), ("auto", "auto"))      # always auto: the best installed engine is picked at each start
        with contextlib.ExitStack() as st:
            self.machine(st)
            self.assertEqual(engines.suggest(), ("auto", "auto"))


class EnvCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "voice.toml"
        p = mock.patch.dict(os.environ, {"SPAREPHONE_VOICE_CONFIG": str(self.path)})
        p.start()
        self.addCleanup(p.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class TestTalkCheck(EnvCase):
    def test_no_config_exits_nonzero_and_says_exactly_what_to_create(self):
        code, out, err = self.run_cli("--check")
        self.assertEqual((code, out), (2, ""))
        self.assertIn(f"no voice config at {self.path}", err)
        self.assertIn("--write-default-config", err)
        self.assertFalse(self.path.exists())

    def test_the_real_entry_point_exits_nonzero_too(self):
        env = dict(os.environ, SPAREPHONE_VOICE_CONFIG=str(self.path))
        r = subprocess.run([str(ROOT / "bin" / "sparephone"), "voice", "--check"], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--write-default-config", r.stderr)
        r = subprocess.run([sys.executable, "-B", "-m", "sparephone.voice", "--check"], env=env, cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)

    def test_write_default_config_is_private_never_overwrites_and_loads_for_the_pager(self):
        with mock.patch.object(engines, "_have_module", lambda n: n == "vosk"), \
                mock.patch("shutil.which", lambda n: "/usr/bin/flite"):
            code, out, err = self.run_cli("--write-default-config")
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        text = self.path.read_text()
        self.assertIn('stt = "auto"', text)
        self.assertIn('tts = "auto"', text)          # auto: a speech server if one answers, else flite
        before = self.path.read_bytes()
        code, out, err = self.run_cli("--write-default-config")
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)
        self.assertEqual(self.path.read_bytes(), before)
        vcfg = pager.load_voice_config()                                  # the pager needs nothing more than this
        self.assertEqual((vcfg.stt, vcfg.tts), ("auto", "auto"))
        code, _, err = self.run_cli("--check")                            # the voice agent still wants its opening
        self.assertEqual(code, 2)
        self.assertIn("owner_name", err)

    def test_engines_that_cannot_run_exit_nonzero_with_the_reasons(self):
        self.path.write_text('owner_name = "Pat Example"\ncallback_number = "five five five, zero one zero zero"\n')
        with mock.patch.object(engines, "_have_module", lambda n: False), mock.patch("shutil.which", lambda n: None), \
                mock.patch.object(cli, "preconditions", side_effect=AssertionError("must not reach the service")):
            code, out, err = self.run_cli("--check")
        self.assertEqual(code, 2)
        self.assertIn("not available", err)
        self.assertIn("pip install vosk", err)

    def test_check_exit_codes_follow_the_service_preconditions(self):
        self.path.write_text('owner_name = "Pat Example"\ncallback_number = "five five five, zero one zero zero"\n')
        eng = (types.SimpleNamespace(engine_note="vosk (auto)"), None, types.SimpleNamespace(engine_note="flite (auto)"),
               None, True)
        with mock.patch.object(cli, "build_engines", lambda cfg: eng), mock.patch.object(
                cli.selfcheck, "check_engines", lambda s, t: [("ok", "self check fine")]), mock.patch.object(
                cli.selfcheck, "check_brain", lambda b, c, n: (True, "model fine")):
            with mock.patch.object(cli, "preconditions", lambda: [("ok", "fine")]):
                code, out, _ = self.run_cli("--check")
            self.assertEqual(code, 0)
            self.assertIn("engines: stt=vosk (auto); tts=flite (auto)", out)
            with mock.patch.object(cli, "preconditions", lambda: [("ok", "fine"), ("FAIL", "no service")]):
                self.assertEqual(self.run_cli("--check")[0], 1)

    def test_the_voice_agent_refuses_brain_none(self):
        self.path.write_text('owner_name = "Pat Example"\ncallback_number = "five five five, zero one zero zero"\n'
                             'brain = "none"\n')
        with mock.patch.object(cli, "preconditions", side_effect=AssertionError("must not reach the service")):
            code, _, err = self.run_cli("--check")
        self.assertEqual(code, 2)
        self.assertIn("brain = none", err)


class TestPagerSpeech(EnvCase):
    def setUp(self):
        super().setUp()
        self.model = self.dir / "model"
        self.model.mkdir()

    def rig(self, replies=(), **vcfg):
        r = Rig(str(self.dir), replies=replies)
        r.vcfg = cfgmod.from_dict({"opening": "unused", "brain": "none", **vcfg})
        return r

    def with_engines(self, r, fake):
        """The pager's own selection (pick_stt on its voice settings) with the recognizer real and the speech
        out and the clock fake: a worker thread would not keep step with the virtual clock."""
        def engines_():
            return speech(fake, r)
        r.engines = engines_

    def test_no_usable_engine_exits_13_before_dialing_and_says_why(self):
        r = self.rig(tts="flite")
        r.engines = lambda: pager.build_engines(r.vcfg, None)
        with mock.patch.object(engines, "_have_module", lambda n: False), mock.patch("shutil.which", lambda n: None):
            code, out, err = r.run()
        self.assertEqual((code, out), (pager.EXIT_UNAVAILABLE, ""))
        self.assertNotIn("dial", r.service.ops())
        self.assertIn("not available", err)
        self.assertIn("pip install vosk", err)
        self.assertIn("pacman -S flite", err)
        self.assertIn("unavailable (speech_engine)", err)

    def test_the_pager_needs_no_model_and_names_its_engines(self):
        fake = FakeVosk({})
        notes = []
        r = self.rig(vosk_model=str(self.model))
        with contextlib.ExitStack() as st, fake.installed():
            TestSelection.machine(None, st, modules={"vosk"}, flite=True)
            s, t, v = pager.build_engines(r.vcfg, notes.append)
        self.assertIsInstance(s, stt_vosk.VoskStt)
        self.assertIsInstance(t, tts_flite.FliteTts)
        self.assertIn("stt=vosk", notes[0])
        self.assertIn("tts=flite", notes[0])

    def test_the_pager_never_uses_the_closed_list_even_when_voice_toml_turns_it_on(self):
        """On the small English model a closed list turned "robot" into "roll back" in 20 of 24 offline runs."""
        fake = FakeVosk({1: "roll back", 2: "yes roll back"})
        r = self.rig(replies=["roll back", "yes roll back"], vosk_model=str(self.model), vosk_grammar=True, stt="vosk")
        self.with_engines(r, fake)
        with fake.installed(), sync_threads():
            code, out, err = r.run()
        self.assertEqual((code, out), (0, "roll back\n"))
        self.assertTrue(fake.recognizers)
        self.assertTrue(all(x.grammar is None for x in fake.recognizers))

    def test_the_pager_asks_vosk_for_alternatives_and_uses_a_lower_one(self):
        fake = FakeVosk({1: "robin back", 2: "yes roll back"},
                        alternatives={1: ["robin back", "rollback", "roll bag"], 2: ["yes roll back", "yes", "yeah"]})
        r = self.rig(replies=["roll back", "yes roll back"], vosk_model=str(self.model), stt="vosk")
        self.with_engines(r, fake)
        with fake.installed(), sync_threads():
            code, doc, err = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 0))
        self.assertTrue(fake.max_alternatives and set(fake.max_alternatives) == {5})
        self.assertTrue(all(fake.words))
        t0 = doc["diagnostics"][0]["tries"][0]
        self.assertEqual((t0["alternatives"], t0["match_rank"]), (3, 2))

    def test_an_engine_without_alternatives_just_gives_one_transcript(self):
        """N-best is optional: an engine with only open() works unchanged."""
        r = self.rig(replies=["roll back", "yes roll back"], stt="vosk")
        r.engines = lambda: (r.stt, r.tts, FakeVad())
        code, out, _ = r.run()
        self.assertEqual((code, out), (0, "roll back\n"))

    def test_without_the_setting_the_pager_uses_general_mode(self):
        fake = FakeVosk({1: "roll back", 2: "yes roll back"})
        r = self.rig(replies=["roll back", "yes roll back"], vosk_model=str(self.model), stt="vosk")
        self.with_engines(r, fake)
        with fake.installed(), sync_threads():
            code, out, _ = r.run()
        self.assertEqual((code, out), (0, "roll back\n"))
        self.assertTrue(all(x.grammar is None for x in fake.recognizers))

    def test_out_of_list_speech_is_a_failed_try_never_a_choice(self):
        fake = FakeVosk({1: "launch the missiles"})
        r = self.rig(replies=["x", "x", "x"], vosk_model=str(self.model), vosk_grammar=True, stt="vosk")
        self.with_engines(r, fake)
        fake.says = {i: "launch the missiles" for i in (1, 2, 3)}
        with fake.installed(), sync_threads():
            code, doc, _ = r.run_json()
        self.assertEqual((code, doc["outcome"]), (pager.EXIT_NO_ANSWER, "no_answer"))
        self.assertIsNone(doc["choice_index"])


class TestPagerCheckSpeech(EnvCase):
    def run_pager(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pager.main(list(argv), {"request": mock.Mock(side_effect=AssertionError("no service call"))})
        return code, out.getvalue(), err.getvalue()

    def test_reports_the_active_engines_without_a_message_a_call_or_the_service(self):
        model = self.dir / "m"
        model.mkdir()
        self.path.write_text(f'brain = "none"\nvosk_model = "{model}"\n')
        fake = FakeVosk({})
        with contextlib.ExitStack() as st, fake.installed():
            TestSelection.machine(None, st, modules={"vosk"}, flite=True)
            st.enter_context(mock.patch.object(pager.selfcheck, "check_engines", lambda s, t: []))   # tests/unit/test_voice_selfcheck.py
            code, out, err = self.run_pager("--check-speech")
        self.assertEqual(code, 0)                       # Vosk, the documented fallback, only warns
        self.assertEqual(err.count("warning:"), 1)      # vosk takes no hints: one plain warning (tests/unit/test_voice_pager_stt.py)
        self.assertIn("stt=vosk (auto", out)
        self.assertIn("tts=flite (auto, after phonon: not available: no phonon speech server answered", out)

    def test_says_what_to_install_and_exits_13_when_nothing_works(self):
        with mock.patch.object(engines, "_have_module", lambda n: False), mock.patch("shutil.which", lambda n: None):
            self.path.write_text('tts = "flite"\n')
            code, out, err = self.run_pager("--check-speech")
        self.assertEqual(code, pager.EXIT_UNAVAILABLE)
        self.assertIn("pip install vosk", err)
        self.assertIn("pacman -S flite", err)

    def test_a_page_still_needs_its_message(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            pager.main([], {})
        self.assertEqual(cm.exception.code, 2)


def speech(fake, r):
    """(vosk stt built the way the pager builds it, the rig's fake speech, a fake voice detector)."""
    return engines.pick_stt(r.vcfg).engine, r.tts, FakeVad()


class sync_threads:
    """Run the recognizer's worker inline so it keeps step with the virtual clock."""

    def __enter__(self):
        class Inline:
            def __init__(self, target=None, args=(), daemon=None, **kw):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)
        self._p = mock.patch.object(stt.threading, "Thread", Inline)
        self._p.start()

    def __exit__(self, *a):
        self._p.stop()


if __name__ == "__main__":
    unittest.main()
