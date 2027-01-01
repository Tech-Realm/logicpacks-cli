"""`lp billing`: your plan, balance and usage, and the top-up page. Card details are only ever typed on the payment page in your
browser: never here.

    lp billing                  plan, AI balance (pay as you go, plan usage), compute and GPU credits, this month's use
    lp billing usage [--days 30] [--by day|model|pack]
    lp billing topup            opens the Billing page (add credits, $1 plan) in your browser; --print only shows the link

Print-free: summary() -> dict, usage(days, by) -> dict, topup_url() -> str.
"""
import json
import urllib.parse
import webbrowser

from .util import LpError

BILLING_URL = "https://logicpacks.io/m?view=billing"
TOPUP_MIN, TOPUP_MAX = 5, 500     # dollars, the payment page's range


def _part(f):
    try:
        return f(), None
    except LpError as e:
        return None, str(e)
    except Exception as e:      # one part failing must not hide the others
        return None, "%s" % e


def _ai_part():
    from . import aiapi
    c = aiapi.check()
    keep = ("plan", "balance_usd", "payg", "market", "buckets", "ai_locked", "upgrade_url", "message", "enabled")
    return {k: c.get(k) for k in keep if k in c}


def _launcher_part():
    from . import webapi
    return webapi.call("billing")


def summary():
    """Everything Billing shows, from the gateway (AI) and the launcher (compute, GPU, grants). Missing parts carry an error."""
    from . import money
    ai, ai_err = _part(_ai_part)
    ws, ws_err = _part(_launcher_part)
    out = {"topup_url": BILLING_URL}
    if ai is not None:
        bal = ai.get("balance_usd")
        out["ai"] = dict(ai, balance_credits=round(money.credits(bal), 2) if isinstance(bal, (int, float)) else None)
        pg = ai.get("payg") or {}
        if isinstance(pg.get("left_usd"), (int, float)):
            out["ai"]["payg_left_credits"] = round(money.credits(pg["left_usd"]), 2)
    else:
        out["ai_error"] = ai_err
    if ws is not None:
        out["account"] = {k: ws.get(k) for k in ("handle", "tier", "kind", "signed_in", "usage", "monthly", "limits") if k in ws}
        out["pools"] = ws.get("pools") or []
        out["grants"] = (ws.get("grants") or [])[:20]
    else:
        out["account_error"] = ws_err
    if ai is None and ws is None:
        why = str(ai_err or ws_err or "").strip().splitlines()
        # its first line only: the grant and "Subscription" lines after "Sign in first" read as if they were the billing (r3-billing-cli-signin-messages)
        raise LpError("billing could not be read: %s" % (why[0] if why else "no answer"))
    return out


def usage(days=30, by="day"):
    """AI usage per day, model or pack (the gateway's account log). Needs a sign-in that may read the account."""
    from . import credits
    q = urllib.parse.urlencode({"by": by, "days": int(days)})
    return credits.call("GET", "/v1/account/usage?" + q)


def topup_url():
    return BILLING_URL


def topup(open_browser=True):
    url = topup_url()
    opened = False
    if open_browser:
        try:
            opened = bool(webbrowser.open(url))
        except Exception:
            opened = False
    return {"url": url, "opened": opened, "note": "Pay on that page in your browser. lp never asks for card details."}


