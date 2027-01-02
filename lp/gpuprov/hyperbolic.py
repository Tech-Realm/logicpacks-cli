"""Hyperbolic on-demand GPUs with the user's own Hyperbolic key, duck-typed to lp.gpurent.providers.RentalProvider.

    p = HyperbolicRental()             # key from env HYPERBOLIC_API_KEY / HYPERBOLIC_API_TOKEN; M5 passes key=<getter>
    p.ready()                          -> (True, "") or (False, how to add the key)
    p.offers("H100", disk_gb=30)       -> [offer], cheapest first; offer["dph"] is $/h for 1 GPU (Hyperbolic's listed price)
    p.rent(rec, offer, pub, opts)      -> rents 1 GPU on that node; sets rec["provider_id"]
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
                                          past rec["deadline"] poll() terminates the instance itself (deadline stop)
    p.ssh_command(rec)                 -> Hyperbolic's own "ssh user@host -p port" line for the instance (or None)
    p.after_ssh(rec, run)              -> starts a deadline power-off inside the box (UNVERIFIED that Hyperbolic then stops
                                          the bill: see GUARD_VERIFIED; terminate via poll()/stop() is the proven stop)
    p.stop(rec)                        -> terminates; returns only once Hyperbolic no longer lists it (raises otherwise)
    p.gone(rec)                        -> True when Hyperbolic no longer has it
    p.cost(rec)                        -> {"dph", "hours", "usd"} so far (or until rec["ended"])
    p.balance()                        -> account credits in $ (read-only)
    p.adopt()                          -> notes; finds instances this computer rented that no record knows

Hyperbolic marketplace API (REST, Authorization: Bearer <key>), base env LP_GPUPROV_HYPERBOLIC_BASE (tests point it at a
fake server), default https://api.hyperbolic.xyz:
    POST /v1/marketplace                      {"filters": {}} -> {"instances": [node]}   (nodes with GPUs for rent)
    POST /v1/marketplace/instances/create     {"cluster_name","node_name","gpu_count"} -> {"status": "success", ...}
    GET  /v1/marketplace/instances            -> {"instances": [{"id","start","end","instance": {"status",...},"sshCommand"}]}
    POST /v1/marketplace/instances/terminate  {"id"}
    GET  /billing/get_current_balance         -> {"credits": <cents>}
Facts NOT verified against the live API (no Hyperbolic account was used; every one is handled defensively):
  * create may not say which instance it made: the adapter lists before and after (a local journal keeps the ids it saw),
    and when it cannot tell, raises MaybeRented (never OfferTaken: that would rent a second box);
  * instances carry no name/label we can set, so adopt() works only from that journal (this computer's own rents);
  * the ssh public key: sent in the create body as "ssh_public_key"; if Hyperbolic only uses the key saved in the
    account settings, the user must add lpc's key there (KEY_NOTE says so);
  * pricing.price.amount is cents per GPU-hour.
The key goes only into the Authorization header (never a URL or body), and every error text is scrubbed of it.
Read-only CLI for agents and checks:  python -m lp.gpuprov.hyperbolic ready|offers [GPU]|balance|ls [--limit N] [--json]
"""
import json
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.request

from ..util import LpError, term_safe

DEFAULT_BASE = "https://api.hyperbolic.xyz"
SSH_USER = "ubuntu"
# only words that clearly say the node/GPU is gone: a loose "not found" would turn "ssh key not found" into OfferTaken
TAKEN_HINTS = ("not enough", "no longer available", "unavailable", "not available", "insufficient gpu",
               "insufficient resource", "insufficient capacity", "out of stock", "no available", "already reserved",
               "is reserved", "sold out", "no gpus", "node not found", "node does not exist", "no such node", "node is busy",
               "fully reserved", "fully booked", "fully allocated")
SERVER_UNSURE = (500, 502, 503, 504)   # a gateway error on create can come after the box was made: look for it, keep journal
# account problems, not availability: never "taken", or the caller would walk every offer telling the user each was taken
ACCOUNT_HINTS = ("balance", "credit", "fund", "payment", "billing", "deposit", "quota", "limit reached", "verify",
                 "verification", "suspended", "banned", "wallet")
RUNNING = ("online", "running", "ready", "active")
GONE_STATES = ("terminated", "deleted", "destroyed", "ended", "failed", "error")
ENDING_STATES = ("terminating", "stopping", "shutting_down", "deleting")     # not gone (may still bill until unlisted)
STOPPED_HINTS = ("offline", "stop", "shutoff", "poweroff", "powered_off", "halted", "suspend")
LIST_GRACE_S = 180        # right after create Hyperbolic may not list the box yet: loading, not gone
JOURNAL_TTL_S = 24 * 3600
KEY_HELP = ("no Hyperbolic key yet: lpc connect hyperbolic (stored in your local vault, never printed), "
            "or set HYPERBOLIC_API_KEY (app.hyperbolic.xyz > Settings > API key)")
