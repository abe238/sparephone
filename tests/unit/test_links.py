"""links.check on canned pw-dump graphs and on the real call capture, CLI exit
codes and preflight with subprocess mocked, CallAudio's gatekeeping, and scans
that pin the routing config and the test scripts. No PipeWire needed; graphs
follow the real pw-dump shape (Node/Port/Link/Metadata) checked on this machine;
addresses are fictional or redacted."""
import copy
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import links  # noqa: E402

PHONE = "AA_BB_CC_DD_EE_01"
HEADSET = "11_22_33_44_55_66"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "live-call-e9fd96e.json"
FULL_PIN = {"node.dont-fallback": "true", "node.linger": True, "node.dont-move": "true",
            "node.autoconnect": False, "state.restore-target": "false", "state.restore-props": False}


class Graph:
    def __init__(self, defaults=True, sink="alsa_output.pci", source="alsa_input.pci"):
        self.objs, self.next = [], 100
        if defaults:
            self.objs.append({"id": 1, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
                              "metadata": [{"key": "default.audio.sink", "value": {"name": sink}},
                                           {"key": "default.audio.source", "value": {"name": source}}]})

    def node(self, name, cls, **props):
        """A node; a pid given as application.process.id goes on a Client object
        the node points to via client.id, as in real pw-dump output."""
        pid = props.pop("application.process.id", None)
        if pid is not None:
            c = self.next
            self.next += 1
            self.objs.append({"id": c, "type": "PipeWire:Interface:Client",
                              "info": {"props": {"application.process.id": pid}}})
            props["client.id"] = c
        i = self.next
        self.next += 1
        self.objs.append({"id": i, "type": "PipeWire:Interface:Node",
                          "info": {"props": dict(props, **{"node.name": name, "media.class": cls})}})
        return i

    def port(self, node, name, direction):
        i = self.next
        self.next += 1
        self.objs.append({"id": i, "type": "PipeWire:Interface:Port",
                          "info": {"props": {"node.id": node, "port.name": name, "port.direction": direction}}})
        return i

    def link(self, out_node, out_port, in_node, in_port, state="active"):
        op = self.port(out_node, out_port, "out")
        ip = self.port(in_node, in_port, "in")
        self.objs.append({"id": self.next, "type": "PipeWire:Interface:Link",
                          "info": {"output-node-id": out_node, "output-port-id": op,
                                   "input-node-id": in_node, "input-port-id": ip, "state": state}})
        self.next += 1


def pinned_call(g, uplink_pin=True, far_pin=True, drop=None):
    rx = g.node("call_rx", "Audio/Sink/Internal")
    tx = g.node("call_tx", "Audio/Sink/Internal")
    up_props = {"api.bluez5.profile": "headset-audio-gateway", "factory.name": "api.bluez5.sco.sink"}
    if uplink_pin:
        up_props.update(FULL_PIN, **{"target.object": "call_tx", "stream.capture.sink": "true"})
    far_props = {"api.bluez5.profile": "headset-audio-gateway", "factory.name": "api.bluez5.sco.source"}
    if far_pin:
        far_props.update(FULL_PIN, **{"target.object": "call_rx"})
    if drop:
        role, key = drop
        (up_props if role == "uplink" else far_props).pop(key, None)
    up = g.node(f"bluez_output.{PHONE}.1", "Stream/Input/Audio", **up_props)
    far = g.node(f"bluez_input.{PHONE}.0", "Stream/Output/Audio", **far_props)
    return rx, tx, up, far


def linked_call(g=None, **kw):
    g = g or Graph()
    rx, tx, up, far = pinned_call(g, **kw)
    g.link(tx, "monitor_MONO", up, "input_MONO")
    g.link(far, "output_MONO", rx, "playback_MONO")
    return g, rx, tx, up, far


def check(g, **kw):
    kw.setdefault("pulse_defaults", None)          # never spawn pactl in unit tests
    return links.check(g.objs, **kw)


PHONE_ADDR = "AA:BB:CC:DD:EE:01"


def full_call(g=None):
    """A ready call: the four edges the service makes, with its own player/recorder."""
    g, rx, tx, up, far = linked_call(g)
    for o in g.objs:
        p = (o.get("info") or {}).get("props") or {}
        if "api.bluez5.profile" in p:
            p["api.bluez5.address"] = PHONE_ADDR
    player = g.node("sparephone-tx", "Stream/Output/Audio", **{"application.process.id": 4242})
    rec = g.node("sparephone-rx", "Stream/Input/Audio", **{"application.process.id": 4343})
    g.link(player, "output_MONO", tx, "playback_MONO")
    g.link(rx, "monitor_MONO", rec, "input_MONO")
    return g, rx, tx, up, far, player, rec


OWN = {"player": 4242, "recorder": 4343}


