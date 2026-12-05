"""The operator's kit (bin/mac-phone and sparephone/macphone.py). Temp dirs and a fake HOME only.

Nothing here opens a USB or Bluetooth device or runs armed: `start` is exercised with a recorder script in place
of the interpreter, so the arming variable only ever reaches a script that writes down what it was given. Every
child process gets an environment without the arming variable except the one the recorder is meant to receive.
The test numbers are fictional (the 555-01xx range).

Run: mac/bumble-probe/.venv/bin/python -B -m unittest tests/unit/test_mac_phone.py
"""
import contextlib
import io
import os
import pty
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import earlier_names as E  # noqa: E402
from sparephone import macphone, policy  # noqa: E402
from sparephone.macbt import runtime  # noqa: E402

runtime.assert_not_armed_in_environment()
SCRIPT = ROOT / "bin" / "mac-phone"
FLAG = "--i-understand-this-can-crash-the-mac"
NUMBER = "+12025550143"
RECORDER = """#!/bin/sh
# The daemon call is exec'd into Python so the signal dispositions it inherits are read exactly as the daemon
# would get them (a shell that forks a child would reset TSTP; an exec keeps every ignored signal ignored).
case " $* " in
  *" sparephone.daemon "*) exec "$REC_PY" -B -c 'import os, signal as s, sys
KEEP = lambda k: k.startswith(("SPAREPHONE_", "@OLD@_")) or k in ("PYTHONPATH", "UNRELATED")
rows = ["ARGV " + " ".join(sys.argv[1:])] + [k + "=" + v for k, v in sorted(os.environ.items()) if KEEP(k)]
rows += ["SIGDISP_" + n + "=" + ("ignored" if s.getsignal(getattr(s, n)) == s.SIG_IGN else "default")
         for n in ("SIGHUP", "SIGTSTP", "SIGQUIT", "SIGINT")]
open(os.environ["REC_LOG"], "a").write("\\n".join(rows + ["END", ""]))' "$@" ;;
esac
# Only the variables the tests assert on are written (a failing assertion prints them): never the whole shell.
{ echo "ARGV $*"; env | sort | grep -E '^((SPAREPHONE|@OLD@)_[A-Za-z0-9_]*|PYTHONPATH|UNRELATED)='; echo END; } >> "$REC_LOG"
case " $* " in
  *" check "*) [ -z "$REC_FAIL_CHECK" ] || exit 1 ;;
  *" lock-free "*) [ -z "$REC_LOCK_HELD" ] || exit 1 ;;
  *" replug-needed "*) [ -z "$REC_REPLUG" ] || exit 10 ;;
esac
exit 0
"""


def base_env(home, **extra):
    env = {k: v for k, v in os.environ.items()
           if k != runtime.ARM_ENV and not k.startswith((E.ENV_PREFIX, "SPAREPHONE", "REC_", "MAC_PHONE"))}
    env.update(HOME=str(home), PATH=os.environ["PATH"])
    env.update(extra)
    return env


def run_on_pty(args, env, script=(), timeout=30):
    """Run `bin/mac-phone args` with a real terminal on stdin, stdout and stderr. `script` is a list of
    (text to wait for, text to type). Returns (exit code, everything the terminal showed)."""
    master, slave = pty.openpty()
    proc = subprocess.Popen(["sh", str(SCRIPT), *args], stdin=slave, stdout=slave, stderr=slave, env=env,
                            cwd=ROOT, close_fds=True)
    os.close(slave)
    seen, steps, deadline = b"", list(script), time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                seen += chunk
            elif proc.poll() is not None:
                break
            if steps and steps[0][0].encode() in seen:
                os.write(master, steps.pop(0)[1].encode())
        proc.wait(max(deadline - time.monotonic(), 1))
    finally:
        if proc.poll() is None:
            proc.kill()                       # a hung test only; never the service
            proc.wait()
        os.close(master)
    return proc.returncode, seen.decode("utf-8", "replace")


class KitCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name).resolve()
        self.home = self.dir / "home"
        self.home.mkdir()
        self.log = self.dir / "rec.log"
        self.recorder = self.dir / "recorder"
        self.recorder.write_text(RECORDER.replace("@OLD@", E.ENV_PREFIX.rstrip("_")))
        self.recorder.chmod(0o755)

    def env(self, **extra):
        return base_env(self.home, MAC_PHONE_PYTHON=str(self.recorder), REC_LOG=str(self.log), REC_PY=sys.executable,
                        **extra)

    def records(self):
        """[(argv, env dict)] for every time the recorder ran."""
        if not self.log.exists():
            return []
        out, argv, env = [], None, {}
        for line in self.log.read_text().splitlines():
            if line.startswith("ARGV "):
                argv, env = line[5:], {}
            elif line == "END":
                out.append((argv, env))
            elif "=" in line:
                key, _, value = line.partition("=")
                env[key] = value
        return out


