"""Portability: the peer-uid check (a security boundary) and the runtime directory.
Real AF_UNIX sockets in temp dirs; runs on Linux and macOS."""
import os
import socket
import stat
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import earlier_names as E  # noqa: E402
from sparephone import paths, server  # noqa: E402
from sparephone.server import NOT_A_UID, peer_uid  # noqa: E402

MAC = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")


class PeerPair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "s")
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(self.path)
        self.srv.listen(1)
        self.cli = socket.socket(socket.AF_UNIX)
        self.cli.connect(self.path)
        self.conn, _ = self.srv.accept()

    def tearDown(self):
        for s in (self.conn, self.cli, self.srv):
            s.close()
        self.tmp.cleanup()


class TestPeerUid(PeerPair):
    def test_same_uid_is_accepted(self):
        self.assertEqual(peer_uid(self.conn), os.getuid())

    def test_socketpair_same_uid(self):
        a, b = socket.socketpair()
        try:
            self.assertEqual(peer_uid(a), os.getuid())
        finally:
            a.close()
            b.close()

    @unittest.skipUnless(MAC, "LOCAL_PEERCRED parsing is the macOS path")
    def test_mac_other_uid_is_not_the_owner(self):
        raw = struct.pack("IIh16I", 0, os.getuid() + 1, 1, *([0] * 16))
        with mock.patch("socket.socket.getsockopt", return_value=raw):
            self.assertEqual(peer_uid(self.conn), os.getuid() + 1)
            self.assertNotEqual(peer_uid(self.conn), os.getuid())

    @unittest.skipUnless(MAC, "LOCAL_PEERCRED parsing is the macOS path")
    def test_mac_fails_closed(self):
        good = struct.pack("IIh16I", 0, os.getuid(), 1, *([0] * 16))
        bad_version = struct.pack("IIh16I", 1, os.getuid(), 1, *([0] * 16))
        bad_groups = struct.pack("IIh16I", 0, os.getuid(), 17, *([0] * 16))
        cases = {"short": good[:20], "empty": b"", "version": bad_version, "ngroups": bad_groups}
        for name, raw in cases.items():
            with self.subTest(name), mock.patch("socket.socket.getsockopt", return_value=raw):
                self.assertEqual(peer_uid(self.conn), NOT_A_UID)
        with mock.patch("socket.socket.getsockopt", side_effect=OSError("boom")):
            self.assertEqual(peer_uid(self.conn), NOT_A_UID)

    def test_unknown_platform_fails_closed(self):
        with mock.patch.object(server.sys, "platform", "plan9"):
            self.assertEqual(peer_uid(self.conn), NOT_A_UID)

    def test_fail_closed_value_never_matches_the_owner(self):
        self.assertNotEqual(NOT_A_UID, os.getuid())

    @unittest.skipUnless(LINUX, "SO_PEERCRED is the Linux path")
    def test_linux_other_uid_and_errors(self):
        creds = struct.pack("3i", 1, os.getuid() + 1, 1)
        with mock.patch("socket.socket.getsockopt", return_value=creds):
            self.assertEqual(peer_uid(self.conn), os.getuid() + 1)
        with mock.patch("socket.socket.getsockopt", side_effect=OSError("boom")):
            with self.assertRaises(OSError):                 # unchanged Linux behavior
                peer_uid(self.conn)

    def test_handler_refuses_a_foreign_uid(self):
        """The connection handler returns without serving when the peer is not us."""
        for fake in (os.getuid() + 1, NOT_A_UID):
            h = server._Handler.__new__(server._Handler)
            h.connection = self.conn
            h.rfile = mock.Mock(__iter__=mock.Mock(side_effect=AssertionError("served a stranger")))
            with mock.patch.object(server, "peer_uid", return_value=fake):
                h.handle()                                    # returns, never reads a request


