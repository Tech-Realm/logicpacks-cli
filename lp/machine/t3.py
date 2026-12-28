"""Multiplayer Coding projects (the code editor, one per folder) and sharing on a LogicPacks workspace, from the CLI.

    lp workspace t3 new --folder ~/proj [--share someone@example.com --role developer]   a project + its sign-in URL
    lp workspace t3 new --scratch | --git https://github.com/o/r | --zip ~/up/proj.zip   other ways to start one
    lp workspace t3 ls | stop <id> | open <id> | activity <id> [--follow]
    lp workspace share <port|t3:<id>> <email|@handle> [--role viewer|developer]          an invite link (mailed when mail is set up)
    lp workspace shares [--activity] | unshare <invite>
    lp workspace ai-key new <label> | ai-key ls | ai-key revoke <label>                  a managed LogicPacks AI key on your account

Inside a workspace it is this one (LP_MACHINE) and the login is the workspace's own (LPD_TOKEN); elsewhere pass
--machine NAME or the last used workspace is meant. Every call is the workspaces API with Bearer LPD_TOKEN:

    POST   /v1/machines/<m>/t3                {folder|scratch|git|zip, title?, share?: {email|handle, role}}
                                              -> {id, port, folder, url, address, share?: {id, link, mailed, ...}}
    GET    /v1/machines/<m>/t3                -> {instances: [...]}
    POST   /v1/machines/<m>/t3/<id>/stop
    POST   /v1/machines/<m>/t3/<id>/open      -> {url}   (when absent: POST /t3 {folder} again, which reuses the instance)
    GET    /v1/machines/<m>/t3/<id>/activity?since=T -> {activity: [...], shares: [...]}
    POST   /v1/machines/<m>/shares            {target: "8140"|"t3:<id>", port?, t3?, email|handle, role}
    GET    /v1/machines/<m>/shares[?activity=1]
    DELETE /v1/machines/<m>/shares            {id}
    POST   /v1/machines/<m>/ai-keys           {label}  -> {label, key, ...}  (the key is shown once)
    GET    /v1/machines/<m>/ai-keys
    DELETE /v1/machines/<m>/ai-keys           {label}
"""
import json
import os
import re
import sys
import time
import urllib.parse

from .. import deploy as D
from ..util import LpError

ROLES = ("viewer", "developer")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HANDLE_RE = re.compile(r"^@?[a-z0-9][a-z0-9_-]{0,38}$", re.I)


class ApiError(LpError):
    def __init__(self, msg, status):
        LpError.__init__(self, msg, code=2)
        self.status = status


def _call(method, path, body=None, timeout=120):
    """hosted.call with the HTTP status kept (an older server without a route answers 404)."""
    from . import hosted
    code, d = D.http(method, hosted.api_base() + path, body, {"Authorization": "Bearer " + D.lpd_token()}, timeout=timeout)
    if code >= 300:
        raise ApiError("LogicPacks Workspaces: %s" % ((d or {}).get("error") or d), code)
    return d


def _out(obj, text):
    if D.OUT["json"]:
        sys.stdout.write(json.dumps(obj, indent=2, default=str) + "\n")
    else:
        print(text)
    return 0


def in_machine():
    return bool(os.environ.get("LP_MACHINE"))


def machine_of(a):
    """--machine, else this workspace (LP_MACHINE inside one), else the last used one."""
    if getattr(a, "machine", None):
        return a.machine
    if os.environ.get("LP_MACHINE"):
        return os.environ["LP_MACHINE"]
    from . import hosted
    return hosted._cur(a)


def _mpath(a, *rest):
    return "/" + "/".join(urllib.parse.quote(str(x), safe=":") for x in (machine_of(a),) + rest)


def remote_path(p, here):
    """A path on the workspace. Inside it: absolute. From a laptop: a path under the laptop's home (the shell already
    expanded ~) goes back to ~/..., which the workspace reads as its own home."""
    if not p:
        return p
    if here:
        return os.path.abspath(os.path.expanduser(p))
    home = os.path.expanduser("~")
    if p == home:
        return "~"
    if p.startswith(home + os.sep):
        return "~/" + p[len(home) + 1:].replace(os.sep, "/")
    return p