class TestCheck(unittest.TestCase):
    def test_good_pinned_call(self):
        g, *_ = full_call()
        r = check(g, call_active=True, own=OWN, phone_address=PHONE_ADDR)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["ready"])
        self.assertFalse(r["safe_unlinked"])
        self.assertEqual(r["call_streams"], 2)

    def test_safe_unlinked_is_not_ready(self):
        g = Graph()
        pinned_call(g)
        r = check(g)
        self.assertTrue(r["ok"] and r["safe_unlinked"])
        self.assertFalse(r["ready"])

    def test_pid_on_the_node_itself_proves_nothing(self):
        """Seen live: nodes do not carry application.process.id; only the Client does."""
        g, rx, tx, up, far = linked_call()
        g.objs.append({"id": 777, "type": "PipeWire:Interface:Node", "info": {"props": {
            "node.name": "sparephone-tx", "media.class": "Stream/Output/Audio", "application.process.id": 4242}}})
        g.link(777, "output_MONO", tx, "playback_MONO")
        self.assertTrue(check(g, own=OWN)["bad_feeders"])

    def test_player_ownership_needs_pid_name_port_and_direction(self):
        """1c C: a client-chosen node.name proves no ownership."""
        g, *_ = full_call()
        self.assertTrue(check(g, own=OWN)["ok"])
        self.assertTrue(check(g, own={"player": 9999, "recorder": 4343})["bad_feeders"])   # wrong pid
        self.assertTrue(check(g, own={})["bad_feeders"])                                 # not ours
        g2, rx, tx, up, far, player, rec = full_call()
        g2.link(player, "output_MONO", tx, "input_MONO")                                 # wrong port
        self.assertFalse(check(g2, own=OWN)["ok"])

    def test_only_our_recorder_may_read_call_rx(self):
        g, rx, tx, up, far, player, rec = full_call()
        spy = g.node("parec", "Stream/Input/Audio", **{"application.process.id": 1})
        g.link(rx, "monitor_MONO", spy, "input_MONO")
        r = check(g, own=OWN)
        self.assertFalse(r["ok"])
        self.assertTrue(any("call_rx read by" in b for b in r["bad_links"]))
        self.assertFalse(check(full_call()[0], own={"player": 4242})["ok"])              # recorder not ours

    def test_exact_pair_for_the_phone(self):
        g, *_ = full_call()
        other = g.node("bluez_output.11_22.1", "Stream/Input/Audio", **dict(
            FULL_PIN, **{"api.bluez5.profile": "headset-audio-gateway", "factory.name": "api.bluez5.sco.sink",
                         "api.bluez5.address": "11:22:33:44:55:66", "target.object": "call_tx",
                         "stream.capture.sink": "true"}))
        r = check(g, own=OWN, phone_address=PHONE_ADDR)
        self.assertFalse(r["ok"])
        self.assertTrue(any("not from the phone" in p for p in r["problems"]))

    def test_pactl_second_opinion(self):
        g, *_ = full_call()
        self.assertTrue(check(g, own=OWN, pulse_defaults=("alsa_output.x", "alsa_input.x"))["ok"])
        r = check(g, own=OWN, pulse_defaults=(None, "alsa_input.x"))
        self.assertTrue(r["default_unknown"]) ; self.assertFalse(r["ok"])
        self.assertTrue(check(g, own=OWN, pulse_defaults=("alsa_output.x", "call_tx.monitor"))["default_bad"])
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("pactl")):
            self.assertFalse(links.check(g.objs, own=OWN)["ok"])             # pactl failing is unknown

    def test_rule_loaded_proof_in_every_report(self):
        g, *_ = full_call()
        card = {"id": 60, "type": "PipeWire:Interface:Device",
                "info": {"props": {"device.form-factor": "phone", "api.bluez5.address": PHONE_ADDR,
                                   "bluez5.auto-connect": "[ a2dp_sink a2dp_source ]"}}}
        r = links.check(g.objs + [card], own=OWN, pulse_defaults=None)
        self.assertIs(r["rule_loaded"], False)
        self.assertFalse(r["ok"])
        card["info"]["props"][links.RULE_MARKER[0]] = links.RULE_MARKER[1]
        self.assertIs(links.check(g.objs + [card], own=OWN, pulse_defaults=None)["rule_loaded"], True)

    def test_empty_or_unreadable_graph_raises(self):
        for objs in ([], None, "x"):
            with self.assertRaises(Exception, msg=repr(objs)):
                links._index(objs)

    def test_no_sinks_is_not_ok(self):
        r = check(Graph())
        self.assertFalse(r["ok"])
        self.assertFalse(r["sinks_ok"])

    def test_sinks_only_no_call_is_ok(self):
        g = Graph()
        g.node("call_rx", "Audio/Sink/Internal")
        g.node("call_tx", "Audio/Sink/Internal")
        self.assertTrue(check(g)["ok"])

    def test_duplicate_or_wrong_class_sink_is_not_ok(self):
        g, *_ = linked_call()
        g.node("call_tx", "Audio/Source")
        self.assertFalse(check(g)["sinks_ok"])

    def test_identified_by_factory_alone_and_by_profile_alone(self):
        for drop in ("api.bluez5.profile", "factory.name"):
            g, rx, tx, up, far = linked_call()
            for o in g.objs:
                if o["type"].endswith(":Node"):
                    o["info"]["props"].pop(drop, None)
            self.assertEqual(check(g)["call_streams"], 2, drop)

    def test_unrecognized_bluetooth_stream_with_mic_is_unsafe(self):
        """Re-read must-fix: a Stream node neither key recognizes used to be ok."""
        g = Graph()
        g.node("call_rx", "Audio/Sink/Internal")
        g.node("call_tx", "Audio/Sink/Internal")
        n = g.node(f"bluez_output.{PHONE}.1", "Stream/Input/Audio", **{"api.bluez5.profile": "hfp_ag"})
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_FL", n, "input_MONO")
        r = check(g)
        self.assertFalse(r["ok"])
        self.assertTrue(r["unrecognized"])
        self.assertTrue(r["violation"])

    def test_active_call_with_no_call_streams_is_unsafe(self):
        g = Graph()
        g.node("call_rx", "Audio/Sink/Internal")
        g.node("call_tx", "Audio/Sink/Internal")
        self.assertTrue(check(g)["ok"])
        self.assertFalse(check(g, call_active=True)["ok"])

    def test_each_pin_property_is_required(self):
        for role, key in [("uplink", "target.object"), ("uplink", "stream.capture.sink"),
                          ("uplink", "node.dont-fallback"), ("uplink", "node.linger"),
                          ("uplink", "node.dont-move"), ("uplink", "node.autoconnect"),
                          ("uplink", "state.restore-target"), ("uplink", "state.restore-props"),
                          ("far", "target.object"), ("far", "node.dont-fallback"), ("far", "node.dont-move"),
                          ("far", "node.autoconnect"), ("far", "state.restore-props")]:
            g = Graph()
            pinned_call(g, drop=(role, key))
            r = check(g)
            self.assertFalse(r["ok"], (role, key))
            self.assertTrue(any(role in u and key in u for u in r["unpinned"]), (role, key, r["unpinned"]))

    def test_autoconnect_true_or_absent_is_unpinned(self):
        """1c: absent means the session manager links it (autoconnect defaults true)."""
        for value in (True, "true", None):
            g = Graph()
            rx, tx, up, far = pinned_call(g)
            props = next(o for o in g.objs if o["id"] == up)["info"]["props"]
            if value is None:
                props.pop("node.autoconnect")
            else:
                props["node.autoconnect"] = value
            self.assertFalse(check(g)["ok"], value)

    def test_plain_audio_sink_call_sinks_are_not_ok(self):
        """1c: a call sink of class Audio/Sink could become the default output."""
        g = Graph()
        g.node("call_rx", "Audio/Sink")
        g.node("call_tx", "Audio/Sink")
        self.assertFalse(check(g)["sinks_ok"])

    def test_far_side_with_the_wrong_target(self):
        g = Graph()
        rx, tx, up, far = pinned_call(g)
        next(o for o in g.objs if o["id"] == far)["info"]["props"]["target.object"] = "call_tx"
        self.assertFalse(check(g)["ok"])

    def test_laptop_mic_on_uplink(self):
        g, rx, tx, up, far = linked_call()
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_FL", up, "input_MONO")
        r = check(g)
        self.assertFalse(r["ok"])
        self.assertTrue(r["violation"])

    def test_bluetooth_headset_mic_on_uplink_is_a_violation(self):
        g, rx, tx, up, far = linked_call()
        hs = g.node(f"bluez_input.{HEADSET}.0", "Audio/Source", **{"api.bluez5.profile": "headset-head-unit"})
        g.link(hs, "capture_MONO", up, "input_MONO")
        r = check(g)
        self.assertFalse(r["ok"])
        self.assertFalse(any(PHONE in b or HEADSET in b for b in r["bad_links"]))

    def test_uplink_fed_by_call_rx_monitor_is_bad(self):
        g, rx, tx, up, far = linked_call()
        g.link(rx, "monitor_MONO", up, "input_MONO")       # would loop the caller back to themselves
        self.assertFalse(check(g)["ok"])

    def test_uplink_fed_by_a_non_monitor_port_is_bad(self):
        g = Graph()
        rx, tx, up, far = pinned_call(g)
        g.link(tx, "playback_MONO", up, "input_MONO")
        self.assertFalse(check(g)["ok"])

    def test_far_side_into_a_non_playback_port_is_not_linked(self):
        g = Graph()
        rx, tx, up, far = pinned_call(g)
        g.link(far, "output_MONO", rx, "monitor_MONO")
        r = check(g)
        self.assertFalse(r["far_linked"])
        self.assertFalse(r["ok"])

    def test_link_out_of_the_uplink_is_a_violation(self):
        g, rx, tx, up, far = linked_call()
        spk = g.node("alsa_output.pci", "Audio/Sink")
        g.link(up, "monitor_MONO", spk, "playback_FL")
        self.assertFalse(check(g)["ok"])

    def test_far_side_into_laptop_speaker(self):
        g, rx, tx, up, far = linked_call()
        spk = g.node("alsa_output.pci", "Audio/Sink")
        g.link(far, "output_MONO", spk, "playback_FL")
        self.assertFalse(check(g)["ok"])

    def test_inactive_links_do_not_count_as_linked(self):
        g = Graph()
        rx, tx, up, far = pinned_call(g)
        g.link(tx, "monitor_MONO", up, "input_MONO", state="error")
        g.link(far, "output_MONO", rx, "playback_MONO", state="paused")
        r = check(g)
        self.assertTrue(r["ok"])
        self.assertFalse(r["uplink_linked"] or r["far_linked"])

    def test_link_with_unknown_endpoint_is_bad(self):
        g, rx, tx, up, far = linked_call()
        g.objs.append({"id": 999, "type": "PipeWire:Interface:Link",
                       "info": {"output-node-id": 12345, "output-port-id": 6789, "input-node-id": up,
                                "input-port-id": 6790, "state": "active"}})
        self.assertFalse(check(g)["ok"])

    def test_call_tx_feeders(self):
        g, rx, tx, up, far = linked_call()
        browser = g.node("Firefox", "Stream/Output/Audio")
        g.link(browser, "output_FL", tx, "input_MONO")    # any port, not only playback_*
        self.assertTrue(check(g)["bad_feeders"])
        g2, rx2, tx2, up2, far2 = linked_call()
        fake = g2.node("sparephone-tx", "Audio/Source", **{"application.process.id": 4242})   # wrong class
        g2.link(fake, "capture_MONO", tx2, "playback_MONO")
        self.assertTrue(check(g2, own=OWN)["bad_feeders"])
        g4, rx4, tx4, up4, far4 = linked_call()
        idle = g4.node("Firefox", "Stream/Output/Audio")
        g4.link(idle, "output_FL", tx4, "playback_MONO")  # a second feeder while idle: still unsafe
        self.assertTrue(check(g4)["violation"])
        g3, rx3, tx3, up3, far3 = linked_call()
        t = g3.node("sparephone-test-tx", "Stream/Output/Audio")
        g3.link(t, "output_MONO", tx3, "playback_MONO")
        self.assertFalse(check(g3)["ok"])                  # the test player needs the flag
        self.assertTrue(check(g3, allow_feeders=("sparephone-test-tx",))["ok"])

    def test_call_sinks_as_default_and_unknown_default(self):
        for sink, source in (("call_tx", "alsa_input.pci"), ("call_rx", "alsa_input.pci"),
                             ("alsa_output.pci", "call_tx.monitor"), ("alsa_output.pci", "call_rx.monitor")):
            g, *_ = linked_call(Graph(sink=sink, source=source))
            self.assertTrue(check(g)["default_bad"], (sink, source))
        g, *_ = linked_call(Graph(defaults=False))
        r = check(g)
        self.assertTrue(r["default_unknown"])
        self.assertFalse(r["ok"])

    def test_headset_and_phone_media_are_not_call_streams(self):
        g, rx, tx, up, far = linked_call()
        hs_out = g.node(f"bluez_output.{HEADSET}.1", "Audio/Sink", **{"api.bluez5.profile": "a2dp-sink"})
        browser = g.node("Firefox", "Stream/Output/Audio")
        g.link(browser, "output_FL", hs_out, "playback_FL")
        media = g.node(f"bluez_input.{PHONE}.2", "Stream/Output/Audio", **{"api.bluez5.profile": "a2dp-source"})
        spk = g.node("alsa_output.pci", "Audio/Sink")
        g.link(media, "output_FL", spk, "playback_FL")
        r = check(g)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["call_streams"], 2)


