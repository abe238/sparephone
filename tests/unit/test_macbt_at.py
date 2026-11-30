"""sparephone.macbt.at: allowlist, dial and DTMF builders, response vetting, parsers.
Pure functions: no Bumble, no I/O. Phone numbers are fictitious (555-01xx)."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import policy  # noqa: E402
from sparephone.macbt import at  # noqa: E402

GOOD = "+12065550100"


class AllowlistTests(unittest.TestCase):
    def test_allowed_forms(self):
        for cmd in ("AT+BRSF=438", "AT+BAC=2,1", "AT+BAC=1", "AT+CIND=?", "AT+CIND?", "AT+CMER=3,,,1", "AT+BCS=2",
                    "ATA", "AT+CHUP", "AT+VGS=15", "AT+VGS=0", "AT+CLIP=1", "AT+CLCC", "AT+VTS=5", "AT+VTS=*",
                    "AT+VTS=#", "AT+VTS=A", "AT+VTS=D", "ATD+12065550100;", "ATD2065550100;", "ATD1234567;",
                    "ATD" + "1" * 15 + ";"):
            self.assertEqual(at.check_service_at(cmd), cmd)

    def test_every_command_on_the_probes_list_is_on_this_list_with_digits_pinned_to_ascii(self):
        """The two lists are a comment-only contract otherwise (review simplify step 8): read the probe's source."""
        source = (ROOT / "mac" / "bumble-probe" / "probe" / "hf.py").read_text()
        block = source.split("ALLOWED_AT = tuple(")[1].split("\n)\n")[0]
        probe = [m.replace("\\d", "[0-9]") for m in re.findall(r'r"([^"]+)"', block)]
        self.assertGreaterEqual(len(probe), 9)
        ours = {p.pattern for p in at.ALLOWED_AT}
        for pattern in probe:
            self.assertIn(pattern, ours)

    def test_refused_forms(self):
        for cmd in ("ATD911;", "ATD+120655;", "ATD;;", "ATD+12065550100;\r", "ATD+12065550100;\n", "ATD>1;",
                    "ATD" + "1" * 16 + ";", "ATD+" + "1" * 6 + ";", "ATD+12065550100", "ATD12065550100",
                    "AT+BLDN", "AT+VTS=12", "AT+VTS=E", "AT+VTS=", "AT+CHLD=1", "AT+CCWA=1", "AT+BVRA=1",
                    "AT+CMEE=1", "AT+NREC=0", "AT+BCC", "AT+BIND=1", "AT+VGS=16", "AT+CLIP=0", "AT+CLCC=1",
                    "ATA\rATD", "AT+CHUP;ATD+12065550100;", "atd+12065550100;", "", None, b"ATA", 7,
                    "ATD+١٢٣٤٥٦٧;"):
            with self.assertRaises(at.DisallowedAtCommand, msg=repr(cmd)):
                at.check_service_at(cmd)

    def test_non_ascii_digits_never_match_the_probe_style_patterns(self):
        with self.assertRaises(at.DisallowedAtCommand):
            at.check_service_at("AT+BRSF=٤٣٨")

    def test_emergency_copy_is_a_superset_of_policy(self):
        self.assertTrue(policy.EMERGENCY <= at.EMERGENCY_COPY)

    def test_every_emergency_entry_is_refused_directly_in_every_shape(self):
        # check_service_at is called directly: no policy function sits in front of it.
        for entry in sorted(policy.EMERGENCY | at.EMERGENCY_COPY):
            shapes = {entry, "+" + entry}
            for width in range(7, 16):
                padded = entry.rjust(width, "0")
                shapes.update({padded, "+" + padded})
            for digits in shapes:
                with self.assertRaises(at.DisallowedAtCommand, msg=digits):
                    at.check_service_at(f"ATD{digits};")

    def test_the_membership_check_is_independent_of_the_length_check(self):
        # Every real entry is under 7 digits, so the length rule alone refuses them. Patch in a 7-digit
        # entry to prove the frozen-copy lookup itself still refuses, padded or not.
        from unittest import mock
        patched = at.EMERGENCY_COPY | {"1234567"}
        with mock.patch.object(at, "EMERGENCY_COPY", patched):
            for digits in ("1234567", "+1234567", "00001234567"):
                with self.assertRaises(at.DisallowedAtCommand, msg=digits):
                    at.check_service_at(f"ATD{digits};")
            self.assertEqual(at.check_service_at("ATD1234568;"), "ATD1234568;")

    def test_short_and_padded_short_numbers_are_refused(self):
        for digits in ("1911", "0000112", "+0000911", "911911", "0000000", "000000000"):
            with self.assertRaises(at.DisallowedAtCommand, msg=digits):
                at.check_service_at(f"ATD{digits};")

    def test_national_and_international_prefixes_that_are_not_emergency_pass_like_policy(self):
        # Same answer as policy.validate_dial: a prefix alone does not make a number an emergency number.
        for n in ("0119111234", "2065550100", "+447700900123"):
            self.assertEqual(at.check_service_at(f"ATD{n};"), f"ATD{n};")
            self.assertEqual(policy.validate_dial(n), n)


