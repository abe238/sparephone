"""The one door between the setup wizard and the machine.

Every action that touches the system goes through a `System`: running a command, downloading a file, reading a
key or a hidden number, pairing, asking the service for its state, placing the test call, and drawing a screen.
`RealSystem` does it for real. The tests use a fake (tests/unit/wizard_fake.py) with the same methods, so the
whole flow runs with no hardware, no network and no terminal.

The wizard's own files (the service config, the firmware, the progress note) are written by the flow itself, in
the folders sparephone.paths and the probe's state path name, so tests point them at temp folders with the same
environment variables the service uses.
"""
import getpass
import os
import platform
import queue
import re
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .. import client, paths

REPO = Path(__file__).resolve().parents[2]
DANGER_FLAG = "--i-understand-this-can-crash-the-mac"
FIRMWARE_LIMIT = 1 << 20          # no firmware file here is near 1 MB; a bigger download is refused


def mac_state_dir():
    """Where the Mac probe keeps its markers, keys and firmware (the same rule as probe.util.default_state)."""
    return paths.bumble_state_dir()


@dataclass
class Host:
    os: str                  # "mac", "linux" or "other"
    arch: str = ""
    pacman: bool = False     # the one package manager this wizard knows how to name packages for


@dataclass
class Result:
    rc: int
    out: str = ""


@dataclass
class Cmd:
    """One command of a fix. `{tmp}` in an argument becomes a fresh temporary folder when it runs."""
    argv: tuple
    cwd: str = None


@dataclass
class CallResult:
    """What the test call reached. `stages` maps dial, ring, answer, tones, hangup to True, False or None
    (None: not reached). `failure` is a short code: unanswered, blocked, rate_limited, service, error."""
    stages: dict = field(default_factory=dict)
    failure: str = None
    detail: str = ""


class System:
    """The interface. Every method is the whole contract; a fake only has to answer these."""

    root = REPO

    def host(self): raise NotImplementedError
    def have(self, program): raise NotImplementedError
    def run(self, argv, cwd=None, timeout=120): raise NotImplementedError          # -> Result, output captured
    def run_tty(self, argv, cwd=None): raise NotImplementedError                   # -> exit code, terminal shared
    def download(self, url, dest): raise NotImplementedError                       # raises OSError on failure
    def show(self, lines): raise NotImplementedError
    def key(self): raise NotImplementedError                                       # "enter" "esc" "left" ... or a letter
    def secret(self, prompt): raise NotImplementedError
    def line(self, prompt): raise NotImplementedError                              # one visible typed line
    def stage_passed(self, stage): raise NotImplementedError                       # Mac probe marker
    def pair_linux(self, on_code, on_device): raise NotImplementedError            # -> paired|declined|other_device|timeout|failed
    def now(self): raise NotImplementedError                                       # seconds, only differences matter
    def sleep(self, seconds): raise NotImplementedError
    def service_state(self): raise NotImplementedError                             # -> status dict, or None when down
    def test_call(self, wait, progress): raise NotImplementedError                 # -> CallResult
    def tempdir(self): raise NotImplementedError

    def folders(self):
        """paths.report() on a real machine: which folder names are in use. A fake that does not care answers {}."""
        return {}

    def speech_text(self):
        """The Speech row of status and doctor: one line, no model loaded. A fake that does not care answers None
        (no row)."""
        return None


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x01|\x02")
_ADDR = re.compile(r"\b([0-9A-F]{2}(?::[0-9A-F]{2}){5})\b")
_DEVICE = re.compile(r"Device ([0-9A-F]{2}(?::[0-9A-F]{2}){5})\b ?(.*)")
_PROMPT = re.compile(r"(?:Confirm passkey \d{6}|Authorize service \S+) \(yes/no\)")
_ADDR_LIKE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
_AUTHORIZE = re.compile(r"Authorize service \S+ \(yes/no\)")


