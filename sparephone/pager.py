"""page the owner: one command phones ONLY the owner, says what happened, takes a spoken choice, returns it.

  sparephone page [--severity low|normal|high] --choice "roll back" --choice "leave it" [--json] "Build 412 failed"

A client of the phone service, like the voice agent (sparephone/voice/): it uses the control socket
(status, dial, wait_for_event, hangup, send_sms) and the two audio sockets, and nothing else. It adds no
operation and no power; the service's own limits (calls and texts per hour) count every call and text it makes.
Design: docs/PAGER.md.

The rules this file enforces, whatever the message or the owner's words say:
- the only target is the service's "owner" alias (OWNER below); there is no option, setting or argument that
  takes a number;
- no model: the talk is a fixed script. The owner's words are matched against the closed set of choices given
  on the command line, exactly (after normalizing), and a match is read back and needs a spoken "yes";
  anything else is a failed try, three failed tries end with "no answer";
- the first sentence is fixed text spoken by code: an automated call from the owner's own system, and its name;
- the message is data: cleaned, capped, spoken, never interpreted and never written to a log or a file;
- calls, texts and pages per hour are capped here too, and quiet hours let only severity "high" through.
"""
import argparse
import fcntl
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
import tomllib
import unicodedata
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

from . import client, envcompat, paths
from .voice import audio
from .voice import config as voicecfg
from .voice import debuglog
from .voice import engines as speechengines
from .voice import selfcheck
from .voice.line import LineError, ServiceLine, active_call
from .voice.text import ECHO_MIN_WORDS, NEGATIONS, YES_WORDS, clean_for_speech, normalize, sanitize_transcript, shared_run
from .voice.turns import Tracker

log = logging.getLogger("sparephone.pager")

OWNER = "owner"                         # the service's own alias; the only target this module ever names

EXIT_CONFIRMED = 0
EXIT_ERROR = 1                          # an unexpected failure; argparse's own usage error is 2
EXIT_NO_ANSWER = 10
EXIT_REFUSED = 11                       # a limit, quiet hours or the service's policy said no
EXIT_BUSY = 12                          # the line is in use by another call
EXIT_UNAVAILABLE = 13                   # the service, the audio or a speech engine is not there
EXIT_INTERRUPTED = 14                   # a signal (SIGTERM, SIGINT, SIGHUP) ended the run; its own call was hung up first
OUTCOMES = {"confirmed": EXIT_CONFIRMED, "no_answer": EXIT_NO_ANSWER, "refused": EXIT_REFUSED,
            "busy": EXIT_BUSY, "unavailable": EXIT_UNAVAILABLE, "interrupted": EXIT_INTERRUPTED}
STATUS_TIMEOUT_S = 1.5                  # the clean-up after a signal is bounded: a dead service never holds us
HANGUP_TIMEOUT_S = 2.5

SEVERITIES = ("low", "normal", "high")
MAX_CHOICES = 5
MAX_FORMS = 5
MAX_UTTERANCE_S = 20.0                  # longest single answer listened to once speech has started
YES_PHRASES = (("that's", "right"), ("thats", "right"))
NOT_CHOICES = YES_WORDS | {"no", "nope"}
# Word-level homophones a speech recognizer swaps on phone audio, for words a choice is likely to contain. Each
# entry is a pair that sounds the same; the table is tiny on purpose (a wrong entry makes the pager ASK the wrong
# question, and the read-back and the spoken yes are what stop an action). "leaf" for "leave" is NOT here: too far.
HOMOPHONES = {"roll": ("role",), "two": ("to", "too"), "four": ("for",), "one": ("won",), "right": ("write",)}
# One of these may sit between the two words of a two-word choice ("roll it back", "roll all back"): measured as
# the way a recognizer writes a said "rollback". Closed on purpose; nothing else is skipped, and a negation is never in it.
FILLERS = frozenset({"it", "that", "this", "all", "them", "the"})
_PHRASE_OK = re.compile(r"[A-Za-z0-9' -]{1,40}")
_NAME_OK = re.compile(r"[A-Za-z0-9' -]{1,40}")
_QUIET = re.compile(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})")


class PagerError(Exception):
    """A usage or settings problem. The text never holds the message."""


# ---------------------------------------------------------------- settings

@dataclass
class PagerConfig:
    agent_name: str = "your phone agent"     # spoken in the fixed first sentence
    calls_per_page: int = 2                  # 1..3
    texts_per_page: int = 1                  # 0..2
    pages_per_hour: int = 3                  # 1..10, counted in the pager's own state file
    retry_wait_s: float = 120.0              # 10..900, between a failed call and the next one
    ring_wait_s: float = 30.0                # 10..60: ring time before giving up (voicemail answers after this)
    answer_wait_s: float = 12.0              # 3..30: quiet allowed before a try counts as failed
    max_tries: int = 3                       # 1..3 answers per call
    call_max_s: float = 180.0                # 30..300: the longest one call may last
    max_message_chars: int = 300             # 20..300
    quiet_hours: str = ""                    # "22:00-07:00" local time; "" = none
    nbest: int = 5                           # 1..10 alternatives asked of the recognizer per answer (1 = top only)
    max_answer_s: float = 2.5                # 1.5..8: more voice than this in one window is not an answer (voicemail)
    silence_cap_s: float = 20.0              # 5..60: listening time with no voice since the last voice ends the page (silence_cap)
    long_speech_s: float = 30.0              # 5..120: far-side voice with no valid answer yet ends the page (long_speech)


_LIMITS = {"calls_per_page": (1, 3), "texts_per_page": (0, 2), "pages_per_hour": (1, 10),
           "retry_wait_s": (10, 900), "ring_wait_s": (10, 60), "answer_wait_s": (3, 30),
           "max_tries": (1, 3), "call_max_s": (30, 300), "max_message_chars": (20, 300),
           "nbest": (1, 10), "max_answer_s": (1.5, 8.0), "silence_cap_s": (5, 60), "long_speech_s": (5, 120)}


def config_path():
    env = envcompat.get("PAGER_CONFIG")
    return Path(env) if env else paths.config_file().with_name("pager.toml")


def config_from_dict(data):
    known = {f.name: f for f in fields(PagerConfig)}
    kw = {}
    for k, v in data.items():
        if k not in known:
            raise PagerError(f"pager settings: unknown setting {k}")    # a typo must not run with a default
        want = type(getattr(PagerConfig, k))
        if want is float and isinstance(v, int) and not isinstance(v, bool):
            v = float(v)
        if type(v) is not want:
            raise PagerError(f"pager settings: {k} must be a {want.__name__}")
        if k in _LIMITS and not _LIMITS[k][0] <= v <= _LIMITS[k][1]:
            raise PagerError(f"pager settings: {k} must be from {_LIMITS[k][0]} to {_LIMITS[k][1]}")
        kw[k] = v
    cfg = PagerConfig(**kw)
    if not _NAME_OK.fullmatch(cfg.agent_name) or not clean_for_speech(cfg.agent_name):
        raise PagerError("pager settings: agent_name is 1 to 40 letters, digits, spaces, apostrophes or hyphens")
    quiet_window(cfg.quiet_hours)
    return cfg


def load_config(path=None):
    path = Path(path) if path else config_path()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return config_from_dict({})
    except (tomllib.TOMLDecodeError, OSError):
        raise PagerError(f"pager settings: cannot read {path}") from None
    return config_from_dict(data)


def quiet_window(spec):
    """(start_minute, end_minute) of "HH:MM-HH:MM", or None for no quiet hours."""
    if not spec:
        return None
    m = _QUIET.fullmatch(spec.strip())
    if not m:
        raise PagerError("pager settings: quiet_hours is HH:MM-HH:MM, for example 22:00-07:00")
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59 or (h1, m1) == (h2, m2):
        raise PagerError("pager settings: quiet_hours needs two different valid times")
    return h1 * 60 + m1, h2 * 60 + m2


def in_quiet_hours(spec, wall_time):
    w = quiet_window(spec)
    if w is None:
        return False
    lt = time.localtime(wall_time)
    now = lt.tm_hour * 60 + lt.tm_min
    start, end = w
    return start <= now < end if start < end else (now >= start or now < end)


# ---------------------------------------------------------------- the message and the choices

def clean_message(raw, limit):
    """(text, was_cut). Control and format characters become spaces, whitespace collapses, the length is capped."""
    s = "".join(" " if unicodedata.category(c).startswith("C") else c for c in raw or "")
    s = " ".join(s.split())
    if len(s) > limit:
        return s[:limit].rstrip(), True
    return s, False


@dataclass(frozen=True)
class Choice:
    phrase: str                  # as written, spoken and printed
    forms: tuple                 # normalized phrase first, then the listed synonyms


def _squashed_variants(forms):
    """Every spelling the matcher takes for one choice, with the spaces removed ("roll back" and "rollback" are
    the same string), plus the forms where a word is swapped for a listed homophone ("role back")."""
    out = set()
    for f in forms:
        alts = [(w, *HOMOPHONES.get(w, ())) for w in f.split()]
        combos = [""]
        for opts in alts:
            combos = [c + o for c in combos for o in opts]
        out.update(combos)
    return out


def parse_choices(specs):
    """--choice "roll back" or --choice "roll back|revert|undo": the first part is spoken and printed, the
    others are accepted spellings of it. No form may be yes or no, and no two choices may share a spelling
    (spaces ignored, homophones included)."""
    if not 1 <= len(specs) <= MAX_CHOICES:
        raise PagerError(f"give 1 to {MAX_CHOICES} --choice options")
    out, seen, seen_sq = [], set(), set()
    for spec in specs:
        parts = [p.strip() for p in spec.split("|")]
        if not 1 <= len(parts) <= MAX_FORMS:
            raise PagerError(f"a choice has one phrase and at most {MAX_FORMS - 1} synonyms")
        forms = []
        for p in parts:
            if not _PHRASE_OK.fullmatch(p):
                raise PagerError("a choice is 1 to 40 letters, digits, spaces, apostrophes or hyphens")
            n = normalize(p)
            if not n or n in NOT_CHOICES or n in seen or n in forms:
                raise PagerError("choices must be different from each other and from yes and no")
            forms.append(n)
        sq = _squashed_variants(forms)
        if sq & seen_sq or any(f.replace(" ", "") in NOT_CHOICES for f in forms):
            raise PagerError("choices must be different from each other and from yes and no")
        seen.update(forms)
        seen_sq |= sq
        out.append(Choice(parts[0], tuple(forms)))
    return out


