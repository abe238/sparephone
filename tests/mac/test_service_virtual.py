"""The real PhoneService on the real BumbleBackend, over Bumble's virtual controllers (work package 5, slow).

`BumbleBackend(_test_rig=...)` builds the LinkManager, the BtSession and the ScoHandler on the MacLoop thread;
the "iPhone" (fakephone.FakeIphone) and both controllers (testcontroller.TestController) are built there too,
because Bumble binds the running loop at construction. The service and these tests are ordinary threads, as in
production, so everything crosses the same `MacLoop.submit` door a real call does.

Nothing here opens USB or a radio: tests/mac/run.py blocks USB and sets TEST_ONLY, the rig replaces the
hardware steps, and every exit hook is a recorder (a watchdog firing is an assertion failure, never an
os._exit). All files go to temporary directories. Run with
mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_service_virtual

The one emergency-looking number below ("911") arrives FROM the fake phone as a call the handset placed; no
command containing it is ever built by the code under test, and the tests assert exactly that.
"""
import asyncio
import json
import logging
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_session_virtual as T
import testcontroller as TC

from sparephone import policy
from sparephone import status as S
from sparephone.backend_bumble import BumbleBackend
from sparephone.macbt import lifecycle as M
from sparephone.macbt import runtime
from sparephone.service import CallsUnavailable, PhoneService

OWNER = "+12065550100"
STRANGER = "+12065550199"
ACTING = ("ATD", "ATA", "AT+CHUP", "AT+VTS")


def write_cfg(path, **over):
    policy.write_config(path, OWNER)
    body = Path(path).read_text()
    for key, value in over.items():
        body = "\n".join(l for l in body.splitlines() if not l.startswith(key + " ")) + f"\n{key} = {value}\n"
    Path(path).write_text(body)
    os.chmod(path, 0o600)


class MaskingSteps(T.VirtualSteps):
    """The session tests' virtual hardware steps, plus what BumbleSteps.preflight does for logging: install the
    masking formatter on every root handler. It runs after the manager attached its PatternCounter."""

    def preflight(self, mgr):
        runtime.setup_masking()


class RigSpec:
    """The `_test_rig` duck of BumbleBackend."""

    def __init__(self, state_dir, hidden_hold=0, gates=None, inband=False):
        self.state_dir = state_dir
        self.hidden_hold, self.gates, self.inband = hidden_hold, gates, inband
        self.exits = []
        self.exit_fn = self.exits.append              # a watchdog must never os._exit a test process
        self.channel_options = dict(T.FAST)
        self.phone_rig = None
        self.steps = None

    async def secure(self, connection):               # the link key is the probe's business, not this test's
        return None

    async def make_steps(self):
        self.phone_rig = TC.make_rig()
        await self.phone_rig.start()
        self.phone_rig.keep_listening()               # the phone pages back for every page of the Mac
        self.steps = MaskingSteps(self.phone_rig)
        return self.steps


