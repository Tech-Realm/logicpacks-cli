"""`logicpacks credits` and `logicpacks ai`: managed keys. Your packs and apps call models through LogicPacks with a token
that only works at our gateway, is tied to your account and one pack, and spends your LogicPacks credits.

  logicpacks credits                         balance and the last 30 days
  logicpacks credits usage [--by day|pack|model] [--days N] [--pack P]
  logicpacks credits tokens                  your tokens (never the token itself)
  logicpacks credits revoke <token-id>

  logicpacks ai token <pack> [--env | --write .env] [--rotate] [--cap-credits N] [--day-cap-credits N]
                                             the token of <you, pack>: made on first use, the same one after that
  logicpacks ai check [<pack> | --token lpk_...] [--live]
                                             is the token valid, which models, credits left; --live also pings upstream
  logicpacks ai models [<pack>]              models and prices
  logicpacks ai sponsor <space/pack> --per-user-credits N --total-credits N   you pay for every signed-in user of your pack
  logicpacks ai sponsor <space/pack> --off   |   logicpacks ai sponsors

An app gets: LOGICPACKS_API_KEY, LOGICPACKS_BASE_URL, and for OpenAI SDKs OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL.
The gateway address is LP_AI_URL, else "ai_url" in the config, else <registry>/ai.

In a LogicPacks machine nobody has to sign in: the launcher gives the machine its own token for the machine's owner
(file ~/.logicpacks/machine.env or /lpm-run/ai, readable by the owner only). With no `logicpacks login` on the machine,
`credits`, `ai check`, `ai models` and `ai token` use it: it reads that account's balance and usage and calls models,
nothing else, and it cannot make or revoke tokens. `ai token <pack>` then answers with the machine's token for every pack.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, net, util
from .util import LpError


def ai_url():
    return (os.environ.get("LP_AI_URL") or util.config().get("ai_url") or util.registry_url() + "/ai").rstrip("/")


# AI only: an account with compute or GPU credits read "AI keys are not enabled" as if it had nothing (r3-keys-cli-signin-credits-messages)
NOT_ENABLED = ("AI is not on for this account yet (a plan, an AI grant or pay as you go: https://logicpacks.io/access). "
               "Compute and GPU credits: logicpacks deploy credits, logicpacks gpu credits")


def machine():
    """The machine's own credential as a dict of its KEY=value lines, or None outside a LogicPacks machine.
    LOGICPACKS_API_KEY is absent when the gateway has not enabled the owner's account (LP_AI_STATUS says why)."""
    for f in ([os.environ["LP_MACHINE_AI"]] if os.environ.get("LP_MACHINE_AI") else
              [os.path.join(util.home(), "machine.env"), "/lpm-run/ai"]):
        try:
            with open(f, "r", encoding="utf-8") as fh:
                d = dict(l.strip().split("=", 1) for l in fh if "=" in l and not l.lstrip().startswith("#"))
        except (OSError, ValueError):
            continue
        return {k.replace("export ", "").strip(): v.strip().strip("'\"") for k, v in d.items()}
    if os.path.isdir("/lpm-run") or os.path.islink(os.path.join(util.home(), "machine.env")):
        return {}      # a LogicPacks machine whose owner has no token (yet)
    return None


def signed_in():
    from . import client
    return bool(util.config().get("handle")) and os.path.exists(client._id_file())


def machine_token():
    """The machine's token when this machine is not signed in with `logicpacks login`; None when there is no machine credential."""
    if signed_in():
        return None
    m = machine()
    if m is None:
        return None
    if not m.get("LOGICPACKS_API_KEY"):
        raise LpError(NOT_ENABLED if m.get("LP_AI_STATUS", "not_enabled") == "not_enabled" else
                      "AI keys are not ready on this workspace (%s); try again in a minute" % m.get("LP_AI_STATUS"))
    return m["LOGICPACKS_API_KEY"]


