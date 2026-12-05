"""Spend and quota caps per key and per caller, enforced wherever the key is injected: the owner's keyd (self and relay),
an own key host (`lp keys host`) and the LogicPacks managed host all run this same module.

Files (in the LP_HOME of the machine that injects the key):
  caps/<KEY>.json    {v, key, rules: [Rule], price_per_call, notify, updated, sig}   signed by the OWNER's identity key
  caps/usage.json    counters {key: {who: {"d:YYYY-MM-DD": {n, usd}, "m:YYYY-MM": {n, usd}}}} (UTC periods)
  caps/events.jsonl  one line per cap hit (key, who, rule, period, limit, used): the owner is notified once per rule/period

Rule = {id, who, period: day|month, requests: int|None, usd: float|None, created, created_by}
  who: "@handle" (that guest), "self" (the owner's own runs), "*" (each caller separately), "total" (all callers together)

Order of a call:  check()  ->  reserve (request counted, fixed per-call price added)  ->  upstream  ->  settle() with the
real cost read from the response (OpenAI / Anthropic token usage, JSON or SSE), or release() when the call never went out.
Requests are a hard stop (counted under a lock before the call). Dollars are estimates from caps_pricing.json: a call is
refused when spent + its known minimum cost would pass the budget; the one call that crosses the line by its OUTPUT tokens
completes, and every later call is refused.

A signature that does not verify refuses every call with the key (rule caps-signature): a hand-edited file never loosens.
"""
import calendar
import fnmatch
import json
import os
import pkgutil
import re
import threading
import time
import urllib.parse

from . import util
from .util import LpError

PERIODS = ("day", "month")
WHO_RE = re.compile(r"^(\*|self|total|@[a-z][a-z0-9_]{2,29}|~[a-z0-9]{4,40})$")
_LOCK = threading.RLock()
_PRICING = {}
_NOTIFIED = set()


# ------------------------------------------------------------------ files
def cdir():
    d = os.path.join(util.home(), "caps")
    os.makedirs(d, exist_ok=True)
    return d


def cpath(key):
    return os.path.join(cdir(), "%s.json" % key)


def norm_who(who):
    w = (who or "*").strip().lower()
    if w in ("*", "each", "everyone", "any", "anyone"):
        return "*"
    if w in ("all", "total", "together", "combined"):
        return "total"
    if w in ("self", "me", "owner", "mine"):
        return "self"
    if not w.startswith(("@", "~")):
        w = "@" + w
    if not WHO_RE.match(w):
        raise LpError("who must be @handle, self, * (each caller) or total (got %r)" % who)
    return w


def canon(doc):
    return json.dumps({k: v for k, v in doc.items() if k != "sig"}, sort_keys=True, separators=(",", ":")).encode()


def sign(doc, sk=None):
    from . import client, ed25519
    if sk is None:
        _, sk, _ = client.identity(create=True)
    doc["sig"] = client.b64e(ed25519.sign(sk, canon(doc)))
    return doc


def verify(doc, pub):
    from . import client, ed25519
    if not doc or not doc.get("sig") or not pub:
        return False
    for p in (pub if isinstance(pub, list) else [pub]):
        try:
            if ed25519.verify(p, canon(doc), client.b64d(doc["sig"])):
                return True
        except Exception:
            pass
    return False


def load(key):
    return util.load_json(cpath(key))


def all_caps():
    out = {}
    for f in sorted(os.listdir(cdir())):
        if f.endswith(".json") and f != "usage.json":
            d = util.load_json(os.path.join(cdir(), f))
            if d and d.get("key"):
                out[d["key"]] = d
    return out


def owner_pub():
    """Public key the cap files must be signed with: the owner's. On a key host that is the pinned owner key."""
    from . import keyhost
    pub = keyhost.pinned_owner_pub()
    if pub is not None:
        return pub
    from . import client
    try:
        return client.identity()[2]
    except Exception:
        return None


def new_doc(key):
    return {"v": 1, "key": key, "rules": [], "price_per_call": None, "notify": None, "updated": util.now()}


def save(doc, sk=None):
    doc["updated"] = util.now()
    sign(doc, sk)
    util.save_json(cpath(doc["key"]), doc)
    return doc


