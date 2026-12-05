"""No-account recipient flow against a local registry: open -> keys asked -> mocks -> healthy, no handle, no registry user;
state persists; git stays clean; reshare hint once; share-repo with no account; /v1/repos; G1 usage; G2 mirror + anonymous
remote MCP; MCP share_my_repo approval."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import helpers  # noqa: E402
import recipient_fixture as RF  # noqa: E402

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class NoAccount(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="lp-open-")
        cls.reg = helpers.Registry()
        cls.conv = RF.Converter()
        cls.gitbase = os.path.join(cls.d, "github")
        cls.shop = os.path.join(cls.d, "owner", "demo-shop")
        cls.port = RF.make_shop(cls.shop, with_skill=True)
        RF.publish(cls.shop, cls.gitbase, "acme", "demo-shop")

    @classmethod
    def tearDownClass(cls):
        cls.reg.close()
        cls.conv.close()
        shutil.rmtree(cls.d, ignore_errors=True)

    def user(self, name):
        u = helpers.User(name, self.reg.url, os.path.join(self.d, "homes"))
        u.env.update(LP_GIT_BASE="file://" + self.gitbase, LP_CONVERTER=self.conv.url, LP_NO_NOTICES="1")
        u.work = os.path.join(self.d, "work-" + name)
        os.makedirs(u.work)
        return u

    def lp(self, u, *args, cwd=None, check=True, timeout=180):
        p = subprocess.run([sys.executable, "-m", "lp"] + list(args), env=u.env, capture_output=True, text=True, timeout=timeout,
                           cwd=cwd or u.work)
        if check and p.returncode:
            raise AssertionError("lp %s (%d)\n%s\n%s" % (" ".join(args), p.returncode, p.stdout, p.stderr))
        return p

    def test_1_open_no_account_mocks_state_reshare(self):
        u = self.user("rcpt")
        RF.allow_repo(u.env, "repo:acme/demo-shop")
        try:
            # keys are asked at a terminal; pressing Enter means local mocks
            pty = u.lp_tty("open", "acme/demo-shop", "--dir", os.path.join(u.work, "demo-shop"), answer="\n\n", timeout=180)
            self.assertEqual(pty.returncode, 0, pty.stdout + pty.stderr)
            self.assertIn("Paste a key to use your own", pty.stderr)
            self.assertIn("Running: http://127.0.0.1:%d" % self.port, pty.stdout)
            self.assertIn("change-order-status", pty.stdout, "Super Skills are listed")
            self.assertEqual(pty.stdout.count("Share your own repo the same way"), 1)
            self.assertTrue(RF.no_handle(u.home), "no handle, no identity")
            self.assertEqual(self.reg.reg.q("select count(*) n from users", one=True)["n"], 0, "no registry user created")
            root = os.path.join(u.work, "demo-shop")
            self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True).stdout, "")
            for t in (".claude/skills", ".agents/skills"):
                self.assertTrue(os.path.isfile(os.path.join(root, t, "change-order-status", "SKILL.md")))
            # stateful: the UI form changes ord_1001, a reload shows it, a restart keeps it, reset restores the seed
            RF.app_post(self.port, "/orders/ord_1001/status", form={"status": "shipped"})
            self.assertEqual(RF.status_on_page(RF.app_get(self.port, "/orders/ord_1001")), "shipped")
            # refund on the Stripe mock -> signed charge.refunded webhook -> the app marks ord_1003 refunded
            RF.app_post(self.port, "/api/orders/ord_1003/refund")
            self.assertTrue(helpers.wait(lambda: '"refunded"' in RF.app_get(self.port, "/api/orders/ord_1003"), 10))
            self.lp(u, "down", root)
            up = self.lp(u, "up", root, "--keys", "mock")
            self.assertNotIn("Share your own repo", up.stdout, "the hint is shown once")
            self.assertEqual(RF.status_on_page(RF.app_get(self.port, "/orders/ord_1001")), "shipped")
            st = json.loads(self.lp(u, "mock", "state", "--path", root, "--json").stdout)
            self.assertEqual(st["counts"]["stripe"]["refunds"], 1)
            self.lp(u, "mock", "reset", "--path", root)
            self.assertEqual(RF.status_on_page(RF.app_get(self.port, "/orders/ord_1001")), "paid")
            self.assertEqual(json.loads(self.lp(u, "mock", "state", "--path", root, "--json").stdout)["counts"]["stripe"].get("refunds"), None)
            self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True).stdout, "")
            # lp/mocks branch (only when asked) is removed by unwire
            self.lp(u, "down", root)
            self.lp(u, "up", root, "--keys", "mock", "--wire", "branch")
            self.assertIn("lp/mocks", subprocess.run(["git", "branch"], cwd=root, capture_output=True, text=True).stdout)
            self.lp(u, "down", root)
            self.lp(u, "mock", "unwire", "--path", root)
            br = subprocess.run(["git", "branch"], cwd=root, capture_output=True, text=True).stdout
            self.assertNotIn("lp/mocks", br)
            self.assertIn("* main", br)
        finally:
            self.lp(u, "down", os.path.join(u.work, "demo-shop"), check=False)
            u.stop()

    def test_2_share_repo_no_account_and_second_home_opens(self):
        me = self.user("mine")
        mine = os.path.join(me.work, "my-app")
        port = RF.make_shop(mine)
        RF.publish(mine, self.gitbase, "lpqa-me", "my-app")
        n0 = len(self.conv.drafts)
        r = json.loads(self.lp(me, "share-repo", mine, "--json").stdout)
        self.assertEqual(r["link"], "https://logicpacks.io/lpqa-me/my-app")
        self.assertIn("Use logicpacks.io to run lpqa-me/my-app", r["prompt"])
        self.assertEqual(len(self.conv.drafts), n0 + 1)
        d = self.conv.drafts[-1]
        self.assertEqual((d["body"]["repo"], d["auth"], d["sig"]), ("github.com/lpqa-me/my-app", None, None), "anonymous")
        self.assertTrue(r["counted"])
        rows = self.reg.reg.q("select * from reshare_events")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("my-app", json.dumps(rows), "only a hash of the repo name")
        dj = os.path.join(me.home, "drafts.json")
        self.assertEqual(oct(os.stat(dj).st_mode)[-3:], "600")
        self.assertTrue(RF.no_handle(me.home))
        # a local repo without a GitHub remote: explained, nothing sent
        loose = os.path.join(me.work, "loose")
        os.makedirs(loose)
        subprocess.run(["git", "init", "-q"], cwd=loose, check=True)
        p = self.lp(me, "share-repo", loose, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("no GitHub remote", p.stdout)
        self.assertEqual(len(self.conv.drafts), n0 + 1)
        # a second, fresh, no-account home opens the shared link to healthy
        two = self.user("second")
        RF.allow_repo(two.env, "repo:lpqa-me/my-app")
        try:
            o = json.loads(self.lp(two, "open", r["link"], "--keys", "mock", "--json").stdout)
            self.assertTrue(o["healthy"])
            self.assertIn("share_my_repo", o["next_step"])
            self.assertIn("ord_1001", RF.app_get(port, "/api/orders"))
            self.assertTrue(RF.no_handle(two.home))
        finally:
            self.lp(two, "down", os.path.join(two.work, "my-app"), check=False)
            two.stop()

    def test_3_open_needs_the_persons_ok(self):
        from lp import consent
        if consent.gui():
            self.skipTest("a desktop Mac session would show the person's dialog; this runs on Linux/ssh (VPS) only")
        u = self.user("noconsent")
        p = self.lp(u, "open", "acme/demo-shop", "--keys", "mock", check=False)
        if p.returncode == 0:   # a desktop Mac shows a dialog; this CI-like run must not get past it silently
            self.fail("ran without the person's OK")
        self.assertIn("allow", (p.stdout + p.stderr).lower())
        self.assertFalse(os.path.exists(os.path.join(u.work, "demo-shop", ".logicpacks", ".run", "app.json")))

    def test_4_registry_repos_route_and_reshare_counter(self):
        reg = self.reg.reg
        reg.q("insert or replace into spaces(id, owner, title, category, visibility, requested, description, repo, env, packs, updated)"
              " values(?,?,?,?,?,?,?,?,?,?,?)", ("acme-shop", "someone", "t", "data", "public-approved", "public-approved", "",
                                                "https://github.com/acme/demo-shop.git", "[]", json.dumps([{"name": "demo-shop"}]), 1))
        r = json.loads(OPENER.open(self.reg.url + "/v1/repos/acme/demo-shop").read())
        self.assertEqual(r["pack"], {"space": "acme-shop", "pack": "demo-shop"})
        r = json.loads(OPENER.open(self.reg.url + "/v1/repos/nobody/nothing").read())
        self.assertEqual((r["known"], r["pack"]), (False, None))
        reg.q("update spaces set visibility='private' where id='acme-shop'")
        r = json.loads(OPENER.open(self.reg.url + "/v1/repos/acme/demo-shop").read())
        self.assertIsNone(r["pack"], "private packs are never pointed at")
        with self.assertRaises(urllib.error.HTTPError):
            OPENER.open(urllib.request.Request(self.reg.url + "/v1/reshare", data=b'{"repo_hash":"nothex"}', method="POST",
                                               headers={"Content-Type": "application/json"}))
        reg.q("delete from spaces where id='acme-shop'")


class PublicPacksNoAccount(unittest.TestCase):
    """G1 (pack use counts) and G2 (bundles mirrored from public space repos; anonymous remote MCP reads)."""

    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp(prefix="lp-g12-")
        cls.reg = helpers.Registry()
        src = os.path.join(cls.d, "space-src")
        os.makedirs(os.path.join(src, "hello-pack", "spec"))
        open(os.path.join(src, "space.yaml"), "w").write("id: pubspace\ntitle: Public demo\ncategory: data\nowner: someone\nvisibility: public-approved\n")
        open(os.path.join(src, "hello-pack", "pack.yaml"), "w").write("name: hello-pack\nversion: 1.0.0\ncategory: data\nsummary: say hello\n")
        open(os.path.join(src, "hello-pack", "spec", "SPEC.md"), "w").write("# Goal\nSay hello.\n")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=src, check=True)
        subprocess.run(["git", "add", "-A"], cwd=src, check=True)
        subprocess.run(RF.GIT + ["commit", "-qm", "s"], cwd=src, check=True)
        cls.repo = "file://" + src
        for sid, vis in (("pubspace", "public-approved"), ("privspace", "private")):
            cls.reg.reg.q("insert into spaces(id, owner, title, category, visibility, requested, description, repo, env, packs, updated)"
                          " values(?,?,?,?,?,?,?,?,?,?,?)", (sid, "someone", sid, "data", vis, vis, "", cls.repo, "[]",
                                                            json.dumps([{"name": "hello-pack", "summary": "say hello"}]), 1))

    @classmethod
    def tearDownClass(cls):
        cls.reg.close()
        shutil.rmtree(cls.d, ignore_errors=True)

    def test_g1_pack_use_counts_once(self):
        u = helpers.User("g1", self.reg.url, os.path.join(self.d, "h"))
        before = json.loads(OPENER.open(self.reg.url + "/v1/usage").read())["packs"].get("pubspace/hello-pack", {}).get("total", 0)
        p = u.lp("pack", "use", "pubspace/hello-pack", "--json")
        self.assertIn("hello-pack", p.stdout)
        after = json.loads(OPENER.open(self.reg.url + "/v1/usage").read())["packs"]["pubspace/hello-pack"]["total"]
        self.assertEqual(after, before + 1)
        u2 = helpers.User("g1b", self.reg.url, os.path.join(self.d, "h"))
        u2.lp("pack", "use", "pubspace/hello-pack", "--json")
        again = json.loads(OPENER.open(self.reg.url + "/v1/usage").read())["packs"]["pubspace/hello-pack"]["total"]
        self.assertEqual(again, after, "same address, same day: once")

    def test_g2_mirror_and_anonymous_remote_mcp(self):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import mirror_public_bundles as M
        db = os.path.join(self.reg.dir, "r.db")
        res = M.mirror(db, os.path.join(self.d, "mirror"), log=lambda *a: None)
        self.assertEqual(res["stored"], 2)   # _space + hello-pack, public only
        rows = self.reg.reg.q("select space, pack, author, version from bundles")
        self.assertTrue(all(r["space"] == "pubspace" and r["author"] == "mirror" and r["version"].startswith("git-") for r in rows), rows)
        self.assertEqual(M.mirror(db, os.path.join(self.d, "mirror"), log=lambda *a: None)["stored"], 0, "unchanged commit: skipped")
        from registry import mcp_remote
        os.environ["LP_MCP_ANON_READ"] = "1"
        os.environ["LP_MCP_OFFLINE"] = "1"   # acme/demo-shop is a local fixture, not on github.com
        try:
            srv, app = mcp_remote.serve("127.0.0.1", 0, os.path.join(self.d, "mcpdata"), "http://127.0.0.1", self.reg.url)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = "http://127.0.0.1:%d/mcp" % srv.server_address[1]

            def rpc(method, params=None, auth=None):
                req = urllib.request.Request(url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode(),
                                             method="POST", headers=dict({"Content-Type": "application/json"}, **({"Authorization": auth} if auth else {})))
                try:
                    r = OPENER.open(req, timeout=20)
                    return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read() or b"{}")
            self.assertEqual(rpc("initialize")[0], 200)
            names = {t["name"] for t in rpc("tools/list")[1]["result"]["tools"]}
            self.assertTrue({"search_packs", "get_pack", "open_repo", "share"} <= names)
            s, r = rpc("tools/call", {"name": "search_packs", "arguments": {"query": "hello"}})
            self.assertIn("pubspace/hello-pack", json.dumps(r))
            s, r = rpc("tools/call", {"name": "get_pack", "arguments": {"pack": "pubspace/hello-pack"}})
            sc = r["result"]["structuredContent"]
            self.assertIn("Say hello", sc["spec"])
            self.assertIn("pack.yaml", sc["files"])
            s, r = rpc("tools/call", {"name": "get_pack", "arguments": {"pack": "privspace/hello-pack"}})
            self.assertTrue(r["result"]["isError"], "private stays invisible")
            s, r = rpc("tools/call", {"name": "open_repo", "arguments": {"repo": "https://logicpacks.io/acme/demo-shop"}})
            self.assertIn("logicpacks open acme/demo-shop", json.dumps(r))
            s, r = rpc("tools/call", {"name": "share", "arguments": {"thing": "pubspace", "user": "@x"}})
            self.assertEqual(s, 200)
            self.assertTrue(r["result"]["isError"] and "sign in" in r["result"]["content"][0]["text"], "share asks to sign in")
            s, r = rpc("tools/call", {"name": "search_packs", "arguments": {"query": "x"}}, auth="Bearer bogus")
            self.assertEqual(s, 401, "a bad token is not silently anonymous")
            os.environ.pop("LP_MCP_ANON_READ")
            self.assertEqual(rpc("tools/list")[0], 200, "no-account initialize/tools/list are always on (no env needed)")
            srv.shutdown()
        finally:
            os.environ.pop("LP_MCP_ANON_READ", None)
            os.environ.pop("LP_MCP_OFFLINE", None)


class McpRecipientTools(unittest.TestCase):
    def test_share_my_repo_asks_first_and_open_repo_points_at_it(self):
        from lp import mcp_recipient as R
        d = tempfile.mkdtemp(prefix="lp-mcpr-")
        try:
            subprocess.run(["git", "init", "-q", d], check=True)
            subprocess.run(["git", "-C", d, "remote", "add", "origin", "https://github.com/lpqa-x/thing.git"], check=True)
            r = R.share_my_repo({"path": d}, None)
            self.assertTrue(r["needs_approval"])
            self.assertIn("lpqa-x/thing", r["ask_user"])
            calls = []
            out = R.open_repo({"repo": "acme/demo-shop"}, lambda args, **kw: calls.append((args, kw)) or {"healthy": True})
            self.assertEqual(calls[0][1]["env_extra"]["LP_NO_INPUT"], "1")
            self.assertIn("share_my_repo", out["next_step"])
            from lp import mcp
            self.assertIn("share_my_repo", mcp.HANDLERS)
            ann = next(t for t in mcp.TOOLS if t["name"] == "share_my_repo")["annotations"]
            self.assertFalse(ann["readOnlyHint"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
