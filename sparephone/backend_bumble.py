"""macOS backend: calls in and out through Bumble and the USB adapter (phase 1), texts through the phone's message service
(phase 3). No audio beyond silence.

This module imports no Bumble, no USB library and no probe at module level, so `import sparephone.service` and
this module both import on Linux under Python 3.14 with none of them installed. Everything that needs them lives
in sparephone/macbt/ and is imported inside `_build`, on the loop thread, and only when armed (or under a test
rig).

States of the backend itself (spec 3.1 and 2.3):

* NO_TRANSPORT: not armed. No thread, no loop, nothing is opened. Every call operation is refused readably.
* armed: `runtime.arm()` found all three of `arm_usb=True`, the arming variable, and no test block. Then a
  `MacLoop` thread builds the `LinkManager` and runs it; the manager opens the USB adapter (exactly once per
  process) and owns the lifecycle. A USB-class fault is terminal until the adapter is replugged.
* A failure before the manager exists (wrong interpreter, state directory, import) is reported as FATAL with a
  fixed reason; the adapter was never opened.

The synchronous service talks to the loop only through `MacLoop.submit`; reads (`get_calls`, `link_status`,
`routing_check`) never wait for the loop.
"""
import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path

from . import envcompat
from .macbt import calls as callsmod
from .macbt import loop as macloop
from .macbt import runtime

log = logging.getLogger("sparephone")

PCM_BYTES_PER_S = 32000          # 16 kHz mono s16le: the greeting and the voicemail tone
PLAY_CHUNK_BYTES = 640           # 20 ms per feed into the bridge, as the voice agent's socket delivers it
PLAY_LEAD_S = 0.2                # fed this far ahead of real time: enough to ride a late wake, never a backlog

# State names, as lifecycle.py spells them. Duplicated here so the unarmed path imports nothing but the pure
# modules; tests/unit/test_backend_bumble.py pins them against lifecycle.
NO_TRANSPORT, PREFLIGHT, READY, FATAL = "NO_TRANSPORT", "PREFLIGHT", "READY", "FATAL"
CONNECTING, SECURING, HF_CHANNEL, SLC = "CONNECTING", "SECURING", "HF_CHANNEL", "SLC"
# States in which page scan must be off (it is on only in CONNECTING). The manager switches scan on BEFORE it
# records CONNECTING, so the states around that moment (POWERED, LINK_LOST, HOLD_OFF) are not checked: a scan
# violation is reported only where a stray page scan would let another device in.
SCAN_MUST_BE_OFF = (SECURING, HF_CHANNEL, SLC, READY)
NOT_RUNNING_STATES = (NO_TRANSPORT, FATAL, "STOPPED", "ADAPTER_ABSENT")

# What each operation may take. Each plus the submit grace of 1.5 s stays under the service's own budgets
# (dial 12 s, answer and hangup 8 s). Not measured on hardware.
# Ceiling (spec Deferred 6): the job these wrap can run longer on a slow phone. Behind an in-flight refresher read
# (up to 2 s, 1 s wait, 2 s retry) comes the job's own call list read (the same 5 s) and then the acting command
# (3 s, 4 s for ATD): about 13 s for answer, hangup and tone and 14 s for dial, against windows of 6.5 s and 9.5 s
# (timeout plus the 1.5 s submit grace). A submit that expires while its job is PENDING is a refusal, nothing sent. One
# that expires while SENT is a TimeoutError (the command may have left); the loop counts it as a suspect only when
# its own heartbeat is stale (loop.py loop_may_be_stuck), so a slow phone is never reported as a stuck loop. A
# phone whose call list read times out twice still trips the guard, and more than 3 trips in an hour is FATAL. These numbers still cannot be raised, because the service's budgets are 8 s and 12 s.
DIAL_TIMEOUT, ANSWER_TIMEOUT, HANGUP_TIMEOUT, TONE_TIMEOUT = 8.0, 5.0, 5.0, 5.0
GIVE_UP_TIMEOUT = 2.0            # answer_given_up: a local change on the loop thread, nothing is sent
LIST_TIMEOUT, BODY_TIMEOUT = 10.0, 5.0       # texts: a listing and one message body (design 4.5); a push gets the service's own