def who_body(who, role=None):
    """{email} or {handle} for an invite, plus the role."""
    w = (who or "").strip()
    if EMAIL_RE.match(w):
        b = {"email": w.lower()}
    elif w.startswith("@") and HANDLE_RE.match(w):
        b = {"handle": w[1:].lower()}
    elif HANDLE_RE.match(w):
        b = {"handle": w.lower()}
    else:
        raise LpError("share with an email address or a LogicPacks @handle (got %r)" % who)
    role = (role or "viewer").lower()
    if role not in ROLES:
        raise LpError("role is viewer or developer")
    b["role"] = role
    return b


def target_body(target):
    """<port> or t3:<id> -> the share target fields."""
    t = str(target or "").strip()
    if t.startswith("t3:") and len(t) > 3:
        return {"target": t, "t3": t[3:]}
    if t.isdigit() and 1 <= int(t) <= 65535:
        return {"target": t, "port": int(t)}
    raise LpError("share a port (e.g. 8140) or a project (t3:<id>, from `lp workspace t3 ls`)")


def new_body(a):
    srcs = [k for k in ("folder", "scratch", "git", "zip") if getattr(a, k, None)]
    if len(srcs) > 1:
        raise LpError("pick one of --folder, --scratch, --git, --zip")
    here = in_machine() and machine_of(a) == os.environ.get("LP_MACHINE")
    if not srcs:
        b = {"folder": remote_path(os.getcwd(), True)} if here else {"scratch": True}
    elif srcs[0] == "scratch":
        b = {"scratch": True}
    elif srcs[0] == "git":
        b = {"git": a.git}
    else:
        b = {srcs[0]: remote_path(getattr(a, srcs[0]), here)}
    if getattr(a, "title", None):
        b["title"] = a.title
    if getattr(a, "share", None):
        b["share"] = who_body(a.share, getattr(a, "role", None))
    return b


def _when(t):
    """A unix time from the API as local 'YYYY-MM-DD HH:MM', anything else as it is."""
    if isinstance(t, (int, float)) and t > 1e9:
        import time as _t
        return _t.strftime("%Y-%m-%d %H:%M", _t.localtime(t))
    return t or "-"


def _invite_lines(s, who=None):
    if not s:
        return []
    lines = []
    link = s.get("link") or s.get("url")
    to = who or s.get("email") or ("@" + s["handle"] if s.get("handle") else "them")
    if link:
        lines.append("invite link for %s (%s): %s" % (to, s.get("role") or "viewer", link))
    mail = s.get("mail") if isinstance(s.get("mail"), dict) else {}
    if s.get("mailed") or mail.get("sent"):
        lines.append("  the invite was emailed to %s" % to)
    elif link:
        why = mail.get("why")
        lines.append("  not emailed (%s): send them this link yourself" % (why if why and why != "off" else "mail is not set up here"))
    return lines


# ------------------------------------------------------------------ t3
def cmd_new(a):
    b = new_body(a)
    d = _call("POST", _mpath(a, "t3"), b, timeout=300)
    lines = ["project %s on port %s: %s" % (d.get("id"), d.get("port"), d.get("folder") or b.get("folder") or b.get("git") or "scratch"),
             "open (sign-in link, 10 min): %s" % d.get("url")]
    if d.get("address"):
        lines.append("address: %s" % d["address"])
    who = b.get("share", {}).get("email") or ("@" + b["share"]["handle"] if b.get("share", {}).get("handle") else None)
    lines += _invite_lines(d.get("share") or d.get("invite"), who)
    if d.get("invite_error"):
        lines.append("the project is made, but the invite was refused: %s" % d["invite_error"])
    return _out(d, "\n".join(lines))


def _instances(d):
    if isinstance(d, list):
        return d
    return d.get("instances") or d.get("t3") or []


