# Key hosts and spend caps

By default a shared key is served by **your own machine**: a guest's call goes through your keyd (`lp host up`), and
when your laptop is off the guest gets `503`. If guests need the key while you are offline, serve it from somewhere that
stays on. Each key is served from exactly one place, and guests always go there:

| Where | Command | Who can see the key | Cost |
|---|---|---|---|
| This machine (default) | `lp host up` | only you | free |
| A machine you control (cloud server, Pi, home server) | `lp keys host install user@host` | only you | free |
| Your own Cloudflare account (a Worker) | `lp keys host cloudflare KEY` | you and Cloudflare (your account) | free tier |
| LogicPacks managed host | `lp keys managed on KEY` | see [logicpacks.io/managed](https://logicpacks.io/managed) | $2/month per owner |

Your own runs (`lp run` on your machine) always use your local keyd, whatever serves your guests.

```sh
lp keys status                         # every key: where it is served from, online, guests, caps, cap hits
```

## Your own always-on machine

```sh
lp keys host install me@my-server --keys OPENAI_API_KEY,STRIPE_KEY
```

One command, over ssh (key login): it copies this lp (same version), makes the machine a key host for you (its own
X25519 sealing key and signing key; it pins your identity key), starts a service (systemd, or a background process with an
`@reboot` entry where there is no systemd), starts a Cloudflare quick tunnel (or uses `--url https://...` if the machine
already has a public URL), and pushes the keys.

On the machine itself instead: `lp keys host init --owner @you --owner-pubs=<your key>` then `lp keys host serve`, and on
your laptop `lp keys host add <its URL>`.

What the host gets: each value **sealed on your laptop** to the host's X25519 key, bound to your handle and the key name,
plus your grants, revocations, caps and endpoint rules, signed with your identity key (a push that is not signed by you, or
is older than the last one, is refused). The host stores the sealed blob; it derives the data key and decrypts the value in
memory for each call. It runs the same keyd relay code as your laptop: same ticket checks, endpoint rules, caps, response
scrubbing and call log.

```sh
lp keys host on KEY [--host NAME]      # move a key to the host
lp keys host off KEY                   # back to this machine; the host deletes the sealed blob
lp keys host sync                      # push grants / revocations / caps / rules now (lp does this after each change)
lp keys host log                       # pull the host's call log into yours
lp keys host remove NAME               # delete everything on it and forget it
```

A guest who accepts your invite while your laptop is off is let in by the host only if the invite carries your signature
(the registry keeps it). Revocations reach the host at once on push, and the host also checks the registry for each grant
(cached 15 s), so a revoke made anywhere takes effect within 15 s.

## Your own Cloudflare account

```sh
lp key add CLOUDFLARE_API_TOKEN --hosts api.cloudflare.com     # a token with Workers Scripts: Edit
lp keys host cloudflare OPENAI_API_KEY
```

lp uploads a Worker (`lp-keyhost-<you>`) to your account and writes each key as a Worker secret, straight from your machine
to Cloudflare; the API token is used through keyd as a placeholder. The Worker checks the ticket, grant, revocation, allowed
hosts and caps, scrubs the response, and keeps counters and the call log in a Durable Object in your account.
It does **not** evaluate endpoint rules (`lp overlay`), so lp refuses to put a key that has rules on a Worker.
`lp keys host cloudflare KEY --off` deletes the secret.

## LogicPacks managed

```sh
lp keys managed on KEY        # asks once; agents pass --yes only after you said yes
lp keys managed status
lp keys managed off KEY       # back to self-hosted; the ciphertext is deleted on our side
```

When the last key leaves managed, lp pulls the call log to this machine and then everything of yours on the managed host
is deleted (call log, counters, grants, settings).

The key is sealed on your machine to the managed host's published key (pinned in lp) and stored as ciphertext only. It is
decrypted in memory, per call, by an injector process for your account. What we store, when we decrypt, who could access
it, logs, deletion and incident response: [logicpacks.io/managed](https://logicpacks.io/managed).

## Spend and quota caps

```sh
lp keys cap OPENAI_API_KEY @sara --usd 5                 # $5 a day for Sara
lp keys cap OPENAI_API_KEY --say "cap Sara at $5 a day"  # same, in words
lp keys cap OPENAI_API_KEY '*' --requests 200 --month    # each caller: 200 calls a month
lp keys cap OPENAI_API_KEY total --usd 50 --month        # everyone together
lp keys cap OPENAI_API_KEY self --usd 2                  # your own runs
lp keys cap OPENAI_API_KEY @sara --rm
lp keys caps                                             # caps and use this period
```

- Periods are UTC days and calendar months.
- **Requests** are counted before the call (under a lock), so the limit is exact.
- **Dollars** are estimates from `lp/caps_pricing.json`:
  - OpenAI and Anthropic token usage is read from each response (JSON or streamed).
  - Stripe, Twilio, Resend and similar APIs use per-call prices.
  - Unknown models are priced high on purpose.
  - Set your own estimate with `--price-per-call`.
  - A call is refused when the spend so far, plus what is already known about this call, would pass the budget. The one
    call whose output tokens cross the line completes, and every later one is refused.
- At the cap the caller gets `429` with `X-LogicPacks-Rule: <rule>`, `X-LogicPacks-Decision: cap-reached`, and:

```json
{"error": {"type": "logicpacks_cap_reached", "code": "cap_reached", "rule": "cap.sara.day", "retry": false,
           "message": "LogicPacks: cap cap.sara.day reached: about $5.0120 of the $5.00 daily budget used by @sara with OPENAI_API_KEY",
           "next_step": "Do not retry: this is a hard cap, not a rate limit. It resets at 2026-12-06 00:00 UTC. To go on now, ask @alice to raise it (lp keys cap OPENAI_API_KEY @sara --usd <higher>).",
           "used": 5.012, "limit": 5.0, "unit": "usd", "resets_at": "2026-12-06T00:00:00Z"}}
```

- You are notified once per rule and period: through your notify channel (`lp channel add`; `--notify NAME` picks one), or
  as a desktop notification on a Mac. The hit is always in `lp keys status`.
- Caps are enforced the same way on your laptop, your own host and the managed host, by the same code (`lp/caps.py`). The
  Cloudflare Worker has a port of it.
  - Counters live where the key is served.
  - Moving a key to another host starts fresh counters for the current period.
  - Counting starts when a key's first cap is set: calls made earlier that day are not counted.
- The cap file is signed with your identity key. If it does not verify, every call with that key is refused.
- MCP: owners' agents can set caps with the same words ("cap Sara at $5 a day").
