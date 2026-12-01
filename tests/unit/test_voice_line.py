"""ServiceLine against a stand-in for the phone service's audio sockets and control socket (temp dir)."""
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sparephone import client  # noqa: E402
from sparephone.voice import audio, line  # noqa: E402


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


class FakeService:
    def __init__(self, tmp):
        os.environ["SPAREPHONE_RUNTIME"] = tmp
        self.ops = []
        self.args = []
        self.call = {"call_id": "c1", "state": "active", "audio": True}
        self.rx_conn = self.tx_conn = None
        self.tx_data = bytearray()
        self.socks = {}
        for name in ("audio-rx.sock", "audio-tx.sock"):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(os.path.join(tmp, name))
            s.listen(1)
            self.socks[name] = s

    def accept(self):
        self.rx_conn, _ = self.socks["audio-rx.sock"].accept()
        self.tx_conn, _ = self.socks["audio-tx.sock"].accept()
        threading.Thread(target=self._drain_tx, daemon=True).start()

    def _drain_tx(self):
        try:
            while True:
                d = self.tx_conn.recv(65536)
                if not d:
                    return
                self.tx_data += d
        except OSError:
            return

    def request(self, op, args=None, timeout=0):
        self.ops.append(op)
        self.args.append((op, args))
        if op == "status":
            return {"status": "ok", "call": self.call}
        return {"status": "ok"}

    def close(self):
        for s in self.socks.values():
            s.close()
        for c in (self.rx_conn, self.tx_conn):
            if c:
                c.close()


