"""Vultr API v2 wire format over the gpukit RentalModel (tests only, 127.0.0.1, no real Vultr call).

    GET    /v2/plans?type=vcg[&per_page&cursor]   {"plans": [plan], "meta": {"total", "links": {"next", "prev"}}}
    GET    /v2/regions                            {"regions": [{"id","city","country","continent"}]}
    GET    /v2/regions/<id>/availability?type=vcg {"available_plans": [plan id]}
    GET    /v2/ssh-keys / POST /v2/ssh-keys       {"ssh_keys": [...]} / 201 {"ssh_key": {"id","name","ssh_key","date_created"}}
    POST   /v2/instances                          202 {"instance": view} (with a default_password, like Vultr)
    GET    /v2/instances[?label=&tag=]            {"instances": [view], "meta": ...}
    GET    /v2/instances/<id>                     {"instance": view} | 404
    DELETE /v2/instances/<id>                     204 | 404
    GET    /v2/account                            {"account": {...}}
Errors are {"error": "...", "status": N}. Each model offer is one plan (id = offer id) sold in one region (offer region).
Knobs on the dialect: page_size (plans/instances per page, to test cursors), lose_create (creates the box, then answers
HTTP 504 / or hangs `lose_create_sleep` seconds with no answer), account_status (GET /account answers that HTTP status),
create_status (POST /instances answers that status with create_message, nothing created), ssh_status (ssh-key calls).
"""
import contextlib
import time
import urllib.parse
from datetime import datetime, timezone

try:
    from .fakerental import FakeFault, FakeRentalServer
except ImportError:
    from fakerental import FakeFault, FakeRentalServer

PASSWORD = "fake-root-pw-DO-NOT-STORE-7x9"
CITIES = {"us-east": ("New Jersey", "US"), "eu-west": ("Amsterdam", "NL"), "us-west": ("Los Angeles", "US")}


