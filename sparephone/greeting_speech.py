"""The spoken greeting, rendered to 16 kHz mono s16le PCM: the owner's local speech server (Phonon) when it answers,
else flite, else (on a Mac without flite) the built-in `say`. Shared by the Linux and Mac backends (moved here from
backend_dbus.py, which imports D-Bus and cannot load on a Mac)."""
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time

from . import paths
from .voicemail import greeting_whole, spoken_len, voiced_s

log = logging.getLogger("sparephone")

RATE, CHANNELS, FORMAT = 16000, 1, "s16le"


_speech_cache = {}
SPEECH_SERVER = "http://127.0.0.1:8084"      # the owner's local speech server (Phonon), if one runs: THIS machine only
SPEECH_SERVER_TIMEOUT = 6.0                  # for the whole greeting; a slow or absent server means flite


def _resample_to_rate(pcm, rate_in):
    """s16le mono at rate_in -> s16le mono at RATE, linear interpolation (a greeting, not music)."""
    import array
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    if rate_in == RATE or not a:
        out = a
    else:
        n = int(len(a) * RATE / rate_in)
        step = rate_in / RATE
        out = array.array("h", bytes(2 * n))
        last = len(a) - 1
        for i in range(n):
            x = i * step
            j = int(x)
            f = x - j
            out[i] = int(a[j] + (a[min(j + 1, last)] - a[j]) * f)
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def _server_speech(text, base=SPEECH_SERVER, timeout=SPEECH_SERVER_TIMEOUT, opener=None, floor=False):
    """The greeting in the owner's own voice, from the local speech server, as 16 kHz PCM; None when there is no
    server, it is slow, or anything about its answer is off (then flite speaks). With `floor` (voicemail on), also
    None for a render under the voiced-length floor; without it, as before voicemail. Loopback only: the address is
    fixed, so the greeting text never leaves this machine. Never raises."""
    import json
    import urllib.request
    try:
        req = urllib.request.Request(base + "/v1/audio/speech/stream", data=json.dumps({"input": text}).encode(),
                                     headers={"content-type": "application/json"})
        deadline = time.monotonic() + timeout
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            rate = int(resp.headers.get("X-Sample-Rate") or 0)
            if not 8000 <= rate <= 48000:
                return None
            chunks, size = [], 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > rate * 2 * 60 or time.monotonic() > deadline:      # a minute of audio, or too slow
                    return None
        pcm = _resample_to_rate(b"".join(chunks), rate)
        if len(pcm) < RATE // 5 * 2:                                          # under 0.2 s is not a greeting
            return None
        if floor and not greeting_whole(text, pcm):
            # A 200 that ends early (0.3 s of a 6 s notice, or padded with silence) would be cached and played to
            # every caller: flite instead
            log.warning("the speech server's greeting was cut short (%.1f s voiced, %.1f s in all, for %d characters);"
                        " flite speaks it", voiced_s(pcm), len(pcm) / (RATE * 2), spoken_len(text))
            return None
        return pcm
    except Exception:
        return None


def _flite_speech(text):
    if shutil.which("flite") is None and shutil.which("say") is not None:
        return _say_speech(text)                 # a Mac: flite is rarely installed, `say` always is
    d = paths.ensure_private_dir(paths.runtime_dir())
    fd, wav = tempfile.mkstemp(dir=d, suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(["flite", "-t", text, "-o", wav], check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", wav, "-f", FORMAT,
                               "-ac", str(CHANNELS), "-ar", str(RATE), "-"],
                              check=True, timeout=30, capture_output=True).stdout
    except FileNotFoundError as e:
        raise RuntimeError(f"text-to-speech not available ({e.filename} missing)") from None
    finally:
        os.unlink(wav)


def _say_speech(text):
    """macOS's built-in voice, the last fallback on a Mac. The greeting is not secret, so it may appear in argv."""
    d = paths.ensure_private_dir(paths.runtime_dir())
    fd, aiff = tempfile.mkstemp(dir=d, suffix=".aiff")
    os.close(fd)
    try:
        subprocess.run(["say", "-o", aiff, text], check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", aiff, "-f", FORMAT,
                               "-ac", str(CHANNELS), "-ar", str(RATE), "-"],
                              check=True, timeout=30, capture_output=True).stdout
    except FileNotFoundError as e:
        raise RuntimeError(f"text-to-speech not available ({e.filename} missing)") from None
    finally:
        os.unlink(aiff)


def render_speech(text, voice="auto", floor=False):
    """Text -> raw s16le 16 kHz mono PCM, cached in memory per voice and floor. voice "auto": the local speech server
    (Phonon) when it answers, else flite; "flite": flite only. `floor` (voicemail on): the server's render must reach
    the voiced-length floor; a render cached without it is never used with it. The greeting is not secret, so it may
    appear in flite's argv; with the speech server it goes to this machine's loopback address only."""
    key = (voice, text, bool(floor))
    if key in _speech_cache:
        return _speech_cache[key]
    pcm = _server_speech(text, floor=bool(floor)) if voice == "auto" else None
    used = "the local speech server"
    if pcm is None:
        pcm, used = _flite_speech(text), ("flite" if shutil.which("flite") else "say")
    log.info("greeting voice: %s", used)
    _speech_cache[key] = pcm
    return pcm
