import types
import unittest

from probe import audio, msbc, verdict


def packet(data, status=0):
    return types.SimpleNamespace(data=data, packet_status=status)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class EchoDelayTests(unittest.TestCase):
    def test_items_come_out_after_the_delay_in_order(self):
        e = audio.EchoDelay(2.0)
        e.push(0.0, "a")
        e.push(1.0, "b")
        self.assertIsNone(e.pop_due(1.9))
        self.assertEqual(e.pop_due(2.0), "a")
        self.assertIsNone(e.pop_due(2.5))
        self.assertEqual(e.pop_due(3.0), "b")

    def test_queue_is_bounded(self):
        e = audio.EchoDelay(2.0, max_items=5)
        for i in range(50):
            e.push(0.0, i)
        self.assertEqual(len(e.items), 5)


class CvsdEngineTests(unittest.TestCase):
    def make(self):
        clock = Clock()
        eng = audio.AudioEngine("cvsd", send=lambda s: None, now=clock)
        eng.prepare()
        return eng, clock

    def test_silence_until_active_then_beep_then_silence_then_echo_two_seconds_late(self):
        eng, clock = self.make()
        n = len(eng.beep_units)
        self.assertGreaterEqual(n, 130)
        silence = bytes(audio.CVSD_UNIT_BYTES)
        self.assertEqual([eng.next_unit() for _ in range(n + 10)], [silence] * (n + 10))  # ringing: nothing is sent
        eng.mark_active()
        lead = round(audio.BEEP_DELAY / audio.UNIT)
        self.assertEqual([eng.next_unit() for _ in range(lead)], [silence] * lead)
        self.assertEqual([eng.next_unit() for _ in range(n)], eng.beep_units)
        self.assertEqual(eng.next_unit(), silence)  # nothing to echo yet
        chunk = bytes(range(120))
        eng.on_sco_packet(packet(chunk))
        self.assertEqual(eng.next_unit(), silence)
        clock.t += 2.0
        self.assertEqual(eng.next_unit(), chunk)

    def test_audio_before_the_call_is_active_is_not_echoed_or_measured(self):
        eng, clock = self.make()
        for _ in range(50):  # the phone's in-band ring tone
            eng.on_sco_packet(packet(bytes(range(120))))
            clock.t += 0.0075
        self.assertEqual(len(eng.echo.items), 0)
        self.assertEqual(eng.in_packets, 50)
        eng.mark_active()
        self.assertEqual((eng.in_packets, eng.in_bytes, eng.pre_active_packets), (0, 0, 50))
        self.assertEqual(eng.inbound_pcm()[0], b"")  # the analysis window starts at the answer
        eng.on_sco_packet(packet(bytes(range(120))))
        self.assertEqual(len(eng.inbound_pcm()[0]), 120)

    def test_a_link_that_dies_mid_call_shows_as_a_long_gap(self):
        eng, clock = self.make()
        eng.mark_active()
        for _ in range(100):  # 0.75 s of audio, then the link dies
            eng.on_sco_packet(packet(bytes(48)))
            clock.t += 0.0075
        clock.t += 55.0
        eng.mark_end()
        self.assertLess(eng.longest_gap, 0.01)  # between packets nothing is wrong
        self.assertGreater(eng.longest_gap_total(), 54.0)  # but the tail is
        self.assertAlmostEqual(eng.call_seconds(), 55.75, places=2)

    def test_no_packets_after_active_is_one_gap_the_whole_call(self):
        eng, clock = self.make()
        eng.mark_active()
        clock.t += 30.0
        eng.mark_end()
        self.assertAlmostEqual(eng.longest_gap_total(), 30.0)

    def test_audio_that_starts_late_shows_as_a_head_gap(self):
        eng, clock = self.make()
        eng.mark_active()
        clock.t += 4.0
        eng.on_sco_packet(packet(bytes(48)))
        eng.mark_end()
        self.assertGreaterEqual(eng.longest_gap_total(), 4.0)

    def test_bad_status_is_counted_and_not_echoed(self):
        eng, clock = self.make()
        eng.on_sco_packet(packet(bytes(range(120)), status=1))
        self.assertEqual(eng.in_bad_status, 1)
        self.assertEqual(len(eng.echo.items), 0)

    def test_gap_and_audio_seconds(self):
        eng, clock = self.make()
        eng.on_sco_packet(packet(bytes(48)))
        clock.t += 0.2
        eng.on_sco_packet(packet(bytes(48)))
        clock.t += 1.5
        eng.on_sco_packet(packet(bytes(48)))
        self.assertAlmostEqual(eng.longest_gap, 1.5)
        self.assertAlmostEqual(eng.audio_seconds(), 1.7)


