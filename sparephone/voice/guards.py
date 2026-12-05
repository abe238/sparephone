"""Code guards for briefed calls (the internal project notes (not published), "Briefed calls"): the AI disclosure and the claims a
model reply must never make aloud. Small word rules on purpose, like text.machine_phrase: they cost nothing per turn,
and a decision can be explained from the rule. Both lean the safe way: a needless disclosure is a true sentence, and a
dropped sentence is a missing sentence, while a missed one is a lie or a number read out on a call.
"""
import re

from .text import normalize

AI_DISCLOSURE = "I'm an AI assistant."

# --- Does the callee ask whether they are talking to a machine? ----------------------------------------------------
# A cue (who is being asked about) followed, within ASK_WINDOW words, by a target (what they suspect). In normalize()'s
# form, matched as whole words. "is this the machine shop" also matches: the cost is one true sentence.
_CUES = tuple(tuple(normalize(p).split()) for p in (
    "are you", "is this", "is that", "is it", "am i", "are we", "you are", "you're", "youre", "you re", "this is",
    "you sound", "talking to", "speaking to", "speaking with", "talking with", "you a", "aren't you", "arent you"))
_TARGETS = tuple(tuple(normalize(p).split()) for p in (
    "robot", "bot", "chatbot", "robocall", "ai", "a i", "artificial", "machine", "computer", "recording", "recorded",
    "automated", "automatic", "real person", "a person", "live person", "human"))
# A bare "real" asks only at the end of the turn ("are you real?"): "this is Main Street Real Estate" does not.
_REAL = re.compile(r"\b(?:are you|is this|is that|you are|you're|youre|you re) (?:for |even |actually )?real$")
ASK_WINDOW = 5
ASK_SHORT_WORDS = 3                   # a whole turn this short that holds a target ("A robot?", "Real person?") asks too


def _has(toks, phrase):
    n = len(phrase)
    return any(tuple(toks[i:i + n]) == phrase for i in range(len(toks) - n + 1))


def asks_if_ai(text):
    """True when the callee's words ask whether they are talking to a robot, a bot, an AI, a machine, a computer, a
    recording, a real person or a human: a cue ("are you", "is this", "am i", "talking to", ...) followed within
    ASK_WINDOW words by a target ("robot", "ai", "real person", "human", ...), or a turn of ASK_SHORT_WORDS words or
    fewer that holds a target."""
    toks = normalize(text).split()
    if not toks:
        return False
    if _REAL.search(" ".join(toks)) or toks == ["real"]:
        return True
    if len(toks) <= ASK_SHORT_WORDS and any(_has(toks, t) for t in _TARGETS):
        return True
    for i in range(len(toks)):
        for cue in _CUES:
            if tuple(toks[i:i + len(cue)]) == cue:
                window = toks[i + len(cue):i + len(cue) + ASK_WINDOW]
                if any(_has(window, t) for t in _TARGETS):
                    return True
    return False


# --- Is a model sentence one that must not be spoken? --------------------------------------------------------------
# "I am" in normalize()'s forms (an ear-free side: the model's own text, but "I'm" may come as "Im" from a local model).
_I_AM = r"\b(?:i am|i'm|im)"
_END = r"(?![\w'])"                  # a whole word that is not the start of a possessive: "a person's", "Pat's"
_PERSON_CLAIM = re.compile(
    _I_AM + r" (?:(?:a|an|just|really|actually|definitely|totally|truly|very much|100 percent) )*"
    r"(?:(?:real|actual|live|genuine|flesh and blood) )?(?:person|human|human being)" + _END
    + r"|" + _I_AM + r" (?:a )?real" + r"(?: one)?$")
_NOT_AI_CLAIM = re.compile(
    _I_AM + r" (?:not|no) (?:a |an )?(?:ai|a i|robot|bot|chatbot|machine|computer|recording|automated|artificial)" + _END)
_OWNER = r"the owner"
# Agreeing to a fee, a price or a booking for the owner: a commitment the owner makes himself. Narrow on purpose:
# "I'll take that back to Pat", "I can't agree to anything", "Does that work for you?" pass.
_YES = r"(?:(?:yes|yeah|yep|okay|ok|sure|great|perfect|fine|alright|all right|sounds good|that sounds good) )*"
_COMMIT = re.compile(
    r"^" + _YES + r"(?:that|this|it) works(?: for (?:us|me|pat|the owner|him|her))?$"
    r"|^" + _YES + r"deal$"
    r"|\b(?:we|i|the owner|he|she)(?: will|'ll| can| would|'d)? (?:pays?|accepts?|agrees? to)\b"
    r"|\b(?:book|schedule|reserve|charge) it\b"
    r"|\bgo ahead and (?:book|schedule|reserve|charge|order)\b"
    r"|\bplease (?:book|schedule|reserve|charge)\b")
