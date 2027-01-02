"""DigitalOcean GPU Droplets with the user's own token, duck-typed to lp.gpurent.providers.RentalProvider.

    p = DigitalOceanRental(save=records.save)  # token from DIGITALOCEAN_TOKEN; the bridge injects a vault getter instead
    p.ready()                          -> (True, "") or (False, how to fix)
    p.sizes()                          -> every GPU droplet size the account sees: slug, gpu, gpus, vram, $/h, regions
    p.offers(gpu, disk_gb, limit)      -> [offer dict], cheapest first; sizes with no region are skipped and named in p.notes
    p.rent(rec, offer, pub, opts)      -> spend guard (lp.machine.policy.check_rent: --max-price, daily cap), ssh key
                                          registered once (found again by fingerprint), droplet created with the name
                                          "lpc-<rec id>.o<owner>.d<deadline>.c<created>" and the tags lpc,
                                          lpc-owner:<owner>, lpc-deadline:<epoch>, lpc-id:<rec id>; the other regions of
                                          the offer are tried when one has no room; rec["provider_id"] set.
                                          Refuses to rent without a save hook (a droplet nothing tracks would bill on).
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg", "conn": {"host","port","user"}|None}
    p.status(rec)                      -> {"state", "status", "ip", "dph", "cost", "region", "size"} (for lpc gpu ls)
    p.power_off(rec)                   -> asks DigitalOcean to power the droplet off (it STILL bills: only destroy ends it)
    p.stop(rec)                        -> destroys the droplet (power off first when destroy is refused), returns only
                                          once DigitalOcean no longer has it (raises otherwise)
    p.gone(rec), p.after_ssh(rec, run)
    p.sweep()                          -> destroys lpc droplets past their deadline (this computer's at once, other
                                          computers' after DEADLINE_GRACE); notes
    p.adopt()                          -> sweep, then this computer's lpc droplets that it lost track of go back to the
                                          save hook

Billing: a DigitalOcean droplet bills while it exists, powered off or not. So stop() destroys; power off is only the
fallback that at least ends the workload when destroy is refused, and the error then says plainly that it still bills.
There is no on-box auto-stop (box_guard = False): ending the bill needs the account token and the token never goes onto
the droplet. The deadline is kept by lpc on this computer (sweep/adopt and whatever timer M5 runs): guard_note().

The token is read through the getter on each call and never stored, logged or put into an error: any text that comes
back from DigitalOcean is scrubbed of it and of terminal escape codes first. Base URL: LP_GPUPROV_DIGITALOCEAN_BASE (tests
point it at a fake server); plain http is allowed for localhost only, so the token never travels in cleartext.
Image: LP_GPUPROV_DIGITALOCEAN_IMAGE or opts["do_image"], else DigitalOcean's AI/ML-ready GPU image for the vendor.
Stdlib plus lp.util at import time; lp.machine (policy, store) is imported lazily and every piece can be injected.

    python -m lp.gpuprov.digitalocean ready|sizes|offers [GPU]|ls [--json]     (read-only; never rents)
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

DEFAULT_BASE = "https://api.digitalocean.com/v2"
KEY_ENV = "DIGITALOCEAN_TOKEN"                       # the vault name too (lpc connect digitalocean)
KEY_ENVS = (KEY_ENV, "DIGITALOCEAN_ACCESS_TOKEN")    # doctl's name is read as well
BASE_ENV = "LP_GPUPROV_DIGITALOCEAN_BASE"
IMAGE_ENV = "LP_GPUPROV_DIGITALOCEAN_IMAGE"
IMAGE_NVIDIA = "gpu-h100x1-base"                     # DigitalOcean's AI/ML-ready NVIDIA image (drivers, CUDA)
IMAGE_AMD = "gpu-amd-base"                           # the same for AMD Instinct sizes
NAME_PREFIX = "lpc-"
NAME_MAX = 63
NAME_RE = re.compile(r"^lpc-(.+?)\.o([0-9a-f]{12})\.d(\d{9,11})(?:\.c(\d{9,11}))?$")
TAG = "lpc"
TAG_OWNER, TAG_DEADLINE, TAG_ID = "lpc-owner:", "lpc-deadline:", "lpc-id:"
SSH_USER = "root"
ANY_GPU = ("", "any", "gpu", "cheapest")
GONE_STATES = ("archive",)
DEADLINE_GRACE = 600        # another computer's droplet past its deadline: after this, anyone on the token may destroy it
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_HINT = "set %s" % KEY_ENV
PER_PAGE = 200
MAX_PAGES = 20
HOURS_PER_MONTH = 672.0     # DigitalOcean caps a month of hourly billing at 672 h
RETRY_HTTP = (429, 502, 503, 504)

# slug model part -> the name people type ("gpu-4000adax1-20gb" -> RTX 4000 Ada)
MODEL_NAMES = {"h100": "H100", "h200": "H200", "l40s": "L40S", "4000ada": "RTX 4000 Ada", "6000ada": "RTX 6000 Ada",
               "a100": "A100", "a6000": "RTX A6000", "mi300x": "MI300X", "mi325x": "MI325X", "mi350x": "MI350X",
               "mi300": "MI300X", "mi325": "MI325X", "mi350": "MI350X",
               "b200": "B200", "b300": "B300"}
SLUG_RE = re.compile(r"^gpu-([a-z0-9]+?)x(\d+)-(\d+)gb", re.I)

# what lpc connect needs to add DigitalOcean next to Vast (lp/gpurent/connect.py PROVIDERS / bridge SPECS)
CONNECT_SPEC = {"name": KEY_ENV, "hosts": ["api.digitalocean.com"],
                "url": "https://cloud.digitalocean.com/account/api/tokens", "check": DEFAULT_BASE + "/account"}


class DigitalOceanError(LpError):
    """an answer from DigitalOcean that is not a success (text already scrubbed of the token).
    code: 2 usage, 3 forbidden (token refused, GPU droplets not enabled), 5 no token, 12 network/provider down."""

    def __init__(self, msg, http=None, err=None, code=1):
        super().__init__(msg, code=code)
        self.http = http
        self.err = err or ""


class OfferTaken(LpError):
    """DigitalOcean had no room for that size in any region of the offer at create time: nothing was rented, try the next
    offer. What rent() raises is a subclass of this AND of lp.gpurent.providers.OfferTaken (or the class given as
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
    for n in KEY_ENVS:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return None


# ------------------------------------------------------------------ names, tags, matching
def _words(s):
    return [w for w in re.split(r"[^a-z0-9]+", str(s or "").lower()) if w and w not in ("nvidia", "amd", "geforce")]


def _tokens(s):
    """the words of s, each word also split where letters meet digits, and every two neighbours joined:
    'gpu-h100x1-80gb' -> {..., 'h100x1', 'h', '100', 'h100', 'x1', ...}; 'RTX 4090' -> {'rtx', '4090', 'rtx4090'}"""
    out = set()
    for w in _words(s):
        out.add(w)
        parts = re.findall(r"[a-z]+|\d+", w)
        out |= set(parts) | {a + b for a, b in zip(parts, parts[1:])}
    t = _words(s)
    return out | {a + b for a, b in zip(t, t[1:])}


def gpu_matches(gpu, *fields):
    """every word of the request is a word of the size (or neighbouring words joined): H100 matches gpu-h100x1-80gb,
    'RTX 4000 Ada' matches the RTX 4000 Ada size, A10 does not match A100, L4 does not match L40S, RTX4090 'RTX 4090'"""
    want = _words(gpu)
    have = set()
    for f in fields:
        have |= _tokens(f)
    return bool(want) and all(w in have for w in want)


def _blob(pub):
    """'ssh-ed25519 AAAA...' (type and key, the comment dropped) so the same key matches whatever its comment"""
    parts = str(pub or "").split()
    return " ".join(parts[:2])


def fingerprint(pub):
    """DigitalOcean's ssh key fingerprint: md5 of the key bytes, colon-separated hex; None when it does not decode"""
    parts = str(pub or "").split()
    if len(parts) < 2:
        return None
    try:
        b = parts[1]
        raw = base64.b64decode((b + "=" * (-len(b) % 4)).encode(), validate=True)
    except Exception:
        return None
    h = hashlib.md5(raw).hexdigest()
    return ":".join(h[i:i + 2] for i in range(0, 32, 2))


def _tag_safe(s):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(s))[:200]


