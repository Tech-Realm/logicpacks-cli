"""`logicpacks add <pack | code | url>`: get a converted-repo pack (public part + whatever the owner granted you).

Keys stay use-only: real keys arrive as key grants (invites accepted here) and are used through `logicpacks run`
placeholders; mock keys and their mock base URLs are written to .env.lp. Private files land under private/.
"""
import base64
import json
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, util
from .util import LpError

ACCESS = {}
CODES = {}
CODE_RX = re.compile(r"^LP-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}(-[A-Z0-9]{4})?$")


def converter_url():
    return (os.environ.get("LP_CONVERTER") or util.config().get("converter") or "https://convert.logicpacks.io").rstrip("/")


def _req(method, path, body=None, signed=True):  # signed only when you have an identity: no account needed for public packs
    from . import client, ed25519
    data = json.dumps(body).encode() if body is not None else b""
    headers = {"Content-Type": "application/json", "User-Agent": "lp/%s" % __version__}
    m = re.match(r"/api/packs/([a-z0-9\-]+)/bundle", path)
    if m:
        tok = ACCESS.get(m.group(1)) or (open(util.path("added", ".access-%s" % m.group(1)), encoding="utf-8").read().strip()
                                         if os.path.exists(util.path("added", ".access-%s" % m.group(1))) else None)
        if tok:
            headers["X-LP-Access"] = tok
    if signed and client.have_identity():
        handle, sk, _ = client.identity()
        ts = str(int(time.time()))
        headers.update({"X-LP-User": handle, "X-LP-Time": ts,
                        "X-LP-Sig": client.b64e(ed25519.sign(sk, client.signing_payload(method, path, ts, data)))})
    req = urllib.request.Request(converter_url() + path, data=data if method != "GET" else None, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error")
        except Exception:
            msg = e.reason
        raise LpError("converter %s %s: %s %s" % (method, path.split("?")[0], e.code, msg))
    except urllib.error.URLError as e:
        raise LpError("converter %s unreachable: %s" % (converter_url(), e.reason))


def resolve(arg):
    a = arg.strip()
    if CODE_RX.match(a.upper()):
        from . import e2e
        r = _req("POST", "/api/redeem", {"code_id": e2e.code_id(a)})   # the code itself never leaves this machine
        CODES[r["slug"]] = a.upper()
        util.write_private(util.path("added", ".code-%s" % r["slug"]), a.upper())
        if r.get("access_token"):
            ACCESS[r["slug"]] = r["access_token"]
            util.write_private(util.path("added", ".access-%s" % r["slug"]), r["access_token"])
        return r["slug"], "code"
    m = re.search(r"/p/([a-z0-9\-]+)", a)
    if m:
        return m.group(1), "url"
    m = re.search(r"github\.com/([A-Za-z0-9\-]+)/([A-Za-z0-9._\-]+)", a) or \
        re.search(r"logicpacks\.io/(?!github\.com/)([A-Za-z0-9\-]+)/([A-Za-z0-9._\-]+)", a)
    if m:
        return "gh-" + re.sub(r"[^a-z0-9]+", "-", ("%s/%s" % (m.group(1), re.sub(r"\.git$", "", m.group(2)))).lower()).strip("-")[:50], "repo"
    if re.fullmatch(r"[a-z0-9][a-z0-9\-]{1,80}", a):
        return a, "slug"
    raise LpError("give a pack name (gh-owner-repo), a pack code (LP-XXXX-XXXX-XXXX) or a URL")


def _safe(root, rel):
    rel = "/".join(p for p in rel.replace("\\", "/").split("/") if p not in ("", ".", ".."))
    full = os.path.realpath(os.path.join(root, rel))
    if not full.startswith(os.path.realpath(root) + os.sep):
        raise LpError("refusing path outside the pack: %s" % rel)
    return full


MOCK_PREFIX = {"openai": "/v1", "anthropic": "", "stripe": "", "email": "", "generic": ""}
CODE_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".go", ".rb", ".php", ".java", ".kt", ".rs", ".cs", ".swift", ".dart",
            ".vue", ".svelte", ".json", ".yaml", ".yml", ".toml", ".env", ".example", ".sh")
