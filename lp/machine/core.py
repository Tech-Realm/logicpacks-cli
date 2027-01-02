"""lp machine: orchestration shared by every provider (up, health, exec, copy, down, reap, persist)."""
import base64
import gzip
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import time

from .. import money, util
from ..util import LpError
from . import images, policy, providers, store
from .sshx import HB, wrap_tracked


def say(msg):
    sys.stderr.write("lp machine: %s\n" % msg)
    sys.stderr.flush()


# ------------------------------------------------------------------ provider choice
def choose_provider(img, gpu=None, requested="auto", on=None, allow_rent=False, why=None):
    """Bring your own compute first. Returns (provider, own host name or None).
    auto order: this computer (local) -> your own ssh machines (registration order) -> proxmox / sandbox
    (your own infra, when configured) -> a rented GPU (Vast) ONLY if the owner opted in (allow_rent, set at a
    terminal) AND the caller allows renting for this job (--allow-rent / the pack says rent: allowed)."""
    from . import hosts
    allowed = [providers.canon(p) for p in img.get("providers") or []]
    requested = providers.canon(requested)
    cfg = store.config()
    notes = why if why is not None else []

    def rent_ok():
        if not cfg.get("allow_rent"):
            notes.append("rented GPUs are off (owner opt-in: lp machine config allow_rent true, at a terminal)")
            return False
        if not allow_rent:
            notes.append("this job did not allow renting (--allow-rent)")
            return False
        return True

    if on:
        prov = "local" if on == "local" else "ssh"
        if prov not in allowed:
            raise LpError("image %s does not run on %s machines (runs on: %s)" % (img["name"], prov, ", ".join(allowed)))
        ok, w = hosts.fits(on, img, gpu)
        if not ok:
            raise LpError("%s cannot run %s: %s" % (on, img["name"], w))
        return prov, on
    if requested and requested != "auto":
        if requested not in allowed:
            raise LpError("image %s does not run on %s (runs on: %s)" % (img["name"], requested, ", ".join(allowed)))
        if requested == "vast" and not cfg.get("allow_rent"):
            raise LpError("rented GPUs are opt-in: the owner runs `lp machine config allow_rent true` at a terminal", code=3)
        if requested == "local":
            ok, w = hosts.fits("local", img, gpu)
            if not ok:
                raise LpError("this computer cannot run %s: %s" % (img["name"], w))
            return "local", "local"
        if requested == "ssh":
            for name in hosts.registry():
                ok, w = hosts.fits(name, img, gpu)
                if ok:
                    return "ssh", name
                notes.append("%s: %s" % (name, w))
            raise LpError("none of your own ssh machines can run %s: %s" % (img["name"], "; ".join(notes) or "none registered"))
        return requested, None
    if "android" in allowed and img["name"] == "android":
        return "android", None
    candidates = []
    if "local" in allowed:
        candidates.append("local")
    if "ssh" in allowed:
        candidates += list(hosts.registry())
    for name in candidates:
        ok, w = hosts.fits(name, img, gpu)
        if ok:
            return ("local" if name == "local" else "ssh"), name
        notes.append("%s: %s" % (name, w))
    if not images.needs_gpu(img, gpu):
        for name in ("proxmox", "sandbox"):
            if name in allowed:
                ok, w = providers.get(name).available()
                if ok:
                    return name, None
                notes.append("%s: %s" % (name, w))
    if "vast" in allowed and rent_ok():
        return "vast", None
    raise LpError("no own machine can run %s:\n  %s\nAdd one (lp machine add NAME --ssh user@host), check with lp machine doctor, "
                  "or opt in to renting a GPU." % (img["name"], "\n  ".join(notes)))


# ------------------------------------------------------------------ image push / setup / health
def tar_image(img):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        t.add(images.LIB, arcname="lib.sh")
        t.add(images.GUARD, arcname="lp-guard.sh")
        t.add(img["dir"], arcname="image")
    return buf.getvalue()


def push_image(prov, rec, img):
    data = tar_image(img)
    L = prov.lp_dir(rec)
    prov.run(rec, "mkdir -p {L}/bin && rm -rf {L}/image && tar -xz -C {L} && install -m 755 {L}/lp-guard.sh {L}/bin/lp-guard.sh"
             .format(L=L), input=data, text=False)
    addon = find_addon(img)
    if addon:
        with open(addon, "rb") as f:
            prov.run(rec, "mkdir -p %s/addons && cat > %s/addons/%s" % (L, L, os.path.basename(addon)), input=f.read(), text=False)