class Start(KitCase):
    def test_without_the_exact_flag_it_refuses_and_runs_nothing(self):
        for args in (["start"], ["start", "--no-hidden-hold"], ["start", "--i-understand"], ["start", FLAG + "x"]):
            rc, text = run_on_pty(args, self.env())
            self.assertNotEqual(rc, 0, args)
            self.assertEqual(self.records(), [], f"{args} ran something")
        rc, text = run_on_pty(["start"], self.env())
        self.assertIn(FLAG, text)

    def test_without_a_terminal_it_refuses_and_runs_nothing(self):
        done = subprocess.run(["sh", str(SCRIPT), "start", FLAG], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, env=self.env(), cwd=ROOT)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not a terminal", done.stderr)
        self.assertEqual(self.records(), [])

    def test_a_shell_already_armed_refuses(self):
        rc, _ = run_on_pty(["start", FLAG], self.env(**{runtime.ARM_ENV: runtime.ARM_PHRASE}))
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.records(), [])

    @E.needs_earlier
    def test_a_shell_armed_under_the_old_spelling_refuses_too(self):
        rc, _ = run_on_pty(["start", FLAG], self.env(**{E.ENV_PREFIX + "BUMBLE_ARM": runtime.ARM_PHRASE}))
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.records(), [])

    def test_with_the_flag_the_daemon_gets_exactly_the_expected_arguments_and_environment(self):
        # The dangerous overrides, under BOTH spellings where legacy support exists: the service then honors an earlier
        # name when the new one is unset, so clearing only the new names would let a stray earlier-spelled
        # BUMBLE_HIDDEN_HOLD=0 switch the hold off.
        stray = {"SPAREPHONE_BUMBLE_HIDDEN_HOLD": "5", "SPAREPHONE_BUMBLE_INBAND": "1",
                 E.ENV_PREFIX + "BUMBLE_HIDDEN_HOLD": "0", E.ENV_PREFIX + "BUMBLE_INBAND": "1", "UNRELATED": "kept"}
        before = dict(os.environ)
        rc, text = run_on_pty(["start", FLAG], self.env(**stray))
        self.assertEqual(rc, 0, text)
        self.assertEqual(os.environ.get(runtime.ARM_ENV), before.get(runtime.ARM_ENV))
        recs = self.records()
        self.assertEqual([a for a, _ in recs], ["-B -m sparephone.macphone check",
                                                "-B -m sparephone.macphone lock-free",
                                                "-B -m sparephone.macphone replug-needed",
                                                "-B -m sparephone.daemon"])
        for argv, env in recs[:3]:
            self.assertNotIn(runtime.ARM_ENV, env, f"{argv}: the helper steps must never be armed")
        argv, env = recs[3]
        self.assertEqual(env[runtime.ARM_ENV], runtime.ARM_PHRASE)
        self.assertEqual(env["SPAREPHONE_BACKEND"], "bumble")
        self.assertEqual(env["PYTHONPATH"], str(ROOT))
        self.assertNotIn("SPAREPHONE_BUMBLE_HIDDEN_HOLD", env, "a stray override must be cleared")
        self.assertNotIn("SPAREPHONE_BUMBLE_INBAND", env, "a stray override must be cleared")
        self.assertNotIn(E.ENV_PREFIX + "BUMBLE_HIDDEN_HOLD", env, "a stray OLD-spelled override must be cleared")
        self.assertNotIn(E.ENV_PREFIX + "BUMBLE_INBAND", env, "a stray OLD-spelled override must be cleared")
        self.assertEqual(env["UNRELATED"], "kept")
        self.assertNotIn("hold is OFF", text)
        # Ctrl-Z would suspend the whole service mid-call and Ctrl-backslash would kill it without cleanup; Ctrl-C
        # must still reach the daemon (it stops cleanly). Window close (HUP) was already ignored. Helpers keep all four.
        self.assertEqual([env[f"SIGDISP_{n}"] for n in ("SIGHUP", "SIGTSTP", "SIGQUIT", "SIGINT")],
                         ["ignored", "ignored", "ignored", "default"])

    def test_no_hidden_hold_sets_zero_for_the_daemon_only_and_warns_loudly(self):
        rc, text = run_on_pty(["start", FLAG, "--no-hidden-hold"], self.env())
        self.assertEqual(rc, 0, text)
        recs = self.records()
        for _, env in recs[:3]:
            self.assertNotIn("SPAREPHONE_BUMBLE_HIDDEN_HOLD", env)
        self.assertEqual(recs[3][1]["SPAREPHONE_BUMBLE_HIDDEN_HOLD"], "0")
        self.assertNotIn(E.ENV_PREFIX + "BUMBLE_HIDDEN_HOLD", recs[3][1])
        self.assertEqual(recs[3][1][runtime.ARM_ENV], runtime.ARM_PHRASE)
        self.assertIn("safety default switched off", text)

    def test_a_failed_check_stops_everything_after_it(self):
        rc, text = run_on_pty(["start", FLAG], self.env(REC_FAIL_CHECK="1"))
        self.assertNotEqual(rc, 0)
        self.assertEqual([a for a, _ in self.records()], ["-B -m sparephone.macphone check"])
        self.assertIn("check above failed", text)

    def test_another_daemon_holding_the_lock_refuses(self):
        rc, text = run_on_pty(["start", FLAG], self.env(REC_LOCK_HELD="1"))
        self.assertNotEqual(rc, 0)
        self.assertEqual([a for a, _ in self.records()],
                         ["-B -m sparephone.macphone check", "-B -m sparephone.macphone lock-free"])

    def test_a_latch_that_demands_a_replug_waits_for_the_typed_word(self):
        rc, text = run_on_pty(["start", FLAG], self.env(REC_REPLUG="1"), [("REPLUGGED", "no\n")])
        self.assertNotEqual(rc, 0)
        self.assertNotIn("-B -m sparephone.daemon", [a for a, _ in self.records()])
        self.log.unlink()
        rc, text = run_on_pty(["start", FLAG], self.env(REC_REPLUG="1"), [("REPLUGGED", "REPLUGGED\n")])
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.records()[-1][0], "-B -m sparephone.daemon")
        self.log.unlink()
        rc, text = run_on_pty(["start", FLAG], self.env(REC_REPLUG="1"), [("REPLUGGED", "replugged\n")])   # any letter case
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.records()[-1][0], "-B -m sparephone.daemon")

    def test_the_recorder_never_writes_variables_the_tests_do_not_assert_on(self):
        """A failing assertion prints what the recorder kept, so the log must not hold the developer's shell."""
        canary = "canary-value-not-a-secret"
        rc, text = run_on_pty(["start", FLAG], self.env(SECRET_CANARY=canary, UNRELATED="kept"))
        self.assertEqual(rc, 0, text)
        logged = self.log.read_text()
        # Booleans only: a failing assertion must never print the log (it used to hold the whole environment).
        self.assertFalse(canary in logged, "the recorder wrote a variable it was not meant to keep")
        self.assertFalse("SECRET_CANARY" in logged, "the recorder wrote a variable it was not meant to keep")
        self.assertFalse("HOME=" in logged, "the recorder wrote a variable it was not meant to keep")
        self.assertTrue("UNRELATED=kept" in logged, "the recorder dropped a variable the tests assert on")

    def test_ctl_is_removed_with_one_line_and_never_reaches_the_probe_python(self):
        for args in (("dial", "owner", "--call-id", "s8a"), ("init-config",), ("status",), ()):
            done = subprocess.run(["sh", str(SCRIPT), "ctl", *args], capture_output=True, text=True, env=self.env(), cwd=ROOT,
                                  stdin=subprocess.DEVNULL)
            self.assertEqual(done.returncode, 2, args)
            self.assertEqual(len(done.stderr.strip().splitlines()), 1, args)
            self.assertIn("bin/sparephone call", done.stderr)
            self.assertEqual(self.records(), [], f"{args} reached the interpreter")

    def test_the_other_commands_map_to_the_helper_unarmed(self):
        for args, expect in ((["check"], "check"), (["status"], "status"), (["stop"], "stop"),
                             (["gates", "G1=pass", "G2=fail"], "gates G1=pass G2=fail")):
            done = subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, env=self.env(),
                                  cwd=ROOT, stdin=subprocess.DEVNULL)
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([a for a, _ in self.records()],
                         ["-B -m sparephone.macphone " + w for w in ("check", "status", "stop", "gates G1=pass G2=fail")])
        for _, env in self.records():
            self.assertNotIn(runtime.ARM_ENV, env)


