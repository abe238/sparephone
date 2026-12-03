"""bin/sparephone is the one entry point; the old command names are shims that say so on stderr and still work."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import earlier_names as E  # noqa: E402
SUBCOMMANDS = ("setup", "doctor", "status", "test-call", "web", "page", "talk", "demo", "voice", "voicemail", "mcp", "call", "answer", "hangup", "keys",
               "text", "texts", "wait", "start", "stop", "config", "mac", "paths", "audio")


def clean_env(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SPAREPHONE_", E.ENV_PREFIX))}
    env.update(HOME=home, XDG_RUNTIME_DIR=str(Path(home) / "run"), PYTHONDONTWRITEBYTECODE="1")
    env.update(extra)
    return env


class TestEntryPoint(unittest.TestCase):
    def test_help_lists_every_subcommand(self):
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([str(ROOT / "bin" / "sparephone"), "--help"], capture_output=True, text=True,
                                  env=clean_env(home), cwd=ROOT, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            for word in SUBCOMMANDS:
                self.assertRegex(done.stdout, rf"\b{word}\b", word)
            self.assertNotRegex(done.stdout.lower(), r"agent[-_ ]?phone")

    def test_paths_json_creates_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([str(ROOT / "bin" / "sparephone"), "paths", "--json"], capture_output=True, text=True,
                                  env=clean_env(home), cwd=ROOT, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            info = json.loads(done.stdout)
            self.assertTrue(info["config"].endswith(".config/sparephone/config.toml"))
            self.assertEqual(sorted(os.listdir(home)), [])

    def test_the_new_executables_exist(self):
        for name in ("sparephoned", "sparephone-guard", "sparephone-audio-watch"):
            self.assertTrue(os.access(ROOT / "bin" / name, os.X_OK), name)

    def test_demo_prints_only_simulated_lines_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([str(ROOT / "bin" / "sparephone"), "demo", "--fast"], capture_output=True, text=True,
                                  env=clean_env(home), cwd=ROOT, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            lines = [ln for ln in done.stdout.splitlines() if ln.strip()]
            self.assertTrue(lines)
            self.assertEqual([ln for ln in lines if not ln.startswith("[SIMULATED]")], [])


class TestLauncherPrefersTheCheckoutVenv(unittest.TestCase):
    """bin/sparephone uses <checkout>/.venv/bin/python when it is an executable file, so packages installed there
    (the Linux speech engine) are importable. A copy of the launcher in a temp checkout, with a fake interpreter."""

    def checkout(self, tmp, executable):
        (Path(tmp) / "bin").mkdir()
        shutil.copy(ROOT / "bin" / "sparephone", Path(tmp) / "bin" / "sparephone")
        venv = Path(tmp) / ".venv" / "bin"
        venv.mkdir(parents=True)
        log = Path(tmp) / "used.log"
        fake = venv / "python"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0\n')
        fake.chmod(0o755 if executable else 0o644)
        return log

    def run_launcher(self, tmp):
        return subprocess.run([str(Path(tmp) / "bin" / "sparephone"), "page", "--check-speech"], capture_output=True,
                              text=True, env=clean_env(tmp), timeout=60)

    def test_an_executable_checkout_venv_is_the_interpreter_and_nothing_extra_is_printed(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = self.checkout(tmp, True)
            done = self.run_launcher(tmp)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
            self.assertIn("-m sparephone.cli page --check-speech", log.read_text())

    def test_a_venv_python_that_is_not_executable_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = self.checkout(tmp, False)
            self.run_launcher(tmp)                       # falls through to a system Python (it cannot import here)
            self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
