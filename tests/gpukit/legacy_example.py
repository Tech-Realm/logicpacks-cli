"""An adapter shaped the way M5's VastRental / PoolRental (lp/gpurent/providers.py) are built today, plugged into the
conformance kit only through module patches (KitEnv.patch), to prove that path works before those adapters become
injectable.

What makes it "legacy", on purpose, like M5:
  - the constructor takes nothing the kit could inject (only an optional api object, like VastRental(api=None));
  - module globals do the outside work: a hard-coded API URL, a vault lookup for the key, records.save,
    store.owner_id, store.all_records;
  - stop() polls 24 times with time.sleep(5) between tries (PoolRental.stop);
  - HTTP goes through plain urllib.request.urlopen (so it honours http_proxy, as real adapters do).

The real record store and vault below raise RealTouched: a factory that forgets a patch fails the run instead of reading
or writing anything real. It speaks the default dialect of fakerental.py.
"""
import contextlib
import json
import re
import time
import urllib.error
import urllib.request

API = "https://api.legacy-gpu.invalid"          # hard-coded, as real adapters have it
KEY_NAME = "LEGACY_API_KEY"
NAME_RE = re.compile(r"^lpc-([0-9a-f]{12})-(.+?)(?:-d(\d{9,11}))?$")


class RealTouched(RuntimeError):
    """the adapter reached the real record store / vault: the kit factory missed a patch"""


def vault_get(name):
    raise RealTouched("real vault read of %s" % name)


class records:                                  # stand-in for lp.gpurent.records
    @staticmethod
    def save(rec):
        raise RealTouched("real records.save")


class store:                                    # stand-in for lp.machine.store
    @staticmethod
    def owner_id():
        raise RealTouched("real store.owner_id")

    @staticmethod
    def all_records():
        raise RealTouched("real store.all_records")


class LegacyError(Exception):
    pass


class LegacyRental:
    name = "legacy"
    title = "Legacy-shaped adapter (tests)"

    def __init__(self, api=None):
        self._api = api

    def _key(self):
        return vault_get(KEY_NAME)

    def call(self, method, path, body=None):
        key = self._key()
        if not key:
            raise LegacyError("no legacy key yet: lpc connect legacy")
        req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            err = LegacyError("legacy provider answered HTTP %d" % e.code)     # never echoes the body: no key in errors
            err.http = e.code
            raise err from None
        except (urllib.error.URLError, OSError) as e:
            raise LegacyError("legacy provider does not answer (%s)" % type(e).__name__) from None

    def _get(self, pid):
        try:
            return self.call("GET", "/v1/instances/%s" % pid)
        except LegacyError as e:
            if getattr(e, "http", None) == 404:
                return None
            raise

    def ready(self):
        try:
            if self._key():
                return True, ""
        except RealTouched:
            raise
        except Exception:
            pass
        return False, "no legacy key yet: lpc connect legacy   (stored in your local vault, never printed)"

    def offers(self, gpu, disk_gb=30, limit=5):
        q = "" if not gpu or gpu == "any" else "?gpu=" + urllib.request.quote(gpu)
        out = [{"provider": self.name, "id": o["id"], "gpu": o["gpu"], "dph": round(float(o["dph"]), 4)}
               for o in self.call("GET", "/v1/offers" + q).get("offers") or []
               if o.get("available") and float(o.get("dph") or 0) > 0]
        out.sort(key=lambda o: o["dph"])
        return out[:limit]

    def rent(self, rec, offer, pub, opts):
        rec.update({"provider": self.name, "gpu": offer["gpu"], "dph": offer["dph"]})
        rec["label"] = "lpc-%s-%s-d%d" % (store.owner_id(), rec["id"], int(rec.get("deadline") or time.time() + 3600))
        records.save(rec)
        try:
            d = self.call("POST", "/v1/instances", {"offer_id": offer["id"], "label": rec["label"], "ssh_key": pub})
        except LegacyError as e:
            if getattr(e, "http", None) == 409:
                raise LegacyError("offer %s was just taken" % offer["id"]) from None
            raise
        rec["provider_id"] = d["id"]
        records.save(rec)

    def poll(self, rec):
        i = self._get(rec["provider_id"])
        if not i or i.get("status") == "stopping":
            return {"state": "gone", "msg": "gone", "conn": None}
        c = i.get("conn")
        if i.get("status") == "running" and c:
            return {"state": "running", "msg": "starting ssh", "conn": {"host": c["host"], "port": int(c["port"]), "user": c["user"]}}
        return {"state": "loading", "msg": i.get("status") or "starting", "conn": None}

    def after_ssh(self, rec, run):
        pass

    def gone(self, rec):
        return self._get(rec["provider_id"]) is None

    def stop(self, rec):
        if not rec.get("provider_id"):
            return
        try:
            self.call("DELETE", "/v1/instances/%s" % rec["provider_id"])
        except LegacyError as e:
            if getattr(e, "http", None) != 404:
                raise
        for _ in range(24):
            if self.gone(rec):
                return
            time.sleep(5)
        raise LegacyError("%s still runs after stop; run lpc gpu stop %s again" % (rec["provider_id"], rec["id"]))

    def adopt(self):
        try:
            listed = self.call("GET", "/v1/instances").get("instances") or []
        except LegacyError as e:
            return ["legacy list failed: %s" % str(e)[:120]]
        known = {str(r.get("provider_id")) for r in store.all_records() if r.get("provider_id")}
        notes = []
        for i in listed:
            m = NAME_RE.match(i.get("label") or "")
            if not m or m.group(1) != store.owner_id() or str(i["id"]) in known or i.get("status") == "stopping":
                continue
            records.save({"id": m.group(2), "provider": self.name, "provider_id": i["id"], "state": "running",
                          "label": i["label"], "gpu": i.get("gpu"), "dph": i.get("dph")})
            notes.append("found %s (legacy %s) that this computer rented and lost track of" % (m.group(2), i["id"]))
        return notes


def make(env):
    """provider_factory through module patches only: the way to plug in M5's VastRental/PoolRental today"""
    import sys
    mod = sys.modules[__name__]
    env.patch(mod, "API", env.base_url)
    env.patch(mod, "vault_get", lambda name: env.key)
    env.patch(records, "save", env.save)
    env.patch(store, "owner_id", lambda: env.owner_id)
    env.patch(store, "all_records", lambda: list(env.records.values()))
    env.patch(mod, "time", env.time_shim())
    return LegacyRental()


@contextlib.contextmanager
def kit_adapter(key):
    try:
        from .fakerental import FakeRentalServer
    except ImportError:
        from fakerental import FakeRentalServer
    with FakeRentalServer(key=key) as fake:
        yield make, fake
