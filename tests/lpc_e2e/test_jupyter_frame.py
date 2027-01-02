"""E2E: the hub's Jupyter tile, framing decision. Real pinned uv, real JupyterLab, real browser (Linux build host only).

What it runs, all on 127.0.0.1, in a temp LP_HOME:
  1. `python -m lp.uvboot ensure --json` with no uv on PATH: downloads the pinned, sha256-checked uv.
  2. A stand-in "hub" page server on 127.0.0.1:<hub port> and a "foreign" page server on another port. Both serve
     frame.html = a page with one <iframe> to the JupyterLab URL.
  3. `python -m lp.jupyterlocal start --json --root DIR --port 0 --hub-origin http://127.0.0.1:<hub port> --uv <pinned uv>`
     (option B: frame-ancestors 'self' + the hub origin), plus two more servers for the decision evidence:
     option A (no hub origin: Jupyter's own frame-ancestors 'self') and, as a control, hub-only (no 'self').
  4. Over HTTP: the exact CSP on /lab, /lab?token=, /api/status; no X-Frame-Options; the token is required, not on any
     process command line and not in the log; 127.0.0.1 only; a non-loopback Host header is refused.
  5. In headless Chromium (Playwright): the hub page loads JupyterLab in the iframe; the foreign page (another port)
     and http://localhost:<hub port> (another host, same port) are blocked; JupyterLab's own nested frame (a files/
     page inside the framed lab) loads under B and is blocked under hub-only; option A blocks the hub.

The hub wiring (lpws src/hub.rs, web/hub/) is M3's and is not used here: the hub page is a stand-in with the same origin.

Switches:
  LP_JUPYTER_REAL=1       opt-in: without it everything skips (it needs github.com and pypi.org, so plain
                          `unittest discover` in CI never runs it). Also skipped on Windows and as root.
  LP_FRAME_BROWSER        unset: browser checks run on Linux when Playwright + Chromium import (never on the Mac,
                          HELPER-RULES: no headless browsers there); =0 skips them; =1 runs them anywhere.
  LP_FRAME_REQUIRE_BROWSER=1  a missing browser is a failure, not a skip (the build host run sets it).
  LP_FRAME_EVIDENCE=PATH  write what was seen (headers, frame URLs, console lines; token redacted) as JSON.
"""
import http.client
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lp import jupyterlocal as jl  # noqa: E402
from lp import uvboot  # noqa: E402

LINUX = sys.platform.startswith("linux")
START_TIMEOUT = float(os.environ.get("LP_FRAME_START_TIMEOUT") or 300)
EVIDENCE = {}


# ---------------------------------------------------------------- gates

def _real_skip():
    """Opt-in only: this e2e downloads uv + JupyterLab and starts 3 real servers, so plain
    `python -m unittest discover -s tests` (public CI, export-oss.sh) must never run it by default."""
    if os.environ.get("LP_JUPYTER_REAL") != "1":
        return "opt-in: set LP_JUPYTER_REAL=1 (it needs github.com + pypi.org and starts 3 JupyterLab servers)"
    if sys.platform.startswith("win"):
        return "POSIX only (process checks read /proc or ps; PATH shim uses symlinks)"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "running as root: jupyter_server refuses root without --allow-root (run as a normal user)"
    try:
        uvboot.target()
    except Exception as e:                           # no pinned uv build for this OS/arch
        return "no pinned uv here: %s" % e
    return None


def _browser_skip():
    """None when the browser checks should run, else the reason to skip them."""
    v = os.environ.get("LP_FRAME_BROWSER")
    if v == "0":
        return "LP_FRAME_BROWSER=0"
    if v != "1" and not LINUX:
        return "browser checks run on Linux (the build host) only, never on the Mac; LP_FRAME_BROWSER=1 forces"
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return "playwright is not installed"
    return None


REAL_SKIP = _real_skip()


# ---------------------------------------------------------------- small helpers

