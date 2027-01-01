"""lp overlay ... (API overlay rules), lp key give, lp calls, lp keys rules, lp ui.

Everything here runs on the key owner's machine and edits files only keyd reads; nothing is hosted. The registry only
ever gets rule NAMES (what applies to which dev) and, if the owner runs `lp calls sync`, per-day counts.
"""
import json
import os
import re
import sys
import time

from . import util
from .overlay import OVERLAY_VERSION, calllog, catalog, engine, policy as pol
from .util import LpError


def _out(a, obj, text):
    if getattr(a, "json", False):
        print(json.dumps(obj, indent=2, default=str))
    else:
        print(text if isinstance(text, str) else "\n".join(text))
    return 0


def _created_by(explicit=None):
    if explicit:
        return explicit
    ag = os.environ.get("LP_AGENT") or os.environ.get("LP_AUTHORED_BY", "").replace("agent:", "")
    if ag:
        return "agent:%s" % re.sub(r"[^A-Za-z0-9_.-]", "-", ag)[:40]
    return "user"


def _need_new_keyd():
    """Refuse to set rules when a keyd that predates overlays is running: it would serve calls without them."""
    from . import keyd
    try:
        st = keyd.control("/_lp/status")
    except Exception:
        return None   # not running: the next start runs this code
    if int(st.get("overlay") or 0) < OVERLAY_VERSION:
        raise LpError("the running keyd is lp %s, which does not enforce overlay rules. Restart it first: logicpacks keyd restart"
                      % (st.get("version") or "older"))
    return st


def _reload():
    try:
        from . import keyd
        keyd.control("/_lp/reload", {})
    except Exception:
        pass


