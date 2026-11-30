"""Persistent rate limiter and idempotency ledger (0600 JSON files in the state
dir), so a service restart can neither reset the limits nor allow a double dial
or a duplicate text. Nothing stored here contains a number or message text.

Damaged state fails closed. A file that is truly absent starts empty. A file that exists but cannot be read, is
not JSON, or has the wrong shape is never treated as empty and never overwritten: a copy is kept beside it
(NAME.damaged-<time>) and every use of it raises StateUnreadable until the owner has inspected the file and fixed
or removed it. Treating it as empty would hand back the whole hourly allowance and let a used key act again.

Technique: three-state delivery plus an id-keyed ledger (Poki, AGPL, and ECHO,
GPL; ideas only) and callpilot's sliding-window limit (Apache-2.0; rewritten).
"""
import json
import os
import threading
import time
from pathlib import Path


class StateUnreadable(Exception):
    """A state file exists and cannot be trusted. `name` is its file name (never a full path)."""

    def __init__(self, path):
        self.name = Path(path).name
        super().__init__(f"{self.name} is damaged")

    def detail(self):
        return (f"the saved file {self.name} in the state folder is damaged, so this is refused rather than "
                f"guessed; a copy was kept beside it. Inspect it, then fix or delete {self.name} to start "
                f"counting again")


def _atomic_write(path: Path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _keep_copy(path: Path, raw: bytes, now):
    """One copy of a damaged file, named by time; none when an identical copy is already there."""
    try:
        for other in path.parent.glob(path.name + ".damaged-*"):
            try:
                if other.read_bytes() == raw:
                    return
            except OSError:
                continue
        copy = path.with_name(f"{path.name}.damaged-{int(now)}")
        fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
    except OSError:
        pass                                   # the refusal does not depend on the copy


def _read_state(path: Path, valid, now):
    """{} when the file is absent; the parsed value when it is readable and `valid(value)`; else StateUnreadable."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}
    except OSError:
        raise StateUnreadable(path) from None
    try:
        data = json.loads(raw)
        ok = valid(data)
    except (ValueError, UnicodeDecodeError, RecursionError):
        ok = False
    if not ok:
        _keep_copy(path, raw, now)
        raise StateUnreadable(path)
    return data


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _valid_rates(d):
    return isinstance(d, dict) and all(isinstance(v, list) and all(_num(t) for t in v) for v in d.values())


def _valid_ledger(d):
    return isinstance(d, dict) and all(isinstance(v, dict) and _num(v.get("t")) and isinstance(v.get("result"), dict)
                                       for v in d.values())


class RateLimiter:
    """Sliding one-hour window per kind ("call", "sms")."""

    WINDOW = 3600

    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock = threading.Lock()

    def _load(self):
        now = self.clock()
        data = _read_state(self.path, _valid_rates, now)
        return {k: [t for t in v if now - t < self.WINDOW] for k, v in data.items()}

    def remaining(self, kind, limit):
        """Slots left, or None when the saved file is damaged (a report says "unknown", never a full allowance)."""
        with self.lock:
            try:
                return max(0, limit - len(self._load().get(kind, [])))
            except StateUnreadable:
                return None

    def take(self, kind, limit) -> bool:
        with self.lock:
            data = self._load()
            used = data.setdefault(kind, [])
            if len(used) >= limit:
                return False
            used.append(self.clock())
            _atomic_write(self.path, data)
            return True

    def refund(self, kind):
        """Give back the most recent slot of `kind`: a reservation whose action was refused."""
        with self.lock:
            data = self._load()
            if data.get(kind):
                data[kind].pop()
                _atomic_write(self.path, data)

    def wait_s(self, kind, limit):
        """Seconds until a slot of `kind` frees up (0 when one is free; None when unreadable)."""
        with self.lock:
            try:
                used = sorted(self._load().get(kind, []))
            except StateUnreadable:
                return None
            if len(used) < limit or not used:
                return 0
            oldest_that_counts = used[len(used) - limit]
            return max(1, int(oldest_that_counts + self.WINDOW - self.clock()) + 1)


class Ledger:
    """id -> stored result. A repeated id returns the stored result and runs
    nothing. Entries older than a day (TTL) are dropped, so a key is remembered
    for 24 hours and no longer."""

    TTL = 86400

    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock = threading.Lock()

    def _load(self):
        now = self.clock()
        return {k: v for k, v in _read_state(self.path, _valid_ledger, now).items() if now - v.get("t", 0) < self.TTL}

    def check(self):
        """Raises StateUnreadable when the saved file is damaged."""
        with self.lock:
            self._load()

    def get(self, key):
        with self.lock:
            entry = self._load().get(key)
            return entry["result"] if entry else None

    def entry(self, key):
        """(stored result, seconds the key is still remembered), or None."""
        with self.lock:
            e = self._load().get(key)
            return (e["result"], max(0, int(self.TTL - (self.clock() - e["t"])))) if e else None

    def claim(self, key) -> bool:
        """Reserve an id before acting. False if it was already used."""
        with self.lock:
            data = self._load()
            if key in data:
                return False
            data[key] = {"t": self.clock(), "result": {"status": "unknown", "detail": "in progress"}}
            _atomic_write(self.path, data)
            return True

    def record(self, key, result):
        """Store the result; the key keeps the time it was claimed, so its 24 hours do not restart."""
        with self.lock:
            data = self._load()
            t = data[key]["t"] if key in data else self.clock()
            data[key] = {"t": t, "result": result}
            _atomic_write(self.path, data)
