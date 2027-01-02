"""gpukit fake for Hyperbolic's marketplace API (lp/gpuprov/hyperbolic.py): a dialect over the kit's RentalModel, so the
same rental behaviour (boot, slow terminate, stuck box, injected failures, echoed auth) and leak checks apply. stdlib only.

    POST /v1/marketplace                      -> nodes (model offers; unavailable offers have every GPU reserved)
    POST /v1/marketplace/instances/create     op create; 409 when sold out; 404 when the node left the marketplace;
                                              answers {"status": "success"} WITHOUT an instance id (named=True adds one)
    GET  /v1/marketplace/instances            op list (Hyperbolic has no single-instance GET)
    POST /v1/marketplace/instances/terminate  op destroy
    GET  /billing/get_current_balance         {"credits": cents}

    with kit_adapter(key) as (factory, fake): run_conformance(factory, fake)
"""
import contextlib
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    from .fakerental import FakeFault, FakeRentalServer
except ImportError:
    from fakerental import FakeFault, FakeRentalServer


class HyperbolicDialect:
    def __init__(self, named=False, credits_cents=1234):
        self.named = named
        self.credits_cents = credits_cents
        self.gone_nodes = set()       # offer ids whose node left the marketplace (create answers 404)
        self.create_bodies = []

    @staticmethod
    def node_name(offer_id):
        return "node-" + offer_id

    def _inst(self, model, v):
        status = {"loading": "starting", "running": "online", "stopping": "terminating"}.get(v["status"], "starting")
        raw = model.instance(v["id"]) or {}
        d = {"id": v["id"], "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(v["started"])), "end": None,
             "instance": {"status": status, "gpu_count": 1, "node_name": self.node_name(raw.get("offer_id", "")),
                          "pricing": {"price": {"amount": round(v["dph"] * 100, 4), "period": "hourly"}}}}
        if v.get("conn"):
            d["sshCommand"] = "ssh %s@%s -p %d" % (v["conn"]["user"], v["conn"]["host"], v["conn"]["port"])
        return d

    def handle(self, model, method, path, query, body, auth):
        p = path.rstrip("/")
        if p == "/v1/marketplace" and method == "POST":
            model.check("offers", auth)
            nodes = []
            for o in model.offers():
                if o["id"] in self.gone_nodes:
                    continue
                nodes.append({"id": self.node_name(o["id"]), "cluster_name": "cl-" + o["id"], "status": "node_ready",
                              "reserved": False, "gpus_total": 8, "gpus_reserved": 2 if o.get("available") else 8,
                              "hardware": {"gpus": [{"model": "NVIDIA-" + o["gpu"].replace(" ", "-"),
                                                     "ram": int(o.get("vram_gb") or 24) * 1024}],
                                           "storage": [{"capacity": 500}]},
                              "pricing": {"price": {"amount": round(float(o["dph"]) * 100, 4), "period": "hourly"}},
                              "location": {"region": o.get("region") or "somewhere"}})
            return 200, {"instances": nodes}
        if p == "/v1/marketplace/instances/create" and method == "POST":
            model.check("create", auth)
            self.create_bodies.append(dict(body or {}))
            node = str((body or {}).get("node_name") or "")
            oid = node[len("node-"):] if node.startswith("node-") else node
            if oid in self.gone_nodes:
                return 404, {"error": "Node %s not found" % node}
            try:
                pid = model.create(oid, "", (body or {}).get("ssh_public_key"))
            except FakeFault as e:
                if e.status == 409:
                    return 400, {"error": "Not enough GPUs available on this node"}
                raise
            return 200, ({"status": "success", "instance_name": pid} if self.named else {"status": "success"})
        if p == "/v1/marketplace/instances" and method == "GET":
            model.check("list", auth)
            return 200, {"instances": [self._inst(model, v) for v in model.list()]}
        if p == "/v1/marketplace/instances/terminate" and method == "POST":
            model.check("destroy", auth)
            model.destroy(str((body or {}).get("id")))
            return 200, {"status": "success"}
        if p == "/billing/get_current_balance" and method == "GET":
            return 200, {"credits": self.credits_cents}
        return 404, {"error": "unknown path"}


_tmp = []


def journal_for(env):
    """one fresh journal file per kit env (each scenario starts clean, like a fresh computer)"""
    path = getattr(env, "_hyperbolic_journal", None)
    if not path:
        if not _tmp:
            _tmp.append(tempfile.mkdtemp(prefix="gpukit-hyperbolic-"))
        path = os.path.join(_tmp[0], "journal-%d.json" % id(env))
        env._hyperbolic_journal = path
    return path


def make(env):
    from lp.gpuprov.hyperbolic import HyperbolicRental
    return HyperbolicRental(key=env.key_getter, base=env.base_url, owner_id=lambda: env.owner_id, known_ids=env.known_ids,
                            save=env.save, load=lambda mid: env.records.get(mid), journal=journal_for(env), sleep=env.sleep,
                            stop_interval=0.01)


@contextlib.contextmanager
def kit_adapter(key, named=False):
    with FakeRentalServer(key=key, dialect=HyperbolicDialect(named=named)) as fake:
        yield make, fake


def _cleanup():
    import shutil
    for d in _tmp:
        if d and os.path.basename(d).startswith("gpukit-hyperbolic-"):
            shutil.rmtree(d, ignore_errors=True)


import atexit  # noqa: E402

atexit.register(_cleanup)
