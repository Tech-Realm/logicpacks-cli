# LogicPacks CLI and LogicPacks keys

[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/Tech-Realm/logicpacks-cli/badge)](https://scorecard.dev/viewer/?uri=github.com/Tech-Realm/logicpacks-cli)

**Skills, tools and compute for AI agents.** This repository is the open source client side: the `lp` CLI and LogicPacks keys (Apache-2.0).

What's in it ([LogicPacks](https://logicpacks.io)):

- **`lp`**, the LogicPacks command line tool (installed as `logicpacks`; `lp` where it doesn't clash with the system print
  command). It finds, runs, checks, pushes and shares **packs**: everything the next agent or developer needs to take over a
  codebase safely, with outcome checks that prove the job got done.
- **`lpc`**, LogicPacks on your own computer: `lpc .` opens a folder's workspace in your browser (code, Creative Studio,
  terminal, agent) from a local server, with your own AI keys or local models. Also `lpc gpu`, `lpc deploy`, `lpc push`,
  `lpc share`, `lpc mail`, `lpc spaces`; `--json` on every command and `lpc agent-help` for agents. The native workspace
  server is downloaded on first run and checked against its SHA-256.
- **LogicPacks keys** (`lp key`, `lp keys`, `lp run`, the local `keyd` daemon). Your agent gets a key it can use but never
  see. The real key stays in an encrypted vault on your machine.
- `lp mcp`, a local MCP server (Pack Mode) for Claude Code, Codex, OpenCode, Cursor and Gemini CLI.
- `lp workspace` (old name `lp machine`): your LogicPacks workspace, and bring-your-own compute for packs (your machine first, then your own ssh hosts, then a rented GPU only if you opt in).

Python 3.9+; one dependency, the widely used `cryptography` library (pyca, OpenSSL-backed), for all crypto ([SECURITY-CRYPTO.md](SECURITY-CRYPTO.md)).
Licence: [Apache-2.0](LICENSE).

## The real key stays on your machine

```sh
lp key add OPENAI_API_KEY --provider openai     # hidden prompt or stdin, never a command argument
lp run --keys OPENAI_API_KEY -- python3 make.py  # the child sees OPENAI_API_KEY=lp_sealed_...
```

- Values are encrypted in `~/.logicpacks/vault.bin`; the vault's master key is in your OS keychain (macOS Keychain, Windows
  Credential Manager, libsecret on Linux).
- Programs started by `lp run` only get `lp_sealed_*` placeholders. keyd, listening on 127.0.0.1, swaps a placeholder for the
  real value only on requests to the hosts that key allows, and only for sessions `lp run` opened. It scrubs the value
  (raw, URL-encoded and base64) back out of the response.
- HTTPS to an allowed host is intercepted with a local CA that only the child process trusts. It is never added to the OS
  trust store. Traffic to every other host passes through untouched.
- `lp scan` (and `lp push`, `lp pack lint`, the pre-commit hook) refuses secret-looking values before anything leaves your machine.

## How a guest's calls route through your machine

Share a key with a teammate (or their agent) without ever sending it:

```sh
lp share OPENAI_API_KEY @teammate --ttl 1d      # an invite, signed by you; nothing is shared until they accept
lp host up                                      # a Cloudflare quick tunnel to your keyd relay
lp revoke OPENAI_API_KEY --from teammate        # stops it at once
```

1. The guest's agent gets a placeholder, never the key.
2. When it calls the API, the guest's `lp` asks the registry for a short-lived signed ticket (15 minutes at most) and sends
   the request through your tunnel to **your** keyd.
3. Your keyd checks the ticket signature, its expiry, your own grant record (which must carry your signature), revocations,
   the key's allowed hosts, packs and rate limit. Only then does it add the key, call the provider from your machine and
   scrub the key out of the response.
4. So the provider sees calls from your machine, the registry never sees a value, and access pauses while your machine is offline.

What this does and doesn't protect against is written down in [docs/threat-model.md](docs/threat-model.md).

