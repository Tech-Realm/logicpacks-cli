"""lpc connect / deploy / push / tool against fake Cloudflare + GitHub (tests/fakeconn.py). No network, no real account.

Unit tests call lp.lpc.conn / ship / conntools in-process; the E2E class runs `python -m lp.lpc.main` as a real command.
Every test has its own LP_HOME with a file-backed vault master (LP_MASTER_BACKEND=file), so the OS keychain is never touched.
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lpc-conn-"))
os.environ["LP_MASTER_BACKEND"] = "file"

from fakeconn import ACC, CF_TOKEN, GH_TOKEN, FakeConn  # noqa: E402
from lp.lpc import conn, conntools, ship  # noqa: E402
from lp.lpc import main as lpcmain  # noqa: E402
from lp.util import LpError  # noqa: E402

LPWS_SPECS = os.path.join(ROOT, "deployd", "m-init", "t3lite", "lpws", "src", "conn_tools.json")
CLEAN_ENV = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "LPC_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "LPC_GITHUB_CLIENT_ID",
             "LPD_BRANCH", "GITHUB_HEAD_REF", "GITHUB_REF_NAME", "CF_PAGES_BRANCH", "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME",
             "CI_COMMIT_REF_NAME", "CIRCLE_BRANCH", "BUILDKITE_BRANCH", "BITBUCKET_BRANCH")


def secret_text():
    """A value lp's scanner flags, built at run time so this file itself holds none."""
    return "sk-ant-" + "api03" + "x9Qz" * 8


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="lpc-t-")
        self.git_root = os.path.join(self.t, "git")
        os.makedirs(self.git_root)
        self.f = FakeConn(git_root=self.git_root)
        self.f.start()
        env = dict(self.f.env(), LP_HOME=os.path.join(self.t, "home"), LP_MASTER_BACKEND="file",
                   GIT_CONFIG_GLOBAL=os.path.join(self.t, "gitconfig"), GIT_CONFIG_NOSYSTEM="1",
                   FAKEWRANGLER_LOG=os.path.join(self.t, "wrangler.log"))
        self.env = env
        self.p = mock.patch.dict(os.environ, env)
        self.p.start()
        for k in CLEAN_ENV + ("FAKEGH_TOKEN",):
            os.environ.pop(k, None)
        from lp import cflogin, vault
        vault._MASTERS.clear()
        vault._READS.clear()
        cflogin._WR = None
        conn.reset()
        self.sleep = mock.patch("time.sleep", lambda s: None)
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        self.p.stop()
        self.f.stop()
        conn.reset()
        shutil.rmtree(self.t, ignore_errors=True)

    def connect(self, cf=True, gh=True):
        if cf:
            os.environ["LPC_T_CF"] = CF_TOKEN
            conn.connect_cloudflare(token_env="LPC_T_CF")
        if gh:
            os.environ["LPC_T_GH"] = GH_TOKEN
            conn.connect_github(token_env="LPC_T_GH")
        conn.reset()

    def folder(self, files):
        d = os.path.join(self.t, "proj-" + str(len(os.listdir(self.t))))
        for k, v in files.items():
            p = os.path.join(d, k)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fh:
                fh.write(v)
        return d

    def no_token_anywhere(self, *texts):
        for t in texts:
            self.assertNotIn(CF_TOKEN, t)
            self.assertNotIn(GH_TOKEN, t)


