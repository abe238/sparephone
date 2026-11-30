#!/usr/bin/env python3
"""No-phone bench: is the service's player path clean for a paced real-time
client? Uses throwaway sinks and node names only (never call_rx/call_tx, so it
runs beside the live service and touches nothing of it).

Agent -> uplink: a pw-play started exactly as CallAudio starts its player,
fed through CallAudio._write_player (the service's own non-blocking writer),
into a throwaway Internal sink; a recorder on the sink's monitor timestamps
what comes out. Each mode sends a 4 s continuous 1 kHz tone as 640-byte
(20 ms) frames, after 2 s of idle (as between voice-loop replies):
  exact     one frame every 20 ms on an absolute schedule
  jitter    each frame 0-15 ms late (random), plus a 60 ms stall every ~1 s
  headN     jitter, with an N ms head start: the whole schedule runs N ms early
            (head250 is the Mac's change; head120 a smaller service-side cushion)
  svc-X     pacing X (exact, jitter, headN) through the service's TxCushion
            (the jitter buffer in front of the player), pumped as CallAudio does
Each mode also reports first_byte_to_first_sample_ms (includes the recorder's
own read granularity, so compare modes, do not read it as absolute).
GATE: exit 1 if svc-exact or svc-jitter shows any gap.
For each: silent gaps inside the tone (|x| < 300 for >= 2 ms), their total,
and samples delivered vs sent.

Far side -> recorder: a clocked tone into a second throwaway sink, read by a
pw-record started as the service's recorder, read in 640-byte chunks as the
service's pump does; gaps in the samples and the longest wait between reads.

Usage: tests/bench_player_jitter.py [--latency 100ms] [--modes exact,jitter,head250]
"""
import argparse
import array
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sparephone import backend_dbus as bd  # noqa: E402

RATE = 16000
FRAME = 640
TONE_S = 4.0
procs = []


def bg(argv, **kw):
    p = subprocess.Popen(argv, preexec_fn=bd._die_with_parent, **kw)
    procs.append(p)
    return p


def tone(secs, freq=1000, amp=12000, phase0=0):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * (i + phase0) / RATE))
                             for i in range(int(RATE * secs))]).tobytes()


class Rec(threading.Thread):
    def __init__(self, proc):
        super().__init__(daemon=True)
        self.proc, self.buf, self.stop = proc, bytearray(), threading.Event()
        self.max_wait, self.last = 0.0, None
        self.marks = []                                  # (monotonic, byte offset at the chunk's end)

    def run(self):
        while not self.stop.is_set():
            b = self.proc.stdout.read(FRAME)
            if not b:
                return
            now = time.monotonic()
            if self.last is not None:
                self.max_wait = max(self.max_wait, now - self.last)
            self.last = now
            self.buf += b
            self.marks.append((now, len(self.buf)))

    def time_of(self, offset):
        """When the byte at `offset` was read (the chunk that contained it)."""
        for t, end in self.marks:
            if end > offset:
                return t
        return None


