"""sparephone.macbt.calls: a seeded random search of call-list sequences for one safety rule.

The rule: a call that was already ringing when the Mac connected (the first consistent AT+CLCC of the epoch, "preexisting") must
never become answerable. The named sequences in test_macbt_calls.py were each found by a reviewer; this file searches mechanically.
Bounded (about 20,000 sequences), seeded, standard library only. Phone numbers are fictitious (555-01xx).

Two statements of the rule are checked, driven the way session.apply_clcc and session.answer drive the tracker (apply, rebind
renamed serials, bind, prune, then decide("answer") on every listed ringing call, no claim of ours pending):

* P2c, the rule as the tracker can keep it: a connect-time ringing row that is shown on EVERY accepted read since, at the same row
  index and direction, in a ringing state and never with a second different number, keeps every ringing call unanswerable.
  This is what the numberless-row and phantom-row fixes are about. It is pinned (it must hold).
* P2, the stronger conservative rule: while NO accepted read since connect showed zero ringing rows with callsetup 0, no ringing call
  is answerable. It FAILS at HEAD, and it failed at 1e0b3dd too (differential run against that commit: no sequence is answerable
  at HEAD that was refused there, in the no-claim case). The failing classes need the phone to show a different call in the same
  slot (a new number, a flipped direction) or the connect-time call to be answered by a person while another one rings, and the
  tracker has no call id to tell those apart from the same call. They are listed below as expected failures.
"""
import itertools
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import at, calls as C  # noqa: E402

A = "+12065550100"
B = "+12065550101"
STAT = {"active": 0, "held": 1, "dialing": 2, "alerting": 3, "incoming": 4, "waiting": 5}
RINGING = ("incoming", "waiting")
SEQUENCES = 20000
SEED = 20261128


def indicators(rows):
    """call, callsetup, callheld exactly as the rows imply them."""
    call = int(any(r[2] in ("active", "held") for r in rows))
    setup = 0
    for r in rows:
        if r[2] in RINGING:
            setup = 1
        elif r[2] == "dialing":
            setup = setup or 2
        elif r[2] == "alerting":
            setup = setup or 3
    active = any(r[2] == "active" for r in rows)
    held = any(r[2] == "held" for r in rows)
    return call, setup, 1 if active and held else 2 if held else 0


def make_read(rng):
    idxs = sorted(rng.sample((1, 2, 3), rng.choice((0, 1, 1, 2, 2, 3))))
    rows = tuple((i, rng.choice(("incoming", "incoming", "outgoing")), rng.choice(tuple(STAT)), rng.choice(("", A, B)))
                 for i in idxs)
    if rng.random() < 0.6:
        ind = indicators(rows)
    else:
        ind = (rng.choice((0, 1, None)), rng.choice((0, 1, 2, 3, None)), rng.choice((0, 1, 2, None)))
    return rows, ind


def make_sequence(rng):
    """(connect, reads): connect True means the first read is the read at connect (the preexisting baseline); False puts an empty
    consistent read first, as the tests' fresh() does. A read is (rows, (call, callsetup, callheld)), a row (idx, direction, state, number)."""
    return rng.random() < 0.7, tuple(make_read(rng) for _ in range(rng.randint(1, 6)))


def drive(sequence, release=False, hidden=None):
    """Per read: None if the tracker refused the list as inconsistent, else the set of row indexes whose answer is allowed.
    With `release`, as session.answer would: the first time a call is answerable, a release-only answer claim is put on it after
    that read's decision. `hidden`, when a list, collects (read, idx) of every answerable call that shows no number AFTER that."""
    connect, reads = sequence
    tracker = C.CallTracker(serial_source=itertools.count(1).__next__)
    book = C.ClaimBook()
    if not connect:
        tracker.apply_clcc([], call=0, callsetup=0, callheld=0)
    out = []
    claimed = False
    for n, (rows, ind) in enumerate(reads):
        now = 100.0 + n
        entries = [at.ClccEntry(i, d, STAT[s], s, 0, 0, num, None) for i, d, s, num in rows]
        if not tracker.apply_clcc(entries, call=ind[0], callsetup=ind[1], callheld=ind[2]):
            out.append(None)
            continue
        for old, new in tracker.renamed:
            book.rebind(old, new)
        listed = list(tracker.calls(listed_only=True))
        book.bind(listed, now)
        book.prune(tracker.calls(), now)
        allowed = [c for c in listed if c.state in RINGING and C.decide("answer", c, listed, book, now).allowed]
        out.append({c.idx for c in allowed})
        if hidden is not None and claimed:
            hidden.extend((n, c.idx) for c in allowed if not c.number)
        if release and not claimed:
            target = next((c for c in allowed if c.state == "incoming"), None)
            if target is not None:
                book.release_only(book.add_answer(target, now))
                claimed = True
    return out


