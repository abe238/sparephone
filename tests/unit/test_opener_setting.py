"""The opener is a per-install setting (service config key `opener`, sparephone/opener.py): validated at load, read by
the service for its greeting and by every client tool from the service config on this machine. On fakes only: no
phone, no audio device, no model, no real config file (each test writes its own or hands one in)."""
import contextlib
import dataclasses
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from sparephone import opener as openermod, policy  # noqa: E402
from sparephone.opener import DEFAULT_OPENER  # noqa: E402
from sparephone.voice import talk  # noqa: E402
from sparephone.voice.config import ConfigError, from_dict, service_opener, with_service_opener  # noqa: E402
import test_core as core  # noqa: E402
import test_pager  # noqa: E402
import test_voice_talk  # noqa: E402
from voice_fakes import Sim, with_opener  # noqa: E402

CUSTOM = "Hello, you are speaking with Pat's AI helper on a recorded line."

# What c779bbf (the opener hard-coded) produced, read from its code with `git show c779bbf:sparephone/...` and run on
# the same fakes before this change. With `opener` set to that sentence the output must be byte-identical.
OLD = "Hi, this is Sam Rivera AI Assistant on a recorded line."
OLD_DEFAULT_GREETING = ("Hi, this is Sam Rivera AI Assistant on a recorded line. You have reached an automated assistant. "
                        "It cannot talk on calls yet. Please send a text message instead. Goodbye.")
OLD_VOICEMAIL_GREETING = ("Hi, this is Sam Rivera AI Assistant on a recorded line. This call is recorded. Please leave a "
                          "message after the tone.")
OLD_TALK_OPENING = "Hi, this is Sam Rivera AI Assistant on a recorded line. Hello, this is an AI assistant for Pat."
OLD_TALK_MAIN_FIRST = ("Hi, this is Sam Rivera AI Assistant on a recorded line. Hello, this is an AI assistant calling for "
                       "Pat Example.")
OLD_PAGER_FIRST = ["Hi, this is Sam Rivera AI Assistant on a recorded line.",
                   "This is an automated call from your phone agent, which is your own system.",
                   "Here is the message."]
BRIEF = {"caller": "an AI assistant for Pat Example", "opening": "Hello, this is an AI assistant for Pat.",
         "ask": "Ask.", "callback_line": "Call Pat back later."}


def load(**over):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "c.toml"
        core.write_cfg(p, **over)
        return policy.load_config(p)


class TestValidation(unittest.TestCase):
    def test_the_default_and_a_custom_sentence_pass(self):
        self.assertEqual(openermod.check(DEFAULT_OPENER), DEFAULT_OPENER)
        self.assertEqual(openermod.check(CUSTOM), CUSTOM)
        self.assertEqual(openermod.check(OLD), OLD)
        self.assertEqual(openermod.check("  Hi,  an ai bot on a RECORDED   line!  "), "Hi, an ai bot on a RECORDED line!")

    BAD = {
        "too_long": "Hi, this is an AI assistant on a recorded line, " + "very " * 20 + "long.",
        "no_ai": "Hi, this is an assistant on a recorded line.",
        "ai_inside_a_word": "Hi, this is Aida on a recorded line.",
        "no_recorded_line": "Hi, this is an AI assistant on a monitored line.",
        "recorded_only": "Hi, this is an AI assistant and this call is recorded.",
        "digits": "Hi, this is AI assistant 2 on a recorded line.",
        "two_sentences": "Hi, this is an AI assistant. This is a recorded line.",
        "no_end": "Hi, this is an AI assistant on a recorded line",
        "empty": "   ",
        "control": "Hi, this is an AI\x07 assistant on a recorded line.",
    }

    def test_bad_sentences_are_refused_by_the_check(self):
        for name, text in self.BAD.items():
            with self.subTest(name), self.assertRaises(ValueError):
                openermod.check(text)
        for bad in (None, 7, ["x"]):
            with self.assertRaises(ValueError):
                openermod.check(bad)

    def test_a_bad_opener_makes_the_config_invalid_with_its_own_rule(self):
        self.assertGreater(len(self.BAD["too_long"]), openermod.OPENER_MAX)
        for name, text in self.BAD.items():
            with self.subTest(name):
                c = load(opener=json.dumps(text))
                self.assertFalse(c.loaded)
                self.assertTrue(c.problem.startswith("invalid config (opener): "), c.problem)
                self.assertEqual(c.opener, DEFAULT_OPENER, "an invalid config still says the generic sentence")
        c = load(opener="3")                       # not text at all
        self.assertFalse(c.loaded)
        self.assertTrue(c.problem.startswith("invalid config (opener)"), c.problem)

    def test_voice_toml_cannot_set_it(self):
        with self.assertRaises(ConfigError) as cm:
            from_dict({"opening": "x", "opener": CUSTOM})
        self.assertIn("service config", str(cm.exception))


