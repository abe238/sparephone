"""A small local status page: read-only, loopback only, standard library only.

  python -m sparephone.statuspage [--port N]

It serves one page and one JSON endpoint. The JSON is built from an allowlist
of fields (see reduce_status), never by filtering the full status, so a field
added to the service later cannot reach the page by accident. It holds no
control: no route places a call, changes a setting or sends anything to the
phone, and only GET is accepted.

Ceilings, on purpose: the recent-call list is rebuilt from the service's event
buffer (500 events, lost when the service restarts), and the service is asked
at most once a second however many browsers are open. The list holds the
calls the service tracks as its own or as incoming: a second, waiting call is
not shown, and neither is a call the owner placed on the handset.
"""
import argparse
import base64
import hashlib
import hmac
import http.server
import json
import math
import re
import secrets
import socketserver
import sys
import threading
import time
from collections import deque
from pathlib import Path

from . import client, policy, statusrows

HOST = "127.0.0.1"                 # the only address this server binds; there is no option
DEFAULT_PORT = 8765
SERVICE_TIMEOUT = 2.0              # seconds for one request to the service
REFRESH_BUDGET = 4.0               # seconds for a whole refresh (status plus event drain)
CACHE_SECONDS = 1.0
ROWS_SECONDS = 30.0                # the Speech row probes a speech server: at most this often, however many browsers
MAX_DRAIN = 200                    # event requests per refresh; the rest waits for the next one
KEEP_CALLS = 5
MAX_OPEN = 20
HTML_PATH = Path(__file__).with_name("statuspage.html")
CALL_EVENTS = ["call.incoming", "call.dialing", "call.alerting", "call.active", "call.ended", "call.declined",
               "call.released"]

LINKS = ("connected", "disconnected", "stopped")
STATES = ("dialing", "alerting", "active", "incoming", "held", "waiting")
ANSWER_MODES = ("off", "allowlist", "any")


# ---------- the allowlisted view ----------

def _bool(v):
    return v if isinstance(v, bool) else None


def _int(v, lo=0, hi=None):          # hi=None: no upper bound (event counters only grow)
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v and (hi is None or v <= hi) else None


def _dict(v):
    return v if isinstance(v, dict) else {}


class CallLog:
    """The last calls, rebuilt from call events. Keeps a direction, a result, a
    duration and one of three labels for the other side; nothing else."""

    def __init__(self):
        self.cursor = 0
        self.open = {}                       # call_id -> record, calls not over yet
        self.done = deque(maxlen=KEEP_CALLS)

    def reset(self):
        self.cursor, self.open = 0, {}
        self.done.clear()

    def feed(self, ev):
        self.cursor = max(self.cursor, _int(ev.get("seq")) or 0)
        typ, cid, t = ev.get("type"), ev.get("call_id"), ev.get("time")
        if not isinstance(cid, str) or not isinstance(t, (int, float)) or not math.isfinite(t):
            return
        rec = self.open.get(cid)
        if rec is not None and rec["direction"] == "out" and ev.get("ours") is True:
            self._label(rec, ev)
        if typ == "call.incoming":
            who = ("hidden" if ev.get("caller_hidden") else "owner" if ev.get("caller_is_owner") else "stranger")
            if rec is None:
                rec = self.open[cid] = {"direction": "in", "start": t, "active": None}
            rec["who"] = who
        elif typ == "call.dialing":
            # Only calls the service placed. The owner's own handset calls are not ours to list.
            # The allowlist holds one number (the owner) until the owner decides otherwise.
            if ev.get("ours") is True and rec is None:
                rec = self.open[cid] = {"direction": "out", "start": t, "active": None, "who": "owner"}
                self._label(rec, ev)
        elif typ in ("call.alerting", "call.active") and rec is None and ev.get("ours") is True:
            # The service sends one dialing event only when the state changes, so a call it
            # placed can first be seen as alerting or active (or dialing with no number yet).
            rec = self.open[cid] = {"direction": "out", "start": t, "active": t if typ == "call.active" else None, "who": "owner"}
            self._label(rec, ev)
        elif rec is None:
            return
        elif typ == "call.active":
            # An inbound call counts as answered only if the agent answered it. The service released it, or
            # never took it, and a person picked up on the handset: call.active then carries ours=false.
            if rec["direction"] == "in" and ev.get("ours") is not True:
                return
            rec["active"] = t
        elif typ == "call.released":
            self._finish(cid, "released", 0)
        elif typ == "call.declined":
            self._finish(cid, "declined", 0)
        elif typ == "call.ended":
            if rec["active"] is not None:
                self._finish(cid, "completed" if rec["direction"] == "out" else "answered", max(0, t - rec["active"]))
            else:
                self._finish(cid, "no_answer" if rec["direction"] == "out" else "missed", 0)
        while len(self.open) > MAX_OPEN:
            self.open.pop(next(iter(self.open)))

    @staticmethod
    def _label(rec, ev):
        """to_owner (when the service says it) tells the owner's number from an allowlisted one. Never a number."""
        if ev.get("to_owner") is True:
            rec["who"] = "owner"
        elif ev.get("to_owner") is False:
            rec["who"] = "allowlisted"

    def _finish(self, cid, result, seconds):
        rec = self.open.pop(cid)
        self.done.appendleft({"direction": rec["direction"], "result": result,
                              "duration_s": _int(int(seconds), 0, 86400 * 3) or 0, "who": rec["who"]})

    def active_for(self, cid):
        rec = self.open.get(cid) if isinstance(cid, str) else None
        return rec["active"] if rec else None


