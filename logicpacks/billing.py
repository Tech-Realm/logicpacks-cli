"""Billing from Python: your plan, credits, pools and usage (the same as `lp billing` and the web's Billing page). Reads only, except
move() and always_on(), which change where your own credits go; nothing here pays. Card details are only typed on the payment page.

    lpc.billing()                       # the summary: plan, AI balance, pools, grants
    lpc.billing.status()                # the plan: hours used of the month's, build minutes, the balance with what it is "up to",
                                        # deploy credits, app slots, the included always-on app (lp plan)
    lpc.billing.move(to="gpu", amount=30)   # 30 GPU minutes out of this month's AI share (to="hours": workspace hours); dry_run=True
    lpc.billing.always_on("myapp")      # make myapp the plan's included always-on app
    lpc.billing.usage(days=30, by="model")
    lpc.billing.topup_url()             # the page to add credits or take the plan (opens nothing)
"""
import sys
import types

from ._base import Info, NeedsLp, lp_call, mocked

__all__ = ["summary", "status", "move", "always_on", "usage", "topup_url"]
NEEDS = "this needs a newer lp (`lp billing`): pip install -U logicpacks"


def _b(*names):
    try:
        from lp import billing as B
    except ImportError:
        raise NeedsLp(NEEDS) from None
    for n in names:
        if not hasattr(B, n):
            raise NeedsLp("billing.%s needs a newer lp: pip install -U logicpacks" % n)
    return B


def _m():
    from . import _mock
    return _mock


def summary():
    """Plan, AI balance (pay as you go, plan usage), compute and GPU credit pools, grants. A part that cannot be read says why."""
    if mocked():
        return _m().bill_summary()
    return Info(lp_call(_b("summary").summary))


def _plan():
    try:
        from lp import plan
    except ImportError:
        raise NeedsLp("plan items need a newer lp (`lp plan`): pip install -U logicpacks") from None
    return plan


def status():
    """The plan at a glance (lp.plan.status, the web's Billing numbers): hours {used, of}, build_minutes {used, of}, balance
    {left_pct, parts: [{key, name, left, up_to}], or}, deploy_credits, apps {used, of, always_on_included}. A part that can't
    be read is listed in errors."""
    if mocked():
        return _m().plan_status()
    return Info(lp_call(_plan().status))


def move(to, amount=None, units=None, dry_run=False):
    """Move part of this month's AI share to "gpu" (amount = GPU minutes) or "hours" (amount = workspace hours), the web's
    "Move to GPU or workspace hours". units= moves pool units as they are. dry_run=True: only the split it would send. Pays nothing."""
    if to not in ("gpu", "hours"):
        from ._base import Error
        raise Error('to must be "gpu" or "hours"')
    if mocked():
        return _m().plan_move(to, amount, units, dry_run)
    P = _plan()
    return Info(lp_call(P.plan_move if dry_run else P.move, to, amount, units))


def always_on(app, included=True):
    """Make `app` the plan's included always-on app; the one that was goes back to sleeping when idle (lp.plan.always_on)."""
    if not included:
        from ._base import Error
        raise Error("only the included always-on app is switched here: name the app that should have it")
    if mocked():
        return _m().plan_always_on(app)
    return Info(lp_call(_plan().always_on, app))


def usage(days=30, by="day"):
    """AI usage per day, model or pack."""
    if mocked():
        return Info(days=days, by=by, rows=[], note="mock mode")
    return Info(lp_call(_b("usage").usage, days, by))


def topup_url():
    """The page where credits are added or the plan is taken (in your browser; nothing is paid from here)."""
    if mocked():
        return "https://logicpacks.io/access/?credits=1"
    return _b("topup_url").topup_url()


class _Callable(types.ModuleType):
    def __call__(self):
        return summary()


sys.modules[__name__].__class__ = _Callable
