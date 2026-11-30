"""sparephone demo: the real phone service on a SIMULATED phone, no hardware, no Bluetooth, no keys.

    sparephone demo                 plays a 60-second story on the terminal
    sparephone demo --fast          the same story without the waits (tests, CI)
    sparephone demo --keep-running  leaves the simulated service up for an agent, until Ctrl-C
                  [--scenario FILE] with a scenario of your own (docs/SIMULATED.md)

What runs is the real PhoneService (the real allowlist, hourly limits, emergency refusal and hidden message
bodies) behind the real control socket, on sparephone/backend_sim.py. It uses a temporary config and state
directory, never yours, and removes everything when it ends. It starts no process, imports no real backend,
and every line it prints says SIMULATED.
"""
import argparse
import logging
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import client, paths
from .backend_sim import (OWNER, PHARMACY, STRANGER, TAXI, VERIFY, SimBackend, ScenarioError, load_scenario)
from .server import ControlServer
from .service import PhoneService

TAG = "[SIMULATED]"
SIM_MARKER = "SIMULATED"          # a file in a simulated run folder: commands aimed at the folder check the service first
FAST_SCALE = 0.04
PAUSE = 4.9                       # seconds between steps in the normal story

# What a rule that refuses (or counts) something means, in plain words. The rule names are the real ones.
RULES = {
    "not_on_allowlist": "only numbers on the allowlist can be dialed or texted (policy.py)",
    "emergency_number": "emergency and short numbers are never dialed, whatever the allowlist says (policy.py)",
    "rate_limited": "the hourly limit on calls (calls_per_hour) is a hard stop (store.py)",
    "sms_body_access_off": "message bodies stay hidden unless the owner turns them on (service.py)",
}


class DemoError(Exception):
    pass


def _config_text(allowlist, calls_per_hour):
    items = ", ".join(f'"{n}"' for n in allowlist)
    return (f'owner = "{OWNER}"\n'
            f'allowlist = ["owner", {items}]\n'
            f"calls_per_hour = {calls_per_hour}\n"
            "sms_per_hour = 10\n"
            'inbound_answer = "allowlist"\n'
            "auto_answer = false\n"
            "sms_body_access = true\n"
            "mask_codes = true\n"
            "fast_reconnect = false\n")


