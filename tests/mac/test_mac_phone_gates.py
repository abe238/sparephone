"""`bin/mac-phone gates` writes the file the backend itself reads: round trip through the real reader.

The backend is started the way test_armed_wiring starts it (the real armed parts, USB blocked, every function that
could touch the adapter a recorder), after `sparephone.macphone` wrote hardware-gates.json into its state folder.
Run with mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_mac_phone_gates
"""
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import test_armed_wiring as AW
import test_service_virtual as SV

from sparephone import macphone
from sparephone.macbt import lifecycle as M
from sparephone.macbt import runtime as R


class GatesRoundTrip(SV.ServiceCase):
    def write_gates(self, *args):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SPAREPHONE_BUMBLE_STATE": str(self.dir / "state")}), redirect_stdout(out):
            rc = macphone.main(["gates", *args])
        return rc, out.getvalue()

    def attended_only_after_start(self):
        calls = []
        with mock.patch.object(R, "require_probe_interpreter", side_effect=lambda *a, **k: calls.append("interpreter")), \
                mock.patch("probe.usbguard.enable_usb", side_effect=lambda *a, **k: calls.append("enable_usb")), \
                mock.patch("probe.stages.prepare_environment", side_effect=lambda *a, **k: calls.append("guards")), \
                mock.patch("probe.stages.make_device", side_effect=lambda *a, **k: calls.append("make_device")), \
                mock.patch("bumble.transport.open_transport", side_effect=lambda *a, **k: calls.append("open")):
            backend = AW.ArmedWiring.start_armed_without_a_rig(self)
            self.until(lambda: backend._mgr.state == M.FATAL, 10, "FATAL at the refusal")
            attended = backend.link_status()["attended_only"]
        self.assertEqual(calls, ["interpreter"], "nothing may open")
        return attended

    def case(self, args, expect_attended):
        (self.dir / "state").mkdir(mode=0o700, exist_ok=True)
        if args is not None:
            rc, text = self.write_gates(*args)
            self.assertEqual(rc, 0, text)
            path = self.dir / "state" / R.GATES_FILE
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(json.loads(path.read_text())), {"G1", "G2"})
        self.assertIs(self.attended_only_after_start(), expect_attended)

    def test_both_pass_leaves_attended_only(self):
        self.case(["G1=pass", "G2=pass"], False)

    def test_one_fail_stays_attended_only(self):
        self.case(["G1=pass", "G2=fail"], True)

    def test_other_fail_stays_attended_only(self):
        self.case(["G1=fail", "G2=pass"], True)

    def test_both_fail_stays_attended_only(self):
        self.case(["G1=fail", "G2=fail"], True)

    def test_no_file_stays_attended_only(self):
        self.case(None, True)

    def test_bad_arguments_write_nothing(self):
        (self.dir / "state").mkdir(mode=0o700)
        for bad in (["G1=pass"], ["G1=pass", "G2=maybe"], ["G1=pass", "G1=pass"], ["G1=true", "G2=true"], []):
            rc, _ = self.write_gates(*bad)
            self.assertEqual(rc, 2, bad)
            self.assertFalse((self.dir / "state" / R.GATES_FILE).exists(), bad)


if __name__ == "__main__":
    unittest.main()
