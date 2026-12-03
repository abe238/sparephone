"""The faster-whisper engine: settings, the in-memory path, the guards against invented text, a missing package or
model (never a download), the fetch command, engine selection, and the pager end to end. faster_whisper is a FAKE
module in sys.modules that mirrors the real one (faster_whisper 1.2.1: WhisperModel.__init__ and .transcribe
parameter names, Segment fields, utils.download_model). The REAL engine was not run by these tests;
tools/whisper_realcheck.py runs it on real audio."""
import builtins
import contextlib
import dataclasses
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import pager  # noqa: E402
from sparephone.voice import audio, debuglog, engines, stt, stt_whisper, stt_whisper_fetch  # noqa: E402
from sparephone.voice import config as cfgmod  # noqa: E402
from voice_fakes import FakeVad  # noqa: E402
from test_pager import CHOICES, MESSAGE, Rig  # noqa: E402
from test_voice_linux import FakeVosk, listen, sync_threads  # noqa: E402

try:
    import numpy as np
except ImportError:                      # the engine needs numpy, which faster-whisper brings
    np = None


@dataclasses.dataclass
class Segment:                           # the real field names (faster_whisper/transcribe.py)
    id: int
    seek: int
    start: float
    end: float
    text: str
    tokens: list
    avg_logprob: float
    compression_ratio: float
    no_speech_prob: float
    words: object
    temperature: float


def seg(text, lp=-0.3, ns=0.01, cr=1.0):
    return Segment(0, 0, 0.0, 1.0, text, [], lp, cr, ns, None, 0.0)


class FakeFw:
    """`says`: utterance id (first non-zero sample of the audio) -> a list of Segments (or a text)."""

    def __init__(self, says=None):
        self.says, self.inits, self.calls, self.downloads, self.fetched = says or {}, [], [], [], []
        outer = self

        class WhisperModel:
            def __init__(self, model_size_or_path, device="auto", device_index=0, compute_type="default",
                         cpu_threads=0, num_workers=1, download_root=None, local_files_only=False, files=None,
                         revision=None, use_auth_token=None):
                outer.inits.append(dict(path=model_size_or_path, device=device, compute_type=compute_type,
                                        cpu_threads=cpu_threads, local_files_only=local_files_only,
                                        download_root=download_root))
                if not local_files_only or not os.path.isdir(model_size_or_path):
                    outer.downloads.append(model_size_or_path)       # the real class would go to the network

            def transcribe(self, audio, language=None, task="transcribe", beam_size=5, best_of=5, patience=1,
                           length_penalty=1, repetition_penalty=1, no_repeat_ngram_size=0, temperature=None,
                           compression_ratio_threshold=2.4, log_prob_threshold=-1.0, no_speech_threshold=0.6,
                           condition_on_previous_text=True, prompt_reset_on_temperature=0.5, initial_prompt=None,
                           prefix=None, suppress_blank=True, suppress_tokens=(-1,), without_timestamps=False,
                           max_initial_timestamp=1.0, word_timestamps=False, vad_filter=False, **more):
                outer.calls.append(dict(audio=audio, language=language, beam_size=beam_size, temperature=temperature,
                                        condition_on_previous_text=condition_on_previous_text,
                                        vad_filter=vad_filter, without_timestamps=without_timestamps,
                                        initial_prompt=initial_prompt, no_speech_threshold=no_speech_threshold,
                                        log_prob_threshold=log_prob_threshold,
                                        compression_ratio_threshold=compression_ratio_threshold))
                nz = [v for v in audio if v]
                uid = round(float(nz[0]) * 32768 / 257) if len(nz) else 0
                out = outer.says.get(uid, [])
                if isinstance(out, dict):               # by prompt: {initial_prompt: segments}, None for no prompt
                    out = out.get(initial_prompt, [])
                out = [seg(out)] if isinstance(out, str) else out
                return iter(out), types.SimpleNamespace(language="en", duration=len(audio) / 16000)

        def download_model(size_or_id, output_dir=None, local_files_only=False, cache_dir=None, revision=None,
                           use_auth_token=None):
            outer.fetched.append((size_or_id, output_dir))
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            (Path(output_dir) / "model.bin").write_bytes(b"x" * 2_000_000)
            return output_dir

        self.module = types.ModuleType("faster_whisper")
        self.module.WhisperModel = WhisperModel
        self.utils = types.ModuleType("faster_whisper.utils")
        self.utils.download_model = download_model
        self.module.utils = self.utils

    def installed(self):
        return mock.patch.dict(sys.modules, {"faster_whisper": self.module, "faster_whisper.utils": self.utils})


class WhisperCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.model = self.dir / "tiny.en"
        self.model.mkdir()
        (self.model / "model.bin").write_bytes(b"x")
        env = {"SPAREPHONE_STATE": str(self.dir / "state"), "SPAREPHONE_CONFIG": str(self.dir / "c" / "config.toml"),
               "SPAREPHONE_VOICE_CONFIG": str(self.dir / "voice.toml")}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("SPAREPHONE_DEBUG", None)

    def engine(self, fake, **kw):
        with fake.installed():
            return stt_whisper.WhisperStt(kw.pop("model", str(self.model)), **kw)

    def cfg(self, **kw):
        return cfgmod.from_dict({"opening": "x", **kw})


def pcm(uid, n=3200):
    return bytes([uid]) * (n * 2)       # n samples; the first non-zero sample id is uid*257


@unittest.skipUnless(np, "numpy is not installed")
class TestEngine(WhisperCase):
    def test_settings_reach_the_model_and_nothing_may_download(self):
        fake = FakeFw()
        self.engine(fake, threads=3, compute="int8", beam=4)
        self.assertEqual(fake.inits, [dict(path=str(self.model), device="cpu", compute_type="int8", cpu_threads=3,
                                          local_files_only=True, download_root=None)])
        self.assertEqual(fake.downloads, [])

    def test_the_call_uses_the_documented_settings_and_switches_the_librarys_own_filter_off(self):
        fake = FakeFw({1: "roll back"})
        e = self.engine(fake, beam=5)
        got = listen(e.open_pager(5), [pcm(1)[i:i + 640] for i in range(0, 6400, 640)])
        self.assertEqual((got.kind, got.text), ("final", "roll back"))
        c = fake.calls[-1]
        self.assertEqual((c["language"], c["beam_size"], c["temperature"], c["condition_on_previous_text"],
                          c["vad_filter"], c["without_timestamps"], c["initial_prompt"]),
                         ("en", 5, 0.0, False, False, True, None))
        self.assertEqual((c["no_speech_threshold"], c["log_prob_threshold"], c["compression_ratio_threshold"]),
                         (None, None, None))
        self.assertEqual(c["audio"].dtype, np.float32)

    def test_a_prompt_is_used_only_when_the_setting_has_one(self):
        fake = FakeFw({1: "roll back"})
        e = self.engine(fake, prompt="roll back, leave it")
        listen(e.open_pager(), [pcm(1)])
        self.assertEqual(fake.calls[-1]["initial_prompt"], "roll back, leave it")

    def test_warm_up_runs_once_at_load_and_the_engine_line_reports_it(self):
        fake = FakeFw()
        e = self.engine(fake, threads=2)
        self.assertEqual(len(fake.calls), 1)                          # the dummy transcription, before any window
        self.assertTrue(re.fullmatch(r"model .*tiny\.en, 2 threads, int8, hints on \(from the page\), loaded in \d+\.\d s; warning: .*", e.detail), e.detail)

    def test_audio_goes_from_memory_and_no_file_is_written(self):
        fake = FakeFw({1: "yes"})
        e = self.engine(fake)
        real_open = builtins.open

        def guarded(f, mode="r", *a, **k):
            if any(c in str(mode) for c in "wax+"):
                raise AssertionError(f"write-mode open: {f!r}")
            return real_open(f, mode, *a, **k)

        def boom(*a, **k):
            raise AssertionError("a temp file or WAV was created")
        with mock.patch.object(builtins, "open", guarded), mock.patch.object(tempfile, "mkstemp", boom), \
                mock.patch.object(tempfile, "NamedTemporaryFile", boom), mock.patch.object(wave, "open", boom):
            got = e._heard(pcm(1))
        self.assertEqual(got.text, "yes")

    def test_samples_are_float_in_range(self):
        x = stt_whisper._samples(struct_pcm([0, 16384, -32768, 32767]))
        self.assertEqual([round(float(v), 4) for v in x], [0.0, 0.5, -1.0, 1.0])

    def test_too_short_is_empty_and_the_model_is_not_asked(self):
        fake = FakeFw({1: "yes"})
        e = self.engine(fake)
        n = len(fake.calls)
        self.assertEqual(e._heard(pcm(1, 800)).text, "")
        self.assertEqual(len(fake.calls), n)


def struct_pcm(vals):
    import struct
    return struct.pack("<%dh" % len(vals), *vals)


