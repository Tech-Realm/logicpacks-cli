"""Vast.ai REST client (stdlib). The account key is never printed, logged or sent to a machine.

Key source, in order:
  1. VAST_API_KEY in the environment (a real value, or an lp_sealed_* placeholder when run under `lp run`)
  2. the lp vault: key VAST_API_KEY -> this process gets only the placeholder and talks through keyd,
     which swaps the real value in on the way to console.vast.ai
"""
import json
import os
import ssl
import time
import urllib.error
import urllib.request

from ..util import LpError

BASE = os.environ.get("LP_VAST_BASE", "https://console.vast.ai/api/v0")
KEY_NAME = "VAST_API_KEY"


class VastError(LpError):
    pass


class Vast:
    def __init__(self, base=None, key=None, opener=None):
        self.base = (base or BASE).rstrip("/")
        self._key = key
        self._opener = opener
        self._close = None
        if self._key is None:
            self._resolve_key()

    def _resolve_key(self):
        v = os.environ.get(KEY_NAME)
        if v:
            self._key = v.strip()
            return
        try:
            from .. import keyd, runner, ca
            phs = runner._available([KEY_NAME])
        except Exception:
            phs = {}
        if KEY_NAME not in phs:
            raise VastError("no Vast key: run `lp key add VAST_API_KEY --provider vast --hosts console.vast.ai` "
                            "(or export VAST_API_KEY for this shell). The key is never printed.", code=5)
        info = keyd.ensure_running()
        sess = keyd.control("/_lp/session", {"keys": [KEY_NAME], "pack": "compute/machine"})["session"]
        proxy = "http://lp:%s@127.0.0.1:%d" % (sess, info["proxy_port"])
        ctx = ssl.create_default_context(cafile=ca.ca_pem_path())
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}),
                                                   urllib.request.HTTPSHandler(context=ctx))
        self._key = phs[KEY_NAME]

        def close():
            try:
                keyd.control("/_lp/session", {"session": sess}, method="DELETE")
            except Exception:
                pass
        self._close = close

    def close(self):
        if self._close:
            self._close()

    def _scrub(self, text):
        """Vast's text without the key (an API that echoes the credential back: vast-error-echoes-key) or anything lp.scan
        calls a secret."""
        from .. import scan
        return scan.redact(text, [self._key] if self._key else [], repl="[your key]")

    def req(self, method, path, body=None, timeout=60, retries=2):
        url = self.base + path
        data = json.dumps(body).encode() if body is not None else None
        last = None
        # a create (PUT /asks/) is never retried after the request may have reached Vast: a retry could rent twice
        safe = method == "GET" or path.startswith("/bundles") or method == "DELETE"
        for attempt in range(retries + 1):
            r = urllib.request.Request(url, data=data, method=method,
                                       headers={"Authorization": "Bearer " + self._key, "Accept": "application/json",
                                                "Content-Type": "application/json", "User-Agent": "lp-machine/1"})
            try:
                op = self._opener.open if self._opener else urllib.request.urlopen
                with op(r, timeout=timeout) as resp:
                    raw = resp.read()
                try:
                    return json.loads(raw) if raw else {}
                except ValueError as e:
                    last = VastError("vast %s %s: bad JSON (%s)" % (method, path, e))
                    if not safe:
                        raise last
                    time.sleep(2 + attempt * 3)
                    continue
            except urllib.error.HTTPError as e:
                msg = self._scrub(e.read().decode("utf-8", "replace"))[:500]
                if e.code == 429 or e.code >= 500:
                    last = VastError("vast %s %s: HTTP %d %s" % (method, path, e.code, msg))
                    last.unreachable = "HTTP %d, busy or down" % e.code
                    time.sleep(2 + attempt * 3)
                    continue
                err = VastError("vast %s %s: HTTP %d %s" % (method, path, e.code, msg))
                if e.code in (401, 403):       # a refused key: lpc gpu exits 13 (forbidden), not a generic 1
                    err.lpc = "forbidden"
                raise err
            except (urllib.error.URLError, OSError) as e:
                last = VastError("vast %s %s: %s" % (method, path, self._scrub(e)))
                why = getattr(e, "reason", e)
                last.unreachable = self._scrub(str(getattr(why, "strerror", None) or why))[:120]   # callers can say "could not reach Vast.ai"
                if not safe:
                    raise last
                time.sleep(2 + attempt * 3)
        raise last

    # -------------------------------------------------------------- calls
    def credit(self):
        u = self.req("GET", "/users/current/")
        return float(u.get("credit") or 0.0)

    def instances(self):
        return self.req("GET", "/instances/").get("instances", [])

    def instance(self, iid):
        r = self.req("GET", "/instances/%s/" % iid)
        return r.get("instances") if isinstance(r.get("instances"), dict) else r

    def search(self, gpu=None, max_price=None, on_demand=True, min_reliability=0.98, min_inet_down=300, verified=True,
               disk_gb=40, min_cuda=None, min_gpu_ram_gb=None, exclude_countries=("CN",), limit=20):
        q = {"verified": {"eq": bool(verified)}, "external": {"eq": False}, "rentable": {"eq": True},
             "rented": {"eq": False}, "num_gpus": {"eq": 1}, "reliability2": {"gt": float(min_reliability)},
             "inet_down": {"gt": float(min_inet_down)}, "disk_space": {"gte": float(disk_gb)},
             "direct_port_count": {"gte": 2}, "order": [["dph_total", "asc"]],
             "type": "on-demand" if on_demand else "bid", "limit": 200, "allocated_storage": float(disk_gb)}
        if gpu and gpu not in ("any", "gpu"):
            q["gpu_name"] = {"eq": normalize_gpu(gpu)}
        if max_price:
            q["dph_total"] = {"lte": float(max_price)}
        if min_cuda:
            q["cuda_max_good"] = {"gte": float(min_cuda)}
        if min_gpu_ram_gb:
            q["gpu_ram"] = {"gte": float(min_gpu_ram_gb) * 1000}
        offers = self.req("POST", "/bundles/", q).get("offers", [])
        ex = set(c.upper() for c in (exclude_countries or []))
        out = []
        for o in offers:
            geo = (o.get("geolocation") or "")
            cc = geo.rsplit(",", 1)[-1].strip().upper() if "," in geo else ""
            if cc in ex:
                continue
            out.append(o)
        price = (lambda o: float(o.get("dph_total") or 0)) if on_demand else (lambda o: float(o.get("min_bid") or 0))
        out.sort(key=price)
        return out[:limit]

    def create(self, offer_id, image, disk_gb, label, onstart, env=None, bid=None):
        body = {"client_id": "me", "image": image, "env": env or {}, "disk": float(disk_gb), "label": label,
                "onstart": onstart, "runtype": "ssh_direc ssh_proxy", "python_utf8": False, "lang_utf8": False,
                "force": False, "cancel_unavail": True}
        if bid is not None:
            body["price"] = float(bid)   # a price makes it an interruptible (spot) bid
        r = self.req("PUT", "/asks/%s/" % offer_id, body, retries=0)
        if not r.get("success") or not r.get("new_contract"):
            raise VastError("vast create failed: %s" % json.dumps(r)[:400])
        return int(r["new_contract"])

    def attach_ssh(self, iid, pub):
        return self.req("POST", "/instances/%s/ssh/" % iid, {"ssh_key": pub})

    def destroy(self, iid):
        return self.req("DELETE", "/instances/%s/" % iid, {})

    def gone(self, iid):
        return all(int(i["id"]) != int(iid) for i in self.instances())


GPU_ALIASES = {"4090": "RTX 4090", "3090": "RTX 3090", "4080": "RTX 4080", "3080": "RTX 3080", "3060": "RTX 3060",
               "3070": "RTX 3070", "4070": "RTX 4070", "5090": "RTX 5090", "a6000": "RTX A6000", "a5000": "RTX A5000",
               "a4000": "RTX A4000", "l40s": "L40S", "a100": "A100 SXM4", "h100": "H100 SXM", "h200": "H200",
               "a40": "A40", "l4": "L4", "4060": "RTX 4060 Ti", "5080": "RTX 5080"}


def normalize_gpu(g):
    g0 = str(g).strip()
    return GPU_ALIASES.get(g0.lower().replace("rtx", "").replace("_", " ").strip(), g0.replace("_", " "))