class Connect(Base):
    def test_github_token_into_vault_never_printed(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(GH_TOKEN + "\n")):
            self.assertEqual(lpcmain.main(["connect", "github", "--token-stdin"]), 0)
        self.assertIn("@lpqa-tester", out.getvalue())
        self.no_token_anywhere(out.getvalue(), err.getvalue())
        rec = conn.records()["github"]
        self.assertEqual((rec["how"], rec["login"], rec["scopes"]), ("token", "lpqa-tester", ["repo", "workflow"]))
        self.assertNotIn(GH_TOKEN, rec["hint"])
        home = os.environ["LP_HOME"]
        for f in os.listdir(home):   # the vault is encrypted; the records hold no token
            p = os.path.join(home, f)
            if os.path.isfile(p):
                self.assertNotIn(GH_TOKEN.encode(), open(p, "rb").read(), f)
        from lp import vault
        self.assertEqual(vault.Vault().get("LPC_GITHUB"), GH_TOKEN)
        self.assertEqual(vault.Vault().meta()["LPC_GITHUB"]["hosts"], ["api.github.com", "github.com", "uploads.github.com"])

    def test_github_from_gh_login(self):
        os.environ["FAKEGH_TOKEN"] = GH_TOKEN
        rec = conn.connect_github()
        self.assertEqual(rec["how"], "gh")
        conn.reset()
        self.assertEqual(conn.gh_token(fallback_cli=False), GH_TOKEN)

    def test_github_default_is_the_device_sign_in_with_our_app(self):
        seen = {}
        def fake_flow(cid, scopes="", **k):
            seen.update(cid=cid, scopes=scopes)
            return GH_TOKEN
        with mock.patch.object(conn, "gh_cli_token", return_value=None), mock.patch.object(conn, "_tty", return_value=True), \
                mock.patch.object(conn, "device_flow", fake_flow):
            rec = conn.connect_github()
        self.assertEqual(rec["how"], "device")
        self.assertEqual(seen, {"cid": conn.GITHUB_CLIENT_ID, "scopes": "repo workflow read:org"})
        self.assertTrue(conn.GITHUB_CLIENT_ID.startswith("Ov23li"))

    def test_github_delete_repo_only_when_asked(self):
        seen = {}
        with mock.patch.object(conn, "gh_cli_token", return_value=GH_TOKEN), mock.patch.object(conn, "_tty", return_value=True), \
                mock.patch.object(conn, "device_flow", lambda cid, scopes="", **k: seen.setdefault("s", scopes) and GH_TOKEN):
            conn.connect_github(allow_delete=True)   # a gh login without delete_repo is not reused
        self.assertEqual(seen["s"], "repo workflow read:org delete_repo")

    def test_github_device_failure_falls_back_to_a_pasted_token(self):
        def broken(*a, **k):
            raise LpError("GitHub device sign-in is not available (device_flow_disabled)")
        with mock.patch.object(conn, "gh_cli_token", return_value=None), mock.patch.object(conn, "_tty", return_value=True), \
                mock.patch.object(conn, "device_flow", broken), mock.patch.object(conn, "_read_secret", return_value=GH_TOKEN):
            rec = conn.connect_github()
        self.assertEqual(rec["how"], "token")

    def test_github_no_terminal_no_login_says_how(self):
        with mock.patch.object(conn, "gh_cli_token", return_value=None), mock.patch.object(conn, "_tty", return_value=False):
            with self.assertRaises(LpError) as e:
                conn.connect_github()
        self.assertIn("--token-stdin", str(e.exception))

    def test_bad_token_refused_nothing_stored(self):
        os.environ["LPC_T_GH"] = "fakegh_wrong_wrong_wrong_wrong"
        with self.assertRaises(LpError) as e:
            conn.connect_github(token_env="LPC_T_GH")
        self.assertIn("refused", str(e.exception))
        self.assertNotIn("github", conn.records())
        os.environ["LPC_T_CF"] = "fakecf_wrong_wrong_wrong_wrong"
        with self.assertRaises(LpError):
            conn.connect_cloudflare(token_env="LPC_T_CF")
        self.assertEqual(conn.records(), {})

    def test_not_a_token(self):
        with self.assertRaises(LpError):
            conn.check_token("short")
        with self.assertRaises(LpError):
            conn.check_token("has spaces in it which tokens never have")

    def test_cloudflare_token_ls_rm(self):
        self.connect(gh=False)
        rec = conn.records()["cloudflare"]
        self.assertEqual((rec["how"], rec["account"]), ("token", ACC))
        rows = {r["name"]: r for r in conn.ls()}
        self.assertTrue(rows["cloudflare"]["connected"])
        self.assertFalse(rows["github"]["connected"])
        out = io.StringIO()
        with redirect_stdout(out):
            lpcmain.main(["connect", "ls", "--json"])
        d = json.loads(out.getvalue())
        self.assertEqual([r["name"] for r in d["connections"]], ["cloudflare", "github"])
        self.no_token_anywhere(out.getvalue())
        self.assertEqual(conn.cf_token(), CF_TOKEN)
        self.assertTrue(conn.rm("cloudflare"))
        conn.reset()
        self.assertNotIn("cloudflare", conn.records())
        from lp import vault
        self.assertNotIn("LPC_CLOUDFLARE", vault.Vault().meta())
        with self.assertRaises(LpError):
            conn.cf_token()
        with self.assertRaises(LpError):
            conn.rm("dropbox")

    def test_record_without_vault_token_is_a_problem(self):
        self.connect(gh=False)
        from lp import vault
        vault.Vault().delete("LPC_CLOUDFLARE")
        row = [r for r in conn.ls() if r["name"] == "cloudflare"][0]
        self.assertFalse(row["connected"])
        self.assertIn("connect cloudflare", row["problem"])

    def test_cloudflare_wrangler_signin(self):
        from lp import cflogin
        st = {"event": "status", "state": "connected", "account": ACC, "accounts": [ACC]}
        with mock.patch.object(cflogin, "wrangler", return_value=["wrangler"]), mock.patch.object(cflogin, "ensure", return_value=st), \
                mock.patch.object(cflogin, "token", return_value=CF_TOKEN):
            rec = conn.connect_cloudflare()
            self.assertEqual(rec["how"], "wrangler")
            conn.reset()
            self.assertEqual(conn.cf_token(), CF_TOKEN)
            self.assertEqual(conn.cf_account(), ACC["id"])

    def test_device_flow(self):
        answers = iter([(200, {}, {"device_code": "dc", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
                                   "interval": 1, "expires_in": 900}),
                        (200, {}, {"error": "authorization_pending"}), (200, {}, {"error": "slow_down"}), (200, {}, {"access_token": GH_TOKEN})])
        said = []
        with mock.patch.object(conn, "http", side_effect=lambda *a, **k: next(answers)):
            self.assertEqual(conn.device_flow("Iv1.x", out=said.append, sleep=lambda s: None), GH_TOKEN)
        self.assertIn("ABCD-1234", said[0])
        with mock.patch.object(conn, "http", return_value=(200, {}, {"error": "device_flow_disabled"})):
            with self.assertRaises(LpError):
                conn.device_flow("Iv1.x", out=said.append, sleep=lambda s: None)


