"""logicpacks deploy: frontends to YOUR Cloudflare Pages, backends to LogicPacks Deploy (early access, limited regions).

Your Cloudflare token stays on this machine (local vault, OS keychain) and is used here only, by wrangler and the
Cloudflare API. LogicPacks Deploy never receives it. A custom domain on a backend creates a tunnel in YOUR account
and sends only that one tunnel's run token to your app's box.

  logicpacks deploy login cloudflare        token link with the right permissions; paste (or --from-clipboard)
  logicpacks deploy login logicpacks        a LogicPacks Deploy account for backends (email + handle)
  logicpacks deploy [--path P]              detect frontend / backend / both, deploy, print URLs
  logicpacks deploy status | logs | rollback | delete | stop | start
  logicpacks deploy env set KEY=VALUE ... | env unset KEY | env ls
  logicpacks deploy domain add example.com [--backend] | domain rm | domain ls
  logicpacks deploy ci                      GitHub Action: main -> production, other branches -> previews
  logicpacks deploy credits [--apply N --reason "..."]   compute credits: balance, burn rate, run-out; apply for a grant
  logicpacks deploy settings --size small|medium|large [--always-on|--sleep-when-idle]
  logicpacks deploy stats [app] [--week|--month]   backend calls per day, status codes, latency, top paths, credits

Backends run on compute credits (early access, no payments): 1 credit = 1 app-hour at the smallest size, metered per
minute while awake; sleeping is free; always-on never sleeps. Free monthly credits for everyone, more for students.
"""
import argparse
import getpass
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from . import util
from .util import LpError

API = os.environ.get("LPD_API") or "https://deploy.logicpacks.io"
CF = "https://api.cloudflare.com/client/v4"
CF_KEY = "LPD_CLOUDFLARE_TOKEN"
LPD_KEY = "LPD_TOKEN"
CONF = os.path.join(".logicpacks", "deploy.json")
PROD = ("main", "master", "production")
UA = "logicpacks-deploy"
PERMS = [{"key": "page", "type": "edit"}, {"key": "dns", "type": "edit"}, {"key": "zone", "type": "read"},
         {"key": "argotunnel", "type": "edit"}, {"key": "account_settings", "type": "read"},
         {"key": "user_details", "type": "read"}, {"key": "memberships", "type": "read"}]
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".pytest_cache", ".mypy_cache", ".next",
             ".logicpacks", ".wrangler", ".idea", ".vscode", ".DS_Store"}
OUT = {"json": False}
STATUS_URL = "https://status.logicpacks.io/api.json"
NOTICE = ("Free tier runs on community hardware. Free compute comes with free risks: expect outages. Your data "
          "is snapshotted; apps fall back to a cached copy when we're down. Status: https://status.logicpacks.io")
PAID_NOTE = "Paid tier on global servers with priority and higher uptime: join the waitlist with `logicpacks deploy waitlist --paid --email you@x.com`."


def say(*a):
    if not OUT["json"]:
        print(*a)
        sys.stdout.flush()


def token_link():
    q = urllib.parse.urlencode({"permissionGroupKeys": json.dumps(PERMS, separators=(",", ":")), "accountId": "*",
                                "zoneId": "all", "name": "LogicPacks Deploy"})
    return "https://dash.cloudflare.com/profile/api-tokens?" + q


# ------------------------------------------------------------------ local secrets (vault; env wins, for CI)
def _vault():
    from .vault import Vault
    return Vault()


def secret(name, env_names):
    # In a LogicPacks machine the env carries the machine owner's key; a sign-in made on this machine (vault) wins over it.
    if name == LPD_KEY and os.environ.get("LP_MACHINE"):
        try:
            v = _vault().get(name)
            if v:
                return v
        except Exception:
            pass
    for e in env_names:
        if os.environ.get(e):
            return os.environ[e]
    try:
        return _vault().get(name)
    except Exception:
        return None


def store_secret(name, value, host):
    from . import scan
    v = _vault()
    m = {"placeholder": (v.meta().get(name) or {}).get("placeholder") or "lp_sealed_" + secrets.token_hex(10),
         "hint": scan.mask(value), "provider": "cloudflare" if "cloudflare" in host else "logicpacks-deploy",
         "hosts": [host], "packs": [], "rate": 0, "created": util.now()}
    v.put(name, value, m)


def cf_token():
    t = secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"])
    if not t:
        raise LpError("no Cloudflare token yet: run `logicpacks deploy login cloudflare` (opens a pre-filled token page)")
    return t


def lpd_token():
    t = secret(LPD_KEY, ["LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"])
    if not t:
        raise LpError("not signed in to LogicPacks on this machine: run `logicpacks deploy login` (a link + a one-time code)")
    return t


# ------------------------------------------------------------------ http
def http(method, url, body=None, headers=None, raw=None, timeout=60):
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(txt) if txt.strip().startswith(("{", "[")) else {"text": txt})
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(txt)
        except ValueError:
            return e.code, {"error": txt[:300] or str(e)}
    except urllib.error.URLError as e:
        raise LpError("cannot reach %s: %s" % (url.split("/")[2], e.reason))


def cf(method, path, body=None, token=None):
    code, d = http(method, CF + path, body, {"Authorization": "Bearer " + (token or cf_token())})
    if not d.get("success", code < 300):
        msg = "; ".join("%s %s" % (e.get("code"), e.get("message")) for e in d.get("errors") or []) or str(d)[:300]
        raise LpError("Cloudflare %s %s: %s" % (method, path.split("?")[0], msg))
    return d.get("result")


def lpd(method, path, body=None, raw=None, token=None, timeout=120, auth=True):
    h = {"Authorization": "Bearer " + (token or lpd_token())} if auth else {}
    if raw is not None:
        h["Content-Type"] = "application/gzip"
    code, d = http(method, API + path, body, h, raw=raw, timeout=timeout)
    if code >= 300:
        raise LpError("LogicPacks Deploy: %s" % (d.get("error") or d), code=2)
    return d


def account_id(token=None):
    if os.environ.get("CLOUDFLARE_ACCOUNT_ID"):
        return os.environ["CLOUDFLARE_ACCOUNT_ID"]
    c = util.config()
    if c.get("deploy_cf_account"):
        return c["deploy_cf_account"]
    accs = cf("GET", "/accounts?per_page=50", token=token) or []
    if not accs:
        raise LpError("this Cloudflare token sees no account (add Account Settings: Read)")
    c["deploy_cf_account"] = accs[0]["id"]
    util.save_config(c)
    return accs[0]["id"]


# ------------------------------------------------------------------ login
def cmd_login(a):
    if a.provider == "cloudflare":
        return login_cloudflare(a)
    return login_logicpacks(a)


def _clipboard():
    for cmd in (["pbpaste"], ["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"],
                ["powershell", "-NoProfile", "-Command", "Get-Clipboard"]):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode == 0:
                return r.stdout.strip()
    raise LpError("no clipboard tool found; paste with --token-stdin instead")