def call(method, path, body=None, token=None, sign=True, timeout=40):
    """One request to the gateway: signed as this machine's account, or with a token. Returns the JSON answer."""
    from . import client, ed25519
    u = urllib.parse.urlsplit(ai_url() + path)
    full = u.path + ("?" + u.query if u.query else "")
    if sign and not token and "/account/" in path:
        token = machine_token()        # a machine that nobody signed in to: its own token reads the owner's account
        if token and method != "GET":
            raise LpError("this workspace's token reads your credits and calls models; make or revoke tokens on your own computer "
                          "or on your account page: https://logicpacks.io/access")
    if body is not None and sign and not token:
        body = dict(body, nonce=os.urandom(6).hex())       # the gateway refuses the same signed write twice
    data = json.dumps(body).encode() if body is not None else b""
    headers = {"Content-Type": "application/json", "User-Agent": "lp/%s" % __version__}
    if token:
        headers["Authorization"] = "Bearer " + token
    elif sign:
        if not client.have_identity():
            raise LpError("not signed in to LogicPacks here: run `lp login`" if not ai_key_or_none() else
                          "this needs this computer's signing key: lp login --handle <name>")
        handle, sk, _ = client.identity()
        if not handle:
            raise LpError("this needs an account: logicpacks login --handle <name>")
        ts = str(int(time.time()))
        headers.update({"X-LP-User": handle, "X-LP-Time": ts,
                        "X-LP-Sig": client.b64e(ed25519.sign(sk, client.signing_payload(method, full, ts, data)))})
    req = urllib.request.Request("%s://%s%s" % (u.scheme, u.netloc, full), data=data if method not in ("GET", "HEAD") else None,
                                 method=method, headers=headers)
    try:
        with net.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error")
            msg = err.get("message") if isinstance(err, dict) else err
            code = err.get("code") if isinstance(err, dict) else None
        except Exception:
            msg, code = e.reason, None
        if code == "launcher_only":              # written for the person: shown as it is
            raise LpError(msg)
        if e.code == 403 and code == "not_enabled":
            raise LpError(NOT_ENABLED)
        raise LpError("%s (%d)" % (msg, e.code))
    except urllib.error.URLError as e:
        raise LpError("gateway %s unreachable: %s" % (ai_url(), e.reason))


def _out(a, obj, text):
    if getattr(a, "json", False):
        from . import money
        print(json.dumps(money.scrub(obj), indent=2))   # dollar fields become credit fields (lp/money.py)
    else:
        print(text)


def _usd(credits_v, usd_v):
    """A cap given in credits (new flags) or dollars (older flags) as the dollars the gateway stores; -1 stays -1 (remove)."""
    from . import money
    if credits_v is not None:
        return credits_v if credits_v < 0 else round(credits_v * money.CREDIT_USD, 6)
    return usd_v


def _money(v):
    from . import money
    return money.money(v)


def _balance(v):
    """A balance as people see it: credits and about how many AI tokens (dollars only with LP_MONEY=usd)."""
    from . import money
    if money.usd():
        return money.money(v)
    t = money.tokens(v)
    tt = "%.1fM" % (t / 1e6) if t >= 1e6 else ("{:,}".format(t))
    return "%s (~%s AI tokens)" % (money.cr(v), tt)


def _used(v):
    """What calls charged, in the units logicpacks.io/access uses too: credits and the AI tokens they are worth there."""
    from . import money
    if money.usd():
        return money.money(v)
    return "%s = %s AI tokens" % (money.cr(v), "{:,}".format(_ai_tokens(v)))


def usage_cols(r):
    """calls, raw tokens and the charge of one usage row. Calls with no tokens (images, video) are spent credits, never 'AI tokens':
    they are not counted in tokens (r4-cli-credits-creative-as-tokens)."""
    from . import money
    tin, tout = int(r.get("tokens_in") or 0), int(r.get("tokens_out") or 0)
    head = "%4d calls  " % (r.get("calls") or 0)
    if not tin and not tout and float(r.get("charged_usd") or 0) > 0:
        return head + "%-26s %s" % ("images/video (no tokens)", money.money(r["charged_usd"]) if money.usd() else money.cr(r["charged_usd"]))
    return head + "%8d in  %8d out  %s" % (tin, tout, _used(r.get("charged_usd")))


