"""Windows-first end to end checks for three hub pieces (run the same on Windows CI, under wine, and on macOS/Linux):

1. HubStateDirE2E: the real `lpws hub` binary keeps a folder's server state in
   <hub dir>/ws/<slug>-<hash>/<kind>, where <hub dir> is $LP_HOME/hub or <HOME>/.logicpacks/hub, <slug> is the folder
   name made lowercase ASCII with '-' between words, and <hash> is the low 32 bits of FNV-1a 64 of the hub's canonical
   path string (on Windows the verbatim form \\\\?\\C:\\...), 8 hex digits. Same folder = same dir, another folder with the
   same name = another dir, another kind = a sibling. The test reproduces the rule in Python and checks what the
   binary wrote on disk (it opens the jupyter and creative kinds against stand-in program files that cannot start, so
   nothing is downloaded and nothing keeps running: the hub makes the state dir before it starts the child).
   Binary: $LPWS_BIN, else lpc's cached lpws (lp.lpc.binaries.cached), else skipped ($LPC_WIN_E2E_REQUIRE=1 fails instead).
2. UvbootPinnedE2E: `python -m lp.uvboot ensure --json` downloads the pinned uv for this OS/arch into a temp LP_HOME,
   checks its sha256 before unpacking, the installed uv runs and is the pinned version; a wrong pin is refused and leaves
   nothing behind. Real network: runs when $LP_UVBOOT_REAL=1 (skipped otherwise, so the main suite adds no download).
3. JupyterCliE2E: `python -m lp.jupyterlocal start --json --root DIR --port 0` -> GET <url> answers 200 with the hub's
   frame-ancestors policy -> `stop --json` -> the port no longer answers and the state file is gone. Through a stand-in
   JupyterLab (a tiny Python HTTP server behind a stand-in uv) always; with the real uv + JupyterLab when
   $LP_JUPYTER_REAL=1 (first run downloads jupyterlab into uv's cache).

Under wine the maintainers' runner marks the known wine gaps (expected failures or skips, each with its reason).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

WIN = os.name == "nt"
EXE = ".exe" if WIN else ""


def _rmtree(path):
    tmp = os.path.realpath(tempfile.gettempdir())
    if path and os.path.realpath(path).startswith(tmp):
        shutil.rmtree(path, ignore_errors=True)


def _clean_env(**extra):
    env = dict(os.environ)
    for k in ("LP_HOME", "LP_UV", "LP_UV_URL_BASE", "LPC_HUB_ORIGIN", "LPC_M70", "LPC_PYTHON", "JUPYTER_TOKEN"):
        env.pop(k, None)
    env.update(PYTHONPATH=ROOT, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", LPC_NO_BROWSER="1",
               LOGICPACKS_BASE_URL="http://127.0.0.1:9", LPD_API="http://127.0.0.1:9", LP_NO_UPDATE_CHECK="1")
    env.update(extra)
    return env


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(method, url, body=None, headers=None, timeout=20):
    """(status, headers dict, body bytes); HTTP errors are answers, not exceptions."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _opener().open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, dict(e.headers), e.read()


