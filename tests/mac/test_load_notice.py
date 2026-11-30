"""A test skipped because the machine is too busy must say so in the run's summary (review F5b): a green run
cannot hide a test that did not run."""
import io
import os
import unittest
from unittest import mock

import loadskip
import run


def _sample():
    """Built on demand: a module-level TestCase would be collected, and run, by the suite itself."""
    class Sample(unittest.TestCase):
        def test_wall_clock_thing(self):
            loadskip.skip_if_loaded(self)
            self.fail("must not run under load")
    return Sample


class LoadNoticeTests(unittest.TestCase):
    def _run(self, load):
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(_sample())
        with mock.patch.object(os, "getloadavg", return_value=(load, load, load)):
            return unittest.TextTestRunner(stream=io.StringIO()).run(suite)

    def test_a_busy_machine_skips_and_the_summary_names_the_test(self):
        result = self._run(10_000)
        self.assertEqual(len(result.skipped), 1)
        lines = run.not_run_under_load(result)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("NOT RUN under load: "), lines)
        self.assertIn("test_wall_clock_thing", lines[0])

    def test_a_quiet_machine_runs_the_test(self):
        result = self._run(0.0)
        self.assertEqual((len(result.skipped), len(result.failures)), (0, 1))
        self.assertEqual(run.not_run_under_load(result), [])

    def test_an_ordinary_skip_is_not_reported_as_load(self):
        class Plain(unittest.TestCase):
            def test_x(self):
                self.skipTest("something else")
        result = unittest.TextTestRunner(stream=io.StringIO()).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(Plain))
        self.assertEqual(run.not_run_under_load(result), [])


if __name__ == "__main__":
    unittest.main()