def _with_ai_tokens(rows):
    """--json: each row also carries ai_tokens, the figure logicpacks.io/access shows for the same use."""
    return [dict(r, ai_tokens=_ai_tokens(r.get("charged_usd"))) for r in rows]


def _ai_tokens(v):
    from . import money
    return int(round(max(0.0, float(v or 0)) * money.TOKENS_PER_USD))   # rounded, as the registry's aibudget.tok()


def _units_note():
    from . import money
    if money.usd():
        return None
    return ("in/out: the model's raw tokens. AI tokens: what logicpacks.io/access counts against your balance and daily limit "
            "(1 credit = {:,} AI tokens; weighted by model, so not in + out)".format(int(money.TOKENS_PER_USD * money.CREDIT_USD)))


def _both(f1, f2):
    """Two independent gateway reads at the same time (each raises as before)."""
    import threading
    box = {}

    def run(k, f):
        try:
            box[k] = (True, f())
        except BaseException as e:   # re-raised below in the caller's thread
            box[k] = (False, e)
    t = threading.Thread(target=run, args=(2, f2), daemon=True)
    t.start()
    run(1, f1)
    t.join()
    for k in (1, 2):
        if not box[k][0]:
            raise box[k][1]
    return box[1][1], box[2][1]


def _key_only():
    """The `lp login` key (or LOGICPACKS_API_KEY) when there is no signing identity and no workspace token: the gateway lets such a
    key read its own /check (balance, plan) but not the account's usage, which needs the signing key or a key with account:read."""
    from . import client, lplogin
    if signed_in() or client.have_identity() or machine() is not None:
        return None
    return os.environ.get("LOGICPACKS_API_KEY") or lplogin.stored_key()


def cmd_credits(a):
    k = _key_only()
    if k:
        d = call("GET", "/v1/check", token=k)
        note = "usage by day: https://logicpacks.io/access (this sign-in reads the balance; `lp login --handle <name>` adds the history here)"
        return _out(a, {"me": {"handle": d.get("account"), "balance_usd": d.get("balance_usd"), "plan": d.get("plan")}, "usage": None, "note": note},
                    "@%s  %s  plan %s\n%s" % (d.get("account"), _balance(d.get("balance_usd")), d.get("plan") or "-", note))
    me, use = _both(lambda: call("GET", "/v1/account/me"), lambda: call("GET", "/v1/account/usage?by=day&days=30"))
    use = _with_ai_tokens(use["usage"])
    lines = ["@%s  %s  plan %s" % (me["handle"], _balance(me["balance_usd"]), me["plan"]),
             "gateway %s   tokens %d" % (me["gateway"], me["tokens"])]
    if not use:
        lines.append("no usage in the last 30 days")
    for r in use[:14]:
        lines.append("  %s  %s" % (r["day"], usage_cols(r)))
    if use and _units_note():
        lines.append(_units_note())
    _out(a, {"me": me, "usage": use}, "\n".join(lines))


def cmd_usage(a):
    if _key_only():
        raise LpError("usage history needs this computer's signing key (the one that publishes packs): lp login --handle <name>. It is also on https://logicpacks.io/access; "
                      "`logicpacks credits` shows the balance with the key you have")
    q = {"by": a.by, "days": a.days}
    if a.pack:
        q["pack"] = a.pack
    d = call("GET", "/v1/account/usage?" + urllib.parse.urlencode(q))
    d["usage"] = _with_ai_tokens(d.get("usage") or [])
    lines = ["usage by %s, last %d days" % (a.by, a.days)]
    for r in d["usage"]:
        lines.append("  %-34s %s" % (r[a.by], usage_cols(r)))
    if not d["usage"]:
        lines.append("  nothing yet")
    elif _units_note():
        lines.append(_units_note())
    _out(a, d, "\n".join(lines))


