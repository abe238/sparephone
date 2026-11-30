"""The pip package: `sparephone --version` and the wheel's file list. The wheel is built into a temp dir from a COPY of the
files the build reads, so nothing is written into the tree. Skipped, with the reason, when the build tool is absent."""
import importlib.util
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import sparephone                      # noqa: E402
from sparephone import cli             # noqa: E402


class VersionTests(unittest.TestCase):
    def test_version_flag_prints_the_one_version(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--version"]), 0)
        self.assertEqual(out.getvalue().strip(), f"sparephone {sparephone.__version__}")

    def test_mcp_server_reports_the_same_version(self):
        from sparephone import mcp_server
        self.assertEqual(mcp_server.SERVER_INFO["version"], sparephone.__version__)

    def test_checkout_only_commands_say_what_to_run_when_installed(self):
        saved = cli.in_checkout
        cli.in_checkout = lambda: False
        try:
            for cmd in cli.CHECKOUT_ONLY:
                err = io.StringIO()
                with unittest.mock.patch("sys.stderr", err):
                    self.assertEqual(cli.main([cmd]), 2, cmd)
                self.assertIn("Clone the source tree", err.getvalue())
                self.assertIn(f"bin/sparephone {cmd}", err.getvalue())
        finally:
            cli.in_checkout = saved


class ServiceVersionTests(unittest.TestCase):
    """service._version(): the commit in a checkout (has .git), the package version when installed (no .git)."""

    def _version(self, has_git, commit="abc1234\n"):
        from sparephone import service
        real = service.os.path.exists
        fake_run = unittest.mock.Mock(return_value=unittest.mock.Mock(stdout=commit))
        with unittest.mock.patch.object(service.os.path, "exists",
                                        lambda p: has_git if str(p).endswith(".git") else real(p)), \
                unittest.mock.patch("subprocess.run", fake_run):
            return service._version(), fake_run

    def test_checkout_with_git_reports_the_commit_as_before(self):
        value, run = self._version(True)
        self.assertEqual(value, "abc1234")
        run.assert_called_once()

    def test_no_git_folder_reports_the_package_version_and_runs_no_git(self):
        value, run = self._version(False)
        self.assertEqual(value, sparephone.__version__)
        run.assert_not_called()


def _can_build():
    if importlib.util.find_spec("build") is None:
        return "the `build` package is not installed"
    try:
        import setuptools
        if int(setuptools.__version__.split(".")[0]) < 77:
            return "setuptools >= 77 is not installed (the build runs without network isolation)"
    except ImportError:
        return "setuptools is not installed"
    return None


@unittest.skipIf(_can_build(), _can_build() or "")
class WheelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="sp-wheel-")
        src = Path(cls.tmp) / "src"
        src.mkdir()
        for name in ("pyproject.toml", "README.md", "LICENSE", "NOTICE"):
            shutil.copy(ROOT / name, src / name)
        shutil.copytree(ROOT / "sparephone", src / "sparephone", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        out = Path(cls.tmp) / "out"
        r = subprocess.run([sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(out), str(src)],
                           capture_output=True, text=True, timeout=300)
        if r.returncode:
            raise AssertionError("wheel build failed:\n" + r.stdout[-2000:] + r.stderr[-2000:])
        cls.wheel = next(out.glob("sparephone-*.whl"))
        cls.zip = zipfile.ZipFile(cls.wheel)
        cls.names = cls.zip.namelist()

    @classmethod
    def tearDownClass(cls):
        cls.zip.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_name_and_version_come_from_the_package(self):
        self.assertEqual(self.wheel.name, f"sparephone-{sparephone.__version__}-py3-none-any.whl")

    def test_only_the_package_and_its_metadata_ship(self):
        for n in self.names:
            self.assertTrue(n.startswith(("sparephone/", f"sparephone-{sparephone.__version__}.dist-info/")), n)

    def test_nothing_that_must_stay_out_is_in(self):
        banned = ("tests/", "vendor", "design", ".venv", "site/", "mac/", "bin/", "systemd/", "docs/", "__pycache__", ".pyc")
        for n in self.names:
            for b in banned:
                self.assertNotIn(b, n, n)

    def test_runtime_data_and_licenses_ship(self):
        self.assertIn("sparephone/statuspage.html", self.names)
        for m in ("stt_whisper", "stt_whisper_fetch", "stt_vosk"):
            self.assertIn(f"sparephone/voice/{m}.py", self.names)
        meta = f"sparephone-{sparephone.__version__}.dist-info/"
        self.assertIn(meta + "licenses/LICENSE", self.names)
        self.assertIn(meta + "licenses/NOTICE", self.names)

    def test_entry_points_and_core_has_no_dependencies(self):
        meta = f"sparephone-{sparephone.__version__}.dist-info/"
        entry = self.zip.read(meta + "entry_points.txt").decode()
        self.assertIn("sparephone = sparephone.cli:main", entry)
        self.assertIn("sparephone-mcp = sparephone.mcp_server:main", entry)
        metadata = self.zip.read(meta + "METADATA").decode()
        self.assertIn("Requires-Dist: faster-whisper; extra == \"whisper\"", metadata)
        for line in metadata.splitlines():
            if line.startswith("Requires-Dist:"):
                self.assertIn("extra ==", line, "the base install must have no dependency: " + line)


BUILD_SCRIPT = ROOT / "tools" / "build-public-dist.py"      # private: it reads the legacy manifest, so a public copy has none


@unittest.skipIf(_can_build() or not BUILD_SCRIPT.exists(),
                 _can_build() or "tools/build-public-dist.py is not in this copy")
class PublicDistTests(unittest.TestCase):
    """The package that is published is built from the PUBLIC tree: no legacy folder, no earlier name anywhere in the
    wheel or the sdist (contents or file names, PKG-INFO, RECORD, entry_points and SOURCES.txt included)."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("build_public_dist", BUILD_SCRIPT)
        cls.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.script)
        cls.tmp = tempfile.mkdtemp(prefix="sp-public-dist-")
        messages = []
        cls.code, cls.files = cls.script.build(sys.executable, Path(cls.tmp) / "out", ref=None, isolation=False,
                                               log=messages.append)
        cls.messages = messages
        cls.wheel = next((f for f in cls.files if f.suffix == ".whl"), None)
        cls.sdist = next((f for f in cls.files if f.name.endswith(".tar.gz")), None)
        cls.unpacked = Path(cls.tmp) / "wheel"
        if cls.wheel:
            with zipfile.ZipFile(cls.wheel) as z:
                z.extractall(cls.unpacked)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_the_build_script_passed_its_own_checks(self):
        self.assertEqual(self.code, 0, "\n".join(self.messages))
        self.assertEqual(len(self.files), 2)

    def test_zero_old_name_hits_in_the_built_files_again_by_this_test(self):
        work = Path(self.tmp) / "again"
        work.mkdir()
        self.assertEqual(self.script.unpack_and_check(self.files, work), [])

    def test_the_wheel_has_no_legacy_folder_and_the_sdist_has_none_either(self):
        with zipfile.ZipFile(self.wheel) as z:
            self.assertFalse([n for n in z.namelist() if "/legacy/" in n or n.endswith("_legacy.sh")], z.namelist())
            self.assertIn("sparephone/_legacy_hook.py", z.namelist())       # the guard that makes the folder optional
        import tarfile
        with tarfile.open(self.sdist) as t:
            self.assertFalse([n for n in t.getnames() if "/legacy/" in n or n.endswith("_legacy.sh")], t.getnames())

    def run_installed(self, *args):
        """The wheel's files, run from another folder: nothing of this checkout is on the path."""
        import os
        env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(self.unpacked), "HOME": self.tmp, "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); from sparephone.cli import main; "
                               "sys.exit(main(sys.argv[1:]))" % str(self.unpacked), *args],
                              cwd=self.tmp, env=env, capture_output=True, text=True, timeout=120)

    def test_migrate_says_there_is_no_upgrade_support_and_fails_without_a_traceback(self):
        done = self.run_installed("migrate")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(len(done.stderr.strip().splitlines()), 1, done.stderr)
        self.assertIn("no upgrade support in this copy", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_version_works_from_the_built_files(self):
        done = self.run_installed("--version")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), f"sparephone {sparephone.__version__}")


if __name__ == "__main__":
    unittest.main()
