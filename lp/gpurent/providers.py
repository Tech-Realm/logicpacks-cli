"""GPU rental providers behind one interface.

    p.ready()                     -> (True, "") or (False, why/how to fix)
    p.offers(gpu, disk_gb, limit) -> [Offer], cheapest first (dph = $/h all-in)
    p.rent(rec, offer, pub, opts) -> asks the provider for the box; sets rec["provider_id"] (rec is already saved)
    p.poll(rec)                   -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)         -> checks on the box once ssh answers (Vast: lp-guard must be alive)
    p.stop(rec)                   -> returns only once the provider no longer lists the box (raises otherwise)
    p.gone(rec)                   -> True when the provider no longer has it
    p.adopt()                     -> notes; puts boxes this computer rented but lost track of (a crash) back into the records

Vast: the user's own key (vault VAST_API_KEY, through keyd: the value never reaches this process).
pool: LogicPacks credits; lights up by itself when the LogicPacks API answers and the user is signed in.
runpod: the slot is here; renting there comes next.
"""
import re
import sys
import time

from .. import util
from ..util import LpError
from ..machine import policy, store
from . import records


class OfferTaken(LpError):
    """someone else rented that offer between the search and the rent: nothing was rented, try the next one"""


class Offer(dict):
    pass


class RentalProvider:
    name = "?"
    title = "?"

    def ready(self):
        return False, "not configured"

    def offers(self, gpu, disk_gb=30, limit=5):
        raise NotImplementedError

    def rent(self, rec, offer, pub, opts):
        raise NotImplementedError

    def poll(self, rec):
        raise NotImplementedError

    def after_ssh(self, rec, run):
        pass

    def stop(self, rec):
        raise NotImplementedError

    def gone(self, rec):
        raise NotImplementedError

    def adopt(self):
        return []


# ------------------------------------------------------------------ Vast (own key)
VAST_IMAGES = {
    "pytorch": "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime",
    "cuda": "nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04",
    "base": "nvidia/cuda:12.4.1-base-ubuntu22.04",
}

MIN_CUDA = 12.4     # the images are CUDA 12.4 builds: a host whose driver tops out below that cannot start them

GUARD_CHECK = ("for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null | grep -q '[l]p-guard.sh' && { echo guard-ok; exit 0; }; "
               "done; echo guard-missing")


def vast_key_present():
    import os
    if os.environ.get("VAST_API_KEY"):
        return True
    try:
        from .. import vault
        return "VAST_API_KEY" in vault.Vault().meta()
    except Exception:
        return False


