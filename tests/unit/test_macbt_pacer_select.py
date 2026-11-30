"""Selecting the pacer: one setting, default OFF (python), and a native request that cannot be honored falls back to
Python with one fixed log line, a count and a status report (design: the internal project notes (not published))."""
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pacer as P  # noqa: E402
from sparephone.macbt import pacer_native as N  # noqa: E402


class SelectBase(unittest.TestCase):
    def setUp(self):
        self._registry = dict(P.REGISTRY)
        self._status = dict(P._status)
        self._logged = P._logged_fallback
        self._env = os.environ.get(N.ENV_LIB)
        P.REGISTRY.pop("native", None)
        P._status.update(requested="python", active="python", fallbacks=0, reason="")
        P._logged_fallback = False
        N._reset_for_tests()

    def tearDown(self):
        P.REGISTRY.clear()
        P.REGISTRY.update(self._registry)
        P._status.clear()
        P._status.update(self._status)
        P._logged_fallback = self._logged
        if self._env is None:
            os.environ.pop(N.ENV_LIB, None)
        else:
            os.environ[N.ENV_LIB] = self._env
        N._reset_for_tests()

    def point_at(self, path):
        os.environ[N.ENV_LIB] = str(path)
        N._reset_for_tests()


class FallbackTests(SelectBase):
    def test_python_is_the_default_and_native_is_never_loaded_for_it(self):
        code = ("import sys; sys.path.insert(0, %r)\nfrom sparephone.macbt import pacer\n"
                "print(pacer.resolve('python'), 'sparephone.macbt.pacer_native' in sys.modules)\n") % str(ROOT)
        done = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.split(), ["python", "False"], done.stderr[-300:])

    def test_a_missing_library_falls_back_logs_once_counts_and_reports(self):
        self.point_at(Path(tempfile.gettempdir()) / "no-such-sparephone-pacer.dylib")
        with self.assertLogs("sparephone.macbt", "WARNING") as cm:
            self.assertEqual(P.resolve("native"), "python")
            self.assertEqual(P.resolve("native"), "python")             # a second request: counted, not logged again
        self.assertEqual(len(cm.output), 1)
        self.assertIn("library not found", cm.output[0])
        st = P.status()
        self.assertEqual((st["requested"], st["active"], st["fallbacks"]), ("native", "python", 2))
        self.assertEqual(st["reason"], "library not found")
        self.assertIsInstance(P.make(P.resolve("native")), P.PythonPacer)

    def test_a_library_that_does_not_match_its_hash_file_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / N.LIB_NAME
            lib.write_bytes(b"not a library")
            lib.with_name(lib.name + ".sha256").write_text("0" * 64 + "  x\n")
            self.point_at(lib)
            with self.assertLogs("sparephone.macbt", "WARNING"):
                self.assertEqual(P.resolve("native"), "python")
            self.assertEqual(P.status()["reason"], "library does not match its hash file")

    def test_a_library_that_will_not_load_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / N.LIB_NAME
            lib.write_bytes(b"not a library")
            self.point_at(lib)
            with self.assertLogs("sparephone.macbt", "WARNING"):
                self.assertEqual(P.resolve("native"), "python")
            self.assertEqual(P.status()["reason"], "library could not be loaded")

    def test_make_asked_for_native_directly_raises_when_it_cannot_be_used(self):
        self.point_at(Path(tempfile.gettempdir()) / "no-such-sparephone-pacer.dylib")
        with self.assertRaises(ValueError):
            P.make("native")

    def test_an_unknown_name_still_fails_at_start_up(self):
        with self.assertRaises(ValueError):
            P.resolve("no-such-pacer")

    def test_the_log_line_names_no_path_and_no_audio(self):
        self.point_at(Path(tempfile.gettempdir()) / "secret-looking-name.dylib")
        with self.assertLogs("sparephone.macbt", "WARNING") as cm:
            P.resolve("native")
        self.assertNotIn("secret-looking-name", cm.output[0])
        self.assertNotIn("secret-looking-name", repr(P.status()))


@unittest.skipUnless(N.available(), f"native pacer not built: {N.unavailable_reason()} (run native/build.sh)")
class NativeSelectedTests(SelectBase):
    def test_a_usable_library_is_selected_and_reported(self):
        N._reset_for_tests()
        os.environ.pop(N.ENV_LIB, None) if self._env is None else None
        self.assertEqual(P.resolve("native"), "native")
        self.assertEqual(P.status(), {"requested": "native", "active": "native", "fallbacks": 0, "reason": ""})
        self.assertEqual(P.make("native").name, "native")


class HandlerWiringTests(SelectBase):
    def test_the_sco_handler_resolves_the_name_once_and_reports_it_in_the_audio_status(self):
        from sparephone.macbt import sco
        self.point_at(Path(tempfile.gettempdir()) / "no-such-sparephone-pacer.dylib")
        with self.assertLogs("sparephone.macbt", "WARNING"):
            handler = sco.ScoHandler(pacer_name="native")
        self.assertEqual(handler._pacer_name, "python")
        audio = handler.status()["audio"]
        self.assertEqual(audio["pacer"]["active"], "python")
        self.assertEqual(audio["pacer"]["fallbacks"], 1)
        self.assertEqual(audio["pacer"]["requested"], "native")


if __name__ == "__main__":
    unittest.main()
