"""A pretend machine and a fake System for the setup wizard tests.

Nothing here touches hardware, the network, a real service or the real home folder: files go to a temp folder the
test owns. The numbers are fictional (555-01xx). The device addresses in the pretend bluetoothctl output are not
real addresses.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import earlier_names as E  # noqa: E402
from sparephone import policy  # noqa: E402
from sparephone.wizard import checks, firmware  # noqa: E402
from sparephone.wizard.system import CallResult, Host, Result, System  # noqa: E402

NUMBER = "+12025550143"
FW_BYTES = {"rtl8761bu_fw.bin": b"fake firmware one", "rtl8761bu_config.bin": b"fake two"}
PROBE = checks.PROBE


class World:
    """What the pretend machine has. Fixes and probe stages change it, as on a real machine."""

    if not E.PRESENT:
        # No earlier unit family exists in this copy: "the service unit" is simply sparephone.service.
        service_unit = property(lambda self: self.new_unit, lambda self, v: setattr(self, "new_unit", v))
        service_enabled = property(lambda self: self.new_unit_enabled, lambda self, v: setattr(self, "new_unit_enabled", v))

    def __init__(self, root, home, mac=True):
        self.root, self.home, self.mac = Path(root), Path(home), mac
        self.venv = self.vendor = False
        self.ffmpeg = True
        self.adapter = True
        self.python313 = True
        self.brew = True
        self.stages = set()
        self.missing = set()
        self.port_ok = True
        self.installed = {"core": True, "bindings": True, "obex": True, "tools": True}   # linux packages
        self.power = True
        self.place = True
        self.new_unit = False                # sparephone.service installed (service_unit is the earlier family's service)
        self.new_unit_enabled = True
        self.service_unit = True
        self.service_enabled = True          # the unit is also enabled (starts again at the next login)
        self.audio_watch = True              # the audio watch timer is installed
        self.pw_telephony = True             # PipeWire owns org.pipewire.Telephony on the user bus
        self.telephony = True                # status.link.telephony
        self.card = True                     # status.link.card
        self.call_up = False                 # status shows a call
        self.other_calls = []                # status.other_calls
        self.unit_text = f"ExecStart=%h/{E.DIR}/bin/{E.DAEMON_EXE}\n"     # what systemctl --user cat prints
        self.install_watch_rc = 0            # what bin/install-audio-watch exits with
        self.install_watch_out = ""
        self.preflight_fails = 0             # the routing preflight fails this many times, then passes
        self.paired = False
        self.discovered = False              # a sparephone device that was seen but never paired
        self.probe_unloadable = False        # the venv exists but its libraries never installed
        self.firmware_stuck = False          # the files are fine; the adapter check still refuses them
        self.stale = False                   # all four markers exist, but macOS changed since preflight
        self.pairings = 0
        self.named_right = True
        self.service_up = True
        self.state_dir = home / "bstate"

    # ----- the Mac check, in the real command's words -----

    def mac_check(self):
        rows = []

        def row(ok, passed, failed, msg):
            rows.append(f"PASS  {passed}" if ok else f"FAIL  {failed}: {msg}")

        row(True, "not running as root", "not root", "")
        row(True, "the arming variable is not set in this shell", "arming variable", "")
        row(True, "BUMBLE_SNOOPER is not set", "snooper", "")
        row(True, "running with the probe's own Python (mac/bumble-probe/.venv)", "interpreter", "")
        if self.probe_unloadable:
            rows.append("FAIL  probe code: could not be loaded (ModuleNotFoundError)")
        row(self.vendor, "the vendored Bumble matches its manifest", "vendored Bumble", "does not match")
        row(True, "the state folder is in an allowed place", "state folder", "")
        row(self.adapter, "the USB adapter is plugged in (looked up read-only, nothing opened)", "adapter",
            "the USB adapter is not plugged in; plug it in")
        row(len(self.stages) == 4 and not self.stale, "every earlier probe stage passed on this macOS build", "probe stages",
            "the probe's earlier stages have not all passed on this macOS build; rerun the probe")
        fw = self.firmware_ok() and not self.firmware_stuck
        row(fw, "the firmware files match their expected hashes", "firmware",
            "the firmware files or their expected hashes are not in order")
        row(self.port_ok, "the USB adapter name from the probe preflight is usable", "USB moniker",
            "the adapter is in a different USB port than the one used at setup; move it to the other port")
        row("pair" in self.stages, "exactly one phone is paired and the key file is private (0600)", "pairing",
            "there is no key store; pair with the probe's pair stage first")
        cfg_ok = (self.home / "config" / "config.toml").is_file()
        row(cfg_ok, "service config: owner allowlisted, inbound answering for the allowlist only, auto-answer off",
            "service config", "config file missing")
        if cfg_ok:
            rows.append("PASS  the service's own preflight passes")
        return "\n".join(rows) + "\n\nRESULT: x\n"

    def firmware_ok(self):
        try:
            cfg = json.loads((self.state_dir / "config.json").read_text())
        except (OSError, ValueError):
            return False
        for name, pin in firmware.PINS.items():
            f = self.state_dir / "firmware" / name
            if not f.is_file() or firmware.sha256(f) != pin or cfg.get("expected_sha256", {}).get(name) != pin:
                return False
        return True


class FakeSystem(System):
    """Scripted keys, numbers and outcomes; every action is written to `log`."""

    def __init__(self, world, tmp, *, quit_at=None, max_keys=400, number=NUMBER):
        self.world, self.tmp = world, Path(tmp)
        self.root = world.root
        self.tty = True
        self.screens, self.log = [], []
        self.keys_used, self.quit_at, self.max_keys = 0, quit_at, max_keys
        self.key_script = []                 # consumed first; then the auto policy
        self.hooks = {}                      # key index -> callable, run just before that key is answered
        self.secrets = []                    # consumed first; then the number twice
        self.number = number
        self.downloads = dict(FW_BYTES)
        self.pair_outcomes = ["paired"]
        self.pair_code = "123456"
        self.pair_code_ok = True
        self.call_results = []               # CallResult per attempt; empty means a good call
        self.waits = []
        self.call_count = 0
        self.stage_fail = {}                 # stage -> how many times it fails before it passes
        self.service_polls_before_up = 0
        self.host_value = Host("mac", "arm64") if world.mac else Host("linux", "x86_64", pacman=True)
        self.number_asked = 0
        self.clock = 0.0                     # virtual time: sleep() only moves this
        self.device_name = "Test iPhone"
        self.device_asked = []

    # ----- the machine -----

    def host(self): return self.host_value

    def have(self, program):
        w = self.world
        if program in w.missing:
            return False
        table = {"python3.13": w.python313, "brew": w.brew, "ffmpeg": w.ffmpeg, "git": True,
                 "bluetoothctl": w.installed["core"], "pw-dump": w.installed["core"], "wpctl": w.installed["core"],
                 "busctl": w.installed["tools"], "pactl": w.installed["tools"], "pw-link": w.installed["tools"],
                 "flite": False}
        return table.get(program, False)

    def tempdir(self):
        d = self.tmp / f"fixtmp{len(self.log)}"
        d.mkdir(exist_ok=True)
        return str(d)

    def run(self, argv, cwd=None, timeout=120):
        self.log.append(("run", tuple(argv)))
        w, a = self.world, list(argv)
        if a[-2:] == ["bin/mac-phone", "check"] or (a[-1] == "check" and a[0].endswith("bin/mac-phone")):
            return Result(0 if w.mac_check().count("FAIL") == 0 else 1, w.mac_check())
        if a[0] == "python3.13" and "venv" in a:
            py = w.root / PROBE / ".venv" / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("")
            w.venv = True
        elif a[0] == "python3.13" and "vendor_bumble.py" in a:
            (w.root / PROBE / "vendor" / "bumble").mkdir(parents=True, exist_ok=True)
            w.vendor = True
        elif a[0].endswith("bin/pip"):
            w.probe_unloadable = False
        elif a[:3] == ["brew", "install", "ffmpeg"]:
            w.ffmpeg = True
        elif a[:3] == ["brew", "install", "python@3.13"]:
            w.python313 = True
        elif a[:2] == ["bluetoothctl", "show"]:
            return Result(0, "Controller\n\tPowered: yes\n" if w.power else "Controller\n\tPowered: no\n")
        elif a[:2] == ["bluetoothctl", "list"]:
            return Result(0, "Controller placeholder\n")
        elif a[:3] == ["bluetoothctl", "power", "on"]:
            w.power = True
        elif a[:2] == ["bluetoothctl", "devices"]:
            self.seen_device_filters = getattr(self, "seen_device_filters", []) + [tuple(a[2:])]
            listing = (f"Device <addr> {policy.phone_name()}\n" if w.paired and w.named_right else
                       "Device <addr> Some Phone\n" if w.paired else "")
            if "Paired" not in a and w.discovered and not w.paired:      # the unfiltered list also shows what was only seen
                listing += f"Device <addr> {policy.phone_name()}\n"
            return Result(0, listing)
        elif a[:2] == ["python3", "-c"]:
            return Result(0 if w.installed["bindings"] else 1)
        elif a[:4] == ["systemctl", "--user", "cat", "obex.service"]:
            return Result(0 if w.installed["obex"] else 1)
        elif a[:4] == ["systemctl", "--user", "cat", "sparephone.service"]:
            return Result(0, "ExecStart=/x/bin/sparephoned\n") if w.new_unit else Result(1)
        elif a[:4] == ["systemctl", "--user", "cat", "sparephone-audio-watch.timer"]:
            return Result(0 if (not E.PRESENT and w.audio_watch) else 1)
        elif a[:4] == ["systemctl", "--user", "is-enabled", "sparephone.service"]:
            return Result(0 if w.new_unit and w.new_unit_enabled else 1)
        elif a[0].endswith("install-service"):
            w.new_unit = w.new_unit_enabled = True
        elif a[:4] == ["systemctl", "--user", "cat", E.SERVICE]:
            return Result(0, w.unit_text) if w.service_unit else Result(1)
        elif a[:4] == ["systemctl", "--user", "cat", E.WATCH_TIMER]:
            return Result(0 if w.audio_watch else 1)
        elif a[:4] == ["systemctl", "--user", "is-enabled", E.SERVICE]:
            return Result(0 if w.service_unit and w.service_enabled else 1)
        elif a[:3] == ["systemctl", "--user", "enable"]:
            w.service_unit = w.service_enabled = True
        elif a[0].endswith("install-audio-watch") and a[1:] == ["--where"]:
            return Result(0, str(w.home / E.LIVE) + "\n")
        elif a[0].endswith("install-audio-watch"):
            if w.install_watch_rc == 0:
                w.audio_watch = True
            return Result(w.install_watch_rc, w.install_watch_out)
        elif a[:3] == ["busctl", "--user", "--json=short"]:
            return Result(0, json.dumps({"type": "b", "data": [w.pw_telephony]}))
        elif a[:3] == ["systemctl", "--user", "start"]:
            w.service_up = True
        elif a[:2] == ["ln", "-s"]:
            os.symlink(a[2], a[3])
        elif a[0].endswith("install-routing"):
            for rel in checks.ROUTING_FILES:
                p = w.home / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("")
        elif a[:3] == ["python3", "-m", "sparephone.links"]:
            if w.preflight_fails > 0:
                w.preflight_fails -= 1
                return Result(1, "not ready: the phone's audio card is not back\n")
            return Result(0 if checks.routing_installed(w.home) else 1, "not ready: routing rule missing\n")
        return Result(0, "")

    def run_tty(self, argv, cwd=None):
        self.log.append(("tty", tuple(argv)))
        w, a = self.world, list(argv)
        if a[0] == "sudo":
            w.installed = {k: True for k in w.installed}
            return 0
        if a[0].endswith("run.sh"):
            stage = a[1]
            if self.stage_fail.get(stage, 0) > 0:
                self.stage_fail[stage] -= 1
                return 1
            order = ["preflight", "stage-a", "stage-b", "pair"]
            w.stages.difference_update(order[order.index(stage):])      # as the probe does: a rerun clears every later marker
            w.stages.add(stage)
            if stage == "preflight":
                w.stale = False
            return 0
        return 0

    def download(self, url, dest):
        self.log.append(("download", url))
        name = url.rsplit("/", 1)[-1]
        if name not in self.downloads:
            raise OSError("not found")
        Path(dest).write_bytes(self.downloads[name])

    # ----- the person -----

    def show(self, lines):
        self.screens.append(list(lines))

    def key(self):
        self.keys_used += 1
        n = self.keys_used
        if n in self.hooks:
            self.hooks[n]()
        if self.quit_at == n or n > self.max_keys:
            return "q"
        if self.key_script:
            return self.key_script.pop(0)
        hints = re.sub(r"\x1b\[[0-9;]*m", "", self.screens[-1][-1]) if self.screens else ""
        offered = [seg.strip().split(" ")[0] for seg in hints.split("    ")]
        for want, answer in (("Enter", "enter"), ("y", "y"), ("r", "r")):
            if want in offered:
                return answer
        return "q"

    def secret(self, prompt):
        if self.secrets:
            return self.secrets.pop(0)
        self.number_asked += 1
        return self.number

    def line(self, prompt):
        return "I understand"

    # ----- the phone -----

    def stage_passed(self, stage):
        return stage in self.world.stages

    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.log.append(("sleep", seconds))
        self.clock += seconds

    def pair_linux(self, on_code, on_device):
        self.log.append(("pair",))
        outcome = self.pair_outcomes.pop(0) if self.pair_outcomes else "timeout"
        if outcome == "paired" and not on_code(self.pair_code):
            return "declined"
        if outcome == "paired":
            self.device_asked.append(self.device_name)
            if not on_device(self.device_name):
                return "other_device"
        if outcome == "paired":
            self.world.paired = True
            self.world.pairings += 1
        return outcome

    def service_state(self):
        self.log.append(("service_state",))
        w = self.world
        if self.service_polls_before_up:
            self.service_polls_before_up -= 1
            if not self.service_polls_before_up:
                w.service_up = True
        if not w.service_up:
            return None
        return {"status": "ok", "link": {"state": "READY", "attended_only": True, "telephony": w.telephony, "card": w.card},
                "call": {"call_id": "c1", "state": "active"} if w.call_up else None, "other_calls": list(w.other_calls),
                "audio_watch": {"installed": w.audio_watch, "problem": None},
                "calls_left_this_hour": 4,
                "sms_left_this_hour": 10, "config_loaded": True, "inbound_answer": "allowlist", "routing": {"ok": True}}

    def test_call(self, wait, progress):
        self.waits.append(wait)
        self.call_count += 1
        res = self.call_results.pop(0) if self.call_results else CallResult(
            {"dial": True, "ring": True, "answer": True, "tones": True, "hangup": True})
        steps = {k: v for k, v in res.stages.items()}
        shown = CallResult({k: None for k in steps}, res.failure, res.detail)
        for k, v in steps.items():
            if v is not None:
                shown.stages[k] = v
                progress(shown)
        return res