class VultrDialect:
    def __init__(self):
        self.page_size = None
        self.lose_create = 0           # number of creates that create the box and then fail
        self.lose_create_sleep = 0.0   # > 0: hang (no answer) instead of HTTP 504
        self.account_status = None
        self.create_status = None
        self.create_message = "Server add failed"
        self.ssh_status = None
        self.ssh_keys = []
        self.extra = {}                # pid -> {"tags", "region", "plan", "os_id", "sshkey_id"}
        self.power = {}                # pid -> "stopped" (a box that powered itself off)
        self.bodies = []               # every create body (the key never goes there)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _err(status, msg):
        return status, {"error": msg, "status": status}

    def _plan(self, o):
        return {"id": o["id"], "vcpu_count": 8, "ram": 61440, "disk": 180, "bandwidth": 10240,
                "monthly_cost": round(float(o["dph"]) * 730, 2), "hourly_cost": float(o["dph"]), "type": "vcg",
                "locations": [o.get("region") or "us-east"], "gpu_vram_gb": o.get("vram_gb"),
                "gpu_type": "NVIDIA_" + str(o["gpu"]).replace(" ", "_")}

    def _page(self, items, query, field):
        n = self.page_size
        start = int((query.get("cursor") or ["0"])[0] or 0)
        if not n:
            return {field: items, "meta": {"total": len(items), "links": {"next": "", "prev": ""}}}
        chunk = items[start:start + n]
        nxt = str(start + n) if start + n < len(items) else ""
        return {field: chunk, "meta": {"total": len(items), "links": {"next": nxt, "prev": ""}}}

    def _view(self, model, v):
        pid = v["id"]
        x = self.extra.get(pid, {})
        inst = model.instance(pid) or {}
        st = v["status"]
        status, power, server = "pending", "running", "none"
        if st == "running":
            status, server = "active", "ok"
        elif st == "stopping":
            status, power, server = "active", "stopped", "locked"
        if self.power.get(pid) == "stopped" and st != "stopping":
            status, power, server = "active", "stopped", "ok"
        conn = v.get("conn") or inst.get("conn") or {}
        return {"id": pid, "label": v["label"], "tags": list(x.get("tags") or []), "plan": x.get("plan") or inst.get("offer_id"),
                "region": x.get("region") or "us-east", "os": "Ubuntu 22.04 LTS x64", "status": status,
                "power_status": power, "server_status": server,
                "main_ip": conn.get("host") if status == "active" and server == "ok" else "0.0.0.0",
                "date_created": datetime.fromtimestamp(v["started"], timezone.utc).isoformat()}

    # ------------------------------------------------------------ dispatch
    def handle(self, model, method, path, query, body, auth):
        parts = [p for p in path.split("/") if p]
        if parts[:1] != ["v2"]:
            return self._err(404, "unknown path")
        parts = parts[1:]
        if parts == ["account"] and method == "GET":
            if self.account_status:
                return self._err(self.account_status, "account problem %d" % self.account_status)
            return 200, {"account": {"name": "qa", "balance": -5.0, "pending_charges": 0.4}}
        if parts == ["plans"] and method == "GET":
            model.check("offers", auth)
            plans = [self._plan(o) for o in model.offers_list]
            if (query.get("type") or [""])[0] not in ("", "vcg", "all"):
                plans = []
            return 200, self._page(plans, query, "plans")
        if parts == ["regions"] and method == "GET":
            regs = sorted({o.get("region") or "us-east" for o in model.offers_list})
            return 200, {"regions": [{"id": r, "city": CITIES.get(r, (r, "XX"))[0], "country": CITIES.get(r, (r, "XX"))[1],
                                      "continent": "Earth", "options": []} for r in regs],
                         "meta": {"total": len(regs), "links": {"next": "", "prev": ""}}}
        if len(parts) == 3 and parts[0] == "regions" and parts[2] == "availability" and method == "GET":
            ids = [o["id"] for o in model.offers_list if (o.get("region") or "us-east") == parts[1]
                   and o.get("available") and not model.sold_out]
            return 200, {"available_plans": ids}
        if parts == ["ssh-keys"]:
            if self.ssh_status:
                return self._err(self.ssh_status, "ssh key problem")
            if method == "GET":
                return 200, self._page(list(self.ssh_keys), query, "ssh_keys")
            if method == "POST":
                k = {"id": "sk-%04d" % (len(self.ssh_keys) + 1), "name": body.get("name"), "ssh_key": body.get("ssh_key"),
                     "date_created": datetime.now(timezone.utc).isoformat()}
                self.ssh_keys.append(k)
                return 201, {"ssh_key": k}
        if parts == ["instances"] and method == "POST":
            return self._create(model, body, auth)
        if parts == ["instances"] and method == "GET":
            model.check("list", auth)
            views = [self._view(model, v) for v in model.list()]
            lab = (query.get("label") or [None])[0]
            tag = (query.get("tag") or [None])[0]
            if lab:
                views = [v for v in views if v["label"] == lab]
            if tag:
                views = [v for v in views if tag in v["tags"]]
            return 200, self._page(views, query, "instances")
        if len(parts) == 2 and parts[0] == "instances" and method == "GET":
            model.check("get", auth)
            return 200, {"instance": self._view(model, model.get(urllib.parse.unquote(parts[1])))}
        if len(parts) == 2 and parts[0] == "instances" and method == "DELETE":
            model.check("destroy", auth)
            model.destroy(urllib.parse.unquote(parts[1]))
            return 204, None
        return self._err(405, "method not allowed")

    def _create(self, model, body, auth):
        self.bodies.append(dict(body))
        try:
            model.check("create", auth)
        except FakeFault as e:
            return self._err(e.status, e.message)
        if self.create_status:
            return self._err(self.create_status, self.create_message)
        plan = body.get("plan")
        offer = next((o for o in model.offers_list if o["id"] == plan), None)
        if not offer:
            return self._err(400, "Invalid plan")
        if body.get("region") != (offer.get("region") or "us-east"):
            return self._err(400, "Plan is not available in the selected region")
        if not body.get("sshkey_id") or not all(any(k["id"] == s for k in self.ssh_keys) for s in body["sshkey_id"]):
            return self._err(400, "Invalid SSH key id")
        try:
            pid = model.create(plan, body.get("label"), ssh_key=body["sshkey_id"][0])
        except FakeFault as e:
            if e.status == 409:
                return self._err(400, "Server add failed: Plan is not available in the selected region (out of stock)")
            return self._err(e.status, e.message)
        with model._lock:                                       # Vultr boxes answer ssh on port 22
            model.instances[pid]["conn"]["port"] = 22
        self.extra[pid] = {"tags": list(body.get("tags") or []), "region": body.get("region"), "plan": plan,
                           "os_id": body.get("os_id"), "sshkey_id": list(body.get("sshkey_id") or [])}
        if self.lose_create > 0:
            self.lose_create -= 1
            if self.lose_create_sleep:
                time.sleep(self.lose_create_sleep)
            return self._err(504, "gateway timeout")
        with model._lock:                                       # the answer itself is not a read (boot stays put)
            raw = model._view(model.instances[pid])
        v = self._view(model, raw)
        v["default_password"] = PASSWORD
        return 202, {"instance": v}


class VultrFake(FakeRentalServer):
    """FakeRentalServer that also answers 204 with no body (Vultr's DELETE)"""

    def _send(self, h, status, obj):
        if obj is None:
            h.send_response(status)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        FakeRentalServer._send(self, h, status, obj)


def make(env):
    from lp.gpuprov.vultr import VultrRental
    return VultrRental(key=env.key_getter, base=env.base_url + "/v2", owner_id=lambda: env.owner_id,
                       known_ids=env.known_ids, save=env.save, sleep=env.sleep)


@contextlib.contextmanager
def kit_adapter(key):
    with VultrFake(key=key, dialect=VultrDialect()) as fake:
        yield make, fake
