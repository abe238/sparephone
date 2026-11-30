"""Verify the pinned call routing from the real PipeWire graph (one pw-dump).

The protection is configuration (config/): WirePlumber pins the phone's call
streams to the permanent sinks call_rx/call_tx. This module never moves
anything; it proves the pin is in force and reports anything that breaks it.
It must not share a single point of blindness with the rule, so:

- a call stream is recognized by EITHER of two independent keys on a Stream/*
  node: api.bluez5.profile = headset-audio-gateway (what the rule matches), or
  factory.name api.bluez5.sco.sink/source (seen live). A bluez_* Stream node
  that matches neither and is not a media (A2DP/LE) stream is "unrecognized":
  unsafe;
- every call stream must carry the whole pin (target.object, node.dont-fallback,
  node.linger, node.dont-move, node.dont-reconnect; stream.capture.sink on the
  uplink);
- the uplink may only be fed by call_tx:monitor_*, the far side may only feed
  call_rx:playback_*, and each of those must be exactly one Audio/Sink; any other
  peer, Bluetooth or not, and any link in the wrong direction, is a violation;
  a link only counts as linked when its state is active;
- anything linked into call_tx (any port) must be the service's player
  (sparephone-tx, Stream/Output/Audio) or an explicitly allowed test player;
- the default devices (from the graph's own metadata) must not be a call sink,
  and unknown defaults are not ok;
- when the caller says a call is active, zero call streams is unsafe;
- an empty or unreadable graph raises: it is never "ok".

(tests/link_watch.py is a separate, independent watcher.)
"""
import json
import os
import subprocess
import time

from . import _legacy_hook

GATEWAY_PROFILE = "headset-audio-gateway"
SCO_FACTORIES = ("api.bluez5.sco.sink", "api.bluez5.sco.source")
MEDIA_PROFILE_PREFIXES = ("a2dp", "bap", "headset-head-unit")
TX_PLAYER = "sparephone-tx"
RX_RECORDER = "sparephone-rx"
TEST_TX_PLAYER = "sparephone-test-tx"     # only the test scripts use this; allowed only by flag
SINKS = ("call_rx", "call_tx")
PIN_TRUE = ("node.dont-fallback", "node.linger", "node.dont-move")
PIN_FALSE = ("node.autoconnect", "state.restore-target", "state.restore-props")
PIN_KEYS = PIN_TRUE + PIN_FALSE
SINK_CLASS = "Audio/Sink/Internal"   # never a default, invisible to Pulse (config/pipewire)
WP_RULE = "60-sparephone-call-routing.conf"
WP_RULE_OLD = _legacy_hook.get("OLD_WP_RULE", None)    # installed under the earlier name (legacy only); swapped only by `sparephone migrate`


def _truthy(v):
    return v is True or str(v).lower() == "true"


def _falsy(v):
    """Explicitly false (absent is NOT false: autoconnect defaults to true)."""
    return v is False or str(v).lower() == "false"


def dump():
    out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=3, check=True).stdout
    objs = json.loads(out)
    if not isinstance(objs, list) or not objs:
        raise ValueError("pw-dump returned no objects")
    return objs


def _index(objs):
    nodes, ports, links, defaults, _ = _index_all(objs)
    return nodes, ports, links, defaults


def node_pid(nodes, clients, i):
    """The process id behind a node. It is NOT a node property: a node carries
    client.id, and the Client object carries application.process.id (seen live)."""
    c = clients.get(_int((nodes.get(i) or {}).get("client.id")))
    return (c or {}).get("application.process.id")


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _index_all(objs):
    if not isinstance(objs, list) or not objs:
        raise ValueError("empty or unreadable graph")
    nodes, ports, links, defaults, clients = {}, {}, [], None, {}
    default_objs = []
    for o in objs:
        t, info = str(o.get("type", "")), o.get("info") or {}
        if t.endswith(":Node"):
            nodes[o["id"]] = info.get("props") or {}
        elif t.endswith(":Port"):
            ports[o["id"]] = info.get("props") or {}
        elif t.endswith(":Link"):
            links.append(info)
        elif t.endswith(":Client"):
            clients[o["id"]] = info.get("props") or {}
        elif t.endswith(":Metadata") and (o.get("props") or {}).get("metadata.name") == "default":
            d = {}
            for m in o.get("metadata") or []:
                v = m.get("value")
                d[m.get("key")] = v.get("name") if isinstance(v, dict) else v
            default_objs.append(d)
    # Exactly one "default" metadata object, or the defaults are unknown (1e:
    # an empty or duplicated one used to read as known and fine).
    defaults = default_objs[0] if len(default_objs) == 1 else None
    return nodes, ports, links, defaults, clients


