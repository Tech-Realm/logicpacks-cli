"""Invite a contributor in one step, and remove them in one step.

Owner (on their own machine, with their own `gh` login):
  logicpacks invite <github-user> [--repo o/r] [--permission write|triage|read] [--protect]
                    [--key NAME [--rules "read-only orders"] [--until friday] [--cap 5/day]]... [--message TEXT]
  logicpacks invite status [<github-user>]          versions, what their agent confirmed
  logicpacks offboard <github-user> [--repo o/r]    GitHub collaborator + keys + grants + links, one revoke
Contributor (no LogicPacks account):
  logicpacks access verify <access-url> [--accept-invite] [--live] [--confirm]

Honesty rules this module keeps:
  - GitHub calls run through the owner's own `gh` here. No GitHub token is read, stored or sent anywhere by lp.
  - Keys are NAMES. Values stay in the owner's vault; the contributor uses them through the owner's keyd.
  - The access link's content is encrypted with a key derived from the link token (converter/access.py). LogicPacks
    stores the ciphertext, sha256 of the token and sha256 of the owner token, never the tokens.
  - Each grant says what is enforced by THIS lp and what was asked for but is not enforced yet.
The only code that touches keyd/grants is the "keys" section below; it calls the public functions of keycmds/simple and,
when present, identity links, overlay rules and managed caps.
"""
import base64
import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import util
from .util import LpError

PERMS = {"read": "pull", "triage": "triage", "write": "push"}
PERM_LABEL = {"pull": "read", "triage": "triage", "push": "write"}
GH_USER_RX = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO_RX = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,38})/[A-Za-z0-9._\-]{1,100}$")
PROBES = {   # harmless reads, one per provider (GET only, no side effects)
    "stripe": ("GET", "https://api.stripe.com/v1/balance"),
    "openai": ("GET", "https://api.openai.com/v1/models"),
    "anthropic": ("GET", "https://api.anthropic.com/v1/models"),
    "groq": ("GET", "https://api.groq.com/openai/v1/models"),
    "resend": ("GET", "https://api.resend.com/domains"),
    "github": ("GET", "https://api.github.com/user"),
    "deepseek": ("GET", "https://api.deepseek.com/models"),
    "replicate": ("GET", "https://api.replicate.com/v1/account"),
}


def converter_url():
    cfg = util.load_json(util.path("converter.json"), {}) or {}
    return (os.environ.get("LP_CONVERTER_URL") or cfg.get("url") or "https://convert.logicpacks.io").rstrip("/")


def site_url():
    return (os.environ.get("LP_SITE") or "https://logicpacks.io").rstrip("/")


RESERVED_OWNERS = None


def pack_url(repo):
    global RESERVED_OWNERS
    if RESERVED_OWNERS is None:
        try:
            from converter.core import RESERVED_OWNERS as R   # same list the site uses (source checkout)
            RESERVED_OWNERS = R
        except Exception:
            RESERVED_OWNERS = frozenset(["about", "api", "docs", "github", "github.com", "keys", "login", "mcp", "p", "h", "u",
                                         "mock", "convert", "setup", "spaces", "packs", "badge", "status"])
    owner = repo.split("/")[0]
    return "%s/%s%s" % (site_url(), "github.com/" if owner.lower() in RESERVED_OWNERS else "", repo)


# ------------------------------------------------------------------ local state (owner side, 0600)
def _state():
    return util.load_json(util.path("invites.json"), {}) or {}


def _save(st):
    util.save_json(util.path("invites.json"), st)


def _rid(repo, user):
    return "%s|%s" % (repo.lower(), user.lower())


# ------------------------------------------------------------------ GitHub through the owner's own gh
class GhError(LpError):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def gh_bin():
    b = os.environ.get("LP_GH") or shutil.which("gh")
    if not b:
        raise LpError("GitHub CLI (gh) not found. Install it and run `gh auth login` (lp uses your own GitHub login, "
                      "LogicPacks never holds it). Or use GitHub's own page: https://github.com/<owner>/<repo>/settings/access")
    return b


def gh_api(path, method="GET", fields=None, body=None):
    """`gh api` as the person on this machine. Returns (status, json|None). Raises GhError on HTTP errors."""
    args = [gh_bin(), "api", "-X", method, "-H", "Accept: application/vnd.github+json", path, "--include"]
    inp = None
    if body is not None:
        args += ["--input", "-"]
        inp = json.dumps(body)
    for k, v in (fields or {}).items():
        args += ["-f", "%s=%s" % (k, v)]
    p = subprocess.run(args, input=inp, capture_output=True, text=True, timeout=60)
    out = p.stdout or ""
    head, _, rest = out.partition("\r\n\r\n") if "\r\n\r\n" in out else out.partition("\n\n")
    m = re.match(r"HTTP/[\d.]+ (\d{3})", head or "")
    status = int(m.group(1)) if m else (200 if p.returncode == 0 else 0)
    if p.returncode != 0 or status >= 400:
        err = (rest or p.stderr or "").strip()
        try:
            err = json.loads(rest).get("message") or err
        except Exception:
            pass
        m2 = re.search(r"HTTP (\d{3})", p.stderr or "")
        status = status if status >= 400 else (int(m2.group(1)) if m2 else 0)
        if status == 0 and "auth" in (p.stderr or "").lower():
            raise LpError("gh is not logged in here: run `gh auth login` (your own GitHub account)")
        raise GhError(status, "GitHub %s %s: %s %s" % (method, path, status or "", _clean(err)[:300]))
    rest = rest.strip()
    try:
        return status, (json.loads(rest) if rest else None)
    except ValueError:
        return status, None


def _clean(s):
    return re.sub(r"(gh[pousr]_|github_pat_)[A-Za-z0-9_]+", r"\1***", str(s or ""))


def repo_from_git(cwd="."):
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=cwd, capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        url = ""
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not m:
        raise LpError("which repo? pass --repo owner/name (no GitHub origin remote here)")
    return m.group(1)


def norm_repo(repo):
    repo = re.sub(r"^(https?://)?(www\.)?(github\.com/|logicpacks\.io/(github\.com/)?)", "", (repo or "").strip()).strip("/")
    repo = re.sub(r"\.git$", "", "/".join(repo.split("/")[:2]))
    if not REPO_RX.match(repo):
        raise LpError("repo must be owner/name (got %r)" % repo)
    return repo


