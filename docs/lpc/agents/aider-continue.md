# lpc in Aider and Continue

Aider reads conventions files you pass with `--read`; Continue reads rule files from `.continue/rules/`. Both get the same lpc rules.

This page is one of the [agent integration guides](README.md). The general contract, with transcripts of real runs,
is in [lpc for coding agents](../for-agents.md).

## Add the rules file

Aider: copy [files/CONVENTIONS.md](files/CONVENTIONS.md) into your project and load it read-only:

The commands below fetch it from <https://logicpacks.io/lpc/agents/CONVENTIONS.md>.

```sh
curl -fsSL https://logicpacks.io/lpc/agents/CONVENTIONS.md -o CONVENTIONS.md
aider --read CONVENTIONS.md
```

PowerShell (Windows):

```powershell
Invoke-WebRequest -UseBasicParsing https://logicpacks.io/lpc/agents/CONVENTIONS.md -OutFile CONVENTIONS.md
aider --read CONVENTIONS.md
```

(or put `read: CONVENTIONS.md` in `.aider.conf.yml`).

Continue: copy [files/.continue/rules/lpc.md](files/.continue/rules/lpc.md) to `.continue/rules/lpc.md`:

The commands below fetch it from <https://logicpacks.io/lpc/agents/continue-lpc.md>.

```sh
mkdir -p .continue/rules && curl -fsSL https://logicpacks.io/lpc/agents/continue-lpc.md -o .continue/rules/lpc.md
```

PowerShell (Windows):

```powershell
New-Item -ItemType Directory -Force .continue/rules | Out-Null; Invoke-WebRequest -UseBasicParsing https://logicpacks.io/lpc/agents/continue-lpc.md -OutFile .continue/rules/lpc.md
```

Offline, or want only the short block that ships with the installed lpc? `lpc agent-help --agents-md` prints it
(no exit code table, no command lists); append it to the same file: `lpc agent-help --agents-md >> CONVENTIONS.md` in a POSIX shell,
`lpc agent-help --agents-md | Add-Content CONVENTIONS.md` in PowerShell.
The full files add the exit code table, the commands that ask first and the commands that act at once.

## How Aider and Continue drives lpc

1. Once per session, `lpc agent-help --json`: every command, flag, JSON field and exit code of the lpc installed on
   this computer. It is generated from the code, so it is never out of date.
2. Every call gets `--json` (stdout is exactly one JSON object; people text goes to stderr) and, for anything that
   opens a page, `--no-open` (lpc prints the link instead of opening a browser). Example: `lpc code . --no-open --json`
   returns the workspace `url`; `lpc stop --json` stops it.
3. Read the exit code first, then `ok`. On failure `error.code` names the exit code and `error.hint` is the next step.
4. lpc never prompts without a terminal. A step that needs a yes exits 5 (`needs_confirm`):

```console
$ lpc gpu RTX4090 --json
{
  "ok": false,
  "error": {
    "code": "needs_confirm",
    "message": "renting a GPU costs money: confirm at a terminal",
    "hint": "rerun with --yes to confirm"
  },
  "exit_code": 5,
  "command": "gpu"
}
[exit 5]
```

   Aider and Continue should show the message to the person and rerun with `--yes` only when they say yes. Only the commands
   listed under "Commands that ask first" stop like this. `lpc deploy`, `lpc share`, `lpc push` and `lpc gen` never
   exit 5: they publish or spend as soon as they are called, so the agent runs them only when you asked for that exact
   action. Listing is always safe: `lpc gpu ls --json`.
5. lpc never prints keys. Own keys go in with `lpc keys add PROVIDER --stdin`; account credits come with
   `lpc login --no-open --json`. When the LogicPacks API does not answer, lpc says so (exit 4) and own keys and local
   models keep working: tell the person instead of retrying in a loop.

## Exit codes

<!-- gen:exit-codes -->
| Code | Name | Meaning |
| --- | --- | --- |
| 0 | `ok` | success |
| 1 | `error` | failed (anything not covered below) |
| 2 | `usage` | bad command, option or argument |
| 3 | `not_signed_in` | needs a LogicPacks sign-in (lpc login) |
| 4 | `api_unavailable` | the LogicPacks API is not answering (own keys and local models still work) |
| 5 | `needs_confirm` | needs a confirm or an answer, and lpc may not prompt (rerun with --yes or pass the value) |
| 6 | `not_found` | the thing named does not exist |
| 7 | `limit` | out of credits, over a limit or rate-limited |
| 8 | `conflict` | busy or already exists (another lpc holds the lock, name taken) |
| 9 | `missing_dependency` | a tool, binary or provider key this needs is not on this computer |
| 10 | `unsupported` | not in this build or not on this OS yet |
| 11 | `timeout` | timed out waiting |
| 12 | `network` | a remote service (GitHub, Cloudflare, a provider) is unreachable |
| 13 | `forbidden` | signed in, but the key or role may not do this |
| 14 | `name_clash` | another program named lpc comes first in PATH (the CUPS printer command /usr/sbin/lpc) |
| 130 | `interrupted` | stopped by Ctrl-C / SIGINT |
| 143 | `terminated` | stopped by SIGTERM (SIGHUP: exit 129); what it started was stopped first |
<!-- /gen:exit-codes -->

## Notes for Aider and Continue

- In Aider, run lpc with `/run`, for example `/run lpc spaces ls --json`; Aider offers to add the output to the chat.
- Continue's agent mode runs lpc through its terminal tool; the rule file has `alwaysApply: true`.
- Both read the exit code lpc returns, so exit 5 (`needs_confirm`) is the moment to ask you. Exit 5 covers only the
  commands under "Commands that ask first": `lpc deploy`, `lpc share`, `lpc push`, `lpc gen` and `lpc gpu` publish, spend or rent (`--yes`) as soon as
  they run, so do not let Continue run them without asking.

## Try it

Ask Aider and Continue:

> List my lpc spaces and add a note to the first one titled 'todo' with the body 'check the deploy'.

It should run `lpc agent-help --json` first, then the commands with `--json --no-open`, and stop to ask you at any exit 5.
