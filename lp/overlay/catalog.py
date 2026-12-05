"""Provider catalogs: which operations an API has (method + path template), their tags and named groups.

Shipped catalogs live in lp/overlay/providers/<id>.json (built from the providers' official OpenAPI specs by
scripts/build_provider_catalog.py; read with pkgutil so they work inside lp.pyz). Imported catalogs (`lp overlay import
openapi`) live in ~/.logicpacks/overlay/providers/<id>.json and win over shipped ones with the same id.

Tags: read | write | money_out | destructive | admin.
"""
import json
import os
import pkgutil
import re

from .. import util
from ..util import LpError

TAGS = ("read", "write", "money_out", "destructive", "admin")
ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
SHIPPED = ("stripe", "openai")

# generic profiles every provider gets (a catalog may override or add its own)
GENERIC_PROFILES = {
    "read-only": {"desc": "only read operations (GET); everything else is refused", "effect": "allow", "tags": ["read"]},
    "no-destructive": {"desc": "deletes, cancels and voids are refused", "effect": "deny", "tags": ["destructive"]},
    "no-money-out": {"desc": "refunds, payouts and transfers are refused", "effect": "deny", "tags": ["money_out"]},
    "no-admin": {"desc": "account, webhook and organisation admin endpoints are refused", "effect": "deny", "tags": ["admin"]},
}