SHORT_WORD = 4                   # a one-word choice under this many letters is warned about


def choice_warnings(choices):
    """Warnings (never refusals) for choices a recognizer is likely to mishear, shown by --dry-run: a single short
    word (any form of a choice, synonyms included) and two choices that end on the same word. They come from the
    measured numbers in docs/PAGER.md, "Choosing phrases the recognizer hears well". Phrases are the owner's own
    words from the command line; the message is never part of this."""
    out = []
    for c in choices:
        short = [f for f in c.forms if len(f.split()) == 1 and len(f) < SHORT_WORD]
        if short:
            out.append(f'the choice "{c.phrase}" is one short word ({short[0]}): a recognizer often mishears or drops '
                       "it; use two distinct words")
    ends = {}
    for c in choices:
        last = c.forms[0].split()[-1]
        if len(c.forms[0].split()) > 1:
            ends.setdefault(last, []).append(c.phrase)
    for last, phrases in ends.items():
        if len(phrases) > 1:
            out.append(f'the choices {" and ".join(chr(34) + p + chr(34) for p in phrases)} both end in "{last}": '
                       "they sound alike; end them on different words")
    return out


def hint_phrases(choices, pending=None):
    """The words a recognizer that takes hints (Whisper's initial prompt) is given for the page: every form of every
    choice (the phrase and its synonyms, as the matcher normalizes them), the joined spelling of a two-word form
    where it reads as one word ("rollback", but not "leaveit": the second word is a filler), then yes and no.
    At the read-back, "yes, <the pending choice>" as well. Vosk is never given this (_open_stt)."""
    out = []
    for c in choices:
        for f in c.forms:
            words = f.split()
            out.append(f)
            if len(words) == 2 and words[1] not in FILLERS:
                out.append("".join(words))
    out += ["yes", "no"]
    if pending is not None:
        out.append(f"yes, {choices[pending].forms[0]}")
    return list(dict.fromkeys(out))


def _hits(tokens, choices):
    """[(choice index, start, end)]: every run of whole words in `tokens` that is one choice spelling once the
    spaces are removed. A hit inside a longer hit of another choice is dropped ("roll" inside "roll back")."""
    found = []
    for i, c in enumerate(choices):
        want = _squashed_variants(c.forms)
        longest = max(len(w) for w in want)
        for a in range(len(tokens)):
            joined = ""
            for b in range(a, len(tokens)):
                joined += tokens[b]
                if len(joined) > longest:
                    break
                if joined in want:
                    found.append((i, a, b + 1))
        for f in c.forms:                  # two words with one filler between them: "roll it back"
            w = f.split()
            if len(w) != 2:
                continue
            first, second = (w[0], *HOMOPHONES.get(w[0], ())), (w[1], *HOMOPHONES.get(w[1], ()))
            for a in range(len(tokens) - 2):
                if tokens[a] in first and tokens[a + 1] in FILLERS and tokens[a + 2] in second:
                    found.append((i, a, a + 3))
    found = list(dict.fromkeys(found))
    return [h for h in found
            if not any(o[0] != h[0] and o[1] <= h[1] and h[2] <= o[2] and (o[1], o[2]) != (h[1], h[2])
                       for o in found)]


def _outside(tokens, hits):
    """The words not covered by any hit: what is left to look for a no or a yes in. A choice may itself
    contain "stop" or "wait"; those words belong to the choice."""
    covered = {k for _, a, b in hits for k in range(a, b)}
    return [t for k, t in enumerate(tokens) if k not in covered]


def classify_answer(text, choices):
    """("match", index) when the transcript holds exactly one of the choices (whole words, anywhere in it, said
    once or repeated) and no no, not, never, cancel, wait, stop outside it. Otherwise ("empty" | "negated" |
    "ambiguous" | "none", None): a transcript with two different choices, or a choice and a negation, is a
    failed try, never a guess. The read-back and the spoken yes are what protect the action; this only has to
    be good enough to ask the right question."""
    tokens = normalize(text).split()
    if not tokens:
        return "empty", None
    hits = _hits(tokens, choices)
    if NEGATIONS & set(_outside(tokens, hits)):
        return "negated", None
    which = {h[0] for h in hits}
    if len(which) > 1:
        return "ambiguous", None
    if not which:
        return "none", None
    return "match", which.pop()


def match_choice(text, choices):
    """Index of the one choice the transcript holds, else None (see classify_answer)."""
    kind, idx = classify_answer(text, choices)
    return idx if kind == "match" else None


def _confirm_kind(text, pending, choices):
    """What one transcript says at the read-back: "deny" (a no, a negation or a different choice); "yes" (a yes
    word AND the pending choice again, in the same answer); "repeat" (only one of the two: a bare yes, or the
    choice without a yes); "none". A recognizer on this phone line turned a said "no" into "yeah", "yep" or "yup"
    in 6 of 24 offline runs, so one short yes word alone never confirms."""
    tokens = normalize(text).split()
    if not tokens:
        return "none"
    hits = _hits(tokens, choices)
    rest = _outside(tokens, hits)
    if NEGATIONS & set(rest) or any(h[0] != pending for h in hits):
        return "deny"
    said_yes = bool(YES_WORDS & set(rest)) or any(tuple(rest[k:k + 2]) in YES_PHRASES for k in range(len(rest)))
    if said_yes and hits:
        return "yes"
    return "repeat" if (said_yes or hits) else "none"


def confirm_verdict(text, pending, choices):
    """"yes" only for a yes word plus the pending choice; "repeat" for a bare yes or the choice without a yes;
    "no" for everything else (see _confirm_kind)."""
    kind = _confirm_kind(text, pending, choices)
    return kind if kind in ("yes", "repeat") else "no"


def classify_nbest(texts, choices):
    """classify_answer over the recognizer's N-best list (best first). A choice is selected when exactly one
    choice appears across the alternatives and no alternative holds a different choice, two choices or a
    negation. Returns (kind, index, rank): rank is the 1-based position of the first alternative that held it."""
    seen, rank = {}, None
    for r, t in enumerate(texts, 1):
        kind, idx = classify_answer(t, choices)
        if kind in ("negated", "ambiguous"):
            return kind, None, None
        if kind == "match":
            seen.setdefault(idx, r)
    if len(seen) > 1:
        return "ambiguous", None, None
    if seen:
        (idx, rank), = seen.items()
        return "match", idx, rank
    return ("empty" if not any(normalize(t) for t in texts) else "none"), None, None


def confirm_nbest(texts, pending, choices):
    """_confirm_kind over the N-best list: any alternative that denies (a no, a negation, another choice) makes it
    a no; otherwise an alternative holding a yes word AND the pending choice is a yes; otherwise any alternative
    with just one of them is a repeat; otherwise no."""
    kinds = [_confirm_kind(t, pending, choices) for t in texts]
    if "deny" in kinds:
        return "no"
    return "yes" if "yes" in kinds else ("repeat" if "repeat" in kinds else "no")


# ---------------------------------------------------------------- the pager's own state

class PagerState:
    """pager.json in the service's state directory, mode 0600: the start times of recent pages, nothing else
    (no message, no choice, no number). Read and written under an exclusive lock."""

    def __init__(self, path):
        self.path = Path(path)

    def _open(self):
        paths.ensure_private_dir(self.path.parent)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    @staticmethod
    def _read(fd, now):
        os.lseek(fd, 0, os.SEEK_SET)
        raw = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            raw += chunk
        if not raw.strip():
            return []
        try:
            data = json.loads(raw)
            stamps = data["pages"]
            if not isinstance(stamps, list) or not all(isinstance(t, (int, float)) and not isinstance(t, bool)
                                                       for t in stamps):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise PagerError("the pager's state file is damaged; delete it to start counting again") from None
        return [t for t in stamps if now - 3600 < t <= now + 60]

    def allowed(self, now, limit):
        fd = self._open()
        try:
            return len(self._read(fd, now)) < limit
        finally:
            os.close(fd)

    def take(self, now, limit):
        """Record a page if fewer than `limit` started in the last hour. True when it was recorded."""
        fd = self._open()
        try:
            stamps = self._read(fd, now)
            if len(stamps) >= limit:
                return False
            stamps.append(round(now, 1))
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, json.dumps({"pages": stamps}).encode())
            return True
        finally:
            os.close(fd)


# ---------------------------------------------------------------- the spoken script

class _Speech:
    def __init__(self, tts, then, now):
        self.tts, self.then = tts, then          # then: "listen" or "end"
        self.opener = False                      # it begins with the opener, vcfg.opener (Dialog._say)
        self.relinked = False                    # a relink came while it played: its opener may not have been heard
        self.buf = bytearray()
        self.frames_out = 0
        self.tts_t = now


# No received frame this long while listening: the reader or the service stalled. Measured: the service's receive
# socket delivers frames continuously, also in silence, in bursts of about 128 ms (several frames at once, then up
# to about 130 ms of nothing), so this must stay above about 0.3 s or an ordinary burst gap would fire it. A relink
# is NOT a gap (the service's recorder keeps sending zeros while it re-makes the phone's edges): it is detected by
# the service's own `audio.relinked` event (Dialog.relinks), never by this timer.
GAP_S = 0.4
MAX_RELINK_REPEATS = 2                           # free repeats per call after a relink, so a flapping link cannot hold the call
RELINK_POLL_S = 0.25                             # how often the event is read between 20 ms steps (timeout 0, never a wait)
RELINK_OPENER_LATE_S = 0.6                       # a relink seen this soon after the opener played may have cut it (a poll late)
RELINK_POLL_TIMEOUT_S = 0.3                      # the control socket's own limit for that read; a failure backs off
END_SILENCE_MS = 900                             # quiet after an answer before it is read (voice default 600 cuts "roll ... back")
TALKOVER_RMS = 1000                              # real speech is 1000 to 8000. The pager's own echo stayed under 430 on a handset;
                                                 # on a speakerphone it was measured at a median of about 1400 (2026-11-30), so
                                                 # this floor does not tell echo from speech on every phone
