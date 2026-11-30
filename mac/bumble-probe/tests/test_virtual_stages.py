"""The pair and call stage bodies, run unchanged on Bumble's virtual controllers (no USB, no radio).

Not covered by design: SCO data (the virtual controller cannot carry it) and everything below the
HCI transport. The call body is run through the HCI-level eSCO setup (request, accept command, link
complete, engine wiring) but no audio flows, so every run ends in a verdict FAIL.
"""
import asyncio
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from probe import boot, stages, util
from probe import hf as hf_mod
from probe import verdict as verdict_mod

boot.ensure_vendor()

from bumble import hci, hfp, rfcomm  # noqa: E402
from bumble.controller import Controller  # noqa: E402
from bumble.core import PhysicalTransport  # noqa: E402
from bumble.device import Connection, Device  # noqa: E402
from bumble.hci import Address  # noqa: E402
from bumble.host import Host  # noqa: E402
from bumble.keys import JsonKeyStore, PairingKeys  # noqa: E402
from bumble.link import LocalLink  # noqa: E402
from bumble.pairing import PairingConfig, PairingDelegate  # noqa: E402
from bumble.transport.common import AsyncPipeSink  # noqa: E402


class UsbLikeSink(AsyncPipeSink):
    sco_packet_data_size = 45

    def sco_transfer_callback(self, transfer):
        pass


class AutoYes(PairingDelegate):
    def __init__(self):
        super().__init__(io_capability=PairingDelegate.DISPLAY_OUTPUT_AND_YES_NO_INPUT)

    async def compare_numbers(self, number, digits):
        return True


class Rig(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name).resolve()
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)

    async def asyncSetUp(self):
        self.addr_a = ":".join(["F1"] * 6)
        self.addr_b = ":".join(["F2"] * 6)
        link = LocalLink()
        self.ctrl_a = Controller("A", link=link, public_address=self.addr_a)
        self.ctrl_b = Controller("B", link=link, public_address=self.addr_b)
        self.phone = Device(address=Address(self.addr_b), host=Host(self.ctrl_b, AsyncPipeSink(self.ctrl_b)))
        self.phone.classic_enabled = True
        self.phone.pairing_config_factory = lambda c: PairingConfig(sc=True, mitm=True, bonding=True, delegate=AutoYes())
        ctx = stages.Ctx()
        ctx.stage, ctx.state, ctx.cp = "pair", self.state, lambda t: None
        ctx.rec, ctx.stop = stages.Recorder(), asyncio.Event()
        ctx.fw_log = util.LogCapture("bumble.drivers.rtk")
        ctx.hfp_log = util.LogCapture("bumble.hfp")
        ctx.usb_log = util.LogCapture("bumble.transport.usb")
        ctx.transport = types.SimpleNamespace(source=self.ctrl_a, sink=UsbLikeSink(self.ctrl_a))
        ctx.args = types.SimpleNamespace(codec="msbc", wait=5.0, max_call=1.0)
        self.ctx = ctx

    async def bond_to_phone(self):
        # Same naming Bumble itself uses: namespace and entry names are str(Address), which ends in /P.
        store = JsonKeyStore(f"{self.addr_a}/P", str(self.state / "keys.json"))
        await store.update(f"{self.addr_b}/P", PairingKeys(link_key=PairingKeys.Key(value=bytes(16), authenticated=True), link_key_type=5))


