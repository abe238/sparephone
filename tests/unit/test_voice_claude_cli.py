"""brain = "claude-cli": Claude through the owner's logged-in `claude` command. No real CLI here: a fake `claude` (a
small Python script written to a temp folder) speaks the stream-json protocol with the message shapes recorded from
Claude Code 2.1.333 (ids and personal data removed), logs what it was given, and acts out each case."""
import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone.voice import brain as B, cli, config  # noqa: E402

FAKE = r'''
import json, os, queue, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__))
plan = json.load(open(os.path.join(HERE, "plan.json")))
LOG = os.path.join(HERE, "log.jsonl")
SID = "00000000-0000-4000-8000-000000000000"

def log(**k):
    with open(LOG, "a") as f:
        f.write(json.dumps(k) + "\n")

def out(m):
    m.setdefault("session_id", SID)
    sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()

def ev(e):
    out({"type": "stream_event", "event": e, "parent_tool_use_id": None, "uuid": "u", "api_message_id": "msg_x"})

log(kind="start", pid=os.getpid(), argv=sys.argv[1:], cwd=os.getcwd(), cwd_files=os.listdir("."),
    cwd_mode=oct(os.stat(".").st_mode & 0o777), env=dict(os.environ),
    system=open(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read() if "--system-prompt-file" in sys.argv else None)
inbox = queue.Queue()

def reader():
    for line in sys.stdin:
        m = json.loads(line)
        log(kind="stdin", msg=m)
        inbox.put(m)
    inbox.put(None)

threading.Thread(target=reader, daemon=True).start()
turn = 0
while True:
    m = inbox.get()
    if m is None:
        sys.exit(0)
    if m.get("type") == "control_request":
        out({"type": "control_response", "response": {"subtype": "success", "request_id": m["request_id"], "response": {"still_queued": []}}})
        continue
    step = plan["turns"][min(turn, len(plan["turns"]) - 1)]
    turn += 1
    out({"type": "system", "subtype": "init", "cwd": "/x", "tools": [], "mcp_servers": [], "model": "claude-test",
         "permissionMode": "default", "slash_commands": [], "apiKeySource": "none", "skills": [], "plugins": []})
    out({"type": "system", "subtype": "status", "status": "requesting"})
    kind = step.get("kind", "reply")
    if kind == "exit":
        sys.exit(1)
    if kind == "hang":
        continue
    if kind == "auth":
        out({"type": "assistant", "message": {"model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": "Not logged in · Please run /login"}]}, "error": "authentication_failed", "is_api_error_message": True})
        out({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login", "terminal_reason": "api_error", "api_error_status": None})
        continue
    if kind == "429":
        for i in range(1, 4):
            out({"type": "system", "subtype": "api_retry", "attempt": i, "max_retries": 10, "retry_delay_ms": 1000, "error_status": 429, "error": "rate_limit"})
            time.sleep(0.2)
            if not inbox.empty():
                break
        cut = inbox.get()
        if cut and cut.get("type") == "control_request":
            out({"type": "control_response", "response": {"subtype": "success", "request_id": cut["request_id"], "response": {}}})
        out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "", "terminal_reason": "aborted_streaming"})
        continue
    ev({"type": "message_start", "message": {"model": "claude-test", "id": "msg_x", "type": "message", "role": "assistant", "content": []}})
    ev({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    said, cut = "", None
    for chunk in step["chunks"]:
        if not inbox.empty():
            nxt = inbox.queue[0]
            if nxt and nxt.get("type") == "control_request":
                cut = inbox.get()
                break
        ev({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": chunk}})
        said += chunk
        time.sleep(step.get("delay", 0))
    if cut is not None:
        out({"type": "control_response", "response": {"subtype": "success", "request_id": cut["request_id"], "response": {"still_queued": []}}})
        out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": said}]}})
        out({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}})
        out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "", "terminal_reason": "aborted_streaming"})
        continue
    out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": said}]}})
    ev({"type": "content_block_stop", "index": 0})
    ev({"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}})
    ev({"type": "message_stop"})
    out({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": said, "stop_reason": "end_turn", "terminal_reason": "completed"})
'''

