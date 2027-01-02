"""TensorDock GPU rental with the user's own TensorDock key, duck-typed to lp.gpurent.providers.RentalProvider.

    p = TensorDockRental()             # key from env TENSORDOCK_API_KEY / TENSORDOCK_API_TOKEN; M5 passes key=<getter>
    p.ready()                          -> (True, "") or (False, how to add the key)
    p.offers("RTX4090", disk_gb=100)   -> [offer], cheapest first; offer["dph"] is $/h all-in (GPU + vCPUs + RAM + storage)
    p.rent(rec, offer, pub, opts)      -> deploys a VM on that hostnode (ssh key, port forward external -> 22); sets rec["provider_id"]
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)              -> starts a deadline power-off inside the VM (UNVERIFIED that TensorDock then stops the
                                          GPU bill: see DEADLINE_GUARD; `lpc gpu stop` deleting the VM is the only proven stop)
    p.stop(rec)                        -> deletes the VM; returns only once TensorDock no longer lists it (raises otherwise)
    p.gone(rec)                        -> True when TensorDock no longer has it
    p.adopt()                          -> notes; finds VMs this computer rented (name lpc-<owner id>-...) that no record knows

TensorDock marketplace API v2 (REST, Bearer token): GET /hostnodes (hostnodes with free GPUs, per-resource prices and free
ports), POST /instances, GET /instances, GET /instances/<id>, DELETE /instances/<id>.
The key goes only into the Authorization header (never a URL), and every error text is scrubbed of it before it is raised.
API base: env LP_GPUPROV_TENSORDOCK_BASE (tests point it at a fake server), default https://dashboard.tensordock.com/api/v2.
Read-only CLI for agents and checks:  python -m lp.gpuprov.tensordock ready|offers [GPU] [--disk GB] [--limit N] [--json]
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

from ..util import LpError, term_safe

DEFAULT_BASE = "https://dashboard.tensordock.com/api/v2"
MIN_DISK_GB = 100              # TensorDock VMs need at least this much storage
DEFAULT_VCPUS = 4
DEFAULT_RAM_GB = 16
SSH_USER = "user"              # TensorDock VM images put the ssh key on `user` (sudo without password)
IMAGES = {
    "pytorch": "ubuntu2404",
    "cuda": "ubuntu2404",
    "base": "ubuntu2404",
}
NAME_RE = re.compile(r"^lpc-([0-9a-f]{12})-(.+?)(?:-d(\d{9,11}))?$")
TAKEN_HINTS = ("not enough", "no longer", "unavailable", "not available", "insufficient gpu", "insufficient resource",
               "insufficient capacity", "out of stock", "no available", "already in use", "port is taken", "port taken", "sold out",
               "no gpus")
# account problems, not availability: never "taken", or the caller would walk every offer telling the user each was taken
ACCOUNT_HINTS = ("balance", "credit", "fund", "payment", "billing", "deposit", "quota", "limit reached", "verify", "verification",
                 "suspended", "banned")
# any status that means the VM is not running and will not come back by itself (TensorDock's exact names are not verified)
STOPPED_HINTS = ("stop", "poweredoff", "powered_off", "poweroff", "shutoff", "shutdown", "halted", "suspend", "hibernat",
                 "disassociat", "offline")
GONE_STATES = ("deleted", "terminated", "destroyed")     # "deleting" is NOT gone: it may still bill until it is unlisted
KEY_HELP = ("no TensorDock key yet: lpc connect tensordock (stored in your local vault, never printed), "
            "or set TENSORDOCK_API_KEY (dashboard.tensordock.com > API)")


class MaybeRented(LpError):
    """TensorDock accepted the deploy call but the answer did not say which VM it made: a VM may exist and bill. Never treat
    this as OfferTaken (that would rent a second one); the record keeps its label so `adopt` can find the VM later."""


class OfferTaken(LpError):
    """the hostnode no longer has that GPU (or the ssh port) free: nothing was rented, try the next offer"""


def norm_gpu(s):
    """'NVIDIA GeForce RTX 4090 PCIe 24GB' / 'geforcertx4090-pcie-24gb' / 'RTX4090' / '4090' -> 'rtx4090...'"""
    s = re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    for w in ("nvidia", "geforce", "tesla"):
        s = s.replace(w, "")
    if s.isdigit() and len(s) == 4:
        s = "rtx" + s
    return s


def _model_prefixes(name):
    """'geforcertx4090-pcie-24gb' -> {'rtx4090', '4090', 'rtx4090pcie', ...}: the name's leading words joined, with and
    without a leading 'rtx'. Matching is on whole words, so 'L40' does not fit 'l40s' and '3090' does not fit '3090ti'."""
    words = [norm_gpu(w) for w in re.split(r"[^A-Za-z0-9]+", str(name or ""))]
    words = [w for w in words if w]
    out = set()
    for k in range(1, len(words) + 1):
        c = "".join(words[:k])
        out.add(c)
        if c.startswith("rtx") and len(c) > 3:
            out.add(c[3:])
    return out


def gpu_matches(want, g):
    """does TensorDock GPU entry `g` (v0Name/displayName) fit what the user typed? Strict on whole words: 'H100' fits
    'h100-sxm5-80gb', 'A1000' fits 'rtxa1000', 'A100' does not fit 'rtxa1000', 'L40' does not fit 'l40s', '3090' does not
    fit '3090ti'; 'any'/'cheapest'/'' fit all."""
    w = norm_gpu(want)
    if w in ("", "any", "gpu", "cheapest"):
        return True
    ws = {w, w[3:]} if w.startswith("rtx") and len(w) > 3 else {w}
    for name in (g.get("v0Name"), g.get("displayName"), g.get("name")):
        if ws & _model_prefixes(name):
            return True
    return False


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _g(d, *names, default=None):
    """first present field among snake_case / camelCase spellings"""
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return default


def _env_key():
    return os.environ.get("TENSORDOCK_API_KEY") or os.environ.get("TENSORDOCK_API_TOKEN") or None


def _owner_id():
    try:
        from ..machine import store
        return store.owner_id()
    except Exception:
        pass
    import secrets
    home = os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")
    p = os.path.join(home, "gpuprov-owner-id")
    try:
        with open(p, encoding="ascii") as f:
            v = f.read().strip()
        if re.fullmatch(r"[0-9a-f]{12}", v):
            return v
    except OSError:
        pass
    v = secrets.token_hex(6)
    os.makedirs(home, exist_ok=True)
    with open(p, "w", encoding="ascii") as f:
        f.write(v)
    return v


def _port(x):
    try:
        v = int(str(x).strip())
    except (TypeError, ValueError):
        return 0        # '20022-20030' or junk: skipped, not a crash
    return v if 0 < v < 65536 else 0


def _load_record(mid):
    try:
        from ..machine import store
        rec = store.load(mid)
    except LpError:
        raise
    except Exception as e:
        raise LpError("no record %s (%s)" % (mid, type(e).__name__))
    if not rec or rec.get("id") != mid:     # store.load accepts a unique prefix: only an exact id is the same record
        raise LpError("no record %s" % mid)
    return rec


def _known_ids():
    try:
        from ..machine import store
        return {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}
    except Exception:
        return set()


# Started over ssh once the VM answers: the VM powers itself off at the deadline even if this computer is off.
# UNVERIFIED: nobody has checked that TensorDock stops the GPU bill for a VM shut down from inside the guest, nor which status
# it then reports (poll treats any stop-like status as gone after ready). If TensorDock keeps billing a guest-halted VM, this
# guard protects nothing and only `lpc gpu stop` (DELETE) ends the bill. There is also no idle auto-stop, and no guard at all
# when the record has no deadline. (No TensorDock key ever goes onto the box, so it cannot delete itself.)
GUARD_VERIFIED = False
DEADLINE_GUARD = r"""mkdir -p "$HOME/.lpc" && cat > "$HOME/.lpc/deadline.sh" <<'LPCEOF'
#!/bin/sh
sleep "$1"
sudo -n poweroff 2>/dev/null || sudo -n shutdown -h now 2>/dev/null || poweroff
LPCEOF
if sudo -n true 2>/dev/null || [ "$(id -u)" = 0 ]; then
  nohup sh "$HOME/.lpc/deadline.sh" SECS >/dev/null 2>&1 &
  echo guard-ok
