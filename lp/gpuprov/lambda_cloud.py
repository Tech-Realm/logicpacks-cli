"""Lambda Cloud GPU rental with the user's own key, duck-typed to lp.gpurent.providers.RentalProvider.

    p = LambdaRental(save=records.save)  # key from LAMBDA_API_KEY; M5 injects a vault/keyd getter instead
    p.ready()                          -> (True, "") or (False, how to fix)
    p.offers(gpu, disk_gb, limit)      -> [offer dict], cheapest first; types with no capacity are skipped and named in p.notes
    p.rent(rec, offer, pub, opts)      -> spend guard (lp.machine.policy.check_rent: --max-price, daily cap), ssh key
                                          registered once (reused by content), box launched as
                                          "lpc-<rec id>.o<owner>.d<deadline>.c<created>", rec["provider_id"] set.
                                          Refuses to rent without a save hook (a box nothing tracks would bill on).
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg", "conn": {"host","port","user"}|None}
    p.stop(rec)                        -> terminates, returns only once Lambda no longer lists the box (raises otherwise)
    p.gone(rec), p.after_ssh(rec, run)
    p.sweep()                          -> terminates lpc boxes past their deadline (this computer's at once, other
                                          computers' after DEADLINE_GRACE); notes
    p.adopt()                          -> sweep, then this computer's lpc boxes that it lost track of go back to the save hook

Lambda has no on-box auto-stop here (box_guard = False): nothing on the box can end the billing, because that needs
the account key and the key never goes onto the box. The deadline is kept by lpc on this computer (sweep/adopt, and
whatever timer M5 runs). M5 should show guard_note(...) instead of the Vast "auto-stop after N min idle" wording.

The key is read through the getter on each call and never stored, logged or put into an error: any text that
comes back from Lambda is scrubbed of it and of terminal escape codes first. Base URL: LP_GPUPROV_LAMBDA_BASE
(tests point it at a fake server); plain http is allowed for localhost only, so the key never travels in cleartext.
Stdlib plus lp.util at import time; lp.machine (policy, store) is imported lazily and every piece can be injected.
"""
import base64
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

DEFAULT_BASE = "https://cloud.lambda.ai/api/v1"
KEY_ENV = "LAMBDA_API_KEY"
BASE_ENV = "LP_GPUPROV_LAMBDA_BASE"
NAME_PREFIX = "lpc-"
NAME_MAX = 64
NAME_RE = re.compile(r"^lpc-(.+?)\.o([0-9a-f]{12})\.d(\d{9,11})(?:\.c(\d{9,11}))?$")
SSH_USER = "ubuntu"
ANY_GPU = ("", "any", "gpu", "cheapest")
GONE_STATES = ("terminated", "terminating", "preempted")
DEADLINE_GRACE = 600        # another computer's box past its deadline: after this, anyone on the key may stop it
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_HINT = "set %s" % KEY_ENV

# what M5's lpc connect needs to add Lambda next to Vast (lp/gpurent/connect.py PROVIDERS)
CONNECT_SPEC = {"name": KEY_ENV, "hosts": ["cloud.lambda.ai"], "url": "https://cloud.lambda.ai/api-keys",
                "check": DEFAULT_BASE + "/instance-types"}


class LambdaError(LpError):
    """an answer from Lambda Cloud that is not a success (text already scrubbed of the key)"""

    def __init__(self, msg, http=None, err=None, code=1):
        super().__init__(msg, code=code)
        self.http = http
        self.err = err or ""


class OfferTaken(LpError):
    """Lambda had no capacity left for that type/region at launch time: nothing was rented, try the next offer.
    What rent() raises is a subclass of this AND of lp.gpurent.providers.OfferTaken (or the class given as
    offer_taken=), so session's `except providers.OfferTaken` tries the next offer."""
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


def _tokens(s):
    """'gpu_8x_a100_80gb_sxm4' -> {'gpu','8x','a100','80gb','sxm4', and each pair joined: 'gpu8x','8xa100',...}"""
    t = [w for w in re.split(r"[^a-z0-9]+", str(s or "").lower()) if w and w not in ("nvidia", "geforce")]
    return set(t) | {a + b for a, b in zip(t, t[1:])}


def _want(gpu):
    return [w for w in re.split(r"[^a-z0-9]+", str(gpu or "").lower()) if w and w not in ("nvidia", "geforce")]


