"""Vultr Cloud GPU rental with the user's own Vultr key, duck-typed to lp.gpurent.providers.RentalProvider.

    p = VultrRental(save=records.save)  # key from env VULTR_API_KEY; the bridge passes key=<getter> (vault placeholder via keyd)
    p.ready()                          -> (True, "") or (False, how to add the key)
    p.verify()                         -> asks Vultr (GET /account) whether the key works
    p.offers("A100", disk_gb=30)       -> [offer], cheapest first: one per (GPU plan, region with stock); offer["dph"] is $/h
                                          all-in (Vultr GPU plans include vCPU, RAM and disk)
    p.rent(rec, offer, pub, opts)      -> spend check, the user's PUBLIC ssh key uploaded once (reused by content), instance
                                          created with label lpc-<owner>-<rec id>-d<deadline> and tags lpc, lpc-o<owner>,
                                          lpc-r<rec id>, lpc-d<deadline>; sets rec["provider_id"]. Refuses without a save hook.
    p.poll(rec)                        -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)              -> arms an on-box guard that powers the box off at the deadline and after N idle minutes
    p.stop(rec)                        -> destroys (retries a refused/failed delete), returns only once Vultr no longer lists it
    p.gone(rec)                        -> True when Vultr no longer has it
    p.sweep()                          -> destroys this computer's lpc boxes that are past their deadline or powered off
                                          (a powered-off one only once it ran or is older than BOOT_GRACE)
                                          (other computers' boxes past deadline + DEADLINE_GRACE); notes
    p.adopt()                          -> notes; instances tagged lpc-o<this computer's owner id> that no record knows get a record

Vultr bills a stopped (halted) instance like a running one: "stop" here is always destroy. The on-box guard can only power
the box off (the account key never goes onto the box), so a powered-off lpc box is destroyed by lpc the next time it looks
(poll once it ran, sweep, lpc gpu ls). See WIRING at the end of this docstring.

The key goes only into the Authorization header (never a URL or body) and every error text is scrubbed of it and of
terminal escapes before it is raised. Vultr's create answer carries a default root password: it is dropped at once,
never stored or printed (login is by the uploaded public key). Base URL: env LP_GPUPROV_VULTR_BASE (tests point it at a
fake server), default https://api.vultr.com/v2; plain http only for localhost, so the key never travels in cleartext.

Read-only CLI for agents and checks:  python -m lp.gpuprov.vultr ready|offers [GPU] [--disk GB] [--limit N] [--offline] [--json]
Exit codes follow lp/lpc/out.py EXIT: 0 ok, 1 error, 2 usage, 6 not found, 7 limit (above max price, Vultr billing 402,
rate limit), 9 missing_dependency (no Vultr key), 12 network (Vultr down or odd answer), 13 forbidden (key refused / IP not
allowed by Vultr's API access control). In --json mode even a usage error is one JSON object.

WIRING (for the owner of lp/gpuprov/bridge.py and M5; this module does not touch them):
  * bridge.SPECS["vultr"] = {"module": "vultr", "cls": "VultrRental", "title": "Vultr (your key)", "env": ("VULTR_API_KEY",),
      "hosts": ["api.vultr.com"], "url": "https://my.vultr.com/settings/#settingsapi", "check": "https://api.vultr.com/v2/account",
      "idle_stop": False, "stop_text": STOP_TEXT}   (CONNECT_SPEC below has the same values)
  * build_inner: VultrRental takes the runpod-style hooks: key, base, save, known_ids, owner_id, load (+ policy_check=_policy,
    sleep, clock). bridge.m5_code for "vultr": {2: USAGE, 6: NOT_FOUND, 7: LIMIT, 9: NO_KEY, 12: NETWORK, 13: FORBIDDEN}.
  * OfferTaken / RentUnknown here have the runpod names, so bridge._m5_error and Bridged.rent's RentUnknown path work as is.
  * reap: call VultrRental.sweep() from bridge.reap (or M5's timer) so past-deadline and powered-off boxes are destroyed.
  * Fractional GPU plans (e.g. 1/20 of an A100) are offers too; offer["vram_gb"] and the name say how much. Default image is
    Ubuntu 22.04 x64 (os_id 1743; opts["os_id"] overrides): NVIDIA driver presence on it is not verified against real Vultr.
  * Nothing here was run against the real Vultr API (fake server tests only).
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from ..util import LpError, scrub_keys, term_safe

DEFAULT_BASE = "https://api.vultr.com/v2"
BASE_ENV = "LP_GPUPROV_VULTR_BASE"
KEY_ENV = "VULTR_API_KEY"
HOURS_PER_MONTH = 730.0
DEFAULT_OS_ID = 1743                 # Ubuntu 22.04 LTS x64
SSH_USER = "root"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
DEADLINE_GRACE = 600                 # another computer's box past its deadline: after this, anyone on the key may destroy it
MAX_PAGES = 20
ANY_GPU = ("", "any", "gpu", "cheapest")
LABEL_RE = re.compile(r"^lpc-([0-9a-f]{12})-(.+?)(?:-d(\d{9,11}))?$")
REC_ID_RE = re.compile(r"^gpu-[A-Za-z0-9_\-]{1,64}$")
# stock wording only: a create refused with one of these means "no stock of that plan there", so the next offer is tried.
# Billing / account-limit wording is checked first and is never OfferTaken (the user must see the real cause).
TAKEN_HINTS = ("not available", "unavailable", "out of stock", "sold out", "no capacity", "insufficient stock",
               "insufficient capacity", "not enough stock", "not enough capacity", "plan is not", "temporarily unavailable")
LIMIT_HINTS = ("balance", "credit", "payment", "billing", "funds", "insufficient", "not enough", "limit", "maximum",
               "quota", "exceed")
BOOT_GRACE = 1800                    # a powered-off box younger than this (and never ready) may still be starting: sweep spares it
LOST_LOOKUPS = (2, 4, 8, 16)         # sleeps between label lookups after a lost create (about 30 s in all)
OFFERS_BUDGET = 25.0                 # seconds for all per-region stock checks together (they run in parallel)
STOCK_TIMEOUT = 8.0
STOCK_WORKERS = 8
KEY_HELP = ("no Vultr key yet: lpc connect vultr (stored in your local vault, never printed), "
            "or set VULTR_API_KEY (my.vultr.com > Account > API)")
STOP_TEXT = ("Vultr has no billing stop on the box: it powers itself off at %(at)s (%(hours)g h)%(idle)s and lpc destroys "
             "it the next time lpc gpu runs here; a powered-off Vultr box still bills until then")
CONNECT_SPEC = {"name": KEY_ENV, "hosts": ["api.vultr.com"], "url": "https://my.vultr.com/settings/#settingsapi",
                "check": DEFAULT_BASE + "/account"}

# lp/lpc/out.py EXIT codes (numbers only: this module must import without lp.lpc)
EXIT_USAGE, EXIT_NOT_FOUND, EXIT_LIMIT, EXIT_NO_KEY, EXIT_NETWORK, EXIT_FORBIDDEN = 2, 6, 7, 9, 12, 13


class VultrError(LpError):
    """an answer from Vultr that is not a success (text already scrubbed of the key); http is the status or None"""

    def __init__(self, msg, code=1, http=None, detail=""):
        super().__init__(msg, code=code)
        self.http = http
        self.detail = detail          # Vultr's own error text (scrubbed), "" when the answer had none


class OfferTaken(LpError):
    """Vultr has no stock of that plan in that region right now: nothing was rented, try the next offer"""
    offer_taken = True


class RentUnknown(LpError):
    """the create call got no answer and Vultr could not be asked whether the box started: it MAY bill (adopt finds it)"""


def env_key():
    return os.environ.get(KEY_ENV) or None


def _num(v, cast=float, default=0):
    try:
        return cast(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _words(s):
    return [w for w in re.split(r"[^a-z0-9]+", str(s or "").lower()) if w and w not in ("nvidia", "geforce", "amd", "vcg")]


def _tokens(*fields):
    """every word of the fields, plus each two neighbouring words joined ('rtx','4090' -> 'rtx4090')"""
    out = set()
    for f in fields:
        t = _words(f)
        out |= set(t) | {a + b for a, b in zip(t, t[1:])}
    return out


def gpu_name(plan):
    """'NVIDIA_A100' -> 'A100'; 'NVIDIA_RTX_4090' -> 'RTX 4090'; with the vRAM for a fractional plan"""
    g = str(plan.get("gpu_type") or "")
    g = re.sub(r"^(NVIDIA|AMD)[_ ]+", "", g, flags=re.I).replace("_", " ").strip()
    return term_safe(g)[:60] or "GPU"


def gpu_matches(want, plan):
    """every word of the request is a word (or two neighbouring words joined) of the plan's GPU type: A100 matches
    NVIDIA_A100 but A10 does not; RTX4090 / 4090 / 'rtx 4090' match NVIDIA_RTX_4090; L40 does not match L40S"""
    w = _words(want)
    if not w or " ".join(w) in ANY_GPU:
        return True
    have = _tokens(plan.get("gpu_type"))
    return all(x in have for x in w)


def is_gpu_plan(plan):
    return isinstance(plan, dict) and bool(plan.get("id")) and bool(plan.get("gpu_type")) \
        and str(plan.get("type") or "vcg").startswith(("vcg", "vbm", "gpu"))


def plan_dph(plan):
    h = _num(plan.get("hourly_cost"), float, 0.0)
    if h > 0:
        return h
    return _num(plan.get("monthly_cost"), float, 0.0) / HOURS_PER_MONTH


def _blob(pub):
    """'ssh-ed25519 AAAA...' (type and key, the comment dropped) so the same key matches whatever its comment"""
    return " ".join(str(pub or "").split()[:2])


def check_public_key(pub):
    """only an OpenSSH PUBLIC key may ever be uploaded"""
    b = _blob(pub)
    if "PRIVATE" in str(pub or "").upper() or not re.fullmatch(
            r"(ssh-(ed25519|rsa|dss)|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com) "
            r"[A-Za-z0-9+/=]{16,}", b):
        raise LpError("that is not an OpenSSH public key: lpc uploads only the public half of your ssh key", code=EXIT_USAGE)
    return b


def _iso_ts(s):
    """Vultr's date_created ('2027-01-02T10:00:00+00:00') -> unix time, or None"""
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _default_owner():
    from ..machine import store
    return store.owner_id()


