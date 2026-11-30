"""sparephone mcp install | uninstall | clients: connect an agent app to the MCP server in one command.

Claude Code and Codex are registered through their own `mcp add` commands (they own their config files). Claude Desktop's
JSON file is edited here: parsed, backed up beside itself, and written back with every other key and its order kept.
Cursor, VS Code, Gemini CLI and anything else get a printed block and a one-line instruction; no file of theirs is written.
Nothing here stores a secret: the server needs no key. Standard library only.
"""
import argparse
import datetime
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from . import paths

USER_NAME, SIM_NAME = "sparephone", "sparephone-sim"
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
OK, NOTHING, USAGE_ERR, CHECK_FAILED = 0, 1, 2, 3
WORDS = ("install", "uninstall", "clients", "-h", "--help", "help")

# (name, how it is handled, what the one-line description says)
CLIENTS = {
    "claude-code": "registers with `claude mcp add` (user scope by default)",
    "claude-desktop": "edits claude_desktop_config.json (backup first)",
    "codex": "registers with `codex mcp add` (~/.codex/config.toml)",
    "cursor": "prints the block for ~/.cursor/mcp.json (nothing is written)",
    "vscode": "prints the block for .vscode/mcp.json (nothing is written)",
    "gemini": "prints the block for ~/.gemini/settings.json (nothing is written)",
    "other": "prints the generic mcpServers block (nothing is written)",
}
WRITES = ("claude-code", "claude-desktop", "codex")

HELP = """usage: sparephone mcp install [CLIENT ...] [--sim] [--name NAME] [--scope user|project] [--print] [--dry-run] [--yes]
       sparephone mcp uninstall [CLIENT ...] [--sim] [--name NAME] [--scope user|project] [--dry-run] [--yes]
       sparephone mcp clients
       sparephone mcp [--sim --runtime DIR]      run the MCP server itself (stdio; an agent app starts this)

  install     register the MCP server with an agent app, back up its config first, then check that it answers
  uninstall   remove only the entry install wrote
  clients     which agent apps are on this machine and whether sparephone is registered in each

CLIENT is one or more of: """ + ", ".join(CLIENTS) + """.
With no CLIENT, the apps found on this machine are listed and you choose (--yes: all of them).
--sim registers the SIMULATED phone (name sparephone-sim); no phone is needed.
--print shows the block and the file it belongs in and changes nothing; --dry-run shows the exact change and writes nothing.
Exit codes: 0 done, 1 nothing to do or declined, 2 usage, 3 the server check failed."""


class Refused(Exception):
    """A reason to stop for one client, said to the user as is."""


# ---------------------------------------------------------------- what to register

def _exe(path):
    return path.is_file() and os.access(path, os.X_OK)


def resolve_command(sim, *, executable=None, package_dir=None, which=shutil.which):
    """(argv, why): the absolute command an agent app can start with a minimal PATH.

    A source checkout (bin/sparephone beside the package) wins; otherwise the console script next to the running
    interpreter (a venv or pipx install keeps it in the same bin folder); otherwise whatever PATH finds."""
    executable = Path(executable or sys.executable)
    package_dir = Path(package_dir or Path(__file__).resolve().parent)
    tail = ["mcp", "--sim", "--runtime"] if sim else None
    checkout = package_dir.parent / "bin" / "sparephone"
    if _exe(checkout):
        return [str(checkout), "mcp"], f"this is a source checkout, so its own launcher {checkout} (no install needed)"
    names = ("sparephone",) if sim else ("sparephone-mcp", "sparephone")
    for name in names:
        cand = executable.parent / name                       # not resolve(): a venv's python is a link to the base one
        if _exe(cand):
            return _argv(cand, name, sim), f"{name} sits next to the Python that is running this ({executable.parent})"
    for name in names:
        found = which(name)
        if found:
            return _argv(Path(found).absolute(), name, sim), f"{name} found on PATH at {found}"
    raise Refused("cannot find the sparephone command to register (not next to this Python, not on PATH); "
                  "install it with `pipx install sparephone` or `pip install sparephone` and run this again")


def _argv(path, name, sim):
    if name == "sparephone-mcp":
        return [str(path)]
    return [str(path), "mcp"]


def sim_runtime_dir():
    return paths.sim_runtime_dir()