class ServiceCase(unittest.TestCase):
    inbound = '"allowlist"'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        # LIFO: this runs last, after the service and the backend are down.
        self.addCleanup(self._no_exit_requested)
        saved = (list(logging.root.handlers), [h.formatter for h in logging.root.handlers],
                 logging.root.manager.disable)
        self.addCleanup(self._restore_logging, saved)
        supports = TC.patch_supports()
        supports.__enter__()
        self.addCleanup(supports.__exit__, None, None, None)
        self.cfg = self.dir / "config.toml"
        write_cfg(self.cfg, inbound_answer=self.inbound, auto_answer="false")
        self.backend = self.svc = self.rig = None

    def _no_exit_requested(self):
        if self.rig is not None:
            self.assertEqual(self.rig.exits, [], "a watchdog asked the process to exit")

    @staticmethod
    def _restore_logging(saved):
        handlers, formatters, disable = saved
        for handler in list(logging.root.handlers):
            if handler not in handlers:
                logging.root.removeHandler(handler)
        for handler, formatter in zip(handlers, formatters):
            handler.setFormatter(formatter)
        logging.disable(disable)

    def boot(self, **rig_kw):
        state = self.dir / "state"
        state.mkdir(mode=0o700, exist_ok=True)
        self.rig = RigSpec(state, **rig_kw)
        self.backend = BumbleBackend(_test_rig=self.rig)
        self.addCleanup(self.backend.close)
        self.svc = PhoneService(self.backend, config_path=self.cfg, state_dir=self.dir / "svc-state",
                                state_file=self.dir / "call-state.json", call_poll=0.05, sms_poll=600,
                                dtmf_delay=0.1, dtmf_gap=0.05, ring_delay=0.05)
        self.svc.caller_id_wait = 0.5
        self.svc.withheld_decline_grace = 0.5
        self.svc.start()                                # reads rule_loaded before the link exists: not loaded
        self.addCleanup(self.svc.shutdown)
        self.until(lambda: self.backend.link_status()["state"] == M.READY and self.svc.calls_ok
                   and self.svc.routing.get("rule_loaded") is True, 20, "READY with the routing rule loaded")
        return self

    # ----- helpers -----

    def until(self, pred, timeout=8.0, what="condition"):
        end = time.monotonic() + timeout
        while True:
            try:
                if pred():
                    return
            except (CallsUnavailable, KeyError, IndexError, AttributeError):
                pass
            if time.monotonic() > end:
                link = self.backend.link_status() if self.backend else {}
                raise AssertionError(f"{what} not reached in {timeout} s (state {link.get('state')}, "
                                     f"history {list(self.backend._mgr.history)[-6:] if self.backend and self.backend._mgr else None})")
            time.sleep(0.02)

    def holds(self, pred, seconds, what="condition"):
        """pred stays true for `seconds` (a negative check that cannot pass by being early)."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.assertTrue(pred(), f"{what} stopped holding")
            time.sleep(0.05)

    def on_loop(self, fn, timeout=10.0):
        async def run():
            result = fn()
            if asyncio.iscoroutine(result):
                result = await result
            return result
        return asyncio.run_coroutine_threadsafe(run(), self.backend._macloop.loop).result(timeout)

    @property
    def phone(self):
        return self.rig.phone_rig.iphone

    def log(self):
        return list(self.phone.at_log)

    def acting(self):
        return [c for c in self.log() if c.startswith(ACTING)]

    def count(self, prefix):
        return sum(1 for c in self.log() if c.startswith(prefix))

    def ring(self, number, **kw):
        self.on_loop(lambda: self.phone.ring(number, **kw))

    def svc_calls(self):
        with self.svc.lock:
            return dict(self.svc.calls)

    def wait_state(self, path_state, what):
        self.until(lambda: any(c["state"] == path_state for c in self.svc_calls().values()), 8, what)

    def answered_with_audio(self, number=OWNER):
        """Ring, answer through the service, let the phone open the audio link, wait until the service reports audio."""
        self.ring(number)
        self.wait_state("incoming", "the incoming call")
        res = self.svc.op_answer()
        self.assertEqual(res["status"], S.OK, res)
        self.until(lambda: "ATA" in self.log(), 5, "ATA at the phone")
        self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "an active call")
        self.on_loop(lambda: self.rig.phone_rig.esco_request())
        self.start_inbound_audio()
        self.until(lambda: self.svc.audio_attached, 8, "the audio link attached")
        return res

    def start_inbound_audio(self):
        """A real phone sends audio on its open link all the time; the bridge retires a stream that falls silent for a
        second (its stall watchdog). Send zeros from the phone's side, 3 ms apart, until the test ends."""
        ctrl = self.rig.phone_rig.ctrl_mac

        async def run():
            while True:
                sco = getattr(getattr(self.backend._sco, "_rec", None), "sco", None)
                if sco is not None:
                    ctrl.inject_sco(sco.handle, bytes(48))
                await asyncio.sleep(0.003)

        task = self._inbound_task = self.on_loop(lambda: asyncio.ensure_future(run()))
        self.addCleanup(lambda: self.on_loop(task.cancel))


class SafetyKnobVisibilityTests(ServiceCase):
    """A lowered D3 hold or the D2 in-band fallback must show in status, in the log and in the checkpoint file."""

    def test_a_lowered_hold_and_the_inband_switch_are_reported_logged_and_checkpointed(self):
        with self.assertLogs("sparephone", "WARNING") as logs:
            self.boot(hidden_hold=0, inband=True)
        link = self.backend.link_status()
        self.assertEqual(link["hidden_hold_s"], 0)
        self.assertIs(link["inband"], True)
        text = " ".join(logs.output)
        self.assertIn("hidden-caller hold", text)
        self.assertIn("in-band", text)
        checkpoints = (self.dir / "state" / runtime.CHECKPOINT_FILE).read_text()
        self.assertIn("safety setting changed: hidden_hold_s=0", checkpoints)
        self.assertIn("safety setting changed: inband=on", checkpoints)

    def test_the_defaults_are_reported_and_raise_no_warning(self):
        self.boot(hidden_hold=None, inband=False)
        link = self.backend.link_status()
        self.assertEqual(link["hidden_hold_s"], 3600.0)
        self.assertIs(link["inband"], False)
        self.assertNotIn("safety setting changed", (self.dir / "state" / runtime.CHECKPOINT_FILE).read_text())