def _port_answers(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


# ============================================================ 1. lpws hub state dir

def fnv1a64(data):
    h = 0xcbf29ce484222325
    for b in data:
        h ^= b
        h = (h * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return h


def hub_slug(name):
    """lpws hub::slug: lowercase, ASCII letters/digits kept, one '-' for any run of anything else, trimmed, 40 chars."""
    out = ""
    for c in name.lower():
        if c.isascii() and c.isalnum():
            out += c
        elif out and not out.endswith("-"):
            out += "-"
    return out.strip("-")[:40].rstrip("-")


def hub_state_leaf(canonical):
    """<slug>-<hash8> for the hub's canonical folder path string."""
    s = canonical[4:] if canonical.startswith("\\\\?\\") else canonical
    s = s.replace("\\", "/").rstrip("/")
    # Rust's Path::file_name(): None for a root or a bare drive ("/", "C:\\") -> "root"
    name = "" if (not s or (len(s) == 2 and s[1] == ":")) else s.rsplit("/", 1)[-1]
    return "%s-%08x" % (hub_slug(name) or "root", fnv1a64(canonical.encode("utf-8")) & 0xFFFFFFFF)


def _lpws_bin():
    p = os.environ.get("LPWS_BIN")
    if p:
        return p if os.path.isfile(p) else None
    try:
        from lp.lpc import binaries
        return binaries.cached("lpws")
    except Exception:
        return None


_BIN = _lpws_bin()
_NO_BIN = None if _BIN else "no lpws binary (set LPWS_BIN, or run `lpc doctor --fetch`)"
if _NO_BIN and os.environ.get("LPC_WIN_E2E_REQUIRE") == "1":
    _NO_BIN = None   # fail loudly below instead of skipping


class HubSlugRule(unittest.TestCase):
    """The Python copy of the rule, pinned against hub.rs's own unit test values."""

    def test_slug(self):
        self.assertEqual(hub_slug("My Cool App!"), "my-cool-app")
        self.assertEqual(hub_slug("  --x--  "), "x")
        self.assertEqual(hub_slug("My App é项目"), "my-app")
        self.assertEqual(hub_slug("项目"), "")
        self.assertEqual(hub_slug("a" * 39 + " b"), "a" * 39)

    def test_leaf(self):
        self.assertEqual(hub_state_leaf("/tmp/x"), "x-%08x" % (fnv1a64(b"/tmp/x") & 0xFFFFFFFF))
        self.assertEqual(hub_state_leaf("C:\\"), "root-%08x" % (fnv1a64(b"C:\\") & 0xFFFFFFFF))
        self.assertTrue(hub_state_leaf("\\\\?\\C:\\Users\\a\\My App").startswith("my-app-"))
        self.assertNotEqual(hub_state_leaf("\\\\?\\C:\\a\\My App"), hub_state_leaf("\\\\?\\C:\\b\\My App"))


@unittest.skipIf(_NO_BIN, _NO_BIN or "")
class HubStateDirE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _BIN:
            raise AssertionError("LPC_WIN_E2E_REQUIRE=1 but no lpws binary (LPWS_BIN or lpc's cache)")
        cls.tmp = tempfile.mkdtemp(prefix="lpws-hubstate-")
        cls.fake = os.path.join(cls.tmp, "fakebin")
        os.makedirs(cls.fake)
        # stand-ins that exist (the hub's which() / LPC_M70 check is_file) but cannot start: no download, no child left
        for n in ("uv" + EXE, "m70" + EXE):
            with open(os.path.join(cls.fake, n), "wb"):
                pass
        cls.hubs = []

    @classmethod
    def tearDownClass(cls):
        for h in cls.hubs:
            cls._stop(h)
        _rmtree(cls.tmp)

    @staticmethod
    def _stop(h):
        proc, port, cookie = h
        if proc.poll() is None:
            try:
                _http("POST", "http://127.0.0.1:%d/api/quit" % port, {}, {"X-LP-Hub": "1", "Cookie": cookie}, timeout=5)
            except OSError:
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)

    def _hub(self, lp_home=None):
        """Start a hub for self.home (LP_HOME optional); returns (proc, port, cookie) signed in as the owner."""
        log = os.path.join(self.tmp, "hub-%d.log" % len(self.hubs))
        extra = {"HOME": self.home, "USERPROFILE": self.home, "PATH": self.fake + os.pathsep + os.environ.get("PATH", ""),
                 "LPC_M70": os.path.join(self.fake, "m70" + EXE)}
        if lp_home:
            extra["LP_HOME"] = lp_home
        env = _clean_env(**extra)
        kw = {}
        if WIN:
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with open(log, "wb") as out:    # a file, not a pipe: under wine a pipe reader would wait on the hub's children
            proc = subprocess.Popen([_BIN, "hub", "--port", "0", "--no-browser", "--idle-min", "0"], cwd=self.tmp, env=env,
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **kw)
        end, url = time.time() + 60, None
        while time.time() < end and url is None:
            with open(log, "rb") as f:
                for line in f.read().decode("utf-8", "replace").splitlines():
                    if line.startswith("LogicPacks is open: "):
                        url = line.split(": ", 1)[1].strip()
            if proc.poll() is not None and url is None:
                break
            time.sleep(0.1)
        if not url:
            proc.kill()
            with open(log, "rb") as f:
                self.fail("lpws hub did not start: %s" % f.read().decode("utf-8", "replace")[-800:])
        port = int(url.split("127.0.0.1:", 1)[1].split("/", 1)[0])
        token = url.split("#token=", 1)[1].split("&", 1)[0]
        st, hd, b = _http("POST", "http://127.0.0.1:%d/api/pair" % port, {"token": token}, {"X-LP-Hub": "1"})
        self.assertEqual(st, 200, b)
        cookie = hd.get("Set-Cookie", "").split(";", 1)[0]
        self.assertTrue(cookie, hd)
        h = (proc, port, cookie)
        self.hubs.append(h)
        return h

    def _canonical(self, h, folder):
        _, port, cookie = h
        q = urllib.request.quote(folder, safe="")
        st, _, b = _http("GET", "http://127.0.0.1:%d/api/folder?path=%s" % (port, q), headers={"Cookie": cookie})
        self.assertEqual(st, 200, b)
        return json.loads(b)["path"]

    def _open(self, h, folder, kind):
        _, port, cookie = h
        st, _, b = _http("POST", "http://127.0.0.1:%d/api/open" % port, {"path": folder, "kind": kind},
                         {"X-LP-Hub": "1", "Cookie": cookie}, timeout=30)
        # the stand-in cannot start: the hub answers with an error (422), after it made the state dir
        self.assertIn(st, (200, 422), b)
        return st, json.loads(b or b"{}")

    def _ws(self, hub_dir):
        p = os.path.join(hub_dir, "ws")
        return sorted(os.listdir(p)) if os.path.isdir(p) else []

    def setUp(self):
        self.home = os.path.join(tempfile.mkdtemp(prefix="home-", dir=self.tmp), "user home")   # a space, as real profiles can have
        os.makedirs(self.home)

    def _check(self, hub_dir, lp_home=None):
        h = self._hub(lp_home)
        base = tempfile.mkdtemp(prefix="projects-", dir=self.tmp)
        a = os.path.join(base, "one", "My App é项目")
        b = os.path.join(base, "two", "My App é项目")
        for d in (a, b):
            os.makedirs(d)
        ca = self._canonical(h, a)
        # the hub's canonical path is the folder itself (Windows: Rust's verbatim \\?\ form)
        plain = ca[4:] if WIN and ca.startswith("\\\\?\\") else ca
        self.assertEqual(os.path.normcase(plain), os.path.normcase(os.path.realpath(a)))
        if WIN:
            self.assertTrue(ca.startswith("\\\\?\\"), ca)
        leaf = hub_state_leaf(ca)
        self.assertRegex(leaf, r"^my-app-[0-9a-f]{8}$")

        self._open(h, a, "jupyter")
        want = os.path.join(hub_dir, "ws", leaf, "jupyter")
        self.assertTrue(os.path.isdir(want), "%s not made; ws has %s" % (want, self._ws(hub_dir)))
        self.assertTrue(os.path.isfile(os.path.join(want, "log.txt")))
        self.assertEqual(self._ws(hub_dir), [leaf])

        self._open(h, a, "jupyter")                  # same folder again: the same dir, nothing new
        self.assertEqual(self._ws(hub_dir), [leaf])

        self._open(h, a, "creative")                 # another kind: a sibling under the same <slug>-<hash>
        self.assertTrue(os.path.isdir(os.path.join(hub_dir, "ws", leaf, "creative")))
        self.assertEqual(sorted(os.listdir(os.path.join(hub_dir, "ws", leaf))), ["creative", "jupyter"])

        self._open(h, b, "jupyter")                  # same name, other parent: another hash
        lb = hub_state_leaf(self._canonical(h, b))
        self.assertNotEqual(lb, leaf)
        self.assertTrue(lb.startswith("my-app-"))
        self.assertTrue(os.path.isdir(os.path.join(hub_dir, "ws", lb, "jupyter")))
        self.assertEqual(self._ws(hub_dir), sorted([leaf, lb]))
        self._stop(h)
        self.hubs.remove(h)

    def test_state_dir_under_home(self):
        """No LP_HOME: <HOME>/.logicpacks/hub/ws/<slug>-<hash>/<kind>."""
        self._check(os.path.join(self.home, ".logicpacks", "hub"))

    def test_state_dir_under_lp_home(self):
        """LP_HOME set (with a space and non-ASCII): $LP_HOME/hub/ws/<slug>-<hash>/<kind>, nothing under HOME."""
        lp_home = os.path.join(self.tmp, "LP home é")
        os.makedirs(lp_home)
        self._check(os.path.join(lp_home, "hub"), lp_home=lp_home)
        self.assertFalse(os.path.isdir(os.path.join(self.home, ".logicpacks", "hub", "ws")))


# ============================================================ 2. lp.uvboot: the pinned uv, sha256-checked

def _uvboot(args, lp_home, cwd, extra=None):
    empty = os.path.join(cwd, "emptypath")
    os.makedirs(empty, exist_ok=True)
    path = empty
    if WIN:   # Windows needs its system folder on PATH for DLL loading of the Python itself
        path = empty + os.pathsep + os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    env = _clean_env(LP_HOME=lp_home, PATH=path, **(extra or {}))
    return subprocess.run([sys.executable, "-m", "lp.uvboot"] + args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=600)


@unittest.skipUnless(os.environ.get("LP_UVBOOT_REAL") == "1", "real uv download: set LP_UVBOOT_REAL=1")
class UvbootPinnedE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-uvboot-e2e-")

    def tearDown(self):
        _rmtree(self.tmp)

    def test_pinned_download_sha_checked_into_temp_home(self):
        from lp import uvboot
        home = os.path.join(self.tmp, "lp home")
        r = _uvboot(["ensure", "--json"], home, self.tmp)
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        out = json.loads(r.stdout)
        want = os.path.join(home, "bin", "uv" + EXE)
        self.assertTrue(out["ok"] and out["downloaded"], out)
        self.assertEqual(os.path.normcase(out["uv"]), os.path.normcase(want))
        self.assertEqual(out["version"], uvboot.UV_VERSION)
        asset, sha = uvboot.PINNED[uvboot.target()]
        self.assertTrue(asset.endswith(".zip") if WIN else asset.endswith(".tar.gz"), asset)
        v = subprocess.run([want, "--version"], capture_output=True, text=True, timeout=60)
        self.assertEqual(v.returncode, 0, v.stderr)
        self.assertTrue(v.stdout.startswith("uv " + uvboot.UV_VERSION), v.stdout)
        self.assertEqual(sorted(n for n in os.listdir(os.path.join(home, "bin")) if n.startswith(".uvboot-")), [])
        r2 = _uvboot(["ensure", "--json"], home, self.tmp)      # second time: no download
        out2 = json.loads(r2.stdout)
        self.assertEqual((r2.returncode, out2["downloaded"]), (0, False), r2.stdout)

    def test_wrong_pin_is_refused_and_nothing_is_left(self):
        """The real archive against a wrong sha256: exit 1, 'sha256 mismatch', no uv, no temp folder."""
        home = os.path.join(self.tmp, "lp home")
        code = ("import sys, runpy; from lp import uvboot; k = uvboot.target(); a, s = uvboot.PINNED[k]; "
                "uvboot.PINNED[k] = (a, '0' * 64); sys.argv = ['lp.uvboot', 'ensure', '--json']; "
                "sys.exit(uvboot.main())")
        empty = os.path.join(self.tmp, "emptypath")
        os.makedirs(empty)
        path = empty
        if WIN:
            path = empty + os.pathsep + os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        r = subprocess.run([sys.executable, "-c", code], cwd=self.tmp, env=_clean_env(LP_HOME=home, PATH=path),
                           capture_output=True, text=True, timeout=600)
        if r.returncode == 3:
            self.skipTest("offline: " + r.stdout.strip())
        self.assertEqual(r.returncode, 1, (r.stdout, r.stderr))
        out = json.loads(r.stdout)
        self.assertEqual((out["ok"], out["error"]), (False, "failed"))
        self.assertIn("sha256 mismatch", out["message"])
        bdir = os.path.join(home, "bin")
        self.assertEqual(os.listdir(bdir) if os.path.isdir(bdir) else [], [])


# ============================================================ 3. lp.jupyterlocal: start -> 200 -> stop

# every stand-in process appends its pid to $FAKE_PIDS, so tearDown can end them even when stop() could not
FAKE_LAB = r"""
import http.server, json, os, sys
with open(os.environ["FAKE_PIDS"], "a") as f:
    f.write("%d\n" % os.getpid())
args = sys.argv[1:]
port = int([a for a in args if a.startswith("--port=")][0].split("=", 1)[1])
csp = None
for a in args:
    if a.startswith("--ServerApp.tornado_settings="):
        csp = json.loads(a.split("=", 1)[1])["headers"]["Content-Security-Policy"]
tok = os.environ["JUPYTER_TOKEN"]
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        ok = ("token=" + tok) in self.path or self.headers.get("Authorization") == "token " + tok
        self.send_response(200 if ok else 403)
        self.send_header("Content-Security-Policy", csp or "frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(b"<html>JupyterLab stand-in</html>" if ok else b"no")
print("stand-in jupyter-lab on", port, flush=True)
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""

FAKE_UV = r"""
import os, subprocess, sys
with open(os.environ["FAKE_PIDS"], "a") as f:
    f.write("%d\n" % os.getpid())
a = sys.argv[1:]
if a[:4] != ["tool", "run", "--from", "jupyterlab"] or a[4] != "jupyter-lab":
    sys.exit("stand-in uv: unexpected " + " ".join(a))
sys.exit(subprocess.call([sys.executable, os.environ["FAKE_LAB"]] + a[5:]))
"""


def _kill(pid):
    try:
        if WIN:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)
        os.kill(pid, 9 if not WIN else 15)   # Windows: TerminateProcess
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


class JupyterCliE2E(unittest.TestCase):
    real = os.environ.get("LP_JUPYTER_REAL") == "1"
    origin = "http://127.0.0.1:4821"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-jl-e2e-")
        self.home = os.path.join(self.tmp, "lp home")
        self.proj = os.path.join(self.tmp, "my notebooks é")
        os.makedirs(self.proj)
        self.pids = os.path.join(self.tmp, "pids.txt")
        self.extra = {"LP_HOME": self.home, "FAKE_PIDS": self.pids}
        self.started_pid = None
        if self.real and os.environ.get("LP_UV"):       # the real uv the job installed (lp.uvboot ensure)
            self.extra["LP_UV"] = os.environ["LP_UV"]
        if not self.real:
            lab = os.path.join(self.tmp, "fake_lab.py")
            with open(lab, "w", encoding="utf-8") as f:
                f.write(FAKE_LAB)
            uvpy = os.path.join(self.tmp, "fake_uv.py")
            with open(uvpy, "w", encoding="utf-8") as f:
                f.write(FAKE_UV)
            if WIN:
                self.uv = os.path.join(self.tmp, "uv.cmd")
                with open(self.uv, "w") as f:
                    f.write('@"%s" "%s" %%*\r\n' % (sys.executable, uvpy))
            else:
                self.uv = os.path.join(self.tmp, "uv")
                with open(self.uv, "w") as f:
                    f.write("#!%s\n%s" % (sys.executable, FAKE_UV))
                os.chmod(self.uv, 0o755)
            self.extra.update(LP_UV=self.uv, FAKE_LAB=lab)

    def tearDown(self):
        self._cli("stop", "--root", self.proj, "--json")
        pids = [self.started_pid] if self.started_pid else []
        try:
            with open(self.pids) as f:
                pids += [int(x) for x in f.read().split()]
        except (OSError, ValueError):
            pass
        for pid in pids:
            _kill(pid)
        _rmtree(self.tmp)

    def _cli(self, *args):
        """Output through files, not pipes: JupyterLab outlives this call and would hold a pipe open (under wine the
        reader then waits for it to exit)."""
        out, err = os.path.join(self.tmp, "cli.out"), os.path.join(self.tmp, "cli.err")
        with open(out, "wb") as o, open(err, "wb") as e:
            rc = subprocess.call([sys.executable, "-m", "lp.jupyterlocal"] + list(args), cwd=self.tmp,
                                 env=_clean_env(**self.extra), stdin=subprocess.DEVNULL, stdout=o, stderr=e, timeout=900)
        with open(out, encoding="utf-8", errors="replace") as o, open(err, encoding="utf-8", errors="replace") as e:
            return subprocess.CompletedProcess(args, rc, o.read(), e.read())

    def _start(self):
        r = self._cli("start", "--json", "--root", self.proj, "--port", "0", "--hub-origin", self.origin,
                      "--timeout", "600" if self.real else "60")
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        j = json.loads(r.stdout)
        self.assertTrue(j["ok"], j)
        self.started_pid = j["pid"]
        return j

    def test_start_answers_200_framed_for_the_hub(self):
        """start --json -> the lab URL answers 200 with frame-ancestors 'self' <hub>, no X-Frame-Options; no token: 403."""
        j = self._start()
        port, token = j["port"], j["token"]
        self.assertTrue(j["url"].startswith("http://127.0.0.1:%d/" % port), j["url"])
        st, hd, _ = _http("GET", j["url"])
        self.assertEqual(st, 200)
        self.assertEqual(hd.get("Content-Security-Policy", "").split(";")[0], "frame-ancestors 'self' %s" % self.origin)
        self.assertIsNone(hd.get("X-Frame-Options"))
        st, _, _ = _http("GET", "http://127.0.0.1:%d/api/status" % port)
        self.assertEqual(st, 403)
        with open(j["log"], encoding="utf-8", errors="replace") as f:
            self.assertNotIn(token, f.read())

    def test_status_then_stop_ends_it(self):
        """start -> status says running -> stop --json stops it -> the port is closed and status says not running."""
        j = self._start()
        port = j["port"]
        self.assertEqual(_http("GET", j["url"])[0], 200)
        s = self._cli("status", "--json", "--root", self.proj)
        self.assertEqual(s.returncode, 0, (s.stdout, s.stderr))
        self.assertTrue(json.loads(s.stdout)["running"])
        p = self._cli("stop", "--json", "--root", self.proj)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        self.assertTrue(json.loads(p.stdout)["stopped"], p.stdout)
        end = time.time() + 15
        while time.time() < end and _port_answers(port):
            time.sleep(0.2)
        self.assertFalse(_port_answers(port), "JupyterLab still answers after stop")
        s = self._cli("status", "--json", "--root", self.proj)
        self.assertEqual(s.returncode, 1)
        self.assertFalse(json.loads(s.stdout)["running"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