class TestRealCapture(unittest.TestCase):
    """The pw-dump captured during a real call on e9fd96e (unpinned, legacy sinks)."""

    def objs(self):
        """The capture predates 1c: its call_rx/call_tx were plain Audio/Sink pulse
        modules. Give them the 1c class so the real streams and links are judged."""
        objs = json.loads(FIXTURE.read_text())
        sinks = set()
        for o in objs:
            p = (o.get("info") or {}).get("props") or {}
            if p.get("node.name") in ("call_rx", "call_tx"):
                p["media.class"] = "Audio/Sink/Internal"
                sinks.add(o["id"])
        for o in objs:                                   # their stereo ports -> the 1c mono ports
            p = (o.get("info") or {}).get("props") or {}
            if o["type"].endswith(":Port") and p.get("node.id") in sinks:
                p["port.name"] = p["port.name"].replace("_FL", "_MONO").replace("_FR", "_MONO")
        return objs

    def test_real_streams_are_identified_and_unpinned(self):
        r = links.check(self.objs(), call_active=True, pulse_defaults=None)
        self.assertEqual(r["call_streams"], 2)
        self.assertTrue(r["uplink_linked"] and r["far_linked"])     # real active links, FL/FR ports
        self.assertFalse(r["ok"])
        self.assertTrue(any(u.startswith("uplink") and "target.object" in u for u in r["unpinned"]))

    def test_real_streams_identified_by_each_key_alone(self):
        for drop in ("api.bluez5.profile", "factory.name"):
            objs = self.objs()
            for o in objs:
                ((o.get("info") or {}).get("props") or {}).pop(drop, None)
            self.assertEqual(links.check(objs, pulse_defaults=None)["call_streams"], 2, drop)

    def test_real_capture_with_the_pin_added_is_ok(self):
        objs = self.objs()
        for o in objs:
            p = (o.get("info") or {}).get("props") or {}
            if p.get("api.bluez5.profile") == "headset-audio-gateway" and str(p.get("media.class", "")).startswith("Stream/"):
                up = "Input" in p["media.class"]
                p.update(FULL_PIN, **{"target.object": "call_tx" if up else "call_rx"})
                if up:
                    p["stream.capture.sink"] = "true"
            if o["type"].endswith(":Device") and p.get("device.form-factor") == "phone":
                p[links.RULE_MARKER[0]] = links.RULE_MARKER[1]   # what the installed rule sets
        self.assertTrue(links.check(objs, call_active=True, pulse_defaults=None)["ok"])

    def test_real_capture_shows_the_rule_not_loaded(self):
        r = links.check(self.objs(), pulse_defaults=None)
        self.assertIs(r["rule_loaded"], False)