def build(sim, name, *, resolver=resolve_command):
    """The registration: name, argv (command first), notes for the user."""
    argv, why = resolver(sim)
    notes = [f"command: {' '.join(argv)}", f"why: {why}"]
    runtime = sim_runtime_dir() if sim else None
    if sim:
        argv = argv + ["--sim", "--runtime", str(runtime)]
        notes[0] = f"command: {' '.join(argv)}"
    return {"name": name, "argv": argv, "sim": sim, "runtime": runtime, "notes": notes}


def entry_for(argv):
    return {"command": argv[0], "args": list(argv[1:])}


def is_ours(entry):
    """An entry this tool would have written: a command whose file name is sparephone or sparephone-mcp."""
    cmd = entry.get("command") if isinstance(entry, dict) else None
    return isinstance(cmd, str) and re.split(r"[\\/]", cmd)[-1] in ("sparephone", "sparephone-mcp", "sparephone.exe", "sparephone-mcp.exe")


def same(entry, argv):
    return isinstance(entry, dict) and entry.get("command") == argv[0] and list(entry.get("args") or []) == list(argv[1:])


# ---------------------------------------------------------------- where each client keeps its config

def home():
    return Path(os.environ.get("HOME") or os.path.expanduser("~"))


def desktop_config_path(platform=None, env=None):
    platform, env = platform or sys.platform, env if env is not None else os.environ
    if platform == "darwin":
        return home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if platform.startswith("win"):
        return Path(env.get("APPDATA") or home() / "AppData" / "Roaming") / "Claude" / "claude_desktop_config.json"
    return home() / ".config" / "Claude" / "claude_desktop_config.json"


def codex_config_path():
    return Path(os.environ.get("CODEX_HOME") or home() / ".codex") / "config.toml"


def claude_json_path():
    return home() / ".claude.json"


def project_mcp_json():
    return Path.cwd() / ".mcp.json"


def find(cmd):
    """A client's command line tool: PATH first, then the folders its installer uses."""
    found = shutil.which(cmd)
    if found:
        return found
    extra = {"claude": [home() / ".local" / "bin" / "claude", home() / ".claude" / "local" / "claude"]}.get(cmd, [])
    return next((str(p) for p in extra if _exe(p)), None)


# ---------------------------------------------------------------- reading and backing up

def read_json_object(path):
    """The parsed object, or None when the file is absent. Anything that is not a JSON object is refused."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if text.strip() else {}
    except (OSError, ValueError, RecursionError) as e:
        raise Refused(f"{path} does not parse as JSON ({type(e).__name__}); not touching it. Fix or move it, then run this again")
    if not isinstance(data, dict):
        raise Refused(f"{path} is not a JSON object; not touching it")
    return data


def read_toml(path):
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"{path} does not parse as TOML ({type(e).__name__}); not touching it. Fix or move it, then run this again")


def backup(path):
    """Copy the file beside itself, with a timestamp, keeping its mode. None when there is nothing to back up."""
    if not path.exists():
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while dest.exists():
        n += 1
        dest = path.with_name(f"{path.name}.bak-{stamp}-{n}")
    shutil.copy2(path, dest)
    return dest


def write_json(path, data):
    """Atomic write beside the target: a crash leaves the old file or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(dump_json(data))
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def dump_json(data):
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def servers_of(data, key="mcpServers"):
    got = data.get(key)
    if got is None:
        return {}
    if not isinstance(got, dict):
        raise Refused(f'"{key}" in that file is not an object; not touching it')
    return got


# ---------------------------------------------------------------- the actions, one per client

class Ctx:
    def __init__(self, reg, scope, dry, say, run=subprocess.run):
        self.reg, self.scope, self.dry, self.say, self.run = reg, scope, dry, say, run
        self.name, self.argv = reg["name"], reg["argv"]


def _diff(path, before, after, say):
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), f"{path} (now)", f"{path} (after)", lineterm=""):
        say("    " + line)