class VastRental(RentalProvider):
    name = "vast"
    title = "Vast.ai (your key)"

    def __init__(self, api=None):
        self._api = api

    @property
    def api(self):
        if self._api is None:
            from ..machine.vastapi import Vast
            self._api = Vast()
        return self._api

    def ready(self):
        if self._api is not None or vast_key_present():
            return True, ""
        return False, "no Vast key yet: lpc connect vast   (stored in your local vault, never printed)"

    def offers(self, gpu, disk_gb=30, limit=5):
        vc = store.config()["vast"]
        found = self.api.search(gpu=gpu or "any", on_demand=True, min_reliability=vc["min_reliability"],
                                min_inet_down=vc["min_inet_down"], verified=vc["verified"], disk_gb=disk_gb,
                                exclude_countries=vc["exclude_countries"], min_cuda=MIN_CUDA, limit=limit)
        return [Offer(provider=self.name, id=o["id"], gpu=o.get("gpu_name"), dph=round(float(o.get("dph_total") or 0), 4),
                      where=(o.get("geolocation") or "").strip(), reliability=o.get("reliability2"),
                      vram_gb=round(float(o.get("gpu_ram") or 0) / 1000), disk_gb=disk_gb) for o in found]

    def rent(self, rec, offer, pub, opts):
        from ..machine.providers.vast import make_label, onstart_script
        from ..machine.vastapi import VastError
        credit = self.api.credit()
        decision = policy.check_rent(offer["dph"], opts["max_price"], opts["hours"], credit=credit)
        idle_sec = int(opts.get("idle_minutes") or 0) * 60
        rec.update({"gpu": offer["gpu"], "dph": offer["dph"], "offer_id": offer["id"], "geo": offer.get("where"),
                    "credit_at_rent": round(credit, 2), "disk_gb": offer.get("disk_gb")})
        rec["label"] = make_label(rec)
        records.save(rec)
        image = VAST_IMAGES.get(opts.get("image") or "pytorch", opts.get("image"))
        env = {"NVIDIA_DRIVER_CAPABILITIES": "all", "LP_MACHINE_ID": rec["id"]}
        try:
            iid = self.api.create(offer["id"], image, offer.get("disk_gb") or 30, rec["label"],
                                  onstart_script(rec, idle_sec, {"LP_TTY_ACTIVE": "1"}), env=env)
        except VastError as e:
            if "no_such_ask" in str(e):
                raise OfferTaken("offer %s was just taken" % offer["id"])
            raise
        rec.update({"provider_id": iid, "billing_start": util.now(), "image_ref": image})
        records.save(rec)
        store.log_event({"event": "rent", "id": rec["id"], "provider": "vast", "provider_id": iid, "gpu": rec["gpu"],
                         "dph": rec["dph"], "max_hours": opts["hours"], "deadline": rec["deadline"], "geo": rec.get("geo"),
                         "decision": decision, "image": records.IMAGE, "via": "lpc gpu"})
        self._pub = pub
        try:
            self.api.attach_ssh(iid, pub)
        except LpError:
            pass   # again once it runs

    def _instance(self, iid):
        try:
            i = self.api.instance(iid)
        except LpError:
            i = None
        if not i:   # the per-instance call sometimes answers broken JSON; the list is the fallback
            i = {int(x["id"]): x for x in self.api.instances()}.get(int(iid))
        return i

    def poll(self, rec):
        iid = rec["provider_id"]
        i = self._instance(iid)
        if not i:
            return {"state": "gone", "msg": "the provider no longer lists it", "conn": None}
        st = i.get("actual_status") or "pending"
        msg = util.term_safe(i.get("status_msg") or "").strip().splitlines()      # provider text: no escape codes on the terminal
        msg = msg[-1][:90] if msg else ""
        if st in ("exited", "offline", "stopped") and i.get("intended_status") in ("stopped", None) and rec.get("ready_at"):
            return {"state": "gone", "msg": st, "conn": None}
        if st == "running":
            ports = i.get("ports") or {}
            p22 = ports.get("22/tcp")
            if p22 and (i.get("public_ipaddr") or "").strip():
                conn = {"host": i["public_ipaddr"].strip(), "port": int(p22[0]["HostPort"]), "user": "root"}
            elif i.get("ssh_host"):
                conn = {"host": i["ssh_host"], "port": int(i["ssh_port"]), "user": "root"}
            else:
                conn = None
            if conn and not rec.get("_key_attached"):
                try:
                    self.api.attach_ssh(iid, getattr(self, "_pub", None) or _pub())
                    rec["_key_attached"] = True
                except LpError:
                    pass
            return {"state": "running" if conn else "loading", "msg": "starting ssh" if conn else (msg or "waiting for ports"),
                    "conn": conn}
        return {"state": "loading", "msg": ("%s %s" % ({"loading": "loading image", "created": "starting"}.get(st, st), msg)).strip(),
                "conn": None}

    def reattach(self, rec):
        try:
            self.api.attach_ssh(rec["provider_id"], getattr(self, "_pub", None) or _pub())
        except LpError:
            pass

    def after_ssh(self, rec, run):
        p = run(GUARD_CHECK)
        if "guard-ok" not in (p.stdout or ""):
            raise LpError("the idle auto-stop (lp-guard) is not running on Vast instance %s, so it is stopped now"
                          % rec.get("provider_id"))

    def gone(self, rec):
        return self.api.gone(rec["provider_id"])

    def stop(self, rec):
        if not rec.get("provider_id"):
            return
        from ..machine.providers.vast import VastProvider
        VastProvider(api=self.api).destroy(rec, "lpc gpu stop")

    def adopt(self):
        """boxes with this computer's label whose record lost the box id (a crash between rent and save), or lost the record"""
        from ..machine.providers.vast import parse_label
        notes = []
        try:
            listed = self.api.instances()
        except LpError as e:
            return ["vast list failed: %s" % str(e)[:120]]
        known = {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}
        for i in listed:
            p = parse_label(i.get("label") or "")
            if not p or str(i["id"]) in known:
                continue
            mid, owner, deadline = p
            if owner != store.owner_id() or not mid.startswith("gpu-"):
                continue
            try:
                rec = store.load(mid)
                if rec.get("id") != mid:
                    raise LpError("prefix")
            except LpError:
                rec = {"id": mid, "image": records.IMAGE, "lpc": True, "provider": "vast", "created": int(i.get("start_date") or util.now()),
                       "deadline": deadline, "max_hours": round((deadline - int(i.get("start_date") or util.now())) / 3600.0, 2)}
            rec.update({"provider_id": int(i["id"]), "state": "running", "gpu": i.get("gpu_name") or rec.get("gpu"),
                        "dph": round(float(i.get("dph_total") or rec.get("dph") or 0), 4),
                        "billing_start": rec.get("billing_start") or int(i.get("start_date") or util.now()), "end_reason": None,
                        "ended": None})
            records.save(rec)
            notes.append("found %s (vast %s) that this computer rented and lost track of" % (mid, i["id"]))
        return notes


