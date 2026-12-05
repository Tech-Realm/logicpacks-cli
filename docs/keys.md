# Keys

API keys live in a local encrypted vault. Agents and the programs they start never see a value: they get a placeholder
(`lp_sealed_<20 hex>`) and the local key service (keyd) swaps it for the real value only on HTTPS requests to the hosts that key allows.

## Add, list, remove

```sh
lp key add OPENAI_API_KEY --provider openai          # prompts for the value (hidden); or pipe it on stdin
printf %s "$VALUE" | lp key add MY_KEY --hosts api.example.com
lp key ls                                            # names, masked hints (sk-…f3Q), hosts, packs
lp key policy OPENAI_API_KEY --hosts api.openai.com --packs invoice-reconciliation --rate 60
lp key kill OPENAI_API_KEY                           # deletes it and revokes every grant made from it
```

Known providers (`--provider openai`, `anthropic`, `groq`, `stripe`, `github`, `resend`, ...) fill in their API hosts.
Without hosts a key can't be sent anywhere. The value is never a command argument: lp reads it from a hidden prompt or stdin.

## Use

```sh
lp run --keys OPENAI_API_KEY -- python3 make.py    # env OPENAI_API_KEY=lp_sealed_...; HTTPS goes through keyd
lp run --pack invoice-reconciliation               # keys = the pack's needs.env; runs its route's command
lp keys --json                                     # overlay for agents: which keys each space/pack can use, masked
```

`lp run` sets `HTTPS_PROXY` to keyd and trusts a local CA for the child (Python, Node, curl, git, requests, AWS SDK, Deno).
For an allowed host keyd decrypts the TLS, replaces the placeholder in the URL, headers and body, forwards the request, and
replaces the value with the placeholder again in the response. Other hosts are passed through untouched.
`--inject` puts real values in the env instead (last resort for tools that ignore proxies). It is logged and flagged.

## keyd

keyd starts on demand when a run needs keys and stops after 15 idle minutes; `lp keyd install --at-login` keeps it running from login (only needed to host keys for others); `lp keyd start|stop|status`. It listens on 127.0.0.1 only: proxy port 7480, relay port 7481
(`LP_KEYD_PORT`, `LP_RELAY_PORT`). Each `LP_HOME` gets its own service (`io.logicpacks.keyd` for the default home,
`io.logicpacks.keyd.<id>` for others), and the service file names its LP_HOME explicitly. A non-default LP_HOME refuses to start
keyd on a default port that is already taken, so a test home can't take over the real keyd or its `keyd.json`.

## Letting a teammate use a key

```sh
lp share OPENAI_API_KEY @ahmed --ttl 7d   # an invite; @ahmed runs: lp invite accept <id>
lp host up                                 # Cloudflare quick tunnel to your keyd relay; keep this machine on
```

@ahmed then runs `lp run --keys OPENAI_API_KEY -- ...` like a local key. His keyd gets a signed ticket (valid 15 minutes at most)
from the registry and sends the request through your tunnel; your keyd checks the ticket, the grant, the key's hosts, packs
and rate, injects the value and forwards. The value never leaves your machine except to the allowed API host.
`lp revoke OPENAI_API_KEY --from ahmed` (or `lp unshare OPENAI_API_KEY @ahmed`) stops it at once; `lp grants` lists grants;
`lp host down` closes the tunnel. Needs `cloudflared` (mac: `brew install cloudflared`; Windows: `winget install Cloudflare.cloudflared`).

## Per-dev rules, temporary keys, call log

```sh
lp key give @ahmed STRIPE_SECRET_KEY --for 1d --profile read-only          # invite + expiry + rules in one step
lp overlay rule add STRIPE_SECRET_KEY --deny refunds --for @ahmed          # or: lp overlay explain "block refunds for ahmed" --apply
lp calls --who @ahmed --today                                              # what his agent called, allowed or refused
```

Rules are checked on your machine before the key is injected (also for your own agents: `--for self`). A refused call gets
403 with `X-LogicPacks-Rule: <name>`. Shared keys stream (SSE). See [overlay.md](overlay.md).

