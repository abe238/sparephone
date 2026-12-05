"""Fakes for the voice agent tests: a clock, the line, the three parts, and a driver. No network, no audio
device, no model. Every delay is virtual time on the clock the session reads."""
from sparephone import opener as _opener
from sparephone.opener import DEFAULT_OPENER
from sparephone.voice import audio
from sparephone.voice.config import from_dict, with_service_opener
from sparephone.voice.interfaces import BrainEvent, SttEvent
from sparephone.voice.session import CallSession

STEP_MS = 20
# The opener the fakes default to: the package default (a test of a configured one passes it to the helpers).
RECORDED_LINE_OPENER = DEFAULT_OPENER


def with_opener(text, opener=RECORDED_LINE_OPENER):
    return _opener.with_opener(text, opener)


def without_opener(text, opener=RECORDED_LINE_OPENER):
    return _opener.without_opener(text, opener)


def starts_with_opener(text, opener=RECORDED_LINE_OPENER):
    return _opener.starts_with_opener(text, opener)


# The opening as said: the owner's opener (opener.py) always comes first.
OPENING = with_opener("Hello, this is a test opening.")


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t


def voiced(span_id):
    """A frame the fake VAD calls speech. The id says which utterance it belongs to."""
    return bytes([span_id]) * audio.FRAME_BYTES


QUIET = bytes(audio.FRAME_BYTES)


class FakeVad:
    def is_speech(self, frame):
        return any(frame)


class FakeLine:
    def __init__(self, clock):
        self.clock = clock
        self.rx = []
        self.writes = []          # (time, frame)
        self.flushes = []
        self.hangups = []
        self.gone = False
        self.detached = False
        self.detach_count = 0

    def read_frames(self):
        out, self.rx = self.rx, []
        return out

    def write(self, frame):
        self.writes.append((self.clock.now(), frame))

    def flush(self):
        self.flushes.append(self.clock.now())

    def hangup(self):
        self.hangups.append(self.clock.now())

    def closed(self):
        return self.gone

    def last_write_time(self):
        return self.writes[-1][0] if self.writes else None


class FakeSttStream:
    def __init__(self, stt):
        self.stt, self.frames, self.ready_at, self.cancelled = stt, [], None, False
        stt.streams.append(self)

    def feed(self, frame):
        self.frames.append(frame)

    def finish(self):
        self.ready_at = self.stt.clock.now() + self.stt.delay_s

    def text(self):
        ids = []
        for f in self.frames:
            if any(f) and f[0] not in ids:
                ids.append(f[0])
        return " ".join(self.stt.texts.get(i, "") for i in ids).strip()

    def poll(self):
        if self.cancelled or self.ready_at is None or self.stt.clock.now() < self.ready_at:
            return []
        if self.stt.fail:
            return [SttEvent("error")]
        self.ready_at = None
        return [SttEvent("final", self.text())]

    def cancel(self):
        self.cancelled = True


class FakeStt:
    """Text is looked up per utterance id found in the frames it was given (see voiced())."""

    def __init__(self, clock, texts, delay_s=0.2):
        self.clock, self.texts, self.delay_s, self.fail = clock, texts, delay_s, False
        self.streams = []

    def open(self):
        return FakeSttStream(self)


class FakeBrainStream:
    def __init__(self, brain, events):
        self.brain, self.pending, self.cancelled = brain, list(events), False
        self.t0 = brain.clock.now()

    def poll(self):
        if self.cancelled:
            return []
        now, out = self.brain.clock.now(), []
        while self.pending and self.t0 + self.pending[0][0] <= now:
            out.append(self.pending.pop(0)[1])
        return out

    def cancel(self):
        self.cancelled = True


class FakeBrain:
    """`script` is a list of (delay_s, BrainEvent) per call, or a function of the call number."""

    def __init__(self, clock, script=None):
        self.clock, self.calls, self.streams = clock, [], []
        self.script = script or (lambda n: say("Okay. Tell me more."))

    def start(self, system, messages):
        self.calls.append((system, messages))
        s = self.script(len(self.calls)) if callable(self.script) else self.script
        st = FakeBrainStream(self, s)
        self.streams.append(st)
        return st


def say(*sentences, delay=0.3, end=False):
    ev = [(delay + 0.05 * i, BrainEvent("text", s + " ")) for i, s in enumerate(sentences)]
    t = delay + 0.05 * len(sentences)
    if end:
        ev.append((t, BrainEvent("end_call")))
    ev.append((t + 0.01, BrainEvent("done")))
    return ev


