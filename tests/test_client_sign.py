"""Signed registry requests: the bytes the server receives are the bytes the signature covers, for every method."""
import base64
import http.server
import json
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import client, ed25519  # noqa: E402


class Capture(http.server.BaseHTTPRequestHandler):
    seen = []

    def _any(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        Capture.seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        out = b"{}"
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any

    def log_message(self, *a):
        pass


class SignedRequests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.sk, cls.pk = ed25519.generate()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def check(self, method, body):
        Capture.seen.clear()
        reg = client.Registry("http://127.0.0.1:%d" % self.srv.server_port, timeout=10)
        reg.request(method, "/v1/spaces/a%2Fb", body, sign_with=("ahmed", self.sk))
        m, path, h, got = Capture.seen[-1]
        self.assertEqual(m, method)
        sig = base64.urlsafe_b64decode(h["x-lp-sig"] + "=" * (-len(h["x-lp-sig"]) % 4))
        self.assertTrue(ed25519.verify(self.pk, client.signing_payload(m, path, h["x-lp-time"], got), sig),
                        "%s: signature does not cover the received body %r" % (method, got))
        if body is not None:
            self.assertEqual(json.loads(got), body)

    def test_patch_sends_the_signed_body(self):
        self.check("PATCH", {"visibility": "unlisted"})

    def test_other_methods(self):
        self.check("POST", {"id": "x"})
        self.check("PUT", {"a": 1})
        self.check("DELETE", None)
        self.check("GET", None)


if __name__ == "__main__":
    unittest.main()
