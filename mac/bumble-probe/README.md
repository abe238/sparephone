# bumble-probe

A staged, supervised test program. It makes a Mac act as a Bluetooth hands-free unit (HFP "HF" role)
for an iPhone, from user space, through a USB Bluetooth adapter driven by Google Bumble. The goal is
narrow: pair once with a human confirming, answer ONE incoming cellular call, and prove two-way
call audio. It is a probe to learn whether the approach works, not a product.

Target setup: Apple silicon Mac, macOS 27.2.1, Python 3.13, TP-Link UB500 (Realtek RTL8761BU, USB
2357:0604), iPhone 7 on iOS 15, Bumble v0.0.237.

It ran against the real adapter and phone once, supervised, on 2026-11-27: firmware load, the audio
channel, pairing, and two 60 second calls (CVSD and mSBC) with audio both ways and no crash of the
Mac. The numbers and the four fixes that run needed. Parts of the
"What is NOT verified" list below were written before that run and are kept as the list of what one
run cannot settle: read each item as "seen once" at best, not as proven.

## Safety model

USB access from user space on recent macOS has caused kernel panics in other projects (libusb issue
1762, BTstack PR 758). So every USB stage is a separate run that a person watches.

- Stages run in order and each refuses to start unless EVERY earlier stage left its PASS marker:
  `preflight`, `stage-a`, `stage-b`, `pair`, `call`. Starting a stage clears its own marker and all later
  ones, so a rerun (or a failed rerun) of an early stage invalidates everything after it. Consequence:
  rerunning `preflight` removes the `pair` marker while the bond in `keys.json` persists, and `pair` then
  refuses ("a bond already exists"). To pair again, delete `keys.json` in the state directory on purpose
  and have the phone forget the device first. The preflight
  marker records the macOS build (`sw_vers -buildVersion`); a later stage refuses if the build differs,
  because a point release resets the USB evidence.
- Every stage that opens USB needs `--i-understand-this-can-crash-the-mac`.
- Refuses to run as root (auto-detach of a kernel driver as root reaches the same IOKit call as a
  device reset).
- Bundled libusb 1.0.26 (from `libusb-package`) is loaded first, `usb1.loadLibrary` must return True,
  the version must read 1.0.26, and `lsof` must show no Homebrew libusb mapped. Bumble's own loader
  is replaced by a no-op because it ignores that return value.
- The adapter is opened by index or bus-port moniker, never `usb:2357:0604`, because the VID:PID form
  opens every USB device on the bus to read serial numbers. `--usb-moniker` is checked against an
  allowlist (`usb:<index>` or `usb:<bus>-<port>[.<port>...]`; any spec containing a second colon, a
  `!`, or anything else is refused), and the `USBDevice.open` wrapper refuses any device that is not
  2357:0604 (descriptor reads only, no I/O).
- `BUMBLE_SNOOPER` in the environment is refused: a snoop file would hold call audio and link keys.
- A checkpoint line is written and fsynced (`F_FULLFSYNC`) BEFORE `USBContext.open`,
  `USBDevice.open`, `claimInterface`, `setInterfaceAltSetting`, `releaseInterface`, handle `close`,
  `USBContext.close` and the first transfer submit of each type. The checkpoint file is
  `<state dir>/checkpoints.log`. After a crash, its last line names the call that was in flight.
  These are wrappers installed by `probe/usbguard.py`; the vendored tree is never edited.
- `resetDevice`, `detachKernelDriver` and `clearHalt` raise an exception that is
  deliberately not a `usb1.USBError`. libusb auto-detach is disabled by hiding the capability.
- `setConfiguration` is let through for the single value 1 only. The wrapper first reads the live
  configuration: 0 gets a checkpoint line and the write, 1 skips the write, and any other value, a failed
  read or a failed write raises the same non-`USBError` exception, so Bumble (which treats a failed read as
  0 and only logs a failed write) cannot go on to claim interfaces. It was fully forbidden at first; the
  first look at the real adapter (2026-11-27) showed macOS leaves it unconfigured, with no interface to
  claim, because no macOS driver matches it.
