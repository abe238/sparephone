"""Crash guard. Runs as the service's ExecStopPost (which systemd runs after a
crash as well as a clean stop) and once at startup: hangs up the call the
service owned, then removes the null sinks, but only once that call is
confirmed gone, so a live call never falls back to the laptop mic and speaker.

A pipe-tied child process would die with the service under systemd's default
KillMode=control-group, so the guard reads a state file instead (technique:
scrcpy's CleanUp process, Apache-2.0; rewritten).
"""
import fcntl
import json
import logging
import os
import sys
import time

from . import paths

log = logging.getLogger("sparephone")
TEL = "org.pipewire.Telephony"


class _NoPulse(Exception):
    """This platform has no PulseAudio modules to clean up."""


def _agent_address():
    """the phone's Bluetooth address from BlueZ; raises if it cannot be picked."""
    import dbus
    from .backend_dbus import pick_device
    system = dbus.SystemBus(private=True)
    try:
        om = dbus.Interface(system.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        return pick_device([i["org.bluez.Device1"] for i in om.GetManagedObjects(timeout=3).values()
                            if "org.bluez.Device1" in i])
    finally:
        system.close()


def _calls(bus, address):
    """The calls on the phone's gateway, matched by address on every read
    (review 2026-11-28, linux-audio G: the first gateway listed can be another
    phone's). Raises when that gateway is not there, so the caller keeps the
    sinks and ends nothing."""
    import dbus
    from .backend_dbus import gateway_for
    ag = gateway_for(bus, address)
    vcm = dbus.Interface(bus.get_object(TEL, ag), "org.ofono.VoiceCallManager")
    return vcm, {str(p): (str(props.get("State", "")), str(props.get("LineIdentification", "") or ""))
                 for p, props in vcm.GetCalls(timeout=3).items()}


FRESH = 60          # seconds: the service rewrites the state file every poll while it owns a call
PENDING_TTL = 15


def valid_state(state):
    """The state file's shape; anything else is treated as no state (never raises)."""
    if not isinstance(state, dict):
        return {}
    try:
        float(state.get("t", 0) or 0)
    except (TypeError, ValueError):
        return {}
    return state


def decide(state, calls, age):
    """Which call (path) the guard may end, or (None, reason). Pure: no D-Bus.
    calls: {path: (state, number)}. Same rule as the service: a call is ours only
    if its number matches the recorded one (and the direction fits); an unknown
    or mismatching number means leave it; never an emergency or short number."""
    from .policy import is_emergency, same_number
    owned, pending = state.get("owned_path"), state.get("pending_dial")
    number, direction = state.get("number") or "", state.get("direction") or ""
    if not owned and not pending:
        return None, "nothing owned"
    if age > FRESH:
        return None, f"state is {int(age)} s old; not hanging up a possibly reused call path"
    if age < -5:
        # 1e: stamped in the future (the clock stepped back): the 60 s freshness
        # rule cannot be trusted, so treat it as stale.
        return None, "state is stamped in the future; not hanging up a possibly reused call path"
    if owned:
        if owned not in calls:
            return None, "owned call already gone"
        st, num = calls[owned]
        if is_emergency(num):
            return None, "call has an emergency or short number; never hung up"
        if state.get("release_on_active") is True:
            # Rule two, for a state file written before the release-at-timeout change
            # (left by a run that died across the deploy): our Answer had timed out,
            # so the call may be ringing for the handset or answered by a person.
            # The service no longer writes this key: it releases such a call at the
            # timeout, so its state file never names it.
            return None, "the service's Answer timed out on this call; leaving it"
        if num and (not number or not same_number(num, number)):
            return None, "the call at that path is not the recorded call; leaving it"
        if not num and number:
            return None, "the call at that path has no number to match; leaving it"
        if direction == "outgoing" and st in ("incoming", "waiting"):
            return None, "direction does not match; leaving it"
        if direction == "incoming" and st in ("dialing", "alerting"):
            return None, "direction does not match; leaving it"
        return owned, "owned call"
    # pending dial: only the single outgoing call with the number we dialed
    outgoing = [p for p, (st, num) in calls.items() if st in ("dialing", "alerting", "active")]
    if len(calls) == 1 and len(outgoing) == 1:
        num = calls[outgoing[0]][1]
        if num and number and same_number(num, number) and not is_emergency(num):
            return outgoing[0], "pending dial's call"
        return None, "the outgoing call is not the number we dialed (or has none); leaving it"
    return None, "pending dial: no single outgoing call"


def _end_calls(state):
    """Returns (actions, safe_to_unload)."""
    state = valid_state(state)
    age = time.time() - float(state.get("t", 0) or 0)
    if not state.get("owned_path") and not state.get("pending_dial"):
        return [], True
    if not sys.platform.startswith("linux"):
        # No D-Bus reader here (the Mac backend reads calls over Bluetooth, in the service): a call found
        # at startup is never touched, and cleanup() clears the stale state file.
        return (["a previous run owned a call; on this platform a call found at startup is never touched"], True)
    try:
        return _end_calls_live(state, age)
    except Exception as e:
        return [f"guard error ({type(e).__name__}); keeping sinks"], False


def _end_calls_live(state, age):
    import dbus
    bus = dbus.SessionBus(private=True)    # never the daemon's shared connection
    actions = []
    try:
        try:
            address = _agent_address()             # once per run
            vcm, calls = _calls(bus, address)
        except Exception as e:
            return [f"cannot read calls ({type(e).__name__}); keeping sinks"], False
        target, why = decide(state, calls, age)
        if target is None and state.get("pending_dial") and not state.get("owned_path"):
            deadline = time.monotonic() + max(0.0, PENDING_TTL - age)   # bounded wait for the Dial
            while target is None and time.monotonic() < deadline:
                time.sleep(0.5)
                _, calls = _calls(bus, address)
                target, why = decide(state, calls, age)
        if target is None:
            return actions + [why], True
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _, fresh = _calls(bus, address)                 # never on stale data
            if target not in fresh:
                return actions + ["call confirmed gone"], True
            t2, why2 = decide(state, fresh, age)
            if t2 != target:
                return actions + [why2], True
            try:
                dbus.Interface(bus.get_object(TEL, target, introspect=False),
                               "org.ofono.VoiceCall").Hangup(timeout=3)
                actions.append("asked to hang up the owned call")
            except dbus.DBusException:
                # The Hangup may have blocked up to 3 s: read AGAIN before HangupAll,
                # and send it only if that read still shows exactly our call (1e).
                vcm, again = _calls(bus, address)
                t3, _ = decide(state, again, age)
                if t3 == target and list(again) == [target]:
                    vcm.HangupAll(timeout=3)
                    actions.append("HangupAll (the owned call was the only call)")
            time.sleep(1.0)
        return actions + ["call NOT confirmed gone; keeping state"], False
    finally:
        bus.close()


def _clear_uplink_mute(state_file, address_fn=None):
    """After the call step, whatever it found: end any mute of ours on the phone's
    uplink. Removes no links (a link into the uplink may
    belong to a call that is not ours). The record is deleted only when the mute
    is provably gone; nothing else here touches it. Never raises."""
    try:
        from . import links, uplink
        record = uplink.record_path(state_file)
        if not record.exists():
            return []
        try:
            address = (address_fn or _agent_address)()
        except Exception:
            address = None

        def probe(serial):
            try:
                return links.probe_uplink(links.dump(), serial, address)
            except Exception:
                return "unknown"

        def set_mute(serial, on):
            return links.set_uplink_mute(serial, on, phone_address=address)
        return uplink.guard_clear(record, probe, set_mute, sweep=lambda: links.unmute_all_uplinks(address))
    except Exception as e:
        return [f"uplink mute cleanup failed: {type(e).__name__}"]


def cleanup(state_file=None):
    state_file = state_file or paths.call_state_file()
    try:
        with open(state_file) as f:
            state = valid_state(json.load(f))
    except (FileNotFoundError, ValueError, OSError):
        state = {}
    actions, safe = _end_calls(state)
    if sys.platform.startswith("linux"):
        # Before the safe gate, whatever the call step found: never leave a mute on a node that may
        # carry a call we do not own. Foreign links go first; unmuting never silences anyone.
        actions += _clear_uplink_mute(state_file)
    if not safe:
        return actions                     # leave state and sinks for the next run
    try:
        if not sys.platform.startswith("linux"):
            raise _NoPulse                   # pactl and backend_dbus are Linux-only
        from .backend_dbus import _pactl, unload_leftover_modules
        if state.get("prev_source"):
            try:
                _pactl("set-default-source", state["prev_source"])
                actions.append("restored the default source")
            except Exception:
                pass
        for m in state.get("modules", []):
            try:
                _pactl("unload-module", str(m))
                actions.append(f"unloaded module {m}")
            except Exception:
                pass
        for m in unload_leftover_modules():
            actions.append(f"unloaded leftover module {m}")
    except _NoPulse:
        pass
    except Exception as e:
        actions.append(f"module cleanup failed: {type(e).__name__}")
    # A send or body fetch interrupted by a crash can leave a message file behind.
    for p in paths.runtime_dir().glob("*.bmsg"):
        p.unlink(missing_ok=True)
        actions.append("removed a leftover message file")
    for p in (state_file, paths.audio_rx_socket(), paths.audio_tx_socket()):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    return actions


def main():
    logging.basicConfig(level=logging.INFO, format="sparephone-guard: %(message)s")
    # If a live daemon holds ANY of the lock paths (this name's, or the one a pre-rename daemon holds), its state is
    # not ours to touch: cleanup() would unload the call sinks under a live call.
    if paths.held_locks(exclude=paths.lock_file()):
        log.info("sparephoned is running; nothing to do")
        return 0
    try:
        fd = os.open(paths.lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("sparephoned is running; nothing to do")
        return 0
    except FileNotFoundError:
        pass
    actions = cleanup()
    for a in actions:
        log.info(a)
    # Always one line, even with nothing to clean: it is the only proof in the journal that ExecStopPost ran.
    log.info("guard ran: %d actions", len(actions))
    return 0


if __name__ == "__main__":
    main()