class PairStageTests(Rig):
    async def test_pair_with_typed_yes_stores_one_private_bond(self):
        with mock.patch("builtins.input", return_value="yes"), mock.patch.object(stages, "PAIR_WINDOW_SECONDS", 20), \
                mock.patch.object(stages, "check_controller", return_value={}):
            task = asyncio.ensure_future(stages.body_pair(self.ctx))
            await asyncio.sleep(0.5)
            await self.phone.power_on()
            conn = await self.phone.connect(self.addr_a, transport=PhysicalTransport.BR_EDR)
            await conn.authenticate()
            result = await asyncio.wait_for(task, 20)
        self.assertEqual(result["key_store_mode"], "0o600")
        self.assertEqual(util.file_mode(self.state / "keys.json"), 0o600)
        bonds = await JsonKeyStore(None, str(self.state / "keys.json")).get_all()  # default namespace: the one present
        self.assertEqual(len(bonds), 1)
        self.assertTrue(bonds[0][1].link_key.authenticated)

    async def test_a_failed_switch_off_is_a_failure_not_a_pass(self):
        real = Device.set_discoverable
        armed = []

        async def stuck_on(device, discoverable=True):
            if discoverable and device is not self.phone:
                armed.append(True)  # the stage switched it on; from now on, switching off fails
            if not discoverable and armed:
                raise RuntimeError("controller did not answer")
            return await real(device, discoverable)

        with mock.patch("builtins.input", return_value="yes"), mock.patch.object(stages, "PAIR_WINDOW_SECONDS", 20), \
                mock.patch.object(stages, "check_controller", return_value={}), \
                mock.patch.object(Device, "set_discoverable", stuck_on):
            task = asyncio.ensure_future(stages.body_pair(self.ctx))
            await asyncio.sleep(0.5)
            await self.phone.power_on()
            conn = await self.phone.connect(self.addr_a, transport=PhysicalTransport.BR_EDR)
            await conn.authenticate()
            with self.assertRaises(util.ProbeError) as raised:
                await asyncio.wait_for(task, 20)
        self.assertIn("could not switch discoverable", str(raised.exception))

    async def test_pair_refuses_when_the_operator_does_not_type_yes(self):
        with mock.patch("builtins.input", return_value="n"), mock.patch.object(stages, "PAIR_WINDOW_SECONDS", 10), \
                mock.patch.object(stages, "check_controller", return_value={}):
            task = asyncio.ensure_future(stages.body_pair(self.ctx))
            await asyncio.sleep(0.5)
            await self.phone.power_on()
            conn = await self.phone.connect(self.addr_a, transport=PhysicalTransport.BR_EDR)
            try:
                await conn.authenticate()
            except Exception:
                pass
            with self.assertRaises(Exception):
                await asyncio.wait_for(task, 15)
        self.assertFalse((self.state / "keys.json").exists())


