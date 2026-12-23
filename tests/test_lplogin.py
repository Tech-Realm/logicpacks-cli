"""lp login (device code) and the hosted frontend path of lp deploy, against stand-in registry and deploy servers."""
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

SECRET = "lpk_" + "a" * 16 + "_" + "S" * 43
SEEN = {"polls": 0, "auth": [], "sites": []}


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        SEEN["auth"].append(self.headers.get("Authorization"))
        if self.path == "/v1/web/access/device/start":
            return self.reply(200, {"device_code": "lpdc_x", "user_code": "BCDF-GHJK", "interval": 0, "expires_in": 30,
                                    "verify_url": "https://logicpacks.io/access/device/?code=BCDF-GHJK", "client": json.loads(raw)["client"]})
        if self.path == "/v1/web/access/device/poll":
            SEEN["polls"] += 1
            if SEEN["polls"] < 2:
                return self.reply(200, {"status": "pending"})
            return self.reply(200, {"status": "approved", "handle": "ayesha", "secret": SECRET,
                                    "key": {"id": "a" * 16, "name": "lp login: box (linux)", "services": ["compute"], "hint": "lpk_...SSSS"}})
        if self.path.startswith("/v1/apps/shop/site"):
            files = sorted(m.name for m in tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz"))
            SEEN["sites"].append((self.path, files))
            return self.reply(200, {"url": "https://shop-ayesha.apps.example", "release": 1, "files": len(files), "bytes": 10})
        if self.path.startswith("/v1/apps/shop/site/rollback"):
            return self.reply(200, {"ok": True, "release": 1, "url": "https://shop-ayesha.apps.example"})
        self.reply(404, {"error": "no"})

    def do_GET(self):
        SEEN["auth"].append(self.headers.get("Authorization"))
        if self.path == "/v1/me":
            return self.reply(200, {"handle": "ayesha", "tier": "free", "credits": 30, "apps": ["shop"]})
        self.reply(404, {"error": "no"})


class LoginDeploy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        cls.home = tempfile.mkdtemp()
        cls.env = {k: os.environ.get(k) for k in ("LP_HOME", "LP_MASTER_BACKEND", "LP_ACCESS_API", "LPD_API", "LPD_TOKEN", "LOGICPACKS_API_KEY", "LP_MACHINE")}
        for k in ("LPD_TOKEN", "LOGICPACKS_API_KEY", "LP_MACHINE"):
            os.environ.pop(k, None)
        os.environ.update(LP_HOME=cls.home, LP_MASTER_BACKEND="file", LP_ACCESS_API=url, LPD_API=url)
        import importlib
        from lp import lplogin, deploy
        cls.L, cls.D = importlib.reload(lplogin), importlib.reload(deploy)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.home, ignore_errors=True)
        for k, v in cls.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_login_then_deploy_site_with_the_key(self):
        import argparse
        out = io.StringIO()
        sys.stdout, old = out, sys.stdout
        try:
            self.L.login(argparse.Namespace(handle=None, registry=None, no_browser=True, start=False, finish=False, json=False, force=False))
        finally:
            sys.stdout = old
        txt = out.getvalue()
        self.assertIn("BCDF-GHJK", txt)
        self.assertIn("Signed in as @ayesha", txt)
        self.assertNotIn(SECRET, txt)                                  # never printed
        self.assertEqual(self.L.stored_key(), SECRET)
        from lp import util
        self.assertEqual(util.config()["login"]["handle"], "ayesha")
        self.assertEqual(self.D.lpd_token(), SECRET)                   # lp deploy uses it
        acc = self.L.account()
        self.assertEqual((acc["source"], acc["handle"], acc["tier"]), ("lp login", "ayesha", "free"))
        # hosted frontend: the build output goes up as a tarball, with the key
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "assets"))
        for rel in ("index.html", "assets/app-1a2b3c4d.js", ".env", ".DS_Store"):
            open(os.path.join(d, rel), "w").write("x")
        r = self.D.deploy_site({"dir": d, "kind": "static", "build": None, "out": "."}, "shop", "feature/x", None)
        self.assertEqual(r["url"], "https://shop-ayesha.apps.example")
        path, files = SEEN["sites"][-1]
        self.assertEqual(path, "/v1/apps/shop/site?branch=feature/x&spa=1")
        self.assertEqual(files, ["assets/app-1a2b3c4d.js", "index.html"])
        self.assertEqual(SEEN["auth"][-1], "Bearer " + SECRET)
        shutil.rmtree(d)
        # logout forgets it
        sys.stdout = io.StringIO()
        try:
            self.L.logout(argparse.Namespace())
        finally:
            sys.stdout = old
        self.assertIsNone(self.L.stored_key())
        with self.assertRaises(Exception) as e:
            self.D.lpd_token()
        self.assertIn("lp login", str(e.exception))

    def test_machine_needs_nothing(self):
        import argparse
        os.environ.update(LP_MACHINE="m1", LPD_TOKEN="lpd_x", LP_HANDLE="omar")
        out = io.StringIO()
        sys.stdout, old = out, sys.stdout
        try:
            self.L.login(argparse.Namespace(handle=None, registry=None, no_browser=True, start=False, finish=False, json=False, force=False))
        finally:
            sys.stdout = old
            for k in ("LP_MACHINE", "LPD_TOKEN", "LP_HANDLE"):
                os.environ.pop(k, None)
        self.assertIn("already signed in as @omar", out.getvalue())

    def test_no_full_sign_in_lands_in_a_workspace(self):
        import argparse
        import contextlib
        from unittest import mock
        ns = lambda **k: argparse.Namespace(**dict({"provider": None, "code": None, "email": None, "handle": None, "accept_terms": True}, **k))
        for who, link in (("omar", False), ("guest-ab12", True)):
            with mock.patch.dict(os.environ, LP_MACHINE="m1", LPD_TOKEN="lpd_x", LP_HANDLE=who), mock.patch.object(self.D, "store_secret") as store, \
                    mock.patch.object(self.D, "lpd", return_value={"url": "https://logicpacks.io/m/connect?x"}) as lpd:
                for k in ({"code": "ABCD-EFGH"}, {"email": "a@example.com"}):
                    with self.assertRaises(Exception) as e:
                        self.D.login_logicpacks(ns(**k))
                    self.assertEqual(e.exception.code, 2)
                lpd.assert_not_called()
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.D.login_logicpacks(ns())
                self.assertEqual("https://logicpacks.io/m in the browser" in out.getvalue(), link)
                lpd.assert_not_called()
                store.assert_not_called()
                err = io.StringIO()
                with mock.patch.object(self.L, "start", side_effect=KeyboardInterrupt), contextlib.redirect_stderr(err), self.assertRaises(KeyboardInterrupt):
                    self.L.login(argparse.Namespace(handle=None, registry=None, no_browser=True, start=False, finish=False, json=False, force=True))
                self.assertIn("Everyone with a shell here", err.getvalue())


if __name__ == "__main__":
    unittest.main()
