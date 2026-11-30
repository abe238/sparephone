"""What the wizard looks at, and what it offers to fix.

Mac: the real checks live in sparephone/macphone.py (`bin/mac-phone check`). This module runs that command and
reads its one PASS or FAIL line per requirement; it does not repeat the checks. Only what that command cannot
look at before the environment exists (the private Python, ffmpeg) is looked at here.

Linux: there was no check command, so `linux_checks` is it. It follows the prerequisites in the README and
docs/SERVICE.md and names a real fix for each failing row.
"""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import _legacy_hook
from .system import Cmd, Result

PROBE = "mac/bumble-probe"
BUMBLE_TAG = "v0.0.237"
BUMBLE_URL = "https://github.com/google/bumble"
PY = "python3.13"                      # the probe's Python (mac/bumble-probe/README.md)


@dataclass
class Fix:
    key: str
    label: str
    cmds: list
    elevated: bool = False             # any command here asks for the account password
    notes: tuple = ()                  # plain lines shown under the fix on the fix screen
    needs_idle: bool = False           # refused while the service shows a call or other calls


@dataclass
class Check:
    key: str
    label: str
    state: str                         # ok, bad, skip
    note: str = ""
    fix: Fix = None
    msg: str = ""                      # the real check's own words for a failure, home folder shortened
    optional: bool = False             # a skipped optional row does not stop `doctor` saying ready

    @property
    def tag(self):
        return "ok" if self.state == "ok" else "skipped" if self.state == "skip" else \
            "I can fix" if self.fix else "needs you"


# ----- Mac -----

# (key, friendly label, start of the PASS text, label before the colon in a FAIL line), in macphone.cmd_check's
# own words. tests/unit/test_wizard.py (test_every_phrase_the_parser_matches_is_still_in_the_real_check) pins every string below
# against the source of macphone.py.
MAC_ROWS = [
    ("root", "Not running as root", "not running as root", "not root"),
    ("arming", "No leftover safety switch in this terminal", "the arming variable is not set", "arming variable"),
    ("snooper", "Call audio is not being saved to disk", "BUMBLE_SNOOPER is not set", "snooper"),
    ("interpreter", "Private Python environment", "running with the probe's own Python", "interpreter"),
    ("vendor", "Bluetooth stack (Bumble) matches its checksums", "the vendored Bumble matches", "vendored Bumble"),
    ("state", "State folder is in an allowed place", "the state folder is in an allowed place", "state folder"),
    ("adapter", "USB adapter plugged in", "the USB adapter is plugged in", "adapter"),
    ("stages", "Adapter tests passed on this Mac", "every earlier probe stage passed", "probe stages"),
    ("firmware", "Adapter firmware files", "the firmware files match", "firmware"),
    ("moniker", "USB adapter is in the port it was set up with", "the USB adapter name from the probe preflight is usable", "USB moniker"),
    ("pairing", "Phone paired", "exactly one phone is paired", "pairing"),
    ("config", "Service config is in order", "service config: owner allowlisted", "service config"),
    ("preflight", "Service preflight", "the service's own preflight passes", "service preflight"),
]
GET_READY = ("root", "arming", "snooper", "venv", "vendor", "state", "adapter", "firmware")


def shorten(text, home=None):
    return str(text).replace(str(home or Path.home()), "~")


_SECRET_BITS = re.compile(r"\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b|\+?\d[\d ()-]{5,}\d")


def scrub(text):
    """Text for the details screen: Bluetooth addresses and long digit runs (phone numbers) are hidden, so the
    promise 'no numbers or addresses' is kept by this code and not by luck."""
    return _SECRET_BITS.sub("[hidden]", str(text))


def parse_mac_check(out, home=None):
    """{key: (ok, message)} from the output of `bin/mac-phone check`. A FAIL line no row knows is kept as 'other'."""
    rows = {}
    for line in out.splitlines():
        m = re.match(r"(PASS|FAIL)  (.*)", line)
        if not m:
            continue
        ok, text = m.group(1) == "PASS", m.group(2)
        for key, _label, passed, failed in MAC_ROWS:
            if (ok and text.startswith(passed)) or (not ok and text.startswith(failed + ":")):
                rows[key] = (ok, "" if ok else shorten(text.split(":", 1)[1].strip(), home))
                break
        else:
            if not ok:
                rows.setdefault("other", (False, shorten(text, home)))
    return rows