def set_rule(key, who="*", period="day", requests=None, usd=None, created_by="user", sk=None):
    if period not in PERIODS:
        raise LpError("period must be day or month")
    if requests is None and usd is None:
        raise LpError("give a request limit and/or a $ budget (e.g. --usd 5 or --requests 200)")
    if requests is not None and int(requests) < 0 or usd is not None and float(usd) < 0:
        raise LpError("limits cannot be negative")
    who = norm_who(who)
    doc = load(key) or new_doc(key)
    rid = "cap.%s.%s" % (who.strip("@~").replace("*", "each") or "each", period)
    rules = [r for r in doc.get("rules", []) if r.get("id") != rid]
    old = next((r for r in doc.get("rules", []) if r.get("id") == rid), {})
    rules.append({"id": rid, "who": who, "period": period,
                  "requests": int(requests) if requests is not None else old.get("requests"),
                  "usd": round(float(usd), 4) if usd is not None else old.get("usd"),
                  "created": util.now(), "created_by": created_by})
    doc["rules"] = sorted(rules, key=lambda r: r["id"])
    return save(doc, sk)


def remove_rule(key, who=None, period=None, sk=None):
    doc = load(key)
    if not doc:
        return None, 0
    who = norm_who(who) if who else None
    keep, gone = [], 0
    for r in doc.get("rules", []):
        if (who is None or r["who"] == who) and (period is None or r["period"] == period):
            gone += 1
        else:
            keep.append(r)
    doc["rules"] = keep
    return save(doc, sk), gone


def set_options(key, price_per_call=None, notify=None, sk=None):
    doc = load(key) or new_doc(key)
    if price_per_call is not None:
        doc["price_per_call"] = None if float(price_per_call) <= 0 else round(float(price_per_call), 6)
    if notify is not None:
        doc["notify"] = notify or None
    return save(doc, sk)


# ------------------------------------------------------------------ periods
def period_keys(now=None):
    t = time.gmtime(now if now is not None else time.time())
    return {"day": "d:%04d-%02d-%02d" % (t.tm_year, t.tm_mon, t.tm_mday), "month": "m:%04d-%02d" % (t.tm_year, t.tm_mon)}


def resets_at(period, now=None):
    t = time.gmtime(now if now is not None else time.time())
    if period == "day":
        start = calendar.timegm((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0))
        return start + 86400
    y, m = (t.tm_year + 1, 1) if t.tm_mon == 12 else (t.tm_year, t.tm_mon + 1)
    return calendar.timegm((y, m, 1, 0, 0, 0))


class Usage:
    """Counters on disk (caps/usage.json), written on every change so a restart never forgets spend."""

    def __init__(self):
        self.file = os.path.join(cdir(), "usage.json")
        self.data = util.load_json(self.file, {}) or {}

    def get(self, key, who, pk):
        return dict((self.data.get(key) or {}).get(who, {}).get(pk) or {"n": 0, "usd": 0.0})

    def add(self, key, who, pks, n=0, usd=0.0):
        k = self.data.setdefault(key, {}).setdefault(who, {})
        for pk in pks:
            c = k.setdefault(pk, {"n": 0, "usd": 0.0})
            c["n"] = max(0, c["n"] + n)
            c["usd"] = round(max(0.0, c["usd"] + usd), 6)

    def prune(self, now=None):
        now = now or time.time()
        old_day = time.strftime("d:%Y-%m-%d", time.gmtime(now - 40 * 86400))
        old_month = time.strftime("m:%Y-%m", time.gmtime(now - 400 * 86400))
        for key in self.data.values():
            for who in key.values():
                for pk in list(who):
                    if (pk.startswith("d:") and pk < old_day) or (pk.startswith("m:") and pk < old_month):
                        del who[pk]

    def save(self):
        day = period_keys()["day"]
        if getattr(self, "_pruned", None) != day:
            self._pruned = day
            self.prune()
        util.save_json(self.file, self.data)


_USAGE = {"obj": None, "home": None}


def usage():
    h = os.path.realpath(util.home())
    if _USAGE["obj"] is None or _USAGE["home"] != h:
        _USAGE["obj"], _USAGE["home"] = Usage(), h
    return _USAGE["obj"]


