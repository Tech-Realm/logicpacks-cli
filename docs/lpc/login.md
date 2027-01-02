# lpc login: sign in to your LogicPacks account

Connect this computer to your LogicPacks account, the same way you sign in to Claude Code: lpc shows a code, your browser
approves it, and the terminal finishes by itself. After that, `lpc gen image`, `lpc gen video`, `lpc gpu`, the agent in
`lpc code` and Creative Studio can run on your LogicPacks credits with no provider keys of your own.

This page also covers `lpc whoami`, `lpc credits` and `lpc logout`.

You do not need an account for lpc. Your own keys (OpenAI, Anthropic, OpenRouter, Gemini, Vast and others) and local
models (Ollama, LM Studio) work without signing in. Signing in adds credits and the keys stored on your account.

## Synopsis

```sh
lpc login [--no-open] [--force] [--json]
lpc login --start [--json]
lpc login --finish [--json]
lpc login --with-key [--json]          # the key is read from stdin, never from argv
lpc whoami [--cached] [--json]
lpc credits [--cached] [--json]          # just the credits part of whoami
lpc logout [--json]
```

`--json`, `--yes`, `--no-input` and `--no-open` are lpc's global flags: they work on every command, in any position
(see [agent-help](agent-help.md)).

### How the sign-in works

1. `lpc login` asks the LogicPacks API for a one-time code and prints it with a link:

   ```text
   Sign in to LogicPacks: open this link and click Allow (the code there: ABCD-EFGH)
     https://logicpacks.io/access/device?code=ABCD-EFGH
   Waiting for the browser ... (Ctrl-C to stop)
   ```

2. Your browser opens the link (unless you pass `--no-open`). Sign in there as you do today (Google or email), check
   that the code on the page is the code in your terminal, and click Allow.
3. lpc polls every few seconds and finishes by itself: `Signed in as @you (plan). Credits: AI $4.50, Studio $2.00, GPU 30 credits.`

The code expires after about 10 minutes. On a computer with no browser (ssh, a server), use `--no-open` and approve
the code on any other device: your phone works.

### What lpc pulls from your account

| what | where it goes | printed? |
|---|---|---|
| sign-in: one key for this computer, made by the account when you click Allow | the local key store (vault) as `LOGICPACKS_API_KEY`, shared with `lp login` | never |
| handle and plan | `~/.logicpacks/lpc-account.json` (no secrets in it) | yes |
| credits: AI (USD), Studio (USD), GPU credits, compute credits | the same cache file, refreshed by `lpc login` and `lpc whoami` | yes |
| vault keys stored on your account | placeholders only (`lp_sealed_...`) in `~/.logicpacks/remote.json`, used through keyd | names only |

Vault keys stay sealed. The value of a key never comes to your computer: lpc, the agent and every child process get a
placeholder, and keyd swaps in the real value only on the way out to the host the key is allowed for. lpc never prints a
key, never writes one to a log and never passes one in a command line.

### Which route a feature takes

Every feature asks one place for its credentials (see the contract for owners in `lp/lpc/account.py`):

- you have your own key for that feature: lpc uses your own key;
- otherwise, you are signed in, the API answers and you have credits left: lpc uses your LogicPacks credits;
- otherwise: the command says plainly what is missing (sign in, add a key, or the API is not answering).

`LPC_PREFER=credits` turns this around: credits first, your own key as the fallback.

## Options

### lpc login

