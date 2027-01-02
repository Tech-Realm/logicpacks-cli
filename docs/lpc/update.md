# lpc update

Get the newest native binaries for this computer, checked with sha256.

## Synopsis

```sh
lpc update [--version V]
```

lpc reads the binaries manifest of the newest release (or of version `V`), downloads the binaries this computer already
uses, checks size and sha256 against the manifest, and keeps them in `~/.logicpacks/bin/<version>/`. A file that does not
match is refused and nothing is installed.

Running servers keep their old binary until you run `lpc stop` and open the folder again.

Each lpc release names the binaries version it was tested with. Binaries older than that count as not installed, so
after you upgrade lpc the next command that needs one downloads the newer version by itself. When that download fails
(offline, GitHub down), lpc uses the older binaries it has and says so in one line (`lpc: using binaries 0.1.0; could not
fetch 0.1.1: ...`); it tries again at most once an hour. A download that fails its sha256 check is refused, never
replaced by the older one. lpc keeps using an older version on purpose only while `LPC_BIN_VERSION` names it.

`lpc update` does not update lpc itself. lpc ships in the `logicpacks` package, so update it the way you installed it, for
example `pipx upgrade logicpacks`, `uv tool upgrade logicpacks` or `pip install -U logicpacks`.

## Options

| option | what it does | status |
|---|---|---|
| `--version V` | install binaries version `V` instead of the newest | built |
| `--json` | print what was installed as JSON (global flag) | built |
| `--yes` | answer yes to every confirm (global flag; `lpc update` asks nothing today) | built |

Environment: `LPC_MANIFEST_URL` reads another manifest (a URL or a file path).

## Examples

### Mac and Linux

```sh
lpc update
lpc update --version 0.1.0
lpc stop --all && lpc .
```

### Windows (PowerShell)

```powershell
lpc update
lpc update --version 0.1.0
lpc stop --all; lpc .
```

Text output: one line per binary, `<name> <version>: <path>`. When the release has nothing for this computer it prints
`binaries <version> has nothing for this computer (<os>-<arch>)` instead. The last line is always
``running servers keep their binary until `lpc stop` ``.

## JSON output

`--json` prints one line: `ok`, `version` (the binaries version installed), `files` (a list of `name` and `path`),
`command` (`"update"`) and `exit_code`. On failure:
`{"ok": false, "error": {"code": "error", "message": "cannot read the binaries manifest ...", "hint": "lpc doctor"}, "exit_code": 1, "command": "update"}`.
`--json` is a global flag, so `lpc update --version 0.1.0 --json` prints JSON too.

## Exit codes

| code | meaning |
|---|---|
| 0 | done, also when the release has nothing new for this computer |
| 1 | the manifest could not be read, or a download was refused (size or sha256 did not match) |
| 2 | unknown option, or `--version` without a value |

## Offline

`lpc update` needs the network to read the manifest from GitHub Releases. With no network it exits with code 1 and says
the manifest could not be read. The binaries you already have keep working. It does not use the LogicPacks API.

## Related

- [lpc version](version.md): which lpc and binaries version you have
- [lpc doctor](doctor.md): checks the cached binaries against their recorded sha256
- [lpc stop](stop.md): restart servers on the new binaries
