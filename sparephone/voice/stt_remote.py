"""Speech to text on a speech server on another machine of the owner's (stt = "remote"), with a local engine as the fallback.

The caller's AUDIO leaves this computer: each committed turn is one POST of its 16 kHz mono 16-bit PCM (base64, in JSON)
to the server named by stt_remote_url. That is off unless the owner writes stt_remote_ok = true, and the address rules
are the remote speech server's (tts._endpoint): plain http only to a private, link-local or tailnet IP address, https to
any host, no user name, password or query. Nothing here logs or prints the address, the audio, the hints or the words;
errors and log lines carry fixed words and numbers only. Nothing is written to disk.

Protocol, version 1 (the server is the colleague's; this is the client):
    GET  /v1/health      -> 200 {"ok": true, "engine": "<name>", "ready": true|false, "max_audio_s": 30, "version": 1}
    POST /v1/transcribe  {"pcm_b64": "...", "hints": [...], "id": "...", "qtype": "..."}
                         -> 200 {"text": "...", "engine": "...", "used_hints": bool, "audio_ms": n, "ms": n, "id": "..."}
                         -> 400 bad_request, 403 forbidden, 503 busy, 500 engine
`qtype` (one of text.QTYPES) is sent only when the stream's `qtype` is set (the session sets it to
text.question_type(the agent's last question) before finish()); servers that do not know it ignore it.
No token: the server sits on the owner's private network behind its own source allowlist.

Fallback: the engine wraps the LOCAL engine `auto` would pick (built at start). A turn whose request times out, cannot
connect, or gets anything but a well-formed 200 is transcribed locally instead, and counts in remote_fallbacks (one
numbers-only warning line each; the Heard stats carry "remote": "fallback" for the pager's debug log). After
FAIL_LIMIT failures in a row the server is not asked for BACKOFF_S; every turn goes straight to the local engine. When
the window ends the next turn asks again, and one more failure starts another window at once (a success clears it).

Over MAX_AUDIO_S: the server gets the LAST MAX_AUDIO_S of the turn (the end of what was said is what the reply answers),
the start is dropped and the stats say how much (cut_ms); the local fallback still gets the whole turn.
"""
import base64
import http.client
import json
import logging
import os
import re
import secrets
import socket
import threading
import time

from .audio import BYTES_PER_S, FRAME_BYTES
from .interfaces import Heard
from .stt import ThreadedSttStream
from .text import QTYPES
from .tts import _endpoint, _open_connection

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
MAX_AUDIO_S = 30                   # the protocol's limit; a smaller max_audio_s from /v1/health wins
MAX_HINTS = 64
MAX_HINT_CHARS = 64                # a longer hint is dropped, not cut: half a phrase would steer the model wrong
FAIL_LIMIT = 3                     # failures in a row that start the back-off
BACKOFF_S = 60.0                   # how long the server is not asked after FAIL_LIMIT failures in a row
MIN_BYTES = BYTES_PER_S // 10      # under 0.1 s there is nothing to send (the server answers 400 to empty audio)
MAX_REPLY_BYTES = 64 * 1024        # a transcript reply is small; more is a broken server
LOCAL_WAIT_S = 30.0                # the most the fallback waits for the local engine (the session gives up sooner)
LOCAL_POLL_S = 0.01
SETTING = "stt_remote_ok"
LEAVES = "the caller's audio"
NOUN = "the speech to text server"



# A whole answer that is only a yes or a no, as the ear writes it ("No.", "yes", "Yeah!").
_BARE_YES_NO = re.compile(r"(?i)(?:yes|yeah|yep|yup|no|nope|nah)[.!?]?")


class _NoHint:
    """The stream as _transcribe_remote reads it, with no question type: the yes_no cross-check's second request."""
    qtype = None

    def __init__(self, stream):
        object.__setattr__(self, "_s", stream)

    def __getattr__(self, name):
        return getattr(self._s, name)

    def __setattr__(self, name, value):
        setattr(self._s, name, value)            # _conn lands on the real stream, so a cancel reaches this request