KEY_NOTE = ("Hyperbolic may use the ssh key saved in your account settings instead of lpc's: if ssh is refused, add lpc's "
            "public key at app.hyperbolic.xyz > Settings > SSH key")


class MaybeRented(LpError):
    """Hyperbolic accepted (or may have accepted) the rental but lpc cannot tell which instance it made: one may exist and
    bill. Never treat this as OfferTaken (that would rent a second one); the journal keeps the entry so adopt finds it."""


class OfferTaken(LpError):
    """the node no longer has a free GPU (or is gone from the marketplace): nothing was rented, try the next offer"""
    offer_taken = True


# ------------------------------------------------------------ helpers
def norm_gpu(s):
    """'NVIDIA-GeForce-RTX-4090' / 'RTX4090' / '4090' -> 'rtx4090'"""
    s = re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    for w in ("nvidia", "geforce", "tesla"):
        s = s.replace(w, "")
    if s.isdigit() and len(s) == 4:
        s = "rtx" + s
    return s


def _model_prefixes(name):
    words = [w.lower() for w in re.split(r"[^A-Za-z0-9]+", str(name or ""))]
    words = ["" if w in ("nvidia", "geforce", "tesla") else w for w in words]
    fused = []
    for w in words:
        if w in ("ti", "super") and fused:      # 'RTX-3090-Ti' is the model 3090ti, not a 3090
            fused[-1] += w
        elif w:
            fused.append(w)
    words = fused
    out = set()
    for k in range(1, len(words) + 1):
        c = "".join(words[:k])
        out.add(c)
        if c.startswith("rtx") and len(c) > 3:
            out.add(c[3:])
    return out


def gpu_matches(want, model):
    """whole-word match: 'H100' fits 'NVIDIA-H100-80GB-HBM3', 'A100' does not fit 'RTX-A1000', 'L40' not 'L40S'"""
    w = norm_gpu(want)
    if w in ("", "any", "gpu", "cheapest"):
        return True
    ws = {w, w[3:]} if w.startswith("rtx") and len(w) > 3 else {w}
    return bool(ws & _model_prefixes(model))


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _g(d, *names, default=None):
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return default


def _env_key():
    return os.environ.get("HYPERBOLIC_API_KEY") or os.environ.get("HYPERBOLIC_API_TOKEN") or None


def _home():
    return os.environ.get("LP_HOME") or os.path.join(os.path.expanduser("~"), ".logicpacks")


def _load_record(mid):
    try:
        from ..machine import store
        rec = store.load(mid)
    except LpError:
        raise
    except Exception as e:
        raise LpError("no record %s (%s)" % (mid, type(e).__name__))
    if not rec or rec.get("id") != mid:
        raise LpError("no record %s" % mid)
    return rec


def _known_ids():
    try:
        from ..machine import store
        return {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}
    except Exception:
        return set()


def parse_ssh(cmd):
    """'ssh ubuntu@abc.hyperbolic.xyz -p 31234' -> {"host","port","user"}; None when it does not look like ssh"""
    if not isinstance(cmd, str) or "@" not in cmd:
        return None
    try:
        toks = shlex.split(cmd)
    except ValueError:
        toks = cmd.split()
    user = host = None
    port = 22
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "-p" and i + 1 < len(toks):
            try:
                port = int(toks[i + 1])
            except ValueError:
                return None
            i += 2
            continue
        if t.startswith("-p") and t[2:].isdigit():
            port = int(t[2:])
        elif "@" in t and not t.startswith("-") and host is None:
            user, _, host = t.rpartition("@")
        i += 1
    if not host or not re.fullmatch(r"[A-Za-z0-9.:_-]+", host) or not re.fullmatch(r"[A-Za-z0-9._-]+", user or ""):
        return None
    if not 0 < port < 65536:
        return None
    return {"host": host, "port": port, "user": user}


_warned = []


def _warn_no_save(rec):
    if not _warned:
        _warned.append(1)
        sys.stderr.write("lpc: HyperbolicRental has no save= (records.save): rental records are not persisted\n")


def _err_text(d):
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            return d
    if isinstance(d, dict):
        e = d.get("error") or d.get("message") or d.get("detail") or d.get("errors") or d
        if isinstance(e, dict):
            e = e.get("message") or e.get("detail") or json.dumps(e)
        elif isinstance(e, list):
            e = "; ".join(str(x.get("message", x.get("msg", x))) if isinstance(x, dict) else str(x) for x in e)
        return str(e)
    return str(d)


