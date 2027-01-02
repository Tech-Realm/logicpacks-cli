"""lp.jupyterlocal with a fake `uv`: start, reuse, stop, stale state, 127.0.0.1 only, token never logged, CLI exit codes.

The fake uv behaves like `uv run`: it starts a child (a tiny fake JupyterLab HTTP server answering
<base_url>api/status with the token) and waits for it, so stop() must take the whole process tree down.
"""
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp import jupyterlocal as jl  # noqa: E402

WIN = os.name == "nt"

FAKE_SERVER = r'''
import http.server, json, os, sys, time
args = sys.argv[1:]
def opt(name, default=None):
    for a in args:
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default
ip, port = opt("--ip", "localhost"), int(opt("--port", "8888"))
base = opt("--ServerApp.base_url", "/")
token = os.environ.get("JUPYTER_TOKEN", "")
# like jupyter_server: headers from ServerApp.tornado_settings; its own CSP default when none is given
tornado = json.loads(opt("--ServerApp.tornado_settings", "{}") or "{}")
extra_headers = dict(tornado.get("headers") or {})
csp = extra_headers.pop("Content-Security-Policy", None) or "frame-ancestors 'self'; report-uri /api/security/csp-report"
print("fake jupyter args:", " ".join(args), flush=True)
if os.environ.get("FAKE_EXIT"):
    print("fake jupyter: failing on purpose", flush=True)
    sys.exit(4)
time.sleep(float(os.environ.get("FAKE_DELAY") or 0))
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        path, _, query = self.path.partition("?")
        ok = self.headers.get("Authorization") == "token " + token or ("token=" + token) in query
        ctype = "application/json"
        if path == base + "api/status":
            code, body = (200, {"started": "now", "root": opt("--ServerApp.root_dir")}) if ok else (403, {"message": "Forbidden"})
        elif path == base + "lab":
            code, body, ctype = (200, "<!doctype html><title>JupyterLab</title>", "text/html") if ok else (302, "", "text/html")
        else:
            code, body = 404, {}
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra_headers.items():
            self.send_header(k, v)
        self.send_header("Content-Security-Policy", csp)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
class S(http.server.HTTPServer):
    def server_bind(self):                    # no socket.getfqdn() reverse lookup (5-35 s on macOS CI runners)
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
srv = S((ip, port), H)
bound = os.environ.get("FAKE_BOUND")
if bound:
    with open(bound, "w") as f:
        f.write("%s %d" % srv.server_address[:2])
print("Jupyter Server is running at:", opt("--ServerApp.custom_display_url"), flush=True)
srv.serve_forever()
'''

FAKE_UV = r'''
import os, subprocess, sys
calls = os.environ.get("FAKE_CALLS")
if calls:
    with open(calls, "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\n")
a = sys.argv[1:]
if a[:5] == ["tool", "run", "--from", "jupyterlab", "jupyter-lab"]:   # what lpws hub runs too
    rest = a[5:]
elif a[:3] == ["--from", "jupyterlab", "jupyter-lab"]:                 # uvx
    rest = a[3:]
else:
    sys.exit("fake uv: unexpected " + " ".join(a))
lab = os.environ.get("FAKE_JUPYTER_LAB")                               # a fake jupyter-lab executable on disk
p = subprocess.Popen(([lab] if lab else [sys.executable, os.environ["FAKE_SERVER"]]) + rest)
sys.exit(p.wait())
'''


