"""Bring your own compute: the user's own machines.

`local` = this computer. `ssh` = any machine the user owns and registered with
    lp machine add NAME --ssh user@host [--jump user@bastion] [--key PATH] [--port N] [--mode auto|container|bare]

A host runs machines either as containers (Docker/Podman; on a Mac through Colima/Docker Desktop, on Windows through
Docker Desktop or WSL) or, with no container engine, "bare": a machine is a folder on the host and commands run there
(the only way to use Apple Silicon's GPU, since containers on a Mac cannot reach Metal).

Facts about a host (os, arch, engine, gpu, disk) come from probe() and are cached in the registry for routing;
`lp machine doctor [NAME]` re-probes and prints what works and how to fix what doesn't.
"""
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import time

from .. import util
from ..util import LpError
from . import store, sshx

REG = "own_machines"     # key in machines/config.json: {name: {"ssh": {...}, "mode": "auto", "facts": {...}}}


def _norm_arch(m):
    m = (m or "").lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(m, m)


# ------------------------------------------------------------------ registry
def registry():
    return dict(store.config().get(REG) or {})


def save_registry(reg):
    c = util.load_json(store.config_path()) or {}
    c[REG] = reg
    util.save_json(store.config_path(), c)


def add_proxmox(name, ssh, remote_ssh=None, storage="local-lvm", bridge="vmbr0", ostemplate=None, gw=None,
                emulator=False, sandbox=False):
    """register a Proxmox node you own (proxmox provider: LXC per machine; optionally the Android emulator host /
    the sandbox VM host). Stored in your config, never in code."""
    c = store.migrate_config(util.load_json(store.config_path()) or {})
    hl = c.setdefault("proxmox", {})
    nodes = [n for n in hl.get("nodes") or [] if n.get("name") != name]
    n = {"name": name, "ssh": ssh, "storage": storage, "bridge": bridge,
         "ostemplate": ostemplate or "local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst"}
    if remote_ssh:
        n["remote_ssh"] = remote_ssh
    if gw:
        n["gw"] = gw
    nodes.append(n)
    hl["nodes"] = nodes
    if emulator:
        hl["emulator_node"] = name
    if sandbox:
        c.setdefault("sandbox", {})["node"] = name
    util.save_json(store.config_path(), c)
    return n


def remove_proxmox(name):
    c = store.migrate_config(util.load_json(store.config_path()) or {})
    hl = c.get("proxmox") or {}
    before = len(hl.get("nodes") or [])
    hl["nodes"] = [n for n in hl.get("nodes") or [] if n.get("name") != name]
    if hl.get("emulator_node") == name:
        hl["emulator_node"] = None
    if (c.get("sandbox") or {}).get("node") == name:
        c["sandbox"]["node"] = None
    util.save_json(store.config_path(), c)
    return len(hl["nodes"]) < before


def add(name, ssh, jump=None, key=None, port=None, mode="auto"):
    if not name or "/" in name or name in ("local", "vast", "proxmox", "sandbox", "android"):
        raise LpError("pick another name than %r" % name)
    user, _, host = ssh.rpartition("@")
    conn = {"own": True, "host": host, "user": user or None, "jump": jump, "key": key, "port": port}
    reg = registry()
    reg[name] = {"ssh": conn, "mode": mode, "added": util.now()}
    save_registry(reg)
    return reg[name]


def remove(name):
    reg = registry()
    if name in reg:
        reg.pop(name)
        save_registry(reg)
        return True
    return False


# ------------------------------------------------------------------ hosts
class Host:
    kind = "?"
    name = "?"
    mode = "auto"

    def sh(self, cmd, input=None, check=True, timeout=600, text=True):
        raise NotImplementedError

    def argv(self, cmd, tty=False):
        """argv that runs a bash command string on the host (stdin passes through)."""
        raise NotImplementedError

    def probe(self):
        script = r'''
os=$(uname -s); arch=$(uname -m)
eng=""; for e in docker podman; do
  if command -v $e >/dev/null 2>&1; then
    if $e info >/dev/null 2>&1; then eng="$e"; break
    elif sudo -n $e info >/dev/null 2>&1; then eng="sudo -n $e"; break; fi
  fi
done
gpu=none; gpus=""
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then gpu=nvidia; gpus=$(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader | tr '\n' ';'); fi
if [ "$os" = Darwin ] && [ "$arch" = arm64 ]; then gpu=apple; gpus=$(sysctl -n machdep.cpu.brand_string); fi
nvrt=no; [ -n "$eng" ] && $eng info 2>/dev/null | grep -qi 'nvidia' && nvrt=yes
kvm=no; [ -c /dev/kvm ] && [ -w /dev/kvm -o "$(id -u)" = 0 ] && kvm=yes
root=no; [ "$(id -u)" = 0 ] && root=yes; sudo -n true 2>/dev/null && root=sudo
if [ "$os" = Darwin ]; then mem=$(( $(sysctl -n hw.memsize) / 1048576 )); cpus=$(sysctl -n hw.ncpu)
else mem=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo); cpus=$(nproc); fi
disk=$(df -Pk "$HOME" | awk 'NR==2{print int($4/1024)}')
py=$(command -v python3 >/dev/null && python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')
mlx=no; [ "$gpu" = apple ] && python3 -c 'import mlx.core' >/dev/null 2>&1 && mlx=yes
colima=no; command -v colima >/dev/null 2>&1 && colima=yes
printf '{"os":"%s","arch":"%s","engine":"%s","gpu":"%s","gpus":"%s","nvidia_runtime":"%s","kvm":"%s","root":"%s","mem_mb":%s,"cpus":%s,"disk_free_mb":%s,"python":"%s","mlx":"%s","colima":"%s","home":"%s"}\n' \
  "$os" "$arch" "$eng" "$gpu" "$gpus" "$nvrt" "$kvm" "$root" "${mem:-0}" "${cpus:-0}" "${disk:-0}" "$py" "$mlx" "$colima" "$HOME"
'''
        p = self.sh(script, check=False, timeout=60)
        out = (p.stdout or "").strip().splitlines()
        if p.returncode != 0 or not out:
            raise LpError("%s: probe failed: %s" % (self.name, ((p.stderr or "") + (p.stdout or ""))[-300:]))
        f = json.loads(out[-1])
        f["os"] = f["os"].lower()
        f["arch"] = _norm_arch(f["arch"])
        f["probed"] = util.now()
        return f


