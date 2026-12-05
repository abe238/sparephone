"""The owner's permanent rule (2026-12-04, opener.py): every call opens with the recorded-line opener (the service
config's `opener`; these tests use the default), said by code; nothing heard before it has played is kept in any
form. On fakes: no phone, no audio device, no model, virtual time. The setting itself: test_opener_setting.py."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import pager, policy  # noqa: E402
from sparephone.opener import DEFAULT_OPENER  # noqa: E402
from voice_fakes import RECORDED_LINE_OPENER as OP, starts_with_opener, with_opener, without_opener  # noqa: E402
from sparephone.voice import talk  # noqa: E402
from sparephone.voice.config import from_dict  # noqa: E402
import test_core as core  # noqa: E402
from test_voice_listen_first import lf  # noqa: E402
from test_voice_session import MESSAGE, a_brief  # noqa: E402
from voice_fakes import OPENING, FakeLine, FakeTts, Sim, voiced  # noqa: E402


class Rec:
    """A debug sink that keeps what the session hands it, with the virtual time of each call."""

    def __init__(self, sim):
        self.sim, self.records, self.rx, self.turns = sim, [], [], []

    def record(self, kind, **f):
        self.records.append((self.sim.clock.now(), kind, f))

    def audio(self, way, frame):
        if way == "rx":
            self.rx.append(self.sim.clock.now())

    def turn_wav(self, frames):
        self.turns.append((self.sim.clock.now(), list(frames)))

    def heard(self):
        return [f for _, k, f in self.records if k == "heard"]


class Transcript:
    def __init__(self):
        self.lines = []

    def add(self, who, text):
        self.lines.append((who, text))


class TestTheSentence(unittest.TestCase):
    def test_the_default_is_the_generic_sentence(self):
        self.assertEqual(OP, "Hi, this is an AI assistant on a recorded line.")
        self.assertIs(policy.DEFAULT_OPENER, DEFAULT_OPENER)
        self.assertIs(OP, DEFAULT_OPENER)

    def test_with_opener_puts_it_first_exactly_once(self):
        self.assertEqual(with_opener("Hello."), f"{OP} Hello.")
        self.assertEqual(with_opener(with_opener("Hello.")), f"{OP} Hello.")
        self.assertEqual(with_opener("  hi, THIS is an ai assistant on a recorded   line. Hello."),
                         "hi, THIS is an ai assistant on a recorded   line. Hello.")
        self.assertEqual(without_opener(f"{OP} Hello."), "Hello.")
        self.assertEqual(without_opener("Hello."), "Hello.")
        self.assertFalse(starts_with_opener("Hello. " + OP))


class TestInboundGreeting(unittest.TestCase):
    def load(self, **over):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            core.write_cfg(p, **over)
            return policy.load_config(p)

    def test_the_default_greeting_starts_with_the_opener(self):
        self.assertTrue(policy.DEFAULT_GREETING.startswith(OP + " "))
        self.assertEqual(policy.Config().greeting, policy.DEFAULT_GREETING)
        self.assertTrue(self.load().greeting.startswith(OP + " "))

    def test_a_configured_greeting_without_the_opener_gets_it_prepended(self):
        c = self.load(greeting='"Please send a text message instead."')
        self.assertTrue(c.loaded, c.problem)
        self.assertEqual(c.greeting, f"{OP} Please send a text message instead.")

    def test_a_configured_greeting_with_the_opener_is_not_doubled(self):
        c = self.load(greeting=json.dumps(f"{OP} Please send a text message instead."))
        self.assertTrue(c.loaded, c.problem)
        self.assertEqual(c.greeting, f"{OP} Please send a text message instead.")
        self.assertEqual(c.greeting.count("recorded line"), 1)

    def test_the_voicemail_notice_is_judged_on_the_owners_own_words(self):
        """The opener's "recorded" must not count for half the notice: "Please leave a message." stays refused."""
        c = self.load(voicemail="true", greeting='"Please leave a message."')
        self.assertFalse(c.loaded)
        self.assertTrue(c.problem.startswith("invalid config (voicemail_greeting)"), c.problem)
        c = self.load(voicemail="true", greeting='"This call is recorded. Please leave a message after the tone."')
        self.assertTrue(c.loaded, c.problem)
        self.assertTrue(c.greeting.startswith(OP + " This call is recorded."))

    def test_the_400_character_limit_is_on_the_owners_part(self):
        self.assertTrue(self.load(greeting=json.dumps("x" * 400)).loaded)
        self.assertFalse(self.load(greeting=json.dumps("x" * 401)).loaded)