def mac_fixes(system):
    """The fixes for what the real checks cannot see before the environment exists. Commands from
    mac/bumble-probe/README.md, run in that folder."""
    probe = str(system.root / PROBE)
    out = {}
    pre = []
    if not system.have(PY):
        pre = [Cmd(("brew", "install", "python@3.13"))] if system.have("brew") else None
    venv = [Cmd((PY, "-m", "venv", ".venv"), probe),
            Cmd((".venv/bin/pip", "install", "--no-deps", "--only-binary=:all:", "--require-hashes",
                 "-r", "requirements.txt"), probe)]
    vendor = [Cmd(("git", "clone", BUMBLE_URL, "{tmp}/bumble")),
              Cmd(("git", "-C", "{tmp}/bumble", "checkout", BUMBLE_TAG)),
              Cmd((PY, "-I", "vendor_bumble.py", "{tmp}/bumble"), probe)]
    if pre is not None:
        out["venv"] = Fix("venv", "Create the private Python environment", pre + venv)
        out["vendor"] = Fix("vendor", "Fetch the Bluetooth stack, pinned to one commit", vendor)
    if system.have("brew"):
        out["ffmpeg"] = Fix("ffmpeg", "Install ffmpeg (checks the audio codec)", [Cmd(("brew", "install", "ffmpeg"))])
    return out


def folder_row(system, add):
    """Only when something is off: the old folder names in use is fine (ok, with the way out), both old and new
    existing is a failure, because the service would be reading the old one while the new one looks like the real one."""
    info = system.folders() or {}
    if info.get("both_exist"):
        add("folders", "Settings and state folders are settled", "bad",
            "Two folders exist for: " + ", ".join(info["both_exist"]) + ". The old one is in use. Run  sparephone migrate")
    elif info.get("legacy_in_use"):
        add("folders", "Settings and state folders are settled", "ok",
            "Old folder names in use (nothing is wrong). When convenient: sparephone migrate")


def mac_checks(system, home=None, full=False):
    """The rows of the Mac 'Get ready' screen, in order. Nothing is opened or changed. `full` (the doctor) also
    returns every later requirement of the real check; a row that could not be looked at stays a skipped row, and
    the doctor does not call that ready."""
    root = system.root
    fixes = mac_fixes(system)
    venv_py = root / PROBE / ".venv" / "bin" / "python"
    rows = []
    venv_ok = venv_py.is_file()
    vendor_present = (root / PROBE / "vendor" / "bumble").is_dir()
    real = {}
    if venv_ok:
        done = system.run([str(root / "bin" / "mac-phone"), "check"], timeout=300)
        real = parse_mac_check(done.out, home)
        if not real:
            real = {"other": (False, "the check printed nothing; run bin/mac-phone check to see why")}
    labels = {k: lab for k, lab, _p, _f in MAC_ROWS}

    def add(key, label, state, note="", fix=None, msg=""):
        rows.append(Check(key, label, state, note, fix, msg))

    ok_py, why_py = real.get("interpreter", (venv_ok, ""))
    venv_good = venv_ok and ok_py
    add("venv", labels["interpreter"], "ok" if venv_good else "bad",
        "" if venv_good or fixes.get("venv") else "Install Python 3.13 (python.org or Homebrew), then check again.",
        fixes.get("venv"), why_py)
    for key in ("root", "arming", "snooper", "vendor", "state", "adapter", "firmware"):
        if key in real:
            ok, msg = real[key]
            fix = None if ok else fixes.get("vendor") if key == "vendor" else None
            note = "" if ok or key in ("adapter", "firmware") else msg
            add(key, labels[key], "ok" if ok else "bad", note, fix, msg)
        elif key == "vendor":
            add(key, labels[key], "bad" if not vendor_present else "skip",
                "checked after the fixes" if vendor_present else "", fixes.get("vendor") if not vendor_present else None)
        else:
            add(key, labels[key], "skip", "checked after the fixes")
    add("ffmpeg", "ffmpeg (checks the audio codec)", "ok" if system.have("ffmpeg") else "bad",
        fix=None if system.have("ffmpeg") else fixes.get("ffmpeg"))
    if "other" in real:
        msg = real["other"][1]
        if msg.startswith("probe code: could not be loaded"):       # the venv exists, but its libraries did not install
            add("other", "Probe code and its libraries", "bad", msg, fixes.get("venv"), msg)
        else:
            add("other", "Another requirement", "bad", msg, None, msg)
    if full:
        for key in ("stages", "moniker", "pairing", "config", "preflight"):
            if key in real:
                ok, msg = real[key]
                add(key, labels[key], "ok" if ok else "bad", "" if ok else msg, None, msg)
            else:
                add(key, labels[key], "skip", "could not be checked yet")
    else:
        add("paired", labels["pairing"], "skip", "comes after this screen")
    if full:
        doctor_info_rows(system, system.host(), None, add)
    add("usb", "USB library and USB guards", "skip", "checked when the service starts")
    rows[-1].optional = True
    folder_row(system, add)
    return rows


