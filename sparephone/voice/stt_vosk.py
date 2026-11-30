"""Speech to text with Vosk (offline Kaldi recognizer: a pip package plus a model folder, no GPU).

Audio goes from memory to the recognizer; nothing is written. Written against the Vosk Python binding as it is
in vosk-api (python/vosk/__init__.py, src/vosk_api.h):
    vosk.Model(model_path)                       a path always: Model() with no path DOWNLOADS a model, so we
                                                 check the folder ourselves and never call it without one
    vosk.KaldiRecognizer(model, 16000)           free transcription
    vosk.KaldiRecognizer(model, 16000, grammar)  grammar is a JSON array string such as '["yes", "no", "[unk]"]'
    rec.AcceptWaveform(bytes) -> 1 when an utterance ended (read rec.Result()), 0 while decoding
    rec.Result() / rec.FinalResult() -> JSON text '{"text": "..."}'
    model.vosk_model_find_word(word) -> -1 when the model cannot recognize that word
    vosk.SetLogLevel(-1)

General mode is free transcription (the voice agent). Closed mode gives the recognizer a list of phrases plus
"[unk]". What the Vosk header says about it: a phrase list "will improve recognizer speed and accuracy but might
return [unk] if user said something different", and only models with a lookahead graph support it (the small
models; the site says "Most small model allow dynamic vocabulary reconfiguration", big static models do not).
"Might" is not a guarantee that out-of-list speech comes back as [unk] instead of being forced onto a listed
phrase, and a fake recognizer cannot supply one. So closed mode is OFF unless voice.toml sets vosk_grammar = true,
and docs/SPEECH-LINUX.md has the test to run on the real machine before turning it on. When it is on, any [unk]
in the result makes the whole answer unknown (empty), and the pager's own strict matcher and spoken yes still
decide. Its words must all be in the model's vocabulary: check_closed() says which are not, before a call.
"""
import json
import os

from .audio import RATE
from .engines import Unavailable
from .interfaces import Heard
from .stt import ThreadedSttStream

UNK = "[unk]"
FEED_BYTES = 4000

SETUP_LINES = (
    "  python3 -m venv .venv\n"
    "  .venv/bin/python -m pip install vosk\n"
    "  curl -LO https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip\n"
    "  unzip vosk-model-small-en-us-0.15.zip -d models\n"
    "  then in voice.toml:  stt = \"vosk\"  and  vosk_model = \"<this folder>/models/vosk-model-small-en-us-0.15\"\n"
    "  (docs/SPEECH-LINUX.md has every step)")


