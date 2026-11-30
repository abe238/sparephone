"""Event bus with sequence numbers and a blocking wait with a timeout
(technique from agent-bluetooth's wait-with-match, MIT; rewritten)."""
import threading
import time
from collections import deque

TYPES = frozenset({"call.incoming", "call.dialing", "call.alerting", "call.active",
                   "call.ended", "call.greeted", "call.audio_failed", "call.foreign", "call.readopted", "call.declined", "call.waiting", "call.unclaimed", "audio.detached", "call.identity_changed", "call.released", "emergency.window", "audio.reattaching", "audio.relinked", "routing.unsafe", "routing.safe", "audio.level_unknown", "audio.ready", "sms.received", "sms.possibly_missed", "link.up", "link.down"})


class EventBus:
    def __init__(self, keep=500):
        self.cond = threading.Condition()
        self.events = deque(maxlen=keep)
        self.seq = 0

    def emit(self, type_, **fields):
        assert type_ in TYPES, type_
        with self.cond:
            self.seq += 1
            ev = {"seq": self.seq, "type": type_, "time": round(time.time(), 3)}
            ev.update(fields)
            self.events.append(ev)
            self.cond.notify_all()
            return ev

    def latest_seq(self):
        with self.cond:
            return self.seq

    def wait(self, types=None, since=None, timeout=30.0):
        """First event with seq > since whose type is in types. since=None means
        only events that arrive after this call."""
        types = set(types or TYPES)
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cond:
            if since is None:
                since = self.seq
            while True:
                for ev in self.events:
                    if ev["seq"] > since and ev["type"] in types:
                        return ev
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)
