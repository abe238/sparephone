"""voice replay: run the REAL voice agent session over a recorded call, with no phone, no service and no person.

    tools/voice-replay recording.wav --config voice.toml                       # timeline mode
    tools/voice-replay turns-dir/ --mode turns --config voice.toml            # turns mode
    tools/voice-replay recording.wav --brain echo --tts fake --expect expect.json

The recording is what the service hands the agent: 16 kHz mono 16 bit WAV of the caller side, including the
quiet while the agent spoke. A CallSession is built exactly as `sparephone voice` builds it (same config,
engines, VAD) and driven on a simulated clock, 20 ms per step, with no real sleeping unless asked. What the
agent "speaks" is swallowed: its bytes are counted and the time they take to play moves the line's play clock,
which turn taking depends on. A JSON report goes to stdout: per turn handed to speech to text (time in the
recording, voiced ms, transcript, whether the brain was asked, the reply and its latency), failures, the
end reason, and sentences spoken.

Modes (the limits are real, read them):
  timeline  the recording's clock is the truth. Frames arrive at their recorded times whatever the agent
            says. If the agent now speaks at other moments or for other lengths than it did live, the caller's
            audio no longer lines up with it (a reply that is longer now meets the caller's next words; a
            shorter one leaves a gap). Good for: does the same audio still produce the same turns, words and
            reply latencies. Not good for: does a whole conversation complete.
  turns     DIR holds turn-01.wav, turn-02.wav, ... (one caller utterance each). Each is delivered only after
            the agent finished its previous reply plus --gap-ms (default 700), digital silence in between.
            Good for: does a full conversation complete, end on goodbye. Limits: the caller never talks over
            the agent (no barge-in is exercised) and always waits the same gap, which a person does not.

Fake engines: --brain echo answers every caller turn with a fixed short sentence after --brain-delay-s and
ends the call when the caller's turn has a word containing "bye". --tts fake produces silence, 60 ms per
character. Speech to text always comes from the voice config. Real engines run on threads in wall time while
the clock is simulated, so the replay slows to wall pace while a real engine is working (timings of real
engines are therefore approximate); --realtime paces every step.

Privacy: this is a local debug tool and prints transcripts. It never copies, uploads or stores audio; it only
reads the files you name. Keep recordings outside the repository.
"""
import argparse
import json
import re
import sys
import time
import wave
from pathlib import Path

from .audio import BYTES_PER_S, FRAME_BYTES, FRAME_MS, FRAME_S, RATE
from .interfaces import BrainEvent
from .session import CallSession, State
from .text import sanitize_transcript

SILENCE = bytes(FRAME_BYTES)
MAX_SIM_S_DEFAULT = 900.0


# ---- input ----
def read_wav_frames(path):
    """The file's audio as a list of 640 byte frames (the last one padded with silence)."""
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{Path(path).name}: must be 16 kHz mono 16 bit "
                             "(for example: sox in.wav -r 16000 -c 1 -b 16 out.wav)")
        data = w.readframes(w.getnframes())
    frames = [data[i:i + FRAME_BYTES] for i in range(0, len(data), FRAME_BYTES)]
    if frames and len(frames[-1]) < FRAME_BYTES:
        frames[-1] = frames[-1].ljust(FRAME_BYTES, b"\0")
    return frames


def turn_files(directory):
    files = sorted(Path(directory).glob("turn-*.wav"))
    if not files:
        raise ValueError(f"no turn-*.wav files in {directory}")
    return files


# ---- the simulated world ----
class SimClock:
    def __init__(self):
        self.t = 1000.0
        self.t0 = self.t

    def now(self):
        return self.t

    def ms(self):
        return int(round((self.t - self.t0) * 1000))


class ReplayLine:
    """The far end: delivers the caller's frames, swallows the agent's. `play_end` is when the audio written
    so far finishes playing, as the phone would play it: frames play back to back, and a flush drops them."""

    detached = False

    def __init__(self, clock):
        self.clock = clock
        self.rx = []
        self.bytes_out = 0
        self.play_end = clock.now()
        self.flushes = 0
        self.hung_up = False

    def read_frames(self):
        out, self.rx = self.rx, []
        return out

    def write(self, frame):
        self.bytes_out += len(frame)
        self.play_end = max(self.play_end, self.clock.now()) + len(frame) / BYTES_PER_S

    def flush(self):
        self.flushes += 1
        self.play_end = self.clock.now()

    def hangup(self):
        self.hung_up = True

    def closed(self):
        return False