# ------------------------------------------------------------------ time
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def parse_until(s, now=None):
    """'7d' | '12h' | 'friday' | 'fri' | '2026-12-31' | 'tomorrow' -> unix time (end of that local day for dates/days)."""
    now = now or time.time()
    s = str(s or "").strip().lower()
    if not s:
        return None
    if re.match(r"^\d+\s*[smhd]?$", s):
        return int(now + util.parse_ttl(s))
    today = datetime.datetime.fromtimestamp(now).date()
    day = None
    if s == "today":
        day = today
    elif s == "tomorrow":
        day = today + datetime.timedelta(days=1)
    elif re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        day = datetime.date(*map(int, s.split("-")))
    else:
        w = s[:3]
        hit = [i for i, d in enumerate(DAYS) if d.startswith(w)] if len(s) >= 3 else []
        if hit:
            delta = (hit[0] - today.weekday()) % 7 or 7
            day = today + datetime.timedelta(days=delta)
    if not day:
        raise LpError("cannot read %r as a time (use 7d, 12h, friday, 2026-12-31)" % s)
    t = int(time.mktime(datetime.datetime(day.year, day.month, day.day, 23, 59, 59).timetuple()))
    if t <= now:
        raise LpError("%s is in the past" % s)
    return t


def when(ts):
    return time.strftime("%a %Y-%m-%d %H:%M", time.localtime(int(ts))) if ts else "-"


def parse_cap(s):
    """'5/day' | '$5/day' | '5' (USD per day) | '200 calls/day' -> {"usd": 5.0} / {"requests": 200}."""
    s = str(s or "").strip().lower().replace("$", "").replace("usd", "").strip()
    if not s:
        return None
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(calls?|requests?|req)?\s*(?:/|per\s*)?\s*(day|d)?$", s)
    if not m:
        raise LpError("cap must look like 5/day (USD) or '200 calls/day'")
    n = float(m.group(1))
    return {"requests": int(n)} if m.group(2) else {"usd": n}


def cap_text(c):
    if not c:
        return None
    return ("%d calls/day" % c["requests"]) if c.get("requests") else ("$%g/day" % c["usd"])


# ------------------------------------------------------------------ keys (thin layer over keyd / grants)
def key_features():
    f = {"links": False, "overlay": False, "managed": False}
    try:
        from . import identity
        f["links"] = hasattr(identity, "create_link")
    except Exception:
        pass
    try:
        from .overlay import policy as _p  # noqa: F401
        f["overlay"] = True
    except Exception:
        pass
    try:
        from . import caps as _c
        f["managed"] = hasattr(_c, "set_rule")
    except Exception:
        pass
    return f


def _vault_meta():
    from . import keycmds
    return keycmds._vault().meta()


def _rules_plan(name, provider, rules_text):
    """A phrase ('read-only orders', 'no refunds', 'chat only') -> the closest overlay profile of this key's provider.
    Returns {"profile", "desc", "partial"} or None when nothing matches. One profile per grant: it is what a key link carries."""
    from .overlay import catalog
    try:
        cat = catalog.load(provider) if provider else None
    except Exception:
        cat = None
    profs = catalog.profiles(cat)   # generic profiles (read-only, no-destructive, ...) plus the provider's own
    if not profs:
        return None
    t = (rules_text or "").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    if slug in profs:
        return {"profile": slug, "desc": profs[slug].get("desc"), "partial": False}
    read_only = bool(re.search(r"read[- ]?only|readonly|\bread\b", t))
    words = re.findall(r"[a-z][a-z0-9_]*", t.replace("read-only", " ").replace("read only", " "))
    deny, allow, neg = [], [], False
    for w in words:
        if w in ("no", "not", "block", "deny", "without", "except"):
            neg = True
            continue
        hit = catalog.resolve_target(cat, w)
        if hit and hit[0] in ("group", "tag"):
            (deny if neg else allow).append(hit[1])
        neg = False

    def pick(pred):
        return next((n for n, p in sorted(profs.items()) if pred(p)), None)
    choice = None
    if allow:
        choice = pick(lambda p: p.get("effect", "allow") == "allow" and set(allow) <= set(p.get("groups") or [])
                      and (not read_only or "read" in (p.get("tags") or [])))
    elif read_only:
        choice = "read-only" if "read-only" in profs else None
    elif deny:
        choice = pick(lambda p: p.get("effect") == "deny" and set(deny) <= set((p.get("groups") or []) + (p.get("tags") or [])))
    if not choice:
        return None
    partial = bool(deny and allow) or (bool(deny) and choice and profs[choice].get("effect") == "allow" and not read_only)
    return {"profile": choice, "desc": profs[choice].get("desc"), "partial": partial}


def _link_principals(link_id):
    """Who redeemed one of my key links (device ids or handles), from the registry's link log."""
    from . import identity
    ev = identity._reg().get("/v1/links/%s/log" % urllib.parse.quote(link_id, safe=""), auth=True).get("events") or []
    return sorted({e["principal"] for e in ev if e.get("action") == "redeem"})


def grant_key(spec, gh_user, lp_handle=None, feats=None):
    """One per-person key grant. spec = {name, rules, until(ts), cap({usd}|{requests})}. Returns the grant entry (names only).
    The key value never moves: the contributor's calls go through the owner's keyd, inside these rules."""
    feats = feats or key_features()
    name = spec["name"]
    meta = _vault_meta()
    if name not in meta:
        raise LpError("no key %s in your vault (logicpacks key add %s); nothing was granted" % (name, name))
    m = meta[name]
    exp = spec.get("until") or int(time.time() + 7 * 86400)
    ttl = max(60, exp - int(time.time()))
    who = ("@" + lp_handle.lstrip("@").lower()) if lp_handle else None
    entry = {"name": name, "provider": m.get("provider"), "hosts": m.get("hosts") or [], "exp": exp, "status": "not granted",
             "ref": {}, "enforced": {"hosts": bool(m.get("hosts")), "endpoints": False, "rate": None, "cap": None}}
    probe = PROBES.get(m.get("provider") or "")
    if probe:
        entry["probe"] = {"method": probe[0], "url": probe[1]}
    if m.get("rate"):
        entry["enforced"]["rate"] = "%s/min (whole key)" % m["rate"]
    not_enf = []
    plan = None
    if spec.get("rules"):
        if feats["overlay"]:
            plan = _rules_plan(name, m.get("provider"), spec["rules"])
            if not plan:
                not_enf.append("rules %r (no overlay profile of %s matches; allowed hosts only)" % (spec["rules"], m.get("provider") or "this key"))
            elif plan["partial"]:
                not_enf.append("rules %r: only profile %s is enforced" % (spec["rules"], plan["profile"]))
        else:
            not_enf.append("endpoint rules %r (allowed hosts only until keyd overlay rules are in this lp)" % spec["rules"])
    prof = plan and plan["profile"]
    # 1. the grant: an @handle they already have (they accept), else a no-account key link, else nothing (said plainly)
    if who:
        from . import simple
        r, _line = simple.share(name, who, ttl="%ds" % ttl)
        entry["status"] = "granted"
        entry["ref"] = {"handle": who, "invite": r.get("id")}
        entry["join"] = "logicpacks invite accept %s   (as @%s)" % (r.get("id"), who.lstrip("@"))
        if prof:
            from .overlay import policy
            pol = policy.get_or_new(name)
            rule = policy.profile_rule(pol, prof, who, created_by="invite", expires=exp)
            policy.add_rule(pol, rule, replace=True)
            policy.save(pol)
            entry["ref"]["overlay_rules"] = [rule["id"]]
    elif feats["links"]:
        from . import identity, client
        if not client.have_identity() or not util.config().get("handle"):
            entry["status"] = ("not granted: sharing a key needs your LogicPacks sign-in (logicpacks login); they still need "
                               "no account")
        else:
            lk = identity.create_link("key:" + name, single_use=True, expires="%ds" % min(ttl, 30 * 86400), key_for="%ds" % ttl,
                                      profile=prof, label=("invite %s" % gh_user)[:60])
            entry["status"] = "granted"
            entry["ref"] = {"link": lk.get("id")}
            entry["join"] = "logicpacks join %s" % lk.get("url")
            hj = util.load_json(util.path("host.json")) or {}
            if not hj.get("url"):
                entry["note"] = "the owner's key host must be on for calls to work (logicpacks host up)"
    else:
        entry["status"] = ("not granted: this lp can only share a key with a LogicPacks @handle. Re-run with "
                           "--lp-handle <their handle>, or update lp for no-account key links")
    if prof and entry["status"] == "granted":
        entry["endpoints"] = "%s: %s" % (prof, plan.get("desc") or "")
        entry["enforced"]["endpoints"] = True
    # caps (spend/quota per person) when this lp has them
    if spec.get("cap"):
        c = spec["cap"]
        if feats["managed"] and who:
            from . import caps
            caps.set_rule(name, who=who, period="day", requests=c.get("requests"), usd=c.get("usd"), created_by="invite")
            entry["enforced"]["cap"] = cap_text(c)
            entry["ref"]["cap_who"] = who
        elif feats["managed"] and entry["ref"].get("link"):
            entry["ref"]["cap_pending"] = c   # applied to the device that redeems the link (logicpacks invite status / sync)
            not_enf.append("cap %s (applies once they join; your lp sets it on the next `logicpacks invite status`)" % cap_text(c))
        else:
            not_enf.append("cap %s (rate limit only until spend caps are in this lp)" % cap_text(c))
    lim = [x for x in (entry["enforced"]["rate"] and "rate %s" % entry["enforced"]["rate"], entry["enforced"]["cap"]) if x]
    entry["limits"] = ", ".join(lim) or "none enforced"
    if not_enf:
        entry["requested_not_enforced"] = "; ".join(not_enf)
    entry["requested"] = {"rules": spec.get("rules"), "cap": cap_text(spec.get("cap"))}
    return entry