def parse_duration(words):
    """'1h' | '1d' | '7d' | '2w' | '90m' | 'until 2026-12-31[T18:00]' -> seconds from now."""
    if isinstance(words, (list, tuple)):
        words = " ".join(words)
    w = (words or "").strip().lower()
    if not w:
        raise LpError("how long? --for 1h | 1d | 7d | until 2026-12-31")
    if w.startswith("until"):
        d = w[5:].strip()
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                t = time.mktime(time.strptime(d, fmt))
                if fmt == "%Y-%m-%d":
                    t += 86400 - 1
                secs = int(t - time.time())
                if secs < 60:
                    raise LpError("that date is in the past")
                return secs
            except ValueError:
                continue
        raise LpError("bad date %r (use until 2026-12-31 or until 2026-12-31T18:00)" % d)
    m = re.match(r"^(\d+)\s*(w|week|weeks)$", w)
    if m:
        return int(m.group(1)) * 7 * 86400
    m = re.match(r"^(\d+)\s*(day|days|hour|hours|hr|min|mins|minutes)$", w)
    if m:
        unit = m.group(2)[0]
        return int(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[unit]
    return util.parse_ttl(w)


# ------------------------------------------------------------------ registry summaries (names only)
def sync_summaries(key, p=None):
    """Tell the registry which rule NAMES apply to which dev for this key (devs see their own via lp keys rules)."""
    from . import client, ed25519
    if not client.have_identity():
        return None
    p = p or pol.load(key) or {}
    sm = pol.summaries(p)
    h, sk, _ = client.identity()
    body = {"summaries": sm, "updated": util.now()}
    body["sig"] = client.b64e(ed25519.sign(sk, json.dumps({"key": key, "summaries": sm}, sort_keys=True,
                                                         separators=(",", ":")).encode()))
    try:
        client.Registry(timeout=15).put("/v1/keys/%s/overlay" % key, body)
        return True
    except LpError as e:
        return str(e)


def _after_change(a, p, msg):
    _reload()
    r = sync_summaries(p["key"], p)
    note = ""
    if isinstance(r, str):
        note = " (registry: rule names not synced: %s)" % r
    return msg + note


# ------------------------------------------------------------------ providers / ops / import
def cmd_providers(a):
    ps = catalog.providers()
    return _out(a, {"providers": ps}, ["%-10s %4d ops %3d groups  hosts=%s  profiles=%s%s" % (
        p["id"], p["ops"], p["groups"], ",".join(p["hosts"]), ",".join(p["profiles"]),
        ("  source=%s@%s" % (p["source"].get("repo", "").replace("https://github.com/", ""), (p["source"].get("commit") or "")[:10])
         if p["source"].get("repo") else "  (imported)")) for p in ps])


def cmd_ops(a):
    cat = catalog.load(a.provider)
    if not cat:
        raise LpError("no catalog %s (lp overlay providers; lp overlay import openapi <spec> --as %s)" % (a.provider, a.provider))
    if a.group and a.group not in (cat.get("groups") or {}):
        hit = catalog.resolve_target(cat, a.group)
        if hit and hit[0] == "group":
            a.group = hit[1]
        else:
            raise LpError("no group %s in %s (groups: %s)" % (a.group, a.provider, ", ".join(sorted(cat.get("groups") or {}))))
    rows = catalog.ops(cat, a.group, a.tag)
    src = cat.get("source") or {}
    obj = {"provider": a.provider, "group": a.group, "tag": a.tag, "source": src,
           "group_desc": ((cat.get("groups") or {}).get(a.group) or {}).get("desc") if a.group else None,
           "ops": [{k: o.get(k) for k in ("op", "method", "path", "tags", "groups")} for o in rows]}
    lines = ["%-6s %-58s %-26s %s" % (o["method"], o["path"], ",".join(o["tags"]), o["op"]) for o in rows]
    if src.get("commit"):
        lines.append("(%d ops; catalog from %s %s@%s sha256 %s, %s)" % (len(rows), src.get("repo"), src.get("path"),
                                                                       src["commit"][:12], (src.get("sha256") or "")[:12], src.get("date")))
    return _out(a, obj, lines)


def cmd_import(a):
    if a.kind != "openapi":
        raise LpError("only openapi specs can be imported")
    src = a.spec
    if re.match(r"^https?://", src):
        import urllib.request
        text = urllib.request.urlopen(urllib.request.Request(src, headers={"User-Agent": "lp/overlay-import"}), timeout=60).read().decode("utf-8", "replace")
    else:
        with open(src, encoding="utf-8") as f:
            text = f.read()
    try:
        spec = catalog.parse_spec_text(text)
    except ValueError as e:
        raise LpError("cannot read %s: %s" % (src, e))
    pid = a.as_ or re.sub(r"[^a-z0-9_-]", "", os.path.splitext(os.path.basename(src))[0].lower())[:40]
    hosts = [h.strip() for h in (a.hosts or "").split(",") if h.strip()]
    cat = catalog.build_from_openapi(spec, pid, hosts=hosts or None)
    import hashlib
    cat["source"] = {"imported_from": src if re.match(r"^https?://", src) else os.path.basename(src),
                     "sha256": hashlib.sha256(text.encode()).hexdigest(), "date": time.strftime("%Y-%m-%d")}
    p = catalog.save_user_catalog(cat)
    return _out(a, {"id": pid, "ops": len(cat["operations"]), "groups": sorted(cat["groups"]), "hosts": cat["hosts"], "file": p},
                "imported %s: %d operations, groups %s, hosts %s -> %s\nuse it: lp key add NAME --provider %s --hosts %s"
                % (pid, len(cat["operations"]), ", ".join(sorted(cat["groups"])) or "-", ",".join(cat["hosts"]) or "-", p,
                   pid, ",".join(cat["hosts"]) or "<api host>"))


# ------------------------------------------------------------------ rules
def target_fields(cat, word):
    """'refunds' | 'destructive' | 'POST /v1/refunds' | 'PostRefunds' -> rule fields."""
    hit = catalog.resolve_target(cat, word)
    if not hit:
        known = sorted((cat or {}).get("groups") or {})
        raise LpError("don't know %r for this key: give a group (%s...), a tag (%s), an op id, or \"METHOD /path\""
                      % (word, ", ".join(known[:8]), ", ".join(catalog.TAGS)))
    kind, v = hit
    if kind == "group":
        return {"groups": [v]}
    if kind == "tag":
        return {"tags": [v]}
    if kind == "op":
        return {"ops": [v]}
    meth, path = v
    f = {"path": path}
    if meth not in ("*", "ANY"):
        f["methods"] = [meth]
    return f


def default_name(effect, word, params=None):
    """block-refunds, allow-chat-completions-if-model, block-refunds-if-amount (names never carry condition values)."""
    w = word.strip()
    m = re.match(r"^([A-Za-z]+)\s+(/\S*)$", w)
    if m or w.startswith("/"):
        path = m.group(2) if m else w
        segs = [s for s in path.strip("/").split("/") if s and not s.startswith("{") and not re.match(r"^v\d+$", s)]
        w = "-".join(segs[-2:]) or "root"
    base = re.sub(r"[^a-z0-9]+", "-", w.lower()).strip("-")[:28] or "rule"
    name = ("block-" if effect == "deny" else "allow-") + base
    if params:
        name += "-if-" + "-".join(re.sub(r"[^a-z0-9]+", "-", n.lower()).strip("-") for n in sorted(params))[:14]
    return name.strip("-")[:48].strip("-")


def add_rule(key, effect=None, target=None, where=None, who="*", name=None, expires=None, replace=False, created_by=None,
             calls_per_day=None, money_out_max=None, provider=None, note=None):
    _need_new_keyd()
    p = pol.get_or_new(key, provider)
    cat = catalog.load(p.get("provider"))
    fields = {}
    if target:
        fields.update(target_fields(cat, target))
    params = {}
    for w in where or []:
        try:
            params.update(engine.parse_where(w))
        except ValueError as e:
            raise LpError(str(e))
    quota = {}
    if calls_per_day is not None:
        quota["calls_per_day"] = int(calls_per_day)
    if money_out_max is not None:
        quota["money_out_max"] = float(money_out_max) if "." in str(money_out_max) else int(money_out_max)
    if not effect:
        if not quota:
            raise LpError("say what the rule does: --deny <what>, --allow <what>, or a quota (--calls-per-day / --money-out-max)")
        effect = "quota"
    if effect == "quota" and (fields or params):
        raise LpError("a quota rule counts every call for the dev; add --deny/--allow as a separate rule")
    nm = name or (("quota-" + (re.sub(r"[^a-z0-9]+", "-", pol.norm_who(who).strip("@~*")).strip("-") or "all"))[:48]
                  if effect == "quota" else default_name(effect, target or "params", params))
    nm = _unique_name(p, nm, pol.norm_who(who), explicit=bool(name), replace=replace)
    exp = util.now() + parse_duration(expires) if expires else None
    r = pol.make_rule(nm, effect, who, methods=fields.get("methods"), path=fields.get("path"), ops=fields.get("ops"),
                      groups=fields.get("groups"), tags=fields.get("tags"), params=params or None, quota=quota or None,
                      expires=exp, created_by=_created_by(created_by), note=note)
    pol.add_rule(p, r, replace=replace)
    pol.save(p)
    return p, r


def _unique_name(p, nm, who, explicit=False, replace=False):
    """Rule names stay unique per key so `lp overlay rm <name>` is never ambiguous. A generated name gets -2, -3...;
    an explicit name already used for another dev is refused."""
    same = [r for r in p.get("rules") or [] if r["name"] == nm]
    if not same or any(r.get("who") == who for r in same):
        return nm   # new, or the same name+who (refused or replaced by policy.add_rule)
    if explicit:
        raise LpError("rule name %s is already used on %s for %s; pick another --name" % (nm, p["key"], same[0].get("who")))
    names = {r["name"] for r in p.get("rules") or []}
    i = 2
    while "%s-%d" % (nm[:44], i) in names:
        i += 1
    return "%s-%d" % (nm[:44], i)


def cmd_rule_add(a):
    effect, target = None, None
    if a.deny and a.allow:
        raise LpError("one rule is either --deny or --allow")
    if a.deny:
        effect, target = "deny", a.deny
    elif a.allow:
        effect, target = "allow", a.allow
    p, r = add_rule(a.key, effect, target, a.where, a.for_ or "*", a.name, a.expires, a.replace, None, a.calls_per_day,
                    a.money_out_max, a.provider, a.note)
    msg = _after_change(a, p, "added rule %s (%s) on %s for %s: %s" % (r["name"], r["effect"], a.key, r["who"], _desc(r)))
    if r["effect"] == "allow":
        msg += "\nnote: %s is now in allow-list mode on %s: only calls an allow rule matches go through" % (r["who"], a.key)
    return _out(a, {"key": a.key, "rule": r, "provider": p.get("provider")}, msg)


def _desc(r):
    from .overlay.ui import describe_rule
    return describe_rule(r)


def cmd_rule_rm(a):
    _need_new_keyd()
    keys = [a.key] if a.key else sorted(pol.all_policies())
    gone = []
    for k in keys:
        p = pol.load(k)
        if not p:
            continue
        if not pol.verify(p):
            raise LpError("the overlay policy for %s does not verify; lp overlay reset %s" % (k, k))
        named = [r for r in p.get("rules") or [] if r["name"] == a.rule and r["id"] != a.rule]
        if not a.for_ and len({r.get("who") for r in named}) > 1:
            raise LpError("%s names %d rules on %s (%s): give the id or --for" % (
                a.rule, len(named), k, ", ".join("%s for %s" % (r["id"], r.get("who")) for r in named)))
        g = pol.remove_rules(p, a.rule, a.for_)
        if g:
            pol.save(p)
            _after_change(a, p, "")
            gone += [dict(x, key=k) for x in g]
    if not gone:
        raise LpError("no rule %s%s" % (a.rule, (" for %s" % a.for_) if a.for_ else ""))
    return _out(a, {"removed": gone}, ["removed %s (%s) from %s for %s" % (r["name"], r["id"], r["key"], r["who"]) for r in gone])


def cmd_profile_apply(a):
    _need_new_keyd()
    p = pol.get_or_new(a.key, a.provider)
    exp = util.now() + parse_duration(a.expires) if a.expires else None
    r = pol.profile_rule(p, a.profile, a.for_ or "*", _created_by(), exp)
    pol.add_rule(p, r, replace=True)
    pol.save(p)
    msg = _after_change(a, p, "applied profile %s on %s for %s: %s" % (a.profile, a.key, r["who"], r.get("note") or _desc(r)))
    return _out(a, {"key": a.key, "rule": r}, msg)


def cmd_profiles(a):
    p = pol.load(a.key) if a.key and re.match(r"^[A-Z]", a.key) else None
    pid = (p or {}).get("provider") or (pol.provider_for(a.key) if a.key and re.match(r"^[A-Z]", a.key) else a.key)
    profs = catalog.profiles(catalog.load(pid))
    return _out(a, {"provider": pid, "profiles": profs},
                ["%-16s %-6s %s" % (n, v.get("effect"), v.get("desc") or "") for n, v in sorted(profs.items())])


def overlay_list(key=None, who=None):
    out = []
    pols = pol.all_policies()
    for k in sorted(pols):
        if key and k != key:
            continue
        p = pols[k]
        rules = pol.rules_for(p, who) if who else p.get("rules") or []
        out.append({"key": k, "provider": p.get("provider"), "default": p.get("default", "allow"), "verified": pol.verify(p),
                    "rules": [dict(r, match=_desc(r)) for r in rules]})
    return out


def cmd_ls(a):
    rows = overlay_list(a.key, a.for_)
    lines = []
    for k in rows:
        lines.append("%s (%s, default %s%s)" % (k["key"], k["provider"] or "no catalog", k["default"],
                                                "" if k["verified"] else ", SIGNATURE FAILS: every call refused"))
        for r in k["rules"]:
            exp = (" expires %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(r["expires"]))) if r.get("expires") else ""
            lines.append("  %-24s %-5s %-14s %s  [%s %s]%s" % (r["name"], r["effect"], r["who"], r["match"], r["id"],
                                                             r.get("created_by"), exp))
        if not k["rules"]:
            lines.append("  (no rules%s)" % (" for %s" % a.for_ if a.for_ else ""))
    if not rows:
        lines.append("no overlay rules yet (every key behaves as before: allowed hosts only). Add one: lp overlay rule add KEY --deny refunds --for @dev")
    return _out(a, {"keys": rows, "for": a.for_}, lines)


def parse_test_request(text):
    """'POST /v1/refunds amount=9000 charge=ch_1' or 'POST /v1/chat/completions {"model":"x"}' -> (method, target, headers, body)."""
    parts = text.strip().split(None, 2)
    if len(parts) < 2:
        raise LpError("give \"METHOD /path [name=value ...]\" or \"METHOD /path {json}\"")
    method, target = parts[0].upper(), parts[1]
    rest = parts[2] if len(parts) > 2 else ""
    headers, body = [], b""
    if rest.strip().startswith("{"):
        headers = [("Content-Type", "application/json")]
        body = rest.strip().encode()
    elif rest.strip():
        import urllib.parse
        pairs = [tuple(x.split("=", 1)) for x in rest.split() if "=" in x]
        if method in ("GET", "DELETE", "HEAD"):
            target += ("&" if "?" in target else "?") + urllib.parse.urlencode(pairs)
        else:
            headers = [("Content-Type", "application/x-www-form-urlencoded")]
            body = urllib.parse.urlencode(pairs).encode()
    return method, target, headers, body


def overlay_test(key, who, text):
    p = pol.load(key)
    if not p:
        return {"key": key, "who": pol.norm_who(who), "decision": "allow", "rule": None,
                "message": "%s has no overlay policy: allowed hosts only" % key}
    if not pol.verify(p):
        return {"key": key, "decision": "deny", "rule": "policy-signature", "message": "policy does not verify"}
    method, target, headers, body = parse_test_request(text)
    w = pol.norm_who(who)
    st = pol.Usage().get(key, w, pol.utc_day())
    d = engine.evaluate(p, catalog.load(p.get("provider")), w, engine.Req(method, target, headers, body), util.now(), st)
    d.pop("canonical", None)
    return dict(d, key=key, who=w, request="%s %s" % (method, target.split("?")[0]), dry_run=True)


def cmd_test(a):
    d = overlay_test(a.key, a.as_ or "*", a.request)
    return _out(a, d, "%s: %s%s%s" % (d["decision"].upper(), d.get("request") or "", (" (rule %s)" % d["rule"]) if d.get("rule") else "",
                                      ("\n" + d["message"]) if d.get("message") else ""))


def cmd_default(a):
    _need_new_keyd()
    p = pol.get_or_new(a.key)
    p["default"] = a.mode
    pol.save(p)
    return _out(a, {"key": a.key, "default": a.mode}, _after_change(a, p, "%s: calls no rule matches are now %s" % (a.key, "allowed" if a.mode == "allow" else "refused")))


def cmd_reset(a):
    f = pol.ppath(a.key)
    if not os.path.exists(f):
        raise LpError("%s has no overlay policy" % a.key)
    if not a.yes:
        raise LpError("this removes every rule on %s (calls go back to allowed hosts only). Run again with --yes" % a.key)
    os.remove(f)
    _reload()
    sync_summaries(a.key, {"rules": []})
    return _out(a, {"key": a.key, "reset": True}, "removed the overlay policy of %s" % a.key)


def cmd_sync(a):
    res = {}
    for k, p in pol.all_policies().items():
        res[k] = sync_summaries(k, p)
    return _out(a, {"synced": res}, ["%s: %s" % (k, "ok" if v is True else (v or "not signed in")) for k, v in sorted(res.items())] or ["no policies"])


# ------------------------------------------------------------------ explain (no LLM: keywords + the catalog)
DENY_W = r"block|deny|stop|forbid|prevent|disallow|no|disable|refuse"
ALLOW_W = r"allow|let|permit|enable|only"


def _newest_dev():
    grants = util.load_json(util.path("grants.json"), {}) or {}
    best = (0, None)
    for g in grants.values():
        if not g.get("revoked") and g.get("created", 0) >= best[0]:
            best = (g.get("created", 0), g.get("grantee"))
    try:
        from . import client
        if client.have_identity():
            for o in client.Registry(timeout=10).get("/v1/invites", auth=True).get("outgoing", []):
                if o.get("kind") == "key" and o.get("status") in ("pending", "accepted") and o.get("created", 0) >= best[0]:
                    best = (o.get("created", 0), o.get("recipient"))
    except Exception:
        pass
    return best[1]


def explain(text, key=None):
    """Plain words -> the exact rule (or profile) command. Returns {command, args, notes}."""
    t = " " + re.sub(r"\s+", " ", text.lower().strip()) + " "
    notes = []
    # who
    who = "*"
    m = re.search(r"\b(?:for|to|from)\s+(?:the\s+)?(new|newest|latest|last)\s+(?:dev|developer|freelancer|contractor|person|teammate)\b", t)
    if m:
        who = _newest_dev()
        if not who:
            raise LpError("I could not tell who 'the new dev' is (no key grants or key invites yet): name them, e.g. for @ben")
        who = "@" + who.lstrip("@")
        notes.append("'the new dev' = %s (the most recent key grant/invite)" % who)
    else:
        m = re.search(r"\b(?:for|to|from)\s+@?([a-z][a-z0-9_]{2,29})\b", t)
        if m and m.group(1) not in ("everyone", "all", "anyone", "me", "the", "a", "an"):
            who = "@" + m.group(1)
        elif re.search(r"\b(?:for|to)\s+(everyone|all|anyone)\b", t):
            who = "*"
        elif re.search(r"\bfor me\b|\bmy (own )?agents?\b", t):
            who = "self"
    # key
    pols = pol.all_policies()
    from . import vault
    meta = vault.Vault().meta()
    if not key:
        for k in meta:
            if k.lower() in t.replace(" ", "_") or re.search(r"\b%s\b" % re.escape(k.lower()), t):
                key = k
    want_provider = None
    for pid in [p["id"] for p in catalog.providers()]:
        if re.search(r"\b%s\b" % re.escape(pid), t):
            want_provider = pid
    # what
    words = re.findall(r"[a-z_]+", t)
    cands = []
    for k in ([key] if key else sorted(meta)):
        pid = (pols.get(k) or {}).get("provider") or pol.provider_for(k, meta)
        if want_provider and pid != want_provider:
            continue
        cat = catalog.load(pid)
        if not cat:
            continue
        cands.append((k, pid, cat))
    if not cands:
        raise LpError("no key here has a provider catalog to match those words (lp key ls; lp overlay providers)")
    profile = None
    if re.search(r"read[- ]?only orders|orders[- ]only|only orders|read orders", t):
        profile = "orders-only"
    elif re.search(r"read[- ]?only|readonly|only read", t):
        profile = "read-only"
    elif re.search(r"chat[- ]only|only chat", t):
        profile = "chat-only"
    if profile:
        hits = [(k, pid, c) for k, pid, c in cands if profile in catalog.profiles(c)]
        if not hits:
            raise LpError("no key here has a %s profile" % profile)
        if len(hits) > 1 and not key:
            prefer = [h for h in hits if profile in ((h[2].get("profiles") or {}))]
            hits = prefer if len(prefer) == 1 else hits
        if len(hits) > 1:
            raise LpError("which key? %s (add the key name, e.g. --key %s)" % (", ".join(h[0] for h in hits), hits[0][0]))
        k = hits[0][0]
        args = ["overlay", "profile", "apply", k, profile, "--for", who]
        return {"command": "logicpacks " + " ".join(_q(x) for x in args), "args": args, "key": k, "who": who,
                "kind": "profile", "profile": profile, "notes": notes}
    effect = "deny" if re.search(r"\b(%s)\b" % DENY_W, t) else ("allow" if re.search(r"\b(%s)\b" % ALLOW_W, t) else "deny")
    wants_allow = effect == "allow"
    target = None
    hits = []
    for k, pid, cat in cands:
        for w in words:
            if len(w) < 4:
                continue
            h = catalog.resolve_target(cat, w)
            if h and h[0] in ("group", "tag"):
                hits.append((k, h[1], w))
                break
        else:
            if re.search(r"\bdelet(e|es|ing)\b|\bdestructive\b", t):
                hits.append((k, "destructive", "destructive"))
            elif re.search(r"\bmoney out\b|\bpayouts?\b", t):
                hits.append((k, "money_out", "money_out"))
    if not hits:
        raise LpError("I could not find what to %s in %r: name a group (refunds, customers, chat...), a tag (destructive, "
                      "money_out, read) or a route like \"POST /v1/refunds\"" % (effect, text))
    if len({h[0] for h in hits}) > 1:
        raise LpError("which key? %s (add the key name or the provider, e.g. 'stripe')" % ", ".join(sorted({h[0] for h in hits})))
    k, target, _ = hits[0]
    where = None
    m = re.search(r"\b(over|above|more than|greater than|>|under|below|less than|<)\s*\$?\s*([0-9][0-9,.]*)\s*(dollars?|usd|\$|cents?)?", t)
    if m:
        n = float(m.group(2).replace(",", ""))
        unit = m.group(3) or ("dollars" if "$" in t[m.start():m.end() + 1] else "")
        if unit.startswith(("dollar", "usd", "$")):
            n *= 100
            notes.append("%s dollars = %d cents (Stripe amounts are in the smallest unit)" % (m.group(2), n))
        n = int(n) if n == int(n) else n
        if m.group(1) in ("over", "above", "more than", "greater than", ">"):
            where = "amount>%s" % n
        else:
            if effect == "allow":
                # "allow refunds under $50" = refuse the ones over $50
                effect, where = "deny", "amount>%s" % n
                notes.append("'allow under %s' is written as a deny for amounts over it" % n)
            else:
                where = "amount<%s" % n
    args = ["overlay", "rule", "add", k, "--%s" % effect, target, "--for", who]
    if where:
        args += ["--where", where]
    pre = []
    if wants_allow:
        pre = _lift_blocks(k, who, target, notes)
        if effect == "allow":
            pre = [x for x in pre if x["why"] != "allow-list"]   # the sentence's own allow rule covers it
    steps = [s["args"] for s in pre] + [args]
    return {"command": "\n".join("logicpacks " + " ".join(_q(x) for x in s) for s in steps), "args": args, "key": k,
            "who": who, "kind": "rule", "effect": effect, "target": target, "where": where, "notes": notes,
            "steps": steps, "lifts": pre}


def _lift_blocks(k, who, target, notes):
    """An 'allow X' sentence must actually let X through: find the rules that still refuse a small X call for this dev
    (an unconditional deny on X, or allow-list mode without X) and plan their replacement. Rules for everyone (*) are
    never changed for one dev: they are named in the notes instead."""
    p = pol.load(k)
    if not p or not p.get("rules"):
        return []
    cat = catalog.load(p.get("provider"))
    if not cat:
        return []
    hit = catalog.resolve_target(cat, target)
    if not hit:
        return []
    kind, v = hit
    ops = catalog.ops(cat, group=v) if kind == "group" else (catalog.ops(cat, tag=v) if kind == "tag" else [])
    acting = [o for o in ops if o.get("method") != "GET"] or ops
    if not acting:
        return []
    now = util.now()
    rules = [r for r in p["rules"] if engine.who_matches(r.get("who"), who) and not (r.get("expires") and r["expires"] <= now)]
    out, seen = [], set()
    allow_needed = False
    for o in acting:
        path = re.sub(r"\{[^}]*\}", "x1", o["path"])
        amt = (o.get("amount_param") or "amount")
        req = engine.Req(o["method"], path, [("Content-Type", "application/x-www-form-urlencoded")], ("%s=1" % amt).encode())
        try:
            n = engine.Norm(req)
        except engine.Refused:
            continue
        op, tags, groups = engine.classify(cat, n)
        for r in rules:
            if r.get("effect") != "deny" or r["id"] in seen or not engine.rule_matches(r, n, op, tags, groups):
                continue
            seen.add(r["id"])
            if r.get("who") == who and not r.get("params"):
                out.append({"args": ["overlay", "rm", r["id"], "--key", k], "rule": r["name"], "why": "deny"})
                notes.append("rule %s (%s) blocks every %s call for %s: it is removed so the new rule decides"
                             % (r["name"], r["id"], target, who))
            elif r.get("who") == "*":
                notes.append("WARNING: rule %s blocks %s for everyone and still applies to %s; remove it yourself if that "
                             "is meant (lp overlay rm %s --key %s)" % (r["name"], target, who, r["id"], k))
            else:
                notes.append("WARNING: rule %s (%s) still refuses some %s calls for %s" % (r["name"], r["id"], target, who))
        allows = [r for r in rules if r.get("effect") == "allow"]
        if allows and not any(engine.rule_matches(r, n, op, tags, groups) for r in allows):
            allow_needed = True
    if allow_needed:
        names = ", ".join(dict.fromkeys(r["name"] for r in rules if r.get("effect") == "allow"))
        out.append({"args": ["overlay", "rule", "add", k, "--allow", target, "--for", who, "--replace"],
                    "rule": "allow-" + target, "why": "allow-list"})
        notes.append("%s is in allow-list mode (%s), which has no %s: an allow rule for %s is added"
                     % (who, names, target, target))
    return out


def _q(x):
    return x if re.match(r"^[A-Za-z0-9_@~*./:=-]+$", x) else "'%s'" % x.replace("'", "'\\''")


def cmd_explain(a):
    e = explain(a.text, a.key)
    steps = e.get("steps") or [e["args"]]
    if not a.apply:
        return _out(a, e, ["would run: logicpacks " + " ".join(_q(x) for x in s) for s in steps]
                    + ["note: " + n for n in e["notes"]] + ["run it: add --apply"])
    from .cli import build_parser
    if not os.environ.get("LP_AGENT"):
        os.environ["LP_AGENT"] = "lp-explain"
    if a.json:
        import io
        import contextlib
        results = []
        for s in steps:
            ns = build_parser().parse_args(s + ["--json"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ns.fn(ns)
            results.append(json.loads(buf.getvalue()))
        print(json.dumps(dict(e, applied=True, result=results[-1], results=results), indent=2, default=str))
        return 0
    for n in e["notes"]:
        print("note: " + n)
    rc = 0
    for s in steps:
        print("running: logicpacks " + " ".join(_q(x) for x in s))
        ns = build_parser().parse_args(s)
        rc = ns.fn(ns) or rc
    return rc


# ------------------------------------------------------------------ key give
def cmd_give(a):
    from . import simple, vault
    to = (a.user or "").strip()
    if a.link:
        if to:
            raise LpError("--link makes a link for anyone (no account); leave out %s, or drop --link to give it to them" % to)
        if a.rule or a.calls_per_day is not None or a.money_out_max is not None:
            raise LpError("a key link carries a --profile only; per-dev rules need an @handle or ~device: lp key give @dev %s ..." % a.key)
        from . import identity as idn
        secs = parse_duration(a.for_ or ["1d"])
        r = idn.create_link("key:" + a.key, single_use=True, expires="7d", key_for="%ds" % secs, profile=a.profile)
        return _out(a, dict(r, key=a.key, seconds=secs),
                    ["Key link %s (single use, open for 7 days; use lasts %s after joining%s)" % (
                        r["id"], _human(secs), (", profile %s" % a.profile) if a.profile else ""),
                     "  " + r.get("url", ""), "  Give it to them (no account needed): logicpacks join %s" % r.get("url", ""),
                     "  Log: lp link log %s   Revoke: lp link revoke %s" % (r["id"], r["id"])])
    if not to:
        raise LpError("who? lp key give @dev %s --for 1d" % a.key)
    if a.key not in vault.Vault().meta():
        raise LpError("no key %s in this vault (lp key ls)" % a.key)
    if a.profile or a.rule or a.calls_per_day is not None or a.money_out_max is not None:
        _need_new_keyd()
    secs = parse_duration(a.for_ or ["1d"])
    if not 60 <= secs <= 366 * 86400:
        raise LpError("a key can be given for 1 minute up to 366 days")
    who = pol.norm_who(to)
    applied = []
    p = None
    if a.profile:
        p = pol.get_or_new(a.key)
        r = pol.profile_rule(p, a.profile, who, _created_by())
        pol.add_rule(p, r, replace=True)
        pol.save(p)
        applied.append(r)
    for spec in a.rule or []:
        m = re.match(r"^\s*(deny|allow|block)\s+(.+?)(?:\s+where\s+(.+))?\s*$", spec, re.I)
        if not m:
            raise LpError("--rule \"deny refunds\" | \"allow POST /v1/chat/completions where model in [gpt-4o-mini]\"")
        eff = "deny" if m.group(1).lower() in ("deny", "block") else "allow"
        p, r = add_rule(a.key, eff, m.group(2), [m.group(3)] if m.group(3) else None, who, replace=True)
        applied.append(r)
    if a.calls_per_day is not None or a.money_out_max is not None:
        p, r = add_rule(a.key, None, None, None, who, calls_per_day=a.calls_per_day, money_out_max=a.money_out_max, replace=True)
        applied.append(r)
    res, line = simple.share("key:" + a.key, who, "use", "%ds" % secs)
    if p is not None:
        _reload()
        sync_summaries(a.key, p)
    exp = util.now() + secs
    obj = {"key": a.key, "to": who, "invite": res.get("id"), "seconds": secs,
           "expires_after_accept": time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)),
           "rules": [{"name": r["name"], "effect": r["effect"]} for r in applied]}
    text = [line, "lasts %s after they accept (until about %s if they accept now)" % (_human(secs), obj["expires_after_accept"])]
    if applied:
        text.append("rules for %s: %s" % (who, ", ".join("%s (%s)" % (r["name"], r["effect"]) for r in applied)))
    text.append("they use it only while your machine is on with the key host up (logicpacks host up); calls: logicpacks calls --who %s" % who)
    return _out(a, obj, text)


def _human(secs):
    for n, u in ((86400 * 7, "week"), (86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= n and secs % n == 0:
            k = secs // n
            return "%d %s%s" % (k, u, "" if k == 1 else "s")
    return "%d seconds" % secs


# ------------------------------------------------------------------ calls
def _since(a):
    if getattr(a, "today", False):
        t = time.localtime()
        return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))
    if getattr(a, "since", None):
        return int(time.time()) - parse_duration(a.since)
    return int(time.time()) - 86400


def _who_col(r):
    """Who made the call: on a key someone shared with you, 'you' plus whose key it is, never 'self' (that is the owner's word)."""
    if r.get("who") == "self" and r.get("via"):
        return "you(%s key)" % r["via"]
    return r.get("who") or ""


def cmd_calls(a):
    rows = calllog.read(since_ts=_since(a), who=a.who, key=a.key, denied=a.denied, limit=a.limit)
    obj = {"calls": rows, "who": a.who, "key": a.key, "since": _since(a), "count": len(rows),
           "denied": sum(1 for r in rows if r.get("decision") != "allow")}
    lines = []
    for r in rows:
        lines.append("%s %-12s %-22s %-6s %-40s %3s %-7s %s" % (
            time.strftime("%m-%d %H:%M:%S", time.localtime(r["ts"])), _who_col(r), r.get("key") or "",
            r.get("method") or "", (r.get("path_tpl") or "?")[:40], r.get("status") or "", r.get("decision") or "",
            r.get("rule") or ""))
    lines.append("%d call(s), %d refused" % (obj["count"], obj["denied"]))
    return _out(a, obj, lines)


def cmd_calls_summary(a):
    a.since = a.since or ("7d" if a.week else "1d")
    rows = calllog.summarise(calllog.read(since_ts=_since(a), who=a.who, key=a.key))
    return _out(a, {"summary": rows}, ["%s %-22s %-14s calls=%-5d refused=%-4d %s" % (
        r["day"], r["key"], r["who"], r["calls"], r["denied"], ", ".join("%s:%d" % kv for kv in sorted(r["by_group"].items())))
        for r in rows] or ["no calls"])


def cmd_calls_sync(a):
    """Opt-in: send per-day COUNTS (calls, refused, per group) to the registry so the owner can see them on the web."""
    from . import client
    if not client.have_identity():
        raise LpError("sign in first (lp login --handle <name>); nothing is sent otherwise")
    rows = calllog.summarise(calllog.read(since_ts=int(time.time()) - parse_duration(a.since or "7d")))
    client.Registry().post("/v1/calls/summaries", {"rows": rows})
    return _out(a, {"sent": len(rows)}, "sent %d day summaries (counts only, no paths, params or values)" % len(rows))


# ------------------------------------------------------------------ dev side: which rules apply to me
def my_rules():
    from . import client
    if not client.have_identity():
        return {"received": [], "note": "not signed in"}
    ov = client.Registry(timeout=15).get("/v1/me/keys", auth=True)
    out = []
    for r in ov.get("received", []):
        out.append({"owner": r["owner"], "key": r["name"], "status": r["status"], "exp": r.get("exp"),
                    "rules": r.get("overlay_rules") or []})
    return {"received": out}


def cmd_keys_rules(a):
    d = my_rules()
    lines = []
    for r in d["received"]:
        lines.append("%-24s from @%-14s %-8s rules: %s" % (r["key"], r["owner"], r["status"], ", ".join(r["rules"]) or "none"))
    if not d["received"]:
        lines.append("no keys shared with you")
    lines.append("(rule names only; a refused call returns 403 with the rule name in X-LogicPacks-Rule)")
    return _out(a, d, lines)


# ------------------------------------------------------------------ lp ui
def cmd_ui(a):
    from . import keyd
    st = _need_new_keyd()
    if st is None:
        keyd.ensure_running()
        st = _need_new_keyd()
    r = keyd.control("/_lp/ui-token", {})
    url = "http://127.0.0.1:%d/_lp/ui?t=%s" % (r["port"], r["token"])
    opened = False
    if not a.no_open and not os.environ.get("LP_NO_BROWSER"):
        try:
            import webbrowser
            opened = webbrowser.open(url)
        except Exception:
            opened = False
    return _out(a, {"url": url, "opened": opened, "valid_seconds": 60},
                "%s %s\n(one-time link, valid 60 s; the page is served by your local keyd and shows names and metadata only)"
                % ("opened" if opened else "open:", url))


# ------------------------------------------------------------------ MCP tools (wired in lp/mcp.py)
RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
S = {"type": "string"}
OVERLAY_TOOLS = [
    {"name": "overlay_rules", "annotations": dict(RO, title="Key rules"),
     "description": "Which API calls each dev may make with the user's keys: the overlay rules per key (allow/deny by "
                    "operation group, tag, method+path, parameter conditions; quotas), who they apply to and who made them. "
                    "Use before changing rules, or to answer 'what can <dev> do with my Stripe key'. Read-only.",
     "inputSchema": {"type": "object", "properties": {"key": dict(S, description="KEY_NAME (optional)"),
                                                      "who": dict(S, description="@handle (optional): only rules that apply to them")}}},
    {"name": "overlay_rule_add", "annotations": dict(ACT, title="Add key rule"),
     "description": "CHANGES WHAT A DEV CAN DO with one of the user's keys (enforced by the user's own key service before the key "
                    "is used). Best: pass the user's own words unchanged in `phrase` (e.g. 'block refunds for ben', 'read-only "
                    "orders for the new dev', 'allow refunds under 50 dollars for sara'); the tool maps them to exactly one rule "
                    "and resolves 'the new dev' to the most recent person given a key. Or pass fields: deny/allow (a group like "
                    "refunds, a tag like destructive|money_out|read, or 'POST /v1/refunds'), who, where ('amount>5000', "
                    "'model in [gpt-4o-mini]'), or profile: read-only (every read, no writes), orders-only (read-only AND only "
                    "orders/payments: checkout sessions, payment intents, charges, invoices, customers), chat-only, no-refunds, "
                    "no-money-out, no-destructive. Confirm with the user first; the rule is recorded as made by this agent.",
     "inputSchema": {"type": "object", "properties": {
         "phrase": dict(S, description="the user's words, e.g. 'block refunds for ben'"), "key": S,
         "deny": S, "allow": S, "who": dict(S, description="@handle, or * for everyone"), "where": S,
         "profile": S, "name": S, "expires": dict(S, description="e.g. 7d")}}},
    {"name": "overlay_rule_remove", "annotations": dict(ACT, title="Remove key rule"),
     "description": "Removes an overlay rule by name or id (optionally only for one @handle). Confirm with the user first.",
     "inputSchema": {"type": "object", "properties": {"rule": S, "key": S, "who": S}, "required": ["rule"]}},
    {"name": "overlay_test", "annotations": dict(RO, title="Test key rule"),
     "description": "Dry run: would this call be allowed for this dev? e.g. key STRIPE_SECRET_KEY, who @ben, request "
                    "'POST /v1/refunds amount=9000'. Returns allow/deny and the rule name. Sends nothing. Read-only.",
     "inputSchema": {"type": "object", "properties": {"key": S, "who": S, "request": S}, "required": ["key", "request"]}},
    {"name": "call_log", "annotations": dict(RO, title="Call log"),
     "description": "What a dev's agent (or the user's own agents: who=self) called with the user's keys: time, method, "
                    "operation path template, status, allowed or refused and the rule. Metadata only (never values or bodies). "
                    "Use for 'what did <dev>'s agent call today'. Read-only.",
     "inputSchema": {"type": "object", "properties": {"who": S, "key": S,
                                                      "since": dict(S, description="today (default), 1h, 7d"),
                                                      "denied": {"type": "boolean"}}}},
    {"name": "give_key", "annotations": dict(ACT, title="Give key"),
     "description": "GIVES @someone use of one of the user's keys for a while (they never see the value; calls run through the "
                    "user's machine): duration 1h|1d|7d|'until 2026-12-31', optional profile (read-only, orders-only, "
                    "chat-only) and quotas. Nothing is shared until they accept. Confirm with the user first.",
     "inputSchema": {"type": "object", "properties": {"user": S, "key": S, "duration": S, "profile": S,
                                                      "calls_per_day": {"type": "integer"}, "money_out_max": {"type": "integer"}},
                     "required": ["user", "key", "duration"]}},
]


def mcp_handlers(_json):
    def rules(a):
        args = ["overlay", "ls"] + ([a["key"]] if a.get("key") else []) + (["--for", a["who"]] if a.get("who") else [])
        return _json(args)

    def add(a):
        if a.get("phrase"):
            return _json(["overlay", "explain", a["phrase"], "--apply"] + (["--key", a["key"]] if a.get("key") else []))
        if a.get("profile"):
            if not a.get("key"):
                raise LpError("which key? pass key")
            return _json(["overlay", "profile", "apply", a["key"], a["profile"], "--for", a.get("who") or "*"]
                         + (["--expires", a["expires"]] if a.get("expires") else []))
        if not a.get("key"):
            raise LpError("which key? pass key, or pass phrase")
        args = ["overlay", "rule", "add", a["key"], "--for", a.get("who") or "*"]
        for k in ("deny", "allow", "where", "name", "expires"):
            if a.get(k):
                args += ["--" + k, a[k]]
        return _json(args)

    def rm(a):
        return _json(["overlay", "rm", a["rule"]] + (["--key", a["key"]] if a.get("key") else [])
                     + (["--for", a["who"]] if a.get("who") else []))

    def test(a):
        return _json(["overlay", "test", a["key"], "--as", a.get("who") or "*", a["request"]])

    def calls(a):
        since = (a.get("since") or "today").strip().lower()
        args = ["calls"] + (["--today"] if since == "today" else ["--since", since])
        if a.get("who"):
            args += ["--who", a["who"]]
        if a.get("key"):
            args += ["--key", a["key"]]
        if a.get("denied"):
            args += ["--denied"]
        return _json(args)

    def give(a):
        args = ["key", "give", a["user"], a["key"], "--for"] + str(a["duration"]).split()
        if a.get("profile"):
            args += ["--profile", a["profile"]]
        if a.get("calls_per_day") is not None:
            args += ["--calls-per-day", str(a["calls_per_day"])]
        if a.get("money_out_max") is not None:
            args += ["--money-out-max", str(a["money_out_max"])]
        return _json(args)
    return {"overlay_rules": rules, "overlay_rule_add": add, "overlay_rule_remove": rm, "overlay_test": test,
            "call_log": calls, "give_key": give}


# ------------------------------------------------------------------ parsers
def add_parsers(sub):
    ov = sub.add_parser("overlay", help="API overlay rules on your keys: what each dev's agent may call (Stripe, OpenAI, any OpenAPI)")
    os_ = ov.add_subparsers(dest="ovcmd")
    x = os_.add_parser("providers", help="provider catalogs (shipped + imported)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_providers)
    x = os_.add_parser("ops", help="operations of a provider: lp overlay ops stripe --group refunds")
    x.add_argument("provider")
    x.add_argument("--group")
    x.add_argument("--tag", choices=list(catalog.TAGS))
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ops)
    x = os_.add_parser("import", help="import any API: lp overlay import openapi spec.json --as myapi --hosts api.myapi.com")
    x.add_argument("kind", choices=["openapi"])
    x.add_argument("spec", help="file or https URL (JSON or YAML)")
    x.add_argument("--as", dest="as_", help="catalog id (default: from the file name)")
    x.add_argument("--hosts", help="API hosts (default: from the spec's servers)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_import)
    rule = os_.add_parser("rule", help="add a rule: lp overlay rule add KEY --deny refunds --for @dev")
    rs = rule.add_subparsers(dest="rcmd")
    x = rs.add_parser("add")
    x.add_argument("key")
    x.add_argument("--deny", help="group (refunds), tag (destructive, money_out, write, admin), op id, or \"METHOD /path\"")
    x.add_argument("--allow", help="same targets; puts the dev in allow-list mode (everything else refused)")
    x.add_argument("--where", action="append", help="parameter condition: amount>5000, model in [gpt-4o-mini], currency=usd")
    x.add_argument("--for", dest="for_", help="@handle, ~device, self (your own agents) or * (everyone; default)")
    x.add_argument("--name")
    x.add_argument("--expires", help="rule stops applying after 1h, 7d, until 2026-12-31")
    x.add_argument("--calls-per-day", type=int, help="quota rule: calls per UTC day (429 after)")
    x.add_argument("--money-out-max", help="quota rule: total money-out amount per UTC day (smallest unit, e.g. cents)")
    x.add_argument("--provider", help="catalog to use for this key (default: the key's provider or its hosts)")
    x.add_argument("--note")
    x.add_argument("--replace", action="store_true", help="replace a rule with the same name and who")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_rule_add)
    x = rs.add_parser("rm")
    x.add_argument("rule")
    x.add_argument("--key")
    x.add_argument("--for", dest="for_")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_rule_rm)
    x = os_.add_parser("rm", help="remove a rule by name or id")
    x.add_argument("rule")
    x.add_argument("--key")
    x.add_argument("--for", dest="for_")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_rule_rm)
    prof = os_.add_parser("profile", help="apply a profile: lp overlay profile apply KEY read-only --for @dev")
    ps = prof.add_subparsers(dest="pcmd")
    x = ps.add_parser("apply")
    x.add_argument("key")
    x.add_argument("profile")
    x.add_argument("--for", dest="for_")
    x.add_argument("--expires")
    x.add_argument("--provider")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_profile_apply)
    x = os_.add_parser("profiles", help="profiles for a key or provider")
    x.add_argument("key", help="KEY_NAME or provider id")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_profiles)
    x = os_.add_parser("ls", help="rules per key (lp overlay ls [KEY] [--for @dev])")
    x.add_argument("key", nargs="?")
    x.add_argument("--for", dest="for_")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ls)
    x = os_.add_parser("test", help="dry run: lp overlay test KEY --as @dev \"POST /v1/refunds amount=9000\"")
    x.add_argument("key")
    x.add_argument("request")
    x.add_argument("--as", dest="as_", help="@handle (default: *)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_test)
    x = os_.add_parser("explain", help="plain words -> the rule: lp overlay explain \"block refunds for ben\" [--apply]")
    x.add_argument("text")
    x.add_argument("--key")
    x.add_argument("--apply", action="store_true", help="run it (the rule is recorded as made by an agent)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_explain)
    x = os_.add_parser("default", help="what happens to calls no rule matches: allow (default) | deny")
    x.add_argument("key")
    x.add_argument("mode", choices=["allow", "deny"])
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_default)
    x = os_.add_parser("reset", help="remove every rule on a key (back to allowed hosts only)")
    x.add_argument("key")
    x.add_argument("--yes", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_reset)
    x = os_.add_parser("sync", help="send rule NAMES per dev to the registry again (normally automatic)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_sync)

    c = sub.add_parser("calls", help="the call log of your keys (who called what, allowed or refused): lp calls --who @dev --today")
    c.add_argument("action", nargs="?", choices=["summary", "sync"])
    c.add_argument("--who", help="@handle, ~device or self")
    c.add_argument("--key")
    c.add_argument("--today", action="store_true")
    c.add_argument("--since", help="1h, 7d ...")
    c.add_argument("--week", action="store_true")
    c.add_argument("--denied", action="store_true", help="only refused calls")
    c.add_argument("--limit", type=int)
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=lambda a: {"summary": cmd_calls_summary, "sync": cmd_calls_sync}.get(a.action, cmd_calls)(a))

    x = sub.add_parser("ui", help="open the local Keys / Devs / Rules / Calls page (served by your keyd, nothing hosted)")
    x.add_argument("--no-open", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ui)


def add_key_give(ks):
    x = ks.add_parser("give", help="give @dev use of a key for a while, with a profile/rules: lp key give @dev KEY --for 1d --profile read-only")
    x.add_argument("user", nargs="?", help="@handle")
    x.add_argument("key")
    x.add_argument("--for", dest="for_", nargs="+", help="1h | 1d | 7d | 30m | until 2026-12-31 (default 1d)")
    x.add_argument("--profile", help="read-only, orders-only, chat-only, no-refunds ... (lp overlay profiles KEY)")
    x.add_argument("--rule", action="append", help="\"deny refunds\" | \"allow POST /v1/chat/completions where model in [gpt-4o-mini]\"")
    x.add_argument("--calls-per-day", type=int)
    x.add_argument("--money-out-max")
    x.add_argument("--link", action="store_true", help="a single-use key link for someone without an account (same as lp link create key:NAME)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_give)
