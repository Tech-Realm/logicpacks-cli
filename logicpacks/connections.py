"""lpc.connections: what this computer is connected to (Cloudflare, GitHub, a GPU provider, AI keys, LogicPacks). List only:
no secret, no key piece, no token is ever in it.

    lpc.connections()          # a table: name, connected, account, how
    lpc.connections.ls()       # the same

Connect with `lpc connect cloudflare|github` (or `lp cloudflare login`, `gh auth login`), keys with lpc.keys.add_own(...).
"""
import shutil
import subprocess
import sys
import types

from ._base import Info, Table, mocked
from . import _lpc

__all__ = ["ls"]


class Connections(Table):
    columns = ["name", "connected", "account", "how"]


def _cloudflare():
    try:
        from lp import cflogin
        s = cflogin.status() or {}
    except Exception as e:      # noqa: BLE001 - a status that fails is "not known", never a crash
        return Info(name="cloudflare", connected=False, account=None, how="could not read (%s)" % type(e).__name__)
    acc = s.get("account") or {}
    st = s.get("state")
    return Info(name="cloudflare", connected=st == "connected", account=acc.get("name") if isinstance(acc, dict) else None,
                how="wrangler sign-in on this computer" if st == "connected" else ("signing in" if st == "waiting" else "lp cloudflare login"))


def _github():
    if not shutil.which("gh"):
        return Info(name="github", connected=False, account=None, how="install the GitHub CLI, then gh auth login")
    try:
        p = subprocess.run(["gh", "api", "user", "-q", ".login"], capture_output=True, text=True, timeout=10,
                           env={**__import__("os").environ, "GH_PROMPT_DISABLED": "1"})
    except Exception:          # noqa: BLE001
        return Info(name="github", connected=False, account=None, how="gh did not answer")
    login = (p.stdout or "").strip()
    if p.returncode == 0 and login:
        return Info(name="github", connected=True, account=login, how="gh sign-in on this computer")
    return Info(name="github", connected=False, account=None, how="gh auth login")


def _vast():
    try:
        from lp.machine import core, store
        on = core._vast_configured()
        allowed = bool(store.config().get("allow_rent"))
    except Exception:          # noqa: BLE001
        on, allowed = False, False
    how = ("your Vast key in this computer's vault" + ("" if allowed else "; renting is off: logicpacks machine config allow_rent true")) if on \
        else "logicpacks key add VAST_API_KEY --provider vast --hosts console.vast.ai"
    return Info(name="vast (GPUs)", connected=on, account=None, how=how)


def _ai_keys():
    rows = []
    try:
        from lp import ownproviders as op
        have = op.local_keys()
        for prov, x in op.PROVIDERS.items():
            if x["vault"] in have:
                rows.append(Info(name="%s key" % x["label"], connected=True, account=None, how="own key in this computer's vault"))
        for n in op.endpoints():
            if op.vault_name(op.CUSTOM, n) in have:
                rows.append(Info(name="%s (custom endpoint)" % n, connected=True, account=None, how="own key in this computer's vault"))
    except Exception:          # noqa: BLE001
        pass
    return rows


def _logicpacks():
    up, signed = _lpc.api_up(), _lpc.signed_in()
    how = "credits on" if up and signed else ("the LogicPacks API does not answer: own keys only" if not up else "lpc.login() for credits")
    return Info(name="logicpacks", connected=up and signed, account=None, how=how)


def ls():
    """What this computer is connected to. Never a secret."""
    if mocked():
        from . import _mock
        return Connections(Info(r) for r in _mock.connections())
    f = _lpc.impl("connect", "list")
    if f:
        rows = [Info({k: r.get(k) for k in ("name", "connected", "account", "how")}) for r in f()]
        return Connections(rows + _ai_keys() + [_logicpacks()])
    from ._adapters import conn_rows
    rows = conn_rows()                                   # M6's lpc connect records (lp/conn.py) when it is in this package
    if rows is not None:
        return Connections([Info(r) for r in rows] + [_vast()] + _ai_keys() + [_logicpacks()])
    return Connections([_cloudflare(), _github(), _vast()] + _ai_keys() + [_logicpacks()])


class _Callable(types.ModuleType):
    def __call__(self):
        return ls()


sys.modules[__name__].__class__ = _Callable
