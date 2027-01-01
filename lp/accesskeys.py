"""`lp access-keys`: your managed LogicPacks keys (the ones on logicpacks.io/access), from a laptop.

    lp access-keys ls
    lp access-keys create <name> --services models,gpu [--day-credits 200] [--total-credits 2000] [--expires 30d|2027-01-31]
    lp access-keys update <name|id> [--services ...] [--day-credits N|none] [--expires D|none]
    lp access-keys rotate <name|id>      a new secret (the old one stops)
    lp access-keys revoke <name|id>

(`lp keys` is the agent overlay of the local vault, so these live under `access-keys`.) Each call is signed with this
computer's LogicPacks identity (`lp login`) and goes to the registry's /v1/web/access/keys/{list,create,update,rotate,revoke}.
A new secret is shown once to a person at a terminal; agents and pipes get a 0600 file instead (--show prints it).
"""
import argparse
import calendar
import json
import re
import sys
import time

from .util import LpError

BASE = "/v1/web/access/keys/"
SERVICES = ("models", "creative", "gpu", "compute")


def _reg():
    from . import client
    return client.Registry()


def call(act, body=None):
    """Signed with this computer's pack-registry key when it has one, else sent with its `lp login` key (the registry takes a
    browser-approved key with the account service on these routes)."""
    from . import client
    try:
        client.identity()            # this computer's signing key (lp login --handle)
        return _reg().post(BASE + act, body or {}, auth=True)
    except LpError as e:
        if "no identity" not in str(e) and "not logged in" not in str(e):
            raise
    from . import lplogin
    key = lplogin.api_key()
    if not key:
        raise LpError("not signed in: run `lp login` (your managed keys are also on https://logicpacks.io/access?tab=keys)")
    return _reg().request("POST", BASE + act, body or {}, bearer=key)


_UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _name(s, width=30):
    """A key name as printed: no control or bidi characters (an RTL override would flip the line), cut with … at `width`."""
    s = _UNSAFE.sub("", str(s or ""))
    return s if len(s) <= width else s[:width - 1] + "\u2026"


def _state(k, now=None):
    if k.get("revoked"):
        return "revoked"
    exp = (k.get("limits") or {}).get("expires") or k.get("expires")
    if isinstance(exp, (int, float)) and exp and exp <= (time.time() if now is None else now):
        return "expired"
    return "active"


def parse_services(s):
    out = [x.strip().lower() for x in (s or "").split(",") if x.strip()]
    bad = [x for x in out if x not in SERVICES]
    if bad or not out:
        raise LpError("services are: %s (comma-separated)" % ", ".join(SERVICES))
    return out


def parse_expires(s, now=None):
    """30d / 12h / 90m, a date (2027-01-31) or epoch seconds -> epoch seconds. none/never -> None (no expiry)."""
    if s is None:
        return None
    v = str(s).strip().lower()
    if v in ("none", "never", ""):
        return ""
    now = time.time() if now is None else now
    m = re.match(r"^(\d+)\s*([mhdw])$", v)
    if m:
        return int(now + int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}[m.group(2)])
    if re.match(r"^\d{9,}$", v):
        return int(v)
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            return int(calendar.timegm(time.strptime(str(s).strip(), fmt)))
        except ValueError:
            pass
    raise LpError("--expires takes 30d, 12h, a date like 2027-01-31, or none")


def _usd(s):
    if s is None:
        return None
    if str(s).strip().lower() in ("none", "off", ""):
        return ""
    try:
        return float(s)
    except ValueError:
        raise LpError("a limit is a number (200, 50) or none")


def limits_of(a):
    lim = {}
    for k, attr in (("day_usd", "day_usd"), ("total_usd", "total_usd")):
        v = _usd(getattr(a, attr, None))
        c = _usd(getattr(a, attr.replace("usd", "credits"), None))   # --day-credits / --total-credits (1 credit = 0.01)
        if c is not None:
            v = c if c == "" else round(c * 0.01, 6)
        if v is not None:
            lim[k] = None if v == "" else v
    e = parse_expires(getattr(a, "expires", None))
    if e is not None:
        lim["expires"] = None if e == "" else e
    return lim


def resolve(ref):
    """A key id, or a key name (exactly one live key with it)."""
    keys = call("list").get("keys") or []
    if any(k.get("id") == ref for k in keys):
        return ref
    hits = [k for k in keys if (k.get("name") or "").lower() == ref.lower() and not k.get("revoked")]
    if len(hits) == 1:
        return hits[0]["id"]
    if len(hits) > 1:
        raise LpError("%d keys are named %s: use the id (lp access-keys ls)" % (len(hits), ref))
    raise LpError("no key %s (lp access-keys ls)" % ref)


def _out(a, obj, text):
    if getattr(a, "json", False):
        from . import money
        sys.stdout.write(json.dumps(money.scrub(obj), indent=2, default=str) + "\n")
    else:
        print(text)
    return 0


