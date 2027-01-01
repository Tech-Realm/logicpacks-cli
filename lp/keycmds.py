"""lp key add|ls|kill|policy, lp keys (overlay), lp share|revoke|grants, lp login|whoami."""
import getpass
import json
import os
import re
import secrets
import sys
import time

from . import scan, util
from .util import LpError

NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
PROVIDER_HOSTS = {
    "openai": ["api.openai.com"], "anthropic": ["api.anthropic.com"], "groq": ["api.groq.com"],
    "openrouter": ["openrouter.ai"], "glm": ["open.bigmodel.cn", "api.z.ai"], "cloudflare": ["api.cloudflare.com"],
    "github": ["api.github.com", "github.com", "uploads.github.com"], "shopify": ["*.myshopify.com"],
    "whop": ["api.whop.com"], "freemius": ["api.freemius.com"], "replicate": ["api.replicate.com"],
    "apify": ["api.apify.com"], "stripe": ["api.stripe.com"], "resend": ["api.resend.com"],
    "posthog": ["*.posthog.com"], "godaddy": ["api.godaddy.com"], "upwork": ["www.upwork.com", "api.upwork.com"],
    "huggingface": ["huggingface.co", "api-inference.huggingface.co"], "deepseek": ["api.deepseek.com"],
    "gemini": ["generativelanguage.googleapis.com"], "google": ["*.googleapis.com"],
    "discord": ["discord.com", "discordapp.com"], "slack": ["hooks.slack.com", "slack.com"],
    "telegram": ["api.telegram.org"], "nylas": ["api.us.nylas.com"],
    # the providers of the web's own-keys lists too (r2-keys-provider-no-hosts)
    "mistral": ["api.mistral.ai"], "together": ["api.together.xyz", "api.together.ai"], "xai": ["api.x.ai"],
}


def _vault():
    from . import vault
    return vault.Vault()


def _reload_keyd():
    try:
        from . import keyd
        keyd.control("/_lp/reload", {})
    except Exception:
        pass


def _csv(s):
    return [x.strip() for x in (s or "").split(",") if x.strip()]


# multi-label public suffixes: a wildcard directly on one of them matches every site under it (same list as the server guard)
PUBLIC_SUFFIXES = {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp", "com.br", "com.cn",
                   "com.mx", "co.in", "co.za", "com.tr", "com.sg", "com.hk", "github.io", "pages.dev", "workers.dev", "vercel.app",
                   "netlify.app", "herokuapp.com", "appspot.com", "cloudfront.net", "azurewebsites.net"}
HOST = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]{0,62})?(\.[a-z0-9]([a-z0-9-]{0,62})?)*(:\d{1,5})?$")


def check_hosts(hosts):
    """--hosts as host names: the value goes only to these hosts, so a pattern that matches everything (*, *.com), a URL or a
    path is refused with the reason (keyd matches hosts with fnmatch: '*' would send the real key to any https host)."""
    out = []
    for h in hosts:
        x = h.strip().lower()
        why = None
        if "://" in x or "/" in x or "?" in x or "#" in x:
            why = "give the host name only, not a URL or a path (e.g. api.openai.com)"
        elif x.strip("*.") == "":
            why = "a pattern that matches every host would send the real key anywhere"
        elif "*" in (x[2:] if x.startswith("*.") else x):
            why = "a * is allowed only at the start, as *.example.com (any subdomain of example.com)"
        elif x.startswith("*.") and ("." not in x[2:].split(":")[0] or x[2:].split(":")[0] in PUBLIC_SUFFIXES):
            why = "%s matches every site under a public suffix; name the site, e.g. *.example.com" % x
        elif not HOST.match(x):
            why = "not a host name (letters, digits, dots and dashes, optionally :port)"
        if why:
            raise LpError("refused --hosts %r: %s. The key is sent only to the hosts you list." % (h, why))
        out.append(x)
    return out


def check_rate(rate):
    if rate is not None and rate < 0:
        raise LpError("refused --rate %s: give 0 (no limit) or more calls a minute" % rate)
    return rate