- Ownership is read from `ioreg` twice around every open, by the stages and by the service alike. Just
  before USB is enabled, the preflight rule below runs again (a preflight PASS may be hours old). Just
  after the transport opens, before any firmware is sent, this process (by pid) must be the
  `UsbExclusiveOwner` of the device and of every interface it claimed (interface 0, plus interface 1 with
  `+sco`); libusb 1.0.26 can return an open handle without exclusive access. Either failure stops there.
- USB cannot be opened by accident: `USBContext.open` and `USBDevice.open` raise until a stage runner
  calls `enable_usb`. The stage-runner tests do call it (on fakes), with libusb poisoned underneath.
- Each stage has a hard watchdog on its own thread (`os._exit` after the deadline) and a SIGINT
  handler: the first Ctrl-C gives the stage a short grace period (8 seconds in `call`, so it can send
  `AT+CHUP`), cancels it, closes the transport once (8 second timeout) and exits; a hard exit follows
  after 20 seconds in any case, and a second Ctrl-C exits at once. Python cannot run a signal handler
  while the main thread is inside a hung libusb call (open, claim, alternate-setting switch), so Ctrl-C
  does nothing there and only the watchdog (up to 720 s in `call`) ends the process. Do not rely on Ctrl-C
  for a stuck USB call; unplug the adapter instead.
- After ANY exit that is not a PASS, unplug the adapter before running anything else. A watchdog or hard
  exit cannot send HCI_Write_Scan_Enable(0), so a controller that was discoverable can stay discoverable
  until it loses power. On a normal failure the stage switches scanning off before it closes the transport.
- Operator questions (the two yes/no answers after a call) are asked AFTER the transport is closed and the
  watchdog is stood down, on a daemon thread, so the adapter is never held while a person types and a
  pending `input()` cannot keep the process alive.
- Logging is capped at INFO (`logging.disable(DEBUG)`), because Bumble's DEBUG output includes call
  audio hex and caller ID. Bluetooth addresses and phone numbers are masked to their last two
  characters in everything printed or logged.
- Audio lives only in memory. It is never written to disk or logged.
- The program cannot dial. Every AT command passes `check_at()` in `probe/hf.py`, a full-match
  allowlist: `AT+BRSF`, `AT+BAC`, `AT+CIND=?`, `AT+CIND?`, `AT+CMER=3,,,1`, `AT+BCS`, `ATA`, `AT+CHUP`,
  `AT+VGS=0..15`. `ATD`, `AT+BLDN`, `AT+BVRA`, `AT+CHLD` and everything else raise before reaching the
  wire. Features that would make Bumble send other commands (three-way calling, enhanced call
  control, voice recognition, HF indicators) are not advertised. No websocket control block exists.
- Pairing (no auto-accept): `pair` refuses to start unless stdin is a terminal (a `yes` piped
  in is not a human comparing digits). Numeric comparison only, the operator must type `yes` after
  seeing the six digits, Just Works / passkey / PIN are refused, one device only, the window is at
  most 120 seconds, the link key must be authenticated. After pairing the adapter is never
  discoverable again: failing to switch discoverable or connectable off is a FAIL, not a PASS. The
  adapter accepts a connection only from the bonded address, and in `call` EVERY connection (incoming or
  outgoing) must pass authentication with the stored key and be encrypted before its hands-free channel
  is used, because a Bluetooth address is not a secret. The `call` stage installs a policy that refuses
  any new pairing.
