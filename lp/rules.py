"""Repo pack rules (.logicpacks/rules.yaml): parsing and evaluating a change against them (stdlib only).

Rules are always read from the BASE of a change (the commit a PR targets, or HEAD for a local commit), never from the change
itself: a pull request cannot weaken the rules it is checked against. `.logicpacks/**` is protected by default.

rules.yaml (Pack Protocol 1.1, schemas/rules.schema.json):
  version: 1
  protected:
    - paths: ["src/payments/**"]
      level: no-touch | maintainer-review
      why: "Payments move money; changes go through the maintainer."
  forbidden:
    - name: lockfile                      # builtin: "lockfile change" | "new dependency"
      pattern: lockfile change
    - name: no-console
      regex: "console\\.log\\("           # on ADDED lines
      files: ["src/**"]
      why: "..."
      level: failure | needs-approval | warning (default failure)
  required_checks: [{name: unit, run: "npm test"}]
  limits: {max_files_changed: 40, max_lines: 1500}
  agents: {must_read: [orders-screen], ask_before: ["schema change"]}

A finding: {id, level: failure|needs-approval|warning|info, rule, path, line, message, why}. Never carries a secret value
(secret findings carry the masked form only).
"""
import json
import os
import re
import subprocess

from . import yamlish

DEFAULT_PROTECTED = {"paths": [".logicpacks/**", "PACK.md"], "level": "maintainer-review",
                     "why": "The pack's own manifest and rules: a change here changes what every contributor and agent is held to, "
                            "so the maintainer reviews it (rules are read from the base branch, never from the change)."}
CI_PROTECTED = {"paths": [".github/workflows/**", ".github/actions/**", ".gitlab-ci.yml", ".circleci/**"], "level": "maintainer-review",
                "why": "CI runs with the repository's secrets and tokens: a change here runs on the maintainer's infrastructure, so "
                       "the maintainer reviews it (always on, whatever the rules file says)."}
LEVELS = ("no-touch", "maintainer-review")
FINDING_ORDER = {"failure": 0, "needs-approval": 1, "warning": 2, "info": 3}
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock", "poetry.lock",
             "Pipfile.lock", "uv.lock", "Cargo.lock", "go.sum", "Gemfile.lock", "composer.lock", "mix.lock", "pubspec.lock")
APPROVED_LABEL = "logicpacks:approved"


class RulesError(ValueError):
    pass


# ------------------------------------------------------------------ globs
_GLOB_CACHE = {}


def glob_re(pat):
    """gitignore-like glob: `**` any depth, `*` within a segment, `?` one char; a trailing `/` means the whole folder."""
    if pat in _GLOB_CACHE:
        return _GLOB_CACHE[pat]
    p = pat.strip().lstrip("/")
    if p.startswith("./"):
        p = p[2:]
    if p.endswith("/"):
        p += "**"
    out, i = [], 0
    while i < len(p):
        c = p[i]
        if p.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif p.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    rx = re.compile("^" + "".join(out) + "$")
    # a plain folder name ("migrations") also covers what is inside it
    if not any(ch in pat for ch in "*?") and not pat.endswith("/"):
        rx2 = re.compile("^" + re.escape(p) + "(?:/.*)?$")
        _GLOB_CACHE[pat] = rx2
        return rx2
    _GLOB_CACHE[pat] = rx
    return rx


def match(path, pats):
    path = path.replace("\\", "/").lstrip("/")
    return any(glob_re(x).match(path) for x in (pats if isinstance(pats, (list, tuple)) else [pats]))