def gpu_matches(gpu, *fields):
    """every word of the request is a word (or two neighbouring words joined) of the type's name/descriptions:
    A100 matches gpu_8x_a100_80gb_sxm4 and 'A100 (80 GB SXM4)'; A10 does not match A100; 'H100 80GB' matches
    gpu_1x_h100_pcie with 'H100 (80 GB PCIe)'; RTX4090 matches 'RTX 4090'"""
    want = _want(gpu)
    have = set()
    for f in fields:
        have |= _tokens(f)
    return bool(want) and all(w in have for w in want)


def _blob(pub):
    """'ssh-ed25519 AAAA...' (type and key, the comment dropped) so the same key matches whatever its comment"""
    parts = str(pub or "").split()
    return " ".join(parts[:2])


def make_name(rec, owner):
    name = "%s%s.o%s.d%d.c%d" % (NAME_PREFIX, rec["id"], owner, int(rec["deadline"]), int(rec["created"]))
    if len(name) > NAME_MAX:
        name = "%s%s.o%s.d%d" % (NAME_PREFIX, rec["id"], owner, int(rec["deadline"]))
    if len(name) > NAME_MAX:
        raise LpError("record id %s is too long for a Lambda instance name" % rec["id"], code=2)
    return name


def parse_name(name):
    """(record id, owner, deadline, created or None), or None for a box lpc did not name"""
    m = NAME_RE.match(name) if isinstance(name, str) else None
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3)), int(m.group(4)) if m.group(4) else None


def _safe(text, n=300):
    return util.term_safe(text)[:n]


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
    return policy.check_rent(dph, max_price, hours, credit=None)   # Lambda has no balance API: cap and price only


def _default_owner():
    from ..machine import store
    return store.owner_id()


def _default_known():
    from ..machine import store
    return [r.get("provider_id") for r in store.all_records() if r.get("provider") == "lambda" and r.get("provider_id")]


def _default_log(ev):
    try:
        from ..machine import store
        store.log_event(ev)
    except Exception:
        pass


def guard_note(idle_minutes, deadline_hhmm, hours):
    """the wording M5 shows for Lambda instead of Vast's on-box 'auto-stop after N min idle'"""
    idle = (" Idle auto-stop (%d min) is not available on Lambda." % idle_minutes) if idle_minutes else ""
    return ("Lambda has no on-box auto-stop: lpc stops it at %s (%g h) while lpc runs on this computer, or the next "
            "time lpc gpu runs here.%s Until then it bills; lpc gpu stop ends it." % (deadline_hhmm, hours, idle))


