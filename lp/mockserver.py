"""`logicpacks mock serve`: a LOCAL, STATEFUL mock of the APIs a repo needs, so it runs with no keys.

Routes: http://127.0.0.1:<port>/<service>/<provider path>   e.g. /stripe/v1/customers, /openai/v1/chat/completions
State lives in a JSON file (default ./.lp-mock/state.json): create an order, change its status, refresh, and it shows; it survives
restarts. Seeded with realistic demo data on first use. Any key that starts with lpmock_ is accepted (and only those).

Families:
  stripe   Stripe-style objects (form or JSON bodies): list/create/retrieve/update(POST)/delete, ids like cus_..., pi_...
  openai   OpenAI-compatible: chat/completions (+stream), completions, embeddings, models, responses, images
  anthropic messages
  email    send endpoints return a queued id; sent mails are kept and listable (/<svc>/_sent)
  generic  any other service: REST collections /<svc>/<collection>[/<id>] with GET/POST/PUT/PATCH/DELETE
"""
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler

from lp.fasthttp import FastHTTPServer as ThreadingHTTPServer

FAMILY = {"stripe": "stripe", "openai": "openai", "groq": "openai", "xai": "openai", "mistral": "openai", "deepseek": "openai",
          "openrouter": "openai", "together": "openai", "perplexity": "openai", "vercel-ai-gateway": "openai", "anthropic": "anthropic",
          "resend": "email", "sendgrid": "email", "postmark": "email", "mailgun": "email"}
FIRST = ["Ayesha", "Bilal", "Hamza", "Sara", "Omar", "Zainab", "Ali", "Mariam", "Usman", "Fatima", "James", "Lena", "Diego", "Mei"]
LAST = ["Khan", "Ahmed", "Malik", "Hussain", "Raza", "Iqbal", "Smith", "Garcia", "Chen", "Novak"]
PRODUCTS = [("Wireless earbuds", 4999), ("Desk lamp", 2599), ("Cotton t-shirt", 1499), ("Running shoes", 8999), ("Coffee beans 1kg", 1899),
            ("Backpack", 5499), ("Phone case", 999), ("Water bottle", 1299)]
STATUSES = {"orders": ["pending", "paid", "shipped", "delivered", "cancelled"], "payment_intents": ["requires_payment_method", "processing", "succeeded"],
            "tickets": ["open", "pending", "closed"], "tasks": ["todo", "doing", "done"], "invoices": ["draft", "open", "paid"]}


