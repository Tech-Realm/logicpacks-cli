# lpc connect

Connect your own Cloudflare and GitHub accounts to lpc on this computer. `lpc deploy`, `lpc push`, `lpc share --domain`
and the agent in the hub use these connections.

## Synopsis

```sh
lpc connect cloudflare [--token-stdin | --token-env VAR]
lpc connect github [--token-stdin | --token-env VAR] [--no-gh] [--device]
lpc connect ls
lpc connect rm cloudflare|github [--logout]
```

The global flags (`--json`, `--yes`, `--no-input`, `--no-open`) work here too, in any position. See
[Agents and scripts](#agents-and-scripts). With no word after `connect`, lpc lists the connections (same as
`lpc connect ls`).

### Cloudflare

- Default: the wrangler sign-in. lpc runs wrangler, which shows a link and a code; approve it in the browser. Nothing to
  copy. When wrangler is already signed in on this computer, lpc uses that sign-in at once. The sign-in stays where wrangler
  keeps it, and lpc reads a short-lived token from it for each call.
- With a token: `--token-stdin` (piped in, or typed hidden) or `--token-env VAR`. Make one in the Cloudflare dashboard
  (My Profile, API Tokens) from the "Edit Cloudflare Workers" template, plus Zone DNS Edit and Account Cloudflare Tunnel
  Edit for the zones you want to use with `--domain`.
- Without Node.js (no wrangler) lpc asks for a token in a terminal. With no terminal it stops (exit code 9) and tells you to
  pipe one in.

### GitHub

lpc tries these in order and stops at the first that works:

1. your existing `gh` login (imported, nothing to approve);
2. `gh auth login` with GitHub's own device code (in a terminal, when the GitHub CLI is installed);
3. the LogicPacks device sign-in, when a LogicPacks GitHub app is set up on this computer (`--device` forces it);
4. a pasted token (classic, scopes `repo` and `workflow`; add `delete_repo` only if the agent may delete repos).

`--no-gh` skips the `gh` steps. `--token-stdin` and `--token-env VAR` skip all of them. With no terminal and none of these
working, lpc stops with exit code 9 and says how to pipe a token in.

## Where tokens are kept

- Tokens go into the **local key store** on this computer, under the names `LPC_CLOUDFLARE` and `LPC_GITHUB`, each with the
  only hosts it may be sent to (`api.cloudflare.com`; `api.github.com`, `github.com`, `uploads.github.com`).
- The key store is an encrypted file whose master key lives in the OS secret store: the macOS Keychain, Windows Credential
  Manager (DPAPI when that is not available), or libsecret on Linux. Without any of those it falls back to a file only you
  can read, and says so.
- Tokens are **never printed**, never put on a command line, never written to logs, and never sent to LogicPacks. `lpc
  connect ls` shows only the account, how it was connected and a masked hint.
- A plain record of what is connected (no secrets) is kept in `connections.json` in the lpc home folder (`~/.logicpacks`,
  or `LP_HOME`). The workspace server reads it to offer the agent its Cloudflare and GitHub tools.
- A wrangler or `gh` sign-in stays in wrangler's or gh's own files.

Without a connection lpc also reads `CLOUDFLARE_API_TOKEN` (Cloudflare) and `LPC_GITHUB_TOKEN` (GitHub) from the
environment. `lpc connect ls` shows when one of them is set (`"env": true`).

## How to disconnect

```sh
lpc connect rm cloudflare
lpc connect rm github --logout
```

`rm` deletes the token from the local key store and the line from `connections.json`. `--logout` also signs wrangler or
`gh` out on this computer (only when that is how it was connected). To cut access everywhere, also revoke the token or the
app in your Cloudflare or GitHub settings.

## Options

| option | what it does | status |
|---|---|---|
| `cloudflare` | connect Cloudflare (wrangler sign-in, or a token) | built |
| `github` | connect GitHub (`gh` login, device code, or a token) | built |
| `ls` | list the connections | built |
| `rm NAME` | remove a connection from this computer | built |
| `--token-stdin` | read the token from stdin (never pass a token as an argument) | built |
| `--token-env VAR` | read the token from this environment variable | built |
| `--no-gh` | github: do not import or start a `gh` login | built |
| `--device` | github: the LogicPacks device sign-in (needs a LogicPacks GitHub app set up) | built |
| `--logout` | rm: also sign wrangler or `gh` out | built |
| `--json` | global: one JSON object on stdout | built |
| `--no-input` | global: never prompt; when a token is needed, exit 5 instead of asking | built |
| connections from your LogicPacks account (after `lpc login`) | use the Cloudflare and GitHub you connected on logicpacks.io | planned |
| more services (for example Vercel, Netlify) | more `lpc connect` targets | planned |

