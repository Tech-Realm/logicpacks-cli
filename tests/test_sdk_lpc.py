"""The lpc part of the Python SDK (local-first): lpc.open, lpc.gpu.rent, lpc.deploy(target=), lpc.push, lpc.share, lpc.gen, lpc.ai,
lpc.connections, lpc.status. Mock mode for the shapes, and the real fallbacks with fakes for what costs money or needs an account:
a fake lpws (a Python script) for lpc.open, a local bare git repo for lpc.push, local HTTP servers for the API check and a local
OpenAI-compatible model. LPC_TEST_LPWS=/path/to/lpws also runs lpc.open against the real binary (ready time measured)."""
import base64
import http.server
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
import urllib.request
from contextlib import redirect_stdout
from unittest import mock as um

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
SECRET = "sk-test-SECRETVALUE-1234567890abcdef"  # lp-scan: allow (made-up test value)


def q(fn, *a, **kw):
    with redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def _closed_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Base(unittest.TestCase):
    MOCK = True

    def setUp(self):
        import logicpacks as lpc
        self.lpc = lpc
        self.home = tempfile.mkdtemp(prefix="lpc-home-")
        # the LogicPacks API on a closed 127.0.0.1 port: no test here may reach api.logicpacks.io (tests/conftest.py's guard)
        dead = "http://127.0.0.1:%d" % _closed_port()
        self.env = um.patch.dict(os.environ, {"LP_HOME": self.home, "LP_NO_UPDATE_CHECK": "1", "LPC_NO_BROWSER": "1",
                                              "LP_REGISTRY": dead, "LPC_API_BASE": dead, "LP_AI_URL": dead + "/ai/v1",
                                              "LP_GATEWAY": dead})
        self.env.start()
        os.environ.pop("LOGICPACKS_API", None)
        os.environ.pop("LOGICPACKS_API_KEY", None)
        lpc.mock(self.MOCK)
        from logicpacks import _lpc
        _lpc._API.update(at=0.0, up=None)
        self.cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="lpc-work-")
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self.cwd)
        self.lpc.mock(False)
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)