- Hardening of the HF side: the AT read buffer is capped at 4 KiB; the `AT+CIND=?` answer is validated in
  its PARSED form (plain digits only, ranges at most 16 wide, at most 16 indicators), because Bumble's
  tokenizer strips spaces and `int()` accepts underscores; responses are routed to a command only on an
  EXACT code match (Bumble's own substring test lets a peer line with code `A` or empty answer `ATA`);
  both response queues are capped at 64 and one command accepts at most 32 response lines; every
  command also has an overall deadline (4 times its per-line timeout); one unparseable line fails the
  run instead of wedging the reader; a Bumble "HFP-HF protocol failed" log line or an early end of
  `HfProtocol.run()` is a FAIL. If the guard trips while a call is up, `AT+CHUP` is written before the
  link is dropped, and the final hang-up is attempted whenever the channel is still open.
- The audio link: the beep, the echo and the measurement window start when the call becomes ACTIVE (the
  `call` indicator), not when the audio link comes up, because the iPhone may send its ring tone over the
  link before the answer. At most 2 audio link-ups are accepted; a third ends the call. A new link
  cancels the old one's output task, so there is never more than one sender.
- State lives in `~/.local/state/sparephone-bumble` (mode 0700, override with `--state-dir` or
  `SPAREPHONE_BUMBLE_STATE`). Any directory inside a git checkout, or inside this folder, is refused.
  The key store is `keys.json` (mode 0600, umask 077, mode verified).

## Layout

```
requirements.txt        hash-pinned third-party set (nothing else may be added)
vendor_bumble.py        copies bumble/ out of a clone of tag v0.0.237 into vendor/ (git-ignored)
bumble.manifest         sha256 of every vendored file (committed)
config.example.json     copy to <state dir>/config.json and fill in
run.sh                  runs the venv interpreter with bytecode off
run_tests.py            full test run with a before/after git status guard
probe/                  the program: util, boot, usbguard, preflight, stages, hf, audio, msbc,
                        pairing, verdict, cli
tests/                  stdlib unittest, never opens USB
```

## Setup

```sh
cd mac/bumble-probe
python3.13 -m venv .venv
.venv/bin/pip install --no-deps --only-binary=:all: --require-hashes -r requirements.txt

# Bumble 0.0.237 is not on PyPI (newest there is 0.0.236). Vendor it from a clone of the tag.
git clone https://github.com/google/bumble /somewhere/untrusted-bumble
git -C /somewhere/untrusted-bumble checkout v0.0.237
python3.13 -I vendor_bumble.py /somewhere/untrusted-bumble     # checks commit 34def7f1... and the manifest
```

`vendor_bumble.py` reads files from git objects (never the working tree), refuses any commit other
than `34def7f112f970cf1cb46233b8b71d6af1ba9f81`, and refuses any file whose sha256 is not in
`bumble.manifest`. At every run the program verifies `vendor/` again: a modified, missing or extra
file (including `__pycache__`) is refused, and `bumble.__file__` must resolve inside `vendor/`. Note
that the manifest was generated from the same tag, so it proves "matches the tag", not "reviewed".
Run Python with `-B` (`run.sh` does) so no stale bytecode appears.

Firmware (not distributed here): obtain `rtl8761bu_fw.bin` (and optionally `rtl8761bu_config.bin`)
yourself, put them in `<state dir>/firmware/`, compare them with linux-firmware, then write their
sha256 into `<state dir>/config.json` (see `config.example.json`). Missing expected hashes are a
preflight FAIL. Unplug every other USB device that you can.

Optional, only if you decide so yourself: Bumble's macOS notes mention
`sudo nvram bluetoothHostControllerSwitchBehavior="never"`. This program only READS that variable
and never writes nvram.

## Running the stages

All commands run from `mac/bumble-probe`. `--state-dir` may come before or after the stage name.

```sh
./run.sh preflight
./run.sh stage-a --i-understand-this-can-crash-the-mac
./run.sh stage-b --i-understand-this-can-crash-the-mac
./run.sh pair    --i-understand-this-can-crash-the-mac
./run.sh call    --i-understand-this-can-crash-the-mac            # add --codec cvsd to force CVSD
```

1. `preflight` opens no USB device. It checks: not root; macOS version (logged); the vendored tree;
   the bundled libusb (forced, version, loaded image); via read-only `ioreg` that exactly one 2357:0604
   adapter is attached, that no program owns it or any interface exclusively (`UsbExclusiveOwner`), that
   no driver or user client sits under an interface (`"allow_interface_children": true` in config.json
   overrides this one rule), that its configuration is none, 0 or 1, and which other USB devices are
   present. A program holding a non-exclusive device-level user client (Chrome and Electron apps open one
   on every USB device at startup) is allowed and named in a NOTE line; firmware files and their sha256 against your config; an ffmpeg mSBC round trip;
   and whether `bluetoothHostControllerSwitchBehavior` is set. It also derives the bus-port moniker
   and stores it in its marker. Override with `--usb-moniker usb:0` if the derivation is wrong.
2. `stage-a` opens the transport WITHOUT `+sco`, loads firmware through Bumble's Realtek driver with
   `BUMBLE_RTK_FIRMWARE_DIR` pointing at your dedicated directory, requires the `loaded FW image` log
   line (and no "not found" warning), prints the controller version and supported codecs, and closes.
   If the adapter already holds firmware the line is absent and the stage FAILs: unplug and replug
   the adapter, then rerun stage-a. Later stages do not need that line; they require that the
   controller version equals the one stage-a recorded.
3. `stage-b` opens with `+sco=0`, which by itself claims the audio interface and switches its
   alternate setting at open, holds 5 seconds, and closes. No phone involved. It FAILs unless the
   wrappers actually saw the second claim and a nonzero alternate setting.
4. `pair` makes the adapter discoverable as "sparephone Mac Test" for at most 120 seconds. On the phone
   choose it in Settings, Bluetooth, compare the six digits, then type `yes` here.
5. `call` connects to the bonded phone in either direction, runs the service level connection
   (offering mSBC and CVSD), sends `AT+VGS=15`, waits up to 180 seconds for one incoming call, answers
   after the second RING, runs at most 60 seconds, then sends `AT+CHUP`. During the call you hear a
   one second 440 Hz beep, then your own voice returns two seconds late. Speak during the echo.
   Place the call from another phone. Then it prints the verdict, closes the adapter, and asks two
   yes/no questions. Run it the first time with `--codec cvsd` (the best-trodden path), then without.
   `--wait` is capped at 180 and `--max-call` at 60. `--sco-alt N` is an opt-in override of the USB
   alternate setting Bumble would pick (it picks 6, else 1, for transparent links; some Realtek parts are
   reported to prefer 3; unverified), applied from this program and never in the vendored tree.
   The result goes to `<state dir>/call-result.json` (verdicts, check names, codec, alt setting and
   your two answers; no audio and no phone numbers).

PASS means, all measured over the call window (from the call becoming active to its end): an eSCO link
came up (a rejected accept command or a failed link reports its HCI status in the log and the check
detail); codec and USB alternate setting were observed; inbound audio arrived continuously (at least
3 s and at least 80 percent of the call length, longest gap at most 1 s INCLUDING the time before the
first and after the last packet, at most 5 percent bad-status packets, at least half the nominal rate);
for mSBC the framing is healthy (units were rebuilt and at most 5 percent of bytes were dropped in
resyncs; resyncs, sequence gaps and dropped bytes are reported); decoded inbound audio has at least
three 100 ms windows above an RMS floor of 200 LSB after the beep period ("link up but silence" and
"decode failed" are FAILs); the audio link count is sane (1 or 2, air mode matches the codec); at
least half the expected outbound packets (judged against the call length) were completed by the USB
layer; the outbound queue stayed under 80 packets (about 0.6 s, so the echo delay is not drifting); the
HF loop stayed alive with no guard trip and no "HFP-HF protocol failed" line; and the call was answered
and hung up cleanly. These thresholds are first guesses (`probe/verdict.py`), not measurements.

## The mSBC parameter set

Bumble ships no codec and no HFP framing. Its `ESCO_MSBC_T1/T2` sets assume the controller
transcodes mSBC. This program does the codec on the host (ffmpeg through pipes), so
`ESCO_MSBC_TRANSPARENT` in `probe/hf.py` starts from T2 and changes exactly these fields:

| Field | T2 | Here | Why |
|---|---|---|---|
| transmit_coding_format | MSBC | TRANSPARENT | air data is passed through untouched |
| receive_coding_format | MSBC | TRANSPARENT | same |
| input_coding_format | LINEAR_PCM | TRANSPARENT | the host sends 60-byte coded units, not PCM |
| output_coding_format | LINEAR_PCM | TRANSPARENT | same |
| input_bandwidth | 32000 | 8000 | 32000 is the PCM rate of a controller that transcodes; with transparent data the host path carries the air rate |
| output_bandwidth | 32000 | 8000 | same |

Packet types, max latency 0x000D, retransmission effort and the 60-byte frame size are T2's. These values were checked on 2026-11-27 against the `BT_CODEC_TRANSPARENT` branch of
`hci_enhanced_setup_sync` in the Linux kernel (`net/bluetooth/hci_conn.c`): coding format transparent,
bandwidth 8000, coded data size 16, frame size 60, and transport unit size 0 when the data path is
HCI. They have never met the RTL8761BU. The legacy
(non-enhanced) accept path sets the transparent air coding in `voice_setting` too, so it cannot
silently come up as CVSD. The controller's answer to the accept command is observed: a rejection is
logged with its HCI status, recorded for the verdict, and retried once with the other command. The
legacy command is sent first, because that is what the Linux kernel sends when it accepts an audio link
(`sco_conn_defer_accept` in `net/bluetooth/sco.c`: bandwidth 8000, max latency 0x000D, retransmission
effort 2, transparent air mode in the voice setting), and Linux is the setup known to work with this
adapter and phone. The enhanced command is the fallback. The codec is taken from the AG's own `+BCS` line, not from Bumble's `active_codec`,
which is only updated after the `AT+BCS` answer has been consumed.

Framing (`probe/msbc.py`): a 60-byte unit is H2 header `01 xx` (xx cycles 08, 38, C8, F8), a 57-byte
mSBC frame starting `AD`, one padding byte. Units are rebuilt from SCO packets of any size (the
adapter delivers 24-byte packets on alternate setting 1) and the reassembler resynchronizes after
loss. The echo re-sends the caller's received frames with fresh H2 headers, so no live codec is
needed; only the beep (encoded before the call) and the after-call analysis use ffmpeg.

## Tests

```sh
.venv/bin/python -B run_tests.py
```

stdlib `unittest`; never opens USB; writes only to temporary directories; compares
`git status --porcelain --untracked-files=all` before and after and fails on any change; because git
cannot see the git-ignored `vendor/` and `.venv/`, it also compares a stat fingerprint of both. The
tests that exercise the USB guards and the stage runner poison libusb's `libusb_init`, `libusb_init_context`, `libusb_open`
and `libusb_claim_interface` first, and the subprocess CLI test puts a tripwire `usb1` package first on
the child's path, so a regression in a guard fails the test instead of touching this Mac's USB bus.

Covered: mSBC framing and reassembly (24-byte packets, random sizes, loss, resync, bad status); a real
ffmpeg round trip (tone, encode, H2, 24-byte chop, reassemble, decode, RMS); the AT allowlist
including dial strings; the `+CIND` and buffer caps; eSCO field differences; the pairing delegate
(auto-confirm and wrong methods refused, typed yes required, second device refused); stage ordering
and the danger flag (including a real subprocess run of the CLI); manifest verification (modified,
extra, missing, `.pyc`); usb guards (checkpoint before call, forbidden calls raise, USB cannot open,
auto-detach hidden, watchdog, SIGINT) on fakes; the verdict logic (silence is a FAIL); the echo
delay; key store mode 0600 and round trip through Bumble's own `JsonKeyStore`; and in-process
integration on Bumble's virtual controller: the `pair` stage body (typed yes, numeric comparison,
bond stored mode 0600), and the `call` stage body (connect, service level connection, `AT+VGS=15`
seen by the gateway, two RINGs, automatic ATA, indicators, `AT+CHUP`, in both connection directions), and
the sco_request, accept command, sco_connection and engine wiring for both codecs on a real Bumble
`Device` (the gateway sets up an eSCO link, the virtual controller completes it at HCI level, and the
verdict is FAIL because no audio can flow); plus stage ordering across all earlier markers and the macOS
build, the moniker allowlist, the adapter-only open check, stage-runner ordering (close, then watchdog
stand-down, then operator questions) on fakes, and the parsed `+CIND`, exact routing, queue-cap and
hang-up-on-guard-trip logic.

