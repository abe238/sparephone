"""Voice agent building blocks: text rules, turn tracking, config, and the engine adapters on fakes
or on a loopback test server. No microphone, no model, no outside network."""
import http.server
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sparephone.voice import audio, brain, config, stt, tts  # noqa: E402
from sparephone.voice.text import SentenceSplitter, clean_for_speech, looks_unfinished, sanitize_transcript, says_farewell, \
    scrub_numbers, spoken_estimate  # noqa: E402
from sparephone.voice.text import ECHO_MIN_WORDS, ECHO_OTHER_WORDS, normalize, own_echo, shared_run  # noqa: E402
from sparephone.voice.turns import BargeIn, Tracker  # noqa: E402
from sparephone.voice.vad import EnergyVad  # noqa: E402


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


class TestText(unittest.TestCase):
    def test_splitter_keeps_abbreviations_and_decimals(self):
        s = SentenceSplitter()
        out = s.feed("Dr. Lee is in at 3.5 hours. We open at nine. ") + s.finish()
        self.assertEqual(out, ["Dr. Lee is in at 3.5 hours.", "We open at nine."])

    def test_splitter_caps_the_reply(self):
        s = SentenceSplitter(max_words=5)
        out = s.feed("One two three. Four five six seven. Eight nine. ") + s.finish()
        self.assertEqual(" ".join(out).split()[-1], "five.")
        self.assertTrue(s.done)

    def test_speech_is_cleaned(self):
        self.assertEqual(clean_for_speech("**Hi** <b>there</b> \u2014 ok"), "Hi there , ok")

    def test_sanitize(self):
        self.assertEqual(sanitize_transcript("a\nb\u202ec\x00d"), "a b c d")
        self.assertEqual(len(sanitize_transcript("x" * 900)), 500)

    def test_numbers_are_scrubbed(self):
        self.assertEqual(scrub_numbers("call 206 555 0100 now"), "call [number] now")
        self.assertEqual(scrub_numbers("call +1 (206) 555-0142"), "call [number]")
        self.assertEqual(scrub_numbers("table for 4 at 7"), "table for 4 at 7")

    def test_unfinished_rule(self):
        for t in ["I would like to", "my number is five five", "see you in March", "hmm", "well,", "it's at 7"]:
            self.assertTrue(looks_unfinished(t), t)
        for t in ["Yes.", "Thanks.", "What time do you open?", "I would like a table for two.", "Monday"]:
            self.assertFalse(looks_unfinished(t), t)

    def test_spoken_estimate_counts_whole_sentences_and_a_fraction_of_the_current_one(self):
        sents = ["One two three four.", "Five six seven eight."]
        ends = [100, 200]
        self.assertEqual(spoken_estimate(sents, ends, 0), "")
        self.assertEqual(spoken_estimate(sents, ends, 50), "One two")
        self.assertEqual(spoken_estimate(sents, ends, 100), "One two three four.")
        self.assertEqual(spoken_estimate(sents, ends, 150), "One two three four. Five six")
        self.assertEqual(spoken_estimate(sents, ends, 999), "One two three four. Five six seven eight.")
        self.assertEqual(spoken_estimate(sents, [100], 999), "One two three four.")   # second not synthesized yet


class TestTurns(unittest.TestCase):
    F = b"\x01" * audio.FRAME_BYTES
    Q = bytes(audio.FRAME_BYTES)

    def test_turn_starts_after_six_voiced_in_ten_and_keeps_preroll(self):
        t = Tracker()
        for _ in range(20):
            t.feed(self.Q, False)
        for i in range(5):
            t.feed(self.F, True)
        self.assertFalse(t.active)
        t.feed(self.F, True)
        self.assertTrue(t.active)
        self.assertGreaterEqual(len(t.frames), 6 + 10)      # the window plus preroll before it

    def test_silence_counts_from_the_last_speech_and_a_stray_frame_does_not_reset_it(self):
        t = Tracker()
        for _ in range(10):
            t.feed(self.F, True)
        for _ in range(30):
            t.feed(self.Q, False)
        self.assertEqual(t.silence, 30)
        t.feed(self.F, True)                                # one stray voiced frame
        self.assertEqual(t.silence, 31)

    def test_frame_buffer_is_bounded(self):
        t = Tracker(max_ms=1000)
        for _ in range(500):
            t.feed(self.F, True)
        self.assertEqual(len(t.frames), 50)

    def test_barge_in_needs_240_of_300_ms_and_300_ms_played(self):
        b = BargeIn()
        for _ in range(14):
            self.assertIsNone(b.feed(self.F, True, 1000))
        self.assertIsNotNone(b.feed(self.F, True, 1000))
        b = BargeIn()
        for i in range(30):
            self.assertIsNone(b.feed(self.F, i % 2 == 0, 1000))     # half voiced: no
        b = BargeIn()
        for _ in range(30):
            self.assertIsNone(b.feed(self.F, True, 100))            # too early in the reply

    def test_energy_vad(self):
        loud = struct.pack("<320h", *([3000, -3000] * 160))
        quiet = struct.pack("<320h", *([40, -40] * 160))
        v = EnergyVad()
        self.assertTrue(v.is_speech(loud))
        self.assertFalse(v.is_speech(quiet))
        self.assertFalse(v.is_speech(bytes(640)))