def cmd_ls(a):
    d = _call("GET", _mpath(a, "t3"))
    rows = _instances(d)
    if D.OUT["json"]:
        return _out(d, "")
    if not rows:
        print("no projects yet: lp workspace t3 new --folder <dir>")
        return 0
    print("%-14s %-6s %-9s %s" % ("ID", "PORT", "STATE", "FOLDER"))
    for r in rows:
        state = r.get("state") or ("stopped" if r.get("stopped") else "running")
        print("%-14s %-6s %-9s %s%s" % (r.get("id"), r.get("port"), state, r.get("folder") or "-",
                                         ("  (%s)" % r["title"]) if r.get("title") else ""))
    return 0


def cmd_stop(a):
    d = _call("POST", _mpath(a, "t3", a.id, "stop"), {})
    return _out(d, "project %s stopped (files stay; `lp workspace t3 open %s` starts it again)" % (a.id, a.id))


def cmd_open(a):
    try:
        d = _call("POST", _mpath(a, "t3", a.id, "open"), {})
    except ApiError as e:
        if e.status not in (404, 405):
            raise
        inst = next((r for r in _instances(_call("GET", _mpath(a, "t3"))) if str(r.get("id")) == str(a.id)), None)
        if not inst or not inst.get("folder"):
            raise LpError("no project %s on this workspace (lp workspace t3 ls)" % a.id)
        d = _call("POST", _mpath(a, "t3"), {"folder": inst["folder"]}, timeout=300)   # same folder: the same instance
    return _out(d, "open (sign-in link, 10 min): %s" % d.get("url"))


def _act_line(r):
    t = r.get("at") or r.get("ts") or r.get("time") or ""
    if isinstance(t, (int, float)):
        t = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    who = r.get("client") or r.get("label") or r.get("by") or r.get("handle") or "owner"
    what = r.get("action") or r.get("kind") or r.get("what") or ""
    detail = r.get("detail") or r.get("summary") or r.get("text") or ""
    return ("%s  %-16s %s %s" % (t, who, what, detail)).rstrip()


def _stamp(r):
    for k in ("at", "ts", "time"):
        if isinstance(r.get(k), (int, float)):
            return r[k]
    return None


def cmd_activity(a):
    since = getattr(a, "since", None)
    first = True
    while True:
        q = ("?since=" + urllib.parse.quote(str(since))) if since else ""
        d = _call("GET", _mpath(a, "t3", a.id, "activity") + q)
        rows = d.get("activity") or d.get("rows") or []
        if D.OUT["json"]:
            sys.stdout.write(json.dumps(d if first or not a.follow else {"activity": rows}, default=str) + "\n")
        else:
            if first:
                for s in d.get("shares") or []:
                    print("share %s %s (%s): opened %s, %s opens, last seen %s" % (
                        s.get("id") or s.get("invite"), s.get("accepted_by") and "@" + s["accepted_by"] or s.get("email"), s.get("role"),
                        "yes" if s.get("opened") else "no", s.get("opens") or 0, _when(s.get("last_seen"))))
                if not rows:
                    print("no activity yet")
            for r in rows:
                print(_act_line(r))
        sys.stdout.flush()
        stamps = [x for x in (_stamp(r) for r in rows) if x is not None]
        if stamps:
            since = max(stamps)
        first = False
        if not getattr(a, "follow", False):
            return 0
        time.sleep(float(os.environ.get("LP_T3_FOLLOW_SEC") or 3))


# ------------------------------------------------------------------ shares
def cmd_share(a):
    b = dict(target_body(a.target), **who_body(a.who, a.role))
    d = _call("POST", _mpath(a, "shares"), b)
    inv = d.get("invite") if isinstance(d.get("invite"), dict) else d
    lines = ["shared %s with %s as %s (invite %s)" % (a.target, a.who, b["role"], inv.get("id"))] + _invite_lines(inv, a.who)
    return _out(d, "\n".join(lines))


