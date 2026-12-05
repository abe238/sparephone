"""sparephone.macbt.sco and audio on Bumble's virtual controllers (work package 4).

The phone's SCO request, the Mac's accept or reject, the silence that follows, and everything that must make an
audio link go away again. The controllers are `TestController` (testcontroller.py), which can reject a
synchronous connection request; the legacy accept command is reported unsupported exactly as in the probe's own
virtual tests, so a real legacy-first order is covered by a stubbed-host test instead (`AcceptOrderTests`).

Nothing here opens USB or a radio, and all files go to temporary directories. Run with
mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_sco_virtual
"""
import ast
import asyncio
import dataclasses
import inspect
import os
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

import test_session_virtual as T
import testcontroller as TC

from sparephone.macbt import audio as A
from sparephone.macbt import calls as C
from sparephone.macbt import lifecycle as M
from sparephone.macbt import sco as SC

from bumble import hci
from probe import hf as probe_hf

OWNER, OTHER = T.OWNER, T.OTHER
until = T.until
F = T.F
REASON_0D = 0x0D


class ScoRig(T.Rig):
    inband = False

    async def asyncSetUp(self):
        with mock.patch.object(F, "PhoneRig", TC.make_rig):
            await super().asyncSetUp()
        # Every audio socket this rig binds lives in its own temporary directory, never the real runtime one.
        env = mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.handler = SC.ScoHandler(inband=self.inband, **self.handler_kwargs())
        self.session.sco_handler = self.handler
        supports = TC.patch_supports()
        supports.__enter__()
        self.addCleanup(supports.__exit__, None, None, None)

    # ----- helpers -----

    def handler_kwargs(self):
        return {}

    @property
    def mac_ctrl(self):
        return self.rig.ctrl_mac

    @property
    def rec(self):
        return self.handler._rec

    async def phone_link(self):
        """The phone's side of the audio link. It can appear a moment after ours, so wait for it."""
        await until(lambda: self.rig.phone.sco_links, what="the phone's side of the audio link")
        return next(iter(self.rig.phone.sco_links.values()))

    def sco_is_up(self):
        return self.rec is not None and self.rec.sco is not None

    async def ringing(self, number=OWNER):
        self.phone.ring(number)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "a ringing call")
        return self.only_call()

    async def answered(self, prepare=True):
        """Ready, a handle, a ring, ATA. Returns (handle, path)."""
        await self.ready(1)
        handle = self.handler.audio_prepare() if prepare else None
        call = await self.ringing()
        await self.session.answer(self.job(), call["path"])
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the answered call")
        return handle, call["path"]

    async def with_audio(self):
        handle, path = await self.answered()
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        return handle, path

    async def to_thread(self, fn, *args):
        return await asyncio.to_thread(fn, *args)