def _is_call_stream(p):
    cls = str(p.get("media.class", ""))
    return cls.startswith("Stream/") and (p.get("api.bluez5.profile") == GATEWAY_PROFILE
                                          or str(p.get("factory.name", "")) in SCO_FACTORIES)


def node_mute(info):
    """True or False from a node's Props param, None when it is not there or not
    a plain true/false (unknown is never read as "not muted" by a caller that
    needs proof)."""
    params = info.get("params") if isinstance(info, dict) else None
    props = params.get("Props") if isinstance(params, dict) else None
    for p in props if isinstance(props, list) else []:
        if isinstance(p, dict) and isinstance(p.get("mute"), bool):
            return p["mute"]
    return None


def is_sco_sink_stream(props, phone_address=None):
    """Is this node a phone's uplink stream (the SCO sink stream node)? With an
    address, only that phone's; without one, any (callers that act need one)."""
    if not (str(props.get("media.class", "")).startswith("Stream/Input")
            and (str(props.get("factory.name", "")) == "api.bluez5.sco.sink"
                 or props.get("api.bluez5.profile") == GATEWAY_PROFILE)):
        return False
    return not phone_address or str(props.get("api.bluez5.address", "")).upper() == phone_address.upper()


def _object_id(v):
    """A PipeWire object id fit for an argv: a plain non-negative integer."""
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def uplink_nodes(objs, phone_address):
    """From one pw-dump: [{"id", "serial", "muted"}] for every SCO sink stream
    node of the phone at `phone_address` (serial is object.serial, None when the
    node has none; muted is True, False or None). Empty without an address."""
    out = []
    if not phone_address or not isinstance(objs, list):
        return out
    for o in objs:
        if not isinstance(o, dict) or not str(o.get("type", "")).endswith(":Node"):
            continue
        info = o.get("info") or {}
        props = info.get("props") or {}
        if is_sco_sink_stream(props, phone_address):
            out.append({"id": o.get("id"), "serial": _int(props.get("object.serial")), "muted": node_mute(info)})
    return out


def foreign_uplink_links(objs, phone_address):
    """From one pw-dump: the ids of the links INTO the phone's uplink node(s) that
    do not come from a call_tx monitor port (the real capture has the service's own
    links on monitor_FL and monitor_FR, so any monitor_* port counts as ours);
    everything else (a microphone, a stale link, a link whose end is
    unknown) is foreign. Empty without an address: nothing is guessed."""
    ups = {u["id"] for u in uplink_nodes(objs, phone_address)}
    if not ups:
        return []
    nodes, ports = {}, {}
    for o in objs:
        t, props = str(o.get("type", "")), (o.get("info") or {}).get("props") or {}
        if t.endswith(":Node"):
            nodes[o.get("id")] = props
        elif t.endswith(":Port"):
            ports[o.get("id")] = props
    found = []
    for o in objs:
        if not str(o.get("type", "")).endswith(":Link"):
            continue
        info = o.get("info") or {}
        if info.get("input-node-id") not in ups or not _object_id(o.get("id")):
            continue
        src = nodes.get(info.get("output-node-id")) or {}
        port = ports.get(info.get("output-port-id")) or {}
        if src.get("node.name") == "call_tx" and str(port.get("port.name", "")).startswith("monitor_"):
            continue          # call_tx only carries what the service's player feeds it (checked elsewhere)
        found.append(o["id"])
    return found


def find_by_serial(objs, serial):
    """From one pw-dump: (id, info) of the Node whose object.serial is `serial`
    (serials are never reused, ids are), or None. Looks at every node, so a
    node the routing report cannot name (two sinks) is still found."""
    if not isinstance(objs, list):
        return None
    for o in objs:
        if isinstance(o, dict) and str(o.get("type", "")).endswith(":Node"):
            info = o.get("info") or {}
            if _int((info.get("props") or {}).get("object.serial")) == serial:
                return o.get("id"), info
    return None


