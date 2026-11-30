"""State directory, stage markers, masking, checkpoints and config. Standard library only."""
import asyncio
import copy
import fcntl
import importlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

try:                                    # optional: names from an install made under an earlier name
    _legacy = importlib.import_module("probe._legacy")
except ModuleNotFoundError as _error:
    if _error.name != "probe._legacy":
        raise
    _legacy = None

PROBE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_STATE = "~/.local/state/sparephone-bumble"
OLD_DEFAULT_STATE = _legacy.OLD_DEFAULT_STATE if _legacy else None     # the earlier name; used in place while it exists
MIGRATED_MARKER = "MIGRATED"
DANGER_FLAG = "--i-understand-this-can-crash-the-mac"

# Stage order. Each stage refuses to start unless the previous stage's marker exists.
PREVIOUS = {
    "preflight": None,
    "stage-a": "preflight",
    "stage-b": "stage-a",
    "pair": "stage-b",
    "call": "pair",
}
USB_STAGES = ("stage-a", "stage-b", "pair", "call")
ORDER = ("preflight", "stage-a", "stage-b", "pair", "call")


class ProbeError(Exception):
    """A refusal or failure that should end the run with a message."""


# --- masking ---------------------------------------------------------------

# An address is six hex pairs joined by one separator (colon, hyphen, underscore, dot or space), or three dotted groups of
# four (aabb.ccdd.eeff), wherever it sits: letters, digits or underscores touching either end do not hide it. Twelve hex
# characters in a row that touch no other hex character are an address with no separator at all (a longer hex run is a
# digest or a key). A phone number is a run of 7 or more digits with the usual separators, also wherever it sits, unless it
# lies inside a long hex run (a sha256 digest must survive intact). A date and a time of day are left readable: they are
# 8 to 14 digits and are not numbers anyone typed.
_ADDR = re.compile(r"(?i)([0-9a-f]{2}([:_\-. ])(?:[0-9a-f]{2}\2){4}[0-9a-f]{2})(/[A-Z])?")
_ADDR_DOTTED = re.compile(r"(?i)[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}(?![0-9a-f])")
_ADDR_COMPACT = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{12}(?![0-9a-f])")
_PHONE = re.compile(r"\+?\d[\d ()\-.\u00a0\u2010-\u2015\u2212]{4,}\d")
_DATE = r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
_CLOCK = r"(?:[01]\d|2[0-3]):[0-5]\d"
# A real date or time only: bounded fields, nothing that looks like a number touching either end, a fraction of at most six digits.
_STAMP = re.compile(rf"(?<![\d+\-.:])(?:{_DATE}(?:[ T]{_CLOCK}(?::[0-5]\d(?:[.,]\d{{1,6}})?)?)?|{_CLOCK}:[0-5]\d(?:[.,]\d{{1,6}})?)(?![\d+\-])")
_HEX = frozenset("0123456789abcdefABCDEF")
# A hex run this long is a digest or a key (md5 and a 128-bit key are 32). Ceiling: a number typed right against 32 or more
# hex characters would be kept; the upgrade path is to mask by field name instead of by shape.
_DIGEST_RUN = 32


def _tail(token):
    return "*" * max(len(token) - 2, 0) + token[-2:]


def _mask_phone(match):
    token = match.group(0)
    if sum(c.isdigit() for c in token) < 7:
        return token
    if not token.isalnum():     # a separator in it: a digest never has one, so it is a number someone typed
        return _tail(token)
    text, lo, hi = match.string, match.start(), match.end()
    while lo > 0 and text[lo - 1] in _HEX:
        lo -= 1
    while hi < len(text) and text[hi] in _HEX:
        hi += 1
    # one unbroken hex run that holds a letter: a bare run of digits is a number, not a digest
    digest = hi - lo >= _DIGEST_RUN and any(c.isalpha() for c in text[lo:hi])
    return token if digest else _tail(token)


