"""Shadeform GPU rental with the user's own key (one key, offers from many clouds), duck-typed to
lp.gpurent.providers.RentalProvider like the other round-1 adapters (lambda_cloud.py, runpod.py, tensordock.py).

    p = ShadeformRental(save=records.save)   # key from SHADEFORM_API_KEY; the bridge injects a vault/keyd getter instead
    p.ready()                          -> (True, "") or (False, how to fix)
    p.offers(gpu, disk_gb, limit)      -> [offer dict], cheapest first, one per (cloud, instance type); each offer names
                                          its cloud ("cloud", and "where" = "<cloud> <region>"). Types with no region
                                          available are skipped and named in p.notes.
    p.rent(rec, offer, pub, opts)      -> spend guard (lp.machine.policy.check_rent: --max-price, daily cap), ssh key
                                          registered once (reused by content), box created as
                                          "lpc-<rec id>-o<owner>-d<deadline>-c<created>", rec["provider_id"] set.
                                          The offer gone between offers() and rent() is OfferTaken (try the next one).
                                          Refuses to rent without a save hook (a box nothing tracks would bill on).
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg", "conn": {"host","port","user"}|None}
                                          A box still pending past rec["boot_deadline"] (created + boot_timeout) or in
                                          Shadeform's "error" state is deleted here (it may bill while it waits) -> gone.
    p.stop(rec)                        -> delete, idempotent (no id, 404, already deleting/deleted are fine); returns only
                                          once Shadeform no longer lists the box as alive (raises otherwise)
    p.gone(rec), p.after_ssh(rec, run)
    p.sweep()                          -> deletes lpc boxes past their deadline (this computer's at once, other computers'
                                          after DEADLINE_GRACE) and lpc boxes stuck pending past the boot timeout; notes
    p.adopt()                          -> sweep, then this computer's lpc boxes it lost track of go back to the save hook

Shadeform API (https://api.shadeform.ai/v1, header X-API-KEY):
    GET  /instances/types              {"instance_types": [{cloud, shade_instance_type, cloud_instance_type,
                                        configuration{gpu_type, num_gpus, vram_per_gpu_in_gb, storage_in_gb, ...},
                                        hourly_price (cents), deployment_type, availability[{region, available,
                                        display_name}]}]}
    POST /instances/create             {cloud, region, shade_instance_type, shade_cloud, name, ssh_key_id} -> {id, ...}
    GET  /instances                    {"instances": [instance]}
    GET  /instances/<id>/info          instance: {id, name, status, ip, ssh_user, ssh_port, cloud, region, hourly_price,...}
    POST /instances/<id>/delete        200
    GET  /sshkeys                      {"ssh_keys": [{id, name, public_key}]};  POST /sshkeys/add {name, public_key} -> {id}
    status: creating | pending_provider | pending | active | error | deleting | deleted

No on-box auto-stop (box_guard = False): ending the bill needs the account key, which never goes onto the box. The deadline
is kept by lpc on this computer (sweep/adopt, and whatever timer the caller runs); guard_note() is the wording.

The key is read through the getter on each call and never stored, logged or put into an error: any text that comes back
from Shadeform is scrubbed of it and of terminal escape codes first. It travels only in the X-API-KEY header. Base URL:
LP_GPUPROV_SHADEFORM_BASE (tests point it at a fake server); plain http is allowed for localhost only.
Stdlib plus lp.util at import time; lp.machine (policy, store) is imported lazily and every piece can be injected.
Wiring into lpc gpu / lpc connect: docs/dev/lpc-gpu-shadeform-wiring.md.
"""
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import util
from ..util import LpError

DEFAULT_BASE = "https://api.shadeform.ai/v1"
KEY_ENV = "SHADEFORM_API_KEY"
BASE_ENV = "LP_GPUPROV_SHADEFORM_BASE"
KEY_HEADER = "X-API-KEY"
NAME_PREFIX = "lpc-"
NAME_MAX = 63
NAME_RE = re.compile(r"^lpc-(.+)-o([0-9a-f]{12})-d(\d{9,11})(?:-c(\d{9,11}))?$")
DEFAULT_SSH_USER = "shadeform"
ANY_GPU = ("", "any", "gpu", "cheapest")
LOADING_STATES = ("creating", "pending_provider", "pending")
GONE_STATES = ("deleting", "deleted")
DEADLINE_GRACE = 600        # another computer's box past its deadline: after this, anyone on the key may stop it
BOOT_TIMEOUT = 900          # a box still pending this long after create is deleted (it may bill while it waits)
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_HINT = "set %s" % KEY_ENV
TAKEN_WORDS = ("not available", "unavailable", "no capacity", "capacity", "out of stock", "sold out", "no longer available")

