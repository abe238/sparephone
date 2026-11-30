"""Minimal client for the control socket."""
import json
import socket

from . import paths


class ServiceDown(Exception):
    pass


def request(op, args=None, path=None, timeout=60.0):
    path = path or paths.control_socket()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
    except OSError as e:
        s.close()
        raise ServiceDown(f"sparephoned not reachable: {e.strerror or e}") from None
    try:
        try:
            s.sendall((json.dumps({"op": op, "args": args or {}}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    raise ServiceDown("connection closed before a reply")
                buf += chunk
        except socket.timeout:
            raise ServiceDown("no reply before the client timeout") from None
        except OSError:                      # BrokenPipe, ConnectionReset, ...
            raise ServiceDown("connection closed before a reply") from None
        try:
            reply = json.loads(buf)
        except ValueError:
            raise ServiceDown("bad reply before a reply could be read") from None
        if not isinstance(reply, dict):
            raise ServiceDown("bad reply before a reply could be read")
        return reply
    finally:
        s.close()
