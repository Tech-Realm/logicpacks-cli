"""The reference GPU rental provider: the smallest adapter that passes the conformance kit, talking to the default
dialect of tests/gpukit/fakerental.py. It exists to prove the kit itself, and as a model for adapter authors.

It follows lp.gpurent.providers.RentalProvider (M5) by duck typing:
    ready() offers(gpu, disk_gb, limit) rent(rec, offer, pub, opts) poll(rec) after_ssh(rec, run) stop(rec) gone(rec) adopt()

Every injectable part (key getter, base URL, owner id, known ids, save, sleep) is a constructor argument, which is all the
kit needs from an adapter: see kit_adapter() at the bottom.
"""
import contextlib
import json
import re
import time
import urllib.error
import urllib.request

KEY_HELP = "no reference key yet: lpc connect ref (stored in your local vault, never printed), or set REF_API_KEY"
NAME_RE = re.compile(r"^lpc-([0-9a-f]{12})-(.+?)(?:-d(\d{9,11}))?$")
# talks only to the loopback fake: never through http_proxy (urllib would send even 127.0.0.1 there when no_proxy is unset)
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class RefError(Exception):
    pass


class RefOfferTaken(RefError):
    pass


class RefRental:
    name = "ref"
    title = "Reference provider (tests)"

    def __init__(self, key, base, owner_id, known_ids=lambda: (), save=lambda rec: None, sleep=time.sleep,
                 stop_tries=20, stop_interval=1.0, timeout=10.0):
        self._key = key
        self.base = base.rstrip("/")
        self._owner = owner_id
        self._known = known_ids
        self._save = save
        self._sleep = sleep
        self.stop_tries = stop_tries
        self.stop_interval = stop_interval
        self.timeout = timeout

    # ------------------------------------------------------------ http
    def _scrub(self, text, key):
        s = str(text)
        return (s.replace(key, "***") if key else s)[:300]

    def call(self, method, path, body=None):
        key = self._key()
        if not key:
            raise RefError(KEY_HELP)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        try:
            with _OPENER.open(req, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            err = RefError("reference provider answered HTTP %d: %s" % (e.code, self._scrub(detail, key)))
            err.http = e.code
            raise err from None
        except (urllib.error.URLError, OSError) as e:
            raise RefError("reference provider does not answer (%s)" % self._scrub(getattr(e, "reason", e), key)) from None
        return json.loads(raw.decode("utf-8") or "{}")

    def _get(self, pid):
        try:
            return self.call("GET", "/v1/instances/%s" % pid)
        except RefError as e:
            if getattr(e, "http", None) == 404:
                return None
            raise

    # ------------------------------------------------------------ interface
    def ready(self):
        if not self._key():
            return False, KEY_HELP
        return True, ""

    def offers(self, gpu, disk_gb=30, limit=5):
        q = "" if not gpu or gpu == "any" else "?gpu=" + urllib.request.quote(gpu)
        out = []
        for o in self.call("GET", "/v1/offers" + q).get("offers") or []:
            dph = float(o.get("dph") or 0)
            if not o.get("available") or dph <= 0:
                continue
            out.append({"provider": self.name, "id": o["id"], "gpu": o["gpu"], "dph": round(dph, 4), "where": o.get("region"),
                        "vram_gb": o.get("vram_gb"), "disk_gb": disk_gb, "reliability": None})
        out.sort(key=lambda o: (o["dph"], o["id"]))
        return out[:limit] if limit else out

    def label(self, rec):
        s = "lpc-%s-%s" % (self._owner(), rec["id"])
        return s + ("-d%d" % int(rec["deadline"]) if rec.get("deadline") else "")

    def rent(self, rec, offer, pub, opts):
        rec.update({"provider": self.name, "gpu": offer["gpu"], "dph": offer["dph"], "offer_id": offer["id"]})
        rec["label"] = self.label(rec)
        self._save(rec)
        try:
            d = self.call("POST", "/v1/instances", {"offer_id": offer["id"], "label": rec["label"], "ssh_key": pub})
        except RefError as e:
            if getattr(e, "http", None) == 409:
                raise RefOfferTaken("offer %s was just taken: nothing was rented" % offer["id"]) from None
            raise
        rec.update({"provider_id": d["id"], "billing_start": int(time.time())})
        self._save(rec)

    def poll(self, rec):
        i = self._get(rec["provider_id"])
        if not i or i.get("status") == "stopping":
            return {"state": "gone", "msg": "the provider no longer lists it" if not i else "stopping", "conn": None}
        c = i.get("conn")
        if i.get("status") == "running" and c:
            return {"state": "running", "msg": "starting ssh", "conn": {"host": c["host"], "port": int(c["port"]), "user": c["user"]}}
        return {"state": "loading", "msg": i.get("status") or "starting", "conn": None}

    def after_ssh(self, rec, run):
        pass

    def gone(self, rec):
        return self._get(rec["provider_id"]) is None

    def stop(self, rec):
        pid = rec.get("provider_id")
        if not pid:
            return
        try:
            self.call("DELETE", "/v1/instances/%s" % pid)
        except RefError as e:
            if getattr(e, "http", None) != 404:
                raise RefError("could not stop %s (%s); run lpc gpu stop %s again" % (pid, e, rec.get("id", pid))) from None
        for i in range(self.stop_tries):
            if self.gone(rec):
                return
            if i + 1 < self.stop_tries:
                self._sleep(self.stop_interval)
        raise RefError("%s still runs after stop; run lpc gpu stop %s again" % (pid, rec.get("id", pid)))

    def adopt(self):
        try:
            listed = self.call("GET", "/v1/instances").get("instances") or []
        except RefError as e:
            return ["reference list failed: %s" % str(e)[:120]]
        known = {str(x) for x in self._known()}
        me = self._owner()
        notes = []
        for i in listed:
            m = NAME_RE.match(i.get("label") or "")
            if not m or m.group(1) != me or str(i["id"]) in known or i.get("status") == "stopping":
                continue
            rec = {"id": m.group(2), "provider": self.name, "provider_id": i["id"], "state": "running", "label": i["label"],
                   "gpu": i.get("gpu"), "dph": i.get("dph"), "deadline": int(m.group(3)) if m.group(3) else None,
                   "billing_start": i.get("started")}
            self._save(rec)
            notes.append("found %s (ref %s) that this computer rented and lost track of" % (rec["id"], i["id"]))
        return notes


def make(env):
    """provider_factory for the conformance kit: wires the kit's env into the adapter's constructor"""
    return RefRental(key=env.key_getter, base=env.base_url, owner_id=lambda: env.owner_id, known_ids=env.known_ids,
                     save=env.save, sleep=env.sleep)


@contextlib.contextmanager
def kit_adapter(key):
    """what tests/test_gpukit.py plugs in: yields (provider_factory, started fake server for this key)"""
    from .fakerental import FakeRentalServer
    with FakeRentalServer(key=key) as fake:
        yield make, fake
