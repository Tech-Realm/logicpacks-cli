"""gpukit plumbing for lp/gpuprov/paperspace.py: a Paperspace API v1 dialect over the kit's RentalModel and a factory that
builds the REAL PaperspaceRental with every hook (key, records, owner id, ledger, spend guard, sleep) pointed at the kit.

    with kit_adapter(key) as (factory, fake): run_conformance(factory, fake)

Wire format (what the adapter sends), mapped onto the kit ops:
    GET    /auth/session                                  (no op)
    GET    /machines/availability?machineType=&region=    offers
    GET    /startup-scripts?name=, POST /startup-scripts  (no op)
    POST   /machines                                      create   409 "not available" when sold out
    GET    /machines/<id>                                 get      404 once gone
    GET    /machines?limit=&after=                        list     paged ({"items", "hasMore", "nextPage"})
    DELETE /machines/<id>                                 destroy
The catalog the adapter prices from is the fake's own offer list (Paperspace has no price API), so the kit's price,
sort and availability checks apply unchanged. stdlib only; no real Paperspace call.
"""
import contextlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    from .fakerental import FakeFault, FakeRentalServer
except ImportError:
    from fakerental import FakeFault, FakeRentalServer

STATE = {"loading": "provisioning", "running": "ready", "stopping": "stopping"}


class PaperspaceDialect:
    def __init__(self, page_size=2):
        self.scripts = []
        self.page_size = page_size          # small, so paging is exercised by every list

    @staticmethod
    def machine(v):
        return {"id": v["id"], "name": v["label"], "state": STATE.get(v["status"], "provisioning"),
                "machineType": v.get("offer_id") or "seeded", "region": "ny2",
                "publicIp": v["conn"]["host"] if v.get("conn") else None}

    def handle(self, model, method, path, query, body, auth):
        p = path.rstrip("/") or "/"
        q = {k: (v[0] if isinstance(v, list) and v else v) for k, v in (query or {}).items()}
        if p == "/auth/session" and method == "GET":
            return 200, {"user": {"id": "u1"}, "team": {"id": "t1"}}
        if p == "/machines/availability" and method == "GET":
            model.check("offers", auth)
            o = next((x for x in model.offers() if x["id"] == q.get("machineType")), None)
            ok = bool(o and o.get("available") and (o.get("region") or "ny2") == q.get("region"))
            return 200, {"available": ok}
        if p == "/startup-scripts" and method == "GET":
            return 200, {"items": [s for s in self.scripts if not q.get("name") or s["name"] == q["name"]],
                         "hasMore": False}
        if p == "/startup-scripts" and method == "POST":
            s = {"id": "ss%d" % (len(self.scripts) + 1), "name": body.get("name"), "script": body.get("script")}
            self.scripts.append(s)
            return 200, {"data": s}
        if p == "/machines" and method == "POST":
            model.check("create", auth)
            pid = model.create(body.get("machineType"), body.get("name"))
            with model._lock:            # Paperspace machines answer ssh on port 22 (the adapter never reads a port)
                model.instances[pid]["conn"]["port"] = 22
                model.instances[pid]["body"] = dict(body)
            return 200, {"data": self.machine(model._view(model.instances[pid])), "event": {"name": "create"}}
        if p == "/machines" and method == "GET":
            model.check("list", auth)
            items = [self.machine(v) for v in model.list()]
            start = int(q.get("after") or 0)
            page = items[start:start + self.page_size]
            more = start + self.page_size < len(items)
            return 200, {"items": page, "hasMore": more, "nextPage": str(start + self.page_size) if more else None}
        if p.startswith("/machines/") and p.count("/") == 2:
            mid = p.split("/")[-1]
            if method == "GET":
                model.check("get", auth)
                return 200, self.machine(model.get(mid))
            if method == "DELETE":
                model.check("destroy", auth)
                model.destroy(mid)
                return 200, {"data": {"id": mid}, "event": {"name": "delete"}}
        raise FakeFault(404, "unknown path %s %s" % (method, p))


def catalog_of(model):
    return [{"id": o["id"], "gpu": o["gpu"], "dph": o["dph"], "vram_gb": o.get("vram_gb"),
             "regions": [o.get("region") or "ny2"]} for o in model.offers()]


def factory(fake, **extra):
    def make(env):
        from lp.gpuprov import paperspace as P
        kw = dict(key=env.key_getter, base=env.base_url, save=env.save, load=lambda mid: env.records.get(mid),
                  known_ids=env.known_ids, owner_id=lambda: env.owner_id, log=lambda ev: None,
                  policy_check=lambda dph, mp, h: "ok", catalog=catalog_of(fake.model), say=lambda m: None,
                  sleep=env.sleep, stop_timeout=3, stop_step=0.01)
        kw.update(extra)
        return P.PaperspaceRental(**kw)
    return make


@contextlib.contextmanager
def kit_adapter(key):
    with FakeRentalServer(key=key, dialect=PaperspaceDialect()) as fake:
        yield factory(fake), fake
