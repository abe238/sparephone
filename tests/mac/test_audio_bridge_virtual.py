"""Live call audio on Bumble's virtual controllers (work package 5 of the internal project notes (not published)).

The phone's side injects a tone as synchronous data packets; clients on audio-rx.sock and audio-tx.sock behave like
the voice agent's line. Every packet the Mac's controller receives is recorded with its time. Nothing opens USB
or a radio; sockets live in a temporary directory (ScoRig points SPAREPHONE_RUNTIME there). Run with
mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_audio_bridge_virtual
"""
import array
import asyncio
import logging
import math
import os
import socket
import threading
import time
import unittest
from pathlib import Path

import loadskip
import test_sco_virtual as TS
import test_session_virtual as T

from sparephone.macbt import bridge as BR
from sparephone.macbt import calls as C
from sparephone.macbt import lifecycle as M

until = T.until
OWNER, OTHER = T.OWNER, T.OTHER
FRAME = 640
MARK = bytes.fromhex("abcd") * 24        # a recognizable inbound byte pattern: it must never reach a file or a log


def tone(freq, rate, n, amp=9000, start=0):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * (start + i) / rate)) for i in range(n)]).tobytes()


def crossings(data):
    a = array.array("h")
    a.frombytes(data[:len(data) & ~1])
    return sum(1 for x, y in zip(a, a[1:]) if (x < 0) != (y < 0))


def rms(data):
    a = array.array("h")
    a.frombytes(data[:len(data) & ~1])
    return math.sqrt(sum(v * v for v in a) / max(1, len(a)))


class TxClient(threading.Thread):
    """The agent's line: retries connecting, then streams a 1 kHz tone at real time. `stop()` ends it."""

    def __init__(self, path, freq=1000, lead=0.24):
        super().__init__(daemon=True)
        self.path, self.freq, self.lead = path, freq, lead
        self.halt = threading.Event()
        self.connected_at = self.sock = None
        self.closed_by_peer = False

    def run(self):
        while not self.halt.is_set():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(self.path)
            except OSError:
                s.close()
                time.sleep(0.02)
                continue
            self.sock, self.connected_at = s, time.monotonic()
            s.settimeout(0.2)
            sent, start = 0, time.monotonic()
            try:
                while not self.halt.is_set():
                    due = (time.monotonic() - start + self.lead) * 16000
                    if sent * 1.0 < due:
                        s.sendall(tone(self.freq, 16000, 320, start=sent))
                        sent += 320
                    else:
                        time.sleep(0.004)
            except OSError:
                self.closed_by_peer = True
            finally:
                s.close()
            return

    def stop(self):
        self.halt.set()
        self.join(3)


class RxClient(threading.Thread):
    """A reader on audio-rx.sock: keeps (time, bytes) of everything it gets. `read=False` never reads."""

    def __init__(self, path, read=True):
        super().__init__(daemon=True)
        self.path, self.read = path, read
        self.got = []
        self.halt = threading.Event()
        self.eof = False
        self.connected = threading.Event()

    def run(self):
        while not self.halt.is_set():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(self.path)
            except OSError:
                s.close()
                time.sleep(0.02)
                continue
            self.connected.set()
            s.settimeout(0.05)
            while not self.halt.is_set():
                if not self.read:
                    time.sleep(0.02)
                    continue
                try:
                    data = s.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    self.eof = True
                    break
                if not data:
                    self.eof = True
                    break
                self.got.append((time.monotonic(), data))
            s.close()
            return

    def stop(self):
        self.halt.set()
        self.join(3)

    def data(self, since=0.0):
        return b"".join(d for t, d in self.got if t >= since)