class TimelineSource:
    def __init__(self, frames):
        self.frames, self.i = frames, 0

    @property
    def exhausted(self):
        return self.i >= len(self.frames)

    def next(self, now, session, line):
        if self.exhausted:
            return SILENCE
        f = self.frames[self.i]
        self.i += 1
        return f


class TurnsSource:
    """Delivers each turn file once the agent is idle: listening, nothing queued, the last reply played out and
    `gap_s` more passed, and the previous turn was answered (or `turn_wait_s` passed with no answer)."""

    def __init__(self, turns, gap_s=0.7, turn_wait_s=12.0):
        self.turns, self.gap_s, self.turn_wait_s = turns, gap_s, turn_wait_s
        self.idx, self.cur, self.pos, self.last_end = 0, None, 0, None

    @property
    def exhausted(self):
        return self.cur is None and self.idx >= len(self.turns)

    def next(self, now, session, line):
        if self.cur is not None:
            f = self.cur[self.pos]
            self.pos += 1
            if self.pos >= len(self.cur):
                self.cur, self.last_end = None, now
            return f
        if self.idx < len(self.turns) and self._ready(now, session, line):
            self.cur, self.pos = self.turns[self.idx], 0
            self.idx += 1
            return self.next(now, session, line)
        return SILENCE

    def _ready(self, now, session, line):
        if session.state is not State.LISTENING or session.sp is not None:
            return False
        if now < line.play_end + self.gap_s:
            return False
        if self.idx == 0:
            return True
        return len(session.turns) >= self.idx or now - self.last_end >= self.turn_wait_s


# ---- fakes ----
class FakeTtsStream:
    """Silence, 60 ms per character, ready `first_delay_s` after each sentence is pushed."""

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
            nbytes = BYTES_PER_S * 60 * len(text) // 1000 // 2 * 2
            self.buf += bytes(nbytes)
            self.sentence_bytes.append((self.sentence_bytes[-1] if self.sentence_bytes else 0) + nbytes)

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


class FakeTts:
    def __init__(self, clock, first_delay_s=0.1):
        self.clock, self.first_delay_s = clock, first_delay_s

    def open(self):
        return FakeTtsStream(self)


class _EchoStream:
    def __init__(self, clock, events):
        self.clock, self.pending, self.cancelled, self.t0 = clock, list(events), False, clock.now()

    def poll(self):
        if self.cancelled:
            return []
        now, out = self.clock.now(), []
        while self.pending and self.t0 + self.pending[0][0] <= now:
            out.append(self.pending.pop(0)[1])
        return out

    def cancel(self):
        self.cancelled = True


class EchoBrain:
    """Answers each caller turn with a fixed short sentence after `delay_s`. A word containing "bye" in the
    caller's turn gets a goodbye and the end_call signal."""

    def __init__(self, clock, delay_s=0.3, reply="Okay, I understand.", goodbye="Goodbye."):
        self.clock, self.delay_s, self.reply, self.goodbye = clock, delay_s, reply, goodbye

    def start(self, system, messages):
        said = messages[-1]["content"].lower() if messages else ""
        d = self.delay_s
        if any("bye" in w for w in said.split()):
            ev = [(d, BrainEvent("text", self.goodbye + " ")), (d + 0.05, BrainEvent("end_call")),
                  (d + 0.06, BrainEvent("done"))]
        else:
            ev = [(d, BrainEvent("text", self.reply + " ")), (d + 0.05, BrainEvent("done"))]
        return _EchoStream(self.clock, ev)


# ---- observation: wrappers that record what the session hands each engine ----
class Recorder:
    def __init__(self, clock, vad):
        self.clock, self.vad, self.session = clock, vad, None
        self.streams, self.sentences = [], 0

    def now_ms(self):
        return self.clock.ms()


class _RecStt:
    def __init__(self, inner, rec):
        self.inner, self.rec = inner, rec

    def open(self):
        return _RecSttStream(self.inner.open(), self.rec)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class _RecSttStream:
    def __init__(self, inner, rec):
        self.inner, self.rec = inner, rec
        self.e = {"opened_ms": rec.now_ms(), "frames": 0, "voiced": 0, "text": None, "cancelled": False,
                  "error": False, "final_ms": None, "brain_asked": False, "linked": False}
        rec.streams.append(self.e)

    def feed(self, frame):
        self.e["frames"] += 1
        if self.rec.vad.is_speech(frame):
            self.e["voiced"] += 1
        self.inner.feed(frame)

    def finish(self):
        self.inner.finish()

    def poll(self):
        events = self.inner.poll()
        for ev in events:
            if ev.kind == "final":
                self.e["text"], self.e["final_ms"] = sanitize_transcript(ev.text), self.rec.now_ms()
            elif ev.kind == "error":
                self.e["error"] = True
        return events

    def cancel(self):
        self.e["cancelled"] = True
        self.inner.cancel()