ENV_HIDDEN_HOLD = "SPAREPHONE_BUMBLE_HIDDEN_HOLD"    # seconds; only ever lowers the 3600 default (D3)
ENV_INBAND = "SPAREPHONE_BUMBLE_INBAND"                 # "1" switches on the D2 in-band fallback
ENV_FAULT = "SPAREPHONE_BUMBLE_FAULT_INJECTION"         # "1" arms the one-shot USB fault trigger (hardware session only)
ENV_PACER = "SPAREPHONE_MAC_PACER"                      # which call-audio pacer (macbt/pacer.py); default "python"

NO_TRANSPORT_ACTION = ("start the service from the probe's interpreter with the arming variable set "
                       "(see the Mac section of docs/SERVICE.md), after replugging the adapter")
BOOT_FAILED_ACTION = "fix the cause named above, then start the service by hand (the adapter was never opened)"


class AudioNotBuilt(RuntimeError):
    """The agent has no voice in phase 1 (silence only)."""
    before_push = True

    def __init__(self, what="the spoken greeting is not built on the Mac route"):
        super().__init__(what)


def _unavailable(text):
    """sparephone.service.CallsUnavailable, imported lazily as backend_dbus does."""
    from sparephone.service import CallsUnavailable
    return CallsUnavailable(text)


