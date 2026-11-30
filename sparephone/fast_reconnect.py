"""The audio watch's fast path (Linux), ON unless the owner's config says
`fast_reconnect = false` (a missing or invalid config also means off): before the WirePlumber restart, ask BlueZ to connect the
phone's hands-free profile and then its media profile.

Why it works (measured 2026-11-28, docs/SERVICE.md): after a reconnect
neither side brings those two profiles back, and PipeWire's Bluetooth
monitor counts the phone as connected only through the media profile. With
both requested the card returned with no restart in every round.

It was off by default at first: two calls on one such connection got no
audio from the phone, unexplained, and a WirePlumber restart did not cure
them (only a fresh phone connection did). Both followed the one recovery
that asked for media first, an order this code never uses. The default went
to ON on 2026-11-28 on a small sample (five recoveries, none failed, four
calls with audio, one phone and one laptop). So this module keeps the
evidence: how each connection was recovered, and how calls on it went.

Rules (each has a test):
- only on the run that first sees "connected, no card", only when decide()
  says so (no call, readable status), and only when the phone is still
  connected without a card AGE_WAIT_S later;
- before each request and at every read in between: no call in any form,
  the emergency window closed, the phone still there (guard());
- hands-free first; media only once telephony is up, inside its own budget;
  never media first or alone; judged by state (card, telephony, rule
  loaded) inside the budget, never by a reply;
- one attempt per no-card episode, BUDGET_S from the first request at most,
  and no attempt after CAP_FAILS failed ones in an hour (a recovery that
  ends within DROP_SOON_S counts as failed);
- a failure changes nothing: the restart follows on its usual schedule;
- the label of a connection is "fast" from the moment a request of ours was
  sent on it, until the phone is SEEN disconnected: a later restart, a late
  card or a missing card does not change it (when in doubt, "fast");
- a call that ends without call streams on a "fast" connection switches the
  fast path off until the service restarts, and on any connection raises a
  status problem. Nothing here claims a repair for that.
No address is read into a log line: the device is found by name, and a
reply is logged only if it is a plain error word.
"""
import json
import re
import statistics
import subprocess
import time

from . import boot_audio as ba
from . import paths
from . import store
from .policy import load_config, phone_name

TAG = "sparephone-audio-watch:"
WARN = "<4>"            # journald reads this prefix on stdout as priority "warning"
HFP_AG = "0000111f-0000-1000-8000-00805f9b34fb"         # the phone's hands-free gateway
A2DP_SOURCE = "0000110a-0000-1000-8000-00805f9b34fb"    # the phone's media source
AGE_WAIT_S = 3.0        # the connection must be at least this old: do not race BlueZ's own bring-up
HFP_BUDGET_S = 8.0      # telephony must be up this soon after the hands-free request, or no media request
BUDGET_S = 20.0         # from the first request to "usable", or the attempt has failed
POLL_S = 1.0
DROP_SOON_S = 60        # a fast-recovered connection that ends this soon is a failed recovery
LATE_RESTART_S = 120    # a card first seen this soon after a restart of ours is that restart's
CAP_WINDOW_S = 3600
CAP_FAILS = 3           # this many failed fast recoveries within the window: restarts only
NO_AUDIO_PROBLEM = "calls may have no audio until the phone reconnects"
METHODS = ("fast", "restart", "unknown")
KEEP_SECONDS = 500      # at most this many recovery times are kept for the numbers
# the waits, the two requests, and four gathers at their timeouts (the one that
# starts inside the budget may end after it)
WORST_CASE_S = int(AGE_WAIT_S + BUDGET_S + 2 * ba.BUSCTL_TIMEOUT
                   + 4 * (ba.STATUS_TIMEOUT + 2 * ba.BUSCTL_TIMEOUT))
_FRESH = {"tried": False, "since": None, "off": False, "problem": False, "seen_no": None,
          "seen_ok": None, "conn": None, "touched": False, "attempts": [], "capped_said": False}


def fstate(state):
    f = state.get("fast")
    if not isinstance(f, dict):                          # absent, or a damaged state file
        f = state["fast"] = {}
    for k, v in _FRESH.items():
        if k not in f:
            f[k] = list(v) if isinstance(v, list) else v
    if not isinstance(f["attempts"], list):
        f["attempts"] = []
    return f


def _link(facts):
    link = (facts.get("status") or {}).get("link")
    return link if isinstance(link, dict) else {}


