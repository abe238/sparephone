# Set up the Linux route

The Linux route uses the computer's own Bluetooth: the computer acts as a car kit for a spare iPhone with a SIM. It places and answers calls, sends and reads texts, and lets an agent speak into a call if you supply the voice. This is the route that has carried real calls.

The setup runs from a clone of the repository, because it installs systemd units and audio routing files that are not in the pip package:

```sh
git clone https://github.com/abe238/sparephone
cd sparephone
bin/sparephone setup
```

`bin/sparephone doctor` runs the same checks and changes nothing. `setup` can be run again and carries on where it stopped.

The wizard's hardware steps (pairing, the routing install, the test call) were tested mostly against stand-in programs; [SERVICE.md](SERVICE.md) lists them under "Hardware-only steps". Treat the first run as new, and read what each screen says before you continue.

## What you need

- A spare iPhone with a SIM that has talk and text, not signed into a personal Apple account.
- A second phone. Its number becomes the owner number: `call` rings it, and it may call in.
- A Linux computer with Bluetooth, PipeWire, WirePlumber and a terminal with `sudo`. Python 3.11 or newer.
- Good cell signal or Wi-Fi Calling at the iPhone.

**Proven on:** one iPhone 7 on iOS 15.8.8, and one 2017 two-core laptop running an Arch-based Linux with its built-in Bluetooth, BlueZ 5.87, PipeWire 1.6.8 and 1.6.9, WirePlumber 0.5.17 and 0.5.18. Other phones, systems and adapters are untested. Package names below are Arch names; the wizard names them but installs them with `pacman` only.

## What the wizard does

1. Checks the computer and shows the exact fix for anything missing, then asks before running it. Packages: `bluez bluez-utils pipewire wireplumber bluez-obex python-dbus python-gobject` and the tools `bluetoothctl busctl pactl pw-link pw-dump wpctl`.
2. Pairs the iPhone with `bluetoothctl` (you compare the passkey and tap Pair). The service finds the phone by its Bluetooth name, set in `config.toml` as `phone_name` (default `sparephone`): on the iPhone set Settings, General, About, Name to that. For texts, also turn on Show Notifications: Settings, Bluetooth, the (i) next to this computer.
3. Installs the call routing files (`bin/install-routing`) and restarts PipeWire and WirePlumber, which stops all sound on the computer for a moment. They keep call audio away from the computer's microphones, and the service refuses calls without them.
4. Installs and enables the service unit (`bin/install-service`), which runs while you are logged in. The unit is a copy that names this folder, so run `setup` again if you move the folder.
5. Installs the audio watch timer (`bin/install-audio-watch`, every 15 seconds). On WirePlumber 0.5.18 the phone's audio card does not return after the phone's Bluetooth reconnects; the timer repairs that. Until it has, calls are not possible, and a repair that restarts WirePlumber stops other computer audio for a moment.
6. Asks for the owner number (typed twice, hidden, and kept only in the 0600 config), the limits, and whether a closed lid keeps the laptop awake (`keep_awake`).
7. Shows the speech recognizer commands (see below). It installs and downloads nothing.
8. Places a test call to your second phone, sends three keypad tones and hangs up.

Start and stop the service with `sparephone start` and `sparephone stop`, and read it with `sparephone status`.

## The config file

`~/.config/sparephone/config.toml`, mode 0600 (the service refuses it otherwise), reread on every request. Only you edit it. The keys:

- `owner`, `allowlist` (`"owner"` or full numbers), `calls_per_hour` (default 4), `sms_per_hour` (default 10)
- `inbound_answer` (`off`, `allowlist` or `any`; default `off`)
- `opener`: the first sentence of every call, said by code (default "Hi, this is an AI assistant on a recorded line."). Set your own sentence here: one sentence, at most 120 characters, with the word AI and the words "recorded line", no digits ([SERVICE.md](SERVICE.md#the-opener))
- `auto_answer` (default `false`) and `greeting`
- `voicemail` (default `false`), `voicemail_max_s` (default 120) and `voicemail_silence_s` (default 4.0): record a message after the greeting; the greeting must say the message is recorded ([SERVICE.md](SERVICE.md#voicemail))
- `sms_body_access` (default `false`) and `mask_codes` (default `true`)
- `phone_name`, `fast_reconnect` and `keep_awake` (`off`, `plugged_in` or `always`)

State is in `~/.local/state/sparephone` and the control socket and audio sockets are in `$XDG_RUNTIME_DIR/sparephone`; `sparephone paths` prints the real folders. [SERVICE.md](SERVICE.md) describes every key and operation.

## Use it

```sh
bin/sparephone status
bin/sparephone call --wait                  # rings your second phone and follows the call; it prints an id first
bin/sparephone keys 123                     # in a second window, once you have answered
bin/sparephone hangup
bin/sparephone text "hello"                 # to the owner; the id it prints repeats a lost send safely
bin/sparephone texts --count 5
```

`call --wait` takes the event cursor from the dial, so the answer cannot be missed. Without `--wait`, `call` returns while the call is dialing and prints the `wait` command that follows it (`bin/sparephone wait call.active call.ended --id ID --since SEQ`). Every command has `--help` and `--json`. From a pip install, write `sparephone` for `bin/sparephone`.

Read the answer each time. A failure prints what happened and what to do next, and the exit code says which kind it was: `0` done, `1` refused by a rule (`blocked_by_policy` names the rule, such as `not_on_allowlist` or `emergency_number`; `rate_limited` means the hourly limit is used), `2` usage error, `3` the service is not reachable, `4` the outcome is unknown (check both phones, hang up by hand if a call may be up, and repeat with the same id only after checking), `5` not sent or failed. A reused id within 24 hours is a duplicate of the earlier result and never acts twice. Message bodies stay hidden until `sms_body_access = true`, and then `texts --body` shows them. The MCP server for your agent is `sparephone mcp`; see [MCP.md](MCP.md). The phone allows one text session, so use texts from one program at a time.

Keypad answers from the far side do not work: the phone does not pass key tones into the hands-free audio, so "press 1" is not offered. The pager takes spoken answers.

## Speech

For the voice agent and the pager, the recommended recognizer is Whisper, measured to answer in about 0.6 s with the `base.en` model (about 148 MB) on a 2017 two-core laptop:

```sh
pip install "sparephone[whisper]"
sparephone page --fetch-speech-model     # the only step that uses the network
sparephone page --check-speech
```

[SPEECH-LINUX.md](SPEECH-LINUX.md) has the details, [PAGER.md](PAGER.md) the pager, and [DEBUG.md](DEBUG.md) the debug switch.

## Limits to know

- The phone gives its hands-free link to one computer. Never run the Linux route and the Mac route together.
- If the Bluetooth link drops during a call, the iPhone can move the call to its handset, and the far side can hear the room.
- The service places real calls that ring a person and use plan minutes. Never test an emergency number: the service refuses them.
- Consent, recording and AI-voice rules depend on where you are. This is not legal advice.