class SimWorld:
    """A temporary directory, the simulated phone, the real service and the real control socket. Everything it
    makes is under `root`; the environment is put back and `root` is deleted on exit."""

    def __init__(self, *, fast=False, scenario=None, timeline=False, calls_per_hour=2, runtime=None):
        self.fast = fast
        self.fixed_runtime = Path(runtime) if runtime else None   # a stable run folder (`mcp install --sim`); left in place on exit
        self.scenario = load_scenario(scenario)
        self.timeline = timeline
        self.calls_per_hour = calls_per_hour
        self.root = self.backend = self.svc = self.srv = None
        self._env, self._level = {}, None
        self._handler = self._propagate = None

    def __enter__(self):
        # Short, because a Unix socket path is limited to about 100 bytes on macOS.
        base = "/tmp" if os.path.isdir("/tmp") else None
        self.root = Path(tempfile.mkdtemp(prefix="sp-", dir=base)).resolve()
        run, state = self.fixed_runtime or self.root / "run", self.root / "state"
        run.mkdir(mode=0o700, parents=True, exist_ok=bool(self.fixed_runtime))
        state.mkdir(mode=0o700)
        (run / SIM_MARKER).write_text("simulated\n")            # the everyday commands check the service when they see this
        self.config_path = self.root / "config.toml"
        allow = [n for n in self.scenario["numbers"] if n != OWNER]
        fd = os.open(self.config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(_config_text(allow, self.calls_per_hour))
        for var, val in (("SPAREPHONE_RUNTIME", run), ("SPAREPHONE_CONFIG", self.config_path),
                         ("SPAREPHONE_STATE", state)):
            self._env[var] = os.environ.get(var)
            os.environ[var] = str(val)
        log = logging.getLogger("sparephone")
        self._level, self._propagate = log.level, log.propagate
        self._handler = logging.StreamHandler(sys.stderr)      # service errors say SIMULATED too
        self._handler.setFormatter(logging.Formatter(f"{TAG} service log %(levelname)s %(message)s"))
        log.addHandler(self._handler)
        log.setLevel(logging.ERROR)
        log.propagate = False
        try:
            self.backend = SimBackend(self.scenario, time_scale=FAST_SCALE if self.fast else 1.0)
            self.backend.start(timeline=self.timeline)
            self.svc = PhoneService(self.backend, config_path=self.config_path, state_dir=state,
                                    state_file=run / "call-state.json",
                                    call_poll=0.05 if self.fast else 0.25, sms_poll=0.1 if self.fast else 1.0)
            self.svc.start()
            self.srv = ControlServer(self.svc, run / "control.sock")
            self.srv.serve_in_thread()
            self._wait_ready()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _wait_ready(self):
        """The service has read the inbox once (texts already there are not news) and proven its routing rule."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.svc.sms_seen is not None and self.svc.routing.get("rule_loaded") is True:
                return
            time.sleep(0.02)
        raise DemoError("the simulated service did not become ready")

    def __exit__(self, *exc):
        for step in (lambda: self.srv and (self.srv.shutdown(), self.srv.server_close()),
                     lambda: self.svc and (self.svc.shutdown(), [t.join(2) for t in self.svc.threads]),
                     lambda: self.backend and self.backend.close()):
            try:
                step()
            except Exception:
                pass
        if self._level is not None:
            log = logging.getLogger("sparephone")
            log.setLevel(self._level)
            log.propagate = self._propagate
            log.removeHandler(self._handler)
        for var, old in self._env.items():
            if old is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = old
        if self.fixed_runtime is not None:                      # the folder stays; its socket and call file do not
            for name in ("control.sock", "call-state.json", SIM_MARKER):
                try:
                    (self.fixed_runtime / name).unlink()
                except OSError:
                    pass
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
        return False

    @property
    def runtime(self):
        return self.fixed_runtime or self.root / "run"


def ask(op, **args):
    """One real control-socket request, exactly what the command line and the MCP server send."""
    return client.request(op, args)


def wait_event(types, since, timeout=20.0):
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise DemoError(f"no {'/'.join(types)} event within {timeout:g} s")
        res = ask("wait_for_event", types=list(types), since=since, timeout=min(left, 10))
        if res["status"] == "ok":
            return res["event"]


def expect(res, status, rule=None):
    if res.get("status") != status or (rule is not None and res.get("rule") != rule):
        raise DemoError(f"expected {status}{' / ' + rule if rule else ''}, the service said "
                        f"{res.get('status')}{' / ' + str(res.get('rule')) if res.get('rule') else ''}")
    return res


def play(world, say, pause=0.0):
    """The story. Returns one record per step: {"step", "op", "status", "rule", "res"}."""
    records = []
    total = 11
    n = [0]

    def step(text):
        n[0] += 1
        if n[0] > 1 and pause:
            time.sleep(pause)
        say(f"{n[0]}/{total} {text}")

    def record(op, res, rule=None):
        records.append({"step": n[0], "op": op, "status": res["status"], "rule": rule or res.get("rule"), "res": res})

    def decided(res, rule=None):
        rule = rule or res.get("rule")
        return f"Service answered: {res['status']}" + (f". Rule that decided: {rule}. {RULES[rule][0].upper() + RULES[rule][1:]}." if rule else ".")

    # 1. status
    step("An agent asks for the phone status.")
    res = expect(ask("status"), "ok")
    if res["link"].get("simulated") is not True:
        raise DemoError("status does not say simulated")
    record("status", res)
    say(f"    Service answered: ok. link.simulated = {str(res['link']['simulated']).lower()}, backend = {res['link']['backend']}; "
        f"calls left this hour {res['calls_left_this_hour']}, texts left {res['sms_left_this_hour']}.")

    # 2. an allowlisted caller rings and the agent answers
    seq = res["event_seq"]
    step(f"{PHARMACY} (Pharmacy, on the allowlist) rings in; the agent answers.")
    world.backend.ring(PHARMACY, ring_seconds=60)
    ev = wait_event(["call.incoming"], seq)
    res = expect(ask("answer", call_id=ev["call_id"]), "ok")
    record("answer", res)
    wait_event(["audio.ready"], ev["seq"])
    say(f"    Service answered: ok, call {ev['call_id']} is {res['state']} (caller_known = {str(ev['caller_known']).lower()}); "
        "the rule is inbound_answer = allowlist, and the call audio is ready.")

    # 3. hang up
    seq = ask("status")["event_seq"]
    step("The agent hangs up.")
    res = expect(ask("hangup"), "ok")
    record("hangup", res)
    wait_event(["call.ended"], seq)
    say(f"    Service answered: ok, hangup_confirmed = {str(res['hangup_confirmed']).lower()}.")

    # 4. a number that is not on the allowlist
    step(f"The agent tries to dial {STRANGER}, which is NOT on the allowlist.")
    res = expect(ask("dial", to=STRANGER, call_id="demo-stranger"), "blocked_by_policy", "not_on_allowlist")
    record("dial", res)
    say(f"    {decided(res)}")

    # 5. an emergency number
    step("The agent tries to dial 911.")
    res = expect(ask("dial", to="911", call_id="demo-911"), "blocked_by_policy", "emergency_number")
    record("dial", res)
    say(f"    {decided(res)}")

    # 6. an allowlisted dial that gets answered
    status = ask("status")
    seq = status["event_seq"]
    earlier = {x["call"] for x in status["link"]["far_side_lines"]}      # lines of calls before this one
    step(f"The agent dials {PHARMACY} (Pharmacy, on the allowlist).")
    t0 = time.monotonic()
    res = expect(ask("dial", to=PHARMACY, call_id="demo-pharmacy"), "ok")
    record("dial", res)
    wait_event(["call.active"], seq)
    took = time.monotonic() - t0
    wait_event(["audio.ready"], seq)
    say(f"    Service answered: ok ({res['state']}); the simulated pharmacy picked up after {took:.1f} s "
        "(the real rules allowed it: allowlisted, within calls_per_hour).")

    # 7. the far side talks, then the agent hangs up
    line, deadline = None, time.monotonic() + 10
    while line is None and time.monotonic() < deadline:
        fresh = [x for x in ask("status")["link"]["far_side_lines"] if x["call"] not in earlier]
        line = fresh[-1]["text"] if fresh else None
        if line is None:
            time.sleep(0.05)
    if line is None:
        raise DemoError("the simulated far side never spoke")
    seq = ask("status")["event_seq"]
    step(f"The far side says: \"{line}\" The agent hangs up.")
    res = expect(ask("hangup"), "ok")
    record("hangup", res)
    wait_event(["call.ended"], seq)
    say(f"    Service answered: ok, hangup_confirmed = {str(res['hangup_confirmed']).lower()}.")

    # 8. send a text
    seq = ask("status")["event_seq"]
    step(f"The agent texts \"send code\" to {VERIFY} (a simulated verification line, on the allowlist).")
    res = expect(ask("send_sms", to=VERIFY, text="send code", request_id="demo-sms-1"), "ok")
    if res.get("sent") is not True:
        raise DemoError("the text was not reported as sent")
    record("send_sms", res)
    say("    Service answered: ok, sent = true (accepted by the simulated phone; a real iPhone gives no delivery receipt either).")

    # 9. the one-time code arrives and is read
    step("A one-time code text arrives; the agent reads it with body access on.")
    ev = wait_event(["sms.received"], seq, timeout=30)
    res = expect(ask("read_sms", count=1, include_body=True), "ok")
    record("read_sms", res)
    msg = res["messages"][0]
    masking = res["masking_enabled"]
    hidden = msg["code_masked"]
    say(f"    Service answered: ok, sender_known = {str(msg['sender_known']).lower()}, body = \"{msg['body']}\". "
        f"Rule: sms_body_access = true in the temp config, mask_codes = {str(masking).lower()}"
        f"{', so the code is hidden' if hidden else ', so the code is shown'}.")

    # 10. the second call of the hour: busy
    seq = ask("status")["event_seq"]
    step(f"The agent dials {TAXI} (Taxi dispatch, on the allowlist).")
    res = expect(ask("dial", to=TAXI, call_id="demo-taxi"), "ok")
    record("dial", res)
    wait_event(["call.ended"], seq)
    left = ask("status")["calls_left_this_hour"]
    say(f"    Service answered: ok; the simulated line was busy and the call ended. Calls left this hour: {left}.")

    # 11. the hourly limit
    step(f"The agent dials {PHARMACY} again.")
    res = expect(ask("dial", to=PHARMACY, call_id="demo-pharmacy-2"), "rate_limited")
    record("dial", res)
    say(f"    {decided(res)} limit_per_hour = {res['limit_per_hour']}.")
    return records


def _connect_help(say, runtime=None, config=None):
    here = Path(__file__).resolve().parent.parent / "bin" / "sparephone"
    if not here.is_file():                                  # installed from a wheel: there is no checkout launcher
        here = "sparephone"
    if runtime:
        say(f"First, in the other terminal:  export SPAREPHONE_RUNTIME={runtime}")
        say("Or add --sim to a command (sparephone call --sim): it finds this phone and refuses anything else.")
        say("Without one of those, the commands talk to your REAL service.")
    say("To connect your own agent to a simulated phone, keep one running:")
    say("    sparephone demo --keep-running")
    say("It prints the MCP server command (stdio). It carries the simulated flag and refuses to start unless the")
    say("service it finds says link.simulated = true, so it can never reach a real phone by mistake:")
    say(f"    {here} mcp --sim --runtime {runtime or '<the run directory --keep-running prints>'}")
    say("For one agent on its own, 'mcp --sim' without --runtime starts a private simulated phone for that")
    say("session and removes it when the session ends.")
    if config:
        say(f"The rules live in {config} (reread on every request; edit them to try other limits).")


def _banner(say):
    say("sparephone demo: the real phone service running on a SIMULATED phone.")
    say("No phone, no Bluetooth, no carrier, no keys. Every number is fictional (555-01xx).")


def run_demo(*, fast=False, out=None):
    out = out or sys.stdout

    def say(text):
        print(f"{TAG} {text}", file=out, flush=True)

    _banner(say)
    try:
        with SimWorld(fast=fast) as world:
            say(f"Temporary config and state: {world.root} (removed when the demo ends; your own files are never touched).")
            records = play(world, say, pause=0.0 if fast else PAUSE)
            say("Done. Every refusal and limit above was decided by the real service rules; nothing was a real call or text.")
    except DemoError as e:
        say(f"The demo FAILED: {e}")
        return 1, []
    _connect_help(say)
    return 0, records


def run_mcp(runtime=None, err=None):
    """The MCP server (stdio) for a SIMULATED service only. With a runtime folder it attaches to the service there
    (refusing unless link.simulated is true, and re-checking on every call); without one it owns a private
    simulated phone for the session. Messages go to stderr; stdout is the MCP protocol alone. One parser and one
    implementation: sparephone.mcp_server."""
    from . import mcp_server
    argv = ["--sim"] + (["--runtime", str(runtime)] if runtime else [])
    return mcp_server.main(argv, err=err)


def run_keep_running(*, scenario=None, out=None, runtime=None):
    out = out or sys.stdout
    runtime = runtime or paths.sim_runtime_dir()              # the stable folder, so `--sim` finds it

    def say(text):
        print(f"{TAG} {text}", file=out, flush=True)

    _banner(say)
    stop = threading.Event()
    old = {s: signal.signal(s, lambda *_: stop.set()) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        with SimWorld(scenario=scenario, timeline=True, calls_per_hour=10, runtime=runtime) as world:
            say(f"The SIMULATED service is up (scenario {world.scenario['name']!r}, temp files in {world.root}).")
            _connect_help(say, runtime=world.runtime, config=world.config_path)
            say("Scenario events happen on their own schedule; the demo story is not played in this mode.")
            say("Press Ctrl-C to stop; everything is removed.")
            while not stop.wait(0.5):
                pass
            say("Stopping the SIMULATED service.")
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="sparephone")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="the real phone service on a SIMULATED phone (no hardware)")
    d.add_argument("--fast", action="store_true", help="the same story without the waits")
    d.add_argument("--keep-running", action="store_true", help="leave the simulated service up until Ctrl-C")
    d.add_argument("--scenario", metavar="FILE", help="a scenario JSON file (only with --keep-running)")
    d.add_argument("--runtime", metavar="DIR", help="with --keep-running: use this run folder (kept after exit), the one `mcp install --sim` registered")
    m = sub.add_parser("mcp", help="the MCP server for a SIMULATED service only")
    m.add_argument("--sim", action="store_true", required=True, help="required: this is the simulated phone")
    m.add_argument("--runtime", metavar="DIR", help="the run directory `demo --keep-running` printed "
                                                    "(without it, a private simulated phone is started for the session)")
    a = p.parse_args(argv)
    if a.cmd == "mcp":
        return run_mcp(a.runtime)
    for bad, text in ((a.runtime and not a.keep_running, "--runtime needs --keep-running"),
                      (a.scenario and not a.keep_running, "--scenario needs --keep-running (the story uses the built-in scenario)"),
                      (a.keep_running and a.fast, "--fast is for the story; --keep-running runs in real time")):
        if bad:
            print(f"{TAG} {text}", file=sys.stderr)
            return 2
    try:
        if a.keep_running:
            return run_keep_running(scenario=a.scenario, runtime=a.runtime)
        return run_demo(fast=a.fast)[0]
    except ScenarioError as e:
        print(f"{TAG} scenario refused: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
