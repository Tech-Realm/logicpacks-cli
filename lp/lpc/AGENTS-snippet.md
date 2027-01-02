## lpc (LogicPacks local workspace)

- Run lpc with `--json --no-open`: stdout is one JSON object; read `ok`, and on failure `error.code` and `error.hint`.
- Never answer prompts: without a TTY lpc exits 5 (`needs_confirm`). Add `--yes` only for an action I asked for (renting a GPU costs money; deploy/push publish).
- Exit codes: 0 ok, 1 error, 2 usage, 3 not signed in (`lpc login`), 4 LogicPacks API down (own keys still work), 5 needs confirm, 6 not found, 7 out of credits/limit, 8 busy, 9 missing tool or key, 10 not in this build.
- `lpc code . --no-open --json` gives a `url` for the folder's workspace; `lpc stop` stops it.
- Commands: `lpc code`, `lpc creative`, `lpc gpu`, `lpc deploy`, `lpc push`, `lpc share`, `lpc connect`, `lpc gen`, `lpc doctor`, `lpc update`, `lpc stop`, `lpc login`, `lpc logout`, `lpc whoami`, `lpc credits`, `lpc init`, `lpc spaces`, `lpc note`, `lpc tool`, `lpc mail`, `lpc keys`, `lpc approve`, `lpc approvals`. Full reference: `lpc agent-help` (or `--json`).
- Never print keys; lpc keeps them in the local key store.
