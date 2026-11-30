"""The pure parts of the microphone rule (sparephone/uplink.py):
the proof of sole ownership, the owner record, the per-poll justification and the
guard's clearing. No D-Bus, no PipeWire: these run on any machine."""
import os
import stat
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sparephone import links, uplink  # noqa: E402

OURS = {"path": "/call/1", "state": "active", "number": "+12065550100", "seen_seq": 5}
OWNED = {"path": "/call/1", "call_id": "c1", "number": "+12065550100", "seen_seq": 5, "direction": "outgoing"}
REPORT = {"uplink_node": 77, "uplink_serial": 7001, "uplink_muted": False}


def calls(*cs):
    return {c["path"]: dict(c) for c in cs}


class TestProof(unittest.TestCase):
    def prove(self, a=None, report=None, b=None, owned=OWNED, owned_after=OWNED):
        a = calls(OURS) if a is None else a
        b = calls(OURS) if b is None else b
        return uplink.prove_sole_owner(a, REPORT if report is None else report, b, owned, owned_after)

    def test_exactly_our_call_on_both_reads_is_proof(self):
        ok, p = self.prove()
        self.assertTrue(ok)
        self.assertEqual((p["serial"], p["node"], p["call_path"], p["call_id"], p["seen_seq"]),
                         (7001, 77, "/call/1", "c1", 5))

    def refused(self, why, **kw):
        ok, reason = self.prove(**kw)
        self.assertFalse(ok)
        self.assertIn(why, reason)

    def test_an_unreadable_list_on_either_read_is_no_proof(self):
        ok, reason = uplink.prove_sole_owner(None, REPORT, calls(OURS), OWNED, OWNED)
        self.assertFalse(ok)
        self.assertIn("unreadable", reason)
        ok, reason = uplink.prove_sole_owner(calls(OURS), REPORT, None, OWNED, OWNED)
        self.assertFalse(ok)
        self.assertIn("unreadable", reason)

    def test_any_other_call_in_any_state_is_no_proof(self):
        for state in ("incoming", "waiting", "held", "active", "dialing", "alerting", "disconnected"):
            other = {"path": "/call/2", "state": state, "number": "", "seen_seq": 6}
            self.refused("another call", a=calls(OURS, other))
            self.refused("another call", b=calls(OURS, other))

    def test_an_empty_list_is_no_proof(self):
        self.refused("our call is not listed", a={})
        self.refused("our call is not listed", b={})

    def test_a_different_path_is_no_proof(self):
        moved = dict(OURS, path="/call/9")
        self.refused("our call is not listed", a=calls(moved))

    def test_the_first_seen_marker_must_match_the_record_and_both_reads(self):
        self.refused("different call", a=calls(dict(OURS, seen_seq=6)))
        self.refused("different call", b=calls(dict(OURS, seen_seq=6)))
        self.refused("different call", owned=dict(OWNED, seen_seq=4), owned_after=dict(OWNED, seen_seq=4))

    def test_a_record_without_a_marker_is_no_proof(self):
        o = dict(OWNED, seen_seq=None)
        self.refused("first-seen marker", owned=o, owned_after=o)

    def test_numbers_must_agree_when_both_are_known(self):
        self.refused("different call", a=calls(dict(OURS, number="+12065550199")))
        self.refused("different call", a=calls(dict(OURS, number="")))
        ok, _ = self.prove(owned=dict(OWNED, number=""), owned_after=dict(OWNED, number=""))
        self.assertTrue(ok)

    def test_our_call_disconnected_is_no_proof(self):
        self.refused("ending", a=calls(dict(OURS, state="disconnected")))

    def test_ownership_must_be_unchanged_after_the_second_read(self):
        self.refused("ownership", owned_after=None)
        self.refused("ownership", owned_after=dict(OWNED, call_id="c2"))
        self.refused("ownership", owned_after=dict(OWNED, path="/call/2"))
        self.refused("ownership", owned=None)

    def test_the_report_must_name_one_node_with_serial_and_a_readable_mute(self):
        self.refused("uplink node", report=dict(REPORT, uplink_node=None))
        self.refused("serial", report=dict(REPORT, uplink_serial=None))
        self.refused("serial", report=dict(REPORT, uplink_serial=True))
        self.refused("mute value", report=dict(REPORT, uplink_muted=None))
        self.refused("mute value", report=dict(REPORT, uplink_muted=0))
        self.refused("uplink node", report=dict(REPORT, uplink_node=True))
        self.refused("unreadable", report={"ok": False, "unreadable": True})
        self.refused("unreadable", report=dict(REPORT, error="OSError"))


class TestJustification(unittest.TestCase):
    REC = {"serial": 7001, "node": 77, "call_path": "/call/1", "call_id": "c1", "seen_seq": 5,
           "direction": "outgoing", "rank": 3}

    def why(self, current, owned=OWNED):
        return uplink.unjustified(self.REC, current, owned)

    def test_exactly_our_call_still_listed_and_owned_is_justified(self):
        self.assertIsNone(self.why(calls(OURS)))

    def test_every_other_state_of_the_world_is_not(self):
        self.assertIn("unreadable", self.why(None))
        self.assertIn("gone", self.why({}))
        self.assertIn("gone", self.why(calls(dict(OURS, path="/call/3"))))
        self.assertIn("another call", self.why(calls(OURS, {"path": "/call/2", "state": "waiting", "seen_seq": 6})))
        self.assertIn("different call", self.why(calls(dict(OURS, seen_seq=9))))
        self.assertIn("ending", self.why(calls(dict(OURS, state="disconnected"))))
        for st in ("incoming", "waiting", "held"):
            self.assertIn("state", self.why(calls(dict(OURS, state=st))), st)
        self.assertIn("ownership", self.why(calls(OURS), owned=None))
        self.assertIn("ownership", self.why(calls(OURS), owned=dict(OWNED, call_id="c2")))
        self.assertIn("ownership", self.why(calls(OURS), owned=dict(OWNED, path="/call/2")))