def apply_pending_caps(entry):
    """Link grants: once the contributor's device redeemed the link, put the per-person cap on that device. True if applied."""
    ref = entry.get("ref") or {}
    if not ref.get("cap_pending") or not ref.get("link"):
        return False
    try:
        from . import caps
        whos = _link_principals(ref["link"])
    except Exception:
        return False
    c = ref["cap_pending"]
    for w in whos:
        caps.set_rule(entry["name"], who=w, period="day", requests=c.get("requests"), usd=c.get("usd"), created_by="invite")
    if whos:
        ref["cap_who"] = whos[0]
        ref.pop("cap_pending", None)
        entry["enforced"]["cap"] = cap_text(c)
        entry["limits"] = ", ".join(x for x in (entry["enforced"]["rate"] and "rate %s" % entry["enforced"]["rate"], entry["enforced"]["cap"]) if x)
        return True
    return False


def revoke_key(entry):
    """Undo one grant_key(): only this key for this person. Returns a summary line."""
    ref = entry.get("ref") or {}
    name = entry["name"]
    done = []
    if ref.get("handle"):
        from . import simple
        try:
            simple.unshare(name, ref["handle"])
            done.append("grant to %s" % ref["handle"])
        except Exception as e:
            done.append("grant to %s: %s" % (ref["handle"], e))
    if ref.get("link"):
        from . import client, identity, keycmds
        try:
            whos = _link_principals(ref["link"])
            identity._reg().delete("/v1/links/" + urllib.parse.quote(ref["link"], safe=""))
            for w in whos:
                keycmds._local_revoke(name, w)
                client.Registry().post("/v1/revoke", {"key": name, "grantee": w})
            done.append("key link %s and %d grant(s) made through it" % (ref["link"], len(whos)))
        except Exception as e:
            done.append("key link %s: %s" % (ref["link"], e))
    if ref.get("overlay_rules") and ref.get("handle"):
        try:
            from .overlay import policy
            pol = policy.get_or_new(name)
            for rid in ref["overlay_rules"]:
                policy.remove_rules(pol, rid)
            policy.save(pol)
            done.append("%d overlay rule(s)" % len(ref["overlay_rules"]))
        except Exception as e:
            done.append("overlay rules: %s" % e)
    if ref.get("cap_who"):
        try:
            from . import caps
            caps.remove_rule(name, who=ref["cap_who"])
            done.append("cap")
        except Exception as e:
            done.append("cap: %s" % e)
    try:
        from . import keycmds
        keycmds._reload_keyd()
    except Exception:
        pass
    return "%s: %s" % (name, ", ".join(done) or "nothing was granted")


