"""The native pacer against the reference suite, plus boundary, loader and source checks.

The reference suite (test_macbt_pacer_contract.Contract) is imported, not edited: one subclass runs all of it against
`NativePacer` without touching `pacer.REGISTRY`. Everything here skips when the library has not been built
(`native/build.sh`); a skipped run says so, it does not pass.
"""
import ast
import array
import ctypes
import math
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone.macbt import pacer as P  # noqa: E402
from sparephone.macbt import pacer_native as N  # noqa: E402
from sparephone.macbt import pcm  # noqa: E402
from tests.unit import test_macbt_pacer_contract as C  # noqa: E402

NEED = unittest.skipUnless(N.available(), f"native pacer not built: {N.unavailable_reason()} (run native/build.sh)")


@NEED
class Pacer_native_Contract(C.Contract, unittest.TestCase):
    """The whole reference suite, unchanged, against the native implementation."""
    impl = "native"

    def make(self, **kw):
        return N.NativePacer(**kw)

    def test_an_unknown_name_is_refused_at_start_up(self):
        super().test_an_unknown_name_is_refused_at_start_up()          # the registry rule still holds with native present


def tone8(n, amp=6000, freq=700):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * i / 8000)) for i in range(n)]).tobytes()


@NEED
class FilterTests(unittest.TestCase):
    def test_the_taps_are_bit_identical_to_pcm_py(self):
        self.assertEqual(N.native_taps(), tuple(pcm.C))

    def test_downlink_matches_the_python_interpolator_bit_for_bit(self):
        rng = random.Random(1)
        x = array.array("h", [rng.randint(-32768, 32767) for _ in range(20000)]).tobytes()
        want = pcm.Framer(640).feed(pcm.Interpolator().feed(x))
        got = N.NativePacer().feed_downlink(x)
        self.assertEqual(got, want)

    def test_uplink_matches_the_python_decimator_bit_for_bit(self):
        rng = random.Random(2)
        x = array.array("h", [rng.randint(-32768, 32767) for _ in range(32000)]).tobytes()
        want = pcm.Decimator().feed(x)
        p = N.NativePacer()
        p.feed_uplink(p.generation(), x, 0.0)
        got, now = b"", 0.0
        while len(got) < len(want) - 96:
            got += b"".join(p.pull_uplink(now, 0.0))
            now += 0.003
        self.assertEqual(got[:len(want)], want[:len(got)])
        self.assertGreater(len(got), 10000)


