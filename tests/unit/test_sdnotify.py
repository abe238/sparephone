"""Supervision: the sd_notify module against real AF_UNIX datagram sockets in a temp dir, the one watchdog call site,
the unit file and the installed text, and the lock-clash exit code. No systemd, no phone, no bus."""
import ast
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import daemon, paths, policy, sdnotify  # noqa: E402
from sparephone.server import SingleInstance  # noqa: E402
from sparephone.service import PhoneService  # noqa: E402
from fakes import OWNER, FakeBackend  # noqa: E402

UNIT = ROOT / "systemd" / "sparephone.service"


def unit_sections(text):
    """{section: {key: value}} (the first occurrence of a key wins; comments and blank lines are skipped)."""
    out, cur = {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            cur = out.setdefault(line.strip("[]"), {})
        elif "=" in line and cur is not None:
            k, v = line.split("=", 1)
            cur.setdefault(k.strip(), v.strip())
    return out


class Receiver:
    """A datagram socket standing in for systemd's notify socket."""

    def __init__(self, name):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            self.sock.bind(name)
        except OSError:
            self.sock.close()
            raise
        self.sock.settimeout(2.0)

    def get(self):
        return self.sock.recv(4096).decode()

    def close(self):
        self.sock.close()


class TestNotify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_path_socket_gets_ready_watchdog_and_stopping(self):
        path = str(Path(self.tmp.name) / "notify")
        rx = Receiver(path)
        self.addCleanup(rx.close)
        env = {"NOTIFY_SOCKET": path}
        self.assertTrue(sdnotify.ready(env))
        self.assertTrue(sdnotify.notify("WATCHDOG=1", env))
        self.assertTrue(sdnotify.stopping(env))
        self.assertTrue(rx.get().startswith("READY=1"))
        self.assertEqual(rx.get(), "WATCHDOG=1")
        self.assertEqual(rx.get(), "STOPPING=1")

    def test_abstract_socket_name_starts_with_at(self):
        name = f"sparephone-test-{os.getpid()}-{id(self)}"
        try:
            rx = Receiver("\0" + name)
        except OSError:
            self.skipTest("abstract unix sockets are a Linux feature")
        self.addCleanup(rx.close)
        self.assertTrue(sdnotify.notify("WATCHDOG=1", {"NOTIFY_SOCKET": "@" + name}))
        self.assertEqual(rx.get(), "WATCHDOG=1")

    def test_the_leading_at_becomes_a_nul_byte(self):
        """Pins the translation on every platform (the real abstract socket above is Linux only)."""
        with mock.patch.object(sdnotify.socket, "socket") as sock:
            self.assertTrue(sdnotify.notify("WATCHDOG=1", {"NOTIFY_SOCKET": "@abc"}))
        sock.return_value.__enter__.return_value.connect.assert_called_once_with("\0abc")

    def test_without_the_variable_everything_is_a_no_op(self):
        for fn in (sdnotify.ready, sdnotify.stopping, lambda e: sdnotify.notify("WATCHDOG=1", e)):
            self.assertFalse(fn({}))
        self.assertIsNone(sdnotify.watchdog_interval({}))
        hb = sdnotify.Heartbeat(environ={})
        self.assertFalse(hb.beat())

    def test_an_unreachable_or_odd_socket_never_raises(self):
        gone = str(Path(self.tmp.name) / "nobody-listens")
        self.assertFalse(sdnotify.notify("READY=1", {"NOTIFY_SOCKET": gone}))
        self.assertFalse(sdnotify.notify("READY=1", {"NOTIFY_SOCKET": "vsock:1:2"}))

    def test_interval_is_a_third_of_watchdog_usec(self):
        env = {"NOTIFY_SOCKET": "/x", "WATCHDOG_USEC": "240000000"}
        self.assertAlmostEqual(sdnotify.watchdog_interval(env), 80.0)
        self.assertIsNone(sdnotify.watchdog_interval({"NOTIFY_SOCKET": "/x"}))
        self.assertIsNone(sdnotify.watchdog_interval({"NOTIFY_SOCKET": "/x", "WATCHDOG_USEC": "junk"}))
        self.assertIsNone(sdnotify.watchdog_interval(dict(env, WATCHDOG_PID=str(os.getpid() + 1))))
        self.assertAlmostEqual(sdnotify.watchdog_interval(dict(env, WATCHDOG_PID=str(os.getpid()))), 80.0)

    def test_heartbeat_pings_at_most_once_per_interval(self):
        path = str(Path(self.tmp.name) / "notify")
        rx = Receiver(path)
        self.addCleanup(rx.close)
        now = [100.0]
        hb = sdnotify.Heartbeat(interval=10.0, clock=lambda: now[0], environ={"NOTIFY_SOCKET": path})
        self.assertTrue(hb.beat())               # the first pass pings at once
        for t in (101.0, 105.0, 109.9):
            now[0] = t
            self.assertFalse(hb.beat())
        now[0] = 110.0
        self.assertTrue(hb.beat())
        self.assertEqual((rx.get(), rx.get()), ("WATCHDOG=1", "WATCHDOG=1"))
        rx.sock.settimeout(0.2)
        with self.assertRaises(socket.timeout):
            rx.get()


class TestWatchdogCallSite(unittest.TestCase):
    def sources(self):
        for p in sorted((ROOT / "sparephone").rglob("*.py")):
            yield p, ast.parse(p.read_text())

    def test_watchdog_text_lives_in_sdnotify_only_and_beat_is_called_only_in_the_main_loop(self):
        beats, texts = [], []
        for p, tree in self.sources():
            rel = p.relative_to(ROOT).as_posix()
            for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                for n in ast.walk(fn):
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "beat":
                        beats.append((rel, fn.name))
            for n in ast.walk(tree):
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("WATCHDOG=1"):
                    texts.append(rel)
        self.assertEqual(texts, ["sparephone/sdnotify.py"])
        self.assertEqual(beats, [("sparephone/service.py", "_call_loop")])

    def test_a_hung_poll_stops_the_pings_and_a_failing_one_does_not(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        policy.write_config(d / "c.toml", OWNER)
        svc = PhoneService(FakeBackend(), config_path=d / "c.toml", state_dir=d / "state", state_file=d / "cs.json",
                           call_poll=0.01)
        beats, release, entered = [], threading.Event(), threading.Event()
        svc.heartbeat = mock.Mock(beat=lambda: beats.append(1))
        mode = ["ok"]

        def poll():
            if mode[0] == "hang":
                entered.set()
                release.wait(5)
            elif mode[0] == "boom":
                raise RuntimeError("poll failed")
        svc.poll_calls_once = poll
        t = threading.Thread(target=svc._call_loop, daemon=True)
        t.start()
        self.addCleanup(lambda: (svc.stop.set(), release.set(), t.join(2)))
        self._until(lambda: len(beats) >= 3)
        mode[0] = "boom"
        n = len(beats)
        self._until(lambda: len(beats) >= n + 3)         # a poll that raises is caught and the loop still pings
        mode[0] = "hang"
        self.assertTrue(entered.wait(2))
        frozen = len(beats)
        threading.Event().wait(0.3)
        self.assertLessEqual(len(beats), frozen + 1)     # at most the pass that was already finishing
        stuck = len(beats)
        threading.Event().wait(0.3)
        self.assertEqual(len(beats), stuck)
        mode[0] = "ok"
        release.set()
        self._until(lambda: len(beats) > stuck)

    @staticmethod
    def _until(cond, secs=3.0):
        import time
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.01)
        raise AssertionError("condition not reached")


class TestUnitFile(unittest.TestCase):
    def check(self, text):
        u = unit_sections(text)
        svc, unit = u["Service"], u["Unit"]
        self.assertEqual(svc["Type"], "notify")
        self.assertEqual(svc["NotifyAccess"], "main")
        self.assertEqual(svc["Restart"], "on-failure")
        self.assertEqual(svc["RestartSec"], "15")
        wd = int(svc["WatchdogSec"])
        self.assertGreaterEqual(wd, 180, "the margin derived in the unit comment and docs/SERVICE.md is 175 s")
        self.assertGreaterEqual(int(unit["StartLimitIntervalSec"]), 60)
        self.assertGreaterEqual(int(unit["StartLimitBurst"]), 2)
        self.assertNotIn("StartLimitIntervalSec", svc)       # in [Service] systemd ignores it
        self.assertEqual(svc["RestartPreventExitStatus"], str(daemon.EXIT_LOCK_HELD))
        self.assertEqual(svc["LimitCORE"], "0")     # a watchdog SIGABRT must not write a core holding call data
        self.assertTrue(svc["ExecStopPost"].endswith("/bin/sparephone-guard"), svc["ExecStopPost"])
        self.assertTrue(svc["ExecStart"].endswith("/bin/sparephoned"), svc["ExecStart"])
        for k, v in (("NoNewPrivileges", "yes"), ("PrivateTmp", "yes"), ("UMask", "0077")):
            self.assertEqual(svc[k], v)
        self.assertEqual(unit["Wants"], "obex.service")
        self.assertEqual(u["Install"]["WantedBy"], "default.target")

    def test_the_unit_in_the_repo(self):
        self.check(UNIT.read_text())

    def test_the_text_install_service_writes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home, fake = Path(tmp.name) / "home", Path(tmp.name) / "bin"
        home.mkdir()
        fake.mkdir()
        (fake / "systemctl").write_text('#!/bin/sh\nexit 0\n')
        (fake / "systemctl").chmod(0o755)
        env = {"HOME": str(home), "PATH": f"{fake}:{os.environ['PATH']}"}
        done = subprocess.run([str(ROOT / "bin" / "install-service")], capture_output=True, text=True, env=env,
                              cwd=ROOT, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        installed = (home / ".config" / "systemd" / "user" / "sparephone.service").read_text()
        self.check(installed)
        self.assertEqual(installed, UNIT.read_text().replace("%h/sparephone/", f"{ROOT}/"))

    def test_the_exit_code_is_in_the_docs(self):
        text = (ROOT / "docs" / "SERVICE.md").read_text()
        self.assertIn(f"`{daemon.EXIT_LOCK_HELD}` another instance holds", text)
        self.assertIn(f"RestartPreventExitStatus={daemon.EXIT_LOCK_HELD}", text)


class TestLockClash(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.lock = d / "lock"
        for target, value in (("runtime_dir", d), ("lock_file", self.lock)):
            p = mock.patch.object(paths, target, lambda v=value: v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(daemon, "_backend_name", lambda: "dbus")
        p.start()
        self.addCleanup(p.stop)

    def test_the_code_is_75(self):
        self.assertEqual(daemon.EXIT_LOCK_HELD, 75)

    def test_a_held_lock_exits_with_the_lock_code(self):
        holder = SingleInstance(self.lock)
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        self.assertEqual(daemon.main(), daemon.EXIT_LOCK_HELD)

    def test_a_lock_held_under_the_old_name_exits_1_so_the_unit_retries(self):
        # The rename transition: the old daemon is about to stop, so this must stay a retryable failure.
        with mock.patch.object(paths, "held_locks", lambda exclude=None: ["old-lock"]):
            self.assertEqual(daemon.main(), 1)

    def test_a_bad_backend_setting_is_still_exit_1(self):
        with mock.patch.object(daemon, "_backend_name", side_effect=ValueError("bad")):
            self.assertEqual(daemon.main(), 1)


if __name__ == "__main__":
    unittest.main()