class RequestDecisionTests(ScoRig):
    async def test_a_pre_answer_request_is_rejected_with_reason_0d_and_the_phone_keeps_ringing(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        await self.ringing()
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        self.assertEqual(self.mac_ctrl.reject_log[0][1], REASON_0D)
        self.assertEqual(self.mac_ctrl.accept_log, [])
        self.assertEqual(self.mac_ctrl.reject_log[0][0], self.rig.phone_address)
        await asyncio.sleep(0.3)
        self.assertEqual(self.mgr.state, M.READY)                       # nobody's audio is at stake: no drop
        self.assertEqual(self.handler.drops, 0)
        self.assertEqual(self.calls()[0]["state"], "incoming")
        self.assertFalse(self.sco_is_up())

    async def test_a_request_with_no_call_at_all_is_rejected_and_never_drops_the_link(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        await asyncio.sleep(0.2)
        self.assertEqual((self.mgr.state, self.handler.drops), (M.READY, 0))

    async def test_a_request_after_ata_is_accepted_and_silence_flows(self):
        self.start()
        handle, _path = await self.with_audio()
        self.assertEqual(len(self.mac_ctrl.accept_log), 1)
        await until(lambda: self.mac_ctrl.sco_sdu_count >= 5, what="silence units")
        self.assertTrue(all(sdu == bytes(120) for sdu in self.mac_ctrl.sco_sdus))
        self.assertTrue(handle.started)
        self.assertEqual(handle.relinks, 0)      # the first link is not a relink
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertTrue(handle.attached)
        self.assertTrue(self.handler.audio_alive(handle))
        self.assertEqual(self.session.book.claims[0].sco_ups, 1)
        report = self.handler.routing_report()
        self.assertEqual((report["call_streams"], report["bad_links"], report["bad_feeders"]), (1, [], []))

    async def test_an_ata_timeout_then_a_new_handle_then_a_request_is_rejected(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        call = await self.ringing()
        self.phone.withhold_ok("ATA")
        with self.assertRaises(TimeoutError):
            await self.session.answer(self.job(), call["path"])
        self.assertEqual(self.session.book.claims[0].status, C.RELEASE_ONLY)
        fresh = self.handler.audio_prepare()                                   # the service re-prepares
        self.assertTrue(self.handler.handle_live())
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        self.assertEqual(self.mac_ctrl.accept_log, [])
        self.assertFalse(await self.to_thread(self.handler.audio_attach, fresh, {}))
        self.assertFalse(self.sco_is_up())

    async def test_a_request_with_no_live_handle_is_rejected_even_for_an_owned_call(self):
        self.start()
        await self.answered(prepare=False)
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        self.assertEqual(self.mac_ctrl.accept_log, [])
        self.assertEqual(self.mgr.state, M.READY)

    async def test_the_decision_never_queues_behind_an_acting_command(self):
        self.options = dict(T.FAST, deadlines=(("ATA", 3.0, 3.5),) + tuple(d for d in T.FAST["deadlines"] if d[0] != "ATA"))
        self.session.channel_options = dict(self.options)
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        call = await self.ringing()
        self.phone.withhold_ok("ATA")
        answer = asyncio.ensure_future(self.session.answer(self.job(), call["path"]))
        await until(lambda: self.phone.count("ATA") == 1, what="ATA sent")
        started = asyncio.get_running_loop().time()
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.accept_log, timeout=2.0, what="an accept while ATA is in flight")
        self.assertLess(asyncio.get_running_loop().time() - started, 1.5)
        self.phone.release_held_oks()
        await answer

    async def test_a_second_request_while_a_link_is_up_is_rejected_and_the_first_stays(self):
        self.start()
        await self.with_audio()
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject of the second request")
        await asyncio.sleep(0.2)
        self.assertTrue(self.sco_is_up())
        self.assertEqual(len(self.mac_ctrl.accept_log), 1)
        self.assertEqual(self.mgr.state, M.READY)

    async def test_a_phone_that_cycles_the_audio_link_gets_two_ups_then_a_reject(self):
        self.start()
        await self.with_audio()
        for expected_ups in (2, 3):
            link = (await self.phone_link())
            await link.disconnect()
            await until(lambda: not self.sco_is_up(), what="the link to go down")
            self.rig.esco_request()
            if expected_ups == 2:
                await until(self.sco_is_up, what="the second link-up")
        await until(lambda: self.mac_ctrl.reject_log, what="the third request to be rejected")
        self.assertEqual(self.session.book.claims[0].sco_ups, 2)
        self.assertFalse(self.sco_is_up())
        self.assertEqual(self.mgr.state, M.READY)          # an owned call's request is only refused

    async def test_a_dial_claim_gets_audio_for_the_outgoing_call(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "dialing", "the dialing call")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link for our own dial")
        self.assertEqual(self.mac_ctrl.reject_log, [])
        self.assertEqual(handle.relinks, 0)      # the first link is not a relink


    async def test_a_failed_setup_after_an_accept_does_not_block_the_phones_retry(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        call = await self.ringing()
        await self.session.answer(self.job(), call["path"])
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the answered call")
        self.mac_ctrl.fail_setup_status = 0x10
        self.rig.esco_request()
        await until(lambda: self.handler.link_failures == 1, what="the failed setup")
        self.assertIsNone(self.rec.accepting_until)
        self.rig.esco_request()                                   # the phone retries at once
        await until(self.sco_is_up, what="the retried audio link")
        self.assertEqual(len(self.mac_ctrl.accept_log), 2)
        self.assertEqual(self.mac_ctrl.reject_log, [])
        self.assertEqual(handle.relinks, 0)      # the first link is not a relink

    async def test_an_expired_pending_accept_does_not_make_a_surprise_link_expected(self):
        self.start()
        await self.answered()                                     # an owned active call: nothing else would object
        rec = self.rec
        rec.accepting_until = self.link.now() - 1.0               # an accept the controller never completed
        sco = types.SimpleNamespace(acl_connection=self.link.connection, handle=0x99, on=lambda *a: None,
                                    EVENT_DISCONNECTION="disconnection", sink=None, disconnect=mock.AsyncMock())
        self.handler._on_sco_up(rec, sco)
        self.assertEqual(self.handler.unexpected_links, 1)
        self.assertIsNone(rec.sco)
        self.assertEqual(self.handler.status()["refused_after_call_end"], 0)       # a different refusal: not counted here


    async def test_a_link_that_comes_up_after_the_call_list_changed_is_refused(self):
        self.start()
        await self.answered()
        self.handler._rec.accepting_until = self.link.now() + 10      # an accept went out earlier
        self.phone.remote_hangup()
        await self.wait_calls(lambda cs: cs == [], "an empty call list")
        sco = types.SimpleNamespace(acl_connection=self.link.connection, handle=0x99, on=lambda *a: None,
                                    EVENT_DISCONNECTION="disconnection", sink=None, disconnect=mock.AsyncMock())
        self.handler._on_sco_up(self.rec, sco)
        self.assertEqual(self.handler.unexpected_links, 1)
        self.assertIsNone(self.rec.sco)
        self.assertFalse(self.rec.intruders)                          # a violation, not an intruder kind
        # Hardware 2026-11-29: the phone reopens the audio link at once when the far side ends the call. That refusal is
        # its own named, counted event in status, besides the general count.
        self.assertEqual(self.handler.status()["refused_after_call_end"], 1)

    async def test_a_refused_link_for_a_phone_call_hands_the_call_back(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        self.phone.start_outgoing_on_handset(OTHER)
        await self.wait_calls(lambda cs: len(cs) == 1, "the handset call")
        self.rec or self.handler._adopt(self.link)
        self.rec.accepting_until = self.link.now() + 10
        self.rig.listen()
        sco = types.SimpleNamespace(acl_connection=self.link.connection, handle=0x99, on=lambda *a: None,
                                    EVENT_DISCONNECTION="disconnection", sink=None, disconnect=mock.AsyncMock())
        self.handler._on_sco_up(self.rec, sco)
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        sco.disconnect.assert_awaited()
        self.assertEqual(self.handler.drops, 1)

class DropSurvivorTests(ScoRig):
    """D1: an agent's outgoing call that survived a link drop is ended, even when the phone asks for audio first."""

    async def _active_dial_then_drop(self):
        await self.ready(1)
        self.handler.audio_prepare()
        await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "dialing", "a dialing call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs and cs[0]["state"] == "active", "an active call")
        self.rig.initial_calls = list(self.phone.calls)
        old = self.session.link
        self.rig.listen()
        await self.rig.drop_link()
        return old

    async def test_a_request_during_the_reconnect_is_rejected_without_a_drop_and_the_call_is_ended_once(self):
        self.start()
        old = await self._active_dial_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        self.rig.esco_request()                     # as early as the phone can: before SLC or before the first CLCC
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        await self.ready(2)
        await asyncio.sleep(0.5)
        self.assertEqual(self.handler.drops, 0)
        self.assertNotIn(M.HOLD_OFF, list(self.mgr.history))
        self.assertEqual(self.mgr.status()["hf_drops_for_foreign_audio"], 0)
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        self.assertEqual(self.mac_ctrl.accept_log, [])

    async def _answered_then_drop(self):
        await self.answered()
        self.rig.initial_calls = list(self.phone.calls)
        old = self.session.link
        self.rig.listen()
        await self.rig.drop_link()
        return old

    async def test_an_answered_call_is_ended_once_when_the_phone_asks_for_audio_during_the_reconnect(self):
        self.start()
        old = await self._answered_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        self.rig.esco_request()                     # as early as the phone can: before SLC or before the first CLCC
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        await self.ready(2)
        await asyncio.sleep(0.5)
        self.assertEqual(self.handler.drops, 0)
        self.assertNotIn(M.HOLD_OFF, list(self.mgr.history))
        self.assertEqual(self.phone.count("AT+CHUP"), 1)

    async def _end_once_then_request(self, delay):
        """H1 (hardware session): the phone asks to open audio for the call the end-once AT+CHUP just ended, before
        the ended call is only a ghost in the tracker (the list no longer shows it)."""
        self.start()
        old = await self._answered_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        await until(lambda: any(not c.listed for c in self.session.link.tracker.calls()), what="the ghost of the call")
        if delay:
            await asyncio.sleep(delay)
        busy = mock.AsyncMock(return_value=None)        # the channel is busy with a read: the snapshot decides
        with mock.patch.object(T.S.Link, "fresh_calls", busy):
            self.rig.esco_request()
            await asyncio.sleep(0.6)
        self.assertEqual(self.handler.drops, 0)
        self.assertNotIn(M.HOLD_OFF, list(self.mgr.history))
        self.assertEqual(self.mgr.state, M.READY)
        self.assertEqual(self.phone.calls, [])
        self.assertEqual(self.phone.count("AT+CHUP"), 1)
        self.assertEqual(self.mac_ctrl.accept_log, [])
        self.assertEqual([reason for _addr, reason in self.mac_ctrl.reject_log], [REASON_0D])    # rejected, not lost

    async def test_audio_asked_right_after_the_end_once_hangup_is_refused_without_a_drop(self):
        await self._end_once_then_request(0.0)

    async def test_audio_asked_a_tenth_of_a_second_after_the_end_once_hangup_is_refused_without_a_drop(self):
        await self._end_once_then_request(0.1)

    async def test_audio_asked_for_a_handset_call_just_after_the_end_once_hangup_still_drops_the_link(self):
        """The control for H1: the excuse covers the call we ended, never a call a person starts next."""
        self.start()
        old = await self._answered_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        self.phone.start_outgoing_on_handset(OTHER)
        await self.wait_calls(lambda cs: any(c["state"] == "dialing" for c in cs), "the handset call")
        self.rig.esco_request()
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.handler.drops, 1)

    async def _handset_call_before_the_list_shows_it(self, wait_ghost_gone):
        """Review B2: the channel is busy (the phone withholds the OK of a call list read), a person starts a call
        on the handset (callsetup=2) and the phone asks for audio before any list shows it. The excuse for our own
        hang-up must not swallow that request."""
        self.start()
        old = await self._answered_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        link = self.session.link
        await until(lambda: not link.chup_inflight and link.channel.idle, what="our hang-up answered, channel idle")
        if wait_ghost_gone:
            await until(lambda: not link.tracker.calls(), what="no tracked call")
        before = self.phone.count("AT+CLCC")
        self.phone.withhold_ok("AT+CLCC", 1)
        self.phone.start_outgoing_on_handset(OTHER)
        await until(lambda: self.phone.count("AT+CLCC") > before and not link.channel.idle, what="a list read, OK held")
        self.rig.esco_request()
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.handler.drops, 1)
        self.assertEqual(self.mac_ctrl.accept_log, [])

    async def test_a_handset_call_before_the_list_shows_it_still_drops_the_link_with_our_ghost(self):
        await self._handset_call_before_the_list_shows_it(False)

    async def test_a_handset_call_before_the_list_shows_it_still_drops_the_link_with_no_ghost(self):
        await self._handset_call_before_the_list_shows_it(True)

    async def test_an_answered_call_is_ours_between_the_first_call_list_and_the_hang_up(self):
        # The hardware order: the call list is read, then 0.8 s later the phone asks for audio. The hang-up has been
        # decided but not yet written (held here), and that gap must not drop the link.
        gate = asyncio.Event()

        async def held(link, record):
            await gate.wait()

        self.start()
        with mock.patch.object(T.S.Link, "_end_dropped_call", held):
            old = await self._answered_then_drop()
            await until(lambda: self.session.link is not old and self.session.link is not None
                        and self.session.link.after_slc_done, what="the first call list of the new link")
            calls = self.session.link.tracker.calls(listed_only=True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(C.categorize(calls[0], calls, self.session.book, self.session.link.now())[0],
                             C.CLAIM_END_ONLY)
            self.rig.esco_request()
            await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
            await asyncio.sleep(0.4)
            self.assertEqual((self.handler.drops, self.mgr.state), (0, M.READY))
            self.assertNotIn(M.HOLD_OFF, list(self.mgr.history))
            gate.set()

    async def test_an_end_only_claim_is_ours_before_the_first_call_list_of_the_new_epoch(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        link = self.link
        book = link.book
        book.losses.append(C.LossRecord("outgoing", OWNER, True, link.now(), 1e9))
        link.after_slc_done = False                       # the window: SLC is up, no AT+CLCC applied yet
        link.tracker.new_epoch()
        link.tracker.note_indicators(call=1)
        with mock.patch.object(type(link), "fresh_calls", mock.AsyncMock(return_value=None)):
            self.rig.esco_request()
            await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
            await asyncio.sleep(0.3)
        self.assertEqual((self.handler.drops, self.mgr.state), (0, M.READY))


class ForeignAudioTests(ScoRig):
    async def test_a_request_for_a_live_call_nobody_claimed_rejects_then_drops_the_link_into_hold_off(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        self.phone.start_outgoing_on_handset(OTHER)
        await self.wait_calls(lambda cs: len(cs) == 1, "the handset call")
        self.rig.listen()
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        self.assertEqual(self.mac_ctrl.reject_log[0][1], REASON_0D)
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.mgr.status()["hf_drops_for_foreign_audio"], 1)
        self.assertEqual(self.handler.drops, 1)
        self.assertIn(M.HOLD_OFF_FIRST, self.delays)
        self.assertEqual(self.mac_ctrl.accept_log, [])
        await self.ready(2)                                                        # and the link comes back

    async def test_a_preexisting_active_call_is_foreign_too(self):
        self.rig.initial_calls = [F.CI(index=1, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=T.hfp_voice(),
                                       multi_party=T.hfp_not_conf(), number=OTHER, type=145)]
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        self.rig.listen()
        self.rig.esco_request()
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.mac_ctrl.accept_log, [])

    async def test_the_indicators_alone_can_show_a_live_call_the_list_has_not_caught_up_with(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        link = self.link
        link.tracker.note_indicators(call=1)                  # a +CIEV arrived; the next CLCC has not yet
        with mock.patch.object(type(link), "fresh_calls", mock.AsyncMock(return_value=None)):
            self.rig.listen()
            self.rig.esco_request()
            await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")

    async def test_a_reject_that_fails_is_treated_the_same_way(self):
        real = self.rig.mac.send_async_command

        async def spy(command, check_status=True):
            if type(command).__name__ == "HCI_Reject_Synchronous_Connection_Request_Command":
                raise RuntimeError("12065550100")
            return await real(command, check_status)

        self.rig.mac.send_async_command = spy
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        await self.ringing()
        self.rig.listen()
        self.rig.esco_request()
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.handler.reject_failures, 1)
        self.assertFalse(any("12065550100" in line for line in self.catcher.lines))

    async def test_a_second_live_call_during_ours_disconnects_the_audio_and_hands_the_call_back(self):
        self.start()
        await self.with_audio()
        sco_handle, acl_handle = self.rec.sco.handle, self.link.connection.handle
        states = []
        real = self.mac_ctrl.on_hci_disconnect_command
        self.mac_ctrl.on_hci_disconnect_command = lambda c: states.append(self.mgr.state) or real(c)
        self.rig.listen()
        self.phone.start_outgoing_on_handset(OTHER)
        await until(lambda: self.mac_ctrl.disconnect_log, what="the audio link disconnect")
        self.assertEqual(self.mac_ctrl.disconnect_log[0], sco_handle)       # the audio link, not the ACL, goes first
        self.assertEqual(states[0], M.READY)                                # by the running invariant, not teardown
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.mgr.status()["hf_drops_for_foreign_audio"], 1)
        self.assertIn(acl_handle, self.mac_ctrl.disconnect_log[1:])

    async def test_a_waiting_call_is_not_a_violation(self):
        self.start()
        await self.with_audio()
        self.phone._add(F.DIR_IN, F.ST.WAITING, OTHER)
        self.phone.sync()
        await self.wait_calls(lambda cs: len(cs) == 2, "the waiting call")
        await asyncio.sleep(0.5)
        self.assertTrue(self.sco_is_up())
        self.assertEqual((self.mac_ctrl.disconnect_log, self.handler.violations), ([], 0))

    async def test_the_claimed_call_ending_disconnects_the_audio_link(self):
        self.start()
        await self.with_audio()
        self.phone.remote_hangup()
        await until(lambda: not self.sco_is_up(), what="the audio link to go")
        self.assertEqual(self.mgr.state, M.READY)

    async def test_a_claim_that_becomes_release_only_disconnects_the_audio_link(self):
        self.start()
        await self.with_audio()
        self.session.book.release_only(self.session.book.claims[0])
        self.link.request_refresh()
        await until(lambda: not self.sco_is_up(), what="the audio link to go")
        self.assertEqual(self.handler.violations, 1)
        self.assertEqual(self.mgr.state, M.READY)

    async def test_a_link_that_will_not_disconnect_is_a_guard_trip(self):
        self.start()
        await self.with_audio()
        link = self.rec.sco

        async def stuck(*_a, **_k):
            await asyncio.sleep(60)

        self.handler.sco_disconnect_timeout = 0.2
        with mock.patch.object(type(link), "disconnect", stuck):
            self.rig.listen()
            self.phone.remote_hangup()
            await until(lambda: self.mgr.status()["guard_trips_hour"] == 1, what="a guard trip")


class AttachAndSenderTests(ScoRig):
    async def test_attach_needs_a_running_sender_and_an_allowed_claim(self):
        self.start()
        handle, _ = await self.with_audio()
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        good = self.handler._pub
        for field in ("sender_running", "claim_ok", "sco_up", "ready"):
            with self.subTest(field=field):
                self.handler._pub = dataclasses.replace(good, **{field: False})
                self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.handler._pub = good
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.rec.sender.stop()
        self.handler._publish()
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))

    async def test_an_emergency_number_never_has_audio_allowed(self):
        self.start()
        handle, _ = await self.with_audio()
        with mock.patch("sparephone.policy.is_emergency", return_value=True):
            self.handler._publish()
        self.assertFalse(self.handler._pub.claim_ok)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))

    async def test_the_sender_stops_when_the_phone_drops_the_audio_link(self):
        self.start()
        await self.with_audio()
        await until(lambda: self.mac_ctrl.sco_sdu_count >= 3, what="silence")
        sender = self.rec.sender
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertFalse(sender.running)
        count = self.mac_ctrl.sco_sdu_count
        await asyncio.sleep(0.3)
        self.assertEqual(self.mac_ctrl.sco_sdu_count, count)           # nothing is sent to a dead handle