class LocalEngineError(Exception):
    """The local fallback engine answered with an error event (its type name is in the message, never words)."""


def safe_name(name):
    """The server's engine name for a printed line: short, plain characters only (it is the server's text, not ours)."""
    s = re.sub(r"[^A-Za-z0-9 ._+()-]", "", str(name or ""))[:40].strip()
    return s or "an unnamed engine"


def split_hints(prompt=None, hints=()):
    """The hint list sent with a turn: whisper_prompt split on ", " (the talk command joins the brief's hints with it;
    "1,000" stays one hint), else the page's phrases. At most MAX_HINTS items of at most MAX_HINT_CHARS characters."""
    items = [h.strip() for h in prompt.split(", ")] if prompt else [str(h).strip() for h in hints]
    return [h for h in items if h and len(h) <= MAX_HINT_CHARS][:MAX_HINTS]


class RemoteSttStream(ThreadedSttStream):
    """A turn's stream. cancel() also shuts the in-flight request's socket and cancels a running local fallback, so a
    stale turn frees the server and the CPU at once; a reply that still arrives is dropped (ThreadedSttStream._run)."""

    def __init__(self):
        super().__init__(None)
        self._conn = None
        self._local = None
        self.qtype = None               # the type of question just asked (text.QTYPES); the session sets it before finish()

    def cancelled(self):
        return self._cancelled.is_set()

    def cancel(self):
        super().cancel()
        conn, local = self._conn, self._local
        sock = getattr(conn, "sock", None)              # read once: http.client may set it to None at any moment
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if local is not None:
            try:
                local.cancel()
            except Exception:
                pass


