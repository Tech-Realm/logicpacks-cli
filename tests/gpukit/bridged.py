"""gpukit plumbing for the bridged providers (lp/gpuprov/bridge.py): one dialect per provider wire format over the kit's
RentalModel, and a kit factory that builds the REAL adapter behind the REAL bridge, with every hook (key, records, owner id,
sleep) pointed at the kit. stdlib only; no real provider call.

    with kit_adapter("runpod", key) as (factory, fake): run_conformance(factory, fake)

Dialects (what each adapter really sends, mapped onto the ops offers/create/get/list/destroy):
  RunPodDialect      POST /graphql: gpuTypes, podFindAndDeployOnDemand, pod, myself.pods, podTerminate, myself.id
  LambdaDialect      GET /instance-types, GET|POST /ssh-keys, POST /instance-operations/launch|terminate, GET /instances[/id]
  TensorDockDialect  GET /hostnodes, POST|GET /instances, GET|DELETE /instances/<id>
  Modal              no HTTP API: FakeModalApi has ModalApi's methods and talks to the kit's default RestDialect, the Modal
                     token standing in for the key (Authorization header), so the same model and leak checks apply.
"""
import contextlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    from .fakerental import FakeFault, FakeRentalServer, RentalModel
except ImportError:
    from fakerental import FakeFault, FakeRentalServer, RentalModel


def _gql_error(msg):
    return 200, {"errors": [{"message": msg}], "data": None}


# ------------------------------------------------------------------ RunPod (GraphQL)
class RunPodDialect:
    @staticmethod
    def _pod(v, listing=False):
        status = {"loading": "RUNNING", "running": "RUNNING", "stopping": "EXITED"}.get(v["status"], "CREATED")
        up = max(1, int(time.time()) - int(v["started"]))
        if listing:
            rt = {"uptimeInSeconds": up}
        elif v["status"] == "running" and v.get("conn"):
            rt = {"uptimeInSeconds": up, "ports": [{"ip": v["conn"]["host"], "isIpPublic": True, "privatePort": 22,
                                                    "publicPort": v["conn"]["port"], "type": "tcp"}]}
        else:
            rt = None
        return {"id": v["id"], "name": v["label"], "desiredStatus": status, "costPerHr": v["dph"], "gpuCount": 1, "runtime": rt}

    def handle(self, model, method, path, query, body, auth):
        if path.rstrip("/") != "/graphql" or method != "POST":
            return 404, {"error": "unknown path"}
        q = str(body.get("query") or "")
        var = body.get("variables") or {}
        inp = var.get("input") or {}
        if "gpuTypes" in q:
            model.check("offers", auth)
            types = [{"id": o["id"], "displayName": o["gpu"], "memoryInGb": o.get("vram_gb"),
                      "secureCloud": bool(o.get("available")), "communityCloud": False,
                      "securePrice": float(o["dph"]) if o.get("available") else 0, "communityPrice": 0}
                     for o in model.offers()]
            return 200, {"data": {"gpuTypes": types}}
        if "podFindAndDeployOnDemand" in q:
            model.check("create", auth)
            pub = next((e.get("value") for e in inp.get("env") or [] if e.get("key") == "PUBLIC_KEY"), None)
            try:
                pid = model.create(inp.get("gpuTypeId"), inp.get("name"), pub)
            except FakeFault as e:
                if e.status == 409:
                    return _gql_error("There are no longer any instances available with the requested specifications.")
                raise
            v = model.instance(pid)
            return 200, {"data": {"podFindAndDeployOnDemand": {"id": pid, "name": v["label"], "desiredStatus": "RUNNING",
                                                                "costPerHr": v["dph"], "imageName": inp.get("imageName")}}}
        if "podTerminate" in q:
            model.check("destroy", auth)
            try:
                model.destroy(inp.get("podId"))
            except FakeFault as e:
                if e.status == 404:
                    return _gql_error("pod not found")
                raise
            return 200, {"data": {"podTerminate": None}}
        if "pod(input" in q:
            model.check("get", auth)
            try:
                v = model.get(inp.get("podId"))
            except FakeFault as e:
                if e.status == 404:
                    return 200, {"data": {"pod": None}}
                raise
            return 200, {"data": {"pod": self._pod(v)}}
        if "pods" in q:
            model.check("list", auth)
            return 200, {"data": {"myself": {"pods": [self._pod(v, listing=True) for v in model.list()]}}}
        if "myself" in q:
            return 200, {"data": {"myself": {"id": "user-1"}}}
        return _gql_error("unknown query")


