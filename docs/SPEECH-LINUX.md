# Speech on a plain Linux laptop (no GPU, no Apple silicon)

Two halves: hearing (speech to text, the recognizer) and speaking (text to speech). Hearing comes first below,
because it decides whether a page works: the recommended recognizer is Whisper (the `base.en` model, about 148 MB)
through faster-whisper, with hints built from the page's own choices (on by default).

## Recommended: Whisper (faster-whisper)

`sparephone setup` (Linux) shows the three commands below and the size, and saves `stt = "auto"` in `voice.toml` when
the file has no `stt` setting. It installs and downloads nothing, and never changes an `stt` that is already there.
The pager's own ear is `pager_stt` (default `auto`: Whisper when it is here), see "`pager_stt`" below.

Why: on a phone line the pager has to recognize a short answer (a word or two, 0.4 to 0.6 seconds of voice). The small
Vosk model got that wrong on real pages: a said "rollback" was heard as "ball back", "while back" and "while back"
(`--debug` shows this), and on telephone-band test audio (300 to 3400 Hz, 8 kHz, mu-law, six voices, speeds 1.0 to
1.4, clean and 20 dB noise) it matched 42 of 72 roll-back answers. faster-whisper's tiny.en model matched 54 of 60
with "leave it" 34 of 36, "yes" 58 of 60, "no" 30 of 30, no false accepts on 271 distractor clips and no dangerous
confusions (small.en: 12 of 12 on a partial run, several times slower). Whisper runs on the CPU (two cores are
enough), is MIT licensed, and the pager's read-back and spoken yes still stand behind it.

```sh
# 1. a virtual environment inside the checkout, with faster-whisper in it (pure Python plus binary wheels for
#    ctranslate2, onnxruntime, tokenizers and av; Linux x86-64 wheels exist for Python 3.14)
cd /path/to/sparephone
python3 -m venv .venv
.venv/bin/python -m pip install faster-whisper

# 2. fetch the model ONCE, with the network on (the only step that uses it; a call never downloads anything)
bin/sparephone page --fetch-speech-model
#    fetches the model named by whisper_model (default base.en, about 148 MB) and prints its size and where it is:  <state dir>/models/whisper/base.en  (default ~/.local/state/sparephone; an install that still has the old state folder keeps using it)

# 3. voice.toml (see "The steps" below to create it); these lines are the defaults, so they are optional
#      stt = "auto"            # whisper when its package and model are here, else vosk; or "whisper" to insist
#      whisper_model = "base.en"   # a name, or the folder of a downloaded model
#      whisper_threads = 2
#      whisper_compute = "int8"
#      whisper_beam = 5
#      whisper_hints = "auto"  # auto: the page's own phrases become Whisper's initial prompt; "off": no prompt
#      whisper_prompt = ""     # leave empty; when set it replaces the page's phrases (an explicit override)

# 4. check, with no call and no service:  it must say stt=whisper and the model, threads and load time, then
#    `page: ok:` for the speech self check (a 1 s test tone through the engine's call path, ran without error and
#    returned in time; a tone, so the words it hears are not checked; and a two word sentence spoken by text to
#    speech). Exit 13 if either fails.
bin/sparephone page --check-speech

# 5. one real page, with debug on so the heard words and numbers are written down (docs/DEBUG.md)
bin/sparephone page --once --debug --choice "roll back" --choice "leave it" "Build 412 failed"
```

The launcher prefers `<checkout>/.venv/bin/python` when it exists, so `bin/sparephone page ...` runs inside the virtual environment from step 1.

How it behaves:
- The model loads once, when the page starts and before it dials, so a missing package or model fails before any
  call ("not available: ..." with the exact line that fixes it, exit 13). One dummy transcription warms it up.
  A named engine is never swapped: `stt = "whisper"` that cannot load is an error, never a quiet Vosk.
- Audio goes from memory to the model; nothing is written. The language is fixed to English, no previous text, no
  built-in voice filter (the pager already cuts the window), temperature 0, beam 5.