def _default_known():
    try:
        from ..machine import store
        return {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}
    except Exception:
        return set()


def _default_load(mid):
    try:
        from ..machine import store
        rec = store.load(mid)
        return rec if isinstance(rec, dict) and rec.get("id") == mid else None
    except Exception:
        return None


# On-box guard, started over ssh once the box answers. It can only power the box off (no key on the box); lpc destroys a
# powered-off lpc box the next time it looks. Idle = no ssh login (who), no established ssh connection on :22 (ss / netstat: covers ssh host cmd,
# rsync, port forwards, the lpws proxy) and GPU use under 5 % for IDLE minutes.
GUARD = r"""mkdir -p /root/.lpc && cat > /root/.lpc/guard.sh <<'LPCEOF'
#!/bin/sh
end=$(( $(date +%s) + $1 )); idle_max=$(( $2 * 60 )); idle=0
while :; do
  now=$(date +%s)
  [ "$now" -ge "$end" ] && { sync; poweroff; exit 0; }
  if [ "$idle_max" -gt 0 ]; then
    s=$(who 2>/dev/null | wc -l); n=0
    if command -v ss >/dev/null 2>&1; then n=$(ss -Htn state established '( sport = :22 )' 2>/dev/null | wc -l)
    elif command -v netstat >/dev/null 2>&1; then n=$(netstat -tn 2>/dev/null | awk '$4 ~ /:22$/ && $6 == "ESTABLISHED"' | wc -l); fi
    s=$(( ${s:-0} + ${n:-0} )); g=0
    command -v nvidia-smi >/dev/null 2>&1 && g=$(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null | sort -n | tail -1)
    if [ "${s:-0}" -eq 0 ] && [ "${g:-0}" -lt 5 ]; then idle=$((idle + 30)); else idle=0; fi
    [ "$idle" -ge "$idle_max" ] && { sync; poweroff; exit 0; }
  fi
  sleep 30
done
LPCEOF
if command -v poweroff >/dev/null 2>&1; then
  nohup sh /root/.lpc/guard.sh SECS IDLE >/dev/null 2>&1 &
  echo guard-ok
else
  echo guard-missing
fi"""


