"""sparephone.macbt.pcmsock: the two audio sockets, same contract as Linux (work package 3).

Real Unix sockets in a temporary directory, no Bumble, no radio. `peer_uid` is stubbed where a foreign user is
needed. Run with: /opt/homebrew/bin/python3 -B -m unittest tests.unit.test_macbt_pcmsock
"""
import ast
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pcmsock  # noqa: E402

FRAME = 640


def wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            return False
        time.sleep(0.005)
    return True


class SockRig(unittest.TestCase):
    peer = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rx_path = os.path.join(self.tmp.name, "audio-rx.sock")
        self.tx_path = os.path.join(self.tmp.name, "audio-tx.sock")
        self.speech = []
        self.uid = os.getuid()
        self.socks = pcmsock.AudioSockets(self.rx_path, self.tx_path, self.speech.append,
                                          peer_uid=lambda s: self.peer if self.peer is not None else os.getuid())
        self.socks.start()
        self.addCleanup(self.socks.close)

    def connect(self, path):
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(2)
        c.connect(path)
        self.addCleanup(c.close)
        return c

    def counter(self, name):
        return self.socks.counters()[name]


class LifecycleTests(SockRig):
    def test_both_paths_exist_with_mode_0600_and_close_removes_both(self):
        for path in (self.rx_path, self.tx_path):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        client = self.connect(self.rx_path)
        self.socks.close()
        self.assertFalse(os.path.exists(self.rx_path) or os.path.exists(self.tx_path))
        try:
            got = client.recv(10)
        except ConnectionResetError:        # Linux resets where macOS reports end of file: closed either way
            got = b""
        self.assertEqual(got, b"", "a closed bridge closes every client")
        self.socks.close()                                        # idempotent

    def test_a_second_instance_replaces_stale_paths(self):
        self.socks.close()
        again = pcmsock.AudioSockets(self.rx_path, self.tx_path, lambda d: None)
        again.start()
        self.addCleanup(again.close)
        self.assertTrue(os.path.exists(self.rx_path))


class ReceiveTests(SockRig):
    def test_every_client_gets_whole_frames(self):
        a, b = self.connect(self.rx_path), self.connect(self.rx_path)
        self.assertTrue(wait_for(lambda: self.counter("rx_clients") == 2))
        frames = [bytes([i]) * FRAME for i in range(5)]
        for f in frames:
            self.socks.broadcast(f)
        for c in (a, b):
            got = b""
            while len(got) < 5 * FRAME:
                got += c.recv(5 * FRAME)
            self.assertEqual(got, b"".join(frames))

    def test_a_foreign_user_is_closed_at_once_and_counted(self):
        self.peer = os.getuid() + 1
        c = self.connect(self.rx_path)
        self.assertEqual(c.recv(10), b"")
        self.assertTrue(wait_for(lambda: self.counter("peer_refused") == 1))
        self.assertEqual(self.counter("rx_clients"), 0)

    def test_a_reader_that_never_reads_loses_frames_and_never_blocks_the_pump(self):
        stuck, live = self.connect(self.rx_path), self.connect(self.rx_path)
        self.assertTrue(wait_for(lambda: self.counter("rx_clients") == 2))
        received = bytearray()
        stop = threading.Event()

        def reader():
            live.settimeout(0.05)
            while not stop.is_set():
                try:
                    received.extend(live.recv(65536))
                except OSError:
                    pass
        t = threading.Thread(target=reader)
        t.start()
        start = time.monotonic()
        for i in range(2000):                                      # 40 s of audio at 20 ms
            self.socks.broadcast(bytes([i % 251]) * FRAME)
            if i % 50 == 0:
                time.sleep(0.002)
        self.assertLess(time.monotonic() - start, 3.0, "a stalled client must never make the pump wait")
        self.assertTrue(wait_for(lambda: len(received) >= 1500 * FRAME, 3))
        stop.set()
        t.join()
        self.assertGreater(self.counter("rx_frames_dropped"), 0)
        self.assertEqual(len(received) % FRAME, 0)
        self.assertEqual(self.counter("rx_clients"), 2, "a stalled reader keeps its place; it just loses frames")
        stuck.close()

    def test_a_partial_send_closes_that_reader_and_never_cuts_a_frame_for_anyone(self):
        class Partial:
            def __init__(self):
                self.got, self.closed = bytearray(), False

            def send(self, data):
                take = 101 if not self.got else len(data)
                self.got += data[:take]
                return take

            def close(self):
                self.closed = True

            def setblocking(self, flag):
                pass

        sock, good = Partial(), self.connect(self.rx_path)
        self.assertTrue(wait_for(lambda: self.counter("rx_clients") == 1))
        self.socks.add_rx_client(sock)
        for i in range(4):
            self.socks.broadcast(bytes([i + 1]) * FRAME)
        self.assertTrue(sock.closed)
        self.assertEqual(self.counter("rx_clients_cut"), 1)
        self.assertEqual(self.counter("rx_clients"), 1, "the other reader is untouched")
        got = b""
        while len(got) < 4 * FRAME:
            got += good.recv(4 * FRAME)
        self.assertEqual(got, b"".join(bytes([i + 1]) * FRAME for i in range(4)))

    def test_a_dead_client_is_removed_on_its_next_send(self):
        c = self.connect(self.rx_path)
        self.assertTrue(wait_for(lambda: self.counter("rx_clients") == 1))
        c.close()
        for _ in range(20):
            self.socks.broadcast(b"\x00" * FRAME)
            time.sleep(0.005)
        self.assertTrue(wait_for(lambda: self.counter("rx_clients") == 0))