def first_loud(raw):
    a = array.array("h")
    a.frombytes(bytes(raw[: len(raw) // 2 * 2]))
    for i, x in enumerate(a):
        if abs(x) > 3000:
            return i * 2
    return None


def analyse(raw, sent_samples):
    a = array.array("h")
    a.frombytes(bytes(raw[: len(raw) // 2 * 2]))
    loud = [i for i, x in enumerate(a) if abs(x) > 3000]
    if not loud:
        return {"delivered": 0, "sent": sent_samples, "gaps": None}
    first, last = loud[0], loud[-1]
    gaps, run, total = [], 0, 0
    for x in a[first:last + 1]:
        # a 1 kHz tone crosses zero every 8 samples: count only runs of 32+ quiet samples (2 ms)
        if abs(x) < 300:
            run += 1
        else:
            if run >= 32:
                gaps.append(run)
                total += run
            run = 0
    return {"delivered_in_tone": last - first + 1 - total, "sent": sent_samples,
            "gaps": len(gaps), "gap_ms_total": round(total / RATE * 1000, 1),
            "longest_gap_ms": round(max(gaps) / RATE * 1000, 1) if gaps else 0.0}


def schedule(mode, n):
    """Send time (s, relative) for each of n frames."""
    rnd = random.Random(7)
    t = []
    stall_until = 0.0
    for k in range(n):
        base = k * 0.02
        if mode == "exact":
            t.append(base)
            continue
        late = base + rnd.uniform(0, 0.015)
        if k and k % 50 == 0:
            stall_until = base + 0.06            # a 60 ms stall about every second
        late = max(late, stall_until)
        if mode.startswith("head"):
            # a head start of H ms: the whole schedule runs H ms early, so the far
            # end always holds H ms (the first H ms go out at once)
            late = max(0.0, late - int(mode[4:]) / 1000)
        t.append(late)
    return t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--latency")
    ap.add_argument("--modes", default="exact,jitter,svc-exact,svc-jitter")
    a = ap.parse_args()
    lat = [f"--latency={a.latency}"] if a.latency else []
    cli = bg(["pw-cli"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    for n in ("jbprobe_up", "jbprobe_far"):
        cli.stdin.write(f"create-node adapter {{ factory.name=support.null-audio-sink node.name={n} "
                        f"media.class=Audio/Sink/Internal audio.position=[MONO] }}\n")
    cli.stdin.flush()
    time.sleep(1.0)
    common = ["--raw", f"--rate={RATE}", "--channels=1", "--format=s16"]
    out = {"latency": a.latency or "pw-play default (100ms)"}
    try:
        # ---- agent -> uplink: the service's player and writer ----
        player = bg(["pw-play", *common, *lat, "-P", '{ node.name = "jbprobe-tx" node.autoconnect = false }', "-"],
                    stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        os.set_blocking(player.stdin.fileno(), False)
        rec = bg(["pw-record", *common, "--latency=10ms", "-P",
                  '{ node.name = "jbprobe-rx" node.autoconnect = false }', "-"],
                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        time.sleep(0.8)
        for o, i in (("jbprobe-tx:output_MONO", "jbprobe_up:playback_MONO"),
                     ("jbprobe_up:monitor_MONO", "jbprobe-rx:input_MONO")):
            bg(["pw-link", "-m", o, i], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.8)
        ca = bd.CallAudio()
        ca.player = player
        cushion = bd.TxCushion(ca._write_player)        # the service's tx path
        stop_feed = threading.Event()

        def feeder():
            while not stop_feed.is_set():
                cushion.pump()
                stop_feed.wait(0.01)
        threading.Thread(target=feeder, daemon=True).start()
        r = Rec(rec)
        r.start()
        pcm = tone(TONE_S)
        frames = [pcm[i:i + FRAME] for i in range(0, len(pcm), FRAME)]
        for mode in a.modes.split(","):
            via = "service" if mode.startswith("svc-") else "direct"
            pace = mode[4:] if via == "service" else mode
            write = cushion.feed if via == "service" else ca._write_player
            time.sleep(2.0)                                 # idle between replies
            start_len = len(r.buf)
            sched = schedule(pace, len(frames))
            t0 = time.monotonic()
            for k, f in enumerate(frames):
                d = t0 + sched[k] - time.monotonic()
                if d > 0:
                    time.sleep(d)
                write(f)
            time.sleep(1.0 + TONE_S * 0.1)
            res = analyse(r.buf[start_len:], len(pcm) // 2)
            off = first_loud(r.buf[start_len:])
            t_first = r.time_of(start_len + off) if off is not None else None
            res["first_byte_to_first_sample_ms"] = round((t_first - t0) * 1000) if t_first else None
            out[mode] = res
            print(mode, json.dumps(res), flush=True)
        stop_feed.set()
        ca.stopping.set()
        # ---- far side -> recorder (the service's recorder args, 640-byte reads) ----
        src = bg(["pw-play", *common, "--latency=10ms", "-P", '{ node.name = "jbprobe-farsrc" node.autoconnect = false }', "-"],
                 stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        frec = bg(["pw-record", *common, "-P", '{ node.name = "jbprobe-farrec" node.autoconnect = false }', "-"],
                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        time.sleep(0.8)
        for o, i in (("jbprobe-farsrc:output_MONO", "jbprobe_far:playback_MONO"),
                     ("jbprobe_far:monitor_MONO", "jbprobe-farrec:input_MONO")):
            bg(["pw-link", "-m", o, i], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.8)
        fr = Rec(frec)
        fr.start()
        src.stdin.write(tone(TONE_S))                       # the source is clocked by the graph
        src.stdin.flush()
        time.sleep(TONE_S + 1.5)
        res = analyse(fr.buf, int(RATE * TONE_S))
        res["longest_wait_between_reads_ms"] = round(fr.max_wait * 1000)
        out["far"] = res
        print("far", json.dumps(res), flush=True)
    finally:
        for p in reversed(procs):
            try:
                if p.stdin:
                    p.stdin.close()
            except Exception:
                pass
            p.terminate()
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()
        time.sleep(0.5)
        left = subprocess.run(["pw-cli", "ls", "Node"], capture_output=True, text=True).stdout
        print("probe nodes left:", "jbprobe" in left)
    # Gate: the service's own tx path must be clean for a paced client, with and
    # without jitter (the measured test wrote whole buffers and missed this).
    bad = [m for m in ("svc-exact", "svc-jitter") if m in out and (out[m].get("gaps") or 0) > 0]
    print("GATE", "FAIL: gaps through the service path in " + ", ".join(bad) if bad else "PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