def probe_uplink(objs, serial, phone_address=None):
    """From one pw-dump, by serial (never by id alone): "muted", "unmuted",
    "absent" (a readable graph with no such node of OURS: a mute does not outlive
    its node, and within one PipeWire daemon a serial is never reused and a node's
    class never changes, so a node at that serial that is not an uplink stream,
    or is another phone's, is a recycled serial after a daemon restart and our
    node is gone), or "unknown" (no readable graph, a bad id, or no readable mute
    value). Reads the raw nodes, not the routing report, so a moment with two
    uplink sinks cannot hide the node."""
    if not isinstance(objs, list) or not objs:
        return "unknown"
    hit, blind = None, False
    for o in objs:
        if isinstance(o, dict) and str(o.get("type", "")).endswith(":Node"):
            info = o.get("info") or {}
            got = _int((info.get("props") or {}).get("object.serial"))
            if got == serial:
                hit = (o.get("id"), info)
                break
            blind = blind or got is None         # a node we cannot read the serial of might be ours
    if hit is None:
        return "unknown" if blind else "absent"
    nid, info = hit
    if not is_sco_sink_stream(info.get("props") or {}, phone_address):
        return "absent"
    if not _object_id(nid):
        return "unknown"
    m = node_mute(info)
    return "unknown" if m is None else ("muted" if m else "unmuted")


def set_uplink_mute(serial, on, timeout=2.0, dump_fn=None, run=None, phone_address=None):
    """wpctl set-mute for the node with that serial, on one fresh read, with a
    read-back on a second; True only when the read-back shows the wanted state.
    Nothing is sent unless the serial names an uplink stream node now. wpctl
    takes an object id and ids are reused, so after a mute that did not read back
    the id is looked at again: an uplink stream with another serial, muted, at
    that id got our mute by mistake and is unmuted at once (unmuting is always
    safe). Never raises."""
    dump_fn = dump_fn or dump
    run = run or subprocess.run
    deadline = time.monotonic() + timeout
    try:
        hit = find_by_serial(dump_fn(), serial)
        if hit is None or not _object_id(hit[0]) or not is_sco_sink_stream((hit[1].get("props") or {}), phone_address):
            return False
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        r = run(["wpctl", "set-mute", str(hit[0]), "1" if on else "0"], capture_output=True, text=True,
                timeout=left)
        if r.returncode != 0:
            return False
        after = dump_fn()
        ok = probe_uplink(after, serial, phone_address) == ("muted" if on else "unmuted")
        if on and not ok:
            _unmute_wrong_node(after, hit[0], serial, run)
        return ok
    except Exception:
        return False


def _unmute_wrong_node(objs, node_id, serial, run, tries=2):
    """After a mute sent to `node_id` that did not read back on `serial`: if the id
    now belongs to a different uplink stream that is muted, unmute it. Best effort,
    never raises. Deliberately NOT limited to the phone's address: an unmute
    is always safe by the rule, so another phone's uplink at that id is unmuted too.
    Do not "fix" this by adding the address check. (The tools cannot target a node
    by serial: with PipeWire 1.6.9 and WirePlumber 0.5.18 a number is always an id.)"""
    try:
        for o in objs if isinstance(objs, list) else []:
            if (isinstance(o, dict) and o.get("id") == node_id and str(o.get("type", "")).endswith(":Node")):
                info = o.get("info") or {}
                props = info.get("props") or {}
                if _int(props.get("object.serial")) != serial and is_sco_sink_stream(props) and node_mute(info):
                    for _ in range(tries):
                        r = run(["wpctl", "set-mute", str(node_id), "0"], capture_output=True, text=True, timeout=1.0)
                        if r.returncode == 0:
                            break
    except Exception:
        pass


def unmute_all_uplinks(phone_address, timeout=2.0, dump_fn=None, run=None):
    """For a mute record that cannot be read: unmute every uplink stream node of
    the phone at `phone_address` (never another phone's), then read back. "clear"
    when no such node is muted or unreadable after it; "unknown" otherwise (no
    address, unreadable graph, a read-back that still shows a mute). Unmuting
    never silences anyone. Never raises."""
    dump_fn = dump_fn or dump
    run = run or subprocess.run
    deadline = time.monotonic() + timeout
    try:
        if not phone_address:
            return "unknown"
        objs = dump_fn()
        if not isinstance(objs, list) or not objs:
            return "unknown"
        for n in uplink_nodes(objs, phone_address):
            if n["muted"] is not False and _object_id(n["id"]):
                left = deadline - time.monotonic()
                if left <= 0:
                    return "unknown"
                run(["wpctl", "set-mute", str(n["id"]), "0"], capture_output=True, text=True, timeout=left)
        again = uplink_nodes(dump_fn(), phone_address)
        return "clear" if all(n["muted"] is False for n in again) else "unknown"
    except Exception:
        return "unknown"


