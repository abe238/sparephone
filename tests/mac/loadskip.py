"""The one load rule for wall-clock tests: skip them when the machine is busier than its core count, and say so.

The skip reason starts with NOTICE, which tests/mac/run.py collects into a "NOT RUN under load" line per test at the
end of the run, so a green run cannot hide a test that did not run. Never loosen the assertion instead."""
import os

NOTICE = "NOT RUN under load"


def skip_if_loaded(case, why="its timing needs an unstarved machine"):
    cores = os.cpu_count() or 1
    load = os.getloadavg()[0]
    if load > cores:
        case.skipTest("%s: load %.0f on %d cores; %s" % (NOTICE, load, cores, why))
