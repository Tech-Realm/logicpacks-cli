"""LogicPacks Workspaces (hosted): `logicpacks workspace up` gives you a persistent Linux workspace on LogicPacks community
hardware, reachable with plain ssh (no other install), with snapshots and archive storage. Same account and credits as
LogicPacks Deploy.

    uvx logicpacks@latest workspace up                    a workspace (image base, size small) + how to connect
    logicpacks workspace up --from python|node|ai|cyber   an official image, or one of your snapshots
    logicpacks workspace up --repo github.com/o/r         with the repo cloned (logicpacks add --clone)
    logicpacks workspace ssh [name]                       a shell (or: ssh -p 2200 m.logicpacks.io)
    logicpacks workspace snapshot [name] | snapshots | restore <snapshot> | archive [machine] | stop | start | destroy
    logicpacks workspace credits | keys [add PUBKEY] | ports add <port> | images

Without an account, `workspace up` creates one tied to your ssh key (guest tier; `--handle` picks the name). Agents: the
same commands with --json, or the MCP tools machine_up, machine_ssh_info, machine_snapshot, machine_restore, machine_list.
Workspaces, invites and AI keys on a workspace (`workspace t3 new --folder DIR --share EMAIL`, `workspace share`, `workspace ai-key`):
lp/machine/t3.py, MCP tools machine_t3_new, machine_t3_list, machine_share, machine_shares, machine_ai_key_new.
"""
import json
import os
import re
import shutil
import subprocess
import sys

from .. import deploy as D
from ..util import LpError

FRONT_HOST = os.environ.get("LPM_FRONT_HOST") or "m.logicpacks.io"
FRONT_PORT = int(os.environ.get("LPM_FRONT_PORT") or "2200")
NOTICE = ("Runs on production-grade servers with redundancy: cloud servers take over if our main server goes down. Your data is snapshotted; apps fall back to a cached copy. Snapshot often. "
          "Paid tier on global servers with priority and higher uptime: join the waitlist (logicpacks deploy waitlist --paid --email you@example.com).")
TERMS = "https://logicpacks.io/machines/terms"
HOSTED_IMAGES = ("base", "python", "node", "fullstack", "data", "ai", "cyber", "ubuntu-24.04")


def api_base():
    return (os.environ.get("LPM_API") or D.API).rstrip("/") + "/v1/machines"


def call(method, path="", body=None, auth=True, timeout=600):
    h = {}
    if auth:
        h["Authorization"] = "Bearer " + D.lpd_token()
    code, d = D.http(method, api_base() + path, body, h, timeout=timeout)
    new = D.workspace_token(h["Authorization"][7:]) if code == 401 and auth else None
    if new:
        os.environ["LPD_TOKEN"] = new
        code, d = D.http(method, api_base() + path, body, {"Authorization": "Bearer " + new}, timeout=timeout)
    if code >= 300:
        if d.get("error") == "origin_offline" and d.get("message"):      # our servers are restarting
            d = dict(d, error="%s. Run the same command again." % str(d["message"]).rstrip("."))
        only = d.get("kind") == "launcher_only"          # that sentence is written for the person: shown as it is
        e = LpError(str(d.get("error")) if only and d.get("error") else "LogicPacks Workspaces: %s" % (d.get("error") or d), code=2)
        e.http, e.kind = code, d.get("kind")
        raise e
    return d


def out(obj, text):
    if D.OUT["json"]:
        sys.stdout.write(json.dumps(obj, indent=2, default=str) + "\n")
    else:
        print(text)
    return 0


