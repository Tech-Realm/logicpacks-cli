"""lpc connect: the user's OWN Cloudflare and GitHub connections, kept on this computer.

  lpc connect cloudflare        wrangler sign-in (a link and a code, no token to make), or --token-stdin / --token-env VAR
  lpc connect github            imports your `gh` login, else runs `gh auth login` (GitHub's device code), else
                                LogicPacks' own device sign-in (the default), else asks for a pasted token
  lpc connect ls                what is connected (account, how, a masked hint; never the token)
  lpc connect rm <name>         forget a connection (--logout also signs wrangler / gh out)

Tokens go into the local key store (lp/vault.py: an encrypted file whose master key is in the OS secret store) under
LPC_CLOUDFLARE / LPC_GITHUB, with the hosts they may be sent to. They are never printed, never put in argv, and never go to
LogicPacks. A wrangler sign-in stays where wrangler keeps it (lp reads a short-lived token from it per call).
The plain record of what is connected (no secrets) is <LP_HOME>/connections.json: lpws reads it to offer the agent tools.

API bases can be pointed elsewhere for tests: LPC_CF_API, LPC_GH_API, LPC_GH_GIT (git remote base).
"""
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from lp import scan, util
from lp.util import LpError

NAMES = ("cloudflare", "github")
VAULT = {"cloudflare": "LPC_CLOUDFLARE", "github": "LPC_GITHUB"}
HOSTS = {"cloudflare": ["api.cloudflare.com"], "github": ["api.github.com", "github.com", "uploads.github.com"]}
UA = "lpc-connect/1"
CF_TOKEN_LINK = ("https://dash.cloudflare.com/profile/api-tokens  (Create Token > \"Edit Cloudflare Workers\" template, "
                 "plus Zone: DNS Edit and Account: Cloudflare Tunnel Edit for your zones)")
GH_TOKEN_LINK = ("https://github.com/settings/tokens/new?scopes=repo,workflow&description=lpc  "
                 "(add delete_repo only if you want the agent to delete repos)")


def cf_api():
    return os.environ.get("LPC_CF_API") or "https://api.cloudflare.com/client/v4"


def gh_api():
    return os.environ.get("LPC_GH_API") or "https://api.github.com"


def gh_git():
    return os.environ.get("LPC_GH_GIT") or "https://github.com"


# ------------------------------------------------------------------ the plain record (no secrets)
def _rec_path():
    return util.path("connections.json")


def records():
    d = util.load_json(_rec_path(), {}) or {}
    return {k: v for k, v in d.items() if k in NAMES and isinstance(v, dict)}


def _save_rec(name, rec):
    d = records()
    if rec is None:
        d.pop(name, None)
    else:
        d[name] = rec
    util.save_json(_rec_path(), d)


def _vault():
    from lp import vault
    return vault.Vault()


def _reload_keyd():
    try:
        from lp import keyd
        keyd.control("/_lp/reload", {})
    except Exception:
        pass


def _store(name, value):
    """The token into the local vault (masked metadata only). Returns the masked hint."""
    import secrets
    v = _vault()
    vn = VAULT[name]
    old = v.meta().get(vn) or {}
    hint = scan.mask(value)
    v.put(vn, value, {"placeholder": old.get("placeholder") or "lp_sealed_" + secrets.token_hex(10), "hint": hint,
                      "provider": name, "hosts": HOSTS[name], "packs": old.get("packs") or [], "rate": old.get("rate"),
                      "created": util.now(), "own_key": True, "registered": False, "lpc_connection": True})
    _reload_keyd()
    return hint


def _stored(name):
    try:
        v = _vault()
        if VAULT[name] not in v.meta():
            return None
        return v.get(VAULT[name])
    except LpError:
        return None


def _forget(name):
    try:
        v = _vault()
        if VAULT[name] in v.meta() or v.get(VAULT[name]) is not None:
            v.delete(VAULT[name])
            _reload_keyd()
    except LpError:
        pass


def check_token(value):
    value = (value or "").strip()
    if not 20 <= len(value) <= 400 or any(not 32 < ord(c) < 127 for c in value):
        raise LpError("that doesn't look like a token (paste only the token itself)")
    return value


# ------------------------------------------------------------------ HTTP
_CTXS = []


