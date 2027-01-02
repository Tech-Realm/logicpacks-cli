"""A stand-in for `lpmail cli` (tests/test_llms_full.py), following deployd/m-init/lpmail/src/cli.rs: one JSON object per call,
one test account, and the send rule: a send needs a dry run of the exact same message in the last 30 minutes, used up by
the send. Sends nothing; "sent" messages are appended to $LPMAIL_HOME/sent.jsonl."""
import hashlib
import json
import os
import sys
import time

HOME = os.environ.get("LPMAIL_HOME") or "."
ACCOUNT = {"id": "a1", "email": "me@example.com", "name": "Me", "preset": "fastmail", "auth": "password",
           "imap": "imap.example.com:993", "smtp": "smtp.example.com:465"}
FIELDS = ("--to", "--cc", "--bcc", "--subject", "--text", "--text-file", "--attach", "--account")


def say(obj, code=0):
    print(json.dumps(obj))
    return code


def fail(code, name, msg):
    return say({"ok": False, "error": {"code": name, "message": msg}}, code)


def flags(args):
    d = {}
    i = 0
    while i < len(args):
        if args[i] in FIELDS and i + 1 < len(args):
            d.setdefault(args[i], []).append(args[i + 1])
            i += 2
        else:
            i += 1
    return d


def message(args):
    f = flags(args)
    text = (f.get("--text") or [""])[-1]
    if f.get("--text-file"):
        with open(f["--text-file"][-1], encoding="utf-8") as fh:
            text = fh.read()
    atts = []
    for p in f.get("--attach") or []:
        if not os.path.isfile(p):
            return None, (6, "not_found", "no such file to attach: %s" % p)
        atts.append({"name": os.path.basename(p), "size": os.path.getsize(p)})
    to, cc, bcc = [(f.get(k) or [""])[-1] for k in ("--to", "--cc", "--bcc")]
    rcpt = [a.strip() for a in ",".join([to, cc, bcc]).split(",") if a.strip()]
    if not rcpt:
        return None, (2, "usage", "--to needed")
    p = {"from": ACCOUNT["email"], "to": to, "cc": cc, "bcc": bcc, "subject": (f.get("--subject") or [""])[-1], "text": text,
         "recipients": rcpt, "attachments": atts}
    p["hash"] = hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()[:16]
    return p, None


def dryruns():
    try:
        with open(os.path.join(HOME, "dryruns.json")) as fh:
            return {k: v for k, v in json.load(fh).items() if v > time.time()}
    except (OSError, ValueError):
        return {}


def keep(d):
    os.makedirs(HOME, exist_ok=True)
    with open(os.path.join(HOME, "dryruns.json"), "w") as fh:
        json.dump(d, fh)


def main():
    a = sys.argv[1:]
    if a[:1] != ["cli"] or len(a) < 2:
        return fail(2, "usage", "lpmail cli <command>")
    cmd, args = a[1], a[2:]
    if cmd == "accounts":
        return say({"ok": True, "accounts": [ACCOUNT]})
    if cmd in ("preview", "dryrun", "send"):
        p, err = message(args)
        if err:
            return fail(*err)
        d = dryruns()
        if cmd == "dryrun":
            d[p["hash"]] = time.time() + 1800
            keep(d)
        if cmd != "send":
            return say({"ok": True, "dry_run": cmd == "dryrun", "sent": False, "preview": p})
        if p["hash"] not in d:
            return fail(5, "needs_confirm", "sending without a person at a prompt needs a dry run of this exact message first")
        d.pop(p["hash"])
        keep(d)
        body = json.dumps(p)
        with open(os.path.join(HOME, "sent.jsonl"), "a") as fh:
            fh.write(body + "\n")
        return say({"ok": True, "sent": True, "result": {"recipients": p["recipients"], "bytes": len(body), "saved_to": "Sent"}})
    return fail(2, "usage", "fake lpmail: %s is not faked" % cmd)


if __name__ == "__main__":
    sys.exit(main())
