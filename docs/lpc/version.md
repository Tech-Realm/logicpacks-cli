# lpc version

Print the lpc version and the version of the native binaries it uses.

## Synopsis

```sh
lpc version
lpc --version
lpc -V
```

All three print one line, for example `lpc 1.0.47 (binaries 0.1.0)`. The first number is the `logicpacks` package
version. The second is the binaries version: the one installed by `lpc update`, or the one this lpc was released with.

## Options

| option | what it does | status |
|---|---|---|
| `--version` | same as `lpc version` (top-level flag) | built |
| `-V` | same as `lpc version` (top-level flag) | built |
| `--json` | print the versions as JSON (global flag) | built |

## Examples

### Mac and Linux

```sh
lpc version
lpc --version
```

### Windows (PowerShell)

```powershell
lpc version
lpc --version
```

## JSON output

`lpc version --json` (or `lpc --json version`) prints one line:
`{"ok": true, "version": "<lpc version>", "binaries": "<binaries version>", "command": "version", "exit_code": 0}`.

- `version`: the lpc (logicpacks package) version
- `binaries`: the native binaries version lpc uses

## Exit codes

| code | meaning |
|---|---|
| 0 | the version was printed |

## Offline

`lpc version` works fully offline. It reads only local files and never calls the network or the LogicPacks API.

## Related

- [lpc update](update.md): get newer binaries
- [lpc doctor](doctor.md): the full report for this computer
