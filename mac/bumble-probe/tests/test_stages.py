import asyncio
import os
import tempfile
import types
import unittest
from pathlib import Path

from probe import boot, stages, util

boot.ensure_vendor()

from bumble import hci  # noqa: E402
from bumble.keys import JsonKeyStore, PairingKeys  # noqa: E402


def peer_text(tag=0x31):
    return ":".join(f"{b:02x}" for b in bytes([tag, 2, 3, 4, 5, 6]))


class KeyStoreTests(unittest.IsolatedAsyncioTestCase):
    """The key store is built with Bumble's own JsonKeyStore, as a separate `call` process will read it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name).resolve()
        self.old_umask = os.umask(0o077)
        self.addCleanup(os.umask, self.old_umask)

    async def put(self, name, authenticated):
        name = f"{name}/P"  # Bumble names classic entries str(Address), which ends in /P
        store = JsonKeyStore("namespace-one", str(self.dir / "keys.json"))
        keys = PairingKeys(link_key=PairingKeys.Key(value=bytes(range(16)), authenticated=authenticated), link_key_type=5)
        await store.update(name, keys)
        return store

    async def test_key_file_is_mode_0600_under_the_programs_umask(self):
        await self.put(peer_text(), True)
        self.assertEqual(util.file_mode(self.dir / "keys.json"), 0o600)

    async def test_bonded_address_round_trips_through_a_fresh_store(self):
        await self.put(peer_text(), True)
        reader = types.SimpleNamespace(keystore=JsonKeyStore("namespace-one", str(self.dir / "keys.json")))
        address, name = await stages.bonded_address(reader)
        self.assertEqual(address, hci.Address(peer_text() + "/P"))

    async def test_unauthenticated_bond_is_refused(self):
        await self.put(peer_text(), False)
        reader = types.SimpleNamespace(keystore=JsonKeyStore("namespace-one", str(self.dir / "keys.json")))
        with self.assertRaises(util.ProbeError):
            await stages.bonded_address(reader)

    async def test_zero_or_two_bonds_are_refused(self):
        reader = types.SimpleNamespace(keystore=JsonKeyStore("namespace-one", str(self.dir / "keys.json")))
        with self.assertRaises(util.ProbeError):
            await stages.bonded_address(reader)
        await self.put(peer_text(0x31), True)
        await self.put(peer_text(0x32), True)
        with self.assertRaises(util.ProbeError):
            await stages.bonded_address(reader)


class SecureLinkTests(unittest.IsolatedAsyncioTestCase):
    def conn(self, *, auth_ok=True, encrypted=False, authenticated=False):
        state = types.SimpleNamespace(is_encrypted=encrypted, authenticated=authenticated, calls=[])

        async def authenticate():
            state.calls.append("authenticate")
            if not auth_ok:
                raise RuntimeError("authentication failure")
            state.authenticated = True

        async def encrypt():
            state.calls.append("encrypt")
            state.is_encrypted = True

        state.authenticate, state.encrypt = authenticate, encrypt
        return state

    async def test_an_incoming_connection_is_authenticated_and_encrypted_too(self):
        c = self.conn()
        await stages.secure_link(c)
        self.assertEqual(c.calls, ["authenticate", "encrypt"])

    async def test_encrypt_is_skipped_when_already_encrypted(self):
        c = self.conn(encrypted=True)
        await stages.secure_link(c)
        self.assertEqual(c.calls, ["authenticate"])

    async def test_failed_authentication_is_refused(self):
        with self.assertRaises(RuntimeError):
            await stages.secure_link(self.conn(auth_ok=False))

    async def test_a_link_that_ends_up_unauthenticated_is_refused(self):
        c = self.conn()

        async def authenticate():  # completes without the link being marked authenticated
            c.calls.append("authenticate")

        c.authenticate = authenticate
        with self.assertRaises(util.ProbeError):
            await stages.secure_link(c)


class ScanOffTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_enable_zero_is_sent_and_a_failure_does_not_raise(self):
        sent = []

        async def send_sync_command(cmd):
            sent.append(cmd)

        ctx = types.SimpleNamespace(cp=lambda t: None,
                                    device=types.SimpleNamespace(host=types.SimpleNamespace(send_sync_command=send_sync_command)))
        await stages.scan_off(ctx)
        self.assertEqual(sent[0].scan_enable, 0)

        async def boom(cmd):
            raise RuntimeError("controller gone")

        ctx.device.host.send_sync_command = boom
        await stages.scan_off(ctx)  # best effort
        await stages.scan_off(types.SimpleNamespace(cp=lambda t: None))  # no device yet


class StageHelperTests(unittest.TestCase):
    def test_the_side_that_opened_the_link_opens_the_hands_free_channel_at_once(self):
        """Real iPhone, 2026-11-27: the Mac connected out, idled 8 s waiting for the phone, and the phone hung up the link."""
        self.assertEqual(stages.dlc_wait_seconds("outgoing"), 0.0)
        self.assertEqual(stages.dlc_wait_seconds("incoming"), stages.DLC_WAIT_SECONDS)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name).resolve()

    def test_vid_pid_moniker_is_refused_and_index_form_gets_the_sco_option(self):
        util.write_marker(self.state, "preflight", {"moniker": "usb:20-1"})
        self.assertEqual(stages.moniker_for(self.state, "stage-a", None), "usb:20-1")
        self.assertEqual(stages.moniker_for(self.state, "stage-b", None), "usb:20-1+sco=0")
        self.assertEqual(stages.moniker_for(self.state, "pair", None), "usb:20-1")
        self.assertEqual(stages.moniker_for(self.state, "call", "usb:0"), "usb:0+sco=0")
        with self.assertRaises(util.ProbeError):
            stages.moniker_for(self.state, "call", "usb:2357:0604")

    def test_every_vid_pid_spelling_and_odd_moniker_is_refused(self):
        """Bumble treats any spec containing ':' as VID:PID and opens every device on the bus to read serials."""
        bad = ("usb:2357:0604", "usb:2357:604", "usb:0x2357:0x0604", "usb:0:1", "usb:0!", "usb:0+sco=1!", "usb:0+sco=1",
               "usb:", "usb:-1", "usb:1-", "usb:1-2.", "usb:a", "usb:20-1:2", "serial:/dev/null", "tcp-client:x:1", "usb:0 ")
        for spec in bad:
            with self.assertRaises(util.ProbeError, msg=spec):
                stages.moniker_for(self.state, "call", spec)
        for spec, want in (("usb:0", "usb:0+sco=0"), ("usb:20-1", "usb:20-1+sco=0"), ("usb:20-1.4.2", "usb:20-1.4.2+sco=0")):
            self.assertEqual(stages.moniker_for(self.state, "call", spec), want)

    def test_pair_needs_a_terminal(self):
        import io

        with self.assertRaises(util.ProbeError):
            stages.require_tty("pair", io.StringIO("yes\nyes\n"))
        tty = types.SimpleNamespace(isatty=lambda: True)
        stages.require_tty("pair", tty)
        stages.require_tty("stage-a", io.StringIO(""))  # only pairing needs a person

    def test_bumble_snooper_is_refused(self):
        from unittest import mock

        with mock.patch.dict(os.environ, {"BUMBLE_SNOOPER": "btsnoop:file:/x"}):
            with self.assertRaises(util.ProbeError) as raised:
                stages.prepare_environment(self.state, {}, lambda t: None)
        self.assertIn("BUMBLE_SNOOPER", str(raised.exception))

    def test_sco_alt_override_is_opt_in_and_falls_back_to_bumbles_choice(self):
        class FakeTransport:
            sco_links = {}
            sco_settings = {1: "a", 3: "b"}

            def select_sco_alternate_setting(self):
                return 1

        mod = types.SimpleNamespace(UsbTransport=FakeTransport)
        t = FakeTransport()
        stages.apply_sco_alt_override(mod, 3)
        self.assertEqual(t.select_sco_alternate_setting(), 1)  # no link: Bumble's answer (alt 0 logic is its own)
        t.sco_links = {5: object()}
        self.assertEqual(t.select_sco_alternate_setting(), 3)
        t.sco_settings = {1: "a"}  # the adapter does not offer it
        self.assertEqual(t.select_sco_alternate_setting(), 1)

    def test_moniker_needs_preflight_or_an_override(self):
        with self.assertRaises(util.ProbeError):
            stages.moniker_for(self.state, "stage-a", None)

    def _ctx(self, stage, messages):
        ctx = stages.Ctx()
        ctx.stage, ctx.state = stage, self.state
        ctx.fw_log = util.LogCapture.__new__(util.LogCapture)
        ctx.fw_log.messages = messages
        return ctx

    def _host(self, **kw):
        values = dict(hci_version=11, hci_subversion=1, lmp_version=11, lmp_subversion=2)
        values.update(kw)
        return types.SimpleNamespace(local_version=types.SimpleNamespace(**values))

    def test_firmware_not_found_warning_fails_the_stage(self):
        ctx = self._ctx("stage-a", ["Firmware file x not found"])
        with self.assertRaises(util.ProbeError):
            stages.check_controller(ctx, self._host())

    def test_later_stages_must_see_the_controller_version_stage_a_recorded(self):
        host = self._host()
        ctx = self._ctx("stage-a", [])
        version = stages.check_controller(ctx, host)
        util.write_marker(self.state, "stage-a", {"local_version": version})
        stages.check_controller(self._ctx("pair", []), host)
        with self.assertRaises(util.ProbeError):
            stages.check_controller(self._ctx("pair", []), self._host(lmp_subversion=99))

    def test_stage_table_is_complete(self):
        self.assertEqual(set(stages.BODIES), set(util.USB_STAGES))
        self.assertEqual(set(stages.WATCHDOG_SECONDS), set(util.USB_STAGES))
        self.assertEqual(stages.SCO_SPEC["stage-a"], "")  # stage A never claims the audio interface
        self.assertEqual(stages.SCO_SPEC["pair"], "")


if __name__ == "__main__":
    unittest.main()


class SnapshotAndFlowTests(unittest.IsolatedAsyncioTestCase):
    def test_link_snapshot_keeps_the_alt_setting_after_the_link_goes_down(self):
        rec = types.SimpleNamespace(alt_settings=[])
        sink = types.SimpleNamespace(sco_packet_data_size=0)
        snap = stages.LinkSnapshot(rec, sink)
        snap.take()
        self.assertIsNone(snap.alt)
        rec.alt_settings.append((1, 1))  # link up: Bumble switches to alt 1 and sizes the sink
        sink.sco_packet_data_size = 45
        snap.take()
        rec.alt_settings.append((1, 0))  # link down: back to alt 0, size zeroed
        sink.sco_packet_data_size = 0
        snap.take()
        self.assertEqual((snap.alt, snap.packet_size), ((1, 1), 45))

    async def test_stage_b_fails_unless_the_risky_step_was_seen(self):
        ctx = stages.Ctx()
        ctx.stop = asyncio.Event()
        ctx.stop.set()  # hold() returns at once
        ctx.rec = stages.Recorder()
        with self.assertRaises(util.ProbeError):
            await stages.body_stage_b(ctx)
        ctx.rec.events += [("claimInterface", (0,)), ("claimInterface", (1,))]
        ctx.rec.alt_settings += [(1, 3), (1, 0)]
        self.assertEqual((await stages.body_stage_b(ctx))["alt_settings"], [(1, 3), (1, 0)])

    async def test_ctrl_c_cancels_a_stuck_body_after_the_grace_period(self):
        ctx = types.SimpleNamespace(stop=asyncio.Event(), cp=lambda t: None)

        async def stuck():
            await asyncio.sleep(60)

        asyncio.get_running_loop().call_later(0.05, ctx.stop.set)
        with self.assertRaises(util.ProbeError):
            await asyncio.wait_for(stages.run_body(ctx, stuck(), grace=0.1), 5)

    async def test_ctrl_c_lets_a_body_that_winds_down_finish(self):
        ctx = types.SimpleNamespace(stop=asyncio.Event(), cp=lambda t: None)

        async def tidy():
            await ctx.stop.wait()
            await asyncio.sleep(0.05)
            return "closed itself"

        asyncio.get_running_loop().call_later(0.05, ctx.stop.set)
        self.assertEqual(await stages.run_body(ctx, tidy(), grace=2), "closed itself")

    def test_the_usb1_handle_class_has_no_slots(self):
        import usb1

        self.assertFalse(hasattr(usb1.USBDeviceHandle, "__slots__"))  # instance wrapping depends on it


class TimedOutAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_timed_out_ata_is_followed_by_a_hang_up(self):
        from probe import hf as hf_mod

        sent = []

        class FakeHf:
            EVENT_RING, EVENT_AG_INDICATOR = "ring", "ag_indicator"
            failure = None
            ag_indicators = []
            handlers = {}

            def on(self, name, fn):
                self.handlers[name] = fn

            async def execute_command(self, cmd, timeout=1.0, response_type=None):
                sent.append(cmd)
                if cmd == "ATA":
                    raise asyncio.TimeoutError()

        fake = FakeHf()
        task = asyncio.ensure_future(asyncio.sleep(30))
        session = hf_mod.CallSession(fake, task, wait_incoming=5, max_call=1)
        run = asyncio.ensure_future(session.run())
        await asyncio.sleep(0.1)
        fake.handlers["ring"]()
        fake.handlers["ring"]()
        out = await asyncio.wait_for(run, 20)
        task.cancel()
        self.assertEqual(sent[:2], ["AT+VGS=15", "ATA"])
        self.assertIn("AT+CHUP", sent)  # the call may have been answered even though the OK never came
        self.assertTrue(out.ata_sent and not out.answered)


class RunnerOrderTests(unittest.IsolatedAsyncioTestCase):
    """_stage_main with a fake transport and fake body: no USB, no signal handler left behind."""

    def setUp(self):
        import signal
        from unittest import mock

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name).resolve()
        old = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        from probe import usbguard

        self.addCleanup(usbguard.disable_usb)
        # _stage_main calls enable_usb: poison libusb underneath so a regression cannot reach the real bus.
        from tests.test_core import poison_libusb

        for patch in poison_libusb():
            patch.start()
            self.addCleanup(patch.stop)
        self.log = []
        log = self.log

        class Transport:
            async def close(self):
                log.append("close")

        async def open_transport(spec):
            log.append("open")
            return Transport()

        patch = mock.patch("bumble.transport.open_transport", open_transport)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(stages, "scan_off", mock.AsyncMock(side_effect=lambda ctx: log.append("scan_off")))
        patch.start()
        self.addCleanup(patch.stop)
        # The two ownership looks read ioreg: never the real registry in a test (the live service may hold the adapter).
        self.free = mock.patch.object(stages.preflight, "require_adapter_free",
                                      side_effect=lambda allow: log.append(("free", allow)))
        self.owned = mock.patch.object(stages.preflight, "require_owned_after_open",
                                       side_effect=lambda pid, claimed, note=None: log.append(("owned", pid, claimed)))
        snapshot = mock.patch.object(stages.preflight, "snapshot_now", return_value="registry")
        for patch in (self.free, self.owned, snapshot):
            patch.start()
            self.addCleanup(patch.stop)

    def calls(self):
        return [entry for entry in self.log if isinstance(entry, str)]

    async def run_stage(self, stage, body, *, close_fails=False, spec="usb:0"):
        from unittest import mock

        log = self.log
        dog = types.SimpleNamespace(cancel=lambda: log.append("dog.cancel"))
        args = types.SimpleNamespace()
        patches = [mock.patch.dict(stages.BODIES, {stage: body})]
        if close_fails:
            async def bad_close(ctx):
                log.append("close")
                raise RuntimeError("stuck")

            patches.append(mock.patch.object(stages, "close_transport", bad_close))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return await stages._stage_main(stage, args, self.state, lambda t: None, spec, dog)

    async def test_questions_come_after_the_close_and_after_the_watchdog_is_stood_down(self):
        log = self.log

        async def body(ctx):
            async def ask():
                log.append("ask")

            ctx.after_close = ask
            return {"verdict": "PASS"}

        self.assertEqual(await self.run_stage("call", body), 0)
        self.assertEqual(self.calls(), ["open", "scan_off", "close", "dog.cancel", "ask"])
        self.assertIsNotNone(util.read_marker(self.state, "call"))

    async def test_the_watchdog_stays_armed_when_the_close_did_not_complete(self):
        log = self.log

        async def body(ctx):
            async def ask():
                log.append("ask")

            ctx.after_close = ask
            return {}

        self.assertEqual(await self.run_stage("call", body, close_fails=True), 1)
        self.assertNotIn("dog.cancel", log)
        self.assertNotIn("ask", log)  # nobody is asked anything while the adapter may still be claimed

    async def test_a_failing_body_still_switches_scanning_off_before_the_close(self):
        async def body(ctx):
            raise util.ProbeError("nope")

        self.assertEqual(await self.run_stage("pair", body), 1)
        self.assertEqual(self.calls()[:3], ["open", "scan_off", "close"])
        self.assertIsNone(util.read_marker(self.state, "pair"))

    async def test_ownership_is_read_before_usb_is_enabled_and_after_the_open(self):
        import os

        async def body(ctx):
            self.log.append("body")
            return {}

        self.assertEqual(await self.run_stage("call", body, spec="usb:0+sco=0"), 0)
        self.assertEqual(self.log[:3], [("free", False), "open", ("owned", os.getpid(), (0, 1))])
        self.assertEqual(self.log[3], "body")
        self.log.clear()
        await self.run_stage("stage-a", body)  # no +sco: only the ACL interface is claimed
        self.assertEqual(self.log[2], ("owned", os.getpid(), (0,)))

    async def test_a_held_adapter_stops_the_stage_before_usb_is_enabled(self):
        from unittest import mock
        from probe import usbguard

        self.free.stop()
        held = mock.patch.object(stages.preflight, "require_adapter_free",
                                 side_effect=util.ProbeError("another program already holds the adapter exclusively"))
        held.start()
        self.addCleanup(held.stop)

        async def body(ctx):
            self.log.append("body")

        with mock.patch.object(usbguard, "enable_usb", side_effect=AssertionError("USB enabled")) as enable:
            with self.assertRaises(util.ProbeError):
                await self.run_stage("stage-a", body)
        enable.assert_not_called()
        self.assertEqual(self.calls(), [], "nothing opened")

    async def test_not_owning_the_adapter_after_the_open_stops_before_the_body_and_closes(self):
        from unittest import mock

        self.owned.stop()
        lost = mock.patch.object(stages.preflight, "require_owned_after_open",
                                 side_effect=util.ProbeError("this process does not hold the adapter exclusively"))
        lost.start()
        self.addCleanup(lost.stop)

        async def body(ctx):
            self.log.append("body")
            return {}

        self.assertEqual(await self.run_stage("stage-a", body), 1)
        self.assertEqual(self.calls(), ["open", "close", "dog.cancel"])
        self.assertIsNone(util.read_marker(self.state, "stage-a"))

    async def test_stage_a_does_not_touch_scanning(self):
        async def body(ctx):
            return {}

        await self.run_stage("stage-a", body)
        self.assertNotIn("scan_off", self.log)
