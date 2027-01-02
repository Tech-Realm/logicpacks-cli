# lpc tool (for the workspace agent)

`lpc tool` runs one Cloudflare or GitHub connection tool for the AI agent inside `lpc code .` and the hub. You do not
need to run it yourself: the workspace server calls it when the agent uses your connections
([connect.md](connect.md)). It is documented here so scripts and other agents know what it does.

## Synopsis

```sh
lpc tool < request.json                 # the request on stdin
LPC_TOOL_REQ='{"name": "cf_zones_list"}' lpc tool
lpc tool --list                         # the tools that need a confirm
```

The request is one JSON object: `{"name": TOOL, "args": {...}, "cwd": DIR}`, in `$LPC_TOOL_REQ` or on stdin.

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
| `--list` | print the tools that need a confirm | built |

## JSON output

The answer is always one JSON line. Its shape depends on the global `--json` flag.

Without `--json` (the tool's own answer; `error` is a string):

```json
{"ok": true, "result": "<the tool's answer: a list or an object>"}
{"ok": false, "error": "Cloudflare is not connected: run `lpc connect cloudflare`"}
{"ok": true, "destructive": ["cf_dns_delete", "cf_pages_delete", "cf_tunnel_delete", "cf_worker_delete", "gh_repo_delete"]}
```

With `--json` (what [for-agents.md](for-agents.md) says to always pass), the answer has the shape of every lpc
command: `"command": "tool"` and `"exit_code"` are added, and `error` is an object:

```json
{"ok": false, "error": {"code": "error", "message": "Cloudflare is not connected: run `lpc connect cloudflare`", "detail": "..."},
 "command": "tool", "exit_code": 1}
```

Read `error.message` when `error` is an object and `error` itself when it is a string.

## Exit codes

| code | name | when |
|---|---|---|
| 0 | ok | the tool ran |
| 1 | error | unknown tool, a missing argument, not connected, or the service refused |
| 2 | usage | an option `lpc tool` does not know (for example a typo like `--lsit`) |

## Offline

`lpc tool` never uses the LogicPacks API. With no network a tool answers `{"ok": false, ...}` with the reason and
exits 1. `lpc tool --list` works offline.
