"""`lp keys host cloudflare KEY...`: serve keys from a Worker in the OWNER's own Cloudflare account.

The owner's Cloudflare API token is used through keyd (a placeholder swapped in only for api.cloudflare.com), so lp never
holds it. Each key value is written by this machine straight into the owner's account as a Worker secret (LPKEY_<NAME>):
LogicPacks servers are not on that path and never see it. The Worker (lp/keyhost_worker.js) runs the same checks as keyd.
Keys with endpoint rules (lp overlay) are refused: the Worker does not evaluate them, and loosening silently is worse.
"""
import json
import os
import pkgutil
import time
import urllib.error
import urllib.request

from . import util
from .util import LpError

API = "https://api.cloudflare.com/client/v4"
COMPAT = "2026-11-01"


class CF:
    """Cloudflare API calls through keyd with the token as a placeholder."""

    def __init__(self, token_key, token_home=None):
        self.token_key = token_key
        self.token_home = token_home or os.environ.get("LP_CF_TOKEN_HOME")

    def _session(self):
        from . import runner
        old = os.environ.get("LP_HOME")
        if self.token_home:
            os.environ["LP_HOME"] = self.token_home
        try:
            env, note = runner.prepare_env(names=[self.token_key])
        finally:
            if self.token_home:
                if old is None:
                    os.environ.pop("LP_HOME", None)
                else:
                    os.environ["LP_HOME"] = old
        if self.token_key not in env:
            raise LpError("no vault key %s (a Cloudflare API token with Workers Scripts:Edit): lp key add %s --hosts api.cloudflare.com"
                          % (self.token_key, self.token_key))
        return env

    def call(self, method, path, body=None, files=None):
        import ssl
        env = self._session()
        ph = env[self.token_key]
        headers = {"Authorization": "Bearer " + ph, "User-Agent": "lp-keyhost/1"}
        data = None
        if files is not None:
            boundary = "lpkh%s" % os.urandom(8).hex()
            parts = []
            for name, (fname, ctype, content) in files.items():
                parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                              % (boundary, name, fname, ctype)).encode() + content + b"\r\n")
            data = b"".join(parts) + ("--%s--\r\n" % boundary).encode()
            headers["Content-Type"] = "multipart/form-data; boundary=%s" % boundary
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        ctx = ssl.create_default_context(cafile=env["SSL_CERT_FILE"])
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": env["HTTPS_PROXY"]}),
                                             urllib.request.HTTPSHandler(context=ctx))
        req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
        try:
            with opener.open(req, timeout=60) as r:
                out = json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            try:
                out = json.loads(e.read().decode())
            except Exception:
                out = {"success": False, "errors": [{"message": "HTTP %d" % e.code}]}
            out["_status"] = e.code
        finally:
            try:
                from . import keyd
                keyd.control("/_lp/session", {"session": env.get("LP_SESSION")}, method="DELETE")
            except Exception:
                pass
        return out


def _ok(out, what):
    if not out.get("success"):
        msg = "; ".join(e.get("message", "") for e in out.get("errors") or []) or str(out)[:200]
        raise LpError("Cloudflare %s failed: %s" % (what, msg))
    return out.get("result")


def worker_source():
    return pkgutil.get_data("lp", "keyhost_worker.js")


def config_for(h, keys, grants, capdocs):
    from . import caps, client
    handle, _, pub = client.identity()
    pubs = [client.b64e(pub)]
    try:
        u = client.Registry().get("/v1/users/%s" % handle)
        pubs += [p for p in (u.get("pubkeys") or []) if p not in pubs]
    except LpError:
        pass
    from . import __version__
    return {"owner": handle, "owner_pubs": pubs, "registry": os.environ.get("LP_PUBLIC_REGISTRY_URL") or util.registry_url(), "registry_pub": client.b64e(client.registry_pub()),
            "host_id": h["host_id"] if "host_id" in h else None, "keys": keys, "grants": grants,
            "revoked": [gid for gid, g in grants.items() if g.get("revoked")], "caps": capdocs, "pricing": caps.pricing(),
            "version": __version__}