# ----- Linux -----

REQUIRED_TOOLS = {"bluetoothctl": "bluez-utils", "busctl": "", "pactl": "libpulse", "pw-link": "pipewire",
                  "pw-dump": "pipewire", "wpctl": "wireplumber"}
ROUTING_FILES = (".config/pipewire/pipewire.conf.d/50-sparephone-sinks.conf",
                 ".config/wireplumber/wireplumber.conf.d/60-sparephone-call-routing.conf")
# The same two files under the names a box set up under the earlier name still has (legacy only; empty without it);
# either family counts as installed.
OLD_ROUTING_FILES = _legacy_hook.get("OLD_ROUTING_FILES", ())


def routing_installed(home):
    return any(all((Path(home) / f).is_file() for f in family)
               for family in (ROUTING_FILES, OLD_ROUTING_FILES) if family)


SERVICE_NOTES = ("It runs in the background: that means it runs while you are logged in, and starts again each "
                 "time you log in. It does not run when nobody is logged in.",
                 "The unit is a copy that names this folder, so if you move the folder, run setup again.")
ROUTING_NOTES = ("This restarts the computer's audio (PipeWire and WirePlumber): all sound on this computer stops for "
                 "a moment, and the phone's audio card comes back a few seconds later.",)
TESTED_WITH = "tested with PipeWire 1.6.9 and WirePlumber 0.5.18"
TELEPHONY_NAME = "org.pipewire.Telephony"
NO_TELEPHONY = "this PipeWire is too old for calls, or WirePlumber's Bluetooth monitor is not running"


def unit_checkout(unit_text, home):
    """The folder the installed unit runs from, read from its ExecStart (as ~/name), or None when it says nothing."""
    names = "|".join(re.escape(n) for n in ("sparephoned",) + tuple(_legacy_hook.get("OLD_DAEMON_EXECUTABLES", ())))
    m = re.search(rf"^ExecStart=(\S+)/bin/(?:{names})\b", unit_text or "", re.M)
    if not m:
        return None
    return shorten(m.group(1).replace("%h", str(home)), home)


def unit_checkout_path(unit_text, home):
    """The same folder as `unit_checkout`, as an absolute Path (for comparing), or None."""
    short = unit_checkout(unit_text, home)
    return None if short is None else Path(short.replace("~", str(home), 1) if short.startswith("~") else short)


def same_folder(a, b):
    """True when two folder names are the same place: both are expanded and resolved, so a symlink, a `~` and a
    systemd `%h` all compare equal to the real path. A path that cannot be resolved compares as different."""
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def checkout_bin(system, home, fam):
    """Where the installers are run from: a box on the earlier unit names keeps its own checkout (the unit expects it
    there; legacy decides where); every other box runs them from the folder this was started from."""
    if fam == "old":
        return _legacy_hook.submodule("wizard").checkout_bin(home)
    return Path(system.root) / "bin"


def service_base(fam):
    """The unit name `systemctl start` takes for a family ('old' exists only with legacy support)."""
    return _legacy_hook.get("OLD_SERVICE_BASE", "sparephone") if fam == "old" else "sparephone"


def unit_family(system):
    """'old' (the earlier family's service installed; legacy only), 'new' (sparephone.service), 'none' or 'both', and the
    two cat results. Read through the system object, so a test can say which exists."""
    new = system.run(["systemctl", "--user", "cat", "sparephone.service"])
    old_unit = _legacy_hook.get("OLD_SERVICE", None)
    old = system.run(["systemctl", "--user", "cat", old_unit]) if old_unit else Result(1)
    fam = "both" if new.rc == 0 and old.rc == 0 else "new" if new.rc == 0 else "old" if old.rc == 0 else "none"
    return fam, new, old


