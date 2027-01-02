"""Paperspace (DigitalOcean) GPU machines with the user's own API key, duck-typed to lp.gpurent.providers.RentalProvider.

    p = PaperspaceRental(save=records.save)   # key from PAPERSPACE_API_KEY; M5 passes key=<getter> (vault placeholder via keyd)
    p.ready()                          -> (True, "") or (False, how to add the key)
    p.verify()                         -> asks Paperspace whether the key works: (True, "") / (False, why); raises when down
    p.offers(gpu, disk_gb, limit)      -> [offer dict], cheapest first; dph = machine type list price + disk, only types
                                          Paperspace says are available in that region right now
    p.rent(rec, offer, pub, opts)      -> spend guard (lp.machine.policy.check_rent: --max-price, daily cap) over
                                          guard_hours(hours) = the auto-shutdown the box gets (rounded UP to 1/8/24/168 h,
                                          so --hours 1.5 is checked as 8 h), then a machine
                                          named "lpc-<rec id>.o<owner>.d<deadline>.c<created>"; rec["provider_id"] set.
                                          Refuses to rent without a save hook or without opts max_price + hours.
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg", "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)              -> nothing (the guard is Paperspace's own auto-shutdown, set at create)
    p.stop(rec)                        -> DELETEs the machine (disk included); returns only once Paperspace no longer has it.
                                          A record with a label but no provider_id (RentUnknown) is looked up by name;
                                          raises when Paperspace cannot be asked (never a false success)
    p.gone(rec)                        -> True once Paperspace answers 404 for it
    p.sweep()                          -> deletes lpc machines past their deadline (this computer's at once, other
                                          computers' after DEADLINE_GRACE), and lpc machines that are powered off
    p.adopt()                          -> sweep, then this computer's lpc machines that no record knows go back to save

API: Paperspace public API v1 (https://api.paperspace.com/v1, Authorization: Bearer <key>). Calls used:
    GET  /auth/session                                   verify()
    GET  /machines/availability?machineType=&region=     offers (op "offers")
    GET  /startup-scripts, POST /startup-scripts         the ssh public key goes onto the box through a startup script
    POST /machines                                       rent (op "create")
    GET  /machines/<id>                                  poll / gone (op "get"); 404 = gone
    GET  /machines?limit=&after=                         sweep / adopt / lost-create lookup (op "list", paged)
    DELETE /machines/<id>                                stop (op "destroy")
The real API has not been called from this branch (no rentals, no spend): machine type ids, the template id and list
prices are in CATALOG / DEFAULT_TEMPLATE and can be replaced without a release (LP_GPUPROV_PAPERSPACE_CATALOG = a JSON
file, LP_GPUPROV_PAPERSPACE_TEMPLATE, or opts["template"]). Paperspace's API has no price endpoint: dph is the list price
lpc knows, the spend guard checks that. Base URL: LP_GPUPROV_PAPERSPACE_BASE (tests point it at a fake); plain http only
for localhost, so the key never travels in cleartext; redirects are never followed (they would carry the key elsewhere).
The ssh-key startup scripts (lpc-key-<hash>) stay in the account and are reused by key content; they cost nothing.
Availability calls of offers() run in parallel (AVAIL_WORKERS).

Billing and stop: a Paperspace machine that is only powered off still bills its disk, so stop() DELETEs it and waits until
Paperspace no longer has it (raises otherwise, with "run lpc gpu stop <id> again"). At create lpc turns on Paperspace's
auto-shutdown (force, smallest allowed timeout >= the rental hours): the GPU stops billing even if this computer is off.
poll/sweep delete a powered-off lpc machine (disk) and report "gone" only once Paperspace took the DELETE.

Lost creates: if POST /machines fails in a way that is not "no capacity" (timeout, 5xx, an answer without an id), the
machine is looked up by its name; when found the rent carries on. When Paperspace cannot be asked or does not list it
yet (its list can lag), RentUnknown (code 12) is raised: the machine MAY bill; adopt() finds it later and merges it back into the record (also into a record M5 already
marked failed).

Errors are LpError with lp/lpc/out.py exit codes: 2 usage, 7 limit (above --max-price, daily cap, 402/429), 9 no key,
12 network (Paperspace down or nonsense), 13 forbidden (key refused). Provider text is scrubbed of the key (raw, Bearer,
pieces) and of terminal escapes (util.term_safe) before it is raised, noted or saved. The key is read through the getter
on each call and never stored on the object.

Read-only CLI for agents and checks (never rents):
    python -m lp.gpuprov.paperspace ready|offers [GPU] [--disk GB] [--limit N] [--offline] [--json]

WIRING (not done here: lp/gpuprov/bridge.py and lp/gpurent/providers.py belong to M5/M17; the lead or M5 adds):
  * lp/gpurent/providers.py  ORDER = ("vast", "runpod", "lambda", "tensordock", "paperspace", "modal", "pool")
  * lp/gpuprov/bridge.py     SPECS["paperspace"] = {"module": "paperspace", "cls": "PaperspaceRental",
        "title": "Paperspace (your key)", "env": ("PAPERSPACE_API_KEY",), "hosts": ["api.paperspace.com"],
        "url": "https://console.paperspace.com/account/api", "check": "https://api.paperspace.com/v1/auth/session",
        "idle_stop": False, "stop_text": STOP_TEXT}
    build_inner: the default branch fits (key, base, save, load, known_ids, owner_id); also pass log=_log,
    policy_check=_policy, offer_taken=OfferTaken. m5_code: use the RunPod table ({2: USAGE, 7: LIMIT, 9: NO_KEY,
    12: NETWORK, 13: FORBIDDEN}); RentUnknown (code 12) is a may-exist rent like RunPod's.
  * lpc connect paperspace   CONNECT_SPEC below (env PAPERSPACE_API_KEY, vault name, check URL).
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
from concurrent.futures import ThreadPoolExecutor

from .. import util
from ..util import LpError, scrub_keys, term_safe

DEFAULT_BASE = "https://api.paperspace.com/v1"
KEY_ENV = "PAPERSPACE_API_KEY"
BASE_ENV = "LP_GPUPROV_PAPERSPACE_BASE"
CATALOG_ENV = "LP_GPUPROV_PAPERSPACE_CATALOG"
TEMPLATE_ENV = "LP_GPUPROV_PAPERSPACE_TEMPLATE"
DEFAULT_TEMPLATE = "t0nspur5"           # "ML-in-a-Box" Ubuntu 22.04; check before the first real rental
SSH_USER = "paperspace"
NAME_PREFIX = "lpc-"
NAME_MAX = 64
NAME_RE = re.compile(r"^lpc-(.+?)\.o([0-9a-f]{12})\.d(\d{9,11})(?:\.c(\d{9,11}))?$")
REC_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
ANY_GPU = ("", "any", "gpu", "cheapest")
REGIONS = ("ny2", "ca1", "ams1")
DISK_SIZES = (50, 100, 250, 500, 1000, 2000)    # GB sizes Paperspace accepts
DISK_USD_PER_GB_MONTH = 0.10
HOURS_PER_MONTH = 730.0
SHUTDOWN_HOURS = (1, 8, 24, 168)                # auto-shutdown timeouts Paperspace accepts
LOADING_STATES = ("provisioning", "starting", "restarting", "serviceready", "upgrading", "stopping")
DEADLINE_GRACE = 600
OFF_GRACE = 600                 # a machine powered off this long after its creation is not still booting
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
LIST_PAGES = 20
AVAIL_WORKERS = 8                # availability calls run in parallel (10 types x 3 regions)
TAKEN_HINTS = ("capacity", "not available", "unavailable", "out of stock", "sold out", "no machines available")

KEY_HELP = ("no Paperspace key yet: lpc connect paperspace (stored in your local vault, never printed), "
            "or set %s (console.paperspace.com > Team settings > API keys)" % KEY_ENV)

# lp/lpc/out.py EXIT codes (numbers only: this module must import without lp.lpc)
EXIT_USAGE, EXIT_LIMIT, EXIT_NO_KEY, EXIT_NETWORK, EXIT_FORBIDDEN = 2, 7, 9, 12, 13

# Paperspace list prices ($/h, on-demand). Paperspace has no price API: replace with LP_GPUPROV_PAPERSPACE_CATALOG.
CATALOG = (
    {"id": "P4000", "gpu": "Quadro P4000", "dph": 0.51, "vram_gb": 8, "gpus": 1},
    {"id": "RTX4000", "gpu": "Quadro RTX 4000", "dph": 0.56, "vram_gb": 8, "gpus": 1},
    {"id": "A4000", "gpu": "RTX A4000", "dph": 0.76, "vram_gb": 16, "gpus": 1},
    {"id": "RTX5000", "gpu": "Quadro RTX 5000", "dph": 0.82, "vram_gb": 16, "gpus": 1},
    {"id": "A5000", "gpu": "RTX A5000", "dph": 1.38, "vram_gb": 24, "gpus": 1},
    {"id": "A6000", "gpu": "RTX A6000", "dph": 1.89, "vram_gb": 48, "gpus": 1},
    {"id": "V100-32G", "gpu": "V100 32GB", "dph": 2.30, "vram_gb": 32, "gpus": 1},
    {"id": "A100", "gpu": "A100 40GB", "dph": 3.09, "vram_gb": 40, "gpus": 1},
    {"id": "A100-80G", "gpu": "A100 80GB", "dph": 3.18, "vram_gb": 80, "gpus": 1},
    {"id": "H100", "gpu": "H100 80GB", "dph": 5.95, "vram_gb": 80, "gpus": 1},
)

CONNECT_SPEC = {"name": KEY_ENV, "hosts": ["api.paperspace.com"], "url": "https://console.paperspace.com/account/api",
                "check": DEFAULT_BASE + "/auth/session"}
STOP_TEXT = ("Paperspace powers the machine off at most %(hours)g h after start (auto-shutdown); lpc deletes it (disk "
             "included) at %(at)s the next time lpc gpu runs here, and the disk bills until then%(idle)s")


class PaperspaceError(LpError):
    """an answer from Paperspace that is not a success (text already scrubbed of the key)"""

    def __init__(self, msg, http=None, code=EXIT_NETWORK):
        super().__init__(msg, code=code)
        self.http = http


class OfferTaken(LpError):
    """no machine of that type free in that region at create time: nothing was rented, try the next offer.
    rent() raises a subclass of this AND of lp.gpurent.providers.OfferTaken (or offer_taken=) when that exists."""
    offer_taken = True


class RentUnknown(LpError):
    """the create call failed and Paperspace could not be asked whether a machine started: it MAY bill (adopt finds it)"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """never follow a redirect: it would carry the Authorization header to another (maybe plain http) address"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _open(req, timeout=None):
    return _OPENER.open(req, timeout=timeout)