class TestNoConfigReadAtImport(unittest.TestCase):
    def test_the_modules_hold_no_configured_sentence(self):
        self.assertFalse(hasattr(openermod, "RECORDED_LINE_OPENER"))
        for name in ("with_opener", "without_opener", "starts_with_opener"):
            with self.assertRaises(TypeError, msg=name):
                getattr(openermod, name)("Hello.")          # the sentence is always passed: no silent default

    def test_service_opener_reads_the_config_it_is_handed(self):
        self.assertEqual(service_opener(lambda: policy.Config(opener=CUSTOM)), CUSTOM)
        self.assertEqual(service_opener(lambda: policy.Config()), DEFAULT_OPENER)

    def test_the_module_prints_this_machines_opener(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.toml"
            core.write_cfg(p, opener=json.dumps(CUSTOM))
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"SPAREPHONE_CONFIG": str(p)}), contextlib.redirect_stdout(out):
                self.assertEqual(openermod.main([]), 0)
            self.assertEqual(json.loads(out.getvalue()), {"opener": CUSTOM, "config_loaded": True})


class TestTheGreeting(unittest.TestCase):
    def test_default_and_custom_reach_the_greeting(self):
        self.assertEqual(load().greeting, with_opener(policy.DEFAULT_GREETING_TEXT, DEFAULT_OPENER))
        c = load(opener=json.dumps(CUSTOM))
        self.assertTrue(c.loaded, c.problem)
        self.assertEqual(c.opener, CUSTOM)
        self.assertEqual(c.greeting, f"{CUSTOM} {policy.DEFAULT_GREETING_TEXT}")
        c = load(opener=json.dumps(CUSTOM), greeting=json.dumps(f"{CUSTOM} Please text instead."))
        self.assertEqual(c.greeting, f"{CUSTOM} Please text instead.", "not doubled")

    def test_the_voicemail_notice_is_judged_after_a_custom_opener(self):
        """The custom opener's "recorded" must not count for the notice: "Please leave a message." stays refused."""
        c = load(opener=json.dumps(CUSTOM), voicemail="true", greeting='"Please leave a message."')
        self.assertFalse(c.loaded)
        self.assertTrue(c.problem.startswith("invalid config (voicemail_greeting)"), c.problem)
        c = load(opener=json.dumps(CUSTOM), voicemail="true",
                 greeting=json.dumps(f"{CUSTOM} This call is recorded. Please leave a message after the tone."))
        self.assertTrue(c.loaded, c.problem)
        self.assertEqual(c.greeting, f"{CUSTOM} This call is recorded. Please leave a message after the tone.")

    def test_the_service_plays_the_custom_opener_first(self):
        from test_voicemail import NOTICE, VoicemailCase, push, QUIET, SPEECH
        said = []

        class Case(VoicemailCase):
            def runTest(self):
                real = self.be.play_greeting

                def play(handle, text):
                    said.append(text)
                    return real(handle, text)
                self.be.play_greeting = play
                self.configure(opener=json.dumps(CUSTOM))
                self.feeder = lambda tap: (push(tap, SPEECH, 50), push(tap, QUIET, 400))
                self.call()
                self.wait_ended()
        result = unittest.TestResult()
        Case().run(result)
        self.assertEqual(result.failures + result.errors, [], result.failures + result.errors)
        self.assertEqual(said, [f"{CUSTOM} {NOTICE.strip(chr(34))}"])


class TestTalk(unittest.TestCase):
    def test_the_brief_is_judged_after_the_configured_opener(self):
        b = talk.brief_from_dict(dict(BRIEF, opening=f"{CUSTOM} Hello, this is an AI assistant for Pat."), CUSTOM)
        self.assertEqual(b.opening, "Hello, this is an AI assistant for Pat.", "its 'recorded' is code's, taken off")
        with self.assertRaises(talk.TalkError):         # with another opener configured it is the brief's own words
            talk.brief_from_dict(dict(BRIEF, opening=f"{CUSTOM} Hello, this is an AI assistant for Pat."))
        vcfg = with_service_opener(from_dict({"opening": "x"}), CUSTOM)
        self.assertEqual(talk.call_cfg(vcfg, b).opening, f"{CUSTOM} {b.opening}")

    def test_a_session_says_the_configured_opener_as_its_own_first_sentence(self):
        for op in (DEFAULT_OPENER, CUSTOM):
            with self.subTest(op):
                sim = Sim(opener=op)
                sim.start()
                sim.run(3000)
                self.assertEqual(sim.tts.streams[0].pushed, [op, "Hello, this is a test opening."])
                self.assertIsNotNone(sim.session.opener_played_at)


