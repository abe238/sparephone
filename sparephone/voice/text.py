"""Text handling: caller words in, speakable sentences out, the "is the caller done?" rule, and the words both
the talk agent and the pager use to tell their own voice coming back up the line from an answer.

Reused from the earlier voice-loop demo (mac/voice-loop on the voice-loop-v2 branch): the sentence
splitter and the unfinished-sentence rule. Dropped: the END_CALL marker and the think-tag filter
(they live in the local-model adapter only; the session never reads markers from text).
"""
import re
import unicodedata

MAX_WORDS = 60
INTERRUPT_MARK = "[interrupted by caller]"

ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "inc", "ltd", "co", "no",
                 "approx", "mt", "ave", "dept", "e.g", "i.e", "a.m", "p.m", "u.s"}
_BOUNDARY = re.compile(r"([.!?]+)([\"')\]]*)(\s+)(?=\S)")
_PUNCT = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": ", ", "\u2014": ", ",
          "\u2026": "..."}
_DIGITS = re.compile(r"(?<![\w])\+?\(?\d(?:[\s().-]{0,2}\d){5,}(?![\w])")


def sanitize_transcript(text, limit=500):
    """Caller words reach the model only as the user message. Control and format characters
    (newlines, escapes, bidi marks, zero-width) become spaces; the length is capped."""
    out = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text or "")
    return " ".join(out.split())[:limit]


def scrub_numbers(text):
    """Replace anything that reads as a phone number (6 or more digits, spaces and dashes allowed)."""
    return _DIGITS.sub("[number]", text or "")


def clean_for_speech(text):
    for k, v in _PUNCT.items():
        text = text.replace(k, v)
    text = re.sub(r"</?[A-Za-z_][^>\n]{0,60}>", " ", text)      # tag-looking text is never spoken
    text = re.sub(r"[*_#`]", "", text)
    return " ".join(text.encode("ascii", "ignore").decode().split())


def _is_boundary(text, m):
    if m.group(1) != ".":
        return True
    word = re.search(r"(\S+)$", text[:m.start()])
    tok = word.group(1).lower().strip("\"'([") if word else ""
    if tok in ABBREVIATIONS:
        return False
    if len(tok) == 1 and tok.isalpha() and tok != "i":           # an initial: "J. Smith"
        return False
    return not text[m.end()].islower()


class SentenceSplitter:
    """Streamed model fragments in, sentences ready to speak out.

    Splits on sentence ends, not on abbreviations ("Dr."), initials or decimals ("3.5"). Caps the
    reply at `max_words` spoken words (`done` turns true; the caller may stop reading the stream).
    """

    def __init__(self, max_words=MAX_WORDS):
        self.max_words = max_words
        self._text = ""
        self._words = 0
        self.done = False

    @property
    def pending(self):
        """Text received but not yet emitted as a sentence."""
        return bool(self._text.strip()) and not self.done

    def feed(self, fragment):
        if self.done:
            return []
        self._text += fragment
        return self._drain(False)

    def finish(self):
        return self._drain(True)

    def _drain(self, final):
        out = []
        while not self.done:
            s = self._next(final)
            if s is None:
                break
            e = self._emit(s)
            if e:
                out.append(e)
        return out

    def _next(self, final):
        text = self._text
        for m in _BOUNDARY.finditer(text):
            if _is_boundary(text, m):
                self._text = text[m.end():]
                return text[:m.end(2)]
        if final:
            self._text = ""
            return text if text.strip() else None
        if len(text) > 220:       # a run-on with no sentence end: speak up to the last comma
            cut = max(text.rfind(", ", 0, 200), text.rfind("; ", 0, 200))
            if cut > 40:
                self._text = text[cut + 2:]
                return text[:cut + 1]
        return None

    def _emit(self, sentence):
        words = clean_for_speech(sentence).split()
        if not any(re.search(r"\w", w) for w in words):
            return None
        room = self.max_words - self._words
        if len(words) >= room:
            words, self.done = words[:room], True
        self._words += len(words)
        out = " ".join(words)
        if self.done and out and out[-1] not in ".!?":
            out += "."
        return out or None


def spoken_estimate(sentences, ends, heard_bytes):
    """The text plausibly heard when playback stopped after `heard_bytes` of audio.

    `sentences` are the spoken sentences in order and `ends` the cumulative audio bytes at which each
    finished synthesizing (a sentence still synthesizing has no entry). Whole sentences that finished
    playing count in full; the one in progress counts by the fraction of its audio that played, in
    whole words; anything later counts as unheard. An underestimate is the safe error: the model may
    repeat a word, never claim one the caller did not hear."""
    parts, start = [], 0
    for i, text in enumerate(sentences):
        if i >= len(ends):
            break
        if heard_bytes >= ends[i]:
            parts.append(text)
            start = ends[i]
            continue
        words = text.split()
        k = int(len(words) * max(0, heard_bytes - start) / max(1, ends[i] - start))
        if k:
            parts.append(" ".join(words[:k]))
        break
    return " ".join(parts)


# --- Does the transcript look like the caller is still mid-sentence? ---------------------------
# A small rule on purpose, not a model call: it runs once per turn, costs nothing, and can be
# explained from a log line. A wrong "unfinished" delays one reply by up to the extra wait; a wrong
# "finished" is the cut-off this exists to prevent, so the rule leans toward unfinished at the words
# that almost never end a sentence. Speech engines add a period at any pause, so a final period
# alone proves nothing; only "?" and "!" are trusted as an ending.
KNOWN_SHORT_REPLIES = {"yes", "yeah", "yep", "yup", "no", "nope", "okay", "ok", "sure", "thanks", "thank you",
                       "hello", "hi", "hey", "bye", "goodbye", "good bye", "hang up", "please", "right",
                       "correct", "exactly", "stop", "wait", "sorry", "pardon"}