def p2_blocked(sequence, answers):
    """P2: per read, True while a connect-time ringing call may still be there (no accepted read since showed zero ringing rows and
    callsetup 0)."""
    connect, reads = sequence
    armed, first, out = False, True, []
    for (rows, ind), got in zip(reads, answers):
        if got is not None:
            ringing = any(r[2] in RINGING for r in rows)
            if connect and first and ringing:
                armed = True
            elif armed and not ringing and ind[1] == 0:
                armed = False
            first = False
        out.append(armed)
    return out


def p2c_blocked(sequence, answers):
    """P2c: per read, True while some connect-time ringing row has been shown on every accepted read since (see the module doc)."""
    connect, reads = sequence
    cands, first, out = [], True, []
    for (rows, ind), got in zip(reads, answers):
        if got is not None:
            if connect and first:
                cands = [[r[0], r[1], r[3]] for r in rows if r[2] in RINGING]
            else:
                kept = []
                for idx, direction, number in cands:
                    row = next((r for r in rows if r[0] == idx), None)
                    if row is None or row[2] not in RINGING or row[1] != direction:
                        continue
                    if number and row[3] and not C.same_number(number, row[3]):
                        continue
                    kept.append([idx, direction, number or row[3]])
                cands = kept
            first = False
        out.append(bool(cands))
    return out


def violations(sequence, blocked):
    answers = drive(sequence)
    flags = blocked(sequence, answers)
    return [n for n, (got, flag) in enumerate(zip(answers, flags)) if got and flag]


def row(idx, state, number="", direction="incoming"):
    return idx, direction, state, number


def seq(*reads, connect=True):
    return connect, tuple((rows, indicators(rows) if ind is None else ind) for rows, ind in reads)


class FuzzTests(unittest.TestCase):
    def sequences(self):
        rng = random.Random(SEED)
        return [make_sequence(rng) for _ in range(SEQUENCES)]

    def test_a_row_shown_on_every_read_since_connect_is_never_answerable(self):
        """P2c over 20,000 seeded sequences (plus the answerable-at-all control: some sequence must reach an allowed answer, so
        the search is not vacuous)."""
        bad, allowed_somewhere = [], False
        for s in self.sequences():
            answers = drive(s)
            allowed_somewhere = allowed_somewhere or any(answers[n] for n in range(len(answers)) if answers[n])
            if violations(s, p2c_blocked):
                bad.append(s)
        self.assertTrue(allowed_somewhere)
        self.assertEqual(bad[:3], [])

    @unittest.expectedFailure
    def test_p2_as_stated_known_failing_classes(self):
        """P2 in words: if a call was ringing at connect and no accepted read since has shown zero ringing rows with callsetup 0,
        no ringing call is answerable. Fails at HEAD and at 1e0b3dd alike, in the shortest forms below; this seeded run finds them."""
        self.assertEqual([s for s in self.sequences() if violations(s, p2_blocked)][:3], [])

    @unittest.expectedFailure
    def test_p2_minimized_failing_sequences(self):
        """Each is refused by P2 and answered by the tracker (minimized by hand-built search; old and new agree on all three)."""
        classes = {
            # the slot shows another number: possibly a new caller, possibly the same call mislabeled
            "a different number in the same slot": seq(([row(1, "incoming", A)], None), ([row(1, "incoming", B)], None)),
            # the same slot flips direction (a hostile phone; one physical call cannot)
            "a flipped direction": seq(([row(1, "incoming", "", "outgoing")], None), ([row(1, "incoming")], None)),
            # the connect-time call is answered by a person, a second call rings, the first ends: the survivor is "new"
            "answered by a person, a second call rings, the first ends": seq(
                ([row(1, "incoming")], None),
                ([row(1, "active"), row(2, "incoming")], None),
                ([row(1, "incoming")], None)),
        }
        for name, s in classes.items():
            with self.subTest(name):
                self.assertEqual(violations(s, p2_blocked), [], name)

    def test_no_numberless_ringing_row_is_answerable_while_a_released_claim_is_open(self):
        """A release-only answer claim is put on the first answerable call (as session.answer does); reads are 1 s apart, inside
        RELEASED_MEMORY_SECONDS, so from then on no ringing call that shows no number may be answerable (F1 of the differential
        run: before the fix a hidden row after the claimed call went active and vanished was answerable)."""
        bad = []
        for s in self.sequences()[:8000]:
            hidden = []
            drive(s, release=True, hidden=hidden)
            if hidden:
                bad.append((s, hidden))
        self.assertEqual(bad[:3], [])

    def test_the_hand_built_p2c_sequences_stay_refused(self):
        """The named reviewer sequences, through the same driver: numberless then restored, and the phantom row variant."""
        for name, s in {
            "number dropped then restored": seq(([row(1, "incoming", A)], None), ([row(1, "incoming")], None),
                                                ([row(1, "incoming", A)], None)),
            "phantom waiting row, renumbered": seq(([row(1, "incoming", A)], None),
                                                   ([row(1, "incoming", A), row(2, "waiting")], None),
                                                   ([row(1, "incoming")], None), ([row(1, "incoming", A)], None)),
        }.items():
            answers = drive(s)
            self.assertTrue(all(not got for got in answers if got is not None), (name, answers))


if __name__ == "__main__":
    unittest.main()
