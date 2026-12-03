"""en_check: the suspect detector the ear's parakeet+en engine uses to decide on an English recheck, the stock
hallucination filter, and the choice between Parakeet's and Whisper's text. The drift examples are real outputs
of Parakeet v3 on phone audio (2026-12-01)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone.voice import en_check as ec  # noqa: E402


class TestWordList(unittest.TestCase):
    def test_list_has_5000_lowercase_words(self):
        words = ec.common_words()
        self.assertEqual(len(words), 5000)
        self.assertTrue(all(w.isascii() and w.isalpha() and w == w.lower() for w in words))
        for w in ("thursday", "sure", "hundred", "neither", "yeah", "email"):
            self.assertIn(w, words)


class TestSuspect(unittest.TestCase):
    def test_real_drifts_are_suspect(self):
        for text in ("čtyři", "Muntaa jonä hähäästi", "Punk Illea Árt Ilöndrák.",
                     "Zachodam.", "Neibert.", "ne"):
            self.assertTrue(ec.suspect(text), text)

    def test_ordinary_english_turns_are_not(self):
        for text in ("Yeah.", "I can come by on Thursday.", "We would need to see it first.", "There's no charge.",
                     "Sorry, could you say that again? I said noon twice.", "It doesn't matter to us.", "Uh my brother.",
                     "The visit is fifty dollars and it's credited towards the job.", "Monday at nine a",
                     "We we do the work ourselves.", "I'm sure.", "Okay.", "mhm", ""):
            self.assertFalse(ec.suspect(text), text)

    def test_digits_and_spelled_letters_are_neutral(self):
        self.assertFalse(ec.suspect("$100 and yes."))
        self.assertFalse(ec.suspect("12"))
        self.assertFalse(ec.suspect("T o x at example dot com."))

    def test_one_or_two_words_must_all_be_common(self):
        self.assertTrue(ec.suspect("Brindlecrest Drainage."))
        self.assertFalse(ec.suspect("Brindlecrest drainage here, this is the office."))

    def test_under_half_common_is_suspect(self):
        self.assertTrue(ec.suspect("the zorbulak frintle quazzo"))
        self.assertFalse(ec.suspect("the zorbulak is here"))

    def test_regular_forms_and_contractions_count(self):
        for w in ("features", "dollars", "stopped", "running", "doesn't", "can't", "won't", "they're", "cities"):
            self.assertTrue(ec.is_common(w), w)

    def test_known_miss_is_documented(self):
        self.assertFalse(ec.suspect("None features."))          # a drift onto common words is not caught


class TestHallucination(unittest.TestCase):
    def test_stock_phrase_on_a_short_turn(self):
        self.assertTrue(ec.stock_hallucination("Thank you.", 1400, "Zachodam."))
        self.assertTrue(ec.stock_hallucination("Thanks for watching!", 900))

    def test_stock_phrase_on_a_longer_turn_unrelated_to_parakeet(self):
        self.assertTrue(ec.stock_hallucination("Thank you.", 2800, "ne"))

    def test_stock_phrase_on_a_longer_turn_parakeet_also_heard(self):
        self.assertFalse(ec.stock_hallucination("Thank you.", 2800, "Thank jú."))

    def test_other_text_is_not_a_hallucination(self):
        self.assertFalse(ec.stock_hallucination("Neither.", 800))


class TestChoose(unittest.TestCase):
    def test_english_recheck_wins(self):
        self.assertEqual(ec.choose("čtyři", "Sure.", 660), "Sure.")
        self.assertEqual(ec.choose("Neibert.", "Neither.", 1520), "Neither.")

    def test_invented_recheck_gives_empty_for_a_foreign_drift(self):
        self.assertEqual(ec.choose("Muntaa jonä hähäästi", "Thank you very much.", 1260), "")

    def test_empty_recheck_gives_empty(self):
        self.assertEqual(ec.choose("čtyři", "", 800), "")
        self.assertEqual(ec.choose("Zachodam.", "", 960), "")

    def test_foreign_text_never_comes_back(self):
        self.assertEqual(ec.choose("čtyři", "Zachodam ne", 800), "")
        self.assertEqual(ec.choose("Neibert.", "čtyři", 800), "")

    def test_shorter_ascii_text_is_kept_when_neither_is_english(self):
        self.assertEqual(ec.choose("Raul.", "Raul Gomez.", 2000), "Raul.")
        self.assertEqual(ec.choose("Raul Gomez.", "Raul.", 2000), "Raul.")
        self.assertEqual(ec.choose("Brindlecrest Drainage.", "Brindlecrest Drainage.", 2000), "Brindlecrest Drainage.")


if __name__ == "__main__":
    unittest.main()