def _id(prefix, rng):
    return prefix + "".join(rng.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") for _ in range(14))


STRIPE_PREFIX = {"customers": "cus_", "products": "prod_", "prices": "price_", "payment_intents": "pi_", "charges": "ch_", "refunds": "re_",
                 "subscriptions": "sub_", "invoices": "in_", "payment_links": "plink_", "sessions": "cs_test_", "coupons": "co_",
                 "payment_methods": "pm_", "orders": "order_"}
STRIPE_OBJ = {"sessions": "checkout.session", "payment_intents": "payment_intent", "payment_links": "payment_link",
              "payment_methods": "payment_method"}


def demo_record(svc, coll, i, rng):
    now = int(time.time()) - rng.randint(0, 30 * 86400)
    name = "%s %s" % (rng.choice(FIRST), rng.choice(LAST))
    email = "%s.%s@example.com" % (name.split()[0].lower(), name.split()[1].lower())
    prod, price = rng.choice(PRODUCTS)
    c = coll.rstrip("s") if coll.endswith("s") else coll
    stripe = FAMILY.get(svc) == "stripe"
    rid = _id(STRIPE_PREFIX.get(coll, (c[:4] + "_") if stripe else ""), rng) if stripe else str(1000 + i)
    base = {"id": rid, "created": now} if stripe else {"id": rid, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
    if stripe:
        base.update(object=STRIPE_OBJ.get(coll, c), livemode=False, metadata={})
    if coll in ("customers", "users", "members", "contacts", "accounts", "profiles"):
        base.update(name=name, email=email, phone="+92 3%02d %07d" % (rng.randint(0, 49), rng.randint(0, 9999999)))
    elif coll in ("products", "items"):
        base.update(name=prod, active=True, description="Demo %s" % prod.lower())
        base.update({"price": price / 100.0} if not stripe else {})
    elif coll == "prices":
        base.update(unit_amount=price, currency="usd", active=True, product=_id("prod_", rng))
    elif coll in ("orders", "payment_intents", "charges", "invoices", "payments", "transactions"):
        amt = price * rng.randint(1, 3)
        st = rng.choice(STATUSES.get(coll, ["succeeded", "pending"]))
        base.update(amount=amt if stripe else amt / 100.0, currency="usd", status=st, customer=_id("cus_", rng) if stripe else name, email=email)
        if coll == "orders":
            base["items"] = [{"name": prod, "quantity": rng.randint(1, 3)}]
    elif coll in ("tickets", "tasks", "issues", "posts", "notes", "messages", "comments"):
        base.update(title="%s %d" % (c.capitalize(), i + 1), status=rng.choice(STATUSES.get(coll, ["open", "closed"])), author=name)
    else:
        base.update(name="%s %d" % (c.capitalize(), i + 1), status="active")
    return base


class State:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {}
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.data = json.load(f)
            except Exception:
                self.data = {}

    def save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)

    def coll(self, svc, coll):
        key = "%s/%s" % (svc, coll)
        if key not in self.data:
            rng = random.Random(hashlib.sha256(key.encode()).hexdigest())
            self.data[key] = [demo_record(svc, coll, i, rng) for i in range(6)]
            self.save()
        return self.data[key]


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
        m = re.match(r"^(\w+)\[(\w+)\]$", k)   # stripe style metadata[foo]=bar
        if m:
            out.setdefault(m.group(1), {})[m.group(2)] = v
        else:
            out[k] = int(v) if re.fullmatch(r"-?\d+", v) and k in ("amount", "unit_amount", "quantity") else v
    return out


def _words(rng, n):
    w = ["sure", "here", "is", "a", "mock", "answer", "from", "your", "local", "logicpacks", "mock", "server", "with", "demo", "data"]
    return " ".join(rng.choice(w) for _ in range(n))


class Mock:
    def __init__(self, state_path):
        self.st = State(state_path)

    def handle(self, method, path, query, headers, raw, port=None):
        parts = [p for p in path.split("/") if p]
        if not parts:
            return 200, {"ok": True, "service": "logicpacks local mock", "state": self.st.path,
                         "collections": sorted(self.st.data)}
        if parts[0] == "_state":
            return 200, self.st.data
        if parts[0] == "mock-checkout" and len(parts) == 2:   # the page a mock Stripe Checkout URL opens (no key: a browser)
            return self.checkout_page(method, parts[1])
        svc, rest = parts[0], parts[1:]
        key = (headers.get("Authorization") or "").replace("Bearer ", "").replace("Basic ", "").strip() or headers.get("x-api-key") or \
            headers.get("api-key") or headers.get("X-Postmark-Server-Token") or query.get("key") or ""
        if not str(key).startswith("lpmock_") and not os.environ.get("LP_MOCK_OPEN"):
            return 401, {"error": {"message": "local mock: use the pack's mock key (lpmock_...)", "type": "invalid_request_error"}}
        fam = FAMILY.get(svc, "generic")
        body = parse_body(raw, headers.get("Content-Type"))
        rng = random.Random(time.time())
        with self.st.lock:
            if fam == "openai":
                return self.openai(rest, body, rng)
            if fam == "anthropic" and rest[-1:] == ["messages"]:
                return 200, {"id": _id("msg_", rng), "type": "message", "role": "assistant", "model": body.get("model") or "mock",
                             "content": [{"type": "text", "text": "[mock] " + _words(rng, 10)}], "stop_reason": "end_turn",
                             "usage": {"input_tokens": 12, "output_tokens": 10}}
            if fam == "email" and method == "POST" and rest[-1:] != ["_sent"]:
                mail = {"id": _id("email_", rng), "to": body.get("to") or body.get("personalizations"), "subject": body.get("subject"),
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "status": "queued (mock: nothing was sent)"}
                self.st.coll(svc, "_sent").append(mail)
                self.st.save()
                return 200, mail
            if fam == "email" and rest[-1:] == ["_sent"]:
                return 200, {"data": self.st.coll(svc, "_sent")}
            return self.rest(svc, fam, method, rest, body, query, rng, base=_base(headers, port))

    def openai(self, rest, body, rng):
        p = "/".join(rest)
        now = int(time.time())
        if "models/" in p:
            mid = p.split("models/", 1)[1].split("/")[0]
            return 200, {"id": mid, "object": "model", "created": now, "owned_by": "mock", "data": {"id": mid, "endpoints": []}}
        if p.endswith("models"):
            return 200, {"object": "list", "data": [{"id": m, "object": "model", "created": now, "owned_by": "mock"} for m in ("mock-small", "mock-large")]}
        if p.endswith("embeddings"):
            inp = body.get("input") or [""]
            inp = inp if isinstance(inp, list) else [inp]
            return 200, {"object": "list", "data": [{"object": "embedding", "index": i, "embedding": [round(rng.uniform(-1, 1), 5) for _ in range(16)]} for i in range(len(inp))],
                         "model": body.get("model") or "mock", "usage": {"prompt_tokens": 8, "total_tokens": 8}}
        if p.endswith("images/generations"):
            return 200, {"created": now, "data": [{"url": "https://placehold.co/512x512?text=mock"}]}
        if p.endswith("responses"):
            t = "[mock] " + _words(rng, 8)
            return 200, {"id": _id("resp_", rng), "object": "response", "status": "completed", "model": body.get("model") or "mock",
                         "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": t}]}], "output_text": t}
        msg = {"role": "assistant", "content": "[mock] " + _words(rng, 12)}
        if (body.get("response_format") or {}).get("type") in ("json_object", "json_schema"):
            msg["content"] = json.dumps({"mock": True, "text": _words(rng, 5)})
        if body.get("tools"):
            fn = (body["tools"][0].get("function") or {}).get("name", "tool")
            msg = {"role": "assistant", "content": None, "tool_calls": [{"id": _id("call_", rng), "type": "function", "function": {"name": fn, "arguments": "{}"}}]}
        out = {"id": _id("chatcmpl-", rng), "object": "chat.completion", "created": now, "model": body.get("model") or "mock",
               "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
               "usage": {"prompt_tokens": 12, "completion_tokens": 12, "total_tokens": 24}}
        if body.get("stream"):
            chunks = [{"id": out["id"], "object": "chat.completion.chunk", "created": now, "model": out["model"],
                       "choices": [{"index": 0, "delta": {"role": "assistant", "content": msg.get("content") or ""}, "finish_reason": None}]},
                      {"id": out["id"], "object": "chat.completion.chunk", "created": now, "model": out["model"],
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
            return 200, {"_stream": chunks}
        return 200, out

    def checkout_page(self, method, sid):
        with self.st.lock:
            rec = next((x for x in self.st.data.get("stripe/sessions", []) if str(x.get("id")) == sid), None)
            if rec is None:
                return 404, {"_html": "<p>No such mock checkout session</p>"}
            if method == "POST":
                rec.update(status="complete", payment_status="paid")
                self.st.save()
                to = rec.get("success_url")
                return 303, {"_redirect": to.replace("{CHECKOUT_SESSION_ID}", sid) if to else "/mock-checkout/" + sid}
        cancel = rec.get("cancel_url")
        esc = lambda v: str(v).replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")
        amt = rec.get("amount_total")
        return 200, {"_html": "<!doctype html><meta charset=utf-8><title>Mock checkout</title><h1>LogicPacks mock checkout</h1>"
                              "<p>Session %s: %s. Nothing is charged; this is a local mock.</p>"
                              "<form method=post><button>Pay (mock)</button></form>%s" % (
                                  esc(sid), esc("%s %s" % (amt, rec.get("currency") or "") if amt is not None else rec.get("status")),
                                  '<p><a href="%s">Cancel</a></p>' % esc(cancel) if cancel else "")}

    def rest(self, svc, fam, method, rest, body, query, rng, base="http://127.0.0.1"):
        segs = [s for s in rest if s not in ("v1", "v2", "v3", "api")]
        if fam == "stripe" and segs[:1] == ["checkout"]:
            segs = segs[1:]
        if not segs:
            return 200, {"object": "list", "data": [], "collections": sorted(k.split("/", 1)[1] for k in self.st.data if k.startswith(svc + "/"))}
        coll = segs[0]
        items = self.st.coll(svc, coll)
        stripe = fam == "stripe"
        if len(segs) == 1:
            if method == "GET":
                lim = int(query.get("limit") or 100)
                data = items
                for k, v in query.items():   # simple filters: ?status=paid&email=...
                    if k not in ("limit", "starting_after", "key", "page", "offset"):
                        data = [x for x in data if str(x.get(k)) == v]
                data = data[:lim]
                return 200, ({"object": "list", "url": "/v1/" + coll, "has_more": False, "data": data} if stripe else {"data": data, "total": len(data)})
            if method == "POST":
                rec = demo_record(svc, coll, len(items), rng)
                rec.update({k: v for k, v in body.items() if k not in ("id",)})
                if coll == "sessions" and stripe:
                    rec.setdefault("url", "%s/mock-checkout/%s" % (base, rec["id"]))
                    rec.update(status="open", payment_status="unpaid")
                items.append(rec)
                self.st.save()
                return 200 if stripe else 201, rec
            return 405, {"error": "method not allowed"}
        rid = segs[1]
        rec = next((x for x in items if str(x.get("id")) == rid), None)
        if rec is None:
            return 404, ({"error": {"type": "invalid_request_error", "message": "No such %s: '%s'" % (coll.rstrip("s"), rid)}} if stripe else {"error": "not found"})
        if len(segs) > 2 and stripe and method == "POST":   # actions: /payment_intents/<id>/confirm|cancel|capture
            act = segs[2]
            rec["status"] = {"confirm": "succeeded", "capture": "succeeded", "cancel": "canceled", "void": "void", "pay": "paid",
                             "finalize": "open"}.get(act, rec.get("status"))
            self.st.save()
            return 200, rec
        if method == "GET":
            return 200, rec
        if method in ("POST", "PUT", "PATCH"):
            if method == "PUT":
                keep = {k: rec[k] for k in ("id", "object", "created", "created_at") if k in rec}
                rec.clear()
                rec.update(keep)
            rec.update({k: v for k, v in body.items() if k != "id"})
            rec["updated_at" if not stripe else "updated"] = int(time.time()) if stripe else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self.st.save()
            return 200, rec
        if method == "DELETE":
            items.remove(rec)
            self.st.save()
            return 200, ({"id": rid, "object": rec.get("object"), "deleted": True} if stripe else {"deleted": rid})
        return 405, {"error": "method not allowed"}


def _base(headers, port=None):
    """http://host:port of this mock, for links it returns (a checkout URL) that a browser on this machine must open. The
    request's Host is used only when it names this machine (localhost, 127.0.0.1, [::1]) with a port; a call routed here by
    keyd (lp run --mock) still says Host: api.stripe.com, so then it is 127.0.0.1:<the port this mock listens on>."""
    host = (headers.get("Host") or "").strip()
    if re.fullmatch(r"(localhost|127\.0\.0\.1|\[::1\]):\d{1,5}", host):
        return "http://" + host
    return "http://127.0.0.1" + (":%d" % port if port else "")


def make_handler(mock):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _go(self, method):
            u = urllib.parse.urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                code, out = mock.handle(method, u.path, dict(urllib.parse.parse_qsl(u.query)), self.headers, raw,
                                       port=self.server.server_address[1])
            except Exception as e:
                code, out = 500, {"error": "mock error: %s" % e}
            if isinstance(out, dict) and "_redirect" in out:
                self.send_response(code)
                self.send_header("Location", out["_redirect"])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if isinstance(out, dict) and "_html" in out:
                b, ctype = out["_html"].encode(), "text/html; charset=utf-8"
            elif isinstance(out, dict) and "_stream" in out:
                b = ("".join("data: %s\n\n" % json.dumps(c) for c in out["_stream"]) + "data: [DONE]\n\n").encode()
                ctype = "text/event-stream"
            else:
                b, ctype = json.dumps(out).encode(), "application/json"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.end_headers()
            self.wfile.write(b)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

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
    return H


def serve(port=4010, state=".lp-mock/state.json", host="127.0.0.1"):
    srv = ThreadingHTTPServer((host, port), make_handler(Mock(state)))
    srv.daemon_threads = True
    return srv


def cmd_mock(a):
    srv = serve(a.port, a.state)
    print("LogicPacks local mock on http://127.0.0.1:%d (state %s). Ctrl-C to stop." % (a.port, os.path.abspath(a.state)), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
