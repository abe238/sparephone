"""CallSession: the one object that owns a call's conversation and the only code that touches its audio.

Driven by `step()`, once per 20 ms, from one thread. Everything it calls is non-blocking, and time comes
from an injected clock, so tests run whole calls in microseconds with fakes. The states and every
transition are in the code.

Rules the code enforces, whatever the model or the caller says:
- the opening sentence is spoken by code, before the model is ever called, and cannot be interrupted;
- the caller's words reach the model only as sanitized user messages, never in the system prompt;
- the model's one power is the end_call signal, honored only after its reply was fully spoken;
- no caller or model text is ever written to a log line (the transcript file is a separate, opt-in sink).
"""
import enum
import logging
import os
import statistics
from dataclasses import dataclass, field

from .audio import BYTES_PER_S, FRAME_BYTES, FRAME_MS, FRAME_S, pcm_ms
from .config import system_prompt
from .text import INTERRUPT_MARK, SentenceSplitter, looks_unfinished, sanitize_transcript, scrub_numbers, \
    spoken_estimate
from .turns import BargeIn, Tracker

log = logging.getLogger("sparephone.voice")

CALL_START = "[The call has just connected.]"     # code-written first user turn: chat APIs start with the user
# The model is told the opening happened, not what it said: the sentence holds the owner's callback number,
# and the model needs neither the number nor the wording.
OPENING_NOTE = ("[Already spoken by the system, do not repeat: you introduced yourself as an AI assistant "
                "calling for the owner, said the call may be recorded or transcribed, gave a number to reach "
                "the owner, and asked whether to continue.]")
SERVICE_PREBUFFER_MS = 150                         # the service holds this much before a burst starts to sound
CONTINUE_FRAMES = 6                                # speech frames that count as "the caller is talking again"


class State(enum.Enum):
    LISTENING = "listening"        # the floor is open; waiting for, or hearing, the caller
    THINKING = "thinking"          # a turn was handed over; nothing has been spoken yet
    SPEAKING = "speaking"          # agent audio is going into the call
    INTERRUPTED = "interrupted"    # the caller took the floor from the agent; their turn is in progress
    ENDING = "ending"              # the last words are out; waiting for them to play, then hang up
    ENDED = "ended"


@dataclass
class TurnMetrics:
    """Per reply, in milliseconds. `first_word_ms` is from the caller's last speech frame to the first
    agent frame written to the line: it does not include the service's cushion or the phone link."""
    index: int
    endpoint_ms: int = 0                 # quiet waited before the words went to speech to text (the rest of
                                         # the quiet before the commit is stt_ms, or a wait for an unfinished sentence)
    stt_ms: int = 0
    brain_first_text_ms: int = None      # commit to the first model fragment
    tts_first_audio_ms: int = None       # first sentence pushed to the first audio ready
    first_word_ms: int = None
    outcome: str = "pending"             # spoken | interrupted | joined | failed:<why> | tts_failed
    _t: dict = field(default_factory=dict, repr=False)


class _Speech:
    """One thing being said: the opening, a code-owned line, or a model reply."""

    def __init__(self, kind, now, *, interruptible, then, cfg, brain=None, tts=None):
        self.kind, self.interruptible, self.then = kind, interruptible, then   # then: "listen" | "end"
        self.brain, self.tts = brain, tts
        self.splitter = SentenceSplitter(cfg.max_reply_words)
        self.sentences = []
        self.brain_done = brain is None
        self.end_after = False
        self.last_event = now
        self.tts_t = now                    # last sign of life from text to speech (a push or audio)
        self.buf = bytearray()
        self.written = 0
        self.frames_out = 0
        self.base = 0
        self.anchor = None
        self.started = False
        self.barge = BargeIn()


