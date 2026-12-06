"""Android machines: a fresh Android 11 emulator per task on a Proxmox node with KVM (proxmox.emulator_node).

* image `lp-android/emu:1` = your emulator runtime image (config android.base_image) + socat; the SDK (config
  android.sdk_src, a path on the node) is copied once to /srv/lp-machine/android/sdk (read-only mount), so lp never
  depends on or touches whatever else runs on that node
* every instance gets a new AVD dir (only config files); the emulator builds a clean userdata on first boot (-wipe-data)
* network `lp-android` (bridge lpand0): internet only, private ranges dropped in DOCKER-USER
* adb lives inside the instance (its own adb server in its own netns, never the host's shared adb server);
  `lp machine tunnel <id> adb` publishes it to you through an authenticated ssh tunnel (127.0.0.1 on the node only)
* idle: no lp heartbeat for idle_minutes -> the node reaper removes it; deadline -> removed
"""
import os
import shlex
import subprocess
import sys
import time

from ... import util
from ...util import LpError
from .. import images, store
from .proxmox import ProxmoxProvider, PRIVATE_V4
from . import Provider, q

ROOT = "/srv/lp-machine/android"
EMU_IMG = "lp-android/emu:1"
NET = "lp-android"
SUBNET = "172.31.240.0/24"

AVD_CONFIG = """AvdId=lpphone
avd.ini.displayname=lpphone
abi.type=x86_64
hw.cpu.arch=x86_64
hw.cpu.ncore=4
hw.ramSize=3072
vm.heapSize=256
disk.dataPartition.size=6G
image.sysdir.1=system-images/android-30/google_apis/x86_64/
tag.id=google_apis
tag.display=Google APIs
hw.lcd.width=720
hw.lcd.height=1600
hw.lcd.density=320
hw.gpu.enabled=yes
hw.gpu.mode=swiftshader_indirect
hw.keyboard=yes
hw.audioInput=no
hw.audioOutput=no
hw.camera.back=none
hw.camera.front=none
showDeviceFrame=no
fastboot.forceColdBoot=yes
"""

HOST_SETUP = r"""
set -e
mkdir -p %(root)s/inst %(root)s/image
if [ ! -x %(root)s/sdk/emulator/emulator ]; then cp -a %(sdk_src)s %(root)s/sdk.tmp && mv %(root)s/sdk.tmp %(root)s/sdk; fi
if [ ! -x %(root)s/sdk/platform-tools/adb ]; then curl -fsSL -o /tmp/pt.zip https://dl.google.com/android/repository/platform-tools-latest-linux.zip && rm -rf %(root)s/sdk/platform-tools && unzip -q -o /tmp/pt.zip -d %(root)s/sdk && rm /tmp/pt.zip; fi
if ! docker image inspect %(img)s >/dev/null 2>&1; then
  printf 'FROM %(base)s\nRUN apt-get update && apt-get install -y --no-install-recommends socat procps && rm -rf /var/lib/apt/lists/*\n' > %(root)s/image/Dockerfile
  docker build -q -t %(img)s %(root)s/image >/dev/null
fi
docker network inspect %(net)s >/dev/null 2>&1 || docker network create -o com.docker.network.bridge.name=lpand0 %(net)s >/dev/null
SUB=$(docker network inspect -f "{{(index .IPAM.Config 0).Subnet}}" %(net)s)
for d in %(private)s; do
  iptables -C DOCKER-USER -i lpand0 -d $d -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP 2>/dev/null || \
  iptables -I DOCKER-USER -i lpand0 -d $d -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP
done
iptables -C DOCKER-USER -i lpand0 -d $SUB -j RETURN 2>/dev/null || iptables -I DOCKER-USER -i lpand0 -d $SUB -j RETURN
iptables -C INPUT -i lpand0 -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP 2>/dev/null || iptables -I INPUT -i lpand0 -m conntrack ! --ctstate RELATED,ESTABLISHED -j DROP
echo host-ready
"""


