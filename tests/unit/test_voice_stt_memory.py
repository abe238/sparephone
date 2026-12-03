"""Caller audio never reaches disk: Parakeet transcribes from memory, and nothing under sparephone/voice/
creates a file except the documented transcript and usage writers. Fake model; no real model needed."""
import builtins
import re
import sys
import tempfile
import threading
import time
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone.voice import audio, stt  # noqa: E402


class FakeResult:
    text = " hello there "


class FakeModel:
    def __init__(self, rate=audio.RATE):
        self.preprocessor_config = types.SimpleNamespace(sample_rate=rate, hop_length=160)
        self.mels = []

    def generate(self, mel):
        self.mels.append(mel)
        return [FakeResult()]

    def transcribe(self, path):                       # the old, file-based entry; must not be used
        raise AssertionError("transcribe(path) needs a file")


def fake_mlx_modules():
    """Stand-ins for mlx.core and parakeet_mlx.audio so the test needs neither installed."""
    mx = types.ModuleType("mlx.core")
    mx.array = lambda x: x
    mlx = types.ModuleType("mlx")
    mlx.core = mx
    pm = types.ModuleType("parakeet_mlx")
    pa = types.ModuleType("parakeet_mlx.audio")
    pa.get_logmel = lambda x, cfg: x
    pm.audio = pa
    return {"mlx": mlx, "mlx.core": mx, "parakeet_mlx": pm, "parakeet_mlx.audio": pa}


def make_stt(model):
    p = stt.ParakeetStt.__new__(stt.ParakeetStt)
    p._model = model
    p._worker = stt.OwnThread()
    return p


_real_open = builtins.open


def _guarded_open(f, mode="r", *a, **k):
    if any(c in str(mode) for c in "wax+"):
        raise AssertionError(f"write-mode open during transcription: {f!r} {mode!r}")
    return _real_open(f, mode, *a, **k)


def _boom(*a, **k):
    raise AssertionError("a temp file or WAV was created during transcription")


try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except ImportError:                      # the Parakeet engine is the only user of numpy
    HAVE_NUMPY = False


@unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: the Parakeet engine cannot run here")
class TestParakeetFromMemory(unittest.TestCase):
    def run_with_guards(self, p, pcm):
        with mock.patch.dict(sys.modules, fake_mlx_modules()), \
                mock.patch.object(tempfile, "mkstemp", _boom), \
                mock.patch.object(tempfile, "NamedTemporaryFile", _boom), \
                mock.patch.object(tempfile, "TemporaryFile", _boom), \
                mock.patch.object(wave, "open", _boom), \
                mock.patch.object(builtins, "open", _guarded_open):
            return p._transcribe(pcm)

    def test_transcribes_without_creating_a_file(self):
        m = FakeModel()
        out = self.run_with_guards(make_stt(m), b"\x00\x10" * 1600)
        self.assertEqual(out, "hello there")
        self.assertEqual(len(m.mels), 1)

    def test_samples_are_float_in_range(self):
        x = make_stt(FakeModel())._samples(struct_pcm([0, 16384, -32768, 32767]))
        self.assertEqual([round(float(v), 4) for v in x], [0.0, 0.5, -1.0, 1.0])

    def test_resamples_in_memory_when_the_model_rate_differs(self):
        x = make_stt(FakeModel(rate=8000))._samples(struct_pcm([0, 100] * 800))   # 1600 samples at 16 kHz
        self.assertEqual(len(x), 800)

    def test_too_short_is_empty_not_an_error(self):
        m = FakeModel()
        self.assertEqual(self.run_with_guards(make_stt(m), b"\x00\x00" * 10), "")
        self.assertEqual(m.mels, [])


class TestOwnThreadReentry(unittest.TestCase):
    def test_a_job_that_calls_run_on_its_own_worker_does_not_deadlock(self):
        w = stt.OwnThread()
        out = []
        t = threading.Thread(target=lambda: out.append(w.run(lambda: w.run(lambda: "inner"))), daemon=True)
        t.start()
        t.join(5)
        self.assertEqual(out, ["inner"])


