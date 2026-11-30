"""sparephone.macbt.calls: tracker, claims, the 5.4 decision table, audio decisions, D3.
Pure logic: no Bumble, no I/O, no clock. Phone numbers are fictitious (555-01xx)."""
import itertools
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import at, calls as C  # noqa: E402

A = "+12065550100"
B = "+12065550111"
Z = "+12065550122"


def E(idx, direction, stat, number="", number_type=None):
    """A ClccEntry built through the real parser, so the two modules agree."""
    params = [str(idx).encode(), b"1" if direction == "incoming" else b"0", str(stat).encode(), b"0", b"0"]
    if number or number_type:
        params += [number.encode(), str(number_type or 128).encode()]
    return at.parse_clcc(params)


def tracker():
    return C.CallTracker(serial_source=itertools.count(1).__next__)


def fresh(first=None):
    """A tracker past its first (preexisting) result."""
    t = tracker()
    t.apply_clcc(first or [], call=0, callsetup=0)
    return t


class TrackerTests(unittest.TestCase):
    def test_path_is_stable_while_the_call_lives(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        path = t.calls()[0].path
        self.assertEqual(path, "/bumble/c1")
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        t.apply_clcc([E(1, "incoming", 1, A)], call=1, callsetup=0)
        self.assertEqual([c.path for c in t.calls()], [path])
        self.assertEqual(t.calls()[0].state, "held")

    def test_idx_reuse_after_a_gap_gets_a_new_path_and_serials_are_never_reused(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        first = t.calls()[0].path
        t.apply_clcc([], call=0, callsetup=0)
        self.assertEqual(len(t.calls()), 1)      # one result without it: still reported
        t.apply_clcc([], call=0, callsetup=0)
        self.assertEqual(t.calls(), ())          # two consistent results: dropped
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        self.assertNotEqual(t.calls()[0].path, first)

    def test_a_returning_call_after_one_miss_is_a_new_call_and_the_old_one_is_not_left_behind(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        old = t.calls()[0]
        t.apply_clcc([], call=0, callsetup=0)
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        got = t.calls()
        self.assertEqual(len(got), 1)
        self.assertNotEqual(got[0].serial, old.serial)

    def test_a_ringing_row_with_no_number_never_inherits_the_number_pinned_from_an_earlier_call(self):
        """P-F2 (review): a hidden caller ringing on the idx a ringing caller just left must not be that caller."""
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        first = t.calls()[0]
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)       # next list: same idx, ringing, no number
        shown = [c for c in t.calls() if c.listed]
        self.assertEqual(len(shown), 1)
        self.assertNotEqual((shown[0].serial, shown[0].path), (first.serial, first.path))
        self.assertEqual(shown[0].number, "")
        book = C.ClaimBook()
        self.assertFalse(C.decide("hangup", shown[0], shown, book, 100.0, hidden_ok=False).allowed)

    def test_an_active_row_that_loses_its_number_is_still_the_same_call(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        first = t.calls()[0]
        t.apply_clcc([E(1, "incoming", 0)], call=1, callsetup=0)
        self.assertEqual([(c.serial, c.number) for c in t.calls()], [(first.serial, A)])

    def test_a_pinned_number_never_changes(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        first = t.calls()[0].serial
        t.apply_clcc([E(1, "incoming", 0, B)], call=1, callsetup=0)   # a different number: not the same call
        self.assertNotEqual([c.serial for c in t.calls() if c.number == B][0], first)
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        t.apply_clcc([E(1, "incoming", 0)], call=1, callsetup=0)      # the number vanished: still pinned
        self.assertEqual(t.calls()[0].number, A)
        self.assertEqual(t.calls()[0].serial, first)

    def test_same_line_in_another_format_is_the_same_call(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4, "2065550100", 128)], call=0, callsetup=1)
        s = t.calls()[0].serial
        t.apply_clcc([E(1, "incoming", 4, "12065550100", 145)], call=0, callsetup=1)
        self.assertEqual([c.serial for c in t.calls()], [s])

    def test_waiting_and_incoming_keep_the_path(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 5, A)], call=0, callsetup=1)
        s = t.calls()[0].serial
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        t.apply_clcc([E(1, "incoming", 5, A)], call=0, callsetup=1)
        self.assertEqual([c.serial for c in t.calls()], [s])

    def test_renumbering_fallback_when_one_call_left_and_one_remains(self):
        t = fresh()
        t.apply_clcc([E(1, "outgoing", 0, A), E(2, "incoming", 5, B)], call=1, callsetup=1)
        by = {c.number: c.serial for c in t.calls()}
        t.apply_clcc([E(1, "incoming", 0, B)], call=1, callsetup=0)   # the active call ended; waiting became idx 1
        got = t.calls()
        self.assertEqual([c.serial for c in got if c.number == B], [by[B]])
        self.assertEqual(got[0].state, "active")

    def test_renumbering_is_refused_when_ambiguous(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A), E(2, "incoming", 1, B)], call=1, callsetup=0)
        before = {c.serial for c in t.calls()}
        t.apply_clcc([E(3, "incoming", 0, A), E(4, "incoming", 1, B)], call=1, callsetup=0)
        self.assertTrue(before.isdisjoint({c.serial for c in t.calls() if c.idx in (3, 4)}))

    def test_a_disallowed_transition_is_a_new_call(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        s = t.calls()[0].serial
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)   # active back to ringing: not the same call
        self.assertNotIn(s, [c.serial for c in t.calls() if c.state == "incoming"])

    def test_direction_change_is_a_new_call(self):
        t = fresh()
        t.apply_clcc([E(1, "outgoing", 3, A)], call=0, callsetup=3)
        s = t.calls()[0].serial
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        self.assertNotIn(s, [c.serial for c in t.calls() if c.direction == "incoming"])

    def test_dial_progression_keeps_the_path(self):
        t = fresh()
        for stat, call, setup in ((2, 0, 2), (3, 0, 3), (0, 1, 0)):
            t.apply_clcc([E(1, "outgoing", stat, A)], call=call, callsetup=setup)
        self.assertEqual(len({c.serial for c in t.calls()}), 1)
        self.assertEqual(t.calls()[0].state, "active")

    def test_contradiction_with_the_indicators_changes_nothing_and_says_so(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        before = t.calls()
        self.assertFalse(t.apply_clcc([], call=1, callsetup=0))                              # empty while call=1
        self.assertFalse(t.apply_clcc([], call=0, callsetup=1))                              # empty while callsetup=1
        self.assertEqual(t.calls(), before)
        t2 = fresh()
        self.assertFalse(t2.apply_clcc([E(1, "incoming", 0, A)], call=0, callsetup=0))       # a call while both are 0
        self.assertEqual(t2.calls(), ())
        self.assertTrue(t2.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0))

    def test_a_contradiction_does_not_count_toward_the_drop(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        t.apply_clcc([], call=0, callsetup=0)       # consistent miss 1
        t.apply_clcc([], call=1, callsetup=0)       # contradiction: ignored
        self.assertEqual(len(t.calls()), 1)
        t.apply_clcc([], call=0, callsetup=0)       # consistent miss 2
        self.assertEqual(t.calls(), ())

    def test_unknown_indicators_do_not_veto_a_result(self):
        t = fresh()
        t.call_ind = t.callsetup_ind = None
        self.assertTrue(t.apply_clcc([E(1, "incoming", 0, A)]))

    def test_first_result_of_an_epoch_is_preexisting_and_later_ones_are_not(self):
        t = tracker()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        self.assertTrue(t.calls()[0].preexisting)
        t.apply_clcc([E(1, "incoming", 0, A), E(2, "outgoing", 3, B)], call=1, callsetup=3)
        self.assertEqual({c.number: c.preexisting for c in t.calls()}, {A: True, B: False})
        t.new_epoch()
        self.assertEqual(t.calls(), ())
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        self.assertTrue(t.calls()[0].preexisting)
        self.assertEqual(t.epoch, 1)

    def test_an_inconsistent_first_result_does_not_use_up_the_preexisting_window(self):
        t = tracker()
        self.assertFalse(t.apply_clcc([], call=1, callsetup=0))
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        self.assertTrue(t.calls()[0].preexisting)

    def test_type_145_gets_a_plus_and_a_clcc_number_wins_over_clip(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4, "12065550100", 145)], call=0, callsetup=1)
        self.assertEqual(t.calls()[0].number, "+12065550100")
        self.assertTrue(t.note_clip(B))
        self.assertEqual(t.calls()[0].number, "+12065550100")

    def test_clip_binds_to_the_one_incoming_call(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        self.assertEqual(t.calls()[0].number, "")
        self.assertTrue(t.note_clip(A))
        self.assertEqual(t.calls()[0].number, A)
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)      # the next CLCC still has no number
        self.assertEqual(t.calls()[0].number, A)

    def test_a_clip_from_call_a_never_appears_on_call_b(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        t.note_clip(A)
        t.apply_clcc([], call=0, callsetup=0)
        t.note_indicators(callsetup=0)
        t.apply_clcc([], call=0, callsetup=0)
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        self.assertEqual(t.calls()[0].number, "")

    def test_the_stored_clip_drops_when_the_call_leaves_incoming_or_callsetup_clears(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        t.note_clip(A)
        t.apply_clcc([E(1, "incoming", 0)], call=1, callsetup=0)
        self.assertEqual(t.calls()[0].number, "")
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        t.note_clip(A)
        t.note_indicators(callsetup=0)
        self.assertEqual(t.calls()[0].number, "")

    def test_clip_with_zero_or_two_incoming_calls_is_discarded(self):
        t = fresh()
        self.assertFalse(t.note_clip(A))                               # none tracked
        t.apply_clcc([E(1, "incoming", 4), E(2, "incoming", 4)], call=0, callsetup=1)
        self.assertFalse(t.note_clip(A))                               # two incoming
        self.assertEqual([c.number for c in t.calls()], ["", ""])
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=0)
        self.assertFalse(t.note_clip(A))                               # callsetup not 1
        self.assertFalse(t.note_clip(""))                              # nothing to bind

    def test_clip_does_not_survive_a_new_epoch(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        t.note_clip(A)
        t.new_epoch()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        self.assertEqual(t.calls()[0].number, "")

    def test_default_serials_are_process_wide_and_never_repeat(self):
        t1, t2 = C.CallTracker(), C.CallTracker()
        for t in (t1, t2):
            t.apply_clcc([], call=0, callsetup=0)
            t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        self.assertNotEqual(t1.calls()[0].path, t2.calls()[0].path)


# --- the decision table -----------------------------------------------------------------------

def mk(serial=1, state="active", number=A, direction="incoming", pre=False, idx=None):
    return C.Call(serial, C.path_for(serial), idx or serial, state, number, direction, pre)


NOW = 1000.0
STATES = ("active", "held", "dialing", "alerting", "incoming", "waiting")


def scenario(cat, state):
    """(call, calls, book) for one category in one state; None when that pairing cannot exist."""
    book = C.ClaimBook()
    direction = "outgoing" if cat in (C.DIAL_BOUND, C.DIAL_UNBOUND) else "incoming"
    call = mk(1, state, A, direction, pre=cat == C.PREEXISTING)
    if cat == C.UNCLAIMED_INCOMING and state != "incoming":
        return None
    if cat == C.UNCLAIMED_OTHER and state == "incoming":
        return None         # a lone unclaimed ringing call is UNCLAIMED_INCOMING
    if cat == C.DIAL_UNBOUND and state not in ("dialing", "alerting"):
        return None
    if cat == C.ANSWER_IN_FLIGHT:
        book.add_answer(call, NOW)
    elif cat == C.CLAIM_CONFIRMED:
        book.confirm(book.add_answer(call, NOW), NOW)
    elif cat == C.CLAIM_RELEASE_ONLY:
        book.release_only(book.add_answer(call, NOW))
    elif cat == C.DIAL_BOUND:
        cl = book.add_dial(A, NOW)
        cl.serial, cl.expires = 1, None
        book.confirm(cl, NOW)
    elif cat == C.DIAL_UNBOUND:
        book.confirm(book.add_dial(A, NOW), NOW)
    elif cat == C.CLAIM_END_ONLY:
        book.confirm(book.add_dial(A, NOW), NOW)
        book.on_link_lost(NOW, 1e9)
        book.losses[0].serial = 1
    return call, [call], book


CATS = (C.PREEXISTING, C.UNCLAIMED_INCOMING, C.UNCLAIMED_OTHER, C.ANSWER_IN_FLIGHT, C.CLAIM_RELEASE_ONLY,
        C.CLAIM_CONFIRMED, C.DIAL_BOUND, C.DIAL_UNBOUND, C.CLAIM_END_ONLY)


def expected(action, cat, state):
    if action == "answer":
        return cat == C.UNCLAIMED_INCOMING
    if action == "hangup":
        return cat in (C.UNCLAIMED_INCOMING, C.CLAIM_CONFIRMED, C.DIAL_BOUND, C.DIAL_UNBOUND)
    if action == "hangup_all":
        return cat in (C.CLAIM_CONFIRMED, C.DIAL_BOUND, C.DIAL_UNBOUND)
    if action == "send_tone":
        return cat in (C.CLAIM_CONFIRMED, C.DIAL_BOUND) and state == "active"
    raise AssertionError


class DecisionTableTests(unittest.TestCase):
    def test_full_matrix_over_category_and_state(self):
        checked = 0
        for cat in CATS:
            for state in STATES:
                sc = scenario(cat, state)
                if sc is None:
                    continue
                call, calls, book = sc
                self.assertEqual(C.categorize(call, calls, book, NOW + 1)[0], cat, (cat, state))
                for action in ("answer", "hangup", "hangup_all", "send_tone"):
                    got = C.decide(action, call, calls, book, NOW + 1)
                    self.assertEqual(got.allowed, expected(action, cat, state), (action, cat, state, got))
                    checked += 1
        self.assertGreater(checked, 150)

    def test_audio_matrix(self):
        for cat in CATS:
            sc = scenario(cat, "dialing" if cat == C.DIAL_UNBOUND else "incoming" if cat == C.UNCLAIMED_INCOMING
                          else "active")
            call, calls, book = sc
            d = C.sco_decision(calls, book, NOW + 1, ready=True, current_connection=True, peer_is_bond=True,
                               handle_live=True)
            self.assertEqual(d.accept, cat in C.OWNED, cat)

    def test_a_call_in_doubt_is_ended_only_through_a_row_that_carries_its_own_number(self):
        """Design review B1: after a second call, the tracker's serial may name the person's call (a numberless row
        continues a pinned one), so AT+CHUP and tones need the row itself to carry the claim's number."""
        call, _, book = scenario(C.CLAIM_CONFIRMED, "active")
        claim = book.claim_for(call.serial)
        claim.identity_doubt = True
        # the tracker reports the pinned number, but the row had none: a different call under our serial
        aliased = C.Call(call.serial, call.path, call.idx, "active", call.number, call.direction, call.preexisting,
                         row_number="")
        for action in ("hangup", "hangup_all", "send_tone"):
            d = C.decide(action, aliased, [aliased], book, NOW)
            self.assertFalse(d.allowed, action)
            self.assertIsInstance(d.error(action), (C.HangupRefused, C.ToneRefused))
        other = C.Call(call.serial, call.path, call.idx, "active", call.number, call.direction, call.preexisting,
                       row_number=B)
        self.assertFalse(C.decide("hangup", other, [other], book, NOW).allowed, "another number is not ours either")
        ours = C.Call(call.serial, call.path, call.idx, "active", call.number, call.direction, call.preexisting,
                      row_number=claim.number)
        for action in ("hangup", "hangup_all", "send_tone"):
            self.assertTrue(C.decide(action, ours, [ours], book, NOW).allowed, action)
        claim.identity_doubt = False                       # no doubt: the numberless row is the tracker's business as before
        self.assertTrue(C.decide("hangup", aliased, [aliased], book, NOW).allowed)

    def test_the_tracker_reports_the_number_each_row_itself_carried(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        self.assertEqual(t.calls()[0].row_number, A)
        t.apply_clcc([E(1, "incoming", 0)], call=1, callsetup=0)                         # the row loses its number
        self.assertEqual((t.calls()[0].number, t.calls()[0].row_number), (A, ""))        # remembered, but not carried

    def test_a_second_call_blocks_owned_hangups_and_tones(self):
        call, _, book = scenario(C.CLAIM_CONFIRMED, "active")
        other = mk(2, "waiting", B)
        calls = [call, other]
        d = C.decide("hangup", call, calls, book, NOW)
        self.assertFalse(d.allowed)
        self.assertIsInstance(d.error("hangup"), C.MultipleCalls)
        self.assertFalse(C.decide("hangup_all", None, calls, book, NOW).allowed)
        self.assertIsInstance(C.decide("hangup_all", None, calls, book, NOW).error("hangup_all"), C.MultipleCalls)
        self.assertFalse(C.decide("send_tone", call, calls, book, NOW).allowed)

    def test_a_call_that_is_not_in_the_fresh_list_is_gone(self):
        book = C.ClaimBook()
        d = C.decide("hangup", None, [], book, NOW)
        self.assertFalse(d.allowed)
        self.assertIsInstance(d.error("hangup"), C.CallGone)
        self.assertIsInstance(C.decide("answer", None, [], book, NOW).error("answer"), C.CallGone)
        self.assertIsInstance(C.decide("hangup_all", None, [], book, NOW).error("hangup_all"), C.CallGone)

    def test_unclaimed_incoming_needs_to_be_the_only_call_and_not_an_emergency_number(self):
        book = C.ClaimBook()
        ring = mk(1, "incoming", A)
        self.assertTrue(C.decide("answer", ring, [ring], book, NOW).allowed)
        two = [ring, mk(2, "waiting", B)]
        self.assertFalse(C.decide("answer", ring, two, book, NOW).allowed)
        self.assertFalse(C.decide("hangup", ring, two, book, NOW).allowed)
        for number in ("911", "+112", "0000911", "12345"):
            sos = mk(1, "incoming", number)
            for action in ("answer", "hangup"):
                self.assertFalse(C.decide(action, sos, [sos], book, NOW).allowed, (action, number))

    def test_a_preexisting_call_is_never_touched_even_if_it_is_ringing(self):
        book = C.ClaimBook()
        ring = mk(1, "incoming", A, pre=True)
        for action in ("answer", "hangup", "hangup_all", "send_tone"):
            self.assertFalse(C.decide(action, ring, [ring], book, NOW).allowed, action)

    def test_claim_release_only_and_in_flight_refuse_everything(self):
        for cat in (C.ANSWER_IN_FLIGHT, C.CLAIM_RELEASE_ONLY, C.CLAIM_END_ONLY):
            call, calls, book = scenario(cat, "active")
            for action in ("answer", "hangup", "hangup_all", "send_tone"):
                self.assertFalse(C.decide(action, call, calls, book, NOW).allowed, (cat, action))

    def test_decision_errors_are_refusals_with_fixed_text(self):
        call, calls, book = scenario(C.PREEXISTING, "incoming")
        for action, cls in (("answer", C.AnswerRefused), ("hangup", C.HangupRefused), ("send_tone", C.ToneRefused)):
            err = C.decide(action, call, calls, book, NOW).error(action)
            self.assertIsInstance(err, cls)
            self.assertTrue(err.before_push)
            self.assertNotIn("206", str(err))

    def test_unknown_action_raises(self):
        with self.assertRaises(ValueError):
            C.decide("transfer", mk(), [mk()], C.ClaimBook(), NOW)


class GhostTests(unittest.TestCase):
    """A call missing from the latest consistent result is still reported for one round, but never acted on."""

    def ghost(self, first_stat, call_ind, setup):
        t = fresh()
        t.apply_clcc([E(1, "incoming", first_stat, A)], call=call_ind, callsetup=setup)
        serial = t.calls()[0].serial
        t.apply_clcc([], call=0, callsetup=0)
        g = t.calls()[0]
        self.assertEqual((g.serial, g.listed), (serial, False))
        return t, g

    def test_calls_marks_ghosts_and_listed_only_hides_them(self):
        t, ghost = self.ghost(4, 0, 1)
        self.assertEqual(t.calls(listed_only=True), ())
        self.assertEqual(len(t.calls()), 1)

    def test_answer_and_hangup_of_a_ghost_are_gone(self):
        t, ghost = self.ghost(4, 0, 1)
        for action in ("answer", "hangup"):
            d = C.decide(action, ghost, t.calls(), C.ClaimBook(), NOW)
            self.assertFalse(d.allowed, action)
            self.assertEqual(d.kind, "gone", action)
            self.assertIsInstance(d.error(action), C.CallGone)

    def test_hangup_all_and_tones_of_a_confirmed_ghost_are_refused(self):
        t = fresh()
        t.apply_clcc([E(1, "incoming", 0, A)], call=1, callsetup=0)
        book = C.ClaimBook()
        book.confirm(book.add_answer(t.calls()[0], NOW), NOW)
        self.assertTrue(C.decide("send_tone", t.calls()[0], t.calls(), book, NOW).allowed)
        t.apply_clcc([], call=0, callsetup=0)
        ghost = t.calls()[0]
        self.assertFalse(C.decide("hangup", ghost, t.calls(), book, NOW).allowed)
        self.assertFalse(C.decide("hangup_all", None, t.calls(), book, NOW).allowed)
        self.assertFalse(C.decide("send_tone", ghost, t.calls(), book, NOW).allowed)

    def test_a_ghost_does_not_count_as_a_second_call(self):
        t = fresh()
        t.apply_clcc([E(1, "outgoing", 0, A), E(2, "incoming", 5, B)], call=1, callsetup=1)
        book = C.ClaimBook()
        mine = t.calls()[0]
        book.confirm(book.add_answer(mine, NOW), NOW)
        t.apply_clcc([E(1, "outgoing", 0, A)], call=1, callsetup=0)     # the waiting call went away
        self.assertEqual(len(t.calls()), 2)                              # one ghost
        self.assertTrue(C.decide("hangup", mine, t.calls(), book, NOW).allowed)


class ReleasedAnswerMemoryTests(unittest.TestCase):
    """B: a call missing from consistent lists, then back under a new serial, must not be answered twice."""

    def vanished(self, number, state_after=None):
        """A tracker and book where an answer claim went release_only and its call dropped out of the list."""
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4, number)], call=0, callsetup=1)
        book = C.ClaimBook()
        call = t.calls()[0]
        book.release_only(book.add_answer(call, NOW))
        for i in range(C.DROP_AFTER):
            t.apply_clcc([], call=0, callsetup=0)
            book.prune(t.calls(), NOW + i)
        self.assertEqual(book.claims, [])                       # the claim is gone, as before
        return t, book

    def reappear(self, t, number):
        t.apply_clcc([E(1, "incoming", 4, number)], call=0, callsetup=1)
        return t.calls()[0]

    def test_the_same_number_back_inside_the_window_is_not_answered_again(self):
        t, book = self.vanished(A)
        again = self.reappear(t, A)
        self.assertNotEqual(again.serial, 1)
        d = C.decide("answer", again, t.calls(), book, NOW + 3)
        self.assertFalse(d.allowed)

    def test_a_hidden_caller_back_inside_the_window_is_not_answered_again(self):
        t, book = self.vanished("")
        again = self.reappear(t, "")
        self.assertFalse(C.decide("answer", again, t.calls(), book, NOW + 3).allowed)

    def test_the_same_number_after_the_window_may_be_answered(self):
        t, book = self.vanished(A)
        again = self.reappear(t, A)
        self.assertTrue(C.decide("answer", again, t.calls(), book, NOW + C.RELEASED_MEMORY_SECONDS + 5).allowed)

    def test_a_different_known_number_is_not_blocked(self):
        t, book = self.vanished(A)
        other = self.reappear(t, B)
        self.assertTrue(C.decide("answer", other, t.calls(), book, NOW + 3).allowed)

    def test_a_new_link_epoch_forgets_the_memory(self):
        t, book = self.vanished(A)
        book.on_link_lost(NOW + 3, 1e9)
        again = self.reappear(t, A)
        self.assertTrue(C.decide("answer", again, t.calls(), book, NOW + 4).allowed)

    def test_a_confirmed_or_discarded_claim_leaves_no_memory(self):
        for settle in ("confirm", "discard"):
            t = fresh()
            t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
            book = C.ClaimBook()
            claim = book.add_answer(t.calls()[0], NOW)
            getattr(book, settle)(claim, NOW) if settle == "confirm" else book.discard(claim)
            for i in range(C.DROP_AFTER):
                t.apply_clcc([], call=0, callsetup=0)
                book.prune(t.calls(), NOW + i)
            again = self.reappear(t, A)
            self.assertTrue(C.decide("answer", again, t.calls(), book, NOW + 3).allowed, settle)


