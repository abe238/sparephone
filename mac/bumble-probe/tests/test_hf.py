import asyncio
import types
import unittest

from probe import boot

boot.ensure_vendor()

from bumble import hci, hfp  # noqa: E402

from probe import hf  # noqa: E402


class FakeChannel:
    EVENT_CLOSE = "close"

    def on(self, *_a, **_k):
        pass


class FakeDlc:
    def __init__(self):
        self.written = []
        self.sink = None
        self.disconnected = False
        self.multiplexer = types.SimpleNamespace(l2cap_channel=FakeChannel())

    def write(self, text):
        self.written.append(text)

    async def disconnect(self):
        self.disconnected = True


def make_hf():
    dlc = FakeDlc()
    return hf.HardenedHf(dlc, hf.hf_configuration("msbc")), dlc


class AllowlistTests(unittest.IsolatedAsyncioTestCase):
    def test_allowed_commands(self):
        for cmd in ("AT+VGS=15", "AT+VGS=0", "ATA", "AT+CHUP", "AT+BRSF=438", "AT+BAC=2,1", "AT+BAC=1",
                    "AT+CIND=?", "AT+CIND?", "AT+CMER=3,,,1", "AT+BCS=2"):
            self.assertEqual(hf.check_at(cmd), cmd)

    def test_dial_and_everything_else_is_rejected(self):
        dial = "ATD" + "1" * 3 + ";"
        for cmd in (dial, "ATD>1;", "ATDL", "AT+BLDN", "AT+BVRA=1", "AT+CHLD=1", "AT+CHLD=?", "AT+CLCC",
                    "AT+CLIP=1", "AT+VGS=16", "AT+VGS=-1", "atd", "ATA\rATD", "AT+CHUP;" + dial, "ATA\n",
                    "AT+BIND=1", "AT+BCC", "", None, b"ATA"):
            with self.assertRaises(hf.DisallowedAtCommand, msg=repr(cmd)):
                hf.check_at(cmd)

    async def test_execute_command_never_writes_a_rejected_command(self):
        h, dlc = make_hf()
        for cmd in ("ATD" + "1" * 3 + ";", "AT+BLDN", "AT+BVRA=1", "AT+CHLD=2"):
            with self.assertRaises(hf.DisallowedAtCommand):
                await h.execute_command(cmd)
        self.assertEqual(dlc.written, [])

    def test_no_method_of_the_hf_class_dials(self):
        # Text reaches the channel only through execute_command (checked above); no helper builds a dial string.
        names = [n.lower() for n in dir(hf.HardenedHf)]
        self.assertFalse([n for n in names if "dial" in n or "bldn" in n])


class ReaderCapTests(unittest.IsolatedAsyncioTestCase):
    async def test_cind_range_bomb_is_refused_without_expansion(self):
        h, _ = make_hf()
        h._read_at(b'\r\n+CIND: ("call",(0-2000000000))\r\n\r\nOK\r\n')
        self.assertIn("+CIND range", h.failure)
        self.assertTrue(h.unsolicited_queue.get_nowait() is None)

    async def test_normal_cind_passes_through(self):
        h, _ = make_hf()
        h.pending_command = "AT+CIND=?"
        h._read_at(b'\r\n+CIND: ("service",(0,1)),("callsetup",(0-3)),("battchg",(0-5))\r\n\r\nOK\r\n')
        self.assertIsNone(h.failure)
        self.assertEqual(h.response_queue.qsize(), 2)

    async def test_cind_range_split_across_packets_is_still_caught(self):
        h, _ = make_hf()
        h._read_at(b'\r\n+CIND: ("call",(0-1')
        self.assertIsNone(h.failure)
        h._read_at(b"5000)")
        self.assertIsNotNone(h.failure)

    async def test_buffer_cap_without_line_end(self):
        h, dlc = make_hf()
        h._read_at(b"A" * (hf.MAX_AT_BUFFER - 10))
        self.assertIsNone(h.failure)
        h._read_at(b"A" * 20)
        self.assertIn("buffer cap", h.failure)
        self.assertEqual(len(h.read_buffer), 0)
        await asyncio.sleep(0.01)
        self.assertTrue(dlc.disconnected)

    async def test_one_bad_line_does_not_wedge_the_reader(self):
        h, _ = make_hf()
        h._read_at(b"\r\n+CIND: (\r\n")  # unparseable
        self.assertIsNotNone(h.failure)
        self.assertEqual(len(h.read_buffer), 0)  # consumed, not left at the head

    async def test_non_utf8_line_is_a_failure_not_a_crash(self):
        h, _ = make_hf()
        h._read_at(b"\r\n\xff\xfe\xfd\r\n")
        self.assertIsNotNone(h.failure)

    async def test_ring_is_routed_as_unsolicited(self):
        h, _ = make_hf()
        h._read_at(b"\r\nRING\r\n")
        self.assertEqual(h.unsolicited_queue.qsize(), 1)