class MsbcEngineTests(unittest.TestCase):
    def test_echo_resends_the_callers_frames_with_fresh_h2_headers(self):
        clock = Clock()
        eng = audio.AudioEngine("msbc", send=lambda s: None, now=clock)
        eng.prepare()
        eng.mark_active()
        for _ in range(round(audio.BEEP_DELAY / audio.UNIT)):
            eng.next_unit()
        for _ in eng.beep_units:
            unit = eng.next_unit()
            self.assertEqual((len(unit), unit[0], unit[2]), (60, 0x01, 0xAD))
        frames = msbc.encode_frames(msbc.tone_pcm(300, 0.2, 16000))[:5]
        w = msbc.H2Writer()
        stream = b"".join(w.wrap(f) for f in frames)
        for i in range(0, len(stream), 24):  # arrives in 24-byte packets
            eng.on_sco_packet(packet(stream[i : i + 24]))
        self.assertEqual(eng.in_frames, frames)
        clock.t += 2.0
        echoed = []
        for _ in range(5):
            unit = eng.next_unit()
            echoed.append(unit[2:59])
        self.assertEqual(echoed, frames)

    def test_decoded_inbound_has_signal(self):
        clock = Clock()
        eng = audio.AudioEngine("msbc", send=lambda s: None, now=clock)
        eng.in_frames = msbc.encode_frames(msbc.tone_pcm(440, 2.0, 16000))
        pcm, rate = eng.inbound_pcm()
        total, above, peak = msbc.signal_windows(pcm, rate, skip_seconds=1.0)
        self.assertGreaterEqual(above, verdict.MIN_SIGNAL_WINDOWS)


def good():
    return verdict.CallMetrics(
        codec="msbc", sco_up=True, link_type="ESCO", air_mode="TRANSPARENT", alt_settings_after_open=[(1, 1)],
        in_packets=2000, in_bytes=8000 * 20, in_bad_status=2, longest_gap_s=0.05, audio_seconds=20.0,
        call_seconds=20.0, in_units=2600, in_resyncs=1, in_seq_gaps=1, in_dropped_bytes=40, sco_ups=1,
        nominal_bytes_per_s=8000, out_completed=3400, out_packet_data_size=45, signal_windows_total=190,
        signal_windows_above=120, signal_max_rms=4000.0, hf_loop_alive=True,
    )


