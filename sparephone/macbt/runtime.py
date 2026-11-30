"""Where the probe lives, how it is imported, log masking, arming, state gates and the replug latch.

Nothing here opens a USB or Bluetooth device. Imports of the probe and of Bumble are lazy, so this module
imports on Linux and under any Python.
"""
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import sparephone
from sparephone import envcompat

PROBE_DIR = Path(sparephone.__file__).resolve().parents[1] / "mac" / "bumble-probe"
ARM_ENV = "SPAREPHONE_BUMBLE_ARM"          # the earlier spelling is honored too where legacy support exists (envcompat)
ARM_PHRASE = "i-understand-this-can-crash-the-mac"

# Set True only by tests/mac/run.py. It makes the backend accept a `_test_rig` and makes arm() refuse.
TEST_ONLY = False
# Set by block_usb_for_tests() below, the only way the test runners block USB.
USB_BLOCKED = False

CHECKPOINT_FILE = "service-checkpoints.log"
LATCH_FILE = "service-adapter.json"
GATES_FILE = "hardware-gates.json"

LATCH_STATES = ("opening", "open", "closed_clean", "stopped")


class RuntimeSetupError(Exception):
    """A precondition of the Mac backend does not hold. The message is fixed text, safe to log."""


# ----- finding and importing the probe -----


def require_probe_interpreter(prefix=None, expected=None):
    """sys.prefix must be the probe's own venv, the only environment that has Bumble's dependencies."""
    prefix = Path(prefix if prefix is not None else sys.prefix).resolve()
    expected = Path(expected if expected is not None else PROBE_DIR / ".venv").resolve()
    if prefix != expected:
        raise RuntimeSetupError("the service must run with the probe's own interpreter (mac/bumble-probe/.venv)")
    return prefix


def add_probe_path(path=None):
    """APPEND the probe directory (after the repository root). Only `probe.*` is imported from it:
    mac/bumble-probe/tests/__init__.py would shadow a `tests` package if the probe came first."""
    path = str(Path(path if path is not None else PROBE_DIR).resolve())
    if path not in sys.path:
        sys.path.append(path)
    return path


def probe_util():
    add_probe_path()
    from probe import util
    return util


def ensure_vendor():
    """Manifest check with no bytecode, then vendor/ first on sys.path (the probe's own function)."""
    add_probe_path()
    from probe import boot
    return boot.ensure_vendor()


def mask(text):
    return probe_util().mask(text)


# ----- masking -----


def setup_masking():
    """Before any Bumble import: DEBUG off process-wide (it carries audio and caller ID) and a
    MaskingFormatter on EVERY handler of the root logger. daemon.basicConfig runs first, so its handler
    is covered. With no root handler at all one masked stderr handler is installed. Idempotent."""
    util = probe_util()
    logging.disable(logging.DEBUG)
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler(sys.stderr))
    for handler in root.handlers:
        fmt = handler.formatter
        pattern = getattr(fmt, "_fmt", None) or "%(levelname)s %(message)s"
        handler.setFormatter(util.MaskingFormatter(pattern))
    return len(root.handlers)


SESSION_LOG_FILE = "service.log"
SESSION_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def add_session_log(state_dir):
    """A masked, timestamped copy of the service log in the state folder (mode 0600, appended), so a
    supervised session can be judged afterward: the terminal log has no timestamps and is lost when the
    window closes. Same masking as every other handler; DEBUG stays off. Idempotent. Returns the path."""
    util = probe_util()
    path = Path(state_dir) / SESSION_LOG_FILE
    root = logging.getLogger()
    for handler in root.handlers:
        if getattr(handler, "sparephone_session_log", None) == str(path):
            return path
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    handler = logging.StreamHandler(os.fdopen(fd, "a"))
    handler.sparephone_session_log = str(path)
    handler.setFormatter(util.MaskingFormatter(SESSION_LOG_FORMAT))
    root.addHandler(handler)
    return path


def masking_ok():
    """True only while DEBUG is disabled and every root handler (at least one) masks."""
    if logging.root.manager.disable < logging.DEBUG:
        return False
    handlers = logging.getLogger().handlers
    if not handlers:
        return False
    util = probe_util()
    return all(isinstance(h.formatter, util.MaskingFormatter) for h in handlers)


def no_snooper(environ=None):
    environ = os.environ if environ is None else environ
    return not environ.get("BUMBLE_SNOOPER")


# ----- arming -----


def block_usb_for_tests():
    """The test runners' way to forbid any USB open. Records the fact so arm() can refuse."""
    global USB_BLOCKED
    add_probe_path()
    from probe import usbguard
    usbguard.block_usb_for_tests()
    USB_BLOCKED = True


def _guards_already_installed():
    """usb1's open is wrapped before anyone armed: a test runner (or another stage) got here first."""
    usb1 = sys.modules.get("usb1")
    if usb1 is None:
        return False
    return bool(getattr(getattr(usb1.USBContext, "open", None), "_probe_wrapped", False))


def arm(arm_usb, environ=None):
    """(armed, reason). Armed only when ALL hold: arm_usb is True, the environment variable equals the
    phrase, and no test block or earlier guard installation is present. Otherwise nothing opens."""
    environ = os.environ if environ is None else environ
    if arm_usb is not True:
        return False, "not armed: the backend was not asked to open USB"
    if envcompat.get("BUMBLE_ARM", environ) != ARM_PHRASE:
        return False, "not armed: the arming variable is not set"
    if TEST_ONLY or USB_BLOCKED or _guards_already_installed():
        return False, "not armed: USB is blocked for tests in this process"
    return True, ""


