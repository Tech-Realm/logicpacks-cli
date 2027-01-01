"""Vast.ai GPU machines: search offers, rent (on-demand by default, spot with --spot), attach, guard, destroy.

Spend safety lives in three places so no single failure leaves a box billing:
  1. before renting: policy.check_rent (per-machine $/h, max hours, daily cap, credit floor)
  2. on the box: lp-guard (started by the onstart script before anything else) destroys the instance through
     Vast's per-instance CONTAINER_API_KEY when idle or past the deadline; the account key is never on the box
  3. on this computer: the reaper (every lp machine call + a 5-minute timer) destroys its own past-deadline and
     orphaned instances and records boxes that ended themselves

Several computers, workspaces and people can share one Vast account, so "not in my ledger" never means "abandoned".
The label says who rented a box and until when (lpbox-<machine>.o<owner>.d<deadline>). A box is destroyed only by
the ledger that rented it, or by anyone once its own recorded deadline has passed. Everything else is left alone.
"""
import base64
import gzip
import json
import re
import time

from ... import util
from ...util import LpError
from .. import images, policy, sshx, store
from ..vastapi import VastError, Vast, normalize_gpu
from . import Provider

LABEL_PREFIX = "lpbox-"     # not "lp-": lp <= 1.0.27 destroys every lp-* box its own ledger does not know
LABEL_RE = re.compile(r"^lpbox-(.+)\.o([0-9a-f]{12})\.d(\d{9,11})$")
LEGACY_PREFIX = "lp-"
ORPHAN_AGE = 600            # ours but without a live record: may still be between create and save
DEADLINE_GRACE = 600        # the on-box guard goes first; after this anyone on the account may clean up


def make_label(rec):
    return "%s%s.o%s.d%d" % (LABEL_PREFIX, rec["id"], store.owner_id(), int(rec["deadline"]))


def parse_label(label):
    """(machine id, owner, deadline); owner and deadline are None for a label from lp <= 1.0.27; None = not an lp box"""
    m = LABEL_RE.match(label or "")
    if m:
        return m.group(1), m.group(2), int(m.group(3))
    if (label or "").startswith(LEGACY_PREFIX):
        return label[len(LEGACY_PREFIX):], None, None
    return None


def onstart_script(rec, idle_sec, guard_env=None):
    """guard_env: more NAME=value lines for /etc/lp-guard.env (lpc gpu: LP_TTY_ACTIVE=1); names and values are [A-Za-z0-9_]"""
    with open(images.GUARD, "rb") as f:
        g = base64.b64encode(gzip.compress(f.read(), 9)).decode()
    extra = ""
    for k, v in sorted((guard_env or {}).items()):
        if not re.match(r"^LP_[A-Z0-9_]+$", k) or not re.match(r"^[A-Za-z0-9_.-]*$", str(v)):
            raise LpError("bad guard setting %s" % k)
        extra += "%s=%s\\n" % (k, v)
    return (("mkdir -p /opt/lp/bin /run/lp && echo 'rented by lp (vast); lp-guard may end this box' > /etc/lp-machine && echo %s | base64 -d | gunzip > /opt/lp/bin/lp-guard.sh && chmod +x /opt/lp/bin/lp-guard.sh\n"
            "printf 'LP_PROVIDER=vast\\nLP_IDLE_SEC=%d\\nLP_DEADLINE=%d\\nLP_MACHINE_ID=%s\\n%s' > /etc/lp-guard.env\n"
            "env | grep -E '^(CONTAINER_API_KEY|CONTAINER_ID)=' | sed 's/^/export /' > /run/lp/vast.env; chmod 600 /run/lp/vast.env\n"
            "pgrep -f lp-guard.sh >/dev/null || (nohup setsid /opt/lp/bin/lp-guard.sh >/dev/null 2>&1 &)\n"
            "command -v curl >/dev/null || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates) >/dev/null 2>&1 &\n"
            ) % (g, idle_sec, rec["deadline"], rec["id"], extra))


