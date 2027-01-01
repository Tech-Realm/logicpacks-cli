"""`lp models`: the models your account can use now, with prices and badges, and the default for lp agent, ask, chat,
image and video.

    lp models                         chat, image and video models (Default and Smarter first; Priority ones only on accounts that have them)
    lp models --kind image
    lp models use smarter             your account's default (the web's Settings shows it too)
    lp models use gpt-oss-20b --here  this folder only (.logicpacks/settings.json)
    lp models --refresh               also ask your own keys' providers again (their lists are kept a day)
    lp models use own:openai/gpt-5-mini   a model of your own key (lp keys own add openai): lp ask/chat call OpenAI directly

"Your own keys" is its own section: the models your own provider keys open (own:<provider>/<model>), billed to your own
provider account, 0 credits.

Badges: Default and Smarter (the plan's own models, no per-token price), Priority (only for accounts on the Priority list),
own key (your own provider key pays), PAYG (a pay-as-you-go list price). Prices are in credits (1 credit = 0.01).
Print-free: listing(kind) -> [{id, label, kind, badges, price, ...}], own_listing(refresh) -> [{id, provider, model, ...}],
use(name, here) -> {...}.
"""
import json

from .util import LpError, scrub_keys, term_safe

PLAN_LABELS = ("default", "smarter")


def _ai():
    from . import aiapi
    return aiapi


def _cr(usd):
    return round(float(usd) / 0.01, 4)


def _price(m):
    if m.get("own_key"):
        return {"text": "your own key", "credits": None}
    if m.get("pack_key"):
        return {"text": "the pack owner's key", "credits": None}
    pg, pu = m.get("payg_usd"), m.get("price_usd") or {}
    if m["kind"] == "chat":
        src = pg if isinstance(pg, dict) and isinstance(pg.get("in"), (int, float)) else pu
        if isinstance(src.get("in"), (int, float)):
            c = {"in_per_1k": _cr(src["in"] / 1000), "out_per_1k": _cr(src.get("out", 0) / 1000)}
            return {"text": "in %s / out %s credits per 1k tokens" % (c["in_per_1k"], c["out_per_1k"]), "credits": c}
        if m.get("left_pct") is not None:
            return {"text": "plan usage (%s%% left)" % m["left_pct"], "credits": None}
        return {"text": "plan usage", "credits": None}
    src = {k: v for k, v in ((pg or {}) if isinstance(pg, dict) else {}).items() if isinstance(v, (int, float))} or \
        {k: v for k, v in pu.items() if isinstance(v, (int, float))}
    c = {k: _cr(v) for k, v in src.items()}
    per = "a second" if m.get("unit") == "second" else "each"
    return {"text": ", ".join("%s %s" % (k, v) for k, v in sorted(c.items(), key=lambda kv: kv[1])) + " credits " + per if c else "-",
            "credits": c}


def badges(m):
    b = []
    lab = (m.get("label") or "").lower()
    if lab in PLAN_LABELS:
        b.append(m["label"])
    if m.get("priority"):
        b.append("Priority")
    if m.get("own_key"):
        b.append("own key")
    if m.get("payg_usd"):
        b.append("PAYG")
    if not m.get("available", True):
        b.append("not available now")
    return b


def current():
    """The chat model lp ask / lp chat would use now (what * marks): the saved one when this account can use it, else the one they
    move on to (aiapi.default_chat from the usable models). The saved setting alone can name a model the account can't use."""
    from . import chatcmd, settings
    try:
        want = chatcmd.model_for(None)
        if str(want).startswith("own:") or want in _ai().gateway().usable():
            return want
        return _ai().default_chat(chatcmd.PREFER)
    except LpError:
        return settings.default_model()


def listing(kind=None):
    cur = current()
    rows = []
    for m in _ai().models(kind, refresh=True):
        if m["kind"] not in ("chat", "image", "video"):
            continue
        p = _price(m)
        rows.append({"id": m["id"], "label": m.get("label") or "", "kind": m["kind"], "badges": badges(m), "price": p["text"],
                     "credits": p["credits"], "vision": m.get("vision"), "available": m.get("available", True),
                     "default": m["kind"] == "chat" and cur in (m["id"], m.get("label"))})
    order = {"chat": 0, "image": 1, "video": 2}
    rows.sort(key=lambda r: (order[r["kind"]], (r["label"] or "").lower() not in PLAN_LABELS, (r["label"] or "").lower() != "default"))
    return rows


