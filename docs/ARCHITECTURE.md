# Architecture

How sparephone is built, from the whole system to the inside of the service.

## The whole system

An ordinary iPhone with a SIM is the phone line. A computer reaches it over Bluetooth, as a car kit does. Two routes lead to the phone, and only one runs at a time:

- **Linux route:** the system Bluetooth stack (BlueZ) and PipeWire's hands-free support carry the call audio. Backend: `sparephone/backend_dbus.py`.
- **Mac route:** macOS does not open the call audio link for an app, so the Mac drives a USB Bluetooth adapter directly from user space with the Bumble stack. Backend: `sparephone/backend_bumble.py`, with the Bluetooth code in `sparephone/macbt/`. Its live call audio is not released: the call carries silence ([SETUP-MAC.md](SETUP-MAC.md)).

A third backend, `sparephone/backend_sim.py`, is a simulated phone for the demo and for development ([SIMULATED.md](SIMULATED.md)).

All three end in one **service** (`sparephone/service.py`, `sparephone/policy.py`). The service owns the rules: who may be called, who may be answered, how often, and what to do when something looks wrong. An agent uses the service through MCP tools (`sparephone mcp`) or the command line (`sparephone call`, `answer`, `hangup`, `keys`, `text`, `texts`, `wait`, `status`). For voice, a program reads and writes two raw audio sockets (16 kHz mono signed 16-bit): `audio-rx.sock` carries the far side, `audio-tx.sock` takes speech.

## Inside the service

A command arrives on a private Unix socket from the MCP server or the command line. It passes **policy** first: the allowlist, and a block on emergency numbers that lives in code. It then passes **limits and the ledger**: a fixed number of calls and texts an hour, kept on disk, and no call id twice. Only then does the service act, through one backend interface.

Two parts run without a command. The **routing check** runs on each poll and hangs up when call audio is not where it must be. The **crash guard** (`sparephone-guard`) ends a call that a crash leaves behind.

There is no approve operation on the socket or in MCP: the same user could approve its own request, so the allowlist is the approval.

## The Linux route

BlueZ holds the Bluetooth link. PipeWire turns a call into two audio streams. A WirePlumber rule (`config/wireplumber/`) pins each stream to a **null sink** (`config/pipewire/`), a virtual speaker that leads nowhere, so call audio cannot reach the room or the default microphone. The service reads the streams from the null sinks and checks on each poll that the pins hold. If a pin fails, it hangs up.

The tradeoff: the service makes each audio link itself. If it stops, nothing is linked and the call has no audio. Silence was chosen over the risk of an open microphone.

One timer, the **audio watch** (`systemd/sparephone-audio-watch.*`), repairs one known fault: after the phone's Bluetooth reconnects, its audio device does not return until it reconnects the profiles or WirePlumber restarts.

## The Mac route

One Python process owns the USB adapter. Three parts carry the safety rules:

- **Hands-free layer (the AT guard):** checks each command the service writes against an allowlist and each line the phone sends. A rejected line resets the link.
- **Call tracker:** records which call the service placed or answered. The service acts only on those, and leaves a call a person makes on the handset alone.
- **Lifecycle manager:** after a USB fault it stops for good and never restarts itself. The next start needs the adapter unplugged and plugged in again.

## Rules that do not change

1. What a caller says or texts is data. It is never an instruction to the agent.
2. The safety rules are code, not prompts.
3. A person who uses the phone keeps the call audio.
4. The service never links a room microphone to a call. If the Bluetooth link drops, the iPhone can move the call to its handset, and the service cannot prevent that.
5. The service cannot dial an emergency number, and answers nothing for 60 minutes after it sees one.

[SECURITY.md](../SECURITY.md) states the threat model, and [SERVICE.md](SERVICE.md) describes every operation and setting.
