"""Voicemail (docs/SERVICE.md, "Voicemail"): the config rule, the flow after the greeting, every stop condition, the
files and their order, privacy, and the commands. Fake backend, fake far side, fake speech engine; temp dirs only.
No phone, no audio device, no socket of a running service."""
import array
import io
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_core as core  # noqa: E402  (the module, not its classes: none of its tests run again here)
from fakes import OWNER, STRANGER, speechlike  # noqa: E402
from sparephone import policy, voicemail as V  # noqa: E402
from voice_fakes import RECORDED_LINE_OPENER, with_opener  # noqa: E402
from sparephone import status as S  # noqa: E402

NOTICE = '"This call is recorded. Please leave a message after the tone."'
CONTACT_NUMBER = "+12065550142"


def tone_frame(amp=6000, hz=300):
    a = array.array("h", (int(amp * math.sin(2 * math.pi * hz * i / V.RATE)) for i in range(V.FRAME_BYTES // 2)))
    return a.tobytes()


SPEECH, QUIET = tone_frame(), bytes(V.FRAME_BYTES)
FILES = ["greeting.wav", "message.wav", "meta.json"]


def push(tap, frame, n):
    """n frames into the tap without overrunning it (a real pump drops; a test must not)."""
    for _ in range(n):
        while tap._q.full() and not tap.ended:
            time.sleep(0.001)
        if tap.ended:
            return
        tap.push(frame)


def until(fn, timeout=10.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class TestConfig(unittest.TestCase):
    def load(self, **over):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            core.write_cfg(p, **over)
            return policy.load_config(p)

    def test_defaults_keep_todays_behavior(self):
        c = self.load()
        self.assertTrue(c.loaded)
        self.assertEqual((c.voicemail, c.voicemail_max_s, c.voicemail_silence_s), (False, 120.0, 4.0))

    def test_on_needs_a_greeting_that_announces_the_recording(self):
        for greeting in (None, '"Please leave a message."', '"This call is recorded."',
                         '"You have reached an automated assistant. Please send a text message instead."'):
            with self.subTest(greeting=greeting):
                over = {"voicemail": "true"} if greeting is None else {"voicemail": "true", "greeting": greeting}
                c = self.load(**over)
                self.assertFalse(c.loaded)
                self.assertTrue(c.problem.startswith("invalid config (voicemail_greeting): "), c.problem)
                self.assertIn("recorded", c.problem)
                self.assertFalse(c.auto_answer)         # an invalid config answers nothing
        for greeting in (NOTICE, '"Recording now: leave your MESSAGE after the tone."'):
            c = self.load(voicemail="true", greeting=greeting)
            self.assertTrue(c.loaded, c.problem)
            self.assertTrue(c.voicemail)
        self.assertTrue(self.load(greeting='"Hello."').loaded)   # voicemail off: any greeting, as before

    def test_limits_are_bounded_numbers(self):
        ok = self.load(voicemail_max_s="300", voicemail_silence_s="2.5")
        self.assertEqual((ok.voicemail_max_s, ok.voicemail_silence_s), (300.0, 2.5))
        for key, val in (("voicemail_max_s", "9"), ("voicemail_max_s", "301"), ("voicemail_max_s", '"60"'),
                         ("voicemail_max_s", "true"), ("voicemail_silence_s", "1.9"), ("voicemail_silence_s", "15.5"),
                         ("voicemail", '"true"')):
            with self.subTest(key=key, val=val):
                c = self.load(**{key: val})
                self.assertFalse(c.loaded)
                self.assertEqual(c.problem, f"invalid config ({key})")


class VoicemailCase(core.ServiceCase):
    def setUp(self):
        super().setUp()
        self.svc.ring_delay = 0.05
        self.feeder = None
        self.feeds = []
        self.be.on_far_tap = self._start_feeder
        self.root = Path(self.tmp.name) / "state" / "voicemail"

    def _start_feeder(self, tap):
        if self.feeder:
            self.feeds.append(threading.Thread(target=self.feeder, args=(tap,), daemon=True))
            self.feeds[-1].start()

    def configure(self, **over):
        cfg = dict(inbound_answer='"allowlist"', auto_answer="true", voicemail="true", greeting=NOTICE,
                   voicemail_silence_s="2", voicemail_max_s="120")
        cfg.update(over)
        core.write_cfg(self.cfg, **cfg)

    def call(self, number=OWNER):
        self.since = self.svc.events.latest_seq()
        self.path = self.be.ring(number)
        return self.path

    def wait_ended(self, timeout=20):
        ev = self.svc.events.wait(["call.ended"], since=self.since, timeout=timeout)
        self.assertIsNotNone(ev, "the call was not hung up")
        return ev

    def meta(self, timeout=10):
        def one():
            got = V.messages(self.root)
            return got[0] if got else None
        return until(one, timeout, "meta.json")

    def kinds(self):
        return [a[0] for a in self.be.log]


class TestFlow(VoicemailCase):
    def test_off_is_exactly_greeting_then_hang_up(self):
        core.write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="true")
        self.call()
        ev = self.svc.events.wait(["call.greeted"], since=self.since, timeout=5)
        self.assertTrue(ev and ev["spoke"])
        self.wait_ended()
        k = self.kinds()
        self.assertLess(k.index("answer"), k.index("greeting"))
        self.assertLess(k.index("greeting"), k.index("hangup"))
        self.assertNotIn("play_pcm", k)
        self.assertNotIn("far_tap", k)
        self.assertFalse(self.root.exists())

    def test_the_speech_floor_is_asked_for_only_with_voicemail_on(self):
        """The backend's floor on the speech server's render: voicemail only (off, a greeting voice as before)."""
        for on in (False, True):
            with self.subTest(voicemail=on):
                self.configure(voicemail="true" if on else "false")
                self.feeder = lambda tap: (push(tap, SPEECH, 50), push(tap, QUIET, 400))
                self.call()
                self.wait_ended()
                self.assertIs(self.be.greeting_floor, on)
                until(lambda: self.svc.voicemail_live is None and self.svc.owned is None, what="the call to clear")

    def test_greeting_tone_then_record_until_silence(self):
        self.configure()

        def feed(tap):
            push(tap, SPEECH, 50)                 # 1 s of speech
            push(tap, QUIET, 400)                 # then quiet; 2 s of it ends the message
        self.feeder = feed
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.wait_ended()
            m = self.meta()
        k = self.kinds()
        self.assertEqual(k.count("play_pcm"), 1)
        for a, b in (("answer", "greeting"), ("greeting", "play_pcm"), ("play_pcm", "far_tap"), ("far_tap", "hangup")):
            self.assertLess(k.index(a), k.index(b), (a, b))
        self.assertIn(("play_pcm", len(V.beep_pcm())), self.be.log)      # 0.4 s, the only audio sent into the call
        self.assertEqual(len(V.beep_pcm()), int(V.RATE * 0.4) * 2)
        self.assertEqual((m["ended_by"], m["caller"], m["call_id"], m["speech"]), ("silence", "owner", "in-1", True))
        self.assertAlmostEqual(m["duration_s"], 3.0, delta=0.1)
        self.assertRegex(m["started"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(V.ID_RE.match(m["id"]) and m["id"].endswith("-in-1"), m["id"])
        d = self.root / m["id"]
        self.assertEqual(sorted(os.listdir(d)), FILES)
        for p, mode in ((self.root, 0o700), (d, 0o700), (d / "message.wav", 0o600), (d / "meta.json", 0o600),
                        (d / "greeting.wav", 0o600)):
            self.assertEqual(os.stat(p).st_mode & 0o777, mode, p)
        with wave.open(str(d / "message.wav")) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 16000))
            self.assertEqual(w.getnframes(), 150 * 320)
        self.assertTrue(any("voicemail " in line and "ended by silence" in line for line in logs.output))

    def test_no_speech_at_all_ends_after_eight_seconds(self):
        self.configure()
        self.feeder = lambda tap: push(tap, QUIET, 1000)
        self.call()
        self.wait_ended()
        m = self.meta()
        self.assertEqual((m["ended_by"], m["speech"]), ("silence", False))
        self.assertAlmostEqual(m["duration_s"], V.NO_SPEECH_S, delta=0.1)

    def test_the_length_limit(self):
        self.configure(voicemail_max_s="10")
        self.feeder = lambda tap: push(tap, SPEECH, 1000)
        self.call()
        self.wait_ended()
        m = self.meta()
        self.assertEqual(m["ended_by"], "max")
        self.assertAlmostEqual(m["duration_s"], 10.0, delta=0.05)

    def test_the_caller_hangs_up(self):
        self.configure()

        def feed(tap):
            while not tap.ended:                  # real time: speech, never silence, until the call is gone
                tap.push(SPEECH)
                time.sleep(0.02)
        self.feeder = feed
        self.call()
        until(lambda: "far_tap" in self.kinds(), what="the recording to start")
        time.sleep(0.6)
        self.be.drop(self.path)                   # the caller hangs up
        self.wait_ended()
        m = self.meta()
        self.assertEqual(m["ended_by"], "hangup")
        self.assertLess(m["duration_s"], 3.0)
        self.assertTrue(all(t.ended for t in self.be.taps))
        self.assertEqual(sorted(os.listdir(self.root / m["id"])), FILES)

    def test_meta_is_written_last_and_nothing_is_complete_while_recording(self):
        self.configure()
        seen = {}
        order = []
        real_replace = os.replace

        def replace(src, dst):
            order.append(Path(dst).name)
            return real_replace(src, dst)

        def feed(tap):
            push(tap, SPEECH, 60)
            time.sleep(0.3)
            d = until(lambda: next(iter(self.root.iterdir()), None), what="the message folder")
            seen["during"] = sorted(os.listdir(d))
            push(tap, QUIET, 400)
        self.feeder = feed
        with mock.patch.object(V.os, "replace", side_effect=replace):
            self.call()
            self.wait_ended()
            self.meta()
        self.assertEqual(seen["during"], ["message.wav.part"])
        self.assertEqual([n for n in order if n != "call-state.json"], ["message.wav", "greeting.wav", "meta.json"])

    def test_no_number_in_any_file_status_or_log(self):
        body = self.cfg
        self.configure(inbound_answer='"any"')
        body.write_text(body.read_text() + f'\n[contacts]\nplumber = "{CONTACT_NUMBER}"\n')
        os.chmod(body, 0o600)
        self.feeder = lambda tap: (push(tap, SPEECH, 20), push(tap, QUIET, 200))
        callers = []
        with self.assertLogs("sparephone", logging.DEBUG) as logs:
            for number in (CONTACT_NUMBER, STRANGER, ""):
                with self.subTest(number=number):
                    before = {m["id"] for m in V.messages(self.root)}
                    self.call(number)
                    if not number:
                        time.sleep(self.svc.caller_id_wait + 0.2)
                    self.wait_ended()
                    m = until(lambda: [x for x in V.messages(self.root) if x["id"] not in before], what="meta")[0]
                    callers.append(m["caller"])
            status = self.svc.op_status()
        self.assertEqual(callers, ["plumber", "number", "number"])
        texts = [p.read_text() for p in self.root.rglob("*.json")] + [json.dumps(status["voicemail"])]
        texts += logs.output
        wavs = b"".join(p.read_bytes() for p in self.root.rglob("*.wav"))
        for number in (CONTACT_NUMBER, STRANGER, OWNER):
            digits = number.lstrip("+")
            for t in texts:
                self.assertNotIn(digits[-7:], t)
            self.assertNotIn(digits.encode(), wavs)

    def test_status_reports_the_newest_message_without_numbers(self):
        self.configure()
        self.assertEqual(self.svc.op_status()["voicemail"], {"enabled": True, "last_id": None, "last_at": None})
        self.feeder = lambda tap: (push(tap, SPEECH, 20), push(tap, QUIET, 200))
        self.call()
        self.wait_ended()
        m = self.meta()
        self.assertEqual(self.svc.op_status()["voicemail"], {"enabled": True, "last_id": m["id"], "last_at": m["started"]})
        core.write_cfg(self.cfg, inbound_answer='"allowlist"', auto_answer="true")
        self.assertEqual(self.svc.op_status()["voicemail"]["enabled"], False)

    def test_no_greeting_heard_means_nothing_is_recorded(self):
        self.configure()
        self.be.play_greeting = mock.Mock(side_effect=RuntimeError("no voice"))
        self.call()
        self.wait_ended()
        self.assertNotIn("play_pcm", self.kinds())
        self.assertNotIn("far_tap", self.kinds())
        self.assertFalse(self.root.exists())

    def test_an_error_while_recording_still_hangs_up_and_closes_the_file(self):
        self.configure()
        self.feeder = lambda tap: push(tap, SPEECH, 100)
        real = V.Recording.feed
        calls = []

        def feed(rec, chunk):
            calls.append(1)
            if len(calls) == 30:
                raise OSError("disk full")
            return real(rec, chunk)
        with mock.patch.object(V.Recording, "feed", feed):
            self.call()
            self.wait_ended()
        m = self.meta()
        self.assertEqual(m["ended_by"], "error")
        self.assertIn("hangup", self.kinds())
        self.assertIsNone(self.svc.voicemail_live)


class TestTheNotice(VoicemailCase):
    """Recording only after a notice the caller heard whole, and the notice kept with the message."""

    def speak_then_quiet(self, tap):
        push(tap, SPEECH, 50)
        push(tap, QUIET, 400)

    def assert_not_recorded(self):
        self.wait_ended()
        time.sleep(0.2)
        k = self.kinds()
        self.assertIn("greeting", k)
        self.assertNotIn("far_tap", k)
        self.assertIn("hangup", k)
        self.assertFalse(self.root.exists())
        self.assertIsNone(self.svc.voicemail_live)

    def test_a_cut_off_greeting_means_no_recording(self):
        """0.3 s of a 61-character notice: under the floor (0.028 s voiced a character, 1.71 s): nothing is recorded."""
        self.configure()
        self.feeder = self.speak_then_quiet
        self.be.greeting_pcm = speechlike(0.3, voiced=1.0)
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.assert_not_recorded()
        self.assertNotIn("play_pcm", self.kinds())
        self.assertTrue(any("not recorded" in line and "0.3 s voiced" in line for line in logs.output), logs.output)

    def test_a_short_render_padded_with_silence_means_no_recording(self):
        """0.3 s of tone then 5.7 s of quiet: 6 s in all, over the old whole-length floor, but 0.3 s voiced."""
        self.configure()
        self.feeder = self.speak_then_quiet
        self.be.greeting_pcm = speechlike(0.3, voiced=1.0) + bytes(2 * int(V.RATE * 5.7))
        self.call()
        self.assert_not_recorded()

    def test_a_render_truncated_to_41_s_of_100_characters_means_no_recording(self):
        """4.1 s at flite's pace and voiced share (2.46 s voiced) for a 100-character notice (floor 2.8 s voiced)."""
        text = "This call is recorded. Please leave your name, your reason for calling and a message after the tone."
        self.assertEqual(len(text), 100)
        self.configure(greeting=f'"{text}"')
        self.feeder = self.speak_then_quiet
        self.be.greeting_pcm = speechlike(4.1)
        self.call()
        self.assert_not_recorded()
        self.assertNotIn("play_pcm", self.kinds())

    def test_a_greeting_of_unknown_length_means_no_recording(self):
        self.configure()
        self.feeder = self.speak_then_quiet
        self.be.play_greeting = lambda handle, text: self.be.log.append(("greeting", len(text)))   # says nothing back
        self.call()
        self.assert_not_recorded()

    def test_a_greeting_just_over_the_floor_is_recorded(self):
        self.configure()
        self.feeder = self.speak_then_quiet
        self.assertAlmostEqual(V.greeting_floor_s(NOTICE.strip('"')), 1.708)
        # the greeting played is the opener, then the owner's text (opener.py): its floor is the whole text's
        floor = V.greeting_floor_s(with_opener(NOTICE.strip('"')))
        self.assertAlmostEqual(floor, 1.708 + 0.028 * (len(RECORDED_LINE_OPENER) + 1))
        self.be.greeting_pcm = speechlike(floor + 0.02, voiced=1.0)  # one voiced frame over the floor
        self.call()
        self.wait_ended()
        self.assertEqual(self.meta()["ended_by"], "silence")

    def test_an_indented_multi_line_greeting_counts_its_words_not_its_indentation(self):
        """A TOML multi-line greeting with indented lines: each whitespace run counts as one character, so a render
        just over the floor of the words (61 characters, 1.708 s voiced) is recorded."""
        indent = "\n" + " " * 24
        text = "This call is recorded." + indent + "Please leave a message" + indent + "after the tone."
        self.assertEqual(V.spoken_len(text), 61)
        self.assertAlmostEqual(V.greeting_floor_s(text), V.greeting_floor_s(NOTICE.strip('"')))
        self.assertTrue(V.greeting_whole(text, speechlike(1.72, voiced=1.0)))
        self.configure(greeting='"""\n' + text + '"""')
        self.feeder = self.speak_then_quiet
        self.be.greeting_pcm = speechlike(V.greeting_floor_s(with_opener(text)) + 0.02, voiced=1.0)   # the opener first
        self.call()
        self.wait_ended()
        self.assertEqual(self.meta()["ended_by"], "silence")

    def test_a_real_paced_render_is_recorded(self):
        """The fake's default: 0.061 s a character with 60 percent voiced, as flite measured."""
        self.configure()
        self.feeder = self.speak_then_quiet
        self.call()
        self.wait_ended()
        self.assertEqual(self.meta()["ended_by"], "silence")

    def test_a_relink_during_the_greeting_means_no_recording(self):
        self.configure()
        self.feeder = self.speak_then_quiet
        real = self.be.play_greeting

        def greet(handle, text):
            out = real(handle, text)
            handle.relinks = getattr(handle, "relinks", 0) + 1     # the phone edges were made again mid-greeting
            return out
        self.be.play_greeting = greet
        self.call()
        self.assert_not_recorded()
        self.assertIn("play_pcm", self.kinds())

    def test_a_relink_during_the_tone_means_no_recording(self):
        self.configure()
        self.feeder = self.speak_then_quiet
        real = self.be.play_pcm

        def tone(handle, pcm):
            real(handle, pcm)
            handle.relinks = getattr(handle, "relinks", 0) + 1
        self.be.play_pcm = tone
        self.call()
        self.assert_not_recorded()

    def test_unlinked_after_the_tone_and_linked_again_later_means_no_recording(self):
        """The phone's call streams go away just after the tone and come back 1.5 s later (inside RELINK_GRACE, so the
        call is not failed): the notice may still be queued, so the tap never opens."""
        self.configure()
        self.feeder = self.speak_then_quiet
        real = self.be.play_pcm
        before = self.be.graph_state

        def tone(handle, pcm):
            real(handle, pcm)
            self.be.graph_state = "unlinked"
            t = threading.Timer(1.5, lambda: setattr(self.be, "graph_state", before))
            self.addCleanup(t.cancel)
            t.start()
        self.be.play_pcm = tone
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.assert_not_recorded()
        self.assertTrue(any("not linked after the tone" in line for line in logs.output), logs.output)

    def gap(self, seconds=0.15):
        """The phone's call streams go away for `seconds` (well inside RELINK_GRACE) and come back: no relink is
        counted, and the link check is clear again long before the tap would open."""
        before = self.be.graph_state
        self.be.graph_state = "unlinked"
        t = threading.Timer(seconds, lambda: setattr(self.be, "graph_state", before))
        self.addCleanup(t.cancel)
        t.start()

    def test_a_link_gap_during_the_tone_that_clears_means_no_recording(self):
        self.configure()
        self.feeder = self.speak_then_quiet
        real = self.be.play_pcm

        def tone(handle, pcm):
            real(handle, pcm)
            self.gap()
        self.be.play_pcm = tone
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.assert_not_recorded()
        self.assertTrue(any("not recorded" in line and "a link gap" in line for line in logs.output), logs.output)

    def test_a_link_gap_during_the_greeting_that_clears_means_no_recording(self):
        self.configure()
        self.feeder = self.speak_then_quiet
        real = self.be.play_greeting

        def greet(handle, text):
            out = real(handle, text)
            self.gap()
            time.sleep(0.3)                                       # the gap is over before the greeting returns
            return out
        self.be.play_greeting = greet
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.assert_not_recorded()
        self.assertTrue(any("not recorded" in line and "a link gap" in line for line in logs.output), logs.output)

    def test_a_link_gap_under_way_as_the_greeting_begins_that_clears_means_no_recording(self):
        """The gap began (and was counted) before the greeting's snapshot and clears during the greeting."""
        self.configure()
        self.feeder = self.speak_then_quiet
        real = self.svc.op_answer

        def answer(call_id):
            res = real(call_id)
            if res["status"] == S.OK:
                until(lambda: self.svc.audio_attached, what="the audio to attach")
                before = self.be.graph_state
                self.be.graph_state = "unlinked"
                until(lambda: self.svc.not_linked_since is not None, what="the gap to be seen")
                restore = threading.Timer(0.15, lambda: setattr(self.be, "graph_state", before))
                self.addCleanup(restore.cancel)
                restore.start()
            return res
        self.svc.op_answer = answer
        real_greet = self.be.play_greeting

        def greet(handle, text):
            out = real_greet(handle, text)
            time.sleep(0.4)                                       # the gap is over before the greeting returns
            return out
        self.be.play_greeting = greet
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.assert_not_recorded()
        self.assertTrue(any("not recorded" in line and "a link gap" in line for line in logs.output), logs.output)

    def paced(self, speech_s):
        """Speech at real time for `speech_s`, then quiet at real time: a message that lasts past the watch."""
        def feed(tap):
            for i in range(int((speech_s + 3) / V.FRAME_S)):
                if tap.ended:
                    return
                tap.push(SPEECH if i * V.FRAME_S < speech_s else QUIET)
                time.sleep(V.FRAME_S)
        return feed

    def relink_after(self, delay, how):
        def on_tap(tap):
            self._start_feeder(tap)
            handle = self.svc.audio

            def go():
                if how == "relinks":
                    handle.relinks = getattr(handle, "relinks", 0) + 1     # the phone edges were made again
                else:
                    before = self.be.graph_state                         # a gap: the call streams are gone briefly
                    self.be.graph_state = "unlinked"
                    time.sleep(0.4)
                    self.be.graph_state = before
            t = threading.Timer(delay, go)
            self.addCleanup(t.cancel)
            t.start()
        self.be.on_far_tap = on_tap

    def assert_discarded(self, logs, cause):
        self.wait_ended()
        time.sleep(0.2)
        k = self.kinds()
        self.assertIn("far_tap", k)
        self.assertIn("hangup", k)
        self.assertEqual(os.listdir(self.root), [])                      # no folder, no part file, no meta.json
        self.assertEqual(V.messages(self.root), [])
        self.assertTrue(all(t.ended for t in self.be.taps))
        self.assertIsNone(self.svc.voicemail_live)
        self.assertTrue(any("discarded" in line and cause in line for line in logs.output), logs.output)

    def test_a_relink_as_recording_begins_discards_the_message(self):
        from sparephone import service
        self.assertEqual(service.VOICEMAIL_RELINK_WATCH_S, 3.0)
        self.configure()
        self.feeder = self.paced(2.0)
        self.relink_after(1.0, "relinks")
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.assert_discarded(logs, "a relink")

    def test_a_link_gap_as_recording_begins_discards_the_message(self):
        self.configure()
        self.feeder = self.paced(2.0)
        self.relink_after(1.0, "gap")
        with self.assertLogs("sparephone", logging.INFO) as logs:
            self.call()
            self.assert_discarded(logs, "a link gap")

    def test_a_relink_after_the_watch_keeps_the_message(self):
        self.configure()
        self.feeder = self.paced(4.5)
        self.relink_after(3.6, "relinks")
        self.call()
        self.wait_ended()
        self.assertEqual(self.meta()["ended_by"], "silence")

    def test_the_tap_opens_half_a_second_after_the_tone_and_before_any_file(self):
        self.configure()
        times = {}
        real = self.be.play_pcm

        def tone(handle, pcm):
            real(handle, pcm)
            times["tone_done"] = time.monotonic()
        self.be.play_pcm = tone

        def on_tap(tap):
            times["tap"] = time.monotonic()
            times["root_then"] = self.root.exists()              # no disk work between the tone and the tap
            self._start_feeder(tap)
        self.be.on_far_tap = on_tap
        self.feeder = self.speak_then_quiet
        self.call()
        self.wait_ended()
        self.meta()
        self.assertGreaterEqual(times["tap"] - times["tone_done"], 0.49)
        self.assertFalse(times["root_then"])
        from sparephone import service
        self.assertEqual(service.VOICEMAIL_TAP_DELAY, 0.5)

    def test_the_notice_is_kept_as_greeting_wav_outside_the_limits(self):
        self.configure(voicemail_max_s="10")
        self.feeder = lambda tap: push(tap, SPEECH, 1000)
        self.call()
        self.wait_ended()
        m = self.meta()
        self.assertEqual(m["ended_by"], "max")
        self.assertAlmostEqual(m["duration_s"], 10.0, delta=0.05)    # the notice counts toward no limit
        d = self.root / m["id"]
        played = speechlike(0.061 * len(with_opener(NOTICE.strip('"'))))   # what the fake reports it played: opener first
        with wave.open(str(d / "greeting.wav")) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 16000))
            self.assertEqual(w.readframes(w.getnframes()), played + V.beep_pcm())    # exactly the greeting, then the tone
        self.assertEqual(os.stat(d / "greeting.wav").st_mode & 0o777, 0o600)
        self.assertEqual(m["greeting_file"], "greeting.wav")
        self.assertAlmostEqual(m["greeting_s"], (len(played) + len(V.beep_pcm())) / 2 / V.RATE, places=2)
        with wave.open(str(d / "message.wav")) as w:
            self.assertEqual(w.getnframes(), 500 * 320)           # the message holds the far side only
        out = io.StringIO()
        V.main(["list"], root=self.root, out=out)
        self.assertIn("greeting", out.getvalue())
        out = io.StringIO()
        V.main(["show", m["id"]], root=self.root, out=out)
        self.assertIn("greeting_file: greeting.wav", out.getvalue())
        self.assertIn(f"greeting_s: {m['greeting_s']}", out.getvalue())


class TestSafetyStops(VoicemailCase):
    """A safety hang-up during a recording stops it at once and closes the file; the call is still hung up."""

    def recording(self):
        self.configure()

        def feed(tap):
            while not tap.ended:
                tap.push(SPEECH)
                time.sleep(0.02)
        self.feeder = feed
        self.call()
        until(lambda: "far_tap" in self.kinds() and self.svc.voicemail_live is not None, what="the recording")
        time.sleep(0.3)

    def check_stopped(self, t0):
        m = self.meta(timeout=5)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(m["ended_by"], "safety")
        self.assertEqual(sorted(os.listdir(self.root / m["id"])), FILES)
        with wave.open(str(self.root / m["id"] / "message.wav")) as w:
            self.assertGreater(w.getnframes(), 0)
        self.wait_ended()
        k = self.kinds()
        self.assertIn("audio_stop", k)
        self.assertIn("hangup", k)
        self.assertTrue(all(t.ended for t in self.be.taps))
        self.assertIsNone(self.svc.voicemail_live)

    def test_a_player_or_link_process_exits(self):
        self.recording()
        t0 = time.monotonic()
        self.be.edge_died = True                  # audio_alive False: the poll fails the call closed
        self.check_stopped(t0)

    def test_a_routing_violation(self):
        self.recording()
        t0 = time.monotonic()
        self.be.uplink_drifted = True             # a definite violation: the microphone rules end the call
        self.check_stopped(t0)

    def test_a_person_places_a_call_while_the_message_is_recorded(self):
        self.recording()
        t0 = time.monotonic()
        other = self.be.ring(STRANGER)
        self.be.set_state(other, "dialing")       # our audio is detached at once (2b-3)
        m = self.meta(timeout=5)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(m["ended_by"], "safety")
        self.be.drop(other)

    def test_the_stop_event_alone_ends_it(self):
        """The event every ending path sets is enough by itself (it does not wait for the next state read)."""
        self.recording()
        t0 = time.monotonic()
        self.svc._end_voicemail("safety")
        m = self.meta(timeout=5)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(m["ended_by"], "safety")
        self.wait_ended()


    def test_a_service_shutdown_hangs_up_then_lets_the_message_close(self):
        self.recording()
        t0 = time.monotonic()
        order = []
        real_close = V.Recording.close

        def close(rec, ended_by):
            time.sleep(0.3)                       # a slow disk: shutdown must still wait for it
            order.append("closed")
            return real_close(rec, ended_by)
        real_hangup = self.be.hangup

        def hangup(path):
            order.append("hangup")
            return real_hangup(path)
        with mock.patch.object(V.Recording, "close", close), mock.patch.object(self.be, "hangup", hangup):
            self.svc.shutdown()
            got = V.messages(self.root)               # no wait here: shutdown returned only after the close
        self.assertLess(time.monotonic() - t0, 6.0)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["ended_by"], "safety")
        self.assertEqual(order[0], "hangup")
        self.assertIn("closed", order)
        self.assertEqual(sorted(os.listdir(self.root / got[0]["id"])), FILES)