def remove_foreign_uplink_links(phone_address, timeout=2.0, max_links=8, dump_fn=None, run=None):
    """Delete the foreign links into the phone's uplink: one fresh pw-dump, then
    `pw-link -d <id>` for each id THAT READ names (ids are reused, so nothing
    from an older read is trusted), within `timeout`. Returns
    {"read": bool, "found": n, "removed": n}; read False means the graph could
    not be read and nothing was touched. Never raises. Never creates a link."""
    dump_fn = dump_fn or dump
    run = run or subprocess.run
    deadline = time.monotonic() + timeout
    try:
        ids = foreign_uplink_links(dump_fn(), phone_address)
    except Exception:
        return {"read": False, "found": 0, "removed": 0}
    return remove_links_by_id(ids, timeout, max_links, run, deadline)


def remove_links_by_id(ids, timeout=2.0, max_links=8, run=None, deadline=None):
    """`pw-link -d <id>` for each id, within `timeout`: no read. For ids a graph read in the SAME check
    just named (the fast path); the poll's removal reads again first. Same result shape as above."""
    run = run or subprocess.run
    deadline = deadline or time.monotonic() + timeout
    removed = 0
    for i in list(ids)[:max_links]:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            r = run(["pw-link", "-d", str(i)], capture_output=True, text=True, timeout=left)
            removed += 1 if r.returncode == 0 else 0
        except Exception:
            pass
    return {"read": True, "found": len(ids), "removed": removed}


def _is_unrecognized(p):
    """A Bluetooth stream node neither key recognizes, and not a media stream."""
    name, cls = str(p.get("node.name", "")), str(p.get("media.class", ""))
    if not (cls.startswith("Stream/") and name.startswith(("bluez_input.", "bluez_output."))):
        return False
    if _is_call_stream(p):
        return False
    return not str(p.get("api.bluez5.profile", "")).startswith(MEDIA_PROFILE_PREFIXES)


_PULSE = object()   # sentinel: ask pactl for its view of the defaults


