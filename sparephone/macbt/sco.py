"""The audio side of the Mac backend: when a synchronous (SCO/eSCO) link may come up, and what happens when
it may not. Spec sections 5.5 and 6.

`ScoHandler` is the `sco_handler` BtSession calls (session.py): `on_link_up(link)`, `on_request(link,
link_type)` (sync, returns at once) and `async teardown(link)`. It also carries the thread-safe, synchronous
`audio_*` methods the backend's FakeBackend-shaped API forwards to (`audio_prepare`, `audio_attach`, ...).

The rules themselves are pure and live in calls.py (`sco_decision`, `sco_violation`, `audio_stop_plan`); this
file adds timing and the radio side:

* a request is decided inside DECIDE_TIMEOUT from the claims and the call list (a fresh AT+CLCC only when the
  channel is idle, never queued behind ATA or ATD), then accepted (legacy command first, enhanced as the
  fallback, one retry with the other) or rejected (HCI reason 0x0D);
* a reject for a call that is not ours and is live (or whose reject command failed) also drops the hands-free
  link: reject first, then LinkEnded("hold_off"), so the phone takes the call's sound back (inferred; gate G1);
* after every call list the running invariant is re-checked and a link that is no longer allowed is
  disconnected at once; a link that will not disconnect is a guard trip;
* the link carries silence out and discards everything in (audio.py) until `audio_attach` binds a bridge
  (bridge.py): then, and only while its permission holds (assess below), the agent's speech goes out and the caller's
  comes in through the two audio sockets. The silence path keeps running underneath and is what plays whenever
  permission is closed. Nothing is ever stored.

Every failure text is fixed, and no log line carries a number or an address.
"""
import asyncio
import dataclasses
import logging
import threading

from . import audio as audiomod
from . import audiopaths
from . import bridge as bridgemod
from . import calls as callsmod
from . import pacer as pacermod
from . import pcmsock
from . import qos

log = logging.getLogger("sparephone.macbt")

DECIDE_TIMEOUT = 1.8           # spec: accept or reject within 2.0 s of the request
FRESH_CAP = 1.0                # spec: a fresh AT+CLCC is tried for at most this long
FAST_LIST_AGE = 0.5            # a consistent list this young, with no call event since, decides a request without a read
REJECT_TIMEOUT = 2.0
SCO_DISCONNECT_TIMEOUT = 3.0   # spec 5.5: HCI_Disconnect of the SCO
TEARDOWN_DISCONNECT_TIMEOUT = 2.0   # session.cleanup allows SCO_DOWN_TIMEOUT (2.5 s) for the whole teardown
ACCEPT_WAIT = 10.0             # an accept the controller never completes stops counting as pending after this
# Spec 6.3: a claimed call active this long with no audio link is a problem. 2 s at first; on the first live
# answered call the iPhone, whose ring-time audio requests had been refused, asked for audio 3.0 s after the
# answer. Ceiling: the Mac only waits for the phone. Upgrade path: open the audio link from the Mac after ATA.
# 2026-12-04: an incoming call took over 5 s to link, so this is now 15.0. It must never be below
# BumbleBackend.attach_grace: NO_STREAMS makes routing unsafe, which fails the call closed before the grace ends.
NO_STREAMS_SECONDS = 15.0
HANGUP_LINK_WINDOW = 5.0       # an audio link ending this soon after our own AT+CHUP is the hang-up, not a fault
STOP_WAIT = 4.0                # the sync audio_stop waits this long for the loop thread

REJECT_STATUS = 0x0D           # HCI_CONNECTION_REJECTED_DUE_TO_LIMITED_RESOURCES_ERROR, what _send_reject reports

PEER_TEXT = "the audio link peer is not the bonded phone"
SECOND_TEXT = "a second audio link came up"
FOREIGN_SINK_TEXT = "the audio link has a sink that is not ours"
UNEXPECTED_TEXT = "an audio link came up that was not accepted"


def _bare(address):
    """An address as comparable text: Bumble prints a public address with a trailing '/P'."""
    return None if address is None else str(address).split("/")[0].upper()


def same_address(a, b):
    return _bare(a) is not None and _bare(a) == _bare(b)


@dataclasses.dataclass(frozen=True)
class AudioPublic:
    """What the sync side may read, swapped whole by the loop thread (no half-updated view)."""
    ready: bool = False
    claim_ok: bool = False          # exactly one call, and the claims allow audio for it
    audio_ok: bool = False          # claim_ok and more: the claim's own status is CONFIRMED (calls.audio_permitted)
    fresh: bool = False             # the last list was consistent, young, and no call event arrived since it was read
    sco_up: bool = False
    sender_running: bool = False
    bad_links: tuple = ()
    bad_feeders: tuple = ()
    intruders: tuple = ()           # kinds of audio links that came up and should not have
    active_since: float | None = None   # when the one claimed call went active (link clock)
    call_over: bool = False         # the indicators show no call and no setup AND the last list shows none
    listed_serials: frozenset = frozenset()   # serials of the calls the last consistent list showed


@dataclasses.dataclass(frozen=True)
class Verdict:
    accept: bool
    reason: str
    drop: bool = False
    disconnect_live: bool = False


class _Epoch:
    """The audio state of one link epoch. Loop thread only."""

    def __init__(self, link):
        self.link = link
        self.sco = None
        self.sink_fn = None
        self.sender = None
        self.sender_task = None
        self.handle = None
        self.accepting_until = None
        self.bridge = None            # the bridge audio_attach bound for this link generation (never reused)
        self.generation = 0           # advanced at every link-up (permission is per serial AND generation)
        self.serial = None            # serial of the one call listed when this link came up
        self.outbound = None
        self.sink_obj = None
        self.intruders = {}           # id(ScoLink) -> text, until that link is gone (a ScoLink is not hashable)
        self.closing = False
        self.disconnecting = False
        self.active_since = None
        self.inband_ups = {}          # serial -> link-ups accepted for an unclaimed ringing call