def _duration(active_for_s, started, now):
    """How long the call has been active: the service's own active_for_s when it reports one, else from the
    call.active event the page saw."""
    if isinstance(active_for_s, (int, float)) and not isinstance(active_for_s, bool) \
            and math.isfinite(active_for_s) and active_for_s >= 0:
        return _int(int(active_for_s), 0, 86400 * 3)
    return _int(int(max(0, now - started)), 0, 86400 * 3) if started is not None else None


def reduce_status(status, calls, limits, now, rows=None):
    """The JSON the page gets. Every field is picked by name and checked for type
    and range; nothing is copied through. `status` is the service's status reply."""
    link = _dict(status.get("link"))
    if link.get("stopped_for_good") is True:
        link_state = "stopped"
    else:
        link_state = "connected" if link.get("telephony") is True else "disconnected"
    call = None
    c = status.get("call")
    if isinstance(c, dict):
        started = calls.active_for(c.get("call_id"))
        state = c.get("state")
        call = {"direction": "incoming" if c.get("direction") == "incoming" else "outgoing",
                "state": state if state in STATES else "unknown",
                "duration_s": _duration(c.get("active_for_s"), started, now)}
    limits = _dict(limits)
    answer = limits.get("inbound_answer")
    rows = _dict(rows)                           # what this machine adds: plain text written by statusrows, or null
    return {"reachable": True,
            "keep_awake": statusrows.keep_awake_text(status.get("keep_awake"), statusrows.os_name()),
            "debug": rows["debug"] if isinstance(rows.get("debug"), str) else None,
            "speech": rows["speech"] if isinstance(rows.get("speech"), str) else None,
            "link": link_state,
            "attended_only": _bool(link.get("attended_only")),
            "routing_ok": _bool(_dict(status.get("routing")).get("ok")),
            "call": call,
            "calls_left_this_hour": _int(status.get("calls_left_this_hour"), 0, 1000),
            "recent_calls": list(calls.done),
            "limits": {"calls_per_hour": _int(limits.get("calls_per_hour"), 0, 1000),
                       "sms_per_hour": _int(limits.get("sms_per_hour"), 0, 1000),
                       "inbound_answer": answer if answer in ANSWER_MODES else None,
                       "auto_answer": _bool(limits.get("auto_answer"))}}


def unreachable():
    return {"reachable": False}


def read_limits():
    """The numbers and modes from the owner's config, nothing else. The config
    holds the owner's number; it is never copied into the view."""
    cfg = policy.load_config()
    if not cfg.loaded:
        return {}
    return {"calls_per_hour": cfg.calls_per_hour, "sms_per_hour": cfg.sms_per_hour,
            "inbound_answer": cfg.inbound_answer, "auto_answer": cfg.auto_answer}