def check(objs=None, call_active=False, allow_feeders=(), phone_address=None, own=None,
          pulse_defaults=_PULSE, require_address=False, early=None):
    """Return a report dict; `ok` is True only if the routing is provably safe.

    phone_address: if given, exactly one SCO sink stream and one SCO source stream
      of that address must exist whenever any call stream does (no other phone,
      no second generation).
    own: {"player": pid, "recorder": pid} of the service's live player/recorder
      children. Only they may feed call_tx / read call_rx, and only through their
      exact port and direction, with matching node.name AND process id. (Same-user
      processes that can reach the graph are outside what this defends against.)
    pulse_defaults: (sink, source) from pactl as a second opinion; by default it
      is asked; a failure is unknown, and unknown is not ok.
    early: the fast uplink path's hook. Called once with the report as soon as
      the foreign links are known, before the pactl reads and the rest of the checks; whatever it does,
      the report is the same. An exception in it is swallowed: the check goes on.
    """
    objs = dump() if objs is None else objs
    nodes, ports, links, defaults, clients = _index_all(objs)
    own = own or {}
    name = {i: str(p.get("node.name", "")) for i, p in nodes.items()}
    cls = {i: str(p.get("media.class", "")) for i, p in nodes.items()}
    call = {i: ("uplink" if "Input" in cls[i] else "far") for i, p in nodes.items() if _is_call_stream(p)}
    rep = {"checked_at": time.time(), "call_streams": len(call), "sinks_ok": True, "unpinned": [],
           "unrecognized": [], "bad_links": [], "bad_feeders": [], "uplink_linked": False,
           "far_linked": False, "player_linked": False, "recorder_linked": False,
           "default_bad": False, "default_unknown": False, "rule_loaded": None, "problems": [],
           # For the uplink cut: the one sparephone uplink
           # node, only when it is certain, its object.serial and mute state, and
           # the ids of the foreign links into it (none without a known address).
           "uplink_node": None, "uplink_serial": None, "uplink_muted": None,
           "uplink_foreign_links": foreign_uplink_links(objs, phone_address)}
    ups = uplink_nodes(objs, phone_address)
    if len(ups) == 1 and _object_id(ups[0]["id"]) and ups[0]["serial"] is not None:
        rep["uplink_node"], rep["uplink_serial"], rep["uplink_muted"] = ups[0]["id"], ups[0]["serial"], ups[0]["muted"]
    if early is not None:
        try:
            early(rep)
        except Exception:
            pass

    for s in SINKS:
        ids = [i for i, n in name.items() if n == s]
        if len(ids) != 1 or cls[ids[0]] != SINK_CLASS:
            rep["sinks_ok"] = False
            rep["problems"].append(f"{s}: expected exactly one {SINK_CLASS}, found {len(ids)}")

    for i, p in nodes.items():
        if _is_unrecognized(p):
            rep["unrecognized"].append(_label(nodes, i))
    if require_address and not phone_address:
        # 1e: an unknown address must not silently switch off the exact-pair and
        # missing-stream checks below.
        rep["problems"].append("the phone's address is unknown")
    if call and phone_address:
        mine = [i for i in call if str(nodes[i].get("api.bluez5.address", "")).upper() == phone_address.upper()]
        sinks = [i for i in mine if str(nodes[i].get("factory.name")) == "api.bluez5.sco.sink"]
        sources = [i for i in mine if str(nodes[i].get("factory.name")) == "api.bluez5.sco.source"]
        if len(mine) != len(call):
            rep["problems"].append(f"{len(call) - len(mine)} call stream(s) not from the phone")
        if len(sinks) != 1 or len(sources) != 1:
            rep["problems"].append(f"expected exactly one SCO sink and one SCO source for the phone, "
                                   f"found {len(sinks)} and {len(sources)}")
    for i, role in call.items():
        p = nodes[i]
        want = "call_tx" if role == "uplink" else "call_rx"
        missing = [] if str(p.get("target.object")) == want else ["target.object"]
        missing += [k for k in PIN_TRUE if not _truthy(p.get(k))]
        missing += [f"{k}=false" for k in PIN_FALSE if not _falsy(p.get(k))]
        if role == "uplink" and not _truthy(p.get("stream.capture.sink")):
            missing.append("stream.capture.sink")
        if missing:
            rep["unpinned"].append(f"{role}: missing {', '.join(missing)}")

    def owned(i, role, expect_name, expect_class):
        pid = own.get(role)
        p = nodes.get(i, {})
        return (pid is not None and str(node_pid(nodes, clients, i)) == str(pid)
                and p.get("node.name") == expect_name and cls.get(i) == expect_class)

    sink_id = {s: next((i for i, n in name.items() if n == s and cls[i] == SINK_CLASS), None) for s in SINKS}
    for l in links:
        o, i = l.get("output-node-id"), l.get("input-node-id")
        op_props, ip_props = ports.get(l.get("output-port-id")), ports.get(l.get("input-port-id"))
        touches = o in call or i in call or o in sink_id.values() or i in sink_id.values()
        if not touches:
            continue
        if o not in nodes or i not in nodes or op_props is None or ip_props is None:
            rep["bad_links"].append("a link touching a call stream or call sink has an unknown endpoint")
            continue
        op, ip = str(op_props.get("port.name", "")), str(ip_props.get("port.name", ""))
        active = str(l.get("state", "")) == "active"
        if i in call:            # into a call stream: only call_tx's monitor into the uplink
            if call[i] == "uplink" and o == sink_id["call_tx"] and op == "monitor_MONO":
                rep["uplink_linked"] = rep["uplink_linked"] or active
            else:
                rep["bad_links"].append(f"{call[i]} fed by {_label(nodes, o)}:{op}")
        elif o in call:          # out of a call stream: only the far side into call_rx
            if call[o] == "far" and i == sink_id["call_rx"] and ip == "playback_MONO":
                rep["far_linked"] = rep["far_linked"] or active
            else:
                rep["bad_links"].append(f"{call[o]} into {_label(nodes, i)}:{ip}")
        elif i == sink_id["call_tx"]:   # into call_tx: only our player, its output into playback
            if ip == "playback_MONO" and op.startswith("output_") and (
                    owned(o, "player", TX_PLAYER, "Stream/Output/Audio")
                    or (name.get(o) in allow_feeders and cls.get(o) == "Stream/Output/Audio")):
                rep["player_linked"] = rep["player_linked"] or active
            else:
                rep["bad_feeders"].append(_label(nodes, o))
        elif o == sink_id["call_rx"]:   # out of call_rx: only our recorder, from the monitor
            if op == "monitor_MONO" and ip.startswith("input_") and owned(i, "recorder", RX_RECORDER,
                                                                         "Stream/Input/Audio"):
                rep["recorder_linked"] = rep["recorder_linked"] or active
            elif name.get(i) in allow_feeders:
                rep["recorder_linked"] = rep["recorder_linked"] or active
            else:
                rep["bad_links"].append(f"call_rx read by {_label(nodes, i)}:{ip}")
        elif o == sink_id["call_tx"] or i == sink_id["call_rx"]:
            # call_tx's monitor may only feed the uplink (handled above);
            # call_rx may only be fed by the far side (handled above)
            rep["bad_links"].append(f"unexpected link {_label(nodes, o)}:{op} -> {_label(nodes, i)}:{ip}")

    if defaults is None:
        rep["default_unknown"] = True
    else:
        dsink, dsrc = defaults.get("default.audio.sink"), defaults.get("default.audio.source")
        if not dsink or not dsrc:
            rep["default_unknown"] = True
        rep["default_bad"] = _is_call_device(dsink) or _is_call_device(dsrc)
    if pulse_defaults is _PULSE:
        pulse_defaults = (_pactl_or_none("get-default-sink"), _pactl_or_none("get-default-source"))
    if pulse_defaults is not None:
        if None in pulse_defaults:
            rep["default_unknown"] = True
        elif any(_is_call_device(d) for d in pulse_defaults):
            rep["default_bad"] = True
    cards = [((o.get("info") or {}).get("props") or {}) for o in objs if str(o.get("type", "")).endswith(":Device")]
    if phone_address:                  # by address: a card may lack device.form-factor (1e)
        phones = [c for c in cards if str(c.get("api.bluez5.address", "")).upper() == phone_address.upper()]
    else:
        phones = [c for c in cards if c.get("device.form-factor") == "phone"]
    if phones:
        rep["rule_loaded"] = any(_has_marker(c) for c in phones)
        if not rep["rule_loaded"]:
            rep["problems"].append("the running WirePlumber has not loaded the routing rule")
    if call_active and not call:
        rep["problems"].append(NO_STREAMS)
    rep["ok"] = not (rep["problems"] or rep["unpinned"] or rep["unrecognized"] or rep["bad_links"]
                     or rep["bad_feeders"] or rep["default_bad"] or rep["default_unknown"])
    rep["violation"] = bool(rep["bad_links"] or rep["bad_feeders"] or rep["unrecognized"])
    rep["safe_unlinked"] = rep["ok"] and not (rep["uplink_linked"] or rep["far_linked"])
    rep["ready"] = rep["ok"] and all(rep[k] for k in ("uplink_linked", "far_linked",
                                                       "player_linked", "recorder_linked"))
    return rep