def login_cloudflare(a):
    link = token_link()
    if a.token_stdin:
        tok = sys.stdin.readline().strip()
    elif a.from_clipboard:
        tok = _clipboard()
    elif a.link_only or not sys.stdin.isatty():
        res = {"link": link, "next": "Create the token on that page (Continue to summary -> Create Token -> Copy), then run "
                                     "`logicpacks deploy login cloudflare --from-clipboard`. The token stays on this machine."}
        return _out(res, "Open this link, create the token and copy it:\n  %s\nThen run: logicpacks deploy login cloudflare --from-clipboard" % link)
    else:
        say("1. Opening Cloudflare with the permissions pre-filled (Pages, DNS, Tunnel, read account/zone):\n   %s" % link)
        try:
            webbrowser.open(link)
        except Exception:
            pass
        say("2. Click 'Continue to summary' -> 'Create Token' -> copy it.")
        tok = getpass.getpass("3. Paste the token here (hidden): ").strip()
    if not re.match(r"^[A-Za-z0-9_\-]{30,}$", tok or ""):
        raise LpError("that does not look like a Cloudflare API token")
    code, d = http("GET", CF + "/user/tokens/verify", headers={"Authorization": "Bearer " + tok})
    try:
        accs = cf("GET", "/accounts?per_page=50", token=tok) or []   # user tokens and account-owned tokens both list accounts
    except LpError as e:
        raise LpError("Cloudflare rejected the token: %s" % (d.get("errors") if code >= 300 else e))
    zones = cf("GET", "/zones?per_page=50", token=tok) or []
    store_secret(CF_KEY, tok, "api.cloudflare.com")
    c = util.config()
    if accs:
        c["deploy_cf_account"] = accs[0]["id"]
    util.save_config(c)
    res = {"ok": True, "stored": CF_KEY + " (local vault, this machine only)",
           "accounts": [x["name"] for x in accs], "zones": [z["name"] for z in zones]}
    zs = res["zones"]
    return _out(res, "Saved in your local vault (never sent to LogicPacks). Account: %s. Zones: %s" % (
        ", ".join(res["accounts"]) or "?", (", ".join(zs[:5]) + (" and %d more" % (len(zs) - 5) if len(zs) > 5 else "")) if zs
        else "none (custom domains need a zone in this account)"))


CONNECT = os.environ.get("LPD_CONNECT_URL") or "https://logicpacks.io/m/connect"


def connect_link():
    """The sign-in page. With a key already here (a LogicPacks machine), the link opens as that account, so a guest can sign
    up in place and keep its machines; otherwise the browser's own LogicPacks session decides."""
    t = secret(LPD_KEY, ["LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"])
    if t:
        try:
            return lpd("POST", "/v1/machines/connect-link", {}, token=t)["url"]
        except LpError:
            pass
    return CONNECT


def _registry_login(handle):
    """Packs (push, publish, sign) use the pack registry identity: take the same handle there when this machine has none."""
    cur = util.config().get("handle")
    if cur:
        return "pack registry: already @%s" % cur
    if handle.startswith("guest-"):   # no guest_xxxx publisher names on the registry: the person picks one
        return "pack registry: to push packs pick a name with `lp login --handle <name>`"
    h = handle.replace("-", "_")
    try:
        import contextlib
        from . import keycmds
        with contextlib.redirect_stdout(io.StringIO()):
            keycmds.login(argparse.Namespace(registry=None, handle=h))
        return "pack registry: @%s" % h
    except Exception as e:
        return "pack registry: not signed in (%s); run `lp login --handle <name>` to push packs" % str(e)[:120]


def redeem_code(code):
    d = lpd("POST", "/v1/machines/connect-redeem", {"code": code}, auth=False)
    store_secret(LPD_KEY, d.pop("token"), API.split("/")[2])
    d["stored"] = LPD_KEY + " (local vault)"
    d["packs"] = _registry_login(d["handle"])
    return _out(d, "Signed in as @%s (%s): %s compute credits. Backends: `logicpacks deploy --backend-only`. GPU: `lp gpu`. %s." % (
        d["handle"], d.get("tier"), d.get("credits", "?"), d["packs"][0].upper() + d["packs"][1:]))


def login_link(a):
    link = connect_link()
    nxt = ("Open the link (sign up there if you are new), copy the code it shows, then run "
           "`logicpacks deploy login --code XXXX-XXXX` (or give the code to your AI).")
    if OUT["json"] or not sys.stdin.isatty():
        return _out({"link": link, "next": nxt}, "Sign in to LogicPacks: open this link\n  %s\n%s" % (link, nxt))
    say("Sign in to LogicPacks (or sign up for free): open this link\n  %s" % link)
    try:
        webbrowser.open(link)
    except Exception:
        pass
    code = input("Paste the code from that page: ").strip()
    if not code:
        raise LpError("no code: run `logicpacks deploy login` again when you have it")
    return redeem_code(code)


def login_logicpacks(a):
    if getattr(a, "code", None):
        return redeem_code(a.code)
    if not a.email:   # sign in (or sign up) in the browser: link + one-time code
        return login_link(a)
    handle = a.handle
    if not handle:
        try:
            from . import identity
            handle = (identity.whoami() or {}).get("handle")
        except Exception:
            handle = None
        handle = re.sub(r"[^a-z0-9-]", "", (handle or os.environ.get("USER") or "me").lower().lstrip("@"))[:20]
    email = a.email or (input("Email (a university .edu.pk email asks for student credits): ").strip() if sys.stdin.isatty() else "")
    if not email:
        raise LpError("--email is needed")
    if not a.accept_terms:
        if not sys.stdin.isatty():
            raise LpError("read the terms at https://logicpacks.io/deploy/terms, then pass --accept-terms")
        if input("Accept the terms at https://logicpacks.io/deploy/terms? [y/N] ").strip().lower() not in ("y", "yes"):
            raise LpError("terms not accepted")
    d = lpd("POST", "/v1/signup", {"handle": handle, "email": email, "accept_terms": True, "label": "cli"}, auth=False)
    store_secret(LPD_KEY, d["token"], API.split("/")[2])
    d.pop("token")
    d["stored"] = LPD_KEY + " (local vault)"
    msg = "Signed in as @%s: %s compute credits this month." % (d["handle"], d.get("credits", "?"))
    if d.get("requested_plan") == "student":
        msg += " Student credits requested (university email); confirmed by hand during early access."
    return _out(d, msg)


def cmd_waitlist(a):
    d = lpd("POST", "/v1/waitlist", {"email": a.email, "source": "paid-cli" if a.paid else "cli"}, auth=False)
    return _out(d, d.get("message"))


def cmd_plan(a):
    d = lpd("POST", "/v1/plan", {"plan": a.plan})
    return _out(d, d.get("message"))


def cmd_credits(a):
    if a.apply:
        if not a.reason:
            raise LpError("say what the credits are for: --reason \"...\"")
        d = lpd("POST", "/v1/credits/apply", {"credits": a.apply, "reason": a.reason})
        return _out(d, d.get("message"))
    d = lpd("GET", "/v1/credits")
    lines = ["Compute credits: %d (resets to the monthly %d on %s; no rollover; grants carry over)" % (
        d["balance"], d["monthly_allowance"], d["resets"]),
        "  burning now: %d/hour%s" % (d["burn_per_hour_now"], ", runs out %s" % d["runs_out_at_current_rate"]
                                       if d.get("runs_out_at_current_rate") else " (everything asleep)")]
    if d.get("burn_per_hour_always_on"):
        lines.append("  always-on alone: %d/hour, runs out %s" % (d["burn_per_hour_always_on"], d["runs_out_always_on_only"]))
    for k, v in sorted((d.get("used_this_month") or {}).items()):
        lines.append("  used this month: %-30s %d" % (k, v))
    lines.append("  sizes: " + ", ".join("%s %s vCPU/%s = %d/h" % (k, v["cpus"], v["ram"], v["credits_per_hour"])
                                        for k, v in d["sizes"].items()))
    lines.append("  need more? " + d["more"])
    return _out(d, "\n".join(lines))


def cmd_stats(a):
    if a.name:
        a.app = a.name
    name = _app_for(a)
    days = 30 if a.month else (a.days or 7)
    d = lpd("GET", "/v1/apps/%s/stats?days=%d" % (name, days))
    t = d["total"]
    lat = "p50 <=%s ms, p95 <=%s ms" % (t["p50_ms"], t["p95_ms"]) if t.get("p50_ms") else "no requests"
    lines = ["%s: %d backend calls in the last %d days (2xx %d, 3xx %d, 4xx %d, 5xx %d), %s; awake %d min, %d credits" % (
        name, t["requests"], days, t["2xx"], t["3xx"], t["4xx"], t["5xx"], lat, t["awake_minutes"], t["credits_burned"])]
    for r in d["per_day"]:
        lines.append("  %s  %6d calls  2xx %-5d 4xx %-5d 5xx %-5d p95 %s ms  awake %d min  %d credits" % (
            r["day"], r["requests"], r["2xx"], r["4xx"], r["5xx"], r["p95_ms"] if r["p95_ms"] is not None else "-",
            r["awake_minutes"], r["credits_burned"]))
    if d["top_paths"]:
        lines.append("  top paths: " + ", ".join("%s %d" % (p["path"], p["n"]) for p in d["top_paths"]))
    return _out(d, "\n".join(lines))


