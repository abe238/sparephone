# Security

Sparephone controls a real phone line. A flaw can place an unwanted call, answer a call it must not answer, or expose call audio. Report such a flaw privately.

## How to report

Use GitHub's private vulnerability reporting on the public repository: open the repository's **Security** tab and choose **Report a vulnerability**. Do not post details in a public issue. If the Security tab shows no such button, open a public issue that says only "security report, please open a private channel".

Include:

- What you saw and what you expected.
- The route (Linux or Mac), your phone model and iOS version, your computer and system, and on a Mac the adapter.
- The version (`sparephone --version`) or the commit.
- The steps to repeat it, and whether it needs a live call.

Never send phone numbers, Bluetooth addresses, recordings, message text or config files. The service masks numbers and addresses to their last two characters in its logs; do the same. In examples use the fictional numbers 555-0100 to 555-0199.

This is a small project. It has no response deadline and no bounty. Only the latest release is supported.

## Threat model

The agent is untrusted. So is everything that reaches it from the phone.

- **A caller or a text is data, never an instruction.** What a caller says or a message contains is handed to the agent as untrusted content. Message bodies are hidden unless the owner sets `sms_body_access = true`, and one-time codes in bodies are masked unless the owner turns `mask_codes` off.
- **The rules are code.** They live in `sparephone/policy.py` and `sparephone/service.py`, not in a prompt: only allowlisted numbers can be dialed or texted; emergency and short numbers are refused whatever the allowlist says (and after one is seen the service answers nothing for 60 minutes); calls and texts are limited per hour (default 4 and 10), with the counts kept on disk; each dial needs a call id and a repeated id never redials; incoming calls are answered only when `inbound_answer` allows it (default `off`).
- **The agent gets no write access to the config.** No tool approves a request or changes a limit (there is no approve tool). The service refuses a config file that is not mode 0600. Run the agent as a user that cannot write the config file.
- **The service leaves alone a call it does not own.** A call that a person places or answers on the iPhone is not touched.
- **The pager phones only the owner** and needs a spoken yes before acting on a choice.
- **Logs stay private.** Numbers and Bluetooth addresses are masked. No audio or transcript is written to disk unless the owner turns on the debug switch (`sparephone debug on`), which turns itself off, or turns on voicemail (`voicemail = true`), which keeps each message, with the greeting it followed, as private files. The owner must make sure the greeting says plainly that the call is recorded: the service only runs a typo check (the words "record" and "message" must appear), which a greeting that says the opposite still passes.
- **Linux route:** routing files keep call audio away from the computer's microphones, and the service hangs up when the routing is wrong.
- **Mac route:** the code checks each line the phone sends against an allowlist, and a USB fault stops the service for good.

A report that breaks one of these rules is in scope.

## Out of scope

- A person or program that already runs as your user on the computer. It shares the control socket and the audio graph.
- A Bluetooth drop during a call: the iPhone can then move the call to its own handset, and the far side can hear the room.
- Forged caller ID. The phone network does not check it, so caller ID is a hint, not a credential.
- Emergency use. Do not use sparephone for it.
- Physical access to the phone, the adapter or the computer.
- Faults in other software: BlueZ, PipeWire, WirePlumber, Bumble, libusb, macOS and iOS.
- Misuse. Reading one-time codes is for accounts you own; getting past someone else's verification is misuse, not a flaw in the service. Consent, recording and AI-voice rules depend on where you and the other person are, and you are responsible for them.
