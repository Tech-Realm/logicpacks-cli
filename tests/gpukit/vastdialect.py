"""Vast.ai's REST API (v0) as lp/machine/vastapi.py calls it, as a gpukit dialect over the kit's RentalModel.

    from tests.gpukit.fakerental import FakeRentalServer
    from tests.gpukit.vastdialect import VastDialect
    with FakeRentalServer(key=k, dialect=VastDialect()) as fake:     # LP_VAST_BASE=fake.base_url, VAST_API_KEY=k
        ...

Calls (what vastapi.Vast sends, mapped onto the model's ops offers/create/get/list/destroy):
  GET    /users/current/            {"credit"}
  POST   /bundles/                  offers; honours gpu_name.eq; only rentable offers with a price (real Vast never lists $0)
  PUT    /asks/<offer id>/          create -> {"success", "new_contract": <int id>}; a taken offer answers "no_such_ask"
  POST   /instances/<id>/ssh/       attach a key (accepted, nothing to check)
  GET    /instances/                {"instances": [...]}
  GET    /instances/<id>/           {"instances": {...} | null}
  DELETE /instances/<id>/           destroy; 404 no_such_instance once it is gone
Vast ids are integers: the model's "i0007" is Vast instance 7; offer ids are 1000 + the offer's place in the model's list.
A destroyed box shows actual_status "exited" / intended_status "stopped" while the model still lists it. lp's destroy polls
gone() every 5 s, so tests keep model.gone_after = 0. Auth: Authorization: Bearer <key> (the kit's default check). stdlib only.
"""
import re

try:
    from .fakerental import FakeFault
except ImportError:
    from fakerental import FakeFault

OFFER_BASE = 1000


def vast_id(pid):
    return int(str(pid).lstrip("i"))


def model_id(n):
    return "i%04d" % int(n)


class VastDialect:
    def __init__(self, credit=50.0):
        self.credit = float(credit)
        self._offers = {}          # vast offer id -> model offer id

    @staticmethod
    def _inst(v):
        stopping = v["status"] == "stopping"
        d = {"id": vast_id(v["id"]), "label": v["label"],
             "actual_status": {"loading": "loading", "running": "running", "stopping": "exited"}.get(v["status"], "created"),
             "intended_status": "stopped" if stopping else "running", "status_msg": "", "gpu_name": v["gpu"],
             "dph_total": v["dph"], "start_date": v["started"]}
        if v.get("conn"):
            d.update({"public_ipaddr": v["conn"]["host"], "ports": {"22/tcp": [{"HostPort": str(v["conn"]["port"])}]}})
        return d

    def handle(self, model, method, path, query, body, auth):
        p = path.rstrip("/")
        if p == "/users/current" and method == "GET":
            return 200, {"credit": self.credit}
        if p == "/bundles" and method == "POST":
            model.check("offers", auth)
            want = ((body or {}).get("gpu_name") or {}).get("eq")
            out = []
            for i, o in enumerate(model.offers()):
                oid = OFFER_BASE + i
                self._offers[oid] = o["id"]
                if not o.get("available") or float(o.get("dph") or 0) <= 0 or (want and o["gpu"] != want):
                    continue
                out.append({"id": oid, "gpu_name": o["gpu"], "dph_total": float(o["dph"]), "geolocation": o.get("region") or "",
                            "reliability2": 0.995, "gpu_ram": int(o.get("vram_gb") or 0) * 1024})
            return 200, {"offers": out}
        m = re.match(r"^/asks/(\d+)$", p)
        if m and method == "PUT":
            model.check("create", auth)
            try:
                pid = model.create(self._offers.get(int(m.group(1))), (body or {}).get("label"))
            except FakeFault as e:
                if e.status == 409:
                    return 400, {"success": False, "error": "no_such_ask", "msg": "offer %s is no longer available" % m.group(1)}
                raise
            return 200, {"success": True, "new_contract": vast_id(pid)}
        if p == "/instances" and method == "GET":
            model.check("list", auth)
            return 200, {"instances": [self._inst(v) for v in model.list()]}
        m = re.match(r"^/instances/(\d+)/ssh$", p)
        if m and method == "POST":
            return 200, {"success": True}
        m = re.match(r"^/instances/(\d+)$", p)
        if m and method == "GET":
            model.check("get", auth)
            try:
                return 200, {"instances": self._inst(model.get(model_id(m.group(1))))}
            except FakeFault as e:
                if e.status == 404:
                    return 200, {"instances": None}
                raise
        if m and method == "DELETE":
            model.check("destroy", auth)
            try:
                model.destroy(model_id(m.group(1)))
            except FakeFault as e:
                if e.status == 404:
                    return 404, {"success": False, "error": "no_such_instance"}
                raise
            return 200, {"success": True}
        return 404, {"error": "unknown path %s %s" % (method, p)}