class Deploy(Base):
    def test_static_site_to_pages_without_secrets(self):
        self.connect(gh=False)
        d = self.folder({"index.html": "<h1>hi</h1>", "css/a.css": "b{}", ".env": "X=1", "server.key": "k", ".git/config": "x",
                         "id_rsa": "x", ".env.example": "X="})
        res = ship.deploy(d, name="My Site", out=lambda *a: None)
        self.assertEqual(res["url"], "https://my-site.pages.dev")
        self.assertTrue(res["verified"])
        self.assertEqual(res["status"], 200)
        files = self.f.sites["my-site.pages.dev"]
        self.assertEqual(sorted(files), [".env.example", "css/a.css", "index.html"])
        self.assertIn("my-site", self.f.pages)
        log = open(os.environ["FAKEWRANGLER_LOG"]).read()
        self.no_token_anywhere(log)
        self.assertEqual(json.load(open(os.path.join(d, ".logicpacks", "lpc.json")))["deploy"]["name"], "my-site")

    def test_site_with_secret_text_refused(self):
        self.connect(gh=False)
        d = self.folder({"index.html": "<script>const k='%s'</script>" % secret_text()})
        with self.assertRaises(LpError) as e:
            ship.deploy(d, name="leaky", out=lambda *a: None)
        self.assertEqual(e.exception.code, 13)
        self.assertNotIn(secret_text(), str(e.exception))
        self.assertEqual(self.f.sites, {})

    def test_worker_through_api(self):
        self.connect(gh=False)
        d = self.folder({"worker.js": "export default { fetch() { return new Response('hi') } }"})
        res = ship.deploy(d, name="edge", out=lambda *a: None)
        self.assertEqual(res["url"], "https://edge.testsub.workers.dev")
        self.assertTrue(res["verified"])
        w = self.f.workers["edge"]
        self.assertEqual(w["via"], "api")
        self.assertIn(b'"main_module": "worker.js"', w["body"])

    def test_service_worker_syntax(self):
        self.connect(gh=False)
        d = self.folder({"worker.js": "addEventListener('fetch', e => e.respondWith(new Response('hi')))"})
        ship.deploy(d, name="sw", out=lambda *a: None)
        self.assertIn(b'"body_part": "script"', self.f.workers["sw"]["body"])

    def test_worker_with_wrangler_config(self):
        self.connect(gh=False)
        d = self.folder({"wrangler.toml": 'name = "api-w"\nmain = "src/index.ts"\n[vars]\nname = "other"\n', "src/index.ts": "import x from './x'"})
        self.assertEqual(ship.detect(d)["name"], "api-w")
        res = ship.deploy(d, out=lambda *a: None)
        self.assertEqual(res["url"], "https://api-w.testsub.workers.dev")
        self.assertEqual(self.f.workers["api-w"]["via"], "wrangler")
        self.assertTrue(res["verified"])

    def test_pages_custom_domain_and_foreign_record(self):
        self.connect(gh=False)
        d = self.folder({"index.html": "ok"})
        res = ship.deploy(d, name="shop", domain="www.qa-zone.test", out=lambda *a: None)
        self.assertEqual(res["domain_url"], "https://www.qa-zone.test")
        self.assertIn("www.qa-zone.test", self.f.pages["shop"]["domains"])
        recs = self.f.dns["z" * 32]
        self.assertEqual([(r["type"], r["name"], r["content"]) for r in recs], [("CNAME", "www.qa-zone.test", "shop.pages.dev")])
        self.assertTrue(res["domain_verified"])
        # deploy again: the record is ours, kept
        ship.deploy(d, name="shop", out=lambda *a: None)
        self.assertEqual(len(self.f.dns["z" * 32]), 1)
        # someone else's record is never overwritten without --replace
        self.f.dns["z" * 32].append({"id": "x1", "type": "A", "name": "app.qa-zone.test", "content": "1.2.3.4"})
        with self.assertRaises(LpError) as e:
            ship.deploy(self.folder({"index.html": "x"}), name="other", domain="app.qa-zone.test", out=lambda *a: None)
        self.assertIn("--replace", str(e.exception))
        ship.deploy(self.folder({"index.html": "x"}), name="other2", domain="app.qa-zone.test", replace=True, out=lambda *a: None)
        self.assertEqual([r["content"] for r in self.f.dns["z" * 32] if r["name"] == "app.qa-zone.test"], ["other2.pages.dev"])

    def test_domain_not_on_a_zone(self):
        self.connect(gh=False)
        with self.assertRaises(LpError) as e:
            ship.deploy(self.folder({"index.html": "x"}), name="s", domain="app.example.org", out=lambda *a: None)
        self.assertIn("not on a zone", str(e.exception))

    def test_worker_custom_domain(self):
        self.connect(gh=False)
        d = self.folder({"worker.js": "export default {fetch(){return new Response('x')}}"})
        res = ship.deploy(d, name="edge", domain="api.qa-zone.test", out=lambda *a: None)
        self.assertEqual(self.f.worker_domains[0]["service"], "edge")
        self.assertEqual(self.f.worker_domains[0]["zone_id"], "z" * 32)
        self.assertTrue(res["domain_verified"])

    def test_not_live_is_said(self):
        self.connect(gh=False)
        d = self.folder({"index.html": "x"})
        with mock.patch.object(ship, "fetch", return_value=522):
            res = ship.deploy(d, name="slow", wait=0, out=lambda *a: None)
        self.assertFalse(res["verified"])
        self.assertEqual(res["status"], 522)

    def test_nothing_to_deploy(self):
        self.connect(gh=False)
        with self.assertRaises(LpError) as e:
            ship.deploy(self.folder({"notes.txt": "x"}), out=lambda *a: None)
        self.assertEqual(e.exception.code, 2)

    def test_not_connected(self):
        with self.assertRaises(LpError) as e:
            ship.deploy(self.folder({"index.html": "x"}), out=lambda *a: None)
        self.assertIn("lpc connect cloudflare", str(e.exception))