def usable(facts):
    st = facts.get("status") or {}
    link = _link(facts)
    return link.get("card") is True and link.get("telephony") is True and st.get("rule_loaded") is True


def guard(facts):
    """None if the sequence may go on with these facts, else the code of the
    reason to stop. Stricter than decide(): it also refuses an open emergency
    window and any call the list shows, whatever the card says."""
    action, why = ba.decide(facts)
    code = why.split(":", 1)[0]
    if action != "restart" and code != "no_race":
        return code                                      # a call, the phone gone, an unreadable status
    st = facts.get("status") or {}
    if st.get("emergency_window") is not False:
        return "emergency_window"
    if st.get("call") or st.get("other_calls") or st.get("unclaimed_call"):
        return "call_up"
    if _link(facts).get("telephony") and facts.get("calls") != 0:
        return "calls_unread"
    if facts.get("calls"):                               # another phone's call, with the card present
        return "gateway_call"
    if facts.get("calls_unread"):
        return "gateways_unread"
    return None


def _recent_fails(f, now):
    f["attempts"] = [a for a in f["attempts"] if isinstance(a, dict) and now - a.get("t", 0) < CAP_WINDOW_S]
    return sum(1 for a in f["attempts"] if not a.get("ok"))


def _fail_last(f):
    if f["attempts"] and f["attempts"][-1].get("ok"):
        f["attempts"][-1]["ok"] = False


def _dropped_soon(fio, state, now, log, why):
    """A "fast" connection ended or lost its card again: log its life, and
    count it as a failed recovery if that was soon."""
    f = fstate(state)
    conn = f.get("conn") or {}
    if conn.get("method") != "fast" or not conn.get("recovered") or conn.get("drop_counted"):
        return
    lived = int(now - conn["recovered"])
    log(f"{TAG} FAST connection ended after {lived} s ({why})")
    conn["drop_counted"] = True
    if lived < DROP_SOON_S:
        _fail_last(f)
        _trial(fio, log, lambda t: t.__setitem__("fast_dropped_soon", t["fast_dropped_soon"] + 1))


def label(state, method, now):
    """How this connection's profiles were brought up. "fast" as soon as a
    request of ours was sent on it, and then until the phone is seen
    disconnected; "restart" replaces only "unknown"."""
    f = fstate(state)
    conn = f.get("conn")
    if f.get("touched"):
        method = "fast"
    if conn is None:
        f["conn"] = {"method": method, "recovered": now}
    elif conn.get("method") != "fast" and method in ("fast", "restart") and conn.get("method") != method:
        f["conn"] = {"method": method, "recovered": now}


def track(fio, state, facts, now, log):
    """Every run: the service's call counters first (a call and a disconnect
    can fall into one interval, and the call belongs to the connection it
    was made on), then the connection."""
    f = fstate(state)
    if f.get("since"):
        log(f"{TAG} previous run ended during a fast reconnect; nothing is assumed about it")
        f["since"] = None
    _counters(fio, state, facts, now, log)
    link = _link(facts)
    if facts.get("phone_connected") is False:            # seen disconnected: the only end of a connection
        _dropped_soon(fio, state, now, log, "the phone disconnected")
        f["conn"], f["touched"], f["problem"], f["tried"] = None, False, False, False
    elif facts.get("phone_connected") is True and link.get("card") is True:
        # a card we did not see come back: ours if a restart of ours just ran (its
        # result was read too early), otherwise not ours
        last = (state.get("actions") or [None])[-1]
        label(state, "restart" if last and now - last["t"] < LATE_RESTART_S else "unknown", now)
        f["tried"] = False