class TalkMain(test_voice_talk.TalkCase):
    def run_with(self, op):
        d = self.deps()
        d["load_config"] = lambda: policy.Config(loaded=True, owner="+12065550100", opener=op,
                                                 contacts={"pharmacy": test_voice_talk.NUMBER})
        self.tts.opener = op                             # the fake joins the opener and its line in `spoken`
        self.assertEqual(self.one(deps=d), 0, self.err)
        return self.tts.spoken[0]

    def test_default_and_custom_reach_the_talk_opening(self):
        self.assertEqual(self.run_with(DEFAULT_OPENER), f"{DEFAULT_OPENER} {test_voice_talk.OPENING}")

    def test_custom(self):
        self.assertEqual(self.run_with(CUSTOM), f"{CUSTOM} {test_voice_talk.OPENING}")
        self.assertEqual(self.tts.streams[0].pushed[0], CUSTOM)

    def test_old_sentence_is_byte_identical(self):
        self.assertEqual(self.run_with(OLD), OLD_TALK_MAIN_FIRST)


class TestPager(test_pager.TmpCase):
    def first(self, op):
        r = self.rig(replies=["roll back", "yes roll back"])
        r.opener = op
        code, _, _ = r.run()
        self.assertEqual(code, 0)
        return r.tts.spoken[:3]

    def test_default_and_custom_reach_the_pagers_first_sentence(self):
        self.assertEqual(self.first(DEFAULT_OPENER)[0], DEFAULT_OPENER)
        self.assertEqual(self.first(CUSTOM)[0], CUSTOM)


class TestInbound(unittest.TestCase):
    def test_the_inbound_agent_reads_the_opener_again_at_each_answered_call(self):
        import test_voice_inbound
        from voice_fakes import FakeTts
        reads = []

        class Case(test_voice_inbound.InboundCase):
            def runTest(self):
                ib = self.make()
                tts = FakeTts(self.clock)
                tts.opener = CUSTOM
                ib.engines = (ib.engines[0], ib.engines[1], tts) + tuple(ib.engines[3:])
                ib.service_opener = lambda: reads.append(1) or CUSTOM
                self.assertIsNotNone(ib.step(self.status()))
                self.assertEqual(tts.streams[0].pushed[0], CUSTOM)
                self.assertTrue(tts.spoken[0].startswith(CUSTOM + " "))
        result = unittest.TestResult()
        Case().run(result)
        self.assertEqual(result.failures + result.errors, [], result.failures + result.errors)
        self.assertEqual(reads, [1])


class TestOldSentenceIsByteIdentical(test_pager.TmpCase):
    """Item 6: with opener = the sentence c779bbf hard-coded, every output is what c779bbf produced."""

    def test_greetings(self):
        self.assertEqual(load(opener=json.dumps(OLD)).greeting, OLD_DEFAULT_GREETING)
        c = load(opener=json.dumps(OLD), voicemail="true",
                 greeting='"This call is recorded. Please leave a message after the tone."')
        self.assertEqual(c.greeting, OLD_VOICEMAIL_GREETING)

    def test_talk_opening(self):
        b = talk.brief_from_dict(BRIEF, OLD)
        cfg = talk.call_cfg(with_service_opener(from_dict({"opening": "x"}), OLD), b)
        self.assertEqual(cfg.opening, OLD_TALK_OPENING)
        sim = Sim(opener=OLD, opening=cfg.opening)
        sim.start()
        sim.run(8000)
        self.assertEqual(sim.tts.spoken[:1], [OLD_TALK_OPENING])

    def test_pager_first_sentences(self):
        r = self.rig(replies=["roll back", "yes roll back"])
        r.opener = OLD
        r.run()
        self.assertEqual(r.tts.spoken[:3], OLD_PAGER_FIRST)


