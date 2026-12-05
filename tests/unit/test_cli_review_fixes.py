"""Fixes from the review of the command line (B1 to B6, S1 to S13). Each test failed, by its own assertion, before the fix.
Temp HOME and temp runtime folders only; the services here are simulated."""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import backend_sim as B, cli, client, commands, demo, paths, policy  # noqa: E402
from test_cli_surface import FakeRequests, run_cli, with_fake  # noqa: E402


def add_contacts(w, **names):
    """Give the running simulated service contacts, each reachable through the allowlist by its name."""
    text = w.config_path.read_text()
    text = re.sub(r"allowlist = \[(.*?)\]", lambda m: f"allowlist = [{m.group(1)}, " + ", ".join(f'"{n}"' for n in names) + "]", text, 1)
    text += "\n[contacts]\n" + "".join(f'{n} = "{num}"\n' for n, num in names.items())
    w.config_path.write_text(text)


class TestContactsEndToEnd(unittest.TestCase):
    """B1: contact names are advertised, so they must work against the real service."""

    def test_a_contact_on_the_allowlist_can_be_called_and_texted_by_name(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True) as w:
            add_contacts(w, pharmacy=B.PHARMACY)
            self.assertTrue(policy.load_config(w.config_path).loaded, policy.load_config(w.config_path).problem)
            rc, out, err = run_cli("call", "pharmacy", "--json")
            self.assertEqual((rc, json.loads(out)["status"]), (0, "ok"), err)
            client.request("hangup", {})
            rc, out, err = run_cli("text", "pharmacy", "hi there", "--id", "c-1", "--json")
            self.assertEqual((rc, json.loads(out)["status"]), (0, "ok"), err)

    def test_a_contact_that_is_not_on_the_allowlist_is_refused_by_the_allowlist_rule(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True) as w:
            text = w.config_path.read_text() + f'\n[contacts]\nstranger = "{B.STRANGER}"\n'
            w.config_path.write_text(text)
            for argv in (("call", "stranger", "--json"), ("text", "stranger", "hi", "--id", "s-1", "--json")):
                rc, out, err = run_cli(*argv)
                res = json.loads(out)
                self.assertEqual((rc, res.get("status"), res.get("rule")), (1, "blocked_by_policy", "not_on_allowlist"), argv)

    def test_a_name_nobody_defined_is_refused_not_dialed(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True) as w:
            rc, out, _ = run_cli("text", "nobody", "hi", "--id", "n-1", "--json")
            self.assertEqual((rc, json.loads(out).get("rule")), (1, "dial_format"))
            self.assertEqual(w.backend.dialed, [])

    def test_texts_id_reads_exactly_that_message(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True) as w:
            seq = client.request("status")["event_seq"]
            w.backend.receive_text(B.VERIFY, "first plain message")
            w.backend.receive_text(B.VERIFY, "second plain message")
            demo.wait_event(["sms.received"], seq, timeout=10)
            rc, out, _ = run_cli("texts", "--json", "--count", "5")
            ids = [m["id"] for m in json.loads(out)["messages"]]
            self.assertGreaterEqual(len(ids), 2)
            rc, out, err = run_cli("texts", "--id", ids[-1], "--body", "--json")
            res = json.loads(out)
            self.assertEqual((rc, res.get("status")), (0, "ok"), err)
            self.assertEqual([m["id"] for m in res["messages"]], [ids[-1]])

    def test_the_advice_config_init_prints_is_a_config_that_loads(self):
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / "cfg" / "config.toml"
            with mock.patch.dict(os.environ, {"HOME": home, "SPAREPHONE_CONFIG": str(cfg)}), \
                    mock.patch("getpass.getpass", side_effect=["+12065550100", "+12065550100"]), \
                    mock.patch.object(sys.stdin, "isatty", return_value=True):
                from wizard_fake import FakeSystem, World
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    rc = cli.main(["config", "init"], system=FakeSystem(World(Path(home), Path(home), mac=False), home))
            self.assertEqual(rc, 0)
            printed = [ln[4:] for ln in out.getvalue().splitlines() if ln.startswith("    ")]
            allow = [ln for ln in printed if ln.startswith("allowlist")]
            block = printed[printed.index("[contacts]"):]
            self.assertEqual(len(allow), 1, out.getvalue())
            text = cfg.read_text()
            text = re.sub(r"(?m)^allowlist = .*$", allow[0], text) + "\n" + "\n".join(block) + "\n"
            cfg.write_text(text)
            os.chmod(cfg, 0o600)
            loaded = policy.load_config(cfg)
            self.assertTrue(loaded.loaded, loaded.problem)
            self.assertIn("pharmacy", loaded.contacts)