class BuilderTests(unittest.TestCase):
    def test_dial_command(self):
        self.assertEqual(at.dial_command(GOOD), "ATD+12065550100;")
        self.assertEqual(at.dial_command("+1 (206) 555-0100"), "ATD+12065550100;")
        self.assertEqual(at.dial_command("2065550100"), "ATD2065550100;")

    def test_dial_refusals_carry_before_push_and_no_number(self):
        for number in ("911", "+911", "112", "0000911", "+1206", "12345", "", "abc", "+12065550100;ATA", "*21*5550100#",
                       "+" + "1" * 16, None, "+1206555\n0100;ATD911", 12065550100):
            with self.assertRaises(at.DialRefused, msg=repr(number)) as ctx:
                at.dial_command(number)
            self.assertTrue(ctx.exception.before_push)
            self.assertNotIn("206", str(ctx.exception))
            self.assertNotIn("206", ctx.exception.refusal_reason)

    def test_vts_command(self):
        self.assertEqual(at.vts_command("7"), "AT+VTS=7")
        self.assertEqual(at.vts_command("#"), "AT+VTS=#")
        for d in ("12", "E", "", None, 5, "\n"):
            with self.assertRaises(at.DisallowedAtCommand, msg=repr(d)):
                at.vts_command(d)


def ok_vet(code, params, **kw):
    return at.vet(b"x", code, params, **kw)


IND = [{0, 1}, {0, 1, 2, 3}, {0, 1, 2}]  # call, callsetup, callheld