def cmd_share_any(a):
    """Two forms: `share @who [--preset P]` (the web's Share, through lp/zones.py) and the older `share <target> <who>`."""
    if len(a.args) > 2:
        raise LpError("lp workspace share @who --preset NAME, or lp workspace share <port|t3:ID> <who>")
    if len(a.args) == 2 and not a.preset:
        a.target, a.who = a.args
        a.role = a.role or "viewer"
        return cmd_share(a)
    from .. import zones
    a.who = a.args[-1]
    if len(a.args) == 2:
        a.project = a.project or a.args[0]
    return zones.cmd_share(a)


def cmd_shares(a):
    d = _call("GET", _mpath(a, "shares") + ("?activity=1" if getattr(a, "activity", False) else ""))
    if D.OUT["json"]:
        return _out(d, "")
    inv = d.get("invites") or d.get("shares") or []
    if not inv:
        print("no invites on this workspace (lp workspace share <port|t3:id> <email|@handle>)")
    for r in inv:
        to = ("@" + r["accepted_by"]) if r.get("accepted_by") else (r.get("email") or ("@" + r["handle"] if r.get("handle") else "-"))
        tgt = r.get("target") or r.get("port")
        print("%-14s %-10s %-24s %-9s %-8s opens %s, last seen %s" % (r.get("id"), tgt, to, r.get("role"), r.get("state") or "",
                                                                       r.get("opens") or 0, _when(r.get("last_seen"))))
        act = r.get("activity")
        if isinstance(act, list):
            for x in act[-5:]:
                print("    " + _act_line(x))
        elif act:
            print("    " + str(act))
    if (d.get("mail") or {}) and not (d.get("mail") or {}).get("on", (d.get("mail") or {}).get("ok", True)):
        print("mail is not set up here: invite links are shown, send them yourself")
    return 0


def cmd_unshare(a):
    d = _call("DELETE", _mpath(a, "shares"), {"id": a.invite})
    return _out(d, "invite %s revoked (their access, project client and key are gone)" % a.invite)


