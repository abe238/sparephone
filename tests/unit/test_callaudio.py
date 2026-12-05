"""CallAudio (1c B) with process creation mocked: the four held edges, their
order, liveness, and the unlinked start of player and recorder. No PipeWire."""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_links import FULL_PIN, Graph, _stub_dbus_if_missing  # noqa: E402

_stub_dbus_if_missing()
from sparephone import backend_dbus as bd  # noqa: E402
from sparephone import greeting_speech as gs  # noqa: E402

RealThread = threading.Thread        # setUp mocks threading.Thread for CallAudio's servers

REAL_SPAWN = bd._spawn


class FakeProc:
    n = 1000

    def __init__(self, argv, **kw):
        FakeProc.n += 1
        self.pid, self.argv, self.kw, self.rc = FakeProc.n, argv, kw, None
        import os
        r, w = os.pipe()                                  # a real fd: the player's pipe is non-blocking
        self._fds = (r, w)
        self.stdin = mock.Mock(fileno=lambda: w)
        self.stdout = mock.Mock(read=lambda n: b"")

    def poll(self):
        return self.rc

    def terminate(self):
        self.rc = -15

    def wait(self, timeout=None):
        return self.rc

    def kill(self):
        self.rc = -9


def graph_for(a, pins=True):
    """A graph with the phone's two pinned streams, the two sinks, and our player
    and recorder nodes (by the pids the fake processes got), all unlinked."""
    g = Graph()
    rx = g.node("call_rx", "Audio/Sink/Internal")
    tx = g.node("call_tx", "Audio/Sink/Internal")
    up = g.node("bluez_output.X.1", "Stream/Input/Audio",
                **dict(FULL_PIN, **{"api.bluez5.profile": "headset-audio-gateway", "factory.name": "api.bluez5.sco.sink",
                                    "target.object": "call_tx", "stream.capture.sink": "true"}))
    far = g.node("bluez_input.X.0", "Stream/Output/Audio",
                 **dict(FULL_PIN, **{"api.bluez5.profile": "headset-audio-gateway",
                                     "factory.name": "api.bluez5.sco.source", "target.object": "call_rx"}))
    pl = g.node("sparephone-tx", "Stream/Output/Audio", **{"application.process.id": a.player.pid})
    rec = g.node("sparephone-rx", "Stream/Input/Audio", **{"application.process.id": a.recorder.pid})
    ids = {}
    for node, name, d in ((rx, "playback_MONO", "in"), (rx, "monitor_MONO", "out"), (tx, "playback_MONO", "in"),
                          (tx, "monitor_MONO", "out"), (up, "input_MONO", "in"), (far, "output_MONO", "out"),
                          (pl, "output_MONO", "out"), (rec, "input_MONO", "in")):
        ids[(node, name)] = g.port(node, name, d)
    return g, ids, dict(rx=rx, tx=tx, up=up, far=far, pl=pl, rec=rec)


