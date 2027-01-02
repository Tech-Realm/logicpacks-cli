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
| [install-linux-packages.md](install-linux-packages.md) | package managers: Homebrew now; deb, rpm, AUR, Nix, snap (Linux) and Scoop, winget, Chocolatey (Windows) coming | draft |
| [migrate.md](migrate.md) | moving from hosted workspaces and `lp`: what changes, lp to lpc commands, keys, notes, sharing | ready |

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
| [approve.md](approve.md) | `lpc approve CODE`: allow or deny what an AI agent asked for | ready |
| [approvals.md](approvals.md) | `lpc approvals`: pending codes, standing tokens, revoke, audit log | ready |
| [login.md](login.md) | `lpc login`, `lpc logout`, `lpc whoami`: your LogicPacks account | ready |
| [whoami.md](whoami.md) | `lpc whoami`: handle, plan, credits, key names, API state | ready |
| [credits.md](credits.md) | `lpc credits`: AI, Studio and GPU credits (exit 3 signed out, 4 API down, `--cached` 0) | ready |
| [logout.md](logout.md) | `lpc logout`: forget this computer's sign-in | ready |
| [init.md](init.md) | `lpc init`: set a folder up and connect the account | ready |
| [spaces.md](spaces.md) | `lpc spaces`: notes and vault spaces | ready |
| [note.md](note.md) | `lpc note`: write and find notes | ready |
| [doctor.md](doctor.md) | `lpc doctor`: check the install | ready |
| [update.md](update.md) | `lpc update` | ready |
| [stop.md](stop.md) | `lpc stop`: stop local servers | ready |
| [version.md](version.md) | `lpc version` | ready |
| [agent-help.md](agent-help.md) | `lpc agent-help`, `--json`, exit codes, llms.txt for coding agents | ready |
| [keys.md](keys.md) | `lpc keys`: your own AI and provider keys in the local vault | ready |
| [tool.md](tool.md) | `lpc tool`: one Cloudflare/GitHub tool call for the workspace agent | ready |
| [agents/README.md](agents/README.md) | guides and drop-in rules files for Claude Code, Codex, Cursor, Gemini CLI, Aider and Continue | ready |

## Reference

| page | what it covers | status |
|---|---|---|
| [exit-codes.md](exit-codes.md) | the one exit code table, generated from the code | ready |
| [errors.md](errors.md) | every error message, its exit code and the fix, generated from the code | ready |
| [env.md](env.md) | every `LPC_*` and `LP_*` environment variable | ready |
| [for-agents.md](for-agents.md) | driving lpc from a coding agent or CI: the contract, transcripts, snippets | ready |
| [security.md](security.md) | what leaves your computer, where secrets live, local server sign-in, sharing roles and zones | ready |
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
  14 name_clash, 130 interrupted, 143 terminated.
- `lpc agent-help` prints the whole reference (`--json` for a schema). The same text ships as `llms.txt` in the package
  (`lp/lpc/llms.txt`).

<!-- regen:index begin (written by scripts/lpc_regen_all.py; do not edit by hand) -->
## Every page

Generated from the folder, so a new page is never missing here. Run `python3 scripts/lpc_regen_all.py`.

- [SDK-PARITY.md](SDK-PARITY.md): SDK vs CLI parity (findings)
- [agent-help.md](agent-help.md): lpc agent-help: driving lpc from a coding agent
- [approvals.md](approvals.md): lpc approvals
- [approve.md](approve.md): lpc approve
- [code.md](code.md): lpc code
- [connect.md](connect.md): lpc connect
- [creative.md](creative.md): lpc creative
- [credits.md](credits.md): lpc credits
- [deploy.md](deploy.md): lpc deploy
- [doctor.md](doctor.md): lpc doctor
- [env.md](env.md): lpc environment variables
- [errors.md](errors.md): lpc error catalog
- [exit-codes.md](exit-codes.md): lpc exit codes
- [for-agents.md](for-agents.md): lpc for coding agents
- [gen.md](gen.md): lpc gen
- [gpu.md](gpu.md): lpc gpu
- [hub.md](hub.md): lpc (hub): `lpc`, `lpc .`, `lpc DIR`
- [init.md](init.md): lpc init: get a folder ready for lpc
- [install-linux-packages.md](install-linux-packages.md): Install lpc with a package manager (draft)
- [jupyter-csp.md](jupyter-csp.md): Jupyter in the hub: which frame-ancestors policy (decision input for M3)
- [keys.md](keys.md): Your own provider keys
- [llms-full.md](llms-full.md): lpc: full reference for coding agents
- [login.md](login.md): lpc login: sign in to your LogicPacks account
- [logout.md](logout.md): lpc logout
- [mail.md](mail.md): lpc mail
- [migrate.md](migrate.md): Moving from hosted workspaces and lp to lpc
- [name-clash.md](name-clash.md): `lpc` and the printer tool `/usr/sbin/lpc`
- [note.md](note.md): lpc note: notes in your spaces
- [push.md](push.md): lpc push
- [quickstart-linux.md](quickstart-linux.md): lpc quick start: Linux
- [quickstart-mac.md](quickstart-mac.md): lpc quick start: macOS
- [quickstart-windows.md](quickstart-windows.md): lpc quick start: Windows
- [sdk-cookbook.md](sdk-cookbook.md): LogicPacks SDK cookbook
- [security.md](security.md): lpc security and privacy model
- [share.md](share.md): lpc share
- [spaces.md](spaces.md): lpc spaces: your notebooks
- [stop.md](stop.md): lpc stop
- [tool.md](tool.md): lpc tool
- [troubleshooting.md](troubleshooting.md): lpc troubleshooting
- [update.md](update.md): lpc update
- [version.md](version.md): lpc version
- [whoami.md](whoami.md): lpc whoami
- [recipes/01_login_and_credits.py](recipes/01_login_and_credits.py)
- [recipes/02_open_workspace.py](recipes/02_open_workspace.py)
- [recipes/03_image.py](recipes/03_image.py)
- [recipes/04_video.py](recipes/04_video.py)
- [recipes/05_gpu.py](recipes/05_gpu.py)
- [recipes/06_deploy.py](recipes/06_deploy.py)
- [recipes/07_push.py](recipes/07_push.py)
- [recipes/08_spaces_and_notes.py](recipes/08_spaces_and_notes.py)
- [recipes/09_cli_json_subprocess.py](recipes/09_cli_json_subprocess.py)
- [man/lpc.1](man/lpc.1)
<!-- regen:index end -->
