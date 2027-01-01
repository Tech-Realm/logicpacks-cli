"""local + ssh: machines on the user's OWN computers (bring your own compute; free).

local  this computer: a container (Docker / Podman / Colima / Docker Desktop / WSL) or, with no engine or for
       Apple Silicon GPU work, a "bare" machine = a folder under ~/.logicpacks/machines/bare/<id>
ssh    a registered own machine (lp machine add NAME --ssh user@host): a container there, or bare
       (Linux bare installs onto the host itself, like a rented box; a Mac over ssh gets a folder machine)

Containers: built from the same image recipes (one docker build per recipe hash, cached on that host), run with
caps dropped, no-new-privileges, no host mounts, cpu/memory/pids limits and the on-box lp-guard (idle/deadline ->
the container stops itself). NVIDIA GPUs are passed in when the host has the NVIDIA container runtime.
Own-machine containers share the host's network like any program the user runs; untrusted code belongs on `sandbox`.
"""
import io
import os
import re
import shlex
import socket
import subprocess
import tarfile
import threading
import time

from ... import util
from ...util import LpError
from .. import hosts, images, sshx, store
from . import Provider, q

DOCKERFILE = """FROM {base}
ENV LP_IN_CONTAINER=1 DEBIAN_FRONTEND=noninteractive
COPY lp/ /opt/lp/
RUN mkdir -p /opt/lp/bin /run/lp && install -m 755 /opt/lp/lp-guard.sh /opt/lp/bin/lp-guard.sh && \\
    echo 'an lp container; lp-guard may end it' > /etc/lp-machine && \\
    apt-get update -qq && apt-get install -y -qq curl ca-certificates procps sudo >/dev/null && \\
    LP_PROVIDER={provider} bash /opt/lp/image/setup.sh && apt-get clean && rm -rf /var/lib/apt/lists/*
CMD ["bash", "-c", "mkdir -p /run/lp; /opt/lp/bin/lp-guard.sh & exec sleep infinity"]
"""

FOLDER_PATHS = [("/run/lp", "${LP_ROOT}/run"), ("/var/log/lp", "${LP_ROOT}/log"), ("/opt/lp", "${LP_ROOT}/lp"),
                ("/work", "${LP_ROOT}/work")]


def build_context(img, base, provider):
    """docker build context (plain GNU tar: lp/{lib.sh,lp-guard.sh,image/...} + Dockerfile)"""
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
        df = DOCKERFILE.format(base=base, provider=provider).encode()
        ti = tarfile.TarInfo("Dockerfile")
        ti.size = len(df)
        ti.mtime = int(time.time())
        t.addfile(ti, io.BytesIO(df))
    return buf.getvalue()


def folder_rewrite(cmd):
    for a, b in FOLDER_PATHS:
        cmd = re.sub(r"(?<![\w./$-])%s(?=[/\s'\";:)|&]|$)" % re.escape(a), b, cmd)
    return cmd