def _opener(redirects=False):
    handlers = [urllib.request.ProxyHandler({})]
    if not redirects:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        handlers.append(NoRedirect)
    return urllib.request.build_opener(*handlers)


def _get(url, headers=None, timeout=10):
    """(status, headers) of a GET, redirects not followed, never through a proxy."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with _opener().open(req, timeout=timeout) as r:
            r.read()
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, e.headers


def _get_host(port, path, host, timeout=10):
    """Status of GET path on 127.0.0.1:port with an explicit Host header."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.putrequest("GET", path, skip_host=True)
        c.putheader("Host", host)
        c.endheaders()
        r = c.getresponse()
        r.read()
        return r.status
    finally:
        c.close()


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


def _all_cmdlines():
    """Every process command line this user can see (Linux: /proc; else ps)."""
    out = []
    if os.path.isdir("/proc/self"):
        for n in os.listdir("/proc"):
            if n.isdigit():
                try:
                    with open("/proc/%s/cmdline" % n, "rb") as f:
                        out.append(f.read().replace(b"\0", b" ").decode("utf-8", "replace"))
                except OSError:
                    pass
        return out
    r = subprocess.run(["ps", "-A", "-ww", "-o", "command="], capture_output=True, text=True, timeout=20)
    lines = r.stdout.splitlines()
    if r.returncode != 0 or not lines:                # an empty list would make the token check pass vacuously
        raise AssertionError("could not list process command lines (ps rc=%s)" % r.returncode)
    return lines


def _redact(obj, secrets_):
    s = json.dumps(obj)
    for t in secrets_:
        if t:
            s = s.replace(t, "<token>")
    return json.loads(s)


class _Pages:
    """A tiny page server on 127.0.0.1:0. GET /frame.html?n=<name> answers a page with one iframe to pages[name]."""

    def __init__(self):
        self.targets = {}
        owner = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path, _, q = self.path.partition("?")
                name = q[2:] if q.startswith("n=") else ""
                if path != "/frame.html" or name not in owner.targets:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                src = owner.targets[name].replace("&", "&amp;").replace('"', "&quot;")
                body = ('<!doctype html><meta charset="utf-8"><title>hub stand-in</title>'
                        '<iframe id="f" src="%s" width="1100" height="700"></iframe>' % src).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        self.origin = "http://127.0.0.1:%d" % self.port
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


# ---------------------------------------------------------------- the e2e

