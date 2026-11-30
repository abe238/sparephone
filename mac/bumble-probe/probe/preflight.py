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
    """Return a list of dicts: vid, pid, name, location, child_classes (driver objects under interfaces)."""
    if not plist_bytes.strip():
        return []  # ioreg prints nothing when no entry matches
    # Device strings can hold raw control bytes (this adapter's product name has a 0x03), which XML forbids.
    roots = plistlib.loads(re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", plist_bytes))
    found = []

    def walk(entry):
        if "idVendor" in entry and "idProduct" in entry:
            children = []
            for iface in entry.get("IORegistryEntryChildren", []):
                if iface.get("IOObjectClass") == "IOUSBHostInterface":
                    children += [c.get("IOObjectClass", "?") for c in iface.get("IORegistryEntryChildren", [])]
                else:  # a device-level user client: another program has the device open (its name is the program)
                    children.append(f"{iface.get('IOObjectClass', '?')} ({iface.get('IORegistryEntryName', '?')})")
            found.append(
                {
                    "vid": entry["idVendor"],
                    "pid": entry["idProduct"],
                    "name": entry.get("USB Product Name") or entry.get("kUSBProductString") or "?",
                    "location": entry.get("locationID"),
                    "configuration": entry.get("kUSBCurrentConfiguration"),
                    "child_classes": children,
                }
            )
        for child in entry.get("IORegistryEntryChildren", []):
            walk(child)

    for root in roots if isinstance(roots, list) else [roots]:
        walk(root)
    return found


def run_ioreg():
    done = subprocess.run(["ioreg", "-a", "-r", "-c", "IOUSBHostDevice"], capture_output=True, timeout=30)
    if done.returncode != 0:
        raise ProbeError("ioreg failed")
    return done.stdout


def check_usb_devices(devices, allow_children=False):
    """Exactly one 2357:0604. Returns (dongle, others)."""
    ours = [d for d in devices if (d["vid"], d["pid"]) == (VID, PID)]
    others = [d for d in devices if (d["vid"], d["pid"]) != (VID, PID)]
    if len(ours) != 1:
        raise ProbeError(f"expected exactly one 2357:0604 adapter, found {len(ours)}")
    if ours[0]["child_classes"] and not allow_children:
        raise ProbeError(
            "something else is attached to the adapter "
            f"({', '.join(ours[0]['child_classes'])}); claiming would fight it. "
            "If a program is named, quit it and rerun. "
            'Investigate, or set "allow_interface_children": true in config.json to override.'
        )
    config = ours[0].get("configuration")
    if config not in (None, 0, 1):  # None or 0: unconfigured, the first USB stage sets configuration 1
        raise ProbeError(
            f"the adapter reports USB configuration {config}; this program only ever sets configuration 1 "
            "on an unconfigured adapter. Unplug and replug the adapter and rerun preflight."
        )
    return ours[0], others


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
