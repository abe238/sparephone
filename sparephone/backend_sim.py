"""The simulated phone: a third backend that needs no phone, no Bluetooth and no keys.

Everything here is pretend. The real service (service.py, with its real rules) runs on top of it unchanged:
the allowlist, the hourly limits, the emergency-number refusal and the hidden message bodies are all decided by
the same code that decides them with a real phone. Only the phone is a stand-in.

It can never be mistaken for a real phone:

* link_status() carries "simulated": true (and so does routing_check() and pairing_status()), so `status`
  shows it under link.simulated.
* Every number is in the fictional range 555-0100 to 555-0199 (NANP's reserved block). A scenario naming any
  other number is refused when it loads, and the backend refuses to dial or text any other number.
* It is chosen only when asked for by name (SPAREPHONE_BACKEND=sim, or `sparephone demo`); see daemon.py.

The world is scripted by a scenario (a JSON file, format in docs/SIMULATED.md; DEFAULT_SCENARIO is the
deterministic one). Time can be sped up with `time_scale` (0.05 runs a scenario twenty times faster), with a
small floor under every visible state so the service's polling still sees each one.

The service's event bus has a fixed set of event types, so the far side's scripted lines cannot be new events:
they are text in `link.far_side_lines` of the status, in the log, and in `SimBackend.far_side_lines`.
"""
import copy
import heapq
import itertools
import json
import logging
import math
import os
import re
import socket
import struct
import threading
import time
from pathlib import Path

from . import envcompat, paths
from .policy import canonical
from .server import bind_private_unix, peer_uid
from .text import parse_bmessage_body
from .voicemail import FarTap, beep_pcm

log = logging.getLogger("sparephone")

NAME = "sim"
BANNER = "SIMULATED phone: no real phone, no Bluetooth, no carrier. Every number is fictional (555-01xx)."

# NANP reserves 555-0100 through 555-0199 for fiction. Nothing else is ever dialed, texted or accepted.
FICTIONAL = re.compile(r"^\+1[2-9]\d{2}55501\d{2}$")
BEHAVIORS = ("answer", "no_answer", "busy")
AUDIO_MODES = ("silence", "tone", "script")
MIN_VISIBLE = 0.3          # seconds, real time: the least any call state is held, so a poll sees it
DEFAULT_RING = {"answer": 3.0, "no_answer": 20.0, "busy": 1.0}
SAMPLE_RATE, FRAME_MS = 16000, 20
FRAME_BYTES = SAMPLE_RATE * 2 * FRAME_MS // 1000      # raw s16le, 16 kHz, mono, as the real audio sockets
TONES = frozenset("0123456789*#ABCD")
ISOLATION_VARS = ("SPAREPHONE_RUNTIME", "SPAREPHONE_CONFIG", "SPAREPHONE_STATE")    # each counts as set under either spelling
SCENARIO_VAR = "SPAREPHONE_SIM_SCENARIO"

OWNER, PHARMACY, TAXI, DENTIST, VERIFY, STRANGER = (
    "+12065550100", "+12065550142", "+12065550143", "+12065550144", "+12065550150", "+12065550199")

DEFAULT_SCENARIO = {
    "name": "default",
    "numbers": {
        OWNER: {"label": "Owner (simulated)", "dial": "answer", "ring_seconds": 2},
        PHARMACY: {"label": "Pharmacy (simulated)", "dial": "answer", "ring_seconds": 3,
                   "far_side": [{"at": 1, "say": "SIMULATED pharmacy: hello, how can I help?", "seconds": 2},
                                {"at": 4, "say": "SIMULATED pharmacy: your order is ready.", "seconds": 2}]},
        TAXI: {"label": "Taxi dispatch (simulated)", "dial": "busy"},
        DENTIST: {"label": "Dentist (simulated)", "dial": "no_answer", "ring_seconds": 12},
        VERIFY: {"label": "Verification line (simulated)", "dial": "no_answer"},
    },
    "audio": {"mode": "script", "tone_hz": 440},
    "events": [
        {"at": 10, "incoming_call": {"from": PHARMACY, "ring_seconds": 30}},
        {"at": 25, "text": {"from": PHARMACY, "body": "SIMULATED pharmacy: your order is ready for pickup."}},
    ],
    "triggers": [
        {"when": "text_sent_to", "number": VERIFY, "after_seconds": 3,
         "text": {"from": VERIFY, "body": "Your SIMULATED verification code is 482916. Do not share it."}},
        {"when": "manual", "name": "code", "after_seconds": 2,
         "text": {"from": VERIFY, "body": "Your SIMULATED verification code is 719304. Do not share it."}},
    ],
}


