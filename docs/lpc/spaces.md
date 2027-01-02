# lpc spaces: your notebooks

A space is a notebook of markdown notes that you and your agents read, write, search and comment on. lpc spaces are
the same notebooks as `logicpacks ledger` and the LogicPacks Mac app (see [ledgers](../ledgers.md)): one space is one
ledger, so a note written in one place shows up in the others.

Spaces are local first. A space is a folder on your computer, and everything on this page works with no account and no
network. Spaces you share, or that people share with you, sync through the LogicPacks API when it answers.

Not to be confused with pack spaces in the `lp` CLI (`lp spaces search`, `lp push`): those hold packs, see
[spaces](../spaces.md). lpc spaces hold notes.

## Synopsis

```sh
lpc spaces [ls] [--refresh]
lpc spaces new NAME [--title T] [--path DIR] [--sync]
lpc spaces open [NAME] [--category C] [--limit N] [--no-open]
lpc spaces search WORDS... [--space S] [--category C] [--limit N] [--runs] [--sync]
lpc spaces serve [--host H] [--port P] [--token T] [--idle-min M] [--state FILE]
lpc spaces stop
```

Every form takes `--json` and `--offline` anywhere on the line.

### Where spaces live

| space | id | folder |
|---|---|---|
| your main space | `@you/main` (`local/main` before you sign in) | `~/.logicpacks/ledgers/<you>/main/` |
| a space you made | `@you/research` | `~/.logicpacks/ledgers/<you>/research/` |
| an adopted notes folder | `@you/<name>` | the folder you gave to `--path`, used as it is |
| a space shared with you | `@owner/slug` | a local copy under `~/.logicpacks/ledgers/<owner>/<slug>/` |

`NAME` can be `main` (the default), a slug (`research`) or `owner/slug`. A new space's name uses `a-z`, `0-9` and `-`,
up to 40 characters. Each note is one markdown file with
frontmatter (`title`, `category`, `tags`, `author`). See [lpc note](note.md).

### Local first, sync when the API answers

- A space made with `lpc spaces new NAME` stays on this computer. It is never uploaded.
- `--sync` makes the space on your LogicPacks account too, so it can be shared and opened on your other computers.
  It needs a sign-in and the API.
- Shared spaces sync when you list, open or search them and the API answers (short timeouts). When it does not, lpc uses
  the local copy and says so: `offline: true` in JSON, `(offline: showing the local copy)` in text.