# ------------------------------------------------------------------ ssh key + account
def key_paths():
    for n in ("id_ed25519", "id_ecdsa", "id_rsa"):
        p = os.path.expanduser("~/.ssh/" + n)
        if os.path.exists(p) and os.path.exists(p + ".pub"):
            return p, p + ".pub"
    p = os.path.join(os.path.expanduser(os.environ.get("LP_HOME") or "~/.logicpacks"), "machines", "id_ed25519")
    if not os.path.exists(p):
        if not shutil.which("ssh-keygen"):
            raise LpError("ssh-keygen not found: install OpenSSH (Windows: Settings > Optional features > OpenSSH Client)")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "logicpacks-machine", "-f", p], check=True)
    return p, p + ".pub"


def pubkey():
    return open(key_paths()[1]).read().strip()


def key_login():
    """This computer's ssh key already has an account (made with `ssh m.logicpacks.io`): prove it with an ssh signature
    over a fresh challenge and get a token. None when the key has no account."""
    ch = call("GET", "/challenge", auth=False)
    p = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", key_paths()[0], "-n", ch["namespace"]], input=ch["nonce"],
                       capture_output=True, text=True)
    if p.returncode:
        return None
    try:
        return call("POST", "/token", {"pubkey": pubkey(), "nonce": ch["nonce"], "signature": p.stdout, "label": "cli"}, auth=False)
    except LpError as e:
        if "no account" in str(e):
            return None
        raise


def ensure_account(handle=None, accept=False):
    """A LogicPacks account on this computer (the Deploy token), and this computer's ssh key linked to it."""
    if not D.secret(D.LPD_KEY, ["LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"]):
        d = key_login()
        if d:
            D.store_secret(D.LPD_KEY, d["token"], D.API.split("/")[2])
            if not D.OUT["json"]:
                print("Signed in as @%s with this computer's ssh key." % d["handle"])
            return
        if not accept and D.secret("LOGICPACKS_API_KEY", ["LOGICPACKS_API_KEY"]):
            return True              # signed in with `lp login`: it can start and stop workspaces, not make one or add an ssh key. Never offer a second account
        if not accept:
            if not sys.stdin.isatty():
                raise LpError("no LogicPacks account on this computer yet: read %s and pass --accept-terms (and --handle NAME), "
                              "or run `ssh -p %d %s` once" % (TERMS, FRONT_PORT, FRONT_HOST))
            print(NOTICE)
            if input("Accept the terms at %s? [y/N] " % TERMS).strip().lower() not in ("y", "yes"):
                raise LpError("terms not accepted")
        if not handle:
            handle = re.sub(r"[^a-z0-9-]", "", (os.environ.get("USER") or os.environ.get("USERNAME") or "me").lower())[:20]
            if sys.stdin.isatty():
                handle = input("Pick a handle [%s]: " % handle).strip().lower() or handle
        d = call("POST", "/signup", {"pubkey": pubkey(), "handle": handle, "accept_terms": True}, auth=False)
        D.store_secret(D.LPD_KEY, d["token"], D.API.split("/")[2])
        if not D.OUT["json"]:
            print("Signed in as @%s (%s tier, %s credits). Your ssh key is your login." % (d["handle"], d["tier"], d["credits"]))
        return
    if os.environ.get("LP_MACHINE"):
        return                       # a workspace adds no ssh key to the account: everyone with a shell in it could use that key
    try:
        call("POST", "/keys", {"pubkey": pubkey(), "label": "cli " + (os.uname().nodename if hasattr(os, "uname") else "pc")})
    except LpError as e:
        if getattr(e, "kind", None) == "launcher_only":
            return                   # everything but ssh from here works without the key
        if "another account" in str(e):
            raise LpError("this computer's ssh key (%s) belongs to another LogicPacks account" % key_paths()[1])
        raise


def ssh_argv(name=None, extra=None):
    key = key_paths()[0]
    target = ("%s@%s" % (name, FRONT_HOST)) if name else FRONT_HOST
    return ["ssh", "-p", str(FRONT_PORT), "-i", key, "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new",
            target] + list(extra or [])


