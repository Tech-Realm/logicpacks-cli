"""The fake cloudflared / wrangler / gh / github.com git remotes (tests/fakes/) answer the way the real CLIs do, in the lines
lp parses (lp/tunnel.py, lp/cflogin.py, lp/remix.py, and lpc's deploy/push/share), and the quick tunnel really proxies HTTP.
Where it can, a test drives lp's own code against the fakes (tunnel.start_quick_tunnel, cflogin.wrangler/_run/_fresh_oauth,
remix.gh_login/repo_meta), not only the fakes directly."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _QuickServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without HTTPServer.server_bind's socket.getfqdn() reverse lookup, which took 15-35 s on the
    macOS CI runners (a fake that never got to print its ready line)."""
    daemon_threads = True

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.fakes import bins  # noqa: E402
from tests.fakes.bins import fake_bins, make_token  # noqa: E402

IS_WIN = sys.platform.startswith("win")
QUICK_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")   # lp/tunnel.py URL_RE and lp/lpc/share.py QUICK_RE
PAGES_RE = re.compile(r"https://[a-z0-9.-]+\.pages\.dev")            # lpc deploy (Pages)
WORKERS_RE = re.compile(r"https://[a-z0-9.-]+\.workers\.dev")        # lpc deploy (Workers)


def run(*argv, cwd=None, env=None, inp=None):
    return subprocess.run(list(argv), capture_output=True, text=True, encoding="utf-8", cwd=cwd, input=inp,
                          env=dict(os.environ, **(env or {})), shell=IS_WIN)


class Upstream:
    """A local origin: records each request; GET /v1/health answers {"ok": true}; /missing answers 404."""

    def __init__(self):
        self.seen = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode() if n else ""
                outer.seen.append({"method": self.command, "path": self.path, "host": self.headers.get("Host"), "body": body,
                                   "cf_ray": self.headers.get("Cf-Ray")})
                code = 404 if self.path.startswith("/missing") else 200
                b = json.dumps({"ok": code == 200, "path": self.path, "echo": body}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Origin", "upstream")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            do_GET = do_POST = do_PUT = do_DELETE = _do

        self.srv = _QuickServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def fetch(url, data=None, method=None):
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, dict(r.headers), json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read())


