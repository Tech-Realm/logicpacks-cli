"""Demo shop for LogicPacks tests: an orders screen, Stripe payments/refunds and an OpenAI order summary.

Stdlib only. Its own database is local sqlite (data/shop.db), seeded from demo/orders.json:
    python3 app.py seed      # reset the local DB to the demo data
    python3 app.py serve     # http://127.0.0.1:$PORT (default 8031)
Stripe and OpenAI are called at STRIPE_API_BASE / OPENAI_BASE_URL (defaults: the real APIs).
"""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("SHOP_DB") or os.path.join(HERE, "data", "shop.db")
STATUSES = ["pending", "paid", "shipped", "refunded"]
STRIPE_API_BASE = os.environ.get("STRIPE_API_BASE", "https://api.stripe.com").rstrip("/")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")


class App:
    """A tiny Flask-style router (so the shop needs no dependencies)."""

    def __init__(self):
        self.routes = []

    def route(self, pattern, methods=("GET",)):
        rx = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>[^/]+)", pattern) + "$")

        def deco(fn):
            self.routes.append((rx, tuple(methods), fn))
            return fn
        return deco

    def match(self, method, path):
        for rx, methods, fn in self.routes:
            m = rx.match(path)
            if m and method in methods:
                return fn, m.groupdict()
        return None, None


app = App()


# ------------------------------------------------------------------ database
def db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("create table if not exists orders(id text primary key, customer text, item text, amount int, "
              "status text, payment_intent text, updated int)")
    return c


def seed():
    with open(os.path.join(HERE, "demo", "orders.json")) as f:
        rows = json.load(f)["orders"]
    c = db()
    c.execute("delete from orders")
    for o in rows:
        c.execute("insert into orders values(?,?,?,?,?,?,?)", (o["id"], o["customer"], o["item"], o["amount"], o["status"],
                                                               o.get("payment_intent"), int(time.time())))
    c.commit()
    return len(rows)


def list_orders():
    return [dict(r) for r in db().execute("select * from orders order by id")]


def get_order(oid):
    r = db().execute("select * from orders where id=?", (oid,)).fetchone()
    return dict(r) if r else None


def set_status(oid, status):
    if status not in STATUSES:
        raise ValueError("status must be one of %s" % ", ".join(STATUSES))
    c = db()
    n = c.execute("update orders set status=?, updated=? where id=?", (status, int(time.time()), oid)).rowcount
    c.commit()
    return n == 1


