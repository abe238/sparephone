"""`voice --fetch-ultra`: pinned manifest, verified download into a temp folder from a fake server, resume, refusals.
No real network and no real model: the opener is a fake; every write goes to a temp dir."""
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone.voice import cli, engines, ultra_fetch, ultra_manifest  # noqa: E402

CONTENT = {f"{p}/{n}": (p + n).encode() * 3
           for p in engines.ULTRA_MODEL_PARTS for n in ("coremldata.bin", "weights/weight.bin")}
CONTENT["parakeet_vocab.json"] = b"{}" * 5
FILES = tuple((p, len(b), hashlib.sha256(b).hexdigest()) for p, b in sorted(CONTENT.items()))
URL_PREFIX = f"https://huggingface.co/{ultra_manifest.REPO}/resolve/{ultra_manifest.COMMIT}/"


class FakeOpener:
    def __init__(self, content=None):
        self.content = dict(CONTENT if content is None else content)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        assert url.startswith(URL_PREFIX), url
        return io.BytesIO(self.content[url[len(URL_PREFIX):]])


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)
        self.dest = self.tmp / "parakeet-ultra"
        self.cfg = SimpleNamespace(ultra_model=str(self.dest))
        for target, value in (("FILES", FILES), ("TOTAL_BYTES", sum(f[1] for f in FILES))):
            p = mock.patch.object(ultra_manifest, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.lines = []

    def fetch(self, opener=None, **kw):
        kw.setdefault("system", "Darwin")
        kw.setdefault("machine", "arm64")
        kw.setdefault("free_bytes", lambda _p: 1 << 40)
        return ultra_fetch.fetch_ultra(self.cfg, opener=opener or FakeOpener(), out=self.lines.append, **kw)


class TestFetch(Base):
    def test_complete_fetch_passes_the_engines_own_check_and_marker_is_exact(self):
        self.fetch()
        self.assertTrue(engines.ultra_model_complete(self.dest))
        self.assertEqual((self.dest / engines.ULTRA_MODEL_MARKER).read_bytes(), ultra_manifest.COMMIT.encode())
        for rel, b in CONTENT.items():
            self.assertEqual((self.dest / rel).read_bytes(), b)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["parakeet-ultra"])      # no temp file left behind

    def test_first_line_names_source_commit_size_license_and_that_weights_are_not_sparephone(self):
        self.fetch()
        first = self.lines[0]
        for word in (ultra_manifest.REPO, ultra_manifest.COMMIT, "MB", "CC BY 4.0", "not part of sparephone"):
            self.assertIn(word, first)
        self.assertEqual(len([l for l in self.lines if l.startswith("[")]), len(FILES))

    def test_urls_are_https_and_pinned_to_the_commit(self):
        op = FakeOpener()
        self.fetch(op)
        self.assertEqual(len(op.urls), len(FILES))
        for u in op.urls:
            self.assertTrue(u.startswith(URL_PREFIX), u)
        self.assertNotIn("/main/", "".join(op.urls))

    def test_marker_is_written_last(self):
        seen = []
        real = ultra_fetch._write_atomic

        def spy(tmp, final, data):
            seen.append(sorted(str(p.relative_to(self.dest)) for p in self.dest.rglob("*") if p.is_file()))
            return real(tmp, final, data)

        with mock.patch.object(ultra_fetch, "_write_atomic", spy):
            self.fetch()
        self.assertEqual(seen, [sorted(CONTENT)])                  # every model file was in place, marker not yet

    def test_wrong_hash_fails_naming_the_file_and_leaves_no_marker_or_partial(self):
        bad = dict(CONTENT)
        victim = FILES[3][0]
        bad[victim] = b"X" * len(CONTENT[victim])               # right size, wrong bytes
        with self.assertRaises(engines.Unavailable) as cm:
            self.fetch(FakeOpener(bad))
        self.assertIn(victim, str(cm.exception))
        self.assertFalse((self.dest / engines.ULTRA_MODEL_MARKER).exists())
        self.assertFalse((self.dest / victim).exists())
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["parakeet-ultra"])
        self.assertFalse(engines.ultra_model_complete(self.dest))

    def test_wrong_size_fails_both_short_and_long(self):
        for payload in (CONTENT[FILES[0][0]][:-1], CONTENT[FILES[0][0]] + b"x"):
            with self.assertRaises(engines.Unavailable) as cm:
                self.fetch(FakeOpener({**CONTENT, FILES[0][0]: payload}))
            self.assertIn(FILES[0][0], str(cm.exception))
            self.assertFalse((self.dest / FILES[0][0]).exists())

    def test_network_error_is_a_plain_line_and_keeps_earlier_files(self):
        op = FakeOpener()

        def flaky(url):
            if len(op.urls) == 3:
                raise OSError("down")
            return op(url)

        with self.assertRaises(engines.Unavailable) as cm:
            self.fetch(flaky)
        self.assertIn("run  voice --fetch-ultra  again", str(cm.exception))
        self.assertTrue((self.dest / FILES[0][0]).is_file())
        self.assertFalse((self.dest / engines.ULTRA_MODEL_MARKER).exists())

    def test_resume_skips_good_files_and_refetches_bad_ones(self):
        self.fetch()
        (self.dest / engines.ULTRA_MODEL_MARKER).unlink()
        (self.dest / FILES[2][0]).write_bytes(b"corrupt")
        op = FakeOpener()
        self.fetch(op)
        self.assertEqual(op.urls, [URL_PREFIX + FILES[2][0]])
        self.assertTrue(engines.ultra_model_complete(self.dest))
        self.assertEqual((self.dest / FILES[2][0]).read_bytes(), CONTENT[FILES[2][0]])

    def test_a_partial_folder_with_a_stale_marker_is_completed_not_wiped(self):
        self.fetch()
        (self.dest / FILES[0][0]).unlink()
        (self.dest / "Encoder.mlmodelc").rename(self.tmp / "gone")      # now incomplete, marker still there
        keep = self.dest / "Decoder.mlmodelc" / "weights" / "weight.bin"
        op = FakeOpener()
        self.fetch(op)
        self.assertTrue(engines.ultra_model_complete(self.dest))
        self.assertNotIn(URL_PREFIX + "Decoder.mlmodelc/weights/weight.bin", op.urls)
        self.assertTrue(keep.is_file())

    def test_a_complete_folder_is_untouched(self):
        self.fetch()
        before = {p: p.stat().st_mtime_ns for p in self.dest.rglob("*") if p.is_file()}
        op = FakeOpener()
        self.lines.clear()
        self.assertEqual(self.fetch(op), str(self.dest))
        self.assertEqual(op.urls, [])
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.dest.rglob("*") if p.is_file()})
        self.assertIn("already at", self.lines[0])