def make_name(rec, owner):
    name = "%s%s.o%s.d%d.c%d" % (NAME_PREFIX, rec["id"], owner, int(rec["deadline"]), int(rec["created"]))
    if len(name) > NAME_MAX:
        name = "%s%s.o%s.d%d" % (NAME_PREFIX, rec["id"], owner, int(rec["deadline"]))
    if len(name) > NAME_MAX or not re.match(r"^[A-Za-z0-9.-]+$", name):
        raise LpError("record id %s does not fit a DigitalOcean droplet name" % rec["id"], code=2)
    return name


def make_tags(rec, owner):
    return [TAG, TAG_OWNER + owner, TAG_DEADLINE + str(int(rec["deadline"])), TAG_ID + _tag_safe(rec["id"])]


def parse_name(name):
    """(record id, owner, deadline, created or None), or None for a droplet lpc did not name"""
    m = NAME_RE.match(name) if isinstance(name, str) else None
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3)), int(m.group(4)) if m.group(4) else None


def lpc_mark(droplet):
    """(record id, owner, deadline, created or None) of an lpc droplet, or None. The name is the full promise; the tags
    only confirm it: a droplet whose lpc tags disagree with its name is not treated as lpc's (never destroyed by sweep)."""
    d = droplet if isinstance(droplet, dict) else {}
    p = parse_name(d.get("name"))
    if not p:
        return None
    tags = [t for t in (d.get("tags") or []) if isinstance(t, str)]
    own = [t[len(TAG_OWNER):] for t in tags if t.startswith(TAG_OWNER)]
    dl = [t[len(TAG_DEADLINE):] for t in tags if t.startswith(TAG_DEADLINE)]
    if own and own[0] != p[1]:
        return None
    if dl and dl[0] != str(p[2]):
        return None
    return p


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
    return policy.check_rent(dph, max_price, hours, credit=None)   # no balance check here: cap and price only


