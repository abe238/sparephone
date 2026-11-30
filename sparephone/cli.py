"""sparephone: one entry point.

    sparephone setup      the guided setup, from a clean machine to a first call (resumable)
    sparephone doctor     every check, no changes; names the fix for each failure
    sparephone status     the line, calls left, and the safety flags, once (-w to keep refreshing)
    sparephone test       place the first test call again
    sparephone web        the browser status page (this machine only)
    sparephone debug on|off|status|show|clear   the debug log of what was heard and said (docs/DEBUG.md)
    sparephone page ...   phone ONLY the owner about a problem and return the spoken choice (docs/PAGER.md)
    sparephone demo       the real service on a SIMULATED phone: no hardware, no keys (--fast, --keep-running)
    sparephone voice      the voice agent on a call (--once, --check)
    sparephone mcp        the MCP server for an agent; with --sim --runtime DIR it fronts a SIMULATED service
    sparephone paths      where the config, state and runtime folders are (--json)
    sparephone --version  the installed version
    sparephone migrate    upgrade an install made under an earlier name (a dry run unless --apply; needs upgrade support)

Pass-through, so nothing that works today changes:

    sparephone start | stop | check | gates ...   the Mac kit (bin/mac-phone); on Linux start and stop use systemd
    sparephone ctl ARGS...                         bin/phonectl (on the Mac through the probe's Python)
    sparephone mac ARGS...                         any bin/mac-phone command
"""
import os
import sys
import time

from . import __version__, _legacy_hook, paths, units
from .wizard import checks, flow, ui
from .wizard.system import REPO, RealSystem

USAGE = __doc__

# The subcommands that need the wizard's system object; the others (page, demo, mcp, voice, web, paths, migrate) run a module.
OWN = ("setup", "doctor", "status", "test")
MAC_ONLY = ("check", "gates", "mac")
# These drive files that only a git checkout has (bin/, mac/bumble-probe, the systemd units, the setup wizard's repairs).
# The pip package leaves them out, so there they say what to run instead of failing on a missing path.
CHECKOUT_ONLY = ("setup", "doctor", "test", "start", "stop", "check", "gates", "mac")


def in_checkout():
    return (REPO / "bin" / "sparephone").is_file()


def checkout_needed(cmd):
    print(f"sparephone {cmd}: this is the pip-installed package, and `{cmd}` drives files that only the source tree has "
          "(the Bluetooth and systemd helpers).\nClone the source tree (the Repository link on this package's PyPI page) and run it from there:\n"
          f"    cd <the clone> && bin/sparephone {cmd}\n"
          "From the pip package these work: demo, page, mcp, voice, web, debug, paths, status, ctl (Linux), migrate.",
          file=sys.stderr)
    return 2


def _exec(argv):
    os.execv(argv[0], argv)


def passthrough(cmd, rest, host_os, exec_fn):
    """The program and arguments for a pass-through subcommand, or None."""
    mac = str(REPO / "bin" / "mac-phone")
    if cmd in ("start", "stop"):
        if host_os == "mac":
            return [mac, cmd, *rest]
        if rest:
            return None
        try:
            service, timer = units.names(units.family())             # whichever unit family is installed
        except units.BothFamilies:
            print("both unit families are installed; run: sparephone migrate", file=sys.stderr)
            return None
        wanted = [service] + ([timer] if (units.unit_dir() / timer).exists() else [])
        return ["/usr/bin/env", "systemctl", "--user", cmd, *wanted]
    if cmd in MAC_ONLY:
        return [mac, *(rest if cmd == "mac" else [cmd, *rest])] if host_os == "mac" else None
    if cmd == "ctl":
        if host_os == "mac":
            return [mac, "ctl", *rest] if in_checkout() else None
        if not in_checkout():                      # installed: the module is in the package, no launcher script
            return [sys.executable, "-m", "sparephone.phonectl", *rest]
        return [str(REPO / "bin" / "phonectl"), *rest]
    return None


def doctor(system, style):
    host = system.host()
    if host.os == "mac" and host.arch == "arm64":
        rows, route = checks.mac_checks(system, full=True), "Mac"
    elif host.os == "linux":
        rows, route = checks.linux_checks(system, full=True), "Linux"
    else:
        system.show(["This runs on Linux with Bluetooth, or on an Apple silicon Mac."])
        return 2
    sc = ui.Screen(style, name=f"sparephone doctor  ({route}: checks only, nothing is changed)")
    for r in rows:
        sc.mark(r.state, r.label, r.tag, r.note or None)
        if r.state == "bad":
            fixes = [r.fix] if r.fix else []
            for f in fixes:
                for c in f.cmds:
                    sc.cmd(flow.display(c, system.root), indent=8)
                    if c.cwd:
                        sc.p("in " + os.path.relpath(c.cwd, system.root), 10, role="dim")
                if any("{tmp}" in a for c in f.cmds for a in c.argv):
                    sc.p("$TMP is a new empty folder, for example one made with  mktemp -d.", 10, role="dim")
    bad = [r for r in rows if r.state == "bad"]
    unchecked = [r for r in rows if r.state == "skip" and not r.optional]
    sc.blank()
    if bad:
        sc.p(f"{len(bad)} check{'s' if len(bad) != 1 else ''} failed. Run  sparephone setup  to fix them with you.", 1)
    if unchecked:
        sc.p(f"{len(unchecked)} check{'s' if len(unchecked) != 1 else ''} could not be checked yet. "
             "Run  sparephone setup  to get there.", 1)
    if not bad and not unchecked:
        sc.p("Everything is ready.", 1)
    system.show(sc.lines())
    return 1 if bad or unchecked else 0


