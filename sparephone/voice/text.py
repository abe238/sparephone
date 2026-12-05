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
    (newlines, escapes, bidi marks, zero-width) become spaces; a phrase the ear repeated is said once
    (collapse_repeats); the length is capped."""
    out = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text or "")
    return collapse_repeats(" ".join(out.split()))[:limit]


REPEAT_MIN = 4          # a run of 4 or more copies is the ear looping; "no, no, no" (3) is a person
REPEAT_MAX_WORDS = 4    # phrases of up to 4 words


def _repeat_key(word):
    return re.sub(r"[^a-z0-9']", "", word.lower())


def collapse_repeats(text):
    """`text` with each run of REPEAT_MIN or more back-to-back copies of the same phrase (1 to REPEAT_MAX_WORDS
    words, compared without case or punctuation) cut to its first copy: the remote ear once returned "Thanks."
    about 29 times for 220 ms of audio (call m1203-solo-linux-10 replayed). Shorter runs are left alone."""
    words = (text or "").split()
    keys = [_repeat_key(w) for w in words]
    out, i = [], 0
    while i < len(words):
        for n in range(1, REPEAT_MAX_WORDS + 1):
            unit = keys[i:i + n]
            if len(unit) < n or not any(unit):
                continue
            k = 1
            while keys[i + k * n:i + (k + 1) * n] == unit:
                k += 1
            if k >= REPEAT_MIN:
                out.extend(words[i:i + n])
                i += k * n
                break
        else:
            out.append(words[i])
            i += 1
    return " ".join(out)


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


# A model sentence that only thanks or says goodbye: "Thank you, goodbye.", "Thanks so much, have a great day!"
_SIGN_OFF_PART = (r"(?:thanks|thank you)(?: (?:so|very) much)?(?: again)?(?: for your time(?: today)?)?"
                  r"|(?:good)?bye(?: (?:for )?now)?|have a (?:great|good|nice|wonderful|lovely) (?:day|evening|afternoon|night|weekend|one)"
                  r"|take care")
SIGN_OFF = re.compile(r"(?:(?:okay|ok|alright|great|perfect|wonderful) )*(?:%s)(?: (?:and )?(?:%s))*" % (_SIGN_OFF_PART, _SIGN_OFF_PART))


def is_sign_off(sentence):
    """True when the whole sentence is thanks and goodbye words, nothing else ("Pat will confirm, bye." is not)."""
    return bool(SIGN_OFF.fullmatch(" ".join(re.findall(r"[a-z]+", sentence.lower()))))


def split_sign_off(sentence):
    """("I'll pass that along.", "goodbye.") for "I'll pass that along, goodbye.": words, then a sign-off after the
    last comma or semicolon that leaves words before it. None when there is no such tail (a whole sign-off included)."""
    if is_sign_off(sentence):                    # "Okay, thanks, bye." is one sign-off, held whole
        return None
    cuts = [m.start() for m in re.finditer(r"[,;]", sentence)]
    for i in cuts:                               # leftmost cut whose whole tail is a sign-off: ", thanks, bye." goes too
        head, tail = sentence[:i].rstrip(), sentence[i + 1:].strip()
        if is_sign_off(tail) and re.search(r"[a-z]", head.lower()) and not is_sign_off(head):
            return head + ".", tail[:1].upper() + tail[1:]
    return None


def ends_in_sign_off(text):
    """True when the last sentence or clause of text is a sign-off ("... to Pat. Goodbye.")."""
    parts = [p for p in re.split(r"[.!?,;]", text) if p.strip()]
    return bool(parts) and is_sign_off(parts[-1])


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



# --- Is the far end of a briefed call a machine (voicemail, a menu, a hold line)? -----------------
# Words a person answering a phone does not open with, in three tiers, and person cues that can overrule the weaker
# tiers (machine_phrase has the order). Kept in normalize()'s form, so the two sides of the match are made the same way
# ("para español" is "para espa ol" on both; an ear that drops the apostrophe is listed). A phrase that a receptionist
# also says about someone else is listed only in its first person or impersonal shape: "I can't come to the phone",
# never "she can't come to the phone"; "please leave your name and number", never a bare "leave your name and number"
# ("Mike's out on a job, leave your name and number and he'll call you back" is a person). Left out on purpose, because
# people say them when they answer: "please hold" and a bare "stay on the line" (they are the HOLD_PHRASES below: a
# briefed call waits silently on them before a person is confirmed, hold_phrase), "is not available" and "is unavailable" ("the manager is
# unavailable, can I help?"), "can't take your call" without "I" ("we can't take your call right now, we're slammed"),
# "office hours", "business hours", a bare "voicemail", "voice mail" or "mailbox" ("is this a voicemail?"), a bare
# "leave a message" ("you can leave a message with me") and "leave a message at" ("leave a message at the front desk";
# "at the tone" and "at the beep" are listed). The session asks only about the far end's first turn
# (the internal project notes (not published), "Briefed calls", has the limits).
_I_CANT = ("i can't", "i cant", "i cannot", "i can not", "i'm unable to", "im unable to", "i am unable to")
TONE_PHRASES = tuple(normalize(p) for p in (
    "after the tone", "at the tone", "at the sound of the tone", "after the beep", "at the beep", "wait for the tone",
    "wait for the beep", "record your message"))
VOICEMAIL_PHRASES = tuple(normalize(p) for p in (
    *(f"{a} {b}" for a in _I_CANT for b in ("come to the phone", "take your call")),
    "we can't come to the phone", "we cant come to the phone", "we cannot come to the phone",
    "i am unavailable", "i'm unavailable", "im unavailable", "is unavailable to take your call",
    "no one is available to take your call", "please leave a message", "leave a message after", "leave me a message",
    "leave your message", "please leave your name and number", "leave your name and number after",
    "leave your name number and", "reached the voicemail", "reached the voice mail", "voicemail of", "voice mail of",
    "mailbox is full", "automated voice messaging system",
    "sorry i missed your call", "sorry we missed your call", "leave me your name", "get back to you as soon as",   # row 2, 2026-12-01
    "the person you're calling", "the person youre calling", "the person you are calling", "you're trying to reach",
    "youre trying to reach", "you are trying to reach", "you are calling is not available",
    "you have called is not available", "you've called is not available", "not in service", "is no longer in service",
    "has been disconnected", "your call cannot be completed", "your call can not be completed",
    "your call can't be completed", "your call cant be completed",
    "unable to complete your call", "please hang up and dial", "please hang up and try again"))
MENU_PHRASES = tuple(normalize(p) for p in (
    "para español", "para espanol", "your call is important", "has been forwarded", "dial it at any time",
    "say representative", "say operator", "press pound", "press the pound key", "press star", "press the star key",
    "assisting other callers", "in the order it was received", "in the order they were received",
    "stay on the line for the next", "stay on the line and your call", "next available representative"))
MACHINE_PHRASES = TONE_PHRASES + VOICEMAIL_PHRASES + MENU_PHRASES
# Person cues. A receptionist offering to take a message beats everything; a question beats all but a tone phrase
# (carrier messages never ask one; a menu that asks "how can I help?" goes to the model, the safe side); a name after
# "this is" beats only the menu tier ("Hi, this is Sam, please leave a message" is voicemail).
TAKE_A_MESSAGE = tuple(normalize(p) for p in ("can i take a message", "may i take a message", "can i take your name and number"))
PERSON_QUESTIONS = tuple(normalize(p) for p in (
    "can i help", "may i help", "how may i direct", "what can i do for you", "who's calling", "whos calling",
    "who is calling", "may i ask who", "can i ask who"))
_THIS_IS_NAME = re.compile(r"\b(?i:this is) (?!(?:A|An|The|Not|It|My|Our|Your|To|For)\b)[A-Z][\w'-]*")


def _asks(text):
    """Ends in a question mark (on the transcript as the ear wrote it: normalize() drops it)."""
    return (text or "").strip().rstrip("\"')]").strip().endswith("?")


# What a callee says to be left alone, to object to a recording, or to say it is the wrong number, matched as whole
# words in normalize()'s form. sparephone talk adds a number whose callee asked not to be called to its do-not-call
# list; the session then offers no callback line. A recording objection stops a recording at once, and the call ends
# (only on a call that records).
STOP_CALLING_PHRASES = tuple(normalize(p) for p in (
    "lose my number", "take me off", "remove me", "remove my number", "take my number off", "delete my number"))
# stop_calling: a refusal, then a contact word within a few filler words ("don't ever call me", "no more calls").
CONTACT_STEMS = frozenset({"call", "calls", "calling", "phone", "phoning", "contact", "contacting", "ring", "ringing"})
CONTACT_REFUSALS = (("don't",), ("dont",), ("do", "not"), ("stop",), ("quit",), ("never",), ("no", "more"))
CONTACT_FILLERS = frozenset({"ever", "you", "to", "want", "please", "again", "even", "any", "more", "me", "us", "i", "we"})
CONTACT_OTHERS = frozenset({"him", "her", "them"})      # "don't call him, call me back on Thursday" is not about us
RECORDING_OBJECTION_PHRASES = tuple(normalize(p) for p in (
    "do not record", "don't record", "dont record", "stop recording", "not consent", "do not consent",
    "don't consent", "dont consent", "no consent", "no recording"))
# recording_objection: one of these words anywhere in the same transcript as one of those. Fails toward stopping.
RECORD_STEMS = frozenset({"record", "recorded", "recording", "recordings"})   # not "tape": a tape measure is a common word on a trade call
RECORD_REFUSALS = frozenset({"not", "don't", "dont", "no", "stop", "off", "object", "objection", "without", "rather",
                             "can't", "cant", "cannot", "won't", "wont", "refuse", "didn't", "didnt", "never"})
WRONG_NUMBER_PHRASES = tuple(normalize(p) for p in (
    "wrong number", "wrong person", "no one by that name", "nobody by that name", "no one here by that name",
    "nobody here by that name", "no one here named", "nobody here named", "no one named", "nobody named",
    "no one here called", "nobody here called", "doesn't live here", "doesnt live here", "does not live here"))
_NO_NAME_HERE = re.compile(r"\b(?i:there's|there is|theres) no [A-Z][\w'-]*(?: [A-Z][\w'-]*)? (?i:here|at this number)\b"
                           r"|\b(?i:never heard of) (?:(?i:him|her|them)\b|[A-Z])")


def _has(text, phrases):
    padded = f" {normalize(text)} "
    return any(f" {p} " in padded for p in phrases)


def has_phrase(text, phrases):
    """Whole-word match of any of `phrases`. Given RECORDING_OBJECTION_PHRASES it applies the whole objection rule
    (recording_objection): sparephone talk's recorder hook calls it that way."""
    if phrases is RECORDING_OBJECTION_PHRASES:
        return recording_objection(text)
    return _has(text, phrases)


