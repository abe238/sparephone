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

## Safety and limits

Every debug write is best effort: a full disk or an unwritable folder never breaks a call. All debug writes go
through one module, `sparephone/voice/debuglog.py`, which is the one listed exception in the voice package's
"writes nothing to disk" test. With debug off, the existing tests that prove no heard word, message or transcript
reaches a log, stderr or a file still pass unchanged.
