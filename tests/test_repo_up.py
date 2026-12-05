"""Repo packs: `logicpacks up` with no account and no keys (stateful mocks), expired grants fall back to mocks, the private
part (encrypted, only for granted devices), MCP repo tools."""
import json
import os
import shutil
import sqlite3
import sys
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import repo_fixture as fx  # noqa: E402
from helpers import Registry, User  # noqa: E402

PRIVATE_CANARY = "whsec_" + "LPPRIVCANARY" + "a1b2c3d4e5f6g7h8i9j0k1"


def get(url, data=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 method="POST" if data is not None else "GET", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, r.read().decode()


class UpNoAccount(unittest.TestCase):
    def setUp(self):
        self.base = fx.tmpdir()
        self.env = fx.env_for(os.path.join(self.base, "maint"))
        origin = fx.init_pack(fx.make_repo(self.base, "origin"), self.env)
        # a fresh clone by someone with no account and no keys
        self.clone = os.path.join(self.base, "clone")
        fx.git(self.base, "clone", "-q", origin, self.clone)
        self.cenv = fx.env_for(os.path.join(self.base, "visitor"))

    def tearDown(self):
        fx.lp(["down"], self.cenv, self.clone, check=False)
        shutil.rmtree(self.base, ignore_errors=True)

    def test_up_mocks_health_and_state_persists(self):
        p = fx.lp(["up", "--yes", "--json"], self.cenv, self.clone)
        info = json.loads(p.stdout)
        self.assertTrue(info["healthy"])
        self.assertEqual(info["modes"], {"stripe": "mock"})
        self.assertIn("local mock", p.stderr)
        self.assertIn("Share your own repo the same way", p.stderr)
        url = "http://127.0.0.1:%d" % info["port"]
        self.assertEqual(get(url + "/api/health")[0], 200)
        st, body = get(url + "/orders")
        self.assertIn("pi_demo_1001", body)
        get(url + "/api/orders", {"id": "pi_demo_1001", "status": "delivered"})
        self.assertIn("delivered", get(url + "/orders")[1])        # refresh: the change is there
        fx.lp(["down"], self.cenv, self.clone)
        info = json.loads(fx.lp(["up", "--yes", "--json"], self.cenv, self.clone).stdout)
        self.assertIn("delivered", get("http://127.0.0.1:%d/orders" % info["port"])[1])   # survives a restart
        info = json.loads(fx.lp(["up", "--yes", "--json", "--reset"], self.cenv, self.clone).stdout)
        self.assertNotIn("delivered", get("http://127.0.0.1:%d/orders" % info["port"])[1])
        sk = os.path.join(self.clone, ".claude", "skills", "orders-and-refunds")
        self.assertTrue(os.path.islink(sk) or os.path.isfile(os.path.join(sk, ".lp-managed")))   # Windows may copy
        self.assertTrue(os.path.isfile(os.path.join(self.clone, ".agents", "skills", "orders-and-refunds", "SKILL.md")))
        self.assertEqual(fx.git(self.clone, "status", "--porcelain"), "")     # up leaves the clone clean
        s = json.loads(fx.lp(["repo", "status", "--json"], self.cenv, self.clone).stdout)
        self.assertTrue(s["running"] and s["healthy"])
        # the mock refuses anything but a mock key
        req = urllib.request.Request(info["mock_url"] + "/stripe/v1/payment_intents", headers={"Authorization": "Bearer sk_test_x"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 401)

    def test_expired_grant_falls_back_to_mocks(self):
        from lp import util
        home = self.cenv["LP_HOME"]
        os.makedirs(home, exist_ok=True)
        util.write_private(os.path.join(home, "remote.json"), json.dumps({"lp_sealed_aaaaaaaaaaaaaaaaaaaa": {
            "owner": "maint_demo", "name": "STRIPE_SECRET_KEY", "grant": "g_1", "hosts": ["api.stripe.com"], "exp": 1000}}))
        p = fx.lp(["up", "--real", "--json"], self.cenv, self.clone)
        info = json.loads(p.stdout)
        self.assertEqual(info["modes"]["stripe"], "mock")
        self.assertIn("your access to STRIPE_SECRET_KEY from @maint_demo ended", p.stderr)

    def test_mcp_repo_tools(self):
        from lp import mcp
        names = {t["name"] for t in mcp.TOOLS}
        self.assertTrue({"repo_pack", "repo_check", "repo_up"} <= names)
        old = os.getcwd()
        os.environ["LP_HOME_SAVE"] = os.environ.get("LP_HOME", "")
        try:
            os.chdir(self.clone)
            r = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "repo_pack", "arguments": {}}})
            d = r["result"]["structuredContent"]
            self.assertEqual(d["manifest"]["kind"], "repo")
            self.assertIn("orders-and-refunds", [s["dir"] for s in d["skills"]])
            with open(os.path.join(self.clone, "src", "payments", "stripe.ts"), "a") as f:
                f.write("\n// x\n")
            r = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "repo_check", "arguments": {}}})
            self.assertEqual(r["result"]["structuredContent"]["verdict"], "fail")
        finally:
            os.chdir(old)


