"""Call bookkeeping for the Mac backend: pure logic, no Bumble, no I/O, no clock of its own.

What lives here (spec sections 1.3, 5.1 to 5.4, 6.2):

* `CallTracker` turns successive `AT+CLCC` results into stable call paths (`/bumble/c<serial>`);
* `ClaimBook` records which calls the agent owns (it answered or dialed them) and how long a claim lives, and
  keeps one `LossRecord` for each of them that was up when a link was lost;
* `decide` is the table that says what may be done to a call; everything not listed is refused;
* `sco_decision`, `sco_violation` and `audio_stop_plan` say when call audio may flow;
* `HiddenCallerGate` is decision D3 (do not decline hidden numbers until the phone has been watched for an hour);
* `CallSnapshot` and `snapshot_problem` are the thread-safe read side behind `get_calls()`.

Every time-dependent function takes `now` as an argument, so tests need no clock. Anything this module
cannot prove about a call makes it refuse: a call nobody can show we own is a person's call.
"""
import itertools
import threading
import types
from dataclasses import dataclass, field

from .. import policy

# --- constants ------------------------------------------------------------------------------

LIVE_STATES = ("active", "dialing", "alerting")
CLAIM_SECONDS = 30.0        # an unbound dial claim lives this long after ATD (sent, then OK)
# The link-loss rules: after a link loss the agent's own call, outgoing or answered, is ended when
# the first call list of the new link shows it within this long of the loss, on the monotonic AND the wall clock (the
# monotonic one stands still while a Mac sleeps). The hardware link took 61 s to return.
END_AFTER_LOSS_SECONDS = 180.0
# Stated limit (the owner's decision, DECISIONS rows 44 and 50: choices 1B and 2B): a call matching ours in direction, state and
# number on two reads within that window is ended once, although a person could in theory have redialed the same number by
# hand in that time (AT+CLCC carries no call id, so no further read can tell the two apart). Upgrade path: set this to False
# (the whole policy becomes report-only: the call is reported, never ended) or, better, read a phone-side call id.
END_SURVIVING_CALL = True
RELEASED_MEMORY_SECONDS = 20.0  # a vanished release-only answer claim blocks a matching new ringing call this long
DROP_AFTER = 2              # consecutive consistent results without a call before it is dropped
SNAPSHOT_STALE_CALLS = 2.5  # seconds: a snapshot with a call listed is too old after this
SNAPSHOT_STALE_IDLE = 25.0  # seconds: an empty snapshot is too old after this
HIDDEN_HOLD_SECONDS = 3600.0
MAX_SCO_UPS = 2

# claim kinds and statuses
DIAL, ANSWER = "dial", "answer"
IN_FLIGHT, CONFIRMED, RELEASE_ONLY = "in_flight", "confirmed", "release_only"

# call categories (rows of the 5.4 table)
PREEXISTING = "preexisting"
UNCLAIMED_INCOMING = "unclaimed_incoming"
UNCLAIMED_OTHER = "unclaimed_other"
ANSWER_IN_FLIGHT = "answer_in_flight"
CLAIM_RELEASE_ONLY = "release_only"
CLAIM_CONFIRMED = "confirmed"
DIAL_BOUND = "dial_bound"
DIAL_UNBOUND = "dial_unbound"
CLAIM_END_ONLY = "end_only"

OWNED = (ANSWER_IN_FLIGHT, CLAIM_CONFIRMED, DIAL_BOUND, DIAL_UNBOUND)   # categories whose audio is accepted
FOREIGN = (PREEXISTING, UNCLAIMED_INCOMING, UNCLAIMED_OTHER)            # a person's call as far as we can tell

# --- exceptions the backend raises from a refused decision -------------------------------------


class CallRefused(Exception):
    """A refusal: nothing was sent to the phone."""
    before_push = True

    def __init__(self, reason):
        super().__init__(reason)
        self.refusal_reason = reason


class AnswerRefused(CallRefused):
    pass


class HangupRefused(CallRefused):
    pass


class CallGone(CallRefused):
    """The path is not in the fresh call list."""


class MultipleCalls(CallRefused):
    """AT+CHUP carries no call id, so an owned call cannot be ended while a second call exists."""


class ToneRefused(CallRefused):
    pass


# --- paths ---------------------------------------------------------------------------------

_serials = itertools.count(1)
_serial_lock = threading.Lock()


def next_serial():
    """Process-wide, never reused, so a path never means two calls."""
    with _serial_lock:
        return next(_serials)


