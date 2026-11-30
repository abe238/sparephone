# Contributing

Sparephone drives a real phone, so a change needs evidence. Small, well-proven changes are the most welcome.

## Before you start

- Read the [README](README.md) for what it does and the safety rules, and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how it is built.
- Never put real data in an issue, a test or a commit: no real phone numbers (use 555-0100 to 555-0199), Bluetooth addresses, recordings, message text, home paths or account names.
- For a security problem, read [SECURITY.md](SECURITY.md).
- Never run a test that dials a number you do not control. Never test an emergency number.

## Bug reports

Give a real failing case, and always say your **phone model and iOS version, your computer and system, and your Bluetooth adapter** (name and USB ID on a Mac; the chip on Linux). Include:

1. The exact commands you ran and the version (`sparephone --version`) or commit.
2. What you expected and what happened, with the status word (`ok`, `blocked_by_policy`, `unknown`).
3. Whether it repeats, and how often.
4. The output of `sparephone status` with numbers removed. On a Mac, add the masked `service.log` lines from the state folder near the time (`sparephone paths` shows folders).

Say what you did not try. A report from hardware other than the tested set is the most useful kind; the tested set is in the README.

## Run the tests

The tests use fakes and simulated controllers. They need no phone and never open USB.

```sh
python3 -B -m unittest discover tests/unit
python3 -B -m unittest tests.unit.test_core       # one module while you work
```

Run only the tests for the code you change while you work, and the whole suite once before a pull request. Some unit tests need Linux system calls and tools. On a Mac, about 40 of the 1,999 error or fail (in `test_backend_map`, `test_guard`, `test_links`, `test_callaudio`, `test_voice_linux` and one in `test_core`), so run those on Linux. The Mac tests are separate and need the probe's Python from `bin/sparephone setup`:

```sh
mac/bumble-probe/.venv/bin/python -B tests/mac/run.py
cd mac/bumble-probe && .venv/bin/python -B run_tests.py
```

Scripts under `tests/` that use a real phone (`e2e_service.py`, `map_read.py`, `map_send.py`, `link_*`, `bench_*`) are run only by a person with the hardware.

## Develop without a phone

`sparephone demo --keep-running` starts the real service on a simulated phone and prints the `sparephone mcp --sim --runtime DIR` command to point an agent at it. Every number is in 555-0100 to 555-0199 and the output is marked `[SIMULATED]`. [docs/SIMULATED.md](docs/SIMULATED.md) describes the scenario file.

## Code rules that matter

- **The rules live in code.** Allowlist, limits, emergency numbers, routing: never move one into a prompt, and never add a way for an agent to change its own limits or approve its own request. Never weaken a guard. A change to a safety rule needs a test that fails when you break the rule on purpose.
- **Write the failing test first,** then the change that makes it pass.
- **No audio and no transcripts are written to disk,** except by the owner's debug switch (`sparephone debug on`, [docs/DEBUG.md](docs/DEBUG.md)). Logs mask numbers and addresses.
- **Tests write only to temporary folders,** never to tracked files or to a live service's config, state or sockets. Check `git status` before and after.
- **Standard library only** for the service, the CLI, the MCP server, the pager and the demo. A new dependency needs a reason, and a license that allows it, named in [NOTICE](NOTICE).
- Change one thing per pull request, match the existing style, and update each page your change makes wrong.
