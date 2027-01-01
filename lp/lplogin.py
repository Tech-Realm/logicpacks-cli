"""`lp login` / `lp logout`: sign this computer in to LogicPacks with the browser (device code on logicpacks.io/access).

The browser's own LogicPacks sign-in (Google or email) approves the code; the registry then makes one managed key for this
computer ("lp login: <host>", services compute + models when the account has them) and hands it to this command once. The
key is kept in the local vault as LOGICPACKS_API_KEY and is what `lp deploy`, `lp agent`, the MCP tools and CI use. Inside a
LogicPacks workspace nothing is needed: the workspace already carries its owner's key.

  lp login                     open the browser, approve, done
  lp login --no-browser        print the link (SSH sessions, servers)
  lp login --start / --finish  for agents: --start prints the link and code as JSON, --finish waits for the approval
  lp login --handle NAME       the older pack-registry sign-in (this computer's signing key for publishing packs)
  lp logout                    forget the key here; switched off too when this computer has the signing key (else on /access)
"""
import json
import os
import platform
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from . import net, util
from .util import LpError

KEY = "LOGICPACKS_API_KEY"
API = os.environ.get("LP_ACCESS_API") or "https://api.logicpacks.io"
PENDING = "login-pending.json"


def _post(path, body, timeout=30):
    req = urllib.request.Request(API + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "lp-login"})
    try:
        with net.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": "HTTP %d" % e.code}
        if isinstance(d, dict) and d.get("error") == "origin_offline":      # the bare code was printed (r2-deploy-cli-text-nits 9)
            from .deploy import offline_text
            d = dict(d, error=offline_text(d))
        return e.code, d
    except urllib.error.URLError as e:
        raise LpError("cannot reach %s: %s" % (API.split("/")[2], e.reason))


def _vault():
    from .vault import Vault
    return Vault()


def stored_key():
    try:
        return _vault().get(KEY)
    except Exception:
        return None


def api_key():
    """The LogicPacks key this computer acts with: the env (CI, machines) first, then `lp login`'s."""
    return os.environ.get(KEY) or stored_key()


def in_machine():
    return bool(os.environ.get("LP_MACHINE") and os.environ.get("LPD_TOKEN"))


def _client():
    host = (socket.gethostname() or "computer").split(".")[0][:40]
    if os.environ.get("GITHUB_ACTIONS"):
        host = "github-actions"
    return "%s (%s)" % (host, platform.system().lower() or "?")


def _store(d):
    from . import scan
    meta = {"placeholder": "lp_sealed_" + os.urandom(10).hex(), "hint": scan.mask(d["secret"]), "provider": "logicpacks",
            "hosts": ["api.logicpacks.io", "deploy.logicpacks.io"], "packs": [], "rate": 0, "created": util.now()}
    v = _vault()
    old = (v.meta().get(KEY) or {}).get("placeholder")
    if old:
        meta["placeholder"] = old
    v.put(KEY, d["secret"], meta)
    c = util.config()
    k = d.get("key") or {}
    c["login"] = {"handle": d.get("handle"), "key_id": k.get("id"), "key_name": k.get("name"), "services": k.get("services"),
                  "at": int(time.time())}
    util.save_config(c)


def _can_open_browser():
    if os.environ.get("SSH_CONNECTION") and not os.environ.get("DISPLAY"):
        return False
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    return True


MAX_PENDING = 5      # codes `--start` handed out that `--finish` still waits for: any one the person approves signs in


def pending():
    """The sign-in codes still waiting (newest last). An older single-dict file is read as one."""
    p = util.load_json(util.path(PENDING), None)
    rows = p.get("pending") if isinstance(p, dict) and "pending" in p else ([p] if isinstance(p, dict) and p.get("device_code") else [])
    return [r for r in rows if isinstance(r, dict) and r.get("device_code") and r.get("until", 0) > time.time()]


def _save_pending(rows):
    if not rows:
        try:
            os.remove(util.path(PENDING))
        except OSError:
            pass
        return
    util.save_json(util.path(PENDING), {"pending": rows[-MAX_PENDING:]})
    try:
        os.chmod(util.path(PENDING), 0o600)
    except OSError:
        pass


def start():
    code, d = _post("/v1/web/access/device/start", {"client": _client()})
    if code != 200:
        raise LpError("LogicPacks sign-in: %s" % (d.get("error") or code))
    # a second --start adds a code, it does not replace the first: a link already shown to the person still works
    _save_pending(pending() + [{"device_code": d["device_code"], "user_code": d["user_code"], "verify_url": d.get("verify_url"),
                                "until": time.time() + d.get("expires_in", 600), "interval": d.get("interval", 3)}])
    return d


