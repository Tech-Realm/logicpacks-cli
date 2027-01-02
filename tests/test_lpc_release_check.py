"""scripts/lpc_release_check.py: the read-only check of what the one-line lpc install gives on each OS.

Unit tests for the parsers and a local stand-in of every service (site, PyPI, GitHub releases, uv, raw, API) served by
a real HTTP server; the end-to-end tests run the real script as a child process against it and read its --json.
The live run (real logicpacks.io, PyPI, GitHub; GET only) is opt-in:

    LPC_RELEASE_CHECK_LIVE=1 python3 -m unittest tests.test_lpc_release_check -v
"""
import hashlib
import http.server
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "lpc_release_check.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import lpc_release_check as rc  # noqa: E402

LIVE = os.environ.get("LPC_RELEASE_CHECK_LIVE") == "1"


def read(p):
    with open(os.path.join(ROOT, p), "rb") as f:
        return f.read()


SH = read("install/install.sh")
PS1 = read("install/install.ps1")
SH_PINS = rc.parse_installer("sh", SH.decode())
PS_PINS = rc.parse_installer("ps1", PS1.decode())
PIN = SH_PINS["pin"]
BINV = "9.9.9"
BIN = b"\x7fELF-fake-binary-bytes" * 10


def wheel(with_lpc=True, binv=BINV):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        eps = "[console_scripts]\nlogicpacks = lp.cli:main\n" + ("lpc = lp.lpc.main:entry\n" if with_lpc else "")
        z.writestr("logicpacks-%s.dist-info/entry_points.txt" % PIN, eps)
        z.writestr("lp/lpc/binaries.py", 'REPO = "Tech-Realm/logicpacks-cli"\nBIN_VERSION = "%s"\n' % binv)
    return b.getvalue()


class Handler(http.server.BaseHTTPRequestHandler):
    routes = {}
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Handler.seen.append(("GET", self.path))
        st, body = Handler.routes.get(self.path.split("?")[0], (404, b"not found"))
        rng = self.headers.get("Range")
        if st == 200 and rng and re.fullmatch(r"bytes=0-0", rng):
            self.send_response(206)
            self.send_header("Content-Range", "bytes 0-0/%d" % len(body))
            self.send_header("Content-Length", "1")
            self.end_headers()
            self.wfile.write(body[:1])
            return
        self.send_response(st)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self):
        Handler.seen.append((self.command, self.path))
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _refuse


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):  # skip HTTPServer's socket.getfqdn(): slow reverse DNS on some Macs
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Fixture:
    """Every service the one-liner touches, all ready: each test breaks one thing."""

    def __init__(self, base):
        self.base = base
        r = {}
        r["/site/install.sh"] = (200, SH)
        r["/site/install.ps1"] = (200, PS1)
        for pins, ext in ((SH_PINS, "tar.gz"), (PS_PINS, "zip")):
            for t, s in pins["sums"].items():
                r["/uv/%s/uv-%s.%s.sha256" % (pins["uv"], t, ext)] = (200, ("%s  uv-%s.%s\n" % (s, t, ext)).encode())
        w = wheel()
        self.set_wheel(r, w)
        r["/pypi/pypi/logicpacks/json"] = (200, json.dumps({"info": {"version": PIN}}).encode())
        files = {}
        for n in rc.REQUIRED_BINS + ("cloudflared",):
            for _p, o, a, _k, _t, _e in rc.PLATFORMS:
                k = "%s-%s-%s" % (n, o, a)
                files[k] = {"url": k + (".exe" if o == "windows" else ""), "sha256": hashlib.sha256(BIN).hexdigest(), "size": len(BIN)}
                r["/gh/Tech-Realm/logicpacks-cli/releases/download/bin-v%s/%s" % (BINV, files[k]["url"])] = (200, BIN)
        self.files = files
        self.set_manifest(r, files)
        r["/gh/Tech-Realm/logicpacks-cli/releases/download/bin-latest/manifest.json"] = (200, json.dumps({"version": BINV, "files": files}).encode())
        r["/raw/Tech-Realm/homebrew-tap/HEAD/Formula/lpc.rb"] = (200, ('url "https://files.pythonhosted.org/x/logicpacks-%s.tar.gz"' % PIN).encode())
        r["/api/v1/health"] = (200, b'{"ok": true}')
        self.r = r

    def set_wheel(self, r, w, requires=">=3.9"):
        r["/files/logicpacks-%s-py3-none-any.whl" % PIN] = (200, w)
        r["/pypi/pypi/logicpacks/%s/json" % PIN] = (200, json.dumps({
            "info": {"version": PIN, "requires_python": requires},
            "urls": [{"packagetype": "bdist_wheel", "filename": "logicpacks-%s-py3-none-any.whl" % PIN,
                      "url": self.base + "/files/logicpacks-%s-py3-none-any.whl" % PIN, "size": len(w),
                      "digests": {"sha256": hashlib.sha256(w).hexdigest()}},
                     {"packagetype": "sdist", "filename": "logicpacks-%s.tar.gz" % PIN, "url": self.base + "/files/x.tar.gz"}]}).encode())

    def set_manifest(self, r, files):
        r["/gh/Tech-Realm/logicpacks-cli/releases/download/bin-v%s/manifest.json" % BINV] = (
            200, json.dumps({"schema": 1, "version": BINV, "files": files}).encode())


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.fx = Fixture(self.base)
        Handler.routes = self.fx.r
        Handler.seen = []

    def ep(self, **over):
        b = self.base
        d = {"site": b + "/site", "pypi": b + "/pypi", "github": b + "/gh", "uv_base": b + "/uv", "raw": b + "/raw", "api": b + "/api"}
        d.update(over)
        return d

    def run_check(self, platforms=rc.PLATFORM_NAMES, **over):
        return rc.Checker(self.ep(**over), timeout=5).run(platforms)

    def by(self, r):
        return {p["platform"]: p for p in r["platforms"]}

    def chk(self, p, name):
        return next(c for c in p["checks"] if c["name"] == name)


