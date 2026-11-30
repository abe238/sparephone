#!/usr/bin/env python3
"""Read-only Bluetooth link facts for the phone, never printing its address.

Without root (default):
  connected      BlueZ Device1.Connected for the connected pairing
  hfp gateway    the hands-free gateway object exists on org.pipewire.Telephony
  card profile   PipeWire's card for the phone and its active profile
--watch N: sample every second for N seconds and print each change (a
hands-free drop shows as hfp gateway False or connected False): the STOP
signal of the measured test.

With root (--rssi, asks for the sudo password; nothing is changed):
  RSSI, TX power and max TX power of the live connection (btmgmt conn-info).
The user cannot read these: the kernel refuses conn-info without CAP_NET_ADMIN.

Usage: tests/link_quality.py [--watch 600] [--rssi]
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ADDR_RE = re.compile(r"([0-9A-Fa-f]{2}[:_]){5}[0-9A-Fa-f]{2}")


def redact(s):
    return ADDR_RE.sub("<addr>", s)


def phone():
    """(address, adapter index, connected) of the phone's pairing."""
    import dbus
    from sparephone.backend_dbus import pick_device
    om = dbus.Interface(dbus.SystemBus().get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    devs = {str(p): i["org.bluez.Device1"] for p, i in om.GetManagedObjects(timeout=3).items()
            if "org.bluez.Device1" in i}
    addr = pick_device(list(devs.values()))
    path, d = next((p, d) for p, d in devs.items() if str(d["Address"]) == addr)
    return addr, path.split("/")[3][3:], bool(d.get("Connected"))


def hfp_gateway():
    r = subprocess.run(["busctl", "--user", "call", "org.pipewire.Telephony", "/org/pipewire/Telephony",
                        "org.ofono.Manager", "GetModems"], capture_output=True, text=True, timeout=3)
    if r.returncode != 0:
        return None
    out = r.stdout.split()
    return len(out) > 1 and out[1] != "0"


def card_profile(addr):
    try:
        objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=3).stdout)
    except Exception:
        return "unreadable"
    for o in objs:
        if not str(o.get("type", "")).endswith(":Device"):
            continue
        p = (o.get("info") or {}).get("props") or {}
        if str(p.get("api.bluez5.address", "")).upper() == addr.upper():
            prof = ((o.get("info") or {}).get("params") or {}).get("Profile") or [{}]
            return str(prof[0].get("name", "?")) if prof else "?"
    return "no card"


def facts(addr):
    try:
        _, _, connected = phone()
    except Exception:
        connected = None
    return {"connected": connected, "hfp_gateway": hfp_gateway(), "card_profile": card_profile(addr)}


def rssi(addr, idx):
    r = subprocess.run(["sudo", "btmgmt", "--index", idx, "conn-info", "-t", "0", addr],
                       capture_output=True, text=True, timeout=60)
    text = redact(re.sub(r"\x1b\[[0-9;]*m", "", r.stdout + r.stderr)).strip()
    return r.returncode, text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", type=float)
    ap.add_argument("--rssi", action="store_true")
    a = ap.parse_args()
    try:
        addr, idx, _ = phone()
    except Exception as e:
        print(f"cannot find the phone's pairing: {type(e).__name__}")
        return 2
    print(f"{time.strftime('%T')} adapter hci{idx}; " + json.dumps(facts(addr)), flush=True)
    if a.rssi:
        rc, text = rssi(addr, idx)
        print(f"{time.strftime('%T')} conn-info (rc {rc}): {text}", flush=True)
    if a.watch:
        prev, end = None, time.monotonic() + a.watch
        try:
            while time.monotonic() < end:
                f = facts(addr)
                if f != prev:
                    drop = f["hfp_gateway"] is False or f["connected"] is False
                    print(f"{time.strftime('%T')} {'LINK DROP ' if drop and prev else ''}{json.dumps(f)}", flush=True)
                    prev = f
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
    sys.stdout.flush()
    os._exit(0)                    # skip dbus-python teardown at exit (it can crash)


if __name__ == "__main__":
    main()