def json_install(ctx, path, key="mcpServers"):
    data = read_json_object(path) or {}
    servers = servers_of(data, key)
    have = servers.get(ctx.name)
    if same(have, ctx.argv):
        ctx.say(f"already registered in {path} (nothing changed)")
        return "already"
    if have is not None and not is_ours(have):
        raise Refused(f'{path} already has a "{ctx.name}" entry that sparephone did not write; pick another --name or remove it yourself')
    new = dict(servers)
    new[ctx.name] = entry_for(ctx.argv)               # an existing key keeps its place; a new one goes last
    after = dict(data)
    after[key] = new
    if ctx.dry:
        ctx.say(f"dry run: would {'replace' if have else 'add'} the entry in {path}; nothing written")
        _diff(path, dump_json(data) if data else "", dump_json(after), ctx.say)
        return "dry"
    saved = backup(path)
    write_json(path, after)
    ctx.say(f"wrote {path}" + (f" (backup: {saved})" if saved else " (new file)"))
    return "done"


def json_uninstall(ctx, path, key="mcpServers"):
    data = read_json_object(path)
    have = servers_of(data, key).get(ctx.name) if data else None
    if have is None:
        ctx.say(f'no "{ctx.name}" entry in {path}; nothing to remove')
        return "none"
    if not is_ours(have):
        raise Refused(f'"{ctx.name}" in {path} was not written by sparephone; leaving it alone')
    after = dict(data)
    after[key] = {k: v for k, v in data[key].items() if k != ctx.name}
    if ctx.dry:
        ctx.say(f"dry run: would remove the entry from {path}; nothing written")
        _diff(path, dump_json(data), dump_json(after), ctx.say)
        return "dry"
    saved = backup(path)
    write_json(path, after)
    ctx.say(f"removed the entry from {path} (backup: {saved})")
    return "done"


