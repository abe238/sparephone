# Set up the Mac route

The Mac route lets an Apple silicon Mac act as the car kit for a spare iPhone. The Mac's own Bluetooth refuses to open the call audio link for an app, so this route drives a USB Bluetooth adapter directly from user space, with the open-source Bumble stack.

It runs only from a clone of the repository. Nothing in it is in the pip package.

## What it does today

- **Works:** place a call (`call`), answer an incoming call from an allowlisted number (`answer`, with `inbound_answer = "allowlist"`), hang up, and read the status. The same policy code as the Linux route decides: allowlist, hourly limits, emergency numbers refused.
- **Live call audio works on a real phone, with the line tools.** On a dialed call, call audio was ready 4.1 to 5.1 seconds after the call appeared. The far side heard a tone and a beep pattern sent by the Mac line tool (`bin/mac-phone linecheck tx`), and the receive tool (`linecheck rx`) recorded the far side for five minutes with every frame accounted for. The voice agent and the pager have each completed a real call on a Mac. On a Mac without the Whisper ear, the pager exits with code 13 unless its ear is named. Not tried: call waiting, wideband audio, the keypad pattern, the native pacer comparison.
- **Texts work on a real phone.** Listing, reading bodies, sending (the text arrived) and a read during a call were tried on one phone. The phone's notifications switch for the adapter must be on, or the first read is refused with advice. The iPhone serves texts to one computer at a time: while another computer paired with the same phone holds them, this one gets none until that computer lets go. The first real send was reported "unknown" although the text arrived; that is fixed in code, and the fix has not been seen on hardware yet.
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

