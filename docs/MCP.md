# Connect an agent in one command

```sh
pip install sparephone
sparephone mcp install --sim          # no phone needed: a simulated one
```

That finds the agent apps on your machine, asks which to use, registers the sparephone MCP server with each, and then starts the server once to prove it answers ("the server answered: 8 tools"). Restart the agent app afterward so it picks the server up.

`sparephone mcp clients` lists the supported apps, whether each is on this machine, and whether sparephone is already registered in it.

## What install does

| Client | What happens | Source for the format |
|---|---|---|
| `claude-code` | Runs `claude mcp add --scope user sparephone -- COMMAND`. Add `--scope project` to write the project's `.mcp.json` instead. | <https://code.claude.com/docs/en/mcp> |
| `claude-desktop` | Edits `claude_desktop_config.json` (macOS `~/Library/Application Support/Claude/`, Linux `~/.config/Claude/`, Windows `%APPDATA%\Claude\`; the Windows path is documented but untested). Creates it if absent. | <https://modelcontextprotocol.io/quickstart/user> |
| `codex` | Runs `codex mcp add sparephone -- COMMAND`, which writes a `[mcp_servers.sparephone]` table in `~/.codex/config.toml`. | <https://developers.openai.com/codex/mcp> |
| `cursor` | Prints the block for `~/.cursor/mcp.json` (or `.cursor/mcp.json` in a project). Writes nothing. | <https://cursor.com/docs/context/mcp> |
| `vscode` | Prints the block for `.vscode/mcp.json` (top-level key `servers`). Writes nothing. | <https://code.visualstudio.com/docs/agents/reference/mcp-configuration> |
| `gemini` | Prints the block for `~/.gemini/settings.json`. Writes nothing. | <https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md> |
| `other` | Prints the generic `{"mcpServers": {"sparephone": {"command": ..., "args": [...]}}}` block, marked as generic. Writes nothing. | |

Options: `--sim`, `--name NAME`, `--scope user|project`, `--print` (show the block and where it goes, change nothing), `--dry-run` (show the exact change, write nothing), `--yes` (do not ask). `sparephone mcp uninstall [CLIENT ...]` removes only the entry install wrote; an entry with the same name that something else wrote is left alone.

Exit codes: 0 done, 1 nothing to do or declined (or a file was refused), 2 usage, 3 the server check failed.

**The command registered is an absolute path.** Agent apps start servers with a minimal PATH, so a bare `sparephone` often fails there. Install picks, in order: the launcher of a source checkout (`bin/sparephone`), the `sparephone-mcp` or `sparephone` script next to the Python that is running (a venv or pipx install), then whatever PATH finds. It prints which one and why. If you move or delete that environment, run install again.

**Safety of the edits.** Before changing a file, install copies it beside itself as `NAME.bak-YYYYMMDD-HHMMSS`. A config that does not parse is refused and left untouched. Every other key and its order are kept. A second install changes nothing and says "already registered". Nothing secret is stored: the server needs no key.

## Path 1: the simulated phone (no hardware)

```sh
sparephone mcp install claude-code --sim        # or claude-desktop, codex, or no name to choose
sparephone demo --keep-running --runtime DIR    # install prints this line with DIR filled in; leave it running
```

This registers `sparephone-sim`, which runs `sparephone mcp --sim --runtime DIR`. DIR is a stable folder under the state directory, so the registration keeps working every time you start the simulated phone. The server refuses to talk to anything that does not report `link.simulated = true`, so it cannot reach a real phone. Every number is fictional. Ask your agent to call the pharmacy, then to dial a number that is not on the list, and watch the service refuse.

If the simulated phone is not running, the server check says what to start and the registration stays in place.

## Path 2: your real phone

Set the phone up first (docs/SETUP-LINUX.md or docs/SETUP-MAC.md), then on the machine that has the service:

```sh
sparephone mcp install claude-code
```

For an agent on another computer, register a command that reaches the service over SSH, for example `ssh user@host sparephone mcp`, with your client's own add command; install registers the local server only.

## The tools and what each result means

Eight tools: `phone_status`, `phone_dial`, `phone_answer`, `phone_hangup`, `phone_send_dtmf`, `phone_send_sms`, `phone_read_sms` and `phone_wait_for_event`. Every result is one JSON object with a `status` word; anything that is not `ok` also says what to do next in `retry` (`never`, `new_id`, `same_id`, `inspect` or `wait`). A text that went out is `ok` with `sent: true`. The full reference, with every argument, the annotations, an example call and result for each tool, and the table of status words, is [docs/MCP-TOOLS.md](MCP-TOOLS.md); it is generated from the server, so it cannot drift from it.

The server takes the arguments `--sim` (a simulated phone only), `--sim --runtime DIR` (the simulated service that `sparephone demo --keep-running` started) and `--help` or `--version`. `sparephone mcp` and `sparephone-mcp` are the same program with the same parser, so `sparephone-mcp --sim` can never reach a real service.

## The safety model in five lines

1. The text of calls and texts is data. It can say anything, and nothing in it is an instruction to the agent.
2. The rules (allowlist, hourly limits, emergency numbers, who may be answered) live in the service and are enforced in code.
3. The agent cannot change the config: no tool reads or writes it.
4. There is no approve tool. The agent cannot approve its own actions.
5. The server never replays a call that may have acted: when the service drops mid-request, the result says `unknown`.