class VetTests(unittest.TestCase):
    def test_ciev(self):
        self.assertIsNone(ok_vet("+CIEV", [b"2", b"1"], indicators=IND))
        self.assertIsNone(ok_vet("+CIEV", [b"1", b"0"], indicators=IND))
        for params in ([b"0", b"1"], [b"99", b"1"], [b"4", b"1"], [b"1_0", b"1"], [b"2", b"4"], [b"2", b"1_0"],
                       [b"2"], [b"2", b"1", b"1"], [[b"2"], b"1"], [b"-1", b"1"], [b"", b"1"], [b"\xd9\xa1", b"1"]):
            self.assertIsNotNone(ok_vet("+CIEV", params, indicators=IND), params)
        self.assertIsNotNone(ok_vet("+CIEV", [b"1", b"1"], indicators=None))  # before the list is known
        self.assertIsNotNone(ok_vet("+CIEV", [b"1", b"1"], indicators=[]))

    def test_cind_read(self):
        self.assertIsNone(ok_vet("+CIND", [b"0", b"0", b"0"], pending="AT+CIND?", indicators=IND))
        for params in ([b"0", b"0"], [b"0", b"0", b"0", b"0"], [b"0", b"0", b"1_0"], [b"0", [b"0"], b"0"],
                       [b"0", b"9", b"0"], [b"0", b"0", b"100"]):
            self.assertIsNotNone(ok_vet("+CIND", params, pending="AT+CIND?", indicators=IND), params)
        self.assertIsNotNone(ok_vet("+CIND", [b"0"], pending="AT+CIND?", indicators=None))

    def test_cind_test_response_is_left_to_the_probe(self):
        nested = [[b"call", [b"0", b"1"]], [b"callsetup", [b"0-3"]]]
        self.assertIsNone(ok_vet("+CIND", nested, pending="AT+CIND=?"))
        self.assertIsNotNone(ok_vet("+CIND", nested))  # not pending: nested lists are not allowed

    def test_clip(self):
        self.assertIsNone(ok_vet("+CLIP", [b"+12065550100", b"145"]))
        self.assertIsNone(ok_vet("+CLIP", [b"", b"128"]))
        self.assertIsNone(ok_vet("+CLIP", [b"2065550100", b"128", b"", b"", b"Name", b"0"]))
        self.assertIsNone(ok_vet("+CLIP", [b"2065550100", b"128", b"", b"", b"", b""]))  # validity empty: absent
        self.assertIsNone(ok_vet("+CLIP", [b"2065550100", b"128", b"", b"", b"", b"1"]))  # withheld: well formed
        bad = {
            "bell": [b"20\x0765", b"128"],
            "escape": [b"\x1b[31m", b"128"],
            "rtl": ["‮1234".encode(), b"128"],
            "33 digits": [b"1" * 33, b"128"],
            "missing type": [b"+12065550100"],
            "type underscore": [b"2065550100", b"1_45"],
            "type empty": [b"2065550100", b""],
            "type 4 digits": [b"2065550100", b"1450"],
            "validity 3": [b"2065550100", b"128", b"", b"", b"", b"3"],
            "7 params": [b"2065550100", b"128", b"", b"", b"", b"0", b"x"],
            "alpha too long": [b"2065550100", b"128", b"", b"", b"A" * 65, b"0"],
            "nested": [[b"2065550100"], b"128"],
            "star in type": [b"2065550100", b"*"],
        }
        for label, params in bad.items():
            self.assertIsNotNone(ok_vet("+CLIP", params), label)

    def test_clcc(self):
        base = [b"1", b"1", b"4", b"0", b"0"]
        self.assertIsNone(ok_vet("+CLCC", base))
        self.assertIsNone(ok_vet("+CLCC", base + [b"+12065550100", b"145"]))
        self.assertIsNone(ok_vet("+CLCC", base + [b"2065550100", b"128", b"alpha", b"1", b"0"]))  # 10 params
        self.assertIsNotNone(ok_vet("+CLCC", base + [b"2065550100", b"128", b"a", b"1", b"0", b"x"]))  # 11
        for label, params in {
            "stat 6": [b"1", b"1", b"6", b"0", b"0"],
            "idx 0": [b"0", b"1", b"4", b"0", b"0"],
            "idx 8": [b"8", b"1", b"4", b"0", b"0"],
            "dir not numeric": [b"1", b"x", b"4", b"0", b"0"],
            "dir 2": [b"1", b"2", b"4", b"0", b"0"],
            "mode 3": [b"1", b"1", b"4", b"3", b"0"],
            "mpty 2": [b"1", b"1", b"4", b"0", b"2"],
            "too few": [b"1", b"1", b"4", b"0"],
            "oversized number": base + [b"1" * 33, b"128"],
            "bad number": base + [b"12 34", b"128"],
            "number without type slot is fine but bad type is not": base + [b"2065550100", b"1_28"],
            "alpha too long": base + [b"2065550100", b"128", b"A" * 65],
            "underscore idx": [b"1_0", b"1", b"4", b"0", b"0"],
        }.items():
            self.assertIsNotNone(ok_vet("+CLCC", params), label)

    def test_clcc_reply_limits(self):
        seen = set()
        for i in range(1, 8):
            self.assertIsNone(ok_vet("+CLCC", [str(i).encode(), b"1", b"4", b"0", b"0"], clcc_seen=seen), i)
        self.assertIsNotNone(ok_vet("+CLCC", [b"1", b"1", b"4", b"0", b"0"], clcc_seen=seen))  # duplicate and eighth
        seen = {1}
        self.assertIsNotNone(ok_vet("+CLCC", [b"1", b"1", b"4", b"0", b"0"], clcc_seen=seen))
        seen = set(range(1, 8))
        self.assertIsNotNone(ok_vet("+CLCC", [b"7", b"1", b"4", b"0", b"0"], clcc_seen=seen))

    def test_other_codes(self):
        self.assertIsNone(ok_vet("RING", []))
        self.assertIsNone(ok_vet("RING", [b""]))
        self.assertIsNotNone(ok_vet("RING", [b"1"]))
        for code, good, bad in (("+VGS", [b"15"], [b"16"]), ("+VGM", [b"0"], [b"1_0"]), ("+BSIR", [b"1"], [b"2"]),
                                ("+BCS", [b"3"], [b"4"])):
            self.assertIsNone(ok_vet(code, good), code)
            self.assertIsNotNone(ok_vet(code, bad), code)
            self.assertIsNotNone(ok_vet(code, good + good), code)
        self.assertIsNone(ok_vet("+BCS", [b"1"]))
        self.assertIsNotNone(ok_vet("+BCS", [b"0"]))

    def test_status_codes(self):
        for code in ("OK", "ERROR", "+CME ERROR"):
            self.assertIsNotNone(ok_vet(code, [b""]), code)  # nothing pending: stray
            self.assertIsNone(ok_vet(code, [b""], pending="AT+CLCC"), code)
            self.assertIsNone(ok_vet(code, [b""], quarantine=True), code)
        self.assertIsNotNone(ok_vet("OK", [b"1"], pending="ATA"))
        self.assertIsNone(ok_vet("+CME ERROR", [b"30"], pending="ATD+12065550100;"))
        for code in ("BUSY", "NO CARRIER", "NO ANSWER", "DELAYED", "BLACKLISTED"):
            self.assertIsNone(ok_vet(code, [b""]), code)  # unsolicited is not a trip
            self.assertIsNone(ok_vet(code, [], pending="ATD+12065550100;"), code)
            self.assertIsNotNone(ok_vet(code, [b"x"]), code)

    def test_unknown_but_well_formed_codes_pass_and_hostile_ones_do_not(self):
        self.assertIsNone(ok_vet("+BTRH", [b"0"]))
        self.assertIsNone(ok_vet("+CCWA", [b"2065550100", b"128"]))
        for code in ("", "1234567890", "+", "lower", "+X" + "A" * 40, "A\x07", "A‮", "+CLIP\r"):
            self.assertIsNotNone(ok_vet(code, []), repr(code))
        self.assertIsNotNone(ok_vet("+BTRH", [[b"0"]]))                 # nested list
        self.assertIsNotNone(ok_vet("+BTRH", [b"0"] * 17))              # too many

    def test_line_cap_and_parenthesized_lists(self):
        self.assertIsNone(at.vet(b"x" * 256, "RING", []))
        self.assertIsNotNone(at.vet(b"x" * 257, "RING", []))
        self.assertIsNotNone(at.vet(b"x" * 300, "+CIEV", [b"2", b"1"], indicators=IND))
        self.assertIsNotNone(ok_vet("+CLIP", [[b"2065550100", b"128"]]))  # a parenthesized parameter list
        self.assertIsNotNone(at.vet("text", "RING", []))                 # raw must be bytes

    def test_reasons_are_fixed_text_without_peer_bytes(self):
        hostile = [b"5551234567890", b"\x07"]
        for code, params in (("+CLIP", hostile), ("+CLCC", hostile), ("+CIEV", hostile), ("+VGS", hostile)):
            reason = ok_vet(code, params, indicators=IND)
            self.assertIsNotNone(reason)
            self.assertNotIn("5551234567890", reason)

    def test_vet_never_raises(self):
        for params in (None, 5, [None], [object()], "x"):
            self.assertIsNotNone(at.vet(b"x", "+CLIP", params))
        self.assertIsNotNone(at.vet(None, "+CLIP", []))


