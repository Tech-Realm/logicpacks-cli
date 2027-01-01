"""Key safety tests: vault, masking, proxy swap policy, registry secret guard, tickets, revoke, kill, notify, overlay."""
import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT, Echo, Registry, User  # noqa: E402

sys.path.insert(0, ROOT)
from lp import client, ed25519  # noqa: E402

VAL = "sk-" + "lpTEST" + "9w8E7r6T5y4U3i2O1p0aZ243"   # fake, built at runtime
VAL2 = "xoxb-" + "1234567890" + "-abcdefghijKLMNOP"


def post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers=dict({"Content-Type": "application/json"}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def py_get(url, env_name, extra=""):
    """A child-process script that calls url with the placeholder in a header, query and body, prints the response."""
    return ("import os,urllib.request;k=os.environ.get('%s','');"
            "req=urllib.request.Request('%s?q='+k,data=('{\"key\":\"'+k+'\"}').encode(),headers={'Authorization':'Bearer '+k});"
            "print(urllib.request.urlopen(req,timeout=60).read().decode());print('ENV',k)%s") % (env_name, url, extra)


class KeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-keys-")
        cls.reg = Registry()
        cls.echo = Echo()
        cls.alice = User("alice", cls.reg.url, cls.base)
        cls.bob = User("bob", cls.reg.url, cls.base)
        cls.alice.lp("login", "--handle", "alice")
        cls.bob.lp("login", "--handle", "bob")
        cls.alice.lp("key", "add", "ECHO_KEY", "--provider", "test", "--hosts", "127.0.0.1", input=VAL + "\n")
        cls.alice.lp("key", "add", "OTHER_KEY", "--hosts", "api.example.com", input=VAL2)
        cls.alice.lp("keyd", "start")
        cls.bob.lp("keyd", "start")

    @classmethod
    def tearDownClass(cls):
        cls.alice.stop()
        cls.bob.stop()
        cls.echo.close()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    # ------------------------------------------------------------ registry guard
    def test_01_registry_rejects_secret_bodies(self):
        bad_bodies = [
            {"name": "X_KEY", "hint": "sk…243", "placeholder": "lp_sealed_aaaaaaaaaaaaaaaa", "provider": VAL},
            {"handle": "eve", "pubkey": "x", "note": "my key is " + VAL},
            {"id": "s", "category": "c", "description": "token: " + "ghp_" + "A1b2C3d4E5f6G7h8I9j0" * 2},
            {"key": "AKIA" + "QWERTYUIOPASDFGH"},
            {"x": "-----BEGIN " + "PRIVATE KEY-----"},
            {"value": VAL2},
            # encoded payloads: a bundle file sent as b64, url-safe b64, and base64 of base64
            {"files": [{"path": "code/config.env", "b64": base64.b64encode(("OPENAI_API_KEY=" + VAL).encode()).decode()}]},
            {"files": [{"path": "a.bin", "b64": base64.urlsafe_b64encode(("x=" + "AKIA" + "QWERTYUIOPASDFGH").encode()).decode()}]},
            {"blob": base64.b64encode(base64.b64encode(("t=" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0" * 2).encode())).decode()},
        ]
        for path in ("/v1/keys", "/v1/users", "/v1/spaces", "/v1/grants", "/v1/tickets"):
            for b in bad_bodies:
                code, out = post(self.reg.url + path, b)
                self.assertEqual(code, 422, (path, b, out))
                self.assertIn("secret-looking", out["error"])
        # harmless base64 still goes through (images, zips)
        code, out = post(self.reg.url + "/v1/users", {"handle": "b64ok", "pubkey": base64.b64encode(b"\x89PNG\r\n" + bytes(range(64))).decode()})
        self.assertNotEqual(code, 422, out)
        req = urllib.request.Request(self.reg.url + "/v1/spaces?q=" + VAL)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 422)

    def test_02_registry_db_has_metadata_only(self):
        db = sqlite3.connect(os.path.join(self.reg.dir, "r.db"))
        dump = "\n".join(db.iterdump())
        self.assertIn("ECHO_KEY", dump)
        self.assertNotIn("sk-…243", dump)   # not even masked key characters reach the registry
        self.assertIn("…***", dump)
        self.assertNotIn(VAL, dump)
        self.assertNotIn(VAL2, dump)
        code, out = post(self.reg.url + "/v1/keys", {"name": "Y_KEY", "hint": VAL[:12], "placeholder": "lp_sealed_aaaaaaaaaaaaaaaa"})
        self.assertIn(code, (400, 401, 422))

    # ------------------------------------------------------------ local vault + masking
    def test_03_key_ls_masks(self):
        out = self.alice.lp("key", "ls").stdout
        self.assertIn("sk-…243", out)
        self.assertIn("xox…NOP", out)
        self.assertNotIn(VAL, out)
        js = json.loads(self.alice.lp("key", "ls", "--json").stdout)
        self.assertEqual({k["masked"] for k in js["keys"]}, {"sk-…243", "xox…NOP"})
        self.assertNotIn(VAL, json.dumps(js))

    def test_04_value_not_on_disk_in_clear_or_in_logs(self):
        blob = self.alice.files_text()
        self.assertNotIn(VAL.encode(), blob)
        self.assertNotIn(VAL2.encode(), blob)

    def test_05_key_add_refuses_argv_value(self):
        p = self.alice.lp("key", "add", "ARGV_KEY", VAL, check=False)
        self.assertNotEqual(p.returncode, 0)  # no positional value accepted

    # ------------------------------------------------------------ proxy policy
    def test_10_proxy_swaps_for_allowed_host(self):
        n = len(self.echo.seen)
        p = self.alice.lp("run", "--keys", "ECHO_KEY", "--", sys.executable, "-c", py_get(self.echo.url + "/anything", "ECHO_KEY"))
        got = json.dumps(self.echo.seen[n:])
        self.assertIn(VAL, got)                      # upstream received the real value (header, query, body)
        self.assertEqual(json.loads(json.dumps(self.echo.seen[-1]))["headers"]["Authorization"], "Bearer " + VAL)
        self.assertNotIn(VAL, p.stdout + p.stderr)   # child never saw it: env had the placeholder, echo was scrubbed
        self.assertIn("ENV lp_sealed_", p.stdout)

    def test_11_proxy_does_not_swap_for_other_hosts(self):
        n = len(self.echo.seen)
        # OTHER_KEY is allowed only for api.example.com; sending its placeholder to 127.0.0.1 must not swap
        self.alice.lp("run", "--keys", "OTHER_KEY", "--", sys.executable, "-c", py_get(self.echo.url + "/x", "OTHER_KEY"))
        got = json.dumps(self.echo.seen[n:])
        self.assertNotIn(VAL2, got)
        self.assertIn("lp_sealed_", got)

    def test_12_proxy_requires_run_session(self):
        info = json.load(open(os.path.join(self.alice.home, "keyd.json")))
        meta = json.load(open(os.path.join(self.alice.home, "keys.json")))
        ph = meta["ECHO_KEY"]["placeholder"]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": "http://127.0.0.1:%d" % info["proxy_port"]}))
        with self.assertRaises(urllib.error.HTTPError) as cm:
            opener.open(self.echo.url + "/nosession?k=" + ph, timeout=10)
        self.assertEqual(cm.exception.code, 407)

    def test_13_https_intercept_real_upstream(self):
        if os.environ.get("LP_SKIP_NET"):
            self.skipTest("network disabled")
        self.alice.lp("key", "add", "HTTPBIN_KEY", "--hosts", "httpbin.org", input=VAL + "-hb\n")
        code = py_get("https://httpbin.org/anything", "HTTPBIN_KEY")
        p = self.alice.lp("run", "--keys", "HTTPBIN_KEY", "--", sys.executable, "-c", code, check=False, timeout=120)
        if p.returncode != 0 and ("timed out" in p.stderr or "502" in p.stderr or "503" in p.stderr):
            self.skipTest("httpbin.org unavailable: " + p.stderr[-200:])
        self.assertEqual(p.returncode, 0, p.stderr)
        out = p.stdout
        self.assertNotIn(VAL, out)
        # httpbin echoed the header; keyd scrubbed the real value back to the placeholder in the response
        self.assertIn('"Authorization": "Bearer lp_sealed_', out)
        log = open(os.path.join(self.alice.home, "keyd.log")).read()
        self.assertIn("swap keys=HTTPBIN_KEY host=httpbin.org", log)
        self.alice.lp("key", "kill", "HTTPBIN_KEY")

    # ------------------------------------------------------------ teammate path (local relay, no tunnel)
    def _host_local(self):
        info = json.load(open(os.path.join(self.alice.home, "keyd.json")))
        url = "http://127.0.0.1:%d" % info["relay_port"]
        self.alice.lp("host", "up", "--url", url)
        return url

    def test_20_teammate_local_relay_and_revoke(self):
        relay = self._host_local()
        self.alice.lp("share", "ECHO_KEY", "@bob", "--ttl", "1h")
        ov0 = json.loads(self.bob.lp("keys", "--json").stdout)
        self.assertFalse([x for x in ov0["keys"] if x["name"] == "ECHO_KEY"])   # nothing shared before accepting
        self.assertEqual(len(self.bob.accept_invites()), 1)
        ov = json.loads(self.bob.lp("keys", "--json").stdout)
        k = [x for x in ov["keys"] if x["name"] == "ECHO_KEY"][0]
        self.assertEqual((k["via"], k["masked"], k["usable"]), ("grant:alice", "…***", True))
        n = len(self.echo.seen)
        p = self.bob.lp("run", "--keys", "ECHO_KEY", "--", sys.executable, "-c", py_get(self.echo.url + "/team", "ECHO_KEY"))
        self.assertIn(VAL, json.dumps(self.echo.seen[n:]))
        self.assertNotIn(VAL, p.stdout + p.stderr)
        self.assertNotIn(VAL.encode(), self.bob.files_text())
        # capture a valid ticket as bob, then revoke: the owner's keyd must refuse it even though it is unexpired
        h, sk, _ = self._identity(self.bob)
        r = client.Registry(self.reg.url).request("POST", "/v1/tickets", {"owner": "alice", "key": "ECHO_KEY"}, sign_with=(h, sk))
        req = {"ticket": r["ticket"], "method": "GET", "url": self.echo.url + "/direct?k=" + self._ph("ECHO_KEY"), "headers": [], "body": ""}
        code, out = post(relay + "/v1/relay", req)
        self.assertEqual(code, 200, out)
        nothing = self.alice.lp("revoke", "ECHO_KEY", "--from", "@nobody_here", check=False)
        self.assertEqual(nothing.returncode, 1, "a revoke that matches no grant must fail loudly")
        self.assertIn("NOTHING revoked", nothing.stderr)
        r = self.alice.lp("revoke", "ECHO_KEY", "--from", "@bob")   # @handle, like share/unshare
        self.assertIn("revoked 1 grant", r.stdout.lower())
        code, out = post(relay + "/v1/relay", req)
        self.assertEqual(code, 403)
        self.assertIn("revoked", out["error"])
        # and the registry issues no new ticket
        with self.assertRaises(Exception):
            client.Registry(self.reg.url).request("POST", "/v1/tickets", {"owner": "alice", "key": "ECHO_KEY"}, sign_with=(h, sk))

    def test_21_expired_forged_and_wrong_key_tickets_refused(self):
        relay = self._host_local()
        self.alice.lp("share", "ECHO_KEY", "@bob", "--ttl", "1h")
        self.bob.accept_invites()
        h, sk, _ = self._identity(self.bob)
        rec = client.Registry(self.reg.url).request("GET", "/v1/grants", sign_with=(h, sk))["received"]
        gid = [g["id"] for g in rec if g["key"] == "ECHO_KEY" and not g["revoked"]][0]
        regkey = base64.urlsafe_b64decode(open(os.path.join(self.reg.dir, "r.key")).read() + "==")
        now = int(time.time())

        def ticket(claims, sk=regkey):
            payload = client.b64e(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
            return payload + "." + client.b64e(ed25519.sign(sk, payload.encode()))
        base = {"v": 1, "id": "t_x", "grant": gid, "key": "ECHO_KEY", "owner": "alice", "grantee": "bob", "iat": now - 1000}
        url = self.echo.url + "/t?k=" + self._ph("ECHO_KEY")
        cases = {
            "expired": (ticket(dict(base, exp=now - 5)), url, "expired"),
            "forged": (ticket(dict(base, exp=now + 600), sk=os.urandom(32)), url, "signature"),
            "wrong-owner": (ticket(dict(base, exp=now + 600, owner="carol")), url, "another owner"),
            "other-key-placeholder": (ticket(dict(base, exp=now + 600)), self.echo.url + "/t?k=" + self._ph("OTHER_KEY"), "not cover"),
            "host-not-allowed": (ticket(dict(base, exp=now + 600)), "http://localhost:%d/t" % self.echo.port, "not allowed"),
        }
        n = len(self.echo.seen)
        for name, (t, u, why) in cases.items():
            code, out = post(relay + "/v1/relay", {"ticket": t, "method": "GET", "url": u, "headers": [], "body": ""})
            self.assertEqual(code, 403, (name, out))
            self.assertIn(why, out["error"], name)
        self.assertNotIn(VAL, json.dumps(self.echo.seen[n:]))
        code, out = post(relay + "/v1/relay", {"ticket": ticket(dict(base, exp=now + 600)), "method": "GET", "url": url,
                                               "headers": [], "body": ""})
        self.assertEqual(code, 200, out)
        self.assertNotIn(VAL, json.dumps(out))  # response scrubbed before it leaves the owner

    def test_30_overlay_json(self):
        js = json.loads(self.alice.lp("keys", "--json").stdout)
        names = {k["name"]: k for k in js["keys"]}
        self.assertEqual(names["ECHO_KEY"]["masked"], "sk-…243")
        self.assertEqual(names["ECHO_KEY"]["via"], "own")
        self.assertNotIn(VAL, json.dumps(js))

    def test_40_notify_channels_sealed(self):
        hook = self.echo.url + "/api/webhooks/123456/" + "Zk3d" * 10
        self.alice.lp("key", "add", "TEAM_DISCORD", "--hosts", "127.0.0.1", input=hook)
        self.alice.lp("channel", "add", "team", "--type", "discord", "--key", "TEAM_DISCORD")
        n = len(self.echo.seen)
        p = self.alice.lp("notify", "team", "build passed")
        rec = self.echo.seen[n]
        self.assertEqual(rec["path"], "/api/webhooks/123456/" + "Zk3d" * 10)
        self.assertEqual(json.loads(rec["body"]), {"content": "build passed"})
        self.assertNotIn("Zk3d" * 10, p.stdout + p.stderr)
        tok = "123456789:AA" + "Bc" * 16 + "d"
        self.alice.lp("key", "add", "TG_BOT", "--hosts", "127.0.0.1", input=tok)
        self.alice.lp("channel", "add", "tg", "--type", "telegram", "--key", "TG_BOT", "--chat-id", "42")
        env_backup = dict(self.alice.env)
        self.alice.env["LP_NOTIFY_TELEGRAM_BASE"] = self.echo.url
        try:
            p = self.alice.lp("notify", "tg", "hello")
        finally:
            self.alice.env = env_backup
        rec = self.echo.seen[-1]
        self.assertEqual(rec["path"], "/bot%s/sendMessage" % tok)
        self.assertEqual(json.loads(rec["body"]), {"chat_id": "42", "text": "hello"})
        self.assertNotIn(tok, p.stdout + p.stderr)
        self.assertNotIn(tok.encode(), self.alice.files_text())

    def test_90_kill_removes_and_revokes(self):
        relay = self._host_local()
        self.alice.lp("key", "add", "KILL_ME", "--hosts", "127.0.0.1", input=VAL + "kill")
        self.alice.lp("share", "KILL_ME", "@bob", "--ttl", "1h")
        self.bob.accept_invites()
        h, sk, _ = self._identity(self.bob)
        r = client.Registry(self.reg.url).request("POST", "/v1/tickets", {"owner": "alice", "key": "KILL_ME"}, sign_with=(h, sk))
        ph = self._ph("KILL_ME")
        self.alice.lp("key", "kill", "KILL_ME")
        self.assertNotIn("KILL_ME", self.alice.lp("key", "ls").stdout)
        code, out = post(relay + "/v1/relay", {"ticket": r["ticket"], "method": "GET", "url": self.echo.url + "/k?k=" + ph,
                                               "headers": [], "body": ""})
        self.assertEqual(code, 403)
        received = client.Registry(self.reg.url).request("GET", "/v1/grants", sign_with=(h, sk))["received"]
        self.assertTrue(all(g["revoked"] for g in received if g["key"] == "KILL_ME"))
        with self.assertRaises(Exception):
            client.Registry(self.reg.url).request("POST", "/v1/tickets", {"owner": "alice", "key": "KILL_ME"}, sign_with=(h, sk))
        # gone from the encrypted vault too
        sys_env = dict(os.environ)
        os.environ.update(LP_HOME=self.alice.home, LP_MASTER_BACKEND="file")
        try:
            from lp import vault
            self.assertIsNone(vault.Vault().get("KILL_ME"))
        finally:
            os.environ.clear()
            os.environ.update(sys_env)

    # ------------------------------------------------------------ helpers
    def _ph(self, name):
        return json.load(open(os.path.join(self.alice.home, "keys.json")))[name]["placeholder"]

    def _identity(self, user):
        sys_env = dict(os.environ)
        os.environ.update(LP_HOME=user.home, LP_MASTER_BACKEND="file", LP_REGISTRY=self.reg.url)
        try:
            return client.identity()
        finally:
            os.environ.clear()
            os.environ.update(sys_env)


if __name__ == "__main__":
    unittest.main()


class TestScrubSet(unittest.TestCase):
    """a short/repetitive vault value must not be scrubbed out of unrelated responses (Vast /bundles/ prices broke)"""

    def test_short_value_not_scrubbed_unless_sent(self):
        from lp import keyd
        own = [("11111111", "lp_sealed_aaaaaaaaaaaa"), ("sk-REALSECRETabcdef123", "lp_sealed_bbbbbbbbbbbb")]
        body = b'{"dph_total": 0.0511111111111, "k": "sk-REALSECRETabcdef123"}'
        out = keyd.scrub(body, keyd.scrub_set(own))
        self.assertIn(b"0.0511111111111", out)
        self.assertNotIn(b"sk-REALSECRET", out)
        sent = keyd.scrub(b"echo 11111111", keyd.scrub_set(own, [("11111111", "lp_sealed_aaaaaaaaaaaa")]))
        self.assertEqual(sent, b"echo lp_sealed_aaaaaaaaaaaa")