class FakeTtsStream:
    """Each pushed sentence becomes `ms_per_word` of audio per word after `first_delay_s`; audio of a
    sentence appears whole once it is synthesized. Tagged bytes (the sentence number) identify what was spoken."""

    def __init__(self, tts):
        self.tts, self.q, self.buf, self.sentence_bytes = tts, [], bytearray(), []
        self.finished, self.cancelled, self.failed = False, False, False
        self.pushed = []
        tts.streams.append(self)

    def push(self, text):
        # the session pushes the opener as its own first sentence (its end is the recording gate). `spoken` keeps one
        # entry per line said, as the older tests read it: the opener and the rest of its line are one entry there
        op = self.tts.opener
        if (self.tts.join_opener and self.pushed == [op] and self.tts.spoken and self.tts.spoken[-1] == op):
            self.tts.spoken[-1] = with_opener(text, op)
        else:
            self.tts.spoken.append(text)
        self.pushed.append(text)
        self.q.append((self.tts.clock.now() + self.tts.first_delay_s, text))

    def finish(self):
        self.finished = True

    def _synth(self):
        now = self.tts.clock.now()
        while self.q and self.q[0][0] <= now and not self.failed and not self.tts.stall:
            _, text = self.q.pop(0)
            n = max(1, len(text.split())) * self.tts.ms_per_word
            if text == self.tts.opener and not self.tts.opener_full:
                # the opener (opener.py) costs no time ahead of the rest of its line and one word alone, so the
                # timelines the older tests pin hold; opener_full=True gives it its real length (the opener's tests)
                n = 0 if len(self.pushed) > 1 and self.tts.join_opener else self.tts.ms_per_word
            if self.tts.fail_after is not None and len(self.sentence_bytes) >= self.tts.fail_after:
                self.failed = True
                return
            nbytes = audio.BYTES_PER_S * n // 1000 // 2 * 2
            self.buf += bytes([200]) * nbytes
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
    def __init__(self, clock, first_delay_s=0.15, ms_per_word=300):
        self.clock, self.first_delay_s, self.ms_per_word = clock, first_delay_s, ms_per_word
        self.streams, self.spoken, self.fail_after, self.open_raises = [], [], None, False
        self.stall = False        # accept text, produce nothing, never fail: an engine that hangs
        self.opener_full = False  # the opener at its real word count (see FakeTtsStream._synth)
        self.opener = RECORDED_LINE_OPENER   # the session's (Sim sets it from cfg.opener)
        # the session's split line (_say): `spoken` has the opener and the rest of its line as one entry, and the opener
        # costs no time ahead of the rest. False (the pager, whose intro is sentence by sentence): one word, apart
        self.join_opener = True

    def open(self):
        if self.open_raises:
            raise RuntimeError("no engine")
        return FakeTtsStream(self)


CFG = dict(owner_name="Pat Example", callback_number="five five five, zero one zero zero", opening=OPENING)


class Sim:
    """Builds a session on fakes and runs it in 20 ms steps. `speak(start_ms, end_ms, id)` schedules caller speech."""

    def __init__(self, texts=None, brain=None, stt_delay=0.2, tts=None, native=True, brief=None, **cfg):
        self.clock = FakeClock()
        self.t0 = self.clock.now()
        self.line = FakeLine(self.clock)
        self.stt = FakeStt(self.clock, texts or {1: "I would like to book a table for two."}, stt_delay)
        self.brain = FakeBrain(self.clock, brain)
        self.tts = tts or FakeTts(self.clock)
        opener = cfg.pop("opener", None)
        self.cfg = from_dict(dict(CFG, **cfg))
        if opener is not None:            # the service config's opener (config.with_service_opener), as a client sets it
            self.cfg = with_service_opener(self.cfg, opener)
        self.tts.opener = self.cfg.opener
        self.session = CallSession(line=self.line, stt=self.stt, brain=self.brain, tts=self.tts, vad=FakeVad(),
                                   cfg=self.cfg, clock=self.clock, native_end_call=native,
                                   **({} if brief is None else {"brief": brief}))
        self.spans = []
        self.ms = 0

    def speak(self, start_ms, end_ms, span_id=1):
        self.spans.append((start_ms, end_ms, span_id))

    def run(self, until_ms):
        while self.ms < until_ms and self.session.state.value != "ended":
            self.ms += STEP_MS
            self.clock.t = self.t0 + self.ms / 1000
            sid = next((i for a, b, i in self.spans if a <= self.ms < b), 0)
            self.line.rx.append(voiced(sid) if sid else QUIET)
            self.session.step()

    def start(self):
        self.session.start()

    def rel(self, t):
        return int(round((t - self.t0) * 1000))

    @property
    def state(self):
        return self.session.state.value

    def first_write_ms(self):
        return self.rel(self.line.writes[0][0]) if self.line.writes else None

    def spoken_frames(self):
        return len(self.line.writes)
