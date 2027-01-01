"""Pack init for `lpc`: the first open of a folder without .logicpacks/ sets it up as a LogicPacks repo pack with lp's local
rules-only analyzer (lp/repo.py init_repo: detect the stack, write .logicpacks/, the AGENTS.md block, the CLAUDE.md pointer,
.gitignore lines). No network, no account. `lpws hub` runs it and shows what it wrote.

    python -m lp.lpc.packinit [--json] [--force] DIR

--json prints one line: {"ok", "root", "stack", "services", "protected", "wrote": [paths relative to DIR], "backup", "undo"}
or {"ok": false, "error"} (exit 1). A folder that is a pack already: {"ok": true, "already": true} (exit 0).

`lpc init` (M14a, cmd_init.py) calls ensure(folder) -> {"created": bool, "wrote": [paths], "skipped_reason"?: str}.
"""
import json
import os
import sys

TOP = ("AGENTS.md", "CLAUDE.md", ".gitignore", "PACK.md")


def _snapshot(root):
    snap = {}
    for rel in TOP:
        p = os.path.join(root, rel)
        snap[rel] = os.path.getmtime(p) if os.path.isfile(p) else None
    return snap


def _walk(root, sub):
    out = []
    base = os.path.join(root, sub)
    for d, dirs, files in os.walk(base):
        dirs[:] = sorted(x for x in dirs if x != ".state")
        for f in sorted(files):
            out.append(os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/"))
    return out


def init(root, force=False):
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        return {"ok": False, "error": "no such folder: %s" % root}
    if os.path.isfile(os.path.join(root, ".logicpacks", "pack.yaml")) and not force:
        return {"ok": True, "already": True, "root": root, "wrote": []}
    from .. import repo
    from ..util import LpError
    before = _snapshot(root)
    try:
        res = repo.init_repo(root, force=force, quiet=True)
    except LpError as e:
        return {"ok": False, "error": str(e)}
    except FileNotFoundError as e:   # no git on this computer: say so plainly
        return {"ok": False, "error": "Pack init needs git on this computer (%s)." % (e.filename or e)}
    after = _snapshot(root)
    wrote = _walk(root, ".logicpacks") + [rel for rel in TOP if after[rel] is not None and after[rel] != before[rel]]
    return {"ok": True, "root": root, "stack": res.get("stack"), "services": res.get("services") or [],
            "protected": res.get("protected") or [], "wrote": wrote, "backup": res.get("backup"),
            "undo": "logicpacks init --repo --undo"}


def ensure(folder):
    """For `lpc init`: set the folder up once. {created, wrote, skipped_reason?}; never raises."""
    try:
        r = init(folder)
    except Exception as e:
        r = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    if r.get("ok") and not r.get("already"):
        return {"created": True, "wrote": r.get("wrote") or [], "stack": r.get("stack"), "undo": r.get("undo")}
    out = {"created": False, "wrote": []}
    out["skipped_reason"] = "already a pack" if r.get("already") else r.get("error") or "pack init failed"
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    force = "--force" in argv
    rest = [a for a in argv if not a.startswith("--")]
    root = rest[0] if rest else "."
    try:
        r = init(root, force=force)
    except Exception as e:   # the hub shows this line; never a traceback
        r = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    if as_json:
        print(json.dumps(r))
    elif r.get("ok"):
        print("already a pack" if r.get("already") else "set up as a pack: " + ", ".join(r["wrote"]))
    else:
        print(r["error"], file=sys.stderr)
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