def _default_owner():
    from ..machine import store
    return store.owner_id()


def _default_known():
    from ..machine import store
    return [r.get("provider_id") for r in store.all_records()
            if r.get("provider") == "digitalocean" and r.get("provider_id")]


def _default_log(ev):
    try:
        from ..machine import store
        store.log_event(ev)
    except Exception:
        pass


def guard_note(idle_minutes, deadline_hhmm, hours):
    """the wording M5 shows for DigitalOcean instead of Vast's on-box 'auto-stop after N min idle'"""
    idle = (" Idle auto-stop (%d min) is not available on DigitalOcean." % idle_minutes) if idle_minutes else ""
    return ("DigitalOcean has no on-box auto-stop and a powered-off droplet still bills: lpc destroys it at %s (%g h) "
            "while lpc runs on this computer, or the next time lpc gpu runs here.%s Until then it bills; lpc gpu stop "
            "ends it." % (deadline_hhmm, hours, idle))


def _dph(size):
    """$/h of a size dict: price_hourly, else price_monthly / 672; None when neither is a number"""
    s = size if isinstance(size, dict) else {}
    for k, div in (("price_hourly", 1.0), ("price_monthly", HOURS_PER_MONTH)):
        v = s.get(k)
        if v is None or isinstance(v, bool):
            continue
        try:
            f = float(v) / div
        except (TypeError, ValueError):
            continue
        if f > 0:
            return round(f, 4)
    return None


def size_info(size):
    """one DigitalOcean size as lpc sees it, or None for a size that is not a GPU droplet"""
    s = size if isinstance(size, dict) else {}
    slug = s.get("slug")
    if not isinstance(slug, str) or not slug:
        return None
    gi = s.get("gpu_info") if isinstance(s.get("gpu_info"), dict) else {}
    m = SLUG_RE.match(slug)
    if not gi and not m:
        return None
    model = _safe(gi.get("model") or "", 60)
    part = m.group(1).lower() if m else ""
    try:
        gpus = int(gi.get("count") or (m.group(2) if m else 0)) or None
    except (TypeError, ValueError):
        gpus = None
    vram = None
    v = gi.get("vram") if isinstance(gi.get("vram"), dict) else {}
    try:
        vram = int(v.get("amount")) if v.get("amount") is not None else None
    except (TypeError, ValueError):
        vram = None
    if vram is None and m:
        total = int(m.group(3))
        vram = total // gpus if gpus and gpus > 1 and total % gpus == 0 and total // gpus >= 8 else total
    nice = MODEL_NAMES.get(part) or MODEL_NAMES.get(re.sub(r"^(nvidia|amd)_", "", model.lower()).replace("_", ""))
    desc = _safe(s.get("description") or "", 80)
    one = nice or desc or model or slug
    label = ("%dx %s" % (gpus, one)) if gpus and gpus > 1 and not re.match(r"^\s*\d+\s*x", one, re.I) else one
    regions = [_safe(r, 32) for r in (s.get("regions") if isinstance(s.get("regions"), list) else [])
               if isinstance(r, str) and r]
    try:
        disk = int(s.get("disk") or 0) or None
    except (TypeError, ValueError):
        disk = None
    vendor = "amd" if ("amd" in model.lower() or part.startswith("mi")) else "nvidia"
    return {"slug": _safe(slug, 64), "gpu": label, "gpus": gpus, "vram_gb": vram, "dph": _dph(s), "regions": regions,
            "available": s.get("available") is not False, "disk_gb": disk, "vendor": vendor,
            "match": (slug, desc, model, nice or "")}


