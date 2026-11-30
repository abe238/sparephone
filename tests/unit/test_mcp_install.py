"""sparephone mcp install | uninstall | clients. Every test runs against a temporary HOME with fake `claude` and `codex`
programs on PATH; the real configuration of the machine running the tests is never opened for writing (one test pins that)."""
import builtins
import io
import json
import pwd
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone import mcp_install as M, mcp_server  # noqa: E402

FAKE_CLAUDE = """#!{py}
import json, os, sys
home = os.environ["HOME"]
with open(os.path.join(home, "calls.log"), "a") as f:
    f.write(json.dumps(["claude"] + sys.argv[1:]) + "\\n")
path = os.path.join(home, ".claude.json")
data = json.load(open(path)) if os.path.exists(path) else {{}}
a = sys.argv[1:]
if a[:2] == ["mcp", "add"]:
    name = a[a.index("--scope") + 2]
    cmd = a[a.index("--") + 1:]
    data.setdefault("mcpServers", {{}})[name] = {{"type": "stdio", "command": cmd[0], "args": cmd[1:], "env": {{}}}}
elif a[:2] == ["mcp", "remove"]:
    data.get("mcpServers", {{}}).pop(a[2], None)
json.dump(data, open(path, "w"))
"""
FAKE_CODEX = """#!{py}
import json, os, re, sys
home = os.environ["HOME"]
with open(os.path.join(home, "calls.log"), "a") as f:
    f.write(json.dumps(["codex"] + sys.argv[1:]) + "\\n")
path = os.path.join(home, ".codex", "config.toml")
os.makedirs(os.path.dirname(path), exist_ok=True)
text = open(path).read() if os.path.exists(path) else ""
a = sys.argv[1:]
if a[:2] == ["mcp", "add"]:
    name, cmd = a[2], a[a.index("--") + 1:]
    text += f"\\n[mcp_servers.{{name}}]\\ncommand = {{json.dumps(cmd[0])}}\\nargs = {{json.dumps(cmd[1:])}}\\n"
elif a[:2] == ["mcp", "remove"]:
    text = re.sub(r"\\n?\\[mcp_servers\\.%s\\]\\n(?:[^\\[].*\\n)*" % re.escape(a[2]), "", text)
open(path, "w").write(text)
"""


class Sandbox(unittest.TestCase):
    """A temporary HOME, a bin folder with fake claude and codex, and no variable that could point at the real ones."""

    fakes = ("claude", "codex")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-", dir="/tmp")).resolve()
        self.home = self.tmp / "home"
        self.bin = self.tmp / "bin"
        self.work = self.tmp / "work"
        for d in (self.home, self.bin, self.work):
            d.mkdir()
        for name, body in (("claude", FAKE_CLAUDE), ("codex", FAKE_CODEX)):
            if name in self.fakes:
                f = self.bin / name
                f.write_text(body.format(py=sys.executable))
                f.chmod(0o755)
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
               "XDG_RUNTIME_DIR": str(self.tmp / "run")}
        self.patch = mock.patch.dict(os.environ, env, clear=False)
        self.patch.start()
        for var in ("CODEX_HOME", "SPAREPHONE_STATE", "SPAREPHONE_CONFIG", "SPAREPHONE_RUNTIME", "APPDATA"):
            os.environ.pop(var, None)
        self.cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(self.cleanup)
        self.argv = ["/fake/bin/sparephone-mcp"]
        self.resolver = lambda sim: (["/fake/bin/sparephone", "mcp"] if sim else list(self.argv), "test resolver")

    def cleanup(self):
        os.chdir(self.cwd)
        self.patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self, *argv, tty=False, answers=()):
        out = io.StringIO()
        answers = iter(answers)
        with mock.patch.object(M, "check", lambda reg, say: M.OK):
            rc = M.main(list(argv), out=out, resolver=self.resolver, isatty=tty, ask=lambda prompt: next(answers))
        return rc, out.getvalue()

    def calls(self):
        log = self.home / "calls.log"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    def desktop(self):
        return M.desktop_config_path()

    def baks(self, path):
        return sorted(path.parent.glob(path.name + ".bak-*"))