# The card property only the installed rule file sets: proof that the running
# WirePlumber loaded it. A key of our own, so load order cannot replace it.
RULE_MARKER = ("sparephone.routing-rule", "1")
# The RUNNING WirePlumber keeps the file it loaded at its last start, so a box that has not restarted it since the
# rename still carries the old key on the card: either one is proof.
OLD_RULE_MARKER = _legacy_hook.get("OLD_RULE_MARKER", ("", ""))
NO_STREAMS = "a call is active but no call streams are identified"


def phone_card_present(cards_short, address):
    """Is the phone's own audio card in `pactl list cards short` output?
    Matched by the phone's address (bluez_card.XX_XX_..), never by "any
    bluez_card": another Bluetooth audio device (speakers, a headset) must not
    read as the phone. None when the address or the listing is unknown, so a
    reader that needs a yes or no (the audio watch) declines instead of
    guessing."""
    if not address or cards_short is None:
        return None
    want = ("bluez_card." + address.replace(":", "_")).upper()
    for line in cards_short.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].strip().upper() == want:
            return True
    return False


def other_bluetooth_cards(cards_short, address):
    """How many bluez_card entries are NOT the phone's (a count only, for the
    audio watch's log; never a name or an address). None when unknown."""
    if not address or cards_short is None:
        return None
    want = ("bluez_card." + address.replace(":", "_")).upper()
    names = [p[1].strip().upper() for p in (l.split("\t") for l in cards_short.splitlines()) if len(p) >= 2]
    return sum(1 for n in names if n.startswith("BLUEZ_CARD.") and n != want)