class TestCallAudio(unittest.TestCase):
    def setUp(self):
        FakeProc.n = 1000
        self.spawned = []

        def spawn(argv, **kw):
            p = FakeProc(argv, **kw)
            self.spawned.append(p)
            return p
        self.p = mock.patch.object(bd, "_spawn", side_effect=spawn)
        self.p.start()
        self.p2 = mock.patch.object(bd, "bind_private_unix", return_value=mock.Mock())
        self.p2.start()
        self.p3 = mock.patch.object(bd.threading, "Thread")
        self.p3.start()

    def tearDown(self):
        self.p.stop()
        self.p2.stop()
        self.p3.stop()

    def safe(self, **k):
        return dict({"ok": True, "unreadable": False, "ready": False, "call_streams": 2,
                     "violation": False}, **k)

    def ours_linked(self, **k):
        return self.safe(player_linked=True, recorder_linked=True, **k)

    def links_made(self):
        return [p.argv for p in self.spawned if p.argv[0] == "pw-link"]

    def test_player_and_recorder_start_unlinked_with_their_names(self):
        a = bd.CallAudio()
        self.assertFalse(a.attach(self.safe()))
        argvs = [" ".join(p.argv) for p in self.spawned]
        self.assertTrue(any(v.startswith("pw-play") and 'node.name = "sparephone-tx"' in v
                            and "node.autoconnect = false" in v for v in argvs))
        self.assertTrue(any(v.startswith("pw-record") and 'node.name = "sparephone-rx"' in v
                            and "node.autoconnect = false" in v for v in argvs))
        self.assertFalse(any(v.startswith("pw-link") for v in argvs))      # no edge before the next poll

    def test_four_edges_from_one_graph_read_phone_edges_last(self):
        a = bd.CallAudio()
        a.attach(self.safe())                                              # starts player/recorder
        g, ids, n = graph_for(a)
        a.attach(self.safe(), objs=g.objs)
        self.assertEqual(len(self.links_made()), 2)                        # ours only, first
        a.attach(self.safe(), objs=g.objs)
        self.assertEqual(len(self.links_made()), 2, "phone edges before ours were confirmed linked")
        a.attach(self.ours_linked(), objs=g.objs)
        links = self.links_made()
        self.assertEqual(len(links), 4)
        self.assertTrue(all(argv[1] == "-m" for argv in links))           # held, non-lingering
        expected = [(ids[(n["pl"], "output_MONO")], ids[(n["tx"], "playback_MONO")]),
                    (ids[(n["rx"], "monitor_MONO")], ids[(n["rec"], "input_MONO")]),
                    (ids[(n["tx"], "monitor_MONO")], ids[(n["up"], "input_MONO")]),
                    (ids[(n["far"], "output_MONO")], ids[(n["rx"], "playback_MONO")])]
        self.assertEqual([(int(argv[2]), int(argv[3])) for argv in links], expected)
        self.assertTrue(a.attach(self.ours_linked(ready=True), objs=g.objs))

    def test_missing_or_ambiguous_endpoint_waits_unlinked(self):
        a = bd.CallAudio()
        a.attach(self.safe())
        g, ids, n = graph_for(a)
        g.node("call_tx", "Audio/Sink/Internal")                           # ambiguous: two call_tx
        a.attach(self.safe(), objs=g.objs)
        self.assertFalse(any(p.argv[0] == "pw-link" for p in self.spawned))

    def test_attach_after_stop_starts_nothing(self):
        """Item 5 review C: a poll holding this handle from before a release must
        not start a player, recorder or edge once stop() has run."""
        a = bd.CallAudio()
        a.stop()
        self.assertFalse(a.attach(self.safe()))
        self.assertEqual(self.spawned, [])                # no player or recorder
        b = bd.CallAudio()
        b.attach(self.safe())                             # player and recorder up
        g, ids, n = graph_for(b)
        b.stop()
        before = len(self.spawned)
        self.assertFalse(b.attach(self.ours_linked(), objs=g.objs))
        self.assertEqual(len(self.spawned), before)       # no edge after stop

    def test_stop_waits_for_an_attach_in_progress(self):
        a = bd.CallAudio()
        started, order = threading.Event(), []
        real = a._start_player_recorder

        def slow():
            started.set()
            time.sleep(0.2)
            real()
            order.append("started")
        a._start_player_recorder = slow
        t = RealThread(target=a.attach, args=(self.safe(),))
        t.start()
        started.wait(1)
        a.stop()
        order.append("stopped")
        t.join()
        self.assertEqual(order, ["started", "stopped"])
        self.assertTrue(self.spawned)
        self.assertTrue(all(p.rc is not None for p in self.spawned))    # what attach started, stop ended
        self.assertFalse(a.attach(self.safe()))

    def test_stop_sets_stopping_at_once_during_an_attach(self):
        """Review of 1609ca8: on a fail-closed, writers must see stopping within
        50 ms even while a poll is inside attach (a slow spawn), not after it."""
        a = bd.CallAudio()
        inside, release = threading.Event(), threading.Event()
        a._start_player_recorder = lambda: (inside.set(), release.wait(2))
        t = RealThread(target=a.attach, args=(self.safe(),))
        t.start()
        self.assertTrue(inside.wait(1))
        s = RealThread(target=a.stop)
        t0 = time.monotonic()
        s.start()
        self.assertTrue(a.stopping.wait(0.05), "stopping not set within 50 ms")
        self.assertLess(time.monotonic() - t0, 0.05)
        self.assertTrue(t.is_alive())                     # the attach has not returned yet
        self.assertTrue(s.is_alive())                     # stop waits for it before tearing down
        release.set()
        t.join(2)
        s.join(2)
        self.assertFalse(s.is_alive())

    def test_an_attach_skips_later_spawns_once_stop_began(self):
        a = bd.CallAudio()
        real_spawn = bd._spawn

        def spawn_then_stop(argv, **kw):
            p = real_spawn(argv, **kw)
            if argv[0] == "pw-play":
                a.stopping.set()                          # stop() begins during the first spawn
            return p
        with mock.patch.object(bd, "_spawn", side_effect=spawn_then_stop):
            a.attach(self.safe())
        self.assertEqual([p.argv[0] for p in self.spawned], ["pw-play"])   # no recorder

    def test_edge_making_stops_at_the_first_edge_once_stop_began(self):
        a = bd.CallAudio()
        a.attach(self.safe())                             # player and recorder up
        g, ids, n = graph_for(a)
        real_spawn = bd._spawn

        def spawn_then_stop(argv, **kw):
            p = real_spawn(argv, **kw)
            if argv[0] == "pw-link":
                a.stopping.set()                          # stop() begins during the first edge
            return p
        with mock.patch.object(bd, "_spawn", side_effect=spawn_then_stop):
            a._attach(self.safe(), objs=g.objs)          # the body, as an attach already inside
        self.assertEqual(len(self.links_made()), 1)       # not the second edge

    def test_a_dead_child_is_fatal(self):
        a = bd.CallAudio()
        a.attach(self.safe())
        g, ids, n = graph_for(a)
        a.attach(self.safe(), objs=g.objs)
        a.attach(self.ours_linked(), objs=g.objs)
        self.assertTrue(a.alive())
        next(p for p in self.spawned if p.argv[0] == "pw-link").rc = 1      # an edge exits early
        self.assertFalse(a.alive())
        with self.assertRaises(RuntimeError):
            a.attach(self.safe())

    def test_teardown_removes_phone_edges_first(self):
        a = bd.CallAudio()
        a.attach(self.safe())
        g, ids, n = graph_for(a)
        a.attach(self.safe(), objs=g.objs)
        a.attach(self.ours_linked(), objs=g.objs)
        order = []
        for name, p in a.edges.items():
            p.terminate = (lambda nm: (lambda: order.append(nm)))(name)
        a.stop()
        self.assertEqual(order[:2], ["far", "uplink"])
        self.assertEqual(sorted(order), sorted(["far", "uplink", "recorder", "player"]))

    def test_children_die_with_the_service(self):
        with mock.patch("subprocess.Popen") as popen:
            REAL_SPAWN(["true"])
        self.assertIs(popen.call_args.kwargs["preexec_fn"], bd._die_with_parent)


    def test_a_violation_raises_before_any_process(self):
        a = bd.CallAudio()
        with self.assertRaises(RuntimeError) as cm:
            a.attach({"ok": False, "violation": True, "bad_links": ["uplink fed by alsa_input"]})
        self.assertIn("alsa_input", str(cm.exception))
        self.assertEqual(self.spawned, [])

    def test_a_not_ok_read_without_a_violation_waits(self):
        """Review: one not-ok read (a pactl timeout, a read between the two stream
        nodes appearing) used to raise and end the call."""
        a = bd.CallAudio()
        for r in ({"ok": False, "violation": False, "default_unknown": True},
                  {"ok": False, "violation": False, "problems": ["expected exactly one SCO sink"]}):
            self.assertFalse(a.attach(r))
        self.assertEqual(self.spawned, [])

    def test_a_reopened_audio_link_is_relinked(self):
        a = bd.CallAudio()
        a.attach(self.safe())
        g, ids, n = graph_for(a)
        a.attach(self.safe(), objs=g.objs)
        a.attach(self.ours_linked(), objs=g.objs)
        self.assertTrue(a.attach(self.ours_linked(ready=True), objs=g.objs))
        old_phone = [a.edges["uplink"], a.edges["far"]]
        g2, ids2, n2 = graph_for(a)                       # same ours, NEW phone stream nodes
        for o in list(g2.objs):
            o["id"] += 500
            info = o.get("info") or {}
            for k in ("node.id", "client.id"):
                if k in (info.get("props") or {}):
                    info["props"][k] += 500
        self.assertFalse(a.attach(self.ours_linked(), objs=g2.objs))
        self.assertTrue(all(p.rc is not None for p in old_phone), "stale phone edges not ended")
        self.assertEqual(a.relinks, 1)
        self.assertEqual(sorted(a.edges), ["far", "player", "recorder", "uplink"])
        self.assertEqual(len(self.links_made()), 6)        # 4 + the two phone edges again


