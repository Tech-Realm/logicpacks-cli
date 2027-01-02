"""lp deploy: your frontend and backend on LogicPacks, one URL per app (<app>-<you>.<apps domain>), previews per branch.

Two steps: `lp login` (browser; this computer gets its own LogicPacks key) and `lp deploy`. Inside a LogicPacks workspace
only the second. The frontend's build output is hosted by LogicPacks behind Cloudflare's cache (versioned, instant
rollback); the backend runs on LogicPacks Deploy behind the same host. No Cloudflare account or token is needed.
Bring your own Cloudflare Pages instead with --cloudflare (then your token stays on this computer, as before).

  lp login                                  sign in in the browser (CI: the LOGICPACKS_API_KEY secret)
  logicpacks deploy [--path P]              detect frontend / backend / both, deploy, print the URL
  logicpacks deploy --cloudflare            frontend to YOUR Cloudflare Pages (logicpacks deploy login cloudflare first)
                                            (a Worker folder, wrangler.toml with main or a worker.js, to YOUR Cloudflare Workers)
  logicpacks deploy ls                      all your apps: URL, state, size, last deploy, how many of your app slots are used
  logicpacks deploy status | logs | rollback | delete | stop | start
  logicpacks deploy env set KEY=VALUE ... | env unset KEY | env ls
  logicpacks deploy domain add example.com [--backend] | domain rm | domain ls
  logicpacks deploy ci                      GitHub Action: main -> production, other branches -> previews
  logicpacks deploy credits [--apply N --reason "..."]   compute credits: balance, burn rate, run-out; apply for a grant
  logicpacks deploy settings --size small|medium|large [--always-on|--sleep-when-idle]
  logicpacks deploy stats [app] [--week|--month]   backend calls per day, status codes, latency, top paths, credits

Backends run on compute credits: 1 credit = 1 app-hour at the smallest size, metered per minute while awake; sleeping is
free; always-on never sleeps. Credits come with a plan, a grant or a credits code, or pay as you go:
https://logicpacks.io/access (`logicpacks deploy credits` shows yours).

Build and upload steps (npm install / build, wrangler pages deploy, wrangler deploy for Workers; also lpc deploy) each run in
their own process group with a time limit: LP_WRANGLER_TIMEOUT (default 900 s) for wrangler, LP_DEPLOY_STEP_TIMEOUT (default
1800 s) for the rest; 0 = no limit. On the limit, Ctrl-C, SIGTERM or SIGHUP the step and everything it started are ended.
Exit codes of a step that does not finish (STEP_REASONS; the same numbers as lpc's table in lp/lpc/out.py):
  1    failed       the step ran and failed (its output is in the error)
  9    missing      wrangler / Node.js / npm cannot be started on this computer
  11   timeout      over the time limit; stopped with everything it started (the message says "reason: timeout")
  130  interrupted  Ctrl-C
  143  terminated   SIGTERM (SIGHUP: 129); the step and everything it started were ended first
The message of an interrupted or terminated step says so ("reason: interrupted" / "reason: terminated"); with lpc --json
error.code is "interrupted" / "terminated".
"""
import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse

from . import __version__, net, util

from .util import LpError

API = os.environ.get("LPD_API") or "https://deploy.logicpacks.io"
CF = os.environ.get("LP_CF_API") or os.environ.get("LPC_CF_API") or "https://api.cloudflare.com/client/v4"   # LP_CF_API: tests point it at a fake
CF_KEY = "LPD_CLOUDFLARE_TOKEN"
LPD_KEY = "LPD_TOKEN"
CONF = os.path.join(".logicpacks", "deploy.json")
PROD = ("main", "master", "production")
UA = "logicpacks-deploy/" + __version__      # our server takes a name without a version for an old command
PERMS = [{"key": "page", "type": "edit"}, {"key": "dns", "type": "edit"}, {"key": "zone", "type": "read"},
         {"key": "argotunnel", "type": "edit"}, {"key": "account_settings", "type": "read"},
         {"key": "user_details", "type": "read"}, {"key": "memberships", "type": "read"}]
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".pytest_cache", ".mypy_cache", ".next",
             ".logicpacks", ".wrangler", ".idea", ".vscode", ".DS_Store"}
OUT = {"json": False, "log": None}   # log: a function that also gets every progress line (the Python SDK shows them in a notebook)
STATUS_URL = os.environ.get("LP_STATUS_URL") or "https://status.logicpacks.io/api.json"
NOTICE = "Your data is snapshotted; apps fall back to a cached copy. Status: https://status.logicpacks.io"
PAID_NOTE = "Paid tier on global servers with priority and higher uptime: join the waitlist with `logicpacks deploy waitlist --paid --email you@x.com`."


def say(*a):
    if OUT.get("log"):
        OUT["log"](" ".join(str(x) for x in a))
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
    import secrets
    from . import scan
    v = _vault()
    m = {"placeholder": (v.meta().get(name) or {}).get("placeholder") or "lp_sealed_" + secrets.token_hex(10),
         "hint": scan.mask(value), "provider": "cloudflare" if "cloudflare" in host else "logicpacks-deploy",
         "hosts": [host], "packs": [], "rate": 0, "created": util.now()}
    v.put(name, value, m)


_CFS = {}   # this run's Cloudflare credentials: "token" (vault / env) or "oauth" (the user's wrangler login) + account


def cf_token(login=True):
    """The user's Cloudflare credentials: an API token from the local vault/env (older flow), else their own wrangler
    sign-in (lp cloudflare login). login=True starts the sign-in (prints the link for the user) when neither exists."""
    t = secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"])
    if t:
        _CFS["src"] = "token"
        return t
    if not _CFS.get("oauth"):
        from . import cflogin
        st = None
        if not login:   # the account from lp cloudflare's cached status (files); wrangler only when it is not known yet
            st = cflogin.status()
            if st.get("state") != "connected" or not st.get("account"):
                st = None
        st = st or (cflogin.ensure(cflogin.Out(OUT["json"])) if login else cflogin.whoami())
        if st["state"] != "connected":
            raise LpError("not signed in to Cloudflare: run `lp cloudflare login` (a link and a code, no token to make)")
        _CFS.update(oauth=cflogin.token(), account=st["account"])
    _CFS["src"] = "oauth"
    return _CFS["oauth"]


def cf_connected():
    """True when Cloudflare calls can run without asking the user (vault token, or a wrangler sign-in here)."""
    if secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]) or _CFS.get("oauth"):
        return True
    try:
        from . import cflogin
        return cflogin.status().get("state") == "connected"   # files only; was `wrangler whoami` (1-10 s) on every call
    except LpError:
        return False


def workspace_token(old):
    """Inside a LogicPacks workspace: its token as it is now, when this program started with one that was replaced since (someone
    lost access). Only for a token that came from the workspace itself, never for a person's or a CI's own one."""
    if not os.environ.get("LP_MACHINE") or os.environ.get("LPD_TOKEN") != old:
        return None
    try:
        with open(os.path.join(os.environ.get("LPM_RUN", "/lpm-run"), "env")) as f:
            m = re.search(r"^export LPD_TOKEN=(\S+)$", f.read(), re.M)
    except OSError:
        return None
    return m.group(1) if m and m.group(1) != old else None


def lpd_token():
    """A deploy token (LogicPacks machines, older sign-ins, app-scoped CI tokens) or this computer's LogicPacks key (lp login)."""
    t = secret(LPD_KEY, ["LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"]) or secret("LOGICPACKS_API_KEY", ["LOGICPACKS_API_KEY"])
    if not t:
        raise LpError("not signed in to LogicPacks on this computer: run `lp login` (opens the browser). "
                      "CI: set the LOGICPACKS_API_KEY secret (a key from logicpacks.io/access?tab=keys)")
    return t


# lpc-posix-ok: hosted-workspace env file, read under try/except OSError (absent on laptops)
def signin_kind(path="/etc/lpm/env"):
    """Which sign-in lpd_token() picks here, in the same order and without its value. kind: workspace (the workspace's own), token (a deploy
    sign-in of an account), key (a LogicPacks key) or None. Only for showing: what a sign-in may do is decided by the server."""
    def stored(name):
        try:
            return bool(_vault().get(name))
        except Exception:
            return False
    here = bool(os.environ.get("LP_MACHINE"))
    if here and stored(LPD_KEY):
        return {"kind": "token", "from": "vault " + LPD_KEY}
    for e in ("LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"):
        if os.environ.get(e):
            own = None
            try:
                with open(path) as f:
                    for line in f:
                        k, _, v = line.strip().replace("export ", "", 1).partition("=")
                        if k == "LPD_TOKEN":
                            own = v.strip().strip("'\"")
            except OSError:
                pass
            return {"kind": "workspace" if own and own == os.environ[e] else "token", "from": "env " + e}
    if stored(LPD_KEY):
        return {"kind": "token", "from": "vault " + LPD_KEY}
    if os.environ.get("LOGICPACKS_API_KEY"):
        return {"kind": "key", "from": "env LOGICPACKS_API_KEY"}
    return {"kind": "key", "from": "vault LOGICPACKS_API_KEY"} if stored("LOGICPACKS_API_KEY") else {"kind": None, "from": None}


# ------------------------------------------------------------------ http
def http(method, url, body=None, headers=None, raw=None, timeout=60):
    import urllib.request
    from http.client import HTTPException
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with net.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(txt) if txt.strip().startswith(("{", "[")) else {"text": txt})
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(txt)
        except ValueError:
            return e.code, {"error": txt[:300] or str(e)}
    except urllib.error.URLError as e:
        if raw is not None and _cut(e.reason):
            raise LpError(util.CUT)
        raise LpError("cannot reach %s: %s" % (url.split("/")[2], e.reason))
    except (OSError, HTTPException) as e:   # the answer broke off
        raise LpError(util.CUT if raw is not None else "cannot read the answer of %s: %s" % (url.split("/")[2], e))


def _cut(reason):
    """An upload that had begun and broke off (a server restart, the network), not a server that cannot be reached."""
    import ssl
    return isinstance(reason, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ssl.SSLEOFError))


def cf(method, path, body=None, token=None):
    code, d = http(method, CF + path, body, {"Authorization": "Bearer " + (token or cf_token())})
    if not d.get("success", code < 300):
        msg = "; ".join("%s %s" % (e.get("code"), e.get("message")) for e in d.get("errors") or []) or str(d)[:300]
        e = LpError("Cloudflare %s %s: %s" % (method, path.split("?")[0], msg))
        e.http = code
        raise e
    return d.get("result")


def lpd(method, path, body=None, raw=None, token=None, timeout=120, auth=True):
    if method != "GET":
        util.uncache("me-")   # credits / apps may change: the next whoami reads them fresh
    h = {"Authorization": "Bearer " + (token or lpd_token())} if auth else {}
    if raw is not None:
        h["Content-Type"] = "application/gzip"
    code, d = http(method, API + path, body, h, raw=raw, timeout=timeout)
    if code == 401 and auth and not token:      # refused before anything was done: this workspace may have a new token by now
        new = workspace_token(h["Authorization"][7:])
        if new:
            os.environ["LPD_TOKEN"] = new
            code, d = http(method, API + path, body, dict(h, Authorization="Bearer " + new), raw=raw, timeout=timeout)
    if code >= 300:
        why = d.get("error") or d
        if d.get("error") == "origin_offline":   # our servers are restarting
            why = offline_text(d)
        elif code == 401 and auth:
            why = refused_text(why, token)
        e = LpError(str(why) if d.get("kind") in ("launcher_only", "needs_yes") else "%s: %s" % (_service(path), why), code=2)      # these are written for the person
        e.http, e.kind, e.said, e.body = code, d.get("kind"), str(why), d if isinstance(d, dict) else {}
        raise e
    return d


def _service(path):
    """The name an error of the server starts with: GPUs and Deploy share the server, not the words (r2-gpu-cli-small-inconsistencies)."""
    return "LogicPacks GPU" if str(path).startswith("/v1/gpu") else "LogicPacks Deploy"


def offline_text(d):
    """origin_offline, said for a person: the server's own sentence when it sends one, never the bare code (r5-gpu-origin-offline-raw-code)."""
    d = d if isinstance(d, dict) else {}
    if d.get("message"):
        return "%s. Run the same command again." % str(d["message"]).rstrip(".")
    s = d.get("retry_after")
    when = "in about %d s" % s if isinstance(s, int) and not isinstance(s, bool) and 0 < s < 3600 else "in about a minute"
    return "LogicPacks is being updated, back %s. Run the same command again. Status: https://status.logicpacks.io" % when


def refused_text(why, token=None):
    """A 401: the sign-in on this computer was refused (signed out, revoked, a typo in the env). One way back, the same for lp deploy and
    lp gpu; never the server's older "deploy login ... a backend is still being built" (r4-gpu-bad-token-deploy-message,
    r2-signin-whoami-revoked-key-exit-0)."""
    said = str(why or "").strip()
    if not said or said.startswith("missing or unknown deploy token") or said == "not allowed":
        said = "this sign-in is not known (signed out, switched off, or mistyped)."
    if os.environ.get("LP_MACHINE") and not token:
        return "%s In a LogicPacks workspace: open a new terminal and run it again." % said
    try:
        src = signin_kind().get("from") or ""
    except Exception:
        src = ""
    if src.startswith("env "):
        return "%s It comes from %s: set a working key there (logicpacks.io/access?tab=keys), or unset it and run `logicpacks login`." % (said, src[4:])
    return "%s Sign in again: `logicpacks login` (opens the browser)." % said


def me(timeout=120):
    """GET /v1/me for this computer's key, reused for util.ME_TTL seconds (lp whoami, lp deploy whoami)."""
    import hashlib
    tok = lpd_token()
    return util.cached("me-" + hashlib.sha256(tok.encode()).hexdigest()[:16], util.ME_TTL,
                       lambda: lpd("GET", "/v1/me", timeout=timeout))


def account_id(token=None):
    if os.environ.get("CLOUDFLARE_ACCOUNT_ID"):
        return os.environ["CLOUDFLARE_ACCOUNT_ID"]
    if token is None:
        token = cf_token()
    if _CFS.get("src") == "oauth":
        return _CFS["account"]["id"]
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
    import webbrowser, getpass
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
        # A handle that is already on the registry belongs to another computer of this person (or someone else): signing up again
        # was refused with a 409 and left a pending device request at every code login (r2-deploy-login-registry-409-device-request).
        from . import client
        free = client.Registry(timeout=10).get("/v1/handles/check", params={"handle": h}).get("available")
    except Exception:
        free = None
    if free is not True:
        return ("pack registry: not signed in on this computer%s. To push packs from here: `lp login --handle %s` (on another computer of "
                "yours, approve it with `lp device approve`)" % (" (@%s is registered already)" % h if free is False else "", h))
    try:
        import contextlib
        from . import keycmds
        with contextlib.redirect_stdout(io.StringIO()):
            keycmds.login(argparse.Namespace(registry=None, handle=h))
        return "pack registry: @%s" % h
    except Exception as e:
        why = " ".join(str(e).split())             # whole: a cut-off text dropped the command it named (r5-deploy-cli-text-parser-nits a)
        return "pack registry: not signed in (%s); run `lp login --handle <name>` to push packs" % (why[:400] + ("..." if len(why) > 400 else ""))


def redeem_code(code):
    d = lpd("POST", "/v1/machines/connect-redeem", {"code": code}, auth=False)
    store_secret(LPD_KEY, d.pop("token"), API.split("/")[2])
    d["stored"] = LPD_KEY + " (local vault)"
    d["packs"] = _registry_login(d["handle"])
    return _out(d, "Signed in as @%s (%s): %s compute credits. Backends: `logicpacks deploy --backend-only`. GPU: `lp gpu`. %s." % (
        d["handle"], d.get("tier"), d.get("credits", "?"), d["packs"][0].upper() + d["packs"][1:]))


def login_link(a):
    import webbrowser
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


def _login_in_workspace(a):
    """A workspace has its own key. A code or a sign-up here would put a whole account into it, for everyone who has a shell there."""
    who = os.environ.get("LP_HANDLE") or "you"
    if getattr(a, "code", None) or a.email:
        raise LpError("this workspace is already signed in as @%s with its own key. A full sign-in doesn't belong in a workspace: use your own "
                      "computer, or https://logicpacks.io/m" % who, code=2)
    if who.startswith("guest-"):       # signing up in that browser keeps the workspace; nothing has to come back here
        return _out({"ok": True, "machine": os.environ.get("LP_MACHINE"), "handle": who, "link": "https://logicpacks.io/m"},
                    "This workspace belongs to a guest. Open https://logicpacks.io/m in the browser where you started this workspace and sign up there. "
                    "It keeps your workspace.\nIf you only came over ssh, get a sign-in link with: ssh -p 2200 m.logicpacks.io web")
    return _out({"ok": True, "machine": os.environ.get("LP_MACHINE"), "handle": who},
                "Inside a LogicPacks workspace you are already signed in as @%s (the workspace carries its own key)." % who)


def login_logicpacks(a):
    from . import lplogin
    if lplogin.in_machine():
        return _login_in_workspace(a)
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
    return _out(d, credits_text(d))


def _cr(n):
    """1 credit, 2 credits."""
    return "%s credit%s" % (n, "" if n == 1 else "s")


def _used_ref(k):
    """A row of used_this_month as a person knows it: "machine:<id>" is a workspace (r3-deploy-env-credits-error-texts)."""
    m = re.match(r"^machine:(\S+)$", str(k))
    return "workspace %s" % m.group(1) if m else str(k)