# Words that stand for a digit or two when a number is read out. "hundred" and "thousand" are left out on purpose:
# "one thousand five hundred" is an amount, not a phone number, and breaks the run.
DIGIT_WORDS = frozenset({
    "zero", "oh", "o", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
    "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty", "thirty",
    "forty", "fifty", "sixty", "seventy", "eighty", "ninety"})
NUMBER_RUN_MAX = 3                     # four digits, or four such words, in a row is dropped
# Figures that are not a run, taken out first: amounts ("$1500", "$1,500.00", "1,500": comma groups of three, no phone
# number is written so), clock times ("10:30"), prices and decimals ("12.50"), small ranges ("10-12"). A colon or a
# slash anywhere breaks a run; spaces, commas, dashes, dots and parentheses between digits or digit words do not.
_NOT_A_RUN = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?|\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b|\b\d{1,2}:\d{2}\b|\b\d+\.\d{1,2}\b(?![.\d])"
                        r"|\b\d{1,2}-\d{1,2}\b(?!-\d)|[:/]")


def owner_names(owner_name="", caller=""):
    """The names "I'm <name>" must not claim: the settings' owner_name, else the capitalized words after "on behalf of"
    or "for" in the brief's caller ("an AI assistant calling on behalf of Pat Example"). Whole name and first name."""
    name = " ".join((owner_name or "").split())
    if not name:
        m = re.search(r"\b(?:on behalf of|for)\s+((?:[A-Z][\w'-]*\s*)+)", caller or "")
        name = " ".join(m.group(1).split()) if m else ""
    words = normalize(name).split()
    return tuple(dict.fromkeys(n for n in (" ".join(words), words[0] if words else "") if n))


def _runs(text):
    """The runs of digits and digit words in `text`, each as (its weight: digits count one each, a word one, its tokens)."""
    out, cur, weight = [], [], 0
    for tok in normalize(_NOT_A_RUN.sub(" amount ", text)).split() + [""]:
        if tok.isdigit() or tok in DIGIT_WORDS:
            cur.append(tok)
            weight += len(tok) if tok.isdigit() else 1
        elif cur:
            out.append((weight, cur))
            cur, weight = [], 0
    return out


def _within(run, toks):
    n = len(run)
    return any(toks[i:i + n] == run for i in range(len(toks) - n + 1))


# An email address, or the words that spell one out. The logged-in claude command shows the model the account's email
# (no flag removes it), and the owner's own address for quotes is spoken by code in the callback line, never by the model.
# "email is" followed straight by a fact token ("My email is {email}.") is the allowed way: code says the value.
_EMAIL = re.compile(r"@|\b(?:gmail|googlemail|hotmail|outlook|yahoo|icloud|protonmail|proton me|aol)\b|\bat [a-z0-9]+ dot (?:com|net|org|me|io)\b"
                    r"|\bdot (?:com|net|org)\b|\bemail(?: address)? is\b(?!\s+factref\b)")
