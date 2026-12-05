"""stt = "remote": the caller's turn goes as audio to a speech server on another machine of the owner's, one POST per
committed turn, with the local engine as the fallback. A tiny server on 127.0.0.1 (a random port) speaks the protocol;
nothing here reaches a real server, and no audio is written anywhere."""
import base64
import http.server
import json
import logging
import socket
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sparephone.voice import config as cfgmod  # noqa: E402
from sparephone.voice import engines, selfcheck, stt_remote  # noqa: E402
from sparephone.voice.audio import BYTES_PER_S, FRAME_BYTES  # noqa: E402
from sparephone.voice.stt import ThreadedSttStream  # noqa: E402

LOGGER = "sparephone.voice.stt_remote"
logging.getLogger(LOGGER).addHandler(logging.NullHandler())      # the fallback warnings stay out of the test output


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, raw=False):
        data = body if raw else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self):
        st = self.server.state
        st["gets"].append(self.path)
        if self.path != "/v1/health":
            return self._send(404, {"error": "not_found"})
        self._send(200, st["health"])

    def do_POST(self):
        st = self.server.state
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        req = json.loads(body)
        st["posts"].append({"path": self.path, "ctype": self.headers.get("Content-Type"), "body": req,
                            "pcm": base64.b64decode(req["pcm_b64"])})
        mode = st["mode"]
        if mode == "slow":
            time.sleep(st.get("delay", 1.0))
            mode = "ok"
        if mode == "ok":
            return self._send(200, {"text": st.get("by_qtype", {}).get(req.get("qtype"), st["text"]), "engine": "Parakeet v3 MLX", "used_hints": bool(req.get("hints")),
                                    "audio_ms": len(st["posts"][-1]["pcm"]) * 1000 // BYTES_PER_S, "ms": 91,
                                    "id": req.get("id")})
        if mode == "wrong_id":
            return self._send(200, {"text": "someone else's", "id": "not-yours"})
        if mode == "badjson":
            return self._send(200, b"{not json", raw=True)
        codes = {"400": (400, {"error": "bad_request", "detail": "odd"}), "403": (403, {"error": "forbidden"}),
                 "500": (500, {"error": "engine", "detail": "RuntimeError"}), "503": (503, {"error": "busy"})}
        self._send(*codes[mode])