| option | what it does | status |
|---|---|---|
| `--no-open` | do not open a browser; print the link and the code (alias `--no-browser`) | built |
| `--json` | one JSON object on stdout; progress text goes to stderr (see JSON output) | built (router) |
| `--start` | for agents: print `verify_url` and `user_code` as JSON and return at once | built |
| `--finish` | for agents: wait for any code started with `--start` to be approved, then finish the sign-in | built |
| `--with-key` | paste a LogicPacks key made on logicpacks.io/access; read from stdin, never echoed, checked with the API before it is kept | built |
| `--force` | sign in again, also when this computer is already signed in (another account) | built |
| `--yes` | accepted for scripts; the sign-in itself asks nothing (alias `-y`) | built (router) |
| `--no-input` | never prompt; with `--with-key` the key is then read from stdin | built (router) |
| `--timeout SECONDS` | stop waiting for the browser after this long (today the code's own expiry, about 10 minutes, applies) | planned |

### lpc whoami

| option | what it does | status |
|---|---|---|
| `--json` | the account as one JSON object (see JSON output) | built (router) |
| `--cached` | no network: show what lpc knew last | built |

### lpc credits

| option | what it does | status |
|---|---|---|
| `--json` | the credits as one JSON object (see JSON output) | built (router) |
| `--cached` | no network: the last known numbers | built |

### lpc logout

| option | what it does | status |
|---|---|---|
| `--json` | one JSON object on stdout | built (router) |
| `--all-computers` | switch off every key the account made for your computers, not only this one | planned |

### Environment

| variable | what it does | status |
|---|---|---|
| `LOGICPACKS_API_KEY` | use this key instead of the vault (CI, containers); lpc then counts as signed in | built |
| `LPC_NO_BROWSER=1` | same as `--no-open`, for every command | built |
| `LPC_API_BASE` | point lpc at another LogicPacks API address (also `LP_REGISTRY`) | built |
| `LPC_API_OFF=1` | treat the LogicPacks API as down (tests, flights) | built |
| `LPC_PREFER` | `auto` (default), `credits` or `own`: which route a feature takes first | built |
| `LP_AI_URL` | another AI gateway address for credits | built |
| `LP_HOME` | move lpc's own folder (default `~/.logicpacks`) | built |

## Examples

### Mac and Linux

```sh
lpc login                         # opens the browser, finishes by itself
lpc login --no-open               # over ssh: approve the printed code on your phone
lpc whoami
lpc whoami --json | jq .credits
lpc logout
```

An agent or a script without a terminal, in two steps (the person approves in between):

```sh
lpc login --start --json          # {"verify_url": "...", "user_code": "ABCD-EFGH", "expires_in": 600, "next": "..."}
# show verify_url and user_code to the person, then:
lpc login --finish --json         # waits for the Allow, then {"ok": true, "handle": "...", "credits": {...}, ...}
```

CI and containers: make a key on logicpacks.io/access, store it as a secret in your CI, and expose it as
`LOGICPACKS_API_KEY`. No `lpc login` is needed:

```sh
LOGICPACKS_API_KEY="$LP_KEY_FROM_CI_SECRET" lpc whoami --json
```

To keep a pasted key in this computer's vault instead, pipe it in (it is never an argument):

```sh
printf '%s\n' "$LP_KEY_FROM_CI_SECRET" | lpc login --with-key --json
```

### Windows (PowerShell)

```powershell
lpc login
lpc login --no-open
lpc whoami --json | ConvertFrom-Json | Select-Object handle, credits
$env:LP_KEY_FROM_CI_SECRET | lpc login --with-key --json
lpc logout
```

## JSON output

Every answer is one JSON object with `ok`, plus `command` (`login`, `whoami`, `logout`) and `exit_code` when it runs
through the lpc router.

`lpc login --json` on success:

- `handle`: your account handle
- `plan`: your plan name, or `null`
- `credits`: `{"ai_usd", "studio_usd", "gpu_credits", "compute_credits"}`; a field the account did not send is missing or `null`
- `account_keys`: the names of the vault keys from your account (names only)
- `stored`: where the key was kept (`LOGICPACKS_API_KEY in the local vault (this computer only)`)

When this computer is already signed in, `lpc login --json` prints `already: true`, `handle`, `plan` and `credits` and
changes nothing (use `--force` for another account).

`lpc login --start --json` prints `verify_url`, `user_code`, `expires_in` (seconds) and `next` (what to do).

`lpc whoami --json` prints:

- `signed_in`: `true` or `false`
- `handle`, `plan`, `credits`, `checked` (Unix time of the last refresh), `source` (which API answer filled it)
- `account_keys`: vault key names from your account; `own_keys`: names of your own keys on this computer
- `key_hint`: a masked hint of this computer's key (its first 4 and last 3 characters), never the key
- `api`: `true` (answering), `false` (not answering) or `null` (not checked yet)
- `api_base` and `ai_base`: the API and AI gateway addresses lpc uses
- `note`: only when something needs saying (the API is down, the key was refused)
- when not signed in: `ok` is `false`, `error.code` is `not_signed_in` and the exit code is 3; the fields above are still there

`lpc credits --json` prints `handle`, `plan`, `credits` (the same object as `lpc whoami`: `ai_usd`, `studio_usd`,
`gpu_credits`, `compute_credits`), `checked` and `api`. Not signed in: exit 3 (`not_signed_in`). The API not answering:
exit 4 (`api_unavailable`), with the last known `credits` and `checked` in the error object (`--cached` shows them with exit 0).

`lpc logout --json` prints `was_signed_in`, `handle`, `key_switched_off` (`true` when the key was also switched off on
your account) and `note` (only when `LOGICPACKS_API_KEY` is still set in the shell).

Errors use lpc's one shape:

```json
{"ok": false, "error": {"code": "api_unavailable", "message": "The LogicPacks API is not answering right now (...)", "hint": "try `lpc login` again later; own keys and local models work without it"}, "exit_code": 4, "command": "login"}
```

## Exit codes

| code | meaning |
|---|---|
| 0 | signed in (or already signed in); `logout`: done |
| 1 | the sign-in failed for another reason |
| 2 | bad option, or a pasted key that is not a LogicPacks key |
| 3 | `whoami`, `credits`: not signed in |
| 4 | the LogicPacks API is not answering (`api_unavailable`; `credits` too, while `whoami` shows the last known state) |
| 6 | `--finish` with no sign-in waiting (`not_found`): run `lpc login --start` first |
| 11 | the code expired before anyone clicked Allow (`timeout`) |
| 13 | the account refused the key (`forbidden`): make a new one, or `lpc login --force` |
| 130 | stopped with Ctrl-C |

## Offline

When the LogicPacks API does not answer, `lpc login` says so and exits 4:

```text
lpc login: The LogicPacks API is not answering right now (https://api.logicpacks.io), so lpc cannot sign you in. Everything that runs on your own keys keeps working.
  hint: try `lpc login` again later; own keys and local models work without it
```

`lpc whoami` then shows what lpc knew last, with a note that the API is not answering. Features keep using your own keys
and local models. Credits light up again by themselves when the API answers: lpc checks in the background, nothing needs
restarting.

`lpc logout` always works offline: the key leaves this computer at once. When the account cannot be reached to switch
the key off, lpc says so and points to https://logicpacks.io/access?tab=keys.

## Related

- [lpc init](init.md): sign in and set a folder up in one step
- [lpc agent-help](agent-help.md): how a coding agent drives lpc (flags, exit codes, JSON)
- [lpc spaces](spaces.md) and [lpc note](note.md): your notes; shared spaces sync when you are signed in
- [Managed keys](../managed-keys.md) and [keys](../keys.md): how sealed vault keys and keyd work

## TODO for owners

- M14a: this page follows the `lpc/login` worktree as of 31 Dec (lpc's error shape from `lp/lpc/out.py`, exits 6, 11 and 13); commit it and send the lead the sha.
- M14a: `--timeout SECONDS` for `lpc login` and `lpc login --finish` (planned above).
- M14a: `lpc logout --all-computers` (planned above), or drop it from this page.
- M14b: `lp/lpc/spec.py` still has a placeholder for `login` (credits as `ai`, `studio`, `gpu`); take `SPEC` from `lp/lpc/cmd_login.py`, `cmd_init.py` and add `logout` and `whoami`.
- M3: show `account.summary()` (handle, credits, API state) in the hub header, with Sign in and Use my own keys buttons.
- M12: the API side, `GET /v1/lpc/account` with credits and key placeholders; until then lpc falls back to the AI gateway check (handle and AI credits only).