class TestPdeathsig(unittest.TestCase):
    """1d (review): PR_SET_PDEATHSIG follows the spawning THREAD. Children must
    outlive the thread that asked for them, and die with the process."""

    def test_a_child_outlives_the_thread_that_asked_for_it(self):
        import threading
        import time
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("p", REAL_SPAWN(["sleep", "30"])))
        t.start()
        t.join()                                          # the asking thread is gone
        p = box["p"]
        self.addCleanup(p.kill)
        time.sleep(0.5)
        self.assertIsNone(p.poll(), "the child died with the thread that asked for it")

    def test_a_child_dies_with_the_process(self):
        import subprocess
        import sys
        import time
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from sparephone import backend_dbus as bd\n"
                "p = bd._spawn(['sleep', '30']); print(p.pid, flush=True)\n"
                "import os; os._exit(0)\n") % str(Path(__file__).resolve().parents[2])
        try:
            import dbus  # noqa: F401
        except ImportError:
            self.skipTest("dbus not importable")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
        pid = int(r.stdout.split()[0])
        for _ in range(40):
            try:
                os_kill = __import__("os").kill
                os_kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            __import__("os").kill(pid, 9)
            self.fail("the child outlived the service process")

    def test_prctl_is_resolved_before_fork(self):
        self.assertTrue(callable(bd._PRCTL))
        import inspect
        src = inspect.getsource(bd._die_with_parent)
        self.assertNotIn("import", src.split('"""')[-1])
        self.assertNotIn("CDLL", src.split('"""')[-1])


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class TestTxCushion(unittest.TestCase):
    """The tx jitter buffer (pw-play has no cushion: a late frame is a gap)."""
    BPS = bd.TxCushion.BYTES_PER_S

    def make(self):
        self.clock = FakeClock()
        self.out = []
        c = bd.TxCushion(lambda b: self.out.append((self.clock.t, len(b))) or True, clock=self.clock)
        return c

    def sent(self):
        return sum(n for _, n in self.out)

    def test_nothing_is_written_until_150_ms_are_held(self):
        c = self.make()
        for _ in range(7):                                # 7 x 20 ms = 140 ms
            c.feed(bytes(640))
            self.clock.t += 0.02
            c.pump()
        self.assertEqual(self.sent(), 0)
        c.feed(bytes(640))                                # 160 ms
        self.assertEqual(self.sent(), 8 * 640)
        self.assertEqual(c.primes, 1)

    def test_the_summary_counts_written_played_dropped_and_left(self):
        """For the one log line at audio stop (a page with no answer left no
        evidence of what the caller had been played)."""
        c = self.make()
        self.assertEqual(c.summary(), {"written_s": 0.0, "played_s": 0.0, "dropped_s": 0.0, "left_s": 0.0,
                                       "bursts": 0, "underruns": 0})
        c.feed(bytes(self.BPS * 2 + 1))                   # 2 s at once, and an odd byte that is carried
        t = c.summary()
        self.assertEqual(t["written_s"], 2.0)
        self.assertEqual(t["played_s"], round(self.sent() / self.BPS, 2))
        self.assertEqual(t["played_s"], 0.3)              # the pipe never holds more than MAX_AHEAD
        self.assertEqual(t["left_s"], 1.7)
        self.assertEqual(c.drop(), 1.7)                   # the caller took the floor
        t = c.summary()
        self.assertEqual((t["dropped_s"], t["left_s"], t["bursts"]), (1.7, 0.0, 1))
        self.assertEqual(round(t["played_s"] + t["dropped_s"] + t["left_s"], 2), t["written_s"])
        self.clock.t += 1.0                               # the pipe ran dry; a second burst
        c.feed(bytes(self.BPS // 2))
        t = c.summary()
        self.assertEqual((t["written_s"], t["bursts"]), (2.5, 2))
        self.assertEqual(t["played_s"], round(self.sent() / self.BPS, 2))

    def test_a_write_that_fails_is_not_counted_as_played(self):
        clock = FakeClock()
        c = bd.TxCushion(lambda b: False, clock=clock)    # the player is gone
        c.feed(bytes(self.BPS))
        t = c.summary()
        self.assertEqual((t["written_s"], t["played_s"]), (1.0, 0.0))

    def test_a_short_burst_is_flushed_after_150_ms_of_no_data(self):
        c = self.make()
        c.feed(bytes(640 * 3))                            # 60 ms only
        self.clock.t += 0.1
        c.pump()
        self.assertEqual(self.sent(), 0)
        self.clock.t += 0.06
        c.pump()
        self.assertEqual(self.sent(), 640 * 3)

    def test_jittered_real_time_feeding_never_runs_dry(self):
        import random
        rnd = random.Random(1)
        c = self.make()
        start = self.clock.t
        for k in range(200):                              # 4 s of frames, 0-15 ms late, a 60 ms stall per s
            due = start + k * 0.02 + rnd.uniform(0, 0.015) + (0.06 if k % 50 == 0 and k else 0)
            while self.clock.t + 0.01 < due:
                self.clock.t += 0.01
                c.pump()
            self.clock.t = max(self.clock.t, due)
            c.feed(bytes(640))
        self.assertEqual(c.underruns, 0)
        self.assertEqual(c.primes, 1)                     # one burst, never re-primed

    def test_the_pipe_never_holds_more_than_max_ahead(self):
        c = self.make()
        c.feed(bytes(self.BPS * 2))                       # a whole 2 s reply at once
        self.assertLessEqual(self.sent(), int(self.BPS * bd.TxCushion.MAX_AHEAD) + 2)
        for _ in range(100):                              # it follows as it plays
            self.clock.t += 0.01
            c.pump()
            self.assertLessEqual(c.level(self.clock.t), bd.TxCushion.MAX_AHEAD + 0.001)
        self.assertGreater(self.sent(), self.BPS)

    def test_drop_cuts_what_is_queued(self):
        c = self.make()
        c.feed(bytes(self.BPS * 2))
        dropped = c.drop()
        self.assertAlmostEqual(dropped, 2 - bd.TxCushion.MAX_AHEAD, delta=0.01)
        before = self.sent()
        for _ in range(100):
            self.clock.t += 0.01
            c.pump()
        self.assertEqual(self.sent(), before)             # nothing after the drop

    def test_queued_speech_from_one_call_never_plays_after_a_flush(self):
        """Two seconds queued for call 1, flushed when it ends: nothing more of it
        reaches the player, and call 2's speech starts clean."""
        c = self.make()
        c.feed(bytes(self.BPS * 2))
        first = self.sent()
        c.drop()                                          # call 1 ended
        for _ in range(60):
            self.clock.t += 0.01
            c.pump()
        self.assertEqual(self.sent(), first)
        c.feed(b"\x01\x02" * 2400)                        # call 2: 150 ms
        self.assertEqual(self.sent() - first, 4800)

    def test_the_odd_byte_carry_is_reset_per_client(self):
        c = self.make()
        c.feed(bytes(641))                                # client 1 leaves an odd byte
        c.new_client()
        c.feed(bytes(640 * 8))
        self.clock.t += 0.2
        c.pump()
        self.assertEqual(self.sent(), 640 + 640 * 8)      # the stray byte was not prepended

    def test_odd_bytes_never_misalign(self):
        c = self.make()
        for _ in range(20):
            c.feed(bytes(641))                            # odd-sized client writes
        self.clock.t += 0.3
        c.pump()
        self.assertTrue(all(n % 2 == 0 for _, n in self.out))

    def test_it_primes_again_after_running_dry(self):
        c = self.make()
        c.feed(bytes(int(self.BPS * 0.2)))                # 200 ms burst
        for _ in range(40):                               # 400 ms pass: it plays out
            self.clock.t += 0.01
            c.pump()
        c.feed(bytes(640))                                # the next reply starts
        self.assertEqual(c.primes, 1)                     # held until primed again
        for _ in range(8):
            c.feed(bytes(640))
        self.assertEqual(c.primes, 2)


class TestSmallerAudioFixes(unittest.TestCase):
    """1d: real processes, no mocks."""
    STUBBORN = ["python3", "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"]

    def test_kill_is_reaped(self):
        import subprocess
        import time
        p = subprocess.Popen(self.STUBBORN)
        time.sleep(0.3)
        bd._end_all([p], timeout=0.3)
        self.assertIsNotNone(p.returncode)              # reaped, not a zombie

    def test_children_are_ended_together(self):
        import subprocess
        import time
        ps = [subprocess.Popen(self.STUBBORN) for _ in range(4)]
        time.sleep(0.3)
        t0 = time.monotonic()
        bd._end_all(ps, timeout=1.0)
        self.assertLess(time.monotonic() - t0, 2.0)     # one shared wait, not 1 s each
        self.assertTrue(all(p.returncode is not None for p in ps))

    def test_play_pcm_returns_when_the_audio_has_played(self):
        """A reader at real time (32000 B/s): 4 s of audio returns after about 4 s,
        not write time (about 2 s) plus the full 4 s."""
        import subprocess
        import time
        reader = ("import sys,time\n"
                  "t=time.monotonic(); n=0\n"
                  "while True:\n"
                  "    b=sys.stdin.buffer.read(640)\n"
                  "    if not b: break\n"
                  "    n+=len(b); d=t+n/32000-time.monotonic()\n"
                  "    if d>0: time.sleep(d)\n")
        a = bd.CallAudio()
        a.player = subprocess.Popen(["python3", "-c", reader], stdin=subprocess.PIPE)
        self.addCleanup(a.player.kill)
        t0 = time.monotonic()
        a.play_pcm(bytes(32000 * 4))
        took = time.monotonic() - t0
        self.assertGreater(took, 3.0)
        self.assertLess(took, 5.0, f"play_pcm took {took:.1f} s for 4 s of audio")


class TestSameRead(unittest.TestCase):
    """1d: the backend checks ONE fresh read and resolves the edges from it."""

    def test_attach_gets_the_objects_that_were_checked(self):
        be = bd.DBusBackend.__new__(bd.DBusBackend)
        be._phone_addr = "00:00:00:00:00:00"
        objs = [{"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "x"}}}]
        seen = {}
        handle = mock.Mock(attached=False)
        handle.own.return_value = {}
        handle.attach.side_effect = lambda rep, o=None: seen.setdefault("attach", (rep, o)) and False
        with mock.patch.object(bd.links, "dump", return_value=objs), \
                mock.patch.object(bd.links, "check", side_effect=lambda o, **k: seen.setdefault("check", o)
                                  and {"ok": True, "violation": False, "objs_id": id(o)}):
            be.audio_attach(handle, {"ok": True, "violation": False, "call_streams": 2})
        self.assertIs(seen["check"], objs)
        self.assertIs(seen["attach"][1], objs)
        self.assertEqual(seen["attach"][0]["objs_id"], id(objs))


class TestLinkCardIsThePhones(unittest.TestCase):
    """Review of e43576f: link_status() reported card true for any bluez_card."""

    def _backend(self, listing, rc=0, addr="40:00:00:00:00:01"):
        be = bd.DBusBackend.__new__(bd.DBusBackend)
        be._phone_addr = addr
        be.map = None
        be.lt = mock.Mock(run=lambda f, **k: {"telephony": True, "obex": True, "map_session": True})
        run = mock.Mock(return_value=mock.Mock(stdout=listing, returncode=rc))
        return be, run

    def test_only_another_device_has_a_card(self):
        be, run = self._backend("1\tbluez_card.40_00_00_00_00_99\tmodule-bluez5-device.c\n")
        with mock.patch.object(bd.subprocess, "run", run):
            self.assertIs(be.link_status()["card"], False)

    def test_the_phone_has_its_card(self):
        be, run = self._backend("1\tbluez_card.40_00_00_00_00_99\tm\n2\tbluez_card.40_00_00_00_00_01\tm\n")
        with mock.patch.object(bd.subprocess, "run", run):
            link = be.link_status()
            self.assertIs(link["card"], True)
            self.assertEqual(link["other_bt_cards"], 1)

    def test_a_failed_listing_is_unknown(self):
        be, run = self._backend("", rc=1)
        with mock.patch.object(bd.subprocess, "run", run):
            self.assertIsNone(be.link_status()["card"])


class TestFarSideToAReader(unittest.TestCase):
    """audio-rx: a reader gets whole chunks or is closed; it is never left cut
    mid-sample (voice agent read, 2026-11-29)."""
    CHUNK = b"\x01\x02" * (bd.FRAME_BYTES // 2)

    def test_a_whole_send_keeps_the_reader(self):
        import socket
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.setblocking(False)
        self.assertTrue(bd.send_whole_or_drop(a, self.CHUNK))
        self.assertEqual(b.recv(4096), self.CHUNK)

    def test_a_full_reader_loses_whole_chunks_and_stays_aligned(self):
        import socket
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.setblocking(False)
        for _ in range(2000):                             # far past what the buffer holds: the rest is refused
            self.assertTrue(bd.send_whole_or_drop(a, self.CHUNK))
        b.setblocking(False)
        got = bytearray()
        while True:
            try:
                got += b.recv(65536)
            except BlockingIOError:
                break
        self.assertGreater(len(got), 0)
        self.assertLess(len(got), 2000 * len(self.CHUNK))            # some were dropped
        self.assertEqual(len(got) % len(self.CHUNK), 0)              # only whole ones arrived
        self.assertEqual(bytes(got), self.CHUNK * (len(got) // len(self.CHUNK)))

    def test_a_send_cut_short_closes_the_reader(self):
        for n in (1, 2, len(self.CHUNK) - 1, 0):
            sock = mock.Mock()
            sock.send.return_value = n
            self.assertFalse(bd.send_whole_or_drop(sock, self.CHUNK), n)

    def test_a_dead_reader_is_closed_and_a_busy_one_is_kept(self):
        dead, busy = mock.Mock(), mock.Mock()
        dead.send.side_effect = BrokenPipeError()
        busy.send.side_effect = BlockingIOError()
        self.assertFalse(bd.send_whole_or_drop(dead, self.CHUNK))
        self.assertTrue(bd.send_whole_or_drop(busy, self.CHUNK))

    def test_the_pump_uses_it_and_closes_under_its_lock(self):
        import inspect
        src = inspect.getsource(bd.CallAudio._start_rx)
        self.assertIn("if not send_whole_or_drop(c, chunk):", src)
        self.assertNotIn("c.send(", src)


class TestStopSaysWhatWasPlayed(unittest.TestCase):
    def test_one_numbers_only_line_beside_the_peak_line(self):
        import inspect
        src = inspect.getsource(bd.CallAudio.stop)
        peak = src.index("far-side peak this call")
        line = src.index("speech into this call (audio-tx)")
        self.assertLess(peak, line)
        self.assertLess(line, src.index("self.stopping.set()"))        # before anything is torn down
        for field in ("written_s", "played_s", "dropped_s", "left_s", "bursts", "underruns", "self.relinks"):
            self.assertIn(field, src)

    def test_the_line_is_logged_once_and_a_broken_summary_cannot_stop_the_stop(self):
        a = bd.CallAudio.__new__(bd.CallAudio)
        a.attached, a.rx_peak, a.relinks = True, 5000, 1
        a.cushion = bd.TxCushion(lambda b: True)
        a.cushion.feed(bytes(bd.TxCushion.BYTES_PER_S))

        class Halt(Exception):
            pass

        class Stopping:
            def set(self):
                raise Halt()                                           # stop the method right after its log lines
        a.stopping = Stopping()
        with self.assertLogs("sparephone", level="INFO") as got:
            with self.assertRaises(Halt):
                a.stop()
        lines = [r.getMessage() for r in got.records]
        self.assertEqual(len([l for l in lines if "audio-tx" in l]), 1)
        self.assertIn("written 1.00 s", " ".join(lines))
        self.assertIn("relinks 1", " ".join(lines))
        a.cushion.summary = lambda: 1 / 0
        with self.assertLogs("sparephone", level="INFO") as got:
            with self.assertRaises(Halt):
                a.stop()
        self.assertEqual([r.getMessage() for r in got.records if "audio-tx" in r.getMessage()], [])


class TestGreetingVoice(unittest.TestCase):
    """The auto-answer greeting speaks with the owner's local speech server when one answers on this machine,
    and with flite otherwise. No server, no flite and no network here: both are stand-ins."""

    class Resp:
        def __init__(self, body, rate="24000", status=200):
            self.body, self.status, self.headers = body, status, {"X-Sample-Rate": rate}

        def read(self, n):
            out, self.body = self.body[:n], self.body[n:]
            return out

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def tone(self, rate, seconds=1.0):
        import array
        import math
        return array.array("h", (int(8000 * math.sin(2 * math.pi * 300 * i / rate))
                                 for i in range(int(rate * seconds)))).tobytes()

    def setUp(self):
        gs._speech_cache.clear()
        self.addCleanup(gs._speech_cache.clear)

    def test_the_server_audio_is_brought_to_the_call_rate(self):
        seen = {}

        def opener(req, timeout):
            seen["url"], seen["body"], seen["timeout"] = req.full_url, req.data, timeout
            return self.Resp(self.tone(24000))
        pcm = gs._server_speech("hello there", opener=opener)
        self.assertEqual(len(pcm), bd.RATE * 2)                       # one second, now at 16 kHz
        self.assertEqual(seen["url"], "http://127.0.0.1:8084/v1/audio/speech/stream")
        self.assertEqual(seen["body"], b'{"input": "hello there"}')
        self.assertLessEqual(seen["timeout"], 6.0)
        self.assertEqual(gs._server_speech("x", opener=lambda r, timeout: self.Resp(self.tone(16000), "16000")),
                         self.tone(16000))                            # already at the call rate: unchanged

    def test_the_address_is_this_machine_only(self):
        self.assertTrue(gs.SPEECH_SERVER.startswith("http://127.0.0.1:"))

    def test_anything_off_about_the_answer_means_no_server_voice(self):
        def boom(req, timeout):
            raise OSError("refused")
        cases = {"no server": boom,
                 "an error status": lambda r, timeout: self.Resp(self.tone(24000), status=500),
                 "no rate header": lambda r, timeout: self.Resp(self.tone(24000), rate=""),
                 "a silly rate": lambda r, timeout: self.Resp(self.tone(24000), rate="1"),
                 "nothing spoken": lambda r, timeout: self.Resp(b""),
                 "a click, not a greeting": lambda r, timeout: self.Resp(self.tone(24000, 0.05))}
        for name, opener in cases.items():
            self.assertIsNone(gs._server_speech("hello", opener=opener), name)

    def test_auto_uses_the_server_and_falls_back_to_flite(self):
        with mock.patch.object(gs, "_server_speech", return_value=b"S" * 6400) as srv, \
                mock.patch.object(gs, "_flite_speech", return_value=b"F" * 6400) as fl:
            self.assertEqual(gs.render_speech("hi"), b"S" * 6400)
            fl.assert_not_called()
            self.assertEqual(gs.render_speech("hi"), b"S" * 6400)     # cached: asked once
            self.assertEqual(srv.call_count, 1)
        gs._speech_cache.clear()
        with mock.patch.object(gs, "_server_speech", return_value=None), \
                mock.patch.object(gs, "_flite_speech", return_value=b"F" * 6400) as fl:
            self.assertEqual(gs.render_speech("hi"), b"F" * 6400)
            fl.assert_called_once()

    def speech(self, rate, seconds, voiced=0.6):
        """Like rendered speech: 0.1 s steps of tone (`voiced` of each) then quiet. flite measured 0.061 s a
        character, 58 to 65 percent voiced."""
        on = self.tone(rate, 0.1 * voiced)
        step = on + bytes(2 * int(rate * 0.1) - len(on))
        return (step * (int(seconds * 10) + 1))[:2 * int(rate * seconds)]

    def test_a_cut_off_render_is_not_cached_and_flite_speaks(self):
        """A 200 with 0.3 s of a 100-character greeting (about 6 s spoken) is cut off: under 0.028 s voiced a
        character (2.8 s)."""
        import urllib.request
        text = "This call is recorded. Please leave your name, your reason for calling and a message after the tone."
        self.assertEqual(len(text), 100)
        short = self.tone(24000, 0.3)
        with mock.patch.object(urllib.request, "urlopen", lambda r, timeout: self.Resp(short)), \
                mock.patch.object(gs, "_flite_speech", return_value=b"F" * 200000) as fl:
            self.assertIsNone(gs._server_speech(text, floor=True))
            self.assertEqual(gs.render_speech(text, "auto", True), b"F" * 200000)
            fl.assert_called_once()
        self.assertEqual(list(gs._speech_cache.values()), [b"F" * 200000])          # the short render is never kept
        gs._speech_cache.clear()
        with mock.patch.object(urllib.request, "urlopen", lambda r, timeout: self.Resp(self.speech(24000, 4.1))):
            self.assertIsNone(gs._server_speech(text, floor=True))  # 4.1 s at a real pace: 2.46 s voiced, under 2.8 s
        padded = self.tone(24000, 0.3) + bytes(2 * int(24000 * 5.7))
        with mock.patch.object(urllib.request, "urlopen", lambda r, timeout: self.Resp(padded)):
            self.assertIsNone(gs._server_speech(text, floor=True))  # 6 s in all, but 0.3 s of it voiced
        self.assertEqual(gs._speech_cache, {})
        with mock.patch.object(urllib.request, "urlopen", lambda r, timeout: self.Resp(self.speech(24000, 6.1))):
            whole = gs.render_speech(text, "auto", True)
            self.assertEqual(len(whole), int(6.1 * bd.RATE) * 2)    # whole: the server's voice

    def test_voicemail_off_a_quiet_but_whole_render_is_used_and_cached_as_before(self):
        """No floor without voicemail: a whole render too quiet to count as voiced (RMS about 200) is the greeting,
        cached, as before voicemail; only with the floor (voicemail on) does flite speak instead."""
        import array
        import math
        import urllib.request
        text = "Hello, you have reached the owner. Please call again later."
        quiet = array.array("h", (int(300 * math.sin(2 * math.pi * 300 * i / 24000))
                                  for i in range(int(24000 * 4.0)))).tobytes()
        b = bd.DBusBackend.__new__(bd.DBusBackend)
        played = []
        handle = mock.Mock(play_pcm=played.append)
        with mock.patch.object(urllib.request, "urlopen", lambda r, timeout: self.Resp(quiet)), \
                mock.patch.object(gs, "_flite_speech", return_value=b"F" * 6400) as fl:
            self.assertEqual(gs.voiced_s(gs._resample_to_rate(quiet, 24000)), 0.0)
            pcm = b.play_greeting(handle, text)                   # the service never set greeting_floor: off
            self.assertEqual(len(pcm), 4 * bd.RATE * 2)
            self.assertEqual(played, [pcm])
            fl.assert_not_called()
            self.assertEqual(gs._speech_cache[("auto", text, False)], pcm)
            b.greeting_floor = False                             # as the service sets it with voicemail off
            self.assertIs(b.play_greeting(handle, text), pcm)     # cached
            b.greeting_floor = True                              # voicemail on: the floor refuses it
            self.assertEqual(b.play_greeting(handle, text), b"F" * 6400)
            fl.assert_called_once()

    def test_flite_only_never_asks_the_server_and_has_its_own_cache_entry(self):
        with mock.patch.object(gs, "_server_speech", return_value=b"S" * 6400) as srv, \
                mock.patch.object(gs, "_flite_speech", return_value=b"F" * 6400):
            self.assertEqual(gs.render_speech("hi", "flite"), b"F" * 6400)
            srv.assert_not_called()
            self.assertEqual(gs.render_speech("hi", "auto"), b"S" * 6400)

    def test_warming_never_raises(self):
        b = bd.DBusBackend.__new__(bd.DBusBackend)
        with mock.patch.object(bd, "render_speech", side_effect=RuntimeError("no voice at all")):
            b.warm_greeting("hi", "auto")


class TestStopNeverHangs(unittest.TestCase):
    """1d (review of 2cb87d5): a REAL pipe into a player that never reads (as an
    unlinked pw-play does not drain stdin). stop() must return promptly while a
    writer is stuck on that pipe; no mocks of the pipe or threads."""

    def _audio_with_stuck_player(self):
        import subprocess
        a = bd.CallAudio()
        a.player = subprocess.Popen(["sleep", "60"], stdin=subprocess.PIPE)   # a plain, blocking pipe
        self.addCleanup(a.player.kill)
        return a

    def _check(self, writer):
        import threading
        import time
        a = self._audio_with_stuck_player()
        t = threading.Thread(target=writer, args=(a,), daemon=True)
        t.start()
        time.sleep(0.5)                                  # the pipe is full; the writer waits
        self.assertTrue(t.is_alive())
        s = threading.Thread(target=a.stop, daemon=True)   # bounded wait even if stop() hangs
        s.start()
        s.join(3.0)
        self.assertFalse(s.is_alive(), "stop() blocked behind a stuck writer")
        t.join(2)
        self.assertFalse(t.is_alive(), "the writer did not give up")
        self.assertIsNotNone(a.player.poll())             # the player was ended

    def test_play_pcm_longer_than_the_pipe(self):
        def w(a):
            try:
                a.play_pcm(bytes(400000))                 # ~12 s of audio, 6x the pipe buffer
            except RuntimeError:
                pass
        self._check(w)

    def test_tx_socket_style_writes(self):
        def w(a):
            for _ in range(200):
                if not a._write_player(bytes(2560)):
                    return
        self._check(w)


if __name__ == "__main__":
    unittest.main()
