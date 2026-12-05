"""Work package 6: the real PhoneService on the real BumbleBackend, with live call audio (virtual controllers).

The voice agent's own line (sparephone.voice.line.ServiceLine) speaks the documented socket protocol to the Mac route;
the control ops it uses (status, audio_flush, hangup) are answered by the real service object. Nothing opens USB or a
radio. Run with mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_audio_service_virtual
"""
import array
import asyncio
import math
import os
import socket
import threading
import time
import unittest

import fakephone as F
import loadskip
import test_service_virtual as SV

from sparephone import paths
from sparephone import status as S
from sparephone.voice import line as voiceline
from bumble import hfp

OWNER = SV.OWNER
FRAME = 640


def tone16(freq, n, start=0, amp=9000):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * (start + i) / 16000)) for i in range(n)]).tobytes()


def tone8(freq, n, start=0, amp=9000):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * (start + i) / 8000)) for i in range(n)]).tobytes()


def crossings(data):
    a = array.array("h")
    a.frombytes(data[:len(data) & ~1])
    return sum(1 for x, y in zip(a, a[1:]) if (x < 0) != (y < 0))


class LiveServiceCase(SV.ServiceCase):
    def setUp(self):
        super().setUp()
        self.line = None

    def tearDown(self):
        if self.line is not None:
            self.line.close()

    def request(self, op, args=None, timeout=5):
        """What client.request would return for the control socket, answered by the service object itself."""
        args = args or {}
        if op == "status":
            return self.svc.op_status()
        if op == "audio_flush":
            return self.svc.op_audio_flush(**args)
        if op == "hangup":
            return self.svc.op_hangup(**args)
        raise AssertionError(op)

    def inject(self, data):
        sco = self.backend._sco._rec.sco
        self.rig.phone_rig.ctrl_mac.inject_sco(sco.handle, data)

    def start_far_side(self, freq=1000):
        """The phone's side of the call carries a tone, in place of the zeros the base class sends."""
        ctrl = self.rig.phone_rig.ctrl_mac
        inbound = getattr(self, "_inbound_task", None)
        if inbound is not None:
            self.on_loop(inbound.cancel)

        async def run():
            n = 0
            while True:
                sco = getattr(getattr(self.backend._sco, "_rec", None), "sco", None)
                if sco is not None:
                    ctrl.inject_sco(sco.handle, tone8(freq, 24, n))
                    n += 24
                await asyncio.sleep(0.003)
        task = self.on_loop(lambda: asyncio.ensure_future(run()))
        self.addCleanup(lambda: self.on_loop(task.cancel))

    def wire(self):
        return [u for t, u in self.rig.phone_rig.ctrl_mac.sco_log]

    def open_line(self):
        call_id = self.svc.op_status()["call"]["call_id"]
        self.line = voiceline.ServiceLine(call_id, request=self.request, probe_s=0.05)
        return self.line


class AttachTests(LiveServiceCase):
    def test_an_answered_allowlisted_call_reaches_call_audio_with_both_sockets_already_there(self):
        self.boot()
        self.ring(OWNER)
        self.wait_state("incoming", "the incoming call")
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "an active call")
        self.on_loop(lambda: self.rig.phone_rig.esco_request())
        self.start_far_side()
        seen = []
        self.until(lambda: seen.append((os.path.exists(paths.audio_rx_socket()), os.path.exists(paths.audio_tx_socket())))
                   or self.svc.audio_attached, 8, "call.audio")
        self.assertEqual(seen[-1], (True, True), "the sockets must exist before call.audio turns true")
        self.assertTrue(self.svc.op_status()["call"]["audio"])

    def test_a_request_three_seconds_after_the_answer_attaches_inside_the_grace(self):
        self.boot()
        self.ring(OWNER)
        self.wait_state("incoming", "the incoming call")
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "an active call")
        time.sleep(3.0)
        self.on_loop(lambda: self.rig.phone_rig.esco_request())
        self.start_far_side()
        self.until(lambda: self.svc.audio_attached, 5, "the attach after a 3 s request")
        self.assertEqual(self.count("AT+CHUP"), 0)

    def test_a_request_that_never_comes_after_the_answer_is_too_late_and_the_call_fails_closed(self):
        self.boot()
        self.ring(OWNER)
        self.wait_state("incoming", "the incoming call")
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "an active call")
        self.until(lambda: self.count("AT+CHUP") >= 1, 22, "the fail-closed hang-up")   # the 15 s grace, then the hang-up
        self.assertFalse(self.svc.audio_attached)
        self.assertEqual([u for u in self.wire() if any(u)], [])