_TAKEN = {}


def _taken_class(base=None):
    if base is None:
        try:
            from ..gpurent.providers import OfferTaken as base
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
    return [w for w in re.split(r"[^a-z0-9]+", str(s or "").lower()) if w and w not in ("nvidia", "geforce", "quadro")]


def _tokens(*fields):
    have = set()
    for f in fields:
        t = _words(f)
        have |= set(t) | {a + b for a, b in zip(t, t[1:])}
    return have


def gpu_matches(gpu, *fields):
    """every word of the request is a word (or two neighbouring words joined) of the type's id/label:
    A100 matches 'A100 40GB' and 'A100-80G'; A10 does not match A100; 'RTX4000' matches 'Quadro RTX 4000';
    'A6000' matches 'RTX A6000'; 'RTX4090' matches 'RTX 4090' only"""
    want = _words(gpu)
    have = _tokens(*fields)
    return bool(want) and all(w in have for w in want)


def disk_size(gb):
    gb = int(gb or 50)
    for s in DISK_SIZES:
        if s >= gb:
            return s
    return DISK_SIZES[-1]


def guard_hours(hours):
    """hours the spend guard must allow: the GPU can run until Paperspace's auto-shutdown, which is rounded UP to an
    allowed timeout (1.5 h -> 8 h), when this computer is off or lpc does not run after the deadline"""
    return max(float(hours), float(shutdown_hours(hours)))


