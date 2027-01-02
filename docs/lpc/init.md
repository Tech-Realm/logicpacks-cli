# lpc init: get a folder ready for lpc

Sign in to your LogicPacks account (when you are not yet) and set a folder up for lpc, in one step.

## Synopsis

```sh
lpc init [DIR] [--yes] [--no-login] [--no-open] [--json]
```

`lpc init` does two things, in this order:

1. The account. Already signed in: nothing to do. Not signed in and the LogicPacks API answers: lpc asks
   `Sign in to LogicPacks for AI / Studio / GPU credits? [Y/n]` and runs the same browser sign-in as
   [lpc login](login.md). `--yes` signs in without asking; `--no-login` skips the account and keeps lpc on your own keys.
   Without a terminal (an agent, a script) and without `--yes`, lpc does not ask: it exits 5 (`needs_confirm`) so the
   agent can ask the person, then rerun with `--yes` or `--no-login`.
2. The folder. lpc writes the pack setup (`.logicpacks/`, `PACK.md`, an `AGENTS.md` block, a `CLAUDE.md` pointer and `.gitignore` lines) from a local rules-only look at the
   folder (nothing is uploaded). A folder that is a pack already is left as it is (`"skipped_reason": "already a pack"`).

The API being down never stops init: it says so, skips the sign-in and goes on with the folder.

The first time you open a folder, `lpc .` (the [hub](hub.md)) runs the same folder setup, without the sign-in question.
`lpc init` is the explicit way, and the one agents should use.

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder to set up (default: the current folder) | built |
| `--yes` | sign in without asking (alias `-y`) | built (router) |
| `--no-login` | skip the account; own keys and local models only | built |
| `--no-open` | do not open a browser for the sign-in; print the link and code (alias `--no-browser`) | built |
| `--json` | one JSON object on stdout; the sign-in's own text goes to stderr | built (router) |
| `--no-input` | never prompt: the sign-in question exits 5 instead | built (router) |
| `--no-pack` | sign in only, leave the folder as it is | planned |
| `--force` | write the pack setup again over an existing `.logicpacks/` | planned |

## Examples

### Mac and Linux

```sh
cd ~/code/my-app
lpc init                          # asks once, then sets the folder up
lpc init . --yes --no-open        # sign in over ssh without a question
lpc init ~/code/my-app --no-login --json
```

### Windows (PowerShell)

```powershell
Set-Location $HOME\code\my-app
lpc init
lpc init . --no-login --json | ConvertFrom-Json
```

## JSON output

One object (plus `command` and `exit_code` when run through the lpc router):

- `ok`: `true`
- `folder`: the absolute folder path
- `account`: `signed_in`, `own_keys` (with `--no-login`), `offline` (the API did not answer) or `skipped` (you said no)
- `handle`: your handle when signed in, else `null`
- `credits`: only when init signed you in just now (same fields as [lpc login](login.md))
- `folder_setup`: `done` (or what the setup step returned), or `not in this build`

Example:

```json
{"ok": true, "folder": "/home/agent/code/my-app", "account": "own_keys", "handle": null, "folder_setup": "not in this build"}
```

Errors use lpc's one shape, `{"ok": false, "exit_code": N, "error": {"code", "message", "hint"}}`; a failed folder setup
also carries `account`.

## Exit codes

| code | meaning |
|---|---|
| 0 | done (also when the sign-in was skipped or the API is down) |
| 1 | the folder setup failed |
| 2 | bad option |
| 4 | you asked to sign in and the API stopped answering during the sign-in |
| 5 | the sign-in needs a yes and there is no terminal: rerun with `--yes` or `--no-login` |
| 6 | `DIR` is not a folder |
| 11 | the sign-in code expired before anyone clicked Allow |
| 13 | the account refused the new key |
| 130 | stopped with Ctrl-C |

## Offline

With the LogicPacks API down, init prints the same plain notice as `lpc login` (own keys keep working), reports
`account: offline` and still sets the folder up. Run `lpc login` later for credits; nothing else needs redoing.

## Related

- [lpc login](login.md): the sign-in on its own, `whoami`, `logout`
- [lpc agent-help](agent-help.md): flags and exit codes for agents
- [Packs](../packs.md): what `.logicpacks/` and `PACK.md` hold

## TODO for owners

- M3: `lp/lpc/packinit.py` with `ensure(folder)`; init already calls it when it is there and reports its answer as `folder_setup`.
- M3: run the same steps on the first `lpc .` in a folder (with `cmd_login.offer()` for the account question).
- M14a: `--no-pack` and `--force` (planned above), or drop them from this page.
- M14b: `lp/lpc/spec.py` lists init's JSON as `folder` and `handle`; take `SPEC` from `lp/lpc/cmd_init.py` (`folder`, `account`, `handle`, `folder_setup`).