class TestWritePrivate(unittest.TestCase):
    def test_a_failed_write_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "meta.json"
            with mock.patch.object(os, "fsync", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    V._write_private(path, b"{}")
            self.assertEqual(os.listdir(d), [])

    def test_a_row_without_greeting_s_still_lists(self):
        self.assertIn("greeting ? s kept", V._row({"id": "x", "greeting_file": "greeting.wav"}))


class TestBackendTaps(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sp-vm-", dir="/tmp")
        self.env = mock.patch.dict(os.environ, {"SPAREPHONE_RUNTIME": self.dir})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_sim_tap_receives_and_audio_stop_ends_it(self):
        from sparephone import backend_sim as B
        b = B.SimBackend({"numbers": {B.PHARMACY: {"dial": "answer"}}, "audio": {"mode": "tone"}})
        b.start()
        try:
            h = b.audio_prepare()
            b.answer(b.ring(B.PHARMACY))
            self.assertTrue(b.audio_attach(h, None))
            tap = b.audio_far_tap(h)
            chunk = until(lambda: tap.read(0.2), what="far-side audio")
            self.assertEqual(len(chunk), V.FRAME_BYTES)
            b.play_pcm(h, V.beep_pcm())
            b.audio_stop(h)
            for _ in range(V.TAP_FRAMES + 2):         # what was queued, then the end
                if tap.read(0.2) == b"":
                    break
            else:
                self.fail("the tap did not end")
            self.assertEqual(b.audio_far_tap(h).read(0.1), b"")   # a stopped handle hands out an ended tap
        finally:
            b.close()

    def test_callaudio_pump_feeds_taps_and_stop_ends_them(self):
        from test_links import _stub_dbus_if_missing
        _stub_dbus_if_missing()
        from sparephone import backend_dbus as bd
        frames = [SPEECH, SPEECH, QUIET]
        rec = mock.Mock()
        rec.stdout.read = lambda n: frames.pop(0) if frames else (time.sleep(0.05) or b"\0\0" * 320)
        srv = mock.Mock()
        srv.accept.side_effect = OSError("closed")
        with mock.patch.object(bd, "bind_private_unix", return_value=srv):
            a = bd.CallAudio()
            tap = a.far_tap()
            a.recorder = rec
            a._start_rx()
            self.assertEqual([tap.read(1.0) for _ in range(3)], [SPEECH, SPEECH, QUIET])
            tap2 = a.far_tap()
            tap2.close()                          # a closed tap is no longer fed
            self.assertNotIn(tap2, a.taps)
            a.stop()
        self.assertTrue(tap.ended)
        self.assertEqual(a.taps, [])
        self.assertEqual(a.far_tap().read(0.1), b"")


class FakeStream:
    def __init__(self, engine):
        self.engine, self.frames = engine, []

    def feed(self, frame):
        self.frames.append(frame)

    def finish(self):
        self.engine.fed = b"".join(self.frames)
        self.done = True

    def poll(self):
        from sparephone.voice.interfaces import SttEvent
        return [SttEvent("final", " Hi, it is Sam. Please call me back. ")] if getattr(self, "done", False) else []

    def cancel(self):
        pass


class FakeEngine:
    fed = None

    def open(self):
        return FakeStream(self)


class TestDiscard(unittest.TestCase):
    """Recording.discard never raises past the service, and the part file goes even when another step fails."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "voicemail"
        self.rec = V.Recording(self.root, "in-1", "owner", 120, 4)
        self.rec.feed(SPEECH * 10)

    def test_a_failed_close_and_listing_still_remove_the_part_file(self):
        rec = self.rec
        rec._w = mock.Mock(close=mock.Mock(side_effect=OSError("header write failed")))
        real_close = rec._f.close
        rec._f = mock.Mock(close=mock.Mock(side_effect=lambda: (real_close(), 1 / 0)))
        with mock.patch.object(V.os, "listdir", side_effect=OSError("no listing")), \
                self.assertLogs("sparephone", logging.WARNING):
            rec.discard()                                        # never raises
        self.assertFalse((rec.dir / V.PART).exists())
        self.assertEqual(os.listdir(self.root), [])
        self.assertIsNone(rec.close("silence"))                  # closed: nothing written after a discard

    def test_a_part_file_that_cannot_be_deleted_is_logged_with_its_folder_id(self):
        rec = self.rec
        real_unlink = os.unlink

        def unlink(path, *a, **k):
            if Path(path).name == V.PART:
                raise PermissionError("read-only")
            return real_unlink(path, *a, **k)
        with mock.patch.object(V.os, "unlink", side_effect=unlink), \
                self.assertLogs("sparephone", logging.ERROR) as logs:
            rec.discard()                                        # never raises
        self.assertTrue((rec.dir / V.PART).exists())
        self.assertTrue(any(r.levelno == logging.ERROR and rec.id in r.getMessage() and V.PART in r.getMessage()
                            and "by hand" in r.getMessage() for r in logs.records), logs.output)


class TestCommands(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "voicemail"

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, call_id, caller, seconds, t):
        rec = V.Recording(self.root, call_id, caller, 120, 4, clock=lambda: t)
        rec.feed(SPEECH * int(seconds / V.FRAME_S))
        return rec.close("silence")

    def run_cli(self, *argv, make_stt=None):
        out, err = io.StringIO(), io.StringIO()
        rc = V.main(list(argv), root=self.root, make_stt=make_stt, out=out, err=err)
        return rc, out.getvalue(), err.getvalue()

    def test_list_show_transcribe(self):
        old = self.make("in-1", "plumber", 1.0, 1796100000.0)
        new = self.make("in-1", "owner", 2.0, 1796200000.0)     # same call id after a restart: its own folder
        os.mkdir(self.root / "20991231T000000Z-in-9")            # no meta.json yet: not listed
        rc, out, _ = self.run_cli("list")
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(new["id"]) and "owner" in lines[0] and "2.0 s" in lines[0], lines)
        self.assertTrue(lines[1].startswith(old["id"]) and "plumber" in lines[1], lines)
        rc, out, _ = self.run_cli("show", new["id"])
        self.assertEqual(rc, 0)
        self.assertIn("ended_by: silence", out)
        self.assertIn("transcript: none yet", out)
        eng = FakeEngine()
        rc, out, err = self.run_cli("transcribe", new["id"], make_stt=lambda: eng)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(eng.fed), int(2.0 / V.FRAME_S) * V.FRAME_BYTES)   # the whole message, from the WAV
        t = self.root / new["id"] / "transcript.txt"
        self.assertEqual(t.read_text(), "Hi, it is Sam. Please call me back.\n")
        self.assertEqual(os.stat(t).st_mode & 0o777, 0o600)
        rc, out, _ = self.run_cli("show", new["id"])
        self.assertIn("Please call me back.", out)

    def test_unknown_or_unsafe_ids_are_refused(self):
        self.make("in-1", "owner", 0.2, 1796100000.0)
        for ident in ("20991231T000000Z-in-9", "../voicemail", "/etc", "in-1"):
            with self.subTest(ident=ident):
                for verb in ("show", "transcribe"):
                    rc, _, err = self.run_cli(verb, ident, make_stt=lambda: FakeEngine())
                    self.assertEqual(rc, 1)
                    self.assertIn("no message", err)

    def test_an_engine_failure_is_reported_and_writes_nothing(self):
        m = self.make("in-2", "owner", 0.4, 1796100000.0)

        def broken():
            raise RuntimeError("not available: no speech-to-text engine works here")
        rc, _, err = self.run_cli("transcribe", m["id"], make_stt=broken)
        self.assertEqual(rc, 5)
        self.assertIn("not transcribed", err)
        self.assertFalse((self.root / m["id"] / "transcript.txt").exists())

    def test_empty_list_and_usage(self):
        self.assertEqual(self.run_cli("list")[:2], (0, "no messages\n"))
        self.assertEqual(self.run_cli()[0], 2)

    def test_a_remote_ear_is_replaced_by_a_local_one(self):
        from sparephone.voice import config as vconfig, engines
        cfg = vconfig.VoiceConfig(stt="remote", stt_remote_url="http://192.0.2.1:9000", stt_remote_ok=True)
        with mock.patch.object(engines, "pick_stt", side_effect=lambda c, note=True: c.stt) as pick:
            self.assertEqual(V.local_stt(cfg), "auto")
            pick.assert_called_once()

    def test_a_folder_is_never_reused(self):
        a = V.Recording(self.root, "in-1", "owner", 120, 4, clock=lambda: 1796100000.0)
        b = V.Recording(self.root, "in-1", "owner", 120, 4, clock=lambda: 1796100000.0)
        self.assertNotEqual(a.id, b.id)
        self.assertTrue(b.id.endswith("-2"))
        a.close("max")
        b.close("max")


class TestCommandLine(unittest.TestCase):
    def test_the_main_entry_point_routes_to_voicemail(self):
        from sparephone import cli
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"SPAREPHONE_STATE": d}):
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                self.assertEqual(cli.main(["voicemail", "list"]), 0)
            self.assertEqual(out.getvalue(), "no messages\n")
            self.assertEqual(os.listdir(d), [])
        self.assertIn("sparephone voicemail", cli.USAGE)
        self.assertIn("voicemail", cli.KNOWN)


if __name__ == "__main__":
    unittest.main()