def stop_calling(text):
    """True for a fixed phrase ("lose my number", "take me off", "remove me"), or, within one clause (the ear's
    punctuation splits them), a refusal (don't, do not, stop, quit, never, no more) followed by a contact word (call,
    calls, calling, phone, contact, ring, ...) with only filler words between ("don't EVER call me", "never WANT YOU TO
    call"), or a contact word followed within three words by "anymore". A contact word followed by him, her or them
    does not count. Past tense does not count ("they never called back")."""
    if not text:
        return False
    if _has(text, STOP_CALLING_PHRASES):
        return True
    for clause in re.split(r"[,.;:!?]+", text):
        toks = normalize(clause).split()
        for i, w in enumerate(toks):
            if w in CONTACT_STEMS and "anymore" in toks[i + 1:i + 4] and not CONTACT_OTHERS & set(toks[i + 1:i + 2]):
                return True
            for r in CONTACT_REFUSALS:
                if tuple(toks[i:i + len(r)]) != r:
                    continue
                j = i + len(r)
                while j < len(toks) and j - i - len(r) < 4 and toks[j] in CONTACT_FILLERS:
                    j += 1
                if j < len(toks) and toks[j] in CONTACT_STEMS and not CONTACT_OTHERS & set(toks[j + 1:j + 2]):
                    return True
    return False


