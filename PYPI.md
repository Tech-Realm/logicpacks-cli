# LogicPacks

**Skills, tools and compute for AI agents.** Packs your agent can run, keys it can use but never see, and a machine to run on.

**New in 1.1.0: `lpc`**, LogicPacks on your own computer. `lpc .` opens a folder's workspace in your browser (code, Creative Studio,
terminal, agent), with your own AI keys or local models; `lpc gpu`, `lpc deploy`, `lpc push`, `lpc share` and `lpc mail` too.
`pipx install logicpacks` gives you both `logicpacks` and `lpc`. Every command takes `--json`; `lpc agent-help` lists them.

A digest tells an agent what the code is. A pack also gives it the keys, the rules and the purpose to work on it safely.

- **Any public repo, no account:** swap `github.com` for `logicpacks.io` in the URL (`logicpacks.io/<owner>/<repo>`), or run
  `logicpacks add github.com/<owner>/<repo> --clone`. You get the repo plus its purpose, commands, dependencies,
  key names and design, deploy, CI/CD and security playbooks, wired to run on your machine.
- **Runs locally, with or without keys:** real keys stay in your local vault and the app only sees placeholders.
  Keys you don't have get a local, stateful mock with demo data (`logicpacks mock`): change an order, refresh, and the change is still there.
- **LogicPacks never stores your keys.** Owners keep keys on their own machine and share them use-only
  (`logicpacks share NAME @dev`); private files, env and notes are end-to-end encrypted before they leave the owner's machine
  (`logicpacks handover push`).
- Packs, skills and notes for your team and their agents, with an open Pack Protocol: https://github.com/Tech-Realm/pack-protocol
- Free. No sign-up needed to use a public pack.

## Install

```bash
pipx install logicpacks      # or: uv tool install logicpacks, or run once with uvx logicpacks
logicpacks add github.com/simonw/llm --clone
cd llm && ./lp-mock.sh &     # local stateful mock for keys you don't have
./lp-run.sh <command>
```

Windows (PowerShell), same flow:

```powershell
uvx logicpacks@latest add github.com/simonw/llm --clone    # or: pipx install logicpacks
cd llm; Start-Process -NoNewWindow .\lp-mock.cmd; .\lp-run.cmd <command>
```

## Python

```python
import logicpacks as lpc
lpc.login()                                    # a link and a code; in Jupyter it never blocks
lpc.chat("Explain LoRA in two lines")          # streams
lpc.image("a lighthouse at dawn", dry_run=True)   # the price first
lpc.examples.copy()                            # example notebooks
```

Docs: https://github.com/Tech-Realm/logicpacks-cli/blob/main/docs/python.md

No terminal needed: on macOS, Linux or Windows, ask your agent in any agent IDE chat (Claude Code, Cursor, Codex, VS Code)
to run these commands for you.

Or: `curl -fsSL https://logicpacks.io/lp.sh | sh`. Setup guide: https://logicpacks.io/setup.md

License: Apache-2.0 (open source) since 1.0.18: the CLI and LogicPacks keys, https://github.com/Tech-Realm/logicpacks-cli. Releases 1.0.17 and older were labelled "Proprietary, free to use"; use 1.0.18 or newer. The registry is hosted at api.logicpacks.io.

<!-- mcp-name: io.logicpacks/logicpacks -->
