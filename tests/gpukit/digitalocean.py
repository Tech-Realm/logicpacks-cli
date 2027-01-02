"""DigitalOcean v2 wire format over the shared gpukit RentalModel, and the conformance hook for lp.gpuprov.digitalocean.

    GET    /sizes?page=&per_page=              200 {"sizes": [size], "links": {...}, "meta": {"total"}}
    GET    /account/keys                       200 {"ssh_keys": [{"id","fingerprint","public_key","name"}]}
    POST   /account/keys {"name","public_key"} 201 {"ssh_key": {...}}; 422 when the key is already there
    POST   /droplets {"name","region","size","image","ssh_keys","tags"}   202 {"droplet": {...}}; 422 no room
    GET    /droplets[?tag_name=]               200 {"droplets": [droplet]}
    GET    /droplets/<id>                      200 {"droplet": droplet} | 404 {"id": "not_found", "message"}
    POST   /droplets/<id>/actions {"type"}     201 {"action": {...}} | 404
    DELETE /droplets/<id>                      204 | 404
    size    = {"slug","description","price_hourly","price_monthly","regions","available","disk","gpu_info"}
    droplet = {"id","name","status": new|active|off,"tags","size_slug","size","region": {"slug"},
               "networks": {"v4": [{"ip_address","type": "public"}]}}
Errors: {"id": "...", "message": "..."}. Auth: Authorization: Bearer <token>.

Model mapping: offers -> sizes (model offer id = slug; one non-GPU size is added, the adapter must skip it), create /
get / list / destroy 1:1. The model's "stopping" (destroyed, still listed for gone_after reads) answers status "off".
Model "sold out" (409) answers DigitalOcean's 422 "Size is not available in this region.".
Real droplets always take ssh on port 22: the dialect sets the model box's conn port to 22 at create, so the kit's
conn check compares like with like.
"""
import contextlib
import threading

try:
    from .fakerental import FakeFault, FakeRentalServer
except ImportError:                     # run as a script
    from fakerental import FakeFault, FakeRentalServer

CPU_SIZE = {"slug": "s-1vcpu-1gb", "description": "Basic", "price_hourly": 0.00893, "price_monthly": 6.0,
            "regions": ["nyc1"], "available": True, "disk": 25, "vcpus": 1, "memory": 1024}