class HiddenCallerTests(unittest.TestCase):
    def test_hidden_number_is_not_declined_until_an_hour_of_ready(self):
        call = mk(1, "incoming", "")
        book = C.ClaimBook()
        gate = C.HiddenCallerGate()
        self.assertFalse(gate.allows_decline(NOW))                         # never ready
        gate.ready(NOW)
        gate.ready(NOW + 5)                                                # a second ready does not restart it
        self.assertFalse(C.decide("hangup", call, [call], book, NOW + 3599, hidden_ok=gate.allows_decline(NOW + 3599)).allowed)
        self.assertTrue(C.decide("hangup", call, [call], book, NOW + 3600, hidden_ok=gate.allows_decline(NOW + 3600)).allowed)
        gate.lost()
        self.assertFalse(gate.allows_decline(NOW + 7200))
        gate.ready(NOW + 7200)
        self.assertFalse(gate.allows_decline(NOW + 7200 + 3599))
        self.assertTrue(gate.allows_decline(NOW + 7200 + 3600))

    def test_a_known_number_is_declined_regardless_of_the_gate(self):
        call = mk(1, "incoming", A)
        self.assertTrue(C.decide("hangup", call, [call], C.ClaimBook(), NOW, hidden_ok=False).allowed)

    def test_hold_zero_disables_the_gate(self):
        self.assertTrue(C.HiddenCallerGate(hold=0).allows_decline(NOW))


