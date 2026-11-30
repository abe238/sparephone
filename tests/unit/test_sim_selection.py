"""Choosing the backend: the SIMULATED phone is used only when asked for by exactly that name, never by accident or
as a fallback, and a real backend is never silently replaced by it. Temp dirs only."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import earlier_names as E  # noqa: E402
from sparephone import backend_sim as B  # noqa: E402
from sparephone import client, daemon, policy  # noqa: E402

ISOLATED = {"SPAREPHONE_RUNTIME": "/tmp/x/run", "SPAREPHONE_CONFIG": "/tmp/x/c.toml", "SPAREPHONE_STATE": "/tmp/x/s"}


def clean_env(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith((E.ENV_PREFIX, "SPAREPHONE")) and k != "XDG_RUNTIME_DIR"}
    env.update(HOME=str(home), PYTHONDONTWRITEBYTECODE="1", **extra)
    return env


class TestNeverByAccident(unittest.TestCase):
    def test_no_setting_never_gives_sim_on_either_platform(self):
        for platform, want in (("darwin", "bumble"), ("linux", "dbus")):
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                self.assertEqual(daemon._backend_name({}), want)
                self.assertEqual(daemon._backend_name({"SPAREPHONE_BACKEND": ""}), want)
                # the isolation variables alone, and a scenario, do not select it either
                self.assertEqual(daemon._backend_name(dict(ISOLATED, SPAREPHONE_SIM_SCENARIO="s.json")), want)

    def test_only_the_exact_name_selects_it(self):
        for loose in ("SIM", "Sim", " sim", "sim ", "simulated", "simulator", "sim,dbus", "fake", "demo", "1", "true"):
            with self.subTest(value=loose), self.assertRaises(ValueError):
                daemon._backend_name(dict(ISOLATED, SPAREPHONE_BACKEND=loose))
        self.assertEqual(daemon._backend_name(dict(ISOLATED, SPAREPHONE_BACKEND="sim")), "sim")

    def test_the_real_names_still_work_and_are_not_changed_by_the_isolation_variables(self):
        for name in ("dbus", "bumble"):
            self.assertEqual(daemon._backend_name(dict(ISOLATED, SPAREPHONE_BACKEND=name)), name)
            self.assertEqual(daemon._backend_name({"SPAREPHONE_BACKEND": name}), name)

    def test_sim_needs_its_own_paths_so_it_cannot_share_a_real_services_files(self):
        for missing in B.ISOLATION_VARS:
            env = dict(ISOLATED, SPAREPHONE_BACKEND="sim")
            del env[missing]
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, missing):
                daemon._backend_name(env)
        with self.assertRaises(ValueError):
            daemon._backend_name({"SPAREPHONE_BACKEND": "sim"})
        with self.assertRaises(ValueError):
            daemon._backend_name(dict(ISOLATED, SPAREPHONE_BACKEND="sim", SPAREPHONE_STATE=""))

    def test_main_refuses_an_unisolated_sim_before_creating_or_locking_anything(self):
        home, xdg = tempfile.mkdtemp(), tempfile.mkdtemp()
        try:
            r = subprocess.run([sys.executable, "-B", "-c", "from sparephone import daemon; print('rc', daemon.main())"],
                               cwd=ROOT, env=clean_env(home, XDG_RUNTIME_DIR=xdg, SPAREPHONE_BACKEND="sim"),
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.stdout.strip(), "rc 1", r.stdout + r.stderr)
            self.assertIn("SPAREPHONE_RUNTIME", r.stderr)
            self.assertEqual(os.listdir(home), [])
            self.assertEqual(os.listdir(xdg), [])         # no runtime dir, no lock file
        finally:
            shutil.rmtree(home, ignore_errors=True)
            shutil.rmtree(xdg, ignore_errors=True)


class TestNeverInsteadOfARealOne(unittest.TestCase):
    def test_asking_for_a_real_backend_never_loads_the_simulated_one(self):
        code = ("import sys\n"
                "from sparephone import daemon\n"
                "name = daemon._backend_name()\n"
                "b = daemon._make_backend(name)\n"
                "print(name, type(b).__name__, 'sparephone.backend_sim' in sys.modules)\n")
        r = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                           env=clean_env(tempfile.gettempdir(), SPAREPHONE_BACKEND="bumble"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "bumble BumbleBackend False", r.stdout + r.stderr)

    def test_dbus_name_gets_the_dbus_backend_and_a_failure_is_not_replaced_by_sim(self):
        class Real:
            made = 0

            def __init__(self):
                Real.made += 1
                if Real.made == 2:
                    raise RuntimeError("the real backend could not start")
        stub = types.ModuleType("sparephone.backend_dbus")
        stub.DBusBackend = Real
        with mock.patch.dict(sys.modules, {"sparephone.backend_dbus": stub}):
            made = daemon._make_backend("dbus")
            self.assertIs(type(made), Real)
            with self.assertRaises(RuntimeError):                   # no fallback to the simulated phone
                daemon._make_backend("dbus")

    def test_bumble_name_gets_the_bumble_backend(self):
        with mock.patch("sparephone.backend_bumble.BumbleBackend") as cls:
            made = daemon._make_backend("bumble")
        cls.assert_called_once_with(arm_usb=True)
        self.assertIs(made, cls.return_value)
        self.assertNotIsInstance(made, B.SimBackend)

    def test_the_demo_never_uses_a_real_backend_even_when_one_is_selected_in_the_environment(self):
        for name in ("dbus", "bumble"):
            r = subprocess.run([sys.executable, "-B", "-m", "sparephone.demo", "demo", "--fast"], cwd=ROOT,
                               env=clean_env(tempfile.gettempdir(), SPAREPHONE_BACKEND=name),
                               capture_output=True, text=True, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("link.simulated = true", r.stdout)


class TestAsked(unittest.TestCase):
    def test_make_backend_sim_builds_the_simulated_phone(self):
        with mock.patch.dict(os.environ, ISOLATED):
            made = daemon._make_backend("sim")
        try:
            self.assertIsInstance(made, B.SimBackend)
            self.assertIs(made.link_status()["simulated"], True)
        finally:
            made.close()
        with mock.patch.dict(os.environ, {k: "" for k in ISOLATED}), self.assertRaises(ValueError):
            daemon._make_backend("sim")

    def test_the_daemon_runs_on_the_simulated_phone_and_skips_the_crash_guard(self):
        d = tempfile.mkdtemp(prefix="sp-", dir="/tmp")
        marker = Path(d) / "guard-called"
        code = ("import os, sys\n"
                "from sparephone import daemon, guard\n"
                "def cleanup(*a, **k):\n"
                "    open(os.environ['MARK'], 'w').write('called')\n"
                "    return []\n"
                "guard.cleanup = cleanup\n"
                "sys.exit(daemon.main())\n")
        policy.write_config(Path(d) / "c.toml", B.OWNER)
        env = clean_env(d, SPAREPHONE_BACKEND="sim", SPAREPHONE_RUNTIME=f"{d}/run", SPAREPHONE_CONFIG=f"{d}/c.toml",
                        SPAREPHONE_STATE=f"{d}/state", MARK=str(marker))
        proc = subprocess.Popen([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        try:
            sock = Path(d) / "run" / "control.sock"
            deadline = time.monotonic() + 20
            while not sock.exists() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.05)
            self.assertTrue(sock.exists(), proc.stderr.read() if proc.poll() is not None else "no socket")
            status = client.request("status", path=sock)
            self.assertEqual((status["status"], status["link"]["simulated"], status["link"]["backend"]), ("ok", True, "sim"))
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=20), 0)
            self.assertFalse(marker.exists(), "the sim daemon ran the real crash guard")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
            proc.stderr.close()
            shutil.rmtree(d, ignore_errors=True)

    def test_the_command_line_entry_exists_and_runs_the_demo(self):
        entry = ROOT / "bin" / "sparephone"
        self.assertTrue(os.access(entry, os.X_OK))
        home = tempfile.mkdtemp()
        try:
            r = subprocess.run([str(entry), "demo", "--fast"], cwd=ROOT, env=clean_env(home), capture_output=True,
                               text=True, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(r.stdout.startswith("[SIMULATED] "))
            bare = subprocess.run([str(entry)], cwd=ROOT, env=clean_env(home), capture_output=True, text=True, timeout=30)
            self.assertNotEqual(bare.returncode, 0)
        finally:
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
