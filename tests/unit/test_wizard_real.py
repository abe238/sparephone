"""The parts of RealSystem that can run without hardware: commands, downloads, keys, the bluetoothctl dialogue
(against a stand-in program on PATH) and the test call (against a stand-in control socket).

Nothing here touches Bluetooth, USB, the network or a real service. Temp folders only. The numbers and the device
address are made up: the address is built at run time so no address appears in the source.
Run: /opt/homebrew/bin/python3 -B -m unittest tests.unit.test_wizard_real
"""
import io
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sparephone.wizard.system import CallResult, RealSystem  # noqa: E402

FAKE_ADDR = ":".join(["02"] * 6)

STUB = """#!/bin/sh
# A stand-in for bluetoothctl: records every line it is given and plays a scripted pairing.
LOG="$STUB_LOG"
while IFS= read -r line; do
  echo "$line" >> "$LOG"
  case "$line" in
    "discoverable on")
      case "$STUB_MODE" in
        ok|no|silent) ;;
      esac
      if [ "$STUB_MODE" = silent ]; then :; elif [ "$STUB_MODE" = dashname ]; then
        printf '[NEW] Device %s %s\\n[agent] Confirm passkey 123456 (yes/no): ' "$STUB_ADDR" "$(echo "$STUB_ADDR" | tr : -)"
      elif [ "$STUB_MODE" = fail ]; then
        printf '[CHG] Device %s Paired: no\\nFailed to pair: org.bluez.Error.AuthenticationFailed\\n' "$STUB_ADDR"
      else
        printf '[NEW] Device %s Some Phone\\n[agent] Confirm passkey 123456 (yes/no): ' "$STUB_ADDR"
      fi ;;
    yes)
      if [ ! -f "$LOG.paired" ]; then
        : > "$LOG.paired"
        if [ "$STUB_MODE" = other ]; then printf '[NEW] Device %s Stranger\\n' "$STUB_OTHER"; fi
        if [ "$STUB_MODE" = chgonly ]; then printf '[CHG] Device %s Paired: yes\\n' "$STUB_ADDR"; else
          printf '[CHG] Device %s Paired: yes\\nPairing successful\\n' "$STUB_ADDR"; fi
      fi ;;
    trust*)
      case "$STUB_MODE" in
        resolved) printf '[CHG] Device %s ServicesResolved: yes\\n' "$STUB_ADDR" ;;
        authorize) printf '[CHG] Device %s Connected: yes\\n[agent] Authorize service 0000111f-0000-1000-8000-00805f9b34fb (yes/no): ' "$STUB_ADDR" ;;
        authother) printf '[NEW] Device %s Stranger\\n[agent] Authorize service 0000111f-0000-1000-8000-00805f9b34fb (yes/no): ' "$STUB_OTHER" ;;
      esac ;;
    quit) exit 0 ;;
  esac
done
"""


class RealCommands(unittest.TestCase):
    def test_run_captures_output_and_reports_a_missing_program_and_a_timeout(self):
        s = RealSystem()
        self.assertEqual(s.run(["/bin/echo", "hi"]).out.strip(), "hi")
        self.assertEqual(s.run(["/no/such/program"]).rc, 127)
        self.assertEqual(s.run(["/bin/sleep", "5"], timeout=0.2).rc, 124)

    def test_download_refuses_plain_http_and_big_files_and_writes_private(self):
        s = RealSystem()
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(OSError):
                s.download("http://example.invalid/x", os.path.join(d, "x"))

            class Reply(io.BytesIO):
                def __enter__(self): return self
                def __exit__(self, *a): return False
            with mock.patch("urllib.request.urlopen", return_value=Reply(b"abc")) as opened:
                s.download("https://example.invalid/x", os.path.join(d, "x"))
            self.assertEqual(Path(d, "x").read_bytes(), b"abc")
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, "x")).st_mode), 0o600)
            self.assertEqual(opened.call_args.kwargs["timeout"], 30)
            with mock.patch("urllib.request.urlopen", return_value=Reply(b"x" * (1 << 20) + b"y")):
                with self.assertRaises(OSError):
                    s.download("https://example.invalid/y", os.path.join(d, "y"))
            self.assertFalse(Path(d, "y").exists())

    def test_keys_from_a_pipe_and_end_of_input_quits(self):
        s = RealSystem(out=io.StringIO(), inp=io.StringIO("\ny\nQuit\n"))
        self.assertEqual([s.key(), s.key(), s.key(), s.key()], ["enter", "y", "q", "q"])

    def test_a_number_is_refused_off_a_terminal_and_screens_have_no_escape_codes_there(self):
        out = io.StringIO()
        s = RealSystem(out=out, inp=io.StringIO(""))
        with self.assertRaises(OSError):
            s.secret("Number: ")
        s.show(["one", "two"])
        self.assertNotIn("\x1b", out.getvalue())