## Install

```sh
pipx install logicpacks          # or: uv tool install logicpacks / uvx logicpacks
logicpacks doctor
```

macOS, Linux and Windows (CI runs the test suite and the main flows on all three). On Windows, in PowerShell:

```powershell
uvx logicpacks@latest add github.com/<owner>/<repo> --clone   # uv: winget install astral-sh.uv; or pipx install logicpacks
cd <repo>; Start-Process -NoNewWindow .\lp-mock.cmd; .\lp-run.cmd <command>
```

(cmd: `start /b lp-mock.cmd`; Git Bash, as Claude Code on Windows uses: `./lp-mock.sh &` and `./lp-run.sh <command>`.)

You don't have to type these yourself: LogicPacks works from any agent IDE's chat (Claude Code, Cursor, Codex, VS Code).
Ask your agent to run the command and it does; only a key's value (hidden prompt) and your OK for someone else's pack need you.

From this repository:

```sh
python3 -m pip install .         # or run it in place: python3 -m lp --help
```

Other options: `curl -fsSL https://logicpacks.io/lp.sh | sh` (installs `lp.pyz` into `~/.logicpacks/bin`; see
[install/](install)), or the Homebrew cask for the Mac app (`brew install --cask tech-realm/tap/logicpacks`).

On macOS `/usr/bin/lp` is the print command. Use `logicpacks`, or put `~/.logicpacks/bin` first on your PATH.

## No account needed for the URL swap

Swap `github.com` for `logicpacks.io` in any public repository URL (Beta): `https://logicpacks.io/<owner>/<repo>` gives
you the repo as a pack, with a digest, its purpose, the keys and dependencies it needs, and a link to give your agent. No
account or sign-up: your own agent runs it on your machine. A `@handle` (`lp login --handle <name>`) is only needed to push
packs and to share packs or keys with people.

## What is open and what is hosted

| Part | Where |
|---|---|
| `lp` CLI, LogicPacks keys (keyd, vault, local CA, relay), local MCP server, `lp machine`, install scripts, Claude plugin | this repository (Apache-2.0) |
| [Pack Protocol](https://github.com/Tech-Realm/pack-protocol): spec, JSON Schemas, registry API (`openapi.json`), conformance suite | open source (Apache-2.0) |
| Registry (`api.logicpacks.io`), remote MCP (`mcp.logicpacks.io`), the logicpacks.io site | hosted by LogicPacks, not in this repository |

`lp` talks to `https://api.logicpacks.io` by default. To use another registry that implements the Pack Protocol registry
API, set `LP_REGISTRY=https://your-registry` or run `lp login --registry https://your-registry --handle <name>`.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests that need a registry server (sign-in, sharing, tickets, reviews) start one in-process. That server is the hosted
registry and isn't in this repository, so those tests are skipped here. Everything else runs, including the key tests
below, against a local echo server and a real HTTPS upstream: vault, masking, placeholder swap, host policy, HTTPS
interception, response scrubbing and keyd service isolation. CI runs the suite on Linux and macOS.

## Docs

- [docs/keys.md](docs/keys.md): keys, keyd, sharing a key
- [docs/security.md](docs/security.md) and [docs/threat-model.md](docs/threat-model.md)
- [docs/packs.md](docs/packs.md), [docs/spaces.md](docs/spaces.md), [docs/sharing.md](docs/sharing.md), [docs/mcp.md](docs/mcp.md),
  [docs/ledgers.md](docs/ledgers.md), [docs/machines.md](docs/machines.md), [docs/setup.md](docs/setup.md)

## Security, contributing, licence

- Report vulnerabilities to **security@logicpacks.io**: see [SECURITY.md](SECURITY.md).
- [CONTRIBUTING.md](CONTRIBUTING.md)
- [CHANGELOG.md](CHANGELOG.md): release notes and release policy (batched, at most one a day)
- Apache-2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE). "LogicPacks" is a trademark of TechRealm; the licence does not
  cover the name or logo.
