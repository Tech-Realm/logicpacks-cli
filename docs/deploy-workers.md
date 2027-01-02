# `lp deploy --cloudflare` for Cloudflare Workers

`lp deploy --cloudflare` used to cover Cloudflare Pages only. A Worker folder now goes to your own Cloudflare Workers:

```sh
logicpacks deploy --cloudflare [--path DIR] [--app NAME] [--no-verify] [--wait S] [--json]
```

| the folder has | what runs |
|---|---|
| `wrangler.toml` / `wrangler.json` / `wrangler.jsonc` with `main` (no `pages_build_output_dir`) | `wrangler deploy --name NAME` in that folder. wrangler bundles the imports and applies the config |
| a single `worker.js`, `src/worker.js` or `worker.mjs` with no imports, and no `index.html` | uploaded through the Cloudflare API: no Node or wrangler needed. ES module (`export default`) and service-worker syntax both work |
| anything else | the existing Pages / LogicPacks path, unchanged |

After the deploy, lp checks the `https://NAME.<your subdomain>.workers.dev` URL until it answers HTTP 200. The default wait is 60 s. `--wait S` changes it and `--no-verify` skips the check. The name comes from `--app` if you give one, then the wrangler config's `name`, then the folder name. Cloudflare's naming rules apply: lowercase letters, digits and single dashes, up to 63 characters. Later deploys from the same folder remember the Worker (`.logicpacks/deploy.json`: `worker_on`, `worker`), so you can drop `--cloudflare`. A folder that already deploys to Pages keeps deploying to Pages. Workers have no branch previews here: a non-production branch deploys the production Worker, and the result says so in `note`.

## Wiring

- `lp/shipworkers.py` holds the module: `detect`, `worker_name`, `deploy`, `upload`, `wrangler_deploy`, `text`. It uses lpc's detection (`lp/lpc/ship.py` `wrangler_conf`, `lone_worker`), so `lp deploy` and `lpc deploy` agree on what counts as a Worker. It also uses lpc's live check (`ship.verify`).
- `lp/deploy.py` `cmd_deploy` runs `_worker_here` and `_worker_route` before frontend/backend detection, then `_deploy_worker`. `--hosted`, `--frontend-only` and `--backend-only` never take the Workers path.
- Credentials come from lp deploy itself (`cf_token`): the vault token, `CLOUDFLARE_API_TOKEN`, or the wrangler sign-in from `lp cloudflare login`. The token reaches wrangler only through its environment, never through argv. It is scrubbed from every message.
- A Workers deploy makes **no LogicPacks API call**: no app slot and no hosting status. It works while the LogicPacks API is down.
- A plain `lp deploy` (without `--cloudflare`) on a Worker-only folder stops with exit 2 and tells you to use `lp deploy --cloudflare`. If the folder is both a Worker and a Node backend (Hono + wrangler.toml), lp deploys the backend as before and prints a note about `--cloudflare` on stderr.

## `--json` and exit codes

With `--json`, a success prints one JSON line:
`{"app", "branch", "production", "target": "cloudflare", "kind": "worker", "url", "worker": {"name", "url", "via": "api|wrangler", "account", "verified", "status", "verify_secs", "note"?}}`.
An error prints `{"event": "error", "state": "failed", "error": "..."}`. The exit codes use the same numbers as lpc (`lp/lpc/out.py`):

| code | meaning |
|---|---|
| 0 | deployed (and answered HTTP 200 unless `--no-verify`) |
| 2 | nothing to deploy, `main` missing, bad `--app` name, or a Worker given to plain `lp deploy` |
| 9 | not signed in to Cloudflare, or a wrangler project with no wrangler/Node on this computer |
| 11 | deployed, but no HTTP 200 within `--wait` (a `{"event": "not_verified", ...}` line comes first) |
| 12 | Cloudflare is not answering (the API, or wrangler's `fetch failed`) |
| 13 | Cloudflare refused the token |

## Tests

`tests/test_shipworkers.py` runs everything against the fake Cloudflare (`tests/fakeconn.py`, reached through `LP_CF_API` / `LPC_CF_API`) and the shared fake wrangler (`tests/fakewrangler.py`). The fake wrangler now reads `wrangler.toml`/`--config` the way the real one does: a missing `main` fails, and `main`'s source is sent to the fake. `FAKEWRANGLER_FAIL=net|auth` makes it fail the way wrangler does offline or with a bad token. The E2E class runs `python -m lp deploy --cloudflare` as a real command with the LogicPacks API unreachable, and fetches the live workers.dev site from the fake.
