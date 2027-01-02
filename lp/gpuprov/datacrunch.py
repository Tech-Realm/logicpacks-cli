"""DataCrunch (now Verda) GPU rental with the user's own API client, duck-typed to lp.gpurent.providers.RentalProvider.

    p = DataCrunchRental(save=records.save)   # client id/secret from env; M5 injects a vault getter instead
    p.ready()                          -> (True, "") or (False, how to fix)
    p.instance_types()                 -> [{"instance_type","gpu","gpus","vram_gb","dph","spot_dph","model"}] (the price list)
    p.availability(spot=False)         -> {instance_type: [location codes with capacity now]}
    p.offers(gpu, disk_gb, limit)      -> [offer dict], cheapest first (all-in $/h: instance + OS volume estimate);
                                          one offer per type and location that has capacity; "spot": True/False.
                                          market="ondemand" (default) | "spot" | "both" (constructor, or
                                          LP_GPUPROV_DATACRUNCH_MARKET). Types without capacity are named in p.notes.
    p.rent(rec, offer, pub, opts)      -> spend guard (lp.machine.policy.check_rent with the account balance as credit),
                                          ssh key registered once (reused by content), instance deployed with
                                          description "lpc-<rec id>.o<owner>.d<deadline>.c<created>", rec["provider_id"].
                                          Refuses to rent without a save hook (a box nothing tracks would bill on).
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg", "conn": {"host","port","user"}|None}
    p.status(rec)                      -> {"status","dph","spot","ip","location","instance_type"} or None when gone
    p.price_hr(instance_type, spot)    -> $/h of that type from the price list (None if unknown)
    p.stop(rec)                        -> delete (OS volume deleted permanently, so no storage keeps billing); returns
                                          only once DataCrunch no longer lists the instance (raises otherwise)
    p.gone(rec), p.after_ssh(rec, run), p.sweep(), p.adopt()   (same contract as lp/gpuprov/lambda_cloud.py)

Auth: OAuth2 client credentials (POST /oauth2/token with client_id + client_secret -> access + refresh token,
expires_in). The access token lives only in memory on this object (never saved, printed or put into repr), is
refreshed with the refresh token shortly before it expires (TOKEN_SKEW), falls back to client credentials when the
refresh token is refused (400/401), and a 401 on any call drops the token and retries that call once.
The client secret is read through the getter on each token request and never stored: any text that comes back from
DataCrunch is scrubbed of the secret, the access and refresh tokens and terminal escape codes first.

Spot: spot instances are cheaper and DataCrunch may discontinue them at any time; their OS volume is created with
on_spot_discontinue=delete_permanently so an evicted box leaves nothing billing. The offer and the record carry
"spot": True and the offer's "note" says so.

No on-box auto-stop (box_guard = False): stopping needs the API client and that never goes onto the box, and a
shut-down DataCrunch instance still bills. The deadline is kept by lpc on this computer (sweep/adopt, M5's timer).

Base URL: LP_GPUPROV_DATACRUNCH_BASE (tests point it at a fake server), default https://api.verda.com/v1 (the legacy
https://api.datacrunch.io/v1 is the same API); plain http is allowed for localhost only. Stdlib plus lp.util at import
time; lp.machine (policy, store) is imported lazily and every piece can be injected.

WIRING (shared files untouched here; for M5 / the owner of lp/gpuprov/bridge.py and lp/gpurent/connect.py):
  1. bridge.SPECS["datacrunch"] = {"module": "datacrunch", "cls": "DataCrunchRental", "title": TITLE,
     "env": ENV_ID + ENV_SECRET (two names: client id, client secret), "hosts": HOSTS, "url": CONNECT_SPEC["url"],
     "check": CONNECT_SPEC["check"], "idle_stop": False, "stop_text": STOP_TEXT}. The adapter takes creds= (a getter
     returning (client_id, client_secret)) instead of key=; VaultKey needs a two-name variant: keyd must open its
     session for both vault names (DATACRUNCH_CLIENT_ID, DATACRUNCH_CLIENT_SECRET). The secret travels only in the JSON
     body of POST /oauth2/token (keyd swaps placeholders in bodies on allowed hosts; strict sessions would refuse it),
     later calls carry only the short-lived access token. Pass the keyd opener as DataCrunchRental.urlopen, like Lambda.
  2. build_inner("datacrunch", ...) kwargs: save, known_ids, owner, log, sleep, policy_check (default is the real spend
     guard with the balance), stop_timeout/stop_step, market.
  3. lpc connect datacrunch: CONNECT_SPEC (two fields, both stored in the local vault, never printed); lpc keys add
     datacrunch in the hints; agent help / llms.txt regenerated after registering.
  4. test_gpukit.ADAPTERS: ("datacrunch", "gpukit_datacrunch:kit_adapter") once bridge wiring lands (the conformance
     kit already runs from tests/test_gpuprov_datacrunch.py against tests/gpukit/gpukit_datacrunch.py).
  5. OS volume price is an estimate (DISK_USD_PER_GB_MONTH); check it against the live price list before the release.
"""
import http.client
import hashlib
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

