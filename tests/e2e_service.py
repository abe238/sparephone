#!/usr/bin/env python3
"""End-to-end check against the running sparephoned: dial the owner, wait for
the answer and audio, send DTMF, hang up, confirm a repeated call_id does not
redial, then (optionally) send one text.

This places a real call. It refuses to run without --owner-go-ahead, which
means the owner said yes to THIS run and is ready to answer.

Usage: tests/e2e_service.py --owner-go-ahead [--sms]
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sparephone import client  # noqa: E402


def step(name, ok, detail=""):
    print(f"{time.strftime('%T')} {'PASS' if ok else 'FAIL'} {name} {detail}".rstrip())
    return ok


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--owner-go-ahead", action="store_true", help="the owner approved this call now")
    p.add_argument("--sms", action="store_true", help="also send one test text to the owner")
    a = p.parse_args()
    if not a.owner_go_ahead:
        print("refusing: this dials the owner. Ask first, then pass --owner-go-ahead.")
        return 2
    st = client.request("status")
    if not step("service up and phone linked", st["status"] == "ok" and st["link"]["telephony"]
                and st["config_loaded"], str(st.get("link"))):
        return 1
    since = st["event_seq"]
    cid = f"e2e-{int(time.time())}"
    ok = True
    r = client.request("dial", {"to": "owner", "call_id": cid})
    ok &= step("dial", r["status"] == "ok", r["status"])
    ev = None
    end = time.time() + 75
    while r["status"] == "ok" and time.time() < end:
        w = client.request("wait_for_event", {"types": ["audio.ready", "call.ended"], "since": since, "timeout": 30})
        if w["status"] == "ok" and w.get("event"):
            ev = w["event"]
            break
    ok &= step("answered with audio", bool(ev) and ev["type"] == "audio.ready", ev and ev["type"] or "timeout")
    if ev and ev["type"] == "audio.ready":
        d = client.request("send_dtmf", {"digits": "123"})
        ok &= step("dtmf 123", d["status"] == "ok" and d.get("digits_sent") == 3, d["status"])
        time.sleep(3)
    h = client.request("hangup")
    ok &= step("hangup confirmed", h["status"] == "ok" and h.get("hangup_confirmed"), h["status"])
    dup = client.request("dial", {"to": "owner", "call_id": cid})
    ok &= step("repeat call_id does not redial", dup["status"] == "duplicate", dup["status"])
    if a.sms:
        rid = f"e2e-{int(time.time())}"
        s = client.request("send_sms", {"to": "owner", "text": "sparephone e2e test", "request_id": rid})
        ok &= step("sms sent (accepted by phone)", s["status"] == "ok" and s.get("sent") is True, s["status"])
        s2 = client.request("send_sms", {"to": "owner", "text": "sparephone e2e test", "request_id": rid})
        ok &= step("repeat request_id does not resend", s2["status"] == "duplicate", s2["status"])
    print("ask the owner: heard 3 tones? call ended by itself?" + (" exactly one text?" if a.sms else ""))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