class _RecBrain:
    def __init__(self, inner, rec):
        self.inner, self.rec = inner, rec

    def start(self, system, messages):
        rec = self.rec
        stream = self.inner.start(system, messages)
        user = messages[-1]["content"] if messages else ""
        open_ = [s for s in rec.streams if not s["cancelled"] and s["text"] is not None and not s["linked"]]
        e = next((s for s in reversed(open_) if s["text"] == user), open_[-1] if open_ else None)
        if e is None:
            return stream
        e["linked"] = e["brain_asked"] = True
        e.update(brain_started_ms=rec.now_ms(), turn_index=len(rec.session.turns), reply="", brain_first_text_ms=None,
                 end_call=False, brain_failed=False)
        return _RecBrainStream(stream, rec, e)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class _RecBrainStream:
    def __init__(self, inner, rec, e):
        self.inner, self.rec, self.e = inner, rec, e

    def poll(self):
        events = self.inner.poll()
        for ev in events:
            if ev.kind == "text":
                if self.e["brain_first_text_ms"] is None:
                    self.e["brain_first_text_ms"] = self.rec.now_ms() - self.e["brain_started_ms"]
                self.e["reply"] += ev.text
            elif ev.kind == "end_call":
                self.e["end_call"] = True
            elif ev.kind == "failed":
                self.e["brain_failed"] = True
        return events

    def cancel(self):
        self.inner.cancel()


class _RecTts:
    def __init__(self, inner, rec):
        self.inner, self.rec = inner, rec

    def open(self):
        return _RecTtsStream(self.inner.open(), self.rec)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class _RecTtsStream:
    def __init__(self, inner, rec):
        self.inner, self.rec = inner, rec

    def push(self, text):
        self.rec.sentences += 1
        self.inner.push(text)

    def __getattr__(self, name):
        return getattr(self.inner, name)


# ---- the run ----
def _waiting_on_engine(session):
    """True while the session waits on something that, with a real engine, runs in wall time."""
    sp = session.sp
    if session.stt is not None or session.state is State.THINKING:
        return True
    if sp is not None and sp.tts is not None and not sp.buf and not getattr(sp.tts, "done", True):
        return True
    return False


def replay(cfg, stt, brain, tts, vad, source, *, native_end_call=True, clock=None, realtime=False,
           pace_real_engines=False, max_sim_s=MAX_SIM_S_DEFAULT, settle_s=1.0, tail_s=30.0, mode="timeline"):
    """Drive a real CallSession over `source` and return the report dict. Engines are given, so tests pass
    fakes and the CLI passes the configured ones."""
    clock = clock or SimClock()
    line = ReplayLine(clock)
    rec = Recorder(clock, vad)
    session = CallSession(line=line, stt=_RecStt(stt, rec), brain=_RecBrain(brain, rec), tts=_RecTts(tts, rec),
                          vad=vad, cfg=cfg, clock=clock, native_end_call=native_end_call)
    rec.session = session
    session.start()
    settled, exhausted_at, stop = 0, None, None
    while session.state is not State.ENDED:
        clock.t += FRAME_S
        if clock.ms() > max_sim_s * 1000:
            stop = "replay_max_time"
            break
        line.rx.append(source.next(clock.now(), session, line))
        session.step()
        if realtime or (pace_real_engines and _waiting_on_engine(session)):
            time.sleep(FRAME_S)
        if source.exhausted:
            if exhausted_at is None:
                exhausted_at = clock.now()
            quiet = (session.state is State.LISTENING and session.sp is None and not session.tracker.active)
            settled = settled + 1 if quiet else 0
            if settled * FRAME_S >= settle_s:
                stop = "replay_input_ended"
                break
            if clock.now() - exhausted_at > tail_s:
                stop = "replay_tail_timeout"
                break
    return build_report(session, line, rec, clock, mode, stop)