def path_for(serial):
    return f"/bumble/c{serial}"


# --- the call as the rest of the backend sees it ---------------------------------------------


@dataclass(frozen=True)
class Call:
    serial: int
    path: str
    idx: int
    state: str          # active held dialing alerting incoming waiting
    number: str         # "" when unknown or hidden
    direction: str      # "incoming" or "outgoing"
    preexisting: bool   # present at the first consistent AT+CLCC of this link epoch
    listed: bool = True  # False: missing from the latest consistent result, kept one more round (a "ghost")
    row_number: str = field(default="", compare=False)   # the number the latest CLCC row itself carried (not the remembered one)

    def entry(self):
        """The dict the service sees from get_calls()."""
        return {"path": self.path, "state": self.state, "number": self.number, "direction": self.direction}


@dataclass(frozen=True)
class CallSnapshot:
    calls: tuple        # of read-only mappings
    taken_at: float
    epoch: int
    ok: bool

    @classmethod
    def make(cls, calls, taken_at, epoch, ok=True):
        return cls(tuple(types.MappingProxyType(c.entry()) for c in calls), taken_at, epoch, ok)

    def fresh_copy(self):
        """New plain dicts, so a caller can never mutate the shared snapshot."""
        return [dict(c) for c in self.calls]


def snapshot_problem(snap, now, *, ready, degraded=False):
    """None when get_calls() may return the snapshot, else a fixed reason for CallsUnavailable."""
    if not ready:
        return "the phone link is not ready"
    if degraded:
        return "the phone gives no call list"
    if snap is None or not snap.ok:
        return "the call list could not be read consistently"
    age = now - snap.taken_at
    if age > (SNAPSHOT_STALE_CALLS if snap.calls else SNAPSHOT_STALE_IDLE):
        return "the call list is stale"
    return None


# --- the tracker ---------------------------------------------------------------------------

# (old state, new state) pairs that may continue the same call.
_ALLOWED = {(s, s) for s in ("active", "held", "dialing", "alerting", "incoming", "waiting")}
_ALLOWED |= {("incoming", "active"), ("incoming", "held"), ("waiting", "active"), ("waiting", "held"),
             ("incoming", "waiting"), ("waiting", "incoming"),
             ("dialing", "alerting"), ("dialing", "active"), ("dialing", "held"),
             ("alerting", "active"), ("alerting", "held"), ("active", "held"), ("held", "active")}


def same_number(a, b):
    """True when two numbers name the same line: equal text, or the same canonical digits."""
    if not a or not b:
        return False
    if a == b:
        return True
    ca = policy.canonical(a)
    return bool(ca) and ca == policy.canonical(b)


@dataclass
class _Tracked:
    serial: int
    idx: int
    state: str
    direction: str
    pinned: str          # the first nonempty CLCC number; never changes afterwards
    clip: str            # a bound +CLIP number; dropped when the call leaves incoming
    preexisting: bool
    created_seq: int
    missing: int = 0
    row_number: str = ""     # the latest CLCC row's own number ("" when the row carried none): never remembered across rows

    def number(self):
        return self.pinned or self.clip


def _compatible(t, entry):
    if t.pinned and not entry.number and entry.state in ("incoming", "waiting"):
        return False        # a ringing row with no number is a new hidden caller, never the earlier caller's number
    return not t.pinned or not entry.number or same_number(t.pinned, entry.number)


def _continues(t, entry):
    return (t.direction == entry.direction and _compatible(t, entry) and (t.state, entry.state) in _ALLOWED)