class ScoHandler:
    """The `sco_handler` for BtSession plus the synchronous audio API. See the module docstring."""

    def __init__(self, *, inband=False, decide_timeout=DECIDE_TIMEOUT, fresh_cap=FRESH_CAP,
                 reject_timeout=REJECT_TIMEOUT, sco_disconnect_timeout=SCO_DISCONNECT_TIMEOUT,
                 teardown_timeout=TEARDOWN_DISCONNECT_TIMEOUT, accept_wait=ACCEPT_WAIT, clock=None,
                 pacer_name="python", rx_path=None, tx_path=None):
        self.inband = inband           # decision D2 fallback: only the owner switches it on, after gate G2 fails
        self.decide_timeout, self.fresh_cap, self.reject_timeout = decide_timeout, fresh_cap, reject_timeout
        self.sco_disconnect_timeout, self.teardown_timeout = sco_disconnect_timeout, teardown_timeout
        self.accept_wait = accept_wait
        self._clock = clock            # the sync side's clock; the link's own clock once a link exists
        self._lock = threading.Lock()
        self._handle = None
        self._pub = AudioPublic()
        self._usb_fault = False
        self._loop = None
        self._mgr = None
        self._rec = None               # loop thread
        pacer_name = pacermod.resolve(pacer_name)       # an unknown name fails here, at start-up, never mid-call; "native" falls back
        self._pacer_name, self._rx_path, self._tx_path = pacer_name, rx_path, tx_path
        self._generation = 0
        self._banked = {}              # counters of retired bridges, summed (status)
        # counters (status): read freely, written on the loop thread
        self.requests = self.accepts = self.rejects = self.reject_failures = 0
        self.drops = self.accept_errors = self.link_ups = self.link_failures = 0
        self.unexpected_links = self.violations = self.number_gone_retirements = 0
        self.refused_after_call_end = 0   # an audio link refused because the claimed call had just ended (the far side hung up)

    # ------------------------------------------------------------------ the sco_handler interface

    def on_link_up(self, link):
        self._adopt(link)
        self._publish()

    def on_request(self, link, link_type):
        """SYNC and quick: the decision runs as a task the link owns (cancelled before teardown)."""
        self.requests += 1
        rec = self._adopt(link)
        link.spawn(self._serve_request(rec, link_type))

    async def teardown(self, link):
        """Before the ACL disconnect. The link-owned tasks (sender, decisions) were cancelled already."""
        rec = self._rec
        if rec is None or rec.link is not link:
            return
        rec.closing = True
        self._stop_sender(rec)
        if rec.bridge is not None:
            rec.bridge.retire("teardown")
        sco = rec.sco
        try:
            if sco is not None and not link.acl_down and link.connection is not None \
                    and link.connection.handle in link.device.connections:
                try:
                    await asyncio.wait_for(sco.disconnect(), self.teardown_timeout)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    log.warning("the call audio link did not disconnect cleanly (%s)", type(error).__name__)
        finally:
            self._mark_sender_dead(rec)
            with self._lock:
                rec.sco = None
                self._rec = None
            self._publish()

    # ------------------------------------------------------------------ the epoch record

    def _adopt(self, link):
        rec = self._rec
        if rec is not None and rec.link is link:
            return rec
        rec = self._rec = _Epoch(link)
        self._loop = asyncio.get_running_loop()
        self._mgr = link.env.mgr
        if self._clock is None:
            self._clock = link.now
        connection = link.connection
        connection.on("sco_connection", lambda sco: self._on_sco_up(rec, sco))
        connection.on("sco_connection_failure", lambda status: self._on_sco_failed(rec, status))
        link.clcc_listeners.append(lambda listed: self._on_calls(rec, listed))
        return rec

    # ------------------------------------------------------------------ deciding a request (6.2)

    async def _serve_request(self, rec, link_type):
        link = rec.link
        try:
            verdict = await asyncio.wait_for(self._decide(rec), self.decide_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("deciding on an audio link request failed (%s)", type(error).__name__)
            verdict = Verdict(False, "the decision failed", drop=self._foreign_now(link))
        if verdict.accept:
            try:
                name = self._send_accept(rec, link_type)
            except Exception as error:
                log.warning("sending an audio link accept failed (%s)", type(error).__name__)
                rec.accepting_until = None
                name = None
            if name:
                self.accepts += 1
                return
            verdict = Verdict(False, "no accept command", drop=self._foreign_now(link))
        await self._reject(rec, verdict)

    async def _decide(self, rec):
        link = rec.link
        # The last list is young, consistent and no call event arrived since it was read (the same validity test the
        # permission uses): the decision needs no fresh AT+CLCC, which is most of the time the 3 s request waits for.
        young = self._list_fresh(link, link.now()) and link.now() - link.last_taken <= FAST_LIST_AGE
        if not young:
            link.request_refresh()
            await link.fresh_calls(self.fresh_cap)   # None on a busy channel or any trouble: the snapshot decides
        calls = link.calls()                          # ghosts included on purpose (calls.sco_decision)
        now = link.now()
        connection = link.connection
        current = (connection is not None and connection.handle in link.device.connections and link.current())
        peer = connection is not None and same_address(connection.peer_address, link.address)
        ready = link.ready and not link.degraded and link.last_ok and not rec.closing
        live = self.handle_live()
        decision = callsmod.sco_decision(calls, link.book, now, ready=ready, current_connection=current,
                                         peer_is_bond=peer, handle_live=live, inband=self.inband, ring_handle=live)
        drop = (decision.drop_link or self._foreign_by_indicator(link, calls)) and not self._end_only_window(link)
        if drop and self._our_hangup_window(link, calls):
            drop = False
            link.end_excuse()           # the excuse is for the first request only
        accept, reason = decision.accept, decision.reason
        if accept and rec.sco is not None:
            accept, reason = False, "an audio link is already up"
        elif accept and rec.accepting_until is not None and rec.accepting_until > link.now():
            accept, reason = False, "an audio link is already being accepted"
        elif accept and self._inband_only(calls, link.book, now):
            serial = calls[0].serial
            if rec.inband_ups.get(serial, 0) >= callsmod.MAX_SCO_UPS:
                accept, reason = False, "ring audio already came up twice for this call"
        if accept:
            rec.accepting_until = link.now() + self.accept_wait
        return Verdict(accept, reason, drop=drop and not accept, disconnect_live=decision.disconnect_live)

    @staticmethod
    def _inband_only(calls, book, now):
        return len(calls) == 1 and callsmod.categorize(calls[0], calls, book, now)[0] == callsmod.UNCLAIMED_INCOMING

    @staticmethod
    def _foreign_by_indicator(link, calls):
        """The indicators say a call is live but the list shows nothing live and no claim of ours is pending:
        a person's call the list has not caught up with. Fail closed (spec 6.2 drops for a live unclaimed call)."""
        tracker = link.tracker
        if not (tracker.call_ind == 1 or tracker.callsetup_ind in (2, 3)):
            return False
        if any(c.state in callsmod.LIVE_STATES for c in calls):
            return False                                 # the list speaks, and sco_decision judged it
        return not (link.book.losses or any(c.status in (callsmod.IN_FLIGHT, callsmod.CONFIRMED)
                                            for c in link.book.claims))

    @staticmethod
    def _end_only_window(link):
        """A LossRecord exists (a call of ours survived a link loss) and this epoch's first call list
        has not applied yet: the tracker still holds the old epoch or nothing, so the call on the phone may be the
        agent's own and the backend is about to end it. Reject, never drop (a drop would start HOLD_OFF and leave
        that call up). Only while a record exists that the backend may still end, and only on a link that can read a list: a
        degraded link, or records that are report-only, already written or past their window, never excuse a request."""
        if link.after_slc_done or link.degraded:
            return False
        now, wall = link.now(), link.session.wall()
        return any(not r.report_only and not r.written and not callsmod.window_over(r.lost_at, r.lost_wall, now, wall)
                   for r in link.book.losses)

    @staticmethod
    def _our_hangup_window(link, calls):
        """The phone's request for the call our own AT+CHUP is ending (the end-once hang-up of a LossRecord included):
        reject, never drop (a drop would start HOLD_OFF for our own hang-up). The excuse is ONE request's, armed when the
        AT+CHUP is written (link.audio_excuse) and ended by the first request it covers, by a new ring or call setup, by the
        call indicator returning to 1 after our hang-up showed no call, and by the next consistent call list. Within it, a
        different live call is not excused, and neither is a call the indicators show setting up (callsetup 1, 2 or 3) that
        no listed call of ours accounts for, nor a live call the list does not show at all: a person's call the list has
        not caught up with (review B2, second round C)."""
        if not (link.audio_excuse and link.hangup_window()):
            return False
        live = [c for c in calls if c.state in callsmod.LIVE_STATES]
        if not all(c.serial in link.chup_serials for c in live):
            return False
        tracker = link.tracker
        if tracker.callsetup_ind in (2, 3):
            return any(c.listed and c.state in ("dialing", "alerting") for c in live)       # listed: a ghost is not a call in setup
        if tracker.callsetup_ind == 1:
            return any(c.listed and c.state in ("incoming", "waiting") and c.serial in link.chup_serials for c in calls)
        return bool(live) or tracker.call_ind != 1

    def _foreign_now(self, link):
        try:
            if self._end_only_window(link):
                return False
            if self._our_hangup_window(link, link.calls()):
                link.end_excuse()
                return False
            calls = link.calls()
            now = link.now()
            for call in calls:
                cat, _ = callsmod.categorize(call, calls, link.book, now)
                if cat in callsmod.FOREIGN and call.state in callsmod.LIVE_STATES:
                    return True
            return self._foreign_by_indicator(link, calls)
        except Exception:
            return True                                  # cannot tell: a person's call until shown otherwise

    # ------------------------------------------------------------------ accept and reject

    def _send_accept(self, rec, link_type):
        """Legacy accept first (what the Linux kernel sends), the enhanced one as the fallback, and one retry
        with the other command when the controller rejects the first (the probe's proven order). Returns the
        command name, or None when the controller supports neither."""
        from bumble import hci, hfp
        from probe import hf as probe_hf

        connection = rec.link.connection
        params, transparent = probe_hf.pick_esco(link_type, hfp.AudioCodec.CVSD)
        state = {"retried": False}

        def done(name, error):
            if error is None:
                return
            self.accept_errors += 1
            log.warning("an audio link accept was rejected (%s)", probe_hf.describe_error(error))
            if state["retried"]:
                rec.accepting_until = None
                return
            state["retried"] = True
            other = (hci.HCI_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND if name == "enhanced"
                     else hci.HCI_ENHANCED_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND)
            if not connection.device.host.supports_command(other):
                rec.accepting_until = None
                return
            retry = probe_hf.accept_sco(connection, params, transparent, on_done=done, force_legacy=(name == "enhanced"))
            if retry is None:
                rec.accepting_until = None

        name = probe_hf.accept_sco(connection, params, transparent, on_done=done, force_legacy=True)
        if name is None:
            name = probe_hf.accept_sco(connection, params, transparent, on_done=done)
        if name is None:
            rec.accepting_until = None
        return name

    async def _reject(self, rec, verdict):
        link = rec.link
        self.rejects += 1
        failed = False
        if link.current():
            failed = not await self._send_reject(link)
        if verdict.disconnect_live and rec.sco is not None:
            await self._disconnect_sco(rec, "a claim that may not have audio")
        if verdict.drop or failed:
            self._drop_link(rec)

    async def _send_reject(self, link):
        from bumble import hci

        command = hci.HCI_Reject_Synchronous_Connection_Request_Command(
            bd_addr=link.connection.peer_address, reason=hci.HCI_CONNECTION_REJECTED_DUE_TO_LIMITED_RESOURCES_ERROR)
        try:
            await asyncio.wait_for(link.device.send_async_command(command), self.reject_timeout)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.reject_failures += 1
            log.warning("rejecting an audio link request failed (%s)", type(error).__name__)
            return False

    def _drop_link(self, rec):
        """The foreign-audio fallback (6.2): close the hands-free channel and end the epoch as HOLD_OFF, so the
        ACL goes down and the phone keeps the call's sound. The manager counts hf_drops_for_foreign_audio."""
        link = rec.link
        if link.ended.is_set() or rec.closing:
            return
        self.drops += 1
        log.warning("refused call audio for a call this service does not own; dropping the phone link")
        if link.channel is not None:
            link.channel.close("call audio is not ours")
        link.end_session("hold_off", "refused call audio for a call this service does not own")

    # ------------------------------------------------------------------ an audio link comes up or goes down

    def _on_sco_failed(self, rec, status):
        self.link_failures += 1
        log.info("an audio link request ended without a link")
        # `status` is the HCI status; it is not logged. A reject we sent ourselves reports 0x0D through here and
        # leaves a pending accept alone; any other failure is the accepted setup failing, so the phone's retry
        # must not be refused as "already being accepted".
        if status != REJECT_STATUS:
            rec.accepting_until = None

    def _on_sco_up(self, rec, sco):
        link = rec.link
        was_pending = rec.accepting_until is not None and rec.accepting_until > link.now()
        rec.accepting_until = None
        self.link_ups += 1
        calls = link.tracker.calls(listed_only=True)
        now = link.now()
        problem = None
        if rec.closing or not link.current():
            problem = "the link is ending"
        elif sco.acl_connection is not link.connection or not same_address(sco.acl_connection.peer_address,
                                                                          link.address):
            problem = PEER_TEXT
        elif rec.sco is not None:
            problem = SECOND_TEXT
        elif not was_pending:
            problem = UNEXPECTED_TEXT
        else:
            problem = callsmod.sco_violation(calls, link.book, now, inband=self.inband)
        if problem is not None:
            self._refuse_new_link(rec, sco, problem, calls)
            return
        # First, so the sender stops before any further send (spec 6.2 "On link-up").
        sco.on(sco.EVENT_DISCONNECTION, lambda *_: self._on_sco_down(rec, sco))
        sink = audiomod.SilenceSink()
        sink_fn = sco.sink = sink.on_packet
        self._generation += 1
        device, handle_id = link.device, sco.handle
        outbound = bridgemod.Outbound(lambda sdu: device.host.send_sco_sdu(connection_handle=handle_id, sdu=sdu),
                                      link.now, _transport_probe(device))
        with self._lock:                 # all at once: the service thread reads them under this lock (audio_attach)
            rec.sco, rec.sink_fn, rec.sink_obj, rec.outbound = sco, sink_fn, sink, outbound
            rec.bridge, rec.generation = None, self._generation
            rec.serial = calls[0].serial if len(calls) == 1 else None
        rec.sender = audiomod.SilenceSender(lambda sdu: self._send_silence(rec, sdu))
        rec.sender_task = link.spawn(rec.sender.run())
        self._count_up(rec, calls, now)
        with self._lock:
            handle = self._handle
        rec.handle = handle
        if handle is not None and not handle.stopped:
            first_link = not handle.started       # the call's own first link is not a relink (Linux counts the same way)
            handle.started = True
            if not self._claim_latched(link, calls, rec.serial):    # a new link never heals the loss of the old one (5.1)
                handle.sender_dead = False
            if not first_link:
                handle.relinks += 1
        log.info("a call audio link is up")
        self._publish()

    @staticmethod
    def _claim_latched(link, calls, serial=None):
        """The claim of the call this link serves has a latched audio loss (calls.Claim.audio_lost)."""
        serials = ([serial] if serial is not None else []) + [c.serial for c in calls]
        return any((claim := link.book.claim_for(sr)) is not None and claim.audio_lost for sr in serials)

    def _latch_loss(self, rec):
        """An audio link went away while its call is still listed: the call never gets audio again. The latch lives
        on the claim, so a replacement link is accepted (a refused one would leave the phone on its handset
        microphone) and stays silent. A link that ends with the call dies with its claim."""
        link = rec.link
        if rec.closing:
            return
        listed = link.tracker.calls(listed_only=True)
        serials = [rec.serial] if rec.serial is not None else []
        serials += [c.serial for c in listed if len(listed) == 1]       # the call may have been renamed since
        for serial in serials:
            claim = link.book.claim_for(serial)
            if claim is not None:
                claim.audio_lost = True
                return

    @staticmethod
    def _send_silence(rec, sdu):
        """The phase 1 silence path, underneath. While a bridge drives the link this sender stays quiet (its clock keeps
        running, so handing back never bursts); whenever permission is closed it is what the far side hears."""
        bridge = rec.bridge
        if bridge is not None and bridge.driving:
            return
        rec.outbound.send(sdu)

    def _count_up(self, rec, calls, now):
        """claim.sco_ups is what stops a phone that cycles the audio link (calls.MAX_SCO_UPS)."""
        if len(calls) != 1:
            return
        cat, claim = callsmod.categorize(calls[0], calls, rec.link.book, now)
        if claim is not None:
            claim.sco_ups += 1
        elif cat == callsmod.UNCLAIMED_INCOMING:
            rec.inband_ups[calls[0].serial] = rec.inband_ups.get(calls[0].serial, 0) + 1

    def _refuse_new_link(self, rec, sco, problem, calls):
        """An audio link that must not exist. Disconnect that one link; a phone's live call drops the epoch."""
        link = rec.link
        self.unexpected_links += 1
        if problem == callsmod.CLAIMED_CALL_GONE:
            self.refused_after_call_end += 1
        log.warning("an audio link came up that is not allowed (%s)", problem)
        if problem in (PEER_TEXT, SECOND_TEXT, UNEXPECTED_TEXT):
            rec.intruders[id(sco)] = problem
            sco.on(sco.EVENT_DISCONNECTION, lambda *_: self._intruder_gone(rec, sco))
        self._publish()
        if rec.closing or link.ended.is_set():
            return
        foreign = self._foreign_live(link, calls)
        link.spawn(self._disconnect_one(rec, sco, problem, foreign))

    def _intruder_gone(self, rec, sco):
        rec.intruders.pop(id(sco), None)
        self._publish()

    async def _disconnect_one(self, rec, sco, why, foreign):
        link = rec.link
        try:
            await asyncio.wait_for(sco.disconnect(), self.sco_disconnect_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("an audio link would not disconnect (%s)", type(error).__name__)
            link.trip("an audio link would not disconnect")
            return
        if foreign:
            self._drop_link(rec)

    def _on_sco_down(self, rec, sco):
        if rec.sco is sco:
            self._stop_sender(rec)
            self._mark_sender_dead(rec)
            self._latch_loss(rec)
            if rec.bridge is not None:
                rec.bridge.retire("link down")
            with self._lock:
                rec.sco = rec.sink_fn = None
            rec.disconnecting = False
            log.info("the call audio link is down")
        self._publish()

    def _stop_sender(self, rec):
        if rec.sender is not None:
            rec.sender.stop()
        if rec.sender_task is not None and not rec.sender_task.done():
            rec.sender_task.cancel()

    @staticmethod
    def _mark_sender_dead(rec):
        if rec.handle is not None and rec.sco is not None:
            rec.handle.sender_dead = True
            rec.handle.dead_at = rec.link.now()

    # ------------------------------------------------------------------ the running invariant (6.2)

    def _on_calls(self, rec, listed):
        """After every applied AT+CLCC (a link.clcc_listeners callback: quick, never raises)."""
        link = rec.link
        self._publish(listed)
        self._note_doubt(link, listed)
        if rec.sco is None or rec.closing or rec.disconnecting or link.ended.is_set():
            return
        reason = callsmod.sco_violation(listed, link.book, link.now(), inband=self.inband)
        if reason is None:
            return
        self.violations += 1
        rec.disconnecting = True
        link.spawn(self._violation(rec, reason, self._foreign_live(link, listed)))

    @staticmethod
    def _note_doubt(link, listed):
        """Review F4: put a claim in doubt on EVERY applied call list, bridge or no bridge: a second listed call, a
        call-setup indicator while our call is active, or its list index moving. Same conditions as the bridge's own
        checks (`_assess`), which stay; a doubt is never cleared, and only a row carrying our number is then acted on."""
        setup = link.tracker.callsetup_ind not in (None, 0)
        for call in listed:
            claim = link.book.claim_for(call.serial)
            if claim is None or claim.identity_doubt:
                continue
            if len(listed) > 1 or (setup and call.state == "active"):
                claim.identity_doubt = True
            elif claim.bound_idx is None:
                claim.bound_idx = call.idx
            elif claim.bound_idx != call.idx:
                claim.identity_doubt = True

    @staticmethod
    def _foreign_live(link, calls):
        now = link.now()
        for call in calls:
            cat, _ = callsmod.categorize(call, calls, link.book, now)
            if cat in callsmod.FOREIGN and call.state in callsmod.LIVE_STATES:
                return True
        return False

    async def _violation(self, rec, reason, foreign):
        rec.disconnecting = False                        # _disconnect_sco sets it again for the real work
        await self._disconnect_sco(rec, reason)
        if foreign:
            self._drop_link(rec)

    async def _disconnect_sco(self, rec, why):
        sco = rec.sco
        if sco is None or rec.disconnecting:
            return
        rec.disconnecting = True
        log.info("disconnecting the call audio link (%s)", why)
        try:
            await asyncio.wait_for(sco.disconnect(), self.sco_disconnect_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("the call audio link would not disconnect (%s)", type(error).__name__)
            rec.link.trip("the call audio link would not disconnect")
        finally:
            rec.disconnecting = False

    # ------------------------------------------------------------------ what the sync side reads

    def _publish(self, listed=None):
        """Recompute the thread-safe view. Loop thread only."""
        rec = self._rec
        if rec is None:
            pub = AudioPublic()
        else:
            link = rec.link
            if listed is None:
                listed = link.tracker.calls(listed_only=True)
            now = link.now()
            claim_ok = audio_ok = False
            if len(listed) == 1:
                cat, _ = callsmod.categorize(listed[0], listed, link.book, now)
                claim_ok = cat in callsmod.OWNED and not _emergency(listed[0])
                audio_ok = callsmod.audio_permitted(listed[0], listed, link.book, now)
                if claim_ok and listed[0].state == "active":
                    rec.active_since = rec.active_since if rec.active_since is not None else now
                else:
                    rec.active_since = None
            else:
                rec.active_since = None
            bad_links, bad_feeders = [], []
            if rec.sco is not None:
                violation = callsmod.sco_violation(listed, link.book, now, inband=self.inband)
                if violation:
                    bad_links.append(violation)
                if rec.sink_fn is not None and rec.sco.sink != rec.sink_fn:
                    bad_feeders.append(FOREIGN_SINK_TEXT)
            for text in rec.intruders.values():
                (bad_links if text in (PEER_TEXT, UNEXPECTED_TEXT) else bad_feeders).append(text)
            tracker = link.tracker
            call_over = tracker.call_ind == 0 and tracker.callsetup_ind == 0 and not listed
            fresh = self._list_fresh(link, now)
            pub = AudioPublic(fresh=fresh,
                ready=bool(link.ready and not link.degraded and link.current()), claim_ok=claim_ok, audio_ok=audio_ok,
                sco_up=rec.sco is not None, sender_running=bool(rec.sender is not None and rec.sender.running),
                bad_links=tuple(bad_links), bad_feeders=tuple(bad_feeders),
                intruders=tuple(rec.intruders.values()), active_since=rec.active_since,
                call_over=call_over, listed_serials=frozenset(c.serial for c in listed))
        with self._lock:
            self._pub = pub

    @staticmethod
    def _list_fresh(link, now):
        """The permission inputs about the call list: the last list was read consistently, is under the stale bound
        (calls.SNAPSHOT_STALE_CALLS), and no call event (RING, caller id, a call, setup or held indicator) was counted
        since the read that produced it began (hf.call_events, counted at read time: the same test as the hang-up gate)."""
        hf = getattr(link, "hf", None)
        taken = getattr(link, "last_taken", None)
        return bool(getattr(link, "last_ok", False) and taken is not None
                    and now - taken <= callsmod.SNAPSHOT_STALE_CALLS
                    and (hf is None or hf.call_events == hf.call_events_applied))

    def _now(self):
        import time
        return (self._clock or time.monotonic)()

    def handle_live(self):
        with self._lock:
            handle = self._handle
        return handle is not None and not handle.stopped and not self._fatal()

    def _fatal(self):
        mgr = self._mgr
        return self._usb_fault or (mgr is not None and getattr(mgr, "state", None) == "FATAL")

    def note_usb_fault(self):
        """A USB-class fault: every handle is dead from now on (the backend calls this from the fault path)."""
        self._usb_fault = True
        rec = self._rec
        bridge = None if rec is None else rec.bridge
        if bridge is not None:
            bridge.retire("usb fault")                     # thread-safe: the flag closes and both sockets go at once

    # ------------------------------------------------------------------ the synchronous audio API (5.5)

    def audio_prepare(self):
        """A handle that is live until audio_stop or a USB fault. Not tied to a link epoch."""
        handle = audiomod.MacAudio()
        with self._lock:
            old, self._handle = self._handle, handle
        if old is not None:
            old.stopped = True
        return handle

    def audio_attach(self, handle, rep=None):
        """True iff the handle is live, the claims allow audio, the link is up for the bonded phone, its sink is
        ours and the sender runs. Raises RuntimeError for a routing violation, a peer mismatch, a foreign sink
        or a second audio link (fail closed: the service hangs up)."""
        if rep and rep.get("violation"):
            raise RuntimeError("the routing check reports a violation")
        with handle.lock:                # attach and stop share one lock per handle (as Linux's alock)
            return self._attach_locked(handle, rep)

    def _attach_locked(self, handle, rep):
        with self._lock:
            live = handle is self._handle and not handle.stopped
            pub = self._pub
        if not live or self._fatal():
            return False
        if pub.intruders:
            raise RuntimeError(pub.intruders[0])
        with self._lock:                 # the loop thread swaps the record, the link and its sink under this lock
            rec = self._rec
            sco, sink_fn = (None, None) if rec is None else (rec.sco, rec.sink_fn)
        if sco is not None:
            if sco.acl_connection is None or not same_address(sco.acl_connection.peer_address, rec.link.address):
                raise RuntimeError(PEER_TEXT)
            if sink_fn is None or sco.sink != sink_fn:
                raise RuntimeError(FOREIGN_SINK_TEXT)
        if not (pub.ready and pub.claim_ok and pub.audio_ok and pub.fresh and pub.sco_up and pub.sender_running):
            return False
        if rec is None:
            return False
        rec.handle = handle              # a handle that attaches to a link already up dies with that link
        bridge = self._bind_bridge(rec, handle)
        if bridge is None or bridge.retired or handle.stopped:
            return False
        handle.attached = True
        return True

    def _bind_bridge(self, rec, handle):
        """The bridge for this (call serial, link generation): created by the first attach that finds permission, with
        both sockets bound BEFORE attach returns True, never reused once retired. Service thread, under the handle
        lock. It never waits on the loop: the pacing task is started with call_soon_threadsafe."""
        with self._lock:
            existing = rec.bridge
        if existing is not None:
            return existing if (existing.handle is handle and not existing.retired) else None
        link, serial = rec.link, rec.serial
        if serial is None or self._loop is None:
            return None
        try:
            rx_path, tx_path = audiopaths.resolve(self._rx_path, self._tx_path)
            pacer = pacermod.make(self._pacer_name, unit_bytes=rec.outbound.unit_bytes(pacermod.UNIT_BYTES))
        except Exception as error:
            log.warning("call audio could not be set up (%s)", type(error).__name__)
            return None
        mgr = self._mgr
        counter = getattr(mgr, "counter", None)
        bridge = bridgemod.Bridge(serial, rec.generation, clock=link.now, assess=None, outbound=rec.outbound,
                                  pacer=pacer, iso_probe=None if counter is None else (lambda: counter.count("iso_error")),
                                  on_retire=self._on_bridge_retired)
        bridge.assess = lambda: self._assess(rec, bridge)
        bridge.handle = handle
        sockets = pcmsock.AudioSockets(rx_path, tx_path, bridge.feed_speech)
        try:
            sockets.start()
        except Exception as error:
            log.warning("call audio sockets could not be bound (%s)", type(error).__name__)
            sockets.close()
            return None
        bridge.attach_sockets(sockets)
        with self._lock:
            rec.bridge = bridge
            sink = rec.sink_obj
        if sink is not None:
            sink.bridge = bridge
        handle.bridge = bridge
        bridge.start_pump()
        try:
            self._loop.call_soon_threadsafe(self._spawn_bridge, rec, bridge)
        except RuntimeError:
            bridge.retire("loop closed")
        return bridge

    @staticmethod
    def _spawn_bridge(rec, bridge):
        if not bridge.retired and not rec.closing:
            rec.link.spawn(bridge.run())

    def _on_bridge_retired(self, bridge, why):
        """Any thread. Keep the counters of a retired bridge, and stamp the time on its handle (the hang-up excuse)."""
        counters = bridge.counters()
        with self._lock:
            for key, value in counters.items():
                if isinstance(value, bool) or key in ("tx_queued_s", "rx_clients", "tx_writer"):
                    continue
                if isinstance(value, dict):
                    mine = self._banked.setdefault(key, {})
                    for k, v in value.items():
                        mine[k] = mine.get(k, 0) + v
                elif isinstance(value, (int, float)):
                    self._banked[key] = (max(self._banked.get(key, 0), value) if key.endswith("_max_ms")
                                         else self._banked.get(key, 0) + value)
            rec = self._rec
        handle = bridge.handle
        if handle is not None and getattr(handle, "dead_at", None) is None and rec is not None:
            handle.dead_at = rec.link.now()

    def _assess(self, rec, bridge):
        """The ONE permission evaluation (design 5.1), on the loop thread every pacing tick, from the live call state.
        RETIRE is permanent; SUSPEND reopens only on a verdict that holds again for the same serial and generation."""
        link = rec.link
        now = link.now()
        if rec.closing or link.ended.is_set() or not link.current():
            return bridgemod.RETIRE, "link ending"
        if self._fatal():
            return bridgemod.RETIRE, "usb fault"
        if rec.sco is None or rec.generation != bridge.generation or rec.bridge is not bridge:
            return bridgemod.RETIRE, "link gone"
        handle = bridge.handle
        with self._lock:
            current = self._handle
        if handle is None or handle.stopped or handle is not current:
            return bridgemod.RETIRE, "handle gone"
        if not link.ready or link.degraded:
            return bridgemod.RETIRE, "phone link not ready"
        tracked = next((c for c in link.tracker.calls() if c.serial == bridge.serial), None)
        claim = link.book.claim_for(bridge.serial)
        if tracked is None or claim is None or claim.status != callsmod.CONFIRMED or claim.audio_lost \
                or link.book.loss_for(bridge.serial) is not None or _emergency(tracked):
            return bridgemod.RETIRE, "claim"
        listed = link.tracker.calls(listed_only=True)
        # A second call during the bridge's life ends it for good (design review B1): the tracker can hand this call's
        # serial to a different call (End & Accept renumbers, or a numberless row continues ours), and a suspension
        # that reopens on the serial alone would put the agent into the person's call. The same for a moved index.
        if len(listed) > 1 or link.tracker.callsetup_ind not in (None, 0):
            claim.identity_doubt = True          # from now on only a row carrying our number may be hung up or sent tones
            return bridgemod.RETIRE, "another call"
        if bridge.bound_idx is None:
            bridge.bound_idx = tracked.idx
        elif tracked.idx != bridge.bound_idx:
            claim.identity_doubt = True
            return bridgemod.RETIRE, "call renumbered"
        if not tracked.listed:
            return bridgemod.SUSPEND, "call not listed"
        # The row keeps our index and our serial but carries no number, or another one (review F2): a silent swap for
        # the person's call. Ceiling: a phone that leaves the number off OUR OWN active row also retires a good call;
        # that fails closed, and the counter and the fixed log line below tell the hardware session if it happens.
        if claim.number and not callsmod.same_number(tracked.row_number, claim.number):
            claim.identity_doubt = True
            self.number_gone_retirements += 1
            log.warning("call audio retired: the call's own row no longer carries the claimed number")
            return bridgemod.RETIRE, "number gone"
        if tracked.state != "active":
            return bridgemod.SUSPEND, "call not active"
        if not self._list_fresh(link, now):
            return bridgemod.SUSPEND, "call list"
        if callsmod.sco_violation(listed, link.book, now, inband=self.inband) is not None:
            return bridgemod.RETIRE, "running invariant"
        return bridgemod.OPEN, ""


    def injection_refusal(self):
        """For the armed fault-injection socket (faultinject.py): None when an owned call has its audio attached and
        flowing, else a short fixed reason."""
        with self._lock:
            handle, rec = self._handle, self._rec
        bridge = None if rec is None else rec.bridge
        if handle is None or not handle.attached or bridge is None or not bridge.driving:
            return "no owned call with audio"
        return None

    def audio_started(self, handle):
        return handle.started

    def audio_alive(self, handle):
        """False once the handle is stopped, a USB fault happened, or the sender that served it ended. It does
        not go False merely because the epoch ended while no audio link is expected."""
        if handle.stopped or self._fatal():
            return False
        bridge = handle.bridge
        dead = handle.sender_dead or (bridge is not None and bridge.retired)   # a retired bridge is never reused
        if dead and getattr(handle, "dead_at", None) is None:
            handle.dead_at = self._now()
        return not dead or self._ended_with_the_call(handle)

    def _ended_with_the_call(self, handle):
        """True when the audio link went down because the call ended: the phone reports no call or call setup AND
        the latest call list shows none, or it went down within HANGUP_LINK_WINDOW after an AT+CHUP this service
        sent, the phone accepted, and that call is the only one still listed. The service then sees the call leave
        the list next; a link that fails while the call is still up stays dead (and ends the call).
        Read from the service thread: only the published snapshot (`call_over`, `listed_serials`, taken on the loop thread
        with the list) and two single-attribute reads of the link, never the tracker itself."""
        with self._lock:
            rec, pub = self._rec, self._pub
        if rec is None or rec.handle is not handle:
            return False
        link, dead_at = rec.link, getattr(handle, "dead_at", None)
        # The indicators come from the phone, which is untrusted: they excuse nothing while the call list still shows a call.
        if pub.call_over:
            return True
        chup_at, chup_serials = link.chup_at, link.chup_serials
        # Only the call our accepted AT+CHUP was aimed at is excused: a different or new call that dies is not.
        return (dead_at is not None and chup_at is not None and 0 <= dead_at - chup_at <= HANGUP_LINK_WINDOW
                and pub.listed_serials <= chup_serials)

    def audio_keep_level(self, handle):
        pass

    def audio_flush(self, handle):
        """Drop what is queued for the phone; returns the seconds dropped (0.0 with no bridge). What the transport
        already holds, at most the 45 ms budget, still plays."""
        bridge = handle.bridge
        return 0.0 if bridge is None else bridge.flush()

    def audio_stop(self, handle):
        """Mark the handle stopped, then (on the loop thread) apply calls.audio_stop_plan: keep a confirmed
        call's link up sending silence until the call is gone, otherwise disconnect it (3 s) and turn an
        unconfirmed answer claim into release-only. Blocks the caller at most STOP_WAIT."""
        handle.stopped = True
        with handle.lock:                # waits out an attach in progress; an attach after this sees `stopped`
            self._stop_locked(handle)

    def _stop_locked(self, handle):
        bridge = handle.bridge
        if bridge is not None:
            bridge.retire("stop")        # thread-safe and at once: the flag closes, both sockets are closed and unlinked
        with self._lock:
            if self._handle is handle:
                self._handle = None
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            loop.create_task(self._stop_on_loop(handle))
            return
        future = asyncio.run_coroutine_threadsafe(self._stop_on_loop(handle), loop)
        try:
            future.result(STOP_WAIT)
        except Exception as error:
            future.cancel()
            log.warning("stopping call audio did not finish (%s)", type(error).__name__)

    async def _stop_on_loop(self, handle):
        rec = self._rec
        if rec is None or rec.closing:
            return
        link = rec.link
        listed = link.tracker.calls(listed_only=True)
        now = link.now()
        plan = callsmod.audio_stop_plan(listed, link.book, now)
        if plan.release_only:
            claim = link.book.claim_for(listed[0].serial)
            if claim is not None and claim.status == callsmod.IN_FLIGHT:
                link.book.release_only(claim)
        if rec.sco is not None and not plan.keep_silent:
            await self._disconnect_sco(rec, "audio was stopped")
        self._publish()

    def routing_report(self):
        """The audio parts of routing_check (6.3), thread-safe. `no_streams` is the NO_STREAMS problem."""
        with self._lock:
            pub = self._pub
        no_streams = bool(pub.claim_ok and pub.active_since is not None and not pub.sco_up
                          and self._now() - pub.active_since > NO_STREAMS_SECONDS)
        return {"call_streams": 1 if (pub.sco_up and pub.claim_ok) else 0,
                "bad_links": list(pub.bad_links), "bad_feeders": list(pub.bad_feeders),
                "no_streams": no_streams, "peer_is_bond": PEER_TEXT not in pub.bad_links,
                "sco_up": pub.sco_up}

    def status(self):
        with self._lock:
            pub = self._pub
        return {"requests": self.requests, "accepts": self.accepts, "rejects": self.rejects,
                "reject_failures": self.reject_failures, "drops": self.drops, "accept_errors": self.accept_errors,
                "link_ups": self.link_ups, "link_failures": self.link_failures,
                "unexpected_links": self.unexpected_links, "refused_after_call_end": self.refused_after_call_end,
                "violations": self.violations,
                "number_gone_retirements": self.number_gone_retirements,
                "sco_up": pub.sco_up, "sender_running": pub.sender_running, "audio": self._audio_status()}

    AUDIO_KEYS = ("rx_packets", "rx_frames", "rx_bad_packets", "rx_odd_length", "iso_retired", "rx_stalled", "tx_units",
                  "tx_silence_units", "tx_underruns", "tx_dropped_s", "tx_flushed_s", "tx_refused", "tx_throttled", "peer_refused",
                  "out_empty", "out_backlog_max_ms", "out_backlog_over_budget_max_ms", "out_probe_no_sink",
                  "out_probe_no_queue", "out_probe_size_zero", "out_ticks_transport", "out_ticks_model", "suspensions", "retirements", "rx_frames_dropped", "sink_errors")

    def _audio_status(self):
        """Counts only, never audio: the retired bridges' totals plus the current one."""
        with self._lock:
            out = {key: 0 for key in self.AUDIO_KEYS}
            banked = {k: (dict(v) if isinstance(v, dict) else v) for k, v in self._banked.items()}
            rec = self._rec
        bridge = None if rec is None else rec.bridge
        parts = [banked] + ([bridge.counters()] if bridge is not None and not bridge.retired else [])
        sizes = {}
        for part in parts:
            for key, value in part.items():
                if isinstance(value, dict):
                    for k, v in value.items():
                        sizes[k] = sizes.get(k, 0) + v
                elif isinstance(value, str):
                    out[key] = value
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    out[key] = (max(out.get(key, 0), value) if key.endswith("_max_ms") else out.get(key, 0) + value)
        out["rx_packet_sizes"] = sizes
        out.setdefault("out_source", "model")
        out["bridge"] = "none" if bridge is None else bridge.gate.state
        out["qos"] = qos.status()
        out["pacer"] = pacermod.status()
        return out


def _transport_probe(device):
    """A read-only look at the USB transport's outbound SCO queue: (packets queued, data bytes per packet), or None
    where there is no such transport (the virtual controllers)."""
    def probe():
        sink = getattr(getattr(device, "host", None), "hci_sink", None)
        if sink is None:
            probe.miss = "no_sink"
            return None
        queue, size = getattr(sink, "sco_packets", None), getattr(sink, "sco_packet_data_size", 0)
        if queue is None:
            probe.miss = "no_queue"          # the sink is not the USB transport (or a wrapper hides the queue)
            return None
        if not size:
            probe.miss = "size_zero"         # the USB transport has no isochronous OUT configured right now
            return None
        return queue.qsize(), size
    probe.miss = None                        # why the last read found nothing (the bridge counts it: out_probe_*)
    return probe


def _emergency(call):
    from .. import policy
    return policy.is_emergency(call.number)
