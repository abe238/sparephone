"""Work package 1 of the internal project notes (not published): the permission fixes, on virtual controllers.

Each test pins one item that was harmless while the Mac sent only silence and becomes a leak once real audio
flows: an unconfirmed dial, a dial confirmed after its job expired, a link loss that a quick re-open erased, a
handle that attached to a link already up, and attach racing stop. Nothing here opens USB or a radio.
Run with mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_audio_permission
"""
import asyncio
import threading
import unittest

import test_sco_virtual as TS
import test_session_virtual as T

from sparephone.macbt import calls as C
from sparephone.macbt import loop as L

until = T.until
OWNER = T.OWNER


class PermissionRig(TS.ScoRig):
    async def dialed_and_active(self, *, withhold_ok=False):
        """A dial, then the callee answers. With `withhold_ok` the ATD OK never arrives (the dial times out)."""
        await self.ready(1)
        handle = self.handler.audio_prepare()
        if withhold_ok:
            self.phone.withhold_ok("ATD")
            with self.assertRaises(TimeoutError):
                await self.session.dial(self.job(), OWNER)
        else:
            await self.session.dial(self.job(), OWNER)
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] in ("dialing", "alerting"), "the dialed call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: len(cs) == 1 and cs[0]["state"] == "active", "the answered dial")
        return handle


class DialPermissionTests(PermissionRig):
    async def test_a_dial_whose_ok_never_came_gets_a_link_but_no_audio(self):
        self.start()
        handle = await self.dialed_and_active(withhold_ok=True)
        claim = self.session.book.claims[0]
        self.assertEqual(claim.status, C.IN_FLIGHT)
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        await asyncio.sleep(0.6)                       # let the call list bind the claim to the call
        self.assertEqual(C.categorize(self.session.tracker.calls(listed_only=True)[0],
                                      self.session.tracker.calls(listed_only=True), self.session.book,
                                      self.link.now())[0], C.DIAL_BOUND)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertFalse(handle.attached)

    async def test_a_dial_confirmed_after_its_job_expired_gets_no_audio(self):
        self.start()
        await self.ready(1)
        handle = self.handler.audio_prepare()
        self.phone.withhold_ok("ATD")
        job = self.job()
        task = asyncio.ensure_future(self.session.dial(job, OWNER))
        await until(lambda: job.state == L.SENT, what="the dial to be sent")
        with job.lock:
            job.expired = True                          # the caller was told "unknown"
        self.phone.release_held_oks()
        await asyncio.wait_for(task, 5)
        claim = self.session.book.claims[0]
        self.assertNotEqual(claim.status, C.CONFIRMED)
        await self.wait_calls(lambda cs: len(cs) == 1, "the dialed call")
        self.phone.remote_answers()
        await self.wait_calls(lambda cs: cs[0]["state"] == "active", "the answered dial")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))

    async def test_a_dial_confirmed_inside_its_job_still_gets_audio(self):
        self.start()
        handle = await self.dialed_and_active()
        self.assertEqual(self.session.book.claims[0].status, C.CONFIRMED)
        self.rig.esco_request()
        await until(self.sco_is_up, what="the audio link")
        await until(lambda: self.handler._pub.audio_ok, what="permission")
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))


class LinkLossLatchTests(PermissionRig):
    async def test_a_drop_and_reopen_inside_one_poll_is_never_forgotten(self):
        self.start()
        handle, _ = await self.with_audio()
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        phone_link = await self.phone_link()
        await phone_link.disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the replacement link")
        self.assertEqual(handle.relinks, 1)
        self.assertFalse(self.handler.audio_alive(handle), "a new link must not clear the loss of the old one")
        self.assertTrue(self.session.book.claims[0].audio_lost)

    async def test_a_replacement_link_is_accepted_but_never_attaches(self):
        self.start()
        handle, _ = await self.with_audio()
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the replacement link")
        self.assertEqual(len(self.mac_ctrl.accept_log), 2)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))
        await asyncio.sleep(0.2)
        self.assertEqual(self.mgr.state, T.M.READY)

    async def test_a_drop_while_another_call_is_listed_still_latches_and_a_later_reopen_stays_dead(self):
        self.start()
        handle, _ = await self.with_audio()
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.phone.ring(T.OTHER)
        await self.wait_calls(lambda cs: len(cs) == 2, "the second call")
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertTrue(self.session.book.claims[0].audio_lost, "the latch must not need exactly one listed call")
        self.phone.calls[:] = [c for c in self.phone.calls if c.number != T.OTHER]
        self.phone.sync()
        await self.wait_calls(lambda cs: len(cs) == 1, "the second call to leave")
        self.rig.esco_request()
        await until(self.sco_is_up, what="the replacement link")
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))

    async def test_the_latch_is_cleared_only_when_the_claim_is_released(self):
        self.start()
        handle, path = await self.with_audio()
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertTrue(self.session.book.claims[0].audio_lost)
        await self.session.hangup(self.job(), path)
        await until(lambda: not self.session.book.claims, what="the claim to be pruned")
        self.assertFalse(any(c.audio_lost for c in self.session.book.claims))

    async def test_a_link_that_ends_with_the_call_still_counts_as_alive(self):
        """Same as before: a link that goes down because the call ended is not a failure."""
        self.start()
        handle, path = await self.with_audio()
        await self.session.hangup(self.job(), path)
        await until(lambda: not self.sco_is_up(), what="the link to go")
        await until(lambda: self.handler._pub.call_over, what="the call to be over")
        self.assertTrue(self.handler.audio_alive(handle))


class HandleBindingTests(PermissionRig):
    async def test_attach_records_the_handle_so_a_replacement_handle_dies_with_the_link(self):
        self.start()
        first, _ = await self.with_audio()
        handle = self.handler.audio_prepare()              # the service replaced its handle; the link was already up
        self.assertIsNot(self.rec.handle, handle)
        await until(lambda: self.handler._pub.audio_ok, what="permission")
        self.assertTrue(await self.to_thread(self.handler.audio_attach, handle, {}))
        self.assertIs(self.rec.handle, handle)
        await (await self.phone_link()).disconnect()
        await until(lambda: not self.sco_is_up(), what="the link to go")
        self.assertTrue(handle.sender_dead)
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_stop_waits_for_an_attach_in_progress_and_attach_never_returns_true_after_stop(self):
        self.start()
        handle, _ = await self.with_audio()
        await until(lambda: self.handler._pub.audio_ok, what="permission")
        inside, release = threading.Event(), threading.Event()
        real = self.handler._attach_locked

        def slow(h, rep):
            inside.set()
            release.wait(5)
            return real(h, rep)

        self.handler._attach_locked = slow
        results = []
        attach = threading.Thread(target=lambda: results.append(self.handler.audio_attach(handle, {})))
        attach.start()
        self.assertTrue(await self.to_thread(inside.wait, 5))
        stopper = threading.Thread(target=self.handler.audio_stop, args=(handle,))
        stopper.start()
        await asyncio.sleep(0.2)
        self.assertTrue(stopper.is_alive(), "stop must wait for the attach in progress")
        release.set()
        await self.to_thread(attach.join, 5)
        await self.to_thread(stopper.join, 8)
        self.assertEqual(results, [False], "an attach that finishes after stop began must not report success")
        self.assertTrue(handle.stopped)
        self.assertFalse(await self.to_thread(self.handler.audio_attach, handle, {}))


if __name__ == "__main__":
    unittest.main()
