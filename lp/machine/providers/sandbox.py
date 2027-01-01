"""sandbox: sandbox containers on a dedicated sandbox host VM (lp-sandbox, VMID 7699 by default) on one of your Proxmox nodes.

Never a production server or a client box: a VM made for this. Two isolation layers:
  1. the VM: its tap gets the same nftables bridge table as Proxmox CTs (internet only; no LAN, no phone gateway)
  2. each machine = one docker container: no mounts, no published ports, cap-drop NET_RAW/NET_ADMIN/SYS_ADMIN, no-new-privileges,
     pids/memory/cpu limits, own network with ICC off
A VM boundary makes this the right home for untrusted code (e.g. verifying third-party MCP servers).
Images are built on the sandbox host from the same recipes (docker build, cached per recipe hash).
"""
import io
import os
import shlex
import socket
import subprocess
import tarfile
import threading
import time

from ... import util
from ...util import LpError
from .. import images, sshx, store
from .proxmox import ProxmoxProvider, nft_isolation, REAPER, UNIT, TIMER
from . import Provider, q

WAKE_WAIT = 90   # seconds: the sandbox VM sleeps when idle and wakes on the first ssh (about 30 s)
CLOUD_IMG = "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
DOCKERFILE = """FROM ubuntu:24.04
COPY lp/ /opt/lp/
RUN mkdir -p /opt/lp/bin /run/lp && install -m 755 /opt/lp/lp-guard.sh /opt/lp/bin/lp-guard.sh && \\
    echo 'an lp container; lp-guard may end it' > /etc/lp-machine && \\
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates procps sudo >/dev/null && \\
    LP_PROVIDER=sandbox bash /opt/lp/image/setup.sh && apt-get clean && rm -rf /var/lib/apt/lists/*
CMD ["bash", "-c", "mkdir -p /run/lp; /opt/lp/bin/lp-guard.sh & exec sleep infinity"]
"""


