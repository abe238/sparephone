"""CallSession: the one object that owns a call's conversation and the only code that touches its audio.

Driven by `step()`, once per 20 ms, from one thread. Everything it calls is non-blocking, and time comes
from an injected clock, so tests run whole calls in microseconds with fakes. The states and every
transition are in the code.

Rules the code enforces, whatever the model or the caller says:
- the opening sentence is spoken by code, before the model is ever called, and cannot be interrupted;
- the caller's words reach the model only as sanitized user messages, never in the system prompt;
- the model's one power is the end_call signal, honored only after its reply was fully spoken, and never in
  its first reply (unless the caller said goodbye): the caller gets end_grace_s to answer it first (a briefed call with a
  callback line whose held reply asks nothing: FINAL_GAP_S, and only a question to us keeps the call);
- no caller or model text is ever written to a log line (the transcript file is a separate, opt-in sink).

A briefed call (`brief=`, config.CallBrief) adds: instructions from brief_system_prompt, the brief's own call length
limit, the not-a-person rule before the model's first reply has been spoken (_not_a_person), the callback line said
by code at the end (_end_with_callback), the AI disclosure said by code when asked (_disclose), model sentences that
claim to be a person or read out a number never spoken (_queue, guards.py), the brief's facts said by code for the
model's {key} tokens (_fill; the history and transcript_log keep the token), and transcript_log, the words of the call
kept in memory for the command that placed it. Without a brief none of it exists.
"""
import collections
import enum
import logging
import os
import re
import statistics
from dataclasses import dataclass, field

from .audio import BYTES_PER_S, FRAME_BYTES, FRAME_MS, FRAME_S, pcm_ms, rms
from .config import FACT_TOKEN, CallBrief, brief_system_prompt, check_brief, fact_key, system_prompt
from .text import ECHO_MIN_WORDS, shared_run
from .text import INTERRUPT_MARK, SentenceSplitter, looks_unfinished, machine_phrase, normalize, own_echo, \
    sanitize_transcript, says_farewell, scrub_numbers, spoken_estimate, stop_calling, wrong_number
from .text import ends_in_sign_off, is_sign_off, question_type, split_sign_off
from .text import music_only, recording_objection, screen_choice, has_phrase, hold_phrase, PERSON_QUESTIONS, \
    DATA_PROMPTS, _THIS_IS_NAME
from .text import ivr_chatter, ivr_kind, language_menu, TONE_PHRASES, VOICEMAIL_PHRASES
from .turns import BargeIn, Tracker
from .tone import BeepDetector, ToneGate
from .guards import AI_DISCLOSURE, asks_if_ai, asks_who, emails_in, forbidden, mask_emails, owner_names, strip_ai_line
from . import recap
from ..opener import starts_with_opener, with_opener, without_opener

log = logging.getLogger("sparephone.voice")

CALL_START = "[The call has just connected.]"     # code-written first user turn: chat APIs start with the user
# The model is told the opening happened, not what it said: the sentence holds the owner's callback number,
# and the model needs neither the number nor the wording.
OPENING_NOTE = ("[Already spoken by the system, do not repeat: you introduced yourself as an AI assistant "
                "calling for the owner, said the call may be recorded or transcribed, gave a number to reach "
                "the owner, and asked whether to continue.]")
# A briefed call's opening is the command's own sentence (sparephone talk), and the session does not know what it
# says (a number? a recording notice? a question?), so the note is neutral: the ordinary one would tell the model
# things that may not have happened.
BRIEF_OPENING_NOTE = "[The system already spoke the opening sentence; do not repeat it.]"
SERVICE_PREBUFFER_MS = 150                         # the service holds this much before a burst starts to sound
# A turn's first frames reach back before its onset: the tracker's 10-frame onset window and its 300 ms preroll (turns.py).
PRE_OPENER_REACH_S = 0.5
# A relink (line.relinks: the service's audio.relinked) is seen up to the line's status tick (1 s) plus a read late: one
# seen this soon after the opener counts as one that may have cut it.
RELINK_SEEN_LATE_S = 2.0
# A flapping link could cut the opener without end: it is said again at most this many times (as pager.py's
# MAX_RELINK_REPEATS); one more relink that may have cut it ends the call, the gate still closed, nothing kept.
MAX_OPENER_RELINK_RESAYS = 2
CONTINUE_FRAMES = 6                                # speech frames that count as "the caller is talking again"
# Briefed calls: a model takes about 2 s to its first words, and 120 ms of any sound cancelled its reply (owner test call
# 5, 2026-12-01: a question handed over seven times in 19 s, no answer). There a join needs this much voice.
BRIEF_CONTINUE_FRAMES = 400 // 20
# ... and that voice is first decoded alone (a probe) while the model works: only words other than a backchannel
# ("Yeah.", "Mm.") join the turn and cancel the reply; anything else lets the reply go on (the offline replay of owner
# call 5: a "Yeah" after a question cancelled the reply and handed the same words over again, 2.5 s lost). Voice of
# JOIN_SURE_MS or more joins at once, and a reply ready to speak before the probe has an answer joins as before.
JOIN_SURE_MS = 1500
PROBE_HOLD_MAX_S = 1.5                             # a ready reply waits at most this long for the probe's answer
JOIN_GAP_KEEP_MS = 500                             # when the caller resumes, the wait for the model counts as at most this much quiet
EMPTY_RETRIES_IN_A_ROW = 2                         # then empty turns stay silent, as before, until words come back
# Voiced audio an empty turn over the opening needs before go_ahead_line is said. Measured on real calls (a small
# sample: six Mac-route calls, one Linux call): connect clicks were 20 to 120 ms of voiced frames, a short word on
# answering 340 ms, real speech over the opening 760 and 900 ms. Under this the turn is an ordinary silent empty turn.
GO_AHEAD_MIN_VOICED_MS = 400
# Speech too short to open a turn (under the tracker's onset) but loud enough to be a voice: owner call
# m1203-solo-linux-10 (2026-12-03) spoke at 123, 126.7 and 129 s, peaks 924 to 1871 RMS in 1 or 2 voiced frames each,
# and got no answer for 15 s. MISSED_MIN_BURSTS separate bursts of such frames within MISSED_WINDOW_S, the last frame
# MISSED_WAIT_S ago, no turn since: retry_line once, until the next turn. Frames within MISSED_AFTER_SPEECH_S of our own speech are not counted
# (echo). Ceiling: a loud click pair on a quiet line can also ask once; the upgrade is a detector that hears short
# replies (WebRTC replays, 2026-12-03, traded one miss for another).
MISSED_PEAK = 900
MISSED_MIN_BURSTS = 2             # separate bursts: one click or breath (2 frames, talk-replay of call 4 at 100.4 s) is not enough
MISSED_BURST_GAP_S = 0.2          # loud frames further apart than this start a new burst
MISSED_WAIT_S = 1.2
MISSED_AFTER_SPEECH_S = 1.0
MISSED_SHORT_TURN_MS = 100        # a turn dropped as short noise with this much voice, begun after our speech, asks too:
# owner call m1203-solo-linux-12 said a quiet "yeah" twice, 12 s apart, each dropped at 180 and 120 ms (min_speech_ms 200)
MISSED_SHORT_GAP_S = 0.5          # ... begun at least this long after our own speech (not its echo tail)
MISSED_WINDOW_S = 5.0             # frames further apart than this are not one attempt to speak
# A turn that begins this soon after the opening's last frame was written still counts as over the opening: the
# caller hears that frame later than it is written (lead_ms, the service's prebuffer, the phone link), so words
# begun on the opening's last syllable arrive just after the session thinks it has finished. Seen on two real
# Linux calls: the turn began at the opening's end, was garbled, and by the state alone was not "over" it. The Mac
# route agrees: on its pager call the listen window opened with the caller's voice already present, and on its voice
# calls a fast answer began 0.5 to 1 s after the opening's last written frame. Only the opening has a tail: after an
# ordinary reply an empty turn is just an empty turn.
GO_AHEAD_TAIL_MS = 1000
EMPTY_TURNS_BEFORE_RETRY = 2                       # turns of real speech in a row that came back with no words
# A barge-in whose transcript is the agent's own reply coming back up the line (a caller on speakerphone) is not the
# caller: the turn is dropped and the reply said again. Seen on a real call: 2.9 s into a reply the barge-in fired on
# "on a message epic of fun.", three words of the reply and the ear's garble of the next ones, and the model was
# asked about it. At most this many times per call, so a caller who really does repeat the agent's words is heard.
OWN_ECHO_MAX = 2
# An echo holds only words that have played. Counted generously: everything written (the lead included, no
# prebuffer taken off, the opposite of _heard) plus this much, for a slow line and a rough per-word estimate.
OWN_ECHO_MARGIN_MS = 1500
# Briefed calls only. Voiced audio from the far end, in total, before the model's first reply has been spoken to its
# end, that makes it not a person: someone answering a phone does not talk this long before they let the other side
# speak. Audio that arrives while the opening plays is not counted. That is a precaution, not a measurement: a reply's
# echo has come back up a real line as loud voiced audio (see OWN_ECHO_MAX), and an opening that did the same would
# hang up on a person. Its cost: a greeting that plays under the opening counts only from the opening's end. The
# figure itself is a starting one, not measured on real calls.
NOT_A_PERSON_VOICED_MS = 12000
# Before the voicemail message: the far end quiet for end_silence_ms plus this much (the tone often follows the
# greeting; voiced audio in the wait starts it again), and the most to wait for that quiet before hanging up instead.
VOICEMAIL_SETTLE_MS = 1000
VOICEMAIL_WAIT_MAX_S = 30.0
# The model is told the callback line happened, not what it said (it holds the owner's number, like the opening).
# Past the call length limit by this much the call ends at once, whatever the session is doing (waiting, a stuck
# line, a briefed call held detached). An ordinary call held detached is left to the line's detach_max_s, and the
# limit counts from the reattach when that is later. A call that is closing is bounded by CLOSING_MAX_S instead.
HARD_CEILING_S = 30.0
# A call that began closing (a goodbye, the voicemail message, the callback line, a hook's line) ends at the latest this
# long after closing began, whatever it is doing. It covers the longest closing run, said on purpose past the limit: a
# 400-character voicemail message then a 200-character callback line (about 40 s at an ordinary 15 characters a second,
# 60 s at a slow 10), the speech engine's start for each and drain_ms. A ceiling counted from the call's start cut
# such lines mid-sentence.
CLOSING_MAX_S = 120.0
# Briefed calls on a line that can send keypad tones (line.press_key): a call screen ("press 1 to be connected") or an
# early company menu heard in the first two turns or the first SCREEN_WINDOW_S gets ONE key (text.screen_choice), at
# most KEYS_MAX per call. After a key the session listens as on an unanswered call for SCREEN_ANSWER_WAIT_S: no
# voicemail message, no not-a-person, no still-there line. The first turn with words then is a person: the opening is
# said again (the person never heard it), and the call goes on as usual. A key that fails is today's behavior.
KEYS_MAX = 2
SCREEN_WINDOW_S = 30.0
SCREEN_ANSWER_WAIT_S = 45.0
# Briefed calls, before a person is confirmed (or after a key or a ringing pause): a hold queue (text.hold_phrase) is
# waited on in silence. Turns while holding are no model turns (music, the announcement again); no still-there line, no
# not-a-person rule, the call length limit and a far-end hang-up still apply. The first turn with a positive person signal
# ends the hold: the opening is said again (the far side is not recorded from the hold's start until it has played), then
# the person check as after a key. Held this long in all (a repeated announcement does not reset it): the voicemail
# message, said at once (music never goes quiet), then the callback line, as on a voicemail. A real call, row 8.
HOLD_MAX_S = 300.0
# Briefed calls with listen_first (sparephone talk; the owner, 2026-12-01: "Listen first, decide and then act"): nothing is said
# on answer until the far side speaks, or until LISTEN_FIRST_S of quiet (a person waiting quietly: the opening). The
# first words decide (_listen_first_turn): a person gets the opening; a machine the voicemail path (after its greeting,
# its beep or LISTEN_QUIET quiet); a screen or menu one key; a data prompt (zip, account) a quiet hang-up, no message,
# no key; a hold the silent wait above; anything else the one LISTEN_CHECK_LINE, and the reply decides. The far side's
# words before the opening are used in memory only: never in the model's history, and a person's never in the log.
LISTEN_FIRST_S = 6.0
LISTEN_CHECK_LINE = "Hi, is this {name}?"       # only with a label or contact name, once, after a whole greeting
LISTEN_TURN_END_S = 1.5                          # continuous quiet after which the greeting heard so far is judged whole
NO_SILENCE_S = 2.0          # listen_first: after a callee turn following our check, something is said by then (row 7)
# Briefed calls whose brief sets menu_goals or ivr_say (Ziply billing, 2026-12-01): an IVR, before an opening was said to
# this far party, is worked toward a person (_ivr_turn). A speech prompt gets the next ivr_say phrase, at most
# IVR_SAY_MAX a call; a data prompt (account, phone, PIN, ZIP, SSN) gets IVR_DATA_WAIT_S of silence, then the next
# phrase (ivr_say, or IVR_DATA_FALLBACK when the brief has menu_goals only); never a digit, never a fact. After the first
# IVR action the session holds (HOLD_MAX_S), and only a positive person signal (not IVR chatter) gets the opening.
IVR_SAY_MAX = 3
IVR_DATA_WAIT_S = 8.0
IVR_DATA_FALLBACK = ("representative", "agent", "billing")
# A language menu: silence, no hold; the listen-first quiet rule waits this long before the opening, so the IVR's next
# prompt comes first (m1201-ziply-1: its prompts came about 15 s apart).
LANGUAGE_WAIT_S = 45.0
# In-band ringback or another call-progress tone (tone.ToneGate): its frames reach nothing as audio (silence instead).
# Ringing lasts until RING_GAP_S after the last tone frame (the cadence is 2 s on, 4 s off). While ringing no timer
# speaks, and a wait for an answer after a key is kept open RING_ANSWER_S past the ringing. A real call (Gravity,
# 2026-12-01): the agent spoke into a transfer's ringback after a key.
RING_GAP_S = 5.0
RING_ANSWER_S = 10.0
# After a key: a turn shorter than this (voiced) with no positive person signal is a stray (ringing, a click): no reply.
AFTER_KEY_MIN_VOICED_MS = 1000
# Briefed calls, once a person is confirmed (the owner's test call, 2026-12-01: "yes" came back from the ear empty and the agent
# said nothing for 29 s): a callee turn with at least REPAIR_MIN_VOICED_MS of voiced audio whose words are empty or
# unusable (a music tag) gets REPAIR_LINE at once, said by code, never the model. After REPAIR_MAX of them in a row the
# next one gets REPAIR_MOVE_ON and the model goes on with UNCLEAR_NOTE (the answer is unknown). Quiet with no voiced turn
# keeps the still-there line. The ordinary empty-turn rule (two turns, then retry_line) is unchanged for other calls.
REPAIR_MIN_VOICED_MS = 250
REPAIR_MAX = 2
REPAIR_LINE = "Sorry, could you say that again?"
REPAIR_MOVE_ON = "Sorry, the line is unclear. I'll note that for {name}."
REPAIR_MOVE_ON_NO_NAME = "Sorry, the line is unclear. I'll make a note of that."
UNCLEAR_NOTE = ("[The system: the callee's answer to your last question could not be heard, and the callee was told it "
                "will be noted. Treat that answer as unknown and go on to the next question.]")
# Briefed calls with a callback line: the model ended the call in a reply that asks nothing, but it was held (its first
# reply). The callback line starts this long after the reply has played (drain_ms after its last frame was written), not
# end_grace_s: a real call lost its callee in 13 s of quiet after "Pat will confirm.". A callee turn begun in that window
# gets a normal reply only when it asks us something (_asks_us); anything else, no words included, gets the callback line.
FINAL_GAP_S = 0.3
# Briefed calls with a callback_line: the model's last reply can recap and still send no end_call (an owner test call,
# 2026-12-01: "So to recap ... Pat will confirm the visit time with you." then 18.7 s of dead air, the callee hung up). A
# model reply that asks nothing and is a recap (recap words, or it names the callee's facts: recap.has_recap) is treated
# as a held end_call that asks nothing: the FINAL_GAP_S window, then the callback line. Any other reply that asks
# nothing arms QUIET_END_S: no turn from the callee in that long after it has played, and the call ends the same way.
QUIET_END_S = 4.0
# The first QUIET_END_S after a statement is not an ending: a callee thinks, or waits for us. The offline replay of
# owner call 5 ended the call 4 s after "Pat isn't sure, but the slope ... are a possible cause" (an answer to the
# callee's question), and the callee asked about permits 2 s later live. So the first quiet hands the model
# QUIET_NOTE (it asks the next question, or recaps and ends); only quiet after a second statement ends the call.
QUIET_NOTE = ("[The system: the callee has said nothing for a few seconds after your last words. If everything in your "
              "instructions is covered, give the short recap and end the call; otherwise ask your next question.]")
# Briefed calls: an end_call the rule would honor is dropped (the reply is spoken as one with no end_call: the callee's
# next turn, or QUIET_NOTE after QUIET_END_S of quiet, goes to the model) when the callee's last turn is short with no
# leave signal and little of the brief is covered. Live call m1202-solo-pro-local-1 (a local model on CPU): a turn
# misheard as "Thanks, everybody." got "The owner will be in touch." and end_call after 4 turns, with only "needs a
# visit" of the collect list heard. Little covered is a proxy: a brief of 2 or more plan stages (or collect items
# without a plan) and not one fact recap.items recognizes (visit, fee, price, crew, email) in the callee's turns. A
# brief whose items recap.items cannot see always reads as uncovered, so its ending after a short turn costs one
# extra exchange; never more, since this drops at most EARLY_END_MAX end_calls a call. A sign-off at the end of the
# dropped reply ("Thank you, goodbye.") is not said: the call goes on. Upgrade path: count the collect items covered.
EARLY_END_MAX = 1
EARLY_END_MAX_WORDS = 4                            # "Thanks, everybody.", "Okay.", "Uh huh, yeah."
_LEAVES = re.compile(r"\b(?:bye|goodbye|no|not|nope|stop|busy|go|gotta|leave|later|done|hang|enough)\b", re.I)

# A caller who talks in pieces: each time they resume while a piece is being decoded, the decode used to be cancelled
# and the whole turn decoded again at the next pause, so on a slow ear nothing finished before they went on (an owner
# test call, 2026-12-01: three re-decodes of one growing turn, 2.8 s, 4.8 s, 6.1 s, no reply, the caller hung up). Now
# the earlier pieces' decodes run on and only the new audio is decoded; the texts are joined in order. And a turn with
# LONG_TURN_MS of audio is answered at the next pause of LONG_TURN_PAUSE_MS, without waiting for end_silence.
LONG_TURN_MS = 8000
LONG_TURN_PAUSE_MS = 300
# ... but never after a reply that invites the callee to go on or take time ("Tell me more.", "Take your time."): a
# contractor checking a calendar is quiet for longer than QUIET_END_S.
_INVITES_MORE = re.compile(r"\b(?:tell me more|go ahead|take your time|no rush|i'?ll wait|i can wait|whenever you'?re ready"
                           r"|i'?m listening|please continue|keep going|i'?ll hold)\b", re.I)
BEEP_QUIET_MS = 300                                # after a voicemail beep: this much quiet, then the message
# Briefed calls: the first callee turn with words (and the first after a re-opening) must look like a person before the
# brief's description (first_question, or the model's first reply) is said. Short (at most PERSON_MAX_WORDS words, or
# at most PERSON_MAX_S of voiced audio), a question to us, or "stop calling" and the like: a person, today's flow. Longer, no
# question, and a MACHINE_WORDS word: a machine (the not-a-person path, voicemail message included). Anything else:
# CHECK_LINE once a call, and the next turn decides (no reply in CHECK_WAIT_S, or machine talk: the machine path).
PERSON_MAX_WORDS = 12
PERSON_MAX_S = 4.0
CHECK_WAIT_S = 6.0
MACHINE_WORDS = ("leave", "message", "press", "reached", "available", "unavailable", "hours", "menu", "voicemail",
                 "mailbox", "beep", "tone", "call you back", "get back to you")
# Machine signals besides the machine phrases: a prompt that asks for keys or data, or a recorded system's words.
PROMPT_PHRASES = tuple(normalize(p) for p in ("to connect you to", "help center", "local expert",
                                              "your call is important")) + DATA_PROMPTS
REPEAT_OVERLAP = 0.8                               # a turn this close to an earlier one (tokens): a recording repeating
REPEAT_MIN_WORDS = 4                               # "Hello?" twice is a person
# A callee's question that first_question itself answers: an invitation to say why we call.
INVITATIONS = tuple(normalize(p) for p in ("can i help", "may i help", "how may i direct", "what can i do for you",
                                           "what's up", "whats up", "how can i help", "what do you need"))