class LambdaRental:
    name = "lambda"
    title = "Lambda Cloud (your key)"
    box_guard = False        # no on-box idle/deadline stop: see guard_note()
    urlopen = None                    # lp.gpuprov.bridge sets keyd's proxy opener for a vault key (placeholder)

    def __init__(self, key=None, base=None, auth="bearer", save=None, known_ids=None, say=None,
                 sleep=time.sleep, clock=time.monotonic, stop_timeout=180, stop_step=5, timeout=20,
                 policy_check=None, owner=None, log=None, offer_taken=None, now=None, connect_hint=DEFAULT_HINT):
        self._key = key or env_key          # a callable; the value itself is never kept on the object
        self._base = (base or os.environ.get(BASE_ENV) or DEFAULT_BASE).rstrip("/")
        if auth not in ("bearer", "basic"):
            raise LpError("auth must be bearer or basic", code=2)
        self._auth = auth
        self._save = save                   # REQUIRED to rent: M5 passes records.save
        self._known = known_ids or _default_known
        self._say = say or _default_say
        self._sleep, self._clock = sleep, clock
        self._policy = policy_check or _default_policy
        self._owner = owner or _default_owner
        self._log = log or _default_log
        self._offer_taken = offer_taken
        self._now = now or util.now
        self._hint = connect_hint
        self.stop_timeout, self.stop_step, self.timeout = stop_timeout, stop_step, timeout
        self.notes = []
        self.adopted = []

    def __repr__(self):
        return "<LambdaRental base=%s auth=%s>" % (self._base, self._auth)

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
            s = s.replace(k, "***")
            b = base64.b64encode((k + ":").encode()).decode()
            s = s.replace(b, "***")
        return _safe(s)

    def _call(self, method, path, body=None):
        bad = self._base_problem()
        if bad:
            raise LambdaError(bad, code=2)
        k = self._secret()
        if not k:
            raise LambdaError("no Lambda Cloud key: %s" % self._hint, code=2)
        if self._auth == "basic":
            auth = "Basic " + base64.b64encode((k + ":").encode()).decode()
        else:
            auth = "Bearer " + k
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self._base + path, data=data, method=method,
                                     headers={"Authorization": auth, "Accept": "application/json",
                                              "Content-Type": "application/json", "User-Agent": "lpc-gpuprov"})
        try:
            with (self.urlopen or urllib.request.urlopen)(req, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read() or b"{}")
            except Exception:
                d = {}
            err = d.get("error") if isinstance(d, dict) and isinstance(d.get("error"), dict) else {}
            msg = str(err.get("message") or ("HTTP %s" % e.code))
            if err.get("suggestion"):
                msg += " (%s)" % err["suggestion"]
            raise LambdaError("Lambda Cloud: %s" % self._scrub(msg, k), http=e.code, err=_safe(err.get("code") or "", 120))
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or type(e).__name__
            raise LambdaError("Lambda Cloud does not answer (%s)" % self._scrub(reason, k))
        try:
            d = json.loads(raw or b"{}")
        except ValueError:
            raise LambdaError("Lambda Cloud answered something that is not JSON")
        if not isinstance(d, dict):
            raise LambdaError("Lambda Cloud answered in a shape lpc does not know (%s %s)" % (method, path))
        return d

    def _data(self, method, path, kind, body=None):
        """the 'data' member of the answer, checked to be a dict or a list; anything else is a LambdaError"""
        d = self._call(method, path, body).get("data")
        if d is None:
            d = kind()
        if not isinstance(d, kind):
            raise LambdaError("Lambda Cloud answered in a shape lpc does not know (%s %s)" % (method, path))
        return d

    # ------------------------------------------------------------------ RentalProvider
    def ready(self):
        bad = self._base_problem()
        if bad:
            return False, bad
        if self._secret():
            return True, ""
        return False, "no Lambda Cloud key yet: %s (kept in your local vault, never printed)" % self._hint

    def offers(self, gpu, disk_gb=30, limit=5):
        self.notes = []
        any_gpu = str(gpu or "").strip().lower() in ANY_GPU
        types = self._data("GET", "/instance-types", dict)
        out, no_cap = [], []
        for tname, v in types.items():
            v = v if isinstance(v, dict) else {}
            it = v.get("instance_type") if isinstance(v.get("instance_type"), dict) else {}
            name = _safe(it.get("name") or tname, 64)
            gdesc, desc = _safe(it.get("gpu_description") or "", 80), _safe(it.get("description") or "", 80)
            if not any_gpu and not gpu_matches(gpu, name, gdesc, desc):
                continue
            specs = it.get("specs") if isinstance(it.get("specs"), dict) else {}
            try:
                storage = int(specs.get("storage_gib") or 0) or None
                gpus = int(specs.get("gpus") or 0) or None
                cents = it.get("price_cents_per_hour")
                dph = round(float(cents) / 100.0, 4) if cents is not None else None
            except (TypeError, ValueError):
                continue
            if storage and disk_gb and storage < int(disk_gb):
                continue
            regs = v.get("regions_with_capacity_available")
            regions = [r for r in (regs if isinstance(regs, list) else []) if isinstance(r, dict) and r.get("name")]
            if not regions:
                no_cap.append(name)
                continue
            if dph is None:
                continue
            one = gdesc or desc or name
            label = ("%dx %s" % (gpus, one)) if gpus and gpus > 1 and not re.match(r"^\s*\d+\s*x", one, re.I) else one
            m = re.search(r"(\d+)\s*GB", gdesc or desc)
            out.append({"provider": self.name, "id": name, "gpu": label, "dph": dph,
                        "where": _safe(regions[0].get("description") or regions[0]["name"], 80),
                        "region": _safe(regions[0]["name"], 64), "regions": [_safe(r["name"], 64) for r in regions],
                        "reliability": None, "vram_gb": int(m.group(1)) if m else None, "gpus": gpus,
                        "disk_gb": storage or disk_gb})
        out.sort(key=lambda o: (o["dph"], o["id"]))
        if no_cap:
            note = "Lambda Cloud has no capacity right now for %s (skipped)" % ", ".join(sorted(no_cap))
            self.notes.append(note)
            self._say(note)
        return out[:int(limit)] if limit else out

    def _ensure_key(self, pub, rec_id):
        blob = _blob(pub)
        if not blob:
            raise LpError("no ssh public key to give Lambda Cloud")
        keys = [k for k in self._data("GET", "/ssh-keys", list) if isinstance(k, dict)]
        for k in keys:
            if _blob(k.get("public_key")) == blob and k.get("name"):
                return k["name"]
        names = {k.get("name") for k in keys}
        name = NAME_PREFIX + str(rec_id)
        if name in names:
            name = "%s-%s" % (name, hashlib.sha256(blob.encode()).hexdigest()[:6])
        self._call("POST", "/ssh-keys", {"name": name, "public_key": blob})
        return name

    def rent(self, rec, offer, pub, opts):
        if self._save is None:
            raise LpError("Lambda rental needs a save hook (records.save): without it a box could bill with nothing "
                          "tracking it, so nothing was rented", code=2)
        opts = opts or {}
        if opts.get("max_price") is None or not opts.get("hours"):
            raise LpError("Lambda rental needs opts max_price and hours (the spend guard checks both); nothing was rented",
                          code=2)
        hours = float(opts["hours"])
        decision = self._policy(offer["dph"], float(opts["max_price"]), hours)   # raises SpendRefused (code 4)
        region = offer.get("region") or (offer.get("regions") or [None])[0]
        if not region:
            raise _taken_class(self._offer_taken)("%s has no region with capacity" % offer.get("id"))
        now = self._now()
        rec.setdefault("created", now)
        if not rec.get("deadline"):
            rec["deadline"] = int(now + hours * 3600)
        rec.setdefault("max_hours", hours)
        label = make_name(rec, self._owner())
        key_name = self._ensure_key(pub, rec["id"])
        rec.update({"provider": self.name, "gpu": offer.get("gpu"), "dph": offer.get("dph"), "offer_id": offer["id"],
                    "geo": offer.get("where"), "region": region, "disk_gb": offer.get("disk_gb"), "label": label,
                    "ssh_key_name": key_name, "box_guard": False})
        self._save(rec)
        body = {"region_name": region, "instance_type_name": offer["id"], "ssh_key_names": [key_name], "name": label,
                "quantity": 1}
        try:
            d = self._data("POST", "/instance-operations/launch", dict, body)
        except LambdaError as e:
            if "capacity" in e.err or "capacity" in str(e).lower():
                raise _taken_class(self._offer_taken)("Lambda Cloud has no %s left in %s right now" % (offer["id"], region))
            raise
        ids = d.get("instance_ids")
        ids = [str(x) for x in ids] if isinstance(ids, list) else []
        if not ids:
            raise LpError("Lambda Cloud started nothing for %s in %s" % (offer["id"], region))
        rec.update({"provider_id": ids[0], "billing_start": util.now()})
        self._save(rec)
        self._log({"event": "rent", "id": rec["id"], "provider": self.name, "provider_id": ids[0], "gpu": rec["gpu"],
                   "dph": rec["dph"], "max_hours": hours, "deadline": rec["deadline"], "geo": rec.get("geo"),
                   "decision": decision, "via": "lpc gpu"})

    def _get(self, iid):
        try:
            return self._data("GET", "/instances/%s" % urllib.parse.quote(str(iid), safe=""), dict) or None
        except LambdaError as e:
            if e.http == 404 or "does-not-exist" in e.err:
                return None
            raise

    def poll(self, rec):
        i = self._get(rec["provider_id"])
        if not i:
            return {"state": "gone", "msg": "Lambda Cloud no longer lists it", "conn": None}
        st = _safe(i.get("status") or "booting", 40)
        if st in GONE_STATES:
            return {"state": "gone", "msg": st, "conn": None}
        if st == "active":
            ip = str(i.get("ip") or "").strip()
            if ip and re.match(r"^[0-9a-fA-F:.]+$", ip):
                return {"state": "running", "msg": "starting ssh", "conn": {"host": ip, "port": 22, "user": SSH_USER}}
            return {"state": "loading", "msg": "active, waiting for an ip", "conn": None}
        return {"state": "loading", "msg": {"booting": "booting", "unhealthy": "unhealthy (Lambda is checking it)"}.get(st, st),
                "conn": None}

    def after_ssh(self, rec, run):
        """nothing to check on the box: Lambda boxes carry no guard (box_guard = False, see guard_note)"""
        return None

    def _listed(self):
        return {str(i.get("id")): i for i in self._data("GET", "/instances", list) if isinstance(i, dict) and i.get("id")}

    def gone(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return True
        i = self._listed().get(str(iid))
        return i is None or i.get("status") == "terminated"

    def _terminate(self, iid):
        self._call("POST", "/instance-operations/terminate", {"instance_ids": [iid]})

    def stop(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return
        try:
            self._terminate(iid)
        except LambdaError as e:
            if not (e.http == 404 or "does-not-exist" in e.err):
                raise LpError("could not stop Lambda instance %s: %s; run lpc gpu stop %s again"
                              % (iid, e, rec.get("id", "")))
        end = self._clock() + self.stop_timeout
        last = ""
        while True:
            try:
                if self.gone(rec):
                    return
            except LambdaError as e:
                last = " (%s)" % e
            if self._clock() >= end:
                raise LpError("Lambda instance %s is still listed %ds after terminate%s; run lpc gpu stop %s again"
                              % (iid, self.stop_timeout, last, rec.get("id", "")))
            self._sleep(self.stop_step)

    def sweep(self, listed=None):
        """terminate lpc-named boxes past their deadline: this computer's at the deadline, other computers' after
        DEADLINE_GRACE (Lambda has no on-box stop, so the deadline in the name is the only promise). Notes."""
        notes = []
        if listed is None:
            try:
                listed = self._listed()
            except LpError as e:
                return ["lambda list failed: %s" % str(e)[:160]]
        me, now = self._owner(), self._now()
        for iid, i in listed.items():
            p = parse_name(i.get("name"))
            if not p or i.get("status") in GONE_STATES:
                continue
            mid, owner, deadline, _ = p
            due = deadline if owner == me else deadline + DEADLINE_GRACE
            if now <= due:
                continue
            try:
                self._terminate(iid)
                i["status"] = "terminating"
                self._log({"event": "deadline-stop", "provider": self.name, "provider_id": iid, "id": mid,
                           "deadline": deadline, "mine": owner == me})
                notes.append("stopped %s (lambda %s): past its deadline" % (_safe(mid, 64), _safe(iid, 64)))
            except LpError as e:
                notes.append("COULD NOT STOP %s (lambda %s), past its deadline: %s" % (_safe(mid, 64), _safe(iid, 64),
                                                                                    str(e)[:160]))
        return notes

    def adopt(self):
        """sweep past-deadline boxes, then put this computer's lpc boxes that it does not track (a crash between launch
        and save) back through the save hook; also in self.adopted. Other computers' boxes are left alone."""
        self.adopted = []
        try:
            listed = self._listed()
            notes = self.sweep(listed)
            me = self._owner()
            known = {str(x) for x in (self._known() or ())}
        except LpError as e:
            return ["lambda list failed: %s" % str(e)[:160]]
        except Exception as e:      # the local records could not be read: say so, adopt nothing
            return ["lambda adopt skipped: %s" % _safe(e, 160)]
        for iid, i in listed.items():
            p = parse_name(i.get("name"))
            if not p or iid in known or i.get("status") in GONE_STATES:
                continue
            mid, owner, deadline, created = p
            if owner != me:
                continue
            it = i.get("instance_type") if isinstance(i.get("instance_type"), dict) else {}
            try:
                cents = it.get("price_cents_per_hour")
                dph = round(float(cents) / 100.0, 4) if cents is not None else None
            except (TypeError, ValueError):
                dph = None
            start = created or self._now()
            reg = i.get("region") if isinstance(i.get("region"), dict) else {}
            rec = {"id": mid, "lpc": True, "provider": self.name, "provider_id": iid, "state": "running",
                   "label": _safe(i.get("name"), NAME_MAX), "gpu": _safe(it.get("gpu_description") or it.get("name") or "", 80),
                   "dph": dph, "region": _safe(reg.get("name") or "", 64), "created": start, "billing_start": start,
                   "deadline": deadline, "max_hours": round(max(deadline - start, 0) / 3600.0, 2), "box_guard": False,
                   "end_reason": None, "ended": None}
            if self._save is not None:
                self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (lambda %s) that this computer rented and lost track of" % (_safe(mid, 64), _safe(iid, 64)))
        return notes