def connect_text(m):
    lines = ["workspace %s (%s, %s) is %s" % (m["name"], m["image"], m["size"], m["state"]),
             "  shell:        logicpacks workspace ssh %s     (or: ssh -p %d %s@%s)" % (m["name"], FRONT_PORT, m["name"], FRONT_HOST)]
    if m.get("ssh_direct"):
        lines.append("  direct TCP:   %s" % m["ssh_direct"])
        lines.append("  VS Code / Cursor Remote-SSH, add to ~/.ssh/config:\n" + "\n".join("    " + l for l in m["ssh_config"].splitlines()))
    lines.append("  forward a port: ssh -p %d -L 8000:localhost:8000 %s@%s" % (FRONT_PORT, m["name"], FRONT_HOST))
    lines.append("  " + NOTICE)
    return "\n".join(lines)


# ------------------------------------------------------------------ commands
def cmd_up(a):
    D.OUT["json"] = bool(getattr(a, "json", False))
    by_key = ensure_account(getattr(a, "handle", None), getattr(a, "accept_terms", False))
    src = a.source or (a.image if a.image and a.image not in ("ubuntu-24.04",) else None)
    if a.image == "ubuntu-24.04":
        src = "base"
    body = {"size": a.size, "name": a.name, "from": src}
    lst = call("GET")
    existing = None
    if not a.new and not src and not a.name and lst.get("machines"):
        existing = sorted(lst["machines"], key=lambda m: m.get("last_active") or 0)[-1]
    if existing:
        m = call("POST", "/%s/start" % existing["name"])["machine"] if existing["state"] != "running" else existing
        if existing["state"] == "archived":
            m = call("POST", "/%s/restore" % existing["name"], {})["machine"]
    elif by_key:
        raise LpError("a new workspace is made in the launcher: https://logicpacks.io/m. The sign-in from `lp login` can start the ones you have: lp workspace up", code=2)
    else:
        m = call("POST", "/new", body)["machine"]
    if a.repo:
        repo = re.sub(r"^https?://", "", a.repo).rstrip("/")
        repo = repo[:-4] if repo.endswith(".git") else repo
        cmd = "cd ~ && (logicpacks add %s --clone || git clone https://%s)" % (repo, repo)
        p = subprocess.run(ssh_argv(m["name"], [cmd]), capture_output=D.OUT["json"], text=True)
        m["repo"] = {"repo": repo, "ok": p.returncode == 0}
    m["notice"] = NOTICE
    return out(m, connect_text(m) + ("\n  This computer's ssh key is not in your account yet. To use ssh from here, add it in the launcher: https://logicpacks.io/m" if by_key else ""))


def cmd_ssh(a, name=None):
    argv = ssh_argv(name or getattr(a, "id", None))      # never a.cmd: that is the parser's own "workspace", and ssh would run it
    try:   # the fast route (lp/sshws.py): same ssh, carried to the closest edge; falls back to the port by itself
        from .. import sshcmd
        argv[1:1] = ["-o", "ProxyCommand=" + sshcmd.proxy_command(), "-o", "ServerAliveInterval=30"]
    except Exception:
        pass
    return subprocess.call(argv)


def cmd_ls(a):
    d = call("GET")
    if D.OUT["json"]:
        return out(d, "")
    print("%-20s %-10s %-7s %-9s %s" % ("MACHINE", "IMAGE", "SIZE", "STATE", "SNAPSHOTS"))
    for m in d["machines"]:
        print("%-20s %-10s %-7s %-9s %s" % (m["name"], m["image"], m["size"], m["state"],
                                            ", ".join(s["name"] for s in m.get("snapshots") or [] if s["kind"] == "named") or "-"))
    c = d["credits"]
    print("credits %s (burning %s/h), storage %s GB, tier %s" % (c["balance"], c["burn_per_hour_now"], c["storage_gb"], c["tier"]))
    return 0


def _cur(a):
    if getattr(a, "machine", None):
        return a.machine
    ms = call("GET")["machines"]
    if not ms:
        raise LpError("no workspace yet: logicpacks workspace up")
    return sorted(ms, key=lambda m: m.get("last_active") or 0)[-1]["name"]