def _pub():
    from . import keys
    return keys.ensure_key()[1]


# ------------------------------------------------------------------ LogicPacks pool (credits)
_ANSWERS = {}


def logicpacks_api_answers(timeout=2.0):
    """Detect, don't hardcode: M0's lp.lpc.api decides when it is there; else one short probe of the public GPU prices."""
    now = time.time()
    if _ANSWERS and now - _ANSWERS["t"] < 60:
        return _ANSWERS["ok"]
    ok = False
    try:
        from ..lpc import api as lpcapi      # lp.lpc.api (M0)
        fn = getattr(lpcapi, "answers", None) or getattr(lpcapi, "available", None) or getattr(lpcapi, "is_up", None)
        ok = bool(fn(timeout=timeout)) if fn else False
    except ImportError:
        try:
            from .. import deploy as D
            code, _ = D.http("GET", D.API + "/v1/gpu/prices", None, {}, timeout=timeout)
            ok = code == 200
        except Exception:
            ok = False
    except Exception:
        ok = False
    _ANSWERS.update(t=now, ok=ok)
    return ok


SSH_RE = re.compile(r"^ssh -p (\d+) (\w+)@([\w.:-]+)$")


class PoolRental(RentalProvider):
    name = "pool"
    title = "LogicPacks credits"

    def __init__(self, call=None, signed_in=None, answers=None):
        self._call = call
        self._signed_in = signed_in
        self._answers = answers

    def call(self, method, path, body=None):
        if self._call:
            return self._call(method, path, body)
        c = _gpu_credentials()
        if c is not None:      # lpc's one place for LogicPacks credentials (release-window/lpc-account.md)
            from .. import deploy as D
            code, d = D.http(method, c.api_base.rstrip("/") + "/v1/gpu" + path, body, c.headers() if path != "/prices" else {}, timeout=120)
            if code >= 300:
                e = LpError("LogicPacks GPU: %s" % ((d or {}).get("error") if isinstance(d, dict) else d), code=2)
                e.http = code
                raise e
            return d
        from .. import gpu
        return gpu.api(method, path, body, auth=(path != "/prices"))

    def ready(self):
        if not (self._signed_in or self._answers):
            c = _gpu_credentials()
            if c is not None:
                return (True, "") if c.route == "credits" else (False, c.why or "LogicPacks credits are not available")
        signed = self._signed_in() if self._signed_in else _lp_signed_in()
        if not signed:
            return False, "not signed in to LogicPacks (lp login)"
        up = self._answers() if self._answers else logicpacks_api_answers()
        if not up:
            return False, "the LogicPacks API does not answer right now"
        return True, ""

    def offers(self, gpu, disk_gb=30, limit=5):
        from .. import money
        from ..machine.vastapi import normalize_gpu
        d = self.call("GET", "/prices")
        want = normalize_gpu(gpu) if gpu and gpu not in ("any", "gpu", "cheapest") else None
        out = []
        for r in d.get("models") or []:
            if not r.get("available") or (want and r.get("gpu") != want and normalize_gpu(r.get("gpu", "")) != want):
                continue
            c = money.per_hour(r, "lowest")
            if c is None:
                continue
            out.append(Offer(provider=self.name, id=r["gpu"], gpu=r["gpu"], dph=round(c * money.CREDIT_USD, 4), where="LogicPacks pool",
                             reliability=None, vram_gb=r.get("vram_gb"), disk_gb=disk_gb))
        out.sort(key=lambda o: o["dph"])
        return out[:limit]

    def rent(self, rec, offer, pub, opts):
        from .. import gpu
        body = {"gpu": offer["gpu"], "minutes": max(1, int(round(float(opts["hours"]) * 60))), "ssh_key": pub}
        rec.update({"gpu": offer["gpu"], "dph": offer["dph"]})
        records.save(rec)
        d = gpu.send_launch(body, lambda m: sys.stderr.write("lpc: %s\n" % m), call=self.call)
        if not d.get("id"):
            raise LpError("the LogicPacks API started nothing: %s" % (d.get("error") or d.get("message") or "no id"))
        rec.update({"provider_id": d["id"], "billing_start": util.now()})
        records.save(rec)

    def poll(self, rec):
        d = self.call("GET", "/launch/%s" % rec["provider_id"])
        st = d.get("state")
        if st in ("destroyed", "failed"):
            return {"state": "gone", "msg": d.get("end_reason") or st, "conn": None}
        m = SSH_RE.match(d.get("ssh") or "")
        if st == "running" and m:
            return {"state": "running", "msg": "starting ssh", "conn": {"host": m.group(3), "port": int(m.group(1)), "user": m.group(2)}}
        prog = d.get("progress") if isinstance(d.get("progress"), dict) else {}
        return {"state": "loading", "msg": (prog.get("text") or d.get("message") or st or "starting")[:90], "conn": None}

    def gone(self, rec):
        try:
            return self.call("GET", "/launch/%s" % rec["provider_id"]).get("state") in ("destroyed", "failed")
        except LpError as e:
            if getattr(e, "http", None) == 404:
                return True
            raise

    def stop(self, rec):
        if not rec.get("provider_id"):
            return
        self.call("POST", "/launch/%s/stop" % rec["provider_id"])
        for _ in range(24):
            if self.gone(rec):
                return
            time.sleep(5)
        raise LpError("%s still runs on the LogicPacks pool after stop; run lpc gpu stop %s again" % (rec["provider_id"], rec["id"]))