class LiveRig(TS.ScoRig):
    TICK = 0.003

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clients = []
        self.injector = None
        self.rx_path = os.path.join(self.tmp.name, "audio-rx.sock")
        self.tx_path = os.path.join(self.tmp.name, "audio-tx.sock")

    async def asyncTearDown(self):
        if self.injector is not None:
            self.injector.cancel()
        for c in self.clients:
            c.stop()
        await super().asyncTearDown()

    def tx(self, **kw):
        c = TxClient(self.tx_path, **kw)
        self.clients.append(c)
        c.start()
        return c

    def rx(self, **kw):
        c = RxClient(self.rx_path, **kw)
        self.clients.append(c)
        c.start()
        return c

    def inject_tone(self, freq=1000, data=None):
        """The phone's audio: 24-sample packets every 3 ms, from now on, until cancelled."""
        async def run():
            n = 0
            while True:
                sco = self.rec.sco if self.rec is not None else None
                if sco is not None:
                    chunk = data if data is not None else tone(freq, 8000, 24, start=n)
                    self.mac_ctrl.inject_sco(sco.handle, chunk)
                    n += 24
                await asyncio.sleep(self.TICK)
        self.injector = asyncio.ensure_future(run())

    def nonzero(self, since=0.0):
        return [(t, u) for t, u in self.mac_ctrl.sco_log if t >= since and any(u)]

    async def attached(self):
        """An answered call with the audio link up and the handle attached. Returns (handle, path)."""
        handle, path = await self.with_audio()
        await until(lambda: self.handler._pub.audio_ok, what="permission")
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        return handle, path

    async def flowing(self):
        handle, path = await self.attached()
        await until(lambda: self.rec.bridge is not None and self.rec.bridge.driving, what="the bridge to open")
        return handle, path