YES_ONLY_WORDS = frozenset({"yes", "yeah", "yep", "sure", "okay", "ok", "speaking"})
HELLO_ONLY = frozenset({"hello", "hi", "hey", "yes", "yeah", "speaking", "good", "morning", "afternoon", "there"})
CHECK_LINE = "Sorry, am I speaking with someone at {name}?"
CHECK_LINE_NO_NAME = "Sorry, am I speaking with a person?"
CALLBACK_NOTE = "[Already spoken by the system: a sentence that says how to reach the owner.]"
VOICEMAIL_NOTE = "[Already spoken by the system: a fixed message for voicemail.]"   # it may hold a number, like the callback line
# Endings after which a briefed call's callback_line is said first: the model's word and the polite code endings.
# Never after the far side hung up, a silent not-a-person hang-up, a failed opening or failures.
# transcript_log keeps these lines as a marker and a length, not their words (they carry the owner's number).
TLOG_MARKERS = {"opening": "[opening]", "callback": "[callback line]", "voicemail": "[voicemail message]"}
CALLBACK_REASONS = frozenset({"model_end_call", "model_end_call_unanswered", "not_a_person", "silence", "max_call"})
# Briefed calls, while a reply plays (a model reply, or first_question said like one): a barge-in needs this much voiced
# audio within BARGE_WINDOW_MS, not BargeIn's 240 of 300 ms. A real call: "Yeah.", "Yeah, maybe.", "Uh sure" cut four
# replies mid-sentence, and the model then told the callee "I stop when I hear a sound on the line". A starting figure,
# not measured. Ordinary calls and code's fixed lines keep BargeIn's own figures.
BARGE_MIN_VOICED_MS = 700
BARGE_WINDOW_MS = 1000                             # also the audio the cut turn starts with: "No wait" must fit in it
# Briefed calls: a barge-in the ear does not confirm (no words, a music tag, or backchannel words only) does not take the
# floor: the turn is dropped, the model is not asked, and the cut reply goes on from the sentence it was cut in. At most
# this many times per call (both kinds together), so a callee who keeps saying "okay" to stop the agent is heard.
RESUME_MAX = 2
# Backchannel words: a callee turn of at most BACKCHANNEL_MAX_WORDS, every word part of one of these (after normalize).
BACKCHANNELS = frozenset(tuple(p.split()) for p in (
    "yeah", "yes", "yep", "okay", "ok", "uh huh", "mm", "mhm", "mm hmm", "right", "sure", "uh", "um", "got it",
    "alright", "all right", "sounds good", "i see"))
BACKCHANNEL_MAX_WORDS = 3
# A burst too short to cut that runs on past the reply's end becomes a turn of its own: one that starts within this long
# of the reply's last frame, with voiced audio in the reply's last 200 ms, was begun under the reply. Backchannel words
# only, it is dropped; a "Yes." begun after the reply ended is an answer and goes to the model.
BACKCHANNEL_TAIL_MS = 500
# Audio under a reply goes to the barge-in check alone, never to the turn tracker. A real owner call (2026-12-01) lost
# three short answers said over a question's last words ("Yeah." to "is that right?"): too short to cut, over before
# the reply's last frame was written, so no turn and no trace. At a reply's end, a voiced run of min_speech_ms (what any
# turn needs) or more that is still open, or ended in the last TAIL_WINDOW_MS of the reply as PLAYED (written plus
# lead_ms plus the service's prebuffer), is handed
# to the tracker with TAIL_PREROLL_MS before it: it becomes the start of the callee's turn. TAIL_BUFFER_MS of far audio
# is kept while a reply plays. Every interruptible reply, not only questions; the barge-in rules are unchanged.
TAIL_BUFFER_MS = 4000
TAIL_WINDOW_MS = 2500
TAIL_PREROLL_MS = 300
TAIL_GAP_MS = 300                                  # quiet inside one run: a longer gap ends it
TAIL_ECHO_MAX = 2                                  # handed runs dropped as echo per call: then they are heard
# Briefed calls with first_question: no callee turn this long after the opening (or the good-time line) ended, code says
# first_question anyway.
FIRST_QUESTION_WAIT_S = 6.0
# Said once by code when the callee's first turn is neither a clear yes nor a question ("Like that.", a turn with no
# words): a real call's misheard first turn got "Okay." and a shortened question from the model.
GOOD_TIME_LINE = "Is now a good time?"
CLEAR_YES = tuple(tuple(p.split()) for p in ("yes", "yeah", "yep", "sure", "okay", "ok", "go ahead", "i have a minute",
                                             "what's up", "how can i help", "speaking"))
CLEAR_YES_ANYWHERE = tuple(tuple(p.split()) for p in ("yes", "yeah", "sure", "i can", "go ahead", "what's up",
                                                      "i can assist", "i can help", "of course"))
QUESTION_WORDS = frozenset({"who", "what", "how", "why", "is", "are", "can", "could"})
LEAD_FILLERS = frozenset({"uh", "um", "oh", "well", "hi", "hello", "hey"})      # "Hello, yes." is a yes
NOT_YES = frozenset({"no", "not", "nope", "don't", "dont", "can't", "cant", "busy", "bad"})   # "Sure, but not now" is not


def _asks_us(text, words):
    """A question to us: a "?" at the end, a question word first, or a PERSON_QUESTIONS phrase."""
    return (text.rstrip(" \"')]").endswith("?") or bool(words and words[0].split("'")[0] in QUESTION_WORDS)
            or has_phrase(text, PERSON_QUESTIONS))


def backchannel(text):
    """Only backchannel words ("Yeah.", "Uh huh, okay.", "Mm hmm"), at most BACKCHANNEL_MAX_WORDS. "I see it" is not one."""
    w = normalize(text).split()
    if not 1 <= len(w) <= BACKCHANNEL_MAX_WORDS:
        return False

    def fits(i):
        return i == len(w) or any(tuple(w[i:i + n]) in BACKCHANNELS and fits(i + n) for n in (1, 2))
    return fits(0)


def goes_on(text):
    """The first turn is a clear yes (CLEAR_YES at its start, no NOT_YES word) or a question (a "?" at its end, or a
    QUESTION_WORDS word first)."""
    if not text:
        return False
    if text.rstrip(" \"')]").endswith("?"):
        return True
    w = normalize(text).split()
    while w and w[0] in LEAD_FILLERS:
        w = w[1:]
    if not w:
        return False
    if w[0].split("'")[0] in QUESTION_WORDS:
        return True
    if any(tuple(w[:len(p)]) == p for p in CLEAR_YES) and not NOT_YES & set(w[:4]):
        return True
    # a yes after a remark ("... but yes, I can assist") is still a yes: a real call got the good-time line after one
    return any(tuple(w[i:i + len(p)]) == p for i in range(len(w)) for p in CLEAR_YES_ANYWHERE) and not set(w[-4:]) & NOT_YES


class _SureBargeIn(BargeIn):
    """BargeIn without the full-window wait: the voiced count alone decides, so a 1 s window does not hold every
    barge-in off for a reply's first second. The first min_played_ms of a reply still cannot be cut."""

    def feed(self, frame, voiced, played_ms):
        self._win.append((frame, voiced))
        if played_ms >= self.min_played_ms and sum(v for _, v in self._win) >= self.min_voiced:
            pairs = list(self._win)
            self._win.clear()
            return pairs
        return None

    def recent_voice(self, frames=10):
        return any(v for _, v in list(self._win)[-frames:])


class State(enum.Enum):
    LISTENING = "listening"        # the floor is open; waiting for, or hearing, the caller
    THINKING = "thinking"          # a turn was handed over; nothing has been spoken yet
    SPEAKING = "speaking"          # agent audio is going into the call
    INTERRUPTED = "interrupted"    # the caller took the floor from the agent; their turn is in progress
    ENDING = "ending"              # the last words are out; waiting for them to play, then hang up
    ENDED = "ended"


@dataclass
class TurnMetrics:
    """Per reply, in milliseconds. `first_word_ms` is from the caller's last speech frame to the first
    agent frame written to the line: it does not include the service's cushion or the phone link."""
    index: int
    endpoint_ms: int = 0                 # quiet waited before the words went to speech to text (the rest of
                                         # the quiet before the commit is stt_ms, or a wait for an unfinished sentence)
    stt_ms: int = 0
    brain_first_text_ms: int = None      # commit to the first model fragment
    tts_first_audio_ms: int = None       # first sentence pushed to the first audio ready
    first_word_ms: int = None
    outcome: str = "pending"             # spoken | interrupted | joined | failed:<why> | tts_failed | not_a_person
    _t: dict = field(default_factory=dict, repr=False)


class _Speech:
    """One thing being said: the opening, a code-owned line, or a model reply."""

    def __init__(self, kind, now, *, interruptible, then, cfg, brain=None, tts=None):
        self.kind, self.interruptible, self.then = kind, interruptible, then   # then: "listen" | "end"
        self.brain, self.tts = brain, tts
        self.splitter = SentenceSplitter(cfg.max_reply_words)
        self.sentences = []
        self.brain_done = brain is None
        self.end_after = False
        self.end_held = False               # the model asked to end and was not allowed to (see _end_call)
        self.early_end = False              # its end_call was dropped as too early (_ends_early): its sign-off is not said
        self.said = 0                       # model sentences queued to be spoken (a dropped one is not; see _queue)
        self.held = []                      # briefed, with a callback line: sign-offs after said ones, not yet spoken (_queue)
        self.disclosure = False             # its first sentence is AI_DISCLOSURE, said by code (see _disclose)
        self.asked = False                  # briefed calls: the callee's turn asked what or who this is (strip_ai_line is off)
        self.empty = None                   # a reply with the disclosure and no model sentence: the failure to take once it is said
        self.last_event = now
        self.tts_t = now                    # last sign of life from text to speech (a push or audio)
        self.buf = bytearray()
        self.written = 0
        self.frames_out = 0
        self.base = 0
        self.anchor = None
        self.started = False
        self.t_start = now                  # when its first frame was written (set in _send), for transcript_log
        self.log_at = 0                     # set at a barge-in: where transcript_log stood, to undo an own echo
        self.again = False                  # a reply said a second time after its own echo cut it (see _own_echo)
        self.echo_words = []                # set at a barge-in: the words that can have played, normalized
        self.undo = None                    # set at a barge-in: how to take its mark out of the history again
        self.before = []                    # a reply said again from where it was cut: its sentences heard the first time
        self.code = None                    # briefed calls: "first_question" | "good_time", lines code says for the first turn
        self.opener = False                 # it begins with the opener (cfg.opener), pushed as its own first sentence (_say)
        self.opener_marked = False          # that sentence was written to its end (_opener_written)
        self.barge = None                   # set when it starts to play (CallSession._barge_for)


