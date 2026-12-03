"""Turn taking: where the caller's turn starts, how long they have been quiet, and when they barge in."""
import collections

from .audio import FRAME_MS


class Tracker:
    """The caller's current turn: its frames, and how many frames of silence follow the last speech.

    A turn starts when 6 of the last 10 frames are voiced and keeps 300 ms from before that. A frame
    counts as speech when it is voiced and at least 3 of the last 10 frames are (one stray voiced frame
    does not reset the silence). `speech_frames` only grows, so the session can ask "has the caller
    spoken since I took this mark?" without events. The frame buffer keeps the last `max_ms`.
    The tracker never decides when a turn is over: that needs the words (session.py).
    """

    def __init__(self, *, onset_voiced=6, window=10, preroll_ms=300, max_ms=30000):
        self.onset_voiced = onset_voiced
        self._max = max_ms // FRAME_MS
        self._pre = collections.deque(maxlen=window + preroll_ms // FRAME_MS)
        self._win = collections.deque(maxlen=window)
        self.reset()

    def reset(self):
        self.active = False
        self.frames = []
        self.flags = []                  # per frame in `frames`: counted as speech (see feed)
        self.trimmed = 0                 # frames dropped from the front past max_ms: frames[i] is the turn's frame
                                         # number trimmed + i, so a position kept as a number survives the trim
        self.silence = 0                 # frames since the last speech frame
        self.speech_frames = 0
        self._pre.clear()
        self._win.clear()

    def begin_with(self, frames, voiced_count):
        """Start a turn from frames already judged (the ones that triggered a barge-in)."""
        self.reset()
        self.active = True
        self.frames = list(frames)
        self.flags = [True] * len(self.frames)
        self.speech_frames = voiced_count

    def squeeze_silence(self, start, keep_frames):
        """Shorten every run of non-speech frames at or after index `start` to its last `keep_frames`. Used
        when the caller resumes after their words were handed over: the wait for the model is not part of
        what they said and must not go to speech to text as seconds of silence."""
        start = max(0, min(start, len(self.frames)))
        frames, flags = self.frames[:start], self.flags[:start]
        i = start
        while i < len(self.frames):
            j = i
            while j < len(self.frames) and not self.flags[j]:
                j += 1
            if j - i > keep_frames:
                i = j - keep_frames
            k = max(j, i + 1)
            frames += self.frames[i:k]
            flags += self.flags[i:k]
            i = k
        self.frames, self.flags = frames, flags

    def feed(self, frame, voiced):
        self._win.append(voiced)
        if not self.active:
            self._pre.append(frame)
            if sum(self._win) >= self.onset_voiced:
                self.active = True
                self.frames = list(self._pre)
                w = list(self._win)
                self.flags = [False] * (len(self.frames) - len(w)) + w
                self.speech_frames = sum(self._win)
                self.silence = 0
            return
        self.frames.append(frame)
        counted = bool(voiced and sum(self._win) >= 3)
        self.flags.append(counted)
        if len(self.frames) > self._max:
            n = len(self.frames) - self._max
            del self.frames[:n]
            del self.flags[:len(self.flags) - self._max]
            self.trimmed += n
        if counted:
            self.speech_frames += 1
            self.silence = 0
        else:
            self.silence += 1


class BargeIn:
    """The caller took the floor while the agent talks: 12 of the last 15 frames (240 of 300 ms) are
    voiced, and at least 300 ms of the reply has been written (the first moments are the agent's own
    echo returning). Returns the window's (frame, voiced) pairs when it triggers."""

    def __init__(self, *, window_ms=300, min_voiced_ms=240, min_played_ms=300):
        self.window = window_ms // FRAME_MS
        self.min_voiced = min_voiced_ms // FRAME_MS
        self.min_played_ms = min_played_ms
        self._win = collections.deque(maxlen=self.window)

    def feed(self, frame, voiced, played_ms):
        self._win.append((frame, voiced))
        if (played_ms >= self.min_played_ms and len(self._win) == self.window
                and sum(v for _, v in self._win) >= self.min_voiced):
            pairs = list(self._win)
            self._win.clear()
            return pairs
        return None
