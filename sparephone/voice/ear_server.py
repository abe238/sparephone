"""A small speech-to-text server for the owner's own machines: one engine, one worker, no files, no logged words.

Protocol, version 1 (docs/EAR-SERVER.md has the same text):
  GET  /v1/health      -> 200 {"ok": true, "engine": name, "ready": bool, "max_audio_s": 30, "version": 1}
  POST /v1/transcribe  JSON {"pcm_b64": base64 of 16 kHz mono s16le, "hints": [<= 64 strings of <= 64 chars], "id": str <= 64}
                       -> 200 {"text", "engine", "used_hints", "rechecked", "audio_ms", "ms", "id"}
  `rechecked` (added within version 1; older clients ignore it) is true when the parakeet+en engine re-transcribed
  the turn with its English-only Whisper because Parakeet's text looked like another language (en_check.py).
  `qtype` (optional, added within version 1): the type of question the agent just asked, one of QTYPES; anything else
  or missing means "free". Only the parakeet+turbo engine reads it: the server maps it to a short hint prompt (TYPE_HINTS),
  so a client never sends prompt text for that engine. That engine's reply also carries `gate_text_empty` (Parakeet heard
  nothing) and `engine_used` ("turbo", "parakeet" or "none"). Other engines ignore `qtype`, as they ignore any unknown field.
  Errors: 400 bad_request, 403 forbidden, 404, 503 busy, 500 engine (the exception class name only).

Binding: --bind is required and must be loopback or in the tailnet range 100.64.0.0/10 (never 0.0.0.0 or ::). Any
other address than loopback needs --allow IP (repeatable); a source not on the list gets 403 before the body is read.
Privacy: no audio or text is kept, and neither text nor hints are ever logged: one line per request (time, client,
audio_ms, ms, rechecked, qtype, engine_used, status); qtype is one of QTYPES (never the raw value). `ms` is the whole time the server spent on the request after reading it, queue wait included.
Ceiling: one transcription at a time and at most 2 waiting; a third waiting request gets 503 and the client decides.
"""
import argparse
import base64
import binascii
import dataclasses
import ipaddress
import json
import logging
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = 1
MAX_AUDIO_S = 30
RATE = 16000
MAX_AUDIO_BYTES = MAX_AUDIO_S * RATE * 2
MAX_BODY = 2 * 1024 * 1024
MAX_HINTS = 64
MAX_HINT_LEN = 64
MAX_ID_LEN = 64
MAX_WAITING = 2
DEFAULT_PORT = 8797
TAILNET = ipaddress.ip_network("100.64.0.0/10")
SOCKET_TIMEOUT_S = 30
ENGINES = ("parakeet", "parakeet+en", "parakeet+turbo", "ultra", "whisper")
RECHECK_MODELS = ("small.en", "medium")    # the first one on this machine is the parakeet+en recheck model
RECHECK_THREADS = 4
RECHECK_COMPUTE = "float32"                # measured on an M5 Pro: CTranslate2 int8 ran 4 to 6 times slower than float32
PARAKEET_REPO = "mlx-community/parakeet-tdt-0.6b-v3"
TURBO_REPO = "mlx-community/whisper-large-v3-turbo"
TURBO_TIMEOUT_S = 1.5                      # parakeet+turbo: a slower turbo answer is not waited for; Parakeet's text is used
MLX_CACHE_LIMIT = 1 << 30                  # parakeet+turbo: MLX keeps freed GPU buffers; unbounded, the process grew from 4.8 to 13 GB

log = logging.getLogger("ear_server")


class BadRequest(Exception):
    pass


class EngineFailed(Exception):
    """The engine reported an error event; the message is the exception class name it carries, never words."""