The virtual controller cannot carry SCO data (it drops synchronous data packets and reports zero
lengths in Synchronous_Connection_Complete) and does no link-key authentication (it always runs a
fresh pairing). The tests say so and do not fake either.

## What is NOT verified until a real adapter and phone are used

- Every USB operation. That libusb 1.0.26 survives claiming interface 1, switching it to an alternate
  setting with live isochronous endpoints, and submitting isochronous transfers on macOS 27.2.1. The
  panic class from libusb 1762 and BTstack 758 is exactly there.
- That the usb1 wrappers intercept a real `USBDeviceHandle` (they are tested on stand-ins; the real
  class binds `close` per instance, which the wrapper handles by wrapping the instance).
- The `ioreg` parsing against real adapter output (tested on synthetic plists and one captured record),
  the location id to bus-port derivation, and that no driver object sits under the adapter at rest.
- The check after the open: the `UsbExclusiveOwner` text format ("pid N, Python") was seen on the real
  adapter (2026-12-01) while the service held it, but the check itself, and that `ioreg` shows the
  ownership as soon as the open returns, have run only on synthetic plists.
- Firmware loading on the real adapter, the exact log line, and that the file hashes you supply are right.
- That the RTL8761BU accepts the transparent eSCO parameter set (8000 host bandwidth and transport unit size 0, as in the
  Linux kernel source), which alternate setting it
  selects (alt 1 with 24-byte packets is reported, not seen; alt 3 may be better on this part, hence
  `--sco-alt`), and that SCO data flows both ways. The virtual tests prove the wiring only: the virtual
  controller ignores the parameters and reports air mode 0.