else
  echo guard-missing
fi"""


class TensorDockRental:
    name = "tensordock"
    title = "TensorDock (your key)"
    urlopen = None                    # lp.gpuprov.bridge sets keyd's proxy opener for a vault key (placeholder)

    def __init__(self, key=None, base=None, owner_id=None, known_ids=None, save=None, load=None, timeout=20.0,
                 stop_tries=24, stop_interval=5.0, clock=time.time, sleep=time.sleep, vcpus=DEFAULT_VCPUS, ram_gb=DEFAULT_RAM_GB):
        """key: getter returning the key or None (default env TENSORDOCK_API_KEY / TENSORDOCK_API_TOKEN); owner_id: getter for
        this computer's ledger id; known_ids: getter for provider ids the records already know; save(rec): persists a record
        (M5 passes records.save; without it nothing persists and a warning is written once); load(id): the stored record
        with exactly that id or LpError (default lp.machine.store.load), used by adopt to merge instead of overwrite."""
        self._key = key or _env_key
        self._base = base
        self._owner = owner_id or _owner_id
        self._known = known_ids or _known_ids
        self._save = save or _warn_no_save
        self._load = load or _load_record
        self.timeout = timeout
        self.stop_tries = stop_tries
        self.stop_interval = stop_interval
        self._clock = clock
        self._sleep = sleep
        self.vcpus = int(vcpus)
        self.ram_gb = int(ram_gb)
        self.adopted = []

    def __repr__(self):
        return "<TensorDockRental base=%s>" % self.base

    # ------------------------------------------------------------ http
    @property
    def base(self):
        return (self._base or os.environ.get("LP_GPUPROV_TENSORDOCK_BASE") or DEFAULT_BASE).rstrip("/")

    @staticmethod
    def _scrub(text, key):
        s = str(text)
        if key:
            s = s.replace(key, "***")
        return s[:300]

    def call(self, method, path, body=None):
        """-> (http status, parsed JSON or {}). 404 comes back as (404, {...}); other HTTP errors raise LpError."""
        key = self._key()
        if not key:
            raise LpError(KEY_HELP, code=2)
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "lpc-gpuprov"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with (self.urlopen or urllib.request.urlopen)(req, timeout=self.timeout) as r:
                code, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            if e.code in (401, 403):
                raise LpError("TensorDock refused the key (HTTP %d): check it at dashboard.tensordock.com > API, then "
                              "lpc connect tensordock" % e.code, code=3)
            if e.code == 404:
                return 404, {}
            err = LpError("TensorDock answered HTTP %d: %s" % (e.code, term_safe(self._scrub(_err_text(detail), key))), code=4)
            err.http = e.code
            raise err
        except (urllib.error.URLError, OSError) as e:
            raise LpError("TensorDock does not answer (%s)" % term_safe(self._scrub(getattr(e, "reason", e), key)), code=4)
        if not raw.strip():
            return code, {}
        try:
            d = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise LpError("TensorDock answered something that is not JSON", code=4)
        if isinstance(d, dict) and d.get("error") and not d.get("data"):
            err = LpError("TensorDock: %s" % term_safe(self._scrub(_err_text(d), key)), code=4)
            err.http = code
            raise err
        return code, d

    # ------------------------------------------------------------ interface
    def ready(self):
        try:
            k = self._key()
        except Exception:
            k = None
        if not k:
            return False, KEY_HELP
        return True, ""

    def hostnodes(self):
        _, d = self.call("GET", "/hostnodes")
        if isinstance(d, dict):
            d = d.get("data", d)
        if isinstance(d, dict):
            d = d.get("hostnodes") or []
        return d if isinstance(d, list) else []

    def offers(self, gpu, disk_gb=MIN_DISK_GB, limit=5):
        disk_gb = max(MIN_DISK_GB, int(disk_gb or 0))
        out = []
        for h in self.hostnodes():
            if not isinstance(h, dict):
                continue
            hid = _g(h, "id", "hostnode_id", "hostnodeId", "uuid")
            if not hid:
                continue    # cannot deploy on a hostnode we cannot name
            hid = str(hid)
            res = _g(h, "available_resources", "availableResources", default={}) or {}
            pricing = _g(h, "pricing", default={}) or {}
            ports = [p for p in (_port(x) for x in (_g(res, "available_ports", "availablePorts", default=[]) or [])) if p]
            if not ports:
                continue    # no port to forward to 22: no ssh from outside
            max_disk = _num(_g(res, "max_storage_gb", "maxStorageGb"), 0)
            if max_disk and max_disk < disk_gb:
                continue
            vcpus = self.vcpus
            mv = _num(_g(res, "max_vcpus_per_gpu", "maxVcpusPerGpu"), 0)
            if mv:
                vcpus = int(max(1, min(vcpus, mv)))
            ram = self.ram_gb
            mr = _num(_g(res, "max_ram_per_gpu", "maxRamPerGpu"), 0)
            if mr:
                ram = int(max(1, min(ram, mr)))
            extra = (vcpus * _num(_g(pricing, "per_vcpu_hr", "perVcpuHr")) + ram * _num(_g(pricing, "per_gb_ram_hr", "perGbRamHr"))
                     + disk_gb * _num(_g(pricing, "per_gb_storage_hr", "perGbStorageHr")))
            loc = _g(h, "location", default={}) or {}
            where = ", ".join(str(x) for x in (_g(loc, "city"), _g(loc, "stateprovince", "state"), _g(loc, "country")) if x)
            for g in _g(res, "gpus", default=[]) or []:
                if not isinstance(g, dict):
                    continue
                if int(_num(_g(g, "availableCount", "available_count", "count"), 0)) < 1 or not gpu_matches(gpu, g):
                    continue
                price = _num(_g(g, "price_per_hr", "pricePerHr"), 0)
                if price <= 0:
                    continue
                v0 = _g(g, "v0Name", "name")
                if not v0:
                    continue
                out.append({"provider": self.name, "id": "%s@%s" % (v0, hid), "gpu": _g(g, "displayName", default=v0),
                            "gpus": 1, "dph": round(price + extra, 4), "gpu_dph": round(price, 4),
                            "where": where or "TensorDock", "region": where or "TensorDock", "disk_gb": disk_gb,
                            "vcpus": vcpus, "ram_gb": ram, "vram_gb": _vram(v0), "gpu_model": v0, "hostnode_id": hid,
                            "location_id": _g(h, "location_id", "locationId"), "ports": ports[:8],
                            "reliability": _num(_g(h, "uptime_percentage", "uptimePercentage"), 0) / 100.0 or None})
        out.sort(key=lambda o: (o["dph"], o["id"]))
        return out[:max(0, int(limit))] if limit else out

    def vm_name(self, rec):
        name = "lpc-%s-%s" % (self._owner(), rec["id"])
        if rec.get("deadline"):
            name += "-d%d" % int(rec["deadline"])
        return name

    def rent(self, rec, offer, pub, opts):
        opts = opts or {}
        maxp = opts.get("max_price")
        if maxp is not None and float(offer["dph"]) > float(maxp):
            raise LpError("%s costs $%.3f/h, above your max of $%.3f/h: nothing was rented" % (offer["gpu"], offer["dph"], float(maxp)),
                          code=2)
        v0, _, hn = str(offer["id"]).partition("@")
        v0 = offer.get("gpu_model") or v0
        hn = offer.get("hostnode_id") or hn
        ports = offer.get("ports") or []
        if not ports:
            raise OfferTaken("hostnode %s has no free port for ssh: nothing was rented" % hn)
        image = IMAGES.get(opts.get("image") or "pytorch", opts.get("image"))
        rec.update({"gpu": offer["gpu"], "dph": offer["dph"], "offer_id": offer["id"], "geo": offer.get("where"),
                    "disk_gb": offer.get("disk_gb"), "provider": self.name})
        rec["label"] = self.vm_name(rec)
        self._save(rec)
        attrs = {"name": rec["label"], "type": "virtualmachine", "image": image, "hostnode_id": hn,
                 "resources": {"vcpu_count": int(offer.get("vcpus") or self.vcpus), "ram_gb": int(offer.get("ram_gb") or self.ram_gb),
                               "storage_gb": int(offer.get("disk_gb") or MIN_DISK_GB),
                               "gpus": {v0: {"count": int(offer.get("gpus") or 1)}}},
                 "useDedicatedIp": False, "port_forwards": [{"internal_port": 22, "external_port": int(ports[0])}],
                 "ssh_key": pub}
        try:
            _, d = self.call("POST", "/instances", {"data": {"type": "virtualmachine", "attributes": attrs}})
        except LpError as e:
            d = self._rent_error(e, rec, offer, hn)
        iid = _created_id(d)
        if not iid:
            iid = self._find_by_name(rec["label"])
        if not iid:
            raise MaybeRented("TensorDock accepted the rental of %s on hostnode %s but did not say which VM it made, and no VM "
                              "named %s is listed yet: a VM may exist and bill. Check dashboard.tensordock.com, then run "
                              "lpc gpu stop %s (or lpc gpu ls, which finds it once listed)"
                              % (offer["gpu"], hn, rec["label"], rec.get("id", "")), code=4)
        rec.update({"provider_id": str(iid), "billing_start": int(self._clock()), "image_ref": image,
                    "gpu_dph": offer.get("gpu_dph"), "ssh_port_wanted": int(ports[0])})
        self._save(rec)

    def _rent_error(self, e, rec, offer, hn):
        """sorts a failed POST /instances: raises OfferTaken only when TensorDock clearly said the GPU/port is gone; returns
        {"id": ...} when the call timed out but a VM with our name is listed after all"""
        http = getattr(e, "http", None) or 0
        low = str(e).lower()
        if not http and e.code == 4:
            # no answer (timeout, dropped connection): TensorDock may still have made the VM, so look for it by name
            found = self._find_by_name(rec["label"])
            if found:
                return {"id": found}
            raise e
        if http == 402 or (400 <= http < 500 and any(h in low for h in ACCOUNT_HINTS)):
            raise LpError("TensorDock refused the rental for your account: %s. Nothing was rented; check your balance at "
                          "dashboard.tensordock.com" % str(e).split(": ", 1)[-1], code=3)
        if http in (409, 410) or (400 <= http < 500 and any(h in low for h in TAKEN_HINTS)):
            raise OfferTaken("%s on hostnode %s was just taken: nothing was rented" % (offer["gpu"], hn))
        raise e

    def _find_by_name(self, name):
        try:
            for inst in self._instances():
                if isinstance(inst, dict) and _g(inst, "name") == name and _g(inst, "id"):
                    return str(_g(inst, "id"))
        except LpError:
            pass
        return None

    def _instance(self, iid):
        code, d = self.call("GET", "/instances/%s" % iid)
        if code == 404:
            return None
        if isinstance(d, dict) and isinstance(d.get("data"), dict):
            d = d["data"]
        return d if isinstance(d, dict) and d else None

    def _instances(self):
        _, d = self.call("GET", "/instances")
        if isinstance(d, dict):
            d = d.get("data", d)
        if isinstance(d, dict):
            d = d.get("instances") or []
        return d if isinstance(d, list) else []

    @staticmethod
    def _conn(inst):
        ip = (_g(inst, "ipAddress", "ip_address", "ip", default="") or "").strip()
        if not ip:
            return None
        for pf in _g(inst, "portForwards", "port_forwards", default=[]) or []:
            if int(_num(_g(pf, "internal_port", "internalPort"), 0)) == 22:
                ext = int(_num(_g(pf, "external_port", "externalPort"), 0))
                if ext:
                    return {"host": ip, "port": ext, "user": _g(inst, "username", "user", default=SSH_USER)}
        if _g(inst, "useDedicatedIp", "dedicated_ip"):
            return {"host": ip, "port": 22, "user": _g(inst, "username", "user", default=SSH_USER)}
        return None

    def poll(self, rec):
        inst = self._instance(rec["provider_id"])
        st = term_safe(str(_g(inst, "status", default="") or "")).strip().lower()[:60] if inst else ""
        if not inst or st in GONE_STATES:
            return {"state": "gone", "msg": "TensorDock no longer lists it", "conn": None}
        if st == "deleting":
            return {"state": "gone", "msg": "TensorDock is deleting it", "conn": None}
        if st in ("error", "failed"):
            return {"state": "gone", "msg": "TensorDock says it failed", "conn": None}
        if any(h in st for h in STOPPED_HINTS):
            if rec.get("ready_at"):
                return {"state": "gone", "msg": "the VM is powered off (lpc gpu stop deletes it)", "conn": None}
            return {"state": "loading", "msg": st, "conn": None}
        if st != "running":
            return {"state": "loading", "msg": st or "starting", "conn": None}
        conn = self._conn(inst)
        if not conn:
            return {"state": "loading", "msg": "waiting for the ssh port forward", "conn": None}
        return {"state": "running", "msg": "starting ssh", "conn": conn}

    def after_ssh(self, rec, run):
        if not rec.get("deadline"):
            return
        secs = max(60, int(rec["deadline"]) - int(self._clock()))
        p = run(DEADLINE_GUARD.replace("SECS", str(secs)))
        if "guard-ok" not in (getattr(p, "stdout", None) or ""):
            raise LpError("the deadline power-off could not start on TensorDock VM %s, so it is stopped now" % rec.get("provider_id"))
        rec["guard"] = "deadline-poweroff"

    def gone(self, rec):
        inst = self._instance(rec["provider_id"])
        return not inst or str(_g(inst, "status", default="")).lower() in GONE_STATES

    def stop(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return
        try:
            self.call("DELETE", "/instances/%s" % iid)
        except LpError as e:
            if not self.gone(rec):
                raise LpError("TensorDock did not delete VM %s (%s); run lpc gpu stop %s again" % (iid, e, rec.get("id", iid)))
            return
        for i in range(max(1, int(self.stop_tries))):
            if self.gone(rec):
                return
            if i + 1 < self.stop_tries:
                self._sleep(self.stop_interval)
        raise LpError("VM %s is still listed on TensorDock after delete; run lpc gpu stop %s again" % (iid, rec.get("id", iid)))

    def adopt(self):
        """VMs named lpc-<this computer's owner id>-<record id> that no record knows (a crash between rent and save)"""
        notes = []
        try:
            listed = self._instances()
        except LpError as e:
            return ["tensordock list failed: %s" % str(e)[:120]]
        known = {str(x) for x in self._known()}
        me = self._owner()
        now = int(self._clock())
        for inst in listed:
            if not isinstance(inst, dict) or not _g(inst, "id"):
                continue
            m = NAME_RE.match(str(_g(inst, "name", default="") or ""))
            if (not m or m.group(1) != me or str(_g(inst, "id")) in known
                    or str(_g(inst, "status", default="")).lower() in GONE_STATES):
                continue
            mid = m.group(2)
            if not re.fullmatch(r"gpu-[A-Za-z0-9_-]+", mid):
                continue
            deadline = int(m.group(3)) if m.group(3) else None
            try:
                got = self._load(mid)           # the record rent() saved before the POST: merge, never overwrite
                if not isinstance(got, dict):   # a load hook that answers None for "no such record" (lp.gpuprov.bridge)
                    raise LpError("no record %s" % mid)
                rec = dict(got)
                if rec.get("id") != mid:
                    raise LpError("prefix")
                if rec.get("provider") and rec.get("provider") != self.name:
                    continue                    # same id on another provider: not ours to touch
            except LpError:
                rec = {"id": mid, "lpc": True, "provider": self.name, "created": now, "deadline": deadline}
                if deadline:
                    rec["max_hours"] = round(max(0, deadline - now) / 3600.0, 2)
            listed_dph = round(_num(_g(inst, "rateHourly", "rate_hourly", "price_per_hr")), 4)
            rec.update({"provider": self.name, "provider_id": str(inst["id"]), "state": "running",
                        "label": rec.get("label") or str(inst["name"]),
                        "dph": listed_dph or rec.get("dph") or 0.0,
                        "billing_start": rec.get("billing_start") or rec.get("created") or now,
                        "deadline": rec.get("deadline") or deadline, "end_reason": None, "ended": None})
            if not (listed_dph or rec.get("dph")):
                rec["dph_unknown"] = True       # the cap and ledger must not read 0 as free
            self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (tensordock %s) that this computer rented and lost track of" % (mid, term_safe(inst["id"])))
        return notes


