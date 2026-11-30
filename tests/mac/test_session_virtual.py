"""sparephone.macbt.hf and session on Bumble's virtual controllers: the connection race, the hands-free channel,
the call list, the claims, the guard, and the call operations. A scripted iPhone (fakephone.py) is the other
end; every scenario asserts the AT commands the phone actually received.

Nothing here opens USB or a radio, and all files go to temporary directories. Run with
mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_session_virtual
"""
import asyncio
import contextlib
import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from sparephone.macbt import at as atmod
from sparephone.macbt import calls as C
from sparephone.macbt import hf as H
from sparephone.macbt import lifecycle as M
from sparephone.macbt import loop as L
from sparephone.macbt import runtime as R
from sparephone.macbt import session as S

import fakephone as F  # tests/mac is on sys.path (run.py)

from bumble.core import PhysicalTransport  # noqa: E402
from bumble.device import Device  # noqa: E402
from probe import stages  # noqa: E402
from probe.pairing import refuse_everything  # noqa: E402

OWNER = "+12065550101"
OTHER = "+12065550102"
FAST = dict(quarantine_seconds=0.6, retry_delay=0.05,
            deadlines=(("AT+CLCC", 0.3, 0.5), ("ATD", 0.3, 0.5), ("ATA", 0.3, 0.5), ("AT+CHUP", 0.3, 0.5),
                       ("AT+VTS", 0.3, 0.5), ("AT+CLIP=1", 0.3, 0.5), ("AT+VGS", 0.3, 0.5)))


async def until(pred, timeout=6.0, what="condition"):
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError(f"{what} not reached in time")
        await asyncio.sleep(0.01)


class FakeTransport:
    def __init__(self):
        self.source = type("Source", (), {})()
        self.source.terminated = asyncio.get_running_loop().create_future()


class VirtualSteps:
    """The LinkManager's hardware steps, on the virtual Mac device. Page scan is recorded, not sent."""

    def __init__(self, rig):
        self.rig = rig
        self.scan_log = []
        self.calls = []
        self.opens = self.closes = 0

    def preflight(self, mgr):
        pass

    def adapter_present(self):
        return True

    async def open_transport(self, mgr):
        self.opens += 1
        return FakeTransport()

    def create_device(self, mgr, acceptor):
        device = self.rig.mac
        self.rig.mac_channel = stages.register_hf(device, H.service_hf_configuration(), acceptor)
        device.pairing_config_factory = refuse_everything().factory
        return device

    async def power_on(self, device):
        await device.power_on()

    def check_controller(self, device):
        pass

    async def load_bond(self, device):
        return self.rig.phone_address

    async def set_page_scan(self, device, on):
        self.scan_log.append(on)

    async def scan_off(self, device):
        self.scan_log.append("off")

    async def close_transport(self, transport):
        self.closes += 1


class LogCatcher(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.lines = []

    def emit(self, record):
        self.lines.append(f"{record.name}: {record.getMessage()}")


class Rig(unittest.IsolatedAsyncioTestCase):
    gate_hold = 0           # D3 disabled unless a test says otherwise
    options = FAST

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.catcher = LogCatcher()
        logging.getLogger().addHandler(self.catcher)
        self.addCleanup(logging.getLogger().removeHandler, self.catcher)
        self.rig = F.PhoneRig()
        await self.rig.start()
        self.steps = VirtualSteps(self.rig)
        self.secure_calls = 0
        self.secure_error = None

        async def secure(connection):
            self.secure_calls += 1
            if self.secure_error is not None:
                raise self.secure_error

        self.session = S.BtSession(secure=secure, channel_options=dict(self.options))
        self.cps, self.delays = [], []
        outer = self

        async def sleep(delay):
            outer.delays.append(delay)
            await asyncio.sleep(0.02)

        class Phase:
            def __init__(self, seconds):
                pass

            def start(self):
                pass

            def cancel(self):
                pass

        self.mgr = M.LinkManager(self.steps, self.session, checkpoint=self.cps.append,
                                 latch=R.Latch(Path(self.tmp.name) / "service-adapter.json"),
                                 gate=C.HiddenCallerGate(hold=self.gate_hold), sleep=sleep, phase_timer_factory=Phase)
        self.task = None

    async def asyncTearDown(self):
        await self.rig.stop()
        if self.mgr.state not in (M.STOPPED,):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.mgr.shutdown(), 15)
        if self.task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self.task, 15)

    # ----- helpers -----

    def start(self, listen=True):
        if listen:
            self.rig.listen()
        self.task = asyncio.ensure_future(self.mgr.run())

    async def ready(self, epoch=None):
        try:
            await until(lambda: self.mgr.state == M.READY and self.session.link is not None and self.session.link.ready
                        and (epoch is None or self.mgr.epoch == epoch), what="READY")
            await until(lambda: self.rig.iphone is not None and self.session.snapshot_state()[0] is not None,
                        what="the first call list")
        except AssertionError as error:
            raise AssertionError(f"{error}: history {list(self.mgr.history)[-8:]} epoch {self.mgr.epoch} "
                                 f"checkpoints {self.cps[-5:]} log {self.catcher.lines[-5:]}") from None

    @property
    def phone(self):
        return self.rig.iphone

    @property
    def link(self):
        return self.session.link

    def job(self, acts=True):
        return L.Job(acts)

    def calls(self):
        return self.session.snapshot_state()[0].fresh_copy()

    async def wait_calls(self, pred, what="the call list"):
        await until(lambda: self.session.snapshot_state()[0] is not None and pred(self.calls()), what=what)

    def mute_chup_on_new_links(self):
        """Every phone the rig makes from now on ignores AT+CHUP, so an end written on the next link stays unanswered."""
        real = F.FakeIphone.__init__

        def init(this, *args, **kwargs):
            real(this, *args, **kwargs)
            this.muted["AT+CHUP"] = 10 ** 6
        patcher = mock.patch.object(F.FakeIphone, "__init__", init)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def drop_and_return(self, epoch):
        """Cut the link from the phone side, keep the phone listening, wait for the next READY."""
        self.rig.listen()
        await self.rig.drop_link()
        await self.ready(epoch)

    def only_call(self):
        calls = self.calls()
        self.assertEqual(len(calls), 1, calls)
        return calls[0]

    def log_has(self, text):
        return any(text in line for line in self.catcher.lines)


class ConnectTests(Rig):
    async def test_the_mac_pages_the_phone_and_the_session_reaches_ready(self):
        self.start()
        await self.ready()
        self.assertEqual(self.link.direction, "outgoing")
        log = self.phone.at_log
        for expected in ("AT+CIND=?", "AT+CIND?", "AT+CMER=3,,,1", "AT+CLIP=1", "AT+VGS=15", "AT+CLCC"):
            self.assertIn(expected, log)
        self.assertTrue(log[0].startswith("AT+BRSF="))
        self.assertEqual(self.secure_calls, 1)
        # page scan was on only while connecting, then off
        self.assertEqual(self.steps.scan_log[:3], [False, True, False])
        self.assertFalse(self.session.snapshot_state()[2])          # not degraded
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.log_has("Exception in sink.on_packet"))

    async def test_the_phone_pages_the_mac_and_opens_the_channel(self):
        real = Device.connect

        async def never(device, *a, **k):
            if device is self.rig.mac:
                await asyncio.sleep(3600)
            return await real(device, *a, **k)

        with mock.patch.object(Device, "connect", never):
            self.start(listen=False)
            await until(lambda: self.mgr.state == M.CONNECTING, what="CONNECTING")
            await asyncio.sleep(0.2)
            await self.rig.connect_in(open_dlc=True)
            await self.ready()
        self.assertEqual(self.link.direction, "incoming")
        self.assertIn("AT+CLCC", self.phone.at_log)

    async def test_the_mac_opens_the_channel_itself_when_the_phone_never_does(self):
        real = Device.connect

        async def never(device, *a, **k):
            if device is self.rig.mac:
                await asyncio.sleep(3600)
            return await real(device, *a, **k)

        with mock.patch.object(Device, "connect", never), mock.patch.object(S, "DLC_WAIT", 0.3):
            self.start(listen=False)
            await until(lambda: self.mgr.state == M.CONNECTING, what="CONNECTING")
            await asyncio.sleep(0.2)
            await self.rig.connect_in(open_dlc=False)
            await self.ready()
        self.assertIn("AT+CLCC", self.phone.at_log)

    async def test_three_reconnects_the_page_wins_twice_then_the_phone_connects_in(self):
        self.start()
        await self.ready(1)
        await self.drop_and_return(2)
        await self.drop_and_return(3)
        self.assertEqual(self.link.direction, "outgoing")
        # the loser accept was cancelled twice; its pending entry must not survive
        self.assertNotIn(self.rig.phone_address, self.rig.mac.classic_pending_accepts)
        real = Device.connect

        async def never(device, *a, **k):
            if device is self.rig.mac:
                await asyncio.sleep(3600)
            return await real(device, *a, **k)

        with mock.patch.object(Device, "connect", never):
            await self.rig.drop_link()
            await until(lambda: self.mgr.state == M.CONNECTING and self.mgr.epoch == 4, what="CONNECTING 4")
            await asyncio.sleep(0.2)
            await self.rig.connect_in(open_dlc=True)
            await self.ready(4)
        self.assertEqual(self.link.direction, "incoming")
        self.assertFalse(self.log_has("already pending"))
        self.assertFalse(self.log_has("Exception in sink.on_packet"))
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    async def test_a_dlc_from_a_dead_epoch_is_disconnected(self):
        seen = []
        real = self.steps.create_device

        def create(mgr, acceptor):
            def wrapped(dlc):
                seen.append(dlc)
                acceptor(dlc)
            return real(mgr, wrapped)

        self.steps.create_device = create
        real_connect = Device.connect

        async def never(device, *a, **k):
            if device is self.rig.mac:
                await asyncio.sleep(3600)
            return await real_connect(device, *a, **k)

        with mock.patch.object(Device, "connect", never):
            self.start(listen=False)
            await until(lambda: self.mgr.state == M.CONNECTING, what="CONNECTING")
            await asyncio.sleep(0.2)
            await self.rig.connect_in(open_dlc=True)
            await self.ready(1)
        old = seen[0]
        self.rig.listen()
        await self.rig.drop_link()
        await self.ready(2)
        before = self.mgr.stray_dlcs
        self.mgr.on_incoming_dlc(old)
        self.assertEqual(self.mgr.stray_dlcs, before + 1)

    async def test_a_failed_authentication_ends_the_session_as_auth_and_three_in_a_row_are_fatal(self):
        self.secure_error = RuntimeError("AUTHENTICATION_FAILURE")
        self.start(listen=False)
        self.rig.keep_listening()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL", timeout=15)
        self.assertEqual(self.mgr.stop_class, "bluetooth")
        self.assertIn("pair again", self.mgr.stop_reason)
        self.assertEqual(self.secure_calls, 3)
        self.assertEqual(self.phone.at_log if self.phone else [], [])      # no AT command before the link was secure


class CallListTests(Rig):
    async def incoming(self, number=OWNER, **kw):
        self.phone.ring(number, **kw)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        return self.only_call()

    async def test_a_ringing_call_shows_with_the_number_from_the_call_list(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        self.assertEqual((call["number"], call["direction"]), (OWNER, "incoming"))
        self.assertTrue(call["path"].startswith("/bumble/c"))
        self.assertEqual(set(call), {"path", "state", "number", "direction"})

    async def test_a_late_caller_id_binds_to_the_one_ringing_call(self):
        self.start()
        await self.ready()
        call = await self.incoming(in_clcc=False, clip_before_ring=False, clip_delay=0.5)
        self.assertEqual(call["number"], "")
        await self.wait_calls(lambda cs: cs and cs[0]["number"] == OWNER, "the number from +CLIP")
        self.assertEqual(self.only_call()["path"], call["path"])      # the same call, not a new one

    async def test_a_caller_id_that_beats_its_call_is_discarded_not_guessed(self):
        self.start()
        await self.ready()
        call = await self.incoming(in_clcc=False, clip_before_ring=True)
        await asyncio.sleep(0.8)
        self.assertEqual(self.only_call()["number"], "")
        self.assertEqual(self.only_call()["path"], call["path"])

    async def test_a_call_that_ends_on_the_phone_leaves_the_list_within_a_second_or_two(self):
        self.start()
        await self.ready()
        await self.incoming()
        self.phone.remote_hangup()
        await self.wait_calls(lambda cs: cs == [], "an empty call list")

    async def test_startup_with_a_call_active_never_touches_it(self):
        self.rig.initial_calls = [F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp_voice(),
                                       multi_party=hfp_not_conf(), number=OTHER, type=145)]
        self.start()
        await self.ready()
        call = self.only_call()
        self.assertEqual(call["state"], "active")
        self.assertTrue(self.link.tracker.calls()[0].preexisting)
        path = call["path"]
        with self.assertRaises(C.HangupRefused):
            await self.session.hangup(self.job(), path)
        with self.assertRaises(C.CallRefused):
            await self.session.hangup_all(self.job())
        with self.assertRaises(C.AnswerRefused):
            await self.session.answer(self.job(), path)
        with self.assertRaises(C.ToneRefused):
            await self.session.send_tone(self.job(), "1", path)
        self.assertEqual([c for c in self.phone.at_log if c in ("AT+CHUP", "ATA") or c.startswith(("ATD", "AT+VTS"))], [])


def hfp_voice():
    return F.hfp.CallInfoMode.VOICE


def hfp_not_conf():
    return F.hfp.CallInfoMultiParty.NOT_IN_CONFERENCE


