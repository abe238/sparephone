"""Render the status page in a real browser for each state, from fixture JSON, and
check the visible text. Needs node and Playwright; skips with a message otherwise.

  NODE_PATH=<dir with node_modules/playwright> python3 -B tests/web/render_states.py OUTDIR

Serves the real page and server with a fake service behind them; never touches a
live service, a socket in use or Bluetooth."""
import json
import shutil
import time
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import client, statuspage  # noqa: E402

LIMITS = {"calls_per_hour": 4, "sms_per_hour": 10, "inbound_answer": "allowlist", "auto_answer": False}


def ev(seq, type_, cid, t, **kw):
    return dict({"seq": seq, "type": type_, "call_id": cid, "time": t}, **kw)


HISTORY = [
    ev(1, "call.dialing", "a", 1000, ours=True), ev(2, "call.active", "a", 1001), ev(3, "call.ended", "a", 1025),
    ev(4, "call.incoming", "b", 1100, caller_hidden=False, caller_is_owner=True), ev(5, "call.active", "b", 1101),
    ev(6, "call.ended", "b", 1163),
    ev(7, "call.incoming", "c", 1200, caller_hidden=False, caller_is_owner=False), ev(8, "call.declined", "c", 1201),
    ev(9, "call.incoming", "d", 1300, caller_hidden=True, caller_is_owner=False), ev(10, "call.declined", "d", 1301),
    ev(11, "call.dialing", "e", 1400, ours=True), ev(12, "call.ended", "e", 1430),
]


def status(**over):
    st = {"status": "ok", "link": {"telephony": True, "stopped_for_good": False, "attended_only": False},
          "call": None, "calls_left_this_hour": 3, "routing": {"ok": True}, "event_seq": 30}
    st.update(over)
    return st


STATES = {
    "idle": (status(), ["Connected", "No call right now", "3 of 4 this hour", "Routing ok", "Unattended allowed",
                        "Reachable from this machine only", "Coming later", "1:02", "Declined", "No answer",
                        "the owner", "stranger", "hidden"]),
    "on-call": (status(call={"call_id": "z", "direction": "incoming", "state": "active"}),
                ["Incoming call", "In progress, 1:2", "Connected"]),
    "stale": (status(), ["Stale: the last update was"]),
    "attended-only": (status(link={"telephony": True, "attended_only": True}), ["Attended only", "Connected"]),
    "disconnected": (status(link={"telephony": False}), ["Phone not connected"]),
    "service-down": (None, ["Service not reachable", "Start it"]),
}


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp())
    out.mkdir(parents=True, exist_ok=True)
    if not shutil.which("node"):
        print("SKIP: node not found")
        return 0
    failed = 0
    for name, (st, expected) in STATES.items():
        def request(op, args=None, timeout=0, _st=st):
            if _st is None:
                raise client.ServiceDown("sparephoned not reachable: refused")
            if op == "status":
                return _st
            live = [ev(20, "call.incoming", "z", time.time() - 90, caller_hidden=False, caller_is_owner=True),
                    ev(21, "call.active", "z", time.time() - 80)] if _st.get("call") else []
            for e in HISTORY + live:
                if e["seq"] > args["since"] and e["type"] in args["types"]:
                    return {"status": "ok", "event": e}
            return {"status": "timeout"}
        srv = statuspage.StatusServer((statuspage.HOST, 0), statuspage.Source(request=request, limits=lambda: dict(LIMITS)))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}/"
        r = subprocess.run(["node", str(Path(__file__).with_name("render_states.js")), url, name, str(out),
                            json.dumps(expected)], capture_output=True, text=True)
        print(f"{name}: {'ok' if r.returncode == 0 else 'FAILED'}", r.stdout.strip(), r.stderr.strip()[-500:])
        failed += r.returncode != 0
        srv.shutdown()
        srv.server_close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
