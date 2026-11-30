"""Keep a closed lid from suspending the computer while the phone service runs
(Linux, systemd-logind).

A computer that sleeps takes the phone line down: Bluetooth drops, and nothing
answers until it wakes. The owner chooses, in the config (`keep_awake`):

    "off"         a closed lid suspends as it always did
    "plugged_in"  a closed lid does not suspend while on mains power
    "always"      a closed lid never suspends while the service runs

What is held: one logind inhibitor lock, `handle-lid-switch`, mode `block`.
That alone stops a closed lid from suspending (logind always honours it; a
plain `sleep` lock is ignored for the lid by default). Deliberately not
`sleep`: on systemd 257 and later a `sleep` block would also refuse a suspend
the owner asks for by hand, with nothing to see in a menu, and could refuse
the low-battery action. So the owner's own suspend, the low-battery action and
an idle timer that suspends all still work. Not `idle` either: the screen
still locks and blanks.

The lock is a file descriptor from logind. Closing it releases the lock, and
the kernel closes it when this process ends for any reason, so a crashed or
killed service never leaves the lid switch held. When it is released with the
lid already closed, logind looks at the lid again and suspends.

Everything here is driven through two injected callables, so tests and the
other backends never talk to logind: only the daemon wires the real ones, and
only for the Linux backend.
"""
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("sparephone.keep_awake")

MODES = ("off", "plugged_in", "always")
WHAT = "handle-lid-switch"
WHO = "sparephone"
WHY = "the phone line is down while this computer sleeps (keep_awake in the sparephone config)"
INHIBIT_TIMEOUT_S = 5.0             # the one request to logind; a slow logind is a problem, not a hang
POLL_S = 15.0                       # how often mains power and the config are looked at
POWER_DIR = Path("/sys/class/power_supply")


CHARGING_STATES = ("Charging", "Full", "Not charging")


def read_on_mains(power_dir=POWER_DIR):
    """True on mains power, False on battery, None when that cannot be told.

    A battery of the computer itself (or a UPS) that reports Discharging
    decides first: the answer is False whatever a charger says (a weak USB-C
    charger shows online while the battery drains; a UPS in a power cut).
    Otherwise mains supplies decide when there are any; without one, USB
    supplies; without either, the batteries: all charging or full is True,
    anything else (Unknown, unreadable) is None. A computer with no supply at
    all (a desktop) is on mains. Supplies that belong to a peripheral (scope
    "Device": a mouse, a phone on a cable) are never counted. None means the
    caller does not hold."""
    try:
        entries = sorted(p for p in Path(power_dir).iterdir())
    except OSError:
        return None

    def read(p, name):
        try:
            return (p / name).read_text().strip()
        except OSError:
            return ""

    mains, usb, batteries = [], [], []
    for p in entries:
        if read(p, "scope").lower() == "device":
            continue
        kind = read(p, "type")
        if kind == "Mains":
            mains.append(read(p, "online"))
        elif kind.startswith("USB"):
            usb.append(read(p, "online"))
        elif kind in ("Battery", "UPS"):
            batteries.append(read(p, "status"))
    if "Discharging" in batteries:
        return False
    for group in (mains, usb):
        known = [v for v in group if v in ("0", "1")]
        if known:
            return "1" in known
        if group:
            return None                               # a charger is listed but its state cannot be read
    if batteries:
        return True if all(s in CHARGING_STATES for s in batteries) else None
    return True                                       # no charger and no battery: not a portable computer


