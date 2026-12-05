"""Two measured defects, pinned: (1) the Parakeet ear goes cold, so it keeps itself warm during a call and the self
check times it; (2) the pager read the voice agent's `stt` and ran on an ear that cannot hear "rollback", so it has its
own `pager_stt`. Fakes only: no real engine, no MLX, no network, no files."""
import contextlib
import io
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import pager, statusrows  # noqa: E402
from sparephone.voice import config as cfgmod  # noqa: E402
from sparephone.voice import engines, selfcheck, stt  # noqa: E402
from sparephone.voice.interfaces import SttEvent  # noqa: E402
from test_voice_stt_memory import FakeModel, ThreadBoundModel, fake_mlx_modules  # noqa: E402
from test_pager import CHOICES  # noqa: E402
from voice_fakes import Sim  # noqa: E402
from test_voice_session import opened  # noqa: E402

try:
    import numpy  # noqa: F401
    HAVE_NUMPY = True
except ImportError:
    HAVE_NUMPY = False

WARM_SAMPLES = int(stt.RATE * stt.WARM_CLIP_S)


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return cond()


class CountingModel(ThreadBoundModel):
    """Counts warm jobs (silence of WARM_SAMPLES) and real ones, and can hold a real job inside generate."""

    def __init__(self):
        super().__init__()
        self.warm = self.real = 0
        self.hold = None                                   # an Event: a real job waits on it inside generate

    def generate(self, mel):
        if len(mel) == WARM_SAMPLES:
            self.warm += 1
        else:
            self.real += 1
            if self.hold is not None:
                self.hold.wait(5)
        return super().generate(mel)