TALKOVER_FRAMES = 15                             # 300 ms of loud audio while the pager is still speaking: a talk-over
LEVEL_OK_RMS = 1000                              # a received peak below this is a line too quiet for speech


class TryRecord:
    """What one try looked like, in numbers and one outcome word. Never a word that was said or heard."""

    def __init__(self):
        self.spoke_s = 0.0
        self.listened_s = 0.0
        self.voiced_frames = 0
        self.first_voice_s = None            # seconds after the listening window opened (a very early one is echo)
        self.rx_peak = 0
        self.rx_sum = 0
        self.rx_n = 0
        self.words = 0
        self.gap = False
        self.echo_peak = 0                   # loudest received frame while the pager was speaking or settling
        self.talkover = False                # the owner spoke before the prompt ended
        self.relinked = False                # the phone reopened its audio link during this try (it may be clipped)
        self.alternatives = 0                # N-best size of the last answer (numbers only)
        self.match_rank = None               # rank of the alternative a choice was found in
        self.loud_frames = 0                 # frames at talk-over level while the pager was speaking
        self.first_loud_s = None             # seconds into the prompt when the first one came
        self.keys = 0                        # key presses counted in this try's listening windows
        self.key_choice = False              # the choice (or the confirmation) came from a key
        self.too_long = False                # more voice than a short answer: not an answer
        self.heard = []                      # ONLY with --debug-heard: (top text, alternatives); never in as_dict
        self.echo_ignored = 0                # transcripts that were the pager's own prompt coming back
        self.outcome = None

    def as_dict(self):
        return {"outcome": self.outcome, "spoke_s": round(self.spoke_s, 1), "listened_s": round(self.listened_s, 1),
                "voice_detected": self.voiced_frames > 0, "voice_s": round(self.voiced_frames * audio.FRAME_S, 1),
                "first_voice_s": None if self.first_voice_s is None else round(self.first_voice_s, 1),
                "rx_peak": self.rx_peak, "rx_avg": self.rx_sum // self.rx_n if self.rx_n else 0,
                "words": self.words, "gap": self.gap, "echo_peak": self.echo_peak, "talkover": self.talkover,
                "relinked": self.relinked, "alternatives": self.alternatives, "match_rank": self.match_rank,
                "loud_while_speaking_s": round(self.loud_frames * audio.FRAME_S, 1),
                "first_loud_s": None if self.first_loud_s is None else round(self.first_loud_s, 1),
                "speaking_audio": ("talk-over likely" if self.loud_frames >= TALKOVER_FRAMES else
                                   "brief loud burst" if self.loud_frames else "echo only"),
                "too_long": self.too_long, "keys": self.keys, "echo_ignored": self.echo_ignored}


