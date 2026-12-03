"""A fake phone backend for unit tests. Numbers here are fictional (555)."""
import contextlib
import os
import tempfile
import threading
from unittest import mock

OWNER = "+12065550100"
STRANGER = "+12065550199"


def speechlike(seconds, voiced=0.6):
    """Pretend rendered speech, 16 kHz mono s16le: 0.1 s steps of a 300 Hz tone (`voiced` of each step) then quiet.
    Real flite is about 0.061 s a character in all, 58 to 65 percent of it voiced (20 ms frames at RMS 500 or more)."""
    import array
    import math
    on = int(1600 * voiced)
    step = array.array("h", (int(6000 * math.sin(2 * math.pi * 300 * i / 16000)) if i < on else 0
                             for i in range(1600))).tobytes()
    return (step * (int(seconds * 10) + 1))[:2 * int(16000 * seconds)]


@contextlib.contextmanager
def configured_phone_name(name):
    """The phone's Bluetooth name comes from the config file (policy.phone_name); a test that finds a phone by name
    points SPAREPHONE_CONFIG at a temp config that says which."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "config.toml")
        with open(path, "w") as f:
            f.write(f'phone_name = "{name}"\n')
        with mock.patch.dict(os.environ, {"SPAREPHONE_CONFIG": path}):
            yield


class FakeAudio:
    def __init__(self):
        self.modules = [101, 102]


class FakeBackend:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = {}            # path -> {"state", "number"}
        self.n = 0
        self.log = []              # actions taken, in order
        self.timeline = []         # procs, hang-up requests and mutes in one order (the order tests read it)
        self.procs = []            # the subprocesses the real backend would start (pw-dump, pactl, pw-link -d), in order
        self.hangup_fails = False
        self.push_outcome = "complete"
        self.inbox = []
        self.map_down = False
        self.resets = 0
        self.dial_creates_call = True
        self.dial_delay = 0.1
        self.answer_no_effect = False
        self.hangup_noop = False
        self.chaos = None                              # dict of failure rates for soak tests
        import random
        self.rng = random.Random(0)
        self.rng_calls, self.rng_order, self.rng_hangup = random.Random(1), random.Random(2), random.Random(3)
        self.audio_stopped_while_owned = False         # set by the soak test's checker
        self.dial_raises = None
        self.answer_raises = None
        self.calls_fail = False
        self.prepare_raises = None
        self.attach_raises = None
        self.attach_ready = True
        # ----- the microphone rule -----
        self.foreign_links = []            # ids of links from a room source into the uplink
        self.link_seq = 9000
        self.removed_links = []            # every link id the service removed, in order
        self.mic_relinks = False           # a hostile linker: the mic link is made again at each routing check
        self.relink_at_once = False        # a faster linker: made again right after each removal
        self.remove_fails = False          # pw-link -d does nothing
        self.graph_unreadable = False      # pw-dump fails: every graph read says so
        self.uplink_unidentified = False   # e.g. two SCO sinks: the report names no uplink node
        self.pin_node = None               # one node id for every call, as when the phone keeps one audio link
        self.muted_serials = set()         # serials of uplink nodes that are muted (a mute dies with its node)
        self.mute_fails = False            # wpctl set-mute does nothing, on
        self.unmute_fails = False          # ... and off
        self.readback_fails = False        # the mute takes but the read-back says nothing
        self.mute_unreadable = False       # the node shows no mute value (probe and report)
        self.on_graph_read = None          # hook run inside every routing_check (between two call-list reads)
        self.on_mute = None                # hook run right after a mute took effect
        # ----- voicemail -----
        self.taps = []                     # every far-side tap handed out (sparephone.voicemail.FarTap)
        self.on_far_tap = None             # hook given each new tap: a test feeds it far-side audio from there
        self.greeting_pcm = None           # what play_greeting reports it played (None: made from the text's length)

    # test helpers
    def ring(self, number):
        with self.lock:
            self.n += 1
            path = f"/fake/call{self.n}"
            self.calls[path] = {"state": "incoming", "number": number}
            return path

    def set_state(self, path, state):
        with self.lock:
            self.calls[path]["state"] = state

    def drop(self, path):
        with self.lock:
            self.calls.pop(path, None)

    # backend interface
    def link_status(self):
        return {"telephony": True, "card": True, "obex": True, "map_session": True}

    def get_calls(self):
        from sparephone.service import CallsUnavailable
        if self.calls_fail or (self.chaos and self.rng_calls.random() < self.chaos.get("getcalls_fail", 0)):
            raise CallsUnavailable("GetCalls failed")
        with self.lock:
            out = [dict(c, path=p) for p, c in self.calls.items()]
        if self.chaos:
            self.rng_order.shuffle(out)                 # reordering
        return out

    def dial(self, number):
        self.log.append(("dial", number))
        if self.dial_creates_call:
            def create():
                path = self.ring(number)
                self.set_state(path, "dialing")
            if self.dial_delay:
                # Like the real phone: the call shows up in GetCalls a poll or two later.
                threading.Timer(self.dial_delay, create).start()
            else:
                create()
        if getattr(self, "dial_block", 0):
            __import__("time").sleep(self.dial_block)   # like NoReply: the reply comes late
        if self.dial_raises:
            raise self.dial_raises

    def answer(self, path):
        self.log.append(("answer", path))
        if not self.answer_no_effect:
            self.set_state(path, "active")
        if getattr(self, "answer_block", 0):
            __import__("time").sleep(self.answer_block)
        if self.answer_raises:
            raise self.answer_raises

    def answer_given_up(self, path):
        self.log.append(("answer_given_up", path))
        if getattr(self, "given_up_raises", None):
            raise self.given_up_raises

    def hangup(self, path):
        self.log.append(("hangup", path))
        self.timeline.append("hangup")
        if getattr(self, "hangup_block", 0):
            __import__("time").sleep(self.hangup_block)   # a slow per-call Hangup
            if getattr(self, "during_hangup", None):
                self.during_hangup()
        if self.hangup_fails:
            raise RuntimeError("per-call hangup unsupported")
        if self.hangup_noop or (self.chaos and self.rng_hangup.random() < self.chaos.get("hangup_noop", 0)):
            return
        self.drop(path)

    def hangup_all(self):
        self.log.append(("hangup_all",))
        with self.lock:
            self.calls.clear()

    def send_tone(self, d):
        self.log.append(("tone", d))
        if getattr(self, "tone_raises", None):
            raise self.tone_raises

    def audio_prepare(self):
        self.log.append(("audio_prepare",))
        if self.prepare_raises:
            raise self.prepare_raises
        return FakeAudio()

    # ----- a tiny link graph for the call's uplink (design D) -----
    # graph_state: "pinned" (uplink fed by call_tx), "mic" (the bad state: the
    # laptop mic feeds the uplink), "unlinked" (stream waiting, target missing).
    # "mic" is what the other program WANTS; whether its link exists right now is
    # foreign_links (the service may have removed it; mic_relinks makes it again).
    @property
    def graph_state(self):
        return getattr(self, "_graph_state", "pinned")

    @graph_state.setter
    def graph_state(self, value):
        self._graph_state = value
        self.foreign_links = [self._new_link()] if value == "mic" else []

    def _new_link(self):
        self.link_seq += 1
        return self.link_seq

    def _streams(self):
        with self.lock:
            return bool(self.calls) or getattr(self, "streams_before_call", False)

    def uplink_node(self):
        """The id of the phone's uplink node, or None without call streams."""
        if not self._streams():
            self._gen = None
            return None
        if getattr(self, "_gen", None) is None:
            self._gen = self.n                       # a new node for each time the phone opens its audio link
        return self.pin_node if self.pin_node is not None else 500 + self._gen

    def uplink_serial(self):
        """Ids are reused; the serial is not. One per audio link unless the node is pinned."""
        self.uplink_node()
        return 7000 if self.pin_node is not None else 7000 + (getattr(self, "_gen", None) or 0)

    def _gc_mutes(self):
        """A mute is a property of the node: it goes when the node goes."""
        live = self.uplink_serial() if self.uplink_node() is not None else None
        self.muted_serials &= {live}

    def audible(self):
        """Does the far side hear the room right now? Only if a room source is
        linked to the uplink AND the uplink is not muted."""
        self._gc_mutes()
        node = self.uplink_node()
        return node is not None and bool(self.foreign_links) and self.uplink_serial() not in self.muted_serials

    def uplink_unmute_all(self):
        """links.unmute_all_uplinks: every uplink of the phone unmuted, read back."""
        self.log.append(("uplink_unmute_all",))
        if self.graph_unreadable or getattr(self, "sweep_fails", False):
            return "unknown"
        self.muted_serials.clear()
        return "clear"

    def uplink_probe(self, serial):
        self.log.append(("uplink_probe", serial))
        forced = getattr(self, "probe_script", None)
        if forced:
            return forced.pop(0)               # a graph read that lags or lies, once each
        if self.graph_unreadable:
            return "unknown"
        self._gc_mutes()
        if self.uplink_node() is None or self.uplink_serial() != serial:
            return "absent"
        if self.mute_unreadable:
            return "unknown"
        return "muted" if serial in self.muted_serials else "unmuted"

    def uplink_set_mute(self, serial, on):
        """True only when the read-back shows the wanted state on that node."""
        self.log.append(("uplink_set_mute", serial, bool(on)))
        self.timeline.append("mute_on" if on else "mute_off")
        if self.graph_unreadable:
            return False
        self._gc_mutes()
        if self.uplink_node() is None or self.uplink_serial() != serial:
            return False
        if (self.mute_fails and on) or (self.unmute_fails and not on):
            return False
        if on:
            self.muted_serials.add(serial)
            if self.on_mute:
                self.on_mute()
        else:
            self.muted_serials.discard(serial)
        return not (self.readback_fails and on)

    def uplink_remove_foreign(self):
        """links.remove_foreign_uplink_links: a fresh read, then removals."""
        self.log.append(("uplink_remove_foreign",))
        self._p("pw-dump")
        if self.graph_unreadable:
            return {"read": False, "found": 0, "removed": 0}
        ids = list(self.foreign_links) if self._streams() else []
        return self._remove(ids)

    def _p(self, *names):
        self.procs += names
        self.timeline += names

    def uplink_remove_ids(self, ids):
        """links.remove_links_by_id: the removals only, for ids a read in the same check just named."""
        self.log.append(("uplink_remove_foreign", "ids"))
        return self._remove(list(ids))

    def _remove(self, ids):
        self._p(*(["pw-link -d"] * len(ids)))
        if self.remove_fails:
            return {"read": True, "found": len(ids), "removed": 0}
        self.foreign_links = [i for i in self.foreign_links if i not in ids]
        self.removed_links += ids
        if ids and self.relink_at_once and self.graph_state == "mic":
            self.foreign_links = [self._new_link()]
        return {"read": True, "found": len(ids), "removed": len(ids)}

    def uplink_peer(self):
        """What feeds the call's uplink right now, or None without a call stream."""
        if not self._streams():
            return None
        if self.graph_state == "mic":
            return "alsa_input" if self.foreign_links else None
        return {"pinned": "call_tx", "unlinked": None}[self.graph_state]

    def pairing_status(self):
        return {"agent_active": getattr(self, "bt_agent", False), "pairable": False, "discoverable": False}

    def audio_alive(self, handle):
        return not getattr(self, "edge_died", False)

    def routing_check(self, call_active=False, handle=None, early=None):
        """links.check's process order: pw-dump, then `early(report)` (the fast path's removal), then the two
        pactl reads of the default devices."""
        self._p("pw-dump")
        rep = self._routing_report(call_active, handle)
        if early is not None:
            early(rep)
        self._p("pactl", "pactl")
        return rep

    def _routing_report(self, call_active=False, handle=None):
        """Like links.check: a violation (bad link) when the uplink is fed by the mic
        or drifted, not ok when unpinned, an exception when the graph is unreadable."""
        self.routing_calls = getattr(self, "routing_calls", 0) + 1
        if getattr(self, "routing_raises", None):
            raise self.routing_raises
        if self.graph_unreadable:
            raise RuntimeError("pw-dump failed")
        if self.mic_relinks and self.graph_state == "mic" and not self.foreign_links:
            self.foreign_links = [self._new_link()]
        self._gc_mutes()
        node = None if self.uplink_unidentified else self.uplink_node()
        if self.on_graph_read:
            self.on_graph_read()
        base = {"ok": True, "violation": False, "call_streams": 2 if self.calls else 0, "unpinned": [],
                "unrecognized": [], "bad_links": [], "bad_feeders": [], "default_bad": False,
                "problems": [], "checked_at": __import__("time").time(),
                "rule_loaded": getattr(self, "rule_loaded", True),
                "uplink_node": node, "uplink_serial": self.uplink_serial() if node is not None else None,
                "uplink_muted": (None if node is None or self.mute_unreadable
                                 else self.uplink_serial() in self.muted_serials),
                "uplink_foreign_links": list(self.foreign_links) if self._streams() else []}
        if base["rule_loaded"] is False:
            base.update(ok=False, problems=["the running WirePlumber has not loaded the routing rule"])
        if getattr(self, "uplink_drifted", False) or (self.foreign_links and self._streams()):
            return dict(base, ok=False, violation=True, bad_links=["uplink fed by alsa_input (Audio/Source)"])
        if getattr(self, "routing_unsafe", False):
            return dict(base, ok=False, unpinned=["uplink: missing target.object"])
        if call_active and getattr(self, "no_streams", False):
            return dict(base, ok=False, call_streams=0, problems=["a call is active but no call streams are identified"])
        return base

    def audio_keep_level(self, handle):
        self.log.append(("keep_level",))
        if getattr(self, "level_fails", False):
            raise RuntimeError("pactl failed")

    def audio_flush(self, handle):
        self.log.append(("audio_flush",))
        return 0.25

    def audio_started(self, handle):
        return getattr(handle, "started", False)

    def audio_attach(self, handle, rep=None):
        handle.started = True                    # the real one starts processes on its first call
        if self.attach_raises:
            raise self.attach_raises
        if not self.attach_ready or self.graph_state == "unlinked":
            return False
        if self.foreign_links:
            raise RuntimeError("uplink fed by alsa_input")
        if not getattr(handle, "attached", False):
            handle.attached = True
            self.log.append(("audio_attach",))
        return True

    def audio_stop(self, handle):
        self.log.append(("audio_stop",))
        for t in self.taps:                      # as the real handles: a stopped call ends its taps
            t.end()

    def play_greeting(self, handle, text):
        self.log.append(("greeting", len(text)))
        if self.greeting_pcm is not None:
            return self.greeting_pcm
        return speechlike(0.061 * len(text))     # as played: flite's pace and voiced share

    def play_pcm(self, handle, pcm):
        self.log.append(("play_pcm", len(pcm)))  # not "tone": send_tone logs that

    def audio_far_tap(self, handle):
        from sparephone.voicemail import FarTap
        self.log.append(("far_tap",))
        tap = FarTap()
        self.taps.append(tap)
        if self.on_far_tap:
            self.on_far_tap(tap)
        return tap

    def map_list(self, folder, count):
        if self.map_down:
            raise RuntimeError("MAP down")
        return list(self.inbox)[:count] if folder == "inbox" else []

    def map_get_body(self, mid):
        return "hi‮ there\U000e0041"

    def map_push(self, bmsg, timeout):
        self.log.append(("push", len(bmsg)))
        return self.push_outcome

    def map_reset(self):
        self.resets += 1


