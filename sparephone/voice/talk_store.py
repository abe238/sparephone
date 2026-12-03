"""The private state of `sparephone talk`: <state folder>/talk/, folders 0700, files 0600.

  salt                  random, made once; a number is kept only as HMAC-SHA256(salt, canonical digits)
  do_not_call.json      number hashes that must never be dialed again
  history.json          number hash -> dial attempts [{"t", "id", "state"}] of the last 30 days
  results/<id>.json     one per call placed (the result file; see docs/TALK.md for what it keeps)
  recordings/<id>/      far.wav and agent.wav, only when the brief says record = true

What the hashes protect, exactly: a file that leaves this folder alone (a result file pasted somewhere, a copy of
do_not_call.json) names no number, and a guess cannot be checked without the salt. Anyone who has the whole folder
has the salt too, and with it can test every number in an area code in seconds: the hashes are not secrecy against
them. The code here writes no digits of a number, but a result file can still hold a number the far side SAID in words
("five five five...") or a few digits that are not a phone number (docs/TALK.md, "The result file").

do_not_call.json and history.json carry the salt's fingerprint: a salt that was deleted or replaced would make every
new hash miss the old entries (an empty do-not-call list in effect), so that is refused, as is a damaged file or one
of an older version: nothing is ever read as empty (fail closed)."""
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
from contextlib import contextmanager
from pathlib import Path

from .. import paths

HISTORY_WINDOW_S = 30 * 86400
HISTORY_MAX = 3                       # this many dial attempts to one number in 30 days and the next is refused
STATE_VERSION = 2                     # 2: HMAC hashes, the salt fingerprint, history entries with an id and a state
RESULT_SCHEMA = 2                     # 2: the result's "trusted" and "untrusted" parts
STATE_FILES = ("do_not_call.json", "history.json")
_ID_RE = re.compile(r"\A[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}\Z")    # the service's call id rule, minus a leading dot


class StoreError(Exception):
    pass


def default_root():
    return paths.state_dir() / "talk"


def safe_id(call_id):
    """A call id that can be a file and folder name: the service's own rule, never "." or ".." or a leading dot."""
    return isinstance(call_id, str) and bool(_ID_RE.match(call_id))