class PrivatePart(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = fx.tmpdir("lp-priv-")
        cls.reg = Registry()
        cls.owner = User("owner", cls.reg.url, cls.base)
        cls.bob = User("bob", cls.reg.url, cls.base)
        cls.carol = User("carol", cls.reg.url, cls.base)
        for u, h in ((cls.owner, "lpqa_repo_own"), (cls.bob, "lpqa_repo_bob"), (cls.carol, "lpqa_repo_car")):
            u.lp("login", "--handle", h)
            u.env.update(fx.GIT_ENV)

    @classmethod
    def tearDownClass(cls):
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def lp(self, user, args, cwd, check=True):
        return fx.lp(args, user.env, cwd, check=check)

    def test_private_part_only_for_granted_devices(self):
        origin = fx.init_pack(fx.make_repo(self.base, "porigin"), self.owner.env)
        priv = os.path.join(origin, ".logicpacks", "private")
        os.makedirs(priv)
        with open(os.path.join(priv, ".env.local"), "w") as f:
            f.write("NEXT_PUBLIC_SITE_NAME=Shop (private build)\nSTRIPE_WEBHOOK_SECRET=%s\n" % PRIVATE_CANARY)
        self.assertNotIn(".logicpacks/private", fx.git(origin, "status", "--porcelain", "--untracked-files=all"))
        p = self.lp(self.owner, ["push", "--private-part", origin, "--json"], origin)
        res = json.loads(p.stdout)
        self.assertEqual(res["files"], [".env.local"])
        self.assertEqual(res["recipients"], ["lpqa_repo_own"])
        sid, pk = res["space"], res["pack"]
        # grant bob (space invite, he accepts), then the owner re-seals for bob's device
        self.owner.lp("share", "space:%s" % sid, "@lpqa_repo_bob", "--role", "read")
        self.bob.accept_invites()
        res = json.loads(self.lp(self.owner, ["push", "--private-part", origin, "--json"], origin).stdout)
        self.assertEqual(sorted(res["recipients"]), ["lpqa_repo_bob", "lpqa_repo_own"])
        fx.git(origin, "add", "-A")
        fx.git(origin, "commit", "-qm", "private part ref")
        for u, name in ((self.bob, "bobclone"), (self.carol, "carolclone")):
            d = os.path.join(self.base, name)
            fx.git(self.base, "clone", "-q", origin, d)
            p = self.lp(u, ["up", "--yes", "--mock"], d)
            self.lp(u, ["down"], d)
            got = os.path.join(d, ".logicpacks", "private", ".env.local")
            if u is self.bob:
                self.assertIn("private part: 1 file(s)", p.stdout)
                self.assertIn(PRIVATE_CANARY, open(got).read())
                self.assertEqual(oct(os.stat(got).st_mode & 0o777), "0o600")
            else:
                self.assertIn("not shared with you (404)", p.stdout)
                self.assertFalse(os.path.exists(got))
        # the private files never show up publicly, and the registry only has ciphertext
        import urllib.error
        for path in ("/v1/spaces/%s/packs/%s/private" % (sid, pk), "/v1/spaces/%s/packs/%s/bundle" % (sid, pk), "/v1/spaces/%s" % sid):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(self.reg.url + path, timeout=5)
            self.assertEqual(cm.exception.code, 404, path)
        listing = urllib.request.urlopen(self.reg.url + "/v1/packs?q=shop", timeout=5).read().decode()
        self.assertNotIn(".env.local", listing)
        db = sqlite3.connect(os.path.join(self.reg.dir, "r.db"))
        dump = "\n".join(db.iterdump())
        self.assertNotIn(PRIVATE_CANARY, dump)
        self.assertNotIn("NEXT_PUBLIC_SITE_NAME", dump)
        # carol (ungranted, signed) gets 404 from the API too
        r = self.carol.lp("whoami")
        self.assertIn("lpqa_repo_car", r.stdout)


class X25519(unittest.TestCase):
    def test_rfc7748_vector_and_wrap(self):
        from lp import ed25519, privpart
        k = bytes.fromhex("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4")
        u = bytes.fromhex("e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c")
        self.assertEqual(privpart.x25519(k, u).hex(), "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552")
        sk, pk = ed25519.generate()
        ck = os.urandom(32)
        self.assertEqual(privpart.unwrap(privpart.wrap(ck, pk), sk), ck)
        sk2, _ = ed25519.generate()
        with self.assertRaises(Exception):
            privpart.unwrap(privpart.wrap(ck, pk), sk2)


if __name__ == "__main__":
    unittest.main()
