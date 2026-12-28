"""The web page's bell from Python (the same as `lp notifications`): invites, deploys live or failed.

    lpc.notifications.items(); lpc.notifications.mark_read()
"""
from ._base import Info, NeedsLp, lp_call, mocked

__all__ = ["items", "mark_read"]


def _n():
    try:
        from lp import notifs
    except ImportError:
        raise NeedsLp("notifications need a newer lp (`lp notifications`): pip install -U logicpacks") from None
    return notifs


def items(unread=False):
    if mocked():
        return Info(items=[{"id": 1, "text": "Deploy of demo is live (mock)", "unread": True}], unread=1)
    d = lp_call(_n().items)
    if unread:
        d = dict(d, items=[x for x in d.get("items") or [] if x.get("unread")])
    return Info(d)


def mark_read(upto=None):
    if mocked():
        return Info(unread=0)
    return Info(lp_call(_n().mark_read, upto))