class DialClaimTests(unittest.TestCase):
    def outgoing(self, serial=1, state="alerting", number="", pre=False):
        return mk(serial, state, number, "outgoing", pre)

    def test_binds_by_number_to_the_first_new_outgoing_call(self):
        book = C.ClaimBook()
        claim = book.add_dial(A, NOW)
        pre = self.outgoing(1, "active", A, pre=True)
        other = self.outgoing(2, "alerting", B)
        mine = self.outgoing(3, "alerting", "2065550100")
        self.assertEqual(book.bind([pre, other, mine], NOW + 1), 1)
        self.assertEqual(claim.serial, 3)

    def test_binds_the_only_outgoing_call_without_a_number(self):
        book = C.ClaimBook()
        claim = book.add_dial(A, NOW)
        book.confirm(claim, NOW)
        self.assertEqual(book.bind([self.outgoing(1, "dialing", "")], NOW + 20), 1)
        self.assertEqual(claim.serial, 1)

    def test_never_binds_a_call_with_a_different_number_or_an_incoming_one(self):
        book = C.ClaimBook()
        claim = book.add_dial(A, NOW)
        self.assertEqual(book.bind([self.outgoing(1, "alerting", B)], NOW + 1), 0)
        self.assertEqual(book.bind([mk(1, "alerting", "", "incoming")], NOW + 1), 0)
        self.assertIsNone(claim.serial)

    def test_unbound_row_works_at_20_seconds_after_ok_and_expires_at_30(self):
        book = C.ClaimBook()
        book.confirm(book.add_dial(A, NOW), NOW + 3)         # sent at NOW, OK at NOW+3: lives to NOW+33
        call = self.outgoing(1, "alerting", "")
        self.assertEqual(C.categorize(call, [call], book, NOW + 3 + 20)[0], C.DIAL_UNBOUND)
        self.assertEqual(C.categorize(call, [call], book, NOW + 3 + 30)[0], C.DIAL_UNBOUND)
        self.assertEqual(C.categorize(call, [call], book, NOW + 3 + 30.5)[0], C.UNCLAIMED_OTHER)
        self.assertEqual(book.bind([call], NOW + 3 + 31), 0)
        self.assertEqual(book.claims, [])

    def test_in_flight_dial_keeps_30_seconds_from_the_send(self):
        book = C.ClaimBook()
        book.add_dial(A, NOW)
        call = self.outgoing(1, "dialing", "")
        self.assertEqual(C.categorize(call, [call], book, NOW + 29)[0], C.DIAL_UNBOUND)
        self.assertEqual(C.categorize(call, [call], book, NOW + 31)[0], C.UNCLAIMED_OTHER)

    def test_bound_claim_does_not_expire_and_is_pruned_with_its_call(self):
        book = C.ClaimBook()
        claim = book.add_dial(A, NOW)
        book.bind([self.outgoing(1, "alerting", A)], NOW + 1)
        book.expire(NOW + 3600)
        self.assertEqual(book.claims, [claim])
        book.prune([self.outgoing(2, "active", B)], NOW + 3601)
        self.assertEqual(book.claims, [])

    def test_unbound_row_needs_the_only_call_to_be_dialing_or_alerting(self):
        book = C.ClaimBook()
        book.add_dial(A, NOW)
        ringing = self.outgoing(1, "active", "")
        self.assertEqual(C.categorize(ringing, [ringing], book, NOW)[0], C.UNCLAIMED_OTHER)
        a, b = self.outgoing(1, "alerting", ""), mk(2, "active", B)
        self.assertEqual(C.categorize(a, [a, b], book, NOW)[0], C.UNCLAIMED_OTHER)


