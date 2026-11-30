"""Minimal client for the control socket.

Typed failures, for callers that must tell "nothing was sent" from "sent, reply lost":

    ConnectFailed(ServiceDown)   phase "connect": the request never left; repeating it with the same key is safe
    ReplyLost(ServiceDown)       phase "reply":   the request was sent and no usable reply came back; a
                                                  mutating action may have happened: inspect before anything else
    ServiceDown                  the base class both derive from; an instance with no phase is treated as
                                 ReplyLost, the safe reading for a mutation

    classify_failure(exc, mutating) -> dict
        The result dict for a failed request, in the service's own shape ("status", "rule", "detail", "retry",
        plus "phase"). `exc` is a ServiceDown (or any exception: it is read as a lost reply); `mutating` is True
        for dial, answer, hangup, send_dtmf and send_sms (see is_mutating(op)).
          ConnectFailed             -> {"status": "unavailable", "rule": "service_unreachable", "retry": "same_id"}
                                       (a read: retry "wait")
          ReplyLost, mutating       -> {"status": "unknown", "retry": "inspect"}
          ReplyLost, a read         -> {"status": "unavailable", "retry": "wait"}
    is_mutating(op) -> bool
"""
import json
import socket

from . import paths

MUTATING_OPS = frozenset({"dial", "answer", "hangup", "send_dtmf", "send_sms"})


class ServiceDown(Exception):
    phase = None


class ConnectFailed(ServiceDown):
    phase = "connect"


class ReplyLost(ServiceDown):
    phase = "reply"


def is_mutating(op):
    return op in MUTATING_OPS


def classify_failure(exc, mutating):
    phase = "connect" if isinstance(exc, ConnectFailed) else "reply"
    if phase == "connect":
        return {"status": "unavailable", "rule": "service_unreachable", "phase": phase,
                "retry": "same_id" if mutating else "wait",
                "detail": "the phone service could not be reached; the request was not sent"}
    if mutating:
        return {"status": "unknown", "phase": phase, "retry": "inspect",
                "detail": "the request was sent but no reply came back; the action may have happened. "
                          "Check status before doing anything else"}
    return {"status": "unavailable", "phase": phase, "retry": "wait",
            "detail": "no reply came back from the phone service; reading again is safe"}


def request(op, args=None, path=None, timeout=60.0):
    path = path or paths.control_socket()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
    except OSError as e:
        s.close()
        raise ConnectFailed(f"sparephoned not reachable: {e.strerror or e}") from None
    try:
        try:
            s.sendall((json.dumps({"op": op, "args": args or {}}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    raise ReplyLost("connection closed before a reply")
                buf += chunk
        except socket.timeout:
            raise ReplyLost("no reply before the client timeout") from None
        except OSError:                      # BrokenPipe, ConnectionReset, ...
            raise ReplyLost("connection closed before a reply") from None
        try:
            reply = json.loads(buf)
        except ValueError:
            raise ReplyLost("bad reply before a reply could be read") from None
        if not isinstance(reply, dict):
            raise ReplyLost("bad reply before a reply could be read")
        return reply
    finally:
        s.close()