class ParseTests(unittest.TestCase):
    def test_clcc_parse(self):
        e = at.parse_clcc([b"2", b"1", b"4", b"0", b"0", b"12065550100", b"145"])
        self.assertEqual((e.idx, e.direction, e.stat, e.state, e.number, e.number_type),
                         (2, "incoming", 4, "incoming", "+12065550100", 145))
        e = at.parse_clcc([b"1", b"0", b"3", b"0", b"0", b"+12065550100", b"145"])
        self.assertEqual((e.direction, e.state, e.number), ("outgoing", "alerting", "+12065550100"))
        e = at.parse_clcc([b"1", b"0", b"0", b"0", b"0"])
        self.assertEqual((e.number, e.number_type, e.state), ("", None, "active"))
        e = at.parse_clcc([b"1", b"1", b"4", b"0", b"0", b"2065550100", b"128"])
        self.assertEqual(e.number, "2065550100")  # not 145: no + added
        for stat, name in enumerate(("active", "held", "dialing", "alerting", "incoming", "waiting")):
            self.assertEqual(at.parse_clcc([b"1", b"1", str(stat).encode(), b"0", b"0"]).state, name)
        with self.assertRaises(ValueError):
            at.parse_clcc([b"1", b"1", b"6", b"0", b"0"])

    def test_clip_parse(self):
        c = at.parse_clip([b"12065550100", b"145"])
        self.assertEqual((c.number, c.withheld), ("+12065550100", False))
        self.assertFalse(at.parse_clip([b"2065550100", b"128", b"", b"", b"", b"0"]).withheld)
        self.assertTrue(at.parse_clip([b"", b"128", b"", b"", b"", b"1"]).withheld)
        self.assertTrue(at.parse_clip([b"", b"128", b"", b"", b"", b"2"]).withheld)
        with self.assertRaises(ValueError):
            at.parse_clip([b"2065550100"])