def _gpu_credentials():
    """lp.lpc.account.credentials("gpu", prefer="credits") when lpc's account module is there (M14a), else None"""
    try:
        from ..lpc import account
    except ImportError:
        return None
    try:
        return account.credentials("gpu", prefer="credits")
    except Exception:
        return None


def _lp_signed_in():
    try:
        from .. import gpu
        return bool(gpu._signed_in())
    except Exception:
        return False


# ------------------------------------------------------------------ RunPod (next)
class RunPodRental(RentalProvider):
    name = "runpod"
    title = "RunPod (your key)"

    def ready(self):
        return False, "RunPod comes next; use Vast for now (lpc connect vast)"


# ------------------------------------------------------------------ registry
ORDER = ("vast", "runpod", "pool")
_MADE = {}


def get(name):
    name = {"logicpacks": "pool", "lp": "pool", "credits": "pool"}.get(name, name)
    if name not in _MADE:
        cls = {"vast": VastRental, "pool": PoolRental, "runpod": RunPodRental}.get(name)
        if not cls:
            raise LpError("unknown GPU provider %r (vast, runpod, pool)" % name, code=2)
        _MADE[name] = cls()
    return _MADE[name]


def set_provider(name, p):
    """tests: put a provider with a fake API in place"""
    _MADE[name] = p


def reset():
    _MADE.clear()
    _ANSWERS.clear()


def ready_ones():
    """[(provider, "")] ready to rent, and [(name, why)] for the others"""
    ok, notes = [], []
    for n in ORDER:
        p = get(n)
        r, why = p.ready()
        (ok if r else notes).append((p, why) if r else (p.name, why))
    return ok, notes