class ReadyTests(ServiceCase):
    def test_a_running_backend_reports_a_safe_ready_link(self):
        self.boot()
        link = self.backend.link_status()
        self.assertEqual((link["state"], link["telephony"], link["card"], link["backend"]),
                         (M.READY, True, True, "bumble"))
        self.assertEqual((link["obex"], link["map_session"]), (True, False))     # texts usable, session opens lazily
        self.assertTrue(link["attended_only"])              # no hardware gate has passed
        self.assertIs(link["orphaned_call"], False)
        rep = self.backend.routing_check()
        self.assertTrue(rep["ok"], rep)
        self.assertTrue(rep["rule_loaded"])
        self.assertEqual((rep["violation"], rep["scan_violation"], rep["problems"], rep["peer_is_bond"]),
                         (False, False, [], True))
        self.assertEqual(self.backend.get_calls(), [])
        self.assertEqual(self.backend.pairing_status(),
                         {"agent_active": False, "pairable": False, "discoverable": False, "connectable": False})
        self.assertEqual(self.rig.steps.scan_log[:3], [False, True, False])     # off at boot, on to connect, off
        self.assertEqual(self.acting(), [])
        self.assertIsNotNone(self.backend._macloop.heartbeat)      # armed by the manager at POWERED
        self.assertEqual(len(self.backend._macloop.heartbeat.probes), 1)

    def test_the_service_started_before_the_link_existed_and_still_ended_up_ready(self):
        self.boot()
        state = (self.dir / "state" / runtime.LATCH_FILE)
        self.assertEqual(json.loads(state.read_text())["state"], "open")         # the manager wrote the latch
        self.assertEqual(oct(os.stat(state).st_mode & 0o777), oct(0o600))
        self.assertTrue((self.dir / "state" / runtime.CHECKPOINT_FILE).is_file())

    def test_rule_loaded_follows_each_of_its_conditions(self):
        self.boot()
        mgr = self.backend._mgr
        handler = logging.root.handlers[-1]

        def loaded():
            return self.backend.routing_check()

        saved_formatter = handler.formatter
        handler.setFormatter(logging.Formatter("%(message)s"))                     # an unmasked root handler
        self.assertFalse(loaded()["rule_loaded"])
        self.assertFalse(loaded()["ok"])
        handler.setFormatter(saved_formatter)
        self.assertTrue(loaded()["rule_loaded"])

        mgr.device.host.snooper = object()                                         # a snooper would record audio
        self.assertFalse(loaded()["rule_loaded"])
        mgr.device.host.snooper = None
        self.assertTrue(loaded()["rule_loaded"])

        factory = mgr.device.pairing_config_factory
        mgr.device.pairing_config_factory = lambda connection: None                # not refuse-everything
        self.assertFalse(loaded()["rule_loaded"])
        mgr.device.pairing_config_factory = factory
        self.assertTrue(loaded()["rule_loaded"])

        logging.disable(logging.NOTSET)                                            # DEBUG would be enabled
        self.assertFalse(loaded()["rule_loaded"])
        logging.disable(logging.DEBUG)
        self.assertTrue(loaded()["rule_loaded"])

    def test_a_page_scan_left_on_while_ready_is_a_violation_the_service_acts_on(self):
        self.boot()
        mgr = self.backend._mgr
        mgr._scan_on = True
        try:
            rep = self.backend.routing_check()
            self.assertTrue(rep["scan_violation"])
            self.assertTrue(rep["violation"])
            self.assertFalse(rep["ok"])
            self.assertTrue(self.backend.pairing_status()["connectable"])
        finally:
            mgr._scan_on = False
        self.assertTrue(self.backend.routing_check()["ok"])

    def test_both_gates_true_lift_attended_only_and_nothing_less_does(self):
        for gates, attended in (({"G1": True, "G2": True}, False), ({"G1": True, "G2": False}, True),
                                ({"G1": True}, True), ({"G1": "yes", "G2": "yes"}, True), (None, True)):
            with self.subTest(gates=gates):
                self.boot(gates=gates)
                self.assertEqual(self.backend.link_status()["attended_only"], attended)
                self.backend.close()
                self.svc.shutdown()


class InboundTests(ServiceCase):
    def test_an_allowlisted_caller_is_answered_and_gets_silence_until_hung_up(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self.assertEqual(self.count("ATA"), 1)
        call = self.svc.op_status()["call"]
        self.assertEqual((call["direction"], call["state"], call["audio"]), ("incoming", "active", True))
        mac = self.rig.phone_rig.ctrl_mac
        self.until(lambda: mac.sco_sdu_count >= 5, 5, "silence units")
        self.assertTrue(all(not any(sdu) for sdu in mac.sco_sdus), "only zeros: the units are the bridge's now")
        rep = self.backend.routing_check()
        self.assertEqual((rep["ok"], rep["call_streams"], rep["bad_links"]), (True, 1, []))
        self.assertEqual(self.svc.op_hangup()["status"], S.OK)
        self.until(lambda: self.count("AT+CHUP") == 1, 5, "AT+CHUP")
        self.until(lambda: not self.svc_calls() and self.svc.owned is None, 5, "the call gone")
        self.until(lambda: not self.backend._sco.status()["sco_up"], 5, "the audio link down")

    def test_auto_answer_speaks_the_greeting_then_hangs_up(self):
        from sparephone import greeting_speech
        write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="true")
        self.boot()
        since = self.svc.events.latest_seq()
        with mock.patch.object(greeting_speech, "render_speech", return_value=b"\1\0" * 8000):   # 0.5 s, no server
            self.ring(OWNER)
            self.until(lambda: "ATA" in self.log(), 8, "the automatic answer")
            self.on_loop(lambda: self.rig.phone_rig.esco_request())
            ev = self.svc.events.wait(["call.greeted"], since=since, timeout=15)
        self.assertIsNotNone(ev)
        self.assertIs(ev["spoke"], True)                     # the Mac route plays the greeting through the bridge
        self.until(lambda: self.count("AT+CHUP") == 1, 5, "the hang-up after the greeting")

    def test_a_stranger_is_declined_with_one_chup_and_the_owner_is_not(self):
        self.boot()
        since = self.svc.events.latest_seq()
        self.ring(STRANGER)
        self.assertIsNotNone(self.svc.events.wait(["call.declined"], since=since, timeout=10))
        self.until(lambda: self.count("AT+CHUP") == 1, 5, "the decline")
        self.until(lambda: not self.phone.calls, 5, "the call gone at the phone")
        since = self.svc.events.latest_seq()
        self.ring(OWNER)
        self.wait_state("incoming", "the owner's call")
        self.holds(lambda: self.count("AT+CHUP") == 1 and self.svc_calls(), 2.0, "the owner's call left ringing")
        self.assertIsNone(self.svc.events.wait(["call.declined"], since=since, timeout=0))

    def test_a_successful_decline_logs_no_error_line(self):
        self.boot()
        since = self.svc.events.latest_seq()
        with self.assertNoLogs("sparephone", logging.ERROR):
            self.ring(STRANGER)
            self.assertIsNotNone(self.svc.events.wait(["call.declined"], since=since, timeout=10))
            self.until(lambda: self.count("AT+CHUP") == 1 and not self.phone.calls, 5, "the decline")
            self.until(lambda: not self.svc_calls(), 5, "the call gone at the service")
            time.sleep(1.5)                            # the decline loop's own re-check comes after its first delay

    def test_a_withheld_caller_is_declined_after_the_wait_when_d3_is_disabled(self):
        self.boot(hidden_hold=0)
        t0 = time.monotonic()
        self.ring("")
        self.until(lambda: self.count("AT+CHUP") == 1, 10, "the decline of a withheld caller")
        self.assertGreaterEqual(time.monotonic() - t0, 0.9)          # the caller-ID wait (0.5) plus the grace (0.5)

    def test_a_withheld_caller_keeps_ringing_when_d3_is_enabled(self):
        self.boot(hidden_hold=3600)
        self.ring("")
        self.wait_state("incoming", "the withheld call")
        self.holds(lambda: self.acting() == [] and any(c["state"] == "incoming" for c in self.svc_calls().values()),
                   3.5, "a withheld caller left ringing on the handset")

    def test_a_late_caller_id_is_decided_on_the_number_that_arrives(self):
        self.boot()
        self.svc.caller_id_wait = 3.0
        self.ring(OWNER, in_clcc=False, clip_delay=1.0)
        self.wait_state("incoming", "the ringing call")
        self.until(lambda: next(iter(self.svc_calls().values()))["number"] == OWNER, 6, "the late number")
        self.holds(lambda: self.count("AT+CHUP") == 0, 2.0, "the owner not declined")
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.until(lambda: "ATA" in self.log(), 5, "ATA")

    def test_a_late_caller_id_of_a_stranger_is_declined(self):
        self.boot()
        self.svc.caller_id_wait = 3.0
        self.ring(STRANGER, in_clcc=False, clip_delay=1.0)
        self.until(lambda: self.count("AT+CHUP") == 1, 10, "the decline once the number is known")


