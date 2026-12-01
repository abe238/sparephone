"""Text-to-speech adapters. The session sees only TextToSpeech / TtsStream (interfaces.py).

SentenceTtsStream runs one sentence at a time on a worker thread through a `synth(text, cancelled)`
generator of PCM chunks. Adapters are HTTP clients of a speech service on THIS machine (a loopback address is
enforced by default: the words of a call are not sent anywhere else). `tts_remote_ok = true` in voice.toml is the one
explicit opt-in for a speech server on another machine (see _endpoint). Nothing here is vendored.

Generic service shape (HttpTts), documented in the code:
    POST <tts_url>   Content-Type: application/json   X-Request-Id: <id>
         {"text": "...", "voice": "..." (omitted when empty), "sample_rate": 16000, "request_id": "<id>"}
    200  raw 16 kHz mono s16le (audio/L16, audio/pcm or application/octet-stream), or a 16 kHz mono 16 bit WAV;
         the body may stream.
    cancel: the client closes the connection; if tts_cancel_url is set it also POSTs {"request_id": "<id>"} there.

Phonon shape (PhononTts), the OpenAI-style speech server in docs/SPEECH-LINUX.md:
    POST <base>/v1/audio/speech/stream   {"input": "...", "voice": "..." (omitted when empty)}
         [Authorization: Bearer <token>   only when a token is set in the environment]
    200  raw s16le mono PCM, chunked, the sample rate in the X-Sample-Rate header (24000 for Phonon); resampled
         to 16 kHz in memory. cancel: the client closes the connection and the server stops between chunks.
    probe: GET <base>/health once at start (engines.py), never per sentence.
"""
import http.client
import ipaddress
import json
import os
import queue
import socket
import ssl
import stat
import struct
import threading
import time
import urllib.parse
import uuid

from .audio import RATE, Resampler

MAX_FIRST_AUDIO_SAMPLES = 500           # the per-engine list of first-audio times is trimmed to this


class SentenceTtsStream:
    """`first_audio_ms`: per sentence, milliseconds from the moment its synthesis started to its first audio
    (so it includes connecting to the speech service). `sink`, when given, is a list the engine owns that gets
    the same numbers, so the session can report them after the stream is gone."""

    def __init__(self, synth, on_cancel=None, sink=None):
        self._synth, self._on_cancel = synth, on_cancel
        self.first_audio_ms = []
        self._sink = sink
        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._buf = bytearray()
        self.sentence_bytes = []
        self.failed = False
        self.error = ""                  # the exception's type name when failed (never its text), for the debug log
        self._finished = False
        self._worker_done = False
        self._cancelled = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def push(self, text):
        self._q.put(text)

    def finish(self):
        self._finished = True
        self._q.put(None)

    def _run(self):
        total, carry = 0, b""
        try:
            while not self._cancelled.is_set():
                text = self._q.get()
                if text is None:
                    break
                t0, first = time.monotonic(), True
                for chunk in self._synth(text, self._cancelled):
                    if self._cancelled.is_set():
                        return
                    if first and chunk:
                        first = False
                        self._note_first_audio(round((time.monotonic() - t0) * 1000))
                    chunk = carry + chunk
                    chunk, carry = chunk[:len(chunk) // 2 * 2], chunk[len(chunk) // 2 * 2:]
                    total += len(chunk)
                    with self._lock:
                        self._buf += chunk
                with self._lock:
                    self.sentence_bytes.append(total)
        except Exception as e:
            if not self._cancelled.is_set():
                self.error = type(e).__name__
                self.failed = True
        finally:
            self._worker_done = True

    def _note_first_audio(self, ms):
        self.first_audio_ms.append(ms)
        if self._sink is not None:
            self._sink.append(ms)
            if len(self._sink) > MAX_FIRST_AUDIO_SAMPLES:
                del self._sink[:MAX_FIRST_AUDIO_SAMPLES // 5]

    def read(self, n):
        with self._lock:
            out = bytes(self._buf[:n])
            del self._buf[:n]
        return out

    @property
    def done(self):
        with self._lock:
            return (self._finished and self._worker_done and not self._buf and not self.failed
                    and not self._cancelled.is_set())

    def cancel(self):
        self._cancelled.set()
        with self._lock:
            self._buf.clear()
        self._q.put(None)
        if self._on_cancel:
            self._on_cancel()


def _loopback(url):
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    ok = host == "localhost"
    if not ok:
        try:
            ok = ipaddress.ip_address(host).is_loopback
        except ValueError:
            ok = False
    if u.scheme != "http" or not ok:
        raise ValueError("the speech service must be an http address on this machine (127.0.0.1, ::1 or localhost)")
    return u


_TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")          # carrier-grade NAT range, which a tailnet uses


def _endpoint(url, remote_ok=False, noun="the speech service", setting="tts_remote_ok",
              leaves="the words to be spoken", doc="docs/SPEECH-LINUX.md"):
    """Validate a speech service address and return its parts. The messages are fixed wording: they never
    repeat the address (it may carry a name the owner would rather not see in a log).

    Default (remote_ok False): an http address on this machine only, as before.
    remote_ok True (the owner's explicit `tts_remote_ok = true`): the words to be spoken leave this machine for
    that server, so plain http is accepted only for an IP address in a private, link-local or tailnet range
    (a host NAME could resolve anywhere), and https is accepted for any host with certificate checking. A
    user name or password inside the address, a query string and any other scheme are refused.

    `noun`, `setting`, `leaves` and `doc` only change the wording, so the model address (brain.py,
    `ollama_remote_ok`) is held to the same rules as a speech server."""
    u = urllib.parse.urlsplit(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"{noun} address must start with http:// or https:// and name a host")
    if u.username is not None or u.password is not None or u.query or u.fragment:
        raise ValueError(f"{noun} address must not carry a user name, password, query or fragment")
    host = u.hostname
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if host == "localhost" or (ip is not None and ip.is_loopback):
        if u.scheme != "http":
            raise ValueError(f"{noun} must be an http address on this machine (127.0.0.1, ::1 or localhost)")
        return u
    if not remote_ok:
        raise ValueError(f"{noun} must be an http address on this machine (127.0.0.1, ::1 or localhost); "
                         f"to use a server on another machine set {setting} = true in voice.toml "
                         f"({leaves} then leave this machine; see {doc})")
    if u.scheme == "https":
        return u
    private = ip is not None and (ip.is_private or ip.is_link_local or (ip.version == 4 and ip in _TAILNET_V4))
    if not private:
        raise ValueError("plain http to another machine is allowed only to a private, link-local or tailnet IP "
                         "address; use https for any other host")
    return u


def _open_connection(u, timeout=30):
    """An http.client connection for an address _endpoint accepted. https verifies the certificate and the name."""
    if u.scheme == "https":
        return http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout,
                                           context=ssl.create_default_context())
    return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)