class TestServiceLine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vl")
        self.svc = FakeService(self.tmp)
        t = threading.Thread(target=self.svc.accept)
        t.start()
        self.line = line.ServiceLine("c1", request=self.svc.request, status_every_s=0.02, probe_s=0.02,
                                     audio_gone_s=0.3)
        t.join()

    def tearDown(self):
        self.line.close()
        self.svc.close()
        os.environ.pop("SPAREPHONE_RUNTIME", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_frames_are_cut_at_640_bytes_across_partial_reads(self):
        self.svc.rx_conn.sendall(b"\x01" * 1000)
        got = []
        self.assertTrue(wait_for(lambda: (got.extend(self.line.read_frames()), bool(got))[1]))
        self.assertEqual([len(f) for f in got], [audio.FRAME_BYTES])
        self.svc.rx_conn.sendall(b"\x02" * 280)         # completes the second frame
        self.assertTrue(wait_for(lambda: (got.extend(self.line.read_frames()), len(got) == 2)[1]))
        self.assertEqual(got[1], b"\x01" * 360 + b"\x02" * 280)

    def test_write_goes_to_the_tx_socket(self):
        self.line.write(b"\x07" * audio.FRAME_BYTES)
        self.assertTrue(wait_for(lambda: len(self.svc.tx_data) == audio.FRAME_BYTES))

    def test_flush_and_hangup_are_control_ops_off_the_audio_thread(self):
        self.line.flush()
        self.line.hangup()
        self.assertTrue(wait_for(lambda: "audio_flush" in self.svc.ops and "hangup" in self.svc.ops))
        ops = {op: a for op, a in self.svc.args if op in ("audio_flush", "hangup")}
        self.assertEqual(ops, {"audio_flush": {"call_id": "c1"}, "hangup": {"call_id": "c1"}})

    def test_audio_socket_closing_means_the_line_is_closed(self):
        self.assertFalse(self.line.closed())
        self.svc.rx_conn.close()
        self.assertTrue(wait_for(lambda: (self.line.read_frames(), self.line.closed())[1]))

    def test_the_call_ending_closes_the_line_after_two_checks(self):
        self.svc.call = None
        self.assertTrue(wait_for(self.line.closed))

    def test_a_different_call_is_not_followed(self):
        """After the call ends a new one may start: this line must not adopt it or end it."""
        self.svc.call = {"call_id": "c2", "state": "active", "audio": True}
        self.assertTrue(wait_for(self.line.closed))

    def test_a_call_that_is_no_longer_active_closes_the_line(self):
        self.svc.call = {"call_id": "c1", "state": "disconnected", "audio": False}
        self.assertTrue(wait_for(self.line.closed))


class TestStaleAudio(unittest.TestCase):
    """A1: a stalled reader must not be handed seconds of old audio."""

    def setUp(self):
        TestServiceLine.setUp(self)

    tearDown = TestServiceLine.tearDown

    def stall(self, nbytes, tag):
        """What a stalled reader finds: bytes already read off the socket into the line's buffer in one step
        (a unix socket here holds only a few KB, so the 3 s queue is put in the buffer directly)."""
        self.line._buf += bytes([tag]) * nbytes

    def send(self, nbytes, tag):
        self.svc.rx_conn.sendall(bytes([tag]) * nbytes)
        time.sleep(0.05)

    def test_a_backlog_keeps_only_the_newest_frames_and_counts_the_rest(self):
        old = 106880 // audio.FRAME_BYTES * audio.FRAME_BYTES          # the service's whole queue
        self.stall(old, 1)
        self.send(5 * audio.FRAME_BYTES, 2)
        frames = self.line.read_frames()
        self.assertEqual(len(frames), 300 // audio.FRAME_MS)            # the default keep
        self.assertTrue(all(f == b"\x02" * audio.FRAME_BYTES for f in frames[-5:]), "the newest audio is kept")
        self.assertEqual(self.line.stale_events, 1)
        total_ms = audio.pcm_ms(old + 5 * audio.FRAME_BYTES)
        self.assertEqual(self.line.stale_dropped_ms, total_ms - 300)

    def test_a_normal_burst_is_not_touched(self):
        self.send(10 * audio.FRAME_BYTES, 3)                            # 200 ms: an ordinary hiccup
        self.assertEqual(len(self.line.read_frames()), 10)
        self.assertEqual((self.line.stale_events, self.line.stale_dropped_ms), (0, 0))

    def test_frame_alignment_survives_a_drop(self):
        self.stall(62 * audio.FRAME_BYTES + 100, 4)                                  # not a whole number of frames
        frames = self.line.read_frames()
        self.assertTrue(all(len(f) == audio.FRAME_BYTES for f in frames))
        self.send(audio.FRAME_BYTES - 100, 5)                           # completes the pending partial frame
        nxt = self.line.read_frames()
        self.assertEqual(nxt[0], b"\x04" * 100 + b"\x05" * (audio.FRAME_BYTES - 100))

    def test_the_drop_is_logged_once_without_audio_content(self):
        self.stall(60000, 9)
        with self.assertLogs("sparephone.voice", level="WARNING") as cm:
            self.line.read_frames()
        self.assertEqual(len(cm.output), 1)
        self.assertIn("dropped_ms=", cm.output[0])

    def test_the_session_stats_expose_the_counter(self):
        from sparephone.voice.session import CallSession
        stats = lambda: CallSession.stats(type("S", (), {"line": self.line})())
        self.assertEqual(stats(), {"stale_audio_dropped_ms": 0, "stale_audio_events": 0, "detaches": 0, "end_calls_suppressed": 0,
                                   "own_echoes": 0, "tts_sentences": 0, "tts_first_audio_ms_median": 0, "tts_first_audio_ms_max": 0})
        self.stall(60000, 9)
        self.line.read_frames()
        self.assertEqual(stats()["stale_audio_events"], 1)
        self.assertGreater(stats()["stale_audio_dropped_ms"], 0)


class TestAudioFlap(unittest.TestCase):
    """A2: call.audio dropping alone for a moment must not end the line."""

    def setUp(self):
        TestServiceLine.setUp(self)

    tearDown = TestServiceLine.tearDown

    def test_audio_false_alone_does_not_end_the_line_within_the_grace(self):
        self.svc.call = {"call_id": "c1", "state": "active", "audio": False}
        time.sleep(0.15)                                  # many 0.02 s checks, under audio_gone_s (0.3)
        self.assertFalse(self.line.closed())

    def test_audio_back_resets_the_timer(self):
        self.svc.call = {"call_id": "c1", "state": "active", "audio": False}
        time.sleep(0.2)
        self.svc.call = {"call_id": "c1", "state": "active", "audio": True}
        time.sleep(0.2)
        self.svc.call = {"call_id": "c1", "state": "active", "audio": False}
        time.sleep(0.2)                                   # 0.4 s of false in total, never 0.3 in a row
        self.assertFalse(self.line.closed())

    def test_audio_false_for_the_whole_grace_ends_the_line(self):
        self.svc.call = {"call_id": "c1", "state": "active", "audio": False}
        self.assertTrue(wait_for(self.line.closed, timeout=2.0))

    def test_a_gone_call_still_ends_at_two_misses_not_after_the_grace(self):
        self.svc.call = None
        t0 = time.monotonic()
        self.assertTrue(wait_for(self.line.closed, timeout=2.0))
        self.assertLess(time.monotonic() - t0, 0.25)


class TestDetach(unittest.TestCase):
    """The service stops its audio when a call it does not own becomes the active one (ours is held): the sockets
    are unlinked and the audio-rx clients closed; when ours is active again it builds new audio with new sockets.
    The call id is the same throughout and call.audio is false in between."""
    BOUND = 30.0
    HELD = {"call_id": "c1", "state": "held", "audio": False}
    BACK = {"call_id": "c1", "state": "active", "audio": True}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vl")
        self.svc = FakeService(self.tmp)
        t = threading.Thread(target=self.svc.accept)
        t.start()
        self.line = line.ServiceLine("c1", request=self.svc.request, status_every_s=0.02, probe_s=0.02,
                                     audio_gone_s=5.0, detach_max_s=self.BOUND)
        t.join()

    tearDown = TestServiceLine.tearDown

    def detach(self, call=None):
        self.svc.call = call or self.HELD
        self.svc.rx_conn.close()
        self.svc.tx_conn.close()
        return wait_for(lambda: (self.line.read_frames(), self.line.detached)[1])

    def test_end_of_stream_while_the_same_call_is_held_is_a_detach_not_a_hangup(self):
        self.assertTrue(self.detach())
        self.assertFalse(self.line.closed())

    def test_wait_on_a_detached_line_sleeps_instead_of_raising(self):
        """Seen on a real call: the service stopped its audio, the line detached (both sockets closed) and
        the caller's next wait() raised ValueError on the closed socket, crashing the pager mid-call."""
        self.assertTrue(self.detach())
        t0 = time.monotonic()
        for _ in range(3):
            self.line.wait(0.02)
        self.assertGreaterEqual(time.monotonic() - t0, 0.05)
        self.assertFalse(self.line.closed())

    def test_end_of_stream_while_active_with_audio_false_is_a_detach_too(self):
        self.assertTrue(self.detach({"call_id": "c1", "state": "active", "audio": False}))
        self.assertFalse(self.line.closed())

    def test_reattach_reconnects_both_sockets_and_drops_stale_audio(self):
        self.assertTrue(self.detach())
        self.line._buf = b"\x09" * 300                      # a partial frame from before the gap
        self.svc.call = self.BACK
        t = threading.Thread(target=self.svc.accept)
        t.start()
        self.assertTrue(wait_for(lambda: not self.line.detached))
        t.join()
        self.assertEqual(self.line.detach_count, 1)
        self.svc.rx_conn.sendall(b"\x03" * audio.FRAME_BYTES)
        got = []
        self.assertTrue(wait_for(lambda: (got.extend(self.line.read_frames()), bool(got))[1]))
        self.assertEqual(got, [b"\x03" * audio.FRAME_BYTES])
        self.line.write(b"\x07" * audio.FRAME_BYTES)
        self.assertTrue(wait_for(lambda: audio.FRAME_BYTES in (len(self.svc.tx_data),)))
        self.assertFalse(self.line.closed())

    def test_nothing_is_written_to_tx_while_detached(self):
        self.assertTrue(self.detach())
        before = len(self.svc.tx_data)
        for _ in range(5):
            self.line.write(b"\x07" * audio.FRAME_BYTES)
        time.sleep(0.1)
        self.assertEqual(len(self.svc.tx_data), before)
        self.assertFalse(self.line.closed(), "a refused write must not end the line either")

    def test_the_call_going_away_while_detached_ends_the_line(self):
        self.assertTrue(self.detach())
        self.svc.call = None
        self.assertTrue(wait_for(self.line.closed, timeout=2.0))

    def test_another_call_id_while_detached_ends_the_line(self):
        self.assertTrue(self.detach())
        self.svc.call = {"call_id": "c2", "state": "active", "audio": True}
        self.assertTrue(wait_for(self.line.closed, timeout=2.0))

    def test_end_of_stream_with_the_call_really_gone_ends_at_once(self):
        self.svc.call = None
        self.svc.rx_conn.close()
        t0 = time.monotonic()
        self.assertTrue(wait_for(lambda: (self.line.read_frames(), self.line.closed())[1], timeout=2.0))
        self.assertEqual(self.line.detach_count, 0)
        self.assertFalse(self.line.detached)
        self.assertLess(time.monotonic() - t0, 0.5)


class TestHeldWithoutEndOfStream(TestDetach):
    """A person pressed hold on the handset: our call is held, nothing else is active, the service does not detach
    (no end-of-stream). That is a pause too, not a hang-up after audio_gone_s."""
    BOUND = 30.0

    def hold(self):
        self.svc.call = self.HELD
        return wait_for(lambda: self.line.detached, timeout=2.0)

    def test_held_does_not_end_the_line_within_audio_gone_s(self):
        self.line._audio_gone_s = 0.3                       # the old rule would have ended it by now
        self.assertTrue(self.hold())
        time.sleep(0.8)
        self.assertFalse(self.line.closed())
        n = len(self.svc.tx_data)
        self.line.write(b"\x07" * audio.FRAME_BYTES)       # nothing is sent while paused
        time.sleep(0.1)
        self.assertEqual(len(self.svc.tx_data), n)

    def test_resume_on_active_keeps_the_open_sockets_and_drops_what_queued_meanwhile(self):
        self.assertTrue(self.hold())
        self.svc.rx_conn.sendall(b"\x05" * 3200)           # arrived while paused: stale
        self.svc.call = self.BACK
        self.assertTrue(wait_for(lambda: not self.line.detached, timeout=2.0))
        self.assertEqual(self.line.read_frames(), [])
        self.svc.rx_conn.sendall(b"\x06" * audio.FRAME_BYTES)
        got = []
        self.assertTrue(wait_for(lambda: (got.extend(self.line.read_frames()), bool(got))[1]))
        self.assertEqual(got, [b"\x06" * audio.FRAME_BYTES])
        self.line.write(b"\x07" * audio.FRAME_BYTES)
        self.assertTrue(wait_for(lambda: len(self.svc.tx_data) == audio.FRAME_BYTES))
        self.assertFalse(self.line.closed())

    def test_resume_reconnects_when_the_sockets_closed_meanwhile(self):
        self.assertTrue(self.hold())
        self.svc.rx_conn.close()
        self.svc.tx_conn.close()
        self.svc.call = self.BACK
        t = threading.Thread(target=self.svc.accept)
        t.start()
        self.assertTrue(wait_for(lambda: not self.line.detached and self.line.detach_count == 1, timeout=3.0))
        t.join()
        self.assertFalse(self.line.closed())

    def test_the_call_going_away_while_held_ends_the_line(self):
        self.assertTrue(self.hold())
        self.svc.call = None
        self.assertTrue(wait_for(self.line.closed, timeout=2.0))

    def test_active_with_audio_false_and_no_end_of_stream_still_ends_after_audio_gone_s(self):
        self.line._audio_gone_s = 0.3
        self.svc.call = {"call_id": "c1", "state": "active", "audio": False}
        self.assertTrue(wait_for(self.line.closed, timeout=2.0))

    # the inherited detach tests run in their own classes
    for _name in [n for n in dir(TestDetach) if n.startswith("test_")]:
        locals()[_name] = None
    del _name


class TestHeldBound(TestHeldWithoutEndOfStream):
    BOUND = 0.5

    def test_held_past_the_bound_ends_the_line(self):
        self.assertTrue(self.hold())
        self.assertTrue(wait_for(self.line.closed, timeout=3.0))

    for _name in [n for n in dir(TestHeldWithoutEndOfStream) if n.startswith("test_")]:
        if _name != "test_held_past_the_bound_ends_the_line":
            locals()[_name] = None
    del _name


class TestDetachBound(TestDetach):
    BOUND = 0.4

    def test_detached_past_the_bound_ends_the_line(self):
        self.assertTrue(self.detach())
        self.assertTrue(wait_for(self.line.closed, timeout=3.0))

    # the inherited tests assume a long bound
    for _name in [n for n in dir(TestDetach) if n.startswith("test_")]:
        locals()[_name] = None
    del _name


class TestDeadForward(unittest.TestCase):
    """A5: an SSH-forwarded socket accepts the connect and then ends at once."""

    def test_end_of_stream_before_any_audio_is_the_no_call_audio_message(self):
        tmp = tempfile.mkdtemp(prefix="vl")
        os.environ["SPAREPHONE_RUNTIME"] = tmp
        socks, conns = [], []
        try:
            for name in ("audio-rx.sock", "audio-tx.sock"):
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.bind(os.path.join(tmp, name))
                s.listen(1)
                socks.append(s)

            def accept_and_close():
                for s in socks:
                    c, _ = s.accept()
                    conns.append(c)
                    if s is socks[0]:
                        c.close()                         # the dead forward: end-of-stream at once
            t = threading.Thread(target=accept_and_close)
            t.start()
            with self.assertRaises(line.LineError) as cm:
                line.ServiceLine("c1", request=lambda *a, **k: {}, probe_s=1.0)
            t.join()
            self.assertIn("no call audio", str(cm.exception))
            self.assertIn("audio-rx.sock", str(cm.exception))
        finally:
            for x in socks + conns:
                x.close()
            os.environ.pop("SPAREPHONE_RUNTIME", None)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_failed_connect_says_the_same_thing(self):
        tmp = tempfile.mkdtemp(prefix="vl")
        os.environ["SPAREPHONE_RUNTIME"] = tmp
        try:
            with self.assertRaises(line.LineError) as cm:
                line.ServiceLine("c1", request=lambda *a, **k: {})
            self.assertIn("no call audio", str(cm.exception))
        finally:
            os.environ.pop("SPAREPHONE_RUNTIME", None)
            shutil.rmtree(tmp)


class TestAutoAnswerRefusal(unittest.TestCase):
    """A3."""

    def test_status_with_auto_answer_true_is_refused_naming_the_setting(self):
        with self.assertRaises(line.LineError) as cm:
            line.refuse_auto_answer({"auto_answer": True})
        self.assertIn("auto_answer = true", str(cm.exception))

    def test_false_or_absent_is_fine(self):
        line.refuse_auto_answer({"auto_answer": False})
        line.refuse_auto_answer({})

    def run_main(self, replies, argv):
        from sparephone.voice import cli
        saved = (cli.cfgmod.load, cli.build_engines, cli.client.request, cli.time.sleep, cli.run_call, cli.selfcheck.check_engines,
                 cli.selfcheck.check_brain)
        cli.cfgmod.load = lambda p=None: cli.cfgmod.from_dict({"owner_name": "Pat Example",
                                                               "callback_number": "five five five, zero one zero zero"})
        cli.build_engines = lambda cfg: (None,) * 5
        cli.selfcheck.check_engines = lambda stt, tts: []              # the self check has its own tests (test_voice_selfcheck)
        cli.selfcheck.check_brain = lambda brain, cfg, native: (True, "fine")
        it = iter(replies)
        cli.client.request = lambda op, args=None, timeout=0: next(it)
        cli.time.sleep = lambda s: None
        joined = []
        cli.run_call = lambda cfg, eng, cid: joined.append(cid)
        import io
        import contextlib
        err, out = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                rc = cli.main(argv)
        finally:
            (cli.cfgmod.load, cli.build_engines, cli.client.request, cli.time.sleep, cli.run_call, cli.selfcheck.check_engines,
             cli.selfcheck.check_brain) = saved
        return rc, joined, err.getvalue(), out.getvalue()

    ACTIVE = {"call_id": "c1", "state": "active", "audio": True}

    def test_main_refuses_to_start_with_auto_answer_on(self):
        rc, joined, err, _ = self.run_main([{"auto_answer": True, "call": self.ACTIVE}], ["--once"])
        self.assertEqual((rc, joined), (2, []))
        self.assertIn("auto_answer", err)

    def test_main_refuses_to_join_when_auto_answer_turns_on_later(self):
        rc, joined, err, _ = self.run_main([{"auto_answer": False, "call": None},
                                            {"auto_answer": True, "call": self.ACTIVE}], ["--once"])
        self.assertEqual((rc, joined), (2, []))
        self.assertIn("auto_answer", err)

    def test_check_reports_the_preconditions_and_joins_nothing(self):
        rc, joined, _, out = self.run_main([{"auto_answer": True, "config_loaded": True, "call": None}], ["--check"])
        self.assertEqual((rc, joined), (1, []))
        self.assertIn("FAIL: auto_answer = true", out)

    def test_check_passes_when_everything_holds(self):
        rc, joined, _, out = self.run_main([{"auto_answer": False, "config_loaded": True, "call": None}], ["--check"])
        self.assertEqual((rc, joined), (0, []))
        self.assertIn("ok: auto_answer is off", out)


class TestConnect(unittest.TestCase):
    def test_no_sockets_is_a_plain_error(self):
        tmp = tempfile.mkdtemp(prefix="vl")
        os.environ["SPAREPHONE_RUNTIME"] = tmp
        try:
            with self.assertRaises(line.LineError) as cm:
                line.ServiceLine("c1", request=lambda *a, **k: {})
            self.assertIn("audio-rx.sock", str(cm.exception))
        finally:
            os.environ.pop("SPAREPHONE_RUNTIME", None)
            shutil.rmtree(tmp)

    def test_active_call_needs_state_active_and_audio(self):
        r = lambda call: (lambda op, args=None, timeout=0: {"call": call})
        self.assertIsNotNone(line.active_call(r({"state": "active", "audio": True})))
        self.assertIsNone(line.active_call(r({"state": "active", "audio": False})))
        self.assertIsNone(line.active_call(r({"state": "dialing", "audio": True})))
        self.assertIsNone(line.active_call(r(None)))


class TestRunCallNeverLeavesTheCallUp(unittest.TestCase):
    """An unexpected error in the loop must hang the call up, not leave it open in silence."""

    class StubLine:
        hangups = 0

        def __init__(self, call_id, **kw):
            self.log = type(self).log = []

        def wait(self, t):
            pass

        def read_frames(self):
            return []

        def closed(self):
            return False

        def write(self, f):
            pass

        def flush(self):
            pass

        def hangup(self):
            self.log.append("hangup")

        def close(self):
            self.log.append("close")

    def run_it(self, cfg_kw):
        from sparephone.voice import cli, config
        cfg = config.from_dict(dict(owner_name="Pat Example", callback_number="five five five, zero one zero zero",
                                    **cfg_kw))
        real = cli.ServiceLine
        cli.ServiceLine = self.StubLine
        try:
            engines = (object(), object(), type("T", (), {"open": lambda s: 1 / 0})(), object(), True)
            return cli.run_call(cfg, engines, "c1", out=lambda *a: None)
        finally:
            cli.ServiceLine = real

    def test_an_unopenable_transcript_file_hangs_up(self):
        tmp = tempfile.mkdtemp(prefix="vl")
        try:
            with self.assertRaises(OSError):
                self.run_it({"transcript_file": tmp})                 # a directory cannot be opened as a file
            self.assertEqual(self.StubLine.log, ["hangup", "close"])
        finally:
            shutil.rmtree(tmp)

    def test_an_error_inside_the_loop_hangs_up(self):
        from sparephone.voice import session as sess
        real = sess.CallSession.step
        sess.CallSession.step = lambda self: 1 / 0
        try:
            with self.assertRaises(ZeroDivisionError):
                self.run_it({})
        finally:
            sess.CallSession.step = real
        self.assertEqual(self.StubLine.log, ["hangup", "close"])


if __name__ == "__main__":
    unittest.main()
