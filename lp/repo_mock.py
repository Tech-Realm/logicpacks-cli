"""Local stateful mock behind `logicpacks up` (no keys needed): http://127.0.0.1:<port>/<service>/<provider path>.

When lp has the converter's full mock (lp/mockserver.py: Stripe/OpenAI/Anthropic/email families, streaming) it serves every
request; otherwise this small generic one does: REST collections per service with GET/POST/PUT/PATCH/DELETE, Stripe-style list
envelopes and POST-to-update. State is one JSON file ({"<service>/<collection>": [records]}, the same format), seeded from
.logicpacks/demo/ by `logicpacks up`; changes stay across refreshes and restarts. Only `lpmock_` keys are accepted.
`GET /_lp/health` answers {"ok": true}.
"""
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler

from lp.fasthttp import FastHTTPServer as ThreadingHTTPServer

STRIPE_PREFIX = {"customers": "cus_", "payment_intents": "pi_", "charges": "ch_", "refunds": "re_", "products": "prod_",
                 "prices": "price_", "subscriptions": "sub_", "invoices": "in_", "checkout": "cs_test_", "sessions": "cs_test_"}


def _full_mock(state):
    try:
        from . import mockserver   # the converter's mock, when this lp has it
        return mockserver.Mock(state)
    except Exception:
        return None


class Generic:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)

    def handle(self, method, path, query, headers, raw):
        segs = [s for s in path.split("/") if s]
        if not segs:
            return 200, {"ok": True, "services": sorted({k.split("/")[0] for k in self.data})}
        svc, rest = segs[0], segs[1:]
        auth = headers.get("Authorization") or ""
        if auth and "lpmock_" not in auth:
            return 401, {"error": {"type": "invalid_request_error", "message": "LogicPacks local mock: only lpmock_ keys work here"}}
        while rest and re.fullmatch(r"v\d+", rest[0]):
            rest = rest[1:]
        if not rest:
            return 404, {"error": {"message": "no collection in %s" % path}}
        coll, rid, action = rest[0], (rest[1] if len(rest) > 1 else None), (rest[2] if len(rest) > 2 else None)
        stripe = svc == "stripe"
        body = parse_body(raw, headers.get("Content-Type"))
        with self.lock:
            items = self.data.setdefault("%s/%s" % (svc, coll), [])
            rec = next((x for x in items if str(x.get("id")) == str(rid)), None) if rid else None
            if method == "GET" and not rid:
                out = [x for x in items if all(str(x.get(k)) == v for k, v in query.items() if k not in ("limit", "starting_after", "expand[]"))]
                lim = int(query.get("limit") or 100)
                return 200, ({"object": "list", "data": out[:lim], "has_more": len(out) > lim, "url": "/v1/" + coll} if stripe else out[:lim])
            if rid and rec is None and not (method in ("PUT",)):
                return 404, {"error": {"type": "invalid_request_error", "message": "No such %s: '%s'" % (coll.rstrip("s"), rid)}}
            if method == "GET":
                return 200, rec
            if method == "POST" and not rid:
                new = dict(body)
                new["id"] = body.get("id") or (STRIPE_PREFIX.get(coll, coll[:3] + "_") if stripe else "") + secrets.token_hex(7)
                new.setdefault("created", int(time.time()))
                if stripe:
                    new.setdefault("object", coll.rstrip("s"))
                    new.setdefault("livemode", False)
                    if coll == "refunds":
                        new.setdefault("status", "succeeded")
                items.append(new)
                self.save()
                return 200, new
            if method in ("POST", "PATCH", "PUT") and rid:
                if action:      # e.g. /payment_intents/<id>/cancel
                    rec["status"] = {"cancel": "canceled", "capture": "succeeded", "confirm": "succeeded"}.get(action, action)
                elif rec is None:
                    rec = {"id": rid}
                    items.append(rec)
                for k, v in body.items():
                    if isinstance(v, dict) and isinstance(rec.get(k), dict):
                        rec[k].update(v)
                    else:
                        rec[k] = v
                self.save()
                return 200, rec
            if method == "DELETE" and rid:
                items.remove(rec)
                self.save()
                return 200, {"id": rid, "deleted": True}
        return 405, {"error": {"message": "method not allowed"}}


def parse_body(raw, ctype):
    if not raw:
        return {}
    if "json" in (ctype or "") or raw[:1] in (b"{", b"["):
        try:
            v = json.loads(raw.decode())
            return v if isinstance(v, dict) else {"items": v}
        except ValueError:
            return {}
    out = {}
    for k, v in urllib.parse.parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True):
        m = re.match(r"^(\w+)\[(\w+)\]$", k)
        if m:
            out.setdefault(m.group(1), {})[m.group(2)] = v
        else:
            out[k] = int(v) if re.fullmatch(r"-?\d+", v) and k in ("amount", "unit_amount", "quantity") else v
    return out


def make_server(port, state, host="127.0.0.1"):
    full = _full_mock(state)
    mock = full or Generic(state)

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _go(self, method):
            u = urllib.parse.urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            if u.path == "/_lp/health":
                code, out = 200, {"ok": True, "mock": "full" if full else "generic"}
            else:
                try:
                    code, out = mock.handle(method, u.path, dict(urllib.parse.parse_qsl(u.query)), self.headers, raw)
                except Exception as e:
                    code, out = 500, {"error": "mock error: %s" % e}
            if isinstance(out, dict) and "_stream" in out:
                b = ("".join("data: %s\n\n" % json.dumps(c) for c in out["_stream"]) + "data: [DONE]\n\n").encode()
                ctype = "text/event-stream"
            else:
                b, ctype = json.dumps(out).encode(), "application/json"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def do_PUT(self):
            self._go("PUT")

        def do_PATCH(self):
            self._go("PATCH")

        def do_DELETE(self):
            self._go("DELETE")

        def log_message(self, fmt, *a):
            sys.stderr.write("mock %s\n" % (fmt % a))

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    return srv


def serve_forever(port, state):
    srv = make_server(port, state)
    print("LogicPacks local mock on http://127.0.0.1:%d (state %s)" % (port, state), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