# what lpc connect needs to add Shadeform next to Vast / Lambda (see the wiring note)
CONNECT_SPEC = {"name": KEY_ENV, "hosts": ["api.shadeform.ai"], "url": "https://platform.shadeform.ai/settings/api",
                "check": DEFAULT_BASE + "/instances/types", "header": KEY_HEADER}


class ShadeformError(LpError):
    """an answer from Shadeform that is not a success (text already scrubbed of the key)"""

    def __init__(self, msg, http=None, code=1):
        super().__init__(msg, code=code)
        self.http = http


class OfferTaken(LpError):
    """the offer was gone at create time (no capacity left for that cloud/type/region): nothing was rented, try the next
    offer. What rent() raises is a subclass of this AND of lp.gpurent.providers.OfferTaken (or offer_taken=)."""
    offer_taken = True


_TAKEN = {}


def _taken_class(base=None):
    if base is None:
        try:
            from ..gpurent.providers import OfferTaken as base   # M5's class, when it is there
        except Exception:
            base = None
    if base is None or not isinstance(base, type) or issubclass(OfferTaken, base):
        return OfferTaken
    if base not in _TAKEN:
        _TAKEN[base] = type("OfferTaken", (OfferTaken, base), {"__module__": __name__})
    return _TAKEN[base]


def env_key():
    return os.environ.get(KEY_ENV) or None


def _words(s):
    return [w for w in re.split(r"[^a-z0-9]+", str(s or "").lower()) if w and w not in ("nvidia", "geforce")]


def _tokens(s):
    t = _words(s)
    out = set(t) | {a + b for a, b in zip(t, t[1:])}
    # "A100_80G" / "H100-80GB": a number glued to a g/gb unit counts as the same word with and without the b
    out |= {w[:-1] for w in t if re.match(r"^\d+gb$", w)} | {w + "b" for w in t if re.match(r"^\d+g$", w)}
    return out


def gpu_matches(gpu, *fields):
    """every word of the request is a word (or two neighbouring words joined) of the type's fields: RTX4090 matches
    'RTX 4090' and 'RTX4090'; A100 matches A100_80G; A10 does not match A100; 'H100 80GB' matches H100_80G"""
    want = _words(gpu)
    have = set()
    for f in fields:
        have |= _tokens(f)
    return bool(want) and all(w in have for w in want)


def _blob(pub):
    """'ssh-ed25519 AAAA...' (type and key, the comment dropped) so the same key matches whatever its comment"""
    return " ".join(str(pub or "").split()[:2])


def _slug(s):
    return re.sub(r"[^a-z0-9-]+", "-", str(s).lower()).strip("-")


def make_name(rec, owner):
    rid = _slug(rec["id"])
    if not rid:
        raise LpError("record id %r cannot go into a Shadeform instance name" % rec["id"], code=2)
    name = "%s%s-o%s-d%d-c%d" % (NAME_PREFIX, rid, owner, int(rec["deadline"]), int(rec["created"]))
    if len(name) > NAME_MAX:
        name = "%s%s-o%s-d%d" % (NAME_PREFIX, rid, owner, int(rec["deadline"]))
    if len(name) > NAME_MAX:
        raise LpError("record id %s is too long for a Shadeform instance name" % rec["id"], code=2)
    return name


def parse_name(name):
    """(record id, owner, deadline, created or None), or None for a box lpc did not name"""
    m = NAME_RE.match(name) if isinstance(name, str) else None
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3)), int(m.group(4)) if m.group(4) else None


def _safe(text, n=300):
    return util.term_safe(text)[:n]


def _cents(v):
    """Shadeform hourly_price (US cents per hour) -> dollars per hour, or None"""
    try:
        return round(float(v) / 100.0, 4) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _default_say(m):
    err = sys.stderr
    if err is None:          # pythonw on Windows
        return
    try:
        err.write("lpc: %s\n" % util.term_safe(m))
    except Exception:
        pass