- Whisper pads every input to 30 seconds, so the cost per answer is about constant. Measured on a busy development
  Mac (load average near 30, a benchmark running, so these are upper bounds, NOT this laptop's numbers) with 2
  threads, median of 10: tiny.en 0.71 s for a 0.6 s window and 0.89 s for a 2.5 s window; base.en 2.04 s and
  1.80 s. The laptop's Core i7-7567U will differ; the first page prints the load time.
- Silence and noise guard. Whisper's known failure is inventing text ("thank you", "bye"). The adapter drops a
  segment when its no-speech probability is above 0.6 and its average log probability is below -1.0 (faster-whisper's
  own `no_speech_threshold` and `log_prob_threshold` defaults, applied here so the numbers reach the debug log), when
  the average log probability alone is below `whisper_min_logprob` (-1.0), or when the compression ratio is above 2.4
  (faster-whisper's own `compression_ratio_threshold`: a repeating loop). A few invented phrases ("thank you",
  "thanks for watching", "you", "bye", ...) also count as empty, but only when the window's detected voice was
  shorter than 0.25 s, so a real "thank you" inside a real answer survives. Real answers on synthesized phone-band
  audio scored -0.12 to -0.86; one second of silence and of low noise scored no-speech 0.76 to 0.95 and were empty.
- `--debug` records the heard text and, as numbers, `no_speech_prob`, `avg_logprob`, `compression_ratio` and the
  reason when a window was rejected (`stt_stats` on the heard record).

| Model | Download | License |
|---|---|---|
| `tiny.en` | about 75 MB | MIT |
| `base.en` (default, recommended) | about 148 MB | MIT |
| `small.en` | about 460 MB | MIT |
| `faster-whisper` package | pure Python; wheels for ctranslate2, onnxruntime, tokenizers, av | MIT |

Which model: base.en. A model that is told nothing is the weak spot, so the pager tells it (next section).

### Hints: the page's own phrases as Whisper's initial prompt

The pager passes the page's phrases to Whisper when it opens each listening window: every choice's phrase and its
synonyms, the joined spelling where a two-word choice reads as one word ("rollback" for "roll back"; not "leaveit"),
then "yes" and "no". For the page `--choice "roll back" --choice "leave it"` the prompt is
`roll back, rollback, leave it, yes, no`; at the read-back after "roll back" it is
`roll back, rollback, leave it, yes, no, yes, roll back`. The phrases come from the matcher's own spellings, so the
hint and the matcher cannot drift apart. `whisper_hints = "off"` sends no prompt; a non-empty `whisper_prompt`
replaces the page's phrases (an explicit override). Vosk never gets hints and never gets a closed list from this.

Measured on the owner's Linux laptop (2017 Core i7, two cores), telephone-band clips, faster-whisper int8, 2 threads:
- Without a prompt both models miss the bare word "rollback" about a third of the time even on mild audio ("Roll it
  back.", "Rollo back.", "We're all back.").
- With the prompt, base.en hears "roll back" 11 to 12 of 12 even on a harsh grid, gives nothing from silence, noise
  or ordinary sentences, and never heard "no" as "yes". Its only false choices (5 of 54) are near-homophones
  (robot, ball back, fall back), which the read-back absorbs.
- tiny.en WITH the prompt is unsafe: 13 of 54 false choices, and it returned "rollback, rollback," from pure noise.
  So with hints on and a model whose name starts with "tiny", the engine line and `--check-speech` print
  "warning: hints with a tiny model can turn noise into a choice; base.en is recommended".
- Seconds per answer on that laptop: base.en about 0.6 s, tiny.en about 0.3 s.
- Noise guard in the adapter: a result made only of the hint's phrases ("rollback, rollback,") from a window with
  under 0.25 s of detected voice is empty, and a segment whose numbers fail the no-speech and log-probability
  rules is dropped as before. The same words from a window with real voice reach the matcher, which sees one choice.
- The matcher also takes one filler word (it, that, this, all, them, the) between the two words of a two-word
  choice, because "roll it back" and "roll all back" were measured misses.
- A real call worked this way: base.en with the prompt heard "rollback", then "yes, rollback confirmed".

## `pager_stt`: the pager's ear is chosen separately

`stt` picks the ear of the voice agent (free conversation). The pager has its own setting, `pager_stt` (`auto`, `whisper`,
`parakeet`, `vosk` or `ultra`; default `auto`), because it must hear short command words and only Whisper takes the
page's phrases as hints. `auto` means Whisper when its package and model are here, else whatever `stt` resolves to (on Linux `stt = "auto"`
never picks Ultra; on an Apple silicon Mac it picks Ultra first once that is set up). A
named value is obeyed, and one that cannot run is an error that says why. On a Linux laptop set up as above (`stt` is
`whisper` or `auto` resolving to Whisper) nothing changes. When the pager ends up on an ear that cannot take hints
(Vosk, Parakeet, Ultra), `page --check-speech`, `--dry-run` and the real page print a warning. A Vosk pager only
warns; with Parakeet or Ultra, `--check-speech` also exits 13 while `pager_stt` is `auto`, and writing the engine into
`pager_stt` accepts it.

## Vosk: works, but weak on short answers over a phone line

Vosk (the sections below) still works and stays the fallback when `auto` finds no Whisper model. Its small model
matched 42 of 72 roll-back answers on telephone-band audio and turned a said "rollback" into "while back" on a real
page, because a 0.5 second answer gives a small recognizer little to work with. Use it only when Whisper cannot be
installed.

## The good voice: Phonon

Phonon 31m is a small neural voice that runs on an ordinary CPU, streams its audio (the first sound arrives in tens of
milliseconds on a Mac), and sounds far less robotic than flite. The voice agent and the pager use it automatically
when a Phonon speech server answers on this machine, and use flite when none does. Nothing else changes: the same
`voice.toml`, the same commands.

**Public summary.** The voice agent speaks through any local speech server that follows the request format below
(`POST <base>/v1/audio/speech/stream` with `{"input": ..., "voice": ...}`, raw 16 bit mono audio back, the rate in an
`X-Sample-Rate` header). flite works with no setup at all, and is the fallback.

The steps below are written for the owner's own machine and the owner's own speech server project (the folder is
written `$SPEECH_REPO` here). Do them once.

### Run your speech server ON the laptop (preferred: the words never leave it)

What it needs (from the server's own requirements): Python 3.12 or newer, the
packages `ptts==0.6.0`, `numpy`, `fastapi`, `uvicorn` (all binary wheels; `ptts` publishes an x86-64 Linux wheel),
no GPU, no system packages (`ffmpeg` is only for mp3 or opus output, which the voice agent does not use). The model is
downloaded from Hugging Face on the first start: about 62 MB for the model plus about 3 MB for twelve voices,
Apache 2.0 licensed. The server applies your pronunciation lexicon before it speaks.

```sh
# 1. a folder and a virtual environment for the server (nothing here touches the sparephone checkout)
mkdir -p ~/phonon-speech/data ~/phonon-speech/hf && cd ~/phonon-speech
python3 -m venv venv
venv/bin/pip install --only-binary=:all: "ptts==0.6.0" "numpy>=2.0" "fastapi>=0.115" "uvicorn>=0.30"

# 2. the server code: copy the committed files from your speech project (run this on the machine that has it).
#    These are the files its own server deploy script ships, minus the monitoring helper.
cd $SPEECH_REPO
git archive --format=tar HEAD serve/__init__.py serve/phonon_speech.py serve/requirements.txt \
    pronounce/__init__.py pronounce/lexicon.py pronounce/cli.py pronounce/mine_terms.py pronounce/normalize.py \
    pronounce/data/lexicon.tsv | ssh YOUR-LAPTOP 'mkdir -p ~/phonon-speech/app && tar -xf - -C ~/phonon-speech/app'
#    (or copy the same files by any other way you like; git archive keeps it to committed code)

# 3. a COPY of the lexicon, so a later edit in the speech project does not change your phone voice by surprise
cp ~/phonon-speech/app/pronounce/data/lexicon.tsv ~/phonon-speech/data/lexicon.tsv

# 4. first start by hand, to download the model and see it answer (stays on 127.0.0.1)
cd ~/phonon-speech/app
HF_HOME=~/phonon-speech/hf PHONON_SPEECH_LEXICON=~/phonon-speech/data/lexicon.tsv \
    ~/phonon-speech/venv/bin/python -m serve.phonon_speech
#    wait for "model and voices ready in ...s" (the first run is slow: it downloads about 65 MB)

# 5. in another terminal: is it up, and does it make sound?  (the first line should say "engine":"phonon")
curl -s http://127.0.0.1:8084/health
curl -s -X POST http://127.0.0.1:8084/v1/audio/speech/stream -H 'content-type: application/json' \
    -d '{"input":"This is a test of the phone voice."}' | head -c 100000 | aplay -q -t raw -f S16_LE -r 24000 -c 1
#    (aplay is part of alsa-utils; any player that takes raw 24 kHz 16 bit mono works)
```

Make it start by itself with a user service (no root). Save as `~/.config/systemd/user/phonon-speech.service`:

```ini
[Unit]
Description=Phonon speech server (this laptop only)

[Service]
WorkingDirectory=%h/phonon-speech/app
Environment=PHONON_SPEECH_HOST=127.0.0.1
Environment=PHONON_SPEECH_PORT=8084
Environment=PHONON_SPEECH_LEXICON=%h/phonon-speech/data/lexicon.tsv
Environment=HF_HOME=%h/phonon-speech/hf
Environment=PYTHONUNBUFFERED=1
ExecStart=%h/phonon-speech/venv/bin/python -m serve.phonon_speech
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload && systemctl --user enable --now phonon-speech.service
systemctl --user status phonon-speech.service       # "active (running)"; the first start takes a while
```

Then tell the voice agent nothing: `tts = "auto"` (the default) probes `http://127.0.0.1:8084/health` once when the
agent or the pager starts and uses Phonon when it answers. Check which engine was picked and why, with no call:

```sh
bin/sparephone page --check-speech
# tts=phonon (auto; phonon speech server at 127.0.0.1:8084 answered in 3 ms)
```

If your `voice.toml` already says `tts = "flite"` from the steps further down, change it to `tts = "auto"` (or
`"phonon"` to insist on it). A named engine is never swapped: `tts = "phonon"` with the server down is an error
at the first sentence, not a quiet switch to flite.

Settings (all optional, all in `voice.toml`):

| Setting | Default | Meaning |
|---|---|---|
| `tts_phonon_url` | `http://127.0.0.1:8084` | where the Phonon server is (the base address, no path) |
| `tts_voice` | empty | a Phonon voice name; empty means the server's default voice (Delia on yours). One setting serves whichever engine speaks, so leave it empty with `auto` unless you want a Phonon voice name to be sent |
| `tts_remote_ok` | `false` | see below |

The server is run with no token on loopback. If you set `PHONON_SPEECH_TOKEN` for the server, the voice agent sends it
as a bearer token when `PHONON_SPEECH_TOKEN` is in its own environment, or when `PHONON_SPEECH_TOKEN_FILE` names a file
you own with mode 0600. The token is never written in `voice.toml` (the file refuses it) and never appears in an error
or a log line.

Latency: every sentence's time to first audio is measured, and the call summary prints
`tts_sentences`, `tts_first_audio_ms_median` and `tts_first_audio_ms_max` in the `stats` line.

Honest unknowns for the laptop: how fast the model runs on that CPU (on an Apple laptop the first sound arrived in
about 40 ms and a short sentence was made in about 0.1 s; no x86-64 number has been recorded, so measure it: the
`stats` line after a test call, or `time curl` on the stream endpoint above), whether the `ptts` wheel needs a CPU
feature your laptop lacks (the server will say so when it starts), and peak memory (not measured).

### Or point at another machine's server

Only if the laptop cannot run it. This sends the words the voice agent speaks (what the caller will hear, which can
include names and anything the model says) off this computer to the server you name. It is OFF by default and stays
off until you write it:

```toml
tts_remote_ok = true
tts_phonon_url = "http://100.64.0.7:8084"        # an IP address on your tailnet or private network
```

Rules the software enforces when it is on:
- Plain `http://` is accepted only for an IP address in a private range (10.x, 172.16 to 31.x, 192.168.x), a
  link-local address, or a tailnet range (100.64.0.0 to 100.127.255.255, `fd7a:115c:a1e0::`). A host NAME over plain
  http is refused, because a name could resolve anywhere; use the address.
- `https://` is accepted for any host, and the certificate and host name are checked.
- Only the text to be spoken and the voice name are sent, plus the token header if you configured one. No call
  number, no caller words, no audio.
- An address with a user name, a password or a query is refused.
- If the server is down at start, `auto` falls back to flite and the engines line says so.
- A plain http hop on a home network is readable by anyone on that network, token included. Prefer a tailnet (it is
  encrypted) or https.

The server side for that machine is the same steps above, with `PHONON_SPEECH_HOST` set to an address you choose
(not `0.0.0.0` on a network you do not trust) and `PHONON_SPEECH_TOKEN` set, in a file with mode 0600 read by
systemd (`EnvironmentFile=`), never typed on a command line.

## flite: the fallback that needs no setup

The pager (`sparephone page`) and the voice agent (`sparephone voice`) need something to hear the caller and
something to speak. On a Mac that is Parakeet (Apple silicon only). On Linux this repository ships two optional
engines that run on an ordinary CPU, entirely offline:

| Job | Engine | What it is |
|---|---|---|
| Hear (speech to text) | Vosk | the `vosk` Python package plus a small model folder you download once |
| Speak (text to speech) | flite | a small command line program most distributions package; the service's own greeting already uses it |

Nothing is installed or downloaded by the software itself. You run the lines below. No call audio and no words
are written to a file by either engine (the test `tests/unit/test_voice_stt_memory.py` scans for it).

### The steps

Run these from the folder where you checked out this repository (the commands start with `cd`).

```sh
# 1. speak: is flite there, and can it write audio to a pipe?  (it should print RIFF)
command -v flite && flite -t "hello" -o /dev/stdout | head -c 4; echo
#    not installed?  Arch / the Linux laptop:  sudo pacman -S flite    Debian / Ubuntu:  sudo apt install flite

# 2. hear (the weaker option; Whisper above is recommended): a virtual environment inside the checkout, with Vosk in it
cd /path/to/sparephone
python3 -m venv .venv
.venv/bin/python -m pip install vosk

# 3. hear: the small English model (a folder), unpacked next to it
mkdir -p models
curl -L -o models/vosk-model-small-en-us-0.15.zip https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip
unzip models/vosk-model-small-en-us-0.15.zip -d models

# 4. write a minimal voice.toml for what this machine has (mode 0600; it never overwrites a file)
bin/sparephone voice --write-default-config
```

Step 4 prints the path it wrote (next to your service config, `~/.config/sparephone/voice.toml` (an existing install keeps its old folder), or where
`SPAREPHONE_VOICE_CONFIG` points). Open it and set the model folder to the real, full path:

```toml
stt = "vosk"
tts = "flite"
vosk_model = "/path/to/sparephone/models/vosk-model-small-en-us-0.15"
```

Then check the speech engines, with no call and no service needed:

```sh
bin/sparephone page --check-speech
```

It prints which engine is active and why, for example `stt=vosk (auto, after parakeet: not available: ...)`. If
something is missing it exits 13 and prints what is missing and the install lines. It then runs the speech self check:
a 1 second test tone through the engine's own call path (on a thread other than the one that built it) and a two word
sentence through text to speech, each printed as `page: ok:` or `page: FAIL:` with the engine and the exception's type name.
The tone proves the engine ran without error and answered in time, not that it heard any words. A failure exits 13, and
`sparephone voice` runs the same check before it waits for a call and refuses to start on a failure.

Page the owner (this is the real command: it places a real call through the service):

```sh
bin/sparephone page --choice "roll back" --choice "leave it" "Build 412 failed"
```

The launcher `bin/sparephone` uses this checkout's `.venv` when it exists, which is how `import vosk` works. The pager needs only the lines above. The voice agent (`sparephone voice`) also needs `owner_name` and
`callback_number` in `voice.toml` (its opening sentence) and a model brain (`claude` or `ollama`); run it as
`bin/sparephone voice`.

### An Ollama model on another machine of yours

`brain = "ollama"` talks to Ollama on this computer and refuses any other address. If the laptop is too small for the
model and another machine of yours runs Ollama, you can name it. This sends the whole conversation off this computer
to that server: the caller's words as text, the agent's replies and its instructions. No audio and no phone number is
sent. It is OFF by default and stays off until you write it:

```toml
brain = "ollama"
ollama_remote_ok = true
ollama_url = "http://100.64.0.7:11434"        # an IP address on your tailnet or private network
```

The address rules are the ones for a remote speech server above: plain `http://` only to an IP address in a private,
link-local or tailnet range (a host NAME over plain http is refused, use the address); `https://` to any host, with
the certificate and host name checked; no user name, password or query in the address. Without the setting, an
address on another machine is refused with a message that names `ollama_remote_ok`. The request that warms the model
at the start of a call goes to the same address. Ollama on the other machine must listen on that network address
(`OLLAMA_HOST`), and anyone who can reach that port can use the model, so keep it on a network you control.

### Speech to text on another machine of yours (`stt = "remote"`)

If another machine of yours runs a speech to text server (for example Parakeet on a Mac), the voice agent can send
each of the caller's turns to it instead of transcribing on this laptop. Be clear about what this means: **the
caller's voice, as audio, leaves this computer** for that machine, every turn, for the whole call. Audio says more
than text: it is the person's own voice, and anything else the microphone picked up. It is OFF by default, `auto`
never picks it, and it stays off until you write all of this:

```toml
stt = "remote"
stt_remote_ok = true
stt_remote_url = "http://100.64.0.7:8090"     # an IP address on your tailnet or private network
# stt_remote_timeout_s = 3.0                  # one turn's whole request; must be less than stt_timeout_s
```

The address rules are the ones for a remote speech server above: plain `http://` only to an IP address in a private,
link-local or tailnet range (a host NAME over plain http is refused, use the address); `https://` to any host, with
the certificate and host name checked; no user name, password or query in the address. Without `stt_remote_ok`, an
address on another machine is refused with a message that names `stt_remote_ok` and never the address. Outside the
debug log you turn on yourself (which, as for any engine, holds the words, and records your settings at the start of
a call), no line the software prints or logs holds the address, the audio, the hints or the words. No audio is
written to disk.

What is sent: one request per turn, after the turn ends (never per frame), holding that turn's audio (16 kHz mono
16-bit PCM) and the hints. The hints come from the brief: the talk command puts them in `whisper_prompt`, and the
remote engine sends that prompt split at each comma followed by a space (so "1,000" stays one phrase), at most 64 phrases of at most 64 characters (a longer phrase is
dropped, not cut). A turn longer than 30 s (or the server's own smaller `max_audio_s`) is cut: the server gets the
LAST 30 s, because the end of what was said is what the reply answers, and a warning line says how much was dropped.

The fallback: at start the remote engine also builds the engine `auto` would pick on this laptop (normally Whisper
`base.en`), and refuses to start when there is none. A turn whose request times out, cannot connect, or gets anything
but a well-formed answer (400, 403, 500, 503, an unreadable reply, another turn's id) is transcribed by that local
engine instead, and one warning line with numbers only says so (`stt remote: fallback 2 (status 503, 14 ms, 2 in a
row) ...`). After 3 failures in a row the server is not asked for 60 s and every turn goes straight to the local
engine; then the next turn asks again, and one more failure starts another 60 s at once (a success clears the count).
A turn the session drops (the caller kept talking) has its request closed at once; a reply that still arrives is
thrown away and does not fall back.

The engines line names the server's engine, never the address: `stt=remote (set in voice.toml; Parakeet v3 MLX on
another machine of yours; fallback whisper base.en)`. `sparephone voice --check` runs its usual test tone through
the server (a tone transcribes to nothing, which is fine), then asks the server's health and fails unless it says
ready with protocol version 1: `ok: speech to text engine remote: the server's Parakeet v3 MLX is ready, health
answered in 23 ms; a failed turn falls back to whisper base.en`, and adds `info: speech to text runs on another
machine of yours: the caller's audio leaves this computer`. A server that is down fails the check, so the agent does
not start; switch back to `stt = "auto"` to run on this laptop alone.

The protocol (version 1), for whoever runs the server:

| Request | Answer |
|---|---|
| `GET /v1/health` | 200 `{"ok": true, "engine": "<name>", "ready": true, "max_audio_s": 30, "version": 1}` |
| `POST /v1/transcribe`, JSON `{"pcm_b64": "<base64 of 16 kHz mono s16le>", "hints": [...], "id": "<opaque>"}` (`hints` and `id` optional) | 200 `{"text": "...", "engine": "<name>", "used_hints": true, "audio_ms": 2340, "ms": 91, "id": "<echoed>"}` |
| errors | 400 `{"error": "bad_request", "detail": "..."}` (bad JSON, not base64, odd byte count, over 30 s or empty), 403 `{"error": "forbidden"}`, 503 `{"error": "busy"}`, 500 `{"error": "engine", "detail": "<exception type>"}` |

There is no token: the server must listen only on your private network and allow only this laptop's address. A plain
http hop on a home network is readable by anyone on that network, audio included; prefer a tailnet (it is encrypted)
or https.

### Claude through your own claude login

`brain = "claude-cli"` runs Claude through the `claude` command (Claude Code) you are already logged in to, so calls
use your Claude subscription and no API key. It is not local: the whole conversation (the caller's words as text, the
agent's replies and its instructions) goes to Anthropic, as with `brain = "claude"`. `voice --check` says so in an
`info:` line, and its model check is one short request on your subscription.

```toml
brain = "claude-cli"
claude_cli_model = "sonnet"      # an alias or a full model name the claude command takes
claude_cli_path = "claude"       # or the full path of the command
```

What it does. One `claude -p` process per call, started while the opening sentence plays and ended when the call
ends. Each turn goes in as one stream-json line and the reply comes back as stream-json with partial messages, so the
first sentence is spoken while the rest is still being written. There are no tools: the model ends the call with the
`<END_CALL>` marker, as with Ollama. When the caller cuts in, the agent sends the command's interrupt request and drops
whatever still arrives for that reply. The process runs in an empty private folder (mode 0700) that is removed at the
end of the call. The instructions reach it as a file in that private folder, never on the command line, where any
user of the computer could read them.

How it is kept apart from your own Claude Code setup. These were checked on Claude Code 2.1.333 by reading the
command's own start message (it lists the tools, MCP servers, slash commands, skills and plugins it loaded) and by
pointing the command at a local stand-in server to read the exact request it sends:

| Flag or setting | Why |
|---|---|
| `--tools=` | no tools at all: the model can only talk |
| `--strict-mcp-config` | no MCP servers, including the claude.ai connectors of your account |
| `--setting-sources=` and `--safe-mode` | no user, project or local settings: no hooks, no installed plugins, no CLAUDE.md, no custom commands or agents |
| `--disable-slash-commands` | no skills or commands |
| `--no-session-persistence` | nothing is saved for a later resume |
| `--permission-prompts none` | anything that would ask is refused (there is nothing to ask for) |
| `CLAUDE_CODE_DISABLE_THINKING=1`, `CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING=1` | no thinking before the first word (with it on, the first word took 1.4 to 5 s) |
| `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` | a second guard against CLAUDE.md and memory; not tested on their own (the flags above already kept both out of the request) |

With these the start message lists no tools, MCP servers, slash commands or skills (before: 25 tools, 10 MCP servers,
74 slash commands, 38 skills), and no hook runs (a SessionStart hook of the user settings ran before; with
`--include-hook-events` none is reported). It still lists 5 built-in agents and 5 plugins that settings cannot turn
off; the request shows they add nothing (no tools, no text). `--bare` is not used: under it the command reads only
`ANTHROPIC_API_KEY` and never your login. The process gets only HOME, PATH, the user name, the locale, the temp folder, the XDG
folders, CLAUDE_CONFIG_DIR and proxy settings from the agent's environment. `ANTHROPIC_API_KEY` and every other
`ANTHROPIC_*` variable are removed: with a key set, the command could bill the API instead of your subscription.

What the model still sees besides your instructions and the call. The logged-in command adds, on its own, a note with
your account's email address, an environment block (the empty working folder, the operating system and its version,
the shell), the model name, today's date, and the sentence "You are a Claude agent, built on Anthropic's Claude Agent
SDK." ahead of the instructions. No flag or setting removes the email note on 2.1.333. The agent adds one line to the
instructions that tells the model never to say an email address or any detail of the account or the computer that
the caller did not say, and `voice --check` prints an `info:` line about it. To keep the email out, create a long
lived token with `claude setup-token` and put it in the agent's environment as `CLAUDE_CODE_OAUTH_TOKEN` (never in
`voice.toml`, which refuses anything that looks like a credential): the command then runs on a private empty config
folder with no account profile, and the request held no email address. That was checked against a local stand-in
server with a dummy token only; a real token was not tried.

Measured on this laptop (Claude Code 2.1.333, the call's own instructions, five turns of a short call, median of 5,
seconds). "Ready" is from starting the process to its start message, which it writes only once the first turn arrives:

| Model | One process per turn: ready | first text | whole reply | One process per call: first text | whole reply |
|---|---|---|---|---|---|
| `sonnet` | 0.60 | 1.04 | 1.40 | 0.50 | 0.77 |
| `haiku` | 0.55 | 1.75 | 2.04 | 0.74 | 1.04 |

So the agent keeps one process per call, started at the opening, and `sonnet` is the default. The first turn after a
cut-in waits for the command to confirm the interrupt (measured 1.9 s to first text on `haiku`).

Limits:

- Your subscription's usage limits apply to every call. A rate-limited turn fails at once (the command would retry for
  minutes) and the agent says its retry line. The check at start-up shows `rate limited`.