SYSTEM = "You are a test assistant. Say short things."
CALL_START = {"role": "user", "content": "[The call has just connected.]"}
OPENING = {"role": "assistant", "content": "[Already spoken by the system, do not repeat: the opening.]"}


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                  # a zombie (exited, not yet reaped by its parent) counts as gone
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.exe = self.dir / "claude"
        self.exe.write_text(f"#!{sys.executable}\n" + FAKE)
        self.exe.chmod(self.exe.stat().st_mode | stat.S_IXUSR)
        self.plan([{"chunks": ["Hello", " there."]}])
        self.env = {"HOME": str(self.dir), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "ANTHROPIC_API_KEY": "sk-test-not-a-key", "ANTHROPIC_BASE_URL": "http://example.invalid",
                    "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x", "SOME_OTHER": "y"}
        self.brains = []

    def tearDown(self):
        for b in self.brains:
            b.close()
        for rec in self.log("start"):
            self.assertFalse(alive(rec["pid"]), "a claude process was left running")
        self.tmp.cleanup()

    def plan(self, turns):
        (self.dir / "plan.json").write_text(json.dumps({"turns": turns}))

    def brain(self, **kw):
        b = B.ClaudeCliBrain(model="test-model", path=str(self.exe), env=self.env, **kw)
        self.brains.append(b)
        return b

    def log(self, kind=None):
        p = self.dir / "log.jsonl"
        recs = [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
        return [r for r in recs if kind is None or r["kind"] == kind]

    def sent_lines(self):
        return [r["msg"]["message"]["content"] for r in self.log("stdin") if r["msg"]["type"] == "user"]

    def run_turn(self, b, messages, system=SYSTEM, limit=5.0, cancel_after_first=False):
        s = b.start(system, messages)
        evs, t0 = [], time.monotonic()
        while time.monotonic() - t0 < limit:
            for ev in s.poll():
                evs.append(ev)
                if cancel_after_first and ev.kind == "text":
                    s.cancel()
                    return evs, s
                if ev.kind in ("done", "failed"):
                    return evs, s
            time.sleep(0.005)
        s.cancel()
        return evs + ["timeout"], s

    def text(self, evs):
        return "".join(e.text for e in evs if getattr(e, "kind", "") == "text")

    def kinds(self, evs):
        return [getattr(e, "kind", e) for e in evs]


class Launch(CliCase):
    def test_flags_isolation_and_no_bare(self):
        b = self.brain()
        evs, _ = self.run_turn(b, [CALL_START, OPENING, {"role": "user", "content": "hi"}])
        self.assertEqual(self.kinds(evs)[-1], "done")
        argv = self.log("start")[0]["argv"]
        for flag in ("-p", "--verbose", "--include-partial-messages", "--strict-mcp-config", "--safe-mode",
                     "--disable-slash-commands", "--no-session-persistence", "--no-chrome", "--tools=", "--setting-sources="):
            self.assertIn(flag, argv)
        self.assertNotIn("--bare", argv)
        self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--model") + 1], "test-model")
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertNotIn("--system-prompt", argv)                      # the instructions never sit on the command line
        self.assertFalse(any(SYSTEM in a for a in argv))
        self.assertTrue(self.log("start")[0]["system"].startswith(SYSTEM + "\n\n"))
        self.assertIn(B.CLI_PRIVACY_LINE, self.log("start")[0]["system"])

    def test_cwd_is_an_empty_private_folder_and_is_removed(self):
        b = self.brain()
        self.run_turn(b, [{"role": "user", "content": "hi"}])
        rec = self.log("start")[0]
        self.assertEqual(rec["cwd_files"], [])
        self.assertEqual(rec["cwd_mode"], "0o700")
        self.assertEqual(oct(os.stat(Path(rec["cwd"]).parent).st_mode & 0o777), "0o700")
        b.close()
        self.assertFalse(Path(rec["cwd"]).parent.exists())

    def test_child_env_has_no_api_key_and_only_what_the_cli_needs(self):
        b = self.brain()
        self.run_turn(b, [{"role": "user", "content": "hi"}])
        env = self.log("start")[0]["env"]
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertFalse([k for k in env if k.startswith("ANTHROPIC_")])
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("SOME_OTHER", env)
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)                     # the normal login: the CLI's own folder
        self.assertEqual(env["HOME"], self.env["HOME"])
        self.assertEqual(env["CLAUDE_CODE_DISABLE_THINKING"], "1")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING"], "1")

    def test_a_setup_token_runs_on_a_private_empty_config_folder(self):
        self.env[B.CLI_TOKEN_VAR] = "tok-test"
        b = self.brain()
        self.run_turn(b, [{"role": "user", "content": "hi"}])
        rec = self.log("start")[0]
        self.assertEqual(rec["env"][B.CLI_TOKEN_VAR], "tok-test")
        self.assertEqual(Path(rec["env"]["CLAUDE_CONFIG_DIR"]).parent, Path(rec["cwd"]).parent)

    def test_prime_starts_the_process_and_sends_nothing(self):
        b = self.brain()
        b.prime(SYSTEM, [CALL_START])
        t0 = time.monotonic()
        while not self.log("start") and time.monotonic() - t0 < 5:
            time.sleep(0.01)
        time.sleep(0.1)
        self.assertEqual(len(self.log("start")), 1)
        self.assertEqual(self.log("stdin"), [])
        evs, _ = self.run_turn(b, [CALL_START, OPENING, {"role": "user", "content": "hi"}])
        self.assertEqual(self.kinds(evs)[-1], "done")
        self.assertEqual(len(self.log("start")), 1)                    # the primed process served the turn

    def test_close_kills_the_process(self):
        self.plan([{"kind": "hang"}])
        b = self.brain()
        b.prime(SYSTEM, [CALL_START])
        t0 = time.monotonic()
        while not self.log("start") and time.monotonic() - t0 < 5:
            time.sleep(0.01)
        pid = self.log("start")[0]["pid"]
        self.assertTrue(alive(pid))
        b.close()
        self.assertFalse(alive(pid))
        b.close()                                                      # twice is fine


