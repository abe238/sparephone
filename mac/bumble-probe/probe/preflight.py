"""Preflight: read-only checks. Opens no USB device.

Everything here either reads files, runs read-only system tools (sw_vers, ioreg, lsof, nvram,
ffmpeg) or loads the bundled libusb dylib without initializing it.
"""
import hashlib
import os
import plistlib
import re
import subprocess
from pathlib import Path

from probe import boot, msbc, usbguard
from probe.util import ProbeError, load_config, macos_build, say, write_marker

VID, PID = 0x2357, 0x0604
FIRMWARE_FILES = ("rtl8761bu_fw.bin", "rtl8761bu_config.bin")  # the config file is optional
NVRAM_VAR = "bluetoothHostControllerSwitchBehavior"


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_firmware(cfg):
    """Return (ok, lines). The firmware must exist and match the operator's expected hashes."""
    fw_dir = Path(cfg["firmware_dir"])
    expected = cfg.get("expected_sha256", {})
    lines, ok = [], True
    for name in FIRMWARE_FILES:
        path = fw_dir / name
        optional = name != FIRMWARE_FILES[0]
        if not path.is_file():
            if optional and name not in expected:
                lines.append(f"{name}: absent (optional)")
                continue
            ok = False
            lines.append(f"{name}: MISSING in {fw_dir}")
            continue
        digest = sha256_file(path)
        want = expected.get(name)
        if not want:
            ok = False
            lines.append(f"{name}: sha256 {digest} but no expected hash in config.json")
        elif want.lower() != digest:
            ok = False
            lines.append(f"{name}: sha256 {digest} DOES NOT MATCH expected {want}")
        else:
            lines.append(f"{name}: sha256 {digest} matches expected")
    return ok, lines


def location_to_usb_path(location_id):
    """libusb darwin: bus = top byte; ports = the nonzero nibbles after it. UNVERIFIED on this Mac."""
    bus = (location_id >> 24) & 0xFF
    ports = []
    for shift in range(20, -1, -4):
        nibble = (location_id >> shift) & 0xF
        if nibble == 0:
            break
        ports.append(nibble)
    if not ports:
        raise ProbeError("cannot derive a USB port path from the location id")
    return f"{bus}-{'.'.join(map(str, ports))}"