class TestOutboundOpening(unittest.TestCase):
    def test_the_voice_settings_opening_starts_with_the_opener(self):
        built = from_dict(dict(owner_name="Pat Example", callback_number="five five five"))
        self.assertTrue(built.opening.startswith(OP + " Hello. This is an AI assistant"))
        own = from_dict({"opening": "Hello, an AI assistant here."})
        self.assertEqual(own.opening, f"{OP} Hello, an AI assistant here.")
        self.assertEqual(from_dict({"opening": own.opening}).opening, own.opening, "not doubled")

    def test_a_talk_call_says_the_opener_first_and_the_brief_is_checked_without_it(self):
        base = {"caller": "an AI assistant for Pat Example", "opening": "Hello, this is an AI assistant for Pat.",
                "ask": "Ask.", "callback_line": "Call Pat back later."}
        b = talk.brief_from_dict(base)
        self.assertEqual(b.opening, "Hello, this is an AI assistant for Pat.")
        self.assertEqual(talk.call_cfg(from_dict({"opening": "x"}), b).opening, f"{OP} {b.opening}")
        # a brief that already starts with the opener is accepted (its "recorded" is code's) and not doubled
        b2 = talk.brief_from_dict(dict(base, opening=f"{OP} Hello, this is an AI assistant for Pat."))
        self.assertEqual(talk.call_cfg(from_dict({"opening": "x"}), b2).opening, f"{OP} {b.opening}")

    def test_an_ordinary_call_opens_with_the_opener(self):
        sim = Sim()
        sim.start()
        sim.run(3000)
        self.assertTrue(sim.tts.spoken[0].startswith(OP + " "))
        self.assertEqual(sim.tts.spoken[0], OPENING)

    def test_a_session_given_an_opening_without_it_still_says_it_first(self):
        sim = Sim()
        sim.session.cfg.opening = "Hello, this is a test opening."     # as if a caller bypassed the settings
        sim.start()
        sim.run(3000)
        self.assertEqual(sim.tts.spoken[0], f"{OP} Hello, this is a test opening.")

    def test_listen_first_voicemail_gets_the_opener_alone_then_the_message(self):
        """Fails before the rule: the voicemail message was the first thing said, with no opening at all."""
        from test_voice_session import ROW2_PHRASES
        sim = lf({1: ROW2_PHRASES})
        sim.speak(800, 12000, 1)
        sim.start()
        sim.run(40000)
        self.assertEqual(sim.tts.spoken[:2], [OP, MESSAGE])
        self.assertTrue(sim.session.voicemail_left)

    def test_the_check_line_comes_after_the_opener(self):
        """Fails before the rule: "Hi, is this Rain Pros?" was the first thing the far end heard."""
        from test_voice_listen_first import ROW8_PIECES
        from test_voice_session import AMBIGUOUS
        sim = lf({1: ROW8_PIECES[0], 2: AMBIGUOUS, 3: "Yes."})
        sim.speak(1000, 2000, 1)
        sim.speak(3200, 7000, 2)
        sim.start()
        sim.run(7000 + 2600)
        self.assertEqual(sim.tts.spoken, [OP, "Hi, is this Rain Pros?"])

    def test_the_model_is_never_called_before_the_opener(self):
        sim = Sim()
        s = sim.session
        s._commit("Hello, who is this?", sim.clock.now())     # a path that skipped the opening (none does today)
        self.assertEqual(sim.brain.calls, [])
        self.assertEqual(sim.tts.spoken, [OPENING], "the opening (the opener first) instead of a reply")

    def test_the_pager_intro_opens_with_the_opener(self):
        p = types.SimpleNamespace(pcfg=types.SimpleNamespace(agent_name="your phone agent"), spoken_message=[],
                                  vcfg=from_dict({"opening": "x"}), _ask_line=lambda lead, tail="": f"{lead}.")
        self.assertEqual(pager.Dialog._intro(p)[0], OP)