class HangupNoiseTests(ServiceCase):
    def test_a_normal_hangup_logs_no_error_line(self):
        self.boot()
        self.answered_with_audio(OWNER)
        with self.assertNoLogs("sparephone", logging.ERROR):
            self.assertEqual(self.svc.op_hangup()["status"], S.OK)
            self.until(lambda: not self.svc_calls() and self.svc.owned is None, 5, "the call gone")
            self.until(lambda: not self.backend._sco.status()["sco_up"], 5, "the audio link down")
            time.sleep(1.0)

    def test_a_remote_hangup_logs_no_error_line(self):
        self.boot()
        self.answered_with_audio(OWNER)
        with self.assertNoLogs("sparephone", logging.ERROR):
            self.on_loop(lambda: self.phone.remote_hangup())
            self.until(lambda: not self.svc_calls() and self.svc.owned is None, 5, "the call gone")
            time.sleep(1.0)

    def test_an_audio_link_that_fails_while_the_call_is_up_is_still_dead_and_hangs_up(self):
        self.boot()
        since = self.svc.events.latest_seq()
        self.answered_with_audio(OWNER)
        link = next(iter(self.rig.phone_rig.phone.sco_links.values()))
        with self.assertLogs("sparephone", logging.ERROR) as seen:
            self.on_loop(lambda: link.disconnect())
            self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=since, timeout=12))
            self.until(lambda: self.count("AT+CHUP") >= 1, 8, "the fail-closed hang-up")
        self.assertTrue(any("exited; hanging up" in m or "not linked" in m for m in seen.output), seen.output)


