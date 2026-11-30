#!/usr/bin/env python3
"""Run the Mac backend tests with the probe's interpreter, guarded by a before/after status comparison.

    mac/bumble-probe/.venv/bin/python -B tests/mac/run.py [test_loop test_lifecycle ...]

No argument runs every test_*.py here. The tests never open USB (the guards are installed with USB blocked),
never run armed, and write only to temporary directories. Test files are loaded by path, never as a
`tests.mac` package: mac/bumble-probe/tests/__init__.py would shadow it.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PROBE = ROOT / "mac" / "bumble-probe"
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(HERE))


from loadskip import NOTICE  # noqa: E402  (after the sys.path insert above)


def fingerprint(root):
    """Stat-based fingerprint of a git-ignored tree (vendor/, .venv/)."""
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
    return {name: fingerprint(PROBE / name) for name in ("vendor", ".venv")}


def porcelain():
    done = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=all"],
                          capture_output=True, text=True)
    return None if done.returncode != 0 else done.stdout


def load_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


def not_run_under_load(result):
    """One 'NOT RUN under load: <test id>' line per test skipped by loadskip.skip_if_loaded."""
    return ["%s: %s" % (NOTICE, case.id()) for case, reason in result.skipped if reason.startswith(NOTICE)]


def main(argv):
    from sparephone.macbt import runtime

    runtime.assert_not_armed_in_environment()
    runtime.add_probe_path()
    runtime.block_usb_for_tests()
    runtime.TEST_ONLY = True
    # The audio sockets bind in the runtime directory: never the real one, whatever a test builds.
    scratch = tempfile.TemporaryDirectory(prefix="sparephone-tests-")
    os.environ["SPAREPHONE_RUNTIME"] = scratch.name
    names = argv or sorted(p.stem for p in HERE.glob("test_*.py"))
    before, ignored_before = porcelain(), ignored_trees()
    suite = unittest.TestSuite()
    for name in names:
        suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(load_module(HERE / f"{name}.py")))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    for line in not_run_under_load(result):
        print(line)
    after, ignored_after = porcelain(), ignored_trees()
    if ignored_before != ignored_after:
        print("GUARD BREACH: vendor/ or .venv/ changed while the tests ran")
        return 2
    if before is None:
        print("note: not inside a git worktree; status guard skipped")
    elif before != after:
        print("GUARD BREACH: git status changed while the tests ran")
        for line in sorted(set(after.splitlines()) - set(before.splitlines())):
            print("  appeared:", line)
        for line in sorted(set(before.splitlines()) - set(after.splitlines())):
            print("  vanished:", line)
        return 2
    else:
        print("status guard: worktree unchanged by the test run")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