class TestTheSimulatorCannotReachTheRealPhone(unittest.TestCase):
    """B2: trying the simulator must never ring the real service."""

    def sim_home(self):
        home = tempfile.mkdtemp(prefix="spr-")
        self.addCleanup(__import__("shutil").rmtree, home, True)
        return home

    def test_the_demo_prints_the_export_line_first(self):
        lines = []
        demo._connect_help(lines.append, runtime=Path("/tmp/sp-x/run"), config=None)
        self.assertIn("export SPAREPHONE_RUNTIME=/tmp/sp-x/run", lines[0])
        self.assertTrue(any("--sim" in ln for ln in lines))

    def test_a_demo_run_folder_carries_a_marker_that_goes_with_it(self):
        with demo.SimWorld(fast=True) as w:
            marker = w.runtime / demo.SIM_MARKER
            self.assertTrue(marker.exists())
        self.assertFalse(marker.exists())

    def test_a_command_aimed_at_a_demo_folder_runs_only_if_the_service_says_simulated(self):
        run = Path(self.sim_home())
        (run / demo.SIM_MARKER).write_text("simulated\n")
        for simulated, want_ops in ((False, ["status"]), (True, ["status", "dial"])):
            with self.subTest(simulated=simulated), mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": str(run)}):
                fake, patch = with_fake({"status": "ok", "link": {"simulated": simulated}, "event_seq": 1},
                                        {"status": "ok", "call_id": "k"})
                with patch:
                    rc, out, err = run_cli("call", "--id", "k")
                self.assertEqual([c[0] for c in fake.calls], want_ops)
                self.assertEqual(rc, 0 if simulated else 1, err)
                if not simulated:
                    self.assertIn("not simulated", err)

    def test_sim_refuses_when_no_simulated_phone_is_running_and_says_how_to_start_it(self):
        home = self.sim_home()
        with mock.patch.dict(os.environ, {"HOME": home, "XDG_STATE_HOME": home}):
            os.environ.pop("SPAREPHONE_RUNTIME", None)
            fake, patch = with_fake(client.ConnectFailed("sparephoned not reachable: gone"))
            with patch:
                rc, out, err = run_cli("call", "--sim")
        self.assertEqual(rc, 3)
        self.assertIn("demo --keep-running", err)
        self.assertEqual([c[0] for c in fake.calls], ["status"], "nothing but the check was sent")

    def test_sim_refuses_a_service_that_is_not_simulated(self):
        home = self.sim_home()
        with mock.patch.dict(os.environ, {"HOME": home}):
            fake, patch = with_fake({"status": "ok", "link": {"simulated": False}})
            with patch:
                rc, out, err = run_cli("text", "hi", "--sim", "--id", "t1")
        self.assertEqual(rc, 1)
        self.assertIn("not simulated", err)
        self.assertEqual([c[0] for c in fake.calls], ["status"])

    def test_sim_points_the_command_at_the_stable_simulated_folder_and_works_end_to_end(self):
        home = self.sim_home()
        with mock.patch.dict(os.environ, {"HOME": home}):
            os.environ.pop("SPAREPHONE_RUNTIME", None)
            run = paths.sim_runtime_dir()
            # The world points SPAREPHONE_STATE at its own folder while it runs, so the folder is pinned here.
            with demo.SimWorld(fast=True, runtime=run), mock.patch.object(paths, "sim_runtime_dir", return_value=run):
                rc, out, err = run_cli("status", "--sim", "--json")
                self.assertEqual(rc, 0, err)
                self.assertIs(json.loads(out)["link"]["simulated"], True)
                rc, out, err = run_cli("call", "--sim", "--json")
                self.assertEqual((rc, json.loads(out)["status"]), (0, "ok"), err)

    def test_every_socket_command_takes_sim(self):
        for argv in (["call"], ["answer"], ["hangup"], ["keys", "1"], ["text", "hi"], ["texts"], ["wait"], ["status"],
                     ["audio", "flush"]):
            with self.subTest(argv):
                rc, out, err = run_cli(*argv, "--help")
                self.assertEqual(rc, 0)
                self.assertIn("--sim", out)

    def test_the_try_it_track_uses_sim_on_every_command(self):
        for doc in ("README.md", "docs/SIMULATED.md"):
            text = (ROOT / doc).read_text()
            self.assertIn("export SPAREPHONE_RUNTIME", text, doc) if doc == "docs/SIMULATED.md" else None
        readme = (ROOT / "README.md").read_text()
        section = readme[readme.index("## Try it"):readme.index("## Set up a real phone")]
        socket_cmds = re.compile(r"^(?:bin/)?sparephone (call|answer|hangup|keys|text|texts|wait|status)\b")
        found = [ln for ln in section.splitlines() if socket_cmds.match(ln.strip())]
        self.assertTrue(found, "the try-it track shows at least one command against the simulated phone")
        self.assertEqual([ln for ln in found if "--sim" not in ln], [])


