"""envcompat reads SPAREPHONE_* names. This file runs with or without the optional legacy module, so it asserts only what is true either way."""
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sparephone import envcompat  # noqa: E402


class TestNewNames(unittest.TestCase):
    def setUp(self):
        envcompat._reset_for_tests()

    def test_a_set_variable_is_returned_and_nothing_is_said(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(envcompat.get("CONFIG", {"SPAREPHONE_CONFIG": "/x"}), "/x")
        self.assertEqual(err.getvalue(), "")

    def test_an_unset_variable_is_none(self):
        self.assertIsNone(envcompat.get("CONFIG", {}))
        self.assertFalse(envcompat.is_set("CONFIG", {}))

    def test_empty_counts_as_set_only_where_asked(self):
        env = {"SPAREPHONE_CONFIG": ""}
        self.assertIsNone(envcompat.get("CONFIG", env))
        self.assertEqual(envcompat.get("CONFIG", env, presence=True), "")
        self.assertTrue(envcompat.is_set("CONFIG", env))

    def test_the_process_environment_is_the_default(self):
        with mock.patch.dict(os.environ, {"SPAREPHONE_STATE": "/s"}):
            self.assertEqual(envcompat.get("STATE"), "/s")

    def test_the_new_spelling_is_always_first(self):
        self.assertEqual(envcompat.both_spellings("RUNTIME")[0], "SPAREPHONE_RUNTIME")
        self.assertEqual(envcompat.new_name("RUNTIME"), "SPAREPHONE_RUNTIME")


if __name__ == "__main__":
    unittest.main()