class Dialog:
    """One answered call: say the fixed script, listen, match, read back, need a yes. Driven by step() from one
    thread, with every part (line, speech to text, text to speech, voice detector, clock) injected, like
    voice.session.CallSession, whose fakes the tests use. Nothing here is interruptible: it speaks, then listens.

    result: None while running, then ("confirmed", index) or ("no_answer", reason). The words heard and the
    words spoken are never logged; the log lines hold counts and fixed words only. `tries_log` holds one
    TryRecord per try (numbers and an outcome word)."""

    def __init__(self, *, line, stt, tts, vad, vcfg, pcfg, clock, spoken_message, choices, relinks=None,
                 dbg=None, keys=None):
        self.keys = keys                     # a key source (see make_key_source) or None: speech only
        self.dbg = dbg                       # a debuglog.DebugCall, or None: debug mode is off
        self._speech_t0 = 0.0
        self.line, self.stt_engine, self.tts, self.vad = line, stt, tts, vad
        self.relink_count = relinks or (lambda: 0)      # how many audio.relinked events this call has had so far
        self.relinks_total = 0
        self._relinks_seen = 0
        self._relink_repeats = 0             # free repeats used (at most MAX_RELINK_REPEATS)
        self._clipped = False                # a relink hit the prompt or the window being worked on
        self.vcfg, self.pcfg, self.clock = vcfg, pcfg, clock
        self.spoken_message, self.choices = spoken_message, choices
        self.tracker = Tracker()
        self.phase = "choose"                # "choose" then "confirm"
        self.tries = 0                       # failed tries so far that count toward max_tries
        self.pending = None                  # the choice index waiting for a yes
        self.result = None
        self.done = False
        self.state = "idle"                  # saying | settling | listening
        self.sp = None
        self.stt = None
        self.stt_t = 0.0
        self.settle_until = 0.0
        self.settle_then = "listen"
        self.listen_t = 0.0
        self.t0 = clock.now()
        self._lead_frames = max(0, vcfg.lead_ms // audio.FRAME_MS)
        self.play_end = 0.0                  # when everything written so far has played out (the paced write clock)
        self.opener_played_at = None         # the intro (the opener first) has played: from here heard audio may be kept
        self.listen_started = []             # (clock time, play_end at that moment): the listen-start trace
        self.silent_streak = 0               # silent tries in a row (only the first counts toward the three)
        self._gap_used = False               # one repeat per call is free after a hiccup in the received audio
        self._last_rx = 0.0
        self._detach_seen = getattr(line, "detach_count", 0)
        self._rec = None
        self.tries_log = []
        self.first_write_t = None
        self.tts_first_audio_ms = []
        self.tts_read_bytes = 0
        self.frames_out = 0
        self._prompt = []                    # the words of the prompt just spoken, to recognize its echo
        self._talk = 0                       # loud received frames while speaking or settling
        self._talkover_used = False
        self._end_frames = max(vcfg.end_silence_frames, END_SILENCE_MS // audio.FRAME_MS)
        # The two pager-side caps (settings silence_cap_s, long_speech_s). Both count LISTENING time only, so the
        # pager's own speech never feeds them, and the clock starts when the first prompt has finished.
        self._sil_s = 0.0                    # listening time since the last voice; a voice, a key or a re-ask after speech resets it
        self._sil_last = None
        self._voice_s = 0.0                  # far-side voice heard with no valid answer yet; a matched choice resets it

    def _opener_played(self, now=None):
        at = self.opener_played_at
        return at is not None and (self.clock.now() if now is None else now) >= at

    def _d(self, kind, **fields):
        if "normalized" in fields and not self._opener_played():
            fields = dict(fields, normalized=None, pre_opener=True)   # heard words before the opener played: never kept
        if self.dbg is not None:
            self.dbg.record(kind, **fields)

    # ---- the script (all fixed text; only the message and the owner-written phrases are filled in) ----
    def _options(self):
        phrases = [c.phrase for c in self.choices]
        return phrases[0] if len(phrases) == 1 else ", or ".join(phrases)

    def _intro(self):
        # the owner's rule (opener.py): every call opens with the configured opener (vcfg.opener: the service config's)
        out = [self.vcfg.opener, f"This is an automated call from {self.pcfg.agent_name}, which is your own system.",
               "Here is the message."]
        out += [s for s in self.spoken_message if s]
        out.append(self._ask_line("Your choices are", "Please say your choice now."))
        return out

    def _ask_line(self, lead, tail=""):
        """The choices as a prompt. With a keypad source each choice also names its key."""
        if self.keys is None:
            return f"{lead}: {self._options()}. {tail}".strip()
        keyed = " ".join(f"Say {c.phrase}, or press {i}." for i, c in enumerate(self.choices, 1))
        return f"{lead}. {keyed}"

    def _confirm_say(self, idx, lead):
        phrase = self.choices[idx].phrase
        if self.keys is None:
            # The phrase to say ends the prompt on purpose. With "Say: yes, roll back, to confirm." an owner who
            # repeated the whole instruction said a run of the prompt, and the echo rule dropped a real confirmation
            # (real call, 2026-11-30). Nothing follows the phrase now, so there is nothing extra to repeat.
            return f"{lead}If that is right, say: yes, {phrase}."
        return f"{lead}Say: yes, {phrase}, or press 1 to confirm. Press 2 to cancel."

    def _retry(self, unheard=False):
        lead = "I did not catch that." if unheard else "Sorry, that was not clear."
        if self.keys is not None:
            return [self._ask_line(lead)]
        return [f"{lead} Say {self._options()}."]

    # ---- the numbers ----
    def _r(self):
        if self._rec is None:
            self._rec = TryRecord()
        return self._rec

    def _finish_try(self, outcome):
        if self._rec is not None:
            self._rec.outcome = outcome
            self.tries_log.append(self._rec)
            self._rec = None

    def _open_outcome(self):
        r = self._rec
        if r.voiced_frames == 0:
            return "no_speech"
        return "speech_but_no_words" if r.words == 0 else "words_no_match"

    def abort(self):
        """The run is ending from outside (a signal): close the open try with what it has."""
        self._cancel()
        if self._rec is not None and (self._rec.spoke_s or self._rec.listened_s):
            self._finish_try(self._open_outcome())

    @property
    def tts_produced_s(self):
        return self.tts_read_bytes / audio.BYTES_PER_S

    @property
    def tts_written_s(self):
        return self.frames_out * audio.FRAME_S

    # ---- driving ----
    def start(self):
        self._say(self._intro(), "listen")

    def step(self):
        if self.done:
            return
        now = self.clock.now()
        if now - self.t0 > self.pcfg.call_max_s:
            self._end("max_call")
            return
        if self.line.closed():
            self._end("far_end")
            return
        self._check_relinks()
        frames = self.line.read_frames()
        if self.dbg is not None and self._opener_played(now):
            for f in frames:                 # heard before the opener played: live only, never kept
                self.dbg.audio("rx", f)
        if self.state in ("saying", "settling") and self.result is None:
            self._note_while_speaking(frames, now)
        if self.state == "saying":
            self._write(now)                 # the far side is not listened to while speaking (own echo)
        elif self.state == "settling":
            if now >= self.settle_until:
                self._listen(now)
        elif self.state == "listening":
            self._hear(frames, now)

    def _check_relinks(self):
        n = self.relink_count()
        if n <= self._relinks_seen:
            return
        self.relinks_total += n - self._relinks_seen
        self._relinks_seen = n
        # the owner's rule (opener.py): a relink while the opener played (or just after: the event is polled) means
        # it may not have been heard. The gate closes, and the next thing said starts with the opener again (_say).
        now = self.clock.now()
        if self.sp is not None and self.sp.opener:
            self.sp.relinked = True
        if self.opener_played_at is not None and now < self.opener_played_at + RELINK_OPENER_LATE_S:
            self.opener_played_at = None
            self._d("opener_relinked")
        if self.result is not None or self.settle_then == "end" and self.state != "listening":
            return                           # the goodbye or a result already in hand: nothing to repeat
        self._r().relinked = True
        if self._relink_repeats >= MAX_RELINK_REPEATS or self._clipped:
            return
        if self.state == "listening" and self.stt is None and not self.tracker.active:
            self._relink_repeat()            # nobody has started answering: ask again now
        else:
            self._clipped = True             # finish the sentence or the answer in hand, then ask again

    def _relink_repeat(self):
        """Ask the same question again without spending a try. Not counted: the prompt or the window was clipped."""
        self._clipped = False
        self._relink_repeats += 1
        self._close_listen(self.clock.now())
        self._say([self._confirm_say(self.pending, "")] if self.phase == "confirm" and self.pending is not None else
                  ["Sorry, I missed that. Say " + self._options() + "."], "listen")

    def _note_while_speaking(self, frames, now):
        """Audio received while the pager talks is never an answer, but its level is kept: its own echo stays under
        430, so 300 ms of loud audio means the owner spoke over the prompt (see _listen)."""
        rec = self._r()
        for f in frames:
            lvl = audio.rms(f)
            rec.echo_peak = max(rec.echo_peak, lvl)
            if lvl >= TALKOVER_RMS:
                self._talk += 1
                rec.loud_frames += 1
                if rec.first_loud_s is None:
                    rec.first_loud_s = now - self._speech_t0

    def _end(self, reason):
        if self.result is None:
            self.result = ("no_answer", reason)
            if reason == "speech_failed":
                self._r()
                self._finish_try("tts_error")
            else:
                self._close_listen(self.clock.now())
                if self._rec is not None and (self._rec.spoke_s or self._rec.listened_s):
                    self._finish_try("audio_gone" if reason == "far_end" else self._open_outcome())
        self._cancel()
        self.done = True
        log.info("dialog ended tries=%d kind=%s", self.tries, self.result[0])

    def _cancel(self):
        if self.sp is not None and self.sp.tts is not None:
            self.sp.tts.cancel()
        if self.stt is not None:
            self.stt.cancel()
        self.sp = self.stt = None

    # ---- speaking ----
    def _say(self, sentences, then):
        now = self.clock.now()
        sentences = list(sentences)
        if self.opener_played_at is None and (not sentences or sentences[0] != self.vcfg.opener):
            sentences.insert(0, self.vcfg.opener)   # not heard yet (a relink cut it): said first again
        try:
            tts = self.tts.open()
            for s in sentences:
                tts.push(s)
            tts.finish()
        except Exception as e:
            log.debug("tts open failed: %s", type(e).__name__)
            self._end("speech_failed")
            return
        self._d("said", sentences=list(sentences), then=then)
        self.sp = _Speech(tts, then, now)
        self.sp.opener = sentences[0] == self.vcfg.opener
        self._prompt = normalize(" ".join(sentences)).split()
        self._speech_t0 = now
        self._talk = 0
        self.state = "saying"

    def _write(self, now):
        sp = self.sp
        if sp.tts.failed or (not sp.buf and not sp.tts.done and now - sp.tts_t > self.vcfg.tts_timeout_s):
            self._end("speech_failed")
            return
        while True:
            data = sp.tts.read(audio.FRAME_BYTES * 50)
            if not data:
                break
            sp.buf += data
            self.tts_read_bytes += len(data)
            sp.tts_t = now
        # Pace by the play clock: keep at most `lead` of audio written ahead of what has played (the service's
        # cushion has no upper bound, so a client that hands over 6 s at once makes it play 6 s). The old pacing
        # re-anchored every time the buffer ran dry, which for an engine that makes audio faster than real time
        # but not instantly (Phonon, about 4.5x) happened on every step and wrote it all at production speed.
        lead_s = max(self._lead_frames, 1) * audio.FRAME_S
        while max(self.play_end, now) - now < lead_s - 1e-9:
            if len(sp.buf) >= audio.FRAME_BYTES:
                frame = bytes(sp.buf[:audio.FRAME_BYTES])
                del sp.buf[:audio.FRAME_BYTES]
            elif sp.buf and sp.tts.done:
                frame = bytes(sp.buf).ljust(audio.FRAME_BYTES, b"\0")
                sp.buf.clear()
            else:
                break                        # nothing more yet; the cushion drains and writing resumes with the audio
            self.line.write(frame)
            if self.dbg is not None:
                self.dbg.audio("tx", frame)
            if self.first_write_t is None:
                self.first_write_t = now
            sp.frames_out += 1
            self.frames_out += 1
            if self.result is None:
                self._r().spoke_s += audio.FRAME_S
            self.play_end = max(self.play_end, now) + audio.FRAME_S      # the paced clock: when this frame has played
        self._maybe_spoken(sp, now)

    def _maybe_spoken(self, sp, now):
        if sp.buf or not sp.tts.done:
            return
        self.sp = None
        self.tts_first_audio_ms += list(getattr(sp.tts, "first_audio_ms", []))
        self._d("said_done", first_audio_ms=list(getattr(sp.tts, "first_audio_ms", [])),
                audio_s=round(sp.frames_out * audio.FRAME_S, 2))
        # listening opens drain_ms after the last audio has PLAYED (the paced write clock), never after the last
        # write call returned: a write is up to lead_ms ahead of the sound, and a burst can be further ahead
        self.settle_until = max(self.play_end, now) + self.vcfg.drain_ms / 1000
        if self.opener_played_at is None and sp.opener and not sp.relinked:
            self.opener_played_at = self.settle_until   # it began with the opener, and no relink can have cut it
        self.settle_then = sp.then
        self.state = "settling"

    # ---- listening ----
    def _listen(self, now):
        if self.settle_then == "end":
            self._end("goodbye")
            return
        if self._clipped and self.settle_then == "listen":
            self._relink_repeat()
            return
        if self._talk >= TALKOVER_FRAMES and not self._talkover_used and self.settle_then == "listen":
            self._talkover_used = True       # they spoke over the prompt and that audio was dropped: ask again, once
            self._talk = 0
            self._r().talkover = True
            self._say([self._confirm_say(self.pending, "")] if self.phase == "confirm" and self.pending is not None else
                      ["Sorry, I was still talking. Say " + self._options() + "."], "listen")
            return
        self.tracker.reset()
        if self.keys is not None and hasattr(self.keys, "reset"):
            self.keys.reset()
        self.stt = None
        self.listen_t = self._last_rx = self._sil_last = now
        self._detach_seen = getattr(self.line, "detach_count", 0)
        self.listen_started.append((now, self.play_end))
        self.state = "listening"

    def _close_listen(self, now):
        if self.state == "listening" and self.listen_t is not None:
            self._r().listened_s += max(0.0, now - self.listen_t)
            r = self._rec
            self._d("window", listened_s=round(now - self.listen_t, 2), voice_s=round(r.voiced_frames * audio.FRAME_S, 2),
                    first_voice_s=r.first_voice_s, rx_peak=r.rx_peak, rx_avg=r.rx_sum // r.rx_n if r.rx_n else 0,
                    talk_while_speaking_frames=self._talk)
            self.listen_t = None

    def _hear(self, frames, now):
        tr, cfg, rec = self.tracker, self.vcfg, self._r()
        if frames:
            self._last_rx = now
        elif now - self._last_rx > GAP_S and not rec.gap:
            rec.gap = True                   # the received audio stopped for a moment (a relink, a stall)
        if getattr(self.line, "detach_count", 0) != self._detach_seen:
            self._detach_seen = getattr(self.line, "detach_count", 0)
            rec.gap = True
        dt = 0.0 if self._sil_last is None else max(0.0, now - self._sil_last)
        self._sil_last = now
        voiced_now = False
        for f in frames:
            v = self.vad.is_speech(f)
            lvl = audio.rms(f)
            rec.rx_peak, rec.rx_sum, rec.rx_n = max(rec.rx_peak, lvl), rec.rx_sum + lvl, rec.rx_n + 1
            if v:
                voiced_now = True
                self._voice_s += audio.FRAME_S
                rec.voiced_frames += 1
                if rec.first_voice_s is None and self.listen_t is not None:
                    rec.first_voice_s = now - self.listen_t
            tr.feed(f, v)
            if self.keys is not None:
                for k in self.keys.feed(f) or ():
                    self._key_pressed(str(k), now)
                    if self.state != "listening":
                        return
        if voiced_now:
            self._sil_s = 0.0
        elif self.stt is None and not tr.active:
            self._sil_s += dt                # the owner may be mid-sentence (tr.active) or we may be waiting on the recognizer: not silence
        if self._sil_s >= self.pcfg.silence_cap_s:
            self._end("silence_cap")         # voicemail went quiet, or the phone was put down: do not hold the line to call_max_s
            return
        if self._voice_s >= self.pcfg.long_speech_s:
            self._end("long_speech")         # a greeting that never stops is not an owner
            return
        if self.stt is None:
            if tr.active and tr.speech_frames * audio.FRAME_S > self.pcfg.max_answer_s:
                # a long run of voice is a greeting, a voicemail or a conversation, never a short answer: not
                # sent to the recognizer, so a closed phrase list can never turn it into a choice or a yes
                self._close_listen(now)
                rec.too_long = True
                self._fail_try("too_long", now, "words_no_match")
                return
            if tr.active and tr.silence >= self._end_frames:
                if tr.speech_frames * audio.FRAME_MS < cfg.min_speech_ms:      # a click, not an answer
                    tr.reset()
                    return
                self._close_listen(now)
                try:
                    self.stt = self._open_stt()
                    if hasattr(self.stt, "voice_s"):
                        self.stt.voice_s = tr.speech_frames * audio.FRAME_S      # engines that guard invented text need it
                    for f in tr.frames:
                        self.stt.feed(f)
                    self.stt.finish()
                except Exception as e:
                    log.debug("stt open failed: %s", type(e).__name__)
                    self.stt = None
                    self._fail_try("stt", now, "stt_error")
                    return
                self.stt_t = now
            elif now - self.listen_t > self.pcfg.answer_wait_s + (MAX_UTTERANCE_S if tr.active else 0):
                self._close_listen(now)
                self._fail_try("silence", now, "no_speech" if rec.voiced_frames == 0 else "speech_but_no_words")
            return
        for ev in self.stt.poll():
            if ev.kind == "final":
                self._handle(sanitize_transcript(ev.text), now, ev)
                return
            if ev.kind == "error":
                self.stt = None
                self._fail_try("stt", now, "stt_error")
                return
        if now - self.stt_t > cfg.stt_timeout_s:
            self.stt.cancel()
            self.stt = None
            self._fail_try("stt_slow", now, "stt_error")

    def _open_stt(self):
        """N-best is an optional capability of an engine: one that has `open_pager(nbest=)` returns alternatives in
        its final event; any other engine is opened as usual and gives one transcript. The pager never asks an
        engine for a closed phrase list (unsafe on the small Vosk model, docs/PAGER.md). Only the matcher below,
        then the read-back and a spoken choice-plus-yes, decide anything."""
        pager_stream = getattr(self.stt_engine, "open_pager", None)
        if pager_stream and getattr(self.stt_engine, "takes_hints", False):
            # Whisper: the page's own phrases become its initial prompt (docs/SPEECH-LINUX.md). Vosk has no such
            # flag and is opened exactly as before.
            return pager_stream(nbest=self.pcfg.nbest,
                                hints=hint_phrases(self.choices, self.pending if self.phase == "confirm" else None))
        return pager_stream(nbest=self.pcfg.nbest) if pager_stream else self.stt_engine.open()

    def _is_echo(self, text):
        """The transcript is a run of the words the pager just said (its own prompt coming back down the line), not
        an answer. A bare choice or yes is never taken for echo: the whole transcript must not be one choice."""
        toks = normalize(text).split()
        n = len(toks)
        if n < ECHO_MIN_WORDS or shared_run(toks, self._prompt)[1] != n:      # the whole transcript, word for word
            return False
        hits = _hits(toks, self.choices)
        rest = _outside(toks, hits)
        # exactly one choice, with nothing around it but yes words: the answer itself ("yes roll back"), not echo
        return len({h[0] for h in hits}) != 1 or bool(set(rest) - YES_WORDS)

    def _heard(self, text, reason=None, alts=None, stats=None):
        extra = {"reason": reason} if reason else {}
        if stats:
            extra["stt_stats"] = dict(stats)       # the engine's own numbers for the window (Whisper: no_speech_prob, avg_logprob)
        if alts:
            extra["alternatives"] = [[t, sc] for t, sc in alts]
        if not self._opener_played():        # heard before the opener played (a relink cut it): used live, never kept
            self._d("heard", pre_opener=True, words=len(text.split()),
                    **{k: v for k, v in extra.items() if k != "alternatives"})
            return
        self._d("heard", text=text, words=len(text.split()), **extra)
        if self.dbg is not None:
            self.dbg.echo_heard(len(self.tries_log) + 1, text)

    def _handle(self, text, now, ev=None):
        self.stt = None
        rec = self._r()
        alts = [(sanitize_transcript(a[0]), a[1]) for a in (getattr(ev, "alts", ()) or ())]
        texts = [t for t, _ in alts if normalize(t)] or ([text] if text else [])
        if text and text not in texts:
            texts.insert(0, text)
        rec.alternatives = len(texts)
        self._heard(text, alts=alts, stats=getattr(ev, "stats", None))
        if rec.echo_ignored < 2 and self._is_echo(text):
            rec.echo_ignored += 1            # keep listening, the try is not spent
            self._d("decision", phase=self.phase, rule="echo_of_own_prompt", normalized=normalize(text))
            self.tracker.reset()
            self.listen_t = now
            return
        rec.words = len(text.split())
        if self.phase == "choose":
            kind, idx, rank = classify_nbest(texts, self.choices)
            rec.match_rank = rank
            self._d("decision", phase="choose", rule=kind, normalized=normalize(text), alternatives=len(texts),
                    rank=rank, choice=None if idx is None else self.choices[idx].phrase)
            if kind != "match":
                self._fail_try("no_match", now, "words_no_match" if text.split() else "speech_but_no_words")
                return
            self._to_read_back(idx)
            return
        verdict = confirm_nbest(texts, self.pending, self.choices) if self.pending is not None else "no"
        self._d("decision", phase="confirm", rule=verdict, normalized=normalize(text), alternatives=len(texts),
                choice=None if self.pending is None else self.choices[self.pending].phrase)
        if verdict == "yes":
            self._confirmed("confirmed")
            return
        if verdict == "repeat":              # a bare yes, or the choice without a yes: ask for both once more
            phrase = self.choices[self.pending].phrase
            self._fail_try("repeat", now, "matched_then_no_yes", keep=True,
                           prompt=[f"Please say: yes, {phrase}." if self.keys is None else
                                   self._confirm_say(self.pending, "Please. ")])
            return
        self._fail_try("not_confirmed", now, "matched_then_no_yes")

    def _to_read_back(self, idx):
        self.pending, self.phase = idx, "confirm"
        self._voice_s = 0.0                  # a choice was understood: that voice was an answer, not a greeting
        self._clipped = False                # the answer came through whole
        self._rec.words = 0                  # the confirm answer counts its own words
        self._say([self._confirm_say(idx, f"You said {self.choices[idx].phrase}. ")], "listen")

    def _confirmed(self, outcome):
        idx = self.pending
        self.result = ("confirmed", idx)
        self._finish_try(outcome)
        log.info("dialog confirmed index=%d tries=%d", idx, self.tries)
        self._say([f"Confirmed: {self.choices[idx].phrase}. Goodbye."], "end")

    # ---- the keypad (docs/PAGER.md, "Answer sources"): a key in a listening window beats speech in it ----
    def _key_pressed(self, key, now):
        """A key event in this window (only keys heard while listening reach here). In the choice step a digit is
        the choice at that position; at the read-back 1 confirms and 2 cancels. Anything else is ignored."""
        rec = self._r()
        rec.keys += 1
        self._sil_s = 0.0
        if self.stt is not None:
            self.stt.cancel()                # a key wins over speech in the same window
            self.stt = None
        self._close_listen(now)
        self.tracker.reset()
        self._d("key", phase=self.phase, key=key)
        if self.phase == "choose":
            if key.isdigit() and 1 <= int(key) <= len(self.choices):
                rec.key_choice = True
                self.silent_streak = 0
                self._to_read_back(int(key) - 1)
                return
            self.listen_t = now
            return
        if key == "1" and self.pending is not None:
            rec.key_choice = True
            self._confirmed("key_confirmed")
            return
        if key == "2":
            self._fail_try("key_cancel", now, "key_choice" if rec.key_choice else "matched_then_no_yes")
            return
        self.listen_t = now

    def _fail_try(self, why, now, outcome, prompt=None, keep=False):
        self._close_listen(now)
        if why in ("silence", "stt", "stt_slow"):
            self._heard("", reason=why)
        rec = self._r()
        counted = True
        if self._clipped and self._relink_repeats < MAX_RELINK_REPEATS:
            self._clipped = False            # a relink clipped this try: it is repeated, not counted
            self._relink_repeats += 1
            counted = False
        elif rec.gap and not self._gap_used:
            self._gap_used = True            # a hiccup in the received audio: this try is repeated, not counted
            counted = False
        elif why == "silence":
            self.silent_streak += 1
            counted = self.silent_streak == 1       # silence, then silence again: only the first counts
        if why != "silence":
            self.silent_streak = 0
        self._finish_try(outcome)
        if counted:
            self.tries += 1
        if not keep:
            self.pending, self.phase = None, "choose"
        self.tracker.reset()
        log.info("dialog failed try %d why=%s counted=%s", self.tries, why, counted)
        if self.tries >= self.pcfg.max_tries:
            self.result = ("no_answer", "no_valid_answer")
            self._say(["I did not get a clear answer. Goodbye."], "end")
        else:
            self._say(prompt or self._retry(unheard=why in ("silence", "stt", "stt_slow") or outcome == "speech_but_no_words"),
                      "listen")


# ---------------------------------------------------------------- the ladder

@dataclass
class PageResult:
    outcome: str = "no_answer"
    reason: str = ""
    choice_index: int = None
    calls: int = 0
    texts: int = 0
    tries: int = 0
    hangup_confirmed: bool = True
    call_durations_s: list = field(default_factory=list)
    total_s: float = 0.0
    diag: list = field(default_factory=list)         # one CallDiag per call dialed

    @property
    def exit_code(self):
        return OUTCOMES[self.outcome]


class Stop(Exception):
    """The ladder ends here with this outcome."""

    def __init__(self, outcome, reason):
        super().__init__(outcome)
        self.outcome, self.reason = outcome, reason


class Interrupted(BaseException):
    """A signal arrived. A BaseException so no `except Exception` on the way up swallows it; the signal handler
    only raises this, and the clean-up runs on the way out."""

    def __init__(self, signame):
        super().__init__(signame)
        self.signame = signame


class RelinkWatch:
    """The service's own signal that the phone reopened its audio link: the event `audio.relinked`, carrying the
    call id. Read with wait_for_event and timeout 0 (never a wait) from the dialog loop every RELINK_POLL_S; a read
    that fails (a slow or dead service) is not retried for two seconds, so it can never starve the 20 ms loop.
    Events for another call id are skipped. The status reply has no relink field, so there is no second source."""

    def __init__(self, ask, clock, call_id, since):
        self.ask, self.clock, self.call_id, self.since = ask, clock, call_id, since
        self.count = 0
        self._next = 0.0

    def poll(self):
        now = self.clock.now()
        if now < self._next:
            return
        self._next = now + RELINK_POLL_S
        for _ in range(8):                              # drain what is queued, bounded
            reply = self.ask("wait_for_event", {"types": ["audio.relinked"], "since": self.since, "timeout": 0,
                                                "call_id": self.call_id}, timeout=RELINK_POLL_TIMEOUT_S)
            if reply.get("down"):
                self._next = now + 2.0
                return
            ev = reply.get("event") if reply.get("status") == "ok" else None
            if not ev:
                self.since = reply.get("event_seq", self.since)
                return
            self.since = ev.get("seq", self.since)
            if ev.get("call_id") == self.call_id:
                self.count += 1


class CallDiag:
    """Numbers about one call, no content: the times between the steps of getting a call up, what each try
    looked like (Dialog.tries_log) and the speech engine's output against what was written to the line."""

    def __init__(self, n):
        self.n = n
        self.dial_to_active_s = None
        self.active_to_audio_s = None
        self.audio_to_first_write_s = None
        self.dialog = None
        self.line = None
        self.watch = None
        self.interrupted = False
        self.emitted = False

    def as_dict(self):
        d = self.dialog
        out = {"call": self.n, "dial_to_active_s": self.dial_to_active_s,
               "active_to_audio_s": self.active_to_audio_s, "audio_to_first_write_s": self.audio_to_first_write_s,
               "interrupted": self.interrupted, "relinks": d.relinks_total if d else 0,
               "tries": [r.as_dict() for r in d.tries_log] if d else []}
        recs = d.tries_log if d else []
        peak = max([r.rx_peak for r in recs], default=0)
        n = sum(r.rx_n for r in recs)
        out["level"] = {"peak": peak, "avg": sum(r.rx_sum for r in recs) // n if n else 0,
                        "word": "unknown" if not n else ("ok" if peak >= LEVEL_OK_RMS else "low")}
        if d:
            out["tts"] = {"first_audio_ms": d.tts_first_audio_ms, "produced_s": round(d.tts_produced_s, 1),
                          "written_s": round(d.tts_written_s, 1)}
            out["listen_started"] = [round(t - p, 2) for t, p in d.listen_started]    # +: after the audio had played
        out["tx"] = {"refused": getattr(self.line, "tx_refused", 0), "slow": getattr(self.line, "tx_slow", 0)}
        return out

    def lines(self):
        o = self.as_dict()
        f = lambda v: "-" if v is None else f"{v:g}"          # noqa: E731
        out = [f"call {self.n}: dial to active {f(o['dial_to_active_s'])} s, active to audio "
               f"{f(o['active_to_audio_s'])} s, audio to first frame written {f(o['audio_to_first_write_s'])} s"
               + ("; interrupted" if self.interrupted else "")]
        for i, t in enumerate(o["tries"], 1):
            out.append(f"call {self.n} try {i}: {t['outcome']}; spoke {t['spoke_s']:g} s, listened {t['listened_s']:g} s, "
                       f"voice {'yes' if t['voice_detected'] else 'no'} {t['voice_s']:g} s (first at {f(t['first_voice_s'])} s), "
                       f"rx level peak {t['rx_peak']} avg {t['rx_avg']}, words {t['words']}"
                       + (", audio gap" if t["gap"] else "") + f", level while speaking {t['echo_peak']}"
                       + (", talk-over" if t["talkover"] else "") + (", relinked: yes" if t["relinked"] else "")
                       + (f", own echo ignored {t['echo_ignored']}" if t["echo_ignored"] else ""))
        lv = o["level"]
        out.append(f"call {self.n} level: {lv['word']} (received peak {lv['peak']}, average {lv['avg']}; "
                   f"speech on a healthy line peaks at {LEVEL_OK_RMS} or more)")
        if "tts" in o:
            t = o["tts"]
            out.append(f"call {self.n} speech: first audio {t['first_audio_ms']} ms per sentence, produced "
                       f"{t['produced_s']:g} s, written {t['written_s']:g} s; line writes refused {o['tx']['refused']} "
                       f"slow {o['tx']['slow']}; relinks {o['relinks']}")
        return out


class Pager:
    """The escalation ladder. All collaborators are injected so tests run it on fakes in virtual time:
    request(op, args, timeout) is client.request, line_factory(call_id) is ServiceLine, engines() gives
    (stt, tts, vad), clock.now() is monotonic time, wall() is epoch seconds, sleep(s) waits.

    Every exit after a dial was sent ends with a hang-up of THIS pager's own call id (normal end, exception,
    signal): `live` holds that call from the moment the dial is sent until a hang-up is confirmed."""

    def __init__(self, pcfg, vcfg, *, request, line_factory, engines, clock, wall, sleep, state, note=None, dbg=None,
                 make_keys=None):
        self.pcfg, self.vcfg = pcfg, vcfg
        self.make_keys = make_keys       # returns a key source for one call, or None
        self.dbg = dbg                   # a debuglog.DebugLog, or None
        self.dbg_call = None
        self.dbg_id = None
        self.request, self.line_factory, self.engines = request, line_factory, engines
        self.clock, self.wall, self.sleep, self.state = clock, wall, sleep, state
        self.note = note or (lambda line: None)
        self.live = None                 # {"call_id", "n", "acked"}: a call this pager may have up right now
        self.last_hangup = None          # (n, confirmed) of the latest hang-up

    def _ask(self, op, args=None, timeout=60.0):
        try:
            reply = self.request(op, args or {}, timeout=timeout)
        except client.ServiceDown as e:
            mutating = client.is_mutating(op)
            reply = client.classify_failure(e, mutating)
            # "down": the request may have gone out. Only a connect that failed on a mutating op proves it did not.
            reply["down"] = not (mutating and reply.get("phase") == "connect")
        if self.dbg is not None and not (op == "wait_for_event" and reply.get("timed_out")):
            ev = reply.get("event") or {}
            extra = {"event": ev.get("type"), "event_call": ev.get("call_id")} if ev else {}
            self.dbg.record(self.dbg_id, "service", op=op, status=reply.get("status"), **extra)
        return reply

    def page(self, message, spoken, was_cut, choices, severity):
        pcfg, res, t0 = self.pcfg, PageResult(), self.clock.now()
        log.info("page start severity=%s choices=%d message_chars=%d", severity, len(choices), len(message))
        if self.dbg is not None:
            self.dbg.record(None, "page_start", severity=severity, choices=[c.phrase for c in choices],
                            message=message, settings=debuglog.mask_config(asdict(pcfg)),
                            voice_settings=debuglog.mask_config({k: v for k, v in vars(self.vcfg).items()}))
        try:
            try:
                self._ladder(message, spoken, was_cut, choices, severity, res)
            except Stop as s:
                res.outcome, res.reason = s.outcome, s.reason
            except (Interrupted, KeyboardInterrupt) as e:
                res.outcome = "interrupted"
                res.reason = e.signame if isinstance(e, Interrupted) else "SIGINT"
                for d in res.diag:
                    d.interrupted = d.interrupted or d.n == res.calls
            finally:
                # the last line of defense, run once and bounded: a call of ours that is still up is ended here
                # (a signal can land inside the hang-up of the normal path). Idempotent: nothing is live then.
                end = self._end_live_call(res)
            if res.outcome == "interrupted":
                self.note("interrupted; " + self._interrupt_words(end))
        finally:
            self._emit_diag(res)
        res.total_s = round(self.clock.now() - t0, 1)
        if self.dbg is not None:
            self.dbg.record(None, "page_end", outcome=res.outcome, reason=res.reason, calls=res.calls, tries=res.tries)
            self.dbg.close()
        log.info("page end outcome=%s calls=%d texts=%d tries=%d", res.outcome, res.calls, res.texts, res.tries)
        return res

    # ---- ending our own call, whatever happened ----
    def _hangup_own(self, call_id, n, timeout=60.0):
        gone = self._ask("hangup", {"call_id": call_id}, timeout=timeout)
        ok = gone.get("status") in ("ok", "no_call")
        self.last_hangup = (n, ok)
        if ok and self.live and self.live["call_id"] == call_id:
            self.live = None
        return ok

    def _end_live_call(self, res):
        """Returns None (nothing was live), or (n, "confirmed" | "not confirmed" | "other call" | "no call").
        Never hangs up a call that is not ours: the id is compared against the service's own report."""
        live = self.live
        if live is None:
            return None
        n, cid = live["n"], live["call_id"]
        start = self.clock.now()
        reply = self._ask("status", timeout=STATUS_TIMEOUT_S)
        call = reply.get("call") or {}
        if not reply.get("down") and call and call.get("call_id") != cid:
            self.live = None
            return n, "other call"
        if not reply.get("down") and not call and live["acked"]:
            self.live = None
            return n, "no call"
        ok = self._hangup_own(cid, n, timeout=HANGUP_TIMEOUT_S)
        if ok and not live["acked"] and not call and self.clock.now() - start < 3.0:
            # the dial was in flight and its answer unknown: look once more, a call may have appeared meanwhile
            self.sleep(1.0)
            again = (self._ask("status", timeout=STATUS_TIMEOUT_S).get("call") or {})
            if again.get("call_id") == cid:
                ok = self._hangup_own(cid, n, timeout=HANGUP_TIMEOUT_S)
        if not ok:
            res.hangup_confirmed = False
        return n, "confirmed" if ok else "not confirmed"

    def _interrupt_words(self, end):
        if end is None:
            if self.last_hangup:
                n, ok = self.last_hangup
                return f"hung up call {n}: {'confirmed' if ok else 'not confirmed'}"
            return "no call was up"
        n, what = end
        if what == "other call":
            return f"the service reports a call that is not call {n}; left alone"
        if what == "no call":
            return f"call {n} was already gone"
        return f"hung up call {n}: {what}"

    def _emit_diag(self, res):
        for d in res.diag:
            if d.emitted:
                continue
            d.emitted = True
            if d.dialog is not None:
                d.dialog.abort() if not d.dialog.done else None
            for line in d.lines():
                self.note(line)

    def _ladder(self, message, spoken, was_cut, choices, severity, res):
        pcfg = self.pcfg
        if severity != "high" and in_quiet_hours(pcfg.quiet_hours, self.wall()):
            raise Stop("refused", "quiet_hours")
        try:
            if not self.state.allowed(self.wall(), pcfg.pages_per_hour):
                raise Stop("refused", "pages_per_hour")
        except PagerError:                                   # a damaged counter is not trusted: fail closed
            raise Stop("refused", "state_unreadable") from None
        first = self._ask("status", timeout=15.0)
        if first.get("status") != "ok":
            raise Stop("unavailable", "service")
        if first.get("call") or first.get("other_calls"):
            raise Stop("busy", "line_in_use")
        try:
            stt, tts, vad = self.engines()
        except Exception as e:
            log.info("speech engine unavailable: %s", type(e).__name__)
            if isinstance(e, speechengines.Unavailable):
                self.note(str(e))            # fixed wording written by us: what is missing and how to install it
            raise Stop("unavailable", "speech_engine") from None
        if hints_warning(stt):
            self.note("warning: " + NO_HINTS_WARNING)
        try:
            if not self.state.take(self.wall(), pcfg.pages_per_hour):
                raise Stop("refused", "pages_per_hour")
        except PagerError:
            raise Stop("refused", "state_unreadable") from None
        sentences = _speakable(spoken, was_cut)
        texts_left, no_audio = pcfg.texts_per_page, 0
        for n in range(1, pcfg.calls_per_page + 1):
            kind, why = self._call(n, res, sentences, choices, (stt, tts, vad))
            if kind == "confirmed":
                res.outcome, res.reason = "confirmed", ""
                return
            if kind in ("refused", "busy", "unavailable"):
                raise Stop(kind, why)
            if not res.hangup_confirmed:
                raise Stop("unavailable", "hangup_not_confirmed")
            no_audio += why == "no_audio"
            more = n < pcfg.calls_per_page
            if texts_left > 0:
                texts_left -= 1
                self._text(message, more, res)
            if more:
                self.note(f"waiting {int(pcfg.retry_wait_s)} s before call {n + 1}")
                self.sleep(pcfg.retry_wait_s)
        if no_audio and no_audio == res.calls:
            raise Stop("unavailable", "no_audio")
        raise Stop("no_answer", why or "no_valid_answer")

    def _text(self, message, more, res):
        tail = "Reply is not read: I will call again." if more else "Reply is not read."
        reply = self._ask("send_sms", {"to": OWNER, "text": f"{message}\n{tail}",
                                       "request_id": "page-" + secrets.token_hex(6)}, timeout=60.0)
        res.texts += 1
        log.info("page text %d status=%s", res.texts, reply.get("status"))
        self.note(f"text {res.texts}: {reply.get('status')}")

    def _call(self, n, res, sentences, choices, engines):
        """One call. Returns (kind, reason): kind is confirmed, no_answer, refused, busy or unavailable."""
        call_id = "page-" + secrets.token_hex(6)
        started = self.clock.now()
        first = self._ask("status", timeout=15.0)
        since = first.get("event_seq")
        diag = CallDiag(n)
        res.diag.append(diag)
        self.dbg_id = call_id
        if self.dbg is not None:
            self.dbg_call = self.dbg.for_call(call_id, self.note)
        self.live = {"call_id": call_id, "n": n, "acked": False}      # from the moment the dial may be on its way
        reply = self._ask("dial", {"to": OWNER, "call_id": call_id}, timeout=60.0)
        status = reply.get("status")
        res.calls += 1
        log.info("page call %d dial=%s", n, status)
        self.note(f"call {n}: dial {status}")
        down = bool(reply.get("down"))                      # the request may have gone out: treated as unknown
        if status == "ok":
            self.live["acked"] = True
        elif not down and status in ("blocked_by_policy", "rate_limited", "busy", "invalid_argument", "duplicate",
                                     "error", "unavailable"):
            self.live = None                                # the service said no: no call exists
        if status in ("blocked_by_policy", "rate_limited"):
            return "refused", str(reply.get("rule") or status)
        if status == "busy":
            return "busy", "line_in_use"
        if not down and status in ("invalid_argument", "duplicate", "error"):
            return "unavailable", "dial_" + str(status)
        if not down and status == "unavailable":
            return "unavailable", "service"
        try:
            if status != "ok":                              # unknown, timeout or down: a call may exist; end it below
                return "no_answer", "dial_unknown"
            if not self._wait_answer(since, call_id):
                return "no_answer", "no_pickup"
            active_t = self.clock.now()
            diag.dial_to_active_s = round(active_t - started, 1)
            if not self._audio_up(call_id):
                return "no_answer", "no_audio"
            audio_t = self.clock.now()
            diag.active_to_audio_s = round(audio_t - active_t, 1)
            try:
                line = self.line_factory(call_id)
            except LineError:
                return "no_answer", "no_audio"
            diag.line = line
            try:
                stt, tts, vad = engines
                watch = RelinkWatch(self._ask, self.clock, call_id, since)
                dialog = Dialog(line=line, stt=stt, tts=tts, vad=vad, vcfg=self.vcfg, pcfg=self.pcfg,
                                clock=self.clock, spoken_message=sentences, choices=choices,
                                relinks=lambda: watch.count, dbg=self.dbg_call,
                                keys=self.make_keys() if self.make_keys else None)
                diag.dialog = dialog
                dialog.start()
                while not dialog.done:
                    line.wait(0.02)
                    watch.poll()
                    dialog.step()
                if dialog.first_write_t is not None:
                    diag.audio_to_first_write_s = round(dialog.first_write_t - audio_t, 1)
            finally:
                line.close()
            res.tries += dialog.tries
            kind, detail = dialog.result
            if kind == "confirmed":
                res.choice_index = detail
                return "confirmed", ""
            return "no_answer", detail
        finally:
            if self.live and self.live["call_id"] == call_id:
                if not self._hangup_own(call_id, n):
                    res.hangup_confirmed = False
                    self.note("the hang-up was not confirmed: hang up on the phone itself")
            if not isinstance(sys.exc_info()[1], (Interrupted, KeyboardInterrupt)):
                self.last_hangup = None          # only a signal's own hang-up is reported on the interrupted line
            res.call_durations_s.append(round(self.clock.now() - started, 1))
            self._emit_diag(res)

    def _wait_answer(self, since, call_id):
        deadline = self.clock.now() + self.pcfg.ring_wait_s
        while self.clock.now() < deadline:
            ev = self._ask("wait_for_event", {"types": ["call.active", "call.ended"], "since": since,
                                              "call_id": call_id,
                                              "timeout": min(5.0, max(0.5, deadline - self.clock.now()))},
                           timeout=15.0)
            if ev.get("down"):
                return False
            if ev.get("cursor_expired"):                   # the service restarted or the buffer moved on: resume from its cursor
                since = ev.get("event_seq", since)
            got = (ev.get("event") or {}) if ev.get("status") == "ok" else {}
            if got and got.get("call_id") != call_id:      # another call's event is never our answer
                since = got.get("seq", since)
                got = {}
            else:
                since = got.get("seq", since)
            if got.get("type") == "call.active":
                return True
            if got.get("type") == "call.ended":
                return False
            try:                             # the event may have fired before we looked: the call's state is the truth
                call = active_call(self.request)
            except client.ServiceDown:
                return False
            if call and call.get("call_id") == call_id:
                return True
        return False

    def _audio_up(self, call_id):
        deadline = self.clock.now() + 16.0     # just past the Mac route's 15 s attach grace: the service fails closed first
        while True:
            try:
                call = active_call(self.request)
            except client.ServiceDown:
                return False
            if call and call.get("call_id") == call_id:
                return True
            if self.clock.now() >= deadline:
                return False
            self.sleep(0.5)


def _speakable(spoken, was_cut):
    """The message as sentences for the speech engine (already cleaned for speech)."""
    parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+", spoken) if s.strip()]
    if was_cut:
        parts.append("The message was cut short.")
    return parts


# ---------------------------------------------------------------- the command line

class _Clock:
    @staticmethod
    def now():
        return time.monotonic()


NO_HINTS_WARNING = ("this ear cannot take the page's phrases as hints and misses short command words on phone audio; "
                    "install the Whisper ear (docs/SPEECH-LINUX.md, \"Recommended: Whisper\"; on a Mac, docs/SETUP-MAC.md)")


DEAF_EARS = ("parakeet", "ultra")              # engines measured on a real page call: "rollback" came back as "Raw back", "Broadback"


def hints_warning(stt):
    """The one plain warning line when the pager's ear cannot take the page's phrases as hints, else None."""
    return None if getattr(stt, "takes_hints", False) else NO_HINTS_WARNING


def build_engines(vcfg, note=None):
    """(stt, tts, vad) from the voice agent's own settings and adapters (voice.toml, or the defaults when there
    is none): the same selection as sparephone voice for text to speech, which says which engine is active and why.
    The pager's ear comes from `pager_stt` (whisper when it is here, else `stt`). No model is built whatever
    `brain` says: the pager uses none. Raises speechengines.Unavailable with the reasons."""
    from .voice.vad import make_vad
    stt, tts = speechengines.pick_speech(vcfg, pager=True)
    if note:
        note(speechengines.describe(stt, tts))
    return stt.engine, tts.engine, make_vad(vcfg.vad)


def load_voice_config():
    """The voice agent's voice.toml for the engine settings. The pager never speaks the voice agent's opening
    sentence, so a file without one still loads; a missing file means the defaults."""
    path = voicecfg.config_path()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        data = {}
    except (tomllib.TOMLDecodeError, OSError):
        raise PagerError(f"voice settings: cannot read {path}") from None
    data.setdefault("opening", "unused by the pager")
    try:
        return voicecfg.from_dict(data)
    except voicecfg.ConfigError as e:
        raise PagerError(f"voice settings: {e}") from None


def make_key_source():
    """A key source (frames in, key events out) when the keypad module exists, else None and the pager works by
    voice alone. The interface the pager uses: `feed(frame)` returns the keys ("0".."9") that frame completed (an
    empty list for none) and an optional `reset()`. voice/dtmf.py is another track's module: adapt this one
    function if its names differ."""
    try:
        from .voice import dtmf
    except ImportError:
        return None
    cls = getattr(dtmf, "KeyDetector", None)
    return cls() if cls else None


def make_parser():
    p = argparse.ArgumentParser(
        prog="sparephone page", allow_abbrev=False,
        description="Phone the owner (only the owner), say what happened, take a spoken choice and print it.",
        epilog="exit codes: 0 confirmed (the chosen phrase is on stdout), 10 no answer, 11 refused by a limit, "
               "quiet hours or policy, 12 line busy, 13 service or speech engine unavailable, 14 interrupted by a "
               "signal (its own call was hung up first), 1 internal error, 2 usage")
    p.add_argument("message", nargs="?", help="what happened (spoken and texted, never interpreted, never logged)")
    p.add_argument("--choice", action="append", default=[], metavar="PHRASE[|SYNONYM...]",
                   help="an answer the owner may give; 1 to 5 times; the first spelling is printed")
    p.add_argument("--severity", choices=SEVERITIES, default="normal",
                   help="only high goes out during quiet hours")
    p.add_argument("--json", action="store_true", help="one machine-readable line instead of the phrase")
    p.add_argument("--once", action="store_true",
                   help="one call, no text, no second call (for tests and cautious use)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the plan and the speech engines, then stop: no call, no text, no service needed")
    p.add_argument("--debug", action="store_true",
                   help="debug logging for this run (see `sparephone debug --help`): transcripts and decisions go to the debug log "
                        "and the heard words are also printed here; `sparephone debug on` keeps it on for 24 h")
    p.add_argument("--check-speech", action="store_true",
                   help="build the speech engines from voice.toml, say which are active and why (or what to "
                        "install), run the speech self check (a test tone through the call's speech to text path, a two word "
                        "sentence through text to speech), then stop: no call, no text, no service needed; exit 0, "
                        "or 13 if an engine is missing or fails the check")
    p.add_argument("--fetch-speech-model", action="store_true",
                   help="download the Whisper model named by whisper_model in voice.toml (default base.en) into the "
                        "state folder, print its size and place, then stop. The only command that uses the network "
                        "for speech; a call never downloads anything")
    return p


def plan_line(pcfg):
    """What this page may do, in words, before anything is dialed."""
    calls, texts = pcfg.calls_per_page, pcfg.texts_per_page
    if calls == 1:
        return f"plan: 1 call, {'1 text after it' if texts else 'no text'}, no second call"
    return (f"plan: up to {calls} calls and {texts} text{'' if texts == 1 else 's'}; "
            f"a second call after {int(pcfg.retry_wait_s)} s")


class _Signals:
    """SIGTERM, SIGINT and SIGHUP (the terminal closing) raise Interrupted into the main flow, so the clean-up that
    is already there (the hang-up of our own call) runs once. The handler does nothing else, and a second signal
    while the clean-up runs is ignored."""
    NAMES = ("SIGTERM", "SIGINT", "SIGHUP")

    def __init__(self):
        self.fired = None
        self.old = {}

    def _handle(self, signum, frame):
        if self.fired:
            return
        self.fired = signal.Signals(signum).name
        raise Interrupted(self.fired)

    def __enter__(self):
        for name in self.NAMES:
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                self.old[sig] = signal.signal(sig, self._handle)
            except ValueError:                          # not the main thread: nothing to install
                return self
        return self

    def __exit__(self, *exc):
        for sig, old in self.old.items():
            try:
                signal.signal(sig, old)
            except (ValueError, TypeError):
                pass
        return False


def check_speech(deps, selfcheck_too=True):
    """--check-speech: the same engine selection a page makes, reported, with no call and no service, and (unless
    --dry-run) the speech self check: a test tone through the engine's call path, a two word sentence through text
    to speech. Exit 13 when either fails."""
    try:
        vcfg = deps.get("vcfg") or load_voice_config()
        stt, tts, _ = (deps.get("engines") or (lambda: build_engines(vcfg)))()
    except PagerError as e:
        print(f"page: {e}", file=sys.stderr)
        return 2
    except speechengines.Unavailable as e:
        print(f"page: speech engines are not available:\n{e}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    except Exception as e:
        print(f"page: a speech engine could not start ({type(e).__name__})", file=sys.stderr)
        return EXIT_UNAVAILABLE
    print("page: " + "; ".join(f"{k}={getattr(v, 'engine_note', type(v).__name__)}"
                               for k, v in (("stt", stt), ("tts", tts))))
    warned = hints_warning(stt)
    if warned:
        print("page: warning: " + warned, file=sys.stderr)
    # A pager left on "auto" that ended on Parakeet or Ultra (measured unable to hear short command words) is a missing
    # piece (exit 13); naming an engine in pager_stt acknowledges it. Vosk, the documented Linux fallback, only warns.
    # --dry-run never fails on this.
    ear = (getattr(stt, "engine_note", "") or "").split(" ", 1)[0]
    missing = bool(warned) and selfcheck_too and vcfg.pager_stt == "auto" and ear in DEAF_EARS
    if selfcheck_too:
        results = (deps.get("selfcheck") or selfcheck.check_engines)(stt, tts)
        for level, text in results:
            print(f"page: {level}: {text}")
        if selfcheck.failures(results):
            return EXIT_UNAVAILABLE
    if missing:
        print("page: the pager's ear is missing: Whisper is not available here, and the ear it fell back to cannot hear short "
              "command words. Install Whisper, or set pager_stt to that engine to accept it", file=sys.stderr)
        return EXIT_UNAVAILABLE
    return EXIT_CONFIRMED


def fetch_speech_model(deps):
    """--fetch-speech-model: the one explicit download. No call, no text, no service needed."""
    from .voice import stt_whisper_fetch
    try:
        vcfg = deps.get("vcfg") or load_voice_config()
        (deps.get("fetch") or stt_whisper_fetch.fetch_model)(vcfg.whisper_model)
    except PagerError as e:
        print(f"page: {e}", file=sys.stderr)
        return 2
    except speechengines.Unavailable as e:
        print(f"page: {e}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    return EXIT_CONFIRMED


def main(argv=None, deps=None):
    """`deps` is for tests: request, line_factory, engines, clock, wall, sleep, state_path, config paths,
    service_config (stands in for policy.load_config: the opener)."""
    deps = deps or {}
    parser = make_parser()
    args = parser.parse_args(argv)                 # argparse exits 2 on anything it does not know (no number option)
    if args.fetch_speech_model:
        return fetch_speech_model(deps)
    if args.check_speech:
        return check_speech(deps)
    if args.message is None and not args.dry_run:
        parser.error("the message is required")
    try:
        pcfg = deps.get("pcfg") or load_config()
        # the opener from the service config on this machine (opener.py), read here once: never at import
        vcfg = voicecfg.with_service_opener(deps.get("vcfg") or load_voice_config(),
                                            voicecfg.service_opener(deps.get("service_config")))
        choices = parse_choices(args.choice)
        if args.once:
            pcfg = replace(pcfg, calls_per_page=1, texts_per_page=0)
        message, was_cut = clean_message("dry run" if args.dry_run and args.message is None else args.message,
                                       pcfg.max_message_chars)
        spoken = clean_for_speech(message)
        if not spoken:
            raise PagerError("the message has nothing to say once cleaned")
    except PagerError as e:
        print(f"page: {e}", file=sys.stderr)
        return 2

    def note(line):
        print(f"page: {line}", file=sys.stderr)

    if args.dry_run:
        note(plan_line(pcfg))
        for warning in choice_warnings(choices):
            note("warning: " + warning)
        return check_speech(deps, selfcheck_too=False)
    note(plan_line(pcfg))
    dbg = deps["dbg"] if "dbg" in deps else debuglog.open_log(args.debug)
    if dbg is not None:
        note(debuglog.banner(args.debug) or f"DEBUG LOGGING IS ON: transcripts are written to {dbg.path}")
    pager = Pager(pcfg, vcfg,
                  request=deps.get("request", client.request),
                  line_factory=deps.get("line_factory", ServiceLine),
                  engines=deps.get("engines") or (lambda: build_engines(vcfg, note)),
                  clock=deps.get("clock", _Clock()), wall=deps.get("wall", time.time),
                  sleep=deps.get("sleep", time.sleep),
                  state=PagerState(deps.get("state_path") or paths.state_dir() / "pager.json"), note=note,
                  dbg=dbg, make_keys=deps.get("make_keys", make_key_source))
    try:
        with _Signals():
            res = pager.page(message, spoken, was_cut, choices, args.severity)
    except PagerError as e:
        print(f"page: {e}", file=sys.stderr)
        return EXIT_ERROR
    except (KeyboardInterrupt, Interrupted):        # only if one landed outside page(): nothing was dialed yet
        print("page: interrupted; no call was up", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as e:                          # never a traceback: it could carry the message
        log.error("page failed: %s", type(e).__name__)
        print(f"page: internal error ({type(e).__name__})", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps({"outcome": res.outcome, "exit_code": res.exit_code, "reason": res.reason or None,
                          "choice_index": res.choice_index, "calls": res.calls, "texts": res.texts,
                          "tries": res.tries, "hangup_confirmed": res.hangup_confirmed,
                          "durations_s": {"total": res.total_s, "calls": res.call_durations_s},
                          "diagnostics": [d.as_dict() for d in res.diag]}))
    elif res.outcome == "interrupted":
        pass                                        # page() already wrote its one line
    elif res.outcome == "confirmed":
        print(choices[res.choice_index].phrase)
    else:
        note(f"{res.outcome} ({res.reason})")
    return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
