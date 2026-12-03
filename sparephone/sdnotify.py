"""systemd's notify protocol (sd_notify(3)) in the standard library: one datagram to $NOTIFY_SOCKET.

Everything here is a no-op when NOTIFY_SOCKET is not set (macOS, the tests, a foreground run), and it never raises: a
supervisor that cannot be reached must not take the phone service down with it.

READY=1 and STOPPING=1 are sent by sparephone/daemon.py. WATCHDOG=1 is sent ONLY through Heartbeat.beat(), and the
only caller is PhoneService._call_loop (tests/unit/test_sdnotify.py pins that): a ping from a separate thread or timer
would keep going while the loop is hung, which is exactly what the watchdog exists to notice.
"""
import logging
import os
import socket
import time

log = logging.getLogger("sparephone")

# systemd's recommendation (sd_watchdog_enabled(3)): ping at about half of WatchdogSec. The unit's comment derives the
# margin from the longest stall of the loop; we ping at a third, which leaves room for one late ping.
PING_FRACTION = 1 / 3


def notify(state, environ=None):
    """Send `state` (for example "READY=1") to the supervisor. Returns True if a datagram went out."""
    environ = os.environ if environ is None else environ
    addr = environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr[0] == "@":                       # abstract namespace: the leading @ stands for a NUL byte
        addr = "\0" + addr[1:]
    elif addr[0] != "/":
        return False                         # not a path or an abstract name (vsock, etc.): not ours to use
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.settimeout(1.0)
            s.connect(addr)
            s.sendall(state.encode())
        return True
    except OSError as e:
        log.warning("sd_notify %s failed: %s", state.split("\n")[0], type(e).__name__)
        return False


def ready(environ=None):
    return notify("READY=1\nSTATUS=serving", environ)


def stopping(environ=None):
    return notify("STOPPING=1", environ)


def watchdog_interval(environ=None):
    """Seconds between pings (a third of WatchdogSec), or None when systemd has no watchdog for this process.
    WATCHDOG_USEC is systemd's own copy of WatchdogSec; WATCHDOG_PID, when set, must be ours."""
    environ = os.environ if environ is None else environ
    if not environ.get("NOTIFY_SOCKET"):
        return None
    pid = environ.get("WATCHDOG_PID")
    if pid and pid != str(os.getpid()):
        return None
    try:
        usec = int(environ.get("WATCHDOG_USEC", ""))
    except ValueError:
        return None
    return usec / 1e6 * PING_FRACTION if usec > 0 else None


class Heartbeat:
    """Rate-limited WATCHDOG=1. Call beat() once per pass of the main loop: it sends when `interval` seconds have
    passed since the last ping and does nothing otherwise. With no watchdog configured it is inert."""

    def __init__(self, interval=None, clock=time.monotonic, environ=None):
        self.environ = environ
        self.interval = watchdog_interval(environ) if interval is None else interval
        self.clock = clock
        self.last = None

    def beat(self):
        if not self.interval:
            return False
        now = self.clock()
        if self.last is not None and now - self.last < self.interval:
            return False
        if notify("WATCHDOG=1", self.environ):
            self.last = now
            return True
        return False
