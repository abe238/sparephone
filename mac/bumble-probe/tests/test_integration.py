"""In-process integration: a Bumble hands-free audio gateway talks to this program's hands-free code.

Runs on Bumble's virtual controller and local link. The virtual controller CANNOT carry SCO data
(controller.py drops HCI_SynchronousDataPacket and the Synchronous_Connection_Complete event is
hard-coded to zero lengths), so SCO setup, mSBC framing over a real link and the USB path are NOT
exercised here and are not faked. What is exercised: the service level connection with codec
negotiation, AT+VGS=15 reaching the gateway, two RINGs, the automatic ATA after the second RING,
call indicators, AT+CHUP at the end, the AT allowlist on live traffic, and a dial attempt that
never reaches the wire.
"""
import asyncio
import unittest

from probe import boot

boot.ensure_vendor()

from bumble import hfp, rfcomm  # noqa: E402
from bumble.testing.test_utils import TwoDevices  # noqa: E402

from probe import hf  # noqa: E402


def ag_configuration(codecs):
    return hfp.AgConfiguration(
        supported_ag_features=[hfp.AgFeature.CODEC_NEGOTIATION, hfp.AgFeature.IN_BAND_RING_TONE_CAPABILITY,
                               hfp.AgFeature.ESCO_S4_SETTINGS_SUPPORTED],
        supported_ag_indicators=[hfp.AgIndicatorState.service(), hfp.AgIndicatorState.call(),
                                 hfp.AgIndicatorState.callsetup(), hfp.AgIndicatorState.callheld(),
                                 hfp.AgIndicatorState.signal(), hfp.AgIndicatorState.roam(),
                                 hfp.AgIndicatorState.battchg()],
        supported_hf_indicators=[],
        supported_ag_call_hold_operations=[],
        supported_audio_codecs=codecs,
    )


