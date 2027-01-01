"""Proxmox machines: Proxmox LXC containers cloned from a per-image template on whichever node is healthy.

* template `lp-tpl-<image>` (VMID 7690-7698) = Ubuntu 24.04 CT + the image's setup.sh, built once, rebuilt when
  the image recipe changes (hash in the description)
* a machine = linked clone (VMID 7600-7689), unprivileged, nesting on, own lp ssh key, lp-guard inside
* network isolation: an nftables bridge table per CT drops everything to private ranges (the LAN, the phone
  gateway, other machines on your network) except DHCP and DNS to the router; internet only
* reach: ssh through the node (LAN) or through its remote_ssh (e.g. a Cloudflare ssh hostname) when off the LAN
* the node runs lp-machine-reaper (systemd timer): stopped or past-deadline lp CTs are destroyed
"""
import hashlib
import json
import os
import shlex
import subprocess
import random
import time

from ... import util
from ...util import LpError
from .. import images, sshx, store
from . import Provider, q
import ipaddress

# never reachable from a machine: RFC 1918 + CGNAT + link-local + loopback + multicast/reserved (generic, not anyone's LAN)
PRIVATE_V4 = [str(ipaddress.ip_network(n)) for n in ((0, 8), (0x0A000000, 8), (0x64400000, 10), (0x7F000000, 8), (0xA9FE0000, 16),
                                                     (0xAC100000, 12), (0xC0A80000, 16), (0xE0000000, 4), (0xF0000000, 4))]

REAPER = r'''#!/bin/bash
# lp-machine-reaper (installed by lp machine): destroy stopped or past-deadline lp machines on this node.
now=$(date +%s)
for id in $(pct list 2>/dev/null | awk 'NR>1{print $1}'); do
  [ "$id" -ge 7600 ] && [ "$id" -le 7689 ] || continue
  desc=$(pct config $id 2>/dev/null | sed -n 's/^description: //p' | python3 -c 'import sys,urllib.parse;print(urllib.parse.unquote(sys.stdin.read()))')
  echo "$desc" | grep -q 'lp-machine ' || continue
  dl=$(echo "$desc" | sed -n 's/.*deadline=\([0-9]*\).*/\1/p'); st=$(pct status $id | awk '{print $2}')
  why=""
  [ "$st" = stopped ] && why="stopped (lp-guard ended it)"
  [ -n "$dl" ] && [ "$now" -gt $((dl + 120)) ] && why="past deadline"
  if [ -n "$why" ]; then
    logger -t lp-machine-reaper "destroy CT $id: $why"
    pct stop $id --skiplock 1 >/dev/null 2>&1; pct destroy $id --purge 1 >/dev/null 2>&1
    nft delete table bridge lp_ct_$id 2>/dev/null
    echo "$now $id $why" >> /var/log/lp-machine-reaper.log
  fi
done
# sandbox containers (when this host is the sandbox host)
if command -v docker >/dev/null; then
  docker ps -a --filter label=lp.machine --format '{{.Names}} {{.State}} {{.Label "lp.deadline"}}' | while read n s dl; do
    if [ "$s" = exited ] || [ "$s" = dead ] || { [ -n "$dl" ] && [ "$now" -gt $((dl + 120)) ]; }; then
      docker rm -f "$n" >/dev/null 2>&1 && echo "$now $n removed ($s)" >> /var/log/lp-machine-reaper.log
    fi
  done
fi
# nft tables of CTs that no longer exist
for t in $(nft list tables bridge 2>/dev/null | awk '{print $3}' | grep '^lp_ct_'); do
  id=${t#lp_ct_}; pct status $id >/dev/null 2>&1 || qm status $id >/dev/null 2>&1 || nft delete table bridge $t
done
'''

UNIT = """[Unit]
Description=lp machine reaper
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/lp-machine-reaper
"""
TIMER = """[Unit]
Description=lp machine reaper every 2 minutes
[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
"""