- Not logged in shows as `not logged in: run claude once and log in` in `voice --check`; the command's own message is
  never spoken.
- The instructions are fixed when the process starts: a turn with different instructions in the same call fails.
- The command keeps its own copy of the conversation, and only the new part goes in each turn. A reply cut by the
  caller stays in the command's copy as far as it was written, and the next turn says what the caller heard. A reply
  nobody heard is announced as such, but the caller's words before it stay in the command's copy. A line the agent
  said by itself (the retry line, the silence prompt) goes in as heard. When the agent's history changes in any other
  way, a new process starts and gets the whole conversation as one message.
- If the agent is killed without its own cleanup, the private folder (with the instructions file) stays in the temp
  folder until the computer cleans it.
- The flags above were checked on 2.1.333. A later version may add tools, context or defaults again; run
  `voice --check` after an update.

## Comparing recognizers on your own voice, without a call

`tools/pager_compare.py` reads a WAV you recorded (16 kHz mono 16 bit, yourself saying each choice and "yes" a few
times with half a second between them), squeezes it to telephone bandwidth in memory (300 to 3400 Hz, 8 kHz, back to
16 kHz), runs each engine the way the pager does (plain, and N-best when the engine offers it) and prints hits per
phrase, with a "wrong" count for a different choice. It writes nothing. To compare the 40 MB small model with the
larger English model with a dynamic graph (about 128 MB, Apache 2.0, from the Vosk models page), write one
`voice-*.toml` per model (`stt = "vosk"`, `vosk_model = "<folder>"`) and run:

    python3 tools/pager_compare.py me.wav --say "roll back" --say "leave it" --say yes --repeat 5 \
        --config voice-small.toml --config voice-large.toml

