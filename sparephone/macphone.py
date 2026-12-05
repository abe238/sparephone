"""The logic behind bin/mac-phone, the operator's kit for the one supervised Mac session.

    python -B -m sparephone.macphone check | replug-needed | lock-free | status | gates G1=pass G2=pass | stop
    python -B -m sparephone.macphone validate-number      (the number comes on stdin, never as an argument)

Run with the probe's interpreter (bin/mac-phone does). Nothing here opens a USB or Bluetooth device and nothing
imports one: `check` runs the same static preflight the service runs and nothing past it. Every line printed is
fixed text or a number masked by the probe's own masker; no phone number, Bluetooth address or passphrase is ever
printed.

Exit codes: 0 fine, 1 a requirement failed or the action was refused, 2 bad usage, 3 the service is not running
(status only), 10 `replug-needed`: the adapter must be unplugged and replugged before the next start.
"""
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import _legacy_hook, client, envcompat, paths, policy
from .macbt import runtime

REPLUG_EXIT = 10
DAEMON_MODULE = "sparephone.daemon"
OLD_DAEMON_MODULE = _legacy_hook.get("OLD_DAEMON_MODULE", None)       # a daemon started under the earlier name (legacy only)
OLD_DAEMON_EXECUTABLES = _legacy_hook.get("OLD_DAEMON_EXECUTABLES", ())
STOP_WAIT_SECONDS = 45.0      # the daemon's own shutdown deadline is 30 s (spec 1.4, 8.2); this is longer
CHECKPOINT_LINES = 5


def say(text=""):
    print(text, flush=True)


def masked(text):
    return runtime.mask(str(text))


def state_dir():
    """Where the probe left its state and the service keeps its own files: exactly the directory the backend
    resolves (probe.util.ensure_state_dir with no argument), but never created and never modified here."""
    return Path(os.path.expanduser(str(paths.bumble_state_dir()))).resolve()


# ----- check -----


def _line(ok, text):
    say(f"{'PASS' if ok else 'FAIL'}  {text}")
    return ok


def _guard(label, fn, ok_text):
    """Run one requirement. A refusal prints its fixed text; anything unexpected prints only the exception type."""
    try:
        fn()
    except runtime.RuntimeSetupError as error:
        return _line(False, f"{label}: {masked(error)}")
    except Exception as error:
        if type(error).__name__ == "ProbeError":
            return _line(False, f"{label}: {masked(error)}")
        return _line(False, f"{label}: could not be checked ({type(error).__name__})")
    return _line(True, ok_text)


def latch_demand(state):
    """(replug_needed, words). The adapter latch of spec 8.3: only a clean close (or no latch at all) lets the
    next start go without a replug."""
    previous = runtime.Latch(Path(state) / runtime.LATCH_FILE).read()
    if previous is None:
        return False, "no earlier service run is recorded; no replug is needed"
    if previous[0] == "closed_clean":
        return False, "the last service run ended cleanly; no replug is needed"
    why = previous[1] or f"the last run ended in state {previous[0]}"
    return True, f"the adapter MUST be unplugged and replugged before the next start ({masked(why)})"


def refuse_bad_state_path(state, probe_dir):
    """The two path refusals of probe.util.ensure_state_dir (inside a git checkout, inside the probe directory),
    without its mkdir/chmod: check must not create or change anything. Keep in step with that function."""
    state = Path(state)
    for parent in [state, *state.parents]:
        if (parent / ".git").exists():
            raise runtime.RuntimeSetupError("the state folder is inside a git checkout; the service refuses it")
    if state == probe_dir or probe_dir in state.parents:
        raise runtime.RuntimeSetupError("the state folder is inside the probe folder; the service refuses it")


def adapter_present(preflight):
    """Presence only, read-only ioreg; ADAPTER_ABSENT is terminal at start. Deliberately not the ownership rule
    the service applies before its open (lifecycle.adapter_present): `check` runs while the service holds it."""
    devices = preflight.parse_ioreg_usb(preflight.run_ioreg())
    return any((d["vid"], d["pid"]) == (preflight.VID, preflight.PID) for d in devices)