# ------------------------------------------------------------------ providers
def stripe_call(method, path, params=None):
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    data = urllib.parse.urlencode(params or {}).encode() if method == "POST" else None
    req = urllib.request.Request(STRIPE_API_BASE + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def summarize_order(order):
    key = os.environ.get("OPENAI_API_KEY", "")
    body = json.dumps({"model": "gpt-4o-mini", "messages": [
        {"role": "system", "content": "Summarize this order for a support agent in one sentence."},
        {"role": "user", "content": json.dumps(order)}]}).encode()
    req = urllib.request.Request(OPENAI_BASE_URL + "/chat/completions", data=body, method="POST",
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())["choices"][0]["message"]["content"]


def verify_stripe_signature(payload, header, secret, tolerance=300):
    parts = dict(p.split("=", 1) for p in (header or "").split(",") if "=" in p)
    ts = parts.get("t", "0")
    want = hmac.new(secret.encode(), ("%s.%s" % (ts, payload.decode())).encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, parts.get("v1", "")) and abs(time.time() - int(ts)) < tolerance


# ------------------------------------------------------------------ routes
@app.route("/health")
def health(req):
    return 200, {"ok": True, "orders": len(list_orders())}


@app.route("/")
def orders_page(req):
    return 200, page("Orders", '<div id="orders" data-screen="orders">%s</div>' % orders_table(list_orders()))


@app.route("/orders/<oid>")
def order_page(req, oid):
    o = get_order(oid)
    if not o:
        return 404, page("Not found", "<p>No such order</p>")
    opts = "".join('<option%s>%s</option>' % (" selected" if s == o["status"] else "", s) for s in STATUSES)
    body = ('<h2 id="order-id">%s</h2><p>%s: %s, %d cents</p><p>Status: <b id="status">%s</b></p>'
            '<form method="post" action="/orders/%s/status"><select name="status" id="status-select">%s</select>'
            '<button id="save-status">Save</button></form>'
            '<form method="post" action="/orders/%s/refund"><button id="refund">Refund</button></form>'
            % (o["id"], o["customer"], o["item"], o["amount"], o["status"], o["id"], opts, o["id"]))
    return 200, page(o["id"], body)


@app.route("/orders/<oid>/status", methods=["POST"])
def order_status_form(req, oid):
    status = urllib.parse.parse_qs(req["body"].decode()).get("status", [""])[0]
    set_status(oid, status)
    return 303, "/orders/" + oid


@app.route("/orders/<oid>/refund", methods=["POST"])
def order_refund_form(req, oid):
    refund_order(req, oid)
    return 303, "/orders/" + oid


@app.route("/api/orders")
def api_orders(req):
    return 200, {"orders": list_orders()}


@app.route("/api/orders/<oid>")
def api_order(req, oid):
    o = get_order(oid)
    return (200, o) if o else (404, {"error": "no such order"})


@app.route("/api/orders/<oid>/status", methods=["POST"])
def update_order_status(req, oid):
    """Change an order's status (pending -> paid -> shipped; refunded comes from Stripe)."""
    status = (json.loads(req["body"] or b"{}") or {}).get("status")
    try:
        if not set_status(oid, status):
            return 404, {"error": "no such order"}
    except ValueError as e:
        return 400, {"error": str(e)}
    return 200, get_order(oid)


@app.route("/api/orders/<oid>/refund", methods=["POST"])
def refund_order(req, oid):
    o = get_order(oid)
    if not o or not o["payment_intent"]:
        return 404, {"error": "no paid order"}
    r = stripe_call("POST", "/v1/refunds", {"payment_intent": o["payment_intent"]})
    return 200, {"refund": r.get("id"), "status": r.get("status")}


@app.route("/api/orders/<oid>/summary", methods=["POST"])
def order_summary(req, oid):
    o = get_order(oid)
    if not o:
        return 404, {"error": "no such order"}
    return 200, {"summary": summarize_order(o)}


@app.route("/webhooks/stripe", methods=["POST"])
def stripe_webhook(req):
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    if not secret or not verify_stripe_signature(req["body"], req["headers"].get("Stripe-Signature"), secret):
        return 400, {"error": "bad signature"}
    ev = json.loads(req["body"])
    if ev["type"] == "charge.refunded":
        pi = ev["data"]["object"].get("payment_intent")
        c = db()
        c.execute("update orders set status='refunded', updated=? where payment_intent=?", (int(time.time()), pi))
        c.commit()
    return 200, {"received": True}


# ------------------------------------------------------------------ html
def orders_table(rows):
    tr = "".join('<tr data-id="%s"><td><a href="/orders/%s">%s</a></td><td>%s</td><td>%s</td><td class="status">%s</td></tr>'
                 % (o["id"], o["id"], o["id"], o["customer"], o["item"], o["status"]) for o in rows)
    return "<table><tr><th>Order</th><th>Customer</th><th>Item</th><th>Status</th></tr>%s</table>" % tr


def page(title, body):
    return ('<!doctype html><html><head><meta charset="utf-8"><title>%s</title></head><body><h1>Demo shop</h1>%s'
            '<script src="/static/orders-screen.js"></script></body></html>' % (title, body))


class Handler(BaseHTTPRequestHandler):
    def _do(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path.startswith("/static/"):
            p = os.path.join(HERE, "static", os.path.basename(u.path))
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    return self._send(200, f.read(), "application/javascript")
        n = int(self.headers.get("Content-Length") or 0)
        req = {"body": self.rfile.read(n) if n else b"", "headers": self.headers, "query": u.query}
        fn, kw = app.match(self.command, u.path)
        if not fn:
            return self._send(404, b'{"error":"not found"}', "application/json")
        try:
            code, out = fn(req, **kw)
        except urllib.error.HTTPError as e:
            code, out = 502, {"error": "upstream %s" % e.code}
        if code == 303:
            self.send_response(303)
            self.send_header("Location", out)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if isinstance(out, str):
            return self._send(code, out.encode(), "text/html; charset=utf-8")
        return self._send(code, json.dumps(out).encode(), "application/json")

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _do

    def log_message(self, *a):
        pass


def serve():
    port = int(os.environ.get("PORT") or 8031)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    sys.stderr.write("demo shop on http://127.0.0.1:%d\n" % port)
    srv.serve_forever()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "seed":
        print("seeded %d orders" % seed())
    else:
        if not os.path.exists(DB):
            seed()
        serve()
