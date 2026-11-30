"""Adapter firmware: download, check, keep.

The adapter (Realtek RTL8761BU) needs two small files from the linux-firmware project. Each one is downloaded to
a temporary name inside the private state folder and checked against the SHA-256 pinned below. A file that does
not match is deleted and the setup stops. A file is moved to its real name only after its checksum matched, so
the service never sees an unchecked one.

The pins are the files of linux-firmware tag 20250211. They were computed from a download of that tag, not read
from the project's own checksums list; the owner compares them with known-good files before a release
"""
import hashlib
import json
import os
import re
from pathlib import Path

TAG = "20250211"
BASE = f"https://gitlab.com/kernel-firmware/linux-firmware/-/raw/{TAG}/rtl_bt/"
PINS = {
    "rtl8761bu_fw.bin": "1d7a9597349ad89344fa16c1913d3e39e9a12e966e417ca16871bc79bbe59edb",
    "rtl8761bu_config.bin": "6c28a3f07c6a30ed208c4b64862a23f02b7d93543ea980edd24df16bab45095f",
}
_HEX = re.compile(r"[0-9a-f]{64}")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_private_json(path, data):
    tmp = str(path) + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def fetch(system, state, on_file):
    """Download and check both files. `on_file(name, outcome)` reports 'downloading', 'ok', 'mismatch',
    'failed' as it goes. Returns (ok, name_that_failed). Writes config.json (the probe's own expected hashes)
    only after both files matched; an expected hash the person already put there that differs from the pin
    stops the run and is left alone."""
    state = Path(state)
    fw_dir = state / "firmware"
    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    fw_dir.mkdir(exist_ok=True)
    os.chmod(fw_dir, 0o700)
    cfg_path = state / "config.json"
    creating = not cfg_path.exists()
    try:
        cfg = json.loads(cfg_path.read_text())
    except FileNotFoundError:
        cfg = {}
    except ValueError:
        on_file("config.json", "invalid")
        return False, "config.json"
    expected = cfg.get("expected_sha256") or {}
    for name, pin in PINS.items():
        mine = expected.get(name)
        if isinstance(mine, str) and _HEX.fullmatch(mine) and mine != pin:
            on_file(name, "config_differs")
            return False, name
    for name, pin in PINS.items():
        part, final = fw_dir / (name + ".part"), fw_dir / name
        on_file(name, "downloading")
        try:
            part.unlink()
        except FileNotFoundError:
            pass
        try:
            system.download(BASE + name, str(part))
        except OSError:
            on_file(name, "failed")
            return False, name
        if sha256(part) != pin:
            part.unlink()                              # never kept, never used
            on_file(name, "mismatch")
            return False, name
        os.replace(part, final)
        on_file(name, "ok")
    if creating and not (state / "keys.json").exists():       # a config this run creates: new setups get the new name
        cfg["device_name"] = "sparephone Mac"
    cfg["expected_sha256"] = {**expected, **PINS}
    write_private_json(cfg_path, cfg)
    return True, None