def parse_ioreg_usb(plist_bytes):
    """Return a list of dicts, one per USB device: vid, pid, name, location, configuration, and who holds it.

    - device_owner: the device's UsbExclusiveOwner ("pid N, Program"), or None. A program that opened the device
      exclusively owns it; nobody else can configure it or claim its interfaces safely.
    - interfaces: one dict per IOUSBHostInterface: number (bInterfaceNumber), owner (its UsbExclusiveOwner or None)
      and children ("Class (Name)" of each driver or user client attached to that interface).
    - device_clients: "Class (Name)" of each object attached to the device itself, not to an interface. An
      AppleUSBHostDeviceUserClient is a program with a non-exclusive handle (its name is the program: Chrome and
      Electron apps open one on every USB device at startup).
    - id, interfaces[].id: IORegistryEntryID, so two reads show whether macOS rebuilt an object in between.
    - interfaces[].creators, device_creators: "Class by pid N, Program" (IOUserClientCreator) for each child, the
      only way to tell this process's user client from another Python's: there are dozens of "Python" processes.
    """
    if not plist_bytes.strip():
        return []  # ioreg prints nothing when no entry matches
    # Device strings can hold raw control bytes (this adapter's product name has a 0x03), which XML forbids.
    roots = plistlib.loads(re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", plist_bytes))
    found = []

    def label(obj):
        return f"{obj.get('IOObjectClass', '?')} ({obj.get('IORegistryEntryName', '?')})"

    def creator(obj):
        return f"{obj.get('IOObjectClass', '?')} by {obj.get('IOUserClientCreator') or 'no creator'}"

    def walk(entry):
        # With -l an IOUSBHostInterface also carries idVendor/idProduct: only a non-interface entry is a device.
        if "idVendor" in entry and "idProduct" in entry and entry.get("IOObjectClass") != "IOUSBHostInterface":
            interfaces, clients, creators = [], [], []
            for child in entry.get("IORegistryEntryChildren", []):
                if child.get("IOObjectClass") == "IOUSBHostInterface":
                    interfaces.append({
                        "number": child.get("bInterfaceNumber"),
                        "id": child.get("IORegistryEntryID"),
                        "owner": child.get("UsbExclusiveOwner"),
                        "children": [label(c) for c in child.get("IORegistryEntryChildren", [])],
                        "creators": [creator(c) for c in child.get("IORegistryEntryChildren", [])],
                    })
                else:
                    clients.append(label(child))
                    creators.append(creator(child))
            found.append(
                {
                    "vid": entry["idVendor"],
                    "pid": entry["idProduct"],
                    "name": entry.get("USB Product Name") or entry.get("kUSBProductString") or "?",
                    "location": entry.get("locationID"),
                    "configuration": entry.get("kUSBCurrentConfiguration"),
                    "device_owner": entry.get("UsbExclusiveOwner"),
                    "interfaces": interfaces,
                    "device_clients": clients,
                    "id": entry.get("IORegistryEntryID"),
                    "device_creators": creators,
                }
            )
        for child in entry.get("IORegistryEntryChildren", []):
            walk(child)

    for root in roots if isinstance(roots, list) else [roots]:
        walk(root)
    return found


def run_ioreg():
    # -l is required: without it ioreg prints properties only for the matched devices, so interfaces come back with
    # no bInterfaceNumber and no UsbExclusiveOwner and user clients with no IOUserClientCreator (found 2026-12-02,
    # after two starts were refused with "owner nobody" by a check that could never see an interface's owner).
    done = subprocess.run(["ioreg", "-a", "-l", "-r", "-c", "IOUSBHostDevice"], capture_output=True, timeout=30)
    if done.returncode != 0:
        raise ProbeError("ioreg failed")
    return done.stdout


DEVICE_USER_CLIENT = "AppleUSBHostDeviceUserClient"


def check_usb_devices(devices, allow_children=False, note=say):
    """The rule before this program opens the adapter. Exactly one 2357:0604. Returns (dongle, others).

    Refused: a device or interface exclusive owner (another program holds the adapter), any driver or user client
    on an interface (claiming would fight it), any device-level object other than a program's non-exclusive user
    client, and a configuration other than none, 0 or 1. A non-exclusive AppleUSBHostDeviceUserClient alone passes
    with a NOTE naming the programs: it does not stop this program from owning the device and its interfaces,
    and the check after the open (check_owner_after_open) proves that it did. allow_children (the config key
    allow_interface_children) lets interface children through, and nothing else.
    """
    ours = [d for d in devices if (d["vid"], d["pid"]) == (VID, PID)]
    others = [d for d in devices if (d["vid"], d["pid"]) != (VID, PID)]
    if len(ours) != 1:
        raise ProbeError(f"expected exactly one 2357:0604 adapter, found {len(ours)}")
    dongle = ours[0]
    interfaces = dongle.get("interfaces") or []
    holders = []
    if dongle.get("device_owner"):
        holders.append(f"the device ({dongle['device_owner']})")
    holders += [f"interface {i.get('number')} ({i['owner']})" for i in interfaces if i.get("owner")]
    if holders:
        raise ProbeError(
            f"another program already holds the adapter exclusively: {', '.join(holders)}. "
            "Quit that program (or stop the running phone service) and rerun."
        )
    clients = dongle.get("device_clients") or []
    strangers = [c for c in clients if not c.startswith(DEVICE_USER_CLIENT + " ")]
    if strangers:
        raise ProbeError(
            f"something other than a program's user client is attached to the adapter ({', '.join(strangers)}); "
            "claiming would fight it. Investigate before rerunning."
        )
    children = [c for i in interfaces for c in i.get("children", [])]
    if children and not allow_children:
        raise ProbeError(
            "a driver or program is attached to an adapter interface "
            f"({', '.join(children)}); claiming would fight it. "
            "If a program is named, quit it and rerun. "
            'Investigate, or set "allow_interface_children": true in config.json to override.'
        )
    config = dongle.get("configuration")
    if config not in (None, 0, 1):  # None or 0: unconfigured, the first USB stage sets configuration 1
        raise ProbeError(
            f"the adapter reports USB configuration {config}; this program only ever sets configuration 1 "
            "on an unconfigured adapter. Unplug and replug the adapter and rerun preflight."
        )
    if clients:
        programs = ", ".join(c[len(DEVICE_USER_CLIENT) + 1:].strip("()") for c in clients)
        note(f"NOTE: {programs} has the adapter open without exclusive access (Chrome and Electron apps do this "
             "with every USB device); allowed, and the check after the open confirms this program owns it")
    return dongle, others


def require_adapter_free(allow_children=False, note=say):
    """Read ioreg now and apply check_usb_devices: the last look before this process enables USB."""
    return check_usb_devices(parse_ioreg_usb(run_ioreg()), allow_children, note)


def owner_pid(owner):
    """The pid in a UsbExclusiveOwner string ("pid 123, Python"), or None when there is none to read."""
    found = re.match(r"\s*pid (\d+)\b", owner) if isinstance(owner, str) else None
    return int(found.group(1)) if found else None


def check_owner_after_open(devices, pid, claimed):
    """After the open, before firmware: THIS process (pid) must own the device and every interface it claimed.

    libusb can return a handle without exclusive access (the open reports success when the device was already
    held), and Bumble claims interfaces after a failed configuration step. Any interface it did not claim must
    have no other owner. Raises ProbeError, which stops the stage or the service before anything is sent.
    """
    ours = [d for d in devices if (d["vid"], d["pid"]) == (VID, PID)]
    if len(ours) != 1:
        raise ProbeError(f"after the open: expected exactly one 2357:0604 adapter, found {len(ours)}")
    dongle = ours[0]
    problems = []
    if owner_pid(dongle.get("device_owner")) != pid:
        problems.append(f"the device's exclusive owner is {dongle.get('device_owner') or 'nobody'}")
    by_number = {i.get("number"): i for i in dongle.get("interfaces") or []}
    for number in claimed:
        if number not in by_number:
            problems.append(f"interface {number} is not in the registry")
            continue
        owner = by_number[number].get("owner")
        if owner_pid(owner) != pid:
            problems.append(f"interface {number}'s exclusive owner is {owner or 'nobody'}")
    for number, iface in by_number.items():
        if number not in claimed and iface.get("owner") and owner_pid(iface["owner"]) != pid:
            problems.append(f"interface {number} is held by {iface['owner']}")
    if problems:
        raise ProbeError(
            f"this process (pid {pid}) does not hold the adapter exclusively after the open: {'; '.join(problems)}. "
            "Stopped before the firmware step. Quit the other program, unplug and replug the adapter, and rerun."
        )
    return dongle


def adapter_snapshot(devices):
    """One line describing the adapter's registry state, for the checkpoint log: configuration, device id and
    owner, each interface's id, owner and children (with the pid that created each user client), and the
    device-level clients. Built from parse_ioreg_usb output; prints no serial number and no address."""
    ours = [d for d in devices if (d["vid"], d["pid"]) == (VID, PID)]
    if len(ours) != 1:
        return f"{len(ours)} adapters in the registry"
    d = ours[0]
    base = d.get("id")

    def rel(rid):
        # The log masks digit runs (phone-number rule), so a full registry ID would print as stars: the device ID's
        # last 6 digits plus each interface's offset from it are enough to see an object rebuilt between reads.
        if not isinstance(rid, int) or not isinstance(base, int):
            return "?"
        return f"+{rid - base}" if rid >= base else f"-{base - rid}"

    dev_id = f"...{base % 1000000:06d}" if isinstance(base, int) else "?"
    parts = [f"config={d.get('configuration')} device id={dev_id} owner={d.get('device_owner') or 'nobody'}"]
    for iface in d.get("interfaces") or []:
        parts.append(f"interface {iface.get('number')} id={rel(iface.get('id'))} owner={iface.get('owner') or 'nobody'} "
                     f"children=[{', '.join(iface.get('creators') or [])}]")
    parts.append(f"device children=[{', '.join(d.get('device_creators') or [])}]")
    return "; ".join(parts)


def snapshot_now():
    """adapter_snapshot of a fresh ioreg read, or why it could not be read. For the log only: never raises."""
    try:
        return adapter_snapshot(parse_ioreg_usb(run_ioreg()))
    except Exception as error:  # a log line must not stop or change the open
        return f"unreadable ({type(error).__name__})"


def require_owned_after_open(pid, claimed, wait_s=2.0, step_s=0.1, read=None, sleep=None, clock=None, note=None):
    """Read ioreg and apply check_owner_after_open, re-reading for up to wait_s: on macOS 27.2.1 the interfaces'
    UsbExclusiveOwner was still empty 75 ms after claimInterface returned (2026-12-02), so one read can be too early.
    note(text), when given, receives adapter_snapshot of the first read and of every read that differs from the one
    before, so a failure leaves the registry state behind in the checkpoint log.
    Returns (dongle, seconds waited). The last failure is raised when the time runs out."""
    import time
    read = read or (lambda: parse_ioreg_usb(run_ioreg()))
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    start = clock()
    last = None
    while True:
        devices = read()
        if note is not None:
            try:
                snap = adapter_snapshot(devices)
            except Exception as error:  # logging must never replace the ownership verdict below
                snap = f"unreadable ({type(error).__name__})"
            if snap != last:
                note(f"usb registry after {clock() - start:.2f} s: {snap}")
                last = snap
        try:
            return check_owner_after_open(devices, pid, claimed), clock() - start
        except ProbeError:
            if clock() - start >= wait_s:
                raise
        sleep(step_s)


def ffmpeg_round_trip(ffmpeg="ffmpeg"):
    pcm = msbc.tone_pcm(440, 1.0, msbc.RATE)
    frames = msbc.encode_frames(pcm, ffmpeg)
    out = msbc.decode_frames(frames, ffmpeg)
    level = msbc.rms(out)
    if level < 1000:
        raise ProbeError(f"ffmpeg mSBC round trip came back too quiet (rms {level:.0f})")
    return len(frames), level


def nvram_value():
    done = subprocess.run(["nvram", NVRAM_VAR], capture_output=True, text=True, timeout=10)
    if done.returncode != 0:
        return None
    return done.stdout.strip()


def run_preflight(state, args):
    """Run every check, print one line each, write the PASS marker only if all pass."""
    results = []

    def check(name, fn):
        try:
            detail = fn()
            say(f"PASS  {name}" + (f": {detail}" if detail else ""))
            results.append(True)
            return detail
        except Exception as error:  # a failed check must not stop the other checks
            say(f"FAIL  {name}: {error}")
            results.append(False)
            return None

    cfg = load_config(state)
    info = {}

    def not_root():
        if os.geteuid() == 0:
            raise ProbeError("running as root; refusing")
        return f"uid {os.geteuid()}"

    def macos():
        return subprocess.run(["sw_vers"], capture_output=True, text=True, timeout=10).stdout.replace("\n", "; ").strip()

    def vendor():
        return f"{boot.verify_vendor()} files match the manifest"

    def libusb():
        found = usbguard.force_libusb()
        names = usbguard.mapped_images()
        usbguard.check_libusb_images(names, found["path"])
        info["libusb"] = found["version"]
        return f"libusb {found['version']} from the bundled package; no system libusb mapped"

    def usb():
        dongle, others = check_usb_devices(parse_ioreg_usb(run_ioreg()), cfg.get("allow_interface_children", False))
        path = location_to_usb_path(dongle["location"])
        info["moniker"] = f"usb:{path}"
        listing = ", ".join(f"{d['vid']:04x}:{d['pid']:04x} {d['name']}" for d in others) or "none"
        say(f"      other USB devices attached: {listing}")
        state_note = (
            "already in configuration 1"
            if dongle.get("configuration") == 1
            else "unconfigured: the next stage will set USB configuration 1"
        )
        return f"one adapter found, moniker {info['moniker']} (derived, unverified); {state_note}"

    def firmware():
        ok, lines = check_firmware(cfg)
        for line in lines:
            say(f"      {line}")
        if not ok:
            raise ProbeError("firmware files or expected hashes are not in order")
        return f"directory {cfg['firmware_dir']}"

    def ffmpeg():
        frames, level = ffmpeg_round_trip()
        return f"mSBC round trip ok ({frames} frames, rms {level:.0f})"

    def nvram():
        value = nvram_value()
        return f"{NVRAM_VAR} is {'set to ' + value if value else 'not set'} (read only; never written here)"

    check("not running as root", not_root)
    check("macOS version", macos)
    check("vendored Bumble matches manifest", vendor)
    check("bundled libusb forced and verified", libusb)
    check("adapter present, nothing else claiming it", usb)
    check("firmware files and hashes", firmware)
    check("ffmpeg mSBC round trip", ffmpeg)
    check("nvram switch behavior (informational)", nvram)

    ok = all(results)
    say("PREFLIGHT " + ("PASS" if ok else "FAIL"))
    if ok:
        write_marker(state, "preflight", {"moniker": info.get("moniker"), "libusb": info.get("libusb"),
                                          "macos_build": macos_build()})
    return 0 if ok else 1
