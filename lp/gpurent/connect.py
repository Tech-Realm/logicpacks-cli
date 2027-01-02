"""`lpc connect vast|runpod|lambda|tensordock` (also `lpc gpu connect ...`): store the user's own GPU provider key in the local
vault (lp/vault.py). The value is read without echo (or from stdin / an env var for scripts), checked once against the
provider, and never printed; afterwards only keyd sees it (the vault entry allows that provider's API host only).
Modal keeps its own token: pip install modal, then modal token new."""
import getpass
import json
import os
import secrets
import sys
import urllib.error
import urllib.request

from .. import util
from ..util import LpError

PROVIDERS = {
    "vast": {"name": "VAST_API_KEY", "hosts": ["console.vast.ai"], "url": "https://cloud.vast.ai/manage-keys/",
             "check": "https://console.vast.ai/api/v0/users/current/", "title": "Vast.ai"},
}


def _bridged():
    """RunPod, Lambda Cloud, TensorDock (lp/gpuprov/bridge.py SPECS): same vault shape as Vast"""
    from ..gpuprov import bridge
    for n in bridge.KEYED:
        s = bridge.SPECS[n]
        PROVIDERS.setdefault(n, {"name": s["env"][0], "hosts": list(s["hosts"]), "url": s["url"], "check": s["check"],
                                 "title": s["title"].split(" (")[0], "bridged": True})
    return PROVIDERS


_bridged()


def _check_vast(value, url):
    base = os.environ.get("LP_VAST_BASE")
    if base:
        url = base.rstrip("/") + "/users/current/"
    r = urllib.request.Request(url, headers={"Authorization": "Bearer " + value, "Accept": "application/json",
                                             "User-Agent": "lpc/1"})
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            d = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise LpError("Vast did not accept that key (HTTP %d). Nothing was stored." % e.code, code=2)
        raise LpError("Vast answered HTTP %d; nothing was stored. Try again." % e.code)
    except (urllib.error.URLError, OSError) as e:
        raise LpError("could not reach Vast to check the key (%s); nothing was stored" % e)
    return float(d.get("credit") or 0)


def _check_bridged(provider, value, title):
    from ..gpuprov import bridge
    try:
        bridge.verify_key(provider, value)
    except LpError as e:
        if e.code == 3:
            raise LpError("%s did not accept that key. Nothing was stored." % title, code=3)
        raise LpError("could not check the key with %s (%s); nothing was stored. Try again, or --no-check"
                      % (title, str(e)[:160]), code=getattr(e, "code", 1) or 1)


def connect(provider, value=None, check=True, out=None):
    out = out or sys.stderr
    spec = PROVIDERS.get(provider)
    if not spec:
        hint = " (Modal: pip install modal, then modal token new)" if provider == "modal" else ""
        raise LpError("lpc connect %s: GPU providers here are: %s%s" % (provider, ", ".join(PROVIDERS), hint), code=2)
    title = spec.get("title") or provider
    if value is None:
        if not sys.stdin or not sys.stdin.isatty():
            value = sys.stdin.readline() if sys.stdin else ""
        else:
            out.write("Paste your %s API key (from %s). It is not shown and stays on this computer.\n" % (title, spec["url"]))
            value = getpass.getpass("%s API key: " % title)
    value = (value or "").strip()
    if len(value) < 16 or any(c.isspace() for c in value):
        raise LpError("that does not look like a %s API key; nothing was stored" % title, code=2)
    credit = None
    if check and spec.get("bridged"):
        _check_bridged(provider, value, title)
    elif check:
        credit = _check_vast(value, spec["check"])
    from .. import keycmds, scan, vault
    v = vault.Vault()
    meta = v.meta()
    m = {"placeholder": (meta.get(spec["name"]) or {}).get("placeholder") or "lp_sealed_" + secrets.token_hex(10),
         "hint": scan.mask(value), "provider": provider, "hosts": spec["hosts"], "packs": [], "rate": 0, "created": util.now()}
    v.put(spec["name"], value, m)
    del value
    keycmds._reload_keyd()
    out.write("Connected %s: stored %s (%s) in your local vault%s.\n" % (
        provider, spec["name"], m["hint"], "; account credit $%.2f" % credit if credit is not None else ""))
    out.write("Rent a GPU: lpc gpu RTX4090%s\n" % ("" if provider == "vast" else " --provider %s" % provider))
    return 0


def main(argv, out=None):
    import argparse
    ap = argparse.ArgumentParser(prog="lpc connect", description="connect a GPU provider account (the key stays in your local vault)")
    ap.add_argument("provider", choices=sorted(PROVIDERS))
    ap.add_argument("--no-check", action="store_true", help="store without asking the provider whether the key works")
    ap.add_argument("--token-stdin", action="store_true", help="read the key from stdin (never pass a key as an argument)")
    ap.add_argument("--token-env", metavar="VAR", help="read the key from this environment variable")
    a = ap.parse_args(argv)
    value = None
    if a.token_env:
        value = os.environ.get(a.token_env)
        if not value:
            raise LpError("%s is not set; nothing was stored" % a.token_env, code=2)
    elif a.token_stdin:
        value = sys.stdin.readline() if sys.stdin else ""
    return connect(a.provider, value=value, check=not a.no_check, out=out)
