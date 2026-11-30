"""The reference suite every Mac call-audio pacer must pass.

Parametrized over `pacer.REGISTRY`: today that is the pure-Python implementation. A second implementation (a
native helper behind the same interface) is registered by name and then runs this whole file unchanged. The suite
uses only the interface: no private attribute of an implementation is read.

Units are bytes of 8 kHz s16le mono on the link side (`unit_bytes`, 16 bytes per millisecond) and 640-byte frames of
16 kHz s16le mono on the socket side. The caller owns the clock: every call that needs time takes `now`.
"""
import array
import math
import random
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pacer as P  # noqa: E402

KEYS = {"tx_units", "tx_silence_units", "tx_underruns", "tx_dropped_s", "tx_flushed_s", "tx_stale_bytes",
        "tx_flushes", "tx_queued_s", "tx_primes", "out_empty", "out_backlog_max_ms", "rx_frames_out"}


def tone16(freq, n, amp=8000):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * i / 16000)) for i in range(n)]).tobytes()


def level(units):
    a = array.array("h")
    a.frombytes(b"".join(units))
    return math.sqrt(sum(v * v for v in a) / max(1, len(a)))


class Contract:
    """Mixed into one TestCase per registered implementation."""
    impl = None

    def make(self, **kw):
        return P.make(self.impl, **kw)

    def drive(self, pacer, seconds, *, speech=None, outstanding_start=0.0, step=0.003):
        """Run a transport model: it drains 1 ms of backlog per millisecond; the caller pulls every `step` seconds.
        Returns (units, peak outstanding in ms)."""
        now, out, units, peak = 0.0, outstanding_start, [], 0.0
        end = seconds
        while now < end:
            if speech:
                for t, data in list(speech):
                    if t <= now:
                        speech.remove((t, data))
                        pacer.feed_uplink(pacer.generation(), data, now)
            got = pacer.pull_uplink(now, out)
            units += got
            out += len(got) * pacer.unit_ms
            peak = max(peak, out)
            out = max(0.0, out - step * 1000)
            now += step
        return units, peak

    def test_every_unit_is_bytes_of_exactly_unit_bytes(self):
        p = self.make()
        units, _ = self.drive(p, 1.0)
        self.assertTrue(units)
        self.assertTrue(all(isinstance(u, bytes) and len(u) == p.unit_bytes for u in units))

    def test_the_backlog_never_exceeds_the_budget_and_reaches_the_target(self):
        p = self.make()
        _, peak = self.drive(p, 3.0, speech=[(0.0, tone16(440, 16000 * 2))])
        self.assertLessEqual(peak, p.budget_ms + 1e-6)
        self.assertGreaterEqual(peak, p.target_ms - p.unit_ms - 1e-6)

    def test_a_backlog_over_the_target_gets_no_units(self):
        p = self.make()
        self.assertEqual(p.pull_uplink(0.0, p.target_ms), [])
        self.assertEqual(p.pull_uplink(0.0, p.budget_ms + 10), [])

    def test_with_no_speech_every_unit_is_silence_and_is_counted(self):
        p = self.make()
        units, _ = self.drive(p, 0.5)
        self.assertTrue(all(not any(u) for u in units))
        c = p.counters()
        self.assertEqual(c["tx_silence_units"], c["tx_units"])
        self.assertEqual(c["tx_units"], len(units))

    def test_speech_comes_out_in_order_at_the_right_level_after_the_prime(self):
        p = self.make()
        x = tone16(1000, 16000 * 2)
        units, _ = self.drive(p, 2.0, speech=[(0.0, x)])
        loud = [u for u in units if any(u)]
        self.assertGreater(len(loud), 400)
        self.assertLess(abs(20 * math.log10(level(loud[50:-50]) / level([x[1000:-1000]]))), 1.0)

    def test_a_short_burst_plays_after_about_150_ms_and_a_long_one_at_once(self):
        p = self.make()
        p.feed_uplink(p.generation(), tone16(500, 16000 * 4 // 10), 0.0)          # 400 ms
        first = next(i for i, u in enumerate(p.pull_uplink(0.0, 0.0)) if any(u)) if any(
            any(u) for u in p.pull_uplink(0.0, 0.0)) else None
        self.assertIsNotNone(first)
        q = self.make()
        q.feed_uplink(q.generation(), tone16(500, 16000 // 10), 0.0)               # 100 ms: short
        self.assertFalse(any(any(u) for u in q.pull_uplink(0.1, 0.0)))
        self.assertTrue(any(any(u) for u in q.pull_uplink(0.16, 0.0)))

    def test_running_dry_sends_silence_and_resuming_soon_counts_one_underrun(self):
        p = self.make()
        p.feed_uplink(p.generation(), tone16(500, 16000 * 3 // 10), 0.0)           # 300 ms of speech
        now, silent_batches = 0.0, 0
        while silent_batches < 2:
            batch = p.pull_uplink(now, 0.0)
            silent_batches = 0 if any(any(u) for u in batch) else silent_batches + 1
            now += 0.03
        self.assertEqual(p.counters()["tx_underruns"], 0)
        p.feed_uplink(p.generation(), tone16(500, 16000 * 3 // 10), now + 0.05)    # it resumed: the burst starved
        self.assertEqual(p.counters()["tx_underruns"], 1)
        p.flush_uplink()
        p.pull_uplink(now + 9, 0.0)
        p.feed_uplink(p.generation(), tone16(500, 1600), now + 20)                 # a long pause is not an underrun
        self.assertEqual(p.counters()["tx_underruns"], 1)

    def test_overflow_drops_the_oldest_and_counts_it(self):
        p = self.make()
        p.feed_uplink(p.generation(), b"\x01\x00" * 16000 * 31, 0.0)
        c = p.counters()
        self.assertGreater(c["tx_dropped_s"], 0.9)
        self.assertLessEqual(c["tx_queued_s"], 30.0 + 1e-6)

    def test_flush_returns_the_seconds_dropped_advances_the_generation_and_leaves_only_silence(self):
        p = self.make()
        gen = p.generation()
        p.feed_uplink(gen, tone16(300, 16000 * 2), 0.0)                            # 2 s queued
        dropped = p.flush_uplink()
        self.assertAlmostEqual(dropped, 2.0, delta=0.1)
        self.assertNotEqual(p.generation(), gen)
        units, _ = self.drive(p, 0.5)
        self.assertFalse(any(any(u) for u in units), "nothing queued before the flush may play after it")
        self.assertAlmostEqual(p.counters()["tx_flushed_s"], dropped, places=6)

    def test_data_read_before_a_flush_and_fed_after_it_is_discarded(self):
        p = self.make()
        gen = p.generation()
        p.flush_uplink()
        self.assertFalse(p.feed_uplink(gen, tone16(300, 16000), 0.0))
        self.assertGreater(p.counters()["tx_stale_bytes"], 0)
        units, _ = self.drive(p, 0.5)
        self.assertFalse(any(any(u) for u in units))
        self.assertTrue(p.feed_uplink(p.generation(), tone16(300, 16000), 1.0))

    def _play(self, p, speech_at, seconds=1.0):
        """Pull for `seconds` on the 3 ms cadence with `speech_at` ({time: bytes}) fed on the way; returns the bytes out."""
        out, now, backlog = [], 0.0, 0.0
        while now < seconds:
            for t in [t for t in speech_at if t <= now]:
                p.feed_uplink(p.generation(), speech_at.pop(t), now)
            got = p.pull_uplink(now, backlog)
            out += got
            backlog = max(0.0, backlog + len(got) * p.unit_ms - 3.0)
            now += 0.003
        return b"".join(out)

    def test_a_stale_chunk_never_touches_the_filter_so_the_next_speech_is_what_a_clean_pacer_plays(self):
        """Stale data is dropped BEFORE the decimator (pre-flush audio must not leak into the next speech)."""
        a, b = self.make(), self.make()
        old = a.generation()
        a.flush_uplink()
        b.flush_uplink()
        self.assertFalse(a.feed_uplink(old, tone16(3000, 1601, amp=20000), 0.0))      # a stale chunk, an odd byte too
        speech = tone16(440, 16000)
        self.assertEqual(self._play(a, {0.0: speech}), self._play(b, {0.0: speech}))

    def test_a_flush_resets_the_decimator_so_speech_after_it_is_what_a_clean_pacer_plays(self):
        a, b = self.make(), self.make()
        a.feed_uplink(a.generation(), tone16(3000, 3201, amp=20000), 0.0)             # leaves filter state and a carried byte
        a.flush_uplink()
        speech = tone16(440, 16000)
        self.assertEqual(self._play(a, {1.0: speech}, 2.0), self._play(b, {1.0: speech}, 2.0))

    def test_tx_stale_bytes_counts_the_bytes_handed_in(self):
        p = self.make()
        old = p.generation()
        p.flush_uplink()
        p.feed_uplink(old, bytes(16000), 0.0)
        p.feed_uplink(old, bytes(2001), 0.0)
        self.assertEqual(p.counters()["tx_stale_bytes"], 18001)

    def test_a_feed_after_close_is_refused_and_not_counted_as_stale(self):
        p = self.make()
        p.close()
        self.assertFalse(p.feed_uplink(p.generation(), bytes(1600), 0.0))
        self.assertEqual(p.counters()["tx_stale_bytes"], 0)

    def test_zero_bytes_change_nothing(self):
        """Not an arrival: no refresh of the last-data time, no clearing of the dry marker, no underrun lost or gained."""
        def run(with_empty):
            p = self.make()
            p.feed_uplink(p.generation(), tone16(300, 3200), 0.0)
            now, backlog, out = 0.0, 0.0, []
            while now < 0.6:
                got = p.pull_uplink(now, backlog)
                out += got
                backlog = max(0.0, backlog + len(got) * p.unit_ms - 3.0)
                if with_empty and 0.34 < now < 0.5:
                    self.assertTrue(p.feed_uplink(p.generation(), b"", now))
                if abs(now - 0.45) < 0.0015:
                    p.feed_uplink(p.generation(), tone16(300, 1600), now)              # speech resumes inside the window
                now += 0.003
            return b"".join(out), p.counters()
        (x, cx), (y, cy) = run(False), run(True)
        self.assertEqual(x, y)
        self.assertEqual({k: v for k, v in cx.items()}, {k: v for k, v in cy.items()})

    def test_close_is_a_flush_once(self):
        p = self.make()
        p.feed_uplink(p.generation(), tone16(300, 16000), 0.0)
        gen = p.generation()
        p.close()
        self.assertEqual(p.counters()["tx_flushes"], 1)
        self.assertNotEqual(p.generation(), gen)
        self.assertAlmostEqual(p.counters()["tx_flushed_s"], 1.0, delta=0.1)
        again = p.generation()
        p.close()
        self.assertEqual(p.counters()["tx_flushes"], 1)
        self.assertEqual(p.generation(), again)

    def test_a_time_or_backlog_that_is_not_finite_raises_before_any_state_changes(self):
        p, q = self.make(), self.make()
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                p.pull_uplink(bad, 0.0)
            with self.assertRaises(ValueError):
                p.pull_uplink(0.0, bad)
            with self.assertRaises(ValueError):
                p.feed_uplink(p.generation(), tone16(300, 1600), bad)
        speech = tone16(440, 16000)
        self.assertEqual(self._play(p, {0.0: speech}), self._play(q, {0.0: speech}))
        self.assertEqual(p.counters(), q.counters())

    def test_a_clock_that_goes_backwards_raises_nothing_and_keeps_the_unit_rules(self):
        p = self.make()
        p.feed_uplink(p.generation(), tone16(300, 16000), 10.0)
        for now in (10.0, 5.0, 0.0, -3.0, 10.1):
            units = p.pull_uplink(now, 0.0)
            self.assertTrue(all(len(u) == p.unit_bytes for u in units))
            self.assertTrue(p.feed_uplink(p.generation(), tone16(300, 320), now))

    def test_construction_parameters_are_checked(self):
        for kw in ({"unit_bytes": 0}, {"unit_bytes": 1}, {"unit_bytes": 47}, {"unit_bytes": 962}, {"unit_bytes": 4800},
                   {"target_ms": 0.0}, {"target_ms": float("nan")}, {"target_ms": 50.0, "budget_ms": 45.0},
                   {"budget_ms": 5000.0}, {"budget_ms": float("inf")}):
            with self.assertRaises(ValueError, msg=str(kw)):
                self.make(**kw)
        for unit in (2, 48, 96, 960):
            self.assertEqual(self.make(unit_bytes=unit).unit_bytes, unit)

    def test_queued_seconds_counts_only_what_is_in_the_queue(self):
        """Up to 15 samples held in the decimator and a carried odd byte are not counted (documented)."""
        p = self.make()
        p.feed_uplink(p.generation(), b"\x01", 0.0)
        p.feed_uplink(p.generation(), b"\x00", 0.0)
        self.assertEqual(p.counters()["tx_queued_s"], 0.0)

    def test_a_flush_with_a_backlog_in_the_transport_still_bounds_what_can_play(self):
        p = self.make()
        p.feed_uplink(p.generation(), tone16(300, 16000 * 3), 0.0)
        got = p.pull_uplink(0.0, 0.0)                                              # up to the target is handed out
        handed = len(got) * p.unit_ms
        p.flush_uplink()
        self.assertLessEqual(handed, p.budget_ms)
        self.assertFalse(any(any(u) for u in p.pull_uplink(0.01, 0.0)))

    def test_odd_byte_chunks_never_misalign_the_uplink(self):
        p = self.make()
        x = tone16(700, 16000)
        for i in range(0, len(x), 3):
            p.feed_uplink(p.generation(), x[i:i + 3], 0.0)
        units, _ = self.drive(p, 1.5)
        self.assertTrue(all(len(u) == p.unit_bytes for u in units))
        self.assertLess(abs(20 * math.log10(level([u for u in units if any(u)][50:-50]) / level([x[1000:-1000]]))), 1.0)

    def test_the_downlink_returns_only_whole_640_byte_frames_whatever_the_chunking(self):
        p = self.make()
        rng = random.Random(5)
        x = array.array("h", [rng.randint(-9000, 9000) for _ in range(8000)]).tobytes()      # 1 s of 8 kHz
        out, i = [], 0
        while i < len(x):
            step = rng.choice([1, 2, 5, 96, 120, 641])
            out += p.feed_downlink(x[i:i + step])
            i += step
        self.assertTrue(out)
        self.assertTrue(all(isinstance(f, bytes) and len(f) == P.FRAME_BYTES for f in out))
        self.assertAlmostEqual(len(out), 16000 * 2 // P.FRAME_BYTES, delta=2)
        self.assertEqual(p.counters()["rx_frames_out"], len(out))

    def test_the_downlink_is_chunk_invariant(self):
        rng = random.Random(9)
        x = array.array("h", [rng.randint(-9000, 9000) for _ in range(6000)]).tobytes()
        whole = b"".join(self.make().feed_downlink(x))
        p, parts = self.make(), []
        for i in range(0, len(x), 77):
            parts += p.feed_downlink(x[i:i + 77])
        self.assertEqual(b"".join(parts), whole[:len(b"".join(parts))])
        self.assertGreater(len(parts), 0)

    def test_reset_downlink_forgets_a_partial_frame(self):
        p = self.make()
        p.feed_downlink(b"\x05\x00" * 100)
        p.reset_downlink()
        fresh = self.make()
        silence = b"\x00\x00" * 400
        self.assertEqual(b"".join(p.feed_downlink(silence)), b"".join(fresh.feed_downlink(silence)))

    def test_counters_have_the_documented_keys_and_numbers(self):
        c = self.make().counters()
        self.assertTrue(KEYS <= set(c), KEYS - set(c))
        self.assertTrue(all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in c.values()))

    def test_an_empty_backlog_is_counted(self):
        p = self.make()
        p.pull_uplink(0.0, 0.0)
        self.assertEqual(p.counters()["out_empty"], 1)
        p.pull_uplink(0.1, 10.0)
        self.assertEqual(p.counters()["out_empty"], 1)

    def test_feeding_pulling_and_flushing_from_three_threads_never_raises_or_misframes(self):
        p = self.make()
        stop, errors = threading.Event(), []

        def guard(fn):
            def run():
                try:
                    while not stop.is_set():
                        fn()
                except Exception as error:               # pragma: no cover
                    errors.append(error)
            return threading.Thread(target=run)

        x = tone16(400, 3200)
        units = []
        threads = [guard(lambda: p.feed_uplink(p.generation(), x, 0.0)),
                   guard(lambda: units.extend(p.pull_uplink(0.0, 0.0))),
                   guard(lambda: (p.flush_uplink(), stop.wait(0.001)))]
        for t in threads:
            t.start()
        stop.wait(0.5)
        stop.set()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertTrue(all(len(u) == p.unit_bytes for u in units))

    def test_close_is_idempotent_and_ends_the_uplink(self):
        p = self.make()
        p.close()
        p.close()
        self.assertFalse(p.feed_uplink(p.generation(), tone16(300, 1600), 0.0))

    def test_an_unknown_name_is_refused_at_start_up(self):
        with self.assertRaises(ValueError):
            P.make("no-such-pacer")


def _build():
    for name in sorted(P.REGISTRY):
        cls = type(f"Pacer_{name}_Contract", (Contract, unittest.TestCase), {"impl": name})
        globals()[cls.__name__] = cls


_build()


class SelectionTests(unittest.TestCase):
    def test_python_is_registered_and_the_default(self):
        self.assertIn("python", P.REGISTRY)
        self.assertEqual(P.make().name, "python")


if __name__ == "__main__":
    unittest.main()
