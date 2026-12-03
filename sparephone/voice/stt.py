"""Speech-to-text adapters. The session sees only SpeechToText / SttStream (interfaces.py).

ThreadedSttStream turns any "audio in, text out" function into a stream: frames are collected, and
`finish()` transcribes the whole utterance on a worker thread. Engines that truly stream can implement
SttStream directly and emit "partial" events; the session ignores partials today.
"""
import logging
import queue
import threading
import time

from .audio import RATE
from .interfaces import Heard, SttEvent

log = logging.getLogger(__name__)

# Keep-warm (ParakeetStt). Measured on a Mac: a 5 s utterance takes 0.2 s warm, 1.3 s after about 45 s idle, and 4 to 8 s
# when a local model has woken up on the same GPU. A 0.3 s silent job every WARM_IDLE_S while a call is up keeps it warm.
WARM_IDLE_S = 4.0
WARM_TICK_S = 1.0
WARM_CLIP_S = 0.3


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
        except Exception as e:
            ev = SttEvent("error", why=type(e).__name__)      # the type name only: never words, for the debug log
        if not self._cancelled.is_set():
            with self._lock:
                self._events.append(ev)

    def poll(self):
        with self._lock:
            out, self._events = self._events, []
        return out

    def cancel(self):
        self._cancelled.set()


class OwnThread:
    """One long-lived daemon thread that runs jobs one at a time; `run(fn)` waits on the caller's thread and
    returns fn's result or raises fn's exception. MLX ties a model's streams to the thread that loaded it (newer
    versions raise "There is no Stream(cpu, 1) in current thread" from any other), so the model is loaded and used
    here and nowhere else. Ceiling: one job at a time, which is also the one-transcription-at-a-time rule."""

    def __init__(self):
        self._jobs = queue.Queue()
        self._lock = threading.Lock()
        self._pending = 0                                  # jobs queued or running
        self._ident = None                                 # the worker's thread id
        threading.Thread(target=self._loop, daemon=True).start()

    def busy(self):
        with self._lock:
            return self._pending > 0

    def _loop(self):
        self._ident = threading.get_ident()
        while True:
            fn, box, done = self._jobs.get()
            try:
                box.append((True, fn()))
            except BaseException as e:
                box.append((False, e))
            with self._lock:
                self._pending -= 1
            done.set()

    def run(self, fn, timeout=None):
        """fn's result. With `timeout` (seconds), TimeoutError when fn has not finished by then; fn cannot be stopped,
        so it still runs to its end on the worker and the next job waits behind it."""
        if threading.get_ident() == self._ident:           # called from a job on the worker itself: waiting would deadlock
            return fn()
        box, done = [], threading.Event()
        with self._lock:
            self._pending += 1
        self._jobs.put((fn, box, done))
        if not done.wait(timeout):
            raise TimeoutError()
        ok, value = box[0]
        if ok:
            return value
        raise value


class ParakeetStt:
    """Local: Parakeet on Apple silicon through the parakeet_mlx package (the demo's engine). The model
    loads once, on the engine's one worker thread, and every transcription runs there too. Audio never touches disk: the samples go to the model from memory, the same two calls
    BaseParakeet.transcribe makes after it loads a file (get_logmel, then generate)."""

    def __init__(self, model="mlx-community/parakeet-tdt-0.6b-v3"):
        self._worker = OwnThread()                         # a failed load raises here, in the caller's thread
        self._model = self._worker.run(lambda: self._load(model))
        self._init_warm()

    def _init_warm(self):
        self._warm_lock = threading.Lock()
        self._warm_stop = None                             # the running keep-warm thread's stop flag; None when no call is up
        self._last_used = time.monotonic()

    @staticmethod
    def _load(model):
        from parakeet_mlx import from_pretrained
        return from_pretrained(model)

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
        """Callable from any thread; the work happens on the worker, one utterance at a time (a stale one finishes first)."""
        def job():
            try:
                return self._run_model(pcm)
            finally:
                self._last_used = time.monotonic()         # idle is measured from the end of the last job, real or warm
        return self._worker.run(job)

    def call_started(self):
        """A call is in progress (session.py calls this if the engine has it): warm now, during the opening
        sentence, then again whenever the worker has been idle WARM_IDLE_S. Safe to call twice."""
        with self._warm_lock:
            if self._warm_stop is not None:
                return
            stop = self._warm_stop = threading.Event()
        threading.Thread(target=self._keep_warm, args=(stop,), daemon=True).start()

    def call_ended(self):
        with self._warm_lock:
            stop, self._warm_stop = self._warm_stop, None
        if stop is not None:
            stop.set()

    def _keep_warm(self, stop):
        """Ceiling: the tiny job runs on the one worker, so a real transcription that arrives just after the check
        waits at most the tiny job's own time. A tick is skipped when a real job is queued or running."""
        self._warm_once(stop)
        while not stop.wait(WARM_TICK_S):
            if not self._worker.busy() and time.monotonic() - self._last_used >= WARM_IDLE_S:
                self._warm_once(stop)

    def _warm_once(self, stop):
        if stop.is_set():
            return
        try:
            self._transcribe(b"\x00\x00" * int(RATE * WARM_CLIP_S))      # silence, through the same path as a real turn
        except Exception as e:
            log.debug("keep-warm job failed: %s", type(e).__name__)

    def _run_model(self, pcm):
        import mlx.core as mx
        from parakeet_mlx.audio import get_logmel
        x = self._samples(pcm)
        if len(x) < self._model.preprocessor_config.hop_length:
            return ""                                      # too short to hold one feature frame
        audio = mx.array(x)
        mel = get_logmel(audio, self._model.preprocessor_config)
        return (self._model.generate(mel)[0].text or "").strip()