class TestAnotherOpenerInFrontIsTakenOff(unittest.TestCase):
    """Review fix: a greeting or a voice.toml opening written with a different opener in front (an earlier one, or the
    default after a custom one is set) loses it: callers hear the configured opener once, and that sentence's
    "recorded" never counts for the owner's own notice."""

    def test_the_helper(self):
        self.assertEqual(openermod.without_openers(f"{OLD} Please text.", DEFAULT_OPENER), "Please text.")
        self.assertEqual(openermod.without_openers(f"{CUSTOM}  {DEFAULT_OPENER} {OLD} Hi.", CUSTOM), "Hi.")
        self.assertEqual(openermod.without_openers("This call is recorded. Bye.", CUSTOM), "This call is recorded. Bye.")
        self.assertEqual(openermod.without_openers(OLD, CUSTOM), "")
        for text in (f"{OLD}  Hello.\nThere.", "Hello,  there.", f"{OLD} a  b", "Hi, this is Mr. AI on a recorded line."):   # nothing more off: unchanged
            self.assertEqual(openermod.without_openers(text, OLD), openermod.without_opener(text, OLD))

    def test_the_reviewers_voicemail_repro_is_refused_again(self):
        c = load(voicemail="true", greeting=json.dumps(f"{OLD} Please leave a message."))
        self.assertFalse(c.loaded)
        self.assertTrue(c.problem.startswith("invalid config (voicemail_greeting)"), c.problem)
        c = load(opener=json.dumps(CUSTOM), voicemail="true",
                 greeting=json.dumps(f"{DEFAULT_OPENER} Please leave a message."))
        self.assertFalse(c.loaded, "the default's recorded does not count after a custom opener either")

    def test_the_greeting_has_one_opener(self):
        c = load(greeting=json.dumps(f"{OLD} Please send a text instead."))
        self.assertTrue(c.loaded, c.problem)
        self.assertEqual(c.greeting, f"{DEFAULT_OPENER} Please send a text instead.")
        c = load(opener=json.dumps(CUSTOM), greeting=json.dumps(f"{DEFAULT_OPENER} Please send a text instead."))
        self.assertEqual(c.greeting, f"{CUSTOM} Please send a text instead.")
        c = load(greeting=json.dumps(OLD))                # nothing of the owner's own left
        self.assertFalse(c.loaded)
        self.assertTrue(c.problem.startswith("invalid config (greeting)"), c.problem)

    def test_the_voice_opening_has_one_opener(self):
        cfg = from_dict({"opening": f"{OLD} Hello, I call for Pat."})
        self.assertEqual(cfg.opening, f"{DEFAULT_OPENER} Hello, I call for Pat.")
        for op in (DEFAULT_OPENER, CUSTOM, OLD):
            with self.subTest(op):
                self.assertEqual(with_service_opener(cfg, op).opening, f"{op} Hello, I call for Pat.")
        only = dataclasses.replace(cfg, opening=OLD)       # nothing but a stale opener: the configured one alone
        self.assertEqual(with_service_opener(only, CUSTOM).opening, CUSTOM)
        empty = dataclasses.replace(cfg, opening="")
        self.assertEqual(with_service_opener(empty, CUSTOM).opening, "")


class TestVoiceCheckJudgesTheBriefWithTheServiceOpener(unittest.TestCase):
    """Review fix: `sparephone voice --check` judges the inbound brief with the service config's opener, as the real
    start (make_inbound) does, so the two agree."""

    def check(self, opening, op):
        from sparephone.voice import cli as vcli
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "brief.toml"
            p.write_text(f'caller = "an AI assistant for Pat Example"\nopening = {json.dumps(opening)}\n'
                         'ask = "Ask."\ncallback_line = "Call Pat back later."\n')
            os.chmod(p, 0o600)
            cfg = from_dict({"opening": "Hi.", "inbound_brief": str(p)})
            got = vcli.inbound_check(cfg, lambda *a, **k: {"auto_answer": False}, service_opener=lambda: op)
            try:
                from sparephone.voice import inbound
                inbound.load_inbound_brief(p, op)
                started = "ok"
            except Exception:
                started = "FAIL"
        return got[0][0], started

    def test_both_directions_agree_with_the_real_start(self):
        own = "Hello, this is an AI assistant for Pat."
        self.assertEqual(self.check(f"{CUSTOM} {own}", CUSTOM), ("ok", "ok"))
        self.assertEqual(self.check(f"{DEFAULT_OPENER} {own}", CUSTOM), ("FAIL", "FAIL"))

    def test_the_service_config_is_read_when_not_handed_in(self):
        from sparephone.voice import cli as vcli
        with mock.patch.object(vcli.cfgmod, "service_opener", return_value=CUSTOM) as so, \
                mock.patch("sparephone.voice.inbound.load_inbound_brief") as lib:
            vcli.inbound_check(from_dict({"opening": "Hi.", "inbound_brief": "/nowhere"}),
                               lambda *a, **k: {"auto_answer": False})
        so.assert_called_once_with()
        self.assertEqual(lib.call_args.args, ("/nowhere", CUSTOM))