def adapter_locations(preflight):
    """The ioreg location ids (None when ioreg gave none) of the adapters present; read-only like adapter_present."""
    devices = preflight.parse_ioreg_usb(preflight.run_ioreg())
    return [d.get("location") for d in devices if (d["vid"], d["pid"]) == (preflight.VID, preflight.PID)]


def adapter_port_state(preflight, moniker, locations=None):
    """'match', 'mismatch' or 'unknown': does the adapter sit at the bus-port the recorded moniker names?
    Only the usb:<bus>-<port> form can say; an index moniker (usb:0) or a location ioreg lacks gives 'unknown'.
    An absent adapter also gives 'unknown' (the adapter line reports that one). `locations` is an already-read
    adapter_locations result (so one check looks ioreg up once for it); None reads it here."""
    named = re.match(r"usb:(\d+-\d+(?:\.\d+)*)(?![\d.-])", moniker) if isinstance(moniker, str) else None
    if not named:
        return "unknown"
    paths = set()
    for location in (adapter_locations(preflight) if locations is None else locations):
        if not isinstance(location, int):
            return "unknown"
        try:
            paths.add(preflight.location_to_usb_path(location))
        except Exception:
            return "unknown"
    if not paths:
        return "unknown"
    return "match" if named.group(1) in paths else "mismatch"


def config_path_problem(env=None):
    """None, or plain words, when the shell kit and the service would read different config files: SPAREPHONE_CONFIG
    (or its earlier spelling, where legacy support exists) set but empty (the shell treats it as unset, the service as the current folder), or
    HOME unset or empty with neither (the shell reads /.config, the service the account's home). bin/mac-phone setup
    applies the same rule in shell."""
    env = os.environ if env is None else env
    value = envcompat.get("CONFIG", env, presence=True)
    if value is not None:
        if not value:
            return "SPAREPHONE_CONFIG is set but empty; unset it or give it a full path"
        return None
    if not env.get("HOME"):
        return "HOME is not set; open a normal Terminal window or set SPAREPHONE_CONFIG to a full path"
    return None