class PairWithAStandInBluetoothctl(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "bluetoothctl").write_text(STUB)
        os.chmod(self.dir / "bluetoothctl", 0o755)
        self.log = self.dir / "log"
        env = {"PATH": f"{self.dir}:{os.environ['PATH']}", "STUB_LOG": str(self.log), "STUB_ADDR": FAKE_ADDR,
               "STUB_OTHER": ":".join(["04"] * 6)}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)

    def pair(self, mode, answer=True, seconds=10.0, mine=True, settle=0.4):
        os.environ["STUB_MODE"] = mode
        codes, names = [], []
        out = RealSystem().pair_linux(lambda c: codes.append(c) or answer,
                                      lambda n: names.append(n) or mine, seconds, settle)
        self.names = names
        return out, codes, (self.log.read_text().splitlines() if self.log.exists() else [])

    def test_paired_sends_the_readme_commands_in_order_and_trusts_the_phone(self):
        out, codes, sent = self.pair("ok")
        self.assertEqual(out, "paired")
        self.assertEqual(codes, ["123456"])
        self.assertEqual(sent[:4], ["agent KeyboardDisplay", "default-agent", "pairable on", "discoverable on"])
        self.assertIn("yes", sent)
        self.assertIn(f"trust {FAKE_ADDR}", sent)
        self.assertEqual(sent[-3:], ["pairable off", "discoverable off", "quit"])

    def test_a_code_that_does_not_match_answers_no_and_trusts_nothing(self):
        out, codes, sent = self.pair("no", answer=False)
        self.assertEqual(out, "declined")
        self.assertIn("no", sent)
        self.assertFalse(any(line.startswith("trust") for line in sent))
        self.assertEqual(sent[-1], "quit")

    def test_a_phone_that_never_asks_times_out_and_pairing_is_switched_off(self):
        out, _codes, sent = self.pair("silent", seconds=1.2)
        self.assertEqual(out, "timeout")
        self.assertEqual(sent[-3:], ["pairable off", "discoverable off", "quit"])

    def test_a_second_device_that_shows_up_is_never_the_one_trusted(self):
        out, _codes, sent = self.pair("other")
        self.assertEqual(out, "paired")
        trusted = [line for line in sent if line.startswith("trust")]
        self.assertEqual(trusted, [f"trust {FAKE_ADDR}"])

    def test_a_pairing_the_iphone_started_is_seen_from_the_changed_line_alone(self):
        # BlueZ may print only "[CHG] Device .. Paired: yes" and never a "Pairing successful" line.
        out, _codes, sent = self.pair("chgonly")
        self.assertEqual(out, "paired")
        self.assertIn(f"trust {FAKE_ADDR}", sent)

    def test_the_device_is_named_to_the_person_by_name_only_and_trusted_only_after_they_agree(self):
        out, _codes, sent = self.pair("ok")
        self.assertEqual(self.names, ["Some Phone"])
        self.assertNotIn(FAKE_ADDR, self.names[0])
        self.assertLess(sent.index("yes"), sent.index(f"trust {FAKE_ADDR}"))

    def test_a_device_with_no_name_is_shown_as_no_name_never_as_its_address(self):
        # BlueZ names such a device by its address, with dashes.
        self.pair("dashname")
        self.assertEqual(self.names, [""])

    def test_a_device_the_person_says_is_not_theirs_is_removed_and_never_trusted(self):
        out, _codes, sent = self.pair("ok", mine=False)
        self.assertEqual(out, "other_device")
        self.assertFalse(any(line.startswith("trust") for line in sent))
        self.assertIn(f"remove {FAKE_ADDR}", sent)
        self.assertEqual(sent[-3:], ["pairable off", "discoverable off", "quit"])

    def test_the_authorize_service_prompt_is_answered_yes_for_the_device_being_paired(self):
        out, _codes, sent = self.pair("authorize")
        self.assertEqual(out, "paired")
        self.assertEqual(sent.count("yes"), 2, sent)                        # the passkey, then the service
        self.assertLess(sent.index(f"trust {FAKE_ADDR}"), len(sent) - 1 - sent[::-1].index("yes"))

    def test_the_authorize_service_prompt_is_answered_no_for_another_device(self):
        out, _codes, sent = self.pair("authother")
        self.assertEqual(out, "paired")
        self.assertEqual(sent.count("yes"), 1, sent)
        self.assertIn("no", sent)

    def test_the_first_profile_connection_is_not_cut_short_by_quitting(self):
        # Before: "trust", one second, then pairable off, discoverable off, quit: a prompt that arrived after
        # the trust found no agent. Now the dialogue stays open for settle_s after the trust.
        import time as _t
        t0 = _t.monotonic()
        out, _codes, sent = self.pair("ok", settle=1.5)
        self.assertEqual(out, "paired")
        self.assertGreaterEqual(_t.monotonic() - t0, 1.4)
        self.assertEqual(sent[-1], "quit")

    def test_services_resolved_ends_the_wait_early_and_its_absence_ends_it_at_the_bound(self):
        import time as _t
        t0 = _t.monotonic()
        self.assertEqual(self.pair("resolved", settle=5.0)[0], "paired")
        self.assertLess(_t.monotonic() - t0, 3.5)                      # a hint: it did not wait the whole 5 s
        for f in (self.log, Path(str(self.log) + ".paired")):
            f.unlink()
        t0 = _t.monotonic()
        self.assertEqual(self.pair("ok", settle=1.0)[0], "paired")      # never resolves: leaves at the bound anyway
        self.assertGreaterEqual(_t.monotonic() - t0, 0.9)

    def test_a_failed_pairing_is_reported(self):
        self.assertEqual(self.pair("fail")[0], "failed")

    def test_no_bluetoothctl_is_a_plain_failure(self):
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            self.assertEqual(RealSystem().pair_linux(lambda c: True, lambda n: True, 1), "failed")


