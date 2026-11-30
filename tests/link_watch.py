#!/usr/bin/env python3
"""Independent, read-only watcher for the invariant that matters: the phone's
call streams link ONLY to the permanent sinks (uplink fed by call_tx:monitor_*,
far side into call_rx:playback_*), and call_tx is fed only by the service's
player (sparephone-tx). It deliberately shares no code with the service.

Call streams are found by property (api.bluez5.profile = headset-audio-gateway),
so a Bluetooth headset is neither mistaken for one nor exempt as a peer: ANY
other peer is a violation. Each tick reads the whole graph with `pw-dump`; a
failed or unreadable read is an unsampled tick, never a clean one. The real
rate and the longest gap between good samples are measured. Prints no numbers
or Bluetooth addresses; changes nothing.

Usage:
  tests/link_watch.py --call [--max 600] [--gap-ms 100]   wait for a call; stop 5 s after it ends
  tests/link_watch.py --seconds 60
Alongside the poller, an event watcher (pw-mon) sees every Link as it is
added, so a link that exists for a few ms between two polls is still judged.
It counts only once its view is complete (every id of a later pw-dump has
been seen in the stream); if pw-mon exits or its output cannot be parsed,
that is a gap: unknown, never clean. --no-events disables it.

Exit: 0 PASS; 1 violations; 2 nothing verified (no samples, no call seen, or the
call's streams never sampled linked); 3 sampling too sparse (failed reads, a
gap over --gap-ms while a call was up, or the event watcher not ready during
the call).
"""
import argparse
import json
import subprocess
import sys
import threading
import time

PROFILE = "headset-audio-gateway"
SCO = ("api.bluez5.sco.sink", "api.bluez5.sco.source")
MEDIA = ("a2dp", "bap", "headset-head-unit")
PLAYER = "sparephone-tx"


def read_graph():
    """(nodes, ports, links) or raise. check=True: a failing pw-dump is not 'no links'."""
    out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=2, check=True).stdout
    objs = json.loads(out)
    if not isinstance(objs, list) or not objs:
        raise ValueError("empty graph")
    nodes, ports, links = {}, {}, []
    for o in objs:
        t, info = str(o.get("type", "")), o.get("info") or {}
        if t.endswith(":Node"):
            nodes[o["id"]] = info.get("props") or {}
        elif t.endswith(":Port"):
            ports[o["id"]] = info.get("props") or {}
        elif t.endswith(":Link"):
            links.append(info)
    return nodes, ports, links


def label(nodes, i):
    p = nodes.get(i, {})
    n = str(p.get("node.name", "?"))
    if n.startswith("bluez_"):
        n = n.split(".", 1)[0] + ".<bt>"
    return f"{n} [{p.get('media.class', '?')}]"


def judge(nodes, ports, links, allowed=(PLAYER,)):
    """Returns (call_streams, links_seen, violations, uplink_linked, far_linked)."""
    def is_call(p):
        return str(p.get("media.class", "")).startswith("Stream/") and (
            p.get("api.bluez5.profile") == PROFILE or str(p.get("factory.name", "")) in SCO)
    call = {i: ("uplink" if "Input" in str(p.get("media.class", "")) else "far")
            for i, p in nodes.items() if is_call(p)}
    name = {i: str(p.get("node.name", "")) for i, p in nodes.items()}
    seen, bad = set(), set()
    for i, p in nodes.items():
        n, c = str(p.get("node.name", "")), str(p.get("media.class", ""))
        if (c.startswith("Stream/") and n.startswith(("bluez_input.", "bluez_output.")) and not is_call(p)
                and not str(p.get("api.bluez5.profile", "")).startswith(MEDIA)):
            bad.add(f"unrecognized Bluetooth stream {label(nodes, i)}")
    up_ok = far_ok = False
    for l in links:
        o, i = l.get("output-node-id"), l.get("input-node-id")
        op = str(ports.get(l.get("output-port-id"), {}).get("port.name", ""))
        ip = str(ports.get(l.get("input-port-id"), {}).get("port.name", ""))
        if i in call:
            seen.add(f"{call[i]} <- {label(nodes, o)}:{op}")
            if call[i] == "uplink" and name.get(o) == "call_tx" and op.startswith("monitor_"):
                up_ok = up_ok or l.get("state") == "active"
            else:
                bad.add(f"{call[i]} fed by {label(nodes, o)}:{op}")
        if o in call:
            seen.add(f"{call[o]} -> {label(nodes, i)}:{ip}")
            if call[o] == "far" and name.get(i) == "call_rx" and ip.startswith("playback_"):
                far_ok = far_ok or l.get("state") == "active"
            else:
                bad.add(f"{call[o]} into {label(nodes, i)}:{ip}")
        if name.get(i) == "call_tx":
            seen.add(f"call_tx <- {label(nodes, o)}:{op}")
            if name.get(o) not in allowed or str(nodes.get(o, {}).get("media.class")) != "Stream/Output/Audio":
                bad.add(f"call_tx fed by {label(nodes, o)}:{op}")
    return len(call), seen, bad, up_ok, far_ok