def git_out(*a):
    return subprocess.run(["git"] + list(a), capture_output=True, text=True).stdout


class Push(Base):
    def bare(self, full):
        return os.path.join(self.git_root, full + ".git")

    def test_new_folder_new_private_repo(self):
        self.connect(cf=False)
        d = self.folder({"app.py": "print(1)\n", ".env": "OPENAI_API_KEY=x\n", "certs/server.pem": "x", "node_modules/a/i.js": "x"})
        res = ship.push(d, name="my app", out=lambda *a: None)
        self.assertEqual(res["repo"], "lpqa-tester/my-app")
        self.assertTrue(res["created"])
        self.assertTrue(res["private"])
        self.assertTrue(self.f.repos["lpqa-tester/my-app"]["private"])
        tree = git_out("--git-dir", self.bare("lpqa-tester/my-app"), "ls-tree", "-r", "--name-only", "main").split()
        self.assertIn("app.py", tree)
        self.assertIn(".gitignore", tree)
        for bad in (".env", "certs/server.pem", "node_modules/a/i.js"):
            self.assertNotIn(bad, tree)
        cfg = open(os.path.join(d, ".git", "config")).read()
        self.no_token_anywhere(cfg)
        self.assertIn("file://", cfg)
        self.assertEqual(git_out("-C", d, "log", "-1", "--format=%s %ae"), "first commit 4242+lpqa-tester@users.noreply.github.com\n")

    def test_asks_public_or_private_once(self):
        self.connect(cf=False)
        d = self.folder({"a.txt": "x"})
        asked = []
        res = ship.push(d, ask=lambda q: asked.append(q) or "public", out=lambda *a: None)
        self.assertEqual(len(asked), 1)
        self.assertFalse(self.f.repos[res["repo"]]["private"])
        with open(os.path.join(d, "b.txt"), "w") as fh:
            fh.write("y")
        res2 = ship.push(d, ask=lambda q: asked.append(q) or "private", out=lambda *a: None)
        self.assertEqual(len(asked), 1, "the repo exists now: no second question")
        self.assertFalse(res2["created"])
        self.assertIn("b.txt", git_out("--git-dir", self.bare(res["repo"]), "ls-tree", "-r", "--name-only", "main"))

    def test_existing_repo_reused(self):
        self.connect(cf=False)
        self.f.repos["lpqa-tester/there"] = {"private": True}
        subprocess.run(["git", "init", "-q", "--bare", self.bare("lpqa-tester/there")], check=True)
        res = ship.push(self.folder({"a.txt": "x"}), name="there", out=lambda *a: None)
        self.assertFalse(res["created"])
        self.assertEqual(res["repo"], "lpqa-tester/there")

    def test_org_repo(self):
        self.connect(cf=False)
        res = ship.push(self.folder({"a.txt": "x"}), name="team-app", org="qa-org", private=False, out=lambda *a: None)
        self.assertEqual(res["repo"], "qa-org/team-app")
        self.assertFalse(self.f.repos["qa-org/team-app"]["private"])

    def test_tracked_secret_file_refused(self):
        self.connect(cf=False)
        d = self.folder({"a.txt": "x", "deploy.key": "x"})
        subprocess.run(["git", "init", "-q", "-b", "main", d], check=True)
        subprocess.run(["git", "-C", d, "add", "-A"], check=True)
        subprocess.run(["git", "-C", d, "-c", "user.name=q", "-c", "user.email=q@q", "commit", "-qm", "x"], check=True)
        with self.assertRaises(LpError) as e:
            ship.push(d, out=lambda *a: None)
        self.assertIn("deploy.key", str(e.exception))
        self.assertEqual(self.f.repos, {})

    def test_secret_in_history_refused(self):
        self.connect(cf=False)
        d = self.folder({"a.txt": "x", ".env": "A=1"})
        subprocess.run(["git", "init", "-q", "-b", "main", d], check=True)
        subprocess.run(["git", "-C", d, "add", "-A"], check=True)
        subprocess.run(["git", "-C", d, "-c", "user.name=q", "-c", "user.email=q@q", "commit", "-qm", "x"], check=True)
        subprocess.run(["git", "-C", d, "rm", "-q", "--cached", ".env"], check=True)
        subprocess.run(["git", "-C", d, "-c", "user.name=q", "-c", "user.email=q@q", "commit", "-qm", "rm"], check=True)
        with self.assertRaises(LpError) as e:
            ship.push(d, out=lambda *a: None)
        self.assertIn("earlier commit", str(e.exception))

    def test_secret_in_text_refused(self):
        self.connect(cf=False)
        d = self.folder({"config.js": "export const key = '%s'\n" % secret_text()})
        with self.assertRaises(LpError) as e:
            ship.push(d, out=lambda *a: None)
        self.assertEqual(e.exception.code, 13)
        self.assertNotIn(secret_text(), str(e.exception))
        self.assertEqual(self.f.repos, {})

    def test_unknown_secret_name_ignored(self):
        self.connect(cf=False)
        d = self.folder({"a.txt": "x", ".gitignore": "dist/\n", "conf/credentials.json": "{}"})
        res = ship.push(d, out=lambda *a: None)
        tree = git_out("--git-dir", self.bare(res["repo"]), "ls-tree", "-r", "--name-only", "main")
        self.assertNotIn("credentials.json", tree)
        gi = open(os.path.join(d, ".gitignore")).read()
        self.assertIn("dist/", gi)
        self.assertIn(".env", gi)

    def test_not_connected_no_origin(self):
        with self.assertRaises(LpError) as e:
            ship.push(self.folder({"a.txt": "x"}), out=lambda *a: None)
        self.assertIn("lpc connect github", str(e.exception))

    def test_gh_full_from(self):
        self.assertEqual(ship.gh_full_from("git@github.com:a/b.git"), "a/b")
        self.assertEqual(ship.gh_full_from("https://github.com/a/b"), "a/b")
        self.assertEqual(ship.gh_full_from("file://%s/a/b.git" % self.git_root), "a/b")
        self.assertIsNone(ship.gh_full_from("https://gitlab.com/a/b.git"))

    def test_secret_file_names(self):
        for p in (".env", ".env.local", "a/.env.production", "x.pem", "k.KEY", "id_rsa", "id_ed25519", ".aws/credentials", ".npmrc"):
            self.assertTrue(ship.secret_file(p), p)
        for p in (".env.example", ".env.sample", "id_rsa.pub", "keys.py", "src/env.ts", "README.md"):
            self.assertFalse(ship.secret_file(p), p)


