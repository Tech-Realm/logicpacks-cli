# lpc security and privacy model

What `lpc` sends off your computer, where your keys live, how the local servers keep other programs and web pages out, and
what a person you share with can do. Everything here is checked against the code by `tests/test_docs_lpc_security.py`:
each claim carries a `check:` marker (an HTML comment, not shown on the rendered page) and the test fails when the code and
the page stop agreeing.

## The short version

- `lpc` runs on your computer. Your folders, notes and workspaces stay there; nothing is uploaded unless a command you ran
  says it sends something (the table below).
- Keys live in an encrypted vault on your computer. The vault's master key sits in the operating system's secret store.
  <!-- check: vault-encrypted -->
- `lpc` never prints a key. Errors and `--json` answers go through a redaction step that replaces anything key-shaped with
  `[hidden]`. <!-- check: redaction -->
- Every local server listens on `127.0.0.1` only and lets in just the browser it paired with. <!-- check: bind-loopback -->
- Signing in to a LogicPacks account is optional. Without it, everything runs on your own keys or a local model.

## What leaves the machine, per command

| command | what is sent, and to whom |
|---|---|
| `lpc`, `lpc .`, `lpc code .` | nothing. The hub and the coding workspace run on `127.0.0.1`. The AI agent calls the provider you picked (see "Own keys or credits"). <!-- check: bind-loopback --> |
| `lpc creative .` | prompts and reference pictures go to the image or video provider of the model you picked: straight to that provider with your own key, or to the LogicPacks gateway on credits. <!-- check: creative-routes --> |
| `lpc gen image`, `lpc gen video` | the same as Creative Studio: own key = straight to the provider, credits = the LogicPacks gateway. <!-- check: gen-routes --> |
| `lpc gpu` | your provider key goes to that provider's API (Vast, RunPod, Lambda, TensorDock, Modal). The rented box gets only the public half of an ssh key made for rentals. <!-- check: gpu-ssh-key --> |
| `lpc deploy` | the folder's site files, with `.env` and key files left out, go to your own Cloudflare account. <!-- check: push-deploy-filter --> |
| `lpc push` | the folder goes to your own GitHub. `.env` and key files are never pushed, and the push stops when the secret scanner finds a key in what would go. <!-- check: push-deploy-filter --> |
| `lpc connect cloudflare`, `lpc connect github` | the sign-in talks to Cloudflare or GitHub; the token it gets is stored in the local vault. <!-- check: connect-vault --> |
| `lpc share` | visitors reach your workspace through a Cloudflare tunnel that runs on your computer (see "Sharing"). <!-- check: share-tunnel --> |
| `lpc spaces`, `lpc note` | nothing for local spaces. Synced and shared spaces sync through the LogicPacks API when it answers; a note with a secret-looking value is refused before it is written. <!-- check: notes-secret-gate --> |
| `lpc mail .` | the mail server you sign in to (IMAP/SMTP, or Gmail/Outlook sign-in). The mail page runs on `127.0.0.1`. <!-- check: mail-local --> |
| `lpc login`, `lpc whoami` | the LogicPacks API: the sign-in, your credits and your account's key names. Key values are not sent to this computer. <!-- check: account-placeholders --> |
| `lpc update`, first run | downloads the native binaries from the LogicPacks GitHub releases; each file is checked against its published sha256 before it runs. <!-- check: binaries-sha256 --> |

The lpc commands and its local servers carry no analytics or tracking code. <!-- check: no-telemetry -->

### Own keys or credits

Each feature (chat, agent, image, video, gpu, ...) asks one function which way to pay, and gets one answer: `own`, `credits`
or `none`. <!-- check: routes -->

- **Own key** (`own`): the call goes straight from your computer to the provider (for example `https://api.openai.com/v1`,
  `https://api.anthropic.com/v1`, `https://openrouter.ai/api/v1`). LogicPacks is not in between. <!-- check: own-direct -->
  A custom provider address must use `https://` (plain `http://` only for this computer or a Tailscale address), so the
  key is not readable on the way. <!-- check: own-https -->
- **Credits** (`credits`): used when you are signed in, the LogicPacks API answers and you have credits left. The call goes to
  the LogicPacks AI gateway with your LogicPacks key. <!-- check: credits-gateway -->
- When you have an own key for a feature, it is used first, unless you ask for credits (`--credits`, or `LPC_PREFER=credits`).
  <!-- check: own-first -->
- When the LogicPacks API does not answer, credits are off and lpc says so in plain words; own keys keep working.
  <!-- check: api-down-plain -->

## Where secrets live

| what | where | shown? |
|---|---|---|
| your own provider keys (`lpc keys add ...`) | the vault: `vault.bin` in `~/.logicpacks`, AES-256-GCM, master key in the macOS keychain, Windows Credential Manager or Linux libsecret (a 0600 file with a warning when none of these exists) <!-- check: vault-encrypted --> | never: `keys.json` next to it holds names and placeholders only <!-- check: vault-meta --> |
| your LogicPacks key (`lpc login`) | the same vault, or `LOGICPACKS_API_KEY` in the environment (CI) <!-- check: lp-key --> | never: `lpc whoami` shows a short masked hint <!-- check: key-hint --> |
| your account's vault keys | they stay on the account. This computer gets placeholders only (`lp_sealed_...`); the local key daemon swaps a placeholder for the value only on the way out to a host the key allows, and only over https <!-- check: account-placeholders --> <!-- check: keyd-https --> | never |
| Cloudflare and GitHub connections | the vault (`LPC_CLOUDFLARE`, `LPC_GITHUB`); git gets the token through a credential helper, never on the command line <!-- check: connect-vault --> | never |
| the account cache | `~/.logicpacks/lpc-account.json`, mode 0600, no key in it <!-- check: account-cache --> | yes (handle, plan, credits) |
| pair tokens and browser sign-ins | each server's `auth.json` keeps only sha256 hashes of them <!-- check: pair-hashes --> | the link is printed once, for you |