class TestNothingHeardBeforeTheOpenerIsKept(unittest.TestCase):
    def test_a_turn_over_the_opening_is_used_live_but_never_kept(self):
        """An ordinary call: the caller talks over the opening. Their turn still goes to the model (live), but no
        turn audio, no heard text, no transcript line and no rx debug audio from before the opener played."""
        sim = Sim(texts={1: "Sorry, who is this?", 2: "Yes, go ahead."})
        rec = Rec(sim)
        sim.session.dbg = rec
        tf = Transcript()
        sim.session.transcript = tf
        sim.speak(0, 1200, 1)                     # over the opening
        sim.speak(9000, 10200, 2)                 # after it
        sim.start()
        sim.run(20000)
        s = sim.session
        played = s.opener_played_at
        self.assertIsNotNone(played)
        self.assertTrue(sim.brain.calls, "the turn over the opening still reached the model, live")
        self.assertTrue(rec.rx and min(rec.rx) >= played, "no rx debug audio before the opener played")
        self.assertEqual(len(rec.turns), 1, "only the turn after the opener has its audio kept")
        self.assertGreaterEqual(rec.turns[0][0], played)
        heard = rec.heard()
        self.assertEqual([h.get("text") for h in heard], [None, "Yes, go ahead."])
        self.assertTrue(heard[0].get("pre_opener"))
        self.assertNotIn("Sorry, who is this?", json.dumps([f for _, _, f in rec.records]))
        self.assertNotIn(("caller", "Sorry, who is this?"), tf.lines)
        self.assertIn(("caller", "Yes, go ahead."), tf.lines)

    def test_listen_first_words_are_marked_and_never_stored(self):
        """A turn begun while the opening (the opener first) still played: in the session's log for the call itself,
        marked, and left out of everything stored (the result's transcript, greeting, and the summary's source)."""
        sim = lf({1: "Hello, this is Dana.", 2: "Sorry, Dana who is calling?", 3: "Yes, it is still free."})
        sim.speak(800, 2000, 1)
        sim.speak(3400, 5000, 2)                  # over the opening, said at about 3 s
        sim.speak(12000, 13500, 3)
        sim.start()
        sim.run(25000)
        s = sim.session
        callee = [e for e in s.transcript_log if e["who"] == "callee"]
        over = [e for e in callee if "Sorry" in e["text"]]
        self.assertTrue(over and over[0].get("pre_opener"), callee)
        self.assertFalse([e for e in callee if "still free" in e["text"] and e.get("pre_opener")], callee)
        brief = talk.Brief(call=s.brief, opening=OPENING, record=True, objection_line="")
        greeting, rest = talk.split_greeting(s.transcript_log)
        stored = json.dumps([greeting, talk.stored_transcript(rest, brief, True)])
        self.assertNotIn("Dana", stored)
        self.assertIn("still free", stored, "words heard after the opener played are kept as before")
        self.assertNotIn("Dana", talk.record_for_model(s.transcript_log, brief), "the stored summary's source too")

    def test_far_wav_never_holds_audio_from_before_the_opener_even_a_machines(self):
        """Fails before the rule: a machine's audio heard before the notice was written once its turn was classed."""
        sim = lf({1: "Thanks for calling. Please leave a message after the tone.", 2: "Hi, Dana here."})
        s = sim.session
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = talk.Recorder(sim.line, tmp.name)
        drain = sim.cfg.drain_ms / 1000
        r.far_gate = lambda: s.notice_at is not None and sim.clock.now() >= s.notice_at + drain and s.opener_played()
        r.far_marks = lambda: s.far_marks
        r.opener_played = s.opener_played_once           # as talk wires it
        s.line = r
        far = []
        real_put = r._put

        def put(name, data):
            if name == "far":
                far.append((sim.clock.now(), data))
            real_put(name, data)
        r._put = put
        sim.speak(800, 6000, 1)
        sim.start()
        sim.run(30000)
        r.stop()
        machine = voiced(1)
        self.assertFalse([t for t, d in far if machine in d], "nothing of the greeting heard before the opener")
        self.assertTrue(all(t >= s.opener_played_at for t, _ in far))

    def test_a_detach_inside_the_opener_drain_says_the_opening_again(self):
        sim = Sim()
        sim.start()
        while sim.session.opener_played_at is None:
            sim.run(sim.ms + 20)
        sim.line.detached = True
        sim.run(sim.ms + 100)
        self.assertIsNone(sim.session.opener_played_at, "its tail never played")
        sim.line.detached = False
        sim.run(sim.ms + 4000)
        self.assertEqual(sim.tts.spoken.count(OPENING), 2)
        self.assertIsNotNone(sim.session.opener_played_at)