class InbandTests(ScoRig):
    inband = True

    async def test_with_the_fallback_on_a_ringing_call_gets_silence_and_a_live_unclaimed_call_ends_it(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        await self.ringing()
        self.rig.esco_request()
        await until(self.sco_is_up, what="the in-band ring audio")
        self.assertEqual(self.mac_ctrl.reject_log, [])
        await asyncio.sleep(0.3)
        self.assertTrue(self.sco_is_up())                              # still ringing: allowed
        self.rig.listen()
        sco_handle = self.rec.sco.handle
        states = []
        real = self.mac_ctrl.on_hci_disconnect_command
        self.mac_ctrl.on_hci_disconnect_command = lambda c: states.append(self.mgr.state) or real(c)
        self.phone.answer_on_handset()                                  # a person picked it up: not ours
        await until(lambda: self.mac_ctrl.disconnect_log, what="the audio link disconnect")
        self.assertEqual(self.mac_ctrl.disconnect_log[0], sco_handle)
        self.assertEqual(states[0], M.READY)
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")

    async def test_the_fallback_still_needs_a_ring_time_handle(self):
        self.start()
        await self.ready(1)
        await self.ringing()
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        self.assertEqual(self.mac_ctrl.accept_log, [])

    async def test_the_fallback_is_off_by_default(self):
        self.assertFalse(SC.ScoHandler().inband)

    async def test_ring_audio_comes_up_at_most_twice_for_one_ringing_call(self):
        self.start()
        await self.ready(1)
        self.handler.audio_prepare()
        await self.ringing()
        for _ in range(2):
            self.rig.esco_request()
            await until(self.sco_is_up, what="the in-band ring audio")
            await (await self.phone_link()).disconnect()
            await until(lambda: not self.sco_is_up(), what="the link to go")
        self.rig.esco_request()                                          # the third ring-time request
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        await asyncio.sleep(0.2)
        self.assertFalse(self.sco_is_up())
        self.assertEqual((self.handler.link_ups, len(self.mac_ctrl.accept_log)), (2, 2))
        self.assertEqual((self.mgr.state, self.handler.drops), (M.READY, 0))


class AudioStopTests(ScoRig):
    async def test_a_stopped_handle_keeps_a_confirmed_link_silent_until_the_call_is_gone(self):
        self.start()
        handle, _ = await self.with_audio()
        await until(lambda: self.mac_ctrl.sco_sdu_count >= 3, what="silence")
        await self.to_thread(self.handler.audio_stop, handle)
        self.assertTrue(handle.stopped)
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertTrue(self.sco_is_up())
        before = self.mac_ctrl.sco_sdu_count
        await until(lambda: self.mac_ctrl.sco_sdu_count >= before + 3, what="silence continues")
        self.assertEqual(self.handler.routing_report()["bad_links"], [])      # a kept-silent link is not a bad link
        self.phone.remote_hangup()
        await until(lambda: not self.sco_is_up(), what="the link to go with the call")

    async def test_a_stopped_handle_disconnects_a_release_only_claim(self):
        self.start()
        handle, _ = await self.with_audio()
        with mock.patch.object(self.handler, "_on_calls", lambda *a, **k: None):     # the invariant stays out of it
            self.session.book.release_only(self.session.book.claims[0])
            await self.to_thread(self.handler.audio_stop, handle)                     # returns once the link is gone
            self.assertFalse(self.sco_is_up())
        self.assertTrue(self.mac_ctrl.disconnect_log)
        self.assertEqual(self.handler.violations, 0)

    async def test_an_unconfirmed_answer_claim_becomes_release_only_when_audio_stops(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        call = await self.ringing()
        self.phone.withhold_ok("ATA")
        self.session.channel_options["deadlines"] = (("ATA", 3.0, 3.5),) + tuple(
            d for d in T.FAST["deadlines"] if d[0] != "ATA")
        answer = asyncio.ensure_future(self.session.answer(self.job(), call["path"]))
        await until(lambda: self.phone.count("ATA") == 1, what="ATA sent")
        self.assertEqual(self.session.book.claims[0].status, C.IN_FLIGHT)
        await self.to_thread(self.handler.audio_stop, handle)
        self.assertEqual(self.session.book.claims[0].status, C.RELEASE_ONLY)
        self.phone.release_held_oks()
        await answer

    async def test_audio_stop_from_the_loop_thread_does_not_deadlock(self):
        self.start()
        handle, _ = await self.with_audio()
        self.handler.audio_stop(handle)                      # called on the loop thread itself
        self.assertTrue(handle.stopped)
        await asyncio.sleep(0.1)
        self.assertTrue(self.sco_is_up())                    # a confirmed call keeps its silent link

    async def test_a_usb_fault_kills_every_handle(self):
        self.start()
        handle, _ = await self.with_audio()
        self.assertTrue(self.handler.audio_alive(handle))
        self.handler.note_usb_fault()
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertFalse(self.handler.audio_attach(handle, {}))
        self.assertFalse(self.handler.handle_live())


class LinkLifecycleTests(ScoRig):
    async def test_a_dead_sender_makes_the_handle_not_alive_and_a_new_link_up_does_not_revive_it(self):
        # Changed on purpose by work package 1: a new link used to clear the
        # loss of the old one (sender_dead = False), so a drop and a re-open inside one poll erased it. The loss now
        # latches on the claim; the replacement link is accepted but stays silent and the handle stays dead.
        self.start()
        handle, _ = await self.with_audio()
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        link = (await self.phone_link())
        await link.disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.rig.esco_request()
        await until(self.sco_is_up, what="the link again")
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertEqual(handle.relinks, 1)

    async def test_the_audio_link_going_down_with_the_call_does_not_make_the_handle_dead(self):
        """After a normal hang-up the link goes down before the service's next call-list read: not a failure."""
        self.start()
        handle, _ = await self.with_audio()
        self.phone.remote_hangup()
        await until(lambda: not self.sco_is_up(), what="the link to go with the call")
        await until(lambda: self.session.tracker.call_ind == 0, what="the call indicator to clear")
        self.assertTrue(self.handler.audio_alive(handle))

    async def test_the_audio_link_going_down_during_our_own_hangup_does_not_make_the_handle_dead(self):
        self.start()
        handle, path = await self.with_audio()
        await self.session.hangup(self.job(), path)
        self.session.tracker.call_ind = 1                   # the indicator has not caught up: the CHUP alone explains it
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertTrue(self.handler.audio_alive(handle))

    async def test_the_audio_link_going_down_while_the_call_is_up_is_still_dead(self):
        self.start()
        handle, _ = await self.with_audio()
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertNotEqual(self.session.tracker.call_ind, 0)
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_an_old_hangup_does_not_excuse_a_later_audio_failure(self):
        self.start()
        handle, _ = await self.with_audio()
        self.link.chup_at = self.link.now() - 600.0
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_a_call_we_just_hung_up_is_not_kept_as_a_ghost_in_the_snapshot(self):
        """The service's decline retry read the ghost, hung up again and logged CallGone after a good decline."""
        self.start()
        await self.ready(1)
        await self.ringing()
        tracker = self.session.tracker
        tracker.apply_clcc([], call=0, callsetup=0)             # the phone dropped it: one round as a ghost
        self.assertTrue(tracker.calls() and not tracker.calls()[0].listed)
        self.link.publish(True, fresh=True)
        self.assertEqual(len(self.session.snapshot_state()[0].calls), 1, "a ghost is kept when we sent nothing")
        self.link.chup_at, self.link.chup_serials = self.link.now(), frozenset({tracker.calls()[0].serial})
        self.link.publish(True, fresh=True)
        self.assertEqual(self.session.snapshot_state()[0].calls, ())

    def refuse_chup(self):
        self.phone._on_chup = self.phone.send_error            # the phone answers ERROR and keeps the call

    async def test_a_refused_hangup_does_not_excuse_a_dead_audio_link(self):
        self.start()
        handle, path = await self.with_audio()
        self.refuse_chup()
        with self.assertRaises(C.HangupRefused):
            await self.session.hangup(self.job(), path)
        self.assertIsNone(self.link.chup_at)
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertTrue(self.phone.calls)                   # the call is still up
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_a_refused_hangup_keeps_the_ghost_of_a_call_that_flickers_out_of_one_list(self):
        self.start()
        handle, path = await self.with_audio()
        self.refuse_chup()
        with self.assertRaises(C.HangupRefused):
            await self.session.hangup(self.job(), path)
        tracker = self.session.tracker
        tracker.apply_clcc([], call=0, callsetup=0)             # one list without the call
        self.assertTrue(tracker.calls() and not tracker.calls()[0].listed)
        self.link.publish(True, fresh=True)
        shown = self.session.snapshot_state()[0].calls
        self.assertEqual([c["path"] for c in shown], [path], "the ghost must stay after a refused CHUP")

    async def test_an_accepted_hangup_of_one_call_does_not_drop_the_ghost_of_a_new_call(self):
        # The early ghost drop is for the targeted call only: a new call that flickers out of one list is kept.
        self.start()
        handle, path = await self.with_audio()
        await self.session.hangup(self.job(), path)
        await until(lambda: not self.session.tracker.calls(listed_only=True), what="the first call to leave the list")
        self.phone.ring(OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "the new call")
        new = self.session.tracker.calls(listed_only=True)[0]
        self.assertLess(self.link.now() - self.link.chup_at, 3.0)
        self.session.tracker.apply_clcc([], call=0, callsetup=0)
        self.link.publish(True, fresh=True)
        self.assertEqual([c["path"] for c in self.session.snapshot_state()[0].calls], [new.path])

    async def test_a_new_call_within_the_window_of_an_accepted_hangup_is_not_excused(self):

        self.start()
        handle, path = await self.with_audio()
        await self.session.hangup(self.job(), path)
        self.assertIsNotNone(self.link.chup_at)
        await until(lambda: not self.session.tracker.calls(listed_only=True), what="the call to leave the list")
        self.phone.ring(OWNER)                              # a different call, still inside the 5 s window
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "incoming", "the new ringing call")
        self.session.tracker.call_ind = 1                   # as if it were up
        handle.sender_dead, handle.dead_at = True, self.link.now()
        self.assertNotIn(self.session.tracker.calls(listed_only=True)[0].serial, self.link.chup_serials)
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_indicators_that_say_no_call_do_not_excuse_a_dead_link_while_the_list_shows_the_call(self):
        self.start()
        handle, _ = await self.with_audio()
        self.session.tracker.call_ind, self.session.tracker.callsetup_ind = 0, 0     # the phone's +CIEV claim
        self.assertTrue(self.session.tracker.calls(listed_only=True))                # CLCC still lists it
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_a_handle_survives_an_epoch_that_had_no_audio(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        await self.drop_and_return(2)
        self.assertTrue(self.handler.audio_alive(handle))
        self.assertTrue(self.handler.handle_live())

    async def test_shutdown_disconnects_the_audio_link_before_the_acl(self):
        self.start()
        await self.with_audio()
        order = []
        sco, acl = self.rec.sco, self.link.connection
        real_sco, real_acl = type(sco).disconnect, type(acl).disconnect

        async def sco_disc(link, *a, **k):
            order.append("sco")
            return await real_sco(link, *a, **k)

        async def acl_disc(conn, *a, **k):
            order.append("acl")
            return await real_acl(conn, *a, **k)

        with mock.patch.object(type(sco), "disconnect", sco_disc), mock.patch.object(type(acl), "disconnect", acl_disc):
            await self.mgr.shutdown()
        self.assertEqual(order[:2], ["sco", "acl"])
        self.assertIsNone(self.handler._rec)

    async def test_no_streams_is_reported_only_after_fifteen_seconds_of_an_active_claimed_call_without_audio(self):
        self.start()
        await self.answered()
        report = self.handler.routing_report()
        self.assertFalse(report["no_streams"])
        self.assertEqual(report["call_streams"], 0)
        with mock.patch.object(self.handler, "_now", lambda: self.handler._pub.active_since + 14.5):
            self.assertFalse(self.handler.routing_report()["no_streams"])   # the phone has taken over 5 s to ask
        with mock.patch.object(self.handler, "_now", lambda: self.handler._pub.active_since + 15.5):
            self.assertTrue(self.handler.routing_report()["no_streams"])
        self.rig.esco_request()
        await until(self.sco_is_up, what="the link")
        with mock.patch.object(self.handler, "_now", lambda: self.handler._pub.active_since + 18):
            self.assertFalse(self.handler.routing_report()["no_streams"])

    async def test_a_request_before_ready_is_rejected(self):
        # a request that arrives while the session is still setting up: no call is tracked, nothing to drop
        self.start()
        await self.ready(1)
        link = self.link
        self.handler.audio_prepare()
        link.ready = False
        self.rig.esco_request()
        await until(lambda: self.mac_ctrl.reject_log, what="the reject command")
        self.assertEqual(self.mac_ctrl.accept_log, [])
        link.ready = True


class SecondRoundScoTests(ScoRig):
    """Review round 2: the excuse for our own hang-up, the end-only window, the attach race."""

    async def _answered_then_drop(self):
        await self.answered()
        self.rig.initial_calls = list(self.phone.calls)
        old = self.session.link
        self.rig.listen()
        await self.rig.drop_link()
        return old

    async def _after_the_end_once_hangup(self):
        """Our end-once AT+CHUP is written and answered, the call is gone from the tracker, the channel is idle."""
        self.start()
        old = await self._answered_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        link = self.session.link
        await until(lambda: not link.chup_inflight and link.channel.idle, what="our hang-up answered, channel idle")
        await until(lambda: not link.tracker.calls(), what="no tracked call")
        self.assertTrue(link.hangup_window())              # inside the 3 s: this is the case the excuse once swallowed
        self.assertFalse(link.audio_excuse)                # ... but the list that dropped our call ended the excuse
        return link

    async def _a_person_call_while_a_list_read_is_held(self, act):
        link = await self._after_the_end_once_hangup()
        before = self.phone.count("AT+CLCC")
        self.phone.withhold_ok("AT+CLCC", 1)
        act()
        await until(lambda: self.phone.count("AT+CLCC") > before and not link.channel.idle, what="a list read, OK held")
        self.rig.esco_request()
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.handler.drops, 1)
        self.assertEqual(self.mac_ctrl.accept_log, [])
        self.assertEqual([reason for _addr, reason in self.mac_ctrl.reject_log], [REASON_0D])

    async def _a_person_call_while_our_ghost_is_still_tracked(self, act):
        """The excuse is still armed (the list that made our call a ghost does not end it): only the ring, the setup or the
        call indicator coming back can, and without those hooks the ghost of our call would excuse this request."""
        self.start()
        old = await self._answered_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        link = self.session.link
        await until(lambda: any(not c.listed for c in link.tracker.calls()), what="the ghost of our call")
        self.phone.withhold_ok("AT+CLCC", 1)           # the next list read stays unanswered: the ghost stays
        before = self.phone.count("AT+CLCC")
        self.assertTrue(link.audio_excuse)
        act()
        await until(lambda: self.phone.count("AT+CLCC") > before and not link.channel.idle, what="a list read, OK held")
        self.assertTrue(any(not c.listed for c in link.tracker.calls()))
        self.rig.esco_request()
        await until(lambda: M.HOLD_OFF in list(self.mgr.history), what="HOLD_OFF")
        self.assertEqual(self.handler.drops, 1)
        self.assertEqual([reason for _addr, reason in self.mac_ctrl.reject_log], [REASON_0D])

    async def test_an_incoming_call_answered_by_hand_beside_our_ghost_still_drops_the_link(self):
        def ring_then_answer():
            self.phone.ring(OTHER)
            self.phone.answer_on_handset()
        await self._a_person_call_while_our_ghost_is_still_tracked(ring_then_answer)

    async def test_a_handset_call_already_active_beside_our_ghost_still_drops_the_link(self):
        def active():
            self.phone.start_outgoing_on_handset(OTHER)
            self.phone.remote_answers()
        await self._a_person_call_while_our_ghost_is_still_tracked(active)

    async def test_an_incoming_call_a_person_answers_just_after_our_hangup_still_drops_the_link(self):
        """Codex 5 / Agy 2: call=1, callsetup=0 with an empty tracker was excused for 3 s after our hang-up."""
        def ring_then_answer():
            self.phone.ring(OTHER)
            self.phone.answer_on_handset()
        await self._a_person_call_while_a_list_read_is_held(ring_then_answer)

    async def test_a_handset_call_already_active_just_after_our_hangup_still_drops_the_link(self):
        def active():
            self.phone.start_outgoing_on_handset(OTHER)
            self.phone.remote_answers()
        await self._a_person_call_while_a_list_read_is_held(active)

    async def test_the_end_once_hangup_followed_by_the_phones_audio_request_is_still_rejected_without_a_drop(self):
        """The same-as-before row seen twice on hardware: a request 0.1 s after our AT+CHUP is rejected, never dropped."""
        link = await self._after_the_end_once_hangup()
        busy = mock.AsyncMock(return_value=None)
        with mock.patch.object(T.S.Link, "fresh_calls", busy):
            self.rig.esco_request()
            await until(lambda: self.mac_ctrl.reject_log, what="the reject")
            await asyncio.sleep(0.4)
        self.assertEqual((self.handler.drops, self.mgr.state), (0, M.READY))
        self.assertNotIn(M.HOLD_OFF, list(self.mgr.history))

    async def test_the_first_audio_request_after_our_hangup_consumes_the_excuse(self):
        """Verifier S1: the real request path (ScoHandler._decide) must end the excuse; only _foreign_now was pinned."""
        self.start()
        old = await self._answered_then_drop()
        await until(lambda: self.session.link is not old and self.session.link is not None
                    and self.rig.phone.connections, what="the new connection")
        await until(lambda: self.phone.count("AT+CHUP") == 1, what="the one AT+CHUP")
        link = self.session.link
        await until(lambda: any(not c.listed for c in link.tracker.calls()), what="the ghost of the call")
        self.assertTrue(link.audio_excuse)
        busy = mock.AsyncMock(return_value=None)
        with mock.patch.object(T.S.Link, "fresh_calls", busy):
            self.rig.esco_request()
            await until(lambda: self.mac_ctrl.reject_log, what="the reject")
        self.assertEqual(self.handler.drops, 0)
        self.assertFalse(link.audio_excuse)

    def test_a_new_ring_ends_the_excuse(self):
        """Verifier S2: Link._hf_ring ends the excuse (the callsetup hook is a second, later cover)."""
        ends, refreshes = [], []
        stub = types.SimpleNamespace(end_excuse=lambda: ends.append(1), request_refresh=lambda: refreshes.append(1))
        T.S.Link._hf_ring(stub)
        self.assertEqual((ends, refreshes), ([1], [1]))

    def test_a_claim_follows_its_call_through_link_apply_clcc(self):
        """Verifier S3: the call site of book.rebind. A released answer claim whose call's number drops out of one list
        must end up on the new serial (not only by the 20 s number memory)."""
        tracker = C.CallTracker(serial_source=iter(range(1, 50)).__next__)
        book = C.ClaimBook()
        ind = {1: 0, 2: 1, 3: 0}                       # CALL, CALL_SETUP, CALL_HELD as the phone reports them
        stub = types.SimpleNamespace(
            hf=types.SimpleNamespace(indicator=lambda kind: {T.S.hfp.AgIndicator.CALL: 0, T.S.hfp.AgIndicator.CALL_SETUP: 1,
                                                             T.S.hfp.AgIndicator.CALL_HELD: 0}[kind]),
            tracker=tracker, book=book, now=lambda: 100.0, publish=lambda *a, **k: None,
            session=types.SimpleNamespace(wall=lambda: 1e9), chup_serials=frozenset(), end_excuse=lambda: None,
            indicators=lambda: (0, 1, 0), spawn=lambda c: c.close(), clcc_listeners=[], last_rows=(), after_slc_done=False)
        from sparephone.macbt import at
        row = lambda n: at.parse_clcc([b"1", b"1", b"4", b"0", b"0"] + ([n.encode(), b"128"] if n else []))
        T.S.Link.apply_clcc(stub, [row(OWNER)])
        call = [c for c in tracker.calls() if c.listed][0]
        claim = book.add_answer(call, 100.0)
        book.release_only(claim)
        T.S.Link.apply_clcc(stub, [row("")])
        new = [c for c in tracker.calls() if c.listed][0]
        self.assertNotEqual(new.serial, call.serial)
        self.assertEqual(claim.serial, new.serial)

    # ----- the excuse as a table (a stand-in link: the predicate reads only these things) -----

    def excuse_link(self, *, calls=(), call_ind=0, callsetup_ind=0, serials=(7,), armed=True, window=True):
        tracker = types.SimpleNamespace(call_ind=call_ind, callsetup_ind=callsetup_ind, calls=lambda **kw: tuple(calls))
        ends = []
        link = types.SimpleNamespace(audio_excuse=armed, hangup_window=lambda: window, chup_serials=frozenset(serials),
                                     tracker=tracker, end_excuse=lambda: ends.append(1), ends=ends,
                                     book=C.ClaimBook(), now=lambda: 100.0)
        return link

    @staticmethod
    def call(serial, state, direction="outgoing", number=OWNER):
        return C.Call(serial, C.path_for(serial), 1, state, number, direction, False, True)

    def test_the_excuse_table(self):
        excused = SC.ScoHandler._our_hangup_window
        ours = self.call(7, "active")
        other = self.call(8, "active")
        table = [
            ("our ghost, indicators lag", dict(calls=[ours], call_ind=1), True),
            ("our call and nothing else, indicators idle", dict(calls=[ours]), True),
            ("an empty tracker and call=0", dict(), True),
            ("an empty tracker and call=1: a call the list has not shown (a person's answer)", dict(call_ind=1), False),
            ("another live call", dict(calls=[ours, other], call_ind=1), False),
            ("callsetup=2 and no dialing call of ours", dict(calls=[ours], callsetup_ind=2), False),
            ("callsetup=2 and our dialing call", dict(calls=[self.call(7, "dialing")], callsetup_ind=2), True),
            ("callsetup=2 and only the ghost of our dialing call (a person's new call)",
             dict(calls=[dataclasses.replace(self.call(7, "dialing"), listed=False)], callsetup_ind=2), False),
            ("callsetup=1 and no ringing call of ours (a new ring)", dict(callsetup_ind=1), False),
            ("callsetup=1 and our ringing call (our decline)", dict(calls=[self.call(7, "incoming", "incoming")], callsetup_ind=1), True),
            ("not armed (consumed, or ended by a list or a ring)", dict(armed=False), False),
            ("window over", dict(window=False), False),
        ]
        for label, kw, want in table:
            with self.subTest(label):
                self.assertEqual(excused(self.excuse_link(**kw), kw.get("calls", ())), want)

    def test_the_first_request_that_the_excuse_covers_ends_it(self):
        link = self.excuse_link(calls=[self.call(7, "active")], call_ind=1)
        link.calls = lambda: link.tracker.calls()
        link.session = types.SimpleNamespace(wall=lambda: 1e9)
        link.after_slc_done, link.degraded = True, False
        handler = SC.ScoHandler()
        # a live call of ours that no claim owns reads as foreign, so the excuse is what keeps this request from a drop
        self.assertFalse(handler._foreign_now(link))
        self.assertEqual(link.ends, [1])

    def test_the_end_only_window_needs_a_record_the_backend_can_still_end(self):
        window = SC.ScoHandler._end_only_window

        def link(record=None, *, after=False, degraded=False, now=1000.0):
            book = C.ClaimBook()
            if record is not None:
                book.losses.append(record)
            return types.SimpleNamespace(after_slc_done=after, degraded=degraded, book=book, now=lambda: now,
                                         session=types.SimpleNamespace(wall=lambda: 5000.0))

        def rec(**kw):
            return C.LossRecord("outgoing", OWNER, True, 990.0, 4990.0, **kw)
        self.assertTrue(window(link(rec())))
        for label, l in (("no record", link()), ("report only", link(rec(report_only=True))),
                         ("already written", link(rec(written=True))), ("a degraded link", link(rec(), degraded=True)),
                         ("past the window", link(rec(), now=1000.0 + 200)), ("the first list applied", link(rec(), after=True))):
            with self.subTest(label):
                self.assertFalse(window(l))

    async def test_a_sco_that_comes_up_is_never_seen_by_the_service_thread_without_its_sink(self):
        """Agy 5: audio_attach read rec.sco between its assignment and the one of rec.sink_fn and failed closed."""
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        call = await self.ringing()
        await self.session.answer(self.job(), call["path"])
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the answered call")
        outcomes = []
        handler = self.handler
        real_sink = SC.audiomod.SilenceSink

        class Sink(real_sink):
            @property
            def on_packet(sink):
                def attach():
                    try:
                        outcomes.append(handler.audio_attach(handle, {}))
                    except RuntimeError as error:
                        outcomes.append(str(error))
                t = threading.Thread(target=attach)
                t.start()
                t.join(2.0)
                return real_sink.on_packet.__get__(sink)
        with mock.patch.object(SC.audiomod, "SilenceSink", Sink):
            self.rig.esco_request()
            await until(self.sco_is_up, what="the audio link")
        self.assertEqual(outcomes, [False])

    async def test_nothing_of_the_last_epoch_is_visible_while_the_next_one_sets_up(self):
        """Agy 8: the tracker was cleared only at the end of the SLC, after the audio handler was already listening."""
        self.start()
        await self.ready(1)
        self.phone.start_outgoing_on_handset(OTHER)
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the handset call")
        self.assertTrue(self.session.tracker.calls())
        seen = []
        real = T.S.establish

        async def establish(*args, **kwargs):
            seen.append(self.session.tracker.calls())
            return await real(*args, **kwargs)
        with mock.patch.object(T.S, "establish", establish):
            self.rig.initial_calls = list(self.phone.calls)
            self.rig.listen()
            await self.rig.drop_link()
            await self.ready(2)
        self.assertEqual(seen, [()])


class IntruderTests(unittest.IsolatedAsyncioTestCase):
    """Audio links that must never exist, on a hand-made link (the virtual controller cannot produce them)."""

    def make(self):
        tracker, book = C.CallTracker(), C.ClaimBook()
        connection = types.SimpleNamespace(handle=1, peer_address="F2:F2:F2:F2:F2:F2/P", on=lambda *a: None,
                                           device=None)
        trips = []
        link = types.SimpleNamespace(
            tracker=tracker, book=book, connection=connection, address="F2:F2:F2:F2:F2:F2/P", ready=True,
            degraded=False, closing=False, acl_down=False, last_ok=True, last_taken=100.0, hf=None, clcc_listeners=[], channel=None,
            env=types.SimpleNamespace(mgr=types.SimpleNamespace(state="READY")), now=lambda: 100.0,
            current=lambda: True, ended=asyncio.Event(), trips=trips,
            device=types.SimpleNamespace(connections={1: connection}, host=types.SimpleNamespace(
                send_sco_sdu=lambda **kw: None)))
        link.spawn = lambda coro: asyncio.ensure_future(coro)
        link.trip = lambda reason, timeout=False: trips.append(reason)
        link.end_session = lambda kind, reason: (link.ended.set(), trips.append((kind, reason)))
        link.request_refresh = lambda: None
        return link

    def sco(self, link, peer="F2:F2:F2:F2:F2:F2/P"):
        events = {}
        acl = types.SimpleNamespace(peer_address=peer)
        sco = types.SimpleNamespace(acl_connection=acl, handle=7, sink=None, disconnected=0,
                                    on=lambda name, fn: events.setdefault(name, []).append(fn))
        sco.EVENT_DISCONNECTION = "disconnection"

        async def disconnect(*_a, **_k):
            sco.disconnected += 1
        sco.disconnect = disconnect
        sco.events = events
        return sco

    async def test_an_audio_link_from_the_wrong_peer_is_disconnected_and_attach_raises(self):
        link = self.make()
        handler = SC.ScoHandler()
        link.connection.on = lambda *a: None
        rec = handler._adopt(link)
        handle = handler.audio_prepare()
        rec.accepting_until = 1e9
        sco = self.sco(link, peer="AA:AA:AA:AA:AA:AA/P")
        sco.acl_connection = types.SimpleNamespace(peer_address="AA:AA:AA:AA:AA:AA/P")
        handler._on_sco_up(rec, sco)
        await asyncio.sleep(0.05)
        self.assertEqual(sco.disconnected, 1)
        self.assertIsNone(rec.sco)
        with self.assertRaises(RuntimeError):
            handler.audio_attach(handle, {})
        self.assertIn(SC.PEER_TEXT, handler.routing_report()["bad_links"])
        self.assertFalse(handler.routing_report()["peer_is_bond"])
        for fn in sco.events["disconnection"]:
            fn()
        self.assertEqual(handler.routing_report()["bad_links"], [])

    async def test_an_audio_link_nobody_accepted_is_disconnected(self):
        link = self.make()
        handler = SC.ScoHandler()
        rec = handler._adopt(link)
        sco = self.sco(link)
        sco.acl_connection = link.connection
        handler._on_sco_up(rec, sco)                      # accepting_until is None: we never accepted
        await asyncio.sleep(0.05)
        self.assertEqual(sco.disconnected, 1)
        self.assertIn(SC.UNEXPECTED_TEXT, handler.routing_report()["bad_links"])

    async def test_a_foreign_sink_makes_attach_raise_and_shows_as_a_bad_feeder(self):
        link = self.make()
        handler = SC.ScoHandler()
        rec = handler._adopt(link)
        handle = handler.audio_prepare()
        rec.accepting_until = 1e9
        calls = self._one_owned_call(link)
        sco = self.sco(link)
        sco.acl_connection = link.connection
        handler._on_sco_up(rec, sco)
        self.assertIs(rec.sco, sco)
        self.assertTrue(handler.audio_attach(handle, {}))
        sco.sink = lambda packet: None                    # somebody else's sink
        handler._publish(calls)
        with self.assertRaises(RuntimeError):
            handler.audio_attach(handle, {})
        self.assertEqual(handler.routing_report()["bad_feeders"], [SC.FOREIGN_SINK_TEXT])
        rec.sender_task.cancel()

    def _one_owned_call(self, link):
        entries = [types.SimpleNamespace(idx=1, state="active", direction="outgoing", number="+12065550101")]
        link.tracker.new_epoch()
        link.tracker.note_indicators(call=1, callsetup=0)
        link.tracker.apply_clcc([], call=0, callsetup=0)
        link.tracker.note_indicators(call=1, callsetup=0)
        link.tracker.apply_clcc(entries, call=1, callsetup=0)
        calls = link.tracker.calls(listed_only=True)
        claim = link.book.add_answer(calls[0], 100.0)
        link.book.confirm(claim, 100.0)
        return calls

    async def test_a_second_audio_link_is_disconnected_and_attach_raises(self):
        link = self.make()
        handler = SC.ScoHandler()
        rec = handler._adopt(link)
        handle = handler.audio_prepare()
        rec.accepting_until = 1e9
        self._one_owned_call(link)
        first, second = self.sco(link), self.sco(link)
        first.acl_connection = second.acl_connection = link.connection
        handler._on_sco_up(rec, first)
        handler._on_sco_up(rec, second)
        await asyncio.sleep(0.05)
        self.assertEqual((first.disconnected, second.disconnected), (0, 1))
        with self.assertRaises(RuntimeError):
            handler.audio_attach(handle, {})
        self.assertIn(SC.SECOND_TEXT, handler.routing_report()["bad_feeders"])
        rec.sender_task.cancel()

    async def test_a_routing_violation_in_the_services_report_raises(self):
        handler = SC.ScoHandler()
        with self.assertRaises(RuntimeError):
            handler.audio_attach(handler.audio_prepare(), {"violation": True})

    async def test_a_new_prepare_stops_the_old_handle(self):
        handler = SC.ScoHandler()
        first = handler.audio_prepare()
        second = handler.audio_prepare()
        self.assertTrue(first.stopped)
        self.assertFalse(second.stopped)
        self.assertEqual((second.modules, second.prev_source, second.started, second.attached, second.relinks),
                         ([], None, False, False, 0))
        self.assertEqual(handler.audio_flush(second), 0.0)
        self.assertIsNone(handler.audio_keep_level(second))
        self.assertFalse(handler.audio_started(second))


class AcceptOrderTests(unittest.IsolatedAsyncioTestCase):
    """The legacy accept first, the enhanced one second, one retry with the other (a stubbed host)."""

    def make(self, supported, failing=()):
        sent = []

        async def send_async_command(command, check_status=True):
            sent.append(type(command).__name__)
            if type(command).__name__ in failing:
                raise RuntimeError("rejected")

        host = types.SimpleNamespace(supports_command=lambda op: op in supported)
        device = types.SimpleNamespace(host=host, send_async_command=send_async_command)
        connection = types.SimpleNamespace(device=device, peer_address=hci.Address("F2:F2:F2:F2:F2:F2/P"),
                                           cancel_on_disconnection=lambda coro: coro)
        link = types.SimpleNamespace(connection=connection)
        return SC.ScoHandler(), SC._Epoch(link), sent

    LEGACY = hci.HCI_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND
    ENHANCED = hci.HCI_ENHANCED_ACCEPT_SYNCHRONOUS_CONNECTION_REQUEST_COMMAND
    LEGACY_NAME = "HCI_Accept_Synchronous_Connection_Request_Command"
    ENHANCED_NAME = "HCI_Enhanced_Accept_Synchronous_Connection_Request_Command"

    async def test_legacy_goes_first_when_both_are_supported(self):
        handler, rec, sent = self.make({self.LEGACY, self.ENHANCED})
        self.assertEqual(handler._send_accept(rec, hci.HCI_Connection_Complete_Event.LinkType.ESCO), "legacy")
        await asyncio.sleep(0.05)
        self.assertEqual(sent, [self.LEGACY_NAME])

    async def test_the_enhanced_command_is_the_fallback_when_legacy_is_unsupported(self):
        handler, rec, sent = self.make({self.ENHANCED})
        self.assertEqual(handler._send_accept(rec, hci.HCI_Connection_Complete_Event.LinkType.ESCO), "enhanced")
        await asyncio.sleep(0.05)
        self.assertEqual(sent, [self.ENHANCED_NAME])

    async def test_a_rejected_legacy_accept_is_retried_once_with_the_enhanced_command(self):
        handler, rec, sent = self.make({self.LEGACY, self.ENHANCED}, failing={self.LEGACY_NAME})
        handler._send_accept(rec, hci.HCI_Connection_Complete_Event.LinkType.ESCO)
        await asyncio.sleep(0.1)
        self.assertEqual(sent, [self.LEGACY_NAME, self.ENHANCED_NAME])
        self.assertEqual(handler.accept_errors, 1)

    async def test_two_rejected_accepts_stop_after_one_retry(self):
        handler, rec, sent = self.make({self.LEGACY, self.ENHANCED}, failing={self.LEGACY_NAME, self.ENHANCED_NAME})
        rec.accepting_until = 1e9
        handler._send_accept(rec, hci.HCI_Connection_Complete_Event.LinkType.ESCO)
        await asyncio.sleep(0.1)
        self.assertEqual(sent, [self.LEGACY_NAME, self.ENHANCED_NAME])
        self.assertIsNone(rec.accepting_until)

    async def test_a_controller_with_neither_command_sends_nothing(self):
        handler, rec, sent = self.make(set())
        self.assertIsNone(handler._send_accept(rec, hci.HCI_Connection_Complete_Event.LinkType.ESCO))
        await asyncio.sleep(0.05)
        self.assertEqual(sent, [])

    async def test_a_plain_sco_request_uses_the_cvsd_d1_parameters(self):
        handler, rec, sent = self.make({self.LEGACY})
        with mock.patch.object(probe_hf, "accept_sco", wraps=probe_hf.accept_sco) as spy:
            handler._send_accept(rec, hci.HCI_Connection_Complete_Event.LinkType.SCO)
            await asyncio.sleep(0.05)
        params = spy.call_args.args[1]
        self.assertEqual(params, probe_hf.hfp.ESCO_PARAMETERS[probe_hf.hfp.DefaultCodecParameters.SCO_CVSD_D1])
        self.assertFalse(spy.call_args.args[2])


class SilenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_ten_thousand_packets_leave_the_sink_the_same_size_and_keep_nothing(self):
        sink = A.SilenceSink()
        before = {k: type(v) for k, v in vars(sink).items()}
        packet = types.SimpleNamespace(data=bytes(range(120)))
        for _ in range(10_000):
            sink.on_packet(packet)
        self.assertEqual((sink.packets, sink.bytes), (10_000, 1_200_000))
        self.assertEqual({k: type(v) for k, v in vars(sink).items()}, before)
        self.assertEqual(sorted(vars(sink)), ["bridge", "bytes", "packets"])      # one reference, empty until attach
        self.assertIsNone(sink.bridge)

    async def test_the_sender_sends_nothing_but_silence_on_a_7_5_ms_clock(self):
        sent = []
        sender = A.SilenceSender(sent.append)
        task = asyncio.ensure_future(sender.run())
        await asyncio.sleep(0.2)
        sender.stop()
        await task
        self.assertTrue(sender.ended)
        self.assertGreaterEqual(len(sent), 10)
        self.assertLessEqual(len(sent), 40)
        self.assertTrue(all(unit == bytes(120) for unit in sent))

    async def test_a_send_that_raises_ends_the_sender_by_class_name_only(self):
        def boom(_unit):
            raise OSError("12065550100")

        sender = A.SilenceSender(boom)
        await sender.run()
        self.assertEqual((sender.ended, sender.error, sender.sent), (True, "OSError", 0))

    async def test_a_cancelled_sender_is_marked_ended(self):
        sender = A.SilenceSender(lambda unit: None)
        task = asyncio.ensure_future(sender.run())
        await asyncio.sleep(0.03)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(sender.ended)
        self.assertFalse(sender.running)


class SourceScanTests(unittest.TestCase):
    """Never save audio: the shipped code has no way to store a packet (spec 7)."""
    ROOT = Path(__file__).resolve().parents[2] / "sparephone" / "macbt"
    BANNED_CALLS = {"open", "write", "writelines", "dump", "dumps", "save", "tofile", "write_bytes", "NamedTemporaryFile",
                    "mkstemp", "copyfile"}
    BANNED_MODULES = {"wave", "tempfile", "shutil", "pickle", "sqlite3", "mmap", "pathlib", "os", "io"}

    def tree(self, name):
        return ast.parse((self.ROOT / name).read_text())

    def names(self, tree):
        called = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                called.add(fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", ""))
        return called

    def imports(self, tree):
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                found.add((node.module or "").split(".")[0])
        return found

    def test_audio_and_sco_never_write_or_open_anything(self):
        for name in ("audio.py", "sco.py"):
            tree = self.tree(name)
            self.assertEqual(self.names(tree) & self.BANNED_CALLS, set(), name)
            self.assertEqual(self.imports(tree) & self.BANNED_MODULES, set(), name)

    def test_the_sink_and_the_sender_only_count_and_never_accumulate(self):
        tree = self.tree("audio.py")
        self.assertEqual(self.names(tree) & {"append", "extend", "add", "insert", "update", "bytearray", "join"}, set())
        sink_source = inspect.getsource(A.SilenceSink)
        self.assertNotIn("packet.data[", sink_source)

    def test_nothing_outside_the_two_bumble_files_imports_bumble_at_the_top_of_audio_or_sco(self):
        for name in ("audio.py", "sco.py"):
            for node in self.tree(name).body:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    module = getattr(node, "module", None) or ",".join(a.name for a in node.names)
                    self.assertNotIn("bumble", module, name)
                    self.assertNotIn("usb1", module, name)

    def test_no_accept_without_a_peer_address_and_no_pairing_in_the_audio_files(self):
        for name in ("audio.py", "sco.py"):
            source = (self.ROOT / name).read_text()
            self.assertNotIn(".accept(", source)
            self.assertNotIn("pair", source.lower().replace("repair", ""))


if __name__ == "__main__":
    unittest.main()
