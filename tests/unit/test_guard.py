"""guard.py (2b-5): the crash guard's decision, tested without D-Bus, and its
handling of malformed state. Numbers are fictional (555)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import guard, policy  # noqa: E402

OWNER = "+12065550100"
STRANGER = "+12065550199"


def st(**kw):
    return dict({"t": time.time()}, **kw)


class TestDecide(unittest.TestCase):
    def test_owned_call_with_matching_number_is_ended(self):
        calls = {"/c1": ("active", OWNER)}
        self.assertEqual(guard.decide(st(owned_path="/c1", number=OWNER, direction="outgoing"), calls, 1)[0], "/c1")

    def test_a_different_call_at_the_owned_path_is_left(self):
        calls = {"/c1": ("active", STRANGER)}
        self.assertIsNone(guard.decide(st(owned_path="/c1", number=OWNER), calls, 1)[0])
        calls = {"/c1": ("incoming", OWNER)}                    # direction does not fit
        self.assertIsNone(guard.decide(st(owned_path="/c1", number=OWNER, direction="outgoing"), calls, 1)[0])

    def test_hand_dialed_call_inside_the_pending_window_is_left(self):
        """Review: only emergency numbers used to be exempt; an ordinary or hidden
        call a person dialed in the window was hung up."""
        for other in (STRANGER, ""):
            calls = {"/c1": ("dialing", other)}
            self.assertIsNone(guard.decide(st(pending_dial=True, number=OWNER), calls, 1)[0], other)

    def test_pending_dial_with_matching_number_is_ended(self):
        calls = {"/c1": ("alerting", OWNER)}
        self.assertEqual(guard.decide(st(pending_dial=True, number=OWNER), calls, 1)[0], "/c1")

    def test_pending_dial_without_a_recorded_number_is_left(self):
        calls = {"/c1": ("alerting", OWNER)}
        self.assertIsNone(guard.decide(st(pending_dial=True), calls, 1)[0])

    def test_a_timed_out_answer_claim_is_left(self):
        """Rule two: after an Answer timed out, the call may be ringing for the
        handset or answered by a person; the guard ends neither."""
        for state in ("incoming", "active"):
            calls = {"/c1": (state, STRANGER)}
            s = st(owned_path="/c1", number=STRANGER, direction="incoming", release_on_active=True)
            self.assertIsNone(guard.decide(s, calls, 1)[0], state)
        calls = {"/c1": ("active", STRANGER)}                    # without the flag: ended as before
        self.assertEqual(guard.decide(st(owned_path="/c1", number=STRANGER, direction="incoming"), calls, 1)[0], "/c1")

    def test_emergency_is_never_ended(self):
        for calls, state in (({"/c1": ("active", "911")}, st(owned_path="/c1", number="911")),
                             ({"/c1": ("dialing", "112")}, st(pending_dial=True, number="112"))):
            self.assertIsNone(guard.decide(state, calls, 1)[0])

    def test_state_from_the_future_is_left(self):
        calls = {"/c1": ("active", OWNER)}
        self.assertIsNone(guard.decide(st(owned_path="/c1", number=OWNER), calls, -3600)[0])
        self.assertEqual(guard.decide(st(owned_path="/c1", number=OWNER), calls, -1)[0], "/c1")   # small skew ok

    def test_incoming_direction_is_checked_too(self):
        calls = {"/c1": ("dialing", OWNER)}              # a person's outgoing call at our old path
        self.assertIsNone(guard.decide(st(owned_path="/c1", number=OWNER, direction="incoming"), calls, 1)[0])

    def test_stale_state_is_left(self):
        calls = {"/c1": ("active", OWNER)}
        self.assertIsNone(guard.decide(st(owned_path="/c1", number=OWNER), calls, guard.FRESH + 1)[0])


class TestMalformedState(unittest.TestCase):
    def test_wrong_shapes_never_raise(self):
        for bad in ([], [1, 2], "x", {"t": "yesterday", "owned_path": "/c1"}, None):
            self.assertEqual(guard.valid_state(bad), {}, repr(bad))
            self.assertEqual(guard._end_calls(bad), ([], True), repr(bad))

    def test_cleanup_with_a_malformed_file_does_not_raise(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "call-state.json"
            for content in ("[1, 2]", '{"t": "text", "owned_path": "/c1"}', "not json"):
                f.write_text(content)
                with mock.patch.dict("os.environ", {"SPAREPHONE_RUNTIME": d}), \
                        mock.patch("sparephone.backend_dbus.unload_leftover_modules", return_value=[], create=True):
                    try:
                        guard.cleanup(f)
                    except ImportError:
                        pass                                    # no dbus here: the decision part ran
                self.assertFalse(f.exists(), content)            # handled and cleared


class TestGatewayByAddress(unittest.TestCase):
    """Review 2026-11-28, linux-audio G: the guard read the first gateway
    listed. With another phone listed first it saw none of the phone's
    calls, said "owned call already gone" and let the sinks be unloaded under
    the service's live call. Nothing here reaches a real bus."""

    def setUp(self):
        try:
            import dbus  # noqa: F401
            import test_backend_map as tb
            from sparephone import backend_dbus  # noqa: F401
        except ImportError as e:
            self.skipTest(f"dbus not importable: {e}")
        self.tb = tb

    def tel(self, gateways):
        class Tel(self.tb.FakeTelephony):
            closed = False

            def call(self, path, member, args):
                if member == "Hangup":                   # the phone ends the call at once
                    for gw in self.gateways.values():
                        gw["calls"].pop(path, None)
                return super().call(path, member, args)

            def close(self):
                self.closed = True
        return Tel(gateways)

    def live(self, tel, state, address="agent"):
        """_end_calls with the fake as the session bus: (actions, safe_to_unload)."""
        addr = {"agent": self.tb.AGENT, "unresolved": RuntimeError("cannot pick")}[address]
        with mock.patch("dbus.SessionBus", return_value=tel), \
                mock.patch.object(guard, "_agent_address", create=True, side_effect=[addr]), \
                mock.patch.object(guard.time, "sleep"):
            out = guard._end_calls(state)
        self.assertTrue(tel.closed)
        return out

    def two(self, agent_calls):
        """The other phone is listed first."""
        tb = self.tb
        return {tb.ROOT + "/ag1": {"address": tb.OTHER, "calls": {}},
                tb.ROOT + "/ag2": {"address": tb.AGENT, "calls": agent_calls}}

    def owned(self):
        path = self.tb.ROOT + "/ag2/call1"
        return path, st(owned_path=path, number=OWNER, direction="outgoing")

    def test_the_owned_call_is_found_when_another_phone_is_listed_first(self):
        path, state = self.owned()
        tel = self.tel(self.two({path: {"State": "active", "LineIdentification": OWNER}}))
        actions, safe = self.live(tel, state)
        self.assertNotIn("owned call already gone", actions)
        self.assertEqual(tel.sent, [(path, "Hangup")])
        self.assertEqual((actions[-1], safe), ("call confirmed gone", True))

    def test_a_call_that_is_not_the_recorded_one_is_still_left(self):
        path, state = self.owned()
        tel = self.tel(self.two({path: {"State": "active", "LineIdentification": STRANGER}}))
        actions, _ = self.live(tel, state)
        self.assertEqual(tel.sent, [])
        self.assertIn("not the recorded call", actions[-1])

    def test_another_phones_call_is_never_ended_and_the_sinks_stay(self):
        """Only the other phone has a gateway, with one outgoing call to the
        number a pending dial recorded: it is not the phone's call."""
        tb = self.tb
        other = tb.ROOT + "/ag1/call1"
        tel = self.tel({tb.ROOT + "/ag1": {"address": tb.OTHER,
                                           "calls": {other: {"State": "alerting", "LineIdentification": OWNER}}}})
        actions, safe = self.live(tel, st(pending_dial=True, number=OWNER))
        self.assertEqual(tel.sent, [])
        self.assertFalse(safe)
        self.assertIn("keeping sinks", actions[-1])

    def test_an_unresolved_address_or_an_unreadable_gateway_keeps_the_sinks(self):
        tb = self.tb
        path, state = self.owned()
        call = {path: {"State": "active", "LineIdentification": OWNER}}
        for tel, address in ((self.tel(self.two(call)), "unresolved"),
                             (self.tel({tb.ROOT + "/ag2": {"address": None, "calls": dict(call)}}), "agent"),
                             (self.tel({}), "agent")):
            actions, safe = self.live(tel, state, address)
            self.assertEqual(tel.sent, [])
            self.assertFalse(safe)
            self.assertIn("keeping sinks", actions[-1])

    def test_hangup_all_after_a_failed_hangup_goes_to_the_phone(self):
        import dbus
        path, state = self.owned()
        tel = self.tel(self.two({path: {"State": "active", "LineIdentification": OWNER}}))
        plain = tel.call

        def call(p, member, args):
            if member == "Hangup":
                raise dbus.DBusException("no reply")
            if member == "HangupAll":
                tel.gateways[p]["calls"].clear()
            return plain(p, member, args)
        tel.call = call
        actions, safe = self.live(tel, state)
        self.assertEqual(tel.sent, [(self.tb.ROOT + "/ag2", "HangupAll")])
        self.assertEqual((actions[-1], safe), ("call confirmed gone", True))

    def test_the_address_comes_from_bluez_and_the_bus_is_closed(self):
        """_agent_address: the phone's pairing among other devices; a pick
        that fails raises (the guard then keeps the sinks)."""
        DEVICE_NAME = policy.LEGACY_PHONE_NAME          # an install with a config but no phone_name

        def system(devices):
            objs = {f"/org/bluez/hci0/dev_{i}": {"org.bluez.Device1": d} for i, d in enumerate(devices)}
            objs["/org/bluez/hci0"] = {"org.bluez.Adapter1": {}}
            bus = mock.Mock()
            bus.get_object.return_value.get_dbus_method.return_value = lambda *a, **k: objs
            return bus
        mine = {"Name": DEVICE_NAME, "Paired": True, "Connected": True, "Address": self.tb.AGENT}
        other = {"Name": "Another phone", "Paired": True, "Connected": True, "Address": self.tb.OTHER}
        bus = system([other, mine])
        from fakes import configured_phone_name
        with configured_phone_name(DEVICE_NAME), mock.patch("dbus.SystemBus", return_value=bus) as opened:
            self.assertEqual(guard._agent_address(), self.tb.AGENT)
        opened.assert_called_once_with(private=True)
        self.assertEqual(bus.get_object.call_args[0], ("org.bluez", "/"))
        bus.close.assert_called_once()
        bus = system([other])
        with configured_phone_name(DEVICE_NAME), mock.patch("dbus.SystemBus", return_value=bus), self.assertRaises(RuntimeError):
            guard._agent_address()
        bus.close.assert_called_once()

    def test_the_address_is_read_once_and_the_gateway_matched_on_every_read(self):
        path, state = self.owned()
        tel = self.tel(self.two({path: {"State": "active", "LineIdentification": OWNER}}))
        self.live(tel, state)                                # one address value: a second read would raise
        self.assertGreater(tel.modem_reads, 1)


if __name__ == "__main__":
    unittest.main()
