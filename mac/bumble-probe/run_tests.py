#!/usr/bin/env python3
"""Run the whole suite with the venv interpreter, guarded by a before/after git status comparison.

    .venv/bin/python -B run_tests.py

The tests never open USB, and write only to temporary directories. If the worktree status, vendor/ or .venv/
change while they run, this exits nonzero even when every test passed.
"""
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def fingerprint(root):
    """Stat-based fingerprint of a tree that git status cannot see (it is git-ignored): vendor/ and .venv/."""
    root = Path(root)
    if not root.exists():
        return None
    rows = []
    for path in sorted(root.rglob("*")):
        if "__pycache__" in path.parts:
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        rows.append((str(path.relative_to(root)), info.st_size, info.st_mtime_ns))
    return hash(tuple(rows)), len(rows)


def ignored_trees():
    return {name: fingerprint(HERE / name) for name in ("vendor", ".venv")}


def porcelain():
    done = subprocess.run(
        ["git", "-C", str(HERE), "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True
    )
    return None if done.returncode != 0 else done.stdout


def main():
    before = porcelain()
    ignored_before = ignored_trees()
    suite = unittest.defaultTestLoader.discover(str(HERE / "tests"), top_level_dir=str(HERE))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    after = porcelain()
    ignored_after = ignored_trees()
    if ignored_before != ignored_after:
        print("GUARD BREACH: vendor/ or .venv/ changed while the tests ran (git status cannot see these)")
        return 2
    if before is None:
        print("note: not inside a git worktree; status guard skipped")
    elif before != after:
        print("GUARD BREACH: git status changed while the tests ran")
        old, new = set(before.splitlines()), set(after.splitlines())
        for line in sorted(new - old):
            print("  appeared:", line)
        for line in sorted(old - new):
            print("  vanished:", line)
        return 2
    else:
        print("status guard: worktree unchanged by the test run")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