# ------------------------------------------------------------------ pricing
def pricing():
    if not _PRICING:
        raw = pkgutil.get_data("lp", "caps_pricing.json")
        _PRICING.update(json.loads(raw.decode()))
        extra = os.environ.get("LP_CAPS_PRICING")      # your own gateway or local LLM priced like a provider (JSON, same shape)
        if extra:
            try:
                x = json.load(open(extra))
                _PRICING["llm"].update(x.get("llm") or {})
                _PRICING["per_call"] = list(x.get("per_call") or []) + _PRICING["per_call"]
            except (OSError, ValueError) as e:
                util.log("LP_CAPS_PRICING ignored: %s" % type(e).__name__)
    return _PRICING


def _host_entry(host):
    host = (host or "").lower().split(":")[0]
    llm = pricing().get("llm", {})
    if host in llm:
        return llm[host]
    for h, e in llm.items():
        if host.endswith("." + h):
            return e
    return None


def model_price(host, model):
    e = _host_entry(host)
    if not e:
        return None
    models = e.get("models") or {}
    m = (model or "").lower()
    if m in models:
        return models[m]
    best = None
    for name in models:
        if m.startswith(name) and (best is None or len(name) > len(best)):
            best = name
    return models[best] if best else e.get("default")


def _json(body):
    try:
        d = json.loads((body or b"").decode("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _form_or_json(body, headers):
    ct = ""
    for k, v in headers or []:
        if k.lower() == "content-type":
            ct = v.lower()
    if "json" in ct:
        return _json(body)
    try:
        return {k: v[-1] for k, v in urllib.parse.parse_qs((body or b"").decode("utf-8", "replace")).items()}
    except Exception:
        return {}


def _path_only(target):
    return urllib.parse.urlsplit(target).path or "/"


def per_call_usd(doc, method, host, target, headers, body):
    """Known cost of a call before it is sent: the owner's own price_per_call, else the per-call table."""
    if doc and doc.get("price_per_call"):
        return float(doc["price_per_call"]), "owner price per call"
    host = (host or "").lower().split(":")[0]
    path = _path_only(target)
    for r in pricing().get("per_call", []):
        if r["host"] != host or r.get("method", "POST") != (method or "").upper() or not fnmatch.fnmatch(path, r["path"]):
            continue
        if r.get("pct_of"):
            p = _form_or_json(body, headers)
            try:
                amount = float(p.get(r["pct_of"])) / float(r.get("minor_units") or 1)
            except (TypeError, ValueError):
                amount = 0.0
            return round(amount * float(r["pct"]) / 100.0 + float(r.get("fixed") or 0), 6), r.get("what")
        return float(r["usd"]), r.get("what")
    return 0.0, None


def _text_len(x):
    if isinstance(x, str):
        return len(x)
    if isinstance(x, list):
        return sum(_text_len(i) for i in x)
    if isinstance(x, dict):
        return sum(_text_len(v) for k, v in x.items() if k not in ("image_url", "source", "data"))
    return 0


def llm_input_estimate(method, host, target, body):
    """Minimum cost of an LLM call known before sending it: its input tokens (chars/4) at the model's input price."""
    if (method or "").upper() != "POST" or not _host_entry(host):
        return 0.0, None
    d = _json(body)
    if not d:
        return 0.0, None
    model = d.get("model")
    price = model_price(host, model)
    if not price:
        return 0.0, model
    chars = _text_len(d.get("messages")) + _text_len(d.get("system")) + _text_len(d.get("input")) + _text_len(d.get("prompt"))
    return round(chars / 4.0 * float(price["in"]) / 1e6, 6), model


def usage_cost(host, usage_obj, model):
    """$ for one usage object from an OpenAI- or Anthropic-shaped response."""
    if not isinstance(usage_obj, dict):
        return 0.0
    price = model_price(host, model)
    if not price:
        return 0.0
    pin, pout = float(price["in"]), float(price["out"])
    pcr = float(price.get("cache_read", pin * 0.1))
    pcw = float(price.get("cache_write", pin * 1.25))
    if "prompt_tokens" in usage_obj or "completion_tokens" in usage_obj:     # OpenAI chat / completions / embeddings
        cached = int(((usage_obj.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
        tin = int(usage_obj.get("prompt_tokens") or 0) - cached
        tout = int(usage_obj.get("completion_tokens") or 0)
        return (tin * pin + cached * pcr + tout * pout) / 1e6
    tin = int(usage_obj.get("input_tokens") or 0)                            # Anthropic, OpenAI Responses API
    tout = int(usage_obj.get("output_tokens") or 0)
    cr = int(usage_obj.get("cache_read_input_tokens") or 0)
    cw = int(usage_obj.get("cache_creation_input_tokens") or 0)
    if "input_tokens_details" in usage_obj:                                  # OpenAI Responses: cached is inside input
        cr = int((usage_obj.get("input_tokens_details") or {}).get("cached_tokens") or 0)
        tin -= cr
    return (tin * pin + tout * pout + cr * pcr + cw * pcw) / 1e6


class Meter:
    """Reads token usage from a response body (whole JSON, or SSE chunks as they pass) and prices it."""

    def __init__(self, host, model=None):
        self.host, self.model = host, model
        self.buf = b""
        self.anth_in = None
        self.anth_out = None
        self.oa_usage = None
        self.out_chars = 0
        self.whole = b""

    def feed(self, chunk):
        if not _host_entry(self.host) or not chunk:
            return
        if len(self.whole) < 4 * 1024 * 1024:
            self.whole += chunk
        self.buf += chunk
        while b"\n" in self.buf:
            line, _, self.buf = self.buf.partition(b"\n")
            self._line(line.strip())

    def _line(self, line):
        if not line.startswith(b"data:"):
            return
        d = _json(line[5:].strip())
        if not d:
            return
        self.model = self.model or d.get("model") or (d.get("message") or {}).get("model") or (d.get("response") or {}).get("model")
        t = d.get("type")
        if t == "message_start":
            u = (d.get("message") or {}).get("usage") or {}
            self.anth_in = u
        elif t == "message_delta" and d.get("usage"):
            self.anth_out = d["usage"]
        elif t == "response.completed":
            self.oa_usage = (d.get("response") or {}).get("usage")
        elif d.get("usage"):
            self.oa_usage = d["usage"]
        for ch in d.get("choices") or []:
            self.out_chars += _text_len((ch.get("delta") or {}).get("content"))
        if t == "content_block_delta":
            self.out_chars += _text_len((d.get("delta") or {}).get("text"))

    def cost(self):
        if not _host_entry(self.host):
            return 0.0
        if self.anth_in is not None or self.anth_out is not None:
            u = dict(self.anth_in or {})
            if self.anth_out:
                u["output_tokens"] = self.anth_out.get("output_tokens", u.get("output_tokens", 0))
            return usage_cost(self.host, u, self.model)
        if self.oa_usage:
            return usage_cost(self.host, self.oa_usage, self.model)
        d = _json(self.whole)
        if d.get("usage"):
            return usage_cost(self.host, d["usage"], self.model or d.get("model"))
        if self.out_chars:      # a stream without a usage event: price the text we saw (output only, an underestimate)
            price = model_price(self.host, self.model)
            return self.out_chars / 4.0 * float(price["out"]) / 1e6 if price else 0.0
        return 0.0


# ------------------------------------------------------------------ the gate
def applicable(doc, who):
    """Rules that count this call: (rule, counter-who) pairs."""
    out = []
    for r in (doc or {}).get("rules") or []:
        rw = r.get("who")
        if rw == "total":
            out.append((r, "total"))
        elif rw == "*" and who != "self":
            out.append((r, who))
        elif rw == who:
            out.append((r, who))
    return out


def check(key, who, method, host, target, headers, body, now=None, owner=None):
    """Before the call. Returns a Ticket (allowed, already counted) or a Denial. Returns None when the key has no caps."""
    doc = load(key)
    if doc is None:
        return None
    if not verify(doc, owner_pub()):
        return Denial(key, who, {"id": "caps-signature", "period": "day"}, "signature", 0, 0, now,
                      message="the cap file for %s does not verify on the machine that holds the key; nothing is sent" % key,
                      owner=owner)
    now = now if now is not None else time.time()
    pks = period_keys(now)
    fixed, what = per_call_usd(doc, method, host, target, headers, body)
    est_in, model = llm_input_estimate(method, host, target, body)
    pre = fixed + est_in
    rules = applicable(doc, who)
    with _LOCK:
        u = usage()
        for r, cw in rules:
            c = u.get(key, cw, pks[r["period"]])
            if r.get("requests") is not None and c["n"] + 1 > int(r["requests"]):
                return Denial(key, who, r, "requests", c["n"], r["requests"], now, owner=owner)
            if r.get("usd") is not None and (c["usd"] >= float(r["usd"]) or c["usd"] + pre > float(r["usd"])):
                return Denial(key, who, r, "usd", c["usd"], r["usd"], now, owner=owner, this_call=pre)
        counters = sorted({cw for _, cw in rules} | {who})
        for cw in counters:
            u.add(key, cw, list(pks.values()), n=1, usd=fixed)
        u.save()
    return Ticket(key, counters, list(pks.values()), fixed, host, model)


class Ticket:
    allowed = True

    def __init__(self, key, counters, pks, reserved, host, model):
        self.key, self.counters, self.pks, self.reserved = key, counters, pks, reserved
        self.meter = Meter(host, model)
        self.done = False

    def settle(self, status=None):
        """After the response: add the real LLM cost; give the fixed price back when the provider refused the call."""
        if self.done:
            return 0.0
        self.done = True
        extra = self.meter.cost()
        refund = -self.reserved if (status is not None and not (200 <= int(status) < 300)) else 0.0
        if extra or refund:
            with _LOCK:
                u = usage()
                for cw in self.counters:
                    u.add(self.key, cw, self.pks, usd=extra + refund)
                u.save()
        return extra + self.reserved + refund

    def release(self):
        """The call never left (upstream error before sending, or another rule refused it): undo the count."""
        if self.done:
            return
        self.done = True
        with _LOCK:
            u = usage()
            for cw in self.counters:
                u.add(self.key, cw, self.pks, n=-1, usd=-self.reserved)
            u.save()


class Denial:
    allowed = False

    def __init__(self, key, who, rule, kind, used, limit, now, message=None, owner=None, this_call=0.0):
        self.key, self.who, self.rule, self.kind = key, who, rule, kind
        self.used, self.limit, self.owner = used, limit, owner
        self.period = rule.get("period", "day")
        self.resets = resets_at(self.period, now)
        who_txt = "you" if who == "self" else who
        if message is None:
            if kind == "requests":
                message = "cap %s reached: %d of %d requests this %s used by %s with %s" % (
                    rule["id"], int(used), int(limit), self.period, who_txt, key)
            else:
                message = "cap %s reached: about $%.4f of the $%.2f %sly budget used by %s with %s%s" % (
                    rule["id"], float(used), float(limit), self.period, who_txt, key,
                    " (this call would add about $%.4f)" % this_call if this_call else "")
        self.message = message
        _event(self)

    @property
    def rule_name(self):
        return self.rule["id"]

    def body(self):
        ask = "@%s" % self.owner.lstrip("@") if self.owner else "the key's owner"
        cmd = "lp keys cap %s %s --%s%s %s" % (self.key, self.who if self.who != "self" else "self",
                                               "usd" if self.kind == "usd" else "requests",
                                               "" if self.period == "day" else "-month",
                                               "<higher>")
        nxt = ("Do not retry: this is a hard cap, not a rate limit. It resets at %s UTC. To go on now, ask %s to raise it "
               "(%s)." % (time.strftime("%Y-%m-%d %H:%M", time.gmtime(self.resets)), ask, cmd))
        if self.kind == "signature":
            nxt = "Do not retry. Ask %s to re-save the caps for %s on their machine (lp keys caps %s)." % (ask, self.key, self.key)
        return json.dumps({"error": {"type": "logicpacks_cap_reached", "code": "cap_reached", "rule": self.rule_name,
                                     "message": "LogicPacks: " + self.message, "retry": False, "next_step": nxt,
                                     "key": self.key, "who": self.who, "period": self.period, "used": self.used,
                                     "limit": self.limit, "unit": "usd" if self.kind == "usd" else "requests",
                                     "resets_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.resets))}}).encode()

    def response(self):
        """(status, reason, headers, body) in the same shape keyd uses for every refusal."""
        st = 403 if self.kind == "signature" else 429
        return (st, "Forbidden" if st == 403 else "Too Many Requests",
                [("Content-Type", "application/json"), ("X-LogicPacks-Rule", self.rule_name),
                 ("X-LogicPacks-Decision", "cap-reached"), ("X-LogicPacks-Retry", "false")], self.body())

    def relay_error(self):
        """For handle_relay's (code, dict) refusals."""
        return json.loads(self.body().decode())


def _event(d):
    ev = {"ts": round(time.time(), 3), "key": d.key, "who": d.who, "rule": d.rule_name, "kind": d.kind,
          "period": d.period, "used": d.used, "limit": d.limit}
    try:
        with _LOCK:
            fd = os.open(os.path.join(cdir(), "events.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, sort_keys=True) + "\n")
    except OSError:
        pass
    tag = (d.key, d.who, d.rule_name, period_keys()[d.period])
    if tag in _NOTIFIED:
        return
    _NOTIFIED.add(tag)
    threading.Thread(target=notify_owner, args=(d,), daemon=True).start()


def notify_owner(d):
    """Best effort, once per key/caller/rule/period: the owner's notify channel (Discord/Slack/Telegram/email, see
    `lp channel add`), else a desktop notification on a Mac. Always also in caps/events.jsonl and `lp keys status`."""
    text = "LogicPacks cap hit: %s. The call was stopped." % d.message
    doc = load(d.key) or {}
    ch = doc.get("notify")
    try:
        from . import notify
        chans = notify.channels()
        if not ch and len(chans) == 1:
            ch = list(chans)[0]
        if ch and ch in chans:
            notify.send(ch, text)
            return
    except Exception as e:
        util.log("cap notify failed: %s" % type(e).__name__)
    if util.IS_MAC and not os.environ.get("LP_NO_DESKTOP_NOTIFY"):
        try:
            import subprocess
            subprocess.run(["osascript", "-e", 'display notification "%s" with title "LogicPacks"' % text.replace('"', "'")],
                           capture_output=True, timeout=5)
        except Exception:
            pass


def events(since=0):
    out = []
    try:
        with open(os.path.join(cdir(), "events.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("ts", 0) > since:
                    out.append(e)
    except OSError:
        pass
    return out


def status(key=None):
    """Caps with current use, for `lp keys status` / `lp keys caps` / MCP."""
    pks = period_keys()
    out = []
    u = usage()
    u.data = util.load_json(u.file, {}) or {}
    for k, doc in sorted(all_caps().items()):
        if key and k != key:
            continue
        rows = []
        for r in doc.get("rules", []):
            cw = r["who"] if r["who"] not in ("*",) else None
            if cw:
                c = u.get(k, cw, pks[r["period"]])
            else:
                c = {"n": 0, "usd": 0.0}
                for who, per in (u.data.get(k) or {}).items():
                    if who.startswith(("@", "~")):
                        x = per.get(pks[r["period"]]) or {}
                        if x.get("n", 0) >= c["n"]:
                            c = {"n": x.get("n", 0), "usd": x.get("usd", 0.0)}
            rows.append(dict(r, used_requests=c["n"], used_usd=round(c["usd"], 4), resets_at=resets_at(r["period"])))
        out.append({"key": k, "rules": rows, "price_per_call": doc.get("price_per_call"), "notify": doc.get("notify"),
                    "signed": verify(doc, owner_pub())})
    return out


# ------------------------------------------------------------------ plain-language caps ("cap Sara at $5 a day")
def parse_phrase(text):
    """'cap Sara at $5 a day' -> {who: '@sara', usd: 5.0, period: 'day'}; '200 calls a month for @dev'."""
    t = text.strip().lower().replace("dollars", "").replace("bucks", "")
    m_for = re.search(r"\bfor\s+(@?[a-z][a-z0-9_]{2,29})\b", t)
    usd = re.search(r"\$\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:usd|\$)", t)
    req = re.search(r"(\d+)\s*(?:requests?|calls?)", t)
    per = "month" if re.search(r"\b(month|monthly|mo)\b", t) else "day"
    who = None
    m_cap = re.search(r"\bcap\s+(@?[a-z][a-z0-9_]{2,29})\b", t)
    if m_for:
        who = m_for.group(1)
    elif m_cap and m_cap.group(1) not in ("at", "to", "everyone", "each", "all"):
        who = m_cap.group(1)
    elif re.search(r"\b(everyone|each guest|every guest|anyone)\b", t):
        who = "*"
    elif re.search(r"\b(total|all together|combined|in total)\b", t):
        who = "total"
    elif re.search(r"\b(me|myself|my own)\b", t):
        who = "self"
    if not usd and not req:
        raise LpError("could not read a limit from %r (say e.g. 'cap @sara at $5 a day' or '200 calls a month for @dev')" % text)
    return {"who": norm_who(who or "*"), "usd": float(usd.group(1) or usd.group(2)) if usd else None,
            "requests": int(req.group(1)) if req else None, "period": per}
