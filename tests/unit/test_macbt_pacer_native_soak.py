"""One hour of virtual call audio through the native pacer: no drift, bounded memory, bounded queue.

Virtual time: a 3 ms pacing tick against a transport that drains 1 ms per ms, the agent speaking in random bursts
(fed as 20 ms frames), the phone sending 3 ms of 8 kHz audio per tick. Nothing waits in real time, so an hour
takes seconds. `SPAREPHONE_SOAK_SECONDS` shortens or lengthens the run (default 3600). The test writes nothing.
"""
import array
import math
import random
import resource
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import envcompat  # noqa: E402
from sparephone.macbt import pacer_native as N  # noqa: E402

NEED = unittest.skipUnless(N.available(), f"native pacer not built: {N.unavailable_reason()} (run native/build.sh)")
SECONDS = float(envcompat.get("SOAK_SECONDS") or "3600")
TICK = 0.003


def rss_bytes():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


@NEED
class Soak(unittest.TestCase):
    def test_an_hour_of_virtual_audio_does_not_drift_or_grow(self):
        rng = random.Random(2026)
        p = N.NativePacer()
        frame = array.array("h", [int(9000 * math.sin(2 * math.pi * 440 * i / 16000)) + 1 for i in range(320)]).tobytes()
        down = array.array("h", [int(7000 * math.sin(2 * math.pi * 300 * i / 8000)) for i in range(24)]).tobytes()   # 3 ms
        steps = int(SECONDS / TICK)
        now, backlog, next_frame, speech_until, gap_until = 0.0, 0.0, 0.0, 0.0, 1.0
        fed_bytes16, bursts, max_queued, peak_backlog, rss_at_minute = 0, 0, 0.0, 0.0, None
        for i in range(steps):
            now = i * TICK
            if now >= gap_until and now >= speech_until:
                speech_until = now + rng.uniform(0.4, 6.0)
                gap_until = speech_until + rng.uniform(0.2, 5.0)
                bursts += 1
                next_frame = now
            while now < speech_until and next_frame <= now:
                self.assertTrue(p.feed_uplink(p.generation(), frame, now))
                fed_bytes16 += len(frame)
                next_frame += 0.02
            got = p.pull_uplink(now, backlog)
            backlog += len(got) * 3.0
            peak_backlog = max(peak_backlog, backlog)
            backlog = max(0.0, backlog - TICK * 1000)
            p.feed_downlink(down)
            if i % 20000 == 0:
                max_queued = max(max_queued, p.counters()["tx_queued_s"])
            if rss_at_minute is None and now >= 60:
                rss_at_minute = rss_bytes()
        c = p.counters()
        elapsed_ms = steps * TICK * 1000
        self.assertLessEqual(peak_backlog, p.budget_ms + 1e-6)
        # No drift: the units handed out track elapsed time to within one budget, the phone side likewise.
        self.assertLessEqual(abs(c["tx_units"] * p.unit_ms - elapsed_ms), p.budget_ms + p.unit_ms)
        self.assertLessEqual(abs(c["rx_frames_out"] * 20.0 - elapsed_ms), 40.0)
        # Every speech byte comes out: speech units cover the fed audio, plus at most one padded unit per burst.
        speech_bytes = (c["tx_units"] - c["tx_silence_units"]) * p.unit_bytes
        fed8 = fed_bytes16 // 2
        self.assertGreaterEqual(speech_bytes, fed8 - 64)
        self.assertLessEqual(speech_bytes - fed8, p.unit_bytes * bursts + 64)
        self.assertEqual(c["tx_dropped_s"], 0.0)
        self.assertEqual(c["tx_flushes"], 0)
        self.assertEqual(c["tx_stale_bytes"], 0)
        self.assertLessEqual(max_queued, 1.0)
        if SECONDS >= 120 and rss_at_minute:
            self.assertLess(rss_bytes() - rss_at_minute, 8 * 1024 * 1024, "resident memory grew over the soak")


if __name__ == "__main__":
    unittest.main()