def _headers(url, timeout=3):
    """(status, headers) of a GET, redirects not followed, never through a proxy."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        with opener.open(url, timeout=timeout) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, e.headers


def _network_ok(host="pypi.org", port=443, timeout=3):
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 1))   # TEST-NET-1: no packet is sent (UDP connect only picks the route)
        ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None
    finally:
        s.close()


def _get(url, token=None, timeout=2):
    req = urllib.request.Request(url, headers={"Authorization": "token " + token} if token else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code


class JupyterLocalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpjl-")
        self.home = os.path.join(self.tmp, "home")
        self.proj = os.path.join(self.tmp, "my proj")          # a space in the path on purpose
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.home, self.proj, self.bin):
            os.makedirs(d)
        self.server = os.path.join(self.tmp, "fake_server.py")
        with open(self.server, "w") as f:
            f.write(FAKE_SERVER)
        uvpy = os.path.join(self.tmp, "fake_uv.py")
        with open(uvpy, "w") as f:
            f.write(FAKE_UV)
        if WIN:
            self.uv = os.path.join(self.bin, "uv.cmd")
            with open(self.uv, "w") as f:
                f.write('@"%s" "%s" %%*\r\n' % (sys.executable, uvpy))
        else:
            self.uv = os.path.join(self.bin, "uv")
            with open(self.uv, "w") as f:
                f.write("#!%s\n%s" % (sys.executable, FAKE_UV))
            os.chmod(self.uv, 0o755)
        self.calls = os.path.join(self.tmp, "calls.txt")
        self.bound = os.path.join(self.tmp, "bound.txt")
        self._env = dict(os.environ)
        for k in ("LP_UV", "LP_JUPYTER_BASE_URL", "LP_JUPYTER_TIMEOUT", "FAKE_DELAY", "FAKE_EXIT",
                  "LPC_HUB_ORIGIN", "FAKE_JUPYTER_LAB"):
            os.environ.pop(k, None)
        os.environ.update(LP_HOME=self.home, FAKE_SERVER=self.server, FAKE_CALLS=self.calls, FAKE_BOUND=self.bound)
        self.started = []

    def tearDown(self):
        for folder in self.started:
            try:
                jl.stop(folder)
            except Exception:
                pass
        os.environ.clear()
        os.environ.update(self._env)
        import shutil
        if os.path.realpath(self.tmp).startswith(os.path.realpath(tempfile.gettempdir())):
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _start(self, folder=None, **kw):
        folder = folder or self.proj
        self.started.append(folder)
        kw.setdefault("uv", self.uv)
        kw.setdefault("timeout", 30)
        return jl.start(folder, **kw)

    def _cli(self, *args, env=None):
        e = dict(os.environ)
        e.update(env or {})
        e["PYTHONPATH"] = ROOT
        return subprocess.run([sys.executable, "-m", "lp.jupyterlocal"] + list(args), capture_output=True, text=True,
                              env=e, timeout=90)

    def _ncalls(self):
        try:
            with open(self.calls) as f:
                return len(f.read().splitlines())
        except FileNotFoundError:
            return 0

    # ------------------------------------------------------------ start / reuse / stop

    def test_start_answers_with_token_and_writes_private_state(self):
        r = self._start()
        for k in ("url", "port", "pid", "token"):
            self.assertIn(k, r)
        self.assertFalse(r["reused"])
        self.assertTrue(r["url"].startswith("http://127.0.0.1:%d/lab?token=" % r["port"]))
        self.assertEqual(_get("http://127.0.0.1:%d/api/status" % r["port"], r["token"]), 200)
        self.assertEqual(_get("http://127.0.0.1:%d/api/status" % r["port"]), 403)
        sp = jl.state_path(self.proj)
        self.assertTrue(sp.startswith(os.path.join(self.home, "jupyter")))
        with open(sp) as f:
            st = json.load(f)
        self.assertEqual((st["pid"], st["port"]), (r["pid"], r["port"]))
        if not WIN:
            self.assertEqual(stat.S_IMODE(os.stat(sp).st_mode), 0o600)
        with open(self.calls) as f:
            line = f.read()
        self.assertIn("--no-browser", line)
        self.assertIn("--ServerApp.root_dir=%s" % jl._norm(self.proj), line)

    def test_bound_to_loopback_only(self):
        r = self._start()
        with open(self.bound) as f:
            host, port = f.read().split()
        self.assertEqual(host, "127.0.0.1")
        self.assertEqual(int(port), r["port"])
        lan = _lan_ip()
        if lan:
            s = socket.socket()
            s.settimeout(2)
            try:
                with self.assertRaises(OSError):
                    s.connect((lan, r["port"]))
            finally:
                s.close()

    def test_token_never_logged_nor_on_command_line(self):
        r = self._start()
        tok = r["token"]
        with open(jl.log_path(self.proj), encoding="utf-8") as f:
            log = f.read()
        self.assertIn("fake jupyter args:", log)                 # the log is real and has the startup banner
        self.assertIn("running at: http://127.0.0.1:%d/lab" % r["port"], log)
        self.assertNotIn(tok, log)
        cl = jl.pid_cmdline(r["pid"])
        self.assertTrue(cl and "jupyter" in cl)
        self.assertNotIn(tok, cl)
        with open(self.calls) as f:
            self.assertNotIn(tok, f.read())
        p = self._cli("status", self.proj)                       # human status prints no token
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("ready", p.stdout)
        self.assertNotIn(tok, p.stdout + p.stderr)

    def test_second_start_reuses_live_server(self):
        a = self._start()
        b = self._start()
        self.assertTrue(b["reused"])
        self.assertEqual((a["pid"], a["port"], a["token"]), (b["pid"], b["port"], b["token"]))
        self.assertEqual(self._ncalls(), 1)
        p = self._cli("start", self.proj, "--uv", self.uv, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        j = json.loads(p.stdout)
        self.assertTrue(j["ok"] and j["reused"])
        self.assertEqual(j["pid"], a["pid"])
        self.assertEqual(self._ncalls(), 1)

    def test_stop_kills_whole_tree_and_clears_state(self):
        r = self._start()
        out = jl.stop(self.proj)
        self.assertTrue(out["stopped"])
        self.assertFalse(jl.pid_alive(r["pid"]))
        self.assertFalse(os.path.exists(jl.state_path(self.proj)))
        end = time.time() + 5                                    # the fake server (grandchild) is gone too
        while time.time() < end:
            try:
                _get("http://127.0.0.1:%d/api/status" % r["port"], r["token"], timeout=0.5)
            except (urllib.error.URLError, OSError):
                break
            time.sleep(0.1)
        else:
            self.fail("fake jupyter still answers after stop")
        self.assertFalse(jl.status(self.proj)["running"])
        self.assertFalse(jl.stop(self.proj)["stopped"])
        again = self._start()                                    # and a fresh start works after a stop
        self.assertFalse(again["reused"])
        self.assertNotEqual(again["token"], r["token"])

    def test_base_url_for_hub_proxy(self):
        r = self._start(base_url="hub/jupyter")
        self.assertEqual(r["base_url"], "/hub/jupyter/")
        self.assertTrue(r["url"].startswith("http://127.0.0.1:%d/hub/jupyter/lab?token=" % r["port"]))
        self.assertEqual(_get("http://127.0.0.1:%d/hub/jupyter/api/status" % r["port"], r["token"]), 200)

    def test_two_folders_get_two_servers(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        a, b = self._start(), self._start(other)
        self.assertNotEqual(a["port"], b["port"])
        self.assertNotEqual(jl.state_path(self.proj), jl.state_path(other))
        jl.stop(other)
        self.assertTrue(jl.status(self.proj)["running"])

    # ------------------------------------------------------------ stale state, never kill what isn't ours

    def test_stale_state_dead_pid_is_cleaned(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        jl._write_private(jl.state_path(self.proj), json.dumps(
            {"pid": p.pid, "port": 1, "token": "t", "base_url": "/", "folder": jl._norm(self.proj), "marker": "--port=1"}))
        s = jl.status(self.proj)
        self.assertFalse(s["running"])
        self.assertTrue(s.get("stale_cleaned"))
        self.assertFalse(os.path.exists(jl.state_path(self.proj)))
        r = self._start()                                        # a start after stale state launches fresh
        self.assertFalse(r["reused"])

    def test_live_pid_that_is_not_ours_is_never_killed(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            jl._write_private(jl.state_path(self.proj), json.dumps(
                {"pid": other.pid, "port": 9, "token": "t", "base_url": "/", "folder": jl._norm(self.proj),
                 "marker": "--port=9"}))
            out = jl.stop(self.proj)
            self.assertFalse(out["stopped"])
            self.assertIn("stale", out["reason"])
            self.assertIsNone(other.poll())                      # still running
            self.assertFalse(os.path.exists(jl.state_path(self.proj)))
        finally:
            other.kill()
            other.wait()

    # ------------------------------------------------------------ failures and uv lookup

    def test_child_exit_is_a_plain_error_without_token(self):
        os.environ["FAKE_EXIT"] = "1"
        with self.assertRaises(jl.JupyterError) as cm:
            self._start()
        self.assertIn("exited", str(cm.exception))
        self.assertIn("failing on purpose", str(cm.exception))
        self.assertFalse(os.path.exists(jl.state_path(self.proj)))
        p = self._cli("start", self.proj, "--uv", self.uv, "--json")
        self.assertEqual(p.returncode, 1)
        self.assertFalse(json.loads(p.stdout)["ok"])

    def test_timeout_kills_the_child(self):
        os.environ["FAKE_DELAY"] = "30"
        t0 = time.time()
        with self.assertRaises(jl.JupyterError) as cm:
            self._start(timeout=1.5)
        self.assertIn("did not answer", str(cm.exception))
        self.assertLess(time.time() - t0, 20)
        self.assertFalse(os.path.exists(jl.state_path(self.proj)))
        with open(self.calls) as f:
            port = int(f.read().split("--port=")[1].split()[0])
        s = socket.socket()
        s.settimeout(1)
        try:
            time.sleep(0.5)
            self.assertNotEqual(s.connect_ex(("127.0.0.1", port)), 0)
        finally:
            s.close()

    def test_uv_lookup_order(self):
        empty = os.path.join(self.tmp, "emptypath")
        os.makedirs(empty)
        os.environ["PATH"] = empty
        with self.assertRaises(jl.UvMissing) as cm:
            jl.find_uv()
        self.assertIn("install uv or run lpc doctor", str(cm.exception))
        homebin = os.path.join(self.home, "bin")
        os.makedirs(homebin)
        hb = os.path.join(homebin, "uv" + jl.EXE)
        with open(hb, "w") as f:
            f.write("x")
        self.assertEqual(jl.find_uv(), (hb, "uv"))
        os.environ["LP_UV"] = self.uv
        self.assertEqual(jl.find_uv()[0], self.uv)
        self.assertEqual(jl.find_uv(hb)[0], hb)
        with self.assertRaises(jl.UvMissing):
            jl.find_uv(os.path.join(self.tmp, "nope"))

    def test_uvx_fallback_command(self):
        cmd = jl.build_cmd("/x/uvx", "uvx", "/p", 5555, "/")
        self.assertEqual(cmd[:4], ["/x/uvx", "--from", "jupyterlab", "jupyter-lab"])
        self.assertIn("--ip=127.0.0.1", cmd)
        self.assertNotIn("--ip=0.0.0.0", cmd)
        cmd = jl.build_cmd("/x/uv", "uv", "/p", 5555, "/")
        self.assertEqual(cmd[:6], ["/x/uv", "tool", "run", "--from", "jupyterlab", "jupyter-lab"])
        self.assertFalse([c for c in cmd if "tornado_settings" in c])   # no hub origin: Jupyter's default CSP

    # ------------------------------------------------------------ CLI end to end

    def test_cli_exit_codes(self):
        empty = os.path.join(self.tmp, "emptypath")
        os.makedirs(empty)
        p = self._cli("start", self.proj, "--json", env={"PATH": empty})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        j = json.loads(p.stdout)
        self.assertEqual(j["code"], 3)
        self.assertIn("install uv or run lpc doctor", j["error"])
        p = self._cli("start", self.proj, env={"PATH": empty})
        self.assertEqual(p.returncode, 3)
        self.assertIn("install uv or run lpc doctor", p.stderr)
        self.assertEqual(self._cli().returncode, 2)
        self.assertEqual(self._cli("bogus", self.proj).returncode, 2)
        self.assertEqual(self._cli("start").returncode, 2)
        self.assertEqual(self._cli("status", os.path.join(self.tmp, "missing")).returncode, 2)
        p = self._cli("status", self.proj, "--json")
        self.assertEqual(p.returncode, 1)
        self.assertFalse(json.loads(p.stdout)["running"])

    def test_cli_start_status_stop_json(self):
        self.started.append(self.proj)
        p = self._cli("start", self.proj, "--json", "--timeout", "30", env={"LP_UV": self.uv})
        self.assertEqual(p.returncode, 0, p.stderr)
        j = json.loads(p.stdout)
        self.assertTrue(j["ok"])
        self.assertEqual(_get("http://127.0.0.1:%d/api/status" % j["port"], j["token"]), 200)  # outlives the CLI
        self.assertNotIn(j["token"], p.stderr)
        p = self._cli("status", self.proj, "--json")
        self.assertEqual(p.returncode, 0)
        s = json.loads(p.stdout)
        self.assertTrue(s["running"] and s["ready"])
        self.assertEqual(s["pid"], j["pid"])
        p = self._cli("stop", self.proj, "--json")
        self.assertEqual(p.returncode, 0)
        self.assertTrue(json.loads(p.stdout)["stopped"])
        self.assertFalse(jl.pid_alive(j["pid"]))
        p = self._cli("stop", self.proj)
        self.assertEqual(p.returncode, 0)
        self.assertIn("Nothing to stop", p.stdout)


class FrameOriginTest(unittest.TestCase):
    """The hub origin that may frame JupyterLab: parsing, where it comes from, the CSP and the Jupyter option."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpjl-o-")
        self._env = dict(os.environ)
        os.environ.pop("LPC_HUB_ORIGIN", None)
        os.environ["LP_HOME"] = os.path.join(self.tmp, "home")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_normalize_origin(self):
        self.assertEqual(jl.normalize_origin(" http://127.0.0.1:4821/ "), "http://127.0.0.1:4821")
        self.assertEqual(jl.normalize_origin("http://LOCALHOST:9"), "http://localhost:9")
        self.assertEqual(jl.normalize_origin("http://[::1]:7000"), "http://[::1]:7000")
        self.assertEqual(jl.normalize_origin("https://x.example.test"), "https://x.example.test")
        for bad in ("", "*", "127.0.0.1:4821", "http://127.0.0.1:4821/lab", "http://a b", "http://a;script-src *",
                    "http://a' 'unsafe-inline", "javascript://x", "http://a?x=1", "http://a:123456", "ftp://a"):
            with self.assertRaises(ValueError, msg=bad):
                jl.normalize_origin(bad)

    def test_hub_origin_sources(self):
        self.assertIsNone(jl.hub_origin())
        hub = os.path.join(os.environ["LP_HOME"], "hub")
        os.makedirs(hub)
        with open(os.path.join(hub, "url"), "w") as f:
            f.write("http://127.0.0.1:4821/\n")            # what lpws hub writes (src/hub.rs)
        self.assertEqual(jl.hub_origin(), "http://127.0.0.1:4821")
        os.environ["LPC_HUB_ORIGIN"] = "http://127.0.0.1:5000"
        self.assertEqual(jl.hub_origin(), "http://127.0.0.1:5000")
        self.assertEqual(jl.hub_origin("http://localhost:6000/"), "http://localhost:6000")
        os.environ["LPC_HUB_ORIGIN"] = "http://x; frame-ancestors *"
        with self.assertRaises(ValueError):
            jl.hub_origin()
        os.environ.pop("LPC_HUB_ORIGIN")
        with open(os.path.join(hub, "url"), "w") as f:
            f.write("garbage\n")
        self.assertIsNone(jl.hub_origin())

    def test_csp_and_args(self):
        self.assertEqual(jl.frame_csp("http://127.0.0.1:4821"), "frame-ancestors 'self' http://127.0.0.1:4821")
        self.assertEqual(jl.frame_csp(None), "frame-ancestors 'self'")
        self.assertEqual(jl.frame_args(None), [])
        (arg,) = jl.frame_args("http://127.0.0.1:4821")
        k, v = arg.split("=", 1)
        self.assertEqual(k, "--ServerApp.tornado_settings")
        self.assertEqual(json.loads(v), {"headers": {"Content-Security-Policy": "frame-ancestors 'self' http://127.0.0.1:4821"}})
        self.assertNotIn("X-Frame-Options", v)
        cmd = jl.build_cmd("/x/uv", "uv", "/p", 5555, "/", origin="http://127.0.0.1:4821")
        self.assertIn(arg, cmd)


