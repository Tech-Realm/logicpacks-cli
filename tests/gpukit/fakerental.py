"""A generic, stateful fake GPU rental server for tests (stdlib only, 127.0.0.1, one thread per request).

Two layers, so every adapter can reuse the same rental behaviour with its own wire format:

  RentalModel        the state: offers, instances and their life cycle, injected failures, delays, orphan seeding.
                     Thread-safe. Knows nothing about HTTP.
  FakeRentalServer   ThreadingHTTPServer on 127.0.0.1:<free port> that checks the key, logs every request and hands
                     the call to a dialect. The default dialect (RestDialect) is a small REST API used by the reference
                     provider (tests/gpukit/refprovider.py). An adapter author whose provider speaks GraphQL (RunPod) or
                     another REST shape writes a dialect class over the same model and gets everything else for free.

Life cycle of an instance (count-based, so tests stay fast and do not depend on wall-clock sleeps):

  create -> "loading" for the first `boot_polls` reads (and at least `boot_seconds`) -> "running" with conn
  destroy -> still listed (status "stopping") for `gone_after` more reads -> removed (404 / not in the list)
  stick(pid): destroy is accepted but the instance never goes away (a provider that keeps billing)

A "read" is any request that returns the instance (single get or a list that contains it).

Injected failures: fail(op, times=1, status=500, echo_auth=False). op is one of OPS. times=None = always.
echo_auth=True puts the caller's Authorization header into the error body, the way some real APIs echo requests:
an adapter must scrub that before it raises. Delays: latency (seconds per request) and per-op latency.

Isolation between scenarios: reset() starts a new generation. base_url carries it as a path prefix
(http://127.0.0.1:PORT/_g3); a request under an older prefix answers 410 and touches nothing (counted in
fake.stale_requests), so a thread left behind by a hung scenario cannot act on the boxes of the next one. Requests
without a prefix are served as the current generation. Instance ids also keep counting across reset().

Auth and where the key may go: by default a request is signed in when some header carries the raw key, or an
"Authorization: Basic" header whose decoded value contains it (Lambda style). The key may travel only in headers. A
dialect can change both: define authed(key, headers, query, body) -> bool, and/or key_in = ("header", "query", "body")
for a provider whose real protocol puts the key in the query or body (TensorDock's older API). Wherever it travels, the
key is redacted from fake.requests.

Proxies: urllib sends even 127.0.0.1 through http_proxy when no_proxy is unset (common on CI and corporate machines).
The conformance kit adds 127.0.0.1,localhost to NO_PROXY/no_proxy while it runs; code that talks to the fake outside
the kit should use urllib.request.build_opener(urllib.request.ProxyHandler({})) or set no_proxy itself.

Example (default dialect):

    with FakeRentalServer(key="k" * 24) as fake:
        fake.base_url                      # http://127.0.0.1:PORT
        fake.model.boot_polls = 2
        pid = fake.seed(label="lpc-0123456789ab-gpu-x")   # an orphan box the provider must adopt
        fake.fail("destroy", times=None)                  # every destroy answers HTTP 500
        fake.listed(pid)                                  # True while the provider would still bill it
"""
import base64
import binascii
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _QuickServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without HTTPServer.server_bind's socket.getfqdn() reverse lookup, which took 15-35 s on the
    macOS CI runners (a fake that never got to print its ready line)."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


OPS = ("offers", "create", "get", "list", "destroy")

DEFAULT_OFFERS = (
    # unsorted on purpose; one free (dph 0) and one unavailable offer that a provider must never return
    {"id": "o-4090-b", "gpu": "RTX 4090", "dph": 0.55, "available": True, "region": "eu-west", "vram_gb": 24},
    {"id": "o-3090-a", "gpu": "RTX 3090", "dph": 0.22, "available": True, "region": "us-east", "vram_gb": 24},
    {"id": "o-a100-a", "gpu": "A100 80GB", "dph": 1.49, "available": True, "region": "us-west", "vram_gb": 80},
    {"id": "o-4090-a", "gpu": "RTX 4090", "dph": 0.39, "available": True, "region": "us-east", "vram_gb": 24},
    {"id": "o-free", "gpu": "RTX 3060", "dph": 0.0, "available": True, "region": "us-east", "vram_gb": 12},
    {"id": "o-gone", "gpu": "RTX 4090", "dph": 0.11, "available": False, "region": "eu-west", "vram_gb": 24},
)


class FakeFault(Exception):
    def __init__(self, status, message):
        Exception.__init__(self, message)
        self.status = status
        self.message = message