def audio_watch_fix(home, system=None, fam="old"):
    """The audio watch (a timer every 15 s): without it a fresh install has no audio card after the phone
    reconnects. The script restarts no audio service. Called the way its header documents: no arguments."""
    where = checkout_bin(system, home, fam) if system is not None else Path(home) / _legacy_hook.get("OLD_CHECKOUT_DIR", "sparephone") / "bin"
    return Fix("audio_watch", "Install the audio watch", [Cmd((str(where / "install-audio-watch"),))])


def watch_row(system, home, full, add, fam="old"):
    """Is the audio watch installed? The doctor asks the running service (status.audio_watch.installed) and falls
    back to the unit when the service is down; the wizard, before the service exists, asks systemd."""
    state = system.service_state() if full else None
    watch = state.get("audio_watch") if isinstance(state, dict) else None
    if isinstance(watch, dict) and isinstance(watch.get("installed"), bool):
        ok, problem = watch["installed"], watch.get("problem")
    else:
        ok = any(system.run(["systemctl", "--user", "cat", t]).rc == 0
                 for t in ("sparephone-audio-watch.timer", _legacy_hook.get("OLD_WATCH_TIMER", None)) if t)
        problem = None
    note = "" if ok and not problem else str(problem) if ok else "Without it the phone's audio card is gone after it reconnects."
    if ok and not problem and full:                    # read-only: the folder the timer would run from
        where = system.run([str(checkout_bin(system, home, fam) / "install-audio-watch"), "--where"])
        if where.rc == 0 and where.out.strip():
            note = f"The timer runs from {shorten(where.out.strip(), home)}."
    add("audio_watch", "Audio watch is installed", "ok" if ok else "bad", note,
        None if ok else audio_watch_fix(home, system, fam))