## Examples

### Mac and Linux

```sh
lpc connect cloudflare
lpc connect github
printf '%s\n' "$MY_CF_TOKEN" | lpc connect cloudflare --token-stdin
lpc connect github --token-env MY_GH_TOKEN --json
lpc connect ls --json
lpc connect rm github --logout
```

### Windows (PowerShell)

```powershell
lpc connect cloudflare
lpc connect github
$env:MY_CF_TOKEN | lpc connect cloudflare --token-stdin
lpc connect github --token-env MY_GH_TOKEN --json
lpc connect ls --json
lpc connect rm github --logout
```

## JSON output

With `--json`, stdout is exactly one JSON object on one line. `lpc connect ls --json`:

```json
{"ok": true, "connections": [
  {"name": "cloudflare", "connected": true, "how": "wrangler", "since": "<time>", "hint": null, "account": {"id": "<id>", "name": "<name>"}},
  {"name": "github", "connected": false, "env": false}
], "command": "connect", "exit_code": 0}
```

A connected GitHub row has `login` and `scopes` instead of `account`. When the record is there but the token is missing from
the key store, the row has `"connected": false` and a `problem` that says what to run.

`lpc connect cloudflare --json` and `lpc connect github --json` print `{"ok": true, "connected": "<name>", "how": ...}` plus
the account (Cloudflare) or `login`, `id` and `scopes` (GitHub), and a masked `hint` for a token. `lpc connect rm NAME --json`
prints `{"ok": true, "removed": "<name>", "had": true, ...}`. An error has the same shape for every lpc command:

```json
{"ok": false, "error": {"code": "usage", "message": "which one? lpc connect rm cloudflare|github"},
 "exit_code": 2, "command": "connect"}
```

`error.code` is the name from the exit code table below; `error.hint` is there only when lpc has one.

## Agents and scripts

- Add `--json` to get one JSON object on stdout.
- Give the token with `--token-env VAR` or `--token-stdin`, never as an argument. Without a terminal lpc never shows the hidden
  token prompt: when it would need one it exits 5 (`needs_confirm`), or 9 (`missing_dependency`) when no sign-in tool is
  there, and the message says how to pipe a token in.
- `lpc connect ls --json` is safe to run any time: it is offline and never shows a token.
- `lpc agent-help` (or `lpc agent-help --json`) lists every command, flag, exit code and JSON field; the same reference ships
  as `llms.txt` (in the package at `lp/lpc/llms.txt`).

## Exit codes

| code | name | meaning |
|---|---|---|
| 0 | ok | done (also `rm` of something that was not connected: `"had": false`) |
| 1 | error | anything else: that does not look like a token, the sign-in did not finish, GitHub answered in a way lpc did not expect |
| 2 | usage | unknown option or word, `rm` without a known name, the `--token-env` variable is empty or not set |
| 5 | needs_confirm | a token is needed and lpc may not prompt (pipe it in with `--token-stdin` or use `--token-env`) |
| 9 | missing_dependency | no way to sign in here without a terminal: no Node.js for wrangler, no `gh` login |
| 10 | unsupported | `--device`, but no LogicPacks GitHub app is set up on this computer |
| 12 | network | Cloudflare or GitHub could not be reached to check the token |
| 13 | forbidden | Cloudflare or GitHub refused the token |
| 130 | interrupted | stopped with Ctrl+C |

## Offline

`lpc connect ls` and `lpc connect rm` work offline. Connecting needs Cloudflare or GitHub to answer (lpc checks the token
before it keeps it); without internet that check fails with exit code 12 (`network`) and nothing is stored. None of it
needs the LogicPacks API.

## Related

- [lpc deploy](deploy.md): uses the Cloudflare connection
- [lpc push](push.md): uses the GitHub connection
- [lpc share](share.md): `--domain` uses the Cloudflare connection
- [lpc command docs](README.md)