class TransmitTests(SockRig):
    def test_one_writer_at_a_time_a_second_is_closed_at_once_and_counted(self):
        first = self.connect(self.tx_path)
        first.sendall(b"\x01\x00" * 10)
        self.assertTrue(wait_for(lambda: b"".join(self.speech) == b"\x01\x00" * 10))
        second = self.connect(self.tx_path)
        self.assertEqual(second.recv(10), b"")
        self.assertTrue(wait_for(lambda: self.counter("tx_refused") == 1))
        first.sendall(b"\x02\x00")
        self.assertTrue(wait_for(lambda: b"".join(self.speech).endswith(b"\x02\x00")))
        self.assertEqual(self.counter("peer_refused"), 0, "a second writer is not a foreign user")

    def test_a_new_writer_is_served_after_the_first_leaves(self):
        first = self.connect(self.tx_path)
        first.sendall(b"ab")
        first.close()
        self.assertTrue(wait_for(lambda: self.counter("tx_writer") is False))
        second = self.connect(self.tx_path)
        second.sendall(b"cd")
        self.assertTrue(wait_for(lambda: b"".join(self.speech) == b"abcd"))

    def test_a_foreign_user_is_closed_at_once_and_counted(self):
        self.peer = os.getuid() + 1
        c = self.connect(self.tx_path)
        self.assertEqual(c.recv(10), b"")
        c.close()
        self.assertTrue(wait_for(lambda: self.counter("peer_refused") == 1))
        self.assertEqual(self.speech, [])

    def test_a_writer_pushing_two_seconds_at_once_never_waits_200_ms(self):
        c = self.connect(self.tx_path)
        c.settimeout(0.2)
        start = time.monotonic()
        c.sendall(b"\x01\x00" * 16000)                             # 2 s of 16 kHz speech
        self.assertLess(time.monotonic() - start, 0.2)
        self.assertTrue(wait_for(lambda: sum(len(d) for d in self.speech) == 32000))

    def test_a_writer_faster_than_real_time_is_slowed_and_loses_nothing(self):
        """Design review S1: unbounded CPU in the resampler ended the phone link. Fake clock: 10 s of speech written
        at once must cost at least (10 s - the 1 s burst) / 2x of waiting, and every byte still arrives."""
        clock = {"t": 0.0}
        socks = pcmsock.AudioSockets(os.path.join(self.tmp.name, "r2"), os.path.join(self.tmp.name, "t2"),
                                     self.speech.append, mono=lambda: clock["t"],
                                     sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
        socks.start()
        self.addCleanup(socks.close)
        c = self.connect(os.path.join(self.tmp.name, "t2"))
        total = 320000                                             # 10 s of 16 kHz speech
        c.sendall(b"\x01\x00" * (total // 2))
        self.assertTrue(wait_for(lambda: sum(len(d) for d in self.speech) == total, 5.0))
        self.assertGreaterEqual(clock["t"], (total - pcmsock.TX_BURST) / pcmsock.TX_RATE * 0.95)
        self.assertGreater(socks.counters()["tx_throttled"], 0)

    def test_a_flush_discards_what_was_sent_but_not_yet_read_and_keeps_what_comes_after(self):
        """The throttle leaves up to about two seconds in the socket buffer; a flush must not let it play afterwards, and
        speech the writer sends after the flush must arrive untouched."""
        release, sleeping = threading.Event(), threading.Event()

        def sleep(_s):
            sleeping.set()
            release.wait(5)
        got = []
        socks = pcmsock.AudioSockets(os.path.join(self.tmp.name, "r4"), os.path.join(self.tmp.name, "t4"),
                                     got.append, mono=lambda: 0.0, sleep=sleep)
        socks.start()
        self.addCleanup(socks.close)
        c = self.connect(os.path.join(self.tmp.name, "t4"))
        c.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
        c.sendall(b"\x01\x00" * 30000)                              # 60000 bytes: past the one second burst
        self.assertTrue(sleeping.wait(3), "the reader never reached its throttle")
        self.assertEqual(sum(len(d) for d in got), 33280)           # thirteen reads, then the debt
        socks.flush_tx()
        self.assertTrue(wait_for(lambda: True))
        release.set()
        c.sendall(b"\x09\x00" * 320)                                # new speech after the flush
        self.assertTrue(wait_for(lambda: b"".join(got).endswith(b"\x09\x00" * 320)))
        time.sleep(0.2)
        data = b"".join(got)
        self.assertEqual(len(data), 33280 + 640, "the unread part of the old speech must be discarded")
        self.assertEqual(data[33280:], b"\x09\x00" * 320)
        self.assertGreater(socks.counters()["tx_drained_bytes"], 20000)

    def test_a_flush_with_nothing_unread_discards_nothing(self):
        c = self.connect(self.tx_path)
        c.sendall(b"ab")
        self.assertTrue(wait_for(lambda: self.speech))
        self.socks.flush_tx()
        c.sendall(b"cd")
        self.assertTrue(wait_for(lambda: b"".join(self.speech) == b"abcd"))
        self.assertEqual(self.counter("tx_drained_bytes"), 0)

    def test_a_writer_at_real_time_is_never_slowed(self):
        clock = {"t": 0.0}
        socks = pcmsock.AudioSockets(os.path.join(self.tmp.name, "r3"), os.path.join(self.tmp.name, "t3"),
                                     self.speech.append, mono=lambda: clock["t"],
                                     sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
        socks.start()
        self.addCleanup(socks.close)
        c = self.connect(os.path.join(self.tmp.name, "t3"))
        for i in range(50):                                        # 50 frames of 20 ms, each after its time has passed
            clock["t"] += 0.02
            c.sendall(b"\x01\x00" * 320)
            self.assertTrue(wait_for(lambda: sum(len(d) for d in self.speech) >= (i + 1) * 640, 2.0))
        self.assertEqual(socks.counters()["tx_throttled"], 0)

    def test_an_odd_trailing_byte_is_carried_within_one_writer_never_into_the_next(self):
        first = self.connect(self.tx_path)
        first.sendall(b"\x01\x00\x02")
        self.assertTrue(wait_for(lambda: b"".join(self.speech) == b"\x01\x00"))
        first.close()
        self.assertTrue(wait_for(lambda: self.counter("tx_writer") is False))
        second = self.connect(self.tx_path)
        second.sendall(b"\x03\x00")
        self.assertTrue(wait_for(lambda: b"".join(self.speech) == b"\x01\x00\x03\x00"))
        self.assertTrue(all(len(d) % 2 == 0 for d in self.speech))

    def test_close_ends_the_served_writer(self):
        c = self.connect(self.tx_path)
        c.sendall(b"ab")
        self.assertTrue(wait_for(lambda: self.speech))
        self.socks.close()
        self.assertTrue(wait_for(lambda: self._eof(c)))

    @staticmethod
    def _eof(c):
        try:
            c.sendall(b"zz")
            return False
        except OSError:
            return True


class ThreadTests(unittest.TestCase):
    def test_every_thread_ends_after_close_over_several_cycles(self):
        base = {t.ident for t in threading.enumerate()}
        for _ in range(4):
            with tempfile.TemporaryDirectory() as tmp:
                socks = pcmsock.AudioSockets(os.path.join(tmp, "rx"), os.path.join(tmp, "tx"), lambda d: None)
                socks.start()
                w = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                w.connect(os.path.join(tmp, "tx"))
                w.sendall(b"ab")
                r = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                r.connect(os.path.join(tmp, "rx"))
                time.sleep(0.05)
                socks.close()
                w.close()
                r.close()
        self.assertTrue(wait_for(lambda: not [t for t in threading.enumerate()
                                              if t.ident not in base and t.name.startswith("audio-")], 3.0),
                        [t.name for t in threading.enumerate()])


class SourceScanTests(unittest.TestCase):
    """Narrower than the strict scan on pcm.py and bridge.py: this module binds sockets, so it may use os.getuid and
    os.unlink and bind_private_unix, and nothing else that touches files."""
    ALLOWED_OS = {"getuid", "unlink", "fspath"}
    BANNED_MODULES = {"tempfile", "wave", "pathlib", "shutil", "io", "glob", "sqlite3", "pickle", "logging.handlers"}
    BANNED_CALLS = {"open", "print", "exec", "eval", "__import__"}

    def test_the_socket_module_touches_no_file(self):
        tree = ast.parse((ROOT / "sparephone" / "macbt" / "pcmsock.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.assertNotIn(a.name, self.BANNED_MODULES)
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn(node.module or "", self.BANNED_MODULES)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, self.BANNED_CALLS)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
                self.assertIn(node.attr, self.ALLOWED_OS)


if __name__ == "__main__":
    unittest.main()