@unittest.skipUnless(np, "numpy is not installed")
class TestGuards(WhisperCase):
    def hear(self, segs, voice_s=1.0, **kw):
        e = self.engine(FakeFw({1: segs}), **kw)
        return e._heard(pcm(1), voice_s)

    def test_a_clean_segment_passes_with_its_numbers_in_the_stats(self):
        h = self.hear([seg("roll back", lp=-0.2, ns=0.02, cr=1.1)])
        self.assertEqual(h.text, "roll back")
        self.assertEqual((h.stats["no_speech_prob"], h.stats["avg_logprob"], h.stats["compression_ratio"]),
                         (0.02, -0.2, 1.1))
        self.assertNotIn("rejected", h.stats)

    def test_no_speech_with_a_low_logprob_is_empty_the_librarys_own_rule(self):
        h = self.hear([seg("thank you", lp=-1.4, ns=0.9)])
        self.assertEqual((h.text, h.stats["rejected"]), ("", "no_speech"))

    def test_a_high_no_speech_probability_alone_is_not_enough_when_the_words_are_confident(self):
        self.assertEqual(self.hear([seg("roll back", lp=-0.3, ns=0.9)]).text, "roll back")

    def test_a_very_low_logprob_is_empty(self):
        h = self.hear([seg("ball back", lp=-1.6, ns=0.1)])
        self.assertEqual((h.text, h.stats["rejected"]), ("", "low_logprob"))

    def test_a_repeating_loop_is_empty(self):
        h = self.hear([seg("no no no no no no", lp=-0.5, cr=3.5)])
        self.assertEqual((h.text, h.stats["rejected"]), ("", "repetition"))

    def test_only_the_bad_segment_of_two_is_dropped(self):
        self.assertEqual(self.hear([seg("roll back"), seg("thank you", lp=-1.5, ns=0.9)]).text, "roll back")

    def test_the_thresholds_are_the_librarys_defaults_and_settings(self):
        c = cfgmod.VoiceConfig
        self.assertEqual((c.whisper_no_speech, c.whisper_min_logprob), (0.6, -1.0))
        h = self.hear([seg("roll back", lp=-1.2)], min_logprob=-2.0)
        self.assertEqual(h.text, "roll back")

    def test_an_invented_phrase_in_a_short_window_is_empty(self):
        for said in ("Thank you.", "you", "Thanks for watching!", "Bye."):
            h = self.hear([seg(said)], voice_s=0.1)
            self.assertEqual((h.text, h.stats["rejected"]), ("", "invented_phrase"), said)

    def test_a_real_thank_you_in_a_real_answer_is_kept(self):
        self.assertEqual(self.hear([seg("Thank you.")], voice_s=0.6).text, "Thank you.")
        self.assertEqual(self.hear([seg("Thank you.")], voice_s=None).text, "Thank you.")      # unknown length: never erased
        self.assertEqual(self.hear([seg("yes roll back")], voice_s=0.1).text, "yes roll back")   # not on the list

    def test_nothing_heard_is_empty_with_no_numbers_to_invent(self):
        h = self.hear([])
        self.assertEqual((h.text, h.stats), ("", {"segments": 0}))


class TestUnavailable(WhisperCase):
    def test_a_missing_package_says_how_to_install_it(self):
        with mock.patch.dict(sys.modules, {"faster_whisper": None}):
            with self.assertRaises(engines.Unavailable) as cm:
                stt_whisper.WhisperStt(str(self.model))
        self.assertTrue(str(cm.exception).startswith("not available:"))
        self.assertIn("pip install faster-whisper", str(cm.exception))

    def test_a_missing_model_names_the_fetch_command_and_never_downloads(self):
        fake = FakeFw()
        with fake.installed():
            with self.assertRaises(engines.Unavailable) as cm:
                stt_whisper.WhisperStt("base.en")
        self.assertIn("page --fetch-speech-model", str(cm.exception))
        self.assertIn("never downloaded during a call", str(cm.exception))
        self.assertEqual((fake.inits, fake.downloads, fake.fetched), ([], [], []))

    def test_a_model_name_resolves_to_the_state_folder_a_path_to_itself(self):
        d = stt_whisper.models_dir() / "tiny.en"
        d.mkdir(parents=True)
        (d / "model.bin").write_bytes(b"x")
        self.assertEqual(stt_whisper.resolve_model("tiny.en"), str(d))
        self.assertEqual(stt_whisper.resolve_model(str(self.model)), str(self.model))
        self.assertIsNone(stt_whisper.resolve_model("small.en"))

    def test_a_model_that_fails_to_load_is_unavailable_not_a_traceback(self):
        fake = FakeFw()
        with fake.installed(), mock.patch.object(fake.module, "WhisperModel", side_effect=RuntimeError("bad")):
            with self.assertRaises(engines.Unavailable) as cm:
                stt_whisper.WhisperStt(str(self.model))
        self.assertIn("could not load", str(cm.exception))