def wrong_number(text):
    """True for a WRONG_NUMBER_PHRASES phrase, "there's no <Name> here" or "never heard of <Name>/him/her/them" (a name
    is a capitalized word, as the ear writes one: "there's no one here right now" is not a wrong number)."""
    return bool(text) and (_has(text, WRONG_NUMBER_PHRASES) or bool(_NO_NAME_HERE.search(text)))


def recording_objection(text):
    """True for a RECORDING_OBJECTION_PHRASES phrase ("do not consent" has no record word), or a RECORD_STEMS word and a
    RECORD_REFUSALS word anywhere in the same transcript. Fails toward stopping on purpose: "no, I don't mind the
    recording" and "I don't have a record of that" are objections too (docs/TALK.md)."""
    if not text:
        return False
    toks = set(normalize(text).split())
    return _has(text, RECORDING_OBJECTION_PHRASES) or bool(toks & RECORD_STEMS and toks & RECORD_REFUSALS)


def music_only(text):
    """The ear wrote a music tag ("[Music]", "(music playing)", "♪") or no word at all: not a turn."""
    return set(normalize(text).split()) <= {"music", "playing", "instrumental"}


# A hold queue ("please hold while we connect your call to the next available representative"): before a person is
# confirmed, a briefed call stays on the line silently instead of leaving the voicemail message (session.py, HOLD_MAX_S).
# It beats the voicemail and menu tiers, unless the same turn asks for a message or a key (HOLD_NOT), which keeps
# machine_phrase's handling. A real call, row 8 (2026-12-01): the voicemail message and the callback line went into a
# queue, and the call hung up while a person was coming.
HOLD_PHRASES = tuple(normalize(p) for p in (
    "please hold", "hold while we connect", "while we connect", "next available", "all of our representatives",
    "all our agents", "your call is important", "remain on the line", "stay on the line", "please continue to hold",
    "we will be with you shortly"))
