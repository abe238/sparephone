#!/usr/bin/env python3
"""Benchmark (not a test): the Python and the native pacer, per tick, idle and under artificial load.

    /opt/homebrew/bin/python3 -B native/bench/bench_pacer.py [ticks] [seconds]

A tick is what the bridge does every 3 ms during a call: one `pull_uplink`, one `feed_downlink` of 3 ms of phone audio
and, every seventh tick, one `feed_uplink` of a 20 ms agent frame. Table A times that work in a tight loop. Table B
runs the real 3 ms cadence (sleeping between ticks) and reports how late each tick finished, which is what a listener
could hear. Loads: none; one busy process per CPU core; and a thread in this process that allocates cyclic garbage and
forces collections (the interpreter pause the native core is meant to be immune to, up to the GIL hand-back).
Results depend on the machine and what else is running: quote them with that caveat. Writes nothing.
"""
import array
import gc
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pacer as P  # noqa: E402
from sparephone.macbt import pacer_native as N  # noqa: E402

FRAME = array.array("h", [int(9000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(320)]).tobytes()
DOWN = array.array("h", [int(7000 * math.sin(2 * math.pi * 300 * i / 8000)) for i in range(24)]).tobytes()


def impls():
    out = [("python", P.PythonPacer)]
    if N.available():
        out.append(("native", N.NativePacer))                                  # PyDLL: holds the GIL during a call
        out.append(("native-rel", lambda: _released()))                        # CDLL: releases it (not what ships)
    else:
        print("native pacer not built:", N.unavailable_reason())
    return out


def _released():
    os.environ[N.ENV_GIL] = "release"
    N._reset_for_tests()
    try:
        return N.NativePacer()
    finally:
        del os.environ[N.ENV_GIL]
        N._reset_for_tests()


class Load:
    def __init__(self, kind):
        self.kind, self.procs, self.stop, self.thread = kind, [], threading.Event(), None

    def __enter__(self):
        if self.kind == "cpu":
            for _ in range(os.cpu_count() or 4):
                self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", "-c", "while True: pass"]))
        elif self.kind == "gc":
            def churn():
                while not self.stop.is_set():
                    junk = []
                    for _ in range(20000):
                        a = [None]
                        a[0] = a
                        junk.append(a)
                    del junk
                    gc.collect()
            self.thread = threading.Thread(target=churn, daemon=True)
            self.thread.start()
        time.sleep(0.5)
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for p in self.procs:
            p.kill()
            p.wait()
        if self.thread:
            self.thread.join()


def tick(p, i, now, backlog):
    got = p.pull_uplink(now, backlog[0])
    backlog[0] = max(0.0, backlog[0] + len(got) * 3.0 - 3.0)
    p.feed_downlink(DOWN)
    if i % 7 == 0:
        p.feed_uplink(p.generation(), FRAME, now)


def table_a(cls, ticks):
    p, backlog, ns = cls(), [0.0], []
    clock = time.perf_counter_ns
    for i in range(ticks):
        t0 = clock()
        tick(p, i, i * 0.003, backlog)
        ns.append(clock() - t0)
    ns.sort()
    pick = lambda q: ns[min(len(ns) - 1, int(q * len(ns)))] / 1000
    return pick(0.5), pick(0.99), pick(0.999), ns[-1] / 1000


def table_b(cls, seconds):
    p, backlog = cls(), [0.0]
    start, late, i = time.perf_counter(), [], 0
    while True:
        due = start + i * 0.003
        wait = due - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
        tick(p, i, i * 0.003, backlog)
        late.append((time.perf_counter() - due) * 1000)
        i += 1
        if i * 0.003 >= seconds:
            break
    late.sort()
    pick = lambda q: late[min(len(late) - 1, int(q * len(late)))]
    return pick(0.5), pick(0.99), pick(0.999), late[-1]


def main():
    ticks = int(sys.argv[1]) if len(sys.argv) > 1 else 200_000
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
    print(f"python {sys.version.split()[0]}, {os.cpu_count()} cores, {ticks} ticks, {seconds:.0f} s cadence runs\n")
    print("A. work per tick, microseconds (tight loop)")
    print(f"{'load':<6}{'impl':<11}{'p50':>9}{'p99':>9}{'p99.9':>9}{'max':>10}")
    for load in ("none", "cpu", "gc"):
        with Load(load):
            for name, cls in impls():
                r = table_a(cls, ticks)
                print(f"{load:<6}{name:<11}{r[0]:>9.2f}{r[1]:>9.2f}{r[2]:>9.2f}{r[3]:>10.1f}")
    print("\nB. how late a 3 ms tick finished, milliseconds (real cadence)")
    print(f"{'load':<6}{'impl':<11}{'p50':>9}{'p99':>9}{'p99.9':>9}{'max':>10}")
    for load in ("none", "cpu", "gc"):
        with Load(load):
            for name, cls in impls():
                r = table_b(cls, seconds)
                print(f"{load:<6}{name:<11}{r[0]:>9.3f}{r[1]:>9.3f}{r[2]:>9.3f}{r[3]:>10.3f}")


if __name__ == "__main__":
    main()