# ------------------------------------------------------------------ parsing
def parse(text):
    """Parse + validate rules.yaml text. Returns a normalised dict; raises RulesError with a readable message."""
    if text is None or not str(text).strip():
        d = {}
    else:
        try:
            d = yamlish.loads(text) or {}
        except Exception as e:  # yamlish.YamlError, ValueError
            raise RulesError("rules.yaml: %s" % e)
    if not isinstance(d, dict):
        raise RulesError("rules.yaml must be a mapping")
    out = {"version": d.get("version", 1), "protected": [], "forbidden": [], "required_checks": [], "limits": {}, "agents": {}}
    for i, p in enumerate(d.get("protected") or []):
        if not isinstance(p, dict):
            raise RulesError("protected[%d] must be a mapping" % i)
        paths = p.get("paths") or ([p["path"]] if p.get("path") else [])
        if isinstance(paths, str):
            paths = [paths]
        lvl = p.get("level") or "no-touch"
        if lvl not in LEVELS:
            raise RulesError("protected[%d].level must be one of %s" % (i, ", ".join(LEVELS)))
        if not paths:
            raise RulesError("protected[%d] needs paths" % i)
        out["protected"].append({"paths": [str(x) for x in paths], "level": lvl, "why": str(p.get("why") or ""),
                                 "name": str(p.get("name") or "protected-%d" % (i + 1))})
    for i, f in enumerate(d.get("forbidden") or []):
        if isinstance(f, str):
            f = {"pattern": f}
        if not isinstance(f, dict):
            raise RulesError("forbidden[%d] must be a mapping" % i)
        if not (f.get("pattern") or f.get("regex")):
            raise RulesError("forbidden[%d] needs pattern (lockfile change | new dependency) or regex" % i)
        if f.get("pattern") and f["pattern"] not in ("lockfile change", "new dependency"):
            raise RulesError("forbidden[%d].pattern %r: use 'lockfile change', 'new dependency', or regex: for added lines" % (i, f["pattern"]))
        if f.get("regex"):
            try:
                re.compile(f["regex"])
            except re.error as e:
                raise RulesError("forbidden[%d].regex: %s" % (i, e))
        lvl = f.get("level") or "failure"
        if lvl not in ("failure", "needs-approval", "warning"):
            raise RulesError("forbidden[%d].level must be failure, needs-approval or warning" % i)
        files = f.get("files") or []
        out["forbidden"].append({"name": str(f.get("name") or (f.get("pattern") or "regex-%d" % (i + 1)).replace(" ", "-")),
                                 "pattern": f.get("pattern"), "regex": f.get("regex"),
                                 "files": [files] if isinstance(files, str) else [str(x) for x in files],
                                 "why": str(f.get("why") or ""), "level": lvl})
    for i, c in enumerate(d.get("required_checks") or []):
        if isinstance(c, str):
            c = {"name": "check-%d" % (i + 1), "run": c}
        if not isinstance(c, dict) or not c.get("run"):
            raise RulesError("required_checks[%d] needs run" % i)
        out["required_checks"].append({"name": str(c.get("name") or "check-%d" % (i + 1)), "run": str(c["run"])})
    lim = d.get("limits") or {}
    if not isinstance(lim, dict):
        raise RulesError("limits must be a mapping")
    for k in ("max_files_changed", "max_lines"):
        if lim.get(k) is not None:
            if not isinstance(lim[k], int) or lim[k] < 1:
                raise RulesError("limits.%s must be a positive integer" % k)
            out["limits"][k] = lim[k]
    ag = d.get("agents") or {}
    if not isinstance(ag, dict):
        raise RulesError("agents must be a mapping")
    out["agents"] = {"must_read": [str(x) for x in ag.get("must_read") or []], "ask_before": [str(x) for x in ag.get("ask_before") or []]}
    return out


def effective_protected(rules):
    """Rules' protected entries plus the default (.logicpacks/** maintainer-review) unless the rules already cover it."""
    prot = list((rules or {}).get("protected") or [])
    if not any(match(".logicpacks/rules.yaml", p["paths"]) for p in prot):
        prot.append(dict(DEFAULT_PROTECTED, name="logicpacks-manifest"))
    if not any(match(".github/workflows/ci.yml", p["paths"]) for p in prot):
        prot.append(dict(CI_PROTECTED, name="ci-workflows"))
    return prot


def protection_for(path, rules):
    """The strongest protected entry covering path (no-touch beats maintainer-review), or None."""
    best = None
    for p in effective_protected(rules):
        if match(path, p["paths"]):
            if best is None or (p["level"] == "no-touch" and best["level"] != "no-touch"):
                best = p
    return best


# ------------------------------------------------------------------ git helpers
def git(root, *args, check=True):
    r = subprocess.run(["git", "-C", root] + list(args), capture_output=True)
    if check and r.returncode != 0:
        raise RulesError("git %s: %s" % (" ".join(args[:3]), r.stderr.decode("utf-8", "replace").strip()[:300]))
    return r.stdout.decode("utf-8", "replace")


def git_bytes(root, *args):
    r = subprocess.run(["git", "-C", root] + list(args), capture_output=True)
    return r.stdout if r.returncode == 0 else None


def repo_root(start="."):
    r = subprocess.run(["git", "-C", start, "rev-parse", "--show-toplevel"], capture_output=True)
    if r.returncode != 0:
        return None
    return r.stdout.decode().strip()