class TestDesktop(Sandbox):
    def test_creates_the_file_when_absent(self):
        rc, out = self.run_main("install", "claude-desktop", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.desktop().read_text()),
                         {"mcpServers": {"sparephone": {"command": "/fake/bin/sparephone-mcp", "args": []}}})
        self.assertTrue(str(self.desktop()).startswith(str(self.home)))
        self.assertEqual(self.baks(self.desktop()), [])

    def test_keeps_every_other_key_and_the_order_and_backs_up(self):
        self.desktop().parent.mkdir(parents=True)
        original = '{"zeta": 1, "mcpServers": {"b": {"command": "x"}, "a": {"command": "y", "env": {"K": "v"}}}, "alpha": [3, 1]}'
        self.desktop().write_text(original)
        rc, out = self.run_main("install", "claude-desktop", "--yes")
        self.assertEqual(rc, 0, out)
        data = json.loads(self.desktop().read_text())
        self.assertEqual(list(data), ["zeta", "mcpServers", "alpha"])
        self.assertEqual(list(data["mcpServers"]), ["b", "a", "sparephone"])
        self.assertEqual(data["mcpServers"]["a"], {"command": "y", "env": {"K": "v"}})
        self.assertEqual(data["alpha"], [3, 1])
        baks = self.baks(self.desktop())
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_text(), original)

    def test_second_install_changes_nothing_and_says_so(self):
        self.run_main("install", "claude-desktop", "--yes")
        first = self.desktop().read_bytes()
        rc, out = self.run_main("install", "claude-desktop", "--yes")
        self.assertEqual(rc, 0)
        self.assertIn("already registered", out)
        self.assertEqual(self.desktop().read_bytes(), first)
        self.assertEqual(self.baks(self.desktop()), [])

    def test_uninstall_removes_only_our_entry(self):
        self.desktop().parent.mkdir(parents=True)
        self.desktop().write_text(json.dumps({"mcpServers": {"other": {"command": "keep"}}, "k": 1}))
        self.run_main("install", "claude-desktop", "--yes")
        rc, out = self.run_main("uninstall", "claude-desktop", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.desktop().read_text()), {"mcpServers": {"other": {"command": "keep"}}, "k": 1})
        rc, out = self.run_main("uninstall", "claude-desktop", "--yes")
        self.assertEqual(rc, 1)                      # nothing left to remove

    def test_an_entry_we_did_not_write_is_never_replaced_or_removed(self):
        self.desktop().parent.mkdir(parents=True)
        mine = json.dumps({"mcpServers": {"sparephone": {"command": "/usr/bin/some-other-tool"}}})
        self.desktop().write_text(mine)
        for action in ("install", "uninstall"):
            rc, out = self.run_main(action, "claude-desktop", "--yes")
            self.assertEqual(rc, 1, out)
            self.assertIn("refused", out)
            self.assertEqual(self.desktop().read_text(), mine)
        self.assertEqual(self.baks(self.desktop()), [])

    def test_a_changed_command_of_ours_is_replaced(self):
        self.run_main("install", "claude-desktop", "--yes")
        self.argv = ["/new/place/sparephone-mcp"]
        rc, out = self.run_main("install", "claude-desktop", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.desktop().read_text())["mcpServers"]["sparephone"]["command"], "/new/place/sparephone-mcp")
        self.assertEqual(len(self.baks(self.desktop())), 1)

    def test_corrupt_file_is_refused_and_untouched(self):
        for bad in ('{"mcpServers": {', "[1, 2]", '{"mcpServers": []}'):
            self.desktop().parent.mkdir(parents=True, exist_ok=True)
            self.desktop().write_text(bad)
            rc, out = self.run_main("install", "claude-desktop", "--yes")
            self.assertEqual(rc, 1, bad)
            self.assertIn("not touching it", out)
            self.assertEqual(self.desktop().read_text(), bad)
            self.assertEqual(self.baks(self.desktop()), [])

    def test_dry_run_prints_a_diff_and_writes_nothing(self):
        self.desktop().parent.mkdir(parents=True)
        self.desktop().write_text('{"mcpServers": {}}')
        rc, out = self.run_main("install", "claude-desktop", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn('+      "command": "/fake/bin/sparephone-mcp"', out)
        self.assertEqual(self.desktop().read_text(), '{"mcpServers": {}}')
        self.assertEqual(self.baks(self.desktop()), [])

    def test_paths_per_platform(self):
        mac = M.desktop_config_path("darwin", {})
        self.assertEqual(mac, self.home / "Library/Application Support/Claude/claude_desktop_config.json")
        self.assertEqual(M.desktop_config_path("linux", {}), self.home / ".config/Claude/claude_desktop_config.json")
        self.assertEqual(M.desktop_config_path("win32", {"APPDATA": "C:\\Users\\u\\AppData\\Roaming"}),
                         Path("C:\\Users\\u\\AppData\\Roaming") / "Claude" / "claude_desktop_config.json")

    def test_asks_before_writing_without_yes(self):
        rc, out = self.run_main("install", "claude-desktop", tty=True, answers=["n"])
        self.assertEqual(rc, 1)
        self.assertFalse(self.desktop().exists())
        rc, out = self.run_main("install", "claude-desktop", tty=False)
        self.assertEqual(rc, 1)
        self.assertIn("--yes", out)
        self.assertFalse(self.desktop().exists())
        rc, out = self.run_main("install", "claude-desktop", tty=True, answers=["y"])
        self.assertEqual(rc, 0)
        self.assertTrue(self.desktop().exists())


class TestClaudeCode(Sandbox):
    def test_install_uses_claude_mcp_add_with_user_scope(self):
        rc, out = self.run_main("install", "claude-code", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls(), [["claude", "mcp", "add", "--scope", "user", "sparephone", "--", "/fake/bin/sparephone-mcp"]])

    def test_reinstall_is_idempotent(self):
        self.run_main("install", "claude-code", "--yes")
        rc, out = self.run_main("install", "claude-code", "--yes")
        self.assertEqual(rc, 0)
        self.assertIn("already registered", out)
        self.assertEqual(len(self.calls()), 1)

    def test_backup_of_claude_json_is_made_before_the_command_runs(self):
        (self.home / ".claude.json").write_text('{"keep": true}')
        self.run_main("install", "claude-code", "--yes")
        baks = self.baks(self.home / ".claude.json")
        self.assertEqual([b.read_text() for b in baks], ['{"keep": true}'])
        self.assertEqual(json.loads((self.home / ".claude.json").read_text())["keep"], True)

    def test_uninstall_removes_only_ours(self):
        self.run_main("install", "claude-code", "--yes")
        rc, out = self.run_main("uninstall", "claude-code", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls()[-1], ["claude", "mcp", "remove", "sparephone", "--scope", "user"])
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": {"sparephone": {"command": "/bin/other"}}}))
        n = len(self.calls())
        rc, out = self.run_main("uninstall", "claude-code", "--yes")
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.calls()), n)

    def test_dry_run_runs_nothing(self):
        rc, out = self.run_main("install", "claude-code", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("mcp add --scope user sparephone -- /fake/bin/sparephone-mcp", out)
        self.assertEqual(self.calls(), [])

    def test_project_scope(self):
        rc, out = self.run_main("install", "claude-code", "--scope", "project", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls()[0][3:5], ["--scope", "project"])


class TestClaudeCodeMissing(Sandbox):
    fakes = ()

    def test_missing_claude_is_said_plainly(self):
        with mock.patch.object(M.shutil, "which", return_value=None):
            rc, out = self.run_main("install", "claude-code", "--yes")
        self.assertEqual(rc, 1)
        self.assertIn("`claude` command is not installed", out)


class TestCodex(Sandbox):
    def test_install_reinstall_uninstall(self):
        rc, out = self.run_main("install", "codex", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls(), [["codex", "mcp", "add", "sparephone", "--", "/fake/bin/sparephone-mcp"]])
        rc, out = self.run_main("install", "codex", "--yes")
        self.assertIn("already registered", out)
        self.assertEqual(len(self.calls()), 1)
        rc, out = self.run_main("uninstall", "codex", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls()[-1], ["codex", "mcp", "remove", "sparephone"])
        self.assertNotIn("sparephone", (self.home / ".codex" / "config.toml").read_text())

    def test_corrupt_toml_is_refused_before_anything_runs(self):
        cfg = self.home / ".codex" / "config.toml"
        cfg.parent.mkdir()
        cfg.write_text("[mcp_servers.x\nbroken")
        rc, out = self.run_main("install", "codex", "--yes")
        self.assertEqual(rc, 1)
        self.assertIn("does not parse as TOML", out)
        self.assertEqual(cfg.read_text(), "[mcp_servers.x\nbroken")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.baks(cfg), [])

    def test_backup_before_the_command_and_other_servers_survive(self):
        cfg = self.home / ".codex" / "config.toml"
        cfg.parent.mkdir()
        cfg.write_text('model = "x"\n\n[mcp_servers.other]\ncommand = "o"\n')
        self.run_main("install", "codex", "--yes")
        self.assertEqual([b.read_text() for b in self.baks(cfg)], ['model = "x"\n\n[mcp_servers.other]\ncommand = "o"\n'])
        self.assertIn("[mcp_servers.other]", cfg.read_text())

    def test_codex_home_is_honored(self):
        os.environ["CODEX_HOME"] = str(self.tmp / "ch")
        self.assertEqual(M.codex_config_path(), self.tmp / "ch" / "config.toml")


