"""The last calls, rebuilt from call events: one implementation, used by the service (status.recent_calls) and
by the local status page. A record keeps a direction, a result, a duration and one of three labels for the other
side; never a number or a name.
"""
import math
import threading
import time
from collections import deque

KEEP_CALLS = 5
MAX_OPEN = 20


def _int(v, lo=0, hi=None):          # hi=None: no upper bound (event counters only grow)
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v and (hi is None or v <= hi) else None


class CallLog:
    """The last calls, rebuilt from call events. Keeps a direction, a result, a
    duration and one of three labels for the other side; nothing else."""

    def __init__(self):
        self.lock = threading.Lock()         # feed runs on whichever thread emits an event; recent on a request thread
        self.cursor = 0
        self.open = {}                       # call_id -> record, calls not over yet
        self.done = deque(maxlen=KEEP_CALLS)
        self.done_at = deque(maxlen=KEEP_CALLS)      # when each finished call ended (event time), same order

    def reset(self):
        with self.lock:
            self.cursor, self.open = 0, {}
            self.done.clear()
            self.done_at.clear()

    def feed(self, ev):
        # Runs under the service lock on the hang-up path (EventBus.emit calls it): memory only here,
        # never file or socket work.
        with self.lock:
            self._feed(ev)

    def _feed(self, ev):
        self.cursor = max(self.cursor, _int(ev.get("seq")) or 0)
        typ, cid, t = ev.get("type"), ev.get("call_id"), ev.get("time")
        if not isinstance(cid, str) or not isinstance(t, (int, float)) or not math.isfinite(t):
            return
        rec = self.open.get(cid)
        if rec is not None and rec["direction"] == "out" and ev.get("ours") is True:
            self._label(rec, ev)
        if typ == "call.incoming":
            who = ("hidden" if ev.get("caller_hidden") else "owner" if ev.get("caller_is_owner")
                   else "allowlisted" if ev.get("caller_known") else "stranger")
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
            self._finish(cid, "released", 0, t)
        elif typ == "call.declined":
            self._finish(cid, "declined", 0, t)
        elif typ == "call.ended":
            if rec["active"] is not None:
                self._finish(cid, "completed" if rec["direction"] == "out" else "answered", max(0, t - rec["active"]), t)
            else:
                self._finish(cid, "no_answer" if rec["direction"] == "out" else "missed", 0, t)
        while len(self.open) > MAX_OPEN:
            self.open.pop(next(iter(self.open)))

    @staticmethod
    def _label(rec, ev):
        """to_owner (when the service says it) tells the owner's number from an allowlisted one. Never a number."""
        if ev.get("to_owner") is True:
            rec["who"] = "owner"
        elif ev.get("to_owner") is False:
            rec["who"] = "allowlisted"

    def _finish(self, cid, result, seconds, end=None):
        rec = self.open.pop(cid)
        self.done.appendleft({"direction": rec["direction"], "result": result,
                              "duration_s": _int(int(seconds), 0, 86400 * 3) or 0, "who": rec["who"]})
        self.done_at.appendleft(end if end is not None else time.time())

    def active_for(self, cid):
        with self.lock:
            rec = self.open.get(cid) if isinstance(cid, str) else None
            return rec["active"] if rec else None

    def recent(self, now=None, limit=KEEP_CALLS):
        """The finished calls, newest first, for status: no number, who as owner, allowlisted or unknown, and
        how long ago each ended."""
        now = time.time() if now is None else now
        out = []
        with self.lock:
            pairs = list(zip(self.done, self.done_at))[:limit]
        for rec, ended in pairs:
            who = rec["who"] if rec["who"] in ("owner", "allowlisted") else "unknown"
            out.append(dict(rec, who=who, age_s=max(0, int(now - ended))))
        return out
