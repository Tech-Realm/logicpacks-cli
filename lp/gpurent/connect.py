"""`lpc connect vast`: store the user's Vast.ai key in the local vault (lp/vault.py). The value is read without echo,
checked once against Vast, and never printed; afterwards only keyd sees it (the vault entry allows console.vast.ai only)."""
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
             "check": "https://console.vast.ai/api/v0/users/current/"},
}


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


def connect(provider, value=None, check=True, out=None):
    out = out or sys.stderr
    spec = PROVIDERS.get(provider)
    if not spec:
        raise LpError("lpc connect %s: GPU providers here are: %s" % (provider, ", ".join(PROVIDERS)), code=2)
    if value is None:
        if not sys.stdin or not sys.stdin.isatty():
            value = sys.stdin.readline() if sys.stdin else ""
        else:
            out.write("Paste your Vast.ai API key (from %s). It is not shown and stays on this computer.\n" % spec["url"])
            value = getpass.getpass("Vast API key: ")
    value = (value or "").strip()
    if len(value) < 16 or any(c.isspace() for c in value):
        raise LpError("that does not look like a Vast API key; nothing was stored", code=2)
    credit = _check_vast(value, spec["check"]) if check else None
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
    out.write("Rent a GPU: lpc gpu RTX4090\n")
    return 0


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="lpc connect", description="connect a GPU provider account (the key stays in your local vault)")
    ap.add_argument("provider", choices=sorted(PROVIDERS))
    ap.add_argument("--no-check", action="store_true", help="store without asking the provider whether the key works")
    a = ap.parse_args(argv)
    return connect(a.provider, check=not a.no_check)