def user_dir(create=False):
    d = os.path.join(os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks"), "overlay", "providers")
    if create:
        os.makedirs(d, exist_ok=True)
    return d


_CACHE = {}


def load(pid):
    """Catalog dict for a provider id, or None."""
    if not pid or not ID_RE.match(pid):
        return None
    p = os.path.join(user_dir(), pid + ".json")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        mt = None
    key = (pid, mt)
    if key in _CACHE:
        return _CACHE[key]
    cat = None
    if mt is not None:
        cat = util.load_json(p)
    if cat is None and pid in SHIPPED:
        try:
            raw = pkgutil.get_data("lp.overlay", "providers/%s.json" % pid)
            cat = json.loads(raw.decode()) if raw else None
        except (OSError, ValueError):
            cat = None
    if cat is not None:
        _compile(cat)
    _CACHE[key] = cat
    return cat


def providers():
    out = []
    seen = set()
    try:
        names = sorted(f[:-5] for f in os.listdir(user_dir()) if f.endswith(".json"))
    except OSError:
        names = []
    for pid in names + list(SHIPPED):
        if pid in seen:
            continue
        seen.add(pid)
        c = load(pid)
        if c:
            out.append({"id": pid, "title": c.get("title"), "hosts": c.get("hosts") or [], "ops": len(c.get("operations") or []),
                        "groups": len(c.get("groups") or {}), "profiles": sorted(profiles(c)),
                        "source": c.get("source") or {}, "imported": pid in names})
    return out


def for_host(host):
    """Catalog id whose hosts include this host (None if no catalog knows it)."""
    host = (host or "").lower()
    for p in providers():
        for h in p["hosts"]:
            h = h.lower()
            if host == h or (h.startswith("*.") and host.endswith(h[1:])):
                return p["id"]
    return None


def profiles(cat):
    out = dict(GENERIC_PROFILES)
    out.update((cat or {}).get("profiles") or {})
    return out


# ------------------------------------------------------------------ matching
def split_template(path):
    segs = [s for s in path.strip("/").split("/") if s]
    return [None if (s.startswith("{") and s.endswith("}")) else s.lower() for s in segs]


def _compile(cat):
    idx = {}
    for o in cat.get("operations") or []:
        segs = split_template(o["path"])
        idx.setdefault((o["method"], len(segs)), []).append((segs, o))
    cat["_idx"] = idx
    by_group = {}
    for o in cat.get("operations") or []:
        for g in o.get("groups") or []:
            by_group.setdefault(g, []).append(o)
    cat["_by_group"] = by_group


def match(cat, method, segs_lower):
    """Best catalog operation for METHOD + normalised lowercase path segments (most literal segments wins)."""
    if not cat:
        return None
    best, score = None, -1
    for tsegs, o in cat["_idx"].get((method, len(segs_lower)), []):
        s = 0
        for t, x in zip(tsegs, segs_lower):
            if t is None:
                if not x:
                    break
            elif t != x:
                break
            else:
                s += 1
        else:
            if s > score:
                best, score = o, s
    return best


def infer_tags(method, path):
    m = method.upper()
    if m in ("GET", "HEAD", "OPTIONS"):
        return ["read"]
    if m == "DELETE":
        return ["destructive"]
    return ["write"]


def ops(cat, group=None, tag=None):
    out = []
    for o in cat.get("operations") or []:
        if group and group not in (o.get("groups") or []):
            continue
        if tag and tag not in (o.get("tags") or []):
            continue
        out.append(o)
    return out


def resolve_target(cat, word):
    """What a rule target word means for this catalog: ('group', g) | ('tag', t) | ('op', id) | ('route', (M, path)) | None."""
    w = (word or "").strip()
    m = re.match(r"^([A-Za-z]+)\s+(/\S*)$", w)
    if m and m.group(1).upper() in METHODS + ("*", "ANY"):
        return "route", (m.group(1).upper(), m.group(2))
    if w.startswith("/"):
        return "route", ("*", w)
    lw = w.lower().replace("-", "_")
    if lw in TAGS:
        return "tag", lw
    groups = (cat or {}).get("groups") or {}
    for cand in (w.lower(), w.lower().replace("-", "_"), w.lower().rstrip("s"), w.lower() + "s"):
        if cand in groups:
            return "group", cand
    for o in (cat or {}).get("operations") or []:
        if o.get("op") == w:
            return "op", w
    return None


# ------------------------------------------------------------------ OpenAPI import (generic)
def _slug(s):
    return re.sub(r"[^a-z0-9_]+", "_", (s or "").lower()).strip("_")[:40]


def yaml_paths(text):
    """Extract {path: {method: {operationId, tags, group}}} and servers from an OpenAPI YAML document without a YAML
    library (stdlib only): reads the `paths:` block by indentation. Good enough for operations, which is all we need."""
    lines = text.splitlines()
    servers = []
    out = {}
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        if ln.startswith("servers:"):
            j = i + 1
            while j < n and (lines[j].startswith(" ") or not lines[j].strip()):
                m = re.match(r"^\s*-\s*url:\s*['\"]?([^'\"\s]+)", lines[j])
                if m:
                    servers.append({"url": m.group(1)})
                j += 1
        if ln.startswith("paths:"):
            j = i + 1
            cur_path = cur_m = None
            in_tags = False
            while j < n:
                l2 = lines[j]
                if l2 and not l2.startswith(" ") and not l2.startswith("#"):
                    break
                ind = len(l2) - len(l2.lstrip(" "))
                s = l2.strip()
                if ind == 2 and s.endswith(":"):
                    cur_path = s[:-1].strip("'\"")
                    out.setdefault(cur_path, {})
                    cur_m = None
                elif ind == 4 and s.endswith(":") and s[:-1].upper() in METHODS and cur_path:
                    cur_m = s[:-1].lower()
                    out[cur_path][cur_m] = {}
                    in_tags = False
                elif cur_m and ind == 6:
                    in_tags = False
                    if s.startswith("operationId:"):
                        out[cur_path][cur_m]["operationId"] = s.split(":", 1)[1].strip().strip("'\"")
                    elif s.startswith("tags:"):
                        rest = s.split(":", 1)[1].strip()
                        if rest.startswith("["):
                            out[cur_path][cur_m]["tags"] = [x.strip().strip("'\"") for x in rest.strip("[]").split(",") if x.strip()]
                        else:
                            in_tags = True
                            out[cur_path][cur_m]["tags"] = []
                elif cur_m and in_tags and ind == 8 and s.startswith("- "):
                    out[cur_path][cur_m]["tags"].append(s[2:].strip().strip("'\""))
                elif cur_m and ind == 8 and s.startswith("group:"):
                    out[cur_path][cur_m]["x-group"] = s.split(":", 1)[1].strip().strip("'\"")
                j += 1
            i = j
            continue
        i += 1
    return {"paths": out, "servers": servers}


def parse_spec_text(text):
    t = text.lstrip()
    if t.startswith("{"):
        return json.loads(text)
    return yaml_paths(text)


def build_from_openapi(spec, pid, hosts=None, title=None, body=None, group_of=None, tags_of=None):
    """Catalog dict from an OpenAPI 2/3 document (dict). Generic tagging: GET=read, POST/PUT/PATCH=write, DELETE=destructive.
    Groups: the spec's tags (slugged) and the first path segment after any version prefix."""
    if not ID_RE.match(pid or ""):
        raise LpError("catalog id must be lowercase letters, digits, - or _ (2-40 chars), e.g. myapi")
    base = ""
    servers = spec.get("servers") or []
    if servers:
        from urllib.parse import urlsplit
        u = urlsplit(servers[0].get("url") or "")
        base = (u.path or "").rstrip("/")
        if not hosts and u.hostname:
            hosts = [u.hostname]
    elif spec.get("basePath"):
        base = spec["basePath"].rstrip("/")
        if not hosts and spec.get("host"):
            hosts = [spec["host"].split(":")[0]]
    operations = []
    seen = set()
    for path, item in sorted((spec.get("paths") or {}).items()):
        path = path.split("?")[0]
        if not isinstance(item, dict):
            continue
        for meth, o in sorted(item.items()):
            M = meth.upper()
            if M not in METHODS or not isinstance(o, dict):
                continue
            full = base + ("/" + path.lstrip("/") if path else "")
            key = (M, full)
            if key in seen:
                continue
            seen.add(key)
            tags = (tags_of or infer_tags)(M, full)
            segs = [s for s in full.strip("/").split("/") if s]
            lit = [s for s in segs if not s.startswith("{") and not re.match(r"^v\d+(beta\d*|alpha\d*)?$", s)]
            groups = []
            if group_of:
                groups = group_of(M, full, o)
            else:
                if lit:
                    groups.append(_slug(lit[0]))
                for t in o.get("tags") or []:
                    if _slug(t) and _slug(t) not in groups:
                        groups.append(_slug(t))
            op = o.get("operationId") or ("%s %s" % (M, full))
            operations.append({"op": op, "method": M, "path": full, "tags": tags, "groups": groups})
    groups = {}
    for o in operations:
        for g in o["groups"]:
            groups.setdefault(g, {"desc": "", "ops": []})["ops"].append(o["op"])
    return {"v": 1, "id": pid, "title": title or (spec.get("info") or {}).get("title") or pid, "hosts": hosts or [],
            "auth": {"style": "bearer"}, "body": body or "json", "operations": operations, "groups": groups, "profiles": {}}


def save_user_catalog(cat):
    p = os.path.join(user_dir(create=True), cat["id"] + ".json")
    clean = {k: v for k, v in cat.items() if not k.startswith("_")}
    util.save_json(p, clean)
    _CACHE.clear()
    return p