def build_report(session, line, rec, clock, mode, stop):
    turns = []
    for e in rec.streams:
        end = e["opened_ms"]
        t = {"start_ms": end - e["frames"] * FRAME_MS, "end_ms": end, "voiced_ms": e["voiced"] * FRAME_MS,
             "transcript": e["text"], "cancelled": e["cancelled"], "stt_error": e["error"],
             "brain_asked": e["brain_asked"], "reply": None, "reply_latency_ms": None,
             "brain_first_text_ms": None, "outcome": None}
        if e["brain_asked"]:
            m = session.turns[e["turn_index"] - 1] if 0 < e["turn_index"] <= len(session.turns) else None
            t.update(reply=e["reply"].strip(), brain_first_text_ms=e["brain_first_text_ms"],
                     reply_latency_ms=m.first_word_ms if m else None, outcome=m.outcome if m else None,
                     ended_call=e["end_call"])
        turns.append(t)
    failures = [{"turn": m.index, "outcome": m.outcome} for m in session.turns
                if m.outcome.startswith("failed") or m.outcome in ("tts_failed", "pending")]
    return {"mode": mode,
            "duration_ms": clock.ms(),
            "end_reason": session.end_reason or stop,
            "session_ended": session.state is State.ENDED,
            "replay_stopped": stop,
            "turns": turns,
            "turns_answered": sum(1 for t in turns if t["brain_asked"] and t["reply"] and t["outcome"] == "spoken"),
            "failures": failures,
            "sentences_spoken": rec.sentences,
            "agent_audio_ms": line.bytes_out * 1000 // BYTES_PER_S,
            "barge_ins": line.flushes,
            "stats": session.stats()}


# ---- expectations ----
def _norm(text):
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


def _contains_in_order(words, text):
    """True when every word of `words` is a word of `text`, in that order (other words may sit between)."""
    heard = iter(_norm(text).split())
    return all(any(h == w for h in heard) for w in _norm(" ".join(words)).split())


def check_expectations(report, expect):
    """Returns a list of failure sentences; empty means every expectation holds. `expect` keys: `turns` (what is
    expected of the turns that were not cancelled, in order), `min_turns_answered`, `brain_asked` (exactly how many
    turns went to the brain), `max_failures` (failed turns plus speech to text errors) and optional `end_reason`.
    A `turns` entry is the whole transcript (a string; case and punctuation ignored), or an object for a real ear
    whose wording varies a little: `transcript` (the same whole match; "" also demands a real empty result, not an
    error or a missing one), `contains` (words that must all be heard, in this order) and `brain_asked` (true or
    false). Other keys (a note, the test's file list) are ignored."""
    bad = []
    seen = [t for t in report["turns"] if not t["cancelled"]]
    want = expect.get("turns")
    if want is not None:
        if len(seen) < len(want):
            bad.append(f"expected {len(want)} turns but the session handed over {len(seen)}")
        for i, w in enumerate(want[:len(seen)], 1):
            t = seen[i - 1]
            strict = not isinstance(w, str)                # the string form keeps its old meaning: words only
            w = w if strict else {"transcript": w}
            exact = w.get("transcript")
            if exact is not None and _norm(exact) != _norm(t["transcript"]):
                bad.append(f"turn {i}: expected {exact!r} but heard {t['transcript']!r}")
            elif exact == "" and strict and (t["transcript"] != "" or t["stt_error"]):
                bad.append(f"turn {i}: expected an empty transcript but speech to text gave {t['transcript']!r}"
                           + (" and an error" if t["stt_error"] else ""))
            if "contains" in w and not _contains_in_order(w["contains"], t["transcript"]):
                bad.append(f"turn {i}: expected the words {w['contains']!r} in order but heard {t['transcript']!r}")
            if "brain_asked" in w and bool(w["brain_asked"]) != t["brain_asked"]:
                bad.append(f"turn {i}: brain_asked expected {bool(w['brain_asked'])} but was {t['brain_asked']}")
    mta = expect.get("min_turns_answered")
    if mta is not None and report["turns_answered"] < mta:
        bad.append(f"min_turns_answered {mta} but only {report['turns_answered']} were answered")
    asked = sum(1 for t in report["turns"] if t["brain_asked"])
    if expect.get("brain_asked") is not None and asked != expect["brain_asked"]:
        bad.append(f"brain_asked: expected {expect['brain_asked']} but the brain was asked {asked} times")
    failed = len(report["failures"]) + sum(1 for t in report["turns"] if t["stt_error"])
    if expect.get("max_failures") is not None and failed > expect["max_failures"]:
        bad.append(f"max_failures {expect['max_failures']} but {failed} failed "
                   f"({len(report['failures'])} turns, {failed - len(report['failures'])} speech to text errors)")
    er = expect.get("end_reason")
    if er is not None and report["end_reason"] != er:
        bad.append(f"end_reason: expected {er!r} but got {report['end_reason']!r}")
    return bad


