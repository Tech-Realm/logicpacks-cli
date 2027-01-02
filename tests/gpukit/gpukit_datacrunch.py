"""gpukit plumbing for lp/gpuprov/datacrunch.py: a DataCrunch (Verda) wire dialect over the kit's RentalModel, with a real
OAuth2 token endpoint (client credentials, refresh tokens, expiry, revocation), and a kit factory for the real adapter.
stdlib only; no real provider call.

    with kit_adapter(key) as (factory, fake): run_conformance(factory, fake)

The kit key is the client SECRET (client id "gpukit-client"): it travels only in the JSON body of POST /oauth2/token
(key_in = ("body",)); every other call must carry a Bearer access token that this fake minted and that has not expired.
Token knobs on the dialect (fake.dialect):
    token_ttl        expires_in of new access tokens (seconds, also enforced server-side on the wall clock)
    expire_all()     every access token issued so far answers 401 from now on (revoked / expired early)
    refresh_ok       False: refresh_token grants answer 400 invalid_grant (the adapter must fall back to client credentials)
    grants           list of grant types served, in order
    echo_token_body  True: a failed token request echoes the request body in its error message (must be scrubbed)
Routes (DataCrunch public API v1): POST /oauth2/token, GET /instance-types, GET /instance-availability,
GET|POST /sshkeys, POST /instances (answers the id as text), GET /instances[/<id>], PUT /instances {action: delete},
GET /balance.
"""
import contextlib
import json
import os
import secrets
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    from .fakerental import FakeFault, FakeRentalServer, RentalModel
except ImportError:
    from fakerental import FakeFault, FakeRentalServer, RentalModel

CLIENT_ID = "gpukit-client"


class _Text(str):
    """a 2xx answer sent as plain text (POST /instances and POST /sshkeys answer the new id as text)"""