class TranscriptFile:
    """Opt-in record of the words (settings: transcript_file). Phone-number-like digits are scrubbed;
    the opening is recorded as a marker, not its text (it contains the owner's callback number)."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(self.fd, 0o600)          # an older, wider file is tightened too

    def add(self, role, text):
        os.write(self.fd, f"{role}: {scrub_numbers(text)}\n".encode())

    def close(self):
        os.close(self.fd)


class CallSession:
    def __init__(self, *, line, stt, brain, tts, vad, cfg, clock, native_end_call=True, transcript=None, dbg=None):
        self.dbg = dbg                      # debuglog.DebugCall or None (debug mode is the owner's explicit switch)
        self.line, self.stt_engine, self.brain, self.tts, self.vad = line, stt, brain, tts, vad
        self.cfg, self.clock, self.transcript = cfg, clock, transcript
        self.system = system_prompt(cfg, native_end_call)
        self.state = State.LISTENING
        self.end_reason = None
        self.history = [{"role": "user", "content": CALL_START}]
        self.turns = []                     # TurnMetrics, one per committed reply
        self.tracker = Tracker()
        self.sp = None
        self.stt = None                     # the open SttStream for the current turn, if any
        self.stt_text = None
        self.stt_t = 0.0
        self.mark = 0                       # tracker.speech_frames when the turn was last handed over
        self.pending_user = ""
        self.turn = None
        self.fail_count = 0
        self.prompts = 0
        self.closing = False
        self.hangup_at = 0.0
        self.t0 = clock.now()
        self.last_activity = self.t0
        self._lead_frames = max(0, cfg.lead_ms // FRAME_MS)
        self._was_detached = False
        self._opening_done = False
        self._quiet_until_speech = False    # after a reattach: say nothing until the far side speaks

    # ---- logging: numbers and fixed words only; never caller or model text ----
    def _d(self, kind, **fields):
        if self.dbg is not None:
            self.dbg.record(kind, state=self.state.value, **fields)

    def _log(self, event, **nums):
        extra = " ".join(f"{k}={v}" for k, v in nums.items() if isinstance(v, (int, float, bool)))
        log.info("voice %s state=%s %s", event, self.state.value, extra)

    # ---- public ----
    def start(self):
        """Speak the opening sentence. Code, not the model: the model is not called until it is done."""
        self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")

    def step(self):
        if self.state is State.ENDED:
            return
        now = self.clock.now()
        if self.line.closed():
            self._finish("far_end", hangup=True)
            return
        if getattr(self.line, "detached", False):
            self._while_detached(now)
            return
        if self._was_detached:
            self._reattached(now)
        frames = self.line.read_frames()
        if self.dbg is not None:
            for f in frames:
                self.dbg.audio("rx", f)
        if self.state is State.ENDING:
            if now >= self.hangup_at:
                self._finish(self.end_reason, hangup=True)
            return
        for frame in frames:
            self._rx(frame, now)
            if self.state is State.ENDED:
                return
        self._poll_stt(now)
        self._poll_speech(now)
        self._write_audio(now)
        self._timers(now)

    # ---- the service stopped our audio (a person's call holds ours) ----
    def _while_detached(self, now):
        """Nothing is said or sent, nothing is kept from before the gap. Whatever the line still hands over is dropped."""
        self.line.read_frames()
        if self._was_detached or self.state in (State.ENDING, State.ENDED):
            return
        self._was_detached = True
        sp = self.sp
        if self.turn and self.turn.outcome == "pending":
            self.turn.outcome = "failed:detached"
        if sp is not None and sp.started and sp.kind == "reply":
            self._remember("assistant", f"{self._heard(sp)} {INTERRUPT_MARK}".strip())
        self._cancel_speech()
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.pending_user = None, None, ""
        self.tracker.reset()
        self.line.flush()                    # pending speech must not play when the audio comes back
        self.state = State.LISTENING
        self._log("detached")

    def _reattached(self, now):
        self._was_detached = False
        self.tracker.reset()
        self.last_activity, self.prompts = now, 0
        self._quiet_until_speech = True
        if not self._opening_done:           # the notice was cut off before it finished: no call without it
            self.start()
        self._log("reattached")

    # ---- the caller's audio ----
    def _rx(self, frame, now):
        voiced = self.vad.is_speech(frame)
        sp = self.sp
        if self.state is State.SPEAKING and sp.interruptible:
            # writes run lead_ms ahead of real time: count what has really played
            pairs = sp.barge.feed(frame, voiced, max(0, pcm_ms(sp.written) - self.cfg.lead_ms))
            if pairs:
                self._barge_in(pairs, now)
            return
        t = self.tracker
        before = t.speech_frames
        t.feed(frame, voiced)
        if t.speech_frames != before:
            self.last_activity, self.prompts = now, 0
            self._quiet_until_speech = False
        if self.state is State.THINKING and t.speech_frames - self.mark >= CONTINUE_FRAMES:
            self._continue_turn(now)

    def _barge_in(self, pairs, now):
        sp = self.sp
        heard = self._heard(sp)
        self._cancel_speech()
        self.line.flush()
        self._remember("assistant", f"{heard} {INTERRUPT_MARK}".strip())
        if self.turn and sp.kind == "reply":
            self.turn.outcome = "interrupted"
        self.tracker.begin_with([f for f, _ in pairs], sum(v for _, v in pairs))
        self.stt, self.stt_text, self.pending_user = None, None, ""
        self.last_activity, self.prompts = now, 0
        self.state = State.INTERRUPTED
        self._log("barge_in", played_ms=pcm_ms(sp.written))
        self._d("interrupt", played_ms=pcm_ms(sp.written))

    def _continue_turn(self, now):
        """The caller kept talking after their words were handed over and before any reply was heard:
        drop the pending reply and treat old and new speech as one turn (the audio is re-transcribed whole)."""
        self._cancel_speech()
        if self.turn:
            self.turn.outcome = "joined"
        self.stt, self.stt_text, self.pending_user = None, None, ""
        self.state = State.LISTENING
        self._log("joined_turn")

    # ---- speech to text and end of turn ----
    def _poll_stt(self, now):
        if self.state not in (State.LISTENING, State.INTERRUPTED):
            return
        tr, cfg = self.tracker, self.cfg
        if not tr.active:
            return
        if self.stt is not None:
            if tr.speech_frames - self.mark >= 3:         # the caller resumed: the result is stale
                self.stt.cancel()
                self.stt, self.stt_text = None, None
            else:
                for ev in self.stt.poll():
                    if ev.kind == "final":
                        self.stt_text = sanitize_transcript(ev.text)
                    elif ev.kind == "error":
                        self._reply_failed("stt", now)
                        return
                if self.stt_text is None and now - self.stt_t > cfg.stt_timeout_s:
                    self._reply_failed("stt_slow", now)
                    return
        elif tr.silence >= cfg.end_silence_frames:
            if tr.speech_frames * FRAME_MS < cfg.min_speech_ms:     # a click or a cough, not a turn
                tr.reset()
                self.state = State.LISTENING
                return
            try:
                self.stt = self.stt_engine.open()
                for f in tr.frames:
                    self.stt.feed(f)
                self.stt.finish()
            except Exception as e:
                self.stt = None
                self._log("stt_open_failed")
                log.debug("stt open failed: %s", type(e).__name__)
                self._reply_failed("stt", now)
                return
            self.mark, self.stt_t = tr.speech_frames, now
        if self.stt_text is None:
            return
        text = self.stt_text
        self._d("heard", text=text, words=len(text.split()), silence_frames=tr.silence, speech_frames=tr.speech_frames)
        if not text:                                         # heard nothing usable
            self.stt, self.stt_text = None, None
            tr.reset()
            self.state = State.LISTENING
        elif looks_unfinished(text) and tr.silence < cfg.max_end_silence_frames:
            return                                           # keep listening: the sentence is not finished
        else:
            self._commit(text, now)

    def _commit(self, text, now):
        tr = self.tracker
        n = len(self.turns) + 1
        stt_ms = round((now - self.stt_t) * 1000)
        self.turn = TurnMetrics(n, endpoint_ms=max(0, tr.silence * FRAME_MS - stt_ms), stt_ms=stt_ms)
        self.turn._t = {"commit": now, "voice_end": now - tr.silence * FRAME_S}
        self.turns.append(self.turn)
        self.pending_user = text
        self.stt, self.stt_text = None, None
        self.mark = tr.speech_frames
        messages = self.history + [{"role": "user", "content": text}]
        self._d("brain_in", turns=len(messages), user=text, system_chars=len(self.system))
        try:
            stream = self.brain.start(self.system, [dict(m) for m in messages])
        except Exception as e:
            log.debug("brain start failed: %s", type(e).__name__)
            self._reply_failed("brain", now)
            return
        self.sp = _Speech("reply", now, interruptible=True, then="listen", cfg=self.cfg, brain=stream)
        self.state = State.THINKING
        self._log("commit", endpoint_ms=self.turn.endpoint_ms, stt_ms=self.turn.stt_ms)

    # ---- the model's reply ----
    def _poll_speech(self, now):
        sp = self.sp
        if sp is None:
            return
        if sp.brain is not None and not sp.brain_done:
            for ev in sp.brain.poll():
                sp.last_event = now
                if ev.kind == "text":
                    for s in sp.splitter.feed(ev.text):
                        self._queue(sp, s, now)
                    if sp.splitter.done:
                        self._brain_done(sp, now)
                elif ev.kind == "end_call":
                    sp.end_after = True
                elif ev.kind == "done":
                    self._brain_done(sp, now)
                elif ev.kind == "failed":
                    if sp.sentences or sp.splitter.pending:
                        self._brain_done(sp, now)            # speak what arrived, then carry on
                    else:
                        self._reply_failed("brain", now)
                if self.sp is not sp or sp.brain_done:
                    break
            if self.sp is sp and not sp.brain_done and now - sp.last_event > self.cfg.brain_timeout_s:
                if sp.sentences or sp.splitter.pending:
                    self._brain_done(sp, now)
                else:
                    self._reply_failed("brain_slow", now)
        sp = self.sp
        if sp is not None and sp.tts is not None and (sp.tts.failed or self._tts_stalled(sp, now)):
            self._tts_failed(now)

    def _tts_stalled(self, sp, now):
        """Text to speech took text and went quiet without failing. Counts only while this code is waiting on
        it: before the first audio, or after the model finished (a slow model mid-reply is brain_timeout_s)."""
        if sp.buf or sp.tts.done or not (sp.brain_done or not sp.started):
            return False
        return now - sp.tts_t > self.cfg.tts_timeout_s

    def _queue(self, sp, sentence, now):
        try:
            if sp.tts is None:
                sp.tts = self.tts.open()
            sp.tts.push(sentence)
        except Exception as e:
            log.debug("tts failed: %s", type(e).__name__)
            sp.tts = sp.tts or _DeadTts()
            sp.tts.failed = True
        sp.tts_t = now
        sp.sentences.append(sentence)
        self._d("said", text=sentence, source="brain")
        if self.turn and sp.kind == "reply" and len(sp.sentences) == 1:
            self.turn.brain_first_text_ms = round((now - self.turn._t["commit"]) * 1000)
            self.turn._t["first_sentence"] = now

    def _brain_done(self, sp, now):
        if sp.brain_done:
            return
        if not sp.splitter.done:
            for s in sp.splitter.finish():
                self._queue(sp, s, now)
        sp.brain_done = True
        sp.brain.cancel()                    # a no-op for a stream that ended on its own
        if sp.tts is not None:
            sp.tts.finish()
        elif sp.end_after:
            self._to_ending(now, 0, "model_end_call")
        else:
            self._reply_failed("brain_empty", now)

    # ---- agent audio out ----
    def _write_audio(self, now):
        sp = self.sp
        if sp is None or sp.tts is None or self.state in (State.ENDING, State.ENDED):
            return
        while True:
            data = sp.tts.read(FRAME_BYTES * 50)
            if not data:
                break
            sp.buf += data
            sp.tts_t = now
        if sp.anchor is None:
            if not sp.buf:
                self._maybe_finished(sp, now)
                return
            sp.anchor, sp.base = now, sp.frames_out
        due = sp.base + int((now - sp.anchor) / FRAME_S + 1e-9) + self._lead_frames
        while sp.frames_out < due:
            if len(sp.buf) >= FRAME_BYTES:
                frame = bytes(sp.buf[:FRAME_BYTES])
                del sp.buf[:FRAME_BYTES]
            elif sp.buf and sp.tts.done:
                frame = bytes(sp.buf).ljust(FRAME_BYTES, b"\0")
                sp.buf.clear()
            else:
                sp.anchor = None             # ran dry: the next audio starts a fresh burst, no catch-up
                break
            self._send(sp, frame, now)
        self._maybe_finished(sp, now)

    def _send(self, sp, frame, now):
        self.line.write(frame)
        if self.dbg is not None:
            self.dbg.audio("tx", frame)
        sp.written += len(frame)
        sp.frames_out += 1
        if sp.started:
            return
        sp.started = True
        if sp.kind == "reply":
            self.state = State.SPEAKING
            self._remember("user", self.pending_user)
            t = self.turn
            t.first_word_ms = round((now - t._t["voice_end"]) * 1000)
            if "first_sentence" in t._t:
                t.tts_first_audio_ms = round((now - t._t["first_sentence"]) * 1000)
            self._log("first_word", first_word_ms=t.first_word_ms)

    def _maybe_finished(self, sp, now):
        if self.sp is not sp or not (sp.brain_done and sp.tts.done and not sp.buf):
            return
        self.sp = None
        full = " ".join(sp.sentences)
        if sp.kind == "reply":
            self.fail_count = 0
            self.turn.outcome = "spoken"
        if sp.kind == "opening":
            self._opening_done = True
            self._remember("assistant", OPENING_NOTE, record=False)
            self._record("agent", "[opening sentence]")
        else:
            self._remember("assistant", full)
            self.tracker.reset()
        self.last_activity = now
        if sp.end_after or sp.then == "end":
            self._to_ending(now, self.cfg.drain_ms, sp.end_after and "model_end_call" or self.end_reason or "goodbye")
        else:
            self.state = State.LISTENING

    def _tts_failed(self, now):
        sp = self.sp
        if sp.kind == "opening":                 # the notice could not be given: no call without it
            self._cancel_speech()
            self._to_ending(now, 0, "opening_failed")
            return
        heard = self._heard(sp) if sp.started else ""
        self._cancel_speech()
        self.line.flush()
        if sp.started:
            self._remember("assistant", f"{heard} {INTERRUPT_MARK}".strip())
        if self.turn and sp.kind == "reply":
            self.turn.outcome = "tts_failed"
        self.fail_count += 1
        self.tracker.reset()
        self._log("tts_failed", failures=self.fail_count)
        if self.fail_count >= 2 or sp.then == "end" or sp.end_after:
            self._to_ending(now, 0, self.end_reason or ("model_end_call" if sp.end_after else "failures"))
        else:
            self.state = State.LISTENING

    def _reply_failed(self, why, now):
        """Nothing usable came back (no words, no model, too slow): say so once, then try again; the second
        failure in a row ends the call politely."""
        self._cancel_speech()
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.pending_user = None, None, ""
        if self.turn and self.turn.outcome == "pending":
            self.turn.outcome = f"failed:{why}"
        self.fail_count += 1
        self.tracker.reset()
        self._log("reply_failed", failures=self.fail_count)
        if self.fail_count >= 2:
            self.end_reason = "failures"
            self._say(self.cfg.goodbye_line, kind="fixed", interruptible=False, then="end")
        else:
            self._say(self.cfg.retry_line, kind="fixed", interruptible=True, then="listen")

    # ---- helpers ----
    def _say(self, text, *, kind, interruptible, then):
        now = self.clock.now()
        try:
            tts = self.tts.open()
            tts.push(text)
            tts.finish()
        except Exception as e:
            log.debug("tts open failed: %s", type(e).__name__)
            self._to_ending(now, 0, "opening_failed" if kind == "opening" else (self.end_reason or "failures"))
            return
        self._d("said", text=text, source=kind)
        sp = _Speech(kind, now, interruptible=interruptible, then=then, cfg=self.cfg, tts=tts)
        sp.sentences = [text]
        self.sp = sp
        self.state = State.SPEAKING

    def _heard(self, sp):
        """What the caller plausibly heard, for the transcript mark and the interrupt cut. "Written minus lead"
        runs ahead of the truth: the service prebuffers about 0.15 s before the first sound of a burst, so
        that much of the written-minus-lead figure has not played yet. We subtract it (conservative: less
        counts as heard, never more). The other error goes the same safe way and is left uncounted: up to
        0.30 s already in the player's pipe still plays after audio_flush, which only means the caller
        heard a little more than the mark says."""
        lead = (self.cfg.lead_ms + SERVICE_PREBUFFER_MS) * BYTES_PER_S // 1000
        return spoken_estimate(sp.sentences, sp.tts.sentence_bytes, max(0, sp.written - lead))

    def stats(self):
        """Numbers about the call that are not per-turn: audio the line discarded because the reader stalled,
        and the speech engine's time to first audio per sentence (median and worst, in milliseconds)."""
        ttfa = sorted(getattr(getattr(self, "tts", None), "first_audio_ms", None) or [])
        return {"stale_audio_dropped_ms": getattr(self.line, "stale_dropped_ms", 0),
                "stale_audio_events": getattr(self.line, "stale_events", 0),
                "detaches": getattr(self.line, "detach_count", 0),
                "tts_sentences": len(ttfa),
                "tts_first_audio_ms_median": round(statistics.median(ttfa)) if ttfa else 0,
                "tts_first_audio_ms_max": ttfa[-1] if ttfa else 0}

    def _cancel_speech(self):
        sp, self.sp = self.sp, None
        if sp is None:
            return
        if sp.tts is not None:
            sp.tts.cancel()
        if sp.brain is not None:
            sp.brain.cancel()

    def _remember(self, role, text, record=True):
        """Add to what the model sees. Same-role neighbors merge, so the roles always alternate."""
        text = text or ("[no speech]" if role == "assistant" else "")
        if not text:
            return
        if self.history and self.history[-1]["role"] == role:
            self.history[-1]["content"] += " " + text
        else:
            self.history.append({"role": role, "content": text})
        if record:
            self._record("agent" if role == "assistant" else "caller", text)

    def _record(self, who, text):
        if self.transcript:
            self.transcript.add(who, text)

    def _to_ending(self, now, drain_ms, reason):
        self._d("ending", reason=reason)
        self.end_reason = reason
        self.hangup_at = now + drain_ms / 1000
        self.state = State.ENDING
        self._log("ending", drain_ms=drain_ms)

    def _finish(self, reason, hangup):
        self._cancel_speech()
        if self.stt is not None:
            self.stt.cancel()
        if hangup:
            try:
                self.line.hangup()
            except Exception as e:
                log.debug("hangup failed: %s", type(e).__name__)
        self.end_reason = reason
        self.state = State.ENDED
        self._log("ended")

    def _timers(self, now):
        if self.state in (State.ENDING, State.ENDED):
            return
        cfg = self.cfg
        if now - self.t0 > cfg.max_call_s and not self.closing:
            self.closing = True
            self._cancel_speech()
            self.end_reason = "max_call"
            self._say(cfg.goodbye_line, kind="fixed", interruptible=False, then="end")
            return
        if (self.state is State.LISTENING and self.sp is None and not self.tracker.active and not self.closing
                and not self._quiet_until_speech):
            idle = now - self.last_activity
            if self.prompts and idle >= cfg.silence_hangup_s - cfg.silence_prompt_s:
                self.closing = True
                self.end_reason = "silence"
                self._say(cfg.goodbye_line, kind="fixed", interruptible=False, then="end")
            elif not self.prompts and idle >= cfg.silence_prompt_s:
                self.prompts = 1
                self._say(cfg.still_there_line, kind="fixed", interruptible=True, then="listen")


class _DeadTts:
    """Stands in when a TTS stream could not even be opened: reports failure, produces nothing."""
    failed = True
    done = False
    sentence_bytes = []

    def push(self, text): pass
    def finish(self): pass
    def read(self, n): return b""
    def cancel(self): pass
