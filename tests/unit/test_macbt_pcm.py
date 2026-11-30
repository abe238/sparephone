"""sparephone.macbt.pcm: the half-band resamplers, the framer and the uplink ring (work package 2).

Pure standard library; no Bumble, no I/O. The ring is compared with the Linux TxCushion on prime start and
short-burst flush times only: the dropped seconds differ by design (Linux keeps up to 0.30 s already in its pipe).
"""
import array
import ast
import math
import random
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pcm  # noqa: E402


def tone(freq, rate, n, amp=10000, phase=0):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * i / rate + phase)) for i in range(n)]).tobytes()


def rms(data, trim=200):
    a = array.array("h")
    a.frombytes(data)
    a = a[trim:-trim]
    return math.sqrt(sum(x * x for x in a) / len(a))


def db(ratio):
    return 20 * math.log10(ratio)


class ResamplerTests(unittest.TestCase):
    def test_a_1_khz_tone_survives_down_then_up_within_1_db(self):
        x = tone(1000, 16000, 16000)
        y = pcm.Interpolator().feed(pcm.Decimator().feed(x))
        self.assertLess(abs(db(rms(y) / rms(x))), 1.0)

    def test_a_6_khz_tone_at_16_khz_is_attenuated_at_least_30_db_by_the_decimator(self):
        x = tone(6000, 16000, 16000)
        self.assertLess(db(rms(pcm.Decimator().feed(x)) / rms(x)), -30)

    def test_the_interpolator_copies_input_to_the_even_outputs(self):
        x = array.array("h", [random.Random(3).randint(-20000, 20000) for _ in range(400)])
        y = array.array("h")
        y.frombytes(pcm.Interpolator().feed(x.tobytes()))
        copied = y[0::2]
        # the first output sample belongs to the 8th-sample-late stream: outputs are the input from the start
        self.assertEqual(list(copied), list(x[:len(copied)]))

    def test_output_length_is_exact_and_constant_input_stays_constant(self):
        x = array.array("h", [1234] * 600).tobytes()
        up = pcm.Interpolator()
        y = up.feed(x)
        self.assertEqual(len(y), 2 * 2 * (600 - pcm.HALF_TAPS))
        flat = array.array("h")
        flat.frombytes(y)
        self.assertTrue(all(abs(v - 1234) <= 1 for v in flat[40:]))
        d = array.array("h")
        d.frombytes(pcm.Decimator().feed(array.array("h", [1234] * 800).tobytes()))
        self.assertTrue(all(abs(v - 1234) <= 1 for v in d[20:]))

    def test_chunk_boundaries_change_no_output_sample(self):
        rng = random.Random(7)
        x = array.array("h", [rng.randint(-30000, 30000) for _ in range(5000)]).tobytes()
        for cls in (pcm.Interpolator, pcm.Decimator):
            whole = cls().feed(x)
            part, f, i = bytearray(), cls(), 0
            while i < len(x):
                step = rng.choice([1, 2, 3, 7, 64, 320, 641])      # odd sizes included
                part += f.feed(x[i:i + step])
                i += step
            self.assertEqual(bytes(part), whole, cls.__name__)

    def test_odd_byte_counts_never_misalign(self):
        x = tone(500, 16000, 1000)
        f = pcm.Decimator()
        out = b"".join(f.feed(x[i:i + 1]) for i in range(len(x)))
        self.assertEqual(len(out) % 2, 0)
        self.assertEqual(out, pcm.Decimator().feed(x))

    def test_reset_forgets_the_carry_and_the_history(self):
        f = pcm.Interpolator()
        f.feed(b"\x01")
        f.reset()
        self.assertEqual(f.feed(b"\x00" * 64), pcm.Interpolator().feed(b"\x00" * 64))

    def test_a_20_ms_frame_costs_well_under_5_ms(self):
        x = tone(440, 16000, 320)
        d = pcm.Decimator()
        t = time.perf_counter()
        for _ in range(100):
            d.feed(x)
        self.assertLess((time.perf_counter() - t) / 100, 0.005)