class VastProvider(Provider):
    name = "vast"
    paid = True

    def __init__(self, api=None):
        self._api = api

    @property
    def api(self):
        if self._api is None:
            self._api = Vast()
        return self._api

    def available(self):
        return True, ""

    # ------------------------------------------------------------------ up
    def pick_offer(self, img, opts, cfg, skip=()):
        vc = cfg["vast"]
        gpu = opts.get("gpu") or ("any" if img.get("gpu") == "required" else "any")
        disk = opts.get("disk_gb") or img.get("vast_disk_gb") or vc["disk_gb"]
        offers = self.api.search(gpu=gpu, max_price=opts["max_price"] if not opts.get("spot") else None,
                                 on_demand=not opts.get("spot"), min_reliability=vc["min_reliability"],
                                 min_inet_down=vc["min_inet_down"], verified=vc["verified"], disk_gb=disk,
                                 min_cuda=img.get("vast_min_cuda"), min_gpu_ram_gb=img.get("vast_min_gpu_ram_gb"),
                                 exclude_countries=vc["exclude_countries"])
        if opts.get("spot"):
            offers = [o for o in offers if float(o.get("min_bid") or 99) * 1.15 <= opts["max_price"]]
        offers = [o for o in offers if o["id"] not in skip]
        if not offers:
            cheapest = self.api.search(gpu=gpu, on_demand=True, disk_gb=disk, min_cuda=img.get("vast_min_cuda"),
                                       min_gpu_ram_gb=img.get("vast_min_gpu_ram_gb"), limit=3,
                                       exclude_countries=vc["exclude_countries"])
            hint = ", ".join("%s $%.3f/h" % (o["gpu_name"], o["dph_total"]) for o in cheapest) or "none"
            raise LpError("no Vast offer for gpu=%s under $%.2f/h (cheapest matching: %s)" % (gpu, opts["max_price"], hint))
        o = offers[0]
        if opts.get("spot"):
            bid = round(min(opts["max_price"], float(o["min_bid"]) * 1.15), 4)
            storage = max(0.0, float(o["dph_total"]) - float(o.get("dph_base") or o["dph_total"]))
            return o, bid, bid + storage, disk
        return o, None, float(o["dph_total"]), disk

    def up(self, rec, img, opts):
        cfg = store.config()
        credit = self.api.credit()
        idle = int(cfg["idle_minutes"]) * 60
        env = {"NVIDIA_DRIVER_CAPABILITIES": "all", "LP_MACHINE_ID": rec["id"]}
        for k, v in (img.get("env") or {}).items():
            env[k] = str(v)
        for p in img.get("ports") or []:
            env["-p %d:%d" % (int(p), int(p))] = "1"
        taken = set()
        while True:
            offer, bid, dph, disk = self.pick_offer(img, opts, cfg, skip=taken)
            decision = policy.check_rent(dph, opts["max_price"], opts["max_hours"], credit=credit, cfg=cfg)
            rec.update({"gpu": offer["gpu_name"], "dph": round(dph, 4), "offer_id": offer["id"], "label": make_label(rec),
                        "geo": offer.get("geolocation"), "bid": bid, "credit_at_rent": round(credit, 2), "disk_gb": disk})
            try:
                iid = self.api.create(offer["id"], img.get("vast_image") or "nvidia/cuda:12.4.1-base-ubuntu22.04", disk,
                                      rec["label"], onstart_script(rec, idle), env=env, bid=bid)
                break
            except VastError as e:
                # the offer was rented by someone else between search and create: nothing was rented, try the next one
                if "no_such_ask" not in str(e) or len(taken) >= 4:
                    raise
                taken.add(offer["id"])
                sys_say("%s: offer %s was just taken, trying the next one" % (rec["id"], offer["id"]))
        rec["provider_id"] = iid
        rec["billing_start"] = util.now()
        store.save(rec)
        store.log_event({"event": "rent", "id": rec["id"], "provider": "vast", "provider_id": iid, "gpu": rec["gpu"],
                         "dph": rec["dph"], "spot": bool(bid), "max_hours": opts["max_hours"], "deadline": rec["deadline"],
                         "geo": rec.get("geo"), "decision": decision, "image": rec["image"]})
        _, pub = sshx.keypair()
        try:
            self.api.attach_ssh(iid, pub)
        except LpError:
            pass  # retried after the box is up
        self._wait_running(rec, timeout=1200)
        sshx_ok = False
        for _ in range(40):
            if sshx.ok(rec["conn"]):
                sshx_ok = True
                break
            try:
                self.api.attach_ssh(iid, pub)
            except LpError:
                pass
            time.sleep(8)
        if not sshx_ok:
            raise LpError("Vast instance %s is running but ssh never answered" % iid)
        # the guard must be alive before anything else happens on the box
        g = sshx.run(rec["conn"], "pgrep -f lp-guard.sh >/dev/null && echo guard-ok || echo guard-missing", check=False)
        if "guard-ok" not in (g.stdout or ""):
            raise LpError("lp-guard is not running on Vast instance %s; destroying" % iid)

    def _wait_running(self, rec, timeout):
        iid = rec["provider_id"]
        t0 = time.time()
        last = None
        while time.time() - t0 < timeout:
            try:
                i = self.api.instance(iid)
            except LpError:
                i = None
            if not i:  # the per-instance endpoint sometimes returns broken JSON; the list endpoint is the fallback
                try:
                    i = {int(x["id"]): x for x in self.api.instances()}.get(int(iid))
                    if i is None and time.time() - t0 > 90:
                        raise LpError("Vast instance %s disappeared while starting (destroyed by Vast or its guard)" % iid)
                except VastError:
                    i = None
            if i:
                st = i.get("actual_status")
                if st != last:
                    sys_say("%s: vast instance %s %s %s" % (rec["id"], iid, st or "pending", (i.get("status_msg") or "")[:120]))
                    last = st
                ports = i.get("ports") or {}
                p22 = ports.get("22/tcp")
                if st == "running" and (p22 or i.get("ssh_host")):
                    if p22 and i.get("public_ipaddr"):
                        rec["conn"] = {"host": i["public_ipaddr"].strip(), "port": int(p22[0]["HostPort"]), "user": "root"}
                    else:
                        rec["conn"] = {"host": i["ssh_host"], "port": int(i["ssh_port"]), "user": "root"}
                    rec["ports"] = {k: v[0]["HostPort"] for k, v in ports.items() if v}
                    rec["public_ip"] = (i.get("public_ipaddr") or "").strip()
                    store.save(rec)
                    return i
                if st in ("exited", "offline") and time.time() - t0 > 120:
                    raise LpError("Vast instance %s went %s: %s" % (iid, st, i.get("status_msg")))
            time.sleep(10)
        raise LpError("Vast instance %s not running after %ds" % (iid, timeout))

    # ------------------------------------------------------------------ run / ssh
    def run(self, rec, cmd, input=None, capture=True, text=True, check=True, timeout=None, tty=False, extra_ssh=None):
        return sshx.run(rec["conn"], cmd, input=input, capture=capture, text=text, check=check, timeout=timeout, tty=tty,
                        extra=extra_ssh)

    def ssh_argv(self, rec):
        return ["ssh", "-t"] + sshx.target(rec["conn"]) + [sshx.HB + "; exec bash -l"]

    def tunnel_argv(self, rec, remote_port, local_port):
        return ["ssh", "-N", "-L", "127.0.0.1:%d:127.0.0.1:%d" % (local_port, remote_port)] + sshx.target(rec["conn"])

    # ------------------------------------------------------------------ status / destroy / reap
    def status(self, rec):
        try:
            i = self.api.instance(rec["provider_id"])
        except LpError as e:
            return {"error": str(e)[:200]}
        if not i:
            return {"vast": "gone"}
        return {"vast": i.get("actual_status"), "gpu_util": i.get("gpu_util"), "dph_total": i.get("dph_total"),
                "status_msg": (i.get("status_msg") or "")[:120]}

    def destroy(self, rec, reason):
        iid = rec.get("provider_id")
        if not iid:
            return
        try:
            self.api.destroy(iid)
        except LpError as e:
            if "404" not in str(e) and "no_such" not in str(e).lower():
                raise
        for _ in range(12):
            if self.api.gone(iid):
                return
            time.sleep(5)
        raise LpError("Vast instance %s still listed after destroy; retry lp machine down %s" % (iid, rec["id"]))

    def reap(self, recs):
        acts = []
        now = util.now()
        try:
            listed = {int(i["id"]): i for i in self.api.instances()}
        except LpError as e:
            return ["vast list failed: %s" % str(e)[:120]]
        known = set()
        for r in recs:
            iid = r.get("provider_id")
            if not iid:
                if now - r.get("created", now) > 1800 and r.get("state") == "creating":
                    r.update({"state": "destroyed", "ended": now, "end_reason": "never created"})
                    store.save(r)
                continue
            known.add(int(iid))
            i = listed.get(int(iid))
            if i is None:
                r.update({"state": "destroyed", "ended": min(now, r.get("deadline") or now), "end_reason": r.get("end_reason") or
                          "ended on the box (lp-guard: idle or deadline) or by Vast"})
                store.save(r)
                store.log_event({"event": "gone", "id": r["id"], "provider": "vast", "provider_id": iid, "dph": r.get("dph"),
                                 "cost_usd": round(store.cost_of(r), 4), "reason": r["end_reason"]})
                acts.append("%s (vast %s) is gone: %s" % (r["id"], iid, r["end_reason"]))
                continue
            why = None
            if r.get("deadline") and now > r["deadline"] + 120:
                why = "past deadline (max %.1f h)" % float(r.get("max_hours") or 0)
            elif i.get("actual_status") in ("exited", "stopped") and r.get("state") == "running":
                why = "stopped on the box (lp-guard fallback)"
            else:
                idle_s = int(r.get("idle_minutes") or 15) * 60
                hb = r.get("last_heartbeat") or r.get("ready_at") or r.get("created")
                if r.get("state") == "running" and hb and now - hb > idle_s + 900 and not (i.get("gpu_util") or 0) > 3:
                    why = "reaper: no lp heartbeat for %d min and GPU idle" % ((now - hb) // 60)
            if why:
                from .. import core
                try:
                    core.down(r["id"], reason=why, save_persist=False)
                    acts.append("destroyed %s (vast %s): %s" % (r["id"], iid, why))
                except LpError as e:
                    acts.append("FAILED to destroy %s: %s" % (r["id"], e))
        # boxes with an lp label and no live record here
        by_id = {r["id"]: r for r in store.all_records()}
        for iid, i in listed.items():
            lab = i.get("label") or ""
            parsed = parse_label(lab)
            if iid in known or not parsed:
                continue
            mid, owner, deadline = parsed
            rec = by_id.get(mid)
            # a record of this name counts only when it is this very box, or never learned its box (crash after create)
            ours = owner == store.owner_id() if owner else \
                bool(rec and rec.get("provider") == "vast" and rec.get("provider_id") in (None, "", iid, str(iid)))
            ended = bool(rec and rec.get("state") == "destroyed")
            age = now - int(i.get("start_date") or now)
            if ours and (ended or age > ORPHAN_AGE):
                why = "rented here, no live record"
            elif deadline and now > deadline + DEADLINE_GRACE:
                why = "past its own deadline"
            else:
                continue
            try:
                self.api.destroy(iid)
                store.log_event({"event": "orphan-destroy", "provider": "vast", "provider_id": iid, "label": lab,
                                 "dph": i.get("dph_total"), "reason": why})
                acts.append("destroyed orphan vast %s (%s): %s" % (iid, lab, why))
            except LpError as e:
                acts.append("FAILED orphan destroy %s: %s" % (iid, e))
        return acts


def sys_say(m):
    import sys
    sys.stderr.write("lp machine: %s\n" % m)
    sys.stderr.flush()
