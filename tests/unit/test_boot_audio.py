"""boot_audio: the once-per-boot audio-stack restart WORKAROUND (2026-11-27:
after a cold boot WirePlumber's bluez monitor created no card for the phone;
a plain restart of the stack fixed it). Every guard has a test here."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import boot_audio as ba  # noqa: E402

READY_NO_CARD = {"status": "ok", "call": None, "other_calls": [], "unclaimed_call": False,
                 "link": {"telephony": False, "card": False, "obex": True, "map_session": True}}


def status(**over):
    s = {k: (dict(v) if isinstance(v, dict) else v) for k, v in READY_NO_CARD.items()}
    for k, v in over.items():
        if k in s["link"]:
            s["link"][k] = v
        else:
            s[k] = v
    return s


def facts(**over):
    f = {"status": status(), "phone_connected": True, "calls": None}
    f.update(over)
    return f


class TestDecide(unittest.TestCase):
    def test_the_race_fires(self):
        self.assertEqual(ba.decide(facts())[0], "restart")

    def test_unreadable_status_declines(self):
        self.assertEqual(ba.decide(facts(status=None)), ("decline", "status_unreadable: service status could not be read"))

    def test_a_missing_card_field_never_restarts(self):
        """Peer read: a status schema change must never turn into a restart."""
        st = status()
        del st["link"]["card"]
        self.assertEqual(ba.decide(facts(status=st)), ("decline", "no_card_field: status has no card field"))
        st2 = status()
        del st2["link"]
        self.assertEqual(ba.decide(facts(status=st2))[1].split(":")[0], "no_card_field")
        st3 = status(card=None)
        self.assertEqual(ba.decide(facts(status=st3))[1].split(":")[0], "no_card_field")

    def test_every_decline_reason_has_a_distinct_code(self):
        codes = set()
        for f in (facts(status=None), facts(status=status(call={"call_id": "x"})), facts(phone_connected=False),
                  facts(status=status(card=True, telephony=True), calls=0),
                  facts(status=status(telephony=True), calls=None)):
            codes.add(ba.decide(f)[1].split(":")[0])
        self.assertEqual(codes, {"status_unreadable", "call_up", "phone_not_connected", "no_race",
                                 "calls_unread"})

    def test_a_call_or_ring_declines(self):
        for st in (status(call={"call_id": "x", "state": "active"}),
                   status(other_calls=[{"state": "incoming", "call_id": "in-1"}]),
                   status(unclaimed_call=True)):
            action, why = ba.decide(facts(status=st))
            self.assertEqual(action, "decline")
            self.assertIn("call", why)

    def test_phone_not_connected_or_unknown_declines(self):
        for pc in (False, None):
            self.assertEqual(ba.decide(facts(phone_connected=pc))[0], "decline")

    def test_card_present_is_no_race(self):
        action, why = ba.decide(facts(status=status(card=True, telephony=True), calls=0))
        self.assertEqual(action, "decline")
        self.assertTrue(why.startswith("no_race:"))

    def test_the_watch_acts_when_only_another_bluetooth_device_has_a_card(self):
        """End to end through the card check: the speakers' card must not read as
        the phone's; the watch acts. With the phone's card it does not."""
        from sparephone import links
        phone, other = "40:00:00:00:00:01", "40:00:00:00:00:99"
        listing = f"1\tbluez_card.{other.replace(':', '_')}\tmodule-bluez5-device.c\n"
        card = links.phone_card_present(listing, phone)
        self.assertEqual(ba.decide(facts(status=status(card=card)))[0], "restart")
        listing += f"2\tbluez_card.{phone.replace(':', '_')}\tmodule-bluez5-device.c\n"
        card = links.phone_card_present(listing, phone)
        self.assertEqual(ba.decide(facts(status=status(card=card, telephony=True), calls=0))[1].split(":")[0],
                         "no_race")
        self.assertEqual(ba.decide(facts(status=status(card=None)))[1].split(":")[0], "no_card_field")

    def test_with_telephony_up_the_call_list_must_read_empty(self):
        for calls in (None, 1):
            action, why = ba.decide(facts(status=status(telephony=True), calls=calls))
            self.assertEqual(action, "decline", calls)
        self.assertEqual(ba.decide(facts(status=status(telephony=True), calls=0))[0], "restart")


class TestCallsOnAnyGateway(unittest.TestCase):
    """Review 2026-11-28, linux-audio G: the call count read only the gateway at
    .../ag1. A restart drops every phone's hands-free call, so a call on any
    gateway must stop it, whether or not the phone has a gateway."""

    ROOT = "/org/pipewire/Telephony"

    def busctl(self, gateways, fail=()):
        """gateways: path -> number of calls. fail: paths whose read fails."""
        import json
        from unittest import mock
        seen = []

        def run(argv, **kw):
            path, method = argv[5], argv[7]
            seen.append((path, method))
            if path in fail:
                raise OSError("read failed")
            if method == "GetModems":
                data = {p: {} for p in gateways}
            else:
                data = {f"{path}/call{i}": {} for i in range(gateways[path])}
            return mock.Mock(stdout=json.dumps({"type": "a{oa{sv}}", "data": [data]}), returncode=0)
        return mock.patch.object(ba.subprocess, "run", run), seen


    def test_the_shape_captured_on_the_live_machine_is_read_and_others_are_not_read_as_empty(self):
        """Re-verify: the GetModems shape busctl gives had never been captured. Measured on
        the live machine on 2026-11-28: a dict keyed by gateway path, with empty properties."""
        from unittest import mock
        live = '{"type":"a{oa{sv}}","data":[{"/org/pipewire/Telephony/ag1":{}}]}'
        calls = '{"type":"a{oa{sv}}","data":[{}]}'

        def run(cmd, **kw):
            return mock.Mock(stdout=live if "GetModems" in cmd else calls, returncode=0)
        with mock.patch.object(ba.subprocess, "run", side_effect=run):
            self.assertEqual(ba._call_count(), 0)
        for odd in ('{"type":"a(oa{sv})","data":[[["/org/pipewire/Telephony/ag1",{}]]]}',
                    '{"type":"as","data":[["ag1"]]}', '{"type":"s","data":["x"]}'):
            def run_odd(cmd, odd=odd, **kw):
                return mock.Mock(stdout=odd if "GetModems" in cmd else calls, returncode=0)
            with mock.patch.object(ba.subprocess, "run", side_effect=run_odd):
                self.assertIsNone(ba._call_count(), odd)             # not read: never "no calls"
    def test_a_call_on_a_gateway_other_than_ag1_is_counted(self):
        p, seen = self.busctl({self.ROOT + "/ag1": 0, self.ROOT + "/ag2": 1})
        with p:
            self.assertEqual(ba._call_count(), 1)
        self.assertEqual([m for _, m in seen], ["GetModems", "GetCalls", "GetCalls"])

    def test_the_only_gateway_need_not_be_ag1(self):
        p, _ = self.busctl({self.ROOT + "/ag3": 0})
        with p:
            self.assertEqual(ba._call_count(), 0)

    def test_no_gateway_is_no_calls(self):
        p, _ = self.busctl({})
        with p:
            self.assertEqual(ba._call_count(), 0)

    def test_any_failed_read_is_unknown(self):
        for fail in ((self.ROOT,), (self.ROOT + "/ag2",)):
            p, _ = self.busctl({self.ROOT + "/ag1": 0, self.ROOT + "/ag2": 1}, fail=fail)
            with p:
                self.assertIsNone(ba._call_count(), fail)

    def test_the_calls_are_read_without_the_phones_gateway(self):
        from unittest import mock
        with mock.patch.object(ba, "_status", return_value=status()), \
                mock.patch.object(ba, "_phone_connected", return_value=True), \
                mock.patch.object(ba, "_call_count", return_value=1):
            f = ba.LiveIO().gather()
        self.assertIs(f["status"]["link"]["telephony"], False)
        self.assertEqual(f["calls"], 1)
        self.assertEqual(ba.decide(f), ("decline", "gateway_call: a call is up on a hands-free gateway"))

    def test_an_unreadable_status_reads_no_calls(self):
        from unittest import mock
        count = mock.Mock(return_value=0)
        with mock.patch.object(ba, "_status", return_value=None), \
                mock.patch.object(ba, "_phone_connected", return_value=True), \
                mock.patch.object(ba, "_call_count", count):
            self.assertIsNone(ba.LiveIO().gather()["calls"])
        count.assert_not_called()

    def test_the_race_still_fires_with_no_call(self):
        """calls None here means not read (as in the older tests); a read that
        failed is the calls_unread fact, below."""
        for calls in (0, None):
            self.assertEqual(ba.decide(facts(calls=calls))[0], "restart", calls)

    def test_more_than_one_call_also_stops_the_restart(self):
        for calls in (1, 2, 5):
            self.assertEqual(ba.decide(facts(calls=calls))[1].split(":")[0], "gateway_call", calls)

    # ---- a list that could not be read, without the phone's gateway ----

    def gathered(self, run):
        from unittest import mock
        with mock.patch.object(ba, "_status", return_value=status()), \
                mock.patch.object(ba, "_phone_connected", return_value=True), \
                mock.patch.object(ba.subprocess, "run", run):
            return ba.LiveIO().gather()

    def bus(self, modems="ok", owner=True):
        """busctl with the other phone's gateway listed. modems: "ok" or "fail";
        its GetCalls always fails. owner: the reply to NameHasOwner, or
        "fail" / "odd" for a read that fails or has an unknown shape."""
        import json
        from unittest import mock

        def run(argv, **kw):
            method = argv[7]
            if method == "NameHasOwner":
                self.assertEqual(argv[4:7] + argv[8:], ["org.freedesktop.DBus", "/org/freedesktop/DBus",
                                                        "org.freedesktop.DBus", "s", "org.pipewire.Telephony"])
                if owner == "fail":
                    raise OSError("read failed")
                data = {} if owner == "odd" else [owner]
                return mock.Mock(stdout=json.dumps({"type": "b", "data": data}), returncode=0)
            if method == "GetModems" and modems == "ok":
                return mock.Mock(stdout=json.dumps({"type": "a{oa{sv}}", "data": [{self.ROOT + "/ag1": {}}]}))
            raise OSError("read failed")
        return run

    def test_an_unreadable_list_stops_the_restart_without_the_phones_gateway(self):
        """The reviewer's sequence: only another phone has a gateway (telephony
        false), no card, and the call read fails. Its call may be up."""
        for modems, owner in (("ok", True), ("fail", True), ("fail", "fail"), ("fail", "odd"), ("fail", 0),
                              ("fail", None), ("ok", False)):
            f = self.gathered(self.bus(modems, owner))
            self.assertIs(f["status"]["link"]["telephony"], False)
            self.assertIsNone(f["calls"], (modems, owner))
            self.assertEqual(ba.decide(f), ("decline", "gateways_unread: the hands-free call list could not be read"),
                             (modems, owner))

    def test_no_telephony_service_at_all_is_no_calls(self):
        """The race the watch exists for can leave no Telephony service: the bus
        says the name has no owner, so no gateway and no call exists."""
        f = self.gathered(self.bus("fail", False))
        self.assertEqual(f["calls"], 0)
        self.assertEqual(ba.decide(f)[0], "restart")

    def test_the_unread_rule_is_the_last_one(self):
        """Every older reason code keeps its place."""
        for f, code in ((facts(status=status(card=True), calls=None), "no_race"),
                        (facts(status=status(telephony=True), calls=None), "calls_unread"),
                        (facts(phone_connected=False, calls=None), "phone_not_connected")):
            f["calls_unread"] = True
            self.assertEqual(ba.decide(f)[1].split(":")[0], code)

    def test_all_reads_share_one_timeout(self):
        """The watch budgets 2 x BUSCTL_TIMEOUT per gather: one for BlueZ, one
        for every Telephony read together."""
        import json
        from unittest import mock
        clock, given = [100.0], []

        def run(argv, timeout=None, **kw):
            given.append(timeout)
            clock[0] += 2.0                                   # each read takes 2 s
            if argv[7] == "GetModems":
                return mock.Mock(stdout=json.dumps({"data": [{self.ROOT + f"/ag{i}": {} for i in (1, 2, 3)}]}))
            return mock.Mock(stdout=json.dumps({"data": [{}]}))
        with mock.patch.object(ba.subprocess, "run", run), \
                mock.patch.object(ba.time, "monotonic", lambda: clock[0]):
            ba._call_count()
        self.assertEqual(given[:3], [ba.BUSCTL_TIMEOUT, ba.BUSCTL_TIMEOUT - 2.0, ba.BUSCTL_TIMEOUT - 4.0])
        self.assertEqual(len(given), 4)                      # GetModems and three GetCalls
        self.assertLess(given[3], 1.0)                       # nothing left: the floor, not a new 5 s

    def test_the_name_is_asked_inside_the_same_timeout(self):
        from unittest import mock
        clock, given = [100.0], []

        def run(argv, timeout=None, **kw):
            given.append((argv[7], timeout))
            clock[0] += 2.0
            raise OSError("read failed")
        with mock.patch.object(ba.subprocess, "run", run), \
                mock.patch.object(ba.time, "monotonic", lambda: clock[0]):
            self.assertIsNone(ba._call_count())
        self.assertEqual(given, [("GetModems", ba.BUSCTL_TIMEOUT), ("NameHasOwner", ba.BUSCTL_TIMEOUT - 2.0)])


class TestLightStatus(unittest.TestCase):
    def test_the_watch_asks_for_the_light_status_and_falls_back(self):
        from unittest import mock
        seen = []

        def req(op, *a, **k):
            seen.append(op)
            if op == "watch_status":
                return {"status": "invalid_argument", "detail": "unknown op"}
            return {"status": "ok", "link": {}}
        with mock.patch("sparephone.client.request", req):
            self.assertEqual(ba._status()["status"], "ok")
        self.assertEqual(seen, ["watch_status", "status"])     # an older service: the full one


class TestBoundedLogSave(unittest.TestCase):
    """2026-11-28: the whole-boot dump was 102 MB, 12 s CPU and a 497 MB peak."""

    def test_the_save_is_bounded_by_time_and_lines_and_keeps_a_few_files(self):
        import os
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            calls = []

            def run(argv, **kw):
                calls.append(argv)
                return mock.Mock(stdout="x 40:00:00:00:00:01 y\n", returncode=0)
            with mock.patch.dict(os.environ, {"SPAREPHONE_STATE": d}), \
                    mock.patch.object(ba.subprocess, "run", run), \
                    mock.patch.object(ba, "_boot_id", return_value="bootX"):
                for i in range(ba.SAVE_KEEP + 3):
                    with mock.patch.object(ba.time, "time", return_value=1000 + i):
                        ba.LiveIO().save_logs()
            argv = calls[0]
            self.assertIn(f"--since=-{ba.SAVE_SINCE_MIN}min", argv)
            self.assertIn(f"--lines={ba.SAVE_MAX_LINES}", argv)
            files = sorted(Path(d, "boot-audio").glob("*.log"))
            self.assertEqual(len(files), ba.SAVE_KEEP)                   # old ones pruned
            self.assertEqual(files[-1].read_text(), "x <addr> y\n")      # masked
            self.assertEqual(oct(files[-1].stat().st_mode & 0o777), "0o600")


class TestSavedLogKeepsNoNumbers(unittest.TestCase):
    """Whole-codebase review 2026-11-28, linux-audio #2: with Bluetooth debug
    logging on, PipeWire logs every hands-free command (RFCOMM << / >>): caller
    numbers, dialed numbers, tones. The saved file must keep none of them."""

    def save(self, text):
        import os
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"SPAREPHONE_STATE": d}), \
                    mock.patch.object(ba.subprocess, "run",
                                      lambda argv, **kw: mock.Mock(stdout=text, returncode=0)), \
                    mock.patch.object(ba, "_boot_id", return_value="bootX"):
                ba.LiveIO().save_logs()
            (f,) = Path(d, "boot-audio").glob("*.log")
            return f.read_text()

    PRE = "Nov 28 10:00:00.123456 host wireplumber[1234]: "

    def test_hands_free_command_lines_are_left_out(self):
        from fakes import OWNER, STRANGER
        lines = [f"spa.bluez5.native: RFCOMM << +CLIP: \"{STRANGER}\",145",
                 f"spa.bluez5.native: RFCOMM >> ATD{OWNER};",
                 f"spa.bluez5.native: RFCOMM << +CLCC: 1,1,4,0,0,\"{STRANGER}\",145",
                 f"spa.bluez5.native: RFCOMM << +CCWA: \"{STRANGER}\",145",
                 f"+CLIP: \"{STRANGER}\",145",                       # a reply logged on a line of its own
                 "+CCWA: \"611\",129",
                 "spa.bluez5.native: RFCOMM >> AT+VTS=7",            # one tone of a PIN
                 "spa.bluez5.native: RFCOMM >> ATD611;",             # a short number
                 f"spa.bluez5.telephony: Dialing: \"{OWNER}\"",
                 "some other tool: sent ATD911; to the phone",
                 "spa.bluez5.native: Queueing command: AT+VTS=7",    # queued: logged without RFCOMM
                 f"spa.bluez5.native: Queueing command: ATD{OWNER};",
                 "spa.bluez5.native: Failed to parse number: 611"]
        out = self.save("".join(self.PRE + l + "\n" for l in lines))
        for secret in (OWNER, STRANGER, OWNER.lstrip("+"), STRANGER.lstrip("+"), "VTS", "611", "911",
                       "RFCOMM", "CLIP", "CLCC", "CCWA", "ATD", "Dialing",
                       "Queueing", "parse"):
            self.assertNotIn(secret, out, secret)
        self.assertIn(f"{len(lines)} line(s) left out", out)     # the reader can see that lines are missing

    def test_the_byte_dump_of_a_command_and_the_tone_line_are_left_out(self):
        """Re-verify of item 6: after each received command the plugin dumps its bytes on
        hex-only lines (a caller number in hex, bytes apart), and a rejected SendTones is
        logged at info level with its digits. Neither matched the command rule."""
        dump = ("Nov 28 10:00:00.000001 host wireplumber[1]: D spa.bluez5.native [backend-native.c:2585:rfcomm_event]:"
                "   0x7fb979ffa6a0: 0d 0a 2b 43 4c 49 50 3a 20 22 35 35 35 30 31 30 \n"
                "Nov 28 10:00:00.000002 host wireplumber[1]:   0x7fb979ffa6b0: 30 22 2c 31 32 39 0d 0a\n")
        tones = "Nov 28 10:00:01.000001 host wireplumber[1]: I spa.bluez5.native [backend-native.c:1858]: Failed to send tones: 1234\n"
        keep = "Nov 28 10:00:02.000001 host wireplumber[1]: D spa.bluez5 [bluez5-dbus.c:2350]: profiles 00000108 00000008 connectable:0000018c\n"
        out = self.save(self.PRE + dump + tones + keep)
        self.assertNotIn("35 35 35", out)
        self.assertNotIn("1234", out)
        self.assertIn("[bluez5-dbus.c:2350]: profiles ", out)        # other lines stay (their long digit runs masked)
        self.assertIn("3 line(s) left out", out)

    def test_the_profile_masks_stay_readable_and_a_number_on_that_line_is_still_masked(self):
        """The 7-digit backstop turned the two 8-digit profile masks into <number>: the
        saved log lost the very evidence it is kept for (seen on the reconnect fault)."""
        from fakes import STRANGER
        digits = STRANGER.lstrip("+")
        line = ("Nov 28 10:00:02.000001 host wireplumber[1]: D spa.bluez5 [bluez5-dbus.c:2350]: device 0x7f00: "
                "profiles 00000108 00000008 connectable:0000018c added:1 all:0\n")
        self.assertIn("profiles 00000108 00000008 connectable:", self.save(self.PRE + line))
        changed = "I spa.bluez5.device [bluez5-device.c:1621]: profiles changed to 00000108 00000000 (change 00000008)\n"
        self.assertIn("profiles changed to 00000108 00000000 (", self.save(self.PRE + changed))
        # a number elsewhere on such a line, before or after the masks, is masked as anywhere
        for odd in (f"caller {digits} profiles 00000108 00000008 ok\n",
                    f"profiles 00000108 00000008 then {digits}\n",
                    f"profiles {digits} 00000008\n",                 # not two 8-digit masks: no exemption
                    f"profiles 00000108 0000000{digits}\n"):
            out = self.save(self.PRE + odd)
            self.assertNotIn(digits, out, odd)

    def test_a_number_on_any_other_line_is_masked(self):
        from fakes import OWNER, STRANGER
        out = self.save(self.PRE + f"call from {STRANGER} to {OWNER.lstrip('+')} ok\n")
        self.assertEqual(out, self.PRE + "call from <number> to <number> ok\n")

    def test_the_backstop_starts_at_seven_digits(self):
        """Local and national numbers are shorter than the two in fakes.py. Six
        digits stay on purpose: pids, node ids and microseconds are that long."""
        from fakes import STRANGER
        digits = STRANGER.lstrip("+")
        for n in range(7, len(digits) + 1):
            self.assertEqual(self.save(self.PRE + f"peer {digits[:n]} seen\n"),
                             self.PRE + "peer <number> seen\n", n)
        self.assertEqual(self.save(self.PRE + f"peer {digits[:6]} seen\n"),
                         self.PRE + f"peer {digits[:6]} seen\n")

    def test_only_a_newline_ends_a_line(self):
        """Any other separator inside a hands-free line must not cut it in two,
        with one half dropped and the half that holds the number kept."""
        for sep in ("\x1c", "\x1d", "\x1e", "\x0b", "\x0c", "\x85", "\u2028", "\u2029", "\r"):
            out = ba.scrub(self.PRE + f"RFCOMM << {sep}\"611\",129\n" + self.PRE + "plain\n")
            self.assertNotIn("611", out, repr(sep))
            self.assertIn("plain\n", out)
            self.assertIn("1 line(s) left out", out)

    def test_ordinary_lines_timestamps_and_address_masking_survive(self):
        text = (self.PRE + "s-monitors: created device 40:00:00:00:00:01 id 57\n"
                + self.PRE + "spa.bluez5: Not activating device /org/bluez/hci0/dev_40_00_00_00_00_01\n"
                + self.PRE + "pw.node: (bluez_card-88) latency 256/48000, 123456 us\n")
        out = self.save(text)
        self.assertEqual(out, text.replace("40:00:00:00:00:01", "<addr>").replace("40_00_00_00_00_01", "<addr>"))

    def test_nothing_left_out_adds_no_note(self):
        self.assertEqual(self.save(self.PRE + "plain\n"), self.PRE + "plain\n")


class TestDebugDropInLogsNoHandsFreeCommands(unittest.TestCase):
    """linux-audio #2: the journal cannot be cleaned by this app, so no file we
    ship may raise the log level of PipeWire's Bluetooth plugin (its topics are
    spa.bluez5 and spa.bluez5.*; .native logs every RFCOMM line at debug)."""
    ROOT = Path(__file__).resolve().parents[2]
    TOPICS = ("spa.bluez5", "spa.bluez5.native", "spa.bluez5.telephony", "spa.bluez5.ofono",
              "spa.bluez5.hsphfpd", "spa.bluez5.device")

    def debug_values(self):
        import re
        found = []
        for top in ("config", "systemd", "bin"):
            for f in sorted((self.ROOT / top).rglob("*")):
                if not f.is_file():
                    continue
                for line in f.read_text(errors="replace").splitlines():
                    if line.lstrip().startswith("#"):
                        continue
                    for m in re.finditer(r"(?:WIREPLUMBER|PIPEWIRE)_DEBUG=([^\s\"']+)", line):
                        found.append((f.name, m.group(1)))
        return found

    def test_no_shipped_debug_setting_reaches_the_bluetooth_plugin(self):
        import fnmatch
        found = self.debug_values()
        self.assertTrue(found, "the debug drop-in is expected to exist (or delete this test with it)")
        for name, value in found:
            for part in value.split(","):
                pattern, _, level = part.rpartition(":")
                if not pattern:                               # the global level: the default (2), no higher
                    self.assertLessEqual(int(level) if level.isdigit() else 9, 2, (name, part))
                    continue
                for topic in self.TOPICS:
                    self.assertFalse(fnmatch.fnmatchcase(topic, pattern), (name, part, topic))


class TestInstallRefreshesAnInstalledDebugDropIn(unittest.TestCase):
    """A debug drop-in installed before 2026-11-28 raises the Bluetooth plugin
    to debug and keeps writing numbers to the journal. The plain install must
    replace an installed copy with the shipped one, and must not install one
    where there is none. The script is never run here: its text is pinned."""
    SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "install-audio-watch"
    NAME = "sparephone-boot-debug.conf"

    def default_branch(self):
        text = self.SCRIPT.read_text()
        self.assertEqual(text.count("\nesac\n"), 1)
        return [l.strip() for l in text.split("\nesac\n")[1].splitlines()]

    def test_an_installed_copy_is_replaced_before_anything_can_stop_the_script(self):
        lines = self.default_branch()
        guard = f'if [ -e "$DROP/{self.NAME}" ]; then'
        self.assertIn(guard, lines)
        i = lines.index(guard)
        end = lines.index("fi", i)
        body = lines[i + 1:end]
        self.assertIn(f'install -m 0644 "$REPO/config/systemd/wireplumber.service.d/{self.NAME}" "$DROP/"', body)
        self.assertIn("systemctl --user daemon-reload", body)
        self.assertTrue(any(l.startswith("echo ") and "WirePlumber's next start" in l for l in body), body)
        for l in lines[:i]:                                   # nothing before it can leave the script
            self.assertFalse("exit" in l and not l.startswith("#"), l)
        # (a drop-in installed under an earlier file name is replaced in place by the sidecar's hook, run before this
        # guard)
        self.assertIn("hook legacy_debug_dropin", lines[:i])

    def test_the_copy_is_installed_nowhere_else_without_being_asked(self):
        """Only inside the guard (and --debug-on): a plain install never turns
        debug logging on by itself."""
        lines = self.default_branch()
        spans = []
        for name in (self.NAME,):
            i = lines.index(f'if [ -e "$DROP/{name}" ]; then')
            spans.append((i, lines.index("fi", i)))
        for n, l in enumerate(lines):
            if self.NAME in l and not l.startswith("#"):
                self.assertTrue(any(a <= n < b for a, b in spans), l)


class TestInstallPicksTheCheckout(unittest.TestCase):
    """A fresh install has one checkout; this machine has a deployed copy beside
    it. Only `--where` is run: it prints the choice and changes nothing."""
    SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "install-audio-watch"

    def where(self, home, live=None, script=None):
        env = {"HOME": str(home), "PATH": os.environ["PATH"]}
        if live is not None:
            env["SPAREPHONE_LIVE"] = live
        r = subprocess.run(["bash", str(script or self.SCRIPT), "--where"], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout.strip()

    def copy_into(self, home, name):
        dest = Path(home) / name / "bin"
        dest.mkdir(parents=True)
        shutil.copy(self.SCRIPT, dest / "install-audio-watch")
        return dest / "install-audio-watch"

    def test_one_checkout_under_home_runs_from_itself(self):
        with tempfile.TemporaryDirectory() as home:
            script = self.copy_into(home, "sparephone")
            self.assertEqual(self.where(home, script=script), (0, "%h/sparephone"))
            self.assertEqual(sorted(p.name for p in Path(home).iterdir()), ["sparephone"])   # nothing written

    def test_a_home_reached_through_a_symlink_is_still_the_home(self):
        """/home on another volume, or macOS's temp folder: the script's own path
        is resolved, HOME is not (red before: the full path, not %h/...)."""
        with tempfile.TemporaryDirectory() as base:
            real = Path(base).resolve() / "real-home"
            real.mkdir()
            link = Path(base) / "home-link"
            link.symlink_to(real)
            script = self.copy_into(real, "sparephone")
            self.assertEqual(self.where(link, script=link / "sparephone" / "bin" / "install-audio-watch"),
                             (0, "%h/sparephone"))
            self.assertEqual(self.where(link, script=script), (0, "%h/sparephone"))
            (real / "sparephone-live").mkdir()
            self.assertEqual(self.where(link, script=script), (0, "%h/sparephone-live"))
            self.assertEqual(self.where(link, live=str(real / "sparephone")), (0, "%h/sparephone"))
            self.assertEqual(self.where(link, live=str(link / "not" / "there")), (0, "%h/not/there"))

    def test_a_deployed_copy_is_preferred_as_before(self):
        with tempfile.TemporaryDirectory() as home:
            script = self.copy_into(home, "sparephone")
            (Path(home) / "sparephone-live").mkdir()
            self.assertEqual(self.where(home, script=script), (0, "%h/sparephone-live"))

    def test_the_variable_wins_and_a_path_outside_home_is_written_in_full(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as other:
            (Path(home) / "sparephone-live").mkdir()
            self.assertEqual(self.where(home, live=other), (0, str(Path(other).resolve())))
            self.assertEqual(self.where(home, live=str(Path(home) / "x" / "y")), (0, "%h/x/y"))
            self.assertEqual(self.where(home, live="relative/path")[0], 2)

    def test_the_unit_is_written_from_that_choice(self):
        text = self.SCRIPT.read_text()
        self.assertIn('sed "s#%h/$FAM/#$RUN_FROM/#g"', text)
        self.assertIn('[ -x "$LIVE/bin/$WATCH_EXE" ]', text)
        self.assertIn("WATCH_EXE=sparephone-audio-watch", text)


if __name__ == "__main__":
    unittest.main()