def find_addon(img):
    for cand in img.get("addon_candidates") or []:
        for d in (os.path.join(store.mdir(), "addons"), os.environ.get("LP_ADDONS_DIR") or ""):
            p = os.path.join(d, cand) if d else ""
            if p and os.path.isfile(p):
                return p
    return None


def run_setup(prov, rec, img, log=True):
    t = time.time()
    env = "LP_PROVIDER=%s " % prov.name
    p = prov.run(rec, env + "bash %s/image/%s" % (prov.lp_dir(rec), prov.setup_script(rec, img)), capture=not log, timeout=3600)
    if p.returncode != 0:
        raise LpError("setup of %s failed on %s (exit %d)%s" % (img["name"], rec["id"], p.returncode,
                                                               ("\n" + (p.stdout or "")[-1500:] + (p.stderr or "")[-1500:]) if not log else ""))
    rec.setdefault("timings", {})["setup_s"] = round(time.time() - t, 1)


def health(prov, rec, img):
    t = time.time()
    p = prov.run(rec, "LP_PROVIDER=%s bash %s/image/%s" % (prov.name, prov.lp_dir(rec), prov.health_script(rec, img)), capture=True,
                 timeout=int(img.get("health_timeout") or 600) + 60, check=False)
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    line = [l for l in out.splitlines() if "HEALTH OK" in l]
    fail = [l for l in out.splitlines() if "LP_FAIL" in l]
    ok = p.returncode == 0 and bool(line)
    res = {"ok": ok, "line": line[-1] if line else (fail[-1] if fail else out[-800:]), "seconds": round(time.time() - t, 1),
           "at": util.now(), "tail": "" if ok else out[-2500:]}
    rec["health"] = res
    store.save(rec)
    return res


# ------------------------------------------------------------------ persist (per-space profiles)
def persist_path(space, image):
    return os.path.join(store.mdir("persist", space), "%s.tgz" % image)


def persist_restore(prov, rec, img):
    sp = rec.get("space")
    if not sp or not img.get("persist"):
        return False
    p = persist_path(sp, img["name"])
    if not os.path.exists(p):
        return False
    with open(p, "rb") as f:
        prov.run(rec, "tar -xz -C / && (id agent >/dev/null 2>&1 && chown -R agent:agent /home/agent || true)", input=f.read(), text=False)
    say("restored %s profile for space %s" % (img["name"], sp))
    return True


