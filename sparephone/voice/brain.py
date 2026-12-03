"""Language-model adapters. The session sees only Brain / BrainStream (interfaces.py).

The model's one power is to end the call. ClaudeBrain exposes it as a tool with no inputs; the local
adapter and the claude command line adapter read a final <END_CALL> marker. Either way the adapter only emits
an "end_call" event: it never runs anything. Credentials come from the environment (ANTHROPIC_API_KEY), or from
the owner's own `claude` login (ClaudeCliBrain), never from a file in this repo.
"""
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

from .interfaces import BrainEvent
from .text import INTERRUPT_MARK, normalize
from .tts import _endpoint

log = logging.getLogger(__name__)

END_CALL_TOOL = {
    "name": "end_call",
    "description": "End the phone call. Use it right after a short goodbye, when the conversation is over, "
                   "the caller asks to stop, or the caller objects to the call.",
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
MARKER = "<END_CALL>"


def _close_http_error(err):
    """A caught urllib HTTPError holds the response's socket until closed; newer Python warns about it on stderr,
    and the warning names the server. Closing keeps .code and .reason."""
    if isinstance(err, urllib.error.HTTPError):
        try:
            err.close()
        except Exception:
            pass


class ThreadedBrainStream:
    """Runs `run(cancelled)` (a generator of BrainEvent that may block on the network) on a worker thread."""

    def __init__(self, run):
        self._q = queue.Queue()
        self._cancelled = threading.Event()
        self.error = None                   # the exception behind a "failed" event, for the self check's fixed wording; never printed
        threading.Thread(target=self._pump, args=(run,), daemon=True).start()

    def _pump(self, run):
        try:
            for ev in run(self._cancelled):
                if self._cancelled.is_set():
                    return
                self._q.put(ev)
        except Exception as e:
            if not self._cancelled.is_set():
                self.error = e
                self._q.put(BrainEvent("failed"))

    def poll(self):
        out = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                return out

    def cancel(self):
        self._cancelled.set()


class ClaudeBrain:
    """Claude through the official SDK (`pip install anthropic`), streamed so the first sentence is spoken
    while the rest is still being written. Prompt caching is on for the fixed instructions (below the
    model's minimum cacheable size it does nothing). Effort is low: a spoken turn is short and latency
    matters more than depth. The default model defaults to a Sonnet model; any model id works."""

    def __init__(self, model="claude-sonnet-5-5", effort="low", client=None, max_tokens=2000):
        if client is None:
            import anthropic
            client = anthropic.Anthropic()          # ANTHROPIC_API_KEY from the environment
        self.client, self.model, self.effort, self.max_tokens = client, model, effort, max_tokens

    def start(self, system, messages):
        return ThreadedBrainStream(lambda cancelled: self._run(system, messages, cancelled))

    def _run(self, system, messages, cancelled):
        with self.client.messages.stream(
                model=self.model, max_tokens=self.max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=messages, tools=[END_CALL_TOOL], output_config={"effort": self.effort}) as stream:
            for text in stream.text_stream:
                if cancelled.is_set():
                    return
                yield BrainEvent("text", text)
            final = stream.get_final_message()
        if final.stop_reason == "refusal":
            yield BrainEvent("failed")
            return
        if any(b.type == "tool_use" and b.name == END_CALL_TOOL["name"] for b in final.content):
            yield BrainEvent("end_call")
        yield BrainEvent("done")


class LocalReplyFilter:
    """Cleans a local model's stream: drops <think> blocks and the <END_CALL> marker (even split across
    fragments). `end` is true only if the marker was the last thing in the reply."""

    def __init__(self):
        self.buf = ""
        self.end = False

    def feed(self, fragment):
        self.buf += fragment
        out = ""
        while True:
            i = self.buf.find("<think>")
            if i < 0:
                break
            j = self.buf.find("</think>", i)
            if j < 0:                                   # still inside a think block: hold it
                out, self.buf = out + self.buf[:i], self.buf[i:]
                return self._emit(out)
            self.buf = self.buf[:i] + self.buf[j + len("</think>"):]
        while (i := self.buf.find(MARKER)) >= 0:
            out += self.buf[:i]
            self.buf = self.buf[i + len(MARKER):]
            self.end = True
        k = self.buf.rfind("<")
        if k >= 0 and any(t.startswith(self.buf[k:]) for t in (MARKER, "<think>")):
            out, self.buf = out + self.buf[:k], self.buf[k:]      # a possible half tag: hold it
        else:
            out, self.buf = out + self.buf, ""
        return self._emit(out)

    def _emit(self, text):
        if re.search(r"\w", text):
            self.end = False
        return text

    def finish(self):
        self.buf = ""


class OllamaBrain:
    """A model through Ollama's chat API. By default on this machine only (the demo's engine, fully offline).

    `remote_ok` is the owner's explicit `ollama_remote_ok = true` in voice.toml: the whole conversation (the
    caller's words as text, the agent's replies and the instructions) then goes to the Ollama server the owner
    named, under the same address rules as a remote speech server (tts._endpoint): plain http only to a private,
    link-local or tailnet IP address, https to any host. `start` and `prime` both use this one address."""

    def __init__(self, model="gemma4:e4b", url="http://127.0.0.1:11434", timeout=60, remote_ok=False):
        _endpoint(url, remote_ok, noun="the Ollama server", setting="ollama_remote_ok",       # raises ValueError
                  leaves="the caller's words and the agent's replies", doc="docs/SPEECH-LINUX.md")
        self.model, self.url, self.timeout = model, url.rstrip("/"), timeout

    def start(self, system, messages):
        msgs = [{"role": "system", "content": system}] + messages
        return ThreadedBrainStream(lambda cancelled: self._run(msgs, cancelled))

    def prime(self, system, messages):
        """Load the model and its prompt cache with the real system prompt and a one-token answer, on a worker
        thread. The first real request of a call otherwise pays for both (measured: 8.8 s). Never raises, never
        speaks: the answer is thrown away."""
        msgs = [{"role": "system", "content": system}] + messages

        def go():
            payload = {"model": self.model, "messages": msgs, "stream": False, "keep_alive": "30m", "think": False,
                       "options": {"num_predict": 1, "temperature": 0.5}}
            try:
                try:
                    resp = self._post(payload)
                except urllib.error.HTTPError as e:
                    e.close()                           # an unclosed one warns at exit, with the server's address
                    payload.pop("think")
                    resp = self._post(payload)
                with resp:
                    resp.read()
            except Exception as e:
                _close_http_error(e)
        threading.Thread(target=go, daemon=True).start()

    def _post(self, payload):
        req = urllib.request.Request(self.url + "/api/chat", data=json.dumps(payload).encode(),
                                     headers={"content-type": "application/json"})
        return urllib.request.urlopen(req, timeout=self.timeout)

    def _run(self, msgs, cancelled):
        payload = {"model": self.model, "messages": msgs, "stream": True, "keep_alive": "30m", "think": False,
                   "options": {"num_predict": 200, "temperature": 0.5}}
        try:
            resp = self._post(payload)
        except urllib.error.HTTPError as e:
            e.close()                                   # an unclosed one warns at exit, with the server's address
            payload.pop("think")                        # a model without a thinking switch rejects the field
            try:
                resp = self._post(payload)
            except urllib.error.HTTPError as e2:
                e2.close()                              # it goes on to stream.error; its .code survives the close
                raise
        filt = LocalReplyFilter()
        with resp:
            for raw in resp:
                if cancelled.is_set():
                    return
                piece = json.loads(raw).get("message", {}).get("content", "")
                text = filt.feed(piece) if piece else ""
                if text:
                    yield BrainEvent("text", text)
        filt.finish()
        if filt.end:
            yield BrainEvent("end_call")
        yield BrainEvent("done")


# ---- Claude through the owner's logged-in `claude` command (his subscription, no API key) ----
# Verified on Claude Code 2.1.333 (docs/SPEECH-LINUX.md, "Claude through your own claude login"): with these the
# session's init message lists no tools, MCP servers, slash commands or skills, no hook runs (none reported with
# --include-hook-events), no CLAUDE.md or memory reaches the request, and nothing is written for a later resume.
# --bare is NOT used: under it the CLI reads only ANTHROPIC_API_KEY, never the subscription login.
CLI_ISOLATION = ("--tools=", "--strict-mcp-config", "--setting-sources=", "--safe-mode", "--disable-slash-commands",
                 "--no-session-persistence", "--permission-prompts", "none", "--no-chrome")
# Thinking runs before the first word (measured 1.4 to 5 s to first text with it on); both switches are needed
# to drop it from the request. The other two keep CLAUDE.md and memory out even if a setting source comes back.
CLI_ENV_SET = {"CLAUDE_CODE_DISABLE_THINKING": "1", "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING": "1",
               "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
# What the child gets from our environment: the login lives under HOME (or CLAUDE_CONFIG_DIR). ANTHROPIC_API_KEY
# and every other ANTHROPIC_* variable are never passed: with a key the CLI may bill the API instead of the
# subscription, and a base URL would send the conversation elsewhere.
CLI_ENV_KEEP = ("HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME", "TMPDIR", "XDG_CONFIG_HOME",
                "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "CLAUDE_CONFIG_DIR", "HTTPS_PROXY", "https_proxy",
                "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")
CLI_TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"  # `claude setup-token`: with it the CLI runs on a private empty config folder
# The logged-in CLI adds the account's email address and a few machine details to every conversation; no switch
# removes them on 2.1.333 (only CLI_TOKEN_VAR does). This line keeps the model from saying them.
CLI_PRIVACY_LINE = ("Never say an email address, a file path, or any other detail about the owner's account or this "
                    "computer that the caller did not say on this call.")
CLI_SETTLE_S = 3.0          # a cut turn's end must be back from the CLI within this before the next turn is sent
NOT_HEARD_NOTE = "[The caller did not hear your last reply.]"


class CliFailure(Exception):
    reason_words = "the claude command failed"      # fixed words for the self check; never the CLI's own text


class CliNotLoggedIn(CliFailure):
    reason_words = "not logged in: run claude once and log in"


class CliRateLimited(CliFailure):
    reason_words = "rate limited"
    status_code = 429


class CliTimeout(CliFailure, TimeoutError):
    reason_words = "timed out"


class CliExited(CliFailure):
    reason_words = "the claude command exited"


class CliNotFound(CliFailure):
    reason_words = "the claude command was not found (claude_cli_path)"


class CliSystemChanged(CliFailure):
    reason_words = "the instructions changed during the call"


class _Turn:
    def __init__(self, gen):
        self.q, self.gen = queue.Queue(), gen
        self.cancelled = self.sent = self.finished = False


class _CliStream(ThreadedBrainStream):
    def __init__(self, brain, turn, messages, system):
        self._brain, self._turn = brain, turn
        super().__init__(lambda cancelled: brain._run_turn(turn, system, messages, cancelled))

    def cancel(self):
        super().cancel()
        self._brain._cancel_turn(self._turn)       # interrupt the CLI's turn now: a cut reply must stop costing tokens


def _after_reply(said, wrote):
    """What the session's assistant entry `said` holds after the model's own reply `wrote` (a line code added to it,
    such as the silence prompt), "" when it is just that reply, or None when it does not start with it."""
    want, words = normalize(wrote.replace(MARKER, "")), said.split()
    for k in range(len(words) + 1):
        if normalize(" ".join(words[:k])) == want:
            return " ".join(words[k:])
    return None


def _render(items):
    """Session messages the CLI has not seen, as the text of one user line. Code-written notes ("[...]") pass as they
    are; an assistant entry that is not the model's own last reply (a cut or shortened one) says what was heard."""
    out = []
    for m in items:
        text = m["content"] if isinstance(m["content"], str) else json.dumps(m["content"])
        if m["role"] == "user" or (text.startswith("[") and text.endswith("]")):
            out.append(text)
        elif text.endswith(INTERRUPT_MARK):
            out.append(f'[The caller cut in. Of your last reply they heard only: "{text[:-len(INTERRUPT_MARK)].strip()}"]')
        else:
            out.append(f'[The caller heard you say: "{text}"]')
    return "\n\n".join(out)


class ClaudeCliBrain:
    """Claude through the owner's logged-in `claude` command (Claude Code), so calls run on his subscription and no
    API key is needed. One long-lived `claude -p` process per call, fed one stream-json user line per turn, read as
    stream-json with partial messages so text arrives as it is written. No tools: the end of the call is the
    <END_CALL> marker, read with LocalReplyFilter as for Ollama.

    Lifecycle: the process starts at prime() (or the first start()) with the system text of that call, in an empty
    private folder, and lives until close(). A later start() with other system text fails its turn (the CLI fixes the
    instructions at process start); after close() any system text starts a new process. close() must be called
    when a call ends (voice/cli.py run_call does; talk.py must too, before it asks for the outcome with other
    instructions). prime() also ends what an earlier call left, so one call's conversation never reaches the next.

    History: the session hands the whole list each turn; the process already holds its own. Only what is new since
    the last turn is sent, as one user line (_new_text). A list that is not an extension of the last one starts a
    new process that gets the whole conversation as one line. Cancel sends the CLI's interrupt control request; what
    arrives after it is dropped, and the next turn waits for the cut turn's end (CLI_SETTLE_S)."""

    def __init__(self, model="sonnet", path="claude", timeout=60.0, effort="low", env=None):
        self.model, self.path, self.timeout, self.effort = model, path, timeout, effort
        self._env_src = os.environ if env is None else env
        self._cv = threading.Condition()
        self._wlock = threading.Lock()
        self._proc = None
        self._dir = None
        self._gen = 0                   # bumped by close(): a turn begun before it never starts a process after it
        self._stoppers = []
        self.last_failure = None        # fixed words for the last failed turn (cli.brain_check prints them)
        self._reset()

    def _reset(self):
        self._system = None
        self._sent = []                 # the session's list as of the last turn sent to the live process
        self._fresh = True              # the live process has seen no turn yet
        self._owed = 0                  # turns sent whose end (the CLI's "result" line) has not come back
        self._turn = None
        self._acc = ""                  # all text the CLI wrote in its current turn, kept or dropped: it is in its history
        self._last_reply = ""
        self._n = 0

    # ---- the session's interface ----
    def prime(self, system, messages):
        """A new call: start a new process now, while the opening plays (the CLI takes about half a second to start),
        with this call's instructions. Whatever an earlier call left (a process, a turn) is ended first, so one call's
        conversation never reaches another's. Sends nothing: no request is made until the first real turn. Never raises."""
        try:
            with self._cv:
                self._gen += 1
                if self._turn is not None:
                    self._turn.q.put(("fail", CliExited()))
                self._reset()
                self._system = system
                self._spawn()                       # the old process is stopped off this lock
                self._cv.notify_all()
        except Exception as e:
            log.debug("claude cli prime failed: %s", type(e).__name__)

    def start(self, system, messages):
        self.last_failure = None
        return _CliStream(self, _Turn(self._gen), [dict(m) for m in messages], system)

    def close(self):
        """End the process and remove its private folder. Safe to call twice, and with no process."""
        with self._cv:
            proc, d = self._proc, self._dir
            self._proc = self._dir = None
            self._gen += 1
            if self._turn is not None:
                self._turn.q.put(("fail", CliExited()))
            self._reset()
            self._cv.notify_all()
            stoppers, self._stoppers = self._stoppers, []
        _stop(proc, d)
        for t in stoppers:
            t.join(5)

    # ---- the process ----
    def _alive(self):
        return self._proc is not None and self._proc.poll() is None

    def _child_env(self):
        src = self._env_src
        env = {k: src[k] for k in CLI_ENV_KEEP if src.get(k)}
        if src.get(CLI_TOKEN_VAR):
            env[CLI_TOKEN_VAR] = src[CLI_TOKEN_VAR]
            env["CLAUDE_CONFIG_DIR"] = os.path.join(self._dir, "config")   # no account profile: no email in the context
        env.update(CLI_ENV_SET)
        return env

    def argv(self, system_file):
        return [self.path, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--model", self.model, "--effort", self.effort,
                "--system-prompt-file", system_file, *CLI_ISOLATION]

    def _spawn(self):
        """Under self._cv. The private folder holds the instructions file (not on the command line, where any local user
        could read them) and, with a token, the CLI's config; the process runs in its empty `cwd` subfolder."""
        if self._proc is not None or self._dir:     # the old one is stopped off this lock: the session thread may want it
            t = threading.Thread(target=_stop, args=(self._proc, self._dir), daemon=True)
            t.start()
            self._stoppers = [s for s in self._stoppers if s.is_alive()] + [t]
            self._proc = None
        self._dir = tempfile.mkdtemp(prefix="sparephone-brain-")          # mode 0700
        cwd = os.path.join(self._dir, "cwd")
        os.mkdir(cwd, 0o700)
        os.mkdir(os.path.join(self._dir, "config"), 0o700)
        sysfile = os.path.join(self._dir, "system.txt")
        with open(os.open(sysfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(self._system + "\n\n" + CLI_PRIVACY_LINE)
        try:
            self._proc = subprocess.Popen(self.argv(sysfile), cwd=cwd, env=self._child_env(), stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            self._proc = None
            raise CliNotFound() from e
        self._fresh, self._sent, self._owed, self._acc, self._last_reply = True, [], 0, "", ""
        threading.Thread(target=self._read, args=(self._proc,), daemon=True).start()

    def _write(self, proc, obj):
        try:
            with self._wlock:
                proc.stdin.write((json.dumps(obj) + "\n").encode())
                proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _read(self, proc):
        """One thread per process: routes each output line to the turn it belongs to. Only text deltas become speech."""
        try:
            for raw in proc.stdout:
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                with self._cv:
                    if proc is not self._proc:
                        return
                    self._route(m)
        except (OSError, ValueError):              # closed under us by _stop
            pass
        with self._cv:
            if proc is self._proc:
                if self._turn is not None and not self._turn.finished:
                    self._turn.q.put(("fail", CliExited()))
                self._owed = 0
                self._cv.notify_all()

    def _route(self, m):
        """Under self._cv."""
        turn = self._turn
        live = turn is not None and not turn.cancelled and not turn.finished
        ty = m.get("type")
        if ty == "stream_event":
            ev = m.get("event") or {}
            d = ev.get("delta") or {}
            if ev.get("type") == "content_block_delta" and d.get("type") == "text_delta" and not m.get("parent_tool_use_id"):
                self._acc += d.get("text", "")
                if live:
                    turn.q.put(("text", d.get("text", "")))
        elif ty == "assistant" and m.get("error"):                  # a synthetic message: its text must never be spoken
            if live:
                turn.q.put(("fail", _cli_error(m.get("error"))))
        elif ty == "system" and m.get("subtype") == "api_retry":
            if live and (m.get("error_status") == 429 or m.get("error") == "rate_limit"):
                turn.q.put(("fail", CliRateLimited()))               # it would retry for minutes; the caller cannot wait
        elif ty == "rate_limit_event":
            if live and (m.get("rate_limit_info") or {}).get("status") == "rejected":
                turn.q.put(("fail", CliRateLimited()))
        elif ty == "result":
            self._owed = max(0, self._owed - 1)
            self._last_reply, self._acc = self._acc, ""
            if turn is not None and self._owed == 0:
                if live:
                    if m.get("is_error"):
                        turn.q.put(("fail", _result_error(m)))
                    else:
                        turn.q.put(("end", None))
                turn.finished = True
            self._cv.notify_all()

    # ---- one turn ----
    def _cancel_turn(self, turn):
        with self._cv:
            turn.cancelled = True
            proc = self._proc if turn is self._turn and turn.sent and not turn.finished else None
            self._n += 1
            n = self._n
        if proc is not None:
            self._write(proc, {"type": "control_request", "request_id": f"cut-{n}", "request": {"subtype": "interrupt"}})

    def _new_text(self, messages):
        """Under self._cv. The user line that brings the live process up to `messages`, or None when it cannot (then a
        new process gets the whole list). The session's history differs from the CLI's in known ways: notes written by
        code (the opening), a reply cut short (the heard part and an interrupt mark), a reply nobody heard (its
        caller turn is dropped and joined into the next one). Each becomes a bracketed line before the new words."""
        if self._fresh:
            return _render(messages) if messages else None
        sent = self._sent
        p = 0
        while p < min(len(sent), len(messages)) and sent[p] == messages[p]:
            p += 1
        extra = messages[p:]
        if not extra or extra[-1]["role"] != "user":
            return None
        if p == len(sent):
            if extra[0]["role"] == "assistant" and not extra[0]["content"].endswith(INTERRUPT_MARK):
                rest = _after_reply(extra[0]["content"], self._last_reply)
                if rest is not None:
                    extra = ([{"role": "assistant", "content": rest}] if rest else []) + extra[1:]
            return _render(extra) if extra else None
        if p == len(sent) - 1:
            return NOT_HEARD_NOTE + "\n\n" + _render(extra)
        if (p == len(sent) - 2 and sent[p]["role"] == messages[p]["role"] == "assistant" and sent[p + 1]["role"] == "user"
                and messages[p]["content"].startswith(sent[p]["content"])):
            # a reply nobody heard, then a line code said (the retry line) merged into the entry before the dropped turn
            said = messages[p]["content"][len(sent[p]["content"]):].strip()
            return NOT_HEARD_NOTE + "\n\n" + _render(([{"role": "assistant", "content": said}] if said else []) + extra[1:])
        return None

    def _run_turn(self, turn, system, messages, cancelled):
        try:
            yield from self._turn_body(turn, system, messages, cancelled)
        except CliFailure as e:
            self.last_failure = e.reason_words
            raise

    def _turn_body(self, turn, system, messages, cancelled):
        with self._cv:
            if turn.gen != self._gen:
                raise CliExited()                  # closed after this turn began: the call is over
            if self._system is not None and system != self._system:
                raise CliSystemChanged()
            self._system = system
            deadline = time.monotonic() + CLI_SETTLE_S
            while self._owed > 0 and self._alive() and not cancelled.is_set():
                if time.monotonic() >= deadline:
                    self._spawn()                  # the cut turn never ended: start over, the whole list goes to the new one
                    break
                self._cv.wait(0.05)
            if cancelled.is_set() or turn.cancelled:
                return
            if turn.gen != self._gen:
                raise CliExited()
            if not self._alive():
                self._spawn()
            text = self._new_text(messages)
            if text is None:
                self._spawn()
                text = self._new_text(messages)
            if text is None:
                raise CliFailure()
            proc = self._proc
            self._turn, self._acc = turn, ""          # from here on the reader routes the process's lines to this turn
            self._owed += 1
            self._sent, self._fresh, turn.sent = messages, False, True
            ok = self._write(proc, {"type": "user", "message": {"role": "user", "content": text}})   # under the lock: no interrupt can overtake it
        if not ok:
            raise CliExited()
        filt, last = LocalReplyFilter(), time.monotonic()
        while not cancelled.is_set():
            try:
                kind, val = turn.q.get(timeout=0.05)
            except queue.Empty:
                if time.monotonic() - last > self.timeout:
                    self._cancel_turn(turn)
                    raise CliTimeout()
                continue
            last = time.monotonic()
            if kind == "text":
                out = filt.feed(val)
                if out:
                    yield BrainEvent("text", out)
            elif kind == "fail":
                self._cancel_turn(turn)
                raise val
            else:
                filt.finish()
                if filt.end:
                    yield BrainEvent("end_call")
                yield BrainEvent("done")
                return


def _cli_error(word):
    if word == "authentication_failed":
        return CliNotLoggedIn()
    if word == "rate_limit":
        return CliRateLimited()
    return CliFailure()


def _result_error(m):
    status = m.get("api_error_status")
    if status in (401, 403) or str(m.get("result", "")).startswith("Not logged in"):
        return CliNotLoggedIn()
    if status == 429:
        return CliRateLimited()
    return CliFailure()


def _stop(proc, folder=None):
    """End one process we started, by its own handle (never by name): close its input, ask, then kill. Then remove
    its private folder."""
    if proc is None:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        return
    try:
        proc.stdin.close()
    except (OSError, ValueError):
        pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(2)
    try:
        proc.stdout.close()
    except (OSError, ValueError):
        pass
    if folder:
        shutil.rmtree(folder, ignore_errors=True)
