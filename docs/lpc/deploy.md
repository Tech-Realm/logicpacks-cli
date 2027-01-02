# lpc deploy

Deploy a folder to your own Cloudflare account: a static site to Cloudflare Pages, a Worker to Cloudflare Workers.

## Synopsis

```sh
lpc deploy [DIR] [--name NAME] [--domain HOST] [--branch BRANCH] [--replace] [--no-verify] [--wait SECONDS]
```

The global flags (`--json`, `--yes`, `--no-input`, `--no-open`) work here too, in any position. See
[Agents and scripts](#agents-and-scripts).

lpc looks at the folder (default: the current one) and picks the target:

| the folder has | goes to | how |
|---|---|---|
| a `wrangler.toml` or `wrangler.json(c)` with `main` | Cloudflare Workers | `wrangler deploy` |
| a lone `worker.js` with no imports (and no `index.html`) | Cloudflare Workers | the Cloudflare API, no Node.js needed |
| a static site (`index.html`), or a Vite, React, Astro or Next static export | Cloudflare Pages | `wrangler pages deploy` |

For a site lpc also looks in `frontend/`, `web/`, `site/`, `public/`, `dist/` and `client/`. A site with a build script is
built first (`npm ci` or `npm install`, then `npm run build`). When npm is missing and a build is already there, lpc uploads
that build and says so.

When it is done lpc prints the live URL and checks that it answers HTTP 200 (up to 90 seconds by default).

### What it needs

- A Cloudflare connection: `lpc connect cloudflare` (your wrangler sign-in, or a token kept in the local key store). See
  [lpc connect](connect.md). `CLOUDFLARE_API_TOKEN` in the environment also works. `CLOUDFLARE_ACCOUNT_ID` picks the account
  when you have more than one. Without any of these lpc stops before it builds anything (exit code 9).
- Node.js for Pages and for wrangler-config Workers (lpc runs `wrangler`, or `npx wrangler@4` when it is not installed).
  A lone `worker.js` needs no Node.js.
- For `--domain`: the domain must already be a zone in your Cloudflare account.

### What it never uploads

A site is public, so lpc stages the files in a temporary folder first and leaves out `.env` files, key files (`.pem`,
`.key`, `id_rsa` and similar), dot folders (`.well-known` stays), `node_modules` and links. When a file that would be
published holds something that looks like a secret, nothing is deployed (exit code 13, `forbidden`). Mark a false alarm
with `lp-scan: allow` on that line.

The project name and the domain are kept in `.logicpacks/lpc.json`, so the next `lpc deploy` in the folder reuses them.

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | the folder to deploy (default: the current folder) | built |
| `--name NAME` | the Pages project or Worker name (default: the folder name, or the last one used here) | built |
| `--domain HOST` | attach this host name (for example `app.example.com`) on one of your Cloudflare zones | built |
| `--branch BRANCH` | the Pages branch; `main`, `master` and `production` all mean production (default: the git branch) | built |
| `--replace` | point an existing DNS record for `--domain` at this deploy (without it lpc changes nothing) | built |
| `--no-verify` | do not wait for HTTP 200 | built |
| `--wait SECONDS` | how long to wait for HTTP 200 (default 90) | built |
| `--json` | global: one JSON object on stdout; progress goes to stderr | built |
| `--yes` | global: accept every confirm (deploy asks none, so it changes nothing here) | built |
| `--no-input` | global: never prompt (deploy never prompts) | built |
| deploy on LogicPacks credits, without your own Cloudflare account | through the LogicPacks API once it answers | planned |

## Examples

### Mac and Linux

```sh
lpc connect cloudflare
lpc deploy
lpc deploy ./site --name my-site --domain app.example.com
lpc deploy --json --no-verify
```

### Windows (PowerShell)

```powershell
lpc connect cloudflare
lpc deploy
lpc deploy .\site --name my-site --domain app.example.com
lpc deploy --json --no-verify
```

## JSON output

With `--json`, stdout is exactly one JSON object on one line. A Pages deploy:

```json
{"ok": true, "kind": "pages", "project": "my-site", "branch": "main", "url": "https://my-site.pages.dev",
 "deployment_url": "https://<id>.my-site.pages.dev", "files": 12, "cname_target": "my-site.pages.dev",
 "verified": true, "status": 200, "verify_secs": 3.1, "command": "deploy", "exit_code": 0}
```

A Worker: `{"ok": true, "kind": "worker", "worker": "<name>", "url": "https://<name>.<subdomain>.workers.dev", ...}`.
With `--domain` the object also has `domain`, `zone`, `domain_url`, `domain_verified` and `domain_status`. With
`--no-verify` the `verified`, `status` and `verify_secs` fields are left out.

An error has the same shape for every lpc command:

```json
{"ok": false, "error": {"code": "missing_dependency", "message": "Cloudflare is not connected: run `lpc connect cloudflare`",
 "hint": "lpc connect cloudflare"}, "exit_code": 9, "command": "deploy"}
```

`error.code` is the name from the exit code table below; `hint` is there only when lpc has one. When the deploy went out but
did not answer HTTP 200 in time (exit 11), the error object also carries the deploy fields (`url`, `kind`, `status` and so
on), so the URL is not lost.

## Agents and scripts

- Add `--json` to get one JSON object on stdout; progress and build output go to stderr.
- `lpc deploy` never asks a question, so it never stops with exit 5 (`needs_confirm`). `--yes` and `--no-input` are accepted
  and change nothing.
- Add `--no-verify` when you only need the URL and will check it yourself.
- `lpc agent-help` (or `lpc agent-help --json`) lists every command, flag, exit code and JSON field; the same reference ships
  as `llms.txt` (in the package at `lp/lpc/llms.txt`).

## Exit codes

| code | name | meaning |
|---|---|---|
| 0 | ok | deployed, and it answered HTTP 200 (or `--no-verify`) |
| 1 | error | anything else: wrangler or the build failed, the account has no workers.dev subdomain yet |
| 2 | usage | unknown option or bad value, nothing to deploy in the folder, not a host name |
| 6 | not_found | `--domain` is not on a zone in your Cloudflare account |
| 7 | limit | Cloudflare rate-limited the call |
| 8 | conflict | the host already has a DNS record (rerun with `--replace`), or Cloudflare says the name is taken |
| 9 | missing_dependency | Cloudflare is not connected (`lpc connect cloudflare`) |
| 11 | timeout | deployed, but no HTTP 200 within `--wait` seconds (open the link again in a minute) |
| 12 | network | Cloudflare could not be reached |
| 13 | forbidden | refused, nothing deployed: a secret in the files, or Cloudflare refused the token |
| 130 | interrupted | stopped with Ctrl+C |

## Offline

`lpc deploy` talks only to Cloudflare (and npm when it builds). It never needs the LogicPacks API, so it works the same when
the LogicPacks API does not answer. Without internet a Cloudflare API call fails with exit code 12 (`network`); when wrangler
itself cannot reach Cloudflare, wrangler fails and lpc exits 1 with wrangler's message.

## Related

- [lpc connect](connect.md): connect Cloudflare first
- [lpc push](push.md): send the same folder to GitHub
- [lpc share](share.md): a link to the live workspace instead of a deploy
- [lpc command docs](README.md)
