#!/usr/bin/env python3
"""Compare speech-to-text engines on YOUR voice, with no call: how often does each hear each phrase?

    python3 tools/pager_compare.py recording.wav --say "roll back" --say "leave it" --say yes --repeat 4 \
        [--config voice-small.toml --config voice-large.toml]

recording.wav: 16 kHz mono 16 bit, you saying the phrases in the order given by --say, the whole round
repeated --repeat times, with a short pause between phrases. Each phrase is cut out by its pauses (the count must
match), squeezed to telephone bandwidth in memory (300 to 3400 Hz, 8 kHz, back to 16 kHz), and given to every engine
named by a --config (a voice.toml; none given means the one voice.toml in use). Each engine is run the way the pager
runs it: plain transcription, and N-best if the engine offers it (optional capability `open_pager`).

It reads the file you name and prints a table; it writes nothing. The words of your own recording are shown only
with --show-words. A phrase called "yes" counts as heard when a yes word is in the answer; every other phrase is a
choice and counts as heard when the pager's matcher selects exactly that choice ("wrong" is a different choice).
"""
import argparse
import array
import math
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sparephone import pager  # noqa: E402
from sparephone.voice import audio  # noqa: E402

RATE = audio.RATE


def read_wav(path):
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise SystemExit("the recording must be 16 kHz mono 16 bit (for example: sox in.wav -r 16000 -c 1 -b 16 out.wav)")
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    return list(a)


def _biquad(x, b, a):
    y, x1, x2, y1, y2 = [], 0.0, 0.0, 0.0, 0.0
    for v in x:
        o = b[0] * v + b[1] * x1 + b[2] * x2 - a[1] * y1 - a[2] * y2
        y.append(o)
        x2, x1, y2, y1 = x1, v, y1, o
    return y


def _rbj(kind, f0, rate=RATE, q=0.7071):
    w = 2 * math.pi * f0 / rate
    al = math.sin(w) / (2 * q)
    c = math.cos(w)
    a0 = 1 + al
    if kind == "low":
        b = [(1 - c) / 2, 1 - c, (1 - c) / 2]
    else:
        b = [(1 + c) / 2, -(1 + c), (1 + c) / 2]
    return [x / a0 for x in b], [1.0, -2 * c / a0, (1 - al) / a0]


def telephone(samples):
    """Band-limit to 300 to 3400 Hz (two biquads each side), take every second sample (8 kHz), and interpolate back
    to 16 kHz: what the recognizer gets from a phone line. Same length out as in."""
    x = [float(v) for v in samples]
    for kind, f in (("high", 300), ("high", 300), ("low", 3400), ("low", 3400)):
        b, a = _rbj(kind, f)
        x = _biquad(x, b, a)
    low = x[::2]
    out = []
    for i, v in enumerate(low):
        nxt = low[i + 1] if i + 1 < len(low) else v
        out += [v, (v + nxt) / 2]
    out = out[:len(samples)]
    return [max(-32768, min(32767, int(v))) for v in out]


def segment(samples, min_pause_s=0.4, min_voice_s=0.15):
    """The voiced stretches of a recording, cut at pauses: [(start, end)] in samples."""
    n = RATE // 50
    rms = [math.sqrt(sum(v * v for v in samples[i:i + n]) / n) for i in range(0, len(samples) - n + 1, n)]
    if not rms:
        return []
    thr = max(rms) * 0.08
    voiced = [r > thr for r in rms]
    segs, start, quiet = [], None, 0
    for i, v in enumerate(voiced):
        if v:
            if start is None:
                start = i
            quiet = 0
        elif start is not None:
            quiet += 1
            if quiet * 0.02 >= min_pause_s:
                segs.append((start, i - quiet + 1))
                start, quiet = None, 0
    if start is not None:
        segs.append((start, len(voiced) - quiet))
    return [(a * n, b * n) for a, b in segs if (b - a) * 0.02 >= min_voice_s]


def _frames(samples):
    pcm = array.array("h", samples).tobytes()
    return [pcm[i:i + audio.FRAME_BYTES].ljust(audio.FRAME_BYTES, b"\0") for i in range(0, len(pcm), audio.FRAME_BYTES)]