def _counters(fio, state, facts, now, log):
    f = fstate(state)
    st = facts.get("status") or {}
    no, ok = st.get("no_streams_calls"), st.get("streams_calls")
    if not isinstance(no, int) or not isinstance(ok, int) or isinstance(no, bool) or isinstance(ok, bool):
        return                                           # an older service: no counters
    if not isinstance(f["seen_no"], int) or not isinstance(f["seen_ok"], int) \
            or no < f["seen_no"] or ok < f["seen_ok"]:
        if isinstance(f["seen_no"], int) and f.get("off"):
            f["off"] = False
            log(f"{TAG} the service restarted; the fast path is enabled again")
        f["seen_no"], f["seen_ok"] = no, ok
        return
    conn = f.get("conn") or {}
    method = "fast" if f.get("touched") else (conn.get("method") or "unknown")
    new_no, new_ok = no - f["seen_no"], ok - f["seen_ok"]
    f["seen_no"], f["seen_ok"] = no, ok
    if new_ok:
        _trial(fio, log, lambda t: _count(t, method, "ok", new_ok))
        if not new_no:
            f["problem"] = False                         # a later call got its audio
    if new_no:
        totals = _trial(fio, log, lambda t: _count(t, method, "no", new_no)) or {}
        age = int(now - conn["recovered"]) if conn.get("recovered") else "unknown"
        split = ", ".join(f"{m}: {(totals.get('calls') or {}).get(m, {}).get('no', '?')}" for m in METHODS)
        f["problem"] = True
        strike = method == "fast" and not f.get("off")
        if strike:
            f["off"] = True
        log(f"{WARN}{TAG} WARNING CALL_NO_AUDIO method={method} since_recovery={age} s calls={new_no} "
            f"(calls without audio so far, {split}). {NO_AUDIO_PROBLEM}"
            + ("; the fast path is off until the service restarts" if strike else ""))


def allowed(fio, state, facts, now, log):
    """May this run try the fast path? decide() has already said "restart"."""
    f = fstate(state)
    if f.get("off") or f.get("tried"):
        return False
    if "rule_loaded" not in (facts.get("status") or {}) or guard(facts) is not None:
        return False                                     # an older service that cannot say, or a guard
    if fio.enabled() is not True:
        return False
    _dropped_soon(fio, state, now, log, "its card is missing again")
    if _recent_fails(f, now) >= CAP_FAILS:
        if not f.get("capped_said"):
            f["capped_said"] = True
            log(f"{TAG} FAST CAPPED {CAP_FAILS} fast recoveries failed within an hour; restarts only for now")
        return False
    f["capped_said"] = False
    return True


def attempt(io, fio, state, now, log):
    """The sequence. Returns "usable", "failed" or "stopped" (a guard said
    no: nothing more is sent in this run). Never raises."""
    f = fstate(state)
    f["tried"], f["since"] = True, now
    try:
        io.checkpoint(state)
    except Exception:
        pass
    try:
        result = _attempt(io, fio, state, now, log)
    except Exception as e:
        log(f"{TAG} FAST FAILED ({type(e).__name__}); the restart follows on its usual schedule")
        result = "failed"
    finally:
        f["since"] = None
    if result == "failed":
        if f.get("touched"):
            f["attempts"].append({"t": now, "ok": False})
        _trial(fio, log, lambda t: t.__setitem__("fast_failed", t["fast_failed"] + 1))
    return result


def _attempt(io, fio, state, now, log):
    f = fstate(state)
    fio.sleep(AGE_WAIT_S)
    facts = io.gather()
    stop = guard(facts)
    if stop is None and ba.decide(facts)[0] != "restart":
        stop = "no_race"                                 # the card came back by itself
    if stop is not None:
        log(f"{TAG} FAST not needed or not allowed after {AGE_WAIT_S:g} s ({stop})")
        return "stopped"
    t0 = fio.monotonic()
    f["touched"] = True                                  # from here on this connection is "fast"
    if f.get("conn"):
        f["conn"]["method"] = "fast"
    replies = [f"hands-free: {_request(fio, HFP_AG)}"]
    sent_media = False
    while True:
        facts = io.gather()
        elapsed = fio.monotonic() - t0                   # after the read: a slow read spends the budget
        stop = guard(facts)
        if stop is not None:
            log(f"{TAG} FAST stopped ({stop}; {'; '.join(replies)})")
            return "stopped"
        if elapsed > BUDGET_S:
            break
        if usable(facts):
            label(state, "fast", now + AGE_WAIT_S + elapsed)
            f["conn"]["recovered"] = now + AGE_WAIT_S + elapsed
            f["conn"].pop("drop_counted", None)
            f["attempts"].append({"t": now, "ok": True})
            log(f"{TAG} FAST OK usable {elapsed:.1f} s after the first request ({'; '.join(replies)})")
            _trial(fio, log, lambda t: t["fast_s"].append(round(elapsed, 1)))
            return "usable"
        if not sent_media:
            if elapsed > HFP_BUDGET_S:
                break                                    # no telephony in time: media is never sent alone or late
            if _link(facts).get("telephony") is True:
                replies.append(f"media: {_request(fio, A2DP_SOURCE)}")
                sent_media = True
        if elapsed >= BUDGET_S:
            break
        fio.sleep(POLL_S)
    log(f"{TAG} FAST FAILED not usable {fio.monotonic() - t0:.0f} s after the first request "
        f"({'; '.join(replies)}); the restart follows on its usual schedule")
    return "failed"