class TestRuntimeDir(unittest.TestCase):
    def env(self, **kw):
        keep = {k: v for k, v in os.environ.items()
                if k not in ("SPAREPHONE_RUNTIME", "XDG_RUNTIME_DIR")}
        keep.update(kw)
        return mock.patch.dict(os.environ, keep, clear=True)

    def test_overrides_win(self):
        with self.env(SPAREPHONE_RUNTIME="/x/y"):
            self.assertEqual(paths.runtime_dir(), Path("/x/y"))
        with self.env(XDG_RUNTIME_DIR="/x/run"):          # neither folder exists: the new name
            self.assertEqual(paths.runtime_dir(), Path("/x/run/sparephone"))
        if E.PRESENT:
            with tempfile.TemporaryDirectory() as t, self.env(XDG_RUNTIME_DIR=t):     # an earlier folder is used in place
                (Path(t) / E.DIR).mkdir()
                self.assertEqual(paths.runtime_dir(), Path(t) / E.DIR)

    def test_linux_fallback_is_unchanged(self):
        with self.env(), mock.patch.object(paths.sys, "platform", "linux"):
            old = Path(f"/run/user/{os.getuid()}/{E.DIR}")
            self.assertEqual(paths.runtime_dir(), old if old.exists() else Path(f"/run/user/{os.getuid()}/sparephone"))

    @unittest.skipUnless(MAC, "takes the macOS branch")
    def test_mac_dir_is_private_and_ours(self):
        with tempfile.TemporaryDirectory() as t, self.env(), \
                mock.patch.object(paths, "MAC_RUNTIME_PARENT", t):
            d = paths.runtime_dir()
            self.assertEqual(d.parent, Path(t))
            st = os.lstat(d)
            self.assertTrue(stat.S_ISDIR(st.st_mode))
            self.assertEqual(st.st_uid, os.getuid())
            self.assertEqual(st.st_mode & 0o077, 0)

    def test_mac_dir_refusals(self):
        """Pre-existing wrong directories are refused (temp dir stands in for /tmp)."""
        with tempfile.TemporaryDirectory() as t, self.env():
            # symlink pointing elsewhere
            other = Path(t) / "elsewhere"
            other.mkdir(mode=0o700)
            link = Path(t) / "phone-link"
            link.symlink_to(other)
            self._expect_refused(link)
            # a plain file
            f = Path(t) / "afile"
            f.write_text("x")
            self._expect_refused(f)
            # owned by someone else
            d = Path(t) / "other-owner"
            d.mkdir(mode=0o700)
            real_lstat = os.lstat

            def fake_lstat(p, *a, **k):
                r = real_lstat(p, *a, **k)
                if os.fspath(p) == os.fspath(d):
                    return os.stat_result((r.st_mode, r.st_ino, r.st_dev, r.st_nlink, os.getuid() + 1,
                                           r.st_gid, r.st_size, r.st_atime, r.st_mtime, r.st_ctime))
                return r
            with mock.patch.object(paths.os, "lstat", fake_lstat):
                self._expect_refused(d)
            # ours but loose: tightened, then accepted
            loose = Path(t) / "loose"
            loose.mkdir(mode=0o755)
            os.chmod(loose, 0o755)
            self.assertEqual(self._run(loose), loose)
            self.assertEqual(os.lstat(loose).st_mode & 0o077, 0)

    def _run(self, path):
        """Run the mac runtime-dir function against `path` (parent dir + name)."""
        path = Path(path)
        return paths._private_mac_runtime_dir(path)          # the caller names the folder; this checks and creates it

    def _expect_refused(self, path):
        with self.assertRaises((RuntimeError, OSError)):
            self._run(path)

    def test_every_socket_path_fits_the_macos_limit(self):
        """AF_UNIX sun_path is 104 bytes on macOS including the NUL, for any
        uid (up to 10 digits) and a 32-character user name."""
        longest_uid = 2 ** 32 - 1
        longer = max(("sparephone", E.DIR), key=len)           # the longer of the names: the bound for both
        base = Path("/tmp") / f"{longer}-{longest_uid}"
        user_dir = Path("/Users") / ("u" * 32)            # a home-based layout would also fit
        names = ["control.sock", "audio-rx.sock", "audio-tx.sock"]
        worst = max(len(os.fsencode(base / n)) for n in names) + 1
        self.assertLess(worst, 105)
        self.assertLessEqual(len(os.fsencode(user_dir / f"Library/Caches/{longer}" / max(names, key=len))) + 1, 104)
        # and the real thing on this machine, when it takes the macOS branch
        if MAC:
            with tempfile.TemporaryDirectory(dir="/tmp") as t, \
                    mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                                 if k not in ("SPAREPHONE_RUNTIME", "XDG_RUNTIME_DIR")}, clear=True), \
                    mock.patch.object(paths, "MAC_RUNTIME_PARENT", t):
                for p in (paths.control_socket(), paths.audio_rx_socket(), paths.audio_tx_socket()):
                    self.assertLess(len(os.fsencode(p)) + 1, 105)

    def test_ensure_private_dir_unchanged(self):
        with tempfile.TemporaryDirectory() as t:
            d = paths.ensure_private_dir(Path(t) / "a" / "b")
            self.assertEqual(os.lstat(d).st_mode & 0o777, 0o700)


