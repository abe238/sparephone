"""The demo story, end to end in --fast mode, through the real service and the real control socket; plus what it
must never do: touch the user's files, import a real backend, leave a process, thread or file behind, or print a
line that does not say SIMULATED. Temp dirs only."""
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import earlier_names as E  # noqa: E402
from sparephone import backend_sim as B  # noqa: E402
from sparephone import client, demo, policy  # noqa: E402
from sparephone.server import ControlServer  # noqa: E402
from sparephone.service import PhoneService  # noqa: E402
from fakes import FakeBackend  # noqa: E402

TAG = demo.TAG
EXPECTED = [(1, "status", "ok", None), (2, "answer", "ok", None), (3, "hangup", "ok", None),
            (4, "dial", "blocked_by_policy", "not_on_allowlist"),
            (5, "dial", "blocked_by_policy", "emergency_number"),
            (6, "dial", "ok", None), (7, "hangup", "ok", None), (8, "send_sms", "ok", None),
            (9, "read_sms", "ok", None), (10, "dial", "ok", None), (11, "dial", "rate_limited", "rate_limited")]


def clean_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith((E.ENV_PREFIX, "SPAREPHONE")) and k != "XDG_RUNTIME_DIR"}
    env["HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def sp_dirs():
    return {p for p in Path("/tmp").glob("sp-*")}


def run_cli(*args, home, timeout=90):
    return subprocess.run([sys.executable, "-B", "-m", "sparephone.demo", *args], cwd=ROOT, env=clean_env(home),
                          capture_output=True, text=True, timeout=timeout)


class TestStory(unittest.TestCase):
    def test_every_step_has_the_expected_outcome_from_the_real_service(self):
        out = io.StringIO()
        rc, records = demo.run_demo(fast=True, out=out)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual([(r["step"], r["op"], r["status"], r["rule"]) for r in records], EXPECTED)
        read = records[8]["res"]
        self.assertTrue(read["bodies_included"] and read["masking_enabled"] and read["messages"][0]["code_masked"])
        body = read["messages"][0]["body"]
        self.assertIn("[code hidden]", body)
        self.assertNotIn("482916", body)
        self.assertTrue(read["messages"][0]["sender_known"])
        self.assertEqual(records[10]["res"]["limit_per_hour"], 2)

    def test_every_printed_line_says_simulated_and_every_number_is_fictional(self):
        out = io.StringIO()
        self.assertEqual(demo.run_demo(fast=True, out=out)[0], 0)
        lines = out.getvalue().splitlines()
        self.assertGreater(len(lines), 25)
        for line in lines:
            self.assertTrue(line.startswith(TAG + " "), line)
        for number in re.findall(r"\+\d{8,}", out.getvalue()):
            self.assertRegex(number, B.FICTIONAL.pattern)
        steps = [ln for ln in lines if re.match(rf"{re.escape(TAG)} \d+/11 ", ln)]
        self.assertEqual(len(steps), 11)
        self.assertIn("sparephone demo --keep-running", out.getvalue())     # how to connect an agent
        self.assertIn("mcp --sim --runtime", out.getvalue())

    def test_bypassing_the_allowlist_makes_the_story_fail(self):
        """The refusals come from policy.py, not from the simulation: take the allowlist check out and step 4 fails."""
        def no_allowlist(self, target):
            if target == "owner":
                return "+" + policy.canonical(policy.validate_dial(self.owner))
            return "+" + policy.canonical(policy.validate_dial(target))
        out = io.StringIO()
        with mock.patch.object(policy.Config, "resolve", no_allowlist):
            rc, _ = demo.run_demo(fast=True, out=out)
        self.assertEqual(rc, 1)
        self.assertIn("The demo FAILED", out.getvalue())
        self.assertIn("not_on_allowlist", out.getvalue())
        for line in out.getvalue().splitlines():
            self.assertTrue(line.startswith(TAG), line)

    def test_the_settings_in_the_config_decide_what_is_shown(self):
        with demo.SimWorld(fast=True) as w:
            st = client.request("status")
            self.assertIs(st["link"]["simulated"], True)
            self.assertEqual(st["link"]["backend"], "sim")
            self.assertTrue(st["config_loaded"] and st["sms_body_access"])
            seq = st["event_seq"]
            w.backend.receive_text(B.VERIFY, "Your SIMULATED verification code is 482916.")
            demo.wait_event(["sms.received"], seq, timeout=10)
            masked = client.request("read_sms", {"count": 1, "include_body": True})
            self.assertIn("[code hidden]", masked["messages"][0]["body"])
            text = w.config_path.read_text()
            w.config_path.write_text(text.replace("mask_codes = true", "mask_codes = false"))
            shown = client.request("read_sms", {"count": 1, "include_body": True})
            self.assertFalse(shown["masking_enabled"] or shown["messages"][0]["code_masked"])
            self.assertIn("482916", shown["messages"][0]["body"])
            w.config_path.write_text(text.replace("sms_body_access = true", "sms_body_access = false"))
            off = client.request("read_sms", {"count": 1, "include_body": True})
            self.assertEqual((off["status"], off["rule"]), ("blocked_by_policy", "sms_body_access_off"))
            w.config_path.write_text(text)

    def test_emergency_and_stranger_numbers_never_reach_the_phone(self):
        with demo.SimWorld(fast=True) as w:
            for to, rule in (("911", "emergency_number"), (B.STRANGER, "not_on_allowlist"), ("+14155551234", "not_on_allowlist"),
                             ("112", "emergency_number")):
                r = client.request("dial", {"to": to, "call_id": "x-" + "".join(c for c in to if c.isalnum())})
                self.assertEqual((r["status"], r["rule"]), ("blocked_by_policy", rule), to)
            self.assertEqual(w.backend.dialed, [])


class TestCleanup(unittest.TestCase):
    def test_world_restores_the_environment_threads_and_files(self):
        before_env = {k: os.environ.get(k) for k in ("SPAREPHONE_RUNTIME", "SPAREPHONE_CONFIG", "SPAREPHONE_STATE")}
        before_threads = {t.name for t in threading.enumerate()}
        before_dirs = sp_dirs()
        with demo.SimWorld(fast=True) as w:
            root = w.root
            self.assertTrue(root.is_dir())
            self.assertEqual(os.environ["SPAREPHONE_RUNTIME"], str(root / "run"))
            self.assertEqual((root / "config.toml").stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(os.environ["SPAREPHONE_STATE"]).parent, root)
        self.assertFalse(root.exists())
        self.assertEqual({k: os.environ.get(k) for k in before_env}, before_env)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and {t.name for t in threading.enumerate()} - before_threads:
            time.sleep(0.05)
        self.assertEqual({t.name for t in threading.enumerate()} - before_threads, set())
        self.assertEqual(sp_dirs(), before_dirs)

    def test_a_failed_start_still_cleans_up(self):
        before_dirs = sp_dirs()
        with mock.patch.object(demo.PhoneService, "start", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                demo.SimWorld(fast=True).__enter__()
        self.assertEqual(sp_dirs(), before_dirs)

    def test_nothing_is_written_outside_the_temp_dir_and_no_process_is_left(self):
        # A fresh temp home that this test controls stands in for the user's: HOME and every XDG folder point into it,
        # so the demo has nowhere real to write, and a live service on this machine cannot change what is compared.
        home = Path(tempfile.mkdtemp()).resolve()
        try:
            for d in ("config", "state", "run", "data", "cache"):
                (home / d).mkdir(mode=0o700)
            env = clean_env(home)
            env.update(XDG_CONFIG_HOME=str(home / "config"), XDG_STATE_HOME=str(home / "state"),
                       XDG_RUNTIME_DIR=str(home / "run"), XDG_DATA_HOME=str(home / "data"),
                       XDG_CACHE_HOME=str(home / "cache"))

            def tree():
                return sorted((str(p.relative_to(home)), p.lstat().st_mtime_ns, p.lstat().st_size) for p in home.rglob("*"))
            before = tree()
            r = subprocess.run([sys.executable, "-B", "-m", "sparephone.demo", "demo", "--fast"], cwd=ROOT, env=env,
                               capture_output=True, text=True, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(tree(), before, "the demo wrote into HOME or an XDG folder")
            root = re.search(r"Temporary config and state: (\S+)", r.stdout).group(1)
            self.assertFalse(os.path.exists(root), "the demo's own temp root is still there")
            for line in (r.stdout + r.stderr).splitlines():
                self.assertTrue(line.startswith(TAG), line)
            self.assertEqual(r.stderr, "")
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_no_real_backend_is_imported_and_no_child_process_or_thread_remains(self):
        code = (
            "import io, os, subprocess, sys, threading\n"
            "from sparephone.demo import run_demo\n"
            "rc, _ = run_demo(fast=True, out=io.StringIO())\n"
            "bad = sorted(m for m in sys.modules if m in ('sparephone.backend_dbus', 'sparephone.backend_bumble',\n"
            "             'dbus', 'gi', 'bumble') or m.startswith('sparephone.macbt'))\n"
            "kids = subprocess.run(['pgrep', '-P', str(os.getpid())], capture_output=True, text=True).stdout.split()\n"
            "import time; time.sleep(0.5)\n"
            "print(rc, bad, kids, sorted(t.name for t in threading.enumerate()))\n")
        home = tempfile.mkdtemp()
        try:
            r = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=clean_env(home),
                               capture_output=True, text=True, timeout=90)
        finally:
            shutil.rmtree(home, ignore_errors=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "0 [] [] ['MainThread']")

    def test_misuse_is_reported_with_the_marker(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(demo.main(["demo", "--scenario", "x.json"]), 2)
            self.assertEqual(demo.main(["demo", "--keep-running", "--fast"]), 2)
        self.assertEqual([ln.startswith(TAG) for ln in err.getvalue().splitlines()], [True, True])


class TestMcpGate(unittest.TestCase):
    def test_refuses_a_service_that_is_not_simulated_and_one_that_is_not_there(self):
        d = tempfile.mkdtemp(prefix="sp-", dir="/tmp")
        try:
            run = Path(d) / "run"
            cfg = Path(d) / "c.toml"
            policy.write_config(cfg, "+12065550100")
            svc = PhoneService(FakeBackend(), config_path=cfg, state_dir=Path(d) / "state", state_file=Path(d) / "cs.json")
            srv = ControlServer(svc, run / "control.sock")
            srv.serve_in_thread()
            try:
                self.assertNotIn("simulated", client.request("status", path=run / "control.sock")["link"])
                err = io.StringIO()
                with mock.patch.dict(os.environ, {}):
                    rc = demo.run_mcp(run, err=err)
                self.assertEqual(rc, 2)
                self.assertIn("refused", err.getvalue())
                self.assertTrue(err.getvalue().startswith(TAG))
            finally:
                srv.shutdown()
                srv.server_close()
            err = io.StringIO()
            with mock.patch.dict(os.environ, {}):
                self.assertEqual(demo.run_mcp(Path(d) / "nowhere", err=err), 3)
            self.assertTrue(err.getvalue().startswith(TAG))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestKeepRunning(unittest.TestCase):
    def test_service_stays_up_serves_mcp_and_stops_clean_on_ctrl_c(self):
        home = tempfile.mkdtemp()
        before_dirs = sp_dirs()
        proc = subprocess.Popen([sys.executable, "-B", "-m", "sparephone.demo", "demo", "--keep-running"], cwd=ROOT,
                                env=clean_env(home), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        watchdog = threading.Timer(60, proc.kill)
        watchdog.start()
        try:
            lines = []
            for line in proc.stdout:
                lines.append(line.rstrip("\n"))
                if "Press Ctrl-C" in line:
                    break
            text = "\n".join(lines)
            run = Path(re.search(r"--runtime (\S+)", text).group(1))
            self.assertIn(f"export SPAREPHONE_RUNTIME={run}", text)
            root = Path(re.search(r"temp files in (\S+?)\)", text).group(1))
            self.assertTrue(root.is_dir())
            self.assertIs(client.request("status", path=run / "control.sock")["link"]["simulated"], True)
            req = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                   {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "phone_status", "arguments": {}}}]
            mcp = subprocess.run([sys.executable, "-B", "-m", "sparephone.demo", "mcp", "--sim", "--runtime", str(run)],
                                 cwd=ROOT, env=clean_env(home), input="\n".join(map(json.dumps, req)) + "\n",
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(mcp.returncode, 0, mcp.stderr)
            reply = [json.loads(x) for x in mcp.stdout.splitlines()][1]
            status = json.loads(reply["result"]["content"][0]["text"])
            self.assertIs(status["link"]["simulated"], True)
            for line in lines:
                self.assertTrue(line.startswith(TAG), line)
            proc.send_signal(signal.SIGINT)
            self.assertEqual(proc.wait(timeout=20), 0)
            self.assertFalse(root.exists())
            self.assertEqual(sp_dirs(), before_dirs)
            self.assertEqual(sorted(os.listdir(run)), [], "the stable folder stays, empty: no socket and no marker")
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