class LinkOutageLogTests(ServiceCase):
    def test_an_unreadable_call_list_logs_once_then_at_most_every_ten_seconds_and_a_good_read_resets_it(self):
        """About 1,900 identical lines a minute during a link outage; the retry cadence itself is unchanged.
        One ERROR per outage; the repeats are INFO, still no more often than every ten seconds."""
        self.boot()
        snap = {"path": "/bumble/c1", "call_id": "x"}
        err_text = "not hanging up: the call list could not be read"
        info_text = "still not hanging up: the call list still cannot be read"

        def counts(seen):
            errs = sum(r.levelno == logging.ERROR and r.getMessage() == err_text for r in seen.records)
            infos = sum(r.levelno == logging.INFO and r.getMessage() == info_text for r in seen.records)
            return errs, infos

        with mock.patch.object(self.backend, "get_calls", side_effect=CallsUnavailable("down")):
            with self.assertLogs("sparephone", logging.INFO) as seen:
                results = [self.svc._hangup_path(snap["path"], snap) for _ in range(60)]
                self.assertEqual(results, [False] * 60)             # every attempt still tries and still fails
                self.assertEqual(counts(seen), (1, 0))               # 60 attempts inside ten seconds: one line
                self.svc._unread_log_at -= 11.0                      # ten seconds on, the condition still holding
                self.svc._hangup_path(snap["path"], snap)
                self.assertEqual(counts(seen), (1, 1))               # the repeat is INFO, not a second ERROR
                self.svc._hangup_path(snap["path"], snap)
                self.assertEqual(counts(seen), (1, 1))               # and is rate limited too
        with mock.patch.object(self.backend, "get_calls", return_value=[]):
            self.assertTrue(self.svc._hangup_path(snap["path"], snap))      # a good read: the call is gone
        with mock.patch.object(self.backend, "get_calls", side_effect=CallsUnavailable("down")):
            with self.assertLogs("sparephone", logging.INFO) as seen:
                self.svc._hangup_path(snap["path"], snap)                  # a new outage logs the ERROR at once
        self.assertEqual(counts(seen), (1, 0))

    def test_a_call_up_with_the_number_of_the_one_being_ended_when_the_list_went_unreadable_is_named_so(self):
        """The Mac's audio-died path requests a hang-up; the list is unreadable, so nothing is recorded as lost.
        On reconnect the same number is up: the line says so, and the action (leave it alone) is unchanged."""
        self.boot()
        snap = {"path": "/bumble/c1", "call_id": "x", "number": OWNER}
        with mock.patch.object(self.backend, "get_calls", side_effect=CallsUnavailable("down")):
            self.assertFalse(self.svc._hangup_path(snap["path"], snap))
        self.assertIsNone(self.svc.lost_owned)
        self.assertIsNone(self.svc.owned)

        def classify(number):
            self.svc.foreign_seen.clear()
            with self.assertLogs("sparephone", logging.WARNING) as seen:
                self.svc._classify_foreign({"/bumble/c2": {"state": "active", "number": number}})
            return " ".join(r.getMessage() for r in seen.records)

        text = classify(OWNER)
        self.assertIn("was ending when the link dropped", text)
        self.assertNotIn("did not place or answer", text)
        self.assertNotIn(OWNER.lstrip("+"), text)                    # the number never reaches the log
        self.assertIn("did not place or answer", classify(STRANGER))  # another number: the old wording
        self.svc._ending_unread = (OWNER, time.monotonic() - 31)
        self.assertIn("did not place or answer", classify(OWNER))     # long after the outage: the old wording


class HandsetCallTests(ServiceCase):
    def test_a_call_the_handset_places_is_foreign_and_never_touched(self):
        self.boot()
        since = self.svc.events.latest_seq()
        self.on_loop(lambda: self.phone.start_outgoing_on_handset(STRANGER))
        ev = self.svc.events.wait(["call.foreign"], since=since, timeout=8)
        self.assertIsNotNone(ev)
        self.holds(lambda: self.acting() == [], 2.5, "no acting command for a person's call")
        self.assertEqual(self.svc.op_hangup()["status"], S.NO_CALL)
        self.assertEqual(self.svc.op_answer()["status"], S.NO_CALL)
        self.assertEqual(self.acting(), [])
        with self.assertRaises(Exception) as cm:             # the backend itself refuses, with nothing sent
            self.backend.hangup(next(iter(self.svc_calls())))
        self.assertTrue(getattr(cm.exception, "before_push", False))
        with self.assertRaises(Exception) as cm:
            self.backend.hangup_all()
        self.assertTrue(getattr(cm.exception, "before_push", False))
        self.assertEqual(self.acting(), [])

    def test_the_phone_asking_for_audio_of_a_handset_call_gets_it_handed_back(self):
        """Risk 1: reject the audio link, then drop the Bluetooth link so the iPhone takes the sound back."""
        self.boot()
        self.on_loop(lambda: self.phone.start_outgoing_on_handset(STRANGER))
        self.until(lambda: self.svc_calls(), 5, "the handset call")
        self.on_loop(lambda: self.rig.phone_rig.esco_request())
        self.until(lambda: self.backend.link_status()["state"] in (M.LINK_LOST, M.HOLD_OFF), 8, "the link drop")
        self.until(lambda: self.backend.link_status()["hf_drops_for_foreign_audio"] == 1, 8, "the counted drop")
        self.assertEqual(self.rig.phone_rig.ctrl_mac.accept_log, [])
        self.assertTrue(self.rig.phone_rig.ctrl_mac.reject_log)
        self.assertFalse(self.backend.link_status()["telephony"])
        with self.assertRaises(CallsUnavailable):
            self.backend.get_calls()

    def test_a_handset_911_opens_the_emergency_window_and_nothing_is_declined_afterwards(self):
        self.boot()
        since = self.svc.events.latest_seq()
        self.on_loop(lambda: self.phone.start_outgoing_on_handset("911"))
        self.assertIsNotNone(self.svc.events.wait(["emergency.window"], since=since, timeout=8))
        self.assertTrue(self.svc.in_emergency_window())
        self.assertIsNotNone(self.svc.op_status()["emergency_window_until"])
        self.holds(lambda: self.acting() == [], 1.5, "no command for the emergency call")
        self.on_loop(lambda: self.phone.remote_hangup())
        self.until(lambda: not self.svc_calls(), 5, "the emergency call gone")
        self.ring(STRANGER)                                  # a callback from an ordinary number
        self.wait_state("incoming", "the callback")
        self.holds(lambda: self.acting() == [], 3.0, "the callback left ringing (the window holds)")
        self.assertEqual(self.svc.op_answer()["rule"], "emergency_window")