def scope_packs(s):
    """--packs as stored: each pack as its space/pack id (a bare name, @handle/pack or folder path of a pack on this
    computer is resolved now), so the scope means that one pack, not any pack with the same name."""
    from . import packs
    out = []
    for x in _csv(s):
        r = packs.norm_ref(x)
        try:
            pid = packs.pack_id(packs.resolve_pack(r, fetch=False))
        except LpError as e:
            if "several spaces" in str(e):
                raise LpError("--packs %s: %s" % (x, e))
            if "/" not in r:
                raise LpError("--packs %s: no pack of that name on this computer; name it as space/pack "
                              "(e.g. @handle/pack or <space>/%s)" % (x, r))
            pid = r   # a space/pack not fetched here yet: kept as named
        if "/" not in pid:
            # a folder outside any space (the pack's source folder in the cwd): the scope is its pushed copy, space/pack
            hits = sorted({p["space"] for p in packs.local_packs() if p["name"] == pid and p.get("space")})
            if len(hits) == 1:
                pid = "%s/%s" % (hits[0], pid)
            elif len(hits) > 1:
                raise LpError("--packs %s: pack %s is in several spaces: %s (name it as space/pack)" % (x, pid, ", ".join(hits)))
        if pid not in out:
            out.append(pid)
    return out


def read_value(name):
    if sys.stdin is not None and not sys.stdin.isatty():
        v = sys.stdin.read()
    else:
        v = getpass.getpass("value for %s (hidden): " % name)
    v = v.rstrip("\r\n")
    if not v.strip():
        raise LpError("empty value")
    if "\n" in v.strip():
        raise LpError("one value per key (got several lines)")
    return v.strip()


def policy_obj(name, m):
    return {"v": 1, "name": name, "hosts": m.get("hosts") or [], "packs": m.get("packs") or [], "rate": m.get("rate") or 0}


def sync_key(name, m):
    """Send masked metadata (never the value) + an owner-signed policy to the registry."""
    from . import client, ed25519
    if not client.have_identity():
        return False
    h, sk, _ = client.identity()
    pol = policy_obj(name, m)
    sig = client.b64e(ed25519.sign(sk, json.dumps(pol, sort_keys=True, separators=(",", ":")).encode()))
    # "…***": not even masked characters of a key leave this machine (LogicPacks never sees key values)
    client.Registry().post("/v1/keys", {"name": name, "hint": "…***", "provider": m.get("provider"),
                                        "placeholder": m["placeholder"], "hosts": m.get("hosts") or [],
                                        "packs": m.get("packs") or [], "rate": m.get("rate") or 0,
                                        "policy": pol, "policy_sig": sig})
    return True


def key_add(a):
    name = a.name
    if getattr(a, "value", None) is not None:      # never echoed back: argparse printed "unrecognized arguments: <the secret>" (r5-keys-keys-help-stdin-echo)
        raise LpError("a key's value is never taken on the command line (it stays in your shell history). Nothing was stored. "
                      "Pipe it in: printf %%s \"$VALUE\" | lp key add %s --stdin, or run lp key add %s for a hidden prompt" % (name, name), code=2)
    if not NAME.match(name):
        raise LpError("key names are env-style UPPER_SNAKE (e.g. OPENAI_API_KEY)")
    v = _vault()
    meta = v.meta()
    if name in meta and not a.force:
        raise LpError("%s exists (use --force to replace, or lp key kill %s)" % (name, name))
    hosts = check_hosts(_csv(a.hosts))   # before the value is read: bad --hosts, --rate or --packs stop here
    check_rate(a.rate)
    scope = scope_packs(a.packs)
    value = read_value(name)
    provider = (a.provider or "").lower() or None
    if provider and provider not in PROVIDER_HOSTS and not a.hosts:
        sys.stderr.write("lp: lp does not know where %s keys go: give the hosts with --hosts (lp key policy %s --hosts ...). Known providers: %s\n"
                         % (provider, name, ", ".join(sorted(PROVIDER_HOSTS))))
    if len(value) < 8:
        sys.stderr.write("lp: that value is only %d characters long: is it the whole key?\n" % len(value))
    hosts = hosts or PROVIDER_HOSTS.get(provider or "", [])
    m = {"placeholder": (meta.get(name) or {}).get("placeholder") or "lp_sealed_" + secrets.token_hex(10),
         "hint": scan.mask(value), "provider": provider, "hosts": hosts, "packs": scope, "rate": a.rate,
         "created": util.now()}
    v.put(name, value, m)
    del value
    _reload_keyd()
    print("stored %s (%s) hosts=%s" % (name, m["hint"], ",".join(hosts) or "NONE"))
    if not hosts:
        print("note: no allowed hosts yet, keyd will not send it anywhere: lp key policy %s --hosts api.example.com" % name)
    if not a.no_sync:
        try:
            if sync_key(name, m):
                print("registry: masked metadata synced")
        except LpError as e:
            print("registry: not synced (%s)" % e)
    return 0


