"""WORKAROUND, not a fix: bring the phone's audio card back when WirePlumber
loses it, run every 15 s by sparephone-audio-watch.timer.

Seen 2026-11-27 (WirePlumber 0.5.18): whenever the phone disconnects and
reconnects (a cold boot, Bluetooth toggled, out of range), WirePlumber's
create-device.lua re-creates the phone's card while it is disconnected ("Not
activating device") and never looks at it again, so telephony may return
but no card: no calls. A hands-free connect from the laptop did not help
(0 of 3); restarting wireplumber alone fixed it (2 of 2) with pipewire, the
call sinks and other apps' streams left running. See docs/SERVICE.md.

One run = one step of a small state machine kept in the state dir
(watch.json, reset on a new boot):
- healthy, or any decline: quiet; one journal line only when the state
  changes;
- the phone connected without a card is acted on only when seen on two runs
  at least CONFIRM_S apart, then read again immediately before acting;
- the action is `restart wireplumber`; if that ends without a card, the full
  restart (pipewire, pipewire-pulse, wireplumber) follows once the no-card
  state is confirmed again, no sooner than FALLBACK_AFTER_S;
- gaps: GAP_AFTER_OK_S after an action that brought the card back,
  GAP_AFTER_INCIDENT_S after a full restart whatever its result; after
  CAP_FAILS actions in an hour that
  all end without a card it stops acting (CAPPED) until a card is seen or
  the next boot, and says so once;
- every guard and decline code of boot_audio.decide applies (no call, ring
  or unclaimed call; readable status; phone connected; a card field; an
  empty call list with telephony up).
The service reads watch.json for status.audio_watch. No address or number
is ever printed or stored.
"""
import json
import sys
import time

from . import boot_audio as ba
from . import fast_reconnect as fr
from . import paths
from . import store

TAG = "sparephone-audio-watch:"
CONFIRM_S = 25          # the no-card state must persist this long: with the timer every 15 s the
                        # action comes on the third run, about 30 s after WAITING (never on one run)
GAP_AFTER_OK_S = 120    # after an action that brought the card back
FALLBACK_AFTER_S = 60   # after a failed wireplumber-only restart: the full restart, this soon at the earliest
GAP_AFTER_INCIDENT_S = 600   # after the full restart (the end of an incident), whatever its result
CAP_WINDOW_S = 3600
CAP_FAILS = 3           # this many failed actions within the window: stop acting
RECHECK_WAIT = 15.0     # at most this long after the restart for the card; the result is taken as soon as it is there
POLL_S = 1.0
WP_ONLY = ["wireplumber"]
FULL = ["pipewire", "pipewire-pulse", "wireplumber"]
# two gathers, the log save, one restart, the wait, the final status
WORST_CASE_S = int(2 * (ba.STATUS_TIMEOUT + 2 * ba.BUSCTL_TIMEOUT) + ba.SAVE_TIMEOUT
                   + ba.RESTART_TIMEOUT + RECHECK_WAIT + ba.STATUS_TIMEOUT)
# a run does either the fast path or a restart, never both: the longer one counts
WORST_CASE_S = max(WORST_CASE_S, (ba.STATUS_TIMEOUT + 2 * ba.BUSCTL_TIMEOUT) + fr.WORST_CASE_S)
# the state file is written at the end of a run: an acting run plus one interval
# must not read as "not running"
STALE_S = WORST_CASE_S + 60
BLIND_S = 120           # declining for "cannot read" this long is a problem in status
# gateways_unread: the hands-free call list could not be read, so the watch will not
# restart (another phone's call could be up). Declining for long must show in status.
BLIND_CODES = ("no_card_field", "status_unreadable", "gateways_unread")


def fresh_state(boot_id):
    return {"boot_id": boot_id, "first_seen": None, "actions": [], "capped": False,
            "last_code": None, "code_since": None, "updated": None, "acting_since": None,
            "acting_services": None}


def _code(why):
    return why.split(":", 1)[0]


