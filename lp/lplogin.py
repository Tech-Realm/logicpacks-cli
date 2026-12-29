"""`lp login` / `lp logout`: sign this computer in to LogicPacks with the browser (device code on logicpacks.io/access).

The browser's own LogicPacks sign-in (Google or email) approves the code; the registry then makes one managed key for this
computer ("lp login: <host>", services compute + models when the account has them) and hands it to this command once. The
key is kept in the local vault as LOGICPACKS_API_KEY and is what `lp deploy`, `lp agent`, the MCP tools and CI use. Inside a
LogicPacks machine nothing is needed: the machine already carries its owner's key.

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
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": "HTTP %d" % e.code}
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


def start():
    code, d = _post("/v1/web/access/device/start", {"client": _client()})
    if code != 200:
        raise LpError("LogicPacks sign-in: %s" % (d.get("error") or code))
    util.save_json(util.path(PENDING), {"device_code": d["device_code"], "user_code": d["user_code"],
                                        "until": time.time() + d.get("expires_in", 600), "interval": d.get("interval", 3)})
    try:
        os.chmod(util.path(PENDING), 0o600)
    except OSError:
        pass
    return d


def wait(d, quiet=False):
    until = time.time() + d.get("expires_in", 600) if "expires_in" in d else d["until"]
    while time.time() < until:
        code, r = _post("/v1/web/access/device/poll", {"device_code": d["device_code"]})
        if code == 200 and r.get("status") == "approved":
            _store(r)
            try:
                os.remove(util.path(PENDING))
            except OSError:
                pass
            r.pop("secret", None)
            return r
        if code == 200:
            time.sleep(max(2, d.get("interval", 3)))
            continue
        if code == 429:
            time.sleep(10)
            continue
        raise LpError(r.get("error") or "sign-in failed (%s)" % code)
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
    util.uncache("me-")
    util.uncache("regme-")
    if getattr(a, "handle", None) or getattr(a, "registry", None):
        from . import keycmds
        return keycmds.login(a)
    if in_machine() and not getattr(a, "force", False):
        msg = "Inside a LogicPacks workspace you are already signed in as @%s (the workspace carries its owner's key)." % (
            os.environ.get("LP_HANDLE") or "you")
        print(json.dumps({"ok": True, "machine": os.environ.get("LP_MACHINE"), "handle": os.environ.get("LP_HANDLE")}) if getattr(a, "json", False) else msg)
        return 0
    if in_machine():
        sys.stderr.write("Careful: this puts your whole account into this workspace. Everyone with a shell here can then use it.\n")
    if getattr(a, "finish", False):
        p = util.load_json(util.path(PENDING), None)
        if not p:
            raise LpError("no sign-in waiting: run `lp login --start` first")
        return _done(a, wait(p))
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
    had = False
    try:
        v = _vault()
        if v.get(KEY):
            v.delete(KEY)
            had = True
    except Exception:
        pass
    c = util.config()
    who = (c.pop("login", None) or {})
    util.save_config(c)
    off = had and _switch_off(who, c)
    if off:
        print("Signed out here, and this computer's key%s is switched off on your account." % (
            " \"%s\"" % who.get("key_name") if who.get("key_name") else ""))
    elif had:
        print("Signed out here: the key is gone from this computer. To switch it off everywhere: https://logicpacks.io/access?tab=keys"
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
    if out["source"] and check:
        try:
            from . import deploy
            me = deploy.me(timeout=10)
            out.update(handle=out.get("handle") or me.get("handle"), deploy_handle=me.get("handle"), tier=me.get("tier"),
                       credits=me.get("credits"), apps=me.get("apps"))
        except Exception as e:
            out["check"] = str(e)[:200]
    return out
