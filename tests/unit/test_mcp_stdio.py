"""The real MCP server as a subprocess over stdio, against a fake control socket that answers with
contract-shaped results (and against the simulated phone for the full session). Temp dirs only; HOME points at a
temp dir; no real service is ever reached."""
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import mcp_server  # noqa: E402

PY = sys.executable
CAPS = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}


def rpc(mid, method, params=None, **kw):
    msg = {"jsonrpc": "2.0", "id": mid, "method": method}
    if params is not None:
        msg["params"] = params
    return dict(msg, **kw)


def modern(mid, method, params=None):
    return rpc(mid, method, dict(params or {}, _meta=CAPS))


def tool(mid, name, args=None, **kw):
    return rpc(mid, "tools/call", {"name": name, "arguments": args or {}}, **kw)


def payload(reply):
    """The result object of a tools/call reply, read from the text content (pure JSON)."""
    return json.loads(reply["result"]["content"][0]["text"])


class FakeControl:
    """A control socket in a short temp dir. handler(op, args) returns a result dict (or raises to drop the
    connection). Every request is recorded in .calls."""

    def __init__(self, handler=None, simulated=False):
        self.dir = tempfile.mkdtemp(prefix="spm-", dir="/tmp")
        self.path = os.path.join(self.dir, "control.sock")
        self.simulated = simulated
        self.calls = []
        self.handler = handler or self.default
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(16)
        self.stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def default(self, op, args):
        if op == "status":
            return {"status": "ok", "link": {"simulated": self.simulated}, "call": None,
                    "recent_calls": [], "contacts": []}
        if op == "dial":
            return {"status": "ok", "call_id": args["call_id"], "event_seq": 7, "key_expires_s": 86400}
        if op == "wait_for_event":
            time.sleep(min(float(args.get("timeout", 30)), 6))
            return {"status": "ok", "event": None, "timed_out": True, "event_seq": 7}
        if op == "send_sms":
            return {"status": "ok", "sent": True, "request_id": args["request_id"]}
        if op == "read_sms":
            return {"status": "ok", "folder": "inbox", "messages": [], "bodies_included": False,
                    "masking_enabled": True}
        return {"status": "ok"}

    def _accept(self):
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            req = json.loads(buf)
            self.calls.append((req["op"], req["args"], time.monotonic()))
            res = self.handler(req["op"], req["args"])
            conn.sendall((json.dumps(res) + "\n").encode())
        except Exception:
            pass
        finally:
            conn.close()

    def ops(self):
        return [c[0] for c in self.calls]

    def close(self):
        self.stop = True
        self.sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)


_OWNED = []                 # every Proc made here, so a test that fails before finish() leaves nothing behind


def isolated_env(home, runtime=None):
    """The environment of a server under test. The runtime folder is ALWAYS pinned to a fresh empty one (or the
    fake's): on a Mac the default runtime is /tmp/sparephone-<uid> and ignores HOME, so a server that wrongly fell
    back to real mode would otherwise reach the owner's live service."""
    run = os.path.join(home, "run")
    os.makedirs(run, mode=0o700, exist_ok=True)
    return {"PATH": os.environ["PATH"], "HOME": home, "SPAREPHONE_RUNTIME": runtime or run,
            "XDG_RUNTIME_DIR": run}


def tearDownModule():
    for proc in _OWNED:
        if proc.p.poll() is None:
            stop_gently(proc.p)             # SIGTERM first: a session that owns a simulated phone removes it
            proc.p.wait()
        shutil.rmtree(proc.home, ignore_errors=True)