def _ctx():
    """The default CA store, plus the CA bundle a local proxy names (keyd's REQUESTS_CA_BUNDLE / SSL_CERT_FILE under `lp run`)."""
    if not _CTXS:
        import ssl
        c = ssl.create_default_context()
        for k in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
            f = os.environ.get(k)
            if f and os.path.isfile(f):
                try:
                    c.load_verify_locations(cafile=f)
                except (OSError, ssl.SSLError):
                    pass
        _CTXS.append(c)
    return _CTXS[0]


class ApiError(LpError):
    """An API refusal; its exit code follows lpc's table (lp/lpc/out.py): 13 forbidden, 6 not found, 8 conflict, 7 limit, 1 other."""

    def __init__(self, msg, http=None, body=None):
        super().__init__(msg, code={401: 13, 403: 13, 404: 6, 409: 8, 422: 8, 429: 7}.get(http, 1))
        self.http = http
        self.body = body or {}


def http(method, url, body=None, headers=None, raw=None, timeout=60):
    """(status, headers dict lower-case, parsed body). Never raises on an HTTP status; raises LpError when unreachable."""
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx() if url.startswith("https:") else None) as r:
            txt = r.read().decode("utf-8", "replace")
            hd = {k.lower(): v for k, v in r.headers.items()}
            code = r.status
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        hd = {k.lower(): v for k, v in (e.headers or {}).items()}
        code = e.code
    except (urllib.error.URLError, OSError) as e:
        raise LpError("cannot reach %s: %s" % (urllib.parse.urlparse(url).hostname, getattr(e, "reason", e)), code=12)
    try:
        d = json.loads(txt) if txt.strip() else {}
    except ValueError:
        d = {"text": txt[:500]}
    return code, hd, d


# ------------------------------------------------------------------ Cloudflare
_CF = {}   # this run: {"token", "account"}


def cf_token():
    """The Cloudflare token for this call: the vault (lpc connect cloudflare --token-*), CLOUDFLARE_API_TOKEN, else the user's
    wrangler sign-in (a short-lived token wrangler refreshes). Never printed."""
    if _CF.get("token"):
        return _CF["token"]
    rec = records().get("cloudflare") or {}
    t = _stored("cloudflare") if rec.get("how") != "wrangler" else None
    t = t or os.environ.get("CLOUDFLARE_API_TOKEN")
    if not t and rec.get("how") == "wrangler":
        from lp import cflogin
        try:
            t = cflogin.token()
        except LpError as e:
            # cflogin says "run `lp cloudflare login`" with exit 1; lpc's answer is the same as having no connection at all:
            # exit 9 (missing_dependency) and `lpc connect cloudflare` (which re-allows and refreshes the wrangler sign-in)
            raise LpError("Cloudflare is not connected (%s): run `lpc connect cloudflare`" % _cf_why(e), code=9)
    if not t:
        raise LpError("Cloudflare is not connected: run `lpc connect cloudflare`", code=9)
    _CF["token"] = t
    return t


def _cf_why(e):
    """cflogin's reason, without its `lp cloudflare login` advice (lpc gives its own)."""
    from lp import cflogin
    if str(e) == cflogin.NOT_HERE:
        return "this LogicPacks home may not use this computer's wrangler sign-in yet"
    return "the wrangler sign-in on this computer is signed out or expired"


def cf(method, path, body=None, token=None, raw=None, ctype=None, query=None):
    url = cf_api() + path
    if query:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    tok = token or cf_token()
    h = {"Authorization": "Bearer " + tok}
    if ctype:
        h["Content-Type"] = ctype
    code, _, d = http(method, url, body, h, raw=raw)
    if not isinstance(d, dict) or not d.get("success", code < 300):
        errs = d.get("errors") if isinstance(d, dict) else None
        msg = "; ".join("%s %s" % (e.get("code"), e.get("message")) if isinstance(e, dict) else str(e) for e in errs or []) or str(d)[:300]
        # Cloudflare's text can carry the token (an API that echoes the credential): never shown (cf-error-echoes-token)
        raise ApiError("Cloudflare %s %s: %s" % (method, path.split("?")[0], scrub(msg, tok)), code, None)
    return d.get("result")


def cf_account(token=None):
    if os.environ.get("CLOUDFLARE_ACCOUNT_ID"):
        return os.environ["CLOUDFLARE_ACCOUNT_ID"]
    if _CF.get("account"):
        return _CF["account"]
    acc = (records().get("cloudflare") or {}).get("account") or {}
    if acc.get("id"):
        _CF["account"] = acc["id"]
        return acc["id"]
    accs = cf("GET", "/accounts?per_page=50", token=token) or []
    if not accs:
        raise LpError("this Cloudflare login sees no account")
    _CF["account"] = accs[0]["id"]
    return accs[0]["id"]


