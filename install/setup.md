# Set up LogicPacks

This page is for you, the person installing LogicPacks. Nothing here is addressed to an AI agent. No account, licence or
API key is needed.

LogicPacks gives you tested packs (spec + code + outcome checks) and keeps your API keys in a local vault that programs
can use without seeing them. Everything goes through one command line tool, `lp` (also installed as `logicpacks`).

## 1. Install lp

macOS and Linux: `curl -fsSL https://logicpacks.io/lp.sh | sh` (or `pipx install logicpacks`).
Windows (PowerShell): `irm https://logicpacks.io/lp.ps1 | iex`.

It installs to `~/.logicpacks/bin` (Windows: `%USERPROFILE%\.logicpacks\bin`), checks the SHA-256 of the download, and brings
its own Python 3.12 only if the computer has no Python 3.9+. No sudo or admin. macOS and Linux also have a printer command
`/usr/bin/lp`; if `lp --version` does not print `lp 1.x`, use `logicpacks`. Nothing starts at login: the key service starts
when a run needs keys and stops after 15 idle minutes.

## 2. macOS: the LogicPacks app (optional)

`brew install --cask tech-realm/tap/logicpacks` (newer Homebrew may first ask you to `brew trust tech-realm/tap`), or the
signed DMG from https://downloads.logicpacks.io/app/LogicPacks.dmg. The menu-bar app shows your spaces, packs, keys,
invites, notes and preferences.

## 3. Check

`logicpacks doctor`: `python`, `lp`, `home` and `vault` should be `ok`. Lines marked `--` are optional or created later.

## 4. Connect your agents (optional)

`logicpacks mcp install <claude|codex|opencode|cursor|gemini> --apply`. This adds the LogicPacks MCP server and a small local
skill you can read (`logicpacks skill show logicpacks`) or remove (`logicpacks skill rm logicpacks`). The first run of a pack
someone else wrote always asks you first, in a dialog or your terminal.

Remove everything: `logicpacks uninstall` (keeps your vault and notes unless `--purge`).