Any engine `voice.toml` can name is compared the same way. Add `--show-words` to see what each heard.

## Closed phrase list ("grammar"): do not use it for the pager

The pager ignores `vosk_grammar`. Offline on the small English model it forced unrelated speech onto the listed
phrases: "robot" became "roll back" in 20 of 24 runs, "a while back" in 13, "maybe later" became "leave it", and
"hold on a second" became "roll back" once and "confirmed" once. The rest of this section is kept for the voice
agent's own use of the setting and as the record of why it is not safe here.

The pager only has to recognize a few phrases: your choices, their synonyms, yes and no. Vosk can listen for
exactly such a list, which is normally far more reliable on narrow phone audio. It is OFF by default because the
Vosk documentation does not guarantee the part that matters: its header says a phrase list "will improve
recognizer speed and accuracy but might return [unk] if user said something different". "Might" does not say that
unrelated speech never comes back as one of your phrases. A noise forced onto "yes" is the case to rule out.

Turn it on only after trying it on this machine:

1. Set `vosk_grammar = true` in `voice.toml`.
2. Page yourself with a test message and say something unrelated at the choice prompt ("what time is it") three
   times. It must end with no answer (exit 10), never with a choice.
3. Then say a real choice and "yes". It must confirm.

If step 2 ever returns a choice, set `vosk_grammar = false` again. Either way the pager's strict matcher (the whole
phrase, nothing partial) and the spoken "yes" decide, and an `[unk]` in the result always makes the answer unknown.
Grammar needs a model that supports it: the small models do ("most small models allow dynamic vocabulary
reconfiguration" on the Vosk models page), the big static ones do not; a model that refuses a grammar is used in
free mode. A choice with a word the model has never heard, such as a digit ("build 412"), stops the page before any
call and names the word; spell it out ("build four one two").

## Sizes, licenses, quality

| Piece | Size | License |
|---|---|---|
| `vosk` Python package (0.3.45 on PyPI) | wheel about 7 MB (x86-64), about 2.4 MB (ARM64) | Apache 2.0 |
| `vosk-model-small-en-us-0.15` | 40 MB zip ("40M" on the models page) | Apache 2.0, as the models page lists it |
| flite 2.2 (Arch package) | about 5 MB download, 8.5 MB installed | the Flite license: BSD-like and free for commercial use, as flite's COPYING states |

Quality to expect:
- flite is clearly synthetic, a flat robotic voice, but understandable. It is the same voice and speed the service's
  greeting already uses (flite's default voice and default rate). It writes a sentence after it has synthesized all
  of it, so a long sentence starts a fraction of a second late. A different built-in voice can be named with
  `tts_voice = "slt"` (a plain name only, never a path or address).
- Whisper (base.en) is the better choice for short phone answers; see the first section. The small Vosk model is a lightweight model. The models page lists its word error rate as 9.85 on
  LibriSpeech test-clean and 10.38 on TEDLIUM, which are clean recordings; phone audio is narrower and noisier, so
  expect more mistakes than that. It is fine for a few short phrases and is not a good fit for free conversation
  with the voice agent. For that, the larger model `vosk-model-en-us-0.22-lgraph` (128 MB) or a different engine is
  the next step.

## What was and was not verified

Verified from the documentation and source: the flite options and their pipe behavior (flite's `main/flite_main.c`,
`src/synth/flite.c`, `src/speech/cst_wave_io.c`), the Vosk Python calls (`python/vosk/__init__.py`,
`src/vosk_api.h`), the model size and license (alphacephei.com/vosk/models), the package license and wheel sizes
(PyPI). Not verified on a real machine by the code's author: that this flite build accepts `-o /dev/stdout`
(the engine tests it when it starts and refuses to load if not), that Vosk recognizes phone audio acceptably, and
that closed mode keeps unrelated speech out (the test above).

Phonon (added with the section at the top): verified by tests against a fake speech server that follows the
documented request format (selection when the server is up, down, slow or erroring; the remote rules; resampling
24 kHz to 16 kHz; cancel; the token never in errors or logs). The request format, the 24 kHz rate, the voice names and
the install steps were read from the server's code and one measured request to a running copy on a Mac. NOT done: a
run of this client against the real server, any run on an x86-64 Linux laptop, and any speed number for that CPU.