def _has_marker(card):
    return any(str(card.get(k, "")).strip('"') == v for k, v in (RULE_MARKER, OLD_RULE_MARKER) if k)


def _is_call_device(name):
    return name in SINKS or any(name == f"{s}.monitor" for s in SINKS)


def _pactl_or_none(cmd):
    try:
        r = subprocess.run(["pactl", cmd], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None


def _label(nodes, i):
    """A short description of a peer node, never with an address."""
    p = nodes.get(i, {})
    n = str(p.get("node.name", "?"))
    if n.startswith("bluez_"):
        n = n.split(".", 1)[0] + ".<bt>"
    return f"{n} ({p.get('media.class', '?')})"


def sinks_present():
    nodes, *_ = _index(dump())
    return all(sum(1 for p in nodes.values() if p.get("node.name") == s and p.get("media.class") == SINK_CLASS) == 1
               for s in SINKS)


def preflight(objs=None, rule_dir=None, modules_text=None, pulse_defaults=_PULSE):
    """Before any test call: the rule file is installed, no legacy per-call sinks
    are loaded, both sinks exist, the running WirePlumber has loaded OUR rule
    (proof: the phone's card carries the auto-connect value only our file sets),
    and the routing is safe now. Returns (ok, reasons)."""
    reasons = []
    rule_dir = rule_dir or os.path.expanduser("~/.config/wireplumber/wireplumber.conf.d")
    have = [n for n in (WP_RULE, WP_RULE_OLD) if n and os.path.isfile(os.path.join(rule_dir, n))]
    if len(have) == 2:
        reasons.append("both routing files are installed (the old and the new name); run: sparephone migrate")
    elif not have:
        reasons.append("routing rule file not installed")
    if modules_text is None:
        modules_text = subprocess.run(["pactl", "list", "modules", "short"], capture_output=True, text=True,
                                      timeout=3).stdout
    if "sink_name=call_" in modules_text:
        reasons.append("legacy call_* null-sink modules are loaded")
    objs = dump() if objs is None else objs
    rep = check(objs, pulse_defaults=pulse_defaults)
    if not rep["sinks_ok"]:
        reasons.append("call_rx/call_tx sinks missing (PipeWire config not loaded?)")
    cards = [((o.get("info") or {}).get("props") or {}) for o in objs if str(o.get("type", "")).endswith(":Device")]
    phones = [c for c in cards if c.get("device.form-factor") == "phone"]
    if not any(_has_marker(c) for c in phones):
        reasons.append(f"the running WirePlumber has not loaded the routing rule (no {RULE_MARKER[0]} on the phone)")
    if not rep["ok"]:
        reasons.append(f"routing check not ok: {json.dumps({k: rep[k] for k in rep if rep[k] and k != 'checked_at'})}")
    return not reasons, reasons


def main(argv=None):
    """Exit codes for scripts: 0 safe (and linked, with --need-streams);
    1 UNSAFE now (violation, unpinned, ...): hang up at once; 2 graph unreadable;
    3 safe but the call's streams are not (yet) linked: may retry.
    --preflight: 0 ready for a test call, 1 not ready.
    --allow-feeder NAME: also accept NAME as a call_tx feeder (test players)."""
    import sys
    argv = sys.argv[1:] if argv is None else argv
    allow = [argv[argv.index("--allow-feeder") + 1]] if "--allow-feeder" in argv else []
    try:
        if "--preflight" in argv:
            ok, reasons = preflight()
            print("ready" if ok else "NOT READY: " + "; ".join(reasons))
            return 0 if ok else 1
        rep = check(call_active="--call-active" in argv, allow_feeders=allow)
    except Exception as e:
        print(f"cannot read the PipeWire graph: {type(e).__name__}: {e}")
        return 2
    print(json.dumps(rep))
    if not rep["ok"]:
        return 1
    if "--need-streams" in argv and not (rep["call_streams"] and rep["uplink_linked"] and rep["far_linked"]):
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