HOLD_NOT = tuple(normalize(p) for p in ("leave a message", "leave your message", "leave me a message")) + TONE_PHRASES


def hold_phrase(text):
    """True when the transcript reads as a hold queue: a HOLD_PHRASES phrase, and no request for a message or a tone
    (HOLD_NOT: "leave a message", "after the tone") and no "press" followed by a digit or a number word."""
    toks = normalize(text).split()
    padded = f" {' '.join(toks)} "
    if not any(f" {p} " in padded for p in HOLD_PHRASES) or any(f" {p} " in padded for p in HOLD_NOT):
        return False
    return not any(a == "press" and _is_number(b) for a, b in zip(toks, toks[1:]))


def machine_phrase(text):
    """True when the transcript reads as a machine, first match wins:
      1. "can I take a message" (TAKE_A_MESSAGE)                          -> a person
      2. a TONE_PHRASES phrase ("after the tone", "at the beep")          -> a machine
      3. a PERSON_QUESTIONS phrase ("who's calling", "can I help") or the transcript ends in "?" -> a person
      4. a VOICEMAIL_PHRASES phrase (first person greetings, carrier messages) -> a machine
      5. "this is <Name>" (a capitalized word after "this is")             -> a person
      6. a MENU_PHRASES phrase, or "press" followed by a digit or a number word ("press one", "press 2") -> a machine
      7. anything else                                                     -> a person"""
    toks = normalize(text).split()
    padded = f" {' '.join(toks)} "
    has = lambda phrases: any(f" {p} " in padded for p in phrases)   # noqa: E731
    if has(TAKE_A_MESSAGE):
        return False
    if has(TONE_PHRASES):
        return True
    if has(PERSON_QUESTIONS) or _asks(text):
        return False
    if has(VOICEMAIL_PHRASES):
        return True
    if _THIS_IS_NAME.search(text or ""):
        return False
    return has(MENU_PHRASES) or any(a == "press" and _is_number(b) for a, b in zip(toks, toks[1:]))


# --- A call screen or an early company menu: the one key to press (talk sessions only) -------------------------------
KEY_WORDS = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
             "eight": "8", "nine": "9"}
