"""The microphone rule.

NEVER MUTE, OR LEAVE MUTED, A NODE THAT MAY CARRY A CALL THE SERVICE DOES NOT
OWN, even at the cost of muting later or not at all.

Part (a): while a call of ours is up, links into the phone's uplink that are not
ours are deleted. Always safe, needs no call list.
Part (b): the uplink stream node is muted only on proof that the one live call
on the phone is ours (prove_sole_owner), with an owner record on disk BEFORE
the mute, and unmuted on every exit (UplinkCut).
No Linux imports here; the backend does the pw-dump, pw-link and wpctl work.
"""
import json
import logging
import os
import threading
import time
from pathlib import Path

from .policy import same_number

log = logging.getLogger("sparephone")

RECORD_SUFFIX = ".uplink-mute"
UNMUTE_FAST_TRIES = 20          # failed unmutes tried on every poll; after that one poll in UNMUTE_SLOW_EVERY
UNMUTE_SLOW_EVERY = 20
DECISION_BUDGET = 3.0           # seconds: a proof whose reads took longer is not used
PROBLEM_AFTER = 3               # failed unmutes before status reports a problem


class RecordUnreadable(Exception):
    pass


# ---------- the owner record ----------

def record_path(state_file):
    """The owner record sits beside the call state file, as its own file: the
    service's and the guard's cleanup of the state file cannot remove it."""
    return Path(str(state_file) + RECORD_SUFFIX)


def write_record(path, serial, node, call_path, call_id, seen_seq):
    """Atomic, fsynced, mode 0600. No number and no address in it."""
    data = {"v": 1, "serial": serial, "node": node, "call_path": call_path,
            "call_id": call_id, "seen_seq": seen_seq}
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_record(path):
    """The record as a dict, None when there is none; RecordUnreadable when there
    is a file that cannot be used (the caller must not treat that as 'no mute')."""
    try:
        with open(path) as f:
            rec = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise RecordUnreadable(type(e).__name__)
    serial = rec.get("serial") if isinstance(rec, dict) else None
    if not _is_int(serial):
        raise RecordUnreadable("no serial")
    return rec


def remove_record(path):
    """True when the record is gone (or was never there); False when it could not be
    removed. Never raises: a record that cannot be unlinked must not abort a poll."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.error("the uplink mute record could not be removed (%s)", type(e).__name__)
        return False
    return True


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# ---------- the proof, and the per-poll justification ----------

# A call may carry our mute only in a state where a person cannot be answering it on the
# handset: ringing or waiting states are the ones a person can take over, so they never count.
# Order matters too: a call that moves BACK (active to dialing) is a different call at a reused path.
_STATE_RANK = {"dialing": 1, "alerting": 2, "active": 3}
_STATES_FOR = {"outgoing": ("dialing", "alerting", "active"), "incoming": ("active",)}


def _state_problem(direction, state, floor=0):
    """None when `state` may carry our mute for a call of this direction, else why not.
    `floor` is the rank the call had when it was muted: it may not go back below it."""
    if state == "disconnected":
        return "our call is ending"
    if state not in _STATES_FOR.get(direction, ()):
        return "our call is not in a state only we can be on"
    if _STATE_RANK[state] < floor:
        return "our call went back to an earlier state"
    return None


def _same_identity(owned, c):
    """Is call `c` the call `owned` describes? None when it is, else why not."""
    why = _state_problem(owned.get("direction"), c.get("state"))
    if why:
        return why
    seq = owned.get("seen_seq")
    if seq is None:
        return "no first-seen marker for our call"
    if c.get("seen_seq") != seq:
        return "a different call is at our path"
    mine, theirs = owned.get("number") or "", c.get("number") or ""
    if mine and (not theirs or not same_number(mine, theirs)):
        return "a different call is at our path (number)"
    return None


def prove_sole_owner(calls_a, report, calls_b, owned_before, owned_after):
    """Proof P: (True, facts) only when a list read, a
    graph report and a second list read, all taken for THIS decision, show
    exactly one call on the phone, and it is the service's own, on one named
    uplink node. Anything else is (False, reason): nothing is muted."""
    if calls_a is None or calls_b is None:
        return False, "call list unreadable"
    if owned_before is None or owned_after is None:
        return False, "ownership not held"
    if (owned_before.get("call_id") != owned_after.get("call_id")
            or owned_before.get("path") != owned_after.get("path")):
        return False, "ownership changed during the decision"
    path = owned_before.get("path")
    for calls in (calls_a, calls_b):
        if path not in calls:
            return False, "our call is not listed"
        if len(calls) != 1:
            return False, "another call is listed"
    if owned_before.get("seen_seq") is None:
        return False, "no first-seen marker for our call"
    a, b = calls_a[path], calls_b[path]
    for c in (a, b):
        why = _same_identity(owned_before, c)
        if why:
            return False, why
    if a.get("seen_seq") != b.get("seen_seq"):
        return False, "a different call is at our path (marker)"
    if not isinstance(report, dict) or report.get("unreadable") or report.get("error"):
        return False, "audio graph unreadable"
    node, serial, muted = report.get("uplink_node"), report.get("uplink_serial"), report.get("uplink_muted")
    if not _is_int(node):
        return False, "uplink node not one named node"
    if not _is_int(serial):
        return False, "uplink node has no serial"
    if not isinstance(muted, bool):
        return False, "mute value unreadable"
    return True, {"serial": serial, "node": node, "call_path": path,
                  "call_id": owned_before.get("call_id"), "seen_seq": owned_before.get("seen_seq"),
                  "direction": owned_before.get("direction"), "rank": _STATE_RANK[b.get("state")]}


def unjustified(record, current, owned):
    """While MUTED, every poll: None if the mute is still justified by this poll's
    own list and the service's ownership, else the reason it is not."""
    if current is None:
        return "call list unreadable"
    path = record.get("call_path")
    if path not in current:
        return "our call is gone"
    if len(current) != 1:
        return "another call is listed"
    if owned is None or owned.get("call_id") != record.get("call_id") or owned.get("path") != path:
        return "ownership lost"
    c = current[path]
    why = _state_problem(record.get("direction"), c.get("state"), record.get("rank") or 0)
    if why:
        return why
    if c.get("seen_seq") != record.get("seen_seq"):
        return "a different call is at our path"
    return None