SKIP_DIRS = {".git", "node_modules", ".logicpacks", ".lp-mock", "vendor", "dist", "build", ".next", "__pycache__", ".venv", "venv",
             "tests", "test", "__tests__", "spec", "cassettes", "fixtures", "docs", "doc", "examples", ".github"}


LOCAL_SECRET = re.compile(r"(^|_)(AUTH|NEXTAUTH|JWT|SESSION|COOKIE|APP|SIGNING|ENCRYPTION|SECRET)_?(SECRET|KEY)$|^SECRET_KEY$|^SECRET$")
LOCAL_DEFAULT = {
    "postgres": ("postgres://postgres:postgres@127.0.0.1:5432/app", "docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=app postgres:16"),
    "redis": ("redis://127.0.0.1:6379", "docker run -d -p 6379:6379 redis:7"),
    "mongodb": ("mongodb://127.0.0.1:27017/app", "docker run -d -p 27017:27017 mongo:7"),
    "mysql": ("mysql://root:root@127.0.0.1:3306/app", "docker run -d -p 3306:3306 -e MYSQL_ROOT_PASSWORD=root -e MYSQL_DATABASE=app mysql:8"),
}


LOCAL_OFF = {"sentry": "error reporting stays off locally", "smtp": "no mail is sent locally (or run mailpit: docker run -d -p 1025:1025 -p 8025:8025 axllent/mailpit)",
             "posthog": "analytics stay off locally", "segment": "analytics stay off locally", "datadog": "monitoring stays off locally"}


def _content_key(b, slug):
    from . import client, e2e
    w = b.get("wrap")
    if not w:
        raise LpError("this pack's private files are end-to-end encrypted and no key was shared with you")
    blob = base64.b64decode(w["b64"])
    if w["kind"] == "code":
        code = CODES.get(slug) or (open(util.path("added", ".code-%s" % slug), encoding="utf-8").read().strip()
                                   if os.path.exists(util.path("added", ".code-%s" % slug)) else None)
        if not code:
            raise LpError("re-run with the pack code (logicpacks add LP-...): the files are encrypted to it")
        return e2e.decrypt(e2e.code_key(code), blob)
    _, sk, pk = client.identity()
    return e2e.unwrap_mine(sk, pk, blob)


def _bundle(slug, how, arg):
    """Published pack if there is one (signed when you have an identity, else anonymous), else the no-account repo pack."""
    m = (re.search(r"github\.com/([A-Za-z0-9\-]+)/([A-Za-z0-9._\-]+)", arg) or
         re.search(r"logicpacks\.io/([A-Za-z0-9\-]+)/([A-Za-z0-9._\-]+)", arg)) if how == "repo" else None
    try:
        return _req("GET", "/api/packs/%s/bundle" % slug)
    except LpError as e:
        if not m or " 404 " not in str(e) + " ":
            raise
    repo = "%s/%s" % (m.group(1), re.sub(r"\.git$", "", m.group(2)))
    for _ in range(30):
        b = _req("GET", "/api/repo/%s/bundle?wait=60" % repo, signed=False)
        if b.get("status") != "cloning":
            return b
        time.sleep(b.get("retry_after") or 5)
    raise LpError("the converter is still reading %s; try again in a minute" % repo)


def _git_exclude(root, pats):
    ex = os.path.join(root, ".git", "info", "exclude")
    if not os.path.isdir(os.path.dirname(ex)):
        return
    have = open(ex, encoding="utf-8").read() if os.path.exists(ex) else ""
    with open(ex, "a", encoding="utf-8") as fh:
        for p in pats:
            if p not in have.split("\n"):
                fh.write(p + "\n")


def _rewrite_hosts(root, routes, undo=False):
    """Point hardcoded https://<host> URLs in the LOCAL copy at the local mock (or back). Returns changed files."""
    changed = []
    pairs = [("https://" + h, base) for h, base in routes.items() if "*" not in h]
    if undo:
        pairs = [(b, a) for a, b in pairs]
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in files:
            if not f.endswith(CODE_EXT):
                continue
            p = os.path.join(d, f)
            try:
                if os.path.islink(p) or os.path.getsize(p) > 1_000_000:
                    continue
                with open(p, encoding="utf-8", newline="") as fh:   # keep the file's own line endings (LF stays LF on Windows)
                    t = fh.read()
            except (OSError, UnicodeDecodeError):
                continue
            t2 = t
            for a, b in pairs:
                t2 = re.sub(re.escape(a) + r"(?![\w.\-])", b, t2)
            if t2 != t:
                with open(p, "w", encoding="utf-8", newline="") as fh:
                    fh.write(t2)
                changed.append(os.path.relpath(p, root))
    return changed