class TestCli(unittest.TestCase):
    def run_main(self, out, argv=(), code=0):
        side = None
        if code:
            import subprocess
            side = subprocess.CalledProcessError(code, ["pw-dump"])
        res = mock.Mock(stdout=out, returncode=code)
        with mock.patch("subprocess.run", return_value=res, side_effect=side):
            return links.main(list(argv))

    def test_unreadable_is_2(self):
        for out in ("", "[]", "garbage"):
            self.assertEqual(self.run_main(out), 2, out)
        self.assertEqual(self.run_main("[{}]", code=1), 2)

    def test_exit_codes(self):
        g, *_ = linked_call()
        self.assertEqual(self.run_main(json.dumps(g.objs), ["--need-streams"]), 0)
        g2 = Graph()
        pinned_call(g2)                                    # pinned, not linked yet
        self.assertEqual(self.run_main(json.dumps(g2.objs), ["--need-streams"]), 3)
        g3, rx, tx, up, far = linked_call()
        mic = g3.node("alsa_input.pci", "Audio/Source")
        g3.link(mic, "capture_FL", up, "input_MONO")
        self.assertEqual(self.run_main(json.dumps(g3.objs), ["--need-streams"]), 1)
        g4 = Graph()
        pinned_call(g4, uplink_pin=False)
        self.assertEqual(self.run_main(json.dumps(g4.objs), ["--need-streams"]), 1)

    def test_preflight(self):
        g = Graph()
        g.node("call_rx", "Audio/Sink/Internal")
        g.node("call_tx", "Audio/Sink/Internal")
        phone = {"id": 50, "type": "PipeWire:Interface:Device",
                 "info": {"props": {"device.form-factor": "phone", "bluez5.auto-connect": "[ a2dp_sink a2dp_source ]"}}}
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            ok, why = links.preflight(g.objs + [phone], pulse_defaults=None, rule_dir=d, modules_text="")
            self.assertFalse(ok)
            self.assertTrue(any("not installed" in w for w in why))
            self.assertTrue(any("not loaded the routing rule" in w for w in why))
            Path(d, links.WP_RULE).write_text("x")
            phone["info"]["props"][links.RULE_MARKER[0]] = links.RULE_MARKER[1]
            self.assertEqual(links.preflight(g.objs + [phone], pulse_defaults=None, rule_dir=d, modules_text=""), (True, []))
            if links.WP_RULE_OLD:                    # only where the legacy folder exists
                # a box that has not restarted WirePlumber since the rename still carries the OLD key on the card, and its
                # rule file may still have the OLD name: both are accepted; both files together are not
                del phone["info"]["props"][links.RULE_MARKER[0]]
                phone["info"]["props"][links.OLD_RULE_MARKER[0]] = links.OLD_RULE_MARKER[1]
                Path(d, links.WP_RULE).unlink()
                Path(d, links.WP_RULE_OLD).write_text("x")
                self.assertEqual(links.preflight(g.objs + [phone], pulse_defaults=None, rule_dir=d, modules_text=""), (True, []))
                Path(d, links.WP_RULE).write_text("x")
                ok, why = links.preflight(g.objs + [phone], pulse_defaults=None, rule_dir=d, modules_text="")
                self.assertFalse(ok)
                self.assertTrue(any("both routing files" in w for w in why), why)
                Path(d, links.WP_RULE_OLD).unlink()
            phone["info"]["props"][links.RULE_MARKER[0]] = links.RULE_MARKER[1]
            ok, why = links.preflight(g.objs + [phone], pulse_defaults=None, rule_dir=d, modules_text="12\tmodule-null-sink\tsink_name=call_rx")
            self.assertFalse(ok)


