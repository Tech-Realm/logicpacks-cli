# lpc deploy

Deploy a folder to your own Cloudflare account: a static site to Cloudflare Pages, a Worker to Cloudflare Workers.

## Synopsis

```sh
lpc deploy [DIR] [--name NAME] [--domain HOST] [--branch BRANCH] [--replace] [--no-verify] [--wait SECONDS]
lpc deploy [DIR] --preview [--branch BRANCH] [--name NAME] [--no-verify] [--wait SECONDS]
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
| `--preview` | a per-branch preview URL that never touches production (see "Per-branch previews" below) | built |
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
| 143 | terminated | stopped by SIGTERM (SIGHUP: exit 129); the wrangler or build step it started is stopped first |

## Offline

`lpc deploy` talks only to Cloudflare (and npm when it builds). It never needs the LogicPacks API, so it works the same when
the LogicPacks API does not answer. Without internet a Cloudflare API call fails with exit code 12 (`network`); when wrangler
itself cannot reach Cloudflare, wrangler fails and lpc exits 1 with wrangler's message.

## Per-branch previews: `lpc deploy --preview`

```sh
lpc deploy [DIR] --preview [--branch B] [--name NAME] [--no-verify] [--wait S] [--json]
```

A preview puts the folder on its own URL for one branch and **never touches production**. The live site keeps serving what it served before.

| the folder is | what runs | preview URL |
|---|---|---|
| a Pages site | `wrangler pages deploy DIR --project-name P --branch B` (the files are staged without `.env` or key files, the same as a normal deploy) | `https://<alias>.<project>.pages.dev`, Cloudflare's branch alias. It always points at the newest deploy of that branch. The per-deploy URL comes back as `deployment_url` |
| a Worker (wrangler config) | `wrangler versions upload --name W --preview-alias A`: uploads a new version **without deploying it** | `https://<alias>-<worker>.<subdomain>.workers.dev`. The per-version URL `https://<version8>-<worker>...` comes back as `version_url` |
| a lone `worker.js` | `wrangler versions upload worker.js --name W --compatibility-date 2025-01-01 --preview-alias A` | the same as above |

**The branch** is `--branch B` if you give one. Otherwise lpc uses the first CI branch variable that is set: `LPD_BRANCH`, `GITHUB_HEAD_REF`, `CI_MERGE_REQUEST_SOURCE_BRANCH_NAME`, `GITHUB_REF_NAME`, `CI_COMMIT_REF_NAME` (GitLab), `CIRCLE_BRANCH`, `BUILDKITE_BRANCH`, `BITBUCKET_BRANCH`, `CF_PAGES_BRANCH`. Then it uses `git symbolic-ref`. On a detached HEAD it uses the short commit sha. A folder that is not a git repo with a commit needs `--branch` (exit 2).

**Allowed branch characters**: `A-Z a-z 0-9 . _ / -`, and the name must not start with `-`. Any other name is refused with exit 2, whether it comes from `--branch`, a CI variable or git, and nothing is uploaded. The reason: the name goes into wrangler's arguments, and on Windows `wrangler.cmd` runs through `cmd.exe`, where `& | % < > ^` can run commands. In CI, a pull request's branch name is chosen by whoever opened it. Use `--branch NAME` to give a safe name. A plain (production) Pages deploy follows the same rule.

**The alias**:
- Pages: Cloudflare's rule. The name is lower-cased, every character other than `a-z 0-9 -` becomes `-`, and it is cut to 28 characters. `feature/Login-Page` becomes `feature-login-page`.
- Workers: the same characters, repeated dashes folded into one. The alias must start with a letter: a detached sha becomes `sha-<sha>` and any other name that starts with a digit becomes `b-<name>`. `<alias>-<worker>` is cut to fit one 63-character DNS label. If the Worker name leaves no room, there is no alias and the version URL is the preview.

**Production branches are refused** with exit 2: `main`, `master`, `production` in any case (so `Main` is refused too), and the Pages project's own production branch. A Pages deploy on those branches would replace the live site. Use a feature branch or `--branch NAME`. A plain `lpc deploy` is the production deploy. `--preview` never attaches a domain or changes DNS, so `--domain`/`--replace` with `--preview` is exit 2.

After the upload, lpc fetches the preview URL until it answers HTTP 200: 90 s by default. `--wait S` changes the wait and `--no-verify` skips it. Workers Preview URLs must be on for the Worker. They are on by default; the switch is in the dashboard under the Worker > Settings > Domains & Routes. When wrangler prints no preview URL, lpc builds the alias URL itself, sets `url_guessed: true` and adds a `note` that says so. That URL gets one check instead of the full wait. If it does not answer, the exit is 11 and the note is the hint. With `--no-verify` the exit is 0 with `url_guessed: true`: treat that URL as unconfirmed. If wrangler prints neither a preview URL nor a version ID and there is no alias, there is no address to give, so the exit is 1.