def cmd_info(a):
    m = call("GET", "/" + (a.name or _cur(a)))["machine"]
    return out(m, connect_text(m))


def cmd_snapshot(a):
    s = call("POST", "/%s/snapshot" % _cur(a), {"name": a.name})["snapshot"]
    return out(s, "snapshot %s saved. Continue from it on a new workspace: logicpacks workspace up --from %s" % (s["name"], s["name"]))


def cmd_snapshots(a):
    d = call("GET", "/snapshots")
    if D.OUT["json"]:
        return out(d, "")
    for s in d["snapshots"]:
        print("%-24s %-6s %-20s %6s MB  %s" % (s["name"], s["kind"], s.get("machine") or "-", s["size_mb"], s["state"]))
    return 0


def cmd_restore(a):
    names = {m["name"]: m for m in call("GET")["machines"]}
    if a.what in names and names[a.what]["state"] == "archived":
        m = call("POST", "/%s/restore" % a.what, {})["machine"]
        return out(m, "workspace %s is back from the archive.\n%s" % (a.what, connect_text(m)))
    m = call("POST", "/%s/restore" % _cur(a), {"snapshot": a.what})["machine"]
    return out(m, "workspace %s restored to snapshot %s" % (m["name"], a.what))


def cmd_simple(a):
    name = getattr(a, "name", None) or _cur(a)
    if a.act == "destroy":
        d = call("DELETE", "/" + name, {})
        return out(d, "workspace %s deleted (named snapshots stay: logicpacks workspace snapshots)" % name)
    m = call("POST", "/%s/%s" % (name, a.act), {})["machine"]
    extra = {"archive": " (%s MB compressed; logicpacks workspace restore %s brings it back)" % (m.get("archive_mb", 0), name)}.get(a.act, "")
    return out(m, "workspace %s: %s%s" % (name, m["state"], extra))


def cmd_credits(a):
    c = call("GET", "/credits")
    return out(c, "@%s: %s credits (%s tier), burning %s/h now; storage %s GB (%s GB free); resets %s\n%s"
               % (c["handle"], c["balance"], c["tier"], c["burn_per_hour_now"], c["storage_gb"], c["storage_free_gb"], c["resets"], c["note"]))


def cmd_keys(a):
    if a.action == "add":
        if os.environ.get("LP_MACHINE"):
            raise LpError("ssh keys are added to your account in the launcher, not from inside a workspace: https://logicpacks.io/m", code=2)
        if ensure_account():
            raise LpError("ssh keys are added to your account in the launcher: https://logicpacks.io/m", code=2)
        k = call("POST", "/keys", {"pubkey": a.pubkey or pubkey(), "label": a.label or "key"})
        return out(k, "added %s" % k["fp"])
    d = call("GET", "/keys")
    return out(d, "\n".join("%s  %s" % (k["fp"], k["label"]) for k in d["keys"]))


def cmd_ports(a):
    name = _cur(a)
    if a.action == "add":
        d = call("POST", "/%s/ports" % name, {"port": a.port})
        return out(d, "%s:%d -> %s port %s" % (FRONT_HOST, d["port"], name, a.port))
    m = call("GET", "/" + name)["machine"]
    return out(m["ports"], "\n".join("%s -> port %s" % (p["public"], p["target"]) for p in m["ports"]) or "no public ports")


def cmd_images(a):
    d = call("GET", "/images", auth=False)
    return out(d, "\n".join("%-10s %5s MB  %s" % (i["name"], i.get("size_mb", "-"), i["about"]) for i in d["images"] if i.get("ready")))