class TestPhoneCardPresent(unittest.TestCase):
    """Peer review of e43576f: link.card was true for ANY bluez_card, so another
    Bluetooth audio device (the owner's speakers) made the audio watch read
    healthy while the phone had no card."""
    PHONE = "40:00:00:00:00:01"           # fictional
    OTHER = "40:00:00:00:00:99"

    def cards(self, *addrs):
        lines = ["34336\talsa_card.pci-0000_00_1f.3\talsa"]
        for i, a in enumerate(addrs):
            lines.append(f"{34400 + i}\tbluez_card.{a.replace(':', '_')}\tmodule-bluez5-device.c")
        return "\n".join(lines) + "\n"

    def test_another_bluetooth_card_is_not_the_phone(self):
        self.assertIs(links.phone_card_present(self.cards(self.OTHER), self.PHONE), False)

    def test_only_the_phone(self):
        self.assertIs(links.phone_card_present(self.cards(self.PHONE), self.PHONE), True)

    def test_both(self):
        self.assertIs(links.phone_card_present(self.cards(self.OTHER, self.PHONE), self.PHONE), True)

    def test_no_bluetooth_card(self):
        self.assertIs(links.phone_card_present(self.cards(), self.PHONE), False)

    def test_case_and_a_prefix_never_match_a_longer_name(self):
        self.assertIs(links.phone_card_present(self.cards(self.PHONE.lower()), self.PHONE), True)
        longer = self.cards(self.PHONE).replace("_01\t", "_01_x\t")
        self.assertIs(links.phone_card_present(longer, self.PHONE), False)

    def test_other_bluetooth_cards_are_counted_never_named(self):
        self.assertEqual(links.other_bluetooth_cards(self.cards(self.OTHER, self.PHONE), self.PHONE), 1)
        self.assertEqual(links.other_bluetooth_cards(self.cards(self.PHONE), self.PHONE), 0)
        self.assertEqual(links.other_bluetooth_cards(self.cards(self.OTHER), self.PHONE), 1)
        self.assertIsNone(links.other_bluetooth_cards(None, self.PHONE))
        self.assertIsNone(links.other_bluetooth_cards(self.cards(self.OTHER), None))

    def test_unknown_address_or_listing_is_unknown_not_false(self):
        """None, not False: the audio watch then declines (no_card_field) instead
        of restarting the owner's audio on a guess."""
        self.assertIsNone(links.phone_card_present(self.cards(self.PHONE), None))
        self.assertIsNone(links.phone_card_present(None, self.PHONE))


def _stub_dbus_if_missing():
    """Run the CallAudio gate tests even without dbus/gi (they must never skip silently)."""
    try:
        import dbus  # noqa: F401
        from gi.repository import GLib  # noqa: F401
    except ImportError:
        import types
        for name in ("dbus", "dbus.mainloop", "dbus.mainloop.glib", "gi", "gi.repository"):
            sys.modules.setdefault(name, types.ModuleType(name))
        sys.modules["gi.repository"].GLib = types.SimpleNamespace(MainLoop=object, idle_add=lambda f: None)
        sys.modules["dbus.mainloop.glib"].DBusGMainLoop = lambda **k: None