class CallTracker:
    """Keeps call identity across AT+CLCC results. Not thread-safe: the loop thread owns it."""

    def __init__(self, serial_source=next_serial):
        self._next_serial = serial_source
        self._tracked = []
        self._first = True
        self._seq = 0
        self.epoch = 0
        self.call_ind = None
        self.callsetup_ind = None
        self.callheld_ind = None
        self.renamed = []       # (old serial, new serial) pairs of the last apply_clcc: identity lost on a ringing row

    def new_epoch(self):
        """A new service-level connection: forget everything, and treat every call found next as preexisting."""
        self.epoch += 1
        self._tracked = []
        self._first = True
        self.call_ind = None
        self.callsetup_ind = None
        self.callheld_ind = None

    def note_indicators(self, call=None, callsetup=None, callheld=None):
        if call is not None:
            self.call_ind = call
        if callheld is not None:
            self.callheld_ind = callheld
        if callsetup is not None:
            self.callsetup_ind = callsetup
            if callsetup == 0:
                for t in self._tracked:
                    t.clip = ""

    def calls(self, listed_only=False):
        """The calls not yet dropped, ordered by idx. A call missing from the latest consistent result stays
        for one more round with listed=False (a ghost), so the snapshot does not flicker. Anything that ACTS
        must use calls(listed_only=True) or pass the fresh result: a ghost is not a call the phone still has."""
        return tuple(
            Call(t.serial, path_for(t.serial), t.idx, t.state, t.number(), t.direction, t.preexisting,
                 listed=t.missing == 0, row_number=t.row_number)
            for t in sorted(self._tracked, key=lambda t: t.idx)
            if t.missing < DROP_AFTER and (t.missing == 0 or not listed_only)
        )

    def consistent(self, entries):
        """False when the list contradicts the call, callsetup and callheld indicators (re-read it): an idle phone
        lists nothing, and a busy one lists at least as many calls as the indicators count (callheld 1 is an active
        call plus a held one, 2 a held one alone, callsetup a call on its way)."""
        busy = self.call_ind not in (None, 0) or self.callsetup_ind not in (None, 0)
        idle = self.call_ind == 0 and self.callsetup_ind == 0 and self.callheld_ind in (None, 0)
        held = self.callheld_ind
        needed = (2 if held == 1 else 1 if held == 2 or self.call_ind == 1 else 0) + (self.callsetup_ind not in (None, 0))
        return not ((busy and not entries) or (idle and entries) or len(entries) < needed)

    def apply_clcc(self, entries, call=None, callsetup=None, callheld=None):
        """Fold one AT+CLCC result in. Returns False, changing nothing, when it contradicts the indicators."""
        self.note_indicators(call, callsetup, callheld)
        if not self.consistent(entries):
            return False
        self._seq += 1
        self.renamed = []
        present = [t for t in self._tracked if t.missing == 0]
        used = set()
        matches = {}
        for e in entries:
            for t in present:
                if id(t) not in used and t.idx == e.idx and _continues(t, e):
                    matches[e.idx] = t
                    used.add(id(t))
                    break
        loose_entries = [e for e in entries if e.idx not in matches]
        loose_tracked = [t for t in present if id(t) not in used]
        if len(loose_entries) == 1:
            # Renumbered (hardware question 13: waiting idx 2 becomes idx 1): one new entry that exactly one
            # unmatched tracked call can continue. Two candidates is ambiguous, so it is a new call.
            candidates = [t for t in loose_tracked if _continues(t, loose_entries[0])]
            if len(candidates) == 1:
                matches[loose_entries[0].idx] = candidates[0]
                used.add(id(candidates[0]))
        listed_idx = {e.idx for e in entries}
        for e in entries:
            t = matches.get(e.idx)
            # A ringing row that lost its number may still be the call that was ringing a moment ago: it keeps that call's
            # restrictions, the preexisting flag here and its claim through `renamed` (the book moves it). A call already
            # ringing when the link came up can never be answered, and a call we tried to answer and released must not be
            # answered a second time. This holds whether the row becomes a NEW serial (see _compatible) or is adopted by a
            # tracked call (the renumber path above): the parent is any unused ringing call that pinned a number.
            # Ceiling: a different hidden caller replacing it is refused too (safe) until its row has been gone for
            # two consecutive consistent lists; the upgrade path is a phone-side call id, which AT+CLCC lacks.
            parent = next((p for p in present if id(p) not in used and p is not t and p.direction == e.direction
                           and p.state in ("incoming", "waiting") and e.state in ("incoming", "waiting")
                           and p.pinned and not e.number), None)
            if t is None:
                t = _Tracked(self._next_serial(), e.idx, e.state, e.direction, e.number, "",
                             self._first or (parent is not None and parent.preexisting), self._seq)
                if parent is not None:
                    self.renamed.append((parent.serial, t.serial))
                self._tracked.append(t)
                used.add(id(t))
            else:
                if parent is not None:
                    t.preexisting = t.preexisting or parent.preexisting
                    self.renamed.append((parent.serial, t.serial))
                t.idx, t.state, t.missing = e.idx, e.state, 0
                if not t.pinned:
                    t.pinned = e.number
            t.row_number = e.number or ""
            if t.state != "incoming":
                t.clip = ""
        for t in self._tracked:
            if id(t) not in used:
                t.missing += 1
        self._tracked = [t for t in self._tracked
                         if t.missing < DROP_AFTER and not (t.missing and t.idx in listed_idx)]
        self._first = False
        return True

    def note_clip(self, number):
        """Bind a +CLIP number to the one incoming call, or discard it. Returns True when bound."""
        self._seq += 1
        if not number or self.callsetup_ind != 1:
            return False
        incoming = [t for t in self._tracked if t.missing == 0 and t.state == "incoming"]
        if len(incoming) != 1 or incoming[0].created_seq >= self._seq:
            return False
        incoming[0].clip = number
        return True


