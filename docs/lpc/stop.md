# lpc stop

Stop the local servers of a folder, or all of them.

## Synopsis

```sh
lpc stop [DIR] [--kind KIND] [--json]
lpc stop --all [--json]
```

With no folder, lpc stops the servers of the current folder (every kind: hub, code, and others when they exist).
`--kind` stops only one kind. `--all` stops every lpc server on this computer.

lpc prints one line per stopped server: `stopped <kind> <folder> (pid <pid>, port <port>)`. When nothing runs it prints
`nothing running for <folder>` when you gave a folder, `nothing running for this folder` when you did not, and
`nothing running` with `--all`.

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder whose servers to stop (default: the current folder) | built |
| `--all` | stop every lpc server on this computer | built |
| `--kind KIND` | stop only this kind: `code`, `creative` or `hub` (`--kind` with no value is a usage error, exit code 2) | built |
| `--json` | print the stopped servers as JSON (global flag) | built |

## Examples

### Mac and Linux

```sh
lpc stop
lpc stop ~/projects/my-app --kind code
lpc stop --all
```

### Windows (PowerShell)

```powershell
lpc stop
lpc stop $HOME\projects\my-app --kind code
lpc stop --all
```

## JSON output

`--json` prints one line: `{"ok": true, "stopped": [...], "skipped": [...], "command": "stop", "exit_code": 0}`. Each item
of `stopped` has:

- `kind`: `code`, `creative`, `hub` and so on
- `folder`: the folder it served
- `pid`: its process id
- `port`: its local port

When nothing was running, `stopped` is an empty list. `skipped` lists the servers lpc itself runs inside (you typed
`lpc stop` in one of their terminals): the same fields plus `reason`; they are left running.

## Exit codes

| code | meaning |
|---|---|
| 0 | done, also when nothing was running |
| 2 | unknown option, or `--kind` without a value |

## Offline

`lpc stop` works fully offline. It never calls the LogicPacks API.

## Related

- [lpc (hub)](hub.md) and [lpc code](code.md): start the servers
- [lpc update](update.md): new binaries are used after `lpc stop` and the next open
- [lpc doctor](doctor.md): lists the running servers and any that do not answer