WALL = 5_000_000.0      # the wall clock at the time NOW; the two clocks advance together unless a test says otherwise


def rows_of(*specs):
    """ClccEntry rows through the real parser: (idx, direction, state name, number[, mpty])."""
    stat = {"active": 0, "held": 1, "dialing": 2, "alerting": 3, "incoming": 4, "waiting": 5}
    out = []
    for spec in specs:
        idx, direction, state, number = spec[:4]
        params = [str(idx).encode(), b"1" if direction == "incoming" else b"0", str(stat[state]).encode(), b"0",
                  str(spec[4] if len(spec) > 4 else 0).encode()]
        if number:
            params += [number.encode(), b"128"]
        out.append(at.parse_clcc(params))
    return out


def listed(rows, first=100):
    """The tracker's calls for these rows (serials first, first+1, ...), as apply_clcc would hand them to judge."""
    return [C.Call(first + i, C.path_for(first + i), r.idx, r.state, r.number, r.direction, True)
            for i, r in enumerate(rows)]


def agreeing(rows):
    """The (call, callsetup, callheld) a phone that really is in the state of these rows reports."""
    held = [r for r in rows if r.state == "held"]
    setup = [r for r in rows if r.state in ("dialing", "alerting", "incoming", "waiting")]
    live = [r for r in rows if r.state == "active"]
    return (1 if live or held else 0, 1 if setup else 0, (1 if live else 2) if held else 0)


def judge(book, rows, gap=61, wall_gap=None, ind=None):
    """The first call list of a new link, `gap` seconds after the loss (the wall clock agrees unless `wall_gap` says,
    the indicators agree with the rows unless `ind` says)."""
    return book.judge(rows, listed(rows), LOST + gap, WALL + (gap if wall_gap is None else wall_gap),
                      agreeing(rows) if ind is None else ind)


LOST = NOW + 40         # the call was about 40 s old at the loss (the hardware call was about 30 s)


def lost_dial(confirmed=True, number=A, view=None):
    book = C.ClaimBook()
    claim = book.add_dial(number, NOW)
    if confirmed:
        book.confirm(claim, NOW + 0.4)
    claim.serial, claim.expires = 1, None        # bound to its call, as the hardware call was
    book.on_link_lost(LOST, WALL, view)
    return book


def lost_answer(status="confirmed", number=A, view=None):
    book = C.ClaimBook()
    claim = book.add_answer(mk(1, "incoming", number), NOW)
    book.confirm(claim, NOW + 1)
    if status == "release_only":
        book.release_only(claim)
    if status == "in_flight":
        claim.status = C.IN_FLIGHT
    book.on_link_lost(LOST, WALL, view)
    return book