# --- claims ---------------------------------------------------------------------------------


@dataclass
class Claim:
    serial: int | None      # None for a dial claim not yet bound to a call
    kind: str               # DIAL or ANSWER
    number: str
    status: str
    created: float
    sco_ups: int = 0
    expires: float | None = None    # unbound dial claims only
    chup_written: bool = False      # an AT+CHUP aimed at this call was written (any writer): its outcome is never assumed
    audio_lost: bool = False        # its audio link went away while the call lived: no audio for it again (mac-phase2-audio 5.1)
    bound_idx: int | None = None    # the list index its call first showed under this claim (a later move puts it in doubt)
    identity_doubt: bool = False    # a second call appeared (or the call moved) while its audio ran: the tracker may have
                                    # handed this serial to another call, so only a row carrying this number is this call


# the row states that count as "our call is still there" (an outgoing call may still be setting up)
_THERE = {"outgoing": ("active", "held", "dialing", "alerting"), "incoming": ("active", "held")}


@dataclass
class LossRecord:
    """One call of ours that was up when a link was lost: the only memory of it.
    "Stranded", "orphaned_call" and the faster reconnect are all derived from the records. It lives until a
    consistent call list no longer shows a matching call."""
    direction: str              # "outgoing" (dialed) or "incoming" (answered)
    number: str                 # "" for a hidden caller: such a call is reported and never ended
    active: bool                # the call may have been active at the loss; unknown counts as active
    lost_at: float              # monotonic clock when the loss was first seen
    lost_wall: float            # wall clock at the same moment
    report_only: bool = False   # never to be ended: reported while a matching call is listed
    written: bool = False       # the one AT+CHUP of this record has been used (ever, on any link)
    serial: int | None = None   # the call it is bound to on the current link, or None

    def matches(self, row):
        """Is this row (a ClccEntry of THIS reading) a call this record may be about? Says nothing about ending it."""
        if row.direction != self.direction or row.state not in _THERE[self.direction]:
            return False
        return (row.number == "" and self.number == "") or same_number(row.number, self.number)

    def may_end(self, rows, now, wall, ind):
        """May AT+CHUP be written now? All must hold on `rows`. The number is the one the row itself carries: a number
        the tracker remembers does not count. `ind` is (call, callsetup, callheld) as read with these rows: the row's
        state must be positively explained by it (row_agrees), so a list that says active while the phone says a call
        is still setting up (a person's redial) never authorizes the hang-up."""
        if (not END_SURVIVING_CALL or self.written or self.report_only
                or window_over(self.lost_at, self.lost_wall, now, wall) or len(rows) != 1):
            return False
        row = rows[0]
        return (self.matches(row) and bool(self.number) and row.mpty == 0 and not policy.is_emergency(row.number)
                and row.state in (("active", "held") if self.active else ("active",)) and row_agrees(row, ind))


