# lpc doctor

Show what lpc can use on this computer: binaries, keys, tools, local AI, ports, running servers and the LogicPacks API.

## Synopsis

```sh
lpc doctor [--json]
```

Each check prints `ok` or `--`, its name and a detail, grouped by `system`, `binaries`, `keys`, `tools`, `local ai`,
`ports`, `servers` and `logicpacks`.

Keys are only reported as `set (env)`, `set (vault)` or `not set`. lpc never prints a key.

Checks:

- system: platform, CPU and Python version
- binaries: `lpws`, `m70`, `cloudflared` (re-hashed against the sha256 recorded at install) and the binaries version
- keys: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `VAST_API_KEY`,
  `CLOUDFLARE_API_TOKEN`, `GITHUB_TOKEN`, `LOGICPACKS_API_KEY`
- tools: `wrangler`, `gh`, `cloudflared`, `git`, `uv`, `node`
- local ai: Ollama on port 11434, LM Studio on port 1234
- ports: lpc can listen on `127.0.0.1`
- servers: every running lpc server, and any that no longer answers
- logicpacks: if the LogicPacks API answers, and if this computer is signed in

## Options

| option | what it does | status |
|---|---|---|
| `--json` | print every check as JSON (see JSON output) | built |

## Examples

### Mac and Linux

```sh
lpc doctor
lpc doctor --json
```

### Windows (PowerShell)

```powershell
lpc doctor
(lpc doctor --json | ConvertFrom-Json).checks | Where-Object { -not $_.ok }
```

## JSON output

`--json` prints one JSON object: `{"ok": true, "checks": [...], "network": {...}, "command": "doctor", "exit_code": 0}`.
Each item of `checks` has:

- `group`: `system`, `binaries`, `keys`, `tools`, `local ai`, `ports`, `servers`, `network` or `logicpacks`
- `name`: what was checked
- `ok`: `true` or `false`
- `detail`: a short text (never a key)

`network` sums up the network rows: `dns` (`ok`, `offline` or `slow`), `budget_s` (how long doctor waited, `--timeout`)
and `ms`.

## Exit codes

| code | meaning |
|---|---|
| 0 | the report was printed, also when some checks are `--` |

A non-zero exit code when a needed check fails is planned. Today, read `ok` in the JSON.

## Offline

`lpc doctor` waits up to about one second for the LogicPacks API. When it does not answer, the `logicpacks api` line
says `not answering: own keys and local models only`, and everything else is still checked. Binaries that are not on
disk show `not installed (lpc fetches it on first use)`.

## Related

- [lpc version](version.md): versions only
- [lpc update](update.md): fix binaries that fail their sha256 check
- [lpc stop](stop.md): clean up servers that no longer answer