class TranscriptFile:
    """Opt-in record of the words (settings: transcript_file). Phone-number-like digits are scrubbed;
    the opening is recorded as a marker, not its text (it contains the owner's callback number)."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(self.fd, 0o600)          # an older, wider file is tightened too

    def add(self, role, text):
        os.write(self.fd, f"{role}: {scrub_numbers(text)}\n".encode())

    def close(self):
        os.close(self.fd)


class CallSession:
    def __init__(self, *, line, stt, brain, tts, vad, cfg, clock, native_end_call=True, transcript=None, dbg=None,
                 brief=None, heard_hook=None, screen_names=(), listen_first=False, caller_called=False):
        self.dbg = dbg                      # debuglog.DebugCall or None (debug mode is the owner's explicit switch)
        self.line, self.stt_engine, self.brain, self.tts, self.vad = line, stt, brain, tts, vad
        self.cfg, self.clock, self.transcript = cfg, clock, transcript
        self.brief = None if brief is None else CallBrief(**check_brief(brief))   # checked, and our own copy
        # Briefed calls only (ignored without a brief): heard_hook(text) sees each callee transcript before anything
        # else is decided about it and returns None, or a fixed line that ends the call (_hook_ends). sparephone talk
        # uses it for a recording objection.
        self.heard_hook = heard_hook if self.brief else None
        # Briefed calls only: the company or contact called (a list label, a contact name), for an early menu's choice.
        self.screen_names = tuple(screen_names or ()) if self.brief else ()
        self.keys_pressed = 0               # keypad keys the service confirmed sent (KEYS_MAX tries at most)
        self.screen_handled = False         # a key was sent and a person then answered (the opening was said again)
        self.notice_at = None               # when the opening was last written to its end; None again after a key
        self._key_tries = 0
        self._key = None                    # (poll, digit, text, notice_at) while a key press is on its way; the turn waits
        self._screen_wait_until = None      # after a key: listening as on an unanswered call until then
        self._screen_retry = None           # a turn whose key failed: it goes on through today's rules once
        self._rings_seen = 0                # line.ring_count when last attached: more after a pause = it rang
        self._reopen_why = None             # "key" | "ringing" | "hold": why the opening is owed to whoever speaks next
        self.hold_since = None              # when the current hold began (HOLD_MAX_S); None when not holding
        self._missed, self._missed_asked = [], False   # MISSED_PEAK: voiced frames too short for a turn, and asked once
        self._missed_short = None           # MISSED_SHORT_TURN_MS: when a short reply was dropped as noise
        self.held_s = 0.0                   # seconds in holds that ended (held_seconds() adds the current one)
        self.hold_queue = False             # a hold queue was heard on this call
        self._hold_words = set()            # words of the hold announcement and what came before it (near-repeats)
        # Briefed calls only: the far side called us and we answered (sparephone/voice/inbound.py). A person, so none
        # of the not-a-person screening runs: no machine phrase, long-turn, call screen, hold or person check.
        self.caller_called = bool(caller_called) and self.brief is not None
        self.person_check = "first" if self.brief and not self.caller_called else "done"   # "first" | "after_check" | "done" (see CHECK_LINE)
        self.checks_asked = 0               # CHECK_LINE said (at most once a call)
        self.person_confirmed = self.brief is None or self.caller_called   # a positive person signal was heard (briefed calls); facts wait for it
        self._unconfirmed_turns = []        # token lists of turns heard before that, for the repeat signal
        self._check_talked_over = False     # the far end was talking as CHECK_LINE ended
        self._check_since = None            # when CHECK_LINE finished: no turn in CHECK_WAIT_S is the machine path
        self.system = brief_system_prompt(cfg, self.brief, native_end_call) if self.brief else system_prompt(cfg, native_end_call)
        # Briefed calls only, in memory only, never written by this code: what was said, by whom and when (_tlog).
        # It holds a third party's words, so an ordinary call has none.
        self.transcript_log = [] if self.brief else None
        self.far_end_kind = "unknown"       # briefed calls: "person" once words passed the check, "not_a_person" (see _not_a_person)
        self.not_a_person_rule = None       # "phrase" | "long_turn"
        self.voicemail_left = False         # the brief's voicemail message was spoken to its end
        self.callback_said = False          # the brief's callback line was spoken to its end
        self._callback_begun = False        # it is started at most once per call
        self.screen_voiced = 0              # far-end speech frames counted for NOT_A_PERSON_VOICED_MS (_count_voiced)
        self.tone_wait = None               # [quiet since, give up at] while waiting to say the voicemail message
        self.listen_first = bool(listen_first) and brief is not None   # say nothing until the far side spoke (LISTEN_FIRST_S)
        self._lf_quiet_since = None         # listen_first: when the far side and we last went quiet
        self._lf_checked = False            # listen_first: LISTEN_CHECK_LINE was said
        self._lf_heard, self._lf_voiced = [], 0   # listen_first: the greeting's pieces not yet judged (memory only)
        self.listen_first_class = None      # listen_first: human | voicemail | screen | hold | data_prompt | silence | check
        self._beep = None                   # BeepDetector while waiting to leave the voicemail message
        self._tones = ToneGate()            # ringback and other call-progress tones: never a turn (RING_GAP_S)
        self.ringing_until = None           # while now < it the far side is ringing (tone frames seen)
        self.ivr_mode = False               # IVR goals: an IVR action was taken on this call (_ivr_turn)
        self.ivr_said = 0                   # ivr_say (or fallback) phrases said (IVR_SAY_MAX at most)
        self._ivr_data_at = None            # a data prompt's silent wait ends then (IVR_DATA_WAIT_S)
        self._party_opened = False          # the opening was said to the current far party (IVR rules then off)
        self._lang_until = None             # a language menu was heard: the listen-first quiet rule waits until then
        self._key_words = set()             # the words of the menu a key answered (its repeat is not a person)
        self._ivr_spoken = []               # the IVR phrases said, in order
        # [machine turns, person turns] classified so far: talk's Recorder keeps far audio heard before the notice
        # only when the turn it held was classed a machine, and drops it the moment one is classed a person
        self.far_marks = [0, 0]
        self.beep_heard = False
        self._last_callee = ""              # briefed calls: the callee's last words handed over
        self._no_callback = False           # briefed calls: the callee asked not to be called, or said it is a wrong number
        self._commit_log_at = 0             # where transcript_log stood at the last commit (a joined turn replaces its entry)
        self.state = State.LISTENING
        self.end_reason = None
        self.history = [{"role": "user", "content": CALL_START}]
        self.turns = []                     # TurnMetrics, one per committed reply
        self.tracker = Tracker()
        self.sp = None
        self.stt = None                     # the open SttStream for the current turn, if any
        self.stt_text = None
        self.stt_t = 0.0
        self.stt_took_ms = 0                # how long the last transcription took, for the debug log
        self.mark = 0                       # tracker.speech_frames when the turn was last handed over
        self.pending_user = ""
        self.turn = None
        self.fail_count = 0
        self.empty_turns = 0                # consecutive real-speech turns the engine returned with no words
        self.empty_retries = 0              # retry lines said for them since the last turn that had words
        self.repairs = 0                    # briefed: REPAIR_LINE said in a row for the current question (REPAIR_MAX)
        self.repairs_said = 0               # briefed: REPAIR_LINE and REPAIR_MOVE_ON said in all (stats)
        self._owed_note = None              # briefed: the model is asked with UNCLEAR_NOTE once REPAIR_MOVE_ON has played
        self._final_grace = False           # briefed: grace_until is FINAL_GAP_S after a held end_call that asks nothing
        self._quiet_end_at = None           # briefed: a reply that asked nothing; no callee turn by then: QUIET_NOTE, then the end
        self._quiet_nudged = False          # QUIET_NOTE went to the model since the callee last spoke
        self._quiet_was_pending = False     # a detach cleared a pending quiet end (re-armed at the reattach)
        self.tail_echoes = 0                # handed runs dropped as the reply's own words (TAIL_ECHO_MAX)
        self._pieces = None                 # earlier pieces of this turn: {"first", "n" frames covered, "segs": [[stream, text]]}
        self._cur_text = None               # the current decode's own text (without the earlier pieces)
        self._stt_upto = 0                  # frames of the turn the current decode covers
        self._long_mark = (None, 0)         # (first frame, index): LONG_TURN_MS counts from here (a joined turn's new audio)
        self._probe = None                  # briefed: voice while the model works, decoded alone: {"from", "stream"}
        self._think_at = 0                  # the turn's frame number (tracker.trimmed + index) when it was handed over:
                                            # a probe decodes what follows
        self._last_agent_text = ""          # what the agent said last (set when a line has played: the opening's real
                                            # text, never "[opening]"); a turn before the opening is a "free" one
        self._end_owed = False              # briefed: a turn began in that window; only a question to us keeps the call
        self._last_reply = ""               # briefed: the last model reply spoken to its end (for the recap check)
        self._last_asked = False            # it ended in a question: a "Yes." begun under its tail is an answer
        self.recap_said = False             # briefed: the code recap was said (recap.recap_line)
        self.end_calls_suppressed = 0       # model end_call signals not honored (see _end_call)
        self._early_ends = 0                # of those, dropped as too early (_ends_early, EARLY_END_MAX)
        self._pending_note = False          # pending_user is a system note (_commit(note=True)), not the callee's words
        self.cut = None                     # the reply the caller's current turn barged in on; None for any other turn
        self.own_echoes = 0                 # barge-in turns dropped as the agent's own echo (at most OWN_ECHO_MAX)
        self.resumed = {"backchannels_ignored": 0, "resumed_no_words": 0}   # briefed: cut replies said again (RESUME_MAX in all)
        self.backchannels_dropped = 0       # briefed: backchannel turns begun under a reply that did not cut it, dropped
        self._ur = None                     # debug only: a voice run under a reply (_under_reply)
        self._tail = collections.deque(maxlen=TAIL_BUFFER_MS // FRAME_MS)   # (frame, voiced, now) while a reply plays
        self._handed = None                 # a run handed over at a reply's end: {"asked": bool, "echo": [words]}
        self.overlap_until = None           # briefed: a turn starting before then was begun under the reply (BACKCHANNEL_TAIL_MS)
        self.overlapped = False             # the current turn was begun under a reply
        # briefed calls with first_question: "await" (the first turn), "after_next" (the next turn gets it), "done"
        self.fq_state = "await" if self.brief is not None and self.brief.first_question else None
        self.fq_since = None                # when the wait for that turn began (FIRST_QUESTION_WAIT_S)
        self.grace_until = None             # after such a reply was spoken: hang up then, unless the caller starts a turn first
        self.over_speech = False            # the caller's current turn began while speech that cannot be interrupted was playing
        self.fixed_tail_until = None        # until then a new turn still counts as begun over the opening (GO_AHEAD_TAIL_MS)
        self.go_ahead_said = False          # go_ahead_line is said at most once per call
        self.wait_total = 0.0               # seconds the caller has spent WAITING for the agent (thinking, not talking), across joins
        self._wait_from = None              # when the current waiting stretch began, or None while the caller talks
        self.gap_from = 0                   # index in tracker.frames where the quiet after the handed-over words begins
        self.prompts = 0
        self.closing = False
        self.closing_at = None              # when closing began (_start_closing): the hard ceiling counts from it
        self.cut_by_ceiling = False         # the hard ceiling ended the call in the middle of a line (stats)
        self.sentences_dropped = 0          # briefed calls: model sentences not spoken (guards.forbidden)
        self.disclosures = 0                # briefed calls: AI_DISCLOSURE said by code (guards.asks_if_ai)
        self._owner_names = owner_names(cfg.owner_name, self.brief.caller) if self.brief else ()
        self._numbers_ok = f"{self.brief.ask} {self.brief.caller}" if self.brief else ""   # runs the owner wrote may be said
        # the brief's facts by fact_key (the splitter drops "_"): (key as written, value as spoken). Read by _fill only.
        self._facts = {fact_key(k): (k, v) for k, v in self.brief.facts.items()} if self.brief else {}
        self.facts_spoken = {}              # key -> times its value was put in for a token (counts only, never the value)
        self.dropped_by = {}                # why -> model sentences dropped for it (sentences_dropped is their sum)
        self.sign_offs_dropped = 0          # a model "Thank you, goodbye." held and not said at the end (_brain_done)
        self.ai_lines_stripped = 0          # an unasked "I'm an AI assistant" taken off the start of a reply (strip_ai_line)
        self._grace_was_pending = False     # a detach cleared a pending end grace (re-armed at the reattach)
        self.hangup_at = 0.0
        self.t0 = clock.now()
        self._reattached_at = self.t0
        self.last_activity = self.t0
        self._lead_frames = max(0, cfg.lead_ms // FRAME_MS)
        self._was_detached = False
        self._opening_done = False
        # The owner's rule (opener.py): the opener (cfg.opener) is the first thing said on every call, by code (_say).
        # _opener_said: it was written to its end once on this call. opener_played_at: when it has PLAYED (the last
        # write of the opener sentence itself plus drain_ms, as talk's far_gate counts); nothing heard before then is
        # kept (opener_played). None again for a new party (_close_gate) until the re-opening's opener has played.
        self._opener_said = False
        self.opener_played_at = None
        self._first_opener_played_at = None  # the first time it played on this call (a new party does not reset it)
        self._relinks_seen = getattr(line, "relinks", 0)   # line.relinks: the phone reopened its audio (_check_relinks)
        self._opener_resays = 0                  # openers said again after a relink (MAX_OPENER_RELINK_RESAYS)
        self._after_opener = None           # the line asked for before the opener: said right after it
        self._opener_cut = False            # a detach flushed the opener's unplayed tail: say the opening again
        self._turn_pre_opener = False       # the current far-end turn began before the opener had played
        self._pending_pre_opener = False    # the same, for the words handed to the model (pending_user)
        self._quiet_until_speech = False    # after a reattach: say nothing until the far side speaks
        self._primed = False

    @property
    def max_call_s(self):
        """The call length limit in force: the brief's on a briefed call, else the settings' (which are never changed)."""
        return self.brief.max_call_s if self.brief else self.cfg.max_call_s

    # ---- logging: numbers and fixed words only; never caller or model text ----
    def _d(self, kind, **fields):
        if self.dbg is not None:
            self.dbg.record(kind, state=self.state.value, **fields)

    def _log(self, event, **nums):
        extra = " ".join(f"{k}={v}" for k, v in nums.items() if isinstance(v, (int, float, bool)))
        log.info("voice %s state=%s %s", event, self.state.value, extra)

    def opener_played(self, now=None):
        """The opener has played to its end on this call: from here what is heard may be kept (debug audio, turn
        audio, transcripts). Before it, the far side is listened to live only."""
        at = self.opener_played_at
        return at is not None and (self.clock.now() if now is None else now) >= at

    def opener_played_once(self, now=None):
        """The opener has played on this call at least once (a new party since does not undo it). For audio kept by
        its own new-party rule, as talk's machine buffer (far_marks)."""
        at = self._first_opener_played_at
        return at is not None and (self.clock.now() if now is None else now) >= at

    def _keep_turn(self):
        """The current far-end turn may be kept (logged, saved): it began after the opener had played."""
        return not self._turn_pre_opener and self.opener_played()

    # ---- public ----
    def start(self):
        """Speak the opening sentence. Code, not the model: the model is not called until it is done. With listen_first
        (a briefed call): say nothing yet; the far side's first words, or LISTEN_FIRST_S of quiet, decide."""
        if self.listen_first and not self._opening_done:
            now = self.clock.now()
            self._owe_opening(now, "listen_first")
            self._lf_quiet_since = now
            self._beep = BeepDetector()
            self._prime_brain()
            self._warm_ear(True)
            return
        self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")
        self._prime_brain()
        self._warm_ear(True)

    def _prime_brain(self):
        """Warm the model while the opening plays, so the first real reply is not the slow one. Once per call;
        it never speaks, never waits and never fails the call. Brains without a prime() (Claude) skip it."""
        if self._primed:
            return
        self._primed = True
        prime = getattr(self.brain, "prime", None)
        if prime is None:
            return
        try:
            prime(self.system, [dict(m) for m in self.history])
            self._d("brain_primed")
        except Exception as e:
            log.debug("brain prime failed: %s", type(e).__name__)

    def _warm_ear(self, on):
        """Tell an engine that goes cold when idle that a call is up (or over). Optional: engines without the pair skip it."""
        hook = getattr(self.stt_engine, "call_started" if on else "call_ended", None)
        if hook is None:
            return
        try:
            hook()
        except Exception as e:
            log.debug("ear warm-up hook failed: %s", type(e).__name__)

    def step(self):
        if self.state is State.ENDED:
            return
        now = self.clock.now()
        detached = getattr(self.line, "detached", False)
        if self._past_ceiling(now, detached):
            # the last bound, whatever state or flag the session is in (a stuck line, closing, a briefed call detached)
            sp = self.sp
            self.cut_by_ceiling = sp is not None and sp.started
            self._d("ceiling", closing=self.closing, mid_line=self.cut_by_ceiling)
            self._finish(self.end_reason or "max_call", hangup=True)
            return
        if self.line.closed():
            self._finish("far_end", hangup=True)
            return
        if self.state is State.ENDING and now >= self.hangup_at:
            self._finish(self.end_reason, hangup=True)   # before the detach check: a detach must not delay a due hang-up
            return
        if detached:
            self._while_detached(now)
            return
        if self._was_detached:
            self._reattached(now)
        self._check_relinks(now)
        frames = self.line.read_frames()
        if self.dbg is not None and self.opener_played(now):   # heard before the opener played: live only, never kept
            for f in frames:
                self.dbg.audio("rx", f)
        if self.state is State.ENDING:
            return
        for frame in frames:
            self._rx(frame, now)
            if self.state is State.ENDED:
                return
        if self.tone_wait is not None:
            self._await_quiet(now)
        if self._key is not None:
            self._poll_key(now)
        self._poll_stt(now)
        self._poll_probe(now)
        self._poll_speech(now)
        self._write_audio(now)
        self._timers(now)

    def _past_ceiling(self, now, detached):
        """The hard ceiling. A closing call: CLOSING_MAX_S after closing began (_start_closing), so a closing line said
        past the limit on purpose is not cut. An ordinary call held detached: never (the line's detach_max_s bounds
        a detach), and after a reattach the limit counts from it when that is later, so the call length rule says its
        goodbye instead of a silent hang-up. Otherwise max_call_s plus HARD_CEILING_S from the start."""
        if self.brief is None and (detached or self._was_detached):   # (_was_detached: this step reattaches)
            return False
        if self.closing and self.closing_at is not None:
            return now - self.closing_at > CLOSING_MAX_S
        return now - max(self.t0 + self.max_call_s, self._reattached_at) > HARD_CEILING_S

    def _start_closing(self, now):
        if not self.closing:
            self.closing, self.closing_at = True, now

    # ---- the service stopped our audio (a person's call holds ours) ----
    def _while_detached(self, now):
        """Nothing is said or sent, nothing is kept from before the gap. Whatever the line still hands over is dropped."""
        if self.brief is not None and self._rang():
            self.notice_at = None                # a transfer rings someone new: nothing recorded until they are told
            self._close_gate(now, "ringing")
        if self.opener_played_at is not None and now < self.opener_played_at:
            # the opener was written whole but its tail may not have played: the flush below drops it. Not said.
            self._opener_unheard()
            self._opener_cut = True
            self._d("opener_cut")
        self.line.read_frames()
        if self._was_detached or self.state in (State.ENDING, State.ENDED):
            return
        self._was_detached = True
        sp = self.sp
        if self.turn and self.turn.outcome == "pending":
            self.turn.outcome = "failed:detached"
        if sp is not None and sp.started and sp.kind == "reply":
            self._tlog("agent", self._heard(sp), "reply", sp.t_start, interrupted=True)
            self._remember("assistant", f"{self._heard(sp)} {INTERRUPT_MARK}".strip())
        self._cancel_speech()
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.pending_user, self.cut = None, None, "", None
        self._reset_wait()
        self._grace_was_pending = self.grace_until is not None
        self.grace_until = None
        self._quiet_was_pending = self._quiet_was_pending or self._quiet_end_at is not None
        self._quiet_end_at = None
        self.tracker.reset()
        self.line.flush()                    # pending speech must not play when the audio comes back
        self.state = State.LISTENING
        self._log("detached")

    def _check_relinks(self, now):
        """The phone reopened its call audio link (line.relinks): audio queued to it may never have played. If that
        can have been the opener, it was not heard: the gate closes and it is said again before anything else (as
        the service's voicemail treats a relink in its greeting). Later relinks change nothing here."""
        n = getattr(self.line, "relinks", 0)
        if not isinstance(n, int) or n == self._relinks_seen:
            return
        self._relinks_seen = n
        if self.state in (State.ENDING, State.ENDED):
            return
        sp = self.sp
        in_flight = sp is not None and sp.opener and sp.started and not sp.opener_marked
        recent = self.opener_played_at is not None and now < self.opener_played_at + RELINK_SEEN_LATE_S
        if not (in_flight or recent):
            return
        self._d("opener_relinked", speaking=sp.kind if sp is not None else "")
        self._opener_unheard()
        self._cancel_speech()
        self.line.flush()
        if self._opener_resays >= MAX_OPENER_RELINK_RESAYS:
            if sp is not None and sp.kind == "reply" and self.turn and self.turn.outcome == "pending":
                self.turn.outcome = "failed:relinked"
            self._after_opener = None
            self._to_ending(now, 0, "opener_relinked")
            return
        self._opener_resays += 1
        if sp is not None and sp.kind == "opening":
            self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")
        elif sp is not None and sp.kind in ("fixed", "ivr", "voicemail", "callback"):
            # a code line playing behind the opener: the opener alone again, then this line from its start
            self._say(" ".join(sp.sentences), kind=sp.kind, interruptible=sp.interruptible, then=sp.then, code=sp.code)
        else:
            # nothing playing, the lone opener itself, or a reply: the opener alone again, the queued line after it
            if sp is not None and sp.kind == "reply" and self.turn and self.turn.outcome == "pending":
                self.turn.outcome = "failed:relinked"
            self._say(self.cfg.opener, kind="opener", interruptible=False, then="listen")

    def _rang(self):
        return getattr(self.line, "ring_count", 0) != self._rings_seen

    def _reattached(self, now):
        rang = self._rang()
        self._rings_seen = getattr(self.line, "ring_count", 0)
        self._was_detached = False
        self._reattached_at = now
        self.tracker.reset()
        self.last_activity, self.prompts = now, 0
        self._quiet_until_speech = True
        if self._grace_was_pending and not self.closing:
            # re-armed whole, not shifted: in the gap the callee heard nothing and could not answer, so they get the
            # same end_grace_s to answer from when the audio is back as they had after the reply
            self.grace_until = now + self.cfg.end_grace_s
            self._d("end_grace", grace_ms=round(self.cfg.end_grace_s * 1000), reattached=True)
        self._grace_was_pending = False
        if self._quiet_was_pending and not self.closing:   # re-armed whole, like the grace: the gap was not quiet
            self._quiet_end_at = now + QUIET_END_S
        self._quiet_was_pending = False
        if self.tone_wait is not None:
            self.tone_wait = [now, now + VOICEMAIL_WAIT_MAX_S]
        if self.closing:
            # the detach cut a closing line (voicemail message, callback line, goodbye, a hook's line): with closing
            # set no timer would ever end the call, so it ends now with the reason it already had, the line not said again
            self._to_ending(now, 0, self.end_reason or "max_call")
        elif not self._opening_done:         # the notice was cut off before it finished: no call without it
            self.start()
        elif rang and self.brief is not None and self.tone_wait is None and self.hold_since is None:   # (a hold owes it already)
            # the pause was a transfer ringing (line.ring_count), not a hold: whoever answers may be a new person who
            # never heard the opening's AI and recording notice. As after a key: it is said to the first words heard.
            self._owe_opening(now, "ringing")
        elif self._opener_cut and self.tone_wait is None and self.hold_since is None and self._screen_wait_until is None:
            # the opener's tail was flushed: said again, with the opening, before anything else (a voicemail wait, a
            # hold or an owed re-opening say it first anyway: _say)
            self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")
        self._log("reattached", rang=rang)

    # ---- the caller's audio ----
    def _rx(self, frame, now):
        raw = frame
        if self._tones.feed(frame):              # ringback or another call-progress tone: silence to everything below
            self.ringing_until = now + RING_GAP_S
            frame = bytes(len(frame))
        voiced = self.vad.is_speech(frame)
        sp = self.sp
        if self.state is State.SPEAKING:
            self._spoke_at = now                 # MISSED_AFTER_SPEECH_S
        if self.state is State.SPEAKING and sp.interruptible:
            if sp.barge is None:
                sp.barge = self._barge_for(sp)
            # writes run lead_ms ahead of real time: count what has really played
            played = max(0, pcm_ms(sp.written) - self.cfg.lead_ms)
            if sp.disclosure and played < pcm_ms((list(sp.tts.sentence_bytes) or [sp.written + 1])[0]):
                played = 0                       # the disclosure is heard whole: no barge-in until it has played
            pairs = sp.barge.feed(frame, voiced, played)
            self._tail.append((frame, voiced, now))
            if self.dbg is not None:
                self._under_reply(voiced, played, now, barged=bool(pairs))
            if pairs:
                self._barge_in(pairs, now)
                self._count_voiced(sum(v for _, v in pairs), now)
            return
        t = self.tracker
        before, was_active = t.speech_frames, t.active
        t.feed(frame, voiced)
        if (voiced and not t.active and self.state is State.LISTENING and self.sp is None
                and now - getattr(self, "_spoke_at", 0.0) >= MISSED_AFTER_SPEECH_S and rms(frame) >= MISSED_PEAK):
            self._missed = [x for x in self._missed if now - x <= MISSED_WINDOW_S] + [now]   # MISSED_PEAK
        if self._beep is not None and not self.beep_heard and (self.tone_wait is not None or self._lf_open()):
            self._beep.feed(raw, now)            # from the answer: a beep often ends a greeting before its words are read
            self.beep_heard = bool(self._beep.beeps)
        if t.active and not was_active:
            self.screen_voiced = 0               # the long-turn rule counts one turn (_count_voiced)
            self.overlapped = self.overlap_until is not None and now < self.overlap_until
            # SPEAKING here means speech that cannot be interrupted (the opening); its tail counts too
            self.over_speech = self.state is State.SPEAKING or (self.fixed_tail_until is not None and now < self.fixed_tail_until)
            self._d("turn_start", overlapped=self.overlapped, over_speech=self.over_speech)
            self._turn_at = now                  # MISSED_SHORT_GAP_S
            # its frames reach back the tracker's onset window and preroll: begun before the opener played, the turn
            # is used live only, its audio and words never kept
            self._turn_pre_opener = not self.opener_played(now - PRE_OPENER_REACH_S)
        if t.speech_frames != before:
            self.last_activity, self.prompts = now, 0
            self._quiet_until_speech = False
            if self.tone_wait is not None:
                self.tone_wait[0] = now          # still talking (or the tone): the quiet starts again
            if self._lf_quiet_since is not None:
                self._lf_quiet_since = now       # listen_first: the far side is talking
            elif self.state is not State.SPEAKING:   # SPEAKING here: speech that cannot be interrupted; not counted
                self._count_voiced(t.speech_frames - before, now)
        if self.state is State.THINKING and t.speech_frames - self.mark >= (
                BRIEF_CONTINUE_FRAMES if self.brief is not None else CONTINUE_FRAMES):
            if self.brief is None:
                self._continue_turn(now)
            elif (t.speech_frames - self.mark) * FRAME_MS >= JOIN_SURE_MS:
                self._d("join_sure", voiced_ms=(t.speech_frames - self.mark) * FRAME_MS)
                self._continue_turn(now)
            elif self._probe is None:
                self._probe = {"stream": None}
                self._d("join_probe", voiced_ms=(t.speech_frames - self.mark) * FRAME_MS)

    def _under_reply(self, voiced, played, now, barged=False, at_end=False):
        """Debug only: a run of the far side's voice heard while a reply played. Audio under a reply goes to the
        barge-in check alone, never to the turn tracker: a run that ends (300 ms quiet), or is still open when the
        reply ends, without a barge-in is logged as under_reply_voice, so a short answer said over a reply's tail is
        seen in the log, not lost without a trace."""
        ur = self._ur
        if barged:
            self._ur = None
            return
        if voiced and not at_end:
            if ur is None:
                ur = self._ur = {"start": now, "voiced": 0, "last": now, "played_ms": played}
            ur["voiced"] += FRAME_MS
            ur["last"] = now
            return
        if ur is not None and (at_end or now - ur["last"] >= 0.3):
            self._d("under_reply_voice", voiced_ms=ur["voiced"], run_ms=round((ur["last"] - ur["start"]) * 1000) + FRAME_MS,
                    started_at_played_ms=ur["played_ms"], open_at_reply_end=at_end)
            self._ur = None

    def _barge_for(self, sp):
        if self.brief is not None and sp.kind == "reply":
            return _SureBargeIn(window_ms=BARGE_WINDOW_MS, min_voiced_ms=BARGE_MIN_VOICED_MS)
        return BargeIn()

    def _barge_in(self, pairs, now):
        sp = self.sp
        self._tail.clear()                   # the barge-in's own window starts the turn
        self._handed = None
        heard = self._heard(sp)
        self.overlapped = False
        self.cut = None                      # only the turn right after a barge-in on a reply is ever tested for echo
        if sp.kind == "reply":
            ahead, ends = sp.written + OWN_ECHO_MARGIN_MS * BYTES_PER_S // 1000, list(sp.tts.sentence_bytes)
            said = [self._spoken(s) for s in sp.sentences]     # what played: fact values, not their tokens
            played = spoken_estimate(said, ends, ahead)
            if len(ends) < len(said) and ahead >= (ends[-1] if ends else 0):
                # a streaming engine hands out a sentence's audio before it marks the sentence's end (tts.py):
                # the one being synthesized may be the one playing, and all of it counts
                played += " " + said[len(ends)]
            sp.echo_words = normalize(played).split()
            self._last_agent_text = played                # what was heard of the cut reply: its question, if it got that far
            sp.undo = (len(self.history), self.history[-1]["content"])
            self.cut = sp
            if self.brief is not None and sp.end_after:
                self._end_owed = True        # the final reply was cut: only a question keeps the call (_end_owed_turn)
        self._cancel_speech()
        self.line.flush()
        sp.log_at = len(self.transcript_log or ())
        self._tlog("agent", heard, sp.kind, sp.t_start, interrupted=True)
        self._remember("assistant", f"{heard} {INTERRUPT_MARK}".strip())
        if self.turn and sp.kind == "reply":
            self.turn.outcome = "interrupted"
        self.tracker.begin_with([f for f, _ in pairs], sum(v for _, v in pairs))
        self._turn_pre_opener = not self.opener_played(now - PRE_OPENER_REACH_S - len(pairs) * FRAME_S)
        self.screen_voiced = 0                   # a new turn for the long-turn rule
        self.over_speech = False
        self.stt, self.stt_text, self.pending_user = None, None, ""
        self.last_activity, self.prompts = now, 0
        self.state = State.INTERRUPTED
        self._log("barge_in", played_ms=pcm_ms(sp.written))
        self._d("interrupt", played_ms=pcm_ms(sp.written))

    def _continue_turn(self, now):
        """The caller kept talking after their words were handed over and before any reply was heard:
        drop the pending reply and treat old and new speech as one turn (the audio is re-transcribed whole,
        with the wait for the model squeezed to JOIN_GAP_KEEP_MS of quiet). A caller who has waited longer
        than brain_timeout_s in all, across joins, gets the retry line instead of another wait."""
        self._probe_cancel()
        if self._wait_from is not None:                   # the caller's own talking time never counts, only the waiting
            self.wait_total += now - self._wait_from
            self._wait_from = None
        if self.wait_total > self.cfg.brain_timeout_s:
            self._d("wait_bound", waited_ms=round(self.wait_total * 1000))
            self._reply_failed("waited_too_long", now)
            return
        self._squeeze_gap()
        tr = self.tracker
        self._long_mark = (tr.frames[0] if tr.frames else None, len(tr.frames))   # the long-turn rule: new audio only
        self._cancel_speech()
        if self.turn:
            self.turn.outcome = "joined"
        if self.transcript_log is not None:
            del self.transcript_log[self._commit_log_at:]     # the whole turn is logged when it is handed over again
        self.stt, self.stt_text, self.pending_user = None, None, ""
        self.state = State.LISTENING
        self._log("joined_turn")

    # ---- speech to text and end of turn ----
    def _poll_stt(self, now):
        if self.state not in (State.LISTENING, State.INTERRUPTED):
            return
        tr, cfg = self.tracker, self.cfg
        if not tr.active or self.tone_wait is not None:
            return
        if self.stt is not None:
            if tr.speech_frames - self.mark >= 3:         # the caller resumed: this piece is kept, the next one added
                self._d("stt_stale", voiced_ms=tr.speech_frames * FRAME_MS, kept=True)
                self._keep_piece(tr)
                self.stt, self.stt_text, self._cur_text = None, None, None
            else:
                for ev in self.stt.poll():
                    if ev.kind == "final":
                        self._cur_text = sanitize_transcript(ev.text)
                        if ev.stats:
                            self._d("stt_stats", **ev.stats)
                    elif ev.kind == "error":
                        self._reply_failed("stt", now, ev.why)
                        return
                if self._cur_text is not None and self.stt_text is None:
                    joined = self._joined_text(self._cur_text)
                    if joined is not None:                # every earlier piece is decoded too
                        self.stt_text = joined
                        self.stt_took_ms = round((now - self.stt_t) * 1000)
                if self.stt_text is None and now - self.stt_t > cfg.stt_timeout_s:
                    self._reply_failed("stt_slow", now)
                    return
        elif tr.silence >= cfg.end_silence_frames or (self._long_turn(tr) and tr.silence * FRAME_MS >= LONG_TURN_PAUSE_MS):
            if tr.speech_frames * FRAME_MS < cfg.min_speech_ms:     # a click or a cough, not a turn
                self._d("short_noise_dropped", voiced_ms=tr.speech_frames * FRAME_MS, min_speech_ms=cfg.min_speech_ms)
                if (tr.speech_frames * FRAME_MS >= MISSED_SHORT_TURN_MS
                        and getattr(self, "_turn_at", 0.0) - getattr(self, "_spoke_at", 0.0) >= MISSED_SHORT_GAP_S):
                    self._missed_short = now         # MISSED_SHORT_TURN_MS: a short reply, not a click
                tr.reset()
                self.cut = None
                self.state = State.LISTENING
                return
            p = self._pieces_for(tr)
            start = p["n"] if p is not None else 0         # earlier pieces are decoded already: only the new audio
            try:
                self.stt = self.stt_engine.open()
                for f in tr.frames[start:]:
                    self.stt.feed(f)
                try:                                         # the voiced seconds of what this decode gets, for the engine
                    self.stt.voice_s = sum(1 for x in tr.flags[start:] if x) * FRAME_MS / 1000 if p is not None \
                        else tr.speech_frames * FRAME_MS / 1000
                except AttributeError:
                    pass
                self._set_qtype(self.stt)
                self.stt.finish()
                self._stt_upto, self._cur_text = len(tr.frames), None
            except Exception as e:
                self.stt = None
                self._log("stt_open_failed")
                log.debug("stt open failed: %s", type(e).__name__)
                self._reply_failed("stt", now, type(e).__name__)
                return
            self.mark, self.stt_t = tr.speech_frames, now
            self.gap_from = len(tr.frames) - tr.silence
            self._d("turn_audio", turn_ms=len(tr.frames) * FRAME_MS, voiced_ms=tr.speech_frames * FRAME_MS)
            self._missed, self._missed_short, self._missed_asked = [], None, False   # a real turn: missed voice starts over
            if self.dbg is not None and self._keep_turn():
                self.dbg.turn_wav(tr.frames)
        if self.stt_text is None or self._key is not None:     # a key press on its way: the turn waits for its answer
            return
        text = self.stt_text
        retry, self._screen_retry = text == self._screen_retry, None
        if getattr(self, "_heard_key", None) != (self.stt_t, text):   # once per answer: this runs on every frame of a wait
            self._heard_key = (self.stt_t, text)                       # (live call m1203-solo-linux-10 logged one 34 times)
            self._d("heard", **({"text": text} if self._keep_turn() else {"pre_opener": True}), words=len(text.split()),
                    silence_frames=tr.silence, speech_frames=tr.speech_frames, stt_ms=self.stt_took_ms)
        if text and self.cut is not None and self.own_echoes < OWN_ECHO_MAX and own_echo(text, self.cut.echo_words):
            self._own_echo(text, now)                        # before the unfinished rule: a cut echo often ends on "to"
            return
        if (text and self._handed is not None and self.overlapped and self.tail_echoes < TAIL_ECHO_MAX
                and _pure_echo(text, self._handed["echo"])):
            self._drop_tail_echo(text, now)                  # the reply's own last words coming back, not the callee
            return
        if text and self.heard_hook is not None and not retry and self._hook_ends(text, now):
            return                                           # before the phrase rule and the unfinished wait: at once
        if self._end_owed and self._end_owed_turn(text, now):
            return                                           # begun in the window after a held end_call: the callback line
        if text and self._ivr_turn(text, now):
            return                                           # IVR goals: a speech or data prompt, or a menu while holding
        if self.hold_since is not None:
            self._while_holding(text, now)                   # every turn while holding, no words too: none is a model turn
            return
        if text and self._lf_open() and not self._ivr_on() and has_phrase(text, DATA_PROMPTS):
            self._data_prompt(text, now)                     # listen_first: a zip or account prompt gets no key, no message
            return
        lf = self._lf_open()
        if text and not retry and self._screen_key(text, now):
            if lf:
                self.listen_first_class = "screen"
            return                                           # a call screen or an early menu: one key, then listen
        if text and self._may_hold() and not self._party_opened and language_menu(text):
            self._language_menu(text, now)                   # before the hold rule: its "stay on the line" is no hold
            return
        if text and self._may_hold() and hold_phrase(text):
            if lf:
                self._lf_done("hold")
            self._hold(text, now)                            # before the phrase rule: a hold queue beats voicemail and menu
            return
        if text and self._first_turn() and machine_phrase(text) and self._ivr_machine(text, now):
            return
        if text and self._first_turn() and machine_phrase(text):
            if lf:
                self._lf_done("voicemail")
            self._not_a_person("phrase", now, text)          # before the unfinished rule too: a greeting cut at "at the"
            return
        if self._screen_wait_until is not None:
            if self._lf_open():
                self._listen_first_turn(text, now)
            else:
                self._after_key(text, now)
            return
        if text and self.person_check != "done" and self._person_gate(text, now):
            return
        if self.cut is not None and self.brief is not None and sum(self.resumed.values()) < RESUME_MAX:
            # the ear did not confirm the barge-in: no words, a music tag, or only "yeah", "okay"
            if music_only(text):
                self._resume(text, now, "resumed_no_words")
                return
            if backchannel(text):
                self._resume(text, now, "backchannels_ignored")
                return
        if text and self.brief is not None and self.overlapped and backchannel(text) and not self._last_asked \
                and not (self._handed is not None and self._handed["asked"]):   # "Yeah." to a question is an answer
            self._drop_backchannel(text)                     # begun under a reply it did not cut: not a turn
            return
        if text and self._first_turn() and music_only(text):
            text = ""                                        # "[Music]" is no first turn: it must not use up the window
        if text and self._repair_on() and music_only(text):
            text = ""                                        # a music tag or punctuation alone: no usable words
        if not text:                                         # heard nothing usable
            if self._first_question_turn(text, now):
                return
            self.stt, self.stt_text, self.cut = None, None, None
            self._d("empty_heard", voiced_frames=tr.speech_frames)
            voiced_ms = tr.speech_frames * FRAME_MS
            tr.reset()
            self.state = State.LISTENING
            if self._ringing(now):
                return                                       # ringing: no go-ahead line, no retry line
            if self.over_speech and not self.go_ahead_said and voiced_ms >= GO_AHEAD_MIN_VOICED_MS:
                # the caller spoke over the opening and the words were lost: one short line, once per call, so they
                # are not left in quiet. Not a failure, and not one of the two empty turns the retry line needs
                # (this line already asked them to speak).
                self.go_ahead_said = True
                self._d("go_ahead")
                self._say(cfg.go_ahead_line, kind="fixed", interruptible=True, then="listen")
                return
            if self._repair_on() and voiced_ms >= REPAIR_MIN_VOICED_MS:
                self._repair(now)                            # a voiced answer and no words: never quiet (REPAIR_LINE)
                return
            self.empty_turns += 1
            if self.empty_turns >= EMPTY_TURNS_BEFORE_RETRY and self.empty_retries < EMPTY_RETRIES_IN_A_ROW:
                # real speech, twice, and no words: ask once more. Never counted as a failure (a cough or a TV must
                # not hang up a call), and silent again after EMPTY_RETRIES_IN_A_ROW until some words come back.
                self.empty_turns = 0
                self.empty_retries += 1
                self._say(cfg.retry_line, kind="fixed", interruptible=True, then="listen")
        elif looks_unfinished(text) and tr.silence < cfg.max_end_silence_frames and not self._long_turn(tr):
            return                                           # keep listening: the sentence is not finished
        else:
            self.empty_turns = self.empty_retries = self.repairs = 0
            if self._first_question_turn(text, now):
                return
            self._commit(text, now)

    def _repair_on(self):
        """REPAIR_LINE is live: a briefed call talking with a confirmed person, past the opening and the first turn's
        rules (hold, a key's wait, listen-first and the check returned before this is asked)."""
        return (self.brief is not None and self.person_confirmed and self.person_check == "done" and self._opening_done
                and not self.closing and not self._lf_open())

    def _owner_first(self):
        return (self.cfg.owner_name or "").split()[0] if (self.cfg.owner_name or "").split() else ""

    def _repair(self, now):
        """A voiced callee turn came back with no usable words: REPAIR_LINE, said by code. After REPAIR_MAX in a row,
        REPAIR_MOVE_ON, and once it has played the model goes on with UNCLEAR_NOTE (_maybe_finished)."""
        self.repairs_said += 1
        if self.repairs < REPAIR_MAX:
            self.repairs += 1
            self._d("repair", count=self.repairs)
            self._log("repair", count=self.repairs)
            self._say(REPAIR_LINE, kind="fixed", interruptible=True, then="listen")
            return
        self.repairs = 0
        name = self._owner_first()
        self._d("repair_move_on")
        self._log("repair_move_on")
        self._say(REPAIR_MOVE_ON.format(name=name) if name else REPAIR_MOVE_ON_NO_NAME, kind="fixed",
                  interruptible=True, then="listen", code="move_on")
        if self.sp is not None:
            self._owed_note = UNCLEAR_NOTE

    def _end_owed_turn(self, text, now):
        """A callee turn begun in the FINAL_GAP_S window after a held end_call that asks nothing. A question to us goes
        on through the usual rules (False); anything else, no words included, gets the callback line (True)."""
        self._end_owed = False
        qwords = [w for w in normalize(text).split() if w not in LEAD_FILLERS]
        if text and qwords and _asks_us(text, qwords):
            self._d("final_window_question")
            return False
        tr = self.tracker
        if text:
            self._tlog("callee", text, "heard", now - tr.silence * FRAME_S)
            if stop_calling(text) or wrong_number(text):
                self._no_callback = True
        self.stt, self.stt_text, self.cut = None, None, None
        tr.reset()
        self.state = State.LISTENING
        self._d("final_window_callback", words=len(text.split()))
        self._end_with_callback(now, 0, "model_end_call_unanswered")
        return True

    def _callee_emails(self):
        return set().union(*(emails_in(e["text"]) for e in self.transcript_log or () if e["who"] == "callee"))

    def _own_echo(self, text, now):
        """The barge-in was the agent's own voice coming back, not the caller. The turn is dropped whole: the model
        is not asked, nothing counts as a failure or as an empty turn. The history loses the cut reply and its
        interrupt mark, and the reply is said again from its start (the barge-in cut its end off), as the same
        turn: spoken to its end it joins the history once, and an end_call it carried is honored, or held with its
        grace, exactly as decided the first time. A reply the model had not finished when it was cut comes back as
        the sentences that had arrived (the stream was cancelled at the barge-in)."""
        cut, self.cut = self.cut, None
        self._end_owed = False               # said again whole: its end_call is honored at its end as before
        self.own_echoes += 1
        self._d("own_echo", words=len(text.split()), played_ms=pcm_ms(cut.written), count=self.own_echoes)
        self._log("own_echo", words=len(text.split()), played_ms=pcm_ms(cut.written), count=self.own_echoes)
        self._say_again(cut, now, 0)

    def _resume(self, text, now, why):
        """Briefed calls: the barge-in was not confirmed by the ear (why: "resumed_no_words", or "backchannels_ignored"
        for "yeah", "okay"). Like an own echo the turn is dropped whole and the model is not asked, but the reply goes
        on from the sentence it was cut in (the sentences heard whole are not said twice). The callee on a real call:
        "I did not say anything", "Why did you stop talking?"."""
        cut, self.cut = self.cut, None
        self.resumed[why] += 1
        lead = (self.cfg.lead_ms + SERVICE_PREBUFFER_MS) * BYTES_PER_S // 1000
        heard = max(0, cut.written - lead)               # as _heard: a sentence counts as heard only once surely played
        whole = sum(1 for e in list(cut.tts.sentence_bytes)[:len(cut.sentences)] if e <= heard)
        start = min(whole, max(0, len(cut.sentences) - 1))
        n = sum(self.resumed.values())
        self._d("resumed", why=why, words=len(text.split()), played_ms=pcm_ms(cut.written), from_sentence=start, count=n)
        self._log("resumed", backchannel=why == "backchannels_ignored", played_ms=pcm_ms(cut.written), count=n)
        self._say_again(cut, now, len(cut.before) + start)

    def _drop_tail_echo(self, text, now):
        """A run handed over from under a reply (_hand_over_tail) that was the reply's own last words: not a turn. When
        it had cancelled the final window after a held end_call, the callback that window owed is said now."""
        self.tail_echoes += 1
        self.stt, self.stt_text, self.overlapped, self._handed = None, None, False, None
        self.tracker.reset()
        self.state = State.LISTENING
        self._d("tail_echo_dropped", words=len(text.split()), count=self.tail_echoes)
        self._log("tail_echo_dropped")
        if self._end_owed:
            self._end_owed = False
            self._end_with_callback(now, 0, "model_end_call_unanswered")

    def _drop_backchannel(self, text):
        """Briefed calls: "yeah" begun under a reply that it did not cut, heard after the reply ended. Not a turn."""
        self.backchannels_dropped += 1
        self.stt, self.stt_text, self.cut, self.overlapped = None, None, None, False
        self.tracker.reset()
        self.state = State.LISTENING
        self._d("backchannel_dropped", words=len(text.split()), count=self.backchannels_dropped)
        self._log("backchannel_dropped", count=self.backchannels_dropped)

    def _say_again(self, cut, now, start):
        """Say a cut reply again as the same turn, from sentence `start` of all it held (cut.before, then its own):
        spoken to its end it joins the history once, whole, and an end_call it carried is honored, or held with its
        grace, exactly as decided the first time."""
        self.stt, self.stt_text = None, None
        self.tracker.reset()
        del self.history[cut.undo[0]:]
        if self.transcript_log is not None:
            del self.transcript_log[cut.log_at:]
        self.history[-1]["content"] = cut.undo[1]
        every = cut.before + cut.sentences
        sp = _Speech("reply", now, interruptible=True, then="listen", cfg=self.cfg)
        sp.again, sp.before, sp.sentences, sp.code = True, every[:start], every[start:], cut.code
        sp.end_after, sp.end_held = cut.end_after, cut.end_held     # not through _end_call: it was counted once already
        try:
            sp.tts = self.tts.open()
            for s in sp.sentences:               # one by one, so a real interruption of it can tell what was heard
                sp.tts.push(self._spoken(s))     # the values again; the kept sentences hold the tokens
                self._d("said", text=s, source="again")
            sp.tts.finish()
        except Exception as e:
            log.debug("tts failed: %s", type(e).__name__)
            sp.tts = sp.tts or _DeadTts()
            sp.tts.failed = True                 # the usual text to speech failure path takes it from here (and cancels it)
        if self.turn:
            self.turn.outcome = "pending"
        self.sp = sp
        self.state = State.SPEAKING

    # ---- briefed calls with first_question: the callee's first turn is answered by code ----
    def _first_question_turn(self, text, now):
        """True when code answered this turn (the model is not asked). The first turn after the opening: a clear yes or
        a question gets first_question (an AI question: the disclosure, then first_question); anything else, a turn with
        no words too, gets GOOD_TIME_LINE once, and the turn after it gets first_question whatever it says. The
        not-a-person rules ran before this; stop calling and wrong number go to the model as before (no first_question),
        and a recording objection does too (talk's objection line is that turn's reply), with first_question owed to
        the next turn."""
        st = self.fq_state
        if st not in ("await", "after_next") or self.closing or self.tone_wait is not None:
            return False
        if text and (stop_calling(text) or wrong_number(text)):
            self.fq_state = "done"
            return False
        if text and recording_objection(text):
            self.fq_state, self.fq_since = "after_next", None
            return False
        ai = bool(text) and asks_if_ai(text)
        qwords = [w for w in normalize(text).split() if w not in LEAD_FILLERS]
        if (text and not ai and qwords and not set(qwords) <= HELLO_ONLY | YES_ONLY_WORDS
                and _asks_us(text, qwords) and not has_phrase(text, INVITATIONS)):   # "Hello?" is a hello; "how
            # can I help you?" invites the description, which first_question is
            # "Yeah. Who is this?": the callee asked us something. The model answers it first; first_question is owed
            # to the next turn (Linux gate, 2026-12-01: the code-spoken description went over the callee's question).
            self.fq_state, self.fq_since = "after_next", None
            self._d("first_question_after_their_question")
            return False
        if st == "await" and not ai and not goes_on(text):
            self._good_time(text, now)
        else:
            self._first_question(text, now, ai)
        return True

    def _good_time(self, text, now):
        tr = self.tracker
        self.stt, self.stt_text, self.cut = None, None, None
        if text:                                  # the model sees the turn: it goes before the line in the history
            if self.far_end_kind == "unknown":
                self.far_end_kind = "person"
            self._last_callee = text
            self._tlog("callee", text, "heard", now - tr.silence * FRAME_S)
            self._remember("user", text)
        tr.reset()
        self.state = State.LISTENING
        self.fq_state, self.fq_since = "after_next", None
        self._d("good_time", words=len(text.split()))
        self._say(GOOD_TIME_LINE, kind="fixed", interruptible=True, then="listen", code="good_time")

    def _first_question(self, text, now, disclose):
        """Say first_question as this turn's reply, word for word, with the facts' values for its tokens (the history,
        transcript_log and the debug log keep the tokens). A reply in every other way: the callee may cut it (the
        briefed barge-in rules), and spoken to its end it counts as one."""
        tr = self.tracker
        self._wait_from = now
        stt_ms = round((now - self.stt_t) * 1000) if text or tr.active else 0
        self.turn = TurnMetrics(len(self.turns) + 1, endpoint_ms=max(0, tr.silence * FRAME_MS - stt_ms), stt_ms=stt_ms)
        self.turn._t = {"commit": now, "voice_end": now - tr.silence * FRAME_S if tr.active else now}
        self.turns.append(self.turn)
        self.pending_user, self._pending_note = text, False
        self.stt, self.stt_text, self.cut = None, None, None
        self.mark = tr.speech_frames
        self._think_after(tr)                         # a probe decodes only what follows (never the turn answered)
        self.fq_since = None
        self._commit_log_at = len(self.transcript_log)
        if text:
            if self.far_end_kind == "unknown":
                self.far_end_kind = "person"
            self._last_callee = text
            self._tlog("callee", text, "heard", self.turn._t["voice_end"])
        sp = _Speech("reply", now, interruptible=True, then="listen", cfg=self.cfg)
        sp.code = "first_question"
        self.sp = sp
        if disclose:
            self._disclose(sp, now)
        try:
            if sp.tts is None:
                sp.tts = self.tts.open()
            for s in re.split(r"(?<=[.!?])\s+", self.brief.first_question):
                spoken, token, keys = self._fill(s)      # every token was checked against the facts at load
                if self._fact_before_person(keys):
                    continue
                sp.tts.push(spoken)
                sp.sentences.append(token)
                for k in keys:
                    self.facts_spoken[k] = self.facts_spoken.get(k, 0) + 1
                self._d("said", text=token, source="first_question")
            sp.tts.finish()
        except Exception as e:
            log.debug("tts failed: %s", type(e).__name__)
            sp.tts = sp.tts or _DeadTts()
            sp.tts.failed = True
        sp.tts_t = now
        self.turn._t.setdefault("first_sentence", now)
        self.state = State.THINKING
        self._log("first_question", disclosure=disclose)

    def _reset_wait(self):
        self.wait_total, self._wait_from = 0.0, None

    def _squeeze_gap(self, start=None):
        self.tracker.squeeze_silence(self.gap_from if start is None else start, JOIN_GAP_KEEP_MS // FRAME_MS)

    def _long_turn(self, tr):
        """LONG_TURN_MS of audio since the turn began, or, in a joined turn, since it was last handed to the model: a
        joined turn's old audio never counts again (a real call: every short pause of a 12 s joined turn sent it to the
        model, and the caller's next sound cancelled that reply, 19 s with no answer)."""
        first, at = self._long_mark
        base = at if tr.frames and tr.frames[0] is first and len(tr.frames) >= at else 0
        return (len(tr.frames) - base) * FRAME_MS >= LONG_TURN_MS

    def _poll_probe(self, now):
        """Briefed calls: voice heard while the model works is decoded alone once it pauses. Words other than a
        backchannel join the turn (the reply is cancelled, the turn handed over again); none let the reply go on."""
        p = self._probe
        if p is None:
            return
        if self.state is not State.THINKING:
            self._probe_cancel()
            return
        tr = self.tracker
        if p["stream"] is None:
            if tr.silence < self.cfg.end_silence_frames and p.get("hold_since") is None:
                return                                   # decoded at its pause, or at once when a reply waits on it
            start = self._index_of(tr, self._think_at)
            # what this decode covers: a "no words" answer marks only this much as judged, never voice that came
            # while it decoded
            p["upto_at"], p["upto_speech"] = tr.trimmed + len(tr.frames), tr.speech_frames
            try:
                stream = self.stt_engine.open()
                for f in tr.frames[start:]:
                    stream.feed(f)
                try:
                    stream.voice_s = sum(1 for x in tr.flags[start:] if x) * FRAME_MS / 1000
                except AttributeError:
                    pass
                self._set_qtype(stream)
                stream.finish()
            except Exception as e:
                log.debug("probe stt open failed: %s", type(e).__name__)
                self._probe = None
                self._continue_turn(now)                 # as before the probe
                return
            p["stream"] = stream
            return
        for ev in p["stream"].poll():
            if ev.kind == "error":
                self._probe = None
                self._continue_turn(now)
                return
            if ev.kind != "final":
                continue
            text = sanitize_transcript(ev.text)
            self._probe = None
            if text and not backchannel(text) and not music_only(text):
                self._d("join_words", words=len(text.split()))
                self._continue_turn(now)
            else:                                        # no words, or "Yeah.": the reply goes on
                self._d("join_no_words", words=len(text.split()))
                self.mark = p["upto_speech"]
                self._think_at = p["upto_at"]
            return

    def _set_qtype(self, stream):
        """The ear gets the type of question the agent asked last (text.question_type): the remote parakeet+turbo engine
        and local Whisper pick a short hint prompt from it (ear_server.TYPE_HINTS); other engines ignore it."""
        try:
            stream.qtype = question_type(self._last_agent_text)
        except AttributeError:
            pass

    def _think_after(self, tr):
        """The turn was handed to the model (or answered by code): a probe decodes only the audio after this point."""
        self._probe_cancel()
        self._think_at = tr.trimmed + len(tr.frames)

    @staticmethod
    def _index_of(tr, at):
        """The index in tr.frames of the turn's frame number `at` (tracker.trimmed counts frames dropped from the
        front, so the trim never shifts it): 0 when it was trimmed away (everything left came after it), at most the
        end."""
        return max(0, min(len(tr.frames), at - tr.trimmed))

    def _probe_cancel(self):
        p, self._probe = self._probe, None
        if p is not None and p["stream"] is not None:
            try:
                p["stream"].cancel()
            except Exception:
                pass

    def _keep_piece(self, tr):
        """The caller resumed while a piece was decoding (or decoded and waiting on an unfinished sentence): keep its
        decode running and its text, so the next decode gets only the new audio."""
        p = self._pieces_for(tr)
        if p is None:
            p = self._pieces = {"first": tr.frames[0] if tr.frames else None, "n": 0, "segs": []}
        p["segs"].append([self.stt, self._cur_text])
        p["n"] = self._stt_upto

    def _pieces_for(self, tr):
        """The kept pieces when they belong to this turn (its first frame is the same object, none trimmed), else None,
        their decodes cancelled."""
        p = self._pieces
        if p is None:
            return None
        if tr.frames and tr.frames[0] is p["first"] and len(tr.frames) >= p["n"]:
            return p
        self._drop_pieces()
        return None

    def _drop_pieces(self):
        for stream, text in (self._pieces or {}).get("segs", ()):
            if text is not None:
                continue                                 # decoded already: nothing to stop
            try:
                stream.cancel()
            except Exception:
                pass
        self._pieces = None

    def _joined_text(self, last):
        """The turn's text: every kept piece's text, then `last`, in order; None while a piece is still decoding."""
        p = self._pieces_for(self.tracker)
        if p is None:
            return last
        for seg in p["segs"]:
            if seg[1] is None:
                for ev in seg[0].poll():
                    if ev.kind == "final":
                        seg[1] = sanitize_transcript(ev.text)
                    elif ev.kind == "error":
                        seg[1] = ""
        if any(seg[1] is None for seg in p["segs"]):
            return None
        return " ".join(t for t in [seg[1] for seg in p["segs"]] + [last] if t).strip()

    def _commit(self, text, now, note=False):
        """Hand the callee's words to the model. `note`: a system note in their place (UNCLEAR_NOTE), not callee words:
        never in transcript_log, never read for stop phrases or questions."""
        if not self._opener_said:
            # the owner's rule: no model line before the opener. Every path says the opening first today; should one
            # not, the turn is dropped and the opening (the opener first) said instead of a reply.
            self._d("opener_owed")
            self.stt, self.stt_text, self.cut, self.pending_user = None, None, None, ""
            self._drop_pieces()
            self.tracker.reset()
            self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")
            return
        self._drop_pieces()
        if not note:
            self._quiet_nudged = False                    # the callee spoke: a later quiet gets QUIET_NOTE again first
            self._quiet_end_at = None
        tr = self.tracker
        self._wait_from = now                             # a waiting stretch starts: the caller is quiet, the model is working
        n = len(self.turns) + 1
        stt_ms = round((now - self.stt_t) * 1000)
        self.turn = TurnMetrics(n, endpoint_ms=max(0, tr.silence * FRAME_MS - stt_ms), stt_ms=stt_ms)
        self.turn._t = {"commit": now, "voice_end": now - tr.silence * FRAME_S}
        self.turns.append(self.turn)
        self.pending_user, self._pending_note = text, note
        self._pending_pre_opener = not note and not self._keep_turn()
        self.stt, self.stt_text, self.cut = None, None, None
        self.mark = tr.speech_frames
        self._think_after(tr)
        if self.brief is not None:
            # a note moves the point too: a join after it replaces only what came after it, never the answer before
            self._commit_log_at = len(self.transcript_log)
        if self.brief is not None and not note:
            if self.far_end_kind == "unknown":
                self.far_end_kind = "person"                  # words that passed the check: not proof, see the design doc
            self._last_callee = text
            if stop_calling(text) or wrong_number(text):
                self._no_callback = True            # "stop calling me", "wrong number": no number to call back is offered
            self._tlog("callee", text, "heard", self.turn._t["voice_end"])
        messages = self.history + [{"role": "user", "content": text}]
        self._d("brain_in", turns=len(messages), **({"pre_opener": True} if self._pending_pre_opener else {"user": text}),
                system_chars=len(self.system))
        try:
            stream = self.brain.start(self.system, [dict(m) for m in messages])
        except Exception as e:
            log.debug("brain start failed: %s", type(e).__name__)
            self._reply_failed("brain", now)
            return
        self.sp = _Speech("reply", now, interruptible=True, then="listen", cfg=self.cfg, brain=stream)
        if self.brief is not None and not note and asks_if_ai(text):
            self._disclose(self.sp, now)
        self.sp.asked = self.brief is not None and not note and (asks_if_ai(text) or asks_who(text))
        self.state = State.THINKING
        self._log("commit", endpoint_ms=self.turn.endpoint_ms, stt_ms=self.turn.stt_ms)

    # ---- the model's reply ----
    def _poll_speech(self, now):
        sp = self.sp
        if sp is None:
            return
        if sp.brain is not None and not sp.brain_done:
            for ev in sp.brain.poll():
                sp.last_event = now
                if ev.kind == "text":
                    for s in sp.splitter.feed(ev.text):
                        self._queue(sp, s, now)
                    if sp.splitter.done:
                        self._brain_done(sp, now)
                elif ev.kind == "end_call":
                    self._end_call(sp)
                elif ev.kind == "done":
                    self._brain_done(sp, now)
                elif ev.kind == "failed":
                    if sp.said or sp.splitter.pending:
                        self._brain_done(sp, now)            # speak what arrived, then carry on
                    else:
                        self._empty_reply(sp, now, "brain")
                if self.sp is not sp or sp.brain_done:
                    break
            if self.sp is sp and not sp.brain_done and now - sp.last_event > self.cfg.brain_timeout_s:
                if sp.said or sp.splitter.pending:
                    self._brain_done(sp, now)
                else:
                    self._empty_reply(sp, now, "brain_slow")
        sp = self.sp
        if sp is not None and sp.tts is not None and (sp.tts.failed or self._tts_stalled(sp, now)):
            self._tts_failed(now)

    def _end_call(self, sp):
        """The model asked to end the call. Honored only when an earlier model reply was fully spoken (the opening
        and the fixed lines do not count), so the caller has heard the model and answered it at least once: real
        calls had a local model say "I will tell ..." and hang up in its first reply, and prompt text did not stop
        it. A caller whose own turn is a goodbye can still leave at once. On a briefed call an end_call the rule
        would honor is dropped once when it comes too early (_ends_early). Otherwise the reply is spoken and the
        call stays up for end_grace_s (see _maybe_finished, _timers): a caller who starts a turn in that time keeps
        the call, and one who does not is not left on an open line."""
        if says_farewell(self.pending_user) or self._callee_wants_out(self.pending_user):
            sp.end_after = True
            return
        if self._may_end():
            if self._ends_early():
                self._early_ends += 1            # dropped, not held: a held reply that asks nothing ends in FINAL_GAP_S
                sp.early_end = True
                self.end_calls_suppressed += 1
                self._d("end_call_suppressed", reason="early")
                self._log("end_call_suppressed")
                return
            sp.end_after = True
            return
        self.end_calls_suppressed += 1
        sp.end_held = True
        self._d("end_call_suppressed", reason="asks_question" if self._spoken_reply() else "no_reply_spoken")
        self._log("end_call_suppressed")

    def _ends_early(self):
        """Briefed calls: the callee's last turn is short, with no leave signal (bye, no, not, stop, busy, go, ...), and
        little of the brief is covered (EARLY_END_MAX comment). Never after a system note, while closing, or past the cap."""
        b, text = self.brief, self.pending_user or ""
        need = len(b.plan or b.collect) if b is not None else 0
        if (need < 2 or self._early_ends >= EARLY_END_MAX or self.closing or self._pending_note
                or len(re.findall(r"[a-z']+", text.lower())) > EARLY_END_MAX_WORDS or "?" in text or _LEAVES.search(text)):
            return False
        return not self._recap_facts()

    def _callee_wants_out(self, text):
        """On a briefed call, a callee who asks us to stop calling or says it is a wrong number has answered: the model's
        end_call is honored at once. Found in rehearsal with a real model: held as a first reply, the agent repeated
        "the owner will be in touch" to "stop calling me" three times."""
        return self.brief is not None and bool(text) and (stop_calling(text) or wrong_number(text))

    def _may_end(self):
        """An earlier model reply was spoken to its end. On a briefed call also: the reply that carries the end_call
        does not ask a question (no sentence of it ends with "?"). Measured with a real model: it put its question
        and end_call in one reply nearly every time; held, the callee gets the grace to answer. An earlier, stricter
        rule (a whole callee turn after the first full reply) held the goodbye on the commonest call (hello, ask,
        answer, goodbye): about 6 s of quiet before the callback line, and callees hung up in it. The reply's last
        sentence may come after the end_call event: _recheck_end looks again when the whole reply is in."""
        if not self._spoken_reply():
            return False
        return self.brief is None or not self._asks(self.sp)

    def _spoken_reply(self):
        return any(t.outcome == "spoken" for t in self.turns)

    @staticmethod
    def _asks(sp):
        return sp is not None and any(s.rstrip(" \"')]").endswith("?") for s in sp.sentences)

    def _recheck_end(self, sp):
        """Briefed calls, when the whole reply is in: an end_call honored by the rule alone (not by the callee's goodbye
        or stop phrase) is held after all when a sentence that came after the end_call event asks a question."""
        if (self.brief is None or not sp.end_after or not self._asks(sp) or says_farewell(self.pending_user)
                or self._callee_wants_out(self.pending_user)):
            return
        sp.end_after, sp.end_held = False, True
        self.end_calls_suppressed += 1
        self._d("end_call_suppressed", reason="asks_question")
        self._log("end_call_suppressed")

    def _tts_stalled(self, sp, now):
        """Text to speech took text and went quiet without failing. Counts only while this code is waiting on
        it: before the first audio, or after the model finished (a slow model mid-reply is brain_timeout_s)."""
        if sp.buf or sp.tts.done or not (sp.brain_done or not sp.started):
            return False
        return now - sp.tts_t > self.cfg.tts_timeout_s

    def _disclose(self, sp, now):
        """Briefed calls: the callee asked whether this is a robot, an AI or a person (guards.asks_if_ai). Code says
        AI_DISCLOSURE as the first sentence of the reply, at once, while the model is still thinking. Held from a
        barge-in until it has played (_rx); the model's sentences after it can be interrupted as on any reply."""
        try:
            sp.tts = self.tts.open()
            sp.tts.push(AI_DISCLOSURE)
        except Exception as e:
            log.debug("tts failed: %s", type(e).__name__)
            sp.tts = sp.tts or _DeadTts()
            sp.tts.failed = True
        sp.tts_t = now
        sp.sentences.append(AI_DISCLOSURE)
        sp.disclosure = True
        self.disclosures += 1
        self.turn._t["first_sentence"] = now
        self._d("said", text=AI_DISCLOSURE, source="disclosure")
        self._log("disclosure", count=self.disclosures)

    def _empty_reply(self, sp, now, why):
        """No model sentence to speak. With the disclosure on its way, it is said to its end first (it was asked for)
        and the failure is taken then (_maybe_finished); otherwise at once."""
        if not sp.disclosure or sp.tts.failed:
            self._reply_failed(why, now)
            return
        sp.empty, sp.brain_done = why, True
        sp.brain.cancel()
        sp.tts.finish()

    def _queue(self, sp, sentence, now):
        spoken = sentence
        if self.brief is not None and sp.kind == "reply" and self.brief.callback_line:
            cut = split_sign_off(sentence)       # "I'll pass that along, goodbye.": the words, then the sign-off held
            if cut:                              # below like a sentence of its own (live inbound call in-1, 2026-12-02)
                self._queue(sp, cut[0], now)
                self._queue(sp, cut[1], now)
                return
        if self.brief is not None and sp.kind == "reply":
            if not sp.said and not sp.asked:     # the reply's start, on a turn that did not ask what or who this is
                bare = strip_ai_line(sentence)
                if bare != sentence:
                    self.ai_lines_stripped += 1
                    self._d("ai_line_stripped", count=self.ai_lines_stripped, whole=not bare)
                    if not bare:
                        return
                    sentence = bare
            # the guard reads the model's own text, tokens and all; only a sentence it passed gets its values (_fill)
            why = forbidden(sentence, self._owner_names, self._numbers_ok)
            if why == "email":                   # the callee's own address, said on this call, may be read back to them
                said = self._callee_emails()
                masked = mask_emails(sentence, said) if said else sentence
                if masked != sentence:
                    why = forbidden(masked, self._owner_names, self._numbers_ok)
            if not why:
                spoken, sentence, keys = self._fill(sentence)
                why = "unknown_fact" if spoken is None else ("fact_before_person" if self._fact_before_person(keys) else None)
            if not why and keys:                 # "I'm {name}.", "{name} will pay that.": the claim and commit rules read the values too
                why = {"claim": "claim", "commit": "commit"}.get(forbidden(spoken, self._owner_names, self._numbers_ok))
            if why:                              # never spoken, never in the history; counted, never its words
                self.sentences_dropped += 1
                self.dropped_by[why] = self.dropped_by.get(why, 0) + 1
                self._d("sentence_dropped", why=why, count=self.sentences_dropped)
                self._log("sentence_dropped", count=self.sentences_dropped)
                return
            for k in keys:
                self.facts_spoken[k] = self.facts_spoken.get(k, 0) + 1
            if sp.said and self.brief.callback_line and is_sign_off(sentence):
                # "Thank you, goodbye." after the reply's words: said or dropped when the whole reply is in (_brain_done),
                # so a goodbye is never heard before the code recap and the callback line (live call m1202-solo-linux-6)
                sp.held.append(sentence)
                return
        for s in sp.held:                        # words came after it: it was not the reply's end, said in order
            self._push(sp, s, s, now)
        sp.held.clear()
        self._push(sp, spoken, sentence, now)

    def _push(self, sp, spoken, sentence, now):
        try:
            if sp.tts is None:
                sp.tts = self.tts.open()
            sp.tts.push(spoken)                  # the values; sp.sentences (history, transcript_log, debug) keep the tokens
        except Exception as e:
            log.debug("tts failed: %s", type(e).__name__)
            sp.tts = sp.tts or _DeadTts()
            sp.tts.failed = True
        sp.tts_t = now
        sp.sentences.append(sentence)
        sp.said += 1
        self._d("said", text=sentence, source="brain")
        if self.turn and sp.kind == "reply" and sp.said == 1:
            self.turn.brain_first_text_ms = round((now - self.turn._t["commit"]) * 1000)
            self._d("brain_first_ms", ms=self.turn.brain_first_text_ms)
            self.turn._t.setdefault("first_sentence", now)     # the disclosure, when there is one, was pushed first

    def _fill(self, sentence):
        """(text to speak, the sentence with each token in its written form, the fact keys used) for a model sentence
        that passed the guard. Each {key} becomes the brief's value for it. A brace that is not a known key's token
        gives (None, sentence, []): the whole sentence is dropped, never spoken with a gap or a brace in it."""
        if "{" not in sentence and "}" not in sentence:
            return sentence, sentence, []
        spoken, token, keys, at = [], [], [], 0
        for m in FACT_TOKEN.finditer(sentence):
            hit = self._facts.get(fact_key(m.group(1)))
            if hit is None:
                return None, sentence, []
            spoken += [sentence[at:m.start()], hit[1]]
            token += [sentence[at:m.start()], "{" + hit[0] + "}"]
            keys.append(hit[0])
            at = m.end()
        spoken, token = "".join(spoken + [sentence[at:]]), "".join(token + [sentence[at:]])
        if "{" in spoken or "}" in spoken:       # a lone or nested brace
            return None, sentence, []
        return spoken, token, keys

    def _spoken(self, sentence):
        """What a kept sentence (token form) sounds like: for the re-say after an own echo and the echo's words."""
        text = self._fill(sentence)[0] if self.brief is not None else None
        return sentence if text is None else text

    def _brain_done(self, sp, now):
        if sp.brain_done:
            return
        if not sp.splitter.done:
            for s in sp.splitter.finish():
                self._queue(sp, s, now)
        sp.brain_done = True
        sp.brain.cancel()                    # a no-op for a stream that ended on its own
        self._recheck_end(sp)
        if sp.held and sp.early_end:         # the call goes on: no goodbye now (_ends_early)
            self._d("sign_off_dropped", early=True)
            sp.held.clear()
        if sp.held:                          # the reply ends in a sign-off (_queue)
            text = " ".join(sp.before + sp.sentences)
            ends = sp.end_after or sp.end_held or (                # after the nudge only a reply that arms the quiet end
                self._quiet_nudged and not self._asks(sp) and not _INVITES_MORE.search(text))
            # a callback line that says goodbye itself makes the model's a second one (live inbound call in-1, 2026-12-02)
            if ends and (self._recap_due(text) or ends_in_sign_off(self.brief.callback_line)):
                self.sign_offs_dropped += len(sp.held)       # the code recap and the callback line come next, not after it
                self._d("sign_off_dropped", count=self.sign_offs_dropped)
            else:
                for s in sp.held:
                    self._push(sp, s, s, now)
            sp.held.clear()
        if sp.said:
            sp.tts.finish()
        elif sp.end_after:
            if sp.disclosure and not sp.tts.failed:
                sp.tts.finish()              # said to its end, then the call ends (_maybe_finished)
            else:
                self._last_reply = ""        # it ended with no words: no recap was said
                self._end_with_callback(now, 0, "model_end_call")
        else:
            self._empty_reply(sp, now, "brain_empty")   # every sentence dropped is an empty reply too

    # ---- agent audio out ----
    def _write_audio(self, now):
        sp = self.sp
        if sp is None or sp.tts is None or self.state in (State.ENDING, State.ENDED):
            return
        while True:
            data = sp.tts.read(FRAME_BYTES * 50)
            if not data:
                break
            sp.buf += data
            sp.tts_t = now
        p = self._probe
        if p is not None and self.state is State.THINKING and sp.kind == "reply" and not sp.started and sp.buf:
            # the reply is ready before the probe has an answer: it is held (its audio waits in sp.buf, so this is no
            # stall) while the probe decodes at once; no words and it plays, words and the turn joins. Held past
            # PROBE_HOLD_MAX_S, the voice joins the turn as before the probe.
            if p.get("hold_since") is None:
                p["hold_since"] = now
                self._d("join_hold")
            elif now - p["hold_since"] > PROBE_HOLD_MAX_S:
                self._d("join_fallback")
                self._continue_turn(now)
            return
        if sp.anchor is None:
            if not sp.buf:
                self._maybe_finished(sp, now)
                return
            sp.anchor, sp.base = now, sp.frames_out
        due = sp.base + int((now - sp.anchor) / FRAME_S + 1e-9) + self._lead_frames
        while sp.frames_out < due:
            if len(sp.buf) >= FRAME_BYTES:
                frame = bytes(sp.buf[:FRAME_BYTES])
                del sp.buf[:FRAME_BYTES]
            elif sp.buf and sp.tts.done:
                frame = bytes(sp.buf).ljust(FRAME_BYTES, b"\0")
                sp.buf.clear()
            else:
                sp.anchor = None             # ran dry: the next audio starts a fresh burst, no catch-up
                break
            self._send(sp, frame, now)
        self._maybe_finished(sp, now)

    def _send(self, sp, frame, now):
        self.line.write(frame)
        if self.dbg is not None:
            self.dbg.audio("tx", frame)
        sp.written += len(frame)
        sp.frames_out += 1
        if sp.opener and not sp.opener_marked:
            ends = sp.tts.sentence_bytes
            if ends and sp.written >= ends[0]:   # the opener sentence itself is written to its end
                self._opener_written(sp, now)
        if sp.started:
            return
        sp.started, sp.t_start = True, now
        if sp.code == "first_question":
            self.fq_state = "done"            # only once it is heard: a turn joined before that is answered again
        if sp.kind == "reply" and not sp.again:      # said again: the caller's words and the turn's times are already in
            self.state = State.SPEAKING
            self._reset_wait()
            self._remember("user", self.pending_user, record=not self._pending_pre_opener)
            t = self.turn
            t.first_word_ms = round((now - t._t["voice_end"]) * 1000)
            if "first_sentence" in t._t:
                t.tts_first_audio_ms = round((now - t._t["first_sentence"]) * 1000)
            self._log("first_word", first_word_ms=t.first_word_ms)

    def _maybe_finished(self, sp, now):
        if self.sp is not sp or not (sp.brain_done and sp.tts.done and not sp.buf):
            return
        if self.dbg is not None and self._ur is not None:
            self._under_reply(False, 0, now, at_end=True)
        self.sp = None
        if sp.opener and not sp.opener_marked:   # a stream that does not report sentence ends: its own end then
            self._opener_written(sp, now)
        if sp.kind == "opener":                  # code's sentence alone: the line asked for before it follows at once
            self._d("opener_said")
            self.last_activity = now
            after, self._after_opener = self._after_opener, None
            if after is not None:
                text, kind, interruptible, then, code = after
                self._say(text, kind=kind, interruptible=interruptible, then=then, code=code)
            else:
                self.state = State.LISTENING
            return
        if sp.code == "check":                    # the far end still talking as it ends: no reply to it (_person_gate)
            self._check_talked_over = self.tracker.active
        full = " ".join(sp.before + sp.sentences)
        if sp.kind not in ("callback", "voicemail"):      # those may hold the owner's number, and end the call anyway
            self._last_agent_text = " ".join(self._spoken(x) for x in sp.before + sp.sentences)
        if self.fq_state in ("await", "after_next"):
            self.fq_since = now               # the opening, the good-time line, an objection's reply: wait for a turn
        if self.brief is not None and sp.kind == "reply" and sp.barge is not None and hasattr(sp.barge, "recent_voice"):
            self.overlap_until = now + BACKCHANNEL_TAIL_MS / 1000 if sp.barge.recent_voice() else None
        if sp.kind == "reply" and not sp.empty:
            self.fail_count = 0
            self.turn.outcome = "spoken"
            self._last_reply, self._last_asked = full, self._asks(sp)
        if sp.kind == "opening":
            self._opening_done = True
            self._party_opened = True
            self.notice_at = now
            self.fixed_tail_until = now + GO_AHEAD_TAIL_MS / 1000
            if self.tracker.active:       # a turn began over the opening: the quiet while the agent talked is not the caller's
                self.tracker.silence = 0
                self._squeeze_gap(0)
            note = BRIEF_OPENING_NOTE if self.brief else OPENING_NOTE
            if not (self._reopen_why and self.history[-1]["content"] == note):   # said again: noted once
                self._remember("assistant", note, record=False)
            self._record("agent", "[opening sentence]")
        elif sp.kind == "callback":       # like the opening: it holds the owner's number, so a note and a marker
            self._remember("assistant", CALLBACK_NOTE, record=False)
            self._record("agent", "[callback line]")
        elif sp.kind == "voicemail":      # the same: it may hold a number
            self._remember("assistant", VOICEMAIL_NOTE, record=False)
            self._record("agent", "[voicemail message]")
        elif sp.kind == "ivr":            # said to a machine: not the model's conversation
            self.tracker.reset()
        else:
            self._remember("assistant", full)
            if not (self._lf_open() and self.tracker.active):
                self.tracker.reset()      # listen_first: a turn begun over our check is the reply to it (row 7), kept
        self._tlog("agent", full, sp.kind, sp.t_start)
        if sp.code == "check":
            self._check_since = now
        if sp.kind == "voicemail":
            self.voicemail_left = True
        if sp.kind == "callback":
            self.callback_said = True
        self.last_activity = now
        if sp.empty:                          # the disclosure alone was said: the empty reply's failure now
            self._reply_failed(sp.empty, now)
            return
        if sp.end_held:                       # spoken to its end (an interrupted or failed reply never gets here)
            # counted from when the last frame has PLAYED (drain_ms after it was written, as for a hang-up), never
            # from when the reply was queued: a long sentence must not eat the caller's time to answer
            if self.brief is not None and self.brief.callback_line and not self._asks(sp):
                self.grace_until, self._final_grace = now + self.cfg.drain_ms / 1000 + FINAL_GAP_S, True
                self._d("end_grace", grace_ms=round(FINAL_GAP_S * 1000), final=True)
            else:
                self.grace_until, self._final_grace = now + self.cfg.drain_ms / 1000 + self.cfg.end_grace_s, False
                self._d("end_grace", grace_ms=round(self.cfg.end_grace_s * 1000))
        elif (self.brief is not None and self.brief.callback_line and sp.kind == "reply" and not sp.end_after
              and sp.then != "end" and not self.closing and not self._asks(sp)):
            if self._is_recap(full):          # the recap with no end_call: as a held end_call that asks nothing
                self.grace_until, self._final_grace = now + self.cfg.drain_ms / 1000 + FINAL_GAP_S, True
                self._d("end_grace", grace_ms=round(FINAL_GAP_S * 1000), final=True, recap=True)
            elif not _INVITES_MORE.search(full):
                self._quiet_end_at = now + self.cfg.drain_ms / 1000 + QUIET_END_S
                self._d("quiet_end_armed", quiet_ms=round(QUIET_END_S * 1000))
        if sp.end_after or sp.then == "end":
            self._tail.clear()
            self._end_with_callback(now, self.cfg.drain_ms, sp.end_after and "model_end_call" or self.end_reason or "goodbye")
        else:
            self.state = State.LISTENING
            if sp.code == "move_on" and self._owed_note:   # REPAIR_MOVE_ON played: the model goes on, the answer unknown
                note, self._owed_note = self._owed_note, None
                self._commit(note, now, note=True)
            if self.state is State.LISTENING:     # not after a note just went to the model (REPAIR_MOVE_ON)
                self._hand_over_tail(sp, full, now)
            else:
                self._tail.clear()

    def _hand_over_tail(self, sp, full, now):
        """At a reply's end: a voiced run heard under its last part becomes the start of the callee's turn (TAIL_*)."""
        buf, self._tail = list(self._tail), collections.deque(maxlen=TAIL_BUFFER_MS // FRAME_MS)
        self._handed = None
        if not buf or not sp.interruptible or self.tracker.active:
            return
        last = max((i for i, (_, v, _) in enumerate(buf) if v), default=None)
        if last is None:
            return
        start, gap, i = last, 0, last
        while i > 0 and gap * FRAME_MS < TAIL_GAP_MS:
            i -= 1
            if buf[i][1]:
                start, gap = i, 0
            else:
                gap += 1
        voiced_ms = sum(1 for _, v, _ in buf[start:last + 1] if v) * FRAME_MS
        played_end = now + (self.cfg.lead_ms + SERVICE_PREBUFFER_MS) / 1000
        if voiced_ms < self.cfg.min_speech_ms or buf[last][2] < played_end - TAIL_WINDOW_MS / 1000:
            self._d("tail_not_handed", voiced_ms=voiced_ms, ended_ms_before_played_end=round((played_end - buf[last][2]) * 1000))
            return
        first = max(0, start - TAIL_PREROLL_MS // FRAME_MS)
        last_words = normalize(" ".join(self._spoken(x) for x in sp.sentences[-2:])).split()
        self._handed = {"asked": bool(full.rstrip(" \"')]").endswith("?")), "echo": last_words}
        self.overlap_until = now + FRAME_S             # the handed run was begun under the reply
        self._d("tail_handed", voiced_ms=voiced_ms, frames=len(buf) - first, asked=self._handed["asked"],
                open=last >= len(buf) - TAIL_GAP_MS // FRAME_MS)
        for frame, _, _ in buf[first:]:
            self._rx(frame, now)
        if self.tracker.active and not self.opener_played(buf[first][2]):
            # replayed at `now`, but heard from its first frame's own time: begun before the opener had played, the
            # turn is used live only (its audio and words never kept), as a turn heard then would be
            self._turn_pre_opener = True

    def _opener_written(self, sp, now):
        """The opener (cfg.opener; alone, or the first sentence of an opening) was written to its end: it has PLAYED
        drain_ms later, as talk's far_gate counts. From then what is heard may be kept (opener_played). Timed from the
        opener's own end, not the whole opening's: a quick answer to the opening's last question is kept."""
        sp.opener_marked = True
        self._opener_said, self._opener_cut = True, False
        self.opener_played_at = now + self.cfg.drain_ms / 1000
        # the opener's last frame written; the gate opens drain_ms later (compare with the route's own playout log)
        self._d("opener_written", drain_ms=self.cfg.drain_ms)
        if self._first_opener_played_at is None:
            self._first_opener_played_at = self.opener_played_at

    def _opener_unheard(self):
        """The opener may not have been heard (a detach flushed its tail, a relink cut it): not said, the gate closed,
        and if it was the call's first, not played once either. A turn already open stays live only."""
        if self._first_opener_played_at is not None and self._first_opener_played_at == self.opener_played_at:
            self._first_opener_played_at = None
        self._opener_said, self.opener_played_at = False, None
        self._turn_pre_opener = True

    def _close_gate(self, now, why):
        """A new party may be on the line (a key press, a transfer ringing, a hold): nothing they say is kept until
        the re-opening's opener has played to them. The opener stays said for the call (_opener_said): lines to a
        menu are not held behind another lone opener."""
        self._turn_pre_opener = True             # a turn already open is theirs too: live only
        if self.opener_played_at is not None:
            self.opener_played_at = None
            self._d("opener_gate_closed", why=why)

    def _tts_failed(self, now):
        sp = self.sp
        if sp.kind in ("opening", "opener"):     # the notice (or the opener alone) could not be given: no call without it
            self._after_opener = None            # the line queued behind the opener is never said without it
            self._cancel_speech()
            self._to_ending(now, 0, "opening_failed")
            return
        heard = self._heard(sp) if sp.started else " ".join(sp.before)
        self._d("tts_failed", why="tts", speaking=sp.kind, error=getattr(sp.tts, "error", "") or "")   # debug log only: reason word, exception type name
        self._cancel_speech()
        self.line.flush()
        if sp.started or sp.before:
            self._tlog("agent", heard, sp.kind, sp.t_start, interrupted=True)
            self._remember("assistant", f"{heard} {INTERRUPT_MARK}".strip())
        if self.turn and sp.kind == "reply":
            self.turn.outcome = "tts_failed"
        self.fail_count += 1
        self._reset_wait()
        self.tracker.reset()
        self._log("tts_failed", failures=self.fail_count)
        if self.fail_count >= 2 or sp.then == "end" or sp.end_after:
            self._to_ending(now, 0, self.end_reason or ("model_end_call" if sp.end_after else "failures"))
        else:
            self.state = State.LISTENING

    def _reply_failed(self, why, now, error=""):
        """Nothing usable came back (no words, no model, too slow): say so once, then try again; the second
        failure in a row ends the call politely. `error` is an exception's type name, for the debug log only."""
        if self.hold_since is not None:          # no retry line into a hold queue: the turn is dropped
            if self.stt is not None:
                self.stt.cancel()
            self.stt, self.stt_text, self.cut = None, None, None
            self.tracker.reset()
            self.state = State.LISTENING
            self._d("hold_turn_failed", why=why)
            return
        self._d("reply_failed", why=why, error=error)
        self._cancel_speech_but_opener()
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.pending_user, self.cut = None, None, "", None
        if self.turn and self.turn.outcome == "pending":
            self.turn.outcome = f"failed:{why}"
        self.fail_count += 1
        self._reset_wait()
        self.tracker.reset()
        self._log("reply_failed", failures=self.fail_count)
        if self.fail_count >= 2:
            self.end_reason = "failures"
            self._say(self.cfg.goodbye_line, kind="fixed", interruptible=False, then="end")
        else:
            self._say(self.cfg.retry_line, kind="fixed", interruptible=True, then="listen")

    # ---- helpers ----
    def _say(self, text, *, kind, interruptible, then, code=None):
        """Say a code-owned line. The owner's rule is kept here, for every path: the opening always begins with
        the opener (cfg.opener), and any other line asked for before the opener was said on this call waits while the
        opener is said alone first (non-interruptible), then follows at once (_maybe_finished)."""
        now = self.clock.now()
        if kind == "opening" and self._opener_playing() and without_opener(text, self.cfg.opener):
            # the lone opener is playing: never cut, the rest of the opening follows it at once (not a second opener)
            self._after_opener = (without_opener(text, self.cfg.opener), "opening_rest", interruptible, then, code)
            return
        if kind == "opening_rest":           # the opening after a lone opener that has just been said to its end
            kind = "opening"
        elif kind == "opening":
            text = with_opener(text, self.cfg.opener)
            self._after_opener = None
        elif kind != "opener" and not self._opener_said:
            self._after_opener = (text, kind, interruptible, then, code)
            cur = self.sp
            if cur is not None and cur.kind == "opener" and cur.started:
                # the opener alone is already playing: it is never cut for this line (a cut copy and then the whole
                # sentence again), the line just takes the place of the one queued behind it
                return
            text, kind, interruptible, then, code = self.cfg.opener, "opener", False, "listen", None
        # the opener and the rest are two sentences of one line, so the opener's own end is known (sentence_bytes[0]):
        # the recording gate opens when IT has played, not when the whole opening has (_send)
        parts = [text]
        if starts_with_opener(text, self.cfg.opener):
            rest = without_opener(text, self.cfg.opener)
            parts = [self.cfg.opener] + ([rest] if rest else [])
        try:
            tts = self.tts.open()
            for part in parts:
                tts.push(part)
            tts.finish()
        except Exception as e:
            log.debug("tts open failed: %s", type(e).__name__)
            self._after_opener = None
            self._to_ending(now, 0, "opening_failed" if kind in ("opening", "opener")
                            else (self.end_reason or "failures"))
            return
        if kind in ("callback", "voicemail"):   # that it was said, never its words: they may hold the owner's number
            self._d("said", source=kind, chars=len(text))
        else:
            self._d("said", text=text, source=kind)
        sp = _Speech(kind, now, interruptible=interruptible, then=then, cfg=self.cfg, tts=tts)
        sp.sentences = parts
        sp.opener = starts_with_opener(text, self.cfg.opener)
        if code is not None:
            sp.code = code
        self.sp = sp
        self.state = State.SPEAKING

    def _heard(self, sp):
        """What the caller plausibly heard, for the transcript mark and the interrupt cut. "Written minus lead"
        runs ahead of the truth: the service prebuffers about 0.15 s before the first sound of a burst, so
        that much of the written-minus-lead figure has not played yet. We subtract it (conservative: less
        counts as heard, never more). The other error goes the same safe way and is left uncounted: up to
        0.30 s already in the player's pipe still plays after audio_flush, which only means the caller
        heard a little more than the mark says."""
        lead = (self.cfg.lead_ms + SERVICE_PREBUFFER_MS) * BYTES_PER_S // 1000
        heard = spoken_estimate(sp.sentences, sp.tts.sentence_bytes, max(0, sp.written - lead))
        return " ".join(sp.before + [heard]).strip() if sp.before else heard   # said again from the cut: the first part too

    def stats(self):
        """Numbers about the call that are not per-turn: audio the line discarded because the reader stalled,
        model end_call signals that were not honored, barge-ins dropped as the agent's own echo, the speech
        engine's time to first audio per sentence (median and worst, in milliseconds), and on briefed calls the
        guards: model sentences dropped, AI disclosures said, and whether the hard ceiling cut a line."""
        ttfa = sorted(getattr(getattr(self, "tts", None), "first_audio_ms", None) or [])
        return {"stale_audio_dropped_ms": getattr(self.line, "stale_dropped_ms", 0),
                "stale_audio_events": getattr(self.line, "stale_events", 0),
                "detaches": getattr(self.line, "detach_count", 0),
                "end_calls_suppressed": getattr(self, "end_calls_suppressed", 0),
                "own_echoes": getattr(self, "own_echoes", 0),
                "sentences_dropped": getattr(self, "sentences_dropped", 0),
                "ai_disclosures": getattr(self, "disclosures", 0),
                "cut_by_ceiling": getattr(self, "cut_by_ceiling", False),
                "tts_sentences": len(ttfa),
                "tts_first_audio_ms_median": round(statistics.median(ttfa)) if ttfa else 0,
                "tts_first_audio_ms_max": ttfa[-1] if ttfa else 0}

    def guard_stats(self):
        """Briefed calls: model sentences dropped by reason, unasked AI lines stripped, and how often each fact's value
        was said (keys and counts only, never a value). Kept apart from stats(), whose keys other code pins."""
        resumed = getattr(self, "resumed", {})
        return {"sentences_dropped_by": dict(getattr(self, "dropped_by", {})),
                "ai_line_stripped": getattr(self, "ai_lines_stripped", 0),
                "sign_offs_dropped": getattr(self, "sign_offs_dropped", 0),   # a model goodbye the code recap replaced
                "facts_spoken": dict(getattr(self, "facts_spoken", {})),
                # barge-ins the ear did not confirm, the reply said on from the cut (RESUME_MAX in all), and
                # backchannel turns begun under a reply that did not cut it
                "backchannels_ignored": resumed.get("backchannels_ignored", 0),
                "resumed_no_words": resumed.get("resumed_no_words", 0),
                "backchannels_dropped": getattr(self, "backchannels_dropped", 0)}

    def _opener_playing(self):
        """The opener alone has begun to play: content paths never cut it (it would be heard cut, then whole again)."""
        sp = self.sp
        return sp is not None and sp.kind == "opener" and sp.started

    def _cancel_speech_but_opener(self):
        """Cancel what is being said, unless it is the lone opener already playing: then only the line queued
        behind it is dropped, and the opener plays to its end (a detach, a TTS failure or the end still cut it)."""
        if self._opener_playing():
            self._after_opener = None
            return
        self._cancel_speech()

    def _cancel_speech(self):
        sp, self.sp = self.sp, None
        if sp is None:
            return
        if sp.tts is not None:
            sp.tts.cancel()
        if sp.brain is not None:
            sp.brain.cancel()

    def _remember(self, role, text, record=None):
        """Add to what the model sees. Same-role neighbors merge, so the roles always alternate. `record`: also to the
        transcript file; by default the agent's lines are, and the caller's only when heard after the opener played."""
        if record is None:
            record = role != "user" or self._keep_turn()
        text = text or ("[no speech]" if role == "assistant" else "")
        if not text:
            return
        if self.history and self.history[-1]["role"] == role:
            self.history[-1]["content"] += " " + text
        else:
            self.history.append({"role": role, "content": text})
        if record:
            self._record("agent" if role == "assistant" else "caller", text)

    def _record(self, who, text):
        if self.transcript:
            self.transcript.add(who, text)

    def _tlog(self, who, text, kind, t, **more):
        """One line of transcript_log (briefed calls only): {"t", "who", "text", "kind"}. `t` is seconds since the
        call started: for the agent, when the line's first audio was written; for the callee, when they stopped
        speaking. An agent line that was cut holds the heard part and "interrupted": True; one of which nothing
        was heard is left out. The opening, the callback line and the voicemail message are a marker and "chars"
        (the length of what was said), never their words: they carry the owner's number."""
        if self.transcript_log is None or not text:
            return
        if kind in TLOG_MARKERS:
            text, more = TLOG_MARKERS[kind], dict(more, chars=len(text))
        if who == "callee" and "pre_opener" not in more and not self._keep_turn():
            more = dict(more, pre_opener=True)   # heard before the opener played: used live, never stored (talk.py)
        kind = kind if kind in ("opening", "reply", "heard") else "fixed"   # the voicemail message and the callback line are fixed lines
        self.transcript_log.append({"t": round(max(0.0, t - self.t0), 2), "who": who, "text": text, "kind": kind, **more})

    # ---- briefed calls: is the far end a person, and the lines code says at the end ----
    def _screening(self):
        """The not-a-person rule is live: a briefed call, and no model reply has been spoken to its end yet (the
        predicate of _end_call). After that the far end has let a reply play out, and what they say is theirs to
        say: "I was in the office during business hours" must not hang up a call."""
        return (self.brief is not None and not self.caller_called and self.far_end_kind != "not_a_person"
                and not self.closing and not any(t.outcome == "spoken" for t in self.turns))

    def _first_turn(self):
        """The phrase rule's window, narrower than _screening: only the far end's FIRST turn (one that began before,
        during or after the opening, and the same turn carried on while the model thought: joined, or cut into the
        model's reply: interrupted, so "Hi, you've reached Dana." then a pause then "please leave a message after the
        tone" is caught; machine_phrase's person cues guard a person who cuts in), and only while no model reply has
        been spoken to its end. A person's later "please hold" or "leave a message with me" is theirs."""
        return self._screening() and all(t.outcome in ("joined", "interrupted") for t in self.turns)

    def _count_voiced(self, frames, now):
        """The long-turn rule, live: it does not wait for a pause or for speech to text (a hold line never pauses).
        It counts ONE continuous far-end turn (screen_voiced starts again with each new turn, _rx and _barge_in), and
        only until the model's first reply begins to play: a barge-in, a slow model's retry line or a noisy shop
        must not add separate turns up to a hang-up on a person."""
        if self.brief is None:
            return
        if (any(t.first_word_ms is not None for t in self.turns) or self._screen_wait_until is not None
                or self.hold_since is not None):
            return                               # after a key: ringing or hold audio, bounded by SCREEN_ANSWER_WAIT_S;
                                                 # holding: hold music, bounded by HOLD_MAX_S
        self.screen_voiced += frames
        if self.screen_voiced * FRAME_MS >= NOT_A_PERSON_VOICED_MS and self._screening():
            self._not_a_person("long_turn", now)

    def _not_a_person(self, rule, now, text=""):
        """The far end is voicemail, a menu or a hold line (text.machine_phrase, or NOT_A_PERSON_VOICED_MS). The
        model is not asked, and a reply it was preparing is dropped. With a voicemail message in the brief: wait
        for quiet (_await_quiet), say it once, end. Without: hang up at once, nothing said."""
        # The long-turn rule alone never leaves the message: 12 s of voiced audio is as likely a hold message as a
        # greeting, and a message left to a hold line is wrong. Only a matched phrase leaves it.
        tr, leave = self.tracker, bool(self.brief.voicemail_message) and rule in ("phrase", "check")
        self._far_mark(False)
        self.far_end_kind, self.not_a_person_rule = "not_a_person", rule
        self._screen_wait_until = None
        voiced_ms = self.screen_voiced * FRAME_MS
        self._d("not_a_person", rule=rule, words=len(text.split()), voiced_ms=voiced_ms, voicemail=leave)
        self._log("not_a_person", phrase=rule == "phrase", voiced_ms=voiced_ms, voicemail=leave)
        self._tlog("callee", text, "heard", now - tr.silence * FRAME_S)
        if leave:
            self._cancel_speech_but_opener()     # the opener plays on; the message waits for the beep (_await_quiet)
        else:
            self._cancel_speech()
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.pending_user, self.cut = None, None, "", None
        if self.turn and self.turn.outcome == "pending":
            self.turn.outcome = "not_a_person"
        self._reset_wait()
        self.grace_until = None
        if not leave:
            self._to_ending(now, 0, "not_a_person")
            return
        quiet_from = now - tr.silence * FRAME_S if rule == "phrase" else now   # a transcript: the turn's quiet counts
        tr.reset()
        self.state = State.SPEAKING if self._opener_playing() else State.LISTENING
        self.tone_wait = [quiet_from, now + VOICEMAIL_WAIT_MAX_S]
        if self._beep is None:
            self._beep = BeepDetector()

    def _await_quiet(self, now):
        quiet_from, give_up = self.tone_wait
        if now >= give_up:                   # it never went quiet (hold music): nothing is left
            self.tone_wait = None
            self._to_ending(now, 0, "not_a_person")
        elif now - quiet_from >= (BEEP_QUIET_MS if self.beep_heard else self.cfg.end_silence_ms + VOICEMAIL_SETTLE_MS) / 1000:
            self.tone_wait = None
            self.tracker.reset()
            self._start_closing(now)         # the call length limit must not cut the message
            self.end_reason = "not_a_person"
            self._say(self.brief.voicemail_message, kind="voicemail", interruptible=False, then="end")

    def _turn_kind(self, text):
        """"person", "machine" or "unsure" for a turn heard before a person was confirmed. Unknown is not a person:
        only a positive signal is (a yes or a hello, a question to us, a self-introduction), and a long turn alone is
        never one. Machine first: a machine phrase, a prompt for keys or data, or nearly the same words again."""
        toks = normalize(text).split()
        repeat = len(toks) >= REPEAT_MIN_WORDS and any(
            len(set(toks) & set(t)) / max(len(set(toks)), len(set(t))) >= REPEAT_OVERLAP for t in self._unconfirmed_turns)
        self._unconfirmed_turns.append(toks)
        if repeat or machine_phrase(text) or has_phrase(text, PROMPT_PHRASES):
            return "machine"
        if stop_calling(text) or wrong_number(text) or recording_objection(text) or asks_if_ai(text):
            return "person"                      # today's rules for these: none of them says the description
        words = [w for w in toks if w not in LEAD_FILLERS] or toks
        if (_asks_us(text, words) or (words and words[0] in ("speaking",)) or set(toks) <= HELLO_ONLY
                or any(tuple(words[:len(p)]) == p for p in CLEAR_YES) and not NOT_YES & set(words[:4])
                or _THIS_IS_NAME.search(text or "") or (len(toks) >= 2 and toks[-1] == "speaking")):
            return "person"
        long = (len(toks) > PERSON_MAX_WORDS and self.tracker.speech_frames * FRAME_MS > PERSON_MAX_S * 1000)
        return "machine" if long and has_phrase(text, MACHINE_WORDS) else "unsure"

    def _fact_before_person(self, keys):
        """Code's guard: no fact value is spoken before a person was confirmed. Logged as a count, never the value."""
        if not keys or self.person_confirmed:
            return False
        self._d("fact_before_person", keys=len(keys))
        self._log("fact_before_person", keys=len(keys))
        return True

    def _person_gate(self, text, now):
        """Briefed calls, the first turn with words (and the one after a re-opening, or after CHECK_LINE): True when
        code took the turn (the machine path, or CHECK_LINE); False: a person, the turn goes on as today."""
        kind = self._turn_kind(text)
        reply = (kind == "unsure" and self.person_check == "after_check" and not self.over_speech
                 and not self._check_talked_over)
        if kind == "person" or reply:            # a positive signal, or a reply to the check begun after it was said
            self._far_mark(True)
            self.person_check, self._check_since, self.person_confirmed = "done", None, True
            self._unconfirmed_turns = []
            return False
        self._d("person_check", turn_kind=kind, words=len(text.split()), voiced_ms=self.tracker.speech_frames * FRAME_MS)
        self._log("person_check", machine=kind == "machine", checks=self.checks_asked)
        if kind == "machine" or self.checks_asked:
            self.person_check, self._check_since = "done", None
            self._not_a_person("phrase" if kind == "machine" else "check", now, text)
            return True
        tr = self.tracker
        self.checks_asked += 1
        self.person_check, self._check_since = "after_check", None
        self.stt, self.stt_text, self.cut = None, None, None
        self._tlog("callee", text, "heard", now - tr.silence * FRAME_S)
        self._remember("user", text)
        tr.reset()
        self.state = State.LISTENING
        self.fq_since = None                     # the first question waits for the answer to the check
        name = " ".join(self.screen_names[0].replace("-", " ").replace("_", " ").split()) if self.screen_names else ""
        # not interruptible: a turn begun over it is the far end talking on (a greeting), not a reply to it
        self._say(CHECK_LINE.format(name=name) if name else CHECK_LINE_NO_NAME, kind="fixed", interruptible=False,
                  then="listen", code="check")
        return True

    def _screen_key(self, text, now):
        """Briefed calls: a call screen or an early company menu (text.screen_choice) gets one key, sent through the
        line (the service's send_dtmf, as `sparephone keys`). True when a key is on its way: the turn waits for the
        service's answer (_poll_key). Only in the first two turns or the first SCREEN_WINDOW_S, before any model reply
        was spoken, at most KEYS_MAX tries a call."""
        press = getattr(self.line, "press_key", None)
        if press is None or self.brief is None or self._key_tries >= KEYS_MAX or not self._screening():
            return False
        if len(self.turns) >= 2 and now - self.t0 > SCREEN_WINDOW_S:
            return False
        digit = screen_choice(text, self.screen_names, self.brief.menu_goals)
        if digit is None:
            return False
        self._key_tries += 1
        try:
            poll = press(digit)
        except Exception as e:
            log.debug("key press failed: %s", type(e).__name__)
            self._log("key_failed", digit=int(digit), tries=self._key_tries)
            return False                          # today's rules take the turn, in this same pass
        self._key = (poll, digit, text, self.notice_at)
        self._far_mark(False)
        self._key_words = set(normalize(text).split())
        self.notice_at = None                     # the far side is not recorded from here (talk's far_gate)
        self._d("key_sent", digit=int(digit), tries=self._key_tries)
        self._log("key_sent", digit=int(digit), tries=self._key_tries)
        return True

    def _poll_key(self, now):
        """The service's answer to a key press. Sent: the turn is dropped and the session listens as on an unanswered
        call (_after_key). Refused or failed: the held turn goes on through today's rules (voicemail, not a person)."""
        poll, digit, text, notice_at = self._key
        try:
            ok = poll()
        except Exception as e:
            log.debug("key press failed: %s", type(e).__name__)
            ok = False
        if ok is None:
            return
        self._key = None
        if ok is not True:
            self._screen_retry = text
            if ok is False and self._screen_wait_until is None and not self._rang() and not self._was_detached:
                self.notice_at = notice_at       # no tone went out and no re-opening is owed: the gate as it was
            self._d("key_failed", digit=int(digit), tries=self._key_tries)
            self._log("key_failed", digit=int(digit), tries=self._key_tries)
            return
        self.keys_pressed += 1
        if self.closing or self.state in (State.ENDING, State.ENDED):
            return
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.cut = None, None, None
        self.tracker.reset()
        if self.state is State.INTERRUPTED:
            self.state = State.LISTENING
        self._owe_opening(now, "key")
        if self.brief.menu_goals:
            self.ivr_mode = True
        self._d("key_pressed", digit=int(digit), count=self.keys_pressed)
        self._log("key_pressed", digit=int(digit), count=self.keys_pressed)

    def _owe_opening(self, now, why):
        """After a key press or a ringing pause: listen as on an unanswered call (SCREEN_ANSWER_WAIT_S); the first
        words heard get the opening again (_after_key). notice_at stays None until it was said (talk's far_gate)."""
        self.notice_at = self.fq_since = None
        self._close_gate(now, why)               # nothing the new party says is kept before the re-opening's opener
        self._party_opened = False               # a new party: the IVR rules apply again until the opening is said
        self._reopen_why = why
        self._screen_wait_until = now + SCREEN_ANSWER_WAIT_S
        self.last_activity, self.prompts = now, 0

    def _after_key(self, text, now):
        """A turn after a key press (or a ringing pause) that is neither another prompt nor a machine. No words
        (ringing, hold music): dropped. Words: a person answered, and hears the opening, with its notice, first."""
        voiced_ms = self.tracker.speech_frames * FRAME_MS
        self.stt, self.stt_text, self.cut = None, None, None
        self.tracker.reset()
        self.state = State.LISTENING
        if not text or music_only(text):
            self._d("screen_quiet_turn")
            return
        if not self._new_party_speaks(text, voiced_ms):
            self._d("screen_stray_turn", words=len(text.split()), voiced_ms=voiced_ms)
            return
        self._far_mark(True)
        self._screen_wait_until = None
        self.screen_handled = self.keys_pressed > 0
        self.person_check = "first"              # the next turn, after the re-opening, must look like a person too
        self.person_confirmed, self._unconfirmed_turns = False, []
        self._d("screen_person", words=len(text.split()), why=self._reopen_why)
        self._log("screen_person", keys=self.keys_pressed, ringing=self._reopen_why == "ringing")
        self._opening_done = False               # a detach in it says it again (_reattached)
        self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")

    def _new_party_speaks(self, text, voiced_ms):
        """After a key (or a ringing pause): words that are a new party speaking. Not: a stray under
        AFTER_KEY_MIN_VOICED_MS with no positive person signal (ringing the ear garbled, a click), the menu the key
        answered said again, or (IVR goals) the IVR's own words."""
        toks = set(normalize(text).split())
        if self._key_words and toks and len(toks & self._key_words) / len(toks) >= REPEAT_OVERLAP:
            return False
        kind = self._turn_kind(text)
        if kind == "person":
            return not (self.ivr_mode and ivr_chatter(text))
        if voiced_ms < AFTER_KEY_MIN_VOICED_MS or kind == "machine" or language_menu(text):
            return False
        return not self.ivr_mode                 # an IVR's words with no person signal: still the IVR

    def _ringing(self, now):
        return self.ringing_until is not None and now < self.ringing_until

    def _drop_turn(self):
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.cut = None, None, None
        self.tracker.reset()
        if self.state is State.INTERRUPTED:
            self.state = State.LISTENING

    def _far_mark(self, person):
        """A turn heard before the notice was classed: a machine's audio may be kept (far.wav), a person's never."""
        self.far_marks[1 if person else 0] += 1

    def _language_menu(self, text, now):
        """A language menu: nothing said, no hold, no key; the next prompt is judged fresh. Listen first stays open, and
        its quiet rule waits LANGUAGE_WAIT_S so the IVR's next prompt comes first."""
        self._tlog("callee", text, "heard", now)
        self._far_mark(False)
        self._drop_turn()
        self._lang_until = now + LANGUAGE_WAIT_S
        self._d("language_menu", words=len(text.split()))
        self._log("language_menu")

    # ---- briefed calls: IVR goals (menu_goals, ivr_say) ----
    def _ivr_on(self):
        return self.brief is not None and bool(self.brief.menu_goals or self.brief.ivr_say)

    def _ivr_live(self):
        """The IVR rules apply: the brief sets goals, no opening was said to this far party, no person confirmed (or a
        new party after a key), and the call is not closing, leaving its message or waiting on a key."""
        return (self._ivr_on() and not self._party_opened and not self.closing and self.tone_wait is None
                and self._key is None and self.far_end_kind != "not_a_person"
                and (not self.person_confirmed or self._screen_wait_until is not None))

    def _ivr_phrase(self, data):
        """The next phrase to say to the IVR, or None, skipping any already said, at most IVR_SAY_MAX a call: ivr_say
        in order for a speech prompt; IVR_DATA_FALLBACK ("representative", "agent", "billing") for a data prompt."""
        phrases = IVR_DATA_FALLBACK if data else self.brief.ivr_say
        if self.ivr_said >= IVR_SAY_MAX:
            return None
        return next((p for p in phrases if p not in self._ivr_spoken), None)

    def _ivr_turn(self, text, now):
        """A turn while the IVR rules apply. True when taken: a data prompt (silence, then a phrase), a speech prompt
        (the next ivr_say phrase), or a menu while holding (one key, text.screen_choice with menu_goals). Anything
        else goes on through today's rules (a hold, a key, a person), which IVR mode makes stricter."""
        if not self._ivr_live():
            return False
        kind = ivr_kind(text, established=self.ivr_mode)
        if kind == "data":
            self._ivr_act(text, now, "ivr_data")
            if self._ivr_data_at is None:        # its repeats keep the first deadline: the IVR may prompt every 5 s
                self._ivr_data_at = now + IVR_DATA_WAIT_S
            return True
        if kind == "speech" and self.brief.ivr_say:
            self._ivr_act(text, now, "ivr_speech")
            self._ivr_say_next(now, False)
            return True
        if self.hold_since is not None and self.brief.menu_goals and self._screen_key(text, now):
            self.held_s += now - self.hold_since     # a menu inside the IVR's hold: the key; the hold ends
            self.hold_since = None
            return True
        return False

    def _ivr_machine(self, text, now):
        """IVR goals: a machine turn with no tone or voicemail phrase (a menu with no pick, a sub-menu, a prompt) is the
        IVR: the silent hold, never the voicemail message while phrases remain. True when taken."""
        if not self._ivr_live() or has_phrase(text, TONE_PHRASES + VOICEMAIL_PHRASES):
            return False
        if self._lf_open():
            self._lf_heard, self._lf_voiced = [], 0
        self._ivr_act(text, now, "ivr_machine")
        return True

    def _ivr_act(self, text, now, cls):
        """An IVR action: the turn is dropped (never a model turn), listen first ends, and the session holds silently
        (HOLD_MAX_S, the hold's person rule; a repeat of the prompt is no person)."""
        lf = self._lf_open()
        self._drop_turn()
        self.ivr_mode = True
        if lf:
            self._lf_done("ivr")
            self._lf_heard, self._lf_voiced = [], 0
        self._d(cls, words=len(text.split()), said=self.ivr_said)
        self._log(cls, said=self.ivr_said)
        if self.hold_since is None:
            queue = self.hold_queue
            self._hold(text, now)
            self.hold_queue = queue              # an IVR is not a hold queue heard (talk's report)
        else:
            self._tlog("callee", text, "heard", now)
            self._far_mark(False)
        self._hold_words.update(normalize(text).split())

    def _ivr_say_next(self, now, data):
        phrase = self._ivr_phrase(data)
        if phrase is None:                       # exhausted: the hold goes on, silent
            self._d("ivr_exhausted", said=self.ivr_said)
            return
        self._ivr_spoken.append(phrase)
        self.ivr_said += 1
        self._ivr_data_at = None
        self._say(phrase, kind="ivr", interruptible=False, then="listen")

    # ---- briefed calls: listen first ----
    def _lf_open(self):
        """listen_first: nothing said yet to this far side, waiting for its first words (or LISTEN_FIRST_S quiet)."""
        return self._screen_wait_until is not None and self._reopen_why == "listen_first"

    def _lf_done(self, cls):
        self._screen_wait_until, self._reopen_why, self._lf_quiet_since = None, None, None
        self.listen_first_class = cls

    def _data_prompt(self, text, now):
        """A prompt for a zip, an account or the keypad before we said anything: hang up quietly, no key, no message.
        The prompt's words are a machine's: logged like a machine greeting."""
        self._lf_done("data_prompt")
        self.person_check = "done"
        self._not_a_person("data_prompt", now, text)     # leave is False for this rule: hang up, nothing said

    def _kind_of(self, text, voiced_frames, keep=False):
        """_turn_kind for text heard while listening first, with the voiced length given (the tracker is idle). Unless
        `keep`, the near-repeat memory is left as it was: a piece of a greeting is not an earlier turn of its own."""
        saved_turns, saved_frames = list(self._unconfirmed_turns), self.tracker.speech_frames
        self.tracker.speech_frames = voiced_frames
        try:
            return self._turn_kind(text)
        finally:
            self.tracker.speech_frames = saved_frames
            if not keep:
                self._unconfirmed_turns = saved_turns

    def _listen_first_turn(self, text, now):
        """A piece of the far side's speech before we said anything (it ended in the normal end-of-turn quiet).
        A positive person signal in it, and it was not begun over our check line: the opening at once. Anything else
        is added to the greeting heard so far; the greeting is judged whole only after LISTEN_TURN_END_S of continuous
        quiet (_lf_decide), so nothing is said while a long greeting with pauses is still playing. The words are never
        logged here and never reach the model."""
        tr = self.tracker
        voiced = tr.speech_frames
        words = bool(text) and not music_only(text)
        kind = self._kind_of(text, voiced) if words else None
        if self._lf_checked and kind != "machine":
            kind = "person"                      # any turn after our check, no words or garbled too: a person was there
        self.stt, self.stt_text, self.cut = None, None, None
        self._d("listen_first_turn", turn_kind=kind or "none", words=len((text or "").split()), voiced_ms=voiced * FRAME_MS)
        tr.reset()
        self.state = State.LISTENING              # (the quiet counts from the last voiced frame, set in _rx)
        if kind == "machine" and self._lf_checked and self._ivr_machine(text, now):
            return
        if kind == "machine" and self._lf_checked:   # hold and data prompts were taken in _poll_stt; a machine: its path
            self._lf_done("voicemail")
            self.person_check = "done"
            self._not_a_person("phrase", now, text)
            return
        if kind == "person":
            self._lf_open_to_person(now)
            return
        if words:
            self._lf_heard.append(text)
            self._lf_voiced += voiced

    def _lf_open_to_person(self, now):
        self._far_mark(True)
        self._lf_done("human")
        self._lf_heard, self._lf_voiced = [], 0
        self.person_check, self.person_confirmed, self._unconfirmed_turns = "done", True, []
        self._log("listen_first", person=True, checked=self._lf_checked)
        self._opening_done = False
        self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")

    def _lf_decide(self, now):
        """The greeting heard so far, whole, after LISTEN_TURN_END_S of quiet. A hold, a data prompt, a machine: their
        paths. A person: the opening. Neither: with a label, LISTEN_CHECK_LINE once; without one, nothing (the
        LISTEN_FIRST_S quiet rule then gives the opening)."""
        text, voiced = " ".join(self._lf_heard), self._lf_voiced
        self._lf_heard, self._lf_voiced = [], 0
        if self._ivr_turn(text, now):            # IVR goals: a prompt the pieces only make whole
            return
        if hold_phrase(text):
            self._lf_done("hold")
            self._hold(text, now)
            return
        if not self._ivr_on() and has_phrase(text, DATA_PROMPTS):   # IVR goals: a real data prompt was taken above
            self._data_prompt(text, now)
            return
        kind = self._kind_of(text, voiced, keep=True)
        if kind == "machine" and self._ivr_machine(text, now):
            return
        if kind == "machine":
            self._lf_done("voicemail")
            self.person_check = "done"
            self._not_a_person("phrase", now, text)
            return
        if kind == "person":
            self._lf_open_to_person(now)
            return
        name = " ".join(self.screen_names[0].replace("-", " ").replace("_", " ").split()) if self.screen_names else ""
        if self._lf_checked or not name:
            # Never leave a far side that spoke in silence (row 7, 2026-12-01: they replied to the check, we waited,
            # they hung up 5 s later). Unsure after the check, or with no label to check: the opening.
            self._d("listen_first_unsure", checked=self._lf_checked)
            self._lf_open_to_person(now)
            return
        self._lf_checked = True
        self.listen_first_class = "check"
        self._log("listen_first", person=False, checked=True)
        self._say(LISTEN_CHECK_LINE.format(name=name), kind="fixed", interruptible=False, then="listen")

    # ---- briefed calls: a hold queue ----
    def held_seconds(self, now=None):
        """Seconds spent holding on this call, the current hold included."""
        if self.hold_since is None:
            return self.held_s
        return self.held_s + max(0.0, (self.clock.now() if now is None else now) - self.hold_since)

    def _may_hold(self):
        """A hold phrase starts a hold: on a briefed call, before a person was confirmed, or after a key or a ringing
        pause (a new party). A confirmed person's "please hold" or "the next available slot is Tuesday" is theirs: the
        model handles it, as before."""
        return (self.brief is not None and not self.closing and self.tone_wait is None
                and self.far_end_kind != "not_a_person" and (not self.person_confirmed or self._screen_wait_until is not None))

    def _hold(self, text, now):
        tr = self.tracker
        self.hold_since, self.hold_queue = now, True
        self._party_opened = False
        self._far_mark(False)
        self._hold_words.update(normalize(text).split())        # its announcement again, even in pieces, is no person
        for toks in self._unconfirmed_turns:
            self._hold_words.update(toks)
        self._screen_wait_until = None           # the hold has its own bound (HOLD_MAX_S)
        self.notice_at = self.fq_since = None    # the far side is not recorded until the opening is said again
        self._close_gate(now, "hold")            # nor kept at all before the re-opening's opener (a new party)
        self._check_since = self.grace_until = None
        self._tlog("callee", text, "heard", now - tr.silence * FRAME_S)
        self.stt, self.stt_text, self.cut = None, None, None
        self.empty_turns = 0
        tr.reset()
        self.state = State.LISTENING
        self._d("hold", words=len(text.split()), held_ms=round(self.held_s * 1000))
        self._log("hold", keys=self.keys_pressed, confirmed=self.person_confirmed)

    def _while_holding(self, text, now):
        """A turn while holding. A positive person signal (a greeting, a yes, a question to us, "this is Dana") ends the
        hold; anything else (music, the announcement again, no words) is dropped and the wait goes on."""
        # Any words that are not hold music, the hold announcement (or a near-repeat of it) or a machine: a person
        # picked up (Washington, 2026-12-01: a 3 s "hi" after the message twice got silence and hung up). Garbled counts.
        toks = set(normalize(text).split())
        if hold_phrase(text):
            self._hold_words.update(toks)
        repeat = bool(toks) and len(toks & self._hold_words) / len(toks) >= REPEAT_OVERLAP
        kind = self._turn_kind(text) if text and not music_only(text) and not hold_phrase(text) and not repeat else None
        person = kind is not None and kind != "machine"
        if person and self.ivr_mode:             # an IVR's own words ("Okay, billing. One moment.") are no person
            person = kind == "person" and not ivr_chatter(text) and not language_menu(text)
        self.stt, self.stt_text, self.cut = None, None, None
        self.tracker.reset()
        self.state = State.LISTENING
        if not person:
            self._d("hold_turn", words=len(text.split()))
            if text and not music_only(text):
                self._tlog("callee", text, "heard", now)     # a machine's words in the hold: kept for the greeting
            self._far_mark(False)
            return
        self._far_mark(True)
        self.held_s += now - self.hold_since
        self.hold_since = None
        if self.keys_pressed:
            self.screen_handled = True
        self._reopen_why = "hold"
        self.person_check = "first"              # the turn after the re-opening must look like a person too (_after_key)
        self.person_confirmed, self._unconfirmed_turns = False, []
        self._d("hold_person", words=len(text.split()), held_ms=round(self.held_s * 1000))
        self._log("hold_person", held_s=round(self.held_s))
        self._opening_done = False               # a detach in it says it again (_reattached)
        self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")

    def _hold_over(self, now):
        """Held HOLD_MAX_S: the voicemail message at once (hold music never goes quiet), then the callback line, then
        the end. Without a voicemail message: hang up, nothing said (the not-a-person rule's way)."""
        self.held_s += now - self.hold_since
        self.hold_since = None
        self.far_end_kind, self.not_a_person_rule = "not_a_person", "hold_max"
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.cut = None, None, None
        self.tracker.reset()
        # an IVR still offered phrases to say: it is no mailbox (never the voicemail message into an IVR while they remain)
        leave = bool(self.brief.voicemail_message) and not (self.ivr_mode and self._ivr_phrase(False) is not None)
        self._d("hold_max", held_ms=round(self.held_s * 1000), voicemail=leave)
        self._log("hold_max", held_s=round(self.held_s), voicemail=leave)
        if not leave:
            self._to_ending(now, 0, "not_a_person")
            return
        self._start_closing(now)                 # the call length limit must not cut the message
        self.end_reason = "not_a_person"
        self._say(self.brief.voicemail_message, kind="voicemail", interruptible=False, then="end")

    def _hook_ends(self, text, now):
        """Briefed calls: the command's heard_hook gets the callee's words first. A fixed line back ends the call:
        the words go to transcript_log (never to the model), a reply in preparation is dropped, the line is said by
        code, not interruptible, and the call ends with reason "hook" (no callback line). A failing hook ends the call too."""
        try:
            line = self.heard_hook(text)
        except Exception as e:
            log.debug("heard hook failed: %s", type(e).__name__)
            line = self.cfg.goodbye_line
        if not line:
            return False
        tr = self.tracker
        self._tlog("callee", text, "heard", now - tr.silence * FRAME_S)
        self._cancel_speech()
        if self.stt is not None:
            self.stt.cancel()
        self.stt, self.stt_text, self.pending_user, self.cut = None, None, "", None
        if self.turn and self.turn.outcome == "pending":
            self.turn.outcome = "failed:hook"
        self._reset_wait()
        self.grace_until = self.tone_wait = None
        tr.reset()
        self._start_closing(now)
        self.end_reason = "hook"
        self._d("hook_ends")
        self._log("hook_ends")
        self._say(line, kind="fixed", interruptible=False, then="end")
        return True

    def _is_recap(self, reply):
        """The model's reply recaps the call: recap words ("to recap", "summary"), or it names the callee's own facts."""
        if recap._RECAP_WORDS.search(reply or ""):
            return True
        facts = recap.items([e["text"] for e in self.transcript_log or () if e["who"] == "callee"])
        return bool(facts) and recap.has_recap(reply, facts)

    def _goodbye_line(self, reason):
        """The fixed goodbye line, without its own sign-off when the callback line follows and ends in one: one goodbye
        (live call m1203-solo-linux-9 heard "Goodbye." then "... Bye for now." at a silence ending)."""
        line, b = self.cfg.goodbye_line, self.brief
        if (b is None or not b.callback_line or reason not in CALLBACK_REASONS or self._no_callback
                or self._callback_begun or not ends_in_sign_off(b.callback_line)):
            return line
        parts = re.split(r"(?<=[.!?])\s+", line.strip())
        while parts and is_sign_off(parts[-1]):
            parts.pop()
        return " ".join(parts) or line

    def _end_with_callback(self, now, drain_ms, reason):
        """End the call, but on a briefed call with a callback_line say that first, once: after the model's goodbye
        (an honored end_call, or the grace running out), after the voicemail message, after the goodbye line of
        the silence and call length endings. A fixed line that cannot be interrupted, never a model reply."""
        b = self.brief
        if (b is not None and reason in ("model_end_call", "model_end_call_unanswered") and not self.recap_said
                and not self._no_callback and not self._callback_begun and self._recap(now, reason)):
            return                           # the code recap first; its end comes back here for the callback line
        if (b is None or not b.callback_line or self._callback_begun or reason not in CALLBACK_REASONS
                or self._no_callback):
            self._to_ending(now, drain_ms, reason)
            return
        self._callback_begun = True
        self._start_closing(now)
        self.end_reason = reason
        self._say(b.callback_line, kind="callback", interruptible=False, then="end")

    def _recap(self, now, reason):
        """The model ended the call and its last reply recaps nothing the callee said: code says recap.recap_line, built
        from the callee's own turns only (never the brief's facts, never the model), and not interruptible. False when
        there is nothing to recap or the reply already did."""
        facts = self._recap_facts()
        if not facts:
            self._d("recap_none")            # nothing the rules recognize (a callee who only said "yes"): no recap, never a guess
            return False
        if recap.has_recap(self._last_reply, facts):
            return False
        self.recap_said = True
        self._start_closing(now)
        self.end_reason = reason
        self._d("recap", items=len(facts))
        self._log("recap", items=len(facts))
        self._say(recap.recap_line(facts, self._owner_first()), kind="fixed", interruptible=False, then="end")
        return True

    def _recap_facts(self):
        turns = []
        for e in self.transcript_log or ():
            if e["kind"] == "opening":
                turns = []                   # only what the person said after the opening (not a hold or menu before it)
            elif e["who"] == "callee":
                turns.append(e["text"])
        return recap.items(turns)

    def _recap_due(self, reply):
        """The code recap would be said if the call ended after `reply` now (_end_with_callback, _recap). A held end_call
        or the quiet ends seconds later: read with what the callee has said so far."""
        if self.recap_said or self._no_callback or self._callback_begun:
            return False
        facts = self._recap_facts()
        return bool(facts) and not recap.has_recap(reply, facts)

    def _to_ending(self, now, drain_ms, reason):
        self._d("ending", reason=reason)
        self.end_reason = reason
        self.hangup_at = now + drain_ms / 1000
        self.state = State.ENDING
        self._log("ending", drain_ms=drain_ms)

    def _finish(self, reason, hangup):
        if self.hold_since is not None:          # ended while holding (a hang-up, the limit): the hold counts to here
            self.held_s += max(0.0, self.clock.now() - self.hold_since)
            self.hold_since = None
        self._cancel_speech()
        if self.stt is not None:
            self.stt.cancel()
        if hangup:
            try:
                self.line.hangup()
            except Exception as e:
                log.debug("hangup failed: %s", type(e).__name__)
        self.end_reason = reason
        self.state = State.ENDED
        self._warm_ear(False)
        self._log("ended")

    def _missed_bursts(self):
        """How many separate bursts (MISSED_BURST_GAP_S apart) the counted MISSED_PEAK frames make."""
        m = self._missed
        return sum(1 for i, x in enumerate(m) if i == 0 or x - m[i - 1] > MISSED_BURST_GAP_S)

    def _timers(self, now):
        if self.state in (State.ENDING, State.ENDED):
            return
        cfg = self.cfg
        if now - self.t0 > self.max_call_s and not self.closing:
            self._start_closing(now)
            self._cancel_speech()
            self.end_reason = "max_call"
            if self.hold_since is not None and not self.person_confirmed and self.brief.voicemail_message:
                self.closing = False             # _hold_over starts its own closing, for the message
                self._hold_over(now)             # held to the call limit: the voicemail message, as at HOLD_MAX_S
                return
            if self.tone_wait is not None or self._screen_wait_until is not None or self.hold_since is not None:
                self.tone_wait = self._screen_wait_until = None          # nobody to say goodbye to
                self._to_ending(now, 0, "max_call")
                return
            self._say(self._goodbye_line("max_call"), kind="fixed", interruptible=False, then="end")
            return
        if self._ringing(now):                   # ringback: silent; every wait that would speak starts again
            self.last_activity, self.prompts = now, 0
            if self._lf_quiet_since is not None:
                self._lf_quiet_since = now
            if self._check_since is not None:
                self._check_since = now
            if self.fq_since is not None:
                self.fq_since = now
            if self._screen_wait_until is not None:
                self._screen_wait_until = max(self._screen_wait_until, now + RING_ANSWER_S)
            if self._ivr_data_at is not None:
                self._ivr_data_at = max(self._ivr_data_at, now)
            return
        if self.hold_since is not None:          # holding: no still-there line, no goodbye, no first question, no check
            if (self._ivr_data_at is not None and now >= self._ivr_data_at and self.state is State.LISTENING
                    and self.sp is None and not self.tracker.active and self.stt is None):
                self._ivr_data_at = None         # a data prompt's silent wait is over: the next phrase, never data
                self._ivr_say_next(now, True)
                return
            if self.held_seconds(now) >= HOLD_MAX_S and self.state is State.LISTENING and self.sp is None:
                self._hold_over(now)             # music keeps the tracker active: it is not waited out
            return
        if self.tone_wait is not None or self._key is not None:
            return
        if self._lf_open():                      # listen_first: quiet, the far side's words decide
            # the quiet is continuous far-side quiet: voiced frames restart it (_rx), and so does our own line; a turn
            # still being read (its end-of-turn quiet, the ear) only defers the decision
            if self.sp is not None or self.state is not State.LISTENING:
                self._lf_quiet_since = now
            elif self.tracker.active or self.stt is not None:
                pass
            elif self._lf_heard:                 # a greeting was heard: judged whole once it has been quiet long enough
                if now - self._lf_quiet_since >= LISTEN_TURN_END_S:
                    self._lf_decide(now)
            elif self._lang_until is not None and now < self._lang_until:
                pass                             # a language menu: its next prompt comes first
            elif now - self._lf_quiet_since >= LISTEN_FIRST_S:
                if self._lf_checked:             # the check got no reply: the machine path, as person-first's check
                    self._lf_done("check")
                    self.person_check = "done"
                    self._not_a_person("check", now)
                else:                            # nobody spoke: a person waiting quietly hears the opening
                    self._lf_done("silence")
                    self._d("listen_first_silence")
                    self._opening_done = False
                    self._say(self.cfg.opening, kind="opening", interruptible=False, then="listen")
            return
        if self._screen_wait_until is not None:  # after a key: no still-there line, no first question into the ringing
            if now >= self._screen_wait_until and self.state is State.LISTENING and self.sp is None and not self.tracker.active:
                self._screen_wait_until = None
                self._d("screen_no_answer", keys=self.keys_pressed)
                self._to_ending(now, 0, "no_answer")
            return
        if self.person_check == "after_check":   # the check got no reply: the machine path
            if (self._check_since is not None and self.state is State.LISTENING and self.sp is None
                    and not self.tracker.active and now - self._check_since >= CHECK_WAIT_S):
                self._check_since = None
                self.person_check = "done"
                self._not_a_person("check", now)
            return
        if (self.fq_since is not None and self.fq_state in ("await", "after_next") and self.state is State.LISTENING
                and self.person_confirmed and self.sp is None and not self.tracker.active and not self.closing and not self._quiet_until_speech
                and now - self.fq_since >= FIRST_QUESTION_WAIT_S):
            self._d("first_question_unprompted")
            self._first_question("", now, False)
            return
        if self.grace_until is not None and self.state is State.LISTENING and self.sp is None and not self.closing:
            if self.tracker.active and self.tracker.speech_frames * FRAME_MS >= cfg.min_speech_ms:
                self.grace_until = None      # the caller answered: the call carries on, whatever the words turn out to be
                if self._final_grace:        # ... after a held end_call that asks nothing: only a question (_end_owed_turn)
                    self._end_owed = True
                    self._d("final_window_turn")
                else:
                    self._d("end_grace_cancelled")
                self._final_grace = False
            elif self.tracker.active or now < self.grace_until:
                return                       # (a click in progress is settled first)
            else:
                self.grace_until, self._final_grace = None, False
                self._d("end_grace_over")
                self._end_with_callback(now, 0, "model_end_call_unanswered")
                return
        if self._quiet_end_at is not None:
            if self.sp is not None or self.closing or self.state is not State.LISTENING:
                self._quiet_end_at = None    # something else is under way: no quiet end
            elif self.tracker.active:
                pass                         # a turn in progress: a callee turn handed over clears it (_commit), a
                                             # click or a dropped turn does not
            elif now >= self._quiet_end_at:
                self._quiet_end_at = None
                if not self._quiet_nudged:       # the first quiet: the model goes on (next question, or recap and end)
                    self._quiet_nudged = True
                    self._d("quiet_nudge")
                    self._commit(QUIET_NOTE, now, note=True)
                    return
                self._d("quiet_end")
                self._end_with_callback(now, 0, "model_end_call_unanswered")
                return
        last = max(self._missed[-1] if self._missed_bursts() >= MISSED_MIN_BURSTS else 0.0, self._missed_short or 0.0)
        if (last and not self._missed_asked and self._quiet_end_at is None   # after a statement the quiet end leads
                and now - last >= MISSED_WAIT_S and self.state is State.LISTENING and self.sp is None
                and not self.tracker.active and not self.closing and self.person_confirmed and self.tone_wait is None
                and self.hold_since is None and self._lf_quiet_since is None):
            self._missed_asked = True            # MISSED_MIN_BURSTS: once until the next turn
            self._d("missed_voice", frames=len(self._missed), short_turn=self._missed_short is not None)
            self._log("missed_voice", frames=len(self._missed))
            self._missed, self._missed_short = [], None
            self.last_activity, self.prompts = now, 0
            self._say(cfg.retry_line, kind="fixed", interruptible=True, then="listen")
            return
        if (self.state is State.LISTENING and self.sp is None and not self.tracker.active and not self.closing
                and not self._quiet_until_speech):
            idle = now - self.last_activity
            if self.prompts and idle >= cfg.silence_hangup_s - cfg.silence_prompt_s:
                self._start_closing(now)
                self.end_reason = "silence"
                self._say(self._goodbye_line("silence"), kind="fixed", interruptible=False, then="end")
            elif not self.prompts and idle >= cfg.silence_prompt_s:
                self.prompts = 1
                self._say(cfg.still_there_line, kind="fixed", interruptible=True, then="listen")


class _DeadTts:
    """Stands in when a TTS stream could not even be opened: reports failure, produces nothing."""
    failed = True
    done = False
    sentence_bytes = []

    def push(self, text): pass
    def finish(self): pass
    def read(self, n): return b""
    def cancel(self): pass


def _pure_echo(text, words):
    """The handed run's words are only the reply's own words: ECHO_MIN_WORDS or more of them in a row and nothing else.
    "Free for next month works." after "...free for next month?" is an answer (one word of its own), never echo."""
    toks = normalize(text).split()
    start, n = shared_run(toks, words)
    return n >= ECHO_MIN_WORDS and n == len(toks)

