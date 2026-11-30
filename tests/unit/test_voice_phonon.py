"""The Phonon speech client, the engine selection that finds a speech server, the remote opt-in and the
time-to-first-audio numbers. The speech server here is a fake HTTP server on a loopback port inside the test
process that follows the documented request format; no real network, no model, no audio device. The REAL server
was not run by these tests."""
import contextlib
import http.server
import json
import logging
import os
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone.voice import config as cfgmod  # noqa: E402
from sparephone.voice import engines, tts, tts_flite  # noqa: E402
from voice_fakes import Sim, FakeTts  # noqa: E402

TOKEN = "s3cret-token-value-0123456789"


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def tone(n, rate_unused=None):
    return struct.pack("<%dh" % n, *[(i * 37) % 2000 - 1000 for i in range(n)])


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        S = self.server.state
        S["gets"].append(self.path)
        if S["health_delay"]:
            time.sleep(S["health_delay"])
        code = S["health"]
        body = json.dumps({"status": "ok", "engine": "phonon"}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        S = self.server.state
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        S["requests"].append({"path": self.path, "body": body, "headers": dict(self.headers.items())})
        if S["token"] and self.headers.get("Authorization") != "Bearer " + S["token"]:
            msg = b'{"detail":"unauthorized"}'
            self.send_response(401)
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return
        if S["stream_status"] != 200:
            self.send_response(S["stream_status"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/pcm")
        if S["send_rate"]:
            self.send_header("X-Sample-Rate", str(S["rate"]))
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            for _ in range(S["chunks"]):
                if S["first_delay"]:
                    time.sleep(S["first_delay"])
                    S["first_delay"] = 0
                data = tone(S["chunk_samples"])
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                self.wfile.flush()
                if S["slow"]:
                    time.sleep(0.05)
            self.wfile.write(b"0\r\n\r\n")
        except OSError:
            S["client_gone"] = True


class Fake:
    """A running fake speech server on a loopback port."""

    def __init__(self, **state):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.daemon_threads = True
        self.srv.handle_error = lambda *a: None          # a client that hangs up mid-answer is the point of some tests
        self.srv.state = {"health": 200, "health_delay": 0, "stream_status": 200, "send_rate": True, "rate": 24000,
                          "chunks": 4, "chunk_samples": 2400, "slow": False, "first_delay": 0, "token": "",
                          "requests": [], "gets": [], **state}
        threading.Thread(target=self.srv.serve_forever, args=(0.01,), daemon=True).start()
        self.state = self.srv.state
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Case(unittest.TestCase):
    def serve(self, **state):
        f = Fake(**state)
        self.addCleanup(f.close)
        return f

    def drain(self, stream, timeout=5):
        out = bytearray()
        wait_for(lambda: (out.extend(stream.read(100000)), stream.done or stream.failed)[1], timeout)
        return bytes(out)

    def setUp(self):
        self._env = mock.patch.dict(os.environ)
        self._env.start()
        self.addCleanup(self._env.stop)
        for k in ("PHONON_SPEECH_TOKEN", "PHONON_SPEECH_TOKEN_FILE"):
            os.environ.pop(k, None)


class TestPhononClient(Case):
    def test_request_is_the_stream_endpoint_with_only_the_text_and_the_voice(self):
        f = self.serve()
        s = tts.PhononTts(f.base, voice="Delia").open()
        s.push("Hello there.")
        s.finish()
        self.drain(s)
        req = f.state["requests"][0]
        self.assertEqual(req["path"], "/v1/audio/speech/stream")
        self.assertEqual(req["body"], {"input": "Hello there.", "voice": "Delia"})
        self.assertNotIn("Authorization", req["headers"])

    def test_an_empty_voice_is_left_out_so_the_server_default_speaks(self):
        f = self.serve()
        s = tts.PhononTts(f.base).open()
        s.push("Hi.")
        s.finish()
        self.drain(s)
        self.assertEqual(f.state["requests"][0]["body"], {"input": "Hi."})

    def test_a_url_ending_in_the_old_whole_wav_path_still_works(self):
        f = self.serve()
        s = tts.PhononTts(f.base + "/v1/audio/speech").open()
        s.push("Hi.")
        s.finish()
        self.drain(s)
        self.assertEqual(f.state["requests"][0]["path"], "/v1/audio/speech/stream")

    def test_24k_audio_is_resampled_in_memory_to_16k_whole_samples(self):
        f = self.serve(chunks=4, chunk_samples=2400)           # 9600 samples at 24 kHz = 0.4 s
        s = tts.PhononTts(f.base).open()
        s.push("Hi.")
        s.finish()
        pcm = self.drain(s)
        self.assertEqual(len(pcm) % 2, 0)
        self.assertAlmostEqual(len(pcm) // 2, 6400, delta=4)  # 0.4 s at 16 kHz
        self.assertEqual(s.sentence_bytes, [len(pcm)])

    def test_16k_audio_passes_through_untouched(self):
        f = self.serve(rate=16000, chunks=2, chunk_samples=800)
        s = tts.PhononTts(f.base).open()
        s.push("Hi.")
        s.finish()
        self.assertEqual(len(self.drain(s)), 2 * 2 * 800)

    def test_a_server_that_does_not_say_its_sample_rate_is_a_failure_not_noise(self):
        f = self.serve(send_rate=False)
        s = tts.PhononTts(f.base).open()
        s.push("Hi.")
        s.finish()
        self.assertTrue(wait_for(lambda: s.failed))
        self.assertEqual(s.read(10000), b"")

    def test_an_error_status_fails_the_stream(self):
        f = self.serve(stream_status=503)
        s = tts.PhononTts(f.base).open()
        s.push("Hi.")
        s.finish()
        self.assertTrue(wait_for(lambda: s.failed))

    def test_cancel_closes_the_connection_quickly(self):
        f = self.serve(chunks=400, slow=True)
        s = tts.PhononTts(f.base).open()
        s.push("A long sentence.")
        self.assertTrue(wait_for(lambda: s.read(1)))
        t0 = time.monotonic()
        s.cancel()
        self.assertLess(time.monotonic() - t0, 0.3)
        self.assertEqual(s.read(10000), b"")
        self.assertTrue(wait_for(lambda: f.state.get("client_gone")))

    def test_a_first_chunk_is_not_held_back_waiting_for_more_bytes(self):
        f = self.serve(chunks=3, chunk_samples=100, slow=True)   # 200 bytes per chunk, far below any read size
        s = tts.PhononTts(f.base).open()
        s.push("Hi.")
        t0 = time.monotonic()
        self.assertTrue(wait_for(lambda: s.read(1), 1.0))
        self.assertLess(time.monotonic() - t0, 0.04)


class TestFirstAudioNumbers(Case):
    def test_each_sentence_records_its_time_to_first_audio(self):
        f = self.serve(first_delay=0.15)
        e = tts.PhononTts(f.base)
        s = e.open()
        s.push("One.")
        s.push("Two.")
        s.finish()
        self.drain(s)
        self.assertEqual(len(e.first_audio_ms), 2)
        self.assertGreaterEqual(e.first_audio_ms[0], 140)
        self.assertTrue(all(isinstance(v, int) and v >= 0 for v in e.first_audio_ms))
        self.assertEqual(len(s.first_audio_ms), 2)

    def test_flite_and_the_generic_client_record_them_too(self):
        f = self.serve()
        e = tts.HttpTts(f.base + "/speak")
        s = e.open()
        s.push("One.")
        s.finish()
        self.drain(s)
        self.assertEqual(len(e.first_audio_ms), 1)

    def test_the_session_stats_carry_count_median_and_max(self):
        sim = Sim()
        sim.tts.first_audio_ms = [30, 50, 40, 400]
        st = sim.session.stats()
        self.assertEqual((st["tts_sentences"], st["tts_first_audio_ms_median"], st["tts_first_audio_ms_max"]),
                         (4, 45, 400))

    def test_an_engine_with_no_numbers_gives_zero_not_a_crash(self):
        st = Sim().session.stats()
        self.assertEqual((st["tts_sentences"], st["tts_first_audio_ms_median"], st["tts_first_audio_ms_max"]), (0, 0, 0))


class TestToken(Case):
    def test_the_token_comes_from_the_environment_and_is_sent_as_a_bearer_header(self):
        os.environ["PHONON_SPEECH_TOKEN"] = TOKEN
        f = self.serve(token=TOKEN)
        s = tts.PhononTts(f.base).open()
        s.push("Hi.")
        s.finish()
        self.assertGreater(len(self.drain(s)), 0)
        self.assertEqual(f.state["requests"][0]["headers"]["Authorization"], "Bearer " + TOKEN)

    def test_the_token_can_come_from_a_private_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tok"
            p.write_text(TOKEN + "\n")
            p.chmod(0o600)
            os.environ["PHONON_SPEECH_TOKEN_FILE"] = str(p)
            f = self.serve(token=TOKEN)
            s = tts.PhononTts(f.base).open()
            s.push("Hi.")
            s.finish()
            self.assertGreater(len(self.drain(s)), 0)

    def test_a_token_file_others_can_read_is_refused_without_printing_it(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tok"
            p.write_text(TOKEN)
            p.chmod(0o644)
            os.environ["PHONON_SPEECH_TOKEN_FILE"] = str(p)
            with self.assertRaises(ValueError) as cm:
                tts.PhononTts("http://127.0.0.1:1")
            self.assertNotIn(TOKEN, str(cm.exception))
            self.assertIn("0600", str(cm.exception))

    def test_a_token_with_a_line_break_is_refused(self):
        os.environ["PHONON_SPEECH_TOKEN"] = "abc\r\nX-Evil: 1"
        with self.assertRaises(ValueError) as cm:
            tts.PhononTts("http://127.0.0.1:1")
        self.assertNotIn("abc", str(cm.exception))

    def test_a_rejected_token_never_shows_in_errors_logs_or_the_engine_note(self):
        os.environ["PHONON_SPEECH_TOKEN"] = TOKEN
        f = self.serve(token="a-different-token")
        seen = []

        class H(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage())
        h = H()
        root = logging.getLogger()
        old = root.level
        root.addHandler(h)
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(h), root.setLevel(old)))
        e = tts.PhononTts(f.base)
        s = e.open()
        s.push("Hi.")
        s.finish()
        self.assertTrue(wait_for(lambda: s.failed))
        with self.assertRaises(RuntimeError) as cm:
            list(e._synth("Hi.", threading.Event()))
        self.assertNotIn(TOKEN, str(cm.exception))
        self.assertFalse([m for m in seen if TOKEN in m])
        self.assertNotIn(TOKEN, repr(e))


class TestEndpointRules(unittest.TestCase):
    def ok(self, url, remote):
        tts._endpoint(url, remote)

    def bad(self, url, remote=True):
        with self.assertRaises(ValueError, msg=url):
            tts._endpoint(url, remote)

    def test_without_the_opt_in_only_http_on_this_machine_is_accepted(self):
        for url in ("http://127.0.0.1:8084", "http://localhost:8084", "http://[::1]:8084"):
            self.ok(url, False)
        for url in ("http://example.com", "http://192.168.1.5:8084", "https://example.com", "https://127.0.0.1",
                    "http://100.101.102.103:8084", "http://10.0.0.5"):
            self.bad(url, remote=False)

    def test_the_refusal_names_the_setting_that_would_allow_it(self):
        with self.assertRaises(ValueError) as cm:
            tts._endpoint("http://192.168.1.5:8084", False)
        self.assertIn("tts_remote_ok", str(cm.exception))

    def test_with_the_opt_in_plain_http_needs_a_private_or_tailnet_address(self):
        for url in ("http://192.168.1.5:8084", "http://10.1.2.3:8084", "http://172.16.0.9", "http://100.64.0.1:8084",
                    "http://100.127.255.254", "http://[fd7a:115c:a1e0::1]:8084", "http://169.254.1.1"):
            self.ok(url, True)
        for url in ("http://8.8.8.8:8084", "http://100.128.0.1", "http://example.com:8084",
                    "http://my-laptop.tailnet.ts.net:8084", "http://[2606:4700::1111]"):
            self.bad(url)

    def test_with_the_opt_in_https_is_accepted_for_any_host(self):
        self.ok("https://speech.example.com", True)
        self.ok("https://8.8.8.8:8443", True)

    def test_credentials_in_the_url_and_odd_schemes_are_refused(self):
        for url in ("http://user:pw@127.0.0.1:8084", "ftp://127.0.0.1", "file:///etc/passwd", "127.0.0.1:8084",
                    "http://", "https://user@example.com"):
            self.bad(url)

    def test_the_remote_setting_reaches_every_client_and_defaults_off(self):
        with self.assertRaises(ValueError):
            tts.PhononTts("http://192.168.1.5:8084")
        tts.PhononTts("http://192.168.1.5:8084", remote_ok=True)
        with self.assertRaises(ValueError):
            tts.HttpTts("http://192.168.1.5:8085/speak")
        tts.HttpTts("http://192.168.1.5:8085/speak", remote_ok=True)
        with self.assertRaises(ValueError):
            tts.HttpTts("http://127.0.0.1:8085/speak", cancel_url="http://192.168.1.5:8085/c")
        self.assertFalse(cfgmod.VoiceConfig().tts_remote_ok)
        self.assertTrue(cfgmod.from_dict({"opening": "x", "tts_remote_ok": True}).tts_remote_ok)

    def test_a_remote_client_sends_only_the_text_and_voice_and_the_token(self):
        f = Fake()
        self.addCleanup(f.close)
        os.environ["PHONON_SPEECH_TOKEN"] = TOKEN
        # Loopback address, so the fake can serve it; the request builder is the same code the remote path uses.
        s = tts.PhononTts(f.base, voice="Delia", remote_ok=True).open()
        s.push("Hello.")
        s.finish()
        wait_for(lambda: s.done)
        req = f.state["requests"][0]
        self.assertEqual(sorted(req["body"]), ["input", "voice"])
        self.assertEqual(sorted(k for k in req["headers"] if k.lower().startswith("x-")), [])

    def test_https_to_a_remote_host_uses_a_verifying_context(self):
        import ssl
        e = tts.PhononTts("https://speech.example.com", remote_ok=True)
        with mock.patch("http.client.HTTPSConnection") as C:
            e._open_connection(e._u)
        ctx = C.call_args.kwargs["context"]
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)


class TestSelection(Case):
    def setUp(self):
        super().setUp()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(engines, "PROBE_TIMEOUT_S", 0.3).start()
        mock.patch("platform.system", lambda: "Linux").start()
        self.flite = mock.patch("shutil.which", lambda n: "/usr/bin/flite" if n == "flite" else None).start()
        mock.patch.object(tts_flite.FliteTts, "_probe", lambda self: None).start()

    def cfg(self, url, **kw):
        return cfgmod.from_dict({"opening": "x", "tts_phonon_url": url, "tts_url": url + "/speak", **kw})

    def test_a_phonon_server_that_answers_is_used_and_the_line_says_why(self):
        f = self.serve()
        p = engines.pick_tts(self.cfg(f.base))
        self.assertEqual(p.name, "phonon")
        self.assertIn("auto", p.why)
        self.assertIn("answered", p.why)
        self.assertIn(f"127.0.0.1:{f.port}", p.why)
        self.assertEqual(f.state["gets"], ["/health"])
        self.assertTrue(p.engine.engine_note.startswith("phonon (auto"))
        self.assertIn("tts=phonon (auto", engines.describe(p, p))

    def test_the_probe_runs_once_at_start_never_per_sentence(self):
        f = self.serve()
        p = engines.pick_tts(self.cfg(f.base))
        s = p.engine.open()
        for _ in range(3):
            s.push("One.")
        s.finish()
        self.drain(s)
        self.assertEqual(len(f.state["gets"]), 1)
        self.assertEqual(len(f.state["requests"]), 3)

    def test_no_server_on_linux_falls_back_to_flite_and_says_what_it_tried(self):
        p = engines.pick_tts(self.cfg(f"http://127.0.0.1:{closed_port()}"))
        self.assertEqual(p.name, "flite")
        self.assertIn("auto, after phonon: not available", p.why)
        self.assertIn("no answer", p.why)

    def test_a_slow_server_counts_as_down_and_selection_does_not_hang(self):
        f = self.serve(health_delay=1.5)
        t0 = time.monotonic()
        p = engines.pick_tts(self.cfg(f.base))
        self.assertLess(time.monotonic() - t0, 1.2)
        self.assertEqual(p.name, "flite")
        self.assertIn("did not answer", p.why)

    def test_a_server_whose_health_check_errors_is_down(self):
        f = self.serve(health=500)
        self.assertEqual(engines.pick_tts(self.cfg(f.base)).name, "flite")

    def test_a_generic_http_server_that_answers_is_used_when_phonon_is_down(self):
        f = self.serve()
        cfg = cfgmod.from_dict({"opening": "x", "tts_phonon_url": f"http://127.0.0.1:{closed_port()}",
                                "tts_url": f.base + "/speak"})
        p = engines.pick_tts(cfg)
        self.assertEqual(p.name, "http")
        self.assertIn("after phonon", p.why)

    def test_no_flite_and_no_server_keeps_the_old_last_choice_http(self):
        mock.patch("shutil.which", lambda n: None).start()
        p = engines.pick_tts(self.cfg(f"http://127.0.0.1:{closed_port()}"))
        self.assertEqual(p.name, "http")

    def test_a_named_engine_is_never_swapped_and_never_probed(self):
        f = self.serve()
        self.assertEqual(engines.pick_tts(self.cfg(f.base, tts="flite")).name, "flite")
        self.assertEqual(f.state["gets"], [])
        down = f"http://127.0.0.1:{closed_port()}"
        p = engines.pick_tts(self.cfg(down, tts="phonon"))
        self.assertEqual((p.name, p.why), ("phonon", "set in voice.toml"))
        mock.patch("shutil.which", lambda n: None).start()
        with self.assertRaises(engines.Unavailable):
            engines.pick_tts(self.cfg(down, tts="flite"))

    def test_a_remote_server_is_not_probed_or_used_without_the_opt_in(self):
        with mock.patch.object(engines, "probe_server") as probe:
            p = engines.pick_tts(self.cfg("http://192.168.1.5:8084"))
        probe.assert_not_called()
        self.assertEqual(p.name, "flite")
        self.assertIn("tts_remote_ok", p.why)
        with self.assertRaises(engines.Unavailable) as cm:
            engines.pick_tts(self.cfg("http://192.168.1.5:8084", tts="phonon"))
        self.assertIn("tts_remote_ok", str(cm.exception))

    def test_a_remote_server_is_probed_and_used_with_the_opt_in(self):
        with mock.patch.object(engines, "probe_server", return_value=(True, "answered in 4 ms")) as probe:
            p = engines.pick_tts(self.cfg("http://192.168.1.5:8084", tts_remote_ok=True))
        self.assertEqual(p.name, "phonon")
        self.assertEqual(probe.call_args.args[0], "http://192.168.1.5:8084/health")

    def test_the_probe_sends_no_token_and_no_words(self):
        os.environ["PHONON_SPEECH_TOKEN"] = TOKEN
        seen = {}
        f = self.serve()
        orig = _Handler.do_GET

        def spy(self_):
            seen["headers"] = dict(self_.headers.items())
            orig(self_)
        with mock.patch.object(_Handler, "do_GET", spy):
            engines.pick_tts(self.cfg(f.base))
        self.assertNotIn("Authorization", seen["headers"])

    def test_on_a_mac_the_generic_server_is_still_first_and_nothing_running_still_means_http(self):
        mock.patch("platform.system", lambda: "Darwin").start()
        g = self.serve()
        p = self.serve()
        cfg = cfgmod.from_dict({"opening": "x", "tts_phonon_url": p.base, "tts_url": g.base + "/speak"})
        self.assertEqual(engines.pick_tts(cfg).name, "http")
        self.assertEqual(p.state["gets"], [])
        cfg = cfgmod.from_dict({"opening": "x", "tts_phonon_url": p.base,
                                "tts_url": f"http://127.0.0.1:{closed_port()}/speak"})
        self.assertEqual(engines.pick_tts(cfg).name, "phonon")
        cfg = cfgmod.from_dict({"opening": "x", "tts_phonon_url": f"http://127.0.0.1:{closed_port()}",
                                "tts_url": f"http://127.0.0.1:{closed_port()}/speak"})
        self.assertEqual(engines.pick_tts(cfg).name, "http")

    def test_the_default_voice_toml_no_longer_pins_flite(self):
        self.assertEqual(engines.suggest(which=lambda n: "/usr/bin/flite")[1], "auto")

    def test_the_pager_and_the_voice_agent_use_the_same_pick(self):
        from sparephone import pager
        from sparephone.voice import cli
        self.assertIs(pager.speechengines.pick_speech, engines.pick_speech)
        self.assertIs(cli.enginemod.pick_speech, engines.pick_speech)


class TestSettings(unittest.TestCase):
    def test_new_settings_have_safe_defaults_and_are_typed(self):
        c = cfgmod.VoiceConfig()
        self.assertEqual((c.tts_remote_ok, c.tts_phonon_url), (False, "http://127.0.0.1:8084"))
        for bad in ({"tts_remote_ok": "yes"}, {"tts_phonon_url": 5}):
            with self.assertRaises(cfgmod.ConfigError):
                cfgmod.from_dict({"opening": "x", **bad})

    def test_no_default_url_leaves_this_machine(self):
        for k in ("tts_url", "tts_phonon_url", "tts_cancel_url"):
            v = getattr(cfgmod.VoiceConfig(), k)
            self.assertTrue(v == "" or "127.0.0.1" in v, k)


if __name__ == "__main__":
    unittest.main()