class Turns(CliCase):
    def test_streams_text_as_it_arrives_then_done(self):
        self.plan([{"chunks": ["One. ", "Two. ", "Three."], "delay": 0.3}])
        b = self.brain()
        s = b.start(SYSTEM, [{"role": "user", "content": "count"}])
        t0, first, evs = time.monotonic(), None, []
        while time.monotonic() - t0 < 5 and not any(e.kind == "done" for e in evs):
            got = s.poll()
            if got and first is None:
                first = time.monotonic() - t0
            evs += got
            time.sleep(0.005)
        self.assertEqual(self.text(evs), "One. Two. Three.")
        self.assertEqual(self.kinds(evs)[-1], "done")
        self.assertGreater(len([e for e in evs if e.kind == "text"]), 1)
        self.assertLess(first, 0.5 + 0.3 * 2)                         # before the last chunk was written

    def test_end_marker_split_across_chunks(self):
        self.plan([{"chunks": ["Goodbye now. <END_", "CALL>"]}])
        b = self.brain()
        evs, _ = self.run_turn(b, [{"role": "user", "content": "bye"}])
        self.assertEqual(self.text(evs).strip(), "Goodbye now.")
        self.assertEqual(self.kinds(evs)[-2:], ["end_call", "done"])

    def test_only_new_turns_are_sent(self):
        self.plan([{"chunks": ["Hi, this is the assistant."]}, {"chunks": ["Sure."]}])
        b = self.brain()
        m1 = [CALL_START, OPENING, {"role": "user", "content": "who is this"}]
        evs, _ = self.run_turn(b, m1)
        reply = self.text(evs)
        m2 = m1 + [{"role": "assistant", "content": reply}, {"role": "user", "content": "can you help"}]
        evs, _ = self.run_turn(b, m2)
        self.assertEqual(self.text(evs), "Sure.")
        lines = self.sent_lines()
        self.assertEqual(lines[0], "[The call has just connected.]\n\n" + OPENING["content"] + "\n\nwho is this")
        self.assertEqual(lines[1], "can you help")
        self.assertEqual(len(self.log("start")), 1)

    def test_cancel_interrupts_and_the_next_turn_is_clean_and_in_sync(self):
        self.plan([{"chunks": [f"w{i} " for i in range(40)], "delay": 0.05}, {"chunks": ["Fresh answer."]}])
        b = self.brain()
        m1 = [CALL_START, OPENING, {"role": "user", "content": "talk a lot"}]
        evs, s = self.run_turn(b, m1, cancel_after_first=True)
        heard = self.text(evs)
        self.assertTrue(heard.startswith("w0"))
        # the session keeps the heard part with its interrupt mark (session._remember), then the caller's new turn
        m2 = m1 + [{"role": "assistant", "content": f"{heard.strip()} [interrupted by caller]"},
                   {"role": "user", "content": "stop, one thing"}]
        evs2, _ = self.run_turn(b, m2)
        self.assertEqual(self.text(evs2), "Fresh answer.")              # nothing left over from the cut turn
        self.assertEqual(self.kinds(evs2)[-1], "done")
        ctl = [r["msg"] for r in self.log("stdin") if r["msg"]["type"] == "control_request"]
        self.assertEqual(ctl[0]["request"], {"subtype": "interrupt"})
        self.assertEqual(self.sent_lines()[1],
                         f'[The caller cut in. Of your last reply they heard only: "{heard.strip()}"]\n\nstop, one thing')
        self.assertEqual(len(self.log("start")), 1)

    def test_a_reply_nobody_heard_is_said_so(self):
        self.plan([{"chunks": ["First."]}, {"chunks": ["Second."]}])
        b = self.brain()
        m1 = [CALL_START, OPENING, {"role": "user", "content": "hello"}]
        self.run_turn(b, m1)
        # the caller spoke on while the model worked (a joined turn, the shape CallSession hands over): the reply was
        # cancelled unheard, the turn was never remembered, and its words come back joined with the new ones
        m2 = [CALL_START, OPENING, {"role": "user", "content": "hello, are you there"}]
        evs, _ = self.run_turn(b, m2)
        self.assertEqual(self.text(evs), "Second.")
        self.assertEqual(self.sent_lines()[1], B.NOT_HEARD_NOTE + "\n\nhello, are you there")

    def test_a_failed_reply_then_the_retry_line(self):
        self.plan([{"kind": "exit"}])
        b = self.brain()
        m1 = [CALL_START, OPENING, {"role": "user", "content": "hello there"}]
        b.prime(SYSTEM, [CALL_START])
        self.run_turn(b, m1)                                           # fails: the process exits
        self.plan([{"chunks": ["Yes, here."]}])
        # CallSession's shape after a failed reply: the turn is not remembered, the retry line merges into the entry before
        retry = "Sorry, could you say that again?"
        m2 = [CALL_START, {"role": "assistant", "content": OPENING["content"] + " " + retry}, {"role": "user", "content": "anyone?"}]
        evs, _ = self.run_turn(b, m2)
        self.assertEqual(self.text(evs), "Yes, here.")
        self.assertEqual(len(self.log("start")), 2)                    # the exit started a new one: the whole call again
        self.assertIn(retry, self.sent_lines()[-1])

    def test_a_retry_line_after_a_reply_nobody_heard_keeps_the_process(self):
        self.plan([{"chunks": ["First."]}, {"chunks": ["Second."]}])
        b = self.brain()
        m1 = [CALL_START, OPENING, {"role": "user", "content": "hello there"}]
        self.run_turn(b, m1)
        retry = "Sorry, could you say that again?"
        m2 = [CALL_START, {"role": "assistant", "content": OPENING["content"] + " " + retry}, {"role": "user", "content": "anyone?"}]
        evs, _ = self.run_turn(b, m2)
        self.assertEqual(self.text(evs), "Second.")
        self.assertEqual(len(self.log("start")), 1)
        self.assertEqual(self.sent_lines()[-1], f'{B.NOT_HEARD_NOTE}\n\n[The caller heard you say: "{retry}"]\n\nanyone?')

    def test_a_line_code_added_after_the_reply_is_sent_alone(self):
        self.plan([{"chunks": ["Reply one."]}, {"chunks": ["Welcome back."]}])
        b = self.brain()
        m1 = [CALL_START, OPENING, {"role": "user", "content": "hello"}]
        self.run_turn(b, m1)
        # the silence prompt merges into the spoken reply (CallSession._remember)
        m2 = m1 + [{"role": "assistant", "content": "Reply one. Are you still there?"}, {"role": "user", "content": "sorry, yes"}]
        self.run_turn(b, m2)
        self.assertEqual(self.sent_lines()[-1], '[The caller heard you say: "Are you still there?"]\n\nsorry, yes')

    def test_each_call_gets_its_own_process_even_without_close(self):
        self.plan([{"chunks": ["Call one."]}, {"chunks": ["Call two."]}])
        b = self.brain()
        b.prime(SYSTEM, [CALL_START])
        self.run_turn(b, [CALL_START, OPENING, {"role": "user", "content": "first callee"}])
        self.plan([{"chunks": ["Call two."]}])                         # what the next process says
        b.prime("Another brief.", [CALL_START])                       # the next call, as talk.py reuses one brain
        evs, _ = self.run_turn(b, [CALL_START, OPENING, {"role": "user", "content": "second callee"}], system="Another brief.")
        self.assertEqual(self.text(evs), "Call two.")
        starts = self.log("start")
        self.assertEqual(len(starts), 2)
        self.assertNotEqual(starts[0]["pid"], starts[1]["pid"])
        self.assertNotIn("first callee", self.sent_lines()[-1])
        b.close()
        self.assertFalse(alive(starts[0]["pid"]))

    def test_a_rewritten_history_starts_over_with_the_whole_conversation(self):
        self.plan([{"chunks": ["A."]}, {"chunks": ["B."]}, {"chunks": ["C."]}])
        b = self.brain()
        m1 = [CALL_START, OPENING, {"role": "user", "content": "one"}]
        self.run_turn(b, m1)
        m2 = m1 + [{"role": "assistant", "content": "A."}, {"role": "user", "content": "two"}]
        self.run_turn(b, m2)
        m3 = [CALL_START, {"role": "assistant", "content": "something else"}, {"role": "user", "content": "three"}]
        evs, _ = self.run_turn(b, m3)
        self.assertEqual(self.kinds(evs)[-1], "done")
        starts = self.log("start")
        self.assertEqual(len(starts), 2)
        self.assertEqual(self.sent_lines()[-1], '[The call has just connected.]\n\n[The caller heard you say: "something else"]\n\nthree')

    def test_a_different_system_text_is_refused_until_close(self):
        b = self.brain()
        self.run_turn(b, [{"role": "user", "content": "hi"}])
        evs, s = self.run_turn(b, [{"role": "user", "content": "hi"}], system="Other instructions.")
        self.assertEqual(self.kinds(evs), ["failed"])
        self.assertIsInstance(s.error, B.CliSystemChanged)
        b.close()
        evs, _ = self.run_turn(b, [{"role": "user", "content": "hi"}], system="Other instructions.")
        self.assertEqual(self.kinds(evs)[-1], "done")
        self.assertTrue(self.log("start")[-1]["system"].startswith("Other instructions."))