class ParsedCindTests(unittest.IsolatedAsyncioTestCase):
    """The raw-bytes pre-check cannot see what Bumble's tokenizer and int() make of a line."""

    BOMBS = (
        b'+CIND: ("call",(0-2_000_000_000))',  # int() accepts underscores
        b'+CIND: ("call",(0-2 000 000 000))',  # the tokenizer strips the spaces, the raw regex stops at the first
        b'IND: ("call",(0-2000000000))',  # substring routing delivered this as the AT+CIND=? answer
        b': ("call",(0-2000000000))',  # so did the empty code
    )

    async def test_each_bypass_is_refused_and_nothing_reaches_the_queue(self):
        for line in self.BOMBS:
            h, _ = make_hf()
            h.pending_command = "AT+CIND=?"
            h._read_at(b"\r\n" + line + b"\r\n")
            self.assertEqual(h.response_queue.qsize(), 0, line)
            if line.startswith(b"+CIND"):
                self.assertIn("+CIND range", h.failure or "", line)
            else:
                # Wrong code: not an answer to the command at all, so it is routed as unsolicited.
                self.assertEqual(h.unsolicited_queue.qsize(), 1, line)

    async def test_the_bomb_never_reaches_initiate_slc_expansion(self):
        h, _ = make_hf()
        h.pending_command = "AT+CIND=?"
        h._read_at(b'\r\n+CIND: ("call",(0-2_000_000_000))\r\n\r\nOK\r\n')
        self.assertIsNotNone(h.failure)
        self.assertEqual(h.response_queue.qsize(), 0)

    def test_cind_response_ok_shapes(self):
        parse = lambda raw: hfp.AtResponse.parse_from(bytearray(raw))
        self.assertTrue(hf.cind_response_ok(parse(b'+CIND: ("service",(0,1)),("callsetup",(0-3)),("battchg",(0-5))')))
        self.assertTrue(hf.cind_response_ok(parse(b'+CIND: ("i0",(0,1))')))
        for raw in (b'+CIND: ("x",(0-17))', b'+CIND: ("x",(1-0-2))', b'+CIND: ("x",(a))', b'+CIND: ("x",(0,,1))',
                    b'+CIND: ("x",(-1))', b'+CIND: ("x",(12345))'):
            self.assertFalse(hf.cind_response_ok(parse(raw)), raw)
        many = b"+CIND: " + b",".join(b'("i%d",(0,1))' % i for i in range(hf.MAX_INDICATORS + 1))
        self.assertFalse(hf.cind_response_ok(parse(many)))


