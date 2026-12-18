"""lp access-keys against a fake registry: every call is a signed POST to /v1/web/access/keys/<act> with the registry's
body fields (name, services, limits{day_usd,total_usd,expires}, id), names resolve to ids, and a new secret is shown once to
a person but goes to a 0600 file for agents and pipes."""
import base64
import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import accesskeys, cli, client, ed25519  # noqa: E402
from lp.util import LpError  # noqa: E402

SECRET = "lpk_" + "z9" * 20


class FakeRegistry:
    def __init__(self, pub):
        self.calls, self.pub = [], pub
        self.keys = [{"id": "k_1", "name": "laptop", "services": ["models"], "limits": {"day_usd": 2.0, "expires": None},
                      "used": {"day_usd": 0.12}, "revoked": False},
                     {"id": "k_2", "name": "dup", "services": ["models"], "limits": {}, "used": {}, "revoked": False},
                     {"id": "k_3", "name": "dup", "services": ["gpu"], "limits": {}, "used": {}, "revoked": False}]
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                sig = self.headers.get("X-LP-Sig") or ""
                ok = bool(sig) and ed25519.verify(fake.pub, client.signing_payload("POST", self.path, self.headers.get("X-LP-Time"), raw),
                                                  base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)))
                body = json.loads(raw or b"{}")
                fake.calls.append({"path": self.path, "user": self.headers.get("X-LP-User"), "signed": ok, "body": body})
                if not ok:
                    return self._send(401, {"error": "bad signature"})
                act = self.path.rsplit("/", 1)[1]
                if act == "list":
                    return self._send(200, {"keys": fake.keys, "services": [{"id": "gpu", "name": "Heavy compute (GPU)", "ready": False,
                                                                             "why": "Comes with a heavy compute grant."}]})
                if act == "create":
                    return self._send(200, {"key": {"id": "k_9", "name": body["name"], "services": body["services"]}, "secret": SECRET})
                if act == "rotate":
                    return self._send(200, {"key": {"id": body["id"], "name": "laptop"}, "secret": SECRET})
                if act == "update":
                    return self._send(200, {"key": {"id": body["id"], "name": body.get("name") or "laptop"}})
                if act == "revoke":
                    return self._send(200, {"ok": True})
                self._send(404, {"error": "no route"})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_port


class AccessKeysTest(unittest.TestCase):
    def setUp(self):
        self.sk, pk = ed25519.generate()
        self.fake = FakeRegistry(pk)
        self.tmp = tempfile.mkdtemp(prefix="lpak-")
        self.old_env = {k: os.environ.get(k) for k in ("LP_REGISTRY", "LP_HOME", "LP_AGENT", "LP_NO_UPDATE_CHECK", "LP_NO_NOTICES")}
        os.environ.pop("LP_AGENT", None)
        os.environ.update(LP_REGISTRY=self.fake.url, LP_HOME=self.tmp, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1")
        self.old_identity = client.identity
        client.identity = lambda create=False: ("ahmed", self.sk, pk)

    def tearDown(self):
        client.identity = self.old_identity
        self.fake.srv.shutdown()
        for k, v in self.old_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lp(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def last(self):
        return self.fake.calls[-1]

    def test_ls_is_signed(self):
        rc, out, err = self.lp("access-keys", "ls")
        self.assertEqual(rc, 0, err)
        c = self.last()
        self.assertEqual((c["path"], c["user"], c["signed"], c["body"]), ("/v1/web/access/keys/list", "ahmed", True, {}))
        self.assertIn("laptop", out)
        self.assertIn("not on your account: Heavy compute (GPU)", out)

    def test_create_body_and_secret_to_file(self):
        t0 = time.time()
        rc, out, err = self.lp("access-keys", "create", "ci", "--services", "models,gpu", "--day-usd", "2.5", "--expires", "30d")
        self.assertEqual(rc, 0, err)
        b = self.last()["body"]
        self.assertEqual(self.last()["path"], "/v1/web/access/keys/create")
        self.assertEqual(b["name"], "ci")
        self.assertEqual(b["services"], ["models", "gpu"])
        self.assertEqual(b["limits"]["day_usd"], 2.5)
        self.assertTrue(t0 + 30 * 86400 - 5 <= b["limits"]["expires"] <= time.time() + 30 * 86400 + 5)
        self.assertEqual(set(b["limits"]), {"day_usd", "expires"})
        self.assertNotIn(SECRET, out + err)
        f = os.path.join(self.tmp, "access-keys", "access-ci.env")
        self.assertIn(f, out)
        with open(f) as fh:
            self.assertIn(SECRET, fh.read())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)

    def test_create_show_and_defaults(self):
        rc, out, _ = self.lp("access-keys", "create", "dev", "--show")
        self.assertEqual(self.last()["body"], {"name": "dev", "services": ["models"]})
        self.assertIn(SECRET, out)
        self.assertIn("shown once", out)
        rc, _, err = self.lp("access-keys", "create", "dev", "--services", "models,teleport")
        self.assertNotEqual(rc, 0)
        self.assertIn("services are", err)

    def test_rotate_revoke_update_by_name(self):
        rc, out, _ = self.lp("access-keys", "rotate", "laptop", "--json")
        self.assertEqual(self.last()["path"], "/v1/web/access/keys/rotate")
        self.assertEqual(self.last()["body"], {"id": "k_1"})
        self.assertNotIn(SECRET, out)
        self.assertIn("file", json.loads(out))
        self.lp("access-keys", "revoke", "k_2")
        self.assertEqual((self.last()["path"], self.last()["body"]), ("/v1/web/access/keys/revoke", {"id": "k_2"}))
        self.lp("access-keys", "update", "laptop", "--day-usd", "none", "--total-usd", "10", "--expires", "2030-01-31")
        self.assertEqual(self.last()["body"], {"id": "k_1", "limits": {"day_usd": None, "total_usd": 10.0, "expires": 1896048000}})
        rc, _, err = self.lp("access-keys", "revoke", "dup")
        self.assertNotEqual(rc, 0)
        self.assertIn("2 keys are named dup", err)
        rc, _, err = self.lp("access-keys", "revoke", "ghost")
        self.assertIn("no key ghost", err)

    def test_expiry_forms(self):
        self.assertEqual(accesskeys.parse_expires("12h", now=1000), 1000 + 12 * 3600)
        self.assertEqual(accesskeys.parse_expires("2027-01-31"), 1801353600)
        self.assertEqual(accesskeys.parse_expires("none"), "")
        with self.assertRaises(LpError):
            accesskeys.parse_expires("soon")

    def test_name_does_not_clash_with_lp_keys(self):
        p = cli.build_parser()
        sub = next(a for a in p._actions if a.__class__.__name__ == "_SubParsersAction")
        self.assertIn("keys", sub.choices)          # the vault overlay keeps `lp keys`
        self.assertIn("access-keys", sub.choices)


if __name__ == "__main__":
    unittest.main()