DEFAULT_BASE = "https://api.verda.com/v1"
ENV_ID = ("DATACRUNCH_CLIENT_ID", "VERDA_CLIENT_ID")
ENV_SECRET = ("DATACRUNCH_CLIENT_SECRET", "VERDA_CLIENT_SECRET")
BASE_ENV = "LP_GPUPROV_DATACRUNCH_BASE"
MARKET_ENV = "LP_GPUPROV_DATACRUNCH_MARKET"
HOSTS = ["api.verda.com", "api.datacrunch.io"]
TITLE = "DataCrunch / Verda (your API client)"
NAME_PREFIX = "lpc-"
NAME_MAX = 100
NAME_RE = re.compile(r"^lpc-(.+?)\.o([0-9a-f]{12})\.d(\d{9,11})(?:\.c(\d{9,11}))?$")
SSH_USER = "root"
ANY_GPU = ("", "any", "gpu", "cheapest")
GONE_STATES = ("discontinued", "deleted", "notfound", "no_capacity")
STOPPING = ("deleting",)     # still listed and possibly billing: not gone yet, but never deleted twice
LOADING_MSG = {"ordered": "ordered", "new": "ordered", "validating": "validating", "provisioning": "provisioning",
               "offline": "offline (shut down, still billing)", "error": "error (DataCrunch reports a problem)",
               "restoring": "restoring", "deleting": "deleting (still listed)"}
DEFAULT_IMAGE = "ubuntu-24.04-cuda-12.8-open-docker"
DEFAULT_LOCATION_ORDER = ("FIN-01", "FIN-02", "FIN-03", "ICE-01")
DISK_USD_PER_GB_MONTH = 0.20       # NVMe OS volume, estimate (see WIRING 5)
HOURS_PER_MONTH = 730.0
TOKEN_SKEW = 60                    # refresh this many seconds before the access token expires
DEADLINE_GRACE = 600
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_HINT = "lpc connect datacrunch, or set %s and %s" % (ENV_ID[0], ENV_SECRET[0])
STOP_TEXT = ("DataCrunch has no auto-stop on the box: past %(at)s (%(hours)g h) lpc deletes it the next time lpc gpu "
             "or lp machine's reaper runs on this computer, and it bills until then%(idle)s")
# M5 LpError codes (lp/gpuprov/bridge.py): 2 usage, 3 forbidden, 4 limit, 5 missing key, 6 not found, 12 network
USAGE, FORBIDDEN, LIMIT, NO_KEY, NOT_FOUND, NETWORK = 2, 3, 4, 5, 6, 12

CONNECT_SPEC = {"name": ENV_SECRET[0], "names": [ENV_ID[0], ENV_SECRET[0]], "hosts": list(HOSTS),
                "url": "https://console.verda.com/dashboard/account/api",
                "check": DEFAULT_BASE + "/instance-types", "auth": "oauth2-client-credentials"}


class DataCrunchError(LpError):
    """an answer from DataCrunch that is not a success (text already scrubbed of the secret and tokens)"""

    def __init__(self, msg, http=None, err=None, code=1):
        super().__init__(msg, code=code)
        self.http = http
        self.err = err or ""


class OfferTaken(LpError):
    """no capacity left for that type/location at deploy time: nothing was rented, try the next offer. What rent()
    raises is a subclass of this AND of lp.gpurent.providers.OfferTaken (or the class given as offer_taken=)."""
    offer_taken = True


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


def _first_env(names):
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return None


def env_creds():
    cid, sec = _first_env(ENV_ID), _first_env(ENV_SECRET)
    return (cid, sec) if cid and sec else None


def _tokens(s):
    t = [w for w in re.split(r"[^a-z0-9]+", str(s or "").lower()) if w and w not in ("nvidia", "geforce", "tesla")]
    return set(t) | {a + b for a, b in zip(t, t[1:])}


def gpu_matches(gpu, *fields):
    """every word of the request is a word (or two neighbouring words joined) of the type's fields: H100 matches
    '1x H100 SXM5 80GB', A100 does not match A1000, RTX4090 matches 'RTX 4090', 'A100 80GB' matches 'A100 SXM4 80GB'"""
    want = [w for w in re.split(r"[^a-z0-9]+", str(gpu or "").lower()) if w and w not in ("nvidia", "geforce", "tesla")]
    have = set()
    for f in fields:
        have |= _tokens(f)
    return bool(want) and all(w in have for w in want)


def _blob(pub):
    parts = str(pub or "").split()
    return " ".join(parts[:2])


