"""Design review B1: the bridge must never reopen on a call serial the tracker handed to a different call.

The sequences are the reviewer's: End & Accept with a hidden waiting caller (renumbered, and not), and a silent
swap for a numberless active row. In every one, no agent byte may reach the controller and no caller frame may reach
the receive socket after the swap, and the bridge is retired for good."""
import asyncio
import time
import unittest

import test_audio_bridge_virtual as A
from sparephone.macbt import calls as callsmod
import fakephone as F
from bumble import hfp

until = A.until


class AliasTests(A.LiveRig):
    async def _flowing_call(self):
        self.start()
        rx, tx = self.rx(), self.tx()
        handle, _ = await self.flowing()
        self.inject_tone(1000)
        await until(lambda: self.nonzero() and len(rx.data()) > A.FRAME * 20, what="audio both ways")
        return rx, handle, self.rec.bridge

    def _active_row(self, index, number=None):
        return F.CI(index=index, direction=F.DIR_IN, status=F.ST.ACTIVE, mode=hfp.CallInfoMode.VOICE,
                    multi_party=hfp.CallInfoMultiParty.NOT_IN_CONFERENCE, number=number, type=None)

    async def _end_and_accept(self, renumber):
        rx, handle, bridge = await self._flowing_call()
        waiting = self.phone._add(F.DIR_IN, F.ST.WAITING, None, None)         # a hidden caller: no number anywhere
        self.phone.sync()
        self.phone.send_ring()
        await self.wait_calls(lambda cs: len(cs) == 2, "the waiting call")
        await asyncio.sleep(0.3)
        # The person presses End & Accept: our call ends, the waiting one becomes active (index 1, or kept).
        self.phone.calls[:] = [self._active_row(1 if renumber else waiting.index)]
        self.phone.sync()
        after = time.monotonic() + 0.2
        await asyncio.sleep(2.5)
        self.assertTrue(bridge.retired, "the bridge must be retired once a second call appeared")
        self.assertEqual((len(self.nonzero(after)), len(rx.data(after))), (0, 0),
                         "the agent talked to, or heard, the person's call")
        self.assertFalse(self.handler.audio_alive(handle))

    async def test_end_and_accept_renumbered_to_index_one(self):
        await self._end_and_accept(True)

    async def test_end_and_accept_index_kept(self):
        await self._end_and_accept(False)

    async def test_a_numberless_row_replaces_ours_with_no_waiting_phase(self):
        rx, handle, bridge = await self._flowing_call()
        self.phone.calls[:] = [self._active_row(2)]
        self.phone.sync()
        swapped = time.monotonic()
        await until(lambda: bridge.retired, timeout=8, what="the retirement after the index moved")
        # A silent swap changes no indicator, so the bridge only learns at the next busy poll of the call list (1 s,
        # session.REFRESH_BUSY): that is the window in which the person's call could still be heard or spoken into.
        window = time.monotonic() - swapped
        leaked = len(self.nonzero(swapped))
        print("\nsilent swap: retired %.2f s later; %d agent units (3 ms each) and %d caller bytes got through"
              % (window, leaked, len(rx.data(swapped))))
        self.assertLess(window, 2.0, "retirement must follow the next call-list poll")
        after = time.monotonic() + 0.1               # the phone is only polled: sound before the next list is unavoidable
        await asyncio.sleep(2.0)
        self.assertEqual((len(self.nonzero(after)), len(rx.data(after))), (0, 0))

    async def test_a_numberless_row_replaces_ours_at_the_same_index(self):
        """Review F2: no indicator, no second row, the same index: only the row's own number tells the calls apart."""
        rx, handle, bridge = await self._flowing_call()
        index = self.phone.calls[0].index
        self.phone.calls[:] = [self._active_row(index)]
        self.phone.sync()
        swapped = time.monotonic()
        await until(lambda: bridge.retired, timeout=8, what="the retirement after the number vanished")
        window = time.monotonic() - swapped
        self.assertLess(window, 2.0, "retirement must follow the next call-list poll")
        after = time.monotonic() + 0.1
        await asyncio.sleep(2.0)
        self.assertEqual((len(self.nonzero(after)), len(rx.data(after))), (0, 0),
                         "the agent talked to, or heard, the person's call")
        self.assertFalse(self.handler.audio_alive(handle))
        self.assertEqual(self.handler.status()["number_gone_retirements"], 1)

    async def _doubt_without_a_bridge(self):
        """Review F4: a second call seen while NO bridge is ticking must still put the claim in doubt, so that after
        End & Accept (one numberless row under our serial) the service's own hang-up is refused."""
        link = self.rec.link
        self.phone._add(F.DIR_IN, F.ST.WAITING, None, None)
        self.phone.sync()
        self.phone.send_ring()
        await self.wait_calls(lambda cs: len(cs) == 2, "the waiting call")
        await until(lambda: any(c.identity_doubt for c in link.book.claims), timeout=3,
                    what="the claim in doubt once a second call was listed")
        self.phone.calls[:] = [self._active_row(1)]
        self.phone.sync()
        await self.wait_calls(lambda cs: len(cs) == 1, "one row left")
        rows = link.tracker.calls(listed_only=True)
        verdict = callsmod.decide("hangup", rows[0], rows, link.book, link.now())
        self.assertFalse(verdict.allowed, "the person's call must not be hung up")
        self.assertEqual(verdict.kind, "doubt")

    async def test_doubt_is_set_by_a_second_call_before_any_audio_attached(self):
        self.start()
        await self.with_audio()
        self.assertIsNone(self.rec.bridge)
        await self._doubt_without_a_bridge()

    async def test_doubt_is_set_by_a_second_call_after_an_audio_stop_kept_the_link_silent(self):
        self.start()
        handle, _ = await self.attached()
        await self.to_thread(self.handler.audio_stop, handle)
        self.assertIsNotNone(self.rec.sco, "a confirmed call's link stays up, silent")
        await self._doubt_without_a_bridge()

    async def test_doubt_is_set_by_a_second_call_after_the_bridge_retired_for_a_stall(self):
        self.start()
        await self.flowing()
        self.rec.bridge.retire("inbound stall")
        await self._doubt_without_a_bridge()

    async def test_a_waiting_caller_with_a_number_then_ours_ends_renumbered(self):
        rx, handle, bridge = await self._flowing_call()
        self.phone.ring(A.OTHER)
        await self.wait_calls(lambda cs: len(cs) == 2, "the second call")
        await asyncio.sleep(0.3)
        self.phone.calls[:] = [self._active_row(1, A.OTHER)]
        self.phone.sync()
        after = time.monotonic() + 0.2
        await asyncio.sleep(2.5)
        self.assertTrue(bridge.retired)
        self.assertEqual((len(self.nonzero(after)), len(rx.data(after))), (0, 0))


if __name__ == "__main__":
    unittest.main()
