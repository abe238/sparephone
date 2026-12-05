"""talk replay: the gate for session changes. A briefed owner test call's raw line audio (the debug log's <id>-rx.wav,
everything the session read from the line, written only on the owner's own calls) is run through the REAL session in
timeline mode, with the call's brief, the configured ear (speech to text) and a scripted brain that says the live
call's agent lines in order. Then five checks, each a list of violations:

  unanswered     callee speech (a run of 300 ms or more of voice, as the session's own VAD judged it) that the agent
                 neither answered (started speaking)
                 nor saw continued within UNANSWERED_S, except at the very end of the recording
  rehanded       a turn handed to the model again with no new words (a join that brought nothing)
  uncaptured     an agent question followed by callee speech within ANSWER_WINDOW_S that produced no heard words
  ending         the last model reply asked nothing, yet no callback line was said by the end
  live           the replay ended differently from the live call (given --result): an end reason of the other class
                 (person ending vs machine ending), a far end of another kind (person vs machine or unknown), or fewer
                 than half the live call's turns. 2026-12-02: a replay ended as not_a_person with 0 turns on a call
                 that was a person with 10+ turns, and passed.

Warnings (printed, never a failure): a run energy calls voice that the session's VAD found under 300 ms of.

    tools/talk-replay RX.wav --brief BRIEF.toml --result RESULT.json [--config voice.toml] [--out report.json]

Limits, read them: the recording's clock is the truth (frames arrive at their recorded times); the replayed agent
speaks at other moments and lengths than the live one (fake speech, --ms-per-char), so the callee's live reactions
only roughly line up with it. The scripted brain says the live lines in order, whatever was heard: it tests turn
taking, hearing and endings, never what the model would say. Real engines run in wall time, so the replay paces to
wall time while the ear works. Local tool: it prints transcripts and reads only the files named; keep recordings
outside the repository.
"""
import argparse
import array
import json
import sys
import time
import wave

from .audio import FRAME_S
from .interfaces import BrainEvent
from .replay import SILENCE, ReplayLine, SimClock, read_wav_frames
from .session import CallSession, State

UNANSWERED_S = 4.0
ANSWER_WINDOW_S = 8.0
MIN_RUN_MS = 300
RUN_GAP_MS = 600
TAIL_S = 60.0
TIMELINE_KINDS = ("said", "heard", "brain_in", "end_grace", "end_grace_over", "quiet_end_armed", "quiet_end",
                  "final_window_turn", "quiet_nudge", "final_window_question", "final_window_callback", "tail_handed", "stt_stale",
                  "interrupt", "empty_heard", "repair", "go_ahead", "join_probe", "join_words", "join_no_words",
                  "join_fallback", "join_sure", "join_hold", "turn_start", "turn_audio", "own_echo", "resumed", "barge_in")


# ---- the scripted brain and the timed fake voice ----
class _Stream:
    def __init__(self, clock, events):
        self.clock, self.events, self.t0, self.cancelled = clock, list(events), clock.now(), False

    def poll(self):
        if self.cancelled:
            return []
        out = []
        while self.events and self.t0 + self.events[0][0] <= self.clock.now():
            out.append(self.events.pop(0)[1])
        return out

    def cancel(self):
        self.cancelled = True


class ScriptBrain:
    """Says the live call's agent lines in order, one per request, after `delay_s`; "Okay." once they run out.
    Never ends the call (the live model's end_call is not in the transcript): endings are the session's own."""

    def __init__(self, clock, lines, delay_s=1.5):
        self.clock, self.lines, self.delay_s, self.n = clock, list(lines), delay_s, 0

    def start(self, system, messages):
        last = (messages[-1]["content"] if messages else "") or ""
        if last.startswith("[The system: the callee has said nothing"):
            text = "Is there anything else the owner should know?"   # what QUIET_NOTE asks a real model for: the next question
        else:
            text = self.lines[self.n] if self.n < len(self.lines) else "Okay."
            self.n += 1
        return _Stream(self.clock, [(self.delay_s, BrainEvent("text", text + " ")), (self.delay_s + 0.05, BrainEvent("done"))])


