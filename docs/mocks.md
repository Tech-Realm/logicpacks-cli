# Local stateful mocks (`lp mock`)

Run a project with no keys: lp serves local stand-ins for the services it calls and gives the app mock keys. State is kept
in `.logicpacks/.mock/state.db` (sqlite), so a confirmed payment or a sent email is still there after `down`/`up`, until
you `reset`. Everything listens on 127.0.0.1 only. Nothing is hosted.

```sh
logicpacks mock up | down | state [--full] | logs [-n 50] | reset [--mocks-only] | seed | tick | wire | unwire  [--path DIR] [--json]
```

`logicpacks open` / `logicpacks up --keys mock` start the mocks for you.

## What is mocked

| service | what works | mock key |
|---|---|---|
| Stripe (`api.stripe.com`) | customers, products, prices, payment_methods, payment_intents (requires_payment_method -> requires_confirmation -> requires_capture / succeeded / canceled; `pm_card_chargeDeclined` declines with 402), charges, refunds (pending, then succeeded on `tick` or the next GET), checkout sessions (with a local checkout page `/_lp/checkout/<id>`), subscriptions + invoices, webhook endpoints, events; Stripe-style errors and form encoding | `sk_test_lpmock_…` |
| Stripe webhooks | events are POSTed to the app's webhook path from pack.yaml (`services[].webhook`), signed with `Stripe-Signature` (t=…, v1=HMAC-SHA256) using the mock `whsec_lpmock_…` secret; 3 retries | `whsec_lpmock_…` |
| OpenAI (`api.openai.com`) | models, chat completions (deterministic text, tool calls built from the tool's JSON schema, `response_format` JSON, SSE streaming, stored completions), responses (stored, `previous_response_id`), embeddings (deterministic, `dimensions`), images (PNG), files (multipart upload, content) | `sk-lpmock-…` |
| Resend / SendGrid | send email; the outbox is a page at `/_lp/mail` | `re_lpmock_…` / `SG.lpmock.…` |
| Any REST API | CRUD resources declared in `.logicpacks/mocks.yaml` (`hosts`, `resources[] {name, path, seed}`), list filters by query | `lpmock_generic_…` |

Seed data: `demo/` files named by pack.yaml (`demo.mock_seed`) and `.logicpacks/demo/<service>.json`. `reset` restores
the seed and, unless `--mocks-only`, re-runs the app's own `run.seed` command.

Every response carries `X-LogicPacks-Mock: 1`. Control endpoints live under `/_lp/` (health, state, events, logs, reset,
seed, tick, mail, files, checkout). Logs keep method, service, path template, status and time only: no bodies, no keys,
no ids.

## How calls reach the mock (`--wire`)

- `env` (default when the app reads a base URL): `.logicpacks/.env.lp` sets `STRIPE_API_BASE`, `OPENAI_BASE_URL`, … to the
  mock and the keys to mock keys. The file is git-excluded.
- `keyd`: the app keeps calling `https://api.stripe.com`; keyd's TLS proxy routes the mocked hostnames to the mock.
- `branch`: a local branch `lp/mocks` with the hostnames rewritten, for apps that hard-code them. `logicpacks mock unwire`
  goes back to your branch and deletes it.

## Guards

- The mocks accept only mock keys (a real `sk_live_`/`sk_test_`/`sk-` key gets 401, and is never logged).
- keyd refuses to send a mock key to a real provider host (403, `X-LogicPacks-Rule: mock-key-real-host`) and refuses to
  send a real key or its `lp_sealed_*` placeholder to a mock (403, `real-key-to-mock`).
- Mock keys contain `lpmock`, so `lp scan` and the registry's secret checks allow them.