class Setup(KitCase):
    prompts = [("nothing shows", NUMBER + "\n"), ("once more", NUMBER + "\n")]

    @property
    def cfg(self):
        return self.home / ".config" / "sparephone" / "config.toml"

    @E.needs_earlier
    def test_setup_uses_the_old_config_folder_in_place_and_creates_no_new_one(self):
        old = self.home / ".config" / E.DIR
        old.mkdir(parents=True, mode=0o700)
        rc, text = run_on_pty(["setup"], self.env(), self.prompts)
        self.assertEqual(rc, 0, text)
        self.assertTrue((old / "config.toml").is_file())
        self.assertFalse(self.cfg.parent.exists(), "setup must not create a new folder beside an old one")

    @E.needs_earlier
    def test_an_empty_old_spelled_config_variable_is_refused_too(self):
        rc, text = run_on_pty(["setup"], self.env(**{E.ENV_PREFIX + "CONFIG": ""}), self.prompts)
        self.assertNotEqual(rc, 0)
        self.assertIn("nothing was written", text.lower())

    def test_writes_the_cautious_config_and_never_shows_the_number(self):
        rc, text = run_on_pty(["setup"], self.env(), self.prompts)
        self.assertEqual(rc, 0, text)
        self.assertNotIn(NUMBER, text)
        self.assertNotIn(NUMBER.lstrip("+"), text)
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cfg.parent.stat().st_mode & 0o777, 0o700)
        cfg = policy.load_config(self.cfg)                      # the service's own reader accepts it
        self.assertTrue(cfg.loaded, cfg.problem)
        self.assertEqual((cfg.owner, cfg.allowlist, cfg.inbound_answer, cfg.auto_answer),
                         (NUMBER, ["owner"], "allowlist", False))

    def test_an_unset_home_or_an_empty_config_variable_is_refused_with_a_plain_message(self):
        """The shell and the service read different paths in these two cases, so setup refuses before writing."""
        no_home = self.env()
        no_home.pop("HOME")
        for label, env in (("no HOME", no_home), ("empty HOME", self.env(HOME="")),
                           ("empty SPAREPHONE_CONFIG", self.env(SPAREPHONE_CONFIG=""))):
            rc, text = run_on_pty(["setup"], env, self.prompts)
            self.assertNotEqual(rc, 0, label)
            self.assertTrue("nothing was written" in text.lower(), f"{label}: no plain refusal")
            self.assertFalse("nothing shows" in text, f"{label}: it asked for the number anyway")
        self.assertEqual(self.records(), [], "setup ran the helper")
        self.assertFalse((self.home / ".config").exists())

    def test_never_overwrites_an_existing_config(self):
        self.cfg.parent.mkdir(parents=True, mode=0o700)
        self.cfg.write_text('owner = "+10000000000"\n')
        before = self.cfg.read_text()
        done = subprocess.run(["sh", str(SCRIPT), "setup"], capture_output=True, text=True, env=self.env(),
                              cwd=ROOT, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.cfg.read_text(), before)
        self.assertIn("already exists", done.stdout)
        rc, text = run_on_pty(["setup"], self.env(), self.prompts)       # even with a terminal and the number typed
        self.assertEqual(self.cfg.read_text(), before)
        self.assertNotIn(NUMBER, text)

    def test_bad_entries_write_nothing(self):
        for first, second in (("+120255", "+120255"), ("abc1234567", "abc1234567"), ("+12025550143", "+12025550144"),
                              ("+1" + "2" * 15, "+1" + "2" * 15), ("", "")):
            rc, text = run_on_pty(["setup"], self.env(), [("nothing shows", first + "\n"), ("once more", second + "\n")])
            self.assertNotEqual(rc, 0, first)
            self.assertFalse(self.cfg.exists(), first)
            for number in (first, second):
                if len(number) > 3:
                    self.assertNotIn(number, text)

    def test_the_prompt_names_the_owner_not_your_own_number(self):
        rc, text = run_on_pty(["setup"], self.env(), self.prompts)
        self.assertIn("OWNER number", text)
        self.assertIn("SECOND PHONE", text)
        self.assertNotIn("YOUR OWN", text)
        self.assertNotIn("your number is the only one", text)

    def test_a_number_the_service_rejects_is_not_written(self):
        """'0000911' is 7 digits and passes the length check, but policy.validate_dial calls it an emergency number
        (load_config: invalid config), so check would fail on a file setup wrote and setup would not replace it."""
        for bad in ("+0000911", "0000911"):
            env = base_env(self.home, MAC_PHONE_PYTHON=sys.executable)   # the real service rule, not the recorder
            rc, text = run_on_pty(["setup"], env, [("nothing shows", bad + "\n"), ("once more", bad + "\n")])
            self.assertNotEqual(rc, 0, text)
            self.assertFalse(self.cfg.exists(), bad)
            self.assertIn("emergency_number", text)
            self.assertNotIn(bad.lstrip("+"), text)
        rc, text = run_on_pty(["setup"], base_env(self.home, MAC_PHONE_PYTHON=sys.executable), self.prompts)   # a good one still works
        self.assertEqual(rc, 0, text)
        self.assertTrue(policy.load_config(self.cfg).loaded)

    def test_needs_a_terminal(self):
        done = subprocess.run(["sh", str(SCRIPT), "setup"], capture_output=True, text=True, env=self.env(),
                              cwd=ROOT, stdin=subprocess.DEVNULL)
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(self.cfg.exists())


