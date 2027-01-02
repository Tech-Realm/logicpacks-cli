# lpc (hub): `lpc`, `lpc .`, `lpc DIR`

Open the LogicPacks page for a folder: code, Creative Studio, terminal and the agent, in your browser.

## Synopsis

```sh
lpc [DIR] [--kind KIND] [--no-open] [--json]
lpc .
lpc hub [DIR]
```

With no folder, lpc uses the current folder. The page runs on your own computer at `127.0.0.1`. One hub runs per user
(its state is in `~/.logicpacks/hub`): a second `lpc .`, from any folder, reuses it, opens that folder on it and gives you
a fresh signed-in link in a few milliseconds.

The browser opens with a one-time link, so the page on localhost is signed in for you and nobody else can use the link
later. The tiles (coding, Creative Studio, terminal, Jupyter, Python, Spaces, Email) start their own local servers when
you first open them.

When the installed lpws binary is an older one without the hub page, `lpc .` opens the coding workspace instead and says
so on stderr (`the LogicPacks page is coming in this build; opening the coding workspace`).

First open of a folder: the hub sets the folder up in pack format (`.logicpacks/`, `PACK.md`, an `AGENTS.md` block, a `CLAUDE.md` pointer and `.gitignore` lines), the same as
[lpc init](init.md) without the sign-in.

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder to open (default: the current folder) | built |
| `--no-open` | print the link only, do not open a browser | built |
| `--kind KIND` | open the page on this tile, for example `code` or `creative` (put the folder first: `lpc . --kind code`) | built |
| `--json` | print one JSON line instead of text (see JSON output) | built |
| `--yes` | answer yes to every confirm (global flag; the hub asks nothing today) | built |

Global flags work on every lpc command, in any position: `--json`, `--yes` (alias `-y`), `--no-input` and `--no-open`.
The same as environment variables: `LPC_JSON=1`, `LPC_YES=1`, `LPC_NO_INPUT=1`, `LPC_NO_BROWSER=1`. See
[exit codes](exit-codes.md) for the one table all lpc commands share.

Environment:

- `LPC_NO_BROWSER=1` works like `--no-open` for every command.
- `LP_HOME` moves lpc's own folder (default `~/.logicpacks`).
- `LPC_BIN_DIR=/path/to/release` uses local builds of the binaries from that folder.
- `LPC_API_OFF=1` treats the LogicPacks API as down. `LPC_API_BASE` points lpc at another API address.

## Examples

### Mac and Linux

```sh
cd ~/projects/my-app
lpc .
lpc ~/projects/my-app --no-open
lpc . --json --no-open
```

### Windows (PowerShell)

```powershell
cd $HOME\projects\my-app
lpc .
lpc $HOME\projects\my-app --no-open
lpc . --json --no-open
```

## JSON output

`--json` prints one line. On success:

- `ok`: `true`
- `kind`: `"hub"`, or `"code"` when the installed lpws has no hub page and the coding workspace opened instead
- `folder`: the full path of the folder
- `url`: the one-time pair link
- `pid`: the hub's process id
- `reused`: `true` when a running hub was reused
- `ms`: time taken in milliseconds
- `opened`: `true` when a browser was opened
- `command`: `"hub"`, and `exit_code`: `0`

With the coding workspace fallback the fields are the ones of [lpc code](code.md) (with `port`).

On failure: `{"ok": false, "error": {"code": "<name>", "message": "...", "hint": "..."}, "exit_code": N, "command": "hub"}`.

## Exit codes

| code | meaning |
|---|---|
| 0 | the page is running and the link was printed |
| 1 | the hub could not start (`lpws hub` exited; `lpc doctor` helps) |
| 2 | unknown option, or the first argument is neither a command nor a folder that exists (`lpc /nope`) |
| 6 | `not_found`: the folder does not exist and lpc knew it was a folder (`lpc hub /nope`) |
| 9 | `missing_dependency`: the lpws binary is not on this computer and could not be fetched (offline, or `LPC_BIN_DIR` without it) |
| 11 | `timeout`: the hub did not say it was open within 15 seconds |
| 130 | stopped with Ctrl-C |

`lpc /nope` exits 2 (`no command or folder`), with or without `--json`: the router cannot tell a typo in a command name
from a missing folder. With `--json` it prints
`{"ok": false, "error": {"code": "usage", "message": "no command or folder '/nope'", ...}, "exit_code": 2, "command": "lpc"}`.
`lpc . --bogus` exits 2 with `unknown option --bogus` before anything starts.

## Offline

- The page itself runs on your computer and needs no network once the binaries are on disk.
- The first run fetches the binaries for your computer and checks their sha256. With no network, that fails with exit
  code 9 (`missing_dependency`) and says why. Run it again when online, or set `LPC_BIN_DIR`.
- lpc checks if the LogicPacks API answers in the background and never waits for it. When it does not answer, the page
  works with your own AI keys and local models (Ollama, LM Studio). LogicPacks credits light up by themselves when the API
  answers again.

## Related

- [lpc code](code.md): the coding workspace on its own
- [lpc creative](creative.md): Creative Studio
- [lpc stop](stop.md): stop the servers of a folder
- [lpc doctor](doctor.md): what lpc can use on this computer
