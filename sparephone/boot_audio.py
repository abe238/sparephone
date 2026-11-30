"""The guards and live readers of the audio watch: decide(), the facts it
needs (service status, BlueZ connection, call list) and the log save. The
rules, the state machine and the history are in sparephone/audio_watch.py
and docs/SERVICE.md. The file name is a leftover of the first version, a
once-per-boot unit that no longer exists. No address is ever
printed or saved.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import paths
from .policy import phone_name

STATUS_TIMEOUT, BUSCTL_TIMEOUT, SAVE_TIMEOUT, RESTART_TIMEOUT = 10, 5, 30, 60
# The saved log: the last minutes before and around an action, not the whole
# boot (2026-11-28: 102 MB, 12 s CPU, a 497 MB peak). A few files are kept.
SAVE_SINCE_MIN, SAVE_MAX_LINES, SAVE_KEEP = 10, 20000, 5
_ADDR = re.compile(r"([0-9A-Fa-f]{2}[:_]){5}[0-9A-Fa-f]{2}")
# Hands-free command lines (PipeWire logs each one at debug: "RFCOMM << ...")
# carry caller numbers, dialed numbers and tones. Such a line is left out whole:
# a single tone digit or a short number cannot be told apart by its length.
# "Queueing command: AT..." has no RFCOMM in it; "Failed to parse number: ..."
# is the plugin's other line that names a number.
# "Failed to send tones: 12" is logged at info level and names the digits.
_AT_LINE = re.compile(r"RFCOMM|\bAT[D+]|\+C(LIP|CWA|LCC|NUM)|dial|parse number|tones", re.I)
# After each received command the plugin also dumps its bytes, on separate
# hex-only lines ("0x...: 0d 0a 2b 43 ..."): a caller number in hex, with
# spaces between the bytes, which neither rule above would catch.
_HEXDUMP = re.compile(r"0x[0-9A-Fa-f]+:\s+(?:[0-9A-Fa-f]{2}\s+)*[0-9A-Fa-f]{2}\s*$")
_LINE = re.compile(r"[^\n]*\n|[^\n]+")   # only \n ends a line (str.splitlines cuts at \r, \x1c, ... too)
_NUMBER = re.compile(r"\+?[0-9]{7,}")     # the backstop for every other line


# "profiles 00000108 00000008 connectable:0000018c": the two 8-digit profile
# masks that follow the word are the evidence the saved log exists for, not
# numbers. Only those two tokens are kept; every other long digit run on the
# same line is masked like anywhere else.
_PROFILES = re.compile(r"(\bprofiles(?: changed to)? )([0-9A-Fa-f]{8}) ([0-9A-Fa-f]{8})\b")


def _mask_numbers(line):
    m = _PROFILES.search(line)
    if not m:
        return _NUMBER.sub("<number>", line)
    return (_NUMBER.sub("<number>", line[:m.start()]) + m.group(0)
            + _NUMBER.sub("<number>", line[m.end():]))


def scrub(text):
    """The journal text as it may be stored: no hands-free command line, no
    byte dump, no address, no run of 7 or more digits. NOT a guarantee that no
    number survives: a shorter number, or one written with separators, on a
    line of another kind is kept (docs/SERVICE.md)."""
    kept, dropped = [], 0
    for line in _LINE.findall(text):
        if _AT_LINE.search(line) or _HEXDUMP.search(line):
            dropped += 1
        else:
            kept.append(_mask_numbers(_ADDR.sub("<addr>", line)))
    if dropped:
        kept.append(f"[sparephone: {dropped} line(s) left out: hands-free commands may carry numbers]\n")
    return "".join(kept)


def decide(facts):
    """facts: status (the service's status dict, or None if unreadable),
    phone_connected (True/False/None), calls (fresh count of the calls on every
    hands-free gateway, any phone's, or None if not read), calls_unread (True
    if that count was asked for and could not be read). Returns
    ("restart" | "decline", reason). Pure."""
    st = facts.get("status")
    if not st or st.get("status") != "ok":
        return "decline", "status_unreadable: service status could not be read"
    if st.get("call") or st.get("other_calls") or st.get("unclaimed_call"):
        return "decline", "call_up: a call is up, ringing or unclaimed"
    if facts.get("phone_connected") is not True:
        return "decline", "phone_not_connected: the phone is not connected (or that could not be read)"
    link = st.get("link")
    if not isinstance(link, dict) or not isinstance(link.get("card"), bool):
        return "decline", "no_card_field: status has no card field"
    if link["card"]:
        return "decline", "no_race: the phone's card exists"
    if link.get("telephony") and facts.get("calls") != 0:
        return "decline", "calls_unread: telephony is up but the call list did not read as empty"
    if facts.get("calls"):                 # without the phone's gateway: another phone's call
        return "decline", "gateway_call: a call is up on a hands-free gateway"
    if facts.get("calls_unread"):          # another phone's gateway may carry a call we cannot see
        return "decline", "gateways_unread: the hands-free call list could not be read"
    return "restart", "the phone is connected but has no audio card"


def _status():
    """The service's light status (only what decide() reads; no pairing read),
    or the full one from a service that does not have it yet."""
    from . import client
    try:
        st = client.request("watch_status", timeout=STATUS_TIMEOUT)
        if st.get("status") == "invalid_argument":
            st = client.request("status", timeout=STATUS_TIMEOUT)
        return st
    except Exception:
        return None


class LiveIO:
    def gather(self):
        st = _status()
        connected = _phone_connected()
        calls = _call_count() if st else None
        return {"status": st, "phone_connected": connected, "calls": calls,
                "calls_unread": bool(st) and calls is None}

    def save_logs(self):
        d = paths.ensure_private_dir(paths.state_dir() / "boot-audio")
        out = subprocess.run(["journalctl", "--user", "-b", f"--since=-{SAVE_SINCE_MIN}min",
                              f"--lines={SAVE_MAX_LINES}", "-u", "wireplumber", "-u", "pipewire",
                              "--no-pager", "-o", "short-precise"], capture_output=True, text=True,
                             timeout=SAVE_TIMEOUT).stdout
        p = d / f"{_boot_id()}-{int(time.time())}.log"
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(scrub(out))
        for old in sorted(d.glob("*.log"), key=lambda q: q.stat().st_mtime)[:-SAVE_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass

    def status_after(self):
        return _status()

    def log(self, line):
        print(_ADDR.sub("<addr>", line), flush=True)


def _boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


def _phone_connected():
    """True/False from BlueZ for the phone's pairing; None if unreadable."""
    try:
        r = subprocess.run(["busctl", "--system", "--json=short", "call", "org.bluez", "/",
                            "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"],
                           capture_output=True, text=True, timeout=BUSCTL_TIMEOUT, check=True)
        devs = [i["org.bluez.Device1"] for i in json.loads(r.stdout)["data"][0].values()
                if "org.bluez.Device1" in i]
        name = phone_name()
        mine = [d for d in devs if d.get("Name", {}).get("data") == name
                and d.get("Paired", {}).get("data")]
        if not mine:
            return False
        return any(bool(d.get("Connected", {}).get("data")) for d in mine)
    except Exception:
        return None


TEL = "org.pipewire.Telephony"


def _busctl(dest, path, iface, method, *args, deadline):
    r = subprocess.run(["busctl", "--user", "--json=short", "call", dest, path, iface, method, *args],
                       capture_output=True, text=True,
                       timeout=max(0.1, deadline - time.monotonic()), check=True)
    return json.loads(r.stdout)["data"][0]


def _call_count():
    """Calls on every hands-free gateway listed, whichever phone it belongs to
    (a restart drops them all); None if anything could not be read. A failed
    read is 0 only when the bus itself says the Telephony service is not
    there: then no gateway exists. All reads share one BUSCTL_TIMEOUT."""
    deadline = time.monotonic() + BUSCTL_TIMEOUT
    listed = False
    try:
        # Shape captured on the live machine on 2026-11-28 (PipeWire 1.6.9):
        # {"type":"a{oa{sv}}","data":[{"/org/pipewire/Telephony/ag1":{}}]}, a dict keyed
        # by gateway path. Anything else is "not read", never "no gateways".
        gateways = _busctl(TEL, "/org/pipewire/Telephony", "org.ofono.Manager", "GetModems", deadline=deadline)
        if not isinstance(gateways, dict) or not all(str(p).startswith("/") for p in gateways):
            raise ValueError("unexpected GetModems shape")
        listed = True
        return sum(len(_busctl(TEL, p, "org.ofono.VoiceCallManager", "GetCalls", deadline=deadline))
                   for p in list(gateways))
    except Exception:
        pass
    try:
        if not listed and _busctl("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                   "NameHasOwner", "s", TEL, deadline=deadline) is False:
            return 0
    except Exception:
        pass
    return None                     # any unreadable gateway: the count is unknown
