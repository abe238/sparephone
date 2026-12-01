"""sparephone.macbt.lifecycle and runtime: every state, every USB-class trigger, the reconnect schedule,
HOLD_OFF doubling, the latch truth table, bounded log watching. The Bluetooth session and the hardware steps
are fakes: nothing here opens a device, and all files go to temporary directories."""
import asyncio
import contextlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from sparephone.macbt import calls as C
from sparephone.macbt import calltrace as CT
from sparephone.macbt import lifecycle as M
from sparephone.macbt import runtime as R

A_PHONE = "+12065550100"


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeTransport:
    def __init__(self, loop):
        self.source = type("Source", (), {})()
        self.source.terminated = loop.create_future()


class FakeDevice:
    def __init__(self):
        self.host = type("Host", (), {"pending_command": None})()


class FakeSteps:
    def __init__(self):
        self.calls, self.scan_log = [], []
        self.opens = self.closes = 0
        self.present = True
        self.fail = {}
        self.fw_line = True
        self.hang_open = False
        self.transport = None
        self.acceptor = None

    def _maybe(self, name):
        if name in self.fail:
            raise self.fail[name]

    def preflight(self, mgr):
        self.calls.append("preflight")
        self._maybe("preflight")

    def adapter_present(self):
        self.calls.append("adapter_present")
        return self.present

    async def open_transport(self, mgr):
        self.calls.append("open")
        self.opens += 1
        if self.hang_open:
            await asyncio.sleep(30)
        self._maybe("open")
        self.transport = FakeTransport(asyncio.get_running_loop())
        return self.transport

    def create_device(self, mgr, acceptor):
        self.calls.append("create_device")
        self.acceptor = acceptor
        self._maybe("create_device")
        return FakeDevice()

    async def power_on(self, device):
        self.calls.append("power_on")
        self._maybe("power_on")
        if self.fw_line:
            logging.getLogger("bumble.drivers.rtk").info("loaded FW image rtl8761bu_fw.bin")

    def check_controller(self, device):
        self.calls.append("check_controller")
        self._maybe("check_controller")

    async def load_bond(self, device):
        self.calls.append("load_bond")
        self._maybe("load_bond")
        return "bond-address"

    async def set_page_scan(self, device, on):
        self.calls.append(f"scan {on}")
        self.scan_log.append(on)
        self._maybe("scan")

    async def scan_off(self, device):
        self.calls.append("scan_off")
        self.scan_log.append("off")

    async def close_transport(self, transport):
        self.calls.append("close")
        self.closes += 1
        self._maybe("close")


class Script:
    """The injected session. Items: a string kind (the session ends that way, after entering the states
    up to READY when it starts with 'ready_'), or an async callable(env). Past the list it blocks."""

    def __init__(self, *items):
        self.items, self.envs, self.cleaned = list(items), [], []

    async def __call__(self, env):
        self.envs.append(env)
        item = self.items.pop(0) if self.items else "block"
        try:
            if callable(item):
                return await item(env)
            if item.startswith("ready_"):
                for state in (M.SECURING, M.HF_CHANNEL, M.SLC, M.READY):
                    await env.enter(state)
                item = item[len("ready_"):]
            if item == "block":
                await asyncio.Event().wait()
            elif item == "return":
                return
            elif item == "generic":
                raise ValueError("12065550100")
            else:
                raise M.LinkEnded(item, f"test {item}")
        finally:
            self.cleaned.append(env.epoch)


async def until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


class Rig(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.steps = FakeSteps()
        self.clock = Clock()
        self.cps, self.order, self.delays = [], [], []
        self.latch = R.Latch(Path(self.tmp.name) / "service-adapter.json")
        self.mgr = None
        self.task = None

    def build(self, *session_items, **kw):
        self.script = Script(*session_items)
        outer = self

        async def sleep(delay):
            outer.delays.append((delay, outer.mgr.state))
            await asyncio.sleep(0)

        class Phase:
            def __init__(self, seconds):
                self.seconds = seconds

            def start(self):
                outer.order.append("phase_start")

            def cancel(self):
                outer.order.append("phase_cancel")

        kw.setdefault("gate", C.HiddenCallerGate(hold=3600))
        self.mgr = M.LinkManager(self.steps, self.script, checkpoint=self.cps.append, latch=self.latch,
                                 clock=self.clock, sleep=sleep, phase_timer_factory=Phase,
                                 arm_heartbeat=lambda probes: self.order.append(("heartbeat", probes)), **kw)
        return self.mgr

    def start(self):
        self.task = asyncio.ensure_future(self.mgr.run())
        self.addAsyncCleanup(self.stop)
        return self.task

    async def stop(self):
        if self.mgr is not None and self.mgr.state not in (M.STOPPED,):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.mgr.shutdown(), 5)
        if self.task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self.task, 5)

    async def ready(self):
        await until(lambda: self.mgr.state == M.READY)

    async def finished(self):
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(self.task, 5)


