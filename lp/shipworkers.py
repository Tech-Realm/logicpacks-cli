"""lp deploy --cloudflare for Cloudflare Workers: a Worker folder goes to the user's OWN Cloudflare Workers.

Before this, `lp deploy --cloudflare` covered Pages only: a folder with wrangler.toml + `main` was refused as "nothing to deploy",
or, with a Hono/itty package.json, sent to LogicPacks Deploy as a Node backend (it is not one). Now:

  wrangler.toml|json(c) with `main` (and no pages_build_output_dir) -> `wrangler deploy --name N` in that folder
  a lone worker.js / src/worker.js / worker.mjs with no imports     -> uploaded through the Cloudflare API (no Node, no wrangler)
  then the workers.dev URL is checked until it answers HTTP 200 (--no-verify skips it, --wait S sets how long).

Detection is lpc's (lp/lpc/ship.py: wrangler_conf, lone_worker), so `lp deploy --cloudflare` and `lpc deploy` agree on what a Worker
is. Credentials are lp deploy's own (lp/deploy.py cf_token: the vault token, CLOUDFLARE_API_TOKEN, or the wrangler sign-in from
`lp cloudflare login`); the token reaches wrangler through its environment only, never argv, and is scrubbed from any output.
Nothing here talks to the LogicPacks API, so it works while that API is down.

Exit codes (the same numbers as lpc's table, lp/lpc/out.py): 2 nothing to deploy / bad name, 9 not signed in to Cloudflare or no
wrangler/Node for a wrangler project, 11 deployed but no HTTP 200 in time, 12 Cloudflare unreachable, 13 Cloudflare refused the token.
"""
import json
import os
import re

from .util import LpError

USAGE, MISSING, TIMEOUT, NETWORK, FORBIDDEN = 2, 9, 11, 12, 13
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,61}[a-z0-9]$|^[a-z0-9]$")   # Cloudflare's Worker name rule
COMPAT_DATE = "2025-01-01"


def _D():
    from . import deploy as D
    return D


def detect(root):
    """{"kind": "worker", "config", "name", "main"} | {"kind": "worker-api", "file"} | None (not a Worker folder)."""
    from .lpc import ship
    root = os.path.abspath(root)
    p, w = ship.wrangler_conf(root)
    if p and w.get("main") and not w.get("pages"):
        main = os.path.normpath(os.path.join(root, w["main"]))
        if not os.path.isfile(main):
            raise LpError("%s says main = %s, but that file is not there. Fix the path in %s (or build first), then run "
                          "lp deploy --cloudflare again." % (os.path.basename(p), w["main"], os.path.basename(p)), code=USAGE)
        return {"kind": "worker", "config": p, "name": w.get("name"), "main": main}
    lw = ship.lone_worker(root)
    if lw and not os.path.exists(os.path.join(root, "index.html")):
        return {"kind": "worker-api", "file": lw}
    return None


def worker_name(root, info, given=None, conf=None):
    """--app as typed (refused when Cloudflare would refuse it), else the wrangler config's name, else lp's app name for the folder."""
    n = given or info.get("name") or _D().app_name(root, None, conf)
    if not NAME_RE.match(n or "") or "--" in (n or ""):
        raise LpError("Worker name %r: 1-63 chars, lowercase letters, digits and single dashes, not starting or ending with a dash. "
                      "Pass another with --app. Nothing was deployed." % (n or "")[:80], code=USAGE)
    return n


def _scrub(text, tok):
    s = str(text)
    return s.replace(tok, "[hidden]") if tok and len(tok) >= 8 else s


def _cf_error(e, tok):
    """An LpError from a Cloudflare call -> the same error with an exit code a script can act on (and no token in it)."""
    msg = _scrub(e, tok)
    if "cannot reach" in msg or "broke off" in msg.lower() or "cannot read the answer" in msg:
        return LpError("Cloudflare is not answering (%s). Nothing changed on LogicPacks; try again in a minute." % msg, code=NETWORK)
    if getattr(e, "http", None) in (401, 403) or "10000" in msg or "Authentication error" in msg:
        return LpError("Cloudflare refused the credentials (%s). Sign in again with `lp cloudflare login`, or give a token with "
                       "Workers Scripts: Edit." % msg, code=FORBIDDEN)
    return LpError(msg, code=getattr(e, "code", 1) or 1)


def _creds():
    D = _D()
    try:
        tok = D.cf_token()
    except LpError as e:
        if "not signed in" in str(e):
            raise LpError(str(e), code=MISSING)
        raise
    try:
        return tok, D.account_id(tok)
    except LpError as e:
        raise _cf_error(e, tok)


def workers_subdomain(acc, tok):
    D = _D()
    try:
        s = (D.cf("GET", "/accounts/%s/workers/subdomain" % acc, token=tok) or {}).get("subdomain")
    except LpError as e:
        if getattr(e, "http", None) == 404 or "not found" in str(e).lower():
            s = None
        else:
            raise _cf_error(e, tok)
    if not s:
        raise LpError("this Cloudflare account has no workers.dev subdomain yet: open Workers & Pages once in the Cloudflare dashboard to "
                      "pick one, then run lp deploy --cloudflare again")
    return s


