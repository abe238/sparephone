# Paging the owner (`sparephone page`)

When something breaks (a build fails, a server is down), a script runs one command. The service phones the
owner and only the owner. A voice says what happened and what the choices are. The owner answers out loud, and
the command prints the choice so the script can act on it.

```
sparephone page --severity high --choice "roll back" --choice "leave it" "Build 412 failed on main"
```

(`bin/sparephone page ...` is the same command.) On success it prints the chosen phrase on one line and exits 0.

**Status: built and tested on fakes only. It has been tried on real calls and failed (a streaming voice, an
over-strict matcher); the fixes below are tested on fakes only.** See "Honest limits".

## What the call sounds like

1. The opener, then a fixed sentence, both spoken by code: the service config's `opener` (default "Hi, this is an AI
   assistant on a recorded line."; set your own sentence with `opener = "..."` in `config.toml`, see
   [SERVICE.md](SERVICE.md#the-opener)) then "This is an automated call from your phone agent, which is your own
   system." The name is a setting (`agent_name`). Debug audio and heard words from before the opener has played are never written. A relink while
   it plays (or just after) means it may not have been heard: the next thing said starts with the opener again.
2. "Here is the message." and the message, then "Your choices are: roll back, or leave it. Please say your choice now."
3. The owner says a choice. The voice reads it back: "You said roll back. If that is right, say: yes, roll back."
4. The owner says "yes, roll back" (a yes word AND the same choice, in one answer). "Confirmed: roll back. Goodbye."
   The call ends and the command prints `roll back`. A bare "yes" does not confirm: "Please say: yes, roll back."

Anything else is a failed try: the voice says "I did not catch that" (nothing heard) or "Sorry, that was not
clear" (words that matched nothing) and then "Say roll back, or leave it." After three failed tries it says "I did
not get a clear answer. Goodbye." and the page counts as unanswered. The pager never stops speaking because the
owner talks; it speaks, then listens. If the owner starts talking over the prompt, that audio is dropped, so once
per call the pager says "Sorry, I was still talking." and asks again without counting a try.

## Debug mode

By default nothing heard or said is written anywhere. `sparephone debug on` (24 hours, then it turns itself off),
`SPAREPHONE_DEBUG=1` or `sparephone page --debug` records every transcript, the sentences spoken, the matcher's
decision for each try and the levels in one private log, and `--debug` also prints the heard words to stderr
(`page: DEBUG heard (try 1): "..."`). The plan line says when it is on. See `docs/DEBUG.md`.

## What is accepted as an answer

The speech recognizer on a phone line adds words, drops spaces and mishears. The first match only has to be good
enough to ask the right question; **the read-back and the spoken "yes" are what protect against a wrong action.**

- Case, punctuation and hyphens do not matter, and neither do spaces: "rollback" is "roll back", "leaveit" is
  "leave it". A tiny table of homophones for words a choice may contain ("role" for "roll", "to" or "too" for
  "two", "for" for "four", "won" for "one", "write" for "right") is accepted too.
- One filler word (it, that, this, all, them, the) may sit between the two words of a two-word choice: "roll it back"
  and "roll all back" select "roll back" (a recognizer writes a said "rollback" that way). "a while back", "ball
  back", "fall back", "robot", "roll" alone and "back" alone select nothing, and a negation still blocks.
- An answer that **contains exactly one choice** (whole words, anywhere in it, said once or repeated) selects it:
  "roll back please", "uh roll back", "a roll back" and "roll back roll back" all select "roll back".
- An answer with **two different choices** ("roll back or leave it"), or a choice and a **negation** (no, not, don't,
  never, cancel, wait, stop; a word that is part of a choice, such as "stop" in "stop the deploy", belongs to the
  choice) is a failed try. It is never a guess.
- The confirmation needs a yes word ("yes", "yeah", "yep", "yup", "correct", "confirm", "that's right") AND the same
  choice again in the same answer: "yes roll back", "roll back, yes please". A bare yes, or the choice without a
  yes, does not confirm: the pager says "Please say: yes, roll back." once more and that counts as a try. A "no",
  any negation, or a different choice in the answer or in any alternative the recognizer offered rejects it. Why: on
  the real recognizer a said "no" came back as "yeah", "yep" or "yup" in 6 of 24 offline runs (and a said "yes" as
  "no" or "nope" in 4 of 24), so one short word must never confirm anything.
- Advice: **choose choices that sound different from each other and from yes and no.** A choice may not be (or
  collide, spaces and homophones ignored, with) another choice, yes or no.
- Its own voice is never an answer. A transcript of three or more words that is a run of the prompt the pager just
  spoke (its echo coming back, for example "roll back or leave it" or "say yes to confirm") is ignored and the
  listening continues; without that rule an echo of the read-back could confirm an action nobody approved. An
answer that is exactly "yes" plus the choice is the answer, not echo.

## Alternatives (N-best) and the recognizer

The pager takes its recognizer only through the speech-to-text interface (`open()`). N-best is an optional
capability: an engine with `open_pager(nbest=)` returns alternatives with the final result: the Vosk adapter up to
`nbest` (default 5); the Whisper adapter (`pager_stt = "whisper"`, or `auto` with Whisper installed; the recommended recognizer on Linux and Mac) returns one
transcript, so for it the list has one entry. Any other engine gives one transcript and the pager works unchanged.
Before each window goes to the engine the pager sets `voice_s`, the seconds of detected voice, on the stream (the
Whisper adapter uses it, see docs/SPEECH-LINUX.md); with debug on, the heard record also carries the engine's own
numbers for the window as `stt_stats` (Whisper: `no_speech_prob`, `avg_logprob`, `compression_ratio`, `rejected`). A choice is selected if
exactly one choice appears across the alternatives, and no alternative holds a different choice, two choices or a
negation; the same rule applies to the confirmation. Diagnostics say how many alternatives there were and at which
rank the match was found. Offline on the small Vosk model the bare phrase was the top transcript in 30 of 126 runs,
absent from all five alternatives in 85, second in 10 and third in 1, so alternatives recover about one miss in
eight: they help, they are not the cure. A word like "rollback" can come back as one word; the matcher treats it
as "roll back".

## The closed phrase list is not used

`vosk_grammar` (Vosk's closed phrase list) is ignored by the pager. On the small English model, offline: "robot"
became "roll back" in 20 of 24 runs, "a while back" in 13, "maybe later" became "leave it", and "hold on a second"
became "roll back" once and "confirmed" once. A list forces speech onto its phrases, which is the wrong failure for
a page that must never act on a misheard word (see docs/SPEECH-LINUX.md). A listening window with more voice than
`max_answer_s` (default 2.5 s) is not an answer at all and is never sent to the recognizer, so a voicemail greeting
cannot become a choice.

Whisper is the exception to "no phrase list", because its prompt only biases and never restricts: the pager gives it
the page's own phrases (each choice, its synonyms, the joined form, yes and no; at the read-back also "yes, <choice>")
as its initial prompt (`whisper_hints = "auto"`, the default; `"off"` to disable; docs/SPEECH-LINUX.md has the
measurements). The recommended model is base.en: the small tiny.en model with a hint can turn noise into a choice,
and the engine line and `--check-speech` warn about that combination. Only an engine that says it takes hints gets
them; Vosk is opened as before. A result that is only the hint's phrases from a window with under 0.25 s of voice is
treated as empty.

## Answer sources: the keypad

The pager listens for keys as well as speech, behind one seam: `make_key_source()` returns a key source (`feed(frame)`
returns the keys that frame completed; `reset()` is optional) when the keypad module exists, else None. With a
source the prompts become "Say roll back, or press 1. Say leave it, or press 2." and, at the read-back, "Say: yes,
roll back, or press 1 to confirm. Press 2 to cancel." Keys map by the order of the choices. A key in a listening
window beats speech in the same window. Nothing counts from the window in which the pager is speaking or settling,
for keys as for speech. Without the module the pager is unchanged and the prompts omit the keypad part. Diagnostics:
`keys N` per try and the outcomes `key_choice` and `key_confirmed`.

## The answer window

A try fails after `answer_wait_s` (default 12 s) of quiet; the "listened" figure in the diagnostics is the time until
the owner's answer ENDED (900 ms of quiet after it), not the length of the window, so 2 s listened with an answer
that began 0.7 s in is a normal fast answer.

Tries: three failed tries end the call. A try in which nothing was heard counts once; further silent tries in a row
do not count. Two pager-side caps end a call that nobody is using, with the no-answer outcome and a reason in the
diagnostics: `silence_cap` when 20 s of listening time (`silence_cap_s`) pass with no voice since the last voice
(counted from the end of the first prompt, never while the pager itself speaks or the recognizer works; any voice,
key press or re-ask after speech starts the count over), and `long_speech` when 30 s of far-side voice (`long_speech_s`)
have been heard with no choice understood (a voicemail greeting that never stops). The pager hangs up its own call.
The service's call limit (`call_max_s`) stays the last backstop. If the received audio stopped for more than 0.4 s
during a listening window (a stalled reader or service), the question is repeated once per call without counting
that try. The threshold stays above 0.3 s because the service delivers frames in bursts of about 128 ms.

## Relinks

When the phone reopens its audio link mid-call, the service re-makes only the phone's two audio edges and emits the
event `audio.relinked` with the call id. The receive socket keeps delivering frames (zeros) throughout, so a relink
is **not** a gap in frames; up to about a second of the prompt or of the owner's answer can be lost. The pager reads
that event (`wait_for_event`, timeout 0, every 0.25 s between 20 ms steps, never a wait; a failed read backs off 2 s)
and ignores events for other call ids. If one arrives for its own call while it is speaking or listening, it
finishes the sentence in hand, then repeats the question once ("Sorry, I missed that. Say ...", or "Say yes to
confirm.") without counting the try. At most one repeat per relink and at most two per call, so a flapping link
cannot hold the call open. Diagnostics: `relinks N` per call and `relinked: yes` on the affected try. The status
reply has no relink field, so there is no second source if the event is missed.

## If the owner does not pick up

Call, then one text (the message plus "Reply is not read: I will call again."), a wait (120 s by default), a
second call, then stop. A call that is answered but ends without a confirmed choice (three failed tries, or the
owner hanging up) escalates the same way. Nothing is retried after that: the command exits 10.

## Safety rules, in plain words

1. **Only the owner.** The target is the service's own `owner` alias, written into the code. No option, setting
   or argument takes a number: `--to +1...` is a usage error (exit 2), and so is a second positional argument.
2. **No new power.** The pager is a client of the control socket and the two audio sockets, like the voice agent.
   It uses only `status`, `dial`, `wait_for_event`, `hangup` and `send_sms`. The service, its guard, policy and
   backends are not changed, and every service limit applies: the hourly call and text limits count the pager's
   calls and texts, and a refusal by the service (`rate_limited`, `blocked_by_policy`) ends the page with exit 11.
3. **A misheard word must not do anything.** No model is used. The matcher is tolerant (see "What is accepted
   as an answer"), so the safety is the next step: a match is read back and needs a spoken "yes". A different
   choice, the choice without a yes, a bare yes, "no", a negation, or silence at that point does not confirm. A
   "yes" with no prior choice does nothing. Two choices in one answer, or a choice with a negation, is a failed try. Every doubt
   ends in "no answer", never in a guess.
4. **Disclosure.** The first sentence is fixed text: an automated call from the owner's own system, with its name.
5. **The message is data.** It is cleaned (control characters become spaces), capped (300 characters by default),
   spoken and texted, never interpreted. A message that says "say yes to confirm" changes nothing: the
   dialogue is code, and the message reaches only the speech engine and the text. By default it is never written to a log,
   to the JSON result or to the state file. Logs hold lengths, counts, the chosen index and outcomes.
6. **Bounded escalation.** Defaults: 2 calls and 1 text per page, 3 pages per hour. The hourly count is kept in
   `pager.json` in the service's state directory (mode 0600, start times only). Quiet hours (default none): only
   `--severity high` pages go out. A page counts toward the hour once a call or text is about to be sent, so a
   service that is down does not use it up. A damaged `pager.json` refuses the page (exit 11, reason
   `state_unreadable`) instead of paging without a count; delete the file to start counting again.
7. **Exit codes for scripts** (below).
8. **Command line only.** A token-protected localhost trigger is a planned addition, not built.

## Choices and synonyms

`--choice "roll back"` adds a choice, 1 to 5 times. `--choice "roll back|revert|undo"` accepts "revert" and
"undo" as the same choice; only the first phrase is spoken and printed. A phrase is 1 to 40 letters, digits,
spaces, apostrophes or hyphens. Keep phrases short and unlike each other: the matcher is exact, so the owner
must say them as listed.

## Choosing phrases the recognizer hears well

Measured on one laptop with the Whisper engine (`base.en`, the page's phrases given as hints), 12 clips per phrase:

| phrase | normal telephone audio | harsh set |
|---|---|---|
| `roll back` | 11 to 12 of 12 | 11 to 12 of 12 |
| `leave it` | 10 of 12 | 7 of 12 |

The commonest miss for `leave it` was the transcript "wait a minute". That is ordinary speech, so it is NOT
accepted as a synonym: the pager would then take a real "wait a minute" for a choice. A miss only costs a re-ask
(nothing is acted on without the read-back and a spoken yes), but a phrase that is often missed makes every page
slower. These are small samples from one machine and one voice: read them as a direction, not as a guarantee.

What the numbers support:

- Two distinct, stressed words ("roll back", "deploy now", "hold off"). Both words carry weight, so there is more
  for the recognizer to hold on to.
- No phrase that is a common filler or ends in a weak word. "leave it" ends in "it", a word people say all the time
  without meaning anything, and it is the phrase that scored lower.
- No single short word ("go", "ok", "up"): a recognizer has very little to work with.
- Avoid pairs that sound alike, such as two choices that end in the same word ("roll back" and "go back").

`page --dry-run` prints a warning (never a refusal) for a one-word choice under 4 letters, and for two choices that
end in the same word. It does not judge anything else, and a page with no warning is not a promise of good hearing.

## Exit codes and output

| code | meaning | stdout |
|---|---|---|
| 0 | the owner confirmed a choice | the phrase, one line |
| 10 | no answer: no pickup, no valid answer after the ladder, or the call ended early | empty |
| 11 | refused: pages per hour, quiet hours, a damaged counter, or the service's own limit or policy | empty |
| 12 | the line is busy with another call | empty |
| 13 | service unavailable: not reachable, no speech engine, no call audio, or a hang-up the service did not confirm | empty |
| 14 | interrupted by SIGTERM, SIGINT or SIGHUP (the terminal closing); its own call was hung up first | empty |
| 1 | an unexpected failure (a one-line message with the error class only, never a traceback) | empty |
| 2 | usage or settings error (unknown option, no choices, empty message, bad setting); nothing was dialed | empty |

## Before anything is dialed: the plan, `--once`, `--dry-run`

The first stderr line of every run is the plan, from the settings:
`page: plan: up to 2 calls and 1 text; a second call after 120 s`. `--once` is one call, no text, no second call
(`page: plan: 1 call, no text, no second call`), for tests and cautious use. `--dry-run` prints the plan and the
speech engines (the `--check-speech` line, without its self check) and exits 0 without contacting the service: no call, no
text, no page counted, no message needed. `--check-speech` also runs the speech self check (a 1 second test tone through the
engine's call path, so it proves the engine ran without error and answered in time, not that it heard words; and a two word
sentence through text to speech) and exits 13 when either fails.

## Hanging up on every exit

Once a dial is sent, every way out ends with a hang-up of this pager's own call id: a normal end, an exception,
Ctrl-C, SIGTERM, SIGHUP. The signal handlers only raise into the main flow; the clean-up runs once, is bounded
(a status check and one hang-up, a few seconds at most, never a loop against a dead service) and prints one line:
`page: interrupted; hung up call 1: confirmed` (or `not confirmed`; `no call was up` during the wait between the
calls; `the service reports a call that is not call 1; left alone`). The pager never hangs up a call that is not
its own: if the service reports another call it does nothing and says so. If a signal lands between "dial sent" and
"dial acknowledged", the pager asks the service for the call by its id and hangs that up. Exit code 14. A wrapper
`timeout` that kills with SIGKILL cannot be handled by anyone; use SIGTERM.

## Diagnostics (no content)

Per call, on stderr and in `--json` under `diagnostics`, also when the run ends without a choice or is interrupted:
seconds from dial to the call being active, from active to audio attached, from audio attached to the first audio
frame written; per try the seconds spoken and listened, whether any voice was detected and for how long, when it
began after the window opened (a very early start is the pager's own echo), the received audio's peak and average
level, the loudest frame while the pager was speaking (its echo level), a count of words (never the words), and
the outcome; the speech engine's time to first audio per sentence, the audio seconds produced against written (a
stream that made audio nobody played shows up as a difference), whether writes to the line were refused or
blocked, and `level: ok` or `level: low` (received peak at least 1000, where speech on a healthy line is 1000 to
8000, against about 21,000 on a good call, and echo is under 430). No message, no choice, no transcript.

| outcome | meaning |
|---|---|
| `no_speech` | the window ended with no voice detected at all: nobody spoke, or the line is too quiet (see `level`) |
| `speech_but_no_words` | voice was detected but the recognizer returned no words |
| `words_no_match` | words came back but were not one choice (two choices, a negation, other words) |
| `matched_then_no_yes` | a choice was read back and the answer was not a yes |
| `confirmed` | the choice was read back and a yes plus the choice followed |
| `key_confirmed` | the choice was confirmed with the key 1 |
| `key_choice` | the choice was picked with a key and the try then ended without a confirmation |
| `stt_error` | the recognizer failed or was too slow |
| `tts_error` | the speech engine failed |
| `audio_gone` | the call or its audio ended during the try |

Progress lines on stderr hold fixed words and numbers only. `--json` prints one line instead of the phrase:
`outcome`, `exit_code`, `reason`, `choice_index` (position of the confirmed `--choice`, or null), `calls`,
`texts`, `tries`, `hangup_confirmed`, `durations_s` (`total` and one entry per call) and `diagnostics`. Never the
message.

A script reads the result like this:

```sh
if choice=$(sparephone page --choice "roll back" --choice "leave it" "Deploy 88 failed health check"); then
  [ "$choice" = "roll back" ] && ./rollback.sh
else
  case $? in 10) echo "owner did not answer";; 11) echo "page refused";; 12) echo "line busy";; 13) echo "pager unavailable";; esac
fi
```

## How the pager decides it has finished speaking

It writes to the transmit socket at real time plus a lead of 240 ms, measured on a play clock: each frame written
adds 20 ms to "when everything written has played". It writes only while less than the lead is queued, so an engine
that makes audio 4 to 5 times faster than real time (Phonon) is held to real time exactly like one that returns a
whole sentence (flite). The listening window opens 600 ms after the play clock says the last frame has played,
never after the last write call returned, and everything received before that is dropped. The first version
re-anchored the pacing whenever its buffer ran dry, which with a streaming engine happened on every step: it wrote
a 12 s prompt in about 3 s, the service played it out for 9 s more, and the listening window opened 8 s before the
owner had heard the question (found on a simulated Phonon-like engine; not yet confirmed on a real call).

## Lessons carried over from live calls

Check every change to the pager against these. Each has a test in
`tests/unit/test_pager.py`.

1. **Quiet far side** (the iPhone's in-call volume was 4 of 15, 40 dB low). The service sets 15 and logs it; the
   pager prints `level: ok` or `level: low` per call so a failure answers this by itself.
2. **Its own echo counts as speech.** Received audio is dropped until the prompt has played plus 600 ms; the voice
   detector is the voice package's (`make_vad`, loudness floor 300 or 500); a transcript that is a run of the
   prompt just spoken is ignored; the echo level while speaking is reported.
3. **Waiting for an event that already fired.** The pager asks for events from the status counter taken before the
   dial and also polls the call's state, and it polls status for the audio.
4. **Silence after an unheard turn.** An unusable answer is re-asked at once: "I did not catch that. Say ...".
5. **Staying on the line after Goodbye.** The call ends 600 ms after the goodbye has played.
6. **Cutting people off.** The pause that ends an answer is 900 ms (the voice agent's 600 ms cut "roll ... back").
   Audio while the pager speaks is dropped, so loud audio while it speaks (300 ms at 1000 or more) makes it ask
   again once. Audio during recognition is not kept (a few hundred milliseconds, after the owner stopped).
7. **A relink keeps frames flowing.** Detect it by the service's `audio.relinked` event, never by a gap in frames.

## Settings

`pager.toml` next to `config.toml` (`~/.config/sparephone/pager.toml`, or `SPAREPHONE_PAGER_CONFIG`). Every key is
optional, an unknown key is an error, and a value outside its range is an error. There is no key for a number.

| key | default | range |
|---|---|---|
| `agent_name` | `your phone agent` | 1 to 40 letters, digits, spaces, apostrophes, hyphens |
| `calls_per_page` | 2 | 1 to 3 |
| `texts_per_page` | 1 | 0 to 2 |
| `pages_per_hour` | 3 | 1 to 10 |
| `retry_wait_s` | 120 | 10 to 900 |
| `ring_wait_s` | 30 | 10 to 60 |
| `answer_wait_s` | 12 | 3 to 30 (quiet allowed before a try fails) |
| `max_tries` | 3 | 1 to 3 |
| `call_max_s` | 180 | 30 to 300 |
| `max_message_chars` | 300 | 20 to 300 |
| `quiet_hours` | none | `"22:00-07:00"`, local time |
| `nbest` | 5 | 1 to 10 alternatives asked of an engine that offers them (1 = top only) |
| `max_answer_s` | 2.5 | 1.5 to 8: more voice than this in one window is not an answer |
| `silence_cap_s` | 20 | 5 to 60: listening time with no voice since the last voice before the page ends (`silence_cap`) |
| `long_speech_s` | 30 | 5 to 120: far-side voice with no choice understood before the page ends (`long_speech`) |

The pager's ear is `pager_stt` in `voice.toml` (`auto` | `whisper` | `parakeet` | `vosk` | `ultra`, default `auto`),
separate from the voice agent's `stt`: `auto` is Whisper when its package and model are here, else whatever `stt`
resolves to (on an Apple silicon Mac with Parakeet Ultra set up that is Ultra, so a Mac without Whisper warns and exits 13 as it does for Parakeet); a named value is obeyed, and one that cannot run is an error that says so (exit 13, no call). When the
ear cannot take the page's phrases as hints (anything but Whisper), `--check-speech`, `--dry-run` and the real page print
one `warning:` line. `--check-speech` exits 13 only when `pager_stt` is `auto` and the ear is Parakeet or Parakeet Ultra
(measured unable to hear short command words); naming the engine in `pager_stt` accepts it. A Vosk pager, the documented
Linux fallback, only warns and exits 0. On a Mac
install the Whisper ear for the pager (docs/SETUP-MAC.md): Parakeet turned "rollback" into "Raw back" and "Well back" on
a real page call.

Speech to text, text to speech and the voice detector come from the voice agent's `voice.toml` and adapters
(Parakeet on Apple silicon, Whisper (faster-whisper) or Vosk on a Linux laptop; an HTTP speech service, Phonon or flite for speech). With no
`voice.toml` the defaults pick what is installed. The pager adds no new engine and needs no model or API key
(`brain = "none"` is accepted). On a Linux laptop with no GPU: `docs/SPEECH-LINUX.md`. It prints which engines
are active and why on standard error. If a speech engine cannot start, no call is placed (exit 13) and the
reasons and the exact install lines are printed. The pager never uses Vosk's closed phrase list, whatever `vosk_grammar` says
(see "The closed phrase list is not used"). To try another engine or model without a call, see
`tools/pager_compare.py` and docs/SPEECH-LINUX.md. `page --fetch-speech-model` downloads the Whisper model named by
`whisper_model` once (the only command that uses the network for speech); `page --check-speech` and `--dry-run`
name the engine, model, threads and load time.

Recipes: `docs/recipes/github-actions-page.md` (a failed job on a self-hosted runner next to the phone) and
`docs/recipes/cron-health-page.md` (a shell health check).

## Honest limits

- **The fixes are not proven on a real call.** The first real calls failed; everything above is tested on the
  voice package's fake speech engines, a fake control socket, a fake line with a play-out clock and a scripted
  owner. Only a real call shows the owner's actual words, the echo level, and what a relink does.
- **Recognition of short phrases over phone audio is unproven.** That is why a match must be read back and
  confirmed with a yes, and why anything unclear ends as "no answer". Expect some pages to need a second try.
- **No keypad answer.** The phone does not report the far side's key presses, so "press 1" cannot be offered.
- **Voicemail.** If the call rings out and the owner's voicemail picks up, it counts as an answer: the message
  is spoken to the voicemail, nothing valid is heard, and the call ends as a failed page after the tries. The
  default `ring_wait_s` of 30 s is meant to hang up before most voicemail greetings start; whether it does on
  this phone is unmeasured.
- **On a Mac, use the Whisper ear.** The pager runs on real calls on Linux and on a Mac. On a Mac where `auto`
  resolves to Parakeet or Ultra, the command exits 13 unless `pager_stt` names the ear.
- The reply to the text is not read.
- A choice that runs a script is only as safe as the script; the pager confirms what was said, not what is wise.