def key_ls(a):
    meta = _vault().meta()
    grants = util.load_json(util.path("grants.json"), {}) or {}
    rows = []
    for n in sorted(meta):
        m = meta[n]
        g = [x for x in grants.values() if x["key"] == n and not x.get("revoked") and x["exp"] > util.now()]
        rows.append({"name": n, "masked": m["hint"], "provider": m.get("provider"), "hosts": m.get("hosts"),
                     "packs": m.get("packs"), "rate": m.get("rate"), "grants": len(g), "placeholder": m["placeholder"]})
    got = [dict(v, placeholder=k) for k, v in sorted((util.load_json(util.path("remote.json"), {}) or {}).items())
           if isinstance(v, dict) and grant_state(dict(v, status="active")) == "active"]
    if a.json:
        print(json.dumps({"keys": rows, "received": [{k: g.get(k) for k in ("name", "owner", "exp", "hosts", "space", "pack")}
                                                     for g in got]}, indent=2))
        return 0
    if not rows and not got:
        print("no keys (lp key add NAME)")
    for r in rows:
        print("%-28s %-10s %-12s hosts=%s%s" % (r["name"], r["masked"], r["provider"] or "-", ",".join(r["hosts"] or []) or "NONE",
                                                "  grants=%d" % r["grants"] if r["grants"] else ""))
    for g in got:     # keys shared with you (use only, the value stays with the owner): `lp keys` has their state
        print("%-28s shared by @%s%s" % (g.get("name"), g.get("owner"), ", until %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(g["exp"]))
                                         if isinstance(g.get("exp"), (int, float)) else ""))
    return 0


def key_policy(a):
    v = _vault()
    meta = v.meta()
    if a.name not in meta:
        raise LpError("no key %s" % a.name)
    m = meta[a.name]
    hosts = check_hosts(_csv(a.hosts)) if a.hosts is not None else None
    check_rate(a.rate)
    if hosts is not None:
        m["hosts"] = hosts
    if a.packs is not None:
        m["packs"] = scope_packs(a.packs)
    if a.rate is not None:
        m["rate"] = a.rate
    if getattr(a, "header", None) is not None:
        m["cred_headers"] = [h.lower() for h in _csv(a.header)]
    if getattr(a, "query", None) is not None:
        m["cred_query"] = _csv(a.query)
    v.save_meta(meta)
    _reload_keyd()
    try:
        sync_key(a.name, m)
    except LpError as e:
        print("registry: not synced (%s)" % e)
    print("%s hosts=%s packs=%s rate=%s" % (a.name, ",".join(m["hosts"]) or "NONE", ",".join(m["packs"]) or "any", m.get("rate") or "-"))
    return 0


def _local_revoke(name, grantee=None):
    gp = util.path("grants.json")
    grants = util.load_json(gp, {}) or {}
    ids = []
    for gid, g in grants.items():
        if g["key"] == name and not g.get("revoked") and (
                grantee is None or str(g["grantee"]).lstrip("@").lower() == str(grantee).lstrip("@").lower()):
            g["revoked"] = util.now()
            ids.append(gid)
    util.save_json(gp, grants)
    return ids


def note_sent_invite(iid, key, to):
    """Remember the key invites I sent (`lp key give` / `lp share KEY`), so a later revoke can close them for good."""
    p = util.path("sent_invites.json")
    d = util.load_json(p, {}) or {}
    d[iid] = {"key": key, "to": str(to).lstrip("@").lower(), "created": util.now()}
    util.save_json(p, d)