class BumbleBackend:
    name = "bumble"
    # The iPhone opens the call audio link about 5 s after an incoming answer on this route
    # (4.8 s on call inbound-20261202-210104; 2026-12-04 08:20 missed a 5 s grace by 20 ms),
    # and a dialed call has taken up to 13.6 s. The service reads this instead of its 5 s default.
    attach_grace = 15.0              # never above macbt.sco.NO_STREAMS_SECONDS (a test checks it)

    def __init__(self, arm_usb=False, *, state_dir=None, environ=None, _test_rig=None):
        """Returns at once. `arm_usb=True` is necessary but not sufficient (runtime.arm). `_test_rig` is
        accepted only inside tests/mac/run.py (runtime.TEST_ONLY); it never goes through arm().

        _test_rig, a duck: `state_dir` (a temp dir), `make_steps()` (sync or async, called on the loop thread,
        returns the LinkManager's steps), and optional `secure`, `channel_options`, `exit_fn`, `hidden_hold`,
        `inband`, `gates`."""
        self._lock = threading.RLock()
        self._environ = os.environ if environ is None else environ
        self._state_dir_arg = state_dir
        self._rig = _test_rig
        self._boot_state, self._boot_reason, self._boot_class = NO_TRANSPORT, "", ""
        self._boot_since = time.monotonic()
        self._boot_action = NO_TRANSPORT_ACTION
        self._macloop = self._mgr = self._session = self._sco = self._texts = None
        self._injector = None
        self._cp_raw = self._latch = None
        self._run_future = None
        self._closed = False
        self._early_fault = None
        self._attended_only = True
        self._hold_s, self._inband = callsmod.HIDDEN_HOLD_SECONDS, False       # what the gate and handler really use
        self.exits = []                 # exit codes the watchdogs asked for, when a rig replaced os._exit
        if _test_rig is not None:
            if not runtime.TEST_ONLY:
                raise runtime.RuntimeSetupError("a test rig is only accepted by tests/mac/run.py")
            self._boot_state = PREFLIGHT
            self._start()
            return
        armed, reason = runtime.arm(arm_usb, self._environ)
        if not armed:
            self._boot_reason = reason
            return
        self._boot_state = PREFLIGHT
        self._start()

    # ----- boot -----

    def _set_boot(self, state, reason="", stop_class="", action="", log_it=True):
        if state == FATAL and log_it:
            log.error("the Bluetooth backend could not start (%s): %s", stop_class, reason)  # fixed text only
        with self._lock:
            self._boot_state, self._boot_reason, self._boot_class = state, reason, stop_class
            self._boot_action = action
            self._boot_since = time.monotonic()

    def _start(self):
        exit_fn = self._exit_fn()
        try:
            self._macloop = macloop.MacLoop(self._checkpoint, exit_fn=exit_fn, latch=self._latch_stop,
                                            on_usb_fault=self._usb_fault)
        except Exception as error:
            self._set_boot(FATAL, f"the Bluetooth loop did not start ({type(error).__name__})", "config",
                           BOOT_FAILED_ACTION)
            return
        if not self._macloop.call_soon(lambda: asyncio.ensure_future(self._build(exit_fn))):
            self._set_boot(FATAL, "the Bluetooth loop is not running", "config", BOOT_FAILED_ACTION)

    def _exit_fn(self):
        if self._rig is None:
            return os._exit
        rig_exit = getattr(self._rig, "exit_fn", None)
        return rig_exit if rig_exit is not None else self.exits.append

    async def _build(self, exit_fn):
        """On the loop thread: everything Bumble binds to the running loop is built here."""
        try:
            if self._rig is not None:
                steps, secure, options, state_dir = await self._rig_parts()
                hold, inband = getattr(self._rig, "hidden_hold", None), bool(getattr(self._rig, "inband", False))
                gates = getattr(self._rig, "gates", None)
            else:
                steps, secure, options, state_dir = self._armed_parts()
                runtime.add_session_log(state_dir)
                hold, inband = self._env_hold(), envcompat.get("BUMBLE_INBAND", self._environ) == "1"
                gates = self._read_gates(state_dir)
            from .macbt import lifecycle, sco, session
            from .macbt import texts as textsmod
            self._cp_raw = runtime.probe_util().Checkpoint(state_dir / runtime.CHECKPOINT_FILE)
            self._latch = runtime.Latch(state_dir / runtime.LATCH_FILE)
            gate = callsmod.HiddenCallerGate() if hold is None else callsmod.HiddenCallerGate(hold=hold)
            handler = sco.ScoHandler(inband=inband, pacer_name=envcompat.get("MAC_PACER", self._environ) or "python")
            self._note_safety_settings(gate.hold, inband)
            bt = session.BtSession(sco_handler=handler, secure=secure, channel_options=options)
            texts = textsmod.Texts(lambda: bt.link)
            if steps is None:                                  # armed: the real steps, with the real HF record
                from .macbt import hf
                steps = lifecycle.BumbleSteps(state_dir, hf_config_factory=hf.service_hf_configuration)
            mgr = lifecycle.LinkManager(steps, bt, checkpoint=self._cp_raw, latch=self._latch, gate=gate,
                                        exit_fn=exit_fn, arm_heartbeat=self._macloop.arm_heartbeat)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            reason = str(error) if type(error).__name__ == "RuntimeSetupError" else \
                f"startup failed ({type(error).__name__})"
            self._set_boot(FATAL, reason, "config", BOOT_FAILED_ACTION)
            return
        with self._lock:
            if self._closed:
                return
            fault = self._early_fault
            self._attended_only = not (isinstance(gates, dict) and gates.get("G1") is True
                                       and gates.get("G2") is True)
            if fault is None:
                self._mgr, self._session, self._sco = mgr, bt, handler
                self._texts = texts
        if fault is not None:
            self._set_boot(FATAL, fault, "usb", NO_TRANSPORT_ACTION)
            return
        self._arm_fault_injection(handler)
        self._run_future = asyncio.ensure_future(mgr.run())
        self._run_future.add_done_callback(self._run_done)

    def _arm_fault_injection(self, handler):
        """Only when the service was started with the arming variable (bin/mac-phone start --allow-fault-injection):
        a one-shot socket that takes the service's own USB fault path while an owned call has audio (faultinject.py)."""
        if self._environ.get(ENV_FAULT) != "1":
            return
        from . import paths
        from .macbt import faultinject
        try:
            injector = faultinject.FaultInjector(
                paths.runtime_dir() / "fault-inject.sock", handler.injection_refusal,
                lambda: self._usb_fault("a USB fault injected for the hardware session"))
            injector.start()
        except Exception as error:
            log.warning("USB fault injection could not be armed (%s)", type(error).__name__)
            return
        self._injector = injector

    def _note_safety_settings(self, hold, inband):
        """A lowered D3 hold or the D2 in-band fallback is on purpose, but it must never be silent: log it, write a
        checkpoint line, and (link_status) report the live values."""
        self._hold_s, self._inband = hold, bool(inband)
        changed = []
        if hold != callsmod.HIDDEN_HOLD_SECONDS:
            changed.append((f"hidden_hold_s={hold:g}", f"the hidden-caller hold is {hold:g} s (default "
                            f"{callsmod.HIDDEN_HOLD_SECONDS:g}); a withheld caller is declined sooner after a reconnect"))
        if inband:
            changed.append(("inband=on", "the in-band audio fallback is on (the audio link is accepted before the answer)"))
        for checkpoint, warning in changed:
            log.warning("safety setting changed: %s", warning)
            try:
                self._cp_raw(f"safety setting changed: {checkpoint}")
            except Exception:
                pass

    async def _rig_parts(self):
        rig = self._rig
        steps = rig.make_steps()
        if asyncio.iscoroutine(steps):
            steps = await steps
        return (steps, getattr(rig, "secure", None), dict(getattr(rig, "channel_options", None) or {}),
                Path(rig.state_dir))

    def _armed_parts(self):
        """Armed: the interpreter check, masking, then the state directory. Before any Bumble import."""
        runtime.require_probe_interpreter()
        runtime.setup_masking()
        state_dir = runtime.probe_util().ensure_state_dir(self._state_dir_arg)
        return None, None, {}, state_dir

    def _env_hold(self):
        """D3's hold, 3600 s unless the operator lowers it (the supervised session sets 0 on purpose). A value
        that is not a plain number, or is above the default, leaves the default."""
        raw = envcompat.get("BUMBLE_HIDDEN_HOLD", self._environ, presence=True)
        if raw is None:
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if 0 <= value <= callsmod.HIDDEN_HOLD_SECONDS else None

    @staticmethod
    def _read_gates(state_dir):
        """hardware-gates.json, written by hand after the supervised session: {"G1": true, "G2": true}.
        Missing, unreadable or anything else leaves attended_only true. Read once, at start."""
        try:
            return json.loads((Path(state_dir) / runtime.GATES_FILE).read_text())
        except (OSError, ValueError):
            return None

    def _run_done(self, future):
        if future.cancelled() or self._closed:
            return
        error = future.exception()
        mgr = self._mgr
        if error is not None and mgr is not None:
            log.error("the link manager stopped unexpectedly (%s)", type(error).__name__)
            mgr.fail_usb("the link manager stopped unexpectedly")

    # ----- proxies handed to the loop before the manager exists -----

    def _checkpoint(self, text):
        mgr = self._mgr
        try:
            if mgr is not None:
                mgr.checkpoint(text)
            elif self._cp_raw is not None:
                self._cp_raw(text)
        except Exception:
            pass

    def _latch_stop(self, reason):
        latch = self._latch
        if latch is not None:
            latch.stop(reason)

    def _usb_fault(self, reason):
        """MacLoop's fault callback and the one path to FATAL from outside the manager."""
        sco = self._sco
        if sco is not None:
            sco.note_usb_fault()
        mgr = self._mgr
        if mgr is not None:
            mgr.fail_usb(reason)
        else:
            self._early_fault = reason
            # No log line here: _build reads _early_fault and writes the one boot FATAL line, after service.log exists.
            self._set_boot(FATAL, reason, "usb", NO_TRANSPORT_ACTION, log_it=False)

    # ----- state -----

    def _state(self):
        """(state, reason, class, action, since_s) with the manager's view when it exists."""
        mgr = self._mgr
        if mgr is None:
            with self._lock:
                return (self._boot_state, self._boot_reason, self._boot_class, self._boot_action,
                        round(time.monotonic() - self._boot_since, 1))
        status = mgr.status()
        return status["state"], status["stop_reason"], status["stop_class"], status["action"], status["since_s"]

    def _refusal(self):
        state, reason, _cls, _action, _since = self._state()
        if state == FATAL:
            text = f"the phone link is stopped for good: {reason}"
            session = self._session
            if session is not None and session.status_extras()["orphaned_reason"]:
                text += f"; {session.status_extras()['orphaned_reason']}"
            return text
        if state == NO_TRANSPORT:
            return f"there is no phone link: {reason or 'the Mac Bluetooth backend is not armed'}"
        return f"the phone link is not ready ({state})"

    def _need_ready(self):
        mgr = self._mgr
        if mgr is None or self._macloop is None or mgr.state != READY:
            raise macloop.BackendNotReady(self._refusal())

    def _note_fatal(self):
        mgr, sco = self._mgr, self._sco
        if mgr is not None and sco is not None and mgr.state == FATAL:
            sco.note_usb_fault()

    # ----- link and routing -----

    def link_status(self):
        self._note_fatal()
        mgr, session = self._mgr, self._session
        if mgr is not None:
            out = mgr.status()
            extras = session.status_extras()
            orphaned, orphaned_reason = bool(extras["orphaned_call"]), extras["orphaned_reason"]
            call_view, fatal_hangup = extras["call_view"], extras["fatal_hangup"]
        else:
            state, reason, cls, action, since = self._state()
            out = {"state": state, "telephony": False, "card": False, "stopped_for_good": state == FATAL,
                   "stop_reason": reason, "stop_class": cls, "action": action, "since_s": since, "reconnects": 0,
                   "guard_trips_hour": 0, "iso_errors": 0, "hf_drops_for_foreign_audio": 0, "codec": "cvsd"}
            orphaned, orphaned_reason, call_view, fatal_hangup = False, "", "none", None
        out.update(self._texts_status(out.get("state")))
        sco = self._sco
        out["audio"] = sco.status()["audio"] if sco is not None else {}
        out.update(backend=self.name, orphaned_call=orphaned,
                   orphaned_reason=orphaned_reason,
                   call_view=call_view, fatal_hangup=fatal_hangup, attended_only=self._attended_only, hidden_hold_s=self._hold_s, inband=self._inband)
        return out

    def _texts_status(self, state):
        """obex: texts are usable (READY and the texts guard has not switched them off); map_session: a message session
        is connected; plus the texts_* fields (design 4.7). Unarmed: nothing is usable."""
        texts = self._texts
        extras = texts.status() if texts is not None else {"texts_state": "closed", "texts_reason": "",
                                                           "texts_trips_hour": 0, "texts_mux_role": "", "texts_record": {},
                                                           "texts_last_push": None}
        ready = state == READY
        out = {k: v for k, v in extras.items() if k.startswith("texts_")}
        out.update(obex=bool(ready and extras.get("obex")), map_session=bool(ready and extras.get("map_session")))
        return out

    def pairing_status(self):
        mgr = self._mgr
        connectable = bool(mgr is not None and getattr(mgr, "_scan_on", False))     # as written by our own toggles
        return {"agent_active": False, "pairable": False, "discoverable": False, "connectable": connectable}

    @staticmethod
    def _pairing_refuses_everything(device):
        """The pairing factory is probe.pairing.refuse_everything's (a PairingPolicy whose peer can never match)."""
        owner = getattr(getattr(device, "pairing_config_factory", None), "__self__", None)
        return type(owner).__name__ == "PairingPolicy" and getattr(owner, "peer", None) == "nobody"

    def _rule_loaded(self, state, bad_feeders):
        """Spec 6.3: no snooper, DEBUG disabled, every root handler masking, every SCO sink ours, the pairing
        factory refusing everything. False while the device does not exist yet, and in the dead states."""
        device = getattr(self._mgr, "device", None)
        if state in NOT_RUNNING_STATES or device is None:
            return False
        if not runtime.no_snooper(self._environ) or getattr(getattr(device, "host", None), "snooper", None) is not None:
            return False
        return bool(runtime.masking_ok() and not bad_feeders and self._pairing_refuses_everything(device))

    def routing_check(self, call_active=False, handle=None, early=None):   # early: the Linux fast path's hook; unused here
        from sparephone.links import NO_STREAMS
        state, reason, _cls, _action, _since = self._state()
        sco, mgr = self._sco, self._mgr
        audio = sco.routing_report() if sco is not None else {
            "call_streams": 0, "bad_links": [], "bad_feeders": [], "no_streams": False, "peer_is_bond": True}
        scan_violation = bool(mgr is not None and state in SCAN_MUST_BE_OFF and getattr(mgr, "_scan_on", False))
        bad_links, bad_feeders = list(audio["bad_links"]), list(audio["bad_feeders"])
        if scan_violation:
            bad_links.append("page scan is on outside the connecting state")
        violation = bool(bad_links or bad_feeders)
        problems = []
        if state == FATAL:
            problems.append(f"stopped for good: {reason}")
        elif mgr is None:
            problems.append(reason or "the Mac Bluetooth backend is not running")
        if audio["no_streams"] and state == READY:
            problems.append(NO_STREAMS)
        rule_loaded = self._rule_loaded(state, bad_feeders)
        return {"ok": bool(rule_loaded and not violation and not problems), "violation": violation,
                "call_streams": audio["call_streams"], "unpinned": [], "unrecognized": [],
                "bad_links": bad_links, "bad_feeders": bad_feeders, "default_bad": False,
                "problems": problems, "checked_at": time.time(), "rule_loaded": rule_loaded,
                "scan_violation": scan_violation, "peer_is_bond": audio["peer_is_bond"],
                "discoverable": False, "pairable": False}

    # ----- calls -----

    def get_calls(self):
        mgr, session = self._mgr, self._session
        if mgr is None or session is None:
            raise _unavailable(self._refusal())
        if mgr.state != READY:
            raise _unavailable(f"the phone link is not ready ({mgr.state})")
        snap, ready, degraded = session.snapshot_state()
        clock = session.clock or time.monotonic
        problem = callsmod.snapshot_problem(snap, clock(), ready=ready, degraded=degraded)
        if problem:
            raise _unavailable(problem)
        if snap.epoch != mgr.epoch:
            raise _unavailable("the call list belongs to an earlier phone link")
        return snap.fresh_copy()

    def dial(self, number):
        self._need_ready()
        return self._macloop.submit(self._session.dial, number, timeout=DIAL_TIMEOUT, acts=True)

    def answer(self, path):
        self._need_ready()
        return self._macloop.submit(self._session.answer, path, timeout=ANSWER_TIMEOUT, acts=True)

    def answer_given_up(self, path):
        """The service released a call whose Answer the phone accepted (it was not active in time). The answer
        claim becomes release-only, as after an ATA timeout, so the audio_stop that follows drops the call's
        audio link instead of keeping it up silent. Sends nothing to the phone. Not run on hardware yet."""
        loop, session = self._macloop, self._session
        if loop is None or session is None:
            return                                         # nothing armed: there is no claim
        return loop.submit(session.answer_given_up, path, timeout=GIVE_UP_TIMEOUT)

    def hangup(self, path):
        self._need_ready()
        return self._macloop.submit(self._session.hangup, path, timeout=HANGUP_TIMEOUT, acts=True)

    def hangup_all(self):
        self._need_ready()
        return self._macloop.submit(self._session.hangup_all, timeout=HANGUP_TIMEOUT, acts=True)

    def send_tone(self, digit):
        self._need_ready()
        return self._macloop.submit(self._session.send_tone, digit, timeout=TONE_TIMEOUT, acts=True)

    # ----- call audio (sco.ScoHandler does the work; the bridge carries speech while permission holds) -----

    def audio_prepare(self):
        self._note_fatal()
        self._need_ready()
        return self._sco.audio_prepare()

    def audio_attach(self, handle, rep=None):
        self._note_fatal()
        sco = self._sco
        return False if sco is None else sco.audio_attach(handle, rep)

    def audio_started(self, handle):
        return bool(getattr(handle, "started", False))

    def audio_alive(self, handle):
        self._note_fatal()
        sco = self._sco
        return False if sco is None else sco.audio_alive(handle)

    def audio_keep_level(self, handle):
        pass

    def audio_flush(self, handle):
        sco = self._sco
        return 0.0 if sco is None else sco.audio_flush(handle)

    def audio_stop(self, handle):
        for tap in list(getattr(handle, "taps", ())):      # a voicemail recorder stops at once (it reads b"")
            tap.end()
        if getattr(handle, "taps", None):
            handle.taps.clear()
        sco = self._sco
        if sco is None:
            handle.stopped = True
            return
        sco.audio_stop(handle)

    # ----- the spoken greeting and voicemail (the Linux contract, backend_dbus.play_greeting) -----

    def warm_greeting(self, text, voice="auto", floor=False):
        """Render the greeting ahead of the first call, so the caller does not wait in silence. Never raises."""
        from . import greeting_speech                   # imported here: this module's top level stays macbt only
        try:
            greeting_speech.render_speech(text, voice, floor)
        except Exception as e:
            log.info("greeting not rendered ahead of time (%s)", type(e).__name__)

    def play_greeting(self, handle, text):
        """The greeting into the call through the same bridge the voice agent's speech takes. Returns the PCM it
        played (16 kHz mono s16le): voicemail checks its length against the notice and keeps it as greeting.wav."""
        from . import greeting_speech
        pcm = greeting_speech.render_speech(text, getattr(self, "greeting_voice", "auto"),
                                            getattr(self, "greeting_floor", False))
        self.play_pcm(handle, pcm)
        return pcm

    def play_pcm(self, handle, pcm, timeout=60.0):
        """Raw 16 kHz mono s16le PCM into the call (the greeting, the voicemail tone), fed at real time a little
        ahead (PLAY_LEAD_S) so the bridge's pacer never holds more than it would for the agent. Returns once it has
        played, or at once when the call audio stops. Raises when no bridge carries the call's audio."""
        if getattr(handle, "bridge", None) is None:
            raise RuntimeError("call audio not attached")
        t0 = time.monotonic()
        for i in range(0, len(pcm), PLAY_CHUNK_BYTES):
            bridge = getattr(handle, "bridge", None)       # a relink binds a new bridge to the same handle
            if handle.stopped or bridge is None or bridge.retired:
                return
            ahead = t0 + i / PCM_BYTES_PER_S - time.monotonic() - PLAY_LEAD_S
            if ahead > 0:
                time.sleep(ahead)
            bridge.feed_speech(pcm[i:i + PLAY_CHUNK_BYTES])
            if time.monotonic() - t0 > timeout:
                return
        left = t0 + len(pcm) / PCM_BYTES_PER_S - time.monotonic()
        end = time.monotonic() + max(0.0, min(timeout, left))
        while time.monotonic() < end and not handle.stopped:
            time.sleep(0.05)

    def audio_far_tap(self, handle):
        """The far side of this call for the voicemail recorder (receive only): fed by the bridge's pump."""
        from .voicemail import FarTap
        tap = FarTap(on_close=lambda t: t in handle.taps and handle.taps.remove(t))
        if handle.stopped:
            tap.end()
        else:
            handle.taps.append(tap)
        return tap

    # ----- texts (macbt/texts.py) -----

    def map_list(self, folder, count):
        self._need_ready()
        return self._macloop.submit(self._texts.list, folder, count, timeout=LIST_TIMEOUT, acts=False)

    def map_get_body(self, mid):
        self._need_ready()
        return self._macloop.submit(self._texts.get_body, mid, timeout=BODY_TIMEOUT, acts=False)

    def map_push(self, bmsg, timeout):
        self._need_ready()
        return self._macloop.submit(self._texts.push, bmsg, timeout, timeout=max(1.0, timeout - 1.5), acts=True)

    def map_reset(self):
        """Close the message session (RFCOMM DISC, at most a couple of seconds, on the loop) and return at once."""
        texts, loop = self._texts, self._macloop
        if texts is None or loop is None:
            return

        async def close():
            try:
                await texts.close()
            except Exception:
                pass
        loop.call_soon(lambda: asyncio.ensure_future(close()))

    # ----- lifecycle -----

    def close(self):
        """Idempotent. The service has already ended any call it owns (svc.shutdown). Spec 1.4 and 8.2:
        scan off, one transport close and the latch happen in the manager's shutdown, under a 30 s deadline
        that exits the process (code 4) if it is missed."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        injector, self._injector = self._injector, None
        if injector is not None:
            injector.close()
        loop = self._macloop
        if loop is not None:
            mgr = self._mgr

            async def closer(job):
                if mgr is None:
                    return True
                return await mgr.shutdown()

            loop.shutdown(closer)
        cp = self._cp_raw
        if cp is not None:
            try:
                cp.close()
            except Exception:
                pass