# Ceiling: "I do not want to." ends on "to" and waits for nothing; that costs one extra wait, no more.
DANGLING_WORDS = {"and", "or", "but", "nor", "because", "if", "when", "while", "although", "though", "unless",
                  "until", "than", "to", "at", "in", "on", "of", "for", "with", "from", "by", "about", "into",
                  "onto", "over", "under", "through", "between", "around", "after", "before", "during", "the",
                  "a", "an", "my", "your", "his", "her", "our", "their", "its", "um", "uh", "er", "erm"}
FILLERS = {"hmm", "hm", "mm", "mmm", "well", "so", "like", "huh", "ah", "oh"}   # alone: a thinking pause
MONTHS = {"january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"}                  # a date being read out is nearly always followed by more
NUMBER_WORDS = {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
                "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
                "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety", "hundred",
                "thousand"}


FAREWELLS = {"bye", "goodbye"}
FAREWELL_MAX_WORDS = 4                # "okay thanks, bye now" is a goodbye; a longer turn that mentions one is a message


def says_farewell(text):
    """True when the caller's whole turn is a goodbye: a few words, one of them bye or goodbye."""
    words = re.findall(r"[a-z]+", text.lower())
    return len(words) <= FAREWELL_MAX_WORDS and not FAREWELLS.isdisjoint(words)


def _is_number(word):
    return word in NUMBER_WORDS or word.isdigit()


def looks_unfinished(text):
    """True when the words so far read like the caller will say more. First match wins:
      1. ends in "?" or "!"                                       -> finished
      2. ends in a comma, semicolon, colon, dash or "..."         -> unfinished
      3. is a known short reply (yes, okay, thanks, bye, ...)     -> finished
      4. is a single filler (hmm, well, so, ...) or a bare number -> unfinished; any other one word
         (Great, Monday, Billing) is a complete answer
      5. last word is a joiner, preposition, article, possessive or filler (and, to, at, the, my) -> unfinished
      6. last word is a month name                                -> unfinished
      7. ends in a number with no closing punctuation, or in two or more numbers in a row (a time or
         phone number being read)                                 -> unfinished
      8. anything else                                            -> finished
    """
    t = (text or "").strip().rstrip("\"')]").strip()
    words = re.findall(r"[a-z0-9']+", t.lower())
    if not words or t[-1:] in "?!":
        return False
    if t[-1:] in ",;:-" or t.endswith("..."):
        return True
    if " ".join(words) in KNOWN_SHORT_REPLIES:
        return False
    if len(words) == 1:
        w = words[0]
        return w in FILLERS or w in DANGLING_WORDS or w in MONTHS or (_is_number(w) and t[-1:] not in ".?!")
    last = words[-1]
    if last in DANGLING_WORDS or last in MONTHS:
        return True
    run = 0
    for w in reversed(words):
        if not _is_number(w):
            break
        run += 1
    return run >= 2 or (run == 1 and t[-1:] not in ".?!")


# --- Is the transcript our own voice coming back up the line? -----------------------------------
# One home for the pager (its prompt) and the talk agent (the reply a barge-in cut): the same normal form, the
# same run matcher, the same yes and no words. Each caller adds its own rule for what is still an answer.
YES_WORDS = frozenset({"yes", "yeah", "yep", "yup", "correct", "confirm", "confirmed"})
NEGATIONS = frozenset({"no", "nope", "not", "never", "cancel", "wait", "stop", "don't", "dont"})
ECHO_MIN_WORDS = 3                    # this many words in a row from what was just spoken read as its echo
ECHO_OTHER_WORDS = 4                  # own_echo: words outside the run the ear may have garbled; more is a sentence of the caller's own


def normalize(text):
    """What the matcher compares: lower case, letters, digits and apostrophes, single spaces. Hyphens and other
    punctuation become spaces ("roll-back" is "roll back")."""
    t = unicodedata.normalize("NFKC", text or "").lower().replace("\u2019", "'")
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", t).split())


def shared_run(toks, words):
    """(start, length) of the longest stretch of `toks` that also stands, word for word and in a row, in `words`.
    The first of equals wins; (0, 0) when no word is shared. A whole-transcript echo has length == len(toks)."""
    best, prev = (0, 0), [0] * (len(words) + 1)
    for i, t in enumerate(toks):
        cur = [0] * (len(words) + 1)
        for j, w in enumerate(words):
            if t == w:
                cur[j + 1] = prev[j] + 1
                if cur[j + 1] > best[1]:
                    best = (i + 1 - cur[j + 1], cur[j + 1])
        prev = cur
    return best


def own_echo(text, spoken):
    """The talk agent's rule: is `text` (the transcript of a barge-in) the agent's own reply coming back?
    `spoken` is the normalized words of the reply that can have played by then. True when all three hold:
      1. the transcript holds ECHO_MIN_WORDS or more words in a row that are a run of `spoken` (the ear garbles
         the rest of an echo, so the WHOLE transcript need not match: "on a message epic of fun");
      2. no word outside that run is a yes or a no word ("yes, tell Pat about the meeting" is an answer that
         quotes the agent; so is "tell Pat about the meeting, not the lunch");
      3. at most ECHO_OTHER_WORDS words stand outside the run (a longer turn is the caller's own sentence).
    A caller who repeats three of the agent's words with no yes or no word and little else is taken for echo:
    the session bounds that with a per-call cap."""
    toks = normalize(text).split()
    start, n = shared_run(toks, spoken)
    if n < ECHO_MIN_WORDS:
        return False
    rest = toks[:start] + toks[start + n:]
    return len(rest) <= ECHO_OTHER_WORDS and not (YES_WORDS | NEGATIONS) & set(rest)
