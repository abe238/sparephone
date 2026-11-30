"""Run the real faster-whisper adapter and the pager's real matcher on synthesized phone-band audio. No phone, no
call, no service; it writes nothing (audio stays in memory; macOS `say` output goes to a temp folder that is deleted).

  .venv-whisper/bin/python tools/whisper_realcheck.py --model /path/to/tiny.en [--model /path/to/base.en] [--threads 2]

Voices: the local speech server (POST /v1/audio/speech/stream, raw 16-bit mono PCM, rate in X-Sample-Rate) and macOS
`say`. Each clip is band-limited to 300 to 3400 Hz, taken to 8 kHz, mu-law companded and expanded, and returned to
16 kHz, then padded with 0.3 s of quiet on both sides like a listening window. The timing part reports wall time of
one transcription per window length (median of 10); on a busy machine the numbers are upper bounds.
"""
import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sparephone import pager  # noqa: E402
from sparephone.voice import audio, stt_whisper  # noqa: E402

SERVER = "http://127.0.0.1:8084/v1/audio/speech/stream"
PHRASES = ["rollback", "roll back", "leave it", "yes roll back", "yes, leave it", "no",
           "a while back", "ball back", "robot", "hello"]
SAY_VOICES = ["Samantha", "Fred"]
CHOICES = pager.parse_choices(["roll back", "leave it"])


def server_clip(text):
    req = urllib.request.Request(SERVER, json.dumps({"input": text}).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        rate = int(r.headers["X-Sample-Rate"])
        return np.frombuffer(r.read(), "<i2").astype(np.float64) / 32768.0, rate


def say_clip(voice, text, tmp):
    out = os.path.join(tmp, "s.wav")
    subprocess.run(["say", "-v", voice, "-o", out, "--data-format=LEI16@16000", text], check=True)
    with wave.open(out) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float64) / 32768.0
        return x, w.getframerate()


def phone(x, rate):
    """band-limit 300 to 3400 Hz, 8 kHz, mu-law, back to 16 kHz (all in memory)."""
    n = len(x)
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1 / rate)
    spec[(f < 300) | (f > 3400)] = 0
    y = np.fft.irfft(spec, n)
    t8 = np.arange(0, n / rate, 1 / 8000)
    y8 = np.interp(t8, np.arange(n) / rate, y)
    y8 = y8 / max(1e-9, np.abs(y8).max()) * 0.7
    mu = 255.0
    c = np.sign(y8) * np.log1p(mu * np.abs(y8)) / np.log1p(mu)
    c = np.round(c * 127) / 127
    y8 = np.sign(c) * np.expm1(np.abs(c) * np.log1p(mu)) / mu
    t16 = np.arange(0, len(y8) / 8000, 1 / 16000)
    return np.interp(t16, np.arange(len(y8)) / 8000, y8)


def to_pcm(x):
    return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()


def window(x):
    pad = np.zeros(int(0.3 * 16000))
    return to_pcm(np.concatenate([pad, x, pad]))


def voiced_s(pcm, floor=500):
    n = audio.FRAME_BYTES
    return sum(audio.rms(pcm[i:i + n]) >= floor for i in range(0, len(pcm) - n + 1, n)) * audio.FRAME_S


def decide(text):
    kind, idx, _ = pager.classify_nbest([text], CHOICES)
    choose = CHOICES[idx].phrase if kind == "match" else "nothing"
    return choose, pager.confirm_nbest([text], 0, CHOICES)


def timings(eng, clip, threads):
    for sec in (0.6, 2.5):
        x = np.tile(clip, 8)[: int(sec * 16000)]
        pcm = to_pcm(x)
        ts = []
        for _ in range(10):
            t0 = time.monotonic()
            eng._heard(pcm, 1.0)
            ts.append(time.monotonic() - t0)
        print(f"timing {sec} s window: median {statistics.median(ts):.2f} s, min {min(ts):.2f}, "
              f"max {max(ts):.2f} (10 runs, {threads} threads, machine not idle)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", action="append", required=True)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--no-timing", action="store_true")
    a = ap.parse_args()
    tmp = tempfile.mkdtemp()
    try:
        clips = []
        for p in PHRASES:
            x, r = server_clip(p)
            clips.append((p, "server", phone(x, r)))
            for v in SAY_VOICES:
                x, r = say_clip(v, p, tmp)
                clips.append((p, v, phone(x, r)))
        clips.append(("(1 s silence)", "-", np.zeros(16000)))
        clips.append(("(1 s low noise)", "-", np.random.default_rng(1).normal(0, 0.004, 16000)))
        for m in a.model:
            eng = stt_whisper.WhisperStt(m, threads=a.threads)
            print(f"\n== {os.path.basename(m.rstrip('/'))}: {eng.detail}")
            print(f"{'phrase':<18}{'voice':<9}{'heard':<26}{'choose':<11}{'confirm(pending roll back)':<28}numbers")
            bad = 0
            for p, v, x in clips:
                pcm = window(x)
                h = eng._heard(pcm, voiced_s(pcm))
                choose, conf = decide(h.text)
                st = h.stats or {}
                nums = f"ns={st.get('no_speech_prob')} lp={st.get('avg_logprob')} {st.get('rejected', '')}"
                print(f"{p:<18}{v:<9}{h.text!r:<26}{choose:<11}{conf:<28}{nums}")
                want = {"rollback": "roll back", "roll back": "roll back", "leave it": "leave it"}.get(p)
                if (want and choose != want) or (not want and choose != "nothing" and not p.startswith(("yes", "no"))):
                    bad += 1
                if p.startswith("(") and h.text:
                    bad += 1
            print(f"-- unexpected results: {bad}")
            if not a.no_timing:
                timings(eng, clips[0][2], a.threads)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
