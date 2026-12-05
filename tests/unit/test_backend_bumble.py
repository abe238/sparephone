"""The macOS backend with nothing armed (NO_TRANSPORT): contract against the fake backend, the service's
refusals with it, backend selection, and a real daemon start. Temp dirs only; no USB or Bluetooth device is
ever opened. The armed paths and the live link are tests/mac/test_service_virtual.py (virtual controllers).

Safety: this file never passes the arming phrase to a constructor, strips SPAREPHONE_BUMBLE_ARM from every
subprocess it starts, and refuses to import when the variable is set in the environment."""
import ast
import inspect
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sparephone import client, policy, status as S  # noqa: E402
from sparephone.backend_bumble import BumbleBackend  # noqa: E402
from sparephone.macbt import loop as macloop  # noqa: E402
from sparephone.macbt import runtime  # noqa: E402
from sparephone.service import CallsUnavailable, PhoneService  # noqa: E402
from fakes import OWNER, FakeBackend  # noqa: E402

runtime.assert_not_armed_in_environment()      # a stray arming variable must never reach these tests


def clean_env(**extra):
    """The environment for a subprocess: a copy without the arming variable."""
    env = {k: v for k, v in os.environ.items() if k != runtime.ARM_ENV}
    env.update(extra)
    return env


def service_backend_calls():
    """{method: set of keyword names the service passes}, from the service's own source."""
    out = {}
    for node in ast.walk(ast.parse((ROOT / "sparephone" / "service.py").read_text())):
        f = getattr(node, "func", None)
        if (isinstance(node, ast.Call) and isinstance(f, ast.Attribute)
                and isinstance(f.value, ast.Attribute) and f.value.attr == "backend"
                and isinstance(f.value.value, ast.Name) and f.value.value.id == "self"):
            out.setdefault(f.attr, set()).update(k.arg for k in node.keywords)
    return out


class TestContract(unittest.TestCase):
    def test_every_backend_method_the_service_calls_exists_with_the_fakes_shape(self):
        called = service_backend_calls()
        self.assertGreater(len(called), 15)                    # the scan itself is alive
        for name, kwargs in sorted(called.items()):
            with self.subTest(name):
                self.assertTrue(hasattr(FakeBackend, name), f"{name}: not on the fake (stale test?)")
                self.assertTrue(callable(getattr(BumbleBackend, name, None)), f"{name} missing on the backend")
                fake = list(inspect.signature(getattr(FakeBackend, name)).parameters.values())[1:]
                real = list(inspect.signature(getattr(BumbleBackend, name)).parameters.values())[1:]
                # same shape; names must match only where the service passes them by keyword
                self.assertEqual(len(fake), len(real))
                self.assertTrue(kwargs <= {p.name for p in real}, f"{name}: keyword args {kwargs}")
                for f, r in zip(fake, real):
                    self.assertEqual(f.default is inspect.Parameter.empty, r.default is inspect.Parameter.empty,
                                     f"{name}({f.name}): required-ness differs")

    def test_close_exists_for_the_daemon(self):
        self.assertTrue(callable(BumbleBackend().close))

    def test_no_bumble_or_bluetooth_import_at_module_level_or_anywhere_in_the_file(self):
        src = (ROOT / "sparephone" / "backend_bumble.py").read_text()
        self.assertIsNone(re.search(r"^\s*(import|from)\s+(bumble|dbus|gi|usb|usb1|serial|probe)\b", src, re.M))
        for node in ast.parse(src).body:                 # nothing imported at module level but the pure modules
            if isinstance(node, ast.ImportFrom) and node.level:
                self.assertTrue(node.module == "macbt" or (node.module is None and [a.name for a in node.names] == ["envcompat"]),
                                ast.dump(node))
        self.assertNotIn("macbt.session", src.split("class BumbleBackend")[0])

    def test_importing_and_constructing_the_backend_imports_no_bluetooth_module(self):
        code = ("import sys\n"
                "import sparephone.service, sparephone.backend_bumble as b\n"
                "x = b.BumbleBackend()\n"
                "x.link_status(); x.routing_check(); x.close()\n"
                "bad = [m for m in sys.modules if m.split('.')[0] in ('bumble', 'usb1', 'usb', 'probe', 'dbus', 'gi') "
                "or m in ('sparephone.macbt.hf', 'sparephone.macbt.session', 'sparephone.macbt.lifecycle', "
                "'sparephone.macbt.sco', 'sparephone.macbt.audio')]\n"
                "assert not bad, bad\n")
        r = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True,
                           env=clean_env(PYTHONPATH=str(ROOT)), timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_state_names_match_the_lifecycle_module(self):
        from sparephone import backend_bumble as bb
        from sparephone.macbt import lifecycle as lc
        for name in ("NO_TRANSPORT", "PREFLIGHT", "READY", "FATAL", "CONNECTING", "SECURING", "HF_CHANNEL", "SLC"):
            self.assertEqual(getattr(bb, name), getattr(lc, name), name)
        self.assertEqual(set(bb.SCAN_MUST_BE_OFF), {lc.SECURING, lc.HF_CHANNEL, lc.SLC, lc.READY})
        self.assertTrue(set(bb.NOT_RUNNING_STATES) <= set(lc.ALL_STATES))