class Server:
    def __init__(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        self.srv.state = self.state = {
            "mode": "ok", "text": " hello there ", "posts": [], "gets": [],
            "health": {"ok": True, "engine": "Parakeet v3 MLX", "ready": True, "max_audio_s": 30, "version": 1}}
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeLocal:
    """The local fallback: answers fixed words, counts its turns, and remembers what it was given."""

    def __init__(self, text="local words", fail=False):
        self.text, self.fail, self.turns, self.seen = text, fail, 0, []

    def open(self):
        def work(pcm):
            self.turns += 1
            self.seen.append(pcm)
            if self.fail:
                raise RuntimeError("local engine broke")
            return self.text
        return ThreadedSttStream(work)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def pcm_s(seconds, byte=b"\x10\x00"):
    return byte * int(seconds * BYTES_PER_S // 2)


def run_turn(eng, pcm, timeout=5.0):
    s = eng.open()
    for i in range(0, len(pcm), FRAME_BYTES):
        s.feed(pcm[i:i + FRAME_BYTES])
    s.finish()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for ev in s.poll():
            return ev
        time.sleep(0.005)
    return None


class RemoteCase(unittest.TestCase):
    def setUp(self):
        self.srv = Server()
        self.addCleanup(self.srv.close)
        self.local = FakeLocal()
        self.clock = Clock()

    def engine(self, url=None, timeout_s=1.0, prompt="rollback, yes, no", **kw):
        return stt_remote.RemoteStt(url or self.srv.url, self.local, timeout_s=timeout_s, prompt=prompt,
                                    local_name="whisper base.en", clock=self.clock, **kw)


class TestHappyPath(RemoteCase):
    def test_one_post_per_turn_with_hints_and_an_echoed_id(self):
        eng = self.engine()
        ev = run_turn(eng, pcm_s(1.5))
        self.assertEqual((ev.kind, ev.text), ("final", "hello there"))
        self.assertEqual(len(self.srv.state["posts"]), 1)               # 75 frames fed, one request
        post = self.srv.state["posts"][0]
        self.assertEqual(post["path"], "/v1/transcribe")
        self.assertEqual(post["ctype"], "application/json")
        self.assertEqual(post["body"]["hints"], ["rollback", "yes", "no"])
        self.assertTrue(post["body"]["id"])
        self.assertEqual(post["pcm"], pcm_s(1.5))
        self.assertEqual((ev.stats["remote"], ev.stats["server_ms"], ev.stats["server_audio_ms"]), ("ok", 91, 1500))
        self.assertEqual((self.local.turns, eng.remote_turns, eng.remote_fallbacks), (0, 1, 0))

    def test_each_turn_has_its_own_id(self):
        eng = self.engine()
        run_turn(eng, pcm_s(0.5))
        run_turn(eng, pcm_s(0.5))
        ids = [p["body"]["id"] for p in self.srv.state["posts"]]
        self.assertEqual(len(set(ids)), 2)

    def test_the_stream_qtype_is_sent_only_when_set_to_a_known_type(self):
        eng = self.engine()
        for q in ("day_time", None, "not a type"):
            s = eng.open()
            s.qtype = q                                  # what the session does before finish()
            s.feed(pcm_s(0.5))
            s.finish()
            end = time.monotonic() + 5
            while not s.poll() and time.monotonic() < end:
                time.sleep(0.005)
        bodies = [p["body"] for p in self.srv.state["posts"]]
        self.assertEqual(bodies[0]["qtype"], "day_time")
        self.assertNotIn("qtype", bodies[1])
        self.assertNotIn("qtype", bodies[2])
        self.assertIsNone(eng.open().qtype)

    def run_q(self, eng, q):
        s = eng.open()
        s.qtype = q
        s.feed(pcm_s(0.5))
        s.finish()
        end = time.monotonic() + 5
        while time.monotonic() < end:
            for ev in s.poll():
                return ev
            time.sleep(0.005)

    def test_a_bare_no_under_the_yes_no_hint_is_checked_without_it(self):
        # live owner call m1203-solo-linux-12: "Hello?" came back as "No." under the yes_no hint
        self.srv.state["by_qtype"] = {"yes_no": "No.", None: "Hello?"}
        ev = self.run_q(self.engine(), "yes_no")
        self.assertEqual(ev.text, "Hello?")
        self.assertEqual([p["body"].get("qtype") for p in self.srv.state["posts"]], ["yes_no", None])

    def test_a_yes_both_ways_and_other_types_send_one_request(self):
        self.srv.state["by_qtype"] = {"yes_no": "Yes.", None: "yes"}
        self.assertEqual(self.run_q(self.engine(), "yes_no").text, "Yes.")
        self.srv.state["by_qtype"] = {"day_time": "No.", None: "Hello?"}
        self.assertEqual(self.run_q(self.engine(), "day_time").text, "No.")
        self.srv.state["by_qtype"] = {"yes_no": "Yes, Thursday works.", None: "Hello?"}
        self.assertEqual(self.run_q(self.engine(), "yes_no").text, "Yes, Thursday works.")
        self.assertEqual(len(self.srv.state["posts"]), 4)

    def test_no_prompt_sends_no_hints(self):
        run_turn(self.engine(prompt=""), pcm_s(0.5))
        self.assertNotIn("hints", self.srv.state["posts"][0]["body"])

    def test_hints_are_capped_at_64_items_of_64_chars(self):
        prompt = ", ".join(["x" * 65] + [f"h{i}" for i in range(100)])
        got = stt_remote.split_hints(prompt)
        self.assertEqual(len(got), 64)
        self.assertEqual(got[0], "h0")                                   # the over-long one is dropped, not cut
        self.assertTrue(all(len(h) <= 64 for h in got))
        self.assertEqual(stt_remote.split_hints("about 1,000 dollars, yes,  no"), ["about 1,000 dollars", "yes", "no"])

    def test_the_pager_hints_are_used_when_there_is_no_prompt(self):
        eng = self.engine(prompt="")
        s = eng.open_pager(hints=("rollback", "yes", ""))
        s.feed(pcm_s(0.5))
        s.finish()
        self.assertTrue(wait_for(lambda: self.srv.state["posts"]))
        self.assertEqual(self.srv.state["posts"][0]["body"]["hints"], ["rollback", "yes"])

    def test_the_pager_fallback_opens_the_local_engine_the_way_the_pager_would(self):
        class VoskLike(FakeLocal):                                       # open_pager(nbest=) without hints
            def open_pager(self, nbest=5):
                self.nbest = nbest
                return self.open()

        class WhisperLike(FakeLocal):
            takes_hints = True

            def open_pager(self, nbest=1, hints=()):
                self.hints = hints
                return self.open()
        self.srv.state["mode"] = "503"
        for local in (VoskLike(), WhisperLike()):
            self.local = local
            s = self.engine(prompt="").open_pager(nbest=3, hints=("rollback",))
            s.feed(pcm_s(0.5))
            s.finish()
            self.assertTrue(wait_for(lambda: local.turns == 1))
        self.assertEqual(self.local.hints, ("rollback",))

    def test_too_short_audio_is_empty_and_never_sent(self):
        ev = run_turn(self.engine(), b"\x00\x00" * 100 + b"\x01")
        self.assertEqual((ev.kind, ev.text), ("final", ""))
        self.assertEqual(self.srv.state["posts"], [])


class TestFallback(RemoteCase):
    def check_falls_back(self, mode, timeout_s=1.0, url=None):
        self.srv.state["mode"] = mode
        self.srv.state["delay"] = 1.0
        eng = self.engine(url=url, timeout_s=timeout_s)
        with self.assertLogs(LOGGER, logging.DEBUG) as logs:
            ev = run_turn(eng, pcm_s(1.0))
        self.assertEqual((ev.kind, ev.text), ("final", "local words"), mode)
        self.assertEqual(ev.stats["remote"], "fallback")
        self.assertEqual((self.local.turns, eng.remote_fallbacks), (1, 1), mode)
        self.assertEqual(self.local.seen[0], pcm_s(1.0))
        self.assertEqual(len([r for r in logs.output if "fallback 1" in r]), 1)
        return ev, logs

    def test_each_error_status_falls_back_for_that_turn(self):
        for mode in ("400", "403", "500", "503"):
            with self.subTest(mode=mode):
                self.local.turns = 0
                ev, _ = self.check_falls_back(mode)
                self.assertEqual(ev.stats["remote_why"], f"status {mode}")

    def test_a_slow_server_past_the_timeout_falls_back(self):
        t0 = time.monotonic()
        ev, _ = self.check_falls_back("slow", timeout_s=0.3)
        self.assertEqual(ev.stats["remote_why"], "timeout")
        self.assertLess(time.monotonic() - t0, 0.9)

    def test_a_refused_connection_falls_back(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        ev, _ = self.check_falls_back("ok", url=f"http://127.0.0.1:{port}")
        self.assertIn(ev.stats["remote_why"], ("refused", "connection"))

    def test_a_malformed_reply_falls_back(self):
        ev, _ = self.check_falls_back("badjson")
        self.assertEqual(ev.stats["remote_why"], "bad reply")

    def test_another_turns_id_falls_back(self):
        self.check_falls_back("wrong_id")

    def test_a_failing_local_engine_is_an_error_event_with_a_type_name_only(self):
        self.srv.state["mode"] = "503"
        self.local.fail = True
        ev = run_turn(self.engine(), pcm_s(0.5))
        self.assertEqual((ev.kind, ev.why), ("error", "LocalEngineError"))

    def test_the_local_fallback_gets_the_whole_turn_even_over_the_limit(self):
        self.srv.state["mode"] = "503"
        run_turn(self.engine(), pcm_s(31))
        self.assertEqual(len(self.local.seen[0]), 31 * BYTES_PER_S)


class TestBackoff(RemoteCase):
    def test_three_failures_in_a_row_stop_asking_for_60_s_then_ask_again(self):
        self.srv.state["mode"] = "503"
        eng = self.engine()
        for _ in range(3):
            self.assertEqual(run_turn(eng, pcm_s(0.5)).text, "local words")
        self.assertEqual(len(self.srv.state["posts"]), 3)
        self.clock.t += stt_remote.BACKOFF_S - 1
        ev = run_turn(eng, pcm_s(0.5))
        self.assertEqual((ev.text, ev.stats["remote"]), ("local words", "backoff"))
        self.assertEqual(len(self.srv.state["posts"]), 3)                # not asked during the window
        self.assertEqual((eng.remote_fallbacks, eng.remote_skipped), (3, 1))
        self.clock.t += 2                                                # the window is over
        self.srv.state["mode"] = "ok"
        self.assertEqual(run_turn(eng, pcm_s(0.5)).text, "hello there")
        self.assertEqual(len(self.srv.state["posts"]), 4)
        self.srv.state["mode"] = "503"                                    # a success cleared the count: 3 more to trip
        for _ in range(2):
            run_turn(eng, pcm_s(0.5))
        run_turn(eng, pcm_s(0.5))
        self.assertEqual(len(self.srv.state["posts"]), 7)

    def test_after_the_window_one_more_failure_starts_another_window(self):
        self.srv.state["mode"] = "503"
        eng = self.engine()
        for _ in range(3):
            run_turn(eng, pcm_s(0.5))
        self.clock.t += stt_remote.BACKOFF_S + 1
        run_turn(eng, pcm_s(0.5))                                         # asks once, fails
        self.assertEqual(len(self.srv.state["posts"]), 4)
        run_turn(eng, pcm_s(0.5))
        self.assertEqual(len(self.srv.state["posts"]), 4)                # backing off again at once

    def test_a_success_between_failures_resets_the_count(self):
        eng = self.engine()
        for mode in ("503", "503", "ok", "503", "503"):
            self.srv.state["mode"] = mode
            run_turn(eng, pcm_s(0.5))
        self.srv.state["mode"] = "ok"
        self.assertEqual(run_turn(eng, pcm_s(0.5)).text, "hello there")
        self.assertEqual(len(self.srv.state["posts"]), 6)


class TestCancel(RemoteCase):
    def test_a_cancelled_turns_late_reply_is_dropped_and_nothing_falls_back(self):
        self.srv.state.update(mode="slow", delay=0.6)
        eng = self.engine(timeout_s=5.0)
        s = eng.open()
        s.feed(pcm_s(0.5))
        s.finish()
        self.assertTrue(wait_for(lambda: self.srv.state["posts"]))
        s.cancel()
        time.sleep(0.9)
        self.assertEqual(s.poll(), [])
        self.assertEqual((self.local.turns, eng.remote_fallbacks, eng.remote_turns), (0, 0, 0))

    def test_a_late_reply_that_still_arrives_is_dropped(self):
        self.srv.state.update(mode="slow", delay=0.3)
        eng = self.engine(timeout_s=5.0)
        s = eng.open()
        s.feed(pcm_s(0.5))
        with mock.patch.object(stt_remote.RemoteSttStream, "cancel", lambda self: self._cancelled.set()):
            s.finish()                                                   # cancel only flags: the reply comes back
            self.assertTrue(wait_for(lambda: self.srv.state["posts"]))
            s.cancel()
        time.sleep(0.6)
        self.assertEqual(s.poll(), [])
        self.assertEqual(self.local.turns, 0)


class TestLongTurn(RemoteCase):
    def test_over_30_s_the_server_gets_the_last_30_s_and_the_stats_say_so(self):
        pcm = pcm_s(1, b"\x01\x00") + pcm_s(30, b"\x02\x00")
        with self.assertLogs(LOGGER, logging.WARNING) as logs:
            ev = run_turn(self.engine(), pcm)
        sent = self.srv.state["posts"][0]["pcm"]
        self.assertEqual(len(sent), 30 * BYTES_PER_S)
        self.assertEqual(sent, pcm[-30 * BYTES_PER_S:])
        self.assertEqual((ev.text, ev.stats["cut_ms"]), ("hello there", 1000))
        self.assertTrue(any("sent the last 30 s" in r for r in logs.output))

    def test_a_smaller_limit_from_health_wins(self):
        self.srv.state["health"]["max_audio_s"] = 10
        eng = self.engine()
        eng.health()
        run_turn(eng, pcm_s(12))
        self.assertEqual(len(self.srv.state["posts"][0]["pcm"]), 10 * BYTES_PER_S)


class TestAddressRules(unittest.TestCase):
    def test_another_machine_is_refused_without_the_setting_naming_it_not_the_address(self):
        for url in ("http://192.168.1.5:9000", "http://100.64.0.7:9000", "https://speech.example.com"):
            with self.assertRaises(ValueError) as cm:
                stt_remote.RemoteStt(url, FakeLocal())
            msg = str(cm.exception)
            self.assertIn("stt_remote_ok", msg)
            self.assertIn("the caller's audio", msg)
            for part in ("192.168", "100.64", "example.com", "9000", "tts_remote_ok"):
                self.assertNotIn(part, msg)

    def test_with_the_setting_private_tailnet_and_https_are_accepted_without_any_request(self):
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("network used")):
            for url in ("http://192.168.1.5:9000", "http://100.64.0.7:9000", "http://10.0.0.2:9000",
                        "https://speech.example.com", "http://127.0.0.1:9000"):
                e = stt_remote.RemoteStt(url, FakeLocal(), remote_ok=True)
                self.assertEqual(e.leaves_machine, "127.0.0.1" not in url, url)

    def test_with_the_setting_public_plain_http_names_and_credentials_are_still_refused(self):
        for url in ("http://example.com:9000", "http://8.8.8.8:9000", "http://user:pw@192.168.1.5:9000",
                    "http://192.168.1.5:9000/?x=1", "ftp://192.168.1.5", "https://127.0.0.1:9000", ""):
            with self.assertRaises(ValueError, msg=url) as cm:
                stt_remote.RemoteStt(url, FakeLocal(), remote_ok=True)
            for part in ("example.com", "8.8.8.8", "192.168", "user:", "pw@"):
                self.assertNotIn(part, str(cm.exception))


class TestTheAddressNeverShows(RemoteCase):
    def test_no_log_line_detail_or_check_line_carries_the_address(self):
        port = str(self.srv.port)
        texts = []
        with self.assertLogs(LOGGER, logging.DEBUG) as logs:
            logging.getLogger(LOGGER).debug("start")                     # assertLogs needs one line at least
            for mode in ("400", "403", "500", "503", "badjson", "slow"):
                self.srv.state.update(mode=mode, delay=0.5)
                eng = self.engine(timeout_s=0.2)
                ev = run_turn(eng, pcm_s(0.5))
                texts += [ev.text, ev.why, json.dumps(ev.stats)]
            texts += [eng.describe(), selfcheck.check_stt_server(eng)[1]]
            down = self.engine(url="http://127.0.0.1:1", timeout_s=0.2)
            texts += [down.describe(), selfcheck.check_stt_server(down)[1], run_turn(down, pcm_s(0.5)).why or ""]
        texts += logs.output
        for t in texts:
            for part in (port, "127.0.0.1", "http://", "localhost"):
                self.assertNotIn(part, t)

    def test_the_engines_refusal_does_not_carry_the_address(self):
        cfg = cfgmod.VoiceConfig(stt="remote", stt_remote_url="http://192.168.1.5:9000", opening="x")
        with mock.patch.object(engines, "_pick", return_value=engines.Picked(FakeLocal(), "fake", "auto")):
            with self.assertRaises(engines.Unavailable) as cm:
                engines._make_stt("remote", cfg)
        self.assertIn("stt_remote_ok", str(cm.exception))
        self.assertNotIn("192.168", str(cm.exception))


class TestSelfCheck(RemoteCase):
    def test_the_server_check_reads_health(self):
        ok, line = selfcheck.check_stt_server(self.engine())
        self.assertTrue(ok, line)
        self.assertIn("Parakeet v3 MLX is ready", line)
        self.assertRegex(line, r"health answered in \d+ ms")
        self.assertIn("falls back to whisper base.en", line)
        self.assertEqual(self.srv.state["gets"], ["/v1/health"])

    def test_not_ready_wrong_version_and_no_answer_fail(self):
        self.srv.state["health"]["ready"] = False
        self.assertIn("not ready", selfcheck.check_stt_server(self.engine())[1])
        self.srv.state["health"].update(ready=True, version=2)
        self.assertIn("protocol version", selfcheck.check_stt_server(self.engine())[1])
        ok, line = selfcheck.check_stt_server(self.engine(url="http://127.0.0.1:1", timeout_s=0.3))
        self.assertFalse(ok)

    def test_a_strange_engine_name_is_cleaned(self):
        self.srv.state["health"]["engine"] = "Evil\n<b>engine</b> at http://10.0.0.9:1/x" + "y" * 80
        name = self.engine().health()["engine"]
        self.assertLessEqual(len(name), 40)
        for bad in ("\n", "<", ":", "/"):
            self.assertNotIn(bad, name)

    def test_check_engines_adds_the_server_line_and_the_fixed_info_line(self):
        class Tts:
            engine_note = "fake (test)"

            def open(self):
                return types.SimpleNamespace(push=lambda t: None, finish=lambda: None, read=lambda n: b"\x00\x00",
                                             done=True, failed=False, cancel=lambda: None)
        eng = self.engine()
        eng.engine_note = "remote (set in voice.toml)"
        self.assertEqual([lvl for lvl, _ in selfcheck.check_engines(eng, Tts())], ["ok", "ok", "ok"])   # loopback: stays here
        eng.leaves_machine = True
        out = selfcheck.check_engines(eng, Tts())
        self.assertEqual([lvl for lvl, _ in out], ["ok", "ok", "info", "ok"])
        self.assertIn("ran a 1 s test tone", out[0][1])                  # the tone went to the server: it hears nothing
        self.assertEqual(out[2][1], selfcheck.REMOTE_STT_NOTE)
        self.assertEqual(self.local.turns, 0)

    def test_a_down_server_fails_the_check_even_though_the_tone_falls_back(self):
        eng = self.engine(url="http://127.0.0.1:1", timeout_s=0.3)
        ok_tone, _ = selfcheck.check_stt(eng)
        ok_server, _ = selfcheck.check_stt_server(eng)
        self.assertEqual((ok_tone, ok_server), (True, False))


class TestPickAndSettings(RemoteCase):
    def cfg(self, **kw):
        return cfgmod.from_dict({"opening": "x", **kw})

    def test_settings_default_off_and_strict(self):
        c = cfgmod.VoiceConfig()
        self.assertEqual((c.stt_remote_ok, c.stt_remote_url, c.stt_remote_timeout_s), (False, "", 3.0))
        for bad in ({"stt_remote_ok": "yes"}, {"stt": "remote"}, {"stt_remote_timeout_s": 0},
                    {"stt": "remote", "stt_remote_url": "http://127.0.0.1:1", "stt_remote_timeout_s": 8},
                    {"pager_stt": "remote"}):
            with self.assertRaises(cfgmod.ConfigError, msg=bad):
                self.cfg(**bad)
        self.assertEqual(self.cfg(stt_remote_timeout_s=2).stt_remote_timeout_s, 2.0)

    def test_auto_never_picks_remote(self):
        for system in ("Linux", "Darwin"):
            self.assertNotIn("remote", engines._stt_order(cfgmod.VoiceConfig(), system, ultra=lambda: "no"))
        self.assertNotIn("remote", engines._auto_stt())

    def test_named_remote_wraps_what_auto_picks_and_names_the_servers_engine(self):
        cfg = self.cfg(stt="remote", stt_remote_url=self.srv.url, whisper_model="/models/whisper/base.en")
        real = engines._make_stt

        def make(name, c, probe=False):
            if name == "whisper":
                return FakeLocal()
            if name == "remote":
                return real(name, c, probe)
            raise engines.Unavailable(f"not available: {name}")
        with mock.patch.object(engines, "_make_stt", make), \
                mock.patch.object(engines, "_stt_order", return_value=["parakeet", "whisper"]):
            picked = engines.pick_stt(cfg)
        self.assertEqual(picked.name, "remote")
        self.assertIsInstance(picked.engine.local, FakeLocal)
        self.assertEqual(picked.engine.engine_note, "remote (set in voice.toml; Parakeet v3 MLX on a speech server on "
                                                     "this machine; fallback whisper base.en)")
        self.assertEqual(self.srv.state["gets"], ["/v1/health"])

    def test_the_why_line_for_another_machine_and_for_a_server_down_at_start(self):
        eng = self.engine()
        eng.leaves_machine = True
        self.assertEqual(eng.describe(), "Parakeet v3 MLX on another machine of yours; fallback whisper base.en")
        down = self.engine(url="http://127.0.0.1:1", timeout_s=0.3)
        self.assertIn("did not answer at start", down.describe())

    def test_availability_rows(self):
        whisper = dict(system="Linux", have_module=lambda n: n == "faster_whisper", model_folder=lambda m: "/m")
        ok = engines.availability(self.cfg(stt="remote", stt_remote_url="http://100.64.0.7:9000", stt_remote_ok=True),
                                  **whisper)
        self.assertEqual(ok["stt"]["pick"], "remote")
        no = engines.availability(self.cfg(stt="remote", stt_remote_url="http://100.64.0.7:9000"), **whisper)
        self.assertIn("stt_remote_ok", no["stt"]["unavailable"]["remote"])
        self.assertNotIn("100.64", no["stt"]["unavailable"]["remote"])
        alone = engines.availability(self.cfg(stt="remote", stt_remote_url="http://100.64.0.7:9000", stt_remote_ok=True),
                                     system="Linux", have_module=lambda n: False, model_folder=lambda m: None)
        self.assertEqual(alone["stt"]["unavailable"]["remote"], "no local engine to fall back on")

    def test_no_local_fallback_is_an_error_that_says_so(self):
        cfg = self.cfg(stt="remote", stt_remote_url=self.srv.url)
        with mock.patch.object(engines, "_stt_order", return_value=[]):
            with self.assertRaises(engines.Unavailable) as cm:
                engines.pick_stt(cfg)
        self.assertIn("local engine to fall back on", str(cm.exception))


class TestWritesNothing(RemoteCase):
    def test_no_file_is_opened_for_writing_during_a_turn(self):
        import builtins
        real = builtins.open

        def guarded(f, mode="r", *a, **k):
            if any(c in str(mode) for c in "wax+"):
                raise AssertionError("write-mode open during a remote turn")
            return real(f, mode, *a, **k)
        with mock.patch.object(builtins, "open", guarded):
            self.assertEqual(run_turn(self.engine(), pcm_s(0.5)).text, "hello there")


if __name__ == "__main__":
    unittest.main()