class AndroidProvider(Provider):
    name = "android"
    paid = False

    def __init__(self):
        self.hl = ProxmoxProvider()

    def node(self, rec=None):
        if rec and rec.get("node"):
            return self.hl.node_by_name(rec["node"])
        # the emulator host needs KVM + the emulator runtime (proxmox.emulator_node, else the first node)
        n = self.hl.default_node("emulator_node")
        if not n.via:
            raise LpError("%s unreachable (android machines run there)" % n.name)
        return n

    def available(self):
        try:
            self.node()
            return True, ""
        except LpError as e:
            return False, str(e)

    def ctr(self, rec):
        return "lp-android-%s" % rec["id"]

    def up(self, rec, img, opts):
        node = self.node()
        self.hl.ensure_node_setup(node)
        ac = store.config().get("android") or {}
        if not (ac.get("sdk_src") and ac.get("base_image")):
            raise LpError("android needs an emulator runtime on the node: lp machine config android.base_image <docker image with "
                          "the emulator + KVM>; lp machine config android.sdk_src <path on the node to an Android SDK>")
        priv = " ".join(n for n in PRIVATE_V4 if not n.startswith(("0.", "127.", "224.", "240.")))
        node.sh(HOST_SETUP % {"root": ROOT, "img": EMU_IMG, "net": NET, "sub": SUBNET, "private": priv,
                              "sdk_src": q(ac["sdk_src"]), "base": ac["base_image"]}, timeout=1800)
        used = set(int(x) for x in node.sh("docker ps -a --filter label=lp.adbport --format '{{.Label \"lp.adbport\"}}'").stdout.split() if x.isdigit())
        port = next(p for p in range(15600, 15700) if p not in used)
        d = "%s/inst/%s" % (ROOT, rec["id"])
        rec.update({"node": node.name, "provider_id": self.ctr(rec), "adb_port": port, "baked": True, "dir": d})
        store.save(rec)
        node.sh("mkdir -p %s/avd/lpphone.avd %s/home && printf %s > %s/avd/lpphone.avd/config.ini && "
                "printf 'avd.ini.encoding=UTF-8\\npath=/avd/lpphone.avd\\npath.rel=avd/lpphone.avd\\ntarget=android-30\\n' > %s/avd/lpphone.ini && touch %s/heartbeat"
                % (d, d, q(AVD_CONFIG), d, d, d))
        idle = int(rec.get("idle_minutes") or 15) * 60
        emu = ("socat TCP-LISTEN:5600,fork,reuseaddr TCP:127.0.0.1:5555 & "
               "exec /sdk/emulator/emulator -avd lpphone -port 5554 -no-window -no-audio -no-boot-anim -no-snapshot -wipe-data "
               "-gpu swiftshader_indirect -accel on -no-metrics -camera-back none -camera-front none -memory 3072")
        node.sh("docker run -d --name %s --hostname lpphone --label lp.machine=%s --label lp.deadline=%d --label lp.adbport=%d "
                "--label lp.hb=%s/heartbeat --label lp.idle=%d --network %s --memory 5g --cpus 4 --pids-limit 4096 "
                "--device /dev/kvm -v %s/sdk:/sdk:ro -v %s/avd:/avd -v %s/home:/root -e ANDROID_AVD_HOME=/avd "
                "-e ANDROID_EMULATOR_HOME=/root/.android -p 127.0.0.1:%d:5600 %s bash -c %s"
                % (self.ctr(rec), rec["id"], rec["deadline"], port, d, idle, NET, ROOT, d, d, port, EMU_IMG, q(emu)))
        # wait for boot inside the instance
        t0 = time.time()
        while time.time() - t0 < 300:
            p = self.adb_raw(rec, "shell getprop sys.boot_completed", check=False)
            if (p.stdout or "").strip() == "1":
                break
            time.sleep(5)
        else:
            raise LpError("emulator did not boot in 300 s")
        rec["boot_s"] = int(time.time() - t0)
        # Chrome without the first-run screens (google_apis images are debuggable)
        self.adb_raw(rec, "root", check=False)
        time.sleep(3)
        self.adb_raw(rec, "shell \"echo '_ --disable-fre --no-default-browser-check --no-first-run' > /data/local/tmp/chrome-command-line\"", check=False)
        self.adb_raw(rec, "shell am set-debug-app --persistent com.android.chrome", check=False)
        with open(os.path.join(img["dir"], "health.sh"), "rb") as f:
            self.run(rec, "mkdir -p /opt/lp/image /run/lp && cat > /opt/lp/image/health.sh", input=f.read(), text=False)
        store.save(rec)

    # ------------------------------------------------------------------ adb plumbing
    def adb_raw(self, rec, args, check=True, input=None, capture=True, timeout=300):
        node = self.node(rec)
        cmd = "touch %s/heartbeat; docker exec %s %s /sdk/platform-tools/adb -s emulator-5554 %s" % (
            rec["dir"], "-i" if input is not None else "", self.ctr(rec), args)
        if not capture:
            return subprocess.run(["ssh", "-o", "BatchMode=yes", "-t" if os.isatty(1) else "-T", node.via, cmd])
        return node.sh(cmd, check=check, input=input, timeout=timeout)

    def adb(self, rec, cmd, tty=False):
        """lp machine exec <android-id> -- <adb args>   e.g.  shell getprop ro.build.version.release"""
        node = self.node(rec)
        full = "touch %s/heartbeat; docker exec -i %s /sdk/platform-tools/adb -s emulator-5554 %s" % (rec["dir"], self.ctr(rec), cmd)
        return subprocess.call(["ssh", "-o", "BatchMode=yes", "-tt" if tty else "-T", node.via, full])

    def run(self, rec, cmd, input=None, capture=True, text=True, check=True, timeout=None, tty=False, extra_ssh=None):
        """bash inside the instance container (where adb is), used by health/logs."""
        node = self.node(rec)
        full = "touch %s/heartbeat; docker exec -i -e ADB='/sdk/platform-tools/adb -s emulator-5554' %s bash -c %s" % (
            rec["dir"], self.ctr(rec), q("export PATH=/sdk/platform-tools:$PATH; " + cmd))
        if not capture:
            return subprocess.run(["ssh", "-o", "BatchMode=yes", "-T", node.via, full], input=input)
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-T", node.via, full], capture_output=True, text=text, input=input, timeout=timeout)
        if check and p.returncode != 0:
            raise LpError("android %s: %s" % (rec["id"], (p.stderr or p.stdout)[-800:]))
        return p

    def bootstrap_image(self, rec, img, log):
        pass

    def push(self, rec, local, remote):
        with open(local, "rb") as f:
            self.run(rec, "cat > /tmp/lp-up && /sdk/platform-tools/adb -s emulator-5554 push /tmp/lp-up %s >/dev/null && rm /tmp/lp-up" % q(remote),
                     input=f.read(), text=False)
        return 0

    def pull(self, rec, remote, local):
        p = self.run(rec, "/sdk/platform-tools/adb -s emulator-5554 pull %s /tmp/lp-dl >/dev/null && cat /tmp/lp-dl && rm /tmp/lp-dl" % q(remote),
                     text=False)
        if os.path.isdir(local):
            local = os.path.join(local, os.path.basename(remote))
        with open(local, "wb") as f:
            f.write(p.stdout)
        return 0

    def tunnel_adb(self, rec, local=None):
        node = self.node(rec)
        from ..cli import _free_port
        lp_ = local or _free_port(15555)
        print("adb on 127.0.0.1:%d -> %s (ssh tunnel through %s). In another shell: adb -P 5091 connect 127.0.0.1:%d   (Ctrl-C to stop)\n"
              "(-P 5091 = a private adb server, so a shared/forwarded adb server on 5037 is never used)"
              % (lp_, rec["id"], node.name, lp_))
        sys.stdout.flush()
        return subprocess.call(["ssh", "-N", "-o", "BatchMode=yes", "-L", "127.0.0.1:%d:127.0.0.1:%d" % (lp_, rec["adb_port"]), node.via])

    def tunnel_argv(self, rec, remote_port, local_port):
        raise LpError("android: use `lp machine tunnel %s adb`, then adb forward for device ports" % rec["id"])

    def status(self, rec):
        try:
            p = self.node(rec).sh("docker inspect -f '{{.State.Status}}' %s" % self.ctr(rec), check=False, timeout=30)
            return {"container": (p.stdout or p.stderr).strip()}
        except Exception as e:
            return {"error": str(e)[:120]}

    def destroy(self, rec, reason):
        if not rec.get("node"):
            return
        node = self.node(rec)
        node.sh("docker rm -f %s >/dev/null 2>&1; rm -rf %s/inst/%s; true" % (self.ctr(rec), ROOT, rec["id"]))

    def reap(self, recs):
        acts = []
        if not recs:
            return acts
        try:
            node = self.node()
            names = set(node.sh("docker ps -a --filter label=lp.machine --format '{{.Names}}'", check=False).stdout.split())
        except Exception:
            return acts
        for r in recs:
            if r.get("state") == "creating":
                continue
            if self.ctr(r) not in names:
                r.update({"state": "destroyed", "ended": util.now(), "end_reason": r.get("end_reason") or "removed by the node reaper (idle/deadline)"})
                store.save(r)
                store.log_event({"event": "gone", "id": r["id"], "provider": "android", "reason": r["end_reason"]})
                acts.append("%s is gone: %s" % (r["id"], r["end_reason"]))
            elif util.now() > (r.get("deadline") or 1e18) + 120:
                from .. import core
                core.down(r["id"], reason="past deadline", save_persist=False)
                acts.append("destroyed %s (deadline)" % r["id"])
        return acts