class LocalHost(Host):
    kind = "local"
    name = "local"

    def __init__(self):
        self.mode = (store.config().get("local") or {}).get("mode", "auto")

    def _bash(self):
        if sys.platform.startswith("win"):
            if shutil.which("bash"):
                return [shutil.which("bash"), "-c"]
            if shutil.which("wsl"):
                return ["wsl", "-e", "bash", "-c"]     # Windows: run through WSL
            raise LpError("Windows: install WSL (wsl --install) or Git Bash so lp machine can run local machines")
        return ["bash", "-c"]

    def argv(self, cmd, tty=False):
        return self._bash() + [cmd]

    def sh(self, cmd, input=None, check=True, timeout=600, text=True):
        if isinstance(input, bytes):
            text = False
        p = subprocess.run(self.argv(cmd), capture_output=True, text=text, input=input, timeout=timeout)
        if check and p.returncode != 0:
            err = p.stderr if text else (p.stderr or b"").decode("utf-8", "replace")
            raise LpError("local: %s failed: %s" % (cmd[:120], (err or "")[-1000:]))
        return p

    def start_engine(self, say=None):
        """Mac/Linux: start Colima if it is installed and no engine answers (Docker Desktop must be opened by the user)."""
        if shutil.which("colima"):
            (say or (lambda m: None))("starting Colima (container engine for this Mac)")
            r = subprocess.run(["colima", "start"], capture_output=True, text=True, timeout=600)
            return r.returncode == 0
        return False


class SshHost(Host):
    kind = "ssh"

    def __init__(self, name):
        reg = registry()
        if name not in reg:
            raise LpError("no own machine named %r (lp machine add %s --ssh user@host)" % (name, name))
        self.name = name
        self.entry = reg[name]
        self.conn = dict(self.entry["ssh"], own=True)
        self.mode = self.entry.get("mode", "auto")

    def argv(self, cmd, tty=False):
        return ["ssh", "-tt" if tty else "-T"] + sshx.target(self.conn) + [cmd]

    def sh(self, cmd, input=None, check=True, timeout=600, text=True):
        if isinstance(input, bytes):
            text = False
        p = subprocess.run(self.argv("bash -c %s" % shlex.quote(cmd)), capture_output=True, text=text, input=input, timeout=timeout)
        if check and p.returncode != 0:
            err = p.stderr if text else (p.stderr or b"").decode("utf-8", "replace")
            raise LpError("%s: %s failed: %s" % (self.name, cmd[:120], (err or "")[-1000:]))
        return p


def get_host(name):
    return LocalHost() if name in (None, "", "local") else SshHost(name)


def facts(name, refresh=False, max_age=3600):
    """cached probe of a host; local is re-probed when older than max_age, ssh hosts too (cheap: one ssh call)."""
    reg_key = "local" if name in (None, "", "local") else name
    c = store.config()
    cache = (c.get("host_facts") or {}).get(reg_key)
    if cache and not refresh and util.now() - cache.get("probed", 0) < max_age:
        return cache
    f = get_host(name).probe()
    cfg = util.load_json(store.config_path()) or {}
    cfg.setdefault("host_facts", {})[reg_key] = f
    util.save_json(store.config_path(), cfg)
    return f


def mode_for(host, f, img):
    """'container' or 'bare' for this image on this host."""
    m = host.mode if host.mode in ("container", "bare") else "auto"
    plat = "%s-%s" % (f["os"], f["arch"])
    bare = img.get("bare") or {}
    if m == "auto":
        # Apple Silicon GPU work must run bare (containers on a Mac cannot reach Metal)
        if f["gpu"] == "apple" and img.get("gpu") != "no" and plat in bare:
            return "bare"
        if f.get("engine"):
            return "container"
        if plat in bare or ("linux" in f["os"] and f.get("root") in ("yes", "sudo") and "linux" in bare):
            return "bare"
        return "container"     # fails later with a clear "no container engine" message
    return m


