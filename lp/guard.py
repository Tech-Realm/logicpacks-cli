"""`logicpacks guard`: local guardrails from .logicpacks/rules.yaml (opt-in).

  logicpacks guard install            git pre-commit hook: `logicpacks guard pre-commit` (blocks no-touch paths, forbidden changes,
                                      secrets; prints each rule's why). An existing pre-commit hook keeps running first.
  logicpacks guard install --claude   also a project .claude/settings.json PreToolUse hook: Claude Code is denied Edit/Write on
                                      no-touch paths and asked first on maintainer-review paths.
  logicpacks guard uninstall [--claude]
Rules are read from HEAD (the committed rules), so an edit to rules.yaml in the same change does not weaken them.
"""
import json
import os
import stat
import sys

from . import rules as rulesmod
from .util import LpError

HOOK_MARK = "# logicpacks guard"
EDIT_TOOLS = "Edit|Write|MultiEdit|NotebookEdit"


def _lp_cmd_str():
    """The lp that installed the hook (absolute), with its package on PYTHONPATH when it runs from source."""
    try:
        from .keyd import lp_command
        cmd = " ".join("'%s'" % c.replace("'", "'\\''") for c in lp_command())
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if ".pyz" not in root:
            cmd = "PYTHONPATH='%s'${PYTHONPATH:+%s$PYTHONPATH} %s" % (root.replace("'", "'\\''"), os.pathsep, cmd)
        return cmd
    except Exception:
        return "logicpacks"


def _hooks_dir(root):
    d = rulesmod.git(root, "rev-parse", "--git-path", "hooks").strip()
    return d if os.path.isabs(d) else os.path.join(root, d)