def _mask_numbers(text):
    """Phone numbers, except inside a date or a time of day."""
    out, last = [], 0
    for stamp in _STAMP.finditer(text):
        out.append(_PHONE.sub(_mask_phone, text[last:stamp.start()]))
        out.append(stamp.group(0))
        last = stamp.end()
    out.append(_PHONE.sub(_mask_phone, text[last:]))
    return "".join(out)


def mask(text):
    """Hide Bluetooth addresses and phone numbers, keeping only the last two characters."""
    text = _ADDR.sub(lambda m: _tail(m.group(1)) + (m.group(3) or ""), str(text))
    text = _ADDR_DOTTED.sub(lambda m: _tail(m.group(0)), text)
    text = _ADDR_COMPACT.sub(lambda m: _tail(m.group(0)), text)
    return _mask_numbers(text)


class MaskingFormatter(logging.Formatter):
    """Masks the message, the traceback and the stack text, and leaves the rest of the line (the time, the level, the
    logger name) alone: masking the whole line blanked the date, the hour and a long millisecond counter."""

    def format(self, record):
        record = copy.copy(record)
        record.msg, record.args = mask(record.getMessage()), None
        if record.exc_text:
            record.exc_text = mask(record.exc_text)
        if record.stack_info:
            record.stack_info = mask(record.stack_info)
        return super().format(record)

    def formatException(self, ei):
        return mask(super().formatException(ei))


def setup_logging(log_path=None):
    """INFO and above only. DEBUG is switched off process-wide (it carries audio and caller ID)."""
    logging.disable(logging.DEBUG)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fmt = MaskingFormatter("%(relativeCreated)7.0fms %(levelname)s %(name)s: %(message)s")
    handlers = [logging.StreamHandler(sys.stderr)]
    if log_path is not None:
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        handlers.append(logging.StreamHandler(os.fdopen(fd, "w")))
    for handler in handlers:
        handler.setFormatter(fmt)
        root.addHandler(handler)


def say(text=""):
    """Operator-facing output, always masked."""
    print(mask(text), flush=True)


# --- state directory and markers -------------------------------------------


def default_state(environ=None):
    """The state folder when no path is given. A copy of sparephone.paths.bumble_state_dir (this tree cannot import the
    service). Creates nothing.
    Order: SPAREPHONE_BUMBLE_STATE, then its earlier spelling (only where the legacy file exists), then the new folder
    if it exists and the old one is absent or the new one holds the MIGRATED marker, then the old folder if it exists,
    else the new."""
    environ = os.environ if environ is None else environ
    override = environ.get("SPAREPHONE_BUMBLE_STATE") or (environ.get(_legacy.OLD_ENV_BUMBLE_STATE) if _legacy else None)
    if override:
        return override
    if OLD_DEFAULT_STATE is None:
        return str(Path(os.path.expanduser(DEFAULT_STATE)))
    new, old = Path(os.path.expanduser(DEFAULT_STATE)), Path(os.path.expanduser(OLD_DEFAULT_STATE))
    if new.exists() and (not old.exists() or (new / MIGRATED_MARKER).exists()):
        return str(new)
    return str(old) if old.exists() else str(new)


def ensure_state_dir(path=None):
    path = Path(os.path.expanduser(path or default_state()))
    path = path.resolve()
    for parent in [path, *path.parents]:
        if (parent / ".git").exists():
            raise ProbeError(f"state directory {path} is inside a git checkout; refusing")
    if path == PROBE_DIR or PROBE_DIR in path.parents:
        raise ProbeError("state directory must not be inside the probe directory")
    os.umask(0o077)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    if path.stat().st_uid != os.getuid():
        raise ProbeError("state directory is not owned by the current user")
    return path


def file_mode(path):
    return os.stat(path).st_mode & 0o777


def marker_path(state, stage):
    return Path(state) / f"{stage}.PASS"