class CallStageTests(Rig):
    async def drive_call(self, *, esco=None, incoming=False, links=1):
        """Run body_call against a Bumble audio gateway on the other virtual controller.

        esco: None, or a codec ("msbc"/"cvsd"): after the answer the gateway sets up an eSCO link, which the
        virtual controller completes at HCI level (it cannot carry audio, and reports air mode 0).
        incoming: the phone connects to the Mac instead of the Mac connecting to the phone.
        """
        await self.bond_to_phone()
        await self.phone.power_on()
        seen = {"volume": [], "answer": 0, "hang_up": 0, "sco": []}

        ag_cfg = hfp.AgConfiguration(
            supported_ag_features=[hfp.AgFeature.CODEC_NEGOTIATION],
            supported_ag_indicators=[hfp.AgIndicatorState.service(), hfp.AgIndicatorState.call(),
                                     hfp.AgIndicatorState.callsetup(), hfp.AgIndicatorState.callheld()],
            supported_hf_indicators=[], supported_ag_call_hold_operations=[],
            supported_audio_codecs=[hfp.AudioCodec.CVSD, hfp.AudioCodec.MSBC])
        self.phone.on("sco_connection", lambda link: seen["sco"].append(link))

        def on_dlc(dlc):
            ag = hfp.AgProtocol(dlc, ag_cfg)
            ag.on(ag.EVENT_SPEAKER_VOLUME, seen["volume"].append)

            def answered():
                seen["answer"] += 1
                ag.update_ag_indicator(hfp.AgIndicator.CALL, 1)
                ag.update_ag_indicator(hfp.AgIndicator.CALL_SETUP, 0)
                if esco:
                    asyncio.ensure_future(open_esco(ag))

            async def open_esco(ag):
                codec = hfp.AudioCodec.MSBC if esco == "msbc" else hfp.AudioCodec.CVSD
                if esco == "msbc":
                    await ag.negotiate_codec(codec)  # +BCS:2, then the HF answers AT+BCS=2
                params = hfp.ESCO_PARAMETERS[hfp.DefaultCodecParameters.ESCO_MSBC_T2 if esco == "msbc"
                                             else hfp.DefaultCodecParameters.ESCO_CVSD_S4]
                connection = next(iter(self.phone.connections.values()))
                for _ in range(links):  # more than one: a phone that keeps cycling the audio link
                    await self.phone.send_command(hci.HCI_Enhanced_Setup_Synchronous_Connection_Command(
                        connection_handle=connection.handle, **params.asdict()))
                    await asyncio.sleep(0.2)

            ag.on(ag.EVENT_ANSWER, answered)
            ag.on(ag.EVENT_HANG_UP, lambda: (seen.__setitem__("hang_up", seen["hang_up"] + 1),
                                             ag.update_ag_indicator(hfp.AgIndicator.CALL, 0)))

            async def ring():
                await asyncio.sleep(1.0)
                ag.update_ag_indicator(hfp.AgIndicator.CALL_SETUP, 1)
                ag.send_ring()
                await asyncio.sleep(0.2)
                ag.send_ring()

            asyncio.ensure_future(ring())

        channel = rfcomm.Server(self.phone).listen(on_dlc)
        self.phone.sdp_service_records = {0x00010001: hfp.make_ag_sdp_records(0x00010001, channel, ag_cfg)}
        if incoming:
            real_connect = Device.connect
            phone = self.phone

            async def connect(device, *a, **k):
                if device is phone:
                    return await real_connect(device, *a, **k)
                await asyncio.sleep(3600)  # the Mac never initiates in this variant

            patches = [mock.patch.object(Device, "connect", connect)]
            joiner = asyncio.ensure_future(self._connect_in_later())
        else:
            patches = []
            joiner = asyncio.ensure_future(self.phone.accept(self.addr_a, timeout=30))
        self.ctx.stage = "call"
        calls = {"accept": [], "tried": []}

        def spy(connection, params, transparent, **kw):
            name = real_accept_sco(connection, params, transparent, **kw)
            calls["tried"].append((kw.get("force_legacy", False), name))
            if name is not None:  # only commands that were really sent count as accepts
                calls["accept"].append((params, transparent, kw.get("force_legacy", False)))
            return name

        real_accept_sco = hf_mod.accept_sco
        # The virtual controller has no link-key authentication: it always runs a fresh pairing, which
        # this program refuses on purpose (see test_call_refuses_to_pair_again). A real controller
        # authenticates with the stored key, so secure_link is stubbed here (and tested on its own).
        self.ctx.args = types.SimpleNamespace(codec="msbc", wait=5.0, max_call=1.5)
        real_supports = Host.supports_command
        accept_ops = (hci.HCI_ENHANCED_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND,)
        # The virtual controller handles only the enhanced accept command (the legacy one gets no answer at
        # all) and lists neither as supported. So here the legacy-first attempt finds no legacy command and
        # the stage falls back to the enhanced one.
        supports = lambda host, op: op in accept_ops or real_supports(host, op)
        with mock.patch("builtins.input", side_effect=lambda *_: "x"), \
                mock.patch.object(stages, "secure_link", mock.AsyncMock()), \
                mock.patch.object(stages, "DLC_WAIT_SECONDS", 0.5), \
                mock.patch.object(stages, "check_controller", return_value={}), \
                mock.patch.object(Host, "supports_command", supports), \
                mock.patch.object(hf_mod, "accept_sco", spy):
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            raised = None
            try:
                result = await asyncio.wait_for(stages.body_call(self.ctx), 40)
            except util.ProbeError as error:
                raised = error
                result = None
        joiner.cancel()
        return raised, result, seen, calls

    async def _connect_in_later(self):
        await asyncio.sleep(0.5)
        return await self.phone.connect(self.addr_a, transport=PhysicalTransport.BR_EDR)

    async def test_call_body_reaches_the_call_and_fails_cleanly_without_sco(self):
        """Connect (both directions raced), SLC, VGS, two rings, answer, hang up.

        No SCO link is set up here, so the verdict is FAIL at esco_link_up, the expected, honest outcome.
        """
        raised, _result, seen, _calls = await self.drive_call()
        self.assertIn("esco_link_up", str(raised))
        self.assertEqual(seen["volume"], [15])
        self.assertEqual((seen["answer"], seen["hang_up"]), (1, 1))
        result = (self.state / "call-result.json").read_text()
        self.assertIn('"verdict": "FAIL"', result)
        self.assertEqual(util.file_mode(self.state / "call-result.json"), 0o600)

    async def test_the_phone_connecting_in_is_handled_like_the_mac_connecting_out(self):
        raised, _result, seen, _calls = await self.drive_call(incoming=True)
        self.assertIn("esco_link_up", str(raised))
        self.assertEqual((seen["volume"], seen["answer"], seen["hang_up"]), ([15], 1, 1))

    async def _esco_variant(self, codec, links=1):
        raised, _result, seen, calls = await self.drive_call(esco=codec, links=links)
        self.assertEqual((seen["answer"], seen["hang_up"]), (1, 1))
        record = json.loads((self.state / "call-result.json").read_text())
        return raised, record, calls

    async def test_msbc_request_is_accepted_with_transparent_parameters_and_wires_the_engine(self):
        """Not covered by hardware: this proves the sco_request -> accept -> sco_connection wiring on a real Device
        (signatures, codec choice, engine hookup). No audio flows: the virtual controller drops SCO data."""
        raised, record, calls = await self._esco_variant("msbc")
        self.assertTrue(calls["accept"], "accept_sco was never called")
        params, transparent, _legacy = calls["accept"][0]
        # Legacy is tried first (what Linux sends); with no legacy command the enhanced one is sent.
        self.assertEqual(calls["tried"][:2], [(True, None), (False, "enhanced")])
        self.assertTrue(transparent)
        self.assertIs(params, hf_mod.ESCO_MSBC_TRANSPARENT)
        self.assertEqual(record["codec"], "msbc")
        self.assertEqual(record["link_type"], "ESCO")
        self.assertTrue(record["checks"]["esco_link_up"])
        self.assertEqual(record["sco_link_ups"], 1)
        # The virtual controller reports air mode 0, which is not transparent: the cross-check must say so.
        self.assertFalse(record["checks"]["sco_link_sane"])
        self.assertIsNotNone(raised)

    async def test_cvsd_request_is_accepted_with_the_cvsd_set(self):
        raised, record, calls = await self._esco_variant("cvsd")
        params, transparent, _legacy = calls["accept"][0]
        self.assertFalse(transparent)
        self.assertEqual(record["codec"], "cvsd")
        self.assertTrue(record["checks"]["esco_link_up"])

    async def test_a_phone_that_cycles_the_audio_link_is_cut_off_before_the_third_accept(self):
        raised, record, calls = await self._esco_variant("cvsd", links=3)
        self.assertEqual(len(calls["accept"]), verdict_mod.MAX_SCO_LINK_UPS)  # the third request got no accept
        self.assertEqual(record["sco_link_ups"], verdict_mod.MAX_SCO_LINK_UPS)
        self.assertFalse(record["checks"]["sco_link_sane"])
        self.assertTrue(self.ctx.stop.is_set())  # the call was ended, not allowed to carry on

    async def test_a_decode_failure_still_evaluates_and_writes_the_result(self):
        from probe import audio as audio_mod

        with mock.patch.object(audio_mod.AudioEngine, "inbound_pcm", side_effect=RuntimeError("ffmpeg exited 1")):
            raised, record, _calls = await self._esco_variant("cvsd")
        self.assertIsNotNone(raised)  # FAIL, but through the verdict, not through a crash
        self.assertEqual(record["verdict"], "FAIL")
        self.assertFalse(record["checks"]["inbound_signal"])

    async def test_operator_questions_run_after_the_transport_is_closed_and_are_recorded(self):
        await self._esco_variant("cvsd")
        after_close = getattr(self.ctx, "after_close", None)
        self.assertIsNotNone(after_close)
        answers = iter(["yes", "no"])
        with mock.patch("builtins.input", side_effect=lambda *_: next(answers)), \
                mock.patch.object(stages.sys, "stdin", types.SimpleNamespace(isatty=lambda: True)):
            await after_close()
        record = json.loads((self.state / "call-result.json").read_text())
        self.assertEqual((record["operator_heard_beep"], record["operator_heard_own_voice"]), (True, False))

    async def test_call_refuses_to_pair_again(self):
        await self.bond_to_phone()
        await self.phone.power_on()
        accept = asyncio.ensure_future(self.phone.accept(self.addr_a, timeout=30))
        self.ctx.stage = "call"
        with mock.patch.object(stages, "check_controller", return_value={}):
            with self.assertRaises(util.ProbeError) as raised:
                await asyncio.wait_for(stages.body_call(self.ctx), 40)
        self.assertIn("could not authenticate and encrypt", str(raised.exception))
        self.assertIn("AUTHENTICATION_FAILURE", str(raised.exception.__cause__))  # the refusing delegate said no
        accept.cancel()


if __name__ == "__main__":
    unittest.main()
