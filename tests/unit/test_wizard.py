"""The setup wizard: the whole flow on both routes with a fake System, the checks, the rendering and the entry point.

No hardware, no network, no service, no terminal. Files go to a temp folder; the numbers are fictional (555-01xx).
Run: /opt/homebrew/bin/python3 -B -m unittest tests.unit.test_wizard
Snapshots: UPDATE_SNAPSHOTS=1 rewrites tests/unit/fixtures/wizard/*.txt (read the diff before committing it).
"""
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

import earlier_names as E  # noqa: E402
import wizard_fake as F  # noqa: E402
from sparephone import cli, paths, policy  # noqa: E402
from sparephone.wizard import checks, firmware, flow, ui  # noqa: E402
from sparephone.wizard.system import CallResult, Host  # noqa: E402

PLAIN = ui.Style(False, True, 70)
SNAP = HERE / "fixtures" / "wizard"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Machine(unittest.TestCase):
    """A temp root, home and state folders, the env the service itself reads, and pins that match the fake bytes."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home, self.root = self.tmp / "home", self.tmp / "home" / "src"
        self.home.mkdir()
        self.root.mkdir()
        env = {"HOME": str(self.home), "SPAREPHONE_CONFIG": str(self.home / "config" / "config.toml"),
               "SPAREPHONE_STATE": str(self.tmp / "state"), "SPAREPHONE_BUMBLE_STATE": str(self.home / "bstate")}
        p1 = mock.patch.dict(os.environ, env)
        p2 = mock.patch.dict(firmware.PINS, {n: hashlib.sha256(b).hexdigest() for n, b in F.FW_BYTES.items()})
        p1.start(), p2.start()
        self.addCleanup(p1.stop), self.addCleanup(p2.stop)

    def machine(self, mac=True, **world):
        w = F.World(self.root, self.home, mac=mac)
        for k, v in world.items():
            setattr(w, k, v)
        if not mac and E.PRESENT and not (self.home / E.DIR).exists():     # a Linux box set up this far under the earlier name
            (self.home / E.DIR).symlink_to(self.root)
        return w

    def remove_earlier_link(self):
        link = self.home / E.DIR
        if link.is_symlink():
            link.unlink()

    def system(self, world, **kw):
        return F.FakeSystem(world, self.tmp, **kw)

    def run_wizard(self, system, style=PLAIN, only=None):
        return flow.Wizard(system, style).run(only=only)

    def text(self, system):
        return "\n".join("\n".join(s) for s in system.screens)

    def commands(self, system):
        return [e[1] for e in system.log if e[0] in ("run", "tty")]

    @property
    def config(self):
        return Path(os.environ["SPAREPHONE_CONFIG"])


def s_progress(test):
    return flow.Progress().get("test_call")


class MacFlow(Machine):
    def test_clean_mac_goes_from_nothing_to_a_first_call(self):
        w = self.machine(venv=False)
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-1500:])
        text = self.text(s)
        for step in ("Welcome", "Route", "Get ready: checks", "Get ready: fix", "Get ready: firmware",
                     "Pair the phone", "Owner", "Limits", "Test call", "Done"):
            self.assertIn(step, text)
        cmds = self.commands(s)
        self.assertIn(("python3.13", "-m", "venv", ".venv"), cmds)
        self.assertTrue(any(c[:3] == ("git", "clone", checks.BUMBLE_URL) for c in cmds))
        self.assertTrue(any(c[:3] == ("git", "-C", c[2]) and c[3:] == ("checkout", checks.BUMBLE_TAG) for c in cmds))
        stages = [c[1] for c in cmds if c[0].endswith("run.sh")]
        self.assertEqual(stages, ["preflight", "stage-a", "stage-b", "pair"])
        for c in cmds:                                   # the danger flag goes only to the stages that open USB
            if c[0].endswith("run.sh"):
                self.assertEqual(flow.DANGER_FLAG in c, c[1] != "preflight")
        for name in firmware.PINS:
            self.assertEqual(firmware.sha256(self.home / "bstate" / "firmware" / name), firmware.PINS[name])
        cfg = json.loads((self.home / "bstate" / "config.json").read_text())
        self.assertEqual(cfg["expected_sha256"], firmware.PINS)
        self.assertEqual(oct(self.config.stat().st_mode & 0o777), "0o600")
        loaded = policy.load_config()
        self.assertTrue(loaded.loaded and loaded.inbound_answer == "allowlist")
        self.assertEqual((loaded.calls_per_hour, loaded.sms_per_hour), (4, 10))
        self.assertEqual(s.call_count, 1)
        self.assertIn("Attended only", self.text(s))

    def test_second_run_says_everything_is_done_and_does_nothing(self):
        w = self.machine(venv=False)
        self.assertEqual(self.run_wizard(self.system(w)), 0)
        again = self.system(w)
        self.assertEqual(self.run_wizard(again), 0)
        text = self.text(again)
        self.assertGreaterEqual(text.count("already done"), 4)
        self.assertIn("Everything is in place", text)
        self.assertEqual([e for e in again.log if e[0] in ("tty", "download", "pair")], [])
        self.assertEqual(again.call_count, 0)
        fixes = [c for c in self.commands(again) if c[0] in ("python3.13", "git", "brew", "sudo")]
        self.assertEqual(fixes, [])

    def test_quitting_at_every_screen_then_running_again_finishes_without_repeating_work(self):
        for mac in (True, False):
            self.quit_everywhere(mac)

    def quit_everywhere(self, mac):
        def fresh():
            for d in (self.home, self.tmp / "state"):
                shutil.rmtree(d, ignore_errors=True)
            self.home.mkdir()
            self.root.mkdir()
            if mac:
                return self.machine(venv=False)
            w = self.machine(mac=False, power=False, service_unit=False)
            w.installed = {k: False for k in w.installed}
            self.remove_earlier_link()
            return w
        probe = self.system(fresh())
        self.assertEqual(self.run_wizard(probe), 0)
        total = probe.keys_used
        self.assertGreater(total, 10)
        for n in range(1, total + 1):
            with self.subTest(mac=mac, quit_at_key=n):
                w = fresh()
                first = self.system(w, quit_at=n)
                self.assertEqual(self.run_wizard(first), 1)
                self.assertIn("carry on where you left off", " ".join(self.text(first).split()))
                placed = 1 if s_progress(self) is None else 0     # a call that was placed is never placed again
                second = self.system(w)
                self.assertEqual(self.run_wizard(second), 0, self.text(second)[-800:])
                both = first.log + second.log
                self.assertEqual(second.call_count, placed)
                self.assertTrue(policy.load_config().loaded)
                if mac:
                    for stage in ("preflight", "stage-a", "stage-b", "pair"):
                        self.assertEqual(sum(1 for e in both if e[0] == "tty" and e[1][0].endswith("run.sh") and e[1][1] == stage), 1, stage)
                    self.assertEqual(sum(1 for e in both if e[0] == "download"), 2)
                else:
                    self.assertEqual(w.pairings, 1, "an attempt the person quit before confirming does not count")
                    self.assertLessEqual(sum(1 for e in both if e[0] == "run" and e[1][0].endswith("install-routing")), 1)
                    self.assertLessEqual(sum(1 for e in both if e[0] == "tty" and e[1][0] == "sudo"), 1)

    def test_the_number_is_never_in_any_screen_argument_or_file_but_the_config(self):
        number = "+12025550143"
        w = self.machine(venv=False)
        s = self.system(w, number=number)
        s.secrets = ["+12025", "+12025", "+12025550143", "+12025550199", number, number]     # too short; mismatch; good
        self.assertEqual(self.run_wizard(s), 0)
        self.assertEqual(s.secrets, [], "all three attempts were read, so the retry screens ran")
        self.assertIn("The two entries differ.", self.text(s))
        self.assertIn("A number has 7 to 15 digits.", self.text(s))
        digits = ("12025550143", "2025550143", "202-555-0143", "+12025", "12025550199")
        blob = self.text(s) + repr(s.log)
        for d in digits:
            self.assertNotIn(d, blob)
        found = []
        for p in self.tmp.rglob("*"):
            if p.is_file() and not p.is_symlink():
                data = p.read_text(errors="replace")
                if any(d in data for d in digits):
                    found.append(p.name)
        self.assertEqual(found, ["config.toml"])                       # the scan can see it, and sees it only there

    def test_firmware_checksum_mismatch_deletes_the_file_and_stops(self):
        w = self.machine(venv=True, vendor=True)
        (self.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True)
        (self.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")
        s = self.system(w)
        s.downloads["rtl8761bu_config.bin"] = b"tampered"
        self.assertEqual(self.run_wizard(s), 1)
        text = self.text(s)
        self.assertIn("did not match its checksum", text)
        self.assertIn("I deleted it and stopped", text)
        fw = self.home / "bstate" / "firmware"
        self.assertEqual(sorted(p.name for p in fw.iterdir()), ["rtl8761bu_fw.bin"])    # the good one stays, the bad is gone
        self.assertFalse((self.home / "bstate" / "config.json").exists(), "no expected hashes before both matched")
        self.assertEqual([e for e in s.log if e[0] == "tty"], [], "nothing opened the adapter")

    def test_firmware_download_failure_stops_with_one_thing_to_do(self):
        w = self.machine(venv=True, vendor=True)
        (self.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True)
        (self.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")
        s = self.system(w)
        s.downloads.clear()
        self.assertEqual(self.run_wizard(s), 1)
        self.assertIn("could not be downloaded", self.text(s))

    def test_a_checksum_the_person_set_that_differs_is_left_alone(self):
        w = self.machine(venv=True, vendor=True)
        (self.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True)
        (self.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")
        (self.home / "bstate").mkdir()
        mine = {"expected_sha256": {"rtl8761bu_fw.bin": "a" * 64}}
        (self.home / "bstate" / "config.json").write_text(json.dumps(mine))
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 1)
        self.assertIn("already set to another checksum", self.text(s))
        self.assertEqual(json.loads((self.home / "bstate" / "config.json").read_text()), mine)
        self.assertEqual([e for e in s.log if e[0] == "download"], [])

    def test_adapter_missing_is_one_sentence_one_thing_to_do_then_continues_when_plugged_in(self):
        w = self.machine(venv=True, vendor=True, adapter=False)
        (self.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True)
        (self.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")
        s = self.system(w)
        s.hooks = {6: lambda: setattr(w, "adapter", True)}
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-800:])
        text = self.text(s)
        self.assertIn("The USB adapter was not found", text)
        self.assertIn("Plug the adapter into a USB port on this Mac", text)
        self.assertNotIn("Traceback", text)

    def test_the_wrong_usb_port_is_explained_before_the_call(self):
        w = self.machine()
        self.assertEqual(self.run_wizard(self.system(w)), 0)
        w.port_ok = False
        again = self.system(w)
        again.hooks = {1: lambda: setattr(w, "port_ok", True)}            # the person moves the adapter, then presses r
        self.assertEqual(self.run_wizard(again, only="test"), 0, self.text(again)[-600:])
        self.assertIn("The USB adapter is in a different port", self.text(again))
        self.assertIn("Move the adapter back to the port it was in before", self.text(again))

    def test_an_adapter_test_that_fails_is_not_skipped_and_can_be_retried(self):
        w = self.machine(venv=True, vendor=True)
        (self.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True)
        (self.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")
        s = self.system(w)
        s.stage_fail = {"stage-b": 1}
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-600:])
        self.assertIn("The stage-b step did not pass", self.text(s))
        self.assertIn("unplug the adapter", self.text(s))
        runs = [e[1][1] for e in s.log if e[0] == "tty" and e[1][0].endswith("run.sh")]
        self.assertEqual(runs, ["preflight", "stage-a", "stage-b", "stage-b", "pair"])

    def test_show_only_runs_nothing(self):
        w = self.machine(venv=False)
        s = self.system(w)
        s.key_script = ["enter", "enter", "enter", "s", "q"]
        self.assertEqual(self.run_wizard(s), 1)
        self.assertIn("Run them yourself", self.text(s))
        self.assertFalse(any(c[0] == "python3.13" and "venv" in c for c in self.commands(s)))

    def test_a_fix_that_fails_stops_with_its_exit_code_and_the_command_to_run_by_hand(self):
        w = self.machine(venv=False)
        s = self.system(w)
        real = s.run

        def run(argv, cwd=None, timeout=120):
            if argv[0] == "python3.13" and "venv" in argv:
                return F.Result(1, "boom")
            return real(argv, cwd, timeout)
        s.run = run
        s.key_script = ["enter", "enter", "enter", "y", "q"]
        self.assertEqual(self.run_wizard(s), 1)
        text = self.text(s)
        self.assertIn("did not finish", text)
        self.assertIn("exit code 1", text)
        self.assertIn("$ python3.13 -m venv .venv", text)

    def test_the_mac_service_is_started_by_the_person_in_a_second_window(self):
        w = self.machine()
        w.service_up = False
        s = self.system(w)
        s.service_polls_before_up = 3
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-600:])
        text = self.text(s)
        self.assertIn("Open a second window", " ".join(text.split()))
        self.assertIn("bin/mac-phone start --i-understand-this-can-crash-the-mac", " ".join(text.replace("\\\n", " ").split()))
        self.assertEqual([c for c in self.commands(s) if c[-1:] == ("start",) or "start" in c[:3]], [])


class LinuxFlow(Machine):
    def broken(self):
        w = self.machine(mac=False, power=False, service_unit=False, audio_watch=False)
        w.installed = {k: False for k in w.installed}
        self.remove_earlier_link()
        return w

    def test_clean_linux_goes_from_nothing_to_a_first_call(self):
        w = self.broken()
        s = self.system(w)
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-1500:])
        cmds = self.commands(s)
        self.assertTrue(any(c[:4] == ("sudo", "pacman", "-S", "--needed") for c in cmds))
        self.assertIn(("bluetoothctl", "power", "on"), cmds)
        self.assertTrue(any(c[0].endswith("install-service") for c in cmds))      # a copy naming this checkout, not a link
        self.assertEqual([c for c in cmds if c[0].endswith("install-audio-watch")][0][1:], ())
        self.assertTrue(any(c[0].endswith("install-routing") for c in cmds))
        self.assertTrue(any(c[:3] == ("systemctl", "--user", "restart") for c in cmds))
        self.assertEqual(sum(1 for e in s.log if e[0] == "pair"), 1)
        self.assertEqual(policy.load_config().inbound_answer, "off")
        self.assertIn("Code on the iPhone:  123456", self.text(s))
        self.assertEqual(s.call_count, 1)

    def test_elevated_commands_are_shown_before_anything_runs(self):
        w = self.broken()
        s = self.system(w)
        s.key_script = ["enter", "enter", "enter", "q"]                    # see the fixes, then quit instead of running
        self.assertEqual(self.run_wizard(s), 1)
        shown = [sc for sc in s.screens if "$ sudo pacman" in "\n".join(sc)]
        self.assertTrue(shown)
        self.assertIn("ask for your password", "\n".join(shown[0]))
        self.assertEqual([e for e in s.log if e[0] == "tty"], [], "nothing ran before the person said yes")

    def test_each_failing_check_names_its_real_fix(self):
        cases = [
            ("core", {"installed": {"core": False, "bindings": True, "obex": True, "tools": True}}, ("sudo", "pacman")),
            ("bindings", {"installed": {"core": True, "bindings": False, "obex": True, "tools": True}}, ("python-dbus",)),
            ("obex", {"installed": {"core": True, "bindings": True, "obex": False, "tools": True}}, ("bluez-obex",)),
            ("power", {"power": False}, ("bluetoothctl", "power", "on")),
            ("service", {"service_unit": False}, ("install-service",)),
        ]
        for key, change, expect in cases:
            with self.subTest(key):
                w = self.machine(mac=False)
                for k, v in change.items():
                    setattr(w, k, v)
                rows = {r.key: r for r in checks.linux_checks(self.system(w), self.home)}
                self.assertEqual(rows[key].state, "bad")
                self.assertTrue(rows[key].fix, "a failing row needs a real fix")
                flat = [a for c in rows[key].fix.cmds for a in c.argv]
                for e in expect:
                    self.assertTrue(e in flat or any(a.endswith("/" + e) for a in flat), (e, flat))
                self.assertTrue(all(r.state != "bad" for k, r in rows.items() if k != key and k != "tools"
                                    or (k == "tools" and key != "core")), {k: r.state for k, r in rows.items()})

    @E.needs_earlier
    def test_folder_not_at_the_expected_place_and_an_old_python_have_one_thing_to_do(self):
        w = self.machine(mac=False)
        (self.home / E.DIR).unlink()
        rows = {r.key: r for r in checks.linux_checks(self.system(w), self.home, python_ok=False)}
        self.assertEqual(rows["python"].state, "bad")
        self.assertIsNone(rows["python"].fix)
        self.assertIn("3.11", rows["python"].note)
        self.assertEqual(rows["place"].fix.cmds[0].argv[:2], ("ln", "-s"))
        (self.home / E.DIR).mkdir()
        rows = {r.key: r for r in checks.linux_checks(self.system(w), self.home)}
        self.assertIsNone(rows["place"].fix)
        self.assertIn(f"Something else is at ~/{E.DIR}", rows["place"].note)

    def test_another_distribution_gets_the_package_names_not_a_command(self):
        w = self.machine(mac=False)
        w.installed["core"] = False
        s = self.system(w)
        s.host_value = Host("linux", "x86_64", pacman=False)
        rows = {r.key: r for r in checks.linux_checks(s, self.home)}
        self.assertEqual(rows["core"].state, "bad")
        self.assertIsNone(rows["core"].fix)
        self.assertIn("bluez-utils", rows["core"].note)

    def test_busctl_missing_has_no_package_to_name(self):
        w = self.machine(mac=False)
        w.missing = {"busctl"}
        rows = {r.key: r for r in checks.linux_checks(self.system(w), self.home)}
        self.assertEqual(rows["tools"].state, "bad")
        self.assertIn("systemd", rows["tools"].note)

    def test_pairing_times_out_then_works_on_retry(self):
        w = self.machine(mac=False)
        s = self.system(w)
        s.pair_outcomes = ["timeout", "paired"]
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-800:])
        self.assertIn("Nothing asked to pair within 2 minutes", self.text(s))
        self.assertEqual(sum(1 for e in s.log if e[0] == "pair"), 2)

    def test_a_code_that_does_not_match_saves_nothing(self):
        w = self.machine(mac=False)
        s = self.system(w)
        s.key_script = ["enter", "enter", "enter", "n", "q"]
        self.run_wizard(s)
        self.assertIn("The code did not match", self.text(s))
        self.assertFalse(w.paired)

    def test_a_phone_with_another_name_is_explained(self):
        w = self.machine(mac=False, named_right=False)
        s = self.system(w)
        s.key_script = ["enter", "enter", "enter", "y", "y", "q"]
        self.run_wizard(s)
        self.assertIn("The iPhone is not named sparephone", self.text(s))

    def test_routing_that_is_not_ready_blocks_the_call(self):
        w = self.machine(mac=False)
        s = self.system(w)
        real = s.run

        def run(argv, cwd=None, timeout=120):
            if argv[:3] == ["python3", "-m", "sparephone.links"]:
                return F.Result(1, "not ready")
            return real(argv, cwd, timeout)
        s.run = run
        s.key_script = ["enter", "enter", "enter", "y", "enter"]
        s.max_keys = 30
        self.assertNotEqual(self.run_wizard(s), 0)
        self.assertIn("The call routing is not ready", self.text(s))
        self.assertEqual(s.call_count, 0)

    def test_linux_resume_after_pairing(self):
        w = self.machine(mac=False)
        self.assertEqual(self.run_wizard(self.system(w)), 0)
        again = self.system(w)
        self.assertEqual(self.run_wizard(again), 0)
        self.assertEqual([e for e in again.log if e[0] in ("pair", "tty")], [])


class OwnerAndLimits(Machine):
    def go(self, secrets, mac=False):
        w = self.machine(mac=mac)
        s = self.system(w)
        s.secrets = list(secrets)
        s.route = None
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "mac" if mac else "linux"
        return wiz, s

    def test_two_entries_that_differ_save_nothing_and_ask_again(self):
        wiz, s = self.go(["+12025550143", "+12025550144", "+12025550143", "+12025550143"])
        wiz.step_owner()
        self.assertIn("The two entries differ.", self.text(s))
        self.assertEqual(policy.load_config().owner, "+12025550143")

    def test_invalid_numbers_get_one_plain_sentence_each(self):
        cases = [("12025550143", "Start with + and the country code"), ("+1202", "A number has 7 to 15 digits"),
                 ("+911", "emergency or short number"), ("+1202555abcd", "digits only")]
        for bad, words in cases:
            with self.subTest(bad):
                wiz, s = self.go([bad, bad, "+12025550143", "+12025550143"])
                wiz.step_owner()
                self.assertIn(words, self.text(s))
                self.assertNotIn(bad, self.text(s))
                self.config.unlink()

    def test_an_existing_config_is_never_overwritten(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("owner = 1\n")
        os.chmod(self.config, 0o600)
        wiz, s = self.go([])
        with self.assertRaises(flow.Stop) as caught:
            wiz.step_owner()
        self.assertIn("I never overwrite a config file", "\n".join(caught.exception.screen.lines()))
        self.assertEqual(self.config.read_text(), "owner = 1\n")

    def test_a_config_that_appears_while_the_number_is_typed_is_not_replaced_and_is_not_a_traceback(self):
        wiz, s = self.go([])
        typed = iter(["+12025550143", "+12025550143"])

        def secret(prompt):
            value = next(typed)
            if value and prompt.strip().startswith("Again"):          # someone else creates the file meanwhile
                self.config.parent.mkdir(parents=True, exist_ok=True)
                self.config.write_text("owner = 1\n")
                os.chmod(self.config, 0o600)
            return value
        s.secret = secret
        with self.assertRaises(flow.Stop) as caught:
            wiz.step_owner()
        self.assertIn("I never overwrite a config file", "\n".join(caught.exception.screen.lines()))
        self.assertEqual(self.config.read_text(), "owner = 1\n")

    def test_limits_default_to_the_safe_values_and_can_be_changed(self):
        wiz, s = self.go(["+12025550143", "+12025550143"])
        wiz.step_owner()
        s.key_script = ["right", "down", "right", "enter"]
        wiz.step_limits()
        cfg = policy.load_config()
        self.assertEqual((cfg.calls_per_hour, cfg.sms_per_hour), (6, 20))
        self.assertEqual(cfg.owner, "+12025550143")
        self.assertIn("Always blocked, cannot be changed here", self.text(s))
        self.assertIn("Emergency numbers", self.text(s))

    def test_mac_limits_offer_only_the_answering_the_check_needs(self):
        wiz, s = self.go(["+12025550143", "+12025550143"], mac=True)
        wiz.step_owner()
        wiz.step_limits()
        self.assertEqual(policy.load_config().inbound_answer, "allowlist")
        self.assertNotIn("Answer nobody", self.text(s))


class LinuxExtras(Machine):
    """The two Linux questions after the limits: keep the laptop awake with the lid closed, and speech setup."""

    def go(self, keys=(), written=True, config=None):
        w = self.machine(mac=False)
        s = self.system(w)
        s.key_script = list(keys)
        if config is None:
            policy.write_config(self.config, "+12025550143")
        else:
            self.config.parent.mkdir(parents=True, exist_ok=True)
            self.config.write_text(config)
            os.chmod(self.config, 0o600)
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "linux"
        if written:
            wiz.progress.set("limits", True)             # this wizard wrote the limits, so the file is its own
        return wiz, s

    @property
    def voice(self):
        return self.config.with_name("voice.toml")

    # ----- keep awake -----
    def test_keep_awake_defaults_to_yes_and_writes_plugged_in(self):
        wiz, s = self.go([])                              # Enter is the default answer
        wiz.step_awake()
        self.assertIn('keep_awake = "plugged_in"', self.config.read_text())
        self.assertEqual(policy.load_config().keep_awake, "plugged_in")
        self.assertEqual(policy.load_config().owner, "+12025550143")          # the rest of the file is untouched
        text = " ".join(self.text(s).split())
        self.assertIn("never applies on battery", text)
        self.assertEqual(oct(self.config.stat().st_mode & 0o777), "0o600")

    def test_keep_awake_no_writes_off(self):
        wiz, s = self.go(["n"])
        wiz.step_awake()
        self.assertEqual(policy.load_config().keep_awake, "off")

    def test_an_existing_keep_awake_choice_is_never_overwritten(self):
        base = 'owner = "+12025550143"\nallowlist = ["owner"]\nkeep_awake = "always"\n'
        wiz, s = self.go([], config=base)
        wiz.step_awake()
        self.assertEqual(self.config.read_text(), base)
        self.assertIn("already set", self.text(s))

    def test_a_config_the_wizard_did_not_write_is_not_touched_and_the_line_is_shown(self):
        base = 'owner = "+12025550143"\nallowlist = ["owner"]\n'
        wiz, s = self.go([], written=False, config=base)
        wiz.step_awake()
        self.assertEqual(self.config.read_text(), base)
        self.assertIn('keep_awake = "plugged_in"', self.text(s))

    def test_the_awake_question_never_shows_the_number(self):
        wiz, s = self.go([])
        wiz.step_awake()
        for part in ("2025550143", "5550143"):
            self.assertNotIn(part, self.text(s))

    # ----- speech -----
    def test_speech_shows_three_commands_and_the_size_and_writes_auto(self):
        wiz, s = self.go([])
        wiz.step_speech()
        text = " ".join(self.text(s).split())
        for want in ("python3 -m venv .venv", ".venv/bin/python -m pip install faster-whisper",
                     "bin/sparephone page --fetch-speech-model", "148 MB", "base.en", "Whisper"):
            self.assertIn(want, text)
        self.assertEqual([c for c in self.commands(s) if "pip" in " ".join(c) or "venv" in " ".join(c)], [])   # prints, never runs
        self.assertIn('stt = "auto"', self.voice.read_text())
        self.assertEqual(oct(self.voice.stat().st_mode & 0o777), "0o600")

    def test_an_existing_stt_choice_is_never_overwritten(self):
        self.voice.parent.mkdir(parents=True, exist_ok=True)
        self.voice.write_text('stt = "vosk"\nvosk_model = "x"\n')
        wiz, s = self.go([])
        before = self.voice.read_text()
        wiz.step_speech()
        self.assertEqual(self.voice.read_text(), before)
        self.assertIn("already chosen", " ".join(self.text(s).split()))

    def test_a_voice_file_without_stt_gets_the_line_and_keeps_the_rest(self):
        self.voice.parent.mkdir(parents=True, exist_ok=True)
        self.voice.write_text('tts = "flite"\n# a comment\n')
        wiz, s = self.go([])
        wiz.step_speech()
        text = self.voice.read_text()
        self.assertIn('stt = "auto"', text)
        self.assertIn('tts = "flite"', text)
        self.assertIn("# a comment", text)

    def test_declining_speech_writes_nothing(self):
        wiz, s = self.go(["n"])
        wiz.step_speech()
        self.assertFalse(self.voice.exists())

    def test_a_voice_file_that_does_not_parse_is_left_alone(self):
        self.voice.parent.mkdir(parents=True, exist_ok=True)
        self.voice.write_text("this is = = not toml\n")
        wiz, s = self.go([])
        wiz.step_speech()
        self.assertEqual(self.voice.read_text(), "this is = = not toml\n")

    def test_the_commented_stt_line_does_not_count_as_a_choice(self):
        self.voice.parent.mkdir(parents=True, exist_ok=True)
        self.voice.write_text('# stt = "vosk"\n')
        wiz, s = self.go([])
        wiz.step_speech()
        self.assertIn('stt = "auto"', self.voice.read_text())

    def test_a_full_linux_run_asks_both_and_a_mac_run_asks_neither(self):
        s = self.system(self.machine(mac=False))
        self.assertEqual(self.run_wizard(s), 0, self.text(s)[-700:])
        self.assertIn('keep_awake = "plugged_in"', self.config.read_text())
        self.assertIn('stt = "auto"', self.voice.read_text())
        self.assertEqual(policy.load_config().calls_per_hour, 4)               # the limits written before it survive
        shutil.rmtree(self.tmp / "state", ignore_errors=True)
        self.config.unlink()
        self.voice.unlink()
        s = self.system(self.machine(mac=True))
        self.run_wizard(s)
        self.assertNotIn("keep_awake", self.config.read_text())
        self.assertFalse(self.voice.exists())


class ExistingConfig(Machine):
    EXTRA = ('owner = "+12025550143"\nallowlist = ["owner", "+12025550177"]\ncalls_per_hour = 7\nsms_per_hour = 3\n'
             'inbound_answer = "allowlist"\nauto_answer = false\ngreeting = "Hello from the desk."\n'
             "sms_body_access = false\nmask_codes = false\nfast_reconnect = true\n")

    def test_a_config_the_wizard_did_not_write_is_kept_byte_for_byte_through_a_full_run(self):
        for mac in (False, True):
            with self.subTest(mac=mac):
                self.config.parent.mkdir(parents=True, exist_ok=True)
                self.config.write_text(self.EXTRA)
                os.chmod(self.config, 0o600)
                (self.tmp / "state" / "wizard.json").unlink() if (self.tmp / "state" / "wizard.json").exists() else None
                s = self.system(self.machine(mac=mac, venv=True, vendor=True))
                if mac:
                    (self.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
                    (self.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")
                self.assertEqual(self.run_wizard(s), 0, self.text(s)[-700:])
                self.assertEqual(self.config.read_text(), self.EXTRA)
                self.assertIn("kept as it is", " ".join(self.text(s).split()))
                self.assertEqual(oct(self.config.stat().st_mode & 0o777), "0o600")


class TestCall(Machine):
    def start(self, results, mac=False):
        w = self.machine(mac=mac)
        s = self.system(w)
        s.call_results = list(results)
        wiz = flow.Wizard(s, PLAIN)
        wiz.route = "mac" if mac else "linux"
        policy.write_config(self.config, "+12025550143", inbound_answer="allowlist" if mac else "off")
        return wiz, s

    def test_not_answered_says_what_happened_and_a_retry_waits_longer(self):
        unanswered = CallResult({"dial": True, "ring": True, "answer": False, "tones": None, "hangup": True}, "unanswered")
        wiz, s = self.start([unanswered])
        s.key_script = ["enter", "r", "enter", "y", "enter"]
        self.assertTrue(wiz.step_test())
        text = self.text(s)
        self.assertIn("Nobody picked up within 30 seconds", text)
        self.assertIn("The call counted as 1 of your 4 this hour", text)
        self.assertIn("Check your phone is on", text)
        self.assertEqual(s.waits, [30, 45])

    def test_skipping_is_remembered_and_not_asked_again(self):
        wiz, s = self.start([])
        s.key_script = ["s"]
        self.assertFalse(wiz.step_test())
        again = self.system(self.machine(mac=False))
        wiz2 = flow.Wizard(again, PLAIN)
        wiz2.route = "linux"
        wiz2.step_test()
        self.assertEqual(again.call_count, 0)
        self.assertIn("The test call was skipped", self.text(again))

    def test_a_refused_call_names_the_rule_and_nothing_was_dialed(self):
        refused = CallResult({"dial": False, "ring": None, "answer": None, "tones": None, "hangup": None}, "blocked", "not_on_allowlist")
        wiz, s = self.start([refused])
        s.key_script = ["enter", "s"]
        wiz.step_test()
        self.assertIn("The service refused the call", self.text(s))
        self.assertIn("not_on_allowlist", self.text(s))
        self.assertIn("No call was placed.", self.text(s))

    def test_a_call_that_connects_but_is_not_heard_is_not_called_a_pass(self):
        wiz, s = self.start([])
        s.key_script = ["enter", "n", "enter"]
        self.assertFalse(wiz.step_test())
        self.assertEqual(wiz.progress.get("test_call"), "tones_not_heard")
        self.assertNotIn("works end to end", self.text(s))


class DoctorAndStatus(Machine):
    def test_doctor_changes_nothing_and_shows_the_fix_for_each_failure(self):
        w = self.machine(mac=False, power=False, service_unit=False)
        w.installed = {k: False for k in w.installed}
        s = self.system(w)
        rc = cli.doctor(s, PLAIN)
        self.assertEqual(rc, 1)
        text = self.text(s)
        self.assertIn("$ sudo pacman -S --needed", text)
        self.assertIn("bin/install-service", text)
        self.assertEqual([e for e in s.log if e[0] == "tty"], [])
        mutating = [c for c in self.commands(s) if c[:3] in (("bluetoothctl", "power", "on"), ("systemctl", "--user", "enable"))
                    or c[0].endswith("install-service")
                    or c[0] in ("sudo", "ln")]
        self.assertEqual(mutating, [])

    def ready_linux(self):
        w = self.machine(mac=False)
        w.paired = True
        policy.write_config(self.config, "+12025550143")
        for rel in checks.ROUTING_FILES:
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("")
        return w

    def test_doctor_is_quiet_when_all_is_ready(self):
        s = self.system(self.ready_linux())
        self.assertEqual(cli.doctor(s, PLAIN), 0)
        self.assertIn("Everything is ready.", self.text(s))

    def test_doctor_does_not_call_a_linux_box_ready_with_no_phone_no_config_or_no_routing(self):
        for what, mutate in (("phone", lambda w: setattr(w, "paired", False)),
                             ("config", lambda w: self.config.unlink()),
                             ("routing", lambda w: [(self.home / r).unlink() for r in checks.ROUTING_FILES])):
            with self.subTest(what):
                w = self.ready_linux()
                mutate(w)
                s = self.system(w)
                self.assertEqual(cli.doctor(s, PLAIN), 1, self.text(s))
                self.assertNotIn("Everything is ready.", self.text(s))

    def test_doctor_on_a_set_up_mac_is_ready_and_on_the_wrong_usb_port_is_not(self):
        w = self.machine()
        self.assertEqual(self.run_wizard(self.system(w)), 0)
        s = self.system(w)
        self.assertEqual(cli.doctor(s, PLAIN), 0, self.text(s))
        w.port_ok = False
        s = self.system(w)
        self.assertEqual(cli.doctor(s, PLAIN), 1)
        self.assertIn("different USB port", self.text(s))
        self.assertNotIn("Everything is ready.", self.text(s))

    def test_doctor_on_a_mac_that_could_not_be_checked_is_not_ready(self):
        s = self.system(self.machine(venv=False))
        self.assertEqual(cli.doctor(s, PLAIN), 1)
        self.assertIn("could not be checked yet", self.text(s))

    def test_status_when_the_service_is_down_says_how_to_start_it(self):
        w = self.machine()
        w.service_up = False
        s = self.system(w)
        self.assertEqual(cli.status(s, PLAIN), 3)
        self.assertIn("The phone service is not running", self.text(s))

    def test_status_shows_the_fields_the_service_reports(self):
        s = self.system(self.machine())
        self.assertEqual(cli.status(s, PLAIN), 0)
        text = self.text(s)
        for word in ("READY", "Attended only", "4 this hour", "Routing"):
            self.assertIn(word, text)


class Checks(unittest.TestCase):
    OUT = ("PASS  not running as root\nFAIL  vendored Bumble: does not match\nFAIL  adapter: the USB adapter is not plugged in\n"
           "FAIL  service config: config file: /example/home/.config/x (move it)\nFAIL  weird: something new\ninfo    x\n")

    def test_parse_reads_pass_and_fail_lines_and_shortens_the_home_folder(self):
        rows = checks.parse_mac_check(self.OUT, home="/example/home")
        self.assertEqual(rows["root"], (True, ""))
        self.assertEqual(rows["vendor"], (False, "does not match"))
        self.assertFalse(rows["adapter"][0])
        self.assertIn("~/.config/x", rows["config"][1])
        self.assertNotIn("example", rows["config"][1])
        self.assertFalse(rows["other"][0])

    def test_every_phrase_the_parser_matches_is_still_in_the_real_check(self):
        source = (HERE.parents[1] / "sparephone" / "macphone.py").read_text()
        for key, _label, passed, failed in checks.MAC_ROWS:
            self.assertIn(passed, source, key)
            self.assertTrue(f'"{failed}"' in source or f'"{failed}: ' in source, key)

    def test_the_probe_state_folder_matches_the_probe_default(self):
        util = (HERE.parents[1] / "mac" / "bumble-probe" / "probe" / "util.py").read_text()
        self.assertIn('DEFAULT_STATE = "~/.local/state/sparephone-bumble"', util)
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}, clear=False):
            os.environ.pop("SPAREPHONE_BUMBLE_STATE", None)
            os.environ.pop("SPAREPHONE_BUMBLE_STATE", None)
            from sparephone.wizard.system import mac_state_dir
            self.assertEqual(mac_state_dir(), Path(home) / ".local" / "state" / "sparephone-bumble")

    def test_the_firmware_names_are_the_ones_the_probe_checks(self):
        pre = (HERE.parents[1] / "mac" / "bumble-probe" / "probe" / "preflight.py").read_text()
        self.assertIn('FIRMWARE_FILES = ("rtl8761bu_fw.bin", "rtl8761bu_config.bin")', pre)
        self.assertEqual(tuple(firmware.PINS), ("rtl8761bu_fw.bin", "rtl8761bu_config.bin"))
        for pin in firmware.PINS.values():
            self.assertRegex(pin, r"^[0-9a-f]{64}$")
        self.assertTrue(firmware.BASE.startswith("https://"))


class Policy(unittest.TestCase):
    def test_write_config_defaults_are_the_same_as_before(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.toml"
            policy.write_config(path, "+12025550143")
            self.assertEqual(path.read_text(), 'owner = "+12025550143"\nallowlist = ["owner"]\ncalls_per_hour = 4\n'
                                               'sms_per_hour = 10\ninbound_answer = "off"\nphone_name = "sparephone"\n'
                                               "auto_answer = false\nsms_body_access = false\n")

    def test_write_config_takes_limits_and_refuses_bad_ones(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.toml"
            policy.write_config(path, "+12025550143", 6, 20, "allowlist")
            cfg = policy.load_config(path)
            self.assertEqual((cfg.calls_per_hour, cfg.sms_per_hour, cfg.inbound_answer), (6, 20, "allowlist"))
            for bad in ((-1, 10, "off"), (4, 5000, "off"), (4, 10, "anyone"), (True, 10, "off")):
                with self.assertRaises(policy.PolicyError):
                    policy.write_config(Path(d) / "d.toml", "+12025550143", *bad)
            self.assertFalse((Path(d) / "d.toml").exists())


class Render(Machine):
    def sample(self, style):
        for d in (self.home, self.root, self.tmp / "state"):
            shutil.rmtree(d, ignore_errors=True)
        self.home.mkdir(), self.root.mkdir()
        s = self.system(self.machine(venv=False))
        flow.Wizard(s, style).run()
        picks = [s.screens[i] for i in (0, 2, 3, 15, 16)] + [s.screens[-1]]
        err = ui.error_frame(style, 3, "Get ready: checks", "The USB adapter is in a different port",
                             *checks.explain("moniker", "different USB port")[1:3], checks.explain("moniker", "different USB port")[3],
                             "Still stuck? Press d for the details you can paste into an issue.").hint(
            ("r", "check again"), ("d", "details"), ("q", "quit"))
        picks.append(err.lines())
        return "\n\n".join("\n".join(p) for p in picks) + "\n"

    def snap(self, name, style):
        got = self.sample(style).replace(str(self.tmp), "<tmp>")
        path = SNAP / f"{name}.txt"
        if os.environ.get("UPDATE_SNAPSHOTS"):
            SNAP.mkdir(parents=True, exist_ok=True)
            path.write_text(got)
        self.assertEqual(got, path.read_text(), f"{name}: rerun with UPDATE_SNAPSHOTS=1 and read the diff")
        return got

    def test_snapshots_in_color_plain_ascii_and_narrow(self):
        color = self.snap("color", ui.Style(True, True, 76))
        plain = self.snap("plain", ui.Style(False, True, 76))
        asc = self.snap("ascii", ui.Style(False, False, 76))
        narrow = self.snap("narrow60", ui.Style(False, True, 60))
        self.assertIn("\x1b[", color)
        for name, text in (("plain", plain), ("ascii", asc), ("narrow", narrow)):
            self.assertNotIn("\x1b", text, name)
        self.assertTrue(asc.isascii())

    def test_color_and_plain_carry_the_same_words_in_the_same_places(self):
        a = ANSI.sub("", self.sample(ui.Style(True, True, 76)))
        b = self.sample(ui.Style(False, True, 76))
        self.assertEqual(a, b)

    def test_no_line_is_wider_than_the_terminal_down_to_60_columns_and_columns_stay_aligned(self):
        for width in (60, 64, 76):
            text = ANSI.sub("", self.sample(ui.Style(False, True, width)))
            for line in text.splitlines():
                self.assertLessEqual(len(line), width, line)
            for line in text.splitlines():
                if re.search(r"(ok|skipped|I can fix|needs you)$", line) and line.startswith("   ") and not line.startswith("    "):
                    self.assertEqual(len(line), width, line)          # a status row ends exactly at the right edge

    def test_every_screen_of_both_happy_paths_and_the_failures_fits_down_to_60_columns(self):
        for width in (60, 66, 80):
            style = ui.Style(False, True, width)
            screens = []
            for mac in (True, False):
                for d in (self.home, self.root, self.tmp / "state"):
                    shutil.rmtree(d, ignore_errors=True)
                self.home.mkdir(), self.root.mkdir()
                if mac:
                    w = self.machine(venv=False)
                else:
                    w = self.machine(mac=False, power=False, service_unit=False)
                    w.installed = {k: False for k in w.installed}
                    self.remove_earlier_link()
                s = self.system(w)
                flow.Wizard(s, style).run()
                screens += s.screens
            for d in (self.home, self.root, self.tmp / "state"):
                shutil.rmtree(d, ignore_errors=True)
            self.home.mkdir(), self.root.mkdir()
            w = self.machine(venv=True, vendor=True, adapter=False)          # an error frame, then a stop screen
            (self.root / checks.PROBE / ".venv" / "bin").mkdir(parents=True)
            (self.root / checks.PROBE / ".venv" / "bin" / "python").write_text("")
            s = self.system(w, max_keys=4)
            flow.Wizard(s, style).run()
            fw = self.system(self.machine(venv=True, vendor=True))
            fw.downloads["rtl8761bu_fw.bin"] = b"tampered"
            flow.Wizard(fw, style).run()
            screens += s.screens + fw.screens
            self.assertGreater(len(screens), 50)
            for screen in screens:
                for line in screen:
                    self.assertLessEqual(len(ANSI.sub("", line)), width, (width, line))

    def test_no_emoji_anywhere(self):
        text = self.sample(ui.Style(True, True, 76))
        for ch in text:
            code = ord(ch)
            self.assertFalse(0x1F000 <= code <= 0x1FFFF or 0x2B00 <= code <= 0x2BFF
                             or (0x2600 <= code <= 0x27BF and ch not in "✓✗"), hex(code))

    def test_detect_honors_no_color_and_pipes(self):
        class Tty:
            def isatty(self): return True
        class Pipe:
            def isatty(self): return False
        utf = {"LANG": "en_US.UTF-8"}
        self.assertTrue(ui.Style.detect(Tty(), utf).color)
        self.assertFalse(ui.Style.detect(Tty(), {**utf, "NO_COLOR": "1"}).color)
        self.assertTrue(ui.Style.detect(Tty(), {**utf, "NO_COLOR": "1"}).unicode)
        self.assertFalse(ui.Style.detect(Tty(), {**utf, "TERM": "dumb"}).color)
        piped = ui.Style.detect(Pipe(), utf)
        self.assertFalse(piped.color or piped.unicode)
        self.assertFalse(ui.Style.detect(Tty(), {"LANG": "C"}).unicode)

    def test_a_long_command_wraps_with_a_backslash_and_stays_copyable(self):
        sc = ui.Screen(ui.Style(False, True, 60))
        sc.cmd("sudo pacman -S --needed " + " ".join(f"package-number-{i}" for i in range(6)))
        joined = " ".join(line.strip().rstrip("\\").strip() for line in sc.body)
        self.assertIn("$ sudo pacman -S --needed package-number-0 package-number-1", joined)
        self.assertTrue(all(len(line) <= 60 for line in sc.body))


class Entry(unittest.TestCase):
    def test_pass_through_commands_keep_working(self):
        calls = []
        mac = F.FakeSystem(F.World(Path("/x"), Path("/y")), "/z")
        lin = F.FakeSystem(F.World(Path("/x"), Path("/y"), mac=False), "/z")
        run = lambda s, argv: (cli.main(argv, s, exec_fn=calls.append), calls[-1])[1]
        self.assertEqual(run(mac, ["start", "--flag"])[1:], ["start", "--flag"])
        self.assertEqual(run(mac, ["mac", "check"])[1:], ["check"])
        self.assertTrue(run(mac, ["mac", "check"])[0].endswith("bin/mac-phone"))
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            self.assertEqual(run(lin, ["start"])[-3:], ["systemctl", "--user", "start", "sparephone"][-3:])   # no unit yet: the new name
            unit_dir = Path(home) / ".config" / "systemd" / "user"
            unit_dir.mkdir(parents=True)
            if E.PRESENT:                                            # a box set up under the earlier name
                (unit_dir / E.SERVICE).write_text("")
                self.assertEqual(run(lin, ["stop"])[-4:], ["systemctl", "--user", "stop", E.SERVICE_BASE])
                (unit_dir / E.WATCH_TIMER).write_text("")
                self.assertEqual(run(lin, ["start"])[-3:], ["start", E.SERVICE_BASE, E.WATCH_TIMER])
                (unit_dir / "sparephone.service").write_text("")                     # both families: refused
                with mock.patch("builtins.print"):
                    self.assertEqual(cli.main(["start"], lin, exec_fn=lambda a: self.fail("must not run")), 2)
            else:
                (unit_dir / "sparephone.service").write_text("")
                self.assertEqual(run(lin, ["stop"])[-4:], ["systemctl", "--user", "stop", "sparephone"])

    def test_unknown_and_wrong_platform_commands_are_refused_plainly(self):
        lin = F.FakeSystem(F.World(Path("/x"), Path("/y"), mac=False), "/z")
        for argv in (["mac", "check"], ["nonsense"], ["start", "extra"], ["check"], ["ctl", "status"]):
            with mock.patch("builtins.print"):
                self.assertEqual(cli.main(argv, lin, exec_fn=lambda a: self.fail("must not run")), 2)

    def test_the_direct_subcommands_reach_their_modules(self):
        for argv, target in ((["web", "--port", "1"], "sparephone.statuspage.main"), (["voice", "--check"], "sparephone.voice.cli.main"),
                             (["demo", "--fast"], "sparephone.demo.main"), (["paths"], "sparephone.paths.main"),
                             (["page", "x"], "sparephone.pager.main")):
            with self.subTest(argv), mock.patch(target, return_value=7) as m:
                self.assertEqual(cli.main(argv, F.FakeSystem(F.World(Path("/x"), Path("/y")), "/z")), 7)
                m.assert_called_once()

    def test_mcp_real_and_simulated(self):
        s = F.FakeSystem(F.World(Path("/x"), Path("/y")), "/z")
        # One parser: every form, real or simulated, goes to the MCP server's main with the words after "mcp".
        with mock.patch("sparephone.mcp_server.main", return_value=0) as server, mock.patch("sparephone.demo.main") as demo_main:
            cli.main(["mcp"], s)
            server.assert_called_once_with([])
            server.reset_mock()
            cli.main(["mcp", "--sim", "--runtime", "/r"], s)
            server.assert_called_once_with(["--sim", "--runtime", "/r"])
            server.reset_mock()
            cli.main(["mcp", "--help"], s)
            server.assert_called_once_with(["--help"])
            demo_main.assert_not_called()

    def test_setup_needs_a_terminal(self):
        s = F.FakeSystem(F.World(Path("/x"), Path("/y")), "/z")
        s.tty = False
        with mock.patch("builtins.print") as out:
            self.assertEqual(cli.main(["setup"], s), 2)
        self.assertIn("Terminal window", out.call_args[0][0])

    def test_pyproject_names_the_package_license_and_entry_points(self):
        import tomllib
        project = tomllib.loads((HERE.parents[1] / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["name"], "sparephone")
        self.assertEqual(project["license"], "Apache-2.0")
        self.assertEqual(project["scripts"], {"sparephone": "sparephone.cli:main",
                                              "sparephone-mcp": "sparephone.mcp_server:main"})
        self.assertEqual(project["authors"], [{"name": "The sparephone contributors"}], "no personal name or email")

    def test_the_launcher_is_executable_and_does_not_write_bytecode(self):
        path = HERE.parents[1] / "bin" / "sparephone"
        self.assertTrue(os.access(path, os.X_OK))
        self.assertIn("-B -m sparephone.cli", path.read_text())


if __name__ == "__main__":
    unittest.main()