class OperationTests(Rig):
    async def incoming(self, number=OWNER, **kw):
        self.phone.ring(number, **kw)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        return self.only_call()

    def sent(self, prefix):
        return self.phone.count(prefix)

    async def test_answer_sends_ata_once_and_the_call_becomes_ours(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        await self.session.answer(self.job(), call["path"])
        self.assertEqual(self.sent("ATA"), 1)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        serial = self.link.tracker.calls()[0].serial
        self.assertEqual(self.session.book.claim_for(serial).status, C.CONFIRMED)

    async def test_the_caller_hanging_up_ends_our_call_and_forgets_the_claim(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        await self.session.answer(self.job(), call["path"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        self.phone.remote_hangup()
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        await until(lambda: self.session.book.claims == [], what="the claim to be forgotten")

    async def test_local_hangup_of_our_own_call_sends_chup(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        await self.session.answer(self.job(), call["path"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        await self.session.hangup(self.job(), call["path"])
        self.assertEqual(self.sent("AT+CHUP"), 1)
        await self.wait_calls(lambda cs: cs == [], "an empty call list")

    async def test_declining_an_unclaimed_ringing_call_sends_chup(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        await self.session.hangup(self.job(), call["path"])
        self.assertEqual(self.sent("AT+CHUP"), 1)
        await self.wait_calls(lambda cs: cs == [], "an empty call list")

    async def test_a_gone_path_raises_call_gone_and_sends_nothing(self):
        self.start()
        await self.ready()
        with self.assertRaises(C.CallGone):
            await self.session.hangup(self.job(), "/bumble/c99999")
        with self.assertRaises(C.CallGone):
            await self.session.hangup_all(self.job())
        self.assertEqual(self.sent("AT+CHUP"), 0)

    async def test_decline_raced_with_the_handset_answering_sends_no_chup(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        self.phone.answer_on_handset()           # the service still holds the 'incoming' reading
        with self.assertRaises((C.HangupRefused, L.BackendBusy)):
            await self.session.hangup(self.job(), call["path"])
        self.assertEqual(self.sent("AT+CHUP"), 0)

    async def test_a_call_event_between_the_call_list_and_the_write_aborts_the_job(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        await asyncio.sleep(0.3)                  # let the refresher go quiet
        self.phone.before_ok["AT+CLCC"] = self.phone.answer_on_handset    # the answer lands between lines and OK
        with self.assertRaises((C.HangupRefused, L.BackendBusy)):
            await self.session.hangup(self.job(), call["path"])
        self.assertEqual(self.sent("AT+CHUP"), 0)

    async def test_answer_decided_on_a_stale_ringing_call_that_the_phone_already_ended_sends_no_ata(self):
        self.start()
        await self.ready()
        call = await self.incoming()
        self.phone.remote_hangup()
        with self.assertRaises((C.CallRefused, L.BackendBusy)):
            await self.session.answer(self.job(), call["path"])
        self.assertEqual(self.sent("ATA"), 0)

    async def test_dial_sends_atd_and_the_outgoing_call_is_bound_to_the_claim(self):
        self.start()
        await self.ready()
        await self.session.dial(self.job(), OWNER)
        self.assertEqual(self.phone.dialed, [OWNER + ";"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
        await until(lambda: self.session.book.claim_for(self.link.tracker.calls()[0].serial) is not None,
                    what="the dial claim to bind")
        self.assertEqual(self.only_call()["direction"], "outgoing")

    async def test_dtmf_goes_out_in_order_to_an_active_call_we_dialed(self):
        self.start()
        await self.ready()
        await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
        await until(lambda: self.session.book.claim_for(self.link.tracker.calls()[0].serial) is not None,
                    what="the dial claim to bind")
        with self.assertRaises(C.ToneRefused):            # not active yet
            await self.session.send_tone(self.job(), "1")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        for digit in "123":
            await self.session.send_tone(self.job(), digit)
        self.assertEqual(self.phone.dtmf, ["1", "2", "3"])
        await self.session.hangup(self.job(), self.only_call()["path"])
        self.assertEqual(self.sent("AT+CHUP"), 1)

    async def test_emergency_and_unsafe_numbers_never_reach_the_phone(self):
        self.start()
        await self.ready()
        for number in ("911", "112", "+1911", "999", "+120655", "1;AT+CHUP", ""):
            with self.assertRaises(atmod.DialRefused):
                await self.session.dial(self.job(), number)
        self.assertEqual(self.sent("ATD"), 0)

    async def test_dial_while_a_call_exists_is_busy_and_sends_nothing(self):
        self.start()
        await self.ready()
        await self.incoming()
        with self.assertRaises(L.BackendBusy):
            await self.session.dial(self.job(), OTHER)
        self.assertEqual(self.sent("ATD"), 0)
        self.assertEqual(self.session.book.claims, [])

    async def test_a_refused_dial_clears_the_claim(self):
        self.start()
        await self.ready()
        self.phone.accept_dial = False
        with self.assertRaises(atmod.DialRefused):
            await self.session.dial(self.job(), OWNER)
        self.assertEqual(self.session.book.claims, [])
        self.assertEqual(self.sent("ATD"), 1)

    async def test_a_handset_call_cannot_be_ended_or_toned_by_the_service(self):
        self.start()
        await self.ready()
        self.phone.start_outgoing_on_handset(OTHER)
        await self.wait_calls(lambda cs: len(cs) == 1, "the handset call")
        path = self.only_call()["path"]
        with self.assertRaises(C.HangupRefused):
            await self.session.hangup(self.job(), path)
        with self.assertRaises(C.CallRefused):
            await self.session.hangup_all(self.job())
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        with self.assertRaises(C.ToneRefused):
            await self.session.send_tone(self.job(), "5", path)
        self.assertEqual([c for c in self.phone.at_log if c.startswith(("AT+CHUP", "AT+VTS"))], [])


class HiddenCallerTests(Rig):
    gate_hold = 3600

    async def test_a_hidden_number_is_not_declined_until_the_phone_has_been_watched_for_an_hour(self):
        self.start()
        await self.ready()
        self.phone.ring("")
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        with self.assertRaises(C.HangupRefused):
            await self.session.hangup(self.job(), self.only_call()["path"])
        self.assertEqual(self.phone.count("AT+CHUP"), 0)


class LinkLossTests(Rig):
    async def hold_incoming_answered(self):
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        path = self.only_call()["path"]
        await self.session.answer(self.job(), path)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        return path

    async def drop_with_call(self, epoch):
        self.rig.initial_calls = list(self.phone.calls)       # the call is still up on the handset
        await self.drop_and_return(epoch)

    async def test_after_a_link_loss_calls_have_new_paths_and_are_preexisting(self):
        self.start()
        await self.ready(1)
        self.phone.start_outgoing_on_handset(OTHER)
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        old = self.only_call()["path"]
        await self.drop_with_call(2)
        await self.wait_calls(lambda cs: len(cs) == 1, "the call after the reconnect")
        self.assertNotEqual(self.only_call()["path"], old)
        self.assertTrue(self.link.tracker.calls()[0].preexisting)
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)

    async def test_an_agent_dialed_call_that_survives_a_drop_is_ended_once(self):
        self.start()
        await self.ready(1)
        await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        await self.drop_with_call(2)
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        self.assertEqual(self.session.book.claims, [])

    # ----- the link-loss rules: the link comes back later than the old 30 s, the call is still there -----

    def use_a_skewed_clock(self):
        """The manager's clock plus an offset the test sets, so 'the link returned 61 s after the loss' takes no time."""
        self.skew = self.wall_skew = 0.0
        self.mgr.clock = lambda: time.monotonic() + self.skew
        self.session.wall = lambda: time.time() + self.wall_skew      # the wall clock moves with it unless a test says

    async def outage(self):
        """The call stays up on the handset, the link drops and the phone does not answer pages yet."""
        self.rig.initial_calls = list(self.phone.calls)
        before = len(self.rig.iphones)
        await self.rig.drop_link()
        await until(lambda: self.session.link is None and self.mgr.state != M.READY, what="the loss")
        return before

    async def returns_after(self, seconds, before, wait=6.0, wall=None):
        self.skew = seconds
        self.wall_skew = seconds if wall is None else wall
        self.rig.listen()
        await until(lambda: self.mgr.state == M.READY and self.session.link is not None and self.session.link.ready
                    and len(self.rig.iphones) > before, timeout=wait, what="the new link")
        await until(lambda: self.session.link.after_slc_done, what="the first call list")

    async def dial_active(self):
        await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")

    async def test_the_call_view_reads_stale_during_the_outage_and_current_again_on_return(self):
        """H2: the backend cannot read the phone while the link is down, so it says how old its last list is."""
        self.start()
        await self.ready(1)
        self.assertEqual(self.session.status_extras()["call_view"], "current")
        await self.dial_active()
        before = await self.outage()
        view = self.session.status_extras()["call_view"]
        self.assertRegex(view, r"^stale since \d+ s$")
        await self.returns_after(5, before)
        await until(lambda: self.session.status_extras()["call_view"] == "current", what="a current call view")

    async def test_a_dialed_call_back_61_seconds_after_the_loss_is_reported_during_the_outage_and_ended_once(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        await until(lambda: self.session.status_extras()["orphaned_call"], what="orphaned_call during the outage")
        self.assertEqual(self.session.reconnect_cap(self.mgr.clock()), S.STRANDED_RECONNECT_MAX)
        self.assertIsNone(self.session.reconnect_cap(self.mgr.clock() + C.END_AFTER_LOSS_SECONDS + 1))
        await self.returns_after(61, before)
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="orphaned_call cleared")
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        await asyncio.sleep(0.4)
        self.assertIsNone(self.session.reconnect_cap(self.mgr.clock()))
        self.assertEqual((self.phone.count("AT+CHUP"), self.mgr.status()["guard_trips_hour"]), (1, 0))
        self.assertEqual(self.session.book.claims, [])

    async def test_an_answered_call_back_61_seconds_after_the_loss_is_reported_during_the_outage_and_ended_once(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.hold_incoming_answered()
        before = await self.outage()
        await until(lambda: self.session.status_extras()["orphaned_call"], what="orphaned_call during the outage")
        await self.returns_after(61, before)
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="orphaned_call cleared")
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        await asyncio.sleep(0.4)
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        self.assertEqual(self.session.book.claims, [])

    async def test_an_answered_call_of_a_hidden_caller_is_never_ended_and_stays_flagged(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        self.phone.ring("")
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        await self.session.answer(self.job(), self.only_call()["path"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        before = await self.outage()
        await self.returns_after(61, before)
        await self.wait_calls(lambda cs: len(cs) == 1, "the call after the reconnect")
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])
        self.phone.remote_hangup()
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="orphaned_call to clear")

    async def test_a_dialed_call_back_after_181_seconds_is_left_alone_and_flagged(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        await self.returns_after(181, before)
        await self.wait_calls(lambda cs: len(cs) == 1, "the call after the reconnect")
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_a_second_call_on_return_leaves_the_dialed_call_alone_and_still_reported(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        self.phone.start_outgoing_on_handset(OTHER)
        before = await self.outage()
        await self.returns_after(61, before)
        await self.wait_calls(lambda cs: len(cs) == 2, "both calls after the reconnect")
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])        # one of them is still the agent's

    async def test_a_no_claim_loss_reports_nothing_stranded(self):
        self.start()
        await self.ready(1)
        await self.drop_and_return(2)
        self.assertFalse(self.session.status_extras()["orphaned_call"])
        self.assertIsNone(self.session.reconnect_cap(self.mgr.clock()))

    async def test_a_dial_in_flight_when_the_link_drops_is_not_a_trip(self):
        self.start()
        await self.ready(1)
        self.phone.withhold_ok("ATD", 5)
        task = asyncio.ensure_future(self.session.dial(self.job(), OWNER))
        await until(lambda: self.phone.dialed, what="the ATD to arrive")
        self.rig.listen()
        await self.rig.drop_link()
        with self.assertRaises(TimeoutError):        # SENT: the bytes may have left, never a refusal
            await asyncio.wait_for(task, 5)
        await self.ready(2)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    # ----- review repairs: a loss while the end-once AT+CHUP is unanswered -----

    async def loss_during_the_end_once_write(self, start_call):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await start_call()
        before = await self.outage()
        self.mute_chup_on_new_links()             # unanswered from the start, so the end is in flight at the loss
        await self.returns_after(61, before)
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        await self.outage()                       # the link drops while the AT+CHUP is unanswered
        await asyncio.sleep(0.3)
        extras = self.session.status_extras()
        self.assertTrue(extras["orphaned_call"])   # the call is still up and was not ended: it stays reported
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 1)

    async def test_an_answered_call_whose_end_is_cut_off_by_a_second_loss_stays_reported(self):
        await self.loss_during_the_end_once_write(self.hold_incoming_answered)

    async def test_a_dialed_call_whose_end_is_cut_off_by_a_second_loss_stays_reported(self):
        await self.loss_during_the_end_once_write(self.dial_active)

    def lose_the_link_at_the_end_once_call_list(self):
        """The first phone the rig makes from now on answers its first AT+CLCC (the judging read) and ignores every later
        one, so the end-once job's own call list read stays unanswered."""
        real = F.FakeIphone.__init__
        made = []

        def init(this, *args, **kwargs):
            real(this, *args, **kwargs)
            if not made:
                made.append(this)
                this.before_ok["AT+CLCC"] = lambda: this.muted.__setitem__("AT+CLCC", 10 ** 6)
        patcher = mock.patch.object(F.FakeIphone, "__init__", init)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def loss_before_the_end_once_write(self, start_call):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await start_call()
        before = await self.outage()
        self.lose_the_link_at_the_end_once_call_list()
        await self.returns_after(61, before)
        second = self.rig.iphones[-1]
        await until(lambda: second.count("AT+CLCC") >= 2, what="the end-once call list read")
        self.rig.initial_calls = list(self.phone.calls)
        before = len(self.rig.iphones)
        self.skew = 90                              # still inside the 180 s window of the first loss
        self.rig.listen()
        await self.rig.drop_link()                  # the link drops before the AT+CHUP is written
        await until(lambda: self.session.link is None, what="the loss")
        self.assertTrue(self.session.status_extras()["orphaned_call"])     # still up and unended: still reported
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
        await until(lambda: self.mgr.state == M.READY and len(self.rig.iphones) > before, timeout=15.0, what="the new link")
        # the next link judges it again inside the window and ends it once
        await until(lambda: sum(p.count("AT+CHUP") for p in self.rig.iphones) == 1, what="the one AT+CHUP")
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="orphaned_call cleared")
        await asyncio.sleep(0.4)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 1)

    async def test_an_answered_call_is_still_reported_and_ended_once_after_a_loss_before_the_end_is_written(self):
        await self.loss_before_the_end_once_write(self.hold_incoming_answered)

    async def test_a_dialed_call_is_still_reported_and_ended_once_after_a_loss_before_the_end_is_written(self):
        await self.loss_before_the_end_once_write(self.dial_active)

    async def test_a_guard_trip_on_an_unanswered_end_once_hangup_keeps_the_call_reported(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.hold_incoming_answered()
        before = await self.outage()
        self.mute_chup_on_new_links()
        await self.returns_after(61, before)
        await until(lambda: self.rig.iphones[-1].count("AT+CHUP") == 1, what="the end-once AT+CHUP")
        self.rig.iphones[-1].raw(b"\r\n+CIEV: 99,1\r\n")          # a hostile line while the AT+CHUP is unanswered
        await until(lambda: self.session.link is None, what="the trip")
        await asyncio.sleep(0.3)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    # ----- the loss record: review repairs, each written before its fix -----

    async def test_a_mac_that_sleeps_through_the_outage_never_ends_the_call_and_keeps_it_reported(self):
        """The monotonic clock stands still while a Mac sleeps: 5 s of it and 3 hours of the wall clock."""
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        await self.returns_after(5, before, wall=3 * 3600)
        await self.wait_calls(lambda cs: len(cs) == 1, "the call after the reconnect")
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])
        self.assertIsNone(self.session.reconnect_cap(self.mgr.clock()))        # the window is over on the wall clock
        self.phone.remote_hangup()
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="orphaned_call to clear")

    async def test_the_wall_clock_going_backward_is_report_only(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        await self.returns_after(5, before, wall=-60)
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_a_dialed_call_still_dialing_on_return_is_never_ended_and_stays_reported(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
        before = await self.outage()
        await self.returns_after(61, before)
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_a_dial_that_never_got_its_ok_is_never_ended_when_a_call_to_that_number_is_up_on_return(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        self.phone.withhold_ok("ATD", 5)
        task = asyncio.ensure_future(self.session.dial(self.job(), OWNER))
        await until(lambda: self.phone.dialed, what="the ATD to arrive")
        self.phone.remote_answers()                       # a call to the same number is up on the phone
        before = await self.outage()
        await asyncio.gather(task, return_exceptions=True)
        await self.returns_after(61, before)
        await asyncio.sleep(0.5)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_our_call_listed_without_a_number_on_return_is_reported_and_not_ended(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        self.rig.initial_calls[0].number = None
        self.rig.initial_calls[0].type = None
        await self.returns_after(61, before)
        await asyncio.sleep(0.6)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_our_call_that_loses_its_number_on_the_end_once_list_stays_reported(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        ours = self.rig.initial_calls[0]

        def setup(phone):
            reads = [0]

            def strip():
                reads[0] += 1
                if reads[0] == 1:
                    ours.number, ours.type = None, None       # after the judging list, the number vanishes
            phone.before_ok["AT+CLCC"] = strip
        _first_phone_from_now_on(self, setup)
        await self.returns_after(61, before)
        await asyncio.sleep(0.8)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_our_held_call_next_to_a_persons_active_call_with_one_row_missing_is_not_ended(self):
        """The held indicator must veto an end when the list shows only our row."""
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        self.rig.initial_calls[0].status = F.ST.HELD
        self.rig.initial_calls.append(self.phone._add(F.DIR_OUT, F.ST.ACTIVE, OTHER))
        _phones_from_now_on(self, lambda p: setattr(p, "hold_rows_after", 1))    # every list carries one row
        self.skew = self.wall_skew = 61
        self.rig.listen()
        await until(lambda: self.mgr.state == M.READY and self.session.link is not None and self.session.link.ready
                    and len(self.rig.iphones) > before, what="the new link")     # the list never turns consistent
        await asyncio.sleep(1.5)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_a_call_that_went_active_before_any_poll_and_returns_alerting_is_a_redial_and_is_not_ended(self):
        """"Was active" comes from the call indicator at the loss, not from whether a poll saw the call active."""
        self.use_a_skewed_clock()
        with mock.patch.object(S, "REFRESH_BUSY", 100.0):
            self.start()
            await self.ready(1)
            await self.session.dial(self.job(), OWNER)
            await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
            link = self.link
            link.request_refresh = lambda: None               # no poll between the answer and the loss
            self.phone.remote_answers()
            await until(lambda: link.tracker.call_ind == 1, what="the call indicator")
            self.assertEqual(self.calls()[0]["state"], "dialing")      # the last list is a poll behind
            before = await self.outage()
            for call in self.rig.initial_calls:
                call.status = F.ST.ALERTING                   # on return the number is ringing again: a redial
        await self.returns_after(61, before)
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_an_answered_call_survives_a_degraded_epoch_between_two_losses_and_is_ended_once(self):
        await self.degraded_epoch_between_two_losses(self.hold_incoming_answered)

    async def test_a_dialed_call_survives_a_degraded_epoch_between_two_losses_and_is_ended_once(self):
        await self.degraded_epoch_between_two_losses(self.dial_active)

    async def degraded_epoch_between_two_losses(self, start_call):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await start_call()
        before = await self.outage()
        _first_phone_from_now_on(self, lambda p: setattr(p, "_on_clcc", lambda: p.send_status("ERROR")))
        self.skew = 20
        self.rig.listen()
        await until(lambda: self.mgr.state == M.READY and self.session.link is not None and self.session.link.ready
                    and len(self.rig.iphones) > before, what="the degraded link")
        self.assertTrue(self.session.link.degraded)       # no call list was ever applied on this link
        self.assertTrue(self.session.status_extras()["orphaned_call"])
        before = await self.outage()                      # lost again, still inside the window of the first loss
        self.assertTrue(self.session.status_extras()["orphaned_call"])
        self.assertEqual(self.session.reconnect_cap(self.mgr.clock()), S.STRANDED_RECONNECT_MAX)
        await self.returns_after(61, before)
        await until(lambda: sum(p.count("AT+CHUP") for p in self.rig.iphones) == 1, what="the one AT+CHUP")
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="orphaned_call cleared")

    async def test_the_loss_time_is_taken_when_the_loss_is_first_seen_not_after_a_slow_cleanup(self):
        self.use_a_skewed_clock()
        owner = self

        class SlowTeardown:
            def on_link_up(self, link):
                pass

            def on_request(self, link, link_type):
                pass

            async def teardown(self, link):
                owner.skew += 100                           # the cleanup takes "100 s"

        self.session.sco_handler = SlowTeardown()
        self.start()
        await self.ready(1)
        await self.dial_active()
        started = self.mgr.clock()
        before = await self.outage()
        stamped = [r.lost_at for r in self.session.book.losses] if hasattr(self.session.book, "losses") else []
        # 200 s after the loss was seen, but only 100 s after the cleanup ended: the window counts from the first
        await self.returns_after(200, before)
        await asyncio.sleep(0.5)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])
        self.assertEqual(len(stamped), 1)
        self.assertLess(stamped[0] - started, 50)           # not 100 s later, after the cleanup

    async def test_a_second_loss_does_not_extend_the_faster_reconnect_period(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        _first_phone_from_now_on(self, lambda p: setattr(p, "_on_clcc", lambda: p.send_status("ERROR")))
        self.skew = 100
        self.rig.listen()
        await until(lambda: self.mgr.state == M.READY and self.session.link is not None and self.session.link.ready
                    and len(self.rig.iphones) > before, what="the degraded link")
        await self.outage()
        now = self.mgr.clock()
        self.assertEqual(self.session.reconnect_cap(now), S.STRANDED_RECONNECT_MAX)
        self.skew += 100                                    # 200 s after the FIRST loss
        self.assertIsNone(self.session.reconnect_cap(self.mgr.clock()))

    async def test_an_end_the_phone_accepts_while_the_call_stays_keeps_it_reported_and_is_never_repeated(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        _first_phone_from_now_on(self, lambda p: setattr(p, "_on_chup", lambda: p.send_ok()))   # OK, call stays
        await self.returns_after(61, before)
        await until(lambda: self.rig.iphones[-1].count("AT+CHUP") == 1, what="the one AT+CHUP")
        await asyncio.sleep(1.5)                            # several call list reads later
        self.assertTrue(self.session.status_extras()["orphaned_call"])     # an OK is not evidence that it ended
        self.assertEqual(self.rig.iphones[-1].count("AT+CHUP"), 1)
        self.phone.remote_hangup()
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="orphaned_call to clear")

    async def test_a_refused_end_keeps_the_call_reported_and_is_not_repeated_on_any_link(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.hold_incoming_answered()
        before = await self.outage()
        _first_phone_from_now_on(self, lambda p: setattr(p, "_on_chup", lambda: p.send_error()))
        await self.returns_after(61, before)
        await until(lambda: self.rig.iphones[-1].count("AT+CHUP") == 1, what="the one AT+CHUP")
        await asyncio.sleep(0.4)
        self.assertTrue(self.session.status_extras()["orphaned_call"])
        before = await self.outage()                        # a third link, still inside the window
        await self.returns_after(100, before)
        await asyncio.sleep(0.6)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 1)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def held_before_the_end_is_written(self):
        """The first list of the new link has judged the call; the end is held back until the test lets it go."""
        gate = asyncio.Event()
        real = S.Link._end_dropped_call

        async def held(link, record):
            await gate.wait()
            await real(link, record)

        patcher = mock.patch.object(S.Link, "_end_dropped_call", held)
        patcher.start()
        self.addCleanup(patcher.stop)
        return gate

    async def test_a_second_call_that_appears_before_the_end_is_written_stops_it_and_the_call_stays_reported(self):
        self.use_a_skewed_clock()
        gate = await self.held_before_the_end_is_written()
        self.start()
        await self.ready(1)
        await self.hold_incoming_answered()
        before = await self.outage()
        await self.returns_after(61, before)
        self.phone.start_outgoing_on_handset(OTHER)
        gate.set()
        await asyncio.sleep(0.8)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_the_window_ending_before_the_end_is_written_stops_it_and_the_call_stays_reported(self):
        self.use_a_skewed_clock()
        gate = await self.held_before_the_end_is_written()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        await self.returns_after(100, before)
        self.skew = 200                                     # past 180 s by the time of the fresh list
        gate.set()
        await asyncio.sleep(0.8)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_an_end_cut_off_before_the_write_does_not_flag_an_unrelated_call_on_the_next_link(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.hold_incoming_answered()
        before = await self.outage()
        self.lose_the_link_at_the_end_once_call_list()
        await self.returns_after(61, before)
        second = self.rig.iphones[-1]
        await until(lambda: second.count("AT+CLCC") >= 2, what="the end-once call list read")
        # the agent's call ended during the outage; a person has an unrelated one up
        self.rig.initial_calls = [F.CI(index=1, direction=F.DIR_OUT, status=F.ST.ACTIVE, mode=hfp_voice(),
                                       multi_party=hfp_not_conf(), number=OTHER, type=145)]
        before = len(self.rig.iphones)
        self.skew = 90
        self.rig.listen()
        await self.rig.drop_link()
        await until(lambda: self.mgr.state == M.READY and len(self.rig.iphones) > before, timeout=15.0, what="the new link")
        await self.wait_calls(lambda cs: len(cs) == 1, "the person's call")
        await until(lambda: not self.session.status_extras()["orphaned_call"], what="no false alarm")
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
        self.assertEqual(self.session.book.losses, [])


class GuardTests(Rig):
    async def trip_with(self, data, epoch=2):
        self.rig.listen()
        self.phone.raw(data)
        await self.ready(epoch)

    async def assert_one_trip(self):
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 1)

    async def test_a_chup_goes_out_on_a_trip_only_for_a_confirmed_sole_call(self):
        self.start()
        await self.ready(1)
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        await self.session.answer(self.job(), self.only_call()["path"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        first = self.phone
        self.rig.listen()
        first.raw(b"\r\n+CIEV: 99,1\r\n")
        await until(lambda: self.mgr.epoch == 2, what="the next epoch")
        self.assertEqual(first.count("AT+CHUP"), 1)

    async def test_no_chup_goes_out_when_a_call_event_came_after_the_last_call_list(self):
        # G2: a second call is arriving (+CIEV callsetup=1) and a hostile line follows at once.
        self.start()
        await self.ready(1)
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        await self.session.answer(self.job(), self.only_call()["path"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        await until(lambda: self.link.channel.idle, what="the channel to settle")
        await asyncio.sleep(0.3)
        first = self.phone
        setup = 1 + [s.indicator for s in self.link.hf.ag_indicators].index(F.hfp.AgIndicator.CALL_SETUP)
        self.rig.listen()
        first.raw(f"\r\n+CIEV: {setup},1\r\n\r\n+CIEV: 99,1\r\n".encode())
        await until(lambda: self.mgr.epoch == 2, what="the next epoch")
        await asyncio.sleep(0.8)
        self.assertEqual(first.count("AT+CHUP"), 0)
        await self.assert_one_trip()

    async def test_no_chup_goes_out_on_a_trip_for_a_handset_call(self):
        self.rig.initial_calls = [F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp_voice(),
                                       multi_party=hfp_not_conf(), number=OTHER, type=145)]
        self.start()
        await self.ready(1)
        first = self.phone
        self.rig.listen()
        first.raw(b"\r\n+CIEV: 99,1\r\n")
        await until(lambda: self.mgr.epoch == 2, what="the next epoch")
        await asyncio.sleep(0.8)
        self.assertEqual(first.count("AT+CHUP"), 0)

    async def test_a_trip_with_ata_and_atd_queued_sends_neither(self):
        self.start()
        await self.ready(1)
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        path = self.only_call()["path"]
        first = self.phone
        first.mute("AT+CLCC")                         # the phone stops answering the call list
        answer = asyncio.ensure_future(self.session.answer(self.job(), path))
        dial = asyncio.ensure_future(self.session.dial(self.job(), OTHER))
        await asyncio.sleep(0.15)
        self.rig.listen()
        first.raw(b"\r\n+CIEV: 99,1\r\n")
        results = await asyncio.wait_for(asyncio.gather(answer, dial, return_exceptions=True), 10)
        for result in results:
            self.assertIsInstance(result, Exception)
            self.assertTrue(getattr(result, "before_push", False), result)    # refusals: nothing was sent
        self.assertEqual([c for c in first.at_log if c == "ATA" or c.startswith("ATD")], [])
        await self.ready(2)

    async def test_no_carrier_with_the_call_list_pending_keeps_the_link(self):
        self.start()
        await self.ready(1)
        self.phone.nocarrier_before_clcc = True
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await until(lambda: self.link.hf.counts["terminal"] >= 1, what="the NO CARRIER to be counted")
        await until(lambda: self.phone.count("AT+CLCC") > before, what="a CLCC")
        await asyncio.sleep(0.3)
        self.assertEqual((self.mgr.state, self.mgr.epoch), (M.READY, 1))
        self.assertTrue(self.session.snapshot_state()[0].ok)

    async def test_no_carrier_with_nothing_pending_keeps_the_link_and_asks_for_a_refresh(self):
        self.start()
        await self.ready(1)
        await asyncio.sleep(0.4)
        before = self.phone.count("AT+CLCC")
        self.phone.send_status("NO CARRIER")
        await until(lambda: self.phone.count("AT+CLCC") > before, what="a refresh after NO CARRIER")
        self.assertEqual((self.mgr.state, self.mgr.epoch), (M.READY, 1))
        self.assertEqual(self.link.hf.counts["terminal"], 1)

    async def test_an_atd_with_its_ok_withheld_is_a_timeout_a_quarantine_and_the_call_is_ended_by_hangup(self):
        self.start()
        await self.ready(1)
        self.phone.withhold_ok("ATD")
        with self.assertRaises(TimeoutError):
            await self.session.dial(self.job(), OWNER)
        self.assertEqual(len(self.session.book.claims), 1)                 # kept: the call may be dialing
        self.assertTrue(self.link.hf.quarantine_open)
        with self.assertRaises(L.BackendBusy):                             # new jobs wait out the quarantine
            await self.session.hangup(self.job(), "/bumble/c1")
        self.phone.release_held_oks()                                      # the late OK, inside the window
        await until(lambda: self.link.hf.counts["late_status"] == 1, what="the late OK to be discarded")
        self.assertEqual((self.mgr.state, self.mgr.epoch), (M.READY, 1))
        await until(lambda: not self.link.hf.quarantine_open, what="the quarantine to end")
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "the dialing call after the resync")
        await self.session.hangup(self.job(), self.only_call()["path"])    # the service's end-on-sight
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    async def test_a_late_ok_after_the_quarantine_is_a_stray_reply_and_trips(self):
        self.start()
        await self.ready(1)
        self.phone.withhold_ok("ATD")
        with self.assertRaises(TimeoutError):
            await self.session.dial(self.job(), OWNER)
        await until(lambda: not self.link.hf.quarantine_open, what="the quarantine to end")
        await until(lambda: not self.link.channel.resync_needed and self.link.channel.idle, what="the resync")
        self.rig.listen()
        self.phone.release_held_oks()      # with nothing pending, and the resync read already done
        await self.ready(2)
        await self.assert_one_trip()

    async def test_a_second_late_reply_in_the_window_is_a_second_anomaly(self):
        self.start()
        await self.ready(1)
        self.phone.withhold_ok("ATD")
        with self.assertRaises(TimeoutError):
            await self.session.dial(self.job(), OWNER)
        self.rig.listen()
        self.phone.release_held_oks()
        self.phone.send_status("OK")
        await self.ready(2)
        await self.assert_one_trip()

    async def test_a_call_list_timeout_is_retried_once(self):
        self.start()
        await self.ready(1)
        self.phone.mute("AT+CLCC", 1)
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") >= before + 2, what="the retry")
        await asyncio.sleep(0.4)
        self.assertEqual((self.mgr.state, self.mgr.epoch), (M.READY, 1))
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    async def test_a_call_list_reply_that_arrives_just_after_its_deadline_does_not_trip(self):
        # Seen on the first live call: a ringing iPhone answered AT+CLCC a little after the deadline.
        self.start()
        await self.ready(1)
        self.link.channel.retry_delay = 0.5      # a gap wide enough to land the late OK inside it
        self.phone.withhold_ok("AT+CLCC")
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") > before and self.link.hf.pending_command is None,
                    what="the call list read to time out")
        self.phone.release_held_oks()      # the late OK, before the retry is written
        await until(lambda: self.phone.count("AT+CLCC") >= before + 2, what="the retry")
        await asyncio.sleep(0.4)
        self.assertEqual((self.mgr.state, self.mgr.epoch), (M.READY, 1))
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)
        self.assertEqual(self.link.hf.counts["late_status"], 1)

    def record_applies(self):
        """The length of every call list the service folds in from now on (the current link only)."""
        applied, original = [], self.link.channel.apply_clcc

        def apply(entries):
            applied.append(len(entries))
            return original(entries)
        self.link.channel.apply_clcc = apply
        return applied

    async def test_a_late_two_call_reply_finishes_before_the_retry_and_never_publishes_one_call(self):
        # G1: the first reply's second row and OK land after the old code would have written the retry.
        self.rig.initial_calls = [
            F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp_voice(), multi_party=hfp_not_conf(),
                 number=OTHER, type=145),
            F.CI(index=2, direction=F.DIR_IN, status=F.ST.HELD, mode=hfp_voice(), multi_party=hfp_not_conf(),
                 number=OWNER, type=145)]
        self.start()
        await self.ready(1)
        self.link.channel.retry_delay = 0.5
        applied = self.record_applies()
        self.phone.hold_rows_after = 1             # row 1 now; row 2 and the OK later
        self.phone.withhold_ok("AT+CLCC")
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") > before and self.link.hf.pending_command is None,
                    what="the call list read to time out")
        self.phone.hold_rows_after = None
        await asyncio.sleep(0.7)                   # past the old retry write (0.5 s), inside the drain
        self.assertEqual(self.phone.count("AT+CLCC"), before + 1)    # the retry has not been written
        self.phone.release_held_oks()
        await until(lambda: self.phone.count("AT+CLCC") >= before + 2, what="the retry")
        await until(lambda: applied, what="the call list to be applied")
        await asyncio.sleep(0.3)
        self.assertEqual(applied, [2])
        self.assertEqual((self.mgr.state, self.mgr.epoch), (M.READY, 1))
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    async def test_an_expired_reply_that_lands_after_the_retry_is_never_used(self):
        # G1, the nothing-arrived branch: the retry went out, then the old OK arrives. The retry's list is dropped.
        self.start()
        await self.ready(1)
        self.link.channel.retry_delay = 0.4
        applied = self.record_applies()
        self.phone.withhold_ok("AT+CLCC")
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") >= before + 2, what="the retry")
        self.rig.listen()
        self.phone.release_held_oks()
        await self.ready(2)
        await self.assert_one_trip()
        self.assertEqual(applied, [])

    async def test_a_started_reply_that_never_finishes_trips_and_no_retry_is_written(self):
        # B1: row 1 arrived, the OK never came within the drain bound. Writing the retry would let the old tail
        # answer it, a one-call list from a two-call phone. The guard trips instead.
        self.rig.initial_calls = [
            F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp_voice(), multi_party=hfp_not_conf(),
                 number=OTHER, type=145),
            F.CI(index=2, direction=F.DIR_IN, status=F.ST.HELD, mode=hfp_voice(), multi_party=hfp_not_conf(),
                 number=OWNER, type=145)]
        self.start()
        await self.ready(1)
        self.link.channel.retry_delay = 0.3
        applied = self.record_applies()
        first = self.phone                         # the trip brings a new link and a new phone
        self.phone.hold_rows_after = 1
        self.phone.withhold_ok("AT+CLCC")
        before = self.phone.count("AT+CLCC")
        self.rig.listen()
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") > before and self.link.hf.pending_command is None,
                    what="the call list read to time out")
        self.phone.hold_rows_after = None
        await asyncio.sleep(0.9)                   # past the drain bound (2 x 0.3 s)
        self.phone.release_held_oks()              # the old tail, too late
        await self.ready(2)
        await asyncio.sleep(0.3)
        self.assertEqual(first.count("AT+CLCC"), before + 1, "a retry was written")
        self.assertEqual(applied, [])
        await self.assert_one_trip()

    async def test_the_retrys_own_reply_after_the_watch_window_is_a_stray_status_and_trips(self):
        # S1: nothing arrived, the retry went out, the old reply answered it whole (used as the retry's answer);
        # the phone's second reply then arrives with nothing pending and trips the guard.
        self.start()
        await self.ready(1)
        self.link.channel.retry_delay = 0.3
        applied = self.record_applies()
        self.phone.withhold_ok("AT+CLCC")
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") > before and self.link.hf.pending_command is None,
                    what="the call list read to time out")
        self.phone.mute("AT+CLCC", 1)              # the retry's own reply is slow
        await until(lambda: self.phone.count("AT+CLCC") >= before + 2, what="the retry")
        await asyncio.sleep(0.05)
        self.phone.release_held_oks()              # the old reply answers the retry
        await until(lambda: applied, what="the retry's answer")
        await asyncio.sleep(0.6)                   # past the watch window
        self.assertEqual((self.mgr.state, self.mgr.epoch), (M.READY, 1))
        self.rig.listen()
        self.phone.send_status("OK")               # the phone's second reply, with nothing pending
        await self.ready(2)
        await self.assert_one_trip()

    async def test_the_mixed_flag_does_not_outlive_a_read_that_was_cut_short(self):
        # N3: the retry returned, the old status code landed inside the watch window, then the job was abandoned
        # (_writable raised). The flag must not stay set for the next read.
        self.start()
        await self.ready(1)
        hf, channel = self.link.hf, self.link.channel
        channel.retry_delay = 0.3
        self.phone.withhold_ok("AT+CLCC")
        before = self.phone.count("AT+CLCC")
        original = channel._writable

        def writable(job):
            if hf.clcc_phase == "watch" and hf.clcc_mixed:
                raise RuntimeError("abandoned")
            return original(job)
        channel._writable = writable
        self.rig.listen()
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") > before and hf.pending_command is None,
                    what="the call list read to time out")
        await until(lambda: self.phone.count("AT+CLCC") >= before + 2, what="the retry")
        self.phone.release_held_oks()              # the old status code, inside the watch window
        await until(lambda: hf.clcc_phase is None, what="the read to end")
        self.assertFalse(hf.clcc_mixed)
        self.assertEqual(hf.clcc_lines, 0)

    async def test_two_late_call_list_replies_are_still_a_trip(self):
        self.start()
        await self.ready(1)
        self.link.channel.retry_delay = 0.5      # a gap wide enough to land the late OK inside it
        self.phone.withhold_ok("AT+CLCC")
        before = self.phone.count("AT+CLCC")
        self.link.request_refresh()
        await until(lambda: self.phone.count("AT+CLCC") > before and self.link.hf.pending_command is None,
                    what="the call list read to time out")
        self.rig.listen()
        self.phone.release_held_oks()
        self.phone.send_status("OK")
        await self.ready(2)
        await self.assert_one_trip()

    async def test_a_second_call_list_timeout_trips(self):
        self.start()
        await self.ready(1)
        self.rig.listen()
        self.phone.mute("AT+CLCC")
        self.link.request_refresh()
        await self.ready(2)
        await self.assert_one_trip()

    async def test_the_hands_free_loop_ending_is_a_trip(self):
        self.start()
        await self.ready(1)
        self.rig.listen()
        self.link.hf.unsolicited_queue.put_nowait(None)
        await self.ready(2)
        await self.assert_one_trip()

    async def test_more_than_three_trips_in_an_hour_is_fatal(self):
        self.start()
        for epoch in (1, 2, 3, 4):
            await self.ready(epoch)
            if epoch == 4:
                break
            self.rig.listen()
            self.phone.raw(b"\r\n+CIEV: 99,1\r\n")
        self.rig.listen()
        self.phone.raw(b"\r\n+CIEV: 99,1\r\n")
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        self.assertIn("keeps sending", self.mgr.stop_reason)

    async def test_a_listener_that_raises_trips_the_guard_not_the_loop(self):
        self.start()
        await self.ready(1)
        self.rig.listen()

        def boom(_state):
            raise ValueError("12065550100")

        self.link.hf.on_indicator = boom
        self.phone.start_outgoing_on_handset(OTHER)
        await self.ready(2)
        await self.assert_one_trip()
        self.assertFalse(any("12065550100" in line for line in self.catcher.lines))


HOSTILE = {
    "indicator_index": b"\r\n+CIEV: 99,1\r\n",
    "indicator_value": b"\r\n+CIEV: 2,7\r\n",
    "stray_ok": b"\r\nOK\r\n",
    "long_line": b"\r\n" + b"X" * 300 + b"\r\n",
    "bad_clip": b"\r\n+CLIP: \"1_0\",145\r\n",
    "clcc_out_of_range": b"\r\n+CLCC: 9,1,4,0,0\r\n",
    "unparseable": b"\r\n+CLIP: (\r\n",
    "ring_with_parameters": b"\r\nRING: 1\r\n",
}


def _hostile_test(name, data):
    async def test(self):
        self.start()
        await self.ready(1)
        self.rig.listen()
        self.phone.raw(data)
        await self.ready(2)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 1)
        self.assertFalse(any(c.startswith(("ATA", "ATD")) for c in self.phone.at_log))
    test.__name__ = f"test_a_hostile_line_{name}_trips_the_guard_and_the_link_comes_back"
    return test


for _name, _data in HOSTILE.items():
    _test = _hostile_test(_name, _data)
    setattr(GuardTests, _test.__name__, _test)


def _volume_test(name, data):
    async def test(self):
        self.start()
        await self.ready(1)
        self.rig.listen()
        self.phone.raw(data)
        await asyncio.sleep(0.3)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)
        self.assertEqual(self.mgr.status()["state"], "READY")
    test.__name__ = f"test_an_iphone_volume_report_{name}_does_not_trip_the_guard"
    return test


# An iPhone reports its volume with "=" where the test phone uses ": " (seen on the first live incoming call).
for _name, _data in {"speaker": b"\r\n+VGS=7\r\n", "speaker_two_digits": b"\r\n+VGS=15\r\n",
                     "microphone": b"\r\n+VGM=0\r\n", "microphone_two_digits": b"\r\n+VGM=15\r\n"}.items():
    _test = _volume_test(_name, _data)
    setattr(GuardTests, _test.__name__, _test)

for _name, _data in {"volume_equals_out_of_range": b"\r\n+VGS=16\r\n", "volume_equals_text": b"\r\n+VGS=A\r\n",
                     "equals_on_another_code": b"\r\n+CIEV=2,1\r\n",
                     "volume_equals_with_a_tail": b"\r\n+VGS=7::junk\r\n",
                     "microphone_volume_equals_out_of_range": b"\r\n+VGM=16\r\n",
                     "microphone_volume_equals_with_a_tail": b"\r\n+VGM=7::junk\r\n"}.items():
    _test = _hostile_test(_name, _data)
    setattr(GuardTests, _test.__name__, _test)


class SecondRoundTests(Rig):
    """Review round 2: the acting write is gated at the write, and an AT+CHUP of ours is never repeated."""

    use_a_skewed_clock = LinkLossTests.use_a_skewed_clock
    outage = LinkLossTests.outage
    returns_after = LinkLossTests.returns_after
    dial_active = LinkLossTests.dial_active
    hold_incoming_answered = LinkLossTests.hold_incoming_answered

    def in_the_gap_before(self, prefix, action):
        """Run `action(hf)` at the one point the first check cannot see: after AtTx.send's own checks, before the protocol
        takes its command lock and writes (the stretch where a scheduled child task of wait_for runs)."""
        real = H.ServiceHf.execute_command

        async def execute(hf, cmd, *args, **kwargs):
            if cmd.startswith(prefix):
                action(hf)
            return await real(hf, cmd, *args, **kwargs)
        patcher = mock.patch.object(H.ServiceHf, "execute_command", execute)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fail_from_a_thread(self, _hf=None):
        t = threading.Thread(target=self.mgr.fail_usb, args=("cross-thread fault",))
        t.start()
        t.join()

    async def ringing(self):
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        return self.only_call()["path"]

    async def test_a_decline_is_not_written_when_the_manager_goes_fatal_in_the_gap_before_the_write(self):
        """Codex 3: the pre-write checks passed, then another thread latched FATAL before the write task ran."""
        self.start()
        await self.ready(1)
        path = await self.ringing()
        self.in_the_gap_before("AT+CHUP", self.fail_from_a_thread)
        with self.assertRaises(Exception) as caught:
            await self.session.hangup(self.job(), path)
        self.assertTrue(getattr(caught.exception, "before_push", False), caught.exception)
        await asyncio.sleep(0.3)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)

    async def test_an_answer_is_not_written_when_a_call_event_lands_in_the_gap_before_the_write(self):
        self.start()
        await self.ready(1)
        path = await self.ringing()
        self.in_the_gap_before("ATA", lambda hf: setattr(hf, "call_events", hf.call_events + 1))
        with self.assertRaises(L.BackendBusy):
            await self.session.answer(self.job(), path)
        await asyncio.sleep(0.3)
        self.assertEqual(self.phone.count("ATA"), 0)
        self.assertEqual(self.session.book.claims, [])          # nothing left the Mac: the claim never existed

    async def test_a_dial_and_a_tone_are_not_written_once_shutdown_has_begun(self):
        self.start()
        await self.ready(1)
        self.in_the_gap_before("ATD", lambda hf: self.mgr._set(M.STOPPING))
        with self.assertRaises(L.BackendNotReady):
            await self.session.dial(self.job(), OWNER)
        self.assertEqual(self.phone.count("ATD"), 0)
        self.assertEqual(self.session.book.claims, [])

    async def test_a_hangup_is_not_written_for_a_job_the_caller_has_already_been_told_timed_out(self):
        """Codex 3 (the job): the sync side expired the SENT job in the gap, so its caller was told 'unknown'."""
        self.start()
        await self.ready(1)
        path = await self.ringing()
        job = self.job()
        self.in_the_gap_before("AT+CHUP", lambda hf: setattr(job, "expired", True))
        with self.assertRaises(L.BackendBusy):
            await self.session.hangup(job, path)
        await asyncio.sleep(0.3)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)

    async def test_a_tone_and_a_hangup_all_are_not_written_when_the_manager_goes_fatal_in_the_gap(self):
        for prefix, call in (("AT+VTS", lambda: self.session.send_tone(self.job(), "5")),
                             ("AT+CHUP", lambda: self.session.hangup_all(self.job()))):
            with self.subTest(prefix):
                await self.asyncSetUp()
                try:
                    self.start()
                    await self.ready(1)
                    await self.dial_active()
                    await until(lambda: self.link.channel.idle, what="the channel to settle")
                    await asyncio.sleep(0.3)
                    self.in_the_gap_before(prefix, self.fail_from_a_thread)
                    with self.assertRaises(L.BackendNotReady):
                        await call()
                    await asyncio.sleep(0.3)
                    # the one sealed fatal hang-up of a claimed call still writes its own AT+CHUP: the refusal above is the proof
                    self.assertEqual(self.phone.count(prefix), 1 if prefix == "AT+CHUP" else 0)
                finally:
                    await self.asyncTearDown()

    async def test_the_end_once_hangup_is_not_written_when_the_manager_goes_fatal_in_the_gap(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        before = await self.outage()
        self.in_the_gap_before("AT+CHUP", self.fail_from_a_thread)
        self.skew = 61
        self.wall_skew = 61
        self.rig.listen()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL from the gap")
        await asyncio.sleep(0.5)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)

    async def guard_trips_with_a_claimed_call_after(self, make_terminal):
        self.start()
        await self.ready(1)
        await self.dial_active()
        await until(lambda: self.link.channel.idle, what="the channel to settle")
        await asyncio.sleep(0.3)
        hf = self.link.hf
        make_terminal()
        hf._fail("a hostile line")                  # synchronously: the loop has not run its seal yet
        await asyncio.sleep(0.3)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)

    async def test_the_guards_own_hangup_is_not_written_after_fatal(self):
        """Agy 4 / Codex 3: the guard checked the seal but never the manager's state."""
        await self.guard_trips_with_a_claimed_call_after(self.fail_from_a_thread)

    async def test_the_guards_own_hangup_is_not_written_while_stopping(self):
        await self.guard_trips_with_a_claimed_call_after(lambda: self.mgr._set(M.STOPPING))

    async def test_a_guard_trip_after_a_rejected_call_list_writes_no_hangup(self):
        """Agy 4(3): the cached list was refused (last_ok False), so the call it names may not be the one up now."""
        self.start()
        await self.ready(1)
        await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        await until(lambda: self.link.channel.idle, what="the channel to settle")
        await asyncio.sleep(0.3)
        self.link.last_ok = False
        self.link.hf._fail("a hostile line")
        await asyncio.sleep(0.3)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)

    async def test_an_ordinary_hangup_followed_by_a_link_loss_is_not_repeated_on_return(self):
        """Codex 8: the AT+CHUP left, the link dropped before the call was seen gone, the call is still listed on return."""
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        self.phone.mute("AT+CHUP")                      # written, never answered: the call stays up
        with self.assertRaises(TimeoutError):
            await self.session.hangup(self.job(), self.only_call()["path"])
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        before = await self.outage()
        await self.returns_after(61, before)
        await self.wait_calls(lambda cs: len(cs) == 1, "the call after the reconnect")
        await asyncio.sleep(0.6)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 1)
        self.assertTrue(self.session.status_extras()["orphaned_call"])       # reported until the call is gone

    async def test_a_guard_trips_hangup_followed_by_a_link_loss_is_not_repeated_on_return(self):
        self.use_a_skewed_clock()
        self.start()
        await self.ready(1)
        await self.dial_active()
        await until(lambda: self.link.channel.idle, what="the channel to settle")
        await asyncio.sleep(0.3)
        self.phone.mute("AT+CHUP")                      # the guard's AT+CHUP leaves and the call stays up
        self.rig.initial_calls = list(self.phone.calls)
        before = len(self.rig.iphones)
        self.phone.raw(b"\r\n+CIEV: 99,1\r\n")          # a hostile line: the guard trips and writes its own AT+CHUP
        await until(lambda: self.session.link is None, what="the trip")
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        await self.returns_after(61, before)
        await self.wait_calls(lambda cs: len(cs) == 1, "the call after the reconnect")
        await asyncio.sleep(0.6)
        self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 1)
        self.assertTrue(self.session.status_extras()["orphaned_call"])