class NoPermissionTests(LiveRig):
    async def test_a_client_streaming_from_ring_time_gets_zeros_only_until_permission(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        tx, rx = self.tx(), self.rx()
        call = await self.ringing()
        await self.session.answer(self.job(), call["path"])
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the answered call")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        await until(lambda: self.mac_ctrl.sco_sdu_count > 20, what="silence")
        self.assertFalse(os.path.exists(self.tx_path), "no socket exists before the first attach")
        self.assertIsNone(tx.connected_at)
        self.assertEqual(self.nonzero(), [])
        await until(lambda: self.handler._pub.audio_ok, what="permission")
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        await until(lambda: self.nonzero(), what="the agent's tone on the wire")
        self.assertTrue(os.path.exists(self.tx_path) and os.path.exists(self.rx_path))

    async def test_a_withheld_answer_ok_never_lets_a_byte_of_the_agent_through(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        tx = self.tx()
        call = await self.ringing()
        self.phone.withhold_ok("ATA")
        with self.assertRaises(TimeoutError):
            await self.session.answer(self.job(), call["path"])
        self.phone.release_held_oks()
        self.rig.esco_request()
        await asyncio.sleep(1.0)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertEqual(self.nonzero(), [])
        self.assertFalse(os.path.exists(self.tx_path))

    async def test_a_dial_with_a_withheld_ok_and_a_matching_active_call_and_the_link_up_gets_zeros_only(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        tx = self.tx()
        self.phone.withhold_ok("ATD")
        with self.assertRaises(TimeoutError):
            await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1, "the dialed call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs[0]["state"] == "active", "the call to be answered")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        await asyncio.sleep(1.0)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertEqual(self.nonzero(), [])
        self.assertFalse(os.path.exists(self.tx_path))

    async def test_a_dial_confirmed_after_its_job_expired_gets_zeros_only(self):
        from sparephone.macbt import loop as L
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        tx = self.tx()
        self.phone.withhold_ok("ATD")
        job = self.job()
        task = asyncio.ensure_future(self.session.dial(job, OWNER))
        await until(lambda: job.state == L.SENT, what="the dial to be sent")
        with job.lock:
            job.expired = True
        self.phone.release_held_oks()
        await asyncio.wait_for(task, 5)
        await self.wait_calls(lambda cs: len(cs) == 1, "the dialed call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs[0]["state"] == "active", "the call to be answered")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        await asyncio.sleep(1.0)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertEqual(self.nonzero(), [])

    async def test_a_handset_call_never_gets_a_socket_or_a_byte(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        tx, rx = self.tx(), self.rx()
        self.phone.start_outgoing_on_handset(OTHER)
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the handset call")
        self.rig.esco_request()
        await asyncio.sleep(1.0)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertEqual(self.nonzero(), [])
        self.assertFalse(os.path.exists(self.tx_path) or os.path.exists(self.rx_path))
        self.assertFalse(rx.connected.is_set())


class DataPathTests(LiveRig):
    async def test_an_injected_inbound_tone_reaches_a_receive_client_at_16_khz(self):
        self.start()
        rx = self.rx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: len(rx.data()) > FRAME * 40, what="far-side frames")
        data = rx.data()
        self.assertEqual(len(data) % 2, 0)
        body = data[FRAME * 5:FRAME * 35]
        self.assertAlmostEqual(crossings(body) / (len(body) / 2 / 16000) / 2, 1000, delta=60)
        self.assertGreater(rms(body), 3000)
        sizes = {len(d) for _, d in rx.got}
        self.assertTrue(all(len(d) % FRAME == 0 for _, d in rx.got), sizes)
        counters = self.rec.bridge.counters()
        self.assertGreater(counters["rx_packets"], 100)
        self.assertEqual(counters["rx_packet_sizes"].get(48), counters["rx_packets"])

    async def test_a_tone_written_to_the_transmit_socket_reaches_the_controller_decimated(self):
        self.start()
        self.tx()
        handle, _ = await self.flowing()
        await until(lambda: len(self.nonzero()) > 150, what="the agent's tone on the wire")
        wire = b"".join(u for t, u in self.mac_ctrl.sco_log if any(u))
        body = wire[3000:-480]
        self.assertAlmostEqual(crossings(body) / (len(body) / 2 / 8000) / 2, 1000, delta=60)
        self.assertGreater(rms(body), 3000)
        self.assertTrue(all(len(u) in (48, 120) for _, u in self.mac_ctrl.sco_log))

    async def test_the_far_side_hears_zeros_and_the_bytes_leave_at_the_link_rate_across_permission_toggles(self):
        self.start()
        self.tx()
        handle, _ = await self.flowing()
        start_log = len(self.mac_ctrl.sco_log)
        t0 = time.monotonic()
        for _ in range(4):
            self.rec.bridge.gate.suspend("test")
            await asyncio.sleep(0.25)
            self.rec.bridge.tick()
            await asyncio.sleep(0.25)
        elapsed = time.monotonic() - t0
        sent = sum(len(u) for t, u in self.mac_ctrl.sco_log[start_log:])
        self.assertLessEqual(sent, 16000 * elapsed * 1.05 + 16 * 45 + 240,
                             "the silence sender and the bridge must never both feed the transport")

    async def test_nothing_from_the_call_reaches_a_file_or_a_log(self):
        # Every level, not just WARNING (design review S3): a DEBUG or INFO line carrying audio must be seen here.
        import logging
        everything = logging.Handler(level=1)
        everything.emit = lambda record: self.catcher.lines.append(f"{record.name}: {record.getMessage()}")
        pkg = logging.getLogger("sparephone")
        before = pkg.level
        pkg.setLevel(1)
        pkg.addHandler(everything)
        self.addCleanup(lambda: (pkg.removeHandler(everything), pkg.setLevel(before)))
        self.start()
        rx = self.rx()
        self.tx()
        handle, _ = await self.flowing()
        self.inject_tone(data=MARK)
        await until(lambda: len(rx.data()) > FRAME * 30, what="far-side frames")
        text = "\n".join(self.catcher.lines)
        self.assertNotIn("abcd" * 4, text.lower())
        import re
        self.assertIsNone(re.search(r"[0-9a-f]{17,}", text.lower()))
        # The service's own lines only: a busy machine makes asyncio log slow-callback reprs of its tasks (long, and not ours).
        ours = [line for line in self.catcher.lines if line.startswith("sparephone")]
        self.assertIsNone(re.search(r"\\x[0-9a-f]{2}|\bb['\"]|bytearray|array\('h'", "\n".join(ours).lower()),
                          "a log line carries a byte string repr")
        self.assertTrue(all(len(line) < 300 for line in ours), "a log line is suspiciously long")
        for root, _dirs, files in os.walk(self.tmp.name):
            for name in files:
                path = Path(root) / name
                if path.is_socket():
                    continue
                self.assertNotIn(MARK[:8], path.read_bytes(), str(path))


class SuspensionTests(LiveRig):
    async def test_repeated_inconsistent_lists_stop_both_directions_and_a_consistent_one_reopens(self):
        from bumble import hfp
        self.start()
        rx, tx = self.rx(), self.tx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: self.nonzero() and len(rx.data()) > FRAME * 20, what="audio both ways")
        event_at = time.monotonic()
        self.phone.update_ag_indicator(hfp.AgIndicator.CALL_HELD, 1)       # the indicators now contradict every list
        await asyncio.sleep(0.15)
        bound = event_at + 0.15
        quiet_from = time.monotonic()
        before_units, before_frames = len(self.nonzero(bound)), len(rx.data(bound))
        await asyncio.sleep(1.5)                                          # repeated inconsistent lists
        self.assertEqual(len(self.nonzero(bound)), 0, "no agent byte after the event")
        self.assertEqual(len(rx.data(bound)), 0, "no caller frame after the event")
        self.assertFalse(self.rec.bridge.retired)
        self.assertGreaterEqual(self.rec.bridge.gate.suspensions, 1)
        self.assertTrue(self.handler.audio_alive(handle), "a call event is a suspension, not a retirement")
        self.phone.update_ag_indicator(hfp.AgIndicator.CALL_HELD, 0)       # consistent again
        await until(lambda: self.nonzero(quiet_from + 1.5), timeout=8, what="the agent's tone to return")
        await until(lambda: rx.data(quiet_from + 1.5), timeout=8, what="the caller's tone to return")
        self.assertFalse(self.rec.bridge.retired)

    async def test_a_call_setup_indicator_retires_the_bridge_and_clearing_it_does_not_reopen_it(self):
        """Design review B1: a hidden waiting caller can show up only as the call-setup indicator (no list row)."""
        from bumble import hfp
        self.start()
        rx, tx = self.rx(), self.tx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: self.nonzero() and len(rx.data()) > FRAME * 20, what="audio both ways")
        bridge = self.rec.bridge
        self.phone.update_ag_indicator(hfp.AgIndicator.CALL_SETUP, 1)
        await until(lambda: bridge.retired, what="retirement by the call-setup indicator")
        self.assertEqual(bridge.gate.reason, "another call")
        t = time.monotonic() + 0.1
        self.phone.update_ag_indicator(hfp.AgIndicator.CALL_SETUP, 0)
        await asyncio.sleep(1.5)
        self.assertEqual((len(self.nonzero(t)), len(rx.data(t))), (0, 0), "a retired bridge never reopens")
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_a_waiting_call_retires_the_bridge_and_its_end_does_not_reopen_it(self):
        """Design review B1: a second call can be handed this call's serial (End & Accept), so a waiting call is a
        retirement, not a suspension. Nothing flows after it, even once the waiting call is gone."""
        self.start()
        rx, tx = self.rx(), self.tx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: self.nonzero() and len(rx.data()) > FRAME * 20, what="audio both ways")
        bridge = self.rec.bridge
        self.phone.ring(OTHER)
        await self.wait_calls(lambda cs: len(cs) == 2, "the second call")
        t = time.monotonic() + 0.1
        await until(lambda: bridge.retired, what="retirement")
        await asyncio.sleep(0.5)
        self.assertEqual(len(self.nonzero(t)), 0)
        self.assertEqual(len(rx.data(t)), 0)
        self.assertFalse(self.handler.audio_alive(handle))
        self.phone.calls[:] = [c for c in self.phone.calls if c.number != OTHER]
        self.phone.sync()
        await asyncio.sleep(1.0)
        self.assertEqual(len(self.nonzero(t)), 0, "a retired bridge never reopens")
        self.assertEqual(len(rx.data(t)), 0)


class RetirementTests(LiveRig):
    async def test_the_phone_closing_the_audio_link_retires_the_bridge_and_closes_everything(self):
        self.start()
        rx, tx = self.rx(), self.tx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: self.nonzero() and len(rx.data()) > FRAME * 20, what="audio both ways")
        bridge = self.rec.bridge
        t = time.monotonic()
        await (await self.phone_link()).disconnect()
        await until(lambda: bridge.retired, what="retirement")
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertTrue(self.session.book.claims[0].audio_lost)
        await until(lambda: rx.eof and tx.closed_by_peer or not os.path.exists(self.rx_path), what="clients closed")
        self.assertFalse(os.path.exists(self.rx_path) or os.path.exists(self.tx_path))
        self.assertEqual(len(self.nonzero(t + 0.05)), 0)
        self.assertEqual(self.handler.status()["audio"]["retirements"], 1)

    async def test_a_replacement_link_carries_zeros_only_and_gets_no_sockets(self):
        self.start()
        tx = self.tx()
        handle, _ = await self.flowing()
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        t = time.monotonic()
        self.rig.esco_request()
        await until(self.sco_is_up, what="the replacement link")
        await asyncio.sleep(0.8)
        self.assertEqual(len(self.nonzero(t)), 0)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertFalse(os.path.exists(self.tx_path))

    async def test_a_replacement_link_never_heals_a_loss_when_the_link_dropped_before_any_attach(self):
        """Design review R3 (sco.py, `_on_sco_up`): without a bridge nothing else marks the handle dead, so the new
        link must not clear `sender_dead` while the claim carries the latched loss."""
        self.start()
        handle, _ = await self.with_audio()                      # the link is up; nobody attached
        self.assertIsNone(self.rec.bridge)
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertTrue(self.session.book.claims[0].audio_lost)
        self.assertTrue(handle.sender_dead)
        self.rig.esco_request()
        await until(self.sco_is_up, what="the replacement link")
        await asyncio.sleep(0.5)
        self.assertTrue(handle.sender_dead, "a new link must not heal a latched loss")
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_a_second_audio_link_is_refused_and_the_first_keeps_flowing(self):
        self.start()
        tx = self.tx()
        handle, _ = await self.flowing()
        await until(lambda: self.nonzero(), what="audio")
        rejects = self.handler.rejects
        self.rig.esco_request()                                    # a second request while one link is up
        await until(lambda: self.handler.rejects > rejects, what="the second request to be rejected")
        await asyncio.sleep(0.4)
        self.assertEqual(len(self.mac_ctrl.accept_log), 1, "only the first link was ever accepted")
        self.assertFalse(self.rec.bridge.retired)
        self.assertTrue(self.handler.audio_alive(handle))
        t = time.monotonic()
        await until(lambda: self.nonzero(t), what="audio after the refusal")

    async def test_an_isochronous_error_retires_the_inbound_stream_at_once(self):
        self.start()
        rx = self.rx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: len(rx.data()) > FRAME * 10, what="frames")
        t = time.monotonic()
        logging.getLogger("bumble.transport.usb").warning("ISO packet status error: 3")
        await until(lambda: self.rec.bridge.retired, timeout=1.0, what="retirement within a second")
        self.assertEqual(self.rec.bridge.counters()["iso_retired"], 1)
        self.assertFalse(self.handler.audio_alive(handle))
        await asyncio.sleep(0.3)
        self.assertEqual(len(rx.data(t + 0.1)), 0)

    async def test_an_inbound_stall_retires_after_one_second_and_the_service_would_hang_up(self):
        self.start()
        rx = self.rx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: len(rx.data()) > FRAME * 10, what="frames")
        self.injector.cancel()
        await until(lambda: self.rec.bridge.retired, timeout=3.0, what="the stall to retire the stream")
        self.assertEqual(self.rec.bridge.counters()["rx_stalled"], 1)
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_audio_stop_removes_both_sockets_and_attach_never_returns_true_after_it(self):
        self.start()
        rx, tx = self.rx(), self.tx()
        handle, _ = await self.flowing()
        await until(lambda: rx.connected.is_set(), what="the rx client to be accepted")
        bridge = self.rec.bridge
        await self.to_thread(self.handler.audio_stop, handle)
        self.assertTrue(bridge.retired)
        self.assertFalse(os.path.exists(self.rx_path) or os.path.exists(self.tx_path))
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        await until(lambda: rx.eof, what="the rx client to see the end")

    async def test_a_usb_fault_retires_at_once(self):
        self.start()
        tx = self.tx()
        handle, _ = await self.flowing()
        bridge = self.rec.bridge
        self.handler.note_usb_fault()
        self.assertTrue(bridge.retired)
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_the_link_teardown_retires(self):
        self.start()
        handle, _ = await self.flowing()
        bridge = self.rec.bridge
        await self.mgr.shutdown()
        self.assertTrue(bridge.retired)
        self.assertFalse(os.path.exists(self.rx_path))