def show(root, rev, path):
    """File content at a revision ("" for the index via ':'), or None if it does not exist there."""
    spec = (":" + path) if rev == ":" else ("%s:%s" % (rev, path))
    b = git_bytes(root, "show", spec)
    return None if b is None else b.decode("utf-8", "replace")


def has_commit(root, rev="HEAD"):
    return subprocess.run(["git", "-C", root, "rev-parse", "--verify", "--quiet", rev + "^{commit}"], capture_output=True).returncode == 0


class Change:
    """The set of changed files of one change, with added lines and before/after content on demand."""

    def __init__(self, root, base, head, mode):
        self.root, self.base, self.head, self.mode = root, base, head, mode   # mode: range | staged | worktree
        self.files = []       # [{path, status: A|M|D, added, deleted}]
        self._added = {}

    def before(self, path):
        return show(self.root, self.base, path) if self.base else None

    def after(self, path):
        if self.mode == "range":
            return show(self.root, self.head, path)
        if self.mode == "staged":
            return show(self.root, ":", path)
        p = os.path.join(self.root, path)
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return None

    def added_lines(self, path):
        """[(line_no, text)] of lines added by the change in path."""
        if path in self._added:
            return self._added[path]
        out = []
        ent = next((f for f in self.files if f["path"] == path), None)
        if ent and ent["status"] == "A" or (ent and self.base is None):
            txt = self.after(path) or ""
            out = [(i + 1, l) for i, l in enumerate(txt.split("\n"))]
        elif ent and ent["status"] != "D":
            if self.mode == "range":
                diff = git(self.root, "diff", "--no-renames", "-U0", "--no-color", self.base + "..." + self.head if self.base else self.head, "--", path, check=False)
            elif self.mode == "staged":
                diff = git(self.root, "diff", "--cached", "--no-renames", "-U0", "--no-color", self.base, "--", path, check=False)
            else:
                diff = git(self.root, "diff", "--no-renames", "-U0", "--no-color", self.base, "--", path, check=False)
            ln = 0
            for l in diff.split("\n"):
                m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", l)
                if m:
                    ln = int(m.group(1))
                    continue
                if l.startswith("+") and not l.startswith("+++"):
                    out.append((ln, l[1:]))
                    ln += 1
        self._added[path] = out
        return out


def _numstat(text, statuses):
    files = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        a, d, p = line.split("\t", 2)
        files.append({"path": p, "status": statuses.get(p, "M"), "added": int(a) if a.isdigit() else 0,
                      "deleted": int(d) if d.isdigit() else 0, "binary": a == "-"})
    return files


def _statuses(text):
    st = {}
    for line in text.split("\n"):
        if "\t" in line:
            s, p = line.split("\t", 1)
            st[p] = s[0]
    return st


def collect(root, base=None, head=None, staged=False):
    """Build a Change. base/head given -> PR range (three-dot: what head adds over the merge base). staged -> the index vs HEAD.
    Neither -> the working tree (tracked changes + untracked files) vs HEAD."""
    if base or head:
        head = head or "HEAD"
        if not base:
            raise RulesError("--head needs --base")
        mb = git(root, "merge-base", base, head, check=False).strip() or base
        ch = Change(root, mb, head, "range")
        rng = mb + ".." + head
        st = _statuses(git(root, "diff", "--no-renames", "--name-status", rng))
        ch.files = _numstat(git(root, "diff", "--no-renames", "--numstat", rng), st)
        ch.rules_rev = base           # rules from the target branch's commit, never from head
        return ch
    has_head = has_commit(root)
    if staged:
        ch = Change(root, "HEAD" if has_head else None, None, "staged")
        args = ["diff", "--cached", "--no-renames"] + (["HEAD"] if has_head else [])
        if not has_head:
            # first commit: everything staged is new
            names = [x for x in git(root, "ls-files", "--cached").split("\n") if x]
            ch.files = [{"path": n, "status": "A", "added": len((show(root, ":", n) or "").split("\n")), "deleted": 0, "binary": False} for n in names]
        else:
            st = _statuses(git(root, *(args + ["--name-status"])))
            ch.files = _numstat(git(root, *(args + ["--numstat"])), st)
        ch.rules_rev = "HEAD" if has_head else None
        return ch
    ch = Change(root, "HEAD" if has_head else None, None, "worktree")
    if has_head:
        st = _statuses(git(root, "diff", "--no-renames", "--name-status", "HEAD"))
        ch.files = _numstat(git(root, "diff", "--no-renames", "--numstat", "HEAD"), st)
    for n in [x for x in git(root, "ls-files", "--others", "--exclude-standard").split("\n") if x]:
        try:
            with open(os.path.join(root, n), encoding="utf-8", errors="replace") as f:
                cnt = len(f.read().split("\n"))
        except OSError:
            cnt = 0
        ch.files.append({"path": n, "status": "A", "added": cnt, "deleted": 0, "binary": False})
    ch.rules_rev = "HEAD" if has_head else None
    return ch


