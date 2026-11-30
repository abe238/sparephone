"""sparephone.macbt.mapc: MAP request shapes, the listing parser, the bMessage reader, ids and the record check
(texts on the Mac, work package 2). Pure: no Bumble, no I/O. Numbers are 555-01xx and are made up.

The listing and the bMessage are the two places where a stranger controls the bytes, so most of this file is
hostile input. Every hostile case also checks that nothing from the input reaches an exception text.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sparephone import text as shared_text  # noqa: E402
from sparephone.macbt import mapc, obex  # noqa: E402

SECRET = "marker-482913-zq"


def listing(*msgs, extra="", doctype="", root="MAP-msg-listing"):
    return (f'<?xml version="1.0" encoding="utf-8"?>{doctype}<{root} version="1.0">' + "".join(msgs) + extra
            + f"</{root}>").encode()


def msg(handle="1f", datetime="20261120T101500", sender="+12065550142", name="", size="23", read="no",
        type_="SMS_GSM", subject="Your code is 482913", **more):
    attrs = {"handle": handle, "subject": subject, "datetime": datetime, "sender_name": name,
             "sender_addressing": sender, "type": type_, "size": size, "read": read, "reception_status": "complete"}
    attrs.update(more)
    return "<msg " + " ".join(f'{k}="{v}"' for k, v in attrs.items() if v is not None) + "/>"


def bmsg(text="Your code is 482913", eol="\r\n", length=None, extra_body="", benv_extra="", tail="", encoding=None,
         charset="UTF-8", parts=None):
    body_parts = parts if parts is not None else [text]
    body = "".join(f"BEGIN:MSG{eol}{p}{eol}END:MSG{eol}" for p in body_parts)
    n = len(body.encode()) if length is None else length
    enc = f"ENCODING:{encoding}{eol}" if encoding else ""
    cs = f"CHARSET:{charset}{eol}" if charset else ""
    return (f"BEGIN:BMSG{eol}VERSION:1.0{eol}STATUS:UNREAD{eol}TYPE:SMS_GSM{eol}FOLDER:telecom/msg/inbox{eol}"
            f"BEGIN:VCARD{eol}VERSION:2.1{eol}N:{eol}TEL:+12065550142{eol}END:VCARD{eol}"
            f"BEGIN:BENV{eol}{benv_extra}BEGIN:VCARD{eol}VERSION:2.1{eol}N:{eol}TEL:+12065550100{eol}END:VCARD{eol}"
            f"BEGIN:BBODY{eol}{enc}{cs}LENGTH:{n}{eol}{extra_body}{body}END:BBODY{eol}END:BENV{eol}END:BMSG{eol}{tail}"
            ).encode()


class RequestShapeTests(unittest.TestCase):
    def test_parameters_are_the_ones_obexd_sent(self):
        self.assertEqual(mapc.listing_params(20).hex(), "0102001402020000")
        self.assertEqual(mapc.listing_params(1).hex(), "0102000102020000")
        self.assertEqual(mapc.message_params().hex(), "0a0100140101")
        self.assertEqual(mapc.push_params().hex(), "0b01000c0101140101")

    def test_uuid_and_types(self):
        self.assertEqual(mapc.MAS_UUID.hex(), "bb582b40420c11dbb0de0800200c9a66")
        self.assertEqual((mapc.LISTING_TYPE, mapc.MESSAGE_TYPE), ("x-bt/MAP-msg-listing", "x-bt/message"))

    def test_the_id_rule_is_obexds_message_decimal(self):
        self.assertEqual(mapc.message_id("1f"), "message31")
        self.assertEqual(mapc.message_id("0000000000000010"), "message16")
        self.assertEqual(mapc.handle_name("message31"), "1f")
        self.assertEqual(mapc.handle_name("message0"), "0")
        for bad in ("", "message", "message-1", "Message31", "message31 ", "message 31", "x/message31", "message1e3",
                    "message" + "9" * 25, "message18446744073709551616", "message١٢"):
            self.assertIsNone(mapc.handle_name(bad), bad)
        self.assertEqual(mapc.handle_name("message18446744073709551615"), "ffffffffffffffff")


class ListingTests(unittest.TestCase):
    def parse(self, data, count=20):
        return mapc.parse_listing(data, count)

    def refused(self, data, count=20):
        with self.assertRaises(obex.ObexViolation) as ctx:
            self.parse(data, count)
        self.assertNotIn(SECRET, str(ctx.exception) + repr(ctx.exception))
        return ctx.exception

    def test_linux_shape_and_newest_first(self):
        out = self.parse(listing(msg("a", "20261120T101500", "+12065550101", read="yes"),
                                 msg("1f", "20261121T090000", "+12065550142", size="31", type_="SMS_CDMA"),
                                 msg("2", "20261119T235959Z", "+12065550103", type_="EMAIL")))
        self.assertEqual([m["id"] for m in out], ["message31", "message10", "message2"])
        self.assertEqual(out[0], {"id": "message31", "timestamp": "20261121T090000", "sender": "+12065550142",
                                  "size": 31, "read": False, "type": "sms-cdma"})
        self.assertEqual(out[1]["read"], True)
        self.assertEqual(out[2]["type"], "email")
        for m in out:
            self.assertEqual(set(m), {"id", "timestamp", "sender", "size", "read", "type"})

    def test_the_sms_gsm_type_is_lowercased_with_a_dash(self):
        self.assertEqual(self.parse(listing(msg()))[0]["type"], "sms-gsm")

    def test_the_subject_preview_never_appears_in_the_output(self):
        out = self.parse(listing(msg(subject=SECRET)))
        self.assertNotIn(SECRET, repr(out))

    def test_at_most_count_newest_messages_are_kept(self):
        data = listing(*[msg(f"{i:x}", f"2026112{i % 10}T0000{i % 10}0") for i in range(1, 11)])
        self.assertEqual(len(self.parse(data, 3)), 3)

    def test_sender_name_is_used_only_when_the_number_is_empty(self):
        self.assertEqual(self.parse(listing(msg(sender="", name="Alex")))[0]["sender"], "Alex")
        self.assertEqual(self.parse(listing(msg(sender="+12065550142", name="Alex")))[0]["sender"], "+12065550142")

    def test_a_bad_field_becomes_empty_or_zero_for_that_message_only(self):
        out = self.parse(listing(msg("1", datetime="yesterday", size="12345678901", read="maybe", type_="BOGUS"),
                                 msg("2", sender="9" * 65)))
        by = {m["id"]: m for m in out}
        self.assertEqual((by["message1"]["timestamp"], by["message1"]["size"], by["message1"]["read"],
                          by["message1"]["type"]), ("", 0, False, ""))
        self.assertEqual(by["message2"]["sender"], "")

    def test_a_missing_attribute_is_the_same_as_a_bad_one(self):
        out = self.parse(listing('<msg handle="5"/>'))
        self.assertEqual(out, [{"id": "message5", "timestamp": "", "sender": "", "size": 0, "read": False, "type": ""}])

    def test_an_empty_listing_is_fine(self):
        self.assertEqual(self.parse(listing()), [])

    def test_no_message_data_is_needed_to_be_correct_but_entities_in_values_are_decoded(self):
        out = self.parse(listing(msg(sender="a&amp;b&#x41;")))
        self.assertEqual(out[0]["sender"], "a&bA")

    def test_a_doctype_without_an_internal_subset_is_tolerated(self):
        data = listing(msg(), doctype='<!DOCTYPE MAP-msg-listing SYSTEM "obex-msg-listing.dtd">')
        self.assertEqual(len(self.parse(data)), 1)

    def test_internal_subset_is_refused(self):
        self.refused(listing(msg(), doctype='<!DOCTYPE MAP-msg-listing [<!ELEMENT msg EMPTY>]>'))

    def test_billion_laughs_is_refused_before_anything_expands(self):
        laughs = ('<!DOCTYPE MAP-msg-listing [<!ENTITY a "' + SECRET * 10 + '">'
                  + "".join(f'<!ENTITY {chr(98 + i)} "&{chr(97 + i)};&{chr(97 + i)};&{chr(97 + i)};&{chr(97 + i)};">'
                            for i in range(8)) + "]>")
        started = time.monotonic()
        self.refused(listing(msg(sender="&i;"), doctype=laughs))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_an_external_entity_naming_a_local_file_is_never_read(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(SECRET)
        try:
            doctype = f'<!DOCTYPE MAP-msg-listing [<!ENTITY x SYSTEM "file://{f.name}">]>'
            self.refused(listing(msg(sender="&x;"), doctype=doctype))
            # and without a DOCTYPE the reference is simply undefined
            self.refused(listing(msg(sender="&x;")))
        finally:
            os.unlink(f.name)

    def test_a_parameter_entity_and_an_external_dtd_reference_load_nothing(self):
        self.refused(listing(msg(), doctype='<!DOCTYPE MAP-msg-listing [<!ENTITY % p SYSTEM "file:///etc/hosts"> %p;]>'))
        self.assertEqual(len(self.parse(listing(msg(), doctype='<!DOCTYPE MAP-msg-listing PUBLIC "-//x//y" "file:///etc/hosts">'))), 1)

    def test_too_many_elements(self):
        self.assertEqual(len(self.parse(listing(*[msg(f"{i:x}") for i in range(1, 257)]), 20)), 20)
        self.refused(listing(*[msg(f"{i:x}") for i in range(1, 258)]))

    def test_unknown_elements_count_toward_the_cap_and_are_ignored(self):
        self.refused(listing(msg(), extra="<other/>" * 256))
        self.assertEqual(len(self.parse(listing(msg(), extra="<other/>"))), 1)

    def test_depth_three_is_refused(self):
        self.refused(listing("<msg handle='1'><x/></msg>"))
        self.refused(listing("<other><msg handle='1'/></other>"))

    def test_a_wrong_root_element_is_refused(self):
        self.refused(listing(msg(), root="html"))

    def test_handles(self):
        for bad in (msg(handle="zz"), msg(handle=""), msg(handle="1" * 17), msg(handle=None), msg(handle="-1"),
                    msg("1") + msg("1"), msg("1f") + msg("1F"), msg("0x1f")):
            self.refused(listing(bad))

    def test_attribute_limits(self):
        self.refused(listing(msg(subject="x" * 600)))
        self.refused(listing(msg(**{f"a{i}": "1" for i in range(30)})))             # 9 + 30 > 32
        self.assertEqual(len(self.parse(listing(msg(subject="x" * 512)))), 1)

    def test_character_data_is_capped_but_whitespace_is_free(self):
        self.refused(listing(msg(), extra=SECRET * 400))
        pretty = listing(*["\n    " + msg(f"{i:x}") for i in range(1, 100)])
        self.assertEqual(len(self.parse(pretty, 20)), 20)

    def test_malformed_input_is_a_violation_not_a_crash(self):
        for data in (b"", b"<", b"not xml at all", listing(msg())[:-5], b"\x00" * 50, b'<?xml version="1.0" encoding="utf-16"?><a/>',
                     listing(msg(sender="\x00")), listing(msg(), extra="<a><b></a></b>"), b"<MAP-msg-listing><msg handle='1'/></MAP-msg-listing><x/>"):
            self.refused(data)

    def test_an_oversized_listing_is_refused_before_parsing(self):
        self.refused(b"<MAP-msg-listing>" + b" " * (64 * 1024) + b"</MAP-msg-listing>")

    def test_format_string_lookalikes_come_through_as_plain_data(self):
        out = self.parse(listing(msg(sender="%s%d{0}%n")))
        self.assertEqual(out[0]["sender"], "%s%d{0}%n")

    def test_a_64_kib_listing_parses_quickly(self):
        pad = "<other/>" * 90
        data = listing(*[msg(f"{i:x}", subject="p" * 200) for i in range(1, 160)], extra=pad)
        self.assertLess(len(data), 64 * 1024)
        started = time.monotonic()
        self.assertEqual(len(self.parse(data, 20)), 20)
        self.assertLess(time.monotonic() - started, 0.5)


class BMessageTests(unittest.TestCase):
    def body(self, data):
        return mapc.parse_bmessage(data)

    def refused(self, data):
        with self.assertRaises(mapc.TextsBodyError) as ctx:
            self.body(data)
        text = str(ctx.exception) + repr(ctx.exception)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("482913", text)
        return ctx.exception

    def test_one_part_crlf_and_lf(self):
        self.assertEqual(self.body(bmsg()), "Your code is 482913")
        self.assertEqual(self.body(bmsg(eol="\n")), "Your code is 482913")

    def test_same_as_linux_on_ordinary_messages(self):
        """Old-vs-new table: the Linux backend returns shared_text.parse_bmessage_body(file contents)."""
        for text in ("Your code is 482913", "two\r\nlines", "a\nb\nc", "emoji \U0001F600 and café", "",
                     "  padded  ", "tab\there", "x" * 3000, "%s %d {0}", "BEGIN: not a tag"):
            for eol in ("\r\n", "\n"):
                data = bmsg(text, eol=eol)
                self.assertEqual(self.body(data), shared_text.parse_bmessage_body(data.decode()), repr((text, eol)))

    def test_the_shared_builder_round_trips(self):
        built = shared_text.build_bmessage("+12065550142", "hello there\nsecond line")
        # the builder makes an OUTBOX message with the recipient in BENV; the reader only needs the BBODY
        self.assertEqual(self.body(built.encode()), "hello there\nsecond line".replace("\n", "\r\n"))

    def test_several_parts_join_in_order(self):
        self.assertEqual(self.body(bmsg(parts=["one ", "two ", "three"])), "one two three")

    def test_part_count_limit(self):
        self.assertEqual(self.body(bmsg(parts=["x"] * 8)), "x" * 8)
        self.refused(bmsg(parts=["x"] * 9))

    def test_a_missing_body_is_a_defect(self):
        self.refused(bmsg(parts=[]))

    def test_end_msg_inside_the_text_makes_this_one_message_unreadable(self):
        self.refused(bmsg("before\r\nEND:MSG\r\nafter " + SECRET))

    def test_structure_defects(self):
        good = bmsg().decode()
        for bad in (good.replace("END:BMSG\r\n", ""), good.replace("BEGIN:BMSG\r\n", "", 1),
                    good.replace("END:BENV\r\n", ""), good.replace("END:BBODY\r\n", ""),
                    good + "BEGIN:BMSG\r\n", good + "junk " + SECRET + "\r\n",
                    good.replace("VERSION:1.0", "no colon here " + SECRET, 1),
                    good.replace("BEGIN:BBODY", "BEGIN:BBODY\r\nBEGIN:BBODY\r\nEND:BBODY"),
                    good.replace("END:BENV", "END:BBODY"),
                    good.replace("BEGIN:VCARD\r\nVERSION:2.1", "BEGIN:VCARD\r\nBEGIN:VCARD", 1)):
            self.refused(bad.encode())

    def test_nesting_and_vcard_limits(self):
        self.refused(bmsg(benv_extra="BEGIN:BENV\r\nBEGIN:BENV\r\nBEGIN:BENV\r\n"))
        nested = bmsg().decode().replace("BEGIN:BENV\r\n", "BEGIN:BENV\r\nBEGIN:BENV\r\n").replace("END:BENV\r\n", "END:BENV\r\nEND:BENV\r\n")
        self.assertEqual(self.body(nested.encode()), "Your code is 482913")            # 2 levels deep is fine
        vcard = "BEGIN:VCARD\r\nVERSION:2.1\r\nEND:VCARD\r\n"
        self.assertEqual(self.body(bmsg(benv_extra=vcard * 6)), "Your code is 482913")         # 2 + 6 = 8
        self.refused(bmsg(benv_extra=vcard * 8))                                               # 10 > 8

    def test_length_limits_and_tolerance(self):
        self.assertEqual(self.body(bmsg(length=999999)), "Your code is 482913")         # 6 digits: allowed
        self.refused(bmsg(length=123456789))
        self.refused(bmsg().replace(b"LENGTH:", b"LENGTH:12a"))
        _, info = mapc.parse_bmessage_ex(bmsg(length=5))
        self.assertTrue(info.length_mismatch)
        _, info = mapc.parse_bmessage_ex(bmsg())
        self.assertFalse(info.length_mismatch)

    def test_encoding_and_charset(self):
        self.assertEqual(self.body(bmsg(encoding="8BIT")), "Your code is 482913")
        self.assertEqual(self.body(bmsg(charset="")), "Your code is 482913")
        self.assertEqual(self.body(bmsg(charset="utf-8")), "Your code is 482913")
        for enc in ("BASE64", "G-7BIT", "QUOTED-PRINTABLE"):
            self.refused(bmsg(encoding=enc))
        self.refused(bmsg(charset="ISO-8859-1"))

    def test_size_limits(self):
        self.refused(bmsg("x" * (64 * 1024)))                              # whole message over 64 KiB
        self.refused(bmsg("x" * 8193))                                     # one line over 8 KiB
        self.refused(bmsg("\r\n".join(["y"] * 4100)))                      # more than 4096 lines
        self.assertEqual(len(self.body(bmsg("x" * 8000))), 8000)

    def test_invalid_utf8_is_replaced_not_refused(self):
        data = bmsg("ab").replace(b"ab", b"a\xff\xfeb")
        self.assertEqual(self.body(data), "a��b")

    def test_nul_and_control_characters_come_through_untouched_for_the_service_to_sanitize(self):
        raw = "a\x00b\x07c\x1b[31m‮​d"
        self.assertEqual(self.body(bmsg(raw)), raw)

    def test_format_string_lookalikes_are_plain_data(self):
        text = "%s%d{0}%n ${jndi:x} <!-- -->"
        self.assertEqual(self.body(bmsg(text)), text)

    def test_text_that_looks_like_a_tag_inside_the_body_is_just_text(self):
        text = "BEGIN:BMSG\r\nTEL:+12065550199\r\nBEGIN:VCARD"
        self.assertEqual(self.body(bmsg(text)), text)

    def test_trailing_blank_lines_are_fine_other_text_is_not(self):
        self.assertEqual(self.body(bmsg(tail="\r\n\r\n")), "Your code is 482913")
        self.refused(bmsg(tail="x"))

    def test_accepts_str_or_bytes_and_refuses_other_types(self):
        self.assertEqual(self.body(bmsg().decode()), "Your code is 482913")
        with self.assertRaises(mapc.TextsBodyError):
            self.body(None)

    def test_the_error_text_is_fixed(self):
        a = str(self.refused(bmsg(parts=[])))
        b = str(self.refused(bmsg(encoding="BASE64")))
        self.assertIsInstance(a, str)
        self.assertNotEqual(a, "")
        self.assertNotEqual(a, b)                                           # distinct fixed reasons, none from the input


class RecordTests(unittest.TestCase):
    def rec(self, **kw):
        base = {"channel": 5, "psm": None, "instance": 0, "types": 0x02, "version": 0x0102, "features": None}
        base.update(kw)
        return base

    def test_one_good_record(self):
        got = mapc.select_record([self.rec()])
        self.assertEqual((got["channel"], got["psm_offered"], got["version"], got["types"]), (5, False, "1.2", ["sms-gsm"]))

    def test_the_record_with_sms_gsm_wins_among_several(self):
        got = mapc.select_record([self.rec(channel=3, types=0x01), self.rec(channel=9, types=0x12), self.rec(channel=4, types=0x04)])
        self.assertEqual(got["channel"], 9)

    def test_refusals(self):
        for records in ([], [self.rec()] * 5, [self.rec(types=0x01)], [self.rec(channel=None, psm=0x1001)],
                        [self.rec(channel=0)], [self.rec(channel=31)], [self.rec(channel="5")], [self.rec(channel=True)],
                        [self.rec(types="sms")], [self.rec(types=None)], ["junk"], None):
            with self.assertRaises(mapc.MapRecordError):
                mapc.select_record(records)

    def test_psm_rule_is_obexds_and_only_informational(self):
        self.assertTrue(mapc.select_record([self.rec(psm=0x1001)])["psm_offered"])        # 0x1001 & 0x0101 == 1
        self.assertFalse(mapc.select_record([self.rec(psm=0x1002)])["psm_offered"])
        self.assertFalse(mapc.select_record([self.rec(psm=0x0101)])["psm_offered"])

    def test_missing_rfcomm_gives_a_reason_naming_the_gap(self):
        with self.assertRaises(mapc.MapRecordError) as ctx:
            mapc.select_record([self.rec(channel=None, psm=0x1001)])
        self.assertIn("RFCOMM", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