def close_sent_invites(name, grantee=None, extra=()):
    """Mark my sent invites for this key (and person) revoked, so keyd never adopts a grant made by accepting one of them later
    (e2e r2: the invite stayed open after `lp revoke`, was accepted and keyd relayed the key). extra: (id, to) pairs found on
    the registry that this computer did not record. Returns the ids marked."""
    p = util.path("sent_invites.json")
    d = util.load_json(p, {}) or {}
    for iid, to in extra:
        d.setdefault(iid, {"key": name, "to": str(to).lstrip("@").lower(), "created": util.now()})
    who = str(grantee).lstrip("@").lower() if grantee else None
    ids = []
    for iid, e in d.items():
        if e.get("key") == name and not e.get("revoked") and (who is None or e.get("to") == who):
            e["revoked"] = util.now()
            ids.append(iid)
    util.save_json(p, d)
    return ids


def sent_invite_revoked(iid):
    e = (util.load_json(util.path("sent_invites.json"), {}) or {}).get(iid or "")
    return bool(e and e.get("revoked"))


def _cancel_key_invites(reg, name, grantee=None):
    """Cancel my pending invites for this key (and person) on the registry, the way `lp unshare` does: an older registry's
    /v1/revoke only revokes accepted grants. Returns [(id, recipient)] cancelled."""
    out = []
    for i in reg.get("/v1/invites", auth=True).get("outgoing", []):
        if i.get("kind") != "key" or i.get("target") != name or i.get("status") != "pending":
            continue
        if grantee and str(i.get("recipient") or "").lower() != grantee:
            continue
        try:
            reg.post("/v1/invites/%s/cancel" % i["id"], {})
            out.append((i["id"], i.get("recipient")))
        except LpError as e:
            if " 409 " not in str(e):   # accepted meanwhile: the revoke below takes that grant back
                raise
    return out


def key_kill(a):
    v = _vault()
    existed = v.delete(a.name)
    ids = _local_revoke(a.name)
    _reload_keyd()
    msg = "killed %s locally (%s); %d grant(s) revoked locally" % (a.name, "deleted" if existed else "was not in the vault", len(ids))
    try:
        from . import client
        if client.have_identity():
            r = client.Registry().delete("/v1/keys/" + a.name)
            msg += "; registry: metadata deleted, %d grant(s) revoked" % len(r.get("revoked_grants", []))
    except LpError as e:
        msg += "; registry not updated (%s) - local revoke already blocks teammates" % e
    print(msg)
    return 0 if existed else 1


# ------------------------------------------------------------------ identity
HANDLE_RE = re.compile(r"^[a-z][a-z0-9_]{2,29}$")


def handle_like(text):
    """The nearest valid handle to what was typed ('UPPER--bad!!' -> 'upper_bad'), or None when nothing is left of it."""
    h = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", str(text or "").lower().lstrip("@"))).strip("_")
    h = re.sub(r"^[^a-z]+", "", h)[:30].rstrip("_")
    return h if HANDLE_RE.match(h) else None


def suggest_handle():
    import getpass as gp
    base = re.sub(r"[^a-z0-9_]", "", (os.environ.get("LP_SUGGEST") or gp.getuser() or "me").lower())
    if not base or not base[0].isalpha():
        base = "u" + base
    base = (base + "___")[:max(3, len(base))][:24]
    try:
        from . import client
        for cand in [base] + ["%s%d" % (base, i) for i in range(2, 50)]:
            if client.Registry(timeout=5).get("/v1/handles/check", params={"handle": cand}).get("available"):
                return cand
    except Exception:
        pass
    return base


def login(a):
    from . import client
    client.no_account_key_here()         # before anything is written, also when a device key is here that the account would take over
    c = util.config()
    if a.registry:
        c["registry"] = a.registry.rstrip("/")
        util.save_config(c)
    handle = (a.handle or c.get("handle") or "").lstrip("@")
    if handle and not HANDLE_RE.match(handle):
        fix = handle_like(handle)
        raise LpError("'%s' is not a handle: handles are 3-30 characters, a-z first, then a-z 0-9 _%s" % (
            handle, (". Try: lp login --handle %s" % fix) if fix else ""))
    if not handle:
        sug = suggest_handle()
        if sys.stdin is not None and sys.stdin.isatty():
            handle = (input("Pick your @handle [%s]: " % sug).strip().lstrip("@").lower() or sug)
        else:
            raise LpError("pick a @handle: lp login --handle %s   (3-30 chars, a-z first, then a-z 0-9 _)" % sug)
    if not HANDLE_RE.match(handle):
        raise LpError("handles are 3-30 chars: a-z first, then a-z 0-9 _")
    _, sk, pk = client.identity(create=True)
    client.Registry().request("POST", "/v1/users", {"handle": handle, "pubkey": client.b64e(pk)}, sign_with=(handle, sk))
    c = util.config()
    c["handle"] = handle
    util.save_config(c)
    client.registry_pub()
    for n, m in _vault().meta().items():
        try:
            sync_key(n, m)
        except LpError:
            pass
    print("Signed in as @%s on %s (this machine's key is sealed in your vault)." % (handle, util.registry_url()))
    return 0


