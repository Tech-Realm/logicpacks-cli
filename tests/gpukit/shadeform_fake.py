"""Shadeform's wire format over the gpukit RentalModel (tests only, stdlib, 127.0.0.1): a fake multi-cloud aggregator.

    GET  /instances/types[?available=true]   {"instance_types": [...]}  one entry per model offer; an offer's cloud
                                              comes from its "cloud" field (default "fakecloud"), hourly_price in cents
    POST /instances/create                    {cloud, region, shade_instance_type, name, ssh_key_id} -> {"id"}
                                              409 when no available offer matches (gone / sold out)
    GET  /instances                           {"instances": [...]}  (deleted boxes are not listed)
    GET  /instances/<id>/info                 instance | 404
    POST /instances/<id>/delete               200 | 404
    GET  /sshkeys, POST /sshkeys/add          ssh keys (not counted as ops)
Status: model loading -> "pending", running -> "active", stopping -> "deleting". Auth: the raw key in X-API-KEY
(gpukit's default check: some header carries the raw key). Ops map to the model's "offers", "create", "get", "list",
"destroy", so the conformance kit's injected faults, sold_out, stick() and seed() all work.
"""
import contextlib
import re
import threading
import time

try:
    from .fakerental import FakeFault, FakeRentalServer
except ImportError:                     # imported as a top-level module
    from fakerental import FakeFault, FakeRentalServer

STATUS = {"loading": "pending", "running": "active", "stopping": "deleting"}


def stype_of(gpu):
    """'RTX 4090' -> 'RTX4090', 'A100 80GB' -> 'A100_80GB' (Shadeform's shade_instance_type look)"""
    w = str(gpu).replace("RTX ", "RTX").split()
    return "_".join(w)


class ShadeformDialect:
    def __init__(self):
        self.keys = []
        self.where = {}             # pid -> (cloud, region, shade_instance_type)
        self.types_requests = 0
        self.force_status = {}      # pid -> a status to report instead of the model's ("error", "pending", ...)
        self._lock = threading.Lock()

    def _type(self, o):
        cloud = o.get("cloud") or "fakecloud"
        return {"cloud": cloud, "region": o.get("region"), "shade_instance_type": o.get("stype") or stype_of(o["gpu"]),
                "cloud_instance_type": o["id"], "deployment_type": o.get("deployment_type", "vm"),
                "hourly_price": int(round(float(o.get("dph") or 0) * 100)),
                "configuration": {"gpu_type": o["gpu"], "num_gpus": o.get("gpus", 1),
                                  "vram_per_gpu_in_gb": o.get("vram_gb"), "storage_in_gb": o.get("storage_gb", 200),
                                  "vcpus": 8, "memory_in_gb": 64, "os_options": ["ubuntu22.04_cuda12.2_shade_os"]},
                "availability": [{"region": o.get("region"), "available": bool(o.get("available")),
                                  "display_name": str(o.get("region")).replace("-", " ").title()}]}

    def _inst(self, v):
        cloud, region, stype = self.where.get(v["id"], ("fakecloud", "us-east", stype_of(v["gpu"])))
        conn = v.get("conn") or {}
        status = self.force_status.get(v["id"]) or STATUS.get(v["status"], v["status"])
        return {"id": v["id"], "name": v["label"], "status": status, "cloud": cloud, "region": region,
                "shade_instance_type": stype, "cloud_assigned_id": "c-" + v["id"], "shade_cloud": True,
                "ip": conn.get("host") if status == "active" else None,
                "ssh_port": conn.get("port") if status == "active" else None,
                "ssh_user": conn.get("user") if status == "active" else None,
                "hourly_price": int(round(float(v.get("dph") or 0) * 100)),
                "configuration": {"gpu_type": v["gpu"], "num_gpus": 1},
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(v.get("started") or time.time()))}

    def handle(self, model, method, path, query, body, auth):
        parts = [p for p in path.split("/") if p]
        if parts[:1] == ["v1"]:
            parts = parts[1:]
        if parts == ["instances", "types"] and method == "GET":
            model.check("offers", auth)
            self.types_requests += 1
            return 200, {"instance_types": [self._type(o) for o in model.offers()]}
        if parts == ["sshkeys"] and method == "GET":
            with self._lock:
                return 200, {"ssh_keys": [dict(k) for k in self.keys]}
        if parts == ["sshkeys", "add"] and method == "POST":
            with self._lock:
                k = {"id": "sk-%d" % (len(self.keys) + 1), "name": body.get("name"), "public_key": body.get("public_key"),
                     "is_default": False}
                self.keys.append(k)
                return 200, {"id": k["id"]}
        if parts == ["instances", "create"] and method == "POST":
            model.check("create", auth)
            if not any(k["id"] == body.get("ssh_key_id") for k in self.keys):
                return 400, {"error": "ssh_key_id not found"}
            want = (body.get("cloud"), body.get("region"), body.get("shade_instance_type"))
            match = [o for o in model.offers() if (self._type(o)["cloud"], o.get("region"),
                                                   self._type(o)["shade_instance_type"]) == want]
            live = [o for o in match if o.get("available") and float(o.get("dph") or 0) > 0]
            oid = (live or match or [{"id": "none"}])[0]["id"]
            pid = model.create(oid, body.get("name"), body.get("ssh_key_id"))   # 409 when gone / sold out
            self.where[pid] = want
            return 200, {"id": pid, "cloud_assigned_id": "c-" + pid}
        if parts == ["instances"] and method == "GET":
            model.check("list", auth)
            return 200, {"instances": [self._inst(v) for v in model.list()]}
        if len(parts) == 3 and parts[0] == "instances" and parts[2] == "info" and method == "GET":
            model.check("get", auth)
            return 200, self._inst(model.get(parts[1]))
        if len(parts) == 3 and parts[0] == "instances" and parts[2] == "delete" and method == "POST":
            model.check("destroy", auth)
            model.destroy(parts[1])
            return 200, {}
        if re.match(r"^instances", "/".join(parts)):
            return 405, {"error": "method not allowed"}
        return 404, {"error": "unknown path"}


def make(env, **kw):
    """provider_factory for the conformance kit"""
    from lp.gpuprov.shadeform import ShadeformRental

    def policy(dph, max_price, hours):
        if dph > max_price:
            raise AssertionError("above max price")
        return {"dph": dph}

    args = dict(key=env.key_getter, base=env.base_url, owner=lambda: env.owner_id, known_ids=env.known_ids,
                save=env.save, sleep=env.sleep, clock=time.time, stop_timeout=3, stop_step=0.01, timeout=5,
                policy_check=policy, log=lambda ev: None, say=lambda m: None)
    args.update(kw)
    return ShadeformRental(**args)


@contextlib.contextmanager
def kit_adapter(key):
    with FakeRentalServer(key=key, dialect=ShadeformDialect()) as fake:
        yield make, fake