def _private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def write_private(path, data):
    """Write bytes to `path` mode 0600 through a temporary file and a rename: a reader never sees half a file."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    def __init__(self, root=None):
        self.root = Path(root) if root else default_root()
        self._salt = None

    # ---- folders and the salt ----
    def ensure(self):
        for p in (self.root, self.root / "results", self.root / "recordings"):
            _private_dir(p)
        return self

    def salt(self):
        if self._salt is None:
            path = self.root / "salt"
            if not path.exists() and any((self.root / n).exists() for n in STATE_FILES):
                # a new salt would make every old hash unmatchable: the do-not-call list would be empty in effect
                raise StoreError("the talk salt file is missing but do_not_call.json or history.json exists: their "
                                 "entries can never match without it. Restore the salt file from a backup; only if "
                                 "it is lost for good, delete both files (the do-not-call list is then lost). "
                                 "Nothing was dialed")
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "w") as f:
                    f.write(secrets.token_hex(32) + "\n")
            try:
                text = path.read_text().strip()
            except OSError:
                raise StoreError("the talk salt file cannot be read") from None
            if not re.fullmatch(r"[0-9a-f]{64}", text):
                raise StoreError("the talk salt file is damaged")
            self._salt = text
        return self._salt

    def fingerprint(self):
        """The first 8 hex of sha256(salt): kept in the state files, so a replaced salt is noticed. Says nothing of a number."""
        return hashlib.sha256(self.salt().encode()).hexdigest()[:8]

    def number_hash(self, key):
        """`key` is the canonical digits of a number (or, for the simulated phone only, "name:<contact>")."""
        return hmac.new(self.salt().encode(), key.encode(), hashlib.sha256).hexdigest()

    def list_id(self, list_path, row):
        """The call id of one row of a list: stable for the same file and row, so a rerun within 24 h is a duplicate
        at the service and never dials twice."""
        return "t-" + hmac.new(self.salt().encode(), f"list\n{list_path}\n{row}".encode(), hashlib.sha256).hexdigest()[:10]

    # ---- json files ----
    @contextmanager
    def _locked(self):
        fd = os.open(self.root / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _empty(self, name):
        return {"version": STATE_VERSION, "salt_fp": self.fingerprint(),
                **({"hashes": []} if name == "do_not_call.json" else {"calls": {}})}

    def _read(self, name):
        path = self.root / name
        fp = self.fingerprint()                       # first: a missing salt with this file present is refused there
        try:
            with open(path, "rb") as f:
                data = json.load(f)
        except FileNotFoundError:
            return self._empty(name)
        except (OSError, ValueError):
            raise StoreError(f"the talk file {name} is damaged or unreadable; nothing was dialed") from None
        if not isinstance(data, dict) or not isinstance(data.get("version"), int):
            raise StoreError(f"the talk file {name} is damaged or unreadable; nothing was dialed")
        if data["version"] != STATE_VERSION:
            raise StoreError(f"the talk file {name} is of an older format that this version cannot read (its hashes "
                             "are made another way). Delete it only if you accept losing what it holds; nothing was dialed")
        if data.get("salt_fp") != fp:
            raise StoreError(f"the talk file {name} was made with another salt (the salt file was replaced): its entries "
                             "can never match. Restore the old salt file; nothing was dialed")
        return data

    def _write(self, name, data):
        write_private(self.root / name, json.dumps(dict(data, version=STATE_VERSION, salt_fp=self.fingerprint()),
                                                   indent=1).encode())

    # ---- do not call ----
    def on_do_not_call(self, h):
        return h in self._read("do_not_call.json").get("hashes", [])

    def add_do_not_call(self, h):
        with self._locked():
            data = self._read("do_not_call.json")
            hashes = [x for x in data.get("hashes", []) if isinstance(x, str)]
            if h not in hashes:
                hashes.append(h)
                self._write("do_not_call.json", {"hashes": hashes})

    # ---- history: an attempt is written BEFORE the dial (pending) and settled after it ----
    @staticmethod
    def _live(entries, now):
        return [e for e in entries if isinstance(e, dict) and isinstance(e.get("t"), (int, float))
                and now - e["t"] < HISTORY_WINDOW_S]

    def recent_calls(self, h, now):
        """Attempts to this number in the last 30 days: placed ones and pending ones (one whose fate is unknown counts)."""
        return len(self._live(self._read("history.json").get("calls", {}).get(h, []), now))

    def begin_call(self, h, now, call_id, limit=HISTORY_MAX):
        """Count and record one attempt in one locked step, before the dial. False (nothing written) when the number
        already has `limit` attempts in 30 days. StoreError or OSError when it cannot be written: then do not dial."""
        with self._locked():
            data = self._read("history.json")
            calls = {k: self._live(v, now) for k, v in (data.get("calls") or {}).items() if isinstance(v, list)}
            if len(calls.get(h, [])) >= limit:
                return False
            calls.setdefault(h, []).append({"t": round(now), "id": call_id, "state": "pending"})
            self._write("history.json", {"calls": {k: v for k, v in calls.items() if v}})
            return True

    def settle_call(self, h, call_id, placed):
        """After the dial: placed (or unknown) keeps the attempt as "placed"; a definite "no call" (the service refused,
        or the id was a duplicate) removes it. A pending entry that is never settled keeps counting: fail closed."""
        with self._locked():
            data = self._read("history.json")
            calls = data.get("calls") or {}
            entries = [e for e in calls.get(h, []) if isinstance(e, dict)]
            for e in reversed(entries):
                if e.get("id") == call_id and e.get("state") == "pending":
                    if placed:
                        e["state"] = "placed"
                    else:
                        entries.remove(e)
                    break
            else:
                return
            calls[h] = entries
            self._write("history.json", {"calls": {k: v for k, v in calls.items() if v}})

    def add_call(self, h, now, call_id="unknown"):
        """One placed attempt, recorded at once (tests and tools; the command uses begin_call and settle_call)."""
        with self._locked():
            data = self._read("history.json")
            calls = {k: self._live(v, now) for k, v in (data.get("calls") or {}).items() if isinstance(v, list)}
            calls.setdefault(h, []).append({"t": round(now), "id": call_id, "state": "placed"})
            self._write("history.json", {"calls": {k: v for k, v in calls.items() if v}})

    # ---- results and recordings ----
    def result_path(self, call_id):
        """Where this call's result goes. Never over an older result: a reused id gets a numbered name."""
        if not safe_id(call_id):
            raise StoreError("the call id cannot be used as a file name")
        base = self.root / "results"
        path, n = base / f"{call_id}.json", 2
        while path.exists():
            path, n = base / f"{call_id}.{n}.json", n + 1
        return path

    def write_result(self, path, result):
        write_private(path, (json.dumps(result, indent=2, ensure_ascii=False) + "\n").encode())

    def recording_dir(self, call_id):
        if not safe_id(call_id):
            raise StoreError("the call id cannot be used as a folder name")
        base, path, n = self.root / "recordings", None, 1
        path = base / call_id
        while path.exists():
            n += 1
            path = base / f"{call_id}.{n}"
        return _private_dir(path)