# ------------------------------------------------------------------ parser hooks (lp/machine/cli.py)
def want_hosted(a):
    """`workspace up` goes to LogicPacks Workspaces when no own/rented provider is asked for: no image, a hosted image name,
    --size / --from / --repo / --hosted, or --provider logicpacks."""
    if getattr(a, "provider", "auto") == "logicpacks" or getattr(a, "hosted", False):
        return True
    if getattr(a, "on", None) or getattr(a, "gpu", None) or getattr(a, "provider", "auto") not in ("auto",):
        return False
    return (not getattr(a, "image", None) or getattr(a, "size", None) or getattr(a, "source", None) or getattr(a, "repo", None)
            or a.image in HOSTED_IMAGES and a.image not in ("dev",))


def add_up_args(x):
    x.add_argument("--size", choices=["small", "medium", "large"], help="LogicPacks workspace size (small 0.5 vCPU/512 MB, 1 credit/h)")
    x.add_argument("--from", dest="source", help="LogicPacks workspace: an image (base, python, node, fullstack, data, ai, cyber) or your snapshot")
    x.add_argument("--repo", help="LogicPacks workspace: clone this GitHub repo there (logicpacks add --clone)")
    x.add_argument("--name", help="LogicPacks workspace name")
    x.add_argument("--new", action="store_true", help="LogicPacks workspace: always a new workspace (default: resume your last one)")
    x.add_argument("--hosted", action="store_true", help="use LogicPacks Workspaces (default when no image/provider is given)")
    x.add_argument("--handle", help="LogicPacks account handle for a first sign-in")
    x.add_argument("--accept-terms", action="store_true", help="accept %s (first sign-in)" % TERMS)


def add_parsers(ms):
    def J(x):
        x.add_argument("--json", action="store_true")
        return x

    def wrap(fn):
        def run(a):
            D.OUT["json"] = bool(getattr(a, "json", False))
            return fn(a)
        return run
    x = J(ms.add_parser("snapshot", help="(LogicPacks workspace) save a snapshot: instant, keeps everything on the workspace"))
    x.add_argument("name", nargs="?")
    x.add_argument("--machine")
    x.set_defaults(fn=wrap(cmd_snapshot))
    x = J(ms.add_parser("snapshots", help="(LogicPacks workspace) your snapshots"))
    x.set_defaults(fn=wrap(cmd_snapshots))
    x = J(ms.add_parser("restore", help="(LogicPacks workspace) restore <snapshot> into your workspace, or bring an archived workspace back"))
    x.add_argument("what")
    x.add_argument("--machine")
    x.set_defaults(fn=wrap(cmd_restore))
    for act, h in (("archive", "compress a workspace to archive storage (frees the fast disk; restore brings it back)"),
                   ("stop", "stop a workspace (no credits while stopped; files stay)"), ("start", "start a stopped workspace"),
                   ("destroy", "delete a workspace (named snapshots stay)")):
        x = J(ms.add_parser(act, help="(LogicPacks workspace) " + h))
        x.add_argument("name", nargs="?")
        x.set_defaults(fn=wrap(cmd_simple), act=act)
    x = J(ms.add_parser("info", help="(LogicPacks workspace) connection info: ssh command, direct TCP port, VS Code config"))
    x.add_argument("name", nargs="?")
    x.set_defaults(fn=wrap(cmd_info))
    x = J(ms.add_parser("hosted", help="(LogicPacks workspace) list your LogicPacks workspaces, snapshots and credits"))
    x.set_defaults(fn=wrap(cmd_ls))
    x = J(ms.add_parser("credits", help="(LogicPacks workspace) credits balance and burn"))
    x.set_defaults(fn=wrap(cmd_credits))
    x = J(ms.add_parser("keys", help="(LogicPacks workspace) ssh keys that open your account: keys | keys add [PUBKEY]"))
    x.add_argument("action", nargs="?", choices=["ls", "add"], default="ls")
    x.add_argument("pubkey", nargs="?")
    x.add_argument("--label")
    x.set_defaults(fn=wrap(cmd_keys))
    x = J(ms.add_parser("ports", help="(LogicPacks workspace) public TCP ports: ports | ports add <port>"))
    x.add_argument("action", nargs="?", choices=["ls", "add"], default="ls")
    x.add_argument("port", nargs="?", type=int)
    x.add_argument("--machine")
    x.set_defaults(fn=wrap(cmd_ports))
    x = J(ms.add_parser("catalog", help="(LogicPacks workspace) official images: base, python, node, fullstack, data, ai, cyber"))
    x.set_defaults(fn=wrap(cmd_images))
    from . import t3   # workspaces, invites and AI keys on a machine: t3 new|ls|stop|open|activity, share, shares, unshare, ai-key
    t3.add_parsers(ms)


