"""Speech to text with faster-whisper (CTranslate2 Whisper on the CPU: a pip package plus a model folder).

Why this engine: on telephone-band audio the small Vosk model heard a said "rollback" as "ball back" and "while
back" (docs/SPEECH-LINUX.md has the measured comparison). faster-whisper's tiny.en model gets the short answers
the pager asks for right far more often, and runs on two CPU cores with no GPU.

Audio goes from memory to the model: 16-bit PCM at 16 kHz becomes a float32 numpy array, nothing is written. The
model is never downloaded here: WhisperModel is always given a local folder and local_files_only=True, so a
missing model is "not available: ..." with the one command that fetches it (stt_whisper_fetch.py, run by hand with
`page --fetch-speech-model`). The model loads once, when the engine is built (the pager builds engines before it
dials), and one dummy transcription warms it so the first real window is not slow.

faster-whisper API as it is in faster_whisper 1.2.1 (transcribe.py, utils.py):
    WhisperModel(path, device="cpu", compute_type="int8", cpu_threads=2, local_files_only=True)
    model.transcribe(float32 array at 16 kHz, language="en", beam_size=5, temperature=0.0,
                     condition_on_previous_text=False, vad_filter=False, without_timestamps=True,
                     initial_prompt=None, no_speech_threshold=None, log_prob_threshold=None,
                     compression_ratio_threshold=None) -> (generator of Segment, TranscriptionInfo)
    Segment: text, avg_logprob, no_speech_prob, compression_ratio (and start, end, tokens, ...)
faster-whisper's own filter (transcribe.py, "no_speech_threshold ... AND avg_logprob below log_prob_threshold")
is switched off inside the library so that every segment's numbers reach the debug log, and applied here with the
library's own defaults: no_speech_threshold 0.6, log_prob_threshold -1.0, compression_ratio_threshold 2.4.

Known failure, guarded: on silence or noise Whisper invents text ("thank you", "you", "bye"). Three guards:
(1) a segment is dropped when no_speech_prob > 0.6 and avg_logprob < -1.0 (the library's own rule), or when
avg_logprob is below whisper_min_logprob, or when compression_ratio is above 2.4 (a repeating loop); (2) the pager
only sends windows where voice activity was detected and caps the answer length; (3) a tiny list of the
commonly invented phrases counts as empty, but only when the window's detected voice was shorter than 0.25 s, so
a real "thank you" inside a real answer survives.

Hints: the pager passes the page's own phrases (open_pager(hints=[...]): each choice, its synonyms, the joined
form "rollback", then "yes" and "no", and "yes, <choice>" at the read-back). They become Whisper's initial prompt,
joined by ", ". Measured on telephone-band clips (docs/SPEECH-LINUX.md): without a prompt base.en and tiny.en miss
a bare "rollback" about a third of the time; with it base.en hears it 11 to 12 of 12 and never turns silence or an
ordinary sentence into a choice. tiny.en with it is unsafe (13 of 54 false choices, "rollback, rollback," from pure
noise), so a tiny model gets a printed warning. The hint's own failure is the model echoing it: a result made only
of hint phrases from a window with under 0.25 s of voice is empty (fourth guard).
"""
import os
import re
import threading
import time
from pathlib import Path

from .. import paths
from .audio import RATE
from .engines import Unavailable
from .interfaces import Heard
from .stt import ThreadedSttStream

HINT_SEPARATOR = ", "
MIN_SAMPLES = RATE // 10                   # under 0.1 s there is nothing to transcribe
SHORT_VOICE_S = 0.25                       # the denylist applies only to voice shorter than this
PROMPT_RETRY_ON = ("low_logprob", "no_speech")   # a whisper_prompt decode rejected for these is decoded again bare
LOW_CONFIDENCE_MIN_VOICE_S = 0.3           # both decodes rejected: this much detected voice hands on the bare words
INVENTED = frozenset({
    "thank you", "thanks", "thank you very much", "thank you so much", "thanks for watching",
    "thank you for watching", "you", "bye", "bye bye", "goodbye", "okay", "so", "the", "i"})

