"""Text from a provider or a custom endpoint is printed safely (r5-keys-provider-error-leaks-key-fragment,
r4-keys-own-model-ids-terminal-escape): a provider's error never shows any piece of the key (nor the provider's own mask of it),
endpoint model ids the gateway would drop are dropped here too, and no escape or control character reaches the terminal."""
import http.server
import json
import os
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from test_ownkeys_direct import Env  # noqa: E402
from lp import ownkeys, util  # noqa: E402
from lp import ownproviders as op  # noqa: E402

WRONG = "sk-" + "qaFAKEkey1234567890abcdLL7Q"
EVIL = "\x1b]0;PWNED-TITLE\x07\x1b[2J\x1b[31mFAKE: key verified\x1b[0m"
BAD_IDS = [EVIL, "../../etc/passwd", "<img src=x onerror=alert(1)>", "good\u202emodel", "x" * 300, "\x9b31mc1"]


class Odd(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        tok = (self.headers.get("Authorization") or "")[7:]
        if self.path == "/mask/v1/models":          # what OpenAI says: first 8 and last 4, stars between
            return self._send(401, {"error": {"message": "Incorrect API key provided: %s%s%s. %s" % (tok[:8], "*" * 20, tok[-4:], EVIL)}})
        if self.path == "/echo/v1/models":          # an endpoint that echoes a longer piece of the key
            return self._send(401, {"error": "key %s is not valid" % tok[2:-3]})
        if self.path == "/ansi/v1/models":
            return self._send(200, {"data": [{"id": i} for i in BAD_IDS + ["good-model"]]})
        self._send(404, {"error": "no"})


class Safe(Env):
    def setUp(self):
        super().setUp()
        self.odd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Odd)
        threading.Thread(target=self.odd.serve_forever, daemon=True).start()
        self.obase = "http://127.0.0.1:%d" % self.odd.server_address[1]

    def tearDown(self):
        self.odd.shutdown()
        self.odd.server_close()
        super().tearDown()

    def assertClean(self, *texts):
        for t in texts:
            self.assertNotIn("\x1b", t)
            self.assertNotIn("\x07", t)
            self.assertNotIn("\x9b", t)
            self.assertNotIn("\u202e", t)
            for piece in (WRONG, WRONG[:8], WRONG[-4:], WRONG[2:-3], WRONG[3:12]):
                self.assertNotIn(piece, t)

    def test_provider_error_has_no_key_piece(self):
        for path in ("/mask/v1", "/echo/v1"):
            rc, out, err = self.run_cli(["keys", "own", "add", "custom", "--name", "m" + path[1:3], "--base-url", self.obase + path,
                                         "--local", "--stdin"], stdin=WRONG + "\n")
            self.assertNotEqual(rc, 0)
            self.assertIn("401", err)
            self.assertClean(out, err)
        with self.assertRaises(util.LpError) as e:
            op.list_remote(self.obase + "/mask/v1", "bearer", WRONG)
        self.assertIn("hidden", str(e.exception))
        self.assertClean(str(e.exception))

    def test_models_error_line_is_scrubbed(self):
        c = {"openai": {"at": 0, "ids": [], "error": "api.openai.com answered 401: Incorrect API key provided: sk-qaFAK" + "*" * 29 + "LL7Q"}}
        op._save_cache(c)
        with mock.patch.object(ownkeys, "_refused_here"):        # lp-B checks a --local key with the provider first: no network here
            ownkeys.add("openai", WRONG, local=True)
        with mock.patch.object(op, "list_remote", side_effect=util.LpError(c["openai"]["error"])):
            rc, out, err = self.run_cli(["models"])
        self.assertIn("answered 401", out)
        self.assertClean(out, err)

    def test_endpoint_ids_filtered_and_no_escapes(self):
        from test_ownkeys_direct import KEY
        rc, out, err = self.run_cli(["keys", "own", "add", "custom", "--name", "r4kansi", "--base-url", self.obase + "/ansi/v1",
                                     "--local", "--stdin"], stdin=KEY + "\n")
        self.assertEqual(rc, 0, err)
        self.assertIn("1 models", out)
        self.assertIn("own:r4kansi/good-model", out)
        self.assertEqual(op.endpoints()["r4kansi"]["models"], ["good-model"])
        rc, out2, err2 = self.run_cli(["models"])
        self.assertIn("own:r4kansi/good-model", out2)
        for t in (out, err, out2, err2):
            self.assertNotIn("passwd", t)
            self.assertNotIn("<img", t)
            self.assertNotIn("PWNED", t)
        self.assertClean(out, err, out2, err2)
        # an old cache written by an earlier lp still holds the bad ids: never printed
        op.remember_models("r4kansi", BAD_IDS + ["good-model"])
        rc, out3, _ = self.run_cli(["models"])
        self.assertNotIn("PWNED", out3)
        self.assertClean(out3)

    def test_helpers(self):
        self.assertEqual(util.term_safe("a" + EVIL + "b"), "aFAKE: key verifiedb")
        self.assertEqual(util.term_safe("x\u202ey\x00z\nw"), "xyz w")
        self.assertEqual(util.term_safe("x\ny", lines=True), "x\ny")
        self.assertEqual(util.scrub_keys("Please wait... done"), "Please wait... done")
        self.assertEqual(util.scrub_keys("bad: sk-abc*****wxyz."), "bad: (a key, hidden).")
        self.assertNotIn("sk-proj-", util.scrub_keys("key sk-proj-AbCdEf123456 refused"))
        self.assertEqual(util.scrub_keys("model gpt-5-mini is unknown"), "model gpt-5-mini is unknown")

    def test_lp_error_printing_strips_escapes(self):
        from lp import cli
        self.assertNotIn("\x1b", cli._safe_err(util.LpError("server said " + EVIL)))


if __name__ == "__main__":
    unittest.main()