class TestCallAudioGate(unittest.TestCase):
    def setUp(self):
        _stub_dbus_if_missing()
        from sparephone import backend_dbus
        self.bd = backend_dbus

    def test_prepare_refuses_unsafe_routing(self):
        g = Graph()
        pinned_call(g, uplink_pin=False)
        with mock.patch.object(self.bd, "_pactl", return_value=""), \
                mock.patch.object(links, "dump", return_value=g.objs):
            with self.assertRaises(RuntimeError):
                self.bd.CallAudio.prepare()

    def test_prepare_refuses_missing_sinks_and_legacy_modules(self):
        with mock.patch.object(self.bd, "_pactl", return_value=""), \
                mock.patch.object(links, "dump", return_value=Graph().objs):
            with self.assertRaises(RuntimeError):
                self.bd.CallAudio.prepare()
        with mock.patch.object(self.bd, "_pactl", return_value="7\tmodule-null-sink\tsink_name=call_tx"):
            with self.assertRaises(RuntimeError):
                self.bd.CallAudio.prepare()

    def test_attach_waits_then_raises_on_bad_routing(self):
        # 1e: never the live audio server or real pw-play/pw-record from a unit test
        spawned = []
        p = mock.patch.object(self.bd, "_spawn", side_effect=lambda argv, **kw: spawned.append(argv) or
                              mock.Mock(pid=1, poll=lambda: None, stdin=mock.Mock(fileno=lambda: 0),
                                        stdout=mock.Mock()))
        p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch.object(self.bd, "bind_private_unix", return_value=mock.Mock())
        p2.start()
        self.addCleanup(p2.stop)
        p3 = mock.patch.object(self.bd.threading, "Thread")
        p3.start()
        self.addCleanup(p3.stop)
        p4 = mock.patch.object(self.bd.os, "set_blocking")
        p4.start()
        self.addCleanup(p4.stop)
        a = self.bd.CallAudio()
        g = Graph()
        pinned_call(g)
        self.assertFalse(a.attach(links.check(g.objs, pulse_defaults=None)))   # pinned, not linked yet: wait
        self.assertFalse(a.attach({"unreadable": True, "ok": False}))
        g2, rx, tx, up, far = linked_call()
        mic = g2.node("alsa_input.x", "Audio/Source")
        g2.link(mic, "capture_FL", up, "input_MONO")
        with self.assertRaises(RuntimeError):
            a.attach(links.check(g2.objs, pulse_defaults=None))

    def test_players_carry_their_names_and_no_autoconnect(self):
        src = (ROOT / "sparephone/backend_dbus.py").read_text()
        self.assertNotIn('"pacat"', src)
        self.assertNotIn('"parec"', src)
        for tool, const in (("pw-play", "links.TX_PLAYER"), ("pw-record", "links.RX_RECORDER")):
            call = re.search(r'_spawn\(\["%s".*?\]' % tool, src, re.S)
            self.assertIsNotNone(call, tool)
            self.assertIn("node.autoconnect = false", call.group(0), tool)
            self.assertIn(const, src[call.start(): call.start() + 400], tool)


def _code(path):
    """File text with comments removed (a commented-out line must not satisfy a scan)."""
    return "\n".join(l.split("#", 1)[0] for l in Path(path).read_text().splitlines())


class TestConfigPins(unittest.TestCase):
    def test_routing_rules(self):
        conf = _code(ROOT / "config/wireplumber/60-sparephone-call-routing.conf")
        rules = conf.split("{ matches")
        up = next(r for r in rules if "api.bluez5.sco.sink" in r)
        far = next(r for r in rules if "api.bluez5.sco.source" in r)
        self.assertIn('factory.name = "api.bluez5.sco.sink"', up)
        self.assertIn('factory.name = "api.bluez5.sco.source"', far)
        for r, target in ((up, "call_tx"), (far, "call_rx")):
            self.assertIn('api.bluez5.profile = "headset-audio-gateway"', r)
            self.assertRegex(r, rf'target\.object\s*=\s*"{target}"')
            for key in links.PIN_TRUE:
                self.assertRegex(r, rf"{re.escape(key)}\s*=\s*true")
            for key in links.PIN_FALSE:
                self.assertRegex(r, rf"{re.escape(key)}\s*=\s*false")
            for bad in ("node.description", "media.class", "node.name", "node.dont-reconnect"):
                self.assertNotIn(bad, r)
        self.assertRegex(up, r"stream\.capture\.sink\s*=\s*true")

    def test_card_rule_is_limited_to_the_phones_address(self):
        conf = _code(ROOT / "config/wireplumber/60-sparephone-call-routing.conf")
        card = next(r for r in conf.split("{ matches") if "sparephone.routing-rule" in r)
        self.assertIn('api.bluez5.address = "@PHONE_ADDRESS@"', card)
        self.assertRegex(card, r'sparephone\.routing-rule\s*=\s*"1"')           # the load proof
        self.assertNotIn("bluez5.auto-connect", card.split("actions")[1])       # nothing to fight over
        self.assertRegex(card, r"bluez5\.hw-volume\s*=\s*\[\s*\]")

    def test_the_proof_does_not_depend_on_load_order(self):
        """2026-11-22 live: a user rule for every bluez_card, loading after ours,
        replaced bluez5.auto-connect, so the old proof read 'not loaded'."""
        g, *_ = full_call()
        card = {"id": 78, "type": "PipeWire:Interface:Device",
                "info": {"props": {"api.bluez5.address": PHONE_ADDR, "device.form-factor": "phone",
                                   "bluez5.auto-connect": "[ a2dp_sink a2dp_source ]",
                                   links.RULE_MARKER[0]: links.RULE_MARKER[1]}}}
        r = links.check(g.objs + [card], own=OWN, pulse_defaults=None, phone_address=PHONE_ADDR)
        self.assertIs(r["rule_loaded"], True)
        del card["info"]["props"][links.RULE_MARKER[0]]
        r = links.check(g.objs + [card], own=OWN, pulse_defaults=None, phone_address=PHONE_ADDR)
        self.assertIs(r["rule_loaded"], False)

    def test_sinks(self):
        conf = _code(ROOT / "config/pipewire/50-sparephone-sinks.conf")
        for name in links.SINKS:
            self.assertRegex(conf, rf'node\.name\s*=\s*"{name}"')
        self.assertEqual(len(re.findall(r'media\.class\s*=\s*"Audio/Sink/Internal"', conf)), 2)


