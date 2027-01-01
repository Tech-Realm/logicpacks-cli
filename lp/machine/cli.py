"""`lp machine ...` commands. Registered from lp/cli.py with one line: machine_cli.add_parser(sub)."""
import argparse
import json
import os
import socket
import subprocess
import sys
import time

from .. import money, util
from ..util import LpError


def _j(o):
    sys.stdout.write(json.dumps(o, indent=2, default=str) + "\n")


def _reap_quietly():
    if os.environ.get("LP_MACHINE_NO_REAP"):
        return
    try:
        from . import core
        core.reap(orphan_every=600)
    except Exception:
        pass


def cmd_up(a):
    from . import hosted
    if hosted.want_hosted(a):   # LogicPacks Machines (persistent, ssh, snapshots): lp/machine/hosted.py
        return hosted.cmd_up(a)
    from . import core
    _reap_quietly()
    rec = core.up(a.image, gpu=a.gpu, max_price=a.max_price, max_hours=a.max_hours, provider=a.provider, space=a.space,
                  label=a.label, spot=a.spot, no_health=a.no_health, keep_on_fail=a.keep_on_fail, disk_gb=a.disk, quiet=a.json,
                  on=a.on, allow_rent=a.allow_rent)
    if a.json:
        _j(_public(rec))
    else:
        print("%s ready (%s on %s%s). Health: %s" % (rec["id"], rec["image"], rec["provider"],
              ", %s %s" % (rec.get("gpu"), money.money(rec["dph"], "/h")) if rec.get("dph") else "", (rec.get("health") or {}).get("line", "skipped")))
        print("  lp machine exec %s -- <cmd>     lp machine down %s     (auto-destroy: idle %s min, deadline %s UTC)"
              % (rec["id"], rec["id"], rec["idle_minutes"], time.strftime("%H:%M", time.gmtime(rec["deadline"]))))
    return 0


def _public(r):
    keep = ("id", "image", "provider", "state", "gpu", "dph", "created", "deadline", "space", "provider_id", "node", "ip",
            "health", "timings", "end_reason", "ended", "geo", "max_price", "max_hours", "public_ip")
    o = {k: r.get(k) for k in keep if r.get(k) is not None}
    from . import store
    o["cost_usd"] = round(store.cost_of(r), 4)
    return o


def cmd_setup(a):
    from . import core
    _reap_quietly()
    rec = core.setup(a.target, zip_path=a.zip, gpu=a.gpu, max_price=a.max_price, max_hours=a.max_hours, provider=a.provider,
                     spot=a.spot, keep_on_fail=a.keep_on_fail, disk_gb=a.disk, quiet=a.json, on=a.on, allow_rent=a.allow_rent)
    if a.json:
        _j(_public(rec))
    else:
        print("%s ready (%s on %s). Health: %s" % (rec["id"], rec["image"], rec["provider"], (rec.get("health") or {}).get("line", "-")))
    return 0


def cmd_add(a):
    from . import hosts
    if a.proxmox:
        n = hosts.add_proxmox(a.name, a.proxmox, remote_ssh=a.remote_ssh, storage=a.storage, bridge=a.bridge,
                              ostemplate=a.ostemplate, gw=a.gw, emulator=a.emulator, sandbox=a.sandbox_host)
        print("added Proxmox node %s (%s)%s%s" % (a.name, n["ssh"], ", Android emulator host" if a.emulator else "",
                                                  ", sandbox VM host" if a.sandbox_host else ""))
        return 0
    if a.ssh:
        hosts.add(a.name, a.ssh, jump=a.jump, key=a.key, port=a.port, mode=a.mode)
        print("added own machine %s (%s). Checking it:" % (a.name, a.ssh))
        rc = hosts.doctor(a.name)
        print("use it: lp machine up <image> --on %s   (auto routing tries: local, then your own machines, in order)" % a.name)
        _route_names(a)
        return rc
    return _route_names(a)


def cmd_rm(a):
    from . import hosts
    if hosts.remove(a.name):
        print("forgot own machine %s" % a.name)
    if hosts.remove_proxmox(a.name):
        print("forgot Proxmox node %s" % a.name)
    return _route_names(a)