def push(hid, h):
    """Full state to the Worker: code (same version as this lp), LP_CONFIG, one secret per hosted key; secrets of keys
    no longer hosted are deleted."""
    from . import caps, vault
    cf = CF(h.get("token_key") or "CLOUDFLARE_API_TOKEN")
    acc, name = h["account"], h["worker"]
    v = vault.Vault()
    meta = v.meta()
    for k in h.get("keys") or []:
        if os.path.exists(os.path.join(util.home(), "overlay", "%s.json" % k)):
            raise LpError("%s has endpoint rules (lp overlay); a Cloudflare Worker does not evaluate them. Use an own host "
                          "(lp keys host install) or managed for this key, or remove its rules first" % k)
    keys = {k: {x: meta[k].get(x) for x in ("placeholder", "hosts", "packs", "rate")} for k in h.get("keys") or [] if k in meta}
    grants = {gid: g for gid, g in (util.load_json(util.path("grants.json"), {}) or {}).items() if g.get("key") in keys}
    capdocs = {k: caps.load(k) for k in keys if caps.load(k)}
    hh = dict(h, host_id=hid)
    meta_up = {"main_module": "worker.js", "compatibility_date": COMPAT,
               "bindings": [{"type": "durable_object_namespace", "name": "LEDGER", "class_name": "Ledger"}],
               "keep_bindings": ["secret_text"]}
    if not h.get("migrated"):
        meta_up["migrations"] = {"new_tag": "v1", "new_sqlite_classes": ["Ledger"]}
    _ok(cf.call("PUT", "/accounts/%s/workers/scripts/%s" % (acc, name), files={
        "metadata": ("metadata.json", "application/json", json.dumps(meta_up).encode()),
        "worker.js": ("worker.js", "application/javascript+module", worker_source())}), "worker upload")
    hs_all = util.load_json(util.path("keyhosts.json"), {}) or {}
    if hid in hs_all:
        hs_all[hid]["migrated"] = True
        util.save_json(util.path("keyhosts.json"), hs_all)
    _ok(cf.call("PUT", "/accounts/%s/workers/scripts/%s/secrets" % (acc, name),
                {"name": "LP_CONFIG", "text": json.dumps(config_for(hh, keys, grants, capdocs)), "type": "secret_text"}), "config")
    values = v.all_values()
    try:
        for k in keys:
            _ok(cf.call("PUT", "/accounts/%s/workers/scripts/%s/secrets" % (acc, name),
                        {"name": "LPKEY_" + k, "text": values[k], "type": "secret_text"}), "secret %s" % k)
    finally:
        del values
    have = _ok(cf.call("GET", "/accounts/%s/workers/scripts/%s/secrets" % (acc, name)), "list secrets") or []
    deleted = []
    for s in have:
        n = s.get("name", "")
        if n.startswith("LPKEY_") and n[6:] not in keys:
            _ok(cf.call("DELETE", "/accounts/%s/workers/scripts/%s/secrets/%s" % (acc, name, n)), "delete secret")
            deleted.append(n[6:])
    return {"ok": True, "keys": sorted(keys), "deleted": deleted, "grants": len(grants)}


def _signed_worker(h, path):
    from . import keyhost
    return keyhost._signed("GET", h["url"].rstrip("/") + path)


def status(hid, h):
    return _signed_worker(h, "/v1/host/status")


def pull_logs(hid, h):
    from . import keyhost
    since = float(h.get("log_since") or 0)
    out = _signed_worker(h, "/v1/host/log?since=%s" % since)
    rows, evs = out.get("calls") or [], out.get("cap_events") or []
    d = os.path.join(util.home(), "calls")
    os.makedirs(d, exist_ok=True)
    for r in rows:
        r["via"] = "host:%s" % h.get("name")
        with open(os.path.join(d, time.strftime("%Y-%m-%d", time.gmtime(r.get("ts", 0))) + ".jsonl"), "a") as f:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    if evs:
        from . import caps
        with open(os.path.join(caps.cdir(), "events.jsonl"), "a") as f:
            for e in evs:
                f.write(json.dumps(dict(e, via="host:%s" % h.get("name")), sort_keys=True) + "\n")
    hs = keyhost.my_hosts()
    if hid in hs:
        hs[hid]["log_since"] = max([since] + [float(x.get("ts", 0)) for x in rows + evs])
        keyhost.save_hosts(hs)
    return {"calls": len(rows), "cap_events": len(evs)}


def cmd(a):
    from . import client, keyhost
    if not client.have_identity():
        raise LpError("sign in first (lp login)")
    handle = util.config().get("handle")
    hs = keyhost.my_hosts()
    cur = [(hid, h) for hid, h in hs.items() if h.get("mode") == "cloudflare"]
    if a.off:
        if not cur:
            raise LpError("no Cloudflare key host")
        hid, h = cur[0]
        out = keyhost.set_keys(hid, a.keys, on=False)
        print("%s: back to self-hosted; Worker secrets deleted: %s" % (", ".join(a.keys), ", ".join(out.get("deleted") or []) or "-"))
        return 0
    cf = CF(a.token_key)
    if cur:
        hid, h = cur[0]
    else:
        acc = a.account
        if not acc:
            accs = _ok(cf.call("GET", "/accounts"), "list accounts") or []
            if len(accs) != 1:
                raise LpError("the token sees %d accounts; pass --account <id>" % len(accs))
            acc = accs[0]["id"]
        name = a.name or ("lp-keyhost-%s" % handle.replace("_", "-"))
        sub = (_ok(cf.call("GET", "/accounts/%s/workers/subdomain" % acc), "workers.dev subdomain") or {}).get("subdomain")
        if not sub:
            raise LpError("this Cloudflare account has no workers.dev subdomain yet (open Workers once in the dashboard)")
        hid = "cf_" + os.urandom(8).hex()
        h = {"name": name, "mode": "cloudflare", "account": acc, "worker": name, "token_key": a.token_key,
             "url": "https://%s.%s.workers.dev" % (name, sub), "x_pub": None, "host_pub": None, "keys": [],
             "created": util.now(), "fixed_url": True}
        hs[hid] = h
        keyhost.save_hosts(hs)
    out = keyhost.set_keys(hid, a.keys, on=True) if a.keys else push(hid, h)
    h = keyhost.my_hosts()[hid]
    try:
        _ok(cf.call("POST", "/accounts/%s/workers/scripts/%s/subdomain" % (h["account"], h["worker"]), {"enabled": True}), "enable workers.dev")
    except LpError:
        pass
    keyhost.register_at_registry(hid, h)
    print("Worker %s in your Cloudflare account serves: %s\n%s\nLogicPacks servers never see these keys. Check: lp keys status"
          % (h["worker"], ", ".join(out.get("keys") or []) or "-", h["url"]))
    return 0