def write_json_private(path, data):
    tmp = Path(str(path) + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def write_marker(state, stage, data=None):
    write_json_private(marker_path(state, stage), {"stage": stage, "time": time.time(), **(data or {})})


def read_marker(state, stage):
    try:
        return json.loads(marker_path(state, stage).read_text())
    except (FileNotFoundError, ValueError):
        return None


def clear_from(state, stage):
    """Clear this stage's marker and every later stage's: rerunning a stage invalidates what came after."""
    for name in ORDER[ORDER.index(stage):]:
        try:
            marker_path(state, name).unlink()
        except FileNotFoundError:
            pass


def macos_build():
    """ProductBuildVersion from sw_vers (read only), or None if it cannot be read."""
    try:
        done = subprocess.run(["sw_vers", "-buildVersion"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def require_previous(state, stage):
    """Refuse to start a stage unless EVERY earlier stage left its PASS marker, and unless the macOS
    build is the one preflight recorded (a point release resets the USB evidence)."""
    for prev in ORDER[: ORDER.index(stage)]:
        if read_marker(state, prev) is None:
            raise ProbeError(f"{stage} refuses to start: the {prev} PASS marker is missing in {state}. Run {prev} first.")
    if stage != "preflight":
        recorded = (read_marker(state, "preflight") or {}).get("macos_build")
        current = macos_build()
        if not recorded or recorded != current:
            raise ProbeError("macOS build differs from the one preflight recorded (or cannot be read); rerun preflight")


def ask_blocking(fn, *args):
    """Run a blocking callable (input) on a DAEMON thread and return an awaitable for its result.

    asyncio.to_thread would run it on the default executor, which asyncio.run waits for (up to 300 s)
    before returning, even after the body was cancelled.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(setter, value):
        if not future.done():
            setter(value)

    def work():
        try:
            result = fn(*args)
            outcome = (future.set_result, result)
        except BaseException as error:  # EOFError at a closed stdin, for example
            outcome = (future.set_exception, error)
        try:
            loop.call_soon_threadsafe(deliver, *outcome)
        except RuntimeError:  # the loop was closed while the prompt was still pending
            pass

    threading.Thread(target=work, daemon=True).start()
    return future


def require_danger_flag(stage, flag_given):
    if stage in USB_STAGES and not flag_given:
        raise ProbeError(f"{stage} opens a USB device and can crash the Mac. Pass {DANGER_FLAG} to proceed.")


# --- checkpoints -----------------------------------------------------------


class Checkpoint:
    """Append-only line log, flushed to disk (F_FULLFSYNC on macOS) before every risky call."""

    def __init__(self, path):
        self.path = Path(path)
        self.fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self.start = time.monotonic()

    def __call__(self, text):
        line = f"{time.monotonic() - self.start:9.3f} CHECKPOINT {mask(text)}\n".encode()    # the uptime is ours: never masked
        os.write(self.fd, line)
        try:
            fcntl.fcntl(self.fd, fcntl.F_FULLFSYNC)
        except (OSError, AttributeError):
            os.fsync(self.fd)

    def close(self):
        os.close(self.fd)


# --- operator config -------------------------------------------------------


def load_config(state):
    """config.json in the state directory, filled in by the operator."""
    path = Path(state) / "config.json"
    try:
        cfg = json.loads(path.read_text())
    except FileNotFoundError:
        cfg = {}
    except ValueError as error:
        raise ProbeError(f"{path} is not valid JSON: {error}")
    cfg.setdefault("firmware_dir", str(Path(state) / "firmware"))
    cfg["firmware_dir"] = os.path.expanduser(cfg["firmware_dir"])
    cfg.setdefault("expected_sha256", {})
    return cfg


class LogCapture(logging.Handler):
    """Keeps the messages logged by one Bumble logger, so a stage can check what the driver said."""

    def __init__(self, logger_name):
        super().__init__(level=logging.INFO)
        self.messages = []
        logging.getLogger(logger_name).addHandler(self)

    def emit(self, record):
        self.messages.append(record.getMessage())

    def count(self, text):
        return sum(1 for m in self.messages if text in m)
