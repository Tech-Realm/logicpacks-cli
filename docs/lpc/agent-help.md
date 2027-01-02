# lpc agent-help: driving lpc from a coding agent

lpc is built to be driven by coding agents (Claude Code, Codex, Cursor, your own scripts) as well as by people. Every
command answers in JSON, never waits on a prompt it cannot get, and ends with a documented exit code. `lpc agent-help`
prints the whole reference an agent needs, generated from the same command table the CLI runs, so it cannot go stale.

## Synopsis

```sh
lpc agent-help                 # compact text reference: every command, flag, JSON field and exit code
lpc agent-help --json          # the same as a schema (lpc-agent-help/1)
lpc agent-help --llms          # llms.txt
lpc agent-help --agents-md     # a short snippet to paste into AGENTS.md or CLAUDE.md
```

### The rules every command follows

- `--json`: stdout is exactly one JSON object on one line. Human text and progress go to stderr.
- Success: `{"ok": true, ...fields}`. Failure: `{"ok": false, "exit_code": N, "error": {"code": "...", "message": "...", "hint": "..."}, "command": "..."}`.
  Through the lpc router every answer also carries `command` and `exit_code`, so an agent can read the result from
  stdout alone.
- No prompts without a terminal. A step that needs a confirm or an answer exits 5 (`needs_confirm`) instead of hanging.
  Rerun with `--yes` only when the person asked for that action (renting a GPU costs money; deploy and push publish).
- `--no-open`: lpc prints links instead of opening a browser. Show the link to the person.
- Keys are never printed, in text or JSON. lpc keeps them in the local key store; vault keys from the account are
  placeholders used through keyd.

### Global flags

They work on every command, in any position, and as environment variables for agents that set them once.

| flag | env | what it does |
|---|---|---|
| `--json` | `LPC_JSON=1` | one JSON object on stdout, nothing else; implies `--no-input` |
| `--yes`, `-y` | `LPC_YES=1` | answer yes to every confirm |
| `--no-input` | `LPC_NO_INPUT=1` | never prompt; a needed answer fails with exit 5 (implied when stdin is not a terminal) |
| `--no-open` | `LPC_NO_BROWSER=1` | never open a browser; print the link instead |

### Recipes

Check the account, and sign in with the person's help when needed:

```sh
lpc whoami --json                 # exit 0: signed in (handle, credits); exit 3: not signed in
lpc login --start --json          # -> verify_url, user_code: show both to the person
lpc login --finish --json         # waits until the person clicks Allow in the browser
```

Exit 4 from any of them means the LogicPacks API is not answering: carry on with the person's own keys and local
models, and say so. In CI, set `LOGICPACKS_API_KEY` from a secret instead of signing in.

Look something up in the person's notes, and write back:

```sh
lpc note search "deploy steps" --json          # results: ref, title, path, snippet, score (best first)
lpc note read "@you/research:deploy-steps" --json
lpc note new "What I changed" --body "..." --space research --json
lpc note edit "@you/research:deploy-steps" --append "..." --json
```

Set `LP_AGENT=<your name>` so notes and comments are signed as your agent. Never put a secret value in a note: it is
refused with exit 13.

Open a workspace and hand the link over:

```sh
lpc code . --no-open --json       # -> url, port, reused
lpc stop . --json
```

Rent a GPU and work on it (only when the person asked: it bills until stopped):

```sh
lpc gpu RTX4090 --yes --hours 2 --sync --json   # copies this folder up; .lpc/gpu.json has ssh, stop, sync_cmd
lpc gpu sync ID --pull --json                   # bring results back
lpc gpu stop ID --json                          # always stop it; it brings changes back first
```

Secrets (`.env`, keys, `.ssh/`, `.logicpacks/`) are never copied. See [lpc gpu](gpu.md#what-goes-on-the-gpu).

Make media on credits or own keys:

```sh
lpc gen image "a red fox, studio light" -o fox.png --json
```

## Options

| option | what it does | status |
|---|---|---|
| `--json` | the reference as a schema: `schema`, `commands`, `global_flags`, `exit_codes`, `error_shape` | built |
| `--llms` | print llms.txt (shipped in the package as `lp/lpc/llms.txt`) | built |
| `--agents-md` | print the AGENTS.md snippet (shipped as `lp/lpc/AGENTS-snippet.md`) | built |
| `--command NAME` | the reference for one command only | planned |

llms.txt is also meant to be served at `https://logicpacks.io/llms.txt` next to the lp CLI's (planned: the site picks
it up at release). Maintainers regenerate the shipped files with `python -m lp.lpc.cmd_agent_help --write`; a test fails
when they are stale.