def fits(name, img, gpu_flag=None):
    """(ok, why): can this own host run this image? (hardware + engine + platform)"""
    try:
        f = facts(name)
    except Exception as e:
        return False, str(e)[:160]
    host = get_host(name)
    if host.kind not in (img.get("providers") or []):
        return False, "%s does not run on %s machines yet (runs on: %s)" % (img["name"], host.kind, ", ".join(img.get("providers") or []))
    mode = mode_for(host, f, img)
    plat = "%s-%s" % (f["os"], f["arch"])
    want_gpu = img.get("gpu") == "required" or (gpu_flag and str(gpu_flag).lower() not in ("none", "no", "0", "false"))
    if mode == "container":
        if not f.get("engine"):
            return False, "no container engine (docker/podman) on %s; lp machine doctor %s" % (host.name, host.name)
        cplat = "linux-" + f["arch"] if f["os"] == "darwin" else plat   # a Mac's containers are linux/<arch>
        allowed = img.get("platforms") or ["linux-amd64", "linux-arm64"]
        if cplat not in allowed:
            return False, "%s needs %s; %s runs %s containers" % (img["name"], "/".join(allowed), host.name, cplat)
        if want_gpu and not (f["gpu"] == "nvidia" and f.get("nvidia_runtime") == "yes"):
            return False, "%s needs an NVIDIA GPU usable by containers (found gpu=%s, nvidia runtime=%s)" % (
                img["name"], f["gpu"], f.get("nvidia_runtime"))
        if img.get("needs_kvm") and f.get("kvm") != "yes":
            return False, "%s needs /dev/kvm" % img["name"]
        return True, "container on %s (%s)" % (host.name, cplat)
    bare = img.get("bare") or {}
    key = plat if plat in bare else ("linux" if f["os"] == "linux" and "linux" in bare else None)
    if not key:
        return False, "%s has no bare recipe for %s" % (img["name"], plat)
    if want_gpu and f["gpu"] == "none":
        return False, "%s needs a GPU; %s has none" % (img["name"], host.name)
    return True, "bare on %s (%s, gpu=%s)" % (host.name, plat, f["gpu"])


# ------------------------------------------------------------------ doctor
def doctor(name=None, fix=False, out=print):
    host = get_host(name)
    ok = True
    try:
        f = facts(name, refresh=True)
    except Exception as e:
        out("%-8s %s: unreachable: %s" % ("FAIL", host.name, e))
        if host.kind == "ssh":
            out("         check: ssh %s true   (lp uses your normal ssh config/keys; --key PATH to pin one)"
                % " ".join(shlex.quote(x) for x in sshx.target(host.conn)[-1:]))
        return 1
    out("%s: %s/%s, %d CPU, %.1f GB RAM, %.1f GB free disk, python %s" % (
        host.name, f["os"], f["arch"], f["cpus"], f["mem_mb"] / 1024, f["disk_free_mb"] / 1024, f["python"] or "-"))
    if f["engine"]:
        out("  ok     container engine: %s" % f["engine"])
    else:
        ok = False
        if host.kind == "local" and f.get("colima") == "yes":
            if fix and host.start_engine(out):
                f = facts(name, refresh=True)
                out("  ok     container engine: %s (Colima started)" % (f["engine"] or "?"))
                ok = bool(f["engine"])
            else:
                out("  WARN   no container engine running: colima start   (or lp machine doctor --fix)")
        else:
            hint = {"darwin": "brew install colima docker && colima start  (or Docker Desktop)",
                    "linux": "curl -fsSL https://get.docker.com | sh   (or install podman)",
                    "windows": "install Docker Desktop, or WSL + docker inside it"}.get(f["os"], "install docker or podman")
            out("  WARN   no container engine: %s. Bare mode still works for images with a bare recipe." % hint)
    g = {"nvidia": "NVIDIA %s (containers: %s)" % (f["gpus"].strip(";"), "yes" if f["nvidia_runtime"] == "yes" else
                                                     "no - install nvidia-container-toolkit; bare mode can still use it"),
         "apple": "Apple Silicon GPU (Metal) - %s; MLX %s" % (f["gpus"], "installed" if f["mlx"] == "yes" else
                                                              "not installed (pip install mlx-lm; lp installs it in the machine)"),
         "none": "no GPU - GPU images go to another own machine, or to a rented GPU only if you opted in"}[f["gpu"]]
    out("  info   gpu: %s" % g)
    out("  info   kvm: %s (android emulator)" % f["kvm"])
    if f["disk_free_mb"] < 15000:
        out("  WARN   only %.1f GB free disk: images need 2-30 GB each" % (f["disk_free_mb"] / 1024))
    from . import images
    out("  images:")
    for img in images.all_images():
        y, why = fits(name, img)
        tag = "" if img.get("status", "ready") == "ready" else " [%s]" % img["status"]
        out("    %-12s %s  %s%s" % (img["name"], "yes" if y else "no ", why, tag))
    return 0 if ok else 1
