# lpc tool

For the workspace agent, not for people: one Cloudflare or GitHub connection tool call. The agent in `lpc code` and the
hub (lpws) runs it through `LPC_TOOL_CMD`; you normally never type it. It is listed here so a coding agent reading the
docs knows what it is.

## Synopsis

```sh
lpc tool < request.json
lpc tool --list [--json]
```

The request is one JSON object, read from `$LPC_TOOL_REQ` when set, else from stdin:

```json
{"name": "cf_dns_list", "args": {"zone": "example.com"}, "confirmed": false, "cwd": "/path/to/workspace"}
```

- `name`: the tool (`conn_status`, `cf_zones_list`, `cf_dns_list`, `cf_dns_create`, `cf_deploy`, `gh_repos_list`,
  `gh_push`, `gh_pr_create` and the rest; the list and their JSON schemas ship inside lpws)
- `args`: the tool's arguments
- `confirmed`: a delete runs only with `true`, which lpws sets after the person confirms on the card in the window (the
  model cannot set it: it is not one of the tool's arguments)
- `cwd`: the workspace folder (for `gh_push`, `cf_deploy` and the repo of this folder)

The tokens come from [lpc connect](connect.md) (the local key store) and are never in the answer.

## The tools

- Cloudflare: `cf_zones_list`, `cf_dns_list`, `cf_dns_create`, `cf_dns_update`, `cf_dns_delete`, `cf_pages_list`,
  `cf_pages_deploy`, `cf_pages_delete`, `cf_workers_list`, `cf_worker_deploy`, `cf_worker_delete`, `cf_deploy`,
  `cf_tunnels_list`, `cf_tunnel_create`, `cf_tunnel_delete`.
- GitHub: `gh_repos_list`, `gh_repo_create`, `gh_repo_delete`, `gh_push`, `gh_prs_list`, `gh_pr_create`,
  `gh_issues_list`, `gh_issue_create`, `gh_issue_comment`, `gh_actions_runs`.

Deletes (`cf_dns_delete`, `cf_pages_delete`, `cf_tunnel_delete`, `cf_worker_delete`, `gh_repo_delete`) run only with
`"confirmed": true` in the request. The workspace server sets it only after you press Confirm on the card it shows, so
the agent cannot delete anything on its own. Tokens come from the local key store and are never printed; answers
are scrubbed of anything that looks like a token.

## Options

| option | what it does | status |
|---|---|---|
| `--list` | print the tools that need a confirm (`destructive`) | built |
| `--json` | wrap the answer in lpc's shape (`command`, `exit_code`, the error object) | built (router) |

Anything else on the command line is a usage error (exit 2): the request goes on stdin or in `$LPC_TOOL_REQ`.

## Examples

Run for real, offline, in a throwaway `HOME` with no connections.

### Mac and Linux

```sh
lpc tool --list
echo '{"name": "conn_status"}' | lpc tool
echo '{"name": "cf_zones_list"}' | lpc tool
```

```text
{"ok": true, "destructive": ["cf_dns_delete", "cf_pages_delete", "cf_tunnel_delete", "cf_worker_delete", "gh_repo_delete"]}
{"ok": true, "result": [{"name": "cloudflare", "connected": false, "env": false}, {"name": "github", "connected": false, "env": false}]}
{"ok": false, "error": "Cloudflare is not connected: run `lpc connect cloudflare`"}
```

A delete without the person's confirm (exit 1):

```text
{"ok": false, "error": "cf_dns_delete deletes something: it runs only after the person confirms it in the LogicPacks window"}
```

### Windows (PowerShell)

```powershell
lpc tool --list
'{"name": "conn_status"}' | lpc tool
```

## JSON output

Without `--json`, one line: `{"ok": true, "result": ...}` or `{"ok": false, "error": "why it did not run"}`. The fields:

- `result`: the tool's answer (with `ok` true); tokens are scrubbed out of it
- `error`: why it did not run (with `ok` false), a plain string
- `destructive`: only with `--list`, the tools that need the person's confirm

With `--json` (what [for-agents.md](for-agents.md) says to always pass), the same answer in lpc's shape: `"command": "tool"` and
`"exit_code"` are added, and `error` is an object. Read `error.message` when `error` is an object and `error` itself when it is a string.

```json
{"ok": true, "result": [{"name": "cloudflare", "connected": false, "env": false}, {"name": "github", "connected": false, "env": false}], "command": "tool", "exit_code": 0}
```

```json
{"ok": false, "error": {"code": "error", "message": "unknown tool nope", "detail": "unknown tool nope"}, "command": "tool", "exit_code": 1}
```

## Exit codes

| code | meaning |
|---|---|
| 0 | `ok`: the tool ran (or `--list`) |
| 1 | `error`: the tool did not run: unknown tool, not connected, a missing argument, a delete without the confirm, or the provider said no |
| 2 | `usage`: anything on the command line besides `--list` and the global flags |

## Offline

Nothing reaches Cloudflare or GitHub without the network: the tool answers `ok: false` with the reason and exits 1.
`--list` and `conn_status` work offline. The LogicPacks API is never used.

## Related

- [lpc connect](connect.md): connect Cloudflare and GitHub (the tokens these tools use)
- [lpc deploy](deploy.md) and [lpc push](push.md): the same work as commands for people
- [llms-full.md](llms-full.md): the full reference for coding agents
