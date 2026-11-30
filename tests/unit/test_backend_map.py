"""Backend MAP behaviour with D-Bus stubbed: a PushMessage that times out is
unknown (never not_sent, which would invite a duplicate text), a refusal is
not_sent, and MAP operations never overlap (the phone serves one session)."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


class TestMap(unittest.TestCase):
    def setUp(self):
        try:
            import dbus
            from sparephone import backend_dbus
        except ImportError as e:
            self.skipTest(f"dbus not importable: {e}")
        self.dbus, self.bd = dbus, backend_dbus
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict("os.environ", {"SPAREPHONE_RUNTIME": self.tmp.name})
        self.env.start()
        b = backend_dbus.DBusBackend.__new__(backend_dbus.DBusBackend)
        b.map, b.map_lock, b.msg_paths = None, threading.RLock(), {}
        b._map = lambda: object()
        self.b = b

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_a_gateway_lookup_that_times_out_before_a_tone_is_not_reported_as_unknown(self):
        """Re-verify of item 6: the lookup ran inside the 'a timeout may still land' rule, so
        a tone that was never sent came back as 'may still be played'."""
        class Loop:
            def run(self, fn, timeout=None):
                return fn()
        no_reply = self.dbus.DBusException("no reply")
        no_reply._dbus_error_name = "org.freedesktop.DBus.Error.NoReply"
        self.b.lt = Loop()

        def lookup_fails():
            raise no_reply
        self.b._vcm = lookup_fails
        with self.assertRaises(self.dbus.DBusException) as cm:
            self.b.send_tone("1")
        self.assertNotIsInstance(cm.exception, TimeoutError)

        class Vcm:                                       # the tone itself timing out is still "unknown"
            def SendTones(self, digit, timeout=None):
                raise no_reply
        self.b._vcm = lambda: Vcm()
        with self.assertRaises(TimeoutError):
            self.b.send_tone("1")

    def push_with(self, exc):
        def raiser(*a, **k):
            raise exc
        self.b._async = raiser
        try:
            self.b.map_push("BEGIN:BMSG\r\nEND:BMSG\r\n", timeout=1)
        except RuntimeError as e:
            return getattr(e, "before_push", False)
        return None

    def test_noreply_is_unknown_not_not_sent(self):
        e = self.dbus.exceptions.DBusException("no reply", name="org.freedesktop.DBus.Error.NoReply")
        self.assertFalse(self.push_with(e))          # before_push False -> service reports unknown

    def test_other_errors_are_unknown(self):
        """2b should-fix: only a definite rejection is not_sent."""
        for name in ("org.bluez.obex.Error.Failed", "org.freedesktop.DBus.Error.ServiceUnknown"):
            e = self.dbus.exceptions.DBusException("x", name=name)
            self.assertFalse(self.push_with(e), name)

    def test_refusal_is_not_sent(self):
        e = self.dbus.exceptions.DBusException("refused", name="org.bluez.obex.Error.Forbidden")
        self.assertTrue(self.push_with(e))

    def test_map_operations_never_overlap(self):
        active, overlap = [0], []

        def slow_async(*a, **k):
            active[0] += 1
            if active[0] > 1:
                overlap.append(True)
            time.sleep(0.1)
            active[0] -= 1
            return {}
        self.b._async = slow_async
        ts = [threading.Thread(target=self.b.map_list, args=("inbox", 1)) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(overlap, [])


AGENT, OTHER = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"     # made-up addresses
ROOT = "/org/pipewire/Telephony"


class FakeTelephony:
    """org.pipewire.Telephony as the backend sees it: gateways in GetModems
    order, each with an Address and its own calls. sent records every request
    that acts on a phone, as (gateway or call path, method)."""

    def __init__(self, gateways):
        self.gateways = dict(gateways)       # path -> {"address": str or None, "calls": {path: props}}
        self.sent = []
        self.modem_reads = 0

    def get_object(self, _name, path, **_kw):
        return _FakeObject(self, str(path))

    def name_has_owner(self, _name):
        return False

    def call(self, path, member, args):
        if path == ROOT and member == "GetModems":
            self.modem_reads += 1
            return {p: {} for p in self.gateways}
        gw = self.gateways.get(path)
        if gw is None:                       # a call object: Answer / Hangup
            self.sent.append((path, member))
            return None
        if member == "GetCalls":
            return dict(gw["calls"])
        if member == "Get":
            if args[1] == "Address":
                if gw["address"] is None or args[0] != "org.pipewire.Telephony.AudioGateway1":
                    raise RuntimeError("Address could not be read")
                return gw["address"]
            return 7                         # SpeakerVolume
        self.sent.append((path, member))     # Dial, HangupAll, SendTones, Set
        return None


class _FakeObject:
    def __init__(self, tel, path):
        self.tel, self.path = tel, path

    def get_dbus_method(self, member, dbus_interface=None):
        return lambda *args, **_kw: self.tel.call(self.path, member, args)


class TestGatewayByAddress(unittest.TestCase):
    """Review 2026-11-28, linux-audio G: the backend used the first gateway
    GetModems listed. With a second phone connected hands-free that is the
    wrong phone: its calls were read (and so declined or answered) and Dial,
    HangupAll and SendTones went to it."""

    RING = {"State": "incoming", "LineIdentification": ""}

    def setUp(self):
        try:
            import dbus  # noqa: F401
            from sparephone import backend_dbus
        except ImportError as e:
            self.skipTest(f"dbus not importable: {e}")
        self.bd = backend_dbus

    def backend(self, gateways, addr=AGENT):
        b = self.bd.DBusBackend.__new__(self.bd.DBusBackend)
        b.lt = mock.Mock(run=lambda fn, *a, **k: fn(*a))
        b.session = self.tel = FakeTelephony(gateways)
        b.ag, b.map, b._phone_addr = None, None, addr
        return b

    def two(self, other_calls=None, agent_calls=None):
        """The other phone is listed first."""
        return {ROOT + "/ag1": {"address": OTHER, "calls": other_calls or {}},
                ROOT + "/ag2": {"address": AGENT, "calls": agent_calls or {}}}

    def unavailable(self):
        from sparephone.service import CallsUnavailable
        return CallsUnavailable

    # ---- the finding ----

    def test_another_phones_ringing_call_is_not_in_the_call_list(self):
        b = self.backend(self.two(other_calls={ROOT + "/ag1/call1": self.RING}))
        self.assertEqual(b.get_calls(), [])

    def test_the_phones_calls_are_read_when_it_is_listed_second(self):
        b = self.backend(self.two(other_calls={ROOT + "/ag1/call1": self.RING},
                                  agent_calls={ROOT + "/ag2/call1": self.RING}))
        self.assertEqual([c["path"] for c in b.get_calls()], [ROOT + "/ag2/call1"])

    def test_dial_hangup_all_and_tones_go_to_the_phone(self):
        b = self.backend(self.two())
        b.dial("x")
        b.hangup_all()
        b.send_tone("1")
        self.assertEqual(self.tel.sent, [(ROOT + "/ag2", "Dial"), (ROOT + "/ag2", "HangupAll"),
                                         (ROOT + "/ag2", "SendTones")])

    def test_the_speaker_volume_is_set_on_the_phone(self):
        b = self.backend(self.two())
        b._phone_volume_max()
        self.assertEqual(self.tel.sent, [(ROOT + "/ag2", "Set")])

    # ---- refused: nothing is read from, or sent to, any phone ----

    def refuses_everything(self, b):
        with self.assertRaises(self.unavailable()):
            b.get_calls()
        for act in (lambda: b.dial("x"), b.hangup_all, lambda: b.send_tone("1")):
            with self.assertRaises(RuntimeError):
                act()
        b._phone_volume_max()                              # logs, never raises
        self.assertEqual(self.tel.sent, [])
        with mock.patch.object(self.bd.subprocess, "run", side_effect=OSError):
            self.assertIs(b.link_status()["telephony"], False)

    def test_only_another_phone_is_connected(self):
        b = self.backend({ROOT + "/ag1": {"address": OTHER, "calls": {ROOT + "/ag1/call1": self.RING}}})
        self.refuses_everything(b)

    def test_no_gateway_at_all(self):
        self.refuses_everything(self.backend({}))

    def test_an_unresolved_address_never_falls_back_to_the_first_gateway(self):
        b = self.backend(self.two(other_calls={ROOT + "/ag1/call1": self.RING}), addr=None)
        b._device_address = mock.Mock(side_effect=RuntimeError("cannot pick"))
        self.refuses_everything(b)
        self.assertEqual(self.tel.modem_reads, 0)

    def test_a_gateway_whose_address_cannot_be_read_is_not_ours(self):
        b = self.backend({ROOT + "/ag1": {"address": None, "calls": {ROOT + "/ag1/call1": self.RING}}})
        self.refuses_everything(b)

    def test_a_call_of_ours_can_still_be_hung_up_when_the_phone_shows_on_two_gateways(self):
        """Re-verify of linux-audio G: with the phone on two gateways every request
        was refused, hang-up included, so a call the service owned stayed up with its
        audio open until one gateway went away."""
        ours = ROOT + "/ag1/call1"
        b = self.backend({ROOT + "/ag1": {"address": AGENT, "calls": {ours: self.RING}},
                          ROOT + "/ag2": {"address": AGENT, "calls": {}}})
        b.hangup(ours)
        self.assertEqual(self.tel.sent, [(ours, "Hangup")])
        with self.assertRaises(RuntimeError):            # everything else is still refused
            b.answer(ours)
        with self.assertRaises(RuntimeError):
            b.hangup_all()
        self.assertEqual(self.tel.sent, [(ours, "Hangup")])

    def test_a_hang_up_never_reaches_another_phones_call(self):
        theirs = ROOT + "/ag1/call1"
        for gateways in (self.two(other_calls={theirs: self.RING}),
                         {ROOT + "/ag1": {"address": OTHER, "calls": {theirs: self.RING}},
                          ROOT + "/ag2": {"address": AGENT, "calls": {}},
                          ROOT + "/ag3": {"address": AGENT, "calls": {}}},
                         {ROOT + "/ag1": {"address": None, "calls": {theirs: self.RING}},      # address unreadable
                          ROOT + "/ag2": {"address": AGENT, "calls": {}}}):
            b = self.backend(gateways)
            with self.assertRaises(RuntimeError):
                b.hangup(theirs)
            self.assertEqual(self.tel.sent, [])
        b = self.backend(self.two(other_calls={theirs: self.RING}), addr=None)   # our address unknown
        with self.assertRaises(RuntimeError):
            b.hangup(theirs)
        self.assertEqual(self.tel.sent, [])
        b = self.backend({ROOT + "/ag1": {"address": AGENT, "calls": {}}})
        with self.assertRaises(RuntimeError):            # a path that only starts like our gateway's
            b.hangup(ROOT + "/ag10/call1")
        self.assertEqual(self.tel.sent, [])

    def test_two_gateways_with_the_phones_address_are_refused(self):
        b = self.backend({ROOT + "/ag1": {"address": AGENT, "calls": {}},
                          ROOT + "/ag2": {"address": AGENT, "calls": {}}})
        self.refuses_everything(b)

    # ---- still works ----

    def test_the_phone_alone_works(self):
        b = self.backend({ROOT + "/ag1": {"address": AGENT, "calls": {ROOT + "/ag1/call1": self.RING}}})
        self.assertEqual([c["path"] for c in b.get_calls()], [ROOT + "/ag1/call1"])
        b.dial("x")
        self.assertEqual(self.tel.sent, [(ROOT + "/ag1", "Dial")])
        with mock.patch.object(self.bd.subprocess, "run", side_effect=OSError):
            self.assertIs(b.link_status()["telephony"], True)

    def test_the_address_match_ignores_case_and_separator(self):
        b = self.backend({ROOT + "/ag1": {"address": AGENT.lower().replace(":", "_"), "calls": {}}})
        b.dial("x")
        self.assertEqual(self.tel.sent, [(ROOT + "/ag1", "Dial")])

    def test_a_remembered_gateway_path_is_checked_again_before_every_use(self):
        """The phone drops and another phone takes over its gateway
        path: the next request must not reach that phone."""
        b = self.backend({ROOT + "/ag1": {"address": AGENT, "calls": {}}})
        b.dial("x")
        self.tel.gateways[ROOT + "/ag1"]["address"] = OTHER
        with self.assertRaises(RuntimeError):
            b.dial("x")
        with self.assertRaises(RuntimeError):
            b.hangup_all()
        b._phone_volume_max()
        self.assertEqual(self.tel.sent, [(ROOT + "/ag1", "Dial")])

    def test_answer_and_hangup_reach_only_a_call_on_the_phones_gateway(self):
        """The service reads the list and then sends: in between, the path can
        become another phone's. Also a path under another phone's gateway."""
        mine, theirs = ROOT + "/ag2/call1", ROOT + "/ag1/call1"
        b = self.backend(self.two(other_calls={theirs: self.RING}, agent_calls={mine: self.RING}))
        for act in (b.answer, b.hangup):
            with self.assertRaises(RuntimeError):
                act(theirs)
            with self.assertRaises(RuntimeError):
                act(ROOT + "/ag22/call1")                      # a longer name is not "under ag2"
        self.assertEqual(self.tel.sent, [])
        b.answer(mine)
        b.hangup(mine)
        self.assertEqual(self.tel.sent, [(mine, "Answer"), (mine, "Hangup")])
        self.tel.gateways[ROOT + "/ag2"]["address"] = OTHER    # the phone is gone
        for act in (b.answer, b.hangup):
            with self.assertRaises(RuntimeError):
                act(mine)
        self.assertEqual(len(self.tel.sent), 2)


class TestTimeoutsAreUnknown(unittest.TestCase):
    """2b-1: an inner D-Bus timeout on Dial/Answer is TimeoutError, never 'refused'."""

    def test_noreply_becomes_timeout(self):
        try:
            import dbus
            from sparephone import backend_dbus as bd
        except ImportError as e:
            self.skipTest(f"dbus not importable: {e}")
        def noreply():
            raise dbus.exceptions.DBusException("x", name="org.freedesktop.DBus.Error.NoReply")
        with self.assertRaises(TimeoutError):
            bd.DBusBackend._timeouts_as_timeout(noreply)
        def refused():
            raise dbus.exceptions.DBusException("x", name="org.ofono.Error.Failed")
        with self.assertRaises(dbus.exceptions.DBusException):
            bd.DBusBackend._timeouts_as_timeout(refused)


class TestSendTonesTimeoutIsUnknown(unittest.TestCase):
    """Whole-codebase review 2026-11-28, linux-audio #1: the D-Bus timeout (4 s)
    ends before the loop wait (5 s), so a slow phone gives NoReply. That digit may
    still be played: send_tone must raise TimeoutError (the service then reports
    unknown and stops), never an error that reads as "not sent"."""

    def setUp(self):
        try:
            import dbus
            from sparephone import backend_dbus as bd
        except ImportError as e:
            self.skipTest(f"dbus not importable: {e}")
        self.dbus = dbus
        self.b = bd.DBusBackend.__new__(bd.DBusBackend)
        self.b.lt = mock.Mock()
        self.b.lt.run = lambda fn, timeout=None: fn()     # run it here, as the loop thread would
        self.vcm = mock.Mock()
        self.b._vcm = lambda: self.vcm

    def test_noreply_and_timeout_become_timeout_error(self):
        for name in ("NoReply", "Timeout", "TimedOut"):
            self.vcm.SendTones.side_effect = self.dbus.exceptions.DBusException(
                "x", name="org.freedesktop.DBus.Error." + name)
            with self.assertRaises(TimeoutError, msg=name):
                self.b.send_tone("1")

    def test_a_refusal_is_still_an_error_not_a_timeout(self):
        self.vcm.SendTones.side_effect = self.dbus.exceptions.DBusException("x", name="org.ofono.Error.Failed")
        with self.assertRaises(self.dbus.exceptions.DBusException):
            self.b.send_tone("1")

    def test_a_tone_that_goes_through_is_sent_once(self):
        self.b.send_tone("5")
        self.assertEqual(self.vcm.SendTones.call_count, 1)
        self.assertEqual(self.vcm.SendTones.call_args[0], ("5",))


class TestMapSignatures(unittest.TestCase):
    """2b: without introspection every MAP dict must be a{sv} (it was a{ss}/a{sq}/a{sb})."""

    def test_every_map_dict_marshals_as_a_sv(self):
        try:
            import dbus
            from dbus.lowlevel import MethodCallMessage
            from sparephone import backend_dbus as bd
        except ImportError as e:
            self.skipTest(f"dbus not importable: {e}")
        src = (Path(__file__).resolve().parents[2] / "sparephone/backend_dbus.py").read_text()
        for call in ("CreateSession", "ListMessages", "PushMessage"):
            seg = src[src.index(f"lambda: {'cli' if call == 'CreateSession' else 'mas'}.{call}"):][:200]
            self.assertIn("sv({", seg, call)
        for value in ({"Target": "map"}, {"MaxCount": dbus.UInt16(3)},
                      {"Transparent": False, "Retry": True, "Charset": "utf8"}):
            m = MethodCallMessage("org.bluez.obex", "/x", "org.bluez.obex.Client1", "X")
            m.append(bd.sv(value))
            self.assertEqual(m.get_signature(), "a{sv}")


if __name__ == "__main__":
    unittest.main()