class TestPrintOnly(Sandbox):
    def test_blocks_are_printed_and_no_file_is_written(self):
        before = sorted(p for p in self.tmp.rglob("*"))
        for client, key in (("cursor", "mcpServers"), ("vscode", "servers"), ("gemini", "mcpServers"), ("other", "mcpServers")):
            rc, out = self.run_main("install", client, "--yes")
            self.assertEqual(rc, 0, out)
            start = out.index("{")
            block = json.loads("\n".join(line[4:] for line in out[start - 4:].splitlines() if line.startswith("    ")))
            self.assertEqual(block[key]["sparephone"]["command"], "/fake/bin/sparephone-mcp")
            if client == "vscode":
                self.assertEqual(block[key]["sparephone"]["type"], "stdio")
        self.assertIn("GENERIC", out)
        self.assertEqual(sorted(p for p in self.tmp.rglob("*")), before)

    def test_print_flag_never_installs(self):
        rc, out = self.run_main("install", "claude-desktop", "claude-code", "codex", "--print")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.desktop().exists())
        self.assertEqual(self.calls(), [])
        self.assertIn("[mcp_servers.sparephone]", out)


class TestSelectionAndUsage(Sandbox):
    def test_no_client_with_yes_acts_on_every_detected_app(self):
        rc, out = self.run_main("install", "--yes")
        self.assertEqual(rc, 0, out)
        names = [c[0] for c in self.calls()]
        self.assertEqual(sorted(names), ["claude", "codex"])
        self.assertTrue(self.desktop().exists() or not M.installed("claude-desktop"))

    def test_no_client_asks_which(self):
        rc, out = self.run_main("install", tty=True, answers=["codex", "y"])
        self.assertEqual(rc, 0, out)
        self.assertEqual([c[0] for c in self.calls()], ["codex"])

    def test_nothing_found_exits_1(self):
        with mock.patch.object(M, "installed", return_value=False):
            rc, out = self.run_main("install", "--yes")
        self.assertEqual(rc, 1)

    def test_usage_errors_exit_2(self):
        for argv in (["install", "emacs"], ["install", "--name", "bad name"], ["install", "--scope", "world"], ["bogus"]):
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc = M.main(argv, out=io.StringIO())
            self.assertEqual(rc, 2, argv)

    def test_clients_lists_all_seven_and_registration(self):
        self.run_main("install", "claude-desktop", "--yes")
        rc, out = self.run_main("clients")
        self.assertEqual(rc, 0)
        for c in M.CLIENTS:
            self.assertIn(c, out)
        line = next(x for x in out.splitlines() if x.startswith("claude-desktop"))
        self.assertIn("sparephone", line[16:])

    def test_help_lists_install_uninstall_clients_first(self):
        rc, out = self.run_main("--help")
        self.assertEqual(rc, 0)
        usage = out.index("install"), out.index("uninstall"), out.index("clients")
        self.assertEqual(sorted(usage), list(usage))