class Parsers(unittest.TestCase):
    def test_repo_installers_parse(self):
        self.assertTrue(re.fullmatch(r"\d+\.\d+\.\d+(\.\d+)?", PIN))
        self.assertEqual(SH_PINS["pin"], PS_PINS["pin"], "install.sh and install.ps1 pin the same logicpacks")
        self.assertEqual(set(SH_PINS["sums"]), {p[4] for p in rc.PLATFORMS if p[3] == "sh"})
        self.assertEqual(set(PS_PINS["sums"]), {p[4] for p in rc.PLATFORMS if p[3] == "ps1"})
        self.assertIsNone(rc.parse_installer("sh", "#!/bin/sh\n# older lp installer, lp.pyz\n"))

    def test_binaries_py(self):
        self.assertEqual(rc.parse_binaries_py('REPO = "a/b"\nBIN_VERSION = "0.1.0"\n'), ("0.1.0", "a/b"))
        v, repo = rc.parse_binaries_py(read("lp/lpc/binaries.py").decode())
        self.assertTrue(v and repo)

    def test_python_allowed(self):
        self.assertTrue(rc.python_allowed(">=3.9", "3.12"))
        self.assertTrue(rc.python_allowed(">=3.8,<4", "3.12"))
        self.assertFalse(rc.python_allowed(">=3.13", "3.12"))
        self.assertFalse(rc.python_allowed("<3.12", "3.12"))
        self.assertTrue(rc.python_allowed("==3.*", "3.12"))
        self.assertFalse(rc.python_allowed("!=3.12.*", "3.12"))

    def test_bad_args_exit_2(self):
        import contextlib
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(rc.main(["--platform", "plan9"]), 2)
            self.assertEqual(rc.main(["--timeout", "0"]), 2)
        self.assertIn("invalid choice", err.getvalue())