def persist_save(prov, rec, img):
    sp = rec.get("space")
    if not sp or not img.get("persist"):
        return False
    paths = " ".join(shlex.quote(x.lstrip("/")) for x in img["persist"])
    p = prov.run(rec, "cd / && tar -cz --ignore-failed-read --exclude='*/Cache/*' --exclude='*/Code Cache/*' "
                      "--exclude='*/GPUCache/*' --exclude='Singleton*' %s 2>/dev/null" % paths, capture=True, text=False, check=False)
    if p.returncode == 0 and p.stdout:
        util.write_private(persist_path(sp, img["name"]), p.stdout)
        say("saved %s profile for space %s (%d KB)" % (img["name"], sp, len(p.stdout) // 1024))
        return True
    return False


# ------------------------------------------------------------------ up / down
def up(image, gpu=None, max_price=None, max_hours=None, provider="auto", space=None, label=None, spot=False,
       no_health=False, keep_on_fail=False, disk_gb=None, quiet=False, files=None, on=None, allow_rent=False, vast_image=None):
    """vast_image: an allowlisted base image (lp.gpu.IMAGES) that replaces the recipe's default on Vast.
    files: [(local_path, remote_path)] streamed to the machine before setup.sh (e.g. a user-supplied installer)"""
    img = images.get(image)
    if vast_image:
        from .. import gpu as _gpu
        if vast_image not in {v["image"] for v in _gpu.IMAGES.values()}:
            raise LpError("image %s is not on the GPU image allowlist" % vast_image)
        img["vast_image"] = vast_image
    pname, host_name = choose_provider(img, gpu, provider, on=on, allow_rent=allow_rent)
    prov = providers.get(pname)
    cfg = store.config()
    mp, mh = policy.limits(max_price, max_hours, cfg)
    if not prov.paid and max_hours is None:
        mh = float(cfg["max_hours"])
    mid = store.new_id(image)
    now = util.now()
    rec = {"id": mid, "image": image, "provider": pname, "state": "creating", "created": now, "space": space,
           "label": label or "lp-%s" % mid, "max_price": mp if prov.paid else 0, "max_hours": mh,
           "deadline": now + int(mh * 3600), "idle_minutes": cfg["idle_minutes"], "gpu_request": gpu, "spot": bool(spot),
           "disk_gb": disk_gb, "host_name": host_name}
    store.save(rec)
    say("%s: %s on %s%s (max %.1f h%s)" % (mid, image, pname, " " + host_name if host_name and pname == "ssh" else "", mh,
                                         ", max %s" % money.money(mp, "/h") if prov.paid else ", free"))
    try:
        prov.up(rec, img, {"gpu": gpu, "max_price": mp, "max_hours": mh, "spot": spot, "disk_gb": disk_gb})
        rec["state"] = "provisioned"
        store.save(rec)
        for lf, rf in files or []:
            say("%s: uploading %s (%.1f MB)" % (mid, os.path.basename(lf), os.path.getsize(lf) / 1e6))
            push_file(prov, rec, lf, rf)
        if not rec.get("baked"):
            say("%s: installing %s (setup.sh)" % (mid, image))
            prov.bootstrap_image(rec, img, log=not quiet)
        persist_restore(prov, rec, img)
        if not no_health:
            say("%s: health check" % mid)
            h = health(prov, rec, img)
            say("%s: %s" % (mid, h["line"]))
            if not h["ok"]:
                rec["state"] = "unhealthy"
                store.save(rec)
                if not keep_on_fail:
                    down(mid, reason="health check failed")
                raise LpError("health check failed for %s: %s" % (mid, h["line"]))
        rec["state"] = "running"
        rec["ready_at"] = util.now()
        rec.setdefault("timings", {})["ready_s"] = rec["ready_at"] - now
        store.save(rec)
        return rec
    except BaseException as e:
        r2 = store.load(mid)
        if r2.get("state") not in ("destroyed", "unhealthy") and not keep_on_fail:
            say("%s: failed (%s); destroying" % (mid, str(e).splitlines()[0][:200] if str(e) else type(e).__name__))
            try:
                down(mid, reason="up failed: %s" % (str(e)[:200] or type(e).__name__))
            except Exception as e2:
                say("destroy after failure also failed: %s (lp machine down %s)" % (e2, mid))
        raise


def down(mid, reason="lp machine down", save_persist=True):
    rec = store.load(mid)
    if rec.get("state") == "destroyed":
        return rec
    prov = providers.get(rec["provider"])
    if save_persist and rec.get("state") == "running":
        try:
            persist_save(prov, rec, images.get(rec["image"]))
        except Exception as e:
            say("profile not saved: %s" % e)
    if rec.get("desktop"):
        try:
            from . import desktop
            desktop.off(rec["id"], quiet=True)
        except Exception as e:
            say("desktop cleanup failed (lp machine desktop %s off): %s" % (rec["id"], e))
    prov.destroy(rec, reason)
    rec = store.load(rec["id"])
    rec["state"] = "destroyed"
    rec["ended"] = rec.get("ended") or util.now()
    rec["end_reason"] = reason
    store.save(rec)
    store.log_event({"event": "destroy", "id": rec["id"], "provider": rec["provider"], "provider_id": rec.get("provider_id"),
                     "reason": reason, "dph": rec.get("dph"), "cost_usd": round(store.cost_of(rec), 4)})
    return rec


# ------------------------------------------------------------------ exec / copy / logs
def exec_(mid, cmd, keys=None, detach=False, cwd=None, tty=False):
    rec = live(mid)
    prov = providers.get(rec["provider"])
    if rec["provider"] == "android":
        return prov.adb(rec, cmd, tty=tty)
    env = {}
    extra = []
    close = None
    if keys:
        from .sshx import key_session, install_ca
        if rec["provider"] not in ("vast", "proxmox"):
            raise LpError("--keys needs an ssh machine (vast/proxmox); sandbox/android machines get keys via lp run on the host")
        env, extra, ca_pem, close = key_session(keys)
        install_ca(rec["conn"], ca_pem)
    try:
        if detach:
            n = "%d" % time.time()
            exports = "".join("export %s=%s; " % (k, shlex.quote(v)) for k, v in env.items())
            inner = "%s%sbash -lc %s" % (exports, ("cd %s && " % shlex.quote(cwd)) if cwd else "", shlex.quote(cmd))
            script = ("mkdir -p /var/log/lp/jobs; nohup setsid bash -c %s > /var/log/lp/jobs/%s.log 2>&1 < /dev/null & "
                      "echo $! > /run/lp/jobs/%s.pid; echo job %s pid $!" % (shlex.quote(inner + "; echo \"[lp exit $?]\""), n, n, n))
            p = prov.run(rec, script, capture=True)
            print((p.stdout or "").strip())
            return 0
        p = prov.run(rec, wrap_tracked(cmd, env, cwd), capture=False, tty=tty, extra_ssh=extra)
        return p.returncode
    finally:
        if close:
            close()


def jobs(mid):
    rec = live(mid)
    prov = providers.get(rec["provider"])
    p = prov.run(rec, "for f in /var/log/lp/jobs/*.log; do [ -e \"$f\" ] || continue; n=$(basename $f .log); "
                      "if [ -f /run/lp/jobs/$n.pid ] && kill -0 $(cat /run/lp/jobs/$n.pid) 2>/dev/null; then s=running; "
                      "else s=\"$(grep -o '\\[lp exit [0-9]*\\]' $f | tail -1)\"; fi; echo \"$n $s\"; done", capture=True)
    return (p.stdout or "").strip()


def wait_job(mid, job, timeout=None):
    rec = live(mid)
    prov = providers.get(rec["provider"])
    t0 = time.time()
    while True:
        p = prov.run(rec, "f=/var/log/lp/jobs/%s.log; [ -f $f ] || { echo nojob; exit; }; "
                          "if [ -f /run/lp/jobs/%s.pid ] && kill -0 $(cat /run/lp/jobs/%s.pid) 2>/dev/null; then echo running; "
                          "else grep -o '\\[lp exit [0-9]*\\]' $f | tail -1; fi" % (job, job, job), capture=True, check=False)
        s = (p.stdout or "").strip()
        if s == "nojob":
            raise LpError("no job %s on %s (lp machine jobs %s)" % (job, mid, mid))
        if s and s != "running":
            code = int(s.split()[-1].rstrip("]"))
            return code
        if timeout and time.time() - t0 > timeout:
            raise LpError("job %s still running after %ss" % (job, timeout))
        time.sleep(20)


def logs(mid, job=None, n=200, follow=False):
    rec = live(mid) if follow else store.load(mid)
    prov = providers.get(rec["provider"])
    if job:
        f = "/var/log/lp/jobs/%s.log" % job
    else:
        f = "/var/log/lp-setup.log /run/lp/guard.log"
    cmd = ("tail -n %d %s %s" % (n, "-F" if follow else "", f))
    p = prov.run(rec, cmd, capture=False, check=False)
    return p.returncode


def _split(spec):
    """'<id>:/path' -> (id, path); local -> (None, path)."""
    if ":" in spec and not os.path.exists(spec) and not spec.startswith("/") and not spec.startswith("."):
        a, b = spec.split(":", 1)
        return a, b
    return None, spec


def push_file(prov, rec, local, remote):
    """stream one (possibly multi-GB) file to the machine over ssh without loading it into memory"""
    if not rec.get("conn"):
        return cp(local, "%s:%s" % (rec["id"], remote))
    from . import sshx
    argv = ["ssh", "-T"] + sshx.target(rec["conn"]) + [
        "mkdir -p %s && cat > %s.part && mv %s.part %s" % tuple(shlex.quote(x) for x in (os.path.dirname(remote), remote, remote, remote))]
    with open(local, "rb") as f:
        p = subprocess.run(argv, stdin=f, capture_output=True)
    if p.returncode != 0:
        raise sshx.failed("upload of %s" % local, p.returncode, p.stderr)
    store.save(dict(store.load(rec["id"]), last_heartbeat=util.now()))


def setup(target, zip_path=None, **up_kw):
    """`lp machine setup <image|id> --zip FILE`: install an image that needs a user-supplied installer (DaVinci Resolve free).
    On an image name it starts a new machine with the file uploaded before setup; on a live machine id it uploads the file
    and re-runs setup + health there."""
    files = []
    if zip_path:
        zip_path = os.path.abspath(os.path.expanduser(zip_path))
        name = os.path.basename(zip_path)
        if not os.path.isfile(zip_path):
            raise LpError("no such file: %s" % zip_path)
        if not (name.startswith("DaVinci_Resolve_") and name.endswith("_Linux.zip")) or "Studio" in name:
            raise LpError("expected the free DaVinci_Resolve_<version>_Linux.zip from blackmagicdesign.com, got %s" % name)
        files.append((zip_path, "/work/resolve/" + name))
    if target in images.names():  # an image name always means a new machine (ids are <image>-<hex>, never bare)
        return up(target, files=files, **up_kw)
    try:
        rec = store.load(target)
    except LpError:
        rec = None
    if rec is None or rec.get("state") == "destroyed":
        raise LpError("%s is neither a live machine nor an image (lp machine images)" % target)
    rec = live(target)
    prov = providers.get(rec["provider"])
    img = images.get(rec["image"])
    for lf, rf in files:
        say("%s: uploading %s (%.1f MB)" % (rec["id"], os.path.basename(lf), os.path.getsize(lf) / 1e6))
        push_file(prov, rec, lf, rf)
    push_image(prov, rec, img)
    say("%s: setup.sh" % rec["id"])
    run_setup(prov, rec, img, log=not up_kw.get("quiet"))
    h = health(prov, rec, img)
    say("%s: %s" % (rec["id"], h["line"]))
    rec = store.load(rec["id"])
    rec["state"] = "running" if h["ok"] else "unhealthy"
    store.save(rec)
    if not h["ok"]:
        raise LpError("health check failed for %s: %s" % (rec["id"], h["line"]))
    return rec


def sync(mid, remote, local, every=0, until_job=None, out=None):
    """pull a folder home (checkpoints): rsync over ssh when the machine has a direct ssh connection, else a tar copy.
    every>0 repeats until the machine is gone, the job ends (until_job) or Ctrl-C. Each round is an lp heartbeat."""
    import shutil as _sh
    out = out or say
    rounds = 0
    while True:
        rec = live(mid)
        prov = providers.get(rec["provider"])
        os.makedirs(local, exist_ok=True)
        t = time.time()
        conn = rec.get("conn")
        if conn and _sh.which("rsync") and prov.run(rec, "command -v rsync", check=False).returncode == 0:
            from . import sshx
            ssh = " ".join(shlex.quote(x) for x in ["ssh"] + sshx.target(conn)[:-1])
            dest = sshx.target(conn)[-1]
            p = subprocess.run(["rsync", "-az", "--partial", "-e", ssh, "%s:%s/" % (dest, remote.rstrip("/")), local.rstrip("/") + "/"],
                               capture_output=True, text=True)
            if p.returncode not in (0, 24):
                if p.returncode in (12, 30, 255):   # the stream ended early, a timeout, ssh lost the machine; --partial keeps what arrived
                    raise LpError("rsync: %s\n%s" % (util.CUT, p.stderr.strip()[-400:]))
                raise LpError("rsync failed: %s" % p.stderr[-400:])
            how = "rsync"
        else:
            tmp = local.rstrip("/") + ".lp-sync-tmp"
            _sh.rmtree(tmp, ignore_errors=True)
            cp("%s:%s" % (rec["id"], remote.rstrip("/")), tmp)
            inner = os.path.join(tmp, os.path.basename(remote.rstrip("/")))
            src = inner if os.path.isdir(inner) else tmp
            for name in os.listdir(src):
                d = os.path.join(local, name)
                if os.path.isdir(d):
                    _sh.rmtree(d)
                _sh.move(os.path.join(src, name), d)
            _sh.rmtree(tmp, ignore_errors=True)
            how = "tar"
        rounds += 1
        size = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(local) for f in fs)
        out("sync %d (%s): %s:%s -> %s (%.1f MB, %.1fs)" % (rounds, how, mid, remote, local, size / 1e6, time.time() - t))
        if not every:
            return 0
        if until_job:
            st = prov.run(rec, "f=/run/lp/jobs/%s.pid; [ -f $f ] && kill -0 $(cat $f) 2>/dev/null && echo running || echo done"
                          % until_job, check=False).stdout.strip()
            if st != "running":
                out("job %s finished; last sync done" % until_job)
                return 0
        time.sleep(every)


def cp(src, dst):
    sm, sp = _split(src)
    dm, dp = _split(dst)
    if bool(sm) == bool(dm):
        raise LpError("cp: exactly one side must be <id>:/path")
    if dm:  # upload
        rec = live(dm)
        prov = providers.get(rec["provider"])
        if rec["provider"] == "android":
            return prov.push(rec, sp, dp)
        base = os.path.basename(os.path.abspath(sp).rstrip("/"))
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            t.add(sp, arcname=base)
        # dst ending in / (or an existing dir) -> put inside; else rename to dst
        script = ("d=%s; if [ \"${d%%/}\" != \"$d\" ] || [ -d \"$d\" ]; then mkdir -p \"$d\"; tar -xz -C \"$d\"; "
                  "else mkdir -p \"$(dirname \"$d\")\"; t=$(mktemp -d); tar -xz -C $t; mv $t/%s \"$d\"; rm -rf $t; fi"
                  % (shlex.quote(dp), shlex.quote(base)))
        prov.run(rec, script, input=buf.getvalue(), text=False)
        return 0
    rec = live(sm)
    prov = providers.get(rec["provider"])
    if rec["provider"] == "android":
        return prov.pull(rec, sp, dp)
    p = prov.run(rec, "cd %s && tar -cz %s" % (shlex.quote(os.path.dirname(sp.rstrip("/")) or "/"),
                                               shlex.quote(os.path.basename(sp.rstrip("/")))), capture=True, text=False)
    t = tarfile.open(fileobj=io.BytesIO(p.stdout), mode="r:gz")
    members = t.getmembers()
    for m in members:
        if m.name.startswith("/") or ".." in m.name.split("/"):
            raise LpError("refusing unsafe path in archive: %s" % m.name)
    if os.path.isdir(dp) or dp.endswith("/"):
        os.makedirs(dp, exist_ok=True)
        t.extractall(dp)
    else:
        tmp = dp + ".lpdl"
        os.makedirs(tmp, exist_ok=True)
        t.extractall(tmp)
        src_name = os.path.join(tmp, os.path.basename(sp.rstrip("/")))
        if os.path.exists(dp) and os.path.isdir(dp):
            raise LpError("%s exists" % dp)
        os.replace(src_name, dp)
        os.rmdir(tmp)
    return 0


def live(mid):
    rec = store.load(mid)
    if rec.get("state") in ("destroyed",):
        raise LpError("%s is destroyed (%s)" % (rec["id"], rec.get("end_reason")))
    if rec.get("state") == "creating":
        raise LpError("%s is still being created" % rec["id"])
    rec["last_heartbeat"] = util.now()
    store.save(rec)
    return rec


# ------------------------------------------------------------------ reaper
_BRIDGED = ("runpod", "lambda", "tensordock", "modal")


def reap(verbose=False, orphan_every=0):
    """Destroy what must not keep running: past deadline, self-ended, orphaned paid instances. Cheap; runs on every
    lp machine call and from the reaper timer (lp machine reaper install). orphan_every: seconds between sweeps for
    orphans when this computer has no live Vast record (the command path passes 600; the timer sweeps every time)."""
    actions = []
    recs = store.live_records()
    by = {}
    for r in recs:
        by.setdefault(r["provider"], []).append(r)
    names = set(by) | {"vast"}  # always sweep Vast for boxes this ledger rented and lost, or past their own deadline
    for name in names:
        if name in _BRIDGED:     # RunPod, Lambda, TensorDock, Modal rented by lpc gpu (lp/gpuprov/bridge.py): deadline stop
            try:
                from ..gpuprov import bridge
                actions += bridge.reap(by.get(name, []), check_gone=not orphan_every)
            except Exception as e:
                if verbose:
                    say("reap %s: %s" % (name, e))
            continue
        try:
            prov = providers.get(name)
            if name == "vast" and not by.get("vast"):
                if not _vast_configured():
                    continue
                if orphan_every:   # nothing of ours is running there: the orphan sweep (keyd + a Vast call) at most this often
                    stamp = os.path.join(store.mdir(), "orphan-sweep.stamp")
                    try:
                        if time.time() - os.path.getmtime(stamp) < orphan_every:
                            continue
                    except OSError:
                        pass
                    try:
                        open(stamp, "w").close()
                    except OSError:
                        pass
            actions += prov.reap(by.get(name, []))
        except Exception as e:
            if verbose:
                say("reap %s: %s" % (name, e))
    for a in actions:
        say("reaper: %s" % a)
    return actions


def _vast_configured():
    if os.environ.get("VAST_API_KEY"):
        return True
    try:
        from .. import vault
        return "VAST_API_KEY" in vault.Vault().meta()
    except Exception:
        return False