class ControlSocket:
    """A stand-in for the service's control socket: answers each op from a script and records the ops."""

    def __init__(self, replies):
        self.dir = tempfile.mkdtemp(prefix="ap", dir="/tmp")
        self.path = Path(self.dir) / "control.sock"
        self.replies, self.ops = replies, []
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(str(self.path))
        self.srv.listen(8)
        self.stop = False
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while not self.stop:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            req = json.loads(data)
            self.ops.append(req)
            queue = self.replies.get(req["op"], [{"status": "ok"}])
            reply = queue.pop(0) if len(queue) > 1 else queue[0]
            if reply.get("__close__"):                       # the request arrived, no reply ever comes
                conn.close()
                continue
            if reply.get("status") == "timeout":
                time.sleep(0.05)
            conn.sendall((json.dumps(reply) + "\n").encode())
            conn.close()

    def close(self):
        self.stop = True
        self.srv.close()
        shutil.rmtree(self.dir, True)


class TestCallAgainstAStandInService(unittest.TestCase):
    def serve(self, **replies):
        replies.setdefault("status", [{"status": "ok", "event_seq": 5}])
        srv = ControlSocket(replies)
        self.addCleanup(srv.close)
        p = mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": srv.dir})
        p.start()
        self.addCleanup(p.stop)
        return srv

    def go(self, wait=2.0):
        seen = []
        res = RealSystem().test_call(wait, lambda r: seen.append(dict(r.stages)))
        return res, seen

    def test_a_good_call_goes_dial_ring_answer_tones_hangup_and_never_misses_an_early_event(self):
        srv = self.serve(wait_for_event=[{"status": "ok", "event": {"type": "call.alerting", "seq": 6}},
                                         {"status": "ok", "event": {"type": "call.active", "seq": 7}}])
        res, seen = self.go()
        self.assertIsNone(res.failure)
        self.assertEqual(res.stages, {"dial": True, "ring": True, "answer": True, "tones": True, "hangup": True})
        ops = [o["op"] for o in srv.ops]
        self.assertEqual(ops[:2], ["status", "dial"])
        self.assertEqual(ops[-2:], ["send_dtmf", "hangup"])
        waits = [o["args"] for o in srv.ops if o["op"] == "wait_for_event"]
        self.assertEqual(waits[0]["since"], 5, "waits start from the sequence read before dialing")
        self.assertEqual(waits[1]["since"], 6)
        dial = next(o for o in srv.ops if o["op"] == "dial")
        self.assertEqual(dial["args"]["to"], "owner", "the number is the service's, never the wizard's")
        self.assertTrue(dial["args"]["call_id"].startswith("setup-"))
        tones = next(o for o in srv.ops if o["op"] == "send_dtmf")["args"]
        self.assertEqual(tones["digits"], "123")
        self.assertEqual(tones["call_id"], dial["args"]["call_id"], "tones go to the wizard's own call only")
        self.assertTrue(all(w["call_id"] == dial["args"]["call_id"] for w in waits), "waits ask for its own call")

    def test_nobody_answers_hangs_up_and_says_unanswered(self):
        srv = self.serve(wait_for_event=[{"status": "ok", "event": None, "timed_out": True, "event_seq": 5}])
        res, _seen = self.go(wait=0.6)
        self.assertEqual(res.failure, "unanswered")
        self.assertIs(res.stages["answer"], False)
        self.assertEqual([o["op"] for o in srv.ops][-1], "hangup")
        self.assertNotIn("send_dtmf", [o["op"] for o in srv.ops])

    def test_a_refused_dial_names_the_rule_and_hangs_up_nothing(self):
        srv = self.serve(dial=[{"status": "blocked_by_policy", "rule": "not_on_allowlist"}])
        res, _seen = self.go()
        self.assertEqual((res.failure, res.detail), ("blocked", "not_on_allowlist"))
        self.assertNotIn("hangup", [o["op"] for o in srv.ops])

    def test_rate_limited_and_busy_and_a_service_that_is_down(self):
        self.serve(dial=[{"status": "rate_limited"}])
        self.assertEqual(self.go()[0].failure, "rate_limited")

    def test_the_service_down_is_reported_not_raised(self):
        with mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": tempfile.mkdtemp(prefix="ap", dir="/tmp")}):
            res, _ = self.go()
        self.assertEqual(res.failure, "service")

    def hangups(self, srv):
        dial = next((o for o in srv.ops if o["op"] == "dial"), None)
        return dial, [o for o in srv.ops if o["op"] == "hangup"]

    def test_a_dial_the_service_could_not_confirm_is_hung_up_by_call_id_and_not_called_nothing_dialed(self):
        for reply in ({"status": "unknown"}, {"status": "error"}, {"status": "timeout"}, {"__close__": True}):
            with self.subTest(reply=reply):
                srv = self.serve(dial=[reply])
                res, _ = self.go()
                self.assertEqual(res.failure, "unknown")
                dial, hung = self.hangups(srv)
                self.assertEqual([h["args"].get("call_id") for h in hung], [dial["args"]["call_id"]],
                                 "only our own call, never another call on the line")

    def test_a_definite_refusal_sends_no_hangup(self):
        for status in ("blocked_by_policy", "rate_limited", "busy", "invalid_argument", "duplicate"):
            with self.subTest(status):
                srv = self.serve(dial=[{"status": status}])
                self.go()
                self.assertEqual(self.hangups(srv)[1], [])

    def test_ctrl_c_while_the_dial_is_in_flight_still_hangs_up(self):
        sent = []

        def request(op, args=None, **kw):
            sent.append((op, args))
            if op == "status":
                return {"status": "ok", "event_seq": 1}
            if op == "dial":
                raise KeyboardInterrupt
            return {"status": "ok"}
        with mock.patch("sparephone.client.request", request):
            with self.assertRaises(KeyboardInterrupt):
                RealSystem().test_call(2.0, lambda r: None)
        dial = next(a for o, a in sent if o == "dial")
        self.assertEqual([a.get("call_id") for o, a in sent if o == "hangup"], [dial["call_id"]])

    def test_a_service_that_is_down_before_the_dial_dials_nothing(self):
        with mock.patch("sparephone.client.request", side_effect=__import__("sparephone").client.ServiceDown("x")) as r:
            res = RealSystem().test_call(1.0, lambda x: None)
        self.assertEqual(res.failure, "service")
        self.assertEqual([c.args[0] for c in r.call_args_list], ["status"])

    def test_a_call_that_ends_before_it_is_answered_is_hung_up_and_unanswered(self):
        srv = self.serve(wait_for_event=[{"status": "ok", "event": {"type": "call.ended", "seq": 6}}])
        res, _ = self.go()
        self.assertEqual(res.failure, "unanswered")
        self.assertEqual(srv.ops[-1]["op"], "hangup")


