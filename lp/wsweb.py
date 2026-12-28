"""The rest of the web's workspace page from the CLI, through the launcher door (lp/webapi.py):

    lp workspace schedules                         scheduled runs of a sleeping workspace
    lp workspace schedule "cmd" --every 60         run a command every N minutes (the workspace wakes for it)
    lp workspace unschedule ID
    lp workspace keep                              "keep my workspace": moves the date it would be put away
    lp workspace usage                             what it used, and its memory, processor and storage now (never wakes it)
    lp workspace invites                           invites sent to you; accept <link|id>, decline <id>
    lp workspace public PORT on|off                an app's public link
    lp workspace deploy-access [INVITE --level none|view|preview|manage]   who may see or deploy your deployed apps
    lp workspace access INVITE viewer|sandboxed|developer|yolo [--yes]      an invited person's level
    lp beta [on|off FEATURE]                       Settings > Beta features

Print-free functions with the same names; --machine NAME picks the workspace (default: this one, else the last used).
"""
import json
import time

from .util import LpError


def _web(name, body=None, query=None):
    from . import webapi
    return webapi.call(name, body, query)


def _m(machine=None):
    from . import zones
    return zones.machine_of(machine)


def schedules(machine=None):
    return _web("schedules", query={"m": _m(machine)})


def schedule(cmd, every_min, machine=None):
    return _web("schedule", {"m": _m(machine), "cmd": cmd, "every_min": int(every_min)})


def unschedule(sid):
    return _web("schedule-delete", {"id": int(sid) if str(sid).isdigit() else sid})


def keep(machine=None):
    return _web("checkin", {"m": _m(machine)})


def usage(machine=None):
    m = _m(machine)
    out = {"machine": m, "usage": _web("ws-usage", query={"m": m})}
    try:
        out["room"] = _web("ws-room", query={"m": m, "quick": "1"})
    except LpError as e:
        out["room_error"] = str(e)
    return out


def invites_to_me():
    return _web("share-mine", {})


def accept(link_or_id):
    s = str(link_or_id or "").strip()
    if "/" in s or "?" in s:      # an invite link: its s= part
        import urllib.parse
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(s).query)
        s = (q.get("s") or q.get("invite") or [s.rstrip("/").rsplit("/", 1)[-1]])[0]
        return _web("share-accept", {"s": s})
    return _web("share-accept", {"id": s})


def decline(iid):
    return _web("share-decline", {"id": iid})


def public(port, on, machine=None):
    return _web("share-public", {"m": _m(machine), "port": int(port), "public": bool(on)})


def deploy_access(machine=None, invite=None, level=None):
    m = _m(machine)
    if invite:
        return _web("deploy-access", {"m": m, "id": invite, "level": level})
    return _web("deploy-access", query={"m": m})


def access_level(invite, access, machine=None, yes=False):
    b = {"m": _m(machine), "id": invite, "access": access}
    if yes:
        b["confirm"] = "yolo"
    return _web("access-level", b)


def beta(feature=None, on=None):
    if feature is None:
        return _web("me").get("beta") or {}
    return _web("beta", {"feature": feature, "on": bool(on)})


# ------------------------------------------------------------------ CLI
def _out(a, d, text):
    print(json.dumps(d, indent=2, default=str) if getattr(a, "json", False) else text)
    return 0


def _when(t):
    return time.strftime("%m-%d %H:%M", time.localtime(t)) if isinstance(t, (int, float)) and t > 1e9 else "-"


def cmd(a):
    w = a.ws_cmd
    mach = getattr(a, "machine", None)
    if w == "schedules":
        d = schedules(mach)
        return _out(a, d, "\n".join("%-5s every %-5s min  next %s  %s" % (s["id"], s["every_min"], _when(s.get("next")), s["cmd"])
                                    for s in d.get("schedules") or []) or "no scheduled runs (lp workspace schedule \"cmd\" --every 60)")
    if w == "schedule":
        d = schedule(" ".join(a.command), a.every, mach)
        return _out(a, d, "scheduled every %d min: %s" % (a.every, " ".join(a.command)))
    if w == "unschedule":
        return _out(a, unschedule(a.id), "scheduled run %s removed" % a.id)
    if w == "keep":
        d = keep(mach)
        return _out(a, d, "kept%s" % (" until %s" % _when(d.get("until") or d.get("keep_until")) if d.get("until") or d.get("keep_until") else ""))
    if w == "usage":
        d = usage(mach)
        return _out(a, d, json.dumps(d, indent=2, default=str))
    if w == "invites":
        d = invites_to_me()
        rows = d.get("invites") or d.get("mine") or []
        return _out(a, d, "\n".join("%-14s from @%s  %s (%s)  %s" % (r.get("id"), r.get("owner") or r.get("from"), r.get("title") or r.get("machine"),
                                                                    r.get("role"), r.get("state") or "") for r in rows) or "no invites for you")
    if w == "accept":
        d = accept(a.what)
        return _out(a, d, "accepted%s" % (": open %s" % d["url"] if d.get("url") else ""))
    if w == "decline":
        return _out(a, decline(a.id), "declined")
    if w == "public":
        d = public(a.port, a.state == "on", mach)
        return _out(a, d, "public link of port %s is %s" % (a.port, a.state))
    if w == "deploy-access":
        if a.invite and not a.level:
            raise LpError("lp workspace deploy-access INVITE --level none|view|preview|manage")
        d = deploy_access(mach, a.invite, a.level)
        return _out(a, d, json.dumps(d, indent=2, default=str) if not a.invite else "deployments for %s: %s" % (a.invite, a.level))
    if w == "access":
        d = access_level(a.invite, a.level, mach, a.yes)
        return _out(a, d, "%s is now %s" % (a.invite, a.level))
    raise LpError("unknown workspace command")


