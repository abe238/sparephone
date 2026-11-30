#!/usr/bin/env python3
"""Read-only: every 100 ms, list the phone's calls and print each change: the
call's object path, its state, and the SHAPE of its number (never the number):
empty, +1 and 10 digits, 10 digits, 11 digits starting 1, 011/00 international,
short (6 digits or fewer), or other. Settles "what does the phone report on
first sighting" and "are call paths reused". Changes nothing.

Usage: tests/getcalls_log.py [--seconds 600]   (Ctrl-C to stop)
"""
import argparse
import re
import subprocess
import sys
import time


def shape(n):
    d = re.sub(r"[^\d+]", "", n or "")
    if not d:
        return "empty"
    if re.fullmatch(r"\+1\d{10}", d):
        return "+1 and 10 digits"
    if re.fullmatch(r"\d{10}", d):
        return "10 digits"
    if re.fullmatch(r"1\d{10}", d):
        return "11 digits starting 1"
    if d.startswith(("011", "00")):
        return "011/00 international"
    if len(d.lstrip("+")) <= 6:
        return "short"
    return f"other ({len(d)} chars)"


def calls():
    """{path: (state, shape)} or None if unreadable."""
    r = subprocess.run(["busctl", "--user", "--json=short", "call", "org.pipewire.Telephony",
                        "/org/pipewire/Telephony/ag1", "org.ofono.VoiceCallManager", "GetCalls"],
                       capture_output=True, text=True, timeout=2)
    if r.returncode != 0:
        return None
    import json
    out = {}
    # GetCalls is a{oa{sv}}: a dict keyed by call path (iterating it as pairs
    # broke every read the moment a call was up; found during a live call).
    for path, props in json.loads(r.stdout)["data"][0].items():
        st = props.get("State", {}).get("data", "")
        num = props.get("LineIdentification", {}).get("data", "")
        out[path] = (st, shape(num))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=600)
    a = ap.parse_args()
    prev, unreadable, end = {}, False, time.monotonic() + a.seconds
    print(f"{time.strftime('%T')} watching GetCalls every 100 ms (read-only)", flush=True)
    try:
        while time.monotonic() < end:
            try:
                cur = calls()
            except Exception:
                cur = None
            if cur is None:
                if not unreadable:
                    print(f"{time.strftime('%T')} GetCalls unreadable", flush=True)
                unreadable = True
            else:
                if unreadable:
                    print(f"{time.strftime('%T')} GetCalls readable again", flush=True)
                unreadable = False
                for p, v in cur.items():
                    if prev.get(p) != v:
                        tag = "NEW" if p not in prev else "changed"
                        print(f"{time.strftime('%T')} {tag} {p} state={v[0]} number={v[1]}", flush=True)
                for p in prev:
                    if p not in cur:
                        print(f"{time.strftime('%T')} gone {p}", flush=True)
                prev = cur
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