class ClaimBook:
    def __init__(self):
        self.claims = []
        self.losses = []         # LossRecords, oldest first
        self._released = []      # (number, until): release-only answer claims that vanished, this link epoch

    # --- creating and settling
    def add_dial(self, number, now):
        claim = Claim(None, DIAL, number, IN_FLIGHT, now, expires=now + CLAIM_SECONDS)
        self.claims.append(claim)
        return claim

    def add_answer(self, call, now):
        claim = Claim(call.serial, ANSWER, call.number, IN_FLIGHT, now)
        self.claims.append(claim)
        return claim

    def confirm(self, claim, now):
        claim.status = CONFIRMED
        if claim.kind == DIAL and claim.serial is None:
            claim.expires = now + CLAIM_SECONDS      # the 30 s count from ATD OK

    def release_only(self, claim):
        claim.status = RELEASE_ONLY

    def give_up_answer(self, path):
        """The service gave up the call at `path` after its Answer (confirmed or still in flight): the answer
        claim becomes release-only. True when a claim was changed."""
        for claim in self.claims:
            if (claim.kind == ANSWER and claim.serial is not None and path_for(claim.serial) == path
                    and claim.status in (IN_FLIGHT, CONFIRMED)):
                claim.status = RELEASE_ONLY
                return True
        return False

    def discard(self, claim):
        if claim in self.claims:
            self.claims.remove(claim)

    def rebind(self, old, new):
        """The call under serial `old` went on under `new` (a ringing row that lost its number): its claim goes with it."""
        for claim in self.claims:
            if claim.serial == old:
                claim.serial = new

    def claim_for(self, serial):
        return next((c for c in self.claims if c.serial is not None and c.serial == serial), None)

    # --- upkeep
    def expire(self, now):
        self.claims = [c for c in self.claims
                       if not (c.kind == DIAL and c.serial is None and c.status in (IN_FLIGHT, CONFIRMED)
                               and c.expires is not None and now > c.expires)]

    def prune(self, calls, now):
        """Forget bound claims whose call is gone. `now` is required (a default would make the memory below
        silently off): a vanished release-only (or still in-flight) answer claim is remembered for RELEASED_MEMORY_SECONDS: the call may only have been missing from the lists and come back under a new
        serial, and the service must not be allowed to answer that same ringing call twice.
        Ceiling: matching is by number (or "no number"), so a genuinely new call from the same caller inside the
        window is left to ring for the handset; the upgrade path is a phone-side call id, which AT+CLCC lacks."""
        live = {c.serial for c in calls}
        for c in self.claims:
            if (c.kind == ANSWER and c.status in (RELEASE_ONLY, IN_FLIGHT) and c.serial is not None
                    and c.serial not in live):
                self._released.append((c.number, now + RELEASED_MEMORY_SECONDS))
        self.claims = [c for c in self.claims if c.serial is None or c.serial in live]

    def bind(self, calls, now):
        """Bind each unbound dial claim to its call. Returns how many bound."""
        self.expire(now)
        bound = 0
        for claim in self.claims:
            if claim.kind != DIAL or claim.serial is not None or claim.status not in (IN_FLIGHT, CONFIRMED):
                continue
            free = [c for c in calls if c.direction == "outgoing" and not c.preexisting
                    and self.claim_for(c.serial) is None]
            pick = next((c for c in free if same_number(c.number, claim.number)), None)
            if pick is None and len(calls) == 1 and _unbound_row(calls[0], calls, claim):
                pick = calls[0] if calls[0] in free else None
            if pick is not None:
                claim.serial = pick.serial
                claim.expires = None
                bound += 1
        return bound

    # --- link loss: claims become records, records are judged by call lists
    def on_link_lost(self, now, wall, view=None):
        """Every claim becomes a LossRecord stamped with the time the loss was FIRST seen. Existing records are only
        unbound, never restamped, so a second call changes nothing else. A claim without the phone's OK (ATD or ATA) is
        report-only: it may have made no call, and a person's matching call must not be ended."""
        self.expire(now)
        for c in self.claims:
            sure = c.status == CONFIRMED
            self.losses.append(LossRecord(
                "outgoing" if c.kind == DIAL else "incoming", c.number, _active_at_loss(c, view), now, wall,
                report_only=not sure, written=c.chup_written))
        self.claims = []
        for rec in self.losses:
            rec.serial = None
        self._released = []     # a new link epoch starts clean

    def judge(self, rows, calls, now, wall, ind):
        """Fold one consistent list (`rows`: ClccEntry, `calls`: the tracker's listed calls) into the records. No matching
        row: the record is over. An unbound record is bound to its row: this is the one decision point (the first list
        of a link); it is returned, at most one, when it may be ended, else it becomes report-only. Later lists only
        drop records whose call is gone."""
        by_idx = {c.idx: c for c in calls}
        end = None
        for rec in list(self.losses):
            row = next((r for r in rows if rec.matches(r)), None)
            if row is None:
                if any(r.number == "" and r.direction == rec.direction and r.state in _THERE[rec.direction] for r in rows):
                    rec.report_only = True      # our call may be the row that shows no number: reported, never ended
                else:
                    self.losses.remove(rec)
                continue
            if rec.serial is not None:
                continue
            rec.serial = by_idx[row.idx].serial if row.idx in by_idx else None
            if end is None and rec.may_end(rows, now, wall, ind):
                end = rec
            else:
                rec.report_only = True
        return end

    def loss_for(self, serial):
        """The record about to end, or that has ended, the call with this serial (nobody else may act on it)."""
        return next((r for r in self.losses
                     if r.serial is not None and r.serial == serial and (r.written or not r.report_only)), None)

    def loss_times(self):
        """(lost_at, lost_wall) of every record: the immutable copy other threads read."""
        return tuple((r.lost_at, r.lost_wall) for r in self.losses)

    def recently_released(self, number, now):
        """True while a vanished release-only answer claim for this number is remembered. A claim with no number (a hidden caller)
        could have been anyone, so it matches every number: ceiling, a different caller right after a released hidden call is left
        to ring for the handset until the window ends."""
        self._released = [(n, until) for n, until in self._released if now <= until]
        return any(not n or n == number or same_number(n, number) for n, _ in self._released)

    def unsettled_unlisted(self, number, calls):
        """True when an answer claim we may have sent ATA for (release-only or in flight) is still held on a serial that is not in
        `calls` and carries this number: the call may have come back under another serial (a claim follows only ONE of two
        numberless rows that both continue it), so a ringing call with the same number is not answerable. Answer only."""
        live = {c.serial for c in calls}
        return any(c.kind == ANSWER and c.status in (RELEASE_ONLY, IN_FLIGHT) and c.serial is not None and c.serial not in live
                   and (not c.number or c.number == number or same_number(c.number, number)) for c in self.claims)

    def released_open(self, now):
        """True while any answer claim we may have sent ATA for, and never settled (release-only or still in flight), is either
        still held or remembered after its call vanished. A ringing row with NO number could be that caller, so decide() refuses
        it (answer only). Ceiling: any such claim blocks every hidden ringing row for the window, not just its own caller; the
        upgrade path is a phone-side call id, which AT+CLCC lacks."""
        self.recently_released("", now)         # drops the expired memories
        return bool(self._released) or any(c.kind == ANSWER and c.status in (RELEASE_ONLY, IN_FLIGHT) for c in self.claims)