class StateMachineTests(Rig):
    async def test_the_happy_path_visits_every_bring_up_state_in_order(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        self.assertEqual(list(self.mgr.history),
                         [M.NO_TRANSPORT, M.PREFLIGHT, M.OPENING_USB, M.FIRMWARE, M.POWERED, M.CONNECTING,
                          M.SECURING, M.HF_CHANNEL, M.SLC, M.READY])
        self.assertEqual(self.steps.calls[:8], ["preflight", "adapter_present", "open", "create_device", "power_on",
                                               "check_controller", "load_bond", "scan False"])
        self.assertEqual(self.steps.opens, 1)
        status = self.mgr.status()
        self.assertTrue(status["telephony"] and status["card"])
        self.assertEqual((status["stopped_for_good"], status["codec"]), (False, "cvsd"))
        self.assertEqual(self.latch.read()[0], "open")

    async def test_not_ready_in_every_state_but_ready(self):
        self.build("block")
        self.start()
        await until(lambda: self.mgr.state == M.CONNECTING)
        for state in M.ALL_STATES:
            if state != M.READY:
                self.mgr._state = state
                self.assertFalse(self.mgr.status()["telephony"], state)
        self.mgr._state = M.CONNECTING

    async def test_the_phase_timer_is_cancelled_before_the_heartbeat_is_armed(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        kinds = [o if isinstance(o, str) else o[0] for o in self.order]
        self.assertEqual(kinds, ["phase_start", "phase_cancel", "heartbeat"])
        probes = self.order[2][1]
        self.assertEqual(len(probes), 1)

    async def test_the_heartbeat_is_not_armed_when_bring_up_fails(self):
        self.steps.fail["power_on"] = RuntimeError("x")
        self.build()
        self.start()
        await self.finished()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertNotIn("heartbeat", [o if isinstance(o, str) else o[0] for o in self.order])
        self.assertIn("phase_cancel", self.order)

    async def test_page_scan_is_on_only_while_connecting(self):
        self.build("ready_return", "block")
        self.start()
        await until(lambda: len(self.script.envs) >= 2)
        await until(lambda: self.mgr.state == M.CONNECTING)
        self.assertEqual(self.steps.scan_log, [False, True, False, True])
        await self.mgr._enter_session_state(self.mgr.env, M.SECURING)
        self.assertEqual(self.steps.scan_log[-1], False)

    async def test_preflight_failure_is_fatal_and_opens_nothing(self):
        self.steps.fail["preflight"] = R.RuntimeSetupError("refusing to run as root")
        self.build()
        self.start()
        await self.finished()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.mgr.status()["stop_reason"], "refusing to run as root")
        self.assertEqual((self.steps.opens, self.steps.closes), (0, 0))
        self.assertIsNone(self.latch.read(), "nothing touched USB: no latch, so no replug demand")

    async def test_adapter_absent_is_terminal(self):
        self.steps.present = False
        self.build()
        self.start()
        await self.finished()
        status = self.mgr.status()
        self.assertEqual(status["state"], M.ADAPTER_ABSENT)
        self.assertTrue(status["stopped_for_good"])
        self.assertIn("plug the adapter in", status["action"])
        self.assertEqual(self.steps.opens, 0)
        self.assertEqual(self.script.envs, [])
        self.assertIsNone(self.latch.read())
        await self.mgr.shutdown()
        self.assertEqual(self.mgr.state, M.ADAPTER_ABSENT)

    async def test_fatal_is_terminal_and_names_the_action(self):
        self.steps.fail["open"] = OSError("boom")
        self.build()
        self.start()
        await self.finished()
        status = self.mgr.status()
        self.assertEqual(status["state"], M.FATAL)
        self.assertIn("unplug and replug", status["action"])
        self.assertTrue(status["stopped_for_good"])
        self.assertEqual(self.script.items, [])

    async def test_the_open_is_latched_first_and_a_failed_open_leaves_stopped(self):
        seen = []
        real = self.latch.write

        def spy(state, reason=None):
            seen.append(state)
            return real(state, reason)
        self.latch.write = spy
        self.steps.fail["open"] = OSError("boom")
        self.build()
        self.start()
        await self.finished()
        self.assertEqual(seen[0], "opening")
        self.assertEqual(self.latch.read()[0], "stopped")
        self.assertEqual((self.steps.opens, self.steps.closes), (1, 0), "no transport existed to close")

    async def test_fatal_writes_one_error_line_with_the_fixed_reason(self):
        """service.log stayed empty when the open failed: the FATAL reason must reach the log, fixed text only."""
        self.steps.fail["open"] = OSError("boom +12025550143")
        self.build()
        with self.assertLogs("sparephone.macbt", "ERROR") as seen:
            self.start()
            await self.finished()
        self.assertEqual(len(seen.records), 1, seen.output)
        text = seen.records[0].getMessage()
        self.assertIn("FATAL", text)
        self.assertIn(self.mgr.status()["stop_reason"], text)
        self.assertNotIn("boom", text)
        self.assertNotIn("5550143", text)

    async def test_open_timeout_is_fatal(self):
        self.steps.hang_open = True
        self.build()
        with mock.patch.object(M, "OPEN_TIMEOUT", 0.05):
            self.start()
            await self.finished()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.mgr.status()["stop_class"], "usb")


class LatchTests(Rig):
    def test_truth_table(self):
        table = [
            (None, False, None), (None, True, None),
            (("closed_clean", ""), False, None), (("closed_clean", ""), True, None),
        ]
        for previous, line, expect in table:
            self.assertEqual(R.firmware_gate(previous, line), expect, (previous, line))
        for state in ("opening", "open", "stopped"):
            previous = (state, "why")
            self.assertIsNone(R.firmware_gate(previous, True))
            message = R.firmware_gate(previous, False)
            self.assertIn("has not been replugged", message)
            self.assertIn("why", message)

    def test_reading_a_corrupt_or_unknown_latch_fails_closed(self):
        path = Path(self.tmp.name) / "x.json"
        latch = R.Latch(path)
        self.assertIsNone(latch.read())
        path.write_text("{not json")
        self.assertEqual(latch.read()[0], "stopped")
        path.write_text(json.dumps({"state": "weird"}))
        self.assertEqual(latch.read()[0], "stopped")
        self.assertIsNotNone(R.firmware_gate(latch.read(), False))

    def test_write_is_private_masked_and_atomic(self):
        path = Path(self.tmp.name) / "x.json"
        latch = R.Latch(path)
        latch.stop("failed near AA:BB:CC:DD:EE:FF and +12065550142")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text()
        self.assertNotIn("12065550142", text)
        self.assertNotIn("AA:BB:CC:DD:EE", text)
        self.assertEqual(latch.read()[0], "stopped")
        self.assertFalse(Path(str(path) + ".tmp").exists())
        with self.assertRaises(ValueError):
            latch.write("nonsense")


    async def _fatal_at_set_entry(self, target):
        """Verifier S4: another thread latches FATAL at the entry of _set, with no await between the check and the write.
        Only the absorption inside the locked setter holds this one (f8155c5: state CONNECTING, no close, task cancelled)."""
        mgr = self.build("block")
        real = mgr._set
        fired = []

        def wrapped(state):
            if state == target and not fired:
                fired.append(state)
                t = threading.Thread(target=mgr.fail_usb, args=("a driver log line",))
                t.start()
                t.join()
            return real(state)
        mgr._set = wrapped
        self.start()
        await self.finished()
        self.assertTrue(fired)
        self.assertFalse(self.task.cancelled())
        self.assertEqual(mgr.state, M.FATAL)
        self.assertEqual(self.steps.closes, 1)

    async def test_fatal_from_another_thread_at_a_state_write_is_never_overwritten_in_firmware(self):
        await self._fatal_at_set_entry(M.FIRMWARE)

    async def test_fatal_from_another_thread_at_a_state_write_is_never_overwritten_in_powered(self):
        await self._fatal_at_set_entry(M.POWERED)

    async def test_fatal_from_another_thread_at_a_state_write_is_never_overwritten_in_connecting(self):
        await self._fatal_at_set_entry(M.CONNECTING)

    async def test_start_after_an_unclean_stop_without_the_firmware_line_is_fatal_after_one_open_one_close(self):
        self.latch.write("open")
        self.steps.fw_line = False
        self.build()
        self.start()
        await self.finished()
        status = self.mgr.status()
        self.assertEqual(status["state"], M.FATAL)
        self.assertIn("has not been replugged", status["stop_reason"])
        self.assertEqual((self.steps.opens, self.steps.closes), (1, 1))
        self.assertEqual(self.latch.read()[0], "stopped")

    async def test_start_after_closed_clean_does_not_need_the_firmware_line(self):
        self.latch.write("closed_clean")
        self.steps.fw_line = False
        self.build("ready_block")
        self.start()
        await self.ready()

    async def test_start_after_an_unclean_stop_with_the_line_proceeds(self):
        self.latch.write("opening")
        self.build("ready_block")
        self.start()
        await self.ready()


USB_LOG_TRIGGERS = [
    ("bumble.transport.usb", "Failed to re-submit transfer 3"),
    ("bumble.transport.usb", "transfer not completed (status 4)"),
    ("bumble.transport.usb", "!!! Exception in event hook"),
    ("bumble.transport.usb", "!!! Exception while handling events"),
    ("bumble.transport.usb", "!!! exception while submitting transfer: LIBUSB_ERROR_NO_DEVICE"),
    ("bumble.transport.usb", "!!! exception while submitting SCO transfer: LIBUSB_ERROR_IO"),
    ("bumble.transport.usb", "!!! Exception in command hook"),
    ("bumble.device", "HCI command timed out"),
    ("bumble.drivers.rtk", "firmware file rtl8761bu_fw.bin not found"),
]


