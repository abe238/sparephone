"""Fault injection for the one supervised hardware session.

The session must prove the hang-up after a USB-class fault, and the fault has not recurred on
its own. This module lets the operator cause it ONCE, on purpose, through the service's own USB fault path
(`BumbleBackend._usb_fault`): FATAL, the single sealed AT+CHUP, shutdown. It exists only when ALL of these hold:

* the service was started with SPAREPHONE_BUMBLE_FAULT_INJECTION=1 (bin/mac-phone start ... --allow-fault-injection),
  which is the arming flag: without it no socket exists and nothing here runs;
* the peer is the same user (a socket in the private runtime directory, peer user checked on accept);
* the peer sends the typed word INJECT (the client, `sparephone.linecheck inject-usb-fault`, also demands its own
  flag, a terminal and a typed confirmation);
* an owned call has its audio attached and flowing (`allowed()` says so).

It fires once, then closes. It reads and writes no audio and no file.
"""
import logging
import os
import socket
import threading

from ..server import bind_private_unix, peer_uid as _peer_uid

log = logging.getLogger("sparephone.macbt")

WORD = b"INJECT\n"
POLL = 0.25


class FaultInjector:
    def __init__(self, path, allowed, fire, *, peer_uid=_peer_uid, bind=bind_private_unix):
        """`allowed()` returns None when an owned call with audio is up, else a short fixed reason. `fire()` takes the
        USB fault path."""
        self.path = os.fspath(path)
        self._allowed, self._fire, self._peer_uid, self._bind = allowed, fire, peer_uid, bind
        self._srv = None
        self._closed = False
        self.fired = 0
        self.refused = 0

    def start(self):
        self._srv = self._bind(self.path)
        self._srv.listen(1)
        self._srv.settimeout(POLL)
        threading.Thread(target=self._serve, daemon=True, name="fault-inject").start()
        log.warning("USB fault injection is armed for this run (hardware session only)")

    def close(self):
        if self._closed:
            return
        self._closed = True
        srv, self._srv = self._srv, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def _serve(self):
        while not self._closed:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except (OSError, AttributeError):
                return
            try:
                if self._handle(conn):
                    return
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle(self, conn):
        """True when the fault was fired (this injector is then spent)."""
        conn.settimeout(2.0)
        try:
            if self._peer_uid(conn) != os.getuid():
                self.refused += 1
                return False
            if conn.recv(len(WORD) + 8) != WORD:
                self.refused += 1
                conn.sendall(b"REFUSED confirmation\n")
                return False
            why = self._allowed()
            if why is not None:
                self.refused += 1
                conn.sendall(b"REFUSED " + why.encode("ascii", "replace")[:60] + b"\n")
                return False
            self.fired += 1
            log.warning("injecting a USB fault now, on request")
            conn.sendall(b"OK\n")
            self.close()
            self._fire()
            return True
        except OSError:
            return False