class Scenarios(ServerCase):
    def test_all_ready(self):
        r = self.run_check()
        self.assertEqual(r["exit_code"], 0, json.dumps(r, indent=1))
        self.assertEqual(r["summary"]["ready"], 6)
        for p in r["platforms"]:
            self.assertEqual(p["verdict"], "ready")
            self.assertEqual(p["installer_source"], "live")
            self.assertEqual(p["pin"], PIN)
            self.assertIn("native binaries v" + BINV, self.chk(p, "pypi")["detail"])
            self.assertTrue(self.chk(p, "installer")["same_as_repo"])
        self.assertTrue(r["api_up"])
        self.assertTrue(r["read_only"])

    def test_only_get_requests(self):
        self.run_check()
        self.assertTrue(Handler.seen)
        self.assertEqual({m for m, _p in Handler.seen}, {"GET"})

    def test_site_serves_old_lp_installer(self):
        self.fx.r["/site/install.sh"] = (200, b"#!/bin/sh\n# LogicPacks installer\n# downloads lp.pyz named in the release manifest\n")
        b = self.by(self.run_check())
        for n in ("macos-arm64", "linux-x64", "linux-arm64", "macos-x64"):
            self.assertEqual(b[n]["verdict"], "broken")
            self.assertIn("older lp CLI", b[n]["gives"])
            self.assertEqual(b[n]["installer_source"], "repo")
        self.assertEqual(b["windows-x64"]["verdict"], "ready")

    def test_installer_404(self):
        self.fx.r.pop("/site/install.ps1")
        r = self.run_check()
        b = self.by(r)
        self.assertEqual(b["windows-x64"]["verdict"], "broken")
        self.assertIn("HTTP 404", b["windows-x64"]["gives"])
        self.assertEqual(r["exit_code"], 1)

    def test_live_installer_differs(self):
        self.fx.r["/site/install.sh"] = (200, SH.replace(('LPC_VERSION_PIN="%s"' % PIN).encode(), b'LPC_VERSION_PIN="0.0.1"'))
        b = self.by(self.run_check(["linux-x64"]))
        c = self.chk(b["linux-x64"], "installer")
        self.assertEqual(c["status"], "warn")
        self.assertIn("repo pins pin %s" % PIN, c["detail"])
        self.assertEqual(b["linux-x64"]["pin"], "0.0.1", "the live pin is what a user gets")
        self.assertEqual(b["linux-x64"]["verdict"], "broken")  # 0.0.1 is not on the stand-in PyPI

    def test_pin_not_on_pypi(self):
        self.fx.r.pop("/pypi/pypi/logicpacks/%s/json" % PIN)
        self.fx.r["/pypi/pypi/logicpacks/json"] = (200, b'{"info": {"version": "1.0.46"}}')
        r = self.run_check()
        self.assertEqual(r["summary"]["broken"], 6)
        self.assertIn("latest there: 1.0.46", r["platforms"][0]["gives"])

    def test_wheel_without_lpc(self):
        self.fx.set_wheel(self.fx.r, wheel(with_lpc=False))
        r = self.run_check(["macos-arm64"])
        self.assertEqual(r["platforms"][0]["verdict"], "broken")
        self.assertIn("no `lpc` command", r["platforms"][0]["gives"])

    def test_requires_python_too_new(self):
        self.fx.set_wheel(self.fx.r, wheel(), requires=">=3.13")
        r = self.run_check(["macos-arm64"])
        self.assertEqual(r["platforms"][0]["verdict"], "broken")

    def test_windows_binaries_missing(self):
        files = {k: v for k, v in self.fx.files.items() if "-windows-" not in k}
        self.fx.set_manifest(self.fx.r, files)
        b = self.by(self.run_check())
        for n in ("windows-x64", "windows-arm64"):
            self.assertEqual(b[n]["verdict"], "partial")
            self.assertIn("not the local workspace", b[n]["gives"])
            self.assertEqual(self.chk(b[n], "binaries")["missing"], ["lpws", "m70"])
        self.assertEqual(b["linux-x64"]["verdict"], "ready")

    def test_binary_file_missing_or_wrong_size(self):
        self.fx.r.pop("/gh/Tech-Realm/logicpacks-cli/releases/download/bin-v%s/lpws-linux-arm64" % BINV)
        self.fx.r["/gh/Tech-Realm/logicpacks-cli/releases/download/bin-v%s/m70-darwin-x64" % BINV] = (200, BIN + b"x")
        b = self.by(self.run_check())
        self.assertEqual(b["linux-arm64"]["verdict"], "partial")
        self.assertIn("lpws HTTP 404", b["linux-arm64"]["gives"])
        self.assertEqual(b["macos-x64"]["verdict"], "partial")
        self.assertIn("manifest says", b["macos-x64"]["gives"])

    def test_no_binaries_release(self):
        self.fx.r.pop("/gh/Tech-Realm/logicpacks-cli/releases/download/bin-v%s/manifest.json" % BINV)
        r = self.run_check()
        self.assertEqual(r["summary"]["partial"], 6)
        self.assertIn("no release bin-v%s" % BINV, r["platforms"][0]["gives"])

    def test_uv_checksum_mismatch(self):
        t = "x86_64-unknown-linux-musl"
        self.fx.r["/uv/%s/uv-%s.tar.gz.sha256" % (SH_PINS["uv"], t)] = (200, b"0" * 64 + b"  x\n")
        b = self.by(self.run_check(["linux-x64", "linux-arm64"]))
        self.assertEqual(b["linux-x64"]["verdict"], "partial")
        self.assertIn("already installed", b["linux-x64"]["gives"])
        self.assertEqual(b["linux-arm64"]["verdict"], "ready")

    def test_api_down_degrades_plainly(self):
        r = self.run_check(api="http://127.0.0.1:%d" % free_port())
        self.assertEqual(r["exit_code"], 0, "the API is not needed for the install")
        self.assertFalse(r["api_up"])
        api = r["extras"][0]
        self.assertEqual(api["status"], "warn")
        self.assertIn("not answering", api["detail"])
        self.assertIn("own keys", api["detail"])

    def test_extras_warn_only(self):
        self.fx.r.pop("/raw/Tech-Realm/homebrew-tap/HEAD/Formula/lpc.rb")
        self.fx.r.pop("/gh/Tech-Realm/logicpacks-cli/releases/download/bin-latest/manifest.json")
        r = self.run_check()
        self.assertEqual(r["exit_code"], 0)
        ex = {c["name"]: c for c in r["extras"]}
        self.assertEqual(ex["brew"]["status"], "warn")
        self.assertEqual(ex["bin-latest"]["status"], "warn")

    def test_nothing_reachable_exit_12(self):
        dead = "http://127.0.0.1:%d" % free_port()
        r = rc.Checker({k: dead for k in rc.DEFAULTS}, timeout=2).run(rc.PLATFORM_NAMES)
        self.assertEqual(r["exit_code"], 12)
        self.assertEqual(r["summary"]["unknown"], 6)
        # it still says what this checkout pins
        self.assertEqual(r["platforms"][0]["pin"], PIN)
        self.assertEqual(r["platforms"][0]["installer_source"], "repo")
        self.assertIn("Nothing needed could be reached", rc.human(r))