def _active_at_loss(claim, view):
    """Was the claim's call active at the loss? `view` is (call indicator, listed calls) as they were at that moment,
    not when a poll happened to run. False only when the list positively shows the call still setting up AND the call
    indicator says no call is active; anything else, including no answer, counts as active (a held call may then be ended)."""
    if view is None or claim.serial is None:
        return True
    call_ind, calls = view
    call = next((c for c in calls if c.serial == claim.serial), None)
    return call is None or call.state in ("active", "held") or call_ind != 0


def row_agrees(row, ind):
    """Does (call, callsetup, callheld) positively explain this one row? An active row is exactly one active call, a held
    row exactly one call on hold with no active call. An unknown indicator (None) explains nothing."""
    return tuple(ind) == {"active": (1, 0, 0), "held": (1, 0, 2)}.get(row.state)


def window_over(lost_at, lost_wall, now, wall):
    """Past the window on EITHER clock, or the wall clock went backward (a Mac asleep stops the monotonic one)."""
    return now - lost_at > END_AFTER_LOSS_SECONDS or wall - lost_wall > END_AFTER_LOSS_SECONDS or wall < lost_wall


def _unbound_row(call, calls, claim):
    """The only call, outgoing and still setting up, with no number or the dialed one: ours, not yet bound."""
    return (len(calls) == 1 and call.direction == "outgoing" and not call.preexisting
            and call.state in ("dialing", "alerting") and (call.number == "" or same_number(call.number, claim.number)))


# --- the decision table (5.4) ----------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    kind: str = ""      # "", "refused", "gone", "multiple", "doubt"

    def error(self, action):
        """The exception the backend raises for a refusal."""
        cls = {"gone": CallGone, "multiple": MultipleCalls}.get(self.kind)
        if cls is None:
            cls = {"answer": AnswerRefused, "send_tone": ToneRefused}.get(action, HangupRefused)
        return cls(self.reason)


ALLOW = Decision(True)


def _no(reason, kind="refused"):
    return Decision(False, reason, kind)