# ------------------------------------------------------------------ Lambda Cloud (REST v1)
class LambdaDialect:
    def __init__(self):
        self.keys = []

    @staticmethod
    def _inst(v, model):
        status = {"loading": "booting", "running": "active", "stopping": "terminating"}.get(v["status"], "booting")
        return {"id": v["id"], "name": v["label"], "status": status,
                "ip": v["conn"]["host"] if v.get("conn") else None,
                "instance_type": {"name": "t-" + v["id"], "price_cents_per_hour": int(round(v["dph"] * 100)),
                                  "gpu_description": v["gpu"]},
                "region": {"name": "us-east-1"}}

    def handle(self, model, method, path, query, body, auth):
        p = path.rstrip("/")
        if p == "/instance-types" and method == "GET":
            model.check("offers", auth)
            d = {}
            for o in model.offers():
                d[o["id"]] = {"instance_type": {"name": o["id"], "description": o["gpu"], "gpu_description": o["gpu"],
                                                "price_cents_per_hour": int(round(float(o["dph"]) * 100)),
                                                "specs": {"gpus": 1, "storage_gib": 512}},
                              "regions_with_capacity_available": ([{"name": o.get("region") or "us-east-1",
                                                                    "description": o.get("region") or "us-east-1"}]
                                                                  if o.get("available") else [])}
            return 200, {"data": d}
        if p == "/ssh-keys" and method == "GET":
            return 200, {"data": list(self.keys)}
        if p == "/ssh-keys" and method == "POST":
            k = {"id": "k%d" % (len(self.keys) + 1), "name": body.get("name"), "public_key": body.get("public_key")}
            self.keys.append(k)
            return 200, {"data": k}
        if p == "/instance-operations/launch" and method == "POST":
            model.check("create", auth)
            try:
                pid = model.create(body.get("instance_type_name"), body.get("name"))
            except FakeFault as e:
                if e.status == 409:
                    return 400, {"error": {"code": "instance-operations/launch/insufficient-capacity",
                                           "message": "Not enough capacity to fulfill launch request."}}
                raise
            with model._lock:                   # Lambda boxes answer ssh on port 22 (the adapter never reads a port)
                model.instances[pid]["conn"]["port"] = 22
            return 200, {"data": {"instance_ids": [pid]}}
        if p == "/instance-operations/terminate" and method == "POST":
            model.check("destroy", auth)
            done = []
            for iid in body.get("instance_ids") or []:
                try:
                    model.destroy(iid)
                except FakeFault as e:
                    if e.status == 404:
                        return 404, {"error": {"code": "global/object-does-not-exist", "message": "no such instance"}}
                    raise
                done.append({"id": iid})
            return 200, {"data": {"terminated_instances": done}}
        if p == "/instances" and method == "GET":
            model.check("list", auth)
            return 200, {"data": [self._inst(v, model) for v in model.list()]}
        if p.startswith("/instances/") and method == "GET":
            model.check("get", auth)
            try:
                v = model.get(p.split("/")[-1])
            except FakeFault as e:
                if e.status == 404:
                    return 404, {"error": {"code": "global/object-does-not-exist", "message": "no such instance"}}
                raise
            return 200, {"data": self._inst(v, model)}
        return 404, {"error": {"code": "global/not-found", "message": "unknown path"}}


# ------------------------------------------------------------------ TensorDock (marketplace API v2)
class TensorDockDialect:
    @staticmethod
    def _inst(v):
        status = {"loading": "starting", "running": "running", "stopping": "deleting"}.get(v["status"], "starting")
        d = {"id": v["id"], "name": v["label"], "status": status, "rateHourly": v["dph"]}
        if v.get("conn"):
            d.update({"ipAddress": v["conn"]["host"], "portForwards": [{"internal_port": 22, "external_port": v["conn"]["port"]}]})
        return d

    def handle(self, model, method, path, query, body, auth):
        p = path.rstrip("/")
        if p == "/hostnodes" and method == "GET":
            model.check("offers", auth)
            hns = []
            for i, o in enumerate(model.offers()):
                hns.append({"id": "hn-" + o["id"], "location": {"city": o.get("region") or "somewhere"},
                            "pricing": {"per_vcpu_hr": 0, "per_gb_ram_hr": 0, "per_gb_storage_hr": 0},
                            "available_resources": {"available_ports": [20000 + i], "max_storage_gb": 1000,
                                                    "gpus": [{"v0Name": o["id"], "displayName": o["gpu"],
                                                              "availableCount": 1 if o.get("available") else 0,
                                                              "price_per_hr": float(o["dph"])}]}})
            return 200, {"data": {"hostnodes": hns}}
        if p == "/instances" and method == "POST":
            model.check("create", auth)
            a = ((body.get("data") or {}).get("attributes")) or {}
            gpus = ((a.get("resources") or {}).get("gpus")) or {}
            v0 = next(iter(gpus), None)
            try:
                pid = model.create(v0, a.get("name"), a.get("ssh_key"))
            except FakeFault as e:
                if e.status == 409:
                    return 409, {"error": "GPU no longer available on this hostnode"}
                raise
            return 201, {"data": {"type": "virtualmachine", "id": pid, "name": a.get("name"), "status": "starting"}}
        if p == "/instances" and method == "GET":
            model.check("list", auth)
            return 200, {"data": {"instances": [self._inst(v) for v in model.list()]}}
        if p.startswith("/instances/") and method == "GET":
            model.check("get", auth)
            return 200, {"data": self._inst(model.get(p.split("/")[-1]))}
        if p.startswith("/instances/") and method == "DELETE":
            model.check("destroy", auth)
            model.destroy(p.split("/")[-1])
            return 200, {}
        return 404, {"error": "unknown path"}


