# sparephoned: the phone service

One long-lived Python service on the Linux laptop owns sparephone. Only it dials,
answers, hangs up, sends tones or pushes texts. Agents reach it through a thin
MCP stdio server (`bin/sparephone mcp`), which the Mac launches over SSH.

```
Mac agent --ssh--> sparephone mcp --unix socket--> sparephoned --D-Bus--> PipeWire Telephony (calls)
                                                               \--D-Bus--> obexd MAP (texts)
                                                               \--pactl--> call_rx / call_tx null sinks
```

## Run it

The service runs from a pinned checkout, `~/sparephone-live`, never from the
working tree (a restart once picked up unreviewed code from the branch).
Deploy a reviewed commit with `bin/deploy-live <commit>`: it refuses while a
call is up, checks the commit out in the live worktree, installs a copy of the
unit pointing there, and restarts. `sparephone status --json` reports `version`.

```bash
~/sparephone/bin/sparephone config init          # on a real terminal; asks for the owner's number twice, never overwrites
~/sparephone/bin/install-service                 # writes a COPY of the unit that names this checkout's path (never a link into the working tree) and enables it; starts nothing
~/sparephone/bin/sparephone start                # runs while you are logged in; starts again at each login
~/sparephone/bin/sparephone status --json
```

Config: `~/.config/sparephone/config.toml`, mode 0600 (refused otherwise),
outside the repo. It is reread on every request. Only the owner edits it; an
agent changing its own guardrails was correctly blocked during testing.

```toml
owner = "+1XXXXXXXXXX"
allowlist = ["owner"]      # "owner", a contact name or a number; nothing else is reachable
calls_per_hour = 4
sms_per_hour = 10
inbound_answer = "off"     # "off" | "allowlist" | "any" (any includes hidden callers)
phone_name = "sparephone"  # the phone's Bluetooth name; the wizard says what to set it to (a config WITHOUT this key means the pre-rename name)
auto_answer = false        # answer allowed calls by itself, speak the greeting, hang up
opener = "Hi, this is an AI assistant on a recorded line."   # the first sentence of every call (see The opener)
greeting = "..."           # optional, 1-400 characters, said after the opener; spoken with flite (extra/flite)
voicemail = false          # with auto_answer: after the greeting, a tone, then record the caller (see Voicemail)
voicemail_max_s = 120      # 10-300 seconds: the longest message
voicemail_silence_s = 4.0  # 2-15 seconds of quiet after the caller spoke ends the message
forward_texts = false      # send each new text to the owner's own number ("Text from ...: body"), codes not masked; needs "owner" on the allowlist
forward_per_hour = 60      # 1-200: forwards have their own hourly cap, apart from sms_per_hour
sms_body_access = false
mask_codes = true          # hide one-time codes in returned bodies (default on)

[contacts]                 # optional: names the owner gives numbers (the table goes last in the file)
pharmacy = "+1XXXXXXXXXX"  # an agent says "pharmacy" and never sees the number
```

**Contacts.** A name in `[contacts]` resolves inside the service exactly as `"owner"` does, then passes the same
number validation and the same allowlist check, so it is reachable only when the name (or its number) is on
`allowlist`. A name is 1 to 32 letters, digits, `-` or `_`, has at least one letter (so it never looks like a number)
and is not `owner`; a bad name, or a number that fails the dial rules, makes the whole config invalid (nothing is
reachable until it is fixed). `status.contacts` lists the names, never the numbers; no result or log line holds a
number. Only the owner edits the file: an agent has no way to add a contact.

**Creating the file.** `policy.create_config` writes a new config atomically and only when nothing is at that
path (it refuses with `config_exists` and leaves a live policy untouched); `policy.write_config` replaces and is
for a caller that means to.

## Setup wizard (`sparephone`)

`bin/sparephone` is the one entry point (the Python package installs the `sparephone` command; the MCP server is `sparephone mcp`; the package is published on PyPI as `sparephone`).

```
bin/sparephone setup     the guided setup, clean machine to first call; run it again to resume
bin/sparephone doctor    every check, no changes, the exact fix under each failure (rc 1 if any fails)
bin/sparephone status    the line, calls left and the safety flags, once (-w refreshes; --json prints the service's own answer)
bin/sparephone test-call   place the first test call again
bin/sparephone start | stop     start or stop the service (Linux: systemd; Mac: the attended kit, bin/mac-phone)
bin/sparephone mac ...   the Mac kit only: setup, check, start, status, gates, stop
bin/sparephone call | answer | hangup | keys | text | texts | wait | audio flush     the everyday commands (below)
bin/sparephone config init | mcp | web          first config (never overwrites), the MCP server, the browser status page
```

The wizard needs Python 3.11 or newer; the launcher prefers the probe's own Python on the Mac. It has eight steps (welcome, route, get ready, pair the phone, owner, limits, test call, done). Each step looks at the machine first and says "already done" when there is nothing to do. It is standard library only. Colors follow `NO_COLOR`; output that is not a terminal is plain ASCII with the same words; it wraps down to 60 columns.

How it behaves, in the places a reader might not guess:

- **Fixes are shown first.** "Fix what is missing" lists the exact commands and asks once: run them, show them, or quit. A command that needs `sudo` runs in the terminal so the system asks for the password, and only after it was shown.
- **The Mac checks are the real ones.** The wizard runs `bin/mac-phone check` and reads its PASS and FAIL lines. Only what that command cannot see before the environment exists (the private Python, ffmpeg) is looked at in the wizard. `tests/unit/test_wizard.py` pins every phrase it matches against `sparephone/macphone.py`.
- **Firmware.** The two adapter files are downloaded over https from the linux-firmware tag named in `sparephone/wizard/firmware.py`, each to a `.part` name, and checked against the SHA-256 pinned there. A mismatch deletes the file and stops. Only after both match are they moved into place and the expected hashes written to the probe's `config.json`, which the probe's own `check_firmware` then reads. The pins were computed from one download of that tag; compare them with files you trust before a release.
- **Mac USB stages.** After a typed `I UNDERSTAND`, the wizard runs the probe stages `preflight`, `stage-a`, `stage-b` and `pair` in the terminal, each only if its PASS marker is missing (rerunning `preflight` would clear the later markers while the bond stays). If all four markers exist but `bin/mac-phone check` says the stages no longer hold (a macOS update), the wizard says so and runs all four again. The Mac service itself is never started by the wizard: you start it in a second window, as in the section below, and the wizard waits for READY.
- **`doctor` is stricter than the wizard's first screen.** It also checks what the later steps do (the paired phone, the routing rule and its audio check, the saved config; on the Mac every row of `bin/mac-phone check`, including the USB port). On Linux it also reads the running service: the audio watch (`status.audio_watch.installed`), and the phone link (`link.telephony` and `link.card` must both be true, else "the phone is not connected or has no audio card"), and it asks the user bus once whether PipeWire owns `org.pipewire.Telephony` (`busctl --user call` of `NameHasOwner`; missing means "this PipeWire is too old for calls"; tested with PipeWire 1.6.9 and WirePlumber 0.5.18). PipeWire owns that name with no phone connected (checked with Bluetooth off), so a missing name is a real failure in the wizard too, worded "this PipeWire is too old for calls, or WirePlumber's Bluetooth monitor is not running". When the audio watch is installed the row also shows the folder its timer runs from (`bin/install-audio-watch --where`, read-only). The folder the unit runs from is read from the `ExecStart=` line of `systemctl --user cat sparephone.service` (the output starts with a comment line holding the unit file's path and prints `%h` unexpanded); a unit that runs from another folder than the one the doctor was started from (for example `~/sparephone-live` after `bin/deploy-live`) is reported as information, not as a fault. A row it could not look at counts as "could not be checked yet", not as ready.
- **The owner number** is read hidden, twice, checked with the service's own rule (`policy.validate_dial`) and must start with `+`. It goes into the 0600 config file and nowhere else: not a screen, not an argument list, not a log line (`test_the_number_is_never_in_any_screen_argument_or_file_but_the_config`). An existing config file is never overwritten, and the limits step leaves a config this wizard did not write, or that was replaced by hand after it wrote it, exactly as it is.
- **Limits** default to 4 calls and 10 texts an hour. Incoming calls default to the repo's own value for the route: owner only on the Mac (its check requires it), nobody on Linux (what `config init` writes). Emergency numbers are shown as always blocked; nothing in the wizard can change that.
- **The test call** goes through the service, so its rules apply as for an agent. It dials the owner, waits for the answer, sends three tones, hangs up (always, whatever happened), then asks whether you heard them. If the service does not confirm the hang-up, the run stops with one screen telling you to hang up on the iPhone, nothing is recorded as passed and no second call is placed. If the service could not send the tones, you are not asked whether you heard them.
- Progress is kept in `wizard.json` in the service state folder: "limits chosen", "test call result", and which config file the wizard wrote (its inode, size and modified time, never anything derived from the number). Everything else is read from the machine.
- **The details screen** hides Bluetooth addresses and long digit runs in the text it shows, so "no numbers or addresses" is kept by code.
- **Ctrl-D** at a prompt quits like `q`. A file that cannot be written (a full disk) ends the run with the system's own words and one thing to do.

### Hardware-only steps (new, not yet run on a real device)

Each of these runs for real only with the phone, the Bluetooth stack or the adapter, and has been tested here only against stand-ins:

1. Linux: `pair_linux` (it counts a pairing from the `[CHG] Device .. Paired: yes` line alone, because BlueZ may print no "Pairing successful" line when the iPhone starts it; the wizard and `doctor` look for the phone with `bluetoothctl devices Paired`, which needs a BlueZ new enough to take the filter) drives `bluetoothctl` (agent KeyboardDisplay, default-agent, pairable on, discoverable on, the passkey prompt, `trust`). When the device reports "Paired" the wizard shows its name (never its address) and trusts it only after the person says it is their iPhone; otherwise it is removed. The `Authorize service ... (yes/no)` prompt is answered yes only while the device being paired is the one asking, and the dialogue stays open for up to 15 s after the trust so the first profile connection is not cut short (`ServicesResolved: yes` ends the wait early but is only a hint; there is no real transcript of a first pairing, so the prompt order is unverified on hardware). Tested against a stand-in program on PATH; real `bluetoothctl` output text (including where the device appears relative to the Authorize prompt) is assumed from the README and common behavior.
2. Linux: installing the routing rule after pairing, restarting PipeWire and WirePlumber, then `python3 -m sparephone.links --preflight`. The fix screen warns that all sound on the computer stops for a moment, refuses while status shows a call or other calls, and the preflight is retried for up to 20 s after the restart (the phone's audio card returns about 4 s after one).
3. Linux: `bin/install-service` (writes `sparephone.service` as a copy that names this checkout's real path, never a link into the working tree, so moving the folder does not break it; it enables the unit and starts nothing) and `systemctl --user start sparephone` from the wizard; `bin/install-audio-watch` (the audio watch timer; the wizard runs it with no arguments, as its header documents).
4. Linux: `sudo pacman -S --needed ...` (Arch names only; other distributions get the package names, not a command).
5. Mac: the venv, hash-pinned pip install, the Bumble vendoring and `brew install` fixes (commands from `mac/bumble-probe/README.md`).
6. Mac: the real firmware download from the pinned URL and its two pins.
7. Mac: the four probe stages driven from the wizard (`run.sh preflight|stage-a|stage-b|pair`), including the pairing with the phone, and the rerun of all four after a macOS update (the pair stage run a second time with a bond already in the key store is not verified).
8. Mac: `bin/mac-phone check` read as the gate before the test call (its output was parsed here against a real run with no adapter and no state).
9. Both: the test call: dial, ring, answer, three tones, hang up, through a real service. The event names `call.alerting`, `call.active` and `call.ended` and the since-sequence handling are tested against a stand-in control socket only. Whether the Mac route can send tones is not confirmed.
10. Both: the key reader in a real terminal (arrow keys, Esc), the full-screen redraw, `getpass`.

## Running on macOS (phase 1; live call audio is built in phase 2)

On a Mac the daemon selects the Bumble backend by default (`SPAREPHONE_BACKEND=bumble`; `dbus` is the default on
Linux). It talks to the phone through a USB Bluetooth adapter and the vendored Bumble stack in
`mac/bumble-probe/`.**Phase 1 had its first supervised hardware
session on 2026-11-28. Most steps passed; three
failures keep the Mac service attended-only, and the gates file is not written. Do not leave it running alone.**

Starting this service can crash the Mac. Start it only with the kit, in a Terminal window, with a person watching:

```
bin/mac-phone setup          # once: writes the config with the cautious values (asks for your number, not echoed)
bin/mac-phone check          # no USB: every requirement as one PASS or FAIL line
bin/mac-phone start --i-understand-this-can-crash-the-mac
bin/mac-phone status         # link state, attended_only, hidden_hold_s, inband, orphaned_call, last checkpoints
bin/mac-phone stop           # SIGTERM to the daemon recorded in the lock file, nothing else
bin/mac-phone gates G1=pass G2=pass   # after the supervised session, by hand
```

`start` is the only armed path. It refuses without the exact flag, off a terminal, when `check` fails, or when
another daemon holds the lock. It sets the arming variable for the daemon process only, with the probe's own
interpreter (`mac/bumble-probe/.venv/bin/python`, which may be a symlink to a venv kept elsewhere) and `-B`.
Calls go through `bin/sparephone` as on Linux (`answer`, `call [TO] --id ID`, `hangup`, `keys DIGITS`, `status`,
`wait`). These are plain socket clients and run with any Python 3.11 or newer, in a clone or a pip install, so the Mac
needs no special interpreter for them. `bin/sparephone mac status` is the kit's own status (link state, latch,
checkpoints); everything else under `mac` (`setup`, `check`, `start`, `gates`, `stop`) exists only there.

What works:

- Incoming calls from an allowlisted number, answered through `answer` (`inbound_answer = "allowlist"`; keep
  `auto_answer` off). Outgoing calls with `dial` to the owner or an allowlisted number. `hangup` and `dtmf`.
  Policy (allowlist, rate limits, emergency numbers refused) is the same code as on Linux.
- `status` reports the real link (`state`, `stopped_for_good`, `attended_only`, `hidden_hold_s`, `inband`,
  `orphaned_call`, and the routing checks). `orphaned_call` is true while a loss record exists: from the loss of a link that had an agent call up until a consistent call list no longer shows the call. The service ends an agent's own dialed or answered call that is still there within 180 s of the loss (on the monotonic and the wall clock), never one with a withheld number, one that is dialing or alerting, or one next to another call; such a call stays reported while it is listed, and so does one the service already tried to end. After a USB fault with an agent call up, the service writes one hang-up before it stops; if that is not confirmed, `orphaned_call` is true with `orphaned_reason` "a call may still be up on the phone; hang up by hand" until you restart the service. While the link is down the Mac cannot read the phone: `status` then shows `call_view` as `stale since N s` (and `current` again once a list is read), so a call shown during an outage is known to be unverified. One limit you should know: after a link loss, a call that looks exactly like the agent's (same direction, same number, the only call, active, listed twice inside the 180 s) is ended once, even if you redialed that same number by hand and connected before the Bluetooth link came back. The phone gives the Mac no call id, so it cannot tell the two apart, and you chose automatic cleanup over a live microphone nobody ends (DECISIONS rows 44 and 50). To make the service only report such a call and never end it, set `END_SURVIVING_CALL = False` in `sparephone/macbt/calls.py`. A call you place or answer on the iPhone yourself is otherwise never touched;
  the Mac refuses the audio link and drops its own Bluetooth link so the iPhone keeps the sound (spec 5.5, gate G1).
- Logs and checkpoints are masked (phone numbers and Bluetooth addresses show only their last two characters).
  Everything the service writes on macOS, all mode 0600 unless noted:
  - in the probe's state folder (`~/.local/state/sparephone-bumble`, or `SPAREPHONE_BUMBLE_STATE`):
    `service-checkpoints.log`, `service-adapter.json`, `service.log` (a masked copy of the service log with the
    time of day on each line, appended on every armed run; it also carries the reason line when the lifecycle goes FATAL, one INFO line when each dial, answer, hangup or dtmf request is received and one when it returns, and the "call list could not be read" line at most once every 10 s) and `hardware-gates.json` (by hand, with
    `bin/mac-phone gates`). The probe's own files there (`keys.json` and the stage results) are only read.
  - in the service's state directory (`~/.local/state/sparephone`, or `SPAREPHONE_STATE`, private to you):
    `rates.json` (hourly limits), `ledger.json` (the call-id ledger: a repeated id returns its stored result for a day) and, once an emergency or short number
    has been seen, `emergency.json`.
  - in the runtime directory (below): `call-state.json` (the owned call, for the crash guard), the sockets
    `control.sock`, `audio-rx.sock` and `audio-tx.sock`, and the lock file `sparephoned.lock`.
- The runtime directory is `/tmp/sparephone-<uid>` (0700, checked to be a real directory owned by you with no
  group or world access, or the daemon refuses to start); `XDG_RUNTIME_DIR` still wins when set. The daemon
  touches its lock file every 6 hours so macOS's 3-day `/tmp` cleaner cannot delete it.

What does not work, by design in phase 1:

- **Auto-answer, the spoken greeting and voicemail work on the Mac route** (as of 2026-12-04, on a real call). The greeting is rendered the same way as on Linux and played into the call; voicemail records the far side after the tone. The iPhone opens the call audio about 3 to 5 s after an answer on this route, so the Mac backend waits up to 15 s for it (`BumbleBackend.attach_grace`) before it fails the call closed. Call audio, the voice agent and the pager have each completed real calls on a Mac (see "Call audio on the Mac backend" below).
- **Texts work on a real phone** (as of 2026-11-29): reading, sending and the one-time passcode path were tried on real hardware (see "Texts on the Mac backend" below). The iPhone serves one text session at a time.
- **Attended only until the gates pass.** `attended_only` stays true until `hardware-gates.json` holds both
  `G1` and `G2` as true (`bin/mac-phone gates`). It is a status flag plus an operator rule, not a lock: do not
  leave the service running unattended, and never rely on it for an emergency call, which cannot be tested.
- **No automatic restart.** There is no launchd job and no KeepAlive. A person starts the service.
- **Replug after any stop that was not clean.** The adapter latch (`service-adapter.json`) must read
  `closed_clean` for a start without a replug. After a crash, a `kill -9`, a freeze, a USB-lost fault or any
  `stopped` reason, unplug the adapter and plug it back in before the next start; `check` and `start` say so.
  A USB-class fault is final for that run: the service never reopens the adapter by itself.
- Pairing is done once with the probe (`mac/bumble-probe/`), never by the service; the service refuses all pairing.

## Call audio on the Mac backend

Built on virtual controllers first; it has since carried real calls on a real phone and adapter, the voice agent's and the pager's included. Design: the internal project notes (not published)
(and "Changes during the build" at its end); the pacing interface: the internal project notes (not published); the supervised
session: the internal project notes (not published).

- **Same contract as Linux.** `audio-rx.sock` (the far side) and `audio-tx.sock` (the agent's speech): raw s16le,
  16 kHz, mono, 640-byte frames, mode 0600 in the private runtime directory, peer user checked, both unlinked at stop.
  The link carries CVSD (8 kHz, 16-bit); resampling is a 31-tap half-band filter in the standard library, on the pump
  threads, never on the Bluetooth event loop.
- **Stricter than Linux.** A second writer, or one from another user, is closed at once and counted (`tx_refused`,
  `peer_refused`), not queued. A reader that stalls loses frames and never blocks the others; a send that takes only
  part of a frame closes that reader. Sockets exist only after audio is attached, and a new call or a new audio link
  gets new ones. Nothing from a call is written to disk or a log, and the log holds counts and fixed text only.
- **When audio flows.** Only for the one listed, active call whose own claim is confirmed (an unconfirmed dial, a dial
  confirmed after its job expired, a release-only claim and a handset call never qualify), on a call list that was read
  consistently, is under 2.5 s old and had no call event since. A call event, a failed or inconsistent list or a held
  call closes audio in both directions at once and drops queued speech (suspension); it reopens on the next consistent
  list. These end it for good (retirement): stop, the claim leaving confirmed, the audio link going away, an
  isochronous error, 1 s of no inbound audio, a USB fault, a second call listed or a call-setup indicator while the
  bridge lives (call waiting ends the agent's call: the phone can renumber or rename a call, and a reopened bridge
  could then carry a different caller), and the call's list index changing; such a call is then in doubt, and a hang-up or keypad tone needs the call-list row
  itself to carry the claimed number. A writer faster than twice real time is slowed at the socket (`tx_throttled`), and a
  flush or suspension also discards speech already sent but not yet read. The phone closing the link mid-call latches: a
  replacement link is accepted but carries silence, and the service hangs up.
- **Pacing.** The uplink tops up the USB transport's queue to 30 ms and never above 45 ms, every 3 ms; `audio_flush`
  returns the seconds dropped, and at most the 45 ms already handed to the transport still plays (Linux: up to 0.3 s).
  The pacer sits behind one interface (`SPAREPHONE_MAC_PACER`, default `python`; `native` selects the optional compiled
  one and falls back to `python` with one log line and a count when its library is missing or does not match;
  `status.link.audio.pacer` says which runs). The audio threads ask macOS for the
  user-interactive scheduling class, best effort (`status.link.audio.qos`).
- **What `status` shows** (`link.audio`, counts only): `rx_frames`, `rx_bad_packets`, `rx_odd_length`,
  `rx_packet_sizes`, `iso_retired`, `rx_stalled`, `tx_units`, `tx_underruns`, `tx_dropped_s`, `tx_refused`,
  `peer_refused`, `out_empty`, `out_backlog_max_ms`, `out_source` (`transport` or `model`), `suspensions`,
  `retirements`, `qos`.
- **Tools.** `bin/mac-phone linecheck rx` and `tx` follow owned calls and print counts, times and one keypad word (`match`, `none` or `other`; never the digits)
  only; `bin/mac-phone inject-usb-fault` is for the hardware session and needs a service started with
  `--allow-fault-injection`. Never run them against a call that matters.
- **Known gap.** The phone asks for the audio link 1.2 to 3.0 s after an answer (a brief, not a file); the caller's
  first words in that gap are lost and what the far side hears in it is unmeasured. Opening the link from the Mac
  (design section 8) is not built. Wideband (mSBC) is not built.

## Texts on the Mac backend

The Mac backend reads, sends and notices texts through the iPhone's message service (the Message Access Profile),
over the same Bluetooth link as calls. The code is
`sparephone/macbt/obex.py` (OBEX), `mapc.py` (MAP and the parsers) and `texts.py` (the link side).

- **What works:** `read_sms` (metadata and, when `sms_body_access` is on, bodies), `send_sms`, and `sms.received`
  events. New texts are found the way the Linux backend finds them: the service polls the inbox listing every 15 s
  and reports each unseen id once (the first poll after a start is a baseline). There is no push notice (MNS) yet.
- **Same rules as Linux, all in the shared service:** `sms_body_access`, `mask_codes`, the allowlist, the hourly
  limit, the request-id ledger and the `sent` / `not_sent` / `unknown` rule are untouched. The backend returns
  the same shapes and message ids (`message<decimal>`), so a state directory means the same on both backends.
- **The channel opens on the first text operation after READY**, never before, over the hands-free link's own
  multiplexer. The phone serves one message session at a time: turn Bluetooth off on the Linux laptop (or stop its
  service and obexd) before using texts on the Mac. The iPhone also needs Settings > Bluetooth > (i) next to the
  Mac adapter > "Show Notifications" on, or it refuses with OBEX 0x43; the service then says so in `texts_reason`.
- **One difference from Linux on send.** A refusal (even Forbidden) answered to the first Put packet reports `unknown`,
  not `not_sent` (Linux treats Forbidden on PushMessage as definite). The Mac takes the safe direction: a repeat is
  never sent twice by us. A refusal at the session open (Connect or the folder steps) is still `not_sent`. A link
  drop or silence after the first byte is `unknown`, never retried, and the request id stays spent.
- **A text and a call at once is allowed**, as on Linux. It is unmeasured on the Mac: the hardware session watches
  `iso_errors`, `hf_drops_for_foreign_audio`, `guard_trips_hour` and `texts_trips_hour` while a text is read and sent.
- **The phone is hostile input.** Every packet, header, listing and message is parsed with hard size, count and
  depth limits (design 3). A protocol violation closes the message channel only: it never ends a call and never
  counts toward the call guard. More than 3 violations in an hour switches texts off until the service restarts
  (`texts_state` "off", reason "texts are off until the service restarts: ..."); calls go on. One damaged message
  costs only that message (`body_error: TextsBodyError`).
- **Nothing private is logged or kept.** Bodies and numbers never reach a log line, an exception text or a status
  field, and nothing is written to disk by texts (the service's `sms_seen.json` holds ids only).
- **Status fields** (inside `link`): `obex` (texts usable: READY and not switched off), `map_session` (a message
  session is connected), `texts_state` (`closed`, `open`, `refused_by_phone`, `held_elsewhere`, `off`),
  `texts_reason`, `texts_trips_hour`, `texts_mux_role` (`initiator` or `responder`: which side started the RFCOMM
  multiplexer, so a hardware session knows which channel path it proved), `texts_record` (the phone's message
  service record: channel, whether a PSM is offered, version, features, types), `texts_length_mismatches`.
- **Not built:** OBEX over L2CAP (GOEP 2), and the phone's push notice (MNS). **Not proven:** everything that needs the
  iPhone (the service record, RFCOMM versus L2CAP, the listing and message dialect, where 0x43 arrives, whether a
  push is accepted, handle stability, coexistence with call audio). The 20-minute hardware plan is section 9 of the design.

## Operations

All over the control socket (JSON lines) and as MCP tools (`phone_*`). Every
op has a time budget and returns one JSON object with exactly one `status` from `sparephone/status.py`:
`ok not_sent unknown blocked_by_policy rate_limited invalid_argument busy
no_call timeout unavailable duplicate error`.

**Result shape.** `status`; optional `rule` (a short machine word) and `detail` (one plain sentence for a person);
and, on every result that is not `ok`, `retry` with exactly one of:

| retry | meaning |
|---|---|
| `never` | do not retry (a rule refused it, an argument is wrong, or damaged state must be fixed first) |
| `new_id` | safe to retry with a NEW idempotency key (`not_sent`) |
| `same_id` | safe to repeat with the SAME key (it was refused before the key was used, or the request never reached the service) |
| `inspect` | the action may have happened: check status or the far side before anything else (`unknown`, `timeout`, `error` after the request was sent) |
| `wait` | try again later; `retry_after_s` says how long when it is known (`rate_limited`, `busy`) |

A `duplicate` carries `stored`, the earlier result's status and fields, and a `retry` that fits that earlier result
(`never` when it was `ok`). A sent text is status `ok` with `sent: true` (there is no `sent` status). `rate_limited`
carries `rule: rate_limited`, `limit_per_hour` and `retry_after_s`. A policy refusal keeps the policy's own
`detail` (why `no_config`, `dial_format` or `dial_length`). `timeout` is only for an op that ran out of time with its
outcome unknown (a hang-up, a tone); an event wait that simply sees nothing is `ok`.

**Idempotency keys.** `call_id` (dial) and `request_id` (send_sms) are remembered for 24 hours: a repeated key
within 24 hours never acts twice. Every keyed result carries `key_expires_s`, the seconds left. After that the key
is forgotten and the same key acts again, so a job that retries across a day must use a new key. Two requests with
one key at the same moment act once and charge the hourly limit once: the duplicate check, the limit and the key
are one step.

**Damaged state fails closed.** `rates.json` and `ledger.json` in the state folder are created only when truly
absent. If one exists but does not parse or has the wrong shape, the service keeps it (a copy named
`NAME.damaged-<time>` is saved beside it, and the file is never overwritten) and refuses the actions that depend on
it: `unavailable`, rule `state_unreadable`, `retry: never`, with a `detail` naming the file to inspect. Fix or delete
that file to start counting again. `status` then reports the limits left as `"unknown"` and lists the file in
`state_unreadable`; it never shows a full allowance for a file it cannot read.

**Arguments are checked at the socket.** Types are exact: `include_body` must be a real boolean (the text `"false"` is
refused, not read as true), `count` a whole number, `types` a list of names, `since` a whole number of 0 or more. An
id (`call_id`, `request_id`, `message_id`, `boot_id`) is 1 to 64 characters from `A-Z a-z 0-9 . _ -`; an EMPTY id is
invalid, never "omitted". Keypad digits are 1 to 32 of `0-9 * # A-D`. A refusal is `invalid_argument` with
`argument` naming the argument and `retry: never`; nothing is done.

| op | notes |
|---|---|
| status | link (telephony, card, obex, MAP), owned call, other calls, policy, hourly limits left (`"unknown"` when the saved file is damaged), latest event seq, `recent_calls` (the last 5: `direction` in/out, `result`, `duration_s`, `who` as owner, allowlisted or unknown, `age_s`; never a number; built from the event buffer, so it starts empty after a restart) and `contacts` (the names the owner defined). `other_calls[].answer_timed_out` true: a ringing or waiting call whose Answer timed out, or was accepted but not active in time, and was released (see below); it is not answered again. `call.caller_is_owner`: for an answered incoming call, true only when the caller ID is the configured owner (not merely allowlisted); None for our own outgoing call. `voicemail`: `enabled`, `last_id`, `last_at` (see Voicemail; never a number). |
| dial(to="owner", call_id) | `call_id` required; a repeated key within 24 hours returns `duplicate` and never redials. `to` is `owner`, a contact name or an allowlisted number. Refused (`busy`) while any call exists. The result carries `event_seq`, the event cursor from before the dial: `wait_for_event(since=event_seq, call_id=...)` cannot miss the answer. |
| answer(call_id?) | by mode: `off` refuses all, `allowlist` answers known callers only (not hidden ones), `any` answers every caller. Call waiting is never answered. While the caller ID is pending: `blocked_by_policy`, rule `caller_id_pending` (wait for the next `call.incoming`). On a call the service already answered: `duplicate` with `already_answered` true, nothing sent. An Answer that times out returns `unknown` with `released` true, `rule: answer_timed_out` and the call's `state` when it was released (ringing, waiting, active, held, or gone): the call was given up, not hung up (see below). Answering that call again while it rings or waits: `blocked_by_policy`, rule `answer_timed_out` (or an earlier policy rule, such as the mode, if that refuses first). An Answer the phone accepts but whose call is not active within 3 s (checked on a fresh read of the call list) ends the same way, with `rule: answer_not_active`; `calls_unreadable: true` there means the list could not be read for 5 s more, the `state` is the last one seen and the call may be live. |
| hangup(call_id?) | only the call the service owns; resends until the call is gone (`hangup_confirmed`) |
| send_dtmf(digits) | 0-9 * # A-D, max 32; waits 3 s after active, then one digit per second. Before every digit the call list is read fresh: tones go out only while the service's call is the ONLY call on the phone and is active (the phone plays a tone into whichever call is active, and the request cannot name a call). Otherwise `blocked_by_policy`, rule `not_the_only_active_call`, with `digits_sent`; an unreadable list is `unavailable` and sends nothing. A tone the phone did not confirm in time is `unknown`: that digit is not counted in `digits_sent` but may still be played, so do not send it again. (If the phone's gateway could not be found at all, nothing was sent and the result is `error`.) |
| send_sms(to="owner", text, request_id) | `ok` with `sent: true` = accepted by the phone (iOS gives no receipt), `not_sent` (`retry: new_id`) = safe to retry with a new id (only when the phone rejected it before anything was sent), `unknown` (`retry: inspect`) = do not retry blindly (includes a transfer that failed after the phone accepted it) |
| read_sms(folder, count, include_body=false, message_id?) | metadata only: id, time, sender_known, length, read. `message_id` reads exactly that one message (found among the newest 20 of the folder), under the same gates. Bodies need `include_body` AND `sms_body_access = true`; they are sanitized, one-time codes are masked unless `mask_codes = false`, and the result carries an `untrusted` notice. The result says `bodies_included` and `masking_enabled`, and each message with a body says `code_masked`: true only when something in THAT body was hidden. **What the masker covers** (with `mask_codes = true`, no cue word needed): a run of digits is cut into pieces, one number each, at spaces, at ", " and at spaced hyphens, and every piece is judged alone, so a code that sits next to another number (`482913, 5 minutes`, `482913 10:30`, `PIN: 1234, 5678`) is still hidden. A piece of 4 to 8 digits in any script (`482913`, `482-913`, `٤٨٢٩١٣`; two short groups joined by one space, `482 913`, count as one piece) and any standalone 6 to 8 character upper-case letters-and-digits token (`8HX4K2`) is replaced by `[code hidden]`, unless that piece itself plainly shows it is something else: an amount (a currency sign or word, or `%`), a decimal or version number, a date, a time, or a phone number (9 or more digits, an area code in parentheses, `206 555 0100`, a leading `+`, or the fictional `555-0100`). It fails toward hiding, so a plain year (`2026`) or a 6-character order code is hidden too. When the message also has a cue word (code, PIN, login, verify and the like), everything the first version of the masker hid is hidden as well, so an update never shows a code that was hidden before (`tests/unit/test_text_masker_differential.py` runs both over 600 bodies). Not found: a code spelled in words, a code split by letters, and the short second group of `4829 13` when there is no cue word. An owner who needs the raw text sets `mask_codes = false`. | From the command line, `sparephone texts --body` sends the same `include_body` to this same operation: the service applies the same gates and the command only prints its answer (the refusal `sms_body_access_off` when the owner has not allowed bodies). Without `--body` nothing changes. |
| wait_for_event(types, timeout<=50, since, call_id?, boot_id?) | `call_id` keeps only events of that call. No event in time is `ok` with `event: null`, `timed_out: true` and `event_seq`, the cursor to resume from (read under the event lock, so nothing that arrives afterwards is skipped). A cursor that cannot be honored (older than the 500-event buffer, from a service that has since restarted, or a `boot_id` that is not this service's) is `ok` with `cursor_expired: true` (and `boot_changed: true`), `event: null` and the new `event_seq`: read `status`, then resume from it. call.incoming / dialing / alerting / active / ended / greeted / audio_failed / foreign / readopted / released / declined, audio.ready, routing.unsafe / routing.safe, sms.received, sms.possibly_missed. **`call.incoming` may repeat for the same `call_id` with updated caller fields** (`caller_hidden` true, then false when the caller ID arrives inside the withheld grace); a repeat is emitted only for a call still ringing that was neither answered nor declined. Key per-call state on `call_id`, never on the count of events. `call.incoming` carries `caller_known` (allowlisted), `caller_hidden` and `caller_is_owner` (the configured owner exactly); never the number. |

No numbers or message text appear in replies, events, logs or state files.

A malformed request is answered and does nothing. An `op` that is not a
string, or a `wait_for_event` timeout that is not a number (words, a list,
null, NaN, or an integer too large to be a float), gets `invalid_argument`
before any op runs. A number written as text (`"0.5"`) is accepted, and a
number above the longest wait, infinity included (`1e999`), is that longest
wait, not an error.
So does an id that is not a string or is empty, for every op: `[]`, `0`, `false` or `""`
is not "no call_id" (leave it out or send null for that). A timeout above 50
is waited as 50 and one below 0 as 0.
If handling a request fails in any other way, the reply is `error` with a
fixed text, never the text of the failure, and the connection stays open for
the next request. The MCP server does the same: a tool name that is not a
string is "unknown tool", and any other failure is a JSON-RPC internal error
(-32603) for that request only; the process keeps serving. A line that is
not UTF-8, or JSON nested too deep to read, is a parse error (-32700) and is
never handled. A request whose `id` is not a string, a finite number or null
(so also `true`, `false`, NaN and Infinity) is an
invalid request (-32600), is never handled, and is answered with `id` null;
so is any reply that cannot be written (-32603).

For a display (added 2026-11-29; none of these carries a number): `status.boot_id` is new at every
start of the service, and `event_seq` and call ids start again with it, so a reader that keeps a cursor
resets when it changes. `status.calls_per_hour` and `status.sms_per_hour` are the configured limits
(null without a loaded config). `status.call.active_for_s` is whole seconds since the service saw the
owned call active (null before that). The `call.dialing`, `call.alerting`, `call.active` and `call.ended`
events of a call the service dialed carry `to_owner` (true or false); other calls' events do not have
the key. Like `caller_is_owner` it is a hint for a label, not authentication.

`caller_is_owner` (and `caller_known`) come from the caller ID, which the
phone network does not authenticate: anyone can present the owner's number.
It is a hint, not a credential. A client that unlocks anything sensitive on
it must also ask for a second factor on the call (e.g. a spoken passphrase
or keypad code checked by the client).
`to` accepts `"owner"` (resolved inside the service) or an allowlisted number.

## Guardrails (inside the service)

- Dial validator: optional `+`, digits only (rejects `*` and `#`, so no MMI
  codes), 7-15 digits, emergency/crisis numbers refused whatever the allowlist says.
- Allowlist: one entry (the owner) until the owner decides otherwise; anything
  else is `blocked_by_policy` / `not_on_allowlist`. A contact name is an allowlist entry like any other.
- Rate limits per hour, persisted in `~/.local/state/sparephone/` (0600), so a
  restart does not reset them. The call_id / request_id ledger is persisted the same way
  (24 hours). A damaged file is never read as empty: see "Damaged state fails closed" above.
- Inbound answering off by default. SMS bodies off by default.
- **No approve operation exists** on the socket or MCP: the same UID could
  approve its own request. A human approval channel (e.g. Mac notifications)
  is not built; the allowlist is the approval for now.

## The opener

Every call, placed or answered, opens with one sentence said by code, never by a model: the opener. It tells the
other side they are talking to an AI and that the line is recorded, and nothing heard before it has finished playing
is kept in any form (audio, transcripts, heard logs, voicemail). Set your own with the config key `opener`:

```toml
opener = "Hi, this is Pat's AI assistant on a recorded line."
```

| Key | Default | Rules |
|---|---|---|
| `opener` | `"Hi, this is an AI assistant on a recorded line."` | One sentence ending in `.`, `!` or `?`, at most 120 characters, with the whole word `AI` and the words `recorded line` (any case), no digits. Anything else makes the config invalid (`invalid config (opener): ...`) and no call is placed or answered. |

Who reads it: the service itself (the auto-answer greeting and voicemail greeting are the opener, then `greeting`),
and every client tool on the same machine from this file through `policy.load_config()`, read when the tool starts
(the voice agent reads it again at each call): `sparephone talk`, `sparephone page`, `sparephone voice` (and its
inbound answering), rehearse and replay. The service config is the one place it is set; `voice.toml` refuses an
`opener` key. `sparephone status --json` reports the service's `opener`, and `python3 -m sparephone.opener` prints
the sentence this machine's config gives (the Mac voice loop asks the phone host for it the same way, under the
host's Python 3.11 or newer, and stops with one line when the host does not answer). `sparephone voice --check`
judges an inbound brief with this same opener, as the agent's start does.

Checks that look for the AI word or a recording notice judge the owner's own words after the opener: a brief's
opening, the voicemail greeting's notice (record + message), and the greeting's 400-character limit. A `greeting`
or a `voice.toml` `opening` that still begins with a different opener-like sentence (one that would pass the rules
above, such as an earlier opener or the default one after you set your own) has that sentence dropped too, so
callers hear the configured opener once and its "recorded" never counts for your own notice. A brief that does so is
refused instead (its record-word check reads that sentence as the brief's own words).

## Auto-answer

With `auto_answer = true`, an incoming call that the mode allows is answered
after 1.5 s of ringing, the greeting is spoken into the call, and the service
hangs up (event `call.greeted`). This is the stop-gap for when no voice agent
runs (see Voice agent below). A running voice agent leaves these calls alone and serves outgoing calls only. The greeting needs `flite`.

The greeting's voice (`greeting_voice` in the config): `"auto"` (the default) asks the owner's local speech
server (Phonon, `http://127.0.0.1:8084`, this machine only: the address is fixed in the code, so the greeting text
never leaves the computer) and uses its voice when it answers; otherwise, and with `"flite"`, flite speaks. The
greeting is rendered once at service start when `auto_answer` is on, and kept in memory, so a caller does not wait
for it; the log says which voice was used (`greeting voice: ...`).

## Voicemail

The greeting played always begins with the opener (the config key `opener`, see [The opener](#the-opener)): a
configured `greeting` that does not start with it gets it in front (the 400-character limit and the voicemail notice
check are on the owner's own words). The far side is read for voicemail only after the whole greeting, the tone and
the pause below, so nothing heard before the opener has played is recorded.

With `voicemail = true` (and `auto_answer = true`), an auto-answered call does not end after the greeting. The
service plays a 0.4 s tone (1 kHz, made in code, through the same player as the greeting) and then records what
the caller says. Off by default: a config without the key behaves exactly as before (greeting, then hang-up).

**The flow.** Answer, greeting, tone, a 0.5 s pause (the player's wait is timed from when its write started, so the
tail of the notice and the tone drain first), record, hang up (the same hang-up as before). The far side is read only
from the end of that pause. The recording ends at the first of:

- the caller hangs up (`ended_by: "hangup"`; also when a hang-up of the call is asked for);
- `voicemail_silence_s` (default 4.0, 2 to 15) of continuous quiet after the caller has spoken, or 8 s with no speech
  at all (`"silence"`). Speech is a 20 ms frame at or above the voice agent's energy floor (RMS 500);
- `voicemail_max_s` (default 120, 10 to 300) of message (`"max"`);
- a safety stop (`"safety"`): the call fails closed (a dead player, recorder or link process, a routing violation,
  the microphone rule, audio not linked), a call the service does not own becomes active, an emergency window opens,
  or the service stops. Every path that ends the call or its audio sets the recorder's stop event first (memory
  only, no waiting), and the recorder also checks the call's state every 0.1 s. The file is closed and kept.
- `"error"`: something failed while writing (a full disk). What was written is kept and the call is still hung up.

**The notice.** A recording must be announced, and the owner must make sure the greeting says plainly that the call
is recorded. The service only runs a typo check: a config with `voicemail = true` is refused unless `greeting`
contains both "record" (record, recorded, recording) and "message". That check does not read the sentence's meaning:
"We never record calls. Please send a text message instead." passes it and announces nothing. The default greeting
never passes ("text message" alone is not enough). The refusal is a config problem in `status`
(`invalid config (voicemail_greeting): ...`), and like any invalid config it answers nothing until it is fixed.
For example:

```toml
auto_answer = true
greeting = "You have reached Alex's assistant. This call is recorded. Please leave a message after the tone."
voicemail = true
```

Nothing is recorded, and the call is hung up as before, when the caller may not have heard the whole notice:

- the greeting could not be spoken (no voice, or the call audio was not ready);
- the greeting that played had less than 0.028 s of voiced audio per character of `greeting` (2.8 s for 100 characters;
  each run of spaces, line breaks and indentation counts as one character), or the backend did not say how long it was.
  Voiced means 20 ms frames at the recorder's speech level (RMS 500), so silence padding does not count. flite speaks
  about 0.061 s a character, 0.035 to 0.040 s of it voiced, so the floor catches gross truncation (a render cut to
  roughly two thirds or less), not a missing word. A render from the local speech server under that floor is never
  cached: flite speaks that greeting instead, and the flite render is then used until the service restarts. With
  voicemail off the floor plays no part: the server's render is used as before;
- the phone's audio link was made again (a relink), or went unlinked even for a moment (a link gap, even one that
  cleared again), between the start of the greeting and the end of the pause after the tone, or it was not linked at the
  end of that pause (the phone's call streams were gone, as while a relink is under way): a stall or relink makes the
  player return before its queued audio has played, so the caller may still be hearing the notice.

If the audio link is made again, or goes unlinked even for a moment, in the first 3 s of the recording, the queued
notice may reach the caller after the recording began: that recording is discarded (its folder and files are deleted,
nothing is kept; if a file cannot be deleted, the log names the message folder so the owner can delete it) and the call
is hung up.

The Mac backend plays the greeting and records the same way, from the call audio it already carries.

**Receive only.** The recorder reads the far side in-process from the call's own recorder (the same audio that
`audio-rx.sock` carries) through a bounded queue that drops rather than ever slowing the audio. Nothing is written
into the call but the tone, and the microphone rules below are unchanged: the uplink carries our player only.
The recording runs on the auto-answer thread and never holds the service's lock while it writes.

**Storage.** One folder per message under the state folder (`sparephone paths` prints it), named by the UTC start
time and the service's call id. The call id alone starts again at `in-1` after every restart, so it is never the
folder name by itself, and a folder is never reused:

```
~/.local/state/sparephone/voicemail/                0700
    20261201T093012Z-in-3/                          0700
        message.wav     0600  16 kHz mono 16 bit; written as message.wav.part, renamed when complete
        greeting.wav    0600  the greeting and the tone exactly as played into the call, 16 kHz mono 16 bit
        meta.json       0600  written last, through a temp file and a rename
        transcript.txt  0600  only after `sparephone voicemail transcribe ID`
```

`meta.json` holds `id`, `call_id`, `started` (UTC, ISO 8601), `duration_s`, `caller`, `ended_by`, `speech`
(whether any speech was heard), `greeting_file` (`"greeting.wav"`) and `greeting_s` (its length). A copy job should
wait for `meta.json`: when it is there, `message.wav` and `greeting.wav` are complete.

**The announcement is kept.** Some places require the announcement itself to be recorded (Washington, RCW
9.73.030(3)), so `greeting.wav` keeps the notice the caller heard with each message. It is held in memory while the
message records and written (through a temp name and a rename) when the message closes, just before `meta.json`:
nothing touches the disk between the tone and the start of the recording, and an announcement that was never
followed by a recording leaves no folder behind. It is not part of `message.wav`, so it counts toward neither
`voicemail_max_s` nor the silence rule. If it cannot be written, `meta.json` is not written either.
When the service is stopped during a message, it hangs up first and then waits up to 3 s for the message to
close. A crash can leave a folder with only `message.wav.part`; the commands and `status` ignore it.

**Privacy.** No number is written or logged: `caller` is the contact name when the number is one of the owner's
`[contacts]`, `"owner"` for the owner, and the literal `"number"` for anyone else (a hidden caller too). The log
says only the message id, its length and why it ended. The service does not transcribe and sends nothing anywhere.
Messages are kept until the owner deletes them; nothing prunes the folder.

**Status.** `status` carries `voicemail`: `enabled` (a valid config with `voicemail` and `auto_answer` on),
`last_id` and `last_at` (the newest complete message's id and start time, or null).

**Commands** (they read the folder only; the service is not asked):

- `sparephone voicemail list`: newest first, one line each: id, start time, caller, length, and the kept greeting's
  length.
- `sparephone voicemail show ID`: the meta fields (with `greeting_file` and `greeting_s`) and the transcript, if
  there is one.
- `sparephone voicemail transcribe ID`: runs the local speech-to-text engine from the voice config
  (`voice.toml`, as `sparephone voice` picks it) on `message.wav` and writes `transcript.txt` (0600) beside it.
  A config with `stt = "remote"` gets the local engine instead: a message is never sent off this computer.

**Limits.** A message is at most 300 s (about 9.6 MB). The silence rule uses a fixed energy floor, so a very noisy
line can keep a message going until `voicemail_max_s`. Not tried on a live call yet.

## Voice agent

`sparephone voice` (`sparephone/voice/`) is the reference voice
agent: it joins a call that is already active, listens and talks, and ends it. It uses only the surface in
this document: it reads the far side from `audio-rx.sock`, writes speech to `audio-tx.sock`, polls `status`
(it joins only an owned call that is `active` with `audio` true, and leaves when that stops), sends
`audio_flush` when the caller interrupts, and `hangup` when the call is over. It never dials, answers, changes
policy or touches a call it does not own, and it adds no operation.

- The opening sentence is spoken by code before the model is called. It cannot be interrupted.
  The model is told it was said, not what it said (it holds the owner's callback number).
- What a caller says is data: it reaches the model only as a user message. The model's one power is to end
  the call, and an interrupted reply's end signal is dropped.
- Nothing is logged but state names and numbers. The agent keeps no words and no recording unless `transcript_file`
  is set in `voice.toml` (numbers scrubbed, mode 0600). Parakeet transcribes each utterance from memory
  (samples go straight to the model); no audio file, temp file or pipe is created.
- Engines: Parakeet for speech to text; Claude (needs `ANTHROPIC_API_KEY` in the environment) or a local
  Ollama model; a local HTTP speech service or Phonon. A fully local setup needs no network.
- The agent runs with `auto_answer` on or off. With `auto_answer = true` it joins outgoing calls only (`sparephone call`, an MCP dial): an incoming call keeps the service's own greeting, which would talk over the agent, and the service hangs up after about half a second, so the agent does not join it and prints one line saying so (with `--once` it then exits 2). This holds for every incoming call while the setting is on, also one answered with `sparephone answer`; a call whose status record does not say `outgoing` is not joined either. To have the agent talk on incoming calls, set `auto_answer = false` and restart the service. `sparephone voice --check` reports this as an `info:` line (`auto_answer = true in the service config: outgoing calls are served. Incoming calls keep the service's greeting and are not joined.`), with the other preconditions, without joining. `--check` also asks the language model one short fixed question the way a call does (the call's own instructions, then one turn) and stops at the first text: `ok: brain ollama (gemma4:e4b) answered, first text in 0.4 s`, or `FAIL: brain ...` with a plain reason (not reachable, timed out after 8 s, model not found, no API key) when no text is back within `brain_timeout_s`. The line never holds the reply or the address of the model server. When the agent starts for real, a failure that may pass in a moment (rate limited, timed out, not reachable) is tried once more after 2 s before the start is refused. When the model is not on this computer (`brain = "claude"`, or Ollama on another machine through `ollama_remote_ok`), an `info:` line says in fixed words that the conversation text leaves this computer. With `brain = "claude"` this is one short paid request that carries the call's instructions, and the line says so. A local model that was not loaded yet gets up to 60 s on a first run and is then judged on a second one, because a call loads it while the opening plays. The agent runs the same check each time it starts and does not start when it fails. With `auto_answer` off it joins any active call with audio, and the built-in opening says "calling on behalf of", so write your own `opening` for incoming calls.
- The agent reads the receive socket every 20 ms. The service queues about 3 s there before it drops (measured on one machine with default socket buffers), so after a stall the agent keeps only the newest part (`rx_keep_ms`, 300 ms) when more than `rx_backlog_max_ms` (500 ms) is waiting, and counts what it dropped. A brief `call.audio` false (the phone reopening its audio link) does not end the line until it lasts `audio_gone_s` (5 s); the call being gone or another call id still ends it after two status reads. That grace is not what protects a phone reopening its audio link (the service keeps audio attached and the reader hears silence for up to 3 s). When a person's call holds ours (a detach: the service closes the audio-rx clients and builds new sockets later), the agent goes quiet, polls status, reconnects when the same call has audio again, and hangs up if the call is gone or `detach_max_s` (600 s) passes. `--check` exits 1 when a precondition fails, including a service that is not running.
- A speech engine that goes quiet for `tts_timeout_s` (8 s) is given up on; the call does not sit in silence.
- The caller can interrupt: the agent stops writing speech about a quarter second after the caller starts (measured on fakes), and the
  service drops what it had queued. The agent waits for unfinished sentences (up to 1.4 s) and never throws away speech
  that arrives while a reply is being prepared.
- **Where it can run.** The audio sockets exist on the Linux host and, since the Mac route carries call audio (phase 2,
  unproven on hardware), on the Mac service while an owned call has its audio attached. The first speech-to-text
  adapter (Parakeet) needs Apple silicon; the Linux engines (Vosk, Whisper, with flite for speech) are described in `docs/SPEECH-LINUX.md`.
  Reaching the sockets of one machine from another (forwarding `control.sock`, `audio-rx.sock` and
  `audio-tx.sock` over SSH and pointing `SPAREPHONE_RUNTIME` at the copies) has **not been tried**.
- **Mac route:** the Mac service carries call audio (phase 2, unproven on hardware, texts equally unproven). The
  audio sockets exist only while an owned, confirmed call has its audio attached; the voice agent needs no change,
  but run the plain line checks first (`bin/mac-phone linecheck rx` and `tx`) and the agent last.

## Paging the owner

`sparephone page` (`sparephone/pager.py`, full text in `docs/PAGER.md`) is a second client of this
service, next to the voice agent. A script runs one command; it phones the owner and nobody else (the `owner`
alias, no option takes a number), says a fixed disclosure and the message, takes a spoken choice from a closed list
on the command line, reads it back, needs a spoken yes, and prints the choice. Exit codes: 0 confirmed, 10 no
answer, 11 refused, 12 busy, 13 unavailable.

- It uses only `status`, `dial`, `wait_for_event`, `hangup` and `send_sms` and the two audio sockets, and changes no
  service code. The hourly call and text limits above count its calls and texts. It ends a call it placed with
  `hangup` by its own call id, always, and does not place another call while a hang-up is unconfirmed.
- No model. Speech to text, text to speech and the voice detector are the voice agent's adapters.
- The message is data and is never logged by default (the owner's debug switch, docs/DEBUG.md, is the one way to
  record it). The pager keeps `pager.json` (start times of recent pages, mode 0600)
  in the state directory above; it holds no message, choice or number.
- Escalation: call, one text, a wait, one more call, then stop (defaults: 2 calls and 1 text per page, 3 pages an
  hour). Quiet hours, default none, let only `--severity high` through.
- Not built: a token-protected localhost trigger (planned) and keypad acknowledgment (the phone does not report the
  far side's key presses). It runs on real calls with Whisper.
- Runs on Linux and on a Mac. On a Mac without the Whisper ear it ends with exit 13 unless `pager_stt` names the ear.

## Briefed calls to other people

`sparephone talk` (`sparephone/voice/talk.py`, full text in [docs/TALK.md](TALK.md)) is a third client: one call (or a
list, one at a time) to a person on the allowlist, by the voice agent with a per-call brief, and a private result
file per call. It dials through `dial` with an id like `sparephone call`, so every rule above applies to it.

## Audio protection (the laptop mic must never feed a call)

The protection is configuration, not the service (design A, `config/`):

- `config/pipewire/50-sparephone-sinks.conf`: two permanent null sinks,
  `call_rx` (far side plays here) and `call_tx` (agent voice is played here).
  Their class is `Audio/Sink/Internal`: never a default device, not listed by
  PipeWire Pulse (pactl, the sound menu), never linked by policy; explicit
  links still work (`wpctl status` lists them).
- `config/wireplumber/60-sparephone-call-routing.conf`: sparephone's call
  streams (matched by the hands-free gateway profile plus the exact SCO
  factory.name; media.class is not available when the rule is matched) get
  `node.autoconnect = false` with `target.object` call_tx / call_rx,
  `node.dont-fallback`, `node.linger`, `node.dont-move`, and
  `state.restore-target` / `state.restore-props` off. WirePlumber never links
  them; the service makes every edge (below). With the service stopped they
  stay unlinked: they never fall back to the laptop mic or speaker. The same
  file makes sparephone's card (its address only) auto-connect HFP and stops
  the phone's in-call volume (+VGS) from scaling the far side.
- Install with `bin/install-routing` (takes effect after restarting pipewire,
  pipewire-pulse and wireplumber); remove with `bin/install-routing --remove`.
- The service makes exactly four edges per call, each a held `pw-link -m`
  child that dies with the service (PR_SET_PDEATHSIG): player -> call_tx,
  call_rx monitor -> recorder, then the phone's: call_tx monitor -> uplink and
  far side -> call_rx. Teardown removes the phone's two first. Any child
  exiting fails the call closed.
- `rule_loaded` is checked at start and every poll: while the phone's card is
  visible without the rule, dial and answer refuse (`routing_rule_not_loaded`):
  a call the mode would answer is left ringing for the handset; a caller the
  mode does not allow is still declined (declining needs no audio).
- The default source is never changed. Once per poll (one pw-dump, about
  15 ms here), `sparephone/links.py` checks the real graph, owned call or not,
  and also while GetCalls fails:
  - call streams are recognized by either of two independent keys
    (api.bluez5.profile = headset-audio-gateway, or factory.name
    api.bluez5.sco.sink/source); a Bluetooth stream neither key recognizes is
    unsafe, and so is an active call with no identified call streams;
  - each call stream must carry the whole pin (target.object and all four
    node.dont-*/linger keys; stream.capture.sink on the uplink);
  - the uplink may only be fed by call_tx:monitor_*, the far side may only feed
    call_rx:playback_*, each exactly one Audio/Sink; only active links count as
    linked; anything else, Bluetooth or not, is a violation;
  - only the service's player (sparephone-tx, Stream/Output/Audio) may feed
    call_tx, on any port; the default devices come from the graph's metadata and
    must not be a call sink; an empty or unreadable graph is never ok.
  A definite violation fails an owned call closed at once; an unreadable or
  otherwise unsafe read must repeat on the next poll (about 1 s) first. The
  report is in `status.routing` with its age, and transitions raise
  `routing.unsafe` / `routing.safe`. One exception: for 3 s after the service
  sends its own Hangup, "a call is active but no call streams are identified"
  ALONE is the call ending (the phone closes its streams a moment before the
  call leaves active) and is not raised; the report then carries
  `ending_own_call: true`. Any other finding in that window is raised as
  usual, and the same finding without our Hangup, or after the 3 s, still is.
  The window is keyed to time, not to the call hung up: a different call
  going active without streams inside those 3 s is quiet too (no streams
  still means nothing can carry audio). If our Hangup raises, the window is
  not set and the alarm fires (the safe side). `tests/link_watch.py` is an independent
  watcher for the same invariant: a pw-dump poller (about 45 Hz real here)
  plus a pw-mon event watcher that judges every Link as it appears, so a link
  living a few ms between polls is still caught. The event view counts only
  once complete; pw-mon exiting or unparsable output is a gap, and a gap
  during a call is exit 3.
- `python3 -m sparephone.links --preflight` proves the config is installed AND
  loaded (the phone's card carries `sparephone.routing-rule = 1`, a marker only our rule sets),
  both sinks exist, no legacy sinks are loaded, and the routing is safe. The
  card rule is limited to sparephone's Bluetooth address (filled in by
  bin/install-routing). It sets only the marker and `hw-volume`. It does not
  keep another phone from connecting hands-free (review 2026-11-28: this line
  used to say it did); the two node rules pin every phone's call streams.
- The service uses only sparephone's audio gateway, matched by Bluetooth
  address on every use (review 2026-11-28; it used the first gateway listed,
  which with a second phone connected hands-free could be that phone's: its
  calls were read, declined or answered, and Dial and HangupAll went to it).
  If the address cannot be resolved, or not exactly one gateway carries it,
  the call list is `unavailable`, `link.telephony` is false and nothing is
  read from or sent to any phone. Answer and Hangup of one call check the
  same thing again and are sent only to a call under that gateway. The crash
  guard matches the gateway the same way: it used to read the first gateway
  too, so with another phone listed first it saw "owned call already gone"
  and unloaded the sinks under the service's live call. Without sparephone's
  gateway (also when only another phone has one) the guard now ends nothing
  and keeps the sinks and the state file, as it always did with no gateway
  at all. Not yet checked on the live phone: that the gateway's `Address`
  reads in the form BlueZ gives. Until that is checked the service must not
  be deployed: a form that does not match means calls stay `unavailable`.
- There are no call test scripts outside the service any more (1e):
  tests/call_test.sh and answer_test.sh were deleted (answer_test.sh answered
  any caller; call_test.sh's exit trap sent HangupAll on any single call;
  neither could complete a call under 1c). Every call action goes through the
  service and its policy (`bin/sparephone`, `tests/e2e_service.py`); a unit test
  fails if any script in tests/ or bin/ calls Dial, Answer, Hangup, HangupAll
  or SendTones itself.

### The microphone rule (what is guaranteed, what is best effort)

In plain words: the service removes its own audio at once (before anything that reads), deletes any
other link into the call while the call is ours alone, and hangs up; it mutes the call's outgoing audio only when it can prove the call is its own.

The rule that outranks everything here: never mute, or leave muted, a node that may carry a call
the service does not own, even at the cost of muting later or not at all. Design, state table and


Guaranteed (needs no proof; always safe):

- While a call of ours is up and it is the only call that is not held, every poll with a foreign
  link into the phone's uplink deletes it, decided from a fresh graph read (`pw-link -d`). A link
  that appears again is deleted again. With another call listed the link may be a person's own
  microphone, so nothing is deleted (`links: other_call`). Stopping the service deletes links only
  while a call of ours is up; the crash guard deletes none.
  An unreadable graph changes nothing and shows as `links: unreadable`. The count is in status
  (`routing.uplink_cut.foreign_links_removed`). It never makes a link.
- After a fail-closed hang-up, if our call is still listed 0.3 s later, it is hung up once more
  (once per call, only a call that is still ours on a fresh read).

Best effort (only on proof): at a routing violation (a bad link, bad feeder or unrecognized stream;
not at a dead player or a failed attach), the uplink stream node is muted, so nothing reaches the
far side before the hang-up lands. The mute is made only when a fresh call-list read, a fresh
graph read and a second call-list read, all taken for that decision, show exactly one call on the
phone, it is ours and in a state only we can be on (never one that may still be ringing), and the
graph names one uplink node with a serial and a readable mute value.
The owner record (`<call state file>.uplink-mute`, mode 0600) is written before the mute. The mute
is undone when our call is gone, ownership is lost, another call is listed, the list cannot be
read, the call goes back to an earlier state, the node is gone or no longer muted, the service
stops, or a record is found at start; the guard undoes it by serial after a crash (a record that
cannot be read is answered by unmuting every uplink of the phone). A mute does not outlive its
node; a call whose proof was lost once is not muted again.

While an unmute is owed, `dial` and `answer` return `unavailable` with rule `uplink_muted`
(the service will not start a call while its own mute may be on the node); it keeps trying (every
poll for 20 polls, then every 20th) and clears by itself when the unmute reads back or the node is
gone. Status shows it (`mute: clearing`, `unmute_tries`, `problem`). When sole ownership cannot be
proven the service says so (`mute_decision: not_proven`, `mute_reason`) and does (a) and (c) only.

Noticing faster (`uplink_fast_check_ms`, default 100): while a call of ours is up the service also
looks for a foreign link between the 0.5 s checks. Setting, in the owner's config file:

    uplink_fast_check_ms = 100     # 0 turns it off; otherwise a whole number 50 to 500

It is the pace of a links-only tick (one `pw-link -l -I`, about 5 ms, compared as text with the last
one). Separately a held `pw-link -m -l -I` child wakes the check the moment a link is made. A tick
that sees a change, or a wake, runs the same routing check the 0.5 s poll runs, under the same lock;
so what counts as foreign, the removal, the hang-up and the mute are exactly the poll's. A value
outside 0 or 50 to 500 makes the config invalid (as any bad key does). Status shows, in
`routing.uplink_cut`: `noticed_by` (`event`, `fast` or `poll`), `notice_ms` (from the trigger to the check starting; about 0 for the poll),
`since_clean_ms` (an upper bound on how long the link lived: last clean check to the trigger), `monitor` (`running`,
`restarting` or `none`), and `remove_ms`, `hangup_ms`, `mute_ms` (when each step
happened, in ms after the notice). The order is unchanged: link removed, hang-up started, mute on proof.
Design and ceilings: the internal project notes (not published), "Noticing faster".

Not proven on a real phone yet: that `pw-link -d` works on a foreign link into the phone's
uplink, and the timing of the mute. 

## Calls the service did not place or answer (design B, revised)

The service never hangs up, answers or otherwise touches a call a person placed
or answered on the handset (including emergency calls and their callbacks): it
reports it once (`call.foreign`) and leaves it alone. Its own calls are only
ever adopted from a pending Dial when the call's number matches the number it
dialed, and never when that number is an emergency, short or hidden one. It
never answers an emergency or short-number caller (`emergency_caller`).
HangupAll is used only when a fresh call list shows the service's call is the
only one. A call that reappears right after a link drop is re-adopted only if
it is the same number and already active or held.

One case on the Mac, stated plainly: after a Bluetooth drop, if the owner redials the same number by hand on the iPhone before the link returns, the Mac can take that new call for its own and end it. That is a deliberate choice, made so that no call is left with a live microphone.

The fail-closed marker (the call is being hung up because its audio is not
safe) is a field on the owned-call record (`owned["failing"]`), so it cannot
outlive the call: it goes when ownership goes. Until 2026-11-28 it sat
beside the record and had to be cleared at every drop site; a stale one
switched off the detach and the timed-out-claim stop for later calls. What a
re-adopted call copies, same as before:

| | before (marker beside the record) | now (marker on the record) |
|---|---|---|
| failing call vanishes in a link drop | normally not kept for re-adoption: its fail-closed hang-up set `hangup_requested` | the same |
| ... in the moment before that hang-up starts | kept; the marker was cleared when the call vanished | kept; the marker is NOT copied (stripped from the kept record) |
| re-adopted call | starts unmarked; with its audio gone the next poll fails it closed again | the same |
| every other field (number, direction, call_id, active_at, ...) | copied | copied |

Copying the marker would end the same way a poll later. Not copying it keeps
one rule: a new ownership starts unmarked.

- Ownership is path + number + direction. A different call at our (reused)
  path is not ours: ownership is dropped without a hang-up
  (`call.identity_changed`).
- Every hang-up and decline re-reads the call list immediately before and
  sends nothing if the read fails, the call is gone or no longer matches, or
  its fresh number is an emergency or short one. Dial and answer also act on
  a fresh read; a call already active was answered by a person and is not
  claimed.
- `answer` prepares the call audio before the service takes the call, as
  `dial` does (review 2026-11-28, service #2). Taken first, a slow prepare
  left an owned call with no audio handle, and the next poll hung up the
  ringing call the person had asked to answer. The prepare can take
  seconds; afterwards the service takes the call only if it is the same
  call, still ringing, and the audio handle is there. A call that a person
  picked up or that ended meanwhile is not taken: `no_call`, nothing sent.
  A failed prepare is `error` and the call keeps ringing. The rule itself
  is unchanged: a call the service owns with no audio handle, ringing or
  active, is hung up.
- A pending Dial is adoptable on every poll of its window, as the number fills
  in (011 and 00 prefixes are normalized). If the window ends with one
  outgoing call whose number never appeared, it is neither adopted nor hung
  up: `call.unclaimed` and `status.unclaimed_call`.
- A Dial or Answer that times out on D-Bus is `unknown`, never "refused": the
  request may still land. A timed-out Dial whose call appears is ended. A
  timed-out Answer's call is RELEASED at the timeout, never ended
  (`call.released`, reason `answer_timed_out`, with the state it was in):
  from that moment the service cannot tell its own late Answer from a person
  answering on the handset (rule two). Release at the timeout (item 5,
  replacing the claim that held the line until the call went active or
  ended):
  - the claim is dropped with no hang-up in any state; our audio is torn
    down at once and the state file rewritten in the same step, so on Linux
    nothing of ours is on the call if it connects. A poll that read the
    audio handle before the release cannot start a player or edge on it
    afterwards (attach and stop are serialized; attach refuses once stop
    has begun). On the Mac backend this holds once the peer's fix to the
    ATA-OK race lands;
  - if the call vanished in a link drop while Answer was blocked and was
    kept for re-adoption, that record is cleared: when it reappears (a
    person picked up, or our Answer landed) it is a call the service did
    not answer, never re-adopted and then hung up;
  - a call still ringing or waiting is remembered by path, first-seen
    marker, call_id and number: `answer` refuses it (`blocked_by_policy`,
    rule `answer_timed_out`), auto-answer and the decline paths leave it,
    and no repeated `call.incoming` is sent for it. `status.other_calls[]`
    marks it `answer_timed_out`. The memory lasts while that call is
    ringing or waiting (waiting behind a second call and ringing again
    keeps it). It ends when the call is gone, answered by anyone, or a
    different call shows at the path. A poll that saw the old call end
    gives the new one a new first-seen marker and call_id, so it is never
    blocked. A new call swapped in between two polls inherits both (the
    poll cannot tell them apart), so only a different known number
    separates it. A hidden or same-number caller ringing back within one
    poll interval stays blocked: it fails safe, and a person can still
    answer on the handset;
  - a call that connects afterwards is a call the service did not answer
    (`call.foreign`, never touched); one already active at the timeout is
    reported by `call.released` only;
  - nothing holds the line: `dial` is busy only while a call exists, and a
    `hangup` after the release returns `no_call` and sends nothing;
  - the service no longer writes `release_on_active` to the state file (it
    never owns such a call); the crash guard still honours the key in a file
    left by an older run.

  Accepted but not active (review 2026-11-28, service 13a): if the phone
  accepts Answer and the call is still not active 3 s later, the call is
  released by the same step. The result is `unknown` with `released`
  true, `rule: answer_not_active` and the `state`; the event is
  `call.released` with reason `answer_not_active`. Everything in the list
  above holds (no hang-up, audio stopped, state file rewritten, the
  re-adoption record cleared, remembered while it rings, a later `answer`
  refused with rule `answer_timed_out`).
  Before, the service kept the claim on the ringing call with no time limit,
  so a person picking up on the handset later got our audio, and auto-answer
  hung the call up. Auto-answer now leaves it alone, like any released call.
  Three things differ from the timeout:
  - the decision at the 3 s is made on a fresh read of the call list, not
    on the last poll (a slow or failing list left the poll seconds old, and
    a call our Answer had made live was released as "ringing"). A call the
    fresh read shows active is answered (`ok`), not released. If the list
    cannot be read, it is read again for up to 5 s more
    (`ANSWER_UNREADABLE_WAIT`); only then is the call released, with
    `calls_unreadable: true` in the result: the `state` is then the last one
    seen and the call may be live;
  - a call that the last poll shows active is never released: that check
    and the release are one step under the lock, and `answer` returns `ok`;
  - the backend is told (`answer_given_up`) before our audio stops. Linux
    keeps no claim, so it does nothing there. The Mac backend holds a
    confirmed answer claim after ATA OK and would keep that call's audio
    link up, silent, on a plain audio stop; told, it makes the claim
    release-only, as its own ATA timeout does, so the link is dropped and
    no new one is accepted. Only the claim-book step is tested; the Mac
    wiring has not been run (see "still open").

  Same as before, state by state at the timeout:

  | state when the timeout fires | before (claim held) | now (released at the timeout) |
  |---|---|---|
  | still ringing | claimed, audio stopped, `dial`/`answer` busy until it went active (released) or ended; `hangup` released it | released now; remembered; `answer` refused with `answer_timed_out`; `dial` busy only because a call exists |
  | went active before the timeout was noticed (our Answer landed, or a person) | released by the 3 s wait or the poll; our audio may have been on it while Answer was blocked | released now as active; the same exposure while Answer was blocked (unchanged) |
  | already gone | the claim dropped when a poll saw it end | the same if a poll saw it end first (`call.ended`, no `call.released`; the answer result says `gone`); otherwise released now as `gone`; nothing remembered |
  | a second call waiting | first claimed; the waiting call never touched | first released and remembered; the waiting call never touched (unchanged) |
  | the released call itself waits behind a second call, then rings again | the claim held throughout | still remembered (same marker and call_id): not answered again |
  | vanished in a link drop during the Answer, kept for re-adoption | re-adopted if it came back active within 10 s with the same number, then failed closed and hung up (no audio) | the re-adoption record is cleared at the timeout: never re-adopted, never hung up |
  | shutdown or crash with the claim | shutdown released it; the guard left it (`release_on_active`) | no claim exists, so nothing to release or leave; the guard still leaves an old file's flagged call |

- A withheld caller (no caller ID after the 2 s wait) is declined only after
  a further 2 s grace and a fresh read, so an emergency callback whose number
  arrives late is seen and left alone. A caller ID that arrives inside the
  grace is decided again on the number (`call.incoming` again, with
  `caller_hidden` false): the owner is answered, a disallowed caller declined
  at once. The delayed decline acts only on the same call (its first-seen
  marker; a new call at a reused path gets its own wait) and never once an
  emergency window has opened. An ID after the decline is too late: the call
  is already gone.
- While a call the service does not own is the active one (ours held), all of
  our audio (player, recorder, four edges) is torn down (`audio.detached`) and
  set up again only when ours is active again. Neither call is hung up.
- Calls the mode does not allow are declined to voicemail, but only a ringing
  call that is the only call, never an emergency or short number, and never a
  waiting call (`call.waiting`).
- **Emergency window**: after any emergency or short-number call is seen
  (placed or received), the service declines nothing and answers nothing for
  60 minutes, only reports (`emergency.window`,
  `status.emergency_window_until`): a dispatcher's callback comes from an
  ordinary or withheld number. The window is persisted (0600) and survives a
  restart. The emergency check runs before every other answer rule.
  The window is also kept in memory and is set there before the file is
  written. If the file cannot be written (full disk, read-only state
  directory), the window still opens, the call poll goes on, the failure is
  logged once per run of failures (a new failure after a good write is
  logged again) and the write is tried again on every poll while the window
  is open, also after the emergency call has ended. That retry never shortens a window: it writes the later of
  the end in memory and the end the file gives at that moment. A file that
  cannot be read for any reason (damaged, a stored end that is not a number
  or too large to be one, nested too deep to parse) keeps the window open
  until one window after the file's last change, and never raises into the
  call poll. Limit: a window that has not reached the file yet is lost if the
  service restarts before a write succeeds; a callback from a withheld or
  unknown number could then be declined. Deleting the file does not close a window the running
  service holds in memory.

Known gap: the pinned routing applies to every call stream from the phone, so
if iOS routes a handset call (e.g. an emergency call) to this hands-free device,
that call's audio goes to call_rx/call_tx and the person hears nothing on the
handset until they pick "iPhone" as the audio route. Whether iOS does that by
default is not yet checked live.

## Limits of the defense (read before trusting it)

- **The graph is shared.** Any process running as the same user can create
  links in the same PipeWire graph. The checks detect such a link within a
  poll (and link_watch's event watcher at once), and an owned call fails
  closed, but nothing *prevents* it. A same-user process is outside this
  defense. A private graph (a separate PipeWire instance owning the adapter)
  is phase 2, not built.
- **If HFP drops, the phone uses its own mic.** When the Bluetooth link goes,
  iOS moves the call to the handset: the far side then hears the room where
  the iPhone is, not the agent. The service reports `link.down`; it cannot
  stop the phone doing this.
- **Untested ideas (from review, not built):** a wired USB adapter with a
  silent mic as the only capture device, so a mis-route carries silence; a
  small, crash-resistant HFP owner process separate from the service.

## Audio watch workaround (not a fix)

WirePlumber 0.5.18 loses sparephone's audio card on EVERY phone reconnect (a
cold boot, Bluetooth toggled on the phone, out of range and back). When the
phone drops, `create-device.lua` re-creates the card while the phone is
disconnected ("Not activating device bluez_card...") and never evaluates it
again, so texts come back, telephony may come back, but there is no card and
the service refuses every call. Seen 3 of 3 cold boots and 2 of 2 toggles on
2026-11-27. Nothing heals it by itself, and a hands-free connect from the
laptop does not either (0 of 3: telephony, no card). `systemctl --user
restart wireplumber` alone does (2 of 2; pipewire, the call sinks and other
apps' streams keep running). No upstream report or fix was found. Versions:
wireplumber 0.5.17 -> 0.5.18 on 2026-11-21; whether 0.5.17 behaved the same
is not known (no reconnect was tested before).

Corrected on 2026-11-28 (see "Fast reconnect" below): the deeper cause is that
after a reconnect nothing brings back the phone's hands-free and media
profiles, and PipeWire's Bluetooth monitor counts the phone as connected only
through the media profile. A restart works because it makes BlueZ connect
both again. The "0 of 3" hands-free connect above asked for hands-free only.

- "The phone's card" is `status.link.card`: sparephone's own
  `bluez_card.<its address>` in `pactl list cards short`, matched by address
  (until 2026-11-28 any `bluez_card` counted, so connected Bluetooth speakers
  hid a missing phone card from the watch). It is null when the address or
  the listing cannot be read, and the watch then declines (`no_card_field`).
  `status.link.other_bt_cards` counts the other Bluetooth cards (a number
  only), and the watch's WAITING and FIRED lines end with "(other bluetooth
  cards: N)": a drop while other Bluetooth audio is connected then shows the
  address match working, in the journal.
- The watch reads the service's `watch_status` op every 15 s: the same
  `status`, `link`, `call`, `other_calls` and `unclaimed_call` as `status`
  (same code, tested to agree), without the pairing read and the watch's own
  summary. Against an older service without it, the watch uses `status`.
- `sparephone-audio-watch.timer` (`bin/install-audio-watch`) runs
  `sparephone.audio_watch` 60 s after boot and then 15 s after each run.
  It runs from `SPAREPHONE_LIVE` if set, else from `~/sparephone-live` when
  that deployed copy exists, else from the checkout the script is in (a fresh
  install has one). `bin/install-audio-watch --where` prints the choice and
  changes nothing.
- It acts only when the phone is connected without a card for at least
  25 s: with the timer every 15 s that is the third run, about 30 s after
  the first no-card run (WAITING), so roughly 30 to 45 s from the phone being
  back to FIRED. It reads everything again immediately before acting, and
  never acts with a call, a ringing call or an unclaimed call, an unreadable status, a missing
  card field, or (telephony up) a call list that does not read empty. The
  call list it reads covers every hands-free gateway, any phone's: a call on
  any of them stops the restart and the fast sequence, also when sparephone
  has no gateway. So does a list that could not be read (`gateways_unread`),
  with one exception: when the bus says nobody owns the Telephony name, no
  gateway exists and the count is 0. Not yet checked live: the reply shapes
  of `GetModems` and `NameHasOwner` through busctl; a wrong shape reads as
  unread, so the watch would decline and never act.
- The action is `restart wireplumber`. If that ends without a card, the full
  restart (pipewire, pipewire-pulse, wireplumber) follows as soon as the
  no-card state is confirmed again, and no sooner than 60 s after it: one
  incident. Gaps: 120 s after an action that brought the card back (a phone
  that drops twice in a few minutes gets calls back both times); 600 s after
  a full restart, whatever its result. After 3 actions in an hour that all
  end without a card it stops acting (`CAPPED`) until a card is seen or the
  next boot.
- Journal: one `sparephone-audio-watch:` line per state change (`OK`,
  `WAITING`, `DECLINED <code>`, `FIRED`, `RESULT card=...`, `RATE_LIMITED`,
  `CAPPED`, `CAP REACHED`), quiet while healthy. After it acts (whether or not the restart worked) it saves
  the last 10 minutes of the WirePlumber/PipeWire log (at most 20000 lines,
  addresses and numbers masked) to
  `~/.local/state/sparephone/boot-audio/<boot id>-<time>.log`, keeping the
  newest 5. (It saved the whole boot until 2026-11-28: 102 MB, 12 s CPU and a
  497 MB memory peak after a night of debug logging.)
- `status.audio_watch` (from `~/.local/state/sparephone/audio-watch/watch.json`):
  `installed`, `problem` (the phone connected without a card for more than
  25 s, the watch restarting wireplumber right now, the watch capped, or the
  watch not run for longer than its longest acting run plus a minute,
  `STALE_S` in the code, or the watch unable to tell whether the phone has
  its card, `no_card_field` or `status_unreadable`, for more than 120 s:
  a blind watch must not look healthy), `capped`,
  `card_missing_since`, `last_action`.
- The state file is written before the action (status shows "restarting")
  and again as soon as the card is back: the result is read every second
  for up to 15 s, not after a fixed wait.
- A card seen again closes a failed incident: the next action is
  wireplumber alone again, not the full restart.
- A run killed during its action (timeout, kill) leaves `acting_since` in the
  state; the next run logs "previous run ended during a restart", counts that
  action as failed (gaps, fallback order and cap apply) and clears the
  "restarting" status.
- Cost: no calls for about a minute after each reconnect. Measured
  2026-11-28 (15 s interval, 25 s confirm): 55 s from the phone back to the
  card, 76 s from phone off (the first version, 30 s/30 s: 76 s and 106 s).
  About 12 s of that is the log save before the restart. Each
  wireplumber restart re-enumerates every device it manages (Bluetooth and
  ALSA): a short interruption for other audio on the laptop each time the
  phone comes back into range, and the full restart (fallback) interrupts
  all audio for a few seconds. The service logs one `routing unsafe
  {'default_unknown': True}` and `routing safe again` about 0.5 s later at
  each wireplumber start; that blip is expected.
- Pausing it: `bin/install-audio-watch` enables and starts the timer. Stop it
  with `systemctl --user stop sparephone-audio-watch.timer` (and `start` to
  resume; `disable` to keep it off across reboots) whenever another machine
  is meant to hold the phone's hands-free link, e.g. the Mac route: the
  phone takes hands-free from one machine at a time, and a running watch
  restarts wireplumber here whenever it sees the phone connected without a
  card. While stopped, `status.audio_watch.problem` says it has not run.
- Evidence capture: `bin/install-audio-watch --debug-on` / `--debug-off`
  (a WIREPLUMBER_DEBUG drop-in for WirePlumber's own monitors and event
  dispatcher). Since 2026-11-28 it no longer raises the log level of
  PipeWire's Bluetooth plugin (`spa.bluez5*`): at debug level that plugin
  writes every hands-free command to the journal, with caller numbers,
  dialed numbers and tones, and the service cannot clean the journal. A
  copy installed before that date still logs them until it is replaced or
  removed and WirePlumber is started again. A plain `bin/install-audio-watch`
  replaces an installed copy (and adds none where none is installed), as
  does `--debug-on`; `--debug-off` removes it. `bin/deploy-live` alone does
  not touch it. Journal entries written before that stay until the
  journal is rotated or cleaned by hand. The saved log file also leaves out
  every hands-free command line, every byte dump of one, and the line that
  names tone digits (it says how many lines), and masks any run of 7 or more
  digits on the lines it keeps. That is a strong filter, not a guarantee: a
  shorter number, or one written with spaces or dashes, on a line of some
  other kind would be kept. Treat a saved log as private.
- Do NOT set this card's `bluez5.auto-connect` to `[ hfp_ag ]` (branch
  hfp-autoconnect, do not merge): tried live on 2026-11-27, the card was then
  never created at all. The card works with the owner's
  `[ a2dp_sink a2dp_source ]`.

### Fast reconnect (ON by default since 2026-11-28)

Unless the owner's config says `fast_reconnect = false` (a missing or invalid
config also means off), the watch tries two
Bluetooth connect requests before the restart: BlueZ `Device1.ConnectProfile`
for the phone's hands-free gateway, then for its media source once telephony
is up. Measured on 2026-11-28 with no restart of anything: the card,
telephony and the routing rule were back about 10 s after BlueZ reported the
phone connected, in 4 of 4 rounds (three with hands-free first, one with
the media request alone). Calls are a separate count: one call on a
hands-free-first connection had audio; two calls on the media-alone
connection had none (below).
From the timer, expect up to 15 s of latency plus about 3 to 7 s, against 40
to 55 s for the restart. The code and its rules are in
`sparephone/fast_reconnect.py`.

- It runs on the FIRST run that sees the phone connected without a card (the
  restart keeps its two-sighting rule and its schedule, untouched), and only
  when no call is up, ringing or unclaimed, the status is readable, the
  emergency window is not open, and the phone is still connected without a
  card 3 s later (it does not race BlueZ's own bring-up; a card by then is a
  no-op). The same guards are read again before each request and at every
  read in between: a call in any form (also one that only the call list
  shows), an open emergency window, an unreadable status or the phone gone
  stops the sequence where it is.
- Hands-free first; the media request only once telephony is up; never the
  media request first or alone (see the open question below). Success is
  judged by state (card, telephony, routing rule loaded) inside the budget,
  never by a reply:
  a "br-connection-busy" reply to the media request was followed by the media
  link anyway in three rounds.
- One attempt per no-card episode and at most 20 s from the first request
  (8 s of it for telephony to come up, or no media request). A slow status
  read spends the budget; it cannot stretch it.
- Its own cap: after 3 failed fast recoveries in an hour (`FAST CAPPED`) it
  leaves the repair to the restart. A fast recovery whose connection ends,
  or loses its card again, within 60 s counts as failed, so a flapping phone
  gets restarts again after three tries.
- A failed, stopped or crashed attempt is not an "action": no effect on the
  restart's gaps, fallback order or cap. With the setting off or absent, the
  restart decisions are identical to the watch without the fast path, and an
  error anywhere in the fast path is one log line and never stops the
  restart, also with a damaged state file (tested). With the setting on and
  an attempt failing, the decisions are the same but the timing shifts,
  because the run that tried is longer: the restart then comes about 26 s
  (hands-free never came up) to 40 s (the 20 s budget ran out) after the
  first no-card run, against about 31 s.
- The media link it asks for is the one every restart already brought up:
  the transport stays idle, no node exists unless the phone plays media, no
  link touches the phone's nodes, and the routing check passed in every
  round with the default sink and source unchanged.
- Why it began off by default, and what is still not explained: two calls on
  2026-11-28 (14:38 and 14:41) got no
  audio at all. The phone accepted the dial and reported the answer but
  never opened the call's audio link; the service hung up (fail closed).
  Both were on a connection recovered by the media request alone, with
  WirePlumber restarts on top. A WirePlumber restart did NOT cure it; a fresh
  phone connection did. Calls after that passed, on a restart-recovered
  connection (14:43) and on a hands-free-then-media one (14:49). The cause is
  not explained: the media-first order, or the phone preferring its handset
  after the Mac session that afternoon had refused its audio. So:
  - the watch records how each connection was recovered (`fast`, `restart`,
    `unknown`). A connection is `fast` from the moment a request of ours was
    sent on it until the phone is SEEN disconnected: a later WirePlumber
    restart, a card that arrives after the budget, or a card lost again do
    not change it. In doubt it is `fast`. (A phone that drops and returns
    between two runs, 15 s apart, is not seen disconnected.)
  - all of this bookkeeping runs with the setting off too: the watch still
    writes `trial.json` and the `CALL_NO_AUDIO` line, so calls on
    restart-recovered connections are counted as the comparison;
  - the service counts calls that got their audio and calls ended for "no
    call streams" (`watch_status`: `streams_calls`, `no_streams_calls`, with
    `rule_loaded` and `emergency_window`);
  - a no-streams call logs one line at warning priority, `WARNING
    CALL_NO_AUDIO method=... since_recovery=... s`, with the totals by method (`since_recovery` counts
    from when the watch saw the connection usable; when the Bluetooth
    connection itself began is not known to the watch), and sets
    `status.audio_watch.problem` to "calls may have no audio until the phone
    reconnects" (appended to any other problem, e.g. a missing card, never
    in place of it). It clears when a later call gets audio or the phone
    reconnects. Nothing is restarted for it: no repair is known short of the
    phone reconnecting. Forcing that from the laptop (`Device1.Disconnect`)
    is untested and not done;
  - if the connection was `fast`, the same line says the fast path is off
    until the service restarts (one strike);
  - not counted at all: a call hung up before the service's own grace and
    two bad routing reads have passed (about 2 to 3 s after it went active),
    for example one the other side ends at once. It is in neither counter.
- Why the default is now on, and how thin that is: by the evening of
  2026-11-28 the timer-driven fast path had made five recoveries with none
  failed (2.5 to 3.7 s from the first request to usable), four calls on
  fast-recovered connections all had audio, and no fast-recovered connection
  ended within 60 s. That is ONE phone and ONE laptop on ONE day. The two
  silent calls above followed the media-first order, which this code never
  uses, but that is the likely cause, not a shown one. The restart stays the
  fallback, unchanged; the one-strike switch-off and the status problem stay;
  `fast_reconnect = false` turns it off.
- The trial numbers, one line, read-only (also `status.audio_watch.fast_numbers`,
  so a regression shows without a command):
  `bin/sparephone-audio-watch --numbers` (fast recoveries and failures,
  seconds to usable, calls with and without audio by recovery method,
  fast-recovered connections that ended within 60 s). They are kept in
  `~/.local/state/sparephone/audio-watch/trial.json` across boots. The
  default changes only on those numbers.
- Journal: `FAST OK usable N s ... (hands-free: <reply>; media: <reply>)`,
  `FAST FAILED ...`, `FAST stopped (<decline code>)`, `FAST connection ended
  after N s`, `FAST CAPPED`. A reply is logged only if it is a plain error
  word (lower-case letters and hyphens), otherwise as `error`. The service
  logs `call audio ready N s after the dialed call appeared` (or `the
  answer`): the phone decides when to open the audio link. The clock starts
  when the service takes the call on, which for a dialed call is its first
  appearance in the phone's list, not the moment the dial was requested.
- A limit it does not remove: at a reconnect the laptop cannot know whether
  the person is on a call on the handset. Asking the phone for hands-free
  then is what a WirePlumber restart already causes, so this adds no new
  risk, and it removes none. If telephony comes up showing a call, the
  sequence stops before the media request. What the phone does with the
  audio of a handset call when hands-free returns is not tested here.

## Keeping the computer awake (Linux)

A computer that sleeps takes the line down: on 2026-11-29 the laptop spent three hours with its lid closed,
suspending and waking about once a minute, and the phone connected and dropped each time. The owner chooses
in the config:

    keep_awake = "plugged_in"     # "off" | "plugged_in" | "always"

- `plugged_in` (what a valid config without the key gets): a closed lid does not suspend the computer
  while it is on mains power. On battery it suspends as usual, so a laptop in a bag is not kept running.
- `always`: a closed lid never suspends while the service runs, on battery too. This drains a battery.
- `off`: nothing is held. A missing or invalid config is `off`; a value that is none of the three makes the
  config invalid (`config_problem` in status, and the service then refuses calls as for any invalid
  config), never a quiet default.

`sparephone setup` on Linux asks this as a yes or no question after the limits (yes is the default) and writes the
line, but only into a config file it wrote itself and only when the file has no `keep_awake` line.

What is held: one systemd-logind lock, `handle-lid-switch`, mode `block` (`sparephone/keep_awake.py`;
`systemd-inhibit --list` shows it as `sparephone`). That is the lock logind always honours for the lid.
On purpose **not** a `sleep` lock: from systemd 257 that would also refuse a suspend the owner asks for by
hand, with nothing to see in a menu, and could refuse the low-battery action. So:

- A suspend asked for by hand still works, and so does the low-battery action.
- **An idle timer that suspends the computer still suspends it** (GNOME and others have one; this
  the Linux laptop box has none). Not covered; turn that timer off for mains power if the line must stay up.
- The screen still locks and blanks.

How it runs:

- The config and the power source are read every 15 s; a change is followed at the next look, with no restart.
- The power source: a battery of the computer (or a UPS) that reports Discharging means battery, whatever
  a charger says (a weak USB-C charger shows online while the battery drains). Otherwise a mains adapter
  decides; without one a USB charger; without either the battery's status. Peripherals' batteries are
  ignored. If it cannot be told the lid switch is **not** held, and status says so.
- The lock is a file descriptor: it goes away when the service stops, crashes or is killed. Nothing is
  installed and no system setting is changed. When it is released with the lid already closed (the laptop
  is unplugged, or the service stops), logind looks at the lid again and suspends. Seen on this hardware on
  2026-11-29: closed on mains, no suspend for 108 s; unplugged with the lid closed, the lock was released
  and logind began to suspend in the same second.
- The request to logind has a 5 s limit and never holds up `status`. If the system refuses or does not
  answer (possible for a service running with nobody logged in), the service runs on without it, logs one
  warning, tries again every 15 s, and status shows the problem.
- One log line at start says which mode is in force and whether the lid is held, then only changes.
- `status.keep_awake`: `{mode, held, on_mains, problem, looked_s_ago}`; `on_mains` is read only in
  `plugged_in` mode; `looked_s_ago` is the age of those values. It is null on the Mac and for the
  simulated phone, where nothing is held.

`sparephone status`, the status page and `sparephone doctor` turn it into one `Keep awake` row in fixed words
(`plugged_in: held (...)`, `plugged_in: not held (on battery)`, `... (the system refused the lid-switch request)`,
`... (the power source could not be read)`), next to a `Debug logging` row and a `Speech` row. The Speech row names
the speech-to-text and text-to-speech engine `auto` would pick now and the first reason each other engine gives. It
looks for packages, model folders and a speech server's health address; it builds no engine and loads no model. The
page asks again at most every 30 seconds.

## Status page

A small web page for the person at this machine: `python -m sparephone.statuspage` (`--port N` picks another
port; the default is 8765), then open `http://localhost:8765/`. A command table can add `sparephone web` by
calling `sparephone.statuspage.register(subcommands)`. Python standard library only; it needs the service to be
running, and shows "Service not reachable" when it is not.

**What it shows.** Whether the phone is connected, stopped or not connected; the attended-only and routing flags;
whether a call is up, with its direction, state and how long it has run; calls left this hour; the last five
calls (direction, result, how long, and the other side as only "the owner", "stranger" or "hidden"); and the
rules: calls and texts per hour, who incoming calls are answered for, auto-answer. It refreshes every 3 seconds
and says so when its own data is more than 10 seconds old.

**What it can never do.** Place a call, change a setting, answer, hang up or send anything to the phone. Only
GET is accepted. The "Place a test call" and "Request a change" buttons are disabled and marked "Coming later";
such actions will be confirmed in the terminal. The JSON (`/api/status`) is built from an allowlist of fields,
each checked for type and range, and never contains a phone number (not even masked), a Bluetooth address,
message text, a call id or any field not named above. The history has no times either.

**How it is kept local.**
- It binds 127.0.0.1 and nothing else; there is no option to change that.
- A request must carry `Host: 127.0.0.1:<port>` or `localhost:<port>`, otherwise 403 (stops a web page on
  another site reaching it through a DNS trick).
- No CORS headers. CSP `default-src 'none'` with the one inline script and style allowed by hash, `frame-ancestors
  'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`.
- `/api/status` needs a random per-run token in the `X-Status-Token` header. The page receives it when it is
  served; another site cannot read the page and cannot send that header without a CORS preflight, which is refused.
  Any local process (of any user) on this machine can still fetch the page and its token: loopback is the boundary.
- Requests to the service have a 2 s timeout inside a 4 s budget, the service is asked at most once a second
  however many browsers are open, replies are under 2 KB, and a client that sends nothing for 5 s is dropped (one that trickles a byte at a time can hold its own connection open; only local processes can do that).

**Where the history comes from.** The service keeps no call log. The page server rebuilds the last five calls from
the service's event buffer (the last 500 events), so after a service restart the list starts empty. The service now keeps the same list itself, built by the same code (`sparephone/calllog.py`), and reports it as `status.recent_calls` (with `who` as owner, allowlisted or unknown and `age_s`); the page still rebuilds its own copy from the events so it keeps its four labels. It holds the
calls the service tracks: a second, waiting call is not shown. Calls the owner placed or answered on the handset
themselves are listed only if they rang as incoming calls; their own dialed calls are not. The list shows what the
agent did: an incoming call counts as answered only when its `call.active` says `ours` is true, and a call the
service released (`call.released`) is listed as "released" even if a person then answered it on the handset. An
outgoing call is labeled "the owner" or "allowlisted number" from `to_owner` on its events when the service sends
it (never a number). A restart is detected from `status.boot_id` when present, so it is seen even when no browser
was open across it; without it the page falls back to `event_seq` going backwards. `calls_per_hour`,
`sms_per_hour` (with `inbound_answer` and `auto_answer`) and `call.active_for_s` are read from `status` when
present; only when `calls_per_hour` or `sms_per_hour` is missing does the page read those numbers from the owner's
config file, and it copies nothing else from it. On Linux the link has no `stopped_for_good` and no
`attended_only`: the page shows the link as connected or not and leaves the attended-only pill out.

## The simulated phone

A third backend, `sparephone/backend_sim.py`, needs no phone, no Bluetooth and no keys: the real service
(its allowlist, hourly limits, emergency refusal and hidden bodies) runs unchanged on a scripted, in-memory
phone. It is for showing the service working and for testing an agent without hardware. Details, the scenario
file format and what it does not simulate are in `docs/SIMULATED.md`.

* **Try it:** `sparephone demo` plays an 11-step story against the real control socket in a temporary
  config and state directory (`--fast` skips the waits; `--keep-running` leaves the service up and prints
  `bin/sparephone mcp --sim --runtime DIR`, an MCP server that starts only against a service reporting
  `link.simulated = true`).
* **Marked:** `status` carries `link.simulated = true` and `link.backend = "sim"` (also in `routing` and
  `pairing`). Every simulated number is in the fictional range 555-0100 to 555-0199 and the backend refuses to
  dial or text any other. Everything the demo prints starts with `[SIMULATED]`.
* **Chosen only on request:** `SPAREPHONE_BACKEND=sim` exactly (never a default, never a fallback when a real
  backend fails), and only with `SPAREPHONE_RUNTIME`, `SPAREPHONE_CONFIG` and `SPAREPHONE_STATE` all set, so it
  cannot share a real service's socket, config or state. The daemon skips the startup crash-guard cleanup for it.
* **Shapes:** it returns what `DBusBackend` and `BumbleBackend` return (call list, text list, routing report,
  audio handle, errors with `before_push`), and serves the audio sockets (silence, a tone, or tone bursts for
  scripted lines). The scripted far-side lines are text in `status` (`link.far_side_lines`), not events: the event
  bus has a fixed list of types.

## Pairing

`bt-agent` (an auto-accept pairing agent) is disabled; the controllers are
not pairable or discoverable. `status.pairing` shows `agent_active`,
`pairable` and `discoverable` (read-only; None if unreadable), so an update
that re-enables bt-agent is visible. To pair a new device deliberately:
`systemctl --user enable --now bt-agent`, pair, then
`systemctl --user disable --now bt-agent` and `bluetoothctl pairable off`.

## What is NOT implemented (so nobody relies on it)

- **A call does not survive a service restart.** call-state.json is read only
  by the guard (ExecStopPost and startup), which hangs the owned call up; the
  service itself never re-adopts a call from it.
- **Design C is partial.** Telephony and MAP share one D-Bus connection and one
  GLib loop thread. MAP method calls are async (they never hold the thread) and
  MAP uses non-introspecting proxies; the session setup's name lookup is still
  a short synchronous call on that thread. MAP operations are serialized by a
  lock (the phone serves one MAP session).
- No human approval channel; no link supervisor beyond the auto-connect rule;
  no dead-media detection; `sparephone text` still passes the text in its argv.

## Audio

When a call the service owns goes active it starts its player
(`sparephone-tx`) and recorder (`sparephone-rx`) unlinked, makes the four
edges (see Audio protection), and opens two raw PCM sockets
(s16le, 16 kHz, mono, 0600) in `$XDG_RUNTIME_DIR/sparephone/`:

- `audio-rx.sock`: connect and read the far side. A reader that stalls first gets a backlog (about 3 s
  can queue, so what it reads next is old), then loses whole 20 ms chunks; its framing stays aligned.
- `audio-tx.sock`: connect and write speech into the call. The contract: write at real time plus a bounded
  lead (a fraction of a second). What is written ahead queues in the service without limit and plays late;
  `audio_flush` drops what is queued, and up to 0.3 s already handed to the player still plays. One writer
  is served at a time: a second connection is accepted but not read, and is not told, until the first closes.

Nothing is recorded to disk, except a voicemail message when the owner turned `voicemail` on (see Voicemail).
Everything is torn down when the call ends.

## Crash guard

The service writes the owned call's path, number and direction (or the
pending dial's number) to `$XDG_RUNTIME_DIR/sparephone/call-state.json`
(0600, this machine only). `ExecStopPost=sparephone-guard` (which systemd runs
after a crash too) ends that call only if a fresh read shows the same number
and direction there; unknown or mismatching means leave it; never an
emergency or short number; state older than 60 s or malformed is ignored.
The daemon also runs it at startup. (Verified with `kill -9` during a
connected call before 1c; to be re-verified on the 1c design.)

## Supervision (Linux: systemd restarts it, with limits)

The unit (`systemd/sparephone.service`, installed by `bin/install-service`) is `Type=notify` with a watchdog. The
daemon talks to systemd through `sparephone/sdnotify.py` (standard library, one datagram to `$NOTIFY_SOCKET`). With no
`NOTIFY_SOCKET` (the Mac, the tests, a foreground `sparephoned`) every call is a no-op.

- **READY=1** is sent after the lock is held, the startup cleanup has run, the poll threads are started and the control
  socket is listening: the first point at which a request would be answered. `systemctl --user start sparephone.service` waits
  for it, so a start that hangs before that point fails at `TimeoutStartSec` (90 s, the default) instead of looking up.
  READY does not mean the phone is connected: a service with no phone, or with the routing rule not loaded, is up and
  says so in `sparephone status`.
- **STOPPING=1** is sent when SIGTERM or SIGINT arrives, before the call is hung up and audio is torn down.
- **WATCHDOG=1** is sent from one place only: the end of each pass of the call poll loop (`PhoneService._call_loop`),
  at most once per `WatchdogSec/3` (read from `WATCHDOG_USEC`, which systemd sets). A hung poll therefore stops the
  pings and systemd kills the process (SIGABRT) and restarts it. No other thread or timer pings, because a ping that
  survives a hung loop would hide the hang. `tests/unit/test_sdnotify.py` pins the single call site.

### Watchdog margin: `WatchdogSec=240`

The longest gap between two pings is the ping interval plus the longest single pass of the loop. Worst case for one
pass, with every external call timing out one after the other (read from the timeouts in the code, not measured):

| Step in one pass | Bound |
|---|---|
| `GetCalls` (`get_calls`, 3 s) | 3 s |
| uplink mute, unmute, foreign-link removal (`links.py`, 2 s each) | 6 s |
| routing check: phone address 3 s, `pw-dump` 3 s, two `pactl` reads at 3 s | 12 s |
| audio attach: `pw-dump` 3 s, then up to 6 spawns (player, recorder, four `pw-link` edges, `_Spawner`, 10 s each) | 63 s |
| waiting for `route_lock` behind the fast path's own routing check | 12 s |
| **Total** | **about 95 s** |

Pings go out at 240/3 = 80 s, so the longest gap is about 80 + 95 = 175 s, and 240 s leaves 65 s above it. The typical
pass takes well under a second. The margin is wide on purpose: a watchdog kill runs `ExecStopPost=sparephone-guard`,
which hangs up the call the service owns, so a false kill ends a live call and a late one only delays a restart.

What this does not cover, so nobody relies on it: the SMS poll loop and the control-socket thread are not watched (a
hang in either leaves the service up and the call poll healthy); a pass longer than 175 s with every call timing out
is not expected, but no timeout was found that is missing from the table, and the table was read from the code, not
measured on a stalled box (on a real box, `kill -STOP` the daemon and time the restart).

### What restarts and what does not

| Event | What systemd does |
|---|---|
| Crash, `kill -9`, an uncaught error (exit not 0) | `ExecStopPost` guard runs, restart after 15 s |
| Hang: no `WATCHDOG=1` for 240 s | SIGABRT (no core file: `LimitCORE=0`), guard runs, restart after 15 s |
| A daemon of the earlier name still holds its lock (the rename transition): exit 1 | guard runs, restart after 15 s, until the old daemon has stopped |
| Clean stop (`systemctl --user stop`, SIGTERM) | `STOPPING=1`, call hung up, exit 0, guard runs, no restart |
| Another `sparephoned` holds the lock: exit 75 | guard runs, **no restart** (`RestartPreventExitStatus=75`), unit stays `failed` |
| More than 5 starts in 600 s | start limit reached: the unit is `failed (start-limit-hit)` and is not started again |

Exit codes of `sparephoned`: `0` stopped on request; `1` the backend setting was invalid, or a daemon from the earlier
unit family still holds its lock (retried: it is about to stop during the rename transition); `75` another instance holds
the lock of this daemon (`EXIT_LOCK_HELD` in `sparephone/daemon.py`, the BSD `EX_TEMPFAIL` value); any other value
is a crash and restarts. With 15 s between tries and 5 starts allowed in 600 s, a failure that clears by itself has
about 75 s before the unit gives up; after that, `systemctl --user reset-failed sparephone.service` and start it.

See it:

```bash
systemctl --user status sparephone.service          # active (running), or failed (watchdog / exit-code / start-limit-hit)
journalctl --user -e -u sparephone.service          # "another sparephoned is running", "Watchdog timeout", start limit lines
systemctl --user show sparephone.service -p Result,NRestarts,WatchdogUSec,ExecMainStatus
```

When the start limit trips the service stays down on purpose: something fails every start, and restarting faster does
not help. Read the journal for the cause and fix it. Then run `systemctl --user reset-failed sparephone.service` and `sparephone start`. For exit
75, find the other instance (`pgrep -a sparephoned`), stop it, then start this one; `reset-failed` is not needed for
a plain start after a lock exit. Calls that are up when a restart happens are hung up by the guard; nothing here
re-dials.

## Security model

- Control and audio sockets are 0600 in a 0700 directory, with an SO_PEERCRED
  UID check on every connection, and a flock single-instance lock. No TCP listener.
- Numbers go over D-Bus only, never in a process argv.
- The iPhone serves one MAP session: while the service runs, `tests/map_read.py`
  and `tests/map_send.py` collide with it. Use `sparephone texts` instead.

## Verified on the live phone (2026-11-21)

dial + DTMF + hangup, repeated call_id refused, SMS sent and a repeat refused
(owner got exactly one), incoming SMS event (metadata only), inbound refused
when off, inbound answered in allowlist mode, crash guard on a ringing and on a
connected call, 8 restart cycles without a core dump.

Not verified: reading message bodies (off by policy), the audio sockets with a
real reader/writer, `audio-tx` speech heard by the callee, the MCP server over
SSH from the Mac, reconnect after the phone drops.

## Project goal and notes for later work

- The goal (2026-11-22): a base that anyone can run with a phone, a SIM,
  Bluetooth and a Linux or Mac computer, safe by default. Docs and installers
  are written for a stranger's machine, not the author's: no assumed user
  names, paths, devices or existing config.
- Calls with people other than the owner (the owner's decision): a full
  transcript and a summary are kept, and the call opens with a "recorded and
  transcribed" announcement spoken by code before anything else, which is
  itself captured. That is the voice loop's job for now. NOT built in the
  service yet: when the greeting voice is replaced, the service's own
  auto-answer greeting for callers who are not the owner must carry the same
  announcement.

## Known gaps (open; after the measured test)

From the part 2 re-read of 5b75328..0c3ae09; each is open until a commit
says otherwise. Accepted as documented limits for now (agreed with the
peer):

- Player/recorder ownership trusts `application.process.id`, which a client
  sets itself; feeders into call_tx by another same-user process are the
  shared-graph limit (see "Limits of the defense").
- The first-seen marker cannot fail as built (the previous poll's record
  carries it forward), so identity rests on number and direction.
- The node rules pin every phone's call streams, not only sparephone's.
  `ag1` is hard-coded in the test tools outside the service (link_watch,
  getcalls_log, bench_no_phone): with another phone connected hands-free
  they can read that phone's gateway. `bin/deploy-live` counts calls on
  every gateway listed and refuses on any call or any unreadable list.
- When the phone shows up on two gateways at once (a second
  controller), every request is refused except a hang-up of a call that
  sits under one of those gateways: a call the service owns can still be
  ended. The audio watch declines (`gateways_unread`) while the hands-free
  call list cannot be read, because another phone's call could be up; if
  that lasts longer than two minutes `status.audio_watch.problem` says so.

Open, to fix after the measured test:

- rule_loaded proves only the card rule, and accepts the older rule file.
- Our own pending Dial whose call has no number yet raises call.foreign.
- link_watch: the event-mode fail-closed paths are not unit-tested (4 of 5
  mutants survived); the event view can miss a link without counting a
  gap (the quote heuristic, removals).
- The Answer-timeout late recheck has no test that fails on the old code
  (see "Tests that are guards").
- Timed-out Answer (release at the timeout). Three claim gaps went with
  the claim: no time limit, a re-claim after `hangup`, and a flagged
  re-adoption (that one is closed by clearing the re-adoption record at the
  timeout, review A). Still open:
  - the silent line: if our Answer lands after the timeout, the caller is
    connected to a line with nobody on it (our audio was torn down) until
    they or a person on the handset hang up. The service will not end it,
    since it cannot tell that call from one a person answered. An agent
    sees `call.foreign` (or `call.released` with state active) and can only
    ask a person to end it;
  - the 3 s limit for an accepted Answer to show active is not measured on
    a phone. A phone slower than that gets its call released; if the Answer
    then lands, it is the silent line above. During the wait itself our
    audio is attached to the claimed call, so a person who picks up on the handset
    inside that window is taken for our Answer (unchanged for the 3 s). The
    window is longer when the call list cannot be read: 3 s, then up to 5 s
    more, plus the time of the reads themselves. `answer` blocks that long;
  - accepted but not active, with the call list unreadable for the 3 s and
    the 5 s after it: the call is released without knowing its state
    (`calls_unreadable: true`). If our Answer had landed, it is the silent
    line above. The 5 s is not measured either;
  - accepted but not active, between the fresh read and the release (a few
    lines of code, no blocking call): a call that goes active there and is
    not yet in a poll is released as ringing and shows as `call.foreign`;
  - a released call that drops out of the list in a link drop and comes
    back still ringing is not remembered (the memory is set only for a call
    listed as ringing at the release), so auto-answer may send a second
    Answer. Same for a timed-out Answer;
  - a slow audio attach that spans the release can leave `audio_attached`
    true with no audio handle, and calls attach on a stopped handle
    (unchanged, also on the timeout path; what PipeWire does with it is
    not verified);
  - Mac backend: `answer_given_up` (backend_bumble, macbt/session) has not
    been run, on hardware or otherwise; only `ClaimBook.give_up_answer` is
    unit-tested. If the call fails, the service logs it and stops our audio
    anyway, and the Mac keeps the link up silent as before;
  - a second call arriving during the Answer is classed as waiting and is
    never auto-answered, even after the first call ends (unchanged);
  - between the poll that sees the call go active and the timeout, our
    audio may be on a call a person answered (unchanged; bounded by the
    D-Bus timeout);
  - the memory is not kept across a restart of the service: a call still
    ringing then is decided afresh and may be answered again (as before:
    the claim was not kept either);
  - a crash while Answer is still blocked (before the timeout) leaves a
    state file naming the owned incoming call, so the crash guard may hang
    it up even if a person has picked it up on the handset (unchanged from
    before: the old flag was also set only at the timeout);
  - Mac backend: until the peer's fixes land, an ATA OK just inside the
    submit window can leave the Mac's claim and audio link up after the
    service has released the call, and a call that vanishes from one list
    and reappears with a new path could be answered a second time.
- The state file keeps listing audio modules that were already stopped.
- Under persistent GetCalls failure, a foreign link onto the uplink of an
  owned call is never removed (our own audio is torn down at once since
  691cde2; the foreign link is not ours to remove).
- Audio watch: the log save now runs after the result (it cost about 12 s
  of each outage when it ran first). The new outage per reconnect has not
  been re-measured; the last measured figure, 55 s, is from before this change.
- Docs claims the code does not support (SERVICE.md lines listed in the
  re-read): a full pass is due.
- Soak: the reader found the 20 to 16 change and the skipped duplicate
  check hide nothing material, and mic_cases is redundant (no action).

## Speech into the call (tx) is jitter-buffered

pw-play has no cushion of its own: it plays whatever is in its stdin pipe
each graph cycle, so a frame that arrives a few ms late becomes a gap. The
first conversation on the 1c path (a voice loop writing one 20 ms frame per
20 ms over SSH) sounded choppy for that reason, and the measured test missed
it because it wrote whole buffers. `TxCushion` now sits between the tx
socket and the player:

- each burst is primed with 150 ms before it is written; the rest follows as
  it arrives; when the pipe runs dry the next audio primes again; a burst
  shorter than 150 ms is flushed after 150 ms without new data;
- at most 300 ms is ever in the player's pipe;
- measured (tests/bench_player_jitter.py): 0 gaps for exact and jittered
  pacing through the service path (13-14 gaps per 4 s without it); added
  delay from first byte to first sample about +55 ms for an exactly paced
  client (the cushion lets pw-play start at once instead of filling its own
  first cycle), about +85 ms when the first frames are also late.

Interrupting speech (the caller started talking): `audio_flush` (control op;
`sparephone audio flush`) drops everything queued and not yet in the pipe. At
most 300 ms already in the pipe still plays: that is the known limit. A
client disconnect does NOT drop anything (a client that sends a whole reply
and closes must be heard to the end). There is no MCP tool for it yet.

## Tests that are guards, not proofs

Almost every fix has a test that fails on the code before it (checked by
running it on the parent commit). These do not, by design or by limit, so
a later reader should not count them as evidence the old code was wrong:

- `test_callaudio.TestSmallerAudioFixes.test_kill_is_reaped` and
  `test_children_are_ended_together` (1d-5): they exercise `_end_all`, which
  is new, so they cannot run on the old code.
- `test_callaudio.TestPdeathsig.test_a_child_dies_with_the_process` (1d-3):
  true before and after; it guards against a change that breaks PDEATHSIG.
- `test_core.TestReviewFixes.test_answer_timeout_after_the_call_went_active_is_ended`
  (2b follow-up): the fake goes active at once, so it passes on the old code;
  the real race (active in the last ~100 ms of the 3 s wait) is fixed in code
  and covered by reading, not by this test.
- `test_core.TestDecline`-style "is left alone" checks: they guard against
  over-blocking and pass on both. (`test_unknown_rule_state_does_not_block`
  became `..._blocks_like_missing` in 1e and now fails on the old code.)
- `test_core.TestEmergencyFirst` (1e): the order was already right; it pins
  it so the surviving mutant m11 would now be caught.
- `test_core.TestCallIdentity.test_identity_change_tears_down_audio_and_clears_state`
  and `test_decline_rereads_before_acting` pass on a6c5f9a^ because 2b-4 had
  added the behavior; the decline test fails on the code before 2b-4 (a292ef6^).

## Credits

No third-party code is copied. Techniques were taken from the repos reviewed in
these projects: pinky (Apache-2.0: result statuses, socket hardening, MCP
shim rules), callpilot (Apache-2.0: call state machine, fail-closed inbound
policy, rate limits), tether (MIT: dial validator, bMessage builder, MAP
poll-and-diff), agent-bluetooth (MIT: wait-for-event), scrcpy (Apache-2.0:
cleanup process), and ideas only from Poki (AGPL), ECHO and BlueFerry (GPL).
