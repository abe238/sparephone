"""sparephone: one entry point. Run `sparephone COMMAND --help` for any one command."""
import getpass
import os
import sys
import time

from . import __version__, _legacy_hook, commands, paths, policy, units
from .wizard import checks, flow, ui
from .wizard.system import REPO, RealSystem

USAGE = """usage: sparephone COMMAND [options]       (sparephone COMMAND --help for one command)

Try it
    sparephone demo        the real service on a SIMULATED phone: no hardware, no keys (--fast, --keep-running)
    sparephone call --sim  add --sim to any command below: the simulated phone only, refused if it is not the one running

Use the phone
    sparephone call        place a call: call [TO] [--id ID] [--wait] (TO is the owner, a contact name or a number)
    sparephone answer      answer the ringing call, if the inbound rules allow it
    sparephone hangup      end the call the service owns
    sparephone keys        send keypad tones on the active call: keys DIGITS
    sparephone text        send a text: text [TO] MESSAGE
    sparephone texts       list recent texts, or read one (--body, --id MESSAGE_ID)
    sparephone wait        wait for the next phone event: wait [TYPE ...] [--since SEQ] [--timeout S]
    sparephone status      the line, calls left and the safety flags (-w to keep refreshing, --json)
    sparephone page        phone ONLY the owner about a problem and return the spoken choice (docs/PAGER.md)
    sparephone talk        one briefed call by the voice agent, with a result file: talk TO --brief FILE --consent KIND (docs/TALK.md)
    sparephone voice       the voice agent on a call (--once, --check)
    sparephone voicemail   messages callers left after the greeting: list, show ID, transcribe ID
    sparephone web         the browser status page, this machine only (--port N)
    sparephone debug       the debug log of what was heard and said: on|off|status|show|clear (docs/DEBUG.md)
    sparephone paths       where the config, state and runtime folders are (--json)
    sparephone mcp         the MCP server for an agent (--sim: a SIMULATED phone); mcp install connects an agent app

Set up and run
    sparephone setup       the guided setup, from a clean machine to a first call (resumable)
    sparephone doctor      every check, no changes; names the fix for each failure
    sparephone test-call   place the first test call again
    sparephone start       start the phone service (Linux: systemd; Mac: the attended kit)
    sparephone stop        stop the phone service
    sparephone config init write the first config (asks for the owner's number twice; never overwrites)
    sparephone mac         the Mac kit: setup, check, start, status, gates, stop
    sparephone audio flush drop speech queued for the call (the voice agent uses it)
    sparephone --version   the installed version
"""
MIGRATE_LINE = "    sparephone migrate     upgrade an install made under an earlier name (a dry run unless --apply)\n"
USAGE_TAIL = "\n" + commands.EXIT_TABLE + "\n"
if _legacy_hook.submodule("migrate") is not None:        # only where upgrade support is present in this copy
    USAGE = USAGE.replace("    sparephone --version", MIGRATE_LINE + "    sparephone --version")
USAGE += USAGE_TAIL

# The commands that need the wizard's system object.
OWN = ("setup", "doctor", "status", "test-call")
SOCKET = ("call", "answer", "hangup", "keys", "text", "texts", "wait")
KNOWN = (*OWN, *SOCKET, "demo", "page", "talk", "voice", "voicemail", "web", "debug", "paths", "mcp", "migrate", "start", "stop",
         "mac", "config", "audio")
# These drive files that only a git checkout has (bin/, mac/bumble-probe, the systemd units, the setup wizard's repairs).
# The pip package leaves them out, so there they say what to run instead of failing on a missing path.
CHECKOUT_ONLY = ("setup", "doctor", "test-call", "start", "stop", "mac")

# One summary and examples for the commands that have no argument parser of their own (the others print their own).
SIMPLE_HELP = {
    "setup": ("Guided setup from a clean machine to a first test call. Resumable; run it in a Terminal window.", ["setup"]),
    "doctor": ("Run every check without changing anything, and name the fix for each failure.", ["doctor"]),
    "test-call": ("Ring the owner again and check the three test tones and the hangup.", ["test-call"]),
    "start": ("Start the phone service. On Linux this starts the systemd user unit; on a Mac it runs the attended kit, "
              "which must be armed with --i-understand-this-can-crash-the-mac.", ["start", "start --i-understand-this-can-crash-the-mac"]),
    "stop": ("Stop the phone service cleanly.", ["stop"]),
    "mac": ("The Mac kit (clone only): setup, check, start, status, gates G1=pass G2=pass, stop, linecheck rx|tx and "
            "inject-usb-fault (the hardware session's own verbs). Check and gates live "
            "here and nowhere else.", ["mac check", "mac status"]),
    "config": ("Write the first config. `config init` asks for the owner's number twice (not echoed) and never overwrites.",
               ["config init"]),
    "debug": ("The private debug log of what was heard and said: on [--for 2h] [--audio] | off | status | show [-n N] | clear.",
              ["debug on --for 1h", "debug show -n 20"]),
    "migrate": ("Upgrade an install made under an earlier name (a dry run unless --apply).", ["migrate", "migrate --apply"]),
}