class FlushAndClientsTests(LiveRig):
    async def test_a_transmit_client_writing_faster_than_real_time_does_not_end_the_link(self):
        """Design review S1. The reviewer's three reproductions ended the phone link 2.6 to 3.4 s after an unpaced writer
        started, and ran with `tracemalloc` on (it slows every Python line several times over, so the resampler's
        unbounded work starved the event loop). Here: the same writer, a stalled reader and a live one, `tracemalloc` on.
        Without the socket throttle this ends the link in about 2.5 s (LINK_LOST, bridge retired); it was run twice
        before the fix and failed twice."""
        import collections
        import tracemalloc
        loadskip.skip_if_loaded(self, "this test needs the loop to be starved by the writer alone, not by other processes")
        self.start()
        live, stalled = self.rx(), self.rx(read=False)
        live.got = collections.deque(maxlen=4)
        handle, _ = await self.flowing()
        halt = threading.Event()
        sent = []

        def blast():
            chunk = tone(1000, 16000, 3200)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.2)
            try:
                s.connect(self.tx_path)
                while not halt.is_set():
                    try:
                        s.sendall(chunk)
                        sent.append(len(chunk))
                    except socket.timeout:
                        pass
            except OSError:
                pass
            finally:
                s.close()
        thread = threading.Thread(target=blast, daemon=True)
        self.addCleanup(halt.set)
        self.inject_tone(1000)
        bridge = self.rec.bridge
        tracemalloc.start()
        self.addCleanup(lambda: tracemalloc.is_tracing() and tracemalloc.stop())
        thread.start()
        await asyncio.sleep(10.0)
        self.assertFalse(bridge.retired, bridge.gate.reason)
        self.assertEqual(self.mgr.state, M.READY, "the phone link must stay up")
        self.assertTrue(self.handler.audio_alive(handle), "the link must survive an unpaced writer")
        self.assertLess(sum(sent), 32000 * 2 * 12, "the writer was slowed to about twice real time")

    async def test_flush_with_a_backlog_returns_seconds_and_only_the_budget_still_plays(self):
        self.start()
        handle, _ = await self.flowing()
        self.inject_tone(1000)                  # a call with sound: the 1 s inbound stall watch must not retire it
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(self.tx_path)
        self.addCleanup(c.close)
        c.sendall(tone(1000, 16000, 16000 * 3, amp=9000))                # 3 s at once (a second of it at full speed)
        await until(lambda: self.nonzero(), what="the tone to start")
        await asyncio.sleep(0.3)
        t = time.monotonic()
        dropped = await self.to_thread(self.handler.audio_flush, handle)
        self.assertGreater(dropped, 1.0)         # 3 s offered, a second at full speed and the rest at twice real time
        await asyncio.sleep(2.5)                # long enough for anything still unread in the socket to come through
        late = sum(len(u) for _, u in self.nonzero(t + 0.0))
        self.assertLessEqual(late, 16 * 45 + 48, "at most the 45 ms budget plays after a flush")
        self.assertEqual(self.rec.bridge.counters()["tx_queued_s"], 0, "speech still unread in the socket at the flush")
        self.assertEqual(self.rec.bridge.counters()["tx_flushes"], 1)

    async def test_a_stalled_receive_client_loses_frames_and_the_call_is_untouched(self):
        self.start()
        stuck, live = self.rx(read=False), self.rx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: len(live.data()) > FRAME * 150, timeout=10, what="frames to the live reader")
        self.assertFalse(self.rec.bridge.retired)
        self.assertTrue(self.handler.audio_alive(handle))
        self.assertGreater(self.rec.bridge.counters()["rx_frames_dropped"], 0)

    async def test_a_second_writer_is_refused_and_counted_and_the_first_is_untouched(self):
        self.start()
        first = self.tx()
        handle, _ = await self.flowing()
        await until(lambda: first.connected_at is not None, what="the first writer")
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        second.connect(self.tx_path)
        self.addCleanup(second.close)
        second.settimeout(2)
        self.assertEqual(second.recv(10), b"")
        await until(lambda: self.rec.bridge.counters()["tx_refused"] == 1, what="the refusal to be counted")
        report = self.handler.routing_report()
        self.assertEqual(report["bad_feeders"], [], "a refused writer is a count, never a sticky feeder violation")
        self.assertFalse(first.closed_by_peer)

    async def test_status_carries_the_counters_and_the_priority_state(self):
        self.start()
        self.tx(), self.rx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: self.rec.bridge.counters()["rx_frames"] > 20, what="frames")
        audio = self.handler.status()["audio"]
        for key in ("rx_frames", "rx_bad_packets", "rx_odd_length", "rx_packet_sizes", "iso_retired", "rx_stalled",
                    "tx_units", "tx_underruns", "tx_dropped_s", "tx_refused", "peer_refused", "out_empty",
                    "out_backlog_max_ms", "suspensions", "retirements", "out_source"):
            self.assertIn(key, audio)
        self.assertEqual(audio["out_source"], "model")
        self.assertIn("effective", audio["qos"])
        self.assertLessEqual(audio["out_backlog_max_ms"], 45.0)


class DecisionFastPathTests(LiveRig):
    """A request is decided from the last list when it is young, consistent and no call event arrived since."""

    async def request_with(self, backdate):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        call = await self.ringing()
        await self.session.answer(self.job(), call["path"])
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the answered call")
        link = self.link
        reads = []
        real = link.fresh_calls

        async def counting(cap=1.0):
            reads.append(cap)
            return await real(cap)

        link.fresh_calls = counting
        await asyncio.sleep(0.3)
        link.hf.call_events_applied = link.hf.call_events
        link.publish(True, fresh=True)
        if backdate:
            link.last_taken -= 0.4 + backdate                      # older than FAST_LIST_AGE, younger than the stale bound
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        return reads

    async def test_a_young_consistent_list_decides_without_reading_a_new_one(self):
        self.assertEqual(await self.request_with(0.0), [])

    async def test_an_older_list_is_read_again_first(self):
        self.assertEqual(len(await self.request_with(0.3)), 1)


if __name__ == "__main__":
    unittest.main()