def _when(t):
    return time.strftime("%Y-%m-%d", time.localtime(t)) if isinstance(t, (int, float)) and t else "-"


def _secret(a, d, verb):
    from .machine.t3 import keep_secret
    sec = d.pop("secret", None)
    k = d.get("key") or {}
    if not sec:
        return _out(a, d, "%s key %s" % (verb, k.get("name") or k.get("id")))
    kept = keep_secret(sec, "access-%s" % (k.get("name") or k.get("id") or "key"), True if a.show else None, kind="access-keys")
    d.update(kept)
    if "secret" in kept:
        text = "%s key %s (%s). The secret, shown once, store it now:\n%s" % (verb, k.get("name"), k.get("id"), sec)
    else:
        text = "%s key %s (%s): secret saved to %s (%s), not printed" % (verb, k.get("name"), k.get("id"), kept["file"], kept["hint"])
    return _out(a, d, text)


def cmd(a):
    act = a.action
    if act == "ls":
        d = call("list")
        if getattr(a, "json", False):
            return _out(a, d, "")
        keys = d.get("keys") or []
        if not keys:
            print("no keys yet: lp access-keys create <name> --services models")
        from . import money
        if keys:
            print("%-16s %-30s %-26s %-22s %-22s %-10s %s" % ("ID", "NAME", "SERVICES", "TODAY (USED/LIMIT)", "TOTAL (USED/LIMIT)",
                                                           "EXPIRES", "STATE"))
        for k in keys:
            lim, used = k.get("limits") or {}, k.get("used") or {}

            def pair(u, l):
                return "%s/%s" % (money.money(used.get(u, 0)) if used.get(u) is not None else "-",
                                  money.money(lim[l]) if lim.get(l) is not None else "no limit")
            print("%-16s %-30s %-26s %-22s %-22s %-10s %s" % (
                k.get("id"), _name(k.get("name")), ",".join(k.get("services") or []), pair("day_usd", "day_usd"),
                pair("total_usd", "total_usd"), _when(lim.get("expires") or k.get("expires")), _state(k)))
        off = [s for s in d.get("services") or [] if not s.get("ready")]
        for s in off:
            print("not on your account: %s (%s)" % (s.get("name"), s.get("why")))
        return 0
    if not a.ref:
        raise LpError("lp access-keys %s <name%s>" % (act, "" if act == "create" else "|id"))
    if act == "create":
        body = {"name": a.ref, "services": parse_services(a.services or "models")}
        lim = limits_of(a)
        if lim:
            body["limits"] = lim
        return _secret(a, call("create", body), "made")
    kid = resolve(a.ref)
    if act == "update":
        body = {"id": kid}
        if a.services:
            body["services"] = parse_services(a.services)
        if a.name:
            body["name"] = a.name
        lim = limits_of(a)
        if lim:
            body["limits"] = lim
        d = call("update", body)
        return _out(a, d, "changed key %s" % ((d.get("key") or {}).get("name") or kid))
    if act == "rotate":
        return _secret(a, call("rotate", {"id": kid}), "new secret for")
    if act == "revoke":
        return _out(a, call("revoke", {"id": kid}), "revoked key %s" % a.ref)
    raise LpError("ls, create, update, rotate or revoke")


def _cmd(a):
    """cmd, with the registry's own sentence: "registry POST /v1/web/access/keys/create: 403" was printed in front of it
    (r3-keys-keys-help-own-exit-codes)."""
    try:
        return cmd(a)
    except LpError as e:
        said = re.sub(r"^registry (GET|POST|PUT|DELETE) /v1/web/access/keys/\w+: (\d{3}:? )?", "", str(e))
        if said != str(e):
            e.args = (said,) + e.args[1:]
        raise


def add_parsers(sub):
    x = sub.add_parser("access-keys", help="your managed LogicPacks keys (logicpacks.io/access): ls | create <name> --services "
                                           "models,gpu --day-credits N --expires 30d | update | rotate | revoke")
    x.add_argument("action", nargs="?", choices=["ls", "create", "update", "rotate", "revoke"], default="ls")
    x.add_argument("ref", nargs="?", help="create: the new key's name; others: a key name or id")
    x.add_argument("--services", help="comma-separated: %s" % ", ".join(SERVICES))
    x.add_argument("--day-credits", dest="day_credits", help="daily spend limit in credits (none removes it)")
    x.add_argument("--total-credits", dest="total_credits", help="total spend limit in credits (none removes it)")
    x.add_argument("--day-usd", dest="day_usd", help=argparse.SUPPRESS)       # older: the same limits in dollars
    x.add_argument("--total-usd", dest="total_usd", help=argparse.SUPPRESS)
    x.add_argument("--expires", help="30d, 12h, a date (2027-01-31), or none")
    x.add_argument("--name", help="update: a new name")
    x.add_argument("--show", action="store_true", help="print a new secret even when not at a terminal")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=_cmd)