class FakeLinkMonitor:
    """Stands for the held `pw-link -m -l -I` child: read() blocks until bytes are pushed or it is closed."""

    def __init__(self):
        import queue
        self.q = queue.Queue()
        self.closed = False
        self.dead = False

    def push(self, data):
        self.q.put(data if isinstance(data, bytes) else data.encode())

    def read(self, n=4096):
        while True:
            try:
                return self.q.get(timeout=0.05)
            except Exception:
                if self.closed or self.dead:
                    return b""

    def alive(self):
        return not (self.closed or self.dead)

    def close(self):
        self.closed = True


class FastFakeBackend(FakeBackend):
    """A backend that can serve the fast path. Opt-in: the
    plain FakeBackend has no snapshot or monitor, so the fast path stays off in every other test."""

    def __init__(self):
        super().__init__()
        self.monitors = []                 # every monitor ever opened
        self.snapshots = 0
        self.snapshot_raises = None
        self.snapshot_block = None         # a threading.Event the snapshot waits on (a hung pw-link)
        self.monitor_raises = None

    def uplink_links_snapshot(self):
        self.snapshots += 1
        if self.snapshot_block is not None:
            self.snapshot_block.wait(5)
            return None
        if self.snapshot_raises:
            raise self.snapshot_raises
        return "links:" + ",".join(str(i) for i in sorted(self.foreign_links)) + f"|calls:{len(self.calls)}"

    def uplink_monitor_open(self):
        if self.monitor_raises:
            raise self.monitor_raises
        m = FakeLinkMonitor()
        self.monitors.append(m)
        return m