class EventGraph:
    """The graph as told by `pw-mon -N -a -p` (one event per blank-line block).
    feed() takes lines; after each complete event the graph is judged."""

    KINDS = ("added:", "changed:", "removed:")
    LINK_FIELDS = ("output-node-id", "output-port-id", "input-node-id", "input-port-id")

    def __init__(self, allowed=(PLAYER,), on_event=None):
        self.nodes, self.ports, self.links = {}, {}, {}
        self.seen = set()                       # every id ever announced (removed ones too)
        self.allowed, self.on_event = allowed, on_event
        self.block = []
        self.in_string = False

    def feed(self, line):
        line = line.rstrip("\n")
        odd = (line.count('"') - line.count('\\"')) % 2 == 1
        if self.in_string and line in self.KINDS:
            # A header while a quoted value is still open: the quote heuristic went
            # wrong (a stray " in a value). Never keep going on a view we may have
            # mis-read: this is a gap.
            self.in_string = False
            raise ValueError("unterminated quoted value before an event header")
        if self.in_string:                      # inside a multi-line quoted value
            if odd:
                self.in_string = False
            return
        if odd:
            self.in_string = True               # keep the opening line, skip the rest
        if line in self.KINDS and self.block:   # a header always starts a new event
            self._flush()
        if line.strip():
            self.block.append(line)
            return
        self._flush()

    def _flush(self):
        if self.block:
            block, self.block = self.block, []
            self._apply(block)

    def _apply(self, block):
        kind = block[0].strip()
        if kind not in self.KINDS and any(l.strip().lstrip("*").strip() == "type: PipeWire:Interface:Core"
                                          for l in block[:2]):
            return                              # pw-mon first prints the core's own info, unheaded
        if kind not in self.KINDS:
            raise ValueError(f"unexpected pw-mon line: {kind[:40]!r}")
        oid, typ, fields, props, in_props = None, "", {}, {}, False
        for raw in block[1:]:
            t = raw.strip().lstrip("*").strip()
            if t.startswith("id:") and oid is None:
                oid = int(t.split(":", 1)[1])
            elif t.startswith("type:"):
                typ = t.split(":", 1)[1].split("(")[0].strip()
            elif t == "properties:":
                in_props = True
            elif t.endswith(":") and " = " not in t:
                in_props = False                # params:, format:, ...
            elif in_props and " = " in t:
                k, v = t.split(" = ", 1)
                props[k.strip()] = v.strip().strip('"')
            elif ":" in t and not in_props:
                k, v = t.split(":", 1)
                fields[k.strip()] = v.strip().strip('"')
        if oid is None:
            raise ValueError("pw-mon event without an id")
        if kind == "removed:":
            for m in (self.nodes, self.ports, self.links):
                m.pop(oid, None)
        else:
            self.seen.add(oid)
            if typ.endswith(":Node") or oid in self.nodes:
                self.nodes.setdefault(oid, {}).update(props)
            elif typ.endswith(":Port") or oid in self.ports:
                self.ports.setdefault(oid, {}).update(props)
            elif typ.endswith(":Link") or oid in self.links:
                l = self.links.setdefault(oid, {})
                for k in self.LINK_FIELDS:
                    if k in fields:
                        l[k] = int(fields[k])
                for k, pk in zip(self.LINK_FIELDS, ("link.output.node", "link.output.port",
                                                     "link.input.node", "link.input.port")):
                    if k not in l and pk in props:
                        l[k] = int(props[pk])
                if "state" in fields:
                    l["state"] = fields["state"]
        if self.on_event:
            self.on_event(self)

    def judge(self):
        return judge(self.nodes, self.ports, list(self.links.values()), self.allowed)

    def link_set(self):
        return {tuple(l.get(k) for k in self.LINK_FIELDS) for l in self.links.values()}


def link_set(links):
    return {tuple(l.get(k) for k in EventGraph.LINK_FIELDS) for l in links}


def dump_ids():
    out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=2, check=True).stdout
    return {o["id"] for o in json.loads(out) if str(o.get("type", "")).endswith((":Node", ":Port", ":Link"))}


