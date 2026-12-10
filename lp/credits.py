"""`logicpacks credits` and `logicpacks ai`: managed keys. Your packs and apps call models through LogicPacks with a token
that only works at our gateway, is tied to your account and one pack, and spends your LogicPacks credits.

  logicpacks credits                         balance and the last 30 days
  logicpacks credits usage [--by day|pack|model] [--days N] [--pack P]
  logicpacks credits tokens                  your tokens (never the token itself)
  logicpacks credits revoke <token-id>

  logicpacks ai token <pack> [--env | --write .env] [--rotate] [--cap USD] [--day-cap USD]
                                             the token of <you, pack>: made on first use, the same one after that
  logicpacks ai check [<pack> | --token lpk_...] [--live]
                                             is the token valid, which models, credits left; --live also pings upstream
  logicpacks ai models [<pack>]              models and prices
  logicpacks ai sponsor <space/pack> --per-user USD --total USD      you pay for every signed-in user of your pack, capped
  logicpacks ai sponsor <space/pack> --off   |   logicpacks ai sponsors

An app gets: LOGICPACKS_API_KEY, LOGICPACKS_BASE_URL, and for OpenAI SDKs OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL.
The gateway address is LP_AI_URL, else "ai_url" in the config, else <registry>/ai.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, util
from .util import LpError


def ai_url():
    return (os.environ.get("LP_AI_URL") or util.config().get("ai_url") or util.registry_url() + "/ai").rstrip("/")


def call(method, path, body=None, token=None, sign=True, timeout=40):
    """One request to the gateway: signed as this machine's account, or with a token. Returns the JSON answer."""
    from . import client, ed25519
    u = urllib.parse.urlsplit(ai_url() + path)
    full = u.path + ("?" + u.query if u.query else "")
    if body is not None and sign and not token:
        body = dict(body, nonce=os.urandom(6).hex())       # the gateway refuses the same signed write twice
    data = json.dumps(body).encode() if body is not None else b""
    headers = {"Content-Type": "application/json", "User-Agent": "lp/%s" % __version__}
    if token:
        headers["Authorization"] = "Bearer " + token
    elif sign:
        handle, sk, _ = client.identity()
        if not handle:
            raise LpError("this needs an account: logicpacks login --handle <name>")
        ts = str(int(time.time()))
        headers.update({"X-LP-User": handle, "X-LP-Time": ts,
                        "X-LP-Sig": client.b64e(ed25519.sign(sk, client.signing_payload(method, full, ts, data)))})
    req = urllib.request.Request("%s://%s%s" % (u.scheme, u.netloc, full), data=data if method not in ("GET", "HEAD") else None,
                                 method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error")
            msg = err.get("message") if isinstance(err, dict) else err
        except Exception:
            msg = e.reason
        raise LpError("%s (%d)" % (msg, e.code))
    except urllib.error.URLError as e:
        raise LpError("gateway %s unreachable: %s" % (ai_url(), e.reason))


def _out(a, obj, text):
    if getattr(a, "json", False):
        print(json.dumps(obj, indent=2))
    else:
        print(text)


def _money(v):
    return "$%.4f" % (v or 0)


def cmd_credits(a):
    me = call("GET", "/v1/account/me")
    use = call("GET", "/v1/account/usage?by=day&days=30")["usage"]
    lines = ["@%s  %s  plan %s" % (me["handle"], _money(me["balance_usd"]), me["plan"]),
             "gateway %s   tokens %d" % (me["gateway"], me["tokens"])]
    if not use:
        lines.append("no usage in the last 30 days")
    for r in use[:14]:
        lines.append("  %s  %4d calls  %8d in  %8d out  %s" % (r["day"], r["calls"], r["tokens_in"], r["tokens_out"], _money(r["charged_usd"])))
    _out(a, {"me": me, "usage": use}, "\n".join(lines))


def cmd_usage(a):
    q = {"by": a.by, "days": a.days}
    if a.pack:
        q["pack"] = a.pack
    d = call("GET", "/v1/account/usage?" + urllib.parse.urlencode(q))
    lines = ["usage by %s, last %d days" % (a.by, a.days)]
    for r in d["usage"]:
        lines.append("  %-34s %4d calls  %8d in  %8d out  %s" % (r[a.by], r["calls"], r["tokens_in"], r["tokens_out"], _money(r["charged_usd"])))
    if not d["usage"]:
        lines.append("  nothing yet")
    _out(a, d, "\n".join(lines))


def cmd_tokens(a):
    d = call("GET", "/v1/account/tokens")
    lines = []
    for t in d["tokens"]:
        lines.append("  %s  %-30s %s  spent %s%s%s" % (t["id"], t["pack"], "revoked" if t["revoked"] else "active ", _money(t["spent_usd"]),
                                                       "  cap %s" % _money(t["cap_usd"]) if t["cap_usd"] is not None else "",
                                                       "  day cap %s" % _money(t["day_cap_usd"]) if t["day_cap_usd"] is not None else ""))
    _out(a, d, "\n".join(lines) or "no tokens yet: logicpacks ai token <pack>")


def cmd_revoke(a):
    d = call("DELETE", "/v1/account/tokens/" + urllib.parse.quote(a.id, safe=""))
    _out(a, d, "revoked %s" % a.id)


def _token(pack, rotate=False, cap=None, day_cap=None, scopes=None):
    body = {"pack": pack}
    if rotate:
        body["rotate"] = True
    if cap is not None:
        body["cap_usd"] = cap
    if day_cap is not None:
        body["day_cap_usd"] = day_cap
    if scopes:
        body["scopes"] = scopes
    return call("POST", "/v1/account/tokens", body)


def cmd_token(a):
    d = _token(a.pack, a.rotate, a.cap, a.day_cap, ["account:read"] if a.account_read else None)
    env = "".join("%s=%s\n" % (k, v) for k, v in d["env"].items())
    if a.write:
        old = ""
        if os.path.exists(a.write):
            with open(a.write, "r", encoding="utf-8") as f:
                old = "".join(l for l in f if l.split("=", 1)[0].strip() not in d["env"])
        util.write_private(a.write, old + ("" if not old or old.endswith("\n") else "\n") + env)
        return _out(a, {"written": a.write, "token_id": d["id"], "pack": d["pack"]},
                    "wrote %d values to %s (token %s for %s, balance %s)" % (len(d["env"]), a.write, d["hint"], d["pack"], _money(d["balance_usd"])))
    if a.env:
        sys.stdout.write(env)
        return
    _out(a, d, "%s\n\npack %s   account @%s   balance %s\ncheck: logicpacks ai check %s --live" % (d["token"], d["pack"], d["account"],
                                                                                                 _money(d["balance_usd"]), d["pack"]))


def cmd_check(a):
    tok = a.token or os.environ.get("LOGICPACKS_API_KEY")
    if a.pack:
        tok = _token(a.pack)["token"]
    if not tok:
        raise LpError("give a pack (logicpacks ai check <pack>), --token, or set LOGICPACKS_API_KEY")
    d = call("GET", "/v1/check" + ("?live=1" if a.live else ""), token=tok)
    lines = ["%s  token %s  pack %s  account @%s  balance %s" % ("OK " if d["ok"] else "NOT READY", d["token"]["hint"], d["pack"],
                                                                 d["account"], _money(d["balance_usd"]))]
    if not d["enabled"]:
        lines.append("  managed keys are not enabled for this account yet")
    if d.get("sponsored_by"):
        lines.append("  the pack owner @%s pays for this pack (within their caps)" % d["sponsored_by"])
    for p, v in d["providers"].items():
        live = v.get("live")
        lines.append("  %-10s %s  x%g  %s%s" % (p, "on " if v["configured"] else "off", v["multiplier"], ", ".join(v["models"]) or "no models",
                                               "" if not live else ("   live: ok %d ms" % live["ms"] if live["ok"] else "   live: FAILED %s" % live.get("error", ""))))
    lines.append("  base url %s" % d["gateway"]["base_url"])
    _out(a, d, "\n".join(lines))
    return 0 if d["ok"] else 1


def cmd_models(a):
    tok = os.environ.get("LOGICPACKS_API_KEY") if not a.pack else _token(a.pack)["token"]
    if not tok:
        tok = _token("cli")["token"]
    d = call("GET", "/v1/models", token=tok)
    lines = []
    for m in d["data"]:
        pr = m["price_usd"]
        price = ("in %s / out %s per 1M tokens at peak" % (pr["in"], pr["out"]) if m["kind"] == "chat" else
                 ", ".join("%s $%s" % (k, v) for k, v in pr.items()) + " per " + m["unit"])
        lines.append("  %-24s %-6s %s" % (m["id"], m["kind"], price))
    _out(a, d, "\n".join(lines))


def cmd_sponsor(a):
    if a.off:
        d = call("DELETE", "/v1/account/sponsors?" + urllib.parse.urlencode({"pack": a.pack}), {"pack": a.pack})
        return _out(a, d, "stopped paying for %s" % a.pack)
    if a.per_user is None or a.total is None:
        raise LpError("give both caps: --per-user USD --total USD (or --off)")
    d = call("PUT", "/v1/account/sponsors", {"pack": a.pack, "per_user_cap_usd": a.per_user, "total_cap_usd": a.total})
    _out(a, d, "you pay for signed-in users of %s: up to %s each, %s in total (spent %s)" % (
        d["pack"], _money(d["per_user_cap_usd"]), _money(d["total_cap_usd"]), _money(d["spent_usd"])))


def cmd_sponsors(a):
    d = call("GET", "/v1/account/sponsors")
    lines = ["  %-30s %s  %s each, %s total, spent %s, %d users" % (s["pack"], "on " if s["enabled"] else "off", _money(s["per_user_cap_usd"]),
                                                                    _money(s["total_cap_usd"]), _money(s["spent_usd"]), len(s["users"]))
             for s in d["sponsors"]]
    _out(a, d, "\n".join(lines) or "you sponsor no packs")


def add_parsers(sub):
    c = sub.add_parser("credits", help="your LogicPacks credits: balance, usage, tokens (managed keys)")
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=cmd_credits)
    cs = c.add_subparsers(dest="credits_cmd")
    x = cs.add_parser("usage", help="usage by day, pack or model")
    x.add_argument("--by", choices=("day", "pack", "model", "provider", "token"), default="day")
    x.add_argument("--days", type=int, default=30)
    x.add_argument("--pack")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_usage)
    x = cs.add_parser("tokens", help="your tokens")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_tokens)
    x = cs.add_parser("revoke", help="revoke a token by id")
    x.add_argument("id")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_revoke)

    s = sub.add_parser("ai", help="managed keys: a token per pack that calls models on your LogicPacks credits; check it before you deploy")
    ss = s.add_subparsers(dest="ai_cmd")
    s.set_defaults(fn=lambda a: (s.print_help(), 2)[1])
    x = ss.add_parser("token", help="the token of <you, pack> (made on first use)")
    x.add_argument("pack")
    x.add_argument("--env", action="store_true", help="print KEY=value lines for an env file")
    x.add_argument("--write", metavar="FILE", help="write or update the values in an env file (0600)")
    x.add_argument("--rotate", action="store_true", help="replace the token; the old one stops working")
    x.add_argument("--cap", type=float, help="lifetime spend cap in USD (-1 removes it)")
    x.add_argument("--day-cap", type=float, help="daily spend cap in USD (-1 removes it)")
    x.add_argument("--account-read", action="store_true", help="a read-only token for the account pack: it reads your balance and usage and cannot call models")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_token)
    x = ss.add_parser("check", help="is the token valid, which models, credits left; --live pings upstream")
    x.add_argument("pack", nargs="?")
    x.add_argument("--token")
    x.add_argument("--live", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_check)
    x = ss.add_parser("models", help="models and prices")
    x.add_argument("pack", nargs="?")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_models)
    x = ss.add_parser("sponsor", help="pay for every signed-in user of your pack, with a per-user and a total cap")
    x.add_argument("pack")
    x.add_argument("--per-user", type=float)
    x.add_argument("--total", type=float)
    x.add_argument("--off", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_sponsor)
    x = ss.add_parser("sponsors", help="packs you pay for")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_sponsors)
