"""Invite codes for LogicPacks (the access gate): the codes you can give, friend invites, and redeeming a code you got.

    lp invite codes                     your invite codes (uses left) and friend invites
    lp invite codes new                 a new friend invite link, when your account has one to give
    lp invite codes send ana@example.com   mail one of your codes (LogicPacks sends it; nothing else is shared)
    lp invite redeem LP-XXXX-XXXX       use a code you got (founder code, Free plan code, event code)

(`lp invite <user>` without these words is the contributor invite, lp/invite.py.)
Print-free: codes(), new_invite(), send(email), redeem(code).
"""
import argparse
import json
import re

from .util import LpError

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[a-z]{2,}$", re.I)


def _web(name, body=None):
    from . import webapi
    return webapi.call(name, body)


def codes():
    return _web("invites", {"action": "list"})


def new_invite():
    return _web("invites", {"action": "new"})


def send(email):
    if not EMAIL_RE.match(str(email or "").strip()):
        raise LpError("that email does not look right")
    return _web("invites", {"action": "send", "email": email.strip().lower()})


def redeem(code):
    c = str(code or "").strip()
    if not 4 <= len(c) <= 64:
        raise LpError("lp invite redeem <code>")
    return _web("plan", {"action": "code", "code": c})


def _text(d):
    lines = []
    for c in d.get("invites") or d.get("codes") or []:
        lines.append("code %s  %s use(s) left, used %s" % (c.get("code"), c.get("uses_left"), c.get("used")))
    fi = d.get("friend_invites")
    if isinstance(fi, dict):
        for x in fi.get("invites") or fi.get("links") or []:
            lines.append("friend invite %s  %s" % (x.get("link") or x.get("code"), x.get("state") or ""))
        if fi.get("left") is not None:
            lines.append("%s friend invite(s) left to make" % fi["left"])
    if d.get("link"):
        lines.append("link: %s" % d["link"])
    if d.get("mail"):
        lines.append("mail: %s" % d["mail"])
    return "\n".join(lines) or "no invite codes on this account (they come with full access)"


def main(argv):
    """`lp invite codes ...` and `lp invite redeem CODE` (dispatched from lp/cli.py main)."""
    p = argparse.ArgumentParser(prog="lp invite", description="invite codes for LogicPacks: codes [new | send EMAIL] | redeem CODE")
    p.add_argument("what", choices=["codes", "redeem"])
    p.add_argument("args", nargs="*")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    if a.what == "redeem":
        if len(a.args) != 1:
            raise LpError("lp invite redeem <code>")
        d = redeem(a.args[0])
        text = "code accepted%s" % (": %s" % (d.get("message") or d.get("state") or d.get("tier")) if any(d.get(k) for k in ("message", "state", "tier")) else "")
    else:
        sub = a.args[0] if a.args else "ls"
        if sub == "ls":
            d = codes()
        elif sub == "new":
            d = new_invite()
        elif sub == "send":
            if len(a.args) != 2:
                raise LpError("lp invite codes send <email>")
            d = send(a.args[1])
        else:
            raise LpError("lp invite codes [new | send EMAIL]")
        text = _text(d)
    print(json.dumps(d, indent=2) if a.json else text)
    return 0