def wait(d, quiet=False):
    """Poll until one of the codes is approved. d: one code (the start answer or a pending row) or a list of pending rows."""
    rows = d if isinstance(d, list) else [d]
    for r in rows:
        r.setdefault("until", time.time() + r.get("expires_in", 600))
    while rows:
        for p in list(rows):
            if time.time() >= p["until"]:
                rows.remove(p)
                continue
            code, r = _post("/v1/web/access/device/poll", {"device_code": p["device_code"]})
            if code == 200 and r.get("status") == "approved":
                _store(r)
                _save_pending([])          # signed in: the other codes are not needed any more
                r.pop("secret", None)
                return r
            if code == 429:
                time.sleep(10)
            elif code != 200:
                if len(rows) == 1:
                    raise LpError(r.get("error") or "sign-in failed (%s)" % code)
                rows.remove(p)      # that code is gone (denied, expired): wait for the others
        if rows:
            time.sleep(max(2, min(x.get("interval", 3) for x in rows)))
    raise LpError("the sign-in code expired: run `lp login` again")


def _done(a, r):
    k = r.get("key") or {}
    res = {"ok": True, "handle": r["handle"], "key": {"name": k.get("name"), "services": k.get("services"), "hint": k.get("hint")},
           "stored": KEY + " (local vault, this computer only)"}
    if getattr(a, "json", False):
        print(json.dumps(res, indent=2))
    else:
        print("Signed in as @%s. This computer has its own key (%s): %s." % (r["handle"], k.get("name"), ", ".join(k.get("services") or [])))
        print("Next: `lp deploy` in your project folder. Switch the key off any time: https://logicpacks.io/access?tab=keys")
    return 0


def login(a):
    """lp login. With --json (or --start, which always answers JSON) an error is one JSON line too: {"ok": false, "error": ...}."""
    try:
        return _login(a)
    except LpError as e:
        if not (getattr(a, "json", False) or getattr(a, "start", False)):
            raise
        print(json.dumps({"ok": False, "error": str(e)}))
        return e.code


def _login(a):
    util.uncache("me-")
    util.uncache("regme-")
    agent_flow = getattr(a, "start", False) or getattr(a, "finish", False)
    if getattr(a, "handle", None) or (getattr(a, "registry", None) and not agent_flow):
        from . import keycmds
        return keycmds.login(a)
    if getattr(a, "registry", None):         # --registry with --start/--finish: the pack registry to use, the browser sign-in as asked
        c = util.config()
        c["registry"] = a.registry.rstrip("/")
        util.save_config(c)
    if in_machine() and not getattr(a, "force", False):
        msg = "Inside a LogicPacks workspace you are already signed in as @%s (the workspace carries its owner's key)." % (
            os.environ.get("LP_HANDLE") or "you")
        as_json = getattr(a, "json", False) or agent_flow       # --start / --finish promise JSON to the agent that runs them
        print(json.dumps({"ok": True, "signed_in": True, "machine": os.environ.get("LP_MACHINE"), "handle": os.environ.get("LP_HANDLE"),
                          "note": msg}) if as_json else msg)
        return 0
    if in_machine():
        sys.stderr.write("Careful: this puts your whole account into this workspace. Everyone with a shell here can then use it.\n")
    if getattr(a, "finish", False):
        rows = pending()
        if not rows:
            raise LpError("no sign-in waiting: run `lp login --start` first")
        left = max(1, int((max(r["until"] for r in rows) - time.time()) / 60 + 0.999))
        sys.stderr.write("Waiting for approval of %s (expires in %d min) ...\n" % (
            " or ".join("%s at %s" % (r["user_code"], r.get("verify_url") or "logicpacks.io/access/device") for r in rows), left))
        sys.stderr.flush()
        return _done(a, wait(rows))
    d = start()
    if getattr(a, "start", False):
        print(json.dumps({"verify_url": d["verify_url"], "user_code": d["user_code"], "expires_in": d.get("expires_in"),
                          "next": "Open verify_url, sign in, check the code and click Allow; then run `lp login --finish`."}, indent=2))
        return 0
    print("Sign in to LogicPacks: open this link and click Allow (check the code: %s)\n  %s" % (d["user_code"], d["verify_url"]))
    if not getattr(a, "no_browser", False) and _can_open_browser():
        try:
            webbrowser.open(d["verify_url"])
        except Exception:
            pass
    print("Waiting for the browser ...")
    sys.stdout.flush()
    return _done(a, wait(d))