class DigitalOceanRental:
    name = "digitalocean"
    title = "DigitalOcean (your token)"
    box_guard = False        # no on-box stop and power off does not end the bill: see guard_note()
    urlopen = None           # lp.gpuprov.bridge sets keyd's proxy opener for a vault token (placeholder)

    def __init__(self, key=None, base=None, save=None, known_ids=None, say=None, sleep=time.sleep, stop_timeout=180,
                 stop_step=5, timeout=20, policy_check=None, owner=None, log=None, offer_taken=None, now=None,
                 connect_hint=DEFAULT_HINT, image=None):
        self._key = key or env_key          # a callable; the value itself is never kept on the object
        self._base = (base or os.environ.get(BASE_ENV) or DEFAULT_BASE).rstrip("/")
        self._save = save                   # REQUIRED to rent: M5 passes records.save
        self._known = known_ids or _default_known
        self._say = say or _default_say
        self._sleep = sleep
        self._policy = policy_check or _default_policy
        self._owner = owner or _default_owner
        self._log = log or _default_log
        self._offer_taken = offer_taken
        self._now = now or util.now
        self._hint = connect_hint
        self._image = image
        self.stop_timeout, self.stop_step, self.timeout = stop_timeout, stop_step, timeout
        self.notes = []
        self.adopted = []

    def __repr__(self):
        return "<DigitalOceanRental base=%s>" % self._base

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
        return "%s must be https:// (plain http only for localhost), so the token never travels in cleartext" % BASE_ENV

    def _scrub(self, text, k=None):
        s = str(text if text is not None else "")
        k = k or self._secret()
        if k:
            s = s.replace(k, "***").replace(urllib.parse.quote(k, safe=""), "***")
        return _safe(s)

    def _once(self, method, path, body, k):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self._base + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + k, "Accept": "application/json",
                                              "Content-Type": "application/json", "User-Agent": "lpc-gpuprov"})
        try:
            with (self.urlopen or urllib.request.urlopen)(req, timeout=self.timeout) as r:
                status = getattr(r, "status", 200)
                raw = r.read() if status != 204 else b""
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read() or b"{}")
            except Exception:
                d = {}
            d = d if isinstance(d, dict) else {}
            msg = d.get("message") or d.get("error") or ("HTTP %s" % e.code)
            if not isinstance(msg, str):
                msg = "HTTP %s" % e.code
            eid = d.get("id") if isinstance(d.get("id"), str) else ""
            code = 3 if e.code in (401, 403) else 12 if (e.code >= 500 or e.code == 429) else 1
            ra = None
            try:
                ra = float(e.headers.get("Retry-After")) if e.headers and e.headers.get("Retry-After") else None
            except (TypeError, ValueError):
                ra = None
            err = DigitalOceanError("DigitalOcean: %s" % self._scrub(msg, k), http=e.code, err=_safe(eid, 80), code=code)
            err.retry_after = ra
            raise err
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or type(e).__name__
            raise DigitalOceanError("DigitalOcean does not answer (%s)" % self._scrub(reason, k), code=12)
        if not raw or not raw.strip():
            return {}
        try:
            d = json.loads(raw)
        except ValueError:
            raise DigitalOceanError("DigitalOcean answered something that is not JSON", code=12)
        if not isinstance(d, dict):
            raise DigitalOceanError("DigitalOcean answered in a shape lpc does not know (%s %s)"
                                    % (method, path.split("?")[0]), code=12)
        return d

    def _call(self, method, path, body=None, retries=None):
        bad = self._base_problem()
        if bad:
            raise DigitalOceanError(bad, code=2)
        k = self._secret()
        if not k:
            raise DigitalOceanError("no DigitalOcean token: %s" % self._hint, code=5)
        tries = (2 if method == "GET" else 0) if retries is None else retries
        while True:
            try:
                return self._once(method, path, body, k)
            except DigitalOceanError as e:
                if tries <= 0 or e.http not in RETRY_HTTP:
                    raise
                tries -= 1
                self._sleep(min(getattr(e, "retry_after", None) or 2.0, 5.0))

    def _member(self, d, name, kind, what):
        v = d.get(name)
        if v is None:
            v = kind()
        if not isinstance(v, kind):
            raise DigitalOceanError("DigitalOcean answered in a shape lpc does not know (%s)" % what, code=12)
        return v

    def _pages(self, path, member):
        """every item of a paged list (page/per_page, up to MAX_PAGES pages)"""
        out = []
        sep = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            d = self._call("GET", "%s%spage=%d&per_page=%d" % (path, sep, page, PER_PAGE))
            items = self._member(d, member, list, "GET %s" % path.split("?")[0])
            out += [i for i in items if isinstance(i, dict)]
            links = d.get("links") if isinstance(d.get("links"), dict) else {}
            pages = links.get("pages") if isinstance(links.get("pages"), dict) else {}
            if not items or len(items) < PER_PAGE or not pages.get("next"):
                break
        return out

    # ------------------------------------------------------------------ RentalProvider
    def ready(self):
        bad = self._base_problem()
        if bad:
            return False, bad
        if self._secret():
            return True, ""
        return False, "no DigitalOcean token yet: %s (kept in your local vault, never printed)" % self._hint

    def sizes(self):
        """every GPU droplet size DigitalOcean lists (available or not), as size_info dicts"""
        return [i for i in (size_info(s) for s in self._pages("/sizes", "sizes")) if i]

    def offers(self, gpu, disk_gb=30, limit=5):
        self.notes = []
        any_gpu = str(gpu or "").strip().lower() in ANY_GPU
        out, no_room = [], []
        for s in self.sizes():
            if not any_gpu and not gpu_matches(gpu, *s["match"]):
                continue
            if s["disk_gb"] and disk_gb and s["disk_gb"] < int(disk_gb):
                continue
            if not s["available"] or not s["regions"]:
                no_room.append(s["slug"])
                continue
            if s["dph"] is None:
                continue
            out.append({"provider": self.name, "id": s["slug"], "gpu": s["gpu"], "dph": s["dph"], "where": s["regions"][0],
                        "region": s["regions"][0], "regions": list(s["regions"]), "reliability": None,
                        "vram_gb": s["vram_gb"], "gpus": s["gpus"], "disk_gb": s["disk_gb"] or disk_gb,
                        "vendor": s["vendor"]})
        out.sort(key=lambda o: (o["dph"], o["id"]))
        if no_room:
            note = "DigitalOcean has no region for %s right now (skipped)" % ", ".join(sorted(no_room))
            self.notes.append(note)
            self._say(note)
        return out[:int(limit)] if limit else out

    def _ensure_key(self, pub, rec_id):
        blob = _blob(pub)
        if not blob:
            raise LpError("no ssh public key to give DigitalOcean", code=2)
        fp = fingerprint(blob)
        for k in self._pages("/account/keys", "ssh_keys"):
            if (fp and k.get("fingerprint") == fp) or _blob(k.get("public_key")) == blob:
                return k.get("id") if k.get("id") is not None else k.get("fingerprint")
        try:
            d = self._call("POST", "/account/keys", {"name": NAME_PREFIX + str(rec_id), "public_key": blob})
        except DigitalOceanError as e:
            if e.http == 422 and fp:       # "SSH Key is already in use on your account": the fingerprint names it
                return fp
            raise
        k = d.get("ssh_key") if isinstance(d.get("ssh_key"), dict) else {}
        kid = k.get("id") if k.get("id") is not None else (k.get("fingerprint") or fp)
        if kid is None:
            raise DigitalOceanError("DigitalOcean did not say which ssh key it stored", code=12)
        return kid

    def _image_for(self, offer, opts):
        img = opts.get("do_image") or self._image or os.environ.get(IMAGE_ENV)
        if img:
            return str(img)
        return IMAGE_AMD if offer.get("vendor") == "amd" else IMAGE_NVIDIA

    @staticmethod
    def _no_room(e):
        low = ("%s %s" % (e.err, e)).lower()
        return e.http in (409, 422) and any(w in low for w in ("not available", "capacity", "sold out", "offer_taken",
                                                               "unavailable", "no room", "out of stock"))

    def _find_by_name(self, label):
        """The droplet named label, or None when the account listing says there is none.

        A listing that fails (network, 5xx, odd shape) raises: "could not check" must never read as "not there"."""
        for d in self._pages("/droplets?tag_name=%s" % TAG, "droplets"):
            if d.get("name") == label and d.get("id") is not None:
                return d
        return None

    def _check_failed(self, what, label, err):
        return DigitalOceanError("%s; lpc could not check the account (%s), so a droplet named %s may exist and bill: "
                                 "run lpc gpu ls, and lpc gpu stop if it is there" % (what, err, label),
                                 http=getattr(err, "http", None), err=getattr(err, "err", None), code=12)

    def rent(self, rec, offer, pub, opts):
        if self._save is None:
            raise LpError("DigitalOcean rental needs a save hook (records.save): without it a droplet could bill with "
                          "nothing tracking it, so nothing was rented", code=2)
        opts = opts or {}
        if opts.get("max_price") is None or not opts.get("hours"):
            raise LpError("DigitalOcean rental needs opts max_price and hours (the spend guard checks both); nothing was "
                          "rented", code=2)
        hours = float(opts["hours"])
        decision = self._policy(offer["dph"], float(opts["max_price"]), hours)   # raises SpendRefused (code 4)
        regions = [r for r in ([offer.get("region")] + list(offer.get("regions") or [])) if r]
        regions = list(dict.fromkeys(regions))
        if not regions:
            raise _taken_class(self._offer_taken)("%s has no region with room" % offer.get("id"))
        now = self._now()
        rec.setdefault("created", now)
        if not rec.get("deadline"):
            rec["deadline"] = int(now + hours * 3600)
        rec.setdefault("max_hours", hours)
        owner = self._owner()
        label = make_name(rec, owner)
        key_id = self._ensure_key(pub, rec["id"])
        image = self._image_for(offer, opts)
        rec.update({"provider": self.name, "gpu": offer.get("gpu"), "dph": offer.get("dph"), "offer_id": offer["id"],
                    "geo": offer.get("where"), "region": regions[0], "disk_gb": offer.get("disk_gb"), "label": label,
                    "image": image, "box_guard": False})
        self._save(rec)
        last = None
        d = None
        for region in regions:
            body = {"name": label, "region": region, "size": offer["id"], "image": image, "ssh_keys": [key_id],
                    "tags": make_tags(rec, owner), "monitoring": False, "ipv6": False}
            try:
                d = self._call("POST", "/droplets", body)
                rec["region"] = region
                break
            except DigitalOceanError as e:
                if self._no_room(e):
                    last = region
                    continue
                if e.http is not None and 400 <= e.http < 500:     # refused (token, GPU access, bad size): nothing made
                    raise
                try:
                    found = self._find_by_name(label)  # the create may have happened (timeout, 5xx after the fact)
                except LpError as le:
                    raise self._check_failed(str(e), label, le)
                if found is None:
                    raise DigitalOceanError("%s; it is not on the account, so nothing bills (check with lpc gpu ls)"
                                            % e, http=e.http, err=e.err, code=e.code)
                d = {"droplet": found}
                reg = found.get("region") if isinstance(found.get("region"), dict) else {}
                rec["region"] = _safe(reg.get("slug") or region, 32)
                break
        if d is None:
            raise _taken_class(self._offer_taken)("DigitalOcean has no %s left in %s right now"
                                                  % (offer["id"], ", ".join(regions) if last else regions[0]))
        drop = d.get("droplet") if isinstance(d.get("droplet"), dict) else {}
        did = drop.get("id")
        if did is None or isinstance(did, bool):
            try:
                found = self._find_by_name(label)
            except LpError as le:
                raise self._check_failed("DigitalOcean did not say which droplet it started for %s" % offer["id"],
                                         label, le)
            did = found.get("id") if found else None
        if did is None:
            raise LpError("DigitalOcean started nothing for %s (check with lpc gpu ls: a droplet named %s would bill)"
                          % (offer["id"], label), code=12)
        rec.update({"provider_id": str(did), "billing_start": util.now()})
        self._save(rec)
        self._log({"event": "rent", "id": rec["id"], "provider": self.name, "provider_id": str(did), "gpu": rec["gpu"],
                   "dph": rec["dph"], "max_hours": hours, "deadline": rec["deadline"], "geo": rec.get("region"),
                   "decision": decision, "via": "lpc gpu"})

    def _get(self, did):
        try:
            d = self._call("GET", "/droplets/%s" % urllib.parse.quote(str(did), safe=""))
        except DigitalOceanError as e:
            if e.http == 404:
                return None
            raise
        drop = d.get("droplet")
        if drop is None:
            return None
        if not isinstance(drop, dict):
            raise DigitalOceanError("DigitalOcean answered in a shape lpc does not know (GET droplet)", code=12)
        return drop

    @staticmethod
    def _ip(drop):
        nets = drop.get("networks") if isinstance(drop.get("networks"), dict) else {}
        for n in (nets.get("v4") if isinstance(nets.get("v4"), list) else []):
            if isinstance(n, dict) and n.get("type") == "public":
                ip = str(n.get("ip_address") or "").strip()
                if ip and re.match(r"^[0-9.]+$", ip):
                    return ip
        return None

    def poll(self, rec):
        d = self._get(rec["provider_id"])
        if not d:
            return {"state": "gone", "msg": "DigitalOcean no longer has it", "conn": None}
        st = _safe(d.get("status") or "new", 40)
        if st in GONE_STATES:
            return {"state": "gone", "msg": st, "conn": None}
        if st == "active":
            ip = self._ip(d)
            if ip:
                return {"state": "running", "msg": "starting ssh", "conn": {"host": ip, "port": 22, "user": SSH_USER}}
            return {"state": "loading", "msg": "active, waiting for an ip", "conn": None}
        return {"state": "loading", "msg": {"new": "creating", "off": "powered off (it still bills)"}.get(st, st),
                "conn": None}

    def status(self, rec):
        """what lpc gpu ls shows: state, DigitalOcean status, ip, $/h, cost so far (from billing_start), region, size"""
        d = self._get(rec.get("provider_id")) if rec.get("provider_id") else None
        dph = rec.get("dph")
        if d and isinstance(d.get("size"), dict):
            dph = _dph(d["size"]) or dph
        start = rec.get("billing_start") or rec.get("created")
        cost = None
        if dph and start:
            cost = round(max(self._now() - int(start), 0) / 3600.0 * float(dph), 4)
        if not d:
            return {"state": "gone", "status": None, "ip": None, "dph": dph, "cost": cost, "region": rec.get("region"),
                    "size": rec.get("offer_id")}
        reg = d.get("region") if isinstance(d.get("region"), dict) else {}
        st = _safe(d.get("status") or "new", 40)
        state = "gone" if st in GONE_STATES else "running" if st == "active" and self._ip(d) else "loading"
        return {"state": state, "status": st, "ip": self._ip(d), "dph": dph, "cost": cost,
                "region": _safe(reg.get("slug") or rec.get("region") or "", 32),
                "size": _safe(d.get("size_slug") or rec.get("offer_id") or "", 64)}

    def after_ssh(self, rec, run):
        """nothing to check on the droplet: it carries no guard (box_guard = False, see guard_note)"""
        return None

    def gone(self, rec):
        did = rec.get("provider_id")
        if not did:
            return True
        d = self._get(did)
        return d is None or d.get("status") in GONE_STATES

    def power_off(self, rec):
        """power the droplet off (ends the workload, NOT the bill). True when DigitalOcean took the action."""
        did = rec.get("provider_id")
        if not did:
            return False
        try:
            self._call("POST", "/droplets/%s/actions" % urllib.parse.quote(str(did), safe=""), {"type": "power_off"})
            return True
        except DigitalOceanError as e:
            if e.http == 404:
                return False
            raise

    def _destroy(self, did):
        """DELETE, retried while DigitalOcean says the droplet has a pending event (a create or power action running)"""
        tries = max(int(self.stop_timeout // max(self.stop_step, 1)), 1)
        while True:
            try:
                self._call("DELETE", "/droplets/%s" % urllib.parse.quote(str(did), safe=""))
                return
            except DigitalOceanError as e:
                if e.http == 404:
                    return
                pending = e.http == 422 and "pending" in str(e).lower()
                if not pending or tries <= 0:
                    raise
                tries -= 1
                self._sleep(self.stop_step)

    def stop(self, rec):
        did = rec.get("provider_id")
        if not did:
            return
        try:
            self._destroy(did)
        except DigitalOceanError as e:
            off = ""
            try:
                if self.power_off(rec):
                    off = " It was powered off, but a powered-off droplet still bills."
            except LpError:
                pass
            raise LpError("could not destroy DigitalOcean droplet %s: %s.%s Run lpc gpu stop %s again"
                          % (did, e, off, rec.get("id", "")), code=e.code if e.code in (3, 12) else 1)
        tries = max(int(self.stop_timeout // max(self.stop_step, 1)), 1)
        last = ""
        while True:
            try:
                if self.gone(rec):
                    return
            except DigitalOceanError as e:
                last = " (%s)" % e
            if tries <= 0:
                raise LpError("DigitalOcean droplet %s is still there %ds after destroy%s; it may still bill: run lpc gpu "
                              "stop %s again" % (did, self.stop_timeout, last, rec.get("id", "")), code=12)
            tries -= 1
            self._sleep(self.stop_step)

    def _listed(self):
        return {str(d.get("id")): d for d in self._pages("/droplets", "droplets") if d.get("id") is not None}

    def sweep(self, listed=None):
        """destroy lpc droplets past their deadline: this computer's at the deadline, other computers' after
        DEADLINE_GRACE (no on-box stop, so the deadline in the name is the only promise). Notes."""
        notes = []
        if listed is None:
            try:
                listed = self._listed()
            except LpError as e:
                return ["digitalocean list failed: %s" % str(e)[:160]]
        me, now = self._owner(), self._now()
        for did, d in listed.items():
            p = lpc_mark(d)
            if not p or d.get("status") in GONE_STATES or d.get("_lpc_destroying"):
                continue
            mid, owner, deadline, _ = p
            due = deadline if owner == me else deadline + DEADLINE_GRACE
            if now <= due:
                continue
            try:
                self._destroy(did)
                d["_lpc_destroying"] = True
                self._log({"event": "deadline-stop", "provider": self.name, "provider_id": did, "id": mid,
                           "deadline": deadline, "mine": owner == me})
                notes.append("destroyed %s (digitalocean %s): past its deadline" % (_safe(mid, 64), _safe(did, 64)))
            except LpError as e:
                notes.append("COULD NOT DESTROY %s (digitalocean %s), past its deadline: %s"
                             % (_safe(mid, 64), _safe(did, 64), str(e)[:160]))
        return notes

    def adopt(self):
        """sweep past-deadline droplets, then put this computer's lpc droplets that it does not track (a crash between
        create and save) back through the save hook; also in self.adopted. Other computers' droplets are left alone."""
        self.adopted = []
        try:
            listed = self._listed()
            notes = self.sweep(listed)
            me = self._owner()
            known = {str(x) for x in (self._known() or ())}
        except LpError as e:
            return ["digitalocean list failed: %s" % str(e)[:160]]
        except Exception as e:      # the local records could not be read: say so, adopt nothing
            return ["digitalocean adopt skipped: %s" % _safe(e, 160)]
        for did, d in listed.items():
            p = lpc_mark(d)
            if not p or did in known or d.get("status") in GONE_STATES or d.get("_lpc_destroying"):
                continue
            mid, owner, deadline, created = p
            if owner != me:
                continue
            size = d.get("size") if isinstance(d.get("size"), dict) else {}
            info = size_info(dict(size, slug=size.get("slug") or d.get("size_slug"))) or {}
            start = created or self._now()
            reg = d.get("region") if isinstance(d.get("region"), dict) else {}
            rec = {"id": mid, "lpc": True, "provider": self.name, "provider_id": did, "state": "running",
                   "label": _safe(d.get("name"), NAME_MAX), "gpu": info.get("gpu") or _safe(d.get("size_slug") or "", 64),
                   "dph": _dph(size), "region": _safe(reg.get("slug") or "", 32), "offer_id": _safe(d.get("size_slug") or "", 64),
                   "created": start, "billing_start": start, "deadline": deadline,
                   "max_hours": round(max(deadline - start, 0) / 3600.0, 2), "box_guard": False,
                   "end_reason": None, "ended": None}
            if self._save is not None:
                self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (digitalocean %s) that this computer rented and lost track of"
                         % (_safe(mid, 64), _safe(did, 64)))
        return notes

    def lpc_droplets(self):
        """the lpc-named droplets on the account: [{id, name, record, owner, deadline, status, size, region, dph}]"""
        out = []
        for did, d in self._listed().items():
            p = lpc_mark(d)
            if not p:
                continue
            reg = d.get("region") if isinstance(d.get("region"), dict) else {}
            out.append({"id": did, "name": _safe(d.get("name"), NAME_MAX), "record": p[0], "owner": p[1], "deadline": p[2],
                        "status": _safe(d.get("status") or "", 40), "size": _safe(d.get("size_slug") or "", 64),
                        "region": _safe(reg.get("slug") or "", 32), "dph": _dph(d.get("size"))})
        return out


# ------------------------------------------------------------------ read-only command (never rents)
def main(argv=None):
    """python -m lp.gpuprov.digitalocean ready|sizes|offers [GPU]|ls [--json]. Exit 0 ok, 5 no token, 3 refused,
    12 DigitalOcean down, 2 usage, 1 other."""
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    cmd = argv[0] if argv else "ready"
    out = sys.stdout

    def emit(obj, text):
        out.write((json.dumps(obj, sort_keys=True) if as_json else text) + "\n")

    p = DigitalOceanRental(say=lambda m: None)
    try:
        if cmd == "ready":
            ok, why = p.ready()
            emit({"ok": ok, "provider": p.name, "why": why}, "ready" if ok else why)
            return 0 if ok else 5
        if cmd == "sizes":
            rows = [{k: v for k, v in s.items() if k != "match"} for s in p.sizes()]
            emit({"ok": True, "sizes": rows}, "\n".join("%-24s %-18s $%.2f/h %s" % (s["slug"], s["gpu"], s["dph"] or 0,
                                                                                   ",".join(s["regions"]) or "-")
                                                         for s in rows) or "no GPU sizes")
            return 0
        if cmd == "offers":
            gpu = argv[1] if len(argv) > 1 else "any"
            rows = p.offers(gpu, disk_gb=0, limit=0)
            emit({"ok": True, "gpu": gpu, "offers": rows, "notes": p.notes},
                 "\n".join("%-24s %-18s $%.2f/h %s" % (o["id"], o["gpu"], o["dph"], o["region"]) for o in rows)
                 or "no offer for %s" % gpu)
            return 0
        if cmd == "ls":
            rows = p.lpc_droplets()
            emit({"ok": True, "droplets": rows}, "\n".join("%s %s %s %s" % (d["id"], d["name"], d["status"], d["size"])
                                                           for d in rows) or "no lpc droplets")
            return 0
        emit({"ok": False, "error": "usage: ready|sizes|offers [GPU]|ls [--json]"},
             "usage: python -m lp.gpuprov.digitalocean ready|sizes|offers [GPU]|ls [--json]")
        return 2
    except LpError as e:
        code = e.code if isinstance(getattr(e, "code", None), int) and e.code else 1
        emit({"ok": False, "error": _safe(str(e))}, "lpc: %s" % _safe(str(e)))
        return code


if __name__ == "__main__":
    sys.exit(main())
