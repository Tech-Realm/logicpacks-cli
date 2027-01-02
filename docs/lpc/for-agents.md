# lpc for coding agents

How to drive `lpc` from a coding agent (Claude Code, Codex, Cursor, Aider, a CI job, your own script).
Every transcript on this page is run for real by `tests/test_docs_for_agents.py` with the LogicPacks API down,
so what you see is what lpc prints today. If lpc changes its output, that test fails until this page is updated.

## The contract

1. Add `--json` to every call. stdout is exactly one JSON object on one line; anything for people goes to stderr.
2. Read the exit code first, then `ok`. On failure read `error.code` and `error.hint`: the hint is the next thing to run.
3. lpc never prompts when stdin is not a terminal, and never with `--json`. A step that needs a yes exits 5 (`needs_confirm`).
   Add `--yes` only when the person asked for that exact action (renting a GPU costs money; `deploy`, `push` and `share` publish).
4. Add `--no-open` so lpc prints links instead of opening a browser on the person's screen.
5. lpc never prints keys. Keys live in the local key store; account keys come as lp placeholders. Do not try to read them.
6. When the LogicPacks API does not answer, lpc says so plainly (exit 4 for commands that need it, `"api": false` elsewhere)
   and everything on the person's own keys and local models keeps working. Do not retry in a loop: tell the person.

The full reference (every command, flag, JSON field and exit code) is one call away and is always in step with the
installed version:

```console
$ lpc agent-help --json
```

`lpc agent-help --llms` prints the same as [llms.txt](../../lp/lpc/llms.txt), and `lpc agent-help --agents-md` a short block
to paste into `AGENTS.md` or `CLAUDE.md`.

## Success and error shapes

Success: `{"ok": true, ...fields..., "command": "NAME", "exit_code": 0}`.
Failure: `{"ok": false, "error": {"code": "NAME", "message": "...", "hint": "..."}, "command": "NAME", "exit_code": N}`.
`error.code` is always the name of the exit code in the table below.

## Exit codes

| Code | Name | What the agent should do |
| --- | --- | --- |
| 0 | `ok` | Use the JSON. |
| 1 | `error` | Show `error.message` to the person; do not retry blindly. |
| 2 | `usage` | Fix the call (`error.hint` has the right usage, `lpc agent-help --json` has every flag). |
| 3 | `not_signed_in` | Ask the person to run `lpc login`, or use their own provider key. |
| 4 | `api_unavailable` | The LogicPacks API is down: say so, carry on with own keys and local models. |
| 5 | `needs_confirm` | Ask the person. Rerun with `--yes` only if they say yes. |
| 6 | `not_found` | The named thing does not exist: list first (`lpc spaces ls`, `lpc note search`). |
| 7 | `limit` | Out of credits or rate limited: tell the person. |
| 8 | `conflict` | Busy or the name is taken: wait, or pick another name. |
| 9 | `missing_dependency` | A tool, binary or key is missing: `lpc doctor --json` says which. |
| 10 | `unsupported` | Not in this build or on this OS yet. |
| 11 | `timeout` | Timed out: retry once at most. |
| 12 | `network` | GitHub, Cloudflare or a provider is unreachable. |
| 13 | `forbidden` | Signed in, but this key or role may not do it. |
| 14 | `name_clash` | Another program named lpc (the CUPS printer command) comes first in PATH: run lpc by its full path. |
| 130 | `interrupted` | Stopped with Ctrl-C. |
| 143 | `terminated` | Stopped from outside (SIGTERM; SIGHUP exits 129). What it started was stopped first. |

## Transcripts

Output is shown pretty printed; lpc prints it on one line. A value in angle brackets, like `<number>` or
`<LP_HOME>`, changes from run to run (times, scores, the state folder). `[exit N]` is the exit code.
They run in this order on a fresh computer with no sign-in and no keys.

### 1. Which lpc is this

```console
$ lpc version --json
{
  "ok": true,
  "version": "<version>",
  "binaries": "<version>",
  "command": "version",
  "exit_code": 0
}
[exit 0]
```

### 2. Who am I, and is the API up

Not signed in is exit 3, but the summary is still there. `api` is `true`, `false`, or `null` when lpc has not
checked yet (run `lpc doctor --json` to check).

```console
$ lpc whoami --json
{
  "ok": false,
  "signed_in": false,
  "handle": null,
  "plan": null,
  "credits": null,
  "account_keys": [],
  "own_keys": [],
  "key_hint": null,
  "api": "<true, false or null>",
  "api_base": "<the API url>",
  "ai_base": "<the API url>/ai/v1",
  "checked": null,
  "source": null,
  "error": {
    "code": "not_signed_in",
    "message": "not signed in to LogicPacks",
    "hint": "lpc login"
  },
  "command": "whoami",
  "exit_code": 3
}
[exit 3]
```

### 3. Signing in while the API is down

`lpc login` is a device sign-in: the person approves it in the browser. An agent can run `lpc login --no-open --json`
and hand the link to the person. When the API does not answer, lpc says so and stops:

```console
$ lpc login --no-open --json
{
  "ok": false,
  "error": {
    "code": "api_unavailable",
    "message": "The LogicPacks API is not answering right now (<the API url>), so lpc cannot sign you in. Everything that runs on your own keys keeps working.",
    "hint": "try `lpc login` again later; own keys and local models work without it"
  },
  "exit_code": 4,
  "command": "login"
}
[exit 4]
```

### 4. Notes in spaces (work offline)

Spaces and notes are local first and sync when the API answers, so an agent can keep notes with no sign-in.

```console
$ lpc spaces new Research --json
{
  "ok": true,
  "space": "local/research",
  "path": "<LP_HOME>/ledgers/local/research",
  "local": true,
  "synced": false,
  "existed": false,
  "notes": 0,
  "command": "spaces",
  "exit_code": 0
}
[exit 0]
```

```console
$ lpc note new "Build log" --space Research --body "tests green on py3.12" --json
{
  "ok": true,
  "space": "local/research",
  "note": "build-log",
  "ref": "local/research:build-log",
  "path": "<LP_HOME>/ledgers/local/research/build-log.md",
  "title": "Build log",
  "category": "Inbox",
  "command": "note",
  "exit_code": 0
}
[exit 0]
```

A body can also come on stdin, which avoids shell quoting trouble for long text:

```console
$ echo "next: docs for agents" | lpc note new "Next steps" --space Research --json
{
  "ok": true,
  "space": "local/research",
  "note": "next-steps",
  "ref": "local/research:next-steps",
  "path": "<LP_HOME>/ledgers/local/research/next-steps.md",
  "title": "Next steps",
  "category": "Inbox",
  "command": "note",
  "exit_code": 0
}
[exit 0]
```

```console
$ lpc note search green --json
{
  "ok": true,
  "query": "green",
  "spaces": ["local/research"],
  "results": [
    {
      "space": "local/research",
      "note": "build-log",
      "ref": "local/research:build-log",
      "title": "Build log",
      "category": "Inbox",
      "tags": "",
      "file": "build-log.md",
      "score": "<number>",
      "mtime": "<number>",
      "snippet": "<a line of the note>",
      "path": "<LP_HOME>/ledgers/local/research/build-log.md"
    }
  ],
  "ms": "<number>",
  "command": "note",
  "exit_code": 0
}
[exit 0]
```

```console
$ lpc note comment build-log "checked by the agent" --space Research --json
{
  "ok": true,
  "space": "local/research",
  "note": "build-log",
  "ref": "local/research:build-log",
  "id": "<comment id>",
  "kind": "comment",
  "command": "note",
  "exit_code": 0
}
[exit 0]
```

A name that does not exist is exit 6, with a hint on how to find the right one:

```console
$ lpc note read nope --space Research --json
{
  "ok": false,
  "error": {
    "code": "not_found",
    "message": "no note 'nope' in local/research (lpc note search ...)",
    "hint": "lpc spaces ls / lpc note search WORDS"
  },
  "exit_code": 6,
  "command": "note"
}
[exit 6]
```

### 5. Anything that costs money waits for a yes

Without `--yes`, renting a GPU stops before anything is rented. Ask the person first; only then rerun with `--yes`.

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

`lpc gpu ls --json` is always safe: it only lists.

```console
$ lpc gpu ls --json
{
  "ok": true,
  "rentals": [],
  "notes": [],
  "command": "gpu",
  "exit_code": 0
}
[exit 0]
```

### 6. Image and video need a key or a sign-in

With no own key and no sign-in, `lpc gen` says which of the two to get:

```console
$ lpc gen image "a red fox, studio light" --json
{
  "ok": false,
  "error": {
    "code": "not_signed_in",
    "message": "Not signed in to LogicPacks: run `lpc login` for credits, or use your own key (lpc keys add replicate|openai).",
    "hint": "lpc login, or lpc keys add openai"
  },
  "exit_code": 3,
  "command": "gen"
}
[exit 3]
```

### 7. Connections and servers

```console
$ lpc connect ls --json
{
  "ok": true,
  "connections": [
    {"name": "cloudflare", "connected": false, "env": false},
    {"name": "github", "connected": false, "env": false}
  ],
  "command": "connect",
  "exit_code": 0
}
[exit 0]
```

`lpc code . --no-open --json` starts (or reuses) the folder's workspace and answers with `url`, `port`, `pid`, `reused`
and `ms`; `lpc stop . --json` or `lpc stop --all --json` stops it. Nothing runs here, so nothing is stopped:

```console
$ lpc stop --all --json
{
  "ok": true,
  "stopped": [],
  "skipped": [],
  "command": "stop",
  "exit_code": 0
}
[exit 0]
```

### 8. A wrong call

```console
$ lpc code --port-typo 9 --json
{
  "ok": false,
  "error": {
    "code": "usage",
    "message": "unknown option --port-typo",
    "hint": "lpc code --help, or lpc agent-help"
  },
  "exit_code": 2,
  "command": "code"
}
[exit 2]
```