def _created_id(d):
    """the new VM's id from a POST /instances answer, in any of the shapes seen or plausible for v2"""
    if not isinstance(d, dict):
        return None
    cands = [d]
    for k in ("data", "instance", "virtualmachine", "attributes"):
        for c in list(cands):
            if isinstance(c, dict) and isinstance(c.get(k), dict):
                cands.append(c[k])
    for c in cands:
        v = _g(c, "id", "instance_id", "instanceId", "uuid")
        if isinstance(v, (str, int)) and str(v).strip():
            return str(v).strip()
    return None


_warned = []


def _warn_no_save(rec):
    if not _warned:
        _warned.append(1)
        sys.stderr.write("lpc: TensorDockRental has no save= (records.save): rental records are not persisted\n")


def _err_text(d):
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            return d
    if isinstance(d, dict):
        e = d.get("error") or d.get("message") or d.get("errors") or d
        if isinstance(e, dict):
            e = e.get("message") or e.get("detail") or json.dumps(e)
        elif isinstance(e, list):
            e = "; ".join(str(x.get("message", x)) if isinstance(x, dict) else str(x) for x in e)
        return str(e)
    return str(d)


def _vram(v0):
    m = re.search(r"(\d+)gb", str(v0 or "").lower())
    return int(m.group(1)) if m else None


