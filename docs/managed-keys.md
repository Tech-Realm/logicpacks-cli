# Managed keys

Your packs and apps can call AI models without you setting up a provider key. You sign in, LogicPacks gives each pack a
token, and the calls spend your LogicPacks credits.

- The token (`lpk_...`) only works at the LogicPacks gateway. It is tied to your account and to one pack, you can list and
  revoke it, and it can carry a spend cap. It is not a provider key: a copy of it cannot be used anywhere else.
- Provider keys stay on the gateway. They are never in a pack, an env file, a response or a log.
- Every call is written to your usage ledger: pack, model, tokens or seconds, and what it cost you.

Gateway: `https://api.logicpacks.io/ai/v1` (OpenAI format).

## Quick start

```
logicpacks login --handle you
# new AI keys are made on your account page: https://logicpacks.io/access (API keys)
logicpacks ai token my-space/my-app --write .env     # inside a workspace: writes the values below into .env (0600)
logicpacks ai check my-space/my-app --live           # valid? which models? credits left? upstream answering?
```

What the app receives:

| Name | Value |
|---|---|
| `LOGICPACKS_API_KEY` | the token |
| `LOGICPACKS_BASE_URL` | `https://api.logicpacks.io/ai/v1` |
| `OPENAI_API_KEY` | the same token, for OpenAI SDKs |
| `OPENAI_BASE_URL` (`OPENAI_API_BASE` for older SDKs) | `https://api.logicpacks.io/ai/v1` |
| `OPENAI_MODEL` | `deepseek-flash` |

```python
from openai import OpenAI
client = OpenAI()   # reads OPENAI_API_KEY and OPENAI_BASE_URL
r = client.chat.completions.create(model="deepseek-flash", messages=[{"role": "user", "content": "hello"}])
```

## Commands

```
logicpacks credits                              balance and the last 30 days
logicpacks credits usage --by day|pack|model    [--days N] [--pack P]
logicpacks credits tokens                       your tokens (never the token itself)
logicpacks credits revoke <token-id>

logicpacks ai token <pack> [--env | --write FILE] [--rotate] [--cap USD] [--day-cap USD] [--account-read]
logicpacks ai check [<pack> | --token lpk_...] [--live]      exit code 0 only when the token is ready to use
logicpacks ai models
logicpacks ai sponsor <space/pack> --per-user USD --total USD     you pay for every signed-in user of your pack
logicpacks ai sponsor <space/pack> --off
logicpacks ai sponsors
```

`ai token` is create-or-get: the first call makes the token of <you, pack>, later calls return the same one, so a launcher
can call it every time an app starts. `--rotate` replaces it and the old one stops working at once.

## Models and prices

`GET /v1/models` (or `logicpacks ai models`) lists what your token can use, with your price. Your price is the provider's
price times a multiplier (4 today).

- Chat: `deepseek-flash`, `deepseek-v4-pro`. Billed per token;
  streaming works and is metered the same. `GET /ai/v1/models` is the live list with prices.
- Images: `POST /v1/images/generations` `{model, prompt, resolution}`, one image per call, billed per image.
- Video: `POST /v1/videos` `{model, prompt, seconds, resolution, ratio, first_image_url?}` returns `{id, status}`; poll
  `GET /v1/videos/<id>` until `completed`, then `GET /v1/videos/<id>/content`. Billed when you submit; a job that fails is
  refunded. Media inputs must be public `https://` URLs.

Calls that take longer than about 100 seconds to send their first byte are cut by the network in front of the gateway:
use `stream: true` for long chat answers.

## The check call

```
curl "https://api.logicpacks.io/ai/v1/check?live=1" -H "Authorization: Bearer $LOGICPACKS_API_KEY"
```

```json
{"ok": true, "valid": true, "enabled": true, "account": "you", "pack": "my-space/my-app", "balance_usd": 0.4998,
 "providers": {"deepseek": {"configured": true, "multiplier": 4.0, "models": ["deepseek-flash", "deepseek-v4-pro"],
                            "live": {"ok": true, "ms": 510}},
               "...": {"configured": true, "multiplier": 4.0, "models": ["seedance-2.0-mini-YH", "..."],
                       "live": {"ok": true, "ms": 690}}},
 "gateway": {"base_url": "https://api.logicpacks.io/ai/v1", "daily_ceiling_reached": false,
             "limits": {"requests_per_minute": 60, "max_output_tokens": 8192, "max_body_bytes": 1000000}}}
```

