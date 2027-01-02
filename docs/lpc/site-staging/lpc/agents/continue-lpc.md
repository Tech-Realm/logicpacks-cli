---
name: lpc
description: How to drive the lpc CLI (LogicPacks local workspace) from the agent
alwaysApply: true
---

<!-- lpc rules for Continue (lpc-agent-help/1). Generated from lpc agent-help; do not edit by hand. -->
## lpc (LogicPacks local workspace)

- Run lpc with `--json --no-open`: stdout is one JSON object; read `ok`, and on failure `error.code` and `error.hint`.
- Never answer prompts: without a TTY lpc exits 5 (`needs_confirm`). Add `--yes` only for an action I asked for (renting a GPU costs money; deploy/push publish).
- Exit codes: 0 ok, 1 error, 2 usage, 3 not signed in (`lpc login`), 4 LogicPacks API down (own keys still work), 5 needs confirm, 6 not found, 7 out of credits/limit, 8 busy, 9 missing tool or key, 10 not in this build.
- `lpc code . --no-open --json` gives a `url` for the folder's workspace; `lpc stop` stops it.
- Commands: `lpc code`, `lpc creative`, `lpc gpu`, `lpc deploy`, `lpc push`, `lpc share`, `lpc connect`, `lpc gen`, `lpc doctor`, `lpc update`, `lpc stop`, `lpc login`, `lpc logout`, `lpc whoami`, `lpc credits`, `lpc init`, `lpc spaces`, `lpc note`, `lpc tool`, `lpc mail`, `lpc keys`, `lpc approve`, `lpc approvals`. Full reference: `lpc agent-help` (or `--json`).
- Never print keys; lpc keeps them in the local key store.

### Before the first lpc call

- Run `lpc agent-help --json` once: it lists every command, flag, JSON field and exit code of the lpc installed here.
- Global flags (any position, any command): `--json`, `--yes`, `--no-input`, `--no-open`.
- Read the exit code first, then `ok`. `error.code` is the name of the exit code; `error.hint` is the next step.

### Exit codes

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

### Commands that ask first

At a terminal these ask. Without one they never wait for an answer: a step that needs a yes exits 5 (`needs_confirm`), and the rest take the safe default named here. On exit 5, ask the person and rerun with `--yes` only when they say yes:

- `lpc gpu`: renting (price per hour first), "What do you want on the GPU? [t]erminal [s]ync [n]ote [m]ove", "Stop the GPU?" and "Bring changes back?" (both default yes; also without a terminal)
- `lpc push`: the visibility of a new repo (private or public), once
- `lpc connect`: a hidden token prompt on a TTY when no other way to sign in is there
- `lpc init`: Sign in to LogicPacks? (--yes signs in, --no-login skips)
- `lpc spaces`: import into your own LogicPacks home (--yes; --dry-run and --into never ask)
- `lpc note`: edit with no change flags at a terminal opens $EDITOR (never with --json or without a TTY)
- `lpc mail`: send: the message and 'Send?'; remove: 'Forget this account?'; pick: 'Let the AI agent attach FILE?' (no --yes: a person must answer)
- `lpc keys`: the key (hidden) on a TTY without --stdin/--from-env; a confirm before replacing or removing a key

### Commands that act at once

These never stop at exit 5: they run as soon as they are called, with or without `--yes`. Run them only when the person asked for that exact action, and keep them off any allow list that skips the agent's own approval:

- `lpc deploy`: deploys the folder live to the person's Cloudflare account (and points DNS at it with `--domain`)
- `lpc share`: opens a public link to this computer's workspace (a viewer link and a developer link with a shell)
- `lpc push`: creates the GitHub repo when there is none (private unless told otherwise) and pushes to it
- `lpc gen`: spends LogicPacks credits, or the person's own provider key, on every image or video
