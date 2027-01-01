"""The vault bridge of the mail workspace: lpmail runs `python -m lp.lpc.mailvault` (LPMAIL_VAULT_CMD) once per secret
operation with one JSON request on stdin and gets one JSON answer on stdout. Secrets travel only through these pipes.

  {"op": "get", "name": "mail:me@x.com"}                       -> {"ok": true, "value": "..." | null}
  {"op": "put", "name": "mail:...", "value": "...", "hosts": [...]} -> {"ok": true}
  {"op": "delete", "name": "mail:..."}                         -> {"ok": true, "existed": bool}

Only names starting with "mail:" are served, so this door cannot read the account's other keys.
"""
import json
import sys


def handle(req, vault=None):
    name = str(req.get("name") or "")
    if not name.startswith("mail:") or len(name) > 320:
        return {"ok": False, "error": "only mail: names"}
    if vault is None:
        from lp import vault as _v
        vault = _v.Vault()
    op = req.get("op")
    if op == "get":
        return {"ok": True, "value": vault.get(name)}
    if op == "put":
        value = req.get("value")
        if not isinstance(value, str) or not value:
            return {"ok": False, "error": "empty value"}
        import secrets as _s
        from lp import util
        old = (vault.meta().get(name) or {})
        meta = {"placeholder": old.get("placeholder") or "lp_sealed_" + _s.token_hex(10),
                "hint": "mail sign-in", "provider": "mail",
                "hosts": [h for h in (req.get("hosts") or []) if isinstance(h, str) and h][:4],
                "packs": [], "rate": 0, "created": old.get("created") or util.now()}
        vault.put(name, value, meta)
        return {"ok": True}
    if op == "delete":
        return {"ok": True, "existed": bool(vault.delete(name))}
    return {"ok": False, "error": "bad op"}


def main():
    try:
        req = json.loads(sys.stdin.read() or "{}")
        out = handle(req if isinstance(req, dict) else {})
    except Exception as e:                      # the message never carries a value
        out = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