def _private_bundle(slug, repo):
    """A private repo: nothing goes to LogicPacks unless the owner shared a pack with you (then only a signed lookup)."""
    from . import client
    b = None
    if client.have_identity():   # signed: only packs an owner granted to you; the source never leaves your machine
        try:
            b = _req("GET", "/api/repo/%s/shared" % repo)
        except LpError:
            b = None
    return b or {"repo": repo, "local": True, "files": [], "keys": [], "private_files": []}


def _merge_local(b, lb):
    """Owner-shared bundle (key modes, encrypted notes) on top of the pack built from your own clone."""
    out = dict(lb)
    modes = {k["name"]: k for k in b.get("keys") or []}
    keys = []
    for k in lb["keys"]:
        s = modes.pop(k["name"], None) or {}
        keys.append(dict(k, **{x: s[x] for x in ("mode", "status", "owner") if s.get(x)}))
    out["keys"] = keys + list(modes.values())
    for k in ("private_files", "wrap", "owner_handle", "slug", "access"):
        if b.get(k):
            out[k] = b[k]
    return out


def add(arg, dest=None, clone=False, mock_port=4010):
    from . import client, keycmds, localrepo, vault
    slug, how = resolve(arg)
    m = re.search(r"(?:github\.com|logicpacks\.io)/([A-Za-z0-9\-]+)/([A-Za-z0-9._\-]+)", arg) if how == "repo" else None
    prepo = "%s/%s" % (m.group(1), re.sub(r"\.git$", "", m.group(2))) if m else None
    if prepo and not localrepo.public_on_github(prepo):   # private: never ask the converter to read it
        b = _private_bundle(slug, prepo)
    else:
        b = _bundle(slug, how, arg)
    repo = b.get("repo") or ""
    if b.get("local") and not clone:
        raise LpError("github.com/%s is private: add --clone (it clones with your own GitHub access and builds the pack on this "
                      "machine; nothing is uploaded)" % repo)
    if clone:
        if not repo:
            raise LpError("--clone needs a GitHub repo")
        root = os.path.abspath(os.path.expanduser(dest or repo.split("/")[1]))
        localrepo.clone(repo, root)   # your own git / gh credentials; LogicPacks never sees them
        if b.get("local"):
            b = _merge_local(b, localrepo.bundle(repo, root))
        pack_dir = os.path.join(root, ".logicpacks", "pack")
        _git_exclude(root, [".logicpacks/", ".env.lp", ".lp-mock/", "lp-run.sh", "lp-mock.sh", "lp-run.cmd", "lp-mock.cmd", "LOGICPACKS.md"])
    else:
        root = os.path.abspath(os.path.expanduser(dest or util.path("added", slug)))
        pack_dir = root
    os.makedirs(pack_dir, exist_ok=True)
    for f in b["files"]:
        p = _safe(pack_dir, f["path"])
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as fh:   # exactly as sent: a script keeps LF on Windows
            fh.write(f["content"])
    ck = _content_key(b, slug) if b.get("private_files") else None
    for f in b.get("private_files") or []:   # end-to-end: decrypted here, never on the server
        from . import e2e
        p = _safe(pack_dir, f["path"])
        os.makedirs(os.path.dirname(p), exist_ok=True)
        util.write_private(p, e2e.decrypt(ck, base64.b64decode(f["enc_b64"])), mode="wb")
    accepted, waiting = [], []
    owner = b.get("owner_handle")
    local_names = {k["name"] for k in b["keys"] if k["mode"] == "local"}
    if owner and local_names and client.have_identity():   # the owner shares keys from their machine: accept those invites
        try:
            inc = client.Registry().get("/v1/invites", auth=True).get("incoming") or []
        except LpError:
            inc = []
        for i in inc:
            if i.get("sender") == owner and i.get("kind") == "key" and i.get("target") in local_names and i.get("status", "pending") == "pending":
                try:
                    client.Registry().post("/v1/invites/%s/accept" % i["id"], {})
                    accepted.append(i["target"])
                except LpError as e:
                    waiting.append("%s (%s)" % (i["target"], e))
        if accepted:
            from . import simple
            simple._cache_count(None)   # the pending-invites line is asked again
    try:
        keycmds.refresh_remote()
    except Exception:
        pass
    shared = {r["name"]: ph for ph, r in (util.load_json(util.path("remote.json"), {}) or {}).items() if r.get("owner") == owner}
    try:
        mine = set(vault.Vault().meta())
    except Exception:
        mine = set()
    state_p = os.path.join(root, ".lp-mock", "keys.json")
    old = util.load_json(state_p, {}) or {}
    env, keynames, routes, status = [], [], {}, []
    mock = "http://127.0.0.1:%d" % mock_port
    for k in b["keys"]:
        if k.get("ci_only"):
            status.append((k["name"], "CI/release only: not needed to run locally"))
            continue
        if k["name"] in shared:
            env.append("%s=%s" % (k["name"], shared[k["name"]]))
            keynames.append(k["name"])
            status.append((k["name"], "real key shared by @%s from their machine (use-only placeholder; the value never leaves it)" % owner))
        elif k["name"] in mine:
            keynames.append(k["name"])
            status.append((k["name"], "real key from your local vault (placeholder; swapped only on its allowed hosts)"))
        elif (LOCAL_SECRET.search(k["name"]) and k.get("service") in (None, "authjs", "nextauth", "jwt", "django", "flask", "rails")) or \
                (k.get("service") is None and k["name"].endswith("PASSWORD")):
            v = old.get(k["name"]) or base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
            old[k["name"]] = v
            env.append("%s=%s" % (k["name"], v))
            status.append((k["name"], "generated a random local value (an app-local secret, not a third-party key)"))
        elif k.get("service") in LOCAL_OFF:
            env.append("%s=" % k["name"])
            status.append((k["name"], "left empty: %s" % LOCAL_OFF[k["service"]]))
        elif LOCAL_DEFAULT.get(k.get("service")) and re.search(r"(URL|URI|PASSWORD)$", k["name"]):
            url, start = LOCAL_DEFAULT[k["service"]]
            if k["name"].endswith("PASSWORD"):
                url = re.search(r"://[^:]+:([^@]+)@", url).group(1)
            env.append("%s=%s" % (k["name"], url))
            status.append((k["name"], "local default `%s`: start it with `%s` (or add your own URL with `logicpacks key add %s`)" % (url, start, k["name"])))
        elif k.get("family") and k["family"] != "none":
            svc = k.get("service") or "generic"
            base = "%s/%s" % (mock, svc)
            mk = old.get(k["name"]) or "lpmock_" + base64.b32encode(os.urandom(15)).decode().lower()
            old[k["name"]] = mk
            env.append("%s=%s" % (k["name"], mk))
            if k.get("base_url_env"):
                env.append("%s=%s%s" % (k["base_url_env"], base, MOCK_PREFIX.get(k["family"], "")))
            for h in k.get("hosts") or []:
                routes[h] = base
            status.append((k["name"], "MOCK: local stateful mock at %s (demo data)" % base))
        else:
            status.append((k["name"], "no key and no mock (%s): add yours with `logicpacks key add %s`%s" % (
                k.get("service") or "unknown service", k["name"],
                ", or run the service locally (see playbooks/deploy.md)" if k.get("family") == "none" else "")))
    os.makedirs(os.path.dirname(state_p), exist_ok=True)
    util.write_private(state_p, json.dumps(old, indent=1))
    rewrites_p = os.path.join(root, ".lp-mock", "rewrites.json")
    prev = util.load_json(rewrites_p, {}) or {}
    rewritten = []
    if clone:
        gone = {h: u for h, u in (prev.get("routes") or {}).items() if h not in routes}
        if gone:
            _rewrite_hosts(root, gone, undo=True)   # you added a real key since: point the code back at the real API
        rewritten = _rewrite_hosts(root, routes)
        util.write_private(rewrites_p, json.dumps({"routes": routes, "files": sorted(set(rewritten) | set(prev.get("files") or []))}, indent=1))
    if routes:
        env.append("LP_MOCK_ROUTES=%s" % ",".join("%s=%s" % kv for kv in sorted(routes.items())))
    util.write_private(os.path.join(root, ".env.lp"), "# written by logicpacks add: placeholders and MOCK keys only, never real values\n" + "\n".join(env) + "\n")
    run = os.path.join(root, "lp-run.sh")
    import shlex
    mocks = " ".join("--mock " + shlex.quote("%s=%s" % kv) for kv in sorted(routes.items()))
    with open(run, "w", encoding="utf-8", newline="\n") as fh:   # LF even on Windows (Git Bash / WSL run it too)
        fh.write('#!/bin/sh\n# Run a command with this pack\'s keys: real keys as lp placeholders (keyd swaps them on allowed HTTPS hosts),\n'
                 '# missing keys as MOCK keys whose API calls go to the local mock (./lp-mock.sh). Usage: ./lp-run.sh <command...>\n'
                 'D="$(cd "$(dirname "$0")" && pwd)"\nset -a; . "$D/.env.lp"; set +a\n'
                 '%s\n' % (('if [ -n "$LP_BIN" ]; then LP="$LP_BIN"; elif command -v logicpacks >/dev/null 2>&1 && logicpacks mock --help >/dev/null 2>&1; then LP=logicpacks; else LP="uvx logicpacks@latest"; fi\nexec $LP run --keys=%s %s -- "$@"' % (",".join(keynames) or "-none-", mocks))
                            if keynames or routes else 'exec "$@"'))
    os.chmod(run, os.stat(run).st_mode | stat.S_IXUSR | stat.S_IXGRP)
    mrun = os.path.join(root, "lp-mock.sh")
    with open(mrun, "w", encoding="utf-8", newline="\n") as fh:
        fh.write('#!/bin/sh\n# Local stateful mock for the keys you do not have. State: .lp-mock/state.json (delete it to reset the demo data).\n'
                 'D="$(cd "$(dirname "$0")" && pwd)"\nif [ -n "$LP_BIN" ]; then LP="$LP_BIN"; elif command -v logicpacks >/dev/null 2>&1 && logicpacks mock --help >/dev/null 2>&1; then LP=logicpacks; else LP="uvx logicpacks@latest"; fi\nexec $LP mock --port %d --state "$D/.lp-mock/state.json"\n' % mock_port)
    os.chmod(mrun, os.stat(mrun).st_mode | stat.S_IXUSR | stat.S_IXGRP)
    if util.IS_WIN:   # cmd.exe and PowerShell run .cmd files with no execution-policy change (a .ps1 would need one)
        write_cmd_scripts(root, keynames, routes, mock_port)
    run_s, mock_s = ("lp-run.cmd", "lp-mock.cmd") if util.IS_WIN else ("lp-run.sh", "lp-mock.sh")
    manifest = b.get("manifest") or ""
    files = {f["path"]: f["content"] for f in b["files"]}
    rel = os.path.relpath(pack_dir, root)
    doc = ["# %s with LogicPacks" % (repo or slug), "",
           "Access: %s. Pack files: `%s/` (README, core.md, playbooks/, rebuild-prompt.md, AGENTS.md)." % (b.get("access"), rel), "",
           "## Keys", "", "| Key | Status |", "|---|---|"] + ["| `%s` | %s |" % kv for kv in status] + [
           "", "## Run", "", "```sh", "./lp-mock.sh &            # only needed while some keys are MOCK", "./lp-run.sh <command>     # e.g. the dev command below",
           "```", ""] + (["Windows: PowerShell `Start-Process -NoNewWindow .\\lp-mock.cmd`, cmd `start /b lp-mock.cmd`, then "
                          "`.\\lp-run.cmd <command>` (Git Bash runs the .sh files).", ""] if util.IS_WIN else []) + ["Add a real key any time (hidden prompt, stays in your local vault): `logicpacks key add NAME`, then re-run",
           "`logicpacks add %s%s` to switch that service from the mock to the real API." % (arg, " --clone" if clone else ""), ""]
    if rewritten:
        doc += ["## Local copy changed for the mock", "", "Hardcoded API URLs now point at the local mock in: " + ", ".join("`%s`" % x for x in rewritten[:30]),
                "(only this local copy; undone automatically when you add the real key and re-run `logicpacks add`).", ""]
    doc += [files.get("README.md", "").split("## Commands", 1)[-1].join(["## Commands", ""]) if "## Commands" in files.get("README.md", "") else "",
            "", files.get("core.md", ""), "", files.get("AGENTS.md", ""), "", manifest]
    with open(os.path.join(root, "LOGICPACKS.md" if clone else "MANIFEST.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(doc) + "\n")
    return {"slug": slug, "via": how, "repo": repo, "path": root, "access": b.get("access"), "files": len(b["files"]),
            "private_files": len(b.get("private_files") or []),
            "keys": [{"name": n, "status": st} for n, st in status], "mock_routes": routes, "rewritten_files": rewritten,
            "accepted_key_grants": accepted, "waiting": waiting, "run": "%s <command>" % os.path.join(root, run_s),
            "mock": os.path.join(root, mock_s) if routes else None}


CMD_LP = ('if defined LP_BIN (set "LP=%LP_BIN%") else (\n'
          '  logicpacks mock --help >nul 2>&1 && (set "LP=logicpacks") || (set "LP=uvx logicpacks@latest")\n)\n')


def write_cmd_scripts(root, keynames, routes, mock_port):
    """Windows twins of lp-run.sh / lp-mock.sh: same .env.lp, same LP_BIN > logicpacks > uvx choice."""
    def q(x):
        return '"%s"' % x.replace('"', '')
    mocks = " ".join("--mock " + q("%s=%s" % kv) for kv in sorted(routes.items()))
    run = ['@echo off',
           "rem Run a command with this pack's keys: real keys as lp placeholders (keyd swaps them on allowed HTTPS hosts),",
           "rem missing keys as MOCK keys whose API calls go to the local mock (lp-mock.cmd). Usage: lp-run.cmd <command...>",
           'setlocal',
           'for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%~dp0.env.lp") do set "%%A=%%B"']
    if keynames or routes:
        run += [CMD_LP.rstrip("\n"), '%%LP%% run --keys=%s %s -- %%*' % (",".join(keynames) or "-none-", mocks)]
    else:
        run += ['%*']
    run += ['exit /b %ERRORLEVEL%']
    mock = ['@echo off',
            'rem Local stateful mock for the keys you do not have. State: .lp-mock\\state.json (delete it to reset the demo data).',
            'setlocal', CMD_LP.rstrip("\n"),
            '%%LP%% mock --port %d --state "%%~dp0.lp-mock\\state.json"' % mock_port, 'exit /b %ERRORLEVEL%']
    for name, lines in (("lp-run.cmd", run), ("lp-mock.cmd", mock)):
        with open(os.path.join(root, name), "w", encoding=util.CMD_ENCODING, errors="replace", newline="\r\n") as fh:
            fh.write("\n".join(lines) + "\n")


def cmd_add(a):
    r = add(a.pack, a.dir, clone=getattr(a, "clone", False), mock_port=getattr(a, "mock_port", 4010))
    if a.json:
        print(json.dumps(r, indent=2))
        return 0
    print("Added %s (%s access) to %s" % (r["slug"], r["access"], r["path"]))
    print("  %d pack files, %d private files" % (r["files"], r["private_files"]))
    for k in r["keys"]:
        print("  key %-28s %s" % (k["name"], k["status"]))
    if r["rewritten_files"]:
        print("  local copy: %d file(s) now call the local mock instead of hardcoded API URLs" % len(r["rewritten_files"]))
    for w in r["waiting"]:
        print("  waiting: %s" % w)
    doc = "LOGICPACKS.md" if getattr(a, "clone", False) else "MANIFEST.md"
    bg = ("; start the mock in the background: Start-Process -NoNewWindow %s (PowerShell) or start /b %s (cmd)" % (r["mock"], r["mock"])
          if util.IS_WIN else "; start the mock: %s &" % r["mock"]) if r["mock"] else ""
    print("Next: read %s%s, then run commands with %s" % (os.path.join(r["path"], doc), bg, r["run"]))
    return 0