class Check(KitCase):
    def test_check_opens_no_usb_module(self):
        """A meta-path finder refuses and logs any import of the USB layers; check must neither import them nor
        be stopped by their absence from reporting every requirement."""
        driver = self.dir / "driver.py"
        driver.write_text('''
import importlib.abc, sys
BLOCKED = ("usb1", "usb", "libusb_package", "bumble.transport.usb", "bumble.transport.pyusb")
attempts = []
class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name in BLOCKED:
            attempts.append(name)
            raise ImportError("blocked by the test: " + name)
sys.meta_path.insert(0, Finder())
from sparephone import macphone
rc = macphone.main(["check"])
print("EXIT", rc, "ATTEMPTS", attempts, "LOADED", sorted(m for m in sys.modules if m in BLOCKED and sys.modules[m]))
''')
        env = base_env(self.home, PYTHONPATH=str(ROOT), SPAREPHONE_BUMBLE_STATE=str(self.dir / "state"),
                       SPAREPHONE_CONFIG=str(self.dir / "nope.toml"))
        done = subprocess.run([sys.executable, "-B", str(driver)], capture_output=True, text=True, env=env,
                              cwd=self.dir, timeout=120)
        self.assertIn("EXIT 1 ATTEMPTS [] LOADED []", done.stdout, done.stdout + done.stderr)
        self.assertIn("FAIL  service config", done.stdout)
        self.assertIn("RESULT: NOT READY", done.stdout)

    def test_check_refuses_an_unset_home_or_an_empty_config_variable(self):
        no_home = base_env(self.home, PYTHONPATH=str(ROOT))
        no_home.pop("HOME")
        for label, env in (("no HOME", no_home), ("empty HOME", base_env(self.home, PYTHONPATH=str(ROOT), HOME="")),
                           ("empty SPAREPHONE_CONFIG", base_env(self.home, PYTHONPATH=str(ROOT), SPAREPHONE_CONFIG=""))):
            done = subprocess.run([sys.executable, "-B", "-m", "sparephone.macphone", "check"], capture_output=True,
                                  text=True, env=env, cwd=ROOT, timeout=60)
            self.assertEqual(done.returncode, 1, label)
            self.assertTrue("FAIL  service config path" in done.stdout, f"{label}: no plain refusal")

    def test_check_passes_when_every_requirement_holds_and_names_the_replug(self):
        state = self.dir / "state"
        state.mkdir(mode=0o700)
        (state / runtime.LATCH_FILE).write_text('{"state": "open", "time": 1}')
        cfg = self.dir / "c.toml"
        cfg.write_text(f'owner = "{NUMBER}"\nallowlist = ["owner"]\ninbound_answer = "allowlist"\nauto_answer = false\n')
        cfg.chmod(0o600)
        keys = state / "keys.json"
        keys.write_text('{"ns": {"peer": {"link_key": {"value": "00"}}}}')
        keys.chmod(0o600)
        runtime.add_probe_path()
        from probe import preflight, stages, util
        out = io.StringIO()
        env = {"SPAREPHONE_BUMBLE_STATE": str(state), "SPAREPHONE_CONFIG": str(cfg)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(runtime, "require_probe_interpreter"), mock.patch.object(runtime, "ensure_vendor"), \
                mock.patch.object(runtime, "setup_masking"), mock.patch.object(runtime, "static_preflight") as pre, \
                mock.patch.object(util, "require_previous"), mock.patch.object(stages, "moniker_for", return_value="usb:1-1+sco=0"), \
                mock.patch.object(preflight, "check_firmware", return_value=(True, [])), \
                mock.patch.object(macphone, "adapter_present", return_value=True), \
                mock.patch.object(macphone, "adapter_locations", return_value=[0x01100000]), \
                contextlib.redirect_stdout(out):
            rc = macphone.main(["check"])
        text = out.getvalue()
        self.assertEqual(rc, 0, text)
        pre.assert_called_once()                                   # the service's own preflight is the last word
        self.assertNotIn("FAIL", text)
        self.assertIn("REPLUG  the adapter MUST be unplugged", text)
        self.assertNotIn(NUMBER.lstrip("+"), text)

    def test_check_fails_when_the_service_would_refuse(self):
        """Every line passes but the service's own preflight raises: the kit must not pass what the service refuses."""
        state = self.dir / "state"
        state.mkdir(mode=0o700)
        cfg = self.dir / "c.toml"
        cfg.write_text(f'owner = "{NUMBER}"\nallowlist = ["owner"]\ninbound_answer = "allowlist"\n')
        cfg.chmod(0o600)
        keys = state / "keys.json"
        keys.write_text('{"ns": {"peer": {"link_key": {"value": "00"}}}}')
        keys.chmod(0o600)
        runtime.add_probe_path()
        from probe import preflight, stages, util
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SPAREPHONE_BUMBLE_STATE": str(state), "SPAREPHONE_CONFIG": str(cfg)}), \
                mock.patch.object(runtime, "require_probe_interpreter"), mock.patch.object(runtime, "ensure_vendor"), \
                mock.patch.object(runtime, "setup_masking"), \
                mock.patch.object(runtime, "static_preflight", side_effect=runtime.RuntimeSetupError("log masking is not installed")), \
                mock.patch.object(util, "require_previous"), mock.patch.object(stages, "moniker_for", return_value="usb:1-1+sco=0"), \
                mock.patch.object(preflight, "check_firmware", return_value=(True, [])), \
                mock.patch.object(macphone, "adapter_present", return_value=True), \
                mock.patch.object(macphone, "adapter_locations", return_value=[0x01100000]), \
                contextlib.redirect_stdout(out):
            rc = macphone.main(["check"])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  service preflight: log masking is not installed", out.getvalue())

    def test_auto_answer_on_passes_the_config_line_now_the_mac_greets(self):
        cfg = self.dir / "c.toml"
        cfg.write_text(f'owner = "{NUMBER}"\nallowlist = ["owner"]\ninbound_answer = "allowlist"\nauto_answer = true\n')
        cfg.chmod(0o600)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SPAREPHONE_BUMBLE_STATE": str(self.dir / "s"),
                                          "SPAREPHONE_CONFIG": str(cfg)}), contextlib.redirect_stdout(out):
            macphone.main(["check"])
        self.assertNotIn("FAIL  service config", out.getvalue())
        self.assertIn("auto-answer on (greeting)", out.getvalue())

    def test_inbound_any_or_off_fails_the_config_line(self):
        for body in ('inbound_answer = "any"\n', 'inbound_answer = "off"\n'):
            cfg = self.dir / "c.toml"
            cfg.unlink(missing_ok=True)
            cfg.write_text(f'owner = "{NUMBER}"\nallowlist = ["owner"]\n' + body)
            cfg.chmod(0o600)
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"SPAREPHONE_BUMBLE_STATE": str(self.dir / "s"),
                                              "SPAREPHONE_CONFIG": str(cfg)}), contextlib.redirect_stdout(out):
                rc = macphone.main(["check"])
            self.assertEqual(rc, 1)
            self.assertIn("FAIL  service config", out.getvalue())
            self.assertNotIn(NUMBER.lstrip("+"), out.getvalue())


