#!/usr/bin/env python3
"""No-phone proof for link_watch's event watcher: a fake SCO uplink stream
(the real SCO properties, never auto-linked) and a throwaway "mic" sink; a
bad link from the mic's monitor into the uplink lives for --ms (default 50)
and is removed. The real EventWatcher must report it as a VIOLATION; a 50 Hz
pw-dump poller runs alongside for comparison. Then everything is removed.

Refuses if a real call stream from the phone exists. Places no call; needs
no phone. Usage: tests/bench_event_watch.py [--ms 50]
"""
import argparse
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import link_watch as lw  # noqa: E402

PIN = ('api.bluez5.profile = "headset-audio-gateway" api.bluez5.address = "00:00:00:00:00:00" '
       'factory.name = "api.bluez5.sco.sink" node.autoconnect = false node.dont-fallback = true '
       'node.linger = true node.dont-move = true state.restore-target = false state.restore-props = false')
NAMES = ("bluez_output.FAKE.1", "lwprobe_mic")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ms", type=float, default=50)
    a = ap.parse_args()
    nodes, _, _ = lw.read_graph()
    if any(p.get("api.bluez5.profile") == lw.PROFILE and not str(p.get("node.name", "")).endswith("FAKE.1")
           for p in nodes.values()):
        print("refusing: a real call stream exists")
        return 2
    procs = []
    w = lw.EventWatcher().start()
    polled = set()
    stop = threading.Event()

    def poller():
        while not stop.is_set():
            try:
                polled.update(v for v in lw.judge(*lw.read_graph())[2] if "lwprobe_mic" in v)
            except Exception:
                pass
            time.sleep(0.02)
    try:
        t0 = time.monotonic()
        while not w.ready and time.monotonic() - t0 < 6:
            time.sleep(0.01)
        print(f"event watcher ready: {w.ready} ({time.monotonic() - t0:.2f} s)")
        cli = subprocess.Popen(["pw-cli"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, text=True)
        procs.append(cli)
        cli.stdin.write("create-node adapter { factory.name=support.null-audio-sink node.name=lwprobe_mic "
                        "media.class=Audio/Sink/Internal audio.position=[MONO] }\n")
        cli.stdin.flush()
        up = subprocess.Popen(["pw-record", "--raw", "--rate=16000", "--channels=1", "--format=s16", "-P",
                               '{ node.name = "bluez_output.FAKE.1" %s }' % PIN, "/dev/null"],
                              stderr=subprocess.DEVNULL)
        procs.append(up)
        time.sleep(1.2)
        before = {v for v in w.violations if "lwprobe_mic" in v}
        print("violations before the bad link:", sorted(before) or "none")
        threading.Thread(target=poller, daemon=True).start()
        time.sleep(0.3)
        link = subprocess.Popen(["pw-link", "-m", "lwprobe_mic:monitor_MONO", "bluez_output.FAKE.1:input_MONO"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(a.ms / 1000)
        link.terminate()
        link.wait()
        time.sleep(0.6)
        stop.set()
        caught = sorted(v for v in w.violations if "lwprobe_mic" in v)
        print(f"{a.ms:g} ms bad link: event watcher reported:", caught or "NOTHING")
        print("  50 Hz poller saw it:", bool(polled), "| event watcher gaps:", w.gaps)
        return 0 if caught and not before else 1
    finally:
        stop.set()
        w.close()
        for p in reversed(procs):
            if p.stdin:
                try:
                    p.stdin.close()
                except Exception:
                    pass
            p.terminate()
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()
        time.sleep(0.5)
        left = {str(p.get("node.name")) for p in lw.read_graph()[0].values()} & set(NAMES)
        print("bench nodes left:", sorted(left) or "none")


if __name__ == "__main__":
    sys.exit(main())
