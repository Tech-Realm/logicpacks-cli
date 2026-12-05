"""Spend safety. Every paid rental goes through check_rent() before any money moves.

Rules (all mandatory, no flag skips them):
  * per-machine $/h ceiling: --max-price (default config max_price_usd_h), never above hard_max_price_usd_h
  * per-machine lifetime: --max-hours (default max_hours), never above hard_max_hours; the machine destroys
    itself at the deadline (on-box guard) and the local reaper destroys it too
  * daily cap: today's accrued spend + worst case of live machines + worst case of the new one <= daily_cap_usd
  * credit floor: Vast credit - worst case of the new machine >= credit_floor_usd (default $5)
  * idle: no CPU/GPU/network activity, or no lp heartbeat (and no lp-tracked job) for idle_minutes -> destroy
"""
from ..util import LpError
from . import store


class SpendRefused(LpError):
    def __init__(self, msg):
        super().__init__("spend guard: " + msg, code=4)


def limits(max_price=None, max_hours=None, cfg=None):
    cfg = cfg or store.config()
    mp = float(max_price) if max_price is not None else float(cfg["max_price_usd_h"])
    mh = float(max_hours) if max_hours is not None else float(cfg["max_hours"])
    if mp <= 0:
        raise SpendRefused("--max-price must be > 0")
    if mh <= 0:
        raise SpendRefused("--max-hours must be > 0")
    if mp > float(cfg["hard_max_price_usd_h"]):
        raise SpendRefused("--max-price $%.2f/h is above the hard ceiling $%.2f/h (only the owner can raise it)"
                           % (mp, cfg["hard_max_price_usd_h"]))
    if mh > float(cfg["hard_max_hours"]):
        raise SpendRefused("--max-hours %.1f is above the hard ceiling %.1f h (only the owner can raise it)"
                           % (mh, cfg["hard_max_hours"]))
    return mp, mh


def check_rent(dph, max_price, max_hours, credit=None, cfg=None, now=None):
    """Raise SpendRefused unless renting a machine at `dph` for up to `max_hours` is within every cap.
    Returns a dict describing the decision (logged to the ledger by the caller)."""
    cfg = cfg or store.config()
    dph = float(dph)
    if dph > max_price + 1e-9:
        raise SpendRefused("offer $%.3f/h is above --max-price $%.3f/h" % (dph, max_price))
    worst = dph * max_hours
    spent = store.spent_today(now)
    committed = store.committed_today(now)
    cap = float(cfg["daily_cap_usd"])
    if spent + committed + worst > cap + 1e-9:
        raise SpendRefused("daily cap $%.2f: spent today $%.2f + live machines worst case $%.2f + this one $%.2f "
                           "(%.3f $/h x %.1f h) = $%.2f. Use a shorter --max-hours, a cheaper GPU, or ask the owner."
                           % (cap, spent, committed, worst, dph, max_hours, spent + committed + worst))
    floor = float(cfg["credit_floor_usd"])
    if credit is not None:
        if float(credit) - worst < floor - 1e-9:
            raise SpendRefused("Vast credit $%.2f minus this machine's worst case $%.2f would go below the $%.2f floor"
                               % (float(credit), worst, floor))
    return {"dph": dph, "max_hours": max_hours, "worst_case_usd": round(worst, 4), "spent_today_usd": round(spent, 4),
            "committed_today_usd": round(committed, 4), "daily_cap_usd": cap, "credit_usd": credit, "credit_floor_usd": floor}