def cmd_tokens(a):
    d = call("GET", "/v1/account/tokens")
    lines = []
    for t in d["tokens"]:
        lines.append("  %s  %-30s %s  spent %s%s%s" % (t["id"], t["pack"], "revoked" if t["revoked"] else "active ", _money(t["spent_usd"]),
                                                       "  cap %s" % _money(t["cap_usd"]) if t["cap_usd"] is not None else "",
                                                       "  day cap %s" % _money(t["day_cap_usd"]) if t["day_cap_usd"] is not None else ""))
    _out(a, d, "\n".join(lines) or "no tokens yet: logicpacks ai token <pack>\n(managed lpk_ keys are listed by `lp access-keys ls`)")


def cmd_revoke(a):
    # Only the pack tokens `credits tokens` lists. The gateway's DELETE also takes a managed (lpk_) key's id, which this list
    # never shows; those are revoked with `lp access-keys revoke` (logicpacks.io/access), so they are refused here.
    have = {t.get("id") for t in call("GET", "/v1/account/tokens").get("tokens") or []}
    if a.id not in have:
        raise LpError("%s is not one of your pack tokens (logicpacks credits tokens). A managed key from logicpacks.io/access? "
                      "Switch it off with: lp access-keys revoke %s" % (a.id, a.id))
    d = call("DELETE", "/v1/account/tokens/" + urllib.parse.quote(a.id, safe=""))
    _out(a, d, "revoked %s" % a.id)


def ai_key_or_none():
    try:
        return ai_key()
    except LpError:
        return None


def ai_key():
    """The key that AI calls use here: the env, the workspace's own, else the one from `lp login`. Never made with the signing key: the gateway refuses that."""
    from . import lplogin
    k = os.environ.get("LOGICPACKS_API_KEY") or machine_token() or lplogin.stored_key()
    if not k:
        raise LpError("no LogicPacks key here: sign in with `lp login`, or make an API key on https://logicpacks.io/access and set LOGICPACKS_API_KEY")
    return k


def _token(pack, rotate=False, cap=None, day_cap=None, scopes=None, account=None):
    mt = None if account else machine_token()
    if mt:   # in a machine: one token for everything on it (the launcher made it; it cannot make more)
        if rotate or cap is not None or day_cap is not None or scopes:
            raise LpError("this workspace's token is managed by LogicPacks; for your own tokens sign in: logicpacks login --handle <name>")
        c = call("GET", "/v1/check", token=mt)
        if not c.get("enabled"):
            raise LpError(NOT_ENABLED)
        return {"id": c["token"]["id"], "token": mt, "hint": c["token"]["hint"], "account": c["account"], "pack": c["pack"],
                "balance_usd": c["balance_usd"], "machine": True,
                "env": {k: (mt if v == "<token>" else v) for k, v in c["env"].items()}}
    body = {"pack": pack}
    if account:
        body["account"] = account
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
    scopes = [x for x in (a.scopes or "").split(",") if x] or (["account:read"] if a.account_read else None)
    d = _token(a.pack, a.rotate, _usd(getattr(a, "cap_credits", None), a.cap), _usd(getattr(a, "day_cap_credits", None), a.day_cap), scopes, a.account)
    env = "".join("%s=%s\n" % (k, v) for k, v in d["env"].items())
    if a.write:
        old = ""
        if os.path.exists(a.write):
            with open(a.write, "r", encoding="utf-8") as f:
                old = "".join(l for l in f if l.split("=", 1)[0].strip() not in d["env"])
        util.write_private(a.write, old + ("" if not old or old.endswith("\n") else "\n") + env)
        return _out(a, {"written": a.write, "token_id": d["id"], "pack": d["pack"]},
                    "wrote %d values to %s (token %s for %s, balance %s)" % (len(d["env"]), a.write, d["hint"], d["pack"], _balance(d["balance_usd"])))
    if a.env:
        sys.stdout.write(env)
        return
    _out(a, d, "%s\n\npack %s   account @%s   balance %s\ncheck: logicpacks ai check %s --live" % (d["token"], d["pack"], d["account"],
                                                                                                 _balance(d["balance_usd"]), d["pack"]))


