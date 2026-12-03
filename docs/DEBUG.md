# Debug mode: see what was heard and said

By default **nothing heard or said is written anywhere**: not the owner's words, not the message, not the
agent's replies. Debug mode is the owner's explicit switch that records them, so you can see what the recognizer
heard and why the matcher decided as it did. It turns itself off.

```
sparephone debug on                 # 24 hours, then it turns itself off
sparephone debug on --for 2h        # 30m, 2h, 1d
sparephone debug on --audio         # also saves the call audio (read the warning first)
sparephone debug status             # on or off, until when, where the log is, its size
sparephone debug show -n 40         # the last lines of the log
sparephone debug off                # stops at once; the log stays
sparephone debug clear              # deletes the log, the old log and any audio
```

For one run only: `SPAREPHONE_DEBUG=1` in the environment, or `--debug` on `sparephone page` and on
`sparephone voice`. With `--debug` on the page command the heard words are also printed to that run's stderr as
`page: DEBUG heard (try 1): "..."`. Otherwise they go to the debug file only.

The switch is the file `debug.toml` next to `config.toml` (mode 0600). The pager and the voice agent read it at the
start of every page and every call, so nothing needs a restart.

## It is obvious when it is on

The pager's plan line and the voice agent's start line say `DEBUG LOGGING IS ON until <time>: transcripts are
written to <path>` (and `AND AUDIO IS RECORDED` when audio is on). `sparephone status` and the status page show `Debug logging` (on or off, until when, whether audio is
recorded, the log's size; never its path or a word of it).

## What it records

One file, `debug/voice-debug.log` in the state folder (folder 0700, file 0600), one JSON line per record with a
timestamp and the call id. At 20 MB it is renamed to `voice-debug.log.1` (one old file is kept).

- **Heard:** every transcript from every listening window, empty ones too, with the voice and level numbers of the
  window (voice seconds, when it began, received peak and average, loud audio while the pager spoke).
- **Said:** every sentence handed to text to speech (for the pager that includes the message and the prompts),
  with the time to first audio and the audio length.
- **Decisions:** for each try, the rule that accepted or rejected the answer, the normalized text that was compared
  and the choice it matched.
- **Voice agent:** each caller turn, what was sent to the brain, each reply sentence, interruptions, the reason a
  call ended.
- **Setup:** the settings in effect (anything named like a token, key, secret or password, or that looks like one,
  is replaced by `***`), service replies and events seen (call ids, states, audio ready, relinks).

Phone numbers are masked the way the rest of the project masks them: any run of six or more digits becomes
`[number]`. (A later, separate key could record them; it is not built.)

## Audio

`debug on --audio` also saves the received and sent audio of each call as WAV files beside the log (mode 0600).
**Recordings of a call include the other person's voice. In some places recording a call needs everyone's consent.
Use this for testing with your own voice.** `debug clear` deletes them.

## Turn audio (diagnosis switch)

When a call goes wrong and the transcript is empty or wrong, the question is whether the speech engine was handed the
right audio. With debug on AND `SPAREPHONE_DEBUG_TURN_AUDIO=<an existing folder>` in the environment of
`sparephone voice`, each turn's audio is written, exactly as it is handed to speech to text, to `turn-01.wav`,
`turn-02.wav` and so on in that folder (mode 0600, 16 kHz mono 16 bit). An existing file is never overwritten; the
next free number is used. Off unless the variable names a folder that exists. The debug log also gets a `turn_audio`
record (turn length and voiced length in milliseconds, numbers only), an `empty_heard` record (voiced frame count) when
a turn with speech comes back with no words, an `end_call_suppressed` record (with a `reason`) when the model asked to end the call and the session did not
honor it, `end_grace`, `end_grace_cancelled` and `end_grace_over` for the wait that follows, a `go_ahead` record when the short line after speech over the opening is said, an `own_echo` record (word count, `played_ms`, the count so far; numbers only) when a barge-in turned out to be the agent's own reply coming back and was dropped (the sentences said again follow as `said` records with `source` `again`), `brain_first_ms` for each reply (brain request to first sentence), and `stt_ms` on each `heard` record (how long the
transcription took, in milliseconds).