def make_name(rec, owner):
    name = "%s%s.o%s.d%d.c%d" % (NAME_PREFIX, rec["id"], owner, int(rec["deadline"]), int(rec["created"]))
    if len(name) > NAME_MAX:
        raise LpError("record id %s is too long for a DataCrunch description" % rec["id"], code=USAGE)
    return name


def make_hostname(rec):
    h = re.sub(r"[^a-z0-9-]+", "-", ("lpc-%s" % rec["id"]).lower()).strip("-")
    return h[:60].rstrip("-") or "lpc-box"


def parse_name(name):
    m = NAME_RE.match(name) if isinstance(name, str) else None
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3)), int(m.group(4)) if m.group(4) else None


def _safe(text, n=300):
    return util.term_safe(text)[:n]


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _default_say(m):
    err = sys.stderr
    if err is None:
        return
    try:
        err.write("lpc: %s\n" % util.term_safe(m))
    except Exception:
        pass


def _default_policy(dph, max_price, hours, credit=None):
    from ..machine import policy
    return policy.check_rent(dph, max_price, hours, credit=credit)


def _default_owner():
    from ..machine import store
    return store.owner_id()


def _default_known():
    from ..machine import store
    return [r.get("provider_id") for r in store.all_records() if r.get("provider") == "datacrunch" and r.get("provider_id")]


def _default_log(ev):
    try:
        from ..machine import store
        store.log_event(ev)
    except Exception:
        pass


def guard_note(idle_minutes, deadline_hhmm, hours):
    idle = (" Idle auto-stop (%d min) is not available on DataCrunch." % idle_minutes) if idle_minutes else ""
    return ("DataCrunch has no on-box auto-stop: lpc deletes it at %s (%g h) while lpc runs on this computer, or the next "
            "time lpc gpu runs here.%s Until then it bills; lpc gpu stop ends it." % (deadline_hhmm, hours, idle))