class RentalModel:
    """The provider side of a rental account. All public methods are thread-safe."""

    def __init__(self, offers=DEFAULT_OFFERS, boot_polls=2, boot_seconds=0.0, gone_after=2, ssh_host="127.0.0.1"):
        self._lock = threading.RLock()
        self._initial_offers = [dict(o) for o in offers]
        self.ssh_host = ssh_host
        self.defaults = {"boot_polls": boot_polls, "boot_seconds": boot_seconds, "gone_after": gone_after}
        self.reset()

    # ------------------------------------------------------------ setup
    def reset(self):
        with self._lock:
            self.offers_list = [dict(o) for o in self._initial_offers]
            self.instances = {}       # pid -> dict
            self.faults = {}          # op -> [times_left or None, status, echo_auth, message]
            self.op_latency = {}
            self.latency = 0.0
            self.boot_polls = self.defaults["boot_polls"]
            self.boot_seconds = self.defaults["boot_seconds"]
            self.gone_after = self.defaults["gone_after"]
            self.sold_out = False     # every create answers 409 (offer taken), nothing is rented
            # ids keep counting across reset(): a thread left over from an earlier (hung) scenario must never find a box
            # of a later scenario under an id it remembers
            self._seq = getattr(self, "_seq", 0)
            self.calls = {op: 0 for op in OPS}

    def fail(self, op, times=1, status=500, echo_auth=False, message=None):
        if op not in OPS:
            raise ValueError("unknown op %r (%s)" % (op, ", ".join(OPS)))
        with self._lock:
            self.faults[op] = [times, int(status), bool(echo_auth), message or "injected %s failure" % op]

    def clear_faults(self):
        with self._lock:
            self.faults.clear()

    def set_latency(self, seconds, op=None):
        with self._lock:
            if op:
                self.op_latency[op] = float(seconds)
            else:
                self.latency = float(seconds)

    def stick(self, pid):
        """destroy is accepted but the instance stays listed forever"""
        with self._lock:
            self.instances[str(pid)]["stuck"] = True

    def seed(self, label, gpu="RTX 4090", dph=0.39, state="running", started=None, ssh_key=None):
        """an instance that exists on the account without anyone having rented it through the provider (an orphan)"""
        with self._lock:
            pid = self._new_id()
            inst = self._make(pid, label, {"id": "seeded", "gpu": gpu, "dph": dph}, ssh_key, started)
            if state == "running":
                inst["reads"] = self.boot_polls
                inst["created_t"] = time.time() - self.boot_seconds
            self.instances[pid] = inst
            return pid

    # ------------------------------------------------------------ inspection (for tests)
    def listed(self, pid):
        with self._lock:
            return str(pid) in self.instances

    def instance(self, pid):
        with self._lock:
            i = self.instances.get(str(pid))
            return dict(i) if i else None

    # ------------------------------------------------------------ operations (called by dialects)
    def _new_id(self):
        self._seq += 1
        return "i%04d" % self._seq

    def _make(self, pid, label, offer, ssh_key, started=None):
        n = int(pid[1:])
        return {"id": pid, "label": label or "", "offer_id": offer["id"], "gpu": offer["gpu"], "dph": float(offer["dph"]),
                "ssh_key": ssh_key, "created_t": time.time(), "started": int(started or time.time()), "reads": 0,
                "destroy_reads": None, "stuck": False, "conn": {"host": self.ssh_host, "port": 22000 + n, "user": "root"}}

    def check(self, op, auth_value=""):
        """counts the call, waits the configured latency, raises FakeFault when a failure is injected for op"""
        with self._lock:
            self.calls[op] = self.calls.get(op, 0) + 1
            delay = self.latency + self.op_latency.get(op, 0.0)
            f = self.faults.get(op)
            fault = None
            if f:
                times, status, echo, msg = f
                if times is not None:
                    f[0] = times - 1
                    if f[0] <= 0:
                        del self.faults[op]
                fault = (status, msg + (" (request Authorization: %s)" % auth_value if echo else ""))
        if delay:
            time.sleep(delay)
        if fault:
            raise FakeFault(*fault)

    def offers(self, gpu=None):
        with self._lock:
            out = [dict(o) for o in self.offers_list]
        if gpu and gpu.lower() not in ("any", "cheapest", "gpu"):
            want = _norm(gpu)
            out = [o for o in out if want in _norm(o["gpu"])]
        return out

    def create(self, offer_id, label, ssh_key=None):
        with self._lock:
            offer = next((o for o in self.offers_list if o["id"] == offer_id), None)
            if self.sold_out or not offer or not offer.get("available") or float(offer.get("dph") or 0) <= 0:
                raise FakeFault(409, "offer_taken: %s is not available" % offer_id)
            pid = self._new_id()
            self.instances[pid] = self._make(pid, label, offer, ssh_key)
            return pid

    def _view(self, inst):
        if inst["destroy_reads"] is not None:
            status = "stopping"
        elif inst["reads"] >= self.boot_polls and time.time() - inst["created_t"] >= self.boot_seconds:
            status = "running"
        else:
            status = "loading"
        v = {"id": inst["id"], "label": inst["label"], "gpu": inst["gpu"], "dph": inst["dph"], "status": status,
             "started": inst["started"], "conn": dict(inst["conn"]) if status == "running" else None}
        return v

    def _read(self, inst):
        """one read of a listed instance: advances boot and the post-destroy countdown; None once it is gone"""
        if inst["destroy_reads"] is not None and not inst["stuck"]:
            if inst["destroy_reads"] >= self.gone_after:
                self.instances.pop(inst["id"], None)
                return None
            inst["destroy_reads"] += 1
        view = self._view(inst)
        inst["reads"] += 1
        return view

    def get(self, pid):
        with self._lock:
            inst = self.instances.get(str(pid))
            if not inst:
                raise FakeFault(404, "no such instance %s" % pid)
            v = self._read(inst)
            if v is None:
                raise FakeFault(404, "no such instance %s" % pid)
            return v

    def list(self):
        with self._lock:
            out = []
            for inst in list(self.instances.values()):
                v = self._read(inst)
                if v is not None:
                    out.append(v)
            return out

    def destroy(self, pid):
        with self._lock:
            inst = self.instances.get(str(pid))
            if not inst:
                raise FakeFault(404, "no such instance %s" % pid)
            if inst["destroy_reads"] is None:
                inst["destroy_reads"] = 0
            if self.gone_after <= 0 and not inst["stuck"]:
                self.instances.pop(inst["id"], None)