# ------------------------------------------------------------------ evaluation
def _finding(fid, level, rule, path, message, why="", line=None):
    f = {"id": fid, "level": level, "rule": rule, "path": path, "message": message, "why": why}
    if line:
        f["line"] = line
    return f


def _deps_package_json(txt):
    try:
        d = json.loads(txt or "{}")
    except ValueError:
        return set()
    out = set()
    for k in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        out |= set((d.get(k) or {}).keys()) if isinstance(d.get(k), dict) else set()
    return out


def _deps_lines(txt):
    out = set()
    for l in (txt or "").split("\n"):
        l = l.strip()
        if not l or l.startswith(("#", "-", "[")):
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)", l)
        if m:
            out.add(m.group(1).lower())
    return out


def new_dependencies(change):
    """[(path, name)] dependencies the change adds to package.json / requirements*.txt / go.mod / Cargo.toml / pyproject."""
    found = []
    for f in change.files:
        p, base = f["path"], os.path.basename(f["path"])
        if f["status"] == "D":
            continue
        if base == "package.json":
            for n in sorted(_deps_package_json(change.after(p)) - _deps_package_json(change.before(p))):
                found.append((p, n))
        elif re.match(r"^requirements.*\.txt$", base) or base in ("go.mod",):
            for n in sorted(_deps_lines(change.after(p)) - _deps_lines(change.before(p)) - {"require", "module", "go", ")"}):
                found.append((p, n))
        elif base in ("Cargo.toml", "pyproject.toml", "Gemfile"):
            for _, l in change.added_lines(p):
                m = re.match(r"""^\s*(?:gem\s+["']([\w\-]+)|["']([A-Za-z0-9_.\-]+)[^"']*["']\s*,?\s*$|([A-Za-z0-9_\-]+)\s*=\s*["{])""", l)
                if m:
                    found.append((p, next(x for x in m.groups() if x)))
    return found


def evaluate(change, rules, approved=False, scan_secrets=True, skill_refs=None):
    """Findings for a change under rules (from base). approved=True (the PR carries the maintainer's logicpacks:approved
    label) turns maintainer-review findings into info. skill_refs: optional [{skill, id, path, stale: bool, reason}]."""
    from . import scan
    out = []
    for f in change.files:
        p = f["path"]
        prot = protection_for(p, rules)
        if prot:
            verb = {"A": "adds", "D": "deletes", "M": "changes"}.get(f["status"], "changes")
            if prot["level"] == "no-touch":
                out.append(_finding("protected-no-touch", "failure", prot["name"], p,
                                    "%s %s, a no-touch path (%s)" % (verb, p, ", ".join(prot["paths"])), prot["why"]))
            else:
                out.append(_finding("protected-review", "info" if approved else "needs-approval", prot["name"], p,
                                    "%s %s: needs a maintainer's approval (label %s)%s" % (verb, p, APPROVED_LABEL, " - approved" if approved else ""),
                                    prot["why"]))
    for fb in (rules or {}).get("forbidden") or []:
        if fb.get("pattern") == "lockfile change":
            for f in change.files:
                if os.path.basename(f["path"]) in LOCKFILES and (not fb["files"] or match(f["path"], fb["files"])):
                    out.append(_finding("forbidden", fb["level"], fb["name"], f["path"], "lockfile changed: %s" % f["path"], fb["why"]))
        elif fb.get("pattern") == "new dependency":
            for p, n in new_dependencies(change):
                if not fb["files"] or match(p, fb["files"]):
                    out.append(_finding("forbidden", fb["level"], fb["name"], p, "adds a new dependency: %s" % n, fb["why"]))
        elif fb.get("regex"):
            rx = re.compile(fb["regex"])
            for f in change.files:
                if f["status"] == "D" or f.get("binary") or (fb["files"] and not match(f["path"], fb["files"])):
                    continue
                for ln, text in change.added_lines(f["path"]):
                    if rx.search(text):
                        out.append(_finding("forbidden", fb["level"], fb["name"], f["path"],
                                            "added line matches forbidden pattern %s" % fb["name"], fb["why"], ln))
    lim = (rules or {}).get("limits") or {}
    if lim.get("max_files_changed") and len(change.files) > lim["max_files_changed"]:
        out.append(_finding("limit", "failure", "max_files_changed", "",
                            "%d files changed, limit %d" % (len(change.files), lim["max_files_changed"])))
    total = sum(f["added"] + f["deleted"] for f in change.files)
    if lim.get("max_lines") and total > lim["max_lines"]:
        out.append(_finding("limit", "failure", "max_lines", "", "%d lines changed, limit %d" % (total, lim["max_lines"])))
    if scan_secrets:
        for f in change.files:
            if f["status"] == "D" or f.get("binary"):
                continue
            for ln, text in change.added_lines(f["path"]):
                for s in scan.find_secrets(text):
                    out.append(_finding("secret", "failure", s["rule"], f["path"],
                                        "secret-looking value added (%s, %s); remove it and rotate the key" % (s["rule"], s["masked"]),
                                        "Secrets never go in the repo: keys stay in each person's vault or behind LogicPacks keys.", ln))
    for r in skill_refs or []:
        if r.get("stale"):
            out.append(_finding("stale-ref", "warning", r["skill"], r.get("path") or "",
                                "Super Skill %s: reference %s is stale (%s); run `logicpacks repo refresh`" % (r["skill"], r.get("id"), r.get("reason")),
                                "Skills point at exact code; when the code moves the skill must be updated."))
    for c in (rules or {}).get("required_checks") or []:
        out.append(_finding("required-check", "info", c["name"], "", "required check: %s (run: %s)" % (c["name"], c["run"])))
    out.sort(key=lambda x: (FINDING_ORDER.get(x["level"], 9), x["path"], x.get("line") or 0))
    return out