class DataCrunchRental:
    name = "datacrunch"
    title = TITLE
    box_guard = False
    urlopen = None                    # the bridge sets keyd's proxy opener for vault placeholders

    def __init__(self, creds=None, key=None, base=None, save=None, known_ids=None, say=None, sleep=time.sleep,
                 clock=time.monotonic, stop_timeout=180, stop_step=5, timeout=20, policy_check=None, owner=None,
                 log=None, offer_taken=None, now=None, market=None, image=None, connect_hint=DEFAULT_HINT,
                 disk_usd_per_gb_month=DISK_USD_PER_GB_MONTH):
        # creds: getter -> (client_id, client_secret); key: getter -> "client_id:client_secret" (one vault value)
        self._creds = creds or (self._from_key(key) if key else env_creds)
        self._base = (base or os.environ.get(BASE_ENV) or DEFAULT_BASE).rstrip("/")
        market = (market or os.environ.get(MARKET_ENV) or "ondemand").strip().lower().replace("-", "")
        if market not in ("ondemand", "spot", "both"):
            raise LpError("market must be ondemand, spot or both", code=USAGE)
        self.market = market
        self._image = image or DEFAULT_IMAGE
        self._save = save
        self._known = known_ids or _default_known
        self._say = say or _default_say
        self._sleep, self._clock = sleep, clock
        self._policy = policy_check or _default_policy
        self._owner = owner or _default_owner
        self._log = log or _default_log
        self._offer_taken = offer_taken
        self._now = now or util.now
        self._hint = connect_hint
        self._disk_rate = float(disk_usd_per_gb_month or 0)
        self.stop_timeout, self.stop_step, self.timeout = stop_timeout, stop_step, timeout
        self._tok = {}                 # {"access", "refresh", "exp"}: memory only
        self._types = None
        self.notes = []
        self.adopted = []
        self.token_grants = []         # "client_credentials" / "refresh_token", for tests and doctor (no values)

    def __repr__(self):
        return "<DataCrunchRental base=%s market=%s>" % (self._base, self.market)

    @staticmethod
    def _from_key(key):
        def get():
            v = key()
            if isinstance(v, (tuple, list)) and len(v) == 2:
                return tuple(v)
            if isinstance(v, str) and ":" in v:
                a, b = v.split(":", 1)
                return a, b
            return None
        return get

    # ------------------------------------------------------------------ secrets
    def _get_creds(self):
        try:
            c = self._creds()
        except Exception:
            return None
        if isinstance(c, (tuple, list)) and len(c) == 2 and c[0] and c[1]:
            return str(c[0]), str(c[1])
        return None

    def _secrets(self):
        out = []
        c = self._get_creds()
        if c:
            out.append(c[1])
        out += [self._tok.get("access"), self._tok.get("refresh")]
        return [s for s in out if s and len(s) >= 4]

    def _scrub(self, text, extra=()):
        s = str(text if text is not None else "")
        for k in sorted(set(list(extra) + self._secrets()), key=len, reverse=True):
            if k:
                s = s.replace(k, "***").replace(urllib.parse.quote(k, safe=""), "***")
        return _safe(s)

    def _base_problem(self):
        u = urllib.parse.urlsplit(self._base)
        if u.scheme == "https" and u.hostname:
            return None
        if u.scheme == "http" and (u.hostname or "") in LOCAL_HOSTS:
            return None
        return "%s must be https:// (plain http only for localhost), so the secret never travels in cleartext" % BASE_ENV

    # ------------------------------------------------------------------ http
    def _raw(self, method, path, body=None, bearer=None, secrets=()):
        """(status, parsed json or text) for 2xx; raises DataCrunchError otherwise. Redirects are refused."""
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "lpc-gpuprov"}
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        req = urllib.request.Request(self._base + path, data=data, method=method, headers=headers)
        opener = self.urlopen or _NO_REDIRECT.open
        try:
            with opener(req, timeout=self.timeout) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            try:
                raw = e.read() or b""
            except Exception:
                raw = b""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            try:
                d = json.loads(raw or b"{}")
            except ValueError:
                d = {}
            d = d if isinstance(d, dict) else {}
            if 300 <= e.code < 400:
                msg = "DataCrunch answered with a redirect (HTTP %d); lpc does not follow it with your credentials" % e.code
                raise DataCrunchError(msg, http=e.code, err="redirect", code=NETWORK)
            msg = str(d.get("message") or d.get("error_description") or d.get("error") or ("HTTP %s" % e.code))
            code = str(d.get("code") or d.get("error") or "")
            kind = 1
            if e.code == 401:
                kind = FORBIDDEN
            elif e.code == 403:
                kind = FORBIDDEN
            elif e.code == 404:
                kind = NOT_FOUND
            elif e.code == 402 or code == "insufficient_funds":
                kind = LIMIT
            elif e.code in (429,):
                kind = LIMIT
            elif e.code >= 500:
                kind = NETWORK
            raise DataCrunchError("DataCrunch: %s" % self._scrub(msg, secrets), http=e.code,
                                  err=_safe(self._scrub(code, secrets), 120), code=kind)
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or type(e).__name__
            raise DataCrunchError("DataCrunch does not answer (%s)" % self._scrub(reason, secrets), code=NETWORK)
        text = (raw or b"").decode("utf-8", "replace")
        if not text.strip():
            return status, None
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text.strip()

    def _grant(self, body, grant, secrets):
        _st, d = self._raw("POST", "/oauth2/token", body, secrets=secrets)
        if not isinstance(d, dict) or not isinstance(d.get("access_token"), str) or not d.get("access_token"):
            raise DataCrunchError("DataCrunch sign-in answered in a shape lpc does not know", code=1)
        exp = _num(d.get("expires_in"))
        exp = exp if exp and exp > 0 else 3600
        self._tok = {"access": d["access_token"], "refresh": d.get("refresh_token") if isinstance(d.get("refresh_token"), str)
                     else None, "exp": self._clock() + exp - min(TOKEN_SKEW, exp / 4.0)}   # refresh a little early
        self.token_grants.append(grant)
        return self._tok["access"]

    def _token(self, force=False):
        bad = self._base_problem()
        if bad:
            raise DataCrunchError(bad, code=USAGE)
        t = self._tok
        if t.get("access") and not force and self._clock() < t["exp"]:
            return t["access"]
        c = self._get_creds()
        if not c:
            self._tok = {}
            raise DataCrunchError("no DataCrunch API client: %s" % self._hint, code=NO_KEY)
        secrets = [c[1]] + [x for x in (t.get("access"), t.get("refresh")) if x]
        if t.get("refresh"):
            try:
                return self._grant({"grant_type": "refresh_token", "refresh_token": t["refresh"]}, "refresh_token", secrets)
            except DataCrunchError as e:
                if e.http not in (400, 401):
                    raise
        self._tok = {}
        try:
            return self._grant({"grant_type": "client_credentials", "client_id": c[0], "client_secret": c[1]},
                               "client_credentials", secrets)
        except DataCrunchError as e:
            if e.http in (400, 401, 403):
                raise DataCrunchError("DataCrunch refused the API client (%s); check it: %s" % (e, self._hint),
                                      http=e.http, err=e.err, code=FORBIDDEN)
            raise

    def _call(self, method, path, body=None):
        tok = self._token()
        try:
            return self._raw(method, path, body, bearer=tok)[1]
        except DataCrunchError as e:
            if e.http != 401:
                raise
        tok = self._token(force=True)          # expired or revoked early: one fresh token, one retry
        return self._raw(method, path, body, bearer=tok)[1]

    def _list_of(self, method, path):
        d = self._call(method, path)
        if d is None:
            return []
        if not isinstance(d, list):
            raise DataCrunchError("DataCrunch answered in a shape lpc does not know (%s %s)" % (method, path))
        return [x for x in d if isinstance(x, dict)]

    # ------------------------------------------------------------------ catalogue
    def ready(self):
        bad = self._base_problem()
        if bad:
            return False, bad
        if self._get_creds():
            return True, ""
        return False, "no DataCrunch API client yet: %s (kept in your local vault, never printed)" % self._hint

    def instance_types(self):
        out = []
        for it in self._list_of("GET", "/instance-types?currency=usd"):
            t = it.get("instance_type")
            dph = _num(it.get("price_per_hour"))
            if not isinstance(t, str) or not t:
                continue
            gpu = it.get("gpu") if isinstance(it.get("gpu"), dict) else {}
            gmem = it.get("gpu_memory") if isinstance(it.get("gpu_memory"), dict) else {}
            n = _num(gpu.get("number_of_gpus"))
            vram = _num(gmem.get("size_in_gigabytes"))
            out.append({"instance_type": _safe(t, 64), "gpu": _safe(gpu.get("description") or it.get("name") or t, 80),
                        "model": _safe(it.get("model") or "", 40), "name": _safe(it.get("name") or "", 80),
                        "display_name": _safe(it.get("display_name") or "", 80), "gpus": int(n) if n else None,
                        "vram_gb": int(vram) if vram else None, "dph": dph, "spot_dph": _num(it.get("spot_price")),
                        "description": _safe(it.get("description") or "", 80)})
        self._types = {t["instance_type"]: t for t in out}
        return out

    def availability(self, spot=False):
        d = self._list_of("GET", "/instance-availability?isSpot=%s" % ("true" if spot else "false"))
        out = {}
        for loc in d:
            code = loc.get("location_code")
            av = loc.get("availabilities")
            if not isinstance(code, str) or not isinstance(av, list):
                continue
            for t in av:
                if isinstance(t, str):
                    out.setdefault(t, []).append(_safe(code, 32))
        order = {c: i for i, c in enumerate(DEFAULT_LOCATION_ORDER)}
        return {t: sorted(set(v), key=lambda c: (order.get(c, 99), c)) for t, v in out.items()}

    def price_hr(self, instance_type, spot=False):
        if self._types is None or instance_type not in self._types:
            self.instance_types()
        t = (self._types or {}).get(instance_type)
        if not t:
            return None
        return t["spot_dph"] if spot else t["dph"]

    def _disk_dph(self, disk_gb):
        return round(self._disk_rate * float(disk_gb or 0) / HOURS_PER_MONTH, 4)

    def offers(self, gpu, disk_gb=30, limit=5):
        self.notes = []
        any_gpu = str(gpu or "").strip().lower() in ANY_GPU
        disk_gb = int(disk_gb or 30)
        types = self.instance_types()
        markets = {"ondemand": (False,), "spot": (True,), "both": (False, True)}[self.market]
        avail = {s: self.availability(spot=s) for s in markets}
        out, no_cap = [], []
        for t in types:
            if not any_gpu and not gpu_matches(gpu, t["instance_type"], t["gpu"], t["model"], t["name"], t["display_name"]):
                continue
            if not t["gpus"] and not t["vram_gb"] and not re.search(r"\d+\s*x", t["gpu"], re.I):
                continue      # a CPU-only type: not a GPU offer
            had = False
            for spot in markets:
                price = t["spot_dph"] if spot else t["dph"]
                if price is None or price <= 0:
                    continue
                for loc in avail[spot].get(t["instance_type"], []):
                    had = True
                    disk = self._disk_dph(disk_gb)
                    o = {"provider": self.name, "id": "%s@%s%s" % (t["instance_type"], loc, ":spot" if spot else ""),
                         "instance_type": t["instance_type"], "gpu": t["gpu"], "dph": round(price + disk, 4),
                         "instance_dph": price, "disk_dph": disk, "where": loc, "region": loc, "location": loc,
                         "reliability": None, "vram_gb": t["vram_gb"], "gpus": t["gpus"], "disk_gb": disk_gb,
                         "spot": spot, "market": "spot" if spot else "ondemand"}
                    if spot:
                        o["note"] = "spot: cheaper, DataCrunch may discontinue it at any time (the disk is deleted then)"
                    out.append(o)
            if not had:
                no_cap.append(t["instance_type"])
        out.sort(key=lambda o: (o["dph"], o["spot"], o["id"]))
        if no_cap:
            note = "DataCrunch has no capacity right now for %s (skipped)" % ", ".join(sorted(no_cap))
            self.notes.append(note)
            self._say(note)
        return out[:int(limit)] if limit else out

    # ------------------------------------------------------------------ rent
    def _balance(self):
        try:
            d = self._call("GET", "/balance")
        except DataCrunchError as e:
            if e.code in (NO_KEY, FORBIDDEN):
                raise
            return None
        if isinstance(d, dict) and str(d.get("currency") or "usd").lower() == "usd":
            return _num(d.get("amount"))
        return None

    def _ensure_key(self, pub, rec_id):
        blob = _blob(pub)
        if not blob:
            raise LpError("no ssh public key to give DataCrunch", code=USAGE)
        keys = self._list_of("GET", "/sshkeys")
        for k in keys:
            if _blob(k.get("key")) == blob and k.get("id"):
                return str(k["id"])
        names = {k.get("name") for k in keys}
        name = NAME_PREFIX + str(rec_id)
        if name in names:
            name = "%s-%s" % (name, hashlib.sha256(blob.encode()).hexdigest()[:6])
        kid = self._call("POST", "/sshkeys", {"name": name, "key": blob})
        if isinstance(kid, dict):
            kid = kid.get("id")
        if not isinstance(kid, str) or not kid.strip():
            raise DataCrunchError("DataCrunch did not return an id for the new ssh key")
        return kid.strip()

    def _policy_call(self, dph, max_price, hours, credit):
        try:
            return self._policy(dph, max_price, hours, credit)
        except TypeError as e:
            if "positional" not in str(e) and "argument" not in str(e):
                raise
            return self._policy(dph, max_price, hours)      # an injected 3-argument check

    def rent(self, rec, offer, pub, opts):
        if self._save is None:
            raise LpError("DataCrunch rental needs a save hook (records.save): without it a box could bill with nothing "
                          "tracking it, so nothing was rented", code=USAGE)
        opts = opts or {}
        if opts.get("max_price") is None or not opts.get("hours"):
            raise LpError("DataCrunch rental needs opts max_price and hours (the spend guard checks both); nothing was "
                          "rented", code=USAGE)
        hours = float(opts["hours"])
        itype = offer.get("instance_type") or str(offer.get("id") or "").split("@")[0]
        loc = offer.get("location") or offer.get("region")
        spot = bool(offer.get("spot"))
        if not itype or not loc:
            raise _taken_class(self._offer_taken)("%s has no location with capacity" % offer.get("id"))
        credit = self._balance()
        decision = self._policy_call(offer["dph"], float(opts["max_price"]), hours, credit)   # raises SpendRefused
        now = self._now()
        rec.setdefault("created", now)
        if not rec.get("deadline"):
            rec["deadline"] = int(now + hours * 3600)
        rec.setdefault("max_hours", hours)
        label = make_name(rec, self._owner())
        key_id = self._ensure_key(pub, rec["id"])
        disk_gb = int(offer.get("disk_gb") or opts.get("disk_gb") or 30)
        rec.update({"provider": self.name, "gpu": offer.get("gpu"), "dph": offer.get("dph"), "offer_id": offer.get("id"),
                    "instance_type": itype, "geo": loc, "region": loc, "disk_gb": disk_gb, "label": label,
                    "ssh_key_id": key_id, "spot": spot, "box_guard": False})
        self._save(rec)
        image = opts.get("datacrunch_image") or self._image
        os_volume = {"name": make_hostname(rec) + "-os", "size": disk_gb}
        if spot:
            os_volume["on_spot_discontinue"] = "delete_permanently"
        body = {"instance_type": itype, "image": image, "ssh_key_ids": [key_id], "startup_script_id": None,
                "hostname": make_hostname(rec), "description": label, "location_code": loc, "os_volume": os_volume,
                "volumes": [], "existing_volumes": [], "is_spot": spot, "coupon": None}
        if spot:
            body["contract"] = "SPOT"
        try:
            iid = self._call("POST", "/instances", body)
        except DataCrunchError as e:
            t = (e.err + " " + str(e)).lower()
            if e.http in (400, 409, 503) and ("capacity" in t or "not available" in t or "unavailable" in t
                                              or "sold out" in t or "availability" in t):
                raise _taken_class(self._offer_taken)("DataCrunch has no %s left in %s right now" % (itype, loc))
            raise
        if isinstance(iid, dict):
            iid = iid.get("id")
        if not isinstance(iid, str) or not iid.strip() or len(iid) > 100:
            found = self._find_by_label(label)
            if not found:
                raise LpError("DataCrunch answered the deploy of %s in %s without an instance id, and lists no instance "
                              "named %s: if one appears it bills; lpc gpu adopt finds it" % (itype, loc, label))
            iid = found
        iid = iid.strip().strip('"')
        rec.update({"provider_id": iid, "billing_start": util.now()})
        self._save(rec)
        self._log({"event": "rent", "id": rec["id"], "provider": self.name, "provider_id": iid, "gpu": rec["gpu"],
                   "dph": rec["dph"], "max_hours": hours, "deadline": rec["deadline"], "geo": loc, "spot": spot,
                   "decision": decision, "via": "lpc gpu"})

    def _find_by_label(self, label):
        try:
            for i in self._list_of("GET", "/instances"):
                if i.get("description") == label and i.get("id"):
                    return str(i["id"])
        except DataCrunchError:
            return None
        return None

    # ------------------------------------------------------------------ status / stop
    def _get(self, iid):
        try:
            d = self._call("GET", "/instances/%s" % urllib.parse.quote(str(iid), safe=""))
        except DataCrunchError as e:
            if e.http == 404 or e.err == "not_found":
                return None
            raise
        if d is None:
            return None
        if not isinstance(d, dict):
            raise DataCrunchError("DataCrunch answered in a shape lpc does not know (GET /instances/<id>)")
        return d

    def status(self, rec):
        i = self._get(rec["provider_id"]) if rec.get("provider_id") else None
        if not i or i.get("status") in GONE_STATES:
            return None
        return {"status": _safe(i.get("status") or "", 40), "dph": _num(i.get("price_per_hour")),
                "spot": bool(i.get("is_spot")), "ip": _safe(i.get("ip") or "", 64) or None,
                "location": _safe(i.get("location") or "", 32), "instance_type": _safe(i.get("instance_type") or "", 64)}

    def poll(self, rec):
        i = self._get(rec["provider_id"])
        if not i:
            return {"state": "gone", "msg": "DataCrunch no longer lists it", "conn": None}
        st = _safe(i.get("status") or "ordered", 40)
        if st in GONE_STATES:
            return {"state": "gone", "msg": st, "conn": None}
        if st == "running":
            ip = str(i.get("ip") or "").strip()
            if ip and re.match(r"^[0-9a-fA-F:.]+$", ip):
                return {"state": "running", "msg": "starting ssh", "conn": {"host": ip, "port": 22, "user": SSH_USER}}
            return {"state": "loading", "msg": "running, waiting for an ip", "conn": None}
        return {"state": "loading", "msg": LOADING_MSG.get(st, st), "conn": None}

    def after_ssh(self, rec, run):
        return None

    def _listed(self):
        return {str(i.get("id")): i for i in self._list_of("GET", "/instances") if i.get("id")}

    def gone(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return True
        i = self._listed().get(str(iid))
        return i is None or i.get("status") in GONE_STATES

    def _delete(self, iid, vol=None):
        body = {"id": [iid], "action": "delete", "volume_ids": [vol] if vol else None}
        if vol:
            body["delete_permanently"] = True
        self._call("PUT", "/instances", body)

    def stop(self, rec):
        iid = rec.get("provider_id")
        if not iid:
            return
        try:
            i = self._get(iid)
            vol = (i or {}).get("os_volume_id")
            if i is not None and i.get("status") not in GONE_STATES + STOPPING:
                self._delete(iid, vol if isinstance(vol, str) and vol else None)
        except DataCrunchError as e:
            if not (e.http == 404 or e.err == "not_found"):
                raise LpError("could not stop DataCrunch instance %s: %s; run lpc gpu stop %s again"
                              % (iid, e, rec.get("id", "")), code=e.code)
        end = self._clock() + self.stop_timeout
        last = ""
        while True:
            try:
                if self.gone(rec):
                    return
            except DataCrunchError as e:
                last = " (%s)" % e
            if self._clock() >= end:
                raise LpError("DataCrunch instance %s is still listed %ds after delete%s; run lpc gpu stop %s again"
                              % (iid, self.stop_timeout, last, rec.get("id", "")))
            self._sleep(self.stop_step)

    def sweep(self, listed=None):
        notes = []
        if listed is None:
            try:
                listed = self._listed()
            except LpError as e:
                return ["datacrunch list failed: %s" % str(e)[:160]]
        me, now = self._owner(), self._now()
        for iid, i in listed.items():
            p = parse_name(i.get("description"))
            if not p or i.get("status") in GONE_STATES + STOPPING:
                continue
            mid, owner, deadline, _ = p
            due = deadline if owner == me else deadline + DEADLINE_GRACE
            if now <= due:
                continue
            try:
                vol = i.get("os_volume_id")
                self._delete(iid, vol if isinstance(vol, str) and vol else None)
                i["status"] = "deleting"
                self._log({"event": "deadline-stop", "provider": self.name, "provider_id": iid, "id": mid,
                           "deadline": deadline, "mine": owner == me})
                notes.append("stopped %s (datacrunch %s): past its deadline" % (_safe(mid, 64), _safe(iid, 64)))
            except LpError as e:
                notes.append("COULD NOT STOP %s (datacrunch %s), past its deadline: %s"
                             % (_safe(mid, 64), _safe(iid, 64), str(e)[:160]))
        return notes

    def adopt(self):
        self.adopted = []
        try:
            listed = self._listed()
            notes = self.sweep(listed)
            me = self._owner()
            known = {str(x) for x in (self._known() or ())}
        except LpError as e:
            return ["datacrunch list failed: %s" % str(e)[:160]]
        except Exception as e:
            return ["datacrunch adopt skipped: %s" % _safe(e, 160)]
        for iid, i in listed.items():
            p = parse_name(i.get("description"))
            if not p or iid in known or i.get("status") in GONE_STATES + STOPPING:
                continue
            mid, owner, deadline, created = p
            if owner != me:
                continue
            start = created or self._now()
            gpu = i.get("gpu") if isinstance(i.get("gpu"), dict) else {}
            rec = {"id": mid, "lpc": True, "provider": self.name, "provider_id": iid, "state": "running",
                   "label": _safe(i.get("description"), NAME_MAX), "gpu": _safe(gpu.get("description") or
                                                                             i.get("instance_type") or "", 80),
                   "dph": _num(i.get("price_per_hour")), "region": _safe(i.get("location") or "", 32),
                   "instance_type": _safe(i.get("instance_type") or "", 64), "spot": bool(i.get("is_spot")),
                   "created": start, "billing_start": start, "deadline": deadline,
                   "max_hours": round(max(deadline - start, 0) / 3600.0, 2), "box_guard": False,
                   "end_reason": None, "ended": None}
            if self._save is not None:
                self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (datacrunch %s) that this computer rented and lost track of"
                         % (_safe(mid, 64), _safe(iid, 64)))
        return notes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """never follow a redirect: a Bearer token or the token request body must not go to another host"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect)


# ------------------------------------------------------------------ read-only CLI (no rent: no spend from here)
_EXIT = {0: 0, USAGE: 2, FORBIDDEN: 13, LIMIT: 7, NO_KEY: 9, NOT_FOUND: 6, NETWORK: 12}


def main(argv=None):
    """python -m lp.gpuprov.datacrunch ready|types|offers [GPU] [--spot|--both] [--disk N] [--limit N]|status ID [--json]
    Read-only: never rents. Exit codes follow lpc's table (0 ok, 2 usage, 6 not found, 7 limit, 9 no API client,
    12 DataCrunch unreachable, 13 refused)."""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lp.gpuprov.datacrunch", add_help=True)
    ap.add_argument("cmd", choices=["ready", "types", "offers", "status"])
    ap.add_argument("arg", nargs="?", default="any")
    ap.add_argument("--spot", action="store_true")
    ap.add_argument("--both", action="store_true")
    ap.add_argument("--disk", type=int, default=30)
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 0 if e.code == 0 else 2
    market = "both" if a.both else ("spot" if a.spot else None)
    notes = []
    p = DataCrunchRental(market=market, say=notes.append)

    def emit(obj, text):
        if a.json:
            sys.stdout.write(json.dumps(obj, sort_keys=True) + "\n")
        else:
            sys.stdout.write(util.term_safe(text, lines=True) + "\n")

    try:
        if a.cmd == "ready":
            ok, why = p.ready()
            emit({"ok": ok, "provider": p.name, "message": why}, "ready" if ok else why)
            return 0 if ok else 9
        if a.cmd == "types":
            ts = p.instance_types()
            emit({"ok": True, "types": ts}, "\n".join("%-20s %-28s %s $/h (spot %s)" % (
                t["instance_type"], t["gpu"], t["dph"], t["spot_dph"]) for t in ts))
            return 0
        if a.cmd == "offers":
            os_ = p.offers(a.arg, disk_gb=a.disk, limit=a.limit)
            emit({"ok": True, "offers": os_, "notes": notes}, "\n".join("%-28s %-26s %7.4f $/h %s" % (
                o["id"], o["gpu"], o["dph"], "spot" if o["spot"] else "on-demand") for o in os_) or "no offers")
            return 0
        st = p.status({"provider_id": a.arg})
        if st is None:
            emit({"ok": False, "error": {"code": "not_found", "message": "DataCrunch does not list %s" % a.arg}},
                 "DataCrunch does not list %s" % a.arg)
            return 6
        emit({"ok": True, "status": st}, "%(status)s %(instance_type)s %(ip)s %(dph)s $/h" % st)
        return 0
    except LpError as e:
        code = _EXIT.get(e.code, 1)
        name = {2: "usage", 6: "not_found", 7: "limit", 9: "missing_dependency", 12: "network", 13: "forbidden"}.get(code, "error")
        msg = util.term_safe(str(e))
        if a.json:
            sys.stdout.write(json.dumps({"ok": False, "error": {"code": name, "message": msg}}) + "\n")
        else:
            sys.stderr.write("lpc: %s\n" % msg)
        return code


if __name__ == "__main__":
    sys.exit(main())