# ------------------------------------------------------------------ CLI
def _text(d):
    lines = []
    acc = d.get("account") or {}
    ai = d.get("ai") or {}
    if acc:
        lines.append("@%s  plan %s" % (acc.get("handle"), acc.get("tier")))
    if ai:
        if ai.get("balance_credits") is not None:
            lines.append("AI balance       %s credits" % ai["balance_credits"])
        if ai.get("payg_left_credits") is not None:
            lines.append("pay as you go    %s credits left" % ai["payg_left_credits"])
        m = ai.get("market") or {}
        if isinstance(m, dict) and m.get("left_pct") is not None:
            lines.append("plan AI usage    %s%% left" % m["left_pct"])
        if ai.get("ai_locked"):
            lines.append("AI needs a plan or credits: %s" % (ai.get("upgrade_url") or d["topup_url"]))
    elif d.get("ai_error"):
        lines.append("AI balance: not readable here (%s)" % d["ai_error"])
    for p in d.get("pools") or []:
        lines.append("%-16s %s credits left (received %s, used %s)" % (p.get("name"), p.get("left"), p.get("received"), p.get("used")))
    if d.get("account_error"):
        lines.append("compute and GPU credits: %s" % d["account_error"])
    mo = acc.get("monthly") if isinstance(acc.get("monthly"), dict) else None
    if mo:
        lines.append("this month       %s" % ", ".join("%s %s" % (k, v) for k, v in mo.items() if isinstance(v, (int, float, str)))[:200])
    lines.append("add credits / plan: lp billing topup  (%s)" % d["topup_url"])
    return "\n".join(lines)


def cmd_billing(a):
    act = a.action or "show"
    if act == "move":
        if not a.to:
            raise LpError("lp billing move --to gpu|hours AMOUNT [--yes]")
        from . import plan
        a.plan_cmd = "move"
        return plan.cmd(a)
    if act == "show":
        d = summary()
        text = _text(d)
    elif act == "usage":
        if not 1 <= a.days <= 365:
            raise LpError("--days is 1-365 (got %d)" % a.days, code=2)
        d = usage(a.days, a.by)
        rows = d.get("usage") or []
        text = "\n".join("%-28s %5s calls  %9s in  %9s out" % (r.get(a.by), r.get("calls"), r.get("tokens_in"), r.get("tokens_out"))
                         for r in rows) or "no AI usage in the last %d days" % a.days
    elif act == "topup":
        if a.amount is not None and not TOPUP_MIN <= a.amount <= TOPUP_MAX:     # 3 and 600 were taken without a word (r3-billing-cli-signin-messages)
            raise LpError("a top-up is $%d-$%d (got $%g); the amount is picked on the Billing page. Nothing was opened." % (TOPUP_MIN, TOPUP_MAX, a.amount), code=2)
        d = topup(open_browser=not a.print_only)
        text = ("opened %s in your browser. %s" if d["opened"] else "open this in your browser: %s\n%s") % (d["url"], d["note"])
    else:
        raise LpError("lp billing [usage | topup]")
    if a.json:
        print(json.dumps(d, indent=2, default=str))
    else:
        print(text)
    return 0


def add_parsers(sub):
    x = sub.add_parser("billing", help="plan, balance, usage, and the top-up page in your browser (no card details in lp, ever): billing | usage | topup",
                       description="show (default): plan, AI balance, compute and GPU credits. usage: AI use per day, model or pack. "
                                   "topup [AMOUNT]: opens the Billing page ($%d-$%d, picked there). move AMOUNT --to gpu|hours: move "
                                   "this month's unused AI share." % (TOPUP_MIN, TOPUP_MAX))
    x.add_argument("action", nargs="?", choices=["show", "usage", "topup", "move"], default="show", help="show | usage | topup | move")
    x.add_argument("amount", nargs="?", type=float, help="move: GPU minutes (--to gpu) or workspace hours (--to hours); topup: dollars (%d-%d)" % (TOPUP_MIN, TOPUP_MAX))
    x.add_argument("--to", choices=["gpu", "hours"], help="move: where to")
    x.add_argument("--units", type=int, help="move: pool units as they are")
    x.add_argument("--yes", action="store_true", help="move: don't ask first")
    x.add_argument("--days", type=int, default=30, help="usage: the last N days (1-365, default 30)")
    x.add_argument("--by", choices=["day", "model", "pack"], default="day", help="usage: one row per day, model or pack")
    x.add_argument("--print", dest="print_only", action="store_true", help="topup: only print the link")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_billing)