class LossRecordTests(unittest.TestCase):
    """The link-loss rules and the review repairs: one record per stranded call."""

    def test_a_claim_becomes_one_record_with_both_clocks_and_no_claim_is_left(self):
        book = lost_dial()
        self.assertEqual(book.claims, [])
        (rec,) = book.losses
        self.assertEqual((rec.direction, rec.number, rec.lost_at, rec.lost_wall), ("outgoing", A, LOST, WALL))
        self.assertEqual((rec.active, rec.report_only, rec.written, rec.serial), (True, False, False, None))
        self.assertEqual(book.loss_times(), ((LOST, WALL),))
        (rec,) = lost_answer().losses
        self.assertEqual((rec.direction, rec.report_only), ("incoming", False))

    def test_the_hardware_trace_returns_61_seconds_after_the_loss_and_is_ended_once(self):
        book = lost_dial()
        (rec,) = book.losses
        self.assertIs(judge(book, rows_of((1, "outgoing", "active", A))), rec)
        self.assertEqual(rec.serial, 100)
        calls = listed(rows_of((1, "outgoing", "active", A)))
        self.assertEqual(C.categorize(calls[0], calls, book, LOST + 61)[0], C.CLAIM_END_ONLY)
        self.assertIsNone(judge(book, rows_of((1, "outgoing", "active", A)), 62))      # judged: never a second time

    def test_an_answered_call_is_ended_once_in_the_same_way(self):
        book = lost_answer()
        (rec,) = book.losses
        self.assertIs(judge(book, rows_of((1, "incoming", "active", A))), rec)
        self.assertIsNone(judge(book, rows_of((1, "incoming", "active", A)), 62))

    def test_the_truth_table_of_what_is_listed_on_return(self):
        """(label, rows, gap, wall gap, book maker, outcome): end, report (record stays, never ended) or gone."""
        act = lambda *r: rows_of((1, "outgoing", "active", A), *r)
        table = [
            ("the same call, active", act(), 61, None, lost_dial, "end"),
            ("held, the call was active", rows_of((1, "outgoing", "held", A)), 61, None, lost_dial, "end"),
            ("exactly 180 s", act(), 180, None, lost_dial, "end"),
            ("181 s on the monotonic clock", act(), 181, 61, lost_dial, "report"),
            ("181 s on the wall clock only (the Mac slept)", act(), 61, 181, lost_dial, "report"),
            ("three hours of wall clock, none of monotonic", act(), 5, 3 * 3600, lost_dial, "report"),
            ("the wall clock went backward", act(), 61, -10, lost_dial, "report"),
            ("two rows, one of them ours", act() + rows_of((2, "incoming", "waiting", B)), 61, None, lost_dial, "report"),
            ("dialing: a redial", rows_of((1, "outgoing", "dialing", A)), 61, None, lost_dial, "report"),
            ("alerting: a redial", rows_of((1, "outgoing", "alerting", A)), 61, None, lost_dial, "report"),
            ("a multiparty row", rows_of((1, "outgoing", "active", A, 1)), 61, None, lost_dial, "report"),
            ("a different number", rows_of((1, "outgoing", "active", B)), 61, None, lost_dial, "gone"),
            ("no number in this reading", rows_of((1, "outgoing", "active", "")), 61, None, lost_dial, "report"),
            ("an incoming call", rows_of((1, "incoming", "active", A)), 61, None, lost_dial, "gone"),
            ("the call is gone", [], 61, None, lost_dial, "gone"),
            ("a dial the phone never confirmed", act(), 61, None, lambda: lost_dial(confirmed=False), "report"),
            ("an unconfirmed answer", rows_of((1, "incoming", "active", A)), 61, None,
             lambda: lost_answer("release_only"), "report"),
            ("an answer with no OK", rows_of((1, "incoming", "active", A)), 61, None,
             lambda: lost_answer("in_flight"), "report"),
            ("an answered call, held, after the window", rows_of((1, "incoming", "held", A)), 181, 181, lost_answer, "report"),
            ("an answered call with a waiting call", rows_of((1, "incoming", "active", A), (2, "incoming", "waiting", B)),
             61, None, lost_answer, "report"),
            ("an answered call ringing again", rows_of((1, "incoming", "incoming", A)), 61, None, lost_answer, "gone"),
            ("a hidden caller", rows_of((1, "incoming", "active", "")), 61, None,
             lambda: lost_answer(number=""), "report"),
            ("a hidden caller, now with a number", rows_of((1, "incoming", "active", A)), 61, None,
             lambda: lost_answer(number=""), "gone"),
            ("an emergency number", rows_of((1, "incoming", "active", "911")), 61, None,
             lambda: lost_answer(number="911"), "report"),
        ]
        for label, rows, gap, wall_gap, make, outcome in table:
            book = make()
            (rec,) = book.losses
            ended = judge(book, rows, gap, wall_gap)
            got = "end" if ended is rec else "report" if rec in book.losses else "gone"
            self.assertEqual(got, outcome, label)
            if got == "report":
                self.assertTrue(rec.report_only, label)

    def test_a_dialed_call_never_seen_active_may_return_active_but_not_held(self):
        view = (0, [mk(1, "alerting", A, "outgoing")])      # listed alerting and the call indicator says none active
        book = lost_dial(view=view)
        self.assertFalse(book.losses[0].active)
        self.assertEqual(judge(book, rows_of((1, "outgoing", "held", A))), None)
        book = lost_dial(view=view)
        self.assertIs(judge(book, rows_of((1, "outgoing", "active", A))), book.losses[0])

    def test_was_active_is_decided_at_the_loss_and_unknown_counts_as_active(self):
        claim_serial = 1
        book = C.ClaimBook()
        claim = book.add_dial(A, NOW)
        book.confirm(claim, NOW)
        claim.serial = claim_serial
        cases = [
            ("listed active", (0, [mk(1, "active", A, "outgoing")]), True),
            ("listed alerting, the indicator says a call is active (the list is a poll behind)",
             (1, [mk(1, "alerting", A, "outgoing")]), True),
            ("listed alerting, the indicator says none", (0, [mk(1, "alerting", A, "outgoing")]), False),
            ("not in the list at all", (0, []), True),
            ("no view", None, True),
        ]
        for label, view, expected in cases:
            copy = C.ClaimBook()
            copy.claims = [claim]
            copy.on_link_lost(LOST, WALL, view)
            self.assertIs(copy.losses[0].active, expected, label)

    def test_on_link_lost_is_idempotent_and_a_later_loss_never_moves_the_time(self):
        book = lost_answer()
        book.on_link_lost(LOST + 100, WALL + 100)
        book.on_link_lost(LOST + 150, WALL + 150)
        self.assertEqual(len(book.losses), 1)
        self.assertEqual(book.loss_times(), ((LOST, WALL),))

    def test_a_record_survives_epochs_that_never_applied_a_list(self):
        book = lost_answer()
        for gap in (10, 70, 150):                           # three links that were lost again before a list was applied
            book.on_link_lost(LOST + gap, WALL + gap)
        self.assertIs(judge(book, rows_of((1, "incoming", "active", A)), 170), book.losses[0])

    def test_a_second_loss_keeps_an_answered_call_exactly_as_it_keeps_a_dialed_one(self):
        """P-F1 (review): the old answered-call memory was wiped by a second loss; the dial twin survived."""
        for make in (lost_answer, lost_dial):
            book = make()
            book.on_link_lost(LOST + 5, WALL + 5)        # a link lost again before any list applied
            book.on_link_lost(LOST + 9, WALL + 9)
            (rec,) = book.losses
            self.assertEqual((rec.lost_at, rec.lost_wall, rec.report_only), (LOST, WALL, False), make.__name__)
            direction = "incoming" if make is lost_answer else "outgoing"
            self.assertIs(judge(book, rows_of((1, direction, "active", A)), 20), rec, make.__name__)

    def test_expiry_makes_a_record_report_only_not_gone_while_the_call_is_listed(self):
        book = lost_dial()
        self.assertIsNone(judge(book, rows_of((1, "outgoing", "active", A)), 500))
        self.assertTrue(book.losses[0].report_only)
        judge(book, [], 501)                                # a later list without the call ends the record
        self.assertEqual(book.losses, [])

    def test_a_written_record_stays_until_a_list_no_longer_shows_the_call(self):
        book = lost_dial()
        (rec,) = book.losses
        self.assertIs(judge(book, rows_of((1, "outgoing", "active", A))), rec)
        rec.written = True                                  # the one write was used (the phone's OK proves nothing)
        for second in (62, 63, 64):
            self.assertIsNone(judge(book, rows_of((1, "outgoing", "active", A)), second))
            self.assertEqual(book.losses, [rec])
        book.on_link_lost(LOST + 70, WALL + 70)             # a second loss: still written, still reported
        self.assertIsNone(judge(book, rows_of((1, "outgoing", "active", A)), 80))
        self.assertEqual((book.losses, rec.written), ([rec], True))
        judge(book, [], 81)
        self.assertEqual(book.losses, [])

    def test_only_one_record_is_ended_for_one_call(self):
        book = lost_dial()
        book.claims = [C.Claim(None, C.DIAL, A, C.CONFIRMED, NOW)]
        book.on_link_lost(LOST + 1, WALL + 1)               # two records for the same number
        self.assertEqual(len(book.losses), 2)
        first = judge(book, rows_of((1, "outgoing", "active", A)))
        self.assertIs(first, book.losses[0])
        self.assertTrue(book.losses[1].report_only)

    def test_a_record_that_may_not_be_ended_blocks_nothing_it_does_not_own(self):
        book = lost_dial()
        rows = rows_of((1, "outgoing", "active", A))
        judge(book, rows)
        calls = listed(rows)
        for action in ("answer", "hangup", "hangup_all", "send_tone"):
            self.assertFalse(C.decide(action, calls[0], calls, book, LOST + 61).allowed, action)
        book = lost_dial(confirmed=False)                   # report-only: a call nobody may act on
        judge(book, rows)
        self.assertEqual(C.categorize(calls[0], calls, book, LOST + 61)[0], C.PREEXISTING)

    def test_an_expired_unbound_dial_claim_does_not_become_a_record(self):
        book = C.ClaimBook()
        book.add_dial(A, NOW)
        book.on_link_lost(NOW + 31, WALL + 31)
        self.assertEqual((book.claims, book.losses), ([], []))

    def test_with_no_claim_there_is_no_record(self):
        book = C.ClaimBook()
        book.on_link_lost(NOW, WALL)
        self.assertEqual((book.losses, book.loss_times()), ([], ()))

    def test_a_dial_claim_on_a_call_older_than_30_s_survives_the_loss(self):
        book = C.ClaimBook()
        claim = book.add_dial(A, NOW)
        book.confirm(claim, NOW + 0.4)
        ringing = mk(7, "alerting", A, "outgoing")
        book.bind([ringing], NOW + 1.5)
        for second in range(2, 40):
            book.prune([mk(7, "active", A, "outgoing")], NOW + second)
        book.on_link_lost(NOW + 40, WALL)
        self.assertEqual(len(book.losses), 1)

    def test_the_end_window_is_180_seconds_and_the_claim_life_is_still_30(self):
        self.assertEqual((C.END_AFTER_LOSS_SECONDS, C.CLAIM_SECONDS), (180.0, 30.0))

    def test_the_window_test_is_the_one_the_reconnect_cap_uses(self):
        self.assertFalse(C.window_over(LOST, WALL, LOST + 180, WALL + 180))
        self.assertTrue(C.window_over(LOST, WALL, LOST + 181, WALL + 5))
        self.assertTrue(C.window_over(LOST, WALL, LOST + 5, WALL + 3 * 3600))
        self.assertTrue(C.window_over(LOST, WALL, LOST + 5, WALL - 1))