class TestSmallerCliFixes(unittest.TestCase):
    def test_every_mcp_subcommand_answers_help_with_exit_0(self):
        for sub in ("install", "uninstall", "clients"):
            with self.subTest(sub), mock.patch.object(client, "request", side_effect=AssertionError("socket")):
                rc, out, err = run_cli("mcp", sub, "--help")
                self.assertEqual((rc, err), (0, ""))
                self.assertIn("usage: sparephone mcp install", out)

    def test_s1_a_generated_key_has_64_bits(self):
        self.assertRegex(commands.new_key(), r"^k-[0-9a-f]{16}$")

    def test_s2_a_lost_reply_is_one_request_and_no_new_key(self):
        lost = client.ReplyLost("connection closed before a reply")
        for argv in (("call",), ("text", "hi"), ("keys", "1"), ("hangup",), ("answer",)):
            with self.subTest(argv):
                fake, patch = with_fake(lost)
                with patch:
                    rc, out, err = run_cli(*argv)
                self.assertEqual(rc, 4)
                self.assertEqual(len(fake.calls), 1, "exactly one request per mutating command")

    def test_s2_a_number_given_as_to_never_appears_on_stdout(self):
        number = "+12065550142"
        for argv in (("call", number), ("text", number, "hello", "--id", "n1")):
            for reply in ({"status": "ok", "call_id": "x"}, {"status": "blocked_by_policy", "rule": "not_on_allowlist"}):
                fake, patch = with_fake(reply)
                with patch:
                    rc, out, err = run_cli(*argv)
                self.assertNotIn("2065550142", out, argv)

    def test_s3_the_line_before_sending_names_only_the_id(self):
        number = "+12065550142"
        fake, patch = with_fake({"status": "ok"})
        with patch:
            rc, out, err = run_cli("text", number, "a private sentence")
        line = next(ln for ln in err.splitlines() if ln.startswith("id: "))
        self.assertRegex(line, r"^id: k-[0-9a-f]{16}\s+\(.*repeat your command with --id k-[0-9a-f]{16}")
        for secret in ("2065550142", "private sentence"):
            self.assertNotIn(secret, err)

    def test_s3_a_failure_does_not_echo_the_number_or_the_message_either(self):
        fake, patch = with_fake({"status": "unknown", "retry": "same_id"})
        with patch:
            rc, out, err = run_cli("text", "+12065550142", "a private sentence", "--id", "kk1")
        self.assertIn("--id kk1", err)
        for secret in ("2065550142", "private sentence"):
            self.assertNotIn(secret, err)

    def test_s4_a_long_wait_loops_to_its_deadline_and_keeps_the_type_filter_in_the_hint(self):
        clock = [0.0]
        replies = [{"status": "ok", "event": None, "timed_out": True, "event_seq": 5}] * 3

        def request(op, args=None, path=None, timeout=60.0):
            clock[0] += 50
            args = args or {}
            return {"status": "ok", "event": None, "timed_out": True, "event_seq": 5 + int(clock[0])}
        with mock.patch.object(client, "request", request), mock.patch.object(commands.time, "monotonic", lambda: clock[0]):
            rc, out, err = run_cli("wait", "call.declined", "--timeout", "120")
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(clock[0], 120, "it waited the time it said")
        self.assertIn("call.declined", out.split("Resume from:")[-1])

    def test_s5_the_down_message_says_how_to_start_it_and_does_not_invent_an_id(self):
        down = client.ConnectFailed("sparephoned not reachable: gone")
        fake, patch = with_fake(down)
        with patch:
            rc, out, err = run_cli("texts")
        self.assertEqual(rc, 3)
        self.assertIn(f"{commands.launcher()} start", err)
        self.assertIn("demo --keep-running", err)
        fake, patch = with_fake(down)
        with patch:
            rc, out, err = run_cli("keys", "1")
        self.assertNotIn("same id", err)

    def test_s6_config_init_says_where_it_works(self):
        readme = (ROOT / "README.md").read_text()
        self.assertNotRegex(readme, r"`sparephone config init` \(writes the first config; never overwrites\)")
        with mock.patch.object(commands, "in_checkout", return_value=False):
            rc, out, err = run_cli("setup")
        self.assertIn("config init (Linux)", err)

    def test_s7_removed_pointers_use_the_launcher_form(self):
        with mock.patch.object(commands, "in_checkout", return_value=True):
            rc, out, err = run_cli("ctl", "dial")
        self.assertIn("use bin/sparephone call", err)
        with mock.patch.object(commands, "in_checkout", return_value=False):
            rc, out, err = run_cli("ctl", "dial")
        self.assertIn("use sparephone call", err)
        self.assertNotIn("bin/sparephone", err)

    def test_s8_the_follow_hint_carries_since_from_the_service(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True):
            rc, out, err = run_cli("call", "--id", "f-1")
            self.assertEqual(rc, 0, err)
            self.assertRegex(out, r"wait call\.active call\.ended --id f-1 --since \d+")

    def test_s9_keys_on_a_call_that_is_not_active_yet_says_retry_when_it_is(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}), demo.SimWorld(fast=True):
            client.request("dial", {"to": "owner", "call_id": "d-1"})
            res = client.request("send_dtmf", {"digits": "1"})
            self.assertEqual((res["status"], res.get("retry")), ("no_call", "wait"))
            rc, out, err = run_cli("keys", "1")
            self.assertEqual(rc, 5)
            self.assertIn("Try again", err)
            self.assertNotIn("Do not retry", err)

    def test_s9_an_unknown_event_type_is_a_usage_error(self):
        fake, patch = with_fake({"status": "ok"})
        with patch:
            rc, out, err = run_cli("wait", "bogus.type", "--timeout", "0")
        self.assertEqual(rc, 2)
        self.assertEqual(fake.calls, [])
        self.assertIn("bogus.type", err)

    def test_b5_the_version_is_0_2_0_and_nothing_pins_the_old_one(self):
        from sparephone import __version__
        self.assertEqual(__version__, "0.3.4")
        for doc in ("README.md", "docs/INSTALL.md"):
            self.assertNotIn("0.1.0", (ROOT / doc).read_text(), doc)

    def test_b6_main_help_names_the_mac_kits_own_verbs(self):
        rc, out, _ = run_cli("mac", "--help")
        for verb in ("linecheck", "inject-usb-fault"):
            self.assertIn(verb, out)

    def test_b6_no_runbook_uses_the_removed_mac_phone_ctl(self):
        bad = []
        for rel in ("the internal project notes (not published)", "the internal project notes (not published)",
                    "the internal project notes (not published)", "the internal project notes (not published)", "docs/SETUP-MAC.md"):
            if not (ROOT / rel).is_file():          # a private runbook: absent from a public copy
                continue
            if re.search(r"mac-phone ctl|\bctl (?:dial|answer|hangup|dtmf|status|wait|flush|sms)", (ROOT / rel).read_text()):
                bad.append(rel)
        self.assertEqual(bad, [])

    def test_s12_the_remote_voice_loop_note_is_in_the_mac_setup_guide(self):
        self.assertRegex((ROOT / "docs/SETUP-MAC.md").read_text(), r"voice-loop[^\n]*same version|same version[^\n]*voice-loop")


if __name__ == "__main__":
    unittest.main()
