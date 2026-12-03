"""Everything that stands between this program and a USB-related kernel crash.

- forces and verifies the bundled libusb 1.0.26 before anything else touches usb1
- wraps usb1 so that a fsynced checkpoint line precedes every risky call (never edits the vendored tree)
- makes resetDevice, detachKernelDriver and clearHalt raise; setConfiguration(1) writes only after a live read
  of 0, skips when already 1, and raises ForbiddenUsbCall on any other value or a failed read or write
- disables libusb auto-detach
- refuses to open any USB context until enable_usb() is called by a stage runner
- hard watchdog (thread, os._exit) and a SIGINT handler that closes once, under a timeout
"""
import ctypes
import os
import signal
import subprocess
import threading
from pathlib import Path

from probe.util import ProbeError

FORBIDDEN = ("resetDevice", "detachKernelDriver", "clearHalt")
EXPECTED_LIBUSB = (1, 0, 26)


class ForbiddenUsbCall(Exception):
    """Deliberately not a usb1.USBError, so that Bumble's own except clauses cannot swallow it."""


ADAPTER_ID = (0x2357, 0x0604)
_state = {"allowed": False, "checkpoint": None, "recorder": None, "expected_id": None}


def enable_usb(checkpoint, recorder=None, expected_id=None):
    """expected_id=(vid, pid): USBDevice.open then refuses every other device (descriptor read only)."""
    _state.update(allowed=True, checkpoint=checkpoint, recorder=recorder, expected_id=expected_id)


def check_device_id(device):
    """Refuse to open any USB device other than the adapter. getVendorID/getProductID read cached descriptors."""
    expected = _state["expected_id"]
    if expected is None:
        return
    found = (device.getVendorID(), device.getProductID())
    if found != tuple(expected):
        _cp("REFUSED to open a USB device that is not the adapter")
        raise ForbiddenUsbCall("refusing to open a USB device that is not the expected adapter")


def disable_usb():
    _state.update(allowed=False)


def _cp(text):
    if _state["checkpoint"] is not None:
        _state["checkpoint"](text)


# --- bundled libusb ------------------------------------------------------------


_forced = {}


def force_libusb():
    """Load the libusb_package dylib first. Opens no USB device. Returns an info dict. Idempotent."""
    if _forced:
        return dict(_forced)
    import libusb_package

    path = libusb_package.get_library_path()
    if path is None:
        raise ProbeError("libusb_package has no bundled library for this platform")
    path = Path(str(path)).resolve()
    import usb1

    dll = ctypes.CDLL(str(path), use_errno=True)
    if usb1.loadLibrary(dll) is not True:
        raise ProbeError("usb1 had already loaded a different libusb; refusing to continue")
    v = usb1.getVersion()
    version = (v.major, v.minor, v.micro)
    if version != EXPECTED_LIBUSB:
        raise ProbeError(f"libusb version {version} is not {EXPECTED_LIBUSB}")
    _forced.update(path=str(path), version=".".join(map(str, version)))
    return dict(_forced)


def parse_lsof_names(text):
    """Names of mapped files from `lsof -Fn` output."""
    return [line[1:] for line in text.splitlines() if line.startswith("n")]


def check_libusb_images(names, expected_path):
    """The only libusb image mapped must be the bundled one; no Homebrew copy anywhere."""
    libs = [n for n in names if "libusb" in os.path.basename(n).lower()]
    bad = [n for n in libs if "homebrew" in n.lower() or "/cellar/" in n.lower() or "/usr/local/" in n]
    if bad:
        raise ProbeError(f"a system libusb image is mapped: {bad[0]}")
    resolved = [os.path.realpath(n) for n in libs]
    if os.path.realpath(expected_path) not in resolved:
        raise ProbeError("the bundled libusb image is not among the mapped libraries")
    if any(r != os.path.realpath(expected_path) for r in resolved):
        raise ProbeError("an unexpected libusb image is mapped alongside the bundled one")
    return libs


