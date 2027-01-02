# lpc code

Open the coding workspace for a folder in your browser.

## Synopsis

```sh
lpc code [DIR] [--no-open] [--json]
```

The coding workspace is a local server on `127.0.0.1` that serves your folder (files, editor, terminal, agent). With no
folder, lpc uses the current folder. One server runs per folder: a second `lpc code .` reuses the running one, and each
call prints a fresh one-time pair link (`http://127.0.0.1:<port>/pair#token=...`).

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder to open (default: the current folder) | built |
| `--no-open` | print the link only, do not open a browser | built |
| `--json` | print one JSON line instead of text (see JSON output) | built |
| `--yes` | answer yes to every confirm (global flag; `lpc code` asks nothing today) | built |

`LPC_NO_BROWSER=1` works like `--no-open`. Global flags (`--json`, `--yes`, `--no-input`, `--no-open`) work in any position.
See [lpc (hub)](hub.md) for the other environment settings and [exit codes](exit-codes.md) for the shared table.

## Examples

### Mac and Linux

```sh
lpc code .
lpc code ~/projects/my-app --no-open
lpc code . --json --no-open
```

### Windows (PowerShell)

```powershell
lpc code .
lpc code $HOME\projects\my-app --no-open
lpc code . --json --no-open
```

Text output is one line on stdout, `code <folder name>: <link>`, and a timing line on stderr such as
`(started in 180 ms)` or `(reused in 40 ms)`.

## JSON output

`--json` prints one line. On success:

- `ok`: `true`
- `kind`: `"code"`
- `folder`: the full path of the folder
- `url`: the one-time pair link
- `port`: the local port
- `pid`: the server's process id
- `reused`: `true` when a running server was reused
- `ms`: time taken in milliseconds
- `opened`: `true` when a browser was opened
- `command`: `"code"`, and `exit_code`: `0`

On failure: `{"ok": false, "error": {"code": "<name>", "message": "...", "hint": "..."}, "exit_code": N, "command": "code"}`.

## Exit codes

| code | meaning |
|---|---|
| 0 | the workspace is running and the link was printed |
| 1 | the server could not start (`lpc doctor` helps) |
| 2 | unknown option |
| 6 | `not_found`: the folder does not exist (`lpc code /nope` says `no such folder /nope`) |
| 8 | `conflict`: another lpc holds this folder's lock |
| 9 | `missing_dependency`: the lpws binary is not on this computer and could not be fetched or checked |
| 11 | `timeout`: the server did not answer in time |
| 130 | stopped with Ctrl-C |

With `--json`, `lpc code /nope` prints
`{"ok": false, "error": {"code": "not_found", "message": "no such folder /nope"}, "exit_code": 6, "command": "code"}`.

## Offline

- The workspace runs on your computer and needs no network once the binaries are on disk.
- The first run fetches the binaries and checks their sha256. With no network, that fails with exit code 9
  (`missing_dependency`).
- The LogicPacks API is checked in the background and lpc never waits for it. When it does not answer, the agent uses
  your own AI keys and local models. LogicPacks credits light up by themselves when the API answers.

## Related

- [lpc (hub)](hub.md): the LogicPacks page with every tile
- [lpc stop](stop.md): stop the workspace
- [lpc doctor](doctor.md): binaries, keys, tools and ports on this computer
