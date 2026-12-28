"""Access codes from Python (the same as `lp invite codes` / `lp invite redeem`).

    lpc.access.redeem("LP-XXXX-XXXX")    # a founder, plan or event code you got
    lpc.access.codes()                   # the invite codes you can give, and friend invites
"""
from ._base import Info, NeedsLp, lp_call, mocked

__all__ = ["redeem", "codes", "new_invite", "send"]


def _a():
    try:
        from lp import accesscodes
    except ImportError:
        raise NeedsLp("access codes need a newer lp (`lp invite redeem`): pip install -U logicpacks") from None
    return accesscodes


def redeem(code):
    """Use a code you got (founder code, Free plan code, event code). Returns what it gave."""
    if mocked():
        from . import _mock
        return _mock.redeem(code)
    return Info(lp_call(_a().redeem, code))


def codes():
    """Your invite codes (uses left) and friend invites."""
    if mocked():
        return Info(codes=[], note="mock mode")
    return Info(lp_call(_a().codes))


def new_invite():
    """A new friend invite link, when your account has one to give."""
    if mocked():
        return Info(link="https://logicpacks.io/access/?invite=MOCK", note="mock mode")
    return Info(lp_call(_a().new_invite))


def send(email):
    """Mail one of your codes to someone (LogicPacks sends it; nothing else is shared)."""
    if mocked():
        return Info(ok=True, mail=email, note="mock mode: nothing was sent")
    return Info(lp_call(_a().send, email))