To set up the config by hand instead, `bin/mac-phone setup` asks for the owner number twice (hidden) and writes `~/.config/sparephone/config.toml` with the owner as the only allowlist entry, 4 calls and 10 texts an hour, `inbound_answer = "allowlist"` and `auto_answer = false`. Set `auto_answer = true` (and `voicemail = true` with a greeting that says the message is recorded) to have allowed calls answered with the greeting and a voicemail ([SERVICE.md](SERVICE.md#voicemail)). Every call opens with the opener, "Hi, this is an AI assistant on a recorded line." unless you set your own sentence with `opener = "..."` in the same file ([SERVICE.md](SERVICE.md#the-opener)). It never overwrites a file. `bin/mac-phone check` opens no USB and prints one PASS or FAIL line for each requirement.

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

## The pager's ear on a Mac: install Whisper

For the pager, install the Whisper ear. Parakeet and Parakeet Ultra are for free conversation (the voice agent), not for the pager: they cannot take the page's phrases as hints, and on a real page call Parakeet wrote "Raw back", "Well back" and "More back" for the word "rollback" (Ultra: "Broadback", "Go back") until the pager gave up, while Whisper with the page's phrases heard it every time. The voice agent keeps whatever `stt` gives (Parakeet Ultra once it is set up, else Parakeet); the pager has its own setting, `pager_stt`, default `"auto"`: Whisper when its package and model are here, else whatever `stt` gives (Ultra or Parakeet), with a warning.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install faster-whisper
bin/sparephone page --fetch-speech-model      # the only step that uses the network, about 148 MB
bin/sparephone page --check-speech            # must say stt=whisper
```

Until Whisper is here, `page --check-speech` prints the warning and exits 13. Naming an engine (`pager_stt = "parakeet"`) accepts that choice and the exit code is 0. Details: docs/SPEECH-LINUX.md, "Recommended: Whisper".

While a call is up the Parakeet ear keeps itself warm: a short job of silence about every four seconds when it has been idle, so the first turn is not the slow one. It runs only during a call and never ahead of a real transcription. `voice --check` also times the ear: it runs the test clip twice and, for the Parakeet ear, fails if the second run takes more than 2 seconds (other ears have both times printed and are not failed on time).

## Parakeet Ultra: the recommended ear for conversation

Parakeet Ultra is the ear to use for conversation on an Apple silicon Mac, and `stt = "auto"` in `voice.toml` picks it first once the helper is built and the model is fetched (`sparephone voice --fetch-ultra`). A small Swift helper runs it on the Mac's Neural Engine through FluidAudio. On identical saved turns it was about as accurate as the MLX Parakeet, but it once drifted into another language on a short answer (it wrote "des" for a bare "Yes"), which the MLX Parakeet never did; during a live call it answered in about 0.1 s against about 1.2 s. It never stalled, because the Neural Engine is free while a local model uses the GPU, where the MLX ear needed a keep-warm job to avoid stalls of several seconds. On the bench's 120 silence and noise clips it returned no text on any of them, and on 180 free-speech clips its word error rate was about 1.2% (replayed through this engine, not only the bench program). The pager keeps its own ear: Whisper unless `pager_stt = "ultra"` names Ultra. Linux and Intel Macs are unchanged: `auto` never picks Ultra there.

Credit and license. The model is parakeet-ultra by [Moondream](https://huggingface.co/moondream/parakeet-ultra), a further training of [NVIDIA parakeet-tdt-0.6b-v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3), converted to Core ML and quantized by [FluidInference](https://huggingface.co/FluidInference/parakeet-ultra-coreml). Each of the three model pages states the [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) license. The weights are not part of sparephone and are not covered by its Apache 2.0 license: you download them yourself (`voice --fetch-ultra` does it from Hugging Face at your command), and sparephone never redistributes them. FluidAudio, the library the helper links, is Apache 2.0. Naming these projects is credit, not a claim that any of them endorses sparephone.

One-time setup, in this order. Nothing is downloaded during a call.

1. Build the helper (needs the Xcode command line tools and network once, to fetch FluidAudio 0.17.7, which is pinned):

   ```
   cd mac/ultra-stt && swift build -c release
   ```

   The binary is `mac/ultra-stt/.build/release/ultra-stt`. To keep it elsewhere, set `ultra_helper` in `voice.toml`.

2. Fetch the model (the one step that uses the network; it is about 632 MB, so have 1 GB free):

   ```
   bin/sparephone voice --fetch-ultra
   ```

   It downloads `FluidInference/parakeet-ultra-coreml` at the pinned commit `95eaa59a39d4394f047a4dc5cce480388a60d1b6` (never the latest), checks the size and sha256 of every file against a list kept in sparephone, and puts them in `<state folder>/models/parakeet-ultra` (or where `ultra_model` in `voice.toml` points; the folder must be named `parakeet-ultra`). It writes the marker file FluidAudio wants last, so an interrupted fetch never looks complete: run the command again and it keeps the good files and finishes the rest. If the model is already there it says so and changes nothing. It prints one line per file, refuses to run off an Apple silicon Mac, and no call or engine start ever runs it.

   By hand instead: put those files yourself in a folder **named `parakeet-ultra`** that holds `Encoder.mlmodelc`, `Decoder.mlmodelc`, `JointDecisionv3.mlmodelc`, `Preprocessor.mlmodelc` and the two vocabulary files, plus a marker file that names the commit (create it if your download did not):

   ```
   printf '95eaa59a39d4394f047a4dc5cce480388a60d1b6' > parakeet-ultra/.fluidaudio-revision
   ```

   Then either put the folder at `<state folder>/models/parakeet-ultra` or point `ultra_model` at it (an existing copy is fine).

3. Nothing to name: with `stt = "auto"` (what `sparephone voice --write-default-config` writes) the agent picks Ultra at the next start, because the helper and the complete model folder are in place. Set `stt = "ultra"` only to insist on it, so that a setup that stops working is an error instead of a move to Parakeet. Paths in `voice.toml` are needed only when you keep the helper or the model somewhere else:

   ```
   # stt = "ultra"                                  # optional: insist on Ultra, never move to another ear
   # ultra_model = "~/somewhere/parakeet-ultra"    # only when the folder is not in the state folder
   # ultra_helper = "~/somewhere/ultra-stt"        # only when the helper is not where the build puts it
   ```

4. Check with no call and no service: `bin/sparephone voice --check` must say `stt=ultra (auto; the fastest ear here: Parakeet Ultra on the Neural Engine, ready to run; Parakeet Ultra helper ready, model loaded in 0.2 s)`, then pass the speech self check: a 1 second test tone goes through the same speech to text path a call uses (open, feed, finish, poll, on a thread other than the one that built the engine) and a two word sentence goes through text to speech. The tone proves the engine ran without error and answered in time; it does not check that it heard any words (no spoken clip ships). A speech engine that fails prints `FAIL:` with the engine and the exception's type name, `--check` exits 1, and the agent refuses to start. This is also what catches `tts = "auto"` on a Mac settling on a speech server that is not running. The same check then asks the language model one short fixed question and passes when the first text is back within `brain_timeout_s` (`ok: brain claude (...) answered, first text in 0.8 s (one short request that carries the call's instructions)`); a model that is not reachable is a `FAIL:` line too, and the agent refuses to start (docs/SERVICE.md). With `stt = "ultra"` named, a missing helper or model says `not available: ultra (...)` and why, and it never falls back to another engine. With `auto`, an Ultra that is not set up at start is left out and the next ear (Parakeet) is used. When the helper and the model are in place but the helper does not become ready, the start waits up to the ready timeout (120 s), then uses the next ear, and the start line says so; an Ultra that is set up but then fails the self check refuses the start the same way a named one does.

How it behaves: the agent starts the helper once and waits for its ready line at start (so a bad setup shows in `--check`, never on the first sentence). If the helper dies during a call it is restarted once (within 10 seconds) and the same utterance is tried again. If it stalls, or answers with an error, that turn is an error and nothing is tried twice; a stalled helper is replaced before the next utterance. A failed turn is always an error, never an empty answer. The helper exits when the agent does. It prints no words to its log; the debug log (`sparephone debug on`) records them like any other engine's. The first load on a machine can take several seconds while Core ML compiles the model; later loads take about a second. Audio shorter than a tenth of a second counts as nothing heard and never reaches the helper. The helper pads an utterance shorter than one second with silence, because FluidAudio refuses audio under about a quarter second.

## If something goes wrong

1. End any call on the iPhone and on the second phone.
2. Unplug the adapter. Do this after ending the calls: unplugging during a call can leave it up with the phone microphone live.
3. Run `bin/sparephone stop` and `bin/sparephone status`, and note what you saw.
4. Do not start again until you understand the cause, and replug the adapter first.

If the Mac freezes, wait 2 minutes and touch nothing. If it stays frozen, unplug the adapter and hold the power button until the Mac turns off. Keep the adapter out when you turn it on.

Do not run the Mac route while a Linux computer is paired to the same phone: the phone gives its hands-free link to one computer at a time. Turn Bluetooth off on the Linux computer first.
