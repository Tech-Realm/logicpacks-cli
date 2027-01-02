# lpc docs

`lpc` is the LogicPacks command line tool: `lpc .` opens a local workspace hub for a folder (code, Creative Studio,
terminal, Jupyter, Python, Spaces, Email), and the same tool generates images and video, rents GPUs, deploys, pushes and
shares. It runs on your own computer; signing in to a LogicPacks account is optional and adds credits and your vault keys.

Every command page has the same parts: synopsis, options (built or planned), examples for Mac, Linux and Windows, the JSON
output, the exit codes, and what happens offline.

## Start here

| page | what it covers | status |
|---|---|---|
| [quickstart-mac.md](quickstart-mac.md) | one-line install and first run on macOS | ready |
| [quickstart-linux.md](quickstart-linux.md) | Ubuntu, Debian, Fedora, Arch | ready |
| [quickstart-windows.md](quickstart-windows.md) | PowerShell, winget and scoop once they land | ready |

## Commands

| page | command | status |
|---|---|---|
| [hub.md](hub.md) | `lpc` / `lpc .`: the hub for a folder | ready |
| [code.md](code.md) | `lpc code .`: the coding workspace | ready |
| [creative.md](creative.md) | `lpc creative .`: Creative Studio | ready |
| [gen.md](gen.md) | `lpc gen image` and `lpc gen video` | ready |
| [gpu.md](gpu.md) | `lpc gpu`: rent a GPU and open a terminal on it | ready |
| [deploy.md](deploy.md) | `lpc deploy`: a folder live on your Cloudflare (Pages or Workers) | ready |
| [push.md](push.md) | `lpc push`: a folder to GitHub; makes the repo (private by default) | ready |
| [share.md](share.md) | `lpc share`: a link to a folder's workspace for a friend, served from your computer | ready |
| [connect.md](connect.md) | `lpc connect cloudflare` and `lpc connect github` (tokens stay in the local key store) | ready |
| [mail.md](mail.md) | `lpc mail .`: the Email workspace | ready |
| [login.md](login.md) | `lpc login`, `lpc logout`, `lpc whoami`: your LogicPacks account | ready |
| [init.md](init.md) | `lpc init`: set a folder up and connect the account | ready |
| [spaces.md](spaces.md) | `lpc spaces`: notes and vault spaces | ready |
| [note.md](note.md) | `lpc note`: write and find notes | ready |
| [doctor.md](doctor.md) | `lpc doctor`: check the install | ready |
| [update.md](update.md) | `lpc update` | ready |
| [stop.md](stop.md) | `lpc stop`: stop local servers | ready |
| [version.md](version.md) | `lpc version` | ready |
| [agent-help.md](agent-help.md) | `lpc agent-help`, `--json`, exit codes, llms.txt for coding agents | ready |
| [for-agents.md](for-agents.md) | driving lpc from a coding agent: --json, --no-open, no prompts, --yes only when asked | ready |

## Reference

| page | what it covers | status |
|---|---|---|
| [exit-codes.md](exit-codes.md) | the one exit code table, generated from the code | ready |
| [env.md](env.md) | every `LPC_*` and `LP_*` environment variable | ready |
| [keys.md](keys.md) | your own AI and provider keys, and where lpc keeps them | ready |
| [name-clash.md](name-clash.md) | `/usr/sbin/lpc` (the printer tool) on Linux | ready |
| [llms-full.md](llms-full.md) | the full reference for coding agents (the long llms.txt) | ready |

## More

| page | what it covers | status |
|---|---|---|
| [troubleshooting.md](troubleshooting.md) | common problems and fixes | ready |
| [sdk-cookbook.md](sdk-cookbook.md) | the Python SDK, recipe by recipe | ready |

## The same for every command

- Global flags, in any position: `--json` (one JSON object on stdout, human text on stderr), `--yes` (accept every confirm),
  `--no-input` (never prompt; a needed answer exits 5), `--no-open` (print links, open no browser). The same as environment
  variables: `LPC_JSON=1`, `LPC_YES=1`, `LPC_NO_INPUT=1`, `LPC_NO_BROWSER=1`.
- Success: `{"ok": true, ..., "command": "<name>", "exit_code": 0}`. Error:
  `{"ok": false, "error": {"code": "<name>", "message": "...", "hint": "..."}, "exit_code": N, "command": "<name>"}`.
- Exit codes are one table for all of lpc: 0 ok, 1 error, 2 usage, 3 not_signed_in, 4 api_unavailable, 5 needs_confirm,
  6 not_found, 7 limit, 8 conflict, 9 missing_dependency, 10 unsupported, 11 timeout, 12 network, 13 forbidden,
  130 interrupted.
- `lpc agent-help` prints the whole reference (`--json` for a schema). The same text ships as `llms.txt` in the package
  (`lp/lpc/llms.txt`).
