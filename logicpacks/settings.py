"""Your LogicPacks preferences (the same as `lp settings` and Settings on the web): model, approval, theme, notifications,
telemetry, day_credits.

    lpc.settings.get()
    lpc.settings.set(model="mistral-5-nano", day_credits=200)
    lpc.settings.unset("day_credits")
"""
from ._base import Info, NeedsLp, lp_call, mocked

__all__ = ["get", "set", "unset"]
_MOCK = {}


def _s():
    try:
        from lp import settings
    except ImportError:
        raise NeedsLp("settings need a newer lp (`lp settings`): pip install -U logicpacks") from None
    return settings


def get():
    if mocked():
        return Info(dict({"model": "gpt-oss-20b", "approval": "ask", "theme": "system"}, **_MOCK))
    return Info(lp_call(_s().get))


def set(here=False, **changes):
    """Change preferences for your account (here=True: only this folder)."""
    if mocked():
        _MOCK.update(changes)
        return get()
    return Info(lp_call(_s().put, changes, here) or {})


def unset(*names, here=False):
    if mocked():
        for n in names:
            _MOCK.pop(n, None)
        return get()
    return Info(lp_call(_s().unset, list(names), here) or {})