class TestUnknownIsNotOk(unittest.TestCase):
    """1e: unknown must never read as fine."""

    def test_duplicate_or_empty_default_metadata_is_unknown(self):
        g, *_ = full_call()
        meta = next(o for o in g.objs if o["type"].endswith(":Metadata"))
        dup = copy.deepcopy(meta)
        dup["id"] = 2
        r = links.check(g.objs + [dup], own=OWN, pulse_defaults=None)
        self.assertTrue(r["default_unknown"])
        self.assertFalse(r["ok"])
        meta2 = copy.deepcopy(meta)
        meta2["metadata"] = []
        objs = [o for o in g.objs if o is not meta] + [meta2]
        r = links.check(objs, own=OWN, pulse_defaults=None)
        self.assertTrue(r["default_unknown"])
        self.assertFalse(r["ok"])

    def test_an_unknown_address_is_not_ok_when_required(self):
        g, *_ = full_call()
        self.assertTrue(links.check(g.objs, own=OWN, pulse_defaults=None)["ok"])   # tools may omit it
        r = links.check(g.objs, own=OWN, pulse_defaults=None, require_address=True)
        self.assertFalse(r["ok"])
        self.assertIn("address is unknown", " ".join(r["problems"]))

    def test_a_card_without_form_factor_is_found_by_address(self):
        g, *_ = full_call()
        card = {"id": 77, "type": "PipeWire:Interface:Device",
                "info": {"props": {"api.bluez5.address": PHONE.replace("_", ":"),
                                   links.RULE_MARKER[0]: links.RULE_MARKER[1]}}}
        r = links.check(g.objs + [card], own=OWN, pulse_defaults=None, phone_address=PHONE.replace("_", ":"))
        self.assertIs(r["rule_loaded"], True)


class TestNothingTouchesCallsOutsideTheService(unittest.TestCase):
    """1e: tests/call_test.sh and answer_test.sh are gone (answer_test.sh
    answered ANY caller, call_test.sh's exit trap sent HangupAll on any single
    call, and neither could complete a call under 1c). Every call action goes
    through the service and its policy (e2e_service.py, the command line). No script
    may Dial, Answer, Hangup, HangupAll or SendTones on its own."""

    ACTIONS = re.compile(r"\b(Dial|Answer|HangupAll|Hangup|SendTones|Deflect|Transfer)\b\s*\(|"
                         r"VoiceCall(Manager)?\s+(Dial|Answer|Hangup|HangupAll|SendTones)")

    def test_the_call_scripts_are_gone(self):
        for name in ("call_test.sh", "answer_test.sh"):
            self.assertFalse((ROOT / "tests" / name).exists(), name)

    def test_no_script_acts_on_calls_directly(self):
        files = [p for d in ("tests", "bin") for p in (ROOT / d).iterdir()
                 if p.is_file() and p.suffix in ("", ".py", ".sh")]
        for p in files:
            src = _code(p)
            self.assertIsNone(self.ACTIONS.search(src), f"{p.name} acts on a call outside the service")


if __name__ == "__main__":
    unittest.main()


