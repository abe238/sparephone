"""Noticing a foreign link into the uplink faster.

This module only decides WHEN the service looks. WHAT it does about a foreign link
stays in service._check_routing, uplink.UplinkCut and links.py: the watcher calls
the same check the 0.5 s poll calls, and never decides anything itself.

Two triggers, both used only as a wake-up:
- EVENT: a held `pw-link -m -l -I` child. Any output line that starts with "+" (a link
  was made) wakes the checker. Names and ids in the lines are never used.
- TICK: every `interval` seconds one `pw-link -l -I` is read; when its raw text differs
  from the last one the checker runs. The text is compared, never parsed.
Anything unreadable does nothing here: the 0.5 s poll is the backstop.
No Linux imports: the backend supplies the monitor and the snapshot.
"""
import logging
import os
import threading
import time

log = logging.getLogger("sparephone")

MIN_MS, MAX_MS = 50, 500        # the validated range of uplink_fast_check_ms (0 turns it off)


def line_wakes(line):
    """True for a `pw-link -m -l -I` line that reports a link made: it starts with "+".
    Port lines start with "*", removals with "-"."""
    return line.startswith("+")


class LineTrigger:
    """Feeds raw reads of the monitor's output; counts the wake lines. Reads may end
    anywhere (a line split across two reads is rejoined); undecodable bytes are replaced,
    so garbage never raises."""

    MAX_PENDING = 65536

    def __init__(self):
        self._tail = b""

    def feed(self, data):
        buf = self._tail + data
        *lines, self._tail = buf.split(b"\n")
        if len(self._tail) > self.MAX_PENDING:
            self._tail = b""                          # no newline in 64 kB: not our format; start over
        return sum(1 for ln in lines if line_wakes(ln.decode("utf-8", "replace")))


class PopenMonitor:
    """Wraps a Popen of the monitor child: read() blocks for bytes (b"" at the end)."""

    def __init__(self, proc):
        self.proc = proc

    def read(self, n=4096):
        return os.read(self.proc.stdout.fileno(), n)

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        p = self.proc
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=1.0)
                except Exception:
                    p.kill()
                    p.wait(timeout=1.0)
        except Exception:
            pass
        try:
            p.stdout.close()
        except Exception:
            pass


class FastWatcher:
    """Runs only while `call_up()` says a call of ours is up. `check(by, t)` is the
    service's shared check (by is "event" or "fast", t the monotonic time of the notice);
    it returns True when it completed a clean read. `step()` is one iteration, so a
    test can drive it with a fake clock and no thread."""

    def __init__(self, backend, interval_s, call_up, check, clock=time.monotonic):
        self.backend, self.interval = backend, interval_s
        self.call_up, self.check, self.clock = call_up, check, clock
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._mu = threading.Lock()
        self._event_t = None
        self._last = None                  # the last snapshot a completed check was made on
        self._mon = None
        self._reader = None
        self._thread = None
        self.restarts = 0
        self._warned = False
        self._said_none = False

    # ----- lifecycle -----

    def start(self):
        self._open_monitor()
        self._thread = threading.Thread(target=self._run, daemon=True, name="uplink-fast")
        self._thread.start()

    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def stop(self, join=0.2):
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(join)
        self._close_monitor()

    def _run(self):
        try:
            while not self._stop.is_set():
                self._wake.wait(self.interval)
                if self._stop.is_set() or not self.call_up():
                    break
                self.step()
        finally:
            self._close_monitor()

    # ----- the monitor child -----

    def _open_monitor(self):
        opener = getattr(self.backend, "uplink_monitor_open", None)
        if not callable(opener):
            return
        try:
            mon = opener()
        except Exception:
            mon = None
        if mon is None:
            return
        self._mon = mon
        self._reader = threading.Thread(target=self._drain, args=(mon,), daemon=True, name="uplink-fast-reader")
        self._reader.start()

    def _drain(self, mon):
        trig = LineTrigger()
        try:
            while not self._stop.is_set():
                data = mon.read(4096)
                if not data:
                    return                       # the child ended
                if trig.feed(data):
                    with self._mu:
                        if self._event_t is None:
                            self._event_t = self.clock()
                    self._wake.set()
        except Exception:
            return

    def _close_monitor(self):
        mon, self._mon = self._mon, None
        if mon is not None:
            try:
                mon.close()
            except Exception:
                pass
        r, self._reader = self._reader, None
        if r is not None and r is not threading.current_thread():
            r.join(1.0)

    def monitor_state(self):
        """"running" (child alive and its reader reading), "restarting" (one existed and died, or a restart
        found none: the ticks still run), "none" (the backend never gave one)."""
        mon, r = self._mon, self._reader
        try:
            if mon is not None and r is not None and r.is_alive() and mon.alive():
                return "running"
        except Exception:
            pass
        return "restarting" if (mon is not None or self.restarts) else "none"

    def _monitor_ok(self):
        """The child must be alive and its reader running; if not, start it again (log once)."""
        mon, r = self._mon, self._reader
        try:
            if mon is not None and r is not None and r.is_alive() and mon.alive():
                return
        except Exception:
            pass
        had = mon is not None                    # a monitor that existed and died is a restart;
        self._close_monitor()                    # a backend that never gave one is not
        self._open_monitor()
        if had:
            self.restarts += 1
            if not self._warned:
                self._warned = True
                log.warning("uplink link monitor restarted")
        elif self._mon is None and not self._said_none:
            self._said_none = True
            log.info("no link monitor on this backend; using the %d ms check only", int(self.interval * 1000))

    # ----- one iteration -----

    def step(self):
        """Take the pending event, or one tick. Returns "event", "fast" or None."""
        if not self.call_up():
            return None
        self._monitor_ok()
        with self._mu:
            t, self._event_t = self._event_t, None
            self._wake.clear()
        if t is not None:
            self._run_check("event", t)
            return "event"
        snap = self._snapshot()
        if snap is None:
            return None                          # unreadable or slow: nothing is done, the poll still runs
        if self._last is None or snap != self._last:
            t = self.clock()
            if self._run_check("fast", t, snap):
                return "fast"
        return None

    def _snapshot(self):
        fn = getattr(self.backend, "uplink_links_snapshot", None)
        if not callable(fn):
            return None
        try:
            s = fn()
        except Exception:
            return None
        return s if isinstance(s, str) else None

    def _run_check(self, by, t, snap=None):
        try:
            done = bool(self.check(by, t))
        except Exception as e:
            log.error("uplink fast check failed: %s", type(e).__name__)
            done = False
        if snap is not None:
            self._last = snap if done else None  # a check that did not complete is tried again next tick
        elif not done:
            self._last = None
        return done
