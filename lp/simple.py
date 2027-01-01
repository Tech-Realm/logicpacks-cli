"""The plain-sentence layer: lp push, lp edit, lp packs, lp pack rm, lp share/unshare, lp invites, notices.

Spaces live as local folders (git repos) under ~/.logicpacks/spaces/<space-id>. `lp push` also uploads the pack's
files (lint + secret scan first; the registry scans again) so people you share with can fetch them without git access.
"""
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid

from . import lint, packs, scaffold, scan, util, yamlish
from .util import LpError

SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".DS_Store", ".lp-bundle.json"}
TEXT_EXT = {".md", ".txt", ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json", ".yaml", ".yml", ".toml", ".sh", ".ps1",
            ".html", ".css", ".svg", ".sql", ".csv", ".ini", ".cfg", ".rb", ".go", ".rs", ".java", ".php", ".env.example", ""}
KEYLIKE = re.compile(r"\b([A-Z][A-Z0-9_]*(?:_KEY|_TOKEN|_SECRET|_PASSWORD|_API_KEY|_PAT|_WEBHOOK(?:_URL)?))\b")
ENV_REFS = [re.compile(r"os\.environ(?:\.get)?\(\s*[\"']([A-Z][A-Z0-9_]+)[\"']"), re.compile(r"os\.environ\[\s*[\"']([A-Z][A-Z0-9_]+)[\"']\s*\]"),
            re.compile(r"os\.getenv\(\s*[\"']([A-Z][A-Z0-9_]+)[\"']"), re.compile(r"process\.env\.([A-Z][A-Z0-9_]+)"),
            re.compile(r"process\.env\[\s*[\"']([A-Z][A-Z0-9_]+)[\"']\s*\]"), re.compile(r"\$\{?([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET))\}?"),
            re.compile(r"\$env:([A-Z][A-Z0-9_]+)")]
CATEGORY_WORDS = [("web-development", ("html", "css", "react", "vite", "next", "landing", "website", "navbar", "hero", "tailwind")),
                  ("scraping-automation", ("scrape", "crawler", "playwright", "puppeteer", "apify", "selenium", "cron")),
                  ("integrations", ("webhook", "stripe", "shopify", "oauth", "api client", "sdk")),
                  ("cloudflare", ("cloudflare", "wrangler", "cloudflared", "r2 bucket")),
                  ("data", ("csv", "pandas", "sql", "invoice", "report", "spreadsheet", "reconcil*")),
                  ("ai-agents", ("openai", "anthropic", "llm", "prompt", "agent", "claude", "gpt")),
                  ("devops", ("docker", "systemd", "deploy", "nginx", "kubernetes", "ansible"))]


def category_word(w):
    """A CATEGORY_WORDS entry as a whole-word pattern ('reconcil*': any word starting with it)."""
    return re.compile(r"\b%s%s" % (re.escape(w.rstrip("*")), r"\w*" if w.endswith("*") else r"\b"))


def handle():
    h = util.config().get("handle")
    if not h:
        raise LpError("sign in first: lp login (pick a @handle)")
    return h


def default_space_id(h=None):
    h = h or handle()
    if h == util.config().get("handle"):
        alt = (util.config().get("default_space") or {}).get(h)
        if alt:   # my own default was taken by another account before the registry kept these ids (see push)
            return alt
    return "%s-packs" % h.replace("_", "-")


def fallback_space_id(h):
    """Where lp push goes when <h>-packs was taken by someone else before the registry kept default ids for their handles
    (e2e r2). The registry keeps this id for @h too."""
    return "%s-packs-%s" % (h.replace("_", "-"), hashlib.sha256(h.encode()).hexdigest()[:4])


def _set_default_space(h, sid):
    c = util.config()
    d = dict(c.get("default_space") or {})
    if sid:
        d[h] = sid
    else:
        d.pop(h, None)
    c["default_space"] = d
    util.save_config(c)


def _default_taken(e):
    t = str(e)
    return " 409 " in t and "space id is not available" in t


def slug(s):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return (s or "pack")[:60]


def _files(root):
    """The pack's own files. Symlinks are never followed or read: one pointing at ../private.txt or ~/.ssh would publish what
    it points to (e2e r2, lp push followed them); _symlinks() lists what was left out."""
    for d, dirs, fs in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP and not x.startswith(".") and not os.path.islink(os.path.join(d, x)))
        for f in sorted(fs):
            if f in SKIP or f.startswith(".") and f not in (".gitignore", ".env.example"):
                continue
            if os.path.islink(os.path.join(d, f)):
                continue
            yield os.path.join(d, f)


def _symlinks(root):
    """Relative paths of the symlinks in a pack folder (files and folders) that a push leaves out."""
    out = []
    for d, dirs, fs in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP and not x.startswith("."))
        for x in sorted(dirs + fs):
            if os.path.islink(os.path.join(d, x)) and not (x in SKIP or x.startswith(".") and x not in (".gitignore", ".env.example")):
                out.append(os.path.relpath(os.path.join(d, x), root).replace(os.sep, "/"))
    return sorted(out)


def _skip_links(d, names):
    return {n for n in names if n in SKIP or os.path.islink(os.path.join(d, n))}


def _read(p, limit=200000):
    try:
        with open(p, "rb") as f:
            b = f.read(limit)
        return b.decode("utf-8") if b"\0" not in b[:4096] else None
    except (OSError, UnicodeDecodeError):
        return None


# ------------------------------------------------------------------ auto-scaffold
def infer(folder):
    files = list(_files(folder))
    rel = [os.path.relpath(f, folder).replace(os.sep, "/") for f in files]
    texts = {r: _read(f) for r, f in zip(rel, files) if os.path.getsize(f) < 300000}
    readme = next((texts[r] for r in rel if r.lower() in ("readme.md", "readme.txt", "readme") and texts.get(r)), "") or ""
    summary = ""
    for para in re.split(r"\n\s*\n", readme):
        line = " ".join(l.strip() for l in para.splitlines() if l.strip() and not l.strip().startswith(("#", "!", "[", "<", "```", "|")))
        if len(line) > 15:
            summary = line[:240]
            break
    name = slug(os.path.basename(os.path.abspath(folder)))
    hay = (readme + " " + " ".join(rel)).lower()
    cat = "general"
    for c, words in CATEGORY_WORDS:
        if any(category_word(w).search(hay) for w in words):   # whole words: 'r2' or 'next' inside other text is no hint
            cat = c
            break
    env = set()
    for r, t in texts.items():
        if not t:
            continue
        for rx in ENV_REFS:
            for m in rx.findall(t):
                if KEYLIKE.match(m) or m.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_URL")) and "WEBHOOK" in m:
                    env.add(m)
        if r.endswith((".env.example", ".env.sample")):
            env.update(KEYLIKE.findall(t))
    tools = []
    exts = {os.path.splitext(r)[1] for r in rel}
    if "package.json" in rel:
        tools.append("node")
    if ".py" in exts or "requirements.txt" in rel or "pyproject.toml" in rel:
        tools.append("python3")
    if ".sh" in exts:
        tools.append("sh")
    checks = []
    pkg = texts.get("package.json")
    if pkg:
        try:
            if (json.loads(pkg).get("scripts") or {}).get("test"):
                checks.append({"name": "npm-test", "run": "npm test", "timeout": 600})
        except ValueError:
            pass
    pys = [r for r in rel if r.endswith(".py") and not r.startswith(("spec/", "outcome/"))]
    if any(r.startswith("tests/") or os.path.basename(r).startswith("test_") for r in pys):
        checks.append({"name": "unittest", "run": "python3 -m unittest discover -q", "timeout": 600})
    elif pys:
        checks.append({"name": "python-compiles", "run": "python3 -m py_compile " + " ".join('"%s"' % r for r in pys[:30])})
    shs = [r for r in rel if r.endswith(".sh")]
    if shs:
        checks.append({"name": "shell-syntax", "run": " && ".join('sh -n "%s"' % r for r in shs[:20])})
    if not checks:
        main = next((r for r in rel if not r.startswith(("spec/", "outcome/"))), None)
        checks.append({"name": "files-present", "run": 'test -f "%s"' % main if main else "true"})
    return {"name": name, "category": cat, "summary": summary or "Reusable pack from %s" % os.path.basename(os.path.abspath(folder)),
            "env": sorted(env), "tools": tools, "checks": checks, "files": [r for r in rel if not r.startswith(("spec/", "outcome/"))]}