class LineTests(LiveServiceCase):
    def test_the_voice_agents_line_hears_the_far_side_and_its_tone_reaches_the_controller(self):
        loadskip.skip_if_loaded(self, "it counts audio delivered in a fixed 3 s of wall clock")
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side(1000)
        line = self.open_line()
        heard = bytearray()
        end = time.monotonic() + 3.0
        sent = 0
        start = time.monotonic()
        while time.monotonic() < end:
            heard += b"".join(line.read_frames())
            due = int((time.monotonic() - start + 0.24) * 16000 / 320)
            while sent < due:
                line.write(tone16(600, 320, start=sent * 320))
                sent += 1
            time.sleep(0.01)
        self.assertGreater(len(heard), FRAME * 80)
        body = bytes(heard[FRAME * 10:FRAME * 70])
        self.assertAlmostEqual(crossings(body) / (len(body) / 2 / 16000) / 2, 1000, delta=70)
        wire = b"".join(u for u in self.wire() if any(u))
        self.assertGreater(len(wire), 16000)
        body = wire[4000:-1000]
        self.assertAlmostEqual(crossings(body) / (len(body) / 2 / 8000) / 2, 600, delta=60)

    def test_op_audio_flush_returns_the_seconds_dropped_and_the_speech_breaks_off(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        line = self.open_line()
        tx = line._tx
        tx.settimeout(2)
        tx.sendall(tone16(500, 16000 * 3))                           # 3 s at once, as a long reply would arrive
        self.until(lambda: any(any(u) for u in self.wire()), 5, "the speech on the wire")
        time.sleep(0.3)
        reply = self.svc.op_audio_flush()
        self.assertEqual(reply["status"], S.OK)
        self.assertGreater(reply["dropped_s"], 1.5)
        mark = len(self.wire())
        time.sleep(0.6)
        late = sum(len(u) for u in self.wire()[mark:] if any(u))
        self.assertLessEqual(late, 16 * 45 + 48)

    def test_a_hangup_cuts_both_directions(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        line = self.open_line()
        line._tx.settimeout(2)
        line._tx.sendall(tone16(500, 16000))
        self.until(lambda: any(any(u) for u in self.wire()), 5, "the speech on the wire")
        self.assertEqual(self.svc.op_hangup()["status"], S.OK)
        self.until(lambda: self.count("AT+CHUP") == 1, 5, "AT+CHUP")
        self.until(lambda: not os.path.exists(paths.audio_rx_socket()), 8, "the sockets to go")
        mark = len(self.wire())
        time.sleep(0.5)
        self.assertEqual([u for u in self.wire()[mark:] if any(u)], [])
        self.until(lambda: line.read_frames() == [] and line.closed(), 3, "the rx client to see the end")

    def test_the_phone_closing_the_audio_link_mid_call_hangs_up_at_once(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        rec = self.backend._sco._rec

        async def drop():
            for link in list(self.rig.phone_rig.phone.sco_links.values()):
                await link.disconnect()
        self.on_loop(drop)
        self.until(lambda: self.count("AT+CHUP") >= 1, 6, "the service to hang up after the lost audio link")
        self.assertEqual(rec.bridge.retired, True)


class FaultInjectionTests(LiveServiceCase):
    """The armed, one-shot USB fault trigger of the hardware session, against the real service on virtual controllers."""

    def armed(self, value):
        from unittest import mock
        patch = mock.patch.dict(os.environ, {"SPAREPHONE_BUMBLE_FAULT_INJECTION": value} if value else {})
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, word=b"INJECT\n"):
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(5)
        c.connect(str(paths.runtime_dir() / "fault-inject.sock"))
        try:
            c.sendall(word)
            return c.recv(100)
        finally:
            c.close()

    def test_not_armed_no_socket_exists(self):
        os.environ.pop("SPAREPHONE_BUMBLE_FAULT_INJECTION", None)
        self.boot()
        self.answered_with_audio(OWNER)
        self.assertFalse((paths.runtime_dir() / "fault-inject.sock").exists())

    def test_armed_but_with_no_call_it_refuses_and_nothing_happens(self):
        self.armed("1")
        self.boot()
        self.assertTrue(self.ask().startswith(b"REFUSED no owned call"))
        self.assertEqual(self.count("AT+CHUP"), 0)
        self.assertEqual(self.backend.link_status()["state"], SV.M.READY)

    def test_armed_with_a_call_one_word_takes_the_usb_fault_path_once(self):
        self.armed("1")
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        self.assertEqual(self.ask(b"nope\n")[:7], b"REFUSED")
        self.assertEqual(self.ask(), b"OK\n")
        self.until(lambda: self.backend.link_status()["state"] == SV.M.FATAL, 10, "FATAL")
        self.until(lambda: self.count("AT+CHUP") == 1, 10, "the one AT+CHUP of choice 3A")
        self.until(lambda: not self.backend.link_status()["orphaned_call"], 5, "the hang-up confirmed")
        self.assertFalse((paths.runtime_dir() / "fault-inject.sock").exists(), "one shot: the socket is gone")


class CallWaitingTests(LiveServiceCase):
    """Design review B1, end to end through the service: a second call retires the audio, and the service's own hang-up
    must never land on a call that is not ours (the tracker can hand our serial to the person's call)."""

    def _waiting_then(self, after):
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        time.sleep(0.8)
        phone = self.phone
        self.on_loop(lambda: (phone._add(F.DIR_IN, F.ST.WAITING, None, None), phone.sync(), phone.send_ring()))
        self.until(lambda: self.backend._sco._rec.bridge.retired, 5, "the bridge retired by the second call")
        time.sleep(0.5)
        self.assertEqual(self.count("AT+CHUP"), 0, "no hang-up while a second call exists")
        self.on_loop(lambda: after(phone))

    def test_end_and_accept_the_persons_call_is_never_hung_up_by_the_service(self):
        def end_and_accept(phone):
            phone.calls[:] = [F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp.CallInfoMode.VOICE,
                                   multi_party=hfp.CallInfoMultiParty.NOT_IN_CONFERENCE, number=None, type=None)]
            phone.sync()
        self._waiting_then(end_and_accept)
        self.holds(lambda: self.count("AT+CHUP") == 0 and len(self.phone.calls) == 1, 4.0,
                   "the person's call left alone (no AT+CHUP, still up)")

    def _end_and_accept(self, phone):
        phone.calls[:] = [F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp.CallInfoMode.VOICE,
                               multi_party=hfp.CallInfoMultiParty.NOT_IN_CONFERENCE, number=None, type=None)]
        phone.sync()

    def _doubted_state(self):
        link = self.backend._sco._rec.link
        self.until(lambda: len(link.tracker.calls(listed_only=True)) == 1
                   and link.book.claim_for(link.tracker.calls(listed_only=True)[0].serial).identity_doubt,
                   5, "one numberless row under our claim, in doubt")
        time.sleep(0.5)
        return link

    def test_a_doubted_call_is_not_hung_up_by_a_usb_fault(self):
        self._waiting_then(self._end_and_accept)
        link = self._doubted_state()
        self.assertFalse(self.on_loop(link._claimed_sole_call), "a call whose identity is in doubt is not claimed")
        self.backend._usb_fault("injected for the test")
        self.until(lambda: self.backend.link_status()["state"] == SV.M.FATAL, 10, "FATAL")
        self.holds(lambda: self.count("AT+CHUP") == 0 and len(self.phone.calls) == 1, 3.0,
                   "no hang-up on the person's call after a USB fault")

    def test_a_doubted_call_is_not_hung_up_by_a_guard_trip(self):
        self._waiting_then(self._end_and_accept)
        link = self._doubted_state()
        self.assertFalse(self.on_loop(link._chup_on_trip), "the guard may not write AT+CHUP on a doubted call")
        self.assertFalse(self.on_loop(lambda: link.hf.hangup_on_fail))

    def test_after_doubt_the_audio_link_goes_back_to_the_phone_and_nothing_is_hung_up(self):
        """Review F3: a swap that leaves ONE row (here a numberless row at our index) retires the bridge while the
        claim still reads confirmed, so audio_stop kept the link up on the person's call, silent."""
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        time.sleep(0.8)
        rec = self.backend._sco._rec
        self.assertIsNotNone(rec.sco)
        self.on_loop(lambda: (self.phone.calls.__setitem__(slice(None), [F.CI(
            index=self.phone.calls[0].index, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp.CallInfoMode.VOICE,
            multi_party=hfp.CallInfoMultiParty.NOT_IN_CONFERENCE, number=None, type=None)]), self.phone.sync()))
        self.until(lambda: rec.bridge.retired, 6, "the bridge retired by the swap")
        self.until(lambda: rec.sco is None and not self.rig.phone_rig.phone.sco_links, 6,
                   "the audio link released back to the phone")
        self.holds(lambda: self.count("AT+CHUP") == 0 and len(self.phone.calls) == 1, 2.0,
                   "no hang-up, the person's call still up on the phone")

    def test_an_undoubted_owned_call_is_still_hung_up_exactly_once_by_a_usb_fault(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        link = self.backend._sco._rec.link
        self.assertTrue(self.on_loop(link._claimed_sole_call))
        self.assertTrue(self.on_loop(link._chup_on_trip))
        self.backend._usb_fault("injected for the test")
        self.until(lambda: self.count("AT+CHUP") == 1, 10, "the one AT+CHUP of choice 3A")
        time.sleep(1.0)
        self.assertEqual(self.count("AT+CHUP"), 1)

    def test_the_waiting_caller_giving_up_lets_the_service_end_its_own_call_as_before(self):
        def waiting_leaves(phone):
            phone.calls[:] = [c for c in phone.calls if c.status != F.ST.WAITING]
            phone.sync()
        self._waiting_then(waiting_leaves)
        self.until(lambda: self.count("AT+CHUP") == 1, 8, "the service ending its own call, whose row carries our number")
        self.until(lambda: not self.phone.calls, 5, "our call gone")


class StatusTests(LiveServiceCase):
    def test_link_status_carries_the_audio_counters(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        self.until(lambda: self.backend.link_status().get("audio", {}).get("rx_packets", 0) > 20, 5, "counters")
        audio = self.backend.link_status()["audio"]
        for key in ("rx_frames", "rx_packet_sizes", "tx_units", "out_backlog_max_ms", "suspensions", "retirements",
                    "out_source", "qos"):
            self.assertIn(key, audio)

    def test_a_refused_writer_and_a_foreign_user_do_not_make_the_routing_check_fail(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self.start_far_side()
        first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        first.connect(str(paths.audio_tx_socket()))
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        second.connect(str(paths.audio_tx_socket()))
        second.settimeout(2)
        self.assertEqual(second.recv(10), b"")
        report = self.backend.routing_check()
        self.assertEqual((report["ok"], report["bad_feeders"], report["bad_links"]), (True, [], []))
        first.close()
        second.close()

    def test_play_greeting_without_call_audio_refuses_and_says_so(self):
        self.boot()
        from unittest import mock
        from sparephone import greeting_speech
        from sparephone.macbt import audio as audiomod
        with mock.patch.object(greeting_speech, "render_speech", return_value=b"\0" * 640), \
                self.assertRaises(RuntimeError) as caught:
            self.backend.play_greeting(audiomod.MacAudio(), "hello")
        self.assertIn("not attached", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