# ------------------------------------------------------------------ converter access API
def _http(method, path, body=None, owner_token=None, base=None, timeout=20):
    url = (base or converter_url()) + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "User-Agent": "lp/invite", "Accept": "application/json"})
    if owner_token:
        req.add_header("X-Owner-Token", owner_token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error")
        except Exception:
            msg = e.reason
        if e.code == 410:
            return 410, {"error": msg}
        raise LpError("LogicPacks %s %s: %s %s" % (method, path.split("?")[0], e.code, msg))
    except urllib.error.URLError as e:
        raise LpError("cannot reach %s (%s)" % (base or converter_url(), e.reason))


def token_id(token):
    return hashlib.sha256(("lp-access-id-v1:" + token).encode()).hexdigest()


def owner_id(owner_token):
    return hashlib.sha256(("lp-access-owner-v1:" + owner_token).encode()).hexdigest()


def content_key(token):
    return hashlib.sha256(("lp-access-key-v1:" + token).encode()).digest()


def seal(token, obj):
    from . import vault
    return base64.b64encode(vault.encrypt(content_key(token), json.dumps(obj, sort_keys=True).encode())).decode()


def unseal(token, b64):
    from . import vault
    return json.loads(vault.decrypt(content_key(token), base64.b64decode(b64)).decode())


def _no_secrets(obj):
    """Refuse to send anything that looks like a key or token (belt and braces: grants hold names only)."""
    from . import scan
    txt = json.dumps(obj)
    if scan.find_secrets(txt) or re.search(r"(gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}", txt):
        raise LpError("refusing to send: the access link content looks like it holds a secret value")


def publish_access(repo, user, grant, exp, series=None, owner_token=None):
    token = "lpx_" + secrets.token_urlsafe(32)
    owner_token = owner_token or ("lpo_" + secrets.token_urlsafe(32))
    _no_secrets(grant)
    body = {"repo": repo, "contributor": user, "token_id": token_id(token), "owner_id": owner_id(owner_token),
            "sealed": seal(token, grant), "exp": int(exp)}
    if series:
        body["series"] = series
    _, r = _http("POST", "/api/access", body, owner_token=owner_token)
    url = pack_url(repo) + "/access/" + token
    return {"url": url, "token": token, "owner_token": owner_token, "series": r["series"], "version": r["version"], "id": r["id"]}


# ------------------------------------------------------------------ diff between two grants (owner computes it: the server cannot read either)
def diff(old, new):
    if not old:
        return []
    out = []
    oa, na = old.get("repo_access") or {}, new.get("repo_access") or {}
    if oa.get("permission") != na.get("permission"):
        out.append("repo permission: %s -> %s" % (oa.get("permission_label"), na.get("permission_label")))
    if bool(oa.get("protected")) != bool(na.get("protected")):
        out.append("default branch protection: %s -> %s" % ("on" if oa.get("protected") else "off", "on" if na.get("protected") else "off"))
    ok = {k["name"]: k for k in old.get("keys") or []}
    nk = {k["name"]: k for k in new.get("keys") or []}
    for n in sorted(set(nk) - set(ok)):
        out.append("added key %s (%s, until %s)" % (n, nk[n].get("endpoints") or "allowed hosts only", when(nk[n].get("exp"))))
    for n in sorted(set(ok) - set(nk)):
        out.append("removed key %s" % n)
    for n in sorted(set(ok) & set(nk)):
        a, b = ok[n], nk[n]
        for f, label in (("endpoints", "endpoints"), ("limits", "limits"), ("status", "status")):
            if (a.get(f) or "") != (b.get(f) or ""):
                out.append("%s %s: %s -> %s" % (n, label, a.get(f) or "none", b.get(f) or "none"))
        if a.get("exp") != b.get("exp"):
            out.append("%s expiry: %s -> %s" % (n, when(a.get("exp")), when(b.get("exp"))))
        if (a.get("requested") or {}) != (b.get("requested") or {}):
            out.append("%s asked for: %s -> %s" % (n, _req(a), _req(b)))
    if (old.get("message") or "") != (new.get("message") or "") and new.get("message"):
        out.append("new note from the owner")
    return out


def _req(k):
    r = k.get("requested") or {}
    return ", ".join(x for x in (r.get("rules"), r.get("cap")) if x) or "nothing"


# ------------------------------------------------------------------ owner: invite / update
def invite(user, repo=None, permission="write", protect=False, keys=None, message=None, lp_handle=None, link_for="30d",
           dry_run=False):
    user = (user or "").lstrip("@")
    if not GH_USER_RX.match(user):
        raise LpError("give their GitHub username, e.g. logicpacks invite sara")
    repo = norm_repo(repo) if repo else repo_from_git()
    if permission not in PERMS:
        raise LpError("permission must be read, triage or write")
    gperm = PERMS[permission]
    st = _state()
    rec = st.get(_rid(repo, user))
    if rec and rec.get("offboarded"):
        rec = None
    steps = []
    # 1. GitHub (owner's own gh)
    _, info = gh_api("repos/%s" % repo)
    if not (info or {}).get("permissions", {}).get("admin"):
        raise LpError("you need admin rights on %s to add collaborators (your gh login is not an admin there)" % repo)
    try:
        gh_api("users/%s" % user)
    except GhError as e:
        if e.status == 404:
            raise LpError("no GitHub user %s" % user)
        raise
    branch = info.get("default_branch") or "main"
    personal = ((info.get("owner") or {}).get("type") or "User") == "User"
    if personal and permission != "write":
        raise LpError("%s is a personal repo: GitHub gives collaborators on personal repos one level (write). For %s access, "
                      "use a repo owned by an organization; or invite with write plus --protect (changes only through a "
                      "reviewed PR)" % (repo, permission))
    perm_fields = {} if personal else {"permission": gperm}
    ra = {"permission": gperm, "permission_label": permission, "status": "invited"}
    if not dry_run:
        pending = None
        try:
            _, invs = gh_api("repos/%s/invitations" % repo)
            pending = next((i for i in invs or [] if (i.get("invitee") or {}).get("login", "").lower() == user.lower()), None)
        except GhError:
            pass
        if pending:
            if PERM_LABEL.get({"read": "pull", "write": "push"}.get(pending.get("permissions"), pending.get("permissions"))) != permission:
                if not personal:
                    gh_api("repos/%s/invitations/%s" % (repo, pending["id"]), "PATCH", fields={"permissions": permission})
            ra.update(status="invited (pending)", invitation=pending["id"])
            steps.append("GitHub invite to %s already pending (%s)" % (user, permission))
        else:
            code, r = gh_api("repos/%s/collaborators/%s" % (repo, user), "PUT", fields=perm_fields)
            if code == 201 and r:
                ra.update(status="invited", invitation=r.get("id"))
                steps.append("GitHub: invited %s to %s with %s access (they accept at https://github.com/%s/invitations)" % (user, repo, permission, repo))
            else:
                ra.update(status="active")
                steps.append("GitHub: %s already a collaborator on %s; permission set to %s" % (user, repo, permission))
        ra["accept"] = "https://github.com/%s/invitations" % repo if ra["status"].startswith("invited") else None
    # branch protection: suggest (or apply with --protect)
    prot = _protection(repo, branch)
    if protect and not prot.get("on") and not dry_run:
        prot = _protect(repo, branch)
        steps.append("GitHub: %s" % prot["text"])
    ra["protected"] = bool(prot.get("on"))
    ra["branch_rule"] = ("%s is protected: changes land through a reviewed pull request." % branch if prot.get("on") else
                         "Push to your own branches and open a pull request into %s." % branch)
    suggestion = None
    if permission == "write" and not prot.get("on"):
        suggestion = ("Suggested: protect %s so changes only land through a reviewed PR: "
                      "logicpacks invite %s --repo %s --protect%s" % (branch, user, repo, (" (%s)" % prot["note"]) if prot.get("note") else ""))
    # 2. the pack
    purl = pack_url(repo)
    cmds = ["uvx logicpacks@latest add github.com/%s --clone   # %s" % (
                repo, "private repo: clones with your own GitHub access and builds the pack on your machine" if info.get("private")
                else "the pack: purpose, Super Skills, playbooks"),
            "cd %s && ./lp-mock.sh &   # local stateful mocks for keys you do not have" % repo.split("/")[1]]
    pack = {"url": purl, "commands": cmds, "account": "none needed", "private": bool(info.get("private"))}
    # 3. keys
    feats = key_features()
    key_entries = []
    old_keys = {k["name"]: k for k in ((rec or {}).get("grant") or {}).get("keys") or []}
    for spec in keys or []:
        if spec["name"] in old_keys and not dry_run:
            revoke_key(old_keys[spec["name"]])   # a changed key grant replaces the old one
        key_entries.append(grant_key(spec, user, lp_handle, feats) if not dry_run else
                           {"name": spec["name"], "status": "dry run", "exp": spec.get("until")})
    # keys given before and not named now are kept (an update changes what it names)
    for n, k in old_keys.items():
        if n not in {s["name"] for s in keys or []}:
            key_entries.append(k)
    for k in key_entries:
        steps.append("key %s: %s%s" % (k["name"], k["status"], (" (not enforced: %s)" % k["requested_not_enforced"]) if k.get("requested_not_enforced") else ""))
    grant = {"v": 1, "repo": repo, "contributor": user, "repo_access": ra, "pack": pack, "keys": key_entries,
             "message": message or ((rec or {}).get("grant") or {}).get("message"), "features": feats,
             "owner": (util.config().get("handle") or repo.split("/")[0])}
    grant["diff"] = diff((rec or {}).get("grant"), grant)
    if dry_run:
        return {"dry_run": True, "repo": repo, "user": user, "grant": grant, "steps": steps, "suggestion": suggestion}
    exp = int(time.time() + util.parse_ttl(link_for))
    exp = max([exp] + [int(k.get("exp") or 0) for k in key_entries])
    pub = publish_access(repo, user, grant, exp, series=(rec or {}).get("series"), owner_token=(rec or {}).get("owner_token"))
    rec = rec or {"repo": repo, "user": user, "created": int(time.time()), "versions": []}
    rec.update(series=pub["series"], owner_token=pub["owner_token"], grant=grant, lp_handle=lp_handle or rec.get("lp_handle"),
               updated=int(time.time()))
    rec["versions"].append({"version": pub["version"], "token": pub["token"], "url": pub["url"], "id": pub["id"], "created": int(time.time())})
    st[_rid(repo, user)] = rec
    _save(st)
    steps.append("access link v%d%s: %s" % (pub["version"], " (old link now reads superseded)" if pub["version"] > 1 else "", pub["url"]))
    return {"repo": repo, "user": user, "version": pub["version"], "url": pub["url"], "diff": grant["diff"], "steps": steps,
            "suggestion": suggestion, "repo_access": ra, "keys": key_entries, "pack": pack,
            "send": "Send %s this link (their agent reads it, checks each grant and confirms back to you): %s" % (user, pub["url"])}


def _protection(repo, branch):
    try:
        _, p = gh_api("repos/%s/branches/%s/protection" % (repo, urllib.parse.quote(branch, safe="")))
        return {"on": bool((p or {}).get("required_pull_request_reviews")), "note": None if (p or {}).get("required_pull_request_reviews") else "protected, but without a required review"}
    except GhError as e:
        if e.status == 404:
            return {"on": False, "note": None}
        if e.status == 403:
            return {"on": False, "note": "GitHub only offers branch protection on private repos with a paid plan"}
        return {"on": False, "note": str(e)[:120]}


def _protect(repo, branch):
    body = {"required_status_checks": None, "enforce_admins": False, "restrictions": None,
            "required_pull_request_reviews": {"required_approving_review_count": 1, "dismiss_stale_reviews": True}}
    try:
        gh_api("repos/%s/branches/%s/protection" % (repo, urllib.parse.quote(branch, safe="")), "PUT", body=body)
        return {"on": True, "text": "%s now needs a reviewed pull request (1 approval)" % branch}
    except GhError as e:
        return {"on": False, "text": "could not protect %s: %s" % (branch, e), "note": str(e)[:160]}


# ------------------------------------------------------------------ owner: status + offboard
def status(user=None, repo=None):
    out = []
    for rid, rec in sorted(_state().items()):
        if user and rec["user"].lower() != user.lstrip("@").lower():
            continue
        if repo and rec["repo"].lower() != norm_repo(repo).lower():
            continue
        item = {"repo": rec["repo"], "user": rec["user"], "offboarded": rec.get("offboarded"), "versions": [], "acks": []}
        if not rec.get("offboarded") and any(apply_pending_caps(k) for k in (rec.get("grant") or {}).get("keys") or []):
            st_all = _state()
            st_all[rid] = rec
            _save(st_all)
            item["caps_applied"] = True
        if rec.get("owner_token") and rec.get("series"):
            code, s = _http("GET", "/api/access/" + rec["series"], owner_token=rec["owner_token"])
            toks = {v["id"]: v["token"] for v in rec["versions"]}
            item["versions"] = [dict(v, url=next((x["url"] for x in rec["versions"] if x["id"] == v["id"]), None)) for v in s.get("versions", [])]
            for a in s.get("acks", []):
                t = toks.get(a["link"])
                try:
                    body = unseal(t, a["sealed"]) if t else {}
                except Exception:
                    body = {"error": "could not open"}
                item["acks"].append({"at": a["at"], "ok": a["ok"], "version": next((v["version"] for v in s["versions"] if v["id"] == a["link"]), None),
                                     "message": body.get("message"), "results": body.get("results")})
        out.append(item)
    return out


def offboard(user, repo=None, dry_run=False):
    user = user.lstrip("@")
    st = _state()
    recs = [r for r in st.values() if r["user"].lower() == user.lower() and not r.get("offboarded")
            and (not repo or r["repo"].lower() == norm_repo(repo).lower())]
    if not recs:
        raise LpError("no contributor %s invited from this machine%s (logicpacks invite status)" % (user, " on " + repo if repo else ""))
    summary = []
    for rec in recs:
        lines = []
        r = rec["repo"]
        # GitHub: collaborator + any pending invitation (owner's own gh)
        if not dry_run:
            try:
                code, _ = gh_api("repos/%s/collaborators/%s" % (r, user), "DELETE")
                lines.append("GitHub: removed %s as a collaborator" % user)
            except GhError as e:
                lines.append("GitHub: collaborator %s" % ("was not a collaborator" if e.status == 404 else "not removed: %s" % e))
            try:
                _, invs = gh_api("repos/%s/invitations" % r)
                for i in invs or []:
                    if (i.get("invitee") or {}).get("login", "").lower() == user.lower():
                        gh_api("repos/%s/invitations/%s" % (r, i["id"]), "DELETE")
                        lines.append("GitHub: cancelled the pending invitation")
            except GhError as e:
                lines.append("GitHub: could not check invitations (%s)" % e)
        else:
            lines.append("GitHub: would remove %s and any pending invitation" % user)
        # keys and grants
        for k in (rec.get("grant") or {}).get("keys") or []:
            lines.append(("would revoke key %s" % k["name"]) if dry_run else "key " + revoke_key(k))
        # LogicPacks principal (spaces, packs, links) when we know their handle and this lp has offboarding
        if rec.get("lp_handle") and not dry_run:
            try:
                from . import identity
                if hasattr(identity, "_reg"):
                    res = identity._reg().post("/v1/offboard", {"who": rec["lp_handle"].lstrip("@"), "dry_run": False})
                    lines.append("LogicPacks: removed @%s from %d thing(s)" % (rec["lp_handle"].lstrip("@"), res.get("total", 0)))
            except ImportError:
                pass
            except Exception as e:
                lines.append("LogicPacks offboard of @%s: %s" % (rec["lp_handle"].lstrip("@"), e))
        # access links
        if not dry_run and rec.get("series"):
            _, res = _http("POST", "/api/access/%s/revoke" % rec["series"], {}, owner_token=rec["owner_token"])
            lines.append("access links: %d expired (they now read 'revoked')" % res.get("revoked_links", 0))
            rec["offboarded"] = int(time.time())
        summary.append({"repo": r, "user": user, "done": lines})
    if not dry_run:
        _save(st)
    return summary


# ------------------------------------------------------------------ contributor: read + verify + confirm
def parse_access_url(url):
    m = re.search(r"/([^/]+/[^/]+)/access/(lpx_[A-Za-z0-9_-]+?)(?:\.(?:md|json))?(?:[?#].*)?$", url or "")
    if not m:
        raise LpError("give the access link you got (https://logicpacks.io/<owner>/<repo>/access/lpx_...)")
    repo = m.group(1)
    if repo.startswith("github.com/"):
        repo = repo.split("/", 1)[1]
    return repo, m.group(2)


def fetch_access(url):
    repo, token = parse_access_url(url)
    base = url.split("/access/")[0]
    jurl = base + "/access/" + token + ".json"
    if os.environ.get("LP_CONVERTER_URL"):    # tests / self-hosted: read straight from the converter
        jurl = converter_url() + "/github.com/" + repo + "/access/" + token + ".json"
    req = urllib.request.Request(jurl, headers={"Accept": "application/json", "User-Agent": "lp/access"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            v = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            try:
                return json.loads(e.read().decode()), token
            except Exception:
                return {"status": "not found" if e.code == 404 else "revoked"}, token
        raise LpError("could not read the access link: %s" % e.code)
    return v, token


def _gh_probe_repo(repo, want, accept):
    """The contributor's own gh: do they have the access? accept=True accepts a pending invite (they asked for it)."""
    order = ["read", "triage", "write"]
    have = None
    try:
        _, r = gh_api("repos/%s" % repo)
        perms = (r or {}).get("permissions") or {}
        have = "write" if perms.get("push") else "triage" if perms.get("triage") else "read" if perms.get("pull") else None
        if have and order.index(have) >= order.index(want):
            return {"grant": "repo", "ok": True, "detail": "%s access to %s" % (have, repo)}
    except GhError as e:
        if e.status not in (403, 404):
            return {"grant": "repo", "ok": False, "detail": str(e)}
    except LpError as e:
        return {"grant": "repo", "ok": False, "detail": str(e)}
    try:
        _, invs = gh_api("user/repository_invitations")
        inv = next((i for i in invs or [] if (i.get("repository") or {}).get("full_name", "").lower() == repo.lower()), None)
    except GhError as e:
        return {"grant": "repo", "ok": False, "detail": "cannot check your GitHub invitations (%s)" % e}
    if not inv:
        return {"grant": "repo", "ok": False, "detail": "%s on %s, the owner granted %s, and no invitation is pending for your gh account"
                % ("you have " + have if have else "no access", repo, want)}
    if accept:
        gh_api("user/repository_invitations/%s" % inv["id"], "PATCH")
        for _ in range(5):   # GitHub applies the new permission within a moment
            res = _gh_probe_repo(repo, want, False)
            if res["ok"]:
                return dict(res, detail=res["detail"] + " (invitation accepted)")
            time.sleep(2)
        return res
    return {"grant": "repo", "ok": False, "pending": True,
            "detail": "GitHub invitation pending: accept at https://github.com/%s/invitations (or re-run with --accept-invite)" % repo}


def _probe_pack(url):
    req = urllib.request.Request(url + ".md" if not url.endswith(".md") else url, headers={"Accept": "text/markdown", "User-Agent": "lp/access"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            ok = r.status == 200
        return {"grant": "pack", "ok": ok, "detail": "pack page reachable: %s" % url}
    except Exception as e:
        return {"grant": "pack", "ok": False, "detail": "pack page not reachable (%s): %s" % (getattr(e, "code", e), url)}


def _probe_key(k, live):
    name = k["name"]
    if k.get("status") != "granted":
        return {"grant": "key:" + name, "ok": False, "detail": "%s: %s" % (name, k.get("status"))}
    if k.get("exp") and k["exp"] < time.time():
        return {"grant": "key:" + name, "ok": False, "detail": "%s expired %s" % (name, when(k["exp"]))}
    have = None
    try:
        from . import keycmds
        ov = keycmds.refresh_remote()
        if ov is not None:
            have = any(r.get("name") == name and r.get("status") == "active" for r in ov.get("received", []))
    except Exception:
        have = None
    if have is False:
        return {"grant": "key:" + name, "ok": False, "detail": "%s not received yet: %s" % (name, k.get("join") or "ask the owner")}
    if have is None and not live:
        return {"grant": "key:" + name, "ok": False, "detail": "%s: not checked (no LogicPacks identity here yet: %s)" % (name, k.get("join") or "-")}
    if live and k.get("probe"):
        code = ("import os,urllib.request as u\nr=u.Request(%r,headers={'Authorization':'Bearer '+os.environ[%r]})\n"
                "try:\n print(u.urlopen(r,timeout=20).status)\nexcept Exception as e:\n print(getattr(e,'code',0))\n") % (k["probe"]["url"], name)
        p = subprocess.run([sys.executable, "-m", "lp", "run", "--keys", name, "--", sys.executable, "-c", code],
                           capture_output=True, text=True, timeout=90)
        st = (p.stdout or "").strip().splitlines()[-1:] or ["0"]
        ok = st[0] == "200"
        return {"grant": "key:" + name, "ok": ok, "detail": "%s: %s %s -> %s" % (name, k["probe"]["method"], k["probe"]["url"], st[0])}
    return {"grant": "key:" + name, "ok": True, "detail": "%s received, active until %s" % (name, when(k.get("exp")))}


def sentence(v, results):
    g = v.get("grant") or {}
    ra = g.get("repo_access") or {}
    bits = []
    rep = next((r for r in results if r["grant"] == "repo"), None)
    bits.append("%s access to %s%s" % (ra.get("permission_label", "repo"), v["repo"],
                                      "" if rep and rep["ok"] else " (pending: accept the GitHub invite)" if rep and rep.get("pending") else " (not verified)"))
    bits.append("the pack (mocks for keys you do not have)")
    for k in g.get("keys") or []:
        r = next((x for x in results if x["grant"] == "key:" + k["name"]), None)
        bits.append("%s %suntil %s%s" % (k["name"], ("(%s) " % k["endpoints"].split(":")[0]) if k.get("endpoints") else "", when(k.get("exp")),
                                         "" if r and r["ok"] else " (not working yet)"))
    ok = sum(1 for r in results if r["ok"])
    return "You now have %s. Verified %d of %d checks." % ("; ".join(bits), ok, len(results))


def verify(url, accept_invite=False, live=False, confirm=False):
    v, token = fetch_access(url)
    if v.get("status") not in ("active", "superseded"):
        return {"status": v.get("status"), "note": v.get("note"), "results": [], "message": v.get("note") or "This link does not work."}
    g = v.get("grant") or {}
    results = []
    ra = g.get("repo_access") or {}
    results.append(_gh_probe_repo(v["repo"], ra.get("permission_label") or "read", accept_invite))
    pk = g.get("pack") or {}
    if pk.get("private"):   # private repos: logicpacks.io cannot read them; the pack is built on this machine from the clone
        rep = results[0]
        results.append({"grant": "pack", "ok": rep["ok"], "detail": "pack builds on this machine from your clone (%s)" % (
            pk["commands"][0].split("   #")[0] if rep["ok"] else "needs the repo access first")})
    elif pk.get("url"):
        results.append(_probe_pack(pk["url"]))
    for k in g.get("keys") or []:
        results.append(_probe_key(k, live))
    msg = sentence(v, results)
    out = {"status": v["status"], "repo": v["repo"], "version": v["version"], "results": results, "message": msg,
           "diff": g.get("diff") or []}
    if v["status"] == "superseded":
        out["note"] = v.get("note")
    if confirm and v["status"] == "active":
        ack = {"message": msg, "results": results, "at": int(time.time())}
        _no_secrets(ack)
        code, r = _http("POST", "/api/access/confirm", {"token": token, "ok": all(x["ok"] for x in results), "sealed": seal(token, ack)})
        out["confirmed"] = code == 200
    return out


# ------------------------------------------------------------------ CLI
def _print(a, data, text):
    if getattr(a, "json", False):
        sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")
    else:
        sys.stdout.write(text.rstrip() + "\n")
    return 0


def _key_specs(a):
    specs = []
    def nth(lst, i):
        return lst[i] if lst and i < len(lst) else None
    for i, n in enumerate(a.key or []):
        specs.append({"name": n.strip().upper(), "rules": nth(a.rules, i) or None, "until": parse_until(nth(a.until, i) or "7d"),
                      "cap": parse_cap(nth(a.cap, i))})
    return specs


def cmd_invite(a):
    first = a.target
    rest = list(a.rest or [])
    if first in ("accept", "reject", "cancel") and len(rest) == 1 and not a.repo:
        from . import simple
        a.action, a.id = first, rest[0]
        return simple.cmd_invite(a)
    if first in ("accept", "reject", "cancel") and not rest and not a.repo:      # not a GitHub user called 'accept'
        raise LpError("which invite? logicpacks invite %s <id>; `logicpacks invites` lists them with their ids" % first)
    if first == "status":
        res = status(rest[0] if rest else None, a.repo)
        lines = []
        for it in res:
            lines.append("%s on %s%s" % (it["user"], it["repo"], " (offboarded)" if it.get("offboarded") else ""))
            for v in it["versions"]:
                lines.append("  v%s %-10s %s%s" % (v["version"], v["status"], v.get("url") or "", "  (opened)" if v.get("viewed_at") else ""))
            for k in it["acks"]:
                lines.append("  %s confirmed v%s: %s" % (when(k["at"]), k["version"], k.get("message")))
            if not it["acks"]:
                lines.append("  no confirmation from their agent yet")
        return _print(a, res, "\n".join(lines) or "No contributors invited from this machine.")
    if first == "ls":
        res = [{"repo": r["repo"], "user": r["user"], "offboarded": r.get("offboarded"), "versions": len(r.get("versions", []))}
               for r in _state().values()]
        return _print(a, res, "\n".join("%s on %s (%d version(s))%s" % (r["user"], r["repo"], r["versions"], " offboarded" if r["offboarded"] else "") for r in res)
                      or "No contributors invited from this machine.")
    if rest:
        raise LpError("one GitHub user at a time: logicpacks invite <github-user> [--repo o/r]")
    res = invite(first, a.repo, a.permission, a.protect, _key_specs(a), a.message, a.lp_handle, a.link_for, a.dry_run)
    txt = ["Invited %s to %s%s:" % (res["user"], res["repo"], " (dry run)" if res.get("dry_run") else "")]
    txt += ["  - " + s for s in res["steps"]]
    if res.get("diff"):
        txt += ["Changes since the last link:"] + ["  - " + d for d in res["diff"]]
    if res.get("suggestion"):
        txt.append(res["suggestion"])
    if res.get("send"):
        txt.append(res["send"])
    return _print(a, res, "\n".join(txt))


def cmd_offboard(a):
    res = offboard(a.user, a.repo, a.dry_run)
    lines = []
    for it in res:
        lines.append("%s %s from %s:" % ("Would remove" if a.dry_run else "Removed", it["user"], it["repo"]))
        lines += ["  - " + x for x in it["done"]]
    lines.append("Not touched: clones they already made, and anything outside GitHub and LogicPacks.")
    return _print(a, res, "\n".join(lines))


def cmd_access(a):
    if a.action == "redeem":     # an access-gate / founder / Free plan code (the web's "Invite or credits code")
        from . import accesscodes
        v = accesscodes.redeem(a.url)
        x = v.get("redeemed") if isinstance(v.get("redeemed"), dict) else {}
        return _print(a, v, "code used%s" % (": " + ", ".join("%s %s" % (k, x[k]) for k in x) if x else ""))
    if a.action == "show":
        v, _ = fetch_access(a.url)
        return _print(a, v, json.dumps(v, indent=2))
    res = verify(a.url, a.accept_invite, a.live, a.confirm)
    lines = ["%s %s" % ("ok  " if r["ok"] else "FAIL", r["detail"]) for r in res["results"]]
    if res.get("diff"):
        lines = ["Changed in this version:"] + ["  - " + d for d in res["diff"]] + lines
    if res.get("note"):
        lines.append(res["note"])
    lines.append(res["message"])
    if res.get("confirmed"):
        lines.append("Confirmation sent to the owner.")
    elif res.get("status") == "active" and not a.confirm:
        lines.append("Tell the person the line above; when they agree, re-run with --confirm to send it to the owner.")
    return _print(a, res, "\n".join(lines))


def add_parsers(sub):
    x = sub.add_parser("invite", help="add a contributor in one step: GitHub invite (your own gh), the pack, scoped keys, an "
                                      "access link their agent verifies. Also: invite status [user], invite ls, invite accept|reject <id>")
    x.add_argument("target", help="their GitHub username (or: status | ls | accept | reject | cancel)")
    x.add_argument("rest", nargs="*", help=argparse_suppress())
    x.add_argument("--repo", help="owner/name (default: this checkout's GitHub origin)")
    x.add_argument("--permission", default="write", choices=list(PERMS), help="GitHub repo permission (default write)")
    x.add_argument("--protect", action="store_true", help="also protect the default branch: changes only through a reviewed PR")
    x.add_argument("--key", action="append", help="a key NAME from your vault to give them (repeat per key)")
    x.add_argument("--rules", action="append", help="for the matching --key: e.g. 'read-only orders', 'no refunds'")
    x.add_argument("--until", action="append", help="for the matching --key: 7d, friday, 2026-12-31 (default 7d)")
    x.add_argument("--cap", action="append", help="for the matching --key: 5/day (USD) or '200 calls/day'")
    x.add_argument("--message", help="a note for them, shown on the access link")
    x.add_argument("--lp-handle", help="their LogicPacks @handle, if they have one (keys can then be shared to it)")
    x.add_argument("--link-for", default="30d", help="how long the access link works (default 30d, at least as long as the keys)")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_invite)
    x = sub.add_parser("access", help="contributors: read and verify an access link (no account needed); access redeem CODE: an access code")
    x.add_argument("action", choices=["verify", "show", "redeem"])
    x.add_argument("url", metavar="url|code")
    x.add_argument("--accept-invite", action="store_true", help="accept the pending GitHub invitation with your gh")
    x.add_argument("--live", action="store_true", help="also call each key's harmless read probe through the owner's keyd")
    x.add_argument("--confirm", action="store_true", help="send the confirmation to the owner")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_access)


def hook_offboard(sub):
    """One `offboard` command. Called after every other parser exists: if this lp already has `offboard` (LogicPacks @handle or
    ~device, from identity), extend it; a name that matches a contributor invited from this machine goes through invite."""
    x = sub.choices.get("offboard")
    if x is None:
        x = sub.add_parser("offboard", help="remove a contributor everywhere: GitHub collaborator (your own gh), their keys and "
                                            "grants, their access links")
        x.add_argument("user", help="their GitHub username")
        x.add_argument("--dry-run", action="store_true")
        x.add_argument("--json", action="store_true")
        prev = None
    else:
        prev = x.get_default("fn")
        for act in x._actions:
            if act.dest == "user":
                act.help = "a contributor's GitHub username (invited from this machine), or a LogicPacks @handle / ~device"
    if not any("--repo" in act.option_strings for act in x._actions):
        x.add_argument("--repo", help="contributors: only this repo (default: every repo you invited them to from this machine)")
    x.set_defaults(fn=lambda a: cmd_offboard_any(a, prev))


def _contributor_recs(user, repo=None):
    u = (user or "").lstrip("@").lower()
    return [r for r in _state().values() if r["user"].lower() == u and not r.get("offboarded")
            and (not repo or r["repo"].lower() == norm_repo(repo).lower())]


def cmd_offboard_any(a, prev=None):
    if (a.user or "").startswith("~") or (prev and not _contributor_recs(a.user, getattr(a, "repo", None))):
        if prev:
            return prev(a)
    return cmd_offboard(a)


def argparse_suppress():
    import argparse
    return argparse.SUPPRESS


# ------------------------------------------------------------------ MCP (local lp mcp)
def _sh_keys(keys):
    args = []
    for k in keys or []:
        args += ["--key", k["name"]]
        args += ["--rules", k.get("rules") or ""]
        args += ["--until", k.get("until") or "7d"]
        args += ["--cap", k.get("cap") or ""]
    return args


STR = {"type": "string"}
MCP_TOOLS = [
    {"name": "invite_contributor",
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True, "title": "Invite contributor"},
     "description": "Add a contributor to the owner's GitHub repo in ONE step, using the owner's own gh login on this machine "
                    "(LogicPacks never holds a GitHub token or key value): GitHub collaborator invite (read|triage|write; default "
                    "write, suggests branch protection), the repo's pack (no account for them, local mocks), optional per-person "
                    "keys with rules/expiry/caps, and an access link their agent verifies. Ask the owner before calling. Example: "
                    "\"add @sara with read-only orders until Friday, capped at $5/day\" -> github_user=sara, keys=[{name: "
                    "STRIPE_SECRET_KEY, rules: 'read-only orders', until: 'friday', cap: '5/day'}]. Calling again for the same "
                    "person updates their access (new link with a diff; the old link reads superseded).",
     "inputSchema": {"type": "object", "required": ["github_user"], "properties": {
         "github_user": STR, "repo": dict(STR, description="owner/name; default: the git origin of the current folder"),
         "permission": {"type": "string", "enum": ["write", "triage", "read"]},
         "protect": {"type": "boolean", "description": "protect the default branch (reviewed PRs only)"},
         "keys": {"type": "array", "items": {"type": "object", "required": ["name"], "properties": {
             "name": STR, "rules": STR, "until": STR, "cap": STR}}},
         "message": STR, "lp_handle": STR}}},
    {"name": "contributor_status", "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True, "title": "Contributor status"},
     "description": "Invited contributors: access link versions (active/superseded/revoked) and what their agent confirmed.",
     "inputSchema": {"type": "object", "properties": {"github_user": STR, "repo": STR}}},
    {"name": "offboard_contributor",
     "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True, "title": "Offboard contributor"},
     "description": "One revoke for everything: removes the GitHub collaborator (owner's own gh), revokes their keys, rules, caps "
                    "and LogicPacks grants, expires their access links. Ask the owner first.",
     "inputSchema": {"type": "object", "required": ["github_user"], "properties": {"github_user": STR, "repo": STR,
                                                                                      "dry_run": {"type": "boolean"}}}},
    {"name": "verify_access", "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True, "title": "Verify access link"},
     "description": "Contributor side (no account): read an access link, check each grant with a harmless probe, return one "
                    "sentence for the person. confirm=true sends that confirmation to the owner (ask the person first). "
                    "accept_invite=true accepts the pending GitHub invite with their gh.",
     "inputSchema": {"type": "object", "required": ["url"], "properties": {"url": STR, "confirm": {"type": "boolean"},
                                                                            "accept_invite": {"type": "boolean"}, "live": {"type": "boolean"}}}},
]


def mcp_handlers(M):
    def inv(a):
        args = ["invite", a["github_user"].lstrip("@")]
        for k in ("repo", "permission", "message", "lp_handle"):
            if a.get(k):
                args += ["--" + k.replace("_", "-"), str(a[k])]
        if a.get("protect"):
            args.append("--protect")
        return M._json(args + _sh_keys(a.get("keys")))

    def st(a):
        return {"contributors": M._json(["invite", "status"] + ([a["github_user"].lstrip("@")] if a.get("github_user") else []) + (["--repo", a["repo"]] if a.get("repo") else []))}

    def off(a):
        return {"offboarded": M._json(["offboard", a["github_user"].lstrip("@")] + (["--repo", a["repo"]] if a.get("repo") else []) + (["--dry-run"] if a.get("dry_run") else []))}

    def ver(a):
        return M._json(["access", "verify", a["url"]] + [f for f, k in (("--confirm", "confirm"), ("--accept-invite", "accept_invite"), ("--live", "live")) if a.get(k)])
    return {"invite_contributor": inv, "contributor_status": st, "offboard_contributor": off, "verify_access": ver}