# ---------- the guard ----------

STOP_UNMUTE_TRIES = 3           # a clean stop is not restarted: its unmute gets a few tries, not one
STOP_UNMUTE_PAUSE = 0.2


def _unmute_retrying(set_mute, serial, tries=STOP_UNMUTE_TRIES, pause=STOP_UNMUTE_PAUSE):
    for n in range(max(1, tries)):
        try:
            if set_mute(serial, False):
                return True
        except Exception:
            pass
        if n + 1 < tries:
            time.sleep(pause)
    return False


def guard_clear(record_file, probe, set_mute, sweep=None, tries=STOP_UNMUTE_TRIES, pause=STOP_UNMUTE_PAUSE):
    """Run by the crash guard after its call step. Unmutes the node the record
    names, found by serial from a fresh graph read. Needs no call list and removes
    no links: unmuting never silences anyone, and a link into the uplink may belong
    to a call that is not ours. A record that cannot be read is answered by `sweep`
    (unmute every uplink node of this phone), and the file goes only when that read
    back. The record is deleted only when the node is gone, reads unmuted, or an
    unmute was read back. Returns the actions, as text."""
    try:
        rec = read_record(record_file)
    except RecordUnreadable as e:
        if sweep is None:
            return [f"the uplink mute record cannot be read ({e}); leaving it"]
        try:
            done = sweep() == "clear"
        except Exception:
            done = False
        if done and remove_record(record_file):
            return [f"the uplink mute record cannot be read ({e}); every uplink of the phone is unmuted; record removed"]
        return [f"the uplink mute record cannot be read ({e}); could not confirm the uplinks are unmuted; leaving it"]
    if rec is None:
        return []
    serial = rec["serial"]
    state = probe(serial)
    if state == "absent":
        gone = remove_record(record_file)
        return ["the muted uplink node is gone; record removed" if gone else "the node is gone; record could not be removed"]
    if state == "unmuted":
        gone = remove_record(record_file)
        return ["the uplink is not muted; record removed" if gone else "not muted; record could not be removed"]
    if state == "muted":
        if _unmute_retrying(set_mute, serial, tries, pause):
            gone = remove_record(record_file)
            return ["uplink unmuted" if gone else "uplink unmuted; record could not be removed"]
        return ["uplink unmute could not be confirmed; record kept"]
    return ["cannot read the audio graph; leaving the uplink mute record"]


# ---------- the state machine ----------

NONE, MUTED, CLEARING = "none", "muted", "clearing"