class CheckGaps(KitCase):
    """What check must see before start would end in a terminal state, without opening or creating anything."""

    def run_check(self, state, cfg_text=None, adapter=True, moniker="usb:1-1+sco=0", location=0x01100000):
        state.mkdir(mode=0o700, exist_ok=True)
        cfg = self.dir / "c.toml"
        cfg.write_text(cfg_text or f'owner = "{NUMBER}"\nallowlist = ["owner"]\ninbound_answer = "allowlist"\n')
        cfg.chmod(0o600)
        keys = state / "keys.json"
        keys.write_text('{"ns": {"peer": {"link_key": {"value": "00"}}}}')
        keys.chmod(0o600)
        runtime.add_probe_path()
        from probe import preflight, stages, util
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SPAREPHONE_BUMBLE_STATE": str(state), "SPAREPHONE_CONFIG": str(cfg)}), \
                mock.patch.object(runtime, "require_probe_interpreter"), mock.patch.object(runtime, "ensure_vendor"), \
                mock.patch.object(runtime, "setup_masking"), mock.patch.object(runtime, "static_preflight"), \
                mock.patch.object(util, "require_previous"), mock.patch.object(stages, "moniker_for", return_value=moniker), \
                mock.patch.object(preflight, "check_firmware", return_value=(True, [])), \
                mock.patch.object(preflight, "run_ioreg", return_value=b"") as ioreg, \
                mock.patch.object(preflight, "parse_ioreg_usb",
                                  return_value=[{"vid": preflight.VID, "pid": preflight.PID, "location": location}]
                                  if adapter else []), \
                contextlib.redirect_stdout(out):
            rc = macphone.main(["check"])
        self.assertEqual(ioreg.call_count, 2, "one look for the adapter line, one for the port line")
        return rc, out.getvalue()

    def test_an_unplugged_adapter_fails_check(self):
        rc, text = self.run_check(self.dir / "state", adapter=False)
        self.assertEqual(rc, 1, text)
        self.assertIn("FAIL  adapter: the USB adapter is not plugged in", text)

    def test_a_plugged_adapter_passes_and_the_libusb_gap_is_named(self):
        rc, text = self.run_check(self.dir / "state")
        self.assertEqual(rc, 0, text)
        self.assertIn("PASS  the USB adapter is plugged in", text)
        self.assertIn("not checked here: the libusb library", text)

    def test_the_adapter_in_the_other_usb_port_fails_check_in_plain_words(self):
        rc, text = self.run_check(self.dir / "state", location=0x01200000)      # bus 1 port 2; recorded usb:1-1
        self.assertEqual(rc, 1, text)
        self.assertIn("FAIL  USB moniker: the adapter is in a different USB port than the one used at setup; "
                      "move it to the other port", text)

    def test_the_adapter_in_the_recorded_port_passes(self):
        rc, text = self.run_check(self.dir / "state", moniker="usb:1-2+sco=0", location=0x01200000)
        self.assertEqual(rc, 0, text)
        self.assertNotIn("different USB port", text)

    def test_an_index_moniker_cannot_name_a_port_and_check_says_so(self):
        rc, text = self.run_check(self.dir / "state", moniker="usb:0+sco=0")
        self.assertEqual(rc, 0, text)
        self.assertIn("info    could not tell which USB port the adapter is in", text)

    def test_a_missing_location_says_it_could_not_tell(self):
        rc, text = self.run_check(self.dir / "state", location=None)
        self.assertEqual(rc, 0, text)
        self.assertIn("info    could not tell which USB port the adapter is in", text)

    def test_an_absent_adapter_still_fails_only_on_the_adapter_line(self):
        rc, text = self.run_check(self.dir / "state", adapter=False)
        self.assertEqual(rc, 1, text)
        self.assertNotIn("different USB port", text)

    def test_a_state_folder_inside_a_git_checkout_fails_and_nothing_is_created(self):
        repo = self.dir / "repo"
        (repo / ".git").mkdir(parents=True)
        state = repo / "state"
        rc, text = self.run_check(state)
        self.assertEqual(rc, 1, text)
        self.assertIn("FAIL  state folder: the state folder is inside a git checkout", text)
        self.assertEqual(sorted(p.name for p in state.iterdir()), ["keys.json"], "check must create nothing")

    def test_a_state_folder_inside_the_probe_folder_fails(self):
        runtime.add_probe_path()
        from probe import util
        with self.assertRaises(runtime.RuntimeSetupError):
            macphone.refuse_bad_state_path(Path(util.PROBE_DIR) / "state", Path(util.PROBE_DIR))
        macphone.refuse_bad_state_path(self.dir / "fine", Path(util.PROBE_DIR))

    def test_a_config_failure_says_how_to_fix_an_existing_file(self):
        rc, text = self.run_check(self.dir / "state", 'owner = "+12025550143"\nallowlist = ["owner"]\ninbound_answer = "off"\n')
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  service config", text)
        self.assertIn(str(self.dir / "c.toml"), text)
        self.assertIn("move that file aside, then run bin/mac-phone setup", text)
        self.assertNotIn("(run: bin/mac-phone setup)", text)


