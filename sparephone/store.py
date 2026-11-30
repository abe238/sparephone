"""Persistent rate limiter and idempotency ledger (0600 JSON files in the state
dir), so a service restart can neither reset the limits nor allow a double dial
or a duplicate text. Nothing stored here contains a number or message text.

Technique: three-state delivery plus an id-keyed ledger (Poki, AGPL, and ECHO,
GPL; ideas only) and callpilot's sliding-window limit (Apache-2.0; rewritten).
"""
import json
import os
import threading
import time
from pathlib import Path


def _atomic_write(path: Path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _read(path: Path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


class RateLimiter:
    """Sliding one-hour window per kind ("call", "sms")."""

    WINDOW = 3600

    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock = threading.Lock()

    def _load(self):
        now = self.clock()
        data = _read(self.path, {})
        return {k: [t for t in v if now - t < self.WINDOW] for k, v in data.items()}

    def remaining(self, kind, limit):
        with self.lock:
            return max(0, limit - len(self._load().get(kind, [])))

    def take(self, kind, limit) -> bool:
        with self.lock:
            data = self._load()
            used = data.setdefault(kind, [])
            if len(used) >= limit:
                return False
            used.append(self.clock())
            _atomic_write(self.path, data)
            return True


class Ledger:
    """id -> stored result. A repeated id returns the stored result and runs
    nothing. Entries older than a day are dropped."""

    TTL = 86400

    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock = threading.Lock()

    def _load(self):
        now = self.clock()
        return {k: v for k, v in _read(self.path, {}).items() if now - v.get("t", 0) < self.TTL}

    def get(self, key):
        with self.lock:
            entry = self._load().get(key)
            return entry["result"] if entry else None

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
        with self.lock:
            data = self._load()
            data[key] = {"t": self.clock(), "result": result}
            _atomic_write(self.path, data)