class DataCrunchDialect:
    key_in = ("body",)

    def __init__(self, client_id=CLIENT_ID, token_ttl=3600, balance=100.0, currency="usd"):
        self.client_id = client_id
        self.token_ttl = token_ttl
        self.refresh_ok = True
        self.echo_token_body = False
        self.balance = balance
        self.currency = currency
        self.grants = []
        self.tokens = {}          # access token -> wall-clock expiry
        self.refresh = set()
        self.keys = []
        self.meta = {}            # instance id -> {"instance_type","location","hostname","is_spot","os_volume_id"}
        self.deleted_volumes = []
        self.rejected = 0         # requests refused with 401 for a bad/expired token
        self._lock = threading.Lock()

    # ------------------------------------------------------------ auth
    def expire_all(self):
        with self._lock:
            for t in self.tokens:
                self.tokens[t] = 0

    def _mint(self):
        a, r = "dcat_" + secrets.token_hex(12), "dcrt_" + secrets.token_hex(12)
        with self._lock:
            self.tokens[a] = time.time() + float(self.token_ttl)
            self.refresh.add(r)
        return {"access_token": a, "refresh_token": r, "scope": "cloud-api-v1", "token_type": "Bearer",
                "expires_in": self.token_ttl}

    def authed(self, key, headers, query, body):
        if isinstance(body, dict) and body.get("grant_type"):
            return True           # the token route checks the credentials itself (and answers 401/400)
        auth = ""
        for k, v in headers.items():
            if k.lower() == "authorization":
                auth = v
        if not auth.startswith("Bearer "):
            return False
        with self._lock:
            exp = self.tokens.get(auth[7:].strip())
        ok = exp is not None and time.time() < exp
        if not ok:
            self.rejected += 1
        return ok

    def _token(self, key, body):
        g = body.get("grant_type")
        echo = (" (request: %s)" % json.dumps(body)) if self.echo_token_body else ""
        if g == "client_credentials":
            if body.get("client_id") != self.client_id or not key or body.get("client_secret") != key:
                return 401, {"code": "unauthorized_request", "message": "Invalid client credentials" + echo}
            self.grants.append(g)
            return 200, self._mint()
        if g == "refresh_token":
            r = body.get("refresh_token")
            with self._lock:
                ok = self.refresh_ok and r in self.refresh
                if ok:
                    self.refresh.discard(r)       # refresh tokens are single use
            if not ok:
                return 400, {"code": "invalid_grant", "message": "refresh token expired or unknown" + echo}
            self.grants.append(g)
            return 200, self._mint()
        return 400, {"code": "invalid_request", "message": "unknown grant_type"}

    # ------------------------------------------------------------ views
    def _inst(self, v):
        m = self.meta.get(v["id"]) or {"instance_type": "seeded", "location": "FIN-01", "hostname": "seeded",
                                       "is_spot": False, "os_volume_id": "vol-" + v["id"]}
        status = {"loading": "provisioning", "running": "running", "stopping": "deleting"}.get(v["status"], "ordered")
        return {"id": v["id"], "instance_type": m["instance_type"], "price_per_hour": v["dph"],
                "hostname": m["hostname"], "description": v["label"], "status": status,
                "ip": v["conn"]["host"] if v.get("conn") else None, "os_volume_id": m["os_volume_id"],
                "location": m["location"], "is_spot": m["is_spot"], "created_at": "2027-01-02T00:00:00Z",
                "ssh_key_ids": [], "gpu": {"description": "1x " + v["gpu"], "number_of_gpus": 1},
                "cpu": {}, "memory": {}, "storage": {}, "gpu_memory": {}}

    @staticmethod
    def _type(o):
        return {"id": "t-" + o["id"], "instance_type": o["id"], "price_per_hour": "%.4f" % float(o["dph"]),
                "spot_price": "%.4f" % (float(o["dph"]) / 2.0), "description": o["gpu"], "model": o["gpu"].split()[-1],
                "name": o["gpu"], "display_name": o["gpu"], "currency": "usd", "manufacturer": "NVIDIA", "p2p": "",
                "best_for": [], "supported_os": [], "cpu": {"number_of_cores": 8},
                "gpu": {"description": "1x " + o["gpu"], "number_of_gpus": 1},
                "gpu_memory": {"size_in_gigabytes": o.get("vram_gb")}, "memory": {}, "storage": {}}

    # ------------------------------------------------------------ routes
    def handle(self, model, method, path, query, body, auth):
        p = path.rstrip("/")
        if p == "/oauth2/token" and method == "POST":
            return self._token(getattr(self, "_key", None), body)
        if p == "/instance-types" and method == "GET":
            model.check("offers", auth)
            return 200, [self._type(o) for o in model.offers()]
        if p == "/instance-availability" and method == "GET":
            model.check("offers", auth)
            locs = {}
            for o in model.offers():
                if o.get("available"):
                    locs.setdefault(o.get("region") or "FIN-01", []).append(o["id"])
            return 200, [{"location_code": k, "availabilities": v} for k, v in sorted(locs.items())]
        if p == "/balance" and method == "GET":
            return 200, {"amount": self.balance, "currency": self.currency}
        if p == "/sshkeys" and method == "GET":
            return 200, list(self.keys)
        if p == "/sshkeys" and method == "POST":
            kid = "k-%d" % (len(self.keys) + 1)
            self.keys.append({"id": kid, "name": body.get("name"), "key": body.get("key")})
            return 201, _Text(kid)
        if p == "/instances" and method == "POST":
            model.check("create", auth)
            try:
                pid = model.create(body.get("instance_type"), body.get("description"), (body.get("ssh_key_ids") or [None])[0])
            except FakeFault as e:
                if e.status == 409:
                    return 400, {"code": "invalid_request",
                                 "message": "Not enough capacity: %s is not available in %s right now"
                                            % (body.get("instance_type"), body.get("location_code"))}
                raise
            with model._lock:              # DataCrunch boxes answer ssh on 22
                model.instances[pid]["conn"]["port"] = 22
            self.meta[pid] = {"instance_type": body.get("instance_type"), "location": body.get("location_code"),
                              "hostname": body.get("hostname"), "is_spot": bool(body.get("is_spot")),
                              "os_volume_id": "vol-" + pid, "os_volume": body.get("os_volume"), "image": body.get("image"),
                              "contract": body.get("contract")}
            return 202, _Text(pid)
        if p == "/instances" and method == "GET":
            model.check("list", auth)
            return 200, [self._inst(v) for v in model.list()]
        if p.startswith("/instances/") and method == "GET":
            model.check("get", auth)
            try:
                return 200, self._inst(model.get(p.rsplit("/", 1)[1]))
            except FakeFault as e:
                if e.status == 404:
                    return 404, {"code": "not_found", "message": "Instance not found"}
                raise
        if p == "/instances" and method == "PUT":
            model.check("destroy", auth)
            if body.get("action") != "delete":
                return 400, {"code": "invalid_request", "message": "unsupported action in fake"}
            for iid in body.get("id") or []:
                try:
                    model.destroy(iid)
                except FakeFault as e:
                    if e.status == 404:
                        return 404, {"code": "not_found", "message": "Instance not found"}
                    raise
            if body.get("delete_permanently"):
                self.deleted_volumes += list(body.get("volume_ids") or [])
            return 202, _Text("")
        return 404, {"code": "not_found", "message": "unknown path %s %s" % (method, p)}


class DataCrunchFake(FakeRentalServer):
    """FakeRentalServer that also answers text bodies (ids) the way DataCrunch does"""

    def __init__(self, key=None, dialect=None, **kw):
        dialect = dialect or DataCrunchDialect()
        dialect._key = key
        FakeRentalServer.__init__(self, key=key, dialect=dialect, **kw)

    def _send(self, h, status, obj):
        if isinstance(obj, _Text):
            data = str(obj).encode()
            h.send_response(status)
            h.send_header("Content-Type", "text/plain")
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            h.wfile.write(data)
            return
        FakeRentalServer._send(self, h, status, obj)


def factory(env):
    from lp.gpuprov.datacrunch import DataCrunchRental
    return DataCrunchRental(creds=lambda: (CLIENT_ID, env.key) if env.key else None, base=env.base_url,
                            save=env.save, known_ids=env.known_ids, owner=lambda: env.owner_id, log=lambda ev: None,
                            sleep=env.sleep, policy_check=lambda dph, mp, h, credit=None: {"ok": True},
                            stop_timeout=3, stop_step=0.01, say=lambda m: None)


@contextlib.contextmanager
def kit_adapter(key):
    with DataCrunchFake(key=key, model=RentalModel()) as fake:
        yield factory, fake
