# Install

Sparephone is one Python program (3.11 or newer, no required dependencies). Every route below runs the same code. Pick by what you already have.

| Route | Demo | MCP server (stdio) | Needs |
|---|---|---|---|
| uvx (no install) | `uvx sparephone demo` | `uvx --from sparephone sparephone-mcp` | [uv](https://docs.astral.sh/uv/) |
| pipx run (no install) | `pipx run sparephone demo` | `pipx run --spec sparephone sparephone-mcp` | [pipx](https://pipx.pypa.io/) |
| pip | `pip install sparephone` | `sparephone mcp` | Python 3.11 or newer |
| clone | `bin/sparephone demo` | `bin/sparephone mcp` | git, Python 3.11 or newer |

## uvx (no install)

uv runs the program in a cached environment and installs nothing into your system. Only the first run downloads anything.

```sh
uvx sparephone --version
uvx sparephone demo --fast
uvx --from sparephone sparephone-mcp          # the MCP server on stdio: --from names the package, the last word is the command
uvx --from sparephone==0.2.0 sparephone --version     # pin a version
```

`--from` picks the package when the command has a different name ([uv tools guide](https://docs.astral.sh/uv/guides/tools/)). Needs: uv. Cannot: the real-phone setup or the Mac route (those need a clone), and the Linux extras are not included.

## pipx run (no install)

```sh
pipx run sparephone --version
pipx run sparephone demo --fast
pipx run --spec sparephone sparephone-mcp     # --spec names the package, the last word is the command
```

pipx keeps a cached temporary environment. Needs: pipx. Cannot: the same as uvx.

## pip install

```sh
pip install sparephone
sparephone --version
sparephone demo --fast
```

Extras: `sparephone[whisper]` (the recommended speech recognizer on Linux), `[linux]` (dbus-python and PyGObject, often easier from your distro), `[vosk]`, `[all]`. It installs two commands, `sparephone` and `sparephone-mcp`. A virtual environment keeps it tidy. Needs: Python 3.11 or newer. Cannot: `setup`, `doctor`, `test`, `start`, `stop`, `check`, `gates` and the Mac Bluetooth route (they run only from a clone).

## Clone: the real-phone setup and the Mac route

```sh
git clone https://github.com/abe238/sparephone
cd sparephone
bin/sparephone setup
```

The guided setup, the checks, starting and stopping the service and the whole Mac Bluetooth route run only from a clone. See [SETUP-LINUX.md](SETUP-LINUX.md) and [SETUP-MAC.md](SETUP-MAC.md). Needs: git, Python 3.11 or newer, a spare iPhone with a SIM, and a Bluetooth adapter on Linux or a Mac.