class OwnProvider(Provider):
    paid = False
    kind = "?"

    # ---------------------------------------------------------------- helpers
    def host(self, rec):
        return hosts.get_host(rec.get("host_name") or "local")

    def facts(self, rec):
        return rec.get("host_facts") or hosts.facts(rec.get("host_name"))

    def engine(self, rec):
        e = self.facts(rec).get("engine")
        if not e:
            raise LpError("no container engine on %s (lp machine doctor %s)" % (rec.get("host_name") or "local",
                                                                                  rec.get("host_name") or ""))
        return e

    def ctr(self, rec):
        return "lp-%s" % rec["id"]

    def folder(self, rec):
        return rec["folder"]

    def lp_dir(self, rec):
        return "${LP_ROOT}/lp" if rec.get("mode") == "folder" else "/opt/lp"

    def setup_script(self, rec, img):
        if rec.get("mode") == "folder":
            return (img.get("bare") or {})[rec["platform"]]
        return "setup.sh"

    def health_script(self, rec, img):
        if rec.get("mode") == "folder":
            return (img.get("bare_health") or {}).get(rec["platform"], "health.sh")
        return "health.sh"

    def available(self):
        return True, ""

    # ---------------------------------------------------------------- up
    def up(self, rec, img, opts):
        hname = rec.get("host_name") or "local"
        h = hosts.get_host(hname)
        f = hosts.facts(hname, refresh=True)
        if not f.get("engine") and h.kind == "local" and f.get("colima") == "yes" and hosts.mode_for(h, f, img) == "container":
            h.start_engine(sys_say)
            f = hosts.facts(hname, refresh=True)
        mode = hosts.mode_for(h, f, img)
        plat = "%s-%s" % (f["os"], f["arch"])
        rec.update({"host_name": hname, "host_facts": f, "platform": plat,
                    "gpu": (f.get("gpus") or "").strip(";")[:40] if f["gpu"] != "none" else None})
        if mode == "container":
            rec["mode"] = "container"
            self._up_container(rec, img, f)
        elif f["os"] == "darwin":
            rec["mode"] = "folder"
            root = ("%s/.logicpacks/machines/bare/%s" % (f["home"], rec["id"])) if h.kind == "local" else \
                   ("%s/.lp-machines/%s" % (f["home"], rec["id"]))
            rec["folder"] = root
            rec["provider_id"] = root
            store.save(rec)
            h.sh("mkdir -p %s/{lp/bin,run/jobs,log/jobs,work}" % q(root))
            # setup runs through core.bootstrap_image (push lib + image, then the platform's bare recipe)
        else:
            if f.get("root") not in ("yes", "sudo"):
                raise LpError("%s: bare Linux machines install onto the host and need root or passwordless sudo" % hname)
            rec["mode"] = "host"
            rec["provider_id"] = "host:%s" % hname
            store.save(rec)
        store.save(rec)

    def _up_container(self, rec, img, f):
        eng = self.engine(rec)
        h = self.host(rec)
        gpu = f["gpu"] == "nvidia" and f.get("nvidia_runtime") == "yes" and img.get("gpu") != "no"
        base = (img.get("vast_image") or "nvidia/cuda:12.4.1-base-ubuntu22.04") if gpu else (img.get("container_base") or "ubuntu:24.04")
        tag = "lp/%s:%s%s" % (img["name"], _hash(img), "-cuda" if gpu else "")
        if h.sh("%s image inspect %s >/dev/null 2>&1" % (eng, tag), check=False).returncode != 0:
            sys_say("building %s on %s (one time per recipe change; later machines start in seconds)" % (tag, h.name))
            ctx = build_context(img, base, self.name)
            p = h.sh("d=$(mktemp -d); tar -x -C $d && %s build -q -t %s $d; rc=$?; rm -rf $d; exit $rc" % (eng, tag),
                     input=ctx, check=False, timeout=5400, text=False)
            if p.returncode != 0:
                raise LpError("build of %s on %s failed: %s" % (tag, h.name, (p.stderr or b"").decode("utf-8", "replace")[-1500:]))
        ct = img.get("ct") or {}
        cpus = max(1, min(int(ct.get("cores") or 2), int(f.get("cpus") or 2)))
        mem = int(ct.get("memory_mb") or 4096)
        if f.get("mem_mb"):
            mem = max(1024, min(mem, int(f["mem_mb"] * 0.75)))
        idle = int(rec.get("idle_minutes") or 15) * 60
        gpu_arg = ("--device nvidia.com/gpu=all " if "podman" in eng else "--gpus all ") if gpu else ""
        for v in img.get("volumes") or []:      # named volumes only (persistent model cache); never a host path
            src = v.split(":", 1)[0]
            if not src or src.startswith(("/", ".", "~")) or ":" not in v:
                raise LpError("image %s: only named volumes are allowed (%s)" % (img["name"], v))
            gpu_arg += "-v %s " % q(v)
        for k, v in (img.get("env") or {}).items():
            gpu_arg += "-e %s=%s " % (k, q(str(v)))
        rec.update({"provider_id": self.ctr(rec), "baked": True, "image_tag": tag})
        store.save(rec)
        h.sh("%s run -d --name %s --hostname %s --label lp.machine=%s --label lp.deadline=%d --cpus %d --memory %dm "
             "--pids-limit 4096 --cap-drop NET_RAW --cap-drop NET_ADMIN --cap-drop SYS_ADMIN --security-opt no-new-privileges "
             "--shm-size 1g %s-e LP_PROVIDER=%s -e LP_IDLE_SEC=%d -e LP_DEADLINE=%d %s >/dev/null"
             % (eng, self.ctr(rec), self.ctr(rec)[:60], rec["id"], rec["deadline"], cpus, mem, gpu_arg, self.name, idle,
                rec["deadline"], tag), timeout=300)

    def bootstrap_image(self, rec, img, log):
        from .. import core
        core.push_image(self, rec, img)
        core.run_setup(self, rec, img, log)

    # ---------------------------------------------------------------- run
    def _wrap(self, rec, cmd):
        mode = rec.get("mode")
        if mode == "folder":
            root = self.folder(rec)
            return ("export LP_ROOT=%s LP_RUN=%s/run LP_LOG=%s/log/setup.log LP_BARE=1; "
                    "export PATH=\"$LP_ROOT/lp/bin:$LP_ROOT/venv/bin:$PATH\"; mkdir -p $LP_ROOT/run/jobs $LP_ROOT/log/jobs $LP_ROOT/work; "
                    "touch $LP_ROOT/run/heartbeat; cd $LP_ROOT/work; %s" % (q(root), q(root), q(root), folder_rewrite(cmd)))
        return "mkdir -p /run/lp/jobs && touch /run/lp/heartbeat; " + cmd

    def _argv(self, rec, cmd, tty=False):
        h = self.host(rec)
        mode = rec.get("mode")
        if mode == "container":
            inner = "%s exec -i %s%s bash -c %s" % (self.engine(rec), "-t " if tty else "", self.ctr(rec), q(self._wrap(rec, cmd)))
            return h.argv(inner, tty=tty)
        if mode == "host":
            f = self.facts(rec)
            pre = "" if f.get("root") == "yes" else "sudo -n "
            return h.argv("%sbash -c %s" % (pre, q(self._wrap(rec, cmd))), tty=tty)
        return h.argv("bash -c %s" % q(self._wrap(rec, cmd)), tty=tty)

    def run(self, rec, cmd, input=None, capture=True, text=True, check=True, timeout=None, tty=False, extra_ssh=None):
        if isinstance(input, bytes):
            text = False
        argv = self._argv(rec, cmd, tty=tty)
        if not capture:
            return subprocess.run(argv, input=input, timeout=timeout)
        p = subprocess.run(argv, capture_output=True, text=text, input=input, timeout=timeout)
        if check and p.returncode != 0:
            err = p.stderr if text else (p.stderr or b"").decode("utf-8", "replace")
            raise LpError("%s %s: %s failed: %s" % (self.name, rec["id"], cmd[:120], (err or "")[-1000:]))
        return p

    def ssh_argv(self, rec):
        return self._argv(rec, "exec bash -l", tty=True)

    def tunnel_argv(self, rec, remote_port, local_port):
        if rec.get("mode") == "container" or (self.name == "local"):
            return None     # forward(): exec relay (container) / nothing to do (a local folder machine is on localhost)
        return ["ssh", "-N", "-L", "127.0.0.1:%d:127.0.0.1:%d" % (local_port, remote_port)] + sshx.target(self.host(rec).conn)

    def forward(self, rec, remote_port, local_port):
        if rec.get("mode") != "container":
            if self.name == "local":
                print("local folder machine: the port is already on this computer: 127.0.0.1:%d" % remote_port)
                return 0
            return subprocess.call(self.tunnel_argv(rec, remote_port, local_port))
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", local_port))
        srv.listen(16)
        relay = "exec 3<>/dev/tcp/127.0.0.1/%d; cat <&3 & cat >&3; kill %%1" % int(remote_port)

        def handle(conn):
            p = subprocess.Popen(self._argv(rec, relay), stdin=subprocess.PIPE, stdout=subprocess.PIPE)

            def pump():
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
            threading.Thread(target=pump, daemon=True).start()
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

    # ---------------------------------------------------------------- status / destroy / reap
    def status(self, rec):
        h = self.host(rec)
        try:
            if rec.get("mode") == "container":
                p = h.sh("%s inspect -f '{{.State.Status}}' %s" % (self.engine(rec), self.ctr(rec)), check=False, timeout=60)
                return {"container": (p.stdout or p.stderr).strip(), "host": h.name}
            if rec.get("mode") == "folder":
                p = h.sh("test -d %s && echo present || echo gone" % q(self.folder(rec)), check=False, timeout=60)
                return {"folder": p.stdout.strip(), "host": h.name}
            return {"host": h.name, "mode": "host"}
        except Exception as e:
            return {"error": str(e)[:160]}

    def destroy(self, rec, reason):
        if not rec.get("mode"):
            return
        h = self.host(rec)
        if rec["mode"] == "container":
            h.sh("%s rm -f %s >/dev/null 2>&1; true" % (self.engine(rec), self.ctr(rec)), check=False, timeout=120)
        elif rec["mode"] == "folder":
            root = self.folder(rec)
            if "/.logicpacks/machines/bare/" not in root and "/.lp-machines/" not in root:
                raise LpError("refusing to remove unexpected folder %s" % root)
            h.sh("for f in %s/run/jobs/*.pid; do [ -f \"$f\" ] && kill -TERM -- -$(cat $f) $(cat $f) 2>/dev/null; done; "
                 "pkill -f %s 2>/dev/null; sleep 1; rm -rf %s; true" % (q(root), q(root), q(root)), check=False, timeout=120)
        else:
            self.run(rec, "for f in /run/lp/jobs/*.pid; do [ -f \"$f\" ] && kill $(cat $f) 2>/dev/null; rm -f $f; done; true",
                     check=False)

    def reap(self, recs):
        acts = []
        now = util.now()
        for r in recs:
            if r.get("state") == "creating" and now - r.get("created", now) < 7200:
                continue
            gone = False
            why = None
            try:
                st = self.status(r)
            except Exception:
                continue
            if "error" in st:
                continue
            if r.get("mode") == "container" and st.get("container") != "running":
                gone, why = True, "the container stopped itself (lp-guard idle/deadline)"
            elif r.get("mode") == "folder" and st.get("folder") == "gone":
                gone, why = True, "folder removed"
            elif r.get("deadline") and now > r["deadline"] + 60:
                why = "past deadline (max %.1f h)" % float(r.get("max_hours") or 0)
            if why and not gone:
                try:
                    self.destroy(r, why)
                except Exception:
                    continue
            if why:
                if r.get("mode") == "container":
                    try:
                        self.destroy(r, why)
                    except Exception:
                        pass
                r.update({"state": "destroyed", "ended": now, "end_reason": r.get("end_reason") or why})
                store.save(r)
                store.log_event({"event": "gone", "id": r["id"], "provider": self.name, "reason": why})
                acts.append("%s on %s: %s" % (r["id"], r.get("host_name"), why))
        return acts


def _hash(img):
    from .proxmox import ProxmoxProvider
    return ProxmoxProvider.image_hash(None, img)


class LocalProvider(OwnProvider):
    name = "local"


class SshProvider(OwnProvider):
    name = "ssh"

    def available(self):
        reg = hosts.registry()
        return (True, "") if reg else (False, "no own machines registered (lp machine add NAME --ssh user@host)")


def sys_say(m):
    import sys
    sys.stderr.write("lp machine: %s\n" % m)
    sys.stderr.flush()