class ThreadBoundModel(FakeModel):
    """What newer MLX does: the model's streams belong to the thread that loaded it (the bug seen on a real call:
    RuntimeError: There is no Stream(cpu, 1) in current thread)."""

    def __init__(self):
        super().__init__()
        self.born = threading.get_ident()

    def generate(self, mel):
        if threading.get_ident() != self.born:
            raise RuntimeError("There is no Stream(cpu, 1) in current thread.")
        return super().generate(mel)


@unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: the Parakeet engine cannot run here")
class TestParakeetOwnsOneThread(unittest.TestCase):
    def setUp(self):
        mods = fake_mlx_modules()
        mods["parakeet_mlx"].from_pretrained = lambda name: ThreadBoundModel()
        p = mock.patch.dict(sys.modules, mods)
        p.start()
        self.addCleanup(p.stop)
        self.engine = stt.ParakeetStt()

    def test_a_stream_finishing_on_its_own_thread_still_gets_the_words(self):
        s = self.engine.open()
        s.feed(b"\x00\x10" * 1600)
        s.finish()
        got = []
        for _ in range(500):
            got = s.poll()
            if got:
                break
            time.sleep(0.01)
        self.assertEqual([(e.kind, e.text) for e in got], [("final", "hello there")])

    def test_every_caller_thread_is_served_by_the_loading_thread(self):
        results = []
        ts = [threading.Thread(target=lambda: results.append(self.engine._transcribe(b"\x00\x10" * 1600))) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(results, ["hello there"] * 3)

    def test_a_load_failure_still_raises_from_the_constructor(self):
        def boom(name):
            raise OSError("no model")
        sys.modules["parakeet_mlx"].from_pretrained = boom
        with self.assertRaises(OSError):
            stt.ParakeetStt()

    def test_a_missing_package_still_raises_import_error_with_its_name(self):
        del sys.modules["parakeet_mlx"].from_pretrained
        with self.assertRaises(ImportError):
            stt.ParakeetStt()


def struct_pcm(vals):
    import struct
    return struct.pack("<%dh" % len(vals), *vals)


# The only places under sparephone/voice/ allowed to open a file for writing, and why.
# name -> (why, the only forbidden kinds it may use; None = any)
ALLOWED_WRITERS = {
    "session.py": ("TranscriptFile and the usage log: os.open(O_WRONLY|O_CREAT|O_APPEND, 0o600), opt-in, numbers scrubbed",
                   None),
    # The debug log the OWNER turned on (sparephone debug on): transcripts, sentences and decisions, optionally audio.
    # Off by default; every debug write goes through this one module; best effort; files 0600 in a 0700 folder.
    "debuglog.py": ("the opt-in debug log and its optional audio; writes only when debug mode is on", None),
    # The offline replay tool (tools/voice-replay): reads a recording the owner names (wave.open, read only) and may write
    # its own JSON report to the --out path the owner names, 0600. It is never imported by a call.
    "replay.py": ("offline replay: reads a named recording, writes only its own report to --out", {"wave.open", "os.open"}),
    "config.py": ("write_default: creates voice.toml (settings only, no call data) with os.open(O_EXCL, 0o600)",
                  {"os.open"}),
    "ultra_fetch.py": ("voice --fetch-ultra: writes model files (never audio or words) the owner asked for, via os.open",
                       {"os.open"}),
    # sparephone talk (docs/TALK.md): the owner's own outbound call. It records far and agent audio ONLY when the brief
    # sets record = true AND the code-spoken opening announces the recording; the recorder starts before the opening and
    # an objection stops it. Files 0600 in the private talk state folder (0700).
    "talk.py": ("talk: the announced call recording (far.wav, agent.wav), only with record = true and the notice spoken",
                {"os.open", "wave.open", "open(..., write mode)"}),
    # sparephone talk --listen-only (docs/TALK.md, "Listen only"): a machine's greeting only. far.wav is written at the
    # end of a call with NO positive person signal and every voiced turn read; a person's audio is dropped in memory.
    "listen.py": ("talk --listen-only: far.wav of a machine's greeting (no person heard), 0600 with O_EXCL",
                  {"os.open", "wave.open", "open(..., write mode)"}),
    # Its private state: salted number hashes (never digits), the do-not-call list, history and one result file per call
    # (a third party's words, marked as untrusted text). Written through a temp file and rename at 0600.
    # brain = "claude-cli": the call's instructions (the owner's brief, never the caller's words) go to the claude command
    # through a 0600 file in a 0700 private temp folder, so they are not in the process list; removed at close().
    "brain.py": ("claude-cli: the call's instructions in a private temp file for the claude command, removed at close",
                 {"os.open", "temp file or folder"}),
    # The offline rehearsal tool (tools/talk-rehearse): fictional scenarios, no phone, no third party. It writes only its
    # own JSON report to the --out folder the owner names (or a new private temp folder), 0600. Never imported by a call.
    "rehearse.py": ("offline rehearsal: writes only its own report to --out or a new temp folder", {"os.open", "temp file or folder"}),
    # The session gate (tools/talk-replay): the owner's own recorded test calls through the session, offline. It writes
    # only its own JSON report (the words the ear heard on those calls) to the --out path the owner names, 0600.
    # Never imported by a call.
    "talk_replay.py": ("offline session gate: writes only its own report to --out, 0600", {"os.open"}),
    "talk_store.py": ("talk: private state and per-call result files, 0600 in a 0700 folder, numbers only as salted hashes",
                      {"os.open"}),
}
FORBIDDEN = [
    (re.compile(r"\bmkstemp\b"), "mkstemp"),
    (re.compile(r"\bNamedTemporaryFile\b"), "NamedTemporaryFile"),
    (re.compile(r"\bTemporaryFile\b|\bSpooledTemporaryFile\b|\bmkdtemp\b|\bTemporaryDirectory\b"), "temp file or folder"),
    (re.compile(r"\bwave\.open\("), "wave.open"),
    (re.compile(r"""\bopen\([^)]*,\s*["'][^"']*[wax+][^"']*["']"""), "open(..., write mode)"),
    (re.compile(r"\bos\.open\("), "os.open"),
]


class TestVoiceSourceWritesNothing(unittest.TestCase):
    def test_no_file_creation_outside_the_documented_writers(self):
        found = []
        for f in sorted((ROOT / "sparephone" / "voice").glob("*.py")):
            for n, line in enumerate(f.read_text().splitlines(), 1):
                code = line.split("#", 1)[0]
                for rx, what in FORBIDDEN:
                    if rx.search(code):
                        allowed = ALLOWED_WRITERS.get(f.name)
                        if allowed is None or (allowed[1] is not None and what not in allowed[1]):
                            found.append(f"{f.name}:{n}: {what}")
        self.assertEqual(found, [], "caller audio or words must not reach disk; document a writer or remove it")

    def test_the_new_speech_engines_are_covered_by_the_scan(self):
        names = {f.name for f in (ROOT / "sparephone" / "voice").glob("*.py")}
        self.assertTrue({"tts_flite.py", "stt_vosk.py", "engines.py"} <= names)
        for n in ("tts_flite.py", "stt_vosk.py", "engines.py"):
            self.assertNotIn(n, ALLOWED_WRITERS)

    def test_the_allowed_writers_are_still_there(self):
        # An exception that no longer exists should be deleted from ALLOWED_WRITERS, not kept forever.
        for name in ALLOWED_WRITERS:
            self.assertIn("os.open(", (ROOT / "sparephone" / "voice" / name).read_text())


if __name__ == "__main__":
    unittest.main()