class TestRecord(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = uplink.record_path(Path(self.tmp.name) / "call-state.json")

    def test_it_is_a_separate_file_next_to_the_state_file(self):
        self.assertNotEqual(self.path.name, "call-state.json")
        self.assertEqual(self.path.parent, Path(self.tmp.name))

    def test_write_is_atomic_private_and_holds_no_number_or_address(self):
        uplink.write_record(self.path, serial=7001, node=77, call_path="/call/1", call_id="c1", seen_seq=5)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        text = self.path.read_text()
        self.assertNotIn("+1", text)
        self.assertEqual(list(Path(self.tmp.name).glob("*.tmp")), [])
        rec = uplink.read_record(self.path)
        self.assertEqual((rec["serial"], rec["node"], rec["call_path"], rec["call_id"], rec["seen_seq"]),
                         (7001, 77, "/call/1", "c1", 5))

    def test_no_record_reads_as_none(self):
        self.assertIsNone(uplink.read_record(self.path))

    def test_a_record_that_cannot_be_read_says_so(self):
        self.path.write_text("{not json")
        with self.assertRaises(uplink.RecordUnreadable):
            uplink.read_record(self.path)
        self.path.write_text('{"v": 1, "serial": "x"}')
        with self.assertRaises(uplink.RecordUnreadable):
            uplink.read_record(self.path)

    def test_remove_is_idempotent(self):
        uplink.write_record(self.path, serial=1, node=2, call_path="/c", call_id="c", seen_seq=1)
        uplink.remove_record(self.path)
        uplink.remove_record(self.path)
        self.assertFalse(self.path.exists())


class TestGuardClear(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = uplink.record_path(Path(self.tmp.name) / "call-state.json")
        uplink.write_record(self.path, serial=7001, node=77, call_path="/call/1", call_id="c1", seen_seq=5)
        self.sent = []

    def run_guard(self, probe, set_mute_ok=True, sweep=None):
        def set_mute(serial, on):
            self.sent.append((serial, on))
            return set_mute_ok
        return uplink.guard_clear(self.path, lambda s: probe, set_mute, sweep=sweep, tries=3, pause=0)

    def test_no_record_means_nothing_to_do_and_nothing_is_touched(self):
        self.path.unlink()
        self.assertEqual(self.run_guard("muted"), [])
        self.assertEqual(self.sent, [])

    def test_a_muted_node_is_unmuted_and_the_record_deleted(self):
        actions = self.run_guard("muted")
        self.assertEqual(self.sent, [(7001, False)])
        self.assertFalse(self.path.exists())
        self.assertTrue(any("unmuted" in a for a in actions))

    def test_the_guard_takes_no_link_remover_at_all(self):
        """A link into the uplink may belong to a call that is not ours: only unmuting is the guard's job."""
        import inspect
        self.assertNotIn("remove_foreign", inspect.signature(uplink.guard_clear).parameters)

    def test_a_node_that_is_gone_makes_the_record_moot(self):
        self.run_guard("absent")
        self.assertEqual(self.sent, [])
        self.assertFalse(self.path.exists())

    def test_an_unmuted_node_needs_nothing_and_the_record_goes(self):
        self.run_guard("unmuted")
        self.assertEqual(self.sent, [])
        self.assertFalse(self.path.exists())

    def test_an_unreadable_graph_keeps_the_record(self):
        actions = self.run_guard("unknown")
        self.assertEqual(self.sent, [])
        self.assertTrue(self.path.exists())
        self.assertTrue(any("cannot read" in a for a in actions))

    def test_an_unmute_that_does_not_read_back_keeps_the_record(self):
        actions = self.run_guard("muted", set_mute_ok=False)
        self.assertTrue(self.path.exists())
        self.assertTrue(any("could not be confirmed" in a for a in actions))

    def test_an_unreadable_record_is_reported_and_kept(self):
        self.path.write_text("garbage")
        actions = self.run_guard("muted")
        self.assertEqual(self.sent, [])
        self.assertTrue(self.path.exists())
        self.assertTrue(any("record" in a for a in actions))

    def test_an_unreadable_record_is_answered_by_unmuting_every_uplink_of_the_phone(self):
        self.path.write_text("garbage")
        swept = []
        actions = self.run_guard("muted", sweep=lambda: swept.append(1) or "clear")
        self.assertEqual(swept, [1])
        self.assertFalse(self.path.exists())
        self.assertTrue(any("unmuted" in a for a in actions))

    def test_an_unreadable_record_stays_when_the_sweep_cannot_confirm(self):
        self.path.write_text("garbage")
        self.run_guard("muted", sweep=lambda: "unknown")
        self.assertTrue(self.path.exists())
        self.path.write_text("garbage")
        def boom():
            raise RuntimeError("x")
        self.run_guard("muted", sweep=boom)
        self.assertTrue(self.path.exists())

    def test_two_failed_unmutes_do_not_end_the_guard_a_third_try_lands(self):
        results = iter([False, False, True])
        sent = []
        def set_mute(serial, on):
            sent.append(on)
            return next(results)
        uplink.guard_clear(self.path, lambda s: "muted", set_mute, tries=3, pause=0)
        self.assertEqual(sent, [False, False, False])
        self.assertFalse(self.path.exists())

    def test_a_record_that_cannot_be_unlinked_is_kept_and_reported_not_raised(self):
        with unittest.mock.patch("os.unlink", side_effect=PermissionError):
            actions = self.run_guard("unmuted")
        self.assertTrue(any("could not be removed" in a for a in actions))


class TestProbeAndSetMute(unittest.TestCase):
    """links.py's graph reads for the record: by serial, never by id alone."""

    def node(self, i, serial, mute=None, factory="api.bluez5.sco.sink", cls="Stream/Input/Audio"):
        info = {"props": {"object.serial": serial, "factory.name": factory, "media.class": cls}}
        if mute is not None:
            info["params"] = {"Props": [{"mute": mute}]}
        return {"id": i, "type": "PipeWire:Interface:Node", "info": info}

    def test_probe_reads_muted_unmuted_absent_unknown(self):
        objs = [self.node(5, 7001, True), self.node(6, 7002, False), self.node(7, 7003)]
        self.assertEqual(links.probe_uplink(objs, 7001), "muted")
        self.assertEqual(links.probe_uplink(objs, 7002), "unmuted")
        self.assertEqual(links.probe_uplink(objs, 7003), "unknown")
        self.assertEqual(links.probe_uplink(objs, 9999), "absent")
        self.assertEqual(links.probe_uplink([], 7001), "unknown")
        self.assertEqual(links.probe_uplink(None, 7001), "unknown")

    def test_a_node_that_is_not_an_uplink_stream_at_our_serial_is_absent(self):
        """Within one daemon a serial is never reused and a node's class never changes: a node of
        another class at our recorded serial is a recycled serial (after a PipeWire restart), our
        node is gone, and a mute does not outlive its node. 'unknown' here would refuse every call
        for as long as that other node lives."""
        objs = [self.node(5, 7001, True, factory="other", cls="Audio/Sink")]
        self.assertEqual(links.probe_uplink(objs, 7001), "absent")

    def test_another_phones_uplink_at_our_serial_is_absent_when_the_address_is_known(self):
        n = self.node(5, 7001, True)
        n["info"]["props"]["api.bluez5.address"] = "AA:BB:CC:DD:EE:99"
        self.assertEqual(links.probe_uplink([n], 7001, "AA:BB:CC:DD:EE:01"), "absent")
        n["info"]["props"]["api.bluez5.address"] = "aa:bb:cc:dd:ee:01"
        self.assertEqual(links.probe_uplink([n], 7001, "AA:BB:CC:DD:EE:01"), "muted")

    def test_two_sinks_do_not_hide_the_node(self):
        objs = [self.node(5, 7001, True), self.node(6, 7002, False)]
        self.assertEqual(links.probe_uplink(objs, 7001), "muted")

    def test_a_reused_id_with_another_serial_is_absent_not_muted(self):
        self.assertEqual(links.probe_uplink([self.node(5, 7777, True)], 7001), "absent")

    def test_set_mute_sends_for_the_id_found_by_serial_and_reads_back(self):
        state = {"muted": False}
        ran = []

        def dump_fn():
            return [self.node(41, 7001, state["muted"])]

        def run(argv, **kw):
            ran.append(argv)
            state["muted"] = argv[-1] == "1"
            return type("R", (), {"returncode": 0})()
        self.assertTrue(links.set_uplink_mute(7001, True, dump_fn=dump_fn, run=run))
        self.assertEqual(ran, [["wpctl", "set-mute", "41", "1"]])
        self.assertTrue(links.set_uplink_mute(7001, False, dump_fn=dump_fn, run=run))
        self.assertEqual(ran[-1], ["wpctl", "set-mute", "41", "0"])

    def test_set_mute_sends_nothing_when_the_serial_is_not_there(self):
        ran = []
        ok = links.set_uplink_mute(7001, True, dump_fn=lambda: [self.node(41, 7002, False)],
                                   run=lambda *a, **k: ran.append(a))
        self.assertFalse(ok)
        self.assertEqual(ran, [])

    def test_set_mute_is_false_without_a_matching_read_back_and_never_raises(self):
        run = lambda argv, **kw: type("R", (), {"returncode": 0})()  # noqa: E731
        self.assertFalse(links.set_uplink_mute(7001, True, dump_fn=lambda: [self.node(41, 7001, False)], run=run))

        def boom():
            raise ValueError("no graph")
        self.assertFalse(links.set_uplink_mute(7001, True, dump_fn=boom, run=run))
        bad = lambda argv, **kw: type("R", (), {"returncode": 1})()  # noqa: E731
        self.assertFalse(links.set_uplink_mute(7001, True, dump_fn=lambda: [self.node(41, 7001, False)], run=bad))


if __name__ == "__main__":
    unittest.main()


class TestGuardWiring(unittest.TestCase):
    """guard._clear_uplink_mute and where cleanup() calls it. The Linux-only half
    of cleanup() (it needs D-Bus modules) is pinned by reading its source."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "call-state.json"
        self.record = uplink.record_path(self.state)

    def test_no_record_touches_nothing(self):
        from sparephone import guard
        with unittest.mock.patch.object(links, "dump", side_effect=AssertionError("must not read the graph")):
            self.assertEqual(guard._clear_uplink_mute(self.state), [])

    def test_a_record_is_cleared_through_the_real_helpers(self):
        from sparephone import guard
        uplink.write_record(self.record, serial=7001, node=77, call_path="/c", call_id="c1", seen_seq=1)
        node = {"id": 41, "type": "PipeWire:Interface:Node",
                "info": {"props": {"object.serial": 7001, "factory.name": "api.bluez5.sco.sink",
                                   "media.class": "Stream/Input/Audio",
                                   "api.bluez5.address": "AA:BB:CC:DD:EE:01"},
                         "params": {"Props": [{"mute": True}]}}}
        sent = []
        with unittest.mock.patch.object(links, "dump", return_value=[node]), \
                unittest.mock.patch.object(links, "set_uplink_mute",
                                           side_effect=lambda s, on, **k: sent.append((s, on)) or True), \
                unittest.mock.patch.object(links, "remove_foreign_uplink_links",
                                           side_effect=AssertionError("the guard removes no links")):
            actions = guard._clear_uplink_mute(self.state, address_fn=lambda: "AA:BB:CC:DD:EE:01")
        self.assertEqual(sent, [(7001, False)])
        self.assertFalse(self.record.exists())
        self.assertIn("uplink unmuted", actions)

    def test_an_unreadable_record_sweeps_this_phones_uplinks_with_its_address(self):
        from sparephone import guard
        self.record.write_text("garbage")
        with unittest.mock.patch.object(links, "unmute_all_uplinks", return_value="clear") as sweep:
            actions = guard._clear_uplink_mute(self.state, address_fn=lambda: "AA:BB:CC:DD:EE:01")
        sweep.assert_called_once_with("AA:BB:CC:DD:EE:01")
        self.assertFalse(self.record.exists())
        self.assertTrue(any("unmuted" in a for a in actions))

    def test_the_probe_and_the_unmute_carry_the_phones_address(self):
        from sparephone import guard
        uplink.write_record(self.record, serial=7001, node=77, call_path="/c", call_id="c1", seen_seq=1)
        seen = {}
        with unittest.mock.patch.object(links, "dump", return_value=[{"id": 1}]), \
                unittest.mock.patch.object(links, "probe_uplink",
                                           side_effect=lambda o, s, a=None: seen.setdefault("probe", a) and "muted"), \
                unittest.mock.patch.object(links, "set_uplink_mute",
                                           side_effect=lambda s, on, **k: seen.update(mute=k.get("phone_address")) or True):
            guard._clear_uplink_mute(self.state, address_fn=lambda: "AA:BB:CC:DD:EE:01")
        self.assertEqual(seen, {"probe": "AA:BB:CC:DD:EE:01", "mute": "AA:BB:CC:DD:EE:01"})

    def test_an_unknown_phone_address_still_unmutes_but_removes_no_links(self):
        from sparephone import guard
        uplink.write_record(self.record, serial=7001, node=77, call_path="/c", call_id="c1", seen_seq=1)

        def no_address():
            raise RuntimeError("no bluez")
        other = {"id": 5, "type": "PipeWire:Interface:Node", "info": {"props": {"object.serial": 1}}}
        with unittest.mock.patch.object(links, "dump", return_value=[other]), \
                unittest.mock.patch.object(links, "remove_foreign_uplink_links",
                                           side_effect=AssertionError("no address, no removal")):
            guard._clear_uplink_mute(self.state, address_fn=no_address)
        self.assertFalse(self.record.exists())          # a readable graph without the node: the record is moot

    def test_cleanup_clears_the_mute_after_the_calls_step_before_the_safe_gate_and_never_deletes_the_record(self):
        """The unmute is not conditional on the call step being "safe": a guard that found
        its list unreadable still must not leave a mute on a node that may carry someone's call."""
        src = (Path(__file__).resolve().parents[2] / "sparephone" / "guard.py").read_text()
        body = src[src.index("def cleanup("):src.index("def main(")]
        self.assertLess(body.index("_end_calls(state)"), body.index("_clear_uplink_mute(state_file)"))
        self.assertLess(body.index("_clear_uplink_mute(state_file)"), body.index("if not safe"))
        self.assertNotIn("uplink", body[body.index("for p in (state_file"):])


class TestRealCapture(unittest.TestCase):
    """The recorded live call: the facts part (b) needs are really in a pw-dump."""
    OBJS = None

    @classmethod
    def setUpClass(cls):
        import json
        cls.OBJS = json.load(open(Path(__file__).resolve().parent / "fixtures" / "live-call-e9fd96e.json"))

    def test_the_uplink_node_has_a_serial_and_a_boolean_mute(self):
        rep = links.check(self.OBJS, phone_address="XX", pulse_defaults=None)    # the capture redacts the address
        self.assertEqual((rep["uplink_node"], rep["uplink_serial"], rep["uplink_muted"]), (91, 26644, False))
        self.assertEqual(rep["uplink_foreign_links"], [])

    def test_probe_by_serial_on_the_capture(self):
        self.assertEqual(links.probe_uplink(self.OBJS, 26644), "unmuted")
        self.assertEqual(links.probe_uplink(self.OBJS, 26643), "absent")       # the far-side stream: not an uplink, so not ours
        self.assertEqual(links.probe_uplink(self.OBJS, 99999), "absent")

    def test_every_node_in_the_capture_has_a_serial_so_absent_is_decidable(self):
        nodes = [o for o in self.OBJS if str(o.get("type", "")).endswith(":Node")]
        self.assertTrue(all(isinstance(o["info"]["props"].get("object.serial"), int) for o in nodes))


class TestProofStates(unittest.TestCase):
    """Only a state a person cannot be answering on the handset may carry our mute."""

    def prove(self, direction, a_state, b_state=None):
        o = dict(OWNED, direction=direction)
        a = calls(dict(OURS, state=a_state))
        b = calls(dict(OURS, state=b_state or a_state))
        return uplink.prove_sole_owner(a, REPORT, b, o, o)

    def test_a_call_that_may_still_be_ringing_is_never_proof(self):
        for st in ("incoming", "waiting", "held", "disconnected"):
            self.assertFalse(self.prove("incoming", st)[0], st)
            self.assertFalse(self.prove("outgoing", st)[0], st)

    def test_an_incoming_call_of_ours_counts_only_once_active(self):
        self.assertTrue(self.prove("incoming", "active")[0])
        self.assertFalse(self.prove("incoming", "dialing")[0])
        self.assertFalse(self.prove("incoming", "alerting")[0])

    def test_an_outgoing_call_may_be_dialing_alerting_or_active(self):
        for st in ("dialing", "alerting", "active"):
            self.assertTrue(self.prove("outgoing", st)[0], st)

    def test_either_read_in_a_ringing_state_refuses(self):
        self.assertFalse(self.prove("incoming", "active", "incoming")[0])
        self.assertFalse(self.prove("incoming", "incoming", "active")[0])

    def test_a_call_that_goes_back_to_an_earlier_state_is_not_ours_any_more(self):
        """Our muted outgoing call ends and the person redials the same number: the path may be
        reused and the new call starts at dialing, which an outgoing call may legitimately show."""
        ok, facts = self.prove("outgoing", "active")
        self.assertEqual(facts["rank"], 3)
        rec = dict(facts)
        for st in ("dialing", "alerting", "incoming", "waiting", "held"):
            self.assertIsNotNone(uplink.unjustified(rec, calls(dict(OURS, state=st)), dict(OWNED, direction="outgoing")), st)
        self.assertIsNone(uplink.unjustified(rec, calls(dict(OURS, state="active")), dict(OWNED, direction="outgoing")))
        ok, facts = self.prove("outgoing", "dialing")
        self.assertIsNone(uplink.unjustified(facts, calls(dict(OURS, state="active")), dict(OWNED, direction="outgoing")))


class Node:
    """One uplink node as the backend's three calls see it."""

    def __init__(self):
        self.present, self.muted = True, False
        self.mute_takes, self.readback, self.unmute_ok = True, True, True
        self.probe_script = []
        self.unknown = False
        self.sent = []
        self.swept = 0
        self.sweep_ok = True
        self.removed = 0

    def uplink_probe(self, serial):
        if self.probe_script:
            return self.probe_script.pop(0)
        if self.unknown:
            return "unknown"
        return "absent" if not self.present else ("muted" if self.muted else "unmuted")

    def uplink_set_mute(self, serial, on):
        self.sent.append(on)
        if on:
            if self.mute_takes:
                self.muted = True
            return self.mute_takes and self.readback
        if not self.unmute_ok:
            return False
        self.muted = False
        return True

    def uplink_unmute_all(self):
        self.swept += 1
        if not self.sweep_ok:
            return "unknown"
        self.muted = False
        return "clear"

    def uplink_remove_foreign(self):
        self.removed += 1
        return {"read": True, "found": 0, "removed": 0}


class CutCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rec = uplink.record_path(Path(self.tmp.name) / "call-state.json")
        self.node = Node()
        self.cut = uplink.UplinkCut(self.node, self.rec)

    def mute(self, poll=1, listed=None):
        listed = listed or (lambda: calls(OURS))
        return self.cut.try_mute(poll, lambda: dict(OWNED), listed, lambda: dict(REPORT))


class TestUplinkCutPure(CutCase):
    def test_a_mute_that_took_but_did_not_read_back_is_not_dropped_on_one_lagging_read(self):
        """The graph read right after the command can still show the old value. 'Unmuted' from
        that read must not drop the record while the mute is on: an explicit unmute is sent."""
        self.node.readback = False
        self.node.probe_script = ["unmuted"]
        self.mute()
        self.assertEqual(self.node.sent, [True, False])
        self.assertFalse(self.node.muted)
        self.assertEqual(self.cut.state, uplink.NONE)
        self.assertFalse(self.rec.exists())

    def test_that_explicit_unmute_must_read_back_before_the_record_goes(self):
        self.node.readback = False
        self.node.probe_script = ["unmuted"]
        self.node.unmute_ok = False
        self.mute()
        self.assertEqual(self.cut.state, uplink.CLEARING)
        self.assertTrue(self.rec.exists())
        self.assertTrue(self.cut.blocks_new_call())

    def test_a_mute_whose_readback_and_first_probe_both_fail_still_owes_the_unmute(self):
        self.node.readback = False
        self.node.unknown = True
        self.mute()
        self.assertEqual(self.cut.state, uplink.CLEARING)
        self.assertTrue(self.cut.blocks_new_call())
        self.assertTrue(self.rec.exists())
        self.node.unknown = False
        self.cut.on_poll({}, None)
        self.assertFalse(self.node.muted)
        self.assertEqual(self.cut.state, uplink.NONE)

    def test_a_record_that_cannot_be_unlinked_never_raises_and_the_unmute_stays_owed(self):
        self.mute()
        self.assertEqual(self.cut.state, uplink.MUTED)
        with unittest.mock.patch("os.unlink", side_effect=PermissionError):
            self.cut.on_poll(calls(OURS, {"path": "/call/2", "state": "waiting", "seen_seq": 6}), dict(OWNED))
        self.assertEqual(self.cut.state, uplink.CLEARING)
        self.assertFalse(self.node.muted)
        self.cut.on_poll({}, None)
        self.assertEqual(self.cut.state, uplink.NONE)

    def test_the_first_unreadable_list_ends_the_attempt_with_no_graph_read_and_no_second_read(self):
        reads = []
        self.cut.try_mute(1, lambda: dict(OWNED), lambda: reads.append("list"),
                          lambda: reads.append("graph") or dict(REPORT))
        self.assertEqual(reads, ["list"])
        self.assertEqual(self.cut.decision, "not_proven")

    def test_the_budget_is_checked_as_each_read_lands(self):
        clock = [0.0]

        def slow():
            clock[0] += 4.0
            return calls(OURS)
        with unittest.mock.patch("sparephone.uplink.time.monotonic", lambda: clock[0]):
            self.cut.try_mute(1, lambda: dict(OWNED), slow, lambda: self.fail("graph read after a late list"))
        self.assertEqual(self.cut.state, uplink.NONE)
        self.assertIn("too long", self.cut.reason)

    def test_a_slow_graph_read_or_slow_second_list_read_alone_also_refuses(self):
        for slow_step in ("report", "second_list"):
            clock = [0.0]
            n = [0]

            def listed():
                n[0] += 1
                if slow_step == "second_list" and n[0] == 2:
                    clock[0] += 4.0
                return calls(OURS)

            def report():
                if slow_step == "report":
                    clock[0] += 4.0
                return dict(REPORT)
            cut = uplink.UplinkCut(self.node, self.rec)
            with unittest.mock.patch("sparephone.uplink.time.monotonic", lambda: clock[0]):
                cut.try_mute(1, lambda: dict(OWNED), listed, report)
            self.assertEqual((cut.state, self.node.sent), (uplink.NONE, []), slow_step)
            self.assertIn("too long", cut.reason)

    def test_a_mute_ended_by_read_c_says_so_in_status(self):
        n = [0]

        def listed():
            n[0] += 1
            return calls(OURS) if n[0] < 3 else calls(OURS, {"path": "/call/2", "state": "waiting", "seen_seq": 6})
        self.mute(listed=listed)
        st = self.cut.status()
        self.assertEqual(st["mute"], "off")
        self.assertEqual(st["mute_decision"], "not_proven")
        self.assertIn("another call", st["mute_reason"])

    def test_a_mute_ended_on_a_later_poll_says_so_in_status(self):
        self.mute()
        self.cut.on_poll(None, dict(OWNED))
        st = self.cut.status()
        self.assertEqual((st["mute"], st["mute_decision"]), ("off", "not_proven"))
        self.assertIn("unreadable", st["mute_reason"])

    def test_a_call_whose_proof_was_lost_once_is_not_muted_again(self):
        """No flapping: a mute that the proof lost (list unreadable, second call) is not remade on
        the next poll for the same call; a different call is judged on its own."""
        self.mute()
        self.cut.on_poll(None, dict(OWNED))
        self.assertEqual(self.cut.state, uplink.NONE)
        self.mute(poll=2)
        self.assertEqual(self.node.sent, [True, False])
        self.assertIn("again", self.cut.reason)
        other = dict(OWNED, call_id="c2")
        self.cut.try_mute(3, lambda: dict(other), lambda: calls(OURS), lambda: dict(REPORT))
        self.assertEqual(self.node.sent, [True, False, True])

    def test_a_mute_ended_by_read_c_is_not_remade_either(self):
        n = [0]

        def listed():
            n[0] += 1
            return calls(OURS) if n[0] < 3 else calls(OURS, {"path": "/call/2", "state": "waiting", "seen_seq": 6})
        self.mute(listed=listed)
        self.mute(poll=2)
        self.assertEqual(self.node.sent, [True, False])

    def test_a_muted_state_whose_node_was_recreated_does_not_keep_saying_on(self):
        self.mute()
        self.node.present = False                 # a mute does not outlive its node
        self.cut.on_poll(calls(OURS), dict(OWNED))
        self.assertEqual(self.cut.status()["mute"], "off")
        self.assertFalse(self.rec.exists())

    def test_a_muted_state_whose_node_lost_the_mute_leaves_muted(self):
        self.mute()
        self.node.muted = False
        self.cut.on_poll(calls(OURS), dict(OWNED))
        self.assertEqual(self.cut.status()["mute"], "off")

    def test_a_node_that_stays_muted_stays_justified(self):
        self.mute()
        self.cut.on_poll(calls(OURS), dict(OWNED))
        self.assertEqual(self.cut.status()["mute"], "on")


class TestUnmuteCadence(CutCase):
    def stuck(self):
        self.mute()
        self.node.unmute_ok = False
        self.cut.on_poll(None, None)                      # ours is gone: the unmute is owed and fails

    def probes(self, n, listed):
        self.node.probe_script = []
        count = [0]
        real = self.node.uplink_probe

        def counting(serial):
            count[0] += 1
            return real(serial)
        self.node.uplink_probe = counting
        for _ in range(n):
            self.cut.on_poll(listed, None)
        return count[0]

    def test_after_twenty_failures_the_retry_is_slow_when_no_call_is_listed(self):
        self.stuck()
        for _ in range(30):
            self.cut.on_poll({}, None)
        self.assertLessEqual(self.probes(10, {}), 1)      # one poll in twenty

    def test_but_it_stays_every_poll_while_any_call_is_listed(self):
        """A person's call may be on the node beside our leftover mute: no 10 s wait."""
        self.stuck()
        for _ in range(30):
            self.cut.on_poll({}, None)
        self.assertEqual(self.probes(10, calls({"path": "/call/2", "state": "active", "seen_seq": 9})), 10)

    def test_the_cause_clearing_ends_the_refusal_on_the_next_poll_when_a_call_is_listed(self):
        self.stuck()
        for _ in range(30):
            self.cut.on_poll({}, None)
        self.node.unmute_ok = True
        self.cut.on_poll(calls({"path": "/call/2", "state": "active", "seen_seq": 9}), None)
        self.assertEqual(self.cut.state, uplink.NONE)


class TestUnreadableRecordAtStart(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rec = uplink.record_path(Path(self.tmp.name) / "call-state.json")
        self.rec.write_text("{truncated")
        self.node = Node()
        self.node.muted = True
        self.cut = uplink.UplinkCut(self.node, self.rec)

    def test_calls_are_blocked_and_no_mute_is_ever_made(self):
        self.assertTrue(self.cut.blocks_new_call())
        self.assertIn("cannot be read", self.cut.status()["problem"])
        self.cut.try_mute(1, lambda: dict(OWNED), lambda: calls(OURS), lambda: dict(REPORT))
        self.assertEqual(self.node.sent, [])
        self.assertEqual(self.rec.read_text(), "{truncated")      # never replaced by a new record

    def test_every_uplink_of_the_phone_is_unmuted_and_the_file_goes(self):
        self.cut.on_poll({}, None)
        self.assertEqual(self.node.swept, 1)
        self.assertFalse(self.node.muted)
        self.assertFalse(self.rec.exists())
        self.assertFalse(self.cut.blocks_new_call())

    def test_a_sweep_that_cannot_confirm_keeps_the_file_and_the_refusal(self):
        self.node.sweep_ok = False
        for _ in range(5):
            self.cut.on_poll({}, None)
        self.assertTrue(self.rec.exists())
        self.assertTrue(self.cut.blocks_new_call())
        self.assertGreaterEqual(self.cut.status()["unmute_tries"], 3)


class TestCutForeignGates(CutCase):
    REP = {"uplink_foreign_links": [9001]}

    def test_nothing_is_deleted_with_no_call_of_ours_up(self):
        self.cut.cut_foreign(self.REP, owned_up=False)
        self.assertEqual(self.node.removed, 0)
        self.assertEqual(self.cut.links, "idle")

    def test_nothing_is_deleted_while_another_call_may_be_on_the_node(self):
        self.cut.cut_foreign(self.REP, owned_up=True, sole=False)
        self.assertEqual(self.node.removed, 0)
        self.assertEqual(self.cut.links, "other_call")

    def test_a_link_is_deleted_for_our_sole_call(self):
        self.cut.cut_foreign(self.REP, owned_up=True, sole=True)
        self.assertEqual(self.node.removed, 1)


class TestRelease(CutCase):
    def test_links_are_removed_only_while_a_call_of_ours_is_up(self):
        self.cut.release(owned_up=False)
        self.assertEqual(self.node.removed, 0)
        self.cut.release(owned_up=True)
        self.assertEqual(self.node.removed, 1)

    def test_a_clean_stop_gives_the_unmute_a_few_tries_not_one(self):
        self.mute()
        results = iter([False, False, True])
        real = self.node.uplink_set_mute

        def flaky(serial, on):
            if on:
                return real(serial, on)
            ok = next(results)
            self.node.sent.append(on)
            if ok:
                self.node.muted = False
            return ok
        self.node.uplink_set_mute = flaky
        with unittest.mock.patch("sparephone.uplink.time.sleep"):
            self.cut.release()
        self.assertEqual(self.cut.state, uplink.NONE)
        self.assertFalse(self.node.muted)

    def test_three_failures_at_stop_leave_the_record_for_the_guard(self):
        self.mute()
        self.node.unmute_ok = False
        with unittest.mock.patch("sparephone.uplink.time.sleep"):
            self.cut.release()
        self.assertTrue(self.rec.exists())
        self.assertTrue(self.node.muted)


class TestLinksIdReuse(unittest.TestCase):
    """wpctl takes an object id and PipeWire reuses ids: a mute can land on another node."""
    ADDR = "AA:BB:CC:DD:EE:01"

    def node(self, i, serial, muted, addr=ADDR, cls="Stream/Input/Audio", factory="api.bluez5.sco.sink"):
        return {"id": i, "type": "PipeWire:Interface:Node",
                "info": {"props": {"object.serial": serial, "factory.name": factory, "media.class": cls,
                                   "api.bluez5.address": addr}, "params": {"Props": [{"mute": muted}]}}}

    def test_a_mute_that_landed_on_a_reused_id_is_taken_off_that_node(self):
        first = [self.node(50, 7001, False)]
        after = [self.node(50, 7002, True)]            # our node went; a person's took id 50 and got the mute
        dumps = iter([first, after])
        ran = []

        def run(cmd, **kw):
            ran.append(cmd)
            return unittest.mock.Mock(returncode=0)
        ok = links.set_uplink_mute(7001, True, dump_fn=lambda: next(dumps), run=run, phone_address=self.ADDR)
        self.assertFalse(ok)
        self.assertEqual(ran, [["wpctl", "set-mute", "50", "1"], ["wpctl", "set-mute", "50", "0"]])

    def test_a_mute_that_read_back_sends_no_repair(self):
        dumps = iter([[self.node(50, 7001, False)], [self.node(50, 7001, True)]])
        ran = []
        ok = links.set_uplink_mute(7001, True, dump_fn=lambda: next(dumps),
                                   run=lambda c, **k: ran.append(c) or unittest.mock.Mock(returncode=0),
                                   phone_address=self.ADDR)
        self.assertTrue(ok)
        self.assertEqual(len(ran), 1)

    def test_nothing_is_sent_for_a_serial_that_names_no_uplink_stream(self):
        ran = []
        for objs in ([self.node(5, 7001, False, cls="Audio/Sink", factory="other")],
                     [self.node(5, 7001, False, addr="AA:BB:CC:DD:EE:99")],
                     [self.node(5, 7777, False)]):
            ok = links.set_uplink_mute(7001, True, dump_fn=lambda objs=objs: objs,
                                       run=lambda c, **k: ran.append(c), phone_address=self.ADDR)
            self.assertFalse(ok)
        self.assertEqual(ran, [])

    def test_unmute_all_touches_only_this_phones_muted_uplinks(self):
        state = {"nodes": [self.node(5, 1, True), self.node(6, 2, True, addr="AA:BB:CC:DD:EE:99"),
                           self.node(7, 3, False)]}
        ran = []

        def run(cmd, **kw):
            ran.append(cmd)
            for n in state["nodes"]:
                if str(n["id"]) == cmd[2]:
                    n["info"]["params"]["Props"][0]["mute"] = False
            return unittest.mock.Mock(returncode=0)
        self.assertEqual(links.unmute_all_uplinks(self.ADDR, dump_fn=lambda: state["nodes"], run=run), "clear")
        self.assertEqual(ran, [["wpctl", "set-mute", "5", "0"]])
        stubborn = [self.node(5, 1, True)]
        self.assertEqual(links.unmute_all_uplinks(self.ADDR, dump_fn=lambda: stubborn,
                                                  run=lambda c, **k: unittest.mock.Mock(returncode=0)), "unknown")
        self.assertEqual(links.unmute_all_uplinks(None, dump_fn=lambda: state["nodes"], run=run), "unknown")
        self.assertEqual(links.unmute_all_uplinks(self.ADDR, dump_fn=lambda: None, run=run), "unknown")


class TestGuardCleanupOrder(unittest.TestCase):
    """cleanup() clears the mute after the call step and BEFORE the safe gate, only on Linux."""

    def run_cleanup(self, platform, safe):
        from sparephone import guard
        called = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with unittest.mock.patch.object(guard, "_end_calls", return_value=([], safe)), \
                unittest.mock.patch.object(guard, "_clear_uplink_mute", side_effect=lambda f: called.append(f) or []), \
                unittest.mock.patch.object(guard.sys, "platform", platform):
            guard.cleanup(Path(tmp.name) / "call-state.json")
        return called

    def test_an_unsafe_call_step_still_clears_the_mute_on_linux(self):
        self.assertEqual(len(self.run_cleanup("linux", safe=False)), 1)
        self.assertEqual(len(self.run_cleanup("linux", safe=True)), 1)

    def test_not_on_other_platforms(self):
        self.assertEqual(self.run_cleanup("darwin", safe=False), [])


class TestProbeIsNotBlind(unittest.TestCase):
    def test_a_node_with_no_readable_serial_makes_absent_unknown(self):
        objs = [{"id": 5, "type": "PipeWire:Interface:Node", "info": {"props": {"object.serial": 1}}},
                {"id": 6, "type": "PipeWire:Interface:Node", "info": None}]
        self.assertEqual(links.probe_uplink(objs, 7001), "unknown")
        objs[1] = {"id": 6, "type": "PipeWire:Interface:Node", "info": {"props": {}}}
        self.assertEqual(links.probe_uplink(objs, 7001), "unknown")

    def test_the_node_is_still_found_when_another_node_is_blind(self):
        up = {"id": 9, "type": "PipeWire:Interface:Node",
              "info": {"props": {"object.serial": 7001, "factory.name": "api.bluez5.sco.sink",
                                 "media.class": "Stream/Input/Audio"}, "params": {"Props": [{"mute": True}]}}}
        blind = {"id": 6, "type": "PipeWire:Interface:Node", "info": None}
        self.assertEqual(links.probe_uplink([blind, up], 7001), "muted")

    def test_the_uplink_is_recognized_by_the_gateway_profile_too(self):
        props = {"media.class": "Stream/Input/Audio", "api.bluez5.profile": "headset-audio-gateway",
                 "api.bluez5.address": "AA:BB:CC:DD:EE:01"}
        self.assertTrue(links.is_sco_sink_stream(props, "AA:BB:CC:DD:EE:01"))
        self.assertFalse(links.is_sco_sink_stream(dict(props, **{"media.class": "Stream/Output/Audio"})))