- That `setConfiguration(1)` works and is harmless on this macOS. Seen on the real adapter: macOS leaves
  it unconfigured (no interfaces and no `kUSBCurrentConfiguration` in `ioreg`), so every USB stage
  starts by setting configuration 1. Preflight says so, and fails only on a configuration other than
  0 or 1. The call itself is unit-tested on fakes only.
- That a non-exclusive user client is harmless. Seen on the real adapter (2026-12-01, macOS 27.2.1):
  Google Chrome and Electron apps keep a device-level user client on every USB device; with the service
  already holding the adapter, Chrome attaching did not break the link. Starting next to one is not
  measured; the check after the open is what proves this process got exclusive access.
- How the iPhone's in-band ringing behaves: whether it opens the audio link before the answer, whether it
  closes and reopens it at the answer (2 link-ups are accepted), and how much of the beep a late
  cellular audio path would clip. The beep starts 0.3 s after the call becomes active.
- Per-packet isochronous status on the outbound side: `outbound_completed_by_usb` counts transfers that
  completed, not the status of each isochronous packet inside them. Inbound per-packet errors are
  reported separately as `iso_errors`.
- That the iPhone opens the audio link within 1 s of the call becoming active: the continuity gap check
  counts the time from call-active to the first inbound packet, so a later start is a FAIL even if the
  audio is fine afterwards.
