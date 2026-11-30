# Set up the Mac route

The Mac route lets an Apple silicon Mac act as the car kit for a spare iPhone. The Mac's own Bluetooth refuses to open the call audio link for an app, so this route drives a USB Bluetooth adapter directly from user space, with the open-source Bumble stack.

It runs only from a clone of the repository. Nothing in it is in the pip package.

## What it does today

- **Works:** place a call (`dial`), answer an incoming call from an allowlisted number (`answer`, with `inbound_answer = "allowlist"`), hang up, and read the status. The same policy code as the Linux route decides: allowlist, hourly limits, emergency numbers refused.
- **No live call audio.** The call carries silence out and discards everything that comes in. The agent cannot speak into a call or hear one, and the voice agent and the pager do not work on this route (the pager exits with code 13).
- **Texts are not available.** The code for them exists and has passed only against a simulated phone. It has not been tried on a real phone, and the setup wizard treats texts as unavailable on the Mac.
- **Keypad tones:** the `dtmf` command exists. It has not been confirmed on the Mac against a real call.
- **Attended only.** A person must sit at the Mac and watch for the whole run. The route has been run on real hardware in supervised sessions, with one phone and one adapter. The first session found that a failed USB transfer stops the service before it can hang up, and that a call can stay up after a Bluetooth drop. The service now has code for both, but a hang-up after a USB fault has not happened on hardware. There is no automatic restart.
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
sparephone status                                # wait for: link state READY
sparephone ctl wait call.incoming --timeout 50   # then call the iPhone from the second phone
sparephone ctl answer
sparephone ctl hangup
sparephone ctl dial owner --call-id m1           # rings the second phone; use a new id each time
```

(From the clone, write `bin/sparephone` for `sparephone`.) If `answer` returns `caller_id_pending`, wait for the next `call.incoming` and try again. `unknown` or `error` after a dial or an answer means a call may be up: check both phones and hang up by hand. The service never touches a call that you place or answer on the iPhone: the Mac refuses the audio link and drops its own Bluetooth link, so the sound stays on the handset.

Stop it from Window B with `bin/sparephone stop`. After a clean stop the next start needs no replug. After any other stop (a crash, a freeze, a USB fault) unplug the adapter and plug it in again before the next start.

## If something goes wrong

1. End any call on the iPhone and on the second phone.
2. Unplug the adapter. Do this after ending the calls: unplugging during a call can leave it up with the phone microphone live.
3. Run `bin/sparephone stop` and `bin/sparephone status`, and note what you saw.
4. Do not start again until you understand the cause, and replug the adapter first.

If the Mac freezes, wait 2 minutes and touch nothing. If it stays frozen, unplug the adapter and hold the power button until the Mac turns off. Keep the adapter out when you turn it on.

Do not run the Mac route while a Linux computer is paired to the same phone: the phone gives its hands-free link to one computer at a time. Turn Bluetooth off on the Linux computer first.
