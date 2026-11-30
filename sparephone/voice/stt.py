"""Speech-to-text adapters. The session sees only SpeechToText / SttStream (interfaces.py).

ThreadedSttStream turns any "audio in, text out" function into a stream: frames are collected, and
`finish()` transcribes the whole utterance on a worker thread. Engines that truly stream can implement
SttStream directly and emit "partial" events; the session ignores partials today.
"""
import threading

from .audio import RATE
from .interfaces import Heard, SttEvent


class ThreadedSttStream:
    def __init__(self, transcribe):
        self._transcribe = transcribe
        self._frames = []
        self._lock = threading.Lock()
        self._events = []
        self._cancelled = threading.Event()
        self.voice_s = None          # the pager sets the seconds of detected voice before finish(); engines may read it

    def feed(self, frame):
        self._frames.append(frame)

    def finish(self):
        threading.Thread(target=self._run, args=(b"".join(self._frames),), daemon=True).start()

    def _run(self, pcm):
        try:
            got = self._transcribe(pcm) or ""
            ev = SttEvent("final", got.text, got.alts, got.unknown, got.stats) if isinstance(got, Heard) else SttEvent("final", got)
        except Exception:
            ev = SttEvent("error")
        if not self._cancelled.is_set():
            with self._lock:
                self._events.append(ev)

    def poll(self):
        with self._lock:
            out, self._events = self._events, []
        return out

    def cancel(self):
        self._cancelled.set()


class ParakeetStt:
    """Local: Parakeet on Apple silicon through the parakeet_mlx package (the demo's engine). The model
    loads once. Audio never touches disk: the samples go to the model from memory, the same two calls
    BaseParakeet.transcribe makes after it loads a file (get_logmel, then generate)."""

    def __init__(self, model="mlx-community/parakeet-tdt-0.6b-v3"):
        from parakeet_mlx import from_pretrained
        self._model = from_pretrained(model)
        self._lock = threading.Lock()          # one transcription at a time; a stale one finishes first

    def open(self):
        return ThreadedSttStream(self._transcribe)

    def _samples(self, pcm):
        """16-bit mono PCM at RATE to float samples in [-1, 1) at the model's rate, in memory (numpy only)."""
        import numpy as np
        x = np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        want = int(self._model.preprocessor_config.sample_rate)
        if want != RATE and len(x):
            n = max(1, round(len(x) * want / RATE))
            x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)
        return x

    def _transcribe(self, pcm):
        import mlx.core as mx
        from parakeet_mlx.audio import get_logmel
        x = self._samples(pcm)
        if len(x) < self._model.preprocessor_config.hop_length:
            return ""                                      # too short to hold one feature frame
        audio = mx.array(x)
        with self._lock:
            mel = get_logmel(audio, self._model.preprocessor_config)
            return (self._model.generate(mel)[0].text or "").strip()