class TestFetch(WhisperCase):
    def test_downloads_into_the_state_folder_and_says_size_and_place(self):
        fake, lines = FakeFw(), []
        got = stt_whisper_fetch.fetch_model("tiny.en", fw_utils=fake.utils, out=lines.append)
        dest = stt_whisper.models_dir() / "tiny.en"
        self.assertEqual((got, fake.fetched), (str(dest), [("tiny.en", str(dest))]))
        self.assertTrue(any("2 MB" in x and str(dest) in x for x in lines), lines)
        self.assertEqual(stt_whisper.resolve_model("tiny.en"), str(dest))

    def test_a_second_fetch_does_not_download_again(self):
        fake = FakeFw()
        stt_whisper_fetch.fetch_model("tiny.en", fw_utils=fake.utils, out=lambda s: None)
        stt_whisper_fetch.fetch_model("tiny.en", fw_utils=fake.utils, out=lambda s: None)
        self.assertEqual(len(fake.fetched), 1)

    def test_a_folder_path_is_refused_and_a_failed_download_says_what_to_check(self):
        with self.assertRaises(engines.Unavailable) as cm:
            stt_whisper_fetch.fetch_model(str(self.model), fw_utils=FakeFw().utils)
        self.assertIn("set whisper_model to its name", str(cm.exception))
        bad = types.SimpleNamespace(download_model=mock.Mock(side_effect=OSError("offline")))
        with self.assertRaises(engines.Unavailable) as cm:
            stt_whisper_fetch.fetch_model("tiny.en", fw_utils=bad)
        self.assertIn("could not download", str(cm.exception))

    def test_the_page_command_uses_voice_toml_and_needs_no_service(self):
        (self.dir / "voice.toml").write_text('whisper_model = "base.en"\n')
        fetch = mock.Mock()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pager.main(["--fetch-speech-model"], {"fetch": fetch, "request": mock.Mock(
                side_effect=AssertionError("no service call"))})
        self.assertEqual(code, 0)
        fetch.assert_called_once_with("base.en")

    def test_the_page_command_reports_a_failure_with_exit_13(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = pager.main(["--fetch-speech-model"], {"fetch": mock.Mock(side_effect=engines.Unavailable(
                "not available: x"))})
        self.assertEqual(code, pager.EXIT_UNAVAILABLE)
        self.assertIn("not available: x", err.getvalue())


class TestSelection(WhisperCase):
    def machine(self, stack, modules=()):
        stack.enter_context(mock.patch.object(engines, "_have_module", lambda n: n in modules))
        stack.enter_context(mock.patch("platform.system", lambda: "Linux"))
        stack.enter_context(mock.patch.object(engines, "probe_server", lambda *a, **k: (False, "no answer")))
        stack.enter_context(mock.patch("shutil.which", lambda n: None))

    @unittest.skipUnless(np, "numpy is not installed")   # the warm-up transcription needs it
    def test_auto_prefers_whisper_over_vosk_when_package_and_model_are_here(self):
        fake, vosk = FakeFw(), FakeVosk({})
        with contextlib.ExitStack() as st, fake.installed(), vosk.installed():
            self.machine(st, {"vosk"})
            p = engines.pick_stt(self.cfg(whisper_model=str(self.model), vosk_model=str(self.dir)))
        self.assertEqual(p.name, "whisper")
        self.assertIn("auto", p.why)
        self.assertIn("tiny.en, 2 threads", p.why)
        self.assertEqual(vosk.models, [])

    def test_auto_falls_back_to_vosk_and_says_why_when_the_model_is_missing(self):
        fake, vosk = FakeFw(), FakeVosk({})
        with contextlib.ExitStack() as st, fake.installed(), vosk.installed():
            self.machine(st, {"vosk"})
            p = engines.pick_stt(self.cfg(whisper_model="base.en", vosk_model=str(self.dir)))
        self.assertEqual(p.name, "vosk")
        self.assertIn("whisper: not available: no Whisper model base.en", p.why)
        self.assertEqual(fake.downloads, [])

    def test_a_named_whisper_is_never_swapped_for_vosk(self):
        vosk = FakeVosk({})
        with contextlib.ExitStack() as st, vosk.installed(), mock.patch.dict(sys.modules, {"faster_whisper": None}):
            self.machine(st, {"vosk"})
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_stt(self.cfg(stt="whisper", vosk_model=str(self.dir)))
        self.assertIn("faster-whisper package is not installed", str(cm.exception))

    @unittest.skipUnless(np, "numpy is not installed")   # the warm-up transcription needs it
    def test_the_named_engine_line_carries_model_threads_and_load_time(self):
        fake = FakeFw()
        with contextlib.ExitStack() as st, fake.installed():
            self.machine(st)
            p = engines.pick_stt(self.cfg(stt="whisper", whisper_model=str(self.model), whisper_threads=2))
        self.assertTrue(p.why.startswith("set in voice.toml; model "), p.why)
        self.assertRegex(p.engine.engine_note, r"^whisper \(set in voice.toml; model .*, 2 threads, int8, hints on \(from the page\), loaded in ")

    @unittest.skipUnless(np, "numpy is not installed")   # the warm-up transcription needs it
    def test_check_speech_names_it_without_a_call_or_the_service(self):
        (self.dir / "voice.toml").write_text(f'stt = "whisper"\ntts = "http"\nwhisper_model = "{self.model}"\n')
        fake = FakeFw()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as st, fake.installed(), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            self.machine(st)
            st.enter_context(mock.patch.object(pager.selfcheck, "check_engines", lambda s, t: []))   # tests/unit/test_voice_selfcheck.py
            code = pager.main(["--check-speech"], {"request": mock.Mock(side_effect=AssertionError("no service"))})
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("stt=whisper (set in voice.toml; model", out.getvalue())

    def test_the_setting_names_load_and_are_checked(self):
        self.assertEqual(self.cfg(stt="whisper").stt, "whisper")
        for bad in ({"whisper_threads": 0}, {"whisper_beam": 99}, {"whisper_compute": "int4"}, {"whisper_model": 3}):
            with self.assertRaises(cfgmod.ConfigError):
                self.cfg(**bad)

    def test_suggest_and_write_default_say_auto(self):
        self.assertEqual(engines.suggest(), ("auto", "auto"))
        text = cfgmod.write_default(self.dir / "new.toml", *engines.suggest())
        self.assertIn('stt = "auto"', text)
        cfgmod.from_dict({"opening": "x", **__import__("tomllib").loads(text)})


@unittest.skipUnless(np, "numpy is not installed")
class TestPagerWithWhisper(WhisperCase):
    def rig(self, says, replies, **kw):
        r = Rig(str(self.dir), replies=replies, **kw)
        self.fake = FakeFw(says)
        with self.fake.installed():
            self.eng = stt_whisper.WhisperStt(str(self.model))
        r.engines = lambda: (self.eng, r.tts, FakeVad())
        return r

    def test_a_choice_and_a_spoken_yes_are_confirmed_on_one_transcript_each(self):
        r = self.rig({1: "Roll back.", 2: "Yes, roll back."}, ["x", "y"])
        with sync_threads():
            code, doc, err = r.run_json()
        self.assertEqual((code, doc["choice_index"], doc["tries"]), (0, 0, 0))
        self.assertEqual(doc["diagnostics"][0]["tries"][0]["alternatives"], 1)

    def test_a_misheard_while_back_selects_nothing(self):
        r = self.rig({1: "While back.", 2: "Ball back.", 3: "A while back."}, ["x", "y", "z"])
        with sync_threads():
            code, doc, err = r.run_json("--once")
        self.assertEqual((code, doc["outcome"]), (pager.EXIT_NO_ANSWER, "no_answer"))
        self.assertIsNone(doc["choice_index"])

    def test_the_debug_log_holds_the_heard_text_and_the_numbers_as_numbers(self):
        r = self.rig({1: [seg("Roll back.", lp=-0.42, ns=0.03, cr=0.9)], 2: "Yes, roll back."}, ["x", "y"])
        debuglog.set_on(now=1_000_000.0)
        r.dbg = debuglog.open_log(now=1_000_001.0)
        with sync_threads():
            code, out, err = r.run()
        self.assertEqual(code, 0)
        heard = [json.loads(x) for x in debuglog.log_path().read_text().splitlines()]
        heard = [x for x in heard if x["kind"] == "heard"]
        self.assertEqual(heard[0]["text"], "Roll back.")
        st = heard[0]["stt_stats"]
        self.assertEqual((st["no_speech_prob"], st["avg_logprob"], st["compression_ratio"]), (0.03, -0.42, 0.9))
        self.assertTrue(all(isinstance(st[k], float) for k in ("no_speech_prob", "avg_logprob")))

    def test_the_pager_hands_the_engine_the_seconds_of_detected_voice(self):
        r = self.rig({1: "Roll back.", 2: "Yes, roll back."}, ["x", "y"])
        seen = []
        real = stt_whisper.WhisperStt._heard

        def spy(self_, pcm_, voice_s=None, prompt=None):
            seen.append(voice_s)
            return real(self_, pcm_, voice_s, prompt)
        with sync_threads(), mock.patch.object(stt_whisper.WhisperStt, "_heard", spy):
            r.run()
        self.assertTrue(seen and all(isinstance(v, float) and v > 0 for v in seen), seen)

    def test_an_invented_thank_you_on_a_click_sized_window_is_not_an_answer(self):
        r = self.rig({1: "Thank you."}, ["x", "x", "x"])
        with sync_threads(), mock.patch.object(stt_whisper, "SHORT_VOICE_S", 99.0):
            code, doc, _ = r.run_json("--once")
        self.assertEqual(code, pager.EXIT_NO_ANSWER)


HINTS = ["roll back", "rollback", "leave it", "yes", "no"]


@unittest.skipUnless(np, "numpy is not installed")
class TestHints(WhisperCase):
    def prompt_for(self, fake, **kw):
        e = self.engine(fake, **kw)
        hints = kw.pop("_hints", HINTS)
        listen(e.open_pager(1, hints=hints), [pcm(1)])
        return fake.calls[-1]["initial_prompt"]

    def test_the_hints_become_the_initial_prompt_joined_by_comma_space(self):
        self.assertEqual(self.prompt_for(FakeFw({1: "roll back"})), "roll back, rollback, leave it, yes, no")

    def test_whisper_prompt_overrides_and_off_ignores_the_page(self):
        self.assertEqual(self.prompt_for(FakeFw({1: "x"}), prompt="my own, words"), "my own, words")
        self.assertIsNone(self.prompt_for(FakeFw({1: "x"}), hints="off"))
        self.assertEqual(self.prompt_for(FakeFw({1: "x"}), hints="off", prompt="my own"), "my own")

    def test_a_window_with_no_hints_gets_no_prompt(self):
        fake = FakeFw({1: "x"})
        e = self.engine(fake)
        listen(e.open_pager(1), [pcm(1)])
        self.assertIsNone(fake.calls[-1]["initial_prompt"])

    def test_the_setting_and_the_default_model(self):
        c = cfgmod.VoiceConfig
        self.assertEqual((c.whisper_hints, c.whisper_model), ("auto", "base.en"))
        self.assertEqual(self.cfg(whisper_hints="off").whisper_hints, "off")
        with self.assertRaises(cfgmod.ConfigError):
            self.cfg(whisper_hints="maybe")
        self.assertIn("auto", inspect_default(stt_whisper.WhisperStt, "hints"))

    def test_the_engine_line_says_whether_hints_are_on_and_a_tiny_model_gets_a_plain_warning(self):
        tiny = self.engine(FakeFw())
        self.assertIn("hints on (from the page)", tiny.detail)
        self.assertIn("warning: hints with a tiny model can turn noise into a choice; base.en is recommended",
                      tiny.detail)
        self.assertNotIn("warning", self.engine(FakeFw(), hints="off").detail)
        self.assertIn("hints off", self.engine(FakeFw(), hints="off").detail)
        base = self.dir / "base.en"
        base.mkdir()
        (base / "model.bin").write_bytes(b"x")
        b = self.engine(FakeFw(), model=str(base))
        self.assertIn("hints on (from the page)", b.detail)
        self.assertNotIn("warning", b.detail)

    def test_check_speech_prints_the_tiny_warning(self):
        (self.dir / "voice.toml").write_text(f'stt = "whisper"\ntts = "http"\nwhisper_model = "{self.model}"\n')
        out = io.StringIO()
        fake = FakeFw()
        with fake.installed(), contextlib.redirect_stdout(out), mock.patch("platform.system", lambda: "Linux"), \
                mock.patch.object(pager.selfcheck, "check_engines", lambda s, t: []):
            code = pager.main(["--check-speech"], {"request": mock.Mock(side_effect=AssertionError("no service"))})
        self.assertEqual(code, 0)
        self.assertIn("hints with a tiny model can turn noise into a choice", out.getvalue())

    def test_only_whisper_takes_hints_and_vosk_is_unchanged(self):
        from sparephone.voice import stt_vosk
        self.assertTrue(stt_whisper.WhisperStt.takes_hints)
        self.assertFalse(getattr(stt_vosk.VoskStt, "takes_hints", False))
        self.assertNotIn("hints", inspect_params(stt_vosk.VoskStt.open_pager))

    # ---- the noise guard
    def hear(self, text, voice_s, prompt="roll back, rollback, leave it, yes, no", **kw):
        e = self.engine(FakeFw({1: text}), **kw)
        return e._heard(pcm(1), voice_s, prompt)

    def test_the_prompt_echoed_from_a_window_with_no_voice_is_empty(self):
        for said in ("rollback, rollback,", "Roll back.", "Rollback, rollback, rollback.", "Yes, no.", "leave it, yes"):
            h = self.hear(said, 0.1)
            self.assertEqual((h.text, h.stats["rejected"]), ("", "hint_echo"), said)

    def test_the_same_words_from_a_window_with_real_voice_reach_the_matcher(self):
        h = self.hear("rollback, rollback,", 0.6)
        self.assertEqual(h.text, "rollback, rollback,")
        ch = pager.parse_choices(["roll back", "leave it"])
        self.assertEqual(pager.classify_answer(h.text, ch), ("match", 0))
        self.assertEqual(self.hear("rollback, rollback,", None).text, "rollback, rollback,")     # unknown length: kept

    def test_other_words_in_a_short_window_are_not_the_hint_echo(self):
        self.assertEqual(self.hear("roll it back", 0.1).text, "roll it back")
        self.assertEqual(self.hear("rollback robot", 0.1).text, "rollback robot")

    def test_without_a_prompt_the_guard_is_off(self):
        self.assertEqual(self.hear("rollback", 0.1, prompt="").text, "rollback")

    def test_the_existing_rules_still_drop_an_echoed_hint_from_a_real_window(self):
        h = self.hear([seg("rollback, rollback,", lp=-1.4, ns=0.9)], 0.8)
        self.assertEqual((h.text, h.stats["rejected"]), ("", "no_speech"))
        h = self.hear([seg("rollback, rollback,", lp=-1.3, ns=0.1)], 0.8)
        self.assertEqual((h.text, h.stats["rejected"]), ("", "low_logprob"))


def inspect_params(fn):
    import inspect
    return list(inspect.signature(fn).parameters)


def inspect_default(cls, name):
    import inspect
    return inspect.signature(cls.__init__).parameters[name].default


@unittest.skipUnless(np, "numpy is not installed")
class TestPagerHints(WhisperCase):
    def rig(self, says, replies, **kw):
        r = Rig(str(self.dir), replies=replies, **kw)
        self.fake = FakeFw(says)
        with self.fake.installed():
            self.eng = stt_whisper.WhisperStt(str(self.model))
        r.engines = lambda: (self.eng, r.tts, FakeVad())
        return r

    def test_the_engine_gets_the_pages_phrases_and_the_read_back_adds_the_pending_choice(self):
        r = self.rig({1: "Roll it back.", 2: "Yes, rollback confirmed."}, ["x", "y"])
        with sync_threads():
            code, doc, err = r.run_json()
        self.assertEqual((code, doc["choice_index"]), (0, 0))
        prompts = [c["initial_prompt"] for c in self.fake.calls[1:]]      # the first call is the warm-up
        self.assertEqual(prompts, ["roll back, rollback, leave it, yes, no",
                                   "roll back, rollback, leave it, yes, no, yes, roll back"])


class TestSource(unittest.TestCase):
    def test_only_the_fetch_file_can_download_and_the_adapter_never_names_a_download(self):
        adapter = (ROOT / "sparephone" / "voice" / "stt_whisper.py").read_text()
        code = "\n".join(l.split("#", 1)[0] for l in adapter.splitlines())
        for word in ("download_model", "snapshot_download", "urlopen", "urllib", "requests"):
            self.assertNotIn(word, code, word)
        self.assertIn("local_files_only=True", adapter)
        users = [f.name for f in (ROOT / "sparephone" / "voice").glob("*.py")
                 if "download_model(" in f.read_text()]
        self.assertEqual(users, ["stt_whisper_fetch.py"])

    def test_the_adapter_is_covered_by_the_no_disk_scan(self):
        from test_voice_stt_memory import ALLOWED_WRITERS
        names = {f.name for f in (ROOT / "sparephone" / "voice").glob("*.py")}
        self.assertTrue({"stt_whisper.py", "stt_whisper_fetch.py"} <= names)
        self.assertNotIn("stt_whisper.py", ALLOWED_WRITERS)


if __name__ == "__main__":
    unittest.main()


PROMPT = "an AI assistant calling on behalf of Pat, French drain, downspout, permit, bond, insurance"


@unittest.skipUnless(np, "numpy is not installed")
class TestPromptRetry(WhisperCase):
    """A call's whisper_prompt pulled short answers under the logprob floor on a real call (2026-12-01, laptop ear): the
    numbers below are that call's, measured on its own turns. A rejected prompted decode is decoded again bare."""

    def hear(self, by_prompt, voice_s=0.8, prompt=PROMPT):
        fake = FakeFw({1: by_prompt})
        e = self.engine(fake, prompt=prompt)
        n = len(fake.calls)
        h = e._heard(pcm(1), voice_s)
        return h, [c["initial_prompt"] for c in fake.calls[n:]]

    def test_a_yes_the_prompt_ate_is_heard_bare(self):
        h, prompts = self.hear({PROMPT: [seg("Yeah.", lp=-1.223, ns=0.335)], None: [seg("Yeah.", lp=-0.59, ns=0.443)]})
        self.assertEqual(h.text, "Yeah.")
        self.assertEqual(prompts, [PROMPT, None])
        self.assertEqual((h.stats["prompt_retry"], h.stats["prompt_rejected"]), (True, "low_logprob"))
        self.assertNotIn("rejected", h.stats)

    def test_a_short_answer_and_a_day_the_prompt_ate_are_heard_bare(self):
        for prompted, bare in (([seg("My own crew.", lp=-1.294, ns=0.135)], [seg("Lay on crew.", lp=-0.665, ns=0.17)]),
                               ([seg("first day", lp=-1.053, ns=0.106)], [seg("first day at the moment.", lp=-0.982)])):
            h, _ = self.hear({PROMPT: prompted, None: bare})
            self.assertEqual(h.text, bare[0].text)

    def test_a_no_speech_reject_is_retried_too(self):
        h, prompts = self.hear({PROMPT: [seg("okay", lp=-1.4, ns=0.7)], None: [seg("Sure.", lp=-0.4, ns=0.3)]})
        self.assertEqual((h.text, h.stats["prompt_rejected"]), ("Sure.", "no_speech"))

    def test_a_prompted_decode_that_passes_is_kept_and_not_decoded_twice(self):
        h, prompts = self.hear({PROMPT: [seg("fake email at email.com.", lp=-0.574)], None: [seg("say email", lp=-0.5)]})
        self.assertEqual((h.text, prompts), ("fake email at email.com.", [PROMPT]))
        self.assertNotIn("prompt_retry", h.stats)

    def test_a_repetition_reject_is_not_retried(self):
        h, prompts = self.hear({PROMPT: [seg("drain drain drain drain", lp=-0.3, cr=3.1)], None: [seg("Okay then.")]})
        self.assertEqual((h.text, prompts, h.stats["rejected"]), ("", [PROMPT], "repetition"))

    def test_both_under_the_floor_with_real_voice_hand_on_the_bare_words_flagged(self):
        h, _ = self.hear({PROMPT: [seg("eh", lp=-1.5)], None: [seg("My own crew.", lp=-1.2, ns=0.2)]}, voice_s=0.6)
        self.assertEqual(h.text, "My own crew.")
        self.assertTrue(h.stats["low_confidence"])
        self.assertNotIn("rejected", h.stats)

    def test_both_under_the_floor_with_little_or_unknown_voice_stay_empty(self):
        for voice_s in (0.2, None):
            h, _ = self.hear({PROMPT: [seg("eh", lp=-1.5)], None: [seg("My own crew.", lp=-1.2)]}, voice_s=voice_s)
            self.assertEqual((h.text, h.stats["rejected"]), ("", "low_logprob"), voice_s)

    def test_an_invented_phrase_or_a_loop_is_never_handed_on_as_low_confidence(self):
        for bare in ([seg("Okay.", lp=-1.341, ns=0.74)], [seg("no no no no no no", lp=-1.3, cr=3.0)]):
            h, _ = self.hear({PROMPT: [seg("eh", lp=-2.381, ns=0.577)], None: bare}, voice_s=0.9)
            self.assertEqual(h.text, "", bare)
            self.assertNotIn("low_confidence", h.stats)

    def test_page_hints_are_never_retried(self):
        fake = FakeFw({1: {"roll back, leave it": [seg("ball back", lp=-1.6)], None: [seg("call back")]}})
        e = self.engine(fake)
        n = len(fake.calls)
        got = listen(e.open_pager(hints=("roll back", "leave it")), [pcm(1)])
        self.assertEqual(got.text, "")
        self.assertEqual([c["initial_prompt"] for c in fake.calls[n:]], ["roll back, leave it"])

    def test_no_prompt_no_retry(self):
        h, prompts = self.hear({None: [seg("ball back", lp=-1.6)]}, prompt="")
        self.assertEqual((h.text, prompts), ("", [None]))




@unittest.skipUnless(np, "numpy is not installed")
class TestNoTypePromptLocally(WhisperCase):
    """The session sets stream.qtype on call turns; local Whisper does not make it a prompt (the session gate: the
    yes/no hint plus its retry doubled decode time on the laptop and left the callee 25 s unanswered)."""

    def test_a_call_turns_qtype_is_no_prompt(self):
        fake = FakeFw({1: "ok"})
        e = self.engine(fake)
        st = e.open()
        st.qtype = "yes_no"
        listen(st, [pcm(1)])
        self.assertIsNone(fake.calls[-1]["initial_prompt"])