class TestUplinkFacts(unittest.TestCase):
    """What the routing report and the pure helpers say about the phone's uplink
    node, for the microphone rule. Pure: runs anywhere."""

    def call(self, serial=7001, mute=None):
        g, rx, tx, up, far, player, rec = full_call()
        info = next(o for o in g.objs if o["id"] == up)["info"]
        info["props"]["object.serial"] = serial
        if mute is not None:
            info["params"] = {"Props": [{"mute": mute}]}
        return g, tx, up

    def test_the_report_names_the_node_its_serial_and_its_mute(self):
        g, tx, up = self.call(serial=7001, mute=False)
        rep = check(g, phone_address=PHONE_ADDR)
        self.assertEqual((rep["uplink_node"], rep["uplink_serial"], rep["uplink_muted"]), (up, 7001, False))
        self.assertEqual(rep["uplink_foreign_links"], [])

    def test_a_node_without_a_readable_mute_value_says_none_never_false(self):
        g, tx, up = self.call()
        self.assertIsNone(check(g, phone_address=PHONE_ADDR)["uplink_muted"])
        info = next(o for o in g.objs if o["id"] == up)["info"]
        info["params"] = {"Props": [{"mute": "yes"}]}
        self.assertIsNone(check(g, phone_address=PHONE_ADDR)["uplink_muted"])

    def test_two_uplink_nodes_name_none(self):
        g, tx, up = self.call()
        g.node(f"bluez_output.{PHONE}.2", "Stream/Input/Audio",
               **{"factory.name": "api.bluez5.sco.sink", "api.bluez5.address": PHONE_ADDR,
                  "api.bluez5.profile": "headset-audio-gateway", "object.serial": 7002})
        rep = check(g, phone_address=PHONE_ADDR)
        self.assertEqual((rep["uplink_node"], rep["uplink_serial"], rep["uplink_muted"]), (None, None, None))

    def test_a_node_without_a_serial_names_none(self):
        g, rx, tx, up, far, player, rec = full_call()
        self.assertIsNone(check(g, phone_address=PHONE_ADDR)["uplink_node"])

    def test_no_address_names_no_node_and_no_foreign_link(self):
        g, tx, up = self.call()
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_MONO", up, "input_MONO")
        rep = check(g)
        self.assertIsNone(rep["uplink_node"])
        self.assertEqual(rep["uplink_foreign_links"], [])
        self.assertEqual(links.foreign_uplink_links(g.objs, None), [])

    def test_foreign_links_are_listed_and_our_own_monitor_link_is_not(self):
        g, tx, up = self.call()
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_MONO", up, "input_MONO")
        foreign = g.objs[-1]["id"]
        rep = check(g, phone_address=PHONE_ADDR)
        self.assertEqual(rep["uplink_foreign_links"], [foreign])
        self.assertTrue(rep["violation"])

    def test_a_link_from_an_unknown_endpoint_into_the_uplink_is_foreign(self):
        g, tx, up = self.call()
        g.objs.append({"id": 900, "type": "PipeWire:Interface:Link",
                       "info": {"output-node-id": 12345, "output-port-id": 12346,
                                "input-node-id": up, "input-port-id": 12347, "state": "active"}})
        self.assertEqual(links.foreign_uplink_links(g.objs, PHONE_ADDR), [900])

    def test_any_monitor_port_of_call_tx_is_our_own_link(self):
        """The recorded real call has the service's links on monitor_FL and monitor_FR."""
        g, tx, up = self.call()
        g.link(tx, "monitor_FL", up, "input_FL")
        self.assertEqual(links.foreign_uplink_links(g.objs, PHONE_ADDR), [])

    def test_a_link_from_call_tx_through_another_port_is_foreign(self):
        g, tx, up = self.call()
        g.link(tx, "playback_MONO", up, "input_MONO")
        self.assertEqual(len(links.foreign_uplink_links(g.objs, PHONE_ADDR)), 1)

    def test_links_into_other_nodes_are_never_listed(self):
        g, tx, up = self.call()
        mic = g.node("alsa_input.pci", "Audio/Source")
        spk = g.node("alsa_output.pci", "Audio/Sink")
        g.link(mic, "capture_MONO", spk, "playback_MONO")
        self.assertEqual(links.foreign_uplink_links(g.objs, PHONE_ADDR), [])

    def test_another_phones_uplink_is_not_ours_to_touch(self):
        g, tx, up = self.call()
        other = g.node("bluez_output.other.1", "Stream/Input/Audio",
                       **{"factory.name": "api.bluez5.sco.sink", "api.bluez5.address": "11:22:33:44:55:66"})
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_MONO", other, "input_MONO")
        self.assertEqual(links.foreign_uplink_links(g.objs, PHONE_ADDR), [])

    def test_a_negative_or_odd_link_id_is_never_listed(self):
        g, tx, up = self.call()
        for bad in (-1, True, "7", None):
            g.objs.append({"id": bad, "type": "PipeWire:Interface:Link",
                           "info": {"output-node-id": 5, "output-port-id": 6, "input-node-id": up,
                                    "input-port-id": 7, "state": "active"}})
        self.assertEqual(links.foreign_uplink_links(g.objs, PHONE_ADDR), [])

    def test_find_by_serial_sees_a_node_the_report_cannot_name(self):
        g, tx, up = self.call(serial=7001)
        g.node(f"bluez_output.{PHONE}.2", "Stream/Input/Audio",
               **{"factory.name": "api.bluez5.sco.sink", "api.bluez5.address": PHONE_ADDR, "object.serial": 7002})
        self.assertIsNone(check(g, phone_address=PHONE_ADDR)["uplink_node"])
        self.assertEqual(links.find_by_serial(g.objs, 7001)[0], up)
        self.assertIsNone(links.find_by_serial(g.objs, 7999))

    def test_remove_runs_pw_link_only_for_ids_of_its_own_fresh_read(self):
        g, tx, up = self.call()
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_MONO", up, "input_MONO")
        lid = g.objs[-1]["id"]
        ran = []

        def run(argv, **kw):
            ran.append(argv)
            return mock.Mock(returncode=0)
        out = links.remove_foreign_uplink_links(PHONE_ADDR, dump_fn=lambda: g.objs, run=run)
        self.assertEqual(out, {"read": True, "found": 1, "removed": 1})
        self.assertEqual(ran, [["pw-link", "-d", str(lid)]])

    def test_remove_with_an_unreadable_graph_touches_nothing(self):
        ran = []

        def boom():
            raise ValueError("no graph")
        out = links.remove_foreign_uplink_links(PHONE_ADDR, dump_fn=boom, run=lambda *a, **k: ran.append(a))
        self.assertEqual(out, {"read": False, "found": 0, "removed": 0})
        self.assertEqual(ran, [])

    def test_remove_counts_only_commands_that_succeeded_and_never_raises(self):
        g, tx, up = self.call()
        mic = g.node("alsa_input.pci", "Audio/Source")
        g.link(mic, "capture_MONO", up, "input_MONO")

        def run(argv, **kw):
            raise OSError("pw-link missing")
        out = links.remove_foreign_uplink_links(PHONE_ADDR, dump_fn=lambda: g.objs, run=run)
        self.assertEqual(out, {"read": True, "found": 1, "removed": 0})

    def test_remove_is_bounded(self):
        g, tx, up = self.call()
        for _ in range(12):
            g.link(g.node("alsa_input.pci", "Audio/Source"), "capture_MONO", up, "input_MONO")
        ran = []
        out = links.remove_foreign_uplink_links(PHONE_ADDR, dump_fn=lambda: g.objs,
                                                run=lambda argv, **k: ran.append(argv) or mock.Mock(returncode=0))
        self.assertEqual((out["found"], len(ran)), (12, 8))
