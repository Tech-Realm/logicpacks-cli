"""Sharing a workspace with presets, and Zones: what each invited person may do (the web's Share > People and Zones tabs).

    lp workspace share @ana --preset sandboxed [--project t3:ID|PORT] [--machine NAME] [--yes]
    lp workspace share @ana --role viewer              a viewer (sees the app, no code)
    lp zones ls [--machine NAME]                       each person's preset and zones
    lp zones set INVITE --preset developer             one click: every zone from a preset
    lp zones set INVITE --terminal sandboxed --deploy preview --studio off ...   single zones (the card then shows Custom)
    lp zones preset ls | show KEY | save NAME --from KEY [--terminal ...] | rm KEY

Presets: yolo (everything, your own shell: asks for --yes), developer (the default), sandboxed (their own jailed terminal,
previews only), contributor (code and chat), plus your own. Zones: terminal none|sandboxed|full, keys none|sandboxed|all|byok,
coding on|off (+ cap a day), studio on|off, gpu on|off, deploy none|preview|production, apps none|view|manage, net hosts.
Print-free: share(who, preset, ...), listing(machine), set_zones(invite, ...), presets(machine), preset_save(...), preset_rm(key).
"""
import json

from .util import LpError

ZONE_CHOICES = {"terminal": ("none", "sandboxed", "full"), "keys": ("none", "sandboxed", "all", "byok"),
                "deploy": ("none", "preview", "production"), "apps": ("none", "view", "manage")}
BOOL_ZONES = ("coding", "studio", "gpu")


def _web(name, body=None, query=None):
    from . import webapi
    return webapi.call(name, body, query)


def machine_of(machine=None):
    from .machine import t3

    class A:
        pass
    a = A()
    a.machine = machine
    return t3.machine_of(a)


def _project(machine, project=None):
    """The share target: a port or t3:<id>. Default: the only project, else the newest one."""
    if project:
        return str(project)
    from .machine import t3

    class A:
        pass
    a = A()
    a.machine = machine
    rows = t3._instances(t3._call("GET", t3._mpath(a, "t3")))
    if not rows:
        raise LpError("no project on %s yet: lp workspace t3 new --folder DIR (or pass --project PORT)" % machine)
    if len(rows) > 1:
        rows = sorted(rows, key=lambda r: r.get("created") or 0)
    return "t3:%s" % rows[-1]["id"]


def who_body(who):
    from .machine import t3
    b = t3.who_body(who, "developer")
    b.pop("role", None)
    return b


def listing(machine=None):
    m = machine_of(machine)
    return _web("shares", query={"m": m})


def share(who, preset=None, role=None, project=None, machine=None, yes=False, days=None):
    """Invite someone (email or @handle) to a project of a workspace. preset: a Zones preset (a developer invite); neither preset nor role
    makes a viewer. Returns the server's {invite, shares}; the invite link is in invite.link."""
    m = machine_of(machine)
    role = (role or ("developer" if preset else "viewer")).lower()      # no preset, no role: a viewer (the least)
    if role not in ("viewer", "developer"):
        raise LpError("role is viewer or developer")
    b = dict(who_body(who), m=m, role=role)
    tgt = _project(m, project)
    if tgt.startswith("t3:"):
        b["target"] = tgt
    elif str(tgt).isdigit():
        b["port"] = int(tgt)
    else:
        raise LpError("the project is a port (e.g. 8140) or t3:<id> (lp workspace t3 ls)")
    if preset and role == "developer":
        b["preset"] = preset.lower()
    if yes:
        b["confirm"] = "yolo"
    if days:
        b["days"] = int(days)
    try:
        return _web("share", b)
    except LpError as e:
        if getattr(e, "body", {}).get("confirm") == "yolo":
            raise LpError("%s (pass --yes to give that)" % e)
        raise


def unshare(invite, machine=None):
    return _web("share-revoke", {"id": invite, "m": machine_of(machine)})


def presets(machine=None):
    d = _web("zones", query={"m": machine_of(machine)})
    return {"presets": d.get("presets") or {}, "default": d.get("default"), "order": d.get("order") or []}


def zones_ls(machine=None):
    m = machine_of(machine)
    d = _web("zones", query={"m": m})
    return dict(d, machine=m)


