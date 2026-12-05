# LogicPacks repo check (GitHub Action)

Checks every pull request against the repo's `.logicpacks/rules.yaml` ([Pack Protocol](https://github.com/Tech-Realm/pack-protocol)
section 12, "repo packs"), read from the **base** commit so a PR cannot weaken the rules it is checked against.

Findings: protected paths (`no-touch` fails; `maintainer-review` needs the `logicpacks:approved` label from a maintainer),
forbidden changes (lockfile, new dependency, regex on added lines), limits, `.logicpacks/` changes, secret-looking values on
added lines (shown masked only) and stale Super Skill references.

No secrets, no LogicPacks account, nothing sent anywhere: it installs `logicpacks` from PyPI (pinned) and runs
`logicpacks repo check` on the checked-out commits.

## Use

`logicpacks init --repo --action` writes both workflows, or copy them from [workflows/](workflows):

```yaml
# .github/workflows/logicpacks.yml  (untrusted: PR code, read-only token)
on:
  pull_request:
    types: [opened, synchronize, reopened, labeled, unlabeled]
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: {fetch-depth: 0, persist-credentials: false}
      - uses: Tech-Realm/logicpacks-cli/integrations/github-action@v1
```

```yaml
# .github/workflows/logicpacks-comment.yml  (trusted: never checks out PR code)
on:
  workflow_run:
    workflows: [logicpacks]
    types: [completed]
permissions:
  actions: read
  pull-requests: write
jobs:
  comment:
    if: github.event.workflow_run.event == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - uses: Tech-Realm/logicpacks-cli/integrations/github-action/comment@v1
```

## Why two workflows

Pull requests from forks must never run with a write token. The check runs on `pull_request` (read-only token, no secrets)
and uploads its findings as an artifact. The comment job runs on `workflow_run` with `pull-requests: write`, but it never
checks out or executes PR code: it downloads the artifact, treats it as data (size cap, no @mentions, no HTML), matches the
PR from the run's head commit, and creates or updates one comment. `pull_request_target` is not used.

## Inputs

| input | default | |
|---|---|---|
| `lp-version` | pinned per release | logicpacks version from PyPI |
| `lp-sha256` | pinned per release | wheel hash (`pip --require-hashes`) |
| `lp-spec` | | testing: a pip requirement or wheel URL instead |
| `base` | the PR's base sha | |
| `head` | `HEAD` | |
| `approved-label` | `logicpacks:approved` | |
| `fail-on` | `fail` | `failures` lets needs-approval pass (warning only) |

Output: `verdict` = `pass` / `needs-approval` / `fail`.

## Releases

`v1` is a moving tag. Roll back by moving it to the previous commit: `git tag -f v1 <previous> && git push -f origin v1`.

Licence: Apache-2.0.
