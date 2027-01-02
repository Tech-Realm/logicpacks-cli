"""The per-project mock server (127.0.0.1 only).

Routing: requests that keyd routes here carry `X-LogicPacks-Mock-Host: api.stripe.com` (no code edits in the app);
apps pointed at the mock by base URL use a prefix: /stripe/v1/..., /openai/v1/..., /resend/emails, /sendgrid/v3/...,
/generic/<path> (or the resource path itself). Control and pages live under /_lp/:
  GET /_lp/health  GET /_lp/state[?full=1]  POST /_lp/reset  POST /_lp/seed  POST /_lp/tick  GET /_lp/events
  GET /_lp/mail (outbox)  GET|POST /_lp/checkout/<cs_id> (Stripe checkout page)  GET /_lp/files/<id>.png
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

from lp.fasthttp import FastHTTPServer as ThreadingHTTPServer

from .. import util
from . import MOCK_HEADER
from .email_mock import EmailMock
from .generic_mock import GenericMock
from .openai_mock import OpenAIMock
from .store import Store
from .stripe_mock import StripeMock

PREFIX = {"stripe": "stripe", "openai": "openai", "resend": "email", "sendgrid": "email", "generic": "generic"}


def mock_dir(root):
    return os.path.join(root, ".logicpacks", ".mock")


def stripe_signature(secret, payload, ts=None):
    ts = str(int(ts or time.time()))
    sig = hmac.new(secret.encode(), ("%s.%s" % (ts, payload)).encode(), hashlib.sha256).hexdigest()
    return "t=%s,v1=%s" % (ts, sig)


class MockServer:
    def __init__(self, root, cfg, port=0):
        self.root = root
        self.cfg = cfg
        self.store = Store(os.path.join(mock_dir(root), "state.db"))
        self.webhook_secret = cfg.get("webhook_secret") or "whsec_lpmock_local"
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(self))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.base_url = "http://127.0.0.1:%d" % self.port
        self.providers = {"stripe": StripeMock(self), "openai": OpenAIMock(self), "email": EmailMock(self), "generic": GenericMock(self)}
        self.by_host = {}
        for ns, p in self.providers.items():
            for h in getattr(p, "hosts", ()) or ():
                self.by_host[h] = ns
        self.logf = os.path.join(mock_dir(root), "mock.log")
        if not self.store.meta_get("seeded"):
            self.seed()

    # ---------------- state
    def seed(self):
        n = 0
        d = seed_dir(self.root)
        for ns, prov in self.providers.items():
            data = util.load_json(os.path.join(d, "%s.json" % ns), None) if d else None
            n += prov.seed(data) if ns != "generic" else prov.seed()
        self.store.meta_set("seeded", int(time.time()))
        return n

    def reset(self):
        self.store.wipe()
        return self.seed()

    def tick(self):
        return sum(p.tick() for p in self.providers.values())

    def state(self, full=False):
        out = {"port": self.port, "counts": self.store.counts(), "events": len(self.store.events(None, 1000)),
               "webhooks": self.webhook_targets()}
        if full:
            out["objects"] = self.store.dump()
            for ns in out["objects"].values():
                for k in ns.get("files", []):
                    k.pop("_content", None)
        return out

    # ---------------- webhooks (Stripe-signed, delivered to the app straight, never through a proxy)
    def webhook_targets(self):
        t = list(self.cfg.get("webhooks") or [])
        for we in self.store.list("stripe", "webhook_endpoints"):
            if we.get("url") and we.get("status") != "disabled" and we["url"] not in t:
                t.append(we["url"])
        return t

    def emit(self, ns, etype, obj):
        ev = self.store.add_event(ns, etype, obj)
        if ns == "stripe":
            targets = self.webhook_targets()
            if targets:
                threading.Thread(target=self._deliver, args=(ev, targets), daemon=True).start()
        return ev

    def _deliver(self, ev, targets):
        payload = json.dumps(ev)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for url in targets:
            rec = {"url": url, "at": int(time.time())}
            for attempt in range(3):
                req = urllib.request.Request(url, data=payload.encode(), method="POST", headers={
                    "Content-Type": "application/json", "User-Agent": "Stripe/1.0 (+LogicPacks mock)",
                    "Stripe-Signature": stripe_signature(self.webhook_secret, payload), MOCK_HEADER: "1"})
                try:
                    with opener.open(req, timeout=10) as r:
                        rec["status"] = r.status
                        break
                except urllib.error.HTTPError as e:
                    rec["status"] = e.code
                    break
                except Exception as e:
                    rec["status"] = 0
                    rec["error"] = type(e).__name__
                    time.sleep(0.5 * (attempt + 1))
            self.store.mark_delivery(ev["id"], rec)
            self._log("POST", "webhook", "%s -> %s" % (ev["type"], urllib.parse.urlsplit(url).path), rec.get("status", 0), 0)

    def _log(self, method, ns, tpl, status, ms):
        self.store.log(method, ns, tpl, status, ms)
        try:
            with open(self.logf, "a", encoding="utf-8") as f:
                f.write("%s %s %s %s %s %dms\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), method, ns, tpl, status, ms))
        except OSError:
            pass

    # ---------------- dispatch
    def route(self, method, path, headers):
        host = (headers.get(MOCK_HEADER + "-Host") or "").lower().split(":")[0]
        if not host:
            h = (headers.get("Host") or "").lower().split(":")[0]
            if h and h not in ("127.0.0.1", "localhost"):
                host = h
        if host:
            ns = self.by_host.get(host) or ("generic" if host in self.providers["generic"].hosts else None)
            return ns, path
        seg = path.lstrip("/").split("/", 1)
        if seg[0] in PREFIX:
            ns = PREFIX[seg[0]]
            rest = "/" + (seg[1] if len(seg) > 1 else "")
            return ns, (path if ns == "generic" else rest)
        r, _ = self.providers["generic"].match(path)
        return ("generic", path) if r else (None, path)

    def dispatch(self, method, raw_path, headers, body):
        t0 = time.time()
        u = urllib.parse.urlsplit(raw_path)
        ns, path = self.route(method, u.path, headers)
        if ns is None:
            out = (404, {"error": "LogicPacks mock: no provider for %s (stripe, openai, email, generic)" % u.path}, u.path)
        else:
            prov = self.providers[ns]
            denied = prov.auth(headers)
            if denied:
                out = denied + (u.path,)
            else:
                try:
                    out = prov.handle(method, path, u.query, body, headers)
                except Exception as e:   # a mock bug must not kill the app's request
                    out = (500, {"error": {"type": "api_error", "message": "LogicPacks mock error: %s" % type(e).__name__}}, path)
        code, data, tpl = out
        self._log(method, ns or "-", tpl, code, int((time.time() - t0) * 1000))
        return code, data


def seed_dir(root):
    from .. import superskills
    m = superskills.manifest(root)
    dd = m.get("demo") if isinstance(m.get("demo"), dict) else {}
    for rel in (dd.get("mock_seed"), ".logicpacks/demo"):
        if rel and os.path.isdir(os.path.join(root, rel)):
            return os.path.join(root, rel)
    return None


def make_handler(ms):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "LogicPacksMock/1.0"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", extra=None):
            if isinstance(body, tuple) and body and body[0] == "sse":
                b = body[1].encode()
                ctype = "text/event-stream"
            elif isinstance(body, (dict, list)):
                b = json.dumps(body).encode()
            elif isinstance(body, str):
                b = body.encode()
            else:
                b = body or b""
            self.send_response(code)
            if b or code not in (204,):
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header(MOCK_HEADER, "1")
            self.send_header("Request-Id", "req_lpmock_%d" % int(time.time() * 1000))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def _do(self):
            body = self._body()
            u = urllib.parse.urlsplit(self.path)
            if u.path.startswith("/_lp/"):
                return self.control(u, body)
            code, data = ms.dispatch(self.command, self.path, self.headers, body)
            ctype = "application/json"
            if isinstance(data, (bytes, bytearray)) and data.startswith(b"\x89PNG"):
                ctype = "image/png"
            elif isinstance(data, (bytes, bytearray)) and data:
                ctype = "application/octet-stream"
            return self._send(code, data, ctype)

        def control(self, u, body):
            p = u.path.rstrip("/")
            qs = dict(urllib.parse.parse_qsl(u.query))
            if p == "/_lp/health":
                return self._send(200, {"ok": True, "mock": True, "providers": sorted(ms.providers), "port": ms.port})
            if p == "/_lp/state":
                return self._send(200, ms.state(full=bool(qs.get("full"))))
            if p == "/_lp/events":
                return self._send(200, {"events": ms.store.events(qs.get("ns"), int(qs.get("limit") or 50))})
            if p == "/_lp/logs":
                return self._send(200, {"logs": ms.store.logs(int(qs.get("n") or 50))})
            if p == "/_lp/reset" and self.command == "POST":
                return self._send(200, {"ok": True, "seeded": ms.reset()})
            if p == "/_lp/seed" and self.command == "POST":
                return self._send(200, {"ok": True, "seeded": ms.seed()})
            if p == "/_lp/tick" and self.command == "POST":
                return self._send(200, {"ok": True, "advanced": ms.tick()})
            if p in ("/_lp/mail", "/_lp/mail.json"):
                if p.endswith(".json"):
                    return self._send(200, {"emails": ms.store.list("email", "emails")})
                return self._send(200, ms.providers["email"].outbox_html(), "text/html; charset=utf-8")
            if p.startswith("/_lp/files/"):
                fid = p.split("/")[-1].rsplit(".", 1)[0]
                o = ms.store.get("openai", "images", fid)
                return self._send(200, base64.b64decode(o["b64"]), "image/png") if o else self._send(404, {"error": "no such file"})
            if p.startswith("/_lp/checkout/"):
                cid = p.split("/")[-1]
                st = ms.providers["stripe"]
                cs = st.obj("checkout_sessions", cid)
                if not cs:
                    return self._send(404, "<p>No such checkout session</p>", "text/html")
                if self.command == "POST":
                    cs = st.complete_checkout(cid)
                    to = cs.get("success_url") or "/_lp/checkout/" + cid
                    self.send_response(303)
                    self.send_header("Location", to.replace("{CHECKOUT_SESSION_ID}", cid))
                    self.send_header("Content-Length", "0")
                    self.send_header(MOCK_HEADER, "1")
                    return self.end_headers()
                return self._send(200, ("<!doctype html><meta charset=utf-8><title>Mock checkout</title><h1>LogicPacks mock checkout</h1>"
                                        "<p>Session %s: %s %s, status <b id=status>%s</b>. No real card is charged.</p>"
                                        "<form method=post><button id=pay>Pay (mock card 4242)</button></form>"
                                        % (cid, cs.get("amount_total"), cs.get("currency"), cs.get("status"))), "text/html; charset=utf-8")
            return self._send(404, {"error": "unknown control path"})

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _do
    return H


def serve(root, port):
    """Foreground server (started in the background by `logicpacks mock up`)."""
    from . import manage
    cfg = manage.load_cfg(root)
    ms = MockServer(root, cfg, port)
    cfg.update(port=ms.port, pid=os.getpid(), base_url=ms.base_url, started=int(time.time()))
    manage.save_cfg(root, cfg)
    try:
        ms.httpd.serve_forever()
    finally:
        ms.httpd.server_close()