def nft_isolation(vmid, iface=None, gw=None, node_ip=None):
    """per-CT isolation: internet only. gw / node_ip default to the node's .1 / itself (from its ssh address)"""
    if not node_ip:
        raise LpError("nft_isolation needs the node IP")
    gw = gw or ".".join(node_ip.split(".")[:3] + ["1"])
    iface = iface or "veth%di0" % vmid
    return """table bridge lp_ct_%(id)d {
  set private4 {
    type ipv4_addr
    flags interval
    elements = { %(private)s }
  }
  chain from_ct {
    ether type arp accept
    ether type ip6 ip6 daddr { fe80::/10, ff00::/8 } accept
    ether type ip6 ip6 daddr { fc00::/7, ::1 } drop
    ct state established,related accept
    udp dport 67 accept
    ip daddr %(gw)s udp dport 53 accept
    ip daddr %(gw)s tcp dport 53 accept
    ip daddr %(node)s tcp sport 22 tcp flags & (syn | ack) != syn accept
    ip daddr @private4 counter drop
    accept
  }
  chain ct_forward {
    type filter hook forward priority -10; policy accept;
    iifname "%(if)s" jump from_ct
  }
  chain ct_to_host {
    type filter hook input priority -10; policy accept;
    iifname "%(if)s" jump from_ct
  }
}
""" % {"private": ", ".join(PRIVATE_V4), "id": vmid, "if": iface, "gw": gw, "node": node_ip}


class Node:
    def __init__(self, cfg):
        self.cfg = cfg
        self.name = cfg["name"]
        self._via = None

    @property
    def via(self):
        """ssh target for the node: LAN address if reachable, else the Cloudflare hostname."""
        if self._via is None:
            for t in (self.cfg["ssh"], self.cfg.get("remote_ssh")):
                if not t:
                    continue
                try:
                    p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", t, "true"],
                                       capture_output=True, timeout=25)
                    if p.returncode == 0:
                        self._via = t
                        break
                except subprocess.TimeoutExpired:
                    pass
            if self._via is None:
                self._via = ""
        return self._via

    def sh(self, cmd, check=True, input=None, timeout=900, text=True):
        if not self.via:
            raise LpError("node %s unreachable" % self.name)
        if isinstance(input, bytes):
            text = False
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.via, cmd], capture_output=True,
                           text=text, input=input, timeout=timeout)
        if check and p.returncode != 0:
            err = p.stderr if text else p.stderr.decode("utf-8", "replace")
            raise LpError("node %s: %s failed: %s" % (self.name, cmd[:120], (err or "")[-800:]))
        return p

    def health(self):
        if not self.via:
            return {"ok": False, "why": "unreachable"}
        try:
            p = self.sh("pvesh get /nodes/localhost/status --output-format json; echo; "
                        "pvesm status --storage %s 2>/dev/null | awk 'NR==2{print $6}'" % self.cfg["storage"], timeout=40)
        except Exception as e:
            return {"ok": False, "why": str(e)[:120]}
        lines = p.stdout.strip().splitlines()
        st = json.loads(lines[0])
        free_kb = int(lines[-1]) if lines[-1].isdigit() else 0
        mem_free = (st["memory"]["total"] - st["memory"]["used"]) / 2 ** 30
        cores = st["cpuinfo"]["cpus"]
        load = float(st["loadavg"][0])
        ok = mem_free > 6 and free_kb > 30 * 2 ** 20 and load < cores * 0.85
        return {"ok": ok, "mem_free_gb": round(mem_free, 1), "disk_free_gb": free_kb // 2 ** 20, "load": load, "cores": cores,
                "why": "" if ok else "low resources"}