FAKE_LAB_SH = "#!/bin/sh\nexec \"%s\" \"%s\" \"$@\"\n"


class HubFrameE2E(JupyterLocalTest):
    """E2E: `python -m lp.jupyterlocal start --json --root DIR --port 0` through a fake uv into a fake jupyter-lab
    executable; the real HTTP answers must carry the hub-only frame-ancestors CSP and no X-Frame-Options."""

    def setUp(self):
        super().setUp()
        if WIN:
            lab = os.path.join(self.bin, "jupyter-lab.cmd")
            with open(lab, "w") as f:
                f.write('@"%s" "%s" %%*\r\n' % (sys.executable, self.server))
        else:
            lab = os.path.join(self.bin, "jupyter-lab")
            with open(lab, "w") as f:
                f.write(FAKE_LAB_SH % (sys.executable, self.server))
            os.chmod(lab, 0o755)
        os.environ["FAKE_JUPYTER_LAB"] = lab
        self.lab = lab

    # the inherited tests run again here through the fake jupyter-lab executable; that is fine and cheap

    def _check_frame(self, j, origin):
        want = "frame-ancestors 'self' %s" % origin
        self.assertEqual(j["csp"], want)
        self.assertEqual(j["hub_origin"], origin)
        for url in (j["url"], "http://127.0.0.1:%d/api/status?token=%s" % (j["port"], j["token"]),
                    "http://127.0.0.1:%d/lab" % j["port"]):
            code, h = _headers(url)
            self.assertIn(code, (200, 302), url)
            self.assertEqual(h.get_all("Content-Security-Policy"), [want], url)
            self.assertIsNone(h.get("X-Frame-Options"), url)
        code, h = _headers(j["url"])
        self.assertEqual(code, 200)
        self.assertIn("text/html", h.get("Content-Type"))

    def test_cli_start_root_port0_sets_hub_frame_headers(self):
        self.started.append(self.proj)
        origin = "http://127.0.0.1:4821"
        p = self._cli("start", "--json", "--root", self.proj, "--port", "0", "--hub-origin", origin + "/",
                      "--timeout", "30", env={"LP_UV": self.uv})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        j = json.loads(p.stdout)
        self.assertTrue(j["ok"])
        self.assertTrue(j["token"] and j["port"] > 0)
        self.assertEqual(j["url"], "http://127.0.0.1:%d/lab?token=%s" % (j["port"], j["token"]))
        self._check_frame(j, origin)
        with open(self.calls) as f:
            self.assertIn("tool run --from jupyterlab jupyter-lab", f.read())
        # the same origin again: reused; the token never reached a command line or the log
        p2 = self._cli("start", "--json", "--root", self.proj, "--port", "0", "--hub-origin", origin, env={"LP_UV": self.uv})
        j2 = json.loads(p2.stdout)
        self.assertTrue(j2["reused"])
        self.assertEqual(j2["pid"], j["pid"])
        with open(self.calls) as f:
            self.assertNotIn(j["token"], f.read())
        with open(jl.log_path(self.proj)) as f:
            self.assertNotIn(j["token"], f.read())

    def test_hub_url_file_is_the_default_origin_and_a_new_hub_restarts_jupyter(self):
        hub = os.path.join(self.home, "hub")
        os.makedirs(hub)
        with open(os.path.join(hub, "url"), "w") as f:
            f.write("http://127.0.0.1:4821/\n")
        self.started.append(self.proj)
        p = self._cli("start", self.proj, "--json", "--timeout", "30", env={"LP_UV": self.uv})
        self.assertEqual(p.returncode, 0, p.stderr)
        j = json.loads(p.stdout)
        self._check_frame(j, "http://127.0.0.1:4821")
        with open(os.path.join(hub, "url"), "w") as f:     # the hub came back on another port
            f.write("http://127.0.0.1:4999/\n")
        p = self._cli("start", self.proj, "--json", "--timeout", "30", env={"LP_UV": self.uv})
        j2 = json.loads(p.stdout)
        self.assertFalse(j2["reused"])
        self.assertFalse(jl.pid_alive(j["pid"]))
        self._check_frame(j2, "http://127.0.0.1:4999")

    def test_no_origin_keeps_jupyters_default(self):
        r = self._start()
        self.assertEqual(r["csp"], "frame-ancestors 'self'")
        code, h = _headers(r["url"])
        self.assertEqual(code, 200)
        self.assertTrue(h.get("Content-Security-Policy").startswith("frame-ancestors 'self';"))
        self.assertIsNone(h.get("X-Frame-Options"))

    def test_cli_usage_and_need_uv(self):
        self.assertEqual(self._cli("start", "--json", "--root", self.proj, "--hub-origin", "*").returncode, 2)
        self.assertEqual(self._cli("start", "--json", "--root", self.proj, "--hub-origin", "http://a;b").returncode, 2)
        self.assertEqual(self._cli("start", "--json", "--root", self.proj, "--port", "70000").returncode, 2)
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.assertEqual(self._cli("start", self.proj, "--root", other).returncode, 2)
        empty = os.path.join(self.tmp, "emptypath")
        os.makedirs(empty)
        p = self._cli("start", "--json", "--root", self.proj, "--port", "0", env={"PATH": empty})
        self.assertEqual(p.returncode, 3)
        j = json.loads(p.stdout)
        self.assertEqual((j["ok"], j["need"], j["code"]), (False, "uv", 3))