# ------------------------------------------------------------------ MCP
_S = {"type": "string"}
_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_ACT = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
MCP_TOOLS = [
    {"name": "machine_up", "annotations": dict(_ACT, title="Get a LogicPacks workspace"),
     "description": "Give the user a persistent Linux workspace on LogicPacks (ssh access, snapshots, archive; free credits). Resumes "
                    "their last workspace unless new=true. image: base|python|node|fullstack|data|ai|cyber or one of their "
                    "snapshots. repo: github.com/owner/repo to clone there (logicpacks add --clone). Returns the ssh command, "
                    "the direct TCP port and a VS Code Remote-SSH config. Free workspaces run on production-grade servers "
                    "with redundancy: tell the user to snapshot often.",
     "inputSchema": {"type": "object", "properties": {"image": _S, "size": {"type": "string", "enum": ["small", "medium", "large"]},
                                                      "repo": _S, "name": _S, "new": {"type": "boolean"}, "handle": _S}}},
    {"name": "machine_ssh_info", "annotations": dict(_RO, title="Workspace connection info"),
     "description": "How to connect to the user's LogicPacks workspace (default: the last used): ssh command, direct TCP port, "
                    "VS Code / Cursor Remote-SSH config.",
     "inputSchema": {"type": "object", "properties": {"name": _S}}},
    {"name": "machine_snapshot", "annotations": dict(_ACT, title="Snapshot a workspace"),
     "description": "Save an instant snapshot of the user's LogicPacks workspace (everything on it). Continue from it later with "
                    "machine_up image=<snapshot> or machine_restore.",
     "inputSchema": {"type": "object", "properties": {"name": _S, "machine": _S}}},
    {"name": "machine_restore", "annotations": dict(_ACT, title="Restore a workspace"),
     "description": "Restore the user's workspace to a snapshot (snapshot=<name>), or bring an archived workspace back (snapshot=<workspace name>).",
     "inputSchema": {"type": "object", "required": ["snapshot"], "properties": {"snapshot": _S, "machine": _S}}},
    {"name": "machine_list", "annotations": dict(_RO, title="List workspaces"),
     "description": "The user's LogicPacks workspaces (state, image, size), snapshots, credits and storage.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def mcp_handlers(M):
    def up(a):
        args = ["machine", "up", "--hosted"]
        if a.get("image"):
            args += ["--from", a["image"]]
        for k in ("size", "repo", "name", "handle"):
            if a.get(k):
                args += ["--" + k, a[k]]
        if a.get("new"):
            args.append("--new")
        if a.get("handle"):
            args.append("--accept-terms")
        return M._json(args)

    def info(a):
        return M._json(["machine", "info"] + ([a["name"]] if a.get("name") else []))

    def snap(a):
        return M._json(["machine", "snapshot"] + ([a["name"]] if a.get("name") else []) +
                       (["--machine", a["machine"]] if a.get("machine") else []))

    def restore(a):
        return M._json(["machine", "restore", a["snapshot"]] + (["--machine", a["machine"]] if a.get("machine") else []))

    def ls(a):
        return M._json(["machine", "hosted"])
    return {"machine_up": up, "machine_ssh_info": info, "machine_snapshot": snap, "machine_restore": restore, "machine_list": ls}
