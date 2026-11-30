"""Control socket: JSON lines over a Unix socket (0600) in a 0700 directory, with
a peer-UID check on every connection and a single-instance flock. No TCP.

Technique: pinky's api/server.go and lock_unix.go (Apache-2.0) and
ai-phone-bridge's service.py (MIT); rewritten in Python.

Protocol: one JSON object per line, {"op": ..., "args": {...}, "id": ...}; the
reply is one JSON line echoing "id". There is deliberately no approve op.
"""
import fcntl
import json
import logging
import os
import socket
import socketserver
import struct
import sys
import threading
import time

from . import paths
from . import status as S

log = logging.getLogger("sparephone")
MAX_LINE = 64 * 1024


# macOS: getsockopt(SOL_LOCAL, LOCAL_PEERCRED) returns struct xucred.
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_XUCRED = struct.Struct("IIh16I")       # cr_version, cr_uid, cr_ngroups, cr_groups[16]
_XUCRED_VERSION = 0
NOT_A_UID = -1                          # never equals os.getuid(): "not the owner"


def peer_uid(sock) -> int:
    """The connecting process's uid. Linux: SO_PEERCRED, unchanged (an error
    raises). macOS: LOCAL_PEERCRED; any error, short read, unknown struct
    version or any other platform FAILS CLOSED by returning NOT_A_UID, which
    no caller can mistake for the owner (this gates the control socket)."""
    if sys.platform.startswith("linux"):
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        return uid
    if sys.platform != "darwin":
        return NOT_A_UID
    try:
        raw = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED.size)
        if len(raw) < _XUCRED.size:
            return NOT_A_UID
        version, uid, ngroups, *_groups = _XUCRED.unpack(raw[:_XUCRED.size])
        if version != _XUCRED_VERSION or not 0 <= ngroups <= 16:
            return NOT_A_UID
        return uid
    except Exception:
        return NOT_A_UID


class SingleInstance:
    def __init__(self, path):
        self.path = path
        self.fd = None

    def acquire(self) -> bool:
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.fd)
            self.fd = None
            return False
        os.ftruncate(self.fd, 0)
        os.write(self.fd, str(os.getpid()).encode())
        if sys.platform == "darwin":
            threading.Thread(target=self._keep_fresh, args=(self.fd,), daemon=True).start()
        return True

    def release(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None

    # macOS's daily /tmp cleaner deletes regular files untouched for 3 days, and
    # this one is written once. A deleted lock lets a second daemon take a new one
    # while we still hold the flock on the unlinked file: touch it well inside that.
    KEEP_FRESH_SECONDS = 6 * 3600

    def _keep_fresh(self, fd):
        while True:
            time.sleep(self.KEEP_FRESH_SECONDS)
            try:
                os.utime(fd)
            except OSError:
                return


def bind_private_unix(path) -> socket.socket:
    """Bind a Unix socket at mode 0600 (umask set before bind, so it is never
    briefly world-connectable)."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        s.bind(os.fspath(path))
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    return s


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        if peer_uid(self.connection) != os.getuid():
            log.warning("rejected a connection from another uid")
            return
        for raw in self.rfile:
            if len(raw) > MAX_LINE:
                self._reply({"status": S.INVALID_ARGUMENT, "detail": "request too large"})
                return
            try:
                req = json.loads(raw)
                if not isinstance(req, dict):
                    raise ValueError
            except (ValueError, RecursionError):   # nested too deep to read is RecursionError, no ValueError
                self._reply(S.result(S.INVALID_ARGUMENT, detail="one JSON object per line"))
                continue
            try:
                res = self.server.service.dispatch(req)
            except Exception as e:
                # Never the exception text: it can quote the request. The connection stays open.
                log.error("request failed: %s", type(e).__name__)
                res = S.result(S.ERROR, detail="the request could not be handled")
            if "id" in req:
                res = dict(res, id=req["id"])
            self._reply(res)

    def _reply(self, obj):
        self.wfile.write((json.dumps(obj) + "\n").encode())
        self.wfile.flush()


class ControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, service, path=None):
        self.service = service
        self.path = path or paths.control_socket()
        paths.ensure_private_dir(os.path.dirname(self.path))
        super().__init__(os.fspath(self.path), _Handler, bind_and_activate=False)
        self.socket.close()
        self.socket = bind_private_unix(self.path)
        self.socket.listen(16)

    def serve_in_thread(self):
        t = threading.Thread(target=self.serve_forever, daemon=True, name="control")
        t.start()
        return t