def _voice_loop():
    """mac/voice-loop/voice_loop.py loaded as a module, with webrtcvad stubbed and subprocess.run refused: nothing it
    does at import can reach ssh, and main() is never called."""
    import importlib.util
    import types
    src = ROOT / "mac" / "voice-loop" / "voice_loop.py"
    spec = importlib.util.spec_from_file_location("voice_loop_under_test", src)
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"webrtcvad": types.ModuleType("webrtcvad")}), \
            mock.patch("subprocess.run", side_effect=AssertionError("no subprocess at import")):
        spec.loader.exec_module(mod)
    return mod


class TestMacVoiceLoopAsksTheHost(unittest.TestCase):
    """Review fix: the Mac voice loop asks the host under a Python 3.11+ (the opener module needs tomllib), and a host
    that gives no answer stops the script instead of opening with a guessed sentence."""

    def test_the_host_answer_is_used_and_no_answer_stops(self):
        vl = _voice_loop()
        self.assertEqual(vl.DEFAULT_OPENER, DEFAULT_OPENER)
        sent = []
        with mock.patch.object(vl, "ssh_out", lambda cmd, timeout=75: sent.append(cmd) or json.dumps({"opener": CUSTOM})):
            self.assertEqual(vl.host_opener("~/sparephone"), CUSTOM)
        self.assertIn(vl.PY311, sent[0])
        self.assertTrue(sent[0].endswith('"$P" -B -m sparephone.opener'), sent[0])
        with mock.patch.object(vl, "ssh_out", lambda cmd, timeout=75: json.dumps({"opener": DEFAULT_OPENER,
                                                                                    "config_loaded": False})):
            self.assertEqual(vl.host_opener("~/sparephone"), DEFAULT_OPENER, "the host said the default itself")
        for answer in ("", "Traceback (most recent call last):", json.dumps({"opener": "Hello."}), "[]"):
            with self.subTest(answer), mock.patch.object(vl, "ssh_out", lambda cmd, timeout=75: answer), \
                    self.assertRaises(SystemExit):
                vl.host_opener("~/sparephone")

    def test_the_interpreter_search_skips_a_python_older_than_3_11(self):
        """The shell prefix itself, run locally with /bin/sh on a stand-in checkout and a PATH whose python3 is
        'too old': it picks python3.11. Runs no sparephone code."""
        import subprocess
        vl = _voice_loop()
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "sparephone").mkdir()
            (d / "sparephone" / "__init__.py").write_text("")
            (d / "sparephone" / "opener.py").write_text('import json, sys\nprint(json.dumps({"v": list(sys.version_info[:2])}))\n')
            bin_ = d / "bin"
            bin_.mkdir()
            old = bin_ / "python3"
            old.write_text("#!/bin/sh\nexit 1\n")         # fails the version check, like Apple's 3.9
            old.chmod(0o755)
            (bin_ / "python3.11").symlink_to(sys.executable)
            out = subprocess.run(["/bin/sh", "-c", f'cd {d} && {vl.PY311}"$P" -B -m sparephone.opener'],
                                 capture_output=True, text=True, timeout=30, env={"PATH": str(bin_)})
            self.assertGreaterEqual(tuple(json.loads(out.stdout)["v"]), (3, 11), out.stderr)
            (bin_ / "python3.11").unlink()
            out = subprocess.run(["/bin/sh", "-c", f'cd {d} && {vl.PY311}"$P" -B -m sparephone.opener'],
                                 capture_output=True, text=True, timeout=30, env={"PATH": str(bin_)})
            self.assertEqual(out.stdout, "", "no new enough Python: no answer (host_opener then stops)")


class TestNoOwnerNameInThePublicTree(unittest.TestCase):
    def test_the_package_docs_and_mac_folder_never_name_the_owner(self):
        name = re.compile("Sam" + r"\s+" + "Rivera")   # the fixture name above must never reach the package
        found = []
        for top in ("sparephone", "docs", "mac", "README.md"):
            base = ROOT / top
            for p in ([base] if base.is_file() else base.rglob("*")):
                if not p.is_file() or "__pycache__" in p.parts:
                    continue
                try:
                    text = p.read_text("utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                if name.search(text):
                    found.append(str(p.relative_to(ROOT)))
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