class VerdictTests(unittest.TestCase):
    def test_good_call_passes(self):
        v = verdict.evaluate(good())
        self.assertTrue(v.passed, v.checks)
        self.assertIsNone(v.first_failure)

    def test_link_up_but_silence_is_a_fail(self):
        m = good()
        m.signal_windows_above = 0
        m.signal_max_rms = 3.0
        v = verdict.evaluate(m)
        self.assertFalse(v.passed)
        self.assertEqual(v.first_failure, "inbound_signal")

    def test_each_single_failure_is_named_first(self):
        cases = {
            "esco_link_up": dict(sco_up=False),
            "codec_and_alt_setting_logged": dict(alt_settings_after_open=[]),
            "inbound_continuous": dict(longest_gap_s=3.0),
            "outbound_completed_by_usb": dict(out_completed=0),
            "hf_loop_alive": dict(hf_loop_alive=False),
            "call_handled": dict(call_failure="no incoming call within the wait window"),
        }
        for name, change in cases.items():
            m = good()
            for k, val in change.items():
                setattr(m, k, val)
            v = verdict.evaluate(m)
            self.assertFalse(v.passed, name)
            self.assertEqual(v.first_failure, name)

    def test_audio_that_covers_only_the_start_of_the_call_fails(self):
        """Confirmed defect: a 60 s call with 3.5 s of audio and tiny gaps used to PASS."""
        m = good()
        m.call_seconds, m.audio_seconds, m.longest_gap_s = 60.0, 3.5, 0.01
        m.in_bytes = int(8000 * 3.5)
        v = verdict.evaluate(m)
        self.assertFalse(v.passed)
        self.assertEqual(v.first_failure, "inbound_continuous")

    def test_a_call_window_of_zero_seconds_fails(self):
        m = good()
        m.call_seconds = 0.0
        self.assertEqual(verdict.evaluate(m).first_failure, "inbound_continuous")

    def test_outbound_is_judged_against_the_call_length(self):
        m = good()
        m.call_seconds = 60.0
        m.audio_seconds = 59.0
        m.in_bytes = 8000 * 59
        m.out_completed = 100
        self.assertEqual(verdict.evaluate(m).first_failure, "outbound_completed_by_usb")

    def test_failed_decode_is_a_fail_not_a_crash(self):
        m = good()
        m.decode_failed = True
        self.assertEqual(verdict.evaluate(m).first_failure, "inbound_signal")

    def test_garbled_mSBC_framing_fails_even_with_loud_audio(self):
        m = good()
        m.in_dropped_bytes = m.in_bytes // 2
        v = verdict.evaluate(m)
        self.assertEqual(v.first_failure, "inbound_framing")
        m = good()
        m.in_units = 0
        self.assertEqual(verdict.evaluate(m).first_failure, "inbound_framing")
        m = good()
        m.codec, m.in_units, m.in_dropped_bytes = "cvsd", 0, 0  # not applicable to CVSD
        self.assertTrue(verdict.evaluate(m).passed)

    def test_the_phone_cycling_the_audio_link_fails(self):
        for change in (dict(sco_ups=3), dict(sco_ups=0), dict(link_problems=["air mode CVSD does not match codec msbc"])):
            m = good()
            for k, val in change.items():
                setattr(m, k, val)
            self.assertEqual(verdict.evaluate(m).first_failure, "sco_link_sane", change)

    def test_a_growing_outbound_queue_fails(self):
        m = good()
        m.out_queue_max = verdict.MAX_OUT_QUEUE_PACKETS + 1
        self.assertEqual(verdict.evaluate(m).first_failure, "outbound_queue_bounded")

    def test_a_rejected_accept_is_named_in_the_link_check(self):
        m = good()
        m.sco_up, m.sco_ups, m.accept_error = False, 0, "enhanced: Rejected status=18"
        v = verdict.evaluate(m)
        self.assertEqual(v.first_failure, "esco_link_up")
        self.assertIn("status=18", dict((n, d) for n, _, d in v.checks)["esco_link_up"])

    def test_plain_sco_is_not_an_esco_link(self):
        m = good()
        m.link_type = "SCO"
        self.assertEqual(verdict.evaluate(m).first_failure, "esco_link_up")

    def test_alt_setting_zero_does_not_count(self):
        m = good()
        m.alt_settings_after_open = [(1, 0)]
        self.assertEqual(verdict.evaluate(m).first_failure, "codec_and_alt_setting_logged")

    def test_many_bad_status_packets_fail_continuity(self):
        m = good()
        m.in_bad_status = 400
        self.assertEqual(verdict.evaluate(m).first_failure, "inbound_continuous")

    def test_protocol_failure_log_line_fails_even_if_loop_looks_alive(self):
        m = good()
        m.hf_failures = ["protocol failed log line"]
        self.assertEqual(verdict.evaluate(m).first_failure, "hf_loop_alive")

    def test_result_record_has_no_audio_or_numbers(self):
        rec = verdict.result_record(verdict.evaluate(good()), good(), True, False, "v")
        text = verdict.dumps(rec)
        self.assertIn('"operator_heard_own_voice": false', text)
        self.assertIs(rec["confirmed_by_ear"], False)  # a PASS verdict with a human no is not confirmed
        self.assertIs(verdict.result_record(verdict.evaluate(good()), good(), True, True, "v")["confirmed_by_ear"], True)
        self.assertIsNone(verdict.result_record(verdict.evaluate(good()), good(), None, None, "v")["confirmed_by_ear"])
        self.assertEqual(rec["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main()