FACT_REF = " factref "                 # what a {key} token stands as while the guard reads a sentence (never a digit or an email)
_TOKEN = re.compile(r"\{[^{}]*\}")
# An email address the callee said on this call may be read back to them (session._queue): only its own words are
# masked, so the owner's address, or any other, is still dropped. Written ("mike@acme.com") or spelled out the way an
# ear writes it ("mike at acme dot com"); compared in one form, local@domain, lower case.
_W_EMAIL = re.compile(r"\b[a-z0-9][a-z0-9._+-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)
# The ear also writes a mixed form, a spoken "at" with a written dot ("jobs at example.com", live calls 2026-12-02),
# and sometimes a comma after each spoken part ("jobs, at, example, dot com.", live call m1203-solo-linux-10).
_S_SEP = r",?\s+"
_S_DOT = re.compile(_S_SEP + r"dot" + _S_SEP, re.I)
_S_EMAIL = re.compile(r"\b([a-z0-9][a-z0-9._+-]*)" + _S_SEP + r"at" + _S_SEP
                      + r"([a-z0-9-]+(?:(?:" + _S_SEP + r"dot" + _S_SEP + r"|\.)[a-z0-9-]+)+)\b", re.I)


def _email_hits(text):
    """(start, end, local@domain) for each email address in `text`, written or spelled out."""
    out = [(m.start(), m.end(), m.group(0).lower()) for m in _W_EMAIL.finditer(text or "")]
    out += [(m.start(), m.end(), f"{m.group(1).lower()}@{_S_DOT.sub('.', m.group(2).lower())}")
            for m in _S_EMAIL.finditer(text or "")]
    return out


def emails_in(text):
    """The email addresses in `text`, each as local@domain in lower case."""
    return {e for _, _, e in _email_hits(text)}


def _edits(a, b):
    """Levenshtein distance between two short strings."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _heard_as(email, allowed):
    """True when `email` is one the callee said, or the model's correction of a mishearing of one: the same domain
    and a local part at most 2 edits away ("jox@example.com" heard, "jobs@example.com" read back; live call
    m1202-solo-pro-4 dropped every read-back). Ceiling: a 2-edit window on a short local part could let a different
    address at the callee's own domain through; the owner's address is long and never within 2 edits of a callee's."""
    if email in allowed:
        return True
    local, _, domain = email.partition("@")
    return any(d == domain and len(local) >= 3 and _edits(local, l) <= 2
               for l, _, d in (a.partition("@") for a in allowed))


def mask_emails(text, allowed):
    """`text` with each email address the callee said (`allowed`, emails_in's form; see _heard_as) put as a plain
    word, for the guard."""
    hits = sorted((h for h in _email_hits(text) if _heard_as(h[2], allowed)), reverse=True)
    for a, b, _ in hits:
        text = text[:a] + FACT_REF + text[b:]
    return text


def forbidden(sentence, names=(), allowed=""):
    """Why a model sentence must not be spoken, or None: "claim" when it says "I am / I'm (a) (real) person / human",
    "I am not (an) AI / robot / bot / machine", or "I'm <owner name>" / "I'm the owner"; "commit" when it agrees to a
    fee, a price or a booking ("that works", "we'll pay", "we accept", "book it", "go ahead and schedule"); "number" when it holds a run
    of four or more digits or digit words ("five five five zero"; spaces, dashes and dots do not break a run,
    other words do), unless that run stands word for word, in normalize()'s form, in `allowed` (the brief's ask and
    caller: an address the owner chose to share). "I'll ask a person to call you", "I'm not a person", "I'm Pat's
    assistant" pass. A fact token ("{address}") is read as one plain word: its value is put in after this check."""
    sentence = _TOKEN.sub(FACT_REF, sentence)     # a {key} token is code's to fill (session._queue): the guard sees no value
    t = normalize(sentence)
    if _PERSON_CLAIM.search(t) or _NOT_AI_CLAIM.search(t):
        return "claim"
    owner = "|".join((_OWNER,) + tuple(re.escape(n) for n in names if n))
    if re.search(_I_AM + r" (?:" + owner + r")" + _END, t):
        return "claim"
    if _COMMIT.search(t) or (names and re.search(r"\b(?:" + "|".join(re.escape(n) for n in names if n)
                                                    + r")(?: will|'ll| can| would|'d)? (?:pays?|accepts?|agrees? to)\b", t)):
        return "commit"
    if _EMAIL.search(sentence.lower()) or _EMAIL.search(normalize(sentence)):
        return "email"
    ok = normalize(allowed).split()
    if any(w > NUMBER_RUN_MAX and not _within(run, ok) for w, run in _runs(sentence)):
        return "number"
    return None


# --- An unprompted "I'm an AI assistant" at the start of a reply -------------------------------------------------
# A real call (another model) opened three replies with it unasked. Code says AI_DISCLOSURE itself when the callee asks
# (asks_if_ai), so outside that turn the leading clause is noise; the session strips it from a reply's first sentence.
_AI_LEAD = re.compile(
    r"^\s*(?:(?:hi|hello|hey|yes|yeah|sure|okay|ok|right|well|so)\s*[,.!]?\s+)*"
    r"(?:i'm|i\u2019m|i am|im|this is|it's|it\u2019s)\s+(?:just\s+|only\s+)?(?:an?\s+)?(?:ai|a\.i\.|a i|artificial intelligence)"
    r"(?:\s+(?:assistant|system|agent|helper|caller))?"
    r"(?:\s*,?\s+(?:(?:calling|working|here)(?:\s+(?:on behalf of|for|from)\s+[^,.;:!?]*)?|(?:on behalf of|for|from)\s+[^,.;:!?]*))?"
    r"(?P<end>\s*[.!;:]\s*|\s*,\s*(?:and\s+)?|\s+and\s+|\s*$)", re.I)
# a clause that carries a reason ("I'm an AI assistant, so I can't book that") is an answer, not a greeting: kept
_AI_KEEP = re.compile(r"^(?:so|but|which|therefore|because|and so|that's why|and that's why|and i can't|and i cannot)\b", re.I)
# A turn that asks who is calling may be answered "I'm an AI assistant calling for Pat" (BRIEF_RULES: who you are)
_WHO = re.compile(r"\b(?:who(?:'s| is| are)? (?:this|that|calling|you)|who am i (?:talking|speaking) (?:to|with)|what are you"
                  r"|who do you (?:work|call) for|who are you calling for|whos (?:this|calling))\b")


def asks_who(text):
    """The callee's words ask who is calling ("Who is this?", "Who are you?"): the model may then say what it is."""
    return bool(_WHO.search(normalize(text)))


def strip_ai_line(sentence):
    """A reply's first sentence without a leading "I'm an AI assistant (calling for ...)" clause: the sentence unchanged
    when it has none or the clause carries a reason; "" when the clause is all there is. The caller decides whether
    the callee asked (then nothing is stripped)."""
    m = _AI_LEAD.match(sentence)
    if not m:
        return sentence
    rest = sentence[m.end():].strip()
    if _AI_KEEP.match(rest):
        return sentence
    if not re.search(r"\w", rest):
        return ""
    return rest[0].upper() + rest[1:]