class DigitalOceanDialect:
    def __init__(self):
        self._lock = threading.Lock()
        self.keys = []            # account ssh keys
        self.tags = {}            # droplet id -> tags
        self.meta = {}            # droplet id -> {"region", "size", "image"}
        self.actions = []         # (droplet id, type)
        self.pending_deletes = 0  # DELETE answers 422 "pending event" this many times
        self.full_regions = set() # POST /droplets in these regions answers 422 "not available in this region"
        self.create_then_fail = None  # an HTTP status: the droplet IS created, then the answer is this error
        self.gpu_refused = False  # POST /droplets answers 403 (GPU droplets not enabled on the account)

    def _size(self, o):
        return {"slug": o["id"], "description": o["gpu"], "price_hourly": o["dph"], "price_monthly": round(o["dph"] * 672, 2),
                "regions": [o["region"]] if o.get("available") else [], "available": bool(o.get("available")),
                "disk": 720, "vcpus": 8, "memory": 65536,
                "gpu_info": {"count": 1, "model": ("amd_" if o["gpu"].upper().startswith("MI") else "nvidia_")
                             + o["gpu"].lower().replace(" ", "_"),
                             "vram": {"amount": o.get("vram_gb") or 24, "unit": "gib"}}}

    def _droplet(self, v):
        conn = v.get("conn") or {}
        status = {"loading": "new", "running": "active", "stopping": "off"}.get(v["status"], v["status"])
        m = self.meta.get(v["id"], {})
        nets = {"v4": [{"ip_address": conn["host"], "type": "public", "netmask": "255.255.240.0"},
                       {"ip_address": "10.0.0.5", "type": "private"}]} if conn and status == "active" else {"v4": []}
        return {"id": v["id"], "name": v["label"], "status": status, "tags": list(self.tags.get(v["id"], [])),
                "size_slug": m.get("size") or "seeded", "region": {"slug": m.get("region") or "nyc2"},
                "size": {"slug": m.get("size") or "seeded", "price_hourly": v["dph"]}, "networks": nets,
                "created_at": "2027-01-02T00:00:00Z"}

    def handle(self, model, method, path, query, body, auth):
        parts = [p for p in path.split("/") if p]
        if parts and parts[0] == "v2":
            parts = parts[1:]
        if parts == ["sizes"] and method == "GET":
            model.check("offers", auth)
            sizes = [self._size(o) for o in model.offers()] + [dict(CPU_SIZE)]
            page = int((query.get("page") or ["1"])[0])
            return 200, {"sizes": sizes if page == 1 else [], "links": {}, "meta": {"total": len(sizes)}}
        if parts == ["account", "keys"] and method == "GET":
            with self._lock:
                return 200, {"ssh_keys": [dict(k) for k in self.keys], "links": {}, "meta": {"total": len(self.keys)}}
        if parts == ["account", "keys"] and method == "POST":
            import base64
            import hashlib
            pub = str(body.get("public_key") or "")
            try:
                b = pub.split()[1]
                raw = base64.b64decode(b + "=" * (-len(b) % 4), validate=True)
            except Exception:
                return 422, {"id": "unprocessable_entity", "message": "Key invalid type, we support 'ssh-rsa', ..."}
            h = hashlib.md5(raw).hexdigest()
            fp = ":".join(h[i:i + 2] for i in range(0, 32, 2))
            with self._lock:
                if any(k["fingerprint"] == fp for k in self.keys):
                    return 422, {"id": "unprocessable_entity", "message": "SSH Key is already in use on your account"}
                k = {"id": 1000 + len(self.keys), "fingerprint": fp, "public_key": pub, "name": body.get("name")}
                self.keys.append(k)
            return 201, {"ssh_key": dict(k)}
        if parts == ["droplets"] and method == "POST":
            model.check("create", auth)
            if self.gpu_refused:
                return 403, {"id": "forbidden", "message": "You are not authorized to create GPU Droplets."}
            if body.get("region") in self.full_regions:
                return 422, {"id": "unprocessable_entity", "message": "Size is not available in this region."}
            try:
                pid = model.create(body.get("size"), body.get("name"), body.get("ssh_keys"))
            except FakeFault as e:
                if e.status == 409:
                    raise FakeFault(422, "Size is not available in this region.")
                raise
            with model._lock:
                inst = model.instances.get(pid)
                if inst:
                    inst["conn"]["port"] = 22
            with self._lock:
                self.tags[pid] = [t for t in (body.get("tags") or []) if isinstance(t, str)]
                self.meta[pid] = {"region": body.get("region"), "size": body.get("size"), "image": body.get("image")}
            if self.create_then_fail:
                return self.create_then_fail, {"id": "server_error", "message": "Server was unable to give you a response."}
            return 202, {"droplet": {"id": pid, "name": body.get("name"), "status": "new", "tags": self.tags[pid]}}
        if parts == ["droplets"] and method == "GET":
            model.check("list", auth)
            out = [self._droplet(v) for v in model.list()]
            tag = (query.get("tag_name") or [None])[0]
            if tag:
                out = [d for d in out if tag in d["tags"]]
            page = int((query.get("page") or ["1"])[0])
            return 200, {"droplets": out if page == 1 else [], "links": {}, "meta": {"total": len(out)}}
        if len(parts) == 2 and parts[0] == "droplets" and method == "GET":
            model.check("get", auth)
            try:
                return 200, {"droplet": self._droplet(model.get(parts[1]))}
            except FakeFault as e:
                if e.status == 404:
                    return 404, {"id": "not_found", "message": "The resource you were accessing could not be found."}
                raise
        if len(parts) == 3 and parts[0] == "droplets" and parts[2] == "actions" and method == "POST":
            if not model.listed(parts[1]):
                return 404, {"id": "not_found", "message": "The resource you were accessing could not be found."}
            with self._lock:
                self.actions.append((parts[1], body.get("type")))
            return 201, {"action": {"id": 1, "status": "in-progress", "type": body.get("type")}}
        if len(parts) == 2 and parts[0] == "droplets" and method == "DELETE":
            with self._lock:
                if self.pending_deletes > 0:
                    self.pending_deletes -= 1
                    return 422, {"id": "unprocessable_entity", "message": "Droplet already has a pending event."}
            model.check("destroy", auth)
            try:
                model.destroy(parts[1])
            except FakeFault as e:
                if e.status == 404:
                    return 404, {"id": "not_found", "message": "The resource you were accessing could not be found."}
                raise
            return 204, {}
        return 404, {"id": "not_found", "message": "unknown path %s %s" % (method, path)}


def make(env):
    """provider_factory for the conformance kit: everything injected, no real token, store, API or sleep"""
    from lp.gpuprov.digitalocean import DigitalOceanRental
    return DigitalOceanRental(key=env.key_getter, base=env.base_url, save=env.save, known_ids=env.known_ids,
                              owner=lambda: env.owner_id, sleep=env.sleep, say=lambda m: None,
                              policy_check=lambda dph, mx, h: {"ok": True}, log=lambda ev: None, timeout=10)


@contextlib.contextmanager
def kit_adapter(key):
    """what tests/test_gpukit.py plugs in: ("digitalocean", "gpukit.digitalocean:kit_adapter")"""
    with FakeRentalServer(key=key, dialect=DigitalOceanDialect()) as fake:
        yield make, fake
