"""The Parakeet Ultra engine (sparephone/voice/stt_ultra.py) against a FAKE helper that speaks the same protocol, and the
picker rules around it: named ultra is obeyed, `auto` tries it first only when it can run, a fixed "not available" message when the helper or the model is
missing. No Swift toolchain, no model and no Mac needed. Everything is written to temp folders."""
import os
import stat
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone import statusrows  # noqa: E402
from sparephone.voice import config as voicecfg  # noqa: E402
from sparephone.voice import engines  # noqa: E402
from sparephone.voice import stt_ultra  # noqa: E402
from sparephone.voice.audio import RATE  # noqa: E402

FAKE = r'''
import json, os, struct, sys, time
mode = os.environ.get("FAKE_MODE", "ok")
out = sys.stdout.buffer
def say(o):
    out.write((json.dumps(o) + "\n").encode()); out.flush()
if mode == "never_ready":
    time.sleep(60)
if mode == "bad_model":
    say({"error": "model_missing"}); sys.exit(2)
if mode == "old_proto":
    say({"ready": True, "proto": 99}); sys.exit(0)
marker = os.environ.get("FAKE_MARKER", "")
starts = os.environ.get("FAKE_STARTS", "")
if starts:
    open(starts, "a").write("x")
if mode == "die_then_never_ready" and os.path.exists(marker):
    time.sleep(60)
say({"ready": True, "proto": 1, "load_s": 0.25})
while True:
    head = sys.stdin.buffer.read(4)
    if len(head) < 4:
        sys.exit(0)
    (n,) = struct.unpack("<I", head)
    pcm = sys.stdin.buffer.read(n)
    if mode == "die":
        os._exit(1)
    if mode in ("die_once", "die_then_never_ready") and not os.path.exists(marker):
        open(marker, "w").close(); os._exit(1)
    if mode == "hang":
        time.sleep(60)
    if mode == "error":
        say({"error": "transcribe_failed"}); continue
    if mode == "garbage":
        out.write(b"this is not json\n"); out.flush(); continue
    say({"text": "" if not any(pcm) else " heard %d bytes " % len(pcm)})
'''

SPEECH = b"\x10\x20" * 1600          # 0.1 s of non-silent PCM
SILENCE = b"\x00\x00" * 1600


def cfg(**kw):
    return voicecfg.from_dict(dict({"opening": "unused"}, **kw))


def wait_dead(p, seconds=5.0):
    t = time.monotonic()
    while p.poll() is None and time.monotonic() - t < seconds:
        time.sleep(0.02)
    return p.poll() is not None


class FakeHelperCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.script = self.tmp / "fake_helper.py"
        self.script.write_text(FAKE)
        self.model = self.tmp / "model"
        self.model.mkdir()
        self.engines_made = []

    def tearDown(self):
        for e in self.engines_made:
            e.close()
        self._tmp.cleanup()

    def make(self, mode="ok", **kw):
        env = dict(os.environ, FAKE_MODE=mode, FAKE_MARKER=str(self.tmp / "marker"),
                   FAKE_STARTS=str(self.tmp / "starts"))
        e = stt_ultra.UltraStt([sys.executable, str(self.script)], self.model, env=env, **kw)
        self.engines_made.append(e)
        return e


class TestHandshake(FakeHelperCase):
    def test_ready_is_awaited_when_the_engine_is_built(self):
        e = self.make()
        self.assertIsNotNone(e._proc)
        self.assertIsNone(e._proc.p.poll())
        self.assertEqual(e.load_s, 0.25)
        self.assertIn("ready", e.detail)

    def test_a_helper_that_never_becomes_ready_is_unavailable_with_a_clear_message(self):
        t = time.monotonic()
        with self.assertRaises(engines.Unavailable) as cm:
            self.make("never_ready", ready_timeout_s=0.5)
        self.assertLess(time.monotonic() - t, 10)
        self.assertTrue(str(cm.exception).startswith("not available: ultra"))
        self.assertIn("did not become ready within 0.5 s", str(cm.exception))

    def test_a_helper_that_reports_a_start_error_gives_its_fixed_reason(self):
        with self.assertRaises(engines.Unavailable) as cm:
            self.make("bad_model")
        self.assertIn("the model folder is missing", str(cm.exception))

    def test_a_different_protocol_version_is_unavailable(self):
        with self.assertRaises(engines.Unavailable) as cm:
            self.make("old_proto")
        self.assertIn("different protocol version", str(cm.exception))

    def test_a_helper_that_cannot_be_started_is_unavailable(self):
        with self.assertRaises(engines.Unavailable):
            stt_ultra.UltraStt([str(self.tmp / "nothing-here")], self.model)