def cmd_check():
    problem = config_path_problem()
    if problem:
        _line(False, f"service config path: {problem}")
        say()
        say("RESULT: NOT READY. Fix every FAIL line above, then run check again.")
        return 1
    state = state_dir()
    say(f"Checking the Mac phone setup (no USB is opened). State folder: {state}")
    ok = True

    def step(label, fn, ok_text):
        nonlocal ok
        ok = _guard(label, fn, ok_text) and ok

    def not_root():
        if os.geteuid() == 0:
            raise runtime.RuntimeSetupError("this is running as root; run it as your normal user")

    def no_arm_in_shell():
        if envcompat.is_set("BUMBLE_ARM"):
            raise runtime.RuntimeSetupError("the arming variable is set in this shell; open a fresh terminal")

    def no_snooper():
        if not runtime.no_snooper():
            raise runtime.RuntimeSetupError("BUMBLE_SNOOPER is set; unset it (it would write call audio to disk)")

    step("not root", not_root, "not running as root")
    step("arming variable", no_arm_in_shell, "the arming variable is not set in this shell")
    step("snooper", no_snooper, "BUMBLE_SNOOPER is not set")
    step("interpreter", runtime.require_probe_interpreter, "running with the probe's own Python (mac/bumble-probe/.venv)")
    step("vendored Bumble", runtime.ensure_vendor, "the vendored Bumble matches its manifest")

    util = None
    try:
        runtime.add_probe_path()
        from probe import preflight, stages, util
    except Exception as error:
        ok = _line(False, f"probe code: could not be loaded ({type(error).__name__})") and ok
        util = preflight = stages = None

    if util is not None:
        step("state folder", lambda: refuse_bad_state_path(state, Path(util.PROBE_DIR).resolve()),
             "the state folder is in an allowed place")

        def adapter():
            if not adapter_present(preflight):
                raise runtime.RuntimeSetupError("the USB adapter is not plugged in; plug it in (the service ends at once without it)")

        step("adapter", adapter, "the USB adapter is plugged in (looked up read-only, nothing opened)")

        def markers():
            try:
                util.require_previous(state, "call")
            except util.ProbeError:
                raise runtime.RuntimeSetupError(
                    "the probe's earlier stages have not all passed on this macOS build; rerun the probe")

        step("probe stages", markers, "every earlier probe stage passed on this macOS build")

        def firmware():
            try:
                cfg = util.load_config(state)
            except util.ProbeError:
                raise runtime.RuntimeSetupError("config.json is not valid")
            good, _lines = preflight.check_firmware(cfg)
            if not good:
                raise runtime.RuntimeSetupError("the firmware files or their expected hashes are not in order")

        step("firmware", firmware, "the firmware files match their expected hashes")

        def moniker():
            try:
                moniker = stages.moniker_for(state, "call", None)
            except util.ProbeError:
                raise runtime.RuntimeSetupError("no usable USB moniker; run the probe preflight")
            locations = adapter_locations(preflight)
            port = adapter_port_state(preflight, moniker, locations)
            if port == "mismatch":
                raise runtime.RuntimeSetupError(
                    "the adapter is in a different USB port than the one used at setup; move it to the other port")
            if port == "unknown" and locations:
                say("info    could not tell which USB port the adapter is in; the start fails if it is not the one used at setup")

        step("USB moniker", moniker, "the USB adapter name from the probe preflight is usable")

        def keys():
            path = state / "keys.json"
            if not path.is_file():
                raise runtime.RuntimeSetupError("there is no key store; pair with the probe's pair stage first")
            if util.file_mode(path) != 0o600:
                raise runtime.RuntimeSetupError("keys.json is not mode 0600")
            if runtime.count_bonds(path) != 1:
                raise runtime.RuntimeSetupError("the key store must hold exactly one bonded phone")

        step("pairing", keys, "exactly one phone is paired and the key file is private (0600)")

    cfg = policy.load_config()
    problems = []
    if not cfg.loaded:
        problems.append(cfg.problem or "the config did not load")
    else:
        if not cfg.owner:
            problems.append("no owner number is set")
        if "owner" not in cfg.allowlist:
            problems.append("the owner is not on the allowlist")
        if cfg.inbound_answer != "allowlist":
            problems.append(f"inbound_answer is {cfg.inbound_answer!r}; this session needs 'allowlist'")
    if problems:
        ok = _line(False, "service config: " + "; ".join(problems)
                   + f" (config file: {paths.config_file()}. To fix it: move that file aside, then run bin/mac-phone setup)") and ok
    else:
        # auto_answer: the Mac route speaks the greeting and takes voicemail since dc7285c (backend_bumble.play_greeting)
        ok = _line(True, "service config: owner allowlisted, inbound answering for the allowlist only, auto-answer "
                   + ("on (greeting" + (" and voicemail)" if cfg.voicemail else ")") if cfg.auto_answer else "off")) and ok

    if ok:
        # The service's own aggregate, so this kit can never pass what the service would refuse.
        runtime.setup_masking()
        step("service preflight", lambda: runtime.static_preflight(state), "the service's own preflight passes")

    demanded, words = latch_demand(state)
    say(("REPLUG  " if demanded else "info    ") + words)
    say("info    not checked here: the libusb library and the USB guards (the service does both at start)")
    say()
    say("RESULT: all requirements pass" if ok else "RESULT: NOT READY. Fix every FAIL line above, then run check again.")
    return 0 if ok else 1


