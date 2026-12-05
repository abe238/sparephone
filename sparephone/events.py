"""Event bus with sequence numbers and a blocking wait with a timeout
(technique from agent-bluetooth's wait-with-match, MIT; rewritten)."""
import threading
import time
from collections import deque

TYPES = frozenset({"call.incoming", "call.dialing", "call.alerting", "call.active",
                   "call.ended", "call.greeted", "call.audio_failed", "call.foreign", "call.readopted", "call.declined", "call.waiting", "call.unclaimed", "audio.detached", "call.identity_changed", "call.released", "emergency.window", "audio.reattaching", "audio.relinked", "routing.unsafe", "routing.safe", "audio.level_unknown", "audio.ready", "sms.received", "sms.forwarded", "sms.possibly_missed", "link.up", "link.down"})


class EventBus:
    def __init__(self, keep=500):
        self.cond = threading.Condition()
        self.events = deque(maxlen=keep)
        self.seq = 0
        self.on_emit = None            # called with each event, inside the lock (the call history feeds from it)

    def emit(self, type_, **fields):
        assert type_ in TYPES, type_
        with self.cond:
            self.seq += 1
            ev = {"seq": self.seq, "type": type_, "time": round(time.time(), 3)}
            ev.update(fields)
            self.events.append(ev)
            if self.on_emit is not None:
                try:
                    self.on_emit(ev)
                except Exception:
                    pass                # a listener never stops an event
            self.cond.notify_all()
            return ev

    def latest_seq(self):
        with self.cond:
            return self.seq

    def wait(self, types=None, since=None, timeout=30.0, call_id=None):
        """First event with seq > since whose type is in types (and, when call_id is given, that carries
        that call id). since=None means only events that arrive after this call. None on timeout."""
        return self.wait_cursor(types, since, timeout, call_id)[0]

    def wait_cursor(self, types=None, since=None, timeout=30.0, call_id=None):
        """(event, cursor, expired). `cursor` is read under the same lock as the search, so an event that
        lands right after a timeout has a sequence above it and a client that resumes there sees it.
        With an event it is that event's seq. `expired` is True when `since` cannot be honored: it is
        ahead of this bus (a longer-lived service before a restart) or events after it have been dropped
        from the buffer. Then no event is returned and the cursor is the newest one: the client must
        re-read the state it cares about and resume from the cursor."""
        types = set(types or TYPES)
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cond:
            if since is None:
                since = self.seq
            oldest = self.events[0]["seq"] if self.events else self.seq + 1
            if since == 0:                 # "from the beginning" is the oldest event still buffered, never an expiry
                since = oldest - 1
            if since > self.seq or since + 1 < oldest:
                return None, self.seq, True
            while True:
                for ev in self.events:
                    if ev["seq"] > since and ev["type"] in types and (call_id is None or ev.get("call_id") == call_id):
                        return ev, ev["seq"], False
                left = deadline - time.monotonic()
                if left <= 0:
                    return None, self.seq, False
                self.cond.wait(left)
