"""What the setup wizard writes for the adapter firmware satisfies the probe's own firmware check.

The wizard (sparephone/wizard/firmware.py) downloads nothing here: a fake System writes test bytes, and the pins
are replaced by their hashes. Then the probe's real `load_config` and `check_firmware` read the folder the wizard
filled. Temp folders only.
Run with mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_wizard_firmware
"""
import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sparephone.wizard import firmware
from probe import preflight, util

DATA = {"rtl8761bu_fw.bin": b"test firmware one", "rtl8761bu_config.bin": b"test two"}


class FakeSystem:
    def __init__(self, data):
        self.data = data

    def download(self, url, dest):
        Path(dest).write_bytes(self.data[url.rsplit("/", 1)[-1]])


class WizardFirmwareSatisfiesTheProbe(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, True))
        pins = {n: hashlib.sha256(b).hexdigest() for n, b in DATA.items()}
        patch = mock.patch.dict(firmware.PINS, pins)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_probe_check_passes_on_what_the_wizard_wrote(self):
        state = self.dir / "state"
        ok, failed = firmware.fetch(FakeSystem(DATA), state, lambda n, o: None)
        self.assertTrue(ok and failed is None)
        good, lines = preflight.check_firmware(util.load_config(state))
        self.assertTrue(good, lines)
        self.assertEqual(stat.S_IMODE(os.stat(state / "config.json").st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(state).st_mode), 0o700)

    def test_a_tampered_file_never_reaches_the_name_the_probe_reads(self):
        state = self.dir / "state"
        bad = dict(DATA, **{"rtl8761bu_fw.bin": b"tampered"})
        ok, failed = firmware.fetch(FakeSystem(bad), state, lambda n, o: None)
        self.assertEqual((ok, failed), (False, "rtl8761bu_fw.bin"))
        self.assertEqual(list((state / "firmware").iterdir()), [])
        good, _lines = preflight.check_firmware(util.load_config(state))
        self.assertFalse(good)


if __name__ == "__main__":
    unittest.main()