class HfHookTests(unittest.TestCase):
    """ServiceHf's five hooks and the AtChannel tables, on a stub channel (no link, no loop needed)."""

    def make(self):
        import types
        events = types.SimpleNamespace(on=lambda *a, **k: None, EVENT_CLOSE="close")
        dlc = types.SimpleNamespace(multiplexer=types.SimpleNamespace(l2cap_channel=events), sink=None,
                                    written=[], write=lambda text: None)
        return H.ServiceHf(dlc, H.service_hf_configuration())

    def test_status_codes_answer_only_the_commands_they_belong_to(self):
        hf = self.make()
        for code in ("OK", "ERROR", "+CME ERROR"):
            self.assertTrue(hf._routes_status("AT+CLCC", code), code)
            self.assertTrue(hf._routes_status("ATD+12065550101;", code), code)
        for code in ("BUSY", "NO CARRIER", "NO ANSWER", "DELAYED", "BLACKLISTED"):
            self.assertFalse(hf._routes_status("AT+CLCC", code), code)
            self.assertFalse(hf._routes_status("ATA", code), code)
            self.assertTrue(hf._routes_status("ATD+12065550101;", code), code)

    def test_data_codes_are_routed_by_the_table_and_nothing_else(self):
        hf = self.make()
        self.assertEqual(hf._route_code("AT+CLCC"), "+CLCC")
        self.assertEqual(hf._route_code("AT+CIND=?"), "+CIND")
        self.assertEqual(hf._route_code("AT+CIND?"), "+CIND")
        self.assertEqual(hf._route_code("AT+BRSF=180"), "+BRSF")
        for cmd in ("AT+CLIP=1", "AT+VGS=15", "ATA", "AT+CHUP", "AT+VTS=1", "ATD+12065550101;", "AT+CMER=3,,,1"):
            self.assertIsNone(hf._route_code(cmd), cmd)

    def test_the_hangup_on_trip_switch_follows_the_gate_and_cannot_be_forced(self):
        hf = self.make()
        self.assertFalse(hf.hangup_on_fail)
        hf.hangup_on_fail = True
        self.assertFalse(hf.hangup_on_fail)
        hf.chup_gate = lambda: True
        self.assertTrue(hf.hangup_on_fail)
        hf.chup_gate = lambda: 1 / 0
        self.assertFalse(hf.hangup_on_fail)

    def test_the_service_allowlist_is_the_one_in_force(self):
        hf = self.make()
        self.assertEqual(hf.check("AT+CLCC"), "AT+CLCC")
        self.assertEqual(hf.check("ATD+12065550101;"), "ATD+12065550101;")
        for bad in ("ATD911;", "AT+BLDN", "ATD>1;", "AT+CHLD=1", "AT+VTS=12"):
            with self.assertRaises(atmod.DisallowedAtCommand):
                hf.check(bad)

    def test_the_deadlines_are_the_spec_table(self):
        self.assertEqual(H.DEADLINES, (("AT+CLCC", 2, 3), ("ATD", 3, 4), ("ATA", 2, 3), ("AT+CHUP", 2, 3),
                                       ("AT+VTS", 2, 3), ("AT+CLIP=1", 2, 3), ("AT+VGS", 2, 3)))
        self.assertEqual((H.QUARANTINE_SECONDS, H.CLCC_RETRY_DELAY, H.QUEUE_SIZE), (5.0, 1.0, 8))
        self.assertEqual(H.deadline_for("ATD+12065550101;"), (3, 4))

    def test_the_configuration_asks_for_caller_id_and_call_status_but_no_codec_negotiation(self):
        cfg = H.service_hf_configuration()
        names = {f.name for f in cfg.supported_hf_features}
        self.assertTrue({"CLI_PRESENTATION_CAPABILITY", "ENHANCED_CALL_STATUS"} <= names)
        self.assertNotIn("CODEC_NEGOTIATION", names)
        self.assertEqual([c.name for c in cfg.supported_audio_codecs], ["CVSD"])

    def test_the_real_indicator_values_are_kept_because_bumble_stores_them_in_the_wrong_field(self):
        hf = self.make()
        params = [[b"service", [b"0", b"1"]], [b"call", [b"0", b"1"]], [b"callsetup", [b"0", b"1", b"2", b"3"]]]
        self.assertEqual(H._parse_supported(params), [{0, 1}, {0, 1}, {0, 1, 2, 3}])
        self.assertIsNone(H._parse_supported([[b"x", [b"0-99"]]]))
        self.assertIsNone(H._parse_supported([[b"x", [b"1_0"]]]))
        hf.pending_command = "AT+CIND=?"
        hf._vet(b"+CIND: x", H.hfp.AtResponse("+CIND", params))
        self.assertEqual(hf.supported, [{0, 1}, {0, 1}, {0, 1, 2, 3}])