class ProxmoxProvider(Provider):
    name = "proxmox"
    paid = False

    def __init__(self):
        self.cfg = store.config()["proxmox"]
        self.nodes = [Node(n) for n in self.cfg["nodes"]]

    def available(self):
        if not self.nodes:
            return False, "no Proxmox nodes configured (lp machine add NAME --proxmox root@host)"
        try:
            self.pick_node()
            return True, ""
        except LpError as e:
            return False, str(e)

    def pick_node(self):
        best = None
        notes = []
        for n in self.nodes:
            h = n.health()
            notes.append("%s: %s" % (n.name, "ok" if h["ok"] else h.get("why")))
            if h["ok"] and (best is None or h["mem_free_gb"] > best[1]["mem_free_gb"]):
                best = (n, h)
        if not best:
            raise LpError("no healthy Proxmox node (%s)" % "; ".join(notes))
        return best[0]

    def node_by_name(self, name):
        for n in self.nodes:
            if n.name == name:
                return n
        raise LpError("unknown node %s" % name)

    def default_node(self, key):
        """the node named by config key (proxmox.emulator_node / sandbox.node), else the first configured node"""
        name = store.config()["proxmox"].get(key) if key == "emulator_node" else store.config()["sandbox"].get("node")
        if name:
            return self.node_by_name(name)
        if not self.nodes:
            raise LpError("no Proxmox nodes configured (lp machine add NAME --proxmox root@host)")
        return self.nodes[0]

    # ------------------------------------------------------------------ templates
    def image_hash(self, img):
        h = hashlib.sha256()
        for root in (img["dir"], os.path.dirname(images.LIB)):
            for dp, _, fs in sorted(os.walk(root)):
                for f in sorted(fs):
                    with open(os.path.join(dp, f), "rb") as fh:
                        h.update(f.encode() + fh.read())
        with open(images.GUARD, "rb") as fh:
            h.update(fh.read())
        return h.hexdigest()[:12]

    def ensure_node_setup(self, node):
        node.sh("cat > /usr/local/sbin/lp-machine-reaper.new && chmod 755 /usr/local/sbin/lp-machine-reaper.new && "
                "bash -n /usr/local/sbin/lp-machine-reaper.new && "
                "(cmp -s /usr/local/sbin/lp-machine-reaper.new /usr/local/sbin/lp-machine-reaper && rm /usr/local/sbin/lp-machine-reaper.new || "
                "mv /usr/local/sbin/lp-machine-reaper.new /usr/local/sbin/lp-machine-reaper); "
                "printf %s > /etc/systemd/system/lp-machine-reaper.service; printf %s > /etc/systemd/system/lp-machine-reaper.timer; "
                "systemctl daemon-reload; systemctl enable --now lp-machine-reaper.timer >/dev/null 2>&1; true"
                % (q(UNIT), q(TIMER)), input=REAPER)

    def list_cts(self, node):
        p = node.sh("for id in $(pct list | awk 'NR>1{print $1}'); do [ $id -ge %d ] && [ $id -le 7699 ] || continue; "
                    "echo \"$id $(pct status $id | awk '{print $2}') $(pct config $id | sed -n 's/^description: //p')\"; done"
                    % self.cfg["vmid_min"], check=False)
        out = {}
        for line in (p.stdout or "").splitlines():
            parts = line.split(" ", 2)
            if len(parts) >= 2:
                import urllib.parse
                out[int(parts[0])] = {"status": parts[1], "desc": urllib.parse.unquote(parts[2]) if len(parts) > 2 else ""}
        return out

    def free_vmid(self, node, lo, hi):
        used = set(int(x) for x in node.sh("pvesh get /cluster/resources --type vm --output-format json | "
                                           "python3 -c 'import json,sys;[print(v[\"vmid\"]) for v in json.load(sys.stdin)]'").stdout.split())
        for i in range(lo, hi + 1):
            if i not in used:
                return i
        raise LpError("no free VMID in %d-%d on %s" % (lo, hi, node.name))

    def create_vmid(self, node, lo, hi, cmd_fmt):
        """run a pct create/clone with the first free VMID; Proxmox refuses a taken VMID, so parallel `up`s just take the next one"""
        for _ in range(8):
            vid = self.free_vmid(node, lo, hi)
            p = node.sh(cmd_fmt % vid, check=False)
            if p.returncode == 0:
                return vid
            if "already exists" not in (p.stderr or "") + (p.stdout or ""):
                raise LpError("node %s: %s failed: %s" % (node.name, (cmd_fmt % vid)[:120], ((p.stderr or "") + (p.stdout or ""))[-600:]))
            time.sleep(1 + random.random() * 2)
        raise LpError("node %s: could not get a free VMID in %d-%d" % (node.name, lo, hi))

    def template(self, node, img, rebuild=False, log=True):
        h = self.image_hash(img)
        cts = self.list_cts(node)
        for vid, c in cts.items():
            if "lp-machine-template image=%s " % img["name"] in c["desc"] + " ":
                if ("hash=%s" % h) in c["desc"] and not rebuild:
                    return vid
                # stale template: keep linked clones alive; destroy only when unused
                users = [v for v, cc in cts.items() if ("tpl=%d" % vid) in cc["desc"]]
                if users:
                    raise LpError("template %d for %s is stale but has %d clone(s); lp machine down them first" % (vid, img["name"], len(users)))
                node.sh("pct destroy %d --purge 1" % vid)
        return self.build_template(node, img, h, log)

    def build_template(self, node, img, h, log=True):
        ct = img.get("ct") or {}
        disk = int(ct.get("disk_gb") or 12)
        feats = "nesting=1,keyctl=1" if ct.get("nesting") else "nesting=1"
        desc = "lp-machine-template image=%s hash=%s built=%s" % (img["name"], h, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        create = ("pct create %%d %s --hostname lp-tpl-%s --cores %d --memory %d --swap 1024 --rootfs %s:%d "
                  "--net0 name=eth0,bridge=%s,ip=dhcp --unprivileged 1 --features %s --onboot 0 --ostype debian "
                  "--description %s" % (node.cfg["ostemplate"], img["name"], max(2, int(ct.get("cores") or 2)),
                                        int(ct.get("memory_mb") or 4096), node.cfg["storage"], disk, node.cfg["bridge"], feats, q(desc)))
        vid = self.create_vmid(node, self.cfg["tpl_vmid_min"], 7698, create)
        sys_say("building Proxmox template %d for %s on %s (one time per recipe change)" % (vid, img["name"], node.name))
        try:
            node.sh("pct start %d" % vid)
            self._wait_ip(node, vid)
            from .. import core
            data = core.tar_image(img)
            node.sh("pct exec %d -- bash -c 'mkdir -p /opt/lp/bin && tar -xz -C /opt/lp && install -m 755 /opt/lp/lp-guard.sh /opt/lp/bin/lp-guard.sh'" % vid,
                    input=data)
            node.sh("pct exec %d -- bash -c 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server curl ca-certificates >/dev/null'" % vid,
                    timeout=1200)
            t = time.time()
            p = node.sh("pct exec %d -- env LP_PROVIDER=proxmox bash /opt/lp/image/setup.sh" % vid, check=False, timeout=3600)
            if log:
                sys_say((p.stdout or "")[-1500:])
            if p.returncode != 0:
                raise LpError("template setup for %s failed: %s" % (img["name"], ((p.stdout or "") + (p.stderr or ""))[-1500:]))
            # guard as a service; host keys regenerated per clone
            node.sh("pct exec %d -- bash -c %s" % (vid, q(
                "cat > /etc/systemd/system/lp-guard.service <<'U'\n[Unit]\nDescription=lp guard\nAfter=network.target\n"
                "[Service]\nExecStart=/opt/lp/bin/lp-guard.sh\nRestart=always\n[Install]\nWantedBy=multi-user.target\nU\n"
                "mkdir -p /etc/systemd/system/ssh.service.d; printf '[Service]\\nExecStartPre=/usr/bin/ssh-keygen -A\\n' > /etc/systemd/system/ssh.service.d/lp-hostkeys.conf; "
                "systemctl enable lp-guard.service >/dev/null 2>&1; apt-get clean; rm -f /etc/ssh/ssh_host_*; "
                "truncate -s0 /etc/machine-id; rm -f /root/.ssh/authorized_keys; rm -rf /run/lp/* /tmp/*")))
            node.sh("pct stop %d && pct template %d" % (vid, vid))
            sys_say("template %d ready (%ds setup)" % (vid, time.time() - t))
            return vid
        except BaseException:
            if os.environ.get("LP_KEEP_FAILED"):
                sys_say("keeping failed template CT %d for debugging (LP_KEEP_FAILED)" % vid)
            else:
                node.sh("pct stop %d --skiplock 1; pct destroy %d --purge 1" % (vid, vid), check=False)
            raise

    def _wait_ip(self, node, vid, timeout=120):
        t0 = time.time()
        while time.time() - t0 < timeout:
            p = node.sh("pct exec %d -- sh -c \"ip -4 -o addr show eth0 | awk '{print \\$4}' | cut -d/ -f1\"" % vid, check=False)
            ip = (p.stdout or "").strip()
            if ip:
                return ip
            time.sleep(3)
        raise LpError("CT %d got no IP" % vid)

    # ------------------------------------------------------------------ up
    def up(self, rec, img, opts):
        node = self.pick_node()
        self.ensure_node_setup(node)
        tpl = self.template(node, img)
        desc = "lp-machine id=%s image=%s tpl=%d deadline=%d" % (rec["id"], img["name"], tpl, rec["deadline"])
        rec.update({"node": node.name, "baked": True})
        store.save(rec)
        vid = self.create_vmid(node, self.cfg["vmid_min"], self.cfg["vmid_max"],
                               "pct clone %d %%d --hostname lp-%s --description %s" % (tpl, rec["id"], q(desc)))
        rec["provider_id"] = vid
        store.save(rec)
        node.sh("nft delete table bridge lp_ct_%d 2>/dev/null; nft -f -" % vid, input=nft_isolation(vid, gw=node.cfg.get("gw"), node_ip=node.cfg["ssh"].split("@")[-1]))
        node.sh("pct start %d" % vid)
        ip = self._wait_ip(node, vid)
        _, pub = sshx.keypair()
        idle = int(rec.get("idle_minutes") or 15) * 60
        node.sh("pct exec %d -- bash -c %s" % (vid, q(
            "ssh-keygen -A >/dev/null 2>&1; systemd-machine-id-setup >/dev/null 2>&1; mkdir -p /root/.ssh /run/lp && chmod 700 /root/.ssh; "
            "echo %s > /root/.ssh/authorized_keys; chmod 600 /root/.ssh/authorized_keys; "
            "printf 'LP_PROVIDER=proxmox\\nLP_IDLE_SEC=%d\\nLP_DEADLINE=%d\\nLP_MACHINE_ID=%s\\n' > /etc/lp-guard.env; "
            "echo 'made by lp (proxmox); lp-guard may end this machine' > /etc/lp-machine; "
            "mkdir -p /run/sshd; systemctl reset-failed ssh 2>/dev/null; systemctl restart ssh 2>/dev/null || systemctl restart sshd; systemctl restart lp-guard" % (q(pub), idle, rec["deadline"], rec["id"]))))
        rec["conn"] = {"host": ip, "user": "root", "jump": node.via}
        rec["ip"] = ip
        store.save(rec)
        for _ in range(20):
            if sshx.ok(rec["conn"]):
                return
            time.sleep(3)
        raise LpError("CT %d (%s) not reachable over ssh" % (vid, ip))

    # ------------------------------------------------------------------ run / destroy
    def run(self, rec, cmd, input=None, capture=True, text=True, check=True, timeout=None, tty=False, extra_ssh=None):
        return sshx.run(rec["conn"], cmd, input=input, capture=capture, text=text, check=check, timeout=timeout, tty=tty,
                        extra=extra_ssh)

    def ssh_argv(self, rec):
        return ["ssh", "-t"] + sshx.target(rec["conn"]) + [sshx.HB + "; exec bash -l"]

    def tunnel_argv(self, rec, remote_port, local_port):
        return ["ssh", "-N", "-L", "127.0.0.1:%d:127.0.0.1:%d" % (local_port, remote_port)] + sshx.target(rec["conn"])

    def status(self, rec):
        try:
            node = self.node_by_name(rec["node"])
            p = node.sh("pct status %d" % rec["provider_id"], check=False, timeout=30)
            return {"ct": (p.stdout or p.stderr).strip()}
        except Exception as e:
            return {"error": str(e)[:120]}

    def destroy(self, rec, reason):
        vid = rec.get("provider_id")
        if not vid or not rec.get("node"):
            return
        node = self.node_by_name(rec["node"])
        node.sh("pct stop %d --skiplock 1 >/dev/null 2>&1; pct destroy %d --purge 1 >/dev/null 2>&1; nft delete table bridge lp_ct_%d 2>/dev/null; "
                "pct status %d >/dev/null 2>&1 && exit 1 || exit 0" % (vid, vid, vid, vid))

    def reap(self, recs):
        acts = []
        by_node = {}
        for r in recs:
            by_node.setdefault(r.get("node"), []).append(r)
        for nname, rs in by_node.items():
            if not nname:
                continue
            try:
                node = self.node_by_name(nname)
                cts = self.list_cts(node)
            except Exception:
                continue
            for r in rs:
                c = cts.get(int(r.get("provider_id") or 0))
                if r.get("state") == "creating":
                    continue
                if c is None or ("id=%s " % r["id"]) not in c["desc"] + " ":
                    r.update({"state": "destroyed", "ended": util.now(), "end_reason": r.get("end_reason") or "ended on the node (lp-guard idle/deadline + node reaper)"})
                    store.save(r)
                    store.log_event({"event": "gone", "id": r["id"], "provider": "proxmox", "provider_id": r.get("provider_id"),
                                     "reason": r["end_reason"]})
                    acts.append("%s (CT %s) is gone: %s" % (r["id"], r.get("provider_id"), r["end_reason"]))
                elif util.now() > (r.get("deadline") or 1e18) + 120 or c["status"] == "stopped":
                    from .. import core
                    core.down(r["id"], reason="past deadline" if c["status"] != "stopped" else "stopped by lp-guard", save_persist=False)
                    acts.append("destroyed %s (CT %s)" % (r["id"], r.get("provider_id")))
        return acts


def sys_say(m):
    import sys
    sys.stderr.write("lp machine: %s\n" % m)
    sys.stderr.flush()
