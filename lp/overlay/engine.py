"""Overlay rule evaluation. Pure functions: no I/O, no clock reads except the `now` argument.

Request normalisation (before any rule is looked at):
  - X-HTTP-Method-Override / X-Method-Override / X-HTTP-Method headers and a `_method` parameter are refused (400)
  - the path is percent-decoded ONCE; anything still percent-encoded after that (double encoding) is refused
  - backslashes become /, empty segments (//) collapse, ;params are cut from every segment, . and .. are resolved
    (.. above the root is refused), the trailing / is dropped, control characters are refused
  - matching is case-insensitive; the CANONICAL path (re-encoded) is what keyd sends upstream, so what was checked is
    exactly what the provider receives
Parameters: query + body (form or JSON; JSON flattened to dotted names) merged; names compared case-insensitively.

Rules (first match semantics):
  1. the first applicable DENY rule that matches -> deny (403, rule name)
  2. if any ALLOW rule applies to this caller, the caller is in allow-list mode: a matching allow -> allowed,
     otherwise deny naming the allow rule(s)
  3. otherwise the policy default (allow unless set to deny)
  4. QUOTA rules (calls_per_day, money_out_max) are checked for allowed calls -> 429 naming the quota rule
A deny rule whose numeric condition cannot be checked (amount missing: Stripe then refunds the FULL charge; or not a
number) matches: the safe answer. An allow rule needs every value present and passing.
"""
import json
import re
import urllib.parse

from . import catalog

OVERRIDE_HEADERS = ("x-http-method-override", "x-method-override", "x-http-method")
NUMERIC = ("gt", "gte", "lt", "lte")
OPS = NUMERIC + ("eq", "ne", "in", "nin", "regex", "exists")
ENC = re.compile(r"%[0-9a-fA-F]{2}")
CTRL = re.compile(r"[\x00-\x1f\x7f]")


class Refused(Exception):
    """A request that cannot be judged safely (400)."""

    def __init__(self, rule, message):
        super().__init__(message)
        self.rule, self.message = rule, message


# ------------------------------------------------------------------ normalisation
def normalise_path(raw):
    """-> (canonical_path, lowercase segments). Raises Refused."""
    p = raw.split("#", 1)[0]
    if CTRL.search(p):
        raise Refused("bad-path", "control characters in the path")
    dec = urllib.parse.unquote(p, errors="strict")
    if ENC.search(dec):
        raise Refused("double-encoding", "the path is percent-encoded twice; send it encoded once")
    if CTRL.search(dec):
        raise Refused("bad-path", "control characters in the path")
    dec = dec.replace("\\", "/")
    out = []
    for seg in dec.split("/"):
        seg = seg.split(";", 1)[0]
        if seg in ("", "."):
            continue
        if seg == "..":
            if not out:
                raise Refused("bad-path", "the path climbs above the root (..)")
            out.pop()
            continue
        out.append(seg)
    canon = "/" + "/".join(urllib.parse.quote(s, safe="-._~:@!$&'()*+,=") for s in out)
    return canon, [s.lower() for s in out]


