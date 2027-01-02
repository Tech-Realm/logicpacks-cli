# SDK vs CLI parity (findings)

`tests/test_sdk_cli_parity.py` runs each SDK call that mirrors an lpc command and `lpc <cmd> --json` on the same temp state
(one LP_HOME / HOME, the fake LogicPacks API in `tests/fakes/fake_lp_api.py`, a fake lpws for `open`), both as real child
processes, and compares the normalized fields and error codes.

Checked on the 1.1.1 integration line (`lpc/integ-111`, c5ae54bf), 2 Jan 2027.

## What already matches (passing tests)

| SDK | lpc command | compared |
|---|---|---|
| `lpc.whoami()` | `lpc whoami --json` | handle after `lpc login`; handle with the API down (cached) |
| `lpc.credits()` | `lpc credits --json` | `ai_usd` |
| `lpc.status()` | `lpc doctor --json` (logicpacks rows) | API answers / signed in: signed out, signed in, API down |
| `lpc.keys.ls()` | `lpc keys own ls --json` | both empty with no own key |
| `lpc.keys.local()` | `lpc keys own ls --json` | vault name + masked hint of a key added by `lpc keys own add` |
| `lpc.models("image")` | `lpc gen image --models --json` | credits model ids |
| `lpc.gen.image(dry_run=True)` | `lpc gen image` | signed out, no own key: both refuse, nothing sent |
| `lpc.open(dir)` / `lpc.running()` / `lpc.stop(dir)` | `lpc code dir --json` / `lpc stop dir --json` | reuse both ways (same port, pid, folder; reused true; fresh pair token each), stop from either side |

## Mismatches

Each row is an `expectedFailure` test in `tests/test_sdk_cli_parity.py` that names the owner. When the owner fixes it, the test
reports "unexpected success" (red): remove its `@owner(...)` mark and this row in the same commit.

| id | owner | test | SDK does | lpc does | what parity means |
|---|---|---|---|---|---|
| P1 | M10 | `Whoami.test_signed_out_sdk_says_signed_in_false` | signed out: `{source: null, signin: {...}}`, no `signed_in` | exit 3 `not_signed_in`, `signed_in: false` | the SDK answer carries `signed_in: False` |
| P2 | M10 | `Whoami.test_sdk_whoami_has_the_cli_fields` | `{handle, source: "lp login", key, services, signin}` | adds `signed_in, plan, credits, api` (API down: `api: false` + note) | `lpc.whoami()` reads `lp.lpc.account.summary()` and returns the same fields |
| P3 | M10 | `Credits.test_same_gpu_studio_compute` | `gpu_credits: null`, no `studio_usd`, compute "not readable" (asks the hosted `/v1/machines/credits`) | `credits {ai_usd, studio_usd, gpu_credits, compute_credits}` from `/v1/lpc/account` | one source: the account summary |
| P4 | M10 | `Credits.test_signed_out_same_error` | returns an Info of "not readable" strings that say `lp login` | exit 3 `not_signed_in`, hint `lpc login` | raise an Error with `code = "not_signed_in"` |
| P5 | M10 | `Credits.test_api_down_same_error_with_last_known` | returns "not readable: connection refused" strings | exit 4 `api_unavailable` with the last known numbers | raise `api_unavailable` carrying the last known credits |
| P6 | M10 | `KeysOwn.test_ls_lists_the_same_providers` | `lpc.keys.ls()` is `[]` after `lpc keys own add openai` (reads the account's sealed keys via `lp.ownkeys`) | lists `openai` from the local vault | `lpc.keys.ls()` lists the local own keys (as `lp.lpc.cmd_keys` does) |
| P7 | M10 | `KeysOwn.test_rm_missing_same_code` | `lpc.keys.rm("openai")` needs a sign-in and says `lp login` | local: exit 6 `not_found` | local remove, `not_found` when absent |
| P8 | M10 | `SpacesNotes.test_sdk_spaces_ls` | no `lpc.spaces.ls` | `lpc spaces ls` lists local + shared spaces | `lpc.spaces.ls()` over `lp.lpc.cmd_spaces` (M15) |
| P9 | M10 | `SpacesNotes.test_sdk_spaces_search_finds_the_note` | `lpc.spaces.search` runs `lp spaces search` (public registry spaces): `[]` | searches your notes, finds `local/demo:hello-parity` | search notes like `lpc spaces search` (keep the registry search under another name) |
| P10 | M10 | `SpacesNotes.test_sdk_note_new_then_cli_ls`, `SpacesNotes.test_sdk_note_ls` | no `lpc.note` module | `lpc note new/ls/read/search/edit/comment` | an `lpc.note` module with the same verbs |
| P11 | M4 | `Gen.test_cli_has_dry_run` | `lpc.gen.image(..., dry_run=True)`: who pays + model, nothing made | no `--dry-run`: exit 2 usage | `lpc gen image PROMPT --dry-run --json` (who pays, model, credits estimate) |
| P12 | M10 | `Gen.test_own_key_model_ids_match` | own OpenAI key: picks `gpt-image-1`; `lpc.models("image")` has no own-key rows | offers `own:openai/gpt-image-1-mini`, `own:openai/gpt-image-2` | SDK picks from lpc gen's model table and lists own-key rows |
| P13 | M10 | `OpenReuse.test_missing_folder_same_error_code` | `Error("... is not a folder")`, no code | exit 6 `not_found` | SDK errors carry lpc's exit-code name (`e.code`, from `lp/lpc/out.py` EXIT); true for every SDK error, shown here on `open` |

## Also seen (not separate tests)

- SDK texts still say `lp login` where lpc says `lpc login` (P4, P7).
- Field names differ: SDK `root` vs lpc `folder` (open), SDK `stopped: ["code"]` vs lpc `stopped: [{kind, folder, pid, port}]`.
  The tests normalize these; a shared shape would be nicer for agents.
- `lpc.gen.image` looks for `lp.lpc.gen.image` (the SDK's bridge contract), but lpc gen lives in `lp.lpc.cmd_gen`
  (`generate(kind, ...)`): the bridge never finds it, so the SDK uses its own OpenAI/Replicate path. Part of P12.

## Run

    python -m unittest tests.test_sdk_cli_parity -v

POSIX for the `open` tests (the fake lpws is a shell shim); everything else also runs on Windows.