class EndToEnd(ServerCase):
    """The real script as a child process, as CI or an agent would run it."""

    def cmd(self, *args, env=None):
        e = dict(os.environ)
        e.update(env or {})
        return subprocess.run([sys.executable, SCRIPT] + list(args), capture_output=True, text=True, timeout=120, env=e)

    def flags(self, **over):
        out = []
        for k, v in self.ep(**over).items():
            out += ["--" + k.replace("_", "-"), v]
        return out

    def test_json_ready(self):
        p = self.cmd("--json", *self.flags())
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        d = json.loads(p.stdout)
        self.assertEqual(d["summary"]["ready"], 6)
        self.assertEqual(d["exit_code"], 0)

    def test_env_endpoints_and_partial_exit_1(self):
        self.fx.set_manifest(self.fx.r, {k: v for k, v in self.fx.files.items() if not k.startswith("m70-linux")})
        env = {"LPC_RC_" + k.upper(): v for k, v in self.ep().items()}
        p = self.cmd("--json", "--platform", "linux-x64", "--platform", "macos-arm64", env=env)
        self.assertEqual(p.returncode, 1, p.stderr)
        d = json.loads(p.stdout)
        v = {x["platform"]: x["verdict"] for x in d["platforms"]}
        self.assertEqual(v, {"linux-x64": "partial", "macos-arm64": "ready"})

    def test_human_output(self):
        p = self.cmd(*self.flags(api="http://127.0.0.1:%d" % free_port()))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("macos-arm64", p.stdout)
        self.assertIn("READY", p.stdout)
        self.assertIn("not answering", p.stdout)
        self.assertIn("summary: 6 ready", p.stdout)

    def test_offline_exit_12(self):
        dead = "http://127.0.0.1:%d" % free_port()
        p = self.cmd("--json", "--timeout", "2", *[x for k in rc.DEFAULTS for x in ("--" + k.replace("_", "-"), dead)])
        self.assertEqual(p.returncode, 12, p.stderr)
        self.assertEqual(json.loads(p.stdout)["exit_code"], 12)


@unittest.skipUnless(LIVE, "set LPC_RELEASE_CHECK_LIVE=1 for the real services (GET only)")
class Live(unittest.TestCase):
    def test_live(self):
        p = subprocess.run([sys.executable, SCRIPT, "--json"], capture_output=True, text=True, timeout=300)
        self.assertIn(p.returncode, (0, 1, 12), p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual(len(d["platforms"]), 6)
        for x in d["platforms"]:
            self.assertIn(x["verdict"], ("ready", "partial", "broken", "unknown"))
            self.assertTrue(x["gives"])


if __name__ == "__main__":
    unittest.main()