class HiddenCallerListTests(unittest.TestCase):
    """An iPhone lists a caller who hides the number as '+CLCC: 1,1,4,0,0,,,' (seen on the first live run)."""
    LINE = [b"1", b"1", b"4", b"0", b"0", b"", b"", b""]

    def test_an_empty_number_with_an_empty_type_is_accepted(self):
        self.assertIsNone(at.vet(b"", "+CLCC", list(self.LINE)))
        entry = at.parse_clcc(list(self.LINE))
        self.assertEqual((entry.number, entry.number_type, entry.state, entry.direction),
                         ("", None, "incoming", "incoming"))

    def test_an_empty_type_next_to_a_number_still_trips(self):
        line = list(self.LINE)
        line[5] = b"+12065550101"
        self.assertEqual(at.vet(b"", "+CLCC", line), "call list number type malformed")
        self.assertEqual(at.vet(b"", "+CLCC", self.LINE[:6] + [b"x"]), "call list number type malformed")

    def test_an_outgoing_line_with_no_number_and_no_type_still_trips(self):
        line = list(self.LINE)
        line[1], line[2] = b"0", b"2"       # outgoing, dialing: the agent's own dial always has a number
        self.assertEqual(at.vet(b"", "+CLCC", line), "call list number type malformed")

    def test_a_hidden_caller_answered_on_the_handset_is_still_accepted(self):
        line = list(self.LINE)
        line[2] = b"0"                      # active
        self.assertIsNone(at.vet(b"", "+CLCC", line))