class HeldIndicatorTests(unittest.TestCase):
    """AT+CLCC rows must agree with the call, call-setup and call-held indicators, or the list is re-read."""

    def test_a_held_call_next_to_an_active_one_needs_two_rows(self):
        t = fresh()
        row = E(1, "outgoing", 1, A)
        self.assertFalse(t.apply_clcc([row], call=1, callsetup=0, callheld=1))      # the active call is missing
        self.assertTrue(t.apply_clcc([row, E(2, "incoming", 0, B)], call=1, callsetup=0, callheld=1))

    def test_a_held_call_alone_needs_one_row_and_no_row_contradicts_idle(self):
        t = fresh()
        self.assertFalse(t.apply_clcc([], call=1, callsetup=0, callheld=2))
        self.assertTrue(t.apply_clcc([E(1, "outgoing", 1, A)], call=1, callsetup=0, callheld=2))
        self.assertFalse(fresh().apply_clcc([E(1, "outgoing", 0, A)], call=0, callsetup=0, callheld=1))

    def test_a_call_on_its_way_next_to_an_active_one_needs_two_rows(self):
        t = fresh()
        self.assertFalse(t.apply_clcc([E(1, "outgoing", 0, A)], call=1, callsetup=1, callheld=0))
        self.assertTrue(t.apply_clcc([E(1, "outgoing", 0, A), E(2, "incoming", 5, B)], call=1, callsetup=1, callheld=0))

    def test_with_no_held_indicator_known_nothing_changes(self):
        self.assertTrue(fresh().apply_clcc([E(1, "outgoing", 0, A)], call=1, callsetup=0))


class ScoTests(unittest.TestCase):
    KW = dict(ready=True, current_connection=True, peer_is_bond=True, handle_live=True)

    def sco(self, calls, book, **over):
        kw = dict(self.KW)
        kw.update(over)
        return C.sco_decision(calls, book, NOW, **kw)

    def test_each_gate_rejects(self):
        call, calls, book = scenario(C.CLAIM_CONFIRMED, "active")
        self.assertTrue(self.sco(calls, book).accept)
        for key in ("ready", "current_connection", "peer_is_bond", "handle_live"):
            self.assertFalse(self.sco(calls, book, **{key: False}).accept, key)

    def test_sco_ups_cap(self):
        call, calls, book = scenario(C.CLAIM_CONFIRMED, "active")
        book.claim_for(1).sco_ups = 2
        self.assertFalse(self.sco(calls, book).accept)
        book.claim_for(1).sco_ups = 1
        self.assertTrue(self.sco(calls, book).accept)

    def test_two_calls_or_an_emergency_number_reject(self):
        call, calls, book = scenario(C.CLAIM_CONFIRMED, "active")
        self.assertFalse(self.sco(calls + [mk(2, "waiting", B)], book).accept)
        sos = mk(1, "active", "911")
        book = C.ClaimBook()
        book.confirm(book.add_answer(sos, NOW), NOW)
        self.assertFalse(self.sco([sos], book).accept)

    def test_pre_answer_ring_is_rejected_without_dropping_the_link(self):
        ring = mk(1, "incoming", A)
        d = self.sco([ring], C.ClaimBook())
        self.assertEqual((d.accept, d.drop_link), (False, False))

    def test_a_persons_live_call_is_rejected_and_the_link_dropped(self):
        for call in (mk(1, "active", A, "outgoing"), mk(1, "dialing", A, "outgoing"), mk(1, "alerting", A, "outgoing"),
                     mk(1, "active", A, pre=True), mk(1, "active", "911", pre=True)):
            d = self.sco([call], C.ClaimBook())
            self.assertEqual((d.accept, d.drop_link), (False, True), call)

    def test_drop_also_when_the_request_is_rejected_for_another_reason(self):
        owned, _, book = scenario(C.CLAIM_CONFIRMED, "active")
        theirs = mk(2, "active", B, "outgoing")
        d = self.sco([owned, theirs], book)
        self.assertEqual((d.accept, d.drop_link), (False, True))
        d = self.sco([owned, theirs], book, ready=False)
        self.assertTrue(d.drop_link)

    def test_a_held_or_waiting_foreign_call_does_not_drop_the_link(self):
        for state in ("held", "waiting", "incoming"):
            d = self.sco([mk(1, state, A)], C.ClaimBook())
            self.assertFalse(d.drop_link, state)

    def test_release_only_claim_rejects_and_asks_to_disconnect_a_live_sco(self):
        call, calls, book = scenario(C.CLAIM_RELEASE_ONLY, "active")
        d = self.sco(calls, book)
        self.assertEqual((d.accept, d.disconnect_live, d.drop_link), (False, True, False))

    def test_inband_fallback_accepts_only_a_fresh_unclaimed_ring(self):
        ring = mk(1, "incoming", A)
        self.assertTrue(self.sco([ring], C.ClaimBook(), inband=True, ring_handle=True).accept)
        self.assertFalse(self.sco([ring], C.ClaimBook(), inband=True, ring_handle=False).accept)
        self.assertFalse(self.sco([ring], C.ClaimBook(), inband=False, ring_handle=True).accept)
        self.assertFalse(self.sco([mk(1, "incoming", A, pre=True)], C.ClaimBook(), inband=True, ring_handle=True).accept)
        self.assertFalse(self.sco([mk(1, "incoming", "911")], C.ClaimBook(), inband=True, ring_handle=True).accept)
        self.assertFalse(self.sco([ring, mk(2, "waiting", B)], C.ClaimBook(), inband=True, ring_handle=True).accept)

    def test_running_invariant(self):
        call, calls, book = scenario(C.CLAIM_CONFIRMED, "active")
        self.assertIsNone(C.sco_violation(calls, book, NOW))
        for state in ("waiting", "incoming", "held"):
            self.assertIsNone(C.sco_violation(calls + [mk(2, state, B)], book, NOW), state)
        for state in ("active", "dialing", "alerting"):
            self.assertIsNotNone(C.sco_violation(calls + [mk(2, state, B, "outgoing")], book, NOW), state)
        self.assertIsNotNone(C.sco_violation([], book, NOW))                       # the call is gone
        book.release_only(book.claim_for(1))
        self.assertIsNotNone(C.sco_violation(calls, book, NOW))                    # release-only
        # an unclaimed active call after our own call ended
        self.assertIsNotNone(C.sco_violation([mk(5, "active", B, "outgoing")], C.ClaimBook(), NOW))

    def test_running_invariant_inband_ring_until_it_goes_active(self):
        ring = mk(1, "incoming", A)
        self.assertIsNone(C.sco_violation([ring], C.ClaimBook(), NOW, inband=True))
        self.assertIsNotNone(C.sco_violation([mk(1, "active", A)], C.ClaimBook(), NOW, inband=True))
        self.assertIsNotNone(C.sco_violation([ring], C.ClaimBook(), NOW, inband=False))

    def test_audio_stop_plan(self):
        for cat, keep, release in ((C.CLAIM_CONFIRMED, True, False), (C.DIAL_BOUND, True, False),
                                   (C.ANSWER_IN_FLIGHT, False, True), (C.CLAIM_RELEASE_ONLY, False, False),
                                   (C.PREEXISTING, False, False)):
            call, calls, book = scenario(cat, "active")
            plan = C.audio_stop_plan(calls, book, NOW)
            self.assertEqual((plan.keep_silent, plan.release_only), (keep, release), cat)
        call, calls, book = scenario(C.CLAIM_CONFIRMED, "active")
        self.assertEqual(C.audio_stop_plan(calls + [mk(2, "active", B)], book, NOW), C.AudioStopPlan(False, False))
        self.assertEqual(C.audio_stop_plan([], book, NOW), C.AudioStopPlan(False, False))

    def test_an_answer_the_service_gave_up_keeps_no_audio(self):
        """Review 2026-11-28, service 13a: ATA got OK (claim confirmed) but the service released the call because
        it did not go active in time. Told so, the book treats the call as after an ATA timeout: an up link is
        not kept silent, the running invariant asks to disconnect it, and no new link is accepted."""
        for state in ("incoming", "active"):
            call = mk(1, state, A)
            book = C.ClaimBook()
            book.confirm(book.add_answer(call, NOW), NOW)
            self.assertTrue(book.give_up_answer(call.path), state)
            self.assertEqual(C.categorize(call, [call], book, NOW)[0], C.CLAIM_RELEASE_ONLY, state)
            self.assertEqual(C.audio_stop_plan([call], book, NOW), C.AudioStopPlan(False, False), state)
            self.assertIsNotNone(C.sco_violation([call], book, NOW), state)
            d = self.sco([call], book)
            self.assertEqual((d.accept, d.disconnect_live), (False, True), state)
            self.assertFalse(C.decide("hangup", call, [call], book, NOW).allowed, state)

    def test_give_up_answer_touches_only_that_calls_answer_claim(self):
        call, other = mk(1, "active", A), mk(2, "active", B, "outgoing")
        book = C.ClaimBook()
        book.confirm(book.add_answer(call, NOW), NOW)
        self.assertFalse(book.give_up_answer(other.path))              # no claim at that path
        self.assertFalse(book.give_up_answer("/somewhere/else"))
        self.assertEqual(book.claim_for(1).status, C.CONFIRMED)
        flying = C.ClaimBook()
        flying.add_answer(call, NOW)
        self.assertTrue(flying.give_up_answer(call.path))              # still in flight: release-only too
        self.assertFalse(flying.give_up_answer(call.path))             # already release-only: nothing to do
        dialled = scenario(C.DIAL_BOUND, "active")
        self.assertFalse(dialled[2].give_up_answer(dialled[0].path))   # our own dialled call is not given up here
        self.assertEqual(C.categorize(dialled[0], dialled[1], dialled[2], NOW)[0], C.DIAL_BOUND)


