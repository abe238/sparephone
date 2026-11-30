"""A slow phone is a Bluetooth-class problem, never a USB-class stop (repair round, item 1).

The real BumbleBackend over Bumble's virtual controllers, with the service left out: the calls go straight through
`MacLoop.submit`, the door a real call uses. Timeouts are scaled down (the channel deadlines through the rig, the
backend's operation timeout and the submit grace by patching), but the shape is the shipped one: the phone is slow
to answer the call list, the acting command then starts late and is still running when the caller's window ends.
That is a SENT job at expiry, which the loop used to record as a "loop suspect"; two suspects in 10 minutes ended in
FATAL ("two backend calls stopped answering"), which costs the owner an adapter replug. The loop heartbeat is alive
throughout, so the loop is not stuck.

Run with mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_slow_phone
"""
import asyncio
import tempfile
import time
import unittest
from unittest import mock

import test_service_virtual as SV
import test_session_virtual as T

from sparephone import backend_bumble
from sparephone.backend_bumble import BumbleBackend
from sparephone.macbt import lifecycle as M

NUMBER = "+12065550142"
SLOW = dict(quarantine_seconds=0.6, retry_delay=0.05,
            deadlines=(("AT+CLCC", 0.5, 1.0), ("ATD", 1.5, 2.0), ("ATA", 1.5, 2.0), ("AT+CHUP", 1.5, 2.0),
                       ("AT+VTS", 1.5, 2.0), ("AT+CLIP=1", 0.3, 0.5), ("AT+VGS", 0.3, 0.5)))
FAST = T.FAST


class BackendOnly(SV.ServiceCase):
    """The backend on the virtual rig, no PhoneService."""

    def boot_backend(self, options):
        state = self.dir / "state"
        state.mkdir(mode=0o700, exist_ok=True)
        self.rig = SV.RigSpec(state)
        self.rig.channel_options = dict(options)
        self.backend = BumbleBackend(_test_rig=self.rig)
        self.addCleanup(self.backend.close)
        self.until(lambda: self.backend.link_status()["state"] == M.READY, 20, "READY")
        return self.backend

    def state(self):
        return self.backend.link_status()["state"]

    def atd(self):
        return [c for iphone in self.rig.phone_rig.iphones for c in iphone.at_log if c.startswith("ATD")]

    def stop_refresher(self):
        """The 1 s call list refresher would use up a muted CLCC meant for the job: stop it (test only)."""
        link = self.backend._session.link
        self.on_loop(lambda: link._refresher.cancel())