class Proc:
    """The server under test: lines in, lines out, with a reader thread so a test can wait for a reply."""

    def __init__(self, args=(), runtime=None, home=None, env=None):
        self.home = home or tempfile.mkdtemp(prefix="spm-home-")
        _OWNED.append(self)
        self.env = isolated_env(self.home, runtime)
        self.env.update(env or {})
        e = self.env
        self.p = subprocess.Popen([PY, "-B", "-m", "sparephone.mcp_server", *args], cwd=ROOT, env=e,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.lines, self.raw = queue.Queue(), []
        threading.Thread(target=self._read, daemon=True).start()
        self.err = []
        threading.Thread(target=lambda: self.err.append(self.p.stderr.read()), daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            self.raw.append(line)
            self.lines.put(line)

    def send(self, *msgs):
        try:
            for m in msgs:
                self.p.stdin.write((m if isinstance(m, str) else json.dumps(m)).encode() + b"\n")
            self.p.stdin.flush()
        except OSError:                      # the server already exited (a refusal at startup)
            pass

    def get(self, timeout=20):
        try:
            return json.loads(self.lines.get(timeout=timeout))
        except queue.Empty:
            raise AssertionError(f"no reply within {timeout} s") from None

    def call(self, msg, timeout=20):
        self.send(msg)
        return self.get(timeout)

    def finish(self, timeout=30):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            rc = self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop_gently(self.p)
            rc = None
        time.sleep(0.05)
        shutil.rmtree(self.home, ignore_errors=True)
        return rc

    def init(self, version="2025-11-25"):
        r = self.call(rpc(1, "initialize", {"protocolVersion": version}))
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return r


def run_to_exit(args, timeout=15):
    """(rc or None, stdout, stderr): None for rc when the process had to be killed because it kept waiting."""
    home = tempfile.mkdtemp(prefix="spm-home-")
    try:
        p = subprocess.Popen([PY, "-B", "-m", "sparephone.mcp_server", *args], cwd=ROOT, env=isolated_env(home),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = p.communicate(timeout=timeout)   # stdin stays open: a server that reads it never returns
            rc = p.returncode
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = p.communicate()
            rc = None
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return rc, out.decode(), err.decode()


def world_dir(pid):
    """The simulated world's root folder (/tmp/sp-XXXX) that process `pid` has open (read from /proc on Linux, from lsof on macOS). Other
    test runs make their own /tmp/sp-* folders at the same time, so a before/after listing of /tmp proves nothing."""
    names = []
    fd_dir = f"/proc/{pid}/fd"
    if os.path.isdir(fd_dir):                        # Linux: no lsof needed (it is often not installed)
        inodes = set()
        for entry in os.listdir(fd_dir) + ["../cwd"]:
            try:
                target = os.readlink(os.path.join(fd_dir, entry))
            except OSError:
                continue
            names.append(target)
            m = re.match(r"socket:\[(\d+)\]", target)      # Linux shows a Unix socket as an inode, not a path
            if m:
                inodes.add(m.group(1))
        try:
            with open("/proc/net/unix") as f:               # Num RefCount Protocol Flags Type St Inode Path
                for line in f:
                    cols = line.split()
                    if len(cols) >= 8 and cols[6] in inodes:
                        names.append(cols[7])
        except OSError:
            pass
    else:                                            # macOS
        out = subprocess.run(["lsof", "-p", str(pid), "-Fn"], capture_output=True, text=True).stdout
        names = [line[1:] for line in out.splitlines() if line.startswith("n")]
    for name in names:
        m = re.match(r"(?:/private)?(/tmp/sp-[^/]+)", name)
        if m:
            return m.group(1)
    return None


def stop_gently(proc, wait_s=10):
    """End a server the way a client would (SIGTERM, so it removes its own simulated phone) and only kill it
    if that fails. A test that failed half way used to go straight to kill, which left the phone's /tmp/sp-*
    folder behind on every failure."""
    if proc.poll() is None:
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=wait_s)
        except Exception:
            pass
    if proc.poll() is None:
        proc.kill()


class TestArguments(unittest.TestCase):
    """Item 1: one parser for both entry points; flags are never ignored."""

    def test_help_and_version_print_and_exit_without_reading_stdin(self):
        for flag in ("--help", "--version"):
            rc, out, err = run_to_exit([flag])
            self.assertEqual(rc, 0, f"{flag} must exit 0 without waiting for stdin (rc {rc}, stderr {err[:200]})")
            self.assertTrue(out.strip(), flag)
            self.assertNotIn('"jsonrpc"', out)

    def test_unknown_arguments_are_an_error_with_nothing_on_stdout(self):
        for args in (["--bogus"], ["extra"], ["--sim", "--runtimee", "x"], ["--runtime", "/tmp"]):
            rc, out, err = run_to_exit(args)
            self.assertEqual((rc, out), (2, ""), args)
            self.assertTrue(err.strip(), args)

    def test_an_empty_runtime_is_refused_not_a_private_simulator(self):
        for args in (["--sim", "--runtime", ""], ["--sim", "--runtime="]):
            rc, out, err = run_to_exit(args, timeout=6)
            self.assertEqual((rc, out), (2, ""), f"{args}: stderr {err[:200]}")
            self.assertTrue(err.strip(), args)

    def test_sparephone_mcp_and_the_console_script_are_one_parser(self):
        """`sparephone mcp ...` goes through the same parser as `sparephone-mcp ...`: same help, same refusals."""
        home = tempfile.mkdtemp(prefix="spm-home-")
        self.addCleanup(shutil.rmtree, home, True)

        def via_cli(*args):
            r = subprocess.run([PY, "-B", "-c", "import sys; from sparephone.cli import main; sys.exit(main(sys.argv[1:]))",
                                "mcp", *args], cwd=ROOT, env=isolated_env(home), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout, r.stderr
        rc, out, _ = via_cli("--help")
        _, server_out, _ = run_to_exit(["--help"])
        self.assertEqual((rc, out), (0, server_out))
        for args in (["--bogus"], ["--sim", "--runtime", ""], ["--runtime", "/tmp"]):
            rc, out, err = via_cli(*args)
            self.assertEqual((rc, out), (2, ""), args)
            self.assertTrue(err.strip(), args)

    def test_the_console_script_line_reaches_the_parser(self):
        """pyproject maps sparephone-mcp to mcp_server:main, so main(None) must parse sys.argv itself."""
        self.assertIn('sparephone-mcp = "sparephone.mcp_server:main"', (ROOT / "pyproject.toml").read_text())
        import inspect
        self.assertEqual(list(inspect.signature(mcp_server.main).parameters)[0], "argv")

    def test_sim_with_a_runtime_that_is_not_simulated_never_reaches_the_service(self):
        """The serious one: sparephone-mcp --sim --runtime DIR used to ignore both flags and place a real call."""
        fake = FakeControl(simulated=False)
        try:
            proc = Proc(["--sim", "--runtime", fake.dir])
            proc.send(rpc(1, "initialize", {}), tool(2, "phone_dial", {"call_id": "x1"}))
            rc = proc.finish()
            self.assertEqual(rc, 2, b"".join(proc.err).decode())
            self.assertNotIn("dial", fake.ops())
            self.assertEqual(b"".join(proc.raw), b"")
        finally:
            fake.close()

    def test_every_call_checks_the_service_is_still_simulated(self):
        fake = FakeControl(simulated=True)
        try:
            proc = Proc(["--sim", "--runtime", fake.dir])
            proc.init()
            ok = payload(proc.call(tool(2, "phone_status")))
            self.assertEqual(ok["status"], "ok")
            fake.simulated = False                       # the service behind the socket changes under us
            r = proc.call(tool(3, "phone_dial", {"call_id": "x2"}))
            res = payload(r)
            self.assertEqual((res.get("status"), res.get("rule")), ("unavailable", "not_simulated"))
            self.assertTrue(r["result"]["isError"])
            self.assertNotIn("dial", fake.ops())
            res = payload(proc.call(tool(4, "phone_status")))
            self.assertEqual(res.get("rule"), "not_simulated")
            self.assertEqual(proc.finish(), 0)
        finally:
            fake.close()

    def test_real_mode_says_so_when_the_service_is_simulated(self):
        fake = FakeControl(simulated=True)
        try:
            proc = Proc([], runtime=fake.dir)
            proc.init()
            res = payload(proc.call(tool(2, "phone_status")))
            self.assertIs(res["simulated"], True)
            self.assertIn("SIMULATED", res["detail"])
            proc.finish()
        finally:
            fake.close()


class TestLauncher(unittest.TestCase):
    def test_sparephone_mcp_through_the_launcher_serves_pure_json_when_the_service_is_down(self):
        with tempfile.TemporaryDirectory() as d:
            msgs = [rpc(1, "initialize", {}), {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    tool(2, "phone_status")]
            p = subprocess.run([str(ROOT / "bin" / "sparephone"), "mcp"], text=True, timeout=30,
                               env={"SPAREPHONE_RUNTIME": d, "HOME": d, "PATH": os.environ["PATH"]},
                               input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            lines = p.stdout.splitlines()
            self.assertEqual(len(lines), 2, p.stderr)
            res = json.loads(json.loads(lines[1])["result"]["content"][0]["text"])
            self.assertEqual((res["status"], res["retry"]), ("unavailable", "wait"))


class TestProtocol(unittest.TestCase):
    def setUp(self):
        self.fake = FakeControl()
        self.addCleanup(self.fake.close)

    def proc(self, *args):
        p = Proc(list(args), runtime=self.fake.dir)
        self.addCleanup(p.finish)
        return p

    def test_initialize_with_each_supported_legacy_version(self):
        for v in mcp_server.LEGACY_PROTOCOLS:
            p = self.proc()
            r = p.call(rpc(1, "initialize", {"protocolVersion": v}))
            self.assertEqual(r["result"]["protocolVersion"], v)
            self.assertIn("tools", r["result"]["capabilities"])
            p.finish()

    def test_modern_version_needs_no_initialize_and_discovers(self):
        p = self.proc()
        r = p.call(modern(1, "server/discover"))
        self.assertEqual(r["result"]["resultType"], "complete")
        self.assertIn("2026-07-28", r["result"]["supportedVersions"])
        r = p.call(modern(2, "tools/list"))
        self.assertEqual(len(r["result"]["tools"]), 8)
        r = p.call(modern(3, "tools/call", {"name": "phone_status", "arguments": {}}))
        self.assertEqual((r["result"]["resultType"], r["result"]["isError"]), ("complete", False))
        self.assertEqual(r["result"]["structuredContent"], payload(r))
        bad = dict(modern(4, "ping"))
        bad["params"]["_meta"] = {"io.modelcontextprotocol/protocolVersion": "1900-01-01",
                                  "io.modelcontextprotocol/clientCapabilities": {}}
        err = p.call(bad)["error"]
        self.assertEqual(err["code"], -32022)
        self.assertEqual(err["data"]["requested"], "1900-01-01")
        self.assertIn("2026-07-28", err["data"]["supported"])

    def test_requests_before_initialize_are_rejected_but_ping_is_answered(self):
        p = self.proc()
        self.assertEqual(p.call(rpc(1, "tools/list"))["error"]["code"], -32600)
        self.assertEqual(p.call(tool(2, "phone_dial", {"call_id": "a"}))["error"]["code"], -32600)
        self.assertEqual(p.call(rpc(3, "ping"))["result"], {})
        self.assertNotIn("dial", self.fake.ops())

    def test_tools_list_has_eight_tools_annotations_and_valid_schemas(self):
        for v in ("2025-03-26", "2025-06-18", "2025-11-25"):
            p = self.proc()
            p.init(v)
            tools = p.call(rpc(2, "tools/list"))["result"]["tools"]
            self.assertEqual([t["name"] for t in tools], [
                "phone_status", "phone_dial", "phone_answer", "phone_hangup", "phone_send_dtmf",
                "phone_send_sms", "phone_read_sms", "phone_wait_for_event"])
            for t in tools:
                self.assertIn("annotations", t, (v, t["name"]))
                self.assertEqual(t["inputSchema"]["additionalProperties"], False)
                self.assertEqual("outputSchema" in t, v >= "2025-06-18", (v, t["name"]))
            p.finish()
        p = self.proc()
        p.init("2024-11-05")
        tools = p.call(rpc(2, "tools/list"))["result"]["tools"]
        self.assertTrue(all("annotations" not in t and "outputSchema" not in t for t in tools))

    def test_batches_only_where_the_revision_allows_them(self):
        p = self.proc()
        p.init("2025-03-26")
        p.send([rpc(5, "ping"), {"jsonrpc": "2.0", "method": "notifications/x"}, rpc(6, "tools/list")])
        out = p.get()
        self.assertIsInstance(out, list)
        self.assertEqual(sorted(r["id"] for r in out), [5, 6])
        p.send([])
        self.assertEqual(p.get()["error"]["code"], -32600)
        p.finish()
        for v in ("2025-06-18", "2025-11-25"):
            p = self.proc()
            p.init(v)
            p.send([rpc(5, "ping")])
            err = p.get()
            self.assertEqual(err["error"]["code"], -32600, v)
            self.assertIsNone(err["id"])
            p.finish()

    def test_a_long_wait_does_not_delay_a_hangup_or_a_ping(self):
        p = self.proc()
        p.init()
        t0 = time.monotonic()
        p.send(tool(10, "phone_wait_for_event", {"timeout": 5}))
        time.sleep(1.0)
        p.send(tool(11, "phone_hangup", {}), rpc(12, "ping"))
        seen = {}
        for _ in range(2):
            r = p.get(timeout=4)
            seen[r["id"]] = time.monotonic() - t0
        self.assertEqual(set(seen), {11, 12})
        self.assertLess(max(seen.values()), 3.0, seen)
        r = p.get(timeout=10)
        self.assertEqual(r["id"], 10)
        self.assertGreaterEqual(time.monotonic() - t0, 4.8)
        res = payload(r)
        self.assertEqual((res["status"], res["event"], res["timed_out"]), ("ok", None, True))
        self.assertFalse(r["result"]["isError"])

    def test_stdout_is_json_rpc_only_whatever_arrives(self):
        p = self.proc()
        p.send("not json at all", "[1, 2", '{"jsonrpc": "2.0"}', "42", "[]", "", rpc(1, "initialize", {}))
        p.send(rpc(2, "tools/list"), tool(3, "phone_status"), tool(4, "nope"), rpc(5, "bogus/method"),
               {"jsonrpc": "2.0", "id": True, "method": "ping"}, tool(6, "phone_dial", {"call_id": ""}))
        p.finish()
        lines = b"".join(p.raw).decode().splitlines()
        self.assertGreaterEqual(len(lines), 8)
        for line in lines:
            msg = json.loads(line)
            self.assertEqual(msg["jsonrpc"], "2.0", line)
            self.assertTrue("result" in msg or "error" in msg, line)


class TestArgumentsAreChecked(unittest.TestCase):
    def test_malformed_arguments_are_refused_by_name_before_the_service_is_called(self):
        fake = FakeControl()
        try:
            p = Proc([], runtime=fake.dir)
            p.init()
            cases = [("phone_read_sms", {"include_body": "false"}, "include_body"),
                     ("phone_read_sms", {"count": 0}, "count"),
                     ("phone_read_sms", {"folder": "spam"}, "folder"),
                     ("phone_dial", {"call_id": ""}, "call_id"),
                     ("phone_dial", {"call_id": "x" * 65}, "call_id"),
                     ("phone_dial", {}, "call_id"),
                     ("phone_dial", {"call_id": "a", "extra": 1}, "extra"),
                     ("phone_send_dtmf", {"digits": "12\n"}, "digits"),
                     ("phone_send_dtmf", {"digits": "1" * 33}, "digits"),
                     ("phone_wait_for_event", {"types": ["call.nonsense"]}, "types[0]"),
                     ("phone_wait_for_event", {"timeout": 51}, "timeout"),
                     ("phone_wait_for_event", {"since": "7"}, "since"),
                     ("phone_send_sms", {"text": "hi", "request_id": 5}, "request_id")]
            for i, (name, args, field) in enumerate(cases, 10):
                r = p.call(tool(i, name, args))
                res = payload(r)
                self.assertEqual(res["status"], "invalid_argument", (name, args))
                self.assertEqual(res.get("argument"), field, (name, args))
                self.assertIn(field, res["detail"])
                self.assertTrue(r["result"]["isError"])
            self.assertEqual(fake.ops(), [])
            p.finish()
        finally:
            fake.close()


class TestSimulatedSession(unittest.TestCase):
    """--sim alone owns a private simulated phone; nothing is left behind. Real SimWorld, real service."""

    def test_full_session_then_clean_exit(self):
        p = Proc(["--sim"])
        try:
            p.init()
            st = p.call(tool(2, "phone_status"))
            self.assertIs((payload(st).get("link") or {}).get("simulated"), True)
            world = world_dir(p.p.pid)
            self.assertTrue(world and os.path.isdir(world), "the session owns a private simulated phone")
            dial = payload(p.call(tool(3, "phone_dial", {"to": "owner", "call_id": "sess-1"})))
            self.assertEqual(dial["status"], "ok", dial)
            w = payload(p.call(tool(4, "phone_wait_for_event", {"types": ["call.active", "call.ended"],
                                                                    "timeout": 20})))
            self.assertEqual(w["status"], "ok", w)
            self.assertEqual(w["event"]["type"], "call.active", w)
            hang = payload(p.call(tool(5, "phone_hangup", {})))
            self.assertEqual(hang["status"], "ok", hang)
            for name, res in (("phone_status", payload(st)), ("phone_dial", dial), ("phone_wait_for_event", w),
                              ("phone_hangup", hang)):
                self.assertIsNone(mcp_server.validate(mcp_server.BY_NAME[name]["outputSchema"], res), (name, res))
            stored = payload(p.call(tool(6, "phone_dial", {"to": "owner", "call_id": "sess-1"})))     # the repeated key
            self.assertEqual(stored["status"], "duplicate", stored)
            self.assertIsNone(mcp_server.validate(mcp_server.BY_NAME["phone_dial"]["outputSchema"], stored), stored)
            self.assertEqual(p.finish(), 0, b"".join(p.err).decode())
            self.assertFalse(os.path.exists(world), "the private phone's folder is removed when stdin closes")
            lines = b"".join(p.raw).decode().splitlines()          # nothing but JSON-RPC, simulator included
            self.assertEqual(len(lines), 6, lines)
            for line in lines:
                self.assertEqual(json.loads(line)["jsonrpc"], "2.0")
        finally:
            stop_gently(p.p)

    def test_a_signal_stops_the_session_and_removes_its_phone(self):
        p = Proc(["--sim"])
        try:
            p.init()
            payload(p.call(tool(2, "phone_status")))
            world = world_dir(p.p.pid)
            self.assertTrue(world and os.path.isdir(world))
            p.p.send_signal(signal.SIGTERM)
            self.assertEqual(p.p.wait(timeout=20), 128 + signal.SIGTERM)
            self.assertFalse(os.path.exists(world))
        finally:
            stop_gently(p.p)
            p.finish()


class TestTheHarnessIsolatesTheRuntime(unittest.TestCase):
    def test_no_server_under_test_can_reach_a_real_runtime_folder(self):
        proc = Proc(["--help"])
        try:
            run = proc.env.get("SPAREPHONE_RUNTIME")
            self.assertTrue(run and run.startswith(proc.home), "the runtime folder is pinned inside the temp home")
            self.assertEqual(os.listdir(run), [], "and it is empty, so there is no control.sock to reach")
            self.assertEqual(proc.env.get("XDG_RUNTIME_DIR"), run)
        finally:
            proc.finish()


if __name__ == "__main__":
    unittest.main()