def wait_for(path, needle, proc, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        with open(path, encoding="utf-8", errors="replace") as f:
            txt = f.read()
        if needle in txt:
            return txt
        if proc.poll() is not None:
            raise AssertionError("fake exited %s:\n%s" % (proc.returncode, txt))
        time.sleep(0.05)
    raise AssertionError("no %r within %ss" % (needle, timeout))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fakebins-test-")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)   # the temp dir this test made, nothing else

    def bg(self, argv, logname, env=None):
        logp = os.path.join(self.tmp, logname)
        shell = IS_WIN
        if IS_WIN:      # the fake's .exe directly (no cmd.exe between): p.pid is then the pid the fake records, as lp's
            exe = shutil.which(argv[0])                              # own Popen of cloudflared.exe
            if exe and exe.lower().endswith(".exe"):
                argv, shell = [exe] + list(argv[1:]), False
        with open(logp, "wb") as log:
            p = subprocess.Popen(argv, stdout=log, stderr=log, stdin=subprocess.DEVNULL, env=dict(os.environ, **(env or {})), shell=shell)
        self.procs.append(p)
        return p, logp


class TestShimsAndPath(Base):
    def test_every_tool_has_posix_and_cmd_shims(self):
        for t in bins.TOOLS:
            sh = os.path.join(bins.BIN, t)
            with open(sh, encoding="utf-8") as f:
                txt = f.read()
            self.assertTrue(txt.startswith("#!/bin/sh\n"), t)
            self.assertIn('"$(dirname "$0")/%s.py"' % t, txt)
            if not IS_WIN:
                self.assertTrue(os.access(sh, os.X_OK), "%s shim not executable" % t)
            with open(os.path.join(bins.BIN, t + ".cmd"), "rb") as f:
                cmd = f.read()
            self.assertIn(b'"%%~dp0%s.py" %%*' % t.encode(), cmd)
            self.assertIn(b"\r\n", cmd)
            self.assertTrue(os.path.isfile(os.path.join(bins.BIN, t + ".py")))

    def test_fakes_come_first_on_path_and_env_is_restored(self):
        before = {k: os.environ.get(k) for k in ("PATH", "FAKE_BINS_DIR", "XDG_CONFIG_HOME", "GIT_CONFIG_COUNT")}
        with fake_bins(self.tmp, "ok") as fb:
            for t in bins.TOOLS:
                w = shutil.which(t)
                self.assertTrue(w and os.path.dirname(os.path.abspath(w)) in (bins.BIN, fb.winbin), (t, w))
            self.assertTrue(os.environ["XDG_CONFIG_HOME"].startswith(fb.root))
        self.assertEqual(before, {k: os.environ.get(k) for k in before})
        home = os.path.expanduser("~")
        with fake_bins(os.path.join(self.tmp, "iso"), "ok") as fb:   # isolated by default
            self.assertTrue(os.path.expanduser("~").startswith(fb.root))
            self.assertEqual(run("git", "config", "--global", "user.email").stdout.strip(), "qa@fake.test")
        self.assertEqual(os.path.expanduser("~"), home)
        with fake_bins(os.path.join(self.tmp, "real"), "ok", isolate_home=False):
            self.assertEqual(os.path.expanduser("~"), home)

    def test_signed_out_refuses_the_real_home(self):
        """The real HOME has this machine's sign-ins (e.g. ~/Library/Preferences/.wrangler): signed out must be isolated."""
        for sc in ("signed_out", {"gh_logged_in": False}):
            with self.assertRaises(ValueError):
                with fake_bins(self.tmp, sc, isolate_home=False):
                    pass
        from lp import cflogin
        with fake_bins(self.tmp, "signed_out"):
            self.assertIsNone(cflogin.wrangler_config())

    def test_exe_launchers_layout_runs_the_fake(self):
        """build_exe_launchers writes launcher + shebang + zip(__main__.py); Python itself can run that zip, which proves the
        payload starts the right fake with the real argv (the .exe launcher only finds python and hands it the same file)."""
        dest = os.path.join(self.tmp, "winbin")
        self.assertEqual(bins.build_exe_launchers(dest, python="C:\\Program Files\\Python\\python.exe", launcher=b"MZfake-launcher"), dest)
        with fake_bins(self.tmp, "ok") as fb:
            for t in bins.TOOLS:
                exe = os.path.join(dest, t + ".exe")
                with open(exe, "rb") as f:
                    blob = f.read()
                self.assertTrue(blob.startswith(b'MZfake-launcher#!"C:\\Program Files\\Python\\python.exe"\r\n'))
            p = subprocess.run([sys.executable, os.path.join(dest, "gh.exe"), "api", "user", "--jq", ".login"], capture_output=True,
                               text=True)
            self.assertEqual((p.returncode, p.stdout.strip()), (0, "lpqa-fake"), p.stderr)
            p = subprocess.run([sys.executable, os.path.join(dest, "cloudflared.exe"), "--version"], capture_output=True, text=True)
            self.assertIn("cloudflared version", p.stdout)
            self.assertEqual(fb.log("gh")[-1]["argv"], ["api", "user", "--jq", ".login"])
        if bins._distlib_launcher():
            real = os.path.join(self.tmp, "winbin-real")
            bins.build_exe_launchers(real)
            with open(os.path.join(real, "gh.exe"), "rb") as f:
                self.assertEqual(f.read(2), b"MZ")

    def test_unknown_scenario_is_refused(self):
        with self.assertRaises(KeyError):
            with fake_bins(self.tmp, "nope"):
                pass


class TestCloudflared(Base):
    def test_version_line(self):
        with fake_bins(self.tmp, "ok") as fb:
            p = run("cloudflared", "--version")
            self.assertEqual(p.returncode, 0)
            self.assertRegex(p.stdout, r"^cloudflared version \d{4}\.\d+\.\d+ \(built ")
            self.assertEqual(fb.log("cloudflared")[0]["event"], "version")

    def test_lp_tunnel_start_quick_tunnel_really_proxies(self):
        """lp/tunnel.py's own start_quick_tunnel against the fake: URL_RE finds the URL, it waits for Registered, and an HTTP
        request through the tunnel reaches the relay port."""
        from lp import tunnel
        up = Upstream()
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = os.path.join(self.tmp, "lphome")
        try:
            with fake_bins(self.tmp, "ok") as fb:
                pid, url = tunnel.start_quick_tunnel(up.port, wait=20)
                self.assertTrue(tunnel.URL_RE.fullmatch(url), url)
                st, hd, body = fetch(fb.resolve(url + "/v1/health"))
                self.assertEqual((st, body["ok"]), (200, True))
                self.assertEqual(hd.get("X-Origin"), "upstream")
                self.assertEqual(up.seen[-1]["path"], "/v1/health")
                self.assertTrue(up.seen[-1]["cf_ray"])
                call = fb.log("cloudflared", "quick_tunnel")[0]
                self.assertEqual(call["target"], "http://127.0.0.1:%d" % up.port)
                self.assertEqual(call["url"], url)
                self.assertIn(pid, fb.state()["pids"], "the fake records the pid lp holds (the .exe launcher's on Windows)")
                tunnel._kill(pid)
                t0 = time.time()
                while bins.C.proc_ident(pid) and time.time() - t0 < 10:      # None: gone (or a zombie: our own child)
                    time.sleep(0.05)
                self.assertIsNone(bins.C.proc_ident(pid), "lp's tunnel._kill must end the tunnel process")
                if IS_WIN:
                    # taskkill /F is TerminateProcess: no handler runs, so the fake cannot drop its own entry; the harness
                    # drops entries of dead pids (what fake_bins does on exit)
                    fb.stop_all()
                t0 = time.time()
                while fb.state()["cloudflared"]["live"] and time.time() - t0 < 10:
                    time.sleep(0.05)
                self.assertEqual(fb.state()["cloudflared"]["live"], {}, "tunnel should drop its proxy on SIGTERM")
        finally:
            up.close()
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old

    def test_quick_tunnel_lpc_share_style_env_target_and_host_header(self):
        """lpc share passes the target and the Host secret in the environment (TUNNEL_URL, TUNNEL_HTTP_HOST_HEADER) and an
        empty --config: the fake honours both, POST bodies and upstream status codes pass through, the secret is not logged."""
        up = Upstream()
        try:
            with fake_bins(self.tmp, "ok") as fb:
                empty = os.path.join(self.tmp, "empty.yml")
                open(empty, "w").close()
                secret = "hostsecret-9f8e7d6c5b4a"  # fake test value; lp-scan: allow
                p, logp = self.bg(["cloudflared", "tunnel", "--no-autoupdate", "--config", empty], "cf.log",
                                  env={"TUNNEL_URL": "http://127.0.0.1:%d" % up.port, "TUNNEL_HTTP_HOST_HEADER": secret})
                txt = wait_for(logp, "Registered tunnel connection", p)
                url = QUICK_RE.search(txt).group(0)
                self.assertLess(txt.index(url), txt.index("Registered tunnel connection"))
                local = fb.resolve(url)
                st, _, body = fetch(local + "/api/join?x=1", data=b'{"hi": 1}', method="POST")
                self.assertEqual((st, body["echo"], body["path"]), (200, '{"hi": 1}', "/api/join?x=1"))
                self.assertEqual(up.seen[-1]["host"], secret)
                self.assertEqual(fetch(local + "/missing")[0], 404)
                with open(os.path.join(fb.root, "log.jsonl"), encoding="utf-8") as f:
                    self.assertNotIn(secret, f.read())
                with open(os.path.join(fb.root, "state.json"), encoding="utf-8") as f:
                    self.assertNotIn(secret, f.read())
                self.assertTrue(fb.log("cloudflared", "quick_tunnel")[0]["host_header"].startswith("sha256:"))
            self.assertIsNotNone(p.wait(10), "fake_bins() exit stops tunnels still running")
        finally:
            up.close()

    def test_origin_down_gives_502(self):
        with fake_bins(self.tmp, "ok") as fb:
            p, logp = self.bg(["cloudflared", "tunnel", "--url", "http://127.0.0.1:9"], "cf.log")
            url = QUICK_RE.search(wait_for(logp, "Registered tunnel connection", p)).group(0)
            try:
                urllib.request.urlopen(fb.resolve(url) + "/", timeout=10)
                self.fail("expected 502")
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 502)

    def test_quick_tunnel_failure_scenario(self):
        with fake_bins(self.tmp, "tunnel_down"):
            p = run("cloudflared", "tunnel", "--url", "http://127.0.0.1:1")
            self.assertEqual(p.returncode, 1)
            self.assertIsNone(QUICK_RE.search(p.stderr))
            self.assertIn("failed to request quick Tunnel", p.stderr)

    def test_named_tunnel_create_route_run(self):
        up = Upstream()
        try:
            with fake_bins(self.tmp, "signed_out") as fb:
                p = run("cloudflared", "tunnel", "create", "app")
                self.assertEqual(p.returncode, 1)
                self.assertIn("Cannot determine default origin certificate path", p.stderr)
                self.assertEqual(run("cloudflared", "tunnel", "login").returncode, 0)
                p = run("cloudflared", "tunnel", "create", "app")
                self.assertEqual(p.returncode, 0, p.stderr)
                m = re.search(r"Created tunnel app with id ([0-9a-f-]{36})", p.stdout)
                tid = m.group(1)
                cred = re.search(r"Tunnel credentials written to (.+?\.json)\. cloudflared chose", p.stdout).group(1)
                with open(cred) as f:
                    self.assertEqual(json.load(f)["TunnelID"], tid)
                self.assertEqual(run("cloudflared", "tunnel", "create", "app").returncode, 1)   # name taken
                p = run("cloudflared", "tunnel", "route", "dns", "app", "App.Example.com")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("Added CNAME app.example.com which will route to this tunnel tunnelID=%s" % tid, p.stderr)
                run("cloudflared", "tunnel", "create", "other")
                self.assertIn("already exists", run("cloudflared", "tunnel", "route", "dns", "other", "app.example.com").stderr)
                self.assertEqual(run("cloudflared", "tunnel", "route", "dns", "--overwrite-dns", "other", "app.example.com").returncode, 0)
                run("cloudflared", "tunnel", "route", "dns", "app", "app.example.com", "--overwrite-dns")
                lst = json.loads(run("cloudflared", "tunnel", "list", "--output", "json").stdout)
                self.assertEqual(sorted(t["name"] for t in lst), ["app", "other"])
                self.assertEqual(fb.tunnels()["app"]["routes"], ["app.example.com"])
                tok = run("cloudflared", "tunnel", "token", "app").stdout.strip()
                self.assertEqual(tok, make_token(tid))
                # run with the token in the environment (how lpc share does it) and a target: really proxies
                p, logp = self.bg(["cloudflared", "tunnel", "--no-autoupdate", "run"], "run.log",
                                  env={"TUNNEL_TOKEN": tok, "TUNNEL_URL": "http://127.0.0.1:%d" % up.port})
                wait_for(logp, "Registered tunnel connection", p)
                self.assertEqual(fetch(fb.resolve("https://app.example.com/v1/health"))[0], 200)
                r = fb.log("cloudflared", "run")[-1]
                self.assertEqual((r["tunnel_id"], r["token_from"], r["secret_in_argv"]), (tid, "env", False))
                self.assertIn("TUNNEL_TOKEN", r["secret_env"])
                p.terminate()
                p.wait(10)
                # a token on the command line is flagged (and redacted) so tests can catch that leak
                p2, logp2 = self.bg(["cloudflared", "tunnel", "run", "--token", tok], "run2.log")
                wait_for(logp2, "Registered tunnel connection", p2)
                r = fb.log("cloudflared", "run")[-1]
                self.assertEqual((r["token_from"], r["secret_in_argv"]), ("argv", True))
                self.assertNotIn(tok, json.dumps(fb.log()))
                p2.terminate()
                p2.wait(10)
                self.assertEqual(run("cloudflared", "tunnel", "delete", "app").returncode, 0)
                self.assertTrue(fb.tunnels()["app"]["deleted"])
                self.assertNotIn("app.example.com", fb.state()["cloudflared"]["dns"])
        finally:
            up.close()