class TestSim(Sandbox):
    def test_sim_registers_sparephone_sim_with_a_stable_runtime_folder(self):
        rc, out = self.run_main("install", "claude-desktop", "--sim", "--yes")
        self.assertEqual(rc, 0, out)
        entry = json.loads(self.desktop().read_text())["mcpServers"]["sparephone-sim"]
        self.assertEqual(entry["command"], "/fake/bin/sparephone")
        self.assertEqual(entry["args"][:3], ["mcp", "--sim", "--runtime"])
        runtime = entry["args"][3]
        self.assertTrue(runtime.startswith(str(self.home)))
        self.assertIn(f"sparephone demo --keep-running --runtime {runtime}", out)
        self.assertLessEqual(len(runtime + "/control.sock"), 100)
        again = M.sim_runtime_dir()
        self.assertEqual(str(again), runtime)           # the same folder every time

    def test_long_state_dir_falls_back_to_the_runtime_folder(self):
        os.environ["SPAREPHONE_STATE"] = str(self.tmp / ("x" * 90))
        self.assertEqual(M.sim_runtime_dir(), M.paths.runtime_dir() / "sim")


class TestResolve(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mir-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def exe(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    def test_venv_install_uses_the_console_script_beside_the_interpreter(self):
        py = self.exe(self.tmp / "venv/bin/python")
        script = self.exe(self.tmp / "venv/bin/sparephone-mcp")
        self.exe(self.tmp / "venv/bin/sparephone")
        pkg = self.tmp / "venv/lib/python3.13/site-packages/sparephone"
        pkg.mkdir(parents=True)
        argv, why = M.resolve_command(False, executable=py, package_dir=pkg, which=lambda n: None)
        self.assertEqual(argv, [str(script)])
        self.assertIn("next to the Python", why)
        argv, _ = M.resolve_command(True, executable=py, package_dir=pkg, which=lambda n: None)
        self.assertEqual(argv, [str(self.tmp / "venv/bin/sparephone"), "mcp"])

    def test_source_checkout_uses_its_own_launcher(self):
        launcher = self.exe(self.tmp / "clone/bin/sparephone")
        pkg = self.tmp / "clone/sparephone"
        pkg.mkdir(parents=True)
        argv, why = M.resolve_command(False, executable=self.tmp / "py", package_dir=pkg, which=lambda n: None)
        self.assertEqual(argv, [str(launcher), "mcp"])
        self.assertIn("source checkout", why)

    def test_falls_back_to_path_and_then_refuses(self):
        pkg = self.tmp / "site/sparephone"
        pkg.mkdir(parents=True)
        found = self.exe(self.tmp / "onpath/sparephone-mcp")
        argv, why = M.resolve_command(False, executable=self.tmp / "py", package_dir=pkg,
                                      which=lambda n: str(found) if n == "sparephone-mcp" else None)
        self.assertEqual(argv, [str(found)])
        self.assertIn("on PATH", why)
        with self.assertRaises(M.Refused):
            M.resolve_command(False, executable=self.tmp / "py", package_dir=pkg, which=lambda n: None)

    def test_the_resolved_path_is_always_absolute(self):
        argv, _ = M.resolve_command(False)
        self.assertTrue(os.path.isabs(argv[0]), argv)


class TestHandshake(unittest.TestCase):
    def env(self):
        e = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        return e

    def test_the_real_server_answers_with_its_tools(self):
        ok, text, rc = M.handshake([sys.executable, "-B", "-m", "sparephone.mcp_server"], env=self.env())
        self.assertTrue(ok, text)
        self.assertEqual(text, f"the server answered: {len(mcp_server.TOOLS)} tools")

    def test_a_dead_command_reports_the_error(self):
        ok, text, rc = M.handshake([sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(4)"], env=self.env())
        self.assertFalse(ok)
        self.assertIn("boom", text)
        ok, text, rc = M.handshake(["/nonexistent/sparephone-mcp"], env=self.env())
        self.assertFalse(ok)

    def test_check_exit_codes(self):
        out = io.StringIO()
        say = lambda t: print(t, file=out)
        good = {"argv": [sys.executable, "-B", "-m", "sparephone.mcp_server"], "sim": False, "runtime": None}
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(ROOT)}):
            self.assertEqual(M.check(good, say), 0)
            self.assertEqual(M.check(dict(good, argv=["/nonexistent/x"]), say), 3)
            sim = {"argv": [sys.executable, "-B", "-m", "sparephone.demo", "mcp", "--sim", "--runtime", "/tmp/sp-none-here"],
                   "sim": True, "runtime": "/tmp/sp-none-here"}
            self.assertEqual(M.check(sim, say), 0)
        self.assertIn("sparephone demo --keep-running --runtime /tmp/sp-none-here", out.getvalue())

    def test_sim_end_to_end_against_a_kept_running_demo(self):
        home = tempfile.mkdtemp(prefix="mih-", dir="/tmp")
        runtime = Path(home) / "rt"
        env = {k: v for k, v in os.environ.items() if not k.startswith("SPAREPHONE_")}
        env.update(HOME=home, PYTHONDONTWRITEBYTECODE="1", XDG_RUNTIME_DIR=home + "/xdg")
        proc = subprocess.Popen([sys.executable, "-B", "-m", "sparephone.demo", "demo", "--keep-running", "--runtime", str(runtime)],
                                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            for line in proc.stdout:
                if "Press Ctrl-C" in line:
                    break
            ok, text, rc = M.handshake([sys.executable, "-B", "-m", "sparephone.demo", "mcp", "--sim", "--runtime", str(runtime)],
                                       env=dict(env, PYTHONPATH=str(ROOT)))
            self.assertTrue(ok, text)
            proc.send_signal(signal.SIGINT)
            self.assertEqual(proc.wait(timeout=20), 0)
            self.assertTrue(runtime.is_dir())                              # the folder stays, so the registration stays valid
            self.assertEqual(sorted(os.listdir(runtime)), [])            # its socket and call file are gone
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
            shutil.rmtree(home, ignore_errors=True)


class TestCommandLine(unittest.TestCase):
    def test_mcp_help_shows_install_uninstall_clients_first(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
            done = subprocess.run([sys.executable, "-B", "-m", "sparephone.cli", "mcp", "--help"], capture_output=True, text=True,
                                  cwd=ROOT, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertTrue(lines[0].startswith("usage: sparephone mcp install"))
        body = [x.strip() for x in lines if x.strip().startswith(("install ", "uninstall ", "clients "))]
        self.assertEqual([x.split()[0] for x in body], ["install", "uninstall", "clients"])


class TestNothingOutsideTheTempHome(Sandbox):
    def test_the_whole_flow_opens_nothing_for_writing_outside_the_temp_dir(self):
        real = Path(pwd.getpwuid(os.getuid()).pw_dir)             # the account's home, not the temporary HOME
        self.assertNotEqual(real, self.home)
        real_files = [real / ".claude.json", real / ".codex" / "config.toml",
                      real / "Library/Application Support/Claude/claude_desktop_config.json",
                      real / ".config/Claude/claude_desktop_config.json"]
        stat_before = {p: (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in real_files}
        written = []
        real_open, real_os_open = io.open, os.open
        real_replace, real_copy2 = os.replace, shutil.copy2

        def watch(path):
            written.append(os.path.realpath(os.fspath(path)))

        def fake_open(file, mode="r", *a, **k):
            if isinstance(file, (str, bytes, os.PathLike)) and any(c in mode for c in "wax+"):
                watch(file)
            return real_open(file, mode, *a, **k)

        def fake_os_open(path, flags, *a, **k):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                watch(path)
            return real_os_open(path, flags, *a, **k)

        def fake_replace(src, dst, *a, **k):
            watch(dst)
            return real_replace(src, dst, *a, **k)

        def fake_copy2(src, dst, *a, **k):
            watch(dst)
            return real_copy2(src, dst, *a, **k)

        self.desktop().parent.mkdir(parents=True)
        self.desktop().write_text("{}")
        with mock.patch("io.open", fake_open), mock.patch("builtins.open", fake_open), mock.patch("os.open", fake_os_open), \
                mock.patch("os.replace", fake_replace), mock.patch("shutil.copy2", fake_copy2):
            for argv in (["install", "--yes"], ["install", "--sim", "--yes"], ["install", "cursor", "vscode", "gemini", "other"],
                         ["install", "claude-desktop", "--dry-run"], ["uninstall", "--yes"], ["uninstall", "--sim", "--yes"]):
                self.run_main(*argv)
        self.assertTrue(written, "the watcher saw no writes at all: it is not watching")
        outside = [w for w in written if not w.startswith(str(self.tmp))]
        self.assertEqual(outside, [])
        for p in real_files:
            self.assertEqual((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None, stat_before[p], p)


class TestDemoRuntimeFlag(unittest.TestCase):
    def test_runtime_needs_keep_running(self):
        from sparephone import demo
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(demo.main(["demo", "--runtime", "/tmp/x"]), 2)
        self.assertIn("--keep-running", err.getvalue())


if __name__ == "__main__":
    unittest.main()