def full_sim(**kw):
    """A session whose fake TTS renders the opener at its real length (11 words at 300 ms: 3.3 s)."""
    tts = FakeTts(None)
    sim = Sim(tts=tts, **kw)
    tts.clock = sim.clock
    tts.opener_full = True
    return sim


def full_lf(texts, **kw):
    from test_voice_listen_first import lf as lf_
    sim = lf_(texts, **kw)
    sim.tts.opener_full = True
    return sim


class TestTheGateOpensWhenTheOpenerItselfHasPlayed(unittest.TestCase):
    """Review 2026-12-04: the gate was timed from the end of the whole opening (plus drain and a 0.5 s reach back), so a
    quick answer to the opening's closing question was dropped as pre_opener, and a detach just after the opening
    said the whole opening again."""

    def test_the_opener_is_its_own_sentence_and_the_gate_opens_at_its_end(self):
        sim = full_sim()
        sim.start()
        sim.run(12000)
        st = sim.tts.streams[0]
        self.assertEqual(st.pushed, [OP, "Hello, this is a test opening."])
        frame = len(sim.line.writes[0][1])
        opener_end = sim.line.writes[st.sentence_bytes[0] // frame - 1][0]
        opening_end = sim.line.writes[st.sentence_bytes[-1] // frame - 1][0]
        s = sim.session
        self.assertAlmostEqual(s.opener_played_at, opener_end + sim.cfg.drain_ms / 1000, delta=0.03)
        self.assertLess(s.opener_played_at, opening_end, "open before the rest of the opening has played")

    def test_a_quick_answer_to_the_openings_last_question_is_kept(self):
        """Fails before the fix: the answer began 300 ms after the opening's last frame and was marked pre_opener."""
        sim = full_sim(texts={1: "Yes, go ahead, this is Dana at the front desk."})
        rec = Rec(sim)
        sim.session.dbg = rec
        tf = Transcript()
        sim.session.transcript = tf
        sim.start()
        while sim.session.notice_at is None:      # the opening's last frame written
            sim.run(sim.ms + 20)
        sim.speak(sim.ms + 300, sim.ms + 2300, 1)
        sim.run(sim.ms + 8000)
        heard = rec.heard()
        self.assertEqual([h.get("text") for h in heard][:1], ["Yes, go ahead, this is Dana at the front desk."])
        self.assertFalse([h for h in heard if h.get("pre_opener")])
        self.assertEqual(len(rec.turns), 1, "its turn audio is kept")
        self.assertIn(("caller", "Yes, go ahead, this is Dana at the front desk."), tf.lines)

    def test_a_turn_over_the_opener_itself_is_still_never_kept(self):
        sim = full_sim(texts={1: "Hello? Who is this?"})
        rec = Rec(sim)
        sim.session.dbg = rec
        sim.speak(400, 1800, 1)                   # over the opener (0.15 to 3.45 s)
        sim.start()
        sim.run(15000)
        heard = rec.heard()
        self.assertTrue(heard and heard[0].get("pre_opener") and "text" not in heard[0], heard)
        self.assertEqual(rec.turns, [])

    def test_a_detach_just_after_the_opening_does_not_say_it_again(self):
        """Fails before the fix: 300 ms after the opening's last frame was still inside the gate's drain, so the
        detach cleared the opener and the whole opening was said a second time."""
        sim = full_sim()
        sim.start()
        while sim.session.notice_at is None:
            sim.run(sim.ms + 20)
        sim.run(sim.ms + 300)
        sim.line.detached = True
        sim.run(sim.ms + 200)
        sim.line.detached = False
        sim.run(sim.ms + 6000)
        self.assertEqual(sim.tts.spoken.count(OPENING), 1)
        self.assertTrue(sim.session.opener_played())


class TestRelinks(unittest.TestCase):
    """Review 2026-12-04: a relink (line.relinks, the service's audio.relinked) can lose queued call audio. One while
    the opener plays means it was not heard: the gate closes and it is said again."""

    def test_a_relink_while_the_opener_plays_says_the_opening_again(self):
        sim = full_sim(texts={1: "Hello? Who is this?"})
        rec = Rec(sim)
        sim.session.dbg = rec
        sim.start()
        sim.run(1500)                             # the opener is playing
        sim.line.relinks = 1
        sim.run(1520)
        relinked_at = sim.clock.now()
        self.assertIsNone(sim.session.opener_played_at)
        sim.run(20000)
        self.assertEqual(sim.tts.spoken.count(OPENING), 2, "the opening, opener first, again")
        self.assertGreater(sim.session.opener_played_at, relinked_at + 3.0, "open only after the new opener played")
        self.assertTrue(all(t >= sim.session.opener_played_at for t in rec.rx))
        self.assertIn("opener_relinked", [k for _, k, _ in rec.records])

    def test_a_flapping_link_gets_two_resays_then_the_call_ends_with_nothing_kept(self):
        """Peer review 2026-12-04: capped like the pager. Two re-says; a third relink over the opener ends the call."""
        sim = full_sim(texts={1: "Hello? Who is this?"})
        rec = Rec(sim)
        sim.session.dbg = rec
        sim.start()
        for n, at in ((1, 1500), (2, 3000), (3, 4500)):
            sim.run(at)
            sim.line.relinks = n
        sim.run(20000)
        self.assertEqual(sim.tts.spoken.count(OPENING), 3, "the first opening and two re-says, no more")
        self.assertEqual(sim.session.end_reason, "opener_relinked")
        self.assertIsNone(sim.session.opener_played_at, "the gate never opened")
        self.assertEqual(rec.rx, [], "nothing heard was kept")

    def test_a_relink_just_after_the_first_opener_undoes_played_once_too(self):
        """talk's machine buffer reads opener_played_once: a relink that may have cut the call's first opener resets it."""
        sim = full_sim()
        sim.start()
        s = sim.session
        while not s.opener_played():
            sim.run(sim.ms + 20)
        self.assertTrue(s.opener_played_once())
        sim.line.relinks = 1
        sim.run(sim.ms + 40)
        self.assertFalse(s.opener_played())
        self.assertFalse(s.opener_played_once(), "the first opener may not have been heard")
        sim.run(sim.ms + 12000)
        self.assertTrue(s.opener_played_once())

    def test_a_relink_long_after_the_opener_changes_nothing(self):
        sim = full_sim()
        sim.start()
        sim.run(12000)
        played = sim.session.opener_played_at
        sim.line.relinks = 1
        sim.run(16000)
        self.assertEqual(sim.tts.spoken.count(OPENING), 1)
        self.assertEqual(sim.session.opener_played_at, played)

    def test_a_relink_under_the_lone_opener_says_it_again_then_the_line_queued_behind_it(self):
        from test_voice_session import ROW2_PHRASES
        sim = full_lf({1: ROW2_PHRASES})
        sim.speak(800, 12000, 1)
        sim.start()
        s = sim.session
        while not (s.sp is not None and s.sp.kind == "opener" and s.sp.started):
            sim.run(sim.ms + 20)
        sim.run(sim.ms + 500)
        sim.line.relinks = 1
        sim.run(sim.ms + 40000)
        self.assertEqual(sim.tts.spoken[:3], [OP, OP, MESSAGE], "the cut opener, the opener again, then the message")
        self.assertTrue(s.voicemail_left)


class TestServiceLineRelinks(unittest.TestCase):
    def test_the_line_counts_this_calls_relink_events(self):
        from sparephone.voice import line as line_mod
        events = [{"seq": 11, "type": "audio.relinked", "call_id": "other"},
                  {"seq": 12, "type": "audio.relinked", "call_id": "c1"}]
        asked = []

        def request(op, args=None, timeout=None):
            asked.append((op, dict(args or {})))
            if op == "status":
                return {"status": "ok", "event_seq": 10, "call": {"call_id": "c1", "state": "active", "audio": True}}
            nxt = [e for e in events if e["seq"] > args["since"]]
            return {"status": "ok", "event": nxt[0], "event_seq": nxt[0]["seq"]} if nxt else \
                {"status": "ok", "event": None, "timed_out": True, "event_seq": 12}
        ln = line_mod.ServiceLine.__new__(line_mod.ServiceLine)
        ln.call_id, ln._request, ln.relinks, ln._event_seq = "c1", request, 0, None
        ln._seed_event_seq()                      # in __init__: before the session says anything
        self.assertEqual(ln._event_seq, 10)
        ln._poll_relinks()
        self.assertEqual(ln.relinks, 1, "another call's relink is not ours")
        self.assertTrue(all(a["timeout"] == 0 and a["call_id"] == "c1" for op, a in asked if op == "wait_for_event"))
        ln._poll_relinks()
        self.assertEqual(ln.relinks, 1, "each event once")


class TestANewParty(unittest.TestCase):
    """Review 2026-12-04: after a key press, a ringing transfer or a hold, the new party has not heard the opener."""

    def test_the_gate_closes_for_a_new_party_and_opens_at_the_re_openings_opener(self):
        sim = full_sim(texts={1: "Billing, this is Sam."})
        rec = Rec(sim)
        s = sim.session
        s.dbg = rec
        sim.start()
        sim.run(12000)
        self.assertTrue(s.opener_played())
        s._turn_pre_opener = False                # a turn open as the gate closes
        s._owe_opening(sim.clock.now(), "ringing")
        self.assertFalse(s.opener_played(), "closed for whoever answers")
        self.assertTrue(s._turn_pre_opener, "a turn already open is live only too")
        self.assertTrue(s.opener_played_once(), "the call-level fact stays")
        rx_before = len(rec.rx)
        sim.run(13000)
        self.assertEqual(len(rec.rx), rx_before, "no rx audio kept while closed")
        s._say(sim.cfg.opening, kind="opening", interruptible=False, then="listen")
        sim.run(25000)
        self.assertTrue(s.opener_played())
        self.assertEqual(sim.tts.spoken.count(OPENING), 2)


class TestTheTailAndFailures(unittest.TestCase):
    def test_a_handed_over_tail_heard_before_the_opener_played_is_not_kept(self):
        """Review 2026-12-04: _hand_over_tail replays its frames at `now`; their own times decide."""
        import types as _t
        from voice_fakes import voiced as v
        sim = Sim(texts={1: "Sure."})
        s = sim.session
        sim.run(5000)
        now = sim.clock.now()
        s.opener_played_at = now - 0.8           # played 800 ms ago; the run began 1.5 s ago, under the line's start
        s.state = s.state.__class__.LISTENING
        for i in range(75):
            s._tail.append((v(1), True, now - 1.5 + i * 0.02))
        s._hand_over_tail(_t.SimpleNamespace(interruptible=True, sentences=["Is now a good time?"]),
                          "Is now a good time?", now)
        self.assertTrue(s.tracker.active)
        self.assertTrue(s._turn_pre_opener)
        self.assertFalse(s._keep_turn())

    def test_a_tts_failure_in_the_lone_opener_ends_the_call_like_the_opening(self):
        from test_voice_session import ROW2_PHRASES
        sim = lf({1: ROW2_PHRASES})
        sim.tts.fail_after = 0
        sim.speak(800, 12000, 1)
        sim.start()
        sim.run(40000)
        s = sim.session
        self.assertEqual(s.end_reason, "opening_failed")
        self.assertNotIn(MESSAGE, sim.tts.spoken)
        self.assertLess(sim.ms, 40000, "ended, not left waiting")

    def test_a_machine_phrase_never_cuts_the_opener_playing(self):
        """Review 2026-12-04: a cut copy of the opener and then the whole sentence again. The opener plays on."""
        from test_voice_session import ROW2_PHRASES
        sim = full_lf({1: ROW2_PHRASES})
        sim.speak(800, 12000, 1)
        sim.start()
        s = sim.session
        s._say("Hi, is this Rain Pros?", kind="fixed", interruptible=False, then="listen", code="check")
        sim.run(sim.ms + 600)
        self.assertTrue(s._opener_playing())
        first = s.sp
        s._not_a_person("phrase", sim.clock.now(), "leave a message")
        self.assertIs(s.sp, first, "not cut")
        self.assertIsNone(s._after_opener, "the check line queued behind it is dropped")
        sim.run(sim.ms + 40000)
        self.assertFalse(sim.tts.streams[0].cancelled)
        self.assertEqual(sim.tts.spoken[:2], [OP, MESSAGE])
        self.assertTrue(s.voicemail_left)


class TestOpeningBehindALoneOpener(unittest.TestCase):
    def test_an_opening_asked_for_while_the_lone_opener_plays_follows_it_without_a_second_opener(self):
        """Review 2026-12-04 (the double opener): _lf_open_to_person can ask for the opening while the opener alone
        plays. It is not cut and not said twice: the rest of the opening follows it at once."""
        sim = full_lf({1: "Hello?"})
        sim.start()
        s = sim.session
        s._say("Hi, is this Rain Pros?", kind="fixed", interruptible=False, then="listen", code="check")
        sim.run(sim.ms + 600)
        first = s.sp
        self.assertTrue(s._opener_playing())
        s._lf_open_to_person(sim.clock.now())     # a person heard: the opening is asked for
        self.assertIs(s.sp, first, "the opener plays on")
        sim.run(sim.ms + 12000)
        self.assertEqual(sim.tts.spoken[:2], [OP, without_opener(OPENING)])
        self.assertEqual(sum(x.count("recorded line") for x in sim.tts.spoken), 1)
        self.assertNotIn("Hi, is this Rain Pros?", sim.tts.spoken, "the opening took the check line's place")
        self.assertTrue(s._opening_done and s.notice_at is not None)


class TestRealLengthOpenerTimers(unittest.TestCase):
    """Review 2026-12-04: the older tests render the opener as one word. The listen-first paths at its real length."""

    def test_listen_first_voicemail_at_the_real_length(self):
        from test_voice_session import ROW2_PHRASES
        sim = full_lf({1: ROW2_PHRASES})
        sim.speak(800, 12000, 1)
        sim.start()
        sim.run(45000)
        self.assertEqual(sim.tts.spoken[:2], [OP, MESSAGE])
        self.assertTrue(sim.session.voicemail_left)

    def test_the_check_line_after_the_real_length_opener(self):
        from test_voice_listen_first import ROW8_PIECES
        from test_voice_session import AMBIGUOUS
        sim = full_lf({1: ROW8_PIECES[0], 2: AMBIGUOUS, 3: "Yes."})
        sim.speak(1000, 2000, 1)
        sim.speak(3200, 7000, 2)
        sim.start()
        sim.run(7000 + 6000)
        self.assertEqual(sim.tts.spoken[:2], [OP, "Hi, is this Rain Pros?"])


class TestVoiceLoopDemo(unittest.TestCase):
    def test_the_mac_voice_loop_greeting_opens_with_the_opener(self):
        """mac/voice-loop/voice_loop.py answers calls: its greeting starts with the opener the phone host
        says (discover_remote, host_opener). Read, never run."""
        import ast
        src = (Path(__file__).resolve().parents[2] / "mac" / "voice-loop" / "voice_loop.py").read_text()
        tree = ast.parse(src)

        def value(name):
            return next(n.value for n in tree.body if isinstance(n, ast.Assign)
                        and any(getattr(t, "id", "") == name for t in n.targets))
        self.assertEqual(ast.literal_eval(value("DEFAULT_OPENER")), OP)
        self.assertEqual(ast.unparse(value("OPENER")), "DEFAULT_OPENER")
        greeting = value("GREETING")
        self.assertIsInstance(greeting, ast.JoinedStr)
        self.assertEqual(ast.unparse(greeting), 'f\'{OPENER} {GREETING_REST}\'')
        self.assertIn('-B -m sparephone.opener"', src, "it asks the host for the configured opener")
        ns = {"re": __import__("re")}
        exec(compile(ast.Module([n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "opener_ok"],
                                []), "voice_loop", "exec"), ns)
        self.assertTrue(ns["opener_ok"](OP))
        self.assertTrue(ns["opener_ok"]("Hi, this is Pat's AI assistant on a recorded line."))
        for bad in (None, "Hello.", OP + " Two.", "Hi, this is an AI on recorded line 9.", "x" * 121 + " AI recorded line."):
            self.assertFalse(ns["opener_ok"](bad), bad)


class TestFakeTiming(unittest.TestCase):
    def test_the_opener_at_full_length_gates_for_its_real_time(self):
        """With the opener rendered at its real length (10 words), nothing is kept until it has played."""
        tts = FakeTts(None)
        sim = Sim(tts=tts)
        tts.clock = sim.clock
        tts.opener_full = True
        sim.start()
        sim.run(3000)
        self.assertFalse(sim.session.opener_played(), "11 words at 300 ms: still playing at 3 s")
        sim.run(8000)
        self.assertTrue(sim.session.opener_played())


class TestVoicemail(unittest.TestCase):
    """Voicemail (service.py): the greeting played starts with the opener, and the far tap opens only after it."""

    def test_the_line_given_to_the_recorder_starts_after_the_greeting(self):
        from test_voicemail import NOTICE, VoicemailCase, push, QUIET, SPEECH

        class Case(VoicemailCase):
            def runTest(self):
                said = []
                real = self.be.play_greeting

                def play(handle, text):
                    said.append(text)
                    self.be.log.append(("greeting_text_ok", starts_with_opener(text)))
                    return real(handle, text)
                self.be.play_greeting = play
                self.configure()                                  # NOTICE: the owner's words, no opener
                self.feeder = lambda tap: (push(tap, SPEECH, 50), push(tap, QUIET, 400))
                self.call()
                self.wait_ended()
                self.assertEqual(said, [with_opener(NOTICE.strip('"'))])
                k = [a[0] for a in self.be.log]
                self.assertLess(k.index("greeting"), k.index("far_tap"), "nothing heard is tapped before the opener")
                self.assertLess(k.index("play_pcm"), k.index("far_tap"))
        result = unittest.TestResult()
        Case().run(result)
        self.assertEqual(result.failures + result.errors, [], result.failures + result.errors)


if __name__ == "__main__":
    unittest.main()