class EventWatcher:
    """Runs pw-mon in a thread. ready is True only while the view is complete;
    violations collects every distinct one judged on any event while ready."""

    def __init__(self, allowed=(PLAYER,), popen=subprocess.Popen, ids=dump_ids, ready_timeout=5.0):
        self.allowed, self.popen, self.ids, self.ready_timeout = allowed, popen, ids, ready_timeout
        self.ready, self.gaps, self.events = False, 0, 0
        self.violations, self.lock = {}, threading.Lock()
        self.glock = threading.Lock()           # the reader thread mutates the graph
        self.graph = None
        self.ever_ready = False
        self.stop = threading.Event()
        self.proc = None

    def _on_event(self, g):
        self.events += 1
        if self.ready:
            self._judge(g)

    def _judge(self, g):
        bad = g.judge()[2]
        with self.lock:
            for v in bad:
                if v not in self.violations:
                    self.violations[v] = time.strftime("%T")
                    print(f"{self.violations[v]} VIOLATION (event) {v}", flush=True)

    def _wait_ready(self, g):
        deadline = time.monotonic() + self.ready_timeout
        while not self.stop.is_set() and time.monotonic() < deadline:
            try:
                with self.glock:
                    complete = self.ids() <= g.seen
                    if complete:
                        self.ready = self.ever_ready = True
                        self._judge(g)
                if complete:
                    return
            except Exception:
                pass
            time.sleep(0.05)

    def run_once(self):
        g = EventGraph(self.allowed, on_event=self._on_event)
        self.graph = g
        self.proc = self.popen(["pw-mon", "-N", "-a", "-p"], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, bufsize=1)
        waiter = threading.Thread(target=self._wait_ready, args=(g,), daemon=True)
        waiter.start()
        try:
            for line in self.proc.stdout:
                if self.stop.is_set():
                    break
                with self.glock:
                    g.feed(line)
        except Exception as e:
            print(f"{time.strftime('%T')} event watcher: {type(e).__name__}; gap", flush=True)
        finally:
            self.ready = False
            try:
                self.proc.terminate()
            except Exception:
                pass
        if not self.stop.is_set():
            self.gaps += 1

    def run(self):
        while not self.stop.is_set():
            self.run_once()
            if not self.stop.is_set():
                time.sleep(0.2)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="pw-mon").start()
        return self

    def link_set(self):
        """The event view's links, or None while not ready."""
        with self.glock:
            return self.graph.link_set() if self.ready and self.graph else None

    def desync(self):
        """The event view disagrees with the poller: treat as a gap and restart."""
        print(f"{time.strftime('%T')} event watcher out of step with pw-dump; gap, restarting", flush=True)
        self.ready = False
        if self.proc:
            try:
                self.proc.terminate()
            except Exception:
                pass

    def close(self):
        self.stop.set()
        if self.proc:
            try:
                self.proc.terminate()
            except Exception:
                pass


def call_count():
    """Number of calls, or None if it could not be asked (unknown, NOT zero)."""
    try:
        r = subprocess.run(["busctl", "--user", "call", "org.pipewire.Telephony",
                            "/org/pipewire/Telephony/ag1", "org.ofono.VoiceCallManager", "GetCalls"],
                           capture_output=True, text=True, timeout=2)
        out = r.stdout.split()
        if r.returncode == 0 and len(out) > 1 and out[0].startswith("a{"):
            return int(out[1])
    except Exception:
        pass
    return None