def check_bind(addr):
    """The address object when `addr` may be bound, else ValueError with fixed wording."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        raise ValueError("--bind must be an IP address (loopback or a tailnet 100.64.0.0/10 address)") from None
    if ip.is_unspecified:
        raise ValueError("refusing to bind 0.0.0.0 or ::; name one address (loopback or your tailnet address)")
    if not (ip.is_loopback or ip in TAILNET):
        raise ValueError("--bind must be loopback or inside the tailnet range 100.64.0.0/10")
    return ip


def parse_allow(values):
    out = []
    for v in values:
        try:
            out.append(ipaddress.ip_address(v))
        except ValueError:
            raise ValueError("--allow must be an IP address") from None
    return out


class EngineAdapter:
    """One speech engine behind one call: transcribe(pcm, hints) -> (text, used_hints, rechecked). Uses the engines' own stream
    interface (open / open_pager, feed, finish, poll), so every engine in stt.py, stt_whisper.py and stt_ultra.py
    works unchanged, each on its own worker."""

    def __init__(self, engine, name):
        self.engine, self.name = engine, name
        self.takes_hints = bool(getattr(engine, "takes_hints", False))
        self.ready = True

    def transcribe(self, pcm, hints=()):
        use = self.takes_hints and bool(hints) and getattr(self.engine, "hints", "auto") != "off"
        stream = self.engine.open_pager(hints=tuple(hints)) if use else self.engine.open()
        stream.feed(pcm)
        stream.finish()
        while True:
            for ev in stream.poll():
                if ev.kind == "final":
                    return (ev.text or "").strip(), use, False
                if ev.kind == "error":
                    raise EngineFailed(ev.why or "Error")
            time.sleep(0.005)

    def close(self):
        close = getattr(self.engine, "close", None)
        if close:
            close()


class HybridAdapter:
    """parakeet+en: Parakeet first; when its text is suspect (en_check.suspect), the same audio again through an
    English-only Whisper (language "en", beam 1, no prompt,
    the engine's own no-speech and repetition guards), and en_check.choose picks the text. Both run in this process
    on the one worker; Whisper is on the CPU."""

    def __init__(self, primary, whisper, name="parakeet+en"):
        self.primary, self.whisper, self.name = primary, whisper, name
        self.takes_hints = primary.takes_hints
        self.ready = True

    def transcribe(self, pcm, hints=()):
        from . import en_check
        text, used, _ = self.primary.transcribe(pcm, hints)
        audio_ms = len(pcm) // 2 * 1000 // RATE
        if not en_check.suspect(text):
            return text, used, False
        heard = self.whisper._heard(pcm, voice_s=None, prompt="")
        return en_check.choose(text, heard.text, audio_ms), used, True

    def close(self):
        self.primary.close()


# parakeet+turbo. The hint strings, the stock phrases and the word rule are the ear bakeoff's (2026-12-01, 165 scored
# call turns: wrong on 3 of 144 high-confidence turns against 14 for live Parakeet). Change them only with a new bakeoff:
# a long domain prompt made the small models much worse and made turbo invent sentences on silence.
_DAYS = "Monday, Tuesday, Wednesday, Thursday, Friday, Saturday, Sunday"
TYPE_HINTS = {
    "yes_no": "Yes. No. Sure. Yeah. Correct. There's no fee.",
    "day_time": f"{_DAYS}, noon, morning, afternoon, a.m., p.m., next week, this week",
    "number": "dollars, hundred, thousand, ten thousand, fee, estimate",
    "email": "email, at, dot com, gmail.com, spelling",
    "name": "first name, last name, contact",
    "free": "my crew, my own crew, licensed, bonded, insured, permit, French drain, downspout, estimate, site visit",
}
STOCK_PHRASES = frozenset({"thank you", "thanks", "thank you very much", "thank you so much", "thanks for watching",
                           "thank you for watching", "you", "bye", "bye bye", "goodbye", "okay", "so", "the", "i"})
_FILLERS = frozenset({"um", "uh", "uhm", "umm", "er", "ah", "hmm", "mm", "mhm", "erm"})
_SUBS = {"ok": "okay", "ya": "yeah"}


def clean_qtype(qtype):
    """The question type as one of TYPE_HINTS' keys; anything else (unknown, missing, not a string) is "free"."""
    return qtype if isinstance(qtype, str) and qtype in TYPE_HINTS else "free"


def _words(text):
    """Scoring words: lower case, bracketed spans dropped, apostrophes removed, fillers dropped ("Mhm." has none)."""
    t = re.sub(r"\[[^\]]*\]", " ", (text or "").lower().replace("\u2019", "'")).replace("'", "")
    return [_SUBS.get(w, w) for w in re.findall(r"[a-z0-9]+", t) if w not in _FILLERS]


def is_stock_phrase(text):
    """Whisper's stock output on silence and noise ("Thank you.", "Okay.", "Bye."), by the whole text."""
    return " ".join(re.sub(r"[^a-z' ]+", " ", (text or "").lower()).split()) in STOCK_PHRASES


def gate_rule_turbo_only(parakeet_text, turbo_text):
    """gate_rule without the Parakeet fallback: (turbo's text, "turbo") when it is usable, else ("", "none")."""
    text = (turbo_text or "").strip()
    if (is_stock_phrase(turbo_text) and not set(_words(turbo_text)) & set(_words(parakeet_text))) \
            or not any(c.isalnum() for c in text):
        return "", "none"
    return text, "turbo"


def fallback_refusal(parakeet_text):
    """Which rule kept Parakeet's text out of gate_rule's fallback, as a fixed word (never the text): stock,
    backchannel, not_english; "none" when it would be used."""
    from .en_check import suspect
    if is_stock_phrase(parakeet_text):
        return "stock"
    if backchannel(parakeet_text) is not None:
        return "backchannel"
    return "not_english" if suspect(parakeet_text) else "none"


def gate_rule(parakeet_text, turbo_text):
    """(text, engine_used) from both engines' texts. Parakeet heard nothing (or fillers only): empty, turbo not needed.
    Turbo heard nothing usable (a stock phrase sharing no word with Parakeet's text, or no letter or digit, "."):
    Parakeet's own text when it is plain English, not a stock phrase and not a lone backchannel ("Yeah." outside a
    yes/no question is listening, not an answer: the yes/no path handles those before this rule), else empty.
    Otherwise turbo's text.

    The Parakeet fallback (2026-12-02): on a short answer ("No.") to a question hinted "free", turbo returned a stock
    phrase and the turn came back empty, so the agent said its repair line. On the 2026-12-01 bakeoff it changes no
    scored turn (3 of 144 wrong either way): every turn there that reached this branch had Parakeet text that was a
    stock phrase or not English ("Okay.", "en"), and those stay empty."""
    from .en_check import suspect
    if not _words(parakeet_text):
        return "", "none"
    text = (turbo_text or "").strip()
    unusable = (is_stock_phrase(turbo_text) and not set(_words(turbo_text)) & set(_words(parakeet_text))) \
        or not any(c.isalnum() for c in text)
    if not unusable:
        return text, "turbo"
    if not is_stock_phrase(parakeet_text) and backchannel(parakeet_text) is None and not suspect(parakeet_text):
        return parakeet_text.strip(), "parakeet"
    return "", "none"


# A lone backchannel answer to a yes/no question, by its letters only ("Mm-hmm." and "mhm" are both "mhm"), and the
# spelling returned. Ceiling: exact match on the whole turn; "yeah yeah" or "mhm, yes" go through the normal rule.
BACKCHANNELS = {"mhm": "Mm-hmm.", "mhmm": "Mm-hmm.", "mmhm": "Mm-hmm.", "mmhmm": "Mm-hmm.", "uhhuh": "Uh-huh.",
                "yep": "Yep.", "yeah": "Yeah.", "yup": "Yup.", "nope": "Nope.", "nah": "Nah.", "uhuh": "Uh-uh."}


def backchannel(text):
    """The normalized spelling when the whole text is one backchannel ("Mhm" -> "Mm-hmm."), else None."""
    return BACKCHANNELS.get("".join(re.findall(r"[a-z]+", (text or "").lower())))


class TurboGateAdapter:
    """parakeet+turbo: Parakeet v3 as the speech gate, then Whisper large-v3-turbo (language "en", a short hint prompt
    for the question type) on the same audio, both on ONE worker thread (MLX ties a model to the thread that loaded it).
    `parakeet(pcm) -> text` and `turbo(pcm, prompt) -> text` run on `worker` (stt.OwnThread). Turbo gets `timeout_s`;
    a slower or failing turbo gives Parakeet's text. Ceiling: a late turbo cannot be stopped, it finishes on the worker
    and the next request's Parakeet waits until it ends."""

    takes_hints = False
    name = "parakeet+turbo"

    def __init__(self, parakeet, turbo, worker, timeout_s=TURBO_TIMEOUT_S):
        self._parakeet, self._turbo, self._worker, self.timeout_s = parakeet, turbo, worker, timeout_s
        self.ready = True

    def transcribe(self, pcm, hints=(), qtype=None):
        """(text, used_hints, rechecked, extra); client hints are ignored, `qtype` picks the prompt."""
        pk = self._worker.run(lambda: self._parakeet(pcm))
        qtype = clean_qtype(qtype)
        bc = backchannel(pk) if qtype == "yes_no" else None   # "Mhm" to a yes/no question is an answer, not nothing
        if bc is None and not _words(pk):
            return "", False, False, {"gate_text_empty": True, "engine_used": "none"}
        try:
            tu = self._worker.run(lambda: self._turbo(pcm, TYPE_HINTS[qtype]), timeout=self.timeout_s)
        except Exception:                                # TimeoutError (over timeout_s) or turbo's own failure
            return bc or pk, False, False, {"gate_text_empty": False, "engine_used": "parakeet"}
        if bc is not None and (is_stock_phrase(tu) or not any(c.isalnum() for c in tu or "")):
            return bc, False, False, {"gate_text_empty": False, "engine_used": "parakeet"}
        if bc is not None:                               # turbo heard words that are not a stock phrase: turbo wins
            return tu.strip(), False, False, {"gate_text_empty": False, "engine_used": "turbo"}
        text, used = gate_rule(pk, tu)
        extra = {"gate_text_empty": False, "engine_used": used}
        if used == "none":                               # turbo unusable and Parakeet's text refused: say which rule
            extra["dropped"] = fallback_refusal(pk)
            # One more turbo pass with no hint (2026-12-02: a short answer under the "free" hint came back as a stock
            # phrase, and Parakeet's text was not English). The same stock-phrase rule applies to its text. On the
            # 2026-12-01 bakeoff this changes no scored turn. Ceiling: the turn can take two turbo runs.
            try:
                tu2 = self._worker.run(lambda: self._turbo(pcm, ""), timeout=self.timeout_s)
            except Exception:                            # TimeoutError or turbo's own failure: stay empty
                tu2 = ""
            text2, used2 = gate_rule_turbo_only(pk, tu2)
            if text2:
                extra["engine_used"] = used2
                return text2, False, False, extra
        return text, False, False, extra

    def close(self):
        pass


def _snapshot(repo_id, needs):
    """The local Hugging Face cache folder of `repo_id` that holds every file in `needs`, or None. Never the network."""
    import glob
    import os
    repo = os.path.join(hf_cache_dir(), "models--" + repo_id.replace("/", "--"))
    ref = os.path.join(repo, "refs", "main")
    snaps = ([os.path.join(repo, "snapshots", open(ref).read().strip())] if os.path.isfile(ref) else []) + \
        sorted(glob.glob(os.path.join(repo, "snapshots", "*")))
    return next((p for p in snaps if all(os.path.isfile(os.path.join(p, n)) for n in needs)), None)


def build_turbo_gate(timeout_s=TURBO_TIMEOUT_S):
    """Both models from the local cache, loaded and warmed on Parakeet's one worker thread. Raises Unavailable with a
    plain message when a model or a package is missing (nothing is downloaded)."""
    import os
    from .engines import Unavailable
    os.environ["HF_HUB_OFFLINE"] = "1"
    pk_dir = _snapshot(PARAKEET_REPO, ("config.json", "model.safetensors"))
    tu_dir = _snapshot(TURBO_REPO, ("config.json", "weights.safetensors")) or _snapshot(TURBO_REPO, ("config.json", "weights.npz"))
    missing = [r for r, d in ((PARAKEET_REPO, pk_dir), (TURBO_REPO, tu_dir)) if d is None]
    if missing:
        raise Unavailable(f"not available: parakeet+turbo (not in the local Hugging Face cache {hf_cache_dir()}: "
                          f"{', '.join(missing)}; it is never downloaded here)")
    try:
        import mlx_whisper
        from .stt import ParakeetStt
    except ImportError as e:
        raise Unavailable(f"not available: parakeet+turbo (this Python lacks {e.name}; it needs parakeet_mlx and mlx_whisper)") from None
    pk = ParakeetStt(model=pk_dir)                       # loads on its own worker thread

    def parakeet(pcm):
        return pk._run_model(pcm)

    def turbo(pcm, prompt):
        r = mlx_whisper.transcribe(pk._samples(pcm), path_or_hf_repo=tu_dir, language="en",
                                   condition_on_previous_text=False, verbose=None, temperature=0.0,
                                   initial_prompt=prompt or None)
        return (r.get("text") or "").strip()

    import mlx.core as mx
    mx.set_cache_limit(MLX_CACHE_LIMIT)
    silence = b"\x00\x00" * RATE
    pk._worker.run(lambda: parakeet(silence))           # warm both, no timeout (the first turbo run loads it)
    for q in ("free", "yes_no"):
        pk._worker.run(lambda q=q: turbo(silence, TYPE_HINTS[q]))
    return TurboGateAdapter(parakeet, turbo, pk._worker, timeout_s)


def hf_cache_dir():
    """The Hugging Face hub cache folder, by the hub's own environment rules (never touches the network)."""
    import os
    if os.environ.get("HF_HUB_CACHE"):
        return os.environ["HF_HUB_CACHE"]
    home = os.environ.get("HF_HOME") or os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                                                     "huggingface")
    return os.path.join(home, "hub")