On a briefed call (the internal project notes (not published), "Briefed calls") there are two more. A `not_a_person` record when code
decided the far end is voicemail, a menu or a hold line: `rule` (`phrase` or `long_turn`), `words` (how many words the
transcript that matched had; 0 for `long_turn`), `voiced_ms` (the far end's voiced audio counted so far) and
`voicemail` (whether a message will be left). It holds no text; the transcript itself is in the `heard` record just
before it. The voicemail message is a `said` record with `source` `voicemail`. The callback line is a `said` record
with `source` `callback` and `chars` (its length): that it was said, never its words, because it holds the owner's
number. The ordinary log gets `voice not_a_person` with numbers only.

Also on a briefed call (`sparephone/voice/guards.py`): the AI disclosure said by code when the callee asks whether this
is a robot, an AI or a person is a `said` record with `source` `disclosure`. A model sentence that was not spoken (it
claimed to be a person or the owner, agreed to a fee, a price or a booking, or read out four or more digits or
number words not in the brief) is a `sentence_dropped` record
with `why` (`claim`, `commit` or `number`) and `count` (dropped so far in the call), never its words; the ordinary log gets
`voice sentence_dropped` with the count, and `stats` has `sentences_dropped` and `ai_disclosures`. An
`end_call_suppressed` record has `reason` `no_reply_spoken` (the first-reply rule), `asks_question` (the reply that
carries the end_call asks a question) or `early` (a briefed call: a short callee turn with no leave signal and little of
the brief covered; dropped once a call, so the call goes on). An `end_grace` record with `reattached` true is the grace re-armed after a
detach. A `ceiling` record (`closing`, `mid_line`) is the hard ceiling ending the call; `mid_line` true is also
`cut_by_ceiling` in `stats`.

**These files are recordings of the caller's voice. In some places recording a call needs everyone's consent. Use
this with your own voice only, and delete the folder's files when you are done.** `debug clear` does not remove them,
because they live outside the debug folder.

## Replaying a recording without a phone (tools/voice-replay)

`tools/voice-replay` runs the real voice agent session over a recording, on a simulated clock, with no phone, no
service and no person, and prints a JSON report of what each turn was heard as and what was answered
(`tools/voice-replay --help` has the two modes and their limits). A folder of turn audio files (above) is its
turns mode input:

    tools/voice-replay <folder of turn-NN.wav> --mode turns --config voice.toml --brain echo --tts fake --expect expect.json

Speech to text is always the engine the voice config names; `--brain echo` and `--tts fake` leave the model and the
voice out. `--expect` names a JSON file of what must hold, and the exit code is 1 when something does not:

    {"turns": [{"transcript": "", "brain_asked": false},
               {"contains": ["tell", "thursday"], "brain_asked": true}],
     "brain_asked": 1, "max_failures": 0, "min_turns_answered": 1, "end_reason": "replay_input_ended"}

A `turns` entry is for one turn that was not cancelled, in order: a plain string is the whole transcript (case and
punctuation ignored); an object can give `transcript` (the same, and `""` means speech to text really returned
nothing, not an error), `contains` (words that must all be heard, in that order; use this with a real ear, whose
wording varies a little) and `brain_asked`. At the top, `brain_asked` is exactly how many turns went to the brain and
`max_failures` counts failed turns plus speech to text errors.

### Private call recordings as tests

A real call you recorded with your own voice can be kept as a regression test without the audio ever entering the
repository:

1. Copy the turn files into a folder of their own outside every checkout, one folder per call, for example
   `~/.local/share/sparephone-private/fixtures/<call name>/` (folder mode 0700, files 0600).
2. Write what the call must still do as `tests/unit/fixtures/voice_replay/<call name>.expect.json` (the format
   above, plus `"files": ["turn-02.wav", ...]` when not every file is a turn of its own, and a `"note"`). Only the
   test reads `files`; `tools/voice-replay --mode turns` always feeds every turn file in the folder. This file is in
   the repository, so it must hold no words of the call beyond the few it pins, and never a number or a name.
3. Run the test with the Python that has faster-whisper, from the checkout:

       SPAREPHONE_PRIVATE_FIXTURES=~/.local/share/sparephone-private/fixtures PYTHONPATH=$PWD .venv/bin/python -B -m unittest tests.unit.test_voice_replay_private -v

`tests/unit/test_voice_replay_private.py` replays each call folder that has an expectations file of the same name
through the real session with the real Whisper ear (base.en, from disk; nothing is downloaded), the echo brain and
the fake voice. It is skipped wherever `SPAREPHONE_PRIVATE_FIXTURES` is not set, the package or the model is
missing, or no folder matches, so it never runs in CI. It only reads the audio. What it cannot show: turns mode
delivers each turn after the agent has finished speaking, so a caller talking over the agent is replayed as audio
only, not as an interruption.

## Safety and limits

Every debug write is best effort: a full disk or an unwritable folder never breaks a call. All debug writes go
through one module, `sparephone/voice/debuglog.py`, which is the one listed exception in the voice package's
"writes nothing to disk" test. With debug off, the existing tests that prove no heard word, message or transcript
reaches a log, stderr or a file still pass unchanged.
