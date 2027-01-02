# setup-lpc: lpc in GitHub Actions

A composite action that installs `lpc` (and the `logicpacks` command) from PyPI with
[uv](https://docs.astral.sh/uv/), optionally fetches the native binaries lpc pins, puts them first on `PATH` and
tells you the version. Works on `ubuntu-*`, `macos-*` and `windows-*` runners (bash steps; Git Bash on Windows).

```yaml
jobs:
  agent:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - id: lpc
        uses: Tech-Realm/logicpacks-cli/install/distros/github-action@main   # pin a tag or commit in real use
        with:
          version: 1.1.1        # pin it: the job then always gets exactly this release
      - run: lpc --version
      - run: lpc doctor --json
      - run: echo "lpc ${{ steps.lpc.outputs.version }} at ${{ steps.lpc.outputs.lpc-path }}"
```

## Inputs

| Input | Default | What |
| --- | --- | --- |
| `version` | `latest` | logicpacks release to install, pinned exactly (`1.1.1`, a leading `v` is fine). `latest` takes the newest. |
| `native` | `false` | `true` also runs `lpc doctor --fetch`: downloads the native binaries this lpc pins (sha256-checked) into `~/.logicpacks/bin`. Needed for `lpc code`, the hub and `lpc share`; not for `--json` commands like `lpc gen`, `lpc spaces`, `lpc doctor`. |
| `cache` | `true` | Cache uv's downloads (`~/.cache/setup-lpc/uv`) and the native binaries (`~/.logicpacks/bin`) with `actions/cache`. |
| `python` | empty | Python for lpc's tool env (`3.12`). Empty lets uv pick; uv downloads one when the runner has none >= 3.9. |
| `source` | empty | Advanced: install from this pip spec instead of PyPI (a wheel path, a checkout, a git URL). `version` is then only checked against what got installed. |
| `uv-version` | `latest` | uv to install when the runner has no `uv` on PATH (`0.9.5`). |
| `agent-env` | `true` | Sets `LPC_NO_INPUT=1` and `LPC_NO_BROWSER=1` for later steps: lpc never waits for a prompt or opens a browser. |

## Outputs

| Output | What |
| --- | --- |
| `version` | the logicpacks version installed (from `lpc version --json`) |
| `binaries` | the native binaries version this lpc uses |
| `lpc-path` | absolute path of the `lpc` executable |
| `bin-dir` | the folder added to PATH (holds `lpc` and `logicpacks`) |

lpc lives in its own uv tool folder under `$RUNNER_TEMP/setup-lpc`, first on PATH. macOS runners ship the CUPS
printer tool also called `lpc` (`/usr/sbin/lpc`); ours comes first, and `lpc-path` is always the right one.

## For coding agents in CI

Every lpc command takes `--json` and answers one JSON object on stdout:
`{"ok": true, ...}` on success, `{"ok": false, "error": {"code": "...", "message": "...", "hint": "..."}, "exit_code": N}`
on failure. Set `LPC_JSON=1` once instead of passing `--json` each time. `lpc agent-help` (or
`lpc agent-help --json`) prints every command, flag, exit code and JSON shape; the same text ships as `llms.txt`.

```yaml
      - uses: Tech-Realm/logicpacks-cli/install/distros/github-action@main
        with: { version: 1.1.1 }
      - name: Generate an image on LogicPacks credits
        env:
          LOGICPACKS_API_KEY: ${{ secrets.LOGICPACKS_API_KEY }}   # a repo secret; lpc never prints it
          LPC_JSON: "1"
        run: |
          set +e
          lpc gen image "a green hexagon logo" -o assets/logo.png > gen.json
          rc=$?
          case $rc in
            0) jq -r .file gen.json ;;
            3|4) echo "no sign-in or the LogicPacks API is down: skipping" ;;
            *) cat gen.json; exit $rc ;;
          esac
```

Without `LOGICPACKS_API_KEY`, lpc uses your own provider keys (set them as secrets and pass them as env) or
local models; commands that need an account exit 3.

lpc's exit codes (the full table: `lpc agent-help`): 0 ok, 1 failed, 2 bad command or option, 3 needs a sign-in,
4 LogicPacks API not answering, 5 needs a confirm (pass `--yes`), 6 not found, 7 out of credits or rate-limited,
8 busy or exists, 9 missing dependency, 10 not in this build, 11 timeout, 12 network, 13 forbidden, 130 interrupted.

## Exit codes of the action's install step

Same numbers as lpc's table, so a workflow can branch on them the same way:

| Code | Meaning |
| --- | --- |
| 0 | lpc installed, on PATH, outputs written |
| 1 | failed (uv error, no `lpc` in what got installed, or the installed version is not the pinned one) |
| 2 | a bad input (`version`, `native`, `cache`, `python`, `uv-version`, `agent-env`, `source`); checked before anything downloads |
| 6 | that logicpacks version is not on PyPI |
| 9 | no uv on PATH and it could not be installed (astral.sh installer and pip both failed) |
| 12 | network: PyPI, GitHub (native binaries) or astral.sh unreachable |

With `native: true`, a failed `lpc doctor --fetch` passes its own exit code through (12 when GitHub is unreachable
or a download fails its sha256 check: nothing is installed then).

## Outside Actions

The step is a plain bash script, so it runs anywhere bash does (inputs as env, outputs printed when
`GITHUB_OUTPUT` is unset):

```bash
INPUT_VERSION=1.1.1 INPUT_NATIVE=true bash install/distros/github-action/setup-lpc.sh
```

Tests: `python3 -m unittest tests.test_distro_github_action` parses `action.yml` and runs the script under bash in
a temp HOME, with a fake uv (inputs, outputs, exit codes) and end to end with the real uv (installs this checkout,
then `lpc --version` from the PATH it wrote; native binaries from a local manifest, a bad sha256 refused).
