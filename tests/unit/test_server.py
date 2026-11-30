"""Control socket: permissions, single instance, round trip (temp dirs only)."""
import json
import os
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import client, policy, status as S  # noqa: E402
from sparephone.server import ControlServer, SingleInstance, peer_uid  # noqa: E402
from sparephone.service import PhoneService  # noqa: E402
from fakes import OWNER, FakeBackend  # noqa: E402


class TestServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        policy.write_config(d / "c.toml", OWNER)
        self.sock = d / "run" / "control.sock"
        self.svc = PhoneService(FakeBackend(), config_path=d / "c.toml", state_dir=d / "state",
                                state_file=d / "cs.json")
        self.srv = ControlServer(self.svc, self.sock)
        self.srv.serve_in_thread()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_permissions(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.sock.parent).st_mode), 0o700)

    def test_round_trip_and_no_approve_op(self):
        r = client.request("status", path=self.sock)
        self.assertEqual(r["status"], "ok")
        self.assertTrue(r["config_loaded"])
        self.assertEqual(client.request("approve", path=self.sock)["status"], "invalid_argument")

    def test_peer_uid_is_ours(self):
        import socket
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(self.sock))
        # Our side of the check: the uid the server sees is this process's uid.
        self.assertEqual(peer_uid(s), os.getuid())
        s.close()

    def test_service_down_is_reported(self):
        with self.assertRaises(client.ServiceDown):
            client.request("status", path=Path(self.tmp.name) / "nope.sock")

    def test_single_instance(self):
        lock = Path(self.tmp.name) / "l"
        a, b = SingleInstance(lock), SingleInstance(lock)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())

class TestMalformedRequests(TestServer):
    """A malformed request gets a reply, causes no action, and the connection
    stays usable (review 2026-11-28, service #11, #12 and the op-type crash)."""

    def _lines(self, *lines):
        """Send raw lines on one connection; return one parsed reply per line."""
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(str(self.sock))
        f = s.makefile("rwb")
        out = []
        try:
            for line in lines:
                f.write(line.encode() + b"\n")
                f.flush()
                raw = f.readline()
                self.assertTrue(raw, f"the connection died with no reply to line {len(out) + 1}")
                out.append(json.loads(raw))
        finally:
            f.close()
            s.close()
        return out

    def test_op_that_is_not_a_string(self):
        args = {"to": "owner", "call_id": "c1"}
        bad = [["dial"], {"dial": 1}, 7, None, True]
        replies = self._lines(*[json.dumps({"op": op, "args": args, "id": n}) for n, op in enumerate(bad)],
                              json.dumps({"op": "status", "id": "after"}))
        for n, r in enumerate(replies[:-1]):
            self.assertEqual((r["status"], r["id"]), (S.INVALID_ARGUMENT, n))
        self.assertEqual((replies[-1]["status"], replies[-1]["id"]), (S.OK, "after"))
        self.assertEqual(self.svc.backend.log, [])

    def test_bad_wait_timeout(self):
        bad = ['"abc"', "[1]", "NaN", "{}", "1" + "0" * 400]     # the last: an integer too large for a float
        replies = self._lines(*['{"op": "wait_for_event", "args": {"timeout": %s}, "id": %d}' % (t, n)
                                for n, t in enumerate(bad)],
                              '{"op": "wait_for_event", "args": {"timeout": 0}, "id": "after"}')
        for n, r in enumerate(replies[:-1]):
            self.assertEqual((r["status"], r["id"]), (S.INVALID_ARGUMENT, n), bad[n])
        self.assertEqual((replies[-1]["status"], replies[-1]["id"]), (S.OK, "after"))
        self.assertTrue(replies[-1]["timed_out"] and replies[-1]["event"] is None)

    def test_text_that_is_a_number_is_still_a_timeout(self):
        r = self._lines('{"op": "wait_for_event", "args": {"timeout": "0.1"}, "id": 1}')[0]
        self.assertEqual((r["status"], r["id"], r["timed_out"]), (S.OK, 1, True))

    def test_a_line_nested_too_deep_to_read_is_answered_and_the_connection_stays_open(self):
        """Re-verify of item 7: on older interpreters json.loads raises RecursionError, which is
        no ValueError, and the connection died with no reply. Shown the same way on every
        interpreter by making the parser raise it."""
        from unittest import mock
        from sparephone import server as server_mod
        real = json.loads

        def loads(raw, *a, **kw):
            if b"DEEP" in (raw if isinstance(raw, bytes) else raw.encode()):
                raise RecursionError("nested too deep")
            return real(raw, *a, **kw)
        with mock.patch.object(server_mod.json, "loads", loads):
            replies = self._lines('{"op": "status", "id": "DEEP"}', json.dumps({"op": "status", "id": "after"}))
        self.assertEqual(replies[0]["status"], S.INVALID_ARGUMENT)
        self.assertEqual((replies[1]["status"], replies[1]["id"]), (S.OK, "after"))
        self.assertEqual(self.svc.backend.log, [])

    def test_a_crash_in_dispatch_is_answered_without_its_text(self):
        real, marker = self.svc.dispatch, "MARKER-from-the-request"

        def dispatch(req):
            if req.get("op") == "boom":
                raise RuntimeError(marker)
            return real(req)
        self.svc.dispatch = dispatch
        with self.assertLogs("sparephone", "ERROR") as logs:
            first, second = self._lines('{"op": "boom", "id": 5}', '{"op": "status", "id": 6}')
        self.assertEqual((first["status"], first["id"]), (S.ERROR, 5))
        self.assertNotIn(marker, json.dumps(first))
        self.assertNotIn(marker, "\n".join(logs.output))
        self.assertEqual((second["status"], second["id"]), (S.OK, 6))
        self.assertEqual(self.svc.backend.log, [])


if __name__ == "__main__":
    unittest.main()