TINY_WARNING = "hints with a tiny model can turn noise into a choice; base.en is recommended"
FETCH_COMMAND = "page --fetch-speech-model"
# From the pip package there is no bin/sparephone and no checkout venv: name the extra and the installed command instead.
_INSTALLED = not (Path(__file__).resolve().parents[2] / "bin" / "sparephone").is_file()
LAUNCHER = "sparephone" if _INSTALLED else "bin/sparephone"
SETUP_LINES = (
    ("  pip install \"sparephone[whisper]\"\n" if _INSTALLED else
     "  python3 -m venv .venv\n  .venv/bin/python -m pip install faster-whisper\n") +
    f"  {LAUNCHER} page --fetch-speech-model     (the one step that uses the network)\n"
    "  then in voice.toml:  stt = \"whisper\"  (or \"auto\")\n"
    + ("  (docs/SPEECH-LINUX.md, in the repository linked from this package's PyPI page, has every step)" if _INSTALLED
       else "  (docs/SPEECH-LINUX.md has every step)"))


def models_dir():
    """Where --fetch-speech-model puts a model named by whisper_model (a name such as tiny.en)."""
    return paths.state_dir() / "models" / "whisper"


def resolve_model(setting):
    """The local folder for whisper_model: the folder itself when it is one, else <models_dir>/<name>. Returns
    None when no folder with model.bin is there. Never touches the network."""
    setting = os.path.expanduser(setting or "base.en")
    for cand in (setting, str(models_dir() / setting)):
        if os.path.isfile(os.path.join(cand, "model.bin")):
            return cand
    return None