# Words that make an option the right one on a menu with more than one option (besides the company's own name).
SCREEN_GOOD = tuple(normalize(p) for p in ("drainage", "waterproofing", "estimate", "estimates", "quote", "quotes",
                                           "new customer", "new customers"))
# Options never picked when the menu offers more than one.
SCREEN_BAD = tuple(normalize(p) for p in ("manager", "managers", "billing", "existing customer", "existing customers",
                                          "current customer", "current customers", "account", "accounts", "payment",
                                          "payments", "sister company", "sister companies", "irrigation"))
# Anywhere in the turn: nothing is pressed at all, whatever the option (emergency and operator paths).
SCREEN_NEVER = tuple(normalize(p) for p in ("emergency", "emergencies", "operator", "911", "nine one one"))
# A lone option ("press 1 to be connected") is a call screen's connect-me prompt.
SCREEN_CONNECT = tuple(normalize(p) for p in ("be connected", "connect", "continue", "speak", "reach", "talk"))
_NOT_A_NAME = {"the", "a", "an", "our", "your", "someone", "somebody", "us", "one", "them", "him", "her", "me"}
_NAME_GENERIC = {"the", "and", "company", "companies", "service", "services", "inc", "llc", "ltd", "corp", "group", "co",
                 "row", "owner"}


def _key(word):
    return word if len(word) == 1 and word.isdigit() else KEY_WORDS.get(word)


# Prompts that ask the caller to key in or say data (a zip, an account): never a key, never spoken digits from us.
DATA_PROMPTS = tuple(normalize(p) for p in ("please enter", "enter your", "please say", "say or press",
                                            "using your keypad", "zip code", "account number"))


# --- IVR goals (briefed calls whose brief sets menu_goals or ivr_say; session.py _ivr_turn) -----------------------------
# A prompt that asks for data: a data noun and an entry verb in the same turn ("Please enter or say your account number").
# Nothing is ever keyed or said for it. "please say" alone is no data prompt ("please say in a few words why...").
IVR_DATA_NOUNS = tuple(normalize(p) for p in (
    "account number", "phone number", "telephone number", "mobile number", "pin", "pin number", "zip", "zip code",
    "postal code", "social security", "ssn", "last four", "security code", "date of birth", "passcode"))
IVR_DATA_VERBS = frozenset({"enter", "say", "key", "type", "tell", "provide", "speak", "punch"})
# A speech IVR inviting us to say why we call. Strong: only a machine words it so. Weak ("how can I help"): a person says
# it too, so it counts only on a turn longer than IVR_WEAK_MIN_WORDS words or once the IVR is established (a phrase said).
IVR_SPEECH_INVITES = tuple(normalize(p) for p in (
    "tell me", "in a few words", "in just a few words", "briefly", "what you're calling about", "what you are calling about",
    "what are you calling about", "the reason for your call", "reason for calling", "you can say", "say something like",
    "say things like", "describe"))
IVR_WEAK_INVITES = tuple(normalize(p) for p in (
    "how can i help", "how may i help", "what can i help you with", "how can i assist", "how may i assist",
    "what can i do for you"))
IVR_WEAK_MIN_WORDS = 12
# A language menu ("To continue in English, please stay on the line. Para continuar en espanol, presione 9."): silence,
# no hold, the next prompt is judged fresh. A real call (m1201-ziply-1): its "stay on the line" read as a hold queue and
# the IVR's next prompts got two minutes of silence.
LANGUAGE_MENU = tuple(normalize(p) for p in (
    "to continue in english", "for english", "para espanol", "para español", "en espanol", "en español",
    "for spanish", "continuar en", "para continuar", "presione", "oprima"))
# IVR words that are not a person picking up, though "okay" or "sure" may lead them ("Okay, billing. One moment.").
IVR_CHATTER = tuple(normalize(p) for p in (
    "one moment", "got it", "please wait", "transfer", "transferring", "connecting you", "let me get you",
    "i can help you with that", "i heard", "didn't get that", "didn't catch that", "sorry i didn't", "let's try again"))