def categorize(call, calls, book, now):
    """Which row of the 5.4 table this call is. Returns (category, claim or None)."""
    if book.loss_for(call.serial) is not None:
        return CLAIM_END_ONLY, None
    claim = book.claim_for(call.serial)
    if claim is not None:
        if claim.status == RELEASE_ONLY:
            return CLAIM_RELEASE_ONLY, claim
        if claim.kind == DIAL:
            return DIAL_BOUND, claim
        return (ANSWER_IN_FLIGHT if claim.status == IN_FLIGHT else CLAIM_CONFIRMED), claim
    if call.preexisting:
        return PREEXISTING, None
    for pending in book.claims:
        if (pending.kind == DIAL and pending.serial is None and pending.status in (IN_FLIGHT, CONFIRMED)
                and pending.expires is not None and now <= pending.expires and _unbound_row(call, calls, pending)):
            return DIAL_UNBOUND, pending
    if call.state == "incoming" and len(calls) == 1 and not policy.is_emergency(call.number):
        return UNCLAIMED_INCOMING, None
    return UNCLAIMED_OTHER, None


def decide(action, call, calls, book, now, *, hidden_ok=True):
    """May `action` ('answer', 'hangup', 'hangup_all', 'send_tone') be applied to `call`?

    `calls` must be the fresh AT+CLCC result for this very job. `call` is None when the path is absent.
    `hidden_ok` is HiddenCallerGate.allows_decline(now): without it a hidden number is not declined (D3).
    A ghost (listed=False) is treated as absent, so passing tracker.calls() is safe too.
    """
    calls = [c for c in calls if c.listed]
    if call is not None and not call.listed:
        call = None
    if action == "hangup_all":
        return _decide_hangup_all(calls, book, now)
    if call is None:
        return _no("that call is gone", "gone")
    cat, claim = categorize(call, calls, book, now)
    if action == "answer":
        if cat != UNCLAIMED_INCOMING:
            return _no("not ringing any more; not ours")
        if book.recently_released(call.number, now):
            return _no("this call was answered a moment ago and released; left to ring")
        if call.number and book.unsettled_unlisted(call.number, calls):
            return _no("a call with this number was answered and released a moment ago and is not listed; left to ring")
        if not call.number and book.released_open(now):
            return _no("a call we tried to answer was released a moment ago; a ringing row with no number could be it")
        return ALLOW
    if action == "hangup":
        if cat == UNCLAIMED_INCOMING:
            return ALLOW if call.number or hidden_ok else _no("a hidden number is not declined yet")
        if cat in (CLAIM_CONFIRMED, DIAL_BOUND, DIAL_UNBOUND):
            if len(calls) > 1:
                return _no("a second call exists; this call cannot be ended alone", "multiple")
            if _in_doubt(claim, call):
                return _no("not sure this is still our call", "doubt")
            return ALLOW
        return _no("not a call this service owns")
    if action == "send_tone":
        if cat in (CLAIM_CONFIRMED, DIAL_BOUND) and call.state == "active" and len(calls) == 1 and not _in_doubt(claim, call):
            return ALLOW
        return _no("tones only go to an active call this service owns")
    raise ValueError("unknown action")


def _decide_hangup_all(calls, book, now):
    if not calls:
        return _no("no call to end", "gone")
    if len(calls) > 1:
        return _no("a second call exists; calls cannot be ended together", "multiple")
    cat, claim = categorize(calls[0], calls, book, now)
    if cat in (CLAIM_CONFIRMED, DIAL_BOUND, DIAL_UNBOUND):
        return _no("not sure this is still our call", "doubt") if _in_doubt(claim, calls[0]) else ALLOW
    return _no("not a call this service owns")


def _in_doubt(claim, call):
    """A claim whose call may have been replaced under the same serial (the tracker continues a numberless row into a
    pinned call; design review B1) acts only on a row that itself carries the claim's number: the number the tracker
    remembers does not count, as in Claim-less `may_end`."""
    return bool(claim is not None and claim.identity_doubt
                and not (claim.number and same_number(call.row_number, claim.number)))


# --- audio decisions (6.2) -------------------------------------------------------------------


@dataclass(frozen=True)
class ScoDecision:
    accept: bool
    reason: str
    drop_link: bool = False         # reject, then close the DLC and drop the ACL (a person's live call)
    disconnect_live: bool = False   # also disconnect an already-up SCO (a release-only claim)