class AudioGraceTests(ServiceCase):
    def test_an_answered_call_with_its_audio_link_survives_the_attach_grace(self):
        self.boot()
        self.svc.attach_grace = 1.5
        self.answered_with_audio(OWNER)
        self.holds(lambda: self.count("AT+CHUP") == 0 and self.svc.owned is not None and self.svc.audio_attached,
                   3.5, "the call kept past the 1.5 s grace")

    def test_an_answered_call_whose_audio_link_never_comes_is_hung_up_after_the_grace(self):
        self.boot()
        self.svc.attach_grace = 1.0
        since = self.svc.events.latest_seq()
        self.ring(OWNER)
        self.wait_state("incoming", "the incoming call")
        self.assertEqual(self.svc.op_answer()["status"], S.OK)
        self.assertIsNotNone(self.svc.events.wait(["call.audio_failed"], since=since, timeout=12))
        self.until(lambda: self.count("AT+CHUP") >= 1, 8, "the fail-closed hang-up")
        self.until(lambda: not self.phone.calls, 5, "the call gone at the phone")


class LinkLossTests(ServiceCase):
    def test_a_link_loss_keeps_ownership_as_unknown_and_sends_nothing_new(self):
        self.boot()
        self.answered_with_audio(OWNER)
        phones_before = len(self.rig.phone_rig.iphones)
        self.on_loop(lambda: self.rig.phone_rig.drop_link())
        self.until(lambda: not self.svc.calls_ok, 8, "the call list unavailable")
        self.assertIsNotNone(self.svc.owned)                 # unknown, not gone
        self.assertEqual(self.svc.op_status()["calls_reachable"], False)
        self.assertFalse(self.backend.link_status()["telephony"])
        with self.assertRaises(CallsUnavailable):
            self.backend.get_calls()
        self.until(lambda: self.backend.link_status()["state"] == M.READY and len(self.rig.phone_rig.iphones) > phones_before,
                   25, "the reconnect")
        self.assertEqual(self.acting(), [])                  # the new link was told nothing to act on
        self.until(lambda: self.svc.owned is None, 8, "the vanished call disowned")
        self.assertEqual(self.backend.link_status()["reconnects"], 1)

    def _survives_the_drop(self):
        """The same call stays up on the handset across the link drop: the next FakeIphone is built from it."""
        phone_rig = self.rig.phone_rig
        phone_rig.initial_calls = list(self.phone.calls)
        before = len(phone_rig.iphones)
        self.on_loop(lambda: phone_rig.drop_link())
        self.until(lambda: self.backend.link_status()["state"] == M.READY and len(phone_rig.iphones) > before,
                   25, "the reconnect")
        self.until(lambda: self.svc.calls_ok and self.backend.link_status()["telephony"], 8, "the call list back")

    def test_an_agent_answered_call_that_survives_a_drop_is_ended_exactly_once(self):
        self.boot()
        self.answered_with_audio(OWNER)
        self._survives_the_drop()
        self.until(lambda: self.count("AT+CHUP") == 1, 10, "the one AT+CHUP on the new link")
        self.until(lambda: not self.phone.calls, 5, "the call gone at the phone")
        self.until(lambda: self.backend.link_status()["orphaned_call"] is False, 8, "orphaned_call cleared")
        self.holds(lambda: self.count("AT+CHUP") == 1, 1.5, "still exactly one AT+CHUP")

    def test_an_agent_dialed_call_that_survives_a_drop_is_ended_exactly_once(self):
        self.boot()
        self.assertEqual(self.svc.op_dial(to="owner", call_id="d1")["status"], S.OK)
        self.until(lambda: self.phone.dialed == [OWNER + ";"], 5, "ATD at the phone")
        self.on_loop(lambda: self.phone.remote_answers())
        self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "the call active")
        self._survives_the_drop()
        self.until(lambda: self.count("AT+CHUP") == 1, 10, "the one AT+CHUP on the new link")
        self.until(lambda: not self.phone.calls, 5, "the call gone at the phone")
        self.holds(lambda: self.count("AT+CHUP") == 1, 1.5, "still exactly one AT+CHUP")


class UsbFaultWithACallTests(ServiceCase):
    def test_the_call_is_hung_up_first_reported_and_a_hangup_request_is_refused_at_once(self):
        self.boot()
        self.answered_with_audio(OWNER)
        path = next(iter(self.svc_calls()))
        self.on_loop(lambda: self.phone.mute("AT+CHUP"))
        logging.getLogger("bumble.transport.usb").error("transfer not completed (status 4)")
        self.until(lambda: self.backend.link_status()["state"] == M.FATAL, 10, "FATAL")
        # The report is made on the loop thread a moment after the state flips, so it is waited for, not raced.
        self.until(lambda: self.backend.link_status()["orphaned_call"] is True, 5, "orphaned_call")
        link = self.backend.link_status()
        self.assertEqual(link["orphaned_reason"], "a call may still be up on the phone; hang up by hand")
        started = time.monotonic()
        with self.assertRaises(Exception) as seen:
            self.backend.hangup(path)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(type(seen.exception).__name__, "BackendNotReady")
        self.assertIn("hang up by hand", str(seen.exception))
        self.assertGreaterEqual(self.count("AT+CHUP"), 1)

    def test_a_fault_with_no_call_reports_nothing_and_writes_no_chup(self):
        self.boot()
        logging.getLogger("bumble.transport.usb").error("transfer not completed (status 4)")
        self.until(lambda: self.backend.link_status()["state"] == M.FATAL, 10, "FATAL")
        link = self.backend.link_status()
        self.assertEqual((link["orphaned_call"], link["orphaned_reason"]), (False, ""))
        self.assertEqual(self.count("AT+CHUP"), 0)


