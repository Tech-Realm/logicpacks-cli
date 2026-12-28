"""Credits and billing for the SDK. Reads only; nothing here spends or pays."""
from ._base import Info, mocked


def credits():
    """What you have left: AI (dollars of AI use, or your plan's share), GPU credits and workspace/app compute credits.
    Each part is read on its own; one that cannot be read says why instead of failing the rest."""
    out = Info()
    if mocked():
        from ._base import STATE
        op = STATE["mock_ai"]
        out.update(ai_usd=round(op.balance, 4) if op else None, gpu_credits=_mock().gpu_credits, compute_credits=120, note="mock mode")
        return out
    from lp import aiapi
    try:
        d = aiapi.check()
        out["ai_usd"] = d.get("balance_usd")
        al = d.get("allowance") if isinstance(d.get("allowance"), dict) else {}
        for k in ("tokens_left", "left_pct", "plan"):
            if d.get(k) is not None or al.get(k) is not None:
                out["ai_" + k] = d.get(k) if d.get(k) is not None else al.get(k)
    except Exception as e:   # noqa: BLE001
        out["ai"] = "not readable: %s" % str(e).splitlines()[0][:160]
    try:
        from lp import gpu_session
        out["gpu_credits"] = gpu_session._api("GET", "/credits").get("balance")
    except Exception as e:   # noqa: BLE001
        out["gpu"] = "not readable: %s" % str(e).splitlines()[0][:160]
    try:
        from lp.machine import hosted
        c = hosted.call("GET", "/credits", timeout=30)
        out["compute_credits"] = c.get("balance")
        out["compute_tier"] = c.get("tier")
    except Exception as e:   # noqa: BLE001
        out["compute"] = "not readable: %s" % str(e).splitlines()[0][:160]
    return out


def _mock():
    from . import _mock
    return _mock.STATE