def device_approve(a):
    from . import client
    client.no_account_key_here()         # it would give one more signing key to the account
    try:
        r = client.Registry().post("/v1/device/approve", {"code": a.code})
    except LpError as e:
        if " 404 " not in str(e) + " ":
            raise
        # two sign-ins use XXXX-XXXX codes: this one (another machine's pack-registry signing key) and `lp login` (the browser)
        raise LpError("no machine is waiting with code %s for your pack-registry key. A code from `lp login` (the browser "
                      "sign-in) is not approved here: open the link that `lp login` printed, or enter the code at "
                      "https://logicpacks.io/access/device" % a.code)
    print("Approved device %s: that machine can now run lp login --handle %s" % (r["approved"], util.config().get("handle")))
    return 0


def admin(a):
    from . import client
    if a.action == "event-code":   # lp admin event-code [--rotate --uses N --days N --note text]: the Free plan code for events
        R = client.Registry()
        if a.rotate:
            r = R.request("POST", "/v1/web/access/admin/ops/event-code-rotate", {k: v for k, v in (("uses", a.uses), ("days", a.days),
                          ("note", a.note or None)) if v is not None}, auth=True)
        else:
            r = R.request("POST", "/v1/web/access/admin/ops/event-code", {}, auth=True)
        if not r.get("code"):
            print("No event code yet: lp admin event-code --rotate")
            return 1
        import time as _t
        print("%s  (%s)  %d of %d used, %d people have the plan, about $%.2f, ends %s%s" % (
            r["code"], r["state"], r["uses"], r["cap"], r["people"], r["cost_usd"], _t.strftime("%Y-%m-%d", _t.gmtime(r["expires"])),
            ", note: " + r["note"] if r.get("note") else ""))
        return 0
    if a.action in ("approve", "unlist") and not a.space:
        print("usage: lp admin approve|unlist <space>")
        return 2
    if a.action == "give":   # lp admin give @kamar 3 [--note ...] [--yes]: admin only (the server decides)
        try:
            usd = float(a.amount)
        except (TypeError, ValueError):
            print("usage: lp admin give @handle <dollars> [--note text] [--yes]")
            return 2
        r = client.Registry().request("POST", "/v1/web/access/admin/ops/grant-usd",
                                      {"who": a.space, "usd": usd, "note": a.note, "confirm": bool(a.yes)}, auth=True)
        if r.get("needs_confirm"):
            print(r.get("text") or "Needs --yes")
            return 1
        print("@%s got $%g of credits: %s" % (r["handle"], r["usd"], ", ".join("%s %s" % (k, "{:,}".format(v)) for k, v in (r.get("moves") or {}).items())))
        return 0
    r = client.Registry().post("/v1/spaces/%s/approve" % a.space, {"approve": a.action == "approve"})
    print("%s is now %s" % (r["id"], r["visibility"]))
    return 0


def whoami(a):
    from . import client
    c = util.config()
    print("handle: %s\nregistry: %s\nidentity: %s" % (c.get("handle") or "-", util.registry_url(),
                                                       "yes" if client.have_identity() else "no (lp login --handle <name>)"))
    return 0


# ------------------------------------------------------------------ remote grants (teammate side)
def grant_state(r, now=None):
    """active / expired / revoked for a received grant. A grant past its end is 'expired' (nobody revoked it), unless its owner
    revoked it before then."""
    now = util.now() if now is None else now
    exp, st = r.get("exp"), r.get("status")
    rev = r.get("revoked_at") or r.get("revoked")
    if isinstance(exp, (int, float)) and exp and exp <= now and not (isinstance(rev, (int, float)) and rev and rev < exp):
        return "expired"
    return st or "active"


