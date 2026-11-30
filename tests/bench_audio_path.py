#!/usr/bin/env python3
"""No-phone measurements of the 1c audio path: the service's player
(sparephone-tx) and recorder (sparephone-rx) with the real CallAudio, two
throwaway call_rx / call_tx sinks and two fake "phone" streams carrying the
real SCO properties (as tests/bench_no_phone.py).

Measures:
  autoconnect  links touching our player/recorder in the first second after
               they start, before CallAudio makes any edge (must be 0)
  format       the negotiated Format of each node (rate, channels, sample format)
  latency      agent -> phone uplink: a burst written to the player (as the
               service does) until it is read from the fake uplink;
               far side -> agent: a burst written to the fake far stream until
               it is read from audio-rx.sock. Both directions are fed at real
               time with 20 ms chunks; 10 bursts each, median and max.
               The reader side adds its own buffering, so these are upper bounds.

Refuses if call_rx or call_tx already exist. Places no call; needs no phone.
Usage: tests/bench_audio_path.py [--fake-latency 10ms]
  --fake-latency gives the two FAKE phone streams a small buffer, so the
  measured latency is closer to our player/recorder's own share (a real
  call has the SCO node there, not a pw-record/pw-play).
"""
import argparse
import array
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SPAREPHONE_RUNTIME", tempfile.mkdtemp(prefix="ap-bench-"))
from sparephone import backend_dbus as bd, links, paths  # noqa: E402

FAKE_ADDR = "00:00:00:00:00:00"
RATE = 16000
CHUNK = RATE // 50 * 2                    # 20 ms of s16 mono
BENCH = ("call_rx", "call_tx", "sparephone-tx", "sparephone-rx", "bluez_output.FAKE.1", "bluez_input.FAKE.0")
procs = []


def run_bg(argv, **kw):
    p = subprocess.Popen(argv, preexec_fn=bd._die_with_parent, **kw)
    procs.append(p)
    return p


