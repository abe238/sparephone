"""The setup wizard: eight steps from a clean machine to a first call.

    1 Welcome  2 Route  3 Get ready  4 Pair the phone  5 Owner  6 Limits  7 Test call  8 Done

It asks only what it cannot find out. Every step looks at the machine first and says so when the work is already
done, so running it again resumes. Everything that touches the machine goes through the `System` it is given
(sparephone/wizard/system.py), so the whole flow runs in tests with a fake.

The owner's number is read hidden, held in a local variable until it is written to the private config file, and
is never put in a screen, an argument list or a log line.
"""
import json
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

from .. import paths, policy
from ..voice import config as voicecfg
from . import checks, firmware
from .system import DANGER_FLAG, mac_state_dir
from .ui import Screen, error_frame

TOTAL = 8
CALL_WAIT = 30                    # seconds to wait for the answer; a retry waits half as long again
CALL_CHOICES = (2, 4, 6, 10)
SMS_CHOICES = (5, 10, 20)
UNDERSTAND = "i understand"


class Quit(Exception):
    pass


class Progress:
    """The two facts the machine itself cannot tell afterwards: the limits were chosen, the test call ran."""

    def __init__(self, path=None):
        self.path = Path(path or paths.state_dir() / "wizard.json")

    def get(self, key):
        try:
            return json.loads(self.path.read_text()).get(key)
        except (OSError, ValueError, AttributeError):
            return None

    def set(self, key, value):
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        data[key] = value
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = str(self.path) + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)


def file_stamp(path):
    """Which file this is, without reading it: [inode, size, modified time]. The config holds the owner number,
    so nothing derived from its content (a hash could be tried against every phone number) is kept."""
    st = os.stat(path)
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def display(cmd, root):
    """A command as the person reads it: the temp folder shown as $TMP, the repo folder as a relative cd."""
    return checks.shorten(" ".join(a.replace("{tmp}", "$TMP") for a in cmd.argv))