def cmd_validate_number():
    """Reads one number on stdin and applies the service's own dial rule (the one load_config applies to `owner`),
    so setup cannot write a file that check then rejects. Prints fixed words only, never the number."""
    number = sys.stdin.readline().strip()
    try:
        policy.validate_dial(number)
    except policy.PolicyError as error:
        say(f"the service would refuse that number ({error.rule}); nothing was written")
        return 1
    return 0


def cmd_replug_needed():
    demanded, words = latch_demand(state_dir())
    say(words)
    return REPLUG_EXIT if demanded else 0


# ----- the daemon's lock -----


def _lock_state():
    """('free', None) | ('held', pid_text) | ('none', None). Takes no lock it keeps and writes nothing. Looks at every
    lock path a daemon could hold (paths.lock_paths: this name's and, with legacy support, the earlier one); any held one wins."""
    states = [paths.probe_lock(p) for p in paths.lock_paths()]
    for state, pid in states:
        if state == "held":
            return "held", pid
    if any(state == "free" for state, _ in states):
        return "free", None
    return "none", None


def cmd_lock_free():
    state, _pid = _lock_state()
    if state == "held":
        say("another sparephoned holds the lock; run: bin/mac-phone stop")
        return 1
    say("no other daemon holds the lock")
    return 0


# ----- stop -----