def _request(fio, uuid):
    try:
        return reply_word(fio.connect_profile(uuid))
    except Exception as e:
        return f"raised {type(e).__name__}"


def reply_word(word):
    """Only a plain error word reaches a log line: lower-case letters and
    hyphens. Anything else (a path, an address in any form) is "error"."""
    word = str(word)
    if word == "ok" or (re.fullmatch(r"[a-z][a-z-]{1,39}", word)
                        and not re.search(r"[0-9a-f]{12}", word.replace("-", ""))):
        return word
    return "error"


# ---------- the trial numbers (kept across boots) ----------

def trial_file(base=None):
    return (paths.state_dir() if base is None else base) / "audio-watch" / "trial.json"


def fresh_trial(now=None):
    return {"since": time.time() if now is None else now, "fast_s": [], "fast_failed": 0,
            "fast_dropped_soon": 0, "calls": {m: {"ok": 0, "no": 0} for m in METHODS}}


def _count(t, method, key, n):
    t["calls"].setdefault(method if method in METHODS else "unknown", {"ok": 0, "no": 0})[key] += n


def _trial(fio, log, change):
    """Apply one change to the trial file. Never raises; returns the totals."""
    try:
        t = fio.trial_read()
        change(t)
        t["fast_s"] = t["fast_s"][-KEEP_SECONDS:]
        fio.trial_write(t)
        return t
    except Exception as e:
        log(f"{TAG} could not update the trial numbers ({type(e).__name__})")
        return None


def numbers(t):
    """One line for a person deciding the default."""
    s = t.get("fast_s") or []
    secs = (f"{min(s):.1f}/{statistics.median(s):.1f}/{max(s):.1f}" if s else "none")
    calls = ", ".join(f"{m} {t['calls'].get(m, {}).get('ok', 0)}/{t['calls'].get(m, {}).get('no', 0)}"
                      for m in METHODS)
    return (f"fast recoveries: {len(s)} (failed: {t.get('fast_failed', 0)}); "
            f"seconds to usable min/median/max: {secs}; "
            f"calls with/without audio by how the connection was recovered: {calls}; "
            f"fast-recovered connections that ended within {DROP_SOON_S} s: {t.get('fast_dropped_soon', 0)}; "
            f"since {time.strftime('%Y-%m-%d', time.localtime(t.get('since') or 0))}")


class LiveFast:
    def __init__(self, path=None):
        self.path = path or trial_file()

    def enabled(self):
        return load_config().fast_reconnect is True

    def sleep(self, s):
        time.sleep(s)

    def monotonic(self):
        return time.monotonic()

    def trial_read(self):
        try:
            t = json.loads(self.path.read_text())
            if isinstance(t, dict) and isinstance(t.get("fast_s"), list) and isinstance(t.get("calls"), dict):
                return t
        except (OSError, ValueError):
            pass
        return fresh_trial()

    def trial_write(self, t):
        paths.ensure_private_dir(self.path.parent)
        store._atomic_write(self.path, t)

    def connect_profile(self, uuid):
        """Ask BlueZ to connect one profile of the phone. Returns "ok" or
        BlueZ's error word; raises if the phone cannot be found or the call
        does not return in time."""
        path = _device_path()
        if path is None:
            raise LookupError("the phone is not connected")
        r = subprocess.run(["busctl", "--system", "call", "org.bluez", path, "org.bluez.Device1",
                            "ConnectProfile", "s", uuid], capture_output=True, text=True,
                           timeout=ba.BUSCTL_TIMEOUT)
        if r.returncode == 0:
            return "ok"
        return reply_word((r.stderr.strip().splitlines() or ["error"])[-1].split(":")[-1].strip())


def _device_path():
    """The connected phone's BlueZ object path (it contains the address:
    never log it). None if it is not there."""
    r = subprocess.run(["busctl", "--system", "--json=short", "call", "org.bluez", "/",
                        "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"],
                       capture_output=True, text=True, timeout=ba.BUSCTL_TIMEOUT, check=True)
    name = phone_name()
    for path, ifaces in json.loads(r.stdout)["data"][0].items():
        d = ifaces.get("org.bluez.Device1")
        if (d and d.get("Name", {}).get("data") == name and d.get("Paired", {}).get("data")
                and d.get("Connected", {}).get("data")):
            return path
    return None