def mapped_images(pid=None):
    """Read-only process inspection with lsof."""
    pid = pid or os.getpid()
    try:
        done = subprocess.run(["lsof", "-p", str(pid), "-Fn"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ProbeError(f"lsof failed: {error}")
    if done.returncode != 0 or not done.stdout:
        raise ProbeError("lsof could not inspect this process")
    return parse_lsof_names(done.stdout)


# --- usb1 wrappers ---------------------------------------------------------------


def _wrap(obj, name, before=None, after=None):
    original = getattr(obj, name)
    if getattr(original, "_probe_wrapped", False):
        return

    def wrapper(*args, **kwargs):
        if before is not None:
            before(*args, **kwargs)
        result = original(*args, **kwargs)
        return after(result, *args, **kwargs) if after is not None else result

    wrapper._probe_wrapped = True
    setattr(obj, name, wrapper)


def _forbid(name):
    def refuse(*_args, **_kwargs):
        _cp(f"REFUSED forbidden usb1 call {name}")
        raise ForbiddenUsbCall(f"{name} is never called by this program")

    refuse._probe_wrapped = True
    return refuse


def _instrument_handle(handle):
    """Wrap one USBDeviceHandle instance (close is bound per instance by python-libusb1)."""
    if getattr(handle, "_probe_instrumented", False):
        return handle

    def pre(label):
        def before(*a, **k):
            _cp(f"BEFORE {label} {a}")
            rec = _state["recorder"]
            if rec is not None:
                rec.events.append((label, a))

        return before

    def alt_after(result, interface, alt, *rest, **kw):
        rec = _state["recorder"]
        if rec is not None:
            rec.alt_settings.append((interface, alt))
        return result

    for name in ("claimInterface", "releaseInterface", "close"):
        _wrap(handle, name, before=pre(name))
    _wrap(handle, "setInterfaceAltSetting", before=pre("setInterfaceAltSetting"), after=alt_after)
    for name in FORBIDDEN:
        setattr(handle, name, _forbid(name))
    # macOS leaves this adapter unconfigured (no driver matches it), so there is no interface to claim
    # until configuration 1 is set. Exactly that one value is let through, and only onto a live read of 0.
    # Bumble treats a failed getConfiguration as 0 and only logs a failed setConfiguration, then claims the
    # interfaces anyway: every failure here raises ForbiddenUsbCall, which is not a USBError, so it stops the open.
    real_set_configuration = getattr(handle, "setConfiguration", None)
    real_get_configuration = getattr(handle, "getConfiguration", None)
    refuse_set_configuration = _forbid("setConfiguration with anything but the single value 1")

    def refuse(text):
        _cp(f"REFUSED {text}")
        raise ForbiddenUsbCall(text)

    def set_configuration(*args, **kwargs):
        if real_set_configuration is None or kwargs or args != (1,):
            refuse_set_configuration()
        if real_get_configuration is None:
            refuse("setConfiguration: no live configuration read is available")
        try:
            current = real_get_configuration()
        except Exception as error:  # usb1.USBError included
            refuse(f"setConfiguration: reading the current configuration failed ({type(error).__name__})")
        if current == 1:
            _cp("setConfiguration skipped: the adapter is already in configuration 1")
            return None
        if current != 0:
            refuse(f"setConfiguration: the adapter is in configuration {current}, not unconfigured")
        pre("setConfiguration")(1)
        try:
            result = real_set_configuration(1)
        except Exception as error:  # usb1.USBError included
            refuse(f"setConfiguration(1) failed ({type(error).__name__})")
        # The interfaces exist only from here on: their registry IDs now are the baseline that shows, against the
        # read after the open, whether macOS rebuilt them under the claim. Read-only; never raises.
        from probe import preflight
        _cp(f"usb registry after setConfiguration: {preflight.snapshot_now()}")
        return result

    set_configuration._probe_wrapped = True
    handle.setConfiguration = set_configuration
    handle._probe_instrumented = True
    return handle


def install_usb_guards():
    """Patch usb1 at class level. Safe to call more than once. Opens nothing."""
    import usb1

    real_has = usb1.hasCapability
    if not getattr(real_has, "_probe_wrapped", False):
        detach = getattr(usb1, "CAP_SUPPORTS_DETACH_KERNEL_DRIVER", None)

        def has_capability(cap):
            return False if cap == detach else real_has(cap)

        has_capability._probe_wrapped = True
        usb1.hasCapability = has_capability

    def require_allowed(*_a, **_k):
        if not _state["allowed"]:
            raise ForbiddenUsbCall("USB access is not enabled in this process")

    def ctx_open_before(*_a, **_k):
        require_allowed()
        _cp("BEFORE libusb_init (USBContext.open)")

    _wrap(usb1.USBContext, "open", before=ctx_open_before)
    _wrap(usb1.USBContext, "close", before=lambda *a, **k: _cp("BEFORE USBContext.close"))

    def dev_open_before(*a, **_k):
        require_allowed()
        if a:
            check_device_id(a[0])
        _cp("BEFORE libusb_open (USBDevice.open)")

    _wrap(usb1.USBDevice, "open", before=dev_open_before, after=lambda handle, *a, **k: _instrument_handle(handle))

    seen_types = set()

    def submit_before(transfer, *_a, **_k):
        kind = transfer.getType()
        if kind not in seen_types:
            seen_types.add(kind)
            _cp(f"BEFORE first transfer submit of type {kind}")

    _wrap(usb1.USBTransfer, "submit", before=submit_before)


def block_usb_for_tests():
    """Used by the test suite: any attempt to open a USB context or device raises."""
    disable_usb()
    install_usb_guards()


# --- watchdog and SIGINT -----------------------------------------------------------


class Watchdog:
    """Hard deadline. Runs on its own thread because Bumble's close can block the asyncio loop."""

    def __init__(self, seconds, checkpoint, exit_fn=os._exit):
        self.exit_fn = exit_fn
        self.checkpoint = checkpoint
        self.timer = threading.Timer(seconds, self._fire)
        self.timer.daemon = True
        self.seconds = seconds

    def _fire(self):
        self.checkpoint(f"WATCHDOG expired after {self.seconds}s; exiting without clean close")
        self.exit_fn(3)

    def start(self):
        self.timer.start()

    def cancel(self):
        self.timer.cancel()


def install_sigint(loop, stop_event, checkpoint, close_timeout=8.0, exit_fn=os._exit):
    """First Ctrl-C asks the stage to close (once); a timer then forces exit. Second Ctrl-C exits at once."""
    count = {"n": 0}

    def handler(_signum, _frame):
        count["n"] += 1
        if count["n"] == 1:
            checkpoint(f"SIGINT: closing once, hard exit in {close_timeout}s")
            timer = threading.Timer(close_timeout, lambda: (checkpoint("SIGINT close timed out"), exit_fn(130)))
            timer.daemon = True
            timer.start()
            loop.call_soon_threadsafe(stop_event.set)
        else:
            checkpoint("second SIGINT: exiting now")
            exit_fn(130)

    signal.signal(signal.SIGINT, handler)
    return handler