def assert_not_armed_in_environment(environ=None):
    """The test runners call this at start: a stray arming variable must never reach a test."""
    environ = os.environ if environ is None else environ
    if envcompat.is_set("BUMBLE_ARM", environ):        # either spelling refuses
        raise RuntimeSetupError(f"{ARM_ENV} (or its old spelling) is set in the environment; refusing to run tests")


# ----- state gates (spec 2.4) -----


class StateInfo:
    def __init__(self, state, cfg, moniker, keys_path):
        self.state, self.cfg, self.moniker, self.keys_path = state, cfg, moniker, keys_path


def count_bonds(keys_path):
    """Entries holding a link key in the key store file. Raises RuntimeSetupError when it cannot be read."""
    try:
        data = json.loads(Path(keys_path).read_text())
    except (OSError, ValueError):
        raise RuntimeSetupError("the key store is missing or not valid JSON")
    if not isinstance(data, dict):
        raise RuntimeSetupError("the key store is not in the expected format")
    count = 0
    for namespace in data.values():
        if not isinstance(namespace, dict):
            continue
        for keys in namespace.values():
            if isinstance(keys, dict) and keys.get("link_key") is not None:
                count += 1
    return count


def check_state_gates(state_dir):
    """The four things the probe must have left: every earlier PASS marker (and the same macOS build),
    config with matching firmware hashes, a moniker, and exactly one bond in a 0600 keys.json.
    Raises RuntimeSetupError with fixed text."""
    add_probe_path()
    from probe import preflight, stages, util
    state = Path(state_dir)
    try:
        util.require_previous(state, "call")
    except util.ProbeError:
        raise RuntimeSetupError("the probe's earlier stages have not all passed on this macOS build; rerun the probe")
    try:
        cfg = util.load_config(state)
    except util.ProbeError:
        raise RuntimeSetupError("config.json is not valid")
    ok, _lines = preflight.check_firmware(cfg)
    if not ok:
        raise RuntimeSetupError("the firmware files or their expected hashes are not in order; run the probe preflight")
    try:
        moniker = stages.moniker_for(state, "call", None)
    except util.ProbeError:
        raise RuntimeSetupError("no usable USB moniker; run the probe preflight")
    keys = state / "keys.json"
    if not keys.is_file():
        raise RuntimeSetupError("there is no key store; pair with the probe's pair stage first")
    if util.file_mode(keys) != 0o600:
        raise RuntimeSetupError("keys.json is not mode 0600")
    if count_bonds(keys) != 1:
        raise RuntimeSetupError("the key store must hold exactly one bonded phone")
    return StateInfo(state, cfg, moniker, keys)


def static_preflight(state_dir, environ=None, geteuid=os.geteuid, prefix=None, expected_prefix=None):
    """The PREFLIGHT checks that need no USB library: not root, no snooper, the interpreter, the vendor
    tree, the markers, the firmware hashes, masking installed. Returns StateInfo. The libusb force and
    the guard installation (stages.prepare_environment) are done by the real steps on top of this."""
    if geteuid() == 0:
        raise RuntimeSetupError("refusing to run as root")
    if not no_snooper(environ):
        raise RuntimeSetupError("BUMBLE_SNOOPER is set; refusing (it would write call audio and keys to disk)")
    require_probe_interpreter(prefix, expected_prefix)
    try:
        ensure_vendor()
    except Exception as error:
        if type(error).__name__ == "ProbeError":
            raise RuntimeSetupError("the vendored Bumble tree does not match its manifest")
        raise
    info = check_state_gates(state_dir)
    if not masking_ok():
        raise RuntimeSetupError("log masking is not installed")
    return info


# ----- the replug latch (spec 8.3) -----


class Latch:
    """service-adapter.json, mode 0600, fsynced (F_FULLFSYNC where available).

    States in write order: opening, open, closed_clean, stopped(+reason). A process that dies mid-call
    leaves opening or open, which the next start reads as "the adapter must be replugged first"."""

    def __init__(self, path, wall=time.time):
        self.path = Path(path)
        self.wall = wall
        self._lock = threading.Lock()

    def read(self):
        """None when absent; (state, reason). An unreadable or unknown file is treated as stopped."""
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return None
        except OSError:
            return ("stopped", "the latch file could not be read")
        try:
            data = json.loads(raw)
            state, reason = data["state"], data.get("reason") or ""
            if state not in LATCH_STATES or not isinstance(reason, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return ("stopped", "the latch file is corrupt")
        return (state, reason)

    def write(self, state, reason=None):
        if state not in LATCH_STATES:
            raise ValueError("unknown latch state")
        body = {"state": state, "time": self.wall()}
        if reason:
            body["reason"] = mask(str(reason))[:200]
        with self._lock:
            tmp = Path(str(self.path) + ".tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, json.dumps(body, sort_keys=True).encode())
                _full_sync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
            self._sync_dir()

    def stop(self, reason):
        self.write("stopped", reason)

    def _sync_dir(self):
        try:
            fd = os.open(str(self.path.parent), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)


def _full_sync(fd):
    try:
        import fcntl
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except (OSError, AttributeError, ImportError):
        os.fsync(fd)


def firmware_line_required(previous):
    """The truth table of 8.3. `previous` is Latch.read(). Absent or closed_clean: the "loaded FW image"
    log line is optional. opening, open or stopped: required."""
    return previous is not None and previous[0] != "closed_clean"


def firmware_gate(previous, fw_line_seen):
    """None when the gate passes, else fixed FATAL text."""
    if not firmware_line_required(previous) or fw_line_seen:
        return None
    state, reason = previous
    why = reason or f"the previous run ended in state {state}"
    return f"the adapter has not been replugged since the service stopped ({why})"