def own_listing(refresh=False):
    """The models of your own keys on this computer (lp/ownproviders.py; a provider that fails shows its error)."""
    from . import ownproviders, settings
    cur = settings.default_model()
    return [dict(m, badges=["own key"], price="your own key (0 credits)", default=m["id"] == cur) for m in ownproviders.models(refresh)]


def use(name, here=False):
    """Make `name` (an id or a label like Smarter, or own:<provider>/<model>) the default chat model, for the account or this folder."""
    from . import settings
    if str(name).startswith("own:"):
        from . import ownproviders
        prov, _ = ownproviders.split(name)
        if prov not in ownproviders.PROVIDERS and prov not in ownproviders.endpoints():
            raise LpError("no own key for %s here (%s)" % (prov, "lp keys own add %s" % prov if prov in ownproviders.PROVIDERS else
                                                             "an endpoint of your own: lp keys own add custom --name %s --base-url URL" % prov))
        d = settings.put({"model": name}, here=here)
        return dict(d, model=name)
    try:
        mid = _ai().resolve(name, "chat")
    except LpError as e:
        raise LpError("%s (lp models lists what this account can use)" % e)
    d = settings.put({"model": mid}, here=here)
    return dict(d, model=mid)


def cmd_models(a):
    if getattr(a, "action", None) == "use":
        if not a.name:
            raise LpError("lp models use <model> [--here]")
        d = use(a.name, a.here)
        if a.json:
            print(json.dumps(d, indent=2))
        else:
            print("default model: %s (%s)" % (d["model"], {"folder": "this folder", "computer": "this computer, where your key is"}.get(d["saved"], "your account; the web shows it too")))
        return 0
    rows, gw_err = [], None
    try:
        rows = listing(a.kind)
    except LpError as e:
        gw_err = e
    own = []
    if a.kind in (None, "chat"):
        try:
            own = own_listing(getattr(a, "refresh", False))
        except LpError:
            own = []
    if gw_err is not None and not own:
        raise gw_err
    why = {}
    if gw_err is None:
        try:
            why = _ai().why_locked()
        except Exception:
            pass
    if a.json:
        d = {"models": rows, "own": own, "notes": why}
        if gw_err is not None:
            d["error"] = str(gw_err)
        print(json.dumps(d, indent=2))
        return 0
    if gw_err is not None:
        print(term_safe("LogicPacks models: %s" % gw_err))
    for r in rows:
        print(term_safe("%s %-26s %-6s %-30s %s" % ("*" if r["default"] else " ", r["id"], r["kind"], ", ".join(r["badges"])[:30], r["price"])))
    if why.get("ai_locked") or why.get("chat_locked"):
        print("Default and Smarter come with a plan: %s" % (why.get("upgrade_url") or "https://logicpacks.io/access"))
    if own:
        print("\nYour own keys (straight from this computer to the provider, 0 credits; lp keys own):")
        for r in own:
            if r.get("error"):
                print(term_safe("  %-26s %s" % (r["provider"], scrub_keys(r["error"]))))
            else:
                print(term_safe("%s %-26s %-6s %s" % ("*" if r["default"] else " ", r["id"], r["kind"], r["price"])))
    print("* = your default for lp agent, ask and chat (lp models use NAME)")
    return 0


def add_parsers(sub):
    x = sub.add_parser("models", help="models with prices and badges (Default, Smarter, Priority, own key); models use NAME sets your default")
    x.add_argument("action", nargs="?", choices=["ls", "use"], default="ls")
    x.add_argument("name", nargs="?")
    x.add_argument("--kind", choices=["chat", "image", "video"])
    x.add_argument("--here", action="store_true", help="with use: this folder only")
    x.add_argument("--refresh", action="store_true", help="ask your own keys' providers for their models again")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_models)