class TestLockKeepFresh(unittest.TestCase):
    def acquire(self, platform):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        lock = server.SingleInstance(Path(t.name) / "l.lock")
        self.addCleanup(lambda: lock.fd is not None and os.close(lock.fd))
        with mock.patch.object(server.sys, "platform", platform), \
                mock.patch.object(server.SingleInstance, "KEEP_FRESH_SECONDS", 0.05):
            self.assertTrue(lock.acquire())
        os.utime(lock.path, (1, 1))                      # as if untouched for decades
        return lock

    def test_mac_lock_file_is_kept_fresh_against_the_tmp_cleaner(self):
        lock = self.acquire("darwin")
        for _ in range(100):
            if os.stat(lock.path).st_mtime > 1000:
                break
            time.sleep(0.05)
        self.assertGreater(os.stat(lock.path).st_mtime, 1000)

    def test_linux_starts_no_keepalive(self):
        lock = self.acquire("linux")
        time.sleep(0.3)
        self.assertEqual(os.stat(lock.path).st_mtime, 1)


class TestGuardCleanupPlatform(unittest.TestCase):
    def test_non_linux_never_imports_backend_dbus_or_reports_failure(self):
        from sparephone import guard
        with tempfile.TemporaryDirectory() as t, \
                mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": t}), \
                mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.dict(sys.modules, {"sparephone.backend_dbus": None}):
            actions = guard.cleanup(Path(t) / "none.json")       # None entry: an import would raise
        self.assertFalse([a for a in actions if "failed" in a], actions)

    def test_non_linux_with_an_owned_call_in_the_state_file_says_so_and_clears_it(self):
        """0.8: a call found at startup is never touched on this platform, and the stale file does not stay
        forever behind an ImportError that was reported as a guard error."""
        import json
        from sparephone import guard
        state = {"t": time.time(), "owned_path": "/bumble/c1", "number": "+12065550100", "direction": "outgoing"}
        with tempfile.TemporaryDirectory() as t, \
                mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": t}), \
                mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.dict(sys.modules, {"dbus": None, "sparephone.backend_dbus": None}):
            f = Path(t) / "call-state.json"
            f.write_text(json.dumps(state))
            self.assertEqual(guard._end_calls(state), (
                ["a previous run owned a call; on this platform a call found at startup is never touched"], True))
            actions = guard.cleanup(f)
            self.assertFalse(f.exists())
        self.assertFalse([a for a in actions if "guard error" in a or "keeping" in a], actions)

    def test_linux_still_goes_to_the_live_reader(self):
        """The non-Linux branch must not change the Linux path: the live D-Bus reader is still what runs."""
        from sparephone import guard
        state = {"t": time.time(), "owned_path": "/c1", "number": "+12065550100"}
        with mock.patch.object(guard.sys, "platform", "linux"), \
                mock.patch.object(guard, "_end_calls_live", return_value=(["x"], True)) as live:
            self.assertEqual(guard._end_calls(state), (["x"], True))
        live.assert_called_once()


if __name__ == "__main__":
    unittest.main()