def resolve_recheck_model(setting="auto"):
    """(name, local folder) of the recheck model, or None. "auto" tries RECHECK_MODELS in order; a name or folder is
    looked up as stt_whisper.resolve_model does, then in the Hugging Face cache as Systran/faster-whisper-<name>."""
    import glob
    import os
    from .stt_whisper import resolve_model
    for name in (RECHECK_MODELS if setting == "auto" else (setting,)):
        path = resolve_model(name)
        if path is None:
            repo = os.path.join(hf_cache_dir(), f"models--Systran--faster-whisper-{name}")
            ref = os.path.join(repo, "refs", "main")
            snaps = ([os.path.join(repo, "snapshots", open(ref).read().strip())] if os.path.isfile(ref) else []) + \
                sorted(glob.glob(os.path.join(repo, "snapshots", "*")))
            path = next((p for p in snaps if os.path.isfile(os.path.join(p, "model.bin"))), None)
        if path:
            return name, path
    return None


def build_engine(name, whisper_model="base.en", recheck_model="auto"):
    """The repo's own factory (engines._make_stt) with default settings; a named engine that cannot run raises."""
    from . import engines
    from .config import VoiceConfig
    cfg = dataclasses.replace(VoiceConfig(), whisper_model=whisper_model)
    if name == "parakeet+turbo":
        return build_turbo_gate()
    if name != "parakeet+en":
        return EngineAdapter(engines._make_stt(name, cfg), name)
    found = resolve_recheck_model(recheck_model)
    if found is None:
        want = " or ".join(RECHECK_MODELS) if recheck_model == "auto" else recheck_model
        raise engines.Unavailable(f"not available: parakeet+en (no local faster-whisper model {want}; it is never "
                                  "downloaded here)")
    from .stt_whisper import WhisperStt
    whisper = WhisperStt(found[1], threads=RECHECK_THREADS, compute=RECHECK_COMPUTE, beam=1, hints="off")
    adapter = HybridAdapter(EngineAdapter(engines._make_stt("parakeet", cfg), "parakeet"), whisper)
    adapter.recheck_model = found[0]
    return adapter


class EarServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, adapter, allow=()):
        ip = ipaddress.ip_address(addr[0])
        self.adapter = adapter
        self.allow = set(allow) | ({ip} if ip.is_loopback else set())
        self._active = 0                          # requests admitted: one running plus the waiting ones
        self._count = threading.Lock()
        self._worker = threading.Lock()           # the one transcription at a time
        super().__init__(addr, Handler)

    def admit(self):
        with self._count:
            if self._active >= 1 + MAX_WAITING:
                return False
            self._active += 1
            return True

    def release(self):
        with self._count:
            self._active -= 1

    def allowed(self, client):
        try:
            ip = ipaddress.ip_address(client)
        except ValueError:
            return False
        return ip in self.allow or (ip.is_loopback and any(a.is_loopback for a in self.allow))


class Handler(BaseHTTPRequestHandler):
    server_version = "ear-server"
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT_S

    def log_message(self, *a):          # the stdlib's access line carries the request path; ours is in _finish
        pass

    def _send(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self._status = status

    def _finish(self, audio_ms=0, ms=0, rechecked=False, qtype="-", engine_used="-", dropped="-"):
        """qtype is clean_qtype's (a fixed word), engine_used and dropped fixed words: never the request's raw values."""
        log.info("%s audio_ms=%d ms=%d rechecked=%d qtype=%s engine_used=%s status=%d dropped=%s", self.client_address[0],
                 audio_ms, ms, int(rechecked), qtype, engine_used, getattr(self, "_status", 0), dropped)

    def _gate(self):
        """403 before anything is read. Returns True when the request may go on."""
        if not self.server.allowed(self.client_address[0]):
            self.close_connection = True
            self._send(403, {"error": "forbidden"})
            self._finish()
            return False
        return True

    def do_GET(self):
        if not self._gate():
            return
        if self.path == "/v1/health":
            a = self.server.adapter
            self._send(200, {"ok": True, "engine": a.name, "ready": bool(a.ready), "max_audio_s": MAX_AUDIO_S,
                             "version": VERSION})
        else:
            self._send(404, {"error": "not_found"})
        self._finish()

    def do_POST(self):
        if not self._gate():
            return
        if self.path != "/v1/transcribe":
            self.close_connection = True
            self._send(404, {"error": "not_found"})
            self._finish()
            return
        t0 = time.monotonic()
        audio_ms = 0
        admitted = False
        rechecked = False
        qtype = engine_used = dropped = "-"
        try:
            try:
                self._check_headers()
            except BadRequest as e:
                self.close_connection = True          # the body was not read: this connection cannot be reused
                self._send(400, {"error": "bad_request", "detail": str(e)})
                return
            if not self.server.admit():
                self.close_connection = True
                self._send(503, {"error": "busy"})
                return
            admitted = True
            try:
                pcm, hints, rid, raw_qtype = self._parse(self.rfile.read(int(self.headers["Content-Length"])))
            except BadRequest as e:
                self._send(400, {"error": "bad_request", "detail": str(e)})
                return
            audio_ms = len(pcm) // 2 * 1000 // RATE
            adapter = self.server.adapter
            gated = isinstance(adapter, TurboGateAdapter)
            if gated:
                qtype = clean_qtype(raw_qtype)
            with self.server._worker:
                try:
                    got = adapter.transcribe(pcm, hints, qtype=qtype) if gated else adapter.transcribe(pcm, hints)
                except Exception as e:
                    self._send(500, {"error": "engine", "detail": type(e).__name__ if not isinstance(e, EngineFailed) else str(e)})
                    return
            text, used, rechecked = got[:3]
            out = {"text": text, "engine": adapter.name, "used_hints": bool(used),
                   "rechecked": bool(rechecked), "audio_ms": audio_ms, "ms": round((time.monotonic() - t0) * 1000)}
            if gated:
                extra = got[3]
                engine_used = extra["engine_used"]
                out["gate_text_empty"], out["engine_used"] = bool(extra["gate_text_empty"]), engine_used
                dropped = extra.get("dropped", "-")
                if dropped != "-":
                    out["dropped"] = dropped
            if rid is not None:
                out["id"] = rid
            self._send(200, out)
        finally:
            if admitted:
                self.server.release()
            self._finish(audio_ms, round((time.monotonic() - t0) * 1000), rechecked, qtype, engine_used, dropped)

    def _check_headers(self):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise BadRequest("Content-Type must be application/json")
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise BadRequest("Content-Length is required") from None
        if n < 0:
            raise BadRequest("Content-Length is required")
        if n > MAX_BODY:
            raise BadRequest("body over 2 MB")

    @staticmethod
    def _parse(raw):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise BadRequest("body is not valid JSON") from None
        if not isinstance(obj, dict):
            raise BadRequest("body must be a JSON object")
        b64 = obj.get("pcm_b64")
        if not isinstance(b64, str):
            raise BadRequest("pcm_b64 must be a string")
        try:
            pcm = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise BadRequest("pcm_b64 is not valid base64") from None
        if not pcm:
            raise BadRequest("audio is empty")
        if len(pcm) % 2:
            raise BadRequest("audio byte count is odd (16-bit samples)")
        if len(pcm) > MAX_AUDIO_BYTES:
            raise BadRequest(f"audio is over {MAX_AUDIO_S} s")
        hints = obj.get("hints")
        if hints is None:
            hints = []
        if (not isinstance(hints, list) or len(hints) > MAX_HINTS
                or any(not isinstance(h, str) or len(h) > MAX_HINT_LEN for h in hints)):
            raise BadRequest(f"hints must be a list of at most {MAX_HINTS} strings of at most {MAX_HINT_LEN} characters")
        rid = obj.get("id")
        if rid is not None and (not isinstance(rid, str) or len(rid) > MAX_ID_LEN):
            raise BadRequest(f"id must be a string of at most {MAX_ID_LEN} characters")
        return pcm, hints, rid, obj.get("qtype")          # any qtype is accepted; clean_qtype maps the unknown to "free"


def serve(server):
    """Run until SIGINT or SIGTERM, then stop cleanly. Main thread only (signal handlers)."""
    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        server.adapter.close()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ear-server", description="Serve one local speech-to-text engine over HTTP (docs/EAR-SERVER.md).")
    ap.add_argument("--bind", required=True, help="loopback or a tailnet (100.64.0.0/10) address; never 0.0.0.0")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--allow", action="append", default=[], metavar="IP", help="a source address allowed to call (repeatable)")
    ap.add_argument("--engine", choices=ENGINES, default="parakeet")
    ap.add_argument("--whisper-model", default="base.en")
    ap.add_argument("--recheck-model", default="auto",
                    help="parakeet+en: the English-only Whisper model (auto: small.en if on this machine, else medium)")
    args = ap.parse_args(argv)
    try:
        ip = check_bind(args.bind)
        allow = parse_allow(args.allow)
        if not ip.is_loopback and not allow:
            raise ValueError("a non-loopback --bind needs at least one --allow IP")
    except ValueError as e:
        print(f"ear-server: {e}", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stderr)
    from .engines import Unavailable
    try:
        adapter = build_engine(args.engine, args.whisper_model, args.recheck_model)
    except Unavailable as e:
        print(f"ear-server: {e}", file=sys.stderr)
        return 1
    try:
        server = EarServer((str(ip), args.port), adapter, allow)
    except OSError as e:
        print(f"ear-server: cannot bind {ip}:{args.port} ({type(e).__name__})", file=sys.stderr)
        return 1
    extra = f" (recheck model {adapter.recheck_model})" if getattr(adapter, "recheck_model", None) else ""
    print(f"ear-server: {adapter.name}{extra} ready on {ip}:{args.port}", file=sys.stderr, flush=True)
    serve(server)
    return 0


if __name__ == "__main__":
    sys.exit(main())