def shutdown_hours(hours):
    for h in SHUTDOWN_HOURS:
        if h >= float(hours):
            return h
    return SHUTDOWN_HOURS[-1]


def make_name(rec, owner):
    name = "%s%s.o%s.d%d.c%d" % (NAME_PREFIX, rec["id"], owner, int(rec["deadline"]), int(rec["created"]))
    if len(name) > NAME_MAX:
        name = "%s%s.o%s.d%d" % (NAME_PREFIX, rec["id"], owner, int(rec["deadline"]))
    if len(name) > NAME_MAX:
        raise LpError("record id %s is too long for a Paperspace machine name" % rec["id"], code=EXIT_USAGE)
    return name


def parse_name(name):
    """(record id, owner, deadline, created or None), or None for a machine lpc did not name"""
    m = NAME_RE.match(name) if isinstance(name, str) else None
    if not m or not REC_ID_RE.match(m.group(1)):
        return None
    return m.group(1), m.group(2), int(m.group(3)), int(m.group(4)) if m.group(4) else None


def _safe(text, n=300):
    return term_safe(text)[:n]


def _num(v, cast=float, default=None):
    try:
        return cast(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _blob(pub):
    parts = str(pub or "").split()
    return " ".join(parts[:2])


def _load_catalog():
    p = os.environ.get(CATALOG_ENV)
    if not p:
        return CATALOG
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        raise LpError("%s: cannot read %s (%s)" % (CATALOG_ENV, _safe(p, 200), _safe(e, 120)), code=EXIT_USAGE)
    if not isinstance(d, list):
        raise LpError("%s: %s must hold a JSON list of machine types, not %s" % (CATALOG_ENV, _safe(p, 200),
                                                                                type(d).__name__), code=EXIT_USAGE)
    return d


def _clean_catalog(cat):
    out = []
    for c in cat if isinstance(cat, (list, tuple)) else ():
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or not re.match(r"^[A-Za-z0-9_.\-]{1,40}$", c["id"]):
            continue
        dph = _num(c.get("dph"))
        if dph is None or dph <= 0 or dph != dph:
            continue                    # free or unknown price: never offered (the spend guard needs a real price)
        regs = c.get("regions") if isinstance(c.get("regions"), (list, tuple)) else REGIONS
        regs = [r for r in regs if isinstance(r, str) and re.match(r"^[a-z0-9\-]{1,20}$", r)]
        out.append({"id": c["id"], "gpu": _safe(c.get("gpu") or c["id"], 60), "dph": float(dph),
                    "vram_gb": _num(c.get("vram_gb"), int), "gpus": _num(c.get("gpus"), int, 1) or 1, "regions": regs})
    return out


def _default_say(m):
    err = sys.stderr
    if err is None:
        return
    try:
        err.write("lpc: %s\n" % term_safe(m))
    except Exception:
        pass


def _default_policy(dph, max_price, hours):
    from ..machine import policy
    return policy.check_rent(dph, max_price, hours, credit=None)     # no balance API used: cap and price only


def _default_owner():
    from ..machine import store
    return store.owner_id()


def _default_known():
    from ..machine import store
    return [r.get("provider_id") for r in store.all_records() if r.get("provider") == "paperspace" and r.get("provider_id")]


def _default_load(mid):
    try:
        from ..machine import store
        rec = store.load(mid)
        return rec if isinstance(rec, dict) and rec.get("id") == mid else None
    except Exception:
        return None


def _default_log(ev):
    try:
        from ..machine import store
        store.log_event(ev)
    except Exception:
        pass


def _fit_hours(hours):
    """the largest auto-shutdown timeout not above `hours` (at least the smallest one)"""
    fit = [h for h in SHUTDOWN_HOURS if h <= float(hours)]
    return fit[-1] if fit else SHUTDOWN_HOURS[0]


def guard_note(idle_minutes, deadline_hhmm, hours):
    """what M5 shows for Paperspace instead of Vast's on-box 'auto-stop after N min idle'"""
    idle = (" Idle auto-stop (%d min) is not available on Paperspace." % idle_minutes) if idle_minutes else ""
    return STOP_TEXT % {"hours": shutdown_hours(hours), "at": deadline_hhmm, "idle": "." + idle if idle else ""}


class PaperspaceRental:
    name = "paperspace"
    title = "Paperspace (your key)"
    idle_stop = False
    box_guard = "auto-shutdown"       # Paperspace powers the machine off; lpc deletes it (disk bills until then)
    urlopen = None                    # lp.gpuprov.bridge sets keyd's proxy opener for a vault key (placeholder)

    def __init__(self, key=None, base=None, save=None, load=None, known_ids=None, owner_id=None, log=None,
                 policy_check=None, offer_taken=None, catalog=None, template=None, say=None, sleep=time.sleep,
                 clock=time.monotonic, now=None, stop_timeout=300, stop_step=5, timeout=20):
        self._key = key or env_key           # a getter; the value itself is never kept on the object
        self._base = base
        self._save = save                    # REQUIRED to rent: M5 passes records.save
        self._load = load or _default_load
        self._known = known_ids or _default_known
        self._owner = owner_id or _default_owner
        self._log = log or _default_log
        self._policy = policy_check or _default_policy
        self._offer_taken = offer_taken
        self._catalog = catalog
        self._template = template
        self._say = say or _default_say
        self._sleep, self._clock = sleep, clock
        self._now = now or util.now
        self.stop_timeout, self.stop_step, self.timeout = stop_timeout, stop_step, timeout
        self.notes = []
        self.adopted = []

    def __repr__(self):
        return "<PaperspaceRental base=%s>" % self.base

    # ------------------------------------------------------------------ http
    @property
    def base(self):
        return (self._base or os.environ.get(BASE_ENV) or DEFAULT_BASE).rstrip("/")

    def _secret(self):
        try:
            return self._key() or None
        except Exception:
            return None

    def _base_problem(self):
        u = urllib.parse.urlsplit(self.base)
        if u.scheme == "https" and u.hostname:
            return None
        if u.scheme == "http" and (u.hostname or "") in LOCAL_HOSTS:
            return None
        return "%s must be https:// (plain http only for localhost), so the key never travels in cleartext" % BASE_ENV

    def _scrub(self, text, k=None):
        s = term_safe(text if text is not None else "")
        k = k or self._secret()
        if k:
            s = s.replace(k, "***")
        return scrub_keys(s, k)[:300]

    def _call(self, method, path, body=None, query=None):
        bad = self._base_problem()
        if bad:
            raise PaperspaceError(bad, code=EXIT_USAGE)
        k = self._secret()
        if not k:
            raise PaperspaceError(KEY_HELP, code=EXIT_NO_KEY)
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": "Bearer " + k, "Accept": "application/json",
                                              "Content-Type": "application/json", "User-Agent": "lpc-gpuprov"})
        try:
            with (self.urlopen or _open)(req, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            try:
                d = json.loads(detail)
                msg = d.get("message") or d.get("error") if isinstance(d, dict) else None
                if isinstance(msg, dict):
                    msg = msg.get("message")
            except ValueError:
                msg = None
            msg = self._scrub(msg or detail or ("HTTP %s" % e.code), k)
            if e.code in (401, 403):
                raise PaperspaceError("Paperspace refused the key (HTTP %d): check it at console.paperspace.com > API "
                                      "keys, then lpc connect paperspace" % e.code, http=e.code, code=EXIT_FORBIDDEN)
            if 300 <= e.code < 400:
                raise PaperspaceError("Paperspace answered a redirect (HTTP %d); lpc does not follow redirects, so the key "
                                      "stays with %s" % (e.code, urllib.parse.urlsplit(self.base).hostname), http=e.code,
                                      code=EXIT_NETWORK)
            if e.code in (402, 429):
                raise PaperspaceError("Paperspace: %s (HTTP %d)" % (msg, e.code), http=e.code, code=EXIT_LIMIT)
            raise PaperspaceError("Paperspace answered HTTP %d: %s" % (e.code, msg), http=e.code,
                                  code=EXIT_NETWORK if e.code >= 500 else 1)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            raise PaperspaceError("Paperspace does not answer (%s)" % self._scrub(getattr(e, "reason", None) or
                                                                                 type(e).__name__, k))
        try:
            d = json.loads(raw.decode("utf-8") if raw else "{}")
        except ValueError:
            raise PaperspaceError("Paperspace answered something that is not JSON (%s %s)" % (method, path.split("?")[0]))
        if not isinstance(d, dict):
            raise PaperspaceError("Paperspace answered in a shape lpc does not know (%s %s)" % (method, path.split("?")[0]))
        return d

    @staticmethod
    def _machine(d):
        """a machine object out of {"data": m} or m itself; {} when there is none"""
        m = d.get("data") if isinstance(d.get("data"), dict) else d
        return m if isinstance(m, dict) and m.get("id") else {}

    def _list(self):
        """{id: machine} for every machine on the key (paged); raises PaperspaceError"""
        out, after = {}, None
        for _ in range(LIST_PAGES):
            q = {"limit": 100}
            if after:
                q["after"] = after
            d = self._call("GET", "/machines", query=q)
            items = d.get("items")
            if not isinstance(items, list):
                raise PaperspaceError("Paperspace answered in a shape lpc does not know (GET /machines)")
            for m in items:
                if isinstance(m, dict) and m.get("id"):
                    out[str(m["id"])] = m
            after = d.get("nextPage") if d.get("hasMore") else None
            if not after:
                return out
        raise PaperspaceError("Paperspace lists more than %d pages of machines; lpc stops reading there" % LIST_PAGES)

    def _get(self, mid):
        try:
            return self._machine(self._call("GET", "/machines/%s" % urllib.parse.quote(str(mid), safe=""))) or None
        except PaperspaceError as e:
            if e.http == 404:
                return None
            raise

    def _delete(self, mid):
        """True when Paperspace took the DELETE or no longer has the machine"""
        try:
            self._call("DELETE", "/machines/%s" % urllib.parse.quote(str(mid), safe=""))
        except PaperspaceError as e:
            if e.http == 404:
                return True
            raise
        return True

    # ------------------------------------------------------------------ RentalProvider
    def ready(self):
        bad = self._base_problem()
        if bad:
            return False, bad
        if self._secret():
            return True, ""
        return False, KEY_HELP

    def verify(self):
        """(True, "") when Paperspace accepts the key, (False, why) when it refuses it or none is set; raises LpError
        (code 12) when Paperspace does not answer"""
        ok, why = self.ready()
        if not ok:
            return ok, why
        try:
            self._call("GET", "/auth/session")
        except PaperspaceError as e:
            if e.code == EXIT_FORBIDDEN:
                return False, str(e)
            raise
        return True, ""

    def catalog(self):
        return _clean_catalog(self._catalog if self._catalog is not None else _load_catalog())

    def _available(self, mtype, region):
        d = self._call("GET", "/machines/availability", query={"machineType": mtype, "region": region})
        if not isinstance(d.get("available"), bool):
            raise PaperspaceError("Paperspace answered in a shape lpc does not know (availability of %s)" % mtype)
        return d["available"]

    def offers(self, gpu, disk_gb=50, limit=5):
        self.notes = []
        any_gpu = str(gpu or "").strip().lower() in ANY_GPU
        disk = disk_size(disk_gb)
        disk_dph = disk * DISK_USD_PER_GB_MONTH / HOURS_PER_MONTH
        out, none_free = [], []
        cat = [c for c in self.catalog() if any_gpu or gpu_matches(gpu, c["id"], c["gpu"])]
        pairs = [(c["id"], r) for c in cat for r in c["regions"]]
        avail = {}
        if pairs:
            with ThreadPoolExecutor(max_workers=min(AVAIL_WORKERS, len(pairs))) as ex:
                for pair, ok in zip(pairs, ex.map(lambda pr: self._available(*pr), pairs)):   # any failure raises
                    avail[pair] = ok
        for c in cat:
            free = [r for r in c["regions"] if avail.get((c["id"], r))]
            if not free:
                none_free.append(c["id"])
                continue
            out.append({"provider": self.name, "id": c["id"], "gpu": c["gpu"], "gpus": c["gpus"],
                        "dph": round(c["dph"] + disk_dph, 4), "gpu_dph": c["dph"], "region": free[0], "regions": free,
                        "where": "Paperspace %s" % free[0], "disk_gb": disk, "vram_gb": c["vram_gb"], "reliability": None})
        out.sort(key=lambda o: (o["dph"], o["id"]))
        if none_free:
            note = "Paperspace has no free %s right now (skipped)" % ", ".join(sorted(none_free))
            self.notes.append(note)
            self._say(note)
        return out if limit is None else out[:max(0, int(limit))]

    def _script(self, pub, rec_id):
        """id of a startup script that puts `pub` into ~paperspace/.ssh/authorized_keys (reused by content)"""
        blob = _blob(pub)
        if not re.match(r"^(ssh-(ed25519|rsa)|ecdsa-sha2-nistp\d+) [A-Za-z0-9+/=]+$", blob):
            raise LpError("no usable ssh public key to give Paperspace; nothing was rented", code=EXIT_USAGE)
        name = "lpc-key-%s" % hashlib.sha256(blob.encode()).hexdigest()[:12]
        d = self._call("GET", "/startup-scripts", query={"name": name})
        for s in d.get("items") if isinstance(d.get("items"), list) else []:
            if isinstance(s, dict) and s.get("name") == name and s.get("id"):
                return str(s["id"])
        script = ("#!/bin/sh\nu=%s\nh=$(getent passwd $u | cut -d: -f6)\n[ -n \"$h\" ] || h=/home/$u\n"
                  "mkdir -p \"$h/.ssh\"\ngrep -qxF '%s' \"$h/.ssh/authorized_keys\" 2>/dev/null || "
                  "echo '%s' >> \"$h/.ssh/authorized_keys\"\nchown -R $u \"$h/.ssh\"; chmod 700 \"$h/.ssh\"; "
                  "chmod 600 \"$h/.ssh/authorized_keys\"\n" % (SSH_USER, blob, blob))
        s = self._machine(self._call("POST", "/startup-scripts", {"name": name, "script": script, "isRunOnce": False,
                                                                  "isEnabled": True}))
        if not s:
            raise PaperspaceError("Paperspace did not create the ssh key startup script; nothing was rented")
        return str(s["id"])

    def rent(self, rec, offer, pub, opts):
        if self._save is None:
            raise LpError("Paperspace rental needs a save hook (records.save): without it a machine could bill with "
                          "nothing tracking it, so nothing was rented", code=EXIT_USAGE)
        opts = opts or {}
        if opts.get("max_price") is None or not opts.get("hours"):
            raise LpError("Paperspace rental needs opts max_price and hours (the spend guard checks both); nothing was "
                          "rented", code=EXIT_USAGE)
        hours = float(opts["hours"])
        if not hours > 0:
            raise LpError("Paperspace rental needs hours > 0; nothing was rented", code=EXIT_USAGE)
        billed = guard_hours(hours)          # the GPU may run until the (rounded up) auto-shutdown: guard all of it
        try:
            decision = self._policy(offer["dph"], float(opts["max_price"]), billed)
        except LpError as e:
            more = (" (Paperspace's auto-shutdown only allows %s h, so %g h may bill up to %g h: the spend guard "
                    "checks %g h; pick --hours %g to match)" % ("/".join(str(h) for h in SHUTDOWN_HOURS), hours,
                                                                   billed, billed, _fit_hours(hours))
                    if billed > hours else "")
            raise LpError("%s%s; nothing was rented" % (e, more), code=EXIT_LIMIT)
        region = offer.get("region") or (offer.get("regions") or [None])[0]
        if not region:
            raise _taken_class(self._offer_taken)("%s has no region with a free machine" % offer.get("id"))
        now = self._now()
        rec.setdefault("created", now)
        if not rec.get("deadline"):
            rec["deadline"] = int(now + hours * 3600)
        rec.setdefault("max_hours", hours)
        label = make_name(rec, self._owner())
        script_id = self._script(pub, rec["id"])
        template = opts.get("template") or self._template or os.environ.get(TEMPLATE_ENV) or DEFAULT_TEMPLATE
        disk = disk_size(offer.get("disk_gb") or opts.get("disk_gb"))
        rec.update({"provider": self.name, "gpu": offer.get("gpu"), "dph": offer.get("dph"), "offer_id": offer["id"],
                    "geo": offer.get("where"), "region": region, "disk_gb": disk, "label": label,
                    "box_guard": self.box_guard, "auto_shutdown_h": shutdown_hours(hours), "guard_hours": billed})
        self._save(rec)
        body = {"name": label, "machineType": offer["id"], "templateId": template, "region": region, "diskSize": disk,
                "publicIpType": "dynamic", "startOnCreate": True, "startupScriptId": script_id,
                "autoShutdownEnabled": True, "autoShutdownTimeout": shutdown_hours(hours), "autoShutdownForce": True,
                "takeInitialSnapshot": False}
        try:
            m = self._machine(self._call("POST", "/machines", body))
        except PaperspaceError as e:
            low = str(e).lower()
            if e.http in (400, 409, 422) and any(h in low for h in TAKEN_HINTS):
                raise _taken_class(self._offer_taken)("Paperspace has no %s free in %s right now: nothing was rented"
                                                      % (offer["id"], region))
            if e.code in (EXIT_FORBIDDEN, EXIT_NO_KEY, EXIT_LIMIT, EXIT_USAGE):
                raise
            if e.http and e.http < 500:
                raise PaperspaceError("%s; nothing was rented" % e, http=e.http, code=e.code)
            m = self._find_by_name(label, e)        # timeout / 5xx: Paperspace may have made it anyway
        if not m:
            m = self._find_by_name(label, PaperspaceError("Paperspace answered the create without a machine id"),
                                   must=True)
        rec.update({"provider_id": str(m["id"]), "billing_start": util.now()})
        self._save(rec)
        self._log({"event": "rent", "id": rec["id"], "provider": self.name, "provider_id": rec["provider_id"],
                   "gpu": rec["gpu"], "dph": rec["dph"], "max_hours": hours, "guard_hours": billed,
                   "auto_shutdown_h": shutdown_hours(hours), "deadline": rec["deadline"],
                   "geo": rec.get("geo"), "decision": decision, "via": "lpc gpu"})

    def _find_by_name(self, label, err, must=False):
        """after a failed create (timeout, 5xx, no id): the machine Paperspace made under `label` anyway; else
        RentUnknown (it MAY bill), whether Paperspace cannot be asked or does not list it yet"""
        try:
            listed = self._list()
        except LpError as e2:
            raise RentUnknown("Paperspace did not confirm the rental (%s) and cannot be asked whether it started (%s). "
                              "It MAY bill: run lpc gpu ls in a minute (it finds and adopts it), then lpc gpu stop it"
                              % (str(err)[:120], str(e2)[:80]), code=EXIT_NETWORK)
        for m in listed.values():
            if m.get("name") == label:
                return m
        # not listed (yet): Paperspace's list can lag behind a create it did take, so this is never a plain failure
        raise RentUnknown("%s, and no machine named %s is listed yet. It MAY bill: run lpc gpu ls in a minute, then "
                          "lpc gpu stop it" % (str(err)[:120], label), code=EXIT_NETWORK)

    def poll(self, rec):
        m = self._get(rec["provider_id"])
        if not m:
            return {"state": "gone", "msg": "Paperspace no longer lists it", "conn": None}
        st = _safe(m.get("state") or "provisioning", 40).lower()
        if st == "off":
            if not rec.get("ready_at") and self._now() < int(rec.get("deadline") or 0):
                return {"state": "loading", "msg": "powered off, waiting for Paperspace to start it", "conn": None}
            # powered off (auto-shutdown or by hand) still bills the disk: report gone only once the DELETE is taken
            try:
                self._delete(rec["provider_id"])
            except LpError as e:
                return {"state": "loading", "conn": None,
                        "msg": "powered off and could not be deleted (%s): run lpc gpu stop %s" % (str(e)[:80], rec.get("id"))}
            return {"state": "gone", "msg": "powered off; deleted it so the disk stops billing", "conn": None}
        if st == "ready":
            ip = str(m.get("publicIp") or "").strip()
            if ip and re.match(r"^[0-9a-fA-F:.]{3,45}$", ip):
                return {"state": "running", "msg": "starting ssh", "conn": {"host": ip, "port": 22, "user": SSH_USER}}
            return {"state": "loading", "msg": "ready, waiting for a public ip", "conn": None}
        return {"state": "loading", "msg": st if st in LOADING_STATES else "waiting (%s)" % st, "conn": None}

    def after_ssh(self, rec, run):
        """nothing to start on the box: Paperspace's own auto-shutdown was set at create (see STOP_TEXT)"""
        return None

    def _by_label(self, rec):
        """provider id of the machine named rec['label'] (a RentUnknown record has a label but no id), or None when
        Paperspace lists none; raises LpError when Paperspace cannot be asked (never a false 'gone')"""
        label = rec.get("label")
        if not label:
            return None
        for mid, m in self._list().items():
            if m.get("name") == label and m.get("state") != "deleting":
                return mid
        return None

    def gone(self, rec):
        mid = rec.get("provider_id")
        if not mid:
            return self._by_label(rec) is None
        return self._get(mid) is None

    def stop(self, rec):
        mid = rec.get("provider_id")
        if not mid:
            try:
                mid = self._by_label(rec)
            except LpError as e:
                raise LpError("could not ask Paperspace whether %s (machine %s) exists: %s; it MAY bill: run lpc gpu stop "
                              "%s again" % (rec.get("id", ""), rec.get("label"), e, rec.get("id", "")),
                              code=getattr(e, "code", EXIT_NETWORK) or EXIT_NETWORK)
            if not mid:
                return
            rec["provider_id"] = mid
            if self._save is not None:
                try:
                    self._save(rec)
                except Exception:
                    pass
        try:
            self._delete(mid)
        except LpError as e:
            raise LpError("could not stop Paperspace machine %s: %s; run lpc gpu stop %s again"
                          % (mid, e, rec.get("id", "")), code=getattr(e, "code", 1) or 1)
        end = self._clock() + self.stop_timeout
        last = ""
        while True:
            try:
                if self.gone(rec):
                    self._log({"event": "stop", "provider": self.name, "provider_id": mid, "id": rec.get("id")})
                    return
            except LpError as e:
                last = " (%s)" % e
            if self._clock() >= end:
                raise LpError("Paperspace machine %s is still there %ds after delete%s; it may bill: run lpc gpu stop %s "
                              "again" % (mid, self.stop_timeout, last, rec.get("id", "")), code=EXIT_NETWORK)
            self._sleep(self.stop_step)

    def sweep(self, listed=None):
        """delete lpc-named machines past their deadline (this computer's at the deadline, other computers' after
        DEADLINE_GRACE) and this computer's lpc machines that are powered off (their disk bills). Notes."""
        notes = []
        if listed is None:
            try:
                listed = self._list()
            except LpError as e:
                return ["paperspace list failed: %s" % str(e)[:160]]
        me, now = self._owner(), self._now()
        for mid, m in list(listed.items()):
            p = parse_name(m.get("name"))
            if not p:
                continue
            rid, owner, deadline, created = p
            mine = owner == me
            due = deadline if mine else deadline + DEADLINE_GRACE
            # powered off (auto-shutdown or by hand) and not just created: nothing runs, only the disk bills
            off = mine and str(m.get("state") or "").lower() == "off" and now - int(created or 0) > OFF_GRACE
            if now <= due and not off:
                continue
            why = "past its deadline" if now > due else "powered off (the disk bills)"
            try:
                self._delete(mid)
                m["state"] = "deleting"
                self._log({"event": "deadline-stop", "provider": self.name, "provider_id": mid, "id": rid,
                           "deadline": deadline, "mine": mine, "why": why})
                notes.append("stopped %s (paperspace %s): %s" % (rid, _safe(mid, 64), why))
            except LpError as e:
                notes.append("COULD NOT STOP %s (paperspace %s), %s: %s" % (rid, _safe(mid, 64), why, str(e)[:160]))
        return notes

    def adopt(self):
        """sweep, then put this computer's lpc machines that no record knows (a crash between create and save, or a
        RentUnknown) back through the save hook; also in self.adopted. Other computers' machines are left alone."""
        self.adopted = []
        try:
            listed = self._list()
            notes = self.sweep(listed)
            me = self._owner()
            known = {str(x) for x in (self._known() or ())}
        except LpError as e:
            return ["paperspace list failed: %s" % str(e)[:160]]
        except Exception as e:
            return ["paperspace adopt skipped: %s" % _safe(e, 160)]
        for mid, m in listed.items():
            p = parse_name(m.get("name"))
            if not p or mid in known or m.get("state") == "deleting":
                continue
            rid, owner, deadline, created = p
            if owner != me:
                continue
            start = created or self._now()
            cat = {c["id"]: c for c in self.catalog()}
            c = cat.get(str(m.get("machineType") or ""))
            rec = self._load(rid)
            if not isinstance(rec, dict) or rec.get("id") != rid:
                rec = {"id": rid, "lpc": True, "created": start, "deadline": deadline,
                       "max_hours": round(max(deadline - start, 0) / 3600.0, 2)}
            rec.update({"provider": self.name, "provider_id": mid, "state": "running",
                        "label": _safe(m.get("name"), NAME_MAX), "gpu": c["gpu"] if c else _safe(m.get("machineType"), 40),
                        "dph": rec.get("dph") or (c["dph"] if c else None), "region": _safe(m.get("region") or "", 40),
                        "billing_start": rec.get("billing_start") or start, "box_guard": self.box_guard,
                        "end_reason": None, "ended": None})
            if not rec.get("deadline"):
                rec["deadline"] = deadline
            if self._save is not None:
                self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (paperspace %s) that this computer rented and lost track of" % (rid, _safe(mid, 64)))
        return notes


# ------------------------------------------------------------ read-only CLI (agent-friendly; never rents)
def main(argv=None):
    import argparse
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv

    class Parser(argparse.ArgumentParser):
        def error(self, message):
            if want_json:
                print(json.dumps({"provider": "paperspace", "error": term_safe(message), "code": EXIT_USAGE}))
                sys.exit(EXIT_USAGE)
            super().error(message)

    ap = Parser(prog="python -m lp.gpuprov.paperspace", description="Paperspace offers with your own key (read-only)")
    ap.add_argument("cmd", choices=["ready", "offers"])
    ap.add_argument("gpu", nargs="?", default="any")
    ap.add_argument("--disk", type=int, default=50)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--offline", action="store_true", help="ready: only check a key is set, do not ask Paperspace")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    p = PaperspaceRental(say=lambda m: None)
    try:
        if a.cmd == "ready":
            ok, why = p.ready() if a.offline else p.verify()
            code = 0 if ok else (EXIT_NO_KEY if why == KEY_HELP else (EXIT_USAGE if BASE_ENV in why else EXIT_FORBIDDEN))
            if a.json:
                print(json.dumps({"provider": p.name, "ready": ok, "why": why, "checked": not a.offline, "code": code}))
            else:
                print("Paperspace: ready" if ok else "Paperspace: %s" % why)
            return code
        rows = p.offers(a.gpu, disk_gb=a.disk, limit=a.limit)
        if a.json:
            print(json.dumps({"provider": p.name, "gpu": term_safe(a.gpu), "offers": rows, "notes": p.notes}))
        else:
            for n in p.notes:
                sys.stderr.write("lpc: %s\n" % n)
            if not rows:
                print("no Paperspace offers for %s" % term_safe(a.gpu))
            for o in rows:
                print("%-10s %-18s $%.3f/h  %s  %s GB disk" % (o["id"], o["gpu"], o["dph"], ",".join(o["regions"]),
                                                             o["disk_gb"]))
        return 0
    except LpError as e:
        if a.json:
            print(json.dumps({"provider": p.name, "error": term_safe(str(e)), "code": e.code or 1}))
        else:
            sys.stderr.write("lpc: %s\n" % term_safe(str(e)))
        return e.code or 1


if __name__ == "__main__":
    sys.exit(main())