# ------------------------------------------------------------------ mock mode: every new call, both with and without the API
class MockLpcTest(Base):
    def test_names(self):
        for n in ("open", "stop", "running", "push", "share", "gen", "ai", "connections", "status", "NotYet"):
            self.assertTrue(hasattr(self.lpc, n), n)
        self.assertTrue(callable(self.lpc.connections))
        self.assertTrue(callable(self.lpc.gpu.rent))

    def test_open_reuse_stop(self):
        ws = self.lpc.open(".")
        self.assertEqual(ws.kind, "code")
        self.assertTrue(ws.url.startswith("http://127.0.0.1:"))
        self.assertFalse(ws.reused)
        self.assertTrue(self.lpc.open(".").reused)
        c = self.lpc.open(".", kind="creative")
        self.assertNotEqual(c.port, ws.port)
        self.assertEqual(len(self.lpc.running()), 2)
        self.assertEqual(sorted(self.lpc.stop(".")["stopped"]), ["code", "creative"])
        with self.assertRaises(self.lpc.Error):
            self.lpc.open(".", kind="blender")
        with self.assertRaises(self.lpc.Error):
            self.lpc.open("no-such-folder")

    def test_gpu_rent_credits_and_own(self):
        with self.assertRaises(self.lpc.Error) as e:           # credits need a cap
            self.lpc.gpu.rent("RTX4090")
        self.assertIn("max_usd", str(e.exception))
        s = q(self.lpc.gpu.rent, "RTX4090", max_usd=2)
        self.assertEqual(s.gpu, "RTX 4090")
        self.assertEqual(s.provider, "logicpacks credits")
        self.assertEqual(q(s.run, "nvidia-smi"), 0)
        self.assertEqual(q(s.stop)["state"], "stopped")
        self.lpc.mock(True, api=False)                         # no API: own account
        d = self.lpc.gpu.rent("4090", minutes=30, max_usd=0.3, dry_run=True)
        self.assertEqual(d["provider"], "vast (your account)")
        self.assertLessEqual(d["worst_case_usd"], 0.3)
        with q(self.lpc.gpu.rent, "4090", minutes=10) as s:
            self.assertIn("your account", s.provider)
            self.assertIsInstance(s.cost, float)
            self.assertIn("ssh", q(s.ssh))
        self.assertTrue(s.stopped)

    def test_gen_routes(self):
        self.lpc.mock(True, api=False)
        with self.assertRaises(self.lpc.Error) as e:
            self.lpc.gen.image("a fox")
        self.assertIn("Nothing was made", str(e.exception))
        q(self.lpc.keys.add_own, "openai")
        img = self.lpc.gen.image("a fox", out="fox.png")
        self.assertIn("openai", img.paid_by)
        self.assertTrue(os.path.getsize("fox.png") > 0)
        self.assertIn("openai", self.lpc.gen.how()["image"])
        with self.assertRaises(self.lpc.Error):                # OpenAI keys make no video here, and no API: nothing pays
            self.lpc.gen.video("waves")
        q(self.lpc.keys.add_own, "replicate")
        v = self.lpc.gen.video("waves", seconds=3, out="w.mp4")
        self.assertIn("replicate", v.paid_by)
        self.assertEqual(self.lpc.gen.image("x", model="replicate/black-forest-labs/flux-schnell", dry_run=True)["paid_by"], "your replicate key")
        with self.assertRaises(self.lpc.Error):
            self.lpc.gen.image("x", pay="credits")

    def test_gen_credits_when_api_answers(self):
        img = q(self.lpc.gen.image, "a boat", size="smallest")
        self.assertEqual(img.paid_by, "LogicPacks credits")
        v = q(self.lpc.gen.video, "waves", seconds=2)
        self.assertEqual(v.paid_by, "LogicPacks credits")
        with self.assertRaises(self.lpc.Error):
            self.lpc.gen.image("x", pay="own")

    def test_ai_chat_own_and_credits(self):
        r = q(self.lpc.ai.chat, "hi")                          # no own key, API answers: credits (the mock gateway)
        self.assertEqual(r.paid_by, "LogicPacks credits")
        self.lpc.mock(True, api=False)
        with self.assertRaises(self.lpc.Error) as e:
            self.lpc.ai.chat("hi")
        self.assertIn("No model to ask", str(e.exception))
        with self.assertRaises(self.lpc.Error):
            self.lpc.ai.chat("hi", model="smarter")            # a LogicPacks model while the API is down
        q(self.lpc.keys.add_own, "openai")
        r = q(self.lpc.ai.chat, "hello there")
        self.assertEqual(r.paid_by, "your own key")
        self.assertEqual(r.model, "own:openai/gpt-5-mini")    # PREFER picks it among what the key lists
        self.assertIn("hello there", r)
        self.assertEqual(r.charged_usd, 0)
        self.assertEqual(self.lpc.ai.chat("x", dry_run=True)["paid_by"], "your own key")
        self.assertEqual([m["pays"] for m in self.lpc.ai.models()], ["your openai key"] * 2)
        self.assertEqual(self.lpc.ai.status()["chat_goes_to"], "your own key")
        out = io.StringIO()
        with redirect_stdout(out):
            self.lpc.ai.chat("stream me")
        self.assertIn("stream me", out.getvalue())

    def test_connections_share_push_status(self):
        t = self.lpc.connections()
        self.assertEqual([r["name"] for r in t][:3], ["cloudflare", "github", "vast (GPUs)"])
        self.assertEqual(list(t.columns), ["name", "connected", "account", "how"])
        self.assertEqual(self.lpc.share(".", role="dev")["mode"], "named")
        self.lpc.mock(True, api=False)
        s = self.lpc.share(".")
        self.assertEqual(s["mode"], "quick")
        self.assertIn("quick tunnel", s["note"])
        self.assertEqual(self.lpc.share(".", domain="app.example.com")["mode"], "domain")
        with self.assertRaises(self.lpc.Error):
            self.lpc.share(".", role="owner")
        p = self.lpc.push(".", repo="me/site")
        self.assertTrue(p["created"])
        self.assertFalse(self.lpc.push(".", repo="me/site")["created"])
        st = self.lpc.status()
        self.assertEqual(st["api"], "does not answer")
        self.assertEqual(st["credits"], "off")
        self.assertFalse(self.lpc.connections()[-1]["connected"])

    def test_deploy_target(self):
        os.makedirs("site")
        open("site/index.html", "w").write("<h1>hi</h1>")
        self.assertIn("mock.logicpacks.invalid", q(self.lpc.deploy, "site").url)      # API answers: LogicPacks, as before
        d = q(self.lpc.deploy, "site", target="cloudflare")
        self.assertEqual(d["target"], "cloudflare")
        self.lpc.mock(True, api=False)
        self.assertEqual(q(self.lpc.deploy, "site")["target"], "cloudflare")
        with self.assertRaises(self.lpc.Error):
            self.lpc.deploy("site", target="netlify")


# ------------------------------------------------------------------ the real fallbacks (no mock), with fakes for money and accounts
FAKE_LPWS = textwrap.dedent('''\
    #!%s
    import http.server, sys
    a = sys.argv[1:]
    def arg(k):
        return a[a.index(k) + 1] if k in a else None
    if a[0] == "pair":
        print("tok-" + "x" * 20)
        sys.exit(0)
    if a[0] == "serve":
        assert arg("--host") == "127.0.0.1", "binds 127.0.0.1 only"
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b"lpws fake " + (arg("--root") or arg("--dir")).encode())
            def log_message(self, *x):
                pass
        class S(http.server.HTTPServer):
            def server_bind(self):   # no socket.getfqdn() reverse lookup (slow on macOS CI)
                import socketserver
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]
        S(("127.0.0.1", int(arg("--port"))), H).serve_forever()
    ''') % sys.executable