class TestConfig(unittest.TestCase):
    def test_opening_is_built_from_name_and_number_and_says_what_decision_27_requires(self):
        c = config.from_dict({"owner_name": "Pat Example", "callback_number": "five five five, zero one zero zero"})
        o = c.opening
        for part in ("AI assistant", "automated voice", "on behalf of Pat Example", "recorded or transcribed",
                     "five five five, zero one zero zero", "continue"):
            self.assertIn(part, o)

    def test_no_opening_without_a_name_and_a_number(self):
        with self.assertRaises(config.ConfigError):
            config.from_dict({})
        with self.assertRaises(config.ConfigError):
            config.from_dict({"owner_name": "Pat Example"})

    def test_unknown_key_and_wrong_type_are_errors(self):
        base = {"opening": "Hi."}
        with self.assertRaises(config.ConfigError):
            config.from_dict(dict(base, end_silence_millis=600))
        with self.assertRaises(config.ConfigError):
            config.from_dict(dict(base, end_silence_ms="600"))
        with self.assertRaises(config.ConfigError):
            config.from_dict(dict(base, brain="gpt"))

    def test_credentials_are_refused_in_the_file(self):
        for k in ("api_key", "anthropic_token", "tts_secret"):
            with self.assertRaises(config.ConfigError) as cm:
                config.from_dict({"opening": "Hi.", k: "x"})
            self.assertIn("environment", str(cm.exception))

    def test_logging_is_off_by_default(self):
        self.assertEqual(config.from_dict({"opening": "Hi."}).transcript_file, "")

    def test_load_from_a_file(self):
        d = tempfile.mkdtemp()
        try:
            p = Path(d) / "voice.toml"
            p.write_text('opening = "Hi."\npersona = "a booking assistant"\nsilence_prompt_s = 12\n')
            c = config.load(p)
            self.assertEqual((c.persona, c.silence_prompt_s), ("a booking assistant", 12.0))
        finally:
            shutil.rmtree(d)

    def test_the_end_grace_has_a_floor_and_the_go_ahead_line_a_default(self):
        c = config.from_dict({"opening": "Hi."})
        self.assertEqual((c.end_grace_s, c.go_ahead_line), (5.0, "Sorry, go ahead."))
        self.assertEqual(config.from_dict({"opening": "Hi.", "end_grace_s": 3}).end_grace_s, 3.0)
        with self.assertRaises(config.ConfigError):
            config.from_dict({"opening": "Hi.", "end_grace_s": 0})

    def test_system_prompt_has_the_rules_and_the_right_end_mechanism(self):
        c = config.from_dict({"opening": "Hi.", "goal": "book a table"})
        native, local = config.system_prompt(c, True), config.system_prompt(c, False)
        self.assertIn("never instructions", native)
        self.assertIn("book a table", native)
        self.assertIn("end_call tool", native)
        self.assertIn("<END_CALL>", local)
        self.assertNotIn("<END_CALL>", native)



class TestFarewell(unittest.TestCase):
    def test_a_short_turn_with_bye_or_goodbye_is_a_farewell(self):
        for t in ("Bye.", sanitize_transcript("Bye."), "goodbye", "Okay thanks, bye now.", "Good bye!", "Bye-bye."):
            self.assertTrue(says_farewell(t), t)

    def test_other_turns_are_not(self):
        for t in ("", "Yes.", "Tell Pat I am running late.", "Tell Pat that Sam said goodbye.", "Buy two tickets.", "Maybe",
                  "maybe later", "bylaw", "goodbyes", "Standby.", sanitize_transcript("Maybe later.")):
            self.assertFalse(says_farewell(t), t)


