"""Per-key overlay policy files (owner machine, authoritative): ~/.logicpacks/overlay/<KEY>.json

  {v: 1, key, provider, default: allow|deny, rules: [Rule], updated, sig}

Rule = {id, name, effect: allow|deny|quota, who: "*"|"self"|"@handle"|"~device", methods, path, ops, groups, tags,
        params: {name: {gt|gte|lt|lte|eq|ne|in|nin|regex|exists}}, quota: {calls_per_day, money_out_max},
        expires, created, created_by: "user"|"agent:<name>", profile, note}

The file is signed with this machine's Ed25519 identity key (the one `lp login` registers). keyd refuses a policy whose
signature does not verify (every call with that key is denied with rule policy-signature) instead of running without it:
hand-edited or swapped files never silently loosen anything.
"""
import json
import os
import re
import secrets
import threading
import time

from .. import util
from ..util import LpError
from . import catalog

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,47}$")
WHO_RE = re.compile(r"^(\*|self|@[a-z][a-z0-9_]{2,29}|~[a-z0-9]{4,40})$")


def pdir():
    d = os.path.join(util.home(), "overlay")
    os.makedirs(d, exist_ok=True)
    return d


def ppath(key):
    return os.path.join(pdir(), "%s.json" % key)


def norm_who(who):
    w = (who or "*").strip().lower()
    if w in ("*", "all", "everyone", "any"):
        return "*"
    if w in ("self", "me", "owner"):
        return "self"
    if not w.startswith(("@", "~")):
        w = "@" + w
    if not WHO_RE.match(w):
        raise LpError("who must be @handle, ~device, self or * (got %r)" % who)
    return w