class _Serve:
    """A local HTTP server for one test: routes {path: (status, body or callable(handler, body) -> (status, body))}."""

    def __init__(self, routes):
        outer = self
        self.seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.seen.append((self.command, self.path, dict(self.headers), body))
                st, out = routes.get(self.path, (404, b"{}"))
                if callable(out):
                    st, out = out(self, body)
                out = out if isinstance(out, bytes) else json.dumps(out).encode()
                self.send_response(st)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = _go

            def log_message(self, *x):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class RealFallbackTest(Base):
    MOCK = False

    # ---- the API check
    def test_api_up_detects_and_can_be_forced(self):
        from logicpacks import _lpc
        s = _Serve({"/v1/health": (200, {"ok": True})})
        try:
            with um.patch.dict(os.environ, {"LP_REGISTRY": s.url}):
                self.assertTrue(_lpc.api_up(fresh=True))
                os.environ["LOGICPACKS_API"] = "off"
                self.assertFalse(_lpc.api_up(fresh=True))
                os.environ["LOGICPACKS_API"] = "on"
                self.assertTrue(_lpc.api_up(fresh=True))
                os.environ.pop("LOGICPACKS_API")
        finally:
            s.close()
        with um.patch.dict(os.environ, {"LP_REGISTRY": s.url}):        # closed: down, within the 2 s budget
            t = time.time()
            self.assertFalse(_lpc.api_up(fresh=True))
            self.assertLess(time.time() - t, 3)
            self.assertEqual(self.lpc.status()["credits"], "off")

    # ---- lpc.open with a fake lpws, and the NotYet parts
    def _fake_lpws(self, name="lpws"):
        if os.name == "nt":
            self.skipTest("the fake lpws is a script with a #! line")
        d = os.path.join(self.home, "fakebin")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        with open(p, "w") as f:
            f.write(FAKE_LPWS)
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        return p

    def test_open_starts_reuses_and_stops_the_server(self):
        os.environ["LPC_BIN_DIR"] = os.path.dirname(self._fake_lpws())     # lpc's own server registry runs it (lp/lpc/servers.py)
        os.makedirs("proj")
        ws = self.lpc.open("proj")
        try:
            self.assertEqual(ws.via, "lpc")
            self.assertFalse(ws.reused)
            self.assertRegex(ws.url, r"/pair#token=[A-Za-z0-9_-]{8,}$")   # lpc writes the pair token itself (lp/lpc/fast.py, auth.json)
            body = urllib.request.urlopen(ws.url.split("#")[0], timeout=5).read()
            self.assertIn(os.path.realpath("proj").encode(), body)
            again = self.lpc.open("proj")
            self.assertTrue(again.reused)
            self.assertEqual(again.port, ws.port)
            self.assertEqual(len(self.lpc.running()), 1)
        finally:
            self.assertEqual(ws.stop()["stopped"], ["code"])
        time.sleep(0.2)
        with self.assertRaises(Exception):
            urllib.request.urlopen("http://127.0.0.1:%d/" % ws.port, timeout=1)
        self.assertEqual(len(self.lpc.running()), 0)

    def test_creative_runs_m70_until_lpc_registers_it(self):
        os.environ["LPC_M70"] = self._fake_lpws("m70")
        os.environ["LPC_BIN_DIR"] = os.path.join(self.home, "empty-bin")
        os.makedirs("art")
        ws = self.lpc.open("art", kind="creative")
        try:
            self.assertEqual(ws.via, "sdk")
            self.assertTrue(ws.url.endswith("/"))
            self.assertIn(b"lpws fake", urllib.request.urlopen(ws.url, timeout=5).read())
            self.assertTrue(self.lpc.open("art", kind="creative").reused)
        finally:
            self.assertEqual(ws.stop()["stopped"], ["creative"])

    def test_open_without_binary_says_so_and_share_not_yet(self):
        empty = os.path.join(self.home, "empty-bin")
        os.makedirs(empty)
        os.environ["LPC_BIN_DIR"] = empty                 # no download: LPC_BIN_DIR without lpws in it
        with self.assertRaises(self.lpc.Error) as e:
            self.lpc.open(".")
        self.assertIn("lpws", str(e.exception))
        os.environ.pop("LPC_M70", None)
        with um.patch("shutil.which", return_value=None):
            with self.assertRaises(self.lpc.NotYet):
                self.lpc.open(".", kind="creative")
        with self.assertRaises(self.lpc.Error) as e:      # lp.lpc.share is in the package now (M7): it needs lpws too
            self.lpc.share(".")
        self.assertIn("lpws", str(e.exception))

    def test_lpc_modules_are_used_when_present(self):
        calls = []
        hub = types.ModuleType("lp.lpc.hub")
        hub.open = lambda root, kind="code", browser=False: calls.append((root, kind)) or {"url": "http://127.0.0.1:1/x", "port": 1, "reused": False}
        hub.stop = lambda root, kind=None: {"stopped": [kind or "code"]}
        share = types.ModuleType("lp.lpc.share")
        stopped = []
        share.share = lambda root, role="viewer", domain=None: {"url": "https://x.example", "mode": "quick", "role": role,
                                                                "stop": lambda: stopped.append(1)}
        pkg = types.ModuleType("lp.lpc")
        pkg.__path__ = []
        with um.patch.dict(sys.modules, {"lp.lpc": pkg, "lp.lpc.hub": hub, "lp.lpc.share": share}):
            ws = self.lpc.open(".", kind="hub")
            self.assertEqual(ws.via, "lpc")
            self.assertEqual(calls[0][1], "hub")
            self.assertEqual(ws.stop()["stopped"], ["hub"])
            s = self.lpc.share(".", role="dev")
            self.assertEqual(s["mode"], "quick")
            self.assertNotIn("stop", repr(s._repr_html_() if hasattr(s, "_repr_html_") else s))
            s.stop()
            self.assertEqual(stopped, [1])

    def test_account_contract_routes_own_vs_credits(self):
        """lp.lpc.account.credentials(feature) (release-window/lpc-account.md) decides own vs credits when it is in the package."""
        routes = {}
        acct = types.ModuleType("lp.lpc.account")

        def credentials(feature):
            r = routes.get(feature, "none")
            return types.SimpleNamespace(route=r, why="Sign in with lpc login to use LogicPacks credits." if r == "none" else None,
                                         signed_in=r == "credits", api=True if r == "credits" else None, credits_left=None)
        acct.credentials = credentials
        pkg = types.ModuleType("lp.lpc")
        pkg.__path__ = []
        with um.patch.dict(sys.modules, {"lp.lpc": pkg, "lp.lpc.account": acct}), \
                um.patch("logicpacks.gpu._own_vast", return_value=True), um.patch("logicpacks.gen._own_have", return_value=[]), \
                um.patch("logicpacks.ai._own_models", return_value=[]), um.patch("logicpacks.ai._local_models", return_value=[]):
            with self.assertRaises(self.lpc.Error) as e:        # route none: its sentence, even with a Vast key the contract did not pick
                self.lpc.gpu.rent("4090")
            self.assertIn("lpc login", str(e.exception))
            with self.assertRaises(self.lpc.Error) as e:
                self.lpc.gen.image("x")
            self.assertIn("lpc login", str(e.exception))
            with self.assertRaises(self.lpc.Error) as e:
                self.lpc.ai.chat("x")
            self.assertIn("lpc login", str(e.exception))
            routes.update(gpu="credits", image="credits", chat="credits", deploy="credits")
            self.assertEqual(self.lpc.gpu._route("auto"), "credits")
            self.assertEqual(self.lpc.gen._pick("image", "auto", None)[0], "credits")
            self.assertEqual(self.lpc.ai._pick(None)[0], "credits")
            self.assertEqual(self.lpc.deploy._target(None, False), "logicpacks")
            routes.update(gpu="own", deploy="own")
            self.assertEqual(self.lpc.gpu._route("auto"), "own")
            self.assertEqual(self.lpc.deploy._target(None, False), "cloudflare")

    def test_other_milestones_modules_are_wrapped(self):
        """M5 lp.gpurent, M6 lp.ship + lp.conn, M7 lp.lpc.share with the shapes they have on their branches (fakes here)."""
        calls = []
        sess, keys, recs = (types.ModuleType("lp.gpurent." + n) for n in ("session", "keys", "records"))
        gp = types.ModuleType("lp.gpurent")
        gp.__path__ = []
        sess.start = lambda gpu, **kw: calls.append(("start", gpu, kw)) or {"id": "g1", "gpu": "RTX 4090", "provider": "vast", "dph": 0.3,
                                                                           "conn": {"host": "h"}}
        sess.stop = lambda rec, reason=None, out=None: calls.append(("stop", rec["id"])) or dict(rec, state="destroyed")
        keys.run = lambda conn, rid, cmd, timeout=60: subprocess.CompletedProcess([], 0, "ran %s\n" % cmd, "")
        keys.interactive_argv = lambda conn, rid: ["ssh", "-t", "root@h"]
        recs.load = lambda rid: {"id": rid}
        recs.cost = lambda rec: 0.05
        ship = types.ModuleType("lp.ship")
        ship.deploy = lambda root, name=None, branch=None, out=None: calls.append(("deploy", name)) or {"url": "https://x.pages.dev",
                                                                                                       "kind": "worker", "verified": True}
        ship.push = lambda root, name=None, private=None, message=None, yes=False, out=None: calls.append(("push", name, private)) or {
            "url": "https://github.com/me/site", "remote": "https://github.com/me/site.git", "branch": "main", "commit": "a" * 40, "created": True}
        conn = types.ModuleType("lp.conn")
        conn.ls = lambda: [{"name": "cloudflare", "connected": True, "how": "wrangler", "account": "Me", "hint": "cf...9999"},
                           {"name": "github", "connected": True, "how": "gh", "login": "me", "hint": SECRET[-6:]}]
        shm = types.ModuleType("lp.lpc.share")

        class Share:
            url, mode, note, links, folder = "https://a.trycloudflare.com", "quick", "temporary", {"viewer": "https://a/i/1"}, "/x"

            def stop(self):
                calls.append(("share-stop",))
        shm.share = lambda path, role="viewer", domain=None: Share()
        pkg = types.ModuleType("lp.lpc")
        pkg.__path__ = []
        from lp.machine import store
        cfg = dict(store.config(), allow_rent=True)
        with um.patch.dict(sys.modules, {"lp.gpurent": gp, "lp.gpurent.session": sess, "lp.gpurent.keys": keys, "lp.gpurent.records": recs,
                                         "lp.ship": ship, "lp.conn": conn, "lp.lpc.share": shm}), \
                um.patch("logicpacks._lpc.route", return_value=("own", None)), um.patch.object(store, "config", return_value=cfg):
            s = q(self.lpc.gpu.rent, "RTX4090", minutes=20, max_usd=0.2)
            self.assertEqual(calls[0][0], "start")
            self.assertTrue(calls[0][2]["yes"] and not calls[0][2]["attach"])
            self.assertAlmostEqual(calls[0][2]["max_price"], 0.6)
            self.assertEqual(q(s.run, "nvidia-smi"), 0)
            self.assertEqual(s.ssh_argv(), ["ssh", "-t", "root@h"])
            self.assertEqual(s.cost, 0.05)
            self.assertEqual(q(s.stop)["cost"], 0.05)
            os.makedirs("site")
            open("site/index.html", "w").write("hi")
            d = q(self.lpc.deploy, "site", target="cloudflare")
            self.assertEqual((d.url, d["kind"]), ("https://x.pages.dev", "worker"))
            p = q(self.lpc.push, "site", repo="site")
            self.assertEqual(p["commit"], "a" * 12)
            self.assertEqual(calls[-1], ("push", "site", True))
            t = self.lpc.connections()
            self.assertEqual([r["account"] for r in t[:2]], ["Me", "me"])
            self.assertNotIn(SECRET[-6:], repr(t) + t._repr_html_())
            sh = self.lpc.share(".")
            self.assertEqual((sh["url"], sh["mode"], sh["role"]), ("https://a.trycloudflare.com", "quick", "viewer"))
            sh.stop()
            self.assertEqual(calls[-1], ("share-stop",))

    # ---- lpc.push to a local bare repo (real git)
    def _git_ok(self):
        if not shutil.which("git"):
            self.skipTest("no git")

    def test_push_to_a_git_url(self):
        self._git_ok()
        bare = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        os.makedirs("app")
        open("app/main.py", "w").write("print('hi')\n")
        env = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}
        with um.patch.dict(os.environ, env):
            r = self.lpc.push("app", repo=bare, message="first")
            self.assertTrue(r["committed"])
            self.assertEqual(r["branch"], "main")
            log = subprocess.run(["git", "--git-dir", bare, "log", "--format=%s", "main"], capture_output=True, text=True).stdout
            self.assertEqual(log.strip(), "first")
            r2 = self.lpc.push("app")                        # nothing new: pushes, commits nothing
            self.assertFalse(r2["committed"])
            open("app/.env", "w").write("TOKEN=%s\n" % SECRET)
            with self.assertRaises(self.lpc.Error) as e:
                self.lpc.push("app")
            self.assertIn(".env", str(e.exception))
            self.assertNotIn(SECRET, str(e.exception))
            st = subprocess.run(["git", "status", "--porcelain"], cwd="app", capture_output=True, text=True).stdout
            self.assertIn("?? .env", st)                     # nothing was staged or committed
            open("app/.gitignore", "w").write(".env\n")
            self.assertTrue(self.lpc.push("app", message="ignore env")["committed"])
            files = subprocess.run(["git", "--git-dir", bare, "ls-tree", "-r", "--name-only", "main"], capture_output=True, text=True).stdout
            self.assertNotIn(".env\n", files)
            with self.assertRaises(self.lpc.Error):        # a different URL than origin
                self.lpc.push("app", repo=os.path.join(self.tmp, "other.git"))

    def test_push_makes_a_github_repo_with_gh(self):
        self._git_ok()
        os.makedirs("site")
        open("site/index.html", "w").write("hi")
        bare = os.path.join(self.tmp, "gh-remote.git")
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        calls = []

        def fake_gh(*args, check=True, timeout=120):
            calls.append(args)
            if args[:2] == ("repo", "view"):
                return types.SimpleNamespace(returncode=1, stdout="", stderr="not found")
            if args[:2] == ("repo", "create"):
                subprocess.run(["git", "remote", "add", "origin", bare], cwd=args[args.index("--source") + 1], check=True)
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(args)
        env = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}
        # patch the _gh that push itself calls (its module's globals): a patch by name ("logicpacks._vcs._gh") lands on a
        # fresh copy when an earlier test's patch.dict(sys.modules) dropped logicpacks._vcs, and then the real gh ran
        with um.patch.dict(os.environ, env), um.patch.dict(self.lpc.push.__globals__, {"_gh": fake_gh}):
            r = self.lpc.push("site", repo="me/site")
        self.assertTrue(r["created"])
        self.assertIn("--private", calls[1])
        self.assertEqual(r["remote"], bare)

    # ---- lpc.gpu.rent on the own account (the provider faked), and with nothing to pay
    def test_gpu_rent_own_account_caps_and_cost(self):
        from lp.machine import core, store
        cfg = dict(store.config(), allow_rent=True, max_price_usd_h=1.0)
        seen = {}

        def up(recipe, **kw):
            seen.update(kw, recipe=recipe)
            return {"id": "m-test1", "gpu": kw["gpu"], "dph": 0.4, "provider": "vast"}
        # the lp machine fallback (a tree without lp/gpurent); the gpurent path is the next test
        with um.patch("logicpacks._lpc.route", return_value=("own", None)), um.patch.object(store, "config", return_value=cfg), \
                um.patch("logicpacks._adapters.gpu_rent", return_value=None), \
                um.patch.object(core, "up", up), um.patch.object(core, "exec_", return_value=0) as ex, \
                um.patch.object(core, "down") as down, um.patch.object(store, "load", return_value={"id": "m-test1"}), \
                um.patch.object(store, "cost_of", return_value=0.0123):
            s = self.lpc.gpu.rent("RTX4090", minutes=30, max_usd=0.25)
            self.assertEqual(seen["gpu"], "RTX 4090")
            self.assertEqual(seen["provider"], "vast")
            self.assertAlmostEqual(seen["max_price"], 0.5)     # $0.25 over 30 min caps the price at $0.50/h
            self.assertAlmostEqual(seen["max_hours"], 0.5)
            self.assertEqual(s.run("nvidia-smi"), 0)
            ex.assert_called_once()
            self.assertEqual(s.cost, 0.0123)
            r = s.stop()
            down.assert_called_once()
            self.assertEqual(r["cost"], 0.0123)
            s.stop()
            down.assert_called_once()                          # a second stop does nothing
        cfg["allow_rent"] = False
        with um.patch("logicpacks._lpc.route", return_value=("own", None)), um.patch.object(store, "config", return_value=cfg), \
                um.patch.object(core, "up") as up2:
            with self.assertRaises(self.lpc.Error) as e:
                self.lpc.gpu.rent("4090")
            self.assertIn("opt-in", str(e.exception))
            up2.assert_not_called()
            self.assertFalse(self.lpc.gpu.rent("4090", dry_run=True)["allowed"])

    def test_gpu_rent_own_account_through_lpc_gpu(self):
        """with lp/gpurent in the package the SDK rents through lpc gpu (M5): own Vast key only, the caps passed on,
        run/cost/stop on its record"""
        import subprocess
        from lp.gpurent import keys, records, session
        from lp.machine import store
        cfg = dict(store.config(), allow_rent=True, max_price_usd_h=1.0)
        seen = {}
        rec = {"id": "gpu-abc123", "gpu": "RTX 4090", "dph": 0.4, "provider": "vast", "conn": {"host": "203.0.113.9", "port": 40022}}

        def start(gpu, **kw):
            seen.update(kw, gpu=gpu)
            return dict(rec)
        with um.patch("logicpacks._lpc.route", return_value=("own", None)), um.patch.object(store, "config", return_value=cfg), \
                um.patch.object(session, "start", start), um.patch.object(session, "stop", side_effect=lambda r, **k: dict(r, state="destroyed")) as stop, \
                um.patch.object(keys, "run", return_value=subprocess.CompletedProcess([], 0, "GPU 0\n", "")) as run, \
                um.patch.object(records, "load", return_value=dict(rec)), um.patch.object(records, "cost", return_value=0.0123):
            s = self.lpc.gpu.rent("RTX4090", minutes=30, max_usd=0.25)
            self.assertEqual(seen["provider"], "vast")              # own account: never the LogicPacks pool
            self.assertAlmostEqual(seen["max_price"], 0.5)
            self.assertAlmostEqual(seen["hours"], 0.5)
            self.assertEqual((seen["yes"], seen["attach"], seen["image"]), (True, False, "pytorch"))
            self.assertEqual(s.run("nvidia-smi"), 0)
            self.assertEqual(run.call_args[0][2], "nvidia-smi")
            self.assertEqual(s.cost, 0.0123)
            s.stop()
            stop.assert_called_once()

    def test_gpu_rent_without_any_account(self):
        with um.patch("logicpacks._lpc.route", return_value=(None, None)), um.patch("logicpacks.gpu._own_vast", return_value=False), \
                um.patch("logicpacks._lpc.credits_on", return_value=False):
            with self.assertRaises(self.lpc.Error) as e:
                self.lpc.gpu.rent("4090")
        self.assertIn("Nothing was rented", str(e.exception))
        # with the real account contract (lp/lpc/account.py) and an empty home: route none, and its sentence comes first
        with self.assertRaises(self.lpc.Error) as e:
            self.lpc.gpu.rent("4090")
        self.assertIn("lpc login", str(e.exception))
        self.assertEqual(__import__("logicpacks._lpc", fromlist=["x"]).route("gpu")[0], "none")

    # ---- lpc.gen with own keys (the providers faked at the HTTP layer); the key never shows
    def test_gen_openai_and_replicate_own_keys(self):
        from lp import aimock, ownproviders as op
        png = aimock.png(8, 8)
        sent = []

        class R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def req(method, base, path, auth, key, body=None, timeout=60):
            sent.append((method, base, path, key, body))
            if path == "/images/generations":
                return R(json.dumps({"data": [{"b64_json": base64.b64encode(png).decode()}]}).encode())
            if path.startswith("/models/"):
                return R(json.dumps({"id": "p1", "status": "starting"}).encode())
            if path == "/predictions/p1":
                return R(json.dumps({"id": "p1", "status": "succeeded", "output": ["https://replicate.delivery/x.png"]}).encode())
            raise AssertionError(path)
        have = {"OPENAI_API_KEY": {"own_key": True}, "REPLICATE_API_TOKEN": {"own_key": True}}
        with um.patch.object(op, "local_keys", return_value=have), um.patch.object(op, "_key", return_value=SECRET), \
                um.patch.object(op, "_req", req), um.patch("logicpacks.gen._fetch", return_value=png), \
                um.patch("logicpacks._lpc.credits_on", return_value=False), um.patch("time.sleep"):
            img = self.lpc.gen.image("a fox", out="fox.png")
            self.assertEqual(img.paid_by, "your openai key")
            self.assertEqual(open("fox.png", "rb").read(), png)
            self.assertEqual(sent[0][4]["model"], "gpt-image-1")
            img2 = self.lpc.gen.image("a fox", model="replicate/black-forest-labs/flux-schnell")
            self.assertEqual(img2.model, "replicate/black-forest-labs/flux-schnell")
            self.assertEqual(sent[1][2], "/models/black-forest-labs/flux-schnell/predictions")
            self.assertNotIn(SECRET, repr(img) + repr(img2) + repr(self.lpc.gen.how()))

    # ---- lpc.ai: own key (faked provider) and a local OpenAI-compatible server (real HTTP)
    def test_ai_own_key_routes_to_the_provider(self):
        from lp import ownproviders as op
        got = {}

        def chat(messages, model_id, on_text=None, **opts):
            got.update(model=model_id, opts=opts)
            if on_text:
                on_text("pong")
            return {"message": {"role": "assistant", "content": "pong"}, "usage": {}, "model": model_id, "charged_usd": 0.0}
        rows = [{"id": "own:anthropic/claude-haiku-5-5", "provider": "anthropic", "model": "claude-haiku-5-5"},
                {"id": "own:anthropic/claude-sonnet-5-6", "provider": "anthropic", "model": "claude-sonnet-5-6"}]
        with um.patch.object(op, "models", return_value=rows), um.patch.object(op, "chat", chat), \
                um.patch("logicpacks._lpc.credits_on", return_value=False), um.patch("logicpacks.ai._local_models", return_value=[]):
            r = q(self.lpc.ai.chat, "ping", max_tokens=5)
        self.assertEqual(r, "pong")
        self.assertEqual(got["model"], "own:anthropic/claude-sonnet-5-6")
        self.assertNotIn("fallback", got["opts"])
        self.assertEqual(r.paid_by, "your own key")

    def test_ai_local_server(self):
        def completions(h, body):
            b = json.loads(body)
            return 200, {"choices": [{"message": {"role": "assistant", "content": "local says hi to " + b["messages"][-1]["content"]}}],
                         "usage": {"prompt_tokens": 3}}
        s = _Serve({"/v1/models": (200, {"data": [{"id": "llama3.2"}]}), "/v1/chat/completions": (200, completions)})
        try:
            with um.patch.dict("logicpacks.ai.LOCAL", {"ollama": s.url + "/v1", "lmstudio": "http://127.0.0.1:9/v1"}), \
                    um.patch("logicpacks.ai._own_models", return_value=[]), um.patch("logicpacks._lpc.credits_on", return_value=False):
                self.assertEqual([m["id"] for m in self.lpc.ai.models()], ["local:ollama/llama3.2"])
                r = q(self.lpc.ai.chat, "bob", stream=False)
                self.assertEqual(r, "local says hi to bob")
                self.assertEqual(r.paid_by, "nothing (this computer)")
                self.assertEqual(self.lpc.ai.status()["local_servers"], ["ollama"])
        finally:
            s.close()

    # ---- lpc.connections: never a secret
    def test_connections_never_show_secrets(self):
        from lp import cflogin, ownproviders as op
        from lp.machine import core
        meta = {"OPENAI_API_KEY": {"own_key": True, "hint": "sk-...cdef", "provider": "openai", "value": SECRET}}
        with um.patch.object(cflogin, "status", return_value={"state": "connected", "account": {"id": "acc1", "name": "Me"}, "token": SECRET}), \
                um.patch("logicpacks.connections.shutil.which", return_value=None), um.patch.object(core, "_vast_configured", return_value=True), \
                um.patch.object(op, "local_keys", return_value=meta), um.patch.object(op, "endpoints", return_value={}), \
                um.patch("logicpacks._lpc.api_up", return_value=False):
            t = self.lpc.connections()
        text = repr(t) + t._repr_html_() + json.dumps(list(t), default=str)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("cdef", text)
        self.assertNotIn("acc1", text)
        names = [r["name"] for r in t]
        self.assertEqual(names, ["cloudflare", "github", "vast (GPUs)", "OpenAI key", "logicpacks"])
        self.assertTrue(t[0]["connected"])
        self.assertFalse(t[1]["connected"])

    # ---- lpc.deploy(target="cloudflare"): lp deploy --cloudflare, frontend only
    def test_deploy_cloudflare_runs_lp_deploy_cloudflare(self):
        os.makedirs("site")
        open("site/index.html", "w").write("<h1>hi</h1>")
        argvs = []

        def run_cli(argv, live=None):
            argvs.append(argv)
            return 0, "", [{"app": "site", "branch": "main", "production": True, "frontend": {"url": "https://site.pages.dev"}}]
        with um.patch("logicpacks.deploy.run_cli", run_cli), um.patch("logicpacks._lpc.credits_on", return_value=False):
            d = q(self.lpc.deploy, "site")
        self.assertEqual(d.url, "https://site.pages.dev")
        self.assertIn("--cloudflare", argvs[0])
        self.assertIn("--frontend-only", argvs[0])
        os.makedirs("api")
        open("api/main.py", "w").write("from fastapi import FastAPI\napp = FastAPI()\n")
        open("api/requirements.txt", "w").write("fastapi\n")
        with self.assertRaises(self.lpc.NotYet):
            self.lpc.deploy("api", target="cloudflare")


@unittest.skipUnless(os.environ.get("LPC_TEST_LPWS"), "LPC_TEST_LPWS=/path/to/lpws runs lpc.open against the real binary")
class RealLpwsTest(Base):
    MOCK = False

    def test_real_lpws_cold_and_reuse(self):
        os.environ["LPC_BIN_DIR"] = os.path.dirname(os.path.abspath(os.environ["LPC_TEST_LPWS"]))
        os.makedirs("proj")
        open("proj/main.py", "w").write("print(1)\n")
        t = time.time()
        ws = self.lpc.open("proj")
        cold = (time.time() - t) * 1000
        try:
            self.assertEqual(urllib.request.urlopen(ws.url.split("#")[0], timeout=5).status, 200)
            t = time.time()
            again = self.lpc.open("proj")
            warm = (time.time() - t) * 1000
            self.assertTrue(again.reused)
            print("\nlpws via lpc.open: cold %.0f ms, reuse %.0f ms" % (cold, warm))
            self.assertLess(cold, 300 if sys.platform == "darwin" else 1500)
            self.assertLess(warm, 100 if sys.platform == "darwin" else 500)
        finally:
            ws.stop()


if __name__ == "__main__":
    unittest.main()