def scaffold_in_place(folder, h):
    info = infer(folder)
    e = yamlish._emit_scalar
    txt = ("name: %s\nversion: 0.1.0\ncategory: %s\nsummary: %s\nneeds: {env: %s, tools: %s}\ntested_with: [unverified]\n"
           "license: proprietary\nauthor: %s\n" % (info["name"], info["category"], e(info["summary"]), e(info["env"]), e(info["tools"]), h))
    def w(rel, body):
        p = os.path.join(folder, rel)
        if not os.path.exists(p):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(body)
    w("pack.yaml", txt)
    steps = "\n".join("%d. Use `%s`." % (i + 1, r) for i, r in enumerate(info["files"][:12])) or "1. ..."
    w("spec/SPEC.md", "# %s\n\n## Goal\n%s\n\n## Steps\n%s\n\n## Edge cases\n- Fill in what breaks and how to tell.\n\n"
                      "## Don'ts\n- Never put key values in files; use the env NAMES (%s) through lp run.\n"
                      % (info["name"], info["summary"], steps, ", ".join(info["env"]) or "none"))
    w("spec/source.md", "# Source\n\nPushed with `lp push` from a folder on %s. Add the redacted conversation or notes this came from.\n"
      % datetime.date.today().isoformat())
    w("outcome/checks.yaml", yamlish.dumps({"checks": info["checks"]}) + "\nrubric:\n  - The result matches the Goal in spec/SPEC.md.\n")
    return info


# ------------------------------------------------------------------ bundles
def bundle_files(pack_dir):
    out = []
    for p in _files(pack_dir):
        rel = os.path.relpath(p, pack_dir).replace(os.sep, "/")
        t = _read(p, 2 * 1024 * 1024)
        if t is not None:
            out.append({"path": rel, "text": t})
        else:
            with open(p, "rb") as f:
                b = f.read()
            if len(b) > 1024 * 1024:
                raise LpError("%s is over 1 MB; keep big media on a host and link it in refs/" % rel)
            out.append({"path": rel, "b64": base64.b64encode(b).decode()})
    return out


def files_hash(pack_dir):
    h = hashlib.sha256()
    for p in _files(pack_dir):
        rel = os.path.relpath(p, pack_dir).replace(os.sep, "/")
        if rel == "outcome/results.json":
            continue
        h.update(rel.encode() + b"\0")
        with open(p, "rb") as f:
            h.update(hashlib.sha256(f.read()).digest())
    return h.hexdigest()