# Started over ssh once the box answers: it powers itself off at the deadline even if this computer is off.
# UNVERIFIED: nobody has checked that Hyperbolic stops the bill for an instance halted from inside. The proven stop is
# terminate (poll() past the deadline, or lpc gpu stop). No Hyperbolic key ever goes onto the box.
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


class HyperbolicRental:
    name = "hyperbolic"
    title = "Hyperbolic (your key)"
    urlopen = None                    # lp.gpuprov.bridge may set keyd's proxy opener for a vault key (placeholder)

    def __init__(self, key=None, base=None, owner_id=None, known_ids=None, save=None, load=None, journal=None, timeout=20.0,
                 stop_tries=24, stop_interval=5.0, clock=time.time, sleep=time.sleep, gpu_count=1):
        """key: getter returning the key or None (default env HYPERBOLIC_API_KEY / HYPERBOLIC_API_TOKEN); known_ids: getter
        for provider ids the records already know; save(rec): persists a record; load(id): the stored record with exactly
        that id or LpError; journal: path of this computer's rent journal (default <LP_HOME>/gpuprov-hyperbolic.json).
        owner_id is accepted for the bridge's common signature (Hyperbolic has no labels to put it in)."""
        self._key = key or _env_key
        self._base = base
        self._owner = owner_id
        self._known = known_ids or _known_ids
        self._save = save or _warn_no_save
        self._load = load or _load_record
        self._journal = journal
        self.timeout = timeout
        self.stop_tries = stop_tries
        self.stop_interval = stop_interval
        self._clock = clock
        self._sleep = sleep
        self.gpu_count = int(gpu_count)
        self.adopted = []

    def __repr__(self):
        return "<HyperbolicRental base=%s>" % self.base

    # ------------------------------------------------------------ http
    @property
    def base(self):
        return (self._base or os.environ.get("LP_GPUPROV_HYPERBOLIC_BASE") or DEFAULT_BASE).rstrip("/")

    @staticmethod
    def _scrub(text, key):
        s = str(text)
        if key:
            s = s.replace(key, "***")
        return s[:300]

    def call(self, method, path, body=None, ok404=False):
        """-> (http status, parsed JSON or {}). HTTP errors raise LpError with .http (code 4); with ok404=True (create and
        terminate only, where 404 can mean 'that node/instance is gone') a 404 comes back as (404, {"error": text}).
        A 404 anywhere else means the endpoint is not there (moved API, wrong base, misrouting gateway): it raises, so an
        empty list is never mistaken for 'nothing rented' or 'it is gone'."""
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
            finally:
                e.close()
            if e.code in (401, 403):
                raise LpError("Hyperbolic refused the key (HTTP %d): check it at app.hyperbolic.xyz > Settings, then "
                              "lpc connect hyperbolic" % e.code, code=3)
            text = term_safe(self._scrub(_err_text(detail), key))
            if e.code == 404 and ok404:
                return 404, {"error": text}
            if e.code == 404:
                err = LpError("Hyperbolic does not answer at %s (HTTP 404, endpoint not found: is the API base %s right?)"
                              % (path, self.base), code=4)
                err.http = 404
                raise err
            err = LpError("Hyperbolic answered HTTP %d: %s" % (e.code, text), code=4)
            err.http = e.code
            raise err
        except (urllib.error.URLError, OSError) as e:
            raise LpError("Hyperbolic does not answer (%s)" % term_safe(self._scrub(getattr(e, "reason", e), key)), code=4)
        if not raw.strip():
            return code, {}
        try:
            d = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise LpError("Hyperbolic answered something that is not JSON", code=4)
        return code, d

    # ------------------------------------------------------------ journal (this computer's rents; Hyperbolic has no labels)
    @property
    def journal_path(self):
        return self._journal or os.path.join(_home(), "gpuprov-hyperbolic.json")

    def _jread(self):
        try:
            with open(self.journal_path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _jwrite(self, d):
        """atomic write; raises LpError (not a traceback) when the file cannot be written"""
        p = self.journal_path
        tmp = p + ".tmp%d" % os.getpid()
        try:
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
            for i in range(20):                     # Windows: os.replace fails while another process reads the file
                try:
                    os.replace(tmp, p)
                    return
                except PermissionError:
                    if i == 19:
                        raise
                    time.sleep(0.05)
        except OSError as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise LpError("could not write lpc's Hyperbolic journal %s (%s)" % (p, type(e).__name__), code=4)

    class _Lock:
        """cross-process lock for the journal's read-modify-write (mkdir is atomic on every OS); a lock older than
        STALE_S is from a crashed process and is taken over"""
        STALE_S = 30.0

        def __init__(self, path):
            self.path = path + ".lock"
            self.held = False

        def __enter__(self):
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            except OSError:
                pass
            t0 = time.time()
            while True:
                try:
                    os.mkdir(self.path)
                    self.held = True
                    return self
                except FileExistsError:
                    try:
                        if time.time() - os.path.getmtime(self.path) > self.STALE_S:
                            os.rmdir(self.path)
                            continue
                    except OSError:
                        pass
                    if time.time() - t0 > self.STALE_S:
                        raise LpError("lpc's Hyperbolic journal is locked by another lpc (%s)" % self.path, code=4)
                    time.sleep(0.05)
                except OSError as e:
                    raise LpError("could not lock lpc's Hyperbolic journal %s (%s)" % (self.path, type(e).__name__), code=4)

        def __exit__(self, *a):
            if self.held:
                self.held = False
                try:
                    os.rmdir(self.path)
                except OSError:
                    pass

    def _jupdate(self, fn):
        """read, fn(journal) changes it in place (returns False for no change), write: all under the lock"""
        with self._Lock(self.journal_path):
            d = self._jread()
            if fn(d) is not False:
                self._jwrite(d)

    def _jset(self, rid, **kw):
        def f(d):
            e = d.get(rid) if isinstance(d.get(rid), dict) else {}
            e.update(kw)
            d[rid] = e
        self._jupdate(f)

    def _jdrop(self, rid):
        self._jupdate(lambda d: d.pop(rid, None) is not None)

    # ------------------------------------------------------------ interface
    def ready(self):
        try:
            k = self._key()
        except Exception:
            k = None
        if not k:
            return False, KEY_HELP
        return True, ""

    def nodes(self):
        _, d = self.call("POST", "/v1/marketplace", {"filters": {}})
        if isinstance(d, dict):
            d = _g(d, "instances", "nodes", "data", default=[])
        return d if isinstance(d, list) else []

    def offers(self, gpu, disk_gb=30, limit=5):
        out = []
        for n in self.nodes():
            if not isinstance(n, dict):
                continue
            node = _g(n, "id", "node_name", "nodeName")
            if not node or not isinstance(node, (str, int)):
                continue
            node = str(node)
            status = str(_g(n, "status", default="node_ready") or "").lower()
            if status not in ("node_ready", "ready", "online", "available") or _g(n, "reserved") is True:
                continue
            total = int(_num(_g(n, "gpus_total", "gpusTotal"), 0))
            free = total - int(_num(_g(n, "gpus_reserved", "gpusReserved"), 0))
            if free < self.gpu_count:
                continue
            hw = _g(n, "hardware", default={}) or {}
            gpus = [g for g in (_g(hw, "gpus", default=[]) or []) if isinstance(g, dict)]
            model = _g(gpus[0], "model", "name") if gpus else None
            if not model or not gpu_matches(gpu, model):
                continue
            price = _g(_g(n, "pricing", default={}) or {}, "price", default={}) or {}
            cents = _num(_g(price, "amount"), 0)
            if cents <= 0:
                continue
            storage = sum(_num(_g(s, "capacity"), 0) for s in (_g(hw, "storage", default=[]) or []) if isinstance(s, dict))
            if storage and disk_gb and storage < float(disk_gb):
                continue
            loc = _g(n, "location", default={}) or {}
            where = str(_g(loc, "region", "country", default="") or "") if isinstance(loc, dict) else str(loc)
            where = term_safe(where)[:80] or "Hyperbolic"
            display = term_safe(re.sub(r"[-_]+", " ", str(model)))[:80]
            ram = _num(_g(gpus[0], "ram"), 0)
            out.append({"provider": self.name, "id": "%s/%s" % (_g(n, "cluster_name", "clusterName", default=""), node),
                        "gpu": display, "gpus": self.gpu_count, "dph": round(cents / 100.0 * self.gpu_count, 4),
                        "gpu_dph": round(cents / 100.0, 4), "where": where, "region": where, "disk_gb": int(storage) or None,
                        "vram_gb": int(round(ram / 1024.0)) if ram > 512 else (int(ram) or None), "gpu_model": str(model),
                        "node_name": node, "cluster_name": str(_g(n, "cluster_name", "clusterName", default="") or ""),
                        "free_gpus": free})
        out.sort(key=lambda o: (o["dph"], o["id"]))
        return out[:max(0, int(limit))] if limit else out

    # ---- instances
    def instances(self):
        _, d = self.call("GET", "/v1/marketplace/instances")
        if isinstance(d, dict):
            d = _g(d, "instances", "data", default=[])
        return [i for i in d if isinstance(i, dict) and _g(i, "id") is not None] if isinstance(d, list) else []

    @staticmethod
    def _status(inst):
        inner = _g(inst, "instance", default={}) or {}
        st = _g(inner, "status", default=None) if isinstance(inner, dict) else None
        st = st or _g(inst, "status", default="")
        return term_safe(str(st or "")).strip().lower()[:60]

    @staticmethod
    def _node_of(inst):
        inner = _g(inst, "instance", default={}) or {}
        return str(_g(inst, "node_name", "nodeName", default=None) or
                   (_g(inner, "node_name", "nodeName", "node_id", default="") if isinstance(inner, dict) else "") or "")

    def _find(self, iid, listed=None):
        for inst in (self.instances() if listed is None else listed):
            if str(_g(inst, "id")) == str(iid):
                return inst
        return None

    def _new_ids(self, listed, before, node=None):
        """instances listed now that were not there before the create and that no record knows"""
        known = {str(x) for x in self._known()}
        before = {str(x) for x in before}
        new = [i for i in listed if str(i["id"]) not in before and str(i["id"]) not in known
               and self._status(i) not in GONE_STATES]
        if node and len(new) > 1:
            on = [i for i in new if self._node_of(i) == node]
            new = on or new
        return [str(i["id"]) for i in new]

    def rent(self, rec, offer, pub, opts):
        opts = opts or {}
        maxp = opts.get("max_price")
        if maxp is not None and float(offer["dph"]) > float(maxp):
            raise LpError("%s costs $%.3f/h, above your max of $%.3f/h: nothing was rented" % (offer["gpu"], offer["dph"], float(maxp)),
                          code=2)
        cluster, _, node = str(offer["id"]).rpartition("/")
        node = offer.get("node_name") or node
        cluster = offer.get("cluster_name") or cluster
        try:
            before = [str(i["id"]) for i in self.instances()]
        except LpError as e:
            raise LpError("could not list your Hyperbolic instances before renting (%s): nothing was rented" % e,
                          code=getattr(e, "code", 4))
        rec.update({"gpu": offer["gpu"], "dph": offer["dph"], "offer_id": offer["id"], "geo": offer.get("where"),
                    "disk_gb": offer.get("disk_gb"), "provider": self.name, "label": "hyperbolic:%s" % node})
        self._save(rec)
        try:
            self._jset(rec["id"], t=int(self._clock()), node=node, cluster=cluster, before=before, deadline=rec.get("deadline"))
        except LpError as e:
            raise LpError("%s: nothing was rented" % e, code=4)
        body = {"cluster_name": cluster, "node_name": node, "gpu_count": int(offer.get("gpus") or self.gpu_count)}
        if pub:
            body["ssh_public_key"] = pub
        why = "accepted the rental"
        try:
            code, d = self.call("POST", "/v1/marketplace/instances/create", body, ok404=True)
        except LpError as e:
            why = self._rent_error(e, rec, offer, node)
            code, d = 0, {}
        if code == 404:
            self._create_404(rec, offer, node, before, d)
            return
        iid = self._created_id(d)
        if not iid:
            iid = self._settle(rec, node, before)
        if not iid:
            raise MaybeRented("Hyperbolic %s (%s on node %s) but lpc cannot tell which instance it made: one may exist "
                              "and bill. Check app.hyperbolic.xyz > Instances, then run lpc gpu ls (it finds it once listed) "
                              "or lpc gpu stop %s" % (why, offer["gpu"], node, rec.get("id", "")), code=4)
        self._bind(rec, offer, iid)

    def _bind(self, rec, offer, iid):
        rec.update({"provider_id": str(iid), "billing_start": int(self._clock()), "gpu_dph": offer.get("gpu_dph"),
                    "ssh_key_note": KEY_NOTE})
        self._save(rec)                     # the record first: it is what stop/poll use
        try:
            self._jset(rec["id"], provider_id=str(iid))
        except LpError as e:
            sys.stderr.write("lpc: %s (the rental record has the instance id)\n" % e)

    def _create_404(self, rec, offer, node, before, d):
        """create answered 404: the node left the marketplace (OfferTaken) only when the answer says so; a bare 404 means
        the endpoint is not there (wrong base, moved API). Either way look once for a new box before saying nothing was
        rented, so a misrouted answer can never hide a billing instance."""
        iid = self._settle(rec, node, before, tries=1)
        if iid:
            self._bind(rec, offer, iid)
            return
        self._jdrop(rec["id"])
        text = str((d or {}).get("error") or "")
        low = text.lower()
        if any(h in low for h in TAKEN_HINTS) or ("node" in low and ("not found" in low or "does not exist" in low)):
            raise OfferTaken("%s on node %s is no longer on the marketplace: nothing was rented" % (offer["gpu"], node))
        raise LpError("Hyperbolic does not answer at /v1/marketplace/instances/create (HTTP 404, endpoint not found: is "
                      "the API base %s right?): nothing was rented" % self.base, code=4)

    def _settle(self, rec, node, before, tries=3):
        """after a create that named no instance: the one new instance on the account, if exactly one"""
        for i in range(tries):
            try:
                new = self._new_ids(self.instances(), before, node)
            except LpError:
                new = []
            if len(new) == 1:
                return new[0]
            if len(new) > 1:
                return None          # several new boxes (another lpc rented at once): adopt sorts it out, never guess
            if i + 1 < tries:
                self._sleep(min(2.0, self.stop_interval))
        return None

    def _rent_error(self, e, rec, offer, node):
        """sorts a failed create: OfferTaken only when Hyperbolic clearly said the GPU is gone. Returns the 'why' words
        when a box may exist anyway (no answer, or a 5xx a gateway may send after the create went through): the caller
        then looks for the new box, keeps the journal entry and raises MaybeRented if it finds none"""
        http = getattr(e, "http", None) or 0
        low = str(e).lower()
        if not http and getattr(e, "code", 0) == 4:
            return "did not answer the rental call"
        if http in SERVER_UNSURE:
            return "answered the rental call with HTTP %d" % http
        if http == 402 or (400 <= http < 500 and any(h in low for h in ACCOUNT_HINTS)):
            self._jdrop(rec["id"])
            raise LpError("Hyperbolic refused the rental for your account: %s. Nothing was rented; check your balance at "
                          "app.hyperbolic.xyz" % str(e).split(": ", 1)[-1], code=3)
        if http in (409, 410) or (400 <= http < 500 and any(h in low for h in TAKEN_HINTS)):
            self._jdrop(rec["id"])
            raise OfferTaken("%s on node %s was just taken: nothing was rented" % (offer["gpu"], node))
        self._jdrop(rec["id"])
        raise e

    @staticmethod
    def _created_id(d):
        if not isinstance(d, dict):
            return None
        cands = [d]
        for k in ("data", "instance", "result"):
            for c in list(cands):
                if isinstance(c, dict) and isinstance(c.get(k), dict):
                    cands.append(c[k])
        for c in cands:
            v = _g(c, "id", "instance_id", "instanceId", "instance_name", "instanceName")
            if isinstance(v, (str, int)) and str(v).strip():
                return str(v).strip()
        return None

    def ssh_command(self, rec):
        inst = self._find(rec["provider_id"]) if rec.get("provider_id") else None
        cmd = _g(inst, "sshCommand", "ssh_command", default=None) if inst else None
        return term_safe(cmd)[:300] if isinstance(cmd, str) and cmd.strip() else None

    def cost(self, rec, now=None):
        start = rec.get("billing_start") or rec.get("created")
        end = rec.get("ended") or now or self._clock()
        hours = max(0.0, (float(end) - float(start)) / 3600.0) if start else 0.0
        dph = float(rec.get("dph") or 0.0)
        return {"dph": dph, "hours": round(hours, 4), "usd": round(dph * hours, 4)}

    def balance(self):
        _, d = self.call("GET", "/billing/get_current_balance")
        cents = _g(d, "credits", "balance", default=None) if isinstance(d, dict) else None
        if cents is None:
            raise LpError("Hyperbolic did not say your balance", code=4)
        return round(_num(cents) / 100.0, 2)

    def poll(self, rec):
        listed = self.instances()
        inst = self._find(rec["provider_id"], listed)
        st = self._status(inst) if inst else ""
        if inst and st not in GONE_STATES and rec.get("deadline") and self._clock() >= float(rec["deadline"]):
            return self.enforce_deadline(rec)
        if not inst:
            if not rec.get("ready_at") and self._clock() - float(rec.get("billing_start") or 0) < LIST_GRACE_S:
                return {"state": "loading", "msg": "waiting for Hyperbolic to list it", "conn": None}
            return {"state": "gone", "msg": "Hyperbolic no longer lists it", "conn": None}
        if st in GONE_STATES:
            return {"state": "gone", "msg": "Hyperbolic says it is %s" % st, "conn": None}
        if st in ENDING_STATES:
            return {"state": "gone", "msg": "Hyperbolic is terminating it", "conn": None}
        if any(h in st for h in STOPPED_HINTS):
            if rec.get("ready_at"):
                return {"state": "gone", "msg": "the box is %s (lpc gpu stop terminates it)" % st, "conn": None}
            return {"state": "loading", "msg": st, "conn": None}
        if st not in RUNNING:
            return {"state": "loading", "msg": st or "starting", "conn": None}
        conn = parse_ssh(_g(inst, "sshCommand", "ssh_command", default=""))
        if not conn:
            return {"state": "loading", "msg": "waiting for the ssh address", "conn": None}
        return {"state": "running", "msg": "starting ssh", "conn": conn}

    def enforce_deadline(self, rec):
        """past rec["deadline"]: terminate now (the proven way to end the bill); raises when Hyperbolic will not"""
        try:
            self.stop(rec)
        except LpError as e:
            raise LpError("the deadline for %s has passed but Hyperbolic did not terminate it (%s): it may still bill; "
                          "run lpc gpu stop %s" % (rec.get("id"), e, rec.get("id")), code=getattr(e, "code", 4) or 4)
        rec["ended"] = int(self._clock())
        rec["end_reason"] = "deadline"
        c = self.cost(rec)
        self._save(rec)
        return {"state": "gone", "msg": "deadline reached: lpc terminated it ($%.2f so far)" % c["usd"], "conn": None}

    def after_ssh(self, rec, run):
        if not rec.get("deadline"):
            return
        secs = max(60, int(rec["deadline"]) - int(self._clock()))
        p = run(DEADLINE_GUARD.replace("SECS", str(secs)))
        if "guard-ok" not in (getattr(p, "stdout", None) or ""):
            # the session (lp.gpurent.session.start) stops the box on this error; say what to do if that fails too
            raise LpError("the deadline power-off could not start on Hyperbolic instance %s, so lpc stops it (if it is "
                          "still listed afterwards, run lpc gpu stop %s)" % (rec.get("provider_id"), rec.get("id", "")))
        rec["guard"] = "deadline-poweroff"

    def gone(self, rec):
        """True only from a list call that really answered (instances() raises on any HTTP error, 404 included)"""
        inst = self._find(rec["provider_id"])
        return not inst or self._status(inst) in GONE_STATES

    def stop(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return
        try:
            self.call("POST", "/v1/marketplace/instances/terminate", {"id": iid}, ok404=True)   # 404: already gone
        except LpError as e:
            try:
                gone = self.gone(rec)
            except LpError:
                gone = False
            if not gone:
                raise LpError("Hyperbolic did not terminate instance %s (%s); run lpc gpu stop %s again"
                              % (iid, e, rec.get("id", iid)), code=getattr(e, "code", 4) or 4)
            self._jdrop(rec.get("id", ""))
            return
        for i in range(max(1, int(self.stop_tries))):
            if self.gone(rec):
                self._jdrop(rec.get("id", ""))
                return
            if i + 1 < self.stop_tries:
                self._sleep(self.stop_interval)
        raise LpError("instance %s is still listed on Hyperbolic after terminate; run lpc gpu stop %s again"
                      % (iid, rec.get("id", iid)), code=4)

    def adopt(self):
        """instances this computer rented (rent journal) that no record knows: a crash between rent and save, or a
        MaybeRented create that did make a box"""
        notes = []
        list_t = int(self._clock())
        try:
            listed = self.instances()
        except LpError as e:
            return ["hyperbolic list failed: %s" % str(e)[:120]]
        with self._Lock(self.journal_path):        # another lpc may rent/adopt at once: read-modify-write under the lock
            return self._adopt_locked(listed, list_t, notes)

    def _adopt_locked(self, listed, list_t, notes):
        journal = self._jread()
        known = {str(x) for x in self._known()}
        now = int(self._clock())
        claimed = set()
        changed = False
        for rid, e in sorted(journal.items(), key=lambda kv: kv[1].get("t", 0) if isinstance(kv[1], dict) else 0):
            if not isinstance(e, dict) or not re.fullmatch(r"gpu-[A-Za-z0-9_-]+", str(rid)):
                journal.pop(rid, None)
                changed = True
                continue
            if int(e.get("t") or 0) > list_t:
                continue                        # written after our list call (a rent in progress): not ours to judge
            pid = e.get("provider_id")
            if pid:
                inst = self._find(pid, listed)
                if not inst or self._status(inst) in GONE_STATES:
                    journal.pop(rid, None)      # ended: nothing left to find
                    changed = True
                    continue
            else:
                new = [x for x in self._new_ids(listed, e.get("before") or [], e.get("node")) if x not in claimed]
                if len(new) != 1:
                    if now - int(e.get("t") or 0) > JOURNAL_TTL_S:
                        journal.pop(rid, None)
                        changed = True
                    elif len(new) > 1:
                        notes.append("hyperbolic: %d new instances could be %s; check app.hyperbolic.xyz" % (len(new), rid))
                    continue
                pid = new[0]
                inst = self._find(pid, listed)
                e["provider_id"] = pid
                changed = True
            pid = str(pid)
            claimed.add(pid)
            if pid in known:
                continue
            try:
                got = self._load(rid)
                if not isinstance(got, dict) or got.get("id") != rid:
                    raise LpError("no record %s" % rid)
                if got.get("provider") and got.get("provider") != self.name:
                    continue
                rec = dict(got)
            except LpError:
                rec = {"id": rid, "lpc": True, "provider": self.name, "created": int(e.get("t") or now),
                       "deadline": e.get("deadline")}
            inner = _g(inst, "instance", default={}) or {}
            cents = _num(_g(_g(_g(inner, "pricing", default={}) or {}, "price", default={}) or {}, "amount"), 0)
            dph = round(cents / 100.0 * max(1, int(_num(_g(inner, "gpu_count", "gpuCount"), 1))), 4) if cents else 0.0
            rec.update({"provider": self.name, "provider_id": pid, "state": "running",
                        "label": rec.get("label") or "hyperbolic:%s" % (e.get("node") or ""),
                        "dph": dph or rec.get("dph") or 0.0,
                        "billing_start": rec.get("billing_start") or int(e.get("t") or now),
                        "deadline": rec.get("deadline") or e.get("deadline"), "end_reason": None, "ended": None})
            if not rec.get("dph"):
                rec["dph_unknown"] = True       # the cap and ledger must not read 0 as free
            self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (hyperbolic %s) that this computer rented and lost track of" % (rid, term_safe(pid)))
        if changed:
            self._jwrite(journal)
        return notes


# ------------------------------------------------------------ read-only CLI (agent-friendly; never rents or stops)
def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lp.gpuprov.hyperbolic", description="Hyperbolic GPUs with your own key (read-only)")
    ap.add_argument("cmd", choices=["ready", "offers", "balance", "ls"])
    ap.add_argument("gpu", nargs="?", default="any")
    ap.add_argument("--disk", type=int, default=0)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--json", action="store_true")
    want_json = "--json" in (sys.argv[1:] if argv is None else argv)

    def usage_error(msg):
        if want_json:
            print(json.dumps({"provider": "hyperbolic", "error": "usage: %s" % msg, "code": 2}))
        else:
            ap.print_usage(sys.stderr)
            sys.stderr.write("%s: error: %s\n" % (ap.prog, msg))
        sys.exit(2)

    ap.error = usage_error
    a = ap.parse_args(argv)
    p = HyperbolicRental()
    try:
        if a.cmd == "ready":
            ok, why = p.ready()
            if a.json:
                print(json.dumps({"provider": p.name, "ready": ok, "why": why}))
            else:
                print("Hyperbolic: ready" if ok else "Hyperbolic: %s" % why)
            return 0 if ok else 2
        if a.cmd == "balance":
            usd = p.balance()
            print(json.dumps({"provider": p.name, "balance_usd": usd}) if a.json else "Hyperbolic balance: $%.2f" % usd)
            return 0
        if a.cmd == "ls":
            rows = [{"id": term_safe(i["id"]), "status": p._status(i),
                     "ssh": term_safe(_g(i, "sshCommand", "ssh_command", default="") or "")} for i in p.instances()]
            if a.json:
                print(json.dumps({"provider": p.name, "instances": rows}))
            else:
                if not rows:
                    print("no Hyperbolic instances")
                for r in rows:
                    print("%-24s %-12s %s" % (r["id"], r["status"], r["ssh"]))
            return 0
        rows = p.offers(a.gpu, disk_gb=a.disk, limit=a.limit)
        if a.json:
            print(json.dumps({"provider": p.name, "gpu": a.gpu, "offers": rows}))
        else:
            if not rows:
                print("no Hyperbolic offers for %s" % a.gpu)
            for o in rows:
                print("%-44s $%.3f/h  %s" % (o["id"], o["dph"], o["where"]))
        return 0
    except LpError as e:
        if a.json:
            print(json.dumps({"provider": p.name, "error": str(e), "code": e.code}))
        else:
            sys.stderr.write("lpc: %s\n" % e)
        return e.code or 1


if __name__ == "__main__":
    sys.exit(main())
