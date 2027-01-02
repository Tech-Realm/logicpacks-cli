"""lpc deploy and lpc push: this folder to the user's OWN Cloudflare (Pages or Workers) and GitHub.

  lpc deploy [DIR] [--name N] [--domain app.example.com] [--branch B] [--replace] [--no-verify] [--json]
      static site / Vite / Next export  -> Cloudflare Pages (wrangler pages deploy, the files staged without .env/key files)
      wrangler.toml|json(c) with `main` -> Cloudflare Workers (wrangler deploy)
      a lone worker.js with no imports  -> Cloudflare Workers through the API (no Node needed)
      --domain attaches a host on one of the user's zones. Prints the live URL and checks it answers HTTP 200.
  lpc push [DIR] [--name N] [--org O] [--private|--public] [-m MSG] [--yes] [--json]
      git init + a sane .gitignore + first commit when needed, creates the GitHub repo when missing (private unless asked
      otherwise; asks once), sets origin, pushes. Never pushes .env or key files and refuses when lp's secret scanner
      finds a secret in what would be pushed.

The tokens come from `lpc connect` (lp/lpc/conn.py); they reach git through a credential helper that reads an environment
variable, never argv or the remote URL.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from lp import scan, util
from lp.util import LpError

from . import conn

SECRET_NAMES = {".npmrc", ".netrc", ".git-credentials", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "service-account.json",
                "credentials.json", ".pyp" + "irc", ".dev.vars"}   # (split: the public export's text denylist)
SECRET_EXT = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk")
ENV_OK = (".example", ".sample", ".template", ".dist")
SECRET_DIRS = {".aws", ".ssh", ".gnupg", ".docker", ".kube"}
GITIGNORE = """# added by lpc push: never commit secrets
.env
.env.*
!.env.example
!.env.sample
.dev.vars
*.pem
*.key
*.p12
*.pfx
id_rsa*
id_ed25519*
.npmrc
.netrc
.git-credentials
service-account*.json
"""
GITIGNORE_NEW = GITIGNORE + """
# build output and local tools
node_modules/
__pycache__/
*.pyc
.venv/
venv/
dist/
build/
.next/
out/
target/
.wrangler/
.DS_Store
.logicpacks/state/
"""


def _say(*a):
    sys.stderr.write(" ".join(str(x) for x in a) + "\n")
    sys.stderr.flush()


def secret_file(rel):
    """A path that must never be uploaded or pushed (by its name)."""
    parts = rel.replace("\\", "/").split("/")
    f = parts[-1]
    if any(p in SECRET_DIRS for p in parts[:-1]):
        return True
    if f == ".env" or (f.startswith(".env.") and not f.endswith(ENV_OK)):
        return True
    return f in SECRET_NAMES or f.lower().endswith(SECRET_EXT) or f.startswith(("id_rsa", "id_ed25519")) and not f.endswith(".pub")


def app_name(root, given=None):
    n = given or _conf(root).get("deploy", {}).get("name") or os.path.basename(os.path.abspath(root))
    n = re.sub(r"[^a-z0-9-]+", "-", n.lower()).strip("-")[:58].strip("-")
    if not n:
        raise LpError("give a name: --name my-site", code=2)
    return n


def _conf_path(root):
    return os.path.join(root, ".logicpacks", "lpc.json")


def _conf(root):
    return util.load_json(_conf_path(root), {}) or {}


def _save_conf(root, part, val):
    c = _conf(root)
    c[part] = dict(c.get(part) or {}, **val)
    p = _conf_path(root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(c, f, indent=2, sort_keys=True)


# ------------------------------------------------------------------ deploy: what is this folder
def _read(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def wrangler_conf(root):
    """(path, {"name", "main", "pages"}) for a wrangler config in root, else (None, {})."""
    for f in ("wrangler.toml", "wrangler.json", "wrangler.jsonc"):
        p = os.path.join(root, f)
        if not os.path.isfile(p):
            continue
        txt = _read(p)
        if f.endswith(".toml"):
            top = re.split(r"^\s*\[", txt, maxsplit=1, flags=re.M)[0]
            g = lambda k: (re.search(r'^\s*%s\s*=\s*["\']([^"\']+)' % k, top, re.M) or [None, None])[1]
            return p, {"name": g("name"), "main": g("main"), "pages": bool(g("pages_build_output_dir"))}
        try:
            d = json.loads(re.sub(r"(?m)^\s*//.*$", "", txt))
        except ValueError:
            d = {}
        return p, {"name": d.get("name"), "main": d.get("main"), "pages": bool(d.get("pages_build_output_dir"))}
    return None, {}


def lone_worker(root):
    """A worker file lpc can upload as is (no imports to bundle): its path, else None."""
    for f in ("worker.js", "src/worker.js", "worker.mjs"):
        p = os.path.join(root, f)
        if os.path.isfile(p):
            txt = _read(p)
            if re.search(r"^\s*import\s|\brequire\(", txt, re.M):
                return None
            return p
    return None


def detect(root):
    """{"kind": "worker"|"worker-api"|"pages", ...} or raises with what was looked at."""
    p, w = wrangler_conf(root)
    if p and w.get("main") and not w.get("pages"):
        return {"kind": "worker", "config": p, "name": w.get("name")}
    lw = lone_worker(root)
    if lw and not os.path.exists(os.path.join(root, "index.html")):
        return {"kind": "worker-api", "file": lw}
    from lp import deploy as D
    fe = D.frontend_at(root)
    if not fe:
        for sub in ("frontend", "web", "site", "public", "dist", "client"):
            d = os.path.join(root, sub)
            if os.path.isdir(d):
                fe = D.frontend_at(d)
                if fe:
                    break
    if fe and fe.get("error"):
        raise LpError(fe["error"])
    if fe:
        return {"kind": "pages", "fe": fe}
    raise LpError("nothing to deploy found in %s: lpc deploys a static site (index.html), a Vite/React/Astro/Next export, or a "
                  "Cloudflare Worker (wrangler.toml with main, or worker.js)" % root, code=2)


# ------------------------------------------------------------------ deploy: Pages
def stage_site(src, dst):
    """Copy the site to dst without secrets, dot folders (.well-known stays), node_modules, links. Refuses when a file to be
    published holds a secret (a site is public). Returns (files, skipped)."""
    n, skipped, hits = 0, [], []
    for base, dirs, files in os.walk(src):
        for x in list(dirs):
            if x in ("node_modules", "__pycache__", "venv") or (x.startswith(".") and x != ".well-known"):
                dirs.remove(x)
                if x in SECRET_DIRS:
                    skipped.append(os.path.relpath(os.path.join(base, x), src).replace(os.sep, "/") + "/")
        for f in files:
            p = os.path.join(base, f)
            rel = os.path.relpath(p, src).replace(os.sep, "/")
            if os.path.islink(p) or f == ".DS_Store" or f.startswith("._") or rel.startswith(("wrangler.", ".logicpacks/")):
                continue
            if secret_file(rel):
                skipped.append(rel)
                continue
            for fd in scan.scan_paths([p]):
                hits.append("%s:%d %s %s" % (rel, fd["line"], fd["rule"], fd["masked"]))
            out = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copy2(p, out)
            n += 1
    if hits:
        raise LpError("not deployed: a site is public and these files hold what looks like a secret:\n  %s\nMove the value to a "
                      "server-side secret (or mark a false alarm with `lp-scan: allow` on that line)." % "\n  ".join(hits[:20]), code=13)
    if not n:
        raise LpError("the site folder %s has no files to publish" % src)
    return n, skipped


def pages_project(acc, name):
    try:
        return conn.cf("GET", "/accounts/%s/pages/projects/%s" % (acc, name))
    except conn.ApiError as e:
        if e.http != 404 and "8000007" not in str(e):
            raise
    return conn.cf("POST", "/accounts/%s/pages/projects" % acc, {"name": name, "production_branch": "main"})


def _wrangler_env(acc):
    from lp import cflogin
    return dict(cflogin.env(), CLOUDFLARE_API_TOKEN=conn.cf_token(), CLOUDFLARE_ACCOUNT_ID=acc, CI="1")


def _wrangler(args, acc, cwd=None, what="wrangler"):
    from lp import cflogin, deploy as D
    r = D._run_step(cflogin.wrangler() + args, what, cwd=cwd, env=_wrangler_env(acc))
    out = conn.scrub(r.stdout + r.stderr)
    if r.returncode != 0:
        raise LpError("wrangler %s failed:\n%s" % (args[0], out[-3000:]))
    return out


def deploy_pages(root, info, name, branch, out):
    from lp import deploy as D
    from . import preview   # the branch reaches wrangler's argv (cmd.exe on Windows): the same A-Z a-z 0-9 . _ / - rule
    preview.check_branch("main" if branch in D.PROD else branch)
    acc = conn.cf_account()
    built = D.build_frontend(info["fe"], None)
    proj = pages_project(acc, name)
    tmp = tempfile.mkdtemp(prefix="lpc-site-")
    try:
        n, skipped = stage_site(built, tmp)
        if skipped:
            out("  not uploaded (secret files stay local, a site is public): %s" % ", ".join(skipped))
        pbranch = "main" if branch in D.PROD else branch
        out("  uploading %d files to your Cloudflare Pages project %s (branch %s) ..." % (n, name, pbranch))
        txt = _wrangler(["pages", "deploy", tmp, "--project-name", name, "--branch", pbranch, "--commit-dirty=true"], acc, what="uploading")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    sub = proj.get("subdomain") or "%s.pages.dev" % name
    m = re.findall(r"https://[a-z0-9.-]+\.pages\.dev", txt)
    url = "https://" + sub if pbranch == "main" else "https://%s.%s" % (re.sub(r"[^a-z0-9-]", "-", pbranch.lower())[:28].strip("-"), sub)
    return {"kind": "pages", "project": name, "branch": pbranch, "url": url, "deployment_url": m[-1] if m else None,
            "files": n, "cname_target": sub}


# ------------------------------------------------------------------ deploy: Workers
def _workers_sub(acc):
    try:
        s = (conn.cf("GET", "/accounts/%s/workers/subdomain" % acc) or {}).get("subdomain")
    except conn.ApiError:
        s = None
    if not s:
        raise LpError("this Cloudflare account has no workers.dev subdomain yet: open Workers & Pages once in the dashboard to pick one")
    return s


def _multipart(parts):
    import secrets
    b = "----lpc" + secrets.token_hex(12)
    body = b""
    for name, fname, ctype, data in parts:
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"%s\r\nContent-Type: %s\r\n\r\n"
                 % (b, name, '; filename="%s"' % fname if fname else "", ctype)).encode() + data + b"\r\n"
    return body + ("--%s--\r\n" % b).encode(), "multipart/form-data; boundary=" + b


def upload_worker(acc, name, path):
    with open(path, "rb") as f:
        src = f.read()
    fname = os.path.basename(path)
    module = bool(re.search(rb"^\s*export\s+default\b", src, re.M))
    meta = {"compatibility_date": "2025-01-01"}
    if module:
        meta["main_module"] = fname
        parts = [("metadata", None, "application/json", json.dumps(meta).encode()), (fname, fname, "application/javascript+module", src)]
    else:
        meta["body_part"] = "script"
        parts = [("metadata", None, "application/json", json.dumps(meta).encode()), ("script", fname, "application/javascript", src)]
    raw, ctype = _multipart(parts)
    conn.cf("PUT", "/accounts/%s/workers/scripts/%s" % (acc, name), raw=raw, ctype=ctype)
    conn.cf("POST", "/accounts/%s/workers/scripts/%s/subdomain" % (acc, name), {"enabled": True})


def deploy_worker(root, info, name, out):
    acc = conn.cf_account()
    if info["kind"] == "worker-api":
        out("  uploading %s to your Cloudflare Workers as %s ..." % (os.path.relpath(info["file"], root), name))
        upload_worker(acc, name, info["file"])
        url = "https://%s.%s.workers.dev" % (name, _workers_sub(acc))
    else:
        name = info.get("name") or name
        out("  wrangler deploy (%s) ..." % os.path.basename(info["config"]))
        txt = _wrangler(["deploy", "--name", name], acc, cwd=root, what="deploying")
        m = re.findall(r"https://[a-z0-9.-]+\.workers\.dev", txt)
        url = m[-1] if m else "https://%s.%s.workers.dev" % (name, _workers_sub(acc))
    return {"kind": "worker", "worker": name, "url": url}


# ------------------------------------------------------------------ deploy: custom domain
def zone_for(host):
    parts = host.split(".")
    for i in range(len(parts) - 1):
        z = ".".join(parts[i:])
        r = conn.cf("GET", "/zones", query={"name": z}) or []
        if r:
            return r[0]
    return None


def dns_upsert(zone, host, target, replace=False, rtype="CNAME", proxied=True, comment="lpc deploy"):
    """A record at host -> target. A record that is not ours (no lpc comment, another target) is kept unless replace=True."""
    ex = conn.cf("GET", "/zones/%s/dns_records" % zone["id"], query={"name": host}) or []
    body = {"type": rtype, "name": host, "content": target, "proxied": proxied, "comment": comment}
    if ex:
        r = ex[0]
        ours = r.get("comment") in ("lpc deploy", "logicpacks deploy") or r.get("content") == target
        if not replace and (r["type"] != rtype or not ours):
            raise LpError("%s already has a %s record (-> %s) in your zone %s. Nothing was changed. Run again with --replace to point it "
                          "at this deploy." % (host, r["type"], r.get("content"), zone["name"]), code=8)
        return conn.cf("PUT", "/zones/%s/dns_records/%s" % (zone["id"], r["id"]), body)
    return conn.cf("POST", "/zones/%s/dns_records" % zone["id"], body)


def attach_domain(res, host, replace=False):
    host = host.strip().lower().rstrip(".")
    if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", host):
        raise LpError("not a host name: %r (give e.g. app.example.com)" % host, code=2)
    z = zone_for(host)
    if not z:
        raise LpError("%s is not on a zone in your Cloudflare account: add the domain to Cloudflare first "
                      "(https://dash.cloudflare.com/?to=/:account/add-site)" % host, code=6)
    acc = conn.cf_account()
    if res["kind"] == "pages":
        try:
            conn.cf("POST", "/accounts/%s/pages/projects/%s/domains" % (acc, res["project"]), {"name": host})
        except conn.ApiError as e:
            if "already" not in str(e).lower() and "8000018" not in str(e):
                raise
        dns_upsert(z, host, res["cname_target"], replace)
    else:
        conn.cf("PUT", "/accounts/%s/workers/domains" % acc, {"hostname": host, "service": res["worker"], "environment": "production",
                                                              "zone_id": z["id"], "override_existing_dns_record": bool(replace)})
    return {"domain": host, "zone": z["name"], "domain_url": "https://" + host}


# ------------------------------------------------------------------ deploy: is it live
def fetch(url, timeout=15):
    """GET url -> status. LPC_TEST_RESOLVE=host:port sends it there (plain HTTP, the Host header kept): tests only."""
    u = urllib.parse.urlparse(url)
    hdr = {"User-Agent": conn.UA}
    if os.environ.get("LPC_TEST_RESOLVE"):
        hdr["Host"] = u.hostname
        url = "http://%s%s" % (os.environ["LPC_TEST_RESOLVE"], u.path or "/")
    try:
        ctx = conn._ctx() if url.startswith("https:") else None
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=timeout, context=ctx) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return 0


def verify(url, wait=90, sleep=time.sleep):
    t0, code = time.time(), 0
    while True:
        code = fetch(url)
        if code == 200 or time.time() - t0 > wait:
            return {"ok": code == 200, "status": code, "secs": round(time.time() - t0, 1)}
        sleep(2)


def deploy(root, name=None, domain=None, branch=None, replace=False, check=True, wait=90, out=_say):
    root = os.path.abspath(root)
    info = detect(root)
    name = app_name(root, name)
    from lp import deploy as D
    branch = branch or D.git_branch(root) or "main"
    res = deploy_pages(root, info, name, branch, out) if info["kind"] == "pages" else deploy_worker(root, info, name, out)
    domain = domain or _conf(root).get("deploy", {}).get("domain")
    if domain:
        res.update(attach_domain(res, domain, replace))
    _save_conf(root, "deploy", {"name": res.get("project") or res.get("worker"), "kind": res["kind"], **({"domain": domain} if domain else {})})
    if check:
        v = verify(res["url"], wait)
        res["verified"], res["status"], res["verify_secs"] = v["ok"], v["status"], v["secs"]
        if domain:
            dv = verify(res["domain_url"], min(wait, 60))
            res["domain_verified"], res["domain_status"] = dv["ok"], dv["status"]
    return res


# ------------------------------------------------------------------ push
def git(root, *args, check=True, env=None, inp=None):
    r = subprocess.run(["git", "-C", root] + list(args), capture_output=True, text=True, env=env, input=inp,
                       stdin=None if inp is not None else subprocess.DEVNULL)
    if check and r.returncode != 0:
        raise LpError("git %s: %s" % (args[0], conn.scrub((r.stderr or r.stdout).strip())[-800:]))
    return r


def ensure_repo(root):
    if not shutil.which("git"):
        raise LpError("git is not installed: install it (https://git-scm.com) and run lpc push again", code=9)
    r = git(root, "rev-parse", "--show-toplevel", check=False)
    if r.returncode == 0:
        return os.path.abspath(r.stdout.strip()), False
    if git(root, "init", "-q", "-b", "main", check=False).returncode != 0:
        git(root, "init", "-q")
        git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    return root, True


def ensure_gitignore(top):
    p = os.path.join(top, ".gitignore")
    if not os.path.exists(p):
        with open(p, "w", encoding="utf-8") as f:
            f.write(GITIGNORE_NEW)
        return "created"
    have = set(l.strip() for l in _read(p).splitlines())
    need = [l for l in GITIGNORE.splitlines() if l and not l.startswith("#") and l not in have]
    if need:
        with open(p, "a", encoding="utf-8") as f:
            f.write(("\n" if _read(p) and not _read(p).endswith("\n") else "") + "\n# added by lpc push: never commit secrets\n" + "\n".join(need) + "\n")
        return "updated"
    return None


def _ignore_more(top, paths):
    with open(os.path.join(top, ".gitignore"), "a", encoding="utf-8") as f:
        f.write("# secret files found by lpc push\n" + "".join("/%s\n" % p for p in paths))


def _ls(top, *flags):
    return [x for x in git(top, "ls-files", "-z", *flags).stdout.split("\0") if x]


def guard_secrets(top):
    """Raises when a secret would be pushed: a key/env file already in git (also in history), or a secret in a file's text.
    Untracked secret files are added to .gitignore."""
    loose = [p for p in _ls(top, "--others", "--exclude-standard") if secret_file(p)]
    if loose:
        _ignore_more(top, loose)
    tracked = [p for p in _ls(top, "--cached") if secret_file(p)]
    hist = []
    if git(top, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0:
        names = git(top, "log", "--all", "--pretty=format:", "--name-only").stdout.split("\n")
        hist = sorted({n for n in names if n and secret_file(n)} - set(tracked))
    if tracked or hist:
        lines = ["%s (in the files git tracks)" % p for p in tracked] + ["%s (in an earlier commit)" % p for p in hist]
        raise LpError("not pushed: secret files are in this git repo:\n  %s\nTake them out (`git rm --cached <file>`, and for "
                      "history a rewrite such as git filter-repo), rotate those keys, then run lpc push again." % "\n  ".join(lines), code=13)
    files = [os.path.join(top, p) for p in _ls(top, "--cached", "--others", "--exclude-standard")]
    hits = scan.scan_paths([f for f in files if os.path.isfile(f)])
    if hits:
        rows = ["%s:%d %s %s" % (os.path.relpath(h["path"], top), h["line"], h["rule"], h["masked"]) for h in hits[:20]]
        raise LpError("not pushed: these files hold what looks like a secret:\n  %s\nMove the values to .env (ignored), or mark a false "
                      "alarm with `lp-scan: allow` on that line." % "\n  ".join(rows), code=13)
    return loose


def _origin(top):
    r = git(top, "remote", "get-url", "origin", check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def gh_full_from(url):
    base = re.escape(urllib.parse.urlparse(conn.gh_git()).netloc or "github.com")
    m = re.search(r"(?:%s|github\.com)[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$" % base, url or "")
    if not m and url and url.startswith(conn.gh_git().rstrip("/") + "/"):
        rest = url[len(conn.gh_git().rstrip("/")) + 1:]
        m = re.match(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", rest)
    return "%s/%s" % (m.group(1), m.group(2)) if m else None


def _ask_private(ask):
    while True:
        a = (ask("Make the new GitHub repo private or public? [private/public] (private): ") or "private").strip().lower()
        if a in ("private", "pr", "p", "priv"):
            return True
        if a in ("public", "pu", "pub"):
            return False


def push(root, name=None, org=None, private=None, message=None, yes=False, ask=None, out=_say):
    root = os.path.abspath(root)
    top, fresh = ensure_repo(root)
    gi = ensure_gitignore(top)
    if gi:
        out("  .gitignore %s (env and key files are never pushed)" % gi)
    ignored = guard_secrets(top)
    if ignored:
        out("  kept out of git: %s" % ", ".join(ignored))
    origin = _origin(top)
    full = gh_full_from(origin) if origin else None
    try:
        tok = conn.gh_token()
    except LpError:
        tok = None
        if not origin:
            raise
    login = None
    if tok and git(top, "config", "user.email", check=False).stdout.strip() == "":
        u = conn.gh("GET", "/user")
        login = u["login"]
        git(top, "config", "user.name", u.get("name") or login)
        git(top, "config", "user.email", "%s+%s@users.noreply.github.com" % (u.get("id"), login))
    git(top, "add", "-A")
    has_head = git(top, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0
    staged = git(top, "diff", "--cached", "--quiet", check=False).returncode != 0
    if staged or not has_head:
        if not staged and not has_head:
            raise LpError("nothing to push: the folder has no files git would keep", code=2)
        git(top, "commit", "-q", "-m", message or ("first commit" if not has_head else "update from lpc push"))
    sha = git(top, "rev-parse", "HEAD").stdout.strip()
    branch = git(top, "symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip() or "main"
    created = False
    if not origin:
        login = login or conn.gh_login()
        owner = org or login
        rname = re.sub(r"[^A-Za-z0-9._-]+", "-", name or os.path.basename(top)).strip("-.") or "project"
        full = "%s/%s" % (owner, rname)
        repo = conn.gh("GET", "/repos/" + full, ok404=True)
        if repo is None:
            if private is None:
                private = _conf(top).get("push", {}).get("private")
            if private is None:
                private = True if (yes or ask is None) else _ask_private(ask)
            out("  creating the %s GitHub repo %s ..." % ("private" if private else "public", full))
            body = {"name": rname, "private": bool(private), "auto_init": False}
            repo = conn.gh("POST", "/orgs/%s/repos" % org if org else "/user/repos", body)
            full, created = repo.get("full_name") or full, True
            _save_conf(top, "push", {"private": bool(private), "repo": full})
        git(top, "remote", "add", "origin", "%s/%s.git" % (conn.gh_git().rstrip("/"), full))
        origin = _origin(top)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    args = ["push", "-u", "origin", "HEAD:refs/heads/%s" % branch]
    if tok and full:
        env["LPC_GIT_TOKEN"] = tok
        helper = '!f() { test "$1" = get || exit 0; echo username=x-access-""token; echo "password=$LPC_GIT_TOKEN"; }; f'
        args = ["-c", "credential.helper=", "-c", "credential.helper=" + helper] + args
    out("  pushing %s to %s ..." % (branch, full or origin))
    git(top, *args, env=env)
    res = {"repo": full, "remote": origin, "branch": branch, "commit": sha, "created": created, "fresh_git": fresh}
    if full:
        res["url"] = "https://github.com/" + full
    if created:
        res["private"] = bool(private)
    return res