class Failures(CliCase):
    def check_fail(self, plan, exc, words, **kw):
        self.plan(plan)
        b = self.brain(**kw)
        evs, s = self.run_turn(b, [{"role": "user", "content": "hi"}])
        self.assertEqual(self.kinds(evs), ["failed"])
        self.assertIsInstance(s.error, exc)
        self.assertEqual(s.error.reason_words, words)
        self.assertEqual(b.last_failure, words)
        return b

    def test_process_exit(self):
        self.check_fail([{"kind": "exit"}], B.CliExited, "the claude command exited")

    def test_timeout(self):
        self.check_fail([{"kind": "hang"}], B.CliTimeout, "timed out", timeout=0.5)

    def test_not_logged_in_is_never_spoken(self):
        self.check_fail([{"kind": "auth"}], B.CliNotLoggedIn, "not logged in: run claude once and log in")

    def test_rate_limit_fails_at_once_and_interrupts_the_retries(self):
        self.check_fail([{"kind": "429"}], B.CliRateLimited, "rate limited")
        time.sleep(0.5)
        ctl = [r["msg"] for r in self.log("stdin") if r["msg"]["type"] == "control_request"]
        self.assertEqual(ctl[0]["request"], {"subtype": "interrupt"})

    def test_missing_command(self):
        b = B.ClaudeCliBrain(path=str(self.dir / "no-such-claude"), env=self.env)
        self.brains.append(b)
        evs, s = self.run_turn(b, [{"role": "user", "content": "hi"}])
        self.assertEqual(self.kinds(evs), ["failed"])
        self.assertIsInstance(s.error, B.CliNotFound)

    def test_after_an_exit_the_next_turn_starts_a_new_process(self):
        self.plan([{"kind": "exit"}])
        b = self.brain()
        self.run_turn(b, [{"role": "user", "content": "hi"}])
        self.plan([{"chunks": ["Back."]}])
        evs, _ = self.run_turn(b, [{"role": "user", "content": "hi again"}])
        self.assertEqual(self.text(evs), "Back.")
        self.assertEqual(len(self.log("start")), 2)