def write_bundle(dest, files):
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    for f in files:
        p = os.path.join(dest, *f["path"].split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if "text" in f:
            with open(p, "w", encoding="utf-8", newline="") as fh:
                fh.write(f["text"])
        else:
            with open(p, "wb") as fh:
                fh.write(base64.b64decode(f["b64"]))


def _state(space_dir):
    return util.load_json(os.path.join(space_dir, ".lp-bundle.json"), {}) or {}


def _save_state(space_dir, st):
    with open(os.path.join(space_dir, ".lp-bundle.json"), "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2, sort_keys=True)


def fetch_space(sid, only_pack=None):
    """Download a space (or one pack) you can see into ~/.logicpacks/spaces/<sid>. Returns (dir, [packs fetched])."""
    from . import client
    reg = client.Registry()
    auth = client.have_identity()
    # ?pack= lets the registry count this install of a public pack (GET /v1/usage; once per account/address per day)
    info = reg.get("/v1/spaces/" + sid, params={"pack": only_pack} if only_pack else None, auth=auth)
    dest = util.path("spaces", sid)
    os.makedirs(dest, exist_ok=True)
    st = _state(dest)
    try:
        sp = reg.get("/v1/spaces/%s/packs/_space/bundle" % sid, auth=auth)
        for path, text in space_top_files(info, sp.get("files") or []).items():
            with open(os.path.join(dest, path), "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
    except LpError:
        if not os.path.exists(os.path.join(dest, "space.yaml")):
            scaffold.init_space(dest, sid, info.get("title") or sid, info.get("category") or "general", info.get("owner") or "-",
                                info.get("visibility") if info.get("visibility") in lint.VISIBILITY else "private")
    got = []
    conflicts = []
    for p in info.get("packs") or []:
        name = p.get("name")
        if only_pack and name != only_pack:
            continue
        try:
            b = reg.get("/v1/spaces/%s/packs/%s/bundle" % (sid, name), auth=auth)
        except LpError:
            continue
        pdir = os.path.join(dest, name)
        prev = st.get(name) or {}
        if prev.get("removed"):                  # shared again: it counts as ours again
            prev = st[name] = {k: v for k, v in prev.items() if k != "removed"}
        if prev.get("version") == b["version"] and os.path.isdir(pdir):
            continue
        if os.path.isdir(pdir) and prev.get("hash") and files_hash(pdir) != prev["hash"]:
            conflicts.append(name)
            continue
        write_bundle(pdir, b["files"])
        st[name] = {"version": b["version"], "hash": files_hash(pdir), "author": b.get("author")}
        got.append("%s %s" % (name, b["version"]))
    if not only_pack:            # a pack we downloaded that the registry no longer lists for us: unshared (r2-packs-revoked-packs-still-searchable)
        listed = {p.get("name") for p in info.get("packs") or []}
        for name, v in st.items():
            if name != "_meta" and isinstance(v, dict) and v.get("version") and name not in listed and not v.get("removed"):
                v["removed"] = util.now()
    st["_meta"] = dict({k: v for k, v in (st.get("_meta") or {}).items() if k != "removed"},
                       owner=info.get("owner"), role=info.get("role"), fetched=util.now())
    _save_state(dest, st)
    return dest, got, conflicts


def access_removed(root, name=None, st=None):
    """True when a downloaded space (or one of its packs) is no longer shared with us: kept only as a local copy, never found,
    listed or run as a pack (r2-packs-revoked-packs-still-searchable)."""
    if not os.path.isfile(os.path.join(root, ".lp-bundle.json")):
        return False
    st = _state(root) if st is None else st
    if (st.get("_meta") or {}).get("removed"):
        return True
    return bool(name and isinstance(st.get(name), dict) and st[name].get("removed"))


SPACE_TOP = ("space.yaml", "README.md", "AGENTS.md", "INDEX.md")
_INDEX_PACK = re.compile(r"^### (\S+)(?: |$)")
_README_ROW = re.compile(r"^\| \[([^\]]+)\]\(")


def _keep_index(text, names):
    """INDEX.md with only the `### <pack> <version>` sections of packs in names (an older registry served the owner's whole
    index to anyone given one pack, removed packs included: r2-packs-space-index-leaks-all-packs)."""
    from . import maintain
    out, keep = [], True
    for line in text.splitlines(True):
        m = _INDEX_PACK.match(line)
        if m:
            keep = m.group(1) in names
        elif line.startswith("## ") or line.startswith("# ") or line.startswith(maintain.END):
            keep = True
        if keep:
            out.append(line)
    return "".join(out)


def _keep_readme_rows(text, names):
    return "".join(l for l in text.splitlines(True) if not (_README_ROW.match(l) and _README_ROW.match(l).group(1) not in names))


def _space_rows(info):
    """maintain._pack_rows from what the registry says this reader can see (GET /v1/spaces/<sid>)."""
    rows = []
    for p in info.get("packs") or []:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        wf = p.get("workflow")
        wf = [str(s.get("use") if isinstance(s, dict) else s) for s in wf] if isinstance(wf, list) else ([] if wf else None)
        rows.append({"name": p["name"], "version": str(p.get("version")), "category": p.get("category") or "-",
                     "summary": str(p.get("summary") or "").replace("\n", " "), "env": list(p.get("env") or []),
                     "tools": list(p.get("tools") or []), "tested_with": list(p.get("tested_with") or []), "rel": p["name"],
                     "status": p.get("check_status") or "unchecked", "goal": "", "workflow": wf})
    return sorted(rows, key=lambda r: (r["category"], r["name"]))


def space_top_files(info, served):
    """The space's top files written on fetch, keeping only packs this reader can read (info["packs"]). Someone given some packs
    gets files built here from those packs alone, never the served text; a whole-space reader keeps the served files (the
    owner's prose), with entries for packs the registry no longer lists dropped."""
    from . import maintain
    names = {p.get("name") for p in info.get("packs") or [] if isinstance(p, dict)}
    served = {f.get("path"): f.get("text") for f in served if isinstance(f, dict) and isinstance(f.get("text"), str)}
    if info.get("role") not in (None, "", "pack"):
        out = {k: v for k, v in served.items() if k in SPACE_TOP}
        if "INDEX.md" in out:
            out["INDEX.md"] = _keep_index(out["INDEX.md"], names)
        if "README.md" in out:
            out["README.md"] = _keep_readme_rows(out["README.md"], names)
        return out
    rows = _space_rows(info)
    env = sorted({e.get("name") if isinstance(e, dict) else e for e in info.get("env") or []} & {e for r in rows for e in r["env"]})
    sd = {"id": info.get("id"), "title": info.get("title") or info.get("id"), "category": info.get("category") or "general",
          "visibility": info.get("visibility") if info.get("visibility") in lint.VISIBILITY else "private", "owner": info.get("owner") or "-",
          "env": env}
    readme = "# %s\n\nCategory: %s. Visibility: %s.\n" % (sd["title"], sd["category"], sd["visibility"])
    return {"space.yaml": yamlish.dumps(sd).replace("env: null", "env: []") + "\n",
            "README.md": maintain.replace_block(readme, maintain.readme_block(sd, rows)),
            "AGENTS.md": maintain.replace_block(scaffold.AGENTS_TMPL.format(id=sd["id"]), maintain.agents_block(sd, rows)),
            "INDEX.md": "%s\n%s\n%s\n" % (maintain.START, maintain.index_doc(sd, rows).rstrip(), maintain.END)}


def space_upload_files(sdir):
    """What lp push sends as the `_space` bundle: the owner's prose only. INDEX.md and the generated pack lists stay local; the
    registry builds them for each reader from the packs that reader may see."""
    from . import maintain
    out = []
    for f in ("space.yaml", "README.md", "AGENTS.md"):
        p = os.path.join(sdir, f)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as fh:
            text = fh.read()
        if f != "space.yaml":
            text = maintain.replace_block(text, "") if maintain.START in text else text
        out.append({"path": f, "text": text})
    return out


# ------------------------------------------------------------------ push
def _space_dir_for(sid):
    return util.path("spaces", sid)


def _ensure_space(sid, h, visibility, category="general"):
    d = _space_dir_for(sid)
    if not os.path.isfile(os.path.join(d, "space.yaml")):
        title = "@%s/packs" % h if sid == default_space_id(h) else sid
        scaffold.init_space(d, sid, title, "general" if sid == default_space_id(h) else category, h, visibility or "private")
    elif visibility:
        sy = os.path.join(d, "space.yaml")
        with open(sy, encoding="utf-8") as f:
            t = f.read()
        t2 = re.sub(r"(?m)^visibility:.*$", "visibility: %s" % visibility, t)
        if t2 != t:
            with open(sy, "w", encoding="utf-8", newline="\n") as f:
                f.write(t2)
    return d


def _declare_env(space_dir, pack_name, env):
    sy = os.path.join(space_dir, "space.yaml")
    d = yamlish.load_file(sy) or {}
    cur = d.get("env") or []
    names = {}
    for e in cur:
        if isinstance(e, dict):
            names[e.get("name")] = e
        elif isinstance(e, str):
            names[e] = {"name": e, "packs": []}
    changed = False
    for n in env:
        e = names.setdefault(n, {"name": n, "packs": []})
        if pack_name not in (e.get("packs") or []):
            e["packs"] = (e.get("packs") or []) + [pack_name]
            changed = True
    if changed or (env and not cur):
        d["env"] = list(names.values())
        with open(sy, "w", encoding="utf-8", newline="\n") as f:
            f.write(yamlish.dumps(d) + "\n")


def _git(d, *a):
    return subprocess.run(["git", "-C", d] + list(a), capture_output=True, text=True)


def _copy_pack(src, dst):
    if os.path.abspath(src) == os.path.abspath(dst):
        return
    keep = None
    if os.path.isdir(dst):
        rj = os.path.join(dst, "outcome", "results.json")
        keep = util.load_json(rj) if os.path.exists(rj) else None
        reviews = os.path.join(dst, "outcome", "reviews")
        keep_rev = None
        if os.path.isdir(reviews):
            keep_rev = util.path("tmp", "rev-" + uuid.uuid4().hex)
            shutil.copytree(reviews, keep_rev)
        shutil.rmtree(dst)
    else:
        keep_rev = None
    shutil.copytree(src, dst, ignore=_skip_links)   # symlinks stay behind: never copied, followed or uploaded
    if keep and not os.path.exists(os.path.join(dst, "outcome", "results.json")):
        with open(os.path.join(dst, "outcome", "results.json"), "w", encoding="utf-8") as f:
            json.dump(keep, f, indent=2)
    if keep_rev and not os.path.isdir(os.path.join(dst, "outcome", "reviews")):
        shutil.copytree(keep_rev, os.path.join(dst, "outcome", "reviews"))
        shutil.rmtree(keep_rev, ignore_errors=True)


def _changed_summary(old_dir, new_dir):
    def listing(d):
        out = {}
        if d and os.path.isdir(d):
            for p in _files(d):
                rel = os.path.relpath(p, d).replace(os.sep, "/")
                if rel in ("pack.yaml", "CHANGELOG.md", "outcome/results.json") or rel.startswith("outcome/reviews/"):
                    continue
                with open(p, "rb") as f:
                    out[rel] = hashlib.sha256(f.read()).hexdigest()
        return out
    a, b = listing(old_dir), listing(new_dir)
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    parts = []
    for label, xs in (("added", added), ("changed", changed), ("removed", removed)):
        if xs:
            parts.append("%s %s%s" % (label, ", ".join(xs[:5]), " +%d more" % (len(xs) - 5) if len(xs) > 5 else ""))
    return "; ".join(parts)


NEW_SPACE = {"ok": False, "made": None}    # push --new-space: yes, make it even when its id is close to one of yours


def _check_can_write(sid, h):
    """Refuse before touching any local file when the space belongs to someone else and we cannot write to it."""
    from . import client
    if sid == default_space_id(h):
        return
    try:
        s = client.Registry().get("/v1/spaces/" + urllib.parse.quote(sid), auth=True)
    except LpError as e:
        if " 404 " not in str(e):
            raise
        if os.path.isfile(os.path.join(_space_dir_for(sid), "space.yaml")):
            return   # ours, made here and not on the registry yet
        # a space this account can't see: new, a typo, or one it was removed from. A space can't be deleted, so not by accident
        import difflib
        known = sorted({sd.get("id") for _, sd in packs.local_spaces() if sd.get("id")} | {default_space_id(h)})
        near = difflib.get_close_matches(sid, known, n=1, cutoff=0.8)
        if near and not NEW_SPACE["ok"]:
            raise LpError("no space %s that you can see: nothing pushed. Did you mean %s? (A new space can't be deleted: to make "
                          "%s anyway, run again with --new-space.)" % (sid, near[0], sid))
        NEW_SPACE["made"] = sid
        return
    if s.get("role") not in ("owner", "write"):
        raise LpError("space %s belongs to @%s and you have %s access: nothing changed. Ask them to share it with write access "
                      "(lp share %s @%s --role write), or push to your own space." % (sid, s.get("owner"), s.get("role") or "no", sid, h))


def _set_field(pack_dir, key, value):
    p = os.path.join(pack_dir, "pack.yaml")
    with open(p, encoding="utf-8") as f:
        t = f.read()
    line = "%s: %s" % (key, value)
    t2 = re.sub(r"(?m)^%s:.*$" % re.escape(key), line, t, count=1) if re.search(r"(?m)^%s:" % re.escape(key), t) else \
        t.rstrip("\n") + "\n" + line + "\n"
    if t2 != t:
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(t2)


def push(path=".", space=None, message=None, public=False, quiet=False, authored_by=None):
    try:
        return _push_rollback(path, space, message, public, quiet, authored_by)
    except LpError as e:
        if space or not _default_taken(e):
            raise
    # my default space id is held by another account (taken before the registry kept <handle>-packs for its handle): nothing was
    # pushed and the local copy was rolled back. Use the fallback id, remember it as my default and push once more.
    h = handle()
    sid, alt = default_space_id(h), fallback_space_id(h)
    if sid == alt:
        raise LpError("your default space id %s is held by another account, nothing pushed. Push to a space of your own: "
                      "lp push %s --space <id>" % (sid, path))
    _set_default_space(h, alt)
    print("lp: your default space id %s is held by another account; your packs go to %s from now on." % (sid, alt),
          file=sys.stderr)
    try:
        return _push_rollback(path, None, message, public, quiet, authored_by)
    except LpError as e:
        if _default_taken(e):
            _set_default_space(h, None)
            raise LpError("your default space ids %s and %s are both held by other accounts, nothing pushed. Push to a space "
                          "of your own: lp push %s --space <id>" % (sid, alt, path))
        raise


def _push_rollback(path, space, message, public, quiet, authored_by):
    path = os.path.abspath(path)
    if os.path.isfile(os.path.join(path, "space.yaml")):
        raise LpError("this is a whole space: use lp space publish (or lp push <pack folder>)")
    h = handle()
    _check_can_write(space or default_space_id(h), h)
    authored_by = authored_by or os.environ.get("LP_AUTHORED_BY")
    if authored_by and not re.match(r"^(agent:[A-Za-z0-9_.\-]{1,40}|human:@?[a-z][a-z0-9_]{2,29})$", authored_by):
        raise LpError("--authored-by: agent:<name> (an AI agent wrote it) or human:@handle")
    sid0 = space or default_space_id(h)
    d0 = _space_dir_for(sid0)
    backup = util.path("tmp", "push-" + uuid.uuid4().hex)
    os.makedirs(backup)
    for f in ("pack.yaml", "CHANGELOG.md"):
        if os.path.exists(os.path.join(path, f)):
            shutil.copy(os.path.join(path, f), os.path.join(backup, "src-" + f))
    had_space = os.path.isdir(d0)
    pd0 = (yamlish.load_file(os.path.join(path, "pack.yaml")) or {}) if os.path.isfile(os.path.join(path, "pack.yaml")) else {}
    name0 = pd0.get("name") or slug(os.path.basename(path))
    from .lint import SLUG
    if not isinstance(name0, str) or not SLUG.match(name0):   # before anything is copied or sent (bug r4-packs-push-bad-name-401)
        shutil.rmtree(backup, ignore_errors=True)
        raise LpError("pack.yaml 'name' (%r) must be a lowercase slug (a-z, 0-9, -; at most 63 characters) that equals the folder "
                      "name. Nothing was pushed." % (str(name0)[:80],))
    sb = os.path.join(backup, "space")
    if had_space:   # only what a push touches: the space's top-level files (space.yaml, state, INDEX) and this one pack
        os.makedirs(sb)
        for f in os.listdir(d0):
            if os.path.isfile(os.path.join(d0, f)):
                shutil.copy2(os.path.join(d0, f), os.path.join(sb, f))
        if os.path.isdir(os.path.join(d0, name0)):
            shutil.copytree(os.path.join(d0, name0), os.path.join(sb, name0), symlinks=True)
    try:
        return _push(path, h, space, message, public, quiet, authored_by)
    except BaseException:
        # roll back: the source pack.yaml/CHANGELOG and the local space are as they were before
        for f in ("pack.yaml", "CHANGELOG.md"):
            b = os.path.join(backup, "src-" + f)
            if os.path.exists(b):
                shutil.copy(b, os.path.join(path, f))
        if had_space:
            for f in os.listdir(d0):
                if os.path.isfile(os.path.join(d0, f)) and not os.path.exists(os.path.join(sb, f)):
                    os.remove(os.path.join(d0, f))
            for f in os.listdir(sb):
                if os.path.isfile(os.path.join(sb, f)):
                    shutil.copy2(os.path.join(sb, f), os.path.join(d0, f))
            pdst = os.path.join(d0, name0)
            if os.path.abspath(path) != os.path.abspath(pdst):
                shutil.rmtree(pdst, ignore_errors=True)
                if os.path.isdir(os.path.join(sb, name0)):
                    shutil.copytree(os.path.join(sb, name0), pdst, symlinks=True)
        else:
            shutil.rmtree(d0, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(backup, ignore_errors=True)


def _push(path, h, space, message, public, quiet, authored_by):
    from . import client, maintain
    created = False
    if not os.path.isfile(os.path.join(path, "pack.yaml")):
        scaffold_in_place(path, h)
        created = True
    if authored_by:
        _set_field(path, "authored_by", authored_by)
    pd = yamlish.load_file(os.path.join(path, "pack.yaml")) or {}
    name = pd.get("name") or slug(os.path.basename(path))
    if pd.get("name") != os.path.basename(path) and os.path.basename(path) != name:
        pass
    links = _symlinks(path)
    if links:
        print("lp: left out %d symlink%s (a push never follows links, so nothing outside the folder is uploaded): %s"
              % (len(links), "" if len(links) == 1 else "s", ", ".join(links[:10]) + (" +%d more" % (len(links) - 10) if len(links) > 10 else "")),
              file=sys.stderr)
    found = scan.scan_paths([path])
    if found:
        lines = ["%s:%d %s %s" % (os.path.relpath(f["path"], path), f["line"], f["rule"], f["masked"]) for f in found[:10]]
        raise LpError("stopped: secret-looking value(s), nothing pushed. Move them to the vault (lp key add NAME) and use the "
                      "env name instead:\n  " + "\n  ".join(lines))
    sid = space or default_space_id(h)
    vis = "public-approved" if public else None
    sdir = _ensure_space(sid, h, vis, pd.get("category") or "general")
    dst = os.path.join(sdir, name)
    in_space = os.path.abspath(os.path.dirname(path)) == os.path.abspath(sdir)
    existed = os.path.isdir(dst) and not (in_space and created)
    snapshot = None
    if existed and not in_space:
        snapshot = util.path("tmp", "old-" + uuid.uuid4().hex)
        shutil.copytree(dst, snapshot)
    _copy_pack(path, dst)
    if os.path.basename(dst) != pd.get("name"):
        with open(os.path.join(dst, "pack.yaml"), encoding="utf-8") as f:
            t = f.read()
        with open(os.path.join(dst, "pack.yaml"), "w", encoding="utf-8", newline="\n") as f:
            f.write(re.sub(r"(?m)^name:.*$", "name: %s" % name, t, count=1))
    _declare_env(sdir, name, ((pd.get("needs") or {}).get("env")) or [])
    st = _state(sdir)
    prev = st.get(name) or {}
    version = str(pd.get("version"))
    if existed:
        changed = files_hash(dst) != prev.get("hash")
        if in_space:
            changed = files_hash(dst) != prev.get("hash")
        if not changed:
            if snapshot:
                shutil.rmtree(snapshot, ignore_errors=True)
            line = "No changes: %s v%s is current." % (("@%s/%s" % (h, name)) if sid == default_space_id(h) else "%s/%s" % (sid, name),
                                                       prev.get("version") or version)
            if not quiet:
                print(line)
            return {"name": name, "version": prev.get("version") or version, "unchanged": True, "line": line}
        if prev.get("version") and maintain.vtuple_ge(prev["version"], version):
            summary = message or _changed_summary(snapshot, dst) or "updated"
            try:   # fixes posted on this pack (logicpacks comment add <pack> --kind fix) go into the changelog and get released
                from . import ledger
                fix_lines, fix_ids = ledger.fix_lines(sid, name)
            except Exception:
                fix_lines, fix_ids = [], []
            version = maintain.bump_version(prev["version"], "patch")
            _set_version(dst, version)
            _changelog(dst, version, "\n- ".join(fix_lines + ([summary] if summary != "updated" or not fix_lines else [])))
        elif message:
            _changelog(dst, version, message)
    else:
        _changelog(dst, version, message or "first version")
        if os.path.abspath(path) != os.path.abspath(dst):
            _set_version(path, version)
    if snapshot:
        shutil.rmtree(snapshot, ignore_errors=True)
    # keep the source folder in step with the pushed version
    if os.path.abspath(path) != os.path.abspath(dst):
        for f in ("pack.yaml", "CHANGELOG.md"):
            shutil.copy(os.path.join(dst, f), os.path.join(path, f))
    rep, _ = lint.lint(sdir)
    if not rep.ok:
        raise LpError("stopped: pack does not lint, nothing pushed:\n" + rep.text())
    ph = lint.placeholders(dst)
    if ph:
        raise LpError("stopped: the pack still has skeleton text, nothing pushed: %s. Write what it really does, then push "
                      "again." % "; ".join(ph))
    from . import routes as routemod
    pdd = yamlish.load_file(os.path.join(dst, "pack.yaml")) or {}
    chosen, sts = routemod.pick(pdd)
    from . import verify
    runs = 0
    for _ in range(verify.L2_RUNS):   # L2 = checks pass 3 of 3 runs; stop at the first failure
        runs += 1
        results, _ = packs.run_checks(dst, use_keys=True, out=open(os.devnull, "w"),
                                      extra_env={"LP_ROUTE": chosen["id"]} if chosen else None,
                                      env_names=chosen["needs"]["env"] if chosen else None)
        rec = maintain.record_results(dst, version, results, route=chosen["id"] if chosen else None)
        if not rec["ok"]:
            break
    lvl = verify.level(dst, version)
    if os.path.abspath(path) != os.path.abspath(dst):
        os.makedirs(os.path.join(path, "outcome"), exist_ok=True)
        shutil.copy(os.path.join(dst, "outcome", "results.json"), os.path.join(path, "outcome", "results.json"))
    maintain.docs_build(sdir)
    if not os.path.isdir(os.path.join(sdir, ".git")):
        _git(sdir, "init", "-q")
        with open(os.path.join(sdir, ".gitignore"), "a", encoding="utf-8") as f:
            f.write(".lp-bundle.json\n")
    _git(sdir, "add", "-A")
    _git(sdir, "commit", "-q", "--no-verify", "-m", "%s %s%s" % (name, version, (": " + message) if message else ""))
    if _git(sdir, "remote").stdout.strip():
        _git(sdir, "push", "-q")
    # register: metadata + files (both secret-scanned)
    packs.publish_root(sdir, quiet=True)
    reg = client.Registry()
    reg.put("/v1/spaces/%s/packs/%s/bundle" % (sid, name), {"version": version, "files": bundle_files(dst)})
    reg.put("/v1/spaces/%s/packs/_space/bundle" % sid, {"version": str(util.now()), "files": space_upload_files(sdir)})
    st = _state(sdir)
    st[name] = {"version": version, "hash": files_hash(dst), "author": h}
    _save_state(sdir, st)
    sinfo = reg.get("/v1/spaces/" + sid, auth=True)
    vis_out = {"public-approved": "public", "public-pending": "public review pending"}.get(sinfo.get("visibility"), sinfo.get("visibility"))
    where = ("@%s/%s" % (h, name)) if sid == default_space_id(h) else "%s/%s" % (sid, name)
    # the runs of this push: results.json may also hold older runs of this version (a re-push, or a copied pack folder)
    checks = ("%d check%s passed %d of %d runs" % (rec["passed"], "" if rec["passed"] == 1 else "s", runs, runs)) if rec["ok"] else \
        "%d of %d checks FAILED (%s)" % (rec["total"] - rec["passed"], rec["total"], ", ".join(rec["failed"]))
    shallow = rec["ok"] and files_only_checks(dst)
    line = "Pushed %s v%s (%s). %s. Level %s %s%s.%s" % (
        where, version, vis_out, checks, lvl["code"], lvl["name"],
        " (its checks only test that files exist: add one that runs the pack's code)" if shallow else "",
        (" Next: " + lvl["next"]) if lvl.get("next") else "")
    if not quiet:
        print(line)
    out = {"name": name, "space": sid, "version": version, "checks": rec, "line": line, "path": dst}
    if locals().get("fix_ids"):
        try:
            client.Registry().post("/v1/packs/%s/%s/comments/release" % (sid, name), {"version": version, "ids": fix_ids})
            out["fix_line"] = "; ".join(fix_lines)
            out["fixes_released"] = fix_ids
        except LpError as e:
            out["fix_release_error"] = str(e)
    return out


_FILES_ONLY = re.compile(r"^\s*(test\s+-[efdrs]\s+\S+|\[\s+-[efdrs]\s+\S+\s+\]|ls(\s+-\w+)*(\s+\S+)*|true|:)\s*$")


def files_only_checks(pack_dir):
    """True when every check in outcome/checks.yaml only tests that files exist (test -f, ls): it passes without running anything."""
    try:
        cs = (yamlish.load_file(os.path.join(pack_dir, "outcome", "checks.yaml")) or {}).get("checks") or []
    except Exception:
        return False
    runs = [str(c.get("run") or "") for c in cs if isinstance(c, dict)]
    return bool(runs) and all(r and all(_FILES_ONLY.match(part) for part in re.split(r"&&|;|\n", r) if part.strip()) for r in runs)


def _set_version(pack_dir, version):
    p = os.path.join(pack_dir, "pack.yaml")
    with open(p, encoding="utf-8") as f:
        t = f.read()
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(re.sub(r"(?m)^version:.*$", "version: %s" % version, t, count=1))


def _changelog(pack_dir, version, line):
    p = os.path.join(pack_dir, "CHANGELOG.md")
    try:
        with open(p, encoding="utf-8") as f:
            cur = f.read()
    except OSError:
        cur = "# Changelog\n"
    if ("## %s " % version) in cur:
        return
    head, _, rest = cur.partition("\n")
    entry = "## %s - %s\n\n- %s\n" % (version, datetime.date.today().isoformat(), line)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(head + "\n\n" + entry + ("\n" + rest.strip() + "\n" if rest.strip() else ""))


def cmd_push(a):
    NEW_SPACE.update(ok=bool(getattr(a, "new_space", False)), made=None)
    try:
        r = push(a.path, a.space, a.message, a.public, quiet=a.json, authored_by=getattr(a, "authored_by", None))
    except LpError as e:
        if " 409 " in str(e) and "/v1/spaces" in str(e) and a.space:
            raise LpError("space %s exists but you can't push to it (you are not a member of it any more, or it is another "
                          "account's id): nothing pushed. Ask its owner for write access, or push to your own space." % a.space)
        raise
    if NEW_SPACE.get("made") and not a.json:
        print("lp: %s is a NEW private space (spaces can't be deleted; `lp packs` lists yours)" % NEW_SPACE["made"], file=sys.stderr)
    if a.json:
        print(json.dumps(r, indent=2, default=str))
    return 0 if r.get("unchanged") or r["checks"]["ok"] else 1


# ------------------------------------------------------------------ edit / packs / rm
def _find_ref(ref):
    """'pack', 'space/pack', '@handle/pack' -> (space_id, pack)."""
    ref = ref.strip()
    if ref.startswith("@"):
        h, _, p = ref[1:].partition("/")
        return default_space_id(h), p
    if "/" in ref:
        s, _, p = ref.partition("/")
        return s, p
    return None, ref


def cmd_edit(a):
    sid, name = _find_ref(a.pack)
    try:
        path = packs.resolve_pack(("%s/%s" % (sid, name)) if sid else name)
    except LpError:
        if not sid:
            from . import client
            hits = [p for p in client.Registry().get("/v1/packs", params={"q": name}, auth=client.have_identity()).get("packs", [])
                    if p.get("name") == name]
            if not hits:
                raise LpError("no pack %s found (lp packs)" % name)
            sid = hits[0]["space"]
        d, got, conflicts = fetch_space(sid, only_pack=name)
        path = os.path.join(d, name)
        if not os.path.isdir(path):
            raise LpError("pack %s/%s is not available to you" % (sid, name))
    print(path)
    if not a.print_only:
        sys.stderr.write("edit the files there, then: lp push %s\n" % path)
    return 0


def cmd_packs(a):
    from . import client
    reg_own, reg_shared = [], []
    err = None
    if client.have_identity():
        try:
            r = client.Registry(timeout=8).get("/v1/me/packs", auth=True)
            reg_own, reg_shared = r["own"], r["shared"]
        except LpError as e:
            err = str(e)
    n_own = sum(len(s["packs"]) for s in reg_own)
    n_shared = sum(len(s["packs"]) for s in reg_shared)
    out = {"own": reg_own, "shared": reg_shared, "count": n_own, "spaces": len(reg_own), "shared_spaces": len(reg_shared),
           "shared_packs": n_shared, "registry_error": err}
    if err:      # no counts from the registry: the packs on this computer, never 'You have 0 packs'
        local = {}
        for p in packs.local_packs():
            local.setdefault(p["space"], []).append(p["name"])
        out["local"] = [{"space": k, "packs": sorted(v)} for k, v in sorted(local.items())]
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    if err:
        n = sum(len(x["packs"]) for x in out["local"])
        print("lp: %s.\nOn this computer: %d pack%s in %d space%s." % (packs.offline_reason(err), n, "" if n == 1 else "s",
                                                                     len(out["local"]), "" if len(out["local"]) == 1 else "s"))
        for x in out["local"]:
            print("  %-28s %s" % (x["space"], ", ".join(x["packs"]) or "-"))
        return 0
    print("You have %d pack%s in %d space%s; shared with you: %d pack%s in %d space%s." % (
        n_own, "" if n_own == 1 else "s", len(reg_own), "" if len(reg_own) == 1 else "s",
        n_shared, "" if n_shared == 1 else "s", len(reg_shared), "" if len(reg_shared) == 1 else "s"))
    for s in reg_own:
        print("  %-28s %-16s %s" % (s["space"], s["visibility"], ", ".join(s["packs"]) or "-"))
    for s in reg_shared:
        print("  %-28s from @%-11s %s (%s)" % (s["space"], s["owner"], ", ".join(s["packs"]) or "-", s["role"]))
    if err:
        print("(registry: %s)" % err)
    return 0


def cmd_pack_rm(a):
    from . import client
    sid, name = _find_ref(a.pack)
    path = packs.resolve_pack(("%s/%s" % (sid, name)) if sid else name)
    from . import maintain
    root = maintain.pack_space_root(path)
    sd = yamlish.load_file(os.path.join(root, "space.yaml")) or {}
    sid = sd.get("id")
    if not a.yes:
        if not sys.stdin.isatty():
            raise LpError("removing %s/%s needs confirmation: lp pack rm %s --yes" % (sid, name, a.pack))
        if input("Remove pack %s/%s from the space and the registry? [y/N] " % (sid, name)).strip().lower() not in ("y", "yes"):
            print("kept")
            return 1
    shutil.rmtree(path)
    st = _state(root)
    st.pop(name, None)
    _save_state(root, st)
    maintain.docs_build(root)
    if os.path.isdir(os.path.join(root, ".git")):
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "--no-verify", "-m", "remove %s" % name)
    try:
        client.Registry().delete("/v1/spaces/%s/packs/%s" % (sid, name))
    except LpError as e:
        print("registry not updated (%s)" % e)
    print("Removed %s/%s." % (sid, name))
    return 0


# ------------------------------------------------------------------ share / invites
def resolve_thing(thing):
    """-> (kind, target) for a key NAME, a space id, or a pack (name, space/pack, @h/pack)."""
    from . import vault
    if thing.startswith(("space:", "pack:", "key:")):
        k, t = thing.split(":", 1)
        if k == "pack" and "/" not in t:
            p = packs.resolve_pack(t)
            from . import maintain
            sd = yamlish.load_file(os.path.join(maintain.pack_space_root(p), "space.yaml")) or {}
            t = "%s/%s" % (sd.get("id"), os.path.basename(p))
        return k, t
    if re.match(r"^[A-Z][A-Z0-9_]+$", thing) and thing in vault.Vault().meta():
        return "key", thing
    sid, name = _find_ref(thing)
    if sid and name:
        return "pack", "%s/%s" % (sid, name)
    for root, sd in packs.local_spaces():
        if sd.get("id") == thing:
            return "space", thing
    try:
        p = packs.resolve_pack(thing)
        from . import maintain
        sd = yamlish.load_file(os.path.join(maintain.pack_space_root(p), "space.yaml")) or {}
        return "pack", "%s/%s" % (sd.get("id"), os.path.basename(p))
    except LpError:
        pass
    # a space on the registry with no local copy (made elsewhere, or with `space init` outside ~/.logicpacks/spaces)
    if re.match(r"^[a-z0-9][a-z0-9._-]*$", thing):
        from . import client
        if client.have_identity():
            try:
                client.Registry(timeout=15).get("/v1/spaces/%s" % thing, auth=True)
                return "space", thing
            except Exception:
                pass
    raise LpError("don't know what %r is: give a key NAME, a space id, or a pack (name or space/pack)" % thing)


def _role_word(kind, role):
    """The role as the accept line and space members say it: viewer / editor for packs and spaces (r4-packs-ledger-share-default-write)."""
    if kind in ("pack", "space"):
        from .identity import ROLE_OUT
        return ROLE_OUT.get(role, role)
    return role


def share(thing, to, role=None, ttl="7d", notify=None):
    from . import client, ed25519, keycmds
    to = to.strip().lower() if to.strip().startswith("~") else to.lstrip("@").lower()
    kind, target = resolve_thing(thing)
    body = {"to": to, "kind": kind, "target": target, "role": role}
    if kind == "key":
        meta = keycmds._vault().meta()
        keycmds.sync_key(target, meta[target])
        secs = util.parse_ttl(ttl)
        iid = "i_" + uuid.uuid4().hex[:10]
        h, sk, _ = client.identity()
        body.update(id=iid, ttl=secs, role="use",
                    owner_sig=client.b64e(ed25519.sign(sk, invite_canon(iid, target, to, secs))))
    r = client.Registry().post("/v1/invites", body)
    if kind == "key":
        keycmds.note_sent_invite(r.get("id") or body["id"], target, to)
    what = {"key": "key %s (use only, never the value)" % target, "space": "space %s" % target, "pack": "pack %s" % target}[kind]
    line = "Invited %s to %s as %s. Nothing is shared until they accept (invite %s)." % (to if to.startswith("~") else "@" + to, what, _role_word(kind, r.get("role") or role or "read"), r["id"])
    if kind == "key":
        hj = util.load_json(util.path("host.json"))
        if not hj or not hj.get("url"):
            line += " Keep your key host on for them: lp host up."
    if notify:
        from . import notify as nmod
        nmod.send(notify, "@%s invited @%s to %s on LogicPacks. Run: lp invites" % (util.config().get("handle"), to, what))
    return r, line


def invite_canon(iid, key, to, ttl):
    return json.dumps({"v": 1, "invite": iid, "kind": "key", "key": key, "to": to, "ttl": int(ttl)},
                      sort_keys=True, separators=(",", ":")).encode()


def cmd_invites(a):
    from . import client
    r = client.Registry().get("/v1/invites", auth=True)
    _cache_count(len(r["incoming"]), r["incoming"])
    if a.json:
        print(json.dumps(r, indent=2))
        return 0
    if not r["incoming"]:
        print("No pending invites.")
    for i in r["incoming"]:
        print("%s  from @%s: %s %s (%s), %s" % (i["id"], i["sender"], i["kind"], i["target"],
                                               {"write": "editor", "read": "viewer"}.get(i["role"], i["role"]),
                                               time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(i["created"]))))
    if r["incoming"]:
        print("Accept: lp invite accept <id> (or lp accept <id>)   Reject: lp invite reject <id>")
    pend = [o for o in r["outgoing"] if o["status"] == "pending"]
    if pend:
        print("Sent, waiting: " + ", ".join("%s to @%s (%s %s)" % (o["id"], o["recipient"], o["kind"], o["target"]) for o in pend))
    return 0


def space_page():
    """The person's own space page (the owner's door): where a space or pack invite can always be answered, signed in."""
    h = util.config().get("handle")
    return "https://logicpacks.io/u/%s" % h if h else "https://logicpacks.io/u"


def cmd_invite(a):
    from . import client, keycmds
    try:
        r = client.Registry().post("/v1/invites/%s/%s" % (a.id, a.action), {})
    except LpError as e:
        # A registry that keeps this for the space page (e2e r1): name that page, never leave only the command that was just refused.
        if getattr(e, "kind", None) == "launcher_only" and "/u/" not in str(e):
            raise LpError("%s\nYou can %s invite %s on your space page, signed in: %s" % (e, a.action, a.id, space_page()))
        raise plain_registry_error(e, "could not %s invite %s" % (a.action, a.id))
    _cache_count(None)
    if a.action == "accept":
        extra = ""
        if r["kind"] in ("space", "pack"):
            sid = r["target"].split("/")[0]
            only = r["target"].split("/", 1)[1] if r["kind"] == "pack" else None
            d, got, _ = fetch_space(sid, only_pack=only)
            changed = [n for n in local_edits(d) if not only or n == only]
            extra = " Downloaded to %s." % d if not changed else (
                " Kept your local changes to %s at %s: they are not the owner's version (delete the folder to get theirs)."
                % (", ".join(changed), d))
            hint = "lp pack use %s" % r["target"] if r["kind"] == "pack" else "lp pack find --space %s" % sid
        else:
            keycmds.refresh_remote()
            hint = "lp run --keys %s -- <command>" % r["target"]
        role = {"write": "editor", "read": "viewer"}.get(r["role"], r["role"]) if r["kind"] in ("space", "pack") else r["role"]
        print("Accepted: %s %s from @%s (%s).%s Next: %s" % (r["kind"], r["target"], r["from"], role, extra, hint))
    else:
        print("Invite %s %s." % (a.id, r["status"]))
    return 0


def unshare(thing, frm):
    from . import client, keycmds
    frm = frm.lstrip("@").lower()
    kind, target = resolve_thing(thing)
    if kind == "key":
        keycmds._local_revoke(target, frm)
        keycmds.close_sent_invites(target, frm)
        keycmds._reload_keyd()
    r = client.Registry().post("/v1/unshare", {"kind": kind, "target": target, "from": frm})
    return "Unshared %s %s from %s (effective now)." % (kind, target, frm if frm.startswith("~") else "@" + frm)


_REG_ERR = re.compile(r"^registry [A-Z]+ \S+: (\d{3}) (.*)$", re.S)


def plain_registry_error(e, doing):
    """A registry refusal in words ('registry POST /v1/invites: 404 no user x' -> 'could not share ...: no user x')."""
    m = _REG_ERR.match(str(e))
    if not m:
        return e
    code, msg = m.group(1), m.group(2).strip()
    low = msg.lower()
    if "already accepted" in low:
        msg = "it was already accepted (nothing to do; `lp invites` lists the ones still open)"
    elif "invite yourself" in low:
        msg = "that is you: share with someone else's @handle"
    elif low.startswith("ttl must be"):
        msg = "--ttl must be between 1 minute and 366 days (30m, 12h, 7d)"
    elif low.startswith("no user"):
        msg = "%s (check the @handle; `lp whoami` shows yours)" % msg
    elif code == "404" and low in ("not found", "no such invite", ""):
        msg = "no such invite (`lp invites` lists yours)"
    err = LpError("%s: %s" % (doing, msg))
    err.http = int(code)
    return err


def cmd_share(a):
    to = a.to or a.user
    if not to:
        raise LpError("who with? lp share %s @handle" % a.name)
    ttl = getattr(a, "ttl", None)
    kind = None
    if ttl is not None:
        kind, _ = resolve_thing(a.name)
        if kind != "key":     # a pack or space share has no end: it lasts until unshare
            raise LpError("--ttl is for keys only: a %s share lasts until you take it back (lp unshare %s @%s). Nothing was shared."
                          % (kind, a.name, to.lstrip("@")))
    try:
        r, line = share(a.name, to, a.role, ttl or "7d", getattr(a, "notify", None))
    except LpError as e:
        raise plain_registry_error(e, "could not share %s with %s" % (a.name, to if to.startswith(("@", "~")) else "@" + to))
    if "(use only, never the value)" in line:      # a key grant ends: say when (the default too)
        line += " The grant lasts %s after they accept%s." % (ttl or "7d", "" if ttl else " (--ttl changes it)")
    print(line)
    return 0


def cmd_unshare(a):
    print(unshare(a.name, a.user))
    return 0


# ------------------------------------------------------------------ notices
def _cache_count(n, items=None):
    c = util.config()
    c["invites_checked"] = time.time() if n is not None else 0
    c["invites_pending"] = n or 0
    if items is not None:
        c["invites_first"] = items[0] if items else None
    util.save_config(c)


def pending_notice(max_age=None):
    if max_age is None:
        max_age = float(os.environ.get("LP_NOTICE_CACHE", "0"))
    from . import client
    if not client.have_identity():
        return None
    c = util.config()
    if time.time() - c.get("invites_checked", 0) > max_age:
        try:
            r = client.Registry(timeout=3).get("/v1/invites", auth=True)
            _cache_count(len(r["incoming"]), r["incoming"])
            c = util.config()
        except Exception:
            return None
    n = c.get("invites_pending") or 0
    if not n:
        return None
    f = c.get("invites_first") or {}
    first = "from @%s: %s %s (%s)" % (f.get("sender"), f.get("kind"), f.get("target"),
                                              {"write": "editor", "read": "viewer"}.get(f.get("role"), f.get("role"))
                                              if f.get("kind") in ("space", "pack") else f.get("role")) if f else ""
    return "%d invite%s %s%s. Run lp invites." % (n, "" if n == 1 else "s", first, " and more" if n > 1 else "")


# ------------------------------------------------------------------ sync for downloaded (bundle) spaces
REMOVED_SPACE = "removed: you no longer have access; local copy only (delete the folder when you are done: %s)"


def removed_note(pack_dir):
    """A downloaded space that `lp space sync` found unshared: still usable from the local copy, and the person is told so."""
    root = os.path.dirname(pack_dir)
    if ((_state(root) if os.path.isfile(os.path.join(root, ".lp-bundle.json")) else {}).get("_meta") or {}).get("removed"):
        sys.stderr.write("lp: %s: removed: you no longer have access; running the local copy\n" % os.path.basename(root))


def sync_bundle_space(root):
    sid = (yamlish.load_file(os.path.join(root, "space.yaml")) or {}).get("id")
    try:
        d, got, conflicts = fetch_space(sid)
    except LpError as e:
        if not re.search(r"\b(403|404)\b", str(e)):
            raise
        # unshared (or deleted): the registry no longer shows it to us. Said in words, as for ledgers; `pack use` says it too.
        st = _state(root)
        st["_meta"] = dict(st.get("_meta") or {}, removed=util.now())
        _save_state(root, st)
        return {"space": sid, "path": root, "ok": True, "removed": True, "actions": [REMOVED_SPACE % root]}
    # same version, but files changed here: no newer copy to stop on, yet it is not the owner's version either
    edited = [n for n in local_edits(d) if n not in conflicts and not any(g.startswith(n + " ") for g in got)]
    conflicts = list(conflicts) + edited
    rep = {"space": sid, "path": root, "ok": not conflicts, "actions": ["updated " + ", ".join(got)] if got else
           (["up to date"] if not conflicts else [])}
    if conflicts:
        rep["why"] = "local edits in %s; not overwritten (lp push to propose your version, or delete the folder to re-fetch)" % ", ".join(conflicts)
    return rep


def freshen(pack_dir, timeout=6):
    """A pack someone shared with you, downloaded earlier: when the owner has pushed a newer version, get it now (or, when you
    changed your copy, say a newer one exists). Returns a sentence, or None when it is current or can't be asked."""
    root = os.path.dirname(os.path.abspath(pack_dir))
    if not os.path.isfile(os.path.join(root, ".lp-bundle.json")):
        return None              # your own pack or a git space: nothing to compare with
    name = os.path.basename(os.path.abspath(pack_dir))
    st = _state(root)
    prev = st.get(name) or {}
    sid = (yamlish.load_file(os.path.join(root, "space.yaml")) or {}).get("id") or os.path.basename(root)
    if not prev.get("version") or (st.get("_meta") or {}).get("owner") == handle_or_none():
        return None
    try:
        from . import client
        info = client.Registry(timeout=timeout).get("/v1/spaces/" + sid, auth=client.have_identity())
    except Exception:
        return None
    newer = {p.get("name"): str(p.get("version")) for p in info.get("packs") or []}.get(name)
    if not newer or newer == str(prev.get("version")):
        return None
    if name in local_edits(root, st):
        return "%s/%s %s is out (you have %s with your own changes, kept): delete %s to get it" % (sid, name, newer, prev["version"],
                                                                                                    os.path.join(root, name))
    try:
        fetch_space(sid, only_pack=name)
    except LpError as e:
        return "%s/%s %s is out (you have %s); it could not be downloaded: %s" % (sid, name, newer, prev["version"], e)
    return "updated %s/%s from %s to %s (the owner pushed a new version)" % (sid, name, prev["version"], newer)


def handle_or_none():
    return util.config().get("handle")


def local_edits(dest, st=None):
    """Packs of a downloaded space whose files differ from the copy that was downloaded (changed on this computer)."""
    st = _state(dest) if st is None else st
    return sorted(n for n, v in st.items() if n != "_meta" and isinstance(v, dict) and v.get("hash")
                  and os.path.isdir(os.path.join(dest, n)) and files_hash(os.path.join(dest, n)) != v["hash"])