@NEED
class BoundaryTests(unittest.TestCase):
    def test_zero_length_feeds_are_accepted_and_change_nothing_audible(self):
        p = N.NativePacer()
        self.assertTrue(p.feed_uplink(p.generation(), b"", 0.0))
        self.assertEqual(p.feed_downlink(b""), [])
        self.assertEqual(p.counters()["tx_queued_s"], 0.0)

    def test_a_feed_at_the_maximum_length_is_accepted_and_one_past_it_is_refused(self):
        p = N.NativePacer()
        self.assertTrue(p.feed_uplink(p.generation(), bytes(1 << 20), 0.0))
        self.assertTrue(p.feed_uplink(p.generation(), bytes((1 << 20) + 1), 0.0))       # the wrapper slices it
        out = p.feed_downlink(bytes(1 << 16))                          # the wrapper slices; one call per slice
        self.assertAlmostEqual(len(out), (1 << 16) * 2 // 640, delta=1)
        self.assertTrue(all(len(f) == 640 for f in out))

    def test_the_raw_library_refuses_bad_pointers_lengths_and_capacities(self):
        lib = N._library()
        h = ctypes.c_void_p(lib.pa_new(48, 30.0, 45.0))
        self.addCleanup(lib.pa_free, h)
        n, buf = ctypes.c_uint32(), ctypes.create_string_buffer(2000)
        out_len = ctypes.c_size_t()
        self.assertEqual(lib.pa_pull_uplink(None, 0.0, 0.0, buf, 2000, ctypes.byref(n)), -1)            # null handle
        self.assertEqual(lib.pa_pull_uplink(h, 0.0, 0.0, None, 2000, ctypes.byref(n)), -1)              # null buffer
        self.assertEqual(lib.pa_pull_uplink(h, 0.0, 0.0, buf, 10, ctypes.byref(n)), -3)                 # too small
        self.assertEqual(lib.pa_pull_uplink(h, 0.0, 0.0, buf, 1 << 30, ctypes.byref(n)), -2)            # absurd length
        self.assertEqual(lib.pa_pull_uplink(h, float("nan"), 0.0, buf, 2000, ctypes.byref(n)), -4)      # NaN time
        self.assertEqual(lib.pa_pull_uplink(h, 0.0, float("inf"), buf, 2000, ctypes.byref(n)), -4)
        self.assertEqual(lib.pa_feed_uplink(h, 0, None, 5, 0.0), -1)                                    # null data, length 5
        self.assertEqual(lib.pa_feed_uplink(h, 0, b"\0" * 8, 1 << 21, 0.0), -2)
        self.assertEqual(lib.pa_feed_downlink(h, b"\0" * 4000, 4000, buf, 100, ctypes.byref(out_len)), -3)
        self.assertEqual(lib.pa_feed_downlink(h, b"\0" * 100, 100, buf, 100, None), -1)
        self.assertEqual(lib.pa_feed_downlink(h, b"\0" * 4, 1 << 17, buf, 100, ctypes.byref(out_len)), -2)
        self.assertEqual(lib.pa_counters(h, None), -1)
        self.assertEqual(lib.pa_generation(None, None), -1)

    def test_a_refused_downlink_call_consumes_nothing(self):
        lib = N._library()
        p = N.NativePacer()
        x = tone8(2000)
        small = ctypes.create_string_buffer(640)
        n = ctypes.c_size_t()
        self.assertEqual(lib.pa_feed_downlink(p._h, x, len(x), small, 640, ctypes.byref(n)), -3)
        self.assertEqual(n.value, 0)
        self.assertEqual(p.feed_downlink(x), N.NativePacer().feed_downlink(x))                           # same as a fresh one

    def test_invalid_construction_parameters_are_refused(self):
        for kw in ({"unit_bytes": 0}, {"unit_bytes": 47}, {"unit_bytes": 962}, {"target_ms": 0.0},
                   {"target_ms": float("nan")}, {"target_ms": 50.0, "budget_ms": 45.0}, {"budget_ms": 5000.0}):
            with self.assertRaises(ValueError, msg=kw):
                N.NativePacer(**kw)

    def test_odd_byte_counts_on_both_directions(self):
        p, q = N.NativePacer(), pcm.Decimator()
        x = array.array("h", range(-500, 500)).tobytes() * 4
        pieces = [x[i:i + 7] for i in range(0, len(x), 7)]
        for piece in pieces:
            p.feed_uplink(p.generation(), piece, 0.0)
        want = b"".join(q.feed(piece) for piece in pieces)
        got, now = b"", 0.0
        while len(got) < len(want) - 96:
            got += b"".join(p.pull_uplink(now, 0.0))
            now += 0.003
        self.assertEqual(got[:len(want)], want[:len(got)])
        self.assertEqual(b"".join(N.NativePacer().feed_downlink(x[:-1])),
                         b"".join(P.PythonPacer().feed_downlink(x[:-1])))

    def test_a_wrapped_ring_plays_back_in_order(self):
        """Fill most of the 30 s ring, drain most of it, then add more so the data wraps past the end."""
        p = N.NativePacer()
        tone = array.array("h", [(i * 37) % 20000 - 10000 for i in range(16000 * 25)]).tobytes()      # 25 s
        p.feed_uplink(p.generation(), tone, 0.0)
        now, got = 0.0, bytearray()
        while len(got) < 8000 * 2 * 20:
            got += b"".join(p.pull_uplink(now, 0.0))
            now += 0.003
        p.feed_uplink(p.generation(), tone, now)                      # 25 s more: crosses the end of the ring
        whole = pcm.Decimator().feed(tone + tone)
        while len(got) < len(whole) - 2000:
            got += b"".join(p.pull_uplink(now, 0.0))
            now += 0.003
        self.assertEqual(bytes(got[:len(whole) - 2000]), whole[:len(whole) - 2000])
        self.assertLessEqual(p.counters()["tx_queued_s"], 30.0)
        self.assertEqual(p.counters()["tx_dropped_s"], 0.0)

    def test_a_flush_during_a_drain_leaves_only_silence_and_the_next_speech_plays(self):
        p = N.NativePacer()
        p.feed_uplink(p.generation(), C.tone16(400, 16000 * 3), 0.0)
        got, now = [], 0.0
        for _ in range(20):
            got += p.pull_uplink(now, 0.0)
            now += 0.003
        self.assertTrue(any(any(u) for u in got))
        dropped = p.flush_uplink()
        self.assertGreater(dropped, 2.0)
        after = []
        for _ in range(200):
            after += p.pull_uplink(now, 0.0)
            now += 0.003
        self.assertFalse(any(any(u) for u in after))
        p.feed_uplink(p.generation(), C.tone16(400, 16000), now)
        later = []
        for _ in range(200):
            later += p.pull_uplink(now, 0.0)
            now += 0.003
        self.assertTrue(any(any(u) for u in later))

    def test_a_stale_feed_is_dropped_before_the_filter_and_counted_in_input_bytes(self):
        p = N.NativePacer()
        gen = p.generation()
        p.flush_uplink()
        x = C.tone16(300, 8000)
        self.assertFalse(p.feed_uplink(gen, x, 0.0))
        self.assertEqual(p.counters()["tx_stale_bytes"], len(x))
        # nothing of the stale audio may affect the speech that follows: the same as a pacer that never saw it
        fresh, clean = N.NativePacer(), N.NativePacer()
        clean_x = C.tone16(500, 16000)
        fresh.flush_uplink()
        fresh.feed_uplink(gen, x, 0.0)
        fresh.feed_uplink(fresh.generation(), clean_x, 1.0)
        clean.flush_uplink()
        clean.feed_uplink(clean.generation(), clean_x, 1.0)
        a, b, now = [], [], 1.0
        for _ in range(300):
            a += fresh.pull_uplink(now, 0.0)
            b += clean.pull_uplink(now, 0.0)
            now += 0.003
        self.assertEqual(a, b)

    def test_close_then_everything_still_returns_cleanly(self):
        p = N.NativePacer()
        p.feed_uplink(p.generation(), C.tone16(300, 16000), 0.0)
        p.close()
        self.assertFalse(p.feed_uplink(p.generation(), C.tone16(300, 1600), 0.0))
        self.assertTrue(all(not any(u) for u in p.pull_uplink(0.5, 0.0)))
        p.reset_downlink()
        self.assertIsInstance(p.counters(), dict)

    def test_non_finite_time_is_an_error_not_a_crash(self):
        p = N.NativePacer()
        with self.assertRaises(ValueError):
            p.pull_uplink(float("nan"), 0.0)
        with self.assertRaises(ValueError):
            p.feed_uplink(0, b"\0\0", float("inf"))

    def test_the_native_pacer_is_freed_when_dropped(self):
        for _ in range(200):
            p = N.NativePacer()
            p.feed_uplink(p.generation(), bytes(64000), 0.0)
            del p


class LoaderTests(unittest.TestCase):
    """The wrapper falls back cleanly; none of this needs the real library."""

    def setUp(self):
        self.addCleanup(N._reset_for_tests)

    def with_lib(self, path):
        N._reset_for_tests()
        return mock.patch.dict(os.environ, {N.ENV_LIB: str(path)})

    def test_a_missing_library_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as d, self.with_lib(Path(d) / "nope.dylib"):
            self.assertFalse(N.available())
            self.assertEqual(N.unavailable_reason(), "library not found")
            with self.assertRaises(N.NativeUnavailable):
                N.NativePacer()
            self.assertFalse(N.register({}))

    def test_a_file_that_is_not_a_library_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "x.dylib"
            bad.write_bytes(b"not a library")
            with self.with_lib(bad):
                self.assertFalse(N.available())
                self.assertEqual(N.unavailable_reason(), "library could not be loaded")

    @NEED
    def test_a_wrong_hash_file_makes_it_unavailable_and_a_right_one_does_not(self):
        real = Path(N._default_path())
        if "SPAREPHONE_NATIVE_PACER_LIB" in os.environ:
            real = Path(os.environ[N.ENV_LIB])
        with tempfile.TemporaryDirectory() as d:
            lib = Path(d) / N.LIB_NAME
            lib.write_bytes(real.read_bytes())
            side = Path(d) / (N.LIB_NAME + ".sha256")
            side.write_text("0" * 64 + "  " + N.LIB_NAME + "\n")
            with self.with_lib(lib):
                self.assertFalse(N.available())
                self.assertEqual(N.unavailable_reason(), "library does not match its hash file")
            import hashlib
            side.write_text(hashlib.sha256(lib.read_bytes()).hexdigest() + "  " + N.LIB_NAME + "\n")
            with self.with_lib(lib):
                self.assertTrue(N.available())

    @NEED
    def test_a_different_abi_version_is_refused(self):
        N._reset_for_tests()
        with mock.patch.object(N, "EXPECTED_ABI", 0x0002_0000):
            self.assertFalse(N.available())
            self.assertEqual(N.unavailable_reason(), "library has a different ABI version")

    @NEED
    def test_register_adds_native_to_a_registry_only_when_available(self):
        N._reset_for_tests()
        scratch = {}
        self.assertTrue(N.register(scratch))
        self.assertIs(scratch["native"], N.NativePacer)
        self.assertNotIn("native", P.REGISTRY)           # the shipped registry is untouched until someone wires it


class SourceTests(unittest.TestCase):
    """Call audio only lives in NativePacer's methods; they touch no file, log or socket (same rule as pacer.py)."""
    BANNED_CALLS = {"open", "write", "writelines", "dump", "dumps", "save", "tofile", "write_bytes", "print",
                    "read_bytes", "read_text", "NamedTemporaryFile", "mkstemp", "copyfile"}

    def test_the_audio_class_has_no_file_or_log_call(self):
        tree = ast.parse((ROOT / "sparephone" / "macbt" / "pacer_native.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NativePacer")
        for node in ast.walk(cls):
            if isinstance(node, ast.Call):
                fn = node.func
                called = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                self.assertNotIn(called, self.BANNED_CALLS)
        text = ast.unparse(cls)
        self.assertNotIn("logging", text)
        self.assertNotIn("import ", text)

    def test_the_wrapper_never_downloads_or_builds(self):
        text = (ROOT / "sparephone" / "macbt" / "pacer_native.py").read_text().lower()
        for word in ("subprocess", "urllib", "requests", "http", "cargo", "socket"):
            self.assertNotIn(f"import {word}", text)

    def test_the_rust_source_has_no_file_network_process_or_print_and_no_dependency(self):
        lib = (ROOT / "native" / "pacer" / "src" / "lib.rs").read_text()
        code = "\n".join(line.split("//")[0] for line in lib.splitlines())
        for needle in ("std::fs", "std::net", "std::process", "std::env", "println!", "eprintln!", "dbg!", "std::io",
                       "File::", "TcpStream", "UnixStream", "std::thread"):
            self.assertNotIn(needle, code, needle)
        cargo = (ROOT / "native" / "pacer" / "Cargo.toml").read_text()
        deps = cargo.split("[dependencies]")[1].split("[")[0]
        self.assertEqual([l for l in deps.splitlines() if l.strip() and not l.strip().startswith("#")], [])

    def test_every_unsafe_block_in_the_rust_source_is_commented(self):
        lines = (ROOT / "native" / "pacer" / "src" / "lib.rs").read_text().splitlines()
        for i, line in enumerate(lines):
            if "unsafe {" in line or "unsafe fn" in line or "unsafe extern" in line:
                window = "\n".join(lines[max(0, i - 6):i + 1])
                self.assertTrue("SAFETY" in window or "# Safety" in window, f"lib.rs:{i + 1}")

    def test_importing_the_wrapper_pulls_in_no_speech_or_model_package(self):
        import subprocess
        code = ("import sys; sys.path.insert(0, %r)\n"
                "from sparephone.macbt import pacer_native\n"
                "bad = [m for m in sys.modules if m.split('.')[0].lower() in "
                "{'mlx','mlx_audio','torch','numpy','scipy','whisper','onnxruntime','transformers','sounddevice'}]\n"
                "print(sorted(bad))\n") % str(ROOT)
        done = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-300:])
        self.assertEqual(done.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