class Source:
    """Asks the service at most once a second and never hangs: every request has a
    short timeout and the whole refresh has a budget."""

    def __init__(self, request=client.request, limits=read_limits, clock=time.monotonic, rows=statusrows.page_rows):
        self.request, self.limits, self.clock, self.rows = request, limits, clock, rows
        self.rows_cached, self.rows_at = {}, None
        self.calls = CallLog()
        self.lock = threading.Lock()
        self.cached, self.cached_at = unreachable(), None
        self.boot_id = None

    def view(self):
        if not self.lock.acquire(timeout=REFRESH_BUDGET + 1):
            return unreachable()
        try:
            if self.cached_at is not None and self.clock() - self.cached_at < CACHE_SECONDS:
                return self.cached
            self.cached = self._refresh()
            self.cached_at = self.clock()
            return self.cached
        finally:
            self.lock.release()

    def _ask(self, op, args, deadline):
        left = deadline - self.clock()
        if left <= 0:
            raise client.ServiceDown("refresh budget used up")
        return self.request(op, args, timeout=min(SERVICE_TIMEOUT, left))

    def _refresh(self):
        deadline = self.clock() + REFRESH_BUDGET
        try:
            status = self._ask("status", {}, deadline)
            if not isinstance(status, dict) or status.get("status") != "ok":
                return unreachable()
            self._drain(status, deadline)
            limits = self._limits(status)
            return reduce_status(status, self.calls, limits, time.time(), self._rows())
        except (client.ServiceDown, OSError, ValueError):
            return unreachable()

    def _rows(self):
        if self.rows_at is None or self.clock() - self.rows_at >= ROWS_SECONDS:
            try:
                self.rows_cached = dict(self.rows())
            except Exception:
                self.rows_cached = {}
            self.rows_at = self.clock()
        return self.rows_cached

    def _limits(self, status):
        """calls_per_hour and sms_per_hour from status when the service reports them (with the inbound mode and
        auto_answer it always reports): then the owner's config file is not opened. Otherwise the config, as
        before, with whatever status did report laid over it."""
        got = {k: _int(status.get(k), 0, 1000) for k in ("calls_per_hour", "sms_per_hour")}
        if all(v is not None for v in got.values()):
            return dict(got, inbound_answer=status.get("inbound_answer"), auto_answer=status.get("auto_answer"))
        try:
            limits = dict(self.limits())
        except Exception:
            limits = {}
        limits.update({k: v for k, v in got.items() if v is not None})
        return limits

    def _restarted(self, status):
        """boot_id changes on every service start, so a restart is seen even when no browser was open across
        it. A service without boot_id falls back to event_seq going backwards (misses a restart that already
        passed the old cursor)."""
        boot = status.get("boot_id")                  # a string or a number: its type is not fixed yet
        if (isinstance(boot, str) and 0 < len(boot) <= 128) or (isinstance(boot, int) and not isinstance(boot, bool)):
            first_sight, previous = self.boot_id is None, self.boot_id
            self.boot_id = boot
            if not first_sight:
                return boot != previous
            # boot_id appeared just now (the service was upgraded, or this is the first look): the old rule still
            # applies for this one comparison, so a restart that brought boot_id with it is not missed.
        else:
            self.boot_id = None
        latest = _int(status.get("event_seq"))
        return latest is None or latest < self.calls.cursor

    def _drain(self, status, deadline):
        if self._restarted(status):
            self.calls.reset()
        try:
            for _ in range(MAX_DRAIN):
                r = self._ask("wait_for_event", {"types": CALL_EVENTS, "since": self.calls.cursor, "timeout": 0}, deadline)
                ev = r.get("event") if isinstance(r, dict) else None
                if not isinstance(ev, dict):
                    return
                self.calls.feed(ev)
        except (client.ServiceDown, OSError, ValueError):
            return                                               # keep what we have; status is still good


# ---------- the web layer ----------

def _page_parts():
    html = HTML_PATH.read_text(encoding="utf-8")
    def h(tag):
        body = re.search(rf"<{tag}>(.*?)</{tag}>", html, re.S).group(1)
        return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"
    csp = ("default-src 'none'; script-src " + h("script") + "; style-src " + h("style") +
           "; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return html, csp


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "sparephone-status"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    timeout = 5                      # a slow or stuck client cannot hold a thread

    def log_message(self, *a):       # no request log: nothing to leak, nothing to fill a disk
        pass

    def _send(self, code, body, ctype, extra=()):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _plain(self, code, text):
        self._send(code, text + "\n", "text/plain; charset=utf-8",
                   (("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"),))

    def _refuse_method(self):
        self._plain(405, "Only GET is accepted.")

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = do_TRACE = do_CONNECT = _refuse_method

    def do_GET(self):
        srv = self.server
        host = self.headers.get("Host", "")
        if host not in srv.allowed_hosts:
            return self._plain(403, "Forbidden host.")
        path = self.path.split("?", 1)[0]
        if path == "/":
            html = srv.page.replace("__TOKEN__", srv.token)
            return self._send(200, html, "text/html; charset=utf-8", (("Content-Security-Policy", srv.csp),))
        if path == "/api/status":
            sent = self.headers.get("X-Status-Token", "")
            if not hmac.compare_digest(sent.encode(), srv.token.encode()):
                return self._plain(403, "Missing or wrong token.")
            body = json.dumps(srv.source.view(), separators=(",", ":"))
            return self._send(200, body, "application/json",
                              (("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"),))
        self._plain(404, "Not found.")


class StatusServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, source=None):
        if address[0] != HOST:
            raise ValueError(f"the status page binds {HOST} only")
        super().__init__(address, Handler)
        port = self.server_address[1]
        self.allowed_hosts = {f"{HOST}:{port}", f"localhost:{port}"}
        self.token = secrets.token_urlsafe(32)
        self.page, self.csp = _page_parts()
        self.source = source or Source()


def serve(port=DEFAULT_PORT, source=None):
    srv = StatusServer((HOST, port), source)
    print(f"sparephone status page: http://localhost:{srv.server_address[1]}/  (this machine only; Ctrl-C to stop)",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def _add_port(p):
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port on {HOST} (default {DEFAULT_PORT})")


def register(subcommands):
    """Add `web` to an argparse subparsers object. Its parsed namespace gets a
    `func` that takes the namespace and returns an exit code."""
    p = subcommands.add_parser("web", help="open the read-only status page for this machine")
    _add_port(p)
    p.set_defaults(func=lambda a: serve(a.port))
    return p


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m sparephone.statuspage", description=__doc__.split("\n")[0])
    _add_port(p)
    a = p.parse_args(argv)
    return serve(a.port)


if __name__ == "__main__":
    sys.exit(main())