def cmd_settings(a):
    body = {}
    if a.size:
        body["size"] = a.size
    if a.always_on is not None:
        body["always_on"] = a.always_on
    if not body:
        raise LpError("pass --size small|medium|large and/or --always-on / --sleep-when-idle")
    d = lpd("POST", "/v1/apps/%s/settings" % _app_for(a), body)
    return _out(d, "%s: size %s (%d credits/hour while awake), %s" % (d["app"], d["size"], d["credits_per_hour_awake"],
                                                                     "always-on" if d["always_on"] else "sleeps after 10 min idle"))


# ------------------------------------------------------------------ detection
def _read(p):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _pkg(d):
    try:
        return json.loads(_read(os.path.join(d, "package.json")) or "{}")
    except ValueError:
        return {}


def _deps(pkg):
    return set((pkg.get("dependencies") or {}).keys()) | set((pkg.get("devDependencies") or {}).keys())


def frontend_at(d):
    pkg = _pkg(d)
    deps = _deps(pkg)
    build = (pkg.get("scripts") or {}).get("build")
    if "next" in deps:
        cfgs = "".join(_read(os.path.join(d, f)) for f in ("next.config.js", "next.config.mjs", "next.config.ts"))
        if not re.search(r"output\s*:\s*['\"]export['\"]", cfgs):
            return {"dir": d, "kind": "next", "error": "Next.js needs `output: 'export'` in next.config (static export) for Pages"}
        return {"dir": d, "kind": "next", "build": "npm run build", "out": "out"}
    if build and deps & {"vite", "react-scripts", "astro", "@sveltejs/kit", "vue", "svelte", "@vitejs/plugin-react", "parcel"}:
        out = "build" if "react-scripts" in deps else "dist"
        m = re.search(r"outDir\s*:\s*['\"]([^'\"]+)", _read(os.path.join(d, "vite.config.js")) + _read(os.path.join(d, "vite.config.ts")))
        return {"dir": d, "kind": "vite" if "vite" in deps else "spa", "build": "npm run build", "out": m.group(1) if m else out}
    if os.path.exists(os.path.join(d, "index.html")) and not backend_at(d):
        # plain HTML; a package.json without a known framework (tooling, a dev server, linters) does not change that
        return {"dir": d, "kind": "static", "build": None, "out": "."}
    return None


def backend_at(d):
    if any(os.path.exists(os.path.join(d, f)) for f in ("requirements.txt", "pyproject.toml")):
        return {"dir": d, "runtime": "python"}
    for f in ("main.py", "app.py", "server.py"):
        if re.search(r"FastAPI\(|Flask\(", _read(os.path.join(d, f))):
            return {"dir": d, "runtime": "python"}
    pkg = _pkg(d)
    if pkg and _deps(pkg) & {"express", "fastify", "koa", "hono", "@hono/node-server", "@nestjs/core"} and "vite" not in _deps(pkg):
        return {"dir": d, "runtime": "node"}
    return None


def detect(root):
    fe = be = None
    for sub in (".", "frontend", "web", "client", "site", "app", "ui"):
        d = os.path.normpath(os.path.join(root, sub))
        if os.path.isdir(d) and not fe:
            fe = frontend_at(d)
    for sub in (".", "backend", "api", "server"):
        d = os.path.normpath(os.path.join(root, sub))
        if os.path.isdir(d) and not be:
            be = backend_at(d)
    if fe and be and fe["dir"] == be["dir"] and fe["kind"] == "static":
        fe = None
    return fe, be


def git_branch(root):
    for e in ("LPD_BRANCH", "GITHUB_HEAD_REF", "GITHUB_REF_NAME", "CF_PAGES_BRANCH"):
        if os.environ.get(e):
            return os.environ[e]
    r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, capture_output=True, text=True)
    b = r.stdout.strip() if r.returncode == 0 else ""
    return b if b and b != "HEAD" else "main"


