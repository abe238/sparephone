"""The three rows status, the status page and the doctor share: Keep awake, Debug logging, Speech.

No model is loaded, no engine built, no network (the speech probes are injected), nothing is written outside a
temp folder. No row may carry a number, an address, a transcript or a path."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

import test_wizard as W  # noqa: E402
from sparephone import cli, statuspage, statusrows  # noqa: E402
from sparephone.voice import config as voicecfg, debuglog, engines  # noqa: E402
from sparephone.wizard import checks  # noqa: E402

NUMBER, ADDRESS, TEXT = "+15550100123", "AA:BB:CC:DD:EE:FF", "meet me at the secret place"


def cfg(**kw):
    return voicecfg.from_dict(dict({"opening": "unused"}, **kw))


def have_only(*names):
    return lambda module: module in names


NO_SERVER = lambda url, strict=True, timeout=None: (False, "no answer")        # noqa: E731
SERVER = lambda url, strict=True, timeout=None: (True, "answered in 3 ms")      # noqa: E731


class TestSpeechAvailability(unittest.TestCase):
    def probe(self, c=None, have=(), model=None, flite=False, server=NO_SERVER, system="Linux"):
        with mock.patch.object(engines.shutil, "which", lambda p: "/usr/bin/flite" if flite and p == "flite" else None):
            return engines.availability(c or cfg(), system=system, have_module=have_only(*have),
                                        model_folder=lambda name: model, probe=server)

    def test_nothing_installed_reports_each_reason_and_no_pick(self):
        a = self.probe()
        self.assertEqual(a["stt"]["pick"], None)
        self.assertEqual((a["tts"]["pick"], a["tts"]["last_resort"]), ("http", True))     # what pick_tts falls back to
        self.assertEqual(list(a["stt"]["unavailable"]), ["parakeet", "whisper", "vosk"])
        self.assertIn("faster-whisper", a["stt"]["unavailable"]["whisper"])
        self.assertEqual(list(a["tts"]["unavailable"]), ["phonon", "http", "flite"])

    def test_auto_picks_the_first_that_would_work_and_lists_the_rest(self):
        a = self.probe(have=("faster_whisper",), model="/m/base.en", flite=True)
        self.assertEqual((a["stt"]["pick"], a["tts"]["pick"]), ("whisper", "flite"))
        self.assertEqual(list(a["stt"]["unavailable"]), ["parakeet", "vosk"])
        self.assertEqual(list(a["tts"]["unavailable"]), ["phonon", "http"])

    def test_a_missing_model_is_the_reason_when_the_package_is_there(self):
        a = self.probe(have=("faster_whisper",), model=None)
        self.assertIn("no Whisper model", a["stt"]["unavailable"]["whisper"])
        self.assertIn("fetch-speech-model", a["stt"]["unavailable"]["whisper"])

    def test_a_speech_server_that_answers_wins_over_flite(self):
        a = self.probe(flite=True, server=SERVER)
        self.assertEqual(a["tts"]["pick"], "phonon")

    def test_a_named_engine_is_the_only_one_considered(self):
        a = self.probe(c=cfg(stt="vosk"), have=("faster_whisper",), model="/m")
        self.assertEqual(a["stt"]["pick"], None)
        self.assertEqual(list(a["stt"]["unavailable"]), ["vosk"])
        self.assertTrue(a["stt"]["named"])

    def test_no_engine_is_built_and_no_model_is_loaded(self):
        boom = AssertionError("an engine was built")
        with mock.patch("sparephone.voice.stt_whisper.WhisperStt", side_effect=boom), \
                mock.patch("sparephone.voice.stt_vosk.VoskStt", side_effect=boom), \
                mock.patch("sparephone.voice.tts_flite.FliteTts", side_effect=boom):
            a = self.probe(have=("faster_whisper", "vosk"), model="/m/base.en", flite=True)
        self.assertEqual(a["stt"]["pick"], "whisper")
        for name in ("faster_whisper", "vosk", "parakeet_mlx"):
            self.assertNotIn(name, sys.modules)                 # find_spec only: nothing was imported

    def test_the_text_is_one_short_line_with_no_path_or_address(self):
        a = self.probe(have=("faster_whisper",), model=None, flite=True)
        text = statusrows.speech_text_from(a)
        self.assertIn("stt: none", text)
        self.assertIn("tts: flite", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("/", text.replace("and/or", ""))


class TestKeepAwakeText(unittest.TestCase):
    def view(self, **kw):
        return dict({"mode": "plugged_in", "held": True, "on_mains": True, "problem": None, "looked_s_ago": 2.0}, **kw)

    def test_held(self):
        self.assertEqual(statusrows.keep_awake_text(self.view(), "linux"),
                         "plugged_in: held (a closed lid will not suspend this computer)")

    def test_on_battery_says_why(self):
        t = statusrows.keep_awake_text(self.view(held=False, on_mains=False), "linux")
        self.assertEqual(t, "plugged_in: not held (on battery)")

    def test_off(self):
        self.assertEqual(statusrows.keep_awake_text(self.view(mode="off", held=False, on_mains=None), "linux"),
                         "off: nothing is held")

    def test_lid_policy_unavailable_and_unreadable_power(self):
        t = statusrows.keep_awake_text(self.view(held=False, on_mains=True,
                                                 problem="the system refused the keep-awake request (DBusException)"), "linux")
        self.assertEqual(t, "plugged_in: not held (the system refused the lid-switch request)")
        t = statusrows.keep_awake_text(self.view(held=False, on_mains=None,
                                                 problem="the power source could not be read, so the lid switch is not held"), "linux")
        self.assertEqual(t, "plugged_in: not held (the power source could not be read)")

    def test_not_reported_and_not_linux(self):
        self.assertEqual(statusrows.keep_awake_text(None, "mac"), "not used on this computer (Linux only)")
        self.assertIn("not reported", statusrows.keep_awake_text(None, "linux"))
        self.assertIn("always", statusrows.keep_awake_text(None, "linux", setting="always"))

    def test_hostile_values_never_reach_the_text(self):
        t = statusrows.keep_awake_text({"mode": NUMBER, "held": TEXT, "on_mains": ADDRESS, "problem": NUMBER + TEXT}, "linux")
        for secret in (NUMBER, TEXT, ADDRESS):
            self.assertNotIn(secret, t)


class TestDebugText(unittest.TestCase):
    def test_off_and_on_with_until_audio_and_size(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "voice-debug.log"
            log.write_text("x" * 123)
            with mock.patch.object(debuglog, "log_path", lambda: log), \
                    mock.patch.object(debuglog, "settings_path", lambda: Path(d) / "debug.toml"):
                off = statusrows.debug_text(now=1000.0, env={})
                (Path(d) / "debug.toml").write_text("until = 90000\naudio = true\n")
                on = statusrows.debug_text(now=1000.0, env={})
        self.assertTrue(off.startswith("off"), off)
        self.assertIn("log 123 bytes", off)
        self.assertTrue(on.startswith("ON"), on)
        self.assertIn("until ", on)
        self.assertIn("audio recording on", on)
        self.assertNotIn(d, on)                                   # never the folder

    def test_the_status_command_reuses_the_debug_function(self):
        self.assertIn("statusrows.debug_text()", Path(cli.__file__).read_text())


class TestStatusPageView(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(statusrows, "os_name", lambda: "linux")      # this test file runs on a Mac too
        p.start()
        self.addCleanup(p.stop)

    def view(self, **over):
        st = {"status": "ok", "link": {"telephony": True}, "keep_awake": {
            "mode": "plugged_in", "held": False, "on_mains": False, "problem": None, "looked_s_ago": 1.0}}
        st.update(over)
        rows = {"debug": "off", "speech": "stt: whisper; tts: flite"}
        return statuspage.reduce_status(st, statuspage.CallLog(), {}, 1.0, rows=rows)

    def test_rows_are_in_the_view_as_plain_text(self):
        v = self.view()
        self.assertEqual(v["keep_awake"], "plugged_in: not held (on battery)")
        self.assertEqual((v["debug"], v["speech"]), ("off", "stt: whisper; tts: flite"))

    def test_without_rows_the_fields_are_null_not_guessed(self):
        v = statuspage.reduce_status({"status": "ok", "link": {}}, statuspage.CallLog(), {}, 1.0)
        self.assertEqual((v["debug"], v["speech"]), (None, None))

    def test_hostile_keep_awake_from_the_service_is_dropped(self):
        v = self.view(keep_awake={"mode": TEXT, "held": NUMBER, "problem": ADDRESS})
        for secret in (NUMBER, TEXT, ADDRESS):
            self.assertNotIn(secret, str(v["keep_awake"]))

    def test_the_page_draws_the_three_rows(self):
        html = statuspage.HTML_PATH.read_text()
        for word in ("Keep awake", "Debug logging", "Speech"):
            self.assertIn(word, html)

    def test_the_source_caches_the_speech_probe(self):
        calls = []
        now = [100.0]
        src = statuspage.Source(request=lambda op, args, timeout=0: {"status": "ok", "link": {}, "event_seq": 1}
                                if op == "status" else {"status": "timeout"},
                                limits=lambda: {}, clock=lambda: now[0],
                                rows=lambda: calls.append(1) or {"debug": "off", "speech": "s"})
        src.view()
        now[0] += 2
        src.view()
        self.assertEqual(len(calls), 1)                          # not a probe per refresh
        now[0] += 60
        src.view()
        self.assertEqual(len(calls), 2)


class TestStatusAndDoctorRows(W.Machine):
    @staticmethod
    def fake_speech(system):
        system.speech_text = lambda: "stt: whisper; tts: flite"      # the System hook; a fake without it shows no row

    def test_status_shows_keep_awake_debug_and_speech(self):
        w = self.machine(mac=False)
        s = self.system(w)
        self.fake_speech(s)
        orig = s.service_state
        s.service_state = lambda: dict(orig(), keep_awake={"mode": "plugged_in", "held": True, "on_mains": True,
                                                            "problem": None, "looked_s_ago": 1.0})
        self.assertEqual(cli.status(s, W.PLAIN), 0)
        text = self.text(s)
        self.assertIn("Keep awake", text)
        self.assertIn("plugged_in: held", text)
        self.assertIn("Debug logging", text)
        self.assertIn("Speech", text)
        self.assertIn("stt: whisper; tts: flite", text)
        for secret in (NUMBER, ADDRESS):
            self.assertNotIn(secret, text)

    def test_status_on_a_mac_says_keep_awake_is_not_used(self):
        s = self.system(self.machine())
        self.fake_speech(s)
        self.assertEqual(cli.status(s, W.PLAIN), 0)
        self.assertIn("not used on this computer", self.text(s))

    def test_doctor_rows_on_linux_do_not_stop_it_saying_ready(self):
        w = self.machine(mac=False)
        w.paired = True
        from sparephone import policy
        policy.write_config(self.config, "+12025550143")
        for rel in checks.ROUTING_FILES:
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("")
        s = self.system(w)
        self.fake_speech(s)
        self.assertEqual(cli.doctor(s, W.PLAIN), 0, self.text(s))
        text = self.text(s)
        self.assertIn("Keep awake", text)
        self.assertIn("Speech", text)
        self.assertIn("stt: whisper; tts: flite", text)
        self.assertIn("Everything is ready.", text)

    def test_the_wizard_screens_do_not_gain_the_doctor_rows(self):
        rows = [r.key for r in checks.linux_checks(self.system(self.machine(mac=False)), self.home)]
        self.assertNotIn("keep_awake", rows)
        self.assertNotIn("speech", rows)


if __name__ == "__main__":
    unittest.main()


class TestSpeechRowWording(unittest.TestCase):
    """Measured on a real machine: with an engine picked, the bracket named the engine that was
    passed over and read as if the one in use were missing."""

    def test_a_picked_engine_lists_the_others_as_also_tried(self):
        from sparephone import statusrows
        av = {"stt": {"pick": "whisper", "unavailable": {}},
              "tts": {"pick": "phonon", "unavailable": {"http": "no http speech server answered"}}}
        text = statusrows.speech_text_from(av)
        self.assertIn("tts: phonon [also tried: http: no http speech server answered]", text)
        self.assertNotIn("not available", text)
        self.assertNotIn("virtual environment", text)

    def test_no_engine_says_not_available_and_where_it_looked(self):
        from sparephone import statusrows
        av = {"stt": {"pick": None, "unavailable": {"whisper": "the faster-whisper package is not installed"}},
              "tts": {"pick": "phonon", "unavailable": {}}}
        text = statusrows.speech_text_from(av)
        self.assertIn("stt: none [not available: whisper: the faster-whisper package is not installed]", text)
        self.assertIn("a virtual environment may have more", text)
        self.assertNotIn("/", text)