SERVICE_NAMES = {"models": "AI models", "creative": "Images and video"}      # the gateway's own words (gateway/keys.py NAMES)


def key_off(d):
    """{"coding"|"media": {"code", "message"}} for the AI parts a managed key (logicpacks.io/access) has switched off; {} for pack
    tokens and keys with both on. The gateway refuses those calls with 403 service_off; this says so before anyone tries."""
    svc = (d.get("key") or {}).get("services")
    if not isinstance(svc, list):
        return {}
    return {part: {"code": "service_off", "message": "%s is switched off for this key. Switch it on at logicpacks.io/access." % SERVICE_NAMES[s]}
            for part, s in (("coding", "models"), ("media", "creative")) if s not in svc}


def cmd_check(a):
    tok = a.token or ai_key()
    d = call("GET", "/v1/check" + ("?live=1" if a.live else ""), token=tok)
    off = key_off(d)
    if off:     # a key with AI models off cannot call a model, whatever the account's balance says
        d = dict(d, closed=dict(d.get("closed") or {}, **off))
        if "coding" in off:
            d["ok"] = False
    lines = ["%s  token %s  pack %s  account @%s  balance %s" % ("OK " if d["ok"] else "NOT READY", d["token"]["hint"], d["pack"],
                                                                 d["account"], _balance(d["balance_usd"]))]
    if not d["enabled"]:
        lines.append("  " + NOT_ENABLED)
    for part in ("coding", "media"):
        if part in off:
            lines.append("  " + off[part]["message"])
    if "coding" in off:
        _out(a, d, "\n".join(lines))
        return 1
    if d.get("sponsored_by"):
        lines.append("  the pack owner @%s pays for this pack (within their caps)" % d["sponsored_by"])
    for p, v in d["providers"].items():
        live = v.get("live")
        from . import money
        mult = ("  x%g" % v["multiplier"]) if money.usd() and "multiplier" in v else ""
        lines.append("  %-10s %s%s  %s%s" % (p, "on " if v["configured"] else "off", mult, ", ".join(v["models"]) or "no models",
                                               "" if not live else ("   live: ok %d ms" % live["ms"] if live["ok"] else "   live: FAILED %s" % live.get("error", ""))))
    lines.append("  base url %s" % d["gateway"]["base_url"])
    _out(a, d, "\n".join(lines))
    return 0 if d["ok"] else 1


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _model_price(m):
    """One price line for a /v1/models entry. The list has credit models (price_usd in/out per 1M tokens), plan, AI-credit and
    own-key models (price_usd {}: unit says who pays, payg_usd the list price) and media models (a price per resolution or tier).
    Never raises on a shape it doesn't know (e2e r1-cli-ai-models-keyerror-in: KeyError 'in' on plan models)."""
    from . import money
    pr = m.get("price_usd") if isinstance(m.get("price_usd"), dict) else {}
    unit = str(m.get("unit") or "")
    chat = m.get("kind", "chat") == "chat"
    tokens = lambda r, when: ("in %s / out %s per 1M tokens%s" % (r["in"], r["out"], when) if money.usd() else
                              "in %s / out %s per 1k tokens%s" % (money.cr(_num(r["in"]) / 1000), money.cr(_num(r["out"]) / 1000), when))
    if chat and not (_num(pr.get("in")) is not None and _num(pr.get("out")) is not None):
        left = m.get("left_pct")
        who = (unit + (" (%s%% left)" % left if left is not None else "")) if unit else ""
        pg = m.get("payg_usd") if isinstance(m.get("payg_usd"), dict) else {}
        if _num(pg.get("in")) is not None and _num(pg.get("out")) is not None:
            return (who + "; " if who else "") + tokens(pg, " (list price)")
        return who or "no price listed"
    if chat:
        return tokens(pr, " at peak")
    parts = []
    for k, v in pr.items():
        if k == "per":
            continue
        n = _num(v)
        if n is None:
            continue
        parts.append("%s $%s" % (k, v) if money.usd() else "%s %s" % (k, money.cr(n)))
    if not parts:
        return unit or "no price listed"
    return ", ".join(parts) + (" per " + unit if unit else "")


