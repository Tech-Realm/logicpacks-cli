# lpc note: notes in your spaces

Read, write, edit, search and comment on the notes in your [spaces](spaces.md). Notes go to your main space unless you
name another with `--space S`, or write the note as `space:note` (the `ref` a search hit gives you).

Notes are local first: every command here works with no account and no network. A note in a shared space syncs through
the LogicPacks API when it answers, and waits on this computer when it does not.

## Synopsis

```sh
lpc note [ls] [--space S] [--category C] [--limit N] [--runs]
lpc note read NOTE [--space S]
lpc note new TITLE... [--body TEXT | --file F | stdin] [--space S] [--category C] [--tags T] [--link URL]
lpc note edit NOTE [--body TEXT | --file F | stdin | --append TEXT] [--title T] [--category C] [--tags T] [--space S]
lpc note search WORDS... [--space S] [--category C] [--limit N] [--runs] [--sync]
lpc note comment NOTE TEXT... [--body TEXT] [--kind comment|issue|fix|run] [--space S]
```

Every form takes `--json` and `--offline` anywhere on the line. `lpc note add` is the same as `lpc note new`.

`NOTE` is a note's name (`deploy-steps`), its title (`"Deploy steps"`) or a full ref (`@you/research:deploy-steps`).

### Who wrote it

Each note and comment records its author: `@handle` for a person at a terminal, `agent:<name>@<handle>` for an agent.
A command with no terminal counts as an agent; set `LP_AGENT=<name>` so your agent signs with its own name (otherwise
it is `agent:cli`). Before you sign in, the handle is `local`.

### No secrets in notes

Every write goes through the same secret check as the rest of LogicPacks. A note or comment with a value that looks like
a key, token or password is refused (exit 13) and nothing is written. Keep the value in the vault and write
`{{key:NAME}}` in the note instead. When the refused text came from your editor, lpc keeps it in a draft outside the
space and tells you where.

## Options

| option | what it does | status |
|---|---|---|
| `--json` | one JSON object on stdout; human text on stderr | built |
| `--offline` | no network: local copies only (also `LPC_OFFLINE=1`) | built |
| `--space S` | the space: `main` (default), a slug or `owner/slug` | built |
| `--category C` | `ls`, `search`: only this category; `new`, `edit`: set it (default for new notes: `Inbox`) | built |
| `--limit N` | `ls`: notes to list (default 50); `search`: hits (default 20) | built |
| `--runs` | `ls`, `search`: agent run logs instead of notes | built |
| `--body TEXT` | `new`, `edit`, `comment`: the text | built |
| `--file F` | `new`, `edit`: read the text from a file | built |
| `--append TEXT` | `edit`: add text at the end | built |
| `--title T` | `edit`: rename the note's title | built |
| `--tags T` | `new`, `edit`: comma separated tags | built |
| `--link URL` | `new`: a link recorded in the frontmatter | built |
| `--kind K` | `comment`: `comment` (default), `issue`, `fix` or `run` | built |
| `--sync` | `search`: sync shared spaces first, when the API answers | built |
| `dump TEXT` | quick dump into today's inbox note (today: `logicpacks note dump`) | planned |
| `rm NOTE` | delete a note | planned |

With no text flag, `new`, `edit` and `comment` read the text from stdin. `lpc note edit NOTE` with no change flags at a
terminal opens `$EDITOR` (Notepad on Windows); it never does that with `--json` or without a terminal.

## Examples

### Mac and Linux

```sh
lpc note new "Deploy steps" --body "lpc deploy, then check the url" --category How-To
git log -5 --oneline | lpc note new "Last changes" --space research
lpc note search deploy
lpc note read deploy-steps
lpc note edit deploy-steps --append "Works on Windows too."
lpc note comment deploy-steps "fails on a fresh folder" --kind issue
lpc note ls --space research --json
```

### Windows (PowerShell)

```powershell
lpc note new "Deploy steps" --body "lpc deploy, then check the url"
Get-Content .\notes.md -Raw | lpc note new "Imported notes"
lpc note search deploy --json | ConvertFrom-Json | Select-Object -ExpandProperty results | Select-Object ref, title, snippet
lpc note read deploy-steps --json | ConvertFrom-Json | Select-Object -ExpandProperty body
```

## JSON output

Every success has `ok: true` (plus `command` and `exit_code` when run through the lpc router).

- `ls`: `space`, `notes` (newest first: `note`, `path`, `title`, `category`, `tags`, `author`, `mtime`), `categories`
  (`key`, `name`, `notes`), `runs`
- `read`: `space`, `note`, `ref`, `title`, `category`, `tags`, `author`, `path`, `mtime`, `frontmatter`, `body` (the text
  without frontmatter), `text` (the whole file), `comments` (each: `id`, `author`, `created`, `kind`, `body`, `target`,
  `file`, and `env` with the writer's OS, CPU and lp version on issues), and `offline` when the shared copy could not sync
- `new`: `space`, `note`, `ref`, `path`, `title`, `category`
- `edit`: `space`, `note`, `ref`, `path`, `changed`
- `comment`: `space`, `note`, `ref`, `id`, `kind`
- `search`: `query`, `spaces`, `results` (best first: `ref`, `space`, `note`, `title`, `category`, `tags`, `file`,
  `path`, `snippet`, `score`, `mtime`), `ms`
- writes to a shared space also carry `sync`: `ok`, or `later` (saved here, syncs when the API answers) with
  `note_sync` saying why

Errors: `{"ok": false, "exit_code": N, "error": {"code", "message", "hint"}, "command": "note"}`, for example:

```json
{"ok": false, "error": {"code": "not_found", "message": "no note 'nope' in local/main (lpc note search ...)", "hint": "lpc spaces ls / lpc note search WORDS"}, "exit_code": 6, "command": "note"}
```

## Exit codes

| code | meaning |
|---|---|
| 0 | done |
| 1 | failed |
| 2 | bad action, option or argument (also `edit` with nothing to change and no terminal) |
| 6 | no such note or space |
| 13 | refused: a secret-looking value, or no write access to a shared space |
| 130 | stopped with Ctrl-C |

## Offline

Reading, writing, editing, searching and commenting all work offline on the local copy. Writes to a shared space are
kept here and sync the next time the API answers; their JSON says `sync: later`. Only access checks wait: the account
checks your role again when the note syncs.

## Related

- [lpc spaces](spaces.md): list, make, open and search spaces
- [lpc agent-help](agent-help.md): the short recipe agents use for notes
- [Ledgers](../ledgers.md): the same notes from `logicpacks note` and the Mac app, with sharing and invites

## TODO for owners

- M15: `lpc note dump` and `lpc note rm` (planned above), or drop them from this page.
- M14b: `lp/lpc/spec.py` lists `note add|read|search` with JSON `{note: {space, slug, text}}`; take `SPEC` and `AGENT_HELP` from `lp/lpc/cmd_note.py` instead.
- M14b: include `cmd_note.AGENT_HELP` in `lpc agent-help` and llms.txt.
- M10: the same calls in the SDK.