def burst():
    return array.array("h", [20000 if (i // 8) % 2 else -20000 for i in range(CHUNK // 2)]).tobytes()


class Feeder(threading.Thread):
    """Writes 20 ms chunks at real time; fire() makes the next chunk a burst
    and records when it was written."""

    def __init__(self, write):
        super().__init__(daemon=True)
        self.write, self.stop, self.want, self.sent_at = write, threading.Event(), threading.Event(), None
        self.silence = bytes(CHUNK)

    def fire(self):
        self.sent_at = None
        self.want.set()

    def run(self):
        t = time.monotonic()
        while not self.stop.is_set():
            if self.want.is_set():
                self.want.clear()
                self.sent_at = time.monotonic()
                self.write(burst())
            else:
                self.write(self.silence)
            t += 0.02
            time.sleep(max(0.0, t - time.monotonic()))


class Detector(threading.Thread):
    def __init__(self, read):
        super().__init__(daemon=True)
        self.read, self.stop, self.hits, self.peak = read, threading.Event(), [], 0

    def run(self):
        while not self.stop.is_set():
            b = self.read()
            if not b:
                continue
            s = array.array("h")
            s.frombytes(b[: len(b) // 2 * 2])
            m = max((abs(x) for x in s), default=0)
            self.peak = max(self.peak, m)
            if m > 5000:
                self.hits.append(time.monotonic())


def measure(feeder, det, n=10):
    out = []
    for _ in range(n):
        time.sleep(0.3)
        det.hits.clear()
        feeder.fire()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not (feeder.sent_at and [h for h in det.hits if h >= feeder.sent_at]):
            time.sleep(0.002)
        hit = [h for h in det.hits if feeder.sent_at and h >= feeder.sent_at]
        out.append((hit[0] - feeder.sent_at) * 1000 if hit else None)
    return out


def fmt_of(objs, name):
    for o in objs:
        p = ((o.get("info") or {}).get("props") or {})
        if str(o.get("type", "")).endswith(":Node") and p.get("node.name") == name:
            f = ((o.get("info") or {}).get("params") or {}).get("Format") or []
            if f:
                return {k: f[0].get(k) for k in ("format", "rate", "channels")}
            return None
    return "missing"


def touching(objs, names):
    ids = {o["id"] for o in objs if str(o.get("type", "")).endswith(":Node")
           and ((o.get("info") or {}).get("props") or {}).get("node.name") in names}
    return sum(1 for o in objs if str(o.get("type", "")).endswith(":Link")
               and ((o.get("info") or {}).get("output-node-id") in ids or (o.get("info") or {}).get("input-node-id") in ids))


def summary(ms):
    ok = [m for m in ms if m is not None]
    if not ok:
        return "no burst arrived"
    return (f"median {statistics.median(ok):.0f} ms, min {min(ok):.0f}, max {max(ok):.0f} "
            f"({len(ok)}/{len(ms)} arrived)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fake-latency")
    args = ap.parse_args()
    fake_lat = [f"--latency={args.fake_latency}"] if args.fake_latency else []
    names = {((o.get("info") or {}).get("props") or {}).get("node.name") for o in links.dump()}
    if names & {"call_rx", "call_tx"}:
        print("refusing: call_rx/call_tx already exist (installed setup?)")
        return 2
    cli = run_bg(["pw-cli"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    for n in ("call_rx", "call_tx"):
        cli.stdin.write(f"create-node adapter {{ factory.name=support.null-audio-sink node.name={n} "
                        f"media.class=Audio/Sink/Internal audio.position=[MONO] }}\n")
    cli.stdin.flush()
    time.sleep(1.0)
    pin = ('api.bluez5.profile = "headset-audio-gateway" api.bluez5.address = "%s" '
           'node.autoconnect = false node.dont-fallback = true node.linger = true node.dont-move = true '
           'state.restore-target = false state.restore-props = false' % FAKE_ADDR)
    common = ["--raw", f"--rate={RATE}", "--channels=1", "--format=s16"]
    uplink = run_bg(["pw-record", *common, *fake_lat, "-P", '{ node.name = "bluez_output.FAKE.1" factory.name = '
                     '"api.bluez5.sco.sink" target.object = "call_tx" stream.capture.sink = true %s }' % pin, "-"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    far = run_bg(["pw-play", *common, *fake_lat, "-P", '{ node.name = "bluez_input.FAKE.0" factory.name = '
                  '"api.bluez5.sco.source" target.object = "call_rx" %s }' % pin, "-"],
                 stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    a = bd.CallAudio()
    threads = []
    result = 1
    try:
        def rep():
            return links.check(own=a.own(), phone_address=FAKE_ADDR, pulse_defaults=None)

        def step():                                       # as the backend does: one read, checked, used
            objs = links.dump()
            return a.attach(links.check(objs, own=a.own(), phone_address=FAKE_ADDR, pulse_defaults=None), objs)
        step()                                            # starts player + recorder, no edge yet
        worst = 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.0:
            worst = max(worst, touching(links.dump(), ("sparephone-tx", "sparephone-rx")))
            time.sleep(0.05)
        print(f"autoconnect: links touching our player/recorder in the first 1 s before edges: {worst}")
        t0 = time.monotonic()
        for _ in range(40):
            if step():
                break
            time.sleep(0.15)
        r = rep()
        print(f"attach: ready={r['ready']} in {time.monotonic() - t0:.2f} s; edges={sorted(a.edges)}")
        time.sleep(0.5)
        objs = links.dump()
        for n in ("sparephone-tx", "sparephone-rx", "bluez_output.FAKE.1", "bluez_input.FAKE.0"):
            print(f"format {n}: {fmt_of(objs, n)}")

        # agent -> uplink
        f1 = Feeder(a._write_player)                # the service's own writer
        d1 = Detector(lambda: uplink.stdout.read(320))
        # far -> agent (through audio-rx.sock, as a client would read it)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(paths.audio_rx_socket()))
        s.settimeout(0.2)

        def sock_read():
            try:
                return s.recv(640)
            except socket.timeout:
                return b""
        f2 = Feeder(lambda b: (far.stdin.write(b), far.stdin.flush()))
        d2 = Detector(sock_read)
        threads = [f1, d1, f2, d2]
        for t in threads:
            t.start()
        time.sleep(1.0)
        up_ms = measure(f1, d1)
        far_ms = measure(f2, d2)
        print(f"latency agent -> uplink:   {summary(up_ms)}; peak {d1.peak} of 20000 sent")
        print(f"latency far -> audio-rx:   {summary(far_ms)}; peak {d2.peak} of 20000 sent")
        result = 0 if worst == 0 and r["ready"] and all(up_ms) and all(far_ms) else 1
    finally:
        for t in threads:
            t.stop.set()
        time.sleep(0.1)
        a.stop()
        time.sleep(0.3)
        print("links touching bench nodes after stop():", touching(links.dump(), BENCH))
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
        left = {((o.get("info") or {}).get("props") or {}).get("node.name") for o in links.dump()} & set(BENCH)
        print("bench nodes left:", sorted(left) or "none")
    return result


if __name__ == "__main__":
    sys.exit(main())