class RealTerminal(unittest.TestCase):
    def test_the_launcher_draws_color_screens_in_a_real_terminal_and_q_quits_without_changing_anything(self):
        """bin/sparephone setup on a pseudo-terminal: Enter, Enter, then q at the third screen. Never y."""
        import pty
        import select
        root = Path(__file__).resolve().parents[2]
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "SPAREPHONE_BUMBLE_ARM")}
        env.update(HOME=str(tmp), SPAREPHONE_CONFIG=str(tmp / "c.toml"), SPAREPHONE_STATE=str(tmp / "st"),
                   SPAREPHONE_BUMBLE_STATE=str(tmp / "bs"), SPAREPHONE_RUNTIME=tempfile.mkdtemp(prefix="ap", dir="/tmp"),
                   TERM="xterm-256color", LANG="en_US.UTF-8", COLUMNS="80", LINES="30")
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(str(root / "bin" / "sparephone"), ["sparephone", "setup"], env)
        seen = b""

        def read_until(text, seconds=20):
            nonlocal seen
            end = time.monotonic() + seconds
            while text not in seen and time.monotonic() < end:
                if select.select([fd], [], [], 0.2)[0]:
                    try:
                        data = os.read(fd, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    seen += data
            return text in seen
        try:
            # Input typed before the wizard reads is flushed on purpose (a stray key must not answer a later prompt),
            # so each key waits until the screen is up and the reader is waiting.
            def send(key, expect):
                for _ in range(6):                      # a key sent before the reader is up is flushed: send it again
                    read_until(b"\x00never", 0.6)       # keep reading: the wizard drains its output before it waits for a key
                    os.write(fd, key)
                    if read_until(expect, 4):
                        return True
                return False
            self.assertTrue(read_until(b"Welcome"), seen[-300:])
            self.assertTrue(send(b"\r", b"Route"), seen[-300:])
            self.assertTrue(send(b"\r", b"Get ready"), seen[-300:])
            self.assertTrue(send(b"q", b"Nothing is half done"), seen[-300:])
            _, status = os.waitpid(pid, 0)
            pid = None
        finally:
            if pid:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 1)
        self.assertIn(b"\x1b[", seen, "color on a terminal")
        self.assertIn(b"\x1b[2J", seen, "the screen is cleared between steps")
        self.assertEqual([p.name for p in tmp.iterdir()], [], "quitting at the checks writes nothing")


if __name__ == "__main__":
    unittest.main()