def _ps(pid, field):
    try:
        done = subprocess.run(["ps", "-p", str(pid), "-o", f"{field}="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else ""


def is_this_daemon(command):
    """True for `... -m sparephone.daemon` or a script named sparephoned: the two ways the service starts. With legacy
    support, a daemon started under the earlier name (its module or its script name) is still ours to stop."""
    tokens = (command or "").split()
    if any(a == "-m" and b in (DAEMON_MODULE, OLD_DAEMON_MODULE) for a, b in zip(tokens, tokens[1:])):
        return True
    return any(os.path.basename(t) in ("sparephoned",) + tuple(OLD_DAEMON_EXECUTABLES) for t in tokens[:4])


def _alive(pid):
    stat = _ps(pid, "stat")
    return bool(stat) and not stat.startswith("Z")


def cmd_stop(wait=STOP_WAIT_SECONDS):
    state, pid_text = _lock_state()
    if state != "held":
        say("no daemon holds the service lock; there is nothing to stop")
        return 0
    if not re.fullmatch(r"[0-9]{2,10}", pid_text or "") or int(pid_text) == os.getpid():
        say("REFUSED: the lock file does not name a usable process; nothing was signaled")
        return 1
    pid = int(pid_text)
    if not is_this_daemon(_ps(pid, "command")):
        say("REFUSED: the process holding the lock is not sparephoned; nothing was signaled")
        return 1
    say(f"Sending SIGTERM to the service (process {pid}); it stops the phone link cleanly, up to 30 seconds.")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        say("REFUSED: that process belongs to another user; nothing was signaled")
        return 1
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.25)
    if _alive(pid):
        say(f"STILL RUNNING after {wait:g} seconds. Do not force it. Wait one more minute and run stop again;")
        say("if it is still there, unplug the adapter and follow the 'Mac froze' card in the session runbook.")
        return 1
    demanded, words = latch_demand(state_dir())
    say("The service has stopped.")
    say(("REPLUG  " if demanded else "info    ") + words)
    return 0


# ----- status -----


def _yn(value):
    return "yes" if value is True else "no" if value is False else "unknown"


def _say_audio(audio):
    """The call-audio counters, one `audio.<name>: <value>` line each (counts, times and fixed words only: the
    session runbook reads out_source, pacer, qos, retirements and the packet counters from here)."""
    if not isinstance(audio, dict):
        return
    for key in sorted(audio):
        value = audio[key]
        if isinstance(value, dict):
            value = ", ".join(f"{k}={value[k]}" for k in sorted(value, key=str)) or "none"
        say(f"audio.{key}: {masked(value)}")


def cmd_status():
    state = state_dir()
    rc = 0
    try:
        reply = client.request("status", timeout=15)
    except client.ServiceDown as error:
        say(f"service: NOT RUNNING ({masked(error)})")
        reply, rc = None, 3
    if reply is not None:
        link = reply.get("link") or {}
        say("service: running")
        say(f"link state: {masked(link.get('state'))}")
        say(f"attended_only: {_yn(link.get('attended_only'))}")
        say(f"hidden_hold_s: {masked(link.get('hidden_hold_s'))}")
        say(f"inband: {_yn(link.get('inband'))}")
        say(f"orphaned_call: {_yn(link.get('orphaned_call'))}")
        stopped = link.get("stopped_for_good")
        extra = f" ({masked(link.get('stop_reason'))})" if stopped and link.get("stop_reason") else ""
        say(f"stopped_for_good: {_yn(stopped)}{extra}")
        _say_audio(link.get("audio"))
    demanded, words = latch_demand(state)
    say(("adapter: REPLUG. " if demanded else "adapter: ") + words)
    gates = (read_gates(state) or {})
    say(f"hardware gates file: G1={_gate_word(gates.get('G1'))} G2={_gate_word(gates.get('G2'))}")
    say(f"last {CHECKPOINT_LINES} checkpoint lines:")
    try:
        lines = (state / runtime.CHECKPOINT_FILE).read_text(errors="replace").splitlines()[-CHECKPOINT_LINES:]
    except OSError:
        lines = []
    for text in lines or ["(none yet)"]:
        say("  " + masked(text))
    return rc


def _gate_word(value):
    return "pass" if value is True else "fail" if value is False else "not set"


def read_gates(state):
    try:
        data = json.loads((Path(state) / runtime.GATES_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ----- gates -----


def cmd_gates(args):
    words = {}
    for arg in args:
        m = re.fullmatch(r"(G1|G2)=(pass|fail)", arg)
        if not m or m.group(1) in words:
            say("usage: bin/mac-phone gates G1=pass|fail G2=pass|fail   (both gates, each exactly once)")
            return 2
        words[m.group(1)] = m.group(2)
    if set(words) != {"G1", "G2"}:
        say("usage: bin/mac-phone gates G1=pass|fail G2=pass|fail   (both gates, each exactly once)")
        return 2
    state = state_dir()
    if not state.is_dir():
        say("the state folder does not exist; the probe has not been run on this Mac")
        return 1
    body = {gate: words[gate] == "pass" for gate in ("G1", "G2")}
    runtime.probe_util().write_json_private(state / runtime.GATES_FILE, body)
    os.chmod(state / runtime.GATES_FILE, 0o600)
    back = read_gates(state)                     # shown from the file, not from what was meant to be written
    say(f"wrote {runtime.GATES_FILE} (mode 0600): G1={_gate_word((back or {}).get('G1'))} "
        f"G2={_gate_word((back or {}).get('G2'))}")
    both = bool(back) and back.get("G1") is True and back.get("G2") is True
    if both:
        say("Both gates pass. The service will leave attended-only mode at its NEXT start.")
    else:
        say("The service stays attended-only (a person must be present for every call) until BOTH gates pass.")
    return 0


# ----- entry -----


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        say("usage: python -B -m sparephone.macphone check|replug-needed|lock-free|status|gates|stop|validate-number")
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "gates":
        return cmd_gates(rest)
    if cmd == "stop" and rest[:1] == ["--wait"] and len(rest) == 2:     # the tests shorten the wait; bin/mac-phone never passes it
        return cmd_stop(float(rest[1]))
    simple = {"validate-number": cmd_validate_number, "check": cmd_check, "replug-needed": cmd_replug_needed, "lock-free": cmd_lock_free,
              "status": cmd_status, "stop": cmd_stop}
    if cmd not in simple or rest:
        say("usage: python -B -m sparephone.macphone check|replug-needed|lock-free|status|gates|stop|validate-number")
        return 2
    return simple[cmd]()


if __name__ == "__main__":
    sys.exit(main())