class SnapshotTests(unittest.TestCase):
    def snap(self, calls, taken=NOW, ok=True):
        return C.CallSnapshot.make(calls, taken, 1, ok)

    def test_fresh_copies_cannot_change_the_snapshot(self):
        s = self.snap([mk()])
        copy = s.fresh_copy()
        copy[0]["state"] = "x"
        self.assertEqual(s.fresh_copy()[0]["state"], "active")
        with self.assertRaises(TypeError):
            s.calls[0]["state"] = "x"
        self.assertEqual(set(copy[0]), {"path", "state", "number", "direction"})

    def test_problems(self):
        busy, idle = self.snap([mk()]), self.snap([])
        ok = dict(ready=True)
        self.assertIsNone(C.snapshot_problem(busy, NOW + 2.5, **ok))
        self.assertIsNotNone(C.snapshot_problem(busy, NOW + 2.6, **ok))
        self.assertIsNone(C.snapshot_problem(idle, NOW + 25, **ok))
        self.assertIsNotNone(C.snapshot_problem(idle, NOW + 25.1, **ok))
        self.assertIsNotNone(C.snapshot_problem(busy, NOW, ready=False))
        self.assertIsNotNone(C.snapshot_problem(busy, NOW, ready=True, degraded=True))
        self.assertIsNotNone(C.snapshot_problem(self.snap([], ok=False), NOW, **ok))
        self.assertIsNotNone(C.snapshot_problem(None, NOW, **ok))


class SecondRoundTests(unittest.TestCase):
    """The second outside review."""

    def test_a_call_ringing_at_connect_stays_unanswerable_when_its_number_drops_out_of_one_list(self):
        """Codex 2: at f8155c5 the answer was refused, allowed, allowed (a new ATA path). Three reads of one ringing call."""
        t = tracker()                                  # the first result of the epoch: this call is preexisting
        book = C.ClaimBook()
        verdicts = []
        for row in (E(1, "incoming", 4, A), E(1, "incoming", 4), E(1, "incoming", 4, A)):
            t.apply_clcc([row], call=0, callsetup=1)
            shown = [c for c in t.calls() if c.listed]
            verdicts.append(C.decide("answer", shown[0], shown, book, 100.0).allowed)
        self.assertEqual(verdicts, [False, False, False])

    def test_a_call_ringing_at_connect_stays_unanswerable_through_a_renumbered_phantom_row(self):
        """Verifier B1: a hidden waiting row appears beside the call, the call's own row then loses its number and the
        phantom is adopted by the renumber path (no new serial, so no parent), then the number returns. 1e0b3dd refused all
        reads; the first fix at 7eefbdc answered the last. Every list here is consistent (call 0, callsetup 1)."""
        seqs = {
            "waiting phantom": [[E(1, "incoming", 4, A)], [E(1, "incoming", 4, A), E(2, "incoming", 5)],
                                [E(1, "incoming", 4)], [E(1, "incoming", 4, A)]],
            "incoming phantom": [[E(1, "incoming", 4, A)], [E(1, "incoming", 4, A), E(2, "incoming", 4)],
                                 [E(1, "incoming", 4)], [E(1, "incoming", 4, A)]],
            "phantom, one read fewer": [[E(1, "incoming", 4, A)], [E(1, "incoming", 4, A), E(2, "incoming", 5)],
                                        [E(1, "incoming", 4)]],
        }
        for name, reads in seqs.items():
            t = tracker()
            book = C.ClaimBook()
            for n, rows in enumerate(reads):
                self.assertTrue(t.apply_clcc(rows, call=0, callsetup=1), (name, n))
                for old, new in t.renamed:
                    book.rebind(old, new)
                shown = [c for c in t.calls() if c.listed]
                for c in shown:
                    if c.state == "incoming":
                        self.assertFalse(C.decide("answer", c, shown, book, 100.0).allowed, (name, n, c))

    def test_a_released_answer_claim_follows_its_call_when_the_number_drops_out_of_one_list(self):
        """Advisor re-check of B: the new serial had no claim, so the call we had tried to answer was answerable again."""
        t = fresh()
        book = C.ClaimBook()
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        call = [c for c in t.calls() if c.listed][0]
        claim = book.add_answer(call, 100.0)
        book.release_only(claim)
        for row, at in ((E(1, "incoming", 4), 101.0), (E(1, "incoming", 4, A), 102.0), (E(1, "incoming", 4, A), 130.0)):
            t.apply_clcc([row], call=0, callsetup=1)
            for old, new in t.renamed:
                book.rebind(old, new)
            book.prune(t.calls(), at)
            shown = [c for c in t.calls() if c.listed]
            self.assertFalse(C.decide("answer", shown[0], shown, book, at).allowed, (row, at))

    def test_a_hidden_ringing_call_after_a_quiet_idle_list_is_still_answerable_by_the_owner_policy(self):
        """Same as before: a call that rings after the baseline stays a new, unclaimed incoming call."""
        t = fresh()
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        shown = [c for c in t.calls() if c.listed]
        self.assertTrue(C.decide("answer", shown[0], shown, C.ClaimBook(), 100.0).allowed)

    def test_a_contradictory_list_never_authorizes_the_reconnect_hangup(self):
        """Codex 4: the indicators say a call is setting up, the sole row says active, on both reads."""
        for ind in ((0, 2, 0), (1, 2, 0), (0, 0, 0), (1, 0, 2), (1, 1, 0), (None, None, None)):
            book = lost_dial()
            self.assertIsNone(judge(book, rows_of((1, "outgoing", "active", A)), ind=ind), ind)
            self.assertTrue(book.losses[0].report_only, ind)
        book = lost_dial()
        (rec,) = book.losses
        self.assertFalse(rec.may_end(rows_of((1, "outgoing", "active", A)), LOST + 61, WALL + 61, (0, 2, 0)))
        self.assertTrue(rec.may_end(rows_of((1, "outgoing", "active", A)), LOST + 61, WALL + 61, (1, 0, 0)))
        held = lost_dial()
        self.assertIsNone(judge(held, rows_of((1, "outgoing", "held", A)), ind=(1, 0, 0)))
        self.assertIsNotNone(judge(lost_dial(), rows_of((1, "outgoing", "held", A)), ind=(1, 0, 2)))

    def test_the_report_only_switch_ends_nothing_and_reports_everything(self):
        """Codex 1 (the owner's stated limit): with END_SURVIVING_CALL off the same list is reported, never ended."""
        from unittest import mock
        with mock.patch.object(C, "END_SURVIVING_CALL", False):
            book = lost_dial()
            self.assertIsNone(judge(book, rows_of((1, "outgoing", "active", A))))
            self.assertTrue(book.losses and book.losses[0].report_only)
        self.assertIsNotNone(judge(lost_dial(), rows_of((1, "outgoing", "active", A))))      # and on, as shipped

    def test_an_aimed_hangup_that_was_written_before_the_loss_is_carried_into_the_record(self):
        """Codex 8 / the lead's D: a claim whose AT+CHUP was written becomes a record that is never ended again."""
        book = C.ClaimBook()
        claim = book.add_dial(A, NOW)
        book.confirm(claim, NOW + 0.4)
        claim.serial, claim.expires, claim.chup_written = 1, None, True
        book.on_link_lost(LOST, WALL, None)
        (rec,) = book.losses
        self.assertTrue(rec.written)
        self.assertIsNone(judge(book, rows_of((1, "outgoing", "active", A))))
        self.assertIn(rec, book.losses)                # reported until the call leaves the list, never ended
        self.assertIsNone(book.judge([], [], LOST + 70, WALL + 70, (0, 0, 0)))
        self.assertEqual(book.losses, [])


