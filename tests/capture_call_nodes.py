#!/usr/bin/env python3
"""Read-only capture of everything PipeWire knows about the phone during a call:
the call-stream nodes, the phone's device and card, their ports and links, with
every property (addresses and numbers redacted). Run it while a call is up.

Usage: tests/capture_call_nodes.py [outfile]   (default: stdout)
"""
import json
import re
import subprocess
import sys

ADDR = re.compile(r"([0-9A-Fa-f]{2}[:_]){5}[0-9A-Fa-f]{2}")
NUM = re.compile(r"\+?\d{7,15}")


def redact(v):
    if isinstance(v, str):
        return NUM.sub("<num>", ADDR.sub("XX", v))
    if isinstance(v, dict):
        return {k: redact(x) for k, x in v.items()}
    if isinstance(v, list):
        return [redact(x) for x in v]
    return v


def main():
    objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, check=True, timeout=5).stdout)
    def props(o):
        return (o.get("info") or {}).get("props") or {}
    keep = {}
    for o in objs:
        p = props(o)
        t = str(o.get("type", ""))
        if (t.endswith(":Node") and (str(p.get("node.name", "")).startswith("bluez_")
                                     or p.get("node.name") in ("call_rx", "call_tx", "sparephone-tx"))) \
                or (t.endswith(":Device") and str(p.get("device.api", "")) == "bluez5"):
            keep[o["id"]] = o
    by_id = {o["id"]: o for o in objs}
    links = [o for o in objs if str(o.get("type", "")).endswith(":Link")
             and ((o.get("info") or {}).get("output-node-id") in keep
                  or (o.get("info") or {}).get("input-node-id") in keep)]
    for l in links:                                   # both ends of every kept link
        info = l.get("info") or {}
        keep[l["id"]] = l
        for k in ("output-node-id", "input-node-id", "output-port-id", "input-port-id"):
            if info.get(k) in by_id:
                keep[info[k]] = by_id[info[k]]
    for o in objs:                                    # ports of kept nodes, and the default metadata
        t = str(o.get("type", ""))
        if t.endswith(":Port") and props(o).get("node.id") in keep:
            keep[o["id"]] = o
        if t.endswith(":Metadata") and (o.get("props") or {}).get("metadata.name") == "default":
            keep[o["id"]] = o
    out = json.dumps(redact(list(keep.values())), indent=1, sort_keys=True)
    if len(sys.argv) > 1:
        with open(sys.argv[1], "w") as f:
            f.write(out)
        print(f"wrote {len(keep)} objects to {sys.argv[1]}")
    else:
        print(out)


if __name__ == "__main__":
    main()
