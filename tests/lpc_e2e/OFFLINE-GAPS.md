# Offline / API-down gaps: triage with owners (1 Jan 2027)

Source: `tests/lpc_e2e/test_e2e_offline.py`. It runs every lpc command against a closed port, a server that never
answers, and a 503 server, signed out and signed in, human and `--json`.
Base: `release/lpc-1.1.0` (c01cddac) merged with `lpc/wf-e2e-offline-degrade` (582baadb), Python 3.12, macOS arm64.

On that base the matrix had **102 xfails** in 6 broad KNOWN_GAPS entries. It also had **19 new failures** that came in with
1.1.0:

- 18 from `lpc share`, which is now real (M7). It was a stub on the suite's old base.
- 1 coverage failure: `lpc gpu` gained the subcommands `ls`, `stop`, `ssh`, `prices` and `connect` (M5).

This triage:

- splits the 6 broad entries into **15 root-cause bugs**, each with one owner;
- gives every bug a small repro test;
- adds FORMS for the new gpu subcommands;
- registers the new share and gpu prices gaps.

The matrix now has 132 xfail cells: the 102, plus 18 share cells, plus 12 gpu prices cells. All other cells pass.

| Bug | Owner | Files | Matrix cells (xfail) | Repro (`test_offline_gap_repros.py`) |
|---|---|---|---|---|
| ~~OFF-01~~ FIXED (lp/lpc/netfetch.py) manifest fetch shows urllib text | M0 | lp/lpc/binaries.py `fetch_manifest` | 24: update + mail, closed/503 | Off01ManifestRawError |
| ~~OFF-02~~ FIXED (lp/lpc/netfetch.py) manifest fetch waits 15 s on a silent server | M0 | lp/lpc/binaries.py `timeout=15` | 12: update + mail, blackhole | Off02ManifestSlow |
| ~~OFF-03~~ FIXED (lp/lpc/netfetch.py) `lpc update` exits 1, not 12 network | M0 | lp/lpc/cmd_update.py | 0 (exit 1 is documented, so the matrix accepts it) | Off03UpdateExitCode |
| ~~OFF-04~~ FIXED (lp/lpc/netfetch.py) cloudflared download shows urllib text | M7 | lp/lpc/cloudflared.py `ensure` | 12: share, closed/503 | Off04CloudflaredPlainError |
| ~~OFF-05~~ FIXED (lp/lpc/netfetch.py) cloudflared download waits 120 s | M7 | lp/lpc/cloudflared.py `_fetch timeout=120` | 6: share, blackhole (killed at 30 s) | Off05CloudflaredInBudget |
| OFF-06 whoami prints `@?` / `Credits: AI ?` | M14a | lp/lpc/cmd_login.py `whoami`, `credits_line` | 6: whoami key, key-warm | Off06WhoamiPlaceholders |
| OFF-07 login "Already signed in as @?", no API word | M14a | lp/lpc/cmd_login.py `do_login` | 12: login key* | Off07LoginAlreadyOffline |
| OFF-08 init signed in never says the API is down | M14a | lp/lpc/cmd_init.py | 12: init key* | Off08InitSignedInOffline |
| OFF-09 gen, fresh: generic "no model" exit 1 to a signed-in user | M4 | FIXED (lpc/wf-off-gen-offline): exit 4 api_unavailable + `lpc keys add <provider>` hint | 0 | tests/lpc_e2e/test_offline_gen.py Off09GenFreshOffline |
| OFF-10 gen waits ~6 s on a 503 | M4 | FIXED: a 0.8 s /v1/health probe on a fresh run; no gateway call when it says down | 0 | test_offline_gen.py Off10Gen503Slow |
| OFF-11 gen, warm: exit 3, not 4 api_unavailable | M4 | FIXED: exit 4, api_unavailable in SPEC exits | 0 | test_offline_gen.py Off11GenWarmExitCode |
| OFF-12 gen --models silent about the API | M4 | FIXED: a note + --json api: false | 0 | test_offline_gen.py Off12GenModelsSilent |
| OFF-13 gpu prices shows the raw 503 body / errno | M5 | FIXED in 1.1.1 (0e46f9c7): plain words, no body/errno | 0 | test_offline_gap_repros.py Off13GpuPricesRaw |
| OFF-14 gpu prices waits 120 s | M5 | FIXED in 1.1.1 (0e46f9c7): 6 s timeout on GET /prices and /config | 0 | test_offline_gap_repros.py Off14GpuPricesHang |
| OFF-15 gpu prices, warm: exit 9, not 4 | M5 | FIXED in 1.1.1 (0e46f9c7): exit 4 api_unavailable | 0 | test_offline_gap_repros.py Off15GpuPricesWarmExit |

Cell counts add up to 140 bug tags over 132 cells. The 8 `gen image|video [503, key|key-json]` cells carry both OFF-09 and
OFF-10.

Update (lpc/wf-off-gen-offline, owner M4): OFF-09..OFF-12 are fixed in lp/lpc/cmd_gen.py. Their KNOWN_GAPS, BUGS entries and
repro classes are gone; the 36 gen cells pass (96 xfail cells left), and tests/lpc_e2e/test_offline_gen.py keeps their checks
(images and videos, closed / 503 / blackhole, fresh and warm).