def cmd_models(a):
    d = call("GET", "/v1/models", token=ai_key())
    lines = ["  %-24s %-6s %s" % (m.get("id", "?"), m.get("kind", "?"), _model_price(m)) for m in d.get("data") or [] if isinstance(m, dict)]
    closed, pad = d.get("closed") or {}, "  " if lines else ""
    for part in ("coding", "media"):       # switched off for this key, or not open to this account: the gateway's reason, never a blank
        if isinstance(closed.get(part), dict) and closed[part].get("message"):
            lines.append(pad + closed[part]["message"])
    if not lines and d.get("ai_locked"):
        lines.append("AI models need a plan: %s" % (d.get("upgrade_url") or "https://logicpacks.io/pricing"))
    _out(a, d, "\n".join(lines) or "no models for this key")
    return 1 if not d.get("data") else 0


def cmd_sponsor(a):
    if a.off:
        d = call("DELETE", "/v1/account/sponsors?" + urllib.parse.urlencode({"pack": a.pack}), {"pack": a.pack})
        return _out(a, d, "stopped paying for %s" % a.pack)
    per_user, total = _usd(getattr(a, "per_user_credits", None), a.per_user), _usd(getattr(a, "total_credits", None), a.total)
    if per_user is None or total is None:
        raise LpError("give both caps: --per-user-credits N --total-credits N (or --off)")
    d = call("PUT", "/v1/account/sponsors", {"pack": a.pack, "per_user_cap_usd": per_user, "total_cap_usd": total})
    _out(a, d, "you pay for signed-in users of %s: up to %s each, %s in total (spent %s)" % (
        d["pack"], _money(d["per_user_cap_usd"]), _money(d["total_cap_usd"]), _money(d["spent_usd"])))


def cmd_sponsors(a):
    d = call("GET", "/v1/account/sponsors")
    lines = ["  %-30s %s  %s each, %s total, spent %s, %d users" % (s["pack"], "on " if s["enabled"] else "off", _money(s["per_user_cap_usd"]),
                                                                    _money(s["total_cap_usd"]), _money(s["spent_usd"]), len(s["users"]))
             for s in d["sponsors"]]
    _out(a, d, "\n".join(lines) or "you sponsor no packs")


def _own_key(a):
    """The provider key to store: from the local vault (--key-name), an environment variable (--key-env) or stdin. Never argv."""
    if a.key_name:
        from . import vault
        v = vault.Vault().get(a.key_name)
        if not v:
            raise LpError("no key named %s in your vault (logicpacks key ls)" % a.key_name)
        return v if isinstance(v, str) else v.decode()
    if a.key_env:
        v = os.environ.get(a.key_env)
        if not v:
            raise LpError("environment variable %s is empty" % a.key_env)
        return v.strip()
    if a.key_stdin:
        return sys.stdin.readline().strip()
    return None


