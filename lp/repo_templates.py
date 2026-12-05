"""Workflow templates written by `logicpacks init --repo --action` (same text as integrations/github-action/workflows/;
a test keeps them identical). Kept as strings so they work from lp.pyz too."""

WORKFLOWS = {
    ".github/workflows/logicpacks.yml": "# LogicPacks repo check. Untrusted half: runs on pull request code with a READ-ONLY token, no secrets, no account.\n# Rules come from the BASE commit's .logicpacks/rules.yaml, so a PR cannot weaken the rules it is checked against.\nname: logicpacks\non:\n  pull_request:\n    types: [opened, synchronize, reopened, labeled, unlabeled]\npermissions:\n  contents: read\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n        with:\n          fetch-depth: 0\n          persist-credentials: false\n      - uses: Tech-Realm/logicpacks-action@v1\n",
    ".github/workflows/logicpacks-comment.yml": "# LogicPacks findings comment. Trusted half: never checks out or runs PR code; it reads the check run's findings artifact\n# (as data) and writes one comment on the PR.\nname: logicpacks-comment\non:\n  workflow_run:\n    workflows: [logicpacks]\n    types: [completed]\npermissions:\n  actions: read\n  pull-requests: write\njobs:\n  comment:\n    if: github.event.workflow_run.event == 'pull_request'\n    runs-on: ubuntu-latest\n    steps:\n      - uses: Tech-Realm/logicpacks-action/comment@v1\n",
}