class _LogindLock:
    def __init__(self, fd):
        self._fd = fd

    def close(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


def logind_inhibit():
    """Take the lock from logind and return an object whose close() releases
    it. Raises when logind refuses, cannot be reached or does not answer in
    INHIBIT_TIMEOUT_S. A private bus connection with NO main loop attached
    (the daemon's default GLib loop runs on another thread, and libdbus has
    raced there before), used and closed on the calling thread: only the file
    descriptor is kept."""
    import dbus
    import dbus.mainloop
    bus = dbus.SystemBus(private=True, mainloop=dbus.mainloop.NULL_MAIN_LOOP)
    try:
        manager = dbus.Interface(bus.get_object("org.freedesktop.login1", "/org/freedesktop/login1"),
                                 "org.freedesktop.login1.Manager")
        return _LogindLock(manager.Inhibit(WHAT, WHO, WHY, "block", timeout=INHIBIT_TIMEOUT_S).take())
    finally:
        bus.close()


class KeepAwake:
    """Holds or releases the lock as the mode and the power source change.
    step() is one look; start() runs it every POLL_S on a thread.

    Two locks, on purpose. `_stepping` lets one look run at a time and is held
    across the slow parts (the config read, the power read, the request to
    logind). `_state` guards only the few values view() returns and is never
    held across anything slow: status calls view(), and a status reply that
    waited on logind would look to a voice agent like the call had gone."""

    def __init__(self, mode, inhibit, on_mains, poll_s=POLL_S, clock=time.monotonic):
        self._mode, self._inhibit, self._on_mains, self._poll_s, self._clock = mode, inhibit, on_mains, poll_s, clock
        self._stepping = threading.Lock()
        self._state = threading.Lock()
        self._held = None                   # the object from inhibit(), while held (only step/close touch it)
        self._view = {"mode": "off", "held": False, "on_mains": None, "problem": None}
        self._looked_at = None              # clock time of the last finished look
        self._said = None                   # the last state line logged
        self._stop = threading.Event()
        self._thread = None

    def step(self):
        if not self._stepping.acquire(blocking=False):
            return                          # a look is already running (slow logind): do not queue behind it
        try:
            if self._stop.is_set():
                return
            try:
                mode = self._mode()
            except Exception:
                mode = "off"
            if mode not in MODES:
                mode = "off"
            mains = None
            if mode == "plugged_in":
                try:
                    mains = self._on_mains()
                except Exception:
                    mains = None
            want = mode == "always" or (mode == "plugged_in" and mains is True)
            problem = None
            if mode == "plugged_in" and mains is None:
                problem = "the power source could not be read, so the lid switch is not held"
            if want and self._held is None:
                try:
                    held = self._inhibit()
                except Exception as e:
                    problem = f"the system refused the keep-awake request ({type(e).__name__})"
                else:
                    if self._stop.is_set():             # close() came while logind was answering
                        self._close(held)
                    else:
                        self._held = held
            elif not want and self._held is not None:
                held, self._held = self._held, None
                self._close(held)
            is_held = self._held is not None
            line = (f"keep_awake = {mode}: " + ("a closed lid will not suspend this computer" if is_held else
                    "nothing is held" + (f" ({problem})" if problem else " (on battery)" if mains is False else "")))
            if line != self._said:                      # at start either way, then only on a change
                (log.warning if problem else log.info)("%s", line)
                self._said = line
            with self._state:
                self._view = {"mode": mode, "held": is_held, "on_mains": mains, "problem": problem}
                self._looked_at = self._clock()
        finally:
            self._stepping.release()

    @staticmethod
    def _close(held):
        try:
            held.close()
        except Exception as e:
            log.warning("keep awake: releasing failed (%s)", type(e).__name__)

    def view(self):
        """For status; never waits on a look in progress. on_mains is only read
        in plugged_in mode (null otherwise). looked_s_ago: seconds since the
        last finished look (null before the first); a large value means the
        other fields are old."""
        with self._state:
            age = None if self._looked_at is None else round(max(0.0, self._clock() - self._looked_at), 1)
            return dict(self._view, looked_s_ago=age)

    def start(self):
        def run():
            while not self._stop.is_set():
                try:
                    self.step()
                except Exception as e:                      # never ends the thread
                    log.error("keep awake: %s", type(e).__name__)
                self._stop.wait(self._poll_s)
        self._thread = threading.Thread(target=run, daemon=True, name="keep-awake")
        self._thread.start()

    def close(self, wait_s=2.0):
        """Release and stop. Safe to call twice. A look stuck in logind is not
        waited for beyond wait_s: it releases what it gets (it sees the stop),
        and the process exit closes the descriptor anyway."""
        self._stop.set()
        if not self._stepping.acquire(timeout=wait_s):
            return
        try:
            held, self._held = self._held, None
            if held is not None:
                self._close(held)
                log.info("keep_awake: released (the service is stopping)")
            with self._state:
                self._view = dict(self._view, held=False)
        finally:
            self._stepping.release()