class Check(CliCase):
    def cfg(self):
        return config.from_dict({"brain": "claude-cli", "owner_name": "Sam", "callback_number": "+15555550100"})

    def test_config_accepts_the_brain_and_its_settings(self):
        cfg = config.from_dict({"brain": "claude-cli", "claude_cli_model": "haiku", "claude_cli_path": "/usr/bin/claude",
                                "owner_name": "Sam", "callback_number": "+15555550100"})
        self.assertEqual((cfg.brain, cfg.claude_cli_model, cfg.claude_cli_path), ("claude-cli", "haiku", "/usr/bin/claude"))
        self.assertEqual((config.VoiceConfig().claude_cli_path, config.VoiceConfig().claude_cli_model), ("claude", "sonnet"))
        with self.assertRaises(config.ConfigError):
            config.from_dict({"brain": "claude-api-cli"})

    def test_brain_check_passes_says_the_text_leaves_and_closes_the_process(self):
        b = self.brain()
        out = cli.brain_check(self.cfg(), (None, b, None, None, False))
        self.assertEqual(out[0][0], "ok", out)
        self.assertIn(("info", cli.CLAUDE_CLI_NOTE), out)
        self.assertIsNone(b._proc)
        for rec in self.log("start"):
            self.assertFalse(alive(rec["pid"]))
        system = self.log("start")[0]["system"]
        self.assertIn(config.END_MARKER, system)                      # no end_call tool: the marker rule

    def test_brain_check_names_not_logged_in(self):
        self.plan([{"kind": "auth"}])
        b = self.brain()
        out = cli.brain_check(self.cfg(), (None, b, None, None, False))
        self.assertEqual(out[0][0], "FAIL")
        self.assertIn("not logged in", out[0][1])
        self.assertNotIn("/login", out[0][1])                          # fixed words, not the CLI's own message
        self.assertIsNone(b._proc)


if __name__ == "__main__":
    unittest.main()
