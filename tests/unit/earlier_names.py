"""The earlier name's family, as the optional legacy module defines it (never spelled in a test file). Tests that need
an earlier-name install use these and skip themselves when this copy has no legacy module (`needs_earlier`)."""
import unittest

from sparephone import _legacy_hook as _h

PRESENT = _h.PRESENT
_NONE = "no-earlier-name"
DIR = _h.get("OLD_CHECKOUT_DIR", _NONE)               # ~/<DIR>: the checkout the earlier unit expects
LIVE = _h.get("OLD_LIVE_DIR", _NONE)                  # ~/<LIVE>: the deployed copy
SERVICE = _h.get("OLD_SERVICE", _NONE)
SERVICE_BASE = _h.get("OLD_SERVICE_BASE", _NONE)
WATCH_SERVICE = _h.get("OLD_WATCH_SERVICE", _NONE)
WATCH_TIMER = _h.get("OLD_WATCH_TIMER", _NONE)
START_NAME = SERVICE_BASE if PRESENT else "sparephone"   # what `systemctl --user start` takes on the default test machine
DAEMON_EXE = (_h.get("OLD_DAEMON_EXECUTABLES", (_NONE,)) or (_NONE,))[0]
GUARD_EXE = _h.get("OLD_GUARD_EXECUTABLE", _NONE)
WATCH_EXE = _h.get("OLD_WATCH_EXECUTABLE", _NONE)
PHONE_NAME = _h.get("LEGACY_PHONE_NAME", _NONE)
ENV_PREFIX = _h.get("ENV_OLD_PREFIX", _NONE)

needs_earlier = unittest.skipUnless(PRESENT, "this copy has no legacy module (earlier-name support)")