def upload(acc, tok, name, path):
    """A single-file Worker through the API: ES module (export default) or service-worker syntax, then its workers.dev route on."""
    D = _D()
    with open(path, "rb") as f:
        src = f.read()
    fname = os.path.basename(path)
    meta = {"compatibility_date": COMPAT_DATE}
    if re.search(rb"^\s*export\s+default\b", src, re.M):
        meta["main_module"] = fname
        parts = [("metadata", "application/json", json.dumps(meta), None), (fname, "application/javascript+module", src, fname)]
    else:
        meta["body_part"] = "script"
        parts = [("metadata", "application/json", json.dumps(meta), None), ("script", "application/javascript", src, fname)]
    raw, ctype = D._multipart(parts)
    try:
        D._cf_raw("PUT", "/accounts/%s/workers/scripts/%s" % (acc, name), raw, ctype)
        D.cf("POST", "/accounts/%s/workers/scripts/%s/subdomain" % (acc, name), {"enabled": True}, token=tok)
    except LpError as e:
        raise _cf_error(e, tok)


def wrangler_deploy(root, info, acc, tok, name):
    """`wrangler deploy --name N` in the Worker's folder (it bundles imports and applies the config). Returns its output, scrubbed."""
    D = _D()
    from . import cflogin
    try:
        cmd = cflogin.wrangler()
    except LpError as e:
        raise LpError("%s\nA wrangler.toml project needs wrangler (Node.js). A single worker.js with no imports deploys without it."
                      % e, code=MISSING)
    env = dict(cflogin.env(), CLOUDFLARE_API_TOKEN=tok, CLOUDFLARE_ACCOUNT_ID=acc, CI="1")
    args = ["deploy", "--name", name]
    if os.path.basename(info["config"]) != "wrangler.toml":
        args += ["--config", os.path.basename(info["config"])]
    r = D._run_step(cmd + args, "deploying", cwd=root, env=env)
    txt = _scrub(r.stdout + r.stderr, tok)
    if r.returncode != 0:
        code = FORBIDDEN if ("10000" in txt or "Authentication error" in txt) else NETWORK if re.search(
            r"ENOTFOUND|ECONNREFUSED|ETIMEDOUT|fetch failed", txt) else 1
        raise LpError("wrangler deploy failed:\n" + txt[-3000:], code=code)
    return txt


def deploy(root, name=None, branch=None, check=True, wait=60, conf=None, say=None, info=None):
    """Deploy the Worker in root to the user's Cloudflare. Returns {"kind": "worker", "name", "url", "via", "production", ...}."""
    D = _D()
    say = say or D.say
    root = os.path.abspath(root)
    info = info or detect(root)
    if not info:
        raise LpError("no Cloudflare Worker in %s: lp deploys a wrangler.toml/json with `main`, or a worker.js with no imports" % root,
                      code=USAGE)
    name = worker_name(root, info, name, conf)
    branch = branch or D.git_branch(root)
    prod = branch in D.PROD
    note = None
    if not prod:
        note = "Workers have no branch previews here; branch %s deployed the production Worker %s" % (branch, name)
        say("  note: " + note)
    tok, acc = _creds()
    if info["kind"] == "worker-api":
        say("  uploading %s to your Cloudflare Workers as %s ..." % (os.path.relpath(info["file"], root), name))
        upload(acc, tok, name, info["file"])
        url = "https://%s.%s.workers.dev" % (name, workers_subdomain(acc, tok))
        via = "api"
    else:
        say("  wrangler deploy (%s) as %s ..." % (os.path.basename(info["config"]), name))
        txt = wrangler_deploy(root, info, acc, tok, name)
        m = [u for u in re.findall(r"https://[a-z0-9.-]+\.workers\.dev", txt) if u.startswith("https://%s." % name)]
        url = m[-1] if m else "https://%s.%s.workers.dev" % (name, workers_subdomain(acc, tok))
        via = "wrangler"
    res = {"kind": "worker", "name": name, "url": url, "via": via, "branch": branch, "production": prod, "account": acc}
    if note:
        res["note"] = note
    if check:
        from .lpc import ship
        v = ship.verify(url, wait)
        res.update(verified=v["ok"], status=v["status"], verify_secs=v["secs"])
    return res


def text(res):
    lines = ["", "Live:", "  worker    %s   (your Cloudflare Workers, %s)" % (res["url"], "wrangler deploy" if res["via"] == "wrangler" else "API upload")]
    if "verified" in res:
        lines.append("  checked   %s" % ("HTTP 200 in %s s" % res["verify_secs"] if res["verified"] else
                                        "no HTTP 200 yet (last answer: %s); a new workers.dev name can take a minute" % (res["status"] or "none")))
    return "\n".join(lines)