class TestNothingArmed(unittest.TestCase):
    """Every way of NOT arming leaves NO_TRANSPORT, with no thread and no loop. Only constructor arguments
    and an explicit environ dict are used here: the arming phrase never reaches a constructor."""

    def backends(self):
        yield "default", BumbleBackend()
        yield "arm_usb without the variable", BumbleBackend(arm_usb=True, environ={})
        yield "wrong phrase", BumbleBackend(arm_usb=True, environ={runtime.ARM_ENV: "yes"})
        yield "the phrase without arm_usb", BumbleBackend(arm_usb=False, environ={runtime.ARM_ENV: runtime.ARM_PHRASE})

    def test_every_unarmed_construction_is_no_transport_and_starts_no_thread(self):
        before = {t.name for t in threading.enumerate()}
        for name, b in self.backends():
            with self.subTest(name):
                link = b.link_status()
                self.assertEqual(link["state"], "NO_TRANSPORT")
                self.assertFalse(link["telephony"])
                self.assertFalse(link["card"])
                self.assertTrue(link["attended_only"])
                self.assertIn("not armed", b._state()[1])
                b.close()
                b.close()                                     # idempotent
        self.assertEqual({t.name for t in threading.enumerate()} - before, set())

    def test_link_status_has_the_documented_keys(self):
        link = BumbleBackend().link_status()
        for key in ("telephony", "card", "obex", "map_session", "backend", "state", "stopped_for_good",
                    "stop_reason", "action", "since_s", "reconnects", "guard_trips_hour", "iso_errors", "codec",
                    "attended_only", "orphaned_call", "hf_drops_for_foreign_audio", "hidden_hold_s", "inband",
                    "texts_state", "texts_reason", "texts_trips_hour", "texts_mux_role", "texts_record", "fatal_hangup", "texts_last_push"):
            self.assertIn(key, link)
        for key in ("telephony", "card", "obex", "map_session", "orphaned_call"):
            self.assertIs(link[key], False, key)
        self.assertEqual((link["backend"], link["codec"]), ("bumble", "cvsd"))
        self.assertFalse(link["stopped_for_good"])
        self.assertTrue(link["action"])
        self.assertEqual((link["hidden_hold_s"], link["inband"]), (3600.0, False))

    def test_get_calls_is_the_services_unavailable_never_an_empty_list(self):
        with self.assertRaises(CallsUnavailable) as cm:
            BumbleBackend().get_calls()
        self.assertIn("not armed", str(cm.exception))

    def test_every_acting_method_refuses_with_a_readable_reason_and_before_anything_is_sent(self):
        b = BumbleBackend()
        for name, args in {"dial": ("+12065550123",), "answer": ("/bumble/c1",), "hangup": ("/bumble/c1",),
                           "hangup_all": (), "send_tone": ("1",), "audio_prepare": ()}.items():
            with self.subTest(name), self.assertRaises(macloop.BackendNotReady) as cm:
                getattr(b, name)(*args)
            self.assertTrue(cm.exception.before_push)
            self.assertGreater(len(cm.exception.refusal_reason), 20)
            self.assertIn("not armed", cm.exception.refusal_reason)

    def test_unarmed_texts_are_refused_readably_before_anything_is_sent_and_the_voice_is_silence_only(self):
        b = BumbleBackend()
        for name, args in {"map_push": ("b", 1), "map_list": ("inbox", 1), "map_get_body": ("m",)}.items():
            with self.subTest(name), self.assertRaises(macloop.BackendNotReady) as cm:
                getattr(b, name)(*args)
            self.assertTrue(cm.exception.before_push)
            self.assertIn("not armed", cm.exception.refusal_reason)
        b.map_reset()                                         # a no-op, never raises
        from sparephone import greeting_speech
        with mock.patch.object(greeting_speech, "render_speech", return_value=b"\0" * 640), \
                self.assertRaises(RuntimeError):              # no bridge carries the call's audio: nothing plays
            b.play_greeting(types.SimpleNamespace(bridge=None, stopped=False, taps=[]), "hello")

    def test_the_greeting_and_the_tone_go_into_the_bridge_and_the_far_tap_hears_the_call(self):
        # the Mac voicemail path (backend_dbus.play_greeting's contract): PCM fed to the bridge at real time, the far
        # side handed to a FarTap by the bridge's pump, both ended by audio_stop
        from sparephone import greeting_speech
        from sparephone.macbt import audio as audiomod, bridge as bridgemod
        fed = []
        bridge = types.SimpleNamespace(retired=False, feed_speech=fed.append)
        handle = audiomod.MacAudio()
        handle.bridge = bridge
        b = BumbleBackend()
        pcm = b"\1\0" * 3200                                   # 0.2 s
        with mock.patch.object(greeting_speech, "render_speech", return_value=pcm):
            t0 = time.monotonic()
            self.assertEqual(b.play_greeting(handle, "hello"), pcm)
            took = time.monotonic() - t0
        self.assertEqual(b"".join(fed), pcm)
        self.assertTrue(all(len(c) <= 640 for c in fed))
        self.assertGreaterEqual(took, 0.15, "it waits until the greeting has played")
        tap = b.audio_far_tap(handle)
        real = bridgemod.Bridge.__new__(bridgemod.Bridge)       # just the pump's tap hand-off
        real.handle, real._c = handle, __import__("collections").Counter()
        real.gate = types.SimpleNamespace(is_open=lambda now=None: True)
        real.sockets = types.SimpleNamespace(broadcast=lambda f: None)
        real.pacer = types.SimpleNamespace(feed_downlink=lambda chunk: [b"\2\0" * 320])
        real.pump_chunk(b"x")
        self.assertEqual(tap.read(0.5), b"\2\0" * 320)
        b.audio_stop(handle)
        self.assertEqual(tap.read(0.5), b"")                     # the recorder stops at once
        self.assertEqual(handle.taps, [])

    def test_play_pcm_stops_when_the_call_audio_stops(self):
        from sparephone.macbt import audio as audiomod
        handle = audiomod.MacAudio()
        fed = []

        def feed(chunk):
            fed.append(chunk)
            if len(fed) == 3:
                handle.stopped = True
        handle.bridge = types.SimpleNamespace(retired=False, feed_speech=feed)
        BumbleBackend().play_pcm(handle, b"\0" * 64000)         # 2 s, cut after 3 chunks
        self.assertEqual(len(fed), 3)

    def test_audio_calls_without_a_link_are_safe_noops(self):
        b = BumbleBackend()

        class Handle:
            stopped = False
            started = False

        h = Handle()
        self.assertFalse(b.audio_attach(h, {}))
        self.assertFalse(b.audio_alive(h))
        self.assertFalse(b.audio_started(h))
        self.assertEqual(b.audio_flush(h), 0.0)
        b.audio_keep_level(h)
        b.audio_stop(h)
        self.assertTrue(h.stopped)

    def test_routing_check_says_why_nothing_is_loaded(self):
        rep = BumbleBackend().routing_check(call_active=False, handle=None)
        self.assertIs(rep["rule_loaded"], False)
        self.assertIs(rep["ok"], False)
        self.assertIs(rep["violation"], False)
        self.assertTrue(rep["problems"])
        self.assertIn("not armed", " ".join(rep["problems"]))
        for key in ("call_streams", "unpinned", "unrecognized", "bad_links", "bad_feeders", "default_bad",
                    "checked_at", "scan_violation", "peer_is_bond", "discoverable", "pairable"):
            self.assertIn(key, rep)

    def test_pairing_is_never_on(self):
        p = BumbleBackend().pairing_status()
        self.assertEqual((p["agent_active"], p["pairable"], p["discoverable"], p["connectable"]),
                         (False, False, False, False))

    def test_a_test_rig_is_refused_outside_the_test_runner(self):
        self.assertFalse(runtime.TEST_ONLY, "this file must not run under tests/mac/run.py")
        before = {t.name for t in threading.enumerate()}
        with self.assertRaises(runtime.RuntimeSetupError):
            BumbleBackend(_test_rig=object())
        self.assertEqual({t.name for t in threading.enumerate()} - before, set())

    def test_the_daemon_asks_for_arming_but_the_backend_still_decides(self):
        from sparephone import daemon
        with mock.patch("sparephone.backend_bumble.BumbleBackend") as cls:
            daemon._make_backend("bumble")
        cls.assert_called_once_with(arm_usb=True)
        b = BumbleBackend(arm_usb=True, environ=clean_env())      # as the daemon does it, in a clean environment
        self.assertEqual(b.link_status()["state"], "NO_TRANSPORT")

    def test_hidden_hold_can_only_be_lowered(self):
        b = BumbleBackend(environ={runtime.ARM_ENV: "nope"})
        for raw, want in (("0", 0), ("60", 60), ("3600", 3600), ("3601", None), ("-1", None), ("x", None)):
            with self.subTest(raw):
                b._environ = {"SPAREPHONE_BUMBLE_HIDDEN_HOLD": raw}
                self.assertEqual(b._env_hold(), want)
        b._environ = {}
        self.assertIsNone(b._env_hold())                     # unset: the 3600 s default of the gate

    def test_attended_only_stays_true_unless_both_gates_are_exactly_true(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / runtime.GATES_FILE
            self.assertIsNone(BumbleBackend._read_gates(t))                       # missing
            f.write_text("not json")
            self.assertIsNone(BumbleBackend._read_gates(t))                       # corrupt
            f.write_text('{"G1": true, "G2": "yes"}')
            self.assertEqual(BumbleBackend._read_gates(t), {"G1": True, "G2": "yes"})   # read; _build tests `is True`


class TestAnswerGivenUpWiring(unittest.TestCase):
    """The service tells the backend when it gives up an accepted Answer. Pinned here: the backend hands that
    to the session on the loop thread, as a local change (never marked as acting on the phone), and does
    nothing at all when nothing is armed. No loop, thread or device: the loop and the session are stand-ins."""

    def test_nothing_armed_is_a_quiet_no_op(self):
        b = BumbleBackend()
        self.assertIsNone(b.answer_given_up("/call/1"))
        b.close()

    def test_it_is_submitted_to_the_session_as_a_local_change(self):
        from sparephone import backend_bumble
        b = BumbleBackend()
        loop, session = mock.Mock(), mock.Mock()
        loop.submit.return_value = True
        b._macloop, b._session = loop, session
        try:
            self.assertIs(b.answer_given_up("/call/1"), True)
        finally:
            b._macloop = b._session = None
            b.close()
        loop.submit.assert_called_once_with(session.answer_given_up, "/call/1",
                                            timeout=backend_bumble.GIVE_UP_TIMEOUT)
        session.answer_given_up.assert_not_called()       # the loop runs it, not the caller's thread
        self.assertLessEqual(backend_bumble.GIVE_UP_TIMEOUT, 2.0)


class TestServiceWithNothingArmed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        policy.write_config(d / "c.toml", OWNER)
        self.backend = BumbleBackend()
        self.svc = PhoneService(self.backend, config_path=d / "c.toml", state_dir=d / "state",
                                state_file=d / "cs.json", call_poll=0.05, sms_poll=0.05)
        self.svc.start()

    def tearDown(self):
        self.svc.shutdown()
        self.tmp.cleanup()

    def op(self, op, **args):
        t0 = time.monotonic()
        res = self.svc.dispatch({"op": op, "args": args})
        self.assertLess(time.monotonic() - t0, 5, f"{op} hung")
        return res

    def test_status_is_ok_and_truthful(self):
        time.sleep(0.3)                                        # a few poll cycles
        r = self.op("status")
        self.assertEqual(r["status"], S.OK)
        link = r["link"]
        for k in ("telephony", "card", "obex", "map_session"):
            self.assertIs(link[k], False, k)
        self.assertEqual(link["backend"], "bumble")
        self.assertEqual(link["state"], "NO_TRANSPORT")
        self.assertTrue(link["attended_only"])
        self.assertIsNone(r["call"])
        self.assertFalse(r["routing"]["ok"])
        self.assertFalse(r["routing"]["rule_loaded"])
        self.assertIn("not armed", " ".join(r["routing"]["problems"]))
        self.assertFalse(r["sms_poll_ok"])                     # texts cannot be read: said so
        self.assertFalse(r["calls_reachable"])

    def test_the_call_poll_marks_calls_unreachable_and_still_runs_the_routing_check(self):
        with mock.patch.object(self.backend, "routing_check", wraps=self.backend.routing_check) as spy:
            self.svc.calls_ok = True
            self.svc.poll_calls_once()
        self.assertIs(self.svc.calls_ok, False)
        self.assertGreaterEqual(spy.call_count, 1)
        self.assertIs(self.svc.routing["rule_loaded"], False)

    def test_every_call_and_text_operation_is_refused_readably(self):
        cases = [
            ("dial", {"to": "owner", "call_id": "c1"}, {S.UNAVAILABLE}),
            ("answer", {}, {S.NO_CALL}),
            ("hangup", {}, {S.NO_CALL}),
            ("send_dtmf", {"digits": "123"}, {S.NO_CALL}),
            ("send_sms", {"to": "owner", "text": "hello", "request_id": "r1"}, {S.NOT_SENT}),
            ("read_sms", {}, {S.UNAVAILABLE}),
        ]
        for op, args, allowed in cases:
            with self.subTest(op):
                r = self.op(op, **args)
                self.assertIn(r["status"], allowed, r)
                self.assertNotIn(r["status"], (S.OK, S.ERROR, S.UNKNOWN, S.TIMEOUT))
                text = " ".join(str(v) for k, v in r.items() if k in ("detail", "rule"))
                self.assertGreater(len(text), 10, f"no readable reason: {r}")

    def test_sms_refusal_says_why_and_is_not_sent(self):
        r = self.op("send_sms", to="owner", text="hello", request_id="r2")
        self.assertEqual(r["status"], S.NOT_SENT)
        self.assertIn("not armed", r["detail"])

    def test_answer_cannot_be_forced_by_a_call_id(self):
        self.assertEqual(self.op("answer", call_id="x")["status"], S.NO_CALL)


class TestTextsWiring(unittest.TestCase):
    """The wiring pins: which door each text method uses, and what a push promises. A stub loop and a READY stub
    manager, so nothing is armed and nothing is opened."""

    def backend(self):
        b = BumbleBackend()
        calls = []

        class Loop:
            def submit(self, fn, *args, timeout, acts):
                calls.append(("submit", args, timeout, acts))
                return "ok"

            def call_soon(self, fn):
                calls.append(("call_soon",))
                return True
        b._macloop, b._mgr, b._texts = Loop(), mock.Mock(state="READY"), mock.Mock()
        return b, calls

    def test_a_listing_and_a_body_never_act_and_a_push_always_does(self):
        b, calls = self.backend()
        b.map_list("inbox", 5)
        b.map_get_body("message1")
        b.map_push("bmsg", 35)
        self.assertEqual([(c[2], c[3]) for c in calls], [(10.0, False), (5.0, False), (33.5, True)])

    def test_the_push_budget_leaves_the_service_its_grace_and_never_goes_below_one_second(self):
        b, calls = self.backend()
        b.map_push("bmsg", 1)
        self.assertEqual(calls[-1][2], 1.0)

    def test_map_reset_returns_at_once_by_scheduling_the_close_on_the_loop(self):
        b, calls = self.backend()
        b.map_reset()
        self.assertEqual(calls, [("call_soon",)])
        BumbleBackend().map_reset()                            # unarmed: nothing to close, never raises


class TestSelectionAndDaemon(unittest.TestCase):
    def test_backend_name(self):
        from sparephone import daemon
        default = "bumble" if sys.platform == "darwin" else "dbus"
        self.assertEqual(daemon._backend_name({}), default)
        self.assertEqual(daemon._backend_name({"SPAREPHONE_BACKEND": "dbus"}), "dbus")
        self.assertEqual(daemon._backend_name({"SPAREPHONE_BACKEND": "bumble"}), "bumble")
        with self.assertRaises(ValueError):
            daemon._backend_name({"SPAREPHONE_BACKEND": "nope"})
        with mock.patch.object(daemon.sys, "platform", "linux"):
            self.assertEqual(daemon._backend_name({}), "dbus")
        with mock.patch.object(daemon.sys, "platform", "darwin"):
            self.assertEqual(daemon._backend_name({}), "bumble")

    def test_the_mac_path_imports_neither_dbus_nor_gi_nor_bumble(self):
        code = ("import sys; from sparephone import daemon; b = daemon._make_backend('bumble'); "
                "assert type(b).__name__ == 'BumbleBackend'; "
                "assert b.link_status()['state'] == 'NO_TRANSPORT', b.link_status(); "
                "assert not any(m.split('.')[0] in ('dbus', 'gi', 'bumble', 'usb1') for m in sys.modules) and "
                "'sparephone.backend_dbus' not in sys.modules, 'imported a Linux-only or Bluetooth module'")
        r = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True,
                           env=clean_env(PYTHONPATH=str(ROOT)), timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_dbus_backend_close_is_the_old_shutdown_pair(self):
        """close() makes the same two calls, in the same order, the daemon made inline.
        Read from the source: backend_dbus cannot be imported on a Mac."""
        tree = ast.parse((ROOT / "sparephone" / "backend_dbus.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DBusBackend")
        fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "close")
        ns = {}
        exec(compile(ast.Module([fn], []), "close", "exec"), ns)
        me = mock.Mock()
        ns["close"](me)
        self.assertEqual(me.mock_calls, [mock.call.lt.loop.quit(), mock.call.lt.thread.join(5)])

    @unittest.skipUnless(sys.platform == "darwin",
                         "starts the real daemon, whose startup cleanup would reach a live Linux "
                         "host's PulseAudio (pactl) on the live service")
    def test_daemon_starts_answers_status_and_stops_without_arming(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            env = clean_env(PYTHONPATH=str(ROOT), HOME=t, SPAREPHONE_BACKEND="bumble",
                            SPAREPHONE_RUNTIME=str(home / "run"), SPAREPHONE_STATE=str(home / "state"),
                            SPAREPHONE_CONFIG=str(home / "c.toml"))
            self.assertNotIn(runtime.ARM_ENV, env)                 # the child can never arm
            policy.write_config(home / "c.toml", OWNER)
            p = subprocess.Popen([sys.executable, "-B", "-m", "sparephone.daemon"], cwd=ROOT, env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                sock = home / "run" / "control.sock"
                res = None
                for _ in range(100):
                    if p.poll() is not None:
                        self.fail(f"daemon exited early: {p.stderr.read().decode()}")
                    try:
                        res = client.request("status", path=sock)
                        break
                    except client.ServiceDown:
                        time.sleep(0.1)
                self.assertIsNotNone(res, "daemon never answered")
                self.assertEqual(res["status"], S.OK)
                self.assertFalse(any(res["link"][k] for k in ("telephony", "card", "obex", "map_session")))
                self.assertEqual(res["link"]["state"], "NO_TRANSPORT")
                self.assertEqual(client.request("dial", {"to": "owner", "call_id": "d1"}, path=sock)["status"],
                                 S.UNAVAILABLE)
            finally:
                if p.poll() is None:
                    p.send_signal(signal.SIGTERM)
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                    self.fail("daemon did not stop on SIGTERM")
                err = p.stderr.read().decode()
                p.stderr.close()
            self.assertNotIn("leftover module", err)
            self.assertNotIn("cleanup failed", err)
            self.assertEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
