"""The service gives up an accepted Answer: the session turns that call's answer claim release-only. Local only:
no link is opened and nothing is sent. Needs the vendored Bluetooth stack to import (run on the Mac)."""
import asyncio
import unittest
from unittest import mock

from sparephone.macbt import session as S


class AnswerGivenUpTests(unittest.TestCase):
    def session(self, link):
        s = object.__new__(S.BtSession)        # no constructor: nothing is opened
        s._link = link
        return s

    def test_no_link_changes_nothing_and_does_not_raise(self):
        self.assertIs(asyncio.run(self.session(None).answer_given_up(None, "/call/1")), False)

    def test_it_asks_the_claim_book_for_that_path_and_sends_nothing(self):
        link = mock.Mock()
        link.book.give_up_answer.return_value = True
        self.assertIs(asyncio.run(self.session(link).answer_given_up(None, "/call/1")), True)
        link.book.give_up_answer.assert_called_once_with("/call/1")
        self.assertEqual([c[0] for c in link.method_calls], ["book.give_up_answer"])   # no AT, no refresh

    def test_a_claim_that_was_not_there_is_reported_false(self):
        link = mock.Mock()
        link.book.give_up_answer.return_value = False
        self.assertIs(asyncio.run(self.session(link).answer_given_up(None, "/call/1")), False)