def in_checkout():
    return commands.in_checkout()


def checkout_needed(cmd):
    print(f"sparephone {cmd}: this is the pip-installed package, and `{cmd}` drives files that only the source tree has "
          "(the Bluetooth and systemd helpers).\nClone the source tree (the Repository link on this package's PyPI page) and run it from there:\n"
          f"    cd <the clone> && bin/sparephone {cmd}\n"
          "From the pip package these work: demo, call, answer, hangup, keys, text, texts, wait, status, page, voice, voicemail, web, "
          "debug, paths, mcp, config init (Linux).", file=sys.stderr)
    return 2


def _exec(argv):
    os.execv(argv[0], argv)


def wants_help(rest):
    return any(a in ("-h", "--help") for a in rest)


USAGE_LINES = {"start": "sparephone start [--i-understand-this-can-crash-the-mac] [--no-hidden-hold]",
               "mac": "sparephone mac setup|check|start|status|gates|stop|linecheck|inject-usb-fault [ARGS]", "config": "sparephone config init",
               "debug": "sparephone debug on|off|status|show|clear",
               "migrate": "sparephone migrate [--apply]"}


def simple_help(name):
    summary, examples = SIMPLE_HELP[name]
    commands.Parser(name, summary, [f"{commands.launcher()} {e}" for e in examples],
                    usage=USAGE_LINES.get(name)).print_help()
    return 0


def passthrough(cmd, rest, host_os, exec_fn):
    """The program and arguments for start, stop and mac, or None."""
    mac = str(REPO / "bin" / "mac-phone")
    if cmd in ("start", "stop"):
        if host_os == "mac":
            return [mac, cmd, *rest]
        if rest:
            return None
        try:
            service, timer = units.names(units.family())             # whichever unit family is installed
        except units.BothFamilies:
            print(f"both unit families are installed; run: {commands.launcher()} migrate", file=sys.stderr)
            return None
        wanted = [service] + ([timer] if (units.unit_dir() / timer).exists() else [])
        return ["/usr/bin/env", "systemctl", "--user", cmd, *wanted]
    if cmd == "mac":
        return [mac, *rest] if host_os == "mac" else None
    return None