@unittest.skipUnless(HAVE_NUMPY, "numpy is not installed: the Parakeet engine cannot run here")
class TestKeepWarm(unittest.TestCase):
    def setUp(self):
        mods = fake_mlx_modules()
        mods["parakeet_mlx"].from_pretrained = self._load      # built on the worker thread, like the real model
        for target, value in (("WARM_IDLE_S", 0.05), ("WARM_TICK_S", 0.01)):
            p = mock.patch.object(stt, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(sys.modules, mods)
        p.start()
        self.addCleanup(p.stop)
        self.engine = stt.ParakeetStt()
        self.addCleanup(self.engine.call_ended)

    def _load(self, name):
        self.model = CountingModel()
        return self.model

    def test_no_job_runs_when_no_call_is_active(self):
        time.sleep(0.3)
        self.assertEqual((self.model.warm, self.model.real), (0, 0))

    def test_a_call_warms_at_once_and_keeps_ticking_on_the_one_worker(self):
        self.engine.call_started()
        self.assertTrue(wait_for(lambda: self.model.warm >= 3), "no repeated warm-up while idle")
        self.assertEqual(self.model.real, 0)            # ThreadBoundModel raises off the worker: counts only worker runs

    def test_it_stops_when_the_call_ends(self):
        self.engine.call_started()
        self.assertTrue(wait_for(lambda: self.model.warm >= 2))
        self.engine.call_ended()
        time.sleep(0.1)                                 # a tick already in flight may finish
        seen = self.model.warm
        time.sleep(0.3)
        self.assertEqual(self.model.warm, seen)

    def test_a_second_call_started_does_not_start_a_second_ticker(self):
        self.engine.call_started()
        first = self.engine._warm_stop
        self.engine.call_started()
        self.assertIs(self.engine._warm_stop, first)

    def test_a_tick_never_queues_ahead_of_a_real_job(self):
        self.model.hold = threading.Event()
        self.engine.call_started()
        self.assertTrue(wait_for(lambda: self.model.warm >= 1))
        job = threading.Thread(target=lambda: self.engine._transcribe(b"\x00\x10" * 1600), daemon=True)
        job.start()
        self.assertTrue(wait_for(lambda: self.model.real == 1), "the real job never reached the model")
        before = self.model.warm
        time.sleep(0.3)                                 # many ticks and idle periods pass while the real job runs
        self.assertEqual(self.model.warm, before, "a warm-up was queued behind a running real job")
        self.assertEqual(self.engine._worker._pending, 1, "a warm-up is waiting behind the real job")
        self.model.hold.set()
        job.join(5)
        self.assertTrue(wait_for(lambda: self.model.warm > before), "ticking did not resume after the real job")

    def test_a_queued_real_job_also_suppresses_the_tick(self):
        busy = threading.Event()
        gate = threading.Event()
        threading.Thread(target=lambda: self.engine._worker.run(lambda: (busy.set(), gate.wait(5))), daemon=True).start()
        busy.wait(5)
        threading.Thread(target=lambda: self.engine._transcribe(b"\x00\x10" * 1600), daemon=True).start()
        self.assertTrue(wait_for(self.engine._worker.busy))
        self.engine.call_started()
        time.sleep(0.2)
        self.assertEqual(self.model.warm, 0)
        self.assertEqual(self.engine._worker._pending, 3)    # the held job, the real one, and only the immediate warm-up
        gate.set()
        self.assertTrue(wait_for(lambda: self.model.warm >= 1))


class TestSessionTellsTheEar(unittest.TestCase):
    def test_start_and_end_call_the_optional_hooks_once_each(self):
        sim = Sim()
        calls = []
        sim.stt.call_started = lambda: calls.append("started")
        sim.stt.call_ended = lambda: calls.append("ended")
        sim.start()
        sim.run(500)
        self.assertEqual(calls, ["started"])
        sim.line.gone = True
        sim.run(700)
        self.assertEqual(sim.session.state.value, "ended")
        self.assertEqual(calls, ["started", "ended"])

    def test_an_engine_without_the_hooks_needs_no_change(self):
        sim = Sim()
        sim.start()
        sim.run(500)
        sim.line.gone = True
        sim.run(700)
        self.assertEqual(sim.session.state.value, "ended")

    def test_a_hook_that_raises_never_breaks_the_call(self):
        sim = Sim()
        sim.stt.call_started = lambda: 1 / 0
        sim.start()
        sim.run(500)
        self.assertNotEqual(sim.session.state.value, "ended")

    def test_heard_carries_the_transcription_time(self):
        sim = opened(Sim(texts={1: "Hello there."}, stt_delay=0.4))
        recs = []
        sim.session.dbg = types.SimpleNamespace(record=lambda kind, **f: recs.append((kind, f)), audio=lambda *a: None,
                                                turn_wav=lambda f: None)
        sim.speak(3100, 4000, 1)
        sim.run(3100 + 900 + 3000)
        heard = [f for k, f in recs if k == "heard"]
        self.assertTrue(heard)
        self.assertTrue(380 <= heard[0]["stt_ms"] <= 600, heard[0]["stt_ms"])


class TimedEngine:
    """Answers instantly except where told: delays[i] seconds for run i."""
    engine_note = "timed (test)"

    def __init__(self, delays, hooks=True):
        self.delays, self.runs = list(delays), 0
        if hooks:                                          # an engine with the keep-warm pair, like Parakeet
            self.call_started = self.call_ended = lambda: None

    def open(self):
        eng = self

        def work(pcm):
            d = eng.delays[min(eng.runs, len(eng.delays) - 1)]
            eng.runs += 1
            time.sleep(d)
            return ""
        return stt.ThreadedSttStream(work)


class TestSlowSelfCheck(unittest.TestCase):
    def test_the_bound_is_two_seconds_for_the_one_second_clip(self):
        self.assertEqual(selfcheck.SLOW_STT_S, 2.0)

    def test_a_slow_second_run_is_a_failed_check_with_a_plain_line(self):
        ok, text = selfcheck.check_stt(TimedEngine([0, 0.4]), 10, slow_s=0.2)
        self.assertFalse(ok)
        self.assertRegex(text, r"answered but too slowly: 0\.[4-6] s")
        self.assertIn("timed", text)

    def test_an_engine_without_the_keep_warm_hooks_is_never_failed_on_time(self):
        ok, text = selfcheck.check_stt(TimedEngine([0, 0.4], hooks=False), 10, slow_s=0.2)
        self.assertTrue(ok, text)
        self.assertRegex(text, r"first run 0\.0 s, second run 0\.[4-6] s")

    def test_a_slow_first_run_alone_passes_and_is_reported(self):
        ok, text = selfcheck.check_stt(TimedEngine([0.4, 0]), 10, slow_s=0.2)
        self.assertTrue(ok, text)
        self.assertRegex(text, r"first run 0\.[3-9] s, second run 0\.[0-1] s")

    def test_the_clip_runs_twice(self):
        eng = TimedEngine([0])
        selfcheck.check_stt(eng, 10)
        self.assertEqual(eng.runs, 2)

    def test_check_engines_marks_a_slow_ear_fail(self):
        from test_voice_selfcheck import FakeTts
        with mock.patch.object(selfcheck, "SLOW_STT_S", 0.1):
            res = selfcheck.check_engines(TimedEngine([0, 0.3]), FakeTts())
        self.assertEqual(res[0][0], "FAIL")


# ---------------------------------------------------------------- pager_stt

class EarBase:
    takes_hints = False


class FakeWhisper(EarBase):
    takes_hints = True


def machine(stack, modules, system="Linux", whisper_model=True, vosk_dir=None, ultra=False):
    """A machine with these python packages (and a Whisper model folder or not); engines are fakes named by what
    built them, so no real engine loads. ultra True: Parakeet Ultra can run here (the helper and model are in place);
    False: it cannot, whatever this Mac really has."""
    stack.enter_context(mock.patch.object(engines, "ultra_reason", lambda *a, **k: None if ultra else "no helper"))
    stack.enter_context(mock.patch.object(engines, "_have_module", lambda n: n in modules))
    stack.enter_context(mock.patch("platform.system", lambda: system))
    stack.enter_context(mock.patch("sparephone.voice.stt_whisper.resolve_model", lambda name: "/m" if whisper_model else None))

    def make(name, cfg, probe=False):
        why = engines._stt_reason(cfg, name, system, have_module=engines._have_module)
        if why:
            raise engines.Unavailable(f"not available: {name} ({why})")
        eng = FakeWhisper() if name == "whisper" else EarBase()
        eng.kind = name
        if name == "ultra":
            eng.pick_note = engines.ULTRA_AUTO_WHY      # the real engine carries it (engines._make_stt)
        return eng
    stack.enter_context(mock.patch.object(engines, "_make_stt", make))


def cfg(**kw):
    return cfgmod.from_dict({"opening": "x", "vosk_model": "/nowhere", **kw})


class TestPagerSttResolution(unittest.TestCase):
    """The old-vs-new table. OLD: the pager used pick_stt(cfg), the voice agent's own choice. NEW pager: pick_pager_stt.
    The voice agent's engine is pick_stt either way, so it is checked unchanged in every row."""

    def both(self, modules, system="Linux", whisper_model=True, ultra=False, **kw):
        with contextlib.ExitStack() as st:
            machine(st, modules, system, whisper_model, ultra=ultra)
            with mock.patch("os.path.isdir", lambda p: True):
                c = cfg(**kw)
                return (engines.pick_stt(c).name, engines.pick_pager_stt(c).name)

    def test_linux_with_whisper_installed_is_identical(self):
        self.assertEqual(self.both({"faster_whisper", "vosk"}), ("whisper", "whisper"))           # old: whisper, whisper
        self.assertEqual(self.both({"faster_whisper", "vosk"}, stt="whisper"), ("whisper", "whisper"))

    def test_linux_with_vosk_only_is_identical(self):
        self.assertEqual(self.both({"vosk"}), ("vosk", "vosk"))                                    # old: vosk, vosk

    def test_a_mac_with_parakeet_only_is_identical_but_warned(self):
        self.assertEqual(self.both({"parakeet_mlx", "mlx"}, "Darwin"), ("parakeet", "parakeet"))   # old: parakeet, parakeet

    def test_a_mac_with_parakeet_and_whisper_moves_only_the_pager(self):
        self.assertEqual(self.both({"parakeet_mlx", "mlx", "faster_whisper"}, "Darwin"),
                         ("parakeet", "whisper"))                                                  # old: parakeet, parakeet

    def test_a_mac_with_parakeet_and_ultra_ready_moves_only_the_voice_agent(self):
        # OLD: (parakeet, parakeet). NEW voice agent: ultra first. The pager follows `stt` when Whisper is absent.
        self.assertEqual(self.both({"parakeet_mlx", "mlx"}, "Darwin", ultra=True), ("ultra", "ultra"))
        # Whisper present: the pager is untouched (whisper), the voice agent is ultra
        self.assertEqual(self.both({"parakeet_mlx", "mlx", "faster_whisper"}, "Darwin", ultra=True), ("ultra", "whisper"))

    def test_a_mac_with_the_helper_built_but_no_model_is_identical(self):
        # ultra_reason is not None (model missing): auto leaves ultra out, so the tried list reads as before
        self.assertEqual(self.both({"parakeet_mlx", "mlx"}, "Darwin", ultra=False), ("parakeet", "parakeet"))
        with contextlib.ExitStack() as st:
            machine(st, {"parakeet_mlx", "mlx"}, "Darwin", ultra=False)
            self.assertEqual(engines.pick_stt(cfg()).why, "auto")

    def test_stt_named_parakeet_on_a_mac_with_ultra_ready_is_identical(self):
        self.assertEqual(self.both({"parakeet_mlx", "mlx"}, "Darwin", ultra=True, stt="parakeet"), ("parakeet", "parakeet"))
        self.assertEqual(self.both({"parakeet_mlx", "mlx", "faster_whisper"}, "Darwin", ultra=True, stt="parakeet"),
                         ("parakeet", "whisper"))

    def test_the_pager_names_no_ultra_unless_pager_stt_says_so(self):
        # Whisper absent: the pager falls back to what stt gives. That is now ultra on a Mac with it ready, an ear
        # without hints: it warns and --check-speech exits 13 (see TestWarningAndExit), exactly as for parakeet.
        with contextlib.ExitStack() as st:
            machine(st, {"parakeet_mlx", "mlx"}, "Darwin", ultra=True)
            picked = engines.pick_pager_stt(cfg())
        self.assertEqual(picked.name, "ultra")
        self.assertFalse(getattr(picked.engine, "takes_hints", False))
        self.assertEqual(pager.hints_warning(picked.engine), pager.NO_HINTS_WARNING)
        # the voice agent's "fastest ear" note is about conversation: the pager's pick must not carry it
        self.assertNotIn("fastest ear", picked.why)
        self.assertNotIn("fastest ear", picked.engine.engine_note)

    def test_whisper_without_its_model_is_not_available_for_the_pager(self):
        self.assertEqual(self.both({"parakeet_mlx", "mlx", "faster_whisper"}, "Darwin", whisper_model=False),
                         ("parakeet", "parakeet"))

    def test_stt_named_explicitly_and_pager_stt_unset(self):
        # whisper present: the pager prefers it whatever stt names; the voice agent keeps its named engine
        self.assertEqual(self.both({"faster_whisper", "vosk"}, stt="vosk"), ("vosk", "whisper"))   # old pager: vosk
        self.assertEqual(self.both({"faster_whisper", "parakeet_mlx", "mlx"}, "Darwin", stt="parakeet"),
                         ("parakeet", "whisper"))
        # whisper absent: the pager follows stt exactly as before
        self.assertEqual(self.both({"vosk"}, stt="vosk"), ("vosk", "vosk"))
        self.assertEqual(self.both({"parakeet_mlx", "mlx"}, "Darwin", stt="parakeet"), ("parakeet", "parakeet"))

    def test_a_named_pager_stt_is_obeyed_and_leaves_the_voice_agent_alone(self):
        self.assertEqual(self.both({"faster_whisper", "parakeet_mlx", "mlx"}, "Darwin", pager_stt="parakeet"),
                         ("parakeet", "parakeet"))
        self.assertEqual(self.both({"faster_whisper", "vosk"}, stt="vosk", pager_stt="whisper"), ("vosk", "whisper"))

    def test_a_named_pager_stt_that_cannot_run_is_an_error_that_says_so(self):
        with contextlib.ExitStack() as st:
            machine(st, {"vosk"})
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_pager_stt(cfg(pager_stt="whisper"))
        self.assertIn("not available: whisper", str(cm.exception))
        self.assertIn("faster-whisper", str(cm.exception))

    def test_the_pager_gets_its_ear_from_pager_stt_and_the_voice_agent_does_not(self):
        with contextlib.ExitStack() as st:
            machine(st, {"parakeet_mlx", "mlx", "faster_whisper"}, "Darwin")
            st.enter_context(mock.patch.object(engines, "_make_tts", lambda *a, **k: types.SimpleNamespace()))
            c = cfg(tts="flite")
            self.assertEqual(engines.pick_speech(c)[0].name, "parakeet")
            self.assertEqual(engines.pick_speech(c, pager=True)[0].name, "whisper")

    def test_the_engine_note_says_why(self):
        with contextlib.ExitStack() as st:
            machine(st, {"faster_whisper"})
            picked = engines.pick_pager_stt(cfg())
        self.assertIn("pager prefers whisper", picked.engine.engine_note)

    def test_the_setting_is_validated_and_defaults_to_auto(self):
        self.assertEqual(cfgmod.from_dict({"opening": "x"}).pager_stt, "auto")
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.from_dict({"opening": "x", "pager_stt": "bogus"})

    def test_availability_and_the_status_row_agree_with_the_choice(self):
        have = lambda n: n in {"parakeet_mlx", "mlx", "faster_whisper"}                 # noqa: E731
        av = engines.availability(cfg(tts="flite"), system="Darwin", have_module=have, model_folder=lambda n: "/m",
                                  ultra=lambda: "no helper")
        self.assertEqual((av["stt"]["pick"], av["pager"]["pick"]), ("parakeet", "whisper"))
        self.assertIn("pager ear: whisper", statusrows.speech_text_from(av))
        av = engines.availability(cfg(tts="flite"), system="Darwin", have_module=lambda n: n in {"parakeet_mlx", "mlx"},
                                  model_folder=lambda n: None, ultra=lambda: "no helper")
        self.assertEqual(av["pager"]["pick"], "parakeet")
        self.assertIn("install Whisper", statusrows.speech_text_from(av))

    def test_write_default_mentions_the_setting_commented_out(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            text = cfgmod.write_default(Path(d) / "v.toml", "auto", "auto")
        self.assertIn('# pager_stt = "auto"', text)


# ---------------------------------------------------------------- the warning and exit 13

class PagerCase(unittest.TestCase):
    def run_pager(self, argv, stt_engine, **vcfg):
        out, err = io.StringIO(), io.StringIO()
        deps = {"vcfg": cfg(**vcfg), "engines": lambda: (stt_engine, types.SimpleNamespace(engine_note="tts (test)"), None),
                "selfcheck": lambda s, t: [("ok", "fine")],
                "pcfg": pager.config_from_dict({}), "request": mock.Mock(side_effect=AssertionError("no service call")),
                "service_config": lambda: pager.voicecfg.VoiceConfig()}      # .opener: the default; no real config read
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pager.main(argv, deps)
        return code, out.getvalue(), err.getvalue()


class TestWarningAndExit(PagerCase):
    def ear(self, hints, name="ear"):
        e = types.SimpleNamespace(engine_note=f"{name} (test)")
        if hints:
            e.takes_hints = True
        return e

    def test_an_ear_with_hints_gets_no_warning_and_exit_0(self):
        code, out, err = self.run_pager(["--check-speech"], self.ear(True))
        self.assertEqual((code, err), (0, ""))

    def test_a_deaf_ear_on_auto_warns_once_and_exits_13(self):
        for name in ("parakeet", "ultra"):
            code, out, err = self.run_pager(["--check-speech"], self.ear(False, name))
            self.assertEqual(code, pager.EXIT_UNAVAILABLE, name)
            self.assertEqual(err.count("warning:"), 1)
            self.assertIn("cannot take the page's phrases as hints", err)
            self.assertIn("install the Whisper ear", err)
            self.assertIn("docs/SPEECH-LINUX.md", err)
            self.assertIn("pager_stt", err)                   # the way out is named

    def test_vosk_the_linux_fallback_only_warns(self):
        code, out, err = self.run_pager(["--check-speech"], self.ear(False, "vosk"))
        self.assertEqual(code, 0)
        self.assertEqual(err.count("warning:"), 1)

    def test_naming_the_engine_is_the_acknowledgment(self):
        code, out, err = self.run_pager(["--check-speech"], self.ear(False, "parakeet"), pager_stt="parakeet")
        self.assertEqual(code, 0)
        self.assertEqual(err.count("warning:"), 1)            # still warned, not refused

    def test_dry_run_warns_but_never_fails_on_it(self):
        code, out, err = self.run_pager(["--dry-run", *CHOICES], self.ear(False, "parakeet"))
        self.assertEqual(code, 0)
        self.assertEqual(err.count("warning:"), 1)

    def test_a_failing_self_check_still_exits_13_for_its_own_reason(self):
        out, err = io.StringIO(), io.StringIO()
        deps = {"vcfg": cfg(pager_stt="vosk"), "engines": lambda: (self.ear(False), types.SimpleNamespace(), None),
                "selfcheck": lambda s, t: [("FAIL", "broken")]}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(pager.main(["--check-speech"], deps), pager.EXIT_UNAVAILABLE)

    def test_the_real_page_prints_the_warning_before_it_dials(self):
        from test_pager import CHOICES, MESSAGE, Rig
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(tmp, replies=[None, None, None])
            rig.stt.engine_note = "ear (test)"
            code, out, err = rig.run([*CHOICES, "--once", MESSAGE])
        self.assertEqual(err.count("warning: this ear cannot take the page's phrases as hints"), 1)

    def test_whisper_prints_no_warning_on_a_real_page(self):
        from test_pager import CHOICES, MESSAGE, Rig
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(tmp, replies=[None, None, None])
            rig.stt.takes_hints = True
            code, out, err = rig.run([*CHOICES, "--once", MESSAGE])
        self.assertNotIn("as hints", err)


if __name__ == "__main__":
    unittest.main()