class Wizard:
    def __init__(self, system, style, progress=None):
        self.sys, self.style = system, style
        self.progress = progress or Progress()
        self.route = None
        self.fixing = False                      # True while a fix command runs, for the wording after Ctrl-C

    # ----- plumbing -----

    def screen(self, step, name):
        return Screen(self.style, step, TOTAL, name)

    def ask(self, sc, valid):
        """Draw the screen and return the first allowed key. q always quits."""
        self.sys.show(sc.lines())
        while True:
            k = self.sys.key()
            if k in valid:
                return k
            if k == "q":
                raise Quit()

    def note(self, sc, *pairs):
        """Show a screen and wait for Enter. Keeps the screen's own key hints when it has them."""
        if pairs:
            sc.hint(*pairs)
        elif not sc.keys:
            sc.hint(("Enter", "continue"), ("q", "quit"))
        return self.ask(sc, {"enter"})

    def home(self, text):
        return checks.shorten(text)

    # ----- the run -----

    def run(self, only=None):
        try:
            if only == "test":
                self.detect_route(silent=True)
                return 0 if self.step_test(again=True) else 1
            self.step_welcome()
            self.detect_route()
            self.step_ready()
            self.step_pair()
            self.step_owner()
            self.step_limits()
            if self.route == "linux":                        # two questions that only a Linux laptop has
                self.step_awake()
                self.step_speech()
            self.step_test()
            self.step_done()
            return 0
        except (Quit, KeyboardInterrupt, EOFError):          # EOFError: Ctrl-D at a prompt, the same as quitting
            if self.fixing:
                sc = Screen(self.style).blank().p("Stopped while a fix was running. It may have finished only part of its work.", 1)
                sc.p("Run  bin/sparephone setup  again. It looks at what is there and carries on.", 1).blank()
            else:
                sc = Screen(self.style).blank().p("Stopped. Nothing is half done.", 1)
                sc.p("Run  bin/sparephone setup  again to carry on where you left off.", 1).blank()
            self.sys.show(sc.body)
            return 1
        except OSError as error:                              # a full disk, a file that cannot be written
            sc = Screen(self.style).blank().p(f"Stopped: the system said \"{error.strerror or 'an error'}\".", 1)
            sc.p("Fix that, then run  bin/sparephone setup  again. It looks at what is there and carries on.", 1).blank()
            self.sys.show(sc.body)
            return 1
        except Stop as stop:
            self.sys.show(stop.screen.lines())
            return 1

    # ----- 1 welcome -----

    def step_welcome(self):
        sc = self.screen(1, "Welcome")
        sc.p("Give an AI agent a real phone line.", 1).p("It uses an ordinary iPhone, over Bluetooth, from this computer.", 1)
        sc.blank().h("What this does")
        sc.p("Checks this computer and fixes what is missing, pairs the iPhone, saves your safety limits, then calls "
             "your own phone once to prove it works.")
        sc.blank().h("How long")
        sc.p("About 10 minutes on Linux, about 15 on a Mac. These are the goal, not a measurement.")
        sc.p("One thing needs your hands: tapping Pair on the phone.")
        sc.blank().h("Have on the desk")
        sc.bullet("the iPhone, with a SIM and cell signal").bullet("your own phone, for the test call")
        sc.bullet("Mac only: the USB Bluetooth adapter")
        sc.blank().h("Two promises")
        sc.p("The agent can only call the one number you choose.")
        sc.p("Emergency numbers are blocked, and nothing here can unblock them.")
        self.note(sc, ("Enter", "begin"), ("q", "quit"))

    # ----- 2 route -----

    def detect_route(self, silent=False):
        host = self.sys.host()
        sc = self.screen(2, "Route")
        sc.h("Looking at this computer")
        if host.os == "mac" and host.arch == "arm64":
            self.route = "mac"
            sc.mark("ok", "macOS, Apple silicon")
            sc.blank().h("Route: Mac, with a USB Bluetooth adapter")
            sc.p("The Mac's own Bluetooth will not pass call audio to an app. A small USB adapter will, so this route uses one.")
            sc.blank().h("What this route can do")
            sc.mark("ok", "place and answer calls")
            sc.mark("ok", "speak into the call", "", "live call audio both ways")
            sc.mark("ok", "send or read texts", "", "through the phone, over Bluetooth")
            sc.mark("ok", "run on its own", "", "after its two hardware checks pass; until then a person stays for each call")
            word = "Mac"
        elif host.os == "linux":
            self.route = "linux"
            found = self.sys.have("bluetoothctl") and "Controller" in self.sys.run(["bluetoothctl", "list"]).out
            sc.mark("ok", "Linux, with a Bluetooth controller" if found else "Linux")
            if not found:
                sc.mark("skip", "Bluetooth controller", "", "not found yet; the checks say what to do")
            sc.blank().h("Route: Linux laptop, using its own Bluetooth")
            sc.p("Linux can act as a car kit for the iPhone without extra hardware.")
            sc.blank().h("What this route can do")
            for t, note in (("place and answer calls", ""), ("speak into the call", "you supply the voice"),
                            ("send and read texts", ""), ("run as a background service", "")):
                sc.mark("ok", t, "", note)
            word = "Linux"
        else:
            raise Stop(error_frame(self.style, 2, "Route", "This computer is not supported",
                                   "This runs on Linux with Bluetooth, or on an Apple silicon Mac.",
                                   "The phone link needs one of those two.",
                                   ["Run it on one of them."]))
        if not silent:
            self.note(sc.hint(("Enter", f"continue with the {word} route"), ("q", "quit")))

    # ----- 3 get ready -----

    def run_checks(self):
        if self.route == "mac":
            return checks.mac_checks(self.sys)
        return checks.linux_checks(self.sys)

    def rows_screen(self, name, rows, intro):
        sc = self.screen(3, name)
        sc.p(intro, 1)
        for r in rows:
            sc.mark(r.state, r.label, r.tag, r.note or None)
        return sc

    def step_ready(self, after_firmware=False):
        what = "Mac" if self.route == "mac" else "computer"
        while True:
            rows = self.run_checks()
            blocking = [r for r in rows if r.state == "bad" and r.key != "firmware"]
            if not blocking:
                break
            fixable = sum(1 for r in blocking if r.fix)
            sc = self.rows_screen("Get ready: checks", rows, f"Checking this {what}. Nothing is opened or changed.")
            n = len(blocking)
            sc.blank().p(f"{n} thing{'s are' if n != 1 else ' is'} missing. "
                         + (("I can fix it." if n == 1 else "I can fix all of them.") if fixable == n else f"I can fix {fixable} of them." if fixable
                            else "These need you."), 1, role=None)
            if fixable:
                self.ask(sc.hint(("Enter", "see the fixes"), ("q", "quit")), {"enter"})
                self.fix_screen(checks.collect_fixes(blocking))
            else:
                first = next(r for r in blocking if not r.fix)
                self.problem(first)
        if self.route == "mac" and any(r.key == "firmware" and r.state == "bad" for r in rows):
            if after_firmware:                       # fetched and checked once already: a second round would not change it
                raise Stop(error_frame(self.style, 3, "Get ready: firmware", "The adapter still reports its firmware as not in order",
                                       "Both files were downloaded and match their checksums, but the adapter check does not accept them.",
                                       "Nothing can start while that check fails.",
                                       ["Open config.json in the adapter state folder. If firmware_dir is set to another folder, "
                                        "remove that line or copy the two files there.",
                                        "Then run  bin/sparephone setup  again. Run  bin/sparephone doctor  to see the check's own words."]
                                       ).hint(("q", "quit")))
            self.step_firmware()
            return self.step_ready(after_firmware=True)
        sc = self.rows_screen("Get ready: checks", rows, f"Checking this {what}. Nothing is opened or changed.")
        sc.blank().p("Everything is in place. Nothing to fix.", 1)
        self.note(sc)

    def problem(self, row):
        """One failure, done well, then wait for r (check again) or q."""
        title, what, why, do = checks.explain(row.key, row.msg or row.note)
        if row.key not in ("adapter", "moniker", "stages", "firmware", "interpreter"):
            title, what = row.label + ": not ready", (row.msg or row.note or title)
        sc = error_frame(self.style, 3, "Get ready: checks", title, what, why, do,
                         "Still stuck? Press d for the details you can paste into an issue. They contain no numbers or addresses.")
        while True:
            k = self.ask(sc.hint(("r", "check again"), ("d", "details"), ("q", "quit")), {"r", "d"})
            if k == "r":
                return
            self.details(row.msg or row.note or row.label)

    def details(self, text):
        sc = self.screen(None, "Details")
        for line in str(text).splitlines()[-12:] or ["(nothing more to show)"]:
            sc.p(checks.scrub(self.home(line)), 1)
        self.note(sc)

    def fix_screen(self, fixes, step=3, name="Get ready: fix"):
        """Show the exact commands, ask once, run them. Anything with sudo is shown first and runs in the terminal."""
        elevated = any(f.elevated for f in fixes)

        def draw(marks, tail):
            sc = self.screen(step, name)
            sc.h("Fix what is missing")
            for f, m in zip(fixes, marks):
                sc.mark(m, f.label)
                for c in f.cmds:
                    sc.cmd(display(c, self.sys.root))
                    if c.cwd:
                        sc.p("in " + os.path.relpath(c.cwd, self.sys.root), 10, role="dim")
                for note in f.notes:
                    sc.p(note, 10, role="bold")
            if any("{tmp}" in a for f in fixes for c in f.cmds for a in c.argv):
                sc.blank().p("$TMP is a new empty folder. I make one for you; if you run these yourself, use  mktemp -d.", 1, role="dim")
            sc.blank().p("Your system will ask for your password once." if elevated
                         else "Nothing here needs your password.", 1)
            return sc, tail

        marks = ["todo"] * len(fixes)
        sc, _ = draw(marks, None)
        sc.blank().p("Run these for me?", 1)
        sc.p("[y] yes   [s] show me and I will run them   [q] quit", 1)
        k = self.ask(sc.hint(("y", "run them"), ("s", "show only"), ("q", "quit")), {"y", "s"})
        if k == "s":
            sc, _ = draw(marks, None)
            sc.blank().p("Run them yourself, then press r to check again.", 1)
            self.ask(sc.hint(("r", "check again"), ("q", "quit")), {"r"})
            return
        tmp = None
        for i, fix in enumerate(fixes):
            if fix.needs_idle and not self.wait_for_no_call(step, name, fix):
                return
            marks[i] = "doing"
            sc, _ = draw(marks, None)
            self.sys.show(sc.lines())
            tmp = tmp or self.sys.tempdir()
            self.fixing = True                 # stays set if Ctrl-C ends the run in here: run() words the stop screen from it
            failed = self.run_fix(fix, tmp)
            self.fixing = False
            if failed:
                marks[i] = "bad"
                shutil.rmtree(tmp, ignore_errors=True)
                return self.fix_failed(fix, failed)
            marks[i] = "ok"
        shutil.rmtree(tmp, ignore_errors=True) if tmp else None
        sc, _ = draw(marks, None)
        sc.blank().p(f"All {len(fixes)} fix{'es' if len(fixes) != 1 else ''} done.", 1, role="ok")
        self.note(sc)

    def call_in_progress(self):
        """True while the service shows a call, or other calls (a person's own call counts). A service that is
        not running shows none."""
        state = self.sys.service_state()
        return bool(state) and bool(state.get("call") or state.get("other_calls"))

    def wait_for_no_call(self, step, name, fix):
        """Refuse a fix that cuts the computer's sound while a call is up. False when the person quits the wait."""
        while self.call_in_progress():
            err = error_frame(self.style, step, name, f"{fix.label}: not now",
                              "A call is going on, or the phone shows another call.",
                              "This step restarts the computer's audio, which would cut the call.",
                              ["Finish or hang up the call.", "Then press r."])
            self.ask(err.hint(("r", "check again"), ("q", "quit")), {"r"})
        return True

    def run_fix(self, fix, tmp):
        """None when every command worked, else (command text, exit code, output)."""
        for cmd in fix.cmds:
            argv = [a.replace("{tmp}", tmp) for a in cmd.argv]
            if argv[0] == "sudo":
                rc, out = self.sys.run_tty(argv, cwd=cmd.cwd), ""
            else:
                done = self.sys.run(argv, cwd=cmd.cwd, timeout=900)
                rc, out = done.rc, done.out
            if rc != 0:
                return display(cmd, self.sys.root), rc, out
        return None

    def fix_failed(self, fix, failed):
        text, rc, out = failed
        said = [checks.scrub(self.home(ln.strip())) for ln in str(out).splitlines() if ln.strip()][-3:]
        sc = error_frame(self.style, 3, "Get ready: fix", f"{fix.label}: did not finish",
                         f"A command stopped with exit code {rc}." + (" It said: " + " / ".join(said) if said else ""), None,
                         ["Run it yourself to see the whole message:", "$ " + text, "Then press r."],
                         "Press d for the last lines of its output.")
        while True:
            k = self.ask(sc.hint(("r", "check again"), ("d", "details"), ("q", "quit")), {"r", "d"})
            if k == "r":
                return
            self.details(out or "(the command shows its output in the terminal)")

    def step_firmware(self):
        state = mac_state_dir()
        files = list(firmware.PINS)
        marks = {n: "todo" for n in files}

        def draw(tail=None):
            sc = self.screen(3, "Get ready: firmware")
            sc.h("Adapter firmware")
            sc.p("The adapter needs two small files from the Linux firmware project. I download them and check each "
                 "one against its expected SHA-256.", 1)
            words = {"ok": "downloaded, checksum matches", "doing": "downloading", "todo": "", "bad": "stopped"}
            for n in files:
                sc.mark(marks[n], n, words[marks[n]])
            if tail:
                sc.blank().p(tail, 1)
            return sc

        outcomes = {}

        def on_file(name, outcome):
            outcomes[name] = outcome
            if outcome == "downloading":
                marks[name] = "doing"
                self.sys.show(draw("Nothing is used until its checksum matches.").hint(("Ctrl-C", "cancel, nothing is saved")).lines())
            elif outcome == "ok":
                marks[name] = "ok"
            else:
                marks[name] = "bad"

        ok, name = firmware.fetch(self.sys, state, on_file)
        if ok:
            sc = draw().blank().mark("ok", "Both files saved in the private state folder.")
            sc.p("A file that fails its checksum is deleted and I stop. The setup never uses an unchecked firmware file.", 1)
            return self.note(sc)
        why = {"mismatch": ("did not match its checksum", "I deleted it and stopped. Nothing was used.",
                            "A firmware file that is not the expected one must never reach the adapter.",
                            ["Check your network and run  bin/sparephone setup  again.",
                             "If it fails the same way again, do not continue; report it."]),
               "failed": ("could not be downloaded", "The download did not finish.",
                          "The adapter cannot start without its firmware.",
                          ["Check that this Mac is online, then run  bin/sparephone setup  again."]),
               "invalid": ("is not valid JSON", "The adapter settings file in the state folder cannot be read. I left it alone.",
                           "I cannot add the expected checksums to a file I cannot read.",
                           ["Fix or move that config.json aside, then run  bin/sparephone setup  again."]),
               "config_differs": ("is already set to another checksum",
                                  "Your adapter settings file already expects a different checksum for it. I left it alone.",
                                  "Replacing a checksum you set yourself would hide a change.",
                                  ["Remove that line from config.json in the adapter state folder if it is yours to remove, "
                                   "then run  bin/sparephone setup  again."])}
        outcome = outcomes.get(name, "failed")
        raise Stop(error_frame(self.style, 3, "Get ready: firmware", f"{name} {why[outcome][0]}",
                               why[outcome][1], why[outcome][2], why[outcome][3]).hint(("q", "quit")))

    # ----- 4 pair -----

    def step_pair(self):
        if self.route == "mac":
            return self.pair_mac()
        return self.pair_linux()

    def mac_display_name(self):
        """What the Mac adapter calls itself while pairing: the probe's own rule (device_name in its config.json)."""
        sys.path.insert(0, str(self.sys.root / "mac" / "bumble-probe"))
        try:
            from probe import stages
            return stages.device_name(mac_state_dir())
        except Exception:
            return "sparephone Mac"
        finally:
            sys.path.pop(0)

    def pair_screen(self, tail=None, done=False):
        sc = self.screen(4, "Pair the phone")
        sc.h("Pair the iPhone")
        sc.p("A person has to be at the phone for this step. It cannot be done from here.", 1)
        name = self.mac_display_name() if self.route == "mac" else "this computer's name"
        sc.item("1", "On the iPhone, open Settings then Bluetooth. Turn Bluetooth on.")
        sc.item("2", f"Under Other devices, tap {name}." if self.route == "mac"
                else f"Under Other devices, tap {name}. (The iPhone itself should be named {policy.phone_name()}.)")
        sc.item("3", "A six-digit code appears. If it matches the one here, tap Pair.")
        if tail:
            sc.blank().p(tail, 1)
        return sc

    def pair_mac(self):
        stages = ("preflight", "stage-a", "stage-b", "pair")
        stale = False
        if all(self.sys.stage_passed(s) for s in stages):
            # The marker files are not the whole truth: a macOS update makes the real check refuse them.
            real = checks.parse_mac_check(self.sys.run([str(self.sys.root / "bin" / "mac-phone"), "check"], timeout=300).out)
            if real.get("stages", (True, ""))[0]:
                sc = self.screen(4, "Pair the phone")
                sc.mark("ok", "Adapter tests passed and the iPhone is paired", "already done")
                return self.note(sc)
            stale = True                    # rerunning the first stage clears every later marker, so all four run again
        sc = self.screen(4, "Pair the phone")
        sc.h("Test the adapter, then pair the iPhone")
        if stale:
            sc.p("The adapter tests passed before, but macOS has changed since, so they must run again.", 1)
        sc.p("The next part opens the USB adapter from user space. That has crashed Macs in other projects. "
             "Save your work and close other apps first. A person has to stay at the Mac and the iPhone.", 1)
        sc.p("Ctrl-C does nothing while the adapter is stuck. If a test hangs, unplug the adapter.", 1)
        sc.p("Each test runs this, from this folder, with no password:", 1)
        sc.cmd(f"mac/bumble-probe/run.sh <test> {DANGER_FLAG}")
        self.sys.show(sc.lines())
        while True:
            word = self.sys.line("  Type  I UNDERSTAND  and press Return to go on (q to quit): ").strip().lower()
            if word == UNDERSTAND:
                break
            if word == "q":
                raise Quit()
        for stage in stages:
            if self.sys.stage_passed(stage) and not (stale and stage == "preflight"):
                continue
            if stage == "pair":
                self.sys.show(self.pair_screen("The code appears on the next screen when the iPhone asks for it. "
                                               "Nothing is saved until you tap Pair.").hint(("Ctrl-C", "cancel, nothing is saved")).lines())
            argv = [str(self.sys.root / "mac" / "bumble-probe" / "run.sh"), stage] + ([] if stage == "preflight" else [DANGER_FLAG])
            while self.sys.run_tty(argv) != 0 or not self.sys.stage_passed(stage):
                err = error_frame(self.style, 4, "Pair the phone", f"The {stage} step did not pass",
                                  "The adapter test stopped before it passed. Its own message is above.",
                                  "Each test must pass before the next one runs.",
                                  ["If the Mac froze or the adapter stopped answering, unplug the adapter first.",
                                   "Then press r to try this step again."])
                self.ask(err.hint(("r", "try again"), ("q", "quit")), {"r"})
        sc = self.pair_screen()
        sc.mark("ok", "Paired with the iPhone.")
        sc.mark("ok", "One phone is saved, and its key file is private.")
        sc.p("Keep the iPhone nearby. It must stay switched on and unlocked.", 3)
        self.note(sc)

    PREFLIGHT_WAIT_S = 20.0           # the phone's audio card returns about 4 s after the audio restart
    PREFLIGHT_EVERY_S = 2.0

    def preflight(self, after_restart):
        """The audio check after pairing. Straight after the audio restart the card is not back yet, so it is
        tried again for up to PREFLIGHT_WAIT_S before it counts as failed; otherwise it is tried once."""
        cmd = ["python3", "-m", "sparephone.links", "--preflight"]
        ready = self.sys.run(cmd, cwd=str(self.sys.root))
        if ready.rc == 0 or not after_restart:
            return ready
        self.sys.show(self.pair_screen().blank().p(
            "Waiting for the phone's audio card to come back after the restart (up to 20 seconds)...", 3).lines())
        end = self.sys.now() + self.PREFLIGHT_WAIT_S
        while ready.rc != 0 and self.sys.now() < end:
            self.sys.sleep(self.PREFLIGHT_EVERY_S)
            ready = self.sys.run(cmd, cwd=str(self.sys.root))
        return ready

    def phone_paired(self):
        out = self.sys.run(["bluetoothctl", "devices", "Paired"]).out     # discovered-only devices are not paired
        name = policy.phone_name()
        return sum(1 for line in out.splitlines() if name in line)

    def pair_linux(self):
        if self.phone_paired() == 1 and checks.routing_installed(Path.home()):
            sc = self.screen(4, "Pair the phone")
            sc.mark("ok", f"{policy.phone_name()} is paired and the call routing rule is installed", "already done")
            return self.note(sc)
        if self.phone_paired() != 1:
            sc = self.pair_screen("Waiting for the iPhone...  up to 2 minutes. Nothing is saved until you tap Pair.")
            sc.hint(("Ctrl-C", "cancel, nothing is saved"))
            self.sys.show(sc.lines())

            def on_code(code):
                shown = self.pair_screen().blank().p(f"Code on the iPhone:  {code}", 3, role="accent")
                k = self.ask(shown.hint(("y", "it matches"), ("n", "it does not"), ("q", "quit")), {"y", "n"})
                return k == "y"

            def on_device(name):
                shown = self.pair_screen().blank().p("A device finished pairing. Its name:", 3)
                shown.p(checks.scrub(name) or "(no name)", 3, role="accent")
                shown.p("Is that your iPhone? It is trusted only if you say yes.", 3)
                k = self.ask(shown.hint(("y", "yes, my iPhone"), ("n", "no, someone else's"), ("q", "quit")), {"y", "n"})
                if k == "y":
                    self.sys.show(self.pair_screen().blank().p(
                        "Finishing the first connection with the phone. Keep this window open.", 3).lines())
                return k == "y"

            while True:
                outcome = self.sys.pair_linux(on_code, on_device)
                if outcome == "paired":
                    break
                what = {"timeout": ("Nothing asked to pair within 2 minutes",
                                    ["Check the iPhone's Bluetooth is on and the phone is next to this computer."]),
                        "declined": ("The code did not match, so nothing was saved",
                                     ["Start again and compare the code with care."]),
                        "other_device": ("That device is not your iPhone, so it was not trusted",
                                         ["It was removed. Start again with only your iPhone nearby."]),
                        "failed": ("Pairing did not finish", ["Switch Bluetooth off and on at the iPhone."])}[outcome]
                err = error_frame(self.style, 4, "Pair the phone", what[0], "No phone was paired.",
                                  "Nothing can be sent until the phone is paired.", what[1] + ["Then press r."])
                self.ask(err.hint(("r", "try again"), ("q", "quit")), {"r"})
            if self.phone_paired() != 1:
                name = policy.phone_name()
                err = error_frame(self.style, 4, "Pair the phone", f"The iPhone is not named {name}",
                                  f"The phone paired, but the service finds it by the name {name}.",
                                  "With another name nothing can be dialed.",
                                  [f"On the iPhone: Settings, General, About, Name. Set it to {name}.",
                                   "Then press r."])
                while self.phone_paired() != 1:
                    self.ask(err.hint(("r", "check again"), ("q", "quit")), {"r"})
        restarted = False
        if not checks.routing_installed(Path.home()):
            self.fix_screen([checks.linux_routing_fix(self.sys, Path.home())], 4, "Pair the phone")
            restarted = checks.routing_installed(Path.home())
        ready = self.preflight(restarted)
        if ready.rc != 0:
            err = error_frame(self.style, 4, "Pair the phone", "The call routing is not ready",
                              "The audio check after pairing did not pass.",
                              "Without it the room could be heard on a call, so no call is placed.",
                              ["Press d to see what it says, fix that, then press r."])
            while ready.rc != 0:
                k = self.ask(err.hint(("r", "check again"), ("d", "details"), ("q", "quit")), {"r", "d"})
                if k == "d":
                    self.details(ready.out)
                else:
                    ready = self.preflight(False)
        sc = self.pair_screen()
        sc.mark("ok", "Paired with the iPhone.").mark("ok", "The call routing is ready.")
        sc.p("For texts: iPhone Settings, Bluetooth, the (i) next to this computer, turn on Show Notifications.", 3)
        sc.p("Keep the iPhone nearby, switched on and unlocked.", 3)
        self.note(sc)

    # ----- 5 owner -----

    def step_owner(self):
        cfg = policy.load_config()
        path = paths.config_file()
        if cfg.loaded and cfg.owner:
            sc = self.screen(5, "Owner")
            sc.mark("ok", "The owner number is saved in the private config file", "already done")
            sc.p("It is never printed, never logged, never shown again.", 3, role="dim")
            return self.note(sc)
        if path.exists() or path.is_symlink():
            err = error_frame(self.style, 5, "Owner", "The config file has a problem",
                              f"The file {self.home(path)} exists but is not usable: {cfg.problem or 'no owner number'}.",
                              "I never overwrite a config file.",
                              ["Move that file aside, then run  bin/sparephone setup  again."])
            raise Stop(err)
        while True:
            sc = self.screen(5, "Owner")
            sc.h("Who may this phone call and answer?")
            sc.p("Enter the number of your own phone, the one you carry. Not the number of the iPhone the agent uses.", 1)
            sc.p("Start with + and the country code. Nothing shows as you type.", 1)
            self.sys.show(sc.hint(("Enter", "confirm"), ("q", "quit")).lines())
            first, again = self.sys.secret("  Number: "), self.sys.secret("  Again:  ")
            problem = None
            if first != again:
                problem = "The two entries differ."
            elif not first.strip().startswith("+"):
                problem = "Start with + and the country code, so the number cannot be read as another country's."
            else:
                try:
                    number = policy.validate_dial(first)
                except policy.PolicyError as e:
                    problem = {"emergency_number": "That is an emergency or short number. Those are always blocked.",
                               "dial_length": "A number has 7 to 15 digits.",
                               "dial_format": "Use digits only, with a + in front."}.get(e.rule, "The service would refuse that number.")
            first = again = None
            if problem is None:
                break
            bad = self.screen(5, "Owner")
            bad.mark("bad", problem)
            bad.p("Nothing was saved.", 3)
            self.ask(bad.hint(("Enter", "try again"), ("q", "quit")), {"enter"})
        inbound = "allowlist" if self.route == "mac" else "off"
        try:
            policy.create_config(path, number, inbound_answer=inbound)    # create-only: the file is never replaced
        except policy.PolicyError:                           # one appeared while the number was being typed
            number = None
            raise Stop(error_frame(self.style, 5, "Owner", "A config file appeared while you typed",
                                   f"The file {self.home(path)} was created in the meantime, so nothing was saved.",
                                   "I never overwrite a config file.",
                                   ["Look at that file, move it aside if it is not yours, then run  bin/sparephone setup  again."]))
        number = None
        self.progress.set("owner_written", file_stamp(path))       # this wizard made THIS file, so it may adjust the limits
        sc = self.screen(5, "Owner")
        sc.mark("ok", "Accepted. The number is saved to the private config file.")
        sc.p("It is never printed, never logged, never shown again.", 6, role="dim")
        sc.blank().h("What this means")
        sc.p("The agent can call this number, and no other.")
        sc.p("Strangers and hidden numbers are declined." if inbound == "allowlist" else "Incoming calls are not answered.")
        sc.p("Caller ID can be faked, so treat a call from it as a hint, not proof.")
        self.note(sc)

    # ----- 6 limits -----

    def config_is_ours(self):
        try:
            return self.progress.get("owner_written") == file_stamp(paths.config_file())
        except OSError:
            return False

    def step_limits(self):
        cfg = policy.load_config()
        if self.progress.get("limits"):
            sc = self.screen(6, "Limits")
            sc.mark("ok", f"{cfg.calls_per_hour} calls and {cfg.sms_per_hour} texts an hour", "already done")
            return self.note(sc)
        if cfg.loaded and not self.config_is_ours():                   # a config this wizard did not write, or that was replaced since, is not its to change
            sc = self.screen(6, "Limits")
            sc.mark("ok", f"{cfg.calls_per_hour} calls and {cfg.sms_per_hour} texts an hour", "kept as it is")
            sc.p("The config file was there before this setup. I do not change it. Edit it yourself to change the limits.", 3, role="dim")
            return self.note(sc)
        mac = self.route == "mac"
        if not cfg.loaded:
            raise Stop(error_frame(self.style, 6, "Limits", "The owner number is not saved yet",
                                   "The limits go into the config file, which does not exist yet.", None,
                                   ["Run  bin/sparephone setup  again."]))
        groups = [("Calls per hour", [(n, str(n)) for n in CALL_CHOICES], 4),
                  ("Texts per hour", [(n, str(n)) for n in SMS_CHOICES], 10),
                  ("Incoming calls", [("allowlist", "Answer the owner only")] if mac
                   else [("off", "Answer nobody"), ("allowlist", "Answer the owner only")],
                   "allowlist" if mac else "off")]
        idx = []
        for _, opts, recommended in groups:
            values = [v for v, _l in opts]
            idx.append(values.index(recommended) if recommended in values else 0)
        cur = 0
        while True:
            sc = self.screen(6, "Limits")
            sc.h("How much may it call?")
            sc.p("Limits reset on a rolling hour and survive a restart.", 1)
            for g, (title, opts, rec) in enumerate(groups):
                sc.blank().p(("> " if g == cur else "  ") + title, 1, role="bold" if g == cur else None)
                parts = []
                for i, (v, label) in enumerate(opts):
                    dot = "(*)" if idx[g] == i else "( )"
                    tag = " recommended" if v == rec else ""
                    parts.append(f"{dot} {label}{tag}")
                sc.p("   ".join(parts), 5)
                if mac and g == 1:
                    sc.p("Texts are off on the Mac route. This is saved for later.", 5, role="dim")
                if mac and g == 2:
                    sc.p("The Mac route needs this for now.", 5, role="dim")
            sc.blank().p("Always blocked, cannot be changed here", 1, role="bold")
            sc.p("Emergency numbers, crisis lines and short codes. This is built into the program, not into this setup.", 3)
            k = self.ask(sc.hint(("up/down", "row"), ("left/right", "change"), ("Enter", "accept")),
                         {"up", "down", "left", "right", "enter"})
            if k == "enter":
                break
            if k in ("up", "down"):
                cur = (cur + (1 if k == "down" else -1)) % len(groups)
            else:
                n = len(groups[cur][1])
                idx[cur] = (idx[cur] + (1 if k == "right" else -1)) % n
        calls, sms, inbound = (groups[g][1][idx[g]][0] for g in range(3))
        policy.write_config(paths.config_file(), cfg.owner, calls, sms, inbound)
        self.progress.set("limits", True)

    # ----- 6 more: two Linux questions, asked after the limits and under the same step number -----

    @staticmethod
    def _write_private(path, text):
        """Replace `path` with `text`, mode 0600, never half written."""
        tmp = str(path) + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)

    def step_awake(self):
        """Keep the laptop awake with the lid closed while it is plugged in: writes keep_awake to the config. Only a
        config this wizard wrote is changed, only when it has no keep_awake line, and never the owner or the limits."""
        cfg, path = policy.load_config(), paths.config_file()
        if not cfg.loaded:
            return
        sc = self.screen(6, "Keep awake")
        try:
            text = path.read_text()
        except OSError:
            return
        if re.search(r"^\s*keep_awake\s*=", text, re.M):
            sc.mark("ok", f"Keep awake is already set: {cfg.keep_awake}", "already done")
            return self.note(sc)
        if not self.progress.get("limits"):
            sc.mark("ok", "Keep awake: not changed", "kept as it is")
            sc.p("The config file was there before this setup. I do not change it. To keep the laptop awake with the lid "
                 "closed while it is plugged in, add this line yourself (it is also what happens when the line is missing):", 3, role="dim")
            sc.cmd('keep_awake = "plugged_in"', indent=6)
            return self.note(sc)
        sc.h("Keep this laptop awake with the lid closed?")
        sc.p("If the laptop sleeps, the phone line goes down with it. Yes holds one lid-switch lock while the "
             "service runs on mains power. It never applies on battery, and your own suspend still works.", 1)
        k = self.ask(sc.hint(("Enter", "yes (recommended)"), ("n", "no"), ("q", "quit")),
                     {"enter", "n"})
        value = "off" if k == "n" else "plugged_in"
        self._write_private(path, text + ("" if text.endswith("\n") else "\n") + f'keep_awake = "{value}"\n')
        self.progress.set("keep_awake", value)

    def step_speech(self):
        """Speech to text for the pager. Prints the commands; installs and downloads nothing. Writes stt = "auto" to
        voice.toml only when the file has no stt setting, and never changes a choice that is there."""
        path = voicecfg.config_path()
        sc = self.screen(6, "Speech")
        data = None
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except FileNotFoundError:
            data = {}
        except (OSError, tomllib.TOMLDecodeError):
            data = None
        if data is None:
            sc.mark("ok", "Speech: voice.toml not changed", "kept as it is")
            sc.p("I could not read voice.toml, so I left it alone. Fix it, then run  sparephone voice --check.", 3, role="dim")
            return self.note(sc)
        if "stt" in data:
            sc.mark("ok", "Speech to text is already chosen in voice.toml", "already done")
            return self.note(sc)
        sc.h("Speech to text for the pager")
        sc.p("The pager hears your spoken choice with a speech recognizer. Whisper is recommended: it hears short "
             "answers over a phone line far better than the small Vosk model.", 1)
        sc.p("This setup does not install or download anything. To set Whisper up, run these three commands in this folder:", 1)
        for line in ("python3 -m venv .venv", ".venv/bin/python -m pip install faster-whisper",
                     "bin/sparephone page --fetch-speech-model"):
            sc.cmd(line, indent=6)
        sc.p("The last one downloads the base.en model, about 148 MB, and is the only step that uses the network.", 1)
        sc.p('I will save  stt = "auto"  in voice.toml. The pager (pager_stt = "auto") then uses Whisper once its package and '
             "model are there, and works as it does now until then.", 1)
        k = self.ask(sc.hint(("Enter", "save and go on"), ("n", "skip"), ("q", "quit")),
                     {"enter", "n"})
        if k == "n":
            return
        if not path.exists():
            voicecfg.write_default(path, "auto", "auto")
        else:
            self._write_private(path, 'stt = "auto"\n' + path.read_text())     # first, so a table below cannot swallow it
        self.progress.set("stt_auto", True)

    # ----- 7 test call -----

    def service_ready(self):
        state = self.sys.service_state()
        if state is None:
            return False
        link = state.get("link") or {}
        return (str(link.get("state", "")).upper() == "READY") if self.route == "mac" else True

    def gate_mac(self):
        """Every real check of the Mac route, once more before the call. First failure is explained."""
        while True:
            rows = checks.parse_mac_check(self.sys.run([str(self.sys.root / "bin" / "mac-phone"), "check"], timeout=300).out)
            bad = [(k, v[1]) for k, v in rows.items() if not v[0]]
            if not bad:
                return
            key, msg = bad[0]
            self.problem(checks.Check(key, key, "bad", msg=msg))

    def step_test(self, again=False):
        state = self.progress.get("test_call")
        if state == "asked" and not again:                       # the call was placed; only the answer is missing
            return self.confirm_heard()
        if state in ("passed", "skipped", "tones_not_heard") and not again:
            sc = self.screen(7, "Test call")
            words = {"passed": "The test call already worked", "skipped": "The test call was skipped",
                     "tones_not_heard": "The test call connected; the tones were not confirmed"}
            sc.mark("ok" if state == "passed" else "skip", words[state], "already done")
            sc.p("To run it again: bin/sparephone test-call", 3, role="dim")
            return self.note(sc) or True
        cfg = policy.load_config()
        if self.route == "mac":
            self.gate_mac()
        if not self.service_ready():
            if not self.start_service():
                return False
        wait = CALL_WAIT
        while True:
            sc = self.screen(7, "Test call")
            sc.h("First test call")
            sc.p("I will now call your number. Pick up, and you should hear three tones.", 1)
            sc.p(f"This uses 1 of your {cfg.calls_per_hour} calls this hour.", 1)
            sc.p("Stay at the computer, with the iPhone within reach.", 1)
            k = self.ask(sc.hint(("Enter", "call me"), ("s", "skip for now"), ("q", "quit")), {"enter", "s"})
            if k == "s":
                self.progress.set("test_call", "skipped")
                return False
            shown = {}

            def progress(res):
                s = self.screen(7, "Test call")
                s.h("First test call")
                names = [("dial", "Dialing your number"), ("ring", "Ringing"), ("answer", "You answered"),
                         ("tones", "Three tones sent"), ("hangup", "Hung up")]
                for key, label in names:
                    v = res.stages.get(key)
                    s.mark("ok" if v else "bad" if v is False else "todo", label)
                s.hint(("Ctrl-C", "hang up and stop"))
                self.sys.show(s.lines())
                shown["last"] = res

            res = self.sys.test_call(wait, progress)
            if res.stages.get("hangup") is False:                 # first: a call may still be up, whatever else happened
                self.hangup_not_confirmed()
            if res.failure is None and res.stages.get("tones") is False:
                return self.tones_not_sent(res)
            if res.failure is None:
                self.progress.set("test_call", "asked")           # the call is made: never place a second one just to ask
                return self.confirm_heard(res)
            if not self.test_failed(res, cfg, wait):
                return False
            wait = int(wait * 1.5)

    def hangup_not_confirmed(self):
        """The service did not confirm the hang-up. Never a success screen, never a second call: stop with one thing to do."""
        raise Stop(error_frame(self.style, 7, "Test call", "The service could not confirm the call ended",
                               "A call may still be up.",
                               "A call left up keeps the line busy, and the next call is refused.",
                               ["Look at the iPhone. If a call is up, hang up on the phone itself.",
                                "Then run  bin/sparephone status  to check, and  bin/sparephone test-call  to try again."]
                               ).hint(("q", "quit")))

    def tones_not_sent(self, res):
        """The call connected and was hung up, but the service did not send the tones: nothing to ask the person."""
        self.progress.set("test_call", "tones_not_heard")
        self.note(error_frame(self.style, 7, "Test call", "The call connected but the tones were not sent",
                              f"The service answered \"{res.detail or 'no'}\" when asked to send them. I hung up.",
                              "Calls work, but sending tones is not confirmed on this route.",
                              ["You can go on. Run  bin/sparephone test-call  to try again later."]))
        return False

    def confirm_heard(self, res=None):
        """Ask whether the three tones were heard: the service saying it sent them is not the same."""
        heard = self.ask(self.screen(7, "Test call").h("First test call")
                         .p("Did you hear three tones?", 1).hint(("y", "yes"), ("n", "no")), {"y", "n"})
        if heard == "y":
            self.progress.set("test_call", "passed")
            done = self.screen(7, "Test call")
            for key, label in (("dial", "Dialing your number"), ("ring", "Ringing"), ("answer", "You answered"),
                               ("tones", "Three tones sent"), ("hangup", "Hung up")):
                done.mark("ok" if res is None or res.stages.get(key) else "bad", label)
            done.blank().p("The phone line works end to end.", 1, role="ok")
            self.note(done)
            return True
        self.progress.set("test_call", "tones_not_heard")
        self.note(error_frame(self.style, 7, "Test call", "The call connected but you did not hear the tones",
                              "The service says it sent them and hung up.",
                              "Calls work, but sending tones is not confirmed on this route.",
                              ["You can go on. Run  bin/sparephone test-call  to try again later."]))
        return False

    def test_failed(self, res, cfg, wait):
        """True to try again."""
        dialed = res.stages.get("dial")
        left = f"I hung up. The call counted as 1 of your {cfg.calls_per_hour} this hour." if dialed else "No call was placed."
        table = {"unknown": ("The service could not confirm the call", "I could not tell whether it dialed. I asked it to hang up.",
                             ["Check both phones. If a call is up, hang up on the phone itself.", "Then press r to try again."]),
                 "unanswered": (f"Nobody picked up within {wait} seconds", left,
                                ["Check your phone is on, has signal, and is not on Do Not Disturb.",
                                 "Check you entered your own number, not the iPhone's.",
                                 "Press r to call again, with a longer wait."]),
                 "blocked": ("The service refused the call", f"Its rule: {res.detail}.",
                             ["The owner number or the allowlist is not set as the service needs.",
                              "Run  bin/sparephone doctor  and fix what it names."]),
                 "rate_limited": ("The calls for this hour are used up", "Nothing was dialed.",
                                  ["Wait for the hour to pass, then press r."]),
                 "busy": ("A call is already up", "Nothing was dialed.",
                          ["End that call on the iPhone, then press r."]),
                 "service": ("The service did not answer", "Nothing was dialed.",
                             ["Check that the service is running:  bin/sparephone status", "Then press r."])}
        title, what, do = table.get(res.failure, ("The test call failed", res.detail or "Unknown error.", ["Press r to try again."]))
        if res.failure not in ("unanswered", "unknown"):
            what = f"{what} {left}"
        sc = self.screen(7, "Test call")
        sc.mark("ok" if dialed else "bad", "Dialing your number")
        sc.mark("bad", title)
        sc.blank().h("What happened").p(what).h("Try this")
        for line in do:
            sc.p(line)
        sc.blank().p("You can also skip this and run it later:  bin/sparephone test-call", 1, role="dim")
        k = self.ask(sc.hint(("r", "try again"), ("s", "skip for now"), ("q", "quit")), {"r", "s"})
        if k == "s":
            self.progress.set("test_call", "skipped")
        return k == "r"

    def start_service(self):
        """The service must be running before a call. On Linux: start the user unit. On the Mac: the person starts it
        in a second window, as bin/mac-phone requires (it never starts from here)."""
        while True:
            sc = self.screen(7, "Test call")
            if self.route == "mac":
                sc.h("Start the phone service")
                sc.p("It runs in its own Terminal window and stays in front. Open a second window and run:", 1)
                sc.cmd(checks.shorten(f"cd {self.sys.root} && bin/mac-phone start {DANGER_FLAG}"))
                sc.p("When it says it is ready, come back here. Starting it can crash the Mac: stay at it, never force-quit it.", 1)
                k = self.ask(sc.hint(("r", "check it is ready"), ("s", "skip for now"), ("q", "quit")), {"r", "s"})
            else:
                sc.h("Start the phone service")
                fam = checks.unit_family(self.sys)[0]
                cmd = checks.Cmd(("systemctl", "--user", "start", checks.service_base(fam)))
                sc.cmd(display(cmd, self.sys.root))
                for note in checks.SERVICE_NOTES:
                    sc.p(note, 1)
                sc.p("Run this for me?", 1)
                k = self.ask(sc.hint(("y", "run it"), ("s", "skip for now"), ("q", "quit")), {"y", "s"})
                if k == "y":
                    self.sys.run(list(cmd.argv))
                    k = "r"
            if k == "s":
                self.progress.set("test_call", "skipped")
                return False
            if self.service_ready():
                return True

    # ----- 8 done -----

    @staticmethod
    def may_call(cfg):
        """From the saved config, in words that name no number."""
        others = len([e for e in cfg.allowlist if e != "owner"])
        if "owner" in cfg.allowlist:
            return "the owner, and no one else" if not others else \
                f"the owner and {others} other number{'s' if others != 1 else ''}"
        return f"{others} number{'s' if others != 1 else ''} on the allowlist" if others else "no one"

    @staticmethod
    def may_answer(cfg):
        if cfg.inbound_answer == "allowlist":
            return "the owner only" if cfg.allowlist == ["owner"] else "the numbers on the allowlist"
        return "anyone, including hidden numbers" if cfg.inbound_answer == "any" else "nobody"

    def step_done(self):
        cfg = policy.load_config()
        sc = self.screen(8, "Done")
        test = self.progress.get("test_call")
        rows = [("Route", "Mac, with a USB Bluetooth adapter" if self.route == "mac" else "Linux laptop, using its own Bluetooth"),
                ("Phone", "paired"),
                ("May call", self.may_call(cfg)),
                ("May answer", self.may_answer(cfg)),
                ("Limits", f"{cfg.calls_per_hour} calls an hour, {cfg.sms_per_hour} texts an hour"),
                ("Emergency", "always blocked"),
                ("Test call", {"passed": "heard three tones", "skipped": "skipped; run  bin/sparephone test-call",
                               "tones_not_heard": "connected; tones not confirmed"}.get(test, "not run"))]
        if self.route == "mac":
            rows += [None, "Attended only. Stay at this Mac, with the iPhone in reach, every time it runs. "
                           "If anything looks wrong, hang up on the iPhone."]
        sc.box("All set", rows)
        sc.blank().h("Three commands to remember")
        sc.kv("bin/sparephone status", "see the line and calls left", 26)
        sc.kv("bin/sparephone start", "bring the phone line up, with you watching" if self.route == "mac" else "start the phone service", 26)
        sc.kv("bin/sparephone stop", "end it cleanly", 26)
        sc.blank().p(f"Settings saved to  {self.home(paths.config_file())}  (private)", 1)
        self.note(sc.hint(("Enter", "finish")))


class Stop(Exception):
    """End the run with one screen that says why."""

    def __init__(self, screen):
        super().__init__("stopped")
        self.screen = screen
