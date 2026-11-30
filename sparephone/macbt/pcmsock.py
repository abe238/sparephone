"""The two audio sockets of the Mac backend, with the same contract as Linux (docs/SERVICE.md "Audio").

`audio-rx.sock` carries the far side to any number of readers (raw s16le, 16 kHz, mono, 640-byte frames);
`audio-tx.sock` takes the agent's speech from ONE writer. Both live in the private runtime directory at mode 0600
(`bind_private_unix`), the peer's user is checked on every accept (`peer_uid` fails closed on macOS), and close
unlinks both paths. Differences from Linux, all stricter and all in the design (5.3, 5.4): a second writer is
accepted and closed at once (counted), a foreign user is closed at once (counted), and a reader that stalls
loses frames and never blocks the pump. Whole frames or the reader is closed, as on Linux: a send that takes only
part of a frame closes that reader (it sees the end of the stream, never a cut sample), and each writer's odd
trailing byte is carried within its own connection only.

This module touches no file. It binds, accepts, reads and writes sockets, and unlinks the two paths it bound; the
narrower source scan in the tests holds it to that. It never sees a call serial: the bridge decides what is
permitted and only hands over frames to send and takes the speech that arrives.
"""
import fcntl
import logging
import os
import socket
import struct
import termios
import threading
import time

from . import qos
from ..server import bind_private_unix, peer_uid as _peer_uid

log = logging.getLogger("sparephone.macbt")

FRAME_BYTES = 640
SOCKET_BUFFER = 64 * 1024        # assumed (design 5.3/5.4): about 2 s of speech in, 2 s of far side out
READ_BYTES = FRAME_BYTES * 4
BYTES_PER_S = 32000              # 16 kHz s16le mono
TX_RATE = 2 * BYTES_PER_S        # the most a writer may push in steady state: twice real time (design review S1)
TX_BURST = BYTES_PER_S           # ... after a free burst of one second, so a clip written at once is not slowed


ACCEPT_POLL = 0.25               # a blocked accept() is not woken by close() on macOS: poll so the thread always ends