def verdict(findings):
    if any(f["level"] == "failure" for f in findings):
        return "fail"
    if any(f["level"] == "needs-approval" for f in findings):
        return "needs-approval"
    return "pass"


# ------------------------------------------------------------------ output
def _gh_escape(s):
    return str(s).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def format_text(findings, change=None):
    lines = []
    for f in findings:
        loc = f["path"] + (":%d" % f["line"] if f.get("line") else "")
        lines.append("%-14s %s%s" % (f["level"].upper(), (loc + "  ") if loc else "", f["message"]))
        if f.get("why") and f["level"] in ("failure", "needs-approval"):
            lines.append("               why: %s" % f["why"])
    v = verdict(findings)
    n = len(change.files) if change is not None else 0
    lines.append("logicpacks repo check: %s (%d file(s) changed, %d finding(s))" % (v.upper(), n, sum(1 for f in findings if f["level"] != "info")))
    return "\n".join(lines)


def format_github(findings):
    out = []
    for f in findings:
        kind = {"failure": "error", "needs-approval": "warning", "warning": "warning"}.get(f["level"])
        if not kind:
            continue
        loc = ""
        if f["path"]:
            loc = " file=%s" % f["path"] + (",line=%d" % f["line"] if f.get("line") else "")
        msg = f["message"] + ((" | why: " + f["why"]) if f.get("why") else "")
        out.append("::%s%s,title=LogicPacks %s::%s" % (kind, loc, f["id"], _gh_escape(msg)))
    return "\n".join(out)


def format_markdown(findings, change=None):
    v = verdict(findings)
    icon = {"fail": "FAIL", "needs-approval": "NEEDS APPROVAL", "pass": "PASS"}[v]
    lines = ["<!-- logicpacks:check -->", "### LogicPacks repo check: %s" % icon, ""]
    shown = [f for f in findings if f["level"] != "info" or f["id"] == "protected-review"]
    if not shown:
        lines.append("No findings: this change follows the repo's pack rules (read from the base branch).")
    else:
        lines += ["| Level | Where | Finding | Why |", "|---|---|---|---|"]
        for f in shown:
            loc = ("`%s%s`" % (f["path"], ":%d" % f["line"] if f.get("line") else "")) if f["path"] else ""
            cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")  # noqa: E731
            lines.append("| %s | %s | %s | %s |" % (f["level"], loc, cell(f["message"]), cell(f.get("why") or "")))
    if v == "needs-approval":
        lines += ["", "A maintainer can approve by adding the label `%s`." % APPROVED_LABEL]
    lines += ["", "Rules come from `.logicpacks/rules.yaml` on the base branch. "
              "[What is this?](https://logicpacks.io/docs/repo)"]
    return "\n".join(lines)


def as_json(findings, change=None, rules_rev=None):
    return {"verdict": verdict(findings), "rules_from": rules_rev, "files_changed": len(change.files) if change is not None else None,
            "findings": findings}
