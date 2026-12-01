"""sparephone.macbt.bridge: permission per unit and per frame, the constant-work sink, the watermark pacer, the ISO
flag, the stall timer, the stop bounds on a fake clock (work package 4). No Bumble, no sockets, no I/O.
Run with: /opt/homebrew/bin/python3 -B -m unittest tests.unit.test_macbt_bridge
"""
import array
import ast
import math
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import bridge as B  # noqa: E402
from sparephone.macbt import calltrace as CT  # noqa: E402
from sparephone.macbt import pacer as P  # noqa: E402

TICK = B.TICK_S


class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeSockets:
    def __init__(self, clock):
        self.clock = clock
        self.frames = []
        self.closed = 0
        self.tx_flushes = 0

    def broadcast(self, frame):
        self.frames.append((self.clock(), frame))

    def close(self):
        self.closed += 1

    def flush_tx(self):
        self.tx_flushes += 1

    def counters(self):
        return {"tx_refused": 0, "peer_refused": 0}


def tone16(freq, n, amp=9000):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * i / 16000)) for i in range(n)]).tobytes()


def packet(data=b"\x01\x00" * 24, status=0):
    return types.SimpleNamespace(data=data, packet_status=status)


class Rig(unittest.TestCase):
    verdict = (B.OPEN, "")

    def setUp(self):
        self.clock = Clock()
        self.sent = []                                            # (time, unit)
        self.outbound = B.Outbound(lambda sdu: self.sent.append((self.clock(), sdu)), self.clock)
        self.sockets = FakeSockets(self.clock)
        self.iso = [0]
        self.retired = []
        self.verdict = (B.OPEN, "")
        self.bridge = B.Bridge(7, 1, clock=self.clock, assess=lambda: self.verdict, outbound=self.outbound,
                               pacer=P.make("python"), iso_probe=lambda: self.iso[0],
                               on_retire=lambda b, why: self.retired.append(why))
        self.bridge.attach_sockets(self.sockets)
        self.addCleanup(self.bridge.retire, "test over")

    def run_ticks(self, seconds, *, speech=None, packets=True):
        end = self.clock.t + seconds
        while self.clock.t < end:
            if speech:
                self.bridge.feed_speech(speech.pop(0)) if speech else None
            if packets:
                self.bridge.on_packet(packet())
            self.bridge.tick()
            self.clock.t += TICK

    def loud(self, units=None):
        return [(t, u) for t, u in (units if units is not None else self.sent) if any(u)]