class UsbClassTests(Rig):
    async def assert_fatal_once(self, reason_part=None):
        await self.finished()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual((self.steps.opens, self.steps.closes), (1, 1))
        self.assertEqual(self.latch.read()[0], "stopped")
        self.assertEqual(self.mgr.status()["stop_class"], "usb")
        if reason_part:
            self.assertIn(reason_part, self.mgr.status()["stop_reason"])

    async def test_each_log_pattern(self):
        for logger, text in USB_LOG_TRIGGERS:
            with self.subTest(text=text):
                self.setUp_again = await self._fresh()
                self.build("ready_block")
                self.start()
                await self.ready()
                logging.getLogger(logger).error(text)
                await self.assert_fatal_once("driver log")
                await self.stop()

    async def test_one_lost_outgoing_audio_packet_does_not_stop_the_line(self):
        """Real calls, 2026-11-30: the stack logs this line, reuses the transfer and keeps sending."""
        self.build("ready_block")
        self.start()
        await self.ready()
        usb = logging.getLogger("bumble.transport.usb")
        usb.warning("!!! SCO OUT transfer not completed: status=1")
        usb.warning("!!! exception while submitting SCO transfer: LIBUSB_ERROR_OTHER [-99]")
        await asyncio.sleep(0)
        self.assertEqual(self.mgr.state, M.READY)
        self.assertEqual(self.mgr.status()["sco_out_errors"], 2)
        await self.stop()

    async def test_lost_audio_packets_that_keep_coming_are_fatal(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        for _ in range(M.SCO_ERROR_CEILING + 1):
            logging.getLogger("bumble.transport.usb").warning("!!! SCO OUT transfer not completed: status=1")
        await self.assert_fatal_once("sco_out_error (repeated)")

    async def test_an_audio_transfer_error_that_is_not_the_generic_one_is_fatal_at_once(self):
        for text in ("!!! SCO OUT transfer not completed: status=4", "!!! SCO OUT transfer not completed: status=5",
                     "!!! exception while submitting SCO transfer: LIBUSB_ERROR_NO_DEVICE [-4]"):
            with self.subTest(text=text):
                self.setUp_again = await self._fresh()
                self.build("ready_block")
                self.start()
                await self.ready()
                logging.getLogger("bumble.transport.usb").warning(text)
                await self.assert_fatal_once("driver log")
                await self.stop()

    async def test_the_whole_masked_fault_message_reaches_the_fatal_line_and_the_trace_is_written_once(self):
        trace = CT.CallTrace(self.clock)
        CT.activate(trace)
        self.addCleanup(CT.deactivate, trace)
        self.build("ready_block")
        self.start()
        await self.ready()
        text = "!!! OUT transfer not completed: status=1 peer 12:34:56:78:9A:BC"   # a command or data transfer: still fatal
        with self.assertLogs("sparephone.macbt", level="INFO") as cm:
            logging.getLogger("bumble.transport.usb").error(text)
            await self.assert_fatal_once("OUT transfer not completed: status=1")
        reason = self.mgr.status()["stop_reason"]
        self.assertTrue(reason.startswith("driver log: usb_incomplete: "), reason)
        self.assertNotIn("12:34:56:78", reason)                       # masked like every other log text
        fatal_cps = [c for c in self.cps if str(c).startswith("FATAL usb: ")]
        self.assertEqual(len(fatal_cps), 1)
        self.assertIn("OUT transfer not completed: status=1", fatal_cps[0])
        self.assertTrue(any("OUT transfer not completed" in r.getMessage() and "FATAL" in r.getMessage()
                            for r in cm.records))
        ends = [r.getMessage() for r in cm.records if "call audio trace end" in r.getMessage()]
        self.assertEqual(len(ends), 1)
        self.assertIn("(fatal)", ends[0])
        self.assertGreaterEqual(trace.cp_n, 1)                         # the state checkpoints were timed while audio was up

    async def _fresh(self):
        await self.asyncSetUp()

    async def test_a_log_pattern_in_a_child_logger_counts(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        logging.getLogger("bumble.transport.usb.sub").error("!!! Exception in event hook")
        await self.assert_fatal_once()

    async def test_a_refused_checkpoint_is_usb_class(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        self.mgr.checkpoint("REFUSED forbidden usb1 call resetDevice")
        await self.assert_fatal_once("forbidden USB call")

    async def test_a_trace_that_raises_changes_nothing_in_checkpoint_or_fatal(self):
        class Broken(CT.CallTrace):
            def note_checkpoint(self, ms):
                raise RuntimeError("trace")

            def report(self, why, extra=None):
                raise RuntimeError("trace")

        trace = Broken(self.clock)
        CT.activate(trace)
        self.addCleanup(CT.deactivate, trace)
        self.build("ready_block")
        self.start()
        await self.ready()
        self.mgr.checkpoint("REFUSED forbidden usb1 call resetDevice")      # still refused, still FATAL, still latched
        await self.assert_fatal_once("forbidden USB call")
        self.assertTrue(any(str(c).startswith("FATAL usb") for c in self.cps))

    async def test_a_terminated_transport_is_usb_class(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        self.steps.transport.source.terminated.set_result(None)
        await self.assert_fatal_once("terminated")

    async def test_exception_classes_from_the_session(self):
        for name in ("TransportLostError", "CommandTimeoutError", "USBError", "ForbiddenUsbCall"):
            with self.subTest(name=name):
                await self._fresh()
                cls = type(name, (Exception,), {})

                async def boom(env, cls=cls):
                    try:
                        raise cls("x")
                    except cls as inner:
                        raise RuntimeError("wrapped") from inner
                self.build(boom)
                self.start()
                await self.assert_fatal_once("USB-class error")
                await self.stop()

    async def test_a_usb_fault_report_from_the_session(self):
        async def report(env):
            raise M.UsbFault("the controller stopped answering")
        self.build(report)
        self.start()
        await self.assert_fatal_once("stopped answering")

    async def test_fail_usb_from_another_thread(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        threading.Thread(target=lambda: self.mgr.fail_usb("from the libusb event thread")).start()
        await self.assert_fatal_once("libusb event thread")

    async def test_the_pending_command_watch_reason_reaches_fatal_through_the_heartbeat_probe(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        probe = self.order[2][1][0]
        self.mgr.device.host.pending_command = object()
        self.assertIsNone(probe())
        self.clock.t += 16
        reason = probe()
        self.assertIn("no answer", reason)
        self.mgr.fail_usb(reason)
        await self.assert_fatal_once()

    def test_pending_command_watch_timing(self):
        clock, host = Clock(0), type("H", (), {"pending_command": None})()
        watch = M.PendingCommandWatch(lambda: host, limit=15, clock=clock)
        self.assertIsNone(watch())
        host.pending_command = object()
        self.assertIsNone(watch())
        clock.t = 15
        self.assertIsNone(watch())
        clock.t = 15.5
        self.assertIsNotNone(watch())
        host.pending_command = None
        self.assertIsNone(watch())
        host.pending_command = object()
        clock.t = 100
        self.assertIsNone(watch(), "a new pending command restarts the clock")
        self.assertIsNone(M.PendingCommandWatch(lambda: None, clock=clock)())

    async def test_a_close_failure_is_usb_class(self):
        self.steps.fail["close"] = OSError("x")
        self.build("ready_block")
        self.start()
        await self.ready()
        await self.mgr.shutdown()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.steps.closes, 1)
        self.assertEqual(self.latch.read()[0], "stopped")

    async def test_a_page_scan_failure_is_usb_class(self):
        self.build("block")
        self.steps.fail["scan"] = RuntimeError("x")
        self.start()
        await self.finished()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.mgr.status()["stop_class"], "usb")

    async def test_bring_up_failures_are_fatal_with_one_open_one_close(self):
        for step in ("create_device", "power_on", "check_controller"):
            with self.subTest(step=step):
                await self._fresh()
                self.steps.fail[step] = RuntimeError("x")
                self.build()
                self.start()
                await self.finished()
                self.assertEqual(self.mgr.state, M.FATAL)
                self.assertEqual((self.steps.opens, self.steps.closes), (1, 1))
                self.assertEqual(self.latch.read()[0], "stopped")

    async def test_a_usb_log_line_during_power_on_cancels_the_phase_timer_and_stops_for_good(self):
        """An asynchronous FATAL before POWERED must not leave the 120 s timer armed."""
        async def noisy_power_on(device):
            self.steps.calls.append("power_on")
            logging.getLogger("bumble.drivers.rtk").warning("Firmware file rtl8761bu_fw.bin not found")
            await asyncio.sleep(5)
        self.steps.power_on = noisy_power_on
        self.build()
        self.start()
        await self.finished()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.mgr.status()["stop_class"], "usb")
        self.assertIn("phase_cancel", self.order)
        self.assertEqual((self.steps.opens, self.steps.closes), (1, 1))
        self.assertEqual(self.latch.read()[0], "stopped")
        self.assertNotIn("heartbeat", [o if isinstance(o, str) else o[0] for o in self.order])

    async def test_no_second_open_after_fatal(self):
        self.build("ready_block", "ready_block")
        self.start()
        await self.ready()
        self.mgr.fail_usb("x")
        await self.finished()
        await asyncio.sleep(0.05)
        self.assertEqual(self.steps.opens, 1)
        self.assertEqual(len(self.script.envs), 1)


class ReconnectTests(Rig):
    async def test_bluetooth_class_retries_in_process_on_the_schedule_with_no_reopen(self):
        self.build(*["lost"] * 9)
        self.start()
        await until(lambda: len(self.script.envs) == 10)
        self.assertEqual([d for d, _ in self.delays], [1, 2, 5, 10, 20, 30, 60, 60, 60])
        self.assertTrue(all(state == M.LINK_LOST for _, state in self.delays))
        self.assertEqual((self.steps.opens, self.steps.closes), (1, 0))
        self.assertEqual(self.mgr.status()["reconnects"], 9)
        self.assertEqual(self.mgr.state, M.CONNECTING)

    async def test_a_generic_session_error_and_a_plain_return_are_retried(self):
        self.build("generic", "return", "lost")
        self.start()
        await until(lambda: len(self.script.envs) == 4)
        self.assertNotEqual(self.mgr.state, M.FATAL)

    async def test_the_schedule_resets_after_ready_held_for_60_seconds(self):
        async def held(env):
            for state in (M.SECURING, M.HF_CHANNEL, M.SLC, M.READY):
                await env.enter(state)
            self.clock.t += 61
            raise M.LinkEnded("lost", "x")

        async def short(env):
            for state in (M.SECURING, M.HF_CHANNEL, M.SLC, M.READY):
                await env.enter(state)
            self.clock.t += 5
            raise M.LinkEnded("lost", "x")
        self.build("lost", "lost", short, held, "lost")
        self.start()
        await until(lambda: len(self.script.envs) == 6)
        # lost, lost, a READY that held 5 s (no reset), a READY that held 61 s (reset to 1), then one more loss
        self.assertEqual([d for d, _ in self.delays], [1, 2, 5, 1, 2])

    async def test_a_stranded_call_caps_the_wait_between_attempts_at_5_seconds(self):
        self.build(*["lost"] * 6)
        self.script.reconnect_cap = lambda now: 5.0
        self.start()
        await until(lambda: len(self.script.envs) == 7)
        self.assertEqual([d for d, _ in self.delays], [1, 2, 5, 5, 5, 5])

    async def test_the_schedule_goes_on_from_where_it_was_when_the_stranded_window_ends(self):
        self.build(*["lost"] * 6)
        self.script.reconnect_cap = lambda now: 5.0 if len(self.delays) < 4 else None
        self.start()
        await until(lambda: len(self.script.envs) == 7)
        self.assertEqual([d for d, _ in self.delays], [1, 2, 5, 5, 20, 30])

    async def test_the_cap_is_asked_with_the_managers_clock_and_a_hold_off_is_never_capped(self):
        asked = []
        self.build("hold_off", "lost", "lost")
        self.script.reconnect_cap = lambda now: asked.append(now) or 5.0
        self.start()
        await until(lambda: len(self.script.envs) == 4)
        self.assertEqual([d for d, _ in self.delays], [120, 1, 2])
        self.assertEqual(asked, [self.clock()] * 2)

    async def test_the_gate_follows_ready_and_loss(self):
        gate = C.HiddenCallerGate(hold=3600)
        self.build("ready_lost", "block", gate=gate)
        self.start()
        await until(lambda: len(self.script.envs) == 2)
        self.assertFalse(gate.allows_decline(self.clock.t + 4000), "a loss restarts the hour")
        self.assertEqual(self.mgr.state, M.CONNECTING)

    async def test_the_gate_opens_after_an_hour_of_ready(self):
        gate = C.HiddenCallerGate(hold=3600)
        self.build("ready_block", gate=gate)
        self.start()
        await self.ready()
        self.assertFalse(gate.allows_decline(self.clock.t + 3599))
        self.assertTrue(gate.allows_decline(self.clock.t + 3601))

    async def test_trips_over_the_ceiling_are_fatal(self):
        self.build("ready_trip", "ready_trip", "ready_trip", "ready_trip", "block")
        self.start()
        await self.finished()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertIn("keeps sending data the guard refuses", self.mgr.status()["stop_reason"])
        self.assertEqual(len(self.script.envs), 4)
        self.assertEqual(self.steps.closes, 1)

    async def test_three_trips_are_not_fatal(self):
        self.build("trip", "trip", "trip", "block")
        self.start()
        await until(lambda: len(self.script.envs) == 4)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 3)
        self.assertNotEqual(self.mgr.state, M.FATAL)

    async def test_trips_spread_over_more_than_an_hour_are_not_fatal(self):
        def spaced(env):
            async def run(env):
                self.clock.t += 1500
                raise M.LinkEnded("trip", "x")
            return run
        self.build(spaced(None), spaced(None), spaced(None), spaced(None), "block")
        self.start()
        await until(lambda: len(self.script.envs) == 5)
        self.assertNotEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 3)

    async def test_three_consecutive_auth_failures_are_fatal(self):
        self.build("auth", "auth", "auth", "block")
        self.start()
        await self.finished()
        self.assertIn("pair again", self.mgr.status()["stop_reason"])
        self.assertEqual(len(self.script.envs), 3)

    async def test_reaching_ready_resets_the_auth_count(self):
        self.build("auth", "auth", "ready_lost", "auth", "auth", "block")
        self.start()
        await until(lambda: len(self.script.envs) == 6)
        self.assertNotEqual(self.mgr.state, M.FATAL)

    async def test_hold_off_doubles_within_the_hour_and_is_capped(self):
        self.build("hold_off", "hold_off", "hold_off", "hold_off", "hold_off", "block")
        self.start()
        await until(lambda: len(self.script.envs) == 6)
        self.assertEqual([d for d, _ in self.delays], [120, 240, 480, 900, 900])
        self.assertTrue(all(state == M.HOLD_OFF for _, state in self.delays))
        self.assertEqual(self.mgr.status()["hf_drops_for_foreign_audio"], 5)
        self.assertEqual(self.steps.opens, 1)

    async def test_hold_off_starts_over_after_an_hour_without_repeats(self):
        async def late(env):
            self.clock.t += 4000
            raise M.LinkEnded("hold_off", "x")
        self.build("hold_off", "hold_off", late, "block")
        self.start()
        await until(lambda: len(self.script.envs) == 4)
        self.assertEqual([d for d, _ in self.delays], [120, 240, 120])

    async def test_no_paging_during_hold_off(self):
        seen = []

        async def sleep_probe(delay):
            seen.append((self.mgr.state, self.mgr._scan_on))
        self.build("ready_hold_off", "block")
        self.mgr._sleep = sleep_probe
        self.start()
        await until(lambda: len(self.script.envs) == 2)
        self.assertEqual(seen, [(M.HOLD_OFF, False)])


class SessionHooksTests(Rig):
    async def test_a_trip_request_from_another_thread_ends_the_session_as_a_trip(self):
        self.build("ready_block", "block")
        self.start()
        await self.ready()
        env = self.mgr.env
        threading.Thread(target=lambda: env.trip("the guard refused a line")).start()
        await until(lambda: len(self.script.envs) == 2)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 1)
        self.assertEqual(self.script.cleaned[0], 1, "the session's own cleanup ran")

    async def test_a_stale_epoch_trip_is_ignored(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        self.mgr.request_trip("old", epoch=self.mgr.epoch + 7)
        await asyncio.sleep(0.05)
        self.assertEqual(self.mgr.state, M.READY)

    async def test_the_sink_on_packet_pattern_is_a_trip_only_while_ready(self):
        self.build("block", "ready_block", "block")
        self.start()
        await until(lambda: self.mgr.state == M.CONNECTING)
        logging.getLogger("bumble.transport.usb").error("!!! Exception in sink.on_packet")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.script.envs), 1, "not READY: no trip")
        self.mgr._cancel_session()                   # end the first session by hand
        await until(lambda: self.mgr.state == M.READY)
        logging.getLogger("bumble.transport.usb").error("!!! Exception in sink.on_packet")
        await until(lambda: len(self.script.envs) == 3)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 1)

    async def test_iso_errors_are_counted_never_fatal(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        for _ in range(5):
            logging.getLogger("bumble.host").error("ISO packet status error: 1")
        self.assertEqual(self.mgr.status()["iso_errors"], 5)
        self.assertEqual(self.mgr.state, M.READY)

    def dlc(self, connection):
        class Dlc:
            disconnects = 0

            async def disconnect(inner):
                Dlc.disconnects += 1
        d = Dlc()
        d.multiplexer = type("Mux", (), {"l2cap_channel": type("Ch", (), {"connection": connection})()})()
        d.cls = Dlc
        return d

    async def test_a_dlc_is_handed_over_only_for_the_current_connection_in_the_right_states(self):
        got = []
        conn = object()

        async def session(env):
            env.set_connection(conn)
            env.on_dlc = got.append
            await env.enter(M.SECURING)
            await env.enter(M.HF_CHANNEL)
            await asyncio.Event().wait()
        self.build(session)
        self.start()
        await until(lambda: self.mgr.state == M.HF_CHANNEL)
        good = self.dlc(conn)
        self.mgr.on_incoming_dlc(good)
        self.assertEqual(got, [good])
        stale = self.dlc(object())
        self.mgr.on_incoming_dlc(stale)
        await asyncio.sleep(0.01)
        self.assertEqual(got, [good])
        self.assertEqual((stale.cls.disconnects, self.mgr.stray_dlcs), (1, 1))

    async def test_a_dlc_in_ready_or_without_a_session_is_disconnected(self):
        conn = object()

        async def session(env):
            env.set_connection(conn)
            env.on_dlc = lambda dlc: self.fail("must not be handed over")
            for state in (M.SECURING, M.HF_CHANNEL, M.SLC, M.READY):
                await env.enter(state)
            await asyncio.Event().wait()
        self.build(session)
        stray = self.dlc(conn)
        self.mgr.on_incoming_dlc(stray)              # before any session
        self.start()
        await self.ready()
        again = self.dlc(conn)
        self.mgr.on_incoming_dlc(again)
        await asyncio.sleep(0.01)
        self.assertEqual(self.mgr.stray_dlcs, 2)
        self.assertEqual((stray.cls.disconnects, again.cls.disconnects), (1, 1))

    async def test_entering_a_state_from_a_dead_epoch_is_ignored(self):
        self.build("ready_lost", "block")
        self.start()
        await until(lambda: len(self.script.envs) == 2)
        old = self.script.envs[0]
        await old.enter(M.READY)
        self.assertEqual(self.mgr.state, M.CONNECTING)


class TripAccountingTests(Rig):
    """A requested trip counts whatever the session does with the cancellation."""

    async def _ready_session(self, env, on_cancel):
        for state in (M.SECURING, M.HF_CHANNEL, M.SLC, M.READY):
            await env.enter(state)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await on_cancel()

    async def _four_trips(self):
        for n in range(1, 5):
            await until(lambda: self.mgr.state == M.READY and self.mgr.epoch == n)
            self.mgr.request_trip("guard refused a line", self.mgr.epoch)
            if n < 4:
                await until(lambda: self.mgr.epoch == n + 1)
        await self.finished()

    async def test_a_session_that_swallows_the_cancel_still_counts_the_trip(self):
        async def swallow():
            return
        self.build(*[lambda env: self._ready_session(env, swallow)] * 5)
        self.start()
        await self._four_trips()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertIn("keeps sending data the guard refuses", self.mgr.status()["stop_reason"])

    async def test_a_cleanup_that_raises_link_ended_lost_still_counts_the_trip(self):
        async def lost():
            raise M.LinkEnded("lost", "acl gone")
        self.build(*[lambda env: self._ready_session(env, lost)] * 5)
        self.start()
        await self._four_trips()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.mgr.status()["stop_class"], "bluetooth")

    async def test_a_usb_error_in_the_cleanup_is_still_usb_class(self):
        async def usb():
            class USBError(Exception):
                pass
            raise USBError("x")
        self.build(lambda env: self._ready_session(env, usb))
        self.start()
        await until(lambda: self.mgr.state == M.READY)
        self.mgr.request_trip("guard refused a line", self.mgr.epoch)
        await self.finished()
        self.assertEqual((self.mgr.state, self.mgr.status()["stop_class"]), (M.FATAL, "usb"))
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    async def test_a_cleanup_that_never_ends_is_usb_class_after_the_budget(self):
        async def hang():
            await asyncio.sleep(60)
        self.build(lambda env: self._ready_session(env, hang))
        with mock.patch.object(M, "SESSION_CLEANUP_TIMEOUT", 0.2):
            self.start()
            await until(lambda: self.mgr.state == M.READY)
            self.mgr.request_trip("guard refused a line", self.mgr.epoch)
            await until(lambda: self.mgr.state == M.FATAL)
        self.assertEqual(self.mgr.status()["stop_class"], "usb")
        self.assertIn("did not end after a trip", self.mgr.status()["stop_reason"])
        self.assertFalse(self.mgr.status()["telephony"])
        await self.finished()


class BumbleStepsRefusalTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_real_steps_refuse_to_open_usb_in_a_test_process(self):
        steps = M.BumbleSteps(tempfile.gettempdir())
        with mock.patch.object(R, "USB_BLOCKED", True), \
                mock.patch("probe.usbguard.enable_usb", side_effect=AssertionError("USB enabled")) as enable:
            with self.assertRaises(R.RuntimeSetupError):
                await steps.open_transport(mock.Mock())
            with self.assertRaises(R.RuntimeSetupError):
                steps.preflight(mock.Mock())
            enable.assert_not_called()


class ShutdownTests(Rig):
    async def test_shutdown_cleans_the_session_scans_off_closes_once_and_latches_clean(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        self.assertTrue(await self.mgr.shutdown())
        self.assertEqual(self.mgr.state, M.STOPPED)
        self.assertEqual(self.script.cleaned, [1])
        self.assertEqual(self.steps.calls[-2:], ["scan_off", "close"])
        self.assertEqual((self.steps.opens, self.steps.closes), (1, 1))
        self.assertEqual(self.latch.read()[0], "closed_clean")
        self.assertTrue(await self.mgr.shutdown())
        self.assertEqual(self.steps.closes, 1, "idempotent")
        self.assertIn(M.STOPPING, self.mgr.history)

    async def test_shutdown_after_a_usb_fault_keeps_the_stopped_latch(self):
        self.build("ready_block")
        self.start()
        await self.ready()
        self.mgr.fail_usb("x")
        await self.finished()
        await self.mgr.shutdown()
        self.assertEqual(self.mgr.state, M.FATAL)
        self.assertEqual(self.latch.read()[0], "stopped")
        self.assertEqual(self.steps.closes, 1)

    async def test_a_fault_while_stopping_never_reads_as_a_clean_close(self):
        self.build("ready_block")
        self.start()
        await self.ready()

        async def failing_close(transport):
            self.mgr.fail_usb("a USB error during the close")
            self.steps.closes += 1
        self.steps.close_transport = failing_close
        await self.mgr.shutdown()
        self.assertNotEqual(self.latch.read()[0], "closed_clean")

    async def test_shutdown_before_start_is_stopped_and_touches_nothing(self):
        self.build()
        await self.mgr.shutdown()
        self.assertEqual(self.mgr.state, M.STOPPED)
        self.assertEqual((self.steps.opens, self.steps.closes), (0, 0))
        self.assertIsNone(self.latch.read())

    async def test_shutdown_during_hold_off_stops_quietly(self):
        gate = asyncio.Event()

        async def sleep(delay):
            await gate.wait()
        self.build("ready_hold_off")
        self.mgr._sleep = sleep
        self.start()
        await until(lambda: self.mgr.state == M.HOLD_OFF)
        self.assertTrue(await self.mgr.shutdown())
        self.assertEqual(self.steps.closes, 1)


class PatternCounterTests(unittest.TestCase):
    def record(self, name, text):
        return logging.LogRecord(name, logging.ERROR, __file__, 1, text, None, None)

    def test_bounded_after_100000_records(self):
        fired = []
        counter = M.PatternCounter(on_usb=fired.append)
        before = len(counter.counters)
        for i in range(100_000):
            counter.emit(self.record("bumble.host", f"ISO packet status error: {i} call +1206555{i % 1000:04d}"))
        self.assertEqual(counter.count("iso_error"), 100_000)
        self.assertEqual(len(counter.recent), 50)
        self.assertEqual(len(counter.counters), before)
        self.assertEqual(fired, [])
        self.assertTrue(all("1206555" not in m for m in counter.recent), "recent messages are masked")

    def test_usb_pattern_fires_once_and_a_bt_pattern_every_time(self):
        usb, bt = [], []
        counter = M.PatternCounter(on_usb=usb.append, on_bt=bt.append)
        for _ in range(3):
            counter.emit(self.record("bumble.transport.usb", "transfer not completed"))
            counter.emit(self.record("bumble.transport.usb", "!!! Exception in sink.on_packet"))
        self.assertEqual(len(usb), 1)
        self.assertEqual(len(bt), 3)
        self.assertEqual(counter.count("usb_incomplete"), 3)

    def test_the_wrong_logger_does_not_match(self):
        usb = []
        counter = M.PatternCounter(on_usb=usb.append)
        counter.emit(self.record("somebody.else", "transfer not completed"))
        counter.emit(self.record("bumble.transport", "transfer not completed"))
        self.assertEqual(usb, [])

    def test_emit_never_raises(self):
        counter = M.PatternCounter(on_usb=lambda r: 1 / 0)
        counter.emit(self.record("bumble.transport.usb", "transfer not completed"))
        bad = logging.LogRecord("bumble.device", logging.ERROR, __file__, 1, "%d", ("x",), None)
        counter.emit(bad)

    def test_attach_and_detach_are_idempotent(self):
        counter = M.PatternCounter()
        root = logging.getLogger()
        before = len(root.handlers)
        counter.attach().attach()
        self.assertEqual(len(root.handlers), before + 1)
        counter.detach()
        counter.detach()
        self.assertEqual(len(root.handlers), before)


class ScoRuleTests(unittest.TestCase):
    """The tolerance rule for one outgoing SCO transfer error (PATTERNS kind "sco"), on an injected clock."""
    OUT = "!!! SCO OUT transfer not completed: status=%s"
    SUBMIT = "!!! exception while submitting SCO transfer: %s"

    def setUp(self):
        self.now = [100.0]
        self.usb = []
        self.counter = M.PatternCounter(on_usb=self.usb.append, clock=lambda: self.now[0])

    def say(self, text, name="bumble.transport.usb"):
        self.counter.emit(logging.LogRecord(name, logging.ERROR, __file__, 1, text, None, None))

    def test_six_lines_spread_over_more_than_the_window_are_tolerated(self):
        for _ in range(6):
            self.say(self.OUT % 1)
            self.now[0] += 2.5
        self.assertEqual(self.usb, [])

    def test_a_quiet_gap_longer_than_the_window_resets_the_burst(self):
        for _ in range(5):
            self.say(self.OUT % 1)
        self.now[0] += M.SCO_ERROR_WINDOW + 1
        for _ in range(5):
            self.say(self.OUT % 1)
        self.assertEqual(self.usb, [])

    def test_a_sixth_inside_the_window_is_fatal_and_says_repeated(self):
        for _ in range(5):
            self.say(self.OUT % 1)
            self.now[0] += 1
        self.assertEqual(self.usb, [])
        self.say(self.OUT % 1)
        self.assertEqual(len(self.usb), 1)
        self.assertIn("sco_out_error (repeated):", self.usb[0])

    def test_other_statuses_and_submit_errors_are_fatal_at_once_without_repeated(self):
        for text in (self.OUT % 2, self.OUT % 6, self.SUBMIT % "LIBUSB_ERROR_IO [-1]"):
            self.usb.clear()
            self.counter._fired.discard("sco")
            self.say(text)
            self.assertEqual(len(self.usb), 1, text)
            self.assertNotIn("repeated", self.usb[0])

    def test_status_5_sets_device_gone(self):
        self.say(self.OUT % 5)
        self.assertTrue(self.counter.device_gone)
        self.assertEqual(len(self.usb), 1)

    def test_a_tolerated_status_1_does_not_set_device_gone(self):
        self.say(self.OUT % 1)
        self.assertFalse(self.counter.device_gone)

    def test_the_other_submit_error_is_tolerated(self):
        self.say(self.SUBMIT % "LIBUSB_ERROR_OTHER [-99]")
        self.assertEqual(self.usb, [])

    def test_a_general_transfer_line_is_still_fatal_after_tolerated_sco_lines(self):
        for general in ("!!! OUT transfer not completed: status=1", "!!! IN transfer not completed: status=1"):
            self.usb.clear()
            counter = M.PatternCounter(on_usb=self.usb.append, clock=lambda: self.now[0])
            self.counter = counter
            self.say(self.OUT % 1)
            self.say(self.OUT % 1)
            self.assertEqual(self.usb, [])
            self.say(general)
            self.assertEqual(len(self.usb), 1, general)
            self.assertIn("usb_incomplete", self.usb[0])

    def test_a_later_bad_status_after_a_tolerated_burst_is_fatal(self):
        for _ in range(3):
            self.say(self.OUT % 1)
        self.say(self.OUT % 2)
        self.assertEqual(len(self.usb), 1)
        self.assertNotIn("repeated", self.usb[0])

    def test_color_codes_are_stripped_before_matching_and_never_reach_the_reason(self):
        self.say("\x1b[31m" + self.OUT % 2 + "\x1b[0m")
        self.assertEqual(len(self.usb), 1)
        self.assertNotIn("\x1b", self.usb[0])
        self.assertTrue(all("\x1b" not in m for m in self.counter.recent))
        self.usb.clear()
        other = M.PatternCounter(on_usb=self.usb.append, clock=lambda: self.now[0])
        other.emit(logging.LogRecord("bumble.transport.usb", logging.ERROR, __file__, 1,
                                     "\x1b[31m" + self.OUT % 1 + "\x1b[0m", None, None))
        self.assertEqual(self.usb, [])


class ClassifyTests(unittest.TestCase):
    def test_classification_uses_class_names_and_never_peer_bytes(self):
        kind, reason = M.classify_exception(ValueError("+12065550100"))
        self.assertEqual(kind, "bt")
        self.assertNotIn("1206555", reason)
        kind, reason = M.classify_exception(type("TransportLostError", (Exception,), {})("x"))
        self.assertEqual(kind, "usb")


class RuntimeTests(unittest.TestCase):
    def test_arm_needs_all_three(self):
        env = {R.ARM_ENV: R.ARM_PHRASE}
        with mock.patch.object(R, "TEST_ONLY", False), mock.patch.object(R, "USB_BLOCKED", False), \
                mock.patch.object(R, "_guards_already_installed", return_value=False):
            self.assertEqual(R.arm(True, env), (True, ""))
            self.assertFalse(R.arm(False, env)[0])
            self.assertFalse(R.arm(None, env)[0])
            self.assertFalse(R.arm(True, {})[0])
            self.assertFalse(R.arm(True, {R.ARM_ENV: "yes"})[0])
            self.assertFalse(R.arm(True, {R.ARM_ENV: R.ARM_PHRASE + " "})[0])
        with mock.patch.object(R, "TEST_ONLY", True):
            self.assertFalse(R.arm(True, env)[0])
        with mock.patch.object(R, "USB_BLOCKED", True):
            self.assertFalse(R.arm(True, env)[0])
        with mock.patch.object(R, "_guards_already_installed", return_value=True):
            self.assertFalse(R.arm(True, env)[0])

    def test_this_test_process_is_blocked_and_unarmed(self):
        """The runner installed the USB block: arming must refuse even with the right variable."""
        self.assertTrue(R.TEST_ONLY)
        self.assertFalse(R.arm(True, {R.ARM_ENV: R.ARM_PHRASE})[0])
        self.assertNotIn(R.ARM_ENV, os.environ)
        with self.assertRaises(R.RuntimeSetupError):
            R.assert_not_armed_in_environment({R.ARM_ENV: "anything"})

    def test_interpreter_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            venv = Path(tmp) / ".venv"
            venv.mkdir()
            self.assertEqual(R.require_probe_interpreter(str(venv), str(venv)), venv.resolve())
            with self.assertRaises(R.RuntimeSetupError):
                R.require_probe_interpreter(tmp, str(venv))

    def test_probe_path_is_appended_not_prepended(self):
        R.add_probe_path()
        self.assertIn(str(R.PROBE_DIR.resolve()), sys.path)
        self.assertNotEqual(sys.path[0], str(R.PROBE_DIR.resolve()))

    def test_setup_masking_covers_every_root_handler_and_disables_debug(self):
        root = logging.getLogger()
        saved = (list(root.handlers), logging.root.manager.disable)
        self.addCleanup(lambda: (root.handlers.__setitem__(slice(None), saved[0]), logging.disable(saved[1])))
        plain_a, plain_b = logging.StreamHandler(), logging.StreamHandler()
        plain_a.setFormatter(logging.Formatter("%(message)s"))
        root.handlers[:] = [plain_a, plain_b]
        logging.disable(logging.NOTSET)
        self.assertFalse(R.masking_ok())
        R.setup_masking()
        self.assertTrue(R.masking_ok())
        self.assertEqual(logging.root.manager.disable, logging.DEBUG)
        for handler in root.handlers:
            line = handler.formatter.format(logging.LogRecord("x", logging.INFO, "f", 1,
                                                              "call +12065550100 from AA:BB:CC:DD:EE:FF", None, None))
            self.assertNotIn("12065550100", line)
            self.assertNotIn("AA:BB:CC:DD:EE", line)
        root.addHandler(logging.StreamHandler())      # a handler added later breaks the invariant
        self.assertFalse(R.masking_ok())
        R.setup_masking()
        self.assertTrue(R.masking_ok())

    def test_masking_is_not_ok_with_no_handlers(self):
        root = logging.getLogger()
        saved = list(root.handlers)
        self.addCleanup(lambda: root.handlers.__setitem__(slice(None), saved))
        root.handlers[:] = []
        self.assertFalse(R.masking_ok())

    def test_no_snooper(self):
        self.assertTrue(R.no_snooper({}))
        self.assertFalse(R.no_snooper({"BUMBLE_SNOOPER": "x"}))


class StateGateTests(unittest.TestCase):
    def make_state(self, tmp, bonds=1, mode=0o600, markers=("preflight", "stage-a", "stage-b", "pair")):
        import hashlib
        from probe import util
        state = Path(tmp)
        fw = state / "firmware"
        fw.mkdir()
        blob = b"firmware"
        (fw / "rtl8761bu_fw.bin").write_bytes(blob)
        (state / "config.json").write_text(json.dumps(
            {"expected_sha256": {"rtl8761bu_fw.bin": hashlib.sha256(blob).hexdigest()}}))
        for name in markers:
            util.write_marker(state, name, {"macos_build": "TESTBUILD", "moniker": "usb:0"})
        keys = {"ns": {f"AA:BB:CC:DD:EE:0{i}/P": {"link_key": {"value": "00"}} for i in range(bonds)}}
        (state / "keys.json").write_text(json.dumps(keys))
        os.chmod(state / "keys.json", mode)
        return state

    def gates(self, state):
        from probe import util
        with mock.patch.object(util, "macos_build", return_value="TESTBUILD"):
            return R.check_state_gates(state)

    def test_all_gates_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = self.gates(self.make_state(tmp))
            self.assertEqual(info.moniker, "usb:0+sco=0")

    def test_each_gate_refuses(self):
        cases = {
            "missing marker": dict(markers=("preflight", "stage-a", "stage-b")),
            "no bond": dict(bonds=0),
            "two bonds": dict(bonds=2),
            "loose mode": dict(mode=0o644),
        }
        for name, kw in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                state = self.make_state(tmp, **kw)
                with self.assertRaises(R.RuntimeSetupError):
                    self.gates(state)

    def test_a_different_macos_build_refuses(self):
        from probe import util
        with tempfile.TemporaryDirectory() as tmp:
            state = self.make_state(tmp)
            with mock.patch.object(util, "macos_build", return_value="OTHER"), self.assertRaises(R.RuntimeSetupError):
                R.check_state_gates(state)

    def test_a_wrong_firmware_hash_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = self.make_state(tmp)
            (state / "firmware" / "rtl8761bu_fw.bin").write_bytes(b"tampered")
            with self.assertRaises(R.RuntimeSetupError):
                self.gates(state)

    def test_a_missing_or_unparsable_key_store_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = self.make_state(tmp)
            (state / "keys.json").write_text("{nope")
            os.chmod(state / "keys.json", 0o600)
            with self.assertRaises(R.RuntimeSetupError):
                self.gates(state)
            (state / "keys.json").unlink()
            with self.assertRaises(R.RuntimeSetupError):
                self.gates(state)

    def test_static_preflight_refuses_root_and_a_snooper_before_anything_else(self):
        with self.assertRaises(R.RuntimeSetupError):
            R.static_preflight("/nonexistent", geteuid=lambda: 0)
        with self.assertRaises(R.RuntimeSetupError):
            R.static_preflight("/nonexistent", environ={"BUMBLE_SNOOPER": "x"}, geteuid=lambda: 501)
        with self.assertRaises(R.RuntimeSetupError):
            R.static_preflight("/nonexistent", environ={}, geteuid=lambda: 501, prefix="/tmp", expected_prefix="/elsewhere")


class SecondRoundTests(Rig):
    """Review round 2: FATAL is absorbing, and the native USB close is never cancelled half way."""

    async def test_a_fault_latched_between_a_transition_check_and_its_write_still_closes_the_transport(self):
        """Codex 7 / Agy 1: the ordinary state overwrote FATAL, run() then re-raised the cancellation before the close."""
        mgr = self.build("block")
        real = self.steps.set_page_scan

        async def scan(device, on):
            await real(device, on)
            if on:
                t = threading.Thread(target=mgr.fail_usb, args=("a driver log line",))
                t.start()
                t.join()                  # FATAL is latched; the manager is about to write CONNECTING over it
        self.steps.set_page_scan = scan
        self.start()
        await self.finished()
        self.assertFalse(self.task.cancelled())
        self.assertEqual(mgr.state, M.FATAL)
        self.assertEqual(self.steps.closes, 1)
        self.assertEqual(self.latch.read()[0], "stopped")

    async def test_fatal_and_stopped_take_no_ordinary_state(self):
        mgr = self.build()
        for terminal in (M.FATAL, M.STOPPED):
            mgr._state = terminal
            mgr._set(M.READY)
            mgr._set(M.LINK_LOST)
            self.assertEqual(mgr.state, terminal)

    def slow_close(self, seconds):
        self.released = []

        async def close(transport):
            self.steps.closes += 1
            try:
                await asyncio.sleep(seconds)
            except asyncio.CancelledError:
                self.released.append("cancelled")
                raise
            self.released.append("released")
        self.steps.close_transport = close

    async def test_a_close_that_outlives_its_deadline_is_not_cancelled_and_the_process_stays_when_it_finishes(self):
        """Codex 6: wait_for cancelled the close before the interfaces were released; a later close returned at once."""
        self.slow_close(0.35)
        self.exits = []
        mgr = self.build("ready_block", exit_fn=self.exits.append)
        with mock.patch.object(M, "CLOSE_TIMEOUT", 0.1), mock.patch.object(M, "CLOSE_EXIT_GRACE", 2.0):
            self.start()
            await self.ready()
            await mgr.shutdown()
        self.assertEqual(self.released, ["released"])
        self.assertEqual((self.exits, self.steps.closes), ([], 1))
        self.assertEqual(mgr.state, M.FATAL)               # the deadline was missed: USB class, as before

    async def test_a_close_that_never_finishes_leaves_through_the_latched_exit(self):
        self.slow_close(30)
        self.exits = []
        mgr = self.build("ready_block", exit_fn=self.exits.append)
        with mock.patch.object(M, "CLOSE_TIMEOUT", 0.1), mock.patch.object(M, "CLOSE_EXIT_GRACE", 0.2):
            self.start()
            await self.ready()
            await mgr.shutdown()
        self.assertEqual(self.exits, [4])
        self.assertEqual(self.latch.read()[0], "stopped")
        self.assertTrue(any("did not finish" in c for c in self.cps), self.cps[-4:])
        self.assertEqual(self.steps.closes, 1)
        mgr._native_close.cancel()                          # the test's own clean up


class ImportTests(unittest.TestCase):
    def test_importing_the_three_modules_pulls_in_no_bumble_usb1_or_probe(self):
        import subprocess
        code = ("import sys; import sparephone.macbt.runtime, sparephone.macbt.loop, sparephone.macbt.lifecycle; "
                "bad = [m for m in ('bumble', 'usb1', 'probe') if m in sys.modules]; "
                "sys.exit(1 if bad else 0)")
        root = Path(M.__file__).resolve().parents[2]
        done = subprocess.run([sys.executable, "-B", "-c", code], cwd=root, env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(root)})
        self.assertEqual(done.returncode, 0)


class SourceScanTests(unittest.TestCase):
    """The modules of this package never import Bumble, usb1 or the probe at module level."""

    def test_no_module_level_bumble_usb1_or_probe_import(self):
        import re
        root = Path(M.__file__).parent
        pattern = re.compile(r"^(import|from)\s+(bumble|usb1|probe)\b", re.M)
        for name in ("runtime.py", "loop.py", "lifecycle.py"):
            self.assertIsNone(pattern.search((root / name).read_text()), name)

    def test_no_em_dash_and_no_accept_without_an_address(self):
        root = Path(M.__file__).parent
        for name in ("runtime.py", "loop.py", "lifecycle.py"):
            text = (root / name).read_text()
            self.assertNotIn(chr(0x2014), text)
            self.assertNotIn(".accept(", text)


if __name__ == "__main__":
    unittest.main()