def load_conf(root):
    try:
        with open(os.path.join(root, CONF)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_conf(root, c):
    os.makedirs(os.path.join(root, ".logicpacks"), exist_ok=True)
    with open(os.path.join(root, CONF), "w") as f:
        json.dump(c, f, indent=2)
        f.write("\n")


def app_name(root, a=None, conf=None):
    n = (a and getattr(a, "app", None)) or (conf or {}).get("app") or os.path.basename(os.path.abspath(root))
    n = re.sub(r"[^a-z0-9-]+", "-", n.lower()).strip("-")
    n = re.sub(r"-{2,}", "-", n)[:24].strip("-")
    if not re.match(r"^[a-z]", n or ""):
        n = ("app-" + n)[:24]
    return n


# ------------------------------------------------------------------ frontend -> user's Cloudflare Pages
def _npm():
    return shutil.which("npm") or shutil.which("npm.cmd")


def build_frontend(fe, api_url):
    d = fe["dir"]
    if not fe.get("build"):
        return d
    npm = _npm()
    if not npm:
        raise LpError("Node.js (npm) is needed to build the frontend")
    env = dict(os.environ)
    if api_url:
        for k in ("VITE_API_URL", "NEXT_PUBLIC_API_URL", "REACT_APP_API_URL", "PUBLIC_API_URL"):
            env.setdefault(k, api_url)
    if not os.path.isdir(os.path.join(d, "node_modules")):
        say("  installing frontend packages ...")
        cmd = [npm, "ci"] if os.path.exists(os.path.join(d, "package-lock.json")) else [npm, "install"]
        r = subprocess.run(cmd + ["--no-audit", "--no-fund"], cwd=d, env=env, capture_output=True, text=True)
        if r.returncode != 0:
            raise LpError("npm install failed:\n" + (r.stdout + r.stderr)[-2000:])
    say("  building frontend (%s) ..." % fe["kind"])
    r = subprocess.run([npm, "run", "build"], cwd=d, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise LpError("frontend build failed:\n" + (r.stdout + r.stderr)[-3000:])
    out = os.path.join(d, fe["out"])
    if not os.path.isdir(out):
        raise LpError("build finished but %s is missing" % out)
    return out


def pages_project(acc, name, token=None):
    try:
        return cf("GET", "/accounts/%s/pages/projects/%s" % (acc, name), token=token)
    except LpError as e:
        if "8000007" not in str(e) and "not found" not in str(e).lower():
            raise
    return cf("POST", "/accounts/%s/pages/projects" % acc, {"name": name, "production_branch": "main"}, token=token)


def deploy_frontend(fe, name, branch, api_url):
    tok = cf_token()
    acc = account_id(tok)
    out = build_frontend(fe, api_url)
    proj = pages_project(acc, name, tok)
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        raise LpError("npx (Node.js) is needed for wrangler")
    pbranch = "main" if branch in PROD else branch
    say("  uploading to your Cloudflare Pages project %s (branch %s) ..." % (name, pbranch))
    env = dict(os.environ, CLOUDFLARE_API_TOKEN=tok, CLOUDFLARE_ACCOUNT_ID=acc, WRANGLER_SEND_METRICS="false", CI="1")
    r = subprocess.run([npx, "--yes", "wrangler@4", "pages", "deploy", out, "--project-name", name, "--branch", pbranch,
                        "--commit-dirty=true"], env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise LpError("wrangler pages deploy failed:\n" + (r.stdout + r.stderr)[-3000:])
    m = re.findall(r"https://[a-z0-9.-]+\.pages\.dev", r.stdout + r.stderr)
    sub = proj.get("subdomain") or "%s.pages.dev" % name
    url = "https://" + sub if pbranch == "main" else "https://%s.%s" % (re.sub(r"[^a-z0-9-]", "-", pbranch.lower())[:28].strip("-"), sub)
    return {"project": name, "branch": pbranch, "url": url, "deployment_url": m[-1] if m else None}


# ------------------------------------------------------------------ backend -> LogicPacks Deploy
def pack_dir(d):
    buf = io.BytesIO()
    skipped_env = []
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for base, dirs, files in os.walk(d):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".")]
            for f in files:
                p = os.path.join(base, f)
                rel = os.path.relpath(p, d)
                if f == ".env" or f.startswith(".env.") and not f.endswith(".example"):
                    skipped_env.append(rel)
                    continue
                if os.path.islink(p) or f.startswith("._") or f == ".DS_Store":
                    continue
                tf.add(p, arcname=rel)
    blob = buf.getvalue()
    if len(blob) > 50 * 1024 * 1024:
        raise LpError("backend upload is %d MB (limit 50 MB); add big files to .gitignore-like skips or remove them" % (len(blob) >> 20))
    return blob, skipped_env


def deploy_backend(be, name, branch, start=None, wait=True, size=None, always_on=None):
    blob, skipped = pack_dir(be["dir"])
    if skipped:
        say("  not uploaded (secrets stay local): %s. Use `logicpacks deploy env set KEY=VALUE` (or --env-file)." % ", ".join(skipped))
    q = "?branch=%s" % urllib.parse.quote(branch) + ("&start=%s" % urllib.parse.quote(start) if start else "")
    q += ("&size=%s" % size if size else "") + ("&always_on=%s" % ("1" if always_on else "0") if always_on is not None else "")
    say("  uploading backend (%d KB) to LogicPacks Deploy ..." % (len(blob) // 1024))
    d = lpd("POST", "/v1/apps/%s/deploy%s" % (name, q), raw=blob, timeout=300)
    if not wait:
        return d
    t0, last = time.time(), None
    while time.time() - t0 < 1200:
        time.sleep(3)
        r = lpd("GET", d["poll"])
        if r["status"] != last:
            say("  backend: %s" % r["status"])
            last = r["status"]
        if r["status"] == "live":
            return {"url": r["url"], "release": r["n"], "branch": r["branch"], "runtime": r.get("runtime"), "start": r.get("start")}
        if r["status"] == "failed":
            raise LpError("backend deploy failed:\n%s" % (r.get("log") or "")[-3000:])
    raise LpError("backend deploy is still running; check `logicpacks deploy status`")


# ------------------------------------------------------------------ commands
def _out(obj, text=None):
    if OUT["json"]:
        sys.stdout.write(json.dumps(obj, indent=2, default=str) + "\n")
    elif text:
        print(text)
    return 0


def _root(a):
    return os.path.abspath(getattr(a, "path", None) or ".")


def hosting_status():
    """One line from status.logicpacks.io (never fails the command)."""
    try:
        code, d = http("GET", STATUS_URL, timeout=6)
        if code != 200 or not isinstance(d, dict):
            return None
        parts = []
        for k, m in (d.get("machines") or {}).items():
            now = m.get("now") or {}
            parts.append("%s %s%s" % (k.upper() if k != "rpi" else "RPi", "up" if now.get("up") else "DOWN",
                                       " (%s%% 7d)" % m["uptime_7d"] if m.get("uptime_7d") is not None else ""))
        return {"line": " · ".join(parts), "status": d}
    except Exception:
        return None


def first_run_notice():
    mark = os.path.join(util.home(), "deploy-notice-seen")
    if os.path.exists(mark) or OUT["json"]:
        return
    say(NOTICE)
    say(PAID_NOTE)
    try:
        os.makedirs(os.path.dirname(mark), exist_ok=True)
        open(mark, "w").write(time.strftime("%Y-%m-%d"))
    except OSError:
        pass


def cmd_deploy(a):
    root = _root(a)
    conf = load_conf(root)
    fe, be = detect(root)
    if conf.get("frontend") is False or a.backend_only:
        fe = None
    if conf.get("backend") is False or a.frontend_only:
        be = None
    if conf.get("frontend_dir") and not a.backend_only:
        fe = frontend_at(os.path.join(root, conf["frontend_dir"])) or fe
    if conf.get("backend_dir") and not a.frontend_only:
        be = backend_at(os.path.join(root, conf["backend_dir"])) or be
    if not fe and not be:
        raise LpError("nothing to deploy found: a frontend (Vite / static / Next static export) or a backend "
                      "(FastAPI / Flask / Express) in ., frontend/, web/, backend/ or api/")
    if fe and fe.get("error"):
        raise LpError(fe["error"])
    name = app_name(root, a, conf)
    branch = a.branch or git_branch(root)
    res = {"app": name, "branch": branch, "production": branch in PROD}
    say("Deploying %s (branch %s%s): %s" % (name, branch, ", production" if branch in PROD else ", preview",
        " + ".join(x for x in ("frontend " + os.path.relpath(fe["dir"], root) if fe else "", "backend " + os.path.relpath(be["dir"], root) if be else "") if x)))
    if be:
        first_run_notice()
        if a.env_file:
            _env_set_file(name, a.env_file)
        res["backend"] = deploy_backend(be, name, branch, start=a.start or conf.get("start"), size=a.size,
                                        always_on=a.always_on)
    if fe:
        res["frontend"] = deploy_frontend(fe, name, branch, (res.get("backend") or {}).get("url"))
    conf.update({"app": name})
    if fe:
        conf["frontend_dir"] = os.path.relpath(fe["dir"], root)
    if be:
        conf["backend_dir"] = os.path.relpath(be["dir"], root)
    save_conf(root, conf)
    lines = ["", "Live:"]
    if res.get("frontend"):
        lines.append("  frontend  %s   (your Cloudflare Pages)" % res["frontend"]["url"])
    if res.get("backend"):
        lines.append("  backend   %s   (LogicPacks Deploy, release %s)" % (res["backend"]["url"], res["backend"]["release"]))
    return _out(res, "\n".join(lines))


def _app_for(a):
    root = _root(a)
    return app_name(root, a, load_conf(root))


def cmd_status(a):
    name = _app_for(a)
    out = {"app": name}
    try:
        out["backend"] = lpd("GET", "/v1/apps/%s" % name)
    except LpError as e:
        out["backend"] = {"error": str(e)}
    if secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]):
        try:
            acc = account_id()
            p = cf("GET", "/accounts/%s/pages/projects/%s" % (acc, name))
            deps = cf("GET", "/accounts/%s/pages/projects/%s/deployments?per_page=5" % (acc, name)) or []
            out["frontend"] = {"url": "https://" + p["subdomain"], "domains": p.get("domains"),
                               "recent": [{"id": d["id"][:8], "branch": d["deployment_trigger"]["metadata"]["branch"],
                                           "env": d["environment"], "url": d["url"], "status": (d.get("latest_stage") or {}).get("status")} for d in deps]}
        except LpError as e:
            out["frontend"] = {"error": str(e)[:200]}
    hs = hosting_status()
    if hs:
        out["hosting"] = hs["status"]
    if OUT["json"]:
        return _out(out)
    b = out.get("backend") or {}
    print("%s" % name)
    if b.get("size"):
        print("  backend size %s (%d credits/hour while awake), %s; %d credits used this month" % (
            b["size"], b.get("credits_per_hour_awake", 1), "always-on" if b.get("always_on") else "sleeps after 10 min idle",
            b.get("credits_used_this_month", 0)))
    for d in b.get("deployments") or []:
        print("  backend  %-10s %-8s release %-3s %s" % (d["branch"], d["state"], d["release"], d["url"]))
    if b.get("domains"):
        print("  backend domains: %s" % ", ".join(b["domains"]))
    if b.get("error"):
        print("  backend: %s" % b["error"])
    if hs and b.get("deployments"):
        print("  hosting: %s  (status.logicpacks.io)" % hs["line"])
    f = out.get("frontend") or {}
    if f.get("url"):
        print("  frontend %s  domains: %s" % (f["url"], ", ".join(f.get("domains") or []) or "-"))
        for d in f.get("recent") or []:
            print("     %s %-10s %-10s %s" % (d["id"], d["branch"], d["status"], d["url"]))
    return 0


def cmd_logs(a):
    name = _app_for(a)
    d = lpd("GET", "/v1/apps/%s/logs?branch=%s&tail=%d" % (name, urllib.parse.quote(a.branch or "main"), a.tail))
    if OUT["json"]:
        return _out(d)
    sys.stdout.write(d["logs"])
    return 0


def cmd_rollback(a):
    name = _app_for(a)
    out = {}
    branch = a.branch or "main"
    if not a.frontend_only:
        try:
            out["backend"] = lpd("POST", "/v1/apps/%s/rollback?branch=%s" % (name, urllib.parse.quote(branch)),
                                 {"release": a.to} if a.to else {})
        except LpError as e:
            if a.backend_only:
                raise
            out["backend"] = {"skipped": str(e)}
    if not a.backend_only and secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]):
        acc = account_id()
        try:
            env = "production" if branch in PROD else "preview"
            deps = [d for d in cf("GET", "/accounts/%s/pages/projects/%s/deployments?env=%s&per_page=10" % (acc, name, env)) or []
                    if (d.get("latest_stage") or {}).get("status") == "success"]
            if len(deps) >= 2:
                target = deps[1]
                cf("POST", "/accounts/%s/pages/projects/%s/deployments/%s/rollback" % (acc, name, target["id"]))
                out["frontend"] = {"rolled_back_to": target["id"], "url": target["url"]}
            else:
                out["frontend"] = {"skipped": "no earlier successful frontend deployment"}
        except LpError as e:
            out["frontend"] = {"skipped": str(e)[:200]}
    lines = []
    if (out.get("backend") or {}).get("ok"):
        lines.append("backend  -> release %s  %s" % (out["backend"]["release"], out["backend"]["url"]))
    if (out.get("frontend") or {}).get("rolled_back_to"):
        lines.append("frontend -> %s" % out["frontend"]["rolled_back_to"][:8])
    for k in ("backend", "frontend"):
        if (out.get(k) or {}).get("skipped"):
            lines.append("%s: %s" % (k, out[k]["skipped"]))
    return _out(out, "\n".join(lines) or "nothing to roll back")