def config_init(rest, system=None, exec_fn=_exec):
    """`sparephone config init`: create the config, never replace one. The number is asked for twice and not echoed."""
    if rest != ["init"]:
        simple_help("config")
        return 2
    path = paths.config_file()
    # Checked first so nobody types a number for nothing; policy.create_config is the create-only write that holds the line.
    if os.path.lexists(path):
        print(f"{path} already exists, and config init never replaces it. Edit it yourself, or move it aside first.",
              file=sys.stderr)
        return commands.EXIT_REFUSED
    system = system or RealSystem()
    if system.host().os == "mac":                    # the Mac's own guarded setup writes it (it asks twice, never overwrites)
        if not in_checkout():
            return checkout_needed("mac setup")
        exec_fn([str(REPO / "bin" / "mac-phone"), "setup"])
        return 0
    if not sys.stdin.isatty():
        print("config init asks for the owner's number: run it in a Terminal window.", file=sys.stderr)
        return commands.EXIT_USAGE
    first = getpass.getpass("Owner's number in E.164 (+1...), not echoed: ")
    second = getpass.getpass("Type it once more to confirm: ")
    if first != second:
        print("The two entries differ. Nothing was written.", file=sys.stderr)
        return commands.EXIT_USAGE
    try:
        policy.create_config(path, first)
    except policy.PolicyError as e:
        if e.rule == "config_exists":                # one appeared while the number was being typed
            print(f"{path} appeared in the meantime, and config init never replaces it. Nothing was written.", file=sys.stderr)
            return commands.EXIT_REFUSED
        print(f"That number was refused ({e.rule}). Nothing was written.", file=sys.stderr)
        return commands.EXIT_REFUSED
    print(f"Wrote {path} (private to you). Only the owner may be called or texted; incoming calls are not answered; "
          "text bodies stay hidden.")
    print("The three settings people change next (edit the file; the service rereads it on every request):\n"
          '    inbound_answer = "allowlist"    answer incoming calls from allowlisted numbers\n'
          "    sms_body_access = true          let `texts --body` and agents read message text\n"
          "To let the agent call and text one more person by name, change the allowlist line to:\n"
          '    allowlist = ["owner", "pharmacy"]\n'
          "and add this at the very end of the file (use their real number):\n"
          "    [contacts]\n"
          '    pharmacy = "+12065550142"')
    return 0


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
        sc.p(f"{len(bad)} check{'s' if len(bad) != 1 else ''} failed. Run  {commands.launcher()} setup  to fix them with you.", 1)
    if unchecked:
        sc.p(f"{len(unchecked)} check{'s' if len(unchecked) != 1 else ''} could not be checked yet. "
             f"Run  {commands.launcher()} setup  to get there.", 1)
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
            sc.p(f"Start it with  {commands.launcher()} start" + ("  (it runs in this window's own Terminal, with you watching)"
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
            contacts = state.get("contacts")
            if isinstance(contacts, list) and contacts:
                sc.kv("Contacts", ", ".join(str(c) for c in contacts))
            recent = state.get("recent_calls")
            if isinstance(recent, list) and recent:
                sc.kv("Recent calls", "; ".join(f"{c.get('direction')} {c.get('result')} {c.get('duration_s')} s ({c.get('who')})"
                                                for c in recent[:3] if isinstance(c, dict)))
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
        return "Two folders exist for " + ", ".join(info["both_exist"]) + "; the old one is in use. Run: " + commands.launcher() + " migrate"
    if info.get("legacy_in_use"):
        return "Old folder names in use (nothing is wrong). When convenient: " + commands.launcher() + " migrate"
    return None


def main(argv=None, system=None, exec_fn=_exec):
    try:
        return _main(argv, system, exec_fn)
    except SystemExit as e:                  # argparse: -h exits 0, a bad flag exits 2
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)


def _main(argv, system, exec_fn):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["help"] and len(argv) > 1:
        argv = [argv[1], "--help"]
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE + ("\nIn this clone, write bin/sparephone wherever this says sparephone.\n" if in_checkout() else ""))
        return 0 if argv else 2
    cmd, rest = argv[0], argv[1:]
    if cmd in ("-V", "--version"):
        print(f"sparephone {__version__}")
        return 0
    pointer = commands.removed_pointer(argv)
    if pointer:
        print(pointer, file=sys.stderr)
        return 2
    if cmd not in KNOWN or (cmd == "migrate" and _legacy_hook.submodule("migrate") is None):
        if cmd == "migrate":
            print("sparephone migrate: no upgrade support in this copy (installs made under an earlier name are not covered)",
                  file=sys.stderr)
        else:
            print(f"sparephone {cmd}: not a command.\n\n{USAGE}", file=sys.stderr)
        return 2
    # Help comes first for every command: before the platform, the config, the socket or the wizard is looked at.
    if cmd in SOCKET:
        return commands.run(cmd, rest)
    if cmd == "audio":
        if rest[:1] == ["flush"]:
            return commands.run("audio flush", rest[1:])
        commands.build_parser("audio flush").print_help()
        return 0 if wants_help(rest) else 2
    if cmd == "status" and (wants_help(rest) or "--json" in rest):
        a = commands.build_parser("status").parse_args(rest)
        return commands.run("status", rest) if a.json else 0
    if cmd in SIMPLE_HELP and wants_help(rest):
        return simple_help(cmd)
    if cmd in CHECKOUT_ONLY and not in_checkout():
        return checkout_needed(cmd)
    if cmd == "page":
        from .pager import main as pager_main
        return pager_main(rest)
    if cmd == "talk":
        from .voice.talk import main as talk_main
        return talk_main(rest)
    if cmd == "debug":
        from .voice.debuglog import main as debug_main
        return debug_main(rest)
    if cmd == "demo":
        from .demo import main as demo_main
        return demo_main(["demo", *rest])
    if cmd == "mcp":
        if rest[:1] and rest[0] in ("install", "uninstall", "clients"):
            from .mcp_install import main as mcp_install_main
            return mcp_install_main(rest)
        from .mcp_server import main as mcp_main         # the one parser, shared with the sparephone-mcp command
        return mcp_main(rest)
    if cmd == "voice":
        from .voice.cli import main as voice_main
        return voice_main(rest)
    if cmd == "voicemail":
        from .voicemail import main as voicemail_main
        return voicemail_main(rest)
    if cmd == "web":
        from .statuspage import main as web_main
        return web_main(rest)
    if cmd == "paths":
        return paths.main(rest)
    if cmd == "migrate":
        return _legacy_hook.submodule("migrate").main(rest)
    if cmd == "config":
        return config_init(rest, system, exec_fn)
    system = system or RealSystem()
    host = system.host()
    if cmd in ("start", "stop", "mac"):
        if cmd in ("start", "stop") and host.os != "mac" and rest:
            print(f"sparephone {cmd} takes no arguments on Linux", file=sys.stderr)
            return 2
        target = passthrough(cmd, rest, host.os, exec_fn)
        if target is None:
            print(f"sparephone {cmd}: not available on this computer.", file=sys.stderr)
            return 2
        exec_fn(target)
        return 0
    style = ui.Style.detect(system.out) if hasattr(system, "out") else ui.Style()
    if cmd == "doctor":
        if rest:
            print("sparephone doctor takes no arguments (see: sparephone doctor --help)", file=sys.stderr)
            return 2
        return doctor(system, style)
    if cmd == "status":
        a = commands.build_parser("status").parse_args(rest)
        return status(system, style, watch=a.watch)
    if rest:
        print(f"sparephone {cmd} takes no arguments (see: sparephone {cmd} --help)", file=sys.stderr)
        return 2
    if not getattr(system, "tty", True):
        print(f"sparephone {cmd} asks for your number and shows screens; run it in a Terminal window.")
        return 2
    return flow.Wizard(system, style).run(only="test" if cmd == "test-call" else None)


if __name__ == "__main__":
    sys.exit(main())