class PermissionTests(Rig):
    def test_while_suspended_only_zeros_reach_the_transport_and_speech_is_dropped(self):
        self.verdict = (B.SUSPEND, "call event")
        for _ in range(100):
            self.bridge.feed_speech(tone16(440, 320))
        self.run_ticks(0.5, packets=False)
        self.assertEqual(self.sent, [], "a suspended bridge submits nothing: the silence sender owns the line")
        self.assertFalse(self.bridge.driving)
        self.assertGreater(self.bridge.counters()["tx_dropped_closed_bytes"], 0)

    def test_open_lets_the_agents_speech_through_in_whole_units(self):
        speech = [tone16(440, 320) for _ in range(100)]
        self.run_ticks(1.5, speech=speech)
        self.assertTrue(self.loud())
        self.assertTrue(all(len(u) == 48 for _, u in self.sent))
        self.assertTrue(self.bridge.driving)

    def test_suspension_drops_the_ring_and_a_reopen_starts_clean(self):
        self.run_ticks(0.3, speech=[tone16(440, 3200) for _ in range(20)])
        self.verdict = (B.SUSPEND, "stale list")
        self.bridge.tick()
        self.assertEqual(self.bridge.counters()["tx_queued_s"], 0)
        self.assertEqual(self.bridge.counters()["suspensions"], 1)
        before = len(self.sent)
        self.run_ticks(0.2)
        self.assertEqual(len(self.sent), before)
        self.verdict = (B.OPEN, "")
        self.run_ticks(0.3)
        self.assertFalse(self.loud(self.sent[before:]), "nothing from before the suspension plays after it")
        self.assertFalse(self.bridge.retired)

    def test_retirement_is_permanent_and_closes_the_sockets_at_once(self):
        self.verdict = (B.RETIRE, "claim")
        self.bridge.tick()
        self.assertTrue(self.bridge.retired)
        self.assertEqual(self.sockets.closed, 1)
        self.assertEqual(self.retired, ["claim"])
        self.verdict = (B.OPEN, "")
        self.run_ticks(0.1)
        self.assertTrue(self.bridge.retired)
        self.assertFalse(self.bridge.gate.permit(self.clock.t))
        self.bridge.retire("again")
        self.assertEqual(self.sockets.closed, 1, "retire is idempotent")

    def test_an_assessment_that_raises_retires(self):
        def boom():
            raise ValueError("x")
        self.bridge.assess = boom
        self.bridge.tick()
        self.assertTrue(self.bridge.retired)

    def test_the_flag_reads_closed_when_the_loop_stops_refreshing_it(self):
        self.run_ticks(0.05)
        self.assertTrue(self.bridge.gate.is_open())
        self.clock.t += B.VALID_S + 0.01
        self.assertFalse(self.bridge.gate.is_open(), "a stalled loop must not leave the flag open")

    def test_the_downlink_checks_permission_before_every_frame(self):
        self.bridge.tick()
        original = self.bridge.pacer.feed_downlink

        def feed_then_close(chunk):
            frames = original(chunk)
            self.bridge.gate.suspend("event between resample and send")
            return frames

        self.bridge.pacer.feed_downlink = feed_then_close
        self.bridge.pump_chunk(b"\x03\x00" * 4000)
        self.assertEqual(self.sockets.frames, [])
        self.assertGreater(self.bridge.counters()["rx_frames_gated"], 0)


