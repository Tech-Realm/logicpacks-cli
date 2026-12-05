# Changelog

All notable changes to the LogicPacks CLI (`lp` / `logicpacks`) and LogicPacks keys. Versions are the PyPI versions of
[`logicpacks`](https://pypi.org/project/logicpacks/); each has a matching GitHub release with checksums from 1.0.21 on.

**Release policy:** at most one release a day, batched, each with notes here. Security fixes may ship sooner.

## Unreleased

Planned for the next batched release:

- Cryptography: vetted implementations in place of the hand-written ones where available.
- Windows support.

## 1.0.21 (2026-12-05)

First release built from, and checked against, this repository. The `lp/` in the PyPI wheel is byte-identical to `lp/` here.

- Open source under Apache-2.0: the CLI, LogicPacks keys (keyd, vault, local CA, relay), the local MCP server and `lp machine`.
- Local analysis of private repos (`logicpacks add github.com/<owner>/<repo> --clone`): the analyzer (`lp/_conv`) runs on your
  machine and nothing is uploaded. `logicpacks repo share` shares the resulting pack end to end encrypted.
- Release gate: the wheel, sdist and `lp.pyz` are scanned for secrets and private data before anything is published. The sdist
  carries only the package and licence files.
- The registry stores a fixed `…***` hint for a shared key, no characters of the key.

## 1.0.16 to 1.0.20 (2026-12-05)

- No-account URL swap: `logicpacks.io/<owner>/<repo>` turns a public repo into a pack; `logicpacks add ... --clone` runs it
  locally with local stateful mocks (`logicpacks mock`, `lp run --mock HOST=URL`) for keys you don't have.
- End-to-end encrypted handovers (`logicpacks handover push`, format LPE1).
- Private repos: local analysis and shared packs found for each person they were shared with.

## 1.0.5 to 1.0.15 (2026-12-04)

- Remote MCP (`mcp.logicpacks.io`) with OAuth; local MCP (`lp mcp`) with installers for Claude Code, Codex, OpenCode, Cursor
  and Gemini CLI.
- Verification levels L0 to L4; passkey-confirmed human reviews; LogicPacks re-runs packs in its own sandbox with signed evidence.
- Ledgers (shared notebooks for people and their agents), preferences (`logicpacks me`), personal skills, Super Skills export.
- First run of a pack someone else wrote needs your OK, enforced by lp (consent per version, HMAC'd).
- Bring your own compute (`lp machine`): your machine first, then your own ssh machines; renting a GPU is opt-in and spend-capped.
- keyd starts on demand and stops when idle; `logicpacks uninstall`.

## 1.0.0 to 1.0.4 (2026-12-03 and 2026-12-04)

Distributed as `lp.pyz` from downloads.logicpacks.io only (not on PyPI): packs, spaces, sharing by @handle, the key vault and
keyd, the registry client, then `lp machine`.

## Development history

- This code base was started on 2026-12-03 (first commit 2026-12-03 23:35 PKT, UTC+5). The first `lp.pyz` builds (1.0.0 to
  1.0.4) followed within hours, and the first PyPI release of this CLI, 1.0.5, on 2026-12-04.
- 1.0.5 to 1.0.21 were released over two days of launch work, often several a day. That pace is over: releases are now batched.
- Before this CLI, LogicPacks shipped a different product, a collaborative workspace app (versions 0.1.x, open source under MIT
  at [Tech-Realm/logicpacks](https://github.com/Tech-Realm/logicpacks)). The `logicpacks` 0.0.1 package on PyPI (2026-11-01)
  was a placeholder for that app.
- This repository is published as clean snapshots from the development tree, so its own git history starts at the
  open-sourcing on 2026-12-05.