class TestRefusals(Base):
    def test_path_escape_is_refused_before_any_write(self):
        for evil in ("../escape.bin", "/etc/escape.bin", "Encoder.mlmodelc/../../escape.bin"):
            with mock.patch.object(ultra_manifest, "FILES", (("Encoder.mlmodelc/ok", 1, "0" * 64), (evil, 1, "0" * 64))):
                op = FakeOpener({"Encoder.mlmodelc/ok": b"x"})
                with self.assertRaises(engines.Unavailable) as cm:
                    self.fetch(op)
            self.assertIn("outside the model folder", str(cm.exception))
            self.assertEqual(op.urls, [])
            self.assertFalse(self.dest.exists())

    def test_not_a_mac_is_refused_with_the_apple_silicon_wording(self):
        for system, machine in (("Linux", "x86_64"), ("Darwin", "x86_64"), ("Linux", "arm64")):
            op = FakeOpener()
            with self.assertRaises(engines.Unavailable) as cm:
                self.fetch(op, system=system, machine=machine)
            self.assertIn("Apple silicon", str(cm.exception))
            self.assertEqual(op.urls, [])
            self.assertFalse(self.dest.exists())

    def test_the_folder_must_be_named_parakeet_ultra(self):
        self.cfg = SimpleNamespace(ultra_model=str(self.tmp / "other"))
        with self.assertRaises(engines.Unavailable):
            self.fetch()

    def test_not_enough_disk_is_a_plain_message_and_nothing_is_fetched(self):
        op = FakeOpener()
        with self.assertRaises(engines.Unavailable) as cm:
            self.fetch(op, free_bytes=lambda _p: 1000)
        self.assertIn("free disk space", str(cm.exception))
        self.assertEqual(op.urls, [])
        self.assertFalse(self.dest.exists())


class TestCli(Base):
    def test_exit_codes(self):
        err = io.StringIO()
        with mock.patch.object(cli.cfgmod, "load", return_value=self.cfg), \
                mock.patch.object(ultra_fetch, "fetch_ultra", side_effect=engines.Unavailable("not available: x")), \
                mock.patch.object(sys, "stderr", err):
            self.assertEqual(cli.main(["--fetch-ultra"]), 2)
        self.assertIn("not available: x", err.getvalue())
        with mock.patch.object(cli.cfgmod, "load", return_value=self.cfg), \
                mock.patch.object(ultra_fetch, "fetch_ultra", return_value="x"):
            self.assertEqual(cli.main(["--fetch-ultra"]), 0)

    def test_no_complete_model_error_points_at_the_command(self):
        self.assertIn("--fetch-ultra", engines.ULTRA_NO_MODEL)
        self.assertNotIn("/", engines.ULTRA_NO_MODEL)


class TestRealManifest(unittest.TestCase):
    FILES = ultra_manifest.FILES

    def test_consistent(self):
        paths = [p for p, _, _ in self.FILES]
        self.assertEqual(len(paths), len(set(paths)))
        for p, size, sha in self.FILES:
            self.assertGreater(size, 0, p)
            self.assertRegex(sha, r"^[0-9a-f]{64}$", p)
            self.assertFalse(p.startswith("/") or ".." in Path(p).parts, p)
        self.assertEqual(ultra_manifest.TOTAL_BYTES, sum(s for _, s, _ in self.FILES))
        for part in engines.ULTRA_MODEL_PARTS:
            self.assertTrue(any(p.startswith(part + "/") for p in paths), part)
            for need in ("coremldata.bin", "model.mil", "weights/weight.bin"):
                self.assertIn(f"{part}/{need}", paths)
        for vocab in ("parakeet_v3_vocab.json", "parakeet_vocab.json"):
            self.assertIn(vocab, paths)

    def test_pinned_commit(self):
        self.assertRegex(ultra_manifest.COMMIT, r"^[0-9a-f]{40}$")
        self.assertEqual(ultra_manifest.COMMIT, "95eaa59a39d4394f047a4dc5cce480388a60d1b6")
        self.assertNotIn(ultra_manifest.COMMIT, ("main", "master"))


if __name__ == "__main__":
    unittest.main()
