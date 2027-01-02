# lpc creative

Open Creative Studio (image and video) for a folder in your browser.

## Synopsis

```sh
lpc creative [DIR] [--port N] [--no-open] [--json]
lpc creative [DIR] --status
lpc creative [DIR] --stop
```

Creative Studio runs as a local server on `127.0.0.1` for the folder. One server per folder: a second call reuses the
running one. The browser gets in with a one-time link (it works once, for 2 minutes), so other users of this computer and
other sites cannot drive it. Results go to `DIR/creative/`.

Who pays: your own provider keys first (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `REPLICATE_API_TOKEN`, `FAL_KEY`, from the
environment or this computer's key store; they reach the server in its environment, never on disk), then LogicPacks credits
when you are signed in ([lpc login](login.md)) and the LogicPacks API answers.

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder to open (default: the current folder) | built |
| `--port N` | a fixed `127.0.0.1` port (default: any free one) | built |
| `--status` | is it running for this folder, and where | built |
| `--stop` | stop this folder's Creative Studio | built |
| `--no-open` | print the link only, do not open a browser | built |
| `--json` | print one JSON line instead of text | built |
| `--yes` | answer yes to every confirm (global flag; `lpc creative` asks nothing today) | built |

## Examples

### Mac and Linux

```sh
lpc creative .
lpc creative . --no-open --json
lpc creative . --status
lpc creative . --stop
```

### Windows (PowerShell)

```powershell
lpc creative .
lpc creative . --no-open --json
lpc creative . --stop
```

## JSON output

On start, one line with:

- `url`: the server (`127.0.0.1`)
- `pair`: the one-time link (2 minutes) that opens it signed in
- `port`: the local port
- `pid`: the server's process id
- `reused`: `true` when an already running server was reused
- `ms`: milliseconds until ready
- `opened`: `true` when a browser was opened
- `dir`: where results go (`DIR/creative`)
- `ok`, `command` (`"creative"`) and `exit_code`

With `--status`: `running`, `url`, `pid`, `port`, `dir`, `version`. With `--stop`: `stopped` and `was_running`.
On failure: `{"ok": false, "error": {"code": "<name>", "message": "..."}, "exit_code": N, "command": "creative"}`.

## Exit codes

| code | meaning |
|---|---|
| 0 | Creative Studio is running and the link was printed (or `--status` / `--stop` answered) |
| 1 | the server could not start |
| 2 | unknown option |
| 6 | `not_found`: the folder does not exist |
| 9 | `missing_dependency`: Creative Studio (m70) is not on this computer yet (`run lpc update`) |
| 11 | `timeout`: the server did not start in time |

## Offline

Creative Studio itself runs on your computer. Image and video generation need a provider: your own key, a local model
server, or LogicPacks credits when the API answers. When the API does not answer and you have no own key, the studio still
opens and says plainly that generation needs a key or the API.

## Related

- [lpc (hub)](hub.md): the LogicPacks page, with the Creative Studio tile
- [lpc gen](gen.md): images and video from the command line
- [lpc code](code.md): the coding workspace
- [lpc stop](stop.md): stop the servers of a folder