def credits_text(d):
    """lp deploy credits. A plan with no monthly credits never reads as if the balance "resets to the monthly 0" (r2-deploy-credits-reset-text-contradicts)."""
    monthly = d.get("monthly_allowance") or 0
    if monthly:
        head = "Compute credits: %d (your plan adds %d on %s; unused monthly credits don't roll over; grants and codes carry over)" % (
            d["balance"], monthly, d.get("resets") or "-")
    else:
        head = "Compute credits: %d (grants, codes and pay as you go; they carry over)" % d["balance"]
    lines = [head]
    if d.get("left"):
        lines.append("  plan hours: %s; awake apps use these first%s" % (d["left"], ", renewed %s" % d["resets"] if d.get("resets") else ""))
    lines.append("  burning now: %s/hour%s" % (_cr(d["burn_per_hour_now"]), ", runs out %s at this rate" % d["runs_out_at_current_rate"]
                                              if d.get("runs_out_at_current_rate") else " (everything asleep)"))
    if d.get("burn_per_hour_always_on"):
        lines.append("  always-on alone: %s/hour, runs out %s" % (_cr(d["burn_per_hour_always_on"]), d["runs_out_always_on_only"]))
    for k, v in sorted((d.get("used_this_month") or {}).items()):
        lines.append("  used this month: %-30s %d" % (_used_ref(k), v))
    lines.append("  sizes: " + ", ".join("%s %s vCPU/%s = %d/h" % (k, v["cpus"], v["ram"], v["credits_per_hour"])
                                        for k, v in d["sizes"].items()))
    more = str(d.get("more") or "")
    if "pay as you go" not in more.lower():       # the server's older line names codes only (r2-billing-deploy-help-no-payments-stale)
        more = "pay as you go, a plan or a credits code: https://logicpacks.io/access"
    lines.append("  need more? " + more)
    return "\n".join(lines) + _note_line(d.get("included_note"))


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
    name = _app_for(a)
    if not body:          # no flags: what it is set to now, and how to change it (r4-deploy-cli-misleading-messages 3)
        b = lpd("GET", "/v1/apps/%s" % name)
        d = {"app": name, "size": b.get("size") or "small", "always_on": bool(b.get("always_on")),
             "credits_per_hour_awake": b.get("credits_per_hour_awake", 1)}
        return _out(d, _settings_line(d) + _note_line(b.get("included_note")) +
                    "\nChange it: logicpacks deploy settings --size small|medium|large and/or --always-on / --sleep-when-idle")
    d = lpd("POST", "/v1/apps/%s/settings" % name, body)
    text = _settings_line(d) + _note_line(d.get("included_note"))
    if d.get("always_on") and body.get("always_on"):
        # what always-on costs, as the web Settings dialog says it (r2-deploy-always-on-no-cost-warning)
        text += ("\nAlways-on never sleeps: about %s a day at this size (24 x %s/hour), unless it is your plan's included always-on app. "
                 "Places for always-on apps are limited. Back to sleeping when idle: logicpacks deploy settings --sleep-when-idle"
                 % (_cr(24 * int(d.get("credits_per_hour_awake") or 1)), _cr(d.get("credits_per_hour_awake") or 1)))
    return _out(d, text)


def _settings_line(d):
    return "%s: size %s (%s/hour while awake), %s" % (d["app"], d["size"], _cr(d["credits_per_hour_awake"]),
                                                    "always-on" if d["always_on"] else "sleeps after 10 min idle")


def _note_line(note):
    """The server's line about the plan's included always-on app (free only at small size), on its own line, as given."""
    return "\n" + note.strip() if isinstance(note, str) and note.strip() else ""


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


STACK_NAMES = {"go": "Go", "rust": "Rust", "rails": "Rails", "ruby": "Ruby", "deno": "Deno", "bun": "Bun", "django": "Django"}


def stack_at(d):
    """Backends the server builds from a Dockerfile it generates (no Dockerfile of the person's): Go, Rust, Rails / Ruby with a
    Procfile, Deno, Bun. The server decides (deployd/stacks.py); this only finds them, for the plan line and the error."""
    has = lambda *n: any(os.path.exists(os.path.join(d, f)) for f in n)   # noqa: E731
    if has("go.mod"):
        return "go"
    if has("Cargo.toml"):
        return "rust"
    if has("Gemfile"):
        if re.search(r"^\s*gem\s+['\"]rails['\"]", _read(os.path.join(d, "Gemfile")), re.M):
            return "rails"
        if has("Procfile", "config.ru") and not has("package.json", "requirements.txt", "pyproject.toml"):
            return "ruby"
    if has("deno.json", "deno.jsonc") and not has("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb"):
        return "deno"
    pkg = _pkg(d)
    if pkg or has("bun.lock", "bun.lockb"):
        start = (pkg.get("scripts") or {}).get("start") or ""
        entry = next((f for f in (pkg.get("module"), pkg.get("main"), "index.ts", "src/index.ts", "server.ts", "src/server.ts")
                      if isinstance(f, str) and has(f)), None)
        bun_api = bool(entry and re.search(r"\bBun\.serve\s*\(|from\s+['\"]bun['\"]", _read(os.path.join(d, entry))))
        node_lock = has("package-lock.json", "yarn.lock", "pnpm-lock.yaml")
        if bun_api or re.search(r"(^|[\s;&|])bunx?\s", " %s " % start) or (has("bun.lock", "bun.lockb") and not node_lock):
            return "bun"
    if has("manage.py") and "django" in (_read(os.path.join(d, "manage.py")) + _read(os.path.join(d, "requirements.txt"))).lower():
        return "django"
    return None


def backend_at(d):
    st = stack_at(d)
    if st and st != "django":
        return {"dir": d, "runtime": st}
    if any(os.path.exists(os.path.join(d, f)) for f in ("requirements.txt", "pyproject.toml")):
        return {"dir": d, "runtime": "python"}
    for f in ("main.py", "app.py", "server.py"):
        if re.search(r"FastAPI\(|Flask\(", _read(os.path.join(d, f))):
            return {"dir": d, "runtime": "python"}
    pkg = _pkg(d)
    if pkg and _deps(pkg) & {"express", "fastify", "koa", "hono", "@hono/node-server", "@nestjs/core"} and "vite" not in _deps(pkg):
        return {"dir": d, "runtime": "node"}
    return None


FOUND_NAMES = ("Dockerfile", "package.json", "requirements.txt", "pyproject.toml", "Procfile", "index.html", "main.py", "app.py", "manage.py",
               "go.mod", "Cargo.toml", "Gemfile", "deno.json", "deno.jsonc", "bun.lock", "bun.lockb", "bunfig.toml")


def _found_files(d):
    """What detection looked at in d, for errors."""
    try:
        names = set(os.listdir(d))
    except OSError:
        return "the folder does not exist"
    hit = [n for n in FOUND_NAMES if n in names]
    return ", ".join(hit) if hit else "none of the build files it knows"


FE_DIRS = (".", "frontend", "web", "client", "site", "app", "ui")
BE_DIRS = (".", "backend", "api", "server")


def _looked_in():
    """The folders detect() looks in, for the message when it finds nothing (r2-deploy-cli-text-nits 6)."""
    return [d for d in FE_DIRS + BE_DIRS if d != "."]


def detect(root):
    fe = be = None
    for sub in FE_DIRS:
        d = os.path.normpath(os.path.join(root, sub))
        if os.path.isdir(d) and not fe:
            fe = frontend_at(d)
    for sub in BE_DIRS:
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


APP_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")        # the server's rule for app names (deployd NAME_RE, no "--")
RESERVED_APPS = {"www", "api", "app", "admin", "root", "deploy", "status", "logicpacks", "techrealm", "mail", "ftp", "ns1", "ns2",
                 "panel", "webmail", "smtp", "imap", "pop", "mx", "autodiscover", "autoconfig", "cpanel", "whm",
                 "cloudflare", "login", "auth", "billing", "support", "help", "docs", "static", "cdn", "test"}   # deployd RESERVED


def app_name(root, a=None, conf=None):
    given = a and getattr(a, "app", None)
    if given:
        # A name given with --app is used as typed or refused: '../vqf', 'R2VF' or a 70-char paste became another app's name, and
        # `deploy delete --app` could hit an app that was never typed (r2-deploy-app-name-silently-rewritten).
        if not APP_RE.match(given) or "--" in given:
            raise LpError("app name %r: app names are 2-24 chars: lowercase letters, digits, single dashes, starting with a letter. "
                          "Nothing was changed." % given[:80], code=2)
        return given
    n = (conf or {}).get("app") or os.path.basename(os.path.abspath(root))
    n = re.sub(r"[^a-z0-9-]+", "-", n.lower()).strip("-")
    n = re.sub(r"-{2,}", "-", n)[:24].strip("-")
    if not re.match(r"^[a-z]", n or ""):
        n = ("app-" + n)[:24]
    return n


# ------------------------------------------------------------------ frontend -> user's Cloudflare Pages
def _npm():
    return shutil.which("npm") or shutil.which("npm.cmd")


STEP_TICK = 20      # seconds between "still ..." lines while a slow build step runs
# Time limits for one step (seconds; 0 = no limit). wrangler (pages deploy, Workers deploy) gets
# LP_WRANGLER_TIMEOUT, other steps (npm install, npm run build) LP_DEPLOY_STEP_TIMEOUT.
WRANGLER_TIMEOUT = 900
BUILD_TIMEOUT = 1800
# How a step ends when it does not finish by itself. reason -> (exit code, meaning); the codes are lpc's table
# (lp/lpc/out.py EXIT), so `lp deploy` and `lpc deploy` exit the same way. A step that runs and fails exits 1 ("failed",
# raised by the caller with the step's output).
STEP_REASONS = {
    "failed": (1, "the step ran and failed (its output is in the error)"),
    "missing": (9, "the tool is not on this computer (wrangler / Node.js / npm)"),
    "timeout": (11, "the step took longer than its limit; it and everything it started were stopped"),
    "interrupted": (130, "Ctrl-C: the step and everything it started were stopped"),
    "terminated": (143, "SIGTERM (SIGHUP: 129): the step and everything it started were stopped"),
}


class StepError(LpError):
    """A build/deploy step that did not finish by itself: .reason is a STEP_REASONS key, .code its exit code."""
    def __init__(self, msg, reason="failed"):
        super().__init__(msg, code=STEP_REASONS[reason][0])
        self.reason = reason


class _Signalled(BaseException):
    def __init__(self, sig):
        super().__init__(sig)
        self.sig = sig


class StepInterrupted(KeyboardInterrupt):
    """Ctrl-C during a step, after the step's group was ended: still a KeyboardInterrupt (every caller stops the same way),
    with the sentence to show (.message) and .reason "interrupted" for lpc's --json error."""
    reason = "interrupted"

    def __init__(self, msg):
        super().__init__(msg)
        self.message = msg


class StepTerminated(SystemExit):
    """SIGTERM/SIGHUP during a step, after the step's group was ended: exits 128 + the signal (143 / 129) like an
    unhandled signal would, with the sentence (.message), .sig and .reason "terminated" for lpc's --json error."""
    reason = "terminated"

    def __init__(self, msg, sig):
        super().__init__(128 + int(sig))
        self.message, self.sig = msg, int(sig)


def _step_secs(name, default):
    """A limit in seconds from the environment: a positive number = that many seconds; exactly 0 = no limit; unset,
    empty, negative or garbage = the default (a typo never turns the limit off)."""
    v = os.environ.get(name)
    if v is None or not v.strip():
        return default
    try:
        v = float(v)
    except ValueError:
        return default
    if v == 0:
        return None
    return v if v > 0 else default


def _end_step(p):
    """End the step's group. cflogin._kill_tree ignores signals while it runs; a signal that slipped in just before that
    (raised here as _Signalled / KeyboardInterrupt) must not leave the group half-killed, so the kill is done again."""
    from . import cflogin
    for _ in range(3):
        try:
            cflogin._kill_tree(p.pid, p)
            return
        except (_Signalled, KeyboardInterrupt):
            continue


def _tell(line):
    """A status line for people on stderr (stdout may be a --json result)."""
    try:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _is_wrangler(cmd):
    return any("wrangler" in os.path.basename(str(x)).lower() for x in cmd[:3])


def _step_timeout(cmd):
    if _is_wrangler(cmd):
        return _step_secs("LP_WRANGLER_TIMEOUT", WRANGLER_TIMEOUT)
    return _step_secs("LP_DEPLOY_STEP_TIMEOUT", BUILD_TIMEOUT)


class _StopSignals:
    """While a step runs in its own process group it no longer gets the terminal's SIGHUP or a SIGTERM sent to lp's group,
    so lp turns those into an exception (only where the handler is still the default, and only in the main thread) and ends
    the step's group before it exits."""
    SIGS = ("SIGTERM", "SIGHUP")

    def __enter__(self):
        import signal
        self.old = {}
        if util.IS_WIN or threading.current_thread() is not threading.main_thread():
            return self
        for n in self.SIGS:
            sig = getattr(signal, n, None)
            if sig is None:
                continue
            try:
                if signal.getsignal(sig) is signal.SIG_DFL:
                    self.old[sig] = signal.signal(sig, self._raise)
            except (OSError, ValueError):
                pass
        return self

    @staticmethod
    def _raise(sig, _frame):
        raise _Signalled(sig)

    def __exit__(self, *exc):
        import signal
        for sig, h in self.old.items():
            try:
                signal.signal(sig, h)
            except (OSError, ValueError):
                pass
        return False