class OutgoingTests(ServiceCase):
    def test_an_outgoing_call_to_the_owner_with_tones_and_a_hangup(self):
        self.boot()
        res = self.svc.op_dial(to="owner", call_id="d1")
        self.assertEqual(res["status"], S.OK, res)
        self.until(lambda: self.phone.dialed == [OWNER + ";"], 5, "ATD at the phone")
        self.on_loop(lambda: self.phone.remote_answers())
        self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "the call active")
        self.on_loop(lambda: self.rig.phone_rig.esco_request())
        self.until(lambda: self.svc.audio_attached, 8, "the audio link attached")
        self.assertEqual(self.svc.op_send_dtmf("123")["status"], S.OK)
        self.assertEqual(self.phone.dtmf, ["1", "2", "3"])
        self.assertEqual(self.svc.op_hangup()["status"], S.OK)
        self.until(lambda: self.count("AT+CHUP") == 1 and not self.phone.calls, 5, "the hang-up")

    def test_each_acting_op_logs_one_line_when_received_and_one_when_it_returns_and_never_a_number(self):
        self.boot()
        with self.assertLogs("sparephone", logging.INFO) as seen:
            res = self.svc.dispatch({"op": "dial", "args": {"to": "owner", "call_id": "d1"}})
            self.assertEqual(res["status"], S.OK, res)
            self.until(lambda: self.phone.dialed == [OWNER + ";"], 5, "ATD at the phone")
            self.on_loop(lambda: self.phone.remote_answers())
            self.until(lambda: any(c["state"] == "active" for c in self.svc_calls().values()), 5, "the call active")
            self.assertEqual(self.svc.dispatch({"op": "send_dtmf", "args": {"digits": "123"}})["status"], S.OK)
            self.assertEqual(self.svc.dispatch({"op": "hangup", "args": {}})["status"], S.OK)
            self.svc.dispatch({"op": "status"})
        lines = [r.getMessage() for r in seen.records if r.name == "sparephone" and r.getMessage().startswith("op ")]
        self.assertEqual(lines, ["op dial received call_id=d1", "op dial returned status=ok call_id=d1",
                                 "op send_dtmf received", "op send_dtmf returned status=ok call_id=d1",
                                 "op hangup received", "op hangup returned status=ok call_id=d1"], lines)
        joined = " ".join(r.getMessage() for r in seen.records)
        self.assertNotIn("5550100", joined)
        self.assertNotIn("123", joined)

    def test_a_client_chosen_call_id_that_could_be_a_number_is_logged_as_the_fixed_word_client(self):
        self.boot()
        for value, shown in (("12025550143", "client"), ("x12025550143", "client"), ("d1", "d1"), ("in-7", "in-7"),
                             ("in-12025550143", "client"), ("a-1202555", "client"), ("a-120255", "client"),
                             ("a-1202", "a-1202"), ("s12a", "s12a"), ("tel-202-555-0143", "client"),
                             ("n_206_555_0101", "client"), ("x1-206-555-0101", "client")):
            with self.subTest(value=value):
                self.assertEqual(self.svc._op_call_id(value), shown)
        with self.assertLogs("sparephone", logging.INFO) as seen:
            self.svc.dispatch({"op": "dial", "args": {"to": "owner", "call_id": "12025550143"}})
            self.until(lambda: self.phone.dialed == [OWNER + ";"], 5, "ATD at the phone")
        text = " ".join(r.getMessage() for r in seen.records)
        self.assertIn("op dial received call_id=client", text)
        self.assertNotIn("12025550143", text)

    def test_a_number_that_is_not_allowed_or_is_an_emergency_number_builds_no_command(self):
        self.boot()
        for to, rule in (("+12065550177", "not_allowlisted"), ("911", None), ("112", None)):
            with self.subTest(to=to):
                # The id must be a legal idempotency key (no "+"), or the refusal would be about the id
                # and this test would stop checking the number.
                res = self.svc.op_dial(to=to, call_id="x" + to.lstrip("+"))
                self.assertEqual(res["status"], S.BLOCKED_BY_POLICY, res)
        self.assertEqual(self.phone.dialed, [])
        self.assertEqual(self.acting(), [])
        from sparephone.macbt import at as atmod
        for number in ("911", "+911", "112", "0000112"):
            with self.subTest(direct=number), self.assertRaises(atmod.DialRefused):
                self.backend.dial(number)
        self.assertEqual(self.phone.dialed, [])


