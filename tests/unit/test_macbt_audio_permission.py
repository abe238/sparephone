"""calls.audio_permitted: the predicate that gates real call audio.

Pure logic, no Bumble, no I/O. The category (DIAL_BOUND and friends) still drives the SCO accept table;
audio permission is narrower and reads the claim's OWN status and serial. Numbers are fictitious (555-01xx).
"""
import itertools
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import calls as C  # noqa: E402

A = "+12065550100"
EMERGENCY = "911"


def call(serial=1, state="active", number=A, direction="outgoing", preexisting=False, listed=True):
    return C.Call(serial, C.path_for(serial), 1, state, number, direction, preexisting, listed)


def bound_dial(book, c, confirmed=True):
    claim = book.add_dial(c.number, 0.0)
    claim.serial = c.serial
    claim.expires = None
    if confirmed:
        book.confirm(claim, 0.0)
    return claim


class PermissionTests(unittest.TestCase):
    def setUp(self):
        self.book = C.ClaimBook()

    def permitted(self, calls):
        return C.audio_permitted(calls[0], calls, self.book, 1.0)

    def test_a_confirmed_bound_dial_may_carry_audio(self):
        c = call()
        bound_dial(self.book, c)
        self.assertTrue(self.permitted([c]))

    def test_a_dial_still_in_flight_never_may_although_its_category_is_dial_bound(self):
        c = call()
        bound_dial(self.book, c, confirmed=False)
        self.assertEqual(C.categorize(c, [c], self.book, 1.0)[0], C.DIAL_BOUND)
        self.assertFalse(self.permitted([c]))

    def test_an_unbound_dial_claim_never_may_even_when_confirmed(self):
        c = call(state="dialing")
        claim = self.book.add_dial(A, 0.0)
        self.book.confirm(claim, 0.0)
        self.assertEqual(C.categorize(c, [c], self.book, 1.0)[0], C.DIAL_UNBOUND)
        self.assertFalse(self.permitted([c]))
        self.assertFalse(C.audio_permitted(call(), [call()], self.book, 1.0))

    def test_an_answer_claim_needs_its_own_confirmation(self):
        c = call(direction="incoming")
        claim = self.book.add_answer(c, 0.0)
        self.assertFalse(self.permitted([c]))
        self.book.confirm(claim, 0.0)
        self.assertTrue(self.permitted([c]))

    def test_a_release_only_claim_never_may(self):
        c = call(direction="incoming")
        claim = self.book.add_answer(c, 0.0)
        self.book.confirm(claim, 0.0)
        self.book.release_only(claim)
        self.assertFalse(self.permitted([c]))

    def test_a_latched_loss_closes_it_for_good(self):
        c = call()
        claim = bound_dial(self.book, c)
        claim.audio_lost = True
        self.assertFalse(self.permitted([c]))

    def test_only_one_active_listed_call_not_an_emergency_number_and_no_loss_record(self):
        c = call()
        bound_dial(self.book, c)
        other = call(serial=2, state="held", number="+12065550111", direction="incoming")
        self.assertFalse(C.audio_permitted(c, [c, other], self.book, 1.0))
        self.assertFalse(self.permitted([call(state="held")]))
        self.assertFalse(self.permitted([call(listed=False)]))
        e = call(serial=3, number=EMERGENCY)
        bound_dial(self.book, e)
        self.assertFalse(self.permitted([e]))
        self.book.losses.append(C.LossRecord("outgoing", A, True, 0.0, 0.0, serial=c.serial))
        self.assertFalse(self.permitted([c]))

    def test_a_handset_call_has_no_claim_and_never_may(self):
        c = call(direction="incoming", preexisting=True)
        self.assertFalse(self.permitted([c]))
        self.assertFalse(self.permitted([call(serial=7, direction="incoming")]))

    def test_the_accept_table_is_unchanged_for_every_category(self):
        """Same-as-before: sco_decision and sco_violation still read the category, not the permission."""
        c = call()
        bound_dial(self.book, c, confirmed=False)
        decision = C.sco_decision([c], self.book, 1.0, ready=True, current_connection=True, peer_is_bond=True,
                                  handle_live=True)
        self.assertTrue(decision.accept)
        self.assertIsNone(C.sco_violation([c], self.book, 1.0))


if __name__ == "__main__":
    unittest.main()