class UplinkCut:
    """States NONE, MUTED, CLEARING. CLEARING means an
    unmute is owed: the record is on disk and a mute may be on the node. The
    state is set to CLEARING BEFORE a mute is sent, so no path can mute without
    owing the unmute."""

    def __init__(self, backend, record_file=None, clock=time.monotonic):
        self.backend = backend
        self.clock = clock
        self.record_file = Path(record_file) if record_file else None
        self._lock = threading.RLock()
        self.links_removed = 0          # foreign links deleted since the service started
        self.links = "idle"             # idle | clean | unreadable | found_not_removed | removed | unsupported
        self.state = NONE
        self.record = None
        self.decision = None            # None | "muted" | "not_proven"
        self.reason = None
        self.tries = 0                  # failed unmutes since the last success
        self.polls_clearing = 0
        self.attempt_poll = -1          # the poll number of the last mute decision (one per poll)
        self.problem = None
        self.burned = None              # call id whose proof was lost while muted: never muted again (no flapping)
        self.unconfirmed = False        # a mute was sent and not read back: "unmuted" alone is not proof it is off
        self.stopped = False            # set at service stop: nothing is muted after it
        # "Noticing faster": which path saw the foreign link first, and when each step happened
        # (ms after the notice). notice_ms: from the trigger (the monitor line read, the changed snapshot
        # read, or the poll starting) to the check starting. since_clean_ms: from the last check that found
        # the uplink clean to the trigger (an UPPER bound on how long the link had lived), None when none.
        self.noticed_by = None          # "poll" | "fast" | "event"
        self.notice_ms = None
        self.since_clean_ms = None
        self.steps = {}                 # mute_ms, remove_ms, hangup_ms (first time each)
        self._t0 = None
        self._open = False              # a notice is open until a check finds the uplink clean
        self._last_clean = None
        self._load()

    # ----- capabilities -----

    def _can_remove(self):
        return callable(getattr(self.backend, "uplink_remove_foreign", None))

    def can_mute(self):
        return (self.record_file is not None
                and all(callable(getattr(self.backend, n, None)) for n in ("uplink_probe", "uplink_set_mute")))

    # ----- part (a) -----

    def begin_notice(self, by, t, t_check=None):
        """A check saw a foreign link: the first sighting of an episode starts the clock at the trigger `t`;
        `t_check` is when the check started (the trigger itself when it is None)."""
        with self._lock:
            if self._open:
                return
            self._open, self._t0, self.noticed_by, self.steps = True, t, by, {}
            self.notice_ms = max(0, round(((t if t_check is None else t_check) - t) * 1000))
            self.since_clean_ms = None if self._last_clean is None else max(0, round((t - self._last_clean) * 1000))

    def stamp(self, name):
        """Records the first time a step (mute_ms, remove_ms, hangup_ms) happens after the notice."""
        with self._lock:
            if self._t0 is not None and name not in self.steps:
                self.steps[name] = max(0, round((self.clock() - self._t0) * 1000))

    def remove_early(self, ids):
        """The fast path: delete the links the check's own graph read just named, before the check's other
        reads (no second graph read). Same accounting as cut_foreign, which is then skipped for this report
        (`early_done`). Returns True when it acted; the caller has already decided owned_up and sole."""
        if not self._can_early():
            return False
        try:
            res = self.backend.uplink_remove_ids(ids)
        except Exception as e:
            log.error("uplink links: removal failed: %s", type(e).__name__)
            res = {"read": False, "found": 0, "removed": 0}
        self._account(res)
        return True

    def _can_early(self):
        return callable(getattr(self.backend, "uplink_remove_ids", None))

    def cut_foreign(self, report, owned_up, sole=True, early_done=False):
        """Called once per poll with the poll's routing report. Acts only while a
        call of ours is up AND it is the only call that can be on the uplink (`sole`:
        no other call is listed, or the others are held): a link into the uplink may
        be a person's own microphone on a call that is not ours. The report says whether to look; the backend decides
        and acts from its own fresh graph read. An unreadable graph changes
        nothing and is reported."""
        if not owned_up:
            self.links = "idle"
            self._last_clean = None
            return
        if early_done:
            return                          # remove_early already removed and accounted for these links
        if not sole:
            self.links = "other_call"      # nothing is deleted while another call may be on the node
            return
        if not self._can_remove():
            self.links = "unsupported"
            return
        if report.get("unreadable") or report.get("error"):
            if self.links != "unreadable":
                log.error("uplink links: the audio graph could not be read; nothing removed")
            self.links = "unreadable"
            return
        if not report.get("uplink_foreign_links"):
            # a violation into the uplink the report cannot name ids for is not "clean"
            named = any(str(b).startswith("uplink") or "unknown endpoint" in str(b)
                        for b in report.get("bad_links") or [])
            self.links = "unidentified" if named else "clean"
            if not named:
                self._open, self._last_clean = False, self.clock()
            return
        try:
            res = self.backend.uplink_remove_foreign()
        except Exception as e:
            log.error("uplink links: removal failed: %s", type(e).__name__)
            res = {"read": False, "found": 0, "removed": 0}
        self._account(res)

    def _account(self, res):
        if not res.get("read"):
            self.links = "unreadable"
            return
        removed = int(res.get("removed") or 0)
        self.links_removed += removed
        if removed:
            self.stamp("remove_ms")
        if removed:
            log.warning("foreign link removed from the uplink (%d so far)", self.links_removed)
        self.links = "found_not_removed" if res.get("found", 0) > removed else (
            "removed" if removed else "clean")

    # ----- part (b): entering -----

    def _load(self):
        """At construction: a record on disk means a mute may be on. Owe the unmute."""
        if self.record_file is None:
            return
        try:
            rec = read_record(self.record_file)
        except RecordUnreadable as e:
            # A mute may be on and nothing says which node: no new call starts, no mute is made,
            # and every uplink node of the phone is unmuted (unmuting never silences anyone).
            self.problem = f"the uplink mute record cannot be read ({e}); unmuting every uplink of the phone"
            log.error(self.problem)
            self.record, self.state = {"serial": None, "sweep": True}, CLEARING
            return
        if rec is not None:
            self.record, self.state = rec, CLEARING
            log.warning("an uplink mute record was found at start; the unmute is owed")

    def blocks_new_call(self):
        """A call of ours must not START while our own mute may still be on the node."""
        return self.state != NONE

    def try_mute(self, poll_no, owned, read_calls, read_report):
        """At a routing-violation fail-closed (and on later polls while it fails).
        `read_calls()` and `read_report()` take FRESH reads, in this order: list,
        graph, list; `owned()` is the service's current ownership. Returns the
        decision text. Mutes only on proof P. Each read is checked against the
        budget as it lands, and a first read that fails ends the attempt at once
        (no graph read, no second list read: nothing is muted on that decision)."""
        with self._lock:
            if self.stopped:
                return self._no("the service is stopping")
            if self.state != NONE or self.attempt_poll == poll_no:
                return self.decision
            self.attempt_poll = poll_no
            if not self.can_mute():
                return self._no("not supported on this backend")
            before = owned()
            if before is not None and before.get("call_id") == self.burned:
                return self._no("the proof for this call was lost once while muted; not muting it again")
            t0 = time.monotonic()

            def late():
                return time.monotonic() - t0 > DECISION_BUDGET
            a = read_calls()
            if a is None:
                return self._no("call list unreadable")
            if late():
                return self._no("the reads took too long to count as fresh")
            report = read_report()
            if late():
                return self._no("the reads took too long to count as fresh")
            b = read_calls()
            ok, facts = prove_sole_owner(a, report, b, before, owned())
            if not ok:
                return self._no(facts)
            if late():
                return self._no("the reads took too long to count as fresh")
            try:
                write_record(self.record_file, facts["serial"], facts["node"], facts["call_path"],
                             facts["call_id"], facts["seen_seq"])
            except OSError as e:
                return self._no(f"record could not be written ({type(e).__name__})")
            # From here a mute may be on: the unmute is owed even if this process dies.
            self.record, self.state, self.tries, self.unconfirmed = facts, CLEARING, 0, True
            try:
                ok = bool(self.backend.uplink_set_mute(facts["serial"], True))
            except Exception as e:
                log.error("uplink mute failed: %s", type(e).__name__)
                ok = False
            if not ok:
                self.decision, self.reason = "not_proven", "the mute did not read back; checking it is off"
                return self._clear_step()
            self.state, self.decision, self.reason, self.unconfirmed = MUTED, "muted", None, False
            self.stamp("mute_ms")
            log.warning("uplink muted (call proven ours)")
            # Read C: the proof must still hold after the mute took effect.
            why = unjustified(facts, read_calls(), owned())
            if why:
                return self._leave(why)
            return self.decision

    def _leave(self, why):
        """MUTED to CLEARING: the proof is gone, so the unmute starts now, and status says so."""
        log.warning("uplink unmuted at once: %s", why)
        self.burned = self.record.get("call_id")
        self.state, self.decision, self.reason = CLEARING, "not_proven", why
        return self._clear_step()

    def _no(self, why):
        if why != self.reason:                 # a failing call is decided on every poll: log a change only
            log.warning("uplink not muted: %s", why)
        self.decision, self.reason = "not_proven", why
        return self.decision

    # ----- part (b): leaving -----

    def on_poll(self, current, owned):
        """Every poll. `current` is the poll's own call list (None if unreadable),
        `owned` the service's ownership. MUTED leaves on any loss of the proof, or
        when its node is gone or unmuted (the status must not say "on" over a node
        that is no longer muted); CLEARING tries again: every poll for the first
        tries, and every poll while any call is listed (a person's call may be on
        the node), otherwise one poll in UNMUTE_SLOW_EVERY."""
        with self._lock:
            if self.state == MUTED:
                why = unjustified(self.record, current, owned)
                if why is None:
                    try:
                        seen = self.backend.uplink_probe(self.record["serial"])
                    except Exception:
                        seen = "unknown"
                    if seen in ("absent", "unmuted"):
                        why = "the mute is no longer on the node" if seen == "unmuted" else "the muted node is gone"
                if why is None:
                    return
                log.warning("uplink unmute: %s", why)
                self.burned = self.record.get("call_id")
                self.state, self.decision, self.reason = CLEARING, "not_proven", why
            if self.state == CLEARING:
                self.polls_clearing += 1
                if (self.tries < UNMUTE_FAST_TRIES or current
                        or self.polls_clearing % UNMUTE_SLOW_EVERY == 0):
                    self._clear_step()

    def _clear_step(self):
        """One attempt to end the mute: from a fresh graph read of THE RAW GRAPH by
        serial, never from the interpreted routing report. The record goes only
        when the node is gone, or the unmute read back. After a mute that was sent
        and not read back, "unmuted" is not trusted either (a graph read can lag the
        command): an explicit unmute must read back first."""
        if self.record.get("sweep"):
            return self._sweep_step()
        serial = self.record["serial"]
        try:
            seen = self.backend.uplink_probe(serial)
        except Exception:
            seen = "unknown"
        if seen == "muted" or (seen == "unmuted" and self.unconfirmed):
            try:
                ok = bool(self.backend.uplink_set_mute(serial, False))
            except Exception:
                ok = False
            if not ok:
                self.tries += 1
                self._note_failure("unmute did not read back")
                return self.decision
            seen = "unmuted"
        elif seen == "unknown":
            self.tries += 1
            self._note_failure("audio graph or mute value unreadable")
            return self.decision
        # absent (a mute does not outlive its node), or unmuted and confirmed
        return self._finish("node gone" if seen == "absent" else "unmuted")

    def _sweep_step(self):
        """The record was unreadable: unmute every uplink node of the phone."""
        fn = getattr(self.backend, "uplink_unmute_all", None)
        try:
            res = fn() if callable(fn) else "unknown"
        except Exception:
            res = "unknown"
        if res != "clear":
            self.tries += 1
            self._note_failure("could not confirm the uplinks are unmuted")
            return self.decision
        return self._finish("every uplink unmuted")

    def _finish(self, how):
        if not remove_record(self.record_file):
            self.tries += 1
            self._note_failure("the owner record could not be removed")
            return self.decision
        self.state, self.record, self.tries, self.polls_clearing, self.problem = NONE, None, 0, 0, None
        self.unconfirmed = False
        log.info("uplink mute cleared (%s)", how)
        return self.decision

    def _note_failure(self, why):
        if self.tries >= PROBLEM_AFTER:
            self.problem = f"{why}: unmute still owed (tried {self.tries} times)"
        if self.tries == PROBLEM_AFTER:
            log.error("uplink unmute is not going through: %s", why)

    def release(self, owned_up=False):
        """Service stop: remove foreign links only while a call of ours is up (a link
        into the uplink may belong to a call that is not ours), then end any mute, with
        a few tries (a clean stop is not restarted). A mute that cannot be confirmed
        off stays on record for the guard."""
        with self._lock:
            self.stopped = True                # a poll still in flight cannot mute after this
            if owned_up and self._can_remove():
                try:
                    self.backend.uplink_remove_foreign()
                except Exception:
                    pass
            if self.state == MUTED:
                self.state, self.reason = CLEARING, "service stop"
            for n in range(STOP_UNMUTE_TRIES):
                if self.state != CLEARING:
                    break
                self._clear_step()
                if self.state == CLEARING and n + 1 < STOP_UNMUTE_TRIES:
                    time.sleep(STOP_UNMUTE_PAUSE)

    def status(self):
        with self._lock:
            return {"links": self.links, "foreign_links_removed": self.links_removed,
                    "mute": {NONE: "off", MUTED: "on", CLEARING: "clearing"}[self.state],
                    "mute_decision": self.decision, "mute_reason": self.reason,
                    "unmute_tries": self.tries, "problem": self.problem,
                    "noticed_by": self.noticed_by, "notice_ms": self.notice_ms,
                    "since_clean_ms": self.since_clean_ms,
                    "mute_ms": self.steps.get("mute_ms"), "remove_ms": self.steps.get("remove_ms"),
                    "hangup_ms": self.steps.get("hangup_ms")}