def cmd_pack_key(a):
    if a.off:
        d = call("DELETE", "/v1/account/pack-keys?" + urllib.parse.urlencode({"pack": a.pack}), {"pack": a.pack})
        return _out(a, d, "the key of %s is destroyed on the gateway; calls on it stop now" % a.pack)
    if not a.provider or not a.models or a.per_user is None or a.total is None:
        raise LpError("give --provider, --models a,b, --per-user TOKENS and --total TOKENS (and the key: --key-name, --key-env or --key-stdin)")
    body = {"pack": a.pack, "provider": a.provider, "models": [m.strip() for m in a.models.split(",") if m.strip()],
            "per_user_cap_tokens": a.per_user, "total_cap_tokens": a.total, "key": _own_key(a)}
    if a.per_user_day:
        body["per_user_day_cap_tokens"] = a.per_user_day
    d = call("PUT", "/v1/account/pack-keys", body)
    _out(a, d, "%s: your %s key (%s) answers %s for signed-in users: up to %s tokens each, %s in total (used %s)" % (
        d["pack"], d["provider"], d["key"], ", ".join(d["models"]), d["per_user_cap_tokens"], d["total_cap_tokens"], d["used_tokens"]))


def cmd_pack_keys(a):
    d = call("GET", "/v1/account/pack-keys")
    lines = []
    for k in d["pack_keys"]:
        lines.append("  %-28s %-10s %s  %s  %d of %d tokens, %d calls, %d users" % (
            k["pack"], k["provider"], k["key"] or "destroyed", "on " if k["enabled"] and k["stored"] else "off", k["used_tokens"],
            k["total_cap_tokens"], k["calls"], len(k["users"])))
        lines += ["      @%-24s %d tokens, %d calls" % (u["account"], u["tokens"], u["calls"]) for u in k["users"][:20]]
    _out(a, d, "\n".join(lines) or "you store no pack keys (providers: %s)" % ", ".join(d["providers"]))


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
    x.add_argument("--cap-credits", type=float, help="lifetime spend cap in credits (-1 removes it)")
    x.add_argument("--day-cap-credits", type=float, help="daily spend cap in credits (-1 removes it)")
    x.add_argument("--cap", type=float, help=argparse.SUPPRESS)       # older: the same caps in dollars
    x.add_argument("--day-cap", type=float, help=argparse.SUPPRESS)
    x.add_argument("--account-read", action="store_true", help="a read-only token for the account pack: it reads your balance and usage and cannot call models")
    x.add_argument("--scopes", help="comma list: ai (call models), account:read (read balance and usage)")
    x.add_argument("--account", help="issuers only (the workspace launcher): the token of one of your own accounts, <your-handle>/<id>")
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
    x.add_argument("--per-user-credits", type=float, help="cap per signed-in user, in credits")
    x.add_argument("--total-credits", type=float, help="cap for all users together, in credits")
    x.add_argument("--per-user", type=float, help=argparse.SUPPRESS)   # older: the same caps in dollars
    x.add_argument("--total", type=float, help=argparse.SUPPRESS)
    x.add_argument("--off", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_sponsor)
    x = ss.add_parser("sponsors", help="packs you pay for")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_sponsors)
    if os.environ.get("LP_PACK_KEYS") != "1":
        # `ai pack-key` / `ai pack-keys` (a pack owner's own provider key, stored sealed on the gateway) are held back from
        # the public CLI until the public "your keys stay on your machine" wording has its exception line. Internal testing:
        # LP_PACK_KEYS=1. Usage: ai pack-key <space/pack> --provider openai --key-name|--key-env|--key-stdin --models a,b
        # --per-user TOKENS --total TOKENS | --off ; ai pack-keys
        return
    x = ss.add_parser("pack-key", help="your own provider key answers for signed-in users of your pack, within token caps")
    x.add_argument("pack")
    x.add_argument("--provider")
    x.add_argument("--models", help="comma-separated model ids the key may be used for")
    x.add_argument("--per-user", type=int, help="tokens each signed-in user may use")
    x.add_argument("--total", type=int, help="tokens all users together may use")
    x.add_argument("--per-user-day", type=int)
    x.add_argument("--key-name", help="name of the key in your local vault")
    x.add_argument("--key-env", help="environment variable that holds the key")
    x.add_argument("--key-stdin", action="store_true", help="read the key from the first line of stdin")
    x.add_argument("--off", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_pack_key)
    x = ss.add_parser("pack-keys", help="pack keys you store and who used them")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_pack_keys)
