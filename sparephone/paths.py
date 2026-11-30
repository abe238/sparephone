"""Filesystem locations. Every path can be overridden by an env var so tests
run in temp dirs and never touch a live service's lock or socket.

The project was renamed once. Where the optional legacy module is present, a box set up under the earlier name keeps
its folders: ONE resolver here decides, for each kind (config, state, Mac state, runtime), which folder is used. Without
that module there is only the new folder. Rule, in order:
  1. the environment override (set, even empty, means use it);
  2. the new folder, if it exists and (the old one is absent or the new one holds the MIGRATED marker);
  3. the old folder, if it exists. While it does, nothing but `sparephone migrate` creates the new one;
  4. otherwise the new folder (a fresh install).
When both exist and the new one has no marker, the old one wins (it holds the data) and one line goes to stderr.
Never guess toward an empty folder: a missing rates.json or emergency.json reads as "no limits used, no window"."""
import json
import os
import stat
import sys
from pathlib import Path

from . import _legacy_hook, envcompat

MAC_RUNTIME_PARENT = "/tmp"
NEW_NAME = "sparephone"
OLD_NAME = _legacy_hook.get("OLD_FOLDER_NAME", None)    # None: this copy has no earlier-name support
MARKER = "MIGRATED"
LOCK_NAME = "sparephoned.lock"
OLD_LOCK_NAME = _legacy_hook.get("OLD_LOCK_NAME", None)   # held by a daemon started from code older than the rename

_conflict_noted = set()


def _home() -> Path:
    return Path(os.environ.get("HOME", "~")).expanduser()


def _choose(new: Path, old, kind: str) -> Path:
    if old is None:
        return new
    n, o = new.exists(), old.exists()
    if n and (not o or (new / MARKER).exists()):
        return new
    if o:
        if n and kind not in _conflict_noted:
            _conflict_noted.add(kind)
            print(f"sparephone: two {kind} folders exist ({new} and {old}); using the old one, which holds the data. "
                  f"Run: sparephone migrate", file=sys.stderr, flush=True)
        return old
    return new


def _old(base: Path, suffix: str = ""):
    """The earlier-name sibling of a folder, or None when there is no legacy support."""
    return None if OLD_NAME is None else base / f"{OLD_NAME}{suffix}"


def _config_pair():
    base = _home() / ".config"
    return base / NEW_NAME, _old(base)


def _state_pair():
    base = _home() / ".local" / "state"
    return base / NEW_NAME, _old(base)


def _bumble_pair():
    base = _home() / ".local" / "state"
    return base / f"{NEW_NAME}-bumble", _old(base, "-bumble")


def _runtime_pair():
    """(new, old) runtime folders for the current platform, never created here."""
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / NEW_NAME, _old(Path(xdg))
    if sys.platform == "darwin":
        return (Path(MAC_RUNTIME_PARENT) / f"{NEW_NAME}-{os.getuid()}",
                _old(Path(MAC_RUNTIME_PARENT), f"-{os.getuid()}"))
    base = Path(f"/run/user/{os.getuid()}")
    return base / NEW_NAME, _old(base)


def runtime_dir() -> Path:
    override = envcompat.get("RUNTIME", presence=True)
    if override is not None:
        return Path(override)
    new, old = _runtime_pair()
    chosen = new if (old is None or new.exists() or not old.exists()) else old
    if sys.platform == "darwin" and not os.environ.get("XDG_RUNTIME_DIR"):
        return _private_mac_runtime_dir(chosen)
    return chosen