class Tools(Base):
    def call(self, name, args=None, confirmed=False, cwd=None):
        return conntools.call({"name": name, "args": args or {}, "confirmed": confirmed, "cwd": cwd})

    def test_dns_crud_and_confirm(self):
        self.connect()
        self.assertEqual(self.call("cf_zones_list")["result"][0]["name"], "qa-zone.test")
        r = self.call("cf_dns_create", {"zone": "qa-zone.test", "type": "cname", "name": "blog", "content": "x.pages.dev"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["name"], "blog.qa-zone.test")
        self.assertTrue(r["result"]["proxied"])
        r = self.call("cf_dns_update", {"zone": "qa-zone.test", "name": "blog", "content": "y.pages.dev"})
        self.assertEqual(r["result"]["content"], "y.pages.dev")
        self.assertEqual(len(self.call("cf_dns_list", {"zone": "qa-zone.test"})["result"]), 1)
        r = self.call("cf_dns_delete", {"zone": "qa-zone.test", "name": "blog"})
        self.assertFalse(r["ok"])
        self.assertIn("confirm", r["error"])
        self.assertEqual(len(self.f.dns["z" * 32]), 1, "not deleted without the confirm")
        r = self.call("cf_dns_delete", {"zone": "qa-zone.test", "name": "blog"}, confirmed=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.f.dns["z" * 32], [])
        self.assertIn("no zone", self.call("cf_dns_list", {"zone": "nope.test"})["error"])

    def test_workers_pages_tunnels(self):
        self.connect()
        d = self.folder({"worker.js": "export default {fetch(){return new Response('x')}}"})
        r = self.call("cf_deploy", {"path": ".", "name": "toolw"}, cwd=d)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["result"]["verified"])
        self.assertEqual(self.call("cf_workers_list")["result"][0]["name"], "toolw")
        self.assertFalse(self.call("cf_worker_delete", {"name": "toolw"})["ok"])
        self.assertTrue(self.call("cf_worker_delete", {"name": "toolw"}, confirmed=True)["ok"])
        self.assertEqual(self.f.workers, {})
        ship.deploy(self.folder({"index.html": "x"}), name="pg", out=lambda *a: None)
        self.assertEqual(self.call("cf_pages_list")["result"][0]["url"], "https://pg.pages.dev")
        r = self.call("cf_tunnel_create", {"name": "dev", "hostname": "dev.qa-zone.test", "service": "http://localhost:3000"})
        self.assertTrue(r["ok"], r)
        tid = r["result"]["id"]
        self.assertEqual(self.f.tunnels[0]["config"]["ingress"][0]["service"], "http://localhost:3000")
        self.assertEqual([x["content"] for x in self.f.dns["z" * 32]], ["%s.cfargotunnel.com" % tid])
        self.assertEqual(self.call("cf_tunnels_list")["result"][0]["name"], "dev")
        self.assertFalse(self.call("cf_tunnel_delete", {"name": "dev"})["ok"])
        self.assertTrue(self.call("cf_tunnel_delete", {"name": "dev"}, confirmed=True)["ok"])
        self.assertEqual(self.f.tunnels, [])

    def test_github_tools(self):
        self.connect()
        r = self.call("gh_repo_create", {"name": "toolrepo"})
        self.assertTrue(r["result"]["private"])
        self.assertEqual(self.call("gh_repos_list")["result"][0]["full_name"], "lpqa-tester/toolrepo")
        r = self.call("gh_pr_create", {"repo": "toolrepo", "title": "Fix", "head": "fix"})
        self.assertEqual(r["result"]["number"], 1)
        self.assertEqual(self.f.pulls["lpqa-tester/toolrepo"][0]["base"]["ref"], "main")
        self.assertEqual(self.call("gh_prs_list", {"repo": "lpqa-tester/toolrepo"})["result"][0]["title"], "Fix")
        self.assertEqual(self.call("gh_issue_create", {"repo": "toolrepo", "title": "Bug"})["result"]["number"], 1)
        self.assertEqual(self.call("gh_issues_list", {"repo": "toolrepo"})["result"][0]["title"], "Bug")
        self.assertTrue(self.call("gh_issue_comment", {"repo": "toolrepo", "number": 1, "body": "on it"})["ok"])
        self.assertEqual(self.call("gh_actions_runs", {"repo": "toolrepo"})["result"][0]["conclusion"], "success")
        self.assertFalse(self.call("gh_repo_delete", {"repo": "lpqa-tester/toolrepo"})["ok"])
        self.assertTrue(self.call("gh_repo_delete", {"repo": "lpqa-tester/toolrepo"}, confirmed=True)["ok"])
        self.assertEqual(self.f.repos, {})

    def test_repo_from_folder_origin_and_push_tool(self):
        self.connect()
        d = self.folder({"a.txt": "x"})
        r = self.call("gh_push", {"name": "pushed"}, cwd=d)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["result"]["private"])
        self.assertEqual(self.call("gh_issues_list", {}, cwd=d)["result"], [])
        self.assertIn("owner/name", self.call("gh_issues_list", {}, cwd=self.t)["error"])

    def test_errors_never_show_tokens(self):
        self.connect()
        with mock.patch.object(conntools, "run", side_effect=RuntimeError("boom " + CF_TOKEN)):
            conn.cf_token()
            r = self.call("cf_zones_list")
        self.assertFalse(r["ok"])
        self.no_token_anywhere(r["error"])
        self.assertIn("[hidden]", r["error"])
        self.assertIn("unknown tool", self.call("rm_rf")["error"])

    def test_specs_match_lpws(self):
        if not os.path.exists(LPWS_SPECS):
            self.skipTest("lpws source not in this tree (the public export)")
        with open(LPWS_SPECS, encoding="utf-8") as f:
            specs = json.load(f)
        names = {s["function"]["name"] for s in specs}
        destructive = {s["function"]["name"] for s in specs if s.get("x-lp", {}).get("confirm")}
        self.assertEqual(destructive, conntools.DESTRUCTIVE)
        for n in names:   # every tool lpws offers is handled here (not "unknown tool")
            r = conntools.call({"name": n, "args": {}, "confirmed": True, "cwd": self.t})
            self.assertNotIn("unknown tool", r.get("error", ""), n)
        for s in specs:
            self.assertRegex(s["function"]["name"], r"^(cf|gh|conn)_[a-z_]+$")
            self.assertEqual(s["type"], "function")
            self.assertIn(s.get("x-lp", {}).get("needs"), ("cloudflare", "github", None))