By owner:

| Owner | Bugs | Cells |
|---|---|---|
| M0 | 3 | 36 |
| M4 | 4 | 44 bug tags (36 cells) |
| M14a | 3 | 30 |
| M7 | 2 | 18 |
| M5 | 3 | 12 |

The full now/want text for each bug is in `offline_gaps.py` (BUGS).

## Fixed since the triage

- OFF-01, OFF-02, OFF-03 (M0): `lp/lpc/netfetch.py` (connect 3 s, first byte 5 s, read idle 10 s, total cap, streaming
  sha256, resume, plain words) is used by `binaries.fetch_manifest` and `download_verified`; `lpc update` exits 12 network
  when the download server cannot be reached. Their KNOWN_GAPS entries, BUGS entries and @gap repros are gone; the checks
  stay as plain regression tests (`Off01ManifestPlainError`, `Off02ManifestInBudget`, `Off03UpdateExitNetwork`).
- OFF-04, OFF-05 (M7): `cloudflared.ensure` downloads through the same `netfetch.download` (sha256 checked while streaming,
  a tampered file is still refused and nothing is run; a broken download resumes). `lpc share` on a closed port or a 503
  says in plain words that GitHub (where cloudflared comes from) cannot be reached, exit 12 network; on a silent server it
  gives up in about 5 s instead of 120 s. Regression tests: `Off04CloudflaredPlainError`, `Off05CloudflaredInBudget`.
- With those plain words the suite's "signed in, says the API is down, so exit 4" rule now looks for the API itself
  (`_says_api_offline`: the words name LogicPacks / the API, or the JSON says api_unavailable / api: false). A download host
  that cannot be reached stays exit 12 network (update, share) or 9 missing_dependency (mail without its binary).

## For the lead: 1.1.0 is affected

OFF-04, OFF-05, OFF-13, OFF-14 and OFF-15 are on the frozen 1.1.0 line (OFF-04/05 fixed on lpc/wf-off-fetch-timeouts, for 1.1.1):

- **OFF-13 shows the 503 server's JSON body to the user.** `lpc gpu prices`, signed in, prints `LogicPacks GPU: {'code':
  'maintenance', 'message': ...}`. This is a HARD kind (raw 503 body, plus the broken `--json` message). It is the only entry
  allowed to cover HARD kinds, through an explicit `"hard"` option. `test_hard_only_where_named` fails if a second entry tries
  the same. Fixing it before the PyPI release is worth considering.
- **OFF-05 (fixed here) and OFF-14 hang** for up to 120 s when the network path is silent.
- **OFF-15 needs a decision.** When signed in and the API is down, should the exit be 4 api_unavailable or 9
  missing_dependency? The triage asks for 4, to match gen and lpc-account.md.

## How the pieces fit

- `offline_gaps.py`: BUGS, where each id has owner, files, now, want and repro.
- `test_e2e_offline.py`: KNOWN_GAPS is a list of entries `(form, mode, variant, bug id, kinds[, options])`.
  - A cell can match several entries. Together they cover only their own problem kinds.
  - HARD kinds (traceback, raw 503, raw JSON, printed key, `--json` shape) always fail unless an entry names them in `"hard"`.
  - Staleness is checked per entry. When an owner fixes one bug, only that bug's entries turn red (`stale_gap`, with the bug
    id and owner in the message). A cell's other bugs stay xfail.
- `test_offline_gap_repros.py`: one class per bug, taking about 55 s for all 15.
  - `setUpClass` runs the real command and checks that it reached the code path. A broken repro is an error, never an xfail.
  - The `@gap("OFF-nn")` test asserts the wanted behaviour. A fix shows up as an unexpected success, which is red under both
    pytest and unittest.
  - `LPC_GAP_SHOW=1` runs them as plain tests, so each one shows why it fails today.
  - `TestRegister` checks that BUGS, the repro classes, the `@gap` markers and the owner-to-file table agree.
  - `test_every_gap_names_a_bug` in the suite checks that every KNOWN_GAPS entry names a registered bug.

## Other changes in the suite

- The gpu subcommands now have FORMS: `ls`, `stop --all`, `ssh gpu-nosuchid`, `prices RTX4090`, `connect vast` (empty
  stdin, so nothing is stored). None of them uses `--yes`, and Vast and the pool point at the dead server, so nothing is
  rented. The ssh id avoids the word "offline", which the offline-sentence regex would have matched.
- `TestGapScoping` was updated for per-bug scoping. It gained tests for several bugs per cell and for the HARD exception.

## Fix workflow for an owner

1. Run `python -m pytest -q tests/lpc_e2e/test_offline_gap_repros.py -k Off07` (your bug). Fix the code until the `@gap` test
   reports an unexpected success.
2. Remove the `@gap` marker, then remove that bug's KNOWN_GAPS entries (the matrix names them as stale), then remove the
   BUGS entry and the repro class. `TestRegister` expects every `Repro` class to have a BUGS entry. To keep the check as a
   regression test, move it into a plain `unittest.TestCase`.
3. Run the whole `tests/lpc_e2e/` folder. It must be green.