def install(root=".", claude=False):
    root = rulesmod.repo_root(root)
    if not root:
        raise LpError("not a git repo")
    hd = _hooks_dir(root)
    os.makedirs(hd, exist_ok=True)
    hook = os.path.join(hd, "pre-commit")
    done = []
    cur = open(hook, encoding="utf-8").read() if os.path.isfile(hook) else ""
    if HOOK_MARK not in cur:
        if cur:
            os.replace(hook, hook + ".lp-orig")
        body = ("#!/bin/sh\n%s (remove with: logicpacks guard uninstall)\n"
                "if [ -x \"$(dirname \"$0\")/pre-commit.lp-orig\" ]; then \"$(dirname \"$0\")/pre-commit.lp-orig\" \"$@\" || exit $?; fi\n"
                "%s guard pre-commit\n") % (HOOK_MARK, _lp_cmd_str())
        with open(hook, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        os.chmod(hook, os.stat(hook).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        done.append(hook)
    if claude:
        p = os.path.join(root, ".claude", "settings.json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        try:
            cfg = json.load(open(p, encoding="utf-8")) if os.path.isfile(p) else {}
        except ValueError:
            raise LpError("%s is not valid JSON; fix it first" % p)
        pre = cfg.setdefault("hooks", {}).setdefault("PreToolUse", [])
        if not any("logicpacks guard pretool" in json.dumps(h) for h in pre):
            pre.append({"matcher": EDIT_TOOLS, "hooks": [{"type": "command", "command": "logicpacks guard pretool"}]})
            with open(p, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")
            done.append(p)
    return done


def uninstall(root=".", claude=False):
    root = rulesmod.repo_root(root)
    hd = _hooks_dir(root)
    hook = os.path.join(hd, "pre-commit")
    out = []
    if os.path.isfile(hook) and HOOK_MARK in open(hook, encoding="utf-8").read():
        os.remove(hook)
        if os.path.isfile(hook + ".lp-orig"):
            os.replace(hook + ".lp-orig", hook)
        out.append(hook)
    if claude:
        p = os.path.join(root, ".claude", "settings.json")
        if os.path.isfile(p):
            cfg = json.load(open(p, encoding="utf-8"))
            pre = (cfg.get("hooks") or {}).get("PreToolUse") or []
            keep = [h for h in pre if "logicpacks guard pretool" not in json.dumps(h)]
            if len(keep) != len(pre):
                cfg["hooks"]["PreToolUse"] = keep
                if not keep:
                    del cfg["hooks"]["PreToolUse"]
                if not cfg["hooks"]:
                    del cfg["hooks"]
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2)
                    f.write("\n")
                out.append(p)
    return out


def pre_commit(root="."):
    """Exit status for the pre-commit hook: 1 on any failure (needs-approval only warns, unless LP_GUARD_STRICT=1)."""
    from . import repo
    ch, findings, source = repo.check(root, staged=True)
    bad = [f for f in findings if f["level"] == "failure" or (f["level"] == "needs-approval" and os.environ.get("LP_GUARD_STRICT") == "1")]
    shown = [f for f in findings if f["level"] != "info"]
    if shown:
        sys.stderr.write(rulesmod.format_text(shown, ch) + "\n")
    if bad:
        sys.stderr.write("logicpacks guard: commit blocked by .logicpacks/rules.yaml (rules from %s). Undo the change to the paths above, "
                         "or ask the maintainer. Bypass for a maintainer: git commit --no-verify\n" % source)
        return 1
    return 0


def _committed_rules(root):
    txt = rulesmod.show(root, "HEAD", ".logicpacks/rules.yaml") if rulesmod.has_commit(root) else None
    if txt is None:
        p = os.path.join(root, ".logicpacks", "rules.yaml")
        txt = open(p, encoding="utf-8").read() if os.path.isfile(p) else ""
    return rulesmod.parse(txt)


def pretool(stdin=None, out=None):
    """Claude Code PreToolUse hook: deny edits to no-touch paths, ask on maintainer-review paths. Reads the hook JSON on stdin."""
    stdin = stdin or sys.stdin
    out = out or sys.stdout
    try:
        ev = json.load(stdin)
    except ValueError:
        return 0
    ti = ev.get("tool_input") or {}
    fp = ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
    if not fp:
        return 0
    cwd = ev.get("cwd") or os.getcwd()
    root = rulesmod.repo_root(cwd)
    if not root:
        return 0
    ap = os.path.realpath(fp if os.path.isabs(fp) else os.path.join(cwd, fp))
    rr = os.path.realpath(root)
    if not ap.startswith(rr + os.sep):
        return 0
    rel = os.path.relpath(ap, rr).replace(os.sep, "/")
    try:
        prot = rulesmod.protection_for(rel, _committed_rules(root))
    except rulesmod.RulesError:
        return 0
    if not prot:
        return 0
    reason = "LogicPacks rules: %s is %s (%s). Why: %s" % (rel, prot["level"], ", ".join(prot["paths"]), prot["why"] or "-")
    decision = "deny" if prot["level"] == "no-touch" else "ask"
    out.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                                 "permissionDecisionReason": reason}}) + "\n")
    return 0


def cmd_guard(a):
    if a.action == "install":
        done = install(a.dir, claude=a.claude)
        print("installed: %s" % (", ".join(done) or "already installed"))
        if a.claude:
            print("Claude Code: edits to no-touch paths are denied, maintainer-review paths ask first (.claude/settings.json)")
        return 0
    if a.action == "uninstall":
        done = uninstall(a.dir, claude=a.claude)
        print("removed: %s" % (", ".join(done) or "nothing"))
        return 0
    if a.action == "pre-commit":
        return pre_commit(a.dir)
    if a.action == "pretool":
        return pretool()
    return 2


def add_parser(sub):
    x = sub.add_parser("guard", help="guardrails from .logicpacks/rules.yaml: install a pre-commit hook (--claude: a Claude Code hook too)")
    x.add_argument("action", choices=["install", "uninstall", "pre-commit", "pretool"])
    x.add_argument("--claude", action="store_true", help="also a project .claude/settings.json PreToolUse hook")
    x.add_argument("--dir", default=".")
    x.set_defaults(fn=cmd_guard)
