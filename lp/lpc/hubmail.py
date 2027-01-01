"""The hub's Email tile: start or reuse the Mail server (lpmail, M16's "mail" kind; one per computer) and mint a one-time
sign-in link, the same way `lpc mail` does (cmd_mail.register, servers.ensure, servers.pair_link).

    python -m lp.lpc.hubmail     one JSON line: {"ok": true, "url", "port", "pid", "reused"} | {"ok": false, "error"}
"""
import json
import os
import sys


def open_mail():
    from . import cmd_mail, paths, servers
    for k, v in cmd_mail._env().items():      # lpmail serve inherits these (vault bridge, data folder)
        if k.startswith("LPMAIL_") or k == "PYTHONPATH":
            os.environ[k] = v
    cmd_mail.register()
    e, reused = servers.ensure(paths.sub("mail"), "mail")
    return {"ok": True, "url": servers.pair_link("mail", e), "port": e["port"], "pid": e["pid"], "reused": reused,
            "root": paths.sub("mail")}


def main():
    try:
        r = open_mail()
    except Exception as e:   # the hub shows this line; never a traceback
        r = {"ok": False, "error": str(e) or type(e).__name__}
    print(json.dumps(r))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