**A Worker that was never deployed**: a preview is a new version of a Worker that already exists. When Cloudflare refuses a version for a Worker that does not exist yet (`code: 10007`), the exit is 6 (not_found) and the hint says to run a plain `lpc deploy` once to create it. After that, previews work.

**A Pages project that does not exist yet**: lpc creates it first, with production branch `main`, the same way a plain `lpc deploy` does. Only the preview branch is deployed, so the project's production URL has nothing on it until you run a plain `lpc deploy`.

The Cloudflare token comes from `lpc connect cloudflare`. It reaches wrangler only through its environment, never argv, and is scrubbed from every message. A preview makes no LogicPacks API call: it works while the LogicPacks API is down.

### `--json`

One line on stdout. On success:

```json
{"ok": true, "kind": "pages", "url": "https://feature-login-page.site.pages.dev", "branch": "feature/Login-Page",
 "branch_source": "git", "alias": "feature-login-page", "preview": true, "production": false,
 "project": "site", "deployment_url": "https://3f2a9c1d.site.pages.dev", "files": 12,
 "verified": true, "status": 200, "verify_secs": 0.4}
```

```json
{"ok": true, "kind": "worker", "url": "https://feat-api-edge.acme.workers.dev", "branch": "feat/api",
 "branch_source": "git", "alias": "feat-api", "preview": true, "production": false,
 "worker": "edge", "version_id": "a1b2c3d4-0000-4000-8000-000000000001",
 "version_url": "https://a1b2c3d4-edge.acme.workers.dev", "verified": true, "status": 200, "verify_secs": 0.3}
```

| field | meaning |
|---|---|
| `kind` | `pages` or `worker` |
| `url` | the preview URL (the branch alias) |
| `branch` | the branch the preview is named after |
| `branch_source` | `flag`, `env` (a CI variable), `git`, or `detached` (the short sha) |
| `alias` | the alias in the URL. It is `null` for a Worker whose name leaves no room for one |
| `preview`, `production` | always `true`, `false` |
| `project`, `deployment_url`, `files` | Pages: the project, this deploy's own URL (or `null`), and the number of files uploaded |
| `worker`, `version_id`, `version_url` | Worker: its name, the uploaded version (not deployed), and the version's own preview URL (`null` when wrangler printed none) |
| `url_guessed` | Worker: `true` when wrangler printed no preview URL and lpc built `url` itself, so it may not exist |
| `note` | only when there is something to know, e.g. wrangler printed no preview URL |
| `verified`, `status`, `verify_secs` | the HTTP check (missing with `--no-verify`) |

An error is lpc's usual `{"ok": false, "error": {"code", "message", "hint"}, "exit_code", "command"}`.

### Exit codes

| code | name | when |
|---|---|---|
| 0 | ok | preview uploaded and answering HTTP 200 (or uploaded, with `--no-verify`) |
| 1 | error | wrangler printed no preview URL and no version ID, or another wrangler failure |
| 2 | usage | a production branch, a branch name with characters other than `A-Z a-z 0-9 . _ / -`, no branch to name it by, `--domain`/`--replace` with `--preview`, or nothing to deploy |
| 6 | not_found | no such folder, a Worker that was never deployed (run a plain `lpc deploy` once), or no workers.dev subdomain on the account |
| 9 | missing_dependency | Cloudflare is not connected (`lpc connect cloudflare`), or no wrangler/Node.js |
| 11 | timeout | uploaded, but no HTTP 200 within `--wait` (the error carries the result fields) |
| 12 | network | Cloudflare is not answering (wrangler's `fetch failed`, or the workers.dev subdomain lookup) |
| 13 | forbidden | Cloudflare refused the token, or a file to publish holds a secret |

### Code and tests

- `lp/lpc/preview.py`: `branch_of`, `pages_alias`, `worker_alias`, `preview_pages`, `preview_worker`, `deploy`, `text`. It reuses `lp/lpc/ship.py` for detection, staging, the Pages project and the HTTP check.
- `lp/lpc/cmd_deploy.py`: the `--preview` flag only.
- `tests/test_lpc_preview.py` (in-process) and `tests/test_lpc_preview_e2e.py` (the real `python -m lp.lpc.main deploy --preview`) run against the fake Cloudflare (`tests/fakeconn.py`) and the fake wrangler (`tests/fakewrangler.py`). The fake wrangler handles `versions upload` (it prints `Worker Version ID`, `Version Preview URL` and `Version Preview Alias URL`; `FAKEWRANGLER_PREVIEW=off` turns preview URLs off, `FAKEWRANGLER_NEW_WORKER=refuse` refuses a Worker that was never deployed with code 10007, `FAKEWRANGLER_VERSION_ID=0` leaves out the version ID line) and Pages branch deploys (it prints `Deployment alias URL`; `FAKEWRANGLER_PAGES_ALIAS=0` acts like an older wrangler). No test calls the real Cloudflare.

## Related

- [lpc connect](connect.md): connect Cloudflare first
- [lpc push](push.md): send the same folder to GitHub
- [lpc share](share.md): a link to the live workspace instead of a deploy
- [lpc command docs](README.md)