def _run_step(cmd, what, timeout=None, **kw):
    """A build step (npm install, npm run build, wrangler): its output kept (the last 400 lines), a line every STEP_TICK
    s while it runs (on a small machine npm install + next build took minutes with no text and looked frozen), and a
    plain sentence when it was killed (an out-of-memory kill used to end in an empty "npm install failed:").

    The step leads its own process group (start_new_session; Windows CREATE_NEW_PROCESS_GROUP), so npx -> npm -> node and
    wrangler's own children can be ended together: on the time limit (timeout=, else _step_timeout), Ctrl-C, SIGTERM/SIGHUP
    or any error lp ends the whole group (TERM, then KILL; Windows taskkill /T /F) and waits until it is gone. Anything the
    step left running in its group after it exited is ended too. Raises StepError (reason missing / timeout); Ctrl-C ends
    the group, then KeyboardInterrupt goes on up (exit 130)."""
    from . import cflogin   # its process-group helpers (the same ones the Cloudflare sign-in uses)
    if timeout is None:
        timeout = _step_timeout(cmd)
    kw.setdefault("stdin", subprocess.DEVNULL)
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                             **cflogin._group_kw(), **kw)
    except OSError as e:
        raise StepError("%s: cannot start %s (%s). Install Node.js 20+ (https://nodejs.org), or set LP_WRANGLER to a wrangler "
                        "command" % (what, os.path.basename(str(cmd[0])), e.strerror or e), "missing")
    import collections
    tail = collections.deque(maxlen=400)

    def read():
        # Only this thread reads and closes the pipe: closing it from outside while a read is blocked waits on the file's
        # lock until every holder of the pipe is gone (a process that left the group can hold it for minutes).
        try:
            for line in p.stdout:
                tail.append(line)
        except (OSError, ValueError):   # the pipe was closed while the group was being ended
            pass
        finally:
            try:
                p.stdout.close()
            except (OSError, ValueError):
                pass

    rd = threading.Thread(target=read, daemon=True)
    rd.start()
    t0 = time.time()
    with _StopSignals():
        try:
            while True:
                left = None if timeout is None else timeout - (time.time() - t0)
                if left is not None and left <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    p.wait(timeout=STEP_TICK if left is None else min(STEP_TICK, left))
                    break
                except subprocess.TimeoutExpired:
                    s = int(time.time() - t0)
                    if timeout is None or s < timeout:
                        say("  still %s (%s) ..." % (what, "%d min %02d s" % (s // 60, s % 60) if s >= 60 else "%d s" % s))
        except subprocess.TimeoutExpired:
            _end_step(p)
            rd.join(5)   # bounded: never wait on a process that left the group and still holds the pipe
            out = "".join(tail)
            lim = "%d min" % (timeout // 60) if timeout >= 120 else "%g s" % timeout
            raise StepError("%s took longer than %s: stopped it and everything it started (reason: timeout). Raise the limit with "
                            "%s=<seconds> (0 = none)%s" % (what, lim, "LP_WRANGLER_TIMEOUT" if _is_wrangler(cmd) else
                                                           "LP_DEPLOY_STEP_TIMEOUT", (":\n" + out[-2000:]) if out.strip() else ""),
                            "timeout")
        except _Signalled as e:
            _end_step(p)
            import signal
            name = "SIGHUP" if e.sig == getattr(signal, "SIGHUP", None) else "SIGTERM"
            msg = "%s: got %s; stopped it and everything it started (reason: terminated)" % (what, name)
            _tell("  " + msg)
            raise StepTerminated(msg, e.sig) from None
        except KeyboardInterrupt:
            _end_step(p)
            msg = "%s: Ctrl-C; stopped it and everything it started (reason: interrupted)" % what
            _tell("  " + msg)
            raise StepInterrupted(msg) from None
        except BaseException:   # anything else: never leave the step running
            _end_step(p)
            raise
    if not util.IS_WIN:   # the leader is done; end what it left behind in its group (a helper still holding our pipe)
        with cflogin._quiet_signals():
            cflogin._kill_group(p.pid, p, 1.0)   # not _kill_tree: the reader thread closes the pipe once it has the last lines
    rd.join(5)   # bounded: a process outside the group may hold the pipe; the reader (a daemon) then finishes on its own
    out = "".join(tail)
    code = p.returncode
    sig = -code if code < 0 else code - 128 if code in (137, 143) else 0
    if sig == 9:
        out += ("\n[%s was killed (SIGKILL). Most often the machine ran out of memory: close other programs (OpenCode, "
                "dev servers) or use a bigger workspace, then try again]" % what)
    elif sig:
        out += "\n[%s was stopped by signal %d]" % (what, sig)
    return subprocess.CompletedProcess(cmd, code, out, "")


def build_frontend(fe, api_url):
    d = fe["dir"]
    if not fe.get("build"):
        return d
    npm = _npm()
    if not npm:
        prebuilt = os.path.join(d, fe["out"])
        if os.path.isfile(os.path.join(prebuilt, "index.html")):
            say("  npm not found: uploading the build already in %s (run the build yourself if it is old)" % _rel(prebuilt))
            return prebuilt
        raise LpError("Node.js (npm) is needed to build the frontend")
    env = dict(os.environ)
    if api_url:
        for k in ("VITE_API_URL", "NEXT_PUBLIC_API_URL", "REACT_APP_API_URL", "PUBLIC_API_URL"):
            env.setdefault(k, api_url)
    if not os.path.isdir(os.path.join(d, "node_modules")):
        say("  installing frontend packages ...")
        cmd = [npm, "ci"] if os.path.exists(os.path.join(d, "package-lock.json")) else [npm, "install"]
        r = _run_step(cmd + ["--no-audit", "--no-fund"], "installing packages", cwd=d, env=env)
        if r.returncode != 0:
            raise LpError("npm install failed:\n" + (r.stdout + r.stderr)[-2000:])
    say("  building frontend (%s) ..." % fe["kind"])
    r = _run_step([npm, "run", "build"], "building", cwd=d, env=env)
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
    from . import cflogin
    pbranch = "main" if branch in PROD else branch
    say("  uploading to your Cloudflare Pages project %s (branch %s) ..." % (name, pbranch))
    env = dict(cflogin.env(), CLOUDFLARE_API_TOKEN=tok, CLOUDFLARE_ACCOUNT_ID=acc, CI="1")
    r = _run_step(cflogin.wrangler() + ["pages", "deploy", out, "--project-name", name, "--branch", pbranch,
                   "--commit-dirty=true"], "uploading", env=env)
    if r.returncode != 0:
        raise LpError("wrangler pages deploy failed:\n" + (r.stdout + r.stderr)[-3000:])
    m = re.findall(r"https://[a-z0-9.-]+\.pages\.dev", r.stdout + r.stderr)
    sub = proj.get("subdomain") or "%s.pages.dev" % name
    url = "https://" + sub if pbranch == "main" else "https://%s.%s" % (re.sub(r"[^a-z0-9-]", "-", pbranch.lower())[:28].strip("-"), sub)
    return {"project": name, "branch": pbranch, "url": url, "deployment_url": m[-1] if m else None}


def pack_site(out):
    """The build output as a tar.gz: no .git, node_modules, dot folders (.well-known stays), env files, key or credential files,
    links. Returns (blob, file count, skipped secret files): a static site with no build step uploads the project folder itself,
    and every file in it is public (r3: .npmrc, id_rsa, *.key, .aws/credentials came back 200 with lp 1.0.44)."""
    import tarfile
    buf = io.BytesIO()
    n, skipped = 0, []
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for base, dirs, files in os.walk(out):
            for x in list(dirs):
                if x in ("node_modules", "__pycache__", "venv") or (x.startswith(".") and x != ".well-known"):
                    dirs.remove(x)
                    if x in (".aws", ".ssh", ".gnupg", ".docker", ".kube", ".config"):
                        skipped.append(os.path.relpath(os.path.join(base, x), out).replace(os.sep, "/") + "/")
            for f in files:
                p = os.path.join(base, f)
                rel = os.path.relpath(p, out).replace(os.sep, "/")
                if os.path.islink(p) or f == ".DS_Store" or f.startswith("._"):
                    continue
                if f == ".env" or f.startswith(".env.") and not f.endswith(".example") or _secret_file(f):
                    skipped.append(rel)
                    continue
                tf.add(p, arcname=rel)
                n += 1
    blob = buf.getvalue()
    if len(blob) > 60 * 1024 * 1024:
        raise LpError("the site upload is %d MB (limit 60 MB compressed); big media belongs elsewhere" % (len(blob) >> 20))
    return blob, n, skipped


def deploy_site(fe, name, branch, api_url, spa=True):
    """Frontend -> LogicPacks hosting (no Cloudflare account needed): build here, upload the output, live at once."""
    out = build_frontend(fe, api_url)
    blob, n, skipped = pack_site(out)
    if skipped:
        say("  not uploaded (secret files stay local, a site is public): %s" % ", ".join(skipped))
    say("  uploading frontend (%d files, %d KB) to LogicPacks ..." % (n, len(blob) // 1024))
    q = "?branch=%s&spa=%s" % (urllib.parse.quote(branch), "1" if spa else "0")
    d = lpd("POST", "/v1/apps/%s/site%s" % (name, q), raw=blob, timeout=300)
    return {"url": d["url"], "release": d["release"], "files": d["files"], "bytes": d["bytes"], "hosted": "logicpacks"}


# ------------------------------------------------------------------ backend -> LogicPacks Deploy
SECRET_FILES = {".npmrc", ".netrc", ".git-credentials", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "service-account.json"}


def _secret_file(f):
    """Never uploaded: key files and credential files (the same list as the Workspace's sandbox)."""
    return f in SECRET_FILES or f.endswith((".pem", ".key", ".p12", ".pfx"))


def pack_dir(d):
    import tarfile
    buf = io.BytesIO()
    skipped_env = []
    cargo = os.path.exists(os.path.join(d, "Cargo.toml"))   # Rust: target/ is the local build (often GBs); the server builds its own
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for base, dirs, files in os.walk(d):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS and not x.startswith(".") and not (cargo and base == d and x == "target")]
            for f in files:
                p = os.path.join(base, f)
                rel = os.path.relpath(p, d)
                if f == ".env" or f.startswith(".env.") and not f.endswith(".example") or _secret_file(f):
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
    joined = None
    try:
        d = lpd("POST", "/v1/apps/%s/deploy%s" % (name, q), raw=blob, timeout=300)
    except LpError as e:
        b = getattr(e, "body", None) or {}
        if getattr(e, "http", None) != 409 or b.get("kind") != "deploy_running" or not b.get("poll"):
            raise
        joined = b
        since = time.strftime("%H:%M", time.localtime(b["since"])) if _num(b.get("since")) else "a moment ago"
        _out({"event": "joined", "app": name, "branch": branch, "release": b.get("release"), "since": b.get("since"), "poll": b["poll"]},
             "  a deploy of %s is already running since %s (release %s), following it" % (name, since, b.get("release")))
        d = {"poll": b["poll"], "release": b.get("release")}
    if not wait:
        return d
    r = _follow(d)
    if joined:
        r["joined"] = True
        r["note"] = "your files were not sent; run lp deploy again if you changed them"
        if OUT["json"]:
            sys.stderr.write("lp: %s\n" % r["note"])
        else:
            say("  " + r["note"])
    return r


def _transient(e):
    """An answer that says nothing about the deploy itself: the edge or our servers were slow or restarting, or no answer at all."""
    h = getattr(e, "http", None)
    if h is None:      # no HTTP answer at all: the connection failed or broke off
        return str(e) == util.CUT or str(e).startswith(("cannot reach ", "cannot read the answer"))
    return h >= 500 or h == 429 or getattr(e, "said", "") == "slow" or (getattr(e, "body", None) or {}).get("error") == "origin_offline"


# How long lp follows a backend deploy. The server stops an image build after 40 minutes (then the health check, up to 90 s, and maybe a
# queue): lp must not give up first (it did at 20 min, while the build went on). The server may say its own limit ("wait_secs").
FOLLOW_SECS = 3000


def _follow(d):
    """Poll a release until it is live or failed: the result of our own deploy, or of the running one we joined."""
    t0, last, said, blips = time.time(), None, time.time(), 0
    env = os.environ.get("LP_DEPLOY_WAIT_SECS", "")
    limit = int(env) if env.isdigit() and int(env) > 0 else FOLLOW_SECS
    while time.time() - t0 < limit:
        time.sleep(3)
        try:
            r = lpd("GET", d["poll"])
            blips = 0
        except LpError as e:
            # a slow or restarting edge/origin answers one poll with an error ("slow", "origin_offline", 5xx, no answer): the
            # deploy goes on on the server, so keep following it; only a run of them (about 2 min) ends lp
            if not _transient(e) or blips >= 40:
                raise
            blips += 1
            continue
        if _num(r.get("wait_secs")) and not env.isdigit():
            limit = max(limit, float(r["wait_secs"]) + 120)
        if r["status"] != last:
            say("  backend: %s" % r["status"])
            last, said = r["status"], time.time()
        elif time.time() - said >= STEP_TICK:      # the same "still ..." line as the build steps, so a long install never looks frozen
            s = int(time.time() - t0)
            say("  still %s (%s) ..." % (r["status"], "%d min %02d s" % (s // 60, s % 60) if s >= 60 else "%d s" % s))
            said = time.time()
        if r["status"] == "live":
            return {"url": r["url"], "release": r["n"], "branch": r["branch"], "runtime": r.get("runtime"), "start": r.get("start")}
        if r["status"] == "failed":
            raise LpError("backend deploy failed:\n%s" % (r.get("log") or "")[-3000:])
    raise LpError("backend deploy is still running after %d min; check `logicpacks deploy status`" % (limit // 60))


# ------------------------------------------------------------------ commands
def _out(obj, text=None):
    if OUT["json"]:
        sys.stdout.write(json.dumps(obj, default=str) + "\n")   # one line: --json output is a stream of JSON lines (events, then the result)
    elif text:
        print(text)
    return 0


def _root(a):
    return os.path.abspath(getattr(a, "path", None) or ".")


def _status_json():
    code, d = http("GET", STATUS_URL, timeout=6)
    if code != 200 or not isinstance(d, dict):
        raise LpError("status page answered %s" % code)
    return d


def hosting_status():
    """One line from status.logicpacks.io (never fails the command). The page is reused for 60 s (it is slow: 0.6-0.9 s)."""
    try:
        d = util.cached("hosting-status", 60, _status_json)
        if not isinstance(d, dict):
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


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _app_row(x):
    """One app of GET /v1/apps as `deploy ls` shows it: the server's own url/state/last_deploy, else worked out from its parts."""
    deps = x.get("deployments") or []
    site = x.get("site") or {}
    sites = site.get("sites") or []

    def prod(rows):
        return next((r for r in rows if r.get("branch") in PROD), rows[0] if rows else {})
    d, st = prod(deps), prod(sites)
    times = [_num(r.get(k)) for rows in (x.get("releases") or [], site.get("releases") or [], sites) for r in rows
             for k in ("created", "updated")]
    last = _num(x.get("last_deploy")) or max([t for t in times if t] or [0]) or None
    state = x.get("state") or d.get("state") or ("live" if sites else "not deployed")
    kind = x.get("kind") or ("both" if deps and sites else "backend" if deps else "frontend" if sites else "none")
    row = {"app": x.get("name") or x.get("app"), "kind": kind, "url": x.get("url") or st.get("url") or d.get("url"),
            "state": "suspended" if x.get("suspended") else state, "size": None if kind == "frontend" else x.get("size") or "small",   # a frontend has no size
            "last_deploy": last, "last_failed": bool(x.get("last_failed")), "source": _source(x.get("source"))}
    if isinstance(x.get("included_note"), str) and x["included_note"].strip():   # only when the server says it: the row keeps its shape
        row["included_note"] = x["included_note"]
    return row


def _source(s):
    """Where the live production release was deployed from: {kind, workspace, label, state}, or None (a server from before it)."""
    return {k: s.get(k) for k in ("kind", "workspace", "label", "state")} if isinstance(s, dict) else None


def _from(s):
    if not s or not s.get("label"):
        return "-"
    return s["label"] + (" (%s)" % s["state"] if s.get("state") in ("archived", "deleted") else "")


def list_apps(timeout=30):
    """{"apps": [rows], "used": n, "max": n or None, "manage": page URL or None}: every app of this account."""
    d = lpd("GET", "/v1/apps", timeout=timeout)
    rows = sorted((_app_row(x) for x in d.get("apps") or []), key=lambda r: r["app"] or "")
    used, most = _num(d.get("used")), _num(d.get("max"))
    if most is None:   # a server from before used/max: the limit is on /v1/me
        try:
            most = (me(timeout=timeout).get("limits") or {}).get("apps")
        except LpError:
            pass
    inc = d.get("always_on_included") if isinstance(d.get("always_on_included"), dict) else {}
    notes = [r["included_note"] for r in rows if r.get("included_note")] + ([inc["note"]] if isinstance(inc.get("note"), str) else [])
    out = {"apps": rows, "used": len(rows) if used is None else used, "max": most, "manage": d.get("manage")}
    note = next((n for n in notes if n.strip()), None)
    if note:
        out["included_note"] = note
    return out


def _ago(ts):
    if not ts:
        return "-"
    s = max(0, time.time() - ts)
    for n, u in ((86400, "d"), (3600, "h"), (60, "min")):
        if s >= n:
            return "%d %s ago" % (s // n, u)
    return "just now"


def _used(d):
    return "%d of %d apps used" % (d["used"], d["max"]) if d.get("max") is not None else "%d app%s" % (d["used"], "" if d["used"] == 1 else "s")


def _apps_text(d):
    if not d["apps"]:
        if d.get("max") == 0:     # a guest: `lp deploy` would only be refused (r2-guest-lp-deploy-stale-help)
            return "No apps: this account has no app slots. Sign in with Google or email to deploy your own app: https://logicpacks.io/m"
        return "No apps yet (%s). Deploy this folder: lp deploy" % _used(d)
    rows = [("APP", "STATE", "SIZE", "LAST DEPLOY", "FROM", "URL")]
    rows += [(r["app"] or "-", r["state"] + (" (last build failed)" if r["last_failed"] and r["state"] != "failed" else ""), r["size"] or "-", _ago(r["last_deploy"]), _from(r["source"]), r["url"] or "-") for r in d["apps"]]
    cols = [i for i in range(5) if i != 4 or any(r["source"] for r in d["apps"])]   # an older server sends no source: no column
    w = {i: max(len(r[i]) for r in rows) for i in cols}
    lines = ["  ".join([r[i].ljust(w[i]) for i in cols] + [r[5]]) for r in rows]
    return "\n".join(lines + ([d["included_note"].strip()] if d.get("included_note") else []) + ["", _used(d) + ". Details: lp deploy status --app NAME   Delete one: " +
                              ("Deployments on https://logicpacks.io/m" if os.environ.get("LP_MACHINE") else "lp deploy delete --app NAME")]
                     + (["Manage in the browser: %s" % d["manage"]] if d.get("manage") else []))


def cmd_ls(a):
    d = list_apps()
    return _out(d, _apps_text(d))


def new_app_notice(name, a, conf):
    """Before the first deploy from a folder: it makes a new app and takes a slot. Information only, never a question, and
    never a reason for the deploy to fail. With --json it goes to stderr (stdout stays JSON lines)."""
    if conf.get("app") == name:
        return
    try:
        d = list_apps(timeout=10)
    except Exception:
        return
    names = [r["app"] for r in d["apps"]]
    if name in names:
        return
    # Refused before anything is uploaded, in the server's words: a reserved name, and an account with no app slots at all (a guest
    # workspace), which was told only after the upload (r5-deploy-cli-text-parser-nits d, r2-guest-lp-deploy-stale-help).
    if name in RESERVED_APPS:
        raise LpError("the app name %s is reserved on the app domain; pick another: lp deploy --app NAME. Nothing was uploaded." % name, code=2)
    if d["max"] == 0:
        raise LpError("this account has no app slots (%s). Sign in with Google or email to deploy your own app: https://logicpacks.io/m. "
                      "Nothing was uploaded." % ("a guest" if (os.environ.get("LP_HANDLE") or "").startswith("guest-") else _used(d)), code=2)
    if d["max"] is not None and d["used"] >= d["max"]:   # the server refuses it and says what to delete
        msg = "New app: \"%s\" needs a free app slot (%s now)." % (name, _used(d))
    else:                # the count after this deploy: "1 of 3 now" read wrong for the app that was being made (r2-deploy-cli-text-nits 4)
        after = dict(d, used=d["used"] + 1)
        msg = "New app: this deploy creates \"%s\" and uses one of your app slots (%s after it)." % (name, _used(after))
    if names:
        msg += "\nTo update an app you already have, use --app NAME (%s)." % ", ".join(names[:10] + (["..."] if len(names) > 10 else []))
    if OUT["json"]:
        sys.stderr.write(msg + "\n")
    else:
        say(msg)


MONO_SIGNS = ("pnpm-workspace.yaml", "lerna.json", "nx.json", "turbo.json")
MONO_DIRS = ("frontend", "web", "client", "site", "app", "ui", "server", "backend", "api")
MONO_GROUPS = ("apps", "packages", "services")


def _monorepo(root):
    """Folders that could be the app when the repo holds several (workspaces, or more than one backend), else []."""
    def has(d):
        return any(os.path.exists(os.path.join(d, f)) for f in ("package.json", "requirements.txt", "pyproject.toml", "go.mod", "Cargo.toml",
                                                                 "Gemfile", "deno.json", "deno.jsonc"))
    dirs = [d for d in MONO_DIRS if os.path.isdir(os.path.join(root, d)) and has(os.path.join(root, d))]
    for g in MONO_GROUPS:
        gd = os.path.join(root, g)
        if os.path.isdir(gd):
            dirs += [g + "/" + x for x in sorted(os.listdir(gd)) if os.path.isdir(os.path.join(gd, x)) and has(os.path.join(gd, x))]
    sign = bool(_pkg(root).get("workspaces")) or any(os.path.exists(os.path.join(root, f)) for f in MONO_SIGNS)
    backends = [d for d in dirs if backend_at(os.path.join(root, d))]
    if (sign and dirs) or len(backends) >= 2:
        return [{"dir": d, "backend": bool(backend_at(os.path.join(root, d))), "frontend": bool(frontend_at(os.path.join(root, d)))} for d in dirs]
    return []


def _rel(p, start=None):
    """A path for people and for .logicpacks/deploy.json: relative with "/" on every system. On Windows a path on another drive than
    `start` has no relative form (relpath raises), so it stays absolute."""
    try:
        r = os.path.relpath(p, start) if start else os.path.relpath(p)
    except ValueError:
        r = os.path.abspath(p)
    return r.replace(os.sep, "/")


def _plan(root, fe, be, start=None):
    """What will be deployed, in one line (and as data)."""
    p = {"root": _rel(root) if root != os.getcwd() else ".", "backend": None, "frontend": None}
    parts = []
    if be:
        rel = _rel(be["dir"], root)
        if be["runtime"] in STACK_NAMES:
            inst = "%s image built on LogicPacks from a generated Dockerfile (add your own Dockerfile to change it)" % STACK_NAMES[be["runtime"]]
            st = start or "a Procfile `web:` line, else detected on the server (it must listen on $PORT)"
        elif be["runtime"] == "python":
            inst = "pip install -r requirements.txt" if os.path.exists(os.path.join(be["dir"], "requirements.txt")) else "pip install ."
            st = start or ("detected on the server (Django: gunicorn <project>.wsgi in a generated Dockerfile)" if stack_at(be["dir"]) == "django"
                           else "detected on the server (FastAPI/Flask, else a Procfile)")
        else:
            pkg = _pkg(be["dir"])
            inst = ("npm ci" if os.path.exists(os.path.join(be["dir"], "package-lock.json")) else "npm install") + \
                   (", npm run build" if (pkg.get("scripts") or {}).get("build") else "")
            st = start or ("npm start" if (pkg.get("scripts") or {}).get("start") else "node %s" % (pkg.get("main") or "index.js"))
        p["backend"] = {"dir": rel, "runtime": be["runtime"], "install": inst, "start": st}
        parts.append("backend %s (%s: %s; start: %s)" % (rel, be["runtime"], inst, st))
    if fe:
        rel = _rel(fe["dir"], root)
        p["frontend"] = {"dir": rel, "kind": fe.get("kind"), "build": fe.get("build"), "out": fe.get("out")}
        parts.append("frontend %s (%s%s)" % (rel, fe.get("kind"), ": %s -> %s" % (fe["build"], fe.get("out")) if fe.get("build") else ""))
    return p, "Plan: " + "; ".join(parts)


def cmd_sealed_preview(a):
    """`lp deploy --sealed-preview FILE --app NAME --branch B` (the Workspace runs it for a person with Preview only): FILE is a
    backend's .tar.gz they packed themselves in their sandbox. Uploaded as-is to an app that already exists, as a preview
    with NO env of the app's (env=none: only values set for that branch) and its own data. Nothing in the folder is read:
    no .logicpacks/deploy.json, no start command, no backend folder of theirs."""
    name, branch, f = a.app, a.branch, a.sealed_preview
    if not name or not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", name):
        raise LpError("--sealed-preview needs --app NAME (an app that exists)", code=2)
    if not branch or branch in PROD or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", branch):
        raise LpError("--sealed-preview needs a preview --branch (never production)", code=2)
    st = os.lstat(f)
    import stat as _st
    if not _st.S_ISREG(st.st_mode) or st.st_size > 50 * 1024 * 1024:
        raise LpError("the preview upload must be one plain file of at most 50 MB")
    with open(f, "rb") as h:
        blob = h.read()
    if blob[:2] != b"\x1f\x8b":
        raise LpError("the preview upload is not a .tar.gz")
    lpd("GET", "/v1/apps/%s" % name)   # it exists (a preview never makes a new app)
    res = {"app": name, "branch": branch, "production": False, "sealed": True}
    say("Deploying %s (branch %s, preview): sealed backend (%d KB, no app env)" % (name, branch, len(blob) // 1024))
    d = lpd("POST", "/v1/apps/%s/deploy?branch=%s&env=none" % (name, urllib.parse.quote(branch)), raw=blob, timeout=300)
    if d.get("env") != "none":   # a server that did not understand env=none gave it the app's env: take it down at once
        try:
            lpd("DELETE", "/v1/apps/%s?branch=%s&confirm=%s" % (name, urllib.parse.quote(branch), urllib.parse.quote(name)))
        finally:
            raise LpError("the deploy service here cannot keep a preview's env empty yet: the preview was taken down")
    res["backend"] = _follow(d)
    return _out(dict(res, event="done"), "  preview: %s" % res["backend"]["url"])


def cmd_deploy(a):
    if getattr(a, "sealed_preview", None):
        return cmd_sealed_preview(a)
    root = _root(a)
    conf = load_conf(root)
    wk = _worker_here(a, root, conf)
    if wk and _worker_route(a, conf):
        return _deploy_worker(a, root, conf, wk)
    fe, be = detect(root)
    if getattr(a, "root", None):
        d = os.path.normpath(os.path.join(root, a.root))
        be = backend_at(d) if os.path.isdir(d) else None
        if not be:
            raise LpError("no backend in %s (found: %s).\nFix: add one of go.mod, Cargo.toml, Gemfile (Rails), manage.py (Django), "
                          "deno.json, requirements.txt / pyproject.toml, or a package.json with express, fastify, koa, hono, nest or Bun"
                          % (a.root, _found_files(d)))
        conf["backend_dir"] = _rel(d, root)
        if fe and os.path.normpath(fe["dir"]) == d:
            fe = None
    elif not conf.get("backend_dir") and not conf.get("frontend_dir"):
        cands = _monorepo(root)
        if cands:
            cmd = "lp deploy --root <folder>"
            _out({"event": "plan_needed", "candidates": cands, "command": cmd})
            raise LpError("This looks like a monorepo, so lp does not guess which folder is the app:\n%s\nPick the backend folder: %s "
                          "(remembered for the next deploys)." % ("\n".join("  %s%s" % (c["dir"], "  (backend)" if c["backend"] else
                                                                                       "  (frontend)" if c["frontend"] else "") for c in cands), cmd), code=2)
    if conf.get("frontend") is False or a.backend_only:
        fe = None
    if conf.get("backend") is False or a.frontend_only:
        be = None
    if conf.get("frontend_dir") and not a.backend_only:
        fe = frontend_at(os.path.join(root, conf["frontend_dir"])) or fe
    if conf.get("backend_dir") and not a.frontend_only:
        be = backend_at(os.path.join(root, conf["backend_dir"])) or be
    if not fe and not be and wk:
        raise LpError("this folder is a Cloudflare Worker (%s), which LogicPacks hosting does not run.\nFix: lp deploy --cloudflare "
                      "(your own Cloudflare Workers; sign in once with lp cloudflare login)"
                      % os.path.basename(wk.get("config") or wk.get("file")), code=2)
    if wk and be and not getattr(a, "hosted", False):
        sys.stderr.write("note: this folder is also a Cloudflare Worker (%s); `lp deploy --cloudflare` puts it on your Cloudflare "
                         "Workers instead of LogicPacks Deploy\n" % os.path.basename(wk.get("config") or wk.get("file")))
    if not fe and not be:
        raise LpError("nothing to deploy found in . or %s (found: %s).\nFix: a frontend (Vite / static / "
                      "Next static export) or a backend: Go, Rust, Rails, Django, FastAPI / Flask, Express & co., Bun, Deno, or a Procfile "
                      "with its language's build file" % (", ".join(d + "/" for d in _looked_in()), _found_files(root)))
    if fe and fe.get("error"):
        raise LpError(fe["error"])
    name = app_name(root, a, conf)
    note = old_ci_note(root)
    if note:   # stderr, so deploy --json stays clean; a GitHub warning annotation when it runs in Actions
        sys.stderr.write(("::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "note: ") + note + "\n")
    branch = a.branch or git_branch(root)
    res = {"app": name, "branch": branch, "production": branch in PROD}
    res["plan"], line = _plan(root, fe, be, a.start or conf.get("start"))
    say(line)          # --json: in the result ("plan"); deploy --json stays one line unless something asks or joins
    say("Deploying %s (branch %s%s): %s" % (name, branch, ", production" if branch in PROD else ", preview",
        " + ".join(x for x in ("frontend " + _rel(fe["dir"], root) if fe else "", "backend " + _rel(be["dir"], root) if be else "") if x)))
    cloudflare = bool(getattr(a, "cloudflare", False) or conf.get("frontend_on") == "cloudflare") and not getattr(a, "hosted", False)
    if be or not cloudflare:   # a frontend on your own Cloudflare Pages takes no slot here
        new_app_notice(name, a, conf)
    if be:
        first_run_notice()
        if a.env_file:
            _env_set_file(name, a.env_file)
        res["backend"] = deploy_backend(be, name, branch, start=a.start or conf.get("start"), size=a.size,
                                        always_on=a.always_on)
    if fe and cloudflare:
        res["frontend"] = deploy_frontend(fe, name, branch, (res.get("backend") or {}).get("url"))
        conf["frontend_on"] = "cloudflare"
    elif fe:
        res["frontend"] = deploy_site(fe, name, branch, (res.get("backend") or {}).get("url"), spa=not getattr(a, "no_spa", False))
        conf.pop("frontend_on", None)
    conf.update({"app": name})
    if fe:
        conf["frontend_dir"] = _rel(fe["dir"], root)
    if be:
        conf["backend_dir"] = _rel(be["dir"], root)
    save_conf(root, conf)
    lines = ["", "Live:"]
    f = res.get("frontend") or {}
    if f.get("hosted"):
        lines.append("  frontend  %s   (release %s, %d files)" % (f["url"], f["release"], f["files"]))
    elif f:
        lines.append("  frontend  %s   (your Cloudflare Pages)" % f["url"])
    if res.get("backend"):
        lines.append("  backend   %s   (LogicPacks Deploy, release %s%s)" % (res["backend"]["url"], res["backend"]["release"],
                     "; same host: paths the site does not have go to the backend" if f.get("hosted") else ""))
    if (res.get("backend") or {}).get("joined"):
        # The release that went live is the deploy that was already running, not these files: a CI job that exits 0 here reports a
        # deploy that never happened (r4-deploy-concurrent-deploy-false-success). Exit 3: run it again.
        lines.append("NOT deployed: the backend that is live is from the deploy that was already running; your files were not sent. "
                     "Run logicpacks deploy again.")
        _out(res, "\n".join(lines))
        return 3
    return _out(res, "\n".join(lines))


# ------------------------------------------------------------------ a Worker -> user's Cloudflare Workers (lp/shipworkers.py)
def _worker_here(a, root, conf):
    """The Worker in root (lp/shipworkers.py detect), else None. A broken Worker config only stops a deploy that goes to Workers."""
    if getattr(a, "hosted", False) or getattr(a, "backend_only", False) or getattr(a, "frontend_only", False):
        return None
    from . import shipworkers
    try:
        return shipworkers.detect(root)
    except LpError:
        if _worker_route(a, conf):
            raise
        return None


def _worker_route(a, conf):
    """--cloudflare (or a folder whose last deploy went to Workers); a folder already on Pages stays there unless it was a Worker."""
    if getattr(a, "hosted", False):
        return False
    if conf.get("worker_on") == "cloudflare":
        return True
    return bool(getattr(a, "cloudflare", False)) and conf.get("frontend_on") != "cloudflare"


def _wwait(a):
    w = getattr(a, "worker_wait", None)
    return 60 if w is None else max(0, w)


def _deploy_worker(a, root, conf, wk):
    """Nothing here calls the LogicPacks API (no app slot, no hosting status): it works while that API is down."""
    from . import shipworkers
    res = shipworkers.deploy(root, name=getattr(a, "app", None), branch=getattr(a, "branch", None), check=not getattr(a, "no_verify", False),
                             wait=_wwait(a), conf=conf, info=wk)
    conf.update({"worker_on": "cloudflare", "worker": res["name"]})
    if not conf.get("app") and APP_RE.match(res["name"]):
        conf["app"] = res["name"]
    save_conf(root, conf)
    out = {"app": res["name"], "branch": res["branch"], "production": res["production"], "target": "cloudflare", "kind": "worker",
           "url": res["url"], "worker": res}
    if res.get("verified") is False:
        _out(dict(out, event="not_verified"), shipworkers.text(res))
        raise LpError("deployed, but %s did not answer HTTP 200 within %d s (last: %s); open it again in a minute"
                      % (res["url"], _wwait(a), res["status"] or "none"), code=shipworkers.TIMEOUT)
    return _out(out, shipworkers.text(res))


def _pages_ok(a):
    """This repo's frontend is on the user's Cloudflare Pages and we can reach it without asking (token or sign-in)."""
    if secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]):
        return True
    try:
        on = load_conf(_root(a)).get("frontend_on") == "cloudflare"
    except Exception:
        on = False
    if on and cf_connected():
        cf_token(login=False)
        return True
    return False


def _app_for(a):
    root = _root(a)
    return app_name(root, a, load_conf(root))


def cmd_status(a):
    name = _app_for(a)
    out = {"app": name}
    missing = False
    import threading
    hs_box = []
    th = threading.Thread(target=lambda: hs_box.append(hosting_status()), daemon=True)
    th.start()   # status.logicpacks.io in parallel with the app (was one after the other)
    try:
        out["backend"] = lpd("GET", "/v1/apps/%s" % name)
    except LpError as e:
        out["backend"] = {"error": str(e)}
        missing = getattr(e, "http", None) == 404
    if _pages_ok(a):
        try:
            acc = account_id()
            p = cf("GET", "/accounts/%s/pages/projects/%s" % (acc, name))
            deps = cf("GET", "/accounts/%s/pages/projects/%s/deployments?per_page=5" % (acc, name)) or []
            out["frontend"] = {"url": "https://" + p["subdomain"], "domains": p.get("domains"),
                               "recent": [{"id": d["id"][:8], "branch": d["deployment_trigger"]["metadata"]["branch"],
                                           "env": d["environment"], "url": d["url"], "status": (d.get("latest_stage") or {}).get("status")} for d in deps]}
        except LpError as e:
            out["frontend"] = {"error": str(e)[:200]}
    if missing and not getattr(a, "app", None) and not (out.get("frontend") or {}).get("url"):   # this folder is not a deployed app: show them all
        d = list_apps()
        return _out(dict(out, **d), "This folder is not a deployed app. Your apps:\n\n" + _apps_text(d) if d["apps"] else _apps_text(d))
    th.join(8)
    hs = hs_box[0] if hs_box else None
    if hs:
        out["hosting"] = hs["status"]
    if OUT["json"]:
        return _out(out)
    b = out.get("backend") or {}
    print("%s" % name)
    if b.get("size"):
        print("  backend size %s (%s/hour while awake), %s; %s used this month" % (
            b["size"], _cr(b.get("credits_per_hour_awake", 1)), "always-on" if b.get("always_on") else "sleeps after 10 min idle",
            _cr(b.get("credits_used_this_month", 0))))
    for d in b.get("deployments") or []:
        print("  backend  %-10s %-8s release %-3s %s" % (d["branch"], d["state"], d["release"], d["url"]))
    if b.get("domains"):
        print("  backend domains: %s" % ", ".join(b["domains"]))
    for st in ((b.get("site") or {}).get("sites") or []):
        print("  frontend %-10s release %-3s %s%s" % (st["branch"], st["release"], st["url"], "  (SPA)" if st.get("spa") else ""))
    for cd in ((b.get("site") or {}).get("custom_domains") or []):
        print("  domain   %s  %s" % (cd["hostname"], cd["status"]))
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
    # --to is the backend's release, --site-to the frontend's: naming one moves only that part (as /docs/deploys and the web
    # Roll back dialog say). Before, the other part fell back to "the previous release" and moved too.
    to, site_to = getattr(a, "to", None), getattr(a, "site_to", None)
    backend_only = a.backend_only or bool(to and not site_to and not a.frontend_only)
    frontend_only = a.frontend_only or bool(site_to and not to and not a.backend_only)
    a = argparse.Namespace(**dict(vars(a), backend_only=backend_only, frontend_only=frontend_only))
    if not a.frontend_only:
        try:
            out["backend"] = lpd("POST", "/v1/apps/%s/rollback?branch=%s" % (name, urllib.parse.quote(branch)),
                                 {"release": a.to} if a.to else {})
        except LpError as e:
            if _no_backend(e) and _static_only(name):
                if a.backend_only:
                    raise LpError("%s is a static site: it has no backend to roll back. lp deploy rollback (without --backend-only) "
                                  "goes back to the site's earlier version." % name, code=2)
            elif a.backend_only:
                raise
            else:
                out["backend"] = {"skipped": str(e)}
    hosted = None
    if not a.backend_only:
        try:
            hosted = lpd("POST", "/v1/apps/%s/site/rollback?branch=%s" % (name, urllib.parse.quote(branch)),
                         {"release": a.site_to} if getattr(a, "site_to", None) else {})
            out["frontend"] = {"rolled_back_to": "release %s" % hosted["release"], "url": hosted["url"]}
        except LpError as e:
            if "no site" not in str(e):
                out["frontend"] = {"skipped": str(e)}
    if not hosted and not a.backend_only and _pages_ok(a):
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
        if out["backend"].get("note"):
            lines.append("  " + out["backend"]["note"])
    if (out.get("frontend") or {}).get("rolled_back_to"):
        lines.append("frontend -> %s" % out["frontend"]["rolled_back_to"][:16])
    for k in ("backend", "frontend"):
        if (out.get(k) or {}).get("skipped"):
            lines.append("%s: %s" % (k, out[k]["skipped"]))
    # the part that was asked for (--to / --site-to / --*-only) didn't move: a failure, not exit 0
    asked = [k for k, want in (("backend", a.backend_only or to), ("frontend", a.frontend_only or site_to)) if want]
    failed = [k for k in asked if not ((out.get(k) or {}).get("ok") or (out.get(k) or {}).get("rolled_back_to"))]
    rc = _out(out, "\n".join(lines) or "nothing to roll back")
    return 1 if failed else rc


def cmd_delete(a):
    name = _app_for(a)
    out = {}
    if getattr(a, "cloudflare_only", False):
        return _delete_cloudflare_only(a, name)
    if getattr(a, "hostname", None):
        raise LpError("--hostname goes only with --cloudflare-only", code=2)
    if not a.yes:
        # the hosted site goes with the app; --frontend is only for a Pages project in the person's own Cloudflare (r5-deploy-delete-raw-json-and-prompt)
        what = "the %s preview of %s" % (a.branch, name) if a.branch else ("ALL of %s (its site, backend deployments, env, data and custom domains%s)"
                                                                         % (name, "; with --frontend also its Pages project in your Cloudflare" if a.frontend else ""))
        if not sys.stdin.isatty():   # a script, CI or an AI agent: nobody was asked, so nothing is deleted without --yes
            raise LpError("lp deploy delete would delete %s, and there is no terminal to ask in. Nothing was deleted. "
                          "To delete it anyway: lp deploy delete --app %s%s --yes" % (what, name, " --branch %s" % a.branch if a.branch else ""), code=2)
        if input("Delete %s? [y/N] " % what).strip().lower() not in ("y", "yes"):
            return 1
    # the service deletes only what names the app (?confirm=): asked here, or --yes
    q = "?confirm=%s" % urllib.parse.quote(name) + ("&branch=%s" % urllib.parse.quote(a.branch) if a.branch else "")
    tunnels = [] if a.branch else _tunnel_hosts(name)       # read while the app is still there
    try:
        out["backend"] = lpd("DELETE", "/v1/apps/%s%s" % (name, q))
    except LpError as e:
        if getattr(e, "http", None) == 403 and getattr(e, "said", None) and (os.environ.get("LP_MACHINE") or e.kind == "launcher_only"):
            e.args = (e.said,)                   # a workspace may not delete a whole app: the server says who can, word for word
            raise
        if getattr(e, "http", None) != 404:      # refused, or no answer: the app is (or may be) still online, so it keeps its domains
            e.args = ("%s. Its domains and everything in your Cloudflare account were left as they are." % str(e).rstrip("."),)
            raise
        out["backend"] = {"skipped": str(e)}     # no such app HERE: maybe deleted before, maybe another account or a typo
        out["not_found"] = True
    failed = []
    if not a.branch and out.get("not_found"):
        # a 404 can't tell "deleted before" from "signed in to another LogicPacks account": the same-named app of the other
        # account would lose its domains. Cloudflare stays as it is; leftovers go by name, on purpose
        out["domains_removed"] = []
        out["note"] = ("There is no app %s on this LogicPacks account, so nothing was removed in your Cloudflare. If it was deleted before "
                       "and its domains are left over: lp deploy delete --app %s --cloudflare-only --hostname <domain> --yes" % (name, name))
        sys.stderr.write("lp: %s\n" % out["note"])
    elif not a.branch:
        out["domains_removed"], failed = _cloudflare_cleanup(name, tunnels)
    if a.frontend and not a.branch and _pages_ok(a):
        try:
            _pages_delete(name)
            out["frontend"] = {"deleted": name}
        except LpError as e:
            out["frontend"] = {"skipped": str(e)[:200]}
            if getattr(e, "http", None) != 404:         # 404: the app has no Pages project
                failed.append({"what": "the Pages project %s" % name, "error": str(e)[:200]})
    if failed:
        out["failed"] = failed
    gone = (out.get("backend") or {}).get("deleted")
    if a.branch and isinstance(gone, list) and not gone:
        # nothing had that name: not a success (r2-deploy-cli-text-nits 5, r2-deploy-cli-messages-noop-delete-rollback-slots)
        raise LpError("%s has no preview %s: nothing was deleted. Its previews: lp deploy status --app %s" % (name, a.branch, name), code=1)
    _out(out, _deleted_text(name, a, out))
    if failed:
        sys.stderr.write("lp: the app %s is deleted. Domains removed from your Cloudflare account: %s. Not removed: %s. Remove these in your "
                         "Cloudflare dashboard.\n" % (name, ", ".join(out["domains_removed"]) or "none", "; ".join("%s (%s)" % (f["what"], f["error"]) for f in failed)))
        return 1
    return 0


def _deleted_text(name, a, out):
    """What lp deploy delete did, for a person (it printed the JSON, also without --json: r1-deploy-delete-raw-json-whoami-signin)."""
    if out.get("not_found"):
        return "%s: no such app on this LogicPacks account; nothing was deleted." % name
    if a.branch:
        lines = ["Deleted the %s preview of %s." % (a.branch, name)]
    else:
        lines = ["Deleted %s: its site, backend deployments, env and data." % name]
        if out.get("domains_removed"):
            lines.append("Domains removed from your Cloudflare account: %s" % ", ".join(out["domains_removed"]))
    if (out.get("frontend") or {}).get("deleted"):
        lines.append("Deleted the Pages project %s in your Cloudflare account." % out["frontend"]["deleted"])
    elif (out.get("frontend") or {}).get("skipped"):
        lines.append("Pages project: %s" % out["frontend"]["skipped"])
    return "\n".join(lines)


def _delete_cloudflare_only(a, name):
    """Only the custom domains of the app in the user's Cloudflare (DNS, tunnels, Workers). The app itself stays online."""
    if a.branch or a.frontend:
        raise LpError("--cloudflare-only removes the custom domains of the whole app; leave --branch and --frontend out", code=2)
    if not a.yes:
        if not sys.stdin.isatty() or OUT["json"]:
            raise LpError("nothing was removed: --cloudflare-only needs --yes here", code=2)
        if input("Remove all custom domains of %s from your Cloudflare account? The app stays. [y/N] " % name).strip().lower() not in ("y", "yes"):
            return 1
    on = cf_connected()
    named = [h.lower().strip(".") for h in getattr(a, "hostname", None) or []]
    if on:        # named ones: the app may be deleted already, so its record can't be asked; only a tunnel made for exactly this app and name goes
        gone, failed = _cloudflare_cleanup(name, named or _tunnel_hosts(name), only_ours=bool(named))
    else:
        gone, failed = [], []
    out = {"ok": not failed, "app": name, "app_deleted": False, "cloudflare": "connected" if on else "not_connected", "domains_removed": gone, "failed": failed}
    if named:
        out["nothing_there"] = [h for h in named if on and h not in gone and h not in [f["what"] for f in failed]]
    text = "%s: %s" % (name, "not signed in to Cloudflare here, so there was nothing to remove" if not on else
                       "removed from your Cloudflare account: %s" % (", ".join(gone) or "nothing"))
    _out(out, text + "".join("\n  not removed: %s: %s" % (f["what"], f["error"]) for f in failed) + "\nThe app itself was not deleted.")
    return 1 if failed else 0


def _pages_delete(name):
    acc = account_id()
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


def _no_backend(e):
    return getattr(e, "http", None) == 404 and "no deployment for branch" in str(e)


def _static_only(name):
    """True when the app is only a static site (nothing runs on a server): stop, start and a backend rollback do not apply."""
    try:
        return _app_row(dict(lpd("GET", "/v1/apps/%s" % name), name=name))["kind"] == "frontend"
    except LpError:
        return False


def cmd_stop_start(a):
    name = _app_for(a)
    try:
        d = lpd("POST", "/v1/apps/%s/%s?branch=%s" % (name, a.dcmd, urllib.parse.quote(a.branch or "main")))
    except LpError as e:
        if _no_backend(e) and _static_only(name):
            raise LpError("%s is a static site: nothing of it runs on a server, so there is nothing to %s. It is online until it is deleted "
                          "(lp deploy delete; in a LogicPacks workspace: Deployments on your launcher). To go back to an earlier version: "
                          "lp deploy rollback." % (name, a.dcmd), code=2)
        raise
    if a.dcmd == "stop" and not a.branch and d.get("branch") == "main" and "previews_stopped" not in d:
        d["previews_stopped"], d["previews_left"] = _stop_previews(name)     # a server from before the kill switch stopped previews too
    text = "%s: %s" % (d["branch"], d["state"])
    if d.get("previews_stopped"):
        text += "\npreviews stopped too: %s (start one with: lp deploy start --branch <name>)" % ", ".join(d["previews_stopped"])
    if d.get("previews_left"):
        text += ("\nstill running, NOT stopped: %s. They run with the app's env and secrets: lp deploy stop --branch <name> for each"
                 % ", ".join(d["previews_left"]))
    return _out(d, text)


def _stop_previews(name):
    """The kill switch on a server that stops only production: stop each preview backend that runs or sleeps, one by one.
    -> (stopped, left running). r3-deploy-stop-leaves-previews-running."""
    try:
        deps = lpd("GET", "/v1/apps/%s" % name).get("deployments") or []
    except LpError:
        return [], ["(could not list the previews: lp deploy status)"]
    stopped, left = [], []
    for x in deps:
        b = x.get("branch")
        if not b or b == "main" or x.get("state") not in ("running", "sleeping"):
            continue
        try:
            lpd("POST", "/v1/apps/%s/stop?branch=%s" % (name, urllib.parse.quote(b)))
            stopped.append(b)
        except LpError:
            left.append(b)
    return sorted(stopped), sorted(left)


def _envq(a):
    b = getattr(a, "branch", None)
    return "?branch=%s" % urllib.parse.quote(b) if b else ""


ENV_RESERVED = ("PORT", "PYTHONPATH", "HOME")      # set by LogicPacks Deploy itself (deployd env POST)


def _env_name_ok(k):
    """The server's rule for env names, said before anything is sent: a reserved name is not a "bad" one, and an empty name is
    named as empty (r2-deploy-cli-text-nits 3, r4-deploy-cli-misleading-messages 1)."""
    if not k:
        raise LpError("a KEY is missing before '=': use KEY=VALUE. Nothing was changed.", code=2)
    if k in ENV_RESERVED:
        raise LpError("%s is set by LogicPacks Deploy itself (reserved: %s); pick another name. Nothing was changed." % (k, ", ".join(ENV_RESERVED)), code=2)
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", k):
        raise LpError("%r is not an env name: letters, digits and _, not starting with a digit, at most 64. Nothing was changed." % k[:70], code=2)


def _has_branch(name, branch):
    """Is a preview of that branch deployed (backend or site)? True when it can't be told."""
    try:
        b = lpd("GET", "/v1/apps/%s" % name)
    except LpError:
        return True
    rows = (b.get("deployments") or []) + ((b.get("site") or {}).get("sites") or [])
    return any(r.get("branch") == branch for r in rows)


def _env_set_file(name, path, q=""):
    env = {}
    for line in _read(path).splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip().replace("export ", "")] = v.strip().strip('"').strip("'")
    if env:
        lpd("POST", "/v1/apps/%s/env%s" % (name, q), {"set": env, "restart": False})
        say("  env: %d value(s) from %s set on the app's box" % (len(env), path))


def cmd_env(a):
    name = _app_for(a)
    q = _envq(a)
    if a.ecmd in ("ls", "list", None):
        d = lpd("GET", "/v1/apps/%s/env%s" % (name, q))
        own = set(d.get("branch_keys") or [])
        text = "\n".join(k + ("   (this preview's own)" if k in own else "") for k in d["keys"]) or "(no env vars)"
        head = ""
        if d.get("branch"):
            head = "branch %s:\n" % d["branch"]
            if d["branch"] not in PROD and not _has_branch(name, d["branch"]):   # not as if that preview existed (r4-deploy-cli-misleading-messages 2)
                head = "branch %s (no such preview is deployed yet; these are the values it would start with):\n" % d["branch"]
        return _out(d, head + text)
    if a.ecmd == "set":
        kv = {}
        for item in a.pairs:
            if "=" not in item:
                raise LpError("use KEY=VALUE (got %r). Nothing was changed." % item[:40], code=2)
            k, v = item.split("=", 1)
            _env_name_ok(k)
            kv[k] = v
        if a.env_file:
            _env_set_file(name, a.env_file, q)
        d = lpd("POST", "/v1/apps/%s/env%s" % (name, q), {"set": kv, "restart": not a.no_restart})
    else:
        # a key that is not set: said, and the app is not restarted for nothing (r3-deploy-env-credits-error-texts, r5-deploy-delete-raw-json-and-prompt)
        have = lpd("GET", "/v1/apps/%s/env%s" % (name, q))
        known = set(have.get("keys") or []) | set(have.get("branch_keys") or [])
        missing = [k for k in a.pairs if k not in known]
        if missing and len(missing) == len(a.pairs):
            raise LpError("not set on %s%s: %s. Nothing was changed or restarted (lp deploy env ls shows the keys)."
                          % (name, " (branch %s)" % a.branch if getattr(a, "branch", None) else "", ", ".join(missing)), code=1)
        if missing:
            sys.stderr.write("lp: not set, skipped: %s\n" % ", ".join(missing))
        d = lpd("POST", "/v1/apps/%s/env%s" % (name, q), {"unset": [k for k in a.pairs if k in known], "restart": not a.no_restart})
    return _out(d, "env keys%s: %s%s%s" % (" (branch %s)" % d["branch"] if d.get("branch") else "", ", ".join(d["keys"]) or "-",
                                           ("  (restarted: %s)" % ", ".join(d["restarted"])) if d.get("restarted") else "",
                                           ("  (at their next start: %s)" % ", ".join(d["next_start"])) if d.get("next_start") else ""))


# ------------------------------------------------------------------ domains (user's own zone, user's token, on this machine)
def _zone_for(host):
    parts = host.split(".")
    for i in range(len(parts) - 1):
        z = ".".join(parts[i:])
        r = cf("GET", "/zones?name=%s" % z) or []
        if r:
            return r[0]
    return None


def _dns_existing(zone, host, target=None, replace=False):
    """The record already at `host`, if lp may overwrite it; raises when it is someone else's (another service's CNAME, an A record).
    A CNAME lp made itself (comment) or one that already points at `target` is ours. Before 1.0.32 any CNAME was overwritten
    without a word, and removed again when the add failed afterwards."""
    ex = cf("GET", "/zones/%s/dns_records?name=%s" % (zone["id"], host)) or []
    if not ex:
        return None
    r = ex[0]
    if r["type"] != "CNAME":
        raise LpError("%s already has an %s record in your zone %s. Nothing was changed. Remove that record in Cloudflare DNS first, or "
                      "use another name." % (host, r["type"], zone["name"]))
    if not replace and r.get("comment") != "logicpacks deploy" and (not target or r.get("content") != target):
        raise LpError("%s already points to %s in your zone %s. Nothing was changed. Run again with --replace to point it at your app "
                      "instead (that record is replaced)." % (host, r.get("content"), zone["name"]))
    return r


def _dns_upsert(zone, host, target, replace=False):
    r = _dns_existing(zone, host, target, replace)
    body = {"type": "CNAME", "name": host, "content": target, "proxied": True, "comment": "logicpacks deploy"}
    if r:
        return cf("PUT", "/zones/%s/dns_records/%s" % (zone["id"], r["id"]), body)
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


def _res_name(name, host, n):
    """lpd-<app>-<host> plus a short hash of exactly this app and host: "shop" + admin.x.com and "shop-admin" + x.com, or two long
    hostnames cut at the same place, used to get one name and so one tunnel or Worker (the second add took the first one over)."""
    import hashlib
    base = "lpd-%s-%s" % (name, re.sub(r"[^a-z0-9-]", "-", host))
    return "%s-%s" % (base[:n - 9].rstrip("-"), hashlib.sha256(("%s/%s" % (name, host)).encode()).hexdigest()[:8])


def _tunnel_name(name, host):
    return _res_name(name, host, 60)


def _tunnel_name_old(name, host):      # lp 1.0.31 and older; still found and removed, never made
    return ("lpd-%s-%s" % (name, re.sub(r"[^a-z0-9-]", "-", host)))[:60]


def _tunnels_for(acc, name, host):
    """This app's tunnels for exactly this host: the hashed name, or an old-style name whose own settings route this host."""
    ts = cf("GET", "/accounts/%s/cfd_tunnel?name=%s&is_deleted=false" % (acc, _tunnel_name(name, host))) or []
    for t in cf("GET", "/accounts/%s/cfd_tunnel?name=%s&is_deleted=false" % (acc, _tunnel_name_old(name, host))) or []:
        try:
            ing = ((cf("GET", "/accounts/%s/cfd_tunnel/%s/configurations" % (acc, t["id"])) or {}).get("config") or {}).get("ingress") or []
        except LpError:
            continue
        if any((r.get("hostname") or "").lower() == host for r in ing):
            ts.append(t)
    return ts


WORKER_JS = """// LogicPacks: your domain in front of your LogicPacks app (made by `lp deploy domain add`; remove: lp deploy domain rm)
export default {
  async fetch(req, env) {
    const u = new URL(req.url), host = u.host;
    if (u.protocol === "http:") { u.protocol = "https:"; return Response.redirect(u.toString(), 308); }
    u.protocol = "https:"; u.hostname = env.ORIGIN; u.port = "";
    const h = new Headers(req.headers);
    h.set("X-Forwarded-Host", host);
    if (env.EDGE_KEY) { h.set("X-LP-Edge", env.EDGE_KEY); h.set("X-LP-Visitor", req.headers.get("CF-Connecting-IP") || ""); }
    const r = await fetch(u.toString(), {method: req.method, headers: h, body: req.body, redirect: "manual"});
    const out = new Response(r.body, r);
    out.headers.delete("Strict-Transport-Security");
    const loc = out.headers.get("Location");
    if (loc) out.headers.set("Location", loc.split("https://" + env.ORIGIN).join("https://" + host));
    return out;
  }
};
"""


def _worker_name(name, host):
    return _res_name(name, host, 63)


def _worker_names(name, host):          # the hashed name and the one lp 1.0.31 and older gave
    return (_worker_name(name, host), ("lpd-%s-%s" % (name, re.sub(r"[^a-z0-9-]", "-", host)))[:63].strip("-"))


def _app_origin(name):
    """The app's own host on LogicPacks (<app>-<handle>.<apps domain>): site or backend, production."""
    d = lpd("GET", "/v1/apps/%s" % name)
    for st in ((d.get("site") or {}).get("sites") or []):
        if st.get("branch") in PROD:
            return st["url"].split("/")[2]
    for dep in d.get("deployments") or []:
        if dep.get("branch") in PROD:
            return dep["url"].split("/")[2]
    raise LpError("%s has no production deploy yet: run `lp deploy` first" % name)


def _worker_domains(acc, name=None):
    """The custom domains of one app: by the whole Worker name, or the app "shop" would also match those of "shop-admin"."""
    ds = [d for d in cf("GET", "/accounts/%s/workers/domains" % acc) or [] if (d.get("service") or "").startswith("lpd-")]
    return [d for d in ds if d["service"] in _worker_names(name, d.get("hostname") or "")] if name else ds


def _multipart(parts):
    import secrets
    b = "----lp%s" % secrets.token_hex(8)
    out = io.BytesIO()
    for fname, ctype, data, fn in parts:
        out.write(("--%s\r\nContent-Disposition: form-data; name=\"%s\"%s\r\nContent-Type: %s\r\n\r\n" % (
            b, fname, '; filename="%s"' % fn if fn else "", ctype)).encode())
        out.write(data if isinstance(data, bytes) else data.encode())
        out.write(b"\r\n")
    out.write(("--%s--\r\n" % b).encode())
    return out.getvalue(), "multipart/form-data; boundary=" + b


def _cf_raw(method, path, raw, ctype):
    code, d = http(method, CF + path, None, {"Authorization": "Bearer " + cf_token(), "Content-Type": ctype}, raw=raw)
    if not d.get("success", code < 300):
        msg = "; ".join("%s %s" % (e.get("code"), e.get("message")) for e in d.get("errors") or []) or str(d)[:300]
        e = LpError("Cloudflare %s %s: %s" % (method, path.split("?")[0], msg))
        e.http = code
        raise e
    return d.get("result")


REGISTRARS = (   # where the nameservers are changed, by the nameservers a domain has now
    ("domaincontrol.com", "GoDaddy", "GoDaddy > My Products > your domain > DNS > Nameservers > Change > \"I'll use my own nameservers\", "
                                     "enter the two Cloudflare nameservers, Save"),
    ("registrar-servers.com", "Namecheap", "Namecheap > Domain List > Manage (your domain) > Nameservers > \"Custom DNS\", enter the two "
                                           "Cloudflare nameservers, click the green tick"),
    ("namecheaphosting.com", "Namecheap", "Namecheap > Domain List > Manage (your domain) > Nameservers > \"Custom DNS\", enter the two "
                                          "Cloudflare nameservers, click the green tick"),
)
WAIT_EVERY = 180          # seconds between checks while nameservers or a DNS record change
WAIT_MAX = 48 * 3600


def _apex(host):
    return ".".join(host.split(".")[-2:])


def _doh(name, typ):
    """Public DNS (Cloudflare's resolver over HTTPS): [answer data]. [] when there is none or it can't be asked."""
    try:
        c, d = http("GET", "https://cloudflare-dns.com/dns-query?name=%s&type=%s" % (urllib.parse.quote(name), typ),
                    headers={"Accept": "application/dns-json"}, timeout=10)
    except LpError:
        return []
    return [str(x.get("data", "")).rstrip(".").lower() for x in (d.get("Answer") or []) if c == 200]


def _ns_now(host):
    return sorted(set(_doh(_apex(host), "NS")))


def _registrar(ns):
    for suffix, name, steps in REGISTRARS:
        if any(n.endswith(suffix) for n in ns):
            return name, steps
    return None, "at the company where you bought the domain: its DNS or Nameservers settings, set custom nameservers to the two Cloudflare nameservers"


def _host_now(host):
    """What a hostname answers today, in words: public DNS and one HTTPS request (a dead Cloudflare Tunnel shows error 1033 / 530)."""
    out = {"cname": _doh(host, "CNAME"), "a": _doh(host, "A")[:4], "status": None, "says": ""}
    try:
        c, d = http("GET", "https://%s/" % host, timeout=12)
        out["status"] = c
        body = (d.get("text") or d.get("error") or "") if isinstance(d, dict) else ""
        if c == 530 or "1033" in body[:400]:
            out["says"] = "Cloudflare error 1033: a Cloudflare Tunnel that is down (nothing answers behind it)"
        elif c >= 500:
            out["says"] = "an error page (%d)" % c
        else:
            out["says"] = "a working site (%d)" % c
    except LpError as e:
        out["says"] = "no answer (%s)" % str(e)[:80]
    return out


def _zone_of(host):
    """(zone, why): the zone in a connected Cloudflare account, else None and a sentence + steps (another account, NS elsewhere)."""
    z = _zone_for(host)
    if z and z.get("status") in (None, "active"):
        return z, None
    ns = _ns_now(host)
    apex = _apex(host)
    acc_name = (_CFS.get("account") or {}).get("name") or account_id()
    if z:     # added to Cloudflare, nameservers not moved yet
        reg, steps = _registrar(ns)
        want = z.get("name_servers") or []
        return None, {"state": "nameservers", "zone": apex, "account": (z.get("account") or {}).get("name") or acc_name, "ns_now": ns,
                      "ns_want": want, "registrar": reg,
                      "message": "%s is in your Cloudflare account %s but not active yet: its nameservers are still %s. Change them to %s. %s. "
                                 "It takes from minutes to a few hours; `lp deploy domain add %s --wait` checks every %d minutes and finishes then."
                                 % (apex, (z.get("account") or {}).get("name") or acc_name, ", ".join(ns) or "unknown", " and ".join(want) or
                                    "the two Cloudflare shows", steps, host, WAIT_EVERY // 60)}
    if ns and all(n.endswith(".ns.cloudflare.com") for n in ns):
        return None, {"state": "other_account", "zone": apex, "account": acc_name, "ns_now": ns,
                      "message": "%s is on Cloudflare, but in another Cloudflare account than the one signed in here (%s). Either sign in "
                                 "with the account that has it (`lp cloudflare login --force`), or ask its owner to add you as a member "
                                 "(Cloudflare > Manage Account > Members, with Workers and DNS rights), then run this again." % (apex, acc_name)}
    reg, steps = _registrar(ns)
    return None, {"state": "not_on_cloudflare", "zone": apex, "account": acc_name, "ns_now": ns, "registrar": reg,
                  "message": "%s is not on Cloudflare yet (its DNS is at %s). 1) Add it to your Cloudflare account %s (free plan is fine): "
                             "https://dash.cloudflare.com/?to=/:account/add-site , enter %s. 2) Change its nameservers %s. "
                             "3) Run `lp deploy domain add %s --wait`: it checks every %d minutes and finishes when Cloudflare says Active."
                             % (apex, reg or (", ".join(ns) or "another provider"), acc_name, apex, steps, host, WAIT_EVERY // 60)}


def _zone_hint(host, acc_name):     # older callers
    return _zone_of(host)[1]["message"]


def _wait_zone(host, first):
    """Every WAIT_EVERY seconds: is the zone active in a connected account? Events for agents; the zone when it is."""
    t0, why = time.time(), first
    while True:
        ev = {"event": "waiting", "state": why["state"], "hostname": host, "ns_now": why.get("ns_now"), "ns_want": why.get("ns_want"),
              "message": why["message"], "next_check_s": WAIT_EVERY}
        _out(ev, "  waiting: %s (next check in %d min)" % (why["state"], WAIT_EVERY // 60))
        time.sleep(WAIT_EVERY)
        z, why = _zone_of(host)
        if z:
            return z
        if time.time() - t0 > WAIT_MAX:
            raise LpError("%s still isn't active on Cloudflare after %d hours. %s" % (_apex(host), WAIT_MAX // 3600, why["message"]))


def _edge_key(name):
    """This app's key for its Worker (the router then believes the visitor address the Worker sends). None on an older server."""
    try:
        return (lpd("GET", "/v1/apps/%s/domains/edge-key" % name) or {}).get("key")
    except LpError:
        return None


def _record(name, host, edge):
    """Tell our server (domain ls, app and workspace deletion). An older server refuses: fine, Cloudflare still has it."""
    try:
        lpd("POST", "/v1/apps/%s/domains" % name, {"hostname": host, "edge": edge})
        return True
    except LpError:
        return False


def _unrecord(name, host):
    try:
        lpd("DELETE", "/v1/apps/%s/domains/%s" % (name, host))
    except LpError:
        pass


def _recorded(name):
    """The domains our server has for this app through a Worker or route (status "edge")."""
    try:
        return [d for d in lpd("GET", "/v1/apps/%s/domains" % name) or [] if isinstance(d, dict) and d.get("status") == "edge"]
    except LpError:
        return []


def _upload_worker(acc, wn, origin, key):
    binds = [{"type": "plain_text", "name": "ORIGIN", "text": origin}]
    if key:
        binds.append({"type": "secret_text", "name": "EDGE_KEY", "text": key})
    meta = {"main_module": "worker.js", "compatibility_date": "2025-01-01", "bindings": binds}
    raw, ct = _multipart([("metadata", "application/json", json.dumps(meta), None),
                          ("worker.js", "application/javascript+module", WORKER_JS, "worker.js")])
    _cf_raw("PUT", "/accounts/%s/workers/scripts/%s" % (acc, wn), raw, ct)
    try:
        cf("POST", "/accounts/%s/workers/scripts/%s/subdomain" % (acc, wn), {"enabled": False})
    except LpError:
        pass


def _attach(acc, z, host, wn):
    return cf("PUT", "/accounts/%s/workers/domains" % acc, {"hostname": host, "service": wn, "zone_id": z["id"], "environment": "production"})


def _taken(e):
    return "100117" in str(e) or "already has externally managed" in str(e)


def _ask(q, a):
    """yes/no: --replace says yes; without a terminal (agents, --json) there is nobody to ask, so no."""
    if getattr(a, "replace", False):
        return True
    if OUT["json"] or not sys.stdin.isatty():
        return False
    return input(q + " [y/N] ").strip().lower() in ("y", "yes")


def _records_at(z, host):
    """The DNS records at host, or None when this sign-in may not read DNS (wrangler's sign-in has no DNS rights)."""
    try:
        return [r for r in cf("GET", "/zones/%s/dns_records?name=%s" % (z["id"], host)) or [] if r.get("name", host) == host]
    except LpError:
        return None


def _takeover(a, acc, z, host, wn):
    """host already has a DNS record. Show what it answers, ask, replace it with the Worker, and put it back if attaching fails."""
    now = _host_now(host)
    recs = _records_at(z, host)
    shown = ", ".join("%s -> %s" % (r["type"], r.get("content")) for r in recs) if recs else (
        "CNAME -> %s" % now["cname"][0] if now["cname"] else "a record")
    head = "%s already has a DNS record in your zone %s: %s. Right now it answers: %s." % (host, z["name"], shown, now["says"])
    _out({"event": "existing", "hostname": host, "zone": z["name"], "records": [{"type": r["type"], "content": r.get("content")} for r in recs or []],
          "answers": now["says"], "status": now["status"]}, "  " + head)
    if not _ask("Replace it with your app? (the old record is removed)", a):
        raise LpError("%s Nothing was changed. To point it at your app, run again and say yes, or add --replace." % head)
    if recs is not None:      # a sign-in with DNS rights: remove and attach at once (a second or two)
        gone = []
        for r in recs:
            if r["type"] in ("CNAME", "A", "AAAA"):
                cf("DELETE", "/zones/%s/dns_records/%s" % (z["id"], r["id"]))
                gone.append(r)
        for i in range(5):
            try:
                return _attach(acc, z, host, wn)
            except LpError as e:
                if i == 4:
                    for r in gone:     # the old record back: the host answers as before
                        try:
                            cf("POST", "/zones/%s/dns_records" % z["id"], {k: r[k] for k in ("type", "name", "content", "proxied", "ttl", "comment") if k in r})
                        except LpError:
                            pass
                    raise LpError("%s could not be attached (%s); the old record was put back." % (host, str(e)[:200]))
                time.sleep(1)
    # this sign-in can't change DNS: the person removes the record, we attach right after
    link = "https://dash.cloudflare.com/%s/%s/dns/records" % (acc, z["name"])
    steps = ("Your Cloudflare sign-in here can't change DNS records. Open %s , find the record for %s (%s), click Edit > Delete. "
             "This command attaches your app within seconds after that." % (link, host, shown))
    _out({"event": "waiting", "state": "dns_record", "hostname": host, "url": link, "message": steps}, "  " + steps)
    t0 = time.time()
    while time.time() - t0 < 1800:
        try:
            return _attach(acc, z, host, wn)
        except LpError as e:
            if not _taken(e):
                raise
        time.sleep(5)
    raise LpError("%s still has its old record after 30 minutes. Nothing was changed. %s" % (host, steps))


def _check_200(host, secs=150):
    t0 = time.time()
    while True:
        try:
            c, _ = http("GET", "https://%s/" % host, timeout=15)
            if c < 400:
                return c
        except LpError:
            c = None
        if time.time() - t0 > secs:
            return c
        time.sleep(10)


def _adopt(a, acc, acc_name, name, host):
    """A domain set up by hand (a Worker route or a Workers Custom Domain) recorded for this app. Nothing changes in Cloudflare."""
    z, why = _zone_of(host)
    if not z:
        raise LpError(why["message"])
    hit = None
    for r in cf("GET", "/zones/%s/workers/routes" % z["id"]) or []:
        pat = (r.get("pattern") or "").split("/")[0].lower()
        if pat in (host, "*" + host) or (pat.startswith("*.") and host.endswith(pat[1:])):
            hit = {"kind": "route", "worker": r.get("script"), "route": r.get("pattern")}
            break
    if not hit:
        for d in cf("GET", "/accounts/%s/workers/domains?hostname=%s" % (acc, host)) or []:
            if d.get("hostname") == host:
                hit = {"kind": "worker", "worker": d.get("service"), "route": None}
                break
    if not hit:
        raise LpError("%s has no Worker route or Worker domain in your zone %s, so there is nothing to adopt. To put your app on it: "
                      "lp deploy domain add %s" % (host, z["name"], host))
    zacc = z.get("account") or {"id": acc, "name": acc_name}
    edge = dict(hit, zone=z["name"], zone_id=z["id"], account={"id": zacc.get("id"), "name": zacc.get("name")}, adopted=True)
    rec = _record(name, host, edge)
    msg = ("%s: recorded for %s (%s %s%s, zone %s, Cloudflare account %s). Nothing was changed in Cloudflare.%s" % (
        host, name, "Worker route" if hit["kind"] == "route" else "Worker domain", hit["worker"], " on " + hit["route"] if hit["route"] else "",
        z["name"], zacc.get("name"), "" if rec else " (LogicPacks could not record it yet: older server; run this again later)"))
    return _out({"ok": True, "hostname": host, "kind": hit["kind"], "worker": hit["worker"], "route": hit["route"], "zone": z["name"],
                 "account": zacc, "adopted": True, "recorded": rec, "message": msg}, msg)


def _wake_hint(a, name):
    """A domain on a backend that sleeps: its visitors would wait for it to wake. Asked once (terminal), else said with the command."""
    try:
        d = lpd("GET", "/v1/apps/%s" % name)
    except LpError:
        return None
    if d.get("always_on") or not any(x.get("branch") in PROD for x in d.get("deployments") or []):
        return None
    per_day = int(round((_num(d.get("credits_per_hour_awake")) or 1) * 24))
    q = ("your domain's visitors would wait for the app to wake (it sleeps after 10 min idle); make it always-on? (~%d credits a day)"
         % per_day)
    out = {"event": "always_on_suggested", "app": name, "credits_per_day": per_day, "command": "lp deploy settings --app %s --always-on" % name}
    if not OUT["json"] and sys.stdin.isatty() and not getattr(a, "_inner", False):
        if input(q[0].upper() + q[1:] + " [y/N] ").strip().lower() in ("y", "yes"):
            lpd("POST", "/v1/apps/%s/settings" % name, {"always_on": True})
            say("  %s is always-on now." % name)
            return dict(out, done=True)
        return dict(out, done=False)
    _out(out, "  Note: %s. Run: %s" % (q.replace("; make it always-on?", "; to keep it awake"), out["command"]))
    return dict(out, done=False)


def cmd_domain_worker(a, name, host):
    """Your domain on your LogicPacks app, in YOUR Cloudflare account (your own sign-in, no token, no LogicPacks zone):
    a small Worker on the domain passes requests to <app>-<you>.<apps domain>. Cloudflare makes the DNS record and the
    certificate (Workers Custom Domain), so the domain must be a zone in your account."""
    cf_token()
    acc = account_id()
    acc_name = (_CFS.get("account") or {}).get("name") or acc
    if a.dcmd2 == "ls":
        doms = [{"hostname": d["hostname"], "worker": d["service"], "zone": d.get("zone_name"), "kind": "worker", "recorded": False}
                for d in _worker_domains(acc, name)]
        have = {d["hostname"]: d for d in doms}
        for r in _recorded(name):
            if r["hostname"] in have:
                have[r["hostname"]]["recorded"] = True
                continue
            doms.append({"hostname": r["hostname"], "worker": r.get("worker"), "zone": r.get("zone"), "kind": r.get("kind") or "worker",
                         "route": r.get("route"), "adopted": bool(r.get("adopted")), "account_name": r.get("account_name"), "recorded": True})
        return _out({"app": name, "account": {"id": acc, "name": acc_name}, "domains": doms},
                    "\n".join("%s  (%s %s, zone %s%s)" % (d["hostname"], "route" if d["kind"] == "route" else "Worker", d["worker"], d["zone"],
                                                         ", adopted" if d.get("adopted") else "") for d in doms) or "(no custom domains)")
    if not re.match(r"^([a-z0-9-]+\.)+[a-z]{2,}$", host):
        raise LpError("give a hostname like www.example.com or example.com")
    if a.dcmd2 == "adopt":
        return _adopt(a, acc, acc_name, name, host)
    wn = _worker_name(name, host)
    if a.dcmd2 == "rm":
        gone = []
        for d in cf("GET", "/accounts/%s/workers/domains?hostname=%s" % (acc, host)) or []:
            if d.get("hostname") == host and (d.get("service") or "").startswith("lpd-"):
                cf("DELETE", "/accounts/%s/workers/domains/%s" % (acc, d["id"]))
                gone.append(d["service"])
        left = {d.get("service") for d in cf("GET", "/accounts/%s/workers/domains" % acc) or []} if gone else set()
        for w in (set(gone) or {wn}) - left:      # an old shared Worker name that another domain still uses stays
            try:
                cf("DELETE", "/accounts/%s/workers/scripts/%s?force=true" % (acc, w))
            except LpError:
                pass
        _unrecord(name, host)
        return _out({"ok": True, "removed": host, "hostname": host, "status": "removed"}, "removed %s (and its Worker) from your Cloudflare" % host)
    if a.dcmd2 == "check":
        ds = [d for d in cf("GET", "/accounts/%s/workers/domains?hostname=%s" % (acc, host)) or [] if d.get("hostname") == host]
        live = False
        try:
            c, _ = http("HEAD", "https://%s/" % host, timeout=15)
            live = c < 500
        except LpError:
            pass
        st = "active" if ds and live else "pending" if ds else "missing"
        out = {"hostname": host, "status": st, "worker": ds[0]["service"] if ds else None, "url": "https://" + host}
        text = "%s: %s" % (host, {"active": "live at https://" + host, "pending": "attached; the certificate can take a few minutes",
                                  "missing": "not attached (lp deploy domain add %s)" % host}[st])
        if st != "active":
            now = _host_now(host)
            out["answers"] = now["says"]
            text += ". It answers now: %s" % now["says"]
        return _out(out, text)
    # add
    origin = _app_origin(name)
    z, why = _zone_of(host)
    if not z:
        if not getattr(a, "wait", False):
            raise LpError(why["message"])
        z = _wait_zone(host, why)
    zacc = z.get("account") or {"id": acc, "name": acc_name}
    say("  %s -> %s through a Worker in Cloudflare account %s (it holds the zone %s) ..." % (host, origin, zacc.get("name"), z["name"]))
    _upload_worker(acc, wn, origin, _edge_key(name))
    took_over = False
    try:
        try:
            _attach(acc, z, host, wn)
        except LpError as e:
            if not _taken(e):
                raise
            _takeover(a, acc, z, host, wn)
            took_over = True
    except (LpError, KeyboardInterrupt):
        try:
            cf("DELETE", "/accounts/%s/workers/scripts/%s?force=true" % (acc, wn))
        except LpError:
            pass
        raise
    rec = _record(name, host, {"kind": "worker", "worker": wn, "zone": z["name"], "zone_id": z["id"],
                               "account": {"id": zacc.get("id"), "name": zacc.get("name")}, "adopted": False})
    code = _check_200(host) if (took_over or getattr(a, "wait", False)) else None
    st = "active" if code and code < 400 else "pending"
    msg = ("%s -> your app (%s), through Worker %s in your Cloudflare account %s. Cloudflare made the DNS record; the certificate "
           "takes a minute or two. Check: lp deploy domain check %s" % (host, origin, wn, zacc.get("name"), host))
    if code:
        msg += ". https://%s answers %s now" % (host, code)
    res = {"ok": True, "hostname": host, "kind": "worker", "target": origin, "worker": wn, "zone": z["name"],
           "account": {"id": zacc.get("id"), "name": zacc.get("name")}, "status": st, "dns_auto": True, "dns": [], "replaced": took_over,
           "recorded": rec, "url": "https://" + host, "message": msg}
    if not getattr(a, "_inner", False):
        w = _wake_hint(a, name)
        if w:
            res["always_on"] = w["done"]
    www = "www." + host
    if host == _apex(host) and not getattr(a, "_inner", False):
        want = getattr(a, "www", None)
        if want is None and not OUT["json"] and sys.stdin.isatty():
            want = input("Also put %s on your app? [Y/n] " % www).strip().lower() not in ("n", "no")
        if want:
            _out(res, msg)
            b = argparse.Namespace(**dict(vars(a), _inner=True))
            return cmd_domain_worker(b, name, www)
    return _out(res, msg)


def cmd_domain_hosted(a, name, host):
    """A custom domain on our zone (Cloudflare for SaaS): one CNAME (and a TXT when asked) at your DNS, no token."""
    if a.dcmd2 == "ls":
        d = lpd("GET", "/v1/apps/%s/domains" % name)
        return _out({"domains": d}, "\n".join("%s  %s" % (x["hostname"], x["status"]) for x in d) or "(no custom domains)")
    if not re.match(r"^([a-z0-9-]+\.)+[a-z]{2,}$", host):
        raise LpError("give a hostname like www.example.com")
    if a.dcmd2 == "rm":
        d = lpd("DELETE", "/v1/apps/%s/domains/%s" % (name, host))
        return _out(d, "removed %s" % host)
    d = lpd("POST", "/v1/apps/%s/domains" % name, {"hostname": host}) if a.dcmd2 == "add" else lpd("GET", "/v1/apps/%s/domains/%s" % (name, host))
    lines = ["%s: %s" % (host, d["status"])]
    if d["status"] != "active":
        lines.append("Add at your DNS provider (DNS only / grey cloud if it is on Cloudflare):")
        lines += ["  %-6s %s  ->  %s" % (r["type"], r["name"], r["value"]) for r in d.get("dns") or []]
        lines.append("We check every few minutes; `lp deploy domain check %s` shows the state." % host)
    else:
        lines.append("live at https://%s" % host)
    return _out(d, "\n".join(lines))


def cmd_domain(a):
    root = _root(a)
    name = app_name(root, a, load_conf(root))
    if a.dcmd2 == "adopt" or not (getattr(a, "cloudflare", False) or load_conf(root).get("frontend_on") == "cloudflare" or getattr(a, "backend", False)
                                  and secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"])):
        return cmd_domain_worker(a, name, (a.hostname or "").lower().strip("."))
    if a.dcmd2 == "check":
        raise LpError("check is for domains on LogicPacks hosting; with --cloudflare look in your Cloudflare dashboard")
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
        dns_auto, dns = False, [{"type": "CNAME", "name": host, "value": sub}]
        if z:
            try:
                _dns_upsert(z, host, sub, replace=bool(getattr(a, "replace", False)))
                dns_auto = True
            except LpError:
                dns_auto = bool([r for r in cf("GET", "/zones/%s/dns_records?name=%s" % (z["id"], host)) or [] if sub in r.get("content", "")])
        if dns_auto:
            msg = "%s -> %s (frontend). DNS record in your zone %s; Cloudflare issues the certificate in a few minutes." % (host, sub, z["name"])
        elif z:
            msg = ("%s attached to the Pages project. Add this record in your Cloudflare DNS for %s (proxied, orange cloud): "
                   "CNAME %s -> %s" % (host, z["name"], host, sub))
        else:
            msg = ("%s attached to the Pages project. Your DNS is not in this Cloudflare account: add a CNAME %s -> %s at your DNS "
                   "provider (if that DNS is on another Cloudflare account, make the record DNS only / grey cloud)." % (host, host, sub))
        return _out({"ok": True, "hostname": host, "kind": "pages", "target": sub, "dns_auto": dns_auto, "status": "active" if dns_auto else "pending",
                     "dns": [] if dns_auto else dns, "url": "https://" + host, "message": msg}, msg)
    if _CFS.get("src") == "oauth" and backend:   # the user's own sign-in (no DNS/tunnel rights): a Worker on their domain in front of the app
        return cmd_domain_worker(a, name, host)
    if a.dcmd2 == "add":
        z = _zone_for(host)
        if not z:
            raise LpError("backend custom domains need the domain's DNS in your Cloudflare account (add the zone first)")
        _dns_existing(z, host, replace=bool(getattr(a, "replace", False)))     # before a tunnel is made: nothing to undo when the name is taken
        tn = _tunnel_name(name, host)
        ex = _tunnels_for(acc, name, host)
        tn = ex[0].get("name") or tn if ex else tn
        t = ex[0] if ex else cf("POST", "/accounts/%s/cfd_tunnel" % acc, {"name": tn, "config_src": "cloudflare"})
        cf("PUT", "/accounts/%s/cfd_tunnel/%s/configurations" % (acc, t["id"]),
           {"config": {"ingress": [{"hostname": host, "service": "http://localhost:8000"}, {"service": "http_status:404"}]}})
        run_token = cf("GET", "/accounts/%s/cfd_tunnel/%s/token" % (acc, t["id"]))
        _dns_upsert(z, host, "%s.cfargotunnel.com" % t["id"], replace=bool(getattr(a, "replace", False)))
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


def _tunnel_rm(acc, name, host, target="cfargotunnel.com"):
    tn = _tunnel_name(name, host)
    _dns_rm(host, target)
    for t in _tunnels_for(acc, name, host):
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
        else:
            raise LpError("the tunnel %s could not be deleted" % tn)


def _tunnel_hosts(name):
    """The app's backend domains that run through tunnels in the user's account. Changes nothing."""
    if not secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]):   # nothing to remove without the user's token: skip the extra round trip
        return []
    try:
        return lpd("GET", "/v1/apps/%s" % name).get("domains") or []
    except LpError as e:
        if getattr(e, "http", None) == 404:
            return []
        raise


def _cloudflare_cleanup(name, tunnels, only_ours=False):
    """This app's custom domains in the user's Cloudflare: tunnels with their DNS, and Workers. (removed, [{what, error}])"""
    gone, failed = [], []
    if not cf_connected():
        return gone, failed

    def each(host, fn):
        try:
            fn()
            gone.append(host)
        except LpError as e:
            failed.append({"what": host, "error": str(e)[:200]})

    def worker(acc, d):
        cf("DELETE", "/accounts/%s/workers/domains/%s" % (acc, d["id"]))
        if any(x["service"] == d["service"] and x["id"] != d["id"] for x in every):
            return                       # "shop" + admin-x.com and "shop-admin" + x.com share one Worker name: the other one still needs it
        try:
            cf("DELETE", "/accounts/%s/workers/scripts/%s?force=true" % (acc, d["service"]))
        except LpError:
            pass                         # without its domain the script serves nobody
    try:
        cf_token(login=False)
        acc = account_id()
        for h in tunnels:
            if only_ours:
                try:
                    ids = [t["id"] for t in _tunnels_for(acc, name, h)]
                except LpError as e:
                    failed.append({"what": h, "error": str(e)[:200]})
                    continue
                if not ids:
                    continue                 # not a tunnel of this app: its DNS record is somebody else's business
                each(h, lambda: _tunnel_rm(acc, name, h, ids[0] + ".cfargotunnel.com"))
            else:
                each(h, lambda: _tunnel_rm(acc, name, h))
        every = _worker_domains(acc)
        for d in every:
            if d["service"] in _worker_names(name, d.get("hostname") or ""):
                each(d["hostname"], lambda: worker(acc, d))
    except LpError as e:
        failed.append({"what": "custom domains that could not be looked up", "error": str(e)[:200]})
    return gone, failed


# ------------------------------------------------------------------ CI
WORKFLOW_KEY = """# LogicPacks Deploy: main -> production, every other branch -> a preview; deleting a branch removes its preview.
# One secret: LOGICPACKS_API_KEY (a LogicPacks key with "Workspaces and apps", from logicpacks.io/access?tab=keys).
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
      - run: logicpacks deploy --app %(app)s --branch "$LP_BRANCH"
        env:
          LP_BRANCH: ${{ github.ref_name }}
          LOGICPACKS_API_KEY: ${{ secrets.LOGICPACKS_API_KEY }}
          LP_MASTER_BACKEND: file
  cleanup-preview:
    if: github.event_name == 'delete' && github.event.ref_type == 'branch'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install "%(pip)s"
      - run: logicpacks deploy delete --app %(app)s --branch "$LP_BRANCH" --yes || true
        env:
          LP_BRANCH: ${{ github.event.ref }}
          LOGICPACKS_API_KEY: ${{ secrets.LOGICPACKS_API_KEY }}
          LP_MASTER_BACKEND: file
"""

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
      - run: logicpacks deploy --app %(app)s --branch "$LP_BRANCH"
        env:
          LP_BRANCH: ${{ github.ref_name }}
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
      - run: logicpacks deploy delete --app %(app)s --branch "$LP_BRANCH" --yes || true
        env:
          LP_BRANCH: ${{ github.event.ref }}
          LPD_TOKEN: ${{ secrets.LOGICPACKS_DEPLOY_TOKEN }}
          LP_MASTER_BACKEND: file
"""


OLD_CI = re.compile(r"run:\s*logicpacks deploy\b[^\n]*\$\{\{\s*github\.")


def old_ci_note(root):
    """A logicpacks-deploy.yml from lp <= 1.0.45 put ${{ github.ref_name }} straight into its shell lines, so a branch named
    with $(...) ran commands on the runner that holds the deploy secret. The sentence that says so (None when the file is new or absent)."""
    try:
        with open(os.path.join(root, ".github", "workflows", "logicpacks-deploy.yml")) as f:
            if not OLD_CI.search(f.read()):
                return None
    except (OSError, UnicodeDecodeError):
        return None
    return ("your .github/workflows/logicpacks-deploy.yml is from an older lp: it puts the branch name straight into a shell line, so "
            "anyone who can push a branch could run commands in your CI. Run `lp deploy ci` again and commit the new file.")


def cmd_ci(a):
    root = _root(a)
    name = app_name(root, a, load_conf(root))
    if not (getattr(a, "cloudflare", False) or load_conf(root).get("frontend_on") == "cloudflare"):
        return cmd_ci_key(a, root, name)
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
    lines = ["wrote %s" % _rel(p, root), ""]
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


KEYS_PAGE = "https://logicpacks.io/access?tab=keys"
# What the server says about a key (the field "kind" of GET /v1/me, never its sentence) -> why it can't be the repo's key.
KEY_NO = {
    "ai_only": "it is the AI key of a workspace: it can't deploy, and it ends when the workspace stops",
    "inside_only": "it only works inside its own workspace",
    "service_off": "\"Workspaces and apps\" is switched off for it",
    "invalid_token": "it is not valid (any more)",
    "key_expired": "it has expired",
    "account_blocked": "its account is blocked",
    "no_account": "its account has no workspaces or apps yet: open https://logicpacks.io/m once, then try again",
    "key_day_limit": "it has reached its limit for today, so it can't be checked now: try again tomorrow, or raise its limit",
}


def _workspace_ai_key():
    """The AI key this workspace has right now; None on a person's computer."""
    try:
        with open(os.path.join(os.environ.get("LPM_RUN", "/lpm-run"), "ai")) as f:
            m = re.search(r"^(?:export )?LOGICPACKS_API_KEY=[\"']?([^\s\"']+)", f.read(), re.M)
    except OSError:
        return None
    return m.group(1) if m else None


def ci_key(repo):
    """The person's own LogicPacks key for a repo secret, checked with the server first: one that can't deploy is never saved."""
    how = "Make one with only \"Workspaces and apps\" on %s, then run: gh secret set LOGICPACKS_API_KEY%s" % (KEYS_PAGE, repo)
    env, stored, box = os.environ.get("LOGICPACKS_API_KEY"), None, _workspace_ai_key()
    try:
        stored = _vault().get("LOGICPACKS_API_KEY")
    except Exception:
        pass
    inside = bool(os.environ.get("LP_MACHINE"))      # there the environment has the workspace's AI key
    key = next((k for k in ((stored, env) if inside else (env, stored)) if k and k != box), None)
    if not key:
        raise LpError("The workflow file is written, but no secret was saved: %s. %s" % (
            "this workspace has only its own AI key, which can't deploy" if inside else "there is no LogicPacks key on this computer", how))
    try:
        code, d = http("GET", API + "/v1/me", None, {"Authorization": "Bearer " + key}, timeout=30)
    except LpError:
        code, d = 0, {}
    d = d if isinstance(d, dict) else {}
    if code == 200 and d.get("handle"):
        return key
    why = KEY_NO.get(d.get("kind")) if 400 <= code < 500 else None
    if not why:
        raise LpError("The workflow file is written, but no secret was saved: the key on this computer could not be checked%s. Run the same command again later."
                      % (" (the server said %d)" % code if code else ": no answer from the server"))
    raise LpError("The workflow file is written, but no secret was saved. The key on this computer can't be used: %s. %s"
                  % (why, "" if d["kind"] in ("no_account", "key_day_limit", "account_blocked") else how))


def cmd_ci_key(a, root, name):
    pip = a.pip or "logicpacks>=1.0.26"
    p = os.path.join(root, ".github", "workflows", "logicpacks-deploy.yml")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(WORKFLOW_KEY % {"app": name, "pip": pip})
    repo = (" --repo " + a.repo) if a.repo else ""
    lines = ["wrote %s" % _rel(p, root), ""]
    if a.set_secrets:
        if not shutil.which("gh"):
            raise LpError("GitHub CLI (gh) is needed for --set-secrets")
        key = ci_key(repo)
        r = subprocess.run(["gh", "secret", "set", "LOGICPACKS_API_KEY"] + (["--repo", a.repo] if a.repo else []), input=key, cwd=root,
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise LpError("gh secret set failed: %s" % r.stderr[-500:])
        lines.append("Repo secret LOGICPACKS_API_KEY set with your gh login (this computer's key; a separate key per repo is")
        lines.append("cleaner: make one with only \"Workspaces and apps\" on logicpacks.io/access?tab=keys).")
    else:
        lines += ["Set ONE repo secret (no Cloudflare token needed):",
                  "  gh secret set LOGICPACKS_API_KEY%s     # paste a key from logicpacks.io/access?tab=keys (Workspaces and apps)" % repo,
                  "  (or: lp deploy ci --set-secrets   uses this computer's lp login key)"]
    lines += ["", "Then commit .github/workflows/logicpacks-deploy.yml and push: main -> production, other branches -> previews,",
              "a deleted branch removes its preview."]
    return _out({"workflow": p, "secret": "LOGICPACKS_API_KEY", "secrets_set": bool(a.set_secrets)}, "\n".join(lines))


def _plain(v):
    if isinstance(v, dict):
        return ", ".join("%s %s" % (k, _plain(x)) for k, x in v.items() if x not in (None, "", [], {})) or "-"
    if isinstance(v, (list, tuple)):
        return ", ".join(_plain(x) for x in v) or "-"
    return str(v)


def whoami_text(d):
    """`lp deploy whoami` for a person: lines, not the JSON (that is --json)."""
    lines = ["@%s%s" % (d.get("handle") or "?", " (%s)" % d["tier"] if d.get("tier") else "")]
    shown = {"handle", "tier"}
    for k, label in (("credits", "credits"), ("left", "left"), ("apps", "apps"), ("app_domain", "app domain"),
                     ("token_scope", "signed in as"), ("cloudflare", "cloudflare")):
        if d.get(k) not in (None, "", [], {}):
            lines.append("  %-14s %s" % (label + ":", _plain(d[k])))
        shown.add(k)
    for k in sorted(d):
        if k not in shown and d[k] not in (None, "", [], {}):
            lines.append("  %-14s %s" % (k.replace("_", " ") + ":", _plain(d[k])))
    return "\n".join(lines)


def cmd_whoami(a):
    d = dict(me())
    d["cloudflare"] = "token in local vault" if secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]) else "not set"
    return _out(d, whoami_text(d))


# ------------------------------------------------------------------ parser
def run(a):
    OUT["json"] = bool(getattr(a, "json", False))
    fn = {"login": cmd_login, "ls": cmd_ls, "list": cmd_ls, "status": cmd_status, "logs": cmd_logs, "rollback": cmd_rollback, "delete": cmd_delete,
          "stop": cmd_stop_start, "start": cmd_stop_start, "env": cmd_env, "domain": cmd_domain, "ci": cmd_ci,
          "whoami": cmd_whoami, "waitlist": cmd_waitlist, "plan": cmd_plan, "credits": cmd_credits,
          "settings": cmd_settings, "stats": cmd_stats}.get(a.dcmd, cmd_deploy)
    if not OUT["json"]:
        return fn(a)
    try:
        return fn(a)
    except LpError as e:   # --json: the error is a JSON line too (stable shape for agents and the Workspace)
        sys.stdout.write(json.dumps({"event": "error", "state": "failed", "error": str(e)}) + "\n")
        sys.stdout.flush()
        return e.code or 1


def add_parsers(sub):
    x = sub.add_parser("deploy", help="deploy this repo (after lp login): frontend + backend on LogicPacks, one URL, previews per "
                                      "branch, env, domains, logs, rollback, CI; --cloudflare: frontend to your own Pages",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS: `deploy --json env ls` / `deploy --app x status` keep what was given before the subcommand (the subcommand's own default
    # overwrote it, and plain text came out: r5-deploy-cli-text-parser-nits c)
    common.add_argument("--app", default=argparse.SUPPRESS, help="app name (default: folder name, then .logicpacks/deploy.json)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    x.add_argument("--app")
    x.add_argument("--json", action="store_true")
    x.add_argument("--branch", help="default: current git branch (main, master or production = production)")
    x.add_argument("--frontend-only", action="store_true")
    x.add_argument("--backend-only", action="store_true")
    x.add_argument("--start", help="backend start command (default: detected; must listen on $PORT)")
    x.add_argument("--env-file", help="send these KEY=VALUE lines as the app's env (e.g. .env) before deploying")
    x.add_argument("--path", default=".", help="repo folder (default: .)")
    x.add_argument("--root", help="the backend's folder inside the repo (monorepos); remembered in .logicpacks/deploy.json")
    x.add_argument("--cloudflare", action="store_true", help="frontend to YOUR Cloudflare Pages (your token) instead of LogicPacks hosting; a Worker folder "
                   "(wrangler.toml with main, or worker.js) to YOUR Cloudflare Workers")
    x.add_argument("--hosted", action="store_true", help="back to LogicPacks hosting after --cloudflare")
    x.add_argument("--no-spa", action="store_true", help="unknown paths answer 404 (404.html) instead of index.html")
    x.add_argument("--no-verify", action="store_true", help="a Worker (--cloudflare): do not wait for its URL to answer HTTP 200")
    x.add_argument("--wait", dest="worker_wait", type=int, default=60, metavar="S", help="a Worker (--cloudflare): seconds to wait for HTTP 200 (default 60)")
    x.add_argument("--sealed-preview", metavar="TAR_GZ", help=argparse.SUPPRESS)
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
    s.add_parser("ls", aliases=["list"], parents=[common], help="all your apps: URL, state, size, last deploy, app slots used")
    for n, h in (("status", "frontend + backend deployments and URLs (a folder that is not an app: all your apps)"), ("logs", "backend logs"),
                 ("rollback", "previous release (backend) and previous Pages deployment (frontend)"),
                 ("delete", "delete a preview (--branch) or the whole app"), ("stop", "kill switch: stop the app's backends, production and its previews (--branch: that one only)"),
                 ("start", "start a stopped backend"), ("whoami", "your LogicPacks Deploy account and credits")):
        y = s.add_parser(n, parents=[common], help=h)
        y.add_argument("--branch")
        y.add_argument("--path", default=".")
        if n == "logs":
            y.add_argument("--tail", type=_lines, default=200, help="the last N lines (1-2000, default 200)")
        if n == "rollback":
            y.add_argument("--to", type=int, help="backend release number")
            y.add_argument("--site-to", type=int, help="frontend (site) release number")
            y.add_argument("--frontend-only", action="store_true")
            y.add_argument("--backend-only", action="store_true")
        if n == "delete":
            y.epilog = "Inside a LogicPacks workspace: only --branch, for previews deployed from that workspace, and --cloudflare-only. A whole app: Deployments on https://logicpacks.io/m"
            y.add_argument("--yes", action="store_true")
            y.add_argument("--frontend", action="store_true", help="also delete the Pages project in your Cloudflare account")
            y.add_argument("--cloudflare-only", action="store_true", help="only remove the app's custom domains from your Cloudflare account; the app stays")
            y.add_argument("--hostname", action="append", metavar="HOST", help="with --cloudflare-only: a domain of an app that is already deleted (repeat)")
    y = s.add_parser("env", parents=[common], help="env set KEY=VALUE ... | env unset KEY ... | env ls (runtime secrets on the app's box)")
    y.add_argument("ecmd", choices=["set", "unset", "ls", "list"])
    y.add_argument("pairs", nargs="*")
    y.add_argument("--env-file")
    y.add_argument("--no-restart", action="store_true")
    y.add_argument("--branch", help="a preview's own values, on top of the app's (default: the app's, which every branch gets)")
    y.add_argument("--path", default=".")
    y = s.add_parser("domain", parents=[common], help="domain add|check|rm|ls <host>: your domain in YOUR Cloudflare (lp cloudflare "
                                                      "login: a link and a code, no token); Cloudflare makes the DNS record and certificate")
    y.add_argument("dcmd2", choices=["add", "check", "rm", "ls", "adopt"])
    y.add_argument("--cloudflare", action="store_true")
    y.add_argument("hostname", nargs="?")
    y.add_argument("--backend", action="store_true", help="point the domain at the backend (default: frontend when there is one)")
    y.add_argument("--replace", action="store_true", help="replace a DNS record that already exists for that name (your zone)")
    y.add_argument("--wait", action="store_true", help="add: when the domain is not active on Cloudflare yet (nameservers), check every 3 "
                                                         "minutes and finish then; also wait for HTTPS to answer")
    y.add_argument("--www", dest="www", action="store_true", default=None, help="add an apex domain: also www.<domain> (asked when there is a terminal)")
    y.add_argument("--no-www", dest="www", action="store_false")
    y.add_argument("--path", default=".")
    y = s.add_parser("ci", parents=[common], help="write a GitHub Action (main -> production, branches -> previews) + secrets commands")
    y.add_argument("--path", default=".")
    y.add_argument("--repo", help="owner/name for gh secret set (default: this checkout)")
    y.add_argument("--set-secrets", action="store_true", help="run the gh secret set commands now (your gh login)")
    y.add_argument("--cloudflare", action="store_true", help="the older workflow: frontend to your Cloudflare Pages (3 secrets)")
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
    y = s.add_parser("always-on", help="make APP your plan's included always-on app (the one that was sleeps when idle): always-on APP --included")
    y.add_argument("app")
    y.add_argument("--included", action="store_true", help="the plan's included one (the only kind this switches)")
    y.add_argument("--json", action="store_true")
    y.set_defaults(fn=lambda a: __import__("lp.plan", fromlist=["x"]).cmd(argparse.Namespace(plan_cmd="always-on", app=a.app, json=a.json)))


def _lines(v):
    """--tail N: a whole number 1-2000 (-5 printed every line: r2-deploy-cli-text-nits 8)."""
    try:
        n = int(v)
    except ValueError:
        n = 0
    if not 1 <= n <= 2000:
        raise argparse.ArgumentTypeError("--tail is the number of lines, 1-2000 (got %s)" % v)
    return n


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
     "description": "Deploy the repo at `path`: frontend (Vite/static/Next static export; built here) hosted by LogicPacks and "
                    "backend (FastAPI/Flask/Express) on LogicPacks Deploy, both at one URL <app>-<handle>.<apps domain>. "
                    "main, master or production = production, other branches = preview URLs. Needs a sign-in first: deploy_signin (inside a "
                    "LogicPacks workspace nothing). cloudflare=true sends the frontend to the user's own Pages instead. Returns the URL.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "frontend_only": _B, "backend_only": _B,
                                                      "cloudflare": _B, "root": _S,
                                                      "start": _S, "env_file": _S,
                                                      "size": {"type": "string", "enum": ["small", "medium", "large"]},
                                                      "always_on": _B}}},
    {"name": "deploy_login_link", "annotations": dict(_ACT, title="Cloudflare token link"),
     "description": "Get the pre-filled Cloudflare API token link (Pages, DNS, Tunnel edit). Show it to the user; when they say they "
                    "copied the token call again with from_clipboard=true: it is read from the clipboard into the local vault and "
                    "never printed or sent to LogicPacks.",
     "inputSchema": {"type": "object", "properties": {"from_clipboard": _B}}},
    {"name": "deploy_signin", "annotations": dict(_ACT, title="Sign in to LogicPacks"),
     "description": "Sign this computer in to the user's LogicPacks account (lp login): call with no arguments, show the user "
                    "verify_url and user_code (they sign in there and click Allow), then call again with wait=true; it returns "
                    "when they allowed it. The key stays in the local vault. Inside a LogicPacks workspace it says the workspace "
                    "is already signed in. (code=<one-time code> is the older link-and-code sign-in.)",
     "inputSchema": {"type": "object", "properties": {"wait": _B, "code": _S}}},
    {"name": "deploy_signup", "annotations": dict(_ACT, title="LogicPacks Deploy account"),
     "description": "Create/sign in a LogicPacks Deploy account for backends (limited regions; elsewhere use waitlist=true). "
                    "Ask the user for their email and that they accept https://logicpacks.io/deploy/terms first.",
     "inputSchema": {"type": "object", "required": ["email"], "properties": {"email": _S, "handle": _S, "accept_terms": _B, "waitlist": _B}}},
    {"name": "deploy_status", "annotations": dict(_ACT, readOnlyHint=True, title="Deploy status"),
     "description": "Deployments, URLs, releases, domains and env var names of the app at `path`. "
                    "When that folder is not a deployed app: every app of the account, with URL, state, size, last deploy, used and max.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S}}},
    {"name": "deploy_logs", "annotations": dict(_ACT, readOnlyHint=True, title="Deploy logs"),
     "description": "Backend logs (stdout/stderr) for a branch (default main).",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "tail": {"type": "integer"}}}},
    {"name": "deploy_rollback", "annotations": dict(_ACT, title="Roll back"),
     "description": "Roll back to the previous good release: backend and frontend (instant).",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "to": {"type": "integer"}}}},
    {"name": "deploy_delete", "annotations": dict(_ACT, destructiveHint=True, title="Delete deployment"),
     "description": "Delete a preview (branch) or the whole app: its site, backend, env and data (frontend=true also deletes a Pages project in "
                    "the user's own Cloudflare, for apps deployed with cloudflare=true). Ask first. "
                    "Inside a LogicPacks workspace only previews deployed from that workspace; a whole app needs its owner: Deployments on https://logicpacks.io/m.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S, "frontend": _B}}},
    {"name": "deploy_stop", "annotations": dict(_ACT, title="Stop a backend"),
     "description": "Kill switch: stop the app's backend now (branch: one preview; default main). It stops using credits; deploy_start starts it again.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S}}},
    {"name": "deploy_start", "annotations": dict(_ACT, title="Start a backend"),
     "description": "Start a stopped backend of the app again (branch: one preview; default main). It uses credits while awake.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "branch": _S}}},
    {"name": "deploy_env_set", "annotations": dict(_ACT, title="Set env"),
     "description": "Set (or unset) the backend's runtime env vars on its box; restarts it. Values are the app's runtime secrets "
                    "and live on the app's box. Prefer env_file (e.g. .env) so values do not pass through the chat.",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "set": {"type": "object"}, "unset": {"type": "array", "items": _S},
                                                      "env_file": _S, "branch": _S}}},
    {"name": "deploy_domain", "annotations": dict(_ACT, title="Custom domain"),
     "description": "add|check|rm|ls the user's own domain for the app, in THEIR Cloudflare account (no token, no DNS records to type "
                    "when the domain is a zone there: Cloudflare makes the record and certificate). If it returns state=signin_needed, "
                    "show the user url and code (Cloudflare sign-in), call cloudflare_login with action=wait, then call this again. "
                    "An existing DNS record is never replaced unless replace=true: on add the result first streams an event "
                    "{event: existing, records, answers}; show it to the user and ask before calling again with replace=true. "
                    "wait=true waits for nameservers (checks every 3 minutes) and for HTTPS to answer. www=true also adds www.<apex>. "
                    "action=adopt records a domain the user set up by hand (a Worker route) for this app, changing nothing in Cloudflare.",
     "inputSchema": {"type": "object", "required": ["action"], "properties": {"action": {"type": "string", "enum": ["add", "check", "rm", "ls", "adopt"]},
                                                                             "hostname": _S, "backend": _B, "replace": _B, "wait": _B, "www": _B,
                                                                             "path": _S, "app": _S}}},
    {"name": "cloudflare_login", "annotations": dict(_ACT, title="Connect the user's Cloudflare"),
     "description": "Sign in to the user's OWN Cloudflare account (Cloudflare's wrangler sign-in; no API token). action=start returns "
                    "url and code: tell the user 'open <url>, enter <code> and approve'. Then call action=wait (returns when approved, "
                    "state=connected with account name/id, or state=failed). action=status: connected account or the pending link. "
                    "action=logout signs out here. Needed for custom domains and `deploy` with cloudflare=true.",
     "inputSchema": {"type": "object", "required": ["action"], "properties": {"action": {"type": "string", "enum": ["start", "wait", "status", "logout"]},
                                                                             "account": _S}}},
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
                    "preview removed). One repo secret: LOGICPACKS_API_KEY (set_secrets=true sets it with the user's gh from this "
                    "computer's lp login key).",
     "inputSchema": {"type": "object", "properties": {"path": _S, "app": _S, "set_secrets": _B}}},
]


def json_lines(out):
    """Parse --json output: one or more JSON values (event lines, then the result). Returns the last, with earlier ones as events."""
    dec, i, objs = json.JSONDecoder(), 0, []
    while True:
        while i < len(out) and out[i] in " \r\n\t":
            i += 1
        if i >= len(out):
            break
        try:
            o, i = dec.raw_decode(out, i)
        except ValueError:
            break
        objs.append(o)
    if not objs:
        return None
    last = objs[-1]
    if len(objs) > 1 and isinstance(last, dict):
        last = dict(last, events=objs[:-1])
    return last


def _jlines(M, args, **kw):
    rc, out, err = M._lp(args + ["--json"], **kw)
    d = json_lines(out)
    if rc != 0 or d is None:
        raise M.ToolError((d or {}).get("error") if isinstance(d, dict) and d.get("error") else (err or out).strip()[-2000:])
    return d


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
        if a.get("root"):
            args += ["--root", a["root"]]
        if a.get("env_file"):
            args += ["--env-file", a["env_file"]]
        if a.get("size"):
            args += ["--size", a["size"]]
        if a.get("always_on") is not None:
            args += ["--always-on" if a["always_on"] else "--sleep-when-idle"]
        if a.get("cloudflare"):
            args += ["--cloudflare"]
        return _jlines(M, args, cwd=cwd(a), timeout=1800)      # plan / joined events first, then the result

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
        if a.get("code"):
            return M._json(["deploy", "login", "logicpacks", "--code", a["code"]])
        return M._json(["login", "--finish" if a.get("wait") else "--start"], timeout=700)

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

    def stop_start(cmd):
        def go(a):
            return M._json(["deploy", cmd] + base(a) + (["--branch", a["branch"]] if a.get("branch") else []), cwd=cwd(a))
        return go

    def env(a):
        out = {}
        br = ["--branch", a["branch"]] if a.get("branch") else []
        if a.get("set") or a.get("env_file"):
            out = M._json(["deploy", "env", "set"] + base(a) + br + ["%s=%s" % kv for kv in (a.get("set") or {}).items()] +
                          (["--env-file", a["env_file"]] if a.get("env_file") else []), cwd=cwd(a))
        if a.get("unset"):
            out = M._json(["deploy", "env", "unset"] + base(a) + br + list(a["unset"]), cwd=cwd(a))
        return out or M._json(["deploy", "env", "ls"] + base(a) + br, cwd=cwd(a))

    def dom(a):
        if a["action"] in ("add", "rm", "ls", "adopt") and not secret(CF_KEY, ["CLOUDFLARE_API_TOKEN"]):
            st = _jlines(M, ["cloudflare", "status"])
            if st.get("state") != "connected":
                ev = st if st.get("state") == "waiting" else _jlines(M, ["cloudflare", "login", "--start"], timeout=700)
                return dict(ev, state="signin_needed" if ev.get("url") else ev.get("state"),
                            next="show the user url and code, call cloudflare_login action=wait, then call deploy_domain again")
        return _jlines(M, ["deploy", "domain", a["action"]] + ([a["hostname"]] if a.get("hostname") else []) + base(a) +
                       (["--backend"] if a.get("backend") else []) + (["--replace"] if a.get("replace") else []) +
                       (["--wait"] if a.get("wait") else []) + (["--www"] if a.get("www") else ["--no-www"] if a.get("www") is False else []),
                       cwd=cwd(a), timeout=WAIT_MAX + 900 if a.get("wait") else 900)

    def cfl(a):
        act = a["action"]
        if act == "start":
            return _jlines(M, ["cloudflare", "login", "--start"], timeout=700)
        if act == "wait":
            return _jlines(M, ["cloudflare", "login", "--wait"], timeout=400)
        if act == "logout":
            return _jlines(M, ["cloudflare", "logout"])
        if a.get("account"):
            return _jlines(M, ["cloudflare", "use", a["account"]])
        return _jlines(M, ["cloudflare", "status"])

    def ci(a):
        return M._json(["deploy", "ci"] + base(a) + (["--set-secrets"] if a.get("set_secrets") else []), cwd=cwd(a))
    return {"deploy": dep, "deploy_login_link": link, "deploy_signup": signup, "deploy_signin": signin, "deploy_status": st, "deploy_logs": logs,
            "deploy_rollback": rb, "deploy_delete": dl, "deploy_env_set": env, "deploy_domain": dom, "deploy_ci": ci, "cloudflare_login": cfl,
            "deploy_credits": cr, "deploy_stats": stats, "deploy_stop": stop_start("stop"), "deploy_start": stop_start("start")}
