"""The short command line: help everywhere, removed forms, exit codes, generated ids, launcher names.

Real service and socket through the simulated world where a service is needed; temp dirs only (HOME is a temp dir)."""
import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import backend_sim as B, cli, client, commands, demo, statuspage  # noqa: E402

HELP_CASES = ["call", "answer", "hangup", "keys", "text", "texts", "wait", "status", "page", "talk", "voice", "web", "debug", "paths",
              "mcp", "demo", "voicemail", "setup", "doctor", "test-call", "start", "stop", "config", "config init", "mac", "mac check",
              "audio", "audio flush"]
SOCKET_CMDS = ["call", "answer", "hangup", "keys 12", "text hi", "texts", "wait", "status"]


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def clean_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPAREPHONE_")}
    env.update(HOME=home, XDG_RUNTIME_DIR=str(Path(home) / "run"), PYTHONDONTWRITEBYTECODE="1",
               MAC_PHONE_PYTHON=str(Path(home) / "no-such-python"))
    return env


class TestHelpEverywhere(unittest.TestCase):
    def test_every_command_answers_help_with_exit_0_and_touches_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            for case in HELP_CASES:
                with self.subTest(case):
                    done = subprocess.run([str(ROOT / "bin" / "sparephone"), *case.split(), "--help"], capture_output=True,
                                          text=True, env=clean_env(home), cwd=ROOT, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn("sparephone " + case.split()[0], done.stdout)
            self.assertEqual(sorted(os.listdir(home)), [])         # no config, state or socket was created

    def test_help_does_not_look_at_the_system_the_config_or_the_socket(self):
        class Boom:
            def __getattr__(self, name):
                raise AssertionError(f"help touched system.{name}")
        for case in HELP_CASES:
            with self.subTest(case), mock.patch.object(client, "request", side_effect=AssertionError("socket")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main([*case.split(), "-h"], system=Boom())
                self.assertEqual(rc, 0)

    def test_help_works_in_a_pip_install_for_commands_that_need_a_clone(self):
        with mock.patch.object(commands, "in_checkout", return_value=False):
            for case in ("setup", "doctor", "test-call", "start", "stop", "mac", "mac check"):
                with self.subTest(case):
                    rc, out, err = run_cli(*case.split(), "--help")
                    self.assertEqual(rc, 0, err)
                    self.assertIn("usage: sparephone", out)
            rc, out, err = run_cli("setup")
            self.assertEqual(rc, 2)                                 # without --help it still says it needs the clone
            self.assertIn("pip-installed", err)

    def test_the_main_help_has_three_groups_and_the_exit_table(self):
        rc, out, _ = run_cli("--help")
        self.assertEqual(rc, 0)
        for heading in ("Try it", "Use the phone", "Set up and run"):
            self.assertIn(heading, out)
        self.assertLess(out.index("Try it"), out.index("Use the phone"))
        self.assertLess(out.index("Use the phone"), out.index("Set up and run"))
        self.assertIn("exit codes:", out)
        self.assertIn("  4  the outcome is unknown", out)
        for word in ("ctl", "phonectl"):
            self.assertNotIn(word, out)

    def test_unknown_flags_are_an_error_not_ignored(self):
        for case in SOCKET_CMDS + ["audio flush", "paths", "web", "setup", "doctor", "test-call"]:
            with self.subTest(case), mock.patch.object(client, "request", side_effect=AssertionError("socket")):
                rc, _, _ = run_cli(*case.split(), "--nonsense")
                self.assertEqual(rc, 2)

    def test_status_json_flag_is_honored_and_paths_help_is_help(self):
        rc, out, _ = run_cli("paths", "--help")
        self.assertIn("usage: sparephone paths", out)
        with mock.patch.object(client, "request", return_value={"status": "ok", "event_seq": 3}):
            rc, out, _ = run_cli("status", "--json")
        self.assertEqual((rc, json.loads(out)["event_seq"]), (0, 3))


class TestRemovedCommands(unittest.TestCase):
    CASES = [("ctl",), ("ctl", "status"), ("ctl", "dial", "owner", "--call-id", "x"), ("ctl", "sms-send", "hi"),
             ("ctl", "sms-read"), ("ctl", "dtmf", "1"), ("ctl", "flush"), ("ctl", "init-config"), ("ctl", "wait"),
             ("test",), ("check",), ("gates", "G1=pass", "G2=pass"), ("mac", "ctl", "status")]
    NEW = {"dial": "sparephone call", "sms-send": "sparephone text", "sms-read": "sparephone texts", "dtmf": "sparephone keys",
           "flush": "sparephone audio flush", "init-config": "sparephone config init", "test": "sparephone test-call",
           "check": "sparephone mac check", "gates": "sparephone mac gates"}

    def test_each_removed_form_prints_one_line_naming_the_new_command_and_exits_2(self):
        for argv in self.CASES:
            with self.subTest(argv), mock.patch.object(client, "request", side_effect=AssertionError("socket")):
                rc, out, err = run_cli(*argv)
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertEqual(len(err.strip().splitlines()), 1, err)
                self.assertRegex(err, r"was removed: use (bin/)?sparephone")
                for old, new in self.NEW.items():
                    if old in argv:
                        self.assertIn(new, err)

    def test_the_old_launchers_are_gone(self):
        self.assertFalse((ROOT / "bin" / "phonectl").exists())
        self.assertFalse((ROOT / "sparephone" / "phonectl.py").exists())

    def test_mac_kit_ctl_prints_the_pointer_without_the_probe_python(self):
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([str(ROOT / "bin" / "mac-phone"), "ctl", "status"], capture_output=True, text=True,
                                  env=clean_env(home), timeout=60)
        self.assertEqual(done.returncode, 2)
        self.assertIn("was removed: use bin/sparephone", done.stderr)
        self.assertNotIn("probe's Python", done.stderr)


class FakeRequests:
    """Stands in for client.request: records the ops, and what had been printed to stderr when each one went out."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, op, args=None, path=None, timeout=60.0):
        self.calls.append((op, args, sys.stderr.getvalue() if isinstance(sys.stderr, io.StringIO) else None))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def with_fake(*replies):
    fake = FakeRequests(*replies)
    return fake, mock.patch.object(client, "request", fake)


class TestIdsAndExitCodes(unittest.TestCase):
    def test_a_generated_id_is_printed_before_the_request_goes_out(self):
        for argv, op in ((("call",), "dial"), (("text", "hello"), "send_sms"), (("call", "pharmacy"), "dial")):
            with self.subTest(argv):
                fake, patch = with_fake({"status": "ok", "call_id": "x", "request_id": "x"})
                with patch:
                    rc, out, err = run_cli(*argv)
                self.assertEqual(rc, 0)
                sent_op, args, stderr_then = fake.calls[-1]
                self.assertEqual(sent_op, op)
                key = args.get("call_id") or args.get("request_id")
                self.assertRegex(key, r"^k-[0-9a-f]{16}$")
                # the request went out, and at that moment the id and the repeat command were already on stderr
                self.assertIsNotNone(stderr_then)
                self.assertIn(f"id: {key}", stderr_then)
                self.assertIn(f"--id {key}", stderr_then)

    def test_an_explicit_id_is_used_and_nothing_is_announced(self):
        fake, patch = with_fake({"status": "ok"})
        with patch:
            rc, out, err = run_cli("text", "pharmacy", "hi there", "--id", "mine-1")
        self.assertEqual(fake.calls[0][1], {"to": "pharmacy", "text": "hi there", "request_id": "mine-1"})
        self.assertNotIn("id:", err)

    def test_text_with_one_word_goes_to_the_owner_and_three_words_are_a_usage_error(self):
        fake, patch = with_fake({"status": "ok"})
        with patch:
            run_cli("text", "late", "--id", "a")
            self.assertEqual(fake.calls[0][1]["to"], "owner")
            rc, _, err = run_cli("text", "a", "b", "c", "--id", "a")
        self.assertEqual(rc, 2)
        self.assertEqual(len(fake.calls), 1)

    def test_exit_code_table(self):
        table = [({"status": "ok"}, 0),
                 ({"status": "duplicate", "stored": {"status": "ok"}}, 0),
                 ({"status": "duplicate", "stored": {"status": "unknown"}}, 4),
                 ({"status": "duplicate", "stored": {"status": "not_sent"}}, 5),
                 ({"status": "duplicate"}, 4),
                 ({"status": "blocked_by_policy", "rule": "not_allowlisted"}, 1), ({"status": "rate_limited"}, 1),
                 ({"status": "invalid_argument"}, 1), ({"status": "unknown"}, 4), ({"status": "timeout"}, 4),
                 ({"status": "not_sent"}, 5), ({"status": "error"}, 5), ({"status": "unavailable"}, 5),
                 ({"status": "busy"}, 5), ({"status": "something_new"}, 5)]
        for res, want in table:
            with self.subTest(res):
                fake, patch = with_fake(res)
                with patch:
                    rc, _, _ = run_cli("text", "hi", "--id", "t1")
                self.assertEqual(rc, want)

    def test_transport_failures(self):
        down = client.ConnectFailed("sparephoned not reachable: No such file or directory")
        lost = client.ReplyLost("connection closed before a reply")
        for argv, exc, want in ((("text", "hi", "--id", "a"), down, 3), (("text", "hi", "--id", "a"), lost, 4),
                                (("call", "--id", "a"), lost, 4), (("status", "--json"), down, 3), (("texts",), lost, 3)):
            with self.subTest(argv=argv, exc=str(exc)):
                fake, patch = with_fake(exc)
                with patch:
                    rc, out, err = run_cli(*argv)
                self.assertEqual(rc, want)
        fake, patch = with_fake(lost)
        with patch:
            rc, out, err = run_cli("text", "hi", "--id", "a", "--json")
        res = json.loads(out)
        self.assertEqual((res["status"], res["retry"]), ("unknown", "inspect"))      # a lost reply may have been acted on

    def test_a_failure_says_what_to_do_next_from_the_retry_field(self):
        for retry, words in (("never", "Do not retry"), ("new_id", "new id"), ("same_id", "run your command again with --id"),
                             ("inspect", "It may have happened"), ("wait", "Try again in about 30 s")):
            with self.subTest(retry):
                fake, patch = with_fake({"status": "unknown", "retry": retry, "retry_after_s": 30, "detail": "A plain sentence."})
                with patch:
                    rc, out, err = run_cli("text", "hi", "--id", "key1")
                self.assertIn(words, err)
                self.assertIn("A plain sentence.", err)
        self.assertIn("--id key1", run_text_failure("same_id"))

    def test_json_output_parses_for_every_socket_command(self):
        for argv in (["call"], ["answer"], ["hangup"], ["keys", "1"], ["text", "hi"], ["texts"], ["wait"], ["status"]):
            with self.subTest(argv):
                fake, patch = with_fake({"status": "ok", "event": None, "timed_out": True, "event_seq": 4, "messages": []})
                with patch:
                    rc, out, err = run_cli(*argv, "--json")
                self.assertIsInstance(json.loads(out), dict)

    def test_texts_body_passes_include_body_and_id_passes_message_id(self):
        fake, patch = with_fake({"status": "ok", "messages": []})
        with patch:
            run_cli("texts", "--count", "1")
            run_cli("texts", "--count", "1", "--body")
            run_cli("texts", "--id", "m7", "--body", "--folder", "sent")
        self.assertEqual(fake.calls[0][1], {"folder": "inbox", "count": 1})
        self.assertEqual(fake.calls[1][1], {"folder": "inbox", "count": 1, "include_body": True})
        self.assertEqual(fake.calls[2][1], {"folder": "sent", "count": 5, "include_body": True, "message_id": "m7"})

    def test_wait_id_and_call_wait_pass_call_id_to_the_service(self):
        fake, patch = with_fake({"status": "ok", "event": None, "timed_out": True, "event_seq": 3})
        with patch:
            run_cli("wait", "call.active", "--id", "c-9", "--timeout", "0")
        self.assertEqual(fake.calls[0][0], "wait_for_event")
        self.assertEqual(fake.calls[0][1].get("call_id"), "c-9")
        fake, patch = with_fake({"status": "ok", "event_seq": 4}, {"status": "ok", "call_id": "c-8", "event_seq": 4},
                                {"status": "ok", "event": {"seq": 5, "type": "call.ended", "call_id": "c-8"}, "event_seq": 5})
        with patch:
            run_cli("call", "--id", "c-8", "--wait")
        waits = [a for op, a, _ in fake.calls if op == "wait_for_event"]
        self.assertEqual([w.get("call_id") for w in waits], ["c-8"])

    def test_an_empty_wait_is_exit_0_with_the_cursor(self):
        fake, patch = with_fake({"status": "ok", "event": None, "timed_out": True, "event_seq": 9})
        with patch:
            rc, out, _ = run_cli("wait", "--timeout", "0")
        self.assertEqual(rc, 0)
        self.assertIn("--since 9", out)


def run_text_failure(retry):
    fake, patch = with_fake({"status": "unknown", "retry": retry})
    with patch:
        return run_cli("text", "hi", "--id", "key1")[2]


class TestLauncherNames(unittest.TestCase):
    def test_a_clone_prints_bin_forms_and_an_install_prints_bare_forms(self):
        for in_clone, want, other in ((True, "bin/sparephone", None), (False, "sparephone", "bin/sparephone")):
            with self.subTest(in_clone), mock.patch.object(commands, "in_checkout", return_value=in_clone):
                fake, patch = with_fake({"status": "ok", "call_id": "k"})
                with patch:
                    rc, out, err = run_cli("call", "--id", "k")
                self.assertIn(f"Follow it: {want} wait", out)
                rc, out, _ = run_cli("call", "--help")
                self.assertIn(f"  {want} call", out)
                fake, patch = with_fake({"status": "unknown", "retry": "same_id"})
                with patch:
                    rc, out, err = run_cli("text", "hi")
                self.assertRegex(err, r"(?m)^id: k-\w+.*repeat your command with --id k-\w+")
                if other:
                    for text in (out, err):
                        self.assertNotIn(other, text)

    def test_a_document_is_named_by_path_in_a_clone_and_by_address_in_an_install(self):
        with mock.patch.object(commands, "in_checkout", return_value=True):
            self.assertEqual(commands.doc_ref("docs/X.md"), "docs/X.md")
        with mock.patch.object(commands, "in_checkout", return_value=False), \
                mock.patch.object(commands, "repo_url", return_value="https://example.test/repo"):
            self.assertEqual(commands.doc_ref("docs/X.md"), "https://example.test/repo/blob/main/docs/X.md")
        with mock.patch.object(commands, "in_checkout", return_value=False), mock.patch.object(commands, "repo_url", return_value=None):
            self.assertIn("docs/X.md in the project's repository", commands.doc_ref("docs/X.md"))


class TestAgainstTheRealService(unittest.TestCase):
    def test_the_commands_work_end_to_end_on_the_simulated_phone(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True) as w:
            rc, out, _ = run_cli("status", "--json")
            self.assertEqual(rc, 0)
            seq = json.loads(out)["event_seq"]
            rc, out, err = run_cli("call", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["status"], "ok")
            rc, out, _ = run_cli("wait", "call.active", "--since", str(seq), "--timeout", "10", "--json")
            self.assertEqual(json.loads(out)["event"]["type"], "call.active")
            rc, out, _ = run_cli("keys", "12")
            self.assertEqual((rc, out.strip()), (0, "Sent 2 keypad tone(s)."))
            rc, out, _ = run_cli("hangup")
            self.assertEqual((rc, out.strip()), (0, "Hung up."))
            rc, out, _ = run_cli("text", "pharmacy", "hello", "--id", "t-1")        # not on the allowlist
            self.assertEqual(rc, 1)
            rc, out, _ = run_cli("text", "hello", "--id", "t-2")
            self.assertEqual(rc, 0)
            rc, out, _ = run_cli("text", "hello", "--id", "t-2")                    # the same key again: never sent twice
            self.assertEqual(rc, 0)
            self.assertIn("already used", out)

    def test_call_wait_follows_the_call_to_its_end(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True) as w:
            result = {}

            def follow():
                result["r"] = run_cli_threadsafe("call", "--wait")
            t = threading.Thread(target=follow)
            t.start()
            demo.wait_event(["call.active"], 0, timeout=15)
            client.request("hangup", {})
            t.join(30)
            self.assertFalse(t.is_alive(), "call --wait did not end with the call")
            rc, out, err = result["r"]
            self.assertEqual(rc, 0, err)
            self.assertLess(out.index("dialing"), out.index("answered"))
            self.assertLess(out.index("answered"), out.index("ended"))

    def test_texts_body_follows_the_services_gates(self):
        with demo.SimWorld(fast=True) as w:
            seq = client.request("status")["event_seq"]
            w.backend.receive_text(B.VERIFY, "Your SIMULATED verification code is 482916.")
            demo.wait_event(["sms.received"], seq, timeout=10)
            text = w.config_path.read_text()
            rc, out, _ = run_cli("texts", "--count", "1")
            self.assertNotIn("482916", out)
            rc, out, _ = run_cli("texts", "--count", "1", "--body", "--json")
            self.assertIn("[code hidden]", json.loads(out)["messages"][0]["body"])
            w.config_path.write_text(text.replace("sms_body_access = true", "sms_body_access = false"))
            rc, out, err = run_cli("texts", "--count", "1", "--body")
            self.assertEqual(rc, 1)
            self.assertIn("sms_body_access_off", err)
            self.assertNotIn("482916", out + err)
            w.config_path.write_text(text)


_lock = threading.Lock()


def run_cli_threadsafe(*argv):
    with _lock:
        return run_cli(*argv)


class TestConfigInit(unittest.TestCase):
    def run_init(self, home, numbers):
        cfg = Path(home) / "cfg" / "config.toml"
        with mock.patch.dict(os.environ, {"HOME": home, "SPAREPHONE_CONFIG": str(cfg)}), \
                mock.patch("getpass.getpass", side_effect=numbers) as gp, mock.patch.object(sys.stdin, "isatty", return_value=True):
            from wizard_fake import FakeSystem, World
            system = FakeSystem(World(Path(home), Path(home), mac=False), home)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["config", "init"], system=system)
        return rc, out.getvalue(), err.getvalue(), cfg, gp

    def test_creates_the_file_privately_after_asking_twice_without_echo(self):
        with tempfile.TemporaryDirectory() as home:
            rc, out, err, cfg, gp = self.run_init(home, ["+15550100", "+15550100"])
            self.assertEqual(rc, 0, err)
            self.assertEqual(gp.call_count, 2)
            self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o600)
            self.assertIn(str(cfg), out)
            for setting in ("inbound_answer", "sms_body_access", "[contacts]"):
                self.assertIn(setting, out)
            self.assertNotIn("5550100", out + err)

    def test_never_overwrites_an_existing_config(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / "cfg" / "config.toml"
            cfg.parent.mkdir()
            cfg.write_text("owner = \"+15550111\"\ncalls_per_hour = 0\n")
            before = cfg.read_bytes()
            rc, out, err, _, gp = self.run_init(home, ["+15550100", "+15550100"])
            self.assertEqual(rc, 1)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertEqual(gp.call_count, 0)                      # it did not even ask
            self.assertIn("never replaces", err)

    def test_two_different_entries_write_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            rc, out, err, cfg, _ = self.run_init(home, ["+15550100", "+15550101"])
            self.assertEqual(rc, 2)
            self.assertFalse(cfg.exists())


class TestWebPortInUse(unittest.TestCase):
    def test_an_occupied_port_prints_the_alternative_and_exits_3(self):
        busy = socket.socket()
        busy.bind((statuspage.HOST, 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = statuspage.serve(port)
        finally:
            busy.close()
        self.assertEqual(rc, 3)
        self.assertIn(f"web --port {port + 1}", err.getvalue())
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)


class TestMigrateOnlyWhereSupported(unittest.TestCase):
    def test_help_lists_migrate_only_with_upgrade_support(self):
        from sparephone import _legacy_hook
        self.assertEqual("sparephone migrate" in cli.USAGE, _legacy_hook.submodule("migrate") is not None)


if __name__ == "__main__":
    unittest.main()