# ------------------------------------------------------------ read-only CLI (agent-friendly; never rents)
def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lp.gpuprov.tensordock", description="TensorDock offers with your own key (read-only)")
    ap.add_argument("cmd", choices=["ready", "offers"])
    ap.add_argument("gpu", nargs="?", default="any")
    ap.add_argument("--disk", type=int, default=MIN_DISK_GB)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--json", action="store_true")
    want_json = "--json" in (sys.argv[1:] if argv is None else argv)

    def usage_error(msg):
        if want_json:
            print(json.dumps({"provider": "tensordock", "error": "usage: %s" % msg, "code": 2}))
        else:
            ap.print_usage(sys.stderr)
            sys.stderr.write("%s: error: %s\n" % (ap.prog, msg))
        sys.exit(2)

    ap.error = usage_error
    a = ap.parse_args(argv)
    p = TensorDockRental()
    try:
        if a.cmd == "ready":
            ok, why = p.ready()
            if a.json:
                print(json.dumps({"provider": p.name, "ready": ok, "why": why}))
            else:
                print("TensorDock: ready" if ok else "TensorDock: %s" % why)
            return 0 if ok else 2
        rows = p.offers(a.gpu, disk_gb=a.disk, limit=a.limit)
        if a.json:
            print(json.dumps({"provider": p.name, "gpu": a.gpu, "offers": rows}))
        else:
            if not rows:
                print("no TensorDock offers for %s" % a.gpu)
            for o in rows:
                print("%-44s $%.3f/h  %s  %s GB disk" % (o["id"], o["dph"], o["where"], o["disk_gb"]))
        return 0
    except LpError as e:
        if a.json:
            print(json.dumps({"provider": p.name, "error": str(e), "code": e.code}))
        else:
            sys.stderr.write("lpc: %s\n" % e)
        return e.code or 1


if __name__ == "__main__":
    sys.exit(main())