def cmd_doctor(a):
    from . import hosts
    return hosts.doctor(a.name, fix=a.fix)


def _route_names(a):
    from .. import routes
    return routes.cmd_machine(a)


def _declared():
    from .. import util
    try:
        return util.config().get("machines", [])
    except Exception:
        return []


def _no_own_machines(a):
    """`workspace ls` with no own or rented machine here: the LogicPacks workspaces of the account, or that a sign-in is needed
    to see them (never 'no machines' to someone whose workspaces are on their account)."""
    from .. import deploy as D
    from ..util import LpError
    if not (D.secret(D.LPD_KEY, ["LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN"]) or D.secret("LOGICPACKS_API_KEY", ["LOGICPACKS_API_KEY"])):
        print("Not signed in: run `lp login` to see your LogicPacks workspaces. (No own machines are set up on this computer "
              "either: lp workspace add NAME --ssh user@host.)")
        return 0
    from . import hosted
    try:
        return hosted.cmd_ls(a)
    except LpError as e:
        print("no own machines here, and your LogicPacks workspaces could not be listed: %s" % e)
        return 1


def cmd_ls(a):
    from . import store, providers
    _reap_quietly()
    if not a.json and _declared():
        print("declared for pack routes: %s" % ", ".join(_declared()))
    recs = store.all_records() if a.all else store.live_records()
    if a.json:
        _j([_public(r) for r in recs])
        return 0
    if not recs:
        return _no_own_machines(a)
    u = money.usd()
    print("%-22s %-8s %-12s %-10s %-14s %-9s %-10s %s" % ("ID", "PROV", "IMAGE", "STATE", "GPU", "$/H" if u else "CREDITS/H",
                                                         "COST" if u else "CREDITS", "ENDS(UTC)"))
    for r in recs:
        print("%-22s %-8s %-12s %-10s %-14s %-9s %-10s %s" % (
            r["id"], r["provider"], r["image"], r.get("state"), (r.get("gpu") or "-")[:14],
            (("%.3f" % r["dph"]) if u else "%.1f" % money.credits(r["dph"])) if r.get("dph") else "free",
            ("$%.3f" % store.cost_of(r)) if u else "%.1f" % money.credits(store.cost_of(r)),
            time.strftime("%m-%d %H:%M", time.gmtime(r.get("ended") or r["deadline"]))))
    return 0


def cmd_status(a):
    from . import store, providers
    r = store.load(a.id)
    out = _public(r)
    if r.get("state") not in ("destroyed",):
        prov = providers.get(r["provider"])
        out["provider_status"] = prov.status(r)
        try:
            p = prov.run(r, "cat /run/lp/guard.json 2>/dev/null", capture=True, check=False, timeout=30)
            out["guard"] = json.loads(p.stdout) if p.stdout.strip() else None
        except Exception:
            pass
    _j(out)
    return 0


def cmd_exec(a):
    from . import core
    argv = list(a.cmd or [])
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise LpError("usage: lp machine exec <id> [--keys A,B] [--detach] -- <command>")
    cmd = argv[0] if len(argv) == 1 else " ".join(_shq(x) for x in argv)
    keys = [k.strip() for k in (a.keys or "").split(",") if k.strip()] or None
    return core.exec_(a.id, cmd, keys=keys, detach=a.detach, cwd=a.cwd, tty=a.tty)


def _shq(x):
    import shlex
    return shlex.quote(x)


def cmd_ssh(a):
    from . import core, providers, store
    if not a.id or not any(r["id"] == a.id for r in store.live_records()):
        from . import hosted   # a LogicPacks machine name (or the last used one)
        return hosted.cmd_ssh(a)
    rec = core.live(a.id)
    argv = providers.get(rec["provider"]).ssh_argv(rec)
    return subprocess.call(argv)


def cmd_cp(a):
    from . import core
    return core.cp(a.src, a.dst)


def cmd_logs(a):
    from . import core
    return core.logs(a.id, job=a.job, n=a.n, follow=a.follow)


def cmd_jobs(a):
    from . import core
    print(core.jobs(a.id))
    return 0