def step(io, state, now, recheck_wait=RECHECK_WAIT, poll=POLL_S, fast=None):
    """One run. io: gather(), restart(services), save_logs(), status_after(),
    log(line), checkpoint(state) (writes the state file now). Mutates and
    returns state. Never raises for an io failure.

    fast: the fast path's own io (fast_reconnect.LiveFast), or None. With
    None, or with the setting off, every restart decision below is the same
    as before the fast path existed (tested)."""
    def note(code, line):
        if state.get("last_code") != code:               # quiet unless the state changed
            io.log(f"{TAG} {line}")
            state["code_since"] = now
        state["last_code"] = code

    if state.get("acting_since"):
        # Runs never overlap, so this run's predecessor died during its action
        # (a timeout or a kill). Count that action as failed, so the gaps, the
        # fallback order and the cap apply, and clear the "restarting" status.
        services = state.get("acting_services") or WP_ONLY
        io.log(f"{TAG} previous run ended during a restart ({' '.join(services)}); counted as failed")
        acts = _recent(state, now)
        acts.append({"t": state["acting_since"], "ok": False, "services": list(services)})
        state["actions"] = acts
        state["acting_since"] = state["acting_services"] = None
        state["first_seen"] = None
        _maybe_cap(io, state, acts)

    facts = io.gather()
    _fast(io, fast, fr.track, state, facts, now, io.log)     # the call counters and the connection label
    action, why = ba.decide(facts)
    if action != "restart":
        if _code(why) == "no_race":
            if state.get("capped"):
                state["capped"] = False
                io.log(f"{TAG} card seen again; cap cleared")
            acts = state.get("actions") or []
            if acts and not acts[-1].get("closed"):
                acts[-1]["closed"] = True                # the card is back: that incident is over
        state["first_seen"] = None
        note(_code(why), f"OK {why}" if _code(why) == "no_race" else f"DECLINED {why}")
        return state
    if state.get("first_seen") is None:
        state["first_seen"] = now
        note("waiting", f"WAITING {why}; acting if still so in {CONFIRM_S} s {_others(facts)}")
        # The cheap path, on this first sighting only. first_seen stays set
        # unless it worked, so a failure leaves the restart on its schedule,
        # and nothing here enters `actions` (gaps, fallback order, cap).
        if _fast(io, fast, fr.allowed, state, facts, now, io.log) is True:
            if _fast(io, fast, lambda f, *a: fr.attempt(io, f, *a), state, now, io.log) == "usable":
                state["first_seen"] = None
                state["last_code"], state["code_since"] = "fast_ok", now
        return state
    if now - state["first_seen"] < CONFIRM_S:
        return state
    if state.get("capped"):
        note("capped", f"CAPPED {CAP_FAILS} actions in an hour did not bring the card back; "
                       "not acting until a card is seen or the next boot")
        return state
    recent = _recent(state, now)
    last = recent[-1] if recent else None
    if last is None:
        services, gap = WP_ONLY, 0
    elif last.get("services") == FULL:
        services, gap = WP_ONLY, GAP_AFTER_INCIDENT_S    # an incident ended with the full restart
    elif last["ok"] or last.get("closed"):
        services, gap = WP_ONLY, GAP_AFTER_OK_S          # a closed incident starts over with wireplumber
    else:
        services, gap = FULL, FALLBACK_AFTER_S           # the fallback for a failed wireplumber restart
    if last is not None and now - last["t"] < gap:
        note("rate_limited", f"RATE_LIMITED last action {int(now - last['t'])} s ago (next after {gap} s)")
        return state
    facts = io.gather()                                  # fresh, immediately before acting
    action, why2 = ba.decide(facts)
    if action != "restart":
        state["first_seen"] = None
        note(_code(why2), f"DECLINED {why2}")
        return state
    io.log(f"{TAG} FIRED {why2} for {int(now - state['first_seen'])} s; restarting {' '.join(services)} "
           f"{_others(facts)}")
    state["acting_since"] = now
    state["acting_services"] = list(services)
    _checkpoint(io, state)                               # status says "restarting" while it runs
    try:
        io.restart(services)
    except Exception as e:
        io.log(f"{TAG} RESTART FAILED ({type(e).__name__})")
    deadline = time.monotonic() + recheck_wait
    while True:                                          # the result as soon as the card is back
        try:
            after = io.status_after() or {}
        except Exception:
            after = {}
        link = after.get("link") or {}
        ok = link.get("card") is True
        if ok or time.monotonic() >= deadline:
            break
        time.sleep(poll)
    io.log(f"{TAG} RESULT card={ok} telephony={bool(link.get('telephony'))}")
    if ok:                                               # this connection's profiles came up by a restart
        _fast(io, fast, lambda f, *a: fr.label(*a), state, "restart", now)
    recent.append({"t": now, "ok": ok, "services": services})
    state["actions"] = recent
    state["first_seen"] = None
    state["acting_since"] = state["acting_services"] = None
    state["last_code"] = "acted"
    state["code_since"] = now
    _maybe_cap(io, state, recent)
    _checkpoint(io, state)                               # status clears at once, not at the end of the run
    # The evidence, last: saving it before the restart delayed every repair by
    # about 12 s (measured 2026-11-28). The journal keeps the lines from before
    # the restart, and this runs whether or not the restart worked.
    try:
        io.save_logs()
    except Exception as e:
        io.log(f"{TAG} could not save the log ({type(e).__name__})")
    return state