@unittest.skipUnless((ROOT / "docs" / "design" / "mac-phase1-session.md").exists(), "a private note, absent from a public copy")
class Runbook(unittest.TestCase):
    """The operator's lines in the session runbook that an earlier review found unsafe."""
    DOC = ROOT / "docs" / "design" / "mac-phase1-session.md"      # a private note: absent from a public copy
    TEXT = DOC.read_text() if DOC.exists() else ""

    def test_no_operator_line_runs_the_probe_preflight(self):
        """probe preflight calls clear_from(state, 'preflight'): it deletes the stage-a, stage-b, pair and call
        markers, so check then fails and the operator is sent back into the USB stages."""
        self.assertNotIn("run.sh preflight", self.TEXT)
        self.assertIn("Do NOT run the probe preflight", self.TEXT)

    def test_the_decoy_owner_is_one_reserved_fictional_number_and_run_b_never_dials(self):
        self.assertNotIn("made-up", self.TEXT)
        self.assertIn("+12025550199", self.TEXT)
        self.assertIn("`call` of any kind in Run B", self.TEXT)

    def test_the_status_words_cover_the_unsafe_and_repeat_cases(self):
        for word in ("unknown", "error", "rate_limited", "duplicate"):
            self.assertIn(f"`{word}`", self.TEXT)