def load_token(environ=None):
    """The bearer token for a speech server that needs one: the environment variable PHONON_SPEECH_TOKEN, or the
    file named by PHONON_SPEECH_TOKEN_FILE (a regular file you own, mode 0600). Empty string when neither is
    set. The value is never put in an error, a log line or voice.toml; errors say only what is wrong."""
    env = os.environ if environ is None else environ
    tok = env.get("PHONON_SPEECH_TOKEN", "")
    if not tok and env.get("PHONON_SPEECH_TOKEN_FILE"):
        path = env["PHONON_SPEECH_TOKEN_FILE"]
        try:
            with open(path, "rb") as f:                  # read only
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                    raise ValueError("the speech token file must be a regular file you own with mode 0600 "
                                     "(chmod 600 it)")
                if st.st_size > 4096:
                    raise ValueError("the speech token file is too large to be a token")
                tok = f.read(4097).decode("utf-8", "replace")
        except OSError:
            raise ValueError("PHONON_SPEECH_TOKEN_FILE cannot be read") from None
    tok = tok.strip()
    if tok and not (tok.isascii() and tok.isprintable() and " " not in tok):
        raise ValueError("the speech token must be one printable ASCII word (no spaces or line breaks)")
    return tok


def read_wav_header(resp):
    """Consume a WAV header from a response; accept only 16 kHz mono 16 bit PCM. The data size may be
    unknown (streamed), so the rest of the body is audio."""
    head = resp.read(12)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        raise ValueError("not a WAV")
    while True:
        h = resp.read(8)
        if len(h) < 8:
            raise ValueError("WAV without data")
        cid, size = h[:4], struct.unpack("<I", h[4:])[0]
        if cid == b"data":
            return
        body = resp.read(size + (size & 1))
        if cid == b"fmt ":
            fmt, ch, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            if (fmt, ch, rate, bits) != (1, 1, RATE, 16):
                raise ValueError("the speech service must return 16 kHz mono 16 bit audio")