def _fast(io, fast, fn, *args):
    """Run one piece of the fast path. Whatever it does, it must never stop
    the restart: with fast None nothing runs, and an error is one log line."""
    if fast is None:
        return None
    try:
        return fn(fast, *args)
    except Exception as e:
        try:
            io.log(f"{TAG} fast path error ignored ({type(e).__name__})")
        except Exception:
            pass
        return None


def _others(facts):
    """'(other bluetooth cards: N)': the live proof that the phone's card is
    matched by its address when other Bluetooth audio is connected."""
    n = ((facts.get("status") or {}).get("link") or {}).get("other_bt_cards")
    return f"(other bluetooth cards: {n if isinstance(n, int) else 'unknown'})"


def _recent(state, now):
    return [a for a in state.get("actions", []) if now - a["t"] < CAP_WINDOW_S]


def _maybe_cap(io, state, recent):
    fails = [a for a in recent if not a["ok"]]
    if not state.get("capped") and len(fails) >= CAP_FAILS and not any(a["ok"] for a in recent):
        state["capped"] = True
        io.log(f"{TAG} CAP REACHED {len(fails)} actions in an hour did not bring the card back; "
               "stopping until a card is seen or the next boot")


def _checkpoint(io, state):
    try:
        io.checkpoint(state)
    except Exception as e:
        io.log(f"{TAG} could not write the state file ({type(e).__name__})")


def state_file(base=None):
    """The one definition of where the state lives; the service passes its own
    state dir, the timer uses the default."""
    return (paths.state_dir() if base is None else base) / "audio-watch" / "watch.json"


def load(path, boot_id):
    try:
        st = json.loads(path.read_text())
        if isinstance(st, dict) and st.get("boot_id") == boot_id:
            return st
    except (OSError, ValueError):
        pass
    return fresh_state(boot_id)


def save(path, state, now):
    paths.ensure_private_dir(path.parent)
    state["updated"] = now
    store._atomic_write(path, state)


def summary(path=None, now=None):
    """For the service's status: what a person or a monitor needs, from
    watch.json. Never raises."""
    path = path or state_file()
    now = time.time() if now is None else now
    try:
        st = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"installed": False, "problem": None}
    problem = None
    upd = st.get("updated") or 0
    if now - upd > STALE_S:
        problem = f"the audio watch has not run for {int(now - upd)} s"
    elif st.get("acting_since"):
        svc = " ".join(st.get("acting_services") or WP_ONLY)
        problem = f"the audio watch is restarting {svc} to bring the phone's card back"
    elif st.get("capped"):
        problem = "the audio watch stopped acting: restarts did not bring the phone's card back"
    elif (st.get("last_code") in BLIND_CODES and st.get("code_since") is not None
          and now - st["code_since"] > BLIND_S):
        problem = (f"the audio watch cannot tell whether the phone has its card "
                   f"({st['last_code']} for {int(now - st['code_since'])} s)")
    elif st.get("first_seen") and now - st["first_seen"] > CONFIRM_S:
        problem = f"the phone is connected without an audio card for {int(now - st['first_seen'])} s"
    last = (st.get("actions") or [None])[-1]
    fast = st.get("fast") if isinstance(st.get("fast"), dict) else {}
    if fast.get("problem"):                              # a call got no call streams: shown WITH any other problem
        problem = f"{problem}; {fr.NO_AUDIO_PROBLEM}" if problem else fr.NO_AUDIO_PROBLEM
    try:                                                 # the trial so far, so a regression shows in status
        numbers = fr.numbers(fr.LiveFast(path.parent / "trial.json").trial_read())
    except Exception:
        numbers = None
    return {"installed": True, "problem": problem, "capped": bool(st.get("capped")),
            "fast_path_off": bool(fast.get("off")),
            "fast_numbers": numbers,
            "connection_recovered_by": (fast.get("conn") or {}).get("method"),
            "card_missing_since": st.get("first_seen"),
            "last_action": {"t": last["t"], "ok": last["ok"]} if last else None}


class LiveIO(ba.LiveIO):
    def __init__(self, path=None):
        self.path = path or state_file()

    def checkpoint(self, state):
        save(self.path, state, time.time())

    def restart(self, services):
        import subprocess
        subprocess.run(["systemctl", "--user", "restart", *services], check=True,
                       timeout=ba.RESTART_TIMEOUT)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--numbers"]:                            # read-only: the fast path's trial so far
        print(fr.numbers(fr.LiveFast().trial_read()))
        return 0
    path = state_file()
    now = time.time()
    st = load(path, ba._boot_id())
    try:
        step(LiveIO(path), st, now, fast=fr.LiveFast())
    finally:
        save(path, st, time.time())
    return 0


if __name__ == "__main__":
    sys.exit(main())