_GEN_RE = re.compile(r"^/_g(\d+)(?=/|$)")


def key_forms(key):
    """the key as it may appear once encoded: raw, url-quoted, hex, and stable base64 / urlsafe-base64 runs for each of
    the three byte alignments (so "user:KEY" in Basic auth, or the key base64'd into a URL, is still found)"""
    if not key:
        return []
    raw = key.encode("utf-8")
    forms = {key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key), binascii.hexlify(raw).decode()}
    for enc in (base64.b64encode, base64.urlsafe_b64encode):
        for k in range(3):
            full = enc(b"\0" * k + raw).decode().rstrip("=")
            skip = 4 * ((k + 2) // 3)          # characters that also depend on the bytes before the key
            mid = full[skip:-4]                 # the last group may depend on the bytes after it
            if len(mid) >= 16:
                forms.add(mid)
    return sorted(forms, key=len, reverse=True)


def contains_key(text, key):
    if not key or not text:
        return False
    return any(f in text for f in key_forms(key))


def redact_key(text, key):
    s = str(text)
    for f in key_forms(key):
        s = s.replace(f, "<KEY>")
    return s


def default_authed(key, headers):
    """signed in when a header carries the raw key, or Authorization: Basic whose decoded value contains it"""
    if not key:
        return False
    for k, v in headers.items():
        if key in v:
            return True
        if k.lower() == "authorization" and v[:6].lower() == "basic ":
            try:
                if key in base64.b64decode(v[6:].strip()).decode("utf-8", "replace"):
                    return True
            except (ValueError, binascii.Error):
                pass
    return False


def _norm(s):
    return "".join(c for c in str(s).lower() if c.isalnum()).replace("rtx", "").replace("geforce", "")


class RestDialect:
    """The default wire format (what tests/gpukit/refprovider.py speaks):

        GET    /v1/offers?gpu=RTX4090      200 {"offers": [{"id","gpu","dph","available","region","vram_gb"}]}
        POST   /v1/instances               {"offer_id","label","ssh_key"} -> 201 {"id"}; 409 offer taken
        GET    /v1/instances               200 {"instances": [view]}
        GET    /v1/instances/<id>          200 view | 404
        DELETE /v1/instances/<id>          202 {} | 404
    view = {"id","label","gpu","dph","status": loading|running|stopping,"started","conn": {"host","port","user"}|null}
    Auth: Authorization: Bearer <key>. Errors: {"error": "..."}.
    """

    def handle(self, model, method, path, query, body, auth):
        parts = [p for p in path.split("/") if p]
        if parts[:2] != ["v1", "offers"] and parts[:2] != ["v1", "instances"]:
            return 404, {"error": "unknown path"}
        if parts[1] == "offers" and method == "GET":
            model.check("offers", auth)
            return 200, {"offers": model.offers((query.get("gpu") or [None])[0])}
        if parts == ["v1", "instances"] and method == "POST":
            model.check("create", auth)
            pid = model.create(body.get("offer_id"), body.get("label"), body.get("ssh_key"))
            return 201, {"id": pid}
        if parts == ["v1", "instances"] and method == "GET":
            model.check("list", auth)
            return 200, {"instances": model.list()}
        if len(parts) == 3 and method == "GET":
            model.check("get", auth)
            return 200, model.get(parts[2])
        if len(parts) == 3 and method == "DELETE":
            model.check("destroy", auth)
            model.destroy(parts[2])
            return 202, {}
        return 405, {"error": "method not allowed"}


class FakeRentalServer:
    """ThreadingHTTPServer on 127.0.0.1 (free port) over a RentalModel and a dialect. Usable as a context manager.

    The key is checked on every request (default_authed or the dialect's authed hook), else 401. Every request is logged
    in self.requests as {"method","path","query","body","authed"} (path without the generation prefix); the key is never
    stored in the log. A request that puts the key (or an encoding of it) into the URL or the body, where the dialect's
    key_in does not allow it, is recorded in self.key_in_url / self.key_in_body (the conformance kit fails on it).
    """

    def __init__(self, key=None, model=None, dialect=None, **model_kw):
        self.key = key
        self.model = model or RentalModel(**model_kw)
        self.dialect = dialect or RestDialect()
        self.requests = []
        self.key_in_url = []
        self.key_in_body = []
        self.generation = 1
        self.stale_requests = 0
        self._httpd = None
        self._thread = None

    # ------------------------------------------------------------ lifecycle
    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _serve(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                fake._handle(self, raw)

            do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = _serve

        self._httpd = _QuickServer(("127.0.0.1", 0), H)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    @property
    def root_url(self):
        return "http://127.0.0.1:%d" % self._httpd.server_address[1]

    @property
    def base_url(self):
        """the URL an adapter is given: carries the current generation (see the module docstring)"""
        return "%s/_g%d" % (self.root_url, self.generation)

    # ------------------------------------------------------------ the conformance kit's view of the fake
    def reset(self):
        self.generation += 1
        self.model.reset()
        self.requests.clear()
        self.key_in_url.clear()
        self.key_in_body.clear()

    def fail(self, op, times=1, status=500, echo_auth=False, message=None):
        self.model.fail(op, times=times, status=status, echo_auth=echo_auth, message=message)

    def clear_faults(self):
        self.model.clear_faults()

    def stick(self, pid):
        self.model.stick(pid)

    def seed(self, label, **kw):
        return self.model.seed(label, **kw)

    def listed(self, pid):
        return self.model.listed(pid)

    def instance(self, pid):
        return self.model.instance(pid)

    # ------------------------------------------------------------ http
    def _key_places(self):
        return tuple(getattr(self.dialect, "key_in", None) or ("header",))

    def _authed(self, headers, query, body):
        fn = getattr(self.dialect, "authed", None)
        if fn is not None:
            return bool(fn(self.key, headers, query, body))
        return default_authed(self.key, headers)

    def _handle(self, h, raw):
        u = urllib.parse.urlsplit(h.path)
        path = u.path
        m = _GEN_RE.match(path)
        if m:
            if int(m.group(1)) != self.generation:
                self.stale_requests += 1
                return self._send(h, 410, {"error": "stale: this request belongs to an earlier gpukit scenario"})
            path = path[m.end():] or "/"
        query = urllib.parse.parse_qs(u.query)
        headers = dict(h.headers.items())
        auth = " ".join(headers.values())
        key = self.key
        places = self._key_places()
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {"_raw": raw[:200].decode("utf-8", "replace")}
        authed = bool(key) and self._authed(headers, query, body)
        logged_query = u.query
        logged_body = body
        if key:
            in_url = contains_key(urllib.parse.unquote(h.path), key) or contains_key(h.path, key)
            if in_url and "query" not in places:
                self.key_in_url.append(h.command + " " + path)
            if in_url:
                logged_query = "<key>"
            dumped = json.dumps(body)
            if contains_key(dumped, key):
                if "body" not in places:
                    self.key_in_body.append(h.command + " " + path)
                    logged_body = {"_key_in_body": True}
                else:
                    logged_body = json.loads(dumped.replace(key, "<KEY>"))
        self.requests.append({"method": h.command, "path": path, "query": logged_query, "body": logged_body, "authed": authed})
        if key and not authed:
            return self._send(h, 401, {"error": "unauthorized: bad or missing API key"})
        try:
            status, obj = self.dialect.handle(self.model, h.command, path, query, body,
                                              h.headers.get("Authorization") or auth)
        except FakeFault as e:
            status, obj = e.status, {"error": e.message}
        except Exception as e:     # a dialect bug must show up as a 500, not a hung client
            status, obj = 500, {"error": "fake server error: %s" % type(e).__name__}
        self._send(h, status, obj)

    def _send(self, h, status, obj):
        data = json.dumps(obj).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)
