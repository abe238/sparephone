"""Recorded real calls replayed through the real voice agent session, with the real Whisper ear (base.en), the echo
brain and the fake voice. The recordings are private and are never in the repository: they live in a folder named by
SPAREPHONE_PRIVATE_FIXTURES, one folder per call (turn-NN.wav files). What each call must still do is written in
tests/unit/fixtures/voice_replay/<call folder name>.expect.json (replay.check_expectations has the keys; `files`
names the turn files to feed, in order, and the file's note says why).

Skipped, never failed, where it cannot run: no SPAREPHONE_PRIVATE_FIXTURES folder, no faster-whisper package, no
base.en model on disk (nothing is ever downloaded), or no call folder that has an expectations file. So it skips in
CI and on the Mac. To run it on the machine that has the recordings (docs/DEBUG.md, "Private call recordings as
tests"):

    SPAREPHONE_PRIVATE_FIXTURES=<folder> PYTHONPATH=$PWD <venv python> -B -m unittest tests.unit.test_voice_replay_private -v

The session and Whisper are real, so one call takes a few seconds of wall time. The voice config is built here
(nothing is read from the owner's config files) and the energy VAD is named, so every machine cuts the turns the
same way. Only the audio is read; nothing is copied or written.
"""
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sparephone.voice import replay  # noqa: E402
from sparephone.voice.config import from_dict  # noqa: E402
from sparephone.voice.vad import EnergyVad  # noqa: E402

EXPECT_DIR = Path(__file__).resolve().parent / "fixtures" / "voice_replay"
EXPECT_SUFFIX = ".expect.json"
MODEL = "base.en"
ENV = "SPAREPHONE_PRIVATE_FIXTURES"


def cfg():
    return from_dict(dict(stt="whisper", whisper_model=MODEL, whisper_threads=2, opening="Hello, this is a test opening."))


def why_not():
    """None when the private replay can run here, else the plain reason it is skipped. Looks, never loads or imports."""
    root = os.environ.get(ENV, "")
    if not root or not Path(root).expanduser().is_dir():
        return f"{ENV} does not name an existing folder (private call recordings; docs/DEBUG.md)"
    try:
        if importlib.util.find_spec("faster_whisper") is None:
            return "the faster-whisper package is not installed in this Python"
        from sparephone.voice.stt_whisper import resolve_model
        if resolve_model(MODEL) is None:
            return f"no Whisper {MODEL} model on this machine (it is never downloaded by a test)"
    except Exception as e:                      # a half-installed package must skip too, without its paths
        return f"the Whisper speech engine cannot be looked for here ({type(e).__name__})"
    return None


def calls():
    """(name, call folder, expectations) for each expectations file whose call folder is in the private folder."""
    root = Path(os.environ.get(ENV, "")).expanduser()
    out = []
    for f in sorted(EXPECT_DIR.glob("*" + EXPECT_SUFFIX)):
        name = f.name[:-len(EXPECT_SUFFIX)]
        if (root / name).is_dir():
            out.append((name, root / name, json.loads(f.read_text())))
    return out


class TestPrivateCallReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reason = why_not()
        if reason:
            raise unittest.SkipTest(reason)
        cls.calls = calls()
        if not cls.calls:                       # a pass with nothing replayed would look like coverage
            raise unittest.SkipTest(f"no call folder in {ENV} matches an expectations file in tests/unit/fixtures/voice_replay")
        from sparephone.voice import engines
        try:
            cls.stt = engines.pick_stt(cfg()).engine          # the model loads once, for every call
        except (engines.Unavailable, ImportError) as e:       # its wording names a path: keep it out of the output
            raise unittest.SkipTest(f"the Whisper speech engine could not be built here ({type(e).__name__})") from None

    def replay_call(self, folder, expect):
        if expect.get("mode", "turns") != "turns":
            self.fail("only turns mode expectations are replayed by this test")
        files = [folder / n for n in expect["files"]] if "files" in expect else replay.turn_files(folder)
        clock = replay.SimClock()
        source = replay.TurnsSource([replay.read_wav_frames(f) for f in files])
        # pace_real_engines: Whisper works in wall time, so the simulated clock must wait for it (as the tool does)
        return replay.replay(cfg(), self.stt, replay.EchoBrain(clock), replay.FakeTts(clock), EnergyVad(), source,
                             clock=clock, pace_real_engines=True, mode="turns")

    def test_each_recorded_call_still_meets_its_expectations(self):
        for name, folder, expect in self.calls:
            with self.subTest(call=name):
                rep = self.replay_call(folder, expect)
                bad = replay.check_expectations(rep, expect)
                # on failure show the turns' shape, never their words: this output can land in a shared log
                shape = [dict({k: t[k] for k in ("cancelled", "stt_error", "brain_asked", "voiced_ms")},
                              words=len((t.get("transcript") or "").split())) for t in rep["turns"]]
                self.assertEqual(bad, [], f"{name}: turns were {shape}")

    def test_every_expectations_file_is_well_formed(self):
        for name, folder, expect in self.calls:
            with self.subTest(call=name):
                self.assertTrue(expect.get("turns"), "an expectations file with no turns pins nothing")
                for n in expect.get("files", []):
                    self.assertRegex(n, r"^turn-\d+\.wav$")
                    self.assertTrue((folder / n).is_file(), f"{n} is not in the call folder")


if __name__ == "__main__":
    unittest.main()