def _cli(ctx, argv):
    ctx.say("running: " + " ".join(argv))
    done = ctx.run(argv, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise Refused(f"`{' '.join(argv[:3])}` failed (exit {done.returncode}): {(done.stderr or done.stdout).strip()[:300]}")


def claude_scope_file(ctx):
    return project_mcp_json() if ctx.scope == "project" else claude_json_path()


def claude_registered(ctx):
    data = read_json_object(claude_scope_file(ctx))
    return servers_of(data).get(ctx.name) if data else None


def claude_install(ctx):
    exe = find("claude")
    if not exe:
        raise Refused("the `claude` command is not installed or not on PATH (Claude Code). Use `sparephone mcp install claude-code --print` for the block")
    have = claude_registered(ctx)
    if same(have, ctx.argv):
        ctx.say(f"already registered with Claude Code ({ctx.scope} scope); nothing changed")
        return "already"
    if have is not None and not is_ours(have):
        raise Refused(f'Claude Code already has a "{ctx.name}" server that sparephone did not write; pick another --name')
    add = [exe, "mcp", "add", "--scope", ctx.scope, ctx.name, "--", *ctx.argv]
    if ctx.dry:
        ctx.say("dry run: would run: " + " ".join(([exe, "mcp", "remove", ctx.name, "--scope", ctx.scope, "; "] if have else []) + add))
        return "dry"
    saved = backup(claude_scope_file(ctx))
    if saved:
        ctx.say(f"backup: {saved}")
    if have is not None:
        _cli(ctx, [exe, "mcp", "remove", ctx.name, "--scope", ctx.scope])
    _cli(ctx, add)
    return "done"


def claude_uninstall(ctx):
    have = claude_registered(ctx)
    if have is None:
        ctx.say(f'Claude Code has no "{ctx.name}" server in {ctx.scope} scope; nothing to remove')
        return "none"
    if not is_ours(have):
        raise Refused(f'"{ctx.name}" in Claude Code was not written by sparephone; leaving it alone')
    exe = find("claude")
    if not exe:
        raise Refused("the `claude` command is not installed or not on PATH")
    cmd = [exe, "mcp", "remove", ctx.name, "--scope", ctx.scope]
    if ctx.dry:
        ctx.say("dry run: would run: " + " ".join(cmd))
        return "dry"
    saved = backup(claude_scope_file(ctx))
    if saved:
        ctx.say(f"backup: {saved}")
    _cli(ctx, cmd)
    return "done"


def codex_registered(ctx):
    return read_toml(codex_config_path()).get("mcp_servers", {}).get(ctx.name)


def codex_install(ctx):
    if ctx.scope == "project":
        raise Refused("codex: only the user config (~/.codex/config.toml) is supported; omit --scope project")
    exe = find("codex")
    if not exe:
        raise Refused("the `codex` command is not installed or not on PATH. Use `sparephone mcp install codex --print` for the block")
    have = codex_registered(ctx)                       # parses the file first: a corrupt one is refused before anything runs
    if same(have, ctx.argv):
        ctx.say("already registered with Codex; nothing changed")
        return "already"
    if have is not None and not is_ours(have):
        raise Refused(f'Codex already has a "{ctx.name}" server that sparephone did not write; pick another --name')
    add = [exe, "mcp", "add", ctx.name, "--", *ctx.argv]
    if ctx.dry:
        ctx.say("dry run: would run: " + " ".join(([exe, "mcp", "remove", ctx.name, "; "] if have else []) + add))
        return "dry"
    saved = backup(codex_config_path())
    if saved:
        ctx.say(f"backup: {saved}")
    if have is not None:
        _cli(ctx, [exe, "mcp", "remove", ctx.name])
    _cli(ctx, add)
    return "done"


def codex_uninstall(ctx):
    have = codex_registered(ctx)
    if have is None:
        ctx.say(f'Codex has no "{ctx.name}" server; nothing to remove')
        return "none"
    if not is_ours(have):
        raise Refused(f'"{ctx.name}" in Codex was not written by sparephone; leaving it alone')
    exe = find("codex")
    if not exe:
        raise Refused("the `codex` command is not installed or not on PATH")
    cmd = [exe, "mcp", "remove", ctx.name]
    if ctx.dry:
        ctx.say("dry run: would run: " + " ".join(cmd))
        return "dry"
    saved = backup(codex_config_path())
    if saved:
        ctx.say(f"backup: {saved}")
    _cli(ctx, cmd)
    return "done"


def desktop_install(ctx):
    return json_install(ctx, desktop_config_path())


def desktop_uninstall(ctx):
    return json_uninstall(ctx, desktop_config_path())


# ---------------------------------------------------------------- print-only clients

def block_for(client, reg, scope="user"):
    """(text, where, verified): the block to paste, the file it goes in, and whether the shape was checked against the
    client's own documentation. Never written to disk."""
    e = entry_for(reg["argv"])
    name = reg["name"]
    shaped = {"type": "stdio", **e}
    if client == "claude-code":
        where = ".mcp.json in the project root" if scope == "project" else "~/.claude.json (or run the command below)"
        return json.dumps({"mcpServers": {name: e}}, indent=2), f"claude mcp add --scope {scope} {name} -- {' '.join(reg['argv'])}   ({where})", True
    if client == "claude-desktop":
        return json.dumps({"mcpServers": {name: e}}, indent=2), "into the mcpServers object of " + str(desktop_config_path()), True
    if client == "codex":
        toml = f"[mcp_servers.{name}]\ncommand = {json.dumps(e['command'])}\nargs = {json.dumps(e['args'])}"
        return toml, "append to ~/.codex/config.toml, or run: codex mcp add " + f"{name} -- {' '.join(reg['argv'])}", True
    if client == "cursor":
        file = ".cursor/mcp.json in the project" if scope == "project" else "~/.cursor/mcp.json"
        return json.dumps({"mcpServers": {name: shaped}}, indent=2), f"merge into {file}, then enable it in Cursor Settings > MCP", True
    if client == "vscode":
        return (json.dumps({"servers": {name: shaped}}, indent=2),
                "merge into .vscode/mcp.json in the workspace (VS Code's own file uses the key \"servers\", not \"mcpServers\")", True)
    if client == "gemini":
        file = ".gemini/settings.json in the project" if scope == "project" else "~/.gemini/settings.json"
        return json.dumps({"mcpServers": {name: e}}, indent=2), f"merge into the mcpServers object of {file}", True
    return (json.dumps({"mcpServers": {name: e}}, indent=2),
            "this is the GENERIC block (not checked against any one app): paste it into your app's MCP server settings", False)


def print_only(ctx, client):
    text, where, verified = block_for(client, ctx.reg, ctx.scope)
    ctx.say(f"{where}:" if client != "claude-code" else where)
    for line in text.splitlines():
        ctx.say("    " + line)
    if not verified:
        ctx.say("(generic block)")
    return "printed"


ACTIONS = {"claude-code": (claude_install, claude_uninstall), "claude-desktop": (desktop_install, desktop_uninstall),
           "codex": (codex_install, codex_uninstall)}


# ---------------------------------------------------------------- detection

def installed(client):
    if client == "claude-code":
        return bool(find("claude"))
    if client == "claude-desktop":
        app = Path("/Applications/Claude.app")
        return desktop_config_path().parent.is_dir() or (sys.platform == "darwin" and app.exists())
    if client == "codex":
        return bool(find("codex")) or codex_config_path().parent.is_dir()
    if client == "cursor":
        return bool(shutil.which("cursor")) or (home() / ".cursor").is_dir()
    if client == "vscode":
        return bool(shutil.which("code")) or (sys.platform == "darwin" and Path("/Applications/Visual Studio Code.app").exists())
    if client == "gemini":
        return bool(shutil.which("gemini")) or (home() / ".gemini").is_dir()
    return False


def registered_names(client):
    """Names of our entries (sparephone, sparephone-sim) already in the client's config, or None when this tool cannot look."""
    try:
        if client == "claude-code":
            return _ours_in(servers_of(read_json_object(claude_json_path()) or {}))
        if client == "claude-desktop":
            return _ours_in(servers_of(read_json_object(desktop_config_path()) or {}))
        if client == "codex":
            return _ours_in(read_toml(codex_config_path()).get("mcp_servers", {}))
        if client == "cursor":
            return _ours_in(servers_of(read_json_object(home() / ".cursor" / "mcp.json") or {}))
        if client == "gemini":
            return _ours_in(servers_of(read_json_object(home() / ".gemini" / "settings.json") or {}))
    except Refused:
        return ["(config unreadable)"]
    return None


def _ours_in(servers):
    return [n for n, e in servers.items() if n in (USER_NAME, SIM_NAME) and is_ours(e)]


def cmd_clients(say):
    say(f"{'client':<16}{'on this machine':<18}{'sparephone registered':<24}how install works")
    for c, how in CLIENTS.items():
        here = "yes" if installed(c) else ("-" if c == "other" else "not found")
        names = registered_names(c)
        reg = "not checked" if names is None else (", ".join(names) or "no")
        say(f"{c:<16}{here:<18}{reg:<24}{how}")
    return OK


# ---------------------------------------------------------------- the server check

def handshake(argv, timeout=20, env=None):
    """Start the server with the registered command line, send initialize then tools/list over stdio, and say what came back.
    (ok, text)."""
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "sparephone-install-check", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    stdin = "".join(json.dumps(m) + "\n" for m in msgs)
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"could not run the server ({type(e).__name__}: {e})", None
    replies = {}
    for line in done.stdout.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if isinstance(m, dict) and "id" in m:
            replies[m["id"]] = m
    tools = (replies.get(2) or {}).get("result", {}).get("tools")
    if 1 in replies and isinstance(tools, list):
        return True, f"the server answered: {len(tools)} tools", done.returncode
    return False, f"the server did not answer (exit {done.returncode}): {(done.stderr or 'no output').strip()[-300:]}", done.returncode


def check(reg, say):
    """Run the registered command once. Returns 0, or 3 when the check failed. A simulated phone that is not running is
    not a failure of the install: the registration is right, and the user is told what to start."""
    ok, text, rc = handshake(reg["argv"])
    if ok:
        say(text)
        return OK
    if reg["sim"] and rc == 3:
        say(f"registered, but the simulated phone is not running yet. Start it (leave it running): "
            f"sparephone demo --keep-running --runtime {reg['runtime']}")
        return OK
    say(f"check failed: {text}")
    return CHECK_FAILED


# ---------------------------------------------------------------- command line

def parser():
    p = argparse.ArgumentParser(prog="sparephone mcp", add_help=False)
    p.add_argument("action", choices=("install", "uninstall", "clients"))
    p.add_argument("clients", nargs="*")
    p.add_argument("--sim", action="store_true")
    p.add_argument("--name")
    p.add_argument("--scope", choices=("user", "project"), default="user")
    p.add_argument("--print", dest="print_only", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    return p


class _Usage(Exception):
    pass


def parse(argv):
    p = parser()
    p.error = lambda msg: (_ for _ in ()).throw(_Usage(msg))
    return p.parse_args(argv)


def choose(detected, say, ask):
    say("Agent apps found on this machine:")
    for i, c in enumerate(detected, 1):
        say(f"  {i}. {c}   ({CLIENTS[c]})")
    answer = ask("Which? Numbers or names separated by spaces, 'all', or Enter for none: ").strip().lower()
    if not answer:
        return []
    if answer == "all":
        return list(detected)
    picked = []
    for tok in answer.replace(",", " ").split():
        c = detected[int(tok) - 1] if tok.isdigit() and 0 < int(tok) <= len(detected) else tok
        if c not in CLIENTS:
            raise _Usage(f"not a client: {tok}")
        picked.append(c)
    return picked


def main(argv=None, *, out=None, ask=input, resolver=resolve_command, isatty=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    out = out or sys.stdout

    def say(text=""):
        print(text, file=out, flush=True)

    if not argv or argv[0] in ("-h", "--help", "help") or any(a in ("-h", "--help") for a in argv):
        say(HELP)
        return OK
    try:
        a = parse(argv)
        if a.name is not None and not NAME_RE.match(a.name):
            raise _Usage("--name may use letters, digits, - and _ only")
        for c in a.clients:
            if c not in CLIENTS:
                raise _Usage(f"unknown client {c!r}; one of: {', '.join(CLIENTS)}")
    except _Usage as e:
        print(f"sparephone mcp: {e}\n\n{HELP}", file=sys.stderr)
        return USAGE_ERR
    if a.action == "clients":
        return cmd_clients(say)
    install = a.action == "install"
    name = a.name or (SIM_NAME if a.sim else USER_NAME)
    reg = {"name": name, "argv": [], "sim": a.sim, "runtime": None, "notes": []}     # uninstall needs no command
    if install:
        try:
            reg = build(a.sim, name, resolver=resolver)
        except Refused as e:
            print(f"sparephone mcp: {e}", file=sys.stderr)
            return NOTHING
    tty = sys.stdin.isatty() if isatty is None else isatty
    clients = list(a.clients)
    if not clients:
        detected = [c for c in CLIENTS if c != "other" and installed(c)]
        if not detected:
            say("No agent app found on this machine. Name one (sparephone mcp install claude-code) or print a block "
                "(sparephone mcp install other --print).")
            return NOTHING
        if a.yes:
            clients = detected
        elif not tty:
            say("No client named and no terminal to ask: name one, or pass --yes for all of: " + ", ".join(detected))
            return NOTHING
        else:
            try:
                clients = choose(detected, say, ask)
            except (_Usage, EOFError) as e:
                print(f"sparephone mcp: {e}", file=sys.stderr)
                return USAGE_ERR if isinstance(e, _Usage) else NOTHING
            if not clients:
                say("Nothing chosen.")
                return NOTHING
    if install:
        for line in reg["notes"]:
            say(line)
    needs_confirm = not (a.yes or a.dry_run or a.print_only) and any(c in WRITES for c in clients)
    if needs_confirm:
        if not tty:
            say("This changes an agent app's config. Add --yes to go ahead (or --dry-run to see the change first).")
            return NOTHING
        try:
            if ask(f"{'Register' if install else 'Remove'} {name} in {', '.join(clients)}? [y/N] ").strip().lower() not in ("y", "yes"):
                say("Declined; nothing changed.")
                return NOTHING
        except EOFError:
            return NOTHING
    results = []
    for c in clients:
        say(f"\n{c}:")
        ctx = Ctx(reg, a.scope, a.dry_run, lambda t: say("  " + t))
        try:
            if c not in ACTIONS or (install and a.print_only):
                if not install:
                    ctx.say("nothing was written for this client, so there is nothing to remove")
                    results.append("none")
                    continue
                results.append(print_only(ctx, c))
                continue
            results.append(ACTIONS[c][0 if install else 1](ctx))
        except Refused as e:
            ctx.say(f"refused: {e}")
            results.append("refused")
        except (OSError, subprocess.SubprocessError) as e:
            ctx.say(f"failed: {type(e).__name__}: {e}")
            results.append("failed")
    code = OK
    if "failed" in results:
        code = CHECK_FAILED
    elif "refused" in results or all(r == "none" for r in results):
        code = NOTHING
    if install and any(r in ("done", "already") for r in results) and not a.dry_run:
        if a.sim:
            say(f"\nStart the simulated phone (leave it running):  sparephone demo --keep-running --runtime {reg['runtime']}")
        say("\nChecking the server...")
        if check(reg, say) == CHECK_FAILED:
            code = CHECK_FAILED
        say("Restart the agent app so it picks the server up.")
    elif install and a.dry_run:
        say("\nDry run: nothing was written and the server was not started.")
    return code


if __name__ == "__main__":
    sys.exit(main())