class E2E(Base):
    """The real command, as lpws and a person run it."""

    def lpc(self, *args, inp=None, cwd=None):
        env = dict(os.environ, PYTHONPATH=ROOT)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), input=inp, capture_output=True, text=True, env=env, cwd=cwd or self.t,
                           timeout=120)
        self.no_token_anywhere(r.stdout, r.stderr)
        return r

    def test_connect_deploy_push_tool(self):
        r = self.lpc("connect", "cloudflare", "--token-stdin", "--json", inp=CF_TOKEN + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["account"], ACC)
        r = self.lpc("connect", "github", "--token-stdin", inp=GH_TOKEN + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.lpc("connect", "ls")
        self.assertIn("@lpqa-tester", r.stdout)
        self.assertIn("QA Account", r.stdout)

        site = self.folder({"index.html": "<h1>live</h1>", ".env": "A=1"})
        r = self.lpc("deploy", site, "--name", "e2e-site", "--domain", "e2e.qa-zone.test")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Live: https://e2e-site.pages.dev", r.stdout)
        self.assertIn("HTTP 200", r.stdout)
        self.assertIn("Domain: https://e2e.qa-zone.test", r.stdout)
        self.assertNotIn(".env", self.f.sites["e2e-site.pages.dev"])

        r = self.lpc("push", site, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["repo"], os.path.basename(site).join(["lpqa-tester/", ""]))
        self.assertTrue(d["private"])

        r = self.lpc("tool", inp=json.dumps({"name": "cf_dns_list", "args": {"zone": "qa-zone.test"}}), cwd=site)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["result"][0]["name"], "e2e.qa-zone.test")
        r = self.lpc("tool", inp=json.dumps({"name": "gh_issues_list", "args": {}, "cwd": site}))
        self.assertEqual(json.loads(r.stdout), {"ok": True, "result": []})
        r = self.lpc("tool", inp=json.dumps({"name": "gh_repo_delete", "args": {"repo": d["repo"]}}))
        self.assertEqual(r.returncode, 1)
        r = self.lpc("deploy", site, "--name", "e2e-site", "--domain", "e2e.qa-zone.test", "--json")
        dd = json.loads(r.stdout)
        self.assertEqual((dd["ok"], dd["kind"], dd["verified"], dd["domain_verified"]), (True, "pages", True, True))
        r = self.lpc("deploy", self.folder({"index.html": "<script>k='%s'</script>" % secret_text()}), "--json")
        self.assertEqual(r.returncode, 13)
        err = json.loads(r.stdout)["error"]
        self.assertEqual(err["code"], "forbidden")
        self.assertNotIn(secret_text(), r.stdout + r.stderr)
        self.assertIn(d["repo"], self.f.repos)

        r = self.lpc("connect", "rm", "github")
        self.assertEqual(r.returncode, 0)
        r = self.lpc("push", site, "--json")   # origin is set: a plain git push still works; without it lpc says how to connect
        r = self.lpc("tool", inp=json.dumps({"name": "gh_repos_list"}))
        self.assertIn("lpc connect github", json.loads(r.stdout)["error"])

    def test_deploy_failure_exit_codes(self):
        r = self.lpc("deploy", self.folder({"index.html": "x"}))
        self.assertEqual(r.returncode, 9, r.stderr)
        self.assertIn("lpc connect cloudflare", r.stderr)
        r = self.lpc("push", self.folder({"a": "x"}), "--private", "--public")
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