def _private_mac_runtime_dir(path: Path) -> Path:
    """macOS has no /run/user/<uid>. A fixed per-uid directory under /tmp (cleared
    at boot, like /run) keeps every socket path far under the 104-byte AF_UNIX
    limit whatever the user name. /tmp is world-writable, so another user could
    pre-create the name: created 0700 here, and always verified (a real
    directory, ours, no group or world access) or refused, on the client side
    too, because the client connects to whatever socket it finds."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)                      # lstat: a symlink is not our directory
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RuntimeError(f"{path} is not a directory owned by this user; refusing to use it")
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)                # ours but loose: tighten, then re-check
        if os.lstat(path).st_mode & 0o077:
            raise RuntimeError(f"{path} is accessible to other users; refusing to use it")
    return path


def sim_runtime_dir() -> Path:
    """The one stable folder of the simulated phone (`demo --keep-running`, `mcp install --sim`, the `--sim` switch of
    the everyday commands). Under the state directory; a Unix socket path is limited to about 100 bytes on macOS, so a
    state directory that would be too long falls back to the per-user runtime folder."""
    d = state_dir() / "mcp-sim"
    if len(str(d / "control.sock")) > 100:
        d = runtime_dir() / "sim"
    return d


def config_dir() -> Path:
    return config_file().parent


def config_file() -> Path:
    override = envcompat.get("CONFIG", presence=True)
    if override is not None:
        return Path(override)
    return _choose(*_config_pair(), "config") / "config.toml"


def state_dir() -> Path:
    override = envcompat.get("STATE", presence=True)
    if override is not None:
        return Path(override)
    return _choose(*_state_pair(), "state")


def bumble_state_dir() -> Path:
    """The Mac backend's folder (keys, gates, firmware). Same rule as the probe's own copy in probe/util.py; one test
    pins the two to each other. Truthiness, not presence: an empty override means the default, as before."""
    override = envcompat.get("BUMBLE_STATE")
    if override:
        return Path(os.path.expanduser(override))
    return _choose(*_bumble_pair(), "Mac state")


def control_socket() -> Path:
    """The socket in the resolved runtime folder; when that has none, the other candidate's (a daemon started before a
    pull keeps its socket where it put it)."""
    first = runtime_dir() / "control.sock"
    if envcompat.get("RUNTIME", presence=True) is not None or first.exists():
        return first
    for folder in _runtime_pair():
        if folder is not None and (folder / "control.sock").exists():
            return folder / "control.sock"
    return first


def audio_rx_socket() -> Path:
    """Far-side audio out of the call: raw s16le, 16 kHz, mono."""
    return runtime_dir() / "audio-rx.sock"


def audio_tx_socket() -> Path:
    """Speech into the call: raw s16le, 16 kHz, mono."""
    return runtime_dir() / "audio-tx.sock"


def lock_file() -> Path:
    return runtime_dir() / LOCK_NAME


def lock_paths():
    """Every path a running daemon could hold, in the design's order. Nothing is created or opened here.
      <new folder>/sparephoned.lock   a new daemon in a fresh folder
      <old folder>/sparephoned.lock   a new daemon that resolved the old folder
      <old folder>/<earlier lock name>   a daemon started from code older than the rename
    Under a runtime override (tests) only that folder is probed, with both lock names. Without the legacy module only
    the first one exists."""
    override = envcompat.get("RUNTIME", presence=True)
    if override is not None:
        return [Path(override) / name for name in (LOCK_NAME, OLD_LOCK_NAME) if name]
    return default_lock_paths()


def default_lock_paths():
    """The three paths of a real install, whatever the environment says. `sparephone migrate` probes these as well:
    a stray SPAREPHONE_RUNTIME (left over from a demo) must not hide a live daemon from it."""
    new, old = _runtime_pair()
    if old is None:
        return [new / LOCK_NAME]
    return [new / LOCK_NAME, old / LOCK_NAME, old / OLD_LOCK_NAME]


def probe_lock(path):
    """('none', None) | ('free', None) | ('held', pid_text). Opens nothing it creates and keeps no lock."""
    import errno
    import fcntl
    try:
        fd = os.open(path, os.O_RDWR)
    except (FileNotFoundError, NotADirectoryError):
        return "none", None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise
            return "held", os.read(fd, 32).decode("ascii", "replace").strip()
        fcntl.flock(fd, fcntl.LOCK_UN)
        return "free", None
    finally:
        os.close(fd)


def held_locks(exclude=None, include_defaults=False):
    """[(path, pid_text)] for every lock path in lock_paths() (and, with include_defaults, default_lock_paths())
    that a live process holds, except `exclude`."""
    out = []
    candidates = list(lock_paths())
    if include_defaults:
        candidates += [p for p in default_lock_paths() if p not in candidates]
    for p in candidates:
        if exclude is not None and Path(p) == Path(exclude):
            continue
        state, pid = probe_lock(p)
        if state == "held":
            out.append((p, pid))
    return out


def call_state_file() -> Path:
    """What the crash guard needs: the owned call path and loaded module ids."""
    return runtime_dir() / "call-state.json"


def ensure_private_dir(path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def report() -> dict:
    """Where everything is, for `sparephone paths --json`, the doctor and the shell scripts. Creates nothing."""
    out = {}
    pairs = {"config": _config_pair(), "state": _state_pair(), "bumble_state": _bumble_pair()}
    legacy, both = [], []
    for kind, (new, old) in pairs.items():
        n, o = new.exists(), old is not None and old.exists()
        marked = n and (new / MARKER).exists()
        if o and not (n and marked):
            legacy.append(kind)
        if n and o and not marked:
            both.append(kind)
    out["config"] = str(config_file())
    out["state"] = str(state_dir())
    out["bumble_state"] = str(bumble_state_dir())
    new, old = _runtime_pair()
    out["runtime"] = str(runtime_dir() if envcompat.get("RUNTIME", presence=True) is not None
                         else (new if (old is None or new.exists() or not old.exists()) else old))
    if old is not None and new.exists() and old.exists():
        both.append("runtime")
    out["legacy_in_use"] = legacy
    out["both_exist"] = both
    out["lock_paths"] = [str(p) for p in lock_paths()]
    return out


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--get"] and len(argv) == 2:                          # one value, for shell scripts
        info = report()
        if argv[1] in info:
            print(info[argv[1]])
            return 0
    else:
        import argparse
        p = argparse.ArgumentParser(prog="sparephone paths", allow_abbrev=False,
                                    description="Print where the config, state and runtime folders are. Creates nothing.",
                                    epilog="examples:\n  sparephone paths\n  sparephone paths --json",
                                    formatter_class=argparse.RawDescriptionHelpFormatter)
        p.add_argument("--json", action="store_true", help="print the paths as JSON")
        p.parse_args(argv)                                                # -h exits 0; an unknown flag exits 2
    info = report()
    if "--json" in argv:
        print(json.dumps(info, indent=2))
    else:
        for key in ("config", "state", "bumble_state", "runtime"):
            print(f"{key:13} {info[key]}")
        if info["legacy_in_use"]:
            print("old folder names in use: " + ", ".join(info["legacy_in_use"]) + "  (run: sparephone migrate)")
        if info["both_exist"]:
            print("BOTH old and new folders exist: " + ", ".join(info["both_exist"]) + "  (run: sparephone migrate)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