class TestWrangler(Base):
    def _cflogin(self):
        from lp import cflogin
        cflogin._WR = None
        self._old_nd = cflogin.NODE_DIRS
        cflogin.NODE_DIRS = []   # this Mac may have the real shared Node copy: never use it here
        self.addCleanup(self._restore, cflogin)
        return cflogin

    def _restore(self, cflogin):
        cflogin._WR = None
        cflogin.NODE_DIRS = self._old_nd

    def test_cflogin_finds_the_fake_and_reads_whoami(self):
        cflogin = self._cflogin()
        old = os.environ.pop("LP_WRANGLER", None)
        try:
            with fake_bins(self.tmp, "ok") as fb:
                w = cflogin.wrangler()   # probes `login --help` for --device
                self.assertEqual(os.path.dirname(os.path.abspath(w[0])), fb.winbin if fb.has_exe else bins.BIN)   # wrangler.exe on Windows
                self.assertEqual(fb.log("wrangler")[0]["event"], "login_help")
                code, out, err = cflogin._run(["whoami", "--json"])
                d = cflogin._json_out(out)
                self.assertTrue(d["loggedIn"])
                self.assertEqual(d["authType"], "OAuth Token")
                self.assertEqual(d["accounts"][0]["name"], "QA Fake Account")
                self.assertEqual(d["email"], "qa@fake.test")
                p = cflogin.wrangler_config()   # signed-in machine: wrangler's own file, inside the fake dir
                self.assertTrue(p and p.startswith(fb.root), p)
                self.assertEqual(cflogin._fresh_oauth(), "fake-cf-oauth-token-for-tests-only")
                code, out, err = cflogin._run(["auth", "token", "--json"])
                self.assertEqual(cflogin._json_out(out)["token"], "fake-cf-oauth-token-for-tests-only")
        finally:
            if old is not None:
                os.environ["LP_WRANGLER"] = old

    def test_device_login_lines_match_cflogin_and_sign_in_sticks(self):
        cflogin = self._cflogin()
        with fake_bins(self.tmp, "signed_out", isolate_home=True) as fb:   # this machine may have a real wrangler sign-in in ~
            self.assertIsNone(cflogin.wrangler_config())
            self.assertFalse(json.loads(run("wrangler", "whoami", "--json").stdout)["loggedIn"])
            self.assertIn("You are not authenticated", run("wrangler", "whoami").stdout)
            p = run("wrangler", "login", "--device")
            self.assertEqual(p.returncode, 0, p.stderr)
            txt = cflogin.ANSI.sub("", p.stdout)
            u, c = cflogin.URL_RE.search(txt), cflogin.CODE_RE.search(txt)
            self.assertTrue(u and c, txt)
            self.assertTrue(cflogin._sane(u.group(0), c.group(1)), (u.group(0), c.group(1)))
            self.assertIn("Successfully logged in.", p.stdout)
            self.assertTrue(json.loads(run("wrangler", "whoami", "--json").stdout)["loggedIn"])
            self.assertTrue(cflogin.wrangler_config().startswith(fb.root))
            self.assertEqual(run("wrangler", "logout").returncode, 0)
            self.assertFalse(json.loads(run("wrangler", "whoami", "--json").stdout)["loggedIn"])
            self.assertIsNone(cflogin.wrangler_config())

    def test_login_denied(self):
        with fake_bins(self.tmp, {"wrangler_logged_in": False, "wrangler_login_denied": True}):
            p = run("wrangler", "login", "--device")
            self.assertEqual(p.returncode, 1)
            self.assertIn("Consent denied", p.stderr)
            self.assertFalse(json.loads(run("wrangler", "whoami", "--json").stdout)["loggedIn"])

    def test_pages_deploy(self):
        site = os.path.join(self.tmp, "site")
        os.makedirs(os.path.join(site, "assets"))
        for f, t in (("index.html", "<h1>hi</h1>"), ("assets/app.js", "1")):
            with open(os.path.join(site, f), "w") as fh:
                fh.write(t)
        with fake_bins(self.tmp, "ok") as fb:
            p = run("wrangler", "pages", "deploy", site, "--project-name", "my-site", "--branch", "main", "--commit-dirty=true")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("Deployment complete! Take a peek over at", p.stdout)
            self.assertIn("Uploaded 2 files", p.stdout)
            url = PAGES_RE.findall(p.stdout)[-1]
            self.assertRegex(url, r"^https://[0-9a-f]{8}\.my-site\.pages\.dev$")
            dep = fb.state()["wrangler"]["pages"][-1]
            self.assertEqual((dep["project"], sorted(dep["files"])), ("my-site", ["assets/app.js", "index.html"]))
            p = run("wrangler", "pages", "deploy", site, "--project-name", "my-site", "--branch", "Feature/X")
            self.assertIn("Deployment alias URL: https://feature-x.my-site.pages.dev", p.stdout)
            self.assertEqual([r["branch"] for r in fb.log("wrangler", "pages_deploy")], ["main", "Feature/X"])

    def test_signed_out_deploy_fails_and_api_token_in_env_works(self):
        site = os.path.join(self.tmp, "s")
        os.makedirs(site)
        open(os.path.join(site, "index.html"), "w").close()
        with fake_bins(self.tmp, {"wrangler_logged_in": False, "cf_api_token": "cf-test-token-abcdef0123456789"}) as fb:  # fake test value; lp-scan: allow
            p = run("wrangler", "pages", "deploy", site, "--project-name", "x")
            self.assertEqual(p.returncode, 1)
            self.assertIn("CLOUDFLARE_API_TOKEN", p.stderr)
            self.assertEqual(run("wrangler", "pages", "deploy", site, "--project-name", "x", env={"CLOUDFLARE_API_TOKEN": "wrong"}).returncode, 1)
            p = run("wrangler", "pages", "deploy", site, "--project-name", "x", env={"CLOUDFLARE_API_TOKEN": "cf-test-token-abcdef0123456789"})  # fake test value; lp-scan: allow
            self.assertEqual(p.returncode, 0, p.stderr)
            r = fb.log("wrangler", "pages_deploy")[-1]
            self.assertIn("CLOUDFLARE_API_TOKEN", r["secret_env"])
            self.assertFalse(r["secret_in_argv"])
            d = json.loads(run("wrangler", "whoami", "--json", env={"CLOUDFLARE_API_TOKEN": "cf-test-token-abcdef0123456789"}).stdout)  # fake test value; lp-scan: allow
            self.assertEqual(d["authType"], "User API Token")
            with open(os.path.join(fb.root, "log.jsonl")) as f:
                self.assertNotIn("cf-test-token-abcdef0123456789", f.read())

    def test_workers_deploy_from_wrangler_toml(self):
        w = os.path.join(self.tmp, "worker")
        os.makedirs(w)
        with open(os.path.join(w, "wrangler.toml"), "w") as f:
            f.write('name = "hello-api"\nmain = "src/index.js"\ncompatibility_date = "2026-12-01"\n\n[vars]\nname = "nope"\n')
        with fake_bins(self.tmp, "ok") as fb:
            p = run("wrangler", "deploy", cwd=w)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(WORKERS_RE.findall(p.stdout)[-1], "https://hello-api.qa-fake.workers.dev")
            self.assertIn("Current Version ID:", p.stdout)
            p = run("wrangler", "deploy", "--name", "other", cwd=w)
            self.assertIn("https://other.qa-fake.workers.dev", p.stdout)
            self.assertEqual(sorted(fb.state()["wrangler"]["workers"]), ["hello-api", "other"])
            self.assertEqual(run("wrangler", "delete", "--name", "other").returncode, 0)
            self.assertEqual(run("wrangler", "delete", "--name", "other").returncode, 1)
            self.assertEqual(run("wrangler", "deploy", cwd=self.tmp).returncode, 1)   # no entry point
        with fake_bins(os.path.join(self.tmp, "b"), "no_workers_subdomain"):
            p = run("wrangler", "deploy", cwd=w)
            self.assertEqual(p.returncode, 1)
            self.assertIn("workers.dev subdomain", p.stderr)

    def test_pages_project_create_and_list(self):
        with fake_bins(self.tmp, "ok"):
            p = run("wrangler", "pages", "project", "create", "proj-a", "--production-branch", "main")
            self.assertIn("Successfully created the 'proj-a' project", p.stdout)
            self.assertEqual(run("wrangler", "pages", "project", "create", "proj-a").returncode, 1)
            self.assertEqual([x["Project Name"] for x in json.loads(run("wrangler", "pages", "project", "list", "--json").stdout)], ["proj-a"])