class RoutingAndFloodTests(unittest.IsolatedAsyncioTestCase):
    async def test_routing_is_by_exact_code_not_substring(self):
        h, _ = make_hf()
        h.pending_command = "ATA"
        for line in (b"A", b"AT", b"", b"TA"):  # all are substrings of the pending command
            h._read_at(b"\r\n" + line + b"\r\n")
        self.assertEqual(h.response_queue.qsize(), 0)
        self.assertEqual(h.unsolicited_queue.qsize(), 4)
        h._read_at(b"\r\nOK\r\n")
        self.assertEqual(h.response_queue.qsize(), 1)

    async def test_a_response_flood_for_one_command_trips_the_guard(self):
        h, _ = make_hf()
        h.pending_command = "AT+CIND?"
        for _ in range(hf.MAX_ROUTED + 5):
            h._read_at(b"\r\n+CIND: 1,0\r\n")
        self.assertIn("too many response lines", h.failure)

    async def test_an_unsolicited_flood_trips_the_guard(self):
        h, _ = make_hf()
        for _ in range(hf.MAX_QUEUED + 5):
            h._read_at(b"\r\n+BCS: 1\r\n")
        self.assertIn("unsolicited queue", h.failure)

    async def test_execute_command_has_an_overall_deadline(self):
        h, _ = make_hf()

        async def feed():
            # Lines that count as answers keep arriving inside the per-line timeout but no OK ever does.
            for _ in range(30):
                h._read_at(b"\r\n+CIND: 1,0\r\n")
                await asyncio.sleep(0.02)

        started = asyncio.get_running_loop().time()
        feeder = asyncio.ensure_future(feed())
        with self.assertRaises((asyncio.TimeoutError, TimeoutError, hfp.HfpProtocolError)):
            await h.execute_command("AT+CIND?", timeout=0.1)
        feeder.cancel()
        self.assertLess(asyncio.get_running_loop().time() - started, 0.1 * hf.COMMAND_TOTAL_FACTOR + 0.5)

    async def test_the_codec_the_ag_selected_is_known_before_the_bcs_answer_completes(self):
        h, _ = make_hf()
        self.assertEqual(h.negotiated_codec, hfp.AudioCodec.CVSD)
        h._read_at(b"\r\n+BCS: 2\r\n")
        self.assertEqual(h.active_codec, hfp.AudioCodec.CVSD)  # Bumble sets it only after the OK is consumed
        self.assertEqual(h.negotiated_codec, hfp.AudioCodec.MSBC)
        h2, _ = make_hf()
        h2._read_at(b"\r\n+BCS: 9\r\n")  # not a codec we know
        self.assertEqual(h2.negotiated_codec, hfp.AudioCodec.CVSD)

    async def test_guard_trip_hangs_up_a_live_call_before_dropping_the_link(self):
        h, dlc = make_hf()
        h.hangup_on_fail = True
        h._read_at(b"A" * (hf.MAX_AT_BUFFER + 1))
        self.assertEqual(dlc.written, ["AT+CHUP\r"])
        h._fail("again")
        self.assertEqual(dlc.written, ["AT+CHUP\r"])  # once
        await asyncio.sleep(0.7)
        self.assertTrue(dlc.disconnected)

    async def test_guard_trip_without_a_call_sends_nothing(self):
        h, dlc = make_hf()
        h._read_at(b"A" * (hf.MAX_AT_BUFFER + 1))
        self.assertEqual(dlc.written, [])


class CallSessionHangUpTests(unittest.IsolatedAsyncioTestCase):
    def session(self, h, task, **kw):
        s = hf.CallSession(h, task, wait_incoming=1, max_call=0.2, **kw)
        s.out.ata_sent = True
        s.call_active = True
        return s

    async def test_hang_up_is_written_even_when_the_guard_tripped(self):
        h, dlc = make_hf()
        h.hangup_on_fail = False  # the guard did not send it
        h.failure = "something"
        task = asyncio.ensure_future(asyncio.sleep(5))
        s = self.session(h, task)
        await s._hang_up()
        task.cancel()
        self.assertEqual(dlc.written, ["AT+CHUP\r"])
        self.assertTrue(s.out.hung_up)

    async def test_hang_up_is_attempted_when_the_run_loop_has_died(self):
        h, dlc = make_hf()
        dead = asyncio.ensure_future(asyncio.sleep(0))
        await dead
        s = self.session(h, dead)
        sent = []

        async def fake_execute(cmd, timeout=1.0, response_type=None):
            sent.append(cmd)

        h.execute_command = fake_execute
        await s._hang_up()
        self.assertEqual(sent, ["AT+CHUP"])

    async def test_a_hang_up_already_sent_by_the_guard_is_not_repeated(self):
        h, dlc = make_hf()
        h.chup_sent = True
        task = asyncio.ensure_future(asyncio.sleep(5))
        s = self.session(h, task)
        await s._hang_up()
        task.cancel()
        self.assertEqual(dlc.written, [])
        self.assertTrue(s.out.hung_up)

    async def test_rings_do_not_carry_over_from_an_unanswered_call(self):
        h, _ = make_hf()
        task = asyncio.ensure_future(asyncio.sleep(5))
        s = hf.CallSession(h, task)
        ind = lambda which, value: types.SimpleNamespace(indicator=which, current_status=value)
        s._on_ring()
        s._on_indicator(ind(hfp.AgIndicator.CALL_SETUP, 1))
        self.assertEqual(s.rings, 1)
        s._on_indicator(ind(hfp.AgIndicator.CALL_SETUP, 0))  # caller hung up unanswered
        self.assertEqual(s.rings, 0)
        s._on_ring()
        self.assertEqual(s.rings, 1)  # the next call is not answered at its first ring
        task.cancel()