class WhisperStt:
    takes_hints = True                         # the pager asks an engine with this for open_pager(hints=...)

    def __init__(self, model="base.en", threads=2, compute="int8", beam=5, prompt="", no_speech=0.6,
                 min_logprob=-1.0, max_compression=2.4, fw_module=None, hints="auto"):
        try:
            if fw_module is None:
                import faster_whisper as fw_module
        except ImportError:
            raise Unavailable("not available: the faster-whisper package is not installed in the Python that runs "
                              "this. To set it up:\n" + SETUP_LINES) from None
        path = resolve_model(model)
        if path is None:
            raise Unavailable(f"not available: no Whisper model {model} on this machine (it is never downloaded "
                              f"during a call). Fetch it once, with the network on:\n"
                              f"  {LAUNCHER} {FETCH_COMMAND}")
        self.model_name, self.path = model, path
        self.threads, self.beam, self.prompt = threads, beam, prompt.strip()
        self.hints = hints
        self.no_speech, self.min_logprob, self.max_compression = no_speech, min_logprob, max_compression
        self._lock = threading.Lock()          # one transcription at a time; a stale one finishes first
        t0 = time.monotonic()
        try:
            self._model = fw_module.WhisperModel(path, device="cpu", compute_type=compute, cpu_threads=threads,
                                                 local_files_only=True)
        except Exception as e:
            raise Unavailable(f"not available: faster-whisper could not load the model at {path} "
                              f"({type(e).__name__}). Fetch it again with  {FETCH_COMMAND}") from None
        try:
            self._run_model(_zeros(RATE // 2))   # warm-up: the first real window must not pay for first-use set-up
        except Exception as e:
            raise Unavailable(f"not available: the Whisper model at {path} loaded but failed a test "
                              f"transcription ({type(e).__name__})") from None
        self.load_s = time.monotonic() - t0
        self.detail = (f"model {model}, {threads} threads, {compute}, "
                       f"hints {'off' if hints == 'off' else 'on (from the page)'}, loaded in {self.load_s:.1f} s")
        if self.prompt and hints != "off":
            self.detail = self.detail.replace("hints on (from the page)", "hints on (whisper_prompt)")
        if (self.prompt or hints != "off") and os.path.basename(model.rstrip("/\\")).lower().startswith("tiny"):
            self.detail += f"; warning: {TINY_WARNING}"

    # ---- the SpeechToText interface
    def open(self):
        return self.open_pager()

    def open_pager(self, nbest=1, hints=()):
        """One transcript, no N-best list (Whisper gives one). The pager sets stream.voice_s, the seconds of
        detected voice in the window, before finish(): the invented-phrase list needs it. `hints` are the page's
        phrases; whisper_prompt, when set, replaces them, and whisper_hints = "off" ignores them."""
        prompt = self.prompt or (HINT_SEPARATOR.join(h for h in hints if h) if self.hints != "off" else "")
        stream = ThreadedSttStream(None)
        # a call turn's stream.qtype (the type of question just asked) is NOT made into a prompt here: on the session
        # gate's replay of owner call 5 the yes/no hint prompt made a short answer fall under the floor, its retry
        # doubled the decode time on this CPU, and the callee went 25 s unanswered; with no prompt the gate passes.
        # The remote parakeet+turbo ear uses it (stt_remote sends it).
        stream._transcribe = lambda pcm: self._heard(pcm, stream.voice_s, prompt)
        return stream

    # ---- the work, on a worker thread
    def _run_model(self, x, prompt=""):
        segs, _info = self._model.transcribe(
            x, language="en", beam_size=self.beam, temperature=0.0, condition_on_previous_text=False,
            vad_filter=False, without_timestamps=True, initial_prompt=prompt or None,
            no_speech_threshold=None, log_prob_threshold=None, compression_ratio_threshold=None)
        return list(segs)

    def _heard(self, pcm, voice_s=None, prompt=None):
        prompt = self.prompt if prompt is None else prompt
        x = _samples(pcm)
        if len(x) < MIN_SAMPLES:
            return Heard("", stats={"segments": 0, "rejected": "too_short"})
        heard, _ = self._decode(x, voice_s, prompt)
        why = (heard.stats or {}).get("rejected")
        if not (prompt and self.prompt and prompt == self.prompt and why in PROMPT_RETRY_ON):
            return heard
        # A call's whisper_prompt (a brief's hints) pulls a short off-topic answer ("Yeah.", "My own crew.") under the
        # logprob floor, and the turn came back empty: decode once more with no prompt (measured on a real call: three
        # of the callee's answers eaten this way, all heard without the prompt). Page hints are not retried.
        bare, raw = self._decode(x, voice_s, "")
        stats = dict(bare.stats or {})
        stats["prompt_retry"] = True
        stats["prompt_rejected"] = why
        if bare.text:
            return Heard(bare.text, stats=stats)
        # Both decodes under the floor. With enough detected voice it was speech, not noise: hand on the no-prompt
        # words flagged low confidence rather than nothing (a model turn that may ask again beats silence).
        if raw and voice_s is not None and voice_s >= LOW_CONFIDENCE_MIN_VOICE_S \
                and stats.get("rejected") in PROMPT_RETRY_ON:
            stats["low_confidence"] = True
            stats.pop("rejected", None)
            return Heard(raw, stats=stats)
        return Heard("", stats=stats)

    def _decode(self, x, voice_s, prompt):
        with self._lock:
            segs = self._run_model(x, prompt)
        raw = " ".join((s.text or "").strip() for s in segs if (s.text or "").strip()
                       and not (s.compression_ratio > self.max_compression)).strip()
        kept, why = [], ""
        for s in segs:
            r = self._reject(s)
            if r:
                why = why or r
            elif (s.text or "").strip():
                kept.append(s.text.strip())
        stats = {"segments": len(segs)}
        if segs:
            stats.update(no_speech_prob=round(max(s.no_speech_prob for s in segs), 3),
                         avg_logprob=round(min(s.avg_logprob for s in segs), 3),
                         compression_ratio=round(max(s.compression_ratio for s in segs), 2))
        text = " ".join(kept).strip()
        if text and voice_s is not None and voice_s < SHORT_VOICE_S and _norm(text) in INVENTED:
            why, text = why or "invented_phrase", ""
        if text and prompt and voice_s is not None and voice_s < SHORT_VOICE_S and _only_hints(text, prompt):
            why, text = why or "hint_echo", ""
        if why and not text:
            stats["rejected"] = why
        # and the words under the floor, for the low-confidence path only (a repeating loop never counts)
        return Heard(text, stats=stats), ("" if text or not raw or _norm(raw) in INVENTED else raw)

    def _reject(self, s):
        if s.no_speech_prob > self.no_speech and s.avg_logprob < self.min_logprob:
            return "no_speech"
        if s.avg_logprob < self.min_logprob:
            return "low_logprob"
        if s.compression_ratio > self.max_compression:
            return "repetition"
        return ""


def _norm(text):
    return " ".join(re.sub(r"[^a-z' ]+", " ", text.lower()).split())


def _only_hints(text, prompt):
    """True when `text` is nothing but the prompt's phrases, once or repeated ("rollback, rollback,")."""
    phrases = sorted({_norm(p) for p in prompt.split(",") if _norm(p)}, key=len, reverse=True)
    rest = f" {_norm(text)} "
    for p in phrases:
        while f" {p} " in rest:
            rest = rest.replace(f" {p} ", "  ")
    return not rest.strip()


def _zeros(n):
    import numpy as np
    return np.zeros(n, dtype=np.float32)


def _samples(pcm):
    """16-bit mono PCM at 16 kHz to float32 in [-1, 1), in memory."""
    import numpy as np
    return np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
