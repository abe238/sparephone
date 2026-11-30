"""Differential test: the Python and the native pacer, fed identical seeded input, must agree exactly.

Both implementations get the same calls in the same order (random and adversarial chunk sizes, levels, times and
backlogs, flushes, resets). Every returned unit, frame, boolean and the counters are compared with `==`: the filters are
bit-exact, so there is no tolerance. Stale feeds (a chunk carrying a pre-flush generation), zero-byte feeds, closes,
`tx_stale_bytes` and `tx_primes` are all compared: the interface ambiguities the native build found are resolved in
the internal project notes (not published) and both implementations follow the resolution.
"""
import array
import math
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pacer as P  # noqa: E402
from sparephone.macbt import pacer_native as N  # noqa: E402

NEED = unittest.skipUnless(N.available(), f"native pacer not built: {N.unavailable_reason()} (run native/build.sh)")

SIZES = [0, 1, 2, 3, 7, 47, 48, 49, 96, 640, 641, 1279, 3200, 4095, 4096, 4097, 5000, 9001]
BACKLOGS = [-5.0, 0.0, 0.5, 3.0, 26.9999999, 27.0, 29.999, 30.0, 30.0000001, 31.5, 44.9, 45.0, 100.0]


def payload(rng, size):
    kind = rng.choice(["noise", "silence", "tone", "extremes", "dc", "tone"])
    n = size // 2
    if kind == "noise":
        a = array.array("h", [rng.randint(-32768, 32767) for _ in range(n)])
    elif kind == "silence":
        a = array.array("h", [0] * n)
    elif kind == "tone":
        f = rng.choice([200, 997, 3000, 5900, 7900])
        a = array.array("h", [int(12000 * math.sin(2 * math.pi * f * i / 16000)) for i in range(n)])
    elif kind == "extremes":
        a = array.array("h", [32767 if i % 2 else -32768 for i in range(n)])
    else:
        a = array.array("h", [rng.choice([-32768, 32767, 1, -1]) ] * n)
    data = a.tobytes()
    return data + (b"\x5a" if size % 2 else b"")


def comparable(c):
    return dict(c)


@NEED
class Differential(unittest.TestCase):
    def run_seed(self, seed, unit_bytes, ops):
        rng = random.Random(seed)
        py, nat = P.PythonPacer(unit_bytes=unit_bytes), N.NativePacer(unit_bytes=unit_bytes)
        now, pulled, frames = 0.0, 0, 0
        stale_gen = None
        for step in range(ops):
            op = rng.choices(["feed", "pull", "pull", "pull", "flush", "down", "reset", "gen"], [5, 4, 4, 4, 1, 4, 1, 1])[0]
            if op == "feed":
                data = payload(rng, rng.choice(SIZES))
                gen = stale_gen if stale_gen is not None and rng.random() < 0.3 else None      # a chunk read before a flush
                a = py.feed_uplink(py.generation() if gen is None else gen, data, now)
                b = nat.feed_uplink(nat.generation() if gen is None else gen, data, now)
                self.assertEqual(a, b, (seed, step))
            elif op == "pull":
                now += rng.choice([0.0, 0.001, 0.003, 0.003, 0.0075, 0.05, 0.16, 0.3, 2.0])
                out = rng.choice(BACKLOGS) if rng.random() < 0.5 else rng.uniform(0, 50)
                a, b = py.pull_uplink(now, out), nat.pull_uplink(now, out)
                self.assertEqual(a, b, (seed, step, now, out))
                pulled += len(a)
            elif op == "flush":
                stale_gen = py.generation()
                self.assertEqual(py.flush_uplink(), nat.flush_uplink(), (seed, step))
                self.assertEqual(py.generation(), nat.generation())
            elif op == "down":
                data = payload(rng, rng.choice(SIZES))
                a, b = py.feed_downlink(data), nat.feed_downlink(data)
                self.assertEqual(a, b, (seed, step))
                frames += len(a)
            elif op == "reset":
                py.reset_downlink()
                nat.reset_downlink()
            else:
                self.assertEqual(py.generation(), nat.generation())
            if step % 25 == 0:
                self.assertEqual(comparable(py.counters()), comparable(nat.counters()), (seed, step))
        self.assertEqual(comparable(py.counters()), comparable(nat.counters()), seed)
        self.stale_total = getattr(self, "stale_total", 0) + py.counters()["tx_stale_bytes"]
        py.close()
        nat.close()
        self.assertEqual(comparable(py.counters()), comparable(nat.counters()), (seed, "closed"))
        self.assertEqual(py.generation(), nat.generation())
        return pulled, frames

    def test_forty_seeded_random_sequences_agree_exactly(self):
        total = [0, 0]
        for seed in range(40):
            pulled, frames = self.run_seed(seed, [48, 48, 48, 96, 2, 16, 960][seed % 7], 400)
            total[0] += pulled
            total[1] += frames
        self.assertGreater(total[0], 5000)            # the runs really exercised both directions
        self.assertGreater(total[1], 300)
        self.assertGreater(self.stale_total, 10000)    # the sequences really fed stale chunks

    def test_a_flood_past_the_30_second_cap_drops_the_same_oldest_audio(self):
        rng = random.Random(77)
        py, nat = P.PythonPacer(), N.NativePacer()
        for _ in range(60):
            data = payload(rng, 32000 * 2 if rng.random() < 0.5 else 31999)       # up to 2 s a feed
            self.assertEqual(py.feed_uplink(0, data, 0.0), nat.feed_uplink(0, data, 0.0))
        self.assertGreater(nat.counters()["tx_dropped_s"], 30.0)
        self.assertEqual(comparable(py.counters()), comparable(nat.counters()))
        now = 0.0
        for _ in range(600):
            now += 0.003
            self.assertEqual(py.pull_uplink(now, 0.0), nat.pull_uplink(now, 0.0))

    def test_speech_bursts_with_gaps_agree_including_underruns_and_primes(self):
        rng = random.Random(5)
        py, nat = P.PythonPacer(), N.NativePacer()
        now, out = 0.0, 0.0
        for burst in range(60):
            for _ in range(rng.randint(1, 30)):
                data = payload(rng, 640)
                py.feed_uplink(0, data, now)
                nat.feed_uplink(0, data, now)
                for _ in range(rng.choice([1, 3, 7, 12, 40])):
                    now += 0.003
                    out = max(0.0, out - 3.0)
                    a, b = py.pull_uplink(now, out), nat.pull_uplink(now, out)
                    self.assertEqual(a, b)
                    out += len(a) * 3.0
            now += rng.choice([0.0, 0.1, 0.24, 0.26, 1.0])
        self.assertEqual(comparable(py.counters()), comparable(nat.counters()))
        self.assertGreater(nat.counters()["tx_underruns"], 0)

    def test_the_primes_counter_of_the_native_pacer_matches_what_the_python_ring_counts(self):
        # `tx_primes` is not in the shared counter set; the Python ring exposes it privately, so compare it here only.
        rng = random.Random(8)
        py, nat = P.PythonPacer(), N.NativePacer()
        now = 0.0
        for _ in range(300):
            data = payload(rng, rng.choice([640, 3200, 9000]))
            py.feed_uplink(0, data, now)
            nat.feed_uplink(0, data, now)
            for _ in range(rng.choice([2, 20, 200])):
                now += 0.003
                self.assertEqual(py.pull_uplink(now, 0.0), nat.pull_uplink(now, 0.0))
        self.assertEqual(py._ring.primes, nat.counters()["tx_primes"])


if __name__ == "__main__":
    unittest.main()