- That the output pacing is not drifting beyond what the queue check can see (the output clock is the
  wall clock, not slaved to inbound).
- That the instance-level wrap of `sco_transfer_callback` counts real outbound completions.
- That Python pacing of one 60-byte unit per 7.5 ms is steady enough, and that the unbounded Bumble
  sink queue stays small.
- Decoding real, lossy mSBC (there is no packet loss concealment; lost frames just shorten the audio).
- The iPhone side: that it shows and keeps "sparephone Mac Test", completes numeric comparison with
  Bumble's Classic SSP, connects hands-free, negotiates mSBC (`+BCS`), reports indicators Bumble's
  parser accepts, honors `AT+VGS=15`, sends RING and `+CIEV` as assumed, accepts `ATA` and `AT+CHUP`.
  Bumble's issue 668 (iPhone RFCOMM credits) is not known to be fixed in this tag.
- Link-key authentication and encryption on reconnect, and the connect/accept race, on a real controller.
- SIGINT and watchdog behavior with a real, stuck libusb call (tested with fakes only).
- The PASS thresholds in `probe/verdict.py`.
- The CVSD path (`--codec cvsd`) end to end.
- That a separate `call` process finds the bond: tested through Bumble's `JsonKeyStore` on the
  virtual controller, not across a real adapter address.
- The vendored Bumble code beyond the written assessments: nobody has read all of it.

## Licenses

- Bumble: Apache License 2.0, Copyright Google LLC. It is vendored at run time into `vendor/` by
  `vendor_bumble.py`, never committed here. If you redistribute a copy, include Bumble's LICENSE.
- Realtek firmware: Realtek's, under its own terms (see linux-firmware). Not distributed here.
- ffmpeg: used as an external program, not distributed; its license depends on your build.
- Pinned third-party packages keep their own licenses (click, cryptography, cffi, pycparser,
  platformdirs, prompt_toolkit, wcwidth, pyee, typing_extensions, websockets, pyserial,
  pyserial-asyncio, libusb1, libusb-package (bundles libusb, LGPL), importlib_resources, pyusb).