- A key pasted on the command line by mistake is not echoed back by an error message or a `--json` error: it becomes `[hidden]`.
  <!-- check: redaction -->
- Secrets go to child programs in their environment or a 0600 file, never in their command line (visible to every user of
  the computer). <!-- check: secrets-not-argv -->
- The key daemon listens on `127.0.0.1` (proxy and relay) and scrubs the real value back out of the answers it passes on.
  <!-- check: keyd-loopback -->

## Local servers: who gets in

lpc starts small servers: the hub (`lpws hub`), the coding workspace (`lpws serve`), Creative Studio (`m70`), Email
(`lpmail`) and the Spaces page. For all of them:

- **Bound to 127.0.0.1.** Other computers on your network cannot reach them. Creative Studio refuses to listen anywhere else
  in local mode. <!-- check: bind-loopback -->
- **Paired with one browser.** lpc opens the page with a one-time pair link (`/pair#token=...`). The token is in the URL
  fragment, so it is not sent in a request line or kept in logs, and it expires: 5 minutes for the coding workspace link.
  Trading it in gives that browser its own sign-in cookie; a token works once. <!-- check: pair-link -->
- **Cookies.** The hub's cookie (`lphub`) and the Email page's are `HttpOnly; SameSite=Strict`; the coding workspace's is
  `HttpOnly; SameSite=Lax`. Scripts cannot read them and other sites' requests do not carry the Strict ones.
  <!-- check: hub-cookie -->
- **Host check (no DNS rebinding).** The hub, Creative Studio and Email answer only requests whose `Host` is
  `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`; a web page on another name that points at 127.0.0.1 gets nothing.
  <!-- check: host-check -->
- **Origin check (no cross-site posts).** Changes on the hub need the `X-LP-Hub: 1` header, which a form on another site cannot
  send, and an `Origin` that is the hub's own when the browser sends one. <!-- check: origin-check -->
- **Spaces API.** Every `/api/` call needs the token in the `X-LPC-Token` header, compared in constant time.
  <!-- check: spaces-token -->
- **No forged roles.** The coding workspace always runs in local mode, which drops every `X-LP-*` header a visitor sends, so
  nobody can raise their own role with a header. <!-- check: local-drops-headers -->

## Sharing (`lpc share`)

- **The tunnel runs on your computer.** `cloudflared` is a pinned release, sha256-checked before it is ever run.
  <!-- check: cloudflared-pinned -->
- **Where the link comes from:** with `--domain`, your own Cloudflare account; else a link on our share domain made through
  the LogicPacks API; when the API does not answer, a temporary Cloudflare quick tunnel (`*.trycloudflare.com`), and lpc says
  so plainly. <!-- check: share-tunnel -->
- **The tunnel sees only the share port.** It points at a second port of the workspace, never the owner's. That port
  answers only one random `Host` name known to that workspace and cloudflared, drops every `x-lp-*` header a visitor sends, and
  refuses the owner's own sign-in and the owner's controls (stopping the share, stopping the server). The tunnel token and that
  Host name reach cloudflared in its environment, not its command line. <!-- check: share-port -->
- **Invites are one-time links** with the token in the URL fragment (`#t=...`), so it is not sent to Cloudflare.
  <!-- check: share-invite-fragment -->
- **Roles:** `viewer` (looks, read only), `developer` (files, terminal, AI within their zones), `full` (acts as the owner).
  A developer who joined by a link is a viewer until you let them in. <!-- check: roles -->
- **Zones** limit a person or an API key to areas (`coding`, `studio`, `gpu`, `compute`) and, inside them, to chosen AI models
  or GPU types. They are enforced inside your workspace on every request and where the call is made (before a model is called
  on your keys or credits). A refused try is counted by area; what was tried is not kept. <!-- check: zones -->

## GPU folder sync and move (`lpc gpu`, GPU link)

When the GPU link copies a folder to a rented box, or brings files back, one file filter decides what may go. It is part of
the GPU-connected work and applies once that ships in your lpc (this page's test checks it whenever that code is in the tree).
<!-- check: gpu-filter -->

- Never sent, by name (any case, also backup forms such as `id_rsa~` or `.env.bak`): `.env` and `.env.*`, `*.pem`, `*.key`,
  `id_rsa` and other ssh private keys, `*.p12`, `*.pfx`, `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, `credentials.json`,
  `service-account.json`, `*.tfstate`, `*.kdbx`, and whole folders `.ssh`, `.gnupg`, `.aws`, `.kube`, `.logicpacks`.
  <!-- check: gpu-denylist -->
- Templates (`.env.example`, `.env.sample`, `.env.template`) and public key halves (`*.pub`) go, unless the content scan flags
  them. <!-- check: gpu-templates -->
- Every file that would go is also scanned for live-looking keys; a hit stays home. Files over 100 MB are left out.
  <!-- check: gpu-content-scan -->
- The same filter runs on files coming back, so a `.env` or key file on the box never lands in your folder.
  <!-- check: gpu-pull -->

## Reporting a problem

Found a way around any of this? Tell us through the contact on logicpacks.io. Please do not post working exploits in public
issues.