class ConfigTests(unittest.TestCase):
    def test_features_do_not_invite_commands_off_the_list(self):
        for codec in ("msbc", "cvsd"):
            cfg = hf.hf_configuration(codec)
            feats = set(cfg.supported_hf_features)
            for banned in (hfp.HfFeature.THREE_WAY_CALLING, hfp.HfFeature.ENHANCED_CALL_CONTROL,
                           hfp.HfFeature.VOICE_RECOGNITION_ACTIVATION, hfp.HfFeature.HF_INDICATORS):
                self.assertNotIn(banned, feats)
        self.assertIn(hfp.HfFeature.CODEC_NEGOTIATION, hf.hf_configuration("msbc").supported_hf_features)
        self.assertNotIn(hfp.HfFeature.CODEC_NEGOTIATION, hf.hf_configuration("cvsd").supported_hf_features)
        self.assertEqual(list(hf.hf_configuration("cvsd").supported_audio_codecs), [hfp.AudioCodec.CVSD])


class EscoTests(unittest.IsolatedAsyncioTestCase):
    def test_transparent_set_differs_from_t2_only_in_the_documented_fields(self):
        t2 = hfp.ESCO_PARAMETERS[hfp.DefaultCodecParameters.ESCO_MSBC_T2].asdict()
        ours = hf.ESCO_MSBC_TRANSPARENT.asdict()
        changed = {k for k in t2 if t2[k] != ours[k]}
        self.assertEqual(changed, set(hf.CHANGED_ESCO_FIELDS))
        self.assertEqual(hf.ESCO_MSBC_TRANSPARENT.transmit_coding_format.codec_id, hci.CodecID.TRANSPARENT)

    def test_host_side_bandwidth_matches_the_air_rate(self):
        self.assertEqual(hf.ESCO_MSBC_TRANSPARENT.input_bandwidth, 8000)
        self.assertEqual(hf.ESCO_MSBC_TRANSPARENT.output_bandwidth, 8000)
        self.assertEqual(hf.ESCO_MSBC_TRANSPARENT.transmit_bandwidth, 8000)
        self.assertIn("input_bandwidth", hf.CHANGED_ESCO_FIELDS)

    def test_pick_esco(self):
        link = hci.HCI_Connection_Complete_Event.LinkType
        params, transparent = hf.pick_esco(link.ESCO, hfp.AudioCodec.MSBC)
        self.assertTrue(transparent)
        self.assertIs(params, hf.ESCO_MSBC_TRANSPARENT)
        params, transparent = hf.pick_esco(link.ESCO, hfp.AudioCodec.CVSD)
        self.assertFalse(transparent)
        params, transparent = hf.pick_esco(link.SCO, hfp.AudioCodec.MSBC)
        self.assertFalse(transparent)  # a plain SCO link is CVSD whatever was negotiated

    def _connection(self, enhanced, error=None):
        sent = []

        async def send_async_command(cmd):
            sent.append(cmd)
            if error is not None:
                raise error
            return cmd

        host = types.SimpleNamespace(
            supports_command=lambda op: (op == hci.HCI_ENHANCED_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND) == enhanced
            or (not enhanced and op == hci.HCI_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND)
        )
        device = types.SimpleNamespace(host=host, send_async_command=send_async_command)
        conn = types.SimpleNamespace(device=device, peer_address=hci.Address.ANY, cancel_on_disconnection=lambda x: x)
        return conn, sent

    async def test_enhanced_accept_carries_the_transparent_formats(self):
        conn, sent = self._connection(True)
        self.assertEqual(hf.accept_sco(conn, hf.ESCO_MSBC_TRANSPARENT, True), "enhanced")
        await asyncio.sleep(0)
        self.assertEqual(sent[0].transmit_coding_format.codec_id, hci.CodecID.TRANSPARENT)
        self.assertEqual(sent[0].input_bandwidth, 8000)

    async def test_a_rejected_accept_is_reported_not_lost(self):
        from bumble.core import ProtocolError

        class Rejected(ProtocolError):
            error_code = 0x12  # invalid HCI command parameters

        conn, _ = self._connection(True, error=Rejected(0x12))
        seen = []
        hf.accept_sco(conn, hf.ESCO_MSBC_TRANSPARENT, True, on_done=lambda name, err: seen.append((name, err)))
        await asyncio.sleep(0.05)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "enhanced")
        self.assertIn("status=18", hf.describe_error(seen[0][1]))

    async def test_force_legacy_skips_the_enhanced_command(self):
        conn, sent = self._connection(True)
        conn.device.host.supports_command = lambda op: True  # both exist
        self.assertEqual(hf.accept_sco(conn, hf.ESCO_MSBC_TRANSPARENT, True, force_legacy=True), "legacy")
        await asyncio.sleep(0)
        self.assertIsInstance(sent[0], hci.HCI_Accept_Synchronous_Connection_Request_Command)

    async def test_legacy_fallback_also_says_transparent(self):
        conn, sent = self._connection(False)
        self.assertEqual(hf.accept_sco(conn, hf.ESCO_MSBC_TRANSPARENT, True), "legacy")
        await asyncio.sleep(0)
        air = hci.VoiceSetting.from_int(sent[0].voice_setting).air_coding_format
        self.assertEqual(air, hci.VoiceSetting.AirCodingFormat.TRANSPARENT_DATA)
        conn, sent = self._connection(False)
        hf.accept_sco(conn, hfp.ESCO_PARAMETERS[hfp.DefaultCodecParameters.ESCO_CVSD_S4], False)
        await asyncio.sleep(0)
        self.assertEqual(hci.VoiceSetting.from_int(sent[0].voice_setting).air_coding_format,
                         hci.VoiceSetting.AirCodingFormat.CVSD)


