"""`lp notifications`: the bell of the web page (invites sent and accepted, deploys live or failed), read and marked read here.

    lp notifications                 newest first, unread marked
    lp notifications read [--upto ID]
    lp notifications --unread        only the unread ones

Print-free: items() -> {items, unread}, mark_read(upto=None) -> {unread}.
"""
import json
import time

from .util import LpError


def items():
    from . import webapi
    d = webapi.call("notif")
    return {"items": d.get("items") or [], "unread": int(d.get("unread") or 0)}


def mark_read(upto=None):
    from . import webapi
    d = webapi.call("notif-read", {"upto": int(upto)} if upto is not None else {})
    return {"unread": int(d.get("unread") or 0)}


def cmd_notifications(a):
    if a.action == "read":
        d = mark_read(a.upto)
        text = "marked read; %d unread left" % d["unread"]
    elif a.action in (None, "ls"):
        d = items()
        rows = [x for x in d["items"] if not (a.unread and x.get("read"))]
        if a.json:
            d = dict(d, items=rows)
        text = "\n".join("%s %-5s %s  %s%s" % (" " if x.get("read") else "*", x.get("id"), time.strftime("%m-%d %H:%M", time.localtime(x.get("at") or 0)),
                                               x.get("text"), "  " + x["url"] if x.get("url") else "") for x in rows) or "nothing new"
        text += "\n%d unread (lp notifications read)" % d["unread"] if d["unread"] else ""
    else:
        raise LpError("lp notifications [ls | read [--upto ID]]")
    print(json.dumps(d, indent=2) if a.json else text)
    return 0


def add_parsers(sub):
    x = sub.add_parser("notifications", aliases=["notifs"], help="the bell: invites and deploys for you; notifications read marks them read")
    x.add_argument("action", nargs="?", choices=["ls", "read"])
    x.add_argument("--upto", type=int, help="read: up to this id (what you saw)")
    x.add_argument("--unread", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_notifications)