## Examples

### Mac and Linux

```sh
lpc agent-help
lpc agent-help --json | jq '.exit_codes'
lpc agent-help --agents-md >> AGENTS.md
```

### Windows (PowerShell)

```powershell
lpc agent-help
(lpc agent-help --json | ConvertFrom-Json).exit_codes | Format-Table
lpc agent-help --agents-md | Add-Content AGENTS.md
```

## JSON output

`lpc agent-help --json` prints:

- `ok`: `true`
- `schema`: `lpc-agent-help/1`
- `commands`: `{name: {summary, usage, args, options, json, exits, prompts, example}}` for every command the router knows
- `global_flags`: `[{flag, help}]`
- `exit_codes`: `[{code, name, meaning}]` (the table below)
- `error_shape`: the error object every command uses; `success_shape`: the success object
- `program` (`lpc`), `default_command` (what `lpc DIR` runs), `env` (the environment switches), `rules` (the rules
  above, as short lines)
- `command` (`agent-help`) and `exit_code` (`0`)

## Exit codes

The same table for every lpc command. Numbers are never reused; new ones are only added.

| code | name | meaning |
|---|---|---|
| 0 | `ok` | success |
| 1 | `error` | failed (anything not covered below) |
| 2 | `usage` | bad command, option or argument |
| 3 | `not_signed_in` | needs a LogicPacks sign-in (`lpc login`) |
| 4 | `api_unavailable` | the LogicPacks API is not answering (own keys and local models still work) |
| 5 | `needs_confirm` | needs a confirm or an answer, and lpc may not prompt (rerun with `--yes` or pass the value) |
| 6 | `not_found` | the thing named does not exist |
| 7 | `limit` | out of credits, over a limit or rate-limited |
| 8 | `conflict` | busy or already exists (another lpc holds the lock, name taken) |
| 9 | `missing_dependency` | a tool, binary or provider key this needs is not on this computer |
| 10 | `unsupported` | not in this build or not on this OS yet |
| 11 | `timeout` | timed out waiting |
| 12 | `network` | a remote service (GitHub, Cloudflare, a provider) is unreachable |
| 13 | `forbidden` | signed in, but the key or role may not do this |
| 14 | `name_clash` | another program named lpc comes first in PATH (the CUPS printer command /usr/sbin/lpc) |
| 130 | `interrupted` | stopped by Ctrl-C |
| 143 | `terminated` | stopped by SIGTERM (SIGHUP: exit 129); what it started was stopped first |

`lpc agent-help` itself exits 0, or 2 for an unknown option.

## Offline

`lpc agent-help` never touches the network: the reference is built into the package. Every command it lists says
plainly when the LogicPacks API is not answering (exit 4, or a `note` / `offline` field when the command could go on
with local data).

## Related

- [lpc login](login.md): sign-in for agents (`--start` / `--finish`), CI keys
- [lpc spaces](spaces.md) and [lpc note](note.md): the notes agents read and write
- [lpc init](init.md): set a folder up without questions (`--yes`, `--no-login`)
- [Agent](../agent.md) and [MCP](../mcp.md): the lp agent and the MCP tools

## TODO for owners

- M14b: `login`, `logout`, `whoami`, `init`, `spaces` and `note` are placeholders in `lp/lpc/spec.py`; take their real usage, options and JSON fields from M14a's and M15's commands (see the TODO lists in [login](login.md), [init](init.md), [spaces](spaces.md), [note](note.md)).
- M14b: add `cmd_note.AGENT_HELP` (the notes recipe) to the text, llms.txt and the AGENTS.md snippet.
- M14b: `--command NAME` (planned above), or drop it from this page.
- M14b and M9: serve the generated llms.txt on logicpacks.io/llms.txt at release (the lead releases; no site deploy from helpers).
- M14a: login's JSON errors still use their own shape; move them to `out.py`'s shape so agents parse one shape everywhere.