def received_current(rows):
    """One row per key and owner: the active grant when there is one, else the newest (an old revoked grant is no news once a
    new one is accepted)."""
    best = {}
    for r in rows:
        k = (r.get("name"), r.get("owner"))
        cur = best.get(k)
        rank = (grant_state(r) == "active", r.get("exp") or 0)
        if cur is None or rank > (grant_state(cur) == "active", cur.get("exp") or 0):
            best[k] = r
    return [r for r in rows if best.get((r.get("name"), r.get("owner"))) is r]


def refresh_remote():
    """Pull received grants from the registry into remote.json (placeholder -> owner/key/host). Values never involved."""
    from . import client
    if not client.have_identity():
        return None
    ov = client.Registry(timeout=10).get("/v1/me/keys", auth=True)
    remote = {}
    for r in ov.get("received", []):
        if r["status"] == "active" and r.get("placeholder"):
            remote[r["placeholder"]] = {k: r.get(k) for k in ("owner", "name", "grant", "hosts", "host_url", "exp", "space", "pack")}
    util.save_json(util.path("remote.json"), remote)
    _reload_keyd()
    return ov


def overlay_data(pack=None):
    from . import packs as packmod
    meta = _vault().meta()
    keys = []
    for n, m in sorted(meta.items()):
        keys.append({"name": n, "masked": m["hint"], "via": "own", "usable": bool(m.get("hosts")), "hosts": m.get("hosts"),
                     "packs": m.get("packs") or [], "status": "active" if m.get("hosts") else "no-hosts"})
    err = None
    remote_ov = None
    try:
        remote_ov = refresh_remote()
    except Exception as e:
        err = str(e)
    if remote_ov:
        for r in received_current(remote_ov.get("received", [])):
            st = grant_state(r)
            keys.append({"name": r["name"], "masked": r.get("hint"), "via": "grant:%s" % r["owner"],
                         "usable": st == "active" and bool(r.get("host_url")), "hosts": r.get("hosts"),
                         "status": st if r.get("host_url") or st != "active" else "owner-offline",
                         "exp": r.get("exp"), "space": r.get("space"), "pack": r.get("pack"),
                         "rules": r.get("overlay_rules") or []})
    have = {k["name"] for k in keys if k["usable"]}
    from . import routes as routemod, yamlish
    packs_out = []
    seen = set()
    for p in packmod.local_packs():
        if pack and p["name"] != pack and "%s/%s" % (p["space"], p["name"]) != pack:
            continue
        seen.add((p["space"], p["name"]))
        try:
            pd = yamlish.load_file(os.path.join(p["path"], "pack.yaml")) or {}
        except Exception:
            pd = {}
        chosen, sts = routemod.pick(pd, keys=have)
        item = {"space": p["space"], "pack": p["name"], "env": [{"name": e, "ready": e in have} for e in p["env"]],
                "ready": (chosen is not None) if sts else all(e in have for e in p["env"])}
        if sts:
            item["route"] = chosen and chosen["id"]
            item["routes"] = [{"id": x["id"], "cost": x["cost"], "ready": x["ready"], "missing": x["missing"]} for x in sts]
            item["summary"] = "this pack " + routemod.describe(pd, chosen, sts)
        packs_out.append(item)
    if remote_ov:
        byp = {}
        for n in remote_ov.get("needs", []):
            byp.setdefault((n["space"], n["pack"]), []).append(n["env"])
        for (s, p), envs in byp.items():
            if (s, p) in seen or (pack and p != pack):
                continue
            packs_out.append({"space": s, "pack": p, "env": [{"name": e, "ready": e in have} for e in envs],
                              "ready": all(e in have for e in envs)})
    return {"user": util.config().get("handle"), "keys": keys, "packs": packs_out, "registry_error": err}


def keys_overlay(a):
    d = overlay_data(a.pack)
    if a.json:
        print(json.dumps(d, indent=2))
        return 0
    if not d["keys"] and not d["packs"]:
        print("no keys and no downloaded packs yet (lp key add NAME; lp pack find <topic>)")
    for k in d["keys"]:
        print("%-28s %-10s %-18s %s" % (k["name"], k["masked"] or "", k["via"], k["status"]))
    for p in d["packs"]:
        print("%s/%s: %s%s" % (p["space"], p["pack"], ", ".join("%s%s" % (e["name"], "" if e["ready"] else " (missing)") for e in p["env"]) or "no keys needed",
                               ("  | " + p["summary"]) if p.get("summary") else ""))
    if d["registry_error"]:
        print("(registry: %s)" % d["registry_error"])
    return 0


