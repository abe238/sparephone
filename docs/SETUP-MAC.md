# Set up the Mac route

The Mac route lets an Apple silicon Mac act as the car kit for a spare iPhone. The Mac's own Bluetooth refuses to open the call audio link for an app, so this route drives a USB Bluetooth adapter directly from user space, with the open-source Bumble stack.

It runs only from a clone of the repository. Nothing in it is in the pip package.

## What it does today

- **Works:** place a call (`call`), answer an incoming call from an allowlisted number (`answer`, with `inbound_answer = "allowlist"`), hang up, and read the status. The same policy code as the Linux route decides: allowlist, hourly limits, emergency numbers refused.
- **Live call audio works on a real phone, with the line tools.** On a dialed call, call audio was ready 4.1 to 5.1 seconds after the call appeared. The far side heard a tone and a beep pattern sent by the Mac line tool (`bin/mac-phone linecheck tx`), and the receive tool (`linecheck rx`) recorded the far side for five minutes with every frame accounted for. Not yet run end to end on a Mac: the voice agent and the pager (the pager exits with code 13), and speech recognition on this route. Not tried: call waiting, wideband audio, the keypad pattern, the native pacer comparison.
- **Texts work on a real phone.** Listing, reading bodies, sending (the text arrived) and a read during a call were tried on one phone. The phone's notifications switch for the adapter must be on, or the first read is refused with advice. The first real send was reported "unknown" although the text arrived; that is fixed in code, and the fix has not been seen on hardware yet.
- **Keypad tones:** the `keys` command exists. It has not been confirmed on the Mac against a real call.
- **Attended only.** A person must sit at the Mac and watch for the whole run. The route has been run on real hardware in supervised sessions, with one phone and one adapter. The first session found that a failed USB transfer stops the service before it can hang up, and that a call can stay up after a Bluetooth drop. The service has code for both. One injected USB fault on hardware ended the call on both phones, with the phone confirming the hang-up in 0.20 seconds. An unplanned USB fault, probably caused by opening the Mac's own Bluetooth settings window while the service ran, stopped the link for good and needed a replug. There is no automatic restart.
- **The Mac can crash.** USB access from user space caused kernel panics on recent macOS in other projects. It did not crash in the runs here. Save your work first, sit at the Mac the first time, and never start the service unattended.

Consent, recording and AI-voice rules depend on where you are. This is not legal advice.

## What you need

- An Apple silicon Mac. The tested version is macOS 27.2.1; a macOS update voids the earlier probe stages, so run them again.
- Python 3.13, `git` and `ffmpeg` (the wizard offers `brew install python@3.13` and `brew install ffmpeg`).
- **One adapter: USB ID 2357:0604** (a TP-Link UB500, Realtek RTL8761BU). The code refuses any other adapter. Use the same USB port every time.
- The iPhone with a SIM, and a second phone. Its number is the owner number.
- The adapter firmware files `rtl8761bu_fw.bin` and `rtl8761bu_config.bin` from the linux-firmware repository. The wizard downloads them and checks their SHA-256 values.

Do not run as root. Do not let a browser or another program hold the adapter. Do not set `BUMBLE_SNOOPER`.

## Set up

```sh
git clone https://github.com/abe238/sparephone
cd sparephone
bin/sparephone setup
```

The wizard checks the Mac and fixes what is missing, with the commands shown first: the Python 3.13 environment under `mac/bumble-probe/.venv` (hash-pinned `pip install`), the Bumble copy (`mac/bumble-probe/vendor_bumble.py` takes Bumble tag v0.0.237 from a clone and checks every file against `mac/bumble-probe/bumble.manifest`), the firmware, and the probe stages. After you type `I UNDERSTAND` it runs the stages `preflight`, `stage-a`, `stage-b` and `pair` in the terminal, and you watch each one. Pairing needs you at the iPhone: compare the six digits and type `yes`. Then it asks for the owner number and the limits. `bin/sparephone doctor` runs the same checks and changes nothing.

If any stage ends without PASS, unplug the adapter before you do anything else. Ctrl-C does nothing while a USB call is stuck. [mac/bumble-probe/README.md](../mac/bumble-probe/README.md) describes each stage and the safety model.

To set up the config by hand instead, `bin/mac-phone setup` asks for the owner number twice (hidden) and writes `~/.config/sparephone/config.toml` with the owner as the only allowlist entry, 4 calls and 10 texts an hour, `inbound_answer = "allowlist"` and `auto_answer = false`. It never overwrites a file. `bin/mac-phone check` opens no USB and prints one PASS or FAIL line for each requirement.

## Run it

Use two Terminal windows, both in the repository folder.

Window A runs the service and stays open:

```sh
bin/sparephone start --i-understand-this-can-crash-the-mac
```

It runs the checks, then runs the service in the window, and refuses to run outside a terminal. If it asks, unplug the adapter, wait 5 seconds, plug it in and type `REPLUGGED`. Press Ctrl-C to stop it cleanly. Never force-quit it.

Window B takes the commands:

```sh
bin/sparephone status                            # wait for: link state READY
bin/sparephone wait call.incoming --timeout 50   # then call the iPhone from the second phone
bin/sparephone answer
bin/sparephone hangup
bin/sparephone call --id m1                      # rings the second phone; use a new id each time (or leave it out and one is made up)
bin/sparephone text "hello"                      # a text to the owner
```

If the voice loop (`mac/voice-loop/voice_loop.py`) drives the phone on another computer over ssh, the checkout on that computer must be the same version as this one: it runs `bin/sparephone wait`, `answer` and `hangup` there.

These commands talk to the running service and work with any Python 3.11 or newer, not only the probe's. (From a pip install, write `sparephone` for `bin/sparephone`.) `bin/sparephone mac status` is the Mac kit's own status (latch and checkpoints); `bin/sparephone status --json` is the service's. If `answer` returns `caller_id_pending`, wait for the next `call.incoming` and try again. `unknown` or `error` after a dial or an answer means a call may be up: check both phones and hang up by hand. The service never touches a call that you place or answer on the iPhone: the Mac refuses the audio link and drops its own Bluetooth link, so the sound stays on the handset.

Do not open the Mac's Bluetooth settings (System Settings, Bluetooth) while the service runs: it is the suspected cause of a USB fault that stopped the service and needed a replug (suspected, not proven).

Stop it from Window B with `bin/sparephone stop`. After a clean stop the next start needs no replug. After any other stop (a crash, a freeze, a USB fault) unplug the adapter and plug it in again before the next start.

## If something goes wrong

1. End any call on the iPhone and on the second phone.
2. Unplug the adapter. Do this after ending the calls: unplugging during a call can leave it up with the phone microphone live.
3. Run `bin/sparephone stop` and `bin/sparephone status`, and note what you saw.
4. Do not start again until you understand the cause, and replug the adapter first.

If the Mac freezes, wait 2 minutes and touch nothing. If it stays frozen, unplug the adapter and hold the power button until the Mac turns off. Keep the adapter out when you turn it on.

Do not run the Mac route while a Linux computer is paired to the same phone: the phone gives its hands-free link to one computer at a time. Turn Bluetooth off on the Linux computer first.