class FullCallFlowTests(unittest.IsolatedAsyncioTestCase):
    async def make(self, codec="msbc"):
        devices = TwoDevices()
        await devices.setup_connection()
        waiting = asyncio.get_running_loop().create_future()
        channel = rfcomm.Server(devices.devices[0]).listen(waiting.set_result)
        mux = await rfcomm.Client(devices.connections[1]).start()
        client_dlc = await mux.open_dlc(channel)
        server_dlc = await waiting
        hf_cfg = hf.hf_configuration(codec)
        h = hf.HardenedHf(client_dlc, hf_cfg)
        ag = hfp.AgProtocol(server_dlc, ag_configuration([hfp.AudioCodec.CVSD, hfp.AudioCodec.MSBC]))
        seen = {"volume": [], "answer": 0, "hang_up": 0, "codec": []}
        ag.on(ag.EVENT_SPEAKER_VOLUME, seen["volume"].append)
        ag.on(ag.EVENT_ANSWER, lambda: (seen.__setitem__("answer", seen["answer"] + 1),
                                        ag.update_ag_indicator(hfp.AgIndicator.CALL, 1),
                                        ag.update_ag_indicator(hfp.AgIndicator.CALL_SETUP, 0)))
        ag.on(ag.EVENT_HANG_UP, lambda: (seen.__setitem__("hang_up", seen["hang_up"] + 1),
                                         ag.update_ag_indicator(hfp.AgIndicator.CALL, 0)))
        return h, ag, seen

    async def test_slc_volume_ring_ring_answer_hangup(self):
        h, ag, seen = await self.make("msbc")
        await h.initiate_slc()
        self.assertIsNone(h.failure)
        task = asyncio.ensure_future(h.run())
        session = hf.CallSession(h, task, wait_incoming=10, max_call=0.5)
        run = asyncio.ensure_future(session.run())

        await asyncio.sleep(0.2)
        self.assertEqual(seen["volume"], [15])  # AT+VGS=15 seen by the gateway after the SLC
        ag.update_ag_indicator(hfp.AgIndicator.CALL_SETUP, 1)
        ag.send_ring()
        await asyncio.sleep(0.1)
        self.assertEqual(seen["answer"], 0)  # not answered after the first ring
        ag.send_ring()
        outcome = await asyncio.wait_for(run, 10)

        self.assertIsNone(outcome.failure, outcome)
        self.assertEqual(outcome.rings, 2)
        self.assertEqual(seen["answer"], 1)
        self.assertTrue(outcome.vgs_ok and outcome.answered and outcome.active and outcome.hung_up)
        self.assertEqual(seen["hang_up"], 1)
        self.assertGreaterEqual(outcome.call_seconds, 0.4)
        self.assertFalse(task.done())  # the protocol loop stayed alive for the whole call
        self.assertIsNone(h.failure)
        calls = [s for s in h.ag_indicators if s.indicator == hfp.AgIndicator.CALL]
        self.assertEqual(calls[0].current_status, 0)
        task.cancel()

    async def test_codec_negotiation_is_offered_and_cvsd_only_drops_it(self):
        h, ag, _ = await self.make("msbc")
        await h.initiate_slc()
        self.assertTrue(h.supports_hf_feature(hfp.HfFeature.CODEC_NEGOTIATION))
        self.assertEqual({c for c in h.supported_audio_codecs}, {hfp.AudioCodec.MSBC, hfp.AudioCodec.CVSD})
        h2, _, _ = await self.make("cvsd")
        await h2.initiate_slc()
        self.assertFalse(h2.supports_hf_feature(hfp.HfFeature.CODEC_NEGOTIATION))

    async def test_gateway_chooses_msbc_and_hf_confirms_it(self):
        h, ag, _ = await self.make("msbc")
        await h.initiate_slc()
        task = asyncio.ensure_future(h.run())
        got = []
        h.on(h.EVENT_CODEC_NEGOTIATION, got.append)
        ag.send_response("+BCS: 2")
        await asyncio.sleep(0.2)
        self.assertEqual(got, [hfp.AudioCodec.MSBC])
        self.assertEqual(h.active_codec, hfp.AudioCodec.MSBC)
        task.cancel()

    async def test_no_call_means_a_failed_outcome_not_a_hang(self):
        h, ag, seen = await self.make("msbc")
        await h.initiate_slc()
        task = asyncio.ensure_future(h.run())
        out = await asyncio.wait_for(hf.CallSession(h, task, wait_incoming=0.5, max_call=1).run(), 5)
        self.assertEqual(out.failure, "no incoming call within the wait window")
        self.assertEqual((seen["answer"], seen["hang_up"]), (0, 0))
        task.cancel()

    async def test_existing_call_on_the_phone_is_not_taken_over(self):
        h, ag, seen = await self.make("msbc")
        await h.initiate_slc()
        task = asyncio.ensure_future(h.run())
        for s in h.ag_indicators:
            if s.indicator == hfp.AgIndicator.CALL:
                s.current_status = 1
        out = await asyncio.wait_for(hf.CallSession(h, task, wait_incoming=0.5, max_call=1).run(), 5)
        self.assertIn("already in progress", out.failure)
        self.assertEqual(seen["volume"], [])
        task.cancel()

    async def test_a_hostile_gateway_cannot_make_the_hf_build_a_huge_indicator_list(self):
        h, ag, _ = await self.make("msbc")
        # Replace the gateway's +CIND answer with a range bomb; the guard must trip instead of expanding it.
        original = ag.send_response

        def hostile(text):
            if text.startswith("+CIND:") and "(" in text:
                text = '+CIND: ("call",(0-2000000000))'
            original(text)

        ag.send_response = hostile
        with self.assertRaises(Exception):
            await asyncio.wait_for(h.initiate_slc(), 5)
        self.assertIn("+CIND range", h.failure)

    async def test_dial_cannot_reach_the_wire_during_a_live_session(self):
        h, ag, _ = await self.make("msbc")
        await h.initiate_slc()
        dialed = []
        ag.on(ag.EVENT_DIAL, dialed.append)
        for cmd in ("ATD" + "1" * 3 + ";", "AT+BLDN", "AT+BVRA=1", "AT+CHLD=1"):
            with self.assertRaises(hf.DisallowedAtCommand):
                await h.execute_command(cmd)
        await asyncio.sleep(0.1)
        self.assertEqual(dialed, [])


if __name__ == "__main__":
    unittest.main()