def cmd_wait(a):
    from . import core
    code = core.wait_job(a.id, a.job, timeout=a.timeout)
    print("job %s exited %d" % (a.job, code))
    return code


def cmd_keepalive(a):
    from . import core, providers
    rec = core.live(a.id)
    providers.get(rec["provider"]).run(rec, "true", capture=True)
    print("heartbeat sent to %s" % rec["id"])
    return 0


def cmd_down(a):
    from . import core, store
    ids = [r["id"] for r in store.live_records()] if a.all else a.ids
    if not ids:
        raise LpError("usage: lp machine down <id> [<id>...] | --all")
    rc = 0
    for mid in ids:
        try:
            r = core.down(mid, reason=a.reason or "lp machine down")
            print("%s destroyed (cost %s)" % (r["id"], money.money(store.cost_of(r))))
        except LpError as e:
            sys.stderr.write("lp: %s: %s\n" % (mid, e))
            rc = 1
    return rc


def cmd_tunnel(a):
    from . import core, providers
    rec = core.live(a.id)
    prov = providers.get(rec["provider"])
    if rec["provider"] == "android" and str(a.port) == "adb":
        return prov.tunnel_adb(rec, a.local)
    port = int(a.port)
    local = a.local or _free_port(port)
    print("forwarding 127.0.0.1:%d -> %s:%d (Ctrl-C to stop)" % (local, rec["id"], port))
    sys.stdout.flush()
    if rec["provider"] in ("sandbox", "local", "ssh"):
        return prov.forward(rec, port, local)
    return subprocess.call(prov.tunnel_argv(rec, port, local))


def _free_port(pref):
    for p in [pref] + list(range(pref + 1, pref + 50)):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    raise LpError("no free local port near %d" % pref)


def cmd_images(a):
    from . import images
    imgs = images.all_images()
    if a.json:
        _j([{k: v for k, v in i.items() if k != "dir"} for i in imgs])
        return 0
    for i in imgs:
        st = i.get("status") or "ready"
        print("%-12s %-9s gpu=%-9s on %-30s %s" % (i["name"], st, i["gpu"], ",".join(i["providers"]), i["summary"]))
        if st != "ready" and i.get("status_note"):
            print("%-12s           %s" % ("", i["status_note"]))
    print("\nlp machine up <image> [--on local|NAME] [--gpu any] [--allow-rent] [--max-hours 2]   (your own machines first; "
          "lp machine doctor shows what runs where)")
    return 0


def cmd_offers(a):
    from .vastapi import Vast
    from . import store
    vc = store.config()["vast"]
    v = Vast()
    try:
        offers = v.search(gpu=a.gpu, max_price=a.max_price, on_demand=not a.spot, min_reliability=vc["min_reliability"],
                          min_inet_down=vc["min_inet_down"], disk_gb=a.disk or vc["disk_gb"], exclude_countries=vc["exclude_countries"],
                          limit=a.n)
    finally:
        v.close()
    rows = [{"offer": o["id"], "gpu": o["gpu_name"], "dph": round(o["dph_total"], 4), "min_bid": round(o.get("min_bid") or 0, 4),
             "reliability": round(o.get("reliability2") or 0, 4), "geo": o.get("geolocation"), "inet_down": o.get("inet_down"),
             "cuda": o.get("cuda_max_good"), "gpu_ram_gb": round((o.get("gpu_ram") or 0) / 1000)} for o in offers]
    if a.json:
        _j(rows)
    else:
        for r in rows:
            print("%-10s %-14s %-16s bid>%-16s rel=%s cuda=%s %sGB %s" % (r["offer"], r["gpu"], money.money(r["dph"] or 0, "/h"),
                                                                       money.money(r["min_bid"] or 0, "/h"), r["reliability"], r["cuda"],
                                                                       r["gpu_ram_gb"], r["geo"]))
    return 0