# ------------------------------------------------------------------ AI keys (a secret: shown once, never logged)
def keep_secret(secret, label, show=None, kind="ai-keys"):
    """A person at a terminal sees the secret once. Agents, pipes and logs do not: it goes to a 0600 file and the output
    names the file. --show prints it anyway."""
    if show is None:
        show = sys.stdout.isatty() and not os.environ.get("LP_AGENT")
    if show:
        return {"secret": secret}
    from .. import util
    d = os.path.join(util.path(kind))
    os.makedirs(d, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    f = os.path.join(d, re.sub(r"[^A-Za-z0-9_.-]", "_", label)[:60] + ".env")
    util.write_private(f, "LOGICPACKS_API_KEY=%s\n" % secret)
    return {"file": f, "hint": hint(secret)}


def hint(secret):
    s = str(secret or "")
    return (s[:6] + "..." + s[-4:]) if len(s) > 14 else "..."


def cmd_ai_key(a):
    if a.action == "new":
        if not a.label:
            raise LpError("lp workspace ai-key new <label>")
        d = _call("POST", _mpath(a, "ai-keys"), {"label": a.label})
        key = d.pop("key", None) or d.pop("secret", None)
        d.pop("env", None)
        if not key:
            return _out(d, "key %s made" % a.label)
        k = keep_secret(key, a.label, True if a.show else None)
        d.update(k)
        if "secret" in k:
            text = ("AI key %s (shown once, store it now):\n%s\nUse it as LOGICPACKS_API_KEY; usage bills your account. "
                    "Revoke: lp workspace ai-key revoke %s" % (a.label, key, a.label))
        else:
            text = ("AI key %s saved to %s (%s), not printed. Use it as LOGICPACKS_API_KEY; usage bills your account. "
                    "Revoke: lp workspace ai-key revoke %s" % (a.label, k["file"], k["hint"], a.label))
        return _out(d, text)
    if a.action == "revoke":
        if not a.label:
            raise LpError("lp workspace ai-key revoke <label>")
        d = _call("DELETE", _mpath(a, "ai-keys"), {"label": a.label})
        return _out(d, "AI key %s revoked" % a.label)
    d = _call("GET", _mpath(a, "ai-keys"))
    keys = d.get("keys") if isinstance(d, dict) else d
    if D.OUT["json"]:
        return _out(d, "")
    if not keys:
        print("no AI keys made on this workspace (lp workspace ai-key new <label>)")
    for k in keys or []:
        print("%-20s %-12s created %s%s" % (k.get("label") or k.get("name"), k.get("hint") or "", _when(k.get("created")),
                                             "  revoked" if k.get("revoked") else ""))
    return 0


# ------------------------------------------------------------------ parsers (from hosted.add_parsers)
def add_parsers(ms):
    def J(x):
        x.add_argument("--json", action="store_true")
        x.add_argument("--machine", help="the LogicPacks workspace (default: this one inside a workspace, else the last used)")
        return x

    def wrap(fn):
        def run(a):
            D.OUT["json"] = bool(getattr(a, "json", False))
            return fn(a)
        return run
    t = ms.add_parser("t3", help="(LogicPacks workspace) projects: the code editor in a folder, with a URL to share: "
                                 "t3 new --folder DIR [--share EMAIL] | ls | stop | open | activity")
    ts = t.add_subparsers(dest="t3_cmd")
    x = J(ts.add_parser("new", help="start a project (one per folder) and print its sign-in URL"))
    x.add_argument("--folder", help="a folder on the workspace (default inside a workspace: the current folder)")
    x.add_argument("--scratch", action="store_true", help="a fresh empty folder")
    x.add_argument("--git", help="clone this git URL")
    x.add_argument("--zip", help="unpack this zip / tar.gz (a file on the workspace)")
    x.add_argument("--title")
    x.add_argument("--share", metavar="EMAIL|@HANDLE", help="also invite this person (the invite link is printed)")
    x.add_argument("--role", choices=ROLES, default="developer", help="their role when shared (default developer)")
    x.set_defaults(fn=wrap(cmd_new))
    x = J(ts.add_parser("ls", help="projects on the workspace"))
    x.set_defaults(fn=wrap(cmd_ls))
    x = J(ts.add_parser("stop", help="stop a project (the folder stays)"))
    x.add_argument("id")
    x.set_defaults(fn=wrap(cmd_stop))
    x = J(ts.add_parser("open", help="a fresh sign-in URL for a project (starts it if stopped)"))
    x.add_argument("id")
    x.set_defaults(fn=wrap(cmd_open))
    x = J(ts.add_parser("activity", help="who did what in a project (each invitee shows by their handle)"))
    x.add_argument("id")
    x.add_argument("--since")
    x.add_argument("--follow", "-f", action="store_true", help="keep printing new activity")
    x.set_defaults(fn=wrap(cmd_activity))
    t.set_defaults(fn=lambda a: t.print_help() or 2)

    x = J(ms.add_parser("share", help="(LogicPacks workspace) invite someone: share @who --preset sandboxed|developer|contributor|yolo "
                                     "[--project t3:ID|PORT]; or share <port|t3:ID> <email|@handle> [--role viewer|developer]"))
    x.add_argument("args", nargs="+", metavar="[TARGET] WHO")
    x.add_argument("--role", choices=ROLES)
    x.add_argument("--preset", help="a Zones preset for a developer invite (lp zones preset ls)")
    x.add_argument("--project", help="the project to share (t3:<id> or a port; default: the newest project)")
    x.add_argument("--days", type=int, help="how long the invite lasts")
    x.add_argument("--yes", action="store_true", help="confirm giving full access (the yolo preset)")
    x.set_defaults(fn=wrap(cmd_share_any))
    x = J(ms.add_parser("shares", help="(LogicPacks workspace) invites on the workspace: who, role, opened, last seen"))
    x.add_argument("--activity", action="store_true", help="with what each person did")
    x.set_defaults(fn=wrap(cmd_shares))
    x = J(ms.add_parser("unshare", help="(LogicPacks workspace) revoke an invite: unshare <invite id>"))
    x.add_argument("invite")
    x.set_defaults(fn=wrap(cmd_unshare))
    x = J(ms.add_parser("ai-key", help="(LogicPacks workspace) managed AI keys on your account: ai-key new <label> | ls | revoke <label>"))
    x.add_argument("action", nargs="?", choices=["new", "ls", "revoke"], default="ls")
    x.add_argument("label", nargs="?")
    x.add_argument("--show", action="store_true", help="print the key even when not at a terminal (agents get a 0600 file)")
    x.set_defaults(fn=wrap(cmd_ai_key))
    from .. import wsweb    # schedules, keep, usage, invites to me, public link, deploy access, levels (through the launcher door)
    wsweb.add_parsers(ms, J, wrap)


# ------------------------------------------------------------------ MCP
_S = {"type": "string"}
_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
_ROLE = {"type": "string", "enum": list(ROLES)}
MCP_TOOLS = [
    {"name": "machine_t3_new", "annotations": dict(_ACT, title="Start a project on a workspace"),
     "description": "Start a Multiplayer Coding project (code editor with terminal, claude, opencode and lp) on the user's LogicPacks "
                    "workspace and return its sign-in URL. Source: folder (a path on the workspace), git (a URL), zip (a file on "
                    "the workspace) or scratch=true. share: an email or @handle to invite (role developer or viewer); the invite "
                    "link comes back even when mail is not set up. One project per folder (asking again reuses it).",
     "inputSchema": {"type": "object", "properties": {"folder": _S, "git": _S, "zip": _S, "scratch": {"type": "boolean"},
                                                      "title": _S, "share": _S, "role": _ROLE, "machine": _S}}},
    {"name": "machine_t3_list", "annotations": dict(_RO, title="List projects"),
     "description": "Projects on the user's LogicPacks workspace: id, port, folder, state.",
     "inputSchema": {"type": "object", "properties": {"machine": _S}}},
    {"name": "machine_share", "annotations": dict(_ACT, title="Share a workspace app or project"),
     "description": "Invite someone (email or @handle) to an app port or a project (target t3:<id>) of the user's workspace as "
                    "viewer or developer. Returns the invite link. Ask the user first.",
     "inputSchema": {"type": "object", "required": ["target", "who"], "properties": {"target": _S, "who": _S, "role": _ROLE,
                                                                                       "machine": _S}}},
    {"name": "machine_shares", "annotations": dict(_RO, title="Workspace invites"),
     "description": "Invites on the user's workspace: who, role, opened, opens, last seen; activity=true adds what each did.",
     "inputSchema": {"type": "object", "properties": {"activity": {"type": "boolean"}, "machine": _S}}},
    {"name": "machine_ai_key_new", "annotations": dict(_ACT, title="Make a managed AI key"),
     "description": "Make a managed LogicPacks AI key on the user's account (usage bills them; 5 per workspace). The key is "
                    "not returned: it is saved to a 0600 file whose path comes back. Ask the user first.",
     "inputSchema": {"type": "object", "required": ["label"], "properties": {"label": _S, "machine": _S}}},
]


def mcp_handlers(M):
    def m(a):
        return ["--machine", a["machine"]] if a.get("machine") else []

    def new(a):
        args = ["machine", "t3", "new"] + m(a)
        for k in ("folder", "git", "zip", "title", "share", "role"):
            if a.get(k):
                args += ["--" + k, str(a[k])]
        if a.get("scratch"):
            args.append("--scratch")
        return M._json(args)

    return {"machine_t3_new": new,
            "machine_t3_list": lambda a: M._json(["machine", "t3", "ls"] + m(a)),
            "machine_share": lambda a: M._json(["machine", "share", a["target"], a["who"]] + m(a)
                                               + (["--role", a["role"]] if a.get("role") else [])),
            "machine_shares": lambda a: M._json(["machine", "shares"] + m(a) + (["--activity"] if a.get("activity") else [])),
            "machine_ai_key_new": lambda a: M._json(["machine", "ai-key", "new", a["label"]] + m(a))}