class RealSystem(System):
    def __init__(self, out=None, inp=None):
        self.out = out or sys.stdout
        self.inp = inp or sys.stdin
        self.tty = bool(getattr(self.inp, "isatty", lambda: False)()) and bool(getattr(self.out, "isatty", lambda: False)())

    # ----- the machine -----

    def host(self):
        name = platform.system()
        arch = platform.machine()
        kind = "mac" if name == "Darwin" else "linux" if name == "Linux" else "other"
        return Host(kind, arch, pacman=bool(shutil.which("pacman")))

    def have(self, program):
        return shutil.which(program) is not None

    def run(self, argv, cwd=None, timeout=120):
        try:
            done = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except FileNotFoundError:
            return Result(127, f"{argv[0]}: not found")
        except subprocess.TimeoutExpired:
            return Result(124, "timed out")
        except OSError as error:
            return Result(126, error.strerror or "could not start")
        return Result(done.returncode, (done.stdout or "") + (done.stderr or ""))

    def run_tty(self, argv, cwd=None):
        try:
            return subprocess.run(list(argv), cwd=cwd).returncode
        except FileNotFoundError:
            return 127
        except KeyboardInterrupt:
            return 130

    def download(self, url, dest):
        import urllib.request
        if urlparse(url).scheme != "https":
            raise OSError("only https downloads are allowed")
        with urllib.request.urlopen(url, timeout=30) as reply:        # nosec: the scheme was checked above
            data = reply.read(FIRMWARE_LIMIT + 1)
        if len(data) > FIRMWARE_LIMIT:
            raise OSError("the download is larger than expected")
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)

    def tempdir(self):
        return tempfile.mkdtemp(prefix="sparephone-setup-")

    def now(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

    # ----- the person -----

    def show(self, lines):
        if self.tty:
            self.out.write("\x1b[H\x1b[2J")
        self.out.write("\n".join(lines) + "\n")
        if not self.tty:
            self.out.write("\n")
        self.out.flush()

    def key(self):
        if not self.tty:
            line = self.inp.readline()
            if line == "":
                return "q"                         # input ended: the same as quitting
            return line.strip().lower()[:1] or "enter"
        import termios
        import tty
        fd = self.inp.fileno()
        saved = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            ch = os.read(fd, 1).decode("utf-8", "ignore")
            if ch == "\x1b":
                if not select.select([fd], [], [], 0.05)[0]:
                    return "esc"
                rest = os.read(fd, 2).decode("ascii", "ignore")
                return {"[A": "up", "[B": "down", "[C": "right", "[D": "left"}.get(rest, "esc")
            if ch in ("\r", "\n"):
                return "enter"
            return ch.lower() if ch else "q"
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)

    def line(self, prompt):
        self.out.write(prompt)
        self.out.flush()
        return self.inp.readline().rstrip("\n") if not self.tty else input()

    def secret(self, prompt):
        if not self.tty:
            raise OSError("a number is typed on the keyboard; run setup in a terminal window")
        return getpass.getpass(prompt)

    # ----- the phone (new, unverified on hardware: see docs/SERVICE.md "Setup wizard") -----

    def stage_passed(self, stage):
        return (mac_state_dir() / f"{stage}.PASS").is_file()

    def pair_linux(self, on_code, on_device, seconds=120.0, settle_s=15.0):
        """Pair with bluetoothctl, the way the README does it by hand: agent KeyboardDisplay, default-agent,
        pairable on, discoverable on, then wait for the phone to ask. The six-digit code goes to `on_code`, which
        returns True when the person says it matches. When the device reports "Paired", its NAME (never its
        address) goes to `on_device`, which returns True when the person says it is their phone; only then is it
        trusted, otherwise it is removed ("other_device"). bluetoothctl's "Authorize service ... (yes/no)" prompt
        is answered yes only for the device being paired, no for any other. After trusting, the dialogue stays
        open up to `settle_s` (or until the device's services resolve) so the first profile connection is not
        cut short by quitting. The phone's address is held in memory only."""
        try:
            proc = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT)
        except OSError:
            return "failed"
        chunks = queue.Queue()

        def read():                                   # chunks, not lines: the passkey prompt has no newline
            while True:
                data = os.read(proc.stdout.fileno(), 4096)
                if not data:
                    return
                chunks.put(data.decode("utf-8", "replace"))

        threading.Thread(target=read, daemon=True).start()

        def send(text):
            try:
                proc.stdin.write((text + "\n").encode())
                proc.stdin.flush()
            except OSError:
                pass

        for text in ("agent KeyboardDisplay", "default-agent", "pairable on", "discoverable on"):
            send(text)
        names, seen = {}, {"last": None, "pairing": None}      # addresses stay in this function
        paired_addr, outcome, buf, deadline = None, "timeout", "", time.monotonic() + seconds
        success_seen = None                                           # when "Pairing successful" arrived

        def split(text):
            """New complete lines from a chunk. A yes/no prompt waits for an answer with no newline: it counts as a line."""
            nonlocal buf
            buf += _ANSI.sub("", text).replace("\r", "")
            *done, buf = buf.split("\n")
            if _PROMPT.search(buf):
                done.append(buf)
                buf = ""
            return done

        def note_device(line):
            m = _DEVICE.search(line)
            if not m:
                return None
            addr, rest = m.group(1), m.group(2).strip()
            seen["last"] = addr
            name = rest if "[NEW]" in line and rest else \
                rest.split(": ", 1)[1] if rest.startswith(("Name: ", "Alias: ")) else None
            if name is not None:
                # BlueZ falls back to the address (with dashes) for a device with no name: that is no name
                names[addr] = "" if _ADDR_LIKE.match(name.strip()) else name
            return addr

        def authorize(line):
            """Yes only while the device we are pairing is the one asking."""
            if _AUTHORIZE.search(line):
                send("yes" if seen["pairing"] and seen["last"] == seen["pairing"] else "no")
                return True
            return False

        try:
            while time.monotonic() < deadline and outcome == "timeout":
                try:
                    done = split(chunks.get(timeout=0.5))
                except queue.Empty:
                    if proc.poll() is not None:
                        return "failed"
                    continue
                for line in done:
                    note_device(line)
                    code = re.search(r"Confirm passkey (\d{6})", line)
                    if code:
                        if on_code(code.group(1)):
                            send("yes")
                            seen["pairing"] = seen["last"]
                        else:
                            send("no")
                            outcome = "declined"
                            break
                    elif authorize(line):
                        pass
                    elif "Paired: yes" in line and _ADDR.search(line):
                        paired_addr = _ADDR.search(line).group(1)    # the device that actually paired, nothing else
                    elif "Pairing successful" in line:
                        success_seen = time.monotonic()
                    elif "Failed to pair" in line or "AuthenticationFailed" in line or "AuthenticationCanceled" in line:
                        outcome = "failed"
                        break
                if outcome == "timeout" and paired_addr:         # when the iPhone starts the pairing there may be no "Pairing successful" line
                    seen["pairing"] = paired_addr
                    if on_device(names.get(paired_addr, "")):
                        send(f"trust {paired_addr}")
                        outcome = "paired"
                        # "ServicesResolved: yes" is only a hint that the first profile connection is done. There is
                        # no real transcript of a first pairing, so the order of these prompts is unverified on real
                        # hardware: the wait always ends at settle_s, resolved or not.
                        end = time.monotonic() + settle_s
                        while time.monotonic() < end:
                            try:
                                lines = split(chunks.get(timeout=0.5))
                            except queue.Empty:
                                if proc.poll() is not None:
                                    break
                                continue
                            for line in lines:
                                note_device(line)
                                authorize(line)
                            if any("ServicesResolved: yes" in ln and paired_addr in ln for ln in lines):
                                break
                    else:
                        send(f"remove {paired_addr}")                # never trusted, and forgotten again
                        outcome = "other_device"
                elif outcome == "timeout" and success_seen and time.monotonic() - success_seen > 3:
                    outcome = "failed"                                # success, but no device named: trust nothing
        finally:
            for text in ("pairable off", "discoverable off", "quit"):
                send(text)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
        return outcome

    def folders(self):
        return paths.report()

    def speech_text(self):
        from .. import statusrows
        return statusrows.speech_text()

    def service_state(self):
        try:
            reply = client.request("status", timeout=15)
        except client.ServiceDown:
            return None
        return reply if isinstance(reply, dict) else None

    def test_call(self, wait, progress):
        """Dial the owner, wait for the answer, send three tones, hang up. Every step goes through the service,
        so its rules (allowlist, limits, emergency block) apply exactly as for an agent. The call is always hung
        up, whatever happened."""
        res = CallResult(stages={k: None for k in ("dial", "ring", "answer", "tones", "hangup")})

        def step(name, value):
            res.stages[name] = value
            progress(res)

        def ask(op, args=None, timeout=60.0):
            try:
                return client.request(op, args or {}, timeout=timeout)
            except client.ServiceDown as e:
                # a connect that failed is "unavailable" (nothing was sent); a lost reply to a mutating request is
                # "unknown" (it may have happened), which the code below ends with a hang-up by call id
                return client.classify_failure(e, client.is_mutating(op))

        # Refusals that mean no call was started. Anything else after the dial request left (unknown, error, a
        # timeout, a closed connection) may have started one, so it is hung up by its own call id, never another.
        refused = {"blocked_by_policy": "blocked", "rate_limited": "rate_limited", "busy": "busy",
                   "unavailable": "service", "invalid_argument": "error", "duplicate": "error"}
        call_id = "setup-" + secrets.token_hex(4)
        sent = False
        try:
            first = ask("status", {}, 15.0)
            if first.get("status") != "ok":
                res.failure, res.detail = "service", "the service did not answer"
                step("dial", False)
                return res
            since = first.get("event_seq")                          # so no event between dial and wait is missed
            sent = True
            reply = ask("dial", {"to": "owner", "call_id": call_id}, 60.0)
            status = reply.get("status")
            if status in refused:
                sent = False
                res.failure = refused[status]
                res.detail = str(reply.get("rule") or reply.get("detail") or status)
                step("dial", False)
                return res
            if status != "ok":
                res.failure, res.detail = "unknown", str(status)
                step("dial", False)
                return res
            step("dial", True)
            deadline = time.monotonic() + wait
            seen_ring = False
            while time.monotonic() < deadline:
                ev = ask("wait_for_event", {"types": ["call.alerting", "call.active", "call.ended"], "since": since,
                                            "call_id": call_id,
                                            "timeout": min(5.0, max(0.5, deadline - time.monotonic()))}, 15.0)
                if ev.get("cursor_expired"):                     # restart or a full buffer: resume from the service's cursor
                    since = ev.get("event_seq", since)
                got = ev.get("event") or {} if ev.get("status") == "ok" else {}
                if got.get("call_id") not in (None, call_id):    # another call's event is not ours
                    since, got = got.get("seq", since), {}
                event = got.get("type")
                since = got.get("seq", since)
                if event == "call.alerting" and not seen_ring:
                    seen_ring = True
                    step("ring", True)
                elif event == "call.active":
                    step("ring", True)
                    step("answer", True)
                    break
                elif event == "call.ended":
                    break
            if res.stages["answer"] is not True:
                res.failure = "unanswered"
                step("answer", False)
                return res
            # the tones go to THIS call only: with no call id a replacement call could receive them
            tones = ask("send_dtmf", {"digits": "123", "call_id": call_id}, 45.0)
            step("tones", tones.get("status") == "ok")
            if res.stages["tones"] is False:
                res.detail = str(tones.get("status"))
            return res
        finally:
            if sent:
                gone = ask("hangup", {"call_id": call_id}, 30.0)
                step("hangup", gone.get("status") in ("ok", "no_call"))
