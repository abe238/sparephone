"""Where the two audio sockets live: the private runtime directory (paths.py), the same two paths as Linux.

A test run must never bind in the real runtime directory (`bind_private_unix` unlinks whatever is there, a live
service's sockets included), so while `runtime.TEST_ONLY` is set a path outside the system temporary directory is
refused. The Mac test runner points SPAREPHONE_RUNTIME at a scratch directory before anything is built.
"""
import os
import tempfile

from .. import paths
from . import runtime


def resolve(rx=None, tx=None):
    """(rx path, tx path). Raises RuntimeError when a test run would bind outside the temporary directory."""
    rx, tx = os.fspath(rx or paths.audio_rx_socket()), os.fspath(tx or paths.audio_tx_socket())
    if runtime.TEST_ONLY:
        scratch = os.path.realpath(tempfile.gettempdir())
        for path in (rx, tx):
            if not os.path.realpath(path).startswith(scratch + os.sep):
                raise RuntimeError("a test run must not bind the real audio sockets")
    return rx, tx