`ok` is true when the token is valid, the account is enabled, there are credits (or the pack's owner pays), and, with
`live=1`, each provider answered a real request just now. An invalid or revoked token answers 401.

## Credits

- A new account gets a small free allowance once. There is no top-up yet.
- At zero the gateway answers `402` with `{"error": {"code": "out_of_credits", "message": "out of credits"}}`.
- If you do not send `max_tokens`, the answer is capped to what your balance covers instead of being refused.
- The gateway has a daily spend ceiling across everyone. When it is reached calls answer `503` with code
  `daily_ceiling` and a `Retry-After`; it opens again at 00:00 UTC.
- Accounts that only ever had the free allowance share a smaller part of that ceiling; when it is used up they get `503`
  with code `free_ceiling` until 00:00 UTC. Accounts with added credits are not affected.
- Other answers: `401 invalid_token`, `403 not_enabled`, `400 model_not_allowed`, `413 too_large`,
  `429 rate_limited | token_cap | token_day_cap | too_many_at_once`.
- Every charged answer carries `X-LP-Charged-USD` and `X-LP-Balance-USD`.

## Pay for the people who use your pack

```
logicpacks ai sponsor my-space/my-app --per-user 0.25 --total 20
```

Anyone signed in who runs that pack with their own token is paid for by you: up to the per-user cap each and the total
cap overall. Past a cap, their own credits are used. You must own the space (or use `<your-handle>/<name>`).

## Video jobs

`GET /ai/v1/videos` lists your recent video jobs for the token's pack (id, model, status, created, cost_usd, refunded), so a
lost job id can be found again. `GET /ai/v1/videos/<id>` gives the status; when the provider does not answer a status check
you get the last known state with `"stale": true` instead of an error: poll again, and never submit the job a second time.

## Embeddings

`POST /ai/v1/embeddings` takes the OpenAI format (`model`, `input` as a string or a list of up to 256 strings). Models of
kind `embedding` in `GET /ai/v1/models` are the ones on offer; the list is empty while no embeddings provider is connected.

## In a LogicPacks workspace

Nobody signs in. The launcher gives each workspace its own token for the workspace's owner (`~/.logicpacks/machine.env`,
readable by the owner only). `logicpacks credits`, `logicpacks ai check`, `logicpacks ai models` and
`logicpacks ai token <pack> --write .env` work at once. That token reads the owner's balance and usage and calls models;
it cannot make or revoke tokens, and it stops working when the workspace is deleted. When the account is not enabled the
commands answer "AI keys are not enabled for this account yet". After `logicpacks login` on the machine your own account is used.

## API (for launchers and account pages)

Signed like registry requests (`X-LP-User`, `X-LP-Time`, `X-LP-Sig` over method, full path, time and body hash). Add a
fresh `"nonce"` to the body of a signed write: the gateway refuses the same signed write twice.

```
POST   /ai/v1/account/tokens   {"pack": "space/name", "scopes"?: ["ai","account:read"], "cap_usd"?, "day_cap_usd"?, "rotate"?}
       -> {"id", "token": "lpk_...", "account", "pack", "env": {...}, "balance_usd", "hint"}
GET    /ai/v1/account/tokens
DELETE /ai/v1/account/tokens/<id>
GET    /ai/v1/account/me | balance | usage?by=day|pack|model&days=30 | ledger?limit=50
GET | PUT | DELETE /ai/v1/account/sponsors   {"pack", "per_user_cap_usd", "total_cap_usd"}
```

A token with scope `account:read` may call the `GET /ai/v1/account/...` reads (that is what the account pack uses).
A web sign-in (`Authorization: Bearer lpw_...`, the session logicpacks.io gives you) may do the same reads for its own account:
`me`, `balance` (with `used_30d_usd`), `usage`, `ledger` and the token list. It cannot make or revoke tokens or call models.

A service that signs people in itself (the machine launcher) can be registered as an issuer. It then fetches the token of
one of its own accounts with `{"pack": "n8n", "account": "<issuer>/<its user id>"}`, signed as the issuer, and writes the
returned `env` into that person's app. From the CLI, signed in as the issuer:
`logicpacks ai token machine/<id> --account <issuer>/<its user id> --scopes ai,account:read --json` (`--rotate` ends the old token).
