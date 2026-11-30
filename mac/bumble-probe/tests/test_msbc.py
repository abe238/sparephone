import random
import unittest

from probe import msbc


def fake_frames(n):
    return [bytes([msbc.SYNC]) + bytes([(i * 7 + j) & 0xFF for j in range(msbc.FRAME_LEN - 1)]) for i in range(n)]


def chop(data, size):
    return [data[i : i + size] for i in range(0, len(data), size)]


class FramingTests(unittest.TestCase):
    def test_h2_headers_cycle_through_four_sequence_numbers(self):
        w = msbc.H2Writer()
        units = [w.wrap(f) for f in fake_frames(6)]
        self.assertEqual([u[1] for u in units], [0x08, 0x38, 0xC8, 0xF8, 0x08, 0x38])
        for u in units:
            self.assertEqual(len(u), msbc.UNIT_LEN)
            self.assertEqual((u[0], u[2], u[-1]), (0x01, 0xAD, 0x00))

    def test_reassembly_across_24_byte_packets(self):
        frames = fake_frames(40)
        w = msbc.H2Writer()
        stream = b"".join(w.wrap(f) for f in frames)
        r = msbc.MsbcReassembler()
        out = []
        for packet in chop(stream, 24):
            out += r.feed(packet)
        self.assertEqual(out, frames)
        self.assertEqual((r.resyncs, r.seq_gaps, r.dropped_bytes), (0, 0, 0))

    def test_reassembly_with_random_packet_sizes(self):
        frames = fake_frames(60)
        w = msbc.H2Writer()
        stream = b"".join(w.wrap(f) for f in frames)
        rng = random.Random(1)
        r = msbc.MsbcReassembler()
        out, pos = [], 0
        while pos < len(stream):
            n = rng.randint(1, 61)
            out += r.feed(stream[pos : pos + n])
            pos += n
        self.assertEqual(out, frames)

    def test_loss_of_a_packet_resynchronizes(self):
        frames = fake_frames(40)
        w = msbc.H2Writer()
        stream = b"".join(w.wrap(f) for f in frames)
        packets = chop(stream, 24)
        del packets[30]  # one 24-byte packet is lost in the middle
        r = msbc.MsbcReassembler()
        out = []
        for p in packets:
            out += r.feed(p)
        self.assertGreaterEqual(len(out), 36)
        self.assertLess(len(out), 40)
        # everything recovered is a real frame, in order, and the tail is intact
        it = iter(frames)
        self.assertTrue(all(f in it for f in out))
        self.assertEqual(out[-1], frames[-1])
        self.assertGreaterEqual(r.resyncs, 1)

    def test_bad_status_packet_marks_loss_and_recovers(self):
        frames = fake_frames(20)
        w = msbc.H2Writer()
        stream = b"".join(w.wrap(f) for f in frames)
        packets = chop(stream, 24)
        r = msbc.MsbcReassembler()
        out = []
        for i, p in enumerate(packets):
            if i == 10:
                r.mark_loss()  # the packet is discarded by the caller
                continue
            out += r.feed(p)
        self.assertEqual(out[-1], frames[-1])
        self.assertEqual(r.resyncs >= 1, True)

    def test_garbage_before_the_first_unit_is_skipped(self):
        frames = fake_frames(3)
        w = msbc.H2Writer()
        stream = b"\x00\x13\x37\x01\x02" + b"".join(w.wrap(f) for f in frames)
        r = msbc.MsbcReassembler()
        self.assertEqual(r.feed(stream), frames)

    def test_sequence_gap_is_counted(self):
        w = msbc.H2Writer()
        units = [w.wrap(f) for f in fake_frames(4)]
        r = msbc.MsbcReassembler()
        r.feed(units[0] + units[2])  # sequence 0 then 2
        self.assertEqual(r.seq_gaps, 1)


class SignalTests(unittest.TestCase):
    def test_tone_has_signal_and_zeros_do_not(self):
        tone = msbc.tone_pcm(440, 1.0, 16000)
        total, above, peak = msbc.signal_windows(tone, 16000)
        self.assertEqual((total, above), (10, 10))
        total, above, peak = msbc.signal_windows(bytes(32000), 16000)
        self.assertEqual((above, peak), (0, 0.0))

    def test_skip_seconds_ignores_the_beep_period(self):
        pcm = msbc.tone_pcm(440, 1.0, 16000) + bytes(32000)
        self.assertEqual(msbc.signal_windows(pcm, 16000, skip_seconds=1.0)[1], 0)


class FfmpegRoundTripTests(unittest.TestCase):
    """Uses the real ffmpeg: tone, mSBC encode, H2 framing, 24-byte chopping, reassembly, decode."""

    def test_tone_survives_the_whole_chain(self):
        tone = msbc.tone_pcm(440, 1.0, 16000)
        frames = msbc.encode_frames(tone)
        self.assertGreater(len(frames), 100)
        w = msbc.H2Writer()
        stream = b"".join(w.wrap(f) for f in frames)
        r = msbc.MsbcReassembler()
        got = []
        for packet in chop(stream, 24):
            got += r.feed(packet)
        self.assertEqual(got, frames)
        pcm = msbc.decode_frames(got)
        self.assertGreater(msbc.rms(pcm), 2000)  # a 0.3 full-scale sine has rms near 6900
        total, above, _ = msbc.signal_windows(pcm, 16000)
        self.assertEqual(total, above)

    def test_silence_decodes_to_silence(self):
        frames = msbc.encode_frames(bytes(32000))
        self.assertLess(msbc.rms(msbc.decode_frames(frames)), 50)


if __name__ == "__main__":
    unittest.main()
