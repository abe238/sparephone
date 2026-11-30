"""Regressions from the adversarial review of the setup wizard (commit 59ba30e). Each test failed before its fix.

No hardware, no network, no service, no terminal. Numbers are fictional (555-01xx).
Run: /opt/homebrew/bin/python3 -B -m unittest tests.unit.test_wizard_repair
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

import earlier_names as E  # noqa: E402
import wizard_fake as F  # noqa: E402
from sparephone import cli, policy  # noqa: E402
from sparephone.wizard import checks, flow  # noqa: E402
from sparephone.wizard.system import CallResult  # noqa: E402
from test_wizard import PLAIN, Machine  # noqa: E402

GOOD = {"dial": True, "ring": True, "answer": True, "tones": True, "hangup": True}


def fake_venv(test):
    (test.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    (test.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")


class Calls(Machine):
    def start(self, results):
        w = self.machine(mac=False)
        s = self.system(w)
        s.call_results = list(results)
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "linux"
        policy.write_config(self.config, "+12025550143")
        return wiz, s

    def test_a_failed_hangup_is_never_a_success_and_never_a_second_call(self):
        # Before: the person said yes to the tones and the screen read "Hung up ... works end to end".
        for failure in (None, "unanswered"):
            with self.subTest(failure=failure):
                wiz, s = self.start([CallResult({**GOOD, "hangup": False}, failure)])
                s.key_script = ["enter", "y"]
                with self.assertRaises(flow.Stop) as caught:
                    wiz.step_test()
                shown = " ".join("\n".join(caught.exception.screen.lines()).split())
                self.assertIn("could not confirm the call ended", shown)
                self.assertIn("hang up on the phone itself", shown)
                self.assertNotIn("works end to end", self.text(s) + shown)
                self.assertNotIn("Did you hear three tones", self.text(s))
                self.assertIsNone(wiz.progress.get("test_call"))
                self.assertEqual(s.call_count, 1)

    def test_a_failed_hangup_ends_the_run_with_one_screen(self):
        wiz, s = self.start([CallResult({**GOOD, "hangup": False})])
        self.assertEqual(wiz.run(only="test"), 1)
        self.assertIn("could not confirm the call ended", " ".join(self.text(s).split()))

    def test_tones_that_were_not_sent_are_not_blamed_on_the_person(self):
        # Before: the service said "error", the person was asked, answered n, and read "The service says it sent them."
        wiz, s = self.start([CallResult({**GOOD, "tones": False}, None, "error")])
        s.key_script = ["enter", "enter"]
        self.assertFalse(wiz.step_test())
        text = " ".join(self.text(s).split())
        self.assertNotIn("Did you hear three tones", text)
        self.assertNotIn("says it sent them", text)
        self.assertIn("the tones were not sent", text)
        self.assertIn("when asked to send them", text)
        self.assertEqual(wiz.progress.get("test_call"), "tones_not_heard")

    def test_the_tones_not_heard_answer_no_longer_claims_a_hangup_it_did_not_see(self):
        wiz, s = self.start([])
        s.key_script = ["enter", "n", "enter"]
        wiz.step_test()
        self.assertIn("says it sent them and hung up", " ".join(self.text(s).split()))


class Firmware(Machine):
    def mac(self, **world):
        w = self.machine(venv=True, vendor=True, **world)
        fake_venv(self)
        return w

    def test_a_firmware_check_that_stays_bad_ends_in_one_error_screen(self):
        # Before: 78 downloads in 41 key presses and no error screen (the check never accepted the files).
        w = self.mac(firmware_stuck=True)
        s = self.system(w, max_keys=60)
        self.assertEqual(self.run_wizard(s), 1)
        self.assertEqual(len([e for e in s.log if e[0] == "download"]), 2)
        self.assertLess(s.keys_used, 20)
        text = " ".join(self.text(s).split())
        self.assertIn("still reports its firmware as not in order", text)
        self.assertIn("firmware_dir", text)

    def test_a_config_json_that_is_not_json_is_named_as_that(self):
        w = self.mac()
        (self.home / "bstate").mkdir(parents=True, exist_ok=True)
        (self.home / "bstate" / "config.json").write_text("{not json")
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 1)
        text = " ".join(self.text(s).split())
        self.assertIn("config.json is not valid JSON", text)
        self.assertNotIn("could not be downloaded", text)


class LimitsAndSummary(Machine):
    CUSTOM = ('owner = "+12025550143"\nallowlist = ["owner", "+12025550177"]\ncalls_per_hour = 1\nsms_per_hour = 3\n'
              'inbound_answer = "any"\ngreeting = "Hello from the desk."\n')

    def go(self):
        s = self.system(self.machine(mac=False))
        s.secrets = ["+12025550143", "+12025550143"]
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "linux"
        return wiz, s

    def test_a_config_replaced_by_hand_after_quitting_at_limits_is_left_alone(self):
        # Before: owner_written stayed true, so the custom greeting was lost and calls_per_hour went from 1 to 4.
        wiz, s = self.go()
        wiz.step_owner()
        self.config.write_text(self.CUSTOM)                    # the person edits the file, then runs setup again
        os.chmod(self.config, 0o600)
        again = flow.Wizard(s, PLAIN)
        again.route = "linux"
        again.step_limits()
        self.assertEqual(self.config.read_text(), self.CUSTOM)
        self.assertIn("kept as it is", " ".join(self.text(s).split()))

    def test_the_config_the_wizard_just_wrote_is_still_its_to_adjust(self):
        wiz, s = self.go()
        wiz.step_owner()
        s.key_script = ["right", "enter"]
        wiz.step_limits()
        self.assertEqual(policy.load_config().calls_per_hour, 6)

    def test_the_summary_describes_the_saved_config_not_the_defaults(self):
        # Before: "May call: the owner, and no one else" and "May answer: nobody" for this file.
        self.config.parent.mkdir(parents=True)
        self.config.write_text(self.CUSTOM)
        os.chmod(self.config, 0o600)
        wiz, s = self.go()
        wiz.step_done()
        text = " ".join(self.text(s).split())
        self.assertIn("the owner and 1 other number", text)
        self.assertIn("anyone, including hidden numbers", text)
        self.assertNotIn("no one else", text)
        self.assertNotIn("+1202555", text)

    def test_the_summary_words_for_the_ordinary_config_are_the_same_as_before(self):
        cfg = policy.Config(owner="+12025550143", allowlist=["owner"], inbound_answer="allowlist", loaded=True)
        self.assertEqual(flow.Wizard.may_call(cfg), "the owner, and no one else")
        self.assertEqual(flow.Wizard.may_answer(cfg), "the owner only")
        cfg.inbound_answer = "off"
        self.assertEqual(flow.Wizard.may_answer(cfg), "nobody")


class Recovery(Machine):
    def test_pip_that_failed_after_the_venv_exists_still_gets_its_fix(self):
        # Before: the row read "Another requirement: not ready", with no command, and pip never ran again.
        w = self.machine(venv=True, vendor=True, probe_unloadable=True)
        fake_venv(self)
        s = self.system(w, max_keys=20)
        rows = checks.mac_checks(s)
        row = next(r for r in rows if r.key == "other")
        self.assertIsNotNone(row.fix)
        self.assertEqual(row.fix.key, "venv")
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "mac"
        wiz.step_ready()
        self.assertTrue(any(c[0].endswith("bin/pip") for c in self.commands(s)))
        self.assertFalse(w.probe_unloadable)

    def test_tests_made_stale_by_a_macos_update_run_again_instead_of_saying_already_done(self):
        # Before: all four markers existed, so pair_mac said "already done", ran nothing and ended "All set".
        w = self.machine()
        self.assertEqual(self.run_wizard(self.system(w)), 0)
        w.stale = True
        again = self.system(w)
        self.assertEqual(self.run_wizard(again), 0, self.text(again)[-700:])
        ran = [c[1] for c in self.commands(again) if c[0].endswith("run.sh")]
        self.assertEqual(ran, ["preflight", "stage-a", "stage-b", "pair"])
        self.assertIn("macOS has changed since", " ".join(self.text(again).split()))
        self.assertFalse(w.stale)

    def test_current_tests_still_say_already_done_and_run_nothing(self):
        w = self.machine()
        self.assertEqual(self.run_wizard(self.system(w)), 0)
        again = self.system(w)
        self.assertEqual(self.run_wizard(again), 0)
        self.assertEqual([e for e in again.log if e[0] == "tty"], [])
        self.assertIn("already done", self.text(again))

    def ctrl_d(self, name, mac):
        def eof(*_):
            raise EOFError
        w = self.machine(mac=mac, venv=True, vendor=True)
        if mac:
            fake_venv(self)
        s = self.system(w)
        setattr(s, name, eof)
        self.assertEqual(self.run_wizard(s), 1)
        self.assertIn("Stopped. Nothing is half done.", self.text(s))
        self.assertNotIn("5550143", self.text(s))

    def test_ctrl_d_at_the_number_is_a_quit_not_a_traceback(self):
        self.ctrl_d("secret", mac=False)

    def test_ctrl_d_at_the_i_understand_prompt_is_a_quit_not_a_traceback(self):
        self.ctrl_d("line", mac=True)

    def test_a_config_that_cannot_be_written_stops_with_one_plain_sentence(self):
        w = self.machine(mac=False)
        s = self.system(w)
        with mock.patch.object(policy, "write_config", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.run_wizard(s), 1)
        text = self.text(s)
        self.assertIn("No space left on device", text)
        self.assertIn("sparephone setup", text)
        self.assertNotIn("12025550143", text)

    def test_ctrl_c_in_the_middle_of_a_fix_does_not_say_nothing_is_half_done(self):
        w = self.machine(venv=False)
        s = self.system(w)
        real = s.run

        def run(argv, cwd=None, timeout=120):
            if "venv" in argv:
                raise KeyboardInterrupt
            return real(argv, cwd, timeout)
        s.run = run
        self.assertEqual(self.run_wizard(s), 1)
        text = " ".join(self.text(s).split())
        self.assertIn("may have finished only part of its work", text)
        self.assertNotIn("Nothing is half done", text)


class Pairing(Machine):
    def test_a_device_that_was_only_seen_is_not_a_paired_phone(self):
        # Before: `bluetoothctl devices` lists discovered devices too, so pairing was skipped (0 attempts).
        w = self.machine(mac=False, discovered=True)
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-700:])
        self.assertIn(("pair",), s.log)
        asked = [f for f in s.seen_device_filters]
        self.assertTrue(asked and all(f == ("Paired",) for f in asked), asked)

    def test_the_doctor_does_not_count_a_seen_device_either(self):
        w = self.machine(mac=False, discovered=True)
        s = self.system(w)
        cli.doctor(s, PLAIN)
        self.assertIn("Phone paired", self.text(s))
        self.assertTrue(all(f == ("Paired",) for f in s.seen_device_filters))
        self.assertNotIn("Phone paired, named sparephone  ok", " ".join(self.text(s).split()))


class Honest(Machine):
    def test_details_hide_addresses_and_phone_numbers(self):
        wiz = flow.Wizard(self.system(self.machine()), PLAIN)
        s = wiz.sys
        wiz.details("link to 02:02:02:02:02:02 failed\ncalled +12025550143 then 202-555-0143\nin " + str(Path.home()) + "/x")
        text = self.text(s)
        for bit in ("02:02:02", "12025550143", "555-0143", str(Path.home())):
            self.assertNotIn(bit, text)
        self.assertIn("[hidden]", text)
        self.assertIn("link to", text)

    def test_one_missing_thing_reads_in_the_singular(self):
        w = self.machine(mac=False, power=False)
        s = self.system(w, max_keys=6)
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "linux"
        try:
            wiz.step_ready()
        except flow.Quit:
            pass
        text = self.text(s)
        self.assertIn("1 thing is missing. I can fix it.", text)
        self.assertNotIn("I can fix all of them", text)

    def test_the_doctor_names_the_folder_its_commands_run_in(self):
        w = self.machine(venv=False)
        s = self.system(w)
        cli.doctor(s, PLAIN)
        text = self.text(s)
        self.assertIn("in mac/bumble-probe", text)
        self.assertIn("$TMP is a new empty folder", text)

    def test_the_adapter_tests_screen_shows_the_exact_command_line(self):
        w = self.machine()
        s = self.system(w)
        self.run_wizard(s)
        text = " ".join(self.text(s).replace("\\\n", "").split())
        self.assertIn("mac/bumble-probe/run.sh <test> " + flow.DANGER_FLAG, text)

    def no_part_of_the_number(self, mac):
        # The old check looked for whole forms only; the last four digits and the local part slipped through a mutant.
        w = self.machine(mac=mac)
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 0)
        blob = self.text(s) + repr(s.log)
        for part in ("0143", "5550143", "555-0143", "555 0143", "(202)", "202555"):
            self.assertNotIn(part, blob)
        for p in list(self.home.rglob("*")) + list((self.tmp / "state").rglob("*")):
            if p.is_file() and not p.is_symlink() and p.name != "config.toml":
                self.assertNotIn("5550143", p.read_text(errors="replace"), p)

    def test_no_part_of_the_number_reaches_any_screen_or_log_line_on_the_mac(self):
        self.no_part_of_the_number(True)

    def test_no_part_of_the_number_reaches_any_screen_or_log_line_on_linux(self):
        self.no_part_of_the_number(False)


class LinuxFixes(Machine):
    """C1 to C7: the Linux part of the wizard. Fakes only: no fix ever runs for real."""

    def rows(self, w, full=False, system=None):
        return {r.key: r for r in checks.linux_checks(system or self.system(w), self.home, full=full)}

    def fix_run(self, w, fixes, keys=None, system=None, quit_ok=False):
        s = system or self.system(w)
        s.key_script = keys or []
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "linux"
        try:
            wiz.fix_screen(fixes)
        except flow.Quit:
            if not quit_ok:
                raise
        return s

    def restarts(self, s):
        return [c for c in self.commands(s) if c[:3] == ("systemctl", "--user", "restart")]

    # ----- C1 audio watch -----
    def test_a_missing_audio_watch_is_a_failing_row_with_the_install_script_as_its_fix(self):
        rows = self.rows(self.machine(mac=False, audio_watch=False))
        self.assertEqual(rows["audio_watch"].state, "bad")
        cmd = rows["audio_watch"].fix.cmds[0]
        where = self.home / E.DIR / "bin" if E.PRESENT else self.root / "bin"      # the earlier checkout, else this one
        self.assertEqual(cmd.argv, (str(where / "install-audio-watch"),))

    def test_the_doctor_reads_status_audio_watch_installed(self):
        w = self.machine(mac=False)                                  # the unit is there; status says it is not
        s = self.system(w)
        real = s.service_state
        s.service_state = lambda: dict(real(), audio_watch={"installed": False, "problem": None})
        self.assertEqual(self.rows(w, True, s)["audio_watch"].state, "bad")
        s.service_state = lambda: dict(real(), audio_watch={"installed": True, "problem": None})
        w.audio_watch = False                                        # and the reverse: status wins when the service runs
        self.assertEqual(self.rows(w, True, s)["audio_watch"].state, "ok")

    def test_the_install_script_failing_shows_its_own_message(self):
        w = self.machine(mac=False, audio_watch=False, install_watch_rc=2,
                         install_watch_out="install-audio-watch: no live checkout at the expected place\n")
        rows = self.rows(w)
        s = self.fix_run(w, [rows["audio_watch"].fix], ["y", "r"])
        text = " ".join(self.text(s).split())
        self.assertIn("exit code 2", text)
        self.assertIn("It said: install-audio-watch: no live checkout at the expected place", text)
        self.assertFalse(w.audio_watch)

    # ----- C2 enable -----
    def test_the_service_fix_installs_a_copy_of_the_unit_and_says_what_background_means(self):
        w = self.machine(mac=False, service_unit=False)
        fix = self.rows(w)["service"].fix
        self.assertEqual(fix.cmds[0].argv, (str(self.root / "bin" / "install-service"),))     # a copy that names this folder
        s = self.fix_run(w, [fix], ["s", "q"], quit_ok=True)
        self.assertIn("runs while you are logged in", " ".join(self.text(s).split()))

    def test_a_new_install_runs_the_installer(self):
        w = self.machine(mac=False, service_unit=False)
        self.assertEqual(self.rows(w)["service"].state, "bad")
        w = self.machine(mac=False, service_unit=False, new_unit=True)
        self.assertEqual(self.rows(w)["service"].state, "ok")
        w = self.machine(mac=False, service_unit=False, new_unit=True, new_unit_enabled=False)
        self.assertEqual(self.rows(w)["service"].state, "bad")

    @E.needs_earlier
    def test_the_earlier_family_enables_by_path_and_both_families_are_refused(self):
        w = self.machine(mac=False, new_unit=True)                    # both families
        rows = self.rows(w)
        self.assertEqual(rows["service"].state, "bad")
        self.assertIn("sparephone migrate", rows["service"].note)
        old = self.rows(self.machine(mac=False))                      # the old family: a migrate row, nothing broken
        self.assertEqual(old["names"].state, "ok")
        self.assertIn("migrate", old["names"].fix.cmds[0].argv)

    @E.needs_earlier
    def test_a_linked_but_not_enabled_unit_is_not_installed(self):
        rows = self.rows(self.machine(mac=False, service_enabled=False))
        self.assertEqual(rows["service"].state, "bad")
        self.assertEqual(rows["service"].fix.cmds[0].argv[:3], ("systemctl", "--user", "enable"))

    def test_the_start_is_kept_and_the_login_line_is_shown_there_too(self):
        w = self.machine(mac=False, service_up=False)
        s = self.system(w)
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "linux"
        s.service_polls_before_up = 1
        wiz.start_service()
        self.assertIn(("run", ("systemctl", "--user", "start", E.START_NAME)), s.log)
        self.assertIn("runs while you are logged in", " ".join(self.text(s).split()))

    # ----- C3 routing restart -----
    def test_the_routing_fix_screen_warns_that_all_sound_stops(self):
        w = self.machine(mac=False)
        s = self.fix_run(w, [checks.linux_routing_fix(self.system(w), self.home)], ["s", "q"], quit_ok=True)
        self.assertIn("all sound on this computer stops for a moment", " ".join(self.text(s).split()))

    def test_the_routing_fix_is_refused_while_a_call_or_other_calls_exist(self):
        for what, setup, clear in (("call", {"call_up": True}, lambda w: setattr(w, "call_up", False)),
                                   ("other", {"other_calls": [{"state": "waiting"}]}, lambda w: setattr(w, "other_calls", []))):
            with self.subTest(what):
                w = self.machine(mac=False, **setup)
                s = self.system(w)
                seen = []

                def call_over():
                    seen.append(len(self.restarts(s)))             # restarts done while the call was still up
                    clear(w)
                s.hooks[2] = call_over                              # the call is over by the second key
                self.fix_run(w, [checks.linux_routing_fix(s, self.home)], ["y", "r"], s)
                self.assertIn("not now", " ".join(self.text(s).split()))
                self.assertEqual(seen, [0], "nothing was restarted while the call was up")
                self.assertEqual(len(self.restarts(s)), 1, "and it ran once the call was over")

    def test_the_routing_refusal_does_not_restart_anything_when_the_person_quits(self):
        w = self.machine(mac=False, call_up=True)
        s = self.system(w)
        with self.assertRaises(flow.Quit):
            self.fix_run(w, [checks.linux_routing_fix(s, self.home)], ["y", "q"], s)
        self.assertEqual(self.restarts(s), [])
        self.assertEqual([c for c in self.commands(s) if c[0].endswith("install-routing")], [])

    def test_the_preflight_is_retried_for_about_20_seconds_after_the_restart(self):
        w = self.machine(mac=False, preflight_fails=3)
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-600:])
        sleeps = [e[1] for e in s.log if e[0] == "sleep"]
        self.assertEqual(len(sleeps), 3)
        self.assertNotIn("The call routing is not ready", self.text(s))

    def test_a_preflight_that_never_passes_shows_the_error_after_about_20_seconds(self):
        w = self.machine(mac=False, preflight_fails=999)
        s = self.system(w, max_keys=40)
        self.assertNotEqual(self.run_wizard(s), 0)
        waited = sum(e[1] for e in s.log if e[0] == "sleep")
        self.assertTrue(20 <= waited <= 22, waited)
        self.assertIn("The call routing is not ready", self.text(s))
        self.assertEqual(s.call_count, 0)

    # ----- C4 phone link -----
    def test_the_doctor_row_for_the_phone_link(self):
        for what, change, state in (("both", {}, "ok"), ("no telephony", {"telephony": False}, "bad"),
                                    ("no card", {"card": False}, "bad"), ("service down", {"service_up": False}, "skip")):
            with self.subTest(what):
                row = self.rows(self.machine(mac=False, **change), True)["phone_link"]
                self.assertEqual(row.state, state)
                if state == "bad":
                    self.assertEqual(row.note, "the phone is not connected or has no audio card")

    # ----- C5 PipeWire telephony -----
    def test_a_pipewire_without_the_telephony_service_is_too_old_for_calls(self):
        s = self.system(self.machine(mac=False, pw_telephony=False))
        row = self.rows(None, True, s)["telephony"]
        self.assertEqual(row.state, "bad")
        self.assertIn("this PipeWire is too old for calls", row.note)
        self.assertIn("tested with PipeWire 1.6.9 and WirePlumber 0.5.18", row.label)
        busctl = [c for c in self.commands(s) if c[0] == "busctl"]
        self.assertEqual(len(busctl), 1)
        self.assertIn("--user", busctl[0])
        self.assertIn("org.pipewire.Telephony", busctl[0])

    def test_the_telephony_service_is_owned_with_no_phone_so_a_missing_one_is_a_real_failure_before_pairing_too(self):
        self.assertEqual(self.rows(self.machine(mac=False), True)["telephony"].state, "ok")
        row = self.rows(self.machine(mac=False, pw_telephony=False))["telephony"]
        self.assertEqual(row.state, "bad")
        self.assertIn("this PipeWire is too old for calls, or WirePlumber's Bluetooth monitor is not running", row.note)

    # ----- C6 who paired -----
    def test_the_person_is_asked_to_confirm_the_device_by_name_never_by_address(self):
        w = self.machine(mac=False)
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 0)
        self.assertEqual(s.device_asked, ["Test iPhone"])
        text = self.text(s)
        self.assertIn("Test iPhone", text)
        self.assertIn("Is that your iPhone?", text)

    def test_a_device_that_is_not_theirs_is_not_trusted(self):
        w = self.machine(mac=False)
        s = self.system(w)
        s.key_script = ["enter", "enter", "enter", "y", "n", "q"]
        self.run_wizard(s)
        self.assertIn("That device is not your iPhone", self.text(s))
        self.assertFalse(w.paired)

    def test_the_audio_watch_row_says_where_the_timer_runs_from(self):
        s = self.system(self.machine(mac=False))
        row = self.rows(None, True, s)["audio_watch"]
        self.assertEqual(row.state, "ok")
        self.assertIn(E.LIVE, row.note)
        self.assertIn("--where", [a for c in self.commands(s) for a in c])

    def test_the_enable_screen_says_the_unit_is_a_copy_that_names_this_folder(self):
        text = " ".join(" ".join(checks.SERVICE_NOTES).split())
        self.assertIn("The unit is a copy that names this folder, so if you move the folder, run setup again.", text)

    # ----- C7 place -----
    @E.needs_earlier
    def test_a_unit_that_runs_from_another_checkout_is_information_not_a_failure(self):
        # bin/deploy-live installs a copy of the unit that runs from the deployed checkout
        for link in ("missing", "elsewhere"):
            with self.subTest(link):
                w = self.machine(mac=False, unit_text=f"ExecStart=%h/{E.LIVE}/bin/{E.DAEMON_EXE}\n")
                (self.home / E.DIR).unlink()
                if link == "elsewhere":
                    (self.home / E.DIR).mkdir()
                row = self.rows(w)["place"]
                self.assertEqual((row.state, row.label), ("ok", f"The service runs from ~/{E.LIVE}"))
                self.assertIn("is not the one the service runs from", row.note)
                self.assertIsNone(row.fix)
                (self.home / E.DIR).rmdir() if link == "elsewhere" else None
                (self.home / E.DIR).symlink_to(self.root)

    @E.needs_earlier
    def test_the_folder_the_unit_runs_from_compares_equal_through_symlinks_and_percent_h(self):
        # Seen on the Linux box: run from the deployed checkout, the doctor printed "This folder (it)
        # is not the one the service runs from." right under "The service runs from it".
        live = self.home / E.LIVE
        for shape, unit_dir in (("%h in the unit, this folder is a link to the real one", f"%h/{E.LIVE}"),
                                ("absolute path in the unit", f"{self.home}/{E.LIVE}")):
            with self.subTest(shape):
                live.symlink_to(self.root)
                try:
                    w = self.machine(mac=False, unit_text=f"ExecStart={unit_dir}/bin/{E.DAEMON_EXE}\n")
                    (self.home / E.DIR).unlink()
                    w.root = live                                   # started from the deployed checkout
                    row = self.rows(w)["place"]
                    self.assertEqual((row.state, row.label), ("ok", f"The service runs from ~/{E.LIVE}"))
                    self.assertNotIn("not the one the service runs from", row.note)
                    self.assertIsNone(row.fix)
                finally:
                    live.unlink()
                    (self.home / E.DIR).symlink_to(self.root)
        # started from the real folder while the unit names the link
        live.symlink_to(self.root)
        try:
            w = self.machine(mac=False, unit_text=f"ExecStart=%h/{E.LIVE}/bin/{E.DAEMON_EXE}\n")
            (self.home / E.DIR).unlink()
            row = self.rows(w)["place"]
            self.assertNotIn("not the one the service runs from", row.note)
        finally:
            live.unlink()
            (self.home / E.DIR).symlink_to(self.root)
        self.assertTrue(checks.same_folder(self.root, self.root / "." / "bin" / ".."))
        self.assertFalse(checks.same_folder(self.root, self.home))

    @E.needs_earlier
    def test_the_real_shape_of_systemctl_cat_is_parsed(self):
        home = str(self.home)
        deployed = (f"# {home}/.config/systemd/user/{E.SERVICE}\n[Unit]\nDescription={E.DIR}\n\n[Service]\n"
                    f"Type=simple\nExecStart=%h/{E.LIVE}/bin/{E.DAEMON_EXE}\n"
                    f"ExecStopPost=%h/{E.LIVE}/bin/{E.GUARD_EXE}\nRestart=on-failure\n")
        stock = deployed.replace(E.LIVE, E.DIR)
        self.assertEqual(checks.unit_checkout(deployed, self.home), f"~/{E.LIVE}")
        self.assertEqual(checks.unit_checkout(stock, self.home), f"~/{E.DIR}")
        self.assertIsNone(checks.unit_checkout("# only a comment\nExecStartPre=/bin/true\n", self.home))
        w = self.machine(mac=False, unit_text=stock)                  # the repo's own unit: nothing to report
        self.assertEqual(self.rows(w)["place"].label, f"This folder is at ~/{E.DIR}")

    @E.needs_earlier
    def test_a_stock_unit_with_something_else_at_the_place_is_still_a_fault(self):
        w = self.machine(mac=False)
        (self.home / E.DIR).unlink()
        (self.home / E.DIR).mkdir()
        self.assertEqual(self.rows(w)["place"].state, "bad")


if __name__ == "__main__":
    unittest.main()
