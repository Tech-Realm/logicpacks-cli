"""Repo mock server (lp/mockserver.py, what `logicpacks add --clone` starts): a Stripe Checkout session's URL carries the
mock's real host:port and opens a local checkout page that completes the session and goes to success_url."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import mockserver  # noqa: E402

KEY = "lpmock_test"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


class StripeCheckout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.srv = mockserver.serve(0, os.path.join(cls.tmp, "state.json"))
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def post(self, path, form):
        req = urllib.request.Request(self.base + path, data=urllib.parse.urlencode(form).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + KEY,
                                              "Content-Type": "application/x-www-form-urlencoded"})
        return json.load(urllib.request.urlopen(req, timeout=10))

    def test_checkout_url_has_port_and_page_completes(self):
        cs = self.post("/stripe/v1/checkout/sessions", {"mode": "payment", "success_url": "http://localhost:3000/ok?s={CHECKOUT_SESSION_ID}",
                                                        "cancel_url": "http://localhost:3000/cancel"})
        self.assertEqual(cs["url"], "%s/mock-checkout/%s" % (self.base, cs["id"]))
        page = urllib.request.urlopen(cs["url"], timeout=10)
        self.assertEqual(page.status, 200)
        self.assertIn("text/html", page.headers["Content-Type"])
        self.assertIn("mock checkout", page.read().decode().lower())
        opener = urllib.request.build_opener(NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as c:
            opener.open(urllib.request.Request(cs["url"], data=b"", method="POST"), timeout=10)
        self.assertEqual(c.exception.code, 303)
        self.assertEqual(c.exception.headers["Location"], "http://localhost:3000/ok?s=" + cs["id"])
        got = json.load(urllib.request.urlopen(urllib.request.Request(
            self.base + "/stripe/v1/checkout/sessions/" + cs["id"], headers={"Authorization": "Bearer " + KEY}), timeout=10))
        self.assertEqual((got["status"], got["payment_status"]), ("complete", "paid"))

    def test_unknown_session_page_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as c:
            urllib.request.urlopen(self.base + "/mock-checkout/cs_nope", timeout=10)
        self.assertEqual(c.exception.code, 404)

    def test_base_url(self):
        self.assertEqual(mockserver._base({"Host": "127.0.0.1:4010"}, 4010), "http://127.0.0.1:4010")
        self.assertEqual(mockserver._base({"Host": "localhost:4011"}, 4011), "http://localhost:4011")
        # routed by keyd (lp run --mock): the Host is still the real API; the link must point at this mock
        self.assertEqual(mockserver._base({"Host": "api.stripe.com"}, 4010), "http://127.0.0.1:4010")
        self.assertEqual(mockserver._base({"Host": "evil.example/x<y"}, 4010), "http://127.0.0.1:4010")

    def test_routed_request_gets_local_url(self):
        req = urllib.request.Request(self.base + "/stripe/v1/checkout/sessions", data=b"mode=payment", method="POST",
                                     headers={"Authorization": "Bearer " + KEY, "Host": "api.stripe.com",
                                              "Content-Type": "application/x-www-form-urlencoded"})
        cs = json.load(urllib.request.urlopen(req, timeout=10))
        self.assertEqual(cs["url"], "%s/mock-checkout/%s" % (self.base, cs["id"]))


if __name__ == "__main__":
    unittest.main()
