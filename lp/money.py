"""People see credits and tokens, never dollars.

Credits are the unit of the launcher and of the GPU commands. AI balances also show as tokens
at TOKENS_PER_USD (the rate logicpacks.io/access and lp agent use). Dollars are shown only when asked for explicitly:
LP_MONEY=usd (operators). Inside a workspace lpws sets LP_MONEY=credits; credits are also the default everywhere else.

--json keeps every field scripts read, except dollar fields, which are swapped for credit fields unless LP_MONEY=usd:
  <x>_usd -> <x>_credits, <x>_usd_h -> <x>_credits_h, dph -> credits_per_hour, usd_equivalent and multiplier dropped.
"""
import os

CREDIT_USD = 0.01
TOKENS_PER_USD = 450000


def usd():
    """Dollars only for an explicit LP_MONEY=usd (operators)."""
    return (os.environ.get("LP_MONEY") or "").strip().lower() in ("usd", "dollars", "$")


def credits(v):
    return float(v or 0) / CREDIT_USD


def per_hour(row, which):
    """Credits per hour of a price row: 'median' or 'lowest'. Older servers send dollars only. None when it has no price."""
    v = row.get(which + "_credits_h")
    if v is not None:
        return float(v)
    v = row.get(which + "_usd_h")
    return None if v is None else credits(v)


def cr(v, unit=""):
    """'12.5 credits' style text for a dollar amount."""
    n = credits(v)
    if n == 0:
        s = "0"
    elif abs(n) >= 100:
        s = "{:,.0f}".format(n)
    elif abs(n) >= 1:
        s = ("%.1f" % n).rstrip("0").rstrip(".")
    else:
        s = ("%.2f" % n).rstrip("0").rstrip(".") or "0"
    return "%s credit%s%s" % (s, "" if s == "1" else "s", unit)


def money(v, unit=""):
    """Text for a dollar amount: credits, or dollars for LP_MONEY=usd."""
    if usd():
        return "$%.4f%s" % (float(v or 0), unit)
    return cr(v, unit)


def tokens(v):
    return int(max(0.0, float(v or 0)) * TOKENS_PER_USD)


DROP = ("usd_equivalent", "multiplier")


def _rename(k):
    if k == "dph":
        return "credits_per_hour"
    if k.endswith("_usd_h"):
        return k[:-6] + "_credits_h"
    if k.endswith("_usd"):
        return k[:-4] + "_credits"
    if k.startswith("usd_"):
        return "credits_" + k[4:]
    if k == "price_usd":
        return "price_credits"
    return None


def _conv(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return round(credits(v), 4)
    if isinstance(v, str):
        try:
            return round(credits(float(v)), 4)
        except ValueError:
            return v
    if isinstance(v, dict):
        return {k: _conv(x) for k, x in v.items()}
    return v


def scrub(obj):
    """The --json object for people: dollar fields replaced by credit fields (nothing else changes). LP_MONEY=usd: as is."""
    if usd():
        return obj
    if isinstance(obj, list):
        return [scrub(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out = {}
    for k, v in obj.items():
        if k in DROP:
            continue
        nk = _rename(k)
        if nk:
            if nk not in obj:
                out[nk] = _conv(v)
            continue
        out[k] = scrub(v)
    return out
