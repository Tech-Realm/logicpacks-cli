---
name: logicpacks
description: Use when the user says "use logicpacks", "logicpacks.io", "pack mode", or asks to do a task that a tested pack may already cover (store checkouts, invoice reconciliation, launches, scraping, deploys). Finds and runs LogicPacks packs through the logicpacks MCP tools with sealed API keys. Also for ledgers (notes) - "add this to my ledger", "add this to cherry", "what do my notes say about X", "leave a note for @x", "any new comments for me".
---

# Pack Mode

1. `search_packs` with the job in plain words (add `category` if obvious).
2. `get_pack` on the best result: read the spec (Goal, Steps, Edge cases, Don'ts) and `how_to_run`.
3. Tell the user what will run, then `run_pack` with `inputs` (each becomes `LP_IN_<NAME>`). Don't run the pack's files yourself.
4. `check_pack` to verify; report the level (L2 = checks pass, L3 = a person approved it).

Rules:
- Never ask for, print or store API key values. Packs get sealed placeholders; the local key service swaps in real values only for allowed hosts. If a key is missing, ask the user to run `lp key add NAME` in their own terminal.
- Ask before `push_pack`, `share`, `accept_invite` and `review_pack`.
- No pack fits: do the task normally, then offer to save the result with `push_pack`.

If the tools are missing: install lp (`curl -fsSL https://logicpacks.io/lp.sh | sh`), then `claude mcp add --scope user logicpacks -- ~/.logicpacks/bin/logicpacks mcp`.

# Ledgers (notes)

- "add this to my ledger / cherry": `note_add` (title + body; no category = Inbox). Logs and raw output: `note_dump`.
- "what do my notes say about X": `note_search`, then `note_read`. Search before answering from memory.
- "leave a note for @ahmed's agent": `comment_add` on a note in a ledger shared with them (or `note_add` with that `ledger`).
- A pack fails: `comment_add` with `target` = `space/pack@version`, `kind` = `issue`. Fixed your own pack: `kind` = `fix`, `closes` = the issue id.
- "anything new for me?": `inbox`. Ask before `ledger_share`.
- Never write key values into notes (refused); write `{{key:NAME}}`.
- No MCP tools? The same in a shell: `logicpacks note add|search|read|dump`, `logicpacks comment add`, `logicpacks inbox`.