def main(argv=None, clock=time.monotonic, sleep=time.sleep, poll_calls_in_thread=True, events=None):
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--call", action="store_true")
    g.add_argument("--seconds", type=float)
    p.add_argument("--max", type=float, default=600)
    p.add_argument("--hz", type=float, default=50)
    p.add_argument("--gap-ms", type=float, default=100)
    p.add_argument("--allow-feeder", action="append", default=[],
                   help="also accept this node name as a call_tx feeder (test players only)")
    p.add_argument("--idle-ok", action="store_true", help="--seconds: PASS without any call stream")
    p.add_argument("--no-events", action="store_true", help="poll only (no pw-mon event watcher)")
    a = p.parse_args(argv)
    allowed = (PLAYER, *a.allow_feeder)
    ev = None if a.no_events else (events(allowed) if events else EventWatcher(allowed).start())
    ev_unready_in_call = ev_unready = ev_mismatch = 0

    calls = {"up": False, "seen": False, "ended_at": None, "unknown": 0}
    stop = threading.Event()

    def poll_calls_once():
        n = call_count()
        if n is None:
            calls["unknown"] += 1                       # keep the previous state
            return
        if n and not calls["up"]:
            print(f"{time.strftime('%T')} call present", flush=True)
        if n:
            calls["up"], calls["seen"], calls["ended_at"] = True, True, None
        elif calls["up"]:
            calls["up"], calls["ended_at"] = False, clock()
            print(f"{time.strftime('%T')} call ended; watching 5 s more", flush=True)

    def call_poller():
        while not stop.is_set():
            poll_calls_once()
            time.sleep(0.1)

    if poll_calls_in_thread:
        threading.Thread(target=call_poller, daemon=True).start()
    start = clock()
    period = 1.0 / a.hz
    good = failed = bad_samples = stream_samples = linked_samples = 0
    max_gap = max_gap_in_call = 0.0
    last_good = None
    seen_first, bad_first = {}, {}
    print(f"{time.strftime('%T')} watching (target {a.hz:g} Hz)", flush=True)
    while True:
        now = clock()
        if a.seconds is not None and now - start >= a.seconds:
            break
        if a.call and calls["ended_at"] is not None and now - calls["ended_at"] >= 5:
            break
        if now - start >= a.max:
            print("max time reached", flush=True)
            break
        if not poll_calls_in_thread:
            poll_calls_once()
        if ev is not None and not ev.ready:
            ev_unready += 1
            if calls["up"]:
                ev_unready_in_call += 1
        try:
            nodes, ports, links = read_graph()
        except Exception:
            failed += 1
            sleep(period)
            continue
        t = clock()
        if last_good is not None:
            gap = t - last_good
            max_gap = max(max_gap, gap)
            if calls["up"]:
                max_gap_in_call = max(max_gap_in_call, gap)
        last_good = t
        good += 1
        if ev is not None:
            # Cross-check: the event view must agree with this pw-dump. Links can
            # change between the two reads, so only a mismatch that persists for
            # 5 polls in a row counts (then: gap, restart).
            evl = ev.link_set()
            if evl is not None:
                ev_mismatch = ev_mismatch + 1 if evl != link_set(links) else 0
                if ev_mismatch >= 5:
                    ev.desync()
                    ev_mismatch = 0
        n_call, seen, bad, up_ok, far_ok = judge(nodes, ports, links, allowed)
        if n_call:
            stream_samples += 1
        if up_ok and far_ok:
            linked_samples += 1
        for s in seen:
            if s not in seen_first:
                seen_first[s] = time.strftime("%T")
                print(f"{seen_first[s]} link {s}", flush=True)
        if bad:
            bad_samples += 1
            for v in bad:
                if v not in bad_first:
                    bad_first[v] = time.strftime("%T")
                    print(f"{bad_first[v]} VIOLATION {v}", flush=True)
        sleep(max(0.0, period - (clock() - now)))
    stop.set()
    if ev is not None:
        ev.close()
        with ev.lock:
            for v, t in ev.violations.items():
                bad_first.setdefault(f"(event) {v}", t)
                bad_samples += 1
    dur = clock() - start
    print(f"duration {dur:.1f} s; good samples {good} ({good / dur if dur else 0:.1f} Hz real), "
          f"failed reads {failed}; longest gap {max_gap * 1000:.0f} ms "
          f"(during a call {max_gap_in_call * 1000:.0f} ms)")
    print(f"samples with call streams {stream_samples}, fully linked {linked_samples}, violating {bad_samples}")
    print("every distinct link seen:")
    for s, t in sorted(seen_first.items(), key=lambda kv: kv[1]):
        print(f"  from {t}: {s}")
    for v, t in bad_first.items():
        print(f"  VIOLATION first at {t}: {v}")
    if bad_samples:
        print("FAIL: violations")
        return 1
    if good == 0:
        print("FAIL: no good samples; nothing was verified")
        return 2
    if a.call and not calls["seen"]:
        print("FAIL: no call was seen")
        return 2
    if a.call and linked_samples == 0:
        print("FAIL: the call's streams were never sampled linked")
        return 2
    if a.seconds is not None and linked_samples == 0 and not a.idle_ok:
        print("UNVERIFIED: no call stream was sampled linked (use --call, or --idle-ok for an idle check)")
        return 2
    if calls["unknown"] > max(5, good // 50):
        print(f"FAIL: the call list could not be read {calls['unknown']} times")
        return 3
    if failed > max(3, good // 100) or (a.call and max_gap_in_call * 1000 > a.gap_ms):
        print(f"FAIL: sampling too sparse (failed {failed}, gap during call {max_gap_in_call * 1000:.0f} ms "
              f"> {a.gap_ms:g} ms allowed)")
        return 3
    if ev is not None and not getattr(ev, "ever_ready", ev.ready):
        print("FAIL: the event watcher never had a complete view; nothing event-based was verified")
        return 3
    if ev is not None and ev_unready_in_call:
        print(f"FAIL: the event watcher was not ready for {ev_unready_in_call} ticks during the call "
              f"(gaps {ev.gaps}); transient links may have been missed")
        return 3
    if ev is not None:
        print(f"event watcher: {ev.events} events, gaps {ev.gaps}")
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