# ------------------------------------------------------------------ sharing
def revoke(a):
    from . import client
    frm = (a.frm or "").strip().lstrip("@").lower() or None   # share/unshare take @handle, so revoke does too
    ids = _local_revoke(a.name, frm)
    closed = set(close_sent_invites(a.name, frm))   # keyd refuses grants from these invites even if one is accepted later
    _reload_keyd()
    reg_n, reg_err, cancelled = None, None, []
    try:
        if client.have_identity():
            reg = client.Registry()
            cancelled = _cancel_key_invites(reg, a.name, frm)   # first, so an accept racing this revoke is caught below
            close_sent_invites(a.name, frm, extra=cancelled)
            r = reg.post("/v1/revoke", {"key": a.name, "grantee": frm})
            reg_n = len(r.get("revoked", []))
            cancelled = sorted({c[0] for c in cancelled} | set(r.get("cancelled_invites") or []))
    except LpError as e:
        reg_err = str(e)
    who = (" from @" + frm) if frm else ""
    if not ids and not reg_n and not cancelled:
        print("NOTHING revoked: no grant or pending invite of %s%s found locally%s. Check `logicpacks grants`." % (
            a.name, who, "" if reg_err else " or on the registry"), file=sys.stderr)
        if reg_err:
            print("registry not updated (%s)%s" % (reg_err, "; %d invite(s) closed on this computer: keyd will not honour them"
                                                    % len(closed) if closed else ""), file=sys.stderr)
        return 1
    n = max(len(ids), reg_n or 0)    # one grant is one grant, whether this computer or the registry (or both) held it
    msg = "Revoked %d grant%s for %s%s (effective now: no new calls)" % (n, "" if n == 1 else "s", a.name, who) if n else \
        "No grant of %s%s to revoke" % (a.name, who)
    if reg_err:
        msg += "; registry not updated (%s): only this computer stopped it" % reg_err
    if cancelled:
        msg += "; cancelled %d pending invite(s) (%s): they can no longer be accepted" % (len(cancelled), ", ".join(cancelled))
    print(msg)
    return 0


def grants(a):
    from . import client
    local = util.load_json(util.path("grants.json"), {}) or {}
    out = {"given_local": local}
    try:
        if client.have_identity():
            out.update(client.Registry().get("/v1/grants", auth=True))
    except LpError as e:
        out["registry_error"] = str(e)
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    import time as _t

    def _exp(e):
        return "until " + _t.strftime("%Y-%m-%d %H:%M", _t.localtime(e)) if e else ""
    shown = set()
    for gid, g in local.items():
        st = "revoked" if g.get("revoked") else ("expired" if g["exp"] <= util.now() else "active")
        print("given    %-24s -> %-16s %-8s %-22s %s" % (g["key"], g["grantee"], st, _exp(g["exp"]), gid))
        shown.add(gid)
    for g in out.get("given", []):
        if g["id"] in shown:
            continue
        st = "revoked" if g["revoked"] else ("expired" if g["exp"] <= util.now() else "active")
        print("given    %-24s -> %-16s %-8s %-22s %s" % (g["key"], g["grantee"], st, _exp(g["exp"]), g["id"]))
    for g in out.get("received", []):
        st = "revoked" if g["revoked"] else ("expired" if g["exp"] <= util.now() else "active")
        print("received %-24s <- %-16s %-8s %-22s %s" % (g["key"], g["owner"], st, _exp(g["exp"]), g["id"]))
    if out.get("registry_error"):
        sys.stderr.write("lp: grants on the registry not read: %s\n" % out["registry_error"])
    if not local and not out.get("given") and not out.get("received"):
        print("no key grants (keys you lent with `lp key give`, or keys lent to you)."
              + ("" if client.have_identity() else " Grants given on the registry show after `lp login --handle <name>`.")
              + "\nCredit grants (AI, GPU) are on logicpacks.io/access; `logicpacks credits` shows your balance.")
    return 0