def cmd_delete(a):
    name = _app_for(a)
    out = {}
    if not a.yes and sys.stdin.isatty():
        what = "the %s preview of %s" % (a.branch, name) if a.branch else "ALL of %s (backend deployments, env, data, custom domains; frontend project with --frontend)" % name
        if input("Delete %s? [y/N] " % what).strip().lower() not in ("y", "yes"):
            return 1
    try:
        q = "?branch=%s" % urllib.parse.quote(a.branch) if a.branch else ""
        if not a.branch:
            _domains_cleanup(name)
        out["backend"] = lpd("DELETE", "/v1/apps/%s%s" % (name, q))
    except LpError as e:
        out["backend"] = {"skipped": str(e)}
    if a.frontend and not a.branch and secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]):
        acc = account_id()
        try:
            p = cf("GET", "/accounts/%s/pages/projects/%s" % (acc, name))
            for h in p.get("domains") or []:
                if not h.endswith(".pages.dev"):
                    _pages_domain_rm(acc, name, h)
            for d in cf("GET", "/accounts/%s/pages/projects/%s/deployments?per_page=25" % (acc, name)) or []:
                try:
                    cf("DELETE", "/accounts/%s/pages/projects/%s/deployments/%s?force=true" % (acc, name, d["id"]))
                except LpError:
                    pass
            cf("DELETE", "/accounts/%s/pages/projects/%s" % (acc, name))
            out["frontend"] = {"deleted": name}
        except LpError as e:
            out["frontend"] = {"skipped": str(e)[:200]}
    return _out(out, json.dumps(out, indent=1))


def cmd_stop_start(a):
    name = _app_for(a)
    d = lpd("POST", "/v1/apps/%s/%s?branch=%s" % (name, a.dcmd, urllib.parse.quote(a.branch or "main")))
    return _out(d, "%s: %s" % (d["branch"], d["state"]))


def _env_set_file(name, path):
    env = {}
    for line in _read(path).splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip().replace("export ", "")] = v.strip().strip('"').strip("'")
    if env:
        lpd("POST", "/v1/apps/%s/env" % name, {"set": env, "restart": False})
        say("  env: %d value(s) from %s set on the app's box" % (len(env), path))


def cmd_env(a):
    name = _app_for(a)
    if a.ecmd in ("ls", "list", None):
        d = lpd("GET", "/v1/apps/%s/env" % name)
        return _out(d, "\n".join(d["keys"]) or "(no env vars)")
    if a.ecmd == "set":
        kv = {}
        for item in a.pairs:
            if "=" not in item:
                raise LpError("use KEY=VALUE")
            k, v = item.split("=", 1)
            kv[k] = v
        if a.env_file:
            _env_set_file(name, a.env_file)
        d = lpd("POST", "/v1/apps/%s/env" % name, {"set": kv, "restart": not a.no_restart})
    else:
        d = lpd("POST", "/v1/apps/%s/env" % name, {"unset": a.pairs, "restart": not a.no_restart})
    return _out(d, "env keys: %s%s" % (", ".join(d["keys"]) or "-", ("  (restarted: %s)" % ", ".join(d["restarted"])) if d.get("restarted") else ""))


# ------------------------------------------------------------------ domains (user's own zone, user's token, on this machine)
def _zone_for(host):
    parts = host.split(".")
    for i in range(len(parts) - 1):
        z = ".".join(parts[i:])
        r = cf("GET", "/zones?name=%s" % z) or []
        if r:
            return r[0]
    return None


def _dns_upsert(zone, host, target):
    ex = cf("GET", "/zones/%s/dns_records?name=%s" % (zone["id"], host)) or []
    body = {"type": "CNAME", "name": host, "content": target, "proxied": True, "comment": "logicpacks deploy"}
    if ex:
        if ex[0]["type"] != "CNAME":
            raise LpError("%s already has a %s record; remove it first" % (host, ex[0]["type"]))
        return cf("PUT", "/zones/%s/dns_records/%s" % (zone["id"], ex[0]["id"]), body)
    return cf("POST", "/zones/%s/dns_records" % zone["id"], body)


def _dns_rm(host, only_target=None):
    z = _zone_for(host)
    if not z:
        return False
    for r in cf("GET", "/zones/%s/dns_records?name=%s" % (z["id"], host)) or []:
        if r["type"] == "CNAME" and (not only_target or only_target in r["content"]):
            cf("DELETE", "/zones/%s/dns_records/%s" % (z["id"], r["id"]))
            return True
    return False


def _pages_domain_rm(acc, name, host):
    try:
        cf("DELETE", "/accounts/%s/pages/projects/%s/domains/%s" % (acc, name, host))
    except LpError:
        pass
    _dns_rm(host, ".pages.dev")


def _tunnel_name(name, host):
    return ("lpd-%s-%s" % (name, re.sub(r"[^a-z0-9-]", "-", host)))[:60]