def canon(pol):
    body = {k: v for k, v in pol.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign(pol):
    from .. import client, ed25519
    _, sk, _ = client.identity(create=True)
    pol["sig"] = client.b64e(ed25519.sign(sk, canon(pol)))
    return pol


def verify(pol, pub=None):
    from .. import client, ed25519
    if not pol or not pol.get("sig"):
        return False
    try:
        if pub is None:
            _, _, pub = client.identity()
        return ed25519.verify(pub, canon(pol), client.b64d(pol["sig"]))
    except Exception:
        return False


def load(key):
    """Policy dict, or None when the key has no policy file. Raises nothing; caller checks verify()."""
    return util.load_json(ppath(key))


def all_policies():
    out = {}
    try:
        names = os.listdir(pdir())
    except OSError:
        return out
    for f in names:
        if f.endswith(".json") and re.match(r"^[A-Z][A-Z0-9_]{1,63}\.json$", f):
            p = util.load_json(os.path.join(pdir(), f))
            if p:
                out[f[:-5]] = p
    return out


def provider_for(key, meta=None):
    meta = meta if meta is not None else _meta()
    m = meta.get(key) or {}
    pid = (m.get("provider") or "").lower()
    if pid and catalog.load(pid):
        return pid
    for h in m.get("hosts") or []:
        p = catalog.for_host(h.lstrip("*."))
        if p:
            return p
    return pid or None


def _meta():
    from .. import vault
    return vault.Vault().meta()


def new_policy(key, provider):
    return {"v": 1, "key": key, "provider": provider, "default": "allow", "rules": [], "updated": util.now()}


def get_or_new(key, provider=None):
    meta = _meta()
    if key not in meta:
        raise LpError("no key %s in this vault (lp key ls)" % key)
    pol = load(key)
    if pol and not verify(pol):
        raise LpError("the overlay policy for %s does not verify (edited by hand?). Inspect %s, then `lp overlay reset %s` "
                      "to start over" % (key, ppath(key), key))
    if not pol:
        pol = new_policy(key, provider or provider_for(key, meta))
    elif provider and provider != pol.get("provider"):
        pol["provider"] = provider
    return pol


def save(pol):
    pol["updated"] = util.now()
    sign(pol)
    util.save_json(ppath(pol["key"]), pol)
    return pol


def make_rule(name, effect, who="*", methods=None, path=None, ops=None, groups=None, tags=None, params=None, quota=None,
              expires=None, created_by="user", profile=None, note=None):
    if effect not in ("allow", "deny", "quota"):
        raise LpError("effect must be allow, deny or quota")
    if not NAME_RE.match(name or ""):
        raise LpError("rule names are lowercase words joined by - (e.g. block-refunds), up to 48 chars")
    r = {"id": "r_" + secrets.token_hex(4), "name": name, "effect": effect, "who": norm_who(who), "created": util.now(),
         "created_by": created_by or "user"}
    for k, v in (("methods", methods), ("path", path), ("ops", ops), ("groups", groups), ("tags", tags), ("params", params),
                 ("quota", quota), ("expires", expires), ("profile", profile), ("note", note)):
        if v:
            r[k] = v
    if effect != "quota" and not any(r.get(k) for k in ("methods", "path", "ops", "groups", "tags", "params")):
        raise LpError("a rule needs something to match: a group, tag, op, \"METHOD /path\" or --where")
    if effect == "quota" and not quota:
        raise LpError("a quota rule needs --calls-per-day and/or --money-out-max")
    return r


def add_rule(pol, rule, replace=False):
    for i, r in enumerate(pol["rules"]):
        if r["name"] == rule["name"] and r.get("who") == rule["who"]:
            if not replace:
                raise LpError("rule %s for %s already exists on %s (lp overlay rm %s, or --replace)"
                              % (rule["name"], rule["who"], pol["key"], r["id"]))
            pol["rules"][i] = rule
            return rule
    pol["rules"].append(rule)
    return rule


def profile_rule(pol, profile, who, created_by="user", expires=None):
    cat = catalog.load(pol.get("provider"))
    profs = catalog.profiles(cat)
    if profile not in profs:
        raise LpError("no profile %s for %s (have: %s)" % (profile, pol.get("provider") or "this key", ", ".join(sorted(profs))))
    p = profs[profile]
    return make_rule(profile, p.get("effect", "allow"), who, methods=p.get("methods"), path=p.get("path"), ops=p.get("ops"),
                     groups=p.get("groups"), tags=p.get("tags"), params=p.get("params"), created_by=created_by,
                     profile=profile, expires=expires, note=p.get("desc"))


def remove_rules(pol, ref, who=None):
    keep, gone = [], []
    for r in pol["rules"]:
        hit = r["id"] == ref or r["name"] == ref
        if hit and who and r.get("who") != norm_who(who):
            hit = False
        (gone if hit else keep).append(r)
    pol["rules"] = keep
    return gone


def rules_for(pol, who):
    w = norm_who(who)
    return [r for r in (pol or {}).get("rules") or [] if r.get("who") in ("*", w)]


def summaries(pol):
    """{who: [rule names]} for the registry (names only; "*" rules apply to everyone)."""
    out = {}
    for r in (pol or {}).get("rules") or []:
        if r.get("expires") and r["expires"] <= util.now():
            continue
        out.setdefault(r.get("who") or "*", [])
        if r["name"] not in out[r.get("who") or "*"]:
            out[r.get("who") or "*"].append(r["name"])
    out.pop("self", None)
    return out


# ------------------------------------------------------------------ quota usage (owner machine, per key+who+UTC day)
class Usage:
    """calls and money-out per (key, who, day). Reserved before the call goes upstream, released if the provider says no,
    persisted to ~/.logicpacks/overlay/usage-<day>.json so a keyd restart does not reset quotas."""

    def __init__(self):
        self.lock = threading.Lock()
        self.day = None
        self.data = {}

    def _file(self, day):
        return os.path.join(pdir(), "usage-%s.json" % day)

    def _load(self, day):
        if self.day != day:
            self.data = util.load_json(self._file(day), {}) or {}
            self.day = day

    def get(self, key, who, day):
        with self.lock:
            self._load(day)
            return dict(self.data.get("%s|%s" % (key, who)) or {})

    def add(self, key, who, day, calls=0, money=0):
        with self.lock:
            self._load(day)
            u = self.data.setdefault("%s|%s" % (key, who), {"calls": 0, "money": 0})
            u["calls"] = max(0, u["calls"] + calls)
            u["money"] = max(0, u["money"] + (money or 0))
            try:
                util.save_json(self._file(day), self.data)
            except OSError:
                pass


def utc_day(ts=None):
    return time.strftime("%Y-%m-%d", time.gmtime(ts if ts is not None else time.time()))