class StopTests(ServiceCase):
    def test_close_is_clean_idempotent_and_leaves_the_replug_latch_closed_clean(self):
        self.boot()
        self.svc.shutdown()
        self.backend.close()
        self.backend.close()
        mgr = self.backend._mgr
        self.assertEqual(mgr.state, M.STOPPED)
        self.assertEqual((self.rig.steps.opens, self.rig.steps.closes), (1, 1))
        self.assertEqual(json.loads((self.dir / "state" / runtime.LATCH_FILE).read_text())["state"], "closed_clean")
        self.assertFalse(self.backend._macloop.thread.is_alive())
        self.assertEqual(self.rig.exits, [])

    def test_a_usb_fault_stops_everything_for_good_with_one_close(self):
        self.boot()
        handle = self.backend.audio_prepare()
        self.assertTrue(self.backend.audio_alive(handle))
        self.backend._usb_fault("injected for the test")
        self.until(lambda: self.backend.link_status()["state"] == M.FATAL, 5, "FATAL")
        link = self.backend.link_status()
        self.assertTrue(link["stopped_for_good"])
        self.assertTrue(link["action"])
        self.assertFalse(link["telephony"])
        with self.assertRaises(CallsUnavailable):
            self.backend.get_calls()
        self.assertEqual(self.svc.op_dial(to="owner", call_id="f1")["status"], S.UNAVAILABLE)
        self.assertFalse(self.backend.audio_alive(handle))
        rep = self.backend.routing_check()
        self.assertFalse(rep["rule_loaded"])
        self.assertFalse(rep["ok"])
        self.assertIn("stopped for good", " ".join(rep["problems"]))
        self.until(lambda: self.rig.steps.closes == 1, 10, "the one transport close")
        time.sleep(0.5)
        self.assertEqual((self.rig.steps.opens, self.rig.steps.closes), (1, 1))
        self.assertEqual(json.loads((self.dir / "state" / runtime.LATCH_FILE).read_text())["state"], "stopped")
        for name, args in {"dial": (OWNER,), "answer": ("/bumble/c1",), "hangup": ("/bumble/c1",),
                           "hangup_all": (), "send_tone": ("1",), "audio_prepare": ()}.items():
            with self.subTest(name), self.assertRaises(Exception) as cm:
                getattr(self.backend, name)(*args)
            self.assertTrue(getattr(cm.exception, "before_push", False))
            self.assertIn("stopped for good", getattr(cm.exception, "refusal_reason", ""))
        self.assertEqual(self.acting(), [])

    def test_a_fault_the_manager_finds_itself_still_kills_the_audio_handle(self):
        """Not through the backend's own fault hook: the manager goes FATAL (a log watcher, the transport)."""
        self.boot()
        handle = self.backend.audio_prepare()
        self.assertTrue(self.backend.audio_alive(handle))
        self.backend._mgr.fail_usb("found by the manager")
        self.until(lambda: self.backend.link_status()["state"] == M.FATAL, 5, "FATAL")
        self.assertFalse(self.backend.audio_alive(handle))
        self.assertFalse(self.backend.audio_attach(handle, {}))


class BootFailureTests(ServiceCase):
    """A failure before the manager exists is FATAL with fixed text; the adapter was never opened."""

    def failing_boot(self, error):
        state = self.dir / "state"
        state.mkdir(mode=0o700, exist_ok=True)
        rig = RigSpec(state)

        async def broken():
            raise error

        rig.make_steps = broken
        self.rig = rig
        self.backend = BumbleBackend(_test_rig=rig)
        self.addCleanup(self.backend.close)
        self.until(lambda: self.backend.link_status()["state"] == M.FATAL, 8, "FATAL")
        return self.backend.link_status()

    def test_a_setup_error_reports_its_fixed_text_and_nothing_is_acted_on(self):
        link = self.failing_boot(runtime.RuntimeSetupError("the key store must hold exactly one bonded phone"))
        self.assertEqual(link["stop_reason"], "the key store must hold exactly one bonded phone")
        self.assertTrue(link["stopped_for_good"])
        self.assertFalse(link["telephony"])
        with self.assertRaises(CallsUnavailable):
            self.backend.get_calls()
        self.assertFalse(self.backend.routing_check()["rule_loaded"])

    def test_any_other_error_reports_only_its_class_never_its_message(self):
        link = self.failing_boot(ValueError("+12065550123 leaked"))
        self.assertEqual(link["stop_reason"], "startup failed (ValueError)")
        self.assertNotIn("555", json.dumps(link))


class EarlyUsbFaultTests(ServiceCase):
    def test_an_early_usb_fault_logs_one_boot_fatal_line_with_its_reason(self):
        reason = "USB-class error (driver log: usb_submit)"
        state = self.dir / "state"
        state.mkdir(mode=0o700, exist_ok=True)
        rig = RigSpec(state)
        holder = {}

        async def faulting():
            steps = await RigSpec.make_steps(rig)
            while "backend" not in holder:
                await asyncio.sleep(0.01)
            holder["backend"]._usb_fault(reason)          # before the manager exists: the early path
            return steps

        rig.make_steps = faulting
        self.rig = rig
        with self.assertLogs("sparephone", logging.ERROR) as seen:
            backend = BumbleBackend(_test_rig=rig)
            holder["backend"] = backend
            self.addCleanup(backend.close)
            self.until(lambda: backend.link_status()["state"] == M.FATAL, 8, "FATAL")
            time.sleep(0.3)
        lines = [r.getMessage() for r in seen.records if "could not start" in r.getMessage()]
        self.assertEqual(lines, [f"the Bluetooth backend could not start (usb): {reason}"], lines)
        self.assertEqual(backend.link_status()["stop_reason"], reason)


class RigRefusalTests(unittest.TestCase):
    def test_arming_is_refused_under_the_test_runner_whatever_the_environment_says(self):
        """The phrase goes in an explicit dict (never the environment); runtime.arm refuses because USB is blocked."""
        self.assertTrue(runtime.TEST_ONLY and runtime.USB_BLOCKED)
        before = {t.name for t in threading.enumerate()}
        backend = BumbleBackend(arm_usb=True, environ={runtime.ARM_ENV: runtime.ARM_PHRASE})
        self.assertEqual(backend.link_status()["state"], "NO_TRANSPORT")
        self.assertIn("blocked for tests", backend._state()[1])
        self.assertEqual({t.name for t in threading.enumerate()} - before, set())
        backend.close()

    def test_the_runner_never_has_the_arming_variable(self):
        self.assertNotIn(runtime.ARM_ENV, os.environ)


if __name__ == "__main__":
    unittest.main()