def cmd_domain(a):
    root = _root(a)
    name = app_name(root, a, load_conf(root))
    acc = account_id()
    host = (a.hostname or "").lower().strip(".")
    fe, be = detect(root)
    conf = load_conf(root)
    backend = a.backend or (be and not fe and not conf.get("frontend_dir"))
    if a.dcmd2 == "ls":
        out = {}
        try:
            out["frontend"] = cf("GET", "/accounts/%s/pages/projects/%s" % (acc, name)).get("domains")
        except LpError:
            pass
        try:
            out["backend"] = lpd("GET", "/v1/apps/%s" % name).get("domains")
        except LpError:
            pass
        return _out(out, json.dumps(out, indent=1))
    if not re.match(r"^([a-z0-9-]+\.)+[a-z]{2,}$", host):
        raise LpError("give a hostname like example.com or api.example.com")
    if a.dcmd2 == "add" and not backend:
        cf("POST", "/accounts/%s/pages/projects/%s/domains" % (acc, name), {"name": host})
        sub = cf("GET", "/accounts/%s/pages/projects/%s" % (acc, name))["subdomain"]
        z = _zone_for(host)
        if z:
            _dns_upsert(z, host, sub)
            msg = "%s -> %s (frontend). DNS record added in your zone %s; Cloudflare issues the certificate in a few minutes." % (host, sub, z["name"])
        else:
            msg = ("%s attached to the Pages project. Your DNS is not in this Cloudflare account: add a CNAME %s -> %s at your DNS "
                   "provider (if that DNS is on another Cloudflare account, make the record DNS only / grey cloud)." % (host, host, sub))
        return _out({"ok": True, "hostname": host, "target": sub, "dns_auto": bool(z), "kind": "frontend"}, msg)
    if a.dcmd2 == "add":
        z = _zone_for(host)
        if not z:
            raise LpError("backend custom domains need the domain's DNS in your Cloudflare account (add the zone first)")
        tn = _tunnel_name(name, host)
        ex = cf("GET", "/accounts/%s/cfd_tunnel?name=%s&is_deleted=false" % (acc, tn)) or []
        t = ex[0] if ex else cf("POST", "/accounts/%s/cfd_tunnel" % acc, {"name": tn, "config_src": "cloudflare"})
        cf("PUT", "/accounts/%s/cfd_tunnel/%s/configurations" % (acc, t["id"]),
           {"config": {"ingress": [{"hostname": host, "service": "http://localhost:8000"}, {"service": "http_status:404"}]}})
        run_token = cf("GET", "/accounts/%s/cfd_tunnel/%s/token" % (acc, t["id"]))
        _dns_upsert(z, host, "%s.cfargotunnel.com" % t["id"])
        try:
            d = lpd("POST", "/v1/apps/%s/domains" % name, {"hostname": host, "tunnel_token": run_token})
        except LpError:
            _tunnel_rm(acc, name, host)   # undo: no dangling tunnel or DNS record in the user's account
            raise
        return _out({"ok": True, "hostname": host, "kind": "backend", "tunnel": tn, "attached": d.get("attached")},
                    "%s -> your backend, through tunnel %s in YOUR Cloudflare account (only its run token went to the app's box)." % (host, tn))
    # rm
    if backend:
        try:
            lpd("DELETE", "/v1/apps/%s/domains/%s" % (name, host))
        except LpError:
            pass
        _tunnel_rm(acc, name, host)
    else:
        _pages_domain_rm(acc, name, host)
    return _out({"ok": True, "removed": host}, "removed %s" % host)


def _tunnel_rm(acc, name, host):
    tn = _tunnel_name(name, host)
    _dns_rm(host, "cfargotunnel.com")
    for t in cf("GET", "/accounts/%s/cfd_tunnel?name=%s&is_deleted=false" % (acc, tn)) or []:
        try:
            cf("DELETE", "/accounts/%s/cfd_tunnel/%s/connections" % (acc, t["id"]))
        except LpError:
            pass
        for _ in range(5):
            try:
                cf("DELETE", "/accounts/%s/cfd_tunnel/%s" % (acc, t["id"]))
                break
            except LpError:
                time.sleep(3)


def _domains_cleanup(name):
    """Before deleting an app: remove its backend custom domains (tunnels + DNS in the user's account)."""
    try:
        doms = lpd("GET", "/v1/apps/%s" % name).get("domains") or []
    except LpError:
        return
    if doms and secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]):
        acc = account_id()
        for h in doms:
            _tunnel_rm(acc, name, h)


# ------------------------------------------------------------------ CI
WORKFLOW = """# LogicPacks Deploy: main -> production, every other branch -> a preview; deleting a branch removes its preview.
# Secrets (set once): LOGICPACKS_DEPLOY_TOKEN (scoped to this app), CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID.
name: logicpacks-deploy
on:
  push:
    branches: ["**"]
  delete:
concurrency:
  group: logicpacks-deploy-${{ github.event.ref || github.ref_name }}
  cancel-in-progress: true
jobs:
  deploy:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - uses: actions/setup-node@v4
        with: { node-version: "22" }
      - run: pip install "%(pip)s"
      - run: logicpacks deploy --app %(app)s --branch "${{ github.ref_name }}"
        env:
          LPD_TOKEN: ${{ secrets.LOGICPACKS_DEPLOY_TOKEN }}
          CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}
          CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}
          LP_MASTER_BACKEND: file
  cleanup-preview:
    if: github.event_name == 'delete' && github.event.ref_type == 'branch'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install "%(pip)s"
      - run: logicpacks deploy delete --app %(app)s --branch "${{ github.event.ref }}" --yes || true
        env:
          LPD_TOKEN: ${{ secrets.LOGICPACKS_DEPLOY_TOKEN }}
          LP_MASTER_BACKEND: file
"""


def cmd_ci(a):
    root = _root(a)
    name = app_name(root, a, load_conf(root))
    fe, be = detect(root)
    pip = a.pip or "logicpacks>=1.0.22"
    p = os.path.join(root, ".github", "workflows", "logicpacks-deploy.yml")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(WORKFLOW % {"app": name, "pip": pip})
    secrets_ = []   # (name, value or None when printed only)
    if be:
        tok = lpd("POST", "/v1/apps/%s/tokens" % name)["token"]
        secrets_.append(("LOGICPACKS_DEPLOY_TOKEN", tok, "--body '%s'" % tok))
    if fe:
        acc = account_id()
        secrets_.append(("CLOUDFLARE_ACCOUNT_ID", acc, "--body %s" % acc))
        secrets_.append(("CLOUDFLARE_API_TOKEN", cf_token() if a.set_secrets else None,
                         "  # paste your Cloudflare token when asked (or re-run with --set-secrets: sent from your local vault by gh)"))
    repo_flag = ["--repo", a.repo] if a.repo else []
    out_cmds = ["gh secret set %s%s %s" % (n, (" --repo " + a.repo) if a.repo else "", how) for n, _, how in secrets_]
    lines = ["wrote %s" % os.path.relpath(p, root), ""]
    if a.set_secrets:
        if not shutil.which("gh"):
            raise LpError("GitHub CLI (gh) is needed for --set-secrets")
        for n, v, _ in secrets_:
            r = subprocess.run(["gh", "secret", "set", n] + repo_flag, input=v, cwd=root, capture_output=True, text=True)
            if r.returncode != 0:
                raise LpError("gh secret set %s failed: %s" % (n, r.stderr[-500:]))
        lines.append("Repo secrets set with your gh login: %s" % ", ".join(n for n, _, _ in secrets_))
    else:
        lines += ["Set the repo secrets once (GitHub CLI, from this folder):"] + ["  " + c for c in out_cmds]
    lines += ["", "Then commit .github/workflows/logicpacks-deploy.yml and push: main -> production, other branches -> previews,",
              "a deleted branch removes its backend preview."]
    return _out({"workflow": p, "commands": out_cmds, "secrets_set": bool(a.set_secrets)}, "\n".join(lines))


def cmd_whoami(a):
    d = lpd("GET", "/v1/me")
    d["cloudflare"] = "token in local vault" if secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]) else "not set"
    return _out(d, json.dumps(d, indent=1))