def cmd_beta(a):
    if a.action in (None, "ls"):
        d = beta()
        return _out(a, d, "\n".join("%-20s %s" % (k, "on" if v else "off") for k, v in (d.items() if isinstance(d, dict) else [])) or "no beta features")
    if not a.feature:
        raise LpError("lp beta on|off FEATURE")
    d = beta(a.feature, a.action == "on")
    return _out(a, d, "%s is %s" % (a.feature, a.action))


def add_parsers(ms, J, wrap):
    """Under `lp workspace` (called from lp/machine/t3.py add_parsers)."""
    x = J(ms.add_parser("schedules", help="(LogicPacks workspace) scheduled runs of a sleeping workspace"))
    x.set_defaults(fn=wrap(cmd), ws_cmd="schedules")
    x = J(ms.add_parser("schedule", help="(LogicPacks workspace) run a command every N minutes: schedule \"cmd\" --every 60"))
    x.add_argument("command", nargs="+")
    x.add_argument("--every", type=int, required=True, help="minutes between runs")
    x.set_defaults(fn=wrap(cmd), ws_cmd="schedule")
    x = J(ms.add_parser("unschedule", help="(LogicPacks workspace) remove a scheduled run: unschedule ID"))
    x.add_argument("id")
    x.set_defaults(fn=wrap(cmd), ws_cmd="unschedule")
    x = J(ms.add_parser("keep", help="(LogicPacks workspace) keep my workspace: moves the date it would be put away"))
    x.set_defaults(fn=wrap(cmd), ws_cmd="keep")
    x = J(ms.add_parser("usage", help="(LogicPacks workspace) what it used, and its memory, processor and storage (never wakes it)"))
    x.set_defaults(fn=wrap(cmd), ws_cmd="usage")
    x = J(ms.add_parser("invites", help="(LogicPacks workspace) invites sent to you (accept / decline)"))
    x.set_defaults(fn=wrap(cmd), ws_cmd="invites")
    x = J(ms.add_parser("accept", help="(LogicPacks workspace) accept an invite: accept <link|id>"))
    x.add_argument("what")
    x.set_defaults(fn=wrap(cmd), ws_cmd="accept")
    x = J(ms.add_parser("decline", help="(LogicPacks workspace) decline an invite sent to your @handle: decline <id>"))
    x.add_argument("id")
    x.set_defaults(fn=wrap(cmd), ws_cmd="decline")
    x = J(ms.add_parser("public", help="(LogicPacks workspace) an app's public link: public PORT on|off"))
    x.add_argument("port", type=int)
    x.add_argument("state", choices=["on", "off"])
    x.set_defaults(fn=wrap(cmd), ws_cmd="public")
    x = J(ms.add_parser("deploy-access", help="(LogicPacks workspace) who may see or deploy your apps: deploy-access [INVITE --level L]"))
    x.add_argument("invite", nargs="?")
    x.add_argument("--level", choices=["none", "view", "preview", "manage"])
    x.set_defaults(fn=wrap(cmd), ws_cmd="deploy-access")
    x = J(ms.add_parser("access", help="(LogicPacks workspace) an invited person's level: access INVITE viewer|sandboxed|developer|yolo"))
    x.add_argument("invite")
    x.add_argument("level", choices=["viewer", "sandboxed", "developer", "yolo"])
    x.add_argument("--yes", action="store_true", help="confirm full access (yolo)")
    x.set_defaults(fn=wrap(cmd), ws_cmd="access")


def add_top(sub):
    x = sub.add_parser("beta", help="beta features of your account (Settings > Beta features): beta | beta on|off FEATURE")
    x.add_argument("action", nargs="?", choices=["ls", "on", "off"])
    x.add_argument("feature", nargs="?")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_beta)