_PERSON_CUE = re.compile(r"\b(?i:my name is)\b|\b(?i:speaking)\W*$")


def _phrase_in(padded, phrases):
    return any(f" {p} " in padded for p in phrases)


def language_menu(text):
    """True for a language menu ("to continue in English", "para espanol", "press 9 for Spanish"), unless the same turn
    holds a tone or voicemail phrase, or a hold phrase other than "stay on the line" (those keep their own paths)."""
    padded = f" {normalize(text)} "
    if not text or not _phrase_in(padded, LANGUAGE_MENU) or _phrase_in(padded, TONE_PHRASES + VOICEMAIL_PHRASES):
        return False
    return not _phrase_in(padded, tuple(p for p in HOLD_PHRASES if p not in ("stay on the line", "remain on the line")))


def ivr_data_prompt(text):
    """True when the turn asks to enter or say an account number, a phone number, a PIN, a ZIP, an SSN and the like."""
    toks = normalize(text).split()
    return _phrase_in(f" {' '.join(toks)} ", IVR_DATA_NOUNS) and bool(IVR_DATA_VERBS & set(toks))


def ivr_chatter(text):
    return bool(text) and _phrase_in(f" {normalize(text)} ", IVR_CHATTER)


def ivr_kind(text, established=False):
    """"data" (ivr_data_prompt), "speech" (an invitation to say why we call) or None. A person cue ("this is Jordan",
    "my name is", "speaking") makes an invitation a person's: None. Data is judged first."""
    if not text:
        return None
    if ivr_data_prompt(text):
        return "data"
    if _THIS_IS_NAME.search(text) or _PERSON_CUE.search(text):
        return None
    toks = normalize(text).split()
    padded = f" {' '.join(toks)} "
    if _phrase_in(padded, IVR_SPEECH_INVITES):
        return "speech"
    if _phrase_in(padded, IVR_WEAK_INVITES) and (established or len(toks) > IVR_WEAK_MIN_WORDS):
        return "speech"
    return None


def screen_choice(text, names=(), goals=()):
    """The one digit to press for a call screen or an early company menu, or None (today's behavior applies).

    Options are "press N ...", "N for ...", "or N to ...", described by the words after each (or, when the menu puts
    them first, "for sales, press 1", the words before each). One option alone: pressed when it fits (below) or is a
    connect-me prompt ("press 1 to be connected", "to continue, press 1"). More than one: pressed only when exactly one
    option fits and is not about the manager, billing, existing customers or a named person. Fits: it names the company
    called (`names`: the contact or list label) or says drainage, waterproofing, estimate, quote or new customers.
    Never 0, never * or # (they are no digit here), never anything in a turn that mentions an emergency or an operator.

    `goals` (the brief's menu_goals, normalized phrases): ranked above all of that. The first goal, in the brief's order,
    that exactly one option names wins (never 0), and SCREEN_BAD does not apply to it ("billing", "account" become allowed). A
    data prompt (ivr_data_prompt) still gets no key; the generic DATA_PROMPTS ("please say or press") no longer block a
    menu. SCREEN_NEVER stays absolute. No goal named: the rules above, with SCREEN_BAD less the words the goals name."""
    toks = normalize(text).split()
    padded = f" {' '.join(toks)} "
    goals = tuple(g for g in (normalize(g) for g in goals) if g)
    blocked = (any(f" {p} " in padded for p in SCREEN_NEVER) or ivr_data_prompt(text) if goals
               else any(f" {p} " in padded for p in SCREEN_NEVER + DATA_PROMPTS))
    if not toks or blocked:
        return None
    anchors = []                                  # (first token, token after the digit, digit)
    for i, w in enumerate(toks):
        d = _key(w)
        if d is None:
            continue
        prev, nxt = (toks[i - 1] if i else ""), (toks[i + 1] if i + 1 < len(toks) else "")
        if prev == "press":
            anchors.append((i - 1, i + 1, d))
        elif nxt == "for" or (prev == "or" and nxt == "to"):
            anchors.append((i, i + 1, d))
    if not anchors:
        return None
    after = [toks[e:(anchors[k + 1][0] if k + 1 < len(anchors) else len(toks))] for k, (s, e, d) in enumerate(anchors)]
    before = [toks[(anchors[k - 1][1] if k else 0):s] for k, (s, e, d) in enumerate(anchors)]
    first_before = before[0][-8:]
    prefix = (not after[-1] or after[-1][0] not in ("to", "for", "and")) and bool({"to", "for"} & set(first_before))
    options = {}
    for k, (s, e, d) in enumerate(anchors):
        words = (first_before if k == 0 else before[k]) if prefix else after[k]
        options[d] = options.get(d, "") + " " + " ".join(words)
    name_words = {w for n in names for w in normalize(n).split() if len(w) >= 3 and w not in _NAME_GENERIC}

    def has(desc, phrases):
        return any(f" {p} " in f" {desc} " for p in phrases)

    def good(desc):
        return has(desc, SCREEN_GOOD) or bool(name_words & set(desc.split()))

    for g in goals:                               # the brief's goals first, in its order; a tie goes to the next goal
        hits = [d for d, desc in options.items() if d != "0" and has(desc, (g,))]
        if len(hits) == 1:
            return hits[0]
    screen_bad = tuple(p for p in SCREEN_BAD if not any(f" {p} " in f" {g} " for g in goals))

    def bad(desc):
        if has(desc, screen_bad):
            return True
        person = re.search(r"\b(?:speak|talk) (?:with|to) ([a-z']+)", desc)
        return bool(person) and person.group(1) not in _NOT_A_NAME | name_words

    if len(options) == 1:
        picks = [d for d, desc in options.items() if good(desc) or has(desc, SCREEN_CONNECT)]
    else:
        picks = [d for d, desc in options.items() if good(desc) and not bad(desc)]
    picks = [d for d in picks if d != "0"]
    if len(picks) > 1:                            # a name word alone ("Mr. Rain" for Rain Pros) loses to the trade's words
        picks = [d for d in picks if has(options[d], SCREEN_GOOD)] or picks
    return picks[0] if len(picks) == 1 else None