def cmd_spend(a):
    from . import store
    _reap_quietly()
    s = store.summary()
    try:
        if not a.offline:
            from .vastapi import Vast
            v = Vast()
            s["vast_credit_usd"] = round(v.credit(), 2)
            v.close()
    except Exception as e:
        s["vast_credit_usd"] = "unavailable (%s)" % str(e)[:60]
    s["credit_floor_usd"] = store.config()["credit_floor_usd"]
    s["ledger"] = store.ledger_path()
    if a.json:
        _j(s)
        return 0
    M = money.money
    vc = s["vast_credit_usd"]
    print("today (UTC): %s spent, %s worst case committed by live machines, daily cap %s" %
          (M(s["today_spent_usd"]), M(s["today_committed_usd"]), M(s["daily_cap_usd"])))
    print("all time:    %s   GPU account balance: %s (floor %s)" % (M(s["total_spent_usd"]), M(vc) if isinstance(vc, (int, float)) else vc,
                                                                  M(s["credit_floor_usd"])))
    for m in s["machines"]:
        if m.get("dph"):
            print("  %-22s %-14s %s  %s  %s  %s" % (m["id"], m.get("gpu") or "", M(m["dph"], "/h"), M(m["cost_usd"]), m["state"], m.get("end_reason") or ""))
    print("ledger: %s  (SPEND.md next to it)" % s["ledger"])
    return 0


def cmd_config(a):
    from . import store
    if a.key:
        if a.value is None:
            cfg = store.config()
            cur = cfg
            for p in a.key.split("."):
                cur = cur[p]
            _j(cur)
            return 0
        old, new = store.set_config(a.key, a.value)
        print("%s: %s -> %s" % (a.key, old, new))
        return 0
    _j(store.config())
    return 0


def cmd_reap(a):
    from . import core
    acts = core.reap(verbose=True)
    if not acts:
        print("nothing to reap")
    return 0