def sco_decision(calls, book, now, *, ready, current_connection, peer_is_bond, handle_live,
                 inband=False, ring_handle=False):
    """Accept or reject a synchronous connection request, on the claims and the latest call list.

    `calls` is whatever the caller decides is "the latest": the spec says the snapshot, so ghosts are NOT
    filtered here (a ghost may still be a live call whose audio must not be mixed with ours).
    """
    cats = [categorize(c, calls, book, now) for c in calls]
    drop = any(c.state in LIVE_STATES and cat in FOREIGN for c, (cat, _) in zip(calls, cats))
    release = any(cat == CLAIM_RELEASE_ONLY for cat, _ in cats)

    def verdict(accept, reason):
        return ScoDecision(accept, reason, drop_link=drop and not accept, disconnect_live=release)

    if not (ready and current_connection and peer_is_bond):
        return verdict(False, "link not ready for audio")
    if len(calls) != 1:
        return verdict(False, "audio only for a single call")
    call, (cat, claim) = calls[0], cats[0]
    if policy.is_emergency(call.number):
        return verdict(False, "never audio for an emergency number")
    if not handle_live:
        return verdict(False, "no live audio handle")
    if cat in OWNED:
        if claim is not None and claim.sco_ups >= MAX_SCO_UPS:
            return verdict(False, "audio already came up twice for this call")
        return verdict(True, "audio for a call this service owns")
    if inband and ring_handle and cat == UNCLAIMED_INCOMING and call.state == "incoming" and not call.preexisting:
        return verdict(True, "in-band ring audio (fallback)")
    return verdict(False, "audio refused: not a call this service owns")


CLAIMED_CALL_GONE = "the claimed call is gone"     # the phone reopened the audio link after our call ended (counted in sco)


def sco_violation(calls, book, now, *, inband=False):
    """The running invariant: a reason to disconnect an up SCO at once, or None.

    With `inband` (the D2 fallback) a single unclaimed ringing call may hold an SCO until it leaves incoming.
    """
    cats = [(c, categorize(c, calls, book, now)[0]) for c in calls]
    if inband and len(cats) == 1 and cats[0][1] == UNCLAIMED_INCOMING:
        return None
    for c, cat in cats:
        if cat in OWNED and _in_doubt(book.claim_for(c.serial), c):
            return "not sure this is still our call"      # the audio link goes back to the phone; nothing is hung up
    owned = [c for c, cat in cats if cat in OWNED]
    if any(cat == CLAIM_RELEASE_ONLY for _, cat in cats):
        return "the claim became release-only"
    if not owned:
        return CLAIMED_CALL_GONE
    if len(owned) > 1:
        return "more than one claimed call"
    for c, cat in cats:
        if cat not in OWNED and c.state in LIVE_STATES:
            return "another call is live"
    return None


def audio_permitted(call, calls, book, now):
    """May real call audio flow for `call`? Narrower than the category (which still drives the accept table):
    the call is the one listed, active, not an emergency number and has no LossRecord, and its OWN claim is
    CONFIRMED, bound to this very serial, with no latched audio loss. An in-flight claim, an unbound dial claim and
    a release-only claim never qualify."""
    if len(calls) != 1 or calls[0] is not call or not call.listed or call.state != "active":
        return False
    if policy.is_emergency(call.number) or book.loss_for(call.serial) is not None:
        return False
    claim = book.claim_for(call.serial)
    return (claim is not None and claim.serial == call.serial and claim.status == CONFIRMED
            and not claim.audio_lost)


@dataclass(frozen=True)
class AudioStopPlan:
    keep_silent: bool       # keep the SCO up, sending silence, until the call disappears
    release_only: bool     # turn an unconfirmed answer claim into release-only


def audio_stop_plan(calls, book, now):
    """What audio_stop does with an SCO that is up (5.5a)."""
    only = calls[0] if len(calls) == 1 else None
    if only is not None:
        cat, claim = categorize(only, calls, book, now)
        if cat in (CLAIM_CONFIRMED, DIAL_BOUND):
            return AudioStopPlan(not _in_doubt(claim, only), False)     # in doubt: hand the audio link back, never keep it
        if cat == ANSWER_IN_FLIGHT:
            return AudioStopPlan(False, True)
    return AudioStopPlan(False, False)


# --- D3 --------------------------------------------------------------------------------------


class HiddenCallerGate:
    """Decision D3: a hidden-number caller is not declined until READY has held for `hold` seconds.

    `hold=0` disables the gate (the supervised session does that on purpose). Ceiling: this treats every
    nonempty-number call alike; the Mac cannot see an emergency call made while it was disconnected.
    """

    def __init__(self, hold=HIDDEN_HOLD_SECONDS):
        self.hold = hold
        self._since = None

    def ready(self, now):
        if self._since is None:
            self._since = now

    def lost(self):
        self._since = None

    def allows_decline(self, now):
        if self.hold <= 0:
            return True
        return self._since is not None and now - self._since >= self.hold
