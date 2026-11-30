#!/usr/bin/env python3
"""Measured test, case 1 (outgoing), driven through the service only.

Dials the owner (refuses without --owner-go-ahead), waits for audio.ready,
plays TEN numbered-by-position beeps through audio-tx.sock (the service's
player path, which SendTones does not use), then sends DTMF 123, waits, hangs
up, and checks a repeated call_id does not redial. Meanwhile a reader on
audio-rx.sock counts the far side's 20 ms frames against the time it was
connected, the longest gap between reads, and the peak level.

Usage: tests/measured_case1.py --owner-go-ahead [--call-id ID]
"""
import argparse
import array
import json
import math
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sparephone import client, paths  # noqa: E402

RATE = 16000


def step(name, ok, detail=""):
    print(f"{time.strftime('%T')} {'PASS' if ok else 'FAIL'} {name} {detail}".rstrip(), flush=True)
    return ok


def beeps(n=10, on=0.25, off=0.55, freq=1000, amp=14000):
    one = array.array("h", [int(amp * math.sin(2 * math.pi * freq * i / RATE)) for i in range(int(RATE * on))])
    gap = array.array("h", bytes(int(RATE * off) * 2))
    pcm = array.array("h")
    pcm.extend(gap)
    for _ in range(n):
        pcm.extend(one)
        pcm.extend(gap)
    return pcm.tobytes()


class RxReader(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.stop, self.bytes, self.peak, self.max_gap = threading.Event(), 0, 0, 0.0
        self.t0 = self.t1 = None

    def run(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(paths.audio_rx_socket()))
        s.settimeout(0.5)
        self.t0 = last = time.monotonic()
        while not self.stop.is_set():
            try:
                b = s.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not b:
                break
            now = time.monotonic()
            self.max_gap = max(self.max_gap, now - last)
            last = now
            self.bytes += len(b)
            a = array.array("h")
            a.frombytes(b[: len(b) // 2 * 2])
            self.peak = max(self.peak, max((abs(x) for x in a), default=0))
        self.t1 = time.monotonic()
        s.close()

    def summary(self):
        dur = (self.t1 or time.monotonic()) - (self.t0 or time.monotonic())
        frames = self.bytes / 640
        expected = dur / 0.02
        return {"connected_s": round(dur, 2), "frames": int(frames), "expected_frames": int(expected),
                "ratio": round(frames / expected, 3) if expected else None,
                "longest_gap_ms": round(self.max_gap * 1000), "peak": self.peak}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner-go-ahead", action="store_true")
    ap.add_argument("--call-id")
    a = ap.parse_args()
    if not a.owner_go_ahead:
        print("refusing: this dials the owner. Ask first, then pass --owner-go-ahead.")
        return 2
    st = client.request("status")
    since = st["event_seq"]
    cid = a.call_id or f"c1-{int(time.time())}"
    ok = step("service up, routing ok", st["status"] == "ok" and (st.get("routing") or {}).get("ok"),
              f"calls_left {st.get('calls_left_this_hour')}")
    r = client.request("dial", {"to": "owner", "call_id": cid})
    ok &= step("dial", r["status"] == "ok", json.dumps({k: r.get(k) for k in ("status", "state", "detail")}))
    ev = None
    end = time.time() + 75
    while r["status"] == "ok" and time.time() < end:
        w = client.request("wait_for_event", {"types": ["audio.ready", "call.ended", "call.audio_failed"],
                                              "since": since, "timeout": 30})
        if w["status"] == "ok" and w.get("event"):
            ev = w["event"]
            break
    ok &= step("answered with audio", bool(ev) and ev["type"] == "audio.ready", ev and ev["type"] or "timeout")
    rx = None
    if ev and ev["type"] == "audio.ready":
        rx = RxReader()
        rx.start()
        time.sleep(1.0)
        pcm = beeps()
        t = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        t.connect(str(paths.audio_tx_socket()))
        t0 = time.monotonic()
        for i in range(0, len(pcm), 640):                 # real-time pacing, as a speech client would
            t.sendall(pcm[i:i + 640])
            time.sleep(max(0.0, t0 + (i + 640) / (RATE * 2) - time.monotonic()))
        t.close()
        step("10 beeps written to audio-tx.sock", True, f"{len(pcm) / (RATE * 2):.1f} s of audio")
        time.sleep(1.5)                                   # let them play out
        d = client.request("send_dtmf", {"digits": "123"})
        ok &= step("dtmf 123", d["status"] == "ok" and d.get("digits_sent") == 3, d["status"])
        time.sleep(10)                                    # the owner speaks here (4 s cut him off)
    h = client.request("hangup")
    ok &= step("hangup confirmed", h["status"] == "ok" and h.get("hangup_confirmed"), h["status"])
    if rx:
        rx.stop.set()
        rx.join(2)
        s = rx.summary()
        cont = s["ratio"] is not None and s["ratio"] >= 0.95 and s["longest_gap_ms"] < 500
        ok &= step("far side continuous (frames vs time, longest gap)", cont, json.dumps(s))
    dup = client.request("dial", {"to": "owner", "call_id": cid})
    ok &= step("repeat call_id does not redial", dup["status"] == "duplicate", dup["status"])
    print("ask the owner: how many beeps (expect 10)? how many keypad tones (expect 3)? anything else heard?")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
