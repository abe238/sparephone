# Ear server

A small HTTP server that lends one machine's speech-to-text engine to the owner's other machines. It runs the same engines the voice agent uses (`parakeet`, `ultra`, `whisper`), one instance, one worker, and nothing else: no new dependencies (Python standard library plus the repository's own engines).

## Protocol, version 1

`GET /v1/health` returns 200 `{"ok": true, "engine": "<name>", "ready": true, "max_audio_s": 30, "version": 1}`.

`POST /v1/transcribe` with `Content-Type: application/json` and body:

```json
{"pcm_b64": "<base64 of 16 kHz mono signed 16-bit little-endian PCM>", "hints": ["optional", "phrases"], "id": "optional opaque string"}
```

returns 200 `{"text": "...", "engine": "<name>", "used_hints": false, "rechecked": false, "audio_ms": 2760, "ms": 52, "id": "..."}`. `id` is echoed only when sent. `ms` is the server's whole time on the request after it was read, queue wait included. `hints` (at most 64 strings of at most 64 characters) go to engines that take a prompt (Whisper); other engines ignore them and report `used_hints: false`. `id` is at most 64 characters. `rechecked` was added inside version 1 (clients ignore fields they do not know): it is true when the `parakeet+en` engine transcribed the turn a second time with its English-only Whisper.

`qtype` (optional, also added inside version 1) is the type of question the agent just asked: `yes_no`, `day_time`, `number`, `email`, `name` or `free`. Anything else, or none, means `free`; it is never a 400. Only `parakeet+turbo` reads it, and every engine ignores body fields it does not know. For `parakeet+turbo` the reply also has `gate_text_empty` (true when Parakeet heard nothing) and `engine_used` (`"turbo"`, `"parakeet"` when turbo failed or was too slow, or `"none"` when the rules emptied the turn).

| Status | Body | When |
|---|---|---|
| 400 | `{"error": "bad_request", "detail": "..."}` | bad JSON, bad base64, odd byte count, empty audio, over 30 s, body over 2 MB, wrong content type, bad hints or id |
| 403 | `{"error": "forbidden"}` | source address not on the allowlist (decided before the body is read) |
| 404 | `{"error": "not_found"}` | any other path |
| 503 | `{"error": "busy"}` | one request running and two already waiting |
| 500 | `{"error": "engine", "detail": "<exception class name>"}` | the engine failed |

## Privacy and binding

- No audio and no text is kept or written to a file. Neither text nor hints are ever logged. The log has one line per request: time, client address, `audio_ms`, `ms`, `rechecked` (0 or 1), `qtype` (one of the six words, `-` for other engines; never the raw value sent), `engine_used` (`-` for other engines), status.
- `--bind ADDR` is required. Only a loopback address or an address in the tailnet range `100.64.0.0/10` is accepted; `0.0.0.0`, `::` and anything else are refused.
- Binding anything but loopback requires `--allow IP` (repeatable). Every other source gets 403. Loopback binds always accept loopback callers.
- Nothing is downloaded. Set `HF_HUB_OFFLINE=1` so a missing Parakeet model fails instead of fetching.
- SIGINT or SIGTERM stops it cleanly.

## Start it

```
HF_HUB_OFFLINE=1 /path/to/python-with-parakeet_mlx tools/ear-server --bind 100.64.0.1 --allow 100.64.0.2 --engine parakeet
```

`--port` defaults to 8797. `--engine` is `parakeet` (default), `parakeet+en`, `parakeet+turbo`, `ultra` or `whisper`; `--whisper-model` names the Whisper model (default `base.en`).

## parakeet+en: Parakeet with an English recheck

Parakeet v3 is multilingual with no language pin, and on phone audio it sometimes drifts into another language ("čtyři" for "sure", "Zachodam" for "hold on"). `--engine parakeet+en` runs Parakeet first, as `parakeet` does. When its text is suspect (a letter outside ASCII; or one or two words that are not all common English; or under half common English words, by the 5000-word list in `sparephone/voice/en_common.txt`), the same audio goes through an English-only faster-whisper on the CPU, in the same process (`language="en"`, beam 1, no prompt, float32, 4 threads). Whisper's text is used when it is English. Otherwise the shorter of the two is kept, where text with a letter outside ASCII counts as empty, so the session asks the caller to repeat. A stock Whisper phrase ("Thank you.") is dropped on a turn under 1.5 s, and on a longer one when Parakeet's text has none of its words.

- The model is `small.en` when it is on this machine (the state folder's `models/whisper/small.en`, or the Hugging Face cache as `Systran/faster-whisper-small.en`), else `medium`; `--recheck-model NAME_OR_FOLDER` names another. It is never downloaded: none found means the engine does not start.
- The Python that runs it needs both `parakeet_mlx` and `faster_whisper`.
- Cost, measured on an M5 Pro CPU with one recheck at a time (2026-12-01): `medium` 2.4 s median, 3.3 s at the 95th percentile, 3.9 s at worst; `small.en` 0.7 s and 0.8 s; `base.en` 0.2 s and 0.24 s. Only suspect turns pay it. The client's `stt_remote_timeout_s` (3 s by default) covers the whole request, so with `medium` raise it to 5 s (it must stay under `stt_timeout_s`, 8 s by default), or a slow recheck falls back to the local engine, and three failures in a row stop the client asking the server for 60 s.
- Known miss: a drift that lands on common English words ("None features" for a weekday) is not suspect and is not rechecked. Addresses above are documentation examples: use your own tailnet address and the caller's. Check it with `curl http://100.64.0.1:8797/v1/health`.

## parakeet+turbo: Parakeet as the speech gate, then Whisper turbo

The ear bakeoff of 2026-12-01 (165 scored turns from real calls) picked this setup: wrong on 3 of 144 high-confidence turns, against 14 for the live Parakeet ear. The rule, per turn:

1. Parakeet v3 (`mlx-community/parakeet-tdt-0.6b-v3`) runs first. If it hears nothing (or only fillers such as "Um"), the turn is empty and turbo does not run. One exception: on a `yes_no` question, a turn that is only a backchannel ("Mhm", "Mm-hmm", "Uh-huh", "Yep", "Yeah", "Yup", "Nope", "Nah", "Uh-uh") runs turbo as usual, and when turbo is empty, a stock phrase, too slow or failing, the turn is Parakeet's word in one spelling ("Mhm" becomes "Mm-hmm.", `engine_used: "parakeet"`).
2. Otherwise mlx Whisper `large-v3-turbo` (`mlx-community/whisper-large-v3-turbo`, language `en`, temperature 0, no conditioning on earlier text) transcribes the same audio with a short hint prompt for the question type (`TYPE_HINTS` in `sparephone/voice/ear_server.py`, the bakeoff's exact strings). The server picks the prompt from `qtype`; clients never send prompt text, and `hints` are ignored for this engine. Do not lengthen the hints: a long domain prompt made the small models much worse and made turbo invent sentences on silence.
3. A stock turbo phrase ("Thank you.", "Okay.", "Bye.") that shares no word with Parakeet's text is dropped (empty). So is turbo text with no letter or digit (".").
4. Otherwise turbo's text is used.

- If turbo raises or takes more than 1.5 s, Parakeet's text is returned (`engine_used: "parakeet"`). A late turbo cannot be stopped: it finishes on the worker and the next request waits for it.
- Both models load once, in this one process, on one worker thread (MLX ties a model to the thread that loaded it), and are warmed before the server says ready. Both come from the local Hugging Face cache (`HF_HUB_CACHE`, else `~/.cache/huggingface/hub`); nothing is downloaded, and a missing model stops the start with a plain message naming it.
- The Python that runs it needs `parakeet_mlx` and `mlx_whisper`.
- MLX's buffer cache is capped at 1 GB (`MLX_CACHE_LIMIT`): uncapped, the process grew from 4.8 GB after warm-up to 13.8 GB peak over the corpus; capped, it peaked at 5.1 to 5.4 GB with the same transcripts and no loss of speed.
- Measured over HTTP on loopback against the bakeoff corpus (2026-12-01, M5 Pro, load average about 5, 1 GB cache cap): wrong on 3 of 144 high-confidence turns with the corpus question types, 1 of 20 non-speech clips with text; 239 ms p50 and 363 ms p95 per turn. After 25 s idle gaps, 265 to 418 ms. At load average 20 or more, the p95 rose to about 0.8 s.

### What the session sends

`stt_remote.RemoteSttStream` has a `qtype` attribute (default `None`). The client sends it as `qtype` when it is one of the six words. The session sets it on the stream it opens for a caller turn, before `finish()`:

```python
stream.qtype = text.question_type(last_agent_question)
```

`text.question_type(agent_text)` is pure: it reads the last sentence ending in "?" (else the last sentence) and returns, in this order of precedence, `email` ("email"), `name` ("your name", "who am I speaking"), `number` ("how much", "roughly what"), `day_time` ("what/which/a day", "what/which/a time", "when", "morning", "afternoon"), `yes_no` ("is that right", "do you", "would you", "are you", "is there"), `number` ("price", "cost", "fee"), else `free`.