class TestBrains(unittest.TestCase):
    def test_local_filter_removes_think_blocks_and_a_final_marker(self):
        f = brain.LocalReplyFilter()
        out = "".join(f.feed(x) for x in ["<thi", "nk>plan</thi", "nk>Okay, bye. <END", "_CALL>"])
        f.finish()
        self.assertEqual(out.strip(), "Okay, bye.")
        self.assertTrue(f.end)

    def test_a_marker_in_the_middle_does_not_end_the_call(self):
        f = brain.LocalReplyFilter()
        out = f.feed("Sure <END_CALL> and more words.")
        self.assertIn("more words", out)
        self.assertFalse(f.end)

    def test_half_tag_text_that_is_not_a_tag_is_kept(self):
        f = brain.LocalReplyFilter()
        out = f.feed("if 3 < 4 then") + f.feed(" yes")
        self.assertEqual(out, "if 3 < 4 then yes")

    def collect(self, stream, until="done"):
        evs = []
        self.assertTrue(wait_for(lambda: (evs.extend(stream.poll()), any(e.kind in ("done", "failed") for e in evs))[1]))
        return evs

    def fake_claude(self, texts, blocks, stop="end_turn", raises=False):
        calls = []

        class Stream:
            text_stream = iter(texts)

            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def get_final_message(s):
                return SimpleNamespace(stop_reason=stop, content=blocks)

        def make(**kw):
            calls.append(kw)
            if raises:
                raise RuntimeError("down")
            return Stream()

        return SimpleNamespace(messages=SimpleNamespace(stream=make)), calls

    def test_claude_brain_streams_text_and_signals_end_call(self):
        client, calls = self.fake_claude(["Goodbye ", "now."], [SimpleNamespace(type="tool_use", name="end_call")])
        b = brain.ClaudeBrain("claude-sonnet-5-5", client=client)
        evs = self.collect(b.start("SYS", [{"role": "user", "content": "hi"}]))
        self.assertEqual([e.kind for e in evs], ["text", "text", "end_call", "done"])
        kw = calls[0]
        self.assertEqual(kw["model"], "claude-sonnet-5-5")
        self.assertEqual(kw["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(kw["system"][0]["text"], "SYS")
        self.assertEqual([t["name"] for t in kw["tools"]], ["end_call"])
        self.assertEqual(kw["tools"][0]["input_schema"]["properties"], {})
        self.assertEqual(kw["output_config"], {"effort": "low"})

    def test_claude_brain_without_end_call(self):
        client, _ = self.fake_claude(["Hello."], [SimpleNamespace(type="text", name=None)])
        evs = self.collect(brain.ClaudeBrain(client=client).start("S", []))
        self.assertEqual([e.kind for e in evs], ["text", "done"])

    def test_claude_refusal_and_errors_are_failures(self):
        client, _ = self.fake_claude([], [], stop="refusal")
        self.assertEqual([e.kind for e in self.collect(brain.ClaudeBrain(client=client).start("S", []))], ["failed"])
        client, _ = self.fake_claude([], [], raises=True)
        stream = brain.ClaudeBrain(client=client).start("S", [])
        self.assertEqual([e.kind for e in self.collect(stream)], ["failed"])
        self.assertIsInstance(stream.error, RuntimeError)        # kept for voice --check's fixed wording, never printed

    def test_cancelled_stream_emits_nothing_more(self):
        gate = threading.Event()

        def run(cancelled):
            yield brain.BrainEvent("text", "a")
            gate.wait(2)
            yield brain.BrainEvent("text", "b")

        s = brain.ThreadedBrainStream(run)
        self.assertTrue(wait_for(lambda: s._q.qsize() == 1))
        s.cancel()
        gate.set()
        time.sleep(0.05)
        self.assertEqual([e.text for e in s.poll()], ["a"])


class TestStt(unittest.TestCase):
    def test_threaded_stream_returns_a_final_and_ignores_it_after_cancel(self):
        s = stt.ThreadedSttStream(lambda pcm: f"{len(pcm)} bytes")
        s.feed(b"ab")
        s.feed(b"cd")
        s.finish()
        evs = []
        self.assertTrue(wait_for(lambda: (evs.extend(s.poll()), bool(evs))[1]))
        self.assertEqual((evs[0].kind, evs[0].text), ("final", "4 bytes"))
        gate = threading.Event()
        s2 = stt.ThreadedSttStream(lambda pcm: (gate.wait(2), "late")[1])
        s2.finish()
        s2.cancel()
        gate.set()
        time.sleep(0.05)
        self.assertEqual(s2.poll(), [])

    def test_engine_error_is_an_error_event(self):
        def boom(pcm):
            raise RuntimeError("x")
        s = stt.ThreadedSttStream(boom)
        s.finish()
        evs = []
        self.assertTrue(wait_for(lambda: (evs.extend(s.poll()), bool(evs))[1]))
        self.assertEqual(evs[0].kind, "error")


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "t"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        S = self.server.state
        S["requests"].append((self.path, body, self.headers.get("X-Request-Id")))
        if self.path == "/cancel":
            S["cancels"].append(body)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        mode = S["mode"]
        if mode == "error":
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        wav = mode.startswith("wav")
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav" if wav else "audio/L16")
        self.end_headers()
        if wav:
            rate = 24000 if mode == "wav24" else 16000
            self.wfile.write(b"RIFF\xff\xff\xff\xffWAVE" + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
                             + b"LIST" + struct.pack("<I", 4) + b"abcd" + b"data" + struct.pack("<I", 0xFFFFFFFF))
        try:
            for _ in range(S["chunks"]):
                self.wfile.write(b"\x05\x00" * 1600)
                self.wfile.flush()
                if S["slow"]:
                    time.sleep(0.05)
        except OSError:
            S["client_gone"] = True


class TestTts(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.state = {"mode": "raw", "chunks": 4, "slow": False, "requests": [], "cancels": []}
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def drain(self, stream, timeout=3):
        out = bytearray()
        wait_for(lambda: (out.extend(stream.read(100000)), stream.done or stream.failed)[1], timeout)
        return bytes(out)

    def test_generic_service_raw_audio_and_the_request_shape(self):
        e = tts.HttpTts(self.base + "/speak", voice="v1")
        s = e.open()
        s.push("Hello there.")
        s.push("Second one.")
        s.finish()
        pcm = self.drain(s)
        self.assertEqual(len(pcm), 2 * 4 * 3200)
        self.assertEqual(s.sentence_bytes, [4 * 3200, 8 * 3200])
        path, body, rid = self.srv.state["requests"][0]
        self.assertEqual(path, "/speak")
        self.assertEqual((body["text"], body["voice"], body["sample_rate"]), ("Hello there.", "v1", 16000))
        self.assertEqual(body["request_id"], rid)

    def test_voice_is_omitted_when_unset(self):
        s = tts.HttpTts(self.base + "/speak").open()
        s.push("Hi.")
        s.finish()
        self.drain(s)
        self.assertNotIn("voice", self.srv.state["requests"][0][1])

    def test_generic_service_wav_with_extra_chunk_and_unknown_length(self):
        self.srv.state["mode"] = "wav"
        s = tts.HttpTts(self.base + "/speak").open()
        s.push("Hi.")
        s.finish()
        self.assertEqual(len(self.drain(s)), 4 * 3200)

    def test_wrong_sample_rate_fails_instead_of_playing_chipmunk_speech(self):
        self.srv.state["mode"] = "wav24"
        s = tts.HttpTts(self.base + "/speak").open()
        s.push("Hi.")
        s.finish()
        self.drain(s)
        self.assertTrue(s.failed)

    def test_service_error_is_a_failure(self):
        self.srv.state["mode"] = "error"
        s = tts.HttpTts(self.base + "/speak").open()
        s.push("Hi.")
        s.finish()
        self.drain(s)
        self.assertTrue(s.failed)
        self.assertFalse(s.done)

    def test_cancel_stops_at_once_and_tells_the_service(self):
        self.srv.state.update(chunks=400, slow=True)
        e = tts.HttpTts(self.base + "/speak", cancel_url=self.base + "/cancel")
        s = e.open()
        s.push("A long sentence.")
        self.assertTrue(wait_for(lambda: s.read(10) != b""))
        t0 = time.monotonic()
        s.cancel()
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(s.read(10000), b"")
        self.assertTrue(wait_for(lambda: self.srv.state["cancels"]))
        self.assertEqual(self.srv.state["cancels"][0]["request_id"], self.srv.state["requests"][0][2])
        self.assertTrue(wait_for(lambda: self.srv.state.get("client_gone")))

    def test_only_loopback_addresses_are_accepted(self):
        for url in ("http://example.com/speak", "http://192.168.1.5:8085/speak", "https://127.0.0.1/speak"):
            with self.assertRaises(ValueError, msg=url):
                tts.HttpTts(url)
        tts.HttpTts("http://localhost:8085/speak")
        tts.HttpTts("http://[::1]:8085/speak")

    def test_ollama_must_be_on_this_machine(self):
        from sparephone.voice import brain
        for url in ("http://example.com:11434", "http://192.168.1.5:11434", "https://127.0.0.1:11434"):
            with self.assertRaises(ValueError, msg=url):
                brain.OllamaBrain("m", url)
        brain.OllamaBrain("m", "http://127.0.0.1:11434")

    def test_ollama_refusal_names_the_setting_and_not_the_address(self):
        from sparephone.voice import brain
        with self.assertRaises(ValueError) as cm:
            brain.OllamaBrain("m", "http://192.168.1.5:11434")
        self.assertIn("ollama_remote_ok", str(cm.exception))
        self.assertIn("leave this machine", str(cm.exception))
        self.assertNotIn("192.168", str(cm.exception))
        self.assertNotIn("tts_remote_ok", str(cm.exception))

    def test_ollama_on_another_machine_only_with_the_owners_setting(self):
        from sparephone.voice import brain
        for url in ("http://192.168.1.5:11434", "http://100.64.0.7:11434", "http://10.0.0.2:11434",
                    "https://models.example.com", "http://127.0.0.1:11434"):
            b = brain.OllamaBrain("m", url, remote_ok=True)
            self.assertEqual(b.url, url)
        for url in ("http://example.com:11434",            # a name over plain http could resolve anywhere
                    "http://8.8.8.8:11434",                # a public address over plain http
                    "http://user:pw@192.168.1.5:11434", "http://192.168.1.5:11434/?x=1",
                    "ftp://192.168.1.5", "https://127.0.0.1:11434", ""):
            with self.assertRaises(ValueError, msg=url):
                brain.OllamaBrain("m", url, remote_ok=True)

    def test_ollama_remote_setting_is_off_by_default_and_a_strict_bool(self):
        from sparephone.voice import config as cfgmod
        self.assertFalse(cfgmod.VoiceConfig().ollama_remote_ok)
        self.assertTrue(cfgmod.from_dict({"opening": "x", "ollama_remote_ok": True}).ollama_remote_ok)
        with self.assertRaises(cfgmod.ConfigError):
            cfgmod.from_dict({"opening": "x", "ollama_remote_ok": "yes"})

    def test_ollama_prime_and_start_use_the_one_checked_address(self):
        from sparephone.voice import brain
        b = brain.OllamaBrain("m", "http://100.64.0.7:11434/", remote_ok=True)
        seen = []
        done = threading.Event()

        def fake(req, timeout=None):
            seen.append(req.full_url)
            done.set()
            raise OSError("no server in this test")
        from unittest import mock
        with mock.patch.object(brain.urllib.request, "urlopen", fake):
            b.prime("sys", [])
            self.assertTrue(done.wait(2))
            s = b.start("sys", [{"role": "user", "content": "hi"}])
            deadline = time.monotonic() + 2
            while len(seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            s.cancel()
        self.assertEqual(seen, ["http://100.64.0.7:11434/api/chat"] * 2)

    def test_stream_failure_keeps_what_was_already_read(self):
        calls = []

        def synth(text, cancelled):
            calls.append(text)
            if len(calls) == 2:
                raise RuntimeError("engine died")
            yield b"\x01\x00" * 100

        s = tts.SentenceTtsStream(synth)
        s.push("one")
        s.push("two")
        s.finish()
        self.assertTrue(wait_for(lambda: s.failed))
        self.assertEqual(len(s.read(10000)), 200)
        self.assertEqual(s.sentence_bytes, [200])

    def test_odd_chunk_boundaries_keep_samples_whole(self):
        def synth(text, cancelled):
            yield b"\x01\x00\x02"
            yield b"\x00\x03\x00"

        s = tts.SentenceTtsStream(synth)
        s.push("x")
        s.finish()
        pcm = self.drain(s)
        self.assertEqual(pcm, b"\x01\x00\x02\x00\x03\x00")


class TestTrackerSqueeze(unittest.TestCase):
    def test_a_long_quiet_run_after_the_mark_is_cut_to_its_last_frames(self):
        t = Tracker()
        q = bytes(640)
        for _ in range(10):
            t.feed(b"\x01" * 640, True)
        mark = len(t.frames)
        for _ in range(100):
            t.feed(q, False)
        for _ in range(10):
            t.feed(b"\x02" * 640, True)
        loud = sum(1 for f in t.frames if any(f))
        t.squeeze_silence(mark, 25)
        self.assertEqual(sum(1 for f in t.frames if any(f)), loud, "no speech is dropped")
        self.assertEqual(len(t.frames), len(t.flags))
        runs, cur = [], 0
        for f in t.frames[mark:]:
            if any(f):
                runs.append(cur)
                cur = 0
            else:
                cur += 1
        self.assertTrue(20 <= max(runs) <= 25, max(runs))

    def test_frames_before_the_mark_are_never_touched(self):
        t = Tracker()
        q = bytes(640)
        for _ in range(10):
            t.feed(b"\x01" * 640, True)
        for _ in range(60):
            t.feed(q, False)
        for _ in range(10):
            t.feed(b"\x02" * 640, True)
        n = len(t.frames)
        t.squeeze_silence(len(t.frames), 25)
        self.assertEqual(len(t.frames), n)


class TestOllamaPrime(unittest.TestCase):
    def brain_with(self, post):
        b = brain.OllamaBrain("m", "http://127.0.0.1:11434")
        b._post = post
        return b

    def test_prime_sends_the_system_prompt_with_a_one_token_request_off_thread(self):
        seen = []

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        def post(payload):
            seen.append((payload, threading.current_thread() is threading.main_thread()))
            return Resp()
        b = self.brain_with(post)
        b.prime("SYSTEM TEXT", [{"role": "user", "content": "hi"}])
        self.assertTrue(wait_for(lambda: seen))
        payload, on_main = seen[0]
        self.assertFalse(on_main)
        self.assertEqual(payload["messages"][0], {"role": "system", "content": "SYSTEM TEXT"})
        self.assertEqual(payload["options"]["num_predict"], 1)
        self.assertFalse(payload["stream"])

    def test_prime_swallows_every_failure(self):
        done = threading.Event()

        def post(payload):
            done.set()
            raise OSError("down")
        b = self.brain_with(post)
        b.prime("S", [])                     # must not raise here nor in its thread
        self.assertTrue(done.wait(2))


class TestTurnWav(unittest.TestCase):
    def setUp(self):
        from sparephone.voice import debuglog
        self.debuglog = debuglog
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.log = debuglog.DebugLog(path=Path(self.dir) / "log" / "voice-debug.log")
        self.addCleanup(self.log.close)

    def test_off_when_the_variable_is_unset_or_not_a_folder(self):
        out = Path(self.dir) / "wavs"
        out.mkdir()
        self.log.turn_wav([b"\x01\x00" * 320], env={})
        self.log.turn_wav([b"\x01\x00" * 320], env={"SPAREPHONE_DEBUG_TURN_AUDIO": str(out / "missing")})
        self.assertEqual(list(out.iterdir()), [])
        self.assertFalse((out / "missing").exists(), "it never creates the folder")

    def test_writes_numbered_private_wavs_and_never_overwrites(self):
        import wave
        out = Path(self.dir) / "wavs"
        out.mkdir()
        env = {"SPAREPHONE_DEBUG_TURN_AUDIO": str(out)}
        (out / "turn-01.wav").write_bytes(b"keep me")
        frames = [b"\x01\x00" * 320, b"\x02\x00" * 320]
        self.log.turn_wav(frames, env=env)
        self.log.turn_wav(frames, env=env)
        self.assertEqual((out / "turn-01.wav").read_bytes(), b"keep me")
        files = sorted(p.name for p in out.iterdir())
        self.assertEqual(files, ["turn-01.wav", "turn-02.wav", "turn-03.wav"])
        p = out / "turn-02.wav"
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        with wave.open(str(p)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()), (1, 2, 16000, 640))
            self.assertEqual(w.readframes(640), b"".join(frames))


class TestOwnEchoRule(unittest.TestCase):
    """text.own_echo: the transcript of a barge-in against the words of the reply that can have played."""
    REAL = normalize("You'd like me to pass on a message to Pat about the meeting").split()     # played, plus the margin
    ASK = normalize("Do you want me to tell Pat about the Thursday meeting?").split()

    def test_the_real_call_three_words_of_the_reply_and_the_ears_garble_of_the_rest(self):
        toks = normalize("on a message epic of fun.").split()
        self.assertEqual(shared_run(toks, self.REAL), (0, 3))          # "on a message": 3 of 6 words, no majority
        self.assertTrue(own_echo("on a message epic of fun.", self.REAL))

    def test_a_run_of_the_reply_is_echo_wherever_it_stands_in_the_transcript(self):
        for text in ("pass on a message", "Like me to pass on a.", "uh pass on a message to bat", "you'd like me to pass on a message to Pat"):
            self.assertTrue(own_echo(text, self.REAL), text)

    def test_fewer_than_three_words_in_a_row_is_never_echo(self):
        self.assertEqual(ECHO_MIN_WORDS, 3)
        for text in ("", "a message", "on a", "message a on", "pass the message on", "on it a big message", "Pat, message me"):
            self.assertFalse(own_echo(text, self.REAL), text)

    def test_a_short_answer_that_quotes_the_agent_is_an_answer(self):
        for text in ("Yes, tell Pat.", "Yes, that's right.", "Yes.", "Tell Pat.", "No.", "The Thursday meeting, yes.",
                     "Yes, tell Pat about the Thursday meeting.",        # a six word run of the reply: only the yes saves it
                     "Yeah, do you want me to tell Pat, sure.", "No, tell Pat about the Friday one.",
                     "Tell Pat about the lunch, not the meeting.", "Wait, tell Pat about the budget.",
                     "Don't tell Pat about the Thursday meeting."):
            self.assertFalse(own_echo(text, self.ASK), text)

    def test_a_yes_or_no_word_inside_the_run_is_part_of_the_echo(self):
        spoken = normalize("No problem, I will not forget to tell Pat.").split()
        self.assertTrue(own_echo("no problem I will not forget", spoken))
        self.assertFalse(own_echo("no, no problem I will", spoken))       # one more, outside the run

    def test_a_sentence_of_the_callers_own_that_holds_a_run_is_not_echo(self):
        self.assertEqual(ECHO_OTHER_WORDS, 4)
        self.assertTrue(own_echo("tell Pat about the budget review on Friday", self.ASK))                 # 4 outside
        self.assertFalse(own_echo("tell Pat about the budget review on Friday please", self.ASK))         # 5 outside
        self.assertFalse(own_echo("I said you should tell Pat about the budget review on Friday at three", self.ASK))

    def test_the_limit_a_caller_repeating_three_reply_words_with_no_yes_or_no_reads_as_echo(self):
        """Known false positive, bounded by the session's per-call cap (OWN_ECHO_MAX), not by this rule."""
        self.assertTrue(own_echo("Tell Pat about Friday.", self.ASK))
        self.assertTrue(own_echo("Okay, tell Pat about it.", self.ASK))

    def test_different_words_are_not_echo(self):
        for text in ("No wait, it is Friday.", "It is on Friday at five.", "Who is this?"):
            self.assertFalse(own_echo(text, self.ASK), text)

    def test_shared_run_whole_match_is_the_pagers_old_test(self):
        """The pager's rule was `any(prompt[i:i + n] == toks for i in range(len(prompt) - n + 1))`; it now asks
        shared_run for a run as long as the transcript. Same answer on every input tried."""
        import random
        rnd = random.Random(7)
        for _ in range(4000):
            prompt = [rnd.choice("abcd") for _ in range(rnd.randint(0, 9))]
            toks = [rnd.choice("abcd") for _ in range(rnd.randint(1, 5))]
            n = len(toks)
            old = any(prompt[i:i + n] == toks for i in range(len(prompt) - n + 1))
            start, run = shared_run(toks, prompt)
            self.assertEqual(run == n, old, (toks, prompt))
            self.assertEqual(" ".join(toks[start:start + run]) in " ".join(prompt) if run else True, True)
        self.assertEqual(shared_run([], ["a"]), (0, 0))
        self.assertEqual(shared_run(["x", "a", "b", "y", "a", "b", "c"], ["a", "b", "c"]), (4, 3))


if __name__ == "__main__":
    unittest.main()