class SinkTests(Rig):
    def test_the_sink_does_constant_work_no_resampling_on_the_loop_thread(self):
        self.bridge.tick()
        threads = []
        real = self.bridge.pacer.feed_downlink
        self.bridge.pacer.feed_downlink = lambda c: threads.append(threading.current_thread()) or real(c)
        for _ in range(50):
            self.bridge.on_packet(packet())
        self.assertEqual(threads, [], "the sink must only queue raw bytes")
        self.assertEqual(self.bridge.counters()["rx_packets"], 50)

    def test_the_sink_never_raises(self):
        for bad in (None, object(), types.SimpleNamespace(), types.SimpleNamespace(data=None, packet_status=0)):
            self.bridge.on_packet(bad)
        self.assertTrue(self.bridge.retired, "a failing sink retires the stream instead of tripping the guard")
        self.assertGreaterEqual(self.bridge.counters()["sink_errors"], 1)

    def test_a_bad_status_packet_becomes_the_same_length_of_silence(self):
        self.bridge.tick()
        self.bridge.on_packet(packet(b"\x07\x00" * 24, status=1))
        self.assertEqual(self.bridge._queue[0], bytes(48))
        self.assertEqual(self.bridge.counters()["rx_bad_packets"], 1)

    def test_lengths_other_than_the_first_good_one_are_counted_and_every_size_is_recorded(self):
        self.bridge.tick()
        for n in (48, 48, 60, 48):
            self.bridge.on_packet(packet(b"\x01\x00" * (n // 2)))
        c = self.bridge.counters()
        self.assertEqual(c["rx_odd_length"], 1)
        self.assertEqual(c["rx_packet_sizes"], {48: 3, 60: 1})

    def test_the_raw_queue_is_bounded_and_drops_the_oldest(self):
        self.bridge.tick()
        for i in range(1000):
            self.bridge.on_packet(packet(bytes([i % 200]) * 480))
        self.assertLessEqual(self.bridge._queued, int(B.RX_QUEUE_S * B.BYTES_PER_S) + 480)
        self.assertGreater(self.bridge.counters()["rx_queue_dropped_chunks"], 0)

    def test_nothing_is_queued_while_the_flag_is_closed(self):
        self.verdict = (B.SUSPEND, "x")
        self.bridge.tick()
        self.bridge.on_packet(packet())
        self.assertEqual(len(self.bridge._queue), 0)
        self.assertEqual(self.bridge.counters()["rx_discarded_packets"], 1)


class IsoAndStallTests(Rig):
    def test_an_isochronous_error_retires_on_the_next_tick(self):
        self.run_ticks(0.05)
        self.iso[0] += 1
        self.bridge.tick()
        self.assertTrue(self.bridge.retired)
        self.assertEqual(self.bridge.counters()["iso_retired"], 1)

    def test_errors_before_the_bridge_existed_do_not_count(self):
        self.iso[0] = 5
        later = B.Bridge(7, 2, clock=self.clock, assess=lambda: (B.OPEN, ""), outbound=self.outbound,
                         pacer=P.make("python"), iso_probe=lambda: self.iso[0])
        later.tick()
        self.assertFalse(later.retired)
        later.retire("test over")

    def test_the_stall_timer_starts_when_permission_opens_not_at_the_last_old_packet(self):
        self.bridge.last_rx = self.clock.t - 50          # a packet from long ago
        self.run_ticks(0.9, packets=False)
        self.assertFalse(self.bridge.retired)
        self.run_ticks(0.2, packets=False)
        self.assertTrue(self.bridge.retired)
        self.assertEqual(self.retired[-1], "inbound stall")
        self.assertEqual(self.bridge.counters()["rx_stalled"], 1)

    def test_any_packet_a_bad_status_one_included_restarts_the_stall_timer(self):
        self.run_ticks(0.8, packets=False)
        self.bridge.on_packet(packet(status=1))
        self.run_ticks(0.8, packets=False)
        self.assertFalse(self.bridge.retired)
        self.run_ticks(0.3, packets=False)
        self.assertTrue(self.bridge.retired)

    def test_no_stall_while_suspended_and_the_timer_restarts_at_a_reopen(self):
        self.run_ticks(0.1)
        self.verdict = (B.SUSPEND, "call event")
        self.run_ticks(3.0, packets=False)
        self.assertFalse(self.bridge.retired)
        self.verdict = (B.OPEN, "")
        self.run_ticks(0.5, packets=False)
        self.assertFalse(self.bridge.retired)


class StopBoundTests(Rig):
    """For every input: no agent unit is submitted, and no frame is written, after the bound (design 5.5)."""
    FRAME_BOUND = 0.020

    def stream(self, seconds):
        speech = [tone16(440, 320) for _ in range(int(seconds * 50))]
        self.run_ticks(seconds, speech=speech)
        self.assertTrue(self.loud(), "the stream must be audible before the input")

    def after(self, when):
        late_units = [t for t, u in self.loud() if t > when + TICK + 1e-9]
        late_frames = [t for t, f in self.sockets.frames if t > when + self.FRAME_BOUND + 1e-9]
        return late_units, late_frames

    def check(self, apply_input):
        self.stream(1.0)
        when = self.clock.t
        apply_input()
        self.run_ticks(1.0, speech=[tone16(440, 320) for _ in range(60)])
        for chunk in range(20):
            self.bridge.pump_chunk(b"\x05\x00" * 160)
        self.assertEqual(self.after(when), ([], []))

    def test_suspension(self):
        self.check(lambda: setattr(self, "verdict", (B.SUSPEND, "call event")))

    def test_retirement_by_assessment(self):
        self.check(lambda: setattr(self, "verdict", (B.RETIRE, "claim")))

    def test_stop_from_the_service_thread(self):
        self.check(lambda: self.bridge.retire("stop"))

    def test_an_isochronous_error(self):
        self.check(lambda: self.iso.__setitem__(0, 1))

    def test_a_usb_fault(self):
        self.check(lambda: self.bridge.retire("usb fault"))


class PacingTests(Rig):
    def test_the_backlog_never_exceeds_45_ms_and_reaches_30(self):
        speech = [tone16(440, 320) for _ in range(300)]
        self.run_ticks(5.0, speech=speech)
        c = self.bridge.counters()
        self.assertLessEqual(c["out_backlog_max_ms"], 45.0)
        self.assertGreaterEqual(c["out_backlog_max_ms"], 27.0)
        self.assertEqual(c["out_source"], "model")

    def test_a_late_loop_is_counted_as_an_empty_backlog_and_never_bursts_past_the_budget(self):
        self.run_ticks(0.5, packets=True)
        self.clock.t += 0.2                              # the loop stalled 200 ms
        self.bridge.on_packet(packet())
        before = len(self.sent)
        self.bridge.tick()
        c = self.bridge.counters()
        self.assertGreaterEqual(c["out_empty"], 1)
        self.assertLessEqual((len(self.sent) - before) * 3.0, 30.0 + 1e-6)

    def test_the_bytes_submitted_never_exceed_the_link_rate_by_more_than_the_budget(self):
        speech = [tone16(440, 320) for _ in range(400)]
        self.run_ticks(4.0, speech=speech)
        self.assertLessEqual(self.outbound.submitted_bytes, 16000 * 4.0 + 16 * 45)

    def test_the_transport_probe_is_used_when_there_is_one(self):
        state = {"q": 3}
        out = B.Outbound(lambda sdu: None, self.clock, probe=lambda: (state["q"], 48))
        self.assertAlmostEqual(out.outstanding_ms(0.0), 3 * 3.0 + B.USB_INFLIGHT_MS)
        self.assertEqual(out.source, "transport")
        self.assertEqual(out.unit_bytes(48), 48)
        out2 = B.Outbound(lambda sdu: None, self.clock, probe=lambda: (0, 0))
        self.assertEqual(out2.unit_bytes(48), 48)
        self.assertEqual(out2.source, "model")

    def test_a_backlog_we_did_not_add_is_not_counted_as_the_bound_and_has_its_own_figure(self):
        """Hardware 2026-11-29: the bound read 144 ms after the audio link went down and a refused link. 144 is a
        transport reading of 44 queued packets (the silence sender queues without asking). The bridge adds nothing
        while the transport is above the budget, so that reading is its own figure, not the bridge's bound."""
        state = {"q": 3}
        self.bridge.outbound = B.Outbound(lambda sdu: self.sent.append((self.clock(), sdu)), self.clock,
                                          probe=lambda: (state["q"], 48))
        speech = [tone16(440, 320) for _ in range(300)]
        state["q"] = 44                                              # a stalled transport: 44 * 3 + 12 = 144 ms
        self.run_ticks(0.2, speech=speech)
        self.assertEqual(len(self.sent), 0, "nothing is added on top of a backlog above the budget")
        state["q"] = 5
        self.run_ticks(0.5, speech=speech)
        c = self.bridge.counters()
        self.assertEqual(c["out_backlog_over_budget_max_ms"], 144.0)
        self.assertLessEqual(c["out_backlog_max_ms"], 45.0)
        self.assertGreater(c["out_backlog_max_ms"], 0.0)

    def test_the_source_says_transport_when_any_tick_read_the_transport(self):
        """The label used to be the LAST tick's source, so a bridge whose transport reading went away at the link
        teardown ended up saying "model" although every tick of the call read the transport."""
        state = {"probe": True}
        self.bridge.outbound = B.Outbound(lambda sdu: None, self.clock,
                                          probe=lambda: (3, 48) if state["probe"] else None)
        self.run_ticks(0.1)
        self.assertEqual(self.bridge.counters()["out_source"], "transport")
        state["probe"] = False
        self.run_ticks(0.1)
        c = self.bridge.counters()
        self.assertEqual(c["out_source"], "mixed")
        self.assertGreater(c["out_ticks_transport"], 0)
        self.assertGreater(c["out_ticks_model"], 0)

    def test_a_probe_that_finds_nothing_says_why_in_counters(self):
        def probe():
            return None
        probe.miss = "size_zero"                         # what sco._transport_probe sets on a miss
        self.bridge.outbound = B.Outbound(lambda sdu: None, self.clock, probe=probe)
        self.run_ticks(0.05)
        c = self.bridge.counters()
        self.assertEqual(c["out_source"], "model")
        self.assertGreater(c["out_probe_size_zero"], 0)
        self.assertEqual((c["out_probe_no_sink"], c["out_probe_no_queue"]), (0, 0))

    def test_a_send_failure_retires_instead_of_raising(self):
        def boom(sdu):
            raise OSError("usb")
        self.bridge.outbound = B.Outbound(boom, self.clock)
        self.bridge.tick()
        self.assertTrue(self.bridge.retired)

    def test_flush_returns_the_seconds_dropped(self):
        self.bridge.tick()
        self.bridge.feed_speech(tone16(440, 16000))
        self.assertAlmostEqual(self.bridge.flush(), 1.0, delta=0.1)
        self.bridge.retire("x")
        self.assertEqual(self.bridge.flush(), 0.0)


class SocketFlushTests(Rig):
    def test_a_flush_and_a_suspension_also_throw_away_speech_unread_in_the_socket(self):
        self.bridge.tick()
        self.bridge.flush()
        self.assertEqual(self.sockets.tx_flushes, 1)
        self.verdict = (B.SUSPEND, "call event")
        self.bridge.tick()
        self.assertEqual(self.sockets.tx_flushes, 2)
        self.bridge.tick()                                       # still suspended: not again
        self.assertEqual(self.sockets.tx_flushes, 2)


class PumpFailureTests(Rig):
    def test_a_pump_that_raises_retires_the_bridge_instead_of_leaving_the_agent_deaf(self):
        def boom(_chunk):
            raise RuntimeError("resampler failed")
        self.bridge.pacer.feed_downlink = boom
        self.bridge.tick()                                       # opens the gate
        self.assertTrue(self.bridge.driving)
        self.bridge.on_packet(packet())
        self.bridge.start_pump()
        deadline = threading.Event()
        for _ in range(200):
            if self.bridge.retired:
                break
            deadline.wait(0.01)
        self.assertTrue(self.bridge.retired)
        self.assertEqual(self.retired, ["pump error"])
        self.assertEqual(self.bridge.counters()["sink_errors"], 1)


class CallTraceTests(Rig):
    """The per-call audio trace (calltrace.py): numbers only, kept in memory, written once when the audio ends."""

    def trace_lines(self, cm):
        return [r.getMessage() for r in cm.records if "call audio trace" in r.getMessage()]

    def test_the_lateness_histogram_buckets_and_the_maximum(self):
        t = CT.CallTrace(self.clock)
        for ms in (0.0, 0.99, 1.0, 2.9, 3.0, 5.9, 6.0, 11.9, 12.0, 29.9, 30.0, 412.5, -4.0):
            t.late(ms)
        self.assertEqual(t.late_hist, [3, 2, 2, 2, 2, 2])      # -4.0 is clamped to 0
        self.assertEqual(t.ticks, 13)
        self.assertEqual(t.late_max, 412.5)

    def test_the_depth_median_min_and_max(self):
        t = CT.CallTrace(self.clock)
        for q in (5, 0, 9, 9, 7, 200):
            t.queue(q)
        t.queue(None)                                                # no probe answer: not a sample
        self.assertEqual((t.probed, t.queued0), (6, 1))
        self.assertEqual(t.depth_stats(), (0, 7, CT.DEPTH_CAP))

    def test_the_ring_keeps_the_last_three_seconds_in_100_ms_slots(self):
        t = CT.CallTrace(self.clock)
        for step in range(50):                                       # 5 s, one tick per slot
            self.clock.t = 100.0 + step * 0.1 + 0.01
            t.late(step)
            t.queue(step % 7)
        self.clock.t = 100.0 + 4.9 + 0.02
        t.note_checkpoint(21.5)
        ring = t.ring()
        self.assertEqual(len(ring), CT.SLOTS)
        self.assertEqual([r[0] for r in ring], list(range(20, 50)))      # slots 0 to 19 fell off
        self.assertEqual(ring[-1], (49, 49 % 7, 21.5))
        self.assertEqual(ring[0][1], 20 % 7)
        self.assertEqual(t.cp_n, 1)

    def test_a_quiet_gap_shows_as_empty_slots_not_as_old_data(self):
        t = CT.CallTrace(self.clock)
        t.late(9.0)
        self.clock.t += 1.0
        t.late(2.0)
        ring = t.ring()
        self.assertEqual(len(ring), 11)
        self.assertEqual((ring[0][0], ring[-1][0], ring[5][0]), (9.0, 2.0, 0.0))

    def test_an_empty_transport_queue_is_counted_even_though_out_empty_cannot_fire(self):
        out = B.Outbound(lambda sdu: self.sent.append((self.clock(), sdu)), self.clock, probe=lambda: (0, 48))
        bridge = B.Bridge(7, 1, clock=self.clock, assess=lambda: (B.OPEN, ""), outbound=out, pacer=P.make("python"))
        bridge.attach_sockets(self.sockets)
        self.addCleanup(bridge.retire, "test over")
        bridge.on_packet(packet())
        self.assertEqual(out.outstanding_ms(0.0), B.USB_INFLIGHT_MS)         # unchanged: the 12 ms constant stays
        bridge.tick()
        c = bridge.counters()
        self.assertEqual(c["out_empty"], 0)                                  # what out_empty means is unchanged
        self.assertEqual(bridge.trace.queued0, 1)
        self.assertEqual(bridge.trace.probed, 1)
        self.assertGreater(bridge.trace.sent_bytes, 0)

    def test_no_probe_answer_counts_no_queue_sample(self):
        self.bridge.on_packet(packet())
        self.bridge.tick()
        self.assertEqual((self.bridge.trace.probed, self.bridge.trace.queued0), (0, 0))

    def test_the_trace_is_written_once_on_a_normal_end_and_holds_no_audio(self):
        self.bridge.on_packet(packet())
        self.run_ticks(0.5, speech=[tone16(440, 320) for _ in range(40)])
        with self.assertLogs("sparephone.macbt", level="INFO") as cm:
            self.bridge.retire("stop")
            self.bridge.retire("stop")
            CT.report_active("fatal")
        lines = self.trace_lines(cm)
        self.assertEqual(sum("trace end" in line for line in lines), 1)
        self.assertLessEqual(len(lines), 12)
        text = "\n".join(lines)
        self.assertIn("trace end (stop)", text)
        self.assertIn("tick lateness ms: <1=", text)
        self.assertIn("last 3 s", text)
        self.assertNotIn("b'", text)
        self.assertNotIn("\\x", text)
        self.assertTrue(all(ch.isprintable() for ch in text.replace("\n", "")))
        print("\n".join(lines))                                                # an example of a real trace for the report

    def test_the_fatal_path_writes_the_active_trace_once_and_the_later_retire_adds_nothing(self):
        CT.activate(self.bridge.trace)
        self.addCleanup(CT.deactivate, self.bridge.trace)
        self.bridge.on_packet(packet())
        self.run_ticks(0.1)
        with self.assertLogs("sparephone.macbt", level="INFO") as cm:
            CT.report_active("fatal")
            self.bridge.retire("usb fault")
        lines = self.trace_lines(cm)
        self.assertEqual(sum("trace end" in line for line in lines), 1)
        self.assertIn("trace end (fatal)", "\n".join(lines))

    def test_a_trace_that_raises_changes_nothing_in_ticks_or_retirement(self):
        class Broken(CT.CallTrace):
            def late(self, ms):
                raise RuntimeError("trace")

            def queue(self, queued):
                raise RuntimeError("trace")

            def sent(self, nbytes, now):
                raise RuntimeError("trace")

            def start(self, **facts):
                raise RuntimeError("trace")

            def report(self, why, extra=None):
                raise RuntimeError("trace")

        out = B.Outbound(lambda sdu: self.sent.append((self.clock(), sdu)), self.clock)
        retired = []
        bridge = B.Bridge(7, 1, clock=self.clock, assess=lambda: (B.OPEN, ""), outbound=out, pacer=P.make("python"),
                          on_retire=lambda b, why: retired.append(why), trace=Broken(self.clock))
        bridge.attach_sockets(self.sockets)
        bridge.on_packet(packet())
        bridge.tick()
        self.assertGreater(len(self.sent), 0)                           # pacing went on
        self.assertFalse(bridge.retired)
        bridge._trace_start()
        import asyncio

        async def go():
            task = asyncio.ensure_future(bridge.run())
            await asyncio.sleep(0.03)
            bridge.retire("stop")
            await asyncio.wait_for(task, 2)

        asyncio.run(go())
        self.assertEqual(retired, ["stop"])                             # on_retire ran although every trace hook raised

    def test_on_retire_runs_even_when_the_trace_extra_raises(self):
        self.bridge._trace_extra = lambda: 1 / 0
        self.bridge.retire("boom")
        self.assertEqual(self.retired, ["boom"])

    def test_run_records_the_start_line_and_a_late_tick(self):
        import asyncio

        async def go():
            task = asyncio.ensure_future(self.bridge.run())
            await asyncio.sleep(0.05)
            self.assertIs(CT._active, self.bridge.trace)
            self.bridge.retire("stop")
            await asyncio.wait_for(task, 2)

        with self.assertLogs("sparephone.macbt", level="INFO") as cm:
            asyncio.run(go())
        lines = self.trace_lines(cm)
        self.assertTrue(lines[0].startswith("call audio trace start: pkt_bytes=48 pkt_ms=3.0 target_ms=30.0 "
                                            "budget_ms=45.0 tick_ms=3.0 pacer=python alt=unknown"), lines[0])
        self.assertGreater(self.bridge.trace.ticks, 3)
        self.assertIsNone(CT._active)


class SourceTests(unittest.TestCase):
    """The strict scan: these modules never touch a file or a device, and nothing from the phone is stored or logged."""
    BANNED_MODULES = {"os", "io", "pathlib", "tempfile", "wave", "shutil", "pickle", "sqlite3", "mmap", "glob", "socket"}
    BANNED_CALLS = {"open", "write", "writelines", "dump", "dumps", "save", "tofile", "write_bytes", "NamedTemporaryFile",
                    "mkstemp", "copyfile", "print"}
    FILES = ("pcm.py", "pacer.py", "bridge.py", "calltrace.py")

    def test_no_file_module_no_file_call(self):
        for name in self.FILES:
            tree = ast.parse((ROOT / "sparephone" / "macbt" / name).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertFalse({a.name.split(".")[0] for a in node.names} & self.BANNED_MODULES, name)
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotIn((node.module or "").split(".")[0], self.BANNED_MODULES, name)
                elif isinstance(node, ast.Call):
                    fn = node.func
                    called = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                    self.assertNotIn(called, self.BANNED_CALLS, name)

    def test_log_lines_carry_fixed_text_only(self):
        tree = ast.parse((ROOT / "sparephone" / "macbt" / "bridge.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
                    "info", "warning", "error", "debug"):
                self.assertIsInstance(node.args[0], ast.Constant)
                self.assertNotIn("{", node.args[0].value)
                for arg in node.args[1:]:
                    ok = (isinstance(arg, ast.Name) and arg.id in ("why",)
                          or isinstance(arg, ast.Attribute) and arg.attr == "__name__"
                          and isinstance(arg.value, ast.Call) and getattr(arg.value.func, "id", "") == "type")
                    self.assertTrue(ok, ast.dump(arg))

    def test_no_audio_device_or_speech_module_anywhere_in_the_mac_backend(self):
        banned = {"coreaudio", "avfoundation", "sounddevice", "pyaudio", "audioop", "mlx", "mlx_audio", "parakeet_mlx",
                  "torch", "numpy", "scipy", "whisper", "faster_whisper", "onnxruntime", "transformers"}
        files = list((ROOT / "sparephone" / "macbt").glob("*.py")) + [ROOT / "sparephone" / "backend_bumble.py"]
        for path in files:
            for node in ast.walk(ast.parse(path.read_text())):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                for name in names:
                    self.assertNotIn(name.split(".")[0].lower(), banned, f"{path.name}: {name}")

    def test_importing_the_audio_modules_pulls_in_no_speech_or_model_package(self):
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from sparephone.macbt import pcm, pacer, bridge, pcmsock, qos, audio\n"
                "bad = [m for m in sys.modules if m.split('.')[0].lower() in "
                "{'mlx','mlx_audio','parakeet_mlx','torch','numpy','scipy','whisper','faster_whisper','onnxruntime',"
                "'transformers','sounddevice','pyaudio','coreaudio','avfoundation','tensorflow','jax'}]\n"
                "print(sorted(bad))\n") % str(ROOT)
        done = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-500:])
        self.assertEqual(done.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