class AudioSockets:
    def __init__(self, rx_path, tx_path, on_speech, *, peer_uid=_peer_uid, bind=bind_private_unix,
                 mono=time.monotonic, sleep=time.sleep):
        self.rx_path, self.tx_path = os.fspath(rx_path), os.fspath(tx_path)
        self.on_speech = on_speech
        self._mono, self._sleep = mono, sleep
        self._peer_uid, self._bind = peer_uid, bind
        self._lock = threading.Lock()
        self._rx = []
        self._tx_active = None
        self._tx_discard = 0
        self._servers = []
        self._closed = False
        self._counts = {"peer_refused": 0, "tx_refused": 0, "rx_frames_dropped": 0, "rx_frames_sent": 0,
                        "tx_bytes": 0, "rx_accepted": 0, "tx_accepted": 0, "rx_clients_cut": 0,
                        "tx_throttled": 0, "tx_drained_bytes": 0}

    # ------------------------------------------------------------------ lifecycle

    def start(self):
        rx = self._bind(self.rx_path)
        rx.listen(4)
        self._servers.append(rx)
        try:
            tx = self._bind(self.tx_path)
            tx.listen(2)
        except Exception:
            self.close()
            raise
        self._servers.append(tx)
        for name, target, srv in (("audio-rx-accept", self._accept_rx, rx), ("audio-tx-accept", self._accept_tx, tx)):
            threading.Thread(target=target, args=(srv,), daemon=True, name=name).start()

    def close(self):
        """Close every client and both sockets, and unlink both paths. Safe to call twice, from any thread."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            clients = list(self._rx)
            self._rx = []
            tx, self._tx_active = self._tx_active, None
            servers, self._servers = self._servers, []
        for sock in clients + ([tx] if tx is not None else []) + servers:
            _quiet_close(sock)
        for path in (self.rx_path, self.tx_path):
            try:
                os.unlink(path)
            except OSError:
                pass

    # ------------------------------------------------------------------ the far side (rx)

    def _next(self, srv):
        """The next connection, or None when the server is closed. Polls so a close always ends the thread."""
        srv.settimeout(ACCEPT_POLL)
        while not self._closed:
            try:
                return srv.accept()[0]
            except socket.timeout:
                continue
            except OSError:
                return None
        return None

    def _accept_rx(self, srv):
        qos.set_audio_qos()
        while True:
            sock = self._next(srv)
            if sock is None:
                return
            if not self._owner(sock):
                continue
            self._count("rx_accepted")
            self.add_rx_client(sock)

    def add_rx_client(self, sock):
        try:
            sock.setblocking(False)
            if hasattr(sock, "setsockopt"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUFFER)
        except OSError:
            _quiet_close(sock)
            return
        with self._lock:
            if self._closed:
                _quiet_close(sock)
                return
            self._rx.append(sock)

    def broadcast(self, frame):
        """One whole frame to every reader, without ever blocking. A reader whose buffer is full loses this frame
        (counted) and keeps its place; a send that takes only part of the frame, or fails, closes that reader."""
        with self._lock:
            clients = list(self._rx)
        dead = []
        for sock in clients:
            try:
                if sock.send(frame) == len(frame):
                    self._count("rx_frames_sent")
                else:
                    self._count("rx_clients_cut")
                    dead.append(sock)
            except BlockingIOError:
                self._count("rx_frames_dropped")
            except OSError:
                dead.append(sock)
        if dead:
            with self._lock:
                self._rx = [c for c in self._rx if c not in dead]
            for sock in dead:
                _quiet_close(sock)

    # ------------------------------------------------------------------ the agent's speech (tx)

    def _accept_tx(self, srv):
        qos.set_audio_qos()
        while True:
            sock = self._next(srv)
            if sock is None:
                return
            if not self._owner(sock):
                continue
            with self._lock:
                busy = self._tx_active is not None or self._closed
                if not busy:
                    self._tx_active = sock
            if busy:
                self._count("tx_refused")
                _quiet_close(sock)
                continue
            self._count("tx_accepted")
            with self._lock:
                self._tx_discard = 0
            threading.Thread(target=self._serve_tx, args=(sock,), daemon=True, name="audio-tx").start()

    def _serve_tx(self, sock):
        qos.set_audio_qos()
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER)
        except OSError:
            pass
        carry = b""                    # this writer's odd trailing byte; never handed to the next writer
        tokens, stamp, debt = float(TX_BURST), self._mono(), 0.0
        try:
            while True:
                # A writer that outruns real time is slowed HERE, before the read, so it waits in its own socket buffer (as
                # on a Linux pipe) instead of costing unbounded CPU in the resampler (design review S1). Sleeping before
                # the read keeps "read the bytes, then at once the generation" intact (bridge.feed_speech).
                if debt > 0:
                    self._count("tx_throttled")
                    self._sleep(min(0.25, debt))
                if self._tx_discard:               # a flush: what the writer sent before it must not play
                    carry, tokens, stamp = b"", float(TX_BURST), self._mono()
                    if not self._discard(sock):
                        break
                data = sock.recv(READ_BYTES)
                if not data:
                    break
                now = self._mono()
                tokens = min(float(TX_BURST), tokens + (now - stamp) * TX_RATE) - len(data)
                stamp, debt = now, (-tokens / TX_RATE if tokens < 0 else 0.0)
                data = carry + data
                even = len(data) & ~1
                carry = data[even:]
                self._count("tx_bytes", len(data))
                if even:
                    self.on_speech(data[:even])
        except (OSError, ValueError):
            pass
        except Exception as error:                     # the speech handler failed: fixed text, never the audio
            log.error("the speech handler failed (%s)", type(error).__name__)
        finally:
            with self._lock:
                if self._tx_active is sock:
                    self._tx_active = None
            _quiet_close(sock)

    def flush_tx(self):
        """Throw away what the writer already sent but the service has not read: it sits in the socket buffer (up to
        about two seconds when the writer is being slowed), and would otherwise play after the flush. Exactly the bytes
        unread at this moment are discarded, so speech the writer sends after the flush is never touched. Any thread.
        Ceiling: a flush that lands within microseconds of a read can make the discard eat that much of the new speech
        (at most one 80 ms read)."""
        with self._lock:
            sock = self._tx_active
        if sock is not None:
            n = _unread(sock)
            if n:
                with self._lock:
                    self._tx_discard += n

    def _discard(self, sock):
        """Read and drop the bytes `flush_tx` counted. False when the writer is gone."""
        while True:
            with self._lock:
                left = self._tx_discard
            if left <= 0:
                return True
            data = sock.recv(min(READ_BYTES, left))
            if not data:
                return False
            with self._lock:
                self._tx_discard = max(0, self._tx_discard - len(data))
                self._counts["tx_drained_bytes"] += len(data)

    # ------------------------------------------------------------------ helpers

    def _owner(self, sock):
        """True for the owner's process. A foreign user is closed at once and counted."""
        try:
            ok = self._peer_uid(sock) == os.getuid()
        except Exception:
            ok = False
        if not ok:
            self._count("peer_refused")
            _quiet_close(sock)
        return ok

    def _count(self, name, n=1):
        with self._lock:
            self._counts[name] += n

    def counters(self):
        with self._lock:
            out = dict(self._counts)
            out["rx_clients"] = len(self._rx)
            out["tx_writer"] = self._tx_active is not None
        return out


def _unread(sock):
    """Bytes waiting in the socket's receive buffer (0 when the platform cannot say)."""
    try:
        return struct.unpack("i", fcntl.ioctl(sock.fileno(), termios.FIONREAD, b"\0\0\0\0"))[0]
    except (OSError, ValueError):
        return 0


def _quiet_close(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)       # wakes a thread blocked in recv() on this socket
    except (OSError, AttributeError):
        pass
    try:
        sock.close()
    except OSError:
        pass
