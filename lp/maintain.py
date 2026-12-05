"""Keeping spaces current: lp space sync, lp status, lp docs build, lp pack bump|diff|propose, lp review, lp accept."""
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from . import lint, packs, util, yamlish
from .util import LpError

START = "<!-- lp:generated:start -->"
END = "<!-- lp:generated:end -->"


def git(repo, *args, check=False):
    p = subprocess.run(["git", "-C", repo] + list(args), capture_output=True, text=True)
    if check and p.returncode != 0:
        raise LpError("git %s: %s" % (" ".join(args), (p.stderr or p.stdout).strip()))
    return p


def is_repo(d):
    return git(d, "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"


def space_root(ref):
    if ref and os.path.isfile(os.path.join(ref, "space.yaml")):
        return os.path.abspath(ref)
    for root, sd in packs.local_spaces():
        if not ref or sd.get("id") == ref or os.path.basename(root) == ref:
            return root
    raise LpError("space %r not found locally" % ref)


def pack_space_root(pack_dir):
    d = os.path.dirname(pack_dir)
    while d and d != os.path.dirname(d):
        if os.path.isfile(os.path.join(d, "space.yaml")):
            return d
        d = os.path.dirname(d)
    return None


# ------------------------------------------------------------------ results (check status per version)
def env_fingerprint():
    import platform
    import socket
    raw = "%s|%s|%s|%s" % (platform.system(), platform.machine(), "%d.%d" % sys.version_info[:2], socket.gethostname())
    return platform.system().lower() + "-" + hashlib.sha1(raw.encode()).hexdigest()[:8]


def inputs_fingerprint(extra_env=None):
    items = sorted((k, v) for k, v in (extra_env or {}).items() if k.startswith("LP_IN_"))
    items += sorted((k, v) for k, v in os.environ.items() if k.startswith("LP_IN_") and k not in dict(items))
    return hashlib.sha1(json.dumps(items).encode()).hexdigest()[:10] if items else "default"


def record_results(pack_dir, version, results, route=None, extra_env=None, secs=None):
    """Latest result per version + a run history (for reliability and L4 reproducibility)."""
    import uuid
    p = os.path.join(pack_dir, "outcome", "results.json")
    data = util.load_json(p, {}) or {}
    v = str(version)
    prev = data.get(v) or {}
    run = {"run": "r_" + uuid.uuid4().hex[:10], "ok": bool(results) and all(r["ok"] for r in results),
           "passed": sum(1 for r in results if r["ok"]), "total": len(results),
           "at": datetime.datetime.now().replace(microsecond=0).isoformat(), "route": route,
           "secs": round(secs if secs is not None else sum(r.get("secs") or 0 for r in results), 2),
           "env": env_fingerprint(), "inputs": inputs_fingerprint(extra_env)}
    hist = (prev.get("history") or [])[-49:] + [{k: run[k] for k in ("run", "ok", "at", "route", "secs", "env", "inputs")}]
    ok_runs = [h for h in hist if h["ok"]]
    data[v] = dict(run, at=run["at"][:10], failed=[r["name"] for r in results if not r["ok"]], history=hist,
                   reliability={"ok": len(ok_runs), "total": len(hist)},
                   cost={"compute_secs_avg": round(sum(h["secs"] or 0 for h in hist) / len(hist), 2), "api_usd": None})
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    return data[v]


def check_status(pack_dir, version):
    try:
        from . import verify
        lv = verify.level(pack_dir, version)
        r = lv["checks"]
        if r:
            return "%s %s · %d/%d%s · reliability %d/%d%s" % (
                lv["code"], lv["name"], r["passed"], r["total"], (" via " + r["route"]) if r.get("route") else "",
                lv["reliability"]["ok"], lv["reliability"]["total"],
                (" · approved by " + ", ".join(lv["approvals"])) if lv["approvals"] else "")
        return "L0 catalogued"
    except Exception:
        pass
    r = (util.load_json(os.path.join(pack_dir, "outcome", "results.json"), {}) or {}).get(str(version))
    if not r:
        return "not run"
    s = ("pass %d/%d (%s)" if r["ok"] else "FAIL %d/%d (%s)") % (r["passed"], r["total"], r["at"])
    return s + (" via %s" % r["route"] if r.get("route") else "")


# ------------------------------------------------------------------ docs build
def _goal(pack_dir):
    try:
        with open(os.path.join(pack_dir, "spec", "SPEC.md"), encoding="utf-8") as f:
            t = f.read()
    except OSError:
        return ""
    m = re.search(r"^#{1,6}\s+goals?\s*:?\s*$\n(.*?)(?=^#{1,6}\s|\Z)", t, re.M | re.I | re.S)
    return " ".join(m.group(1).split())[:300] if m else ""


def _pack_rows(root):
    rows = []
    for p in lint.find_packs(root):
        try:
            d = yamlish.load_file(os.path.join(p, "pack.yaml")) or {}
        except Exception:
            continue
        needs = d.get("needs") if isinstance(d.get("needs"), dict) else {}
        wf = None
        if os.path.isfile(os.path.join(p, "workflow.yaml")):
            try:
                wf = [s.get("use") for s in (yamlish.load_file(os.path.join(p, "workflow.yaml")) or {}).get("steps") or []]
            except Exception:
                wf = []
        rows.append({"name": d.get("name") or os.path.basename(p), "version": str(d.get("version")), "category": d.get("category") or "-",
                     "summary": d.get("summary") or "", "env": needs.get("env") or [], "tools": needs.get("tools") or [],
                     "tested_with": d.get("tested_with") or [], "rel": os.path.relpath(p, root).replace(os.sep, "/"),
                     "status": check_status(p, d.get("version")), "goal": _goal(p), "workflow": wf})
    return sorted(rows, key=lambda r: (r["category"], r["name"]))


def _md_cell(s):
    return str(s).replace("|", "\\|").replace("\n", " ")


def readme_block(sd, rows):
    out = ["## Packs", ""]
    if not rows:
        out.append("_No packs yet._")
    cats = []
    for r in rows:
        if r["category"] not in cats:
            cats.append(r["category"])
    for c in cats:
        out += ["### %s" % c, "", "| Pack | Version | Summary | Keys (env names) | Checks |", "|---|---|---|---|---|"]
        for r in [x for x in rows if x["category"] == c]:
            out.append("| [%s](%s/)%s | %s | %s | %s | %s |" % (r["name"], r["rel"], " (workflow)" if r["workflow"] is not None else "",
                                                             r["version"], _md_cell(r["summary"]), ", ".join(r["env"]) or "-", r["status"]))
        out.append("")
    env = sd.get("env") or []
    names = [e.get("name") if isinstance(e, dict) else e for e in env]
    out.append("Keys this space uses (names only; values stay in each user's vault): %s" % (", ".join(n for n in names if n) or "none"))
    out.append("")
    out.append("Generated by `lp docs build` from space.yaml, pack.yaml and SPEC.md. Edit outside the markers.")
    return "\n".join(out)


def agents_block(sd, rows):
    sid = sd.get("id")
    return "\n".join([
        "## Using this space (for agents)", "",
        "1. `lp pack find <words> --space %s` or pick from INDEX.md." % sid,
        "2. `lp pack use %s/<pack>`: prints SPEC.md and whether each needed key is ready (masked)." % sid,
        "3. `lp keys --json`: check key availability before running. Never ask the user to paste a key value.",
        "4. `lp run --pack <pack> -- <command>`: keys arrive as `lp_sealed_*` placeholders; keyd swaps them on the way out.",
        "5. `lp pack check %s/<pack>`: the job is done only when every check passes." % sid,
        "6. Workflows: `lp workflow run %s/<pack>` runs each step and stops at the first failing check." % sid,
        "7. Changes: edit, `lp pack bump <pack> patch -m \"why\"`, then `lp space sync` (or `lp pack propose` if you can't push).",
        "", "Packs: %d. Full list with goals: INDEX.md." % len(rows)])


def index_doc(sd, rows):
    out = ["# %s: pack index" % (sd.get("title") or sd.get("id")), "",
           "Space `%s` · category %s · visibility %s · owner %s" % (sd.get("id"), sd.get("category"), sd.get("visibility"), sd.get("owner")), ""]
    cats = []
    for r in rows:
        if r["category"] not in cats:
            cats.append(r["category"])
    for c in cats:
        out += ["## %s" % c, ""]
        for r in [x for x in rows if x["category"] == c]:
            out += ["### %s %s" % (r["name"], r["version"]), "", r["summary"], ""]
            if r["goal"]:
                out += ["Goal: %s" % r["goal"], ""]
            out.append("- path: `%s/`" % r["rel"])
            out.append("- keys: %s" % (", ".join(r["env"]) or "none"))
            out.append("- tools: %s" % (", ".join(r["tools"]) or "none"))
            out.append("- tested with: %s" % (", ".join(map(str, r["tested_with"])) or "-"))
            out.append("- checks: %s" % r["status"])
            if r["workflow"] is not None:
                out.append("- workflow steps: %s" % (" → ".join(map(str, r["workflow"])) or "-"))
            out.append("")
    return "\n".join(out)


def replace_block(text, block):
    gen = "%s\n%s\n%s" % (START, block.rstrip(), END)
    if START in text and END in text and text.index(START) < text.index(END):
        a = text.index(START)
        b = text.index(END) + len(END)
        return text[:a] + gen + text[b:]
    return text.rstrip() + ("\n\n" if text.strip() else "") + gen + "\n"


def _write_if_changed(p, text):
    try:
        with open(p, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return True


def docs_build(root):
    sd = yamlish.load_file(os.path.join(root, "space.yaml")) or {}
    rows = _pack_rows(root)
    changed = []
    for name, block in (("README.md", readme_block(sd, rows)), ("AGENTS.md", agents_block(sd, rows))):
        p = os.path.join(root, name)
        try:
            with open(p, encoding="utf-8") as f:
                cur = f.read()
        except OSError:
            cur = "# %s\n" % (sd.get("title") or sd.get("id")) if name == "README.md" else "# How an agent uses this space\n"
        if _write_if_changed(p, replace_block(cur, block)):
            changed.append(name)
    idx = "%s\n%s\n%s\n" % (START, index_doc(sd, rows).rstrip(), END)
    if _write_if_changed(os.path.join(root, "INDEX.md"), idx):
        changed.append("INDEX.md")
    return changed


def cmd_docs_build(a):
    roots = [space_root(a.space)] if a.space else [r for r, _ in packs.local_spaces()]
    if not a.space and os.path.isfile("space.yaml"):
        roots = [os.path.abspath(".")]
    for r in roots:
        ch = docs_build(r)
        if not a.quiet:
            print("%s: %s" % (r, ", ".join(ch) if ch else "up to date"))
    return 0


# ------------------------------------------------------------------ hooks
def lp_shell_cmd():
    from . import keyd
    cmd = keyd.lp_command()
    if cmd[1:2] == ["-m"]:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return 'PYTHONPATH="%s${PYTHONPATH:+:$PYTHONPATH}" "%s" -m lp' % (root, cmd[0])
    return " ".join('"%s"' % c for c in cmd)


PRE_COMMIT = """#!/bin/sh
# installed by lp: regenerate docs, lint the space, block secret values
LP=${LP_CMD:-%(lp)s}
# /usr/bin/lp on macOS/Linux is the print command: only use a PATH lp that answers "lp <version>"
[ -z "$LP_CMD" ] && logicpacks --version 2>/dev/null | grep -q "^lp [0-9]" && LP=logicpacks
root=$(git rev-parse --show-toplevel)
if [ -f "$root/space.yaml" ]; then
  eval $LP docs build \\"$root\\" --quiet && git add "$root/README.md" "$root/AGENTS.md" "$root/INDEX.md" 2>/dev/null
  eval $LP pack lint \\"$root\\" >/dev/null 2>&1 || { eval $LP pack lint \\"$root\\"; echo "lp: lint failed, commit blocked" >&2; exit 1; }
fi
eval $LP scan --staged || { echo "lp scan: secret-looking value staged; commit blocked (false positive: add 'lp-scan: allow' on the line)" >&2; exit 1; }
"""

PRE_PUSH = """#!/bin/sh
# installed by lp: refresh the registry index (metadata only) after a push; never blocks the push
LP=${LP_CMD:-%(lp)s}
[ -z "$LP_CMD" ] && logicpacks --version 2>/dev/null | grep -q "^lp [0-9]" && LP=logicpacks
root=$(git rev-parse --show-toplevel)
[ -f "$root/space.yaml" ] && ( sleep 3; eval $LP space publish \\"$root\\" --quiet >/dev/null 2>&1 ) &
exit 0
"""


def install_hooks(repo):
    gd = git(repo, "rev-parse", "--git-dir", check=True).stdout.strip()
    if not os.path.isabs(gd):
        gd = os.path.join(repo, gd)
    hooks = os.path.join(gd, "hooks")
    os.makedirs(hooks, exist_ok=True)
    out = []
    for name, body in (("pre-commit", PRE_COMMIT), ("pre-push", PRE_PUSH)):
        p = os.path.join(hooks, name)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                cur = f.read()
            if "installed by lp" not in cur:
                os.replace(p, p + ".bak")
        with open(p, "w", newline="\n", encoding="utf-8") as f:
            f.write(body % {"lp": lp_shell_cmd()})
        os.chmod(p, 0o755)
        out.append(p)
    return out


# ------------------------------------------------------------------ status + sync
def _ahead_behind(repo):
    p = git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    if p.returncode != 0:
        return None, None
    a, b = p.stdout.split()
    return int(a), int(b)


def _dirty_packs(repo):
    p = git(repo, "status", "--porcelain")
    files = [l[3:].strip().strip('"') for l in p.stdout.splitlines() if l.strip()]
    packs_ = set()
    other = []
    for f in files:
        d = os.path.join(repo, f)
        cur = os.path.dirname(d) if not os.path.isdir(d) else d
        found = None
        while cur.startswith(repo) and cur != repo:
            if os.path.isfile(os.path.join(cur, "pack.yaml")):
                found = os.path.basename(cur)
                break
            cur = os.path.dirname(cur)
        (packs_.add(found) if found else other.append(f))
    return sorted(packs_), other


def space_status(root, fetch=True):
    from . import scan
    sd = yamlish.load_file(os.path.join(root, "space.yaml")) or {}
    st = {"space": sd.get("id"), "path": root, "git": is_repo(root)}
    if st["git"]:
        if fetch:
            git(root, "fetch", "-q")
        st["ahead"], st["behind"] = _ahead_behind(root)
        st["dirty_packs"], st["dirty_other"] = _dirty_packs(root)
        st["branch"] = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    rep, _ = lint.lint(root)
    st["lint"] = {"ok": rep.ok, "errors": len(rep.errors), "warnings": len(rep.warnings), "packs": len(rep.packs)}
    st["secrets"] = len(scan.scan_paths([root]))
    return st


def cmd_status(a):
    roots = [space_root(a.space)] if a.space else [r for r, _ in packs.local_spaces()]
    res = [space_status(r, fetch=not a.no_fetch) for r in roots]
    if a.json:
        print(json.dumps({"spaces": res}, indent=2))
        return 0
    if not res:
        print("no local spaces (lp space clone <id>, or set LP_SPACES_PATH)")
    for s in res:
        g = ("ahead %s behind %s" % (s.get("ahead"), s.get("behind"))) if s.get("ahead") is not None else ("no upstream" if s["git"] else "not a git repo")
        dirty = (" | uncommitted packs: %s" % ", ".join(s["dirty_packs"])) if s.get("dirty_packs") else ""
        print("%-26s %-22s lint %s (%d packs, %d err, %d warn) | secrets %d%s" % (
            s["space"], g, "ok" if s["lint"]["ok"] else "FAIL", s["lint"]["packs"], s["lint"]["errors"], s["lint"]["warnings"],
            s["secrets"], dirty))
    return 0


LP_WRITTEN = re.compile(r"(^|/)outcome/results\.json$")


def _set_aside_lp_files(root):
    """Tracked files lp writes itself (outcome/results.json after `pack check`): remember them and reset them so a
    fast-forward can go through; _restore_lp_files merges them back (local results win for the versions run here)."""
    saved = {}
    for line in git(root, "status", "--porcelain", "--untracked-files=no").stdout.splitlines():
        path = line[3:].strip()
        if LP_WRITTEN.search(path):
            try:
                saved[path] = open(os.path.join(root, path), encoding="utf-8").read()
            except OSError:
                continue
            git(root, "checkout", "--", path)
    return saved


def _restore_lp_files(root, saved):
    for path, text in saved.items():
        p = os.path.join(root, path)
        try:
            mine = json.loads(text)
        except ValueError:
            continue
        theirs = util.load_json(p, {}) or {}
        theirs.update(mine)
        util.save_json(p, theirs)


def sync_space(root, push=True, publish=True):
    rep = {"space": os.path.basename(root), "path": root, "actions": [], "ok": True}
    if not is_repo(root):
        rep.update(ok=False, why="not a git repo")
        return rep
    f = git(root, "fetch", "-q")
    if f.returncode != 0:
        rep.update(ok=False, why="fetch failed: %s" % f.stderr.strip())
        return rep
    ahead, behind = _ahead_behind(root)
    if ahead is None:
        rep.update(ok=False, why="branch has no upstream")
        return rep
    if behind:
        if ahead:
            clean = git(root, "status", "--porcelain", "--untracked-files=no").stdout.strip() == ""
            if not clean:
                rep.update(ok=False, why="diverged (%d local, %d upstream commits) with uncommitted changes: commit or stash, then lp space sync" % (ahead, behind))
                return rep
            r = git(root, "rebase", "@{u}")
            if r.returncode != 0:
                git(root, "rebase", "--abort")
                conflicts = git(root, "diff", "--name-only", "HEAD", "@{u}").stdout.split()
                rep.update(ok=False, why="conflict rebasing %d local commit(s) onto upstream; nothing changed (rebase aborted). "
                                         "Files touched on both sides include: %s. Resolve by hand: git pull --rebase" % (ahead, ", ".join(conflicts[:8])))
                return rep
            rep["actions"].append("rebased %d local commit(s) onto %d upstream" % (ahead, behind))
        else:
            saved = _set_aside_lp_files(root)   # check results lp itself wrote must not block updates
            r = git(root, "merge", "--ff-only", "-q", "@{u}")
            _restore_lp_files(root, saved)
            if saved:
                rep["actions"].append("kept your local check results (%d file(s)) across the update" % len(saved))
            if r.returncode != 0:
                rep.update(ok=False, why="fast-forward blocked by local edits: %s (nothing overwritten; commit or stash them)" %
                           (r.stderr.strip().splitlines() or [""])[0])
                return rep
            rep["actions"].append("pulled %d commit(s)" % behind)
    ahead, behind = _ahead_behind(root)
    if push and ahead:
        r = git(root, "push", "-q")
        if r.returncode != 0:
            low = r.stderr.lower()
            why = "no write access: use lp pack propose <pack> -m ..." if ("403" in low or "denied" in low or "permission" in low) else r.stderr.strip()
            rep.update(ok=False, why="push failed: %s" % why)
            return rep
        rep["actions"].append("pushed %d commit(s)" % ahead)
    if publish and (rep["actions"]):
        try:
            from . import client
            if client.have_identity():
                packs.publish_root(root, quiet=True)
                rep["actions"].append("registry index refreshed")
        except Exception as e:
            rep["actions"].append("registry not refreshed (%s)" % e)
    if not rep["actions"]:
        rep["actions"].append("up to date")
    return rep


def cmd_sync(a):
    if a.all or not a.space:
        roots = [r for r, _ in packs.local_spaces() if is_repo(r)]
    else:
        roots = [space_root(a.space)]
    if a.all or not a.space:
        roots = [r for r, _ in packs.local_spaces()]
    bad = 0
    for r in roots:
        has_remote = is_repo(r) and bool(git(r, "remote").stdout.strip())
        if os.path.exists(os.path.join(r, ".lp-bundle.json")) and not has_remote:
            from . import simple
            meta = (util.load_json(os.path.join(r, ".lp-bundle.json"), {}) or {}).get("_meta") or {}
            if meta.get("owner") and meta.get("owner") != util.config().get("handle"):
                rep = simple.sync_bundle_space(r)
            else:
                rep = {"space": os.path.basename(r), "ok": True, "actions": ["yours, kept current by lp push"]}
        elif not has_remote:
            rep = {"space": os.path.basename(r), "ok": True, "actions": ["local only (no git remote)"]}
        else:
            rep = sync_space(r, push=not a.no_push)
        if rep["ok"]:
            print("%-26s %s" % (rep["space"], "; ".join(rep["actions"])))
        else:
            bad += 1
            print("%-26s STOPPED: %s" % (rep["space"], rep["why"]))
    return 1 if bad else 0


# ------------------------------------------------------------------ bump / diff
def vtuple(v):
    m = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", str(v))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else (0, 0, 0)


def vtuple_ge(a, b):
    return vtuple(a) >= vtuple(b)


def bump_version(v, part):
    m = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", str(v))
    if not m:
        raise LpError("version %r is not x.y.z" % v)
    a, b, c = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if part == "major":
        return "%d.0.0" % (a + 1)
    if part == "minor":
        return "%d.%d.0" % (a, b + 1)
    return "%d.%d.%d" % (a, b, c + 1)


def cmd_bump(a):
    pdir = packs.resolve_pack(a.pack)
    py = os.path.join(pdir, "pack.yaml")
    with open(py, encoding="utf-8") as f:
        text = f.read()
    d = yamlish.loads(text)
    old = str(d.get("version"))
    new = bump_version(old, a.part)
    text2, n = re.subn(r"(?m)^version:\s*.*$", "version: %s" % new, text, count=1)
    if not n:
        raise LpError("no top-level version: line in pack.yaml")
    with open(py, "w", encoding="utf-8", newline="\n") as f:
        f.write(text2)
    cl = os.path.join(pdir, "CHANGELOG.md")
    try:
        with open(cl, encoding="utf-8") as f:
            cur = f.read()
    except OSError:
        cur = "# Changelog\n"
    entry = "## %s - %s\n\n- %s\n" % (new, datetime.date.today().isoformat(), a.message)
    if cur.startswith("# Changelog"):
        head, _, rest = cur.partition("\n")
        cur = head + "\n\n" + entry + ("\n" + rest.lstrip("\n") if rest.strip() else "")
    else:
        cur = "# Changelog\n\n" + entry + "\n" + cur
    with open(cl, "w", encoding="utf-8", newline="\n") as f:
        f.write(cur.rstrip() + "\n")
    print("%s %s -> %s" % (d.get("name"), old, new))
    res = []
    if not a.no_check:
        rep, _ = lint.lint(pdir)
        if not rep.ok:
            print(rep.text())
        from . import routes as routemod
        chosen, sts = routemod.pick(d, getattr(a, "route", None))
        res, _ = packs.run_checks(pdir, use_keys=True, extra_env={"LP_ROUTE": chosen["id"]} if chosen else None,
                                  env_names=chosen["needs"]["env"] if chosen else None)
    r = record_results(pdir, new, res, route=chosen["id"] if (not a.no_check and chosen) else None) if not a.no_check else None
    root = pack_space_root(pdir)
    if root:
        docs_build(root)
    if r is not None:
        print("checks for %s: %s" % (new, "PASS %d/%d" % (r["passed"], r["total"]) if r["ok"] else "FAIL %d/%d (%s)" % (r["passed"], r["total"], ", ".join(r["failed"]))))
    if a.commit and root and is_repo(root):
        git(root, "add", "-A", pdir, os.path.join(root, "README.md"), os.path.join(root, "AGENTS.md"), os.path.join(root, "INDEX.md"))
        c = git(root, "commit", "-q", "-m", "%s %s: %s" % (d.get("name"), new, a.message))
        print("committed" if c.returncode == 0 else "commit failed: %s" % (c.stderr or c.stdout).strip())
    return 0 if (r is None or r["ok"]) else 1


def _version_commits(root, pdir):
    rel = os.path.relpath(os.path.join(pdir, "pack.yaml"), root).replace(os.sep, "/")
    out = {}
    for sha in git(root, "log", "--format=%H", "--", rel).stdout.split():
        t = git(root, "show", "%s:%s" % (sha, rel)).stdout
        try:
            v = str((yamlish.loads(t) or {}).get("version"))
        except Exception:
            continue
        out.setdefault(v, sha)  # newest commit having that version
    return out


def cmd_diff(a):
    m = re.match(r"^(.+?)@([^.]+(?:\.[^.]+)*?)\.\.(.+)$", a.spec)
    if not m:
        raise LpError("usage: lp pack diff <pack>@<a>..<b>")
    pdir = packs.resolve_pack(m.group(1))
    root = pack_space_root(pdir) or pdir
    if not is_repo(root):
        raise LpError("pack is not in a git repo")
    vc = _version_commits(root, pdir)
    va, vb = m.group(2), m.group(3)
    for v in (va, vb):
        if v not in vc and v not in ("HEAD", "working"):
            raise LpError("version %s not found in history (have: %s)" % (v, ", ".join(sorted(vc)) or "none"))
    rel = os.path.relpath(pdir, root)
    args = ["diff", vc[va]] + ([vc[vb]] if vb not in ("working",) else []) + ["--", rel]
    if vb == "HEAD":
        args = ["diff", vc[va], "HEAD", "--", rel]
    p = git(root, *args)
    sys.stdout.write(p.stdout or "(no changes)\n")
    return 0


# ------------------------------------------------------------------ propose / review / accept
def _gh():
    return shutil.which("gh")


def _origin_slug(root):
    url = git(root, "remote", "get-url", "origin").stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
    return m.group(1) if m else None


def cmd_propose(a):
    from . import scan
    pdir = packs.resolve_pack(a.pack)
    root = pack_space_root(pdir)
    if not root or not is_repo(root):
        raise LpError("pack is not inside a cloned space repo")
    rep, _ = lint.lint(pdir)
    if not rep.ok:
        print(rep.text())
        raise LpError("pack does not lint; not proposed")
    if scan.scan_paths([pdir]):
        raise LpError("secret-looking values in the pack; not proposed (lp scan)")
    name = os.path.basename(pdir)
    base = git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    branch = "lp/propose/%s-%s" % (name, datetime.datetime.now().strftime("%Y%m%d%H%M%S"))
    git(root, "checkout", "-q", "-b", branch, check=True)
    try:
        git(root, "add", "-A", pdir)
        c = git(root, "commit", "-q", "-m", "propose %s: %s" % (name, a.message))
        if c.returncode != 0 and "nothing to commit" not in (c.stdout + c.stderr):
            raise LpError("commit failed: %s" % (c.stderr or c.stdout).strip())
        if git(root, "rev-list", "--count", "%s..HEAD" % base).stdout.strip() in ("", "0"):
            raise LpError("no changes in %s to propose" % name)
        slug = _origin_slug(root)
        if _gh() and slug:
            push = git(root, "push", "-q", "-u", "origin", branch)
            head = branch
            if push.returncode != 0:
                f = subprocess.run(["gh", "repo", "fork", slug, "--remote", "--remote-name", "lp-fork"], cwd=root, capture_output=True, text=True)
                push = git(root, "push", "-q", "-u", "lp-fork", branch)
                if push.returncode != 0:
                    raise LpError("could not push the proposal branch: %s" % push.stderr.strip())
                me = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True).stdout.strip()
                head = "%s:%s" % (me, branch)
            pr = subprocess.run(["gh", "pr", "create", "--repo", slug, "--base", base, "--head", head,
                                 "--title", "%s: %s" % (name, a.message), "--body", "Proposed with `lp pack propose`. Accept with `lp accept`."],
                                cwd=root, capture_output=True, text=True)
            if pr.returncode != 0:
                raise LpError("gh pr create failed: %s" % pr.stderr.strip())
            print("proposed as PR: %s" % pr.stdout.strip())
            return 0
        from . import client
        patch = git(root, "format-patch", "--stdout", "%s..HEAD" % base).stdout
        sd = yamlish.load_file(os.path.join(root, "space.yaml")) or {}
        r = client.Registry().post("/v1/proposals", {"space": sd.get("id"), "pack": name, "message": a.message, "patch": patch})
        print("proposal %s recorded in the registry for %s (owner reviews with lp review)" % (r["id"], sd.get("id")))
        return 0
    finally:
        git(root, "checkout", "-q", base)


def cmd_review(a):
    out = []
    for root, sd in packs.local_spaces():
        if a.space and sd.get("id") != a.space:
            continue
        slug = _origin_slug(root) if is_repo(root) else None
        if _gh() and slug:
            p = subprocess.run(["gh", "pr", "list", "--repo", slug, "--json", "number,title,author,headRefName,url"],
                               capture_output=True, text=True)
            if p.returncode == 0:
                for pr in json.loads(p.stdout or "[]"):
                    out.append({"id": "pr:%s/%d" % (sd.get("id"), pr["number"]), "space": sd.get("id"), "title": pr["title"],
                                "by": (pr.get("author") or {}).get("login"), "url": pr["url"]})
    try:
        from . import client
        if client.have_identity():
            for p in client.Registry().get("/v1/proposals", auth=True).get("proposals", []):
                if (not a.space or p["space"] == a.space) and p["status"] == "open":
                    out.append({"id": p["id"], "space": p["space"], "title": "%s: %s" % (p["pack"], p["message"]), "by": p["author"]})
    except Exception as e:
        sys.stderr.write("lp: registry proposals not listed (%s)\n" % e)
    if a.json:
        print(json.dumps({"proposals": out}, indent=2))
    else:
        if not out:
            print("no open proposals")
        for p in out:
            print("%-28s %-20s %-14s %s" % (p["id"], p["space"], p.get("by") or "-", p["title"]))
    return 0


def cmd_accept(a):
    pid = a.id
    if pid.startswith("pr:"):
        sid, num = pid[3:].rsplit("/", 1)
        root = space_root(sid)
        slug = _origin_slug(root)
        p = subprocess.run(["gh", "pr", "merge", num, "--repo", slug, "--merge"], capture_output=True, text=True)
        if p.returncode != 0:
            raise LpError("gh pr merge failed: %s" % p.stderr.strip())
        rep = sync_space(root)
        print("merged PR #%s into %s; %s" % (num, sid, "; ".join(rep.get("actions", [])) or rep.get("why")))
        return 0
    from . import client, scan
    if re.match(r"^i_[0-9a-f]{6,}$", pid):   # an invite id (lp invites): same as lp invite accept <id>
        from .cli import build_parser
        ns = build_parser().parse_args(["invite", "accept", pid])
        return ns.fn(ns)
    prop = client.Registry().get("/v1/proposals/" + pid, auth=True)
    root = space_root(prop["space"])
    if scan.find_secrets(prop["patch"]):
        raise LpError("proposal patch contains secret-looking values; rejected")
    p = subprocess.run(["git", "-C", root, "am", "-q", "--3way"], input=prop["patch"], capture_output=True, text=True)
    if p.returncode != 0:
        git(root, "am", "--abort")
        raise LpError("patch does not apply cleanly: %s" % p.stderr.strip()[:300])
    rep, _ = lint.lint(root)
    if not rep.ok:
        git(root, "reset", "-q", "--hard", "HEAD~%d" % max(1, prop["patch"].count("\nSubject: ")))
        raise LpError("accepted patch breaks lint; reverted")
    client.Registry().post("/v1/proposals/%s/status" % pid, {"status": "accepted"})
    docs_build(root)
    print("applied proposal %s to %s (commit it with your next sync: lp space sync)" % (pid, prop["space"]))
    return 0
