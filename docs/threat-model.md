# LogicPacks keys: threat model

What LogicPacks keys (the vault, keyd, `lp run`, key sharing) protects against, what it doesn't, and what it trusts.
Everything here is checked against the code in `lp/keyd.py`, `lp/vault.py`, `lp/ca.py`, `lp/client.py` and `lp/keycmds.py`.
If you find the code doing something this page says it doesn't, that's a security bug: see [SECURITY.md](../SECURITY.md).

## The goal

An AI agent (yours, or a teammate's) can **use** an API key without being able to **read** it, copy it, or keep it after
access is taken away. The real value is stored and used only on the key owner's machine.

## Parts and trust boundaries

| Part | Runs where | Holds |
|---|---|---|
| Vault (`~/.logicpacks/vault.bin`, `keys.json`) | owner's machine | values encrypted; names, masked hints, allowed hosts, packs, rate in `keys.json` |
| Master key | owner's OS keychain (macOS Keychain, Windows Credential Manager, libsecret); a 0600 file only when none exists | the key that unlocks the vault |
| keyd proxy (127.0.0.1:7480) | owner's or guest's machine | decrypted values in memory; per-run session ids |
| keyd relay (127.0.0.1:7481) | owner's machine, reachable from the internet only while `lp host up` runs a tunnel | serves guests' requests |
| Local CA (`~/.logicpacks/ca/`) | each machine | a CA key used to intercept HTTPS to allowed hosts |
| Registry (`api.logicpacks.io`, hosted) | LogicPacks' server | handles, public keys, invites, grants, key names and rules with a fixed `…***` hint (no characters of the key), signed tickets; never a value |
| Agent / child process | anywhere | placeholders (`lp_sealed_...`) only, unless `--inject` |

## What it protects against

1. **An agent reading or leaking the key.** Children of `lp run` get placeholders. The value never appears in their
   environment, arguments, files, or the responses they read: keyd scrubs the value it injected (raw, URL-encoded and
   base64) from response headers and bodies, along with other long, high-entropy vault values.
2. **A placeholder used against the wrong host.** keyd swaps a placeholder only when the request's host matches the key's
   allow-list. A key with no allowed hosts can't be sent anywhere. For other hosts the placeholder goes out unchanged.
3. **Other local programs using keyd as an open proxy for keys.** A swap needs a session id that `lp run` registered
   through keyd's control API, which needs the control secret in `~/.logicpacks/keyd.json` (0600). Requests without a
   session that carry a placeholder get a 407.
4. **The key in logs, the registry, git or command lines.** `lp key add` reads values from a hidden prompt or stdin only.
   keyd logs key names, hosts and status, never values. The registry stores key names and rules with a fixed `…***`
   hint, no characters of the key, and refuses request bodies that look like secrets (422). `lp scan`, `lp push`, `lp pack lint` and the pre-commit hook refuse secret-looking files.
5. **A guest keeping access.** Guests never receive the value, so there's nothing to keep. Every guest call goes through
   the owner's keyd, which checks the grant on each request. Revoke, unshare and `lp key kill` take effect on the next
   request. Grants and tickets expire (a ticket lives 15 minutes at most).
6. **A forged or misused ticket.** The owner's keyd verifies the registry's Ed25519 signature, the expiry, that the ticket
   names this owner, and that it matches a grant in the owner's own `grants.json` (same grantee, key and pack). A request
   may carry only the one placeholder the ticket covers.
7. **The registry granting access the owner never gave.** A grant the owner's keyd hasn't seen before is adopted only if
   the invite carries the owner's own signature (made with the owner's identity key, sealed in the owner's vault), and its
   expiry fits the invite's TTL. The registry can't mint that signature.
8. **The local CA becoming a system-wide MITM.** The CA is never added to the OS trust store. Only the child process
   trusts it, through `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS` and similar variables, and keyd only
   intercepts CONNECTs to hosts a key allows.
9. **Real keys reaching a mock.** `lp run --mock HOST=URL` routes a host to a local mock only if the URL is on this
   machine (127.0.0.1, localhost, ::1); a mocked host is answered by the mock before any placeholder is swapped, so the
   mock only ever sees placeholders.
10. **An agent or guest calling API operations the owner didn't allow.** When a key has an overlay policy, keyd checks
   every call (relay for guests, proxy for your own agents) before the key is injected: deny rules, allow lists and quotas
   by method, path and parameters. The request is normalised first (method-override headers and double-encoded paths
   are refused, the path is canonicalised) and the canonical request is what goes upstream. A policy file is signed with
   the owner's identity key; one that doesn't verify makes every call with that key refused. Calls are logged as metadata
   only (`~/.logicpacks/calls/`). The rules page binds to 127.0.0.1 and refuses other Host headers.
11. **A test or second install taking over the real keyd.** Each `LP_HOME` gets its own service name, and a non-default
   `LP_HOME` refuses to start on the default ports when they're taken.

## What it does not protect against

- **Anything running as your OS user.** Malware or another user process with your account can read `keyd.json`, open a
  session and use your keys through keyd, or ask the OS keychain for the master key the same way lp does. keyd is a
  boundary against agents that only have placeholders, not against code running as you.
- **What the key itself can do at an allowed host, without overlay rules.** With no policy, keyd limits hosts, packs and
  rate, not endpoints or methods: a guest (or your own agent) with a Stripe key allowed for `api.stripe.com` can call any
  Stripe endpoint the key permits, including refunds. Overlay rules (`lp/overlay/`) narrow that per API operation, but
  they only cover what the provider catalog and your rules describe, and they can't see inside a provider's own
  semantics beyond the request. Keep using provider-side restricted keys and spending limits.
- **Spending.** Overlay quotas (`calls_per_day`, `money_out_max`) are counted by keyd from the requests it forwards; they
  are not the provider's own billing, and a key with no policy has only the per-key rate limit.
- **`logicpacks deploy` and your Cloudflare token.** Deploying a frontend decrypts your Cloudflare token from the vault and
  hands it to wrangler (`npx wrangler@4`) in its environment, the same as running wrangler yourself. The build step
  (`npm install`, `npm run build`) never gets it, and `deploy ci` sends secrets to `gh secret set` on stdin. An agent that
  can call the `deploy` MCP tool can trigger a deploy, but it doesn't see the token.
- **`--inject`.** It puts real values in the child's environment for tools that ignore proxies. It's logged and flagged,
  and it defeats everything above for that run.
- **Clients that ignore proxy settings or pin certificates.** Their requests don't go through keyd; they get only a
  placeholder, so they fail rather than leak.
- **Imperfect scrubbing.** Scrubbing catches the value as sent, URL-encoded and base64. If an upstream echoes it
  transformed (hashed, split, re-encoded another way, inside an image) it gets through. keyd asks upstreams for
  uncompressed responses so scrubbing can see the bytes.
- **What the owner's machine sees.** A guest's full request and response pass through the owner's keyd while they're
  forwarded. Don't send a guest's private data through someone else's key.
- **Plain HTTP.** If a key's allowed host is reached over `http://`, keyd forwards the value in cleartext. Allow-list
  HTTPS API hosts only.
- **Network targets behind an allowed name.** The owner's relay connects to the URL the guest sends once its host matches
  the allow-list. It does not check what IP that name resolves to, so a wildcard pattern or a hostile DNS answer could
  point it at the owner's LAN. Keep allow-lists to exact provider hostnames.
- **Ticket theft in transit.** Tickets are bearer tokens until they expire. They travel over HTTPS (to the registry and
  through the tunnel); anyone who can read that traffic can replay a ticket for its lifetime.
- **Availability.** If the owner's machine is off, or the tunnel or registry is down, guests can't use the key.
- **A compromised registry.** It can't read values or mint owner-signed grants. But it signs tickets, and the ticket
  names the grantee, so it could issue a ticket for a grant you already made to someone other than that grantee: a third
  party could then use a key you've shared, within that grant's hosts, packs, rate and expiry. It could also refuse
  service or delay revocation fan-out. Your local `grants.json` is the source of truth for revoke, so revoking on your
  machine still stops it at once.
- **Weak OS accounts.** If the master key falls back to a 0600 file (no keychain available), anyone who can read your
  home directory can decrypt the vault. lp warns when that happens.

## Cryptography

lp implements no cipher, curve or signature itself. Every primitive comes from the `cryptography` library (pyca,
OpenSSL-backed) through one module, `lp/crypto.py`, and the converter page uses the browser's WebCrypto. The full map,
with library versions, is in [SECURITY-CRYPTO.md](../SECURITY-CRYPTO.md).

- Vault (`vault.bin`, format LPV2) and the sealed identity: AES-256-GCM, key = HKDF-SHA256 of a random 32-byte master
  key kept in the OS keychain (macOS Keychain, Windows Credential Manager, libsecret; a 0600 file only when none exists).
- Identity, tickets, grants, reviews, org certificates and request signing: Ed25519.
- Local CA: RSA-2048 keys and X.509 certificates from `cryptography.x509`.
- Handover and repo-share packs (`lp/e2e.py`, format LPE2): private files, env and notes are encrypted on your machine
  with AES-256-GCM under a random content key; the content key reaches a recipient only wrapped to their X25519 key
  (ephemeral X25519 + HKDF-SHA256) or to a code-derived key. LogicPacks servers store ciphertext and a hash of the code,
  never a key that opens it.
- Passkeys: ECDSA P-256, Ed25519 and RSA PKCS#1 v1.5 signature checks.
- Repo pack private parts (`lp/privpart.py`): the content key is wrapped per contributor with library X25519 (derived
  from their Ed25519 identity) and an ephemeral key, then sealed with AES-256-GCM.

Files written by lp 1.0.21 and older (LPV1 vaults, LPE1 packs: a stdlib HMAC-SHA256 stream cipher with encrypt-then-MAC)
are still read, never written; a vault is re-encrypted as LPV2 on its first unlock and the old file is kept as `.v1.bak`.
lp itself has not had an independent audit. Reviews are welcome.

## Usage stats (`logicpacks stats`)

`logicpacks stats` reads token counts from your agents' local logs (Claude Code, Codex) and sends nothing. `stats push` is
opt-in and shows the exact payload first: per project/day/tool token-count additions, a turn count, and each turn id as a
salted HMAC-SHA256 hash (so a turn isn't counted twice), plus the name, public repo URL and SDG number of projects you
declared. Prompts, code, file paths, replies, model names and raw message ids are never sent. `stats delete` removes
everything you pushed. The salt is public, so a turn hash proves nothing about content but is linkable across your own
pushes.

## Hosted parts

The registry (`api.logicpacks.io`) and the remote MCP server are hosted by LogicPacks and aren't in this repository. The
client never sends them a key value; the registry also scans every request body and query and refuses secret-looking
content. You can point `lp` at another registry with `LP_REGISTRY`.