- A note written to a shared space while offline is kept here and syncs later (`sync: later` in the note's JSON).
- Search uses a local index (SQLite full-text when your Python has it, a plain scan otherwise), so it stays fast with
  thousands of notes and never needs the network.

### The Spaces page and the hub tile

`lpc spaces open` opens the Spaces page in your browser: your spaces, their notes, search, and writing notes. It runs on
`127.0.0.1` from `lpc spaces serve`, which `open` starts in the background (or reuses) and `lpc spaces stop` stops. The
page gets a token in the link (`#token=...`, never sent to a server); every API call needs it, so no other web page can
read your notes. The Spaces tile in the hub (`lpc .`) shows the same page through the hub (planned).

## Options

| option | what it does | status |
|---|---|---|
| `--json` | one JSON object on stdout; human text on stderr | built |
| `--offline` | no network: local copies only (also `LPC_OFFLINE=1`) | built |
| `--no-open` | `open`: print the link, do not open a browser | built |
| `--refresh` | `ls`: ask the API again now instead of using the last answer (one minute) | built |
| `--title T` | `new`: the space's title | built |
| `--path DIR` | `new`: adopt this notes folder as the space; nothing in it is rewritten | built |
| `--sync` | `new`: keep the space on your account too; `search`: sync shared spaces first | built |
| `--category C` | `open`, `search`: only this category | built |
| `--limit N` | `open`: notes to list (default 50); `search`: hits (default 20) | built |
| `--space S` | `search`: one space only | built |
| `--runs` | `search`: agent run logs instead of notes | built |
| `--host H`, `--port P` | `serve`: where to listen (default `127.0.0.1`, any free port) | built |
| `--token T` | `serve`: the token clients send as `X-LPC-Token` (default `LPC_SPACES_TOKEN` or a new random one) | built |
| `--idle-min M` | `serve`: stop after M minutes without a request (0: never) | built |
| `--state FILE` | `serve`: write `{pid, port, token, url}` to FILE (0600) once listening | built |
| `share NAME --to @handle` | share a space with a person (today: `logicpacks ledger share`) | planned |
| `rm NAME` | remove a local space or your copy of a shared one | planned |

## Examples

### Mac and Linux

```sh
lpc spaces                              # same as lpc spaces ls
lpc spaces new research --title "Research notes"
lpc spaces new obsidian --path ~/Documents/Notes    # adopt a folder you already have
lpc spaces new team-wiki --sync         # on your account too, so it can be shared
lpc spaces open research
lpc spaces search "deploy steps" --json
lpc spaces stop
```

### Windows (PowerShell)

```powershell
lpc spaces ls
lpc spaces new research
lpc spaces open research --no-open --json | ConvertFrom-Json | Select-Object url, total
lpc spaces search "deploy steps" --json | ConvertFrom-Json | Select-Object -ExpandProperty results
```

## JSON output

Every success has `ok: true` (plus `command` and `exit_code` when run through the lpc router).

- `ls`: `spaces` (a list; each has `id`, `owner`, `slug`, `title`, `notes`, `local`, `synced`, `here`, `role`, `group`
  (`own`, `shared` or `public`), `path`, and `removed` when the owner no longer shares it with you), `api` (`online`,
  `offline` or `skipped` when offline is set or you are not signed in), `handle`, `signed_in`, `account` (the signed-in
  account's handle, or null), `sync` (`ready`, `claim_needed`, `mismatch` or `local`)
- `claim`: `handle`, `claimed`, `already` (and `local_spaces` after a claim)
- `import-check DIR`: a read-only report: `source`, `space`, `verdict`, `counts` and the issues it found; writes nothing
- `new`: `space` (the id), `path`, `local`, `synced`, `notes` (count), and `existed` for a local space
- `open`: `space`, `path`, `local`, `notes` (newest first: `note`, `path`, `title`, `category`, `tags`, `author`, `mtime`),
  `total`, `runs`, `categories` (`key`, `name`, `notes`), `url` and `opened` when the page runs (`page` instead, saying
  why, with `--no-open --json`: an agent reading notes starts no server), `offline` when the shared copy could not sync
- `search`: `query`, `spaces` (the ids searched), `results` (best first: `ref`, `space`, `note`, `title`, `category`,
  `tags`, `file`, `path`, `snippet`, `score`, `mtime`), `ms`
- `stop`: `stopped`

Errors: `{"ok": false, "exit_code": N, "error": {"code", "message", "hint"}, "command": "spaces"}`.

## Exit codes

| code | meaning |
|---|---|
| 0 | done |
| 1 | failed |
| 2 | bad action, option or argument |
| 3 | `new --sync` without a sign-in (run `lpc login`) |
| 4 | `new --sync` and the LogicPacks API is not answering (make it local now; it can sync later) |
| 6 | no such space |
| 13 | refused: you have no access to that shared space |
| 130 | stopped with Ctrl-C |

## Offline

Everything works offline except `new --sync`. `ls` lists your local spaces and the copies of shared ones with
`api: offline`; `open` and `search` use the local copies and say so. Nothing is lost: notes written offline to a shared
space sync the next time the API answers.

## Related

- [lpc note](note.md): read, write, edit, search and comment on notes
- [lpc login](login.md): sign in, needed for `--sync` and shared spaces
- [lpc agent-help](agent-help.md): how an agent searches and writes your notes
- [Ledgers](../ledgers.md): sharing, invites and roles with `logicpacks ledger`

## TODO for owners

- M15 and M3: the Spaces tile in the hub, proxying `lpc spaces serve` (the page and its API are built; the tile is not).
- M15: `lpc spaces share NAME --to @handle` and `lpc spaces rm NAME` (planned above), or drop them from this page.
- M14b: `lp/lpc/spec.py` describes spaces as `{spaces: [{name, notes}]}`; take `SPEC` from `lp/lpc/cmd_spaces.py` instead.
- M14b: register `spaces` and `note` in the router (`lp/lpc/main.py`) when M15 merges.
- M10: the same calls in the SDK (`logicpacks` package), local first like the CLI.