def status(system, style, watch=False):
    host = system.host()
    while True:
        state = system.service_state()
        sc = ui.Screen(style, name="sparephone status")
        if state is None:
            sc.mark("bad", "The phone service is not running")
            sc.p("Start it with  sparephone start" + ("  (it runs in this window's own Terminal, with you watching)"
                                                      if host.os == "mac" else ""), 1)
            rc = 3
        else:
            link, rc = state.get("link") or {}, 0
            up = str(link.get("state") or ("up" if link.get("telephony") else "unknown"))
            sc.kv("Link", up)
            if "attended_only" in link:
                sc.kv("Attended only", "yes" if link["attended_only"] else "no")
            sc.kv("Calls left", f"{state.get('calls_left_this_hour')} this hour")
            sc.kv("Texts left", f"{state.get('sms_left_this_hour')} this hour")
            sc.kv("Routing", {True: "ok", False: "not ready", None: "unknown"}[(state.get("routing") or {}).get("ok")])
            sc.kv("Config", "loaded" if state.get("config_loaded") else str(state.get("config_problem") or "not loaded"))
            sc.kv("Answers incoming", str(state.get("inbound_answer")))
            from . import statusrows
            sc.kv("Keep awake", statusrows.keep_awake_text(state.get("keep_awake"), host.os))
            sc.kv("Debug logging", statusrows.debug_text())
            speech = system.speech_text()
            if speech:
                sc.kv("Speech", speech)
            if link.get("stopped_for_good"):
                sc.blank().mark("bad", "The service stopped for good after a fault", "", "Unplug and replug the adapter, then start again.")
                rc = 1
        note = folder_note(system)
        if note:
            sc.blank().p(note, 1, role="dim")
        system.show(sc.lines())
        if not watch:
            return rc
        try:
            time.sleep(2)
        except KeyboardInterrupt:
            return rc


def folder_note(system):
    """One line when the old folder names are in use (status and doctor name the way out)."""
    info = system.folders() or {}
    if info.get("both_exist"):
        return "Two folders exist for " + ", ".join(info["both_exist"]) + "; the old one is in use. Run: sparephone migrate"
    if info.get("legacy_in_use"):
        return "Old folder names in use (nothing is wrong). When convenient: sparephone migrate"
    return None


def main(argv=None, system=None, exec_fn=_exec):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd in ("-V", "--version"):
        print(f"sparephone {__version__}")
        return 0
    if cmd in CHECKOUT_ONLY and not in_checkout():
        return checkout_needed(cmd)
    if cmd == "page":
        from .pager import main as pager_main
        return pager_main(rest)
    if cmd == "debug":
        from .voice.debuglog import main as debug_main
        return debug_main(rest)
    if cmd == "demo":
        from .demo import main as demo_main
        return demo_main(["demo", *rest])
    if cmd == "mcp":
        if "--sim" in rest:                                 # the SIMULATED service's server
            from .demo import main as demo_main
            return demo_main(["mcp", *rest])
        if rest:
            print("sparephone mcp takes no arguments (use --sim --runtime DIR for the simulated service)", file=sys.stderr)
            return 2
        from .mcp_server import main as mcp_main
        return mcp_main()
    if cmd == "voice":
        from .voice.cli import main as voice_main
        return voice_main(rest)
    if cmd == "web":
        from .statuspage import main as web_main
        return web_main(rest)
    if cmd == "paths":
        return paths.main(rest)
    if cmd == "migrate":
        legacy_migrate = _legacy_hook.submodule("migrate")
        if legacy_migrate is None:
            print("sparephone migrate: no upgrade support in this copy (installs made under an earlier name are not covered)",
                  file=sys.stderr)
            return 2
        return legacy_migrate.main(rest)
    system = system or RealSystem()
    host = system.host()
    if cmd not in OWN:
        target = passthrough(cmd, rest, host.os, exec_fn)
        if target is None:
            print(f"sparephone {cmd}: not available on this computer, or not a command.\n")
            print(USAGE)
            return 2
        exec_fn(target)
        return 0
    style = ui.Style.detect(system.out) if hasattr(system, "out") else ui.Style()
    if cmd == "doctor":
        return doctor(system, style)
    if cmd == "status":
        return status(system, style, watch=rest[:1] in (["-w"], ["--watch"]))
    if cmd in ("setup", "test") and not getattr(system, "tty", True):
        print(f"sparephone {cmd} asks for your number and shows screens; run it in a Terminal window.")
        return 2
    return flow.Wizard(system, style).run(only="test" if cmd == "test" else None)


if __name__ == "__main__":
    sys.exit(main())
