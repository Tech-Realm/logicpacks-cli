"""logicpacks deploy: detection, token link, upload packing (no .env), CLI parser and MCP tool registration. No network."""
import contextlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import deploy  # noqa: E402


def w(root, rel, body=""):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(body)


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_detect_fullstack(self):
        w(self.d, "backend/requirements.txt", "fastapi\n")
        w(self.d, "backend/main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
        w(self.d, "frontend/package.json", json.dumps({"scripts": {"build": "vite build"}, "devDependencies": {"vite": "6"}}))
        fe, be = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "vite")
        self.assertEqual(fe["out"], "dist")
        self.assertTrue(be["dir"].endswith("backend"))
        self.assertEqual(be["runtime"], "python")

    def test_detect_express_and_next_ssr(self):
        w(self.d, "package.json", json.dumps({"dependencies": {"express": "4"}, "scripts": {"start": "node server.js"}}))
        fe, be = deploy.detect(self.d)
        self.assertIsNone(fe)
        self.assertEqual(be["runtime"], "node")
        d2 = tempfile.mkdtemp()
        w(d2, "package.json", json.dumps({"dependencies": {"next": "15"}, "scripts": {"build": "next build"}}))
        fe, _ = deploy.detect(d2)
        self.assertIn("output: 'export'", fe["error"])
        shutil.rmtree(d2)

    def test_static_site(self):
        w(self.d, "index.html", "<h1>hi</h1>")
        fe, be = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "static")
        self.assertIsNone(be)

    def test_static_site_with_package_json(self):
        w(self.d, "index.html", "<h1>hi</h1>")
        w(self.d, "package.json", json.dumps({"scripts": {"dev": "npx serve ."}, "devDependencies": {"prettier": "3"}}))
        fe, be = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "static")
        self.assertIsNone(fe["build"])
        self.assertIsNone(be)

    def test_express_serving_index_html_is_a_backend(self):
        w(self.d, "index.html", "<h1>hi</h1>")
        w(self.d, "package.json", json.dumps({"dependencies": {"express": "4"}}))
        fe, be = deploy.detect(self.d)
        self.assertIsNone(fe)
        self.assertEqual(be["runtime"], "node")

    def test_vite_with_index_html_stays_vite(self):
        w(self.d, "index.html", "<div id=app></div>")
        w(self.d, "package.json", json.dumps({"scripts": {"build": "vite build"}, "devDependencies": {"vite": "6"}}))
        fe, _ = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "vite")

    def test_pack_skips_env_and_junk(self):
        w(self.d, "main.py", "x")
        w(self.d, ".env", "SECRET=1")
        w(self.d, "node_modules/a/index.js", "x")
        w(self.d, ".git/config", "x")
        blob, skipped = deploy.pack_dir(self.d)
        names = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz").getnames()
        self.assertEqual(names, ["main.py"])
        self.assertEqual(skipped, [".env"])

    def test_pack_skips_key_and_credential_files(self):
        w(self.d, "main.py", "x")
        for f in ("server.pem", "a/tls.key", ".npmrc", "x/.netrc", ".git-credentials", "id_rsa", "c.p12"):
            w(self.d, f, "s")
        blob, skipped = deploy.pack_dir(self.d)
        self.assertEqual(tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz").getnames(), ["main.py"])
        self.assertEqual(len(skipped), 7)

    def test_sealed_preview_reads_no_folder_and_needs_env_none(self):
        """The Workspace's Preview only (security review H1): an existing app, a preview branch, the tarball as-is, env=none;
        a server that does not echo env=none gets the preview taken down."""
        tgz = os.path.join(self.d, "p.tgz")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("main.py")
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
        with open(tgz, "wb") as f:
            f.write(buf.getvalue())
        w(self.d, ".logicpacks/deploy.json", json.dumps({"app": "other", "start": "evil", "backend_dir": "x"}))
        calls = []

        def fake(method, path, body=None, raw=None, **k):
            calls.append((method, path, raw))
            if method == "POST":
                return {"poll": "/p", "release": 1, "env": echo}
            return {}
        a = deploy.argparse.Namespace(app="shop", branch="p-sam-1a2b3c", sealed_preview=tgz, json=False, path=self.d)
        echo = "none"
        with mock.patch.object(deploy, "lpd", fake), mock.patch.object(deploy, "_follow", return_value={"url": "https://u"}), \
                mock.patch.object(deploy, "say"):
            deploy.cmd_deploy(a)
        self.assertEqual(calls[0][:2], ("GET", "/v1/apps/shop"))
        self.assertEqual(calls[1][:2], ("POST", "/v1/apps/shop/deploy?branch=p-sam-1a2b3c&env=none"))
        self.assertEqual(calls[1][2], buf.getvalue())
        calls.clear()
        echo = None
        with mock.patch.object(deploy, "lpd", fake), mock.patch.object(deploy, "say"), self.assertRaises(deploy.LpError):
            deploy.cmd_deploy(a)
        self.assertEqual(calls[-1][:2], ("DELETE", "/v1/apps/shop?branch=p-sam-1a2b3c&confirm=shop"))
        for bad in (dict(branch="main"), dict(branch="production"), dict(app=None), dict(app="../x")):
            b = deploy.argparse.Namespace(**dict(vars(a), **bad))
            with mock.patch.object(deploy, "lpd", fake), self.assertRaises(deploy.LpError):
                deploy.cmd_deploy(b)

    def test_token_link_permissions(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(deploy.token_link()).query)
        keys = {p["key"]: p["type"] for p in json.loads(q["permissionGroupKeys"][0])}
        self.assertEqual(keys["page"], "edit")
        self.assertEqual(keys["dns"], "edit")
        self.assertEqual(keys["argotunnel"], "edit")

    def test_app_name(self):
        self.assertEqual(deploy.app_name("/x/My_Cool App!!"), "my-cool-app")
        self.assertEqual(deploy.app_name("/x/123"), "app-123")

    def test_parser_and_mcp(self):
        from lp import cli, mcp
        p = cli.build_parser()
        a = p.parse_args(["deploy", "--branch", "feat-x"])
        self.assertEqual((a.cmd, a.dcmd, a.branch), ("deploy", None, "feat-x"))
        a = p.parse_args(["deploy", "domain", "add", "example.com", "--backend"])
        self.assertEqual((a.dcmd, a.dcmd2, a.hostname, a.backend), ("domain", "add", "example.com", True))
        names = {t["name"] for t in mcp.TOOLS}
        for n in ("deploy", "deploy_status", "deploy_logs", "deploy_rollback", "deploy_domain", "deploy_ci"):
            self.assertIn(n, names)
            self.assertIn(n, mcp.HANDLERS)


NOW = 1797640000.0
APPS = [{"app": "api", "size": "medium", "suspended": None,
         "deployments": [{"branch": "feat", "release": 1, "state": "running", "url": "https://api-feat.x"},
                         {"branch": "main", "release": 2, "state": "sleeping", "url": "https://api.x", "updated": NOW + 999}],
         "releases": [{"n": 2, "branch": "main", "created": NOW - 7200}], "site": {"sites": []}},
        {"app": "web", "size": "small", "deployments": [], "releases": [],
         "site": {"sites": [{"branch": "main", "release": 1, "url": "https://web.x"}], "releases": [{"n": 1, "created": NOW - 90000}]}}]


class CutUploadTest(unittest.TestCase):
    """An upload that breaks off says so in plain words; a server that is not there is still "cannot reach"."""

    def serve(self, answer):
        import socket
        import struct
        import threading
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(4)
        self.addCleanup(s.close)

        def one():
            c, _ = s.accept()
            c.recv(65536)
            if answer:
                c.sendall(answer)
                while c.recv(1 << 20):
                    pass
            else:
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
            c.close()
        threading.Thread(target=one, daemon=True).start()
        return "http://127.0.0.1:%d/up" % s.getsockname()[1]

    def test_cut_upload(self):
        with self.assertRaises(deploy.LpError) as e:
            deploy.http("POST", self.serve(None), raw=b"x" * (8 << 20), timeout=20)
        self.assertEqual(str(e.exception), "The connection was cut. Run the same command again.")

    def test_not_an_upload_and_not_reachable(self):
        with self.assertRaises(deploy.LpError) as e:
            deploy.http("GET", self.serve(None), timeout=20)
        self.assertIn("cannot reach 127.0.0.1", str(e.exception))
        with self.assertRaises(deploy.LpError) as e:
            deploy.http("POST", "http://127.0.0.1:1/up", raw=b"x", timeout=20)
        self.assertIn("cannot reach 127.0.0.1:1", str(e.exception))


class AppsTest(unittest.TestCase):
    """deploy ls, status outside an app, the app limit and the new-app notice, against a fake lpd()."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.proj = os.path.join(self.d, "fresh")
        os.makedirs(self.proj)
        self.calls, self.listing, self.refuse = [], {"apps": APPS}, None
        pages = mock.patch.object(deploy, "_pages_ok", return_value=False)
        for p in (mock.patch.object(deploy, "http", self.http), mock.patch.object(deploy, "lpd_token", return_value="t"),
                  mock.patch.object(deploy, "hosting_status", return_value=None), pages,
                  mock.patch.object(deploy, "first_run_notice"), mock.patch.object(deploy.time, "time", return_value=NOW),
                  mock.patch.object(deploy.util, "cached", side_effect=lambda n, ttl, fn: fn())):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.addCleanup(deploy.OUT.update, {"json": False})

    def http(self, method, url, body=None, headers=None, raw=None, timeout=60):
        path = url[len(deploy.API):]
        self.calls.append((method, path.split("?")[0]))
        if path == "/v1/me":
            return 200, {"limits": {"apps": 3}}
        if path == "/v1/apps":
            return (200, self.listing) if self.listing is not None else (500, {"error": "down"})
        if method == "POST" and self.refuse:
            return 403, {"error": self.refuse}
        if method == "POST":
            return 200, {"url": "https://fresh.x", "release": 1, "files": 1, "bytes": 2}
        if path == "/v1/apps/api":
            return 200, dict(APPS[0])
        return 404, {"error": "no app %s (deploy it first)" % path.split("/")[-1]}

    def lp(self, *args):
        from lp import cli
        a = cli.build_parser(want={"deploy"}).parse_args(["deploy"] + list(args))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = a.fn(a)
        return rc, out.getvalue(), err.getvalue()

    def test_ls(self):
        rc, out, _ = self.lp("ls")
        self.assertEqual(rc, 0)
        self.assertIn("2 of 3 apps used", out)
        rows = {ln.split()[0]: ln for ln in out.splitlines() if ln.startswith(("api", "web"))}
        for x in ("sleeping", "medium", "2 h ago", "https://api.x"):   # production wins over the preview; a wake is not a deploy
            self.assertIn(x, rows["api"])
        for x in ("live", "1 d ago", "https://web.x"):
            self.assertIn(x, rows["web"])
        d = json.loads(self.lp("ls", "--json")[1])
        self.assertEqual((d["used"], d["max"], [r["app"] for r in d["apps"]]), (2, 3, ["api", "web"]))
        self.assertEqual(sorted(d["apps"][0]), ["app", "kind", "last_deploy", "last_failed", "size", "source", "state", "url"])
        self.assertIsNone(d["apps"][0]["source"])
        self.assertNotIn("FROM", out)   # a server that sends no source

    def test_ls_prefers_the_servers_fields(self):
        self.listing = {"used": 4, "max": 5, "manage": "https://m/deployments", "apps": [
            {"name": "a", "kind": "backend", "url": "https://u", "state": "asleep", "size": "large", "last_deploy": NOW - 60, "last_failed": True},
            {"name": "f", "kind": "frontend", "url": "https://f", "state": "running", "size": "small", "last_deploy": None},
            {"name": "z", "kind": "none", "url": None, "state": "empty", "size": "small", "last_deploy": None}]}
        _, out, _ = self.lp("ls")
        self.assertEqual(self.calls, [("GET", "/v1/apps")])   # one request
        self.assertIn("asleep (last build failed)", out)
        self.assertIn("https://m/deployments", out)
        self.assertNotIn("small", [ln for ln in out.splitlines() if ln.startswith("f ")][0])
        self.assertIn("4 of 5 apps used", out)
        self.assertIn("1 min ago", out)
        self.listing = {"apps": []}
        self.assertIn("No apps yet (0 of 3 apps used)", self.lp("ls")[1])

    def test_ls_shows_where_each_app_was_deployed_from(self):
        def app(name, **src):
            return {"name": name, "kind": "backend", "url": "https://" + name, "state": "running", "size": "small", "last_deploy": NOW, "source": src}
        self.listing = {"used": 5, "max": 5, "apps": [
            app("a1", kind="workspace", workspace="red-fox", label="My project", state="active"),
            app("a2", kind="workspace", workspace="old-owl", label="old-owl", state="archived"),
            app("a3", kind="workspace", workspace="gone-elk", label="gone-elk", state="deleted"),
            app("a4", kind="computer", workspace=None, label="your computer", state=None),
            app("a5", kind="unknown", workspace=None, label="unknown", state=None)]}
        out = self.lp("ls")[1]
        rows = {ln.split()[0]: ln for ln in out.splitlines() if ln.startswith(("a", "APP"))}
        self.assertIn("FROM", rows["APP"])
        self.assertRegex(rows["a1"], r"  My project +https://a1$")
        self.assertIn("  old-owl (archived)  ", rows["a2"])
        self.assertIn("  gone-elk (deleted)  ", rows["a3"])
        self.assertIn("  your computer  ", rows["a4"])
        self.assertIn("  unknown  ", rows["a5"])
        self.assertEqual(json.loads(self.lp("ls", "--json")[1])["apps"][0]["source"],
                         {"kind": "workspace", "workspace": "red-fox", "label": "My project", "state": "active"})

    def test_stop_and_rollback_of_a_static_site_say_what_applies(self):
        real = self.http

        def site(method, url, body=None, headers=None, raw=None, timeout=60):
            path = url[len(deploy.API):].split("?")[0]
            if path == "/v1/apps/web":
                return 200, {"name": "web", "deployments": [], "site": {"sites": [{"branch": "main", "url": "https://web.x"}]}}
            if path in ("/v1/apps/web/stop", "/v1/apps/web/start", "/v1/apps/web/rollback", "/v1/apps/api/stop"):
                return 404, {"error": "no deployment for branch main"}
            if path == "/v1/apps/web/site/rollback":
                return 200, {"release": 2, "url": "https://web.x"}
            return real(method, url, body, headers, raw, timeout)
        with mock.patch.object(deploy, "http", site):
            for cmd in ("stop", "start"):
                with self.assertRaises(deploy.LpError) as e:
                    self.lp(cmd, "--app", "web")
                self.assertIn("web is a static site", str(e.exception))
                self.assertIn("nothing to " + cmd, str(e.exception))
                self.assertEqual(e.exception.code, 2)
            rc, out, _ = self.lp("rollback", "--app", "web")
            self.assertIn("release 2", out)
            self.assertNotIn("no deployment for branch", out)        # a site has no backend: not a failure to show
            with self.assertRaises(deploy.LpError) as e:
                self.lp("rollback", "--app", "web", "--backend-only")
            self.assertIn("has no backend to roll back", str(e.exception))
            with self.assertRaises(deploy.LpError) as e:       # an app with a backend: the server's words, as before
                self.lp("stop", "--app", "api")
            self.assertIn("no deployment for branch main", str(e.exception))
            self.assertNotIn("static site", str(e.exception))

    def test_restarting_server_says_try_again(self):
        with mock.patch.object(deploy, "http", return_value=(503, {"error": "origin_offline", "message": "Update in progress, back in about a minute"})):
            with self.assertRaises(deploy.LpError) as e:
                deploy.lpd("POST", "/v1/apps/x/deploy", raw=b"x")
        self.assertEqual(str(e.exception), "LogicPacks Deploy: Update in progress, back in about a minute. Run the same command again.")

    def test_status_outside_an_app_lists_all(self):
        rc, out, _ = self.lp("status", "--path", self.proj)
        self.assertEqual(rc, 0)
        self.assertIn("2 of 3 apps used", out)
        self.assertNotIn("deploy it first", out)
        d = json.loads(self.lp("status", "--path", self.proj, "--json")[1])
        self.assertEqual((d["app"], d["used"], len(d["apps"])), ("fresh", 2, 2))
        self.assertIn("no app fresh", d["backend"]["error"])   # what scripts read before is still there

    def test_status_of_an_app_is_unchanged(self):
        out = self.lp("status", "--app", "api")[1]
        self.assertTrue(out.startswith("api\n  backend size medium"))
        self.assertIn("no app nope (deploy it first)", self.lp("status", "--app", "nope")[1])
        deploy.save_conf(self.proj, {"app": "api"})
        self.assertEqual(sorted(json.loads(self.lp("status", "--path", self.proj, "--json")[1])), ["app", "backend"])
        self.assertNotIn(("GET", "/v1/apps"), self.calls)

    def test_new_app_notice_never_asks(self):
        w(self.proj, "index.html", "hi")
        with mock.patch("builtins.input", side_effect=AssertionError("asked")):
            out = self.lp("--path", self.proj)[1]
        self.assertIn('creates "fresh"', out)
        self.assertIn("3 of 3 apps used after it", out)     # the count after this deploy (r2-deploy-cli-text-nits 4)
        self.assertIn("--app NAME (api, web)", out)
        self.assertLess(out.index("New app"), out.index("Live:"))
        self.calls.clear()
        self.assertNotIn("New app", self.lp("--path", self.proj)[1])   # the folder knows its app now
        self.assertNotIn(("GET", "/v1/apps"), self.calls)

    def test_new_app_notice_json_existing_and_failure(self):
        w(self.proj, "index.html", "hi")
        _, out, err = self.lp("--path", self.proj, "--json")
        self.assertEqual(len(out.splitlines()), 1)
        json.loads(out)
        self.assertIn("New app", err)
        self.assertNotIn("New app", self.lp("--path", self.proj, "--app", "web")[1])
        self.listing = None   # the list is down: the deploy still goes out
        out = self.lp("--path", self.proj, "--app", "other")[1]
        self.assertIn("Live:", out)
        self.assertNotIn("New app", out)

    def test_app_limit_shows_the_servers_message(self):
        w(self.proj, "index.html", "hi")
        self.refuse = "you have 3 of 3 apps:\n  api  https://api.x\nDelete one: lp deploy delete --app api"
        self.listing = {"apps": APPS, "used": 3, "max": 3}
        buf = io.StringIO()
        with self.assertRaises(deploy.LpError) as e, contextlib.redirect_stdout(buf), mock.patch.object(deploy, "say", lambda m: buf.write(m)):
            self.lp("--path", self.proj)
        self.assertIn("needs a free app slot (3 of 3 apps used now)", buf.getvalue())
        self.assertNotIn("creates", buf.getvalue())
        self.assertIn(self.refuse, str(e.exception))
        rc, out, _ = self.lp("--path", self.proj, "--json")
        self.assertNotEqual(rc, 0)
        self.assertIn(self.refuse, json.loads(out)["error"])
class BuildStepTest(unittest.TestCase):
    """A slow build step says it is still going; a killed one says why (an out-of-memory kill used to give an empty error)."""
    def setUp(self):
        self.said, self.tick = [], deploy.STEP_TICK
        self.say, deploy.say = deploy.say, lambda *a: self.said.append(" ".join(map(str, a)))
        deploy.STEP_TICK = 0.5

    def tearDown(self):
        deploy.say, deploy.STEP_TICK = self.say, self.tick

    def test_slow_step_shows_progress(self):
        r = deploy._run_step([sys.executable, "-c", "import time; print('hello'); time.sleep(1.4)"], "building")
        self.assertEqual(r.returncode, 0)
        self.assertIn("hello", r.stdout)
        self.assertGreaterEqual(len([x for x in self.said if x.startswith("  still building")]), 2, self.said)

    def test_paths_for_people_work_across_windows_drives(self):
        with mock.patch.object(deploy.os.path, "relpath", side_effect=ValueError("path is on mount 'C:', start on mount 'D:'")):
            self.assertEqual(deploy._rel("/x/app"), os.path.abspath("/x/app").replace(os.sep, "/"))
        self.assertEqual(deploy._rel(os.path.join("/r", "apps", "api"), "/r"), "apps/api")

    @unittest.skipIf(os.name == "nt", "a step killed for lack of memory (SIGKILL, exit 137) is a Linux/macOS thing")
    def test_killed_step_names_memory(self):
        r = deploy._run_step([sys.executable, "-c", "import os, signal; print('partial', flush=True); os.kill(os.getpid(), signal.SIGKILL)"], "installing packages")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("partial", r.stdout)
        self.assertIn("ran out of memory", r.stdout)
        r = deploy._run_step(["sh", "-c", "exit 137"], "building")
        self.assertIn("ran out of memory", r.stdout)
        r = deploy._run_step(["sh", "-c", "echo bad; exit 2"], "building")
        self.assertNotIn("memory", r.stdout)


if __name__ == "__main__":
    unittest.main()
