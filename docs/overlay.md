# Key overlays: what each dev's agent may call with your keys

keyd is not a secret manager. When you give a dev (or their agent) one of your keys, they get a per-dev overlay key: their
calls run through your machine, your keyd injects the real value, and before it does it checks the call against your rules.
The real key never leaves your machine. Rules work per API operation (Stripe, OpenAI shipped; any API with an OpenAPI spec),
per dev, with parameter conditions, quotas and expiry. Every call is written to a call log on your machine.

Everything here runs on your computer. logicpacks.io only learns rule NAMES (so a dev can see which rules apply to them) and,
if you ask for it, per-day counts. There is no hosted proxy: a dev can use your key only while your machine is on with
`logicpacks host up` running.

## In one minute

```sh
logicpacks key give @ahmed STRIPE_SECRET_KEY --for 1d --profile read-only     # temporary + scoped, one step
logicpacks overlay explain "block refunds for ahmed" --apply                  # plain words -> one rule
logicpacks overlay rule add STRIPE_SECRET_KEY --deny "POST /v1/refunds" --where "amount>5000" --for @ahmed
logicpacks calls --who @ahmed --today                                         # what his agent called
logicpacks overlay ls STRIPE_SECRET_KEY --for @ahmed
logicpacks ui                                                                  # local page: Keys, Devs, Rules, Calls
```

Or ask your agent (MCP): "block refunds for ahmed", "read-only orders for the new dev", "what did ahmed's agent call today",
"give sara my OpenAI key for 7 days, chat only".

## Provider catalogs

```sh
logicpacks overlay providers                     # stripe (612 ops), openai (414 ops), plus any you imported
logicpacks overlay ops stripe --group refunds    # every refund endpoint, incl. the legacy POST /v1/charges/{charge}/refund
logicpacks overlay ops openai --tag destructive
logicpacks overlay import openapi ./petstore.json --as pet --hosts api.pets.example
```

Catalogs list each operation (method + path template), its tags and its groups. They are built by
`scripts/build_provider_catalog.py` from the providers' official OpenAPI specs (github.com/stripe/openapi and
github.com/openai/openai-openapi, both MIT); each catalog records the commit, the sha256 of the spec file and the date.

Tags: `read` (GET), `write`, `money_out` (refunds, payouts, transfers, reversals, credit notes, top-ups), `destructive`
(DELETE, cancel, void, close, reject, expire), `admin` (account, webhooks, apps, organisation). Groups are the API's resources
(`refunds`, `customers`, `chat`, `files` ...) plus named sets (`orders` on Stripe: checkout sessions, payment intents,
charges, invoices, customers...; `inference` on OpenAI). Imported specs get GET=read, POST/PUT/PATCH=write, DELETE=destructive
and their tags/first path segment as groups.

## Rules

```sh
logicpacks overlay rule add KEY (--deny | --allow) <what> [--where COND]... [--for WHO] [--name N] [--expires 7d]
logicpacks overlay rule add KEY --calls-per-day 200 --money-out-max 10000 --for @ahmed     # a quota rule
logicpacks overlay profile apply KEY read-only --for @newdev
logicpacks overlay rm <name|id> [--key KEY] [--for WHO]
logicpacks overlay test KEY --as @ahmed "POST /v1/refunds amount=9000 charge=ch_1"         # dry run, sends nothing
logicpacks overlay default KEY deny                                                          # refuse anything no rule allows
```

- `<what>`: a group (`refunds`), a tag (`destructive`, `money_out`, `write`, `admin`, `read`), an operation id
  (`PostRefunds`), or `"METHOD /path"` where the path is a template (`/v1/customers/{id}`) or a glob (`*` one segment,
  `**` any).
