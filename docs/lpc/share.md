# lpc share

Give a friend a link to the workspace of a folder. The workspace keeps running on your computer; the link reaches it through
a Cloudflare tunnel that lpc runs for you.

Status: `lpc share` is being built. Options marked built exist in the development code and may still change before the
release.

## Synopsis

```sh
lpc share [DIR] [--role viewer|developer|full] [--name NAME] [--domain HOST]
lpc share [DIR] --people
lpc share [DIR] --approve ID
lpc share [DIR] --kick ID
lpc share [DIR] --invite viewer|developer|full [--name NAME]
lpc share [DIR] --stop
```

The global flags (`--json`, `--yes`, `--no-input`, `--no-open`) work here too, in any position. See
[Agents and scripts](#agents-and-scripts).

`lpc share` starts (or reuses) the folder's workspace server, starts `cloudflared` on this computer and prints the links.
It keeps running: the link lives while it runs and the computer is awake. Ctrl+C, `lpc share --stop`, the computer going to
sleep or `lpc stop` end it.

lpc downloads `cloudflared` itself (a pinned version, checked against its sha256, kept in the lpc home folder) and points it
only at the workspace's share port. Requests that come through the tunnel are always visitors, never the owner. The tunnel's
secrets go to `cloudflared` in its environment, never on its command line.

### Where the link comes from

lpc tries these in order:

1. `--domain HOST`: a named tunnel and a DNS record in **your own** Cloudflare account (`lpc connect cloudflare`). Your link is
   `https://HOST`. The host must be on one of your zones and must not have a DNS record yet. lpc removes the tunnel and the
   record when the share ends.
2. The LogicPacks API: a named tunnel with a link on the LogicPacks share domain (`<name>-lpc.<share domain>`). lpc asks with a short
   timeout and only when you are signed in (`lpc login`).
3. Otherwise a Cloudflare quick tunnel (`https://<random>.trycloudflare.com`), and lpc says so plainly:

   ```text
   temporary link (trycloudflare), our own links come back when LogicPacks API is online
   ```

### Roles

| role | what they can do | status |
|---|---|---|
| viewer | see the workspace, read only | built |
| developer | edit files and use a terminal, after the owner lets them in; zones can limit areas, AI models and GPU types | built |
| full | everything a developer can, with no zone limits; also waits for the owner | built |

Each link works **once** and carries its invite after `#` in the URL, so the invite never reaches Cloudflare or any log.
Without `--role` lpc prints a viewer link and a developer link; with `--role ROLE` it prints one link for that role.
`--invite ROLE` makes one more while the share runs, and `--name` says who a link is for (shown in People).

### The owner approves developers

A developer (or full) person who opens their link waits, and is a viewer until you let them in. lpc prints a line in the
`lpc share` window:

```text
Sara wants in as developer: lpc share --approve <id>   (or --kick <id>)
```

Let them in from your own page (the card in the hub) or with `lpc share --approve <id>` from another terminal.
`lpc share --people` lists who joined and who waits. `lpc share --kick <id>` removes someone at once.

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder to share (default: the current folder) | built |
| `--role ROLE` | print one link for `viewer`, `developer` or `full` (default: a viewer and a developer link) | built |
| `--name NAME` | who the link is for (shown in People) | built |
| `--domain HOST` | the link on your own host name, made in your Cloudflare account (needs `lpc connect` in the same build) | built |
| `--people` | who joined, who waits | built |
| `--approve ID` | let a waiting developer in | built |
| `--kick ID` | remove someone now | built |
| `--invite ROLE` | one more one-time link: `viewer`, `developer` or `full` | built |
| `--stop` | end the link | built |
| `--json` | global: one JSON object on stdout | built |
| `--yes` | global: accept every confirm (share asks none, so it changes nothing here) | built |
| invite by handle or email | an invite to a LogicPacks account, once the LogicPacks API answers | planned |

## Examples

### Mac and Linux

```sh
lpc share
lpc share ~/projects/my-app --role viewer --name Sara
lpc share --domain demo.example.com
lpc share --people
lpc share --approve <id>
lpc share --invite full --name Ali
lpc share --stop
```

### Windows (PowerShell)

```powershell
lpc share
lpc share $HOME\projects\my-app --role viewer --name Sara
lpc share --domain demo.example.com
lpc share --people
lpc share --approve <id>
lpc share --invite full --name Ali
lpc share --stop
```

## JSON output

With `--json`, stdout is exactly one JSON object on one line. For the running share:

```json
{"ok": true, "url": "https://...", "mode": "quick",
 "note": "temporary link (trycloudflare), our own links come back when LogicPacks API is online",
 "why": "<why there is no link of ours>", "links": {"viewer": "https://...#t=...", "developer": "https://...#t=..."},
 "folder": "/path/to/folder", "command": "share"}
```

`mode` is `domain` (`--domain`), `named` (from the LogicPacks API) or `quick` (the fallback); `note` and `why` are `null`
unless the link is temporary.

The other forms:

| command | JSON |
|---|---|
| `--people` | `{"ok": true, "people": [{"id": ..., "name": ..., "level": ..., "state": ..., "waiting": true}], ...}` |
| `--approve ID` | `{"ok": true, "approved": "<id>", ...}` |
| `--kick ID` | `{"ok": true, "removed": "<id>", ...}` |
| `--invite ROLE` | `{"ok": true, "links": {"<role>": "https://...#t=..."}, ...}` |
| `--stop` | `{"ok": true, "stopped": true, ...}` (`"stopped": false` when the folder was not shared) |

Every success also carries `"command": "share"`. Unlike other lpc commands, a success object from `lpc share` has no
`"exit_code"` field: lpc writes it the moment it is ready (while a share keeps running), before the exit code is known.
Read the exit code of the process instead. An error has the same shape for every lpc command, with `exit_code`:

```json
{"ok": false, "error": {"code": "not_found", "message": "this folder is not shared right now (lpc share)"},
 "exit_code": 6, "command": "share"}
```

`error.code` is the name from the exit code table below; `error.hint` is there only when lpc has one.

## Agents and scripts

- `lpc share` keeps running until it is stopped. In this build, `lpc share --json` writes its one JSON object (with the links)
  when the share **ends**, because lpc holds stdout to one object. To get the link while it runs, start `lpc share` without
  `--json` in the background and read the `Sharing <folder> at <url>` line, or use the Python SDK (`lpc.share`), which
  returns the links at once. End it with `lpc share --stop`.
- `--people`, `--approve`, `--kick`, `--invite` and `--stop` return at once and work well with `--json`.
- `lpc share` asks no questions, so it never stops with exit 5 (`needs_confirm`).
- `lpc agent-help` (or `lpc agent-help --json`) lists every command, flag, exit code and JSON field; the same reference ships
  as `llms.txt` (in the package at `lp/lpc/llms.txt`).

## Exit codes

| code | name | meaning |
|---|---|---|
| 0 | ok | the share ran and ended (Ctrl+C or `--stop`), or the other command worked; `--stop` on a folder that is not shared is 0 too |
| 1 | error | anything else: the workspace server refused, cloudflared exited, `--domain` was refused (not on your zones, or the host already has a DNS record) |
| 2 | usage | unknown option or role |
| 6 | not_found | the folder is not shared right now (for `--people`, `--approve`, `--kick`, `--invite`), or there is no such folder |
| 8 | conflict | the folder is shared already (`lpc share --stop` first) |
| 9 | missing_dependency | the workspace server or a cloudflared build for this computer is not there |
| 11 | timeout | cloudflared did not connect, or the workspace server did not answer, in time |
| 12 | network | cloudflared could not be downloaded |
| 130 | interrupted | stopped with Ctrl+C before the link was up |

## Offline

Without the LogicPacks API `lpc share` still works: you get a quick tunnel link and the note above. `--domain` needs only your
Cloudflare account. Without internet there is no link: the cloudflared download fails (exit code 12) or cloudflared does not
connect (exit code 11). The workspace keeps working on this computer.

## Related

- [lpc connect](connect.md): connect Cloudflare for `--domain`
- [lpc deploy](deploy.md): put a site live instead of sharing the workspace
- [lpc command docs](README.md)
