"""Runs the real lpc (lp.lpc.main) with lp/ownproviders.py's fixed provider bases pointed at a fake provider server.

    LPC_E2E_PROVIDER_BASES='{"openai": "http://127.0.0.1:PORT/openai/v1"}' python -m tests.lpc_e2e.lpc_bases keys own add openai --stdin

Why: `lpc keys own add` checks a key with GET <base>/models, and lp/ownproviders.PROVIDERS holds the real https bases with no
environment override (lp/ownmedia.py has LP_OWN_BASE_<PROVIDER>; ownproviders has none). This shim changes only those base
strings, and only to loopback http URLs, then hands argv to lpc's own main(). Nothing else of lpc is touched.
"""
import json
import os
import sys
import urllib.parse


def _patch():
    raw = os.environ.get("LPC_E2E_PROVIDER_BASES")
    if not raw:
        return
    from lp import ownproviders
    for p, base in json.loads(raw).items():
        u = urllib.parse.urlsplit(base)
        if u.scheme != "http" or u.hostname != "127.0.0.1":
            raise SystemExit("lpc_bases: only http://127.0.0.1 bases are allowed, got %r" % base)
        ownproviders.PROVIDERS[p]["base"] = base.rstrip("/")


def main():
    _patch()
    from lp.lpc import main as lpcmain
    sys.exit(lpcmain.main(sys.argv[1:]))


if __name__ == "__main__":
    main()