class SandboxProvider(Provider):
    name = "sandbox"
    paid = False

    def __init__(self):
        self.cfg = store.config()["sandbox"]
        self.hl = ProxmoxProvider()

    # ------------------------------------------------------------------ sandbox host
    def host_conn(self):
        ip = self.cfg.get("sandbox_ip")
        if not ip:
            raise LpError("sandbox host not set up: lp machine sandbox-host up")
        node = self.hl.default_node("sandbox")
        return {"host": ip, "user": "ubuntu", "jump": node.via}

    def lan_prefix(self, node):
        cidr = self.cfg.get("lan_cidr")
        ip = cidr.split("/")[0] if cidr else node.cfg["ssh"].split("@")[-1]
        return ".".join(ip.split(".")[:3])

    def hsh(self, cmd, input=None, check=True, timeout=1800, text=True):
        return sshx.run(self.host_conn(), "sudo bash -c %s" % q(cmd), input=input, check=check, timeout=timeout,
                        heartbeat=False, text=text)

    def available(self):
        try:
            c = self.host_conn()
        except LpError as e:
            return False, str(e)
        if sshx.ok(c, timeout=10):
            return True, ""
        # a cold sandbox wakes on the first ssh connection and needs about 30 s; keep trying up to WAKE_WAIT
        sys_say("waking the sandbox (a sleeping one takes about 30 s) ...")
        deadline = time.monotonic() + WAKE_WAIT
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return False, "sandbox host %s unreachable (waited %d s for it to wake)" % (c["host"], WAKE_WAIT)
            if sshx.ok(c, timeout=max(5, min(40, left))):
                return True, ""
            time.sleep(min(3, max(0, deadline - time.monotonic())))

    def host_cmd(self, a):
        if a.action == "status":
            p = self.hsh("docker ps -a --filter label=lp.machine --format '{{.Names}} {{.Status}}'; docker images 'lp/*' "
                         "--format '{{.Repository}}:{{.Tag}} {{.Size}}'; uptime; df -h / | tail -1")
            print(p.stdout)
            return 0
        if a.action == "build":
            print(self.build(images.get(a.image), force=True))
            return 0
        return self.create_host()

    def create_host(self):
        node = self.hl.default_node("sandbox")
        vid = int(self.cfg["sandbox_vmid"])
        exists = node.sh("qm status %d" % vid, check=False).returncode == 0
        _, pub = sshx.keypair()
        if not exists:
            print("creating sandbox VM %d on %s (Ubuntu 24.04 cloud image, 8 vCPU, 16 GB, 120 GB)" % (vid, node.name))
            node.sh("set -e; f=/var/lib/vz/template/iso/noble-server-cloudimg-amd64.img; [ -s $f ] || wget -q -O $f %s; "
                    "echo %s > /tmp/lp-sb.pub; "
                    "qm create %d --name lp-sandbox --memory 16384 --cores 8 --cpu host --net0 virtio,bridge=vmbr0 "
                    "--scsihw virtio-scsi-pci --ostype l26 --serial0 socket --vga serial0 --onboot 1 "
                    "--description 'lp machine sandbox host (sandbox provider). Internet only, no LAN. Safe to destroy: lp machine sandbox-host up rebuilds it.'; "
                    "qm set %d --scsi0 local-zfs:0,import-from=$f >/dev/null; qm resize %d scsi0 120G; "
                    "qm set %d --ide2 local-zfs:cloudinit --boot order=scsi0 --ipconfig0 ip=dhcp --ciuser ubuntu "
                    "--sshkeys /tmp/lp-sb.pub >/dev/null; rm /tmp/lp-sb.pub" % (CLOUD_IMG, q(pub), vid, vid, vid, vid), timeout=1800)
        mac = node.sh("qm config %d | sed -n 's/^net0: virtio=\\([^,]*\\).*/\\1/p'" % vid).stdout.strip().lower()
        node.sh("nft delete table bridge lp_ct_%d 2>/dev/null; nft -f -" % vid, input=nft_isolation(vid, iface="tap%di0" % vid, gw=node.cfg.get("gw"), node_ip=node.cfg["ssh"].split("@")[-1]))
        node.sh("qm status %d | grep -q running || qm start %d" % (vid, vid))
        ip = ""
        for _ in range(40):
            p = node.sh("for i in $(seq 2 254); do ping -c1 -W1 %s.$i >/dev/null 2>&1 & done; wait; "
                        "ip neigh | grep -i %s | awk '{print $1}' | head -1" % (self.lan_prefix(node), mac), check=False, timeout=120)
            ip = (p.stdout or "").strip()
            if ip:
                break
            time.sleep(5)
        if not ip:
            raise LpError("sandbox VM got no IP (mac %s)" % mac)
        store.set_config("sandbox.sandbox_ip", ip, interactive=True)
        self.cfg["sandbox_ip"] = ip
        c = self.host_conn()
        for _ in range(60):
            if sshx.ok(c):
                break
            time.sleep(5)
        print("sandbox host up at %s; installing docker + reaper" % ip)
        self.hsh("cloud-init status --wait >/dev/null 2>&1; command -v docker >/dev/null || (curl -fsSL https://get.docker.com | sh >/dev/null 2>&1); "
                 "docker network inspect lp-sb >/dev/null 2>&1 || docker network create -o com.docker.network.bridge.enable_icc=false lp-sb >/dev/null; "
                 "cat > /usr/local/sbin/lp-machine-reaper; chmod 755 /usr/local/sbin/lp-machine-reaper", input=REAPER.replace("pct list", "true"))
        self.hsh("printf %s > /etc/systemd/system/lp-machine-reaper.service; printf %s > /etc/systemd/system/lp-machine-reaper.timer; "
                 "systemctl daemon-reload; systemctl enable --now lp-machine-reaper.timer >/dev/null 2>&1; docker info --format '{{.ServerVersion}}'"
                 % (q(UNIT), q(TIMER)))
        # the sandbox VM must not reach the LAN: prove it
        p = self.hsh("curl -s -m 5 -o /dev/null -w '%{http_code}' https://example.com; echo; "
                     "timeout 4 bash -c '</dev/tcp/%s/22' && echo LAN-REACHABLE || echo lan-blocked" % node.cfg["ssh"].split("@")[-1], check=False)
        print("internet/LAN check: %s" % " ".join((p.stdout or "").split()))
        return 0

    def build(self, img, force=False):
        h = self.hl.image_hash(img)
        tag = "lp/%s:%s" % (img["name"], h)
        if not force and self.hsh("docker image inspect %s >/dev/null 2>&1" % tag, check=False).returncode == 0:
            return tag
        from .. import core
        inner = tarfile.open(fileobj=io.BytesIO(core.tar_image(img)), mode="r:gz")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as t:
            for m in inner.getmembers():
                f = inner.extractfile(m) if m.isfile() else None
                m.name = "lp/" + m.name
                m.mtime = int(m.mtime)
                m.pax_headers = {}
                m.uid = m.gid = 0
                m.uname = m.gname = "root"
                t.addfile(m, f)
            df = DOCKERFILE.encode()
            ti = tarfile.TarInfo("Dockerfile")
            ti.size = len(df)
            ti.mtime = int(time.time())
            t.addfile(ti, io.BytesIO(df))
        sys_say("building sandbox image %s (one time per recipe change)" % tag)
        p = self.hsh("docker build -q -t %s - " % tag, input=buf.getvalue(), check=False, timeout=3600, text=False)
        if p.returncode != 0:
            raise LpError("docker build %s failed: %s" % (tag, (p.stderr or b"").decode("utf-8", "replace")[-1500:]))
        return tag

    # ------------------------------------------------------------------ machines
    def ctr(self, rec):
        return "lp-%s" % rec["id"]

    def up(self, rec, img, opts):
        tag = self.build(img)
        ct = img.get("ct") or {}
        idle = int(rec.get("idle_minutes") or 15) * 60
        rec.update({"provider_id": self.ctr(rec), "baked": True, "sandbox": self.cfg["sandbox_ip"], "image_tag": tag})
        store.save(rec)
        # containers may not open connections to the sandbox VM itself (its sshd, docker, anything): only replies pass
        self.hsh("br=br-$(docker network inspect -f '{{.Id}}' lp-sb | cut -c1-12); "
                 "iptables -C INPUT -i $br -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP 2>/dev/null || "
                 "iptables -I INPUT -i $br -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP")
        self.hsh("docker run -d --name %s --hostname %s --label lp.machine=%s --label lp.deadline=%d --network lp-sb "
                 "--cpus %d --memory %dm --pids-limit 4096 --cap-drop NET_RAW --cap-drop NET_ADMIN --cap-drop SYS_ADMIN "
                 "--security-opt no-new-privileges --shm-size 1g "
                 "-e LP_PROVIDER=sandbox -e LP_IDLE_SEC=%d -e LP_DEADLINE=%d %s >/dev/null"
                 % (self.ctr(rec), self.ctr(rec)[:60], rec["id"], rec["deadline"], max(1, int(ct.get("cores") or 2)),
                    int(ct.get("memory_mb") or 4096), idle, rec["deadline"], tag))

    def _exec_argv(self, rec, cmd, interactive=True, tty=False):
        c = self.host_conn()
        inner = "sudo docker exec %s%s %s bash -c %s" % ("-i " if interactive else "", "-t " if tty else "", self.ctr(rec),
                                                         q("mkdir -p /run/lp/jobs && touch /run/lp/heartbeat; " + cmd))
        return ["ssh", "-tt" if tty else "-T"] + sshx.target(c) + [inner]

    def run(self, rec, cmd, input=None, capture=True, text=True, check=True, timeout=None, tty=False, extra_ssh=None):
        if isinstance(input, bytes):
            text = False
        argv = self._exec_argv(rec, cmd, tty=tty)
        if not capture:
            return subprocess.run(argv, input=input, timeout=timeout)
        p = subprocess.run(argv, capture_output=True, text=text, input=input, timeout=timeout)
        if check and p.returncode != 0:
            err = p.stderr if text else (p.stderr or b"").decode("utf-8", "replace")
            raise LpError("sandbox %s: %s failed: %s" % (rec["id"], cmd[:120], (err or "")[-1000:]))
        return p

    def ssh_argv(self, rec):
        return self._exec_argv(rec, "exec bash -l", tty=True)

    def tunnel_argv(self, rec, remote_port, local_port):
        return None  # handled by tunnel(): an exec-based forwarder, nothing is published on the sandbox host

    def forward(self, rec, remote_port, local_port):
        """Local TCP listener; each connection = docker exec bash /dev/tcp to the port inside the container."""
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", local_port))
        srv.listen(16)
        relay = "exec 3<>/dev/tcp/127.0.0.1/%d; cat <&3 & cat >&3; kill %%1" % int(remote_port)

        def handle(conn):
            p = subprocess.Popen(self._exec_argv(rec, relay), stdin=subprocess.PIPE, stdout=subprocess.PIPE)

            def up_():
                try:
                    while True:
                        d = conn.recv(65536)
                        if not d:
                            break
                        p.stdin.write(d)
                        p.stdin.flush()
                except OSError:
                    pass
                finally:
                    try:
                        p.stdin.close()
                    except OSError:
                        pass
            threading.Thread(target=up_, daemon=True).start()
            try:
                while True:
                    d = p.stdout.read1(65536)
                    if not d:
                        break
                    conn.sendall(d)
            except OSError:
                pass
            finally:
                conn.close()
                p.kill()
        while True:
            c, _ = srv.accept()
            threading.Thread(target=handle, args=(c,), daemon=True).start()

    def bootstrap_image(self, rec, img, log):
        pass

    def status(self, rec):
        p = self.hsh("docker inspect -f '{{.State.Status}}' %s" % self.ctr(rec), check=False)
        return {"container": (p.stdout or p.stderr).strip()}

    def destroy(self, rec, reason):
        self.hsh("docker rm -f %s >/dev/null 2>&1; true" % self.ctr(rec))

    def reap(self, recs):
        acts = []
        if not recs:
            return acts
        try:
            names = set(self.hsh("docker ps -a --filter label=lp.machine --filter status=running --format '{{.Names}}'").stdout.split())
        except Exception:
            return acts
        for r in recs:
            if r.get("state") == "creating":
                continue
            if self.ctr(r) not in names:
                self.hsh("docker rm -f %s >/dev/null 2>&1; true" % self.ctr(r), check=False)
                r.update({"state": "destroyed", "ended": util.now(), "end_reason": r.get("end_reason") or "ended in the sandbox (lp-guard idle/deadline)"})
                store.save(r)
                store.log_event({"event": "gone", "id": r["id"], "provider": "sandbox", "reason": r["end_reason"]})
                acts.append("%s is gone: %s" % (r["id"], r["end_reason"]))
        return acts


def sys_say(m):
    import sys
    sys.stderr.write("lp machine: %s\n" % m)
    sys.stderr.flush()
