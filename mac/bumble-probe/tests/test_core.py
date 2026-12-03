import asyncio
import hashlib
import logging
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from probe import boot, preflight, usbguard, util

PROBE = Path(__file__).resolve().parent.parent


def poison_libusb():
    """Make every libusb call that would touch the bus raise, below the program's own guards, so a
    regression in those guards fails a test instead of enumerating the developer's USB devices."""
    import usb1

    usbguard.force_libusb()  # loads the dylib only; opens nothing
    patches = []
    for name in ("libusb_init", "libusb_init_context", "libusb_open", "libusb_claim_interface"):
        if hasattr(usb1.libusb1, name):
            patches.append(mock.patch.object(usb1.libusb1, name, side_effect=AssertionError(f"{name} reached")))
    return patches


def addr(tag=0xAB):
    return ":".join(f"{b:02x}" for b in bytes([tag, 1, 2, 3, 4, 5]))


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)


class MaskingTests(unittest.TestCase):
    def test_addresses_and_phone_numbers_keep_only_two_characters(self):
        a = addr()
        phone = "+" + "1" + "".join(str(i) for i in (4, 1, 5, 5, 5, 5, 0, 1, 9, 9))
        out = util.mask(f"link to {a}/P and CLIP {phone} done 12:34")
        self.assertNotIn(a, out)
        self.assertNotIn(phone, out)
        self.assertNotIn(phone[:-3], out)
        self.assertTrue(out.endswith("done 12:34"))
        self.assertIn(a[-2:], out)

    def test_sha256_digests_survive_masking_intact(self):
        for data in (b"x", b"firmware", b"a", b"123", b"rtl8761bu"):
            digest = hashlib.sha256(data).hexdigest()
            self.assertEqual(util.mask(f"sha256 {digest} ok"), f"sha256 {digest} ok")
        # a digest that contains a long run of decimal digits must also survive
        digest = "ab" + "1234567890" + "cd" * 26
        self.assertEqual(util.mask(digest), digest)
        self.assertNotIn("14155550199", util.mask("call 14155550199 now"))

    def test_a_long_spaced_or_hyphenated_number_is_not_taken_for_a_digest(self):
        """Review B1: the digest exemption measured the matched token with its separators, so a spaced or hyphenated
        run of 20 or more characters kept its digits. Only one unbroken hex run holding a letter is a digest."""
        for text in ("2065550123 2065550145", "001 206 555 0123 4567", "206-555-0123-206-555-0145",
                     "5 5 5 0 1 2 3 4 5 6 7", "12065550123456789012", "call 2065550123 2065550145 now"):
            out = util.mask(text)
            self.assertNotIn("5550123", out, text)
            self.assertNotIn("5550145", out, text)
            self.assertNotIn("555-01", out, text)
            self.assertNotIn("5 5 5 0", out, text)
            self.assertNotEqual(out, text)

    def test_numbers_and_addresses_that_touch_letters_or_separators_are_masked(self):
        """P-F3 (review): a backstop that needs a clean word boundary misses the shapes a log line really has."""
        numbers = ["ATD5550123;", "C5550123", "5550123a", "fe5550123", "x+12065550123y", "tel:+1-206-555-0123.",
                   "(206)555-0123x", "id_5550123_", "ATD+15550123;"]
        for text in numbers:
            digits = "".join(c for c in text if c.isdigit())
            out = util.mask(text)
            self.assertNotIn(digits[-7:], out, text)
            self.assertNotIn("555-01", out, text)
        addresses = ["id00:11:22:33:44:55x", "_00:11:22:33:44:55_", "00-11-22-33-44-55", "ab00_11_22_33_44_55cd",
                     "peer=00:11:22:33:44:55/P", "AA:BB:CC:DD:EE:FF.", "feAA-BB-CC-DD-EE-FFg"]
        for text in addresses:
            out = util.mask(text)
            for pair in ("11", "22", "33", "44", "BB", "CC", "DD", "EE"):
                self.assertNotRegex(out, rf"(?i){pair}[:_\-]", text)
            self.assertNotRegex(out, r"(?i)[0-9a-f]{2}([:_\-])[0-9a-f]{2}\1[0-9a-f]{2}", text)

    def test_a_long_hex_run_with_digits_in_it_is_still_left_alone(self):
        key = "0a" + "5550123456" + "ef" * 12
        self.assertEqual(util.mask(f"key {key} ok"), f"key {key} ok")

    def test_compact_dotted_and_spaced_addresses_and_numbers_glued_to_hex_letters_are_masked(self):
        """Second review round (Codex 10, Agy 7): shapes the address and digest rules missed."""
        for text in ("peer=AABBCCDDEEFF", "peer=aabb.ccdd.eeff", "peer=AA.BB.CC.DD.EE.FF", "peer=AA BB CC DD EE FF",
                     "xAABBCCDDEEFFx"):
            out = util.mask(text)
            self.assertNotRegex(out, r"(?i)[0-9a-f]{6}", text)
            self.assertNotIn("BB", out.upper().replace("EEFF", ""), text)
        for text in ("caller=deadbeefcafe2065550123", "caller=abcdefabcdef12065550100"):
            out = util.mask(text)
            self.assertNotIn("5550123", out, text)
            self.assertNotIn("5550100", out, text)
        self.assertEqual(util.mask("a" * 32 + "5550123456"), "a" * 32 + "5550123456")     # a 32-character run is a digest

    def test_a_date_and_a_time_of_day_inside_a_message_stay_readable_and_a_number_beside_them_does_not(self):
        self.assertEqual(util.mask("completed 2026-11-28 09:41:02 ok"), "completed 2026-11-28 09:41:02 ok")
        self.assertEqual(util.mask("at 09:41:02.123 and 2026-11-28T09:41 done"), "at 09:41:02.123 and 2026-11-28T09:41 done")
        out = util.mask("2026-11-28 09:41:02 caller +12065550100")
        self.assertTrue(out.startswith("2026-11-28 09:41:02 caller "), out)
        self.assertNotIn("5550100", out)
        self.assertNotIn("11:22:33", util.mask("peer 00:11:22:33:44:55 at 09:41:02"))      # an address is not a time of day

    def test_numbers_shaped_like_a_date_or_a_time_are_still_masked_and_unicode_separators_do_not_hide_one(self):
        """The stamp rule is bounded: a real date or time only (reviewer re-check of the second round)."""
        for text in ("2065-55-0123", "+4930-12-345678", "0044-20-71234567", "12:00:00.12065550100", "2020-12-3456789",
                     "call 206\u00a0555\u00a00123 x", "tel 206\u2011555\u20110123 y", "tel 206\u2013555\u20130123 y"):
            out = util.mask(text)
            self.assertNotRegex(out, r"555.?0123|45678|1234567|0123", text)
            self.assertNotIn("20-71", out, text)
            self.assertNotIn("12065550", out, text)

    def test_the_checkpoint_keeps_its_own_uptime_readable_past_sixteen_minutes(self):
        """Agy 7: the whole line was masked, so an uptime of 1000.000 s or more read as a phone number."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cp.log"
            cp = util.Checkpoint(path)
            cp.start = time.monotonic() - 5000.5
            cp("state READY caller +12065550100")
            cp.close()
            line = path.read_text()
        self.assertRegex(line, r"^ 5000\.\d{3} CHECKPOINT state READY caller ")
        self.assertNotIn("5550100", line)

    def test_the_formatter_masks_the_message_and_leaves_the_prefix_readable(self):
        """N1 (review): the whole formatted line was masked, which blanked the date, the hour and a long millisecond counter."""
        fmt = util.MaskingFormatter("%(asctime)s %(relativeCreated)7.0fms %(levelname)s %(name)s: %(message)s")
        rec = logging.LogRecord("x.y", logging.INFO, "f", 1, "caller %s rang", ("+12065550123",), None)
        rec.created = 1795874401.123                    # a fixed instant; the date part of the line is what matters
        rec.msecs = 123.0
        rec.relativeCreated = 1234567.0
        out = fmt.format(rec)
        self.assertRegex(out, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,123 1234567ms INFO x\.y: caller ")
        self.assertNotIn("5550123", out)
        self.assertTrue(out.endswith("23 rang"), out)

    def test_the_formatter_masks_a_cached_traceback_and_stack_text_too(self):
        fmt = util.MaskingFormatter("%(message)s")
        rec = logging.LogRecord("x", logging.INFO, "f", 1, "oops", None, None)
        rec.exc_text = "ValueError: 00:11:22:33:44:55 and 5550123"
        rec.stack_info = "frame ATD5550123;"
        out = fmt.format(rec)
        self.assertNotIn("11:22", out)
        self.assertNotIn("5550123", out)

    def test_short_numbers_and_versions_are_left_alone(self):
        self.assertEqual(util.mask("libusb 1.0.26 alt 6 rms 4000"), "libusb 1.0.26 alt 6 rms 4000")

    def test_log_formatter_masks_messages_and_tracebacks(self):
        a = addr()
        fmt = util.MaskingFormatter("%(message)s")
        try:
            raise ValueError(a)
        except ValueError:
            import sys as _s

            rec = logging.LogRecord("x", logging.INFO, "f", 1, "peer %s", (a,), _s.exc_info())
        self.assertNotIn(a, fmt.format(rec))

    def test_debug_is_switched_off_process_wide(self):
        util.setup_logging()
        try:
            self.assertFalse(logging.getLogger("bumble.hfp").isEnabledFor(logging.DEBUG))
        finally:
            logging.disable(logging.NOTSET)


class StateTests(TempDirCase):
    def test_state_dir_is_created_0700(self):
        d = util.ensure_state_dir(self.tmp / "state")
        self.assertEqual(util.file_mode(d), 0o700)

    def test_state_dir_inside_a_git_checkout_is_refused(self):
        (self.tmp / ".git").mkdir()
        with self.assertRaises(util.ProbeError):
            util.ensure_state_dir(self.tmp / "inside" / "state")

    def test_state_dir_inside_the_probe_directory_is_refused(self):
        with self.assertRaises(util.ProbeError):
            util.ensure_state_dir(PROBE / "state")

    def test_default_state_dir_is_outside_the_repo(self):
        default = Path(os.path.expanduser(util.DEFAULT_STATE)).resolve()
        self.assertNotIn(PROBE, [default, *default.parents])

    def _write_preflight(self, d, build="TESTBUILD1"):
        util.write_marker(d, "preflight", {"macos_build": build})

    def test_every_stage_refuses_without_the_previous_marker(self):
        d = util.ensure_state_dir(self.tmp / "s")
        util.require_previous(d, "preflight")  # nothing before it
        order = ["preflight", "stage-a", "stage-b", "pair", "call"]
        with mock.patch.object(util, "macos_build", return_value="TESTBUILD1"):
            for i, stage in enumerate(order[1:], start=1):
                with self.assertRaises(util.ProbeError, msg=stage) as ctx:
                    util.require_previous(d, stage)
                self.assertIn(order[i - 1], str(ctx.exception))
                if order[i - 1] == "preflight":
                    self._write_preflight(d)
                else:
                    util.write_marker(d, order[i - 1])
                util.require_previous(d, stage)  # now fine
        self.assertEqual(util.file_mode(util.marker_path(d, "pair")), 0o600)

    def test_stage_cannot_skip_a_stage(self):
        d = util.ensure_state_dir(self.tmp / "s")
        self._write_preflight(d)
        with mock.patch.object(util, "macos_build", return_value="TESTBUILD1"):
            with self.assertRaises(util.ProbeError):
                util.require_previous(d, "stage-b")

    def test_ordering_is_transitive_a_missing_early_marker_blocks_later_stages(self):
        """Rerunning preflight (and failing) must not leave call runnable on the old pair marker."""
        d = util.ensure_state_dir(self.tmp / "s")
        for stage in ("stage-a", "stage-b", "pair"):
            util.write_marker(d, stage)  # a stale chain with NO preflight marker
        with mock.patch.object(util, "macos_build", return_value="TESTBUILD1"):
            for stage in ("stage-a", "stage-b", "pair", "call"):
                with self.assertRaises(util.ProbeError, msg=stage) as ctx:
                    util.require_previous(d, stage)
                self.assertIn("preflight", str(ctx.exception))

    def test_starting_a_stage_clears_its_marker_and_every_later_one(self):
        d = util.ensure_state_dir(self.tmp / "s")
        for stage in util.ORDER:
            util.write_marker(d, stage)
        util.clear_from(d, "stage-b")
        present = [stage for stage in util.ORDER if util.read_marker(d, stage) is not None]
        self.assertEqual(present, ["preflight", "stage-a"])
        util.clear_from(d, "preflight")
        self.assertEqual([s_ for s_ in util.ORDER if util.read_marker(d, s_) is not None], [])

    def test_a_different_macos_build_invalidates_the_evidence(self):
        d = util.ensure_state_dir(self.tmp / "s")
        self._write_preflight(d, "BUILD_A")
        with mock.patch.object(util, "macos_build", return_value="BUILD_B"):
            with self.assertRaises(util.ProbeError) as ctx:
                util.require_previous(d, "stage-a")
        self.assertIn("macOS build", str(ctx.exception))
        with mock.patch.object(util, "macos_build", return_value=None):  # unreadable fails closed
            with self.assertRaises(util.ProbeError):
                util.require_previous(d, "stage-a")
        util.write_marker(d, "preflight")  # a marker without a recorded build is refused too
        with mock.patch.object(util, "macos_build", return_value="BUILD_A"):
            with self.assertRaises(util.ProbeError):
                util.require_previous(d, "stage-a")

    def test_danger_flag_is_required_for_every_usb_stage_but_not_preflight(self):
        for stage in util.USB_STAGES:
            with self.assertRaises(util.ProbeError):
                util.require_danger_flag(stage, False)
            util.require_danger_flag(stage, True)
        util.require_danger_flag("preflight", False)
        self.assertEqual(set(util.USB_STAGES), {"stage-a", "stage-b", "pair", "call"})

    def test_cli_refuses_in_a_real_subprocess(self):
        # A tripwire usb1 package comes first on the child's path: if a refusal path ever imports usb1
        # (the first step toward touching USB), the child exits 99 and the test fails, instead of the
        # regression running libusb_init against this Mac's real bus.
        trip = self.tmp / "tripwire"
        (trip / "usb1").mkdir(parents=True)
        (trip / "usb1" / "__init__.py").write_text("import os\nprint('TRIPWIRE usb1 imported', flush=True)\nos._exit(99)\n")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(trip))
        probe = subprocess.run([sys.executable, "-B", "-c", "import usb1"], cwd=self.tmp, capture_output=True, text=True, env=env)
        self.assertEqual(probe.returncode, 99, "the tripwire does not trip: this test would prove nothing")
        run = lambda *a: subprocess.run([sys.executable, "-B", "-m", "probe", *a], cwd=PROBE, capture_output=True, text=True, env=env)
        r = run("stage-a", "--state-dir", str(self.tmp / "st"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("--i-understand-this-can-crash-the-mac", r.stdout)
        r = run("call", "--i-understand-this-can-crash-the-mac", "--state-dir", str(self.tmp / "st"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("PASS marker is missing", r.stdout)
        self.assertNotIn("TRIPWIRE", r.stdout + r.stderr)

    def test_checkpoint_lines_are_private_and_masked(self):
        cp = util.Checkpoint(self.tmp / "cp.log")
        cp(f"BEFORE claimInterface {addr()}")
        cp.close()
        self.assertEqual(util.file_mode(self.tmp / "cp.log"), 0o600)
        text = (self.tmp / "cp.log").read_text()
        self.assertIn("BEFORE claimInterface", text)
        self.assertNotIn(addr(), text)

    def test_a_tilde_in_the_firmware_dir_is_expanded(self):
        (self.tmp / "config.json").write_text('{"firmware_dir": "~/some-fw-dir"}')
        cfg = util.load_config(self.tmp)
        self.assertEqual(cfg["firmware_dir"], os.path.expanduser("~/some-fw-dir"))
        self.assertNotIn("~", cfg["firmware_dir"])

    def test_cli_clamps_wait_and_max_call(self):
        from probe import cli

        parser = cli.build_parser()
        base = ["call", "--i-understand-this-can-crash-the-mac"]
        args = parser.parse_args(base + ["--wait", "180", "--max-call", "60"])
        self.assertEqual((args.wait, args.max_call), (180.0, 60.0))
        for flag, value in (("--max-call", "900"), ("--wait", "181"), ("--max-call", "0"), ("--wait", "-1")):
            with self.assertRaises(SystemExit, msg=f"{flag} {value}"), mock.patch("sys.stderr"):
                parser.parse_args(base + [flag, value])

    def test_a_blocking_prompt_does_not_hold_the_event_loop_exit(self):
        """asyncio.to_thread would make asyncio.run wait for the thread; a daemon thread must not."""
        async def main():
            future = util.ask_blocking(time.sleep, 4)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(future, 0.1)

        started = time.monotonic()
        asyncio.run(main())
        self.assertLess(time.monotonic() - started, 2.0)

    def test_config_defaults_to_a_dedicated_firmware_dir(self):
        cfg = util.load_config(self.tmp)
        self.assertEqual(cfg["firmware_dir"], str(self.tmp / "firmware"))


class ManifestTests(TempDirCase):
    def copy(self):
        shutil.copytree(boot.VENDOR, self.tmp / "v", ignore=shutil.ignore_patterns("__pycache__"))
        return self.tmp / "v"

    def test_pristine_tree_verifies(self):
        self.assertEqual(boot.verify_vendor(self.copy()), 135)

    def test_modified_file_is_refused(self):
        v = self.copy()
        target = v / "bumble" / "hfp.py"
        target.write_bytes(target.read_bytes() + b"\n# tampered\n")
        with self.assertRaises(util.ProbeError) as ctx:
            boot.verify_vendor(v)
        self.assertIn("modified", str(ctx.exception))

    def test_extra_file_and_pyc_are_refused(self):
        v = self.copy()
        (v / "bumble" / "extra.py").write_text("x = 1\n")
        with self.assertRaises(util.ProbeError):
            boot.verify_vendor(v)
        (v / "bumble" / "extra.py").unlink()
        (v / "bumble" / "__pycache__").mkdir()
        (v / "bumble" / "__pycache__" / "hfp.cpython-313.pyc").write_bytes(b"\0")
        with self.assertRaises(util.ProbeError):
            boot.verify_vendor(v)

    def test_anything_else_in_vendor_is_refused(self):
        """vendor/ is first on sys.path: a planted usb1.py or libusb_package/ would shadow a pinned package."""
        v = self.copy()
        (v / "usb1.py").write_text("x = 1\n")
        with self.assertRaises(util.ProbeError) as ctx:
            boot.verify_vendor(v)
        self.assertIn("usb1.py", str(ctx.exception))
        (v / "usb1.py").unlink()
        (v / "libusb_package").mkdir()
        with self.assertRaises(util.ProbeError):
            boot.verify_vendor(v)

    def test_missing_file_is_refused(self):
        v = self.copy()
        (v / "bumble" / "at.py").unlink()
        with self.assertRaises(util.ProbeError):
            boot.verify_vendor(v)

    def test_manifest_matches_the_pinned_commit_script(self):
        text = (PROBE / "vendor_bumble.py").read_text()
        self.assertIn("34def7f112f970cf1cb46233b8b71d6af1ba9f81", text)
        self.assertEqual(len(boot.read_manifest()), 135)

    def test_bumble_is_imported_from_the_vendored_tree(self):
        boot.ensure_vendor()
        import bumble

        self.assertIn(boot.VENDOR.resolve(), Path(bumble.__file__).resolve().parents)


class UsbGuardTests(TempDirCase):
    @classmethod
    def setUpClass(cls):
        usbguard.force_libusb()  # loads the dylib; opens no device
        usbguard.install_usb_guards()
        usbguard.disable_usb()

    def setUp(self):
        super().setUp()
        from unittest import mock
        # setConfiguration logs a registry snapshot: never the real registry in a test.
        snapshot = mock.patch.object(preflight, "snapshot_now", return_value="registry")
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def test_libusb_is_the_bundled_1_0_26(self):
        info = usbguard.force_libusb()
        self.assertEqual(info["version"], "1.0.26")
        self.assertIn("libusb_package", info["path"])

    def test_opening_a_usb_context_is_refused_until_enabled(self):
        import contextlib
        import usb1

        with contextlib.ExitStack() as stack:
            for patch in poison_libusb():  # a guard regression raises AssertionError here, not a real init
                stack.enter_context(patch)
            for name in ("libusb_init", "libusb_init_context", "libusb_open"):  # the poison is what usb1 looks up
                with self.assertRaises(AssertionError):
                    getattr(usb1.libusb1, name)(None)
            with self.assertRaises(usbguard.ForbiddenUsbCall):
                usb1.USBContext().open()

    def test_only_the_adapter_may_be_opened(self):
        import types

        usbguard.enable_usb(lambda t: None, None, expected_id=usbguard.ADAPTER_ID)
        self.addCleanup(usbguard.disable_usb)
        device = lambda vid, pid: types.SimpleNamespace(getVendorID=lambda: vid, getProductID=lambda: pid)
        usbguard.check_device_id(device(0x2357, 0x0604))
        for other in (device(0x2357, 0x0605), device(0x05AC, 0x0604), device(0x1234, 0x5678)):
            with self.assertRaises(usbguard.ForbiddenUsbCall):
                usbguard.check_device_id(other)

    def test_the_device_open_wrapper_runs_the_id_check(self):
        import types
        import usb1

        usbguard.enable_usb(lambda t: None, None, expected_id=usbguard.ADAPTER_ID)
        self.addCleanup(usbguard.disable_usb)
        stranger = types.SimpleNamespace(getVendorID=lambda: 0x05AC, getProductID=lambda: 0x8600)
        with mock.patch.object(usb1.libusb1, "libusb_open", side_effect=AssertionError("libusb_open reached")):
            with self.assertRaises(usbguard.ForbiddenUsbCall):
                usb1.USBDevice.open(stranger)

    def test_auto_detach_capability_is_hidden(self):
        import usb1

        self.assertFalse(usb1.hasCapability(usb1.CAP_SUPPORTS_DETACH_KERNEL_DRIVER))

    def test_forbidden_calls_raise_and_checkpoints_precede_risky_calls(self):
        import types

        order = []
        cp = lambda text: order.append(("cp", text))
        usbguard.enable_usb(cp, types.SimpleNamespace(events=[], alt_settings=[]))
        self.addCleanup(usbguard.disable_usb)
        handle = types.SimpleNamespace(
            claimInterface=lambda i: order.append(("call", "claim", i)),
            releaseInterface=lambda i: order.append(("call", "release", i)),
            setInterfaceAltSetting=lambda i, a: order.append(("call", "alt", i, a)),
            close=lambda: order.append(("call", "close")),
            resetDevice=lambda: order.append(("call", "reset")),
            setConfiguration=lambda c: order.append(("call", "setconfig")),
            getConfiguration=lambda: 0,
            detachKernelDriver=lambda i: order.append(("call", "detach")),
            clearHalt=lambda e: order.append(("call", "clearhalt")),
        )
        usbguard._instrument_handle(handle)
        handle.claimInterface(1)
        handle.setInterfaceAltSetting(1, 6)
        handle.releaseInterface(1)
        handle.close()
        kinds = [o[0] for o in order]
        self.assertEqual(kinds, ["cp", "call"] * 4)
        for name in usbguard.FORBIDDEN:
            with self.assertRaises(usbguard.ForbiddenUsbCall):
                getattr(handle, name)(*([] if name == "resetDevice" else [0]))
        self.assertNotIn("reset", [o[1] for o in order if o[0] == "call"])
        # setConfiguration: only the value 1, with a checkpoint first (an unconfigured adapter has no interface to claim)
        self.assertNotIn("setConfiguration", usbguard.FORBIDDEN)
        for bad in ((0,), (2,), (), (1, 1)):
            with self.assertRaises(usbguard.ForbiddenUsbCall):
                handle.setConfiguration(*bad)
        self.assertNotIn("setconfig", [o[1] for o in order if o[0] == "call"])
        before = len(order)
        handle.setConfiguration(1)
        self.assertEqual([o[0] for o in order[before:]], ["cp", "call", "cp"])
        self.assertIn("setConfiguration", order[before][1])
        self.assertEqual(order[-1][1], "usb registry after setConfiguration: registry")
        import usb1

        self.assertFalse(issubclass(usbguard.ForbiddenUsbCall, usb1.USBError))
        self.assertEqual(handle.setInterfaceAltSetting.__name__, "wrapper")

    def _bumble_open(self, handle):
        """The vendored open's order (bumble/transport/usb.py): a failed read counts as 0, a failed write is only
        logged, then the interfaces are claimed. Only usb1.USBError is caught there."""
        import usb1

        try:
            current = handle.getConfiguration()
        except usb1.USBError:
            current = 0
        if current != 1:
            try:
                handle.setConfiguration(1)
            except usb1.USBError:
                pass
        handle.claimInterface(0)

    def _config_handle(self, get, set_=None):
        import types

        calls = []
        handle = types.SimpleNamespace(
            claimInterface=lambda i: calls.append("claim"), releaseInterface=lambda i: None,
            setInterfaceAltSetting=lambda i, a: None, close=lambda: None,
            getConfiguration=get, setConfiguration=set_ or (lambda c: calls.append(("set", c))),
        )
        lines = []
        usbguard.enable_usb(lines.append, types.SimpleNamespace(events=[], alt_settings=[]))
        self.addCleanup(usbguard.disable_usb)
        usbguard._instrument_handle(handle)
        return handle, calls, lines

    def test_set_configuration_writes_only_onto_a_live_read_of_0_and_skips_1(self):
        handle, calls, _ = self._config_handle(lambda: 0)
        self._bumble_open(handle)
        self.assertEqual(calls, [("set", 1), "claim"])
        state = iter([1, 1])  # Bumble's own read says 0 (failed), the guard's live read says 1: no write
        handle, calls, lines = self._config_handle(lambda: next(state))
        handle.setConfiguration(1)
        self.assertEqual(calls, [])
        self.assertTrue(any("skipped" in line for line in lines))

    def test_set_configuration_read_failure_raises_before_any_claim(self):
        import usb1

        def broken():
            raise usb1.USBErrorIO()

        handle, calls, lines = self._config_handle(broken)
        with self.assertRaises(usbguard.ForbiddenUsbCall):
            self._bumble_open(handle)
        self.assertEqual(calls, [], "no write and no claimInterface after a failed read")
        self.assertTrue(lines[-1].startswith("REFUSED"))

    def test_set_configuration_write_failure_raises_before_any_claim(self):
        import usb1

        def broken(_config):
            raise usb1.USBErrorIO()

        handle, calls, lines = self._config_handle(lambda: 0, broken)
        with self.assertRaises(usbguard.ForbiddenUsbCall):
            self._bumble_open(handle)
        self.assertNotIn("claim", calls)
        self.assertTrue(lines[-1].startswith("REFUSED"))

    def test_set_configuration_refuses_an_unexpected_live_configuration(self):
        handle, calls, _ = self._config_handle(lambda: 2)
        with self.assertRaises(usbguard.ForbiddenUsbCall):
            self._bumble_open(handle)
        self.assertEqual(calls, [])

    def test_alt_setting_calls_are_recorded(self):
        import types

        rec = types.SimpleNamespace(events=[], alt_settings=[])
        usbguard.enable_usb(lambda t: None, rec)
        self.addCleanup(usbguard.disable_usb)
        handle = types.SimpleNamespace(claimInterface=lambda i: None, releaseInterface=lambda i: None,
                                       setInterfaceAltSetting=lambda i, a: None, close=lambda: None)
        usbguard._instrument_handle(handle)
        handle.setInterfaceAltSetting(1, 6)
        self.assertEqual(rec.alt_settings, [(1, 6)])

    def test_watchdog_fires_and_checkpoints_before_exiting(self):
        fired, lines = threading.Event(), []
        codes = []
        dog = usbguard.Watchdog(0.05, lines.append, exit_fn=lambda c: (codes.append(c), fired.set()))
        dog.start()
        self.assertTrue(fired.wait(2))
        self.assertEqual(codes, [3])
        self.assertIn("WATCHDOG", lines[0])

    def test_watchdog_can_be_cancelled(self):
        codes = []
        dog = usbguard.Watchdog(0.05, lambda t: None, exit_fn=codes.append)
        dog.start()
        dog.cancel()
        import time

        time.sleep(0.15)
        self.assertEqual(codes, [])

    def test_sigint_closes_once_then_second_exits(self):
        async def run():
            loop = asyncio.get_running_loop()
            stop, lines, codes = asyncio.Event(), [], []
            old = signal.getsignal(signal.SIGINT)
            try:
                usbguard.install_sigint(loop, stop, lines.append, close_timeout=60, exit_fn=codes.append)
                signal.raise_signal(signal.SIGINT)
                await asyncio.sleep(0.05)
                self.assertTrue(stop.is_set())
                self.assertEqual(codes, [])
                signal.raise_signal(signal.SIGINT)
                self.assertEqual(codes, [130])
            finally:
                signal.signal(signal.SIGINT, old)

        asyncio.run(run())

    def test_lsof_parsing_and_image_policy(self):
        bundled = "/venv/lib/libusb_package/libusb-1.0.dylib"
        names = usbguard.parse_lsof_names(f"p1\nn/usr/lib/libSystem.dylib\nn{bundled}\n")
        self.assertEqual(usbguard.check_libusb_images(names, bundled), [bundled])
        with self.assertRaises(util.ProbeError):
            usbguard.check_libusb_images(names + ["/opt/homebrew/Cellar/libusb/1.0.30/lib/libusb-1.0.0.dylib"], bundled)
        with self.assertRaises(util.ProbeError):
            usbguard.check_libusb_images(["/usr/lib/libSystem.dylib"], bundled)


class PreflightTests(TempDirCase):
    def test_location_to_usb_path(self):
        self.assertEqual(preflight.location_to_usb_path(0x14100000), "20-1")
        self.assertEqual(preflight.location_to_usb_path(0x14120000), "20-1.2")
        with self.assertRaises(util.ProbeError):
            preflight.location_to_usb_path(0x14000000)

    def _plist(self, vid, pid, children=(), owner=None, iface_owners=(None, None), clients=()):
        """A device with interfaces 0 and 1 (children go under interface 0) and device-level user clients."""
        ifaces = []
        for number, iface_owner in enumerate(iface_owners):
            # As `ioreg -l` prints it: an interface carries the device's idVendor/idProduct too.
            iface = {"IOObjectClass": "IOUSBHostInterface", "bInterfaceNumber": number, "idVendor": vid, "idProduct": pid,
                     "IORegistryEntryChildren": [{"IOObjectClass": c} for c in (children if number == 0 else ())]}
            if iface_owner:
                iface["UsbExclusiveOwner"] = iface_owner
            ifaces.append(iface)
        entry = {"idVendor": vid, "idProduct": pid, "USB Product Name": "x", "locationID": 0x14100000,
                 "IORegistryEntryChildren": ifaces + [{"IOObjectClass": "AppleUSBHostDeviceUserClient",
                                                       "IORegistryEntryName": c} for c in clients]}
        if owner:
            entry["UsbExclusiveOwner"] = owner
        return entry

    def _check(self, entry, allow=False):
        notes = []
        devices = preflight.parse_ioreg_usb(plistlib.dumps([entry]))
        preflight.check_usb_devices(devices, allow, note=notes.append)
        return notes

    def test_exactly_one_adapter_is_required(self):
        one = preflight.parse_ioreg_usb(plistlib.dumps([self._plist(0x2357, 0x0604), self._plist(0x05AC, 0x1234)]))
        dongle, others = preflight.check_usb_devices(one, note=self.fail)
        self.assertEqual(len(others), 1)
        for devices in ([], one + one[:1]):
            with self.assertRaises(util.ProbeError):
                preflight.check_usb_devices(devices)
        self.assertEqual(preflight.parse_ioreg_usb(b""), [])

    def test_a_driver_attached_to_the_adapter_is_refused_unless_allowed(self):
        devices = preflight.parse_ioreg_usb(plistlib.dumps([self._plist(0x2357, 0x0604, ["SomeDriver"])]))
        with self.assertRaises(util.ProbeError):
            preflight.check_usb_devices(devices)
        preflight.check_usb_devices(devices, allow_children=True)

    def test_a_chrome_only_device_client_passes_with_a_note(self):
        notes = self._check(self._plist(0x2357, 0x0604, clients=["Google Chrome", "ChatGPT"]))
        self.assertEqual(len(notes), 1)
        self.assertIn("Google Chrome, ChatGPT", notes[0])
        self.assertEqual(self._check(self._plist(0x2357, 0x0604)), [], "no clients, no note")

    def test_another_programs_device_exclusive_owner_fails(self):
        for allow in (False, True):
            with self.assertRaises(util.ProbeError) as raised:
                self._check(self._plist(0x2357, 0x0604, owner="pid 4242, Python"), allow)
            self.assertIn("pid 4242, Python", str(raised.exception))

    def test_an_interface_owner_on_an_otherwise_empty_interface_fails(self):
        for allow in (False, True):
            with self.assertRaises(util.ProbeError) as raised:
                self._check(self._plist(0x2357, 0x0604, iface_owners=(None, "pid 7, Other")), allow)
            self.assertIn("interface 1", str(raised.exception))

    def test_chrome_plus_an_interface_driver_fails_despite_the_note_path(self):
        entry = self._plist(0x2357, 0x0604, children=["SomeDriver"], clients=["Google Chrome"])
        notes = []
        with self.assertRaises(util.ProbeError) as raised:
            preflight.check_usb_devices(preflight.parse_ioreg_usb(plistlib.dumps([entry])), note=notes.append)
        self.assertIn("SomeDriver", str(raised.exception))
        self.assertEqual(notes, [], "no NOTE when the check fails")

    def test_allow_interface_children_covers_interface_children_only(self):
        self._check(self._plist(0x2357, 0x0604, children=["SomeDriver"]), allow=True)
        stranger = self._plist(0x2357, 0x0604)
        stranger["IORegistryEntryChildren"].append({"IOObjectClass": "SomeDeviceDriver", "IORegistryEntryName": "x"})
        for entry in (self._plist(0x2357, 0x0604, owner="pid 1, X"),
                      self._plist(0x2357, 0x0604, iface_owners=("pid 1, X", None)),
                      stranger,
                      dict(self._plist(0x2357, 0x0604), kUSBCurrentConfiguration=2)):
            with self.assertRaises(util.ProbeError):
                self._check(entry, allow=True)
        with self.assertRaises(util.ProbeError):
            preflight.check_usb_devices([], True)

    def test_after_the_open_this_process_must_own_the_device_and_its_claimed_interfaces(self):
        me = "pid 500, Python"

        def devices(owner=me, iface_owners=(me, me)):
            return preflight.parse_ioreg_usb(plistlib.dumps([self._plist(0x2357, 0x0604, owner=owner,
                                                                         iface_owners=iface_owners)]))

        preflight.check_owner_after_open(devices(), 500, (0, 1))
        preflight.check_owner_after_open(devices(iface_owners=(me, None)), 500, (0,))  # stage-a, pair: no SCO
        for found, claimed in ((devices(owner="pid 501, Python"), (0, 1)),       # someone else owns the device
                               (devices(owner=None), (0, 1)),                    # non-exclusive open
                               (devices(iface_owners=(me, "pid 9, X")), (0, 1)),
                               (devices(iface_owners=(me, None)), (0, 1)),       # SCO interface not ours
                               (devices(iface_owners=(me, "pid 9, X")), (0,)),   # unclaimed one held by another
                               (devices(owner="Python"), (0, 1)),                # no pid to read: fail closed
                               (devices() * 2, (0, 1))):
            with self.assertRaises(util.ProbeError):
                preflight.check_owner_after_open(found, 500, claimed)

    def test_after_the_open_the_owner_check_rereads_until_ownership_shows_then_gives_up(self):
        """macOS 27.2.1 showed the interfaces' owner late (empty 75 ms after claimInterface): re-read, never pass early."""
        me = "pid 500, Python"
        late = preflight.parse_ioreg_usb(plistlib.dumps([self._plist(0x2357, 0x0604, owner=me, iface_owners=(None, None))]))
        owned = preflight.parse_ioreg_usb(plistlib.dumps([self._plist(0x2357, 0x0604, owner=me, iface_owners=(me, me))]))
        now = [0.0]

        def sleep(s):
            now[0] += s

        reads = iter([late, late, owned])
        _dongle, waited = preflight.require_owned_after_open(500, (0, 1), read=lambda: next(reads), sleep=sleep,
                                                             clock=lambda: now[0])
        self.assertAlmostEqual(waited, 0.2)
        now[0] = 0.0
        with self.assertRaises(util.ProbeError):
            preflight.require_owned_after_open(500, (0, 1), read=lambda: late, sleep=sleep, clock=lambda: now[0])
        self.assertGreaterEqual(now[0], 2.0)

    def test_the_owner_check_logs_each_new_registry_state_and_names_a_missing_interface(self):
        """2026-12-02: two starts failed with "owner nobody" and left no registry evidence behind. Each distinct
        read is logged (ids, owners, user-client creator pids), repeats are not, and a missing interface is named."""
        me = "pid 500, Python"

        def read_of(iface_owners, iface_ids=(11, 12), drop=None):
            entry = self._plist(0x2357, 0x0604, owner=me, iface_owners=iface_owners, clients=["Google Chrome"])
            entry["IORegistryEntryID"] = 10
            entry["kUSBCurrentConfiguration"] = 1
            entry["IORegistryEntryChildren"][-1]["IOUserClientCreator"] = "pid 9849, Google Chrome"
            for iface, rid in zip(entry["IORegistryEntryChildren"], iface_ids):
                iface["IORegistryEntryID"] = rid
                iface["IORegistryEntryChildren"] = [{"IOObjectClass": "AppleUSBHostInterfaceUserClient",
                                                     "IORegistryEntryName": "Python", "IOUserClientCreator": me}]
            if drop is not None:
                del entry["IORegistryEntryChildren"][drop]
            return preflight.parse_ioreg_usb(plistlib.dumps([entry]))

        now, notes = [0.0], []

        def sleep(s):
            now[0] += s

        reads = iter([read_of((None, None))] * 3 + [read_of((me, me), iface_ids=(21, 22))])
        preflight.require_owned_after_open(500, (0, 1), read=lambda: next(reads), sleep=sleep,
                                           clock=lambda: now[0], note=notes.append)
        self.assertEqual(len(notes), 2, "the first read and the one that changed, not the repeats")
        self.assertIn("device id=...000010", notes[0])
        self.assertIn("interface 0 id=+1 owner=nobody children=[AppleUSBHostInterfaceUserClient by pid 500, Python]",
                      notes[0])
        self.assertIn("device children=[AppleUSBHostDeviceUserClient by pid 9849, Google Chrome]", notes[0])
        self.assertIn("interface 1 id=+12 owner=pid 500, Python", notes[1])
        with self.assertRaises(util.ProbeError) as raised:
            preflight.check_owner_after_open(read_of((me, me), drop=1), 500, (0, 1))
        self.assertIn("interface 1 is not in the registry", str(raised.exception))
        self.assertEqual(preflight.adapter_snapshot([]), "0 adapters in the registry")

    def test_the_registry_is_read_with_properties_of_every_entry_and_interfaces_are_not_devices(self):
        """2026-12-02: without -l ioreg printed no interface number, owner or user-client creator, so the after-open
        check refused two good starts with "owner nobody". With -l an interface also carries idVendor/idProduct:
        it must not count as a second adapter. The entry below is today's real -l read, cut to the keys used."""
        from unittest import mock

        done = mock.Mock(returncode=0, stdout=b"")
        with mock.patch.object(preflight.subprocess, "run", return_value=done) as run:
            preflight.run_ioreg()
        self.assertIn("-l", run.call_args.args[0])
        real = {"IOObjectClass": "IOUSBHostDevice", "idVendor": 0x2357, "idProduct": 0x0604, "IORegistryEntryID": 4295357349,
                "kUSBCurrentConfiguration": 1, "USB Product Name": "TP-Link UB500 Adapter", "locationID": 0x14100000,
                "IORegistryEntryChildren": [
                    {"IOObjectClass": "AppleUSBHostDeviceUserClient", "IORegistryEntryName": "Google Chrome",
                     "IORegistryEntryID": 4295357357, "IOUserClientCreator": "pid 9849, Google Chrome"},
                    {"IOObjectClass": "IOUSBHostInterface", "bInterfaceNumber": 0, "idVendor": 9047, "idProduct": 1540,
                     "IORegistryEntryID": 4295357411},
                    {"IOObjectClass": "IOUSBHostInterface", "bInterfaceNumber": 1, "idVendor": 9047, "idProduct": 1540,
                     "IORegistryEntryID": 4295357412}]}
        devices = preflight.parse_ioreg_usb(plistlib.dumps([real]))
        self.assertEqual(len(devices), 1)
        self.assertEqual([i["number"] for i in devices[0]["interfaces"]], [0, 1])
        notes = []
        preflight.check_usb_devices(devices, note=notes.append)  # Chrome alone: passes with a note
        self.assertEqual(len(notes), 1)
        self.assertEqual(preflight.adapter_snapshot(devices),
                         "config=1 device id=...357349 owner=nobody; interface 0 id=+62 owner=nobody children=[]; "
                         "interface 1 id=+63 owner=nobody children=[]; "
                         "device children=[AppleUSBHostDeviceUserClient by pid 9849, Google Chrome]")

    def test_the_real_registry_shape_with_the_service_holding_the_adapter(self):
        """The 2026-12-01 registry (pids as N): Python owns the device and both interfaces, Chrome has a user client."""
        me = "pid 321, Python"
        entry = self._plist(0x2357, 0x0604, owner=me, iface_owners=(me, me), clients=["Python", "Google Chrome"])
        entry["kUSBCurrentConfiguration"] = 1
        devices = preflight.parse_ioreg_usb(plistlib.dumps([entry]))
        preflight.check_owner_after_open(devices, 321, (0, 1))
        with self.assertRaises(util.ProbeError):  # a second process must not open what the service holds
            preflight.check_usb_devices(devices, True, note=self.fail)

    def test_an_adapter_not_in_usb_configuration_1_is_refused_before_any_usb_open(self):
        """Bumble would call setConfiguration(1), which this program forbids: stop early with a clear message."""
        def devices(config):
            entry = self._plist(0x2357, 0x0604)
            if config is not None:
                entry["kUSBCurrentConfiguration"] = config
            return preflight.parse_ioreg_usb(plistlib.dumps([entry]))

        preflight.check_usb_devices(devices(1), note=self.fail)
        preflight.check_usb_devices(devices(None), note=self.fail)  # key absent: unconfigured, a stage sets 1
        preflight.check_usb_devices(devices(0), note=self.fail)
        with self.assertRaises(util.ProbeError) as raised:
            preflight.check_usb_devices(devices(2), note=self.fail)
        self.assertIn("configuration 2", str(raised.exception))

    REAL = Path(__file__).parent / "fixtures" / "ioreg_ub500_real.xml"

    def test_the_real_adapter_record_parses_despite_a_control_byte_in_its_name(self):
        """Captured on the Air (serial scrubbed): the product name holds a raw 0x03, which is not legal XML."""
        raw = self.REAL.read_bytes()
        self.assertIn(b"\x03", raw)
        devices = preflight.parse_ioreg_usb(raw)
        self.assertEqual([(d["vid"], d["pid"]) for d in devices], [(0x2357, 0x0604)])
        self.assertEqual(devices[0]["name"], "TP-LinkUR=00 Adapter")
        self.assertIsNone(devices[0]["configuration"])
        self.assertEqual(preflight.location_to_usb_path(devices[0]["location"]), "0-1")

    def test_chrome_holding_a_non_exclusive_client_on_the_real_record_passes_with_a_note(self):
        """The real record has no interfaces yet; Google Chrome holds a non-exclusive device-level user client."""
        devices = preflight.parse_ioreg_usb(self.REAL.read_bytes())
        self.assertEqual(devices[0]["device_clients"], ["AppleUSBHostDeviceUserClient (Google Chrome)"])
        self.assertEqual((devices[0]["device_owner"], devices[0]["interfaces"]), (None, []))
        notes = []
        dongle, _ = preflight.check_usb_devices(devices, note=notes.append)
        self.assertIsNone(dongle["configuration"])
        self.assertEqual(len(notes), 1)
        self.assertIn("Google Chrome", notes[0])

    def test_firmware_needs_files_and_expected_hashes(self):
        fw = self.tmp / "fw"
        fw.mkdir()
        cfg = {"firmware_dir": str(fw), "expected_sha256": {}}
        self.assertFalse(preflight.check_firmware(cfg)[0])  # missing file
        data = b"not real firmware"
        (fw / "rtl8761bu_fw.bin").write_bytes(data)
        self.assertFalse(preflight.check_firmware(cfg)[0])  # missing expected hash is a FAIL
        cfg["expected_sha256"]["rtl8761bu_fw.bin"] = "0" * 64
        self.assertFalse(preflight.check_firmware(cfg)[0])  # wrong hash
        cfg["expected_sha256"]["rtl8761bu_fw.bin"] = hashlib.sha256(data).hexdigest()
        self.assertTrue(preflight.check_firmware(cfg)[0])  # config file is optional
        (fw / "rtl8761bu_config.bin").write_bytes(b"c")
        self.assertFalse(preflight.check_firmware(cfg)[0])  # present config needs its own hash

    def test_ffmpeg_round_trip(self):
        frames, level = preflight.ffmpeg_round_trip()
        self.assertGreater(frames, 100)
        self.assertGreater(level, 1000)


if __name__ == "__main__":
    unittest.main()