# ------------------------------------------------------------------ Modal (SDK stand-in over the default REST dialect)
MODAL_OFFERS = (
    {"id": "H100", "gpu": "H100", "dph": 0.30, "available": True, "region": "modal", "vram_gb": 80},
    {"id": "T4", "gpu": "T4", "dph": 0.10, "available": True, "region": "modal", "vram_gb": 16},
    {"id": "L4", "gpu": "L4", "dph": 0.12, "available": True, "region": "modal", "vram_gb": 24},
    {"id": "A10", "gpu": "A10", "dph": 0.0, "available": True, "region": "modal", "vram_gb": 24},
    {"id": "B200", "gpu": "B200", "dph": 0.01, "available": False, "region": "modal", "vram_gb": 180},
)


class FakeModalApi:
    """lp.gpuprov.modal_sbx.ModalApi's methods, backed by the kit's fake (RestDialect). Tags ride in the box label as JSON."""

    def __init__(self, base, key_getter):
        self.base = base.rstrip("/")
        self.key = key_getter
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(self, method, path, body=None):
        from lp.gpuprov import modal_sbx as M
        k = self.key()
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Authorization": "Bearer %s" % (k or ""), "Content-Type": "application/json"})
        try:
            with self.opener.open(r, timeout=10) as resp:
                raw = resp.read()
            return json.loads(raw or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise M.SandboxGone("Modal does not know sandbox %s" % path.rsplit("/", 1)[-1])
            raise M.ModalDown("Modal did not answer: HTTP %d" % e.code)     # like the SDK: never the request's headers
        except (urllib.error.URLError, OSError) as e:
            raise M.ModalDown("Modal did not answer: %s" % type(e).__name__)

    def installed(self):
        return True

    def broken(self):
        return ""

    def has_token(self):
        return bool(self.key())

    def create(self, gpu, cmd, timeout_s, tags):
        return self._req("POST", "/v1/instances", {"offer_id": gpu, "label": json.dumps(tags, sort_keys=True), "ssh_key": None})["id"]

    def tunnel(self, sid, port=22, wait_s=5):
        v = self._req("GET", "/v1/instances/%s" % sid)
        c = v.get("conn")
        return (c["host"], int(c["port"])) if v.get("status") == "running" and c else None

    def status(self, sid):
        self._req("GET", "/v1/instances/%s" % sid)
        return None

    def terminate(self, sid):
        self._req("DELETE", "/v1/instances/%s" % sid)

    def list(self, tags):
        out = []
        for v in self._req("GET", "/v1/instances").get("instances") or []:
            try:
                t = json.loads(v.get("label") or "")
            except ValueError:
                continue
            if isinstance(t, dict) and all(t.get(k) == val for k, val in tags.items()):
                out.append({"id": v["id"], "tags": t})
        return out


# ------------------------------------------------------------------ factories
DIALECTS = {"runpod": RunPodDialect, "lambda": LambdaDialect, "tensordock": TensorDockDialect}
SKIP = {
    "modal": {"offers_filter_gpu": "Modal has no RTX 4090 (T4, L4, A10, L40S, A100, H100, H200, B200): offers('RTX4090') is [] "
                                   "and p.note names the nearest; tests/test_gpuprov_bridge.py checks offers('H100') instead",
              "error_echo_scrubbed": "Modal has no price API (offers() reads a list-price table, it cannot fail over HTTP); "
                                     "tests/test_gpuprov_bridge.py ModalExtra checks rent() on an echoed HTTP 500"},
}


def factory(name):
    def make(env):
        from lp.gpuprov import bridge
        hooks = dict(save=env.save, load=lambda mid: env.records.get(mid), log=lambda ev: None)
        common = dict(known=env.known_ids, owner=lambda: env.owner_id, **hooks)
        if name == "modal":
            inner = bridge.build_inner("modal", api=FakeModalApi(env.base_url, env.key_getter), sleep=env.sleep,
                                       stop_interval=0.01, **common)
            return bridge.make("modal", inner=inner, **hooks)
        kw = dict(key=env.key_getter, base=env.base_url, sleep=env.sleep, **common)
        if name == "lambda":
            kw.update(policy_check=lambda dph, mp, h: "ok", stop_timeout=3, stop_step=0.01)
        else:
            kw.update(stop_interval=0.01)
        inner = bridge.build_inner(name, **kw)
        return bridge.make(name, inner=inner, key=env.key_getter, **hooks)
    return make


@contextlib.contextmanager
def kit_adapter(name, key):
    if name == "modal":
        fake = FakeRentalServer(key=key, model=RentalModel(offers=MODAL_OFFERS))
    else:
        fake = FakeRentalServer(key=key, dialect=DIALECTS[name]())
    with fake:
        yield factory(name), fake