class ScenarioError(ValueError):
    pass


def _number(value, where):
    if not isinstance(value, str) or not FICTIONAL.match(value):
        raise ScenarioError(f"{where}: {value!r} is not a fictional number (+1 NXX 555 01XX)")
    return value


def _seconds(value, where, minimum=0.0):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value < minimum:
        raise ScenarioError(f"{where}: a number of seconds, at least {minimum:g}")
    return float(value)


def _text(value, where, limit=1000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ScenarioError(f"{where}: text of 1 to {limit} characters")
    return value


def _only(obj, allowed, where):
    if not isinstance(obj, dict):
        raise ScenarioError(f"{where}: an object")
    extra = sorted(set(obj) - set(allowed))
    if extra:
        raise ScenarioError(f"{where}: unknown keys {extra}; allowed {sorted(allowed)}")


def _incoming_text(obj, where):
    _only(obj, ("from", "body"), where)
    return {"from": _number(obj.get("from"), f"{where}.from"), "body": _text(obj.get("body"), f"{where}.body")}


def load_scenario(source=None):
    """A validated deep copy. `source` is None (the default scenario), a dict or a path to a JSON file.
    Anything unknown or outside the fictional range is refused, so a typo is an error, not a silent no-op."""
    if source is None:
        raw = copy.deepcopy(DEFAULT_SCENARIO)
    elif isinstance(source, dict):
        raw = copy.deepcopy(source)
    else:
        try:
            raw = json.loads(Path(source).read_text())
        except (OSError, ValueError) as e:
            raise ScenarioError(f"scenario file unreadable: {type(e).__name__}") from None
    _only(raw, ("name", "numbers", "audio", "events", "triggers"), "scenario")
    out = {"name": _text(raw.get("name", "custom"), "name", 60), "numbers": {}, "events": [], "triggers": []}
    numbers = raw.get("numbers", {})
    if not isinstance(numbers, dict):
        raise ScenarioError("numbers: an object keyed by number")
    for num, entry in numbers.items():
        _number(num, "numbers")
        _only(entry, ("label", "dial", "ring_seconds", "far_side", "hang_up_after"), f"numbers.{num}")
        dial = entry.get("dial", "no_answer")
        if dial not in BEHAVIORS:
            raise ScenarioError(f"numbers.{num}.dial: one of {list(BEHAVIORS)}")
        item = {"label": _text(entry.get("label", "contact"), f"numbers.{num}.label", 60), "dial": dial,
                "ring_seconds": _seconds(entry.get("ring_seconds", DEFAULT_RING[dial]), f"numbers.{num}.ring_seconds"),
                "far_side": [], "hang_up_after": None}
        if entry.get("hang_up_after") is not None:
            item["hang_up_after"] = _seconds(entry["hang_up_after"], f"numbers.{num}.hang_up_after")
        far = entry.get("far_side", [])
        if not isinstance(far, list):
            raise ScenarioError(f"numbers.{num}.far_side: a list")
        for i, line in enumerate(far):
            _only(line, ("at", "say", "seconds"), f"numbers.{num}.far_side[{i}]")
            item["far_side"].append({"at": _seconds(line.get("at"), f"numbers.{num}.far_side[{i}].at"),
                                     "say": _text(line.get("say"), f"numbers.{num}.far_side[{i}].say", 200),
                                     "seconds": _seconds(line.get("seconds", 2), f"numbers.{num}.far_side[{i}].seconds", 0.1)})
        out["numbers"][num] = item
    audio = raw.get("audio", {})
    _only(audio, ("mode", "tone_hz"), "audio")
    mode = audio.get("mode", "silence")
    if mode not in AUDIO_MODES:
        raise ScenarioError(f"audio.mode: one of {list(AUDIO_MODES)}")
    hz = _seconds(audio.get("tone_hz", 440), "audio.tone_hz", 50)
    if hz > 4000:
        raise ScenarioError("audio.tone_hz: 50 to 4000")
    out["audio"] = {"mode": mode, "tone_hz": hz}
    events = raw.get("events", [])
    if not isinstance(events, list):
        raise ScenarioError("events: a list")
    for i, ev in enumerate(events):
        where = f"events[{i}]"
        _only(ev, ("at", "incoming_call", "text"), where)
        item = {"at": _seconds(ev.get("at"), f"{where}.at")}
        if ("incoming_call" in ev) == ("text" in ev):
            raise ScenarioError(f"{where}: exactly one of incoming_call or text")
        if "incoming_call" in ev:
            call = ev["incoming_call"]
            _only(call, ("from", "ring_seconds", "hidden"), f"{where}.incoming_call")
            if call.get("hidden") is not None and not isinstance(call["hidden"], bool):
                raise ScenarioError(f"{where}.incoming_call.hidden: true or false")
            item["incoming_call"] = {"from": _number(call.get("from"), f"{where}.incoming_call.from"),
                                     "ring_seconds": _seconds(call.get("ring_seconds", 20), f"{where}.incoming_call.ring_seconds"),
                                     "hidden": bool(call.get("hidden", False))}
        else:
            item["text"] = _incoming_text(ev["text"], f"{where}.text")
        out["events"].append(item)
    triggers = raw.get("triggers", [])
    if not isinstance(triggers, list):
        raise ScenarioError("triggers: a list")
    for i, tr in enumerate(triggers):
        where = f"triggers[{i}]"
        _only(tr, ("when", "number", "name", "after_seconds", "text"), where)
        when = tr.get("when")
        if when == "text_sent_to":
            item = {"when": when, "number": _number(tr.get("number"), f"{where}.number")}
        elif when == "manual":
            item = {"when": when, "name": _text(tr.get("name"), f"{where}.name", 40)}
        else:
            raise ScenarioError(f"{where}.when: text_sent_to or manual")
        item["after_seconds"] = _seconds(tr.get("after_seconds", 3), f"{where}.after_seconds")
        item["text"] = _incoming_text(tr.get("text"), f"{where}.text")
        out["triggers"].append(item)
    return out


def require_isolation(environ=None):
    """Raises ValueError unless the runtime, config and state paths are all set explicitly. The daemon calls this
    before it touches anything, so a simulated daemon can never share a real service's socket, config or state."""
    environ = os.environ if environ is None else environ
    # the resolver's own rule (paths.py: presence, the new spelling first): a set-but-empty value is a path of "." there,
    # so it counts as missing here, whatever the other spelling says
    missing = [v for v in ISOLATION_VARS
               if not envcompat.get(v[len(envcompat.NEW_PREFIX):], environ, presence=True)]
    if missing:
        raise ValueError("SPAREPHONE_BACKEND=sim runs the SIMULATED phone and needs its own paths so it can "
                         f"never touch a real service's files; set {', '.join(missing)} "
                         "(or use `sparephone demo --keep-running`, which does it for you)")


def for_daemon(environ=None):
    environ = os.environ if environ is None else environ
    require_isolation(environ)
    backend = SimBackend(envcompat.get("SIM_SCENARIO", environ) or None)
    backend.start(timeline=True)
    return backend


class SimAudio:
    """The per-call audio handle. The same shape the real handles have (modules, prev_source, started,
    attached, relinks) plus the two audio sockets: far-side audio out (silence, a tone or tone bursts for the
    scripted lines) and an agent speech sink that counts what it receives."""

    def __init__(self, backend):
        self.backend = backend
        self.modules = []
        self.prev_source = None
        self.started = False
        self.attached = False
        self.stopping = threading.Event()
        self.dead = False
        self.relinks = 0
        self.tx_bytes = 0
        self.rx_frames = 0
        self.rx_clients = []
        self.taps = []                   # voicemail recorders (FarTap), fed by the pump, ended by stop()
        self.lock = threading.Lock()
        self.alock = threading.Lock()    # start and stop never interleave (as CallAudio.alock)
        self.servers, self.threads, self.socket_paths = [], [], []

    def start(self):
        """Binds the sockets and starts the threads; a no-op once stop() has begun."""
        with self.alock:
            if self.stopping.is_set() or self.started:
                return
            self._start()

    def _start(self):
        self.started = True
        rx, tx = paths.audio_rx_socket(), paths.audio_tx_socket()
        for path, serve in ((rx, self._serve_rx), (tx, self._serve_tx)):
            srv = bind_private_unix(path)
            srv.listen(2)
            srv.settimeout(0.2)
            self.servers.append(srv)
            self.socket_paths.append(path)
            self._thread(serve, srv)
        self._thread(self._pump)

    def _thread(self, fn, *args):
        t = threading.Thread(target=fn, args=args, daemon=True, name=f"sim-{fn.__name__.strip('_')}")
        t.start()
        self.threads.append(t)

    def _accept(self, srv):
        while not self.stopping.is_set():
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if peer_uid(c) != os.getuid():
                c.close()
                continue
            yield c

    def _serve_rx(self, srv):
        for c in self._accept(srv):
            c.setblocking(False)
            with self.lock:
                self.rx_clients.append(c)

    def _serve_tx(self, srv):
        for c in self._accept(srv):
            self._thread(self._drain_tx, c)

    def _drain_tx(self, c):
        c.settimeout(0.2)
        try:
            while not self.stopping.is_set():
                try:
                    data = c.recv(FRAME_BYTES * 4)
                except socket.timeout:
                    continue
                if not data:
                    return
                self.tx_bytes += len(data)
        except OSError:
            pass
        finally:
            c.close()

    def _pump(self):
        nxt, n = time.monotonic(), 0
        while not self.stopping.is_set():
            frame = self.backend.synth_frame(n)
            n += 1
            self.rx_frames = n
            with self.lock:
                for t in self.taps:
                    t.push(frame)
                for c in list(self.rx_clients):
                    try:
                        c.send(frame)            # a slow reader loses frames; never blocks the call
                    except BlockingIOError:
                        pass
                    except OSError:
                        self.rx_clients.remove(c)
                        c.close()
            nxt += FRAME_MS / 1000
            self.stopping.wait(max(0.0, nxt - time.monotonic()))

    def stop(self):
        with self.alock:
            self._stop()

    def far_tap(self):
        tap = FarTap(on_close=self._untap)
        with self.lock:
            if self.stopping.is_set():
                tap.end()
            else:
                self.taps.append(tap)
        return tap

    def _untap(self, tap):
        with self.lock:
            if tap in self.taps:
                self.taps.remove(tap)

    def _stop(self):
        self.stopping.set()
        with self.lock:
            for t in self.taps:
                t.end()
            self.taps.clear()
        for s in self.servers:
            try:
                s.close()
            except OSError:
                pass
        with self.lock:
            for c in self.rx_clients:
                try:
                    c.close()
                except OSError:
                    pass
            self.rx_clients = []
        for t in self.threads:
            t.join(1.0)
        for p in self.socket_paths:
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
        self.attached = False


class SimBackend:
    name = NAME
    simulated = True

    def __init__(self, scenario=None, *, time_scale=1.0, clock=time.monotonic):
        self.scenario = load_scenario(scenario)      # always validated, a dict or a file path or None
        if not (isinstance(time_scale, (int, float)) and 0 < time_scale <= 1000):
            raise ValueError("time_scale must be above 0")
        self.scale = float(time_scale)
        self._clock = clock
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._q, self._seq = [], itertools.count()
        self._calls = {}                 # path -> record; see _new_call
        self._call_n = 0
        self._msgs = {"inbox": [], "sent": []}
        self._msg_n = 0
        self._speaking_until = 0.0       # monotonic: a far-side line is being "spoken" until then
        self._handles = []
        self._thread = None
        self._closed = False
        self.far_side_lines = []         # {"text", "call", "simulated": true}
        self.agent_lines = []            # what the agent "said" through play_greeting
        self.tones_sent = []
        self.dialed = []
        self.push_outcome = "complete"   # a knob: "error" = the transfer failed after the push
        self.resets = 0
        log.info("%s Scenario %r.", BANNER, self.scenario["name"])

    # ----- the world's clock -----

    def start(self, timeline=False):
        """Starts the scheduler thread. With timeline=True the scenario's `events` begin counting from now."""
        with self._cv:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="sim-world")
                self._thread.start()
            if timeline:
                for ev in self.scenario["events"]:
                    if "incoming_call" in ev:
                        c = ev["incoming_call"]
                        self._later(ev["at"], self.ring, c["from"], c["ring_seconds"], c["hidden"])
                    else:
                        self._later(ev["at"], self.receive_text, ev["text"]["from"], ev["text"]["body"])

    def _later(self, seconds, fn, *args, floor=0.0):
        """Run fn(*args) `seconds` of scenario time from now (scaled), but never sooner than `floor` real seconds."""
        due = self._clock() + max(seconds * self.scale, floor)
        with self._cv:
            heapq.heappush(self._q, (due, next(self._seq), fn, args))
            self._cv.notify_all()

    def pump(self):
        """Runs everything now due. The scheduler thread calls this; tests with a fake clock call it directly."""
        while True:
            with self._cv:
                if not self._q or self._q[0][0] > self._clock():
                    return
                _due, _n, fn, args = heapq.heappop(self._q)
                try:
                    fn(*args)
                except Exception as e:                     # one bad callback never stops the world
                    log.error("sim world: %s: %s", type(e).__name__, e)

    def _run(self):
        while True:
            with self._cv:
                if self._closed:
                    return
                wait = 0.25 if not self._q else max(0.0, min(0.25, self._q[0][0] - self._clock()))
                if wait:
                    self._cv.wait(wait)
            self.pump()

    # ----- the scripted world, for the demo and for tests -----

    def _check_number(self, number):
        if not isinstance(number, str) or not FICTIONAL.match("+" + canonical(number)):
            raise RuntimeError("SIMULATED phone: refusing a number outside the fictional 555-01xx range")
        return "+" + canonical(number)

    def _contact(self, number):
        return self.scenario["numbers"].get(number)

    def _busy(self):
        return any(c["state"] in ("active", "held", "dialing", "alerting") for c in self._calls.values())

    def _new_call(self, state, number, direction):
        self._call_n += 1
        path = f"/sim/call{self._call_n}"
        self._calls[path] = {"path": path, "state": state, "number": number, "direction": direction,
                             "since": self._clock(), "id": self._call_n}
        return path

    def ring(self, number, ring_seconds=20, hidden=False):
        """A call comes in. `hidden` withholds the caller ID. It rings for ring_seconds, then the caller gives up."""
        number = self._check_number(number)
        with self._lock:
            state = "waiting" if self._busy() else "incoming"
            path = self._new_call(state, "" if hidden else number, "incoming")
            self._calls[path]["real_number"] = number
            self._later(ring_seconds, self._give_up, path, self._calls[path]["id"], floor=MIN_VISIBLE)
            log.info("sim: %s call from a fictional number", state)
            return path

    def _give_up(self, path, ident):
        c = self._calls.get(path)
        if c and c["id"] == ident and c["state"] in ("incoming", "waiting"):
            del self._calls[path]

    def receive_text(self, sender, body):
        sender = self._check_number(sender)
        with self._lock:
            return self._add_msg("inbox", sender, body)

    def trigger(self, name):
        """Fire every scenario trigger with {"when": "manual", "name": name}."""
        hit = [t for t in self.scenario["triggers"] if t["when"] == "manual" and t["name"] == name]
        for t in hit:
            self._later(t["after_seconds"], self.receive_text, t["text"]["from"], t["text"]["body"])
        return len(hit)

    def _add_msg(self, folder, sender, body):
        self._msg_n += 1
        msg = {"id": f"{self._msg_n:016x}", "timestamp": time.strftime("%Y%m%dT%H%M%S"), "sender": sender,
               "size": len(body.encode("utf-8")), "read": folder == "sent", "type": "SMS_GSM", "body": body,
               "n": self._msg_n}
        self._msgs[folder].append(msg)
        return msg["id"]

    # ----- call progress -----

    def _alert(self, path, ident, behavior, ring_s):
        c = self._calls.get(path)
        if not c or c["id"] != ident or c["state"] != "dialing":
            return
        c["state"] = "alerting"
        if behavior == "answer":
            self._later(ring_s, self._connect, path, ident, floor=MIN_VISIBLE)
        else:                            # busy or never answered: the network ends the attempt
            self._later(ring_s, self._drop, path, ident, floor=MIN_VISIBLE)

    def _drop(self, path, ident):
        c = self._calls.get(path)
        if c and c["id"] == ident:
            del self._calls[path]

    def _connect(self, path, ident):
        c = self._calls.get(path)
        if not c or c["id"] != ident or c["state"] not in ("alerting", "incoming"):
            return
        c["state"] = "active"
        contact = self._contact(c.get("real_number") or c["number"]) or {}
        for line in contact.get("far_side", []):
            self._later(line["at"], self._say, path, ident, line["say"], line["seconds"])
        if contact.get("hang_up_after") is not None:
            self._later(contact["hang_up_after"], self._drop, path, ident)

    def _say(self, path, ident, text, seconds):
        c = self._calls.get(path)
        if not c or c["id"] != ident or c["state"] != "active":
            return
        self.far_side_lines.append({"n": len(self.far_side_lines) + 1, "text": text, "call": path,
                                    "simulated": True})
        self._speaking_until = self._clock() + seconds * self.scale
        log.info("sim far side: %s", text)

    # ----- the backend interface -----

    def link_status(self):
        with self._lock:
            lines = [dict(x) for x in self.far_side_lines[-5:]]
        return {"telephony": True, "card": True, "obex": True, "map_session": True, "backend": NAME,
                "simulated": True, "note": BANNER, "scenario": self.scenario["name"], "far_side_lines": lines}

    def pairing_status(self):
        return {"agent_active": False, "pairable": False, "discoverable": False, "connectable": False,
                "simulated": True}

    def routing_check(self, call_active=False, handle=None, early=None):   # early: the Linux fast path's hook; unused here
        from sparephone.links import NO_STREAMS
        with self._lock:
            active = any(c["state"] == "active" for c in self._calls.values())
            closed = self._closed
        problems = [NO_STREAMS] if call_active and not active else []
        return {"ok": not problems and not closed, "violation": False, "call_streams": 2 if active else 0,
                "unpinned": [], "unrecognized": [], "bad_links": [], "bad_feeders": [], "default_bad": False,
                "problems": problems, "checked_at": time.time(), "rule_loaded": True, "simulated": True}

    def get_calls(self):
        from sparephone.service import CallsUnavailable
        with self._lock:
            if self._closed:
                raise CallsUnavailable("the simulated phone is closed")
            return [{"path": p, "state": c["state"], "number": c["number"]} for p, c in self._calls.items()]

    def dial(self, number):
        number = self._check_number(number)
        with self._lock:
            self.dialed.append(number)
            contact = self._contact(number) or {"dial": "no_answer", "ring_seconds": DEFAULT_RING["no_answer"]}
            path = self._new_call("dialing", number, "outgoing")
            ident = self._calls[path]["id"]
            self._later(0.5, self._alert, path, ident, contact["dial"], contact["ring_seconds"], floor=MIN_VISIBLE)

    def answer(self, path):
        with self._lock:
            c = self._calls.get(path)
            if not c or c["state"] != "incoming":
                raise RuntimeError("no ringing call at that path to answer")
            self._connect(path, c["id"])

    def answer_given_up(self, path):
        """The service released a call whose Answer was accepted. Nothing to do: the simulated phone keeps no
        claim (the same as backend_dbus), and the audio_stop that follows ends our audio."""

    def hangup(self, path):
        with self._lock:
            self._calls.pop(path, None)

    def hangup_all(self):
        with self._lock:
            self._calls.clear()

    def send_tone(self, digit):
        with self._lock:
            if digit not in TONES:
                raise RuntimeError("not a keypad tone")
            if not any(c["state"] == "active" for c in self._calls.values()):
                raise RuntimeError("no active call to send tones on")
            self.tones_sent.append(digit)

    # ----- call audio -----

    def audio_prepare(self):
        handle = SimAudio(self)
        with self._lock:
            self._handles.append(handle)
        return handle

    def audio_attach(self, handle, rep=None):
        if handle.stopping.is_set():
            return False
        with self._lock:
            active = any(c["state"] == "active" for c in self._calls.values())
        if not active:
            return False
        handle.start()
        if handle.stopping.is_set():
            return False
        handle.attached = True
        return True

    def audio_started(self, handle):
        return bool(handle.started)

    def audio_alive(self, handle):
        return not handle.dead

    def audio_keep_level(self, handle):
        pass

    def audio_flush(self, handle):
        return 0.0                       # nothing is ever queued

    def audio_stop(self, handle):
        handle.stop()

    def play_greeting(self, handle, text):
        """Returns pretend PCM so voicemail records here too: 0.06 s per character (about flite's pace), in 0.1 s
        steps of 60 ms tone and 40 ms quiet (about flite's voiced share)."""
        self.agent_lines.append(text)
        log.info("sim: the agent's greeting was spoken into a pretend call")
        step = beep_pcm(300, 0.06, 6000) + bytes(2 * int(SAMPLE_RATE * 0.04))
        return step * int(0.6 * len(text))

    def play_pcm(self, handle, pcm):
        log.info("sim: %.1f s of tone played into a pretend call", len(pcm) / (SAMPLE_RATE * 2))

    def audio_far_tap(self, handle):
        return handle.far_tap()

    def synth_frame(self, n):
        """One 20 ms frame of far-side audio: silence, a steady tone, or tone bursts while a scripted line is spoken."""
        mode = self.scenario["audio"]["mode"]
        speaking = mode == "tone" or (mode == "script" and self._clock() < self._speaking_until)
        if not speaking:
            return bytes(FRAME_BYTES)
        hz, per = self.scenario["audio"]["tone_hz"], FRAME_BYTES // 2
        start = n * per
        return struct.pack(f"<{per}h", *(int(6000 * math.sin(2 * math.pi * hz * (start + i) / SAMPLE_RATE))
                                         for i in range(per)))

    # ----- texts -----

    def map_list(self, folder, count):
        with self._lock:
            msgs = sorted(self._msgs.get(folder, []), key=lambda m: m["n"], reverse=True)[:count]
            return [{k: m[k] for k in ("id", "timestamp", "sender", "size", "read", "type")} for m in msgs]

    def map_get_body(self, mid):
        with self._lock:
            for folder in self._msgs.values():
                for m in folder:
                    if m["id"] == mid:
                        return m["body"]
        raise KeyError("unknown message id; list first")

    def map_push(self, bmsg, timeout):
        match = re.search(r"BEGIN:BENV\r?\nBEGIN:VCARD\r?\nVERSION:2\.1\r?\nN:\r?\nTEL:([^\r\n]*)", bmsg)
        try:
            to = self._check_number(match.group(1) if match else "")
        except RuntimeError as e:
            err = RuntimeError(str(e))
            err.before_push = True       # definitely not sent: safe to retry
            err.refusal_reason = "SIMULATED phone: only fictional 555-01xx numbers can be texted"
            raise err from None
        body = parse_bmessage_body(bmsg)
        with self._lock:
            self._add_msg("sent", "", body)
            for t in self.scenario["triggers"]:
                if t["when"] == "text_sent_to" and t["number"] == to:
                    self._later(t["after_seconds"], self.receive_text, t["text"]["from"], t["text"]["body"])
        return self.push_outcome

    def map_reset(self):
        self.resets += 1

    # ----- lifecycle -----

    def close(self):
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._cv.notify_all()
            handles, self._handles = self._handles, []
        for h in handles:
            h.stop()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(2.0)