# ------------------------------------------------------------------ parser
def run(a):
    OUT["json"] = bool(getattr(a, "json", False))
    fn = {"login": cmd_login, "status": cmd_status, "logs": cmd_logs, "rollback": cmd_rollback, "delete": cmd_delete,
          "stop": cmd_stop_start, "start": cmd_stop_start, "env": cmd_env, "domain": cmd_domain, "ci": cmd_ci,
          "whoami": cmd_whoami, "waitlist": cmd_waitlist, "plan": cmd_plan, "credits": cmd_credits,
          "settings": cmd_settings, "stats": cmd_stats}.get(a.dcmd, cmd_deploy)
    return fn(a)


def add_parsers(sub):
    x = sub.add_parser("deploy", help="deploy this repo: frontend to YOUR Cloudflare Pages, backend to LogicPacks Deploy "
                                      "(early access, limited regions); previews per branch, env, domains, logs, rollback, CI",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--app", help="app name (default: folder name, then .logicpacks/deploy.json)")
    common.add_argument("--json", action="store_true")
    x.add_argument("--app")
    x.add_argument("--json", action="store_true")
    x.add_argument("--branch", help="default: current git branch (main/master = production)")
    x.add_argument("--frontend-only", action="store_true")
    x.add_argument("--backend-only", action="store_true")
    x.add_argument("--start", help="backend start command (default: detected; must listen on $PORT)")
    x.add_argument("--env-file", help="send these KEY=VALUE lines as the app's env (e.g. .env) before deploying")
    x.add_argument("--path", default=".", help="repo folder (default: .)")
    _sizes(x)
    x.set_defaults(fn=run, dcmd=None)
    s = x.add_subparsers(dest="dcmd")
    y = s.add_parser("login", parents=[common], help="login (LogicPacks account: link + code; backends, GPU, packs) | login cloudflare (token link)")
    y.add_argument("provider", nargs="?", default="logicpacks", choices=["cloudflare", "logicpacks"])
    y.add_argument("--code", help="the one-time code from the sign-in page")
    y.add_argument("--token-stdin", action="store_true", help="read the Cloudflare token from stdin")
    y.add_argument("--from-clipboard", action="store_true", help="read the Cloudflare token from the clipboard (never printed)")
    y.add_argument("--link-only", action="store_true", help="print the token link and exit")
    y.add_argument("--email")
    y.add_argument("--handle")
    y.add_argument("--accept-terms", action="store_true")
    for n, h in (("status", "frontend + backend deployments and URLs"), ("logs", "backend logs"),
                 ("rollback", "previous release (backend) and previous Pages deployment (frontend)"),
                 ("delete", "delete a preview (--branch) or the whole app"), ("stop", "kill switch: stop a backend"),
                 ("start", "start a stopped backend"), ("whoami", "your LogicPacks Deploy account and credits")):
        y = s.add_parser(n, parents=[common], help=h)
        y.add_argument("--branch")
        y.add_argument("--path", default=".")
        if n == "logs":
            y.add_argument("--tail", type=int, default=200)
        if n == "rollback":
            y.add_argument("--to", type=int, help="backend release number")
            y.add_argument("--frontend-only", action="store_true")
            y.add_argument("--backend-only", action="store_true")
        if n == "delete":
            y.add_argument("--yes", action="store_true")
            y.add_argument("--frontend", action="store_true", help="also delete the Pages project in your Cloudflare account")
    y = s.add_parser("env", parents=[common], help="env set KEY=VALUE ... | env unset KEY ... | env ls (runtime secrets on the app's box)")
    y.add_argument("ecmd", choices=["set", "unset", "ls", "list"])
    y.add_argument("pairs", nargs="*")
    y.add_argument("--env-file")
    y.add_argument("--no-restart", action="store_true")
    y.add_argument("--path", default=".")
    y = s.add_parser("domain", parents=[common], help="domain add|rm|ls <host>: DNS in your Cloudflare zone via your token")
    y.add_argument("dcmd2", choices=["add", "rm", "ls"])
    y.add_argument("hostname", nargs="?")
    y.add_argument("--backend", action="store_true", help="point the domain at the backend (default: frontend when there is one)")
    y.add_argument("--path", default=".")
    y = s.add_parser("ci", parents=[common], help="write a GitHub Action (main -> production, branches -> previews) + secrets commands")
    y.add_argument("--path", default=".")
    y.add_argument("--repo", help="owner/name for gh secret set (default: this checkout)")
    y.add_argument("--set-secrets", action="store_true", help="run the gh secret set commands now (your gh login)")
    y.add_argument("--pip", help=argparse.SUPPRESS)
    y = s.add_parser("waitlist", parents=[common], help="not open in your region yet: join the waitlist; --paid: the paid-tier waitlist (email stored only)")
    y.add_argument("--email", required=True)
    y.add_argument("--paid", action="store_true", help="paid tier on global servers (priority, higher uptime): waitlist only, no payment")
    y = s.add_parser("plan", parents=[common], help="ask for student credits (confirmed by hand; no payment here)")
    y.add_argument("plan", choices=["student"])
    y = s.add_parser("credits", parents=[common], help="compute credits: balance, burn rate, projected run-out; --apply N for a grant")
    y.add_argument("--apply", type=int, metavar="N", help="apply for a grant of N credits (reviewed by hand)")
    y.add_argument("--reason", help="what you are building and why you need the credits")
    y = s.add_parser("stats", parents=[common], help="backend calls per day, status codes, p50/p95 latency, top paths, awake minutes, credits")
    y.add_argument("name", nargs="?", help="app name (default: this repo's app)")
    g = y.add_mutually_exclusive_group()
    g.add_argument("--week", action="store_true", help="last 7 days (default)")
    g.add_argument("--month", action="store_true", help="last 30 days")
    g.add_argument("--days", type=int, help=argparse.SUPPRESS)
    y.add_argument("--path", default=".")
    y = s.add_parser("settings", parents=[common], help="backend size (small|medium|large) and always-on")
    y.add_argument("--path", default=".")
    _sizes(y)
    for sp in s.choices.values():
        sp.set_defaults(fn=run)


def _sizes(p):
    p.add_argument("--size", choices=["small", "medium", "large"],
                   help="backend size: small 0.25 vCPU/256 MB = 1 credit/hour awake, medium 2/h, large 4/h")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--always-on", dest="always_on", action="store_true", default=None,
                   help="never sleep (burns credits all the time)")
    g.add_argument("--sleep-when-idle", dest="always_on", action="store_false", help="sleep after 10 min idle (default)")