class TestTranscripts(FakeHelperCase):
    def test_a_normal_transcript(self):
        e = self.make()
        self.assertEqual(e._transcribe(SPEECH), "heard 3200 bytes")

    def test_an_empty_transcript_is_an_empty_string(self):
        e = self.make()
        self.assertEqual(e._transcribe(SILENCE), "")

    def test_the_stream_returns_the_final_event(self):
        e = self.make()
        s = e.open()
        s.feed(SPEECH[:640])
        s.feed(SPEECH[640:])
        s.finish()
        ev = self.poll_final(s)
        self.assertEqual((ev.kind, ev.text), ("final", "heard 3200 bytes"))

    def poll_final(self, s):
        t = time.monotonic()
        while time.monotonic() - t < 10:
            got = s.poll()
            if got:
                return got[0]
            time.sleep(0.02)
        self.fail("no event")

    def test_several_utterances_use_one_helper(self):
        e = self.make()
        pid = e._proc.p.pid
        for _ in range(3):
            self.assertEqual(e._transcribe(SPEECH), "heard 3200 bytes")
        self.assertEqual(e._proc.p.pid, pid)


class TestFailuresAreNotSilence(FakeHelperCase):
    def test_a_helper_killed_mid_utterance_is_an_error_not_an_empty_string(self):
        e = self.make("die")
        with self.assertRaises(stt_ultra.UltraError):
            e._transcribe(SPEECH)

    def test_the_stream_turns_that_into_an_error_event_never_a_final_empty_one(self):
        e = self.make("die")
        s = e.open()
        s.feed(SPEECH)
        s.finish()
        ev = TestTranscripts.poll_final(self, s)
        self.assertEqual(ev.kind, "error")

    def test_one_restart_recovers_a_helper_that_died_once(self):
        e = self.make("die_once")
        first = e._proc.p.pid
        self.assertEqual(e._transcribe(SPEECH), "heard 3200 bytes")
        self.assertNotEqual(e._proc.p.pid, first)

    def test_a_helper_that_died_between_utterances_is_restarted(self):
        e = self.make()
        e._proc.kill()
        wait_dead(e._proc.p)
        self.assertEqual(e._transcribe(SPEECH), "heard 3200 bytes")

    def test_a_hung_helper_times_out_with_an_error(self):
        e = self.make("hang", call_timeout_s=0.4)
        t = time.monotonic()
        with self.assertRaises(stt_ultra.UltraError) as cm:
            e._transcribe(SPEECH)
        self.assertLess(time.monotonic() - t, 15)
        self.assertIn("too long", str(cm.exception))

    def starts(self):
        return len((self.tmp / "starts").read_text())

    def test_a_hung_helper_is_not_tried_again_because_a_retry_could_not_finish_in_time(self):
        e = self.make("hang", call_timeout_s=0.4)
        t = time.monotonic()
        with self.assertRaises(stt_ultra.UltraError):
            e._transcribe(SPEECH)
        self.assertLess(time.monotonic() - t, 0.4 * 2)        # one timeout, not two
        self.assertEqual(self.starts(), 1)                     # no second helper was started for this utterance
        self.assertIsNone(e._proc)                             # the next utterance starts a fresh one

    def test_an_error_reply_is_an_error(self):
        e = self.make("error")
        with self.assertRaises(stt_ultra.UltraError):
            e._transcribe(SPEECH)

    def test_an_error_reply_keeps_the_healthy_helper_and_does_not_send_the_audio_again(self):
        e = self.make("error")
        pid = e._proc.p.pid
        for _ in range(3):
            with self.assertRaises(stt_ultra.UltraError):
                e._transcribe(SPEECH)
        self.assertEqual(e._proc.p.pid, pid)
        self.assertEqual(self.starts(), 1)

    def test_a_restart_during_a_call_is_bounded_far_below_the_first_load_timeout(self):
        """The first load may take two minutes (Core ML compiles). A restart mid-call holds the lock, so it gets
        RESTART_TIMEOUT_S: here the second helper never becomes ready and the utterance fails quickly."""
        e = self.make("die_then_never_ready", ready_timeout_s=60)
        t = time.monotonic()
        with mock.patch.object(stt_ultra, "RESTART_TIMEOUT_S", 0.5):
            with self.assertRaises(stt_ultra.UltraError) as cm:
                e._transcribe(SPEECH)
        self.assertLess(time.monotonic() - t, 10)
        self.assertIn("could not be restarted", str(cm.exception))

    def test_audio_shorter_than_a_tenth_of_a_second_is_heard_nothing_and_never_reaches_the_helper(self):
        e = self.make("die")                                   # a helper that dies on any utterance
        self.assertEqual(e._transcribe(b"\x10\x20" * (stt_ultra.MIN_SAMPLES - 1)), "")
        self.assertIsNone(e._proc.p.poll())                    # still alive: it was never asked
        self.assertEqual(stt_ultra.MIN_SAMPLES, RATE // 10)

    def test_each_utterance_after_a_restart_gets_its_own_answer(self):
        e = self.make("ok")
        e._proc.kill(); wait_dead(e._proc.p)
        self.assertEqual(e._transcribe(SPEECH), "heard 3200 bytes")
        self.assertEqual(e._transcribe(SPEECH * 2), "heard 6400 bytes")

    def test_a_reply_that_is_not_json_is_an_error(self):
        e = self.make("garbage")
        with self.assertRaises(stt_ultra.UltraError):
            e._transcribe(SPEECH)

    def test_an_error_message_never_carries_the_audio_or_text(self):
        e = self.make("error")
        with self.assertRaises(stt_ultra.UltraError) as cm:
            e._transcribe(SPEECH)
        self.assertNotIn("heard", str(cm.exception))
        self.assertNotIn("/", str(cm.exception))

    def test_a_failed_restart_is_an_error_too(self):
        e = self.make()
        e._proc.kill()
        wait_dead(e._proc.p)
        e._argv = [sys.executable, str(self.tmp / "gone.py")]       # the restart will not become ready
        e._env = dict(os.environ, FAKE_MODE="ok")
        with self.assertRaises(stt_ultra.UltraError):
            e._transcribe(SPEECH)


class TestShutdown(FakeHelperCase):
    def test_closing_stdin_ends_the_helper(self):
        e = self.make()
        p = e._proc.p
        p.stdin.close()
        self.assertTrue(wait_dead(p), "the helper must exit when its stdin closes")
        self.assertEqual(p.returncode, 0)

    def test_close_ends_the_helper(self):
        e = self.make()
        p = e._proc.p
        e.close()
        self.assertTrue(wait_dead(p))


class TestPicker(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def mac(self):
        return mock.patch.multiple(engines.platform, system=lambda: "Darwin", machine=lambda: "arm64")

    def model_folder(self, complete=True, name="parakeet-ultra", marker=True):
        m = self.tmp / name
        for part in engines.ULTRA_MODEL_PARTS[: 4 if complete else 2]:
            (m / part).mkdir(parents=True)
        if marker:
            (m / engines.ULTRA_MODEL_MARKER).write_text("0" * 40)
        return m

    def helper(self):
        h = self.tmp / "ultra-stt"
        h.write_text(f"#!{sys.executable}\n" + FAKE)
        h.chmod(h.stat().st_mode | stat.S_IXUSR)
        return h

    def test_the_plain_auto_list_is_unchanged_and_ultra_joins_it_only_when_it_can_run(self):
        self.assertEqual(engines._auto_stt(), ["parakeet", "whisper", "vosk"])
        with mock.patch.object(engines, "ultra_reason", lambda *a, **k: None):
            self.assertEqual(engines._stt_order(cfg()), ["ultra", "parakeet", "whisper", "vosk"])
        with mock.patch.object(engines, "ultra_reason", lambda *a, **k: engines.ULTRA_NO_MODEL):
            self.assertEqual(engines._stt_order(cfg()), ["parakeet", "whisper", "vosk"])

    def test_auto_does_not_build_ultra_when_it_cannot_run(self):
        def boom(*a, **k):
            raise AssertionError("auto must not build an ultra that cannot run")
        no = lambda *a, **k: engines.ULTRA_NO_HELPER                                    # noqa: E731
        with mock.patch.object(engines, "ultra_reason", no), mock.patch.object(stt_ultra, "UltraStt", boom), \
                mock.patch.object(engines, "_have_module", lambda m: False):
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_stt(cfg())
            self.assertNotIn("ultra", str(cm.exception))
            av = engines.availability(cfg(), system="Darwin", have_module=lambda m: False, model_folder=lambda n: None)
        self.assertEqual(list(av["stt"]["unavailable"]), ["parakeet", "whisper", "vosk"])

    def test_auto_picks_ultra_first_on_apple_silicon_when_helper_and_model_are_ready(self):
        h, m = self.helper(), self.model_folder()
        with self.mac(), mock.patch.object(engines, "_have_module", lambda n: n in ("parakeet_mlx", "mlx")):
            picked = engines.pick_stt(cfg(ultra_helper=str(h), ultra_model=str(m)))
            try:
                self.assertEqual(picked.name, "ultra")
                self.assertEqual(picked.why.split("; ")[0:2], ["auto", engines.ULTRA_AUTO_WHY])
                self.assertTrue(picked.engine.engine_note.startswith("ultra (auto; the fastest ear here"))
                av = engines.availability(cfg(ultra_helper=str(h), ultra_model=str(m)), system="Darwin",
                                          have_module=lambda n: True, model_folder=lambda n: "/m")
                self.assertEqual(av["stt"]["pick"], "ultra")
            finally:
                picked.engine.close()

    def test_auto_skips_ultra_with_the_helper_built_but_the_model_missing(self):
        h = self.helper()
        with self.mac(), mock.patch.object(engines, "_have_module", lambda n: n in ("parakeet_mlx", "mlx")), \
                mock.patch.object(engines, "_make_stt", lambda name, c, probe=False: types.SimpleNamespace(kind=name)):
            picked = engines.pick_stt(cfg(ultra_helper=str(h), ultra_model=str(self.tmp / "absent")))
        self.assertEqual((picked.name, picked.why), ("parakeet", "auto"))

    def test_auto_never_picks_ultra_on_linux_or_an_intel_mac_even_with_a_helper_and_model(self):
        h, m = self.helper(), self.model_folder()
        for system, machine in (("Linux", "x86_64"), ("Linux", "arm64"), ("Darwin", "x86_64")):
            with mock.patch.multiple(engines.platform, system=lambda s=system: s, machine=lambda mm=machine: mm):
                self.assertEqual(engines._stt_order(cfg(ultra_helper=str(h), ultra_model=str(m))),
                                 ["parakeet", "whisper", "vosk"], (system, machine))

    def test_a_named_parakeet_is_obeyed_on_a_mac_with_ultra_ready(self):
        h, m = self.helper(), self.model_folder()
        built = []
        with self.mac(), mock.patch.object(engines, "_make_stt",
                                           lambda name, c, probe=False: built.append(name) or types.SimpleNamespace()):
            picked = engines.pick_stt(cfg(stt="parakeet", ultra_helper=str(h), ultra_model=str(m)))
        self.assertEqual((picked.name, picked.why, built), ("parakeet", "set in voice.toml", ["parakeet"]))

    def test_a_broken_ultra_under_auto_fails_the_self_check_like_a_named_one_not_a_quiet_swap(self):
        from sparephone.voice import selfcheck
        h, m = self.helper(), self.model_folder()
        with self.mac(), mock.patch.dict(os.environ, {"FAKE_MODE": "error"}), \
                mock.patch.object(engines, "_have_module", lambda n: n in ("parakeet_mlx", "mlx")):
            picked = engines.pick_stt(cfg(ultra_helper=str(h), ultra_model=str(m)))      # ready, then fails per turn
            try:
                self.assertEqual(picked.name, "ultra")
                ok, text = selfcheck.check_stt(picked.engine)
            finally:
                picked.engine.close()
        self.assertFalse(ok, text)

    def test_the_config_accepts_ultra_and_still_rejects_typos(self):
        self.assertEqual(cfg(stt="ultra").stt, "ultra")
        with self.assertRaises(voicecfg.ConfigError):
            cfg(stt="ultra2")

    def test_off_a_mac_ultra_says_so(self):
        with mock.patch.multiple(engines.platform, system=lambda: "Linux", machine=lambda: "x86_64"):
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_stt(cfg(stt="ultra"))
        self.assertEqual(str(cm.exception), f"not available: ultra ({engines.ULTRA_NEED})")

    def test_a_missing_helper_is_a_fixed_message(self):
        with self.mac():
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_stt(cfg(stt="ultra", ultra_helper=str(self.tmp / "nope"), ultra_model=str(self.model_folder())))
        self.assertEqual(str(cm.exception), f"not available: ultra ({engines.ULTRA_NO_HELPER})")
        self.assertNotIn(str(self.tmp), str(cm.exception))

    def test_a_missing_or_incomplete_model_folder_is_a_fixed_message(self):
        h = self.helper()
        for model in (self.tmp / "absent", self.model_folder(complete=False, name="parakeet-ultra"),
                      self.model_folder(name="other-name"), self.model_folder(name="x/parakeet-ultra", marker=False)):
            with self.mac(), self.subTest(model=model.name):
                with self.assertRaises(engines.Unavailable) as cm:
                    engines.pick_stt(cfg(stt="ultra", ultra_helper=str(h), ultra_model=str(model)))
                self.assertEqual(str(cm.exception), f"not available: ultra ({engines.ULTRA_NO_MODEL})")

    def test_the_pager_and_the_voice_agent_share_the_setting_and_the_message(self):
        # both go through pick_speech(cfg), which reads cfg.stt: naming ultra names it for both.
        with mock.patch.multiple(engines.platform, system=lambda: "Linux", machine=lambda: "x86_64"):
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_speech(cfg(stt="ultra", tts="flite"))
        self.assertIn(f"speech to text: not available: ultra ({engines.ULTRA_NEED})", str(cm.exception))

    def test_with_the_helper_and_model_in_place_ultra_is_picked_when_named(self):
        h, m = self.helper(), self.model_folder()
        with self.mac():
            picked = engines.pick_stt(cfg(stt="ultra", ultra_helper=str(h), ultra_model=str(m)))
            try:
                self.assertEqual(picked.name, "ultra")
                self.assertIn("set in voice.toml", picked.why)
                self.assertIn("model loaded in 0.2 s", picked.why)
                s = picked.engine.open()
                s.feed(SPEECH)
                s.finish()
                got = []
                t = time.monotonic()
                while not got and time.monotonic() - t < 10:
                    got = s.poll()
                    time.sleep(0.02)
                self.assertEqual((got[0].kind, got[0].text), ("final", "heard 3200 bytes"))
            finally:
                picked.engine.close()

    def test_a_helper_that_is_built_but_never_ready_is_not_available(self):
        h, m = self.helper(), self.model_folder()
        with self.mac(), mock.patch.dict(os.environ, {"FAKE_MODE": "bad_model"}):
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_stt(cfg(stt="ultra", ultra_helper=str(h), ultra_model=str(m)))
        self.assertIn("the model folder is missing", str(cm.exception))


class TestStatusRow(unittest.TestCase):
    def test_the_speech_row_names_ultra_and_why_it_is_not_available(self):
        av = engines.availability(cfg(stt="ultra"), system="Linux", have_module=lambda m: False,
                                  model_folder=lambda n: None, ultra=lambda: engines.ULTRA_NO_HELPER)
        text = statusrows.speech_text_from(av)
        self.assertIn("stt: none [not available: ultra: the helper is not built here", text)
        self.assertNotIn("/", text)

    def test_the_speech_row_names_ultra_when_it_would_be_used(self):
        av = engines.availability(cfg(stt="ultra"), system="Darwin", have_module=lambda m: False,
                                  model_folder=lambda n: None, ultra=lambda: None)
        self.assertTrue(av["stt"]["named"])
        self.assertTrue(statusrows.speech_text_from(av).startswith("stt: ultra"))

    def test_the_reasons_carry_no_path(self):
        for r in (engines.ULTRA_NEED, engines.ULTRA_NO_HELPER, engines.ULTRA_NO_MODEL):
            self.assertNotIn("/", r)


if __name__ == "__main__":
    unittest.main()
