"""Repo packs (Pack Protocol 1.1 `kind: repo`): a pack committed inside a code repo under .logicpacks/.

  logicpacks init --repo [--action] [--mcp] [--from-converter SLUG]   write .logicpacks/, the AGENTS.md block, .gitignore lines
  logicpacks init --repo --undo                                         restore what init changed, byte for byte
  logicpacks up [DIR] / down / repo status                              run the repo locally: real keys or local stateful mocks
  logicpacks repo check [--base REF --head REF | --staged]             the change against the rules (rules read from BASE)
  logicpacks repo refresh [--accept]                                    re-pin the commit, find stale Super Skill references
  logicpacks repo add / ls / badge / agents                             register locally, badge snippet, rewrite the AGENTS.md block

No account is needed for any of this. Nothing here sends a key value anywhere; keys stay in the local vault (or with the owner,
through LogicPacks keys), and without keys `up` uses local mocks.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import rules as rulesmod
from . import util, yamlish
from .util import LpError

PROTOCOL = "1.1"
DIR = ".logicpacks"
START = "<!-- logicpacks:start -->"
END = "<!-- logicpacks:end -->"
GI_START = "# logicpacks:start"
GI_END = "# logicpacks:end"
GITIGNORE_LINES = [".logicpacks/private/", ".logicpacks/.state/", ".lp-backup/"]
SITE = os.environ.get("LP_SITE", "https://logicpacks.io").rstrip("/")
RESHARE = ("Share your own repo the same way (no account): run `logicpacks init --repo` in it, commit .logicpacks/, then send "
           "%s/github.com/<you>/<repo> to whoever should run it." % SITE)

# Known providers: key NAME, hosts, the env var an app can read for a base URL, and how to spot it in a repo.
PROVIDERS = {
    "stripe": {"key": "STRIPE_SECRET_KEY", "hosts": ["api.stripe.com"], "base_env": "STRIPE_API_BASE", "suffix": "",
               "deps": ["stripe", "@stripe/stripe-js", "@stripe/react-stripe-js"], "words": ["api.stripe.com", "STRIPE_SECRET_KEY"]},
    "openai": {"key": "OPENAI_API_KEY", "hosts": ["api.openai.com"], "base_env": "OPENAI_BASE_URL", "suffix": "/v1",
               "deps": ["openai", "@ai-sdk/openai"], "words": ["api.openai.com", "OPENAI_API_KEY"]},
    "anthropic": {"key": "ANTHROPIC_API_KEY", "hosts": ["api.anthropic.com"], "base_env": "ANTHROPIC_BASE_URL", "suffix": "",
                  "deps": ["@anthropic-ai/sdk", "anthropic", "@ai-sdk/anthropic"], "words": ["api.anthropic.com", "ANTHROPIC_API_KEY"]},
    "resend": {"key": "RESEND_API_KEY", "hosts": ["api.resend.com"], "base_env": "RESEND_BASE_URL", "suffix": "",
               "deps": ["resend"], "words": ["api.resend.com", "RESEND_API_KEY"]},
    "sendgrid": {"key": "SENDGRID_API_KEY", "hosts": ["api.sendgrid.com"], "base_env": "SENDGRID_BASE_URL", "suffix": "",
                 "deps": ["@sendgrid/mail", "sendgrid"], "words": ["api.sendgrid.com", "SENDGRID_API_KEY"]},
}
PROTECT_GUESS = [  # (segment regex, level, why)
    (r"^(payments?|billing|checkout|stripe)$", "no-touch",
     "Payment code moves money. Outside contributors and agents do not change it; open an issue and the maintainer does."),
    (r"^(auth|authentication|security|permissions)$", "maintainer-review",
     "Sign-in and permission code: a mistake here exposes every user, so the maintainer reviews it."),
    (r"^(migrations?|prisma)$", "maintainer-review",
     "Database schema changes are hard to undo on real data; the maintainer reviews them."),
]


# ------------------------------------------------------------------ locating + loading
def find_root(start="."):
    """The folder that holds .logicpacks/pack.yaml, walking up from start (None if there is none)."""
    d = os.path.abspath(start)
    while True:
        if os.path.isfile(os.path.join(d, DIR, "pack.yaml")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up


def need_root(start="."):
    r = find_root(start)
    if not r:
        raise LpError("no repo pack here (no .logicpacks/pack.yaml in this folder or above). "
                      "Make one with `logicpacks init --repo`.")
    return r


def load_manifest(root):
    p = os.path.join(root, DIR, "pack.yaml")
    try:
        m = yamlish.load_file(p) or {}
    except (OSError, ValueError) as e:
        raise LpError("%s: %s" % (p, e))
    if m.get("kind") != "repo":
        raise LpError("%s is not a repo pack (kind: repo)" % p)
    return m


def load_rules_text(text):
    try:
        return rulesmod.parse(text)
    except rulesmod.RulesError as e:
        raise LpError(str(e))


def load_rules(root):
    p = os.path.join(root, DIR, "rules.yaml")
    return load_rules_text(_read_file(p) or "")


def skills(root, rev=None):
    """[{name, description, path}] for .logicpacks/skills/<name>/SKILL.md (from a git revision when rev is given)."""
    out = []
    if rev:
        names = rulesmod.git(root, "ls-tree", "--name-only", "%s:%s/skills" % (rev, DIR), check=False).split("\n")
        for n in [x for x in names if x]:
            txt = rulesmod.show(root, rev, "%s/skills/%s/SKILL.md" % (DIR, n))
            if txt is not None:
                out.append(dict(_frontmatter(txt), dir=n, path="%s/skills/%s/SKILL.md" % (DIR, n)))
        return out
    sd = os.path.join(root, DIR, "skills")
    for n in sorted(os.listdir(sd)) if os.path.isdir(sd) else []:
        p = os.path.join(sd, n, "SKILL.md")
        if os.path.isfile(p):
            out.append(dict(_frontmatter(_read_file(p) or ""), dir=n, path="%s/skills/%s/SKILL.md" % (DIR, n)))
    return out


def _frontmatter(txt):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", txt, re.S)
    d = {}
    if m:
        try:
            d = yamlish.loads(m.group(1)) or {}
        except ValueError:
            d = {}
    return {"name": str(d.get("name") or ""), "description": str(d.get("description") or "")}


def git_remote(root):
    url = rulesmod.git(root, "config", "--get", "remote.origin.url", check=False).strip()
    m = re.search(r"github\.com[:/]+([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?/?$", url)
    return (m.group(1), m.group(2), "https://github.com/%s/%s" % (m.group(1), m.group(2))) if m else (None, None, url or None)


def owner_repo(root, manifest=None):
    m = manifest or {}
    url = ((m.get("repo") or {}).get("url") or "")
    mm = re.search(r"github\.com/([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?/?$", url)
    if mm:
        return mm.group(1), mm.group(2)
    o, r, _ = git_remote(root)
    return o, r


# ------------------------------------------------------------------ Super Skill references (refs.yaml)
_DEF = r"\b(?:function|def|class|const|let|var|export|async|interface|type|func|fn|struct|enum|module|public|private|static)\b"


def ref_region(text, ref):
    """The lines a code reference points at, re-located by `symbol` when the code moved. None if the symbol is gone."""
    lines = text.split("\n")
    span = ref.get("lines") or [1, len(lines)]
    a, b = int(span[0]), int(span[-1])
    n = max(1, b - a + 1)
    start = a - 1
    sym = ref.get("symbol")
    if sym:
        rx = re.compile(_DEF + r".*\b" + re.escape(str(sym)) + r"\b")
        hits = [i for i, l in enumerate(lines) if rx.search(l)]
        if not hits:
            hits = [i for i, l in enumerate(lines) if re.search(r"\b" + re.escape(str(sym)) + r"\s*[(=:]", l)]
        if not hits:
            return None, None
        start = min(hits, key=lambda i: abs(i - (a - 1)))
    return lines[start:start + n], [start + 1, start + n]


def region_hash(region):
    """sha256 of the normalised region: trailing spaces removed, blank lines dropped (Pack Protocol 1.1, refs.yaml)."""
    norm = "\n".join(l.rstrip() for l in region if l.strip())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def check_refs(root, read=None, rev=None):
    """[{skill, id, path, stale, reason, lines, sha256}] for every code ref in .logicpacks/skills/*/refs.yaml.
    read(path) -> text|None reads code (default: the working tree); rev reads refs.yaml from a git revision."""
    read = read or (lambda p: _read_file(os.path.join(root, p)))
    out = []
    for sk in skills(root, rev):
        rp = "%s/skills/%s/refs.yaml" % (DIR, sk["dir"])
        txt = rulesmod.show(root, rev, rp) if rev else _read_file(os.path.join(root, rp))
        if not txt:
            continue
        try:
            refs = yamlish.loads(txt) or {}
        except ValueError as e:
            out.append({"skill": sk["dir"], "id": "refs.yaml", "path": rp, "stale": True, "reason": "unreadable: %s" % e})
            continue
        for i, c in enumerate(refs.get("code") or []):
            if not isinstance(c, dict) or not c.get("path"):
                continue
            rid = c.get("id") or "code-%d" % (i + 1)
            code = read(c["path"])
            ent = {"skill": sk["dir"], "id": rid, "path": c["path"], "symbol": c.get("symbol"), "stale": False, "reason": ""}
            if code is None:
                ent.update(stale=True, reason="file %s is gone" % c["path"])
            else:
                reg, span = ref_region(code, c)
                if reg is None:
                    ent.update(stale=True, reason="symbol %s not found in %s" % (c.get("symbol"), c["path"]))
                else:
                    h = region_hash(reg)
                    ent.update(lines=span, sha256=h)
                    if not c.get("sha256"):
                        ent["reason"] = "not pinned yet"
                    elif c["sha256"] != h:
                        ent.update(stale=True, reason="the referenced code changed")
                    elif span != list(c.get("lines") or span):
                        ent["reason"] = "moved to lines %d-%d" % tuple(span)
            out.append(ent)
    return out


def _read_file(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


# ------------------------------------------------------------------ init
def _tracked(root):
    out = rulesmod.git(root, "ls-files", check=False).split("\n") if os.path.isdir(os.path.join(root, ".git")) else []
    out = [x for x in out if x]
    if not out:
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in (".git", "node_modules", ".next", "dist", "build", "__pycache__", ".venv", DIR)]
            out += [os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/") for f in files]
    return out


def detect(root):
    """Guess stack, run commands, services and protected paths from the repo (no network, no execution)."""
    files = _tracked(root)
    fs = set(files)
    det = {"stack": "unknown", "run": {}, "services": [], "protected": [], "env_names": []}
    pj = None
    if "package.json" in fs:
        try:
            pj = json.load(open(os.path.join(root, "package.json"), encoding="utf-8"))
        except ValueError:
            pj = {}
    deps = set()
    if pj is not None:
        for k in ("dependencies", "devDependencies"):
            deps |= set((pj.get(k) or {}).keys())
        scripts = pj.get("scripts") or {}
        pm = "pnpm" if "pnpm-lock.yaml" in fs else "yarn" if "yarn.lock" in fs else "bun" if ("bun.lockb" in fs or "bun.lock" in fs) else "npm"
        setup = {"npm": "npm ci" if "package-lock.json" in fs else "npm install", "pnpm": "pnpm install --frozen-lockfile",
                 "yarn": "yarn install --frozen-lockfile", "bun": "bun install"}[pm]
        run = "npm run" if pm == "npm" else pm
        if "next" in deps:
            det["stack"] = "nextjs"
            start = "%s dev -- --port ${PORT}" % run if "dev" in scripts else "npx next dev --port ${PORT}"
        else:
            det["stack"] = "node"
            start = ("%s dev" % run) if "dev" in scripts else ("%s start" % run) if "start" in scripts else "node index.js"
        health = "/"
        for c in ("src/app/api/health/route.ts", "src/app/api/health/route.js", "app/api/health/route.ts", "pages/api/health.ts",
                  "pages/api/health.js", "src/pages/api/health.ts"):
            if c in fs:
                health = "/api/health"
        det["run"] = {"setup": setup, "start": start, "port": 3000, "health_url": "http://127.0.0.1:${PORT}" + health, "health_timeout": 180}
    elif fs & {"requirements.txt", "pyproject.toml"}:
        txt = (_read_file(os.path.join(root, "requirements.txt")) or "") + (_read_file(os.path.join(root, "pyproject.toml")) or "")
        low = txt.lower()
        setup = "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" if "requirements.txt" in fs else \
            "python3 -m venv .venv && .venv/bin/pip install -e ."
        if "django" in low and "manage.py" in fs:
            det["stack"], start = "django", ".venv/bin/python manage.py runserver 127.0.0.1:${PORT}"
        elif "fastapi" in low:
            det["stack"], start = "fastapi", ".venv/bin/uvicorn main:app --port ${PORT}"
        elif "flask" in low:
            det["stack"], start = "flask", ".venv/bin/flask run --port ${PORT}"
        else:
            det["stack"], start = "python", ""
        for p in ("stripe", "openai", "anthropic", "resend", "sendgrid"):
            if re.search(r"(?m)^\s*[\"']?%s\b" % p, low):
                deps.add(p)
        det["run"] = {"setup": setup, "start": start, "port": 8000, "health_url": "http://127.0.0.1:${PORT}/", "health_timeout": 120}
    # env names from example env files (names only, never values)
    for f in files:
        if re.search(r"(^|/)\.env(\.[a-z]+)?\.(example|sample|template)$|(^|/)\.env\.example$", f):
            for line in (_read_file(os.path.join(root, f)) or "").split("\n"):
                m = re.match(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,63})\s*=", line)
                if m and m.group(1) not in det["env_names"]:
                    det["env_names"].append(m.group(1))
    sample = ""
    for f in files[:4000]:
        if re.search(r"\.(ts|tsx|js|jsx|mjs|py|rb|go)$", f) and "node_modules" not in f:
            sample += (_read_file(os.path.join(root, f)) or "")[:20000]
    for prov, info in PROVIDERS.items():
        if deps & set(info["deps"]) or any(w in sample for w in info["words"]) or info["key"] in det["env_names"]:
            key = info["key"]
            alt = [n for n in det["env_names"] if n.startswith(prov.upper()) and ("SECRET" in n or n.endswith("_KEY"))]
            if key not in det["env_names"] and alt:
                key = alt[0]
            det["services"].append({"name": prov, "provider": prov, "key": key, "hosts": list(info["hosts"]),
                                    "base_url_env": info["base_env"], "modes": ["real", "mock"]})
    seen = set()
    for f in files:
        segs = f.split("/")
        for i, s in enumerate(segs[:-1]):
            for rx, lvl, why in PROTECT_GUESS:
                if re.match(rx, s, re.I):
                    pat = "/".join(segs[:i + 1]) + "/**"
                    if pat not in seen:
                        seen.add(pat)
                        det["protected"].append({"paths": [pat], "level": lvl, "why": why})
        if f.endswith("schema.prisma") and f not in seen:
            seen.add(f)
            det["protected"].append({"paths": [f], "level": "maintainer-review", "why": PROTECT_GUESS[2][2]})
    if any(f.startswith(".github/workflows/") for f in files):
        det["protected"].append({"paths": [".github/workflows/**"], "level": "maintainer-review",
                                 "why": "CI workflows run with the repo's tokens; the maintainer reviews changes to them."})
    return det


def _demo_for(svc):
    """A small realistic seed per provider (names and ids are made up; no personal data)."""
    if svc["provider"] == "stripe":
        return {"customers": [{"id": "cus_demo_ayesha", "object": "customer", "name": "Ayesha Khan", "email": "ayesha.khan@example.com"},
                              {"id": "cus_demo_diego", "object": "customer", "name": "Diego Garcia", "email": "diego.garcia@example.com"}],
                "payment_intents": [{"id": "pi_demo_1001", "object": "payment_intent", "amount": 4999, "currency": "usd",
                                     "status": "succeeded", "customer": "cus_demo_ayesha", "description": "Wireless earbuds",
                                     "metadata": {"order": "1001", "fulfillment": "pending"}},
                                    {"id": "pi_demo_1002", "object": "payment_intent", "amount": 8999, "currency": "usd",
                                     "status": "succeeded", "customer": "cus_demo_diego", "description": "Running shoes",
                                     "metadata": {"order": "1002", "fulfillment": "shipped"}}],
                "refunds": []}
    if svc["provider"] in ("resend", "sendgrid"):
        return {"emails": []}
    return {}


def _agents_block(root, manifest, rules, skill_list):
    o, r = owner_repo(root, manifest)
    link = "%s/github.com/%s/%s" % (SITE, o, r) if o else SITE
    lines = [START, "## LogicPacks: how to run and change this repo", "",
             "This repo ships a LogicPacks repo pack (`.logicpacks/`). It runs locally with one command and no account:",
             "`logicpacks up` (install: `pipx install logicpacks`, or see %s/setup.md). With keys it uses the real services within "
             "those keys' permissions; without keys it starts local stateful mocks with demo data. `logicpacks down` stops it." % SITE,
             "Pack: `.logicpacks/pack.yaml` - rules: `.logicpacks/rules.yaml` - page: %s" % link, ""]
    lines.append("### Before you change code")
    must = (rules.get("agents") or {}).get("must_read") or []
    if skill_list:
        lines.append("- Read the Super Skill for the area you touch (list below)%s." %
                     (" and always these: " + ", ".join("`%s`" % m for m in must) if must else ""))
    prot = rulesmod.effective_protected(rules)
    if prot:
        lines.append("- Protected paths (a change here fails the check or needs the maintainer):")
        for p in prot:
            lines.append("  - %s (%s): %s" % (", ".join("`%s`" % x for x in p["paths"]), p["level"], p["why"] or "-"))
    for f in rules.get("forbidden") or []:
        lines.append("- Not allowed without approval: %s (%s)%s" % (f.get("pattern") or ("lines matching `%s`" % f["regex"]), f["level"],
                                                                   (": " + f["why"]) if f.get("why") else ""))
    lim = rules.get("limits") or {}
    if lim:
        lines.append("- Keep changes small: %s." % ", ".join("%s %s" % (k.replace("_", " "), v) for k, v in sorted(lim.items())))
    ask = (rules.get("agents") or {}).get("ask_before") or []
    if ask:
        lines.append("- Ask the user before: %s." % ", ".join(ask))
    lines.append("- Never put key values in code, logs or commits; use the env names in `.logicpacks/pack.yaml`.")
    lines.append("- Before you finish or commit: run `logicpacks repo check` and fix every FAIL (needs-approval is for the maintainer).")
    for c in rules.get("required_checks") or []:
        lines.append("- Required check `%s`: `%s`" % (c["name"], c["run"]))
    if skill_list:
        lines += ["", "### Super Skills (project-specific; Agent Skills format)"]
        for s in skill_list:
            lines.append("- `%s`: %s (`%s`)" % (s["name"] or s["dir"], s["description"] or "-", s["path"]))
    svc = manifest.get("services") or []
    run = manifest.get("run") or {}
    lines += ["", "### Run it"]
    if svc:
        lines.append("- Services: %s." % ", ".join("%s (key %s: real or mock)" % (s.get("name"), s.get("key")) for s in svc))
    if run.get("health_url"):
        lines.append("- Health: %s (PORT defaults to %s)." % (run["health_url"], run.get("port") or 3000))
    lines += ["- Demo data: `.logicpacks/demo/` (mock state lives in `.logicpacks/.state/`, reset with `logicpacks up --reset`).", END]
    return "\n".join(lines) + "\n"


def write_agents_block(root, manifest=None, rules=None):
    manifest = manifest or load_manifest(root)
    rules = rules if rules is not None else load_rules(root)
    block = _agents_block(root, manifest, rules, skills(root))
    p = os.path.join(root, "AGENTS.md")
    cur = _read_bytes(p)
    txt = cur.decode("utf-8") if cur is not None else ""
    if START in txt and END in txt:
        a, b = txt.index(START), txt.index(END) + len(END)
        rest = txt[b:]
        if rest.startswith("\n"):
            rest = rest[1:]
        new = txt[:a] + block + rest
    elif txt:
        new = txt + ("" if txt.endswith("\n") else "\n") + "\n" + block
    else:
        new = "# AGENTS.md\n\n" + block
    if new != txt:
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(new)
    return p


def _read_bytes(p):
    try:
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return None


def _write_bytes(p, b):
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(p, "wb") as f:
        f.write(b)


def _block_append(p, start, end, body, comment_ok=True):
    cur = _read_bytes(p)
    txt = cur.decode("utf-8") if cur is not None else ""
    if start in txt:
        return False
    sep = "" if (not txt or txt.endswith("\n")) else "\n"
    _write_bytes(p, (txt + sep + ("\n" if txt else "") + start + "\n" + body.rstrip("\n") + "\n" + end + "\n").encode("utf-8"))
    return True


def _workflow_files():
    """The two workflow templates shipped with the Action (integrations/github-action/workflows)."""
    from .repo_templates import WORKFLOWS
    from . import __version__
    # the Action lives in the open source CLI repo; pin it to the tag of the lp that wrote the workflow (the action then
    # installs that same lp version from PyPI)
    tag = "@v" + __version__
    return {k: v.replace("/integrations/github-action@v1", "/integrations/github-action" + tag)
            .replace("/integrations/github-action/comment@v1", "/integrations/github-action/comment" + tag) for k, v in WORKFLOWS.items()}


def init_repo(root=".", action=False, mcp=False, from_converter=None, force=False, quiet=False, lp_spec=None):
    """Write .logicpacks/ + AGENTS.md block (+ CLAUDE.md pointer) + .gitignore lines; back up everything it changes first."""
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise LpError("no such folder: %s" % root)
    if os.path.isdir(os.path.join(root, DIR)) and os.path.isfile(os.path.join(root, DIR, "pack.yaml")) and not force:
        raise LpError("%s already has .logicpacks/pack.yaml (use --force to rewrite, or `logicpacks repo refresh`)" % root)
    det = detect(root)
    conv = _from_converter(from_converter) if from_converter else None
    o, r, url = git_remote(root)
    name = re.sub(r"[^a-z0-9-]+", "-", (r or os.path.basename(root)).lower()).strip("-")[:62] or "repo"
    head = rulesmod.git(root, "rev-parse", "HEAD", check=False).strip() if rulesmod.has_commit(root) else ""
    branch = rulesmod.git(root, "symbolic-ref", "--short", "HEAD", check=False).strip() or "main"
    services = det["services"]
    if conv and conv.get("services"):
        services = conv["services"]
    manifest = {"protocol": PROTOCOL, "kind": "repo", "name": name,
                "summary": (conv or {}).get("summary") or "Run %s locally with real keys or local mocks." % (r or name),
                "repo": {"url": url or "", "default_branch": branch},
                "pinned": {"commit": head} if head else {},
                "run": (conv or {}).get("run") or det["run"] or {"setup": "", "start": "", "port": 3000, "health_url": ""},
                "services": services, "demo": "demo/", "skills": "skills/", "rules": "rules.yaml", "private_part": False}
    if from_converter:
        manifest["registry"] = {"converter": from_converter}
    rules = {"version": 1, "protected": det["protected"],
             "forbidden": [{"name": "lockfile", "pattern": "lockfile change", "level": "needs-approval",
                            "why": "Lockfile changes pull in code nobody reviewed line by line."},
                           {"name": "new-dependency", "pattern": "new dependency", "level": "needs-approval",
                            "why": "Every new dependency is code we ship and must keep patched; ask first."}],
             "limits": {"max_files_changed": 50, "max_lines": 2000},
             "agents": {"must_read": [], "ask_before": ["schema change", "new dependency"]}}
    created, originals = [], {}
    bdir = os.path.join(root, ".lp-backup", "init-%d" % int(time.time() * 1000))
    os.makedirs(bdir, exist_ok=True)

    def remember(rel):
        if rel in originals or rel in created:
            return
        b = _read_bytes(os.path.join(root, rel))
        if b is None:
            created.append(rel)
        else:
            originals[rel] = base64.b64encode(b).decode()

    for rel in ("AGENTS.md", "CLAUDE.md", ".gitignore", "PACK.md"):
        remember(rel)
    if os.path.isdir(os.path.join(root, DIR)):
        shutil.copytree(os.path.join(root, DIR), os.path.join(bdir, "logicpacks-dir"))
    else:
        created.append(DIR + "/")
    excl = os.path.join(root, ".git", "info", "exclude")
    if os.path.isdir(os.path.join(root, ".git")):
        remember(".git/info/exclude")
        _block_append(excl, GI_START, GI_END, ".lp-backup/")
    d = os.path.join(root, DIR)
    os.makedirs(os.path.join(d, "demo"), exist_ok=True)
    with open(os.path.join(d, "pack.yaml"), "w", encoding="utf-8") as f:
        f.write("# LogicPacks repo pack (Pack Protocol %s): %s/docs/repo\n" % (PROTOCOL, SITE) + yamlish.dumps(manifest) + "\n")
    with open(os.path.join(d, "rules.yaml"), "w", encoding="utf-8") as f:
        f.write("# Guardrails for contributors and their agents. Read from the BASE branch when a PR is checked.\n"
                "# levels: no-touch (fails) | maintainer-review (needs the logicpacks:approved label)\n" + yamlish.dumps(rules) + "\n")
    for s in services:
        seed = (conv or {}).get("demo", {}).get(s["name"]) or _demo_for(s)
        with open(os.path.join(d, "demo", "%s.json" % s["name"]), "w", encoding="utf-8") as f:
            json.dump(seed, f, indent=2)
            f.write("\n")
    with open(os.path.join(d, "demo", "README.md"), "w", encoding="utf-8") as f:
        f.write("# Demo data\n\nSeed records for the local mocks, one file per service: `<service>.json` = "
                "`{\"<collection>\": [records]}`.\nMade-up names and ids only, no personal data (`logicpacks scan` runs on it).\n"
                "`logicpacks up` copies these into `.logicpacks/.state/mock-state.json` on first run; changes you make while the app "
                "runs (e.g. an order's status) stay there. `logicpacks up --reset` starts over from this folder.\n")
    sk = os.path.join(d, "skills", "run-locally")
    os.makedirs(sk, exist_ok=True)
    with open(os.path.join(sk, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(_run_skill(manifest))
    for rel, body in ((conv or {}).get("skills") or {}).items():
        if re.match(r"^[a-z0-9-]+/[A-Za-z0-9_.\-/]+$", rel) and ".." not in rel:
            _write_bytes(os.path.join(d, "skills", rel), body.encode("utf-8"))
    _block_append(os.path.join(root, ".gitignore"), GI_START, GI_END, "\n".join(GITIGNORE_LINES))
    write_agents_block(root, manifest, rulesmod.parse(yamlish.dumps(rules)))
    cl = os.path.join(root, "CLAUDE.md")
    if os.path.isfile(cl):
        _block_append(cl, START, END, "See AGENTS.md (LogicPacks block): how to run this repo, its protected paths and Super Skills.\n@AGENTS.md")
    else:
        # Claude Code reads CLAUDE.md, not AGENTS.md: a two-line pointer (imports AGENTS.md), removed by --undo.
        _write_bytes(cl, ("%s\n@AGENTS.md\n%s\n" % (START, END)).encode("utf-8"))
    o2, r2 = owner_repo(root, manifest)
    _write_bytes(os.path.join(root, "PACK.md"), _pack_md(o2, r2, name).encode("utf-8")) if "PACK.md" in created else None
    if action:
        for rel, body in _workflow_files().items():
            if lp_spec and rel.endswith("logicpacks.yml"):
                body = body.rstrip("\n") + "\n        with:\n          lp-spec: \"%s\"\n" % lp_spec
            remember(rel)
            _write_bytes(os.path.join(root, rel), body.encode("utf-8"))
    if mcp:
        for rel in (".mcp.json", ".cursor/mcp.json"):
            remember(rel)
            p = os.path.join(root, rel)
            try:
                cur = json.load(open(p, encoding="utf-8")) if os.path.isfile(p) else {}
            except ValueError:
                cur = {}
            cur.setdefault("mcpServers", {})["logicpacks"] = {"command": "logicpacks", "args": ["mcp"]}
            _write_bytes(p, (json.dumps(cur, indent=2) + "\n").encode("utf-8"))
    util.save_json(os.path.join(bdir, "backup.json"), {"created": created, "originals": originals, "at": util.now()})
    register(root, quiet=True)
    res = {"root": root, "manifest": os.path.join(d, "pack.yaml"), "services": [s["name"] for s in services],
           "protected": [p["paths"][0] for p in det["protected"]], "stack": det["stack"], "backup": bdir,
           "badge": badge_snippets(o2, r2)}
    if not quiet:
        print("wrote .logicpacks/ (pack.yaml, rules.yaml, demo/, skills/run-locally), AGENTS.md block, CLAUDE.md pointer, .gitignore lines")
        print("stack: %s; services: %s; protected: %s" % (det["stack"], ", ".join(res["services"]) or "none",
                                                          ", ".join(res["protected"]) or "none (edit .logicpacks/rules.yaml)"))
        print("next: review .logicpacks/rules.yaml, then `logicpacks up` to try it, then commit .logicpacks/ AGENTS.md CLAUDE.md .gitignore")
        if res["badge"]:
            print("README badge:\n  " + res["badge"]["markdown"])
        print("undo everything: logicpacks init --repo --undo")
    return res


def _pack_md(o, r, name):
    link = "%s/github.com/%s/%s" % (SITE, o, r) if o else SITE
    return ("# This repo ships a LogicPacks pack\n\nRun it locally, no account: `logicpacks up` (real keys or local mocks).\n"
            "Give this link to your agent: %s\n\nManifest and rules: `.logicpacks/` (pack `%s`). Agents: see the LogicPacks block in "
            "AGENTS.md.\n" % (link, name))


def _run_skill(manifest):
    run = manifest.get("run") or {}
    svc = manifest.get("services") or []
    return """---
name: run-locally
description: Start this repo locally with LogicPacks (real keys or local stateful mocks), find the demo data, and check a change against the repo rules before finishing.
---
# Run this repo locally

## Start
1. `logicpacks up` (no account). It reads `.logicpacks/pack.yaml`, asks per service whether to use a real key or a mock,
   runs setup (`%s`) once, starts the app (`%s`) and waits for %s.
2. Without keys every service runs as a local stateful mock: changes you make (e.g. an order's status) stay after a refresh.
   Mock keys look like `lpmock_...`; the app gets the mock base URL in the env var named by `base_url_env`.
3. `logicpacks repo status` shows what is running; `logicpacks down` stops it; `logicpacks up --reset` restores the demo data.

## Services
%s

## Before you finish
- Run `logicpacks repo check` and fix every FAIL. Protected paths and why are in `.logicpacks/rules.yaml`.
- Never put key values in code or commits.
""" % (run.get("setup") or "-", run.get("start") or "-", run.get("health_url") or "the app",
       "\n".join("- %s: key `%s`, hosts %s, mock base URL env `%s`" % (s.get("name"), s.get("key"), ", ".join(s.get("hosts") or []),
                                                                         s.get("base_url_env") or "-") for s in svc) or "- none detected")


def _from_converter(slug):
    """The converter's generated manifest for a repo, through the registry API (public part only). Optional: any error -> None."""
    try:
        from . import client
        r = client.Registry(timeout=15)
        d = r.get("/v1/converter/%s/manifest" % slug.strip("/"), auth=False)
        return d if isinstance(d, dict) else None
    except Exception as e:
        sys.stderr.write("lp: converter manifest for %s not available (%s); using local detection\n" % (slug, e))
        return None


def undo_init(root="."):
    root = os.path.abspath(root)
    bd = os.path.join(root, ".lp-backup")
    runs = sorted(x for x in os.listdir(bd) if x.startswith("init-")) if os.path.isdir(bd) else []
    if not runs:
        raise LpError("nothing to undo (no .lp-backup/init-* in %s)" % root)
    last = os.path.join(bd, runs[-1])
    meta = util.load_json(os.path.join(last, "backup.json"), {}) or {}
    for rel in meta.get("created") or []:
        p = os.path.join(root, rel.rstrip("/"))
        if rel.endswith("/") and os.path.isdir(p):
            shutil.rmtree(p)
        elif os.path.isfile(p):
            os.remove(p)
            # remove folders we may have created (.github/workflows, .cursor) when empty
            dd = os.path.dirname(p)
            while dd.startswith(root) and dd != root and os.path.isdir(dd) and not os.listdir(dd):
                os.rmdir(dd)
                dd = os.path.dirname(dd)
    for rel, b64 in (meta.get("originals") or {}).items():
        _write_bytes(os.path.join(root, rel), base64.b64decode(b64))
    if os.path.isdir(os.path.join(last, "logicpacks-dir")):
        if os.path.isdir(os.path.join(root, DIR)):
            shutil.rmtree(os.path.join(root, DIR))
        shutil.copytree(os.path.join(last, "logicpacks-dir"), os.path.join(root, DIR))
    shutil.rmtree(last)
    if not os.listdir(bd):
        os.rmdir(bd)
    unregister(root)
    return {"restored": sorted((meta.get("originals") or {}).keys()), "removed": meta.get("created") or []}


# ------------------------------------------------------------------ local list (lp repo add / ls)
def _repos_file():
    return util.path("repos.json")


def register(root, quiet=False):
    root = os.path.abspath(root)
    d = util.load_json(_repos_file(), {}) or {}
    try:
        m = load_manifest(root)
    except LpError:
        m = {}
    d[root] = {"name": m.get("name") or os.path.basename(root), "repo": (m.get("repo") or {}).get("url"), "added": util.now()}
    util.save_json(_repos_file(), d)
    if not quiet:
        print("registered %s (%s); `logicpacks repo ls` lists your repo packs" % (d[root]["name"], root))
    return d[root]


def unregister(root):
    d = util.load_json(_repos_file(), {}) or {}
    if d.pop(os.path.abspath(root), None) is not None:
        util.save_json(_repos_file(), d)


def list_repos():
    d = util.load_json(_repos_file(), {}) or {}
    return [dict(v, root=k, present=os.path.isfile(os.path.join(k, DIR, "pack.yaml"))) for k, v in sorted(d.items())]


def link_skills(root):
    """Make the Super Skills loadable as skills by Claude Code (.claude/skills/<name>) and Agent Skills readers
    (.agents/skills/<name>): relative symlinks, listed in .git/info/exclude (local only; nothing committed changes).
    Existing folders with the same name are left alone."""
    made = []   # Windows: a symlink when allowed (Developer Mode / admin), else a copy marked .lp-managed
    excl = os.path.join(root, ".git", "info", "exclude")
    have = _read_file(excl) or ""
    add = []
    for sk in skills(root):
        for parent in (".claude/skills", ".agents/skills"):
            rel = "%s/%s" % (parent, sk["dir"])
            p = os.path.join(root, rel)
            if not os.path.lexists(p):
                os.makedirs(os.path.dirname(p), exist_ok=True)
                src = os.path.join(root, DIR, "skills", sk["dir"])
                try:
                    os.symlink(os.path.relpath(src, os.path.dirname(p)), p, target_is_directory=True)
                except (OSError, NotImplementedError):   # Windows without Developer Mode: no symlinks, use a copy
                    shutil.copytree(src, p)
                    open(os.path.join(p, ".lp-managed"), "w").close()
                made.append(rel)
            if (os.path.islink(p) or os.path.isfile(os.path.join(p, ".lp-managed"))) and ("/" + rel) not in have:
                add.append("/" + rel)
    if add and os.path.isdir(os.path.join(root, ".git", "info")):
        with open(excl, "a", encoding="utf-8") as f:
            f.write(("" if not have or have.endswith("\n") else "\n") + "\n".join(add) + "\n")
    return made


# ------------------------------------------------------------------ up / down / status
def _state_dir(root):
    p = os.path.join(root, DIR, ".state")
    os.makedirs(os.path.join(p, "logs"), exist_ok=True)
    return p


def _free_port(prefer=None):
    for p in ([prefer] if prefer else []) + [0]:
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            port = s.getsockname()[1]
            s.close()
            return port
        except OSError:
            s.close()
    raise LpError("no free port")


def key_status(name):
    """(source, detail): ('own', None) | ('grant', {owner, exp}) | ('expired', {owner, exp}) | (None, None). Never a value."""
    try:
        from . import vault
        if name in (vault.Vault().meta() or {}):
            return "own", None
    except Exception:
        pass
    remote = util.load_json(util.path("remote.json"), {}) or {}
    try:
        from . import keycmds
        ov = keycmds.refresh_remote()
        remote = util.load_json(util.path("remote.json"), {}) or {}
        for r in (ov or {}).get("received", []):
            if r.get("name") == name and r.get("status") != "active":
                exp_info = {"owner": r.get("owner"), "exp": r.get("exp"), "status": r.get("status")}
                if not any(v.get("name") == name for v in remote.values()):
                    return "expired", exp_info
    except Exception:
        pass
    for v in remote.values():
        if v.get("name") == name:
            if v.get("exp") and int(v["exp"]) <= util.now():
                return "expired", {"owner": v.get("owner"), "exp": v.get("exp"), "status": "expired"}
            return "grant", {"owner": v.get("owner"), "exp": v.get("exp")}
    return None, None


def choose_modes(manifest, force=None, per=None, ask=None, out=sys.stdout):
    """{service: (mode, note)}. force: 'mock'|'real'|None; per: {svc: mode}; ask(svc, have) -> mode, for an interactive person."""
    modes = {}
    for s in manifest.get("services") or []:
        name, key = s.get("name"), s.get("key")
        allowed = s.get("modes") or ["real", "mock"]
        want = (per or {}).get(name) or force
        src, info = key_status(key) if key else (None, None)
        have = src in ("own", "grant")
        note = ""
        if src == "expired":
            note = "your access to %s from @%s ended (%s); using local mocks for %s" % (
                key, (info or {}).get("owner") or "?", time.strftime("%Y-%m-%d %H:%M", time.localtime(int((info or {}).get("exp") or 0))), name)
        if want is None and ask and have and "real" in allowed and "mock" in allowed:
            want = ask(name, key, src)
        if want == "real" and not have:
            note = note or "no %s key here (own vault or a grant); using local mocks for %s" % (key, name)
            want = "mock"
        if want is None:
            want = "real" if have and "real" in allowed else "mock"
        if want not in allowed:
            raise LpError("%s does not allow mode %s (pack.yaml modes: %s)" % (name, want, ", ".join(allowed)))
        modes[name] = (want, note or ("real key (%s)" % src if want == "real" else "local mock"))
    return modes


def _seed_state(root, manifest, state_file, reset=False):
    if os.path.isfile(state_file) and not reset:
        return
    data = {}
    demo = os.path.join(root, DIR, (manifest.get("demo") or "demo/").rstrip("/"))
    for s in manifest.get("services") or []:
        p = os.path.join(demo, "%s.json" % s.get("name"))
        seed = util.load_json(p, None)
        if isinstance(seed, dict):
            for coll, recs in seed.items():
                if isinstance(recs, list):
                    data["%s/%s" % (s["name"], coll)] = recs
    with open(state_file + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(state_file + ".tmp", state_file)


def _alive(pid):
    return util.pid_alive(pid)   # os.kill(pid, 0) would send CTRL_C on Windows


def _spawn(cmd, cwd, env, log, shell=True):
    lf = open(log, "ab")
    kw = {"start_new_session": True} if not util.IS_WIN else {"creationflags": 0x00000200}
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, shell=shell, **kw)
    lf.close()
    return p.pid


def _kill(pid):
    if not pid or not _alive(pid):
        return False
    try:
        if util.IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
            return True
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False
    for _ in range(50):
        if not _alive(pid):
            return True
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    return True


def http_ok(url, timeout=3):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "logicpacks-up"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300, r.status
    except urllib.error.HTTPError as e:
        return False, e.code
    except Exception:
        return False, None


def _sub(s, env):
    return re.sub(r"\$\{(\w+)\}", lambda m: env.get(m.group(1), m.group(0)), s or "")


def _lp_cmd():
    from .keyd import lp_command
    return lp_command()


def _lp_env(env):
    """env for a child that runs this lp (`python -m lp` needs the package on PYTHONPATH when lp runs from source)."""
    env = dict(env, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1")
    pkg = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if ".pyz" not in pkg:
        env["PYTHONPATH"] = pkg + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _private_part(root, manifest, out):
    """Fetch the owner's private part when this machine was granted it; a clear line otherwise. Never fails `up`."""
    reg = manifest.get("registry") or {}
    if not manifest.get("private_part") or not reg.get("space") or not reg.get("pack"):
        return None
    try:
        from . import privpart
        res = privpart.pull(root, reg["space"], reg["pack"])
        out.write("private part: %d file(s) in .logicpacks/private/ (shared with you by the owner)\n" % len(res["files"]))
        return res
    except LpError as e:
        out.write("private part: not available here (%s); running with the public part only\n" % e)
    return None


def up(root=None, force=None, per=None, setup=True, reset=False, timeout=None, ask=None, out=sys.stdout, port=None):
    root = need_root(root or ".")
    m = load_manifest(root)
    run = m.get("run") or {}
    st = _state_dir(root)
    prev = util.load_json(os.path.join(st, "up.json"), {}) or {}
    if prev.get("app_pid") and _alive(prev["app_pid"]):
        down(root, quiet=True)
    _stale_warning(root, m, out)
    try:
        if link_skills(root):
            out.write("Super Skills linked for agents: .claude/skills/ and .agents/skills/ (local, not committed)\n")
    except OSError:
        pass
    _private_part(root, m, out)
    modes = choose_modes(m, force, per, ask, out)
    for svc, (mode, note) in modes.items():
        out.write("%-10s %s (%s)\n" % (svc, mode, note))
    env = dict(os.environ)
    port = port or _free_port(int(run.get("port") or 3000))
    env["PORT"] = str(port)
    env["LOGICPACKS_REPO"] = root
    info = {"root": root, "port": port, "modes": {k: v[0] for k, v in modes.items()}, "started": util.now()}
    mocks = [s for s in m.get("services") or [] if modes.get(s.get("name"), ("mock",))[0] == "mock"]
    reals = [s for s in m.get("services") or [] if modes.get(s.get("name"), ("",))[0] == "real"]
    routes = []
    if mocks:
        mport = _free_port()
        sf = os.path.join(st, "mock-state.json")
        _seed_state(root, m, sf, reset)
        info["mock_pid"] = _spawn(_lp_cmd() + ["repo", "mock-serve", "--port", str(mport), "--state", sf], root,
                                  _lp_env(os.environ), os.path.join(st, "logs", "mock.log"), shell=False)
        info["mock_url"] = "http://127.0.0.1:%d" % mport
        ok = False
        for _ in range(100):
            if http_ok(info["mock_url"] + "/_lp/health", 1)[0]:
                ok = True
                break
            time.sleep(0.1)
        if not ok:
            raise LpError("local mock did not start; see %s" % os.path.join(st, "logs", "mock.log"))
        for s in mocks:
            prov = PROVIDERS.get(s.get("provider") or "", {})
            base = "%s/%s%s" % (info["mock_url"], s["name"], prov.get("suffix", ""))
            if s.get("key"):
                env[s["key"]] = "lpmock_%s_%s" % (s["name"], hashlib.sha256(root.encode()).hexdigest()[:16])
            if s.get("base_url_env"):
                env[s["base_url_env"]] = base
            env["LP_MODE_%s" % re.sub(r"\W", "_", s["name"]).upper()] = "mock"
            for h in s.get("hosts") or []:
                routes.append("%s=%s/%s" % (h, info["mock_url"], s["name"]))
        env["LP_MOCK_ROUTES"] = ",".join(routes)
    for s in reals:
        env["LP_MODE_%s" % re.sub(r"\W", "_", s["name"]).upper()] = "real"
    priv = os.path.join(root, DIR, "private")
    for f in sorted(os.listdir(priv)) if os.path.isdir(priv) else []:
        if f.startswith(".env"):
            for line in (_read_file(os.path.join(priv, f)) or "").split("\n"):
                mm = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
                if mm and mm.group(1) not in env:
                    env[mm.group(1)] = mm.group(2).strip().strip("'\"")
    marker = os.path.join(st, "setup.done")
    want = hashlib.sha256(((run.get("setup") or "") + "|" + "|".join(
        str(os.path.getmtime(os.path.join(root, f))) for f in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "requirements.txt")
        if os.path.isfile(os.path.join(root, f)))).encode()).hexdigest()
    if setup and run.get("setup") and _read_file(marker) != want:
        out.write("setup: %s\n" % run["setup"])
        out.flush()
        # lpc-posix-ok: the pack's own run.setup command, run by the platform shell on purpose
        r = subprocess.run(run["setup"], shell=True, cwd=root, env=env, stdout=open(os.path.join(st, "logs", "setup.log"), "ab"),
                           stderr=subprocess.STDOUT)
        if r.returncode != 0:
            _kill(info.get("mock_pid"))
            raise LpError("setup failed (exit %d); see %s" % (r.returncode, os.path.join(st, "logs", "setup.log")))
        with open(marker, "w", encoding="utf-8") as f:
            f.write(want)
    start = _sub(run.get("start"), env)
    if not start:
        util.save_json(os.path.join(st, "up.json"), info)
        raise LpError("pack.yaml run.start is empty: add the command that starts the app")
    if reals:
        cmd = _lp_cmd() + ["run", "--keys", ",".join(s["key"] for s in reals if s.get("key")), "--", "sh", "-c", start]
        if util.IS_WIN:
            cmd = _lp_cmd() + ["run", "--keys", ",".join(s["key"] for s in reals if s.get("key")), "--", "cmd", "/c", start]
        info["app_pid"] = _spawn(cmd, root, _lp_env(env), os.path.join(st, "logs", "app.log"), shell=False)
    else:
        info["app_pid"] = _spawn(start, root, env, os.path.join(st, "logs", "app.log"))
    util.save_json(os.path.join(st, "up.json"), info)
    health = _sub(run.get("health_url"), env)
    info["url"] = re.sub(r"(https?://[^/]+).*", r"\1", health) if health else "http://127.0.0.1:%d" % port
    deadline = time.time() + float(timeout or run.get("health_timeout") or 120)
    ok, code = False, None
    while time.time() < deadline:
        if health:
            ok, code = http_ok(health, 3)
        elif run.get("health_cmd"):
            # lpc-posix-ok: the pack's own run.health_cmd, run by the platform shell on purpose
            ok = subprocess.run(_sub(run["health_cmd"], env), shell=True, cwd=root, env=env, capture_output=True).returncode == 0
        if ok or not _alive(info["app_pid"]):
            break
        time.sleep(0.5)
    info["healthy"] = ok
    info["health_status"] = code
    util.save_json(os.path.join(st, "up.json"), info)
    if not ok:
        tail = (_read_file(os.path.join(st, "logs", "app.log")) or "")[-1500:]
        from . import scan
        if scan.find_secrets(tail):
            tail = "<log tail withheld: it contains a secret-looking value>"
        raise LpError("the app did not become healthy (%s%s). Last log lines:\n%s" % (
            health or "health_cmd", " -> %s" % code if code else "", tail))
    out.write("up: %s (healthy)%s\n" % (info["url"], "; mocks at %s" % info["mock_url"] if info.get("mock_url") else ""))
    out.write("stop: logicpacks down    status: logicpacks repo status\n")
    out.write(RESHARE + "\n")
    return info


def down(root=None, quiet=False):
    root = need_root(root or ".")
    st = _state_dir(root)
    info = util.load_json(os.path.join(st, "up.json"), {}) or {}
    stopped = [k for k in ("app_pid", "mock_pid") if _kill(info.get(k))]
    try:
        os.remove(os.path.join(st, "up.json"))
    except OSError:
        pass
    if not quiet:
        print("stopped %s" % (", ".join(x.replace("_pid", "") for x in stopped) or "nothing (it was not running)"))
    return {"stopped": stopped}


def status(root=None):
    root = need_root(root or ".")
    m = load_manifest(root)
    info = util.load_json(os.path.join(_state_dir(root), "up.json"), {}) or {}
    run = m.get("run") or {}
    health = _sub(run.get("health_url"), dict(os.environ, PORT=str(info.get("port") or run.get("port") or 3000)))
    up_now = bool(info.get("app_pid") and _alive(info["app_pid"]))
    res = {"root": root, "name": m.get("name"), "running": up_now, "url": info.get("url"), "modes": info.get("modes") or {},
           "mock_url": info.get("mock_url") if info.get("mock_pid") and _alive(info["mock_pid"]) else None,
           "healthy": http_ok(health, 2)[0] if up_now and health else False,
           "pinned": (m.get("pinned") or {}).get("commit"), "head": rulesmod.git(root, "rev-parse", "HEAD", check=False).strip() or None,
           "services": [s.get("name") for s in m.get("services") or []], "skills": [s["dir"] for s in skills(root)]}
    return res


def _stale_warning(root, m, out):
    pinned = (m.get("pinned") or {}).get("commit")
    head = rulesmod.git(root, "rev-parse", "HEAD", check=False).strip()
    if pinned and head and pinned != head:
        stale = [r for r in check_refs(root) if r["stale"]]
        if stale:
            out.write("note: the code moved past the pinned commit and %d Super Skill reference(s) are stale (%s); "
                      "run `logicpacks repo refresh`\n" % (len(stale), ", ".join("%s/%s" % (r["skill"], r["id"]) for r in stale[:5])))


# ------------------------------------------------------------------ check / refresh
def check(root=".", base=None, head=None, staged=False, approved=False, scan_secrets=True):
    """Findings for a change. Rules (and the pack manifest) come from the base revision, never from the change."""
    groot = rulesmod.repo_root(root)
    if not groot:
        raise LpError("not a git repo: %s" % os.path.abspath(root))
    ch = rulesmod.collect(groot, base, head, staged)
    rules_txt = rulesmod.show(groot, ch.rules_rev, DIR + "/rules.yaml") if ch.rules_rev else None
    source = "%s:%s/rules.yaml" % (ch.rules_rev, DIR) if rules_txt is not None else "defaults (no rules.yaml on the base)"
    if rules_txt is None and not ch.rules_rev:
        p = os.path.join(groot, DIR, "rules.yaml")    # first commit of a repo: nothing to weaken yet
        if os.path.isfile(p):
            rules_txt, source = _read_file(p), "working tree (first commit)"
    try:
        rules = rulesmod.parse(rules_txt or "")
    except rulesmod.RulesError as e:
        raise LpError("rules on the base are invalid (%s): %s" % (source, e))
    rev = ch.head if ch.mode == "range" else None
    refs = []
    if rev and rulesmod.show(groot, rev, DIR + "/pack.yaml") is not None:
        refs = check_refs(groot, read=lambda p: rulesmod.show(groot, rev, p), rev=rev)
    elif not rev and os.path.isfile(os.path.join(groot, DIR, "pack.yaml")):
        refs = check_refs(groot, read=(lambda p: rulesmod.show(groot, ":", p)) if staged else None)
    findings = rulesmod.evaluate(ch, rules, approved=approved, scan_secrets=scan_secrets, skill_refs=refs)
    return ch, findings, source


def refresh(root=None, accept=False, out=sys.stdout):
    root = need_root(root or ".")
    m = load_manifest(root)
    refs = check_refs(root)
    stale = [r for r in refs if r["stale"]]
    for r in refs:
        out.write("%-6s %s/%s  %s%s\n" % ("STALE" if r["stale"] else "ok", r["skill"], r["id"], r["path"],
                                         ("  (%s)" % r["reason"]) if r["reason"] else ""))
    changed = False
    if accept or not stale:
        for sk in skills(root):
            rp = os.path.join(root, DIR, "skills", sk["dir"], "refs.yaml")
            if not os.path.isfile(rp):
                continue
            d = yamlish.load_file(rp) or {}
            dirty = False
            for i, c in enumerate(d.get("code") or []):
                cur = next((r for r in refs if r["skill"] == sk["dir"] and r["id"] == (c.get("id") or "code-%d" % (i + 1))), None)
                if cur and cur.get("sha256") and (cur["sha256"] != c.get("sha256") or cur.get("lines") != c.get("lines")):
                    c["sha256"], c["lines"] = cur["sha256"], cur["lines"]
                    dirty = True
            if dirty:
                with open(rp, "w", encoding="utf-8") as f:
                    f.write(yamlish.dumps(d) + "\n")
                changed = True
    head = rulesmod.git(root, "rev-parse", "HEAD", check=False).strip()
    if head and (not stale or accept):
        pinned = m.get("pinned") or {}
        if pinned.get("commit") != head:
            _set_pinned(root, head)
            changed = True
    write_agents_block(root)
    if stale and not accept:
        out.write("%d stale reference(s): update the Super Skill text, then `logicpacks repo refresh --accept` to re-pin\n" % len(stale))
    else:
        out.write("pinned %s%s\n" % (head[:12] if head else "-", "; refs updated" if changed else ""))
    return {"stale": stale, "refs": refs, "pinned": head, "changed": changed}


def _set_pinned(root, commit):
    p = os.path.join(root, DIR, "pack.yaml")
    txt = open(p, encoding="utf-8").read()
    if re.search(r"(?m)^pinned:\s*\n\s+commit:", txt):
        txt = re.sub(r"(?m)^(pinned:\s*\n\s+commit:\s*).*$", lambda mm: mm.group(1) + commit, txt)
    elif re.search(r"(?m)^pinned:.*$", txt):
        txt = re.sub(r"(?m)^pinned:.*$", "pinned:\n  commit: %s" % commit, txt)
    else:
        txt = txt.rstrip("\n") + "\npinned:\n  commit: %s\n" % commit
    with open(p, "w", encoding="utf-8") as f:
        f.write(txt)


# ------------------------------------------------------------------ badge
def badge_snippets(owner, repo):
    if not owner or not repo:
        return None
    img = "%s/badge/%s/%s.svg" % (SITE, owner, repo)
    link = "%s/github.com/%s/%s" % (SITE, owner, repo)
    return {"markdown": "[![Open in LogicPacks](%s)](%s)" % (img, link),
            "html": '<a href="%s"><img src="%s" alt="Open in LogicPacks"></a>' % (link, img),
            "static": "[![Open in LogicPacks](%s/badge.svg)](%s)" % (SITE, link), "link": link, "image": img}


# ------------------------------------------------------------------ CLI
def _print(obj, as_json):
    if as_json:
        sys.stdout.write(json.dumps(obj, indent=2, default=str) + "\n")
        return True
    return False


def cmd_init(a):
    if not a.repo:
        raise LpError("use `logicpacks init --repo` (a repo pack) or `logicpacks space init` (a space)")
    if a.undo:
        res = undo_init(a.dir)
        if not _print(res, a.json):
            print("restored %s; removed %s" % (", ".join(res["restored"]) or "-", ", ".join(res["removed"]) or "-"))
        return 0
    res = init_repo(a.dir, action=a.action, mcp=a.mcp, from_converter=a.from_converter, force=a.force, quiet=a.json, lp_spec=a.lp_spec)
    _print(res, a.json)
    return 0


def _ask_tty(svc, key, src):
    if not sys.stdin.isatty():
        return None
    ans = input("%s: use your real key %s (%s) or a local mock? [R/m] " % (svc, key, src)).strip().lower()
    return "mock" if ans.startswith("m") else "real"


def cmd_up(a):
    per = {}
    for kv in a.service or []:
        if "=" not in kv or kv.split("=", 1)[1] not in ("real", "mock"):
            raise LpError("--service expects NAME=real|mock")
        per[kv.split("=", 1)[0]] = kv.split("=", 1)[1]
    force = "mock" if a.mock else "real" if a.real else None
    out = sys.stderr if a.json else sys.stdout
    info = up(a.dir, force=force, per=per, setup=not a.no_setup, reset=a.reset, timeout=a.timeout,
              ask=None if (a.yes or a.json) else _ask_tty, out=out, port=a.port)
    _print(info, a.json)
    return 0


def _repo_share(a):
    from . import reposhare
    return reposhare.cmd_repo(a)


def _opened(a):
    """True when this project was opened with `logicpacks open` (lp/open.py runs it) rather than made with `init --repo`."""
    from . import superskills
    try:
        root = superskills.find_root(a.dir)
    except Exception:
        return False
    return os.path.exists(os.path.join(root, ".logicpacks", ".run", "opened.json"))


def _up_dispatch(a):
    """One `up` for both flows: `logicpacks open` projects (and --keys/--wire) use lp/open.py; repo packs use this module."""
    if a.keys or a.wire or _opened(a):
        from . import open as _open
        a.path = a.dir
        a.keys = a.keys or ("mock" if a.mock else "real" if a.real else "ask")
        a.wire = a.wire or "auto"
        return _open.cmd_up(a)
    return cmd_up(a)


def _down_dispatch(a):
    from . import open as _open, superskills
    try:
        root = superskills.find_root(a.dir)
    except Exception:
        root = None
    if root and _open.app_state(root):
        a.path = a.dir
        return _open.cmd_down(a)
    return cmd_down(a)


def cmd_down(a):
    res = down(a.dir, quiet=a.json)
    _print(res, a.json)
    return 0


def cmd_status(a):
    res = status(a.dir)
    if not _print(res, a.json):
        print("%s: %s%s" % (res["name"], "running at %s" % res["url"] if res["running"] else "not running",
                            " (healthy)" if res["healthy"] else ""))
        for k, v in sorted(res["modes"].items()):
            print("  %-10s %s" % (k, v))
        print("  pinned %s, HEAD %s; skills: %s" % ((res["pinned"] or "-")[:12], (res["head"] or "-")[:12], ", ".join(res["skills"]) or "-"))
    return 0


def cmd_check(a):
    approved = a.approved or os.environ.get("LP_APPROVED") == "1"
    ch, findings, source = check(a.dir, a.base, a.head, a.staged, approved=approved, scan_secrets=not a.no_scan)
    fmt = a.format or ("json" if a.json else "text")
    if fmt == "json":
        print(json.dumps(dict(rulesmod.as_json(findings, ch, source)), indent=2))
    elif fmt == "github":
        txt = rulesmod.format_github(findings)
        if txt:
            print(txt)
        print(rulesmod.format_text(findings, ch))
    elif fmt == "markdown":
        print(rulesmod.format_markdown(findings, ch))
    else:
        print(rulesmod.format_text(findings, ch))
        print("rules from: %s" % source)
    v = rulesmod.verdict(findings)
    return 0 if v == "pass" else 1


def cmd_refresh(a):
    res = refresh(a.dir, accept=a.accept, out=sys.stderr if a.json else sys.stdout)
    _print({"stale": res["stale"], "pinned": res["pinned"], "changed": res["changed"]}, a.json)
    return 1 if res["stale"] and not a.accept else 0


def cmd_add(a):
    root = need_root(a.dir)
    r = register(root, quiet=a.json)
    _print(dict(r, root=root), a.json)
    return 0


def cmd_ls(a):
    rows = list_repos()
    if not _print({"repos": rows}, a.json):
        for r in rows:
            print("%-24s %s%s" % (r["name"], r["root"], "" if r["present"] else "  (missing)"))
        if not rows:
            print("no repo packs yet (`logicpacks repo add` inside a repo with .logicpacks/)")
    return 0


def cmd_badge(a):
    root = find_root(a.dir) or os.path.abspath(a.dir)
    o, r = (a.repo.split("/", 1) if a.repo else owner_repo(root, load_manifest(root) if find_root(a.dir) else {}))
    b = badge_snippets(o, r)
    if not b:
        raise LpError("no GitHub remote found; pass --repo owner/name")
    from .remix import snippets
    b["edit_button"] = snippets(o, r)
    if not _print(b, a.json):
        print("Markdown:\n  %s\nHTML:\n  %s\nStatic badge:\n  %s" % (b["markdown"], b["html"], b["static"]))
        print("\nEdit this app (people make their own flavour: %s):\n  %s\n  %s\n(more: logicpacks edit-button)" % (
            b["edit_button"]["edit_url"], b["edit_button"]["markdown"], b["edit_button"]["html"]))
    return 0


def cmd_agents(a):
    p = write_agents_block(need_root(a.dir))
    print("updated the LogicPacks block in %s" % p)
    return 0


def cmd_mock_serve(a):
    from . import repo_mock
    return repo_mock.serve_forever(a.port, a.state)


def cmd_pack(a):
    """The repo pack as JSON: manifest, rules, skills (what an agent needs; read-only)."""
    root = need_root(a.dir)
    m = load_manifest(root)
    res = {"root": root, "manifest": m, "rules": load_rules(root), "skills": skills(root), "agents_md": os.path.join(root, "AGENTS.md")}
    if not _print(res, True):
        pass
    return 0


def add_parsers(sub):
    x = sub.add_parser("init", help="make this repo a LogicPacks repo pack: logicpacks init --repo [--action] [--mcp] (--undo restores)")
    x.add_argument("--repo", action="store_true", help="write .logicpacks/ (pack.yaml, rules.yaml, demo/, skills/) + AGENTS.md block")
    x.add_argument("--dir", default=".")
    x.add_argument("--action", action="store_true", help="also write .github/workflows/logicpacks.yml (+ the comment workflow)")
    x.add_argument("--mcp", action="store_true", help="also write .mcp.json and .cursor/mcp.json running `logicpacks mcp`")
    x.add_argument("--from-converter", help="start from the converter's manifest for this repo (owner/repo), via the registry")
    x.add_argument("--lp-spec", help="pip spec the Action installs (default: logicpacks)")
    x.add_argument("--force", action="store_true")
    x.add_argument("--undo", action="store_true", help="restore AGENTS.md/CLAUDE.md/.gitignore and remove what init created")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_init)
    for name, fn, hlp in (("up", cmd_up, "run this repo locally: real keys or local stateful mocks, then health-check it"),
                          ("down", cmd_down, "stop what `logicpacks up` started")):
        x = sub.add_parser(name, help=hlp)
        x.add_argument("dir", nargs="?", default=".")
        x.add_argument("--json", action="store_true")
        if name == "up":
            x.add_argument("--mock", action="store_true", help="every service as a local mock")
            x.add_argument("--real", action="store_true", help="every service with a real key (falls back to mocks where there is none)")
            x.add_argument("--service", action="append", metavar="NAME=real|mock")
            x.add_argument("--no-setup", action="store_true")
            x.add_argument("--reset", action="store_true", help="restore the mock state from .logicpacks/demo/")
            x.add_argument("--timeout", type=float)
            x.add_argument("--port", type=int)
            x.add_argument("--yes", action="store_true", help="do not ask; real where a key exists, else mock")
            x.add_argument("--keys", choices=["ask", "mock", "real"], help="opened repos (logicpacks open): ask | mock | real")
            x.add_argument("--wire", choices=["auto", "keyd", "env", "branch"], help="opened repos: how mocks are wired")
        x.set_defaults(fn=_up_dispatch if name == "up" else _down_dispatch)
    rp = sub.add_parser("repo", help="repo packs: check | refresh | status | add | ls | badge | agents | pack | share (private repos, E2E)")
    rs = rp.add_subparsers(dest="rcmd")
    x = rs.add_parser("check", help="check a change against .logicpacks/rules.yaml (rules read from the BASE)")
    x.add_argument("--dir", default=".")
    x.add_argument("--base", help="base ref/sha (a PR's target); default: HEAD vs the working tree")
    x.add_argument("--head", help="head ref/sha (default HEAD with --base)")
    x.add_argument("--staged", action="store_true", help="check the git index (pre-commit)")
    x.add_argument("--approved", action="store_true", help="the maintainer approved (logicpacks:approved label)")
    x.add_argument("--no-scan", action="store_true", help="skip the secret scan of added lines")
    x.add_argument("--format", choices=["text", "github", "json", "markdown"])
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_check)
    x = rs.add_parser("refresh", help="re-pin the commit and report stale Super Skill references (--accept re-pins them)")
    x.add_argument("--dir", default=".")
    x.add_argument("--accept", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_refresh)
    for name, fn, hlp in (("status", cmd_status, "what `logicpacks up` started here"), ("add", cmd_add, "register this repo pack locally"),
                          ("ls", cmd_ls, "repo packs registered on this machine"), ("agents", cmd_agents, "rewrite the AGENTS.md block"),
                          ("pack", cmd_pack, "the repo pack as JSON (manifest, rules, skills)")):
        x = rs.add_parser(name, help=hlp)
        x.add_argument("--dir", default=".")
        x.add_argument("--json", action="store_true")
        x.set_defaults(fn=fn)
    x = rs.add_parser("badge", help="README badge + 'Open in LogicPacks' link snippets")
    x.add_argument("--dir", default=".")
    x.add_argument("--repo", help="owner/name (default: the git remote)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_badge)
    x = rs.add_parser("share", help="private repos: share your repo's pack with devs, end-to-end encrypted (run in your clone)")
    x.add_argument("repo", nargs="?", help="github.com/<owner>/<repo> (default: this clone's origin)")
    x.add_argument("paths", nargs="*", help="extra local-only files or folders for the devs (encrypted)")
    x.add_argument("--dir", default=".", help="your clone (default: current folder)")
    x.add_argument("--to", action="append", help="@handle to grant (repeatable)")
    x.add_argument("--code", action="store_true", help="make a single-use pack code")
    x.add_argument("--env", action="append", help=".env file: secret values go to your local vault, config is encrypted")
    x.add_argument("--key", action="append", help="a key NAME in your local vault that devs will use (value stays here)")
    x.add_argument("--details", help="notes for the devs (encrypted)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_repo_share, action="share")
    x = rs.add_parser("mock-serve", help="internal: the local mock behind `logicpacks up`")
    x.add_argument("--port", type=int, required=True)
    x.add_argument("--state", required=True)
    x.set_defaults(fn=cmd_mock_serve)
    x = sub.add_parser("badge", help="README badge + link snippets for this repo (same as `logicpacks repo badge`)")
    x.add_argument("--dir", default=".")
    x.add_argument("--repo")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_badge)


def argparse_suppress():
    import argparse
    return argparse.SUPPRESS


# ------------------------------------------------------------------ MCP
_STR = {"type": "string"}
REPO_TOOLS = [
    {"name": "repo_pack", "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "title": "Repo pack"},
     "description": "The LogicPacks repo pack of the current repo (or `dir`): how to run it, services (real key or mock), protected "
                    "paths with why, forbidden changes, limits and the project Super Skills with their SKILL.md paths. Read-only. "
                    "Call before changing code in a repo that has .logicpacks/.",
     "inputSchema": {"type": "object", "properties": {"dir": dict(_STR, description="repo folder (default: current)")}, "required": []}},
    {"name": "repo_check", "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "title": "Repo check"},
     "description": "Check the working tree's changes (or base..head) against the repo's rules, read from the base commit: protected "
                    "paths, forbidden patterns, limits, secret-looking values (masked), stale Super Skill references. Read-only. Run "
                    "before you finish a change and fix every failure.",
     "inputSchema": {"type": "object", "properties": {"dir": _STR, "base": _STR, "head": _STR, "staged": {"type": "boolean"}}, "required": []}},
    {"name": "repo_up", "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False, "title": "Run repo"},
     "description": "RUNS CODE ON THIS COMPUTER: `logicpacks up` for the repo: setup once, then start the app with real keys (sealed, "
                    "never shown) or local stateful mocks with demo data, and wait for its health URL. Tell the user first.",
     "inputSchema": {"type": "object", "properties": {"dir": _STR, "mock": {"type": "boolean", "description": "force mocks for every service"}},
                     "required": []}},
]


def _mcp_pack(a):
    root = need_root(a.get("dir") or ".")
    return {"root": root, "manifest": load_manifest(root), "rules": load_rules(root), "skills": skills(root)}


def _mcp_check(a):
    ch, findings, source = check(a.get("dir") or ".", a.get("base"), a.get("head"), bool(a.get("staged")))
    return dict(rulesmod.as_json(findings, ch, source))


def _mcp_up(a):
    import io
    buf = io.StringIO()
    info = up(a.get("dir") or ".", force="mock" if a.get("mock") else None, out=buf)
    return dict(info, log=buf.getvalue())


REPO_HANDLERS = {"repo_pack": _mcp_pack, "repo_check": _mcp_check, "repo_up": _mcp_up}
