"""The code masker never shows what the first masker hid.

The first masker (kept below as the reference, copied unchanged) hid 4 to 8 digit groups and 6 to 8 character
tokens in any message that had a cue word. The second one dropped a code when another number followed it ("Your
code is 482913, 5 minutes"): a safety regression. This test runs both over hand-written and generated bodies and
fails on any body where the first one hid a group and the second one shows it.
"""
import collections
import itertools
import random
import re
import unittest
from unittest import mock

from sparephone import text

# ---- the reference: the first masker, unchanged ----
_OLD_CODE_WORDS = re.compile(r"(?i)\b(code|codes|verification|verify|otp|one[- ]time|passcode|pass code|pin|"
                             r"2fa|two[- ]factor|security|login|log in|sign[- ]in|confirm\w*|authenticat\w*)\b")
_OLD_CODE = re.compile(r"(?<![\w$€£.,:/-])(?:\d[ -]?){3,7}\d(?![\w%.,:/-])|\b(?=[A-Z0-9]*\d)[A-Z0-9]{6,8}\b")


def old_spans(body):
    if not body or not _OLD_CODE_WORDS.search(body):
        return []
    return [(m.start(), m.end()) for m in _OLD_CODE.finditer(body)]


# What the review reproduced: each of these showed a code that the first masker hid.
REVIEW_BODIES = [
    "Your code is 482913, 5 minutes",
    "Ihr Code lautet 482913, 5 Minuten gueltig",
    "Your verification code is 482913 120 seconds left",
    "Your verification code: 482913 10:30",
    "Your login code 482913 12/05",
    "Your backup codes: 4829 1234 5678 9012",
    "Your code is 4829 5678 1234",
    "PIN: 1234, 5678",
    "Code 4829 - 5 min",
    "Your code is 482913 200",
    "Your code is 482913 2026",
    "Your code is 123-4567",
]
HAND = REVIEW_BODIES + [
    "Votre code est 482913, valable 10 minutes", "Tu codigo es 4829 y vence en 5 minutos",
    "Ihr Code: 482913 (gueltig 5 Min.)", "Your code 482913 (5 min)", "Your OTP is 482913; do not share",
    "Your code is 482913. Call 555-0100 if this was not you", "Code: 482 913, 10 min", "Code 482-913, 5 min",
    "Security code 48291357 - expires in 10 minutes", "2FA 482913 / 12:30", "Use 8HX4K2 to log in, 5 min",
    "Your PIN is 4829, or 5678 for the backup", "Verify: 4829, 5678, 1234", "Your code is 482913 on 11/30/2026",
    "Your code is 482913 at 10:30:15", "Your code $482913", "Your code is 482913%", "Confirm 482913 3.5 hours",
    "Login code 482913 v2.4.1", "code 4829 4829", "Your code: 4829 12", "Your one-time code is 4829 1234",
    "Your sign-in code is 482913 (206) 555-0100", "Verification code 482913 +1 206 555 0100",
    "G-482913 is your Google verification code, 5 min", "<#> 482913 is your code, 10 min", "Code: 12 34 56",
    "Your code 1234 5678", "Your code 1234-5678", "Your code 12345678 9", "Your code is 12.482913", "code 482913.5",
    "Your passcode 482913 USD 5", "Your code is ٤٨٢٩١٣, 5 min", "你的验证码是 482913，5分钟",
]

CODES = ["482913", "4829", "48291357", "482 913", "482-913", "123-4567", "8HX4K2", "٤٨٢٩١٣", "1234"]
CUES = ["Your code is {c}", "Your verification code: {c}", "PIN {c}", "Login code {c}", "{c} is your OTP",
        "Ihr Code lautet {c}", "Votre code de verification est {c}", "Security code {c}", "Confirm {c}"]
TAILS = ["", ".", ", 5 minutes", " 120 seconds left", " 10:30", " 12/05", " 2026", " - 5 min", ", 5678", " 5678",
         " 1234 5678 9012", " (5 min)", " 3.5 hours", " $15", " v2.4.1", " 200", "; do not share", " 12 34"]
HEADS = ["", "Lunch at 12:30. ", "Total $15.50. ", "Call 555-0100. ", "9 "]


def generated():
    rng = random.Random(20261130)
    combos = list(itertools.product(HEADS, CUES, CODES, TAILS))
    rng.shuffle(combos)
    return [h + cue.format(c=c) + t for h, cue, c, t in combos[:600]]


class TestNothingTheFirstMaskerHidIsShown(unittest.TestCase):
    def shown(self, body):
        """The digit groups that the first masker hid and the second one lets through (empty when all are hidden).
        Counted by value, so a group that is hidden in one place and legitimately shown in another is still right."""
        runs = lambda t: collections.Counter(re.findall(r"\d+", t))
        hidden_before = collections.Counter()
        for a, b in old_spans(body):
            hidden_before.update(runs(body[a:b]))
        allowed_to_remain = runs(body) - hidden_before
        left = runs(text.mask_codes(body))
        return sorted((left - allowed_to_remain).elements())

    def test_the_review_bodies_are_hidden(self):
        for body in REVIEW_BODIES:
            with self.subTest(body=body):
                self.assertEqual(self.shown(body), [])
                self.assertIn("[code hidden]", text.mask_codes(body))

    def test_hand_written_and_generated_bodies(self):
        bodies = list(dict.fromkeys(HAND + generated()))
        self.assertGreaterEqual(len(bodies), 200)
        compared = leaked = 0
        for body in bodies:
            old = old_spans(body)
            if not old:
                continue
            compared += 1
            gone = self.shown(body)
            leaked += bool(gone)
            self.assertEqual(gone, [], f"the first masker hid these digits, the second shows them: {body!r}")
        self.assertGreaterEqual(compared, 200, "too few bodies where the first masker hid something to compare")
        self.assertEqual(leaked, 0)

    def test_the_comparison_can_fail(self):
        """The check itself bites: a masker that hides nothing is caught on a body the first one hid."""
        body = "Your code is 482913, 5 minutes"
        self.assertEqual(self.shown(body), [])
        with mock.patch.object(text, "mask_codes", lambda t: t):
            self.assertEqual(self.shown(body), ["482913"])

    def test_ordinary_numbers_are_still_left_alone(self):
        for body in ("Lunch at 12:30 on 11/21, costs $15.50, call 206-555-0100", "Call +1 206 555 0100",
                     "Call (206) 555-0100", "Call 206 555 0100", "Meeting 2026-11-30 at 9", "Paid 1500 USD today"):
            with self.subTest(body=body):
                self.assertEqual(text.mask_codes(body), body)


if __name__ == "__main__":
    unittest.main()
