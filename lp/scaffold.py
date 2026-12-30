"""`lp space init` and `lp pack new`: write a valid skeleton."""
import os

from . import yamlish
from .util import LpError

SPEC_TMPL = """# {name}

## Goal
What this pack finishes, in one or two lines.

## Steps
1. ...

## Edge cases
- ...

## Don'ts
- Never print or commit key values; use the env NAMES from pack.yaml.
"""

AGENTS_TMPL = """# How an agent uses this space

1. `lp pack find <words> --space {id}` or browse the packs below.
2. `lp pack use <pack>` prints the pack's SPEC.md and the env NAMES it needs.
3. `lp keys --json` shows whether each needed key is available (masked) before you run anything.
4. Run code through `lp run --pack <pack> -- <command>`: keys arrive as `lp_sealed_*` placeholders and the local
   keyd swaps them on the way out. Never ask the user to paste a key value.
5. `lp pack check <pack>` runs outcome/checks.yaml. The job is done only when every check passes.
"""


def _write(path, text):
    if os.path.exists(path):
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return True


def init_space(root, sid, title, category, owner, visibility="private"):
    os.makedirs(root, exist_ok=True)
    data = {"id": sid, "title": title, "category": category, "visibility": visibility, "owner": owner, "env": []}
    _write(os.path.join(root, "space.yaml"), yamlish.dumps(data).replace("env: null", "env: []") + "\n")
    _write(os.path.join(root, "README.md"), "# %s\n\nCategory: %s. Visibility: %s.\n" % (title, category, visibility))
    _write(os.path.join(root, "AGENTS.md"), AGENTS_TMPL.format(id=sid))
    _write(os.path.join(root, ".gitignore"), ".env\n*.pem\n*.key\n__pycache__/\n")
    return root


def new_pack(root, name, category, summary="TODO: one line on what this pack finishes"):
    from .lint import SLUG
    if not isinstance(name, str) or not SLUG.match(name):     # never a folder outside root (bug r4-packs-push-bad-name-401)
        raise LpError("pack name %r: use a lowercase slug (a-z, 0-9, -; at most 63 characters, starting with a letter or digit). "
                      "Nothing was created." % (str(name)[:80],))
    d = os.path.join(root, name)
    pack = {
        "name": name, "version": "0.1.0", "category": category, "summary": summary,
        "needs": {"env": [], "tools": []}, "tested_with": ["claude-opus-4"], "license": "proprietary",
    }
    txt = yamlish.dumps(pack).replace("needs:\n", "needs:\n") + "\n"
    txt = txt.replace("needs:\n  env: []\n  tools: []", "needs: {env: [], tools: []}")
    _write(os.path.join(d, "pack.yaml"), txt)
    _write(os.path.join(d, "spec", "SPEC.md"), SPEC_TMPL.format(name=name))
    _write(os.path.join(d, "spec", "source.md"), "# Source\n\nRedacted notes this pack was distilled from (no secrets, no customer data).\n")
    _write(os.path.join(d, "code", "README.md"), "Reusable scripts for %s.\n" % name)
    _write(os.path.join(d, "outcome", "checks.yaml"),
           "checks:\n  - name: smoke\n    run: echo ok\n    expect_stdout: ok\nrubric:\n  - The result matches the Goal in spec/SPEC.md.\n")
    _write(os.path.join(d, "refs", "refs.yaml"), "refs: []\n")
    return d