- `--where`: `amount>5000`, `amount<=100`, `currency=usd`, `model in [gpt-4o-mini, gpt-4.1-mini]`, `model not in [...]`,
  `metadata[order]~^ord_` (regex); join with `and`. Parameters are read from the query and the body (form or JSON; JSON is
  flattened to dotted names; Stripe's `a[b]` becomes `a.b`).
- `--for`: `@handle`, `~device`, `self` (your own agents through `logicpacks run`) or `*` (everyone, the default).
- Profiles: `read-only`, `no-destructive`, `no-money-out`, `no-admin` for every API; Stripe adds `orders-only`, `no-refunds`;
  OpenAI adds `chat-only`, `inference-only` (`logicpacks overlay profiles KEY`).

How a call is decided:

1. The request is normalised first: percent-decoded once (anything still encoded is refused), `\` -> `/`, `//` collapsed,
   `;params` cut, `.`/`..` resolved, trailing `/` dropped, matched case-insensitively. Method override headers
   (`X-HTTP-Method-Override`, `X-Method-Override`, `X-HTTP-Method`) and a `_method` parameter are refused. The canonical path
   is what keyd sends upstream, so the provider receives exactly what was checked.
2. The first matching **deny** rule refuses the call.
3. If any **allow** rule applies to this dev, the dev is in allow-list mode: only calls an allow rule matches go through.
4. Otherwise the key's default (allow, unless you set deny).
5. **Quota** rules: calls per UTC day (429 after), money out per UTC day (sum of `amount` on money_out operations; an amount
   the provider rejects is given back).

A deny with a number condition that cannot be checked matches: a Stripe refund without `amount` refunds the whole charge, so
`--deny refunds --where amount>5000` refuses it. An allow needs every value present and passing.

A refused call gets a provider-shaped error, so SDKs show it as an API error:

```http
HTTP/1.1 403 Forbidden
X-LogicPacks-Rule: refunds-over-50
Content-Type: application/json

{"error": {"type": "logicpacks_overlay_denied", "code": "overlay_deny", "rule": "refunds-over-50",
           "message": "LogicPacks overlay: POST /v1/refunds is blocked for @ahmed by rule refunds-over-50 (owner @ada)"}}
```

Status 400 for requests that can't be judged safely (`no-method-override`, `double-encoding`, `bad-path`, `bad-body`),
429 for `calls_per_day`.

Rules live in `~/.logicpacks/overlay/<KEY>.json`, signed with your machine's identity key. A file that does not verify (edited
by hand, swapped) is not ignored: every call with that key is refused (rule `policy-signature`) until you fix or
`logicpacks overlay reset KEY --yes`. No file = the behaviour before overlays (allowed hosts only).
`logicpacks overlay rule add` refuses to run while an older keyd (without overlay support) is running: restart it first
(`logicpacks keyd restart`).

## Temporary and scoped keys

```sh
logicpacks key give @sara OPENAI_API_KEY --for 7d --profile chat-only --calls-per-day 500
logicpacks key give @ahmed STRIPE_SECRET_KEY --for "until 2026-12-31" --rule "deny refunds"
logicpacks grants                     # given and received, with the expiry
logicpacks revoke STRIPE_SECRET_KEY --from @ahmed      # the next call is refused (checked on every call)
```

`--for` takes `30m`, `1h`, `1d`, `7d`, `2w` or `until <date>`; the grant starts when they accept. Expiry and revocation are
checked by your keyd on every call. `--link` (a key for someone without an account) needs the identity links work and is
not in this build.

## Call log

```sh
logicpacks calls --who @ahmed --today [--denied] [--key STRIPE_SECRET_KEY] [--json]
logicpacks calls summary --week
logicpacks calls sync            # opt-in: send per-day COUNTS (calls, refused, per group) to logicpacks.io
```

`~/.logicpacks/calls/<YYYY-MM-DD>.jsonl` (UTC days, kept 90 days, `LP_CALLS_KEEP_DAYS`): time, key, grant, who, method,
host, operation id, group, path TEMPLATE, parameter NAMES, status, sizes, duration, decision, rule. Never values, bodies,
query strings or headers. Calls your own agents make (`who` = `self`) are logged too. On the dev's machine keyd keeps the
same kind of log of the calls they made with keys shared with them (`via` = the owner).

## For the dev

```sh
logicpacks keys rules          # the NAMES of the rules that apply to you, per key shared with you
```

MCP `list_keys` shows the same `rules` field. Devs never see conditions, other devs' rules or values.

## Local page

`logicpacks ui` opens `http://127.0.0.1:<keyd port>/_lp/ui` with a one-time link (60 s) that becomes an HttpOnly,
SameSite=Strict cookie. Tabs: Keys (masked), Devs (grants), Rules, Calls (last 24 h). Requests whose Host is not
127.0.0.1/localhost are refused. It is served by your keyd only.

## MCP tools

`overlay_rules` (read-only), `overlay_rule_add` (takes the user's words in `phrase`, or fields), `overlay_rule_remove`,
`overlay_test` (dry run), `call_log` (read-only), `give_key`. Rules an agent adds are recorded as `created_by:
agent:<client>`. The remote connector (mcp.logicpacks.io) has `overlay_rules` with names only; rules are changed on the
owner's machine.

## Streaming

Shared keys stream (relay v2): the owner's keyd forwards the provider's response as it arrives (SSE chat completions arrive
event by event) and scrubs the key value from every chunk, also when a value is split across two chunks. A dev keyd talking
to an older owner keyd falls back to the buffered relay.

## Limits

- The owner's machine must be on, with `logicpacks host up`, for shared keys to work. There is no hosted fallback.
- Rules see what the request says. An API that takes a money amount in an unknown parameter, or a batch endpoint that wraps
  other calls, needs its own rule (deny the batch endpoint, or use an allow-list).
- Quotas count on the owner's machine per UTC day; two calls racing at the limit are serialised.
- Multipart bodies: parameter names are read, values are not (a numeric condition on a multipart field refuses the call).
