"""`lp login --handle` on a computer that "sign out on every device" ended (r3-keys-logout-all-signing-key-survives).

Before: the registry took the same key again and lp printed 'Signed in as @...'. The registry now answers POST /v1/users with 409 kind
signed_out and a code to approve in the browser; lp shows that sentence as it is (no 'registry POST ...: 409' around it), never
'Signed in', exits non-zero and keeps no handle. A tiny fake registry on this machine: nothing leaves it."""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import User  # noqa: E402

SAID = ("This computer was signed out on every device, so it was not signed in again. If this is your own computer, type code 1234-5678 "
        "at https://logicpacks.io/access/confirm/ while signed in as @lpqa_so, or run on a computer that is still signed in: "
        "lp device approve 1234-5678. Only approve it if you just ran lp login here yourself.")


class Fake(BaseHTTPRequestHandler):
    seen = []

    def _send(self, code, d):
        b = json.dumps(d).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        Fake.seen.append(("POST", self.path))
        if self.path == "/v1/users":
            return self._send(409, {"error": SAID, "kind": "signed_out", "code": "1234-5678"})
        self._send(404, {"error": "no route"})

    def do_GET(self):
        Fake.seen.append(("GET", self.path))
        self._send(404, {"error": "no route"})

    def log_message(self, *a):
        pass


class LoginSignedOut(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lp-login-so-")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        Fake.seen = []
        self.u = User("so", "http://127.0.0.1:%d" % self.srv.server_address[1], self.base)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.base, ignore_errors=True)

    def test_signed_out_computer_is_not_signed_in(self):
        p = self.u.lp("login", "--handle", "lpqa_so", check=False)
        out = p.stdout + p.stderr
        self.assertNotEqual(p.returncode, 0, out)
        self.assertNotIn("Signed in", out)
        self.assertIn(SAID, out)                                  # the registry's sentence, as it is
        self.assertNotIn("registry POST /v1/users", out)
        self.assertNotIn("409", out)
        self.assertEqual(Fake.seen, [("POST", "/v1/users")])     # nothing else was asked or synced
        try:
            with open(os.path.join(self.u.home, "config.json")) as f:
                cfg = json.load(f)
        except FileNotFoundError:
            cfg = {}
        self.assertNotEqual(cfg.get("handle"), "lpqa_so")       # no handle kept


if __name__ == "__main__":
    unittest.main()
