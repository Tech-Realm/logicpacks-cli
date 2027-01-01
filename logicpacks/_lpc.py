"""The bridge between the SDK and the lpc command's own modules, and the "is the LogicPacks API answering" check.

lpc is local-first: every call works on this computer with the person's own keys and logins (OpenAI/Anthropic/... keys, a Vast key,
wrangler, gh). LogicPacks credits light up by themselves when the LogicPacks API answers; nothing here assumes it does.

The lpc command's modules (lp/lpc/*.py) are written by other milestones. The SDK calls them through impl(), so it picks each one
up as soon as it is in the package, and uses its own fallback (or raises NotYet) until then. The interface the SDK expects:

    lp.lpc.servers.ensure(folder, kind) / pair_link / stop (landed, M0): lpc.open uses it for every kind it registers (code, hub);
        a kind it does not have yet (creative until M4 registers m70) runs through the SDK's own fallback
    lp.lpc.hub.open(path, kind, browser=False) -> {url, kind, root, pid, port, reused}   optional override hook
    lp.lpc.gpu.rent(gpu, minutes=60, max_usd=None, provider=None) -> obj with id, gpu, provider, dph and
        run(cmd) -> exit code, ssh_argv() -> [argv], cost_usd() -> float, stop() -> {cost_usd}                        M5
    lp.lpc.deploy.deploy(path, app=None, target=None) -> {url, target, app}                                         M6
    lp.lpc.push.push(path, repo=None, private=True, message=None) -> {url, repo, branch, created}                   M6
    lp.lpc.connect.list() -> [{name, connected, account, how}]      (never a secret)                                M6
    lp.lpc.share.share(path, role="viewer", domain=None) -> {url, mode: "named"|"quick"|"domain", note, stop()}     M7
    lp.lpc.gen.image(prompt, model=None, size=None, out=None) -> {path | data, model, paid_by, charged_usd}         M4
    lp.lpc.gen.video(prompt, model=None, seconds=None, out=None) -> the same
    lp.lpc.api.up() -> bool                                                                                         M12
    lp.lpc.account.credentials(feature) -> Credentials(route "own"|"credits"|"none", why, signed_in, api, credits_left, ...)
        the one own-vs-credits rule (release-window/lpc-account.md, M14a); used when present, the checks below until then
"""
import importlib
import os
import time

from ._base import NotYet, mocked

WHO = {"hub": "M0/M2 (lpc hub)", "gpu": "M5 (lpc gpu)", "deploy": "M6 (lpc deploy)", "push": "M6 (lpc push)", "connect": "M6 (lpc connect)",
       "share": "M7 (lpc share)", "gen": "M4 (lpc gen)", "api": "M12 (the LogicPacks API)"}
_API = {"at": 0.0, "up": None}
API_TTL = 60          # seconds a yes/no about the API is kept in this process


def impl(mod, fn):
    """lp.lpc.<mod>.<fn> when that module is in this package, else None. Mock mode never uses them (the SDK's stand-ins answer)."""
    if mocked():
        return None
    try:
        m = importlib.import_module("lp.lpc." + mod)
    except ImportError:
        return None
    f = getattr(m, fn, None)
    return f if callable(f) else None


def not_yet(mod, what):
    return NotYet("%s is not in this version of logicpacks yet: it comes with %s. Nothing was started or charged." % (what, WHO.get(mod, mod)),
                  waiting_on=WHO.get(mod, mod))


def api_up(fresh=False):
    """True when the LogicPacks API answers (a free GET of /v1/health, 2 s at most, the answer kept a minute).
    LOGICPACKS_API=off (or on) settles it without asking. Mock mode: what the stand-in says (lpc.mock_api(up))."""
    if mocked():
        from . import _mock
        return bool(_mock.STATE.get("api_up", True))
    force = os.environ.get("LOGICPACKS_API", "").strip().lower()
    if force in ("off", "0", "no", "down", "false"):
        return False
    if force in ("on", "1", "yes", "up", "true"):
        return True
    f = impl("api", "available") or impl("api", "up")
    if f:
        try:
            v = f()
        except Exception:
            v = False
        if v is not None:          # None: not probed yet, so ask below
            return bool(v)
    if not fresh and _API["up"] is not None and time.time() - _API["at"] < API_TTL:
        return _API["up"]
    up = False
    try:
        import urllib.request
        from lp import util
        req = urllib.request.Request(util.registry_url() + "/v1/health", headers={"User-Agent": "logicpacks-sdk"})
        with urllib.request.urlopen(req, timeout=2) as r:
            up = 200 <= r.status < 300
    except Exception:
        up = False
    _API.update(at=time.time(), up=up)
    return up


def signed_in():
    """A LogicPacks key is here (LOGICPACKS_API_KEY, this workspace's key or `lp login`'s). Says nothing about whether the API answers."""
    if mocked():
        return True
    if os.environ.get("LOGICPACKS_API_KEY"):
        return True
    try:
        from lp import lplogin
        return bool(lplogin.in_machine() or lplogin.stored_key())
    except Exception:
        return False


def credits_on(feature=None):
    """LogicPacks credits can be used right now: the API answers and this computer is signed in. With the account contract
    (lp.lpc.account) and a feature: its credentials say whether credits can serve it (signed in, API not down, credits not 0)."""
    if feature and not mocked():
        c = credentials(feature)
        if c is not None:
            return bool(getattr(c, "signed_in", False)) and getattr(c, "api", None) is not False and getattr(c, "credits_left", None) != 0
    return signed_in() and api_up()


def status(fresh=False):
    """Is the LogicPacks API answering, is this computer signed in, can credits be used. One free GET at most; changes nothing."""
    from ._base import Info
    up = api_up(fresh)
    signed = signed_in()
    return Info(api="answers" if up else "does not answer", signed_in=signed, credits="on" if up and signed else "off",
                works_without_it="own keys (lpc.ai, lpc.gen), local workspaces (lpc.open), your Vast / Cloudflare / GitHub")


# ------------------------------------------------------------------ the account contract (M14a, release-window/lpc-account.md)
def credentials(feature):
    """lp.lpc.account.credentials(feature) when it is in this package (the ONE place lpc reads keys and routes own vs credits), else None.
    feature: chat | agent | gen | image | video | studio | gpu | share | deploy. Never blocks on the network."""
    f = impl("account", "credentials")
    if not f:
        return None
    try:
        return f(feature)
    except Exception:          # noqa: BLE001 - a broken account file must not break own-key calls; the SDK's own checks take over
        return None


def route(feature):
    """("own" | "credits" | "none", why) from the account contract, or (None, None) when it is not in this package yet."""
    c = credentials(feature)
    if c is None:
        return None, None
    return getattr(c, "route", None), getattr(c, "why", None)