class FramerTests(unittest.TestCase):
    def test_whole_frames_only_and_the_remainder_waits(self):
        f = pcm.Framer(640)
        self.assertEqual(f.feed(b"a" * 639), [])
        self.assertEqual([len(x) for x in f.feed(b"b" * 700)], [640, 640])      # 1339 bytes: two frames, 59 wait
        self.assertEqual(len(f.pending), 59)
        self.assertEqual(len(f.feed(b"c" * 600)), 1)
        f.clear()
        self.assertEqual(len(f.pending), 0)


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class RingTests(unittest.TestCase):
    def setUp(self):
        self.ring = pcm.UplinkRing()
        self.now = 100.0

    def ms(self, n):
        return b"\x01\x00" * (n * 8)            # n ms of 8 kHz s16le

    def test_a_burst_is_primed_with_150_ms_before_it_plays(self):
        self.ring.append(0, self.ms(100), self.now)
        self.assertIsNone(self.ring.take(48, self.now))
        self.ring.append(0, self.ms(60), self.now)
        chunk = self.ring.take(48, self.now)
        self.assertEqual(len(chunk), 48)
        self.assertEqual(self.ring.primes, 1)

    def test_a_short_burst_plays_after_150_ms_with_no_new_data(self):
        self.ring.append(0, self.ms(40), self.now)
        self.assertIsNone(self.ring.take(48, self.now + 0.1))
        self.assertIsNotNone(self.ring.take(48, self.now + 0.151))

    def test_the_tail_is_padded_with_silence_and_the_next_burst_primes_again(self):
        self.ring.append(0, self.ms(150) + b"\x02\x00" * 5, self.now)
        total = 0
        while True:
            chunk = self.ring.take(48, self.now)
            if chunk is None or not any(chunk):
                break
            total += len(chunk)
        self.assertGreaterEqual(total, 2400)
        self.ring.append(0, self.ms(20), self.now + 1)
        self.assertIsNone(self.ring.take(48, self.now + 1))

    def test_running_dry_then_resuming_soon_is_one_counted_underrun_and_a_real_gap_is_not(self):
        self.ring.append(0, self.ms(150), self.now)
        for _ in range(50):
            self.ring.take(48, self.now)
        self.assertIsNone(self.ring.take(48, self.now))
        self.assertIsNone(self.ring.take(48, self.now + 0.01), "idle silence")
        self.ring.append(0, self.ms(150), self.now + 0.05)                  # the speech resumed: it starved
        self.assertEqual(self.ring.underruns, 1)
        while self.ring.take(48, self.now + 0.2) is not None:
            pass
        self.ring.append(0, self.ms(150), self.now + 5.0)                   # a long pause: the burst simply ended
        self.assertEqual(self.ring.underruns, 1)

    def test_the_cap_drops_the_oldest_and_counts_it(self):
        big = b"\x01\x00" * int(31 * 8000)
        self.ring.append(0, big, self.now)
        self.assertEqual(len(self.ring.pending), self.ring.cap_bytes)
        self.assertEqual(self.ring.dropped_bytes, len(big) - self.ring.cap_bytes)

    def test_flush_returns_seconds_and_a_stale_append_is_discarded(self):
        self.ring.append(0, self.ms(500), self.now)
        gen = self.ring.generation
        self.assertAlmostEqual(self.ring.flush(), 0.5, places=3)
        self.assertNotEqual(self.ring.generation, gen)
        self.assertFalse(self.ring.append(gen, self.ms(100), self.now))      # read before the flush, appended after
        self.assertEqual(self.ring.queued_s(), 0)
        self.assertEqual(self.ring.stale_bytes, 1600)
        self.assertTrue(self.ring.append(self.ring.generation, self.ms(100), self.now))

    def test_odd_trailing_bytes_are_dropped_at_the_ring_boundary(self):
        self.ring.append(0, b"\x01\x00\x01", self.now)
        self.assertEqual(len(self.ring.pending), 2)

    def test_concurrent_append_and_flush_never_corrupt_the_ring(self):
        stop = threading.Event()

        def writer():
            while not stop.is_set():
                self.ring.append(self.ring.generation, self.ms(5), self.now)

        t = threading.Thread(target=writer)
        t.start()
        for _ in range(200):
            self.ring.flush()
            self.ring.take(48, self.now)
        stop.set()
        t.join()
        self.assertEqual(len(self.ring.pending) % 2, 0)


def _linux_cushion():
    """The Linux TxCushion, taken from backend_dbus.py's syntax tree (the module itself needs dbus)."""
    source = (ROOT / "sparephone" / "backend_dbus.py").read_text()
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == "TxCushion")
    ns = {"threading": threading, "time": time, "RATE": 16000, "CHANNELS": 1}
    exec(compile(ast.Module([node], []), "backend_dbus.TxCushion", "exec"), ns)
    return ns["TxCushion"]


class LinuxParityTests(unittest.TestCase):
    """Prime start times and short-burst flush times, against the code the Linux route runs."""

    def first_play(self, feeds, step=0.003, horizon=1.0):
        """(linux, ring) times of the first audio out for feeds = [(t, ms of audio)], on a fake clock."""
        clock = FakeClock()
        wrote = []
        linux = _linux_cushion()(lambda chunk: wrote.append(clock.t) or True, clock=clock)
        ring = pcm.UplinkRing()
        t0 = clock.t
        linux_at = ring_at = None
        t, queue = 0.0, sorted(feeds)
        while t <= horizon:
            clock.t = t0 + t
            while queue and queue[0][0] <= t:
                _, ms = queue.pop(0)
                linux.feed(b"\x01\x00" * (ms * 16))              # 16 kHz on Linux
                ring.append(0, b"\x01\x00" * (ms * 8), clock.t)  # 8 kHz here
            linux.pump()
            if linux_at is None and wrote:
                linux_at = t
            if ring_at is None and ring.take(48, clock.t) is not None:
                ring_at = t
            t += step
        return linux_at, ring_at

    def test_a_long_burst_starts_at_once_on_both(self):
        linux, ring = self.first_play([(0.0, 400)])
        self.assertEqual((linux, ring), (0.0, 0.0))

    def test_a_short_burst_starts_after_150_ms_on_both(self):
        linux, ring = self.first_play([(0.0, 60)])
        self.assertLessEqual(abs(linux - ring), 0.012)
        self.assertGreaterEqual(ring, 0.15)

    def test_a_burst_that_reaches_the_prime_by_a_second_feed_starts_there_on_both(self):
        linux, ring = self.first_play([(0.0, 80), (0.06, 80)])
        self.assertLessEqual(abs(linux - ring), 0.012)
        self.assertAlmostEqual(ring, 0.06, delta=0.004)


if __name__ == "__main__":
    unittest.main()