class RemoteStt:
    takes_hints = True                 # the pager gives its phrases through open_pager(hints=...)

    def __init__(self, url, local, remote_ok=False, timeout_s=3.0, prompt="", local_name="local", clock=None):
        try:
            self._u = _endpoint(url, remote_ok, noun=NOUN, setting=SETTING, leaves=LEAVES)    # raises ValueError
        except ValueError as e:
            raise ValueError(str(e)) from None
        host = self._u.hostname or ""
        self.leaves_machine = not (host == "localhost" or _is_loopback(host))
        self._prefix = self._u.path.rstrip("/")
        self.local, self.local_name = local, local_name
        self.timeout_s = float(timeout_s)
        self.prompt = (prompt or "").strip()
        self._now = clock or time.monotonic
        self._lock = threading.Lock()
        self._fails = 0                 # failures in a row
        self._skip_until = None         # the back-off window's end, on self._now's clock
        self.max_audio_s = MAX_AUDIO_S
        self.server_engine = None
        self.remote_turns = 0           # turns the server answered
        self.remote_fallbacks = 0       # turns the server failed, transcribed locally
        self.remote_skipped = 0         # turns sent straight to the local engine during a back-off
        self.detail = ""
        if hasattr(local, "call_started"):  # the fallback keeps warm if it can (Parakeet); only then, since the self
            self.call_started, self.call_ended = local.call_started, local.call_ended    # check times engines that have it

    # ---- start-up: one health GET for the engines line (never fails the build; the self check is the gate)
    def describe(self):
        h = self.health()
        where = "on another machine of yours" if self.leaves_machine else "on a speech server on this machine"
        if h.get("ok"):
            what = f"{h['engine']} {where}"
            if not h.get("ready"):
                what += " (not ready yet)"
        else:
            what = f"a speech server {where} that did not answer at start ({h.get('why', 'no answer')})"
        self.detail = f"{what}; fallback {self.local_name}"
        return self.detail

    def health(self):
        """{"ok", "ready", "version", "engine", "max_audio_s", "ms", "why"} from GET /v1/health. Fixed words only."""
        t0 = time.monotonic()
        try:
            status, data = self._request("GET", "/v1/health", None)
        except Exception as e:
            return {"ok": False, "why": _reason(e)}
        ms = round((time.monotonic() - t0) * 1000)
        if status != 200:
            return {"ok": False, "why": f"status {status}", "ms": ms}
        try:
            body = json.loads(data)
        except ValueError:
            body = None
        if not isinstance(body, dict) or body.get("ok") is not True:
            return {"ok": False, "why": "not a health reply", "ms": ms}
        out = {"ok": True, "ms": ms, "engine": safe_name(body.get("engine")), "ready": body.get("ready") is True,
               "version": body.get("version")}
        m = body.get("max_audio_s")
        if isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= MAX_AUDIO_S:
            out["max_audio_s"] = self.max_audio_s = m
        self.server_engine = out["engine"]
        return out

    # ---- the SpeechToText interface
    def open(self):
        return self._stream(split_hints(self.prompt), pager=None)

    def open_pager(self, nbest=1, hints=()):
        """whisper_prompt, when set, replaces the page's phrases (as for Whisper)."""
        return self._stream(split_hints(self.prompt, hints), pager=(nbest, tuple(hints)))

    def _stream(self, hints, pager):
        stream = RemoteSttStream()
        stream._transcribe = lambda pcm: self._turn(pcm, stream, hints, pager)
        return stream

    # ---- one committed turn, on the stream's worker thread
    def _turn(self, pcm, stream, hints, pager=None):
        pcm = pcm[:len(pcm) // 2 * 2]
        if len(pcm) < MIN_BYTES:
            return Heard("", stats={"remote": "too_short"})
        with self._lock:
            skipping = self._skip_until is not None and self._now() < self._skip_until
            if skipping:
                self.remote_skipped += 1
        if skipping:
            return self._local_turn(pcm, stream, pager, {"remote": "backoff"})
        keep = self.max_audio_s * BYTES_PER_S
        send, cut_ms = (pcm[-keep:], (len(pcm) - keep) * 1000 // BYTES_PER_S) if len(pcm) > keep else (pcm, 0)
        if cut_ms:
            log.warning("stt remote: turn over %d s, sent the last %d s (%d ms dropped from the start)",
                        self.max_audio_s, self.max_audio_s, cut_ms)
        t0 = time.monotonic()
        text, why, reply = self._transcribe_remote(send, hints, stream)
        ms = round((time.monotonic() - t0) * 1000)
        if stream.cancelled():
            return ""                   # stale: no fallback, no count; the stream drops whatever is returned
        if why is None:
            with self._lock:
                self._fails, self._skip_until = 0, None
                self.remote_turns += 1
            stats = {"remote": "ok", "remote_ms": ms}
            for k in ("ms", "audio_ms"):
                if isinstance(reply.get(k), int) and not isinstance(reply.get(k), bool):
                    stats["server_" + k] = reply[k]
            if cut_ms:
                stats["cut_ms"] = cut_ms
            return Heard(text, stats=stats)
        with self._lock:
            self._fails += 1
            self.remote_fallbacks += 1
            n, fails = self.remote_fallbacks, self._fails
            tripped = fails >= FAIL_LIMIT
            if tripped:
                self._skip_until = self._now() + BACKOFF_S
        log.warning("stt remote: fallback %d (%s, %d ms, %d in a row); this turn used the local engine", n, why, ms, fails)
        if tripped:
            log.warning("stt remote: %d failures in a row; the local engine is used for %d s", fails, int(BACKOFF_S))
        return self._local_turn(pcm, stream, pager, {"remote": "fallback", "remote_why": why})

    def _transcribe_remote(self, pcm, hints, stream):
        """(text, None, reply) on a well-formed 200, else (None, fixed reason, None). Never raises."""
        rid = secrets.token_hex(8)
        body = {"pcm_b64": base64.b64encode(pcm).decode("ascii"), "id": rid}
        if hints:
            body["hints"] = hints
        if stream.qtype in QTYPES:
            body["qtype"] = stream.qtype
        try:
            status, data = self._request("POST", "/v1/transcribe", json.dumps(body).encode("utf-8"), stream)
        except Exception as e:
            return None, _reason(e), None
        if status != 200:
            return None, f"status {status}", None
        try:
            reply = json.loads(data)
        except ValueError:
            return None, "bad reply", None
        if not isinstance(reply, dict) or not isinstance(reply.get("text"), str):
            return None, "bad reply", None
        if "id" in reply and reply["id"] != rid:
            return None, "bad reply", None              # another turn's answer
        text = reply["text"].strip()
        if body.get("qtype") == "yes_no" and _BARE_YES_NO.fullmatch(text):
            # live owner call m1203-solo-linux-12: "Hello?" came back as "No." under the yes_no hint (free: "Hello?").
            # A bare yes or no under that hint is checked once without it; the free reading wins when it is
            # something else. Costs one more request on short yes/no answers only.
            free = self._transcribe_remote(pcm, hints, _NoHint(stream))
            if free[0] and not _BARE_YES_NO.fullmatch(free[0]):
                log.info("stt remote: the yes_no hint gave a bare yes or no; the free reading differs and is used")
                return free[0], None, dict(free[2], hint_overruled=True)
        return text, None, reply

    def _request(self, method, path, body, stream=None):
        """(status, body bytes). One connection per request, closed after; the whole exchange within timeout_s."""
        deadline = time.monotonic() + self.timeout_s
        conn = _open_connection(self._u, self.timeout_s)
        try:
            conn.connect()
            conn.sock.settimeout(max(0.001, deadline - time.monotonic()))     # the send gets what is left, not a fresh timeout
            if stream is not None:
                stream._conn = conn
                if stream.cancelled():
                    raise ConnectionAbortedError()
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, self._prefix + path, body=body, headers=headers)
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError()
            conn.sock.settimeout(left)
            resp = conn.getresponse()
            data = resp.read(MAX_REPLY_BYTES + 1)
            if len(data) > MAX_REPLY_BYTES:
                raise http.client.HTTPException()
            if time.monotonic() > deadline:
                raise TimeoutError()
            return resp.status, data
        finally:
            if stream is not None:
                stream._conn = None
            conn.close()

    def _local_turn(self, pcm, stream, pager, note):
        """Transcribe with the local engine through its own stream (any engine works), waiting on this worker thread.
        For the pager, the local engine is opened the way pager._open_stt opens one (hints only to a takes_hints engine)."""
        open_pager = getattr(self.local, "open_pager", None)
        if pager is not None and open_pager and getattr(self.local, "takes_hints", False):
            s = open_pager(nbest=pager[0], hints=pager[1])
        elif pager is not None and open_pager:
            s = open_pager(nbest=pager[0])
        else:
            s = self.local.open()
        s.voice_s = stream.voice_s
        stream._local = s
        try:
            if stream.cancelled():
                return ""
            for i in range(0, len(pcm), FRAME_BYTES):
                s.feed(pcm[i:i + FRAME_BYTES])
            s.finish()
            end = time.monotonic() + LOCAL_WAIT_S
            while time.monotonic() < end:
                if stream.cancelled():
                    return ""
                for ev in s.poll():
                    if ev.kind == "final":
                        return Heard(ev.text, ev.alts, ev.unknown, {**(ev.stats or {}), **note})
                    if ev.kind == "error":
                        raise LocalEngineError(ev.why or "error")
                time.sleep(LOCAL_POLL_S)
            raise TimeoutError()
        finally:
            stream._local = None
            s.cancel()


def _is_loopback(host):
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _reason(e):
    """Fixed words for a failed request, from the exception's type only (its text may carry the address)."""
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(e, ConnectionRefusedError):
        return "refused"
    if isinstance(e, http.client.HTTPException):
        return "bad reply"
    if isinstance(e, OSError):
        return "connection"
    return type(e).__name__


def describe_local(name, cfg):
    """The fallback's short name for the engines line: "whisper base.en", "vosk", "parakeet". Never a path."""
    if name == "whisper":
        return f"whisper {os.path.basename(str(cfg.whisper_model).rstrip('/'))}"
    return name