class _TimedTtsStream:
    def __init__(self, tts):
        self.tts, self.q, self.buf, self.sentence_bytes = tts, [], bytearray(), []
        self.finished = self.cancelled = self.failed = False

    def push(self, text):
        self.q.append((self.tts.clock.now() + self.tts.first_delay_s, text))

    def finish(self):
        self.finished = True

    def _synth(self):
        now = self.tts.clock.now()
        while self.q and self.q[0][0] <= now and not self.cancelled:
            _, text = self.q.pop(0)
            n = int(32000 * self.tts.ms_per_char * len(text) / 1000) // 2 * 2
            # a quiet tone, not digital silence: a listener of the written audio can tell speech from gaps
            self.buf += (b"\x40\x00" * (n // 2))
            self.sentence_bytes.append((self.sentence_bytes[-1] if self.sentence_bytes else 0) + n)

    def read(self, n):
        if self.cancelled:
            return b""
        self._synth()
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    @property
    def done(self):
        self._synth()
        return self.finished and not self.q and not self.buf and not self.failed and not self.cancelled

    def cancel(self):
        self.cancelled = True
        self.buf.clear()
        self.q.clear()


class TimedTts:
    def __init__(self, clock, ms_per_char=67.0, first_delay_s=0.1):
        self.clock, self.ms_per_char, self.first_delay_s = clock, ms_per_char, first_delay_s

    def open(self):
        return _TimedTtsStream(self)


# ---- what happened ----
class Watch:
    """The debug events of the replayed session, with the simulated time of each (seconds from the start)."""

    def __init__(self, clock):
        self.clock, self.events = clock, []

    def record(self, kind, **fields):
        fields.pop("state", None)
        self.events.append((self.clock.now() - self.clock.t0, kind, fields))

    def audio(self, *a):
        pass

    def turn_wav(self, *a):
        pass

    def echo_heard(self, *a):
        pass


class WriteLog(ReplayLine):
    """ReplayLine that also keeps when the agent's audio was written (seconds from the start)."""

    def __init__(self, clock):
        super().__init__(clock)
        self.write_times = []

    def write(self, frame):
        self.write_times.append(self.clock.now() - self.clock.t0)
        super().write(frame)


class SeenVad:
    """The session's own VAD, keeping its verdict on each frame of the recording as the session first judged it. The
    replay names the frame it is about to deliver (expect); the first is_speech call on that very object records the
    verdict. A frame the session changed before judging (a ringback tone made silence) is never seen: not voiced."""

    def __init__(self, vad, n):
        self.vad, self.flags, self._want = vad, [False] * n, None

    def expect(self, i, frame):
        self._want = (i, frame) if i < len(self.flags) else None

    def is_speech(self, frame):
        v = self.vad.is_speech(frame)
        if self._want is not None and frame is self._want[1]:
            self.flags[self._want[0]] = bool(v)
            self._want = None
        return v

    def __getattr__(self, name):
        return getattr(self.vad, name)


def energy_flags(frames, threshold=None):
    """Per frame: over an energy threshold (the recording's quiet tenth times 4, at least 300)."""
    rms = []
    for f in frames:
        a = array.array("h", f)
        rms.append((sum(x * x for x in a) / max(1, len(a))) ** 0.5)
    if threshold is None:
        s = sorted(rms)
        threshold = max(300.0, s[len(s) // 10] * 4 if s else 300.0)
    return [r > threshold for r in rms]


def voice_runs(frames, threshold=None, frame_ms=20):
    """[(start_s, end_s, voiced_ms)] of the recording's voice by energy (energy_flags): see runs_of."""
    return runs_of(energy_flags(frames, threshold), frame_ms)


def vad_dropped(energy_runs, vad_flags, frame_ms=20):
    """Warnings, never violations: a run of MIN_RUN_MS or more that energy calls voice but where the session's VAD
    found less than MIN_RUN_MS. A mumble belongs here; so would a real answer a VAD bug throws away, so each is shown."""
    out = []
    for s, e, voiced in energy_runs:
        a, b = int(round(s * 1000 / frame_ms)), int(round(e * 1000 / frame_ms))
        vad_ms = sum(vad_flags[a:b]) * frame_ms
        if vad_ms < MIN_RUN_MS:
            out.append(f"energy calls {s:.1f}-{e:.1f} s voice ({voiced} ms) but the VAD found {vad_ms} ms: not judged")
    return out


def runs_of(flags, frame_ms=20):
    """[(start_s, end_s, voiced_ms)]: voiced frames joined across gaps under RUN_GAP_MS, kept when MIN_RUN_MS or
    more of voice."""
    runs, cur = [], None
    for i, r in enumerate(flags):
        if r:
            if cur and (i - cur[1]) * frame_ms <= RUN_GAP_MS:
                cur[1], cur[2] = i, cur[2] + frame_ms
            else:
                if cur:
                    runs.append(cur)
                cur = [i, i, frame_ms]
    if cur:
        runs.append(cur)
    return [(a * frame_ms / 1000, (b + 1) * frame_ms / 1000, v) for a, b, v in runs if v >= MIN_RUN_MS]


def _bursts(times, gap_s=0.1):
    out = []
    for t in times:
        if out and t - out[-1][1] <= gap_s:
            out[-1][1] = t
        else:
            out.append([t, t])
    return out


def check(watch, line, session, runs, rec_end_s, opening_end_s, ms_per_char=67.0):
    """The four checks; each a list of violation strings."""
    speaking = _bursts(line.write_times)
    v = {"unanswered": [], "rehanded": [], "uncaptured": [], "ending": []}
    for s, e, voiced in runs:
        if e <= opening_end_s or e > rec_end_s - UNANSWERED_S:
            continue
        if any(a <= e <= b + 0.5 for a, b in speaking):
            continue                             # said over the agent's own speech: barge-in rules, not this check
        nxt_agent = next((a for a, _ in speaking if a >= e - 0.2), None)
        nxt_callee = next((s2 for s2, _, _ in runs if s2 > e), None)
        answered = nxt_agent is not None and nxt_agent - e <= UNANSWERED_S
        continued = nxt_callee is not None and nxt_callee - e <= UNANSWERED_S
        if not answered and not continued:
            wait = (nxt_agent - e) if nxt_agent is not None else None
            v["unanswered"].append(f"callee speech {s:.1f}-{e:.1f} s ({voiced} ms voiced): "
                                   f"{'no answer' if wait is None else f'answered after {wait:.1f} s'}")
    # a join whose new audio the probe heard as words (join_words) or that was long (join_sure) hands the turn over
    # again legitimately even when the words look the same ("Okay, goodbye." said twice, decoded once)
    last, joined = None, False
    for t, kind, f in watch.events:
        if kind in ("join_words", "join_sure"):
            joined = True
            continue
        if kind != "brain_in":
            continue
        words = set((f.get("user") or "").lower().split())
        if last is not None and words and words <= last[1] and not joined:
            v["rehanded"].append(f"{t:.1f} s: handed again with no new words (first at {last[0]:.1f} s)")
        last = (t, words) if last is None or not (words <= last[1]) else last
        joined = False
    # a sentence's time is when it has PLAYED (queued time plus its fake length): an answer can only follow that
    said = [(t + len(f.get("text", "")) * ms_per_char / 1000, f.get("text", "")) for t, k, f in watch.events if k == "said"]
    # words heard count by their number: a turn heard before the opener played carries no text (pre_opener), its
    # words were still heard and used live
    heard = [(t, f.get("text") or bool(f.get("words"))) for t, k, f in watch.events if k == "heard"]
    questions = [t for t, text in said if text.rstrip(" \"')]").endswith("?")]
    for i, q in enumerate(questions):
        until = min([q + ANSWER_WINDOW_S] + [x for x in questions[i + 1:]])
        spoke = [r for r in runs if q < r[0] < until]
        if spoke and not any(q < t <= until + UNANSWERED_S and text for t, text in heard):
            v["uncaptured"].append(f"question at {q:.1f} s: callee spoke at {spoke[0][0]:.1f} s, no words heard")
    model_said = [f.get("text", "") for t, k, f in watch.events if k == "said" and f.get("source") == "brain"]
    begun = session.callback_said or getattr(session, "_callback_begun", False)
    if model_said and not model_said[-1].rstrip(" \"')]").endswith("?") and not begun \
            and session.end_reason != "far_end":
        v["ending"].append(f"the last model sentence asked nothing (\"{model_said[-1][:60]}\") and no callback line "
                           f"was said (end: {session.end_reason or 'still open'})")
    return v


PERSON_ENDS = ("model_end_call", "model_end_call_unanswered", "goodbye", "silence")
MACHINE_ENDS = ("not_a_person",)   # the session's only machine ending; hold_max and the rest are its rules


def _end_class(reason):
    return "person" if reason in PERSON_ENDS else "machine" if reason in MACHINE_ENDS else None


def live_check(report, live):
    """Violations where the replay's outcome differs from the live call's (the result file's "trusted" part).
    An end reason outside both classes (max_call, failures, far_end...) is not compared."""
    v = []
    lc, rc = _end_class(live.get("end_reason")), _end_class(report.get("end_reason"))
    if lc and rc and lc != rc:
        v.append(f"end reason {report.get('end_reason')!r} ({rc} ending) but the live call ended {live.get('end_reason')!r} ({lc} ending)")
    if (live.get("far_end_kind") == "person") != (report.get("far_end_kind") == "person"):
        v.append(f"far end {report.get('far_end_kind')!r} but the live call's was {live.get('far_end_kind')!r}")
    lt, rt = live.get("turns") or 0, report.get("turns") or 0
    if lt and rt * 2 < lt:
        v.append(f"{rt} turns but the live call had {lt}: under half")
    return v


def replay(rx_path, brief, vcfg, stt, vad, lines, ms_per_char=67.0, brain_delay_s=1.5, realtime=False, live=None):
    from . import talk
    clock = SimClock()
    line = WriteLog(clock)
    watch = Watch(clock)
    cfg = talk.call_cfg(vcfg, brief)
    frames = read_wav_frames(rx_path)
    seen = SeenVad(vad, len(frames))
    session = CallSession(line=line, stt=stt, brain=ScriptBrain(clock, lines, brain_delay_s),
                          tts=TimedTts(clock, ms_per_char), vad=seen, cfg=cfg, clock=clock, native_end_call=True,
                          brief=brief.call, heard_hook=None, screen_names=(), listen_first=True, dbg=watch)
    session.start()
    i, tail_from = 0, None
    while session.state is not State.ENDED:
        clock.t += FRAME_S
        frame = frames[i] if i < len(frames) else SILENCE
        seen.expect(i, frame)
        line.rx.append(frame)
        i += 1
        session.step()
        probe = getattr(session, "_probe", None)
        if realtime or session.stt is not None or (probe is not None and probe.get("stream") is not None):
            time.sleep(FRAME_S)                  # the real ear works in wall time (a turn's decode, or a join probe's)
        if i >= len(frames):
            tail_from = tail_from or clock.now()
            if clock.now() - tail_from > TAIL_S:
                break
    rec_end = len(frames) * FRAME_S
    # speech before the first turn handed to the model (the greeting, the answer to the opening) is the opening's
    opening_end = next((t for t, k, f in watch.events if k == "brain_in"), rec_end)
    # the checks judge voice as the session's own VAD heard it; energy only warns where the two disagree, so a real
    # answer a VAD bug drops still shows in the gate output (2026-12-01: a 160 ms mumble energy called 360 ms failed it)
    runs = runs_of(seen.flags)
    v = check(watch, line, session, runs, rec_end, opening_end, ms_per_char)
    warnings = vad_dropped(voice_runs(frames), seen.flags)
    report = {"recording_s": round(rec_end, 1), "end_reason": session.end_reason, "callback_said": session.callback_said,
              "turns": len(session.turns), "far_end_kind": session.far_end_kind}
    if live is not None:
        v["live"] = live_check(report, live)
    return {**report, "violations": v, "passed": not any(v.values()), "warnings": warnings,
            "heard": [(round(t, 1), f.get("text", "")) for t, k, f in watch.events if k == "heard"],
            "timeline": [(round(t, 1), k, {x: y for x, y in f.items() if x in ("text", "user", "source", "reason", "grace_ms",
                                                                               "final", "recap", "quiet_ms", "voiced_ms")})
                         for t, k, f in watch.events if k in TIMELINE_KINDS]}


def main(argv=None):
    p = argparse.ArgumentParser(prog="talk-replay", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("rx", help="the owner call's <id>-rx.wav from the debug log folder")
    p.add_argument("--brief", required=True)
    p.add_argument("--result", required=True, help="the call's result JSON (its agent lines script the brain)")
    p.add_argument("--config", help="voice.toml (default: the one the agent uses)")
    p.add_argument("--ms-per-char", type=float, default=67.0, help="fake speech length (Phonon measured about 67)")
    p.add_argument("--brain-delay-s", type=float, default=1.5)
    p.add_argument("--out")
    a = p.parse_args(argv)
    from . import config as cfgmod, engines as enginemod, talk
    from .vad import make_vad
    opener = cfgmod.service_opener()             # the service config's on this machine (opener.py), as talk says it
    brief = talk.load_brief(a.brief, opener)
    vcfg = cfgmod.with_service_opener(cfgmod.load(a.config), opener)
    stt = enginemod.pick_stt(talk.call_cfg(vcfg, brief)).engine
    result = json.load(open(a.result))
    transcript = result["untrusted"]["transcript"]
    lines = [e["text"] for e in transcript if e["who"] == "agent" and not e["text"].startswith("[")]
    report = replay(a.rx, brief, vcfg, stt, make_vad(vcfg.vad), lines, a.ms_per_char, a.brain_delay_s,
                    live=result.get("trusted") or {})
    text = json.dumps(report, indent=2)
    print(text)
    for w in report["warnings"]:
        print("WARNING", w, file=sys.stderr)
    if a.out:
        import os
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)                       # an existing file keeps its old mode otherwise
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