@unittest.skipIf(REAL_SKIP, "real uv + JupyterLab e2e: %s" % REAL_SKIP)
class JupyterFrameE2E(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpjframe-"))
        cls.home = os.path.join(cls.tmp, "lphome")
        os.makedirs(cls.home)
        # a PATH with python but no uv, so the pinned uv is the one that gets used
        shim = os.path.join(cls.tmp, "pathshim")
        os.makedirs(shim)
        os.symlink(sys.executable, os.path.join(shim, "python3"))
        cls.path = os.pathsep.join([shim, "/usr/bin", "/bin"])
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_HUB_ORIGIN", "LP_UV", "JUPYTER"))}
        cls.env.update(LP_HOME=cls.home, PATH=cls.path, PYTHONPATH=ROOT, UV_PYTHON=sys.executable,
                       UV_PYTHON_DOWNLOADS="never", PYTHONDONTWRITEBYTECODE="1")
        cls.servers = []
        cls.hub = _Pages()
        cls.foreign = _Pages()
        cls.secrets = []
        try:
            cls._boot()
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def _run(cls, args, timeout=START_TIMEOUT + 30):
        return subprocess.run([sys.executable] + args, env=cls.env, cwd=cls.tmp, capture_output=True, text=True,
                              timeout=timeout)

    @classmethod
    def _start(cls, name, extra=(), code=None):
        folder = os.path.join(cls.tmp, name)
        os.makedirs(folder)
        with open(os.path.join(folder, "inner.html"), "w") as f:
            f.write("<!doctype html><title>inner-ok</title><p>nested files/ page</p>")
        t0 = time.time()
        if code is None:
            r = cls._run(["-m", "lp.jupyterlocal", "start", "--json", "--root", folder, "--port", "0",
                          "--uv", cls.uv, "--timeout", str(START_TIMEOUT)] + list(extra))
        else:
            r = cls._run(["-c", code, folder, cls.uv])
        secs = round(time.time() - t0, 1)
        try:
            j = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise AssertionError("jupyterlocal start (%s) gave no JSON: rc=%s out=%r err=%r"
                                 % (name, r.returncode, r.stdout[-800:], r.stderr[-800:]))
        if not j.get("ok"):
            raise AssertionError("jupyterlocal start (%s) failed rc=%s: %s" % (name, r.returncode, j.get("error")))
        cls.servers.append(folder)
        cls.secrets.append(j["token"])
        j["_rc"], j["_secs"], j["_folder"] = r.returncode, secs, folder
        return j

    @classmethod
    def _boot(cls):
        r = cls._run(["-m", "lp.uvboot", "ensure", "--json"], timeout=300)
        cls.uvboot = json.loads(r.stdout.strip().splitlines()[-1])
        cls.uvboot_rc = r.returncode
        if r.returncode != 0:
            raise AssertionError("uvboot ensure failed rc=%s: %s" % (r.returncode, r.stdout[-500:]))
        cls.uv = cls.uvboot["uv"]
        # option B (what jupyterlocal does for the hub): frame-ancestors 'self' http://127.0.0.1:<hub port>
        cls.b = cls._start("opt-b", ["--hub-origin", cls.hub.origin])
        # option A: no hub origin known -> Jupyter's own default, frame-ancestors 'self'
        cls.a = cls._start("opt-a")
        # control, hub origin only (no 'self'): not an option we ship, it shows why 'self' stays
        hub_only = json.dumps({"headers": {"Content-Security-Policy": "frame-ancestors " + cls.hub.origin}})
        code = ("import json,sys; from lp import jupyterlocal as jl; "
                "r=jl.start(sys.argv[1], port=0, uv=sys.argv[2], timeout=%r, "
                "extra_args=['--ServerApp.tornado_settings=' + %r]); r['ok']=True; print(json.dumps(r))"
                % (START_TIMEOUT, hub_only))
        cls.c = cls._start("ctl-hub-only", code=code)
        cls.c["csp_expected"] = "frame-ancestors " + cls.hub.origin
        EVIDENCE.update({
            "uvboot": {k: cls.uvboot.get(k) for k in ("ok", "downloaded", "version")},
            "hub_origin": cls.hub.origin, "foreign_origin": cls.foreign.origin,
            "start_secs": {"B": cls.b["_secs"], "A": cls.a["_secs"], "hub_only": cls.c["_secs"]},
        })
        for name, j in (("b", cls.b), ("a", cls.a), ("c", cls.c)):
            cls.hub.targets[name] = j["url"]
            cls.foreign.targets[name] = j["url"]

    @classmethod
    def tearDownClass(cls):
        for folder in getattr(cls, "servers", []):
            try:
                cls._run(["-m", "lp.jupyterlocal", "stop", "--root", folder, "--json"], timeout=60)
            except Exception:
                pass
        for p in (getattr(cls, "hub", None), getattr(cls, "foreign", None)):
            if p:
                p.close()
        out = os.environ.get("LP_FRAME_EVIDENCE")
        if out:
            with open(out, "w") as f:
                json.dump(_redact(EVIDENCE, getattr(cls, "secrets", [])), f, indent=1, sort_keys=True)
        tmp = getattr(cls, "tmp", "")
        if tmp and os.path.basename(tmp).startswith("lpjframe-"):
            shutil.rmtree(tmp, ignore_errors=True)

    # ------------------------------------------------ uv and the start contract

    def test_01_pinned_uv_from_uvboot(self):
        self.assertEqual(self.uvboot_rc, 0)
        self.assertTrue(self.uvboot["ok"])
        self.assertTrue(self.uvboot["downloaded"], "a uv on PATH was used; the test PATH must have none")
        self.assertEqual(self.uvboot["version"], uvboot.UV_VERSION)
        self.assertEqual(self.uv, os.path.join(self.home, "bin", uvboot.exe_name("uv")))
        self.assertIsNone(shutil.which("uv", path=self.path))
        for j in (self.b, self.a, self.c):                 # every Jupyter ran through that uv
            self.assertTrue(jl.pid_cmdline(j["pid"]).startswith(self.uv), jl.pid_cmdline(j["pid"]))

    def test_02_start_json(self):
        b = self.b
        self.assertEqual(b["_rc"], 0)
        self.assertEqual(b["hub_origin"], self.hub.origin)
        self.assertEqual(b["csp"], "frame-ancestors 'self' " + self.hub.origin)
        self.assertEqual(len(b["token"]), 48)
        self.assertEqual(b["url"], "http://127.0.0.1:%d/lab?token=%s" % (b["port"], b["token"]))
        self.assertFalse(b["reused"])
        self.assertIsNone(self.a["hub_origin"])
        self.assertEqual(self.a["csp"], "frame-ancestors 'self'")

    # ------------------------------------------------ headers

    def test_03_csp_headers_exact_and_no_xfo(self):
        b, want = self.b, "frame-ancestors 'self' " + self.hub.origin
        base = "http://127.0.0.1:%d/" % b["port"]
        seen = {}
        code, h = _get(b["url"])
        seen["/lab?token="] = [code, h.get("Content-Security-Policy"), h.get("X-Frame-Options")]
        self.assertEqual(code, 200)
        self.assertEqual(h.get("Content-Security-Policy"), want)
        self.assertIsNone(h.get("X-Frame-Options"))
        code, h = _get(base + "lab", {"Authorization": "token " + b["token"]})
        seen["/lab (Authorization)"] = [code, h.get("Content-Security-Policy"), h.get("X-Frame-Options")]
        self.assertEqual((code, h.get("Content-Security-Policy")), (200, want))
        self.assertIsNone(h.get("X-Frame-Options"))
        code, h = _get(base + "api/status", {"Authorization": "token " + b["token"]})
        seen["/api/status"] = [code, h.get("Content-Security-Policy"), h.get("X-Frame-Options")]
        self.assertEqual(code, 200)
        self.assertTrue(h.get("Content-Security-Policy").startswith(want + ";"), h.get("Content-Security-Policy"))
        self.assertIn("default-src 'none'", h.get("Content-Security-Policy"))
        self.assertIsNone(h.get("X-Frame-Options"))
        code, h = _get(base + "files/inner.html", {"Authorization": "token " + b["token"]})
        seen["/files/inner.html"] = [code, h.get("Content-Security-Policy"), h.get("X-Frame-Options")]
        self.assertEqual(code, 200)
        self.assertTrue(h.get("Content-Security-Policy").startswith(want), h.get("Content-Security-Policy"))
        # option A: Jupyter's own policy, which allows only Jupyter itself to frame the page
        code, h = _get(self.a["url"])
        seen["A /lab?token="] = [code, h.get("Content-Security-Policy"), h.get("X-Frame-Options")]
        self.assertEqual(code, 200)
        self.assertTrue(h.get("Content-Security-Policy").startswith("frame-ancestors 'self'"))
        self.assertNotIn("127.0.0.1", h.get("Content-Security-Policy"))
        code, h = _get(self.c["url"])
        seen["hub-only /lab?token="] = [code, h.get("Content-Security-Policy"), h.get("X-Frame-Options")]
        self.assertEqual(h.get("Content-Security-Policy"), self.c["csp_expected"])
        EVIDENCE["headers"] = seen

    # ------------------------------------------------ token

    def test_04_token_required_and_hidden(self):
        b = self.b
        base = "http://127.0.0.1:%d/" % b["port"]
        self.assertEqual(_get(base + "api/status")[0], 403)
        self.assertEqual(_get(base + "api/status", {"Authorization": "token " + "0" * 48})[0], 403)
        self.assertEqual(_get(base + "api/status?token=" + "0" * 48)[0], 403)
        self.assertEqual(_get(base + "api/status", {"Authorization": "token " + b["token"]})[0], 200)
        code, h = _get(base + "lab")                       # no token: sent to the login page, never the lab
        self.assertEqual(code, 302)
        self.assertIn("/login", h.get("Location", ""))
        for j in (self.b, self.a, self.c):
            hits = [c for c in _all_cmdlines() if j["token"] in c]
            self.assertEqual(hits, [], "token on a process command line")
            with open(j["log"], encoding="utf-8", errors="replace") as f:
                self.assertNotIn(j["token"], f.read())
        self.assertNotEqual(self.a["token"], self.b["token"])
        EVIDENCE["token"] = {"no_token": 403, "wrong_token": 403, "right_token": 200, "lab_no_token": code,
                             "in_argv": False, "in_log": False}

    # ------------------------------------------------ loopback

    def test_05_loopback_bind_and_host_header(self):
        b = self.b
        port = b["port"]
        path = "/api/status?token=" + b["token"]
        self.assertEqual(_get_host(port, path, "127.0.0.1:%d" % port), 200)
        self.assertEqual(_get_host(port, path, "localhost:%d" % port), 200)
        rebind = _get_host(port, path, "evil.example:%d" % port)
        self.assertEqual(rebind, 403, "a non-loopback Host header must be refused (DNS rebinding)")
        self.assertEqual(_get_host(port, path, "192.0.2.7:%d" % port), 403)
        ip = _lan_ip()
        lan = None
        if ip:
            s = socket.socket()
            s.settimeout(2)
            try:
                lan = s.connect_ex((ip, port))
            finally:
                s.close()
            self.assertNotEqual(lan, 0, "JupyterLab answered on the LAN address %s" % ip)
        self.assertIn("--ip=127.0.0.1", jl.pid_cmdline(b["pid"]))
        EVIDENCE["loopback"] = {"host_127": 200, "host_localhost": 200, "host_evil": rebind,
                                "lan_connect_refused": (lan != 0) if ip else "no LAN address"}

    # ------------------------------------------------ browser

    def _browser(self):
        why = _browser_skip()
        if why:
            if os.environ.get("LP_FRAME_REQUIRE_BROWSER") == "1":
                self.fail("browser required (LP_FRAME_REQUIRE_BROWSER=1) but: " + why)
            self.skipTest(why)
        from playwright.sync_api import sync_playwright
        return sync_playwright

    def _frame(self, ctx, page_url, timeout=90):
        """Open page_url (which iframes a JupyterLab URL); return what the iframe became."""
        pg = ctx.new_page()
        console = []
        pg.on("console", lambda m: console.append(m.text))
        t0 = time.time()
        pg.goto(page_url, wait_until="load", timeout=timeout * 1000)
        state, url, title = "pending", None, None
        end = time.time() + timeout
        while time.time() < end:
            kids = [f for f in pg.frames if f != pg.main_frame]
            if kids:
                fr = kids[0]
                url = fr.url
                if url.startswith("chrome-error://"):
                    state = "blocked"
                    break
                try:
                    title = fr.evaluate("document.title")
                    shell = fr.evaluate("!!document.querySelector('.jp-LabShell, #jp-main-dock-panel, .jp-Launcher')")
                except Exception:
                    shell = False
                if shell:
                    state = "loaded"
                    break
            pg.wait_for_timeout(250)
        if state == "blocked":
            pg.wait_for_timeout(500)                               # let the CSP console line arrive
        refused = [c for c in console if "frame-ancestors" in c or "Refused to frame" in c]
        res = {"state": state, "frame_url": url, "title": title, "refused_console": refused,
               "secs": round(time.time() - t0, 2), "page": pg}
        return res

    def _record(self, key, res):
        EVIDENCE.setdefault("browser", {})[key] = {k: v for k, v in res.items() if k != "page"}

    def test_06_browser_hub_loads_foreign_blocked(self):
        sp = self._browser()
        with sp() as pw:
            br = pw.chromium.launch()
            try:
                ctx = br.new_context(viewport={"width": 1280, "height": 900})
                ok = self._frame(ctx, self.hub.origin + "/frame.html?n=b")
                self._record("B hub origin", ok)
                self.assertEqual(ok["state"], "loaded", ok)
                self.assertTrue(ok["frame_url"].startswith("http://127.0.0.1:%d/lab" % self.b["port"]))
                self.assertEqual(ok["refused_console"], [])

                bad = self._frame(ctx, self.foreign.origin + "/frame.html?n=b", timeout=30)
                self._record("B foreign origin (other port)", bad)
                self.assertEqual(bad["state"], "blocked", bad)
                self.assertTrue(bad["refused_console"], "Chromium should say why the frame was refused")

                other_host = "http://localhost:%d/frame.html?n=b" % self.hub.port
                bad2 = self._frame(ctx, other_host, timeout=30)
                self._record("B localhost:<hub port> (other host)", bad2)
                self.assertEqual(bad2["state"], "blocked", bad2)

                # JupyterLab's own nested frames (files/ viewers): a files/ page inside the framed lab.
                # frame-ancestors checks every ancestor: the lab (Jupyter's origin = 'self') and the hub.
                nested = self._nested(ok["page"], self.b)
                self._record("B nested files/ frame inside the framed lab", nested)
                self.assertEqual(nested["title"], "inner-ok", nested)
            finally:
                br.close()

    def _nested(self, pg, j, timeout=30):
        """Add an iframe to files/inner.html inside the framed lab; return what it became."""
        lab = [f for f in pg.frames if f != pg.main_frame][0]
        src = "http://127.0.0.1:%d/files/inner.html?token=%s" % (j["port"], j["token"])
        lab.evaluate("""(src) => { const f = document.createElement('iframe'); f.id = 'lp-nested';
                        f.src = src; document.body.appendChild(f); }""", src)
        inner = lab.wait_for_selector("#lp-nested", state="attached", timeout=timeout * 1000).content_frame()
        end, url, title = time.time() + timeout, None, None
        while time.time() < end:
            url = inner.url
            if url.startswith("chrome-error://"):
                return {"state": "blocked", "frame_url": url, "title": None}
            if "inner.html" in url:
                try:
                    title = inner.evaluate("document.title")
                except Exception:
                    title = None
                if title:
                    return {"state": "loaded", "frame_url": url, "title": title}
            pg.wait_for_timeout(250)              # not time.sleep: the sync API only takes in frame events inside calls
        return {"state": "pending", "frame_url": url, "title": title}

    def test_07_browser_option_a_and_hub_only_control(self):
        sp = self._browser()
        with sp() as pw:
            br = pw.chromium.launch()
            try:
                ctx = br.new_context(viewport={"width": 1280, "height": 900})
                # option A ('self' only): the hub page cannot show JupyterLab at all
                a = self._frame(ctx, self.hub.origin + "/frame.html?n=a", timeout=30)
                self._record("A hub origin", a)
                self.assertEqual(a["state"], "blocked", a)
                top = ctx.new_page()                       # A still works as a top-level tab
                top.goto(self.a["url"], wait_until="load", timeout=60000)
                top.wait_for_selector(".jp-LabShell, #jp-main-dock-panel", timeout=60000)
                EVIDENCE.setdefault("browser", {})["A top-level tab"] = {"state": "loaded"}

                # control, hub only (no 'self'): the lab loads in the hub, but its own nested files/ frame is refused
                c = self._frame(ctx, self.hub.origin + "/frame.html?n=c")
                self._record("hub-only hub origin", c)
                self.assertEqual(c["state"], "loaded", c)
                n = self._nested(c["page"], self.c)
                self._record("hub-only nested files/ frame inside the framed lab", n)
                self.assertEqual(n["state"], "blocked", n)
            finally:
                br.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
