"""Local stateful mocks: Stripe state machines and persistence, signed webhooks, OpenAI/email/generic, auth, logs, keyd guards."""
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp.mock import manage, server  # noqa: E402
from lp.mock.stripe_mock import decode_form  # noqa: E402

FIX = os.path.join(ROOT, "tests", "fixtures", "orders-app")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Hook:
    """The app's webhook endpoint: records requests and checks the Stripe signature like the app does."""

    def __init__(self):
        self.got = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.got.append((self.headers.get("Stripe-Signature"), self.rfile.read(n)))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d/webhooks/stripe" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def verify(secret, header, payload):
    parts = dict(p.split("=", 1) for p in header.split(","))
    want = hmac.new(secret.encode(), ("%s.%s" % (parts["t"], payload.decode())).encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, parts["v1"])


class Mocks(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-mock-")
        self.root = os.path.join(self.d, "shop")
        shutil.copytree(FIX, self.root, ignore=shutil.ignore_patterns("data", "__pycache__"))
        self.hook = Hook()
        self.start()

    def start(self):
        cfg = manage.load_cfg(self.root)
        cfg["webhooks"] = [self.hook.url]
        manage.save_cfg(self.root, cfg)
        self.cfg = cfg
        self.ms = server.MockServer(self.root, cfg, 0)
        threading.Thread(target=self.ms.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.ms.httpd.shutdown()
        self.ms.httpd.server_close()

    def tearDown(self):
        self.stop()
        self.hook.srv.shutdown()
        shutil.rmtree(self.d, ignore_errors=True)

    def call(self, method, path, data=None, key=None, ctype="application/x-www-form-urlencoded", host=None):
        key = self.cfg["keys"]["stripe"] if key is None else key
        h = {"Authorization": "Bearer " + key, "Content-Type": ctype}
        if host:
            h["X-LogicPacks-Mock-Host"] = host
        body = data.encode() if isinstance(data, str) else data
        req = urllib.request.Request(self.ms.base_url + path, data=body if body is not None else (b"" if method == "POST" else None),
                                     method=method, headers=h)
        try:
            r = OPENER.open(req, timeout=10)
            raw, code, hd = r.read(), r.status, r.headers
        except urllib.error.HTTPError as e:
            raw, code, hd = e.read(), e.code, e.headers
        self.assertEqual(hd.get("X-LogicPacks-Mock"), "1", "every mock response says it is a mock")
        try:
            return code, json.loads(raw or b"{}")
        except ValueError:
            return code, raw

    def test_form_decoding(self):
        q = decode_form(b"amount=5&metadata[order]=o1&items[0][price]=p1&items[1][price]=p2&expand[]=a&expand[]=b")
        self.assertEqual(q, {"amount": "5", "metadata": {"order": "o1"}, "items": [{"price": "p1"}, {"price": "p2"}], "expand": ["a", "b"]})

    def test_payment_intent_state_machine_persists_across_restart(self):
        c, pi = self.call("POST", "/stripe/v1/payment_intents", "amount=2500&currency=usd&metadata[order]=ord_1002")
        self.assertEqual((c, pi["status"]), (200, "requires_payment_method"))
        c, e = self.call("POST", "/stripe/v1/payment_intents/%s/confirm" % pi["id"])
        self.assertEqual(c, 400, "no payment method yet")
        c, d = self.call("POST", "/stripe/v1/payment_intents/%s/confirm" % pi["id"], "payment_method=pm_card_chargeDeclined")
        self.assertEqual((c, d["error"]["code"]), (402, "card_declined"))
        c, ok = self.call("POST", "/stripe/v1/payment_intents/%s/confirm" % pi["id"], "payment_method=pm_card_visa")
        self.assertEqual(ok["status"], "succeeded")
        self.assertTrue(ok["latest_charge"].startswith("ch_"))
        self.stop()          # lp down
        self.start()         # lp up: same sqlite
        c, again = self.call("GET", "/stripe/v1/payment_intents/" + pi["id"])
        self.assertEqual((again["status"], again["metadata"]["order"]), ("succeeded", "ord_1002"))
        c, lst = self.call("GET", "/stripe/v1/charges?payment_intent=" + pi["id"])
        self.assertEqual(len(lst["data"]), 1)
        self.ms.reset()
        c, gone = self.call("GET", "/stripe/v1/payment_intents/" + pi["id"])
        self.assertEqual(c, 404, "reset restores the seed")
        c, seeded = self.call("GET", "/stripe/v1/payment_intents/pi_demo_1001")
        self.assertEqual(seeded["status"], "succeeded")

    def test_refund_sends_signed_charge_refunded_and_settles_on_tick(self):
        c, r = self.call("POST", "/stripe/v1/refunds", "payment_intent=pi_demo_1001")
        self.assertEqual((c, r["status"]), (200, "pending"))
        t0 = time.time()
        while time.time() - t0 < 5 and not any(b'"charge.refunded"' in b for _, b in self.hook.got):
            time.sleep(0.05)
        sig, payload = next((s, b) for s, b in self.hook.got if b'"charge.refunded"' in b)
        self.assertTrue(verify(self.cfg["webhook_secret"], sig, payload))
        self.assertFalse(verify("whsec_wrong", sig, payload))
        ev = json.loads(payload)
        self.assertEqual(ev["data"]["object"]["payment_intent"], "pi_demo_1001")
        self.assertTrue(ev["data"]["object"]["refunded"])
        c, again = self.call("POST", "/stripe/v1/refunds", "payment_intent=pi_demo_1001")
        self.assertEqual((c, again["error"]["code"]), (400, "charge_already_refunded"))
        self.assertEqual(self.ms.tick(), 1)
        c, r2 = self.call("GET", "/stripe/v1/refunds/" + r["id"])
        self.assertEqual(r2["status"], "succeeded")
        evs = [e["type"] for e in self.ms.store.events("stripe")]
        self.assertIn("refund.updated", evs)

    def test_checkout_subscription_customers(self):
        c, cus = self.call("POST", "/stripe/v1/customers", "email=a@example.com&name=A")
        c, prod = self.call("POST", "/stripe/v1/products", "name=Pro")
        c, price = self.call("POST", "/stripe/v1/prices", "unit_amount=900&currency=usd&recurring[interval]=month&product=" + prod["id"])
        c, sub = self.call("POST", "/stripe/v1/subscriptions", "customer=%s&items[0][price]=%s" % (cus["id"], price["id"]))
        self.assertEqual(sub["status"], "active")
        c, inv = self.call("GET", "/stripe/v1/invoices?customer=" + cus["id"])
        self.assertEqual(inv["data"][0]["amount_paid"], 900)
        c, cs = self.call("POST", "/stripe/v1/checkout/sessions", "mode=payment&line_items[0][price]=%s&line_items[0][quantity]=2"
                                                                  "&success_url=http://127.0.0.1:1/ok" % price["id"])
        self.assertEqual((cs["amount_total"], cs["status"]), (1800, "open"))
        self.assertTrue(cs["url"].startswith(self.ms.base_url + "/_lp/checkout/"))
        self.ms.providers["stripe"].complete_checkout(cs["id"])
        c, cs2 = self.call("GET", "/stripe/v1/checkout/sessions/" + cs["id"])
        self.assertEqual((cs2["status"], cs2["payment_status"]), ("complete", "paid"))
        c, d = self.call("DELETE", "/stripe/v1/subscriptions/" + sub["id"])
        self.assertEqual(d["status"], "canceled")
        c, e = self.call("GET", "/stripe/v1/events?type=checkout.session.completed")
        self.assertEqual(len(e["data"]), 1)

    def test_real_keys_refused_and_never_logged(self):
        real = "sk_live_" + "R" * 30
        c, e = self.call("GET", "/stripe/v1/customers", key=real)
        self.assertEqual(c, 401)
        self.assertNotIn(real, json.dumps(e))
        c, e = self.call("POST", "/openai/v1/chat/completions", json.dumps({"messages": []}), key="sk-proj-" + "Q" * 40, ctype="application/json")
        self.assertEqual(c, 401)
        self.call("POST", "/stripe/v1/refunds", "payment_intent=pi_demo_1003&metadata[note]=secretnote")
        logs = open(os.path.join(self.root, ".logicpacks", ".mock", "mock.log")).read() + json.dumps(self.ms.store.logs(200))
        for bad in (real, "R" * 30, "Q" * 40, self.cfg["keys"]["stripe"], "secretnote", "pi_demo_1003"):
            self.assertNotIn(bad, logs)
        self.assertIn("/v1/refunds", logs)

    def test_host_routing_like_keyd(self):
        c, pi = self.call("GET", "/v1/payment_intents/pi_demo_1001", host="api.stripe.com")
        self.assertEqual(pi["id"], "pi_demo_1001")
        c, m = self.call("GET", "/v1/models", key=self.cfg["keys"]["openai"], host="api.openai.com")
        self.assertTrue(m["data"])

    def test_openai_chat_tools_stream_embeddings_images_files(self):
        k = self.cfg["keys"]["openai"]
        j = "application/json"
        c, r = self.call("POST", "/openai/v1/chat/completions", json.dumps({"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "summarize ord_1001"}], "store": True}), k, j)
        self.assertIn("ord_1001", r["choices"][0]["message"]["content"])
        c, again = self.call("GET", "/openai/v1/chat/completions/" + r["id"], key=k)
        self.assertEqual(again["id"], r["id"])
        tools = [{"type": "function", "function": {"name": "set_status", "parameters": {"type": "object", "properties": {
            "order": {"type": "string"}, "status": {"type": "string", "enum": ["shipped", "paid"]}}, "required": ["order", "status"]}}}]
        c, t = self.call("POST", "/openai/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": "ship it"}], "tools": tools}), k, j)
        tc = t["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual((tc["function"]["name"], json.loads(tc["function"]["arguments"])["status"]), ("set_status", "shipped"))
        c, s = self.call("POST", "/openai/v1/chat/completions", json.dumps({"messages": [{"role": "user", "content": "hi"}], "stream": True}), k, j)
        self.assertTrue(s.startswith(b"data: ") and s.rstrip().endswith(b"data: [DONE]"))
        c, e = self.call("POST", "/openai/v1/embeddings", json.dumps({"input": ["a", "b"], "dimensions": 64}), k, j)
        self.assertEqual((len(e["data"]), len(e["data"][0]["embedding"])), (2, 64))
        c, e2 = self.call("POST", "/openai/v1/embeddings", json.dumps({"input": "a", "dimensions": 64}), k, j)
        self.assertEqual(e2["data"][0]["embedding"], e["data"][0]["embedding"], "deterministic")
        c, im = self.call("POST", "/openai/v1/images/generations", json.dumps({"prompt": "lamp"}), k, j)
        import base64
        self.assertTrue(base64.b64decode(im["data"][0]["b64_json"]).startswith(b"\x89PNG"))
        c, rs = self.call("POST", "/openai/v1/responses", json.dumps({"input": "hello"}), k, j)
        c, rs2 = self.call("POST", "/openai/v1/responses", json.dumps({"input": "again", "previous_response_id": rs["id"]}), k, j)
        self.assertEqual(rs2["previous_response_id"], rs["id"])
        bnd = "XyZ"
        mp = ("--%s\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\nassistants\r\n--%s\r\nContent-Disposition: form-data; "
              "name=\"file\"; filename=\"a.txt\"\r\nContent-Type: text/plain\r\n\r\nhello file\r\n--%s--\r\n" % (bnd, bnd, bnd)).encode()
        c, f = self.call("POST", "/openai/v1/files", mp, k, "multipart/form-data; boundary=" + bnd)
        self.assertEqual((f["filename"], f["bytes"]), ("a.txt", 10))
        c, content = self.call("GET", "/openai/v1/files/%s/content" % f["id"], key=k)
        self.assertEqual(content, b"hello file")

    def test_email_outbox_and_generic_crud(self):
        c, m = self.call("POST", "/resend/emails", json.dumps({"from": "shop@example.com", "to": ["a@example.com"], "subject": "Shipped",
                                                               "text": "ord_1001 shipped"}), key=self.cfg["keys"]["resend"], ctype="application/json")
        self.assertTrue(m["id"])
        page = OPENER.open(self.ms.base_url + "/_lp/mail").read().decode()
        self.assertIn("Shipped", page)
        with open(os.path.join(self.root, ".logicpacks", "mocks.yaml"), "w") as f:
            f.write("hosts: [api.shipping.example]\nresources:\n  - name: shipments\n    path: /v2/shipments\n    seed: demo/orders.json\n")
        self.ms.providers["generic"].load(self.root)
        self.ms.providers["generic"].seed()
        c, lst = self.call("GET", "/generic/v2/shipments?status=paid")
        self.assertEqual([o["id"] for o in lst["data"]], ["ord_1001"])
        c, o = self.call("PATCH", "/v2/shipments/ord_1001", json.dumps({"status": "shipped"}), ctype="application/json", host="api.shipping.example")
        self.assertEqual(o["status"], "shipped")
        c, o2 = self.call("GET", "/generic/v2/shipments/ord_1001")
        self.assertEqual(o2["status"], "shipped")
        c, _ = self.call("DELETE", "/generic/v2/shipments/ord_1001")
        self.assertEqual(self.call("GET", "/generic/v2/shipments/ord_1001")[0], 404)


class KeydGuards(unittest.TestCase):
    """keyd: mocked hosts go to the mock, a mock key never reaches a real host, a real key never reaches the mock."""

    class St:
        def __init__(self, meta=None):
            self.meta = meta or {}
            self.remote = {}
            self.values = {"STRIPE_SECRET_KEY": "sk_live_" + "V" * 30}
            self.sessions = {}

        def reload(self):
            pass

        def by_placeholder(self, ph):
            for n, m in self.meta.items():
                if m["placeholder"] == ph:
                    return ("own", n, m)
            return None

        def own_values(self):
            return []

        def check_rate(self, *a):
            return True

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-kg-")
        os.environ["LP_HOME"] = os.path.join(self.d, "home")
        self.root = os.path.join(self.d, "shop")
        shutil.copytree(FIX, self.root, ignore=shutil.ignore_patterns("data", "__pycache__"))
        self.cfg = manage.load_cfg(self.root)
        self.ms = server.MockServer(self.root, self.cfg, 0)
        threading.Thread(target=self.ms.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.ms.httpd.shutdown()
        self.ms.httpd.server_close()
        os.environ.pop("LP_HOME", None)
        shutil.rmtree(self.d, ignore_errors=True)

    def test_routes_and_guards(self):
        from lp import keyd
        ph = "lp_sealed_" + "a1" * 10
        st = self.St({"STRIPE_SECRET_KEY": {"placeholder": ph, "hosts": ["api.stripe.com"], "packs": []}})
        sess = {"keys": [], "mock": {"api.stripe.com": self.ms.port}, "mock_guard": ["api.stripe.com"]}
        st.sessions["s"] = sess
        auth = [("Authorization", "Bearer " + self.cfg["keys"]["stripe"]), ("Host", "api.stripe.com")]
        s, r, h, b = keyd.handle_request(st, sess, "GET", "https", "api.stripe.com", 443, "/v1/payment_intents/pi_demo_1001", auth, b"")
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(b)["status"], "succeeded")
        self.assertIn(("X-LogicPacks-Mock", "1"), [(k, v) for k, v in h])
        # a real key (placeholder) towards a mocked host is refused, never swapped
        s, r, h, b = keyd.handle_request(st, sess, "GET", "https", "api.stripe.com", 443, "/v1/customers",
                                         [("Authorization", "Bearer " + ph)], b"")
        self.assertEqual((s, dict(h).get("X-LogicPacks-Rule")), (403, "real-key-to-mock"))
        self.assertNotIn(b"V" * 30, b)
        # ... and towards the mock's port directly
        s, r, h, b = keyd.handle_request(st, {"keys": []}, "GET", "http", "127.0.0.1", self.ms.port, "/stripe/v1/customers",
                                         [("Authorization", "Bearer " + ph)], b"")
        self.assertEqual(s, 403)
        # a mock key towards the real host (no mock route in this session) is refused before any connection
        s, r, h, b = keyd.handle_request(st, {"keys": []}, "POST", "https", "api.stripe.com", 443, "/v1/refunds",
                                         [("Authorization", "Bearer " + self.cfg["keys"]["stripe"])], b"payment_intent=pi_1")
        self.assertEqual((s, dict(h).get("X-LogicPacks-Rule")), (403, "mock-key-real-host"))
        self.assertIn(b"mock-key-real-host", b)
        s, r, h, b = keyd.handle_request(st, {"keys": []}, "POST", "https", "api.openai.com", 443, "/v1/chat/completions",
                                         [("Content-Type", "application/json")], ("{\"k\": \"%s\"}" % self.cfg["keys"]["openai"]).encode())
        self.assertEqual(s, 403)


if __name__ == "__main__":
    unittest.main()
