"""sparephone.macbt.qos: best-effort user-interactive scheduling for the audio threads only."""
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pcmsock, qos  # noqa: E402


class QosTests(unittest.TestCase):
    def setUp(self):
        qos._reset_for_tests()

    def test_success_asks_for_the_user_interactive_class_and_is_counted(self):
        calls = []
        self.assertTrue(qos.set_audio_qos(lambda cls, rel: calls.append((cls, rel)) or 0))
        self.assertEqual(calls, [(0x21, 0)])
        status = qos.status()
        self.assertEqual((status["requested"], status["applied"], status["failed"], status["effective"]), (1, 1, 0, True))

    def test_a_failure_is_logged_once_with_fixed_text_counted_and_never_raised(self):
        with self.assertLogs("sparephone.macbt", "WARNING") as logs:
            self.assertFalse(qos.set_audio_qos(lambda cls, rel: 22))
        self.assertEqual([r.getMessage() for r in logs.records], [qos.FAILED_TEXT])
        with self.assertNoLogs("sparephone.macbt", "WARNING"):
            self.assertFalse(qos.set_audio_qos(lambda cls, rel: (_ for _ in ()).throw(OSError("boom"))))
        status = qos.status()
        self.assertEqual((status["failed"], status["applied"], status["effective"]), (2, 0, False))

    def test_a_platform_without_the_call_counts_unsupported_and_is_quiet(self):
        with mock.patch.object(qos, "_default_setter", lambda: None), self.assertNoLogs("sparephone.macbt", "WARNING"):
            self.assertFalse(qos.set_audio_qos())
        self.assertEqual(qos.status()["unsupported"], 1)
        self.assertFalse(qos.status()["effective"])

    def test_the_real_call_never_raises_on_this_machine(self):
        out = []
        t = threading.Thread(target=lambda: out.append(qos.set_audio_qos()))
        t.start()
        t.join()
        self.assertEqual(len(out), 1)
        self.assertEqual(qos.status()["requested"], 1)


class OnlyTheAudioThreadsTests(unittest.TestCase):
    def test_the_socket_threads_ask_and_the_caller_never_does(self):
        names = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(qos, "set_audio_qos", lambda *a: names.append(threading.current_thread().name) or True):
            socks = pcmsock.AudioSockets(os.path.join(tmp, "rx"), os.path.join(tmp, "tx"), lambda d: None)
            socks.start()
            try:
                c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                c.connect(os.path.join(tmp, "tx"))
                c.sendall(b"ab")
                end = time.monotonic() + 3
                while "audio-tx" not in names and time.monotonic() < end:
                    time.sleep(0.01)
                c.close()
            finally:
                socks.close()
        self.assertIn("audio-rx-accept", names)
        self.assertIn("audio-tx-accept", names)
        self.assertIn("audio-tx", names)
        self.assertNotIn(threading.main_thread().name, names)


if __name__ == "__main__":
    unittest.main()