class FatalHangupTests(Rig):
    """A USB-class fault with a claimed live call writes AT+CHUP once, then the existing
    shutdown. With no claimed call the path is what it was."""

    async def answered(self):
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        await self.session.answer(self.job(), self.only_call()["path"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        await until(lambda: self.link.channel.idle, what="the channel to settle")
        await asyncio.sleep(0.3)

    def watch_close(self):
        """The CHUP count the phone had seen at the moment the transport closed."""
        self.seen_at_close = []
        real = self.steps.close_transport
        phone = self.phone

        async def close(transport):
            self.seen_at_close.append(phone.count("AT+CHUP"))
            await real(transport)
        self.steps.close_transport = close

    def usb_fault(self):
        logging.getLogger("bumble.transport.usb").error("transfer not completed (status 4)")

    async def test_a_usb_fault_during_a_claimed_call_writes_one_chup_before_the_transport_closes(self):
        self.start()
        await self.ready(1)
        await self.answered()
        self.watch_close()
        phone = self.phone
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertEqual((phone.count("AT+CHUP"), self.seen_at_close, self.steps.closes), (1, [1], 1))
        self.assertEqual([c for c in phone.at_log if c.startswith(("ATD", "ATA", "AT+VTS"))], ["ATA"])
        self.assertFalse(self.session.status_extras()["orphaned_call"])      # the hang-up was confirmed

    async def test_a_phone_that_does_not_answer_the_chup_is_waited_for_at_most_2_seconds_and_the_call_is_reported(self):
        self.start()
        await self.ready(1)
        await self.answered()
        self.watch_close()
        phone = self.phone
        phone.mute("AT+CHUP")
        started = time.monotonic()
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertLess(time.monotonic() - started, M.FATAL_HANGUP_TIMEOUT + 3.0)
        self.assertEqual((phone.count("AT+CHUP"), self.steps.closes), (1, 1))
        extras = self.session.status_extras()
        self.assertTrue(extras["orphaned_call"])
        self.assertEqual(extras["orphaned_reason"], S.FATAL_ORPHAN_TEXT)

    def fault_from_another_thread_inside(self, action):
        """Run mgr.fail_usb on a real thread, joined, from inside the decision of `action` (the last point before the
        write): the fault lands in the stretch where the answer body has no await left to notice it (S-B)."""
        real = C.decide
        mgr = self.mgr

        def decide(name, *args, **kwargs):
            if name == action:
                t = threading.Thread(target=mgr.fail_usb, args=("cross-thread fault",))
                t.start()
                t.join()
            return real(name, *args, **kwargs)
        return mock.patch.object(C, "decide", decide)

    async def test_no_ata_is_written_once_the_manager_is_fatal_whichever_thread_made_it_so(self):
        self.start()
        await self.ready(1)
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        path = self.only_call()["path"]
        with self.fault_from_another_thread_inside("answer"):
            with self.assertRaises(L.BackendNotReady):
                await self.session.answer(self.job(), path)
        self.assertEqual(self.phone.count("ATA"), 0)
        self.assertEqual(self.mgr.state, M.FATAL)

    async def test_no_tone_is_written_once_the_manager_is_fatal_whichever_thread_made_it_so(self):
        self.start()
        await self.ready(1)
        await self.answered()
        path = self.only_call()["path"]
        with self.fault_from_another_thread_inside("send_tone"):
            with self.assertRaises(L.BackendNotReady):
                await self.session.send_tone(self.job(), "5", path)
        self.assertEqual(self.phone.count("AT+VTS"), 0)

    def watch_cleanup(self):
        """Did Link.cleanup run to its end? A second cancellation aborts it at its first await (S-A)."""
        self.cleanups = []
        real = S.Link.cleanup

        async def cleanup(link):
            await real(link)
            self.cleanups.append(link)
        patcher = mock.patch.object(S.Link, "cleanup", cleanup)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_usb_fault_while_ready_lets_the_session_cleanup_finish(self):
        self.watch_cleanup()
        self.start()
        await self.ready(1)
        link = self.link
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        self.assertEqual(self.cleanups, [link])
        self.assertTrue(link.acl_down)

    async def test_a_usb_fault_during_a_claimed_call_lets_the_session_cleanup_finish(self):
        self.watch_cleanup()
        self.start()
        await self.ready(1)
        await self.answered()
        link = self.link
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        self.assertEqual(self.cleanups, [link])
        self.assertTrue(link.acl_down)

    async def test_a_usb_fault_during_a_guard_trips_cleanup_lets_that_cleanup_finish(self):
        self.watch_cleanup()
        self.start()
        await self.ready(1)
        link = self.link
        gate = asyncio.Event()
        handler = self.session.sco_handler
        real = handler.teardown

        async def slow(l):
            await gate.wait()
            await real(l)
        handler.teardown = slow
        self.mgr.request_trip("a guard trip", self.mgr.epoch)
        await until(lambda: link.closing, what="the trip's cleanup to start")
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.sleep(0.3)
        gate.set()
        await asyncio.wait_for(self.task, 15)
        self.assertEqual(self.cleanups, [link])
        self.assertTrue(link.acl_down)

    async def test_a_usb_fault_during_a_natural_link_ends_cleanup_lets_that_cleanup_finish(self):
        """Codex 9: an ordinary end (LinkEnded, nobody cancelled the task) is in its cleanup when the fault lands."""
        self.watch_cleanup()
        self.start()
        await self.ready(1)
        link = self.link
        gate = asyncio.Event()
        handler = self.session.sco_handler
        real = handler.teardown

        async def slow(l):
            await gate.wait()
            await real(l)
        handler.teardown = slow
        link.end_session("lost", "the protocol ended the session")     # not a cancellation: the session returns
        await until(lambda: link.closing, what="the cleanup to start")
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.sleep(0.3)
        gate.set()
        await asyncio.wait_for(self.task, 15)
        self.assertEqual(self.cleanups, [link])
        self.assertTrue(link.acl_down)

    async def test_no_chup_is_written_when_no_claimed_call_is_up(self):
        self.start()
        await self.ready(1)
        self.watch_close()
        phone = self.phone
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertEqual((phone.count("AT+CHUP"), self.steps.closes), (0, 1))
        extras = self.session.status_extras()
        extras.pop("call_view")                       # H2: a plain age field, checked in its own test
        self.assertEqual(extras, {"orphaned_call": False, "degraded": False, "orphaned_reason": "",
                                  "fatal_hangup": None})

    async def test_no_chup_is_written_for_a_call_the_handset_placed(self):
        self.start()
        await self.ready(1)
        self.phone.start_outgoing_on_handset(OTHER)
        await self.wait_calls(lambda cs: len(cs) == 1, "the handset call")
        phone = self.phone
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(phone.count("AT+CHUP"), 0)
        self.assertFalse(self.session.status_extras()["orphaned_call"])

    async def test_a_fault_that_means_the_device_is_gone_skips_the_chup_but_still_reports_the_call(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone = self.phone
        logging.getLogger("bumble.transport.usb").error("!!! exception while submitting transfer: LIBUSB_ERROR_NO_DEVICE")
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_nothing_else_is_admitted_once_the_fault_is_latched(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone = self.phone
        phone.mute("AT+CHUP")
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        started = time.monotonic()
        with self.assertRaises(L.BackendNotReady):
            await self.session.hangup(self.job(), self.only_call()["path"])
        with self.assertRaises(L.BackendNotReady):
            await self.session.dial(self.job(), OWNER)
        self.assertLess(time.monotonic() - started, 0.5)
        await asyncio.wait_for(self.task, 10)
        self.assertEqual([c for c in phone.at_log if c.startswith(("ATD", "AT+CHUP"))], ["AT+CHUP"])


    # ----- review repairs: what a job already running at the fault may still do -----

    async def test_a_tone_job_running_at_the_fault_writes_nothing_after_it(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone, fired = self.phone, []

        def hook():
            if not fired and self.link.channel._current is not None:
                fired.append(len(phone.at_log))
                self.usb_fault()
        phone.before_ok["AT+CLCC"] = hook
        tone = asyncio.ensure_future(self.session.send_tone(self.job(), "5"))
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        result = (await asyncio.gather(tone, return_exceptions=True))[0]
        self.assertTrue(fired)
        self.assertIsInstance(result, L.BackendNotReady)
        self.assertEqual([c for c in phone.at_log[fired[0]:] if c.startswith(("AT+VTS", "ATD", "ATA"))], [])
        self.assertEqual(phone.count("AT+CHUP"), 1)

    async def test_a_hangup_running_at_the_fault_and_the_fatal_hangup_write_one_chup_between_them(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone = self.phone
        path = self.only_call()["path"]
        phone.withhold_ok("AT+CLCC", 1)
        task = asyncio.ensure_future(self.session.hangup(self.job(), path))
        await until(lambda: phone.held_oks and self.link.channel._current is not None, what="a CLCC held")
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.sleep(0.05)
        phone.release_held_oks()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(phone.count("AT+CHUP"), 1)         # exactly one: zero would leave the call up

    async def test_a_hangup_unanswered_at_the_fault_for_the_same_call_gets_no_second_chup(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone = self.phone
        phone.mute("AT+CHUP")
        task = asyncio.ensure_future(self.session.hangup(self.job(), self.only_call()["path"]))
        await until(lambda: phone.count("AT+CHUP") == 1, what="the user's AT+CHUP")
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(phone.count("AT+CHUP"), 1)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def hung_up_then_a_later_call_then_a_fault(self, end_first):
        self.start()
        await self.ready(1)
        phone = self.phone
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        await end_first()
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        self.assertEqual(phone.count("AT+CHUP"), 1)
        self.assertTrue(self.link.hangup_window())     # the next call starts INSIDE the window: only its serial tells it apart
        await self.answered()
        self.assertTrue(self.link.hangup_window())
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        self.assertEqual(phone.count("AT+CHUP"), 2)    # one for the first call, exactly one for the later one
        self.assertFalse(self.session.status_extras()["orphaned_call"])

    async def test_a_fault_after_an_answered_call_was_hung_up_and_another_answered_writes_one_chup_for_the_second(self):
        async def hang_up_an_answered_call():
            await self.session.answer(self.job(), self.only_call()["path"])
            await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
            await self.session.hangup(self.job(), self.only_call()["path"])
        await self.hung_up_then_a_later_call_then_a_fault(hang_up_an_answered_call)

    async def test_a_fault_after_a_ringing_call_was_declined_and_another_answered_writes_one_chup_for_the_second(self):
        async def decline():
            await self.session.hangup(self.job(), self.only_call()["path"])
        await self.hung_up_then_a_later_call_then_a_fault(decline)

    async def test_the_guard_may_not_write_a_chup_of_its_own_once_the_channel_is_sealed(self):
        self.start()
        await self.ready(1)
        await self.answered()
        self.phone.mute("AT+CHUP")
        link = self.link
        self.assertTrue(link._chup_on_trip())
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.sleep(0.1)
        self.assertFalse(link._chup_on_trip())
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.phone.count("AT+CHUP"), 1)

    async def test_the_guard_may_not_write_a_chup_while_our_own_hangup_is_out(self):
        """P-F6b (review): the trip gate uses the same hangup_out() rule the fatal path does."""
        self.start()
        await self.ready(1)
        await self.answered()
        link = self.link
        self.assertTrue(link._chup_on_trip())
        link.chup_at, link.chup_inflight = link.now(), True
        link.chup_serials = frozenset(c.serial for c in link.tracker.calls(listed_only=True))
        self.assertTrue(link.hangup_out())
        self.assertFalse(link._chup_on_trip())
        link.chup_at, link.chup_inflight, link.chup_serials = None, False, frozenset()
        self.assertTrue(link._chup_on_trip())

    async def test_the_fatal_write_rechecks_the_call_list_and_the_device_at_the_moment_of_writing(self):
        self.start()
        await self.ready(1)
        await self.answered()
        link, phone = self.link, self.phone
        job = link.seal_for_fatal()
        link.hf.call_events += 1                    # a call event arrived since the last list
        self.assertFalse(await link.fatal_hangup(job, 0.5))
        self.assertEqual(phone.count("AT+CHUP"), 0)

    async def test_the_fatal_write_is_skipped_when_the_device_is_gone_by_then(self):
        self.start()
        await self.ready(1)
        await self.answered()
        link, phone = self.link, self.phone
        job = link.seal_for_fatal()
        self.assertFalse(await link.fatal_hangup(job, 0.5, gone=lambda: True))
        self.assertEqual(phone.count("AT+CHUP"), 0)

    async def test_an_in_transfer_log_line_followed_by_the_transport_ending_skips_the_chup(self):
        self.start()
        await self.ready(1)
        await self.answered()
        logging.getLogger("bumble.transport.usb").error("!!! IN[4] transfer not completed")
        self.mgr.transport.source.terminated.set_result(None)    # on_transport_lost, right after the log line
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(self.phone.count("AT+CHUP"), 0)
        self.assertTrue(self.session.status_extras()["orphaned_call"])

    async def test_a_fault_just_after_the_link_is_lost_still_reports_the_claimed_call(self):
        self.start()
        await self.ready(1)
        await self.answered()
        self.link._on_disconnection()      # ACL down seen; the session has not finished its cleanup yet
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        extras = self.session.status_extras()
        self.assertTrue(extras["orphaned_call"])
        self.assertEqual(extras["orphaned_reason"], S.FATAL_ORPHAN_TEXT)

    async def test_a_fault_during_the_end_once_hangup_still_reports_the_call(self):
        self.start()
        await self.ready(1)
        await self.answered()
        self.rig.initial_calls = list(self.phone.calls)
        self.mute_chup_on_new_links()
        await self.drop_and_return(2)
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the end-once AT+CHUP")
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        extras = self.session.status_extras()
        self.assertTrue(extras["orphaned_call"])
        self.assertEqual(extras["orphaned_reason"], S.FATAL_ORPHAN_TEXT)

    async def test_a_fault_while_a_call_is_stranded_carries_the_fixed_reason(self):
        self.start()
        await self.ready(1)
        await self.answered()
        self.rig.initial_calls = list(self.phone.calls)
        await self.rig.drop_link()
        await until(lambda: self.session.status_extras()["orphaned_call"], what="the stranded flag")
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        self.assertEqual(self.session.status_extras()["orphaned_reason"], S.FATAL_ORPHAN_TEXT)

    # ----- the loss record: the fatal path -----

    async def stranded_then(self, then):
        """A call answered, the link lost and the phone not back yet; `then` runs while the next link is connecting."""
        self.start()
        await self.ready(1)
        await self.answered()
        self.rig.initial_calls = list(self.phone.calls)
        await self.rig.drop_link()
        await until(lambda: self.session.status_extras()["orphaned_call"], what="the stranded flag")
        await until(lambda: self.mgr.state == M.CONNECTING and self.session.link is not None, what="a reconnect")
        await then()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        extras = self.session.status_extras()
        self.assertTrue(extras["orphaned_call"])
        self.assertEqual(extras["orphaned_reason"], S.FATAL_ORPHAN_TEXT)

    async def test_a_usb_fault_while_a_reconnect_is_connecting_reports_the_stranded_call_with_the_fixed_reason(self):
        async def fault():
            self.usb_fault()
        await self.stranded_then(fault)

    async def test_a_usb_fault_raised_by_the_reconnect_itself_still_reports_the_stranded_call(self):
        """The fault comes from the session loop's own step, so the manager is closing before the report would run."""
        self.start()
        await self.ready(1)
        await self.answered()
        self.rig.initial_calls = list(self.phone.calls)

        async def refuse(device, on):
            raise RuntimeError("the controller stopped answering")
        self.steps.set_page_scan = refuse
        await self.rig.drop_link()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 15)
        extras = self.session.status_extras()
        self.assertTrue(extras["orphaned_call"])
        self.assertEqual(extras["orphaned_reason"], S.FATAL_ORPHAN_TEXT)

    async def test_no_chup_is_written_when_the_last_call_list_was_refused_even_though_the_call_is_tracked(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone = self.phone
        self.link.publish(False, fresh=True)                # a later list contradicted the indicators: snapshot invalid
        self.assertEqual(len(self.link.tracker.calls(listed_only=True)), 1)      # the cached call is still there
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(phone.count("AT+CHUP"), 0)
        extras = self.session.status_extras()
        self.assertEqual((extras["orphaned_call"], extras["orphaned_reason"]), (True, S.FATAL_ORPHAN_TEXT))

    async def test_the_fatal_write_is_stopped_under_the_command_lock_when_a_call_event_comes_first(self):
        self.start()
        await self.ready(1)
        await self.answered()
        link, hf, phone = self.link, self.link.hf, self.phone
        job = link.seal_for_fatal()
        async with hf.command_lock:                         # another command holds the protocol
            task = asyncio.ensure_future(link.fatal_hangup(job, 2.0))
            await until(lambda: job.state == L.SENT, what="the write to be released and wait for the lock")
            hf.call_events += 1                             # a call event arrives while it waits
        self.assertFalse(await task)
        self.assertEqual(phone.count("AT+CHUP"), 0)

    async def test_the_fatal_write_is_stopped_under_the_command_lock_when_the_link_ends_first(self):
        self.start()
        await self.ready(1)
        await self.answered()
        link, hf, phone = self.link, self.link.hf, self.phone
        job = link.seal_for_fatal()
        async with hf.command_lock:
            task = asyncio.ensure_future(link.fatal_hangup(job, 2.0))
            await until(lambda: job.state == L.SENT, what="the write to be released and wait for the lock")
            link.acl_down = True                            # the transport went away while it waited
        self.assertFalse(await task)
        self.assertEqual(phone.count("AT+CHUP"), 0)

    async def test_an_ok_alone_does_not_clear_the_fatal_report_while_the_call_stays_up(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone = self.phone
        phone._on_chup = lambda: phone.send_ok()            # accepted, but the phone keeps the call
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertEqual(phone.count("AT+CHUP"), 1)
        extras = self.session.status_extras()
        self.assertEqual((extras["orphaned_call"], extras["orphaned_reason"]), (True, S.FATAL_ORPHAN_TEXT))

    async def test_the_fatal_hangup_result_is_reported_with_the_time_it_took(self):
        self.start()
        await self.ready(1)
        await self.answered()
        self.assertIsNone(self.session.status_extras()["fatal_hangup"])         # nothing before a fault
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        fault = self.session.status_extras()["fatal_hangup"]
        self.assertIs(fault["confirmed"], True)
        self.assertIsInstance(fault["after_s"], float)
        self.assertGreaterEqual(fault["after_s"], 0.0)
        self.assertLess(fault["after_s"], M.FATAL_HANGUP_TIMEOUT)

    async def test_a_fatal_hangup_the_phone_does_not_confirm_is_reported_unconfirmed(self):
        self.start()
        await self.ready(1)
        await self.answered()
        phone = self.phone
        phone._on_chup = lambda: phone.send_ok()            # accepted, but the phone keeps the call
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        fault = self.session.status_extras()["fatal_hangup"]
        self.assertIs(fault["confirmed"], False)
        self.assertIsInstance(fault["after_s"], float)

    async def test_no_hangup_is_reported_when_no_call_was_up_at_the_fault(self):
        self.start()
        await self.ready(1)
        self.usb_fault()
        await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
        await asyncio.wait_for(self.task, 10)
        self.assertIsNone(self.session.status_extras()["fatal_hangup"])

    async def test_shutdown_cancels_a_running_fatal_hangup(self):
        async def slow(link, job, timeout, gone=None):
            await asyncio.sleep(30)                          # a hang-up that would outlast the whole stop budget

        self.start()
        await self.ready(1)
        await self.answered()
        with mock.patch.object(S.Link, "fatal_hangup", slow):
            self.usb_fault()
            await until(lambda: self.mgr._hangup_task is not None, what="the fatal hang-up")
            started = time.monotonic()
            await self.mgr.shutdown()
            self.assertTrue(self.mgr._hangup_task.done())    # cancelled with the shutdown, not left to race the close
            self.assertLess(time.monotonic() - started, M.FATAL_HANGUP_TIMEOUT)    # and not waited for


class PagingDevice:
    """The two Device methods establish() uses: connect() follows a script, accept() only waits."""

    def __init__(self, script):
        self.script = list(script)
        self.classic_pending_accepts = {}
        self.connects = self.in_flight = self.max_in_flight = 0
        self.accepts = []
        self.timeouts = []

    async def connect(self, address, transport=None, timeout=None):
        self.connects += 1
        self.timeouts.append(timeout)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            return step
        finally:
            self.in_flight -= 1

    async def accept(self, address, timeout=None):
        self.accepts.append(address)
        await asyncio.Event().wait()


class TimerDevice:
    """connect() as the vendored one behaves: the page's own timer starts after the command status and, when it runs
    out, the cancel is sent; a task cancelled from outside sends nothing. Every page fails by its own timeout."""

    def __init__(self, status_delay):
        self.status_delay = status_delay
        self.classic_pending_accepts = {}
        self.connects = self.in_flight = self.cancels = self.cut_by_the_window = 0

    async def connect(self, address, transport=None, timeout=None):
        self.connects += 1
        self.in_flight += 1
        try:
            await asyncio.sleep(self.status_delay)
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout)
            except asyncio.TimeoutError:
                self.cancels += 1
                raise ConnectionError("page timeout") from None
        except asyncio.CancelledError:
            self.cut_by_the_window += 1
            raise
        finally:
            self.in_flight -= 1

    async def accept(self, address, timeout=None):
        await asyncio.Event().wait()


class EstablishRepageTests(unittest.IsolatedAsyncioTestCase):
    """A page that fails early is repeated inside the same window (support item C of decision row 44)."""

    async def test_a_page_that_fails_early_is_repeated_one_at_a_time_until_a_link_wins(self):
        device = PagingDevice([ConnectionError("x"), ConnectionError("y"), "the connection"])
        with mock.patch.object(S, "REPAGE_PAUSE", 0.05), mock.patch.object(S, "MIN_REPAGE", 0.5):
            winner = await S.establish(device, "bond", window=5.0)
        self.assertEqual(winner, ("the connection", "outgoing"))
        self.assertEqual((device.connects, device.max_in_flight), (3, 1))
        self.assertEqual(device.accepts, ["bond"])

    async def test_a_usb_class_error_is_raised_unchanged_and_never_repaged(self):
        class USBError(Exception):
            pass

        error = USBError("x")
        device = PagingDevice([error, "never used"])
        with mock.patch.object(S, "REPAGE_PAUSE", 0.05), mock.patch.object(S, "MIN_REPAGE", 0.5), \
                self.assertRaises(USBError) as seen:
            await S.establish(device, "bond", window=5.0)
        self.assertIs(seen.exception, error)
        self.assertEqual(device.connects, 1)

    async def test_no_second_page_when_the_window_has_no_time_left_for_the_pause(self):
        device = PagingDevice([ConnectionError("x"), "never used"])
        with mock.patch.object(S, "REPAGE_PAUSE", 1.0), self.assertRaises(S.EstablishFailed):
            await S.establish(device, "bond", window=0.3)
        self.assertEqual(device.connects, 1)

    async def test_no_page_is_in_flight_when_the_window_ends(self):
        """The vendored connect() starts its own timer after the command status and sends the cancel only when that timer
        runs out; a task cancelled at the window end sends nothing, so the page must end on its own before the window."""
        device = TimerDevice(status_delay=0.03)
        with mock.patch.object(S, "REPAGE_PAUSE", 0.2), mock.patch.object(S, "PAGE_MARGIN", 0.2, create=True), \
                mock.patch.object(S, "MIN_REPAGE", 0.3, create=True), self.assertRaises(S.EstablishFailed):
            await S.establish(device, "bond", window=1.4, connect_timeout=0.6)
        await asyncio.sleep(0.05)
        self.assertEqual((device.cut_by_the_window, device.in_flight), (0, 0))
        self.assertEqual(device.cancels, device.connects)       # every page that started ended with its own cancel
        self.assertGreaterEqual(device.connects, 2)

    async def test_a_repage_is_not_started_when_less_than_the_minimum_page_is_left(self):
        device = PagingDevice([ConnectionError("x"), "never used"])
        with mock.patch.object(S, "REPAGE_PAUSE", 0.05), mock.patch.object(S, "PAGE_MARGIN", 0.2, create=True), \
                mock.patch.object(S, "MIN_REPAGE", 5.0, create=True), self.assertRaises(S.EstablishFailed):
            await S.establish(device, "bond", window=3.0)
        self.assertEqual(device.connects, 1)

    async def test_the_default_page_timeout_still_fits_a_25_second_window(self):
        device = PagingDevice(["the connection"])
        await S.establish(device, "bond")
        self.assertEqual(device.timeouts, [S.CONNECT_TIMEOUT])

    async def test_the_default_pause_is_3_seconds(self):
        self.assertEqual((S.REPAGE_PAUSE, S.STRANDED_RECONNECT_MAX), (3.0, 5.0))


class RaceDevice:
    """connect() and accept() that finish at once, each with a result or an error, to race them."""

    def __init__(self, page, accept, accept_after=0.0):
        self.page, self.accept_result, self.accept_after = page, accept, accept_after
        self.classic_pending_accepts = {}

    async def connect(self, address, transport=None, timeout=None):
        await asyncio.sleep(0)
        if isinstance(self.page, BaseException):
            raise self.page
        return self.page

    async def accept(self, address, timeout=None):
        await asyncio.sleep(self.accept_after)
        if isinstance(self.accept_result, BaseException):
            raise self.accept_result
        return self.accept_result


class Link2:
    """A connection that records that it was given back."""

    def __init__(self):
        self.disconnected = 0

    async def disconnect(self):
        self.disconnected += 1


class EstablishUsbTests(unittest.IsolatedAsyncioTestCase):
    """A USB-class error beats every success, ends the race at once and gives back any connection made."""

    class USBError(Exception):
        pass

    async def test_a_usb_error_from_the_page_propagates_at_once_while_the_accept_is_still_listening(self):
        error = self.USBError("x")
        device = RaceDevice(error, None, accept_after=3600)
        started = time.monotonic()
        with self.assertRaises(self.USBError) as seen:
            await S.establish(device, "bond", window=5.0)
        self.assertIs(seen.exception, error)
        self.assertLess(time.monotonic() - started, 1.0)

    async def test_a_usb_error_beats_a_connection_the_phone_made_in_the_same_instant(self):
        error, link = self.USBError("x"), Link2()
        device = RaceDevice(error, link)
        with self.assertRaises(self.USBError):
            await S.establish(device, "bond", window=5.0)
        self.assertEqual(link.disconnected, 1)               # the connection that was made is given back

    async def test_a_usb_error_from_the_accept_beats_a_connection_the_page_made(self):
        error, link = self.USBError("x"), Link2()
        device = RaceDevice(link, error)
        with self.assertRaises(self.USBError):
            await S.establish(device, "bond", window=5.0)
        self.assertEqual(link.disconnected, 1)

    async def test_two_connections_in_the_same_instant_return_one_and_give_back_the_other(self):
        a, b = Link2(), Link2()
        device = RaceDevice(a, b)
        winner = await S.establish(device, "bond", window=5.0)
        self.assertEqual(winner[0].disconnected, 0)
        self.assertEqual(a.disconnected + b.disconnected, 1)


class ForgetDeadAcceptsTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_cancelled_accept_leaves_no_entry_behind(self):
        import types
        loop = asyncio.get_running_loop()
        done, cancelled, live = loop.create_future(), loop.create_future(), loop.create_future()
        done.set_result(1)
        cancelled.cancel()
        device = types.SimpleNamespace(classic_pending_accepts={"a": [done], "b": [cancelled], "c": [live]})
        for key in "abc":
            self.assertTrue(S.forget_dead_accepts(device, key))
        self.assertEqual(device.classic_pending_accepts, {})
        self.assertTrue(live.cancelled())                 # a live future would swallow the next request
        self.assertFalse(S.forget_dead_accepts(device, "a"))


class ScoHandlerTests(Rig):
    async def test_an_injected_handler_sees_the_link_up_the_request_and_the_teardown_before_the_acl_goes(self):
        events = []

        class Recorder:
            def on_link_up(self, link):
                events.append("up")

            def on_request(self, link, link_type):
                events.append(("request", link.connection is not None, link.tracker is not None))

            async def teardown(self, link):
                events.append(("teardown", link.connection.handle in link.device.connections))

        self.session.sco_handler = Recorder()
        self.start()
        await self.ready(1)
        self.rig.esco_request()
        await until(lambda: ("request", True, True) in events, what="the request to reach the handler")
        await self.mgr.shutdown()
        self.assertEqual(events[0], "up")
        self.assertIn(("teardown", True), events)          # the ACL was still up when the audio was torn down

    async def test_the_default_handler_rejects_every_request_with_reason_0d(self):
        sent = []
        real = self.rig.mac.send_async_command

        async def spy(command, check_status=True):
            if type(command).__name__ == "HCI_Reject_Synchronous_Connection_Request_Command":
                sent.append(command)         # the stock virtual controller has no handler for it: record only
                return
            return await real(command, check_status)

        self.rig.mac.send_async_command = spy
        self.start()
        await self.ready(1)
        self.rig.esco_request()
        await until(lambda: sent, what="the reject command")
        self.assertEqual(type(sent[0]).__name__, "HCI_Reject_Synchronous_Connection_Request_Command")
        self.assertEqual(sent[0].reason, 0x0D)
        self.assertEqual(sent[0].bd_addr, self.rig.phone_address)
        self.assertEqual(self.session.sco_handler.rejected, 1)

    async def test_a_handler_that_raises_drops_the_link_as_a_guard_trip(self):
        class Boom:
            def on_link_up(self, link):
                pass

            def on_request(self, link, link_type):
                raise RuntimeError("12065550100")

            async def teardown(self, link):
                pass

        self.session.sco_handler = Boom()
        self.start()
        await self.ready(1)
        self.rig.listen()
        self.rig.esco_request()
        await self.ready(2)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 1)


class ReviewFixTests(Rig):
    """Fixer round for work package 3: each test was written before its fix."""

    async def test_an_unlisted_handset_call_never_publishes_an_ok_snapshot(self):
        # Open question 14: the call indicator says 1 but AT+CLCC lists nothing.
        self.rig.initial_calls = [F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp_voice(),
                                       multi_party=hfp_not_conf(), number=OTHER, type=145)]
        with mock.patch.object(F.FakeIphone, "_on_clcc", lambda phone: phone.send_ok()):
            self.start()
            await until(lambda: self.mgr.state == M.READY, what="READY")
            for _ in range(8):
                snap, ready, degraded = self.session.snapshot_state()
                self.assertTrue(snap is None or not snap.ok, snap)
                if snap is not None:
                    self.assertIsNotNone(C.snapshot_problem(snap, self.session.clock(), ready=ready, degraded=degraded))
                await asyncio.sleep(0.25)
            before = self.phone.count("AT+CLCC")
            await asyncio.sleep(1.0)
            self.assertGreaterEqual(self.phone.count("AT+CLCC") - before, 2)     # re-read fast, not every 10 s

    async def test_a_refusal_with_a_known_status_keeps_its_name(self):
        """F7 (review): every PhoneRefused read ERROR because the error's text, not its name, was matched."""
        self.start()
        await self.ready(1)
        phone = self.phone
        phone._on_d = lambda number: phone.raw(b"\r\nBUSY\r\n")

        async def body(tx):
            await tx.send(atmod.dial_command(OWNER), acting=True)
        with self.assertRaises(H.PhoneRefused) as caught:
            await self.link.channel.run(L.Job(True), body)
        self.assertEqual(caught.exception.status, "BUSY")

    async def test_no_call_list_is_read_for_audio_code_while_the_slc_is_still_running(self):
        """P-F4 (review): a read during the SLC applies a list the next epoch's new_epoch() then renumbers."""
        self.start()
        await self.ready(1)
        await until(lambda: self.link.channel.idle, what="the channel to settle")
        link = self.link
        before = self.phone.count("AT+CLCC")
        link.slc_done = False
        try:
            self.assertIsNone(await link.fresh_calls(1.0))
        finally:
            link.slc_done = True
        self.assertEqual(self.phone.count("AT+CLCC"), before)
        self.assertIsNotNone(await link.fresh_calls(1.0))

    async def test_publishing_without_a_call_list_read_keeps_the_ok_flag_and_the_time(self):
        self.start()
        await self.ready(1)
        snap = self.session.snapshot_state()[0]
        await asyncio.sleep(0.05)
        self.link.publish()
        again = self.session.snapshot_state()[0]
        self.assertEqual((again.ok, again.taken_at), (snap.ok, snap.taken_at))
        self.link.last_ok = False
        self.link.publish()
        self.assertFalse(self.session.snapshot_state()[0].ok)

    async def close_then_drop(self, gap):
        self.start()
        await self.ready(1)
        self.rig.listen()
        await self.phone.dlc.multiplexer.l2cap_channel.disconnect()      # the phone closes the channel, then the ACL
        await asyncio.sleep(gap)
        await self.rig.drop_link()
        await self.ready(2)
        self.assertEqual(self.mgr.status()["guard_trips_hour"], 0)

    async def test_a_channel_close_then_an_acl_drop_50_ms_later_is_a_loss_not_a_trip(self):
        await self.close_then_drop(0.05)

    async def test_a_channel_close_then_an_acl_drop_500_ms_later_is_a_loss_not_a_trip(self):
        await self.close_then_drop(0.5)

    async def test_the_chup_is_drained_before_the_acl_disconnect(self):
        from bumble import rfcomm
        from bumble.device import Connection
        events = []
        real_drain, real_disconnect = rfcomm.DLC.drain, Connection.disconnect

        async def drain(dlc):
            events.append("drain")
            return await real_drain(dlc)

        async def disconnect(connection, *a, **k):
            events.append("disconnect")
            return await real_disconnect(connection, *a, **k)

        self.start()
        await self.ready(1)
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        await self.session.answer(self.job(), self.only_call()["path"])
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        first = self.phone
        self.rig.listen()
        with mock.patch.object(rfcomm.DLC, "drain", drain), mock.patch.object(Connection, "disconnect", disconnect):
            first.raw(b"\r\n+CIEV: 99,1\r\n")
            await until(lambda: "disconnect" in events, what="the ACL disconnect")
        self.assertEqual(first.count("AT+CHUP"), 1)
        self.assertIn("drain", events)
        self.assertLess(events.index("drain"), events.index("disconnect"))

    async def test_a_channel_stop_that_times_out_still_disconnects_the_acl(self):
        async def hang(channel):
            await asyncio.sleep(3600)

        self.start()
        await self.ready(1)
        connection = self.link.connection
        with mock.patch.object(H.AtChannel, "stop", hang), mock.patch.object(S, "TASKS_STOP_TIMEOUT", 0.1):
            self.phone.raw(b"\r\n+CIEV: 99,1\r\n")
            await until(lambda: connection.handle not in self.rig.mac.connections, what="the ACL to go down")

    async def test_a_setup_command_that_times_out_on_a_live_link_counts_as_a_trip(self):
        original = F.FakeIphone.__init__

        def init(phone, *a, **k):
            original(phone, *a, **k)
            phone.mute("AT+CLIP=1")

        self.rig.keep_listening()
        with mock.patch.object(F.FakeIphone, "__init__", init):
            self.start(listen=False)
            await until(lambda: self.mgr.status()["guard_trips_hour"] >= 1, timeout=8, what="a counted trip")

    async def test_a_first_call_list_that_times_out_twice_on_a_live_link_counts_as_a_trip(self):
        original = F.FakeIphone.__init__

        def init(phone, *a, **k):
            original(phone, *a, **k)
            phone.mute("AT+CLCC")

        self.rig.keep_listening()
        with mock.patch.object(F.FakeIphone, "__init__", init):
            self.start(listen=False)
            await until(lambda: self.mgr.status()["guard_trips_hour"] >= 1, timeout=8, what="a counted trip")

    async def refused_between_the_call_list_and_the_write(self, hook):
        self.start()
        await self.ready(1)
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        path = self.only_call()["path"]
        link, hf = self.link, self.link.hf
        job = self.job()
        self.phone.before_ok["AT+CLCC"] = lambda: hook(link, hf, job)
        try:
            with self.assertRaises(Exception) as caught:
                await asyncio.wait_for(self.session.answer(job, path), 5)
            self.assertTrue(getattr(caught.exception, "before_push", False), caught.exception)
            self.assertEqual(self.phone.count("ATA"), 0)
        finally:
            self.phone.before_ok.clear()
            hf.failure = None
            link.closing = False

    async def test_a_guard_failure_between_the_call_list_and_the_ata_stops_the_write(self):
        await self.refused_between_the_call_list_and_the_write(lambda link, hf, job: setattr(hf, "failure", "x"))

    async def test_a_dead_epoch_between_the_call_list_and_the_ata_stops_the_write(self):
        await self.refused_between_the_call_list_and_the_write(lambda link, hf, job: setattr(link, "closing", True))


class SourceRuleTests(unittest.TestCase):
    def test_the_worst_case_cleanup_budget_leaves_a_margin_under_the_managers_timeout(self):
        total = (S.TASKS_STOP_TIMEOUT * 2 + S.CHUP_DRAIN_TIMEOUT + S.SCO_DOWN_TIMEOUT + S.ACL_DISCONNECT_TIMEOUT)
        self.assertLessEqual(total, M.SESSION_CLEANUP_TIMEOUT - 0.5)

    ROOT = Path(__file__).resolve().parents[2]

    def test_accept_is_never_called_without_an_address_in_the_macbt_package(self):
        import re
        for path in (self.ROOT / "sparephone" / "macbt").glob("*.py"):
            if path.name in ("pcmsock.py", "faultinject.py"):
                continue                # Unix-socket accepts (the audio sockets, the fault trigger), not a Bluetooth device accept
            for number, line in enumerate(path.read_text().splitlines(), 1):
                code = line.split("#")[0]
                if re.search(r"\.accept\(", code):
                    self.assertIn("address", code, f"{path.name}:{number}")

    def test_the_session_modules_never_decode_or_log_peer_bytes(self):
        for name in ("hf.py", "session.py"):
            text = (self.ROOT / "sparephone" / "macbt" / name).read_text()
            self.assertNotIn("traceback", text)
            self.assertNotIn("format_exc", text)
            self.assertNotIn("exc_info", text)


# ----- pins from the second re-review of the decision build (attached to the classes above) -----

def _phones_from_now_on(self, setup):
    """Run `setup(phone)` on every test phone created from now on (the next links)."""
    real = F.FakeIphone.__init__

    def init(this, *args, **kwargs):
        real(this, *args, **kwargs)
        setup(this)
    patcher = mock.patch.object(F.FakeIphone, "__init__", init)
    patcher.start()
    self.addCleanup(patcher.stop)


def _first_phone_from_now_on(self, setup):
    """Run `setup(phone)` on the next test phone only; the ones after it are plain."""
    made = []
    _phones_from_now_on(self, lambda phone: (made.append(phone), setup(phone)) if not made else None)


def _mute_the_next_links_call_list(self):
    """The next link answers its first AT+CLCC and then never again: the end-once job's own read times out."""
    made = []

    def setup(phone):
        if not made:
            made.append(phone)
            phone.before_ok["AT+CLCC"] = lambda: phone.muted.__setitem__("AT+CLCC", 10 ** 6)
    _phones_from_now_on(self, setup)


async def _end_once_read_times_out(self, start_call):
    self.use_a_skewed_clock()
    self.start()
    await self.ready(1)
    await start_call()
    before = await self.outage()
    _mute_the_next_links_call_list(self)
    await self.returns_after(61, before)
    return self.session.link


async def _test_trip_answered(self):
    # The end-once call list times out twice (a guard trip, not a raw drop) before any AT+CHUP is written.
    link2 = await _end_once_read_times_out(self, self.hold_incoming_answered)
    await until(lambda: link2.ended.is_set() or self.session.link is not link2, timeout=20.0, what="the trip")
    await until(lambda: self.session.link is None, timeout=10.0, what="the session to finish the link")
    await asyncio.sleep(0.3)
    self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
    self.assertTrue(self.session.status_extras()["orphaned_call"])     # still up, never ended: it stays reported


async def _test_trip_dialed(self):
    link2 = await _end_once_read_times_out(self, self.dial_active)
    await until(lambda: link2.ended.is_set() or self.session.link is not link2, timeout=20.0, what="the trip")
    await until(lambda: self.session.link is None, timeout=10.0, what="the session to finish the link")
    await asyncio.sleep(0.3)
    self.assertEqual(sum(p.count("AT+CHUP") for p in self.rig.iphones), 0)
    self.assertTrue(self.session.status_extras()["orphaned_call"])


async def _test_radio_loss_in_the_grace(self):
    # The realistic radio loss: the call list read times out, then the link drops inside the trip's 1 s grace.
    link2 = await _end_once_read_times_out(self, self.hold_incoming_answered)
    await until(lambda: link2.tripped is not None, timeout=20.0, what="the timeout trip")
    await self.rig.drop_link()
    await until(lambda: self.session.link is None, timeout=10.0, what="the loss")
    await asyncio.sleep(0.3)
    self.assertTrue(self.session.status_extras()["orphaned_call"])
    self.assertTrue(self.session.book.losses)                          # the record is kept for the next link


LinkLossTests.test_an_answered_call_stays_reported_when_the_end_once_read_times_out = _test_trip_answered
LinkLossTests.test_a_dialed_call_stays_reported_when_the_end_once_read_times_out = _test_trip_dialed
LinkLossTests.test_a_call_stays_reported_when_the_radio_goes_during_the_end_once_read = _test_radio_loss_in_the_grace


async def _test_accepted_hangup_same_call_still_listed(self):
    # hangup_out(): the phone accepts our AT+CHUP but the call stays listed; a fault 0.4 s later writes no second one.
    self.start()
    await self.ready(1)
    await self.answered()
    phone = self.phone
    phone.mute("AT+CHUP", 1)
    task = asyncio.ensure_future(self.session.hangup(self.job(), self.only_call()["path"]))
    await until(lambda: phone.count("AT+CHUP") == 1, what="the hang-up at the phone")
    await asyncio.sleep(0.1)
    phone.raw(b"\r\nOK\r\n")          # accepted, but the phone keeps the call
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.3)
    self.assertTrue(self.link.hangup_out())
    self.usb_fault()
    await until(lambda: self.mgr.state == M.FATAL, what="FATAL")
    await asyncio.wait_for(self.task, 15)
    self.assertEqual(phone.count("AT+CHUP"), 1)
    self.assertTrue(self.session.status_extras()["orphaned_call"])


FatalHangupTests.test_a_hangup_the_phone_accepted_for_a_call_still_listed_gets_no_second_chup_at_a_fault = \
    _test_accepted_hangup_same_call_still_listed
