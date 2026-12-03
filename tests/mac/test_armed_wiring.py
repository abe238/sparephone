"""The real armed wiring of BumbleBackend (`_armed_parts` and `lifecycle.BumbleSteps`), with USB blocked.

Every other test here replaces the steps with a rig, so nothing executed `_armed_parts` or the real step list.
These two start the backend the way an armed run does (no rig) but skip `runtime.arm`, which refuses in a test
process by design. Nothing opens: tests/mac/run.py blocks USB (`runtime.block_usb_for_tests`), `BumbleSteps` refuses
while that block stands, and in the order test every function that could touch the adapter is a recorder.

Run with mac/bumble-probe/.venv/bin/python -B tests/mac/run.py test_armed_wiring
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import test_service_virtual as SV

from sparephone.backend_bumble import BumbleBackend
from sparephone.macbt import lifecycle as M
from sparephone.macbt import runtime as R


class ArmedWiring(SV.ServiceCase):
    def start_armed_without_a_rig(self):
        """What an armed start does after `runtime.arm` said yes, minus that gate (it refuses in tests)."""
        self.assertTrue(R.TEST_ONLY and R.USB_BLOCKED, "the runner must have blocked USB")
        state = self.dir / "state"
        backend = self.backend = BumbleBackend(arm_usb=False, state_dir=state, environ={})
        self.addCleanup(backend.close)
        self.assertIsNone(backend._rig)
        self.exits = []
        backend._exit_fn = lambda: self.exits.append        # never os._exit in a test process
        backend._boot_state = "PREFLIGHT"
        backend._start()
        self.until(lambda: backend._mgr is not None, 10, "the manager built by the real armed parts")
        return backend

    def test_the_armed_parts_stop_at_the_usb_refusal_and_open_nothing(self):
        calls = []
        with mock.patch.object(R, "require_probe_interpreter", side_effect=lambda *a, **k: calls.append("interpreter")), \
                mock.patch("probe.usbguard.enable_usb", side_effect=lambda *a, **k: calls.append("enable_usb")), \
                mock.patch("probe.stages.prepare_environment", side_effect=lambda *a, **k: calls.append("guards")), \
                mock.patch("probe.stages.make_device", side_effect=lambda *a, **k: calls.append("make_device")), \
                mock.patch("bumble.transport.open_transport", side_effect=lambda *a, **k: calls.append("open")):
            backend = self.start_armed_without_a_rig()
            self.until(lambda: backend._mgr.state == M.FATAL, 10, "FATAL at the refusal")
            status = backend._mgr.status()
        self.assertEqual((status["stop_class"], status["stop_reason"]),
                         ("config", "USB is blocked for tests in this process"))
        self.assertEqual(calls, ["interpreter"], "only the interpreter check may run before the refusal")
        self.assertEqual(backend._mgr.opens, 0)
        self.assertIsNone(R.Latch(self.dir / "state" / R.LATCH_FILE).read(), "the latch must not say 'opening'")
        self.assertTrue(isinstance(backend._mgr.steps, M.BumbleSteps))
        self.assertEqual(self.exits, [])

    def test_the_real_steps_run_guards_then_enable_then_open(self):
        """With the refusal lifted (and every USB-touching function a recorder), the order of the real steps."""
        calls = []
        state_dir = self.dir / "state"

        def rec(name, result=None):
            def fn(*args, **kwargs):
                calls.append(name)
                return result
            return fn

        def at_open(*args, **kwargs):
            calls.append("open")
            calls.append(("latch_at_open", R.Latch(state_dir / R.LATCH_FILE).read()))
            raise R.RuntimeSetupError("recorded open")           # ends bring-up; nothing was opened

        from probe import preflight
        with mock.patch.object(R, "require_probe_interpreter", side_effect=rec("interpreter", sys.prefix)), \
                mock.patch.object(R, "setup_masking", wraps=R.setup_masking) as masking, \
                mock.patch.object(R, "static_preflight", side_effect=rec("static_preflight", SimpleNamespace(cfg=None, moniker="usb:recorded"))), \
                mock.patch.object(M.BumbleSteps, "_refuse_in_tests", staticmethod(rec("refusal_check"))), \
                mock.patch("probe.stages.prepare_environment", side_effect=rec("guards")), \
                mock.patch.object(preflight, "run_ioreg", side_effect=rec("ioreg", "")), \
                mock.patch.object(preflight, "parse_ioreg_usb",
                                  side_effect=rec("adapter_present", [{"vid": preflight.VID, "pid": preflight.PID}])), \
                mock.patch("probe.usbguard.enable_usb", side_effect=rec("enable_usb")), \
                mock.patch("bumble.transport.open_transport", side_effect=at_open):
            backend = self.start_armed_without_a_rig()
            self.until(lambda: backend._mgr.state == M.FATAL, 10, "FATAL after the recorded open")
        masking.assert_called()
        names = [c for c in calls if isinstance(c, str)]
        self.assertEqual(names, ["interpreter", "refusal_check", "static_preflight", "guards", "ioreg",
                                 "adapter_present", "refusal_check",
                                 "ioreg", "adapter_present",  # the logged registry snapshot, read-only, before enable
                                 "enable_usb", "open"])
        self.assertIn(("latch_at_open", ("opening", "")), calls, "the latch is written before the open")
        self.assertEqual(backend._mgr.opens, 1)
        self.assertEqual(self.exits, [])

    def test_a_held_adapter_stops_the_service_before_usb_is_enabled(self):
        """The ownership rule runs in adapter_present, read from ioreg now: FATAL (config), nothing opened."""
        calls = []
        from probe import preflight
        held = {"vid": preflight.VID, "pid": preflight.PID, "device_owner": "pid 4242, Python",
                "interfaces": [], "device_clients": []}
        with mock.patch.object(R, "require_probe_interpreter", return_value=sys.prefix), \
                mock.patch.object(R, "static_preflight", return_value=SimpleNamespace(cfg={}, moniker="usb:0-1+sco=0")), \
                mock.patch.object(M.BumbleSteps, "_refuse_in_tests", staticmethod(lambda: None)), \
                mock.patch("probe.stages.prepare_environment"), \
                mock.patch.object(preflight, "run_ioreg", return_value=b""), \
                mock.patch.object(preflight, "parse_ioreg_usb", return_value=[held]), \
                mock.patch("probe.usbguard.enable_usb", side_effect=lambda *a, **k: calls.append("enable_usb")), \
                mock.patch("bumble.transport.open_transport", side_effect=lambda *a, **k: calls.append("open")):
            backend = self.start_armed_without_a_rig()
            self.until(lambda: backend._mgr.state == M.FATAL, 10, "FATAL at the ownership check")
            status = backend._mgr.status()
        self.assertEqual(status["stop_class"], "config")
        self.assertIn("pid 4242, Python", status["stop_reason"])
        self.assertEqual(calls, [], "USB must not be enabled or opened")
        self.assertEqual(backend._mgr.opens, 0)
        self.assertIsNone(R.Latch(self.dir / "state" / R.LATCH_FILE).read(), "the latch must not say 'opening'")

    def test_a_missing_adapter_is_still_adapter_absent(self):
        from probe import preflight
        steps = M.BumbleSteps(self.dir / "state")
        with mock.patch.object(preflight, "run_ioreg", return_value=b""), \
                mock.patch.object(preflight, "parse_ioreg_usb", return_value=[]):
            self.assertFalse(steps.adapter_present())

    def test_not_owning_the_adapter_after_the_open_stops_before_the_firmware_step(self):
        """create_device is the first step after the open; power_on (the firmware download) comes after it."""
        from probe import preflight
        me, other = f"pid {os.getpid()}, Python", "pid 1, Other"
        steps = M.BumbleSteps(self.dir / "state", hf_config_factory=lambda: None)
        steps.info = SimpleNamespace(cfg={}, moniker="usb:0-1+sco=0")
        mgr = SimpleNamespace(checkpoint=lambda text: None, transport=None, counter=None)

        def registry(owner, iface_owners):
            return [{"vid": preflight.VID, "pid": preflight.PID, "device_owner": owner, "device_clients": [],
                     "interfaces": [{"number": n, "owner": o, "children": []} for n, o in enumerate(iface_owners)]}]

        for owner, ifaces in ((other, (me, me)), (me, (me, None)), (None, (me, me))):
            with mock.patch.object(preflight, "run_ioreg", return_value=b""), \
                    mock.patch.object(preflight, "parse_ioreg_usb", return_value=registry(owner, ifaces)), \
                    mock.patch("probe.stages.make_device", side_effect=AssertionError("device made")):
                with self.assertRaises(M.UsbFault) as raised:
                    steps.create_device(mgr, None)
            self.assertIn("does not hold the adapter exclusively", raised.exception.reason)
        made = []
        with mock.patch.object(preflight, "run_ioreg", return_value=b""), \
                mock.patch.object(preflight, "parse_ioreg_usb", return_value=registry(me, (me, me))), \
                mock.patch("probe.stages.make_device", side_effect=lambda *a, **k: (made.append(1), (SimpleNamespace(), None))[1]), \
                mock.patch("probe.stages.register_hf"), mock.patch("probe.pairing.refuse_everything"):
            steps.create_device(mgr, None)
        self.assertEqual(made, [1], "owning the device and both interfaces lets the bring-up go on")


if __name__ == "__main__":
    unittest.main()
