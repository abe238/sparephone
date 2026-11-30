"""phonectl: a small CLI for the control socket.

  phonectl status
  phonectl init-config            # asks for the owner's number on the terminal
  phonectl dial [owner] --call-id ID
  phonectl hangup | answer | dtmf DIGITS
  phonectl sms-send --request-id ID TEXT        (to the owner)
  phonectl sms-read [--count N]                 (metadata only)
  phonectl wait [TYPE ...] [--timeout S]
"""
import argparse
import getpass
import json
import sys

from . import client, paths, policy


def main(argv=None):
    p = argparse.ArgumentParser(prog="phonectl")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("init-config")
    d = sub.add_parser("dial")
    d.add_argument("to", nargs="?", default="owner")
    d.add_argument("--call-id", required=True)
    sub.add_parser("hangup")
    sub.add_parser("answer")
    sub.add_parser("flush", help="drop queued speech on the call (the caller started talking)")
    t = sub.add_parser("dtmf")
    t.add_argument("digits")
    s = sub.add_parser("sms-send")
    s.add_argument("text")
    s.add_argument("--request-id", required=True)
    s.add_argument("--to", default="owner")
    r = sub.add_parser("sms-read")
    r.add_argument("--count", type=int, default=5)
    r.add_argument("--folder", default="inbox")
    w = sub.add_parser("wait")
    w.add_argument("types", nargs="*")
    w.add_argument("--timeout", type=float, default=30)
    w.add_argument("--since", type=int, default=None, help="event seq to wait after (no missed events)")
    a = p.parse_args(argv)

    if a.cmd == "init-config":
        path = paths.config_file()
        if not sys.stdin.isatty():
            print("init-config must be run on a terminal", file=sys.stderr)
            return 2
        number = getpass.getpass("Owner's number in E.164 (+1...), not echoed: ")
        try:
            policy.write_config(path, number)
        except policy.PolicyError as e:
            print(f"rejected: {e.rule}", file=sys.stderr)
            return 2
        print(f"wrote {path} (mode 0600, allowlist = owner only, inbound answering off)")
        return 0

    op, args = {
        "status": ("status", {}),
        "dial": ("dial", {"to": a.to, "call_id": a.call_id}) if a.cmd == "dial" else None,
        "hangup": ("hangup", {}),
        "answer": ("answer", {}),
        "dtmf": ("send_dtmf", {"digits": getattr(a, "digits", None)}),
        "flush": ("audio_flush", {}),
        "sms-send": ("send_sms", {"to": getattr(a, "to", "owner"), "text": getattr(a, "text", None),
                                  "request_id": getattr(a, "request_id", None)}),
        "sms-read": ("read_sms", {"folder": getattr(a, "folder", "inbox"), "count": getattr(a, "count", 5)}),
        "wait": ("wait_for_event", {"types": getattr(a, "types", None) or None,
                                    "timeout": getattr(a, "timeout", 30),
                                    "since": getattr(a, "since", None)}),
    }[a.cmd]
    try:
        res = client.request(op, args)
    except client.ServiceDown as e:
        print(json.dumps({"status": "unavailable", "detail": str(e)}))
        return 3
    print(json.dumps(res, indent=2))
    return 0 if res.get("status") in ("ok", "sent") else 1


if __name__ == "__main__":
    sys.exit(main())