class VultrRental:
    name = "vultr"
    title = "Vultr (your key)"
    idle_stop = False                 # the guard powers off; billing ends only when lpc destroys it (STOP_TEXT)
    box_guard = False
    urlopen = None                    # lp.gpuprov.bridge may set keyd's proxy opener for a vault key (placeholder)

    def __init__(self, key=None, base=None, owner_id=None, known_ids=None, save=None, load=None, policy_check=None,
                 timeout=20.0, destroy_tries=4, stop_tries=24, stop_interval=5.0, clock=time.time, sleep=time.sleep,
                 os_id=DEFAULT_OS_ID):
        """key: getter returning the key or None (default env VULTR_API_KEY); owner_id: getter for this computer's ledger id;
        known_ids: getter for provider ids the records know; save(rec): persists a record (REQUIRED to rent);
        load(mid): the record with that id or None; policy_check(dph, max_price, hours): raises to refuse the spend."""
        self._key = key or env_key
        self._base = base
        self._owner = owner_id or _default_owner
        self._known = known_ids or _default_known
        self._save = save
        self._load = load or _default_load
        self._policy = policy_check
        self.timeout = timeout
        self.destroy_tries = destroy_tries
        self.stop_tries = stop_tries
        self.stop_interval = stop_interval
        self._clock = clock
        self._sleep = sleep
        self.os_id = os_id
        self.adopted = []
        self.notes = []
        self._regions = None

    # ------------------------------------------------------------ http
    @property
    def base(self):
        b = (self._base or os.environ.get(BASE_ENV) or DEFAULT_BASE).rstrip("/")
        u = urllib.parse.urlsplit(b)
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in LOCAL_HOSTS):
            raise LpError("the Vultr API base must be https (plain http only for localhost): %s" % term_safe(b)[:80],
                          code=EXIT_USAGE)
        return b

    def _scrub(self, text, key):
        s = term_safe(text)
        if key:
            s = s.replace(key, "***")
        return scrub_keys(s, key)[:300]

    def call(self, method, path, body=None, query=None, timeout=None):
        """one Vultr API call -> the JSON answer as a dict ({} for 204/empty); raises VultrError"""
        key = self._key()
        if not key:
            raise LpError(KEY_HELP, code=EXIT_NO_KEY)
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "lpc-gpuprov"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with (self.urlopen or urllib.request.urlopen)(req, timeout=timeout or self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            try:
                j = json.loads(detail)
                detail = str(j.get("error") or "") if isinstance(j, dict) else detail
            except ValueError:
                pass
            detail = self._scrub(detail, key).strip()
            if e.code == 401:
                raise VultrError("Vultr refused the key (HTTP 401): check it at my.vultr.com > Account > API, then lpc connect "
                                 "vultr", code=EXIT_FORBIDDEN, http=401)
            if e.code == 403:
                raise VultrError("Vultr refused the request (HTTP 403: %s). Vultr's API access control may not allow this "
                                 "computer's IP (my.vultr.com > Account > API > Access Control), or the key lacks the right"
                                 % detail[:120], code=EXIT_FORBIDDEN, http=403)
            if e.code == 402:
                raise VultrError("Vultr refused for billing (HTTP 402: %s): add credit or a payment method at "
                                 "my.vultr.com > Billing" % detail[:120], code=EXIT_LIMIT, http=402)
            if e.code == 404:
                raise VultrError("Vultr: not found (%s)" % detail[:120], code=EXIT_NOT_FOUND, http=404)
            if e.code == 429:
                raise VultrError("Vultr rate-limited the request (HTTP 429); try again in a moment", code=EXIT_LIMIT, http=429)
            raise VultrError("Vultr answered HTTP %d: %s" % (e.code, detail or "no detail"),
                             code=EXIT_NETWORK if e.code >= 500 else 1, http=e.code, detail=detail)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise VultrError("Vultr does not answer (%s)" % self._scrub(getattr(e, "reason", e), key), code=EXIT_NETWORK)
        if not raw.strip():
            return {}
        try:
            d = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise VultrError("Vultr answered something that is not JSON", code=EXIT_NETWORK)
        if not isinstance(d, dict):
            raise VultrError("Vultr answered JSON of an unexpected shape", code=EXIT_NETWORK)
        return d

    def _pages(self, path, field, query=None):
        """a paged Vultr list: every page's `field` (dicts only), following meta.links.next"""
        q = dict(query or {})
        q["per_page"] = 500
        out = []
        for _ in range(MAX_PAGES):
            d = self.call("GET", path, query=q)
            items = d.get(field)
            out += [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
            links = (d.get("meta") or {}).get("links") if isinstance(d.get("meta"), dict) else None
            nxt = links.get("next") if isinstance(links, dict) else None
            if not nxt or not isinstance(nxt, str):
                break
            q["cursor"] = nxt
        return out

    # ------------------------------------------------------------ interface
    def ready(self):
        try:
            k = self._key()
        except Exception:
            k = None
        if not k:
            return False, KEY_HELP
        return True, ""

    def verify(self):
        """asks Vultr whether the key works: (True, "") or (False, why); raises LpError when Vultr does not answer.
        self.verify_code is the exit code for the answer: 0, 9 no key, 13 key refused / IP not allowed, 7 billing (402)"""
        ok, why = self.ready()
        self.verify_code = 0 if ok else EXIT_NO_KEY
        if not ok:
            return ok, why
        try:
            self.call("GET", "/account")
        except VultrError as e:
            if e.code in (EXIT_FORBIDDEN, EXIT_LIMIT) and e.http in (401, 402, 403):
                self.verify_code = e.code
                return False, str(e)
            raise
        return True, ""

    def regions(self):
        """region id -> 'City, CC' (cached on the object; {} when Vultr does not say)"""
        if self._regions is None:
            try:
                self._regions = {str(r["id"]): "%s, %s" % (term_safe(r.get("city") or r["id"])[:40], term_safe(r.get("country") or "")[:4])
                                 for r in self._pages("/regions", "regions") if r.get("id")}
            except LpError:
                return {}
        return self._regions

    def gpu_plans(self):
        return [p for p in self._pages("/plans", "plans", {"type": "vcg"}) if is_gpu_plan(p)]

    def offers(self, gpu, disk_gb=30, limit=5):
        self.notes = []
        disk_gb = int(disk_gb or 0)
        plans = [p for p in self.gpu_plans() if gpu_matches(gpu, p) and plan_dph(p) > 0
                 and (not disk_gb or _num(p.get("disk"), int, 0) <= 0 or _num(p.get("disk"), int, 0) >= disk_gb)]
        stock = self._stock(sorted({str(r) for p in plans for r in (p.get("locations") or []) if isinstance(r, str)}))
        names = self.regions() if plans else {}
        out = []
        for p in plans:
            pid = str(p["id"])
            for region in [str(r) for r in (p.get("locations") or []) if isinstance(r, str)]:
                s = stock.get(region)
                if s is not None and pid not in s:
                    continue
                vram = _num(p.get("gpu_vram_gb"), int, None)
                name = gpu_name(p)
                out.append({"provider": self.name, "id": "%s@%s" % (pid, region), "gpu": name, "gpus": 1,
                            "dph": round(plan_dph(p), 4), "region": term_safe(region)[:20],
                            "where": "Vultr %s" % (names.get(region) or term_safe(region)[:20]),
                            "disk_gb": _num(p.get("disk"), int, None), "vram_gb": vram, "vcpus": _num(p.get("vcpu_count"), int, None),
                            "ram_mb": _num(p.get("ram"), int, None), "plan": pid, "region_id": region,
                            "stock_checked": s is not None, "reliability": None})
        out.sort(key=lambda o: (o["dph"], str(o["id"])))
        return out[:max(0, int(limit))] if limit else out

    def _stock_one(self, region):
        d = self.call("GET", "/regions/%s/availability" % urllib.parse.quote(region, safe=""), query={"type": "vcg"},
                      timeout=min(self.timeout, STOCK_TIMEOUT))
        av = d.get("available_plans")
        return {str(x) for x in av} if isinstance(av, list) else set()

    def _stock(self, regions):
        """region -> set of plan ids in stock, or None (unknown: the offer is kept, create says OfferTaken if it is
        gone). Checked in parallel within OFFERS_BUDGET seconds in all, so a slow Vultr cannot hang lpc gpu offers."""
        from concurrent.futures import ThreadPoolExecutor, wait
        stock = {}
        if not regions:
            return stock
        ex = ThreadPoolExecutor(max_workers=min(STOCK_WORKERS, len(regions)))
        try:
            futs = {ex.submit(self._stock_one, r): r for r in regions}
            wait(futs, timeout=OFFERS_BUDGET)
            slow = []
            for f, region in futs.items():
                if not f.done():
                    f.cancel()
                    stock[region] = None
                    slow.append(region)
                    continue
                e = f.exception()
                if e is None:
                    stock[region] = f.result()
                elif isinstance(e, LpError) and e.code in (EXIT_FORBIDDEN, EXIT_NO_KEY):
                    raise e
                elif isinstance(e, LpError):
                    stock[region] = None
                    self.notes.append("stock in %s unknown (%s)" % (term_safe(region)[:20], str(e)[:80]))
                else:
                    raise e
            if slow:
                self.notes.append("stock unknown in %d region(s): Vultr did not answer within %gs" % (len(slow), OFFERS_BUDGET))
        finally:
            ex.shutdown(wait=False)
        return stock

    def label(self, rec):
        name = "lpc-%s-%s" % (self._owner(), rec["id"])
        if rec.get("deadline"):
            name += "-d%d" % int(rec["deadline"])
        return name

    def tags(self, rec):
        t = ["lpc", "lpc-o%s" % self._owner(), "lpc-r%s" % rec["id"]]
        if rec.get("deadline"):
            t.append("lpc-d%d" % int(rec["deadline"]))
        return t

    def ssh_key_id(self, pub):
        """the Vultr ssh key id for this PUBLIC key: an existing one with the same key, else uploaded once"""
        blob = check_public_key(pub)
        for k in self._pages("/ssh-keys", "ssh_keys"):
            if _blob(k.get("ssh_key")) == blob and k.get("id"):
                return str(k["id"])
        name = "lpc-%s-%s" % (self._owner(), hashlib.sha256(blob.encode()).hexdigest()[:8])
        d = self.call("POST", "/ssh-keys", body={"name": name, "ssh_key": blob + " lpc"})
        k = d.get("ssh_key") if isinstance(d.get("ssh_key"), dict) else {}
        if not k.get("id"):
            raise VultrError("Vultr did not return an id for the uploaded ssh key: nothing was rented", code=EXIT_NETWORK)
        return str(k["id"])

    def rent(self, rec, offer, pub, opts):
        opts = opts or {}
        if self._save is None:
            raise LpError("internal: VultrRental.rent needs a save hook (a box no record tracks would bill on): nothing was "
                          "rented", code=EXIT_USAGE)
        dph = float(offer["dph"])
        maxp = opts.get("max_price")
        if maxp is not None and dph > float(maxp) + 1e-9:
            raise LpError("%s costs $%.3f/h, above your max of $%.3f/h: nothing was rented" % (offer["gpu"], dph, float(maxp)),
                          code=EXIT_LIMIT)
        if self._policy is not None:
            self._policy(dph, float(maxp) if maxp is not None else dph, float(opts.get("hours") or rec.get("max_hours") or 1))
        plan, _, region = str(offer["id"]).partition("@")
        plan, region = offer.get("plan") or plan, offer.get("region_id") or region
        if not plan or not region:
            raise LpError("offer %s has no Vultr plan@region: nothing was rented" % term_safe(offer["id"])[:60], code=EXIT_USAGE)
        os_id = _num(opts.get("os_id") or self.os_id, int, DEFAULT_OS_ID)
        rec.update({"gpu": offer["gpu"], "dph": round(dph, 4), "offer_id": offer["id"], "geo": offer.get("where"),
                    "disk_gb": offer.get("disk_gb"), "provider": self.name, "region": region})
        rec["label"] = self.label(rec)
        self._save(rec)
        kid = self.ssh_key_id(pub)
        body = {"region": region, "plan": plan, "os_id": os_id, "label": rec["label"],
                "hostname": re.sub(r"[^a-z0-9-]", "-", ("lpc-" + rec["id"]).lower())[:63].strip("-"),
                "tags": self.tags(rec), "sshkey_id": [kid], "backups": "disabled", "enable_ipv6": False,
                "activation_email": False}
        try:
            inst = self.call("POST", "/instances", body=body).get("instance")
        except VultrError as e:
            if e.http in (401, 402, 403) or e.code in (EXIT_NO_KEY, EXIT_USAGE):
                raise
            why = (e.detail or str(e)).lower()
            if e.http is not None and e.http < 500 and any(h in why for h in LIMIT_HINTS) \
                    and not any(h in why for h in TAKEN_HINTS):
                raise VultrError("Vultr refused the rental for an account limit or billing (%s): check my.vultr.com > "
                                 "Billing / Account; nothing was rented" % (e.detail or str(e))[:160],
                                 code=EXIT_LIMIT, http=e.http, detail=e.detail)
            if e.http is not None and e.http < 500 and any(h in why for h in TAKEN_HINTS):
                raise OfferTaken("no %s left on Vultr in %s right now: nothing was rented" % (offer["gpu"], region))
            if e.code != EXIT_NETWORK:
                raise
            inst = self._find_after_lost(rec["label"], e)   # timeout / 5xx: Vultr may have created it anyway
        if not isinstance(inst, dict) or not inst.get("id"):
            # a success answer without an id does not mean nothing was created: look it up, never try another offer
            inst = self._find_after_lost(rec["label"], VultrError(
                "Vultr accepted the create call but its answer has no instance id", code=EXIT_NETWORK))
        inst.pop("default_password", None)                  # never kept: login is by the public key
        rec.update({"provider_id": str(inst["id"]), "billing_start": int(self._clock()), "image_ref": "os:%d" % os_id})
        self._save(rec)

    def _find_after_lost(self, label, err):
        """after a create call that failed with no clear answer: the box Vultr created under `label`, or raise.
        Looks it up a few times (LOST_LOOKUPS). Not listed then: a plain VultrError ('nothing was rented') only for an HTTP
        500 that carries Vultr's own error text (a clear refusal); every other case (no answer, 502/503/504, a 500
        without a body, a success without an id) is RentUnknown: it MAY bill."""
        for i in range(len(LOST_LOOKUPS) + 1):
            try:
                boxes = self._pages("/instances", "instances", {"label": label})
            except LpError as e2:
                raise RentUnknown("Vultr did not confirm the rental (%s) and cannot be asked whether it started (%s). "
                                  "It MAY bill: run lpc gpu ls in a minute (it finds and adopts it), then lpc gpu stop it"
                                  % (str(err)[:120], str(e2)[:80]), code=EXIT_NETWORK)
            for b in boxes:
                if b.get("label") == label and b.get("id"):
                    return b
            if i < len(LOST_LOOKUPS):
                self._sleep(LOST_LOOKUPS[i])
        if not (err.http == 500 and getattr(err, "detail", "")):   # it may still appear
            raise RentUnknown("Vultr did not confirm the create call (%s) and lists no box %s yet. It MAY bill: run lpc "
                              "gpu ls in a minute (it finds and adopts it), then lpc gpu stop it" % (str(err)[:120], label),
                              code=EXIT_NETWORK)
        raise VultrError("%s; Vultr lists no box %s, so nothing was rented" % (err, label), code=err.code, http=err.http)

    def _instance(self, pid):
        try:
            d = self.call("GET", "/instances/%s" % urllib.parse.quote(str(pid), safe=""))
        except VultrError as e:
            if e.http == 404:
                return None
            raise
        i = d.get("instance")
        return i if isinstance(i, dict) else None

    def poll(self, rec):
        inst = self._instance(rec["provider_id"])
        if not inst:
            return {"state": "gone", "msg": "Vultr no longer lists it", "conn": None}
        st = term_safe(inst.get("status") or "pending").lower()[:30]
        power = term_safe(inst.get("power_status") or "").lower()[:30]
        server = term_safe(inst.get("server_status") or "").lower()[:30]
        if st == "active" and power == "stopped":
            if not rec.get("ready_at"):
                return {"state": "loading", "msg": "powered off while starting", "conn": None}
            # it ran and powered itself off (guard / user): it still bills, so destroy it, and only then say gone
            try:
                self._destroy(rec["provider_id"])
            except LpError as e:
                return {"state": "loading", "conn": None,
                        "msg": "powered off and could not be destroyed (%s): run lpc gpu stop %s" % (str(e)[:80], rec.get("id"))}
            return {"state": "gone", "msg": "powered off; destroyed it so it stops billing", "conn": None}
        if st == "suspended":
            return {"state": "loading", "conn": None, "msg": "Vultr suspended it (billing?): check my.vultr.com, or lpc gpu stop %s"
                    % rec.get("id")}
        if st != "active":
            return {"state": "loading", "msg": "Vultr is setting it up (%s)" % st, "conn": None}
        host = term_safe(inst.get("main_ip") or "").strip()
        if server != "ok" or power not in ("running", "") or not host or host.startswith("0.0.0.0") \
                or not re.fullmatch(r"[A-Za-z0-9.:\-]{3,64}", host):
            return {"state": "loading", "msg": "booting (%s)" % (server or "starting"), "conn": None}
        return {"state": "running", "msg": "starting ssh", "conn": {"host": host, "port": 22, "user": SSH_USER}}

    def after_ssh(self, rec, run):
        if not rec.get("deadline"):
            return
        secs = max(60, int(rec["deadline"]) - int(self._clock()))
        idle = _num(rec.get("idle_stop_minutes") or rec.get("idle_minutes") or 0, int, 0)
        p = run(GUARD.replace("SECS", str(secs)).replace("IDLE", str(max(0, idle))))
        if "guard-ok" not in (getattr(p, "stdout", None) or ""):
            raise LpError("the auto power-off could not start on Vultr box %s, so it is stopped now" % rec.get("provider_id"))
        rec["guard"] = "poweroff"

    def gone(self, rec):
        return self._instance(rec["provider_id"]) is None

    def _destroy(self, pid):
        """DELETE with retries on 5xx / no answer / rate limit; True once Vultr took it (or it was already gone)"""
        last = None
        for i in range(max(1, int(self.destroy_tries))):
            try:
                self.call("DELETE", "/instances/%s" % urllib.parse.quote(str(pid), safe=""))
                return True
            except VultrError as e:
                if e.http == 404:
                    return True
                last = e
                if e.code != EXIT_NETWORK and e.http != 429:
                    break
            if i + 1 < self.destroy_tries:
                self._sleep(min(2.0 * (2 ** i), 15.0))
        raise last

    def stop(self, rec):
        pid = rec.get("provider_id")
        if not pid:
            return
        try:
            self._destroy(pid)
        except LpError as e:
            try:
                gone = self.gone(rec)
            except LpError:
                gone = False
            if not gone:
                raise LpError("Vultr did not destroy %s (%s); it bills until it is gone: run lpc gpu stop %s again"
                              % (pid, e, rec.get("id", pid)), code=e.code or 1)
            return
        for i in range(max(1, int(self.stop_tries))):
            try:
                if self.gone(rec):
                    return
            except LpError:
                pass                          # Vultr blinked: ask again; the loop ends in the 'still there' advice
            if i + 1 < self.stop_tries:
                self._sleep(self.stop_interval)
        raise LpError("Vultr still lists %s after the destroy; run lpc gpu stop %s again" % (pid, rec.get("id", pid)))

    # ------------------------------------------------------------ this computer's boxes on the account
    def _mine(self, inst):
        """(record id, deadline or None, owner) for an lpc box, else None. Tags first, the label as a fallback."""
        tags = [str(t) for t in inst.get("tags") or [] if isinstance(t, str)] if isinstance(inst.get("tags"), list) else []
        owner = next((t[5:] for t in tags if re.fullmatch(r"lpc-o[0-9a-f]{12}", t)), None)
        mid = next((t[5:] for t in tags if t.startswith("lpc-r")), None)
        dl = next((_num(t[5:], int, None) for t in tags if re.fullmatch(r"lpc-d\d{9,11}", t)), None)
        m = LABEL_RE.match(str(inst.get("label") or ""))
        if m:
            owner = owner or m.group(1)
            mid = mid or m.group(2)
            dl = dl or (int(m.group(3)) if m.group(3) else None)
        if not owner or not mid or not REC_ID_RE.match(mid):
            return None
        return mid, dl, owner

    def sweep(self):
        """destroys lpc boxes past their deadline (this computer's at once, others' after DEADLINE_GRACE) and this
        computer's powered-off lpc boxes (they still bill); notes. Never raises for a Vultr failure."""
        notes = []
        try:
            boxes = self._pages("/instances", "instances", {"tag": "lpc"})
        except LpError as e:
            return ["vultr list failed: %s" % str(e)[:120]]
        me = self._owner()
        now = int(self._clock())
        for inst in boxes:
            got = self._mine(inst)
            if not got or not inst.get("id"):
                continue
            mid, dl, owner = got
            off = str(inst.get("power_status") or "").lower() == "stopped" and str(inst.get("status")) == "active"
            why = None
            if dl and now >= dl + (0 if owner == me else DEADLINE_GRACE):
                why = "past its deadline"
            elif off and owner == me and self._off_for_good(inst, mid, now):
                why = "powered off (it still bills)"
            if not why:
                continue
            try:
                self._destroy(inst["id"])
                notes.append("destroyed %s (vultr %s): %s" % (mid, term_safe(inst["id"])[:40], why))
            except LpError as e:
                notes.append("could not destroy %s (vultr %s, %s): %s" % (mid, term_safe(inst["id"])[:40], why, str(e)[:80]))
        return notes

    def _off_for_good(self, inst, mid, now):
        """a powered-off box of this computer is destroyed only once it ran (its record has ready_at) or it is older than
        BOOT_GRACE: Vultr also shows active + stopped while a box is still starting (another terminal's rent)"""
        rec = self._load(mid)
        if isinstance(rec, dict) and rec.get("ready_at") and str(rec.get("provider_id") or "") == str(inst.get("id")):
            return True
        born = _iso_ts(inst.get("date_created"))
        return born is None or now - born >= BOOT_GRACE

    def adopt(self):
        """instances tagged/labelled for this computer's owner id that no record knows (a crash between rent and save)"""
        notes = []
        try:
            boxes = self._pages("/instances", "instances")
        except LpError as e:
            return ["vultr list failed: %s" % str(e)[:120]]
        known = {str(x) for x in self._known()}
        me = self._owner()
        now = int(self._clock())
        prices = None
        for inst in boxes:
            got = self._mine(inst)
            if not got or got[2] != me or not inst.get("id") or str(inst["id"]) in known:
                continue
            mid, deadline, _ = got
            if prices is None:
                try:
                    prices = {str(p["id"]): plan_dph(p) for p in self.gpu_plans()}
                except LpError:
                    prices = {}
            started = _iso_ts(inst.get("date_created")) or now
            rec = self._load(mid)
            if not isinstance(rec, dict) or rec.get("id") != mid:
                rec = {"id": mid, "lpc": True, "provider": self.name, "created": started, "deadline": deadline,
                       "max_hours": round((deadline - started) / 3600.0, 2) if deadline else None}
            dph = prices.get(str(inst.get("plan")), 0.0)
            live = str(inst.get("status")).lower() == "active" and str(inst.get("power_status")).lower() == "running" \
                and str(inst.get("server_status")).lower() == "ok"
            rec.update({"provider": self.name, "provider_id": str(inst["id"]), "state": "running" if live else "loading",
                        "label": term_safe(inst.get("label"))[:120], "dph": round(dph, 4) if dph > 0 else rec.get("dph") or 0,
                        "region": term_safe(inst.get("region") or "")[:20] or rec.get("region"),
                        "billing_start": rec.get("billing_start") or started, "end_reason": None, "ended": None})
            if deadline and not rec.get("deadline"):
                rec["deadline"] = deadline
            if self._save is not None:
                self._save(rec)
            self.adopted.append(rec)
            notes.append("found %s (vultr %s) that this computer rented and lost track of" % (mid, term_safe(inst["id"])[:40]))
        return notes


# ------------------------------------------------------------ read-only CLI (agent-friendly; never rents)
def main(argv=None):
    import argparse
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv

    class Parser(argparse.ArgumentParser):
        def error(self, message):     # usage errors: exit 2, and one JSON object in --json mode
            if want_json:
                print(json.dumps({"provider": "vultr", "error": term_safe(message), "code": EXIT_USAGE}))
                sys.exit(EXIT_USAGE)
            super().error(message)

    ap = Parser(prog="python -m lp.gpuprov.vultr", description="Vultr GPU offers with your own key (read-only, never rents)")
    ap.add_argument("cmd", choices=["ready", "offers"])
    ap.add_argument("gpu", nargs="?", default="any")
    ap.add_argument("--disk", type=int, default=0)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--offline", action="store_true", help="ready: only check a key is set, do not ask Vultr")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    p = VultrRental()
    try:
        if a.cmd == "ready":
            ok, why = p.ready() if a.offline else p.verify()
            code = 0 if ok else (EXIT_NO_KEY if why == KEY_HELP else (getattr(p, "verify_code", 0) or EXIT_FORBIDDEN))
            if a.json:
                print(json.dumps({"provider": p.name, "ready": ok, "why": why, "checked": not a.offline, "code": code}))
            else:
                print("Vultr: ready" if ok else "Vultr: %s" % why)
            return code
        rows = p.offers(a.gpu, disk_gb=a.disk, limit=a.limit)
        if a.json:
            print(json.dumps({"provider": p.name, "gpu": a.gpu, "offers": rows, "notes": p.notes}))
        else:
            if not rows:
                print("no Vultr GPU offers for %s" % term_safe(a.gpu))
            for o in rows:
                print("%-40s $%.3f/h  %s  %s GB vRAM" % (term_safe(o["id"]), o["dph"], o["where"], o["vram_gb"]))
            for n in p.notes:
                sys.stderr.write("lpc: %s\n" % n)
        return 0
    except LpError as e:
        if a.json:
            print(json.dumps({"provider": p.name, "error": str(e), "code": e.code}))
        else:
            sys.stderr.write("lpc: %s\n" % e)
        return e.code or 1


if __name__ == "__main__":
    sys.exit(main())