REAPER_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>io.logicpacks.machine-reaper</string>
<key>ProgramArguments</key><array>%s</array>
<key>StartInterval</key><integer>300</integer>
<key>RunAtLoad</key><true/>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>%s</dict>
<key>StandardOutPath</key><string>%s</string><key>StandardErrorPath</key><string>%s</string>
</dict></plist>
"""


def cmd_reaper(a):
    """install/uninstall the 5-minute local reaper (launchd on macOS, systemd --user on Linux)."""
    from .. import keyd
    from . import store
    if a.action == "run":
        return cmd_reap(a)
    log = os.path.join(store.mdir(), "reaper.log")
    argv = keyd.lp_command() + ["machine", "reap"]
    if sys.platform == "darwin":
        p = os.path.expanduser("~/Library/LaunchAgents/io.logicpacks.machine-reaper.plist")
        if a.action == "uninstall":
            subprocess.call(["launchctl", "unload", p], stderr=subprocess.DEVNULL)
            if os.path.exists(p):
                os.remove(p)
            print("reaper removed")
            return 0
        envx = "<key>LP_HOME</key><string>%s</string>" % os.path.realpath(util.home())
        pp = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        envx += "<key>PYTHONPATH</key><string>%s</string>" % pp
        with open(p, "w") as f:
            f.write(REAPER_PLIST % ("".join("<string>%s</string>" % x for x in argv), envx, log, log))
        subprocess.call(["launchctl", "unload", p], stderr=subprocess.DEVNULL)
        subprocess.check_call(["launchctl", "load", p])
        print("reaper installed: every 5 min, %s (log %s)" % (" ".join(argv), log))
        return 0
    d = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(d, exist_ok=True)
    if a.action == "uninstall":
        subprocess.call(["systemctl", "--user", "disable", "--now", "lp-machine-reaper.timer"])
        return 0
    with open(os.path.join(d, "lp-machine-reaper.service"), "w") as f:
        f.write("[Service]\nType=oneshot\nExecStart=%s\n" % " ".join(argv))
    with open(os.path.join(d, "lp-machine-reaper.timer"), "w") as f:
        f.write("[Timer]\nOnBootSec=2min\nOnUnitActiveSec=5min\n[Install]\nWantedBy=timers.target\n")
    subprocess.call(["systemctl", "--user", "daemon-reload"])
    subprocess.check_call(["systemctl", "--user", "enable", "--now", "lp-machine-reaper.timer"])
    print("reaper installed (systemd --user timer, every 5 min)")
    return 0


def cmd_template(a):
    from . import images
    from .providers.proxmox import ProxmoxProvider
    hp = ProxmoxProvider()
    node = hp.node_by_name(a.node) if a.node else hp.pick_node()
    hp.ensure_node_setup(node)
    vid = hp.template(node, images.get(a.image), rebuild=a.rebuild)
    print("template for %s on %s: CT %d" % (a.image, node.name, vid))
    return 0


def cmd_sandbox_host(a):
    from .providers.sandbox import SandboxProvider
    return SandboxProvider().host_cmd(a)


def cmd_desktop(a):
    from . import desktop
    return desktop.cmd(a)


LEGACY_SUBCOMMAND = "vps-host"   # deny-ok: old subcommand name, hidden


def _provider_name(v):
    from .providers import canon
    return canon(v)


def add_parser(sub):
    # `lp workspace` (2026-12-18: users read "workspace"); `lp machine` is the old name and keeps working (same
    # subcommands, flags and JSON). argparse lists it as "workspace (machine)".
    m = sub.add_parser("workspace", aliases=["machine"],
                       help="your LogicPacks workspace, and machines for agents: GPU (Vast), Proxmox, sandbox, Android; "
                            "pre-set images, spend-capped (old name: lp machine)")
    ms = m.add_subparsers(dest="mcmd", metavar="COMMAND")

    x = ms.add_parser("up", help="a workspace: no image = your LogicPacks workspace (ssh, snapshots; uvx logicpacks@latest workspace up); "
                                  "or an image on your own/rented compute")
    x.add_argument("image", nargs="?")
    x.add_argument("--gpu", help="4090 | 3090 | a6000 | h100 | any (forces a GPU provider)")
    x.add_argument("--max-price", type=float, help="$/h ceiling for this machine (default from config)")
    x.add_argument("--max-hours", type=float, help="lifetime; the machine destroys itself at this deadline")
    x.add_argument("--provider", default="auto", type=_provider_name,
                   choices=["auto", "logicpacks", "local", "ssh", "proxmox", "sandbox", "vast", "android"])
    x.add_argument("--space", help="space whose persistent profile (e.g. Chrome) this machine uses")
    x.add_argument("--label")
    x.add_argument("--disk", type=int, help="disk GB (Vast)")
    x.add_argument("--spot", action="store_true", help="Vast interruptible (cheaper, can be killed any time)")
    x.add_argument("--no-health", action="store_true")
    x.add_argument("--keep-on-fail", action="store_true", help="do not destroy when setup/health fails (debugging)")
    x.add_argument("--on", help="run on this own machine: local, or a name from lp machine add NAME --ssh ...")
    x.add_argument("--allow-rent", action="store_true",
                   help="this job may fall back to a rented GPU (only if the owner also set allow_rent true)")
    x.add_argument("--json", action="store_true")
    from . import hosted
    hosted.add_up_args(x)
    x.set_defaults(fn=cmd_up)

    x = ms.add_parser("setup", help="install an image that needs a file you supply: lp machine setup davinci --zip DaVinci_Resolve_<v>_Linux.zip "
                                     "(new machine) or lp machine setup <id> --zip ... (re-run setup on a live one)")
    x.add_argument("target", help="image name (starts a machine) or a live machine id")
    x.add_argument("--zip", help="installer zip to upload before setup (DaVinci Resolve free for Linux)")
    x.add_argument("--on", help="own machine: local or a registered name")
    x.add_argument("--allow-rent", action="store_true")
    x.add_argument("--gpu")
    x.add_argument("--max-price", type=float)
    x.add_argument("--max-hours", type=float)
    x.add_argument("--provider", default="auto", type=_provider_name,
                   choices=["auto", "local", "ssh", "proxmox", "sandbox", "vast", "android"])
    x.add_argument("--disk", type=int)
    x.add_argument("--spot", action="store_true")
    x.add_argument("--keep-on-fail", action="store_true")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_setup)

    x = ms.add_parser("add", help="register an own machine: lp machine add NAME --ssh user@host (bring your own compute; "
                                   "without --ssh: only declare a route machine name)")
    x.add_argument("name")
    x.add_argument("--ssh", help="user@host (uses your normal ssh config, keys and agent)")
    x.add_argument("--jump", help="bastion user@host (ssh -J)")
    x.add_argument("--key", help="ssh private key to use for this machine")
    x.add_argument("--port", type=int)
    x.add_argument("--mode", default="auto", choices=["auto", "container", "bare"],
                   help="auto: containers when docker/podman is there; bare installs on the host (Linux, root/sudo)")
    x.add_argument("--proxmox", metavar="USER@HOST", help="a Proxmox node you own (proxmox provider: one LXC per machine)")
    x.add_argument("--homelab", dest="proxmox", help=argparse.SUPPRESS)   # deny-ok: old flag name, hidden
    x.add_argument("--remote-ssh", help="--proxmox: ssh target to use off the LAN (e.g. a Cloudflare ssh hostname)")
    x.add_argument("--storage", default="local-lvm", help="--proxmox: Proxmox storage for containers")
    x.add_argument("--bridge", default="vmbr0", help="--proxmox: network bridge")
    x.add_argument("--ostemplate", help="--proxmox: LXC OS template (default debian-12-standard)")
    x.add_argument("--gw", help="--proxmox: LAN gateway (default: the node's x.y.z.1)")
    x.add_argument("--emulator", action="store_true", help="--proxmox: this node runs Android emulators (needs KVM)")
    x.add_argument("--sandbox-host", action="store_true", help="--proxmox: this node hosts the sandbox VM (sandbox provider)")
    x.add_argument("--vps-host", dest="sandbox_host", action="store_true", help=argparse.SUPPRESS)   # deny-ok: old flag name, hidden
    x.set_defaults(fn=cmd_add, action="add")
    x = ms.add_parser("rm", help="forget an own machine / route machine name")
    x.add_argument("name")
    x.set_defaults(fn=cmd_rm, action="rm")
    x = ms.add_parser("sync", help="pull a folder (checkpoints) home, once or every N seconds while a job runs")
    x.add_argument("id")
    x.add_argument("remote", help="folder on the machine, e.g. /work/out")
    x.add_argument("local", help="folder here")
    x.add_argument("--every", type=int, default=0, help="repeat every N seconds")
    x.add_argument("--until-job", help="stop after this detached job ends (one final sync)")
    x.set_defaults(fn=lambda a: __import__("lp.machine.core", fromlist=["sync"]).sync(a.id, a.remote, a.local, a.every, a.until_job))

    x = ms.add_parser("doctor", help="check this computer (or an own machine): container engine, GPU (NVIDIA / Apple), "
                                      "disk, and which images can run there")
    x.add_argument("name", nargs="?", default="local")
    x.add_argument("--fix", action="store_true", help="start Colima if it is installed and no engine runs")
    x.set_defaults(fn=cmd_doctor)

    x = ms.add_parser("ls", help="list machines")
    x.add_argument("--all", action="store_true", help="include destroyed")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_ls)

    x = ms.add_parser("status", help="one machine: provider state, guard readings (idle timers), cost")
    x.add_argument("id")
    x.set_defaults(fn=cmd_status)

    x = ms.add_parser("exec", help="run a command on a machine (keeps it alive while running)")
    x.add_argument("id")
    x.add_argument("--keys", help="key NAMES for this command: placeholders + a keyd tunnel, values never reach the machine")
    x.add_argument("--detach", action="store_true", help="run in the background as an lp job (lp machine jobs/wait/logs)")
    x.add_argument("--cwd")
    x.add_argument("-t", "--tty", action="store_true")
    x.add_argument("cmd", nargs="...")
    x.set_defaults(fn=cmd_exec)

    x = ms.add_parser("ssh", help="interactive shell (no id: your LogicPacks workspace)")
    x.add_argument("id", nargs="?")
    x.set_defaults(fn=cmd_ssh)

    x = ms.add_parser("cp", help="copy files: lp machine cp ./a <id>:/work/  |  lp machine cp <id>:/work/out ./out")
    x.add_argument("src")
    x.add_argument("dst")
    x.set_defaults(fn=cmd_cp)

    x = ms.add_parser("logs", help="setup + guard log, or a job's log")
    x.add_argument("id")
    x.add_argument("job", nargs="?")
    x.add_argument("-n", type=int, default=200)
    x.add_argument("-f", "--follow", action="store_true")
    x.set_defaults(fn=cmd_logs)

    x = ms.add_parser("jobs", help="detached jobs and their exit codes")
    x.add_argument("id")
    x.set_defaults(fn=cmd_jobs)

    x = ms.add_parser("wait", help="block until a detached job ends (exit code = the job's)")
    x.add_argument("id")
    x.add_argument("job")
    x.add_argument("--timeout", type=int)
    x.set_defaults(fn=cmd_wait)

    x = ms.add_parser("keepalive", help="send a heartbeat (the guard ends machines with no heartbeat for 15 min and no lp job)")
    x.add_argument("id")
    x.set_defaults(fn=cmd_keepalive)

    x = ms.add_parser("down", help="destroy machines (saves the space profile first)")
    x.add_argument("ids", nargs="*")
    x.add_argument("--all", action="store_true")
    x.add_argument("--reason")
    x.set_defaults(fn=cmd_down)

    x = ms.add_parser("tunnel", help="forward a machine port to localhost over ssh (e.g. 9222 CDP, 8188 ComfyUI, adb)")
    x.add_argument("id")
    x.add_argument("port")
    x.add_argument("--local", type=int)
    x.set_defaults(fn=cmd_tunnel)

    x = ms.add_parser("images", help="list images")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_images)

    x = ms.add_parser("offers", help="search Vast GPU offers (no spend)")
    x.add_argument("--gpu", default="any")
    x.add_argument("--max-price", type=float)
    x.add_argument("--disk", type=int)
    x.add_argument("--spot", action="store_true")
    x.add_argument("-n", type=int, default=10)
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_offers)

    x = ms.add_parser("spend", help="spend today / all time, Vast credit, per machine (ledger + SPEND.md)")
    x.add_argument("--json", action="store_true")
    x.add_argument("--offline", action="store_true", help="do not ask Vast for credit")
    x.set_defaults(fn=cmd_spend)

    x = ms.add_parser("config", help="show or set caps (loosening a cap needs a person at a terminal)")
    x.add_argument("key", nargs="?")
    x.add_argument("value", nargs="?")
    x.set_defaults(fn=cmd_config)

    x = ms.add_parser("reap", help="destroy past-deadline / self-ended / orphaned machines now")
    x.set_defaults(fn=cmd_reap)

    x = ms.add_parser("reaper", help="install | uninstall | run the 5-minute local reaper")
    x.add_argument("action", choices=["install", "uninstall", "run"])
    x.set_defaults(fn=cmd_reaper)

    x = ms.add_parser("template", help="(proxmox) build or rebuild an image's Proxmox CT template")
    x.add_argument("image")
    x.add_argument("--node")
    x.add_argument("--rebuild", action="store_true")
    x.set_defaults(fn=cmd_template)

    x = ms.add_parser("sandbox-host", help="(sandbox) host VM: up | status | images")
    ms._name_parser_map[LEGACY_SUBCOMMAND] = x   # old name keeps working, not listed (metavar below)
    x.add_argument("action", choices=["up", "status", "build"])
    x.add_argument("image", nargs="?")
    x.set_defaults(fn=cmd_sandbox_host)

    hosted.add_parsers(ms)   # snapshot, snapshots, restore, archive, stop, start, destroy, info, hosted, credits, keys, ports, catalog

    x = ms.add_parser("desktop", help="stream a machine's desktop (noVNC) behind Cloudflare Access: on | off")
    x.add_argument("id")
    x.add_argument("action", choices=["on", "off"], nargs="?", default="on")
    x.add_argument("--email", help="who may open it (Cloudflare Access email policy)")
    x.set_defaults(fn=cmd_desktop)

    m.set_defaults(fn=lambda a: (m.print_help(), 2)[1])
    return m
