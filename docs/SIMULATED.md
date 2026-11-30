# The simulated phone (for developers)

A third backend, `sparephone/backend_sim.py`, that needs no phone, no Bluetooth and no keys. The real
service runs on top of it unchanged, so the allowlist, the hourly limits, the emergency-number refusal and
the hidden message bodies are decided by the same code that decides them with a real phone. Use it to see
the service work, and to test your own agent without hardware.

It cannot be mistaken for a real phone: `status` carries `link.simulated = true`, every number is in the
fictional range 555-0100 to 555-0199 (a scenario naming any other number is refused, and the backend will not
dial or text one), and every line the demo prints starts with `[SIMULATED]`.

## Run the demo

```
sparephone demo               # a 60-second story, driving the real control socket
sparephone demo --fast        # the same story without the waits (about 3 seconds; tests and CI)
sparephone demo --keep-running [--scenario FILE]   # leave the simulated service up until Ctrl-C
```

The story: an allowlisted caller rings in and is answered, then the agent hangs up; a dial to a number that is
not on the allowlist is refused (`not_on_allowlist`); a dial to 911 is refused (`emergency_number`); an
allowlisted number is dialed and answers, and its scripted lines show up; a text is sent; a one-time code text
arrives and is read with body access on (shown masked, because `mask_codes` is on in the temporary config);
a busy line; and the hourly limit (`rate_limited`). Each step prints what was asked, what the service
answered and which rule decided.

It uses a temporary directory for the config, the state and the sockets (never `~/.config/sparephone` or
`~/.local/state/sparephone`), starts no process, and removes everything when it ends.

## Drive it from the command line

```
sparephone demo --keep-running             # leave it running; its first line is the export below
export SPAREPHONE_RUNTIME=/tmp/...         # the exact line it prints, for the other terminal
sparephone call --sim                      # or skip the export and add --sim to each command
```

The everyday commands (`call`, `answer`, `hangup`, `keys`, `text`, `texts`, `wait`, `status`, `audio flush`) talk to your REAL
service unless one of those two is used. With `--sim` they find the simulated phone's stable folder and refuse, with one line,
if nothing simulated is running there or if the service that answers is not simulated. With the export, a folder that holds the
simulated phone's marker file gets the same check before anything is sent.

## Point an agent at it

```
sparephone demo --keep-running
```

It prints the run directory and this command (an MCP server over stdio):

```
bin/sparephone mcp --sim --runtime /tmp/sp-XXXXXXXX/run
```

`mcp --sim --runtime DIR` asks the service at that directory for its status first and refuses to start unless it says
`link.simulated = true`, and it repeats that check before every tool call, so a real service never answers it. An empty
`--runtime` is refused. For one agent on its own, `bin/sparephone mcp --sim` with no `--runtime` starts a private simulated
phone for that session and removes it when the session ends. The plain `bin/sparephone mcp` and the everyday commands (`call`, `status`, and the rest) also work against it when
`SPAREPHONE_RUNTIME` points at that directory, but they have no such check: without the variable they talk
to your real service. The config it prints (`config.toml` in the same temporary directory) is reread on every
request, so you can change the limits or the allowlist while it runs.

`--keep-running` does not play the story (it would use up the limits); the scenario's `events` happen on their
own schedule instead.

## Run it as the daemon

`SPAREPHONE_BACKEND=sim bin/sparephoned` runs the simulated backend. It is used only when asked for by that exact
name, and only with `SPAREPHONE_RUNTIME`, `SPAREPHONE_CONFIG` and `SPAREPHONE_STATE` all set, so it can never
share a real service's socket, config or state; it also skips the startup crash-guard cleanup (which on Linux
touches PulseAudio modules). `SPAREPHONE_SIM_SCENARIO=FILE` picks a scenario. The daemon keeps the service's
normal 15 second text poll, so a text arrives as an `sms.received` event within about 15 seconds.

## The scenario file

One JSON file. Times are seconds. Every number must be `+1` NXX `555` `01XX`. Unknown keys are errors.

