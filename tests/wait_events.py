#!/usr/bin/env python3
"""Runbook helper: waits on the service's events and status through its
control socket only (never the phone). Changes nothing.

  tests/wait_events.py --mark
      print the current event_seq (record it before a case)
  tests/wait_events.py call.greeted call.ended --since SEQ [--timeout 300]
      wait for EVERY listed type in turn after SEQ, in chunks of at most 50 s
      (the service caps one wait at 50 s and returns only the first match);
      prints each event as one JSON line; exit 0 when all came, 1 on timeout
  tests/wait_events.py --audio [--timeout 15]
      poll status until the owned call shows audio true (edges up, routing
      ready); exit 0 then, 1 on timeout or when no call is owned
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sparephone import client  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("types", nargs="*")
    ap.add_argument("--since", type=int)
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--mark", action="store_true")
    ap.add_argument("--audio", action="store_true")
    a = ap.parse_args()
    if a.mark:
        print(client.request("status")["event_seq"])
        return 0
    end = time.monotonic() + a.timeout
    if a.audio:
        while time.monotonic() < end:
            call = client.request("status").get("call") or {}
            if call.get("audio"):
                print(json.dumps({"audio": True, "state": call.get("state"), "at": time.strftime("%T")}))
                return 0
            time.sleep(0.2)
        print(json.dumps({"audio": False, "detail": "audio not up before the timeout"}))
        return 1
    since = a.since if a.since is not None else client.request("status")["event_seq"]
    for t in a.types:
        while True:
            left = end - time.monotonic()
            if left <= 0:
                print(json.dumps({"timeout": t, "since": since}))
                return 1
            r = client.request("wait_for_event", {"types": [t], "since": since, "timeout": min(50, left)})
            if r.get("cursor_expired"):             # the cursor is gone: carry on from the newest one
                since = r["event_seq"]
                continue
            if r.get("status") == "ok" and r.get("event"):     # an empty wait is ok with event null
                ev = r["event"]
                print(json.dumps(dict(ev, at=time.strftime("%T"))), flush=True)
                since = ev["seq"]
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())