# The type of question the agent just asked, for the ear server's parakeet+turbo engine (docs/EAR-SERVER.md): the
# server turns it into a short hint prompt. The order below is the precedence: "Is there a fee?" is yes/no, "What's the
# fee?" is a number, "When would you be free?" and "Is there a time you'd suggest, late morning?" are day/time. Ceiling: keyword rules on the last question only; a question the
# rules miss is "free", the no-harm default (the server's free hints are the general trade words).
QTYPES = ("yes_no", "day_time", "number", "email", "name", "free")
_QTYPE_RULES = (
    ("email", r"\be-?mail"),
    ("name", r"\byour name\b|\bwho am i speaking\b"),
    ("number", r"\bhow much\b|\broughly what\b"),
    ("day_time", r"\b(?:what|which|a) (?:days?|times?)\b|\bwhen\b|\bmorning\b|\bafternoon\b"),
    ("yes_no", r"\bis that right\b|\bdo you\b|\bwould you\b|\bare you\b|\bis there\b"),
    ("number", r"\bprices?\b|\bcosts?\b|\bfees?\b"),
)
_SENTENCE = re.compile(r"[^.?!]+[.?!]*")
# "X or Y?" offers alternatives: a yes/no hint would steer the ear to "yes"/"no" for a real answer ("We went."). "or not" / "or no" stay yes/no.
_CHOICE = re.compile(r"\bor\b(?!\s+(?:not|no)\b)")


def question_type(agent_text):
    """One of QTYPES for the agent's last question in `agent_text`: the last sentence that ends in "?", else the last
    sentence. Pure; "free" when nothing matches or there is no text."""
    parts = [p.strip() for p in _SENTENCE.findall((agent_text or "").lower().replace("’", "'")) if p.strip()]
    if not parts:
        return "free"
    asked = [p for p in parts if p.endswith("?")]
    last = (asked or parts)[-1]
    for qtype, pattern in _QTYPE_RULES:
        if re.search(pattern, last):
            return "free" if qtype == "yes_no" and _CHOICE.search(last) else qtype
    return "free"