def zones_from_flags(base=None, **kw):
    """A zones dict from flag values (terminal="sandboxed", studio=False, coding_cap=50, net="a.com,b.com"...), on top of base."""
    z = json.loads(json.dumps(base or {}))
    for k, ch in ZONE_CHOICES.items():
        v = kw.get(k)
        if v is None:
            continue
        if v not in ch:
            raise LpError("%s is one of: %s" % (k, ", ".join(ch)))
        if k == "keys":
            z["keys"] = dict(z.get("keys") or {}, mode=v)
        else:
            z[k] = v
    for k in BOOL_ZONES:
        v = kw.get(k)
        if v is not None:
            z[k] = dict(z.get(k) or {}, on=bool(v))
    if kw.get("coding_cap") is not None:
        z["coding"] = dict(z.get("coding") or {}, cap_day=int(kw["coding_cap"]))
    if kw.get("models") is not None:
        z["coding"] = dict(z.get("coding") or {}, models=[x for x in kw["models"].split(",") if x])
    if kw.get("key_names") is not None:
        z["keys"] = dict(z.get("keys") or {}, names=[x for x in kw["key_names"].split(",") if x])
    if kw.get("net") is not None:
        z["net"] = {"hosts": [x for x in kw["net"].split(",") if x]}
    return z


def set_zones(invite, preset=None, zones=None, machine=None, yes=False):
    """One person's zones: a preset (every zone from it), or zones (a full or partial dict on top of what they have now)."""
    m = machine_of(machine)
    b = {"m": m, "id": invite}
    if zones:
        cur = next((i for i in zones_ls(m).get("invites") or [] if i.get("id") == invite), None)
        base = (cur or {}).get("z2") or {}
        if preset:
            base = (presets(m)["presets"].get(preset) or base)
        b["zones"] = dict(json.loads(json.dumps(base)), **zones)
        if preset:
            b["preset"] = preset
    elif preset:
        b["preset"] = preset
    else:
        raise LpError("give a --preset or at least one zone")
    if yes:
        b["confirm"] = "yolo"
    try:
        return _web("share-zones2", b)
    except LpError as e:
        if getattr(e, "body", {}).get("confirm") == "yolo":
            raise LpError("%s (pass --yes to give that)" % e)
        raise


def preset_save(name, zones, key=None, machine=None):
    b = {"m": machine_of(machine), "name": name, "zones": zones}
    if key:
        b["key"] = key
    return _web("share-preset-save", b)


def preset_rm(key, machine=None):
    return _web("share-preset-delete", {"m": machine_of(machine), "key": key})


# ------------------------------------------------------------------ CLI
def _zone_line(z):
    if not isinstance(z, dict):
        return "-"
    if z.get("viewer"):
        return "viewer"
    t = [str(z.get("preset") or z.get("name") or "custom")]
    for k in ("terminal", "deploy", "apps"):
        if z.get(k):
            t.append("%s %s" % (k, z[k]))
    if isinstance(z.get("keys"), dict):
        t.append("keys %s" % z["keys"].get("mode"))
    for k in BOOL_ZONES:
        if isinstance(z.get(k), dict):
            t.append("%s %s" % (k, "on" if z[k].get("on") else "off"))
    return ", ".join(t)


def _out(a, d, text):
    print(json.dumps(d, indent=2, default=str) if getattr(a, "json", False) else text)
    return 0


def _flags(a):
    onoff = lambda v: None if v is None else v == "on"
    return dict(terminal=a.terminal, keys=a.keys, deploy=a.deploy, apps=a.apps, coding=onoff(a.coding), studio=onoff(a.studio),
                gpu=onoff(a.gpu), coding_cap=a.coding_cap, models=a.models, key_names=a.key_names, net=a.net)