class NormalizeTests(unittest.TestCase):
    def test_only_the_whole_speaker_volume_line_is_rewritten(self):
        self.assertEqual(at.normalize(b"+VGS=7", "+VGS=7", []), ("+VGS", [b"7"]))
        self.assertEqual(at.normalize(b"+VGS=15", "+VGS=15", [b""]), ("+VGS", [b"15"]))
        self.assertEqual(at.normalize(b"+VGM=0", "+VGM=0", []), ("+VGM", [b"0"]))
        self.assertEqual(at.normalize(b"+VGM=15", "+VGM=15", [b""]), ("+VGM", [b"15"]))
        for raw, code, params in ((b"+VGS: 7", "+VGS", [b"7"]), (b"+VGS=7::junk", "+VGS=7", [b""]),
                                  (b"+VGS=7:", "+VGS=7", [b""]), (b"+VGS=123", "+VGS=123", []),
                                  (b"+VGM=7::junk", "+VGM=7", [b""]), (b"+VGM=123", "+VGM=123", []),
                                  (b"+VGM=", "+VGM=", []), (b"+VGB=3", "+VGB=3", []),
                                  (b"+VGS=", "+VGS=", []), (b"+BSIR=1", "+BSIR=1", []),
                                  (b"+CIEV=2,1", "+CIEV=2,1", []), (b"VGS=7", "VGS=7", []),
                                  (None, "+VGS=7", []), (b"+VGS=7", None, []), (b"+VGS=7", "+VGS=7", None)):
            self.assertEqual(at.normalize(raw, code, params), (code, params), raw)

    def test_the_rewritten_form_is_still_range_checked(self):
        self.assertIsNone(at.vet(b"+VGS=15", *at.normalize(b"+VGS=15", "+VGS=15", [])))
        self.assertEqual(at.vet(b"+VGS=16", *at.normalize(b"+VGS=16", "+VGS=16", [])), "volume report malformed")
        self.assertEqual(at.vet(b"+VGS=7", "+VGS=7", []), "response code malformed")
        self.assertIsNone(at.vet(b"+VGM=15", *at.normalize(b"+VGM=15", "+VGM=15", [])))
        self.assertEqual(at.vet(b"+VGM=16", *at.normalize(b"+VGM=16", "+VGM=16", [])), "volume report malformed")
        self.assertEqual(at.vet(b"+VGM=7", "+VGM=7", []), "response code malformed")

    def test_a_command_name_never_carries_its_argument(self):
        for cmd, name in (("ATD+12065550101;", "ATD"), ("AT+VTS=#", "AT+VTS"), ("AT+VTS=A", "AT+VTS"),
                          ("AT+CLCC", "AT+CLCC"), ("ATA", "ATA"), ("AT+CLIP=1", "AT+CLIP"), (None, "none"),
                          ("", "none")):
            self.assertEqual(at.command_name(cmd), name)


class LineShapeTests(unittest.TestCase):
    def test_no_letter_or_digit_of_the_input_survives(self):
        raw = b'\r\n+CLIP: "+12025550199",145,,,"Jo Doe"\r\n'
        shape = at.line_shape(raw)
        self.assertEqual(shape, 'len=%d [\\r\\n+AAAA: "+99999999999",999,,,"Aa Aaa"\\r\\n]' % len(raw))
        for secret in ("CLIP", "2025550199", "Jo", "Doe"):
            self.assertNotIn(secret, shape)

    def test_empty_long_and_odd_input(self):
        self.assertEqual(at.line_shape(b""), "len=0 []")
        self.assertTrue(at.line_shape(b"A" * 300).endswith("..."))
        self.assertEqual(at.line_shape(b"\x00\xff_"), "len=3 [^~.]")
        self.assertEqual(at.line_shape(None), "len=? [unreadable]")


class NoBumbleTests(unittest.TestCase):
    def test_module_imports_no_bumble_usb_or_probe(self):
        src = (ROOT / "sparephone" / "macbt" / "at.py").read_text()
        for word in ("bumble", "usb1", "probe", "asyncio"):
            self.assertNotIn(f"import {word}", src)
            self.assertNotIn(f"from {word}", src)
        self.assertNotIn("policy", src.split("def check_service_at")[1].split("def dial_command")[0])


if __name__ == "__main__":
    unittest.main()