# ---- command line ----
def _build_real(cfg, a, clock):
    from . import engines as enginemod
    from .vad import make_vad
    stt = enginemod.pick_stt(cfg).engine
    native = True
    if a.brain == "echo":
        brain = EchoBrain(clock, a.brain_delay_s)
    else:
        if cfg.brain == "none":
            raise ValueError("brain = none is for the pager, which uses no model; use --brain echo or set claude or ollama")
        from .brain import ClaudeBrain, OllamaBrain
        if cfg.brain == "claude":
            brain = ClaudeBrain(cfg.claude_model, cfg.claude_effort)
        else:
            brain, native = OllamaBrain(cfg.ollama_model, cfg.ollama_url, remote_ok=cfg.ollama_remote_ok), False
    tts = FakeTts(clock) if a.tts == "fake" else enginemod.pick_tts(cfg).engine
    from .vad import EnergyVad
    vad = EnergyVad() if a.vad == "energy" else make_vad(cfg.vad)
    return stt, brain, tts, vad, native


def main(argv=None):
    p = argparse.ArgumentParser(prog="voice-replay", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("source", help="timeline mode: the recording (WAV); turns mode: the folder of turn-NN.wav files")
    p.add_argument("--config", help="voice.toml path (default: the one the agent uses)")
    p.add_argument("--mode", choices=("timeline", "turns"), default="timeline")
    p.add_argument("--brain", choices=("config", "echo"), default="config")
    p.add_argument("--brain-delay-s", type=float, default=0.3, help="echo brain: seconds before its reply")
    p.add_argument("--tts", choices=("config", "fake"), default="config")
    p.add_argument("--vad", choices=("config", "energy"), default="config")
    p.add_argument("--gap-ms", type=int, default=700, help="turns mode: quiet after the agent's reply before the next turn")
    p.add_argument("--turn-wait-s", type=float, default=12.0,
                   help="turns mode: deliver the next turn anyway when the last one drew no answer for this long")
    p.add_argument("--max-sim-s", type=float, default=MAX_SIM_S_DEFAULT)
    p.add_argument("--realtime", action="store_true", help="sleep 20 ms per step instead of running as fast as possible")
    p.add_argument("--expect", help="JSON file: {\"turns\": [...], \"min_turns_answered\": N, \"end_reason\": \"...\"} "
                                    "(all keys: check_expectations in replay.py); exit 1 when one fails")
    p.add_argument("--out", help="also write the JSON report to this file (mode 0600)")
    a = p.parse_args(argv)

    from . import config as cfgmod
    try:
        cfg = cfgmod.with_service_opener(cfgmod.load(a.config), cfgmod.service_opener())   # as a call says it
        if a.mode == "turns":
            source = TurnsSource([read_wav_frames(f) for f in turn_files(a.source)], a.gap_ms / 1000, a.turn_wait_s)
        else:
            source = TimelineSource(read_wav_frames(a.source))
        expect = json.loads(Path(a.expect).read_text()) if a.expect else None
        clock = SimClock()
        stt, brain, tts, vad, native = _build_real(cfg, a, clock)
    except (cfgmod.ConfigError, ValueError, OSError, wave.Error, json.JSONDecodeError) as e:
        print(f"voice-replay: {e}", file=sys.stderr)
        return 2
    except ImportError as e:
        print(f"an engine needs a package that is not installed: {e.name}", file=sys.stderr)
        return 2
    except Exception as e:      # an engine that cannot run here (engines.Unavailable)
        print(f"voice-replay: {e}", file=sys.stderr)
        return 2
    # speech to text is always the configured engine, so pace to wall time while it works
    report = replay(cfg, stt, brain, tts, vad, source, native_end_call=native, clock=clock, realtime=a.realtime,
                    pace_real_engines=True, max_sim_s=a.max_sim_s, mode=a.mode)
    text = json.dumps(report, indent=2)
    print(text)
    if a.out:
        import os
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)                       # an existing file keeps its old mode otherwise
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")
    if expect is not None:
        bad = check_expectations(report, expect)
        for b in bad:
            print(f"EXPECTATION FAILED: {b}", file=sys.stderr)
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