class TestGh(Base):
    def git_repo(self, name="proj"):
        d = os.path.join(self.tmp, name)
        os.makedirs(d)
        g = ["git", "-c", "user.name=QA", "-c", "user.email=qa@fake.test", "-C", d]
        subprocess.run(["git", "init", "-q", "-b", "main", d], check=True)
        with open(os.path.join(d, "README.md"), "w") as f:
            f.write("# hi\n")
        subprocess.run(g + ["add", "README.md"], check=True)
        subprocess.run(g + ["commit", "-q", "-m", "first commit"], check=True)
        return d, g

    def test_auth_status_token_and_signed_out(self):
        with fake_bins(self.tmp, "ok"):
            p = run("gh", "auth", "status")
            self.assertEqual(p.returncode, 0)
            self.assertIn("Logged in to github.com account lpqa-fake", p.stdout)
            self.assertEqual(run("gh", "auth", "token").stdout.strip(), "gho_fakeTokenForTestsOnly0000000000000")
            self.assertRegex(run("gh", "--version").stdout, r"^gh version \d+\.\d+\.\d+")
        with fake_bins(os.path.join(self.tmp, "b"), "signed_out") as fb:
            p = run("gh", "auth", "status")
            self.assertEqual(p.returncode, 1)
            self.assertIn("You are not logged into any GitHub hosts", p.stderr)
            self.assertEqual(run("gh", "auth", "token").returncode, 1)
            self.assertEqual(run("gh", "api", "user").returncode, 4)
            p = run("gh", "auth", "status", env={"GH_TOKEN": "ghp_envtoken000000000000000000000000"})
            self.assertIn("(GH_TOKEN)", p.stdout)
            self.assertEqual(run("gh", "auth", "login", "--with-token", inp="ghp_x\n").returncode, 0)
            self.assertEqual(run("gh", "auth", "status").returncode, 0)
            self.assertNotIn("ghp_envtoken", json.dumps(fb.log()))

    def test_lp_remix_gh_helpers(self):
        from lp import remix
        with fake_bins(self.tmp, {"gh_repos": {"octo/tool": {"license": "MIT", "description": "a tool"}}}) as fb:
            if IS_WIN and not fb.has_exe:
                self.skipTest("lp/remix.py runs ['gh', ...] without a shell: needs gh.exe (no distlib launcher here)")
            self.assertEqual(remix.gh_login(), "lpqa-fake")
            m = remix.repo_meta("octo", "tool")
            self.assertEqual((m["repo"], m["default_branch"], m["private"], m["description"]), ("octo/tool", "main", False, "a tool"))
            self.assertEqual(m["licence"], remix.licence("MIT"))
            p = run("gh", "api", "-X", "POST", "repos/octo/tool/forks", "-F", "default_branch_only=true")
            self.assertEqual(json.loads(p.stdout)["full_name"], "lpqa-fake/tool")
            self.assertEqual(run("gh", "api", "repos/lpqa-fake/tool", "--jq", ".full_name").stdout.strip(), "lpqa-fake/tool")
            self.assertEqual(run("gh", "api", "repos/octo/tool", "--jq", ".forks_count").stdout.strip(), "1")

    def test_api_errors_follow_fakegh_conventions(self):
        with fake_bins(self.tmp, "ok"):
            p = run("gh", "api", "repos/nobody/nothing")
            self.assertEqual(p.returncode, 1)
            self.assertIn("gh: Not Found (HTTP 404)", p.stderr)
            self.assertEqual(json.loads(p.stdout)["message"], "Not Found")
            p = run("gh", "api", "--include", "user")
            self.assertTrue(p.stdout.startswith("HTTP/2.0 200 OK\n"), p.stdout[:40])   # text mode: \r\n read as \n
            self.assertEqual(json.loads(p.stdout.split("\n\n", 1)[1])["login"], "lpqa-fake")

    def test_api_hands_unknown_routes_to_fakegh(self):
        st = os.path.join(self.tmp, "fakegh.json")
        with open(st, "w") as f:
            json.dump({"owner": "acme-owner", "users": ["dev1"], "repos": {"acme/app": {"private": True, "collaborators": {},
                                                                                      "invitations": [], "owner_type": "Organization"}}}, f)
        with fake_bins(self.tmp, "ok"):
            env = {"FAKEGH_STATE": st, "FAKEGH_AS": "acme-owner"}
            # fakegh.py always answers in `gh api --include` form (lp's invite code passes --include)
            p = run("gh", "api", "--include", "-X", "PUT", "repos/acme/app/collaborators/dev1", "-f", "permission=push", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(p.stdout.startswith("HTTP/2.0 201 Created"))
            self.assertEqual(json.loads(p.stdout.split("\n\n", 1)[1])["invitee"]["login"], "dev1")
            p = run("gh", "api", "--include", "repos/acme/app/invitations", env=env)
            self.assertEqual(len(json.loads(p.stdout.split("\n\n", 1)[1])), 1)
            p = run("gh", "api", "--include", "repos/acme/nothing", env=env)
            self.assertEqual(p.returncode, 1)
            self.assertIn("(HTTP 404)", p.stderr)

    def test_repo_create_source_push_view_clone(self):
        d, g = self.git_repo()
        with fake_bins(self.tmp, "ok") as fb:
            p = run("gh", "repo", "create", "site", "--source", d, "--push")
            self.assertEqual(p.returncode, 1)
            self.assertIn("--public, --private, or --internal required", p.stderr)
            p = run("gh", "repo", "create", "site", "--private", "--source", d, "--remote", "origin", "--push")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout.strip(), "https://github.com/lpqa-fake/site")
            self.assertEqual(fb.remote_log("lpqa-fake", "site"), ["first commit"])
            self.assertEqual(fb.remote_files("lpqa-fake", "site"), ["README.md"])
            self.assertEqual(run("git", "-C", d, "config", "--get", "remote.origin.url").stdout.strip(), "https://github.com/lpqa-fake/site.git")
            self.assertIn("Name already exists", run("gh", "repo", "create", "site", "--private").stderr)
            v = json.loads(run("gh", "repo", "view", "lpqa-fake/site", "--json", "nameWithOwner,isPrivate,defaultBranchRef,url").stdout)
            self.assertEqual(v, {"nameWithOwner": "lpqa-fake/site", "isPrivate": True, "defaultBranchRef": {"name": "main"},
                                 "url": "https://github.com/lpqa-fake/site"})
            self.assertEqual(run("gh", "repo", "view", "--json", "name", "--jq", ".name", cwd=d).stdout.strip(), "site")
            self.assertIn("Unknown JSON field", run("gh", "repo", "view", "site", "--json", "bogus").stderr)
            self.assertIn("Could not resolve to a Repository", run("gh", "repo", "view", "lpqa-fake/none").stderr)
            # a plain git push to the github.com URL lands in the same bare repo (the git remote helper)
            with open(os.path.join(d, "b.txt"), "w") as f:
                f.write("b")
            subprocess.run(g + ["add", "b.txt"], check=True)
            subprocess.run(g + ["commit", "-q", "-m", "second"], check=True)
            self.assertEqual(run("git", "-C", d, "push", "-q", "https://github.com/lpqa-fake/site", "HEAD:main").returncode, 0)
            self.assertEqual(fb.remote_log("lpqa-fake", "site"), ["second", "first commit"])
            dest = os.path.join(self.tmp, "clone")
            p = run("gh", "repo", "clone", "lpqa-fake/site", dest, "--", "--depth", "1")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(os.path.isfile(os.path.join(dest, "b.txt")))
            self.assertEqual([x["name"] for x in json.loads(run("gh", "repo", "list", "--json", "name").stdout)], ["site"])
            self.assertIn("cannot create a repository for someone-else", run("gh", "repo", "create", "someone-else/x", "--public").stderr)
            self.assertEqual(run("gh", "repo", "create", "lpqa-org/team", "--public").returncode, 0)
            self.assertEqual(run("gh", "repo", "delete", "lpqa-fake/site").returncode, 1)   # --yes needed
            self.assertEqual(run("gh", "repo", "delete", "lpqa-fake/site", "--yes").returncode, 0)
            self.assertFalse(os.path.exists(fb.remote("lpqa-fake", "site")))
            events = [r["event"] for r in fb.log("gh")]
            self.assertIn("repo_created", events)

    def test_api_create_repo_and_ssh_url_remote(self):
        d, g = self.git_repo("p2")
        with fake_bins(self.tmp, "ok") as fb:
            p = run("gh", "api", "-X", "POST", "user/repos", "-f", "name=api-made", "-F", "private=true")
            self.assertEqual(p.returncode, 0, p.stderr)
            r = json.loads(p.stdout)
            self.assertEqual((r["full_name"], r["private"], r["clone_url"]), ("lpqa-fake/api-made", True, "https://github.com/lpqa-fake/api-made.git"))
            self.assertEqual(run("gh", "api", "-X", "POST", "user/repos", "-f", "name=api-made").returncode, 1)
            self.assertEqual(run("git", "-C", d, "push", "-q", "git@github.com:lpqa-fake/api-made.git", "HEAD:main").returncode, 0)
            self.assertEqual(fb.remote_log("lpqa-fake", "api-made"), ["first commit"])

    def test_create_remote_helper(self):
        with fake_bins(self.tmp, "ok") as fb:
            p = fb.create_remote("lpqa-fake", "pre", private=True)
            self.assertTrue(os.path.isdir(p))
            self.assertEqual(fb.remote_log("lpqa-fake", "pre"), [])
            self.assertTrue(json.loads(run("gh", "repo", "view", "lpqa-fake/pre", "--json", "isPrivate").stdout)["isPrivate"])


    def test_api_usage_errors_are_gh_messages_not_tracebacks(self):
        with fake_bins(self.tmp, "ok"):
            p = run("gh", "api", "-X", "POST", "user/repos", "-f", "name")
            self.assertEqual(p.returncode, 1)
            self.assertIn("field \"name\" requires a value separated by an '=' sign", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            p = run("gh", "api", "user", "-F")
            self.assertEqual(p.returncode, 1)
            self.assertIn("flag needs an argument: 'F' in -F", p.stderr)
            self.assertNotIn("Traceback", p.stderr)

    def test_unsupported_jq_fails_loudly(self):
        with fake_bins(self.tmp, {"gh_repos": {"lpqa-fake/a": {}}}):
            for expr in (".[] | select(.x)", "map(.name)", ".login | length", "keys"):
                p = run("gh", "api", "user", "--jq", expr)
                self.assertNotEqual(p.returncode, 0, expr)
                self.assertEqual(p.stdout, "", expr)
                self.assertIn("outside what this fake supports", p.stderr)
            p = run("gh", "repo", "view", "lpqa-fake/a", "--json", "name", "--jq", ".name | ascii_upcase")
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(run("gh", "repo", "list", "--json", "name", "--jq", ".[].name").stdout.strip(), "a")
            for expr in (".", ".login", ".[0]", ".a[].b", ".[].name"):
                self.assertEqual(run("gh", "api", "user", "--jq", expr).returncode, 0, expr)


class TestSecrets(Base):
    """Tokens are cut out of log.jsonl wherever they sit inside an argument, and flagged with secret_in_argv."""

    def test_tokens_inside_longer_arguments(self):
        tok = "ghp_abcdefSECRET1234567890abcdef"
        with fake_bins(self.tmp, "ok") as fb:
            run("gh", "api", "user", "-H", "Authorization: token " + tok)
            run("gh", "repo", "clone", "lpqa-fake/site", "https://x-access-token:%s@github.com/x" % tok, cwd=self.tmp)
            run("gh", "api", "user", "--hostname=github.com", "-H", "X-T: Bearer github_pat_11AAAA_secretsecret")
            with open(os.path.join(fb.root, "log.jsonl"), encoding="utf-8") as f:
                raw = f.read()
            self.assertNotIn(tok, raw)
            self.assertNotIn("ghp_", raw)
            self.assertNotIn("github_pat_", raw)
            recs = fb.log("gh")
            self.assertTrue(all(r["secret_in_argv"] for r in recs), recs)
            self.assertEqual(recs[0]["argv"], ["api", "user", "-H", "Authorization: token <redacted>"])
            self.assertIn("https://x-access-token:<redacted>@github.com/x", recs[1]["argv"])
            # an env secret value embedded in a longer argument is cut out too
            env_tok = "plain-env-secret-value-42"
            run("gh", "api", "user", "-H", "Authorization: Bearer " + env_tok, env={"GH_TOKEN": env_tok})
            r = fb.log("gh")[-1]
            self.assertTrue(r["secret_in_argv"])
            self.assertNotIn(env_tok, json.dumps(r))
            self.assertIn("GH_TOKEN", r["secret_env"])
            # a clean call is not flagged
            run("gh", "api", "user")
            self.assertFalse(fb.log("gh")[-1]["secret_in_argv"])

    def test_host_header_secret_on_argv_is_redacted(self):
        up = Upstream()
        try:
            with fake_bins(self.tmp, "ok") as fb:
                secret = "hostsecret-on-argv-1a2b3c"  # fake test value; lp-scan: allow
                p, logp = self.bg(["cloudflared", "tunnel", "--url", "http://127.0.0.1:%d" % up.port, "--http-host-header", secret],
                                  "cf.log")
                url = QUICK_RE.search(wait_for(logp, "Registered tunnel connection", p)).group(0)
                self.assertEqual(fetch(fb.resolve(url) + "/v1/health")[0], 200)
                self.assertEqual(up.seen[-1]["host"], secret)
                p2, logp2 = self.bg(["cloudflared", "tunnel", "--url", "http://127.0.0.1:%d" % up.port,
                                     "--http-host-header=" + secret], "cf2.log")
                wait_for(logp2, "Registered tunnel connection", p2)
                # the env form: its value inside some other argument is cut out as well
                run("cloudflared", "--version", "x" + secret, env={"TUNNEL_HTTP_HOST_HEADER": secret})
                for name in ("log.jsonl", "state.json"):
                    with open(os.path.join(fb.root, name), encoding="utf-8") as f:
                        self.assertNotIn(secret, f.read(), name)
                q = fb.log("cloudflared", "quick_tunnel")
                self.assertEqual([r["secret_in_argv"] for r in q], [True, True])
                self.assertIn("--http-host-header=<redacted>", q[1]["argv"])
                self.assertTrue(fb.log("cloudflared", "version")[-1]["secret_in_argv"])
        finally:
            up.close()


class TestCleanup(Base):
    @unittest.skipIf(IS_WIN, "SIGKILL")
    def test_killed_tunnel_leaves_no_stale_pid_and_no_stall(self):
        import signal as sg
        with fake_bins(self.tmp, "ok") as fb:
            p, logp = self.bg(["cloudflared", "tunnel", "--url", "http://127.0.0.1:9"], "cf.log")
            wait_for(logp, "Registered tunnel connection", p)
            self.assertIn(p.pid, fb.state()["pids"])
            os.kill(p.pid, sg.SIGKILL)   # how lp kills tunnels
            p.wait(5)
            # a recorded pid that now names some other process (pid reuse): a process this test owns, with a wrong start time
            other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            self.procs.append(other)
            fb._update(lambda st: (st["pids"].append(other.pid),
                                   st["procs"].__setitem__(str(other.pid), {"ident": "ps:not this process", "tool": "cloudflared"})))
            t0 = time.time()
            fb.stop_all()
            self.assertLess(time.time() - t0, 2.0)
            self.assertIsNone(other.poll(), "stop_all signalled a process the fakes did not start")
            st = fb.state()
            self.assertEqual(st["pids"], [])
            self.assertEqual(st["procs"], {})
            self.assertEqual(st["cloudflared"]["live"], {})

    def test_live_tunnel_is_stopped_on_exit(self):
        with fake_bins(self.tmp, "ok") as fb:
            p, logp = self.bg(["cloudflared", "tunnel", "--url", "http://127.0.0.1:9"], "cf.log")
            wait_for(logp, "Registered tunnel connection", p)
            self.assertTrue(fb.state()["procs"][str(p.pid)]["ident"])
            t0 = time.time()
        self.assertIsNotNone(p.wait(10))
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(fb.state()["pids"], [])

    def test_set_and_create_remote_do_not_lose_tunnel_entries(self):
        """fb.set / fb.create_remote take the fakes' state lock: hammering them while tunnels start never drops live/pids."""
        with fake_bins(self.tmp, "ok") as fb:
            stop = threading.Event()

            def hammer():
                n = 0
                while not stop.is_set():
                    fb.set(cf_email="qa%d@fake.test" % n)
                    n += 1
            th = threading.Thread(target=hammer)
            th.start()
            try:
                ps = [self.bg(["cloudflared", "tunnel", "--url", "http://127.0.0.1:9"], "cf%d.log" % i) for i in range(4)]
                urls = [QUICK_RE.search(wait_for(lp_, "Registered tunnel connection", p)).group(0) for p, lp_ in ps]
                fb.create_remote("lpqa-fake", "during")
            finally:
                stop.set()
                th.join()
            for u in urls:
                self.assertTrue(fb.resolve(u, wait=2))
            self.assertEqual(sorted(fb.state()["pids"]), sorted(p.pid for p, _ in ps))
            self.assertIn("lpqa-fake/during", fb.state()["gh"]["repos"])


if __name__ == "__main__":
    unittest.main()