def _cf_verify(tok):
    """Account(s) this token sees: {"id", "name"} of the first, and all of them. Raises when the token is refused."""
    try:
        cf("GET", "/user/tokens/verify", token=tok)
    except ApiError as e:
        if e.http in (401, 403):
            raise LpError("Cloudflare refused that token (%s)" % e, code=13)
        # an account-owned token or an OAuth token: /user/tokens/verify does not apply, /accounts tells  lp-scan: allow
    accs = cf("GET", "/accounts?per_page=50", token=tok) or []
    if not accs:
        raise LpError("that Cloudflare token sees no account (it needs Account Settings: Read)")
    rows = [{"id": a.get("id"), "name": a.get("name")} for a in accs]
    return rows[0], rows


# ------------------------------------------------------------------ GitHub
_GH = {}


def _gh_bin():
    return os.environ.get("LPC_GH_BIN") or shutil.which("gh")


def gh_cli_token():
    """`gh auth token` (the user's own gh login), or None. The token stays in this process."""
    b = _gh_bin()
    if not b:
        return None
    try:
        r = subprocess.run([b, "auth", "token", "-h", "github.com"], capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, GH_PROMPT_DISABLED="1"))
    except (OSError, subprocess.TimeoutExpired):
        return None
    t = r.stdout.strip()
    return t if r.returncode == 0 and t else None


def gh_token(fallback_cli=True):
    if _GH.get("token"):
        return _GH["token"]
    t = _stored("github") or os.environ.get("LPC_GITHUB_TOKEN")
    if not t and fallback_cli:
        t = gh_cli_token()
    if not t:
        raise LpError("GitHub is not connected: run `lpc connect github`", code=9)
    _GH["token"] = t
    return t


