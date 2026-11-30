"""sparephone.macbt.faultinject: the armed, one-shot USB-fault trigger (work package 7). Real Unix socket in a temp dir."""
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import faultinject as F  # noqa: E402


class InjectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "fault-inject.sock")
        self.fired, self.why, self.peer = [], None, None
        self.inj = F.FaultInjector(self.path, lambda: self.why, lambda: self.fired.append(1),
                                   peer_uid=lambda s: os.getuid() if self.peer is None else self.peer)
        self.inj.start()
        self.addCleanup(self.inj.close)

    def ask(self, word=b"INJECT\n"):
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(3)
        c.connect(self.path)
        try:
            c.sendall(word)
            try:
                return c.recv(100)
            except ConnectionResetError:
                # Linux resets a peer whose unread bytes were dropped at close; macOS reports end of
                # file. Both mean "closed without an answer".
                return b""
        finally:
            c.close()

    def test_a_confirmed_request_with_a_call_fires_once_and_closes_the_socket(self):
        self.assertEqual(self.ask(), b"OK\n")
        end = time.monotonic() + 3
        while not self.fired and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(self.fired, [1])
        self.assertFalse(os.path.exists(self.path))
        with self.assertRaises(OSError):
            self.ask()
        self.assertEqual(self.fired, [1])

    def test_no_call_means_refused_and_nothing_fires(self):
        self.why = "no owned call with audio"
        self.assertTrue(self.ask().startswith(b"REFUSED no owned call"))
        self.assertEqual(self.fired, [])
        self.why = None
        self.assertEqual(self.ask(), b"OK\n")

    def test_a_wrong_word_is_refused(self):
        self.assertTrue(self.ask(b"hello\n").startswith(b"REFUSED"))
        self.assertEqual(self.fired, [])

    def test_a_foreign_user_is_closed_without_an_answer(self):
        self.peer = os.getuid() + 1
        self.assertEqual(self.ask(), b"")
        self.assertEqual(self.fired, [])
        self.assertEqual(self.inj.refused, 1)

    def test_the_socket_is_private(self):
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")


if __name__ == "__main__":
    unittest.main()