class _HttpEngine:
    def __init__(self, url, cancel_url="", remote_ok=False):
        self._u = _endpoint(url, remote_ok)
        self._cancel_u = _endpoint(cancel_url, remote_ok) if cancel_url else None
        self._live = {}                                  # request id -> connection
        self._lock = threading.Lock()
        self.first_audio_ms = []                         # one number per sentence spoken, see SentenceTtsStream

    def open(self):
        return SentenceTtsStream(self._synth, self._cancel, sink=self.first_audio_ms)

    def _open_connection(self, u, timeout=30):
        return _open_connection(u, timeout)

    def _post(self, u, body, rid):
        conn = self._open_connection(u)
        with self._lock:
            self._live[rid] = conn
        conn.request("POST", u.path or "/", json.dumps(body).encode(),
                     {"Content-Type": "application/json", "X-Request-Id": rid})
        return conn, conn.getresponse()

    def _forget(self, rid):
        with self._lock:
            conn = self._live.pop(rid, None)
        if conn:
            conn.close()

    def _cancel(self):
        with self._lock:
            live = dict(self._live)
        for rid, conn in live.items():
            try:
                if conn.sock is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)   # wakes a read that is blocked in another thread
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            if self._cancel_u:
                threading.Thread(target=self._send_cancel, args=(rid,), daemon=True).start()

    def _send_cancel(self, rid):
        try:
            conn = self._open_connection(self._cancel_u, 2)
            conn.request("POST", self._cancel_u.path or "/", json.dumps({"request_id": rid}).encode(),
                         {"Content-Type": "application/json"})
            conn.getresponse().read()
            conn.close()
        except OSError:
            pass


class HttpTts(_HttpEngine):
    """Any local speech service that follows the generic shape above."""

    def __init__(self, url, voice="", cancel_url="", remote_ok=False):
        super().__init__(url, cancel_url, remote_ok)
        self.voice = voice

    def _synth(self, text, cancelled):
        rid = uuid.uuid4().hex
        body = {"text": text, "sample_rate": RATE, "request_id": rid}
        if self.voice:
            body["voice"] = self.voice
        try:
            _, resp = self._post(self._u, body, rid)
            if resp.status != 200:
                raise RuntimeError(f"speech service answered {resp.status}")
            if "wav" in (resp.getheader("Content-Type") or "").lower():
                read_wav_header(resp)
            while chunk := resp.read(3200):
                yield chunk
        finally:
            self._forget(rid)


class PhononTts(_HttpEngine):
    """The local Phonon speech server (OpenAI-style, docs/SPEECH-LINUX.md). Uses its streaming endpoint, so the
    first audio plays while the rest is still being made, and turns the server's 24 kHz audio into 16 kHz mono
    in memory (no ffmpeg, no file). Only the text and the voice name are sent, plus a bearer token when one is
    configured (load_token)."""

    STREAM_PATH = "/v1/audio/speech/stream"

    def __init__(self, url="http://127.0.0.1:8084", voice="", remote_ok=False):
        u = _endpoint(url, remote_ok)
        prefix = u.path.rstrip("/")
        for suffix in (self.STREAM_PATH, "/v1/audio/speech"):          # the whole-WAV address still works
            if prefix.endswith(suffix):
                prefix = prefix[:-len(suffix)]
                break
        super().__init__(u._replace(path=prefix + self.STREAM_PATH).geturl(), remote_ok=remote_ok)
        self._health = u._replace(path=prefix + "/health").geturl()
        self.voice = voice
        self._token = load_token()

    @property
    def health_url(self):
        return self._health

    def _synth(self, text, cancelled):
        rid = uuid.uuid4().hex
        body = {"input": text}
        if self.voice:
            body["voice"] = self.voice
        headers = {"Authorization": "Bearer " + self._token} if self._token else {}
        try:
            _, resp = self._post_phonon(body, rid, headers)
            if resp.status != 200:
                raise RuntimeError(f"speech service answered {resp.status}")
            try:
                rate = int(resp.getheader("X-Sample-Rate") or "")
            except ValueError:
                rate = 0
            if not 8000 <= rate <= 48000:
                raise RuntimeError("the speech service did not say a usable sample rate")
            fmt = (resp.getheader("X-Audio-Format") or "pcm_s16le;channels=1").lower().replace(" ", "")
            if not fmt.startswith("pcm_s16le") or "channels=1" not in fmt:
                raise RuntimeError("the speech service did not send 16 bit mono audio")
            conv = None if rate == RATE else Resampler(rate)
            total = 0
            while chunk := resp.read1(4096):
                total += len(chunk)
                out = conv.feed(chunk) if conv else chunk
                if out:
                    yield out
            if not total:
                raise RuntimeError("the speech service sent no audio")
        finally:
            self._forget(rid)

    def _post_phonon(self, body, rid, headers):
        conn = self._open_connection(self._u)
        with self._lock:
            self._live[rid] = conn
        conn.request("POST", self._u.path, json.dumps(body).encode(),
                     {"Content-Type": "application/json", "Accept": "audio/pcm", **headers})
        return conn, conn.getresponse()