def telephony_row(system, full, add):
    """One busctl call: does PipeWire own org.pipewire.Telephony on the user bus? Checked on the real machine with
    Bluetooth off and no phone: the name is owned (GetModems answers an empty list). So a missing name is a real
    failure at any time, before pairing too."""
    label = f"PipeWire telephony service ({TESTED_WITH})"
    if not system.have("busctl"):
        return add("telephony", label, "skip", "needs busctl")
    done = system.run(["busctl", "--user", "--json=short", "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                       "org.freedesktop.DBus", "NameHasOwner", "s", TELEPHONY_NAME])
    try:
        has = json.loads(done.out)["data"][0] if done.rc == 0 else None
    except (ValueError, KeyError, IndexError, TypeError):
        has = None
    if has is True:
        add("telephony", label, "ok")
    elif has is False:
        add("telephony", label, "bad", f"{NO_TELEPHONY} ({TELEPHONY_NAME} is not on the user bus).")
    else:
        add("telephony", label, "skip", "the user bus could not be asked")


def doctor_info_rows(system, host, state, add):
    """Keep awake and Speech: what is set and what is true right now. Information rows (always ok, optional): a lid
    switch not held on battery is the setting working, not a fault."""
    from .. import policy, statusrows
    note = statusrows.keep_awake_text((state or {}).get("keep_awake"), host.os, policy.load_config().keep_awake)
    if state is None and host.os == "linux":
        note = f"the service is not running, so nothing is held now (setting: {policy.load_config().keep_awake})"
    add("keep_awake", "Keep awake with the lid closed", "ok", note)
    speech = system.speech_text()
    if speech:
        add("speech", "Speech engines", "ok", speech)


def linux_checks(system, home=None, python_ok=None, full=False):
    """The Linux doctor: every documented prerequisite, one row each, with the real fix. Nothing is changed.
    `python_ok` lets a test say the interpreter is old; the default reads this interpreter."""
    import sys
    home = Path(home or Path.home())
    host = system.host()
    rows = []
    need_pkgs = []                                    # package names for one `pacman` fix

    def add(key, label, state, note="", fix=None):
        rows.append(Check(key, label, state, note, fix))

    def pkg_row(key, label, pkgs, missing_note):
        if not pkgs:
            add(key, label, "ok")
        elif host.pacman:
            need_pkgs.extend(p for p in pkgs if p not in need_pkgs)
            add(key, label, "bad", missing_note)
        else:
            add(key, label, "bad", f"Install {' '.join(pkgs)} with your package manager (Arch package names).")

    ok = (sys.version_info >= (3, 11)) if python_ok is None else python_ok
    add("python", "Python 3.11 or newer", "ok" if ok else "bad",
        "" if ok else "Install Python 3.11 or newer with your package manager.")
    have = {t: system.have(t) for t in REQUIRED_TOOLS}
    core = [("bluez", have["bluetoothctl"]), ("bluez-utils", have["bluetoothctl"]),
            ("pipewire", have["pw-dump"]), ("wireplumber", have["wpctl"])]
    pkg_row("core", "BlueZ, PipeWire and WirePlumber", [p for p, present in core if not present], "")
    bind = system.run(["python3", "-c", "import dbus, gi"])
    pkg_row("bindings", "Python bindings (dbus, gobject)",
            [] if bind.rc == 0 else ["python-dbus", "python-gobject"], "")
    obex = system.run(["systemctl", "--user", "cat", "obex.service"])
    pkg_row("obex", "File-transfer helper (bluez-obex)", [] if obex.rc == 0 else ["bluez-obex"], "")
    tools_missing = [t for t, present in have.items() if not present]
    tool_pkgs = sorted({REQUIRED_TOOLS[t] for t in tools_missing if REQUIRED_TOOLS[t]})
    if tools_missing and not tool_pkgs:               # busctl comes with systemd; nothing to install by name
        add("tools", "Tools: bluetoothctl, busctl, pactl, pw-link", "bad", "busctl comes with systemd; install it.")
    else:
        pkg_row("tools", "Tools: bluetoothctl, busctl, pactl, pw-link", tool_pkgs, "")
    if have["bluetoothctl"]:
        shown = system.run(["bluetoothctl", "show"])
        on = "Powered: yes" in shown.out
        add("power", "Bluetooth is switched on", "ok" if on else "bad", "",
            None if on else Fix("power", "Switch Bluetooth on", [Cmd(("bluetoothctl", "power", "on"))]))
    else:
        add("power", "Bluetooth is switched on", "skip", "needs bluetoothctl")
    root = system.root
    fam, new_unit, old_unit = unit_family(system)
    if fam in ("new", "none"):
        # The new unit is a COPY that names this checkout's real path (bin/install-service), so the folder's name
        # and place do not matter and there is nothing to link.
        add("place", f"The service runs from {shorten(root, home)}" if fam == "new" else
            f"This folder is {shorten(root, home)}", "ok")
        enabled = fam == "new" and system.run(["systemctl", "--user", "is-enabled", "sparephone.service"]).rc == 0
        add("service", "Phone service is installed and enabled", "ok" if enabled else "bad",
            "" if enabled else "It must be enabled, or it does not start again after a reboot or a new login." if fam == "new" else "",
            None if enabled else Fix("service", "Install and enable the phone service",
                                     [Cmd((str(root / "bin" / "install-service"),))], notes=SERVICE_NOTES))
    else:                                             # "both" or "old": exist only with legacy support
        _legacy_hook.submodule("wizard").linux_old_rows(fam, system, home, root, old_unit, add, rows)
    watch_row(system, home, full, add, "old" if fam == "old" else "new")
    telephony_row(system, full, add)
    if full:                                          # the doctor: what the later wizard steps do must be true too
        from .. import policy
        paired = system.run(["bluetoothctl", "devices", "Paired"]).out if have["bluetoothctl"] else ""
        name = policy.phone_name()
        n = sum(1 for line in paired.splitlines() if name in line)
        add("paired", f"Phone paired, named {name}", "ok" if n == 1 else "bad",
            "" if n == 1 else "Pair the phone: run  bin/sparephone setup")
        if routing_installed(home):
            ready = system.run(["python3", "-m", "sparephone.links", "--preflight"], cwd=str(root))
            add("routing", "Call routing is installed and ready", "ok" if ready.rc == 0 else "bad",
                "" if ready.rc == 0 else "The audio check did not pass: python3 -m sparephone.links --preflight")
        else:
            add("routing", "Call routing rule is installed", "bad", "It needs the paired phone.",
                linux_routing_fix(system, home))
        state = system.service_state()
        link = (state.get("link") or {}) if isinstance(state, dict) else {}
        if state is None:
            add("phone_link", "Phone is connected with its audio card", "skip", "the service is not running")
        else:
            up = link.get("telephony") is True and link.get("card") is True
            add("phone_link", "Phone is connected with its audio card", "ok" if up else "bad",
                "" if up else "the phone is not connected or has no audio card")
        cfg = policy.load_config()
        add("config", "Owner number and limits are saved", "ok" if cfg.loaded and cfg.owner else "bad",
            "" if cfg.loaded and cfg.owner else f"{cfg.problem or 'no owner number'}: run  bin/sparephone setup")
        doctor_info_rows(system, host, state, add)
    elif routing_installed(home):
        add("routing", "Call routing rule is installed", "ok")
    else:
        add("routing", "Call routing rule is installed", "skip", "installed after pairing, because it needs the phone")
    add("flite", "Voice for the greeting (flite)", "ok" if system.have("flite") else "skip",
        "" if system.have("flite") else "only needed if the agent answers with a greeting")
    rows[-1].optional = True
    folder_row(system, add)
    if need_pkgs:
        pkgs = tuple(need_pkgs)
        fix = Fix("packages", "Install the missing packages", [Cmd(("sudo", "pacman", "-S", "--needed") + pkgs)], True)
        for row in rows:
            if row.key in ("core", "bindings", "obex", "tools") and row.state == "bad" and not row.note:
                row.fix = fix
    return rows


def _bin_dir(system, home=None):
    """This checkout's bin folder; where legacy support exists, written through the earlier checkout link when that
    link points here (it reads shorter)."""
    link_name = _legacy_hook.get("OLD_CHECKOUT_DIR", None)
    if link_name:
        link = Path(home or Path.home()) / link_name
        try:
            if link.exists() and link.resolve() == Path(system.root).resolve():
                return link / "bin"
        except OSError:
            pass
    return Path(system.root) / "bin"


def linux_routing_fix(system, home=None):
    """Installed after pairing: needs the phone's address, and a restart of the audio stack."""
    return Fix("routing", "Install the call routing rule", [
        Cmd((str(_bin_dir(system, home) / "install-routing"),)),
        Cmd(("systemctl", "--user", "restart", "pipewire", "pipewire-pulse", "wireplumber"))],
        notes=ROUTING_NOTES, needs_idle=True)


def collect_fixes(rows):
    """The distinct fixes of the failing rows, in row order (one packages fix serves several rows)."""
    seen, out = set(), []
    for row in rows:
        if row.state == "bad" and row.fix and row.fix.key not in seen:
            seen.add(row.fix.key)
            out.append(row.fix)
    return out


# ----- one failure, explained -----

def explain(key, msg=""):
    """(title, what happened, why it matters, [things to do]) for a failed Mac row; one thing to do."""
    if key == "adapter":
        return ("The USB adapter was not found",
                "The Mac does not see the USB Bluetooth adapter.",
                "The phone link runs through this adapter, so nothing can start without it.",
                ["Plug the adapter into a USB port on this Mac. Use the same port every time.", "Then press r."])
    if key == "moniker" and "different USB port" in msg:
        return ("The USB adapter is in a different port",
                "The adapter is plugged in, but not in the port it was set up with.",
                "The program finds the adapter by its port. A different port looks like a different device, "
                "so the phone link cannot start.",
                ["Move the adapter back to the port it was in before.", "Then press r."])
    if key == "stages":
        return ("The adapter tests need to run again",
                "The earlier adapter tests were done on a different macOS build, or are missing.",
                "A macOS update resets the evidence that the adapter works here, so the tests must be repeated.",
                ["Run  bin/sparephone setup  again. It repeats the tests and pairs the phone."])
    if key == "firmware":
        return ("The adapter firmware is not in order",
                "The firmware files are missing, or do not match their expected checksums.",
                "The setup never uses a firmware file it could not check.",
                ["Run  bin/sparephone setup  again to fetch and check them."])
    if key == "interpreter":
        return ("The private Python environment is missing",
                "The Python environment the phone service needs is not set up.",
                "Without it the Bluetooth stack cannot run.",
                ["Run  bin/sparephone setup  and choose to fix what is missing."])
    return ("A check did not pass",
            msg or "A requirement of the Mac route is not met.",
            None,
            ["Fix that, then press r.", "Run  bin/sparephone doctor  to see every check."])