def _revoke_self(key):
    """Ask the registry to switch off this computer's own key with that key (POST /v1/web/access/keys/revoke-self).
    "revoked", "dead" (401: already switched off), "workspace" (403 launcher_only: a workspace's key, not ours to end) or None
    (no such route yet, offline, anything else): logout never waits on it (r3-signin-logout-key-stays-valid)."""
    if not key or not str(key).startswith("lpk_"):
        return None
    req = urllib.request.Request(API + "/v1/web/access/keys/revoke-self", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "lp-login", "Authorization": "Bearer " + key})
    try:
        with net.urlopen(req, timeout=10) as r:
            d = json.loads(r.read() or b"{}")
            return "revoked" if r.status == 200 and d.get("ok") else None
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read() or b"{}")
        except ValueError:
            d = {}
        kind = d.get("kind") if isinstance(d, dict) else None
        if e.code == 401:
            return "dead"
        if e.code == 403 and kind == "launcher_only":
            return "workspace"
        return None
    except Exception:
        return None


def _switch_off(who, cfg):
    """Revoke this computer's own login key on the account, when this computer can sign for that account (its pack-registry
    signing key, same @handle). The key itself cannot revoke itself, so without the signing key the person does it on /access."""
    from . import client
    kid, h = who.get("key_id"), who.get("handle")
    if not kid or not h or cfg.get("handle") != h or not client.have_identity():
        return False
    try:
        from . import credits
        credits.call("DELETE", "/v1/account/tokens/" + urllib.parse.quote(str(kid), safe=""), timeout=15)
        return True
    except Exception:
        return False


def logout(a):
    util.uncache("me-")
    util.uncache("regme-")
    had, said = False, None
    try:
        v = _vault()
        key = v.get(KEY)
        if key:
            said = _revoke_self(key)      # first, while the key is still here; the local key goes whatever it answers
            v.delete(KEY)
            had = True
    except Exception:
        pass
    c = util.config()
    who = (c.pop("login", None) or {})
    util.save_config(c)
    if said == "dead":
        print("Signed out here. This computer's key was already switched off on your account.")
        return 0
    off = had and (said == "revoked" or _switch_off(who, c))
    if off:
        print("Signed out here, and this computer's key%s is switched off on your account." % (
            " \"%s\"" % who.get("key_name") if who.get("key_name") else ""))
    elif had:
        print("Signed out here; the key is still valid until it ends or you revoke it on https://logicpacks.io/access?tab=keys"
              + (" (key \"%s\")" % who.get("key_name") if who.get("key_name") else ""))
    else:
        print("This computer had no LogicPacks sign-in.")
    return 0


def account(check=True):
    """Who this computer acts as on LogicPacks (for `lp whoami`): source, handle, and the deploy node's view when it answers."""
    c = util.config().get("login") or {}
    out = {"source": None}
    if in_machine():
        out.update(source="machine", handle=os.environ.get("LP_HANDLE"), machine=os.environ.get("LP_MACHINE"))
    elif os.environ.get(KEY):
        out.update(source="env " + KEY)
    elif stored_key():
        out.update(source="lp login", handle=c.get("handle"), key=c.get("key_name"), services=c.get("services"))
    from . import deploy
    out["signin"] = deploy.signin_kind()      # what lp deploy and lp gpu really use; in a workspace a sign-in made there wins over its own
    if not out["source"] and out["signin"].get("kind"):
        # `lp deploy login --code` (vault LPD_TOKEN) or LPD_TOKEN: lp deploy and lp gpu work with it, and whoami said "not signed in"
        # (r1-deploy-delete-raw-json-whoami-signin)
        out["source"] = "deploy login" if out["signin"].get("from") == "vault " + deploy.LPD_KEY else out["signin"]["from"]
    if out["source"] and check:
        try:
            from . import deploy
            me = deploy.me(timeout=10)
            out.update(handle=out.get("handle") or me.get("handle"), deploy_handle=me.get("handle"), tier=me.get("tier"),
                       credits=me.get("credits"), apps=me.get("apps"))
        except Exception as e:
            # Deploy may be switched off for this key, or the key is not valid: the AI gateway's /check names the account too
            gw = None
            try:
                from .agent import Gateway
                gw = Gateway().check()
            except Exception:    # noqa: BLE001
                pass
            if isinstance(gw, dict) and gw.get("account"):
                out["handle"] = out.get("handle") or str(gw["account"]).lstrip("@")
            if getattr(e, "http", None) == 401 and gw is None:       # Deploy refused the key and the gateway did not take it either
                out["invalid"] = True
                out["check"] = ("This LogicPacks key is not valid (mistyped, revoked or expired). Make a new one at "
                                "https://logicpacks.io/access?tab=keys, or sign in with: lp login")
            else:
                out["check"] = _first_sentences(getattr(e, "said", None) or str(e))
    return out


def _first_sentences(text, most=200):
    """Whole sentences up to `most` characters (a server message is never cut mid-word)."""
    text = " ".join(str(text).split())
    if len(text) <= most:
        return text
    cut = text[:most]
    end = max(cut.rfind(". "), cut.rfind(": "))
    return (cut[:end + 1] if end > 40 else cut.rsplit(" ", 1)[0] + " ...").rstrip()