def transcribe(engine, samples, nbest=None, timeout_s=30.0):
    """(top text, [alternative texts]) from an engine's stream; the N-best stream when `nbest` and the engine has
    one. The same interface the pager uses (open / open_pager)."""
    opener = getattr(engine, "open_pager", None) if nbest else None
    stream = opener(nbest=nbest) if opener else engine.open()
    for f in _frames(samples):
        stream.feed(f)
    stream.finish()
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        for ev in stream.poll():
            if ev.kind == "final":
                alts = [a[0] for a in (ev.alts or ())] or [ev.text]
                return ev.text, alts
            if ev.kind == "error":
                return "", []
        time.sleep(0.01)
    return "", []


def verdict(phrase, top, alts, choices, use_nbest):
    """"hit", "wrong" or "miss" for one utterance."""
    if phrase == "yes":
        words = set(pager.normalize(" ".join(alts if use_nbest else [top])).split())
        return "hit" if words & pager.YES_WORDS else "miss"
    want = choices.index(phrase)
    if use_nbest:
        kind, idx, _ = pager.classify_nbest(alts, pager.parse_choices(choices))
    else:
        kind, idx = pager.classify_answer(top, pager.parse_choices(choices))
    if kind != "match":
        return "miss"
    return "hit" if idx == want else "wrong"


def compare(samples, phrases, repeat, engines, nbest=5, show_words=False, squeeze=True):
    """The table as a list of lines. engines: [(name, engine)]."""
    segs = segment(samples)
    need = len(phrases) * repeat
    if len(segs) != need:
        raise SystemExit(f"found {len(segs)} separate phrases in the recording, expected {need} "
                         f"({len(phrases)} phrases x {repeat}); leave about half a second between them")
    choices = [p for p in phrases if p != "yes"]
    clips = [(phrases[i % len(phrases)], samples[a:b]) for i, (a, b) in enumerate(segs)]
    rows = {}
    words = []
    for name, eng in engines:
        for mode in ("plain", "nbest"):
            if mode == "nbest" and not hasattr(eng, "open_pager"):
                continue
            for phrase, clip in clips:
                sig = telephone(clip) if squeeze else clip
                top, alts = transcribe(eng, sig, nbest if mode == "nbest" else None)
                v = verdict(phrase, top, alts, choices, mode == "nbest")
                r = rows.setdefault((name, mode), {}).setdefault(phrase, [0, 0, 0])
                r[("hit", "wrong", "miss").index(v)] += 1
                if show_words:
                    words.append(f"{name} {mode} {phrase!r}: {top!r}" + (f" alts {alts[1:]}" if len(alts) > 1 else ""))
    out = [f"{'engine / mode':<28}" + "".join(f"{p:>16}" for p in phrases)]
    for (name, mode), per in rows.items():
        cells = []
        for p in phrases:
            h, w, m = per.get(p, [0, 0, 0])
            cells.append(f"{h}/{h + w + m}" + (f" ({w} wrong)" if w else ""))
        out.append(f"{name + ' ' + mode:<28}" + "".join(f"{c:>16}" for c in cells))
    return out + words


def main(argv=None, engines=None, out=print):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("wav")
    p.add_argument("--say", action="append", required=True, help="a phrase in the recording, in order")
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--config", action="append", default=[], help="a voice.toml to run (default: the one in use)")
    p.add_argument("--nbest", type=int, default=5)
    p.add_argument("--no-squeeze", action="store_true", help="skip the telephone band-limiting")
    p.add_argument("--show-words", action="store_true", help="also print what each engine heard")
    a = p.parse_args(argv)
    if engines is None:
        from sparephone.voice import config as cfgmod
        from sparephone.voice import engines as enginemod
        engines = []
        for path in (a.config or [None]):
            cfg = cfgmod.load(path)
            engines.append((Path(path).stem if path else cfg.stt, enginemod.pick_stt(cfg).engine))
    for line in compare(read_wav(a.wav), a.say, a.repeat, engines, a.nbest, a.show_words, not a.no_squeeze):
        out(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
