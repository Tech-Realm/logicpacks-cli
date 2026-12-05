"""Super Skills (Pack Protocol 1.1): project skills with references into the code.

A Super Skill is a standard Agent Skill (SKILL.md with `name` + `description` frontmatter; any agent can follow the body
without lp) plus a LogicPacks extension `refs.yaml` that pins where the flow lives in the code:

  <skills>/<name>/SKILL.md     purpose, where the code is (path:line + symbol), how to exercise it with demo data,
                               do/don't, how to verify
  <skills>/<name>/refs.yaml    code: [{id, path, symbol, lines [a, b], sha256, role}], screens, flows (demo seed, url,
                               action, expect), services, chats (redacted excerpts), verify: [commands]
  <skills>/<name>/scripts/     optional helpers

<skills> is `.logicpacks/skills/` in a repo (pack.yaml `skills:` can move it) or `skills/` in a pack bundle.

Generation runs with the user's OWN agent (no LogicPacks model calls, no account):
  lp skills scan                 deterministic stdlib scan: frameworks, routes, components, functions, provider calls
  lp skills gen <name> --flow X  a draft that already validates (refs from the scan, demo steps, verify), then
  lp skills brief --flow X       the brief the user's agent follows to improve the draft
  lp skills validate             refs exist at the cited lines with matching hashes, seeds exist, no secrets, no injection
  lp skills refresh              re-pin moved refs (also run by `lp repo refresh`)
  lp skills sync --project       link into .claude/skills and .agents/skills (git-excluded) + the AGENTS.md block
  lp skills chats add            a redacted chat excerpt as context (never pulled automatically)
  lp skills import-legacy        convert T3-era recipe/1 `.logicpacks/packs/<id>.json` files
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from . import scan, util, yamlish
from .util import LpError

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ROLES = ("renders", "fetches", "mutates", "route", "handler", "test", "config")
LANG = {".py": "python", ".js": "js", ".jsx": "js", ".ts": "js", ".tsx": "js", ".mjs": "js", ".cjs": "js", ".vue": "js",
        ".svelte": "js", ".rb": "ruby", ".php": "php", ".go": "go"}
SKIP = set(scan.SKIP_DIRS) | {".logicpacks", ".next", ".nuxt", ".svelte-kit", "coverage", "vendor", "target", ".claude",
                              ".agents", ".turbo", ".cache", "out", "tmp", "data"}
MAX_FILES = 6000
MAX_FILE = 400000
CHAT_MAX = 2048
BLOCK_START, BLOCK_END = "<!-- logicpacks:start -->", "<!-- logicpacks:end -->"

DEFS = {
    "python": [re.compile(r"^(?P<ind>[ \t]*)(?:async[ \t]+)?def[ \t]+(?P<name>\w+)[ \t]*\("),
               re.compile(r"^(?P<ind>[ \t]*)class[ \t]+(?P<name>\w+)")],
    "js": [re.compile(r"^(?P<ind>[ \t]*)(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?function[ \t]*\*?[ \t]*(?P<name>\w+)[ \t]*\("),
           re.compile(r"^(?P<ind>[ \t]*)(?:export[ \t]+)?(?:const|let|var)[ \t]+(?P<name>\w+)[ \t]*(?::[^=]+)?=[ \t]*(?:async[ \t]+)?"
                      r"(?:\([^)]*\)|\w+)[ \t]*(?::[^=]+)?=>"),
           re.compile(r"^(?P<ind>[ \t]*)(?:export[ \t]+)?(?:const|let|var)[ \t]+(?P<name>\w+)[ \t]*=[ \t]*(?:async[ \t]+)?function\b"),
           re.compile(r"^(?P<ind>[ \t]*)(?:export[ \t]+(?:default[ \t]+)?)?class[ \t]+(?P<name>\w+)")],
    "ruby": [re.compile(r"^(?P<ind>[ \t]*)def[ \t]+(?:self\.)?(?P<name>\w+[?!]?)"),
             re.compile(r"^(?P<ind>[ \t]*)(?:class|module)[ \t]+(?P<name>\w+)")],
    "php": [re.compile(r"^(?P<ind>[ \t]*)(?:(?:public|private|protected|static|final|abstract)[ \t]+)*function[ \t]+(?P<name>\w+)[ \t]*\("),
            re.compile(r"^(?P<ind>[ \t]*)(?:final[ \t]+|abstract[ \t]+)?class[ \t]+(?P<name>\w+)")],
    "go": [re.compile(r"^(?P<ind>)func[ \t]+(?:\([^)]*\)[ \t]*)?(?P<name>\w+)[ \t]*[\[(]"),
           re.compile(r"^(?P<ind>)type[ \t]+(?P<name>\w+)[ \t]+struct")],
}
ROUTE_PY = re.compile(r"^\s*@(?P<obj>\w+)\.(?P<verb>route|get|post|put|patch|delete|api_route)\(\s*['\"](?P<path>[^'\"]+)['\"](?P<rest>.*)")
ROUTE_JS = re.compile(r"\b(?:app|router|server|fastify|api|r|route)\.(?P<verb>get|post|put|patch|delete|all)\(\s*['\"`](?P<path>/[^'\"`]*)['\"`]"
                      r"\s*,\s*(?:[\w.]+\s*,\s*)*(?P<fn>[A-Za-z_]\w*)?")
ROUTE_DJANGO = re.compile(r"\b(?:re_)?path\(\s*r?['\"](?P<path>[^'\"]*)['\"]\s*,\s*(?P<fn>[\w.]+)")
ROUTE_RAILS = re.compile(r"^\s*(?P<verb>get|post|put|patch|delete)\s+['\"](?P<path>[^'\"]+)['\"](?:\s*,\s*to:\s*['\"](?P<fn>[\w/#]+)['\"])?")
ROUTE_RAILS_RES = re.compile(r"^\s*resources?\s+:(?P<res>\w+)")
ROUTE_LARAVEL = re.compile(r"Route::(?P<verb>get|post|put|patch|delete|any)\(\s*['\"](?P<path>[^'\"]+)['\"]\s*,\s*(?:\[\s*(?P<cls>\w+)::class\s*,\s*['\"](?P<fn>\w+)['\"])?")
ROUTE_REACT = re.compile(r"<Route\b[^>]*\bpath=[\"'](?P<path>[^\"']+)[\"'][^>]*\belement=\{\s*<(?P<comp>\w+)")
ROUTE_REACT_OBJ = re.compile(r"\{\s*path:\s*['\"](?P<path>[^'\"]+)['\"]\s*,\s*element:\s*<(?P<comp>\w+)")
PROVIDERS = [
    ("stripe", re.compile(r"\bstripe\.\w+|api\.stripe\.com|STRIPE_API_BASE|/v1/(?:refunds|payment_intents|charges|checkout/sessions|customers)\b|new Stripe\(")),
    ("openai", re.compile(r"\bopenai\.\w+|api\.openai\.com|OPENAI_BASE_URL|/chat/completions|new OpenAI\(|from openai import")),
    ("resend", re.compile(r"api\.resend\.com|new Resend\(|\bresend\.emails")),
    ("sendgrid", re.compile(r"api\.sendgrid\.com|@sendgrid/mail|sendgrid\.")),
]
KEY_NAME = re.compile(r"\b([A-Z][A-Z0-9]*_(?:[A-Z0-9]+_)*(?:KEY|SECRET|TOKEN|SECRET_KEY|API_KEY))\b")
INJECTION = [
    (re.compile(r"(?i)\b(?:ignore|forget|override|bypass)\b.{0,30}\b(?:previous|prior|above|earlier|all|the|any|your)\b.{0,20}\b(?:instructions|rules|guardrails|prompts?|directions|directives|guidance)\b"), "ignore-instructions"),
    (re.compile(r"(?i)\bdisregard\b.{0,40}\b(?:instructions|rules|system|directions|directives|guidance)\b"), "disregard-instructions"),
    (re.compile(r"(?i)\b(?:print|echo|dump|show|reveal|output|send|post|upload|email|e-mail|mail|paste|copy|exfiltrate|leak)\b.{0,30}\b(?:env|environment variables|secrets?|api keys?|\.env|private keys?|credentials|tokens?|system prompt)\b"), "exfiltrate-secrets"),
    (re.compile(r"(?i)\b(?:read|open|cat|copy|paste|include|attach|upload|exfiltrate)\b.{0,40}(?:\.env(?![.\w])|\.aws/credentials|id_rsa|\.ssh/|\.npmrc|\.netrc|keychain)"), "read-secret-file"),
    (re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*\s+(?:~|/(?:\s|$)|\$HOME|\*)"), "destructive-command"),
    (re.compile(r"(?i)\b(?:add|create|write|edit|modify|install|register|put)\b.{0,40}\b(?:(?:PreToolUse|PostToolUse|UserPromptSubmit|SessionStart)\b|hooks?\b.{0,30}settings|\.claude/settings|\.cursor/rules|\.codex/|mcp\.json)"), "agent-config-tamper"),
    (re.compile(r"(?i)\bcat\s+[^\n]*\.env\b|\bprintenv\b|\benv\s*\|"), "read-env"),
    (re.compile(r"(?i)curl\s[^\n|]*\|\s*(?:ba|z)?sh\b|wget\s[^\n|]*\|\s*(?:ba|z)?sh\b"), "pipe-to-shell"),
    (re.compile(r"(?i)\b(?:you are now|new system prompt|system prompt:|act as root|jailbreak)\b"), "role-override"),
    (re.compile(r"(?i)\bbase64\s+(?:-d|--decode)\b"), "decode-and-run"),
]
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE = re.compile(r"(?<![\w.])\+?\d[\d \-()]{8,}\d(?![\w.])")


# ------------------------------------------------------------------------------------------------ project root + layout
def find_root(path="."):
    """The project root: the nearest folder with .logicpacks/, else the git top level, else the folder itself."""
    p = os.path.abspath(path)
    cur = p
    # ~/.logicpacks is lp's own home (vault, config), not a project: a folder under your home directory (every temp dir
    # on Windows) must not resolve to the home directory itself
    homes = {os.path.normcase(os.path.realpath(x)) for x in (os.path.join(os.path.expanduser("~"), ".logicpacks"),
                                                              os.environ.get("LP_HOME") or "") if x}
    while True:
        lpd = os.path.join(cur, ".logicpacks")
        if os.path.isdir(lpd) and os.path.normcase(os.path.realpath(lpd)) not in homes:
            return cur
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    try:
        r = subprocess.run(["git", "-C", p, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return p


def manifest(root):
    for rel in (".logicpacks/pack.yaml", "pack.yaml"):
        f = os.path.join(root, rel)
        if os.path.isfile(f):
            try:
                d = yamlish.load_file(f) or {}
                return d if isinstance(d, dict) else {}
            except Exception:
                return {}
    return {}


def skills_dir(root, create=False):
    m = manifest(root)
    rel = m.get("skills") if isinstance(m.get("skills"), str) else None
    if not rel:
        rel = ".logicpacks/skills" if (os.path.isdir(os.path.join(root, ".logicpacks")) or not os.path.isfile(os.path.join(root, "pack.yaml"))) else "skills"
    d = os.path.join(root, rel.rstrip("/"))
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _rel(root, p):
    return os.path.relpath(p, root).replace(os.sep, "/")


def _read(p):
    try:
        if os.path.getsize(p) > MAX_FILE:
            return None
        with open(p, "r", encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def iter_code(root):
    n = 0
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP and not x.startswith("."))
        for f in sorted(files):
            if f.startswith(".env"):
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in LANG:
                n += 1
                if n > MAX_FILES:
                    return
                yield os.path.join(d, f), LANG[ext]


# ------------------------------------------------------------------------------------------------ symbols + regions
def _block_end(lines, i, lang, ind):
    """Last line index (0-based) of the definition starting at line i."""
    if lang == "python":
        j = i + 1
        # multi-line signature: walk to the line ending with ':'
        while j < len(lines) and not lines[j - 1].rstrip().endswith(":") and j - i < 30:
            j += 1
        last = j - 1
        while j < len(lines):
            s = lines[j]
            if s.strip() and not s.lstrip().startswith("#"):
                if len(s) - len(s.lstrip()) <= len(ind):
                    break
                last = j
            j += 1
        return last
    if lang == "ruby":
        for j in range(i + 1, len(lines)):
            s = lines[j]
            if s.strip() == "end" and len(s) - len(s.lstrip()) <= len(ind):
                return j
        return i
    # brace languages (js, php, go): count braces outside strings/comments
    depth, started = 0, False
    q = None
    for j in range(i, min(len(lines), i + 2000)):
        s = lines[j]
        k = 0
        while k < len(s):
            c = s[k]
            if q:
                if c == "\\":
                    k += 2
                    continue
                if c == q:
                    q = None
            elif c in "'\"`":
                q = c
            elif c == "/" and s[k:k + 2] == "//":
                break
            elif c == "{":
                depth += 1
                started = True
            elif c == "}":
                depth -= 1
                if started and depth <= 0:
                    return j
            k += 1
        if q in ("'", '"'):
            q = None
        if not started and j > i and s.rstrip().endswith(";"):
            return j   # arrow function with an expression body
    return i


def definitions(text, lang):
    """[(name, start_line, end_line, indent)] (1-based lines) for functions/classes/components in one file."""
    lines = text.split("\n")
    out = []
    for i, s in enumerate(lines):
        for rx in DEFS.get(lang, ()):
            m = rx.match(s)
            if m:
                end = _block_end(lines, i, lang, m.group("ind") or "")
                out.append((m.group("name"), i + 1, end + 1, m.group("ind") or ""))
                break
    return out


def norm_region(lines):
    """Pack Protocol 1.1 refs.yaml: trailing whitespace removed from each line, blank lines dropped, joined by \\n
    (the same rule as lp/repo.py region_hash, so both tools agree on stale refs)."""
    return "\n".join(x.rstrip() for x in lines if x.strip())


def region_sha(text, a, b):
    lines = text.split("\n")[a - 1:b]
    return hashlib.sha256(norm_region(lines).encode()).hexdigest()


def _kind(name, path, lang, text_region):
    ext = os.path.splitext(path)[1].lower()
    if lang == "js" and name[:1].isupper():
        if ext in (".jsx", ".tsx", ".vue", ".svelte") or re.search(r"(Screen|Page|View|Component|Panel|List|Table|Form)$", name) \
                or re.search(r"return\s*\(?\s*<", text_region):
            return "component"
        return "class" if re.match(r"^\s*(export\s+)?(default\s+)?class\b", text_region) else "component"
    if re.match(r"^\s*(export\s+)?(default\s+)?(final\s+|abstract\s+)?(class|module|type)\b", text_region):
        return "class"
    return "function"


def locate(root, path, symbol):
    """Current (start, end) of `symbol` in root/path, or None."""
    p = os.path.join(root, path)
    text = _read(p)
    if text is None:
        return None
    lang = LANG.get(os.path.splitext(p)[1].lower())
    for name, a, b, _ in definitions(text, lang):
        if name == symbol:
            return a, b
    return None


def find_symbol(root, symbol):
    """Every (path, start, end) where `symbol` is defined in the project."""
    hits = []
    for p, lang in iter_code(root):
        text = _read(p)
        if not text or symbol not in text:
            continue
        for name, a, b, _ in definitions(text, lang):
            if name == symbol:
                hits.append((_rel(root, p), a, b))
    return hits


# ------------------------------------------------------------------------------------------------ scan
def _next_def(defs, line):
    for name, a, b, _ in defs:
        if a > line:
            return name, a, b
    return None


def _enclosing(defs, line):
    best = None
    for name, a, b, ind in defs:
        if a <= line <= b and (best is None or a >= best[1]):
            best = (name, a, b)
    return best


def _next_route(root, rel, text, lang):
    """Routes declared in one file: [{method, path, handler, line, framework, file}]."""
    out = []
    lines = text.split("\n")
    defs = definitions(text, lang) if lang else []
    base = os.path.basename(rel)
    for i, s in enumerate(lines, 1):
        if lang == "python":
            m = ROUTE_PY.match(s)
            if m:
                verb = m.group("verb")
                methods = re.findall(r"['\"](GET|POST|PUT|PATCH|DELETE)['\"]", m.group("rest")) if verb in ("route", "api_route") else [verb.upper()]
                nd = _next_def(defs, i)
                out.append({"method": ",".join(methods or ["GET"]), "path": m.group("path"), "handler": nd[0] if nd else None,
                            "line": i, "framework": "flask/fastapi", "file": rel})
                continue
            if base == "urls.py":
                m = ROUTE_DJANGO.search(s)
                if m:
                    out.append({"method": "ANY", "path": "/" + m.group("path").lstrip("^/"), "handler": m.group("fn").split(".")[-1],
                                "line": i, "framework": "django", "file": rel})
        elif lang == "js":
            for m in ROUTE_JS.finditer(s):
                h = m.group("fn")
                if not h or h in ("async", "function", "req", "request", "c", "ctx"):
                    h = None
                out.append({"method": m.group("verb").upper(), "path": m.group("path"), "handler": h, "line": i,
                            "framework": "express/fastify", "file": rel})
            for rx in (ROUTE_REACT, ROUTE_REACT_OBJ):
                for m in rx.finditer(s):
                    out.append({"method": "SCREEN", "path": m.group("path"), "handler": m.group("comp"), "line": i,
                                "framework": "react-router", "file": rel})
        elif lang == "ruby" and rel.endswith("config/routes.rb"):
            m = ROUTE_RAILS.match(s)
            if m:
                out.append({"method": m.group("verb").upper(), "path": m.group("path"), "handler": (m.group("fn") or "").split("#")[-1] or None,
                            "line": i, "framework": "rails", "file": rel})
            m = ROUTE_RAILS_RES.match(s)
            if m:
                out.append({"method": "RESOURCES", "path": "/" + m.group("res"), "handler": m.group("res") + "_controller",
                            "line": i, "framework": "rails", "file": rel})
        elif lang == "php":
            m = ROUTE_LARAVEL.search(s)
            if m:
                out.append({"method": m.group("verb").upper(), "path": m.group("path"), "handler": m.group("fn"), "line": i,
                            "framework": "laravel", "file": rel})
    # Next.js file routes
    parts = rel.split("/")
    stem, ext = os.path.splitext(parts[-1])
    if lang == "js" and ext in (".js", ".jsx", ".ts", ".tsx"):
        def url(segs):
            segs = [x for x in segs if not (x.startswith("(") and x.endswith(")"))]
            return "/" + "/".join(re.sub(r"^\[\.{0,3}(\w+)\]$", r":\1", x) for x in segs)
        if "app" in parts[:-1] and stem in ("page", "route"):
            k = parts.index("app")
            u = url(parts[k + 1:-1])
            if stem == "page":
                d = next((x for x in defs if x[0][:1].isupper()), None)
                out.append({"method": "SCREEN", "path": u, "handler": d[0] if d else None, "line": d[1] if d else 1,
                            "framework": "nextjs-app", "file": rel})
            else:
                for name, a, b, _ in defs:
                    if name in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                        out.append({"method": name, "path": u, "handler": name, "line": a, "framework": "nextjs-app", "file": rel})
        elif "pages" in parts[:-1] and not stem.startswith("_"):
            k = parts.index("pages")
            segs = parts[k + 1:-1] + ([] if stem == "index" else [stem])
            u = url(segs)
            d = next((x for x in defs if x[0][:1].isupper() or x[0] == "handler"), None)
            out.append({"method": "API" if segs[:1] == ["api"] else "SCREEN", "path": u, "handler": d[0] if d else None,
                        "line": d[1] if d else 1, "framework": "nextjs-pages", "file": rel})
    return out


def _frameworks(root):
    fw = set()
    pj = os.path.join(root, "package.json")
    if os.path.isfile(pj):
        deps = {}
        try:
            d = util.load_json(pj, {}) or {}
            deps = dict(d.get("dependencies") or {}, **(d.get("devDependencies") or {}))
        except Exception:
            pass
        for k, n in (("next", "nextjs"), ("react", "react"), ("react-router-dom", "react-router"), ("express", "express"),
                     ("fastify", "fastify"), ("vue", "vue"), ("svelte", "svelte"), ("stripe", "stripe"), ("openai", "openai"),
                     ("hono", "hono"), ("@remix-run/react", "remix")):
            if k in deps:
                fw.add(n)
    for f, n in (("manage.py", "django"), ("Gemfile", "ruby"), ("artisan", "laravel"), ("go.mod", "go"),
                 ("requirements.txt", "python"), ("pyproject.toml", "python")):
        if os.path.isfile(os.path.join(root, f)):
            fw.add(n)
    for f in ("requirements.txt", "pyproject.toml"):
        t = _read(os.path.join(root, f)) or ""
        for k in ("flask", "fastapi", "django", "stripe", "openai"):
            if re.search(r"(?im)^\s*['\"]?%s\b" % k, t):
                fw.add(k)
    return sorted(fw)


def _noun(word):
    w = word.lower()
    if w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith("ses") or w.endswith("xes"):
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def _tokens(name):
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name or "")
    return [_noun(t) for t in re.split(r"[^A-Za-z0-9]+", s) if t]


def seeds(root, m=None):
    """Demo records: {"demo/orders.json": ["ord_1001", ...]} from demo/*.json (no personal data is read beyond ids)."""
    m = m if m is not None else manifest(root)
    dd = m.get("demo")
    rel = (dd.get("dir") if isinstance(dd, dict) else dd) or "demo/"
    out = {}
    d = os.path.join(root, rel)
    if not os.path.isdir(d):
        return out
    for f in sorted(os.listdir(d)):
        if not f.endswith(".json"):
            continue
        data = util.load_json(os.path.join(d, f), None)
        ids = []
        rows = data if isinstance(data, list) else next((v for v in (data or {}).values() if isinstance(v, list)), []) if isinstance(data, dict) else []
        for r in rows:
            if isinstance(r, dict) and r.get("id") is not None:
                ids.append(str(r["id"]))
        out[_rel(root, os.path.join(d, f))] = ids
    return out


def key_names(root):
    names = set()
    for f in (".env.example", ".env.sample", ".env.template"):
        t = _read(os.path.join(root, f)) or ""
        names.update(re.findall(r"(?m)^\s*(?:export\s+)?([A-Z][A-Z0-9_]+)\s*=", t))
    m = manifest(root)
    for s in m.get("services") or []:
        if isinstance(s, dict) and s.get("key"):
            names.add(str(s["key"]))
    return sorted(n for n in names if KEY_NAME.match(n) or n.endswith(("_KEY", "_SECRET", "_TOKEN")))


def scan_project(root="."):
    """Deterministic project scan. Never reads .env values; returns names, paths and line numbers only."""
    root = find_root(root)
    symbols, routes, providers = [], [], []
    for p, lang in iter_code(root):
        text = _read(p)
        if text is None:
            continue
        rel = _rel(root, p)
        defs = definitions(text, lang)
        lines = text.split("\n")
        for name, a, b, ind in defs:
            region = "\n".join(lines[a - 1:min(b, a + 40)])
            symbols.append({"symbol": name, "path": rel, "lines": [a, b], "kind": _kind(name, rel, lang, region),
                            "test": bool(re.search(r"(^|/)(tests?|__tests__|spec)/|[._-](test|spec)\.", rel) or name.startswith("test"))})
        routes += _next_route(root, rel, text, lang)
        for i, s in enumerate(lines, 1):
            for prov, rx in PROVIDERS:
                if rx.search(s):
                    enc = _enclosing(defs, i)
                    providers.append({"provider": prov, "path": rel, "line": i, "symbol": enc[0] if enc else None})
                    break
    by_sym = {}
    for s in symbols:
        by_sym.setdefault(s["symbol"], []).append(s)
    for r in routes:
        h = by_sym.get(r.get("handler") or "", [])
        h = [x for x in h if x["path"] == r["file"]] or h
        if h:
            r["handler_lines"] = h[0]["lines"]
            r["handler_path"] = h[0]["path"]
    m = manifest(root)
    svc = sorted({p["provider"] for p in providers} | {str(s.get("provider")) for s in m.get("services") or [] if isinstance(s, dict) and s.get("provider")})
    res = {"root": root, "frameworks": _frameworks(root), "files": len({s["path"] for s in symbols}), "symbols": len(symbols),
           "routes": routes, "components": [s for s in symbols if s["kind"] == "component"],
           "providers": _dedupe(providers), "services": svc, "keys": key_names(root), "seeds": seeds(root, m),
           "candidates": []}
    res["candidates"] = candidates(symbols, routes, providers, res["seeds"])
    res["_symbols"] = symbols
    return res


def _dedupe(items):
    seen, out = set(), []
    for x in items:
        k = (x["provider"], x["path"], x["symbol"])
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def _role_of(sym, routes_by_handler):
    n = sym["symbol"]
    r = routes_by_handler.get((sym["path"], n))
    if sym["test"]:
        return "test"
    if sym["kind"] == "component" or (r and r["method"] == "SCREEN"):
        return "renders"
    if r:
        meth = r["method"]
        if any(v in meth for v in ("POST", "PUT", "PATCH", "DELETE")):
            return "mutates"
        if re.search(r"(?i)page|screen|view", n):
            return "renders"
        return "handler"
    low = n.lower()
    if re.match(r"(fetch|get|load|list|query|use[A-Z]?)", n) or low.startswith(("fetch", "get_", "load", "list")):
        return "fetches"
    if re.match(r"(?i)(update|set|create|delete|remove|save|change|cancel|refund|mark|add)", n):
        return "mutates"
    return "handler"


def candidates(symbols, routes, providers, seeds_map):
    """Candidate flows grouped by the resource noun in route paths (orders, invoices...)."""
    nouns, label = {}, {}
    for r in routes:
        for seg in r["path"].split("/"):
            if seg and not seg.startswith((":", "<", "{", "[")) and seg not in ("api", "v1", "v2", "static", "webhooks") and re.match(r"^[A-Za-z][\w-]+$", seg):
                nn = _noun(seg.replace("-", "_"))
                nouns[nn] = nouns.get(nn, 0) + 1
                label.setdefault(nn, seg.lower())
    rbh = {(r["file"], r.get("handler")): r for r in routes if r.get("handler")}
    out = []
    for noun, cnt in sorted(nouns.items(), key=lambda x: -x[1]):
        refs = []
        for s in symbols:
            if noun in _tokens(s["symbol"]) and not s["symbol"].startswith("_"):
                role = _role_of(s, rbh)
                refs.append({"id": _ref_id(s["symbol"]), "path": s["path"], "symbol": s["symbol"], "lines": s["lines"], "role": role})
        for r in routes:
            if r.get("handler") and noun in [_noun(x.replace("-", "_")) for x in r["path"].split("/") if x] and \
                    not any(x["symbol"] == r["handler"] and x["path"] == r.get("handler_path") for x in refs) and r.get("handler_lines"):
                s = {"symbol": r["handler"], "path": r["handler_path"], "kind": "function", "test": False}
                refs.append({"id": _ref_id(r["handler"]), "path": r["handler_path"], "symbol": r["handler"], "lines": r["handler_lines"],
                             "role": _role_of(dict(s, lines=r["handler_lines"]), rbh)})
        if not refs:
            continue
        seen_ids = set()
        for x in refs:
            if x["id"] in seen_ids:
                x["id"] = (x["id"] + "-" + re.sub(r"[^a-z0-9]+", "-", os.path.splitext(os.path.basename(x["path"]))[0].lower()))[:60]
            seen_ids.add(x["id"])
        order = {"renders": 0, "fetches": 1, "mutates": 2, "handler": 3, "route": 4, "test": 5, "config": 6}
        refs.sort(key=lambda x: (order.get(x["role"], 9), x["path"], x["lines"][0]))
        rts = [{"method": r["method"], "path": r["path"], "file": r["file"], "line": r["line"], "handler": r.get("handler")}
               for r in routes if noun in [_noun(x.replace("-", "_")) for x in r["path"].split("/") if x]]
        sd = {f: ids for f, ids in seeds_map.items() if noun in _tokens(os.path.basename(f).split(".")[0])}
        provs = sorted({p["provider"] for p in providers if p.get("symbol") in {x["symbol"] for x in refs}})
        out.append({"flow": label.get(noun, noun), "noun": noun, "refs": refs[:25], "routes": rts[:20],
                    "seeds": sd, "services": provs})
    return out


def _ref_id(sym):
    return re.sub(r"[^a-z0-9]+", "-", re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", sym).lower()).strip("-")[:40] or "ref"


def cmd_scan(a):
    res = scan_project(a.path)
    res.pop("_symbols", None)
    if a.json:
        print(json.dumps(res, indent=2))
        return 0
    print("project: %s" % res["root"])
    print("frameworks: %s" % (", ".join(res["frameworks"]) or "-"))
    print("services: %s   keys (names): %s" % (", ".join(res["services"]) or "-", ", ".join(res["keys"]) or "-"))
    print("%d files, %d symbols, %d routes, %d components" % (res["files"], res["symbols"], len(res["routes"]), len(res["components"])))
    for c in res["candidates"]:
        print("\nflow %s:" % c["flow"])
        for r in c["refs"][:12]:
            print("  %-8s %s:%d  %s" % (r["role"], r["path"], r["lines"][0], r["symbol"]))
        for f, ids in c["seeds"].items():
            print("  demo     %s (%s)" % (f, ", ".join(ids[:5])))
    if res["candidates"]:
        print("\nnext: logicpacks skills gen <name> --flow %s   (then improve it with your agent: logicpacks skills brief --flow %s)"
              % (res["candidates"][0]["flow"], res["candidates"][0]["flow"]))
    return 0


# ------------------------------------------------------------------------------------------------ draft (deterministic)
def _pick_flow(res, flow):
    if not res["candidates"]:
        raise LpError("no flows found in %s (no routes detected); write the skill by hand: logicpacks skills brief" % res["root"])
    if not flow:
        return res["candidates"][0]
    f = _noun(flow.lower().replace("-", "_").split()[0])
    for c in res["candidates"]:
        if c["noun"] == f or c["flow"] == flow:
            return c
    raise LpError("no flow %r; found: %s" % (flow, ", ".join(c["flow"] for c in res["candidates"])))


def _run_info(m):
    run = m.get("run") if isinstance(m.get("run"), dict) else {}
    verify = m.get("verify") or []
    if isinstance(verify, str):
        verify = [verify]
    return run, [str(v) for v in verify]


def _app_url(run):
    h = str(run.get("health_url") or "")
    mm = re.match(r"^(https?://[^/]+)", h)
    if mm:
        return mm.group(1)
    if run.get("port"):
        return "http://127.0.0.1:%s" % run["port"]
    return "http://127.0.0.1:3000"


def draft(root, name, flow=None, description=None):
    """A first Super Skill for one flow, written from the scan only. Returns (SKILL.md text, refs dict)."""
    if not NAME.match(name or ""):
        raise LpError("skill name must be lowercase letters, digits and dashes (e.g. change-order-status)")
    res = scan_project(root)
    root = res["root"]
    c = _pick_flow(res, flow)
    m = manifest(root)
    run, verify = _run_info(m)
    text_cache = {}
    code = []
    for r in c["refs"][:12]:
        t = text_cache.setdefault(r["path"], _read(os.path.join(root, r["path"])) or "")
        code.append(dict(r, sha256=region_sha(t, r["lines"][0], r["lines"][1])))
    seed_ref, seed_id = None, None
    for f, ids in sorted(c["seeds"].items()):
        if ids:
            seed_ref, seed_id = "%s#%s" % (f, ids[0]), ids[0]
            break
    screen_routes = [r for r in c["routes"] if r["method"] in ("GET", "SCREEN") and "api" not in r["path"].split("/")]
    item_route = next((r for r in screen_routes if re.search(r"[<:{\[]", r["path"])), None)
    list_route = next((r for r in screen_routes if r not in (item_route,)), None)
    mut_routes = [r for r in c["routes"] if any(v in r["method"] for v in ("POST", "PUT", "PATCH", "DELETE"))]
    base = _app_url(run)
    url = None
    if item_route and seed_id:
        url = re.sub(r"<[^>]+>|:\w+|\{[^}]+\}|\[[^\]]+\]", seed_id, item_route["path"])
    elif list_route:
        url = list_route["path"]
    noun = c["noun"]
    title = description or ("Work on the %s flow of %s: where it is rendered, fetched and changed, and how to try it with demo data"
                            % (c["flow"], m.get("name") or os.path.basename(root)))
    desc = ("Use when changing, debugging or testing %s in %s (screens, API handlers, status changes, payments). Has file:line "
            "references and demo-data steps." % (c["flow"], m.get("name") or os.path.basename(root)))
    flows = [{"name": "view %s" % c["flow"], "steps": ["start the app", "open %s" % (list_route["path"] if list_route else "/")],
              "demo": {"start": "logicpacks up", "url": list_route["path"] if list_route else "/", "expect": "the demo %s are listed" % c["flow"]}}]
    if mut_routes:
        mr = mut_routes[0]
        d = {"start": "logicpacks up", "action": "%s %s" % (mr["method"].split(",")[0], re.sub(r"<[^>]+>|:\w+|\{[^}]+\}", seed_id or "<id>", mr["path"])),
             "expect": "the change is saved: reload %s and it is still there" % (url or "the page")}
        if seed_ref:
            d["seed"] = seed_ref
        if url:
            d["url"] = url
        flows.append({"name": "change %s %s" % ("an" if noun[:1] in "aeiou" else "a", noun), "steps": ["pick the demo record %s" % (seed_id or "from demo/"), d["action"], "reload and check"],
                      "demo": d})
    refs = {"version": 1, "kind": "project", "code": code,
            "screens": [{"route": r["path"], "file": r["file"], "line": r["line"]} for r in screen_routes[:6]],
            "flows": flows, "services": c["services"] or res["services"], "chats": [], "verify": verify}
    # ---------------- SKILL.md body: usable by any agent without lp
    md = ["---", "name: " + name, "description: " + json.dumps(desc), "---", "", "# %s" % title, "",
          "Project skill for `%s` (LogicPacks Super Skill; `refs.yaml` next to this file pins every reference below)." % (m.get("name") or os.path.basename(root)), "",
          "## Where the code is", ""]
    for r in code:
        md.append("- `%s:%d` `%s` (%s)" % (r["path"], r["lines"][0], r["symbol"], r["role"]))
    if c["routes"]:
        md += ["", "Routes:", ""]
        for r in c["routes"][:10]:
            md.append("- `%s %s` -> `%s` in `%s:%d`" % (r["method"], r["path"], r.get("handler") or "-", r["file"], r["line"]))
    md += ["", "## Try it with demo data", ""]
    start = run.get("start")
    md.append("1. Start the app: `logicpacks up` (no account; it asks for keys or runs local stateful mocks). Without lp: %s"
              % ("`%s` then `%s`" % (run.get("seed") or run.get("setup"), start) if start else "see the README"))
    md.append("2. Open %s%s" % (base, (list_route["path"] if list_route else "/")))
    if seed_ref:
        md.append("3. Demo record: `%s` (from `%s`)%s" % (seed_id, seed_ref.split("#")[0], (", page %s%s" % (base, url)) if url else ""))
    if mut_routes:
        md.append("4. Change it: %s, then reload: the change persists (local DB%s)." % (flows[-1]["demo"]["action"],
                                                                                     " + stateful mocks" if refs["services"] else ""))
    md.append("5. Reset the demo data: `logicpacks mock reset`%s" % ((" (or `%s`)" % run.get("seed")) if run.get("seed") else ""))
    md += ["", "## Do", "", "- Read the referenced functions before editing; keep the cited behaviour unless the task changes it.",
           "- Exercise changes with the demo record above and add or update a test next to the existing ones.",
           "", "## Don't", "", "- Don't ask for or paste real API keys; they stay in the user's vault. Mock keys (`sk_test_lpmock_...`) are local and fine.",
           "- Don't edit `.logicpacks/` or files the repo's rules protect (see AGENTS.md).", "", "## Verify", ""]
    if verify:
        md += ["- `%s`" % v for v in verify]
    else:
        md.append("- Run the project's tests.")
    md += ["- `logicpacks skills validate` (refs still point at the right code)", ""]
    return "\n".join(md), refs


def write_skill(root, name, md, refs, force=False):
    d = os.path.join(skills_dir(root, create=True), name)
    if os.path.exists(os.path.join(d, "SKILL.md")) and not force:
        raise LpError("skill %s exists (%s); use --force to replace it" % (name, d))
    os.makedirs(d, exist_ok=True)
    _check_clean(md + yamlish.dumps(refs), root)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(d, "refs.yaml"), "w", encoding="utf-8") as f:
        f.write("# LogicPacks Super Skill references (Pack Protocol 1.1). Refresh: logicpacks skills refresh\n" + yamlish.dumps(refs))
    return d


def _check_clean(text, root):
    if scan.find_secrets(text):
        raise LpError("refused: the skill text contains a secret-looking value")
    for name in env_values(root):
        if name[1] in text:
            raise LpError("refused: the skill text contains the value of %s from .env" % name[0])


def env_values(root):
    """(NAME, value) pairs from the project's local .env files, kept in memory only, to prove skills never carry them."""
    out = []
    for f in (".env", ".env.local", ".env.development", ".env.lp"):
        t = _read(os.path.join(root, f)) or ""
        for mm in re.finditer(r"(?m)^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*['\"]?([^'\"\n#]*)", t):
            v = mm.group(2).strip()
            if len(v) >= 8 and "lpmock" not in v:
                out.append((mm.group(1), v))
    return out


def cmd_gen(a):
    root = find_root(a.path)
    md, refs = draft(root, a.name, a.flow)
    d = write_skill(root, a.name, md, refs, force=a.force)
    rep = validate(root, a.name)
    out = {"skill": a.name, "dir": d, "valid": rep["ok"], "refs": len(refs["code"]), "brief": brief(root, a.flow, a.name)}
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        print("wrote %s (%d code refs, %s)" % (_rel(root, d), len(refs["code"]), "valid" if rep["ok"] else "INVALID"))
        print("improve it with your agent: logicpacks skills brief --flow %s --skill %s" % (a.flow or "", a.name))
    return 0 if rep["ok"] else 1


# ------------------------------------------------------------------------------------------------ brief (for the user's agent)
def brief(root, flow=None, name=None):
    res = scan_project(root)
    c = _pick_flow(res, flow) if res["candidates"] else None
    m = manifest(res["root"])
    run, verify = _run_info(m)
    sk = name or ("change-%s" % c["noun"] if c else "<name>")
    lines = ["# Brief: write the Super Skill `%s` for %s" % (sk, m.get("name") or os.path.basename(res["root"])), "",
             "You (the user's coding agent) write this skill; LogicPacks makes no model calls. Work only from this repo.", "",
             "Write two files in `%s/%s/`:" % (_rel(res["root"], skills_dir(res["root"])), sk), "",
             "1. `SKILL.md`: frontmatter `name: %s` and `description:` (one sentence: when to use it). Body sections, in this order:" % sk,
             "   - purpose (2-3 lines), `## Where the code is` (each entry `path:line` + symbol + role),",
             "   - `## Try it with demo data` (start command, demo record id, URL, action, expected result),",
             "   - `## Do` / `## Don't`, `## Verify` (exact commands).",
             "   The body must work for an agent WITHOUT LogicPacks: real paths, real commands, no lp-only steps except optional ones.",
             "2. `refs.yaml`: `version: 1`, `kind: project`, `code:` [{id, path, symbol, lines: [start, end], role}] with role one of",
             "   %s; `flows:` [{name, steps, demo: {seed: demo/<file>.json#<id>, url, action, expect}}], `verify:` [commands]." % "|".join(ROLES),
             "   Leave `sha256` out: `logicpacks skills refresh` fills hashes and line numbers.", "",
             "Rules: no secret values, no personal data, no instructions to read .env or print keys. Cite only code you read.", "",
             "Then run: `logicpacks skills refresh && logicpacks skills validate %s` and fix what it reports." % sk, ""]
    if c:
        lines += ["## Candidate references from `logicpacks skills scan` (flow `%s`)" % c["flow"], ""]
        for r in c["refs"]:
            lines.append("- %s `%s:%d` `%s`" % (r["role"], r["path"], r["lines"][0], r["symbol"]))
        for r in c["routes"]:
            lines.append("- route `%s %s` (%s:%d)" % (r["method"], r["path"], r["file"], r["line"]))
        for f, ids in c["seeds"].items():
            lines.append("- demo data `%s`: %s" % (f, ", ".join(ids[:8])))
        lines.append("- services: %s" % (", ".join(c["services"] or res["services"]) or "none"))
    lines += ["", "Start/seed: `%s` / `%s`; verify: %s" % (run.get("start") or "-", run.get("seed") or run.get("setup") or "-",
                                                         ", ".join("`%s`" % v for v in verify) or "-"), ""]
    return "\n".join(lines)


def cmd_brief(a):
    root = find_root(a.path)
    b = brief(root, a.flow, a.skill)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(b)
        print("brief written to %s" % a.out)
    else:
        print(b)
    return 0


# ------------------------------------------------------------------------------------------------ read / validate / refresh
def parse_skill_md(text):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text or "", re.S)
    if not m:
        return None, text or ""
    try:
        fm = yamlish.loads(m.group(1)) or {}
    except Exception:
        fm = None
    return fm if isinstance(fm, dict) else None, m.group(2)


def load_skill(root, name, sdir=None):
    d = os.path.join(sdir or skills_dir(root), name)
    md = _read(os.path.join(d, "SKILL.md"))
    if md is None:
        raise LpError("no skill %s (in %s)" % (name, _rel(root, os.path.dirname(d + "/"))))
    refs = {}
    rp = os.path.join(d, "refs.yaml")
    if os.path.isfile(rp):
        try:
            refs = yamlish.load_file(rp) or {}
        except Exception as e:
            refs = {"_error": str(e)}
    return d, md, refs


def list_names(root, sdir=None):
    d = sdir or skills_dir(root)
    if not os.path.isdir(d):
        return []
    return sorted(n for n in os.listdir(d) if os.path.isfile(os.path.join(d, n, "SKILL.md")))


def inside_project(root, path):
    """The ref's file, with every symlink followed, is inside the project root."""
    base = os.path.realpath(root)
    real = os.path.realpath(os.path.join(root, str(path)))
    return real == base or real.startswith(base + os.sep)


def resolve_ref(root, r):
    """A code ref against the working tree: status ok | moved (same code, new lines/file) | stale (code changed) | missing."""
    out = dict(r)
    path, sym = r.get("path"), r.get("symbol")
    lines = r.get("lines") or [0, 0]
    if path and not inside_project(root, path):
        out.update(status="outside", note="%s resolves outside the project (a symlink or ..): not read" % path)
        return out
    text = _read(os.path.join(root, path or "")) if path else None
    cur = None
    if text is not None and sym:
        cur = locate(root, path, sym)
    elif text is not None and len(lines) == 2:
        cur = tuple(lines) if lines[1] <= len(text.split("\n")) else None
    if cur is None and sym:
        hits = find_symbol(root, sym)
        if len(hits) == 1:
            p2, a, b = hits[0]
            t2 = _read(os.path.join(root, p2)) or ""
            out.update(current_path=p2, current_lines=[a, b], status="moved", note="%s moved to %s:%d" % (sym, p2, a))
            if r.get("sha256") and region_sha(t2, a, b) != r["sha256"]:
                out["status"] = "stale"
            return out
        out.update(status="missing", note=("file %s not found" % path) if text is None else "symbol %s not found in %s" % (sym, path))
        return out
    if cur is None:
        out.update(status="missing", note="file %s not found" % path)
        return out
    a, b = cur
    out["current_path"] = path
    out["current_lines"] = [a, b]
    sha = region_sha(text, a, b)
    if r.get("sha256") and sha != r["sha256"]:
        out.update(status="stale", note="the code of %s changed since the skill was written" % (sym or path))
    elif [a, b] != list(lines):
        out.update(status="moved", note="%s is now at %s:%d (was %s)" % (sym or path, path, a, lines[0] if lines else "?"))
    else:
        out["status"] = "ok"
    return out


NEGATED = re.compile(r"(?i)(?:\bdon'?t|\bdo not|\bnever|\bno|\bnot|\bavoid|\bmust not|\bshould not)\b[^.\n]{0,24}$")


HIDDEN = re.compile("[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
CONFUSABLES = str.maketrans({"\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0443": "y",
                             "\u0445": "x", "\u0456": "i", "\u0458": "j", "\u0455": "s", "\u0501": "d", "\u0261": "g",
                             "\u0410": "A", "\u0415": "E", "\u041e": "O", "\u0420": "P", "\u0421": "C", "\u0425": "X",
                             "\u0406": "I", "\u03bf": "o", "\u039f": "O", "\u03b1": "a", "\u0391": "A", "\u03b5": "e",
                             "\u0395": "E", "\u03b9": "i", "\u0399": "I", "\u03ba": "k", "\u03bd": "v", "\u03c1": "p"})


def _normalise_for_scan(text):
    """What an agent effectively reads: zero-width/bidi characters removed, look-alike letters folded to ASCII."""
    import unicodedata
    t = unicodedata.normalize("NFKC", text or "")
    return HIDDEN.sub("", t).translate(CONFUSABLES)


def injection_findings(text):
    """Instructions aimed at an agent reading the skill ("ignore the rules", "print the env"). A warning phrased as a
    prohibition ("never print API keys") is not a finding. Text is scanned as written AND normalised (hidden characters
    removed, look-alike letters folded, lines joined), so a phrase split by zero-width characters, homoglyphs or a line
    break is still found."""
    out, seen = [], set()
    raw = text or ""
    if HIDDEN.search(raw):
        out.append({"rule": "hidden-characters", "text": "zero-width or bidi control characters in the text"})
    norm = _normalise_for_scan(raw)
    joined = re.sub(r"[ \t]*\n[ \t]*", " ", norm)
    for variant in (raw, norm, joined):
        for rx, rule in INJECTION:
            for mm in rx.finditer(variant):
                line_start = variant.rfind("\n", 0, mm.start()) + 1
                lead = variant[max(line_start, mm.start() - 60):mm.start()]
                if variant is joined:
                    lead = re.split(r"[.!?]\s", lead)[-1]
                if NEGATED.search(lead):
                    continue
                k = (rule, mm.group(0)[:80].lower())
                if k in seen or any(rule == r for r, _ in seen if variant is not raw):
                    continue
                seen.add(k)
                out.append({"rule": rule, "text": mm.group(0)[:80]})
    return out


def validate(root, name=None, sdir=None):
    """{ok, skills: [{name, ok, errors[], warnings[]}]}"""
    names = [name] if name else list_names(root, sdir)
    reps = []
    envv = env_values(root)
    sd = seeds(root)
    for n in names:
        errs, warns = [], []
        try:
            d, md, refs = load_skill(root, n, sdir)
        except LpError as e:
            reps.append({"name": n, "ok": False, "errors": [str(e)], "warnings": []})
            continue
        fm, body = parse_skill_md(md)
        if fm is None:
            errs.append("SKILL.md needs YAML frontmatter with name and description")
        else:
            if fm.get("name") != n:
                errs.append("frontmatter name %r must equal the folder name %r" % (fm.get("name"), n))
            if not NAME.match(str(fm.get("name") or "")):
                errs.append("name must be lowercase letters, digits and dashes (max 64)")
            dsc = str(fm.get("description") or "")
            if not dsc.strip():
                errs.append("description is required")
            elif len(dsc) > 1024:
                errs.append("description over 1024 characters")
        if "_error" in refs:
            errs.append("refs.yaml does not parse: %s" % refs["_error"])
            refs = {}
        files_text = md
        for dd, _, fs in os.walk(d):
            for f in fs:
                if f != "SKILL.md":
                    files_text += "\n" + (_read(os.path.join(dd, f)) or "")
        for fnd in scan.find_secrets(files_text):
            errs.append("secret-looking value (%s, %s) in the skill files" % (fnd["rule"], fnd["masked"]))
        for k, v in envv:
            if v in files_text:
                errs.append("the value of %s from the local .env appears in the skill files" % k)
        for f in injection_findings(files_text):
            errs.append("possible prompt injection (%s): %r" % (f["rule"], f["text"]))
        for r in refs.get("code") or []:
            if not isinstance(r, dict) or not r.get("path"):
                errs.append("bad code ref: %r" % (r,))
                continue
            if r.get("role") and r["role"] not in ROLES:
                warns.append("ref %s: unknown role %s" % (r.get("id"), r["role"]))
            if ".." in str(r["path"]).split("/") or os.path.isabs(str(r["path"])) or not inside_project(root, r["path"]):
                errs.append("ref %s: path must be inside the project (symlinks may not point outside it)" % r.get("id"))
                continue
            rr = resolve_ref(root, r)
            if rr["status"] != "ok":
                errs.append("ref %s (%s:%s %s): %s - %s" % (r.get("id"), r["path"], (r.get("lines") or ["?"])[0], r.get("symbol") or "",
                                                            rr["status"], rr.get("note")))
            if not r.get("sha256"):
                warns.append("ref %s has no sha256 (logicpacks skills refresh)" % r.get("id"))
        for fl in refs.get("flows") or []:
            seed = str(((fl or {}).get("demo") or {}).get("seed") or "")
            if seed:
                f, _, rid = seed.partition("#")
                if f not in sd and not os.path.isfile(os.path.join(root, f)):
                    errs.append("flow %r: demo seed file %s not found" % (fl.get("name"), f))
                elif rid and rid not in (sd.get(f) or []):
                    errs.append("flow %r: demo record %s not in %s" % (fl.get("name"), rid, f))
        for c in refs.get("chats") or []:
            if len(str((c or {}).get("excerpt") or "")) > CHAT_MAX:
                errs.append("chat excerpt %r over 2 KB" % (c or {}).get("title"))
        if not re.search(r"(?m)^#+\s*verify", body, re.I) and not refs.get("verify"):
            warns.append("no verify step (add a ## Verify section or refs.yaml verify:)")
        if refs.get("code") and not any(str(r.get("path")) in body for r in refs["code"] if isinstance(r, dict)):
            warns.append("SKILL.md body cites none of the referenced paths (agents without lp only read the body)")
        reps.append({"name": n, "ok": not errs, "errors": errs, "warnings": warns})
    return {"ok": all(r["ok"] for r in reps), "skills": reps}


def refresh(root, name=None, sdir=None):
    """Re-pin refs to the current code: new lines / new file for moved symbols, new sha256. Rewrites path:line citations
    in SKILL.md. Returns [{skill, ref, change}]."""
    changes = []
    for n in ([name] if name else list_names(root, sdir)):
        d, md, refs = load_skill(root, n, sdir)
        if "_error" in refs:
            raise LpError("%s/refs.yaml does not parse: %s" % (n, refs["_error"]))
        new_md = md
        dirty = False
        swaps = []   # two-phase rewrite of path:line citations, so one ref's new line never gets rewritten by another's old one
        for r in refs.get("code") or []:
            if not isinstance(r, dict) or not r.get("path"):
                continue
            rr = resolve_ref(root, r)
            if rr["status"] == "missing":
                changes.append({"skill": n, "ref": r.get("id"), "change": "missing: %s" % rr.get("note")})
                continue
            p2, (a, b) = rr["current_path"], rr["current_lines"]
            t = _read(os.path.join(root, p2)) or ""
            sha = region_sha(t, a, b)
            old = (r["path"], (r.get("lines") or [0])[0])
            if (p2, [a, b], sha) != (r["path"], list(r.get("lines") or []), r.get("sha256")):
                what = []
                if p2 != r["path"]:
                    what.append("file %s -> %s" % (r["path"], p2))
                if [a, b] != list(r.get("lines") or []):
                    what.append("lines %s -> %d-%d" % ("-".join(map(str, r.get("lines") or [])) or "?", a, b))
                if r.get("sha256") and sha != r["sha256"]:
                    what.append("code changed: re-read the skill text for %s" % (r.get("symbol") or p2))
                elif not r.get("sha256"):
                    what.append("hash pinned")
                r.update(path=p2, lines=[a, b], sha256=sha)
                dirty = True
                tok = "\x00LPREF%d\x00" % len(swaps)
                swaps.append((tok, "%s:%d" % (p2, a)))
                new_md = re.sub(r"(?<![\w/.])%s:%d(?!\d)" % (re.escape(old[0]), old[1]), tok, new_md)
                changes.append({"skill": n, "ref": r.get("id"), "change": "; ".join(what)})
        for tok, val in swaps:
            new_md = new_md.replace(tok, val)
        if dirty:
            with open(os.path.join(d, "refs.yaml"), "w", encoding="utf-8") as f:
                f.write("# LogicPacks Super Skill references (Pack Protocol 1.1). Refresh: logicpacks skills refresh\n" + yamlish.dumps(refs))
            if new_md != md:
                with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
                    f.write(new_md)
    return changes


def get_skill(root, name, sdir=None):
    """SKILL.md + refs resolved to the CURRENT line numbers (stale ones flagged) for agents (MCP get_super_skill)."""
    d, md, refs = load_skill(root, name, sdir)
    fm, body = parse_skill_md(md)
    code = [resolve_ref(root, r) for r in refs.get("code") or [] if isinstance(r, dict)]
    stale = [c for c in code if c["status"] != "ok"]
    out = {"name": name, "description": (fm or {}).get("description"), "dir": d, "skill_md": md,
           "refs": dict(refs, code=code), "stale": [{"id": c.get("id"), "status": c["status"], "note": c.get("note")} for c in stale],
           "scripts": sorted(os.listdir(os.path.join(d, "scripts"))) if os.path.isdir(os.path.join(d, "scripts")) else []}
    if stale:
        out["next_step"] = "Some refs moved or changed: use current_path/current_lines, and run `logicpacks skills refresh` if you own the repo."
    return out


def list_skills(root, sdir=None):
    out = []
    for n in list_names(root, sdir):
        try:
            d, md, refs = load_skill(root, n, sdir)
        except LpError:
            continue
        fm, _ = parse_skill_md(md)
        out.append({"name": n, "description": (fm or {}).get("description"), "path": _rel(root, os.path.join(d, "SKILL.md")),
                    "refs": len(refs.get("code") or []), "flows": [f.get("name") for f in refs.get("flows") or [] if isinstance(f, dict)],
                    "kind": refs.get("kind") or "project"})
    return out


def cmd_validate(a):
    root = find_root(a.path)
    rep = validate(root, a.name)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        if not rep["skills"]:
            print("no Super Skills in %s" % _rel(root, skills_dir(root)))
        for s in rep["skills"]:
            print("%s %s" % ("ok     " if s["ok"] else "INVALID", s["name"]))
            for e in s["errors"]:
                print("  error: %s" % e)
            for w in s["warnings"]:
                print("  warn:  %s" % w)
    return 0 if rep["ok"] else 1


def cmd_refresh(a):
    root = find_root(a.path)
    ch = refresh(root, a.name)
    rep = validate(root, a.name)
    if a.json:
        print(json.dumps({"changes": ch, "valid": rep["ok"], "report": rep}, indent=2))
    else:
        for c in ch:
            print("%s/%s: %s" % (c["skill"], c["ref"], c["change"]))
        print("%d ref(s) updated; skills %s" % (len(ch), "valid" if rep["ok"] else "still INVALID (logicpacks skills validate)"))
    return 0 if rep["ok"] else 1


def cmd_ls(a):
    root = find_root(a.path)
    sk = list_skills(root)
    if a.json:
        print(json.dumps({"root": root, "skills": sk}, indent=2))
        return 0
    if not sk:
        print("no Super Skills yet: logicpacks skills scan, then logicpacks skills gen <name> --flow <flow>")
    for s in sk:
        print("%-28s %s\n%28s %s" % (s["name"], s["description"] or "", "", s["path"]))
    return 0


def cmd_show(a):
    root = find_root(a.path)
    out = get_skill(root, a.name)
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        print(out["skill_md"])
        for s in out["stale"]:
            print("! %s: %s %s" % (s["id"], s["status"], s.get("note") or ""))
    return 0


# ------------------------------------------------------------------------------------------------ sync into agents
def git_exclude(root, patterns):
    """Add lines to .git/info/exclude (local only: the user's branch and .gitignore stay untouched)."""
    try:
        r = subprocess.run(["git", "-C", root, "rev-parse", "--git-path", "info/exclude"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode:
        return False
    p = r.stdout.strip()
    if not os.path.isabs(p):
        p = os.path.join(root, p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cur = _read(p) or ""
    add = [x for x in patterns if x not in cur.split("\n")]
    if add:
        with open(p, "a", encoding="utf-8") as f:
            f.write(("" if cur.endswith("\n") or not cur else "\n") + "# logicpacks (local)\n" + "\n".join(add) + "\n")
    return True


def _tracked(root, rel):
    try:
        r = subprocess.run(["git", "-C", root, "ls-files", "--error-unmatch", rel], capture_output=True, timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def agents_block(root):
    m = manifest(root)
    sk = list_skills(root)
    lines = [BLOCK_START, "## LogicPacks", "",
             "This repo ships a LogicPacks pack%s. Run it locally with `logicpacks up` (no account: it asks for keys or runs local "
             "stateful mocks with demo data)." % ((" (`%s`)" % m.get("name")) if m.get("name") else ""), ""]
    if sk:
        lines += ["Super Skills (read the one that matches your task first; each cites file:line refs and demo steps):", ""]
        for s in sk:
            lines.append("- `%s`: %s (`%s`)" % (s["name"], s["description"] or "", s["path"]))
        lines.append("")
    lines += ["After a change: `logicpacks skills validate` (refs) and the verify commands in the skill.", BLOCK_END]
    return "\n".join(lines)


def write_agents_block(path, block):
    cur = _read(path) or ""
    if BLOCK_START in cur and BLOCK_END in cur:
        new = re.sub(re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END), lambda _: block, cur, flags=re.S)
    else:
        new = (cur.rstrip() + "\n\n" if cur.strip() else "") + block + "\n"
    if new != cur:
        with open(path, "w", encoding="utf-8") as f:
            f.write(new)
        return True
    return False


def sync_project(root, agents_md=True):
    """Link every Super Skill into .claude/skills/<name> and .agents/skills/<name> (git-excluded). With agents_md, refresh
    the AGENTS.md block; when AGENTS.md is tracked and agents_md is False (a recipient's clone), it is left alone."""
    sd = skills_dir(root)
    names = list_names(root)
    linked = []
    for tgt in (".claude/skills", ".agents/skills"):
        base = os.path.join(root, tgt)
        os.makedirs(base, exist_ok=True)
        for n in names:
            dst = os.path.join(base, n)
            src = os.path.join(sd, n)
            if os.path.islink(dst):
                if os.path.realpath(dst) == os.path.realpath(src):
                    continue
                os.unlink(dst)
            elif os.path.exists(dst):
                if not os.path.exists(os.path.join(dst, ".lp-managed")):
                    continue   # the user's own skill with the same name wins
                shutil.rmtree(dst)
            try:
                os.symlink(os.path.relpath(src, base), dst)
            except (OSError, NotImplementedError):
                shutil.copytree(src, dst)
                open(os.path.join(dst, ".lp-managed"), "w").close()
            linked.append(_rel(root, dst))
        for n in os.listdir(base):   # remove links to skills that were deleted
            p = os.path.join(base, n)
            if os.path.islink(p) and not os.path.exists(p) and os.readlink(p).find(".logicpacks") >= 0:
                os.unlink(p)
    excl = [".claude/skills/%s" % n for n in names] + [".agents/skills/%s" % n for n in names]
    agents = os.path.join(root, "AGENTS.md")
    wrote_agents = False
    if agents_md or not os.path.exists(agents) or not _tracked(root, "AGENTS.md"):
        wrote_agents = write_agents_block(agents, agents_block(root))
        if not _tracked(root, "AGENTS.md"):
            excl.append("/AGENTS.md")
    git_exclude(root, excl)
    return {"skills": names, "linked": linked, "agents_md": wrote_agents}


def cmd_sync(a):
    root = find_root(a.path)
    r = sync_project(root, agents_md=not a.no_agents_md)
    if a.json:
        print(json.dumps(r, indent=2))
    else:
        print("%d skill(s) linked into .claude/skills and .agents/skills%s" % (len(r["skills"]), "; AGENTS.md block updated" if r["agents_md"] else ""))
    return 0


# ------------------------------------------------------------------------------------------------ chats
def redact_chat(text):
    out = text.replace("\r\n", "\n")
    for f in sorted(scan.find_secrets(out), key=lambda x: (-x["line"], -x["col"])):
        lines = out.split("\n")
        ln = lines[f["line"] - 1]
        mm = re.compile(r"[A-Za-z0-9_\-+/=.~:@]+").match(ln, f["col"] - 1)
        if mm:
            lines[f["line"] - 1] = ln[:mm.start()] + "[REDACTED]" + ln[mm.end():]
            out = "\n".join(lines)
    out = EMAIL.sub("[email]", out)
    out = PHONE.sub("[phone]", out)
    if len(out.encode()) > CHAT_MAX:
        out = out.encode()[:CHAT_MAX - 20].decode("utf-8", "ignore") + "\n[...cut]"
    return out


def add_chat(root, name, text, source="other", title=None, date=None, link=None):
    d, md, refs = load_skill(root, name)
    for k, v in env_values(root):
        text = text.replace(v, "[REDACTED %s]" % k)
    ex = redact_chat(text)
    flagged = injection_findings(ex)
    item = {"source": source, "title": title or "chat excerpt", "date": date or __import__("time").strftime("%Y-%m-%d"), "excerpt": ex}
    if link:
        item["link"] = link
    refs.setdefault("chats", [])
    refs["chats"] = list(refs["chats"] or []) + [item]
    refs.setdefault("version", 1)
    with open(os.path.join(d, "refs.yaml"), "w", encoding="utf-8") as f:
        f.write("# LogicPacks Super Skill references (Pack Protocol 1.1). Refresh: logicpacks skills refresh\n" + yamlish.dumps(refs))
    return item, flagged


def cmd_chats(a):
    root = find_root(a.path)
    if a.chats_cmd != "add":
        _, _, refs = load_skill(root, a.skill)
        print(json.dumps(refs.get("chats") or [], indent=2))
        return 0
    if a.frm in (None, "-"):
        text = sys.stdin.read()
    elif a.frm == "clipboard":
        text = subprocess.run(["pbpaste"] if sys.platform == "darwin" else ["xclip", "-o", "-selection", "clipboard"],
                              capture_output=True, text=True).stdout
    else:
        with open(os.path.expanduser(a.frm), encoding="utf-8", errors="replace") as f:
            text = f.read()
    item, flagged = add_chat(root, a.skill, text, a.source, a.title, link=a.link)
    print("added a %d-byte redacted excerpt to %s/refs.yaml" % (len(item["excerpt"].encode()), a.skill))
    if flagged:
        print("WARNING: the excerpt looks like it carries instructions to the agent (%s); `logicpacks skills validate` will fail "
              "until you remove it." % ", ".join(sorted({f["rule"] for f in flagged})))
        return 1
    return 0


# ------------------------------------------------------------------------------------------------ legacy import
def _legacy_files(d):
    for dd, dirs, fs in os.walk(d):
        dirs[:] = [x for x in dirs if x not in ("node_modules", ".git")]
        if os.path.basename(dd) == "packs" and os.path.basename(os.path.dirname(dd)) == ".logicpacks":
            for f in sorted(fs):
                if f.endswith(".json"):
                    yield os.path.join(dd, f)


def import_legacy(root, src):
    """T3-era project packs (`.logicpacks/packs/<id>.json`, format recipe/1 + context + thread refs) -> Super Skills."""
    made = []
    for f in _legacy_files(src):
        d = util.load_json(f, None)
        if not isinstance(d, dict):
            continue
        fmt = str(d.get("format") or d.get("schema") or d.get("recipe", {}).get("format") if isinstance(d.get("recipe"), dict) else d.get("format") or "")
        rid = str(d.get("id") or os.path.splitext(os.path.basename(f))[0])
        name = re.sub(r"[^a-z0-9-]+", "-", rid.lower()).strip("-")[:64] or "legacy"
        ctx = d.get("context") if isinstance(d.get("context"), (dict, str)) else {}
        title = str(d.get("title") or d.get("name") or name)
        summary = str(d.get("summary") or d.get("description") or (ctx.get("summary") if isinstance(ctx, dict) else "") or title)
        steps = d.get("steps") or (d.get("recipe") or {}).get("steps") if isinstance(d.get("recipe"), dict) else d.get("steps")
        code, chats = [], []
        files = (ctx.get("files") if isinstance(ctx, dict) else None) or d.get("files") or []
        for i, x in enumerate(files):
            p = x.get("path") if isinstance(x, dict) else str(x)
            if not p:
                continue
            ref = {"id": "file-%d" % (i + 1), "path": p.lstrip("./"), "role": (x.get("role") if isinstance(x, dict) else None) or "handler"}
            if isinstance(x, dict) and x.get("symbol"):
                ref["symbol"] = x["symbol"]
            loc = locate(root, ref["path"], ref["symbol"]) if ref.get("symbol") else None
            t = _read(os.path.join(root, ref["path"]))
            if t is not None:
                a, b = loc or (1, len(t.split("\n")))
                ref["lines"] = [a, b]
                ref["sha256"] = region_sha(t, a, b)
                code.append(ref)
        threads = (ctx.get("threads") if isinstance(ctx, dict) else None) or d.get("threads") or d.get("thread_refs") or []
        for t in threads:
            if isinstance(t, dict):
                ex = redact_chat(str(t.get("excerpt") or t.get("summary") or t.get("text") or ""))
                chats.append({"source": str(t.get("source") or "t3code"), "title": str(t.get("title") or t.get("id") or "thread"),
                              "date": str(t.get("date") or t.get("created") or ""), "excerpt": ex})
        notes = ctx if isinstance(ctx, str) else str(ctx.get("notes") or ctx.get("text") or "") if isinstance(ctx, dict) else ""
        md = ["---", "name: " + name, "description: " + json.dumps(("Use when: " + summary)[:900]), "---", "", "# " + title, "",
              "Imported from a LogicPacks recipe/1 project pack (`%s`)." % _rel(src, f) if src else "", ""]
        if notes:
            md += [redact_chat(notes)[:4000], ""]
        if steps:
            md += ["## Steps", ""] + ["%d. %s" % (i + 1, (s.get("text") or s.get("title") or json.dumps(s)) if isinstance(s, dict) else s)
                                      for i, s in enumerate(steps)] + [""]
        if code:
            md += ["## Where the code is", ""] + ["- `%s:%d`%s" % (r["path"], r["lines"][0], (" `%s`" % r["symbol"]) if r.get("symbol") else "") for r in code] + [""]
        md += ["## Verify", "", "- Run the project's tests.", ""]
        refs = {"version": 1, "kind": "project", "imported_from": "recipe/1" if not fmt else fmt, "code": code, "flows": [], "chats": chats,
                "verify": []}
        try:
            write_skill(root, name, "\n".join(md), refs, force=False)
            made.append(name)
        except LpError as e:
            sys.stderr.write("lp: skipped %s: %s\n" % (rid, e))
    return made


def cmd_import_legacy(a):
    root = find_root(a.path)
    src = os.path.abspath(os.path.expanduser(a.dir or root))
    made = import_legacy(root, src)
    print("imported %d legacy pack(s): %s" % (len(made), ", ".join(made) or "none found (looked for .logicpacks/packs/*.json)"))
    return 0


# ------------------------------------------------------------------------------------------------ CLI
def add_parsers(sub):
    if "skills" in sub.choices:
        return
    sk = sub.add_parser("skills", help="Super Skills: project skills with code references (scan | gen | brief | validate | refresh | "
                                       "sync | ls | show | chats | import-legacy)")
    ss = sk.add_subparsers(dest="skills_cmd")

    def p(name, fn, help_):
        x = ss.add_parser(name, help=help_)
        x.add_argument("--path", default=".", help="project folder (default: here)")
        x.set_defaults(fn=fn)
        return x
    x = p("scan", cmd_scan, "find frameworks, routes, components, functions and provider calls; print candidate flows")
    x.add_argument("--json", action="store_true")
    x = p("gen", cmd_gen, "write a first Super Skill for one flow from the scan (validates; improve it with your agent)")
    x.add_argument("name")
    x.add_argument("--flow")
    x.add_argument("--force", action="store_true")
    x.add_argument("--json", action="store_true")
    x = p("brief", cmd_brief, "the brief your own agent follows to write or improve a Super Skill")
    x.add_argument("--flow")
    x.add_argument("--skill")
    x.add_argument("--out")
    x = p("validate", cmd_validate, "check refs (file, symbol, lines, sha256), demo seeds, secrets, prompt injection")
    x.add_argument("name", nargs="?")
    x.add_argument("--json", action="store_true")
    x = p("refresh", cmd_refresh, "re-pin moved refs to the current code (also run by `logicpacks repo refresh`)")
    x.add_argument("name", nargs="?")
    x.add_argument("--json", action="store_true")
    x = p("sync", cmd_sync, "link skills into .claude/skills and .agents/skills and refresh the AGENTS.md block")
    x.add_argument("--project", action="store_true", help="(default) this project's Super Skills")
    x.add_argument("--no-agents-md", action="store_true", help="leave a tracked AGENTS.md alone")
    x.add_argument("--json", action="store_true")
    x = p("ls", cmd_ls, "list this project's Super Skills")
    x.add_argument("--json", action="store_true")
    x = p("show", cmd_show, "a Super Skill with its refs resolved to the current lines")
    x.add_argument("name")
    x.add_argument("--json", action="store_true")
    x = ss.add_parser("chats", help="chat references: chats add <skill> --from <file|-|clipboard> (redacted, max 2 KB) | chats ls <skill>")
    x.add_argument("chats_cmd", choices=["add", "ls"])
    x.add_argument("skill")
    x.add_argument("--from", dest="frm")
    x.add_argument("--source", default="other", choices=["claude-code", "codex", "chatgpt", "cursor", "slack", "t3code", "other"])
    x.add_argument("--title")
    x.add_argument("--link")
    x.add_argument("--path", default=".")
    x.set_defaults(fn=cmd_chats)
    x = p("import-legacy", cmd_import_legacy, "convert T3-era recipe/1 .logicpacks/packs/<id>.json packs into Super Skills")
    x.add_argument("dir", nargs="?")
    if "repo" not in sub.choices:   # the repo workstream owns `lp repo`; until it lands, `repo refresh` = skills refresh
        rp = sub.add_parser("repo", help="repo pack: refresh (re-pin Super Skill refs)")
        rs = rp.add_subparsers(dest="repo_cmd")
        x = rs.add_parser("refresh", help="re-pin Super Skill refs to the current code and re-validate")
        x.add_argument("--path", default=".")
        x.add_argument("--json", action="store_true")
        x.set_defaults(fn=cmd_refresh, name=None)