```json
{
  "name": "pharmacy-day",
  "numbers": {
    "+12065550142": {
      "label": "Pharmacy",
      "dial": "answer",
      "ring_seconds": 3,
      "hang_up_after": 30,
      "far_side": [
        {"at": 1, "say": "Hello, how can I help?", "seconds": 2},
        {"at": 5, "say": "Your order is ready."}
      ]
    },
    "+12065550143": {"label": "Taxi", "dial": "busy"},
    "+12065550144": {"label": "Dentist", "dial": "no_answer", "ring_seconds": 12}
  },
  "audio": {"mode": "script", "tone_hz": 440},
  "events": [
    {"at": 10, "incoming_call": {"from": "+12065550142", "ring_seconds": 30}},
    {"at": 20, "incoming_call": {"from": "+12065550144", "hidden": true}},
    {"at": 25, "text": {"from": "+12065550142", "body": "Your order is ready for pickup."}}
  ],
  "triggers": [
    {"when": "text_sent_to", "number": "+12065550150", "after_seconds": 3,
     "text": {"from": "+12065550150", "body": "Your verification code is 482916."}},
    {"when": "manual", "name": "code", "after_seconds": 2,
     "text": {"from": "+12065550150", "body": "Your verification code is 719304."}}
  ]
}
```

* `numbers`: who answers when the service dials them. `dial` is `answer` (picks up after `ring_seconds`, default
  3), `busy` (the call ends after about a second) or `no_answer` (rings `ring_seconds`, default 20, then ends).
  `far_side` lines are said `at` seconds after the call goes active; `hang_up_after` ends the call from the far
  side. A number the scenario does not list behaves as `no_answer`.
* `audio.mode`: what the far-side audio socket carries (raw s16le, 16 kHz, mono, like the real one). `silence`;
  `tone` (a steady tone at `tone_hz`); `script` (silence, with a tone burst while a far-side line is "spoken").
  The agent speech socket accepts audio and discards it.
* `events`: things that happen on their own, from the moment the service starts (`--keep-running` and the
  daemon only): an `incoming_call` (`hidden` withholds the caller ID; it rings `ring_seconds`, then the caller
  gives up) or a `text`. A call that arrives while another is up is `waiting`, and is never answered.
* `triggers`: a text that arrives `after_seconds` after `text_sent_to` (the service sent a text to that number) or
  after the code calls `backend.trigger(name)` for a `manual` one. Use it for one-time codes.
* The numbers on the allowlist are your config's business: `--keep-running` allowlists every number in `numbers`
  plus the owner (`+12065550100`).

The default scenario is `DEFAULT_SCENARIO` in `sparephone/backend_sim.py`.

## From Python

```python
from sparephone.backend_sim import SimBackend
backend = SimBackend(scenario=None, time_scale=0.05)   # 20 times faster; every visible state still lasts 0.3 s
backend.start()
backend.ring("+12065550142")                           # a call comes in
backend.receive_text("+12065550142", "hello")          # a text arrives
backend.trigger("code")                                # fire a manual trigger
svc = PhoneService(backend, ...)                       # the real service on top
```

For a deterministic test, pass `clock=` (a callable) and call `backend.pump()` after moving it; no thread runs
until `start()`.

## Far-side lines are text, not events

The service's event bus has a fixed list of types, so the scripted far-side lines cannot be new events. They are in
`status` as `link.far_side_lines` (the last five, each with a running `n`, the `call` path and `simulated: true`),
in `SimBackend.far_side_lines`, and in the log.

## What it does not simulate

* Bluetooth faults: no link loss, no reconnects, no pairing, no adapter errors, no audio-link reopen. The Mac
  backend's loss record and the Linux audio watch are never exercised.
* Real audio quality: no codec, no jitter, no echo, no real speech. The agent's speech is discarded.
* The carrier: no voicemail, call forwarding, caller-ID spoofing, delivery receipts, long texts split in parts,
  or hold and conference calls (`held` is never reported; `waiting` is).
* Timing under load: the phone answers instantly and the call list is always readable.
* The routing protection: `routing_check` always passes. The Linux WirePlumber rule and the Mac SCO checks are
  what keep a laptop microphone out of a call, and nothing here tests them.