def cmd_zones(a):
    act = a.action or "ls"
    if act == "ls":
        d = zones_ls(a.machine)
        rows = d.get("invites") or []
        text = "\n".join("%-14s %-24s %s" % (i.get("id"), i.get("who") or i.get("email") or ("@" + i["handle"] if i.get("handle") else "-"),
                                             _zone_line(i.get("z2"))) for i in rows) or "nobody invited on %s yet (lp workspace share @who --preset ...)" % d["machine"]
        return _out(a, d, text)
    if act == "set":
        if not a.args:
            raise LpError("lp zones set INVITE --preset NAME | --terminal ... (lp zones ls shows the invite ids)")
        fl = {k: v for k, v in _flags(a).items() if v is not None}
        z = zones_from_flags(None, **fl) if fl else None
        d = set_zones(a.args[0], a.preset, z, a.machine, a.yes)
        return _out(a, d, "zones of %s saved; their open pages and terminals reconnect with them" % a.args[0])
    if act == "preset":
        sub = a.args[0] if a.args else "ls"
        if sub == "ls":
            d = presets(a.machine)
            text = "\n".join("%-14s %-14s %s%s" % (k, v.get("name"), v.get("line") or "", " (edited)" if v.get("edited") else "")
                             for k, v in d["presets"].items())
            return _out(a, d, text + "\ndefault: %s" % d.get("default"))
        if sub == "show":
            if len(a.args) < 2:
                raise LpError("lp zones preset show KEY")
            p = presets(a.machine)["presets"].get(a.args[1])
            if not p:
                raise LpError("no preset %s (lp zones preset ls)" % a.args[1])
            return _out(a, p, json.dumps(p, indent=2))
        if sub == "save":
            if len(a.args) < 2:
                raise LpError("lp zones preset save NAME [--from KEY] [--terminal ...] (or KEY of ours to edit it)")
            ps = presets(a.machine)["presets"]
            base = ps.get(a.from_preset or "developer") or {}
            base = {k: v for k, v in base.items() if k not in ("name", "line", "builtin", "edited")}
            z = zones_from_flags(base, **{k: v for k, v in _flags(a).items() if v is not None})
            key = a.args[1] if a.args[1] in ps else None
            d = preset_save(a.args[1], z, key, a.machine)
            return _out(a, d, "preset saved as %s" % d.get("key"))
        if sub == "rm":
            if len(a.args) < 2:
                raise LpError("lp zones preset rm KEY")
            d = preset_rm(a.args[1], a.machine)
            return _out(a, d, "preset %s removed (ours go back to how we made them)" % a.args[1])
        raise LpError("lp zones preset ls | show KEY | save NAME | rm KEY")
    raise LpError("lp zones ls | set | preset")


def add_zone_flags(x):
    x.add_argument("--terminal", choices=ZONE_CHOICES["terminal"])
    x.add_argument("--keys", choices=ZONE_CHOICES["keys"])
    x.add_argument("--key-names", help="with --keys sandboxed: which of your keys (comma list)")
    x.add_argument("--deploy", choices=ZONE_CHOICES["deploy"])
    x.add_argument("--apps", choices=ZONE_CHOICES["apps"])
    x.add_argument("--coding", choices=["on", "off"])
    x.add_argument("--coding-cap", type=int, help="credits a day for their AI (0 = no cap of its own)")
    x.add_argument("--models", help="coding models they may use (comma list; empty = all)")
    x.add_argument("--studio", choices=["on", "off"])
    x.add_argument("--gpu", choices=["on", "off"])
    x.add_argument("--net", help="hosts their jailed commands may reach (comma list; empty = none)")


def add_parsers(sub):
    x = sub.add_parser("zones", help="what each invited person may do on a workspace: zones ls | set INVITE --preset P | preset ls|show|save|rm")
    x.add_argument("action", nargs="?", choices=["ls", "set", "preset"])
    x.add_argument("args", nargs="*")
    x.add_argument("--preset")
    x.add_argument("--from", dest="from_preset", help="preset save: start from this preset (default developer)")
    x.add_argument("--machine", help="the workspace (default: this one, else the last used)")
    x.add_argument("--yes", action="store_true", help="confirm giving full access (YOLO)")
    x.add_argument("--json", action="store_true")
    add_zone_flags(x)
    x.set_defaults(fn=cmd_zones)


def cmd_share(a):
    """lp workspace share @who --preset P (the new form); `share <port|t3:ID> <who>` stays as it was (lp/machine/t3.py)."""
    d = share(a.who, a.preset, a.role, a.project, a.machine, a.yes, a.days)
    inv = d.get("invite") or {}
    lines = ["invited %s to %s as %s%s (invite %s)" % (a.who, inv.get("title") or inv.get("target") or "the project", inv.get("role") or a.role or ("developer" if a.preset else "viewer"),
                                                    ", preset %s" % a.preset if a.preset else "", inv.get("id"))]
    if inv.get("link"):
        lines.append("invite link: %s" % inv["link"])
    mail = inv.get("mail") if isinstance(inv.get("mail"), dict) else {}
    if inv.get("mailed") or mail.get("sent"):
        lines.append("the invite was emailed")
    return _out(a, d, "\n".join(lines))