def _default_policy(dph, max_price, hours):
    from ..machine import policy
    return policy.check_rent(dph, max_price, hours, credit=None)   # no balance check here: cap and price only


def _default_owner():
    from ..machine import store
    return store.owner_id()


def _default_known():
    from ..machine import store
    return [r.get("provider_id") for r in store.all_records() if r.get("provider") == "shadeform" and r.get("provider_id")]


def _default_log(ev):
    try:
        from ..machine import store
        store.log_event(ev)
    except Exception:
        pass


def guard_note(idle_minutes, deadline_hhmm, hours):
    """the wording lpc gpu shows for Shadeform instead of Vast's on-box 'auto-stop after N min idle'"""
    idle = (" Idle auto-stop (%d min) is not available on Shadeform." % idle_minutes) if idle_minutes else ""
    return ("Shadeform has no on-box auto-stop: lpc deletes it at %s (%g h) while lpc runs on this computer, or the next "
            "time lpc gpu runs here.%s Until then it bills; lpc gpu stop ends it." % (deadline_hhmm, hours, idle))


class ShadeformRental:
    name = "shadeform"
    title = "Shadeform (your key)"
    box_guard = False        # no on-box idle/deadline stop: see guard_note()
    urlopen = None           # the bridge sets keyd's proxy opener for a vault key (placeholder)

    def __init__(self, key=None, base=None, save=None, known_ids=None, say=None, sleep=time.sleep, clock=time.monotonic,
                 stop_timeout=180, stop_step=5, timeout=20, policy_check=None, owner=None, log=None, offer_taken=None,
                 now=None, boot_timeout=BOOT_TIMEOUT, connect_hint=DEFAULT_HINT):
        self._key = key or env_key          # a callable; the value itself is never kept on the object
        self._base = (base or os.environ.get(BASE_ENV) or DEFAULT_BASE).rstrip("/")
        self._save = save                   # REQUIRED to rent: the bridge passes records.save
        self._known = known_ids or _default_known
        self._say = say or _default_say
        self._sleep, self._clock = sleep, clock
        self._policy = policy_check or _default_policy
        self._owner = owner or _default_owner
        self._log = log or _default_log
        self._offer_taken = offer_taken
        self._now = now or util.now
        self._hint = connect_hint
        self.boot_timeout = int(boot_timeout)
        self.stop_timeout, self.stop_step, self.timeout = stop_timeout, stop_step, timeout
        self.notes = []
        self.adopted = []

    def __repr__(self):
        return "<ShadeformRental base=%s>" % self._base

    # ------------------------------------------------------------------ http
    def _secret(self):
        try:
            return self._key() or None
        except Exception:
            return None

    def _base_problem(self):
        u = urllib.parse.urlsplit(self._base)
        if u.scheme == "https" and u.hostname:
            return None
        if u.scheme == "http" and (u.hostname or "") in LOCAL_HOSTS:
            return None
        return "%s must be https:// (plain http only for localhost), so the key never travels in cleartext" % BASE_ENV

    def _scrub(self, text, k=None):
        s = str(text if text is not None else "")
        k = k or self._secret()
        if k:
            s = s.replace(k, "***").replace(urllib.parse.quote(k, safe=""), "***")
        return _safe(s)

    def _call(self, method, path, body=None):
        bad = self._base_problem()
        if bad:
            raise ShadeformError(bad, code=2)
        k = self._secret()
        if not k:
            raise ShadeformError("no Shadeform key: %s" % self._hint, code=2)
        data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
        req = urllib.request.Request(self._base + path, data=data, method=method,
                                     headers={KEY_HEADER: k, "Accept": "application/json",
                                              "Content-Type": "application/json", "User-Agent": "lpc-gpuprov"})
        try:
            with (self.urlopen or urllib.request.urlopen)(req, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                raw_err = e.read() or b""
            except Exception:
                raw_err = b""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            try:
                d = json.loads(raw_err or b"{}")
            except ValueError:
                d = {"error": raw_err[:200].decode("utf-8", "replace")}
            msg = ""
            if isinstance(d, dict):
                for f in ("error", "message", "detail"):
                    v = d.get(f)
                    if isinstance(v, dict):
                        v = v.get("message") or v.get("error")
                    if v:
                        msg = str(v)
                        break
            raise ShadeformError("Shadeform: %s" % self._scrub(msg or ("HTTP %s" % e.code), k), http=e.code)
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or type(e).__name__
            raise ShadeformError("Shadeform does not answer (%s)" % self._scrub(reason, k))
        if not raw or not raw.strip():
            return {}
        try:
            d = json.loads(raw)
        except ValueError:
            raise ShadeformError("Shadeform answered something that is not JSON")
        if not isinstance(d, dict):
            raise ShadeformError("Shadeform answered in a shape lpc does not know (%s %s)" % (method, path.split("?")[0]))
        return d

    def _list_of(self, method, path, member):
        d = self._call(method, path).get(member)
        if d is None:
            d = []
        if not isinstance(d, list):
            raise ShadeformError("Shadeform answered in a shape lpc does not know (%s %s)" % (method, path.split("?")[0]))
        return [x for x in d if isinstance(x, dict)]

    # ------------------------------------------------------------------ RentalProvider
    def ready(self):
        bad = self._base_problem()
        if bad:
            return False, bad
        if self._secret():
            return True, ""
        return False, "no Shadeform key yet: %s (kept in your local vault, never printed)" % self._hint

    def verify(self):
        """asks Shadeform whether the key works (for lpc connect); raises ShadeformError otherwise"""
        self._list_of("GET", "/instances/types", "instance_types")
        return True

    def offers(self, gpu, disk_gb=30, limit=5):
        self.notes = []
        any_gpu = str(gpu or "").strip().lower() in ANY_GPU
        types = self._list_of("GET", "/instances/types?available=true&sort=price", "instance_types")
        out, no_cap, skipped = [], [], []
        for t in types:
            cfg = t.get("configuration") if isinstance(t.get("configuration"), dict) else {}
            cloud = _safe(t.get("cloud") or "", 40)
            stype = _safe(t.get("shade_instance_type") or "", 64)
            gtype = _safe(cfg.get("gpu_type") or "", 64)
            ctype = _safe(t.get("cloud_instance_type") or "", 64)
            if not cloud or not stype:
                continue
            if not any_gpu and not gpu_matches(gpu, gtype, stype):
                continue
            dep = str(t.get("deployment_type") or "vm").lower()
            if dep != "vm":
                skipped.append("%s on %s (%s)" % (stype, cloud, _safe(dep, 20)))
                continue
            dph = _cents(t.get("hourly_price"))
            try:
                storage = int(cfg.get("storage_in_gb") or 0) or None
                gpus = int(cfg.get("num_gpus") or 0) or None
                vram = int(cfg.get("vram_per_gpu_in_gb") or 0) or None
            except (TypeError, ValueError):
                continue
            if not dph or dph <= 0:
                continue
            if storage and disk_gb and storage < int(disk_gb):
                continue
            av = t.get("availability") if isinstance(t.get("availability"), list) else []
            regions = [a for a in av if isinstance(a, dict) and a.get("region") and a.get("available") is True]
            if not regions:
                no_cap.append("%s on %s" % (stype, cloud))
                continue
            one = gtype or stype
            label = ("%dx %s" % (gpus, one)) if gpus and gpus > 1 else one
            if vram and not re.search(r"\d+\s*G", one, re.I):
                label += " %dGB" % vram
            reg = _safe(regions[0]["region"], 64)
            out.append({"provider": self.name, "id": "%s/%s" % (cloud, stype), "gpu": label, "dph": dph,
                        "cloud": cloud, "shade_instance_type": stype, "cloud_instance_type": ctype or None,
                        "where": "%s %s" % (cloud, _safe(regions[0].get("display_name") or reg, 64)),
                        "region": reg, "regions": [_safe(a["region"], 64) for a in regions],
                        "reliability": None, "vram_gb": vram, "gpus": gpus, "disk_gb": storage or disk_gb})
        out.sort(key=lambda o: (o["dph"], o["id"]))
        if no_cap:
            note = "Shadeform has no free region right now for %s (skipped)" % ", ".join(sorted(set(no_cap)))
            self.notes.append(note)
            self._say(note)
        if skipped:
            self.notes.append("not offered (no ssh VM): %s" % ", ".join(sorted(set(skipped))))
        return out[:int(limit)] if limit else out

    def _ensure_key(self, pub, rec_id):
        blob = _blob(pub)
        if not blob:
            raise LpError("no ssh public key to give Shadeform")
        keys = self._list_of("GET", "/sshkeys", "ssh_keys")
        for k in keys:
            if _blob(k.get("public_key")) == blob and k.get("id"):
                return str(k["id"])
        names = {k.get("name") for k in keys}
        name = NAME_PREFIX + _slug(rec_id)
        if name in names:
            name = "%s-%s" % (name, hashlib.sha256(blob.encode()).hexdigest()[:6])
        d = self._call("POST", "/sshkeys/add", {"name": name, "public_key": blob})
        kid = d.get("id")
        if not kid:
            raise ShadeformError("Shadeform took the ssh key but gave back no id")
        return str(kid)

    def _find_by_name(self, label):
        for i in self._list_of("GET", "/instances", "instances"):
            if i.get("name") == label and i.get("id") and i.get("status") not in GONE_STATES:
                return str(i["id"])
        return None

    def rent(self, rec, offer, pub, opts):
        if self._save is None:
            raise LpError("Shadeform rental needs a save hook (records.save): without it a box could bill with nothing "
                          "tracking it, so nothing was rented", code=2)
        opts = opts or {}
        if opts.get("max_price") is None or not opts.get("hours"):
            raise LpError("Shadeform rental needs opts max_price and hours (the spend guard checks both); nothing was "
                          "rented", code=2)
        hours = float(opts["hours"])
        decision = self._policy(offer["dph"], float(opts["max_price"]), hours)   # raises SpendRefused (code 4)
        cloud, stype = offer.get("cloud"), offer.get("shade_instance_type")
        region = offer.get("region") or (offer.get("regions") or [None])[0]
        if not (cloud and stype):
            raise LpError("offer %s is not a Shadeform offer (no cloud / instance type)" % offer.get("id"), code=2)
        if not region:
            raise _taken_class(self._offer_taken)("%s has no region available" % offer.get("id"))
        now = self._now()
        rec.setdefault("created", now)
        if not rec.get("deadline"):
            rec["deadline"] = int(now + hours * 3600)
        rec.setdefault("max_hours", hours)
        label = make_name(rec, self._owner())
        key_id = self._ensure_key(pub, rec["id"])
        rec.update({"provider": self.name, "gpu": offer.get("gpu"), "dph": offer.get("dph"), "offer_id": offer["id"],
                    "cloud": cloud, "geo": offer.get("where"), "region": region, "disk_gb": offer.get("disk_gb"),
                    "label": label, "ssh_key_id": key_id, "box_guard": False,
                    "boot_deadline": int(now + self.boot_timeout)})
        self._save(rec)
        body = {"cloud": cloud, "region": region, "shade_instance_type": stype, "shade_cloud": True, "name": label,
                "ssh_key_id": key_id}
        try:
            d = self._call("POST", "/instances/create", body)
        except ShadeformError as e:
            low = str(e).lower()
            if e.http == 409 or (e.http in (400, 404, 422) and any(w in low for w in TAKEN_WORDS)):
                raise _taken_class(self._offer_taken)("Shadeform: %s is gone on %s in %s (%s)"
                                                      % (stype, cloud, region, str(e)[:160]))
            if e.http is None:       # no answer: the box may exist anyway; look for it by its name once
                try:
                    found = self._find_by_name(label)
                except LpError:
                    found = None
                if not found:
                    raise LpError("Shadeform did not answer the create for %s; it may have started anyway: lpc gpu ls "
                                  "finds it (box %s) and lpc gpu stop %s ends it" % (offer["id"], label, rec["id"]))
                d = {"id": found}
            else:
                raise
        iid = d.get("id")
        if not iid:
            raise LpError("Shadeform started nothing for %s in %s" % (offer["id"], region))
        rec.update({"provider_id": str(iid), "billing_start": util.now()})
        self._save(rec)
        self._log({"event": "rent", "id": rec["id"], "provider": self.name, "provider_id": str(iid), "gpu": rec["gpu"],
                   "cloud": cloud, "dph": rec["dph"], "max_hours": hours, "deadline": rec["deadline"],
                   "geo": rec.get("geo"), "decision": decision, "via": "lpc gpu"})

    def _get(self, iid):
        try:
            return self._call("GET", "/instances/%s/info" % urllib.parse.quote(str(iid), safe="")) or None
        except ShadeformError as e:
            if e.http == 404:
                return None
            raise

    def _boot_deadline(self, rec):
        bd = rec.get("boot_deadline")
        if bd:
            return int(bd)
        start = rec.get("billing_start") or rec.get("created")
        return int(start) + self.boot_timeout if start else None

    def poll(self, rec):
        i = self._get(rec["provider_id"])
        if not i:
            return {"state": "gone", "msg": "Shadeform no longer lists it", "conn": None}
        st = _safe(i.get("status") or "pending", 40)
        if st in GONE_STATES:
            return {"state": "gone", "msg": st, "conn": None}
        if st == "error":
            self._give_up(rec, "error")
            return {"state": "gone", "msg": "Shadeform reported an error starting it on %s; lpc deleted it so it does "
                                            "not bill" % (_safe(i.get("cloud") or rec.get("cloud") or "the cloud", 40)),
                    "conn": None}
        if st == "active":
            ip = str(i.get("ip") or "").strip()
            if ip and re.match(r"^[0-9a-fA-F:.]+$", ip):
                try:
                    port = int(i.get("ssh_port") or 22)
                except (TypeError, ValueError):
                    port = 22
                user = str(i.get("ssh_user") or DEFAULT_SSH_USER)
                if not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", user):
                    user = DEFAULT_SSH_USER
                return {"state": "running", "msg": "starting ssh", "conn": {"host": ip, "port": port, "user": user}}
            return {"state": "loading", "msg": "active, waiting for an ip", "conn": None}
        bd = self._boot_deadline(rec)
        if bd and self._now() > bd:
            self._give_up(rec, "boot-timeout")
            return {"state": "gone", "msg": "still %s %d min after create: lpc deleted it so it does not bill; try "
                                            "another offer" % (st, self.boot_timeout // 60), "conn": None}
        return {"state": "loading", "msg": {"creating": "creating", "pending_provider": "waiting for the cloud",
                                            "pending": "booting"}.get(st, st), "conn": None}

    def _give_up(self, rec, why):
        self.stop(rec)
        rec["end_reason"] = why
        self._log({"event": "boot-stop", "provider": self.name, "provider_id": rec.get("provider_id"), "id": rec.get("id"),
                   "why": why})

    def after_ssh(self, rec, run):
        """nothing to check on the box: Shadeform boxes carry no guard (box_guard = False, see guard_note)"""
        return None

    def _listed(self):
        return {str(i.get("id")): i for i in self._list_of("GET", "/instances", "instances") if i.get("id")}

    def gone(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return True
        i = self._listed().get(str(iid))
        return i is None or i.get("status") == "deleted"

    def _delete(self, iid):
        """delete, idempotent: True when Shadeform took it now, False when it was already gone / going"""
        try:
            self._call("POST", "/instances/%s/delete" % urllib.parse.quote(str(iid), safe=""))
            return True
        except ShadeformError as e:
            if e.http == 404:
                return False
            if e.http in (400, 409) and any(w in str(e).lower() for w in ("deleted", "deleting", "not found")):
                return False
            raise

    def stop(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return
        try:
            self._delete(iid)
        except ShadeformError as e:
            raise LpError("could not stop Shadeform instance %s: %s; run lpc gpu stop %s again"
                          % (iid, e, rec.get("id", "")))
        end = self._clock() + self.stop_timeout
        last = ""
        while True:
            try:
                if self.gone(rec):
                    return
            except ShadeformError as e:
                last = " (%s)" % e
            if self._clock() >= end:
                raise LpError("Shadeform instance %s is still listed %ds after delete%s; it may still bill: run lpc gpu "
                              "stop %s again" % (iid, self.stop_timeout, last, rec.get("id", "")))
            self._sleep(self.stop_step)

    def sweep(self, listed=None):
        """delete lpc-named boxes past their deadline (this computer's at the deadline, other computers' after
        DEADLINE_GRACE) and lpc-named boxes still pending past the boot timeout. Notes."""
        notes = []
        if listed is None:
            try:
                listed = self._listed()
            except LpError as e:
                return ["shadeform list failed: %s" % str(e)[:160]]
        me, now = self._owner(), self._now()
        for iid, i in listed.items():
            p = parse_name(i.get("name"))
            if not p or i.get("status") in GONE_STATES:
                continue
            mid, owner, deadline, created = p
            due = deadline if owner == me else deadline + DEADLINE_GRACE
            stuck = (i.get("status") in LOADING_STATES + ("error",) and created
                     and now > created + self.boot_timeout + (0 if owner == me else DEADLINE_GRACE))
            if now <= due and not stuck:
                continue
            why = "past its deadline" if now > due else "stuck %s past the boot timeout" % _safe(i.get("status"), 20)
            try:
                self._delete(iid)
                i["status"] = "deleting"
                self._log({"event": "deadline-stop", "provider": self.name, "provider_id": iid, "id": mid,
                           "deadline": deadline, "mine": owner == me, "why": why})
                notes.append("stopped %s (shadeform %s): %s" % (_safe(mid, 64), _safe(iid, 64), why))
            except LpError as e:
                notes.append("COULD NOT STOP %s (shadeform %s), %s: %s" % (_safe(mid, 64), _safe(iid, 64), why,
                                                                         str(e)[:160]))
        return notes

    def adopt(self):
        """sweep, then put this computer's lpc boxes that it does not track (a crash between create and save) back
        through the save hook; also in self.adopted. Other computers' boxes are left alone."""
        self.adopted = []
        try:
            listed = self._listed()
            notes = self.sweep(listed)
            me = self._owner()
            known = {str(x) for x in (self._known() or ())}
        except LpError as e:
            return ["shadeform list failed: %s" % str(e)[:160]]
        except Exception as e:      # the local records could not be read: say so, adopt nothing
            return ["shadeform adopt skipped: %s" % _safe(e, 160)]
        for iid, i in listed.items():
            p = parse_name(i.get("name"))
            if not p or iid in known or i.get("status") in GONE_STATES:
                continue
            mid, owner, deadline, created = p
            if owner != me:
                continue
            cfg = i.get("configuration") if isinstance(i.get("configuration"), dict) else {}
            start = created or self._now()
            rec = {"id": mid, "lpc": True, "provider": self.name, "provider_id": iid, "state": "running",
                   "label": _safe(i.get("name"), NAME_MAX), "cloud": _safe(i.get("cloud") or "", 40),
                   "gpu": _safe(cfg.get("gpu_type") or i.get("shade_instance_type") or "", 80),
                   "dph": _cents(i.get("hourly_price")), "region": _safe(i.get("region") or "", 64), "created": start,
                   "billing_start": start, "deadline": deadline, "boot_deadline": start + self.boot_timeout,
                   "max_hours": round(max(deadline - start, 0) / 3600.0, 2), "box_guard": False,
                   "end_reason": None, "ended": None}
            if self._save is not None:
                self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (shadeform %s) that this computer rented and lost track of" % (_safe(mid, 64),
                                                                                                _safe(iid, 64)))
        return notes


def main(argv=None):
    """python -m lp.gpuprov.shadeform offers [GPU] [--limit N] [--disk GB] [--json]: read-only (lists offers, rents
    nothing). Exit 0 ok, 2 usage / no key, 3 key refused, 12 Shadeform does not answer, 1 anything else."""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lp.gpuprov.shadeform")
    ap.add_argument("cmd", choices=["offers"])
    ap.add_argument("gpu", nargs="?", default="any")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--disk", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    p = ShadeformRental(say=lambda m: None)
    ok, why = p.ready()
    if not ok:
        err = {"ok": False, "error": "no_key", "message": why}
        print(json.dumps(err) if a.json else "lpc: %s" % why, file=sys.stdout if a.json else sys.stderr)
        return 2
    try:
        offers = p.offers(a.gpu, disk_gb=a.disk, limit=a.limit)
    except LpError as e:
        http = getattr(e, "http", None)
        rc = 3 if http in (401, 403) else 12 if (http is None and "does not answer" in str(e)) or (http or 0) >= 500 \
            else (getattr(e, "code", 1) or 1)
        msg = util.term_safe(str(e))
        print(json.dumps({"ok": False, "error": "shadeform", "message": msg}) if a.json else "lpc: %s" % msg,
              file=sys.stdout if a.json else sys.stderr)
        return rc
    if a.json:
        print(json.dumps({"ok": True, "offers": offers, "notes": p.notes}))
    else:
        for o in offers:
            print("%-26s %-28s $%.2f/h  %s" % (o["id"], o["gpu"], o["dph"], o["where"]))
        for n in p.notes:
            print("note: %s" % n)
        if not offers:
            print("no Shadeform offers for %s right now" % a.gpu)
    return 0


if __name__ == "__main__":
    sys.exit(main())