class SubclassSeamTests(unittest.IsolatedAsyncioTestCase):
    """The four hooks a service-side subclass uses; the base class must behave exactly as before."""

    def test_base_check_is_still_the_probe_allowlist(self):
        h, _ = make_hf()
        for cmd in ("ATD" + "1" * 8 + ";", "AT+CLCC", "AT+CLIP=1"):
            with self.assertRaises(hf.DisallowedAtCommand, msg=cmd):
                h.check(cmd)
        self.assertEqual(h.check("ATA"), "ATA")

    async def test_a_subclass_check_is_honored_by_execute_command_and_chup(self):
        seen = []

        class Wider(hf.HardenedHf):
            @staticmethod
            def check(cmd):
                seen.append(cmd)
                if cmd != "AT+CLCC":
                    raise hf.DisallowedAtCommand("no")
                return cmd

        dlc = FakeDlc()
        h = Wider(dlc, hf.hf_configuration("cvsd"))
        task = asyncio.ensure_future(h.execute_command("AT+CLCC", timeout=0.05))
        await asyncio.sleep(0.01)
        self.assertEqual(dlc.written, ["AT+CLCC\r"])
        with self.assertRaises(asyncio.TimeoutError):
            await task
        h.send_chup_once()  # the subclass check refuses AT+CHUP, so nothing is written
        self.assertEqual(dlc.written, ["AT+CLCC\r"])
        self.assertIn("AT+CHUP", seen)

    async def test_vet_result_trips_the_guard(self):
        class Vetting(hf.HardenedHf):
            def _vet(self, raw, response):
                return "vet says no" if response.code == "+BAD" else None

        h = Vetting(FakeDlc(), hf.hf_configuration("cvsd"))
        h._read_at(b"\r\nRING\r\n")
        self.assertIsNone(h.failure)
        h._read_at(b"\r\n+BAD: 1\r\n")
        self.assertEqual(h.failure, "vet says no")
        self.assertEqual(len(h.read_buffer), 0)

    async def test_a_vet_that_raises_trips_the_guard_with_fixed_text(self):
        class Raising(hf.HardenedHf):
            def _vet(self, raw, response):
                raise ValueError("peer bytes 0123456789")

        h = Raising(FakeDlc(), hf.hf_configuration("cvsd"))
        h._read_at(b"\r\nRING\r\n")
        self.assertIsNotNone(h.failure)
        self.assertNotIn("0123456789", h.failure)

    async def test_base_vet_accepts_everything(self):
        h, _ = make_hf()
        self.assertIsNone(h._vet(b"RING", hfp.AtResponse("RING", [b""])))

    async def test_a_subclass_route_code_is_honored(self):
        class Routing(hf.HardenedHf):
            def _route_code(self, cmd):
                return "+FOO" if cmd == "AT+CHUP" else super()._route_code(cmd)

        h = Routing(FakeDlc(), hf.hf_configuration("cvsd"))
        h.pending_command = "AT+CHUP"
        h._read_at(b"\r\n+FOO: 1\r\n\r\nOK\r\n")
        self.assertIsNone(h.failure)
        self.assertEqual(h.response_queue.qsize(), 2)
        self.assertEqual(h.unsolicited_queue.qsize(), 0)
        base, _ = make_hf()  # the base rule: AT+CHUP carries no data code, so +FOO is unsolicited
        base.pending_command = "AT+CHUP"
        base._read_at(b"\r\n+FOO: 1\r\n")
        self.assertEqual(base.response_queue.qsize(), 0)
        self.assertEqual(base.unsolicited_queue.qsize(), 1)

    async def test_a_subclass_can_make_status_codes_unsolicited(self):
        class Routing(hf.HardenedHf):
            def _routes_status(self, cmd, code):
                return code in ("OK", "ERROR") or cmd.startswith("ATD")

        h = Routing(FakeDlc(), hf.hf_configuration("cvsd"))
        h.pending_command = "AT+CLCC"
        h._read_at(b"\r\nNO CARRIER\r\n")
        self.assertEqual(h.response_queue.qsize(), 0)
        self.assertEqual(h.unsolicited_queue.qsize(), 1)
        h._read_at(b"\r\nOK\r\n")
        self.assertEqual(h.response_queue.qsize(), 1)
        h.pending_command = "ATD+15550100;"
        h._read_at(b"\r\nBUSY\r\n")
        self.assertEqual(h.response_queue.qsize(), 2)
        base, _ = make_hf()  # the base rule is unchanged: any status code answers any pending command
        base.pending_command = "AT+CLCC"
        base._read_at(b"\r\nNO CARRIER\r\n")
        self.assertEqual(base.response_queue.qsize(), 1)

    async def test_total_is_honored_and_defaults_to_the_factor(self):
        h, dlc = make_hf()
        started = asyncio.get_running_loop().time()
        with self.assertRaises(asyncio.TimeoutError):
            await h.execute_command("AT+CIND?", timeout=5.0, total=0.05)
        self.assertLess(asyncio.get_running_loop().time() - started, 1.0)
        h2, _ = make_hf()
        started = asyncio.get_running_loop().time()
        with self.assertRaises(asyncio.TimeoutError):
            await h2.execute_command("AT+CIND?", timeout=0.05)  # total None: 0.05 * COMMAND_TOTAL_FACTOR
        self.assertLess(asyncio.get_running_loop().time() - started, 1.0)


if __name__ == "__main__":
    unittest.main()
