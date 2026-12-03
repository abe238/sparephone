"""A voicemail beep: one pitch near 1 kHz held for 300 ms, found with the Goertzel algorithm (stdlib only).
Used by talk --listen-only (listen.py) and by a briefed call waiting to leave its voicemail message (session.py)."""
import array
import math
import operator

from .audio import FRAME_MS, RATE


class BeepDetector:
    """A tone of one pitch near 1 kHz (850 to 1400 Hz) held for 300 ms: Goertzel power at each pitch per 20 ms frame,
    a frame is tone when one pitch holds at least TONE_SHARE of the frame's energy and the frame is not quiet.
    Ceiling: hold music with a held note in that band reads as a beep too; a beep outside the band is missed."""
    FREQS = (850, 1000, 1200, 1400)
    TONE_SHARE, MIN_RMS, HOLD_FRAMES = 0.5, 300, 300 // FRAME_MS

    def __init__(self):
        self.beeps, self._run, self._freq, self._start, self._done = [], 0, None, 0.0, False
        self._coef = [2 * math.cos(2 * math.pi * f / RATE) for f in self.FREQS]

    def _tone(self, frame):
        x = array.array("h", frame)
        n = len(x)
        energy = sum(v * v for v in x)
        if n == 0 or energy < self.MIN_RMS ** 2 * n:
            return None
        best, share = None, 0.0
        for f, c in zip(self.FREQS, self._coef):
            s1 = s2 = 0.0
            for v in x:
                s1, s2 = v + c * s1 - s2, s1
            power = s1 * s1 + s2 * s2 - c * s1 * s2
            frac = 2 * power / (n * energy)
            if frac > share:
                best, share = f, frac
        return best if share >= self.TONE_SHARE else None

    def feed(self, frame, t):
        f = self._tone(frame)
        if f is None or f != self._freq:
            self._run, self._freq, self._start, self._done = (1, f, t, False) if f else (0, None, 0.0, False)
            return
        self._run += 1
        if self._run >= self.HOLD_FRAMES and not self._done:
            self._done = True
            self.beeps.append({"at_s": round(self._start, 2), "hz": f})


class ToneGate:
    """Call-progress tones that are not a person: North American ringback (440 Hz + 480 Hz together, about 2 s on and
    4 s off), dial tone (350 + 440) and busy (480 + 620), and a steady single pure tone at one of those pitches. A real
    call (Gravity, 2026-12-01): after a screen key the transfer rang in-band while the call stayed active, the ear made
    garbled turns of the ringing, and the agent spoke into it.

    `feed(frame)` returns True when the frame is part of such a tone; session.py then hands the rest of the call
    silence in its place (never a turn, never audio for the ear). Each frame is judged on the last WINDOW_FRAMES frames
    (80 ms: 12.5 Hz bins, so 440 and 480 come apart; one 20 ms frame cannot tell them from a 460 Hz hum), by the share of
    the window's energy at each pitch (dot products with precomputed tables, C speed: about 0.2 ms a frame). A pair:
    both pitches hold at least PAIR_EACH and together at least PAIR_SHARE. A voice cannot do that: it would need a
    harmonic at both 440 and 480, a pitch of 40 Hz or less. A single pitch: at least SINGLE_SHARE, held longer
    (SINGLE_RUN), since a held sung note can come close. A tone counts from its RUN-th frame on: its first 60 ms (or
    200 ms) pass as audio, too short to be a turn (min_speech_ms).
    Ceiling: only these pitches; hold music with a held note exactly at one of them is muted while it holds."""
    WINDOW_FRAMES = 4
    FREQS = (350, 440, 480, 620)
    PAIRS = ((440, 480), (350, 440), (480, 620))
    PAIR_EACH, PAIR_SHARE, SINGLE_SHARE = 0.08, 0.6, 0.9
    RUN, SINGLE_RUN = 3, 10
    MIN_RMS = 200

    def __init__(self):
        n = self.WINDOW_FRAMES * FRAME_MS * RATE // 1000
        self._n = n
        self._tabs = {f: (array.array("d", (math.cos(2 * math.pi * f * i / RATE) for i in range(n))),
                          array.array("d", (math.sin(2 * math.pi * f * i / RATE) for i in range(n)))) for f in self.FREQS}
        self._win = array.array("d")
        self._pair_run = self._single_run = 0
        self.tone_frames = 0                     # frames judged a tone on this call (counts only)

    def _shares(self):
        x = self._win
        energy = sum(map(operator.mul, x, x))
        if energy < self.MIN_RMS ** 2 * len(x):
            return None
        out = {}
        for f, (c, s) in self._tabs.items():
            re_, im = sum(map(operator.mul, x, c)), sum(map(operator.mul, x, s))
            out[f] = 2 * (re_ * re_ + im * im) / (len(x) * energy)
        return out

    def feed(self, frame):
        a = array.array("h", frame[:len(frame) // 2 * 2])
        self._win.extend(float(v) for v in a)
        if len(self._win) > self._n:
            del self._win[:len(self._win) - self._n]
        sh = self._shares() if len(self._win) == self._n else None
        pair = sh is not None and any(sh[a_] >= self.PAIR_EACH and sh[b] >= self.PAIR_EACH and sh[a_] + sh[b] >= self.PAIR_SHARE
                                      for a_, b in self.PAIRS)
        single = sh is not None and max(sh.values()) >= self.SINGLE_SHARE
        self._pair_run = self._pair_run + 1 if pair else 0
        self._single_run = self._single_run + 1 if single else 0
        tone = self._pair_run >= self.RUN or self._single_run >= self.SINGLE_RUN
        self.tone_frames += tone
        return tone