def _real_skip():
    if os.environ.get("LP_JUPYTER_REAL") == "0":
        return "LP_JUPYTER_REAL=0"
    if os.environ.get("LP_JUPYTER_REAL") == "1":
        return None
    try:
        jl.find_uv()
    except jl.UvMissing:
        return "no uv on this machine"
    if not _network_ok():
        return "no network (pypi.org:443 not reachable)"
    return None


@unittest.skipIf(_real_skip(), "real JupyterLab: %s" % _real_skip())
class RealJupyterTest(unittest.TestCase):
    """End to end with the real uv and JupyterLab (downloads jupyterlab into uv's cache on the first run).

    Runs when uv is on the machine and the network answers (LP_JUPYTER_REAL=0 skips, =1 forces)."""

    def test_real_hub_frame_headers(self):
        tmp = tempfile.mkdtemp(prefix="lpjl-real-")
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = os.path.join(tmp, "home")
        proj = os.path.join(tmp, "proj")
        os.makedirs(proj)
        origin = "http://127.0.0.1:4821"
        try:
            r = jl.start(proj, port=0, origin=origin, timeout=300)
            want = "frame-ancestors 'self' %s" % origin
            code, h = _headers(r["url"])
            self.assertEqual(code, 200)
            self.assertEqual(h.get("Content-Security-Policy"), want)
            self.assertIsNone(h.get("X-Frame-Options"))
            code, h = _headers("http://127.0.0.1:%d/api/status?token=%s" % (r["port"], r["token"]))
            self.assertEqual(code, 200)
            self.assertTrue(h.get("Content-Security-Policy").startswith(want))   # API adds "; default-src 'none'"
            self.assertIsNone(h.get("X-Frame-Options"))
        finally:
            jl.stop(proj)
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_real_start_reuse_stop(self):
        tmp = tempfile.mkdtemp(prefix="lpjl-real-")
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = os.path.join(tmp, "home")
        proj = os.path.join(tmp, "proj")
        os.makedirs(proj)
        try:
            r = jl.start(proj, timeout=300)
            self.assertEqual(_get("http://127.0.0.1:%d/api/status" % r["port"], r["token"]), 200)
            self.assertEqual(_get("http://127.0.0.1:%d/api/status" % r["port"]), 403)
            self.assertEqual(_get(r["url"]), 200)
            self.assertTrue(jl.start(proj, timeout=60)["reused"])
            with open(jl.log_path(proj), encoding="utf-8") as f:
                self.assertNotIn(r["token"], f.read())
            self.assertTrue(jl.stop(proj)["stopped"])
            self.assertFalse(jl.pid_alive(r["pid"]))
        finally:
            jl.stop(proj)
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