class Stop(KitCase):
    """The daemon's lock file is the only thing `stop` trusts, and only for a process that really is the daemon."""

    HOLDER = ('import fcntl, os, signal, sys, time\n'
              'fd = os.open(os.environ["SPAREPHONE_RUNTIME"] + "/sparephoned.lock", os.O_RDWR | os.O_CREAT, 0o600)\n'
              'fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
              'os.write(fd, str(os.getpid()).encode())\n'
              'signal.signal(signal.SIGTERM, lambda *a: (open(os.environ["GOT"], "w").write("term"), os._exit(0)))\n'
              'print("ready", flush=True)\n'
              'time.sleep(60)\n')

    def setUp(self):
        super().setUp()
        self.run_dir = self.dir / "run"
        self.run_dir.mkdir(mode=0o700)
        self.got = self.dir / "got"
        self.procs = []
        self.addCleanup(self.reap)

    def reap(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            for stream in (p.stdout, p.stdin):
                if stream:
                    stream.close()

    def holder(self, *extra_argv):
        env = base_env(self.home, SPAREPHONE_RUNTIME=str(self.run_dir), GOT=str(self.got))
        p = subprocess.Popen([sys.executable, "-B", "-c", self.HOLDER, *extra_argv], env=env, stdout=subprocess.PIPE,
                             text=True)
        self.procs.append(p)
        self.assertEqual(p.stdout.readline().strip(), "ready")
        return p

    def stop(self, *args):
        env = base_env(self.home, PYTHONPATH=str(ROOT), SPAREPHONE_RUNTIME=str(self.run_dir),
                       SPAREPHONE_BUMBLE_STATE=str(self.dir / "state"))
        return subprocess.run([sys.executable, "-B", "-m", "sparephone.macphone", "stop", *args], env=env, cwd=ROOT,
                              capture_output=True, text=True, timeout=60)

    def test_refuses_a_process_that_is_not_the_daemon(self):
        p = self.holder()
        done = self.stop()
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("REFUSED", done.stdout)
        time.sleep(0.5)
        self.assertIsNone(p.poll(), "the process must not have been signaled")
        self.assertFalse(self.got.exists())

    def test_a_stale_lock_file_signals_nothing(self):
        sleeper = subprocess.Popen(["sleep", "60"])
        self.procs.append(sleeper)
        (self.run_dir / "sparephoned.lock").write_text(str(sleeper.pid))
        done = self.stop()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("nothing to stop", done.stdout)
        time.sleep(0.3)
        self.assertIsNone(sleeper.poll())

    def test_stops_a_process_that_is_the_daemon_with_sigterm_only(self):
        p = self.holder("-m", "sparephone.daemon")
        done = self.stop("--wait", "15")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("The service has stopped", done.stdout)
        self.assertEqual(self.got.read_text(), "term")
        self.assertEqual(p.wait(10), 0)

    def test_the_script_never_forces_a_kill(self):
        text = SCRIPT.read_text() + Path(macphone.__file__).read_text()
        for word in ("pkill", "kill -9", "SIGKILL", "killall", "-KILL"):
            self.assertNotIn(word, text)

    def test_is_this_daemon_matches_only_the_two_ways_the_service_starts(self):
        yes = ("python -B -m sparephone.daemon", "/x/.venv/bin/python -B -m sparephone.daemon",
               "/usr/bin/python3 /repo/bin/sparephoned")
        no = ("sleep 60", "python -m http.server", "vim sparephone/daemon.py", "python -B -m sparephone.macphone stop",
              "")
        if E.PRESENT:                                   # a daemon started under the earlier name is still ours to stop
            yes += (f"/usr/bin/python3 /repo/bin/{E.DAEMON_EXE}", f"python -B -m {macphone.OLD_DAEMON_MODULE}")
        for command in yes:
            self.assertTrue(macphone.is_this_daemon(command), command)
        for command in no:
            self.assertFalse(macphone.is_this_daemon(command), command)


class Interpreter(KitCase):
    def test_a_symlinked_dot_venv_satisfies_the_probe_interpreter_rule(self):
        """The spare Mac keeps the venv elsewhere and links mac/bumble-probe/.venv to it."""
        import venv
        real = self.dir / "elsewhere" / "venv"
        venv.create(real, with_pip=False)
        probe = self.dir / "probe"
        probe.mkdir()
        (probe / ".venv").symlink_to(real)
        for exe in (probe / ".venv" / "bin" / "python", real / "bin" / "python"):
            prefix = subprocess.run([str(exe), "-B", "-c", "import sys; print(sys.prefix)"], capture_output=True,
                                    text=True, check=True).stdout.strip()
            self.assertEqual(runtime.require_probe_interpreter(prefix=prefix, expected=probe / ".venv"),
                             real.resolve())
        with self.assertRaises(runtime.RuntimeSetupError):
            runtime.require_probe_interpreter(prefix=sys.prefix, expected=probe / ".venv")


class StatusAudioTests(unittest.TestCase):
    def test_status_prints_the_call_audio_counters_the_session_runbook_reads(self):
        """Design review S4: the runbook reads out_source, pacer, qos and the packet counters from `status`, which
        printed none of them."""
        reply = {"link": {"state": "READY", "audio": {
            "out_source": "transport", "retirements": 1, "tx_throttled": 3, "rx_packet_sizes": {"48": 120},
            "pacer": {"requested": "native", "active": "python", "fallbacks": 1, "reason": "library not found"},
            "qos": {"effective": True}}}}
        out = io.StringIO()
        with mock.patch.object(macphone.client, "request", return_value=reply), contextlib.redirect_stdout(out):
            macphone.cmd_status()
        text = out.getvalue()
        for line in ("audio.out_source: transport", "audio.retirements: 1", "audio.tx_throttled: 3",
                     "audio.rx_packet_sizes: 48=120", "audio.pacer: active=python, fallbacks=1, reason=library not found, "
                     "requested=native", "audio.qos: effective=True"):
            self.assertIn(line, text)


class Unarmed(KitCase):
    """The kit's status and the short commands against a real daemon that is NOT armed (NO_TRANSPORT): nothing opens."""

    def test_status_and_the_short_commands_reach_an_unarmed_daemon(self):
        short = Path(tempfile.mkdtemp(prefix="mp", dir="/tmp"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(short)]))
        state = short / "s"
        env = base_env(self.home, PYTHONPATH=str(ROOT), SPAREPHONE_BACKEND="bumble", SPAREPHONE_RUNTIME=str(short / "r"),
                       SPAREPHONE_BUMBLE_STATE=str(state), SPAREPHONE_CONFIG=str(short / "c.toml"))
        self.assertNotIn(runtime.ARM_ENV, env)
        state.mkdir(mode=0o700)
        (state / runtime.CHECKPOINT_FILE).write_text("".join(f"line {i} caller +12025550143\n" for i in range(8)))
        policy.write_config(short / "c.toml", NUMBER)
        daemon = subprocess.Popen([sys.executable, "-B", "-m", "sparephone.daemon"], cwd=ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            sock = short / "r" / "control.sock"
            for _ in range(100):
                if sock.exists() or daemon.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertIsNone(daemon.poll(), daemon.stderr.read().decode() if daemon.poll() is not None else "")
            time.sleep(0.3)

            def run(*cmd):
                return subprocess.run(cmd, env=env, cwd=ROOT, capture_output=True, text=True, timeout=60,
                                      stdin=subprocess.DEVNULL)

            status = run(sys.executable, "-B", "-m", "sparephone.macphone", "status")
            self.assertEqual(status.returncode, 0, status.stderr)
            for want in ("service: running", "link state: NO_TRANSPORT", "attended_only: yes", "hidden_hold_s: 3600",
                         "inband: no", "orphaned_call: no", "stopped_for_good: no", "line 7", "line 3"):
                self.assertIn(want, status.stdout)
            self.assertNotIn("line 2", status.stdout)               # only the last five
            self.assertNotIn("12025550143", status.stdout)           # masked as the service masks
            self.assertIn("43", status.stdout)
            # the short commands on this platform, every call op the session uses, against this backend's socket
            ctl = lambda *a: run(sys.executable, "-B", "-m", "sparephone.cli", *a, "--json")    # noqa: E731
            self.assertIn('"backend": "bumble"', ctl("status").stdout)
            for args, want in ((("answer",), "no_call"), (("hangup",), "no_call"), (("keys", "123"), "no_call"),
                               (("call", "--id", "t1"), "unavailable"),
                               (("call", "+12025550100", "--id", "t2"), "blocked_by_policy")):
                out = ctl(*args)
                self.assertIn(f'"status": "{want}"', out.stdout, f"{args}: {out.stdout}{out.stderr}")
                self.assertNotIn("1202555", out.stdout)
            self.assertIn('"status"', ctl("wait", "call.incoming", "--timeout", "1").stdout)
        finally:
            if daemon.poll() is None:
                daemon.send_signal(signal.SIGTERM)
            try:
                daemon.wait(10)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait()
            daemon.stderr.close()


if __name__ == "__main__":
    unittest.main()