# ------------------------------------------------------------------ MCP
_S = {"type": "string"}
_B = {"type": "boolean"}
_ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
MCP_TOOLS = [
    {"name": "deploy", "annotations": dict(_ACT, title="Deploy"),
     "description": "Deploy the repo at `path`: frontend (Vite/static/Next static export) to the USER'S OWN Cloudflare Pages, backend "
                    "(FastAPI/Flask/Express) to LogicPacks Deploy (early access, limited regions). main/master = production, other "
                    "branches = preview URLs. Needs deploy_login_link first (Cloudflare token stays on this machine) and, for "
                    "backends, a LogicPacks Deploy account (deploy_signup). Returns the URLs.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "frontend_only": _B, "backend_only": _B,
                                                      "start": _S, "env_file": _S,
                                                      "size": {"type": "string", "enum": ["small", "medium", "large"]},
                                                      "always_on": _B}}},
    {"name": "deploy_login_link", "annotations": dict(_ACT, title="Cloudflare token link"),
     "description": "Get the pre-filled Cloudflare API token link (Pages, DNS, Tunnel edit). Show it to the user; when they say they "
                    "copied the token call again with from_clipboard=true: it is read from the clipboard into the local vault and "
                    "never printed or sent to LogicPacks.",
     "inputSchema": {"type": "object", "properties": {"from_clipboard": _B}}},
    {"name": "deploy_signin", "annotations": dict(_ACT, title="Sign in to LogicPacks"),
     "description": "Sign the user in to their LogicPacks account (backends on LogicPacks compute, GPU, pushing packs). Call with no "
                    "code: it returns a link; show it to the user, they sign in or sign up there and get a one-time code. Call "
                    "again with code=<that code>. In a LogicPacks machine the link opens as the machine's own account.",
     "inputSchema": {"type": "object", "properties": {"code": _S}}},
    {"name": "deploy_signup", "annotations": dict(_ACT, title="LogicPacks Deploy account"),
     "description": "Create/sign in a LogicPacks Deploy account for backends (limited regions; elsewhere use waitlist=true). "
                    "Ask the user for their email and that they accept https://logicpacks.io/deploy/terms first.",
     "inputSchema": {"type": "object", "required": ["email"], "properties": {"email": _S, "handle": _S, "accept_terms": _B, "waitlist": _B}}},
    {"name": "deploy_status", "annotations": dict(_ACT, readOnlyHint=True, title="Deploy status"),
     "description": "Deployments, URLs, releases, domains and env var names of the app at `path`.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S}}},
    {"name": "deploy_logs", "annotations": dict(_ACT, readOnlyHint=True, title="Deploy logs"),
     "description": "Backend logs (stdout/stderr) for a branch (default main).",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "tail": {"type": "integer"}}}},
    {"name": "deploy_rollback", "annotations": dict(_ACT, title="Roll back"),
     "description": "Roll back to the previous good release (backend) and previous Pages deployment (frontend).",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "to": {"type": "integer"}}}},
    {"name": "deploy_delete", "annotations": dict(_ACT, destructiveHint=True, title="Delete deployment"),
     "description": "Delete a preview (branch) or the whole app (backend; frontend=true also deletes the Pages project). Ask first.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "frontend": _B}}},
    {"name": "deploy_env_set", "annotations": dict(_ACT, title="Set env"),
     "description": "Set (or unset) the backend's runtime env vars on its box; restarts it. Values are the app's runtime secrets "
                    "and live on the app's box. Prefer env_file (e.g. .env) so values do not pass through the chat.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "set": {"type": "object"}, "unset": {"type": "array", "items": _S},
                                                      "env_file": _S}}},
    {"name": "deploy_domain", "annotations": dict(_ACT, title="Custom domain"),
     "description": "add|rm|ls a custom domain: DNS records in the user's own Cloudflare zone with their local token. backend=true "
                    "points it at the backend (tunnel in the user's account).",
     "inputSchema": {"type": "object", "required": ["action"], "properties": {"action": {"type": "string", "enum": ["add", "rm", "ls"]},
                                                                             "hostname": _S, "backend": _B, "path": _S, "app": _S}}},
    {"name": "deploy_credits", "annotations": dict(_ACT, readOnlyHint=True, title="Compute credits"),
     "description": "Compute credits for LogicPacks Deploy backends: balance, burn per hour now and for always-on apps, projected "
                    "run-out, use per app this month, reset date. 1 credit = 1 app-hour at the smallest size, metered while awake; "
                    "sleeping is free. No buying: to ask for more pass apply=N with a reason (reviewed by hand).",
     "inputSchema": {"type": "object", "properties": {"apply": {"type": "integer"}, "reason": _S}}},
    {"name": "deploy_stats", "annotations": dict(_ACT, readOnlyHint=True, title="Backend analytics"),
     "description": "How many backend calls an app got: requests per day, 2xx/3xx/4xx/5xx, p50/p95 latency, top 10 paths "
                    "(templated, no query strings), awake minutes and credits burned, for the last week (default) or month. "
                    "Owner only; aggregate counts, no visitor data.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "period": {"type": "string", "enum": ["week", "month"]}}}},
    {"name": "deploy_ci", "annotations": dict(_ACT, title="CI/CD"),
     "description": "Write .github/workflows/logicpacks-deploy.yml (main -> production, branches -> previews, deleted branch -> "
                    "preview removed) and return the exact `gh secret set` commands (set_secrets=true runs them with the user's gh).",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "set_secrets": _B}}},
]


def mcp_handlers(M):
    def base(a, *args):
        out = list(args)
        if a.get("app"):
            out += ["--app", a["app"]]
        return out

    def cwd(a):
        return os.path.abspath(a.get("path") or ".")

    def dep(a):
        args = ["deploy"] + base(a) + (["--branch", a["branch"]] if a.get("branch") else [])
        args += [f for f, k in (("--frontend-only", "frontend_only"), ("--backend-only", "backend_only")) if a.get(k)]
        if a.get("start"):
            args += ["--start", a["start"]]
        if a.get("env_file"):
            args += ["--env-file", a["env_file"]]
        if a.get("size"):
            args += ["--size", a["size"]]
        if a.get("always_on") is not None:
            args += ["--always-on" if a["always_on"] else "--sleep-when-idle"]
        return M._json(args, cwd=cwd(a), timeout=1800)

    def stats(a):
        return M._json(["deploy", "stats"] + base(a) + (["--month"] if a.get("period") == "month" else []), cwd=cwd(a))

    def cr(a):
        return M._json(["deploy", "credits"] + (["--apply", str(a["apply"]), "--reason", a.get("reason") or ""] if a.get("apply") else []))

    def link(a):
        return M._json(["deploy", "login", "cloudflare"] + (["--from-clipboard"] if a.get("from_clipboard") else ["--link-only"]))

    def signup(a):
        if a.get("waitlist"):
            return M._json(["deploy", "waitlist", "--email", a["email"]])
        return M._json(["deploy", "login", "logicpacks", "--email", a["email"]] + (["--handle", a["handle"]] if a.get("handle") else [])
                       + (["--accept-terms"] if a.get("accept_terms") else []))

    def signin(a):
        return M._json(["deploy", "login", "logicpacks"] + (["--code", a["code"]] if a.get("code") else []))

    def st(a):
        return M._json(["deploy", "status"] + base(a), cwd=cwd(a))

    def logs(a):
        return M._json(["deploy", "logs"] + base(a) + ["--branch", a.get("branch") or "main", "--tail", str(a.get("tail") or 200)], cwd=cwd(a))

    def rb(a):
        return M._json(["deploy", "rollback"] + base(a) + (["--branch", a["branch"]] if a.get("branch") else []) +
                       (["--to", str(a["to"])] if a.get("to") else []), cwd=cwd(a))

    def dl(a):
        return M._json(["deploy", "delete", "--yes"] + base(a) + (["--branch", a["branch"]] if a.get("branch") else []) +
                       (["--frontend"] if a.get("frontend") else []), cwd=cwd(a))

    def env(a):
        out = {}
        if a.get("set") or a.get("env_file"):
            out = M._json(["deploy", "env", "set"] + base(a) + ["%s=%s" % kv for kv in (a.get("set") or {}).items()] +
                          (["--env-file", a["env_file"]] if a.get("env_file") else []), cwd=cwd(a))
        if a.get("unset"):
            out = M._json(["deploy", "env", "unset"] + base(a) + list(a["unset"]), cwd=cwd(a))
        return out or M._json(["deploy", "env", "ls"] + base(a), cwd=cwd(a))

    def dom(a):
        return M._json(["deploy", "domain", a["action"]] + ([a["hostname"]] if a.get("hostname") else []) + base(a) +
                       (["--backend"] if a.get("backend") else []), cwd=cwd(a))

    def ci(a):
        return M._json(["deploy", "ci"] + base(a) + (["--set-secrets"] if a.get("set_secrets") else []), cwd=cwd(a))
    return {"deploy": dep, "deploy_login_link": link, "deploy_signup": signup, "deploy_signin": signin, "deploy_status": st, "deploy_logs": logs,
            "deploy_rollback": rb, "deploy_delete": dl, "deploy_env_set": env, "deploy_domain": dom, "deploy_ci": ci,
            "deploy_credits": cr, "deploy_stats": stats}