def gh(method, path, body=None, token=None, query=None, ok404=False):
    url = (path if path.startswith("http") else gh_api() + path)
    if query:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    tok = token or gh_token()
    h = {"Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    code, hd, d = http(method, url, body, h)
    if code == 404 and ok404:
        return None
    if code >= 300:
        msg = d.get("message") if isinstance(d, dict) else None
        errs = d.get("errors") if isinstance(d, dict) else None
        if errs:
            msg = "%s (%s)" % (msg, "; ".join(str(e.get("message") or e.get("code") or e) if isinstance(e, dict) else str(e) for e in errs))
        if code in (401, 403) and "scope" in str(hd.get("x-accepted-oauth-scopes", "")) + str(msg):
            msg = "%s; the token may lack a scope (have: %s, needs: %s)" % (msg, hd.get("x-oauth-scopes"), hd.get("x-accepted-oauth-scopes"))
        raise ApiError("GitHub %s %s: %s (HTTP %d)" % (method, path.split("?")[0].replace(gh_api(), ""), scrub(msg or str(d)[:300], tok), code),
                       code, None)
    return d


def _gh_verify(tok):
    code, hd, d = http("GET", gh_api() + "/user", headers={"Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json"})
    if code in (401, 403):
        raise LpError("GitHub refused that token (HTTP %d)" % code, code=13)
    if code >= 300 or not d.get("login"):
        raise LpError("GitHub did not answer as expected (HTTP %d)" % code)
    scopes = [s.strip() for s in (hd.get("x-oauth-scopes") or "").split(",") if s.strip()]
    return {"login": d["login"], "id": d.get("id"), "name": d.get("name")}, scopes


def gh_login():
    rec = records().get("github") or {}
    if rec.get("login"):
        return rec["login"]
    if not _GH.get("login"):
        _GH["login"] = gh("GET", "/user")["login"]
    return _GH["login"]


# ------------------------------------------------------------------ connect
def _say(*a):
    sys.stderr.write(" ".join(str(x) for x in a) + "\n")
    sys.stderr.flush()


def _tty():
    from . import out
    return out.interactive()


def _read_secret(prompt, stdin=False, env=None):
    if env:
        v = os.environ.get(env)
        if not v:
            raise LpError("%s is empty" % env, code=2)
        return check_token(v)
    if stdin or not sys.stdin.isatty():
        return check_token(sys.stdin.readline())
    if not _tty():
        raise LpError("needs a token and lpc may not prompt here: pipe it in with --token-stdin, or name a variable with --token-env", code=5)
    return check_token(getpass.getpass(prompt))


def fail_from(e):
    """An LpError of this module or ship.py -> lpc's out.Fail (exit code from lpc's table, tokens scrubbed, a hint)."""
    from . import out
    msg = scrub(e)
    name = out.NAME.get(getattr(e, "code", 1) or 1, "error")
    hint = getattr(e, "hint", None)
    if hint:
        pass
    elif "not connected" in msg:
        hint = "lpc connect %s" % ("github" if "GitHub" in msg else "cloudflare")
    elif name == "forbidden" and "secret" in msg:
        hint = "keep secrets in .env (never uploaded or pushed)"
    elif name == "conflict" and "--replace" in msg:
        hint = "rerun with --replace to point the record at this deploy"
    return out.Fail(name, msg, hint=hint)


def connect_cloudflare(token_stdin=False, token_env=None, wrangler=None, json_out=False):
    """Returns the record. wrangler=None: the wrangler sign-in when no token was given, falling back to a pasted token."""
    if token_stdin or token_env or wrangler is False:
        tok = _read_secret("Cloudflare API token (input hidden): ", token_stdin, token_env)
        acc, accs = _cf_verify(tok)
        hint = _store("cloudflare", tok)
        rec = {"how": "token", "account": acc, "accounts": accs[:20], "hint": hint, "since": util.now()}
        _save_rec("cloudflare", rec)
        return rec
    from lp import cflogin
    try:
        cflogin.wrangler()
        have_wrangler = True
    except LpError:
        have_wrangler = False
    if not have_wrangler:
        if not _tty():
            raise LpError("Node.js (for the wrangler sign-in) is not installed here; pipe a token in: "
                          "lpc connect cloudflare --token-stdin  (make one at %s)" % CF_TOKEN_LINK, code=9)
        _say("No Node.js here for the wrangler sign-in. Make a token at:\n  %s" % CF_TOKEN_LINK)
        return connect_cloudflare(wrangler=False)
    cflogin.allow("lpc connect cloudflare")
    st = cflogin.ensure(_cf_out(cflogin, json_out), wait=True)
    if st.get("state") != "connected":
        raise LpError(st.get("error") or "the Cloudflare sign-in did not finish")
    if not st.get("account"):
        st = cflogin.whoami()
    _forget("cloudflare")   # a token from before would win over the sign-in
    rec = {"how": "wrangler", "account": st.get("account"), "accounts": (st.get("accounts") or [])[:20], "since": util.now()}
    _save_rec("cloudflare", rec)
    return rec


def _cf_out(cflogin, json_out):
    """cflogin's progress printer, with its lp command names said as lpc's (`lp cloudflare login` -> `lpc connect cloudflare`)."""
    from . import out

    class Out(cflogin.Out):
        def __call__(self, ev, text=None):
            if not self.json:
                text = out.lpc_words(text if text is not None else cflogin._text(ev)) or ""
            return super().__call__(ev, text)
    return Out(json_out)


def device_flow(client_id, scopes="repo workflow", out=_say, sleep=time.sleep):
    """GitHub OAuth device flow with LogicPacks' OAuth app (GITHUB_CLIENT_ID; LPC_GITHUB_CLIENT_ID overrides it)."""
    base = os.environ.get("LPC_GH_WEB") or "https://github.com"
    code, _, d = http("POST", base + "/login/device/code", raw=urllib.parse.urlencode({"client_id": client_id, "scope": scopes}).encode(),
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    if code >= 300 or not d.get("device_code"):
        raise LpError("GitHub device sign-in is not available (%s)" % (d.get("error_description") or d.get("error") or code))
    out("Open %s and enter the code %s (GitHub sign-in, %d minutes)" % (d.get("verification_uri"), d.get("user_code"), int(d.get("expires_in", 900)) // 60))
    every, end = int(d.get("interval", 5)), time.time() + int(d.get("expires_in", 900))
    while time.time() < end:
        sleep(every)
        code, _, t = http("POST", base + "/login/oauth/access_token", headers={"Content-Type": "application/x-www-form-urlencoded"},
                          raw=urllib.parse.urlencode({"client_id": client_id, "device_code": d["device_code"],
                                                      "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}).encode())
        if t.get("access_token"):
            return t["access_token"]
        err = t.get("error")
        if err == "slow_down":
            every += 5
        elif err not in ("authorization_pending", None):
            raise LpError("GitHub sign-in ended: %s" % (t.get("error_description") or err))
    raise LpError("the GitHub code expired before it was approved")


GITHUB_CLIENT_ID = "Ov23liJnIcM8BNlTH6hB"   # LogicPacks' public OAuth app "LogicPacks CLI (lpc)" (device flow on; no secret)
GITHUB_SCOPES = "repo workflow read:org"


def github_client_id():
    return os.environ.get("LPC_GITHUB_CLIENT_ID") or util.config().get("lpc_github_client_id") or GITHUB_CLIENT_ID


def connect_github(token_stdin=False, token_env=None, from_gh=None, device=False, allow_delete=False):
    """Token (stdin/env) > an existing gh login > LogicPacks' device sign-in (the default on a terminal) > a pasted token."""
    how = "token"
    scopes = GITHUB_SCOPES + (" delete_repo" if allow_delete else "")
    if token_stdin or token_env:
        tok = _read_secret("GitHub token (input hidden): ", token_stdin, token_env)
    elif device:
        tok, how = device_flow(github_client_id(), scopes=scopes), "device"
    else:
        tok = gh_cli_token() if (from_gh is not False and not allow_delete) else None
        if tok:
            how = "gh"
        elif not _tty():
            raise LpError("no GitHub login here: run `lpc connect github` in a terminal (a code to approve on github.com), "
                          "or pipe a token in: lpc connect github --token-stdin  (make one at %s)" % GH_TOKEN_LINK, code=9)
        else:
            try:
                tok, how = device_flow(github_client_id(), scopes=scopes), "device"
            except LpError as e:
                _say("GitHub sign-in with a code did not work (%s). Make a token (classic) at:\n  %s" % (e, GH_TOKEN_LINK))
                tok = _read_secret("GitHub token (input hidden): ")
    user, scopes = _gh_verify(tok)
    hint = _store("github", tok)
    rec = {"how": how, "login": user["login"], "id": user.get("id"), "scopes": scopes, "hint": hint, "since": util.now()}
    _save_rec("github", rec)
    return rec


def ls():
    rows = []
    rec = records()
    for n in NAMES:
        r = rec.get(n)
        if not r:
            env = {"cloudflare": "CLOUDFLARE_API_TOKEN", "github": "LPC_GITHUB_TOKEN"}[n]
            rows.append({"name": n, "connected": False, "env": bool(os.environ.get(env))})
            continue
        row = {"name": n, "connected": True, "how": r.get("how"), "since": r.get("since"), "hint": r.get("hint")}
        if n == "cloudflare":
            row["account"] = r.get("account")
        else:
            row["login"], row["scopes"] = r.get("login"), r.get("scopes")
        if r.get("how") != "wrangler" and not _stored(n):
            row["connected"], row["problem"] = False, "the token is missing from the key store: run `lpc connect %s` again" % n
        rows.append(row)
    return rows


def rm(name, logout=False):
    if name not in NAMES:
        raise LpError("no connection %r (have: %s)" % (name, ", ".join(NAMES)), code=2)
    had = name in records() or _stored(name) is not None
    rec = records().get(name) or {}
    _forget(name)
    _save_rec(name, None)
    if logout:
        if name == "cloudflare" and rec.get("how") == "wrangler":
            from lp import cflogin
            cflogin.logout()
        if name == "github" and rec.get("how") == "gh" and _gh_bin():
            subprocess.run([_gh_bin(), "auth", "logout", "-h", "github.com"], stdin=subprocess.DEVNULL, capture_output=True)
    return had


def scrub(text, *tokens):
    """A text that goes back to a person or the agent without any token of this run (the given ones too): whole, any 8+ character
    piece of one, and anything lp.scan calls a secret."""
    from lp import scan
    return scan.redact(text, [t for t in (_CF.get("token"), _GH.get("token")) + tokens if t], repl="[hidden]")


def reset():
    """Forget this run's cached tokens (tests)."""
    _CF.clear()
    _GH.clear()


def describe(rec, name):
    if name == "cloudflare":
        acc = rec.get("account") or {}
        return "Cloudflare connected (%s%s)" % ("wrangler sign-in" if rec.get("how") == "wrangler" else "token " + str(rec.get("hint")),
                                               ", account %s" % acc.get("name") if acc.get("name") else "")
    return "GitHub connected as @%s (%s%s)" % (rec.get("login"), {"gh": "from your gh login", "device": "device sign-in"}.get(rec.get("how"), "token"),
                                               ", scopes: " + ",".join(rec.get("scopes") or []) if rec.get("scopes") else "")