class VoskStt:
    def __init__(self, model_path, grammar=False, vosk_module=None):
        if not model_path:
            raise Unavailable("not available: vosk_model is not set in voice.toml (the folder of an unpacked "
                              "Vosk model). To set it up:\n" + SETUP_LINES)
        path = os.path.expanduser(model_path)
        try:
            if vosk_module is None:
                import vosk as vosk_module
        except ImportError:
            raise Unavailable("not available: the vosk package is not installed in the Python that runs this. "
                              "To set it up:\n" + SETUP_LINES) from None
        if not os.path.isdir(path):
            raise Unavailable(f"not available: no Vosk model folder at {path}. To set it up:\n" + SETUP_LINES)
        self._vosk = vosk_module
        try:
            vosk_module.SetLogLevel(-1)
        except Exception:
            pass
        try:
            self._model = vosk_module.Model(path)
        except Exception:
            raise Unavailable(f"not available: Vosk could not load the model at {path} (is it the unpacked "
                              "folder, not the zip?)") from None
        self.grammar = bool(grammar)

    # ---- the SpeechToText interface
    def open(self):
        return ThreadedSttStream(lambda pcm: self._transcribe(pcm, None))

    def open_closed(self, phrases):
        """A stream that listens for exactly `phrases` (strings of lower-case words), when closed mode is on and
        the model supports it; otherwise the same as open()."""
        if not (self.grammar and phrases):
            return self.open()
        gram = json.dumps(sorted(set(phrases)) + [UNK])
        return ThreadedSttStream(lambda pcm: self._transcribe(pcm, gram))

    def open_pager(self, nbest=5):
        """The pager's stream: free transcription with the N-best list (SetMaxAlternatives) and word timings
        (SetWords). The event's `alts` hold (text, score, ()) best first; the score is the recognizer's own number
        per alternative, not a probability. Never a closed phrase list for the pager: on the small English model
        it forced "robot" onto "roll back" in 20 of 24 runs (docs/PAGER.md)."""
        return ThreadedSttStream(lambda pcm: self._heard(pcm, nbest))

    def check_closed(self, phrases):
        """Raise Unavailable naming any word of `phrases` that the model cannot recognize (a digit, a name):
        in closed mode such a choice could never be heard. Does nothing when closed mode is off."""
        if not self.grammar:
            return
        bad = sorted({w for p in phrases for w in p.split() if self._model.vosk_model_find_word(w) == -1})
        if bad:
            raise Unavailable("not available: the Vosk model does not know the word(s) " + ", ".join(bad)
                              + ". Spell the choice with ordinary words (for example 'four one two' for 412), "
                              "or set vosk_grammar = false.")

    # ---- the work, on a worker thread
    def _recognizer(self, grammar):
        if grammar is not None:
            try:
                return self._vosk.KaldiRecognizer(self._model, RATE, grammar), True
            except Exception:
                pass          # a model without a lookahead graph refuses a grammar: general mode, strict matcher decides
        return self._vosk.KaldiRecognizer(self._model, RATE), False

    def _transcribe(self, pcm, grammar):
        rec, closed = self._recognizer(grammar)
        pcm = pcm[:len(pcm) // 2 * 2]
        parts = []
        for i in range(0, len(pcm), FEED_BYTES):
            if rec.AcceptWaveform(pcm[i:i + FEED_BYTES]):
                parts.append(_text(rec.Result()))
        parts.append(_text(rec.FinalResult()))
        text = " ".join(p for p in parts if p)
        if closed and UNK in text.split():
            return ""            # something outside the list was said: unknown, never a listed phrase
        return text.replace(UNK, " ").strip() if UNK in text else text


    def _heard(self, pcm, nbest):
        rec, _ = self._recognizer(None)
        if nbest > 1 and hasattr(rec, "SetMaxAlternatives"):
            rec.SetMaxAlternatives(nbest)
        if hasattr(rec, "SetWords"):
            rec.SetWords(True)
        pcm = pcm[:len(pcm) // 2 * 2]
        segs = []
        for i in range(0, len(pcm), FEED_BYTES):
            if rec.AcceptWaveform(pcm[i:i + FEED_BYTES]):
                segs.append(_alts(rec.Result()))
        segs.append(_alts(rec.FinalResult()))
        segs = [g for g in segs if g and any(a[0] for a in g)]
        if not segs:
            return Heard("")
        if len(segs) == 1:
            alts = segs[0]                       # one utterance: its N-best list
        else:                                    # the recognizer split the window: only the top of each part is joined
            alts = ((" ".join(g[0][0] for g in segs), None, ()),)
        return Heard(alts[0][0], tuple(alts))


def _alts(raw):
    """((text, confidence, (word confidences)), ...) from a Result: the "alternatives" form when N-best is on,
    else the single {"text", "result": [{"word", "conf"}]} form. Missing numbers are None."""
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError):
        return ()
    if not isinstance(doc, dict):
        return ()
    items = doc["alternatives"] if isinstance(doc.get("alternatives"), list) else [doc]
    out = []
    for it in items:
        if not isinstance(it, dict) or not isinstance(it.get("text", ""), str):
            continue
        words = tuple(w["conf"] for w in it.get("result", []) if isinstance(w, dict)
                      and isinstance(w.get("conf"), (int, float)))
        conf = it.get("confidence")
        out.append((it.get("text", "").strip(), conf if isinstance(conf, (int, float)) else None, words))
    return tuple(out)


def _text(raw):
    try:
        t = json.loads(raw).get("text", "")
    except (ValueError, AttributeError):
        return ""
    return t.strip() if isinstance(t, str) else ""