### 9. Attaching a file waits for a person (approvals)

`lpc mail send|draft --attach FILE` from an agent (no terminal, `--json`, or an agent environment) stops with exit 5 and
a `code` in the answer: `{"error": {"code": "needs_confirm", ...}, "needs_confirm": {"scope": "mail.attach", "files":
[...], "recipients": [...]}, "code": "K7QM-4XPD"}`. Tell the person the code and what it is for; they run
`lpc approve K7QM-4XPD` in their own terminal or click on the Mail page. Then rerun the exact same command once. Do not
try to approve it yourself: `lpc approve` and `lpc approvals token` refuse agents (exit 13), and that attempt is logged.
A denied action answers exit 13 with `"denied": true`; do not retry it. With a token the person made
(`LPC_APPROVAL_TOKEN`), files in its folder go through without a code. Keys, `.env` files and the vault are refused
before any code exists (exit 13). See [approvals.md](approvals.md).

## Recipe: rent a GPU and work on it

Only when the person asked to rent: it costs money until it is stopped. Agents also need the person's one-time
`lp machine config allow_rent true`, or renting exits 13.

```sh
lpc gpu prices RTX4090 --json                           # rents nothing: check the price per hour
lpc gpu RTX4090 --yes --hours 2 --idle 15 --sync --json # rents, copies this folder to ~/<folder name>, no terminal
cat .lpc/gpu.json                                       # id, ssh, remote_dir, stop, sync_cmd (GPU-ACCESS.md to read)
```

Then work on it over the `ssh` command from the answer, and sync when you need to:

```sh
lpc gpu sync ID --push --json                           # send your local edits up
lpc gpu sync ID --pull --json                           # bring results back (sync.conflicts counts clashes)
lpc gpu stop ID --json                                  # always stop it: brings changes back, then prints the cost
```

With `--json` and no mode flag you get `--note`: the files above and nothing copied. Secrets (`.env`, keys, `.ssh/`,
`.logicpacks/`, token files) never leave this computer; do not pass `--with-secrets` unless the person named the file.
A file that changed on both sides: the newer wins, the other copy is in `.lpc/conflicts/`; a file deleted on the GPU
is moved to `.lpc/trash/` here (kept 7 days). Exit 1 from a sync means the
copy failed and the GPU still runs: stop it. See [lpc gpu](gpu.md#what-goes-on-the-gpu).

## Calling lpc from a script

The three snippets below do the same thing: run lpc, branch on the exit code, and read the JSON.
On Windows, `pipx install logicpacks` puts `lpc.exe` on PATH, so the same commands work in PowerShell.

### Python (any OS)

```python
import json
import subprocess

LPC = ["lpc"]


def lpc(*args):
    """Run lpc with --json; returns (exit code, the JSON object)."""
    p = subprocess.run(LPC + list(args) + ["--json", "--no-open"], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, encoding="utf-8")
    return p.returncode, json.loads(p.stdout)


rc, me = lpc("whoami")
if rc == 0:
    print("signed in as", me["handle"])
elif rc in (3, 4):
    print("no LogicPacks account here:", me["error"]["hint"])
else:
    raise SystemExit(me["error"]["message"])
```

### sh or bash (Mac and Linux)

```sh
out=$(lpc whoami --json --no-open </dev/null)
rc=$?
case $rc in
  0) echo "signed in" ;;
  3) echo "not signed in: own keys only" >&2 ;;
  4) echo "LogicPacks API down: own keys still work" >&2 ;;
  5) echo "needs a yes from the person" >&2 ;;
  *) echo "lpc failed ($rc): $out" >&2 ;;
esac
```

### PowerShell (Windows)

```powershell
$out = lpc whoami --json --no-open | ConvertFrom-Json
switch ($LASTEXITCODE) {
  0 { "signed in as $($out.handle)" }
  3 { Write-Warning "not signed in: own keys only" }
  4 { Write-Warning "LogicPacks API down: own keys still work" }
  5 { Write-Warning "needs a yes from the person" }
  default { Write-Error "lpc failed ($LASTEXITCODE): $($out.error.message)" }
}
```

## Environment switches

Handy in CI, where flags are awkward to thread through:

| Variable | Same as |
| --- | --- |
| `LPC_JSON=1` | `--json` |
| `LPC_YES=1` | `--yes` (only in a job whose every step was asked for) |
| `LPC_NO_INPUT=1` | `--no-input` |
| `LPC_NO_BROWSER=1` | `--no-open` |
| `LP_HOME` | the state folder (default `~/.logicpacks`): a throwaway one keeps a job away from the person's notes and keys |

## Related

- [llms.txt](../../lp/lpc/llms.txt): the same reference as `lpc agent-help --llms`
- [AGENTS-snippet.md](../../lp/lpc/AGENTS-snippet.md): the block for `AGENTS.md` / `CLAUDE.md`