def _flatten(obj, prefix, out, depth=0):
    if depth > 20:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(v, "%s.%s" % (prefix, k) if prefix else str(k), out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _flatten(v, prefix, out, depth + 1)
    else:
        if obj is None:
            v = ""
        elif isinstance(obj, bool):
            v = "true" if obj else "false"
        else:
            v = str(obj)
        out.setdefault(prefix.lower(), []).append(v)


def _form_name(k):
    # Stripe style metadata[order][id] -> metadata.order.id ; expand[] -> expand
    k = k.replace("[]", "")
    return re.sub(r"\[([^\]]*)\]", r".\1", k).lower()


def parse_params(query, headers, body):
    """query + body -> {lowercase name: [values]}. Raises Refused on an unreadable JSON body."""
    out = {}
    for k, v in urllib.parse.parse_qsl(query or "", keep_blank_values=True):
        out.setdefault(_form_name(k), []).append(v)
    if body:
        ct = ""
        for k, v in headers:
            if k.lower() == "content-type":
                ct = v.lower()
        text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
        if "json" in ct:
            try:
                _flatten(json.loads(text), "", out)
            except ValueError:
                raise Refused("bad-body", "the JSON body cannot be read")
        elif "multipart/" in ct:
            for m in re.finditer(r'name="([^"]+)"', text[:200000]):
                out.setdefault(_form_name(m.group(1)), []).append("")
        else:
            t = text.lstrip()
            parsed = False
            if t.startswith(("{", "[")):
                try:
                    _flatten(json.loads(text), "", out)
                    parsed = True
                except ValueError:
                    pass
            if not parsed:
                for k, v in urllib.parse.parse_qsl(text, keep_blank_values=True):
                    out.setdefault(_form_name(k), []).append(v)
    return out


class Req:
    def __init__(self, method, target, headers=(), body=b"", host=""):
        self.method = (method or "GET").upper()
        self.target = target or "/"
        self.headers = list(headers or [])
        self.body = body or b""
        self.host = (host or "").lower()


class Norm:
    """A normalised request."""

    def __init__(self, req):
        for k, _ in req.headers:
            if k.lower() in OVERRIDE_HEADERS:
                raise Refused("no-method-override", "method override headers (%s) are not accepted; use the real method" % k)
        if not re.match(r"^[A-Z]{3,10}$", req.method):
            raise Refused("bad-method", "unknown method")
        path, _, query = req.target.partition("?")
        self.method = req.method
        self.path, self.segs = normalise_path(path)
        self.query = query
        self.params = parse_params(query, req.headers, req.body)
        if "_method" in self.params:
            raise Refused("no-method-override", "a _method parameter is not accepted; use the real method")
        self.host = req.host
        self.req_bytes = len(req.body or b"")

    def target(self):
        return self.path + ("?" + self.query if self.query else "")


# ------------------------------------------------------------------ matching
def who_matches(rule_who, who):
    rw = (rule_who or "*").lower()
    return rw == "*" or rw == (who or "").lower()


def path_matches(pattern, segs):
    """pattern: a template (/v1/customers/{id}) or glob (* = one segment, ** = any number)."""
    pat = [s for s in pattern.strip("/").split("/") if s]
    return _glob(pat, segs)


def _glob(pat, segs):
    if not pat:
        return not segs
    p = pat[0]
    if p == "**":
        return any(_glob(pat[1:], segs[i:]) for i in range(len(segs) + 1))
    if not segs:
        return False
    s = segs[0]
    if p.startswith("{") and p.endswith("}"):
        ok = bool(s)
    elif "*" in p:
        import fnmatch
        ok = fnmatch.fnmatchcase(s, p.lower())
    else:
        ok = p.lower() == s
    return ok and _glob(pat[1:], segs[1:])


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def value_ok(cond, values, effect):
    """Does this parameter condition hold? `values` is a list (empty = missing)."""
    if "exists" in cond:
        return bool(values) == bool(cond["exists"])
    if not values:
        # missing: deny rules fail closed for comparisons that cannot be checked; allow rules never pass
        return effect == "deny" and any(k in cond for k in NUMERIC + ("ne", "nin"))
    results = []
    for v in values:
        ok = True
        for k, want in cond.items():
            if k in NUMERIC:
                n = _num(v)
                if n is None:
                    ok = effect == "deny"
                    if not ok:
                        break
                    continue
                w = float(want)
                ok = {"gt": n > w, "gte": n >= w, "lt": n < w, "lte": n <= w}[k]
            elif k == "eq":
                ok = v.lower() == str(want).lower()
            elif k == "ne":
                ok = v.lower() != str(want).lower()
            elif k == "in":
                ok = v.lower() in [str(x).lower() for x in want]
            elif k == "nin":
                ok = v.lower() not in [str(x).lower() for x in want]
            elif k == "regex":
                ok = re.search(want, v) is not None
            if not ok:
                break
        results.append(ok)
    # deny: any value matching is enough; allow: every value must pass
    return any(results) if effect == "deny" else all(results)


def rule_matches(rule, n, op, tags, groups):
    meths = [m.upper() for m in rule.get("methods") or []]
    if meths and "*" not in meths and n.method not in meths:
        return False
    if rule.get("path") and not path_matches(rule["path"], n.segs):
        return False
    if rule.get("ops") and (not op or op.get("op") not in rule["ops"]):
        return False
    if rule.get("groups") and not set(rule["groups"]) & set(groups):
        return False
    if rule.get("tags") and not set(rule["tags"]) & set(tags):
        return False
    for name, cond in (rule.get("params") or {}).items():
        if not value_ok(cond, n.params.get(name.lower(), []), rule.get("effect")):
            return False
    return True


def describe(n, op):
    if op:
        return op["path"]
    out = []
    for s in n.path.strip("/").split("/"):
        if not s:
            continue
        out.append("{id}" if (re.search(r"\d", s) and len(s) > 3) or len(s) > 24 else s)
    return "/" + "/".join(out)


def classify(cat, n):
    op = catalog.match(cat, n.method, n.segs) if cat else None
    tags = list(op.get("tags") or []) if op else catalog.infer_tags(n.method, n.path)
    groups = list(op.get("groups") or []) if op else []
    return op, tags, groups


def evaluate(policy, cat, who, req, now, usage=None):
    """-> decision dict {decision: allow|deny|refused|quota, status, rule, message, op, path_tpl, groups, tags, params,
    canonical, money}. `usage` (quota counters for this key+who+day) is read, not changed: see Quota.reserve."""
    d = {"decision": "allow", "status": 200, "rule": None, "message": None, "op": None, "path_tpl": None, "groups": [],
         "tags": [], "params": [], "canonical": None, "money": 0}
    try:
        n = Norm(req)
    except Refused as e:
        d.update(decision="refused", status=400, rule=e.rule, message=e.message)
        return d
    except UnicodeDecodeError:
        d.update(decision="refused", status=400, rule="bad-path", message="the path is not valid UTF-8 once decoded")
        return d
    op, tags, groups = classify(cat, n)
    d.update(op=op and op.get("op"), path_tpl=describe(n, op), groups=groups, tags=tags, params=sorted(n.params),
             canonical=n.target())
    if op and "money_out" in tags:
        amt = n.params.get((op.get("amount_param") or "amount").lower()) or []
        nums = [_num(x) for x in amt]
        d["money"] = None if not nums or any(x is None for x in nums) else sum(nums)
    rules = [r for r in (policy or {}).get("rules") or []
             if who_matches(r.get("who"), who) and not (r.get("expires") and r["expires"] <= now)]
    for r in rules:
        if r.get("effect") == "deny" and rule_matches(r, n, op, tags, groups):
            d.update(decision="deny", status=403, rule=r["name"],
                     message="%s %s is blocked for %s by rule %s" % (n.method, d["path_tpl"], who or "you", r["name"]))
            return d
    allows = [r for r in rules if r.get("effect") == "allow"]
    if allows:
        for r in allows:
            if rule_matches(r, n, op, tags, groups):
                d["rule"] = r["name"]
                break
        else:
            names = ",".join(dict.fromkeys(r["name"] for r in allows))
            d.update(decision="deny", status=403, rule=names,
                     message="%s %s is not in the allow-list for %s (%s)" % (n.method, d["path_tpl"], who or "you", names))
            return d
    elif (policy or {}).get("default") == "deny":
        d.update(decision="deny", status=403, rule="default-deny",
                 message="%s %s: this key's policy refuses everything not allowed by a rule" % (n.method, d["path_tpl"]))
        return d
    for r in rules:
        if r.get("effect") != "quota":
            continue
        q = r.get("quota") or {}
        u = usage or {}
        if q.get("calls_per_day") is not None and u.get("calls", 0) + 1 > int(q["calls_per_day"]):
            d.update(decision="quota", status=429, rule=r["name"],
                     message="quota %s: %d calls/day for %s reached" % (r["name"], int(q["calls_per_day"]), who or "you"))
            return d
        if q.get("money_out_max") is not None and "money_out" in tags:
            if d["money"] is None:
                d.update(decision="quota", status=403, rule=r["name"],
                         message="quota %s: a money-out call needs an explicit amount (max %s/day)" % (r["name"], q["money_out_max"]))
                return d
            if u.get("money", 0) + d["money"] > float(q["money_out_max"]):
                d.update(decision="quota", status=403, rule=r["name"],
                         message="quota %s: money out today would be %s, over the %s/day limit for %s"
                                 % (r["name"], _fmt(u.get("money", 0) + d["money"]), _fmt(q["money_out_max"]), who or "you"))
                return d
    return d


def _fmt(x):
    x = float(x)
    return str(int(x)) if x == int(x) else str(x)


def denial_body(d, who=None, owner=None):
    """Provider-shaped error JSON (Stripe and OpenAI both use {"error": {...}})."""
    msg = "LogicPacks overlay: %s" % d["message"]
    if owner:
        msg += " (owner @%s)" % owner
    return json.dumps({"error": {"type": "logicpacks_overlay_denied", "code": "overlay_" + d["decision"], "rule": d["rule"],
                                 "message": msg}}).encode()


def denial_response(d, owner=None):
    status = d["status"]
    reason = {400: "Bad Request", 403: "Forbidden", 429: "Too Many Requests"}.get(status, "Forbidden")
    headers = [("Content-Type", "application/json"), ("X-LogicPacks-Rule", d["rule"] or "")]
    return status, reason, headers, denial_body(d, owner=owner)


# ------------------------------------------------------------------ where-clause parsing (CLI and explain)
WHERE = re.compile(r"^\s*([A-Za-z0-9_.\[\]-]+)\s*(>=|<=|!=|=|==|>|<|~|\s+not\s+in\s+|\s+in\s+)\s*(.+?)\s*$", re.I)


def parse_where(text):
    """'amount>5000' | 'model in [gpt-4o-mini, gpt-4o]' | 'currency=usd' | 'x~^abc' -> {name: cond}."""
    out = {}
    for part in re.split(r"\s+and\s+|\s*&&\s*", text.strip(), flags=re.I):
        if not part.strip():
            continue
        m = WHERE.match(part)
        if not m:
            raise ValueError("cannot read condition %r (use amount>5000, model in [a, b], currency=usd)" % part)
        name, op, val = m.group(1), m.group(2).strip().lower(), m.group(3).strip()
        name = _form_name(name)
        cond = out.setdefault(name, {})
        if op in ("in", "not in"):
            items = [x.strip().strip("'\"") for x in val.strip("[]()").split(",") if x.strip()]
            cond["nin" if op == "not in" else "in"] = items
        elif op in (">", ">=", "<", "<="):
            if _num(val) is None:
                raise ValueError("%s needs a number" % part)
            cond[{">": "gt", ">=": "gte", "<": "lt", "<=": "lte"}[op]] = float(val) if "." in val else int(val)
        elif op in ("=", "=="):
            cond["eq"] = val.strip("'\"")
        elif op == "!=":
            cond["ne"] = val.strip("'\"")
        elif op == "~":
            re.compile(val)
            cond["regex"] = val
    return out


def where_text(params):
    parts = []
    for name, cond in sorted((params or {}).items()):
        for k, v in cond.items():
            sym = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "=", "ne": "!=", "regex": "~"}.get(k)
            if sym:
                parts.append("%s%s%s" % (name, sym, v))
            elif k in ("in", "nin"):
                parts.append("%s %s [%s]" % (name, "in" if k == "in" else "not in", ", ".join(map(str, v))))
            elif k == "exists":
                parts.append("%s %s" % (name, "present" if v else "absent"))
    return " and ".join(parts)