class SlowCallListTests(BackendOnly):
    def test_a_slow_call_list_then_a_slow_dial_twice_is_not_fatal(self):
        """Dial window 1.1 s. Each dial: the first CLCC goes unanswered (0.5 s), the retry answers at once, ATD is
        written at about 0.6 s and the phone holds its OK for 1.5 s. The submit window ends with the job SENT."""
        self.boot_backend(SLOW)
        patches = [mock.patch.object(backend_bumble, "DIAL_TIMEOUT", 1.0)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.backend._macloop.grace = 0.1
        self.stop_refresher()
        for cycle in (1, 2):
            phone = self.phone
            phone.mute("AT+CLCC", 1)
            phone.withhold_ok("ATD", 1)
            with self.assertRaises(TimeoutError, msg=f"cycle {cycle}"):
                self.backend.dial(NUMBER)
            phone.release_held_oks()                       # the slow phone's OK arrives late (quarantine tolerates one)
            self.assertEqual(len(self.atd()), cycle)       # the ATD did leave, once per cycle
            self.assertEqual(self.state(), M.READY, f"cycle {cycle}: {self.backend.link_status()['stop_reason']}")
            self.until(lambda: not self.backend._session.link.hf.quarantine_open and self.backend._session.link.channel.idle,
                       5, "the quarantine over")
            self.on_loop(lambda: phone.remote_hangup())    # the handset ended the call; the next dial starts clean
            time.sleep(0.1)
        link = self.backend.link_status()
        self.assertEqual((link["state"], link["stop_class"], link["stopped_for_good"]), (M.READY, "", False), link)
        self.assertEqual(self.rig.exits, [])

    def test_a_call_list_that_never_answers_fails_closed_and_the_link_comes_back(self):
        """Two dials, each against a phone that never answers AT+CLCC: nothing acting is written, the state is a
        Bluetooth-class one (a guard trip, then a new epoch), never FATAL."""
        self.boot_backend(FAST)
        self.stop_refresher()
        for epoch in (1, 2):
            self.until(lambda: self.state() == M.READY and self.backend._mgr.epoch == epoch, 15, f"READY epoch {epoch}")
            self.phone.mute("AT+CLCC")
            with self.assertRaises(Exception) as caught:
                self.backend.dial(NUMBER)
            self.assertTrue(getattr(caught.exception, "before_push", False), repr(caught.exception))
            self.assertNotEqual(self.state(), M.FATAL)
            self.assertEqual(self.atd(), [], "an ATD was written after a failed call list read")
            self.until(lambda: self.backend._mgr.epoch == epoch + 1 and self.state() == M.READY, 15, "the link back")
            self.stop_refresher()
        link = self.backend.link_status()
        self.assertEqual((link["state"], link["stopped_for_good"]), (M.READY, False), link)
        self.assertEqual(self.atd(), [])


class ExpiredAnswerTests(BackendOnly):
    def test_an_answer_whose_window_expired_is_released_even_if_the_phone_ok_arrives_late(self):
        """The caller's window ends with ATA SENT; the phone's OK then lands inside ATA's own deadline. The service has
        already released the call (rule two: release, never end), so the backend must not own it: the claim stays
        release_only, the guard may not write AT+CHUP to it."""
        self.boot_backend(SLOW)
        self.backend._macloop.grace = 0.1
        self.on_loop(lambda: self.phone.ring("+12065550101"))
        self.until(lambda: any(c["state"] == "incoming" for c in self.backend.get_calls()), 8, "ringing")
        path = next(c["path"] for c in self.backend.get_calls() if c["state"] == "incoming")
        self.stop_refresher()
        session = self.backend._session
        with mock.patch.object(backend_bumble, "ANSWER_TIMEOUT", 0.6):
            self.phone.mute("AT+CLCC", 1)             # the call list retry eats 0.5 s, ATA starts late
            self.phone.withhold_ok("ATA", 1)
            with self.assertRaises(TimeoutError):
                self.backend.answer(path)
        self.phone.release_held_oks()                 # the OK arrives inside ATA's own 1.5 s deadline
        self.until(lambda: session.link.channel.idle, 5, "the answer job finished")
        claims = [c.status for c in session.book.claims]
        self.assertEqual(claims, ["release_only"], claims)
        self.assertFalse(session.link._chup_on_trip() if hasattr(session.link, "_chup_on_trip") else session._chup_on_trip())


    def test_a_window_that_ends_after_the_claim_is_confirmed_leaves_the_two_sides_agreeing(self):
        """The gap: the body confirmed the claim, but the job's future completes only after the caller's window
        ended. Invariant: TimeoutError implies the claim is release_only; a confirmed claim implies answer()
        returned normally."""
        self.boot_backend(SLOW)
        self.backend._macloop.grace = 0.1
        self.on_loop(lambda: self.phone.ring("+12065550101"))
        self.until(lambda: any(c["state"] == "incoming" for c in self.backend.get_calls()), 8, "ringing")
        path = next(c["path"] for c in self.backend.get_calls() if c["state"] == "incoming")
        self.stop_refresher()
        session = self.backend._session
        channel = session.link.channel
        real_run = channel.run

        async def held(job, body):
            result = await real_run(job, body)
            await asyncio.sleep(0.8)              # the future completes well after the window (0.6 + 0.1)
            return result
        channel.run = held
        self.addCleanup(lambda: setattr(channel, "run", real_run))
        raised = None
        with mock.patch.object(backend_bumble, "ANSWER_TIMEOUT", 0.6):
            try:
                self.backend.answer(path)
            except TimeoutError as error:
                raised = error
        self.until(lambda: session.link.channel.idle, 5, "the answer job finished")
        claims = [c.status for c in session.book.claims]
        if raised is not None:
            self.assertEqual(claims, ["release_only"], f"TimeoutError but the claim is {claims}")
        else:
            self.assertEqual(claims, ["confirmed"], claims)

    def test_the_job_lock_is_never_released_with_a_confirmed_claim_and_the_job_unsettled(self):
        """Deterministic pin for the ordering in BtSession.answer: confirm and `job.settled = True` share one
        `with job.lock` block, so submit (which decides under the same lock) can never see a confirmed claim on a
        job it may still expire. Every release of the job lock is checked, whatever the timing."""
        self.boot_backend(SLOW)
        self.on_loop(lambda: self.phone.ring("+12065550101"))
        self.until(lambda: any(c["state"] == "incoming" for c in self.backend.get_calls()), 8, "ringing")
        path = next(c["path"] for c in self.backend.get_calls() if c["state"] == "incoming")
        self.stop_refresher()
        session = self.backend._session
        channel = session.link.channel
        book = session.book
        real_run = channel.run
        seen = []

        class WatchLock:
            def __init__(self, inner, job):
                self.inner, self.job = inner, job

            def acquire(self, *a, **k):
                return self.inner.acquire(*a, **k)

            def release(self):
                seen.append((any(c.status == "confirmed" for c in book.claims), self.job.settled))
                self.inner.release()

            __enter__ = acquire

            def __exit__(self, *exc):
                self.release()

        async def watched(job, body):
            job.lock = WatchLock(job.lock, job)
            return await real_run(job, body)
        channel.run = watched
        self.addCleanup(lambda: setattr(channel, "run", real_run))
        self.backend.answer(path)
        self.assertTrue(seen, "the job lock was never taken")
        bad = [s for s in seen if s[0] and not s[1]]
        self.assertEqual(bad, [], f"lock released with a confirmed claim and an unsettled job: {seen}")
        self.assertIn((True, True), seen)

    def test_every_call_list_fold_feeds_the_released_call_memory_a_clock(self):
        """The only production feed of ClaimBook's released-call memory is apply_clcc's prune: with no `now` the
        feature is silently off. Pin that the live call-list path passes one."""
        self.boot_backend(SLOW)
        book = self.backend._session.book
        real = book.prune
        args = []

        def spy(calls, now=None):
            args.append(now)
            return real(calls, now) if now is not None else real(calls)
        book.prune = spy
        self.addCleanup(lambda: setattr(book, "prune", real))
        self.on_loop(lambda: self.phone.ring("+12065550101"))
        self.until(lambda: any(c["state"] == "incoming" for c in self.backend.get_calls()), 8, "ringing")
        self.until(lambda: len(args) > 0, 5, "a call list was folded in")
        self.assertTrue(all(a is not None for a in args), f"prune was called without a clock: {args}")


if __name__ == "__main__":
    unittest.main()