class ReleasedHiddenSuccessorTests(unittest.TestCase):
    """F1 of the differential fuzz: a numberless ringing row must not be answerable while a released (or
    unsettled) answer claim's memory is open: the memory is keyed by number and a numberless row matches no number."""

    def play(self, reads, settle="release_only"):
        """Drive reads like session.apply_clcc; after read 0 an answer claim is put on the one ringing call and settled."""
        t = fresh()
        book = C.ClaimBook()
        verdicts = []
        for n, (rows, ind) in enumerate(reads):
            now = 100.0 + n
            self.assertTrue(t.apply_clcc(rows, call=ind[0], callsetup=ind[1], callheld=ind[2]))
            for old, new in t.renamed:
                book.rebind(old, new)
            shown = list(t.calls(listed_only=True))
            book.bind(shown, now)
            book.prune(t.calls(), now)
            verdicts.append([C.decide("answer", c, shown, book, now).allowed for c in shown if c.state == "incoming"])
            if n == 0:
                claim = book.add_answer(shown[0], now)
                if settle == "release_only":
                    book.release_only(claim)
        return verdicts

    def test_the_minimized_fuzz_sequence_a_hidden_row_after_the_claimed_call_went_active(self):
        """Read 0: B rings (answerable, claim released). Read 1: that call is active and a second B rings. Read 2: one ringing row
        with no number. Before the fix read 2 was answerable (the claim's call was pruned; the memory says B, the row says nothing)."""
        reads = [([E(1, "incoming", 4, B)], (0, 1, 0)),
                 ([E(1, "incoming", 0), E(2, "incoming", 4, B)], (1, 1, 0)),
                 ([E(1, "incoming", 4)], (0, 1, 0))]
        verdicts = self.play(reads)
        self.assertEqual(verdicts, [[True], [False], [False]])

    def test_an_unsettled_in_flight_claim_blocks_a_hidden_row_the_same_way(self):
        reads = [([E(1, "incoming", 4, B)], (0, 1, 0)),
                 ([E(1, "incoming", 0), E(2, "incoming", 4, B)], (1, 1, 0)),
                 ([E(1, "incoming", 4)], (0, 1, 0))]
        self.assertEqual(self.play(reads, settle="in_flight"), [[True], [False], [False]])

    def test_the_hidden_row_is_answerable_again_once_the_memory_has_expired(self):
        t = fresh()
        book = C.ClaimBook()
        t.apply_clcc([E(1, "incoming", 4, B)], call=0, callsetup=1)
        book.release_only(book.add_answer(t.calls()[0], NOW))
        for i in range(C.DROP_AFTER):
            t.apply_clcc([], call=0, callsetup=0)
            book.prune(t.calls(), NOW + i)
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        shown = [c for c in t.calls() if c.listed]
        self.assertFalse(C.decide("answer", shown[0], shown, book, NOW + 3).allowed)
        self.assertTrue(C.decide("answer", shown[0], shown, book, NOW + 3 + C.RELEASED_MEMORY_SECONDS).allowed)

    def test_a_claim_that_followed_the_wrong_numberless_row_still_blocks_the_number_coming_back(self):
        """Fuzz residue: both numberless rows continue the claimed call, the claim follows only one, and the number then returns
        on the other: the claim is held on an unlisted serial and must still block that number."""
        reads = [([E(2, "incoming", 4, A)], (0, 1, 0)),
                 ([E(1, "incoming", 4), E(2, "incoming", 4)], (0, 1, 0)),
                 ([E(2, "incoming", 4, A)], (0, 1, 0))]
        self.assertEqual(self.play(reads), [[True], [False, False], [False]])

    def test_a_released_hidden_caller_could_be_anyone_so_a_numbered_ring_waits_out_the_window(self):
        """Fuzz residue: the claim was taken on a numberless row; the call vanishes and a numbered ring appears in its slot."""
        t = fresh()
        book = C.ClaimBook()
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        book.release_only(book.add_answer(t.calls()[0], NOW))
        for i in range(C.DROP_AFTER):
            t.apply_clcc([], call=0, callsetup=0)
            book.prune(t.calls(), NOW + i)
        t.apply_clcc([E(1, "incoming", 4, B)], call=0, callsetup=1)
        shown = [c for c in t.calls() if c.listed]
        self.assertFalse(C.decide("answer", shown[0], shown, book, NOW + 3).allowed)
        self.assertTrue(C.decide("answer", shown[0], shown, book, NOW + 3 + C.RELEASED_MEMORY_SECONDS).allowed)

    def test_a_confirmed_claim_and_an_ordinary_numbered_call_are_unchanged(self):
        t = fresh()
        book = C.ClaimBook()
        t.apply_clcc([E(1, "incoming", 4, A)], call=0, callsetup=1)
        shown = [c for c in t.calls() if c.listed]
        self.assertTrue(C.decide("answer", shown[0], shown, book, NOW).allowed)
        book.confirm(book.add_answer(shown[0], NOW), NOW)
        for i in range(C.DROP_AFTER):
            t.apply_clcc([], call=0, callsetup=0)
            book.prune(t.calls(), NOW + i)
        t.apply_clcc([E(1, "incoming", 4)], call=0, callsetup=1)
        shown = [c for c in t.calls() if c.listed]
        self.assertTrue(C.decide("answer", shown[0], shown, book, NOW + 3).allowed)      # a call we own left; this is a new one


class IndependenceTests(unittest.TestCase):
    def test_importing_the_package_loads_no_bumble_usb_or_probe(self):
        code = ("import sys; import sparephone.macbt.at, sparephone.macbt.calls; "
                "bad=[m for m in sys.modules if m.split('.')[0] in ('bumble','usb1','probe','dbus','gi')]; "
                "sys.exit(1 if bad else 0)")
        done = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
