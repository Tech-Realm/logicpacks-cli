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
# 1.1.1's installers run `lpc update --version <pin>` (lpc/fetch-fix); the release branch of 1.1.0 ran `lpc doctor --fetch`.
# Both variants, whichever this checkout has: the fetch checks below are about the text, not about this checkout.
_SH_UPD, _SH_DOC = b'"$LPC" update --version "$BV"', b'"$LPC" doctor --fetch'
_PS_UPD, _PS_DOC = b"& $Lpc update --version $Matches[1]", b"& $Lpc doctor --fetch"
SH_DOCTOR = SH.replace(_SH_UPD, _SH_DOC)
SH_UPDATE = SH.replace(_SH_DOC, _SH_UPD)
PS1_DOCTOR = PS1.replace(_PS_UPD, _PS_DOC)
SH_PINS = rc.parse_installer("sh", SH.decode())
PS_PINS = rc.parse_installer("ps1", PS1.decode())
PIN = SH_PINS["pin"]
BINV = "9.9.9"
BIN = b"\x7fELF-fake-binary-bytes" * 10
SDIST_SHA = hashlib.sha256(b"sdist").hexdigest()


ASSETS_BYTES = b"m70 assets tarball" * 50
ASSETS_PATH = "/Tech-Realm/logicpacks-cli/releases/download/m70-assets-test/m70-assets-test.tar.gz"
CF_VERSION = "2026.12.2"
CF_PINS = {n: hashlib.sha256(n.encode()).hexdigest() for n in sorted(set(rc.CLOUDFLARED_ASSET.values()))}
LLMS = b"# lpc\n\n> lpc is LogicPacks on your own computer.\n"


def wheel(with_lpc=True, binv=BINV, doctor_fetch=True, update_version=True):
    """A stand-in logicpacks wheel with the files the checker reads. The real 1.1.0 wheel has `lpc update --version`
    (and `lpc --version` says "(binaries 0.1.0)") but no `lpc doctor --fetch`."""
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        eps = "[console_scripts]\nlogicpacks = lp.cli:main\n" + ("lpc = lp.lpc.main:entry\n" if with_lpc else "")
        z.writestr("logicpacks-%s.dist-info/entry_points.txt" % PIN, eps)
        z.writestr("lp/lpc/binaries.py", 'REPO = "Tech-Realm/logicpacks-cli"\nBIN_VERSION = "%s"          # pinned\n' % binv)
        z.writestr("lp/lpc/cmd_doctor.py", "def main(argv):\n    fetch = %s\n" % ('"--fetch" in argv' if doctor_fetch else "False"))
        z.writestr("lp/lpc/cmd_update.py", "def main(argv):\n    if argv[:1] == [%s] and len(argv) > 1:\n        pass\n"
                   % ('"--version"' if update_version else '"--ver"'))
        z.writestr("lp/lpc/main.py", 'def v():\n    return "lpc %s (binaries %s)" % (1, 2)\n')
        z.writestr("lp/lpc/media_bin.py", 'ASSETS = {\n    "name": "m70-assets-test",\n    "url": "https://github.com%s",\n'
                   '    "sha256": "%s",\n    "max_bytes": 32 * 1024 * 1024,\n}\n' % (ASSETS_PATH, hashlib.sha256(ASSETS_BYTES).hexdigest()))
        z.writestr("lp/lpc/cloudflared.py", 'VERSION = "%s"\nSHA256 = %r\n' % (CF_VERSION, CF_PINS))
        z.writestr("lp/lpc/llms.txt", LLMS)
    return b.getvalue()


def download_html(rows):
    return ("<html><body>" + "".join(
        '<li><span><a href="/x/%s">%s</a></span><code class="min-w-0 truncate">%s</code></li>' % (n, n, h) for n, h in rows)
        + "</body></html>").encode()


class Handler(http.server.BaseHTTPRequestHandler):
    routes = {}
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Handler.seen.append(("GET", self.path))
        st, body = Handler.routes.get(self.path.split("?")[0], (404, b"not found"))
        if st in (301, 302):
            self.send_response(st)
            self.send_header("Location", body.decode())
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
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
        self.set_formula(r)
        r["/api/v1/health"] = (200, b'{"ok": true}')
        # GitHub release v<pin>: Latest, SHA256SUMS = PyPI's digests
        r["/gh/Tech-Realm/logicpacks-cli/releases/latest"] = (302, ("%s/gh/Tech-Realm/logicpacks-cli/releases/tag/v%s" % (self.base, PIN)).encode())
        r["/gh/Tech-Realm/logicpacks-cli/releases/download/v%s/SHA256SUMS" % PIN] = (200, (
            "%s  logicpacks-%s-py3-none-any.whl\n%s  logicpacks-%s.tar.gz\n" % (hashlib.sha256(w).hexdigest(), PIN, SDIST_SHA, PIN)).encode())
        r["/site/lpc/llms.txt"] = (200, LLMS)
        rows = [("install.sh", hashlib.sha256(SH).hexdigest()), ("install.ps1", hashlib.sha256(PS1).hexdigest()),
                ("logicpacks-%s-py3-none-any.whl" % PIN, hashlib.sha256(w).hexdigest()), ("logicpacks-%s.tar.gz" % PIN, SDIST_SHA)]
        rows += [(k, v["sha256"]) for k, v in sorted(files.items())]
        r["/site/download"] = (200, download_html(rows))
        r["/gh" + ASSETS_PATH] = (200, ASSETS_BYTES)
        r["/ghapi/repos/cloudflare/cloudflared/releases/tags/%s" % CF_VERSION] = (200, json.dumps({"assets": [
            {"name": n, "digest": "sha256:" + h} for n, h in CF_PINS.items()]}).encode())
        self.r = r

    def set_formula(self, r, version=PIN, sha=None, caveat="lpc update"):
        r["/raw/Tech-Realm/homebrew-tap/HEAD/Formula/lpc.rb"] = (200, (
            'class Lpc < Formula\n  url "https://files.pythonhosted.org/x/logicpacks-%s.tar.gz"\n  sha256 "%s"\n'
            '  def caveats\n    <<~EOS\n      To get them now: %s\n    EOS\n  end\nend\n' % (version, sha or SDIST_SHA, caveat)).encode())

    def set_wheel(self, r, w, requires=">=3.9"):
        r["/files/logicpacks-%s-py3-none-any.whl" % PIN] = (200, w)
        r["/pypi/pypi/logicpacks/%s/json" % PIN] = (200, json.dumps({
            "info": {"version": PIN, "requires_python": requires},
            "urls": [{"packagetype": "bdist_wheel", "filename": "logicpacks-%s-py3-none-any.whl" % PIN,
                      "url": self.base + "/files/logicpacks-%s-py3-none-any.whl" % PIN, "size": len(w),
                      "digests": {"sha256": hashlib.sha256(w).hexdigest()}},
                     {"packagetype": "sdist", "filename": "logicpacks-%s.tar.gz" % PIN, "url": self.base + "/files/x.tar.gz",
                      "digests": {"sha256": SDIST_SHA}}]}).encode())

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
        d = {"site": b + "/site", "pypi": b + "/pypi", "github": b + "/gh", "uv_base": b + "/uv", "raw": b + "/raw", "api": b + "/api",
             "github_api": b + "/ghapi"}
        d.update(over)
        return d

    def run_check(self, platforms=rc.PLATFORM_NAMES, sizes_only=False, **over):
        return rc.Checker(self.ep(**over), timeout=5, sizes_only=sizes_only).run(platforms)

    def extra(self, r, name):
        return next(c for c in r["extras"] if c["name"] == name)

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

    def test_parse_fetch(self):
        self.assertEqual(rc.parse_fetch('# 4. `lpc update`: downloads\nelif "$LPC" doctor --fetch; then\n'), "doctor --fetch")
        self.assertEqual(rc.parse_fetch('# lpc doctor --fetch in a comment\nelif BV=$(x) && "$LPC" update --version "$BV"; then\n'), "update --version")
        self.assertEqual(rc.parse_fetch("  if ($Bv -match 'x' -and (Invoke-Native { & $Lpc update --version $Matches[1] }) -eq 0) {\n"), "update --version")
        self.assertEqual(rc.parse_fetch("To get them now: lpc update\n"), "update")
        self.assertIsNone(rc.parse_fetch("echo hi\n"))
        caps = rc.wheel_caps({"lp/lpc/cmd_update.py": 'if argv[:1] == ["--version"]', "lp/lpc/main.py": '"lpc %s (binaries %s)"'})
        self.assertEqual(caps, {"doctor --fetch": False, "update --version": True, "update": True})

    def test_parse_pinned_and_download_page(self):
        a = rc.parse_pinned('ASSETS = {\n "name": "n", "url": "u", "sha256": "s", "max_bytes": 32 * 1024 * 1024,\n}\n', "ASSETS")
        self.assertEqual(a, {"name": "n", "url": "u", "sha256": "s"})
        self.assertEqual(rc.parse_pinned('SHA256 = {"a": "b"}\n', "SHA256"), {"a": "b"})
        self.assertIsNone(rc.parse_pinned("x = 1\n", "SHA256"))
        self.assertEqual(rc.parse_download_page(download_html([("lpws-linux-x64", "f" * 64)]).decode()), {"lpws-linux-x64": "f" * 64})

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
        ex = {c["name"]: c for c in r["extras"]}
        self.assertEqual(set(ex), {"api", "brew", "bin-latest", "github", "llms.txt", "download", "m70-assets", "cloudflared"})
        for c in r["extras"]:
            self.assertEqual(c["status"], "ok", c)
        p = r["platforms"][0]
        self.assertEqual(self.chk(p, "fetch")["status"], "ok")
        b = self.chk(p, "binaries")
        self.assertIn("SHA-256 of each matches", b["detail"])
        self.assertEqual({f["file"] for f in b["files"]}, {"lpws-darwin-arm64", "m70-darwin-arm64"})
        for f in b["files"]:
            self.assertEqual(f["expected_sha256"], f["found_sha256"])
            self.assertEqual(f["http"], 200)
        uv = self.chk(p, "uv")
        self.assertEqual(uv["expected_sha256"], uv["found_sha256"])
        self.assertEqual(self.chk(p, "pypi")["expected_sha256"], self.chk(p, "pypi")["found_sha256"])
        self.assertIn("/download lists %d SHA-256 values" % (4 + len(self.fx.files)), ex["download"]["detail"])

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
        self.assertIn("its pins differ", c["detail"])
        self.assertIn("repo: pin %s" % PIN, c["detail"])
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

    # ---- round 3: false positives seen on the live 1.1.0 and the new evidence checks

    def test_live_installer_text_only_diff_is_ok(self):
        """1.1.0: the site serves lpc/fetch-fix's installer (same pins, other step-4 text): not a warning."""
        live = SH_DOCTOR if SH_DOCTOR != SH else SH_UPDATE      # the other installer text, the same pins
        self.assertNotEqual(live, SH)
        self.fx.r["/site/install.sh"] = (200, live)
        b = self.by(self.run_check(["linux-x64"]))
        c = self.chk(b["linux-x64"], "installer")
        self.assertEqual(c["status"], "ok", c)
        self.assertFalse(c["same_as_repo"])
        self.assertIn("same pins", c["detail"])
        self.assertEqual(c["found_sha256"], hashlib.sha256(live).hexdigest())
        self.assertEqual(c["expected_sha256"], hashlib.sha256(SH).hexdigest())
        self.assertEqual(b["linux-x64"]["verdict"], "ready")

    def test_live_installer_other_uv_sums_warns(self):
        t = "x86_64-unknown-linux-musl"
        live = SH.replace(SH_PINS["sums"][t].encode(), b"a" * 64)
        self.fx.r["/site/install.sh"] = (200, live)
        c = self.chk(self.by(self.run_check(["linux-arm64"]))["linux-arm64"], "installer")
        self.assertEqual(c["status"], "warn")
        self.assertIn("other uv sums", c["detail"])

    def test_fetch_step_missing_in_wheel_warns_only(self):
        """The release branch's installer runs `lpc doctor --fetch`; the real 1.1.0 wheel has no such option."""
        self.assertEqual(rc.parse_fetch(SH_DOCTOR.decode()), "doctor --fetch")
        self.assertEqual(rc.parse_fetch(PS1_DOCTOR.decode()), "doctor --fetch")
        self.fx.r["/site/install.sh"] = (200, SH_DOCTOR)
        self.fx.r["/site/install.ps1"] = (200, PS1_DOCTOR)
        self.fx.set_wheel(self.fx.r, wheel(doctor_fetch=False))
        r = self.run_check(["macos-arm64", "windows-x64"])
        for p in r["platforms"]:
            c = self.chk(p, "fetch")
            self.assertEqual(c["status"], "warn", c)
            self.assertIn("`lpc doctor --fetch`", c["detail"])
            self.assertIn("first run", c["detail"])
            self.assertEqual(p["verdict"], "ready", "lpc still fetches the parts on first run")

    def test_fetch_step_update_version_ok(self):
        self.fx.r["/site/install.sh"] = (200, SH_UPDATE)
        self.fx.set_wheel(self.fx.r, wheel(doctor_fetch=False))
        c = self.chk(self.run_check(["linux-x64"])["platforms"][0], "fetch")
        self.assertEqual(c["status"], "ok")
        self.fx.set_wheel(self.fx.r, wheel(doctor_fetch=False, update_version=False))
        c = self.chk(self.run_check(["linux-x64"])["platforms"][0], "fetch")
        self.assertEqual(c["status"], "warn")

    def test_binary_sha_mismatch_same_size(self):
        k = "lpws-linux-x64"
        bad = bytes([BIN[0] ^ 1]) + BIN[1:]
        self.fx.r["/gh/Tech-Realm/logicpacks-cli/releases/download/bin-v%s/%s" % (BINV, k)] = (200, bad)
        p = self.by(self.run_check(["linux-x64"]))["linux-x64"]
        self.assertEqual(p["verdict"], "partial")
        c = self.chk(p, "binaries")
        self.assertIn("SHA-256", c["detail"])
        row = next(f for f in c["files"] if f["file"] == k)
        self.assertEqual(row["expected_sha256"], hashlib.sha256(BIN).hexdigest())
        self.assertEqual(row["found_sha256"], hashlib.sha256(bad).hexdigest())
        self.assertIn("expected %s found %s" % (row["expected_sha256"], row["found_sha256"]), rc.human(
            {"checked_at": "x", "seconds": 0, "platforms": [p], "extras": [], "summary": {"ready": 0, "partial": 1, "broken": 0, "unknown": 0},
             "exit_code": 1}))
        # --sizes-only does not see a same-size corruption: that is what the default SHA-256 download is for
        p2 = self.by(self.run_check(["linux-x64"], sizes_only=True))["linux-x64"]
        self.assertEqual(p2["verdict"], "ready")

    def test_windows_arm64_missing_says_x64_exists(self):
        files = {k: v for k, v in self.fx.files.items() if not k.endswith("-windows-arm64")}
        self.fx.set_manifest(self.fx.r, files)
        b = self.by(self.run_check(["windows-arm64", "windows-x64"]))
        self.assertEqual(b["windows-arm64"]["verdict"], "partial")
        self.assertIn("x64 builds exist", b["windows-arm64"]["gives"])
        self.assertEqual(b["windows-x64"]["verdict"], "ready")

    def test_brew_sha_and_caveat(self):
        self.fx.set_formula(self.fx.r, sha="b" * 64)
        c = self.extra(self.run_check(["macos-arm64"]), "brew")
        self.assertEqual(c["status"], "warn")
        self.assertIn("brew refuses", c["detail"])
        self.assertEqual((c["expected_sha256"], c["found_sha256"]), (SDIST_SHA, "b" * 64))
        self.fx.set_formula(self.fx.r, caveat="lpc doctor --fetch")
        self.fx.set_wheel(self.fx.r, wheel(doctor_fetch=False))
        c = self.extra(self.run_check(["macos-arm64"]), "brew")
        self.assertEqual(c["status"], "warn")
        self.assertIn("`lpc doctor --fetch`", c["detail"])

    def test_llms_txt(self):
        self.fx.r["/site/lpc/llms.txt"] = (200, LLMS + b"stale\n")
        r = self.run_check(["linux-x64"])
        c = self.extra(r, "llms.txt")
        self.assertEqual(c["status"], "warn")
        self.assertEqual(c["expected_sha256"], hashlib.sha256(LLMS).hexdigest())
        self.fx.r.pop("/site/lpc/llms.txt")
        self.assertEqual(self.extra(self.run_check(["linux-x64"]), "llms.txt")["http"], 404)
        self.assertEqual(r["exit_code"], 0, "extras never change the exit code")

    def test_github_release(self):
        self.fx.r["/gh/Tech-Realm/logicpacks-cli/releases/latest"] = (302, (self.base + "/gh/Tech-Realm/logicpacks-cli/releases/tag/v1.0.47").encode())
        c = self.extra(self.run_check(["linux-x64"]), "github")
        self.assertEqual(c["status"], "warn")
        self.assertIn("Latest is v1.0.47", c["detail"])
        self.fx.r["/gh/Tech-Realm/logicpacks-cli/releases/download/v%s/SHA256SUMS" % PIN] = (200, ("%s  logicpacks-%s.tar.gz\n" % ("c" * 64, PIN)).encode())
        c = self.extra(self.run_check(["linux-x64"]), "github")
        self.assertIn("differ from PyPI", c["detail"])

    def test_download_page_wrong_sha(self):
        rows = [("lpws-linux-x64", "d" * 64), ("install.sh", hashlib.sha256(SH).hexdigest())]
        self.fx.r["/site/download"] = (200, download_html(rows))
        c = self.extra(self.run_check(["linux-x64"]), "download")
        self.assertEqual(c["status"], "warn")
        self.assertEqual(c["mismatched"], {"lpws-linux-x64": {"listed": "d" * 64, "real": hashlib.sha256(BIN).hexdigest()}})

    def test_m70_assets(self):
        self.fx.r["/gh" + ASSETS_PATH] = (200, ASSETS_BYTES + b"x")
        c = self.extra(self.run_check(["linux-x64"]), "m70-assets")
        self.assertEqual(c["status"], "warn")
        self.assertEqual(c["expected_sha256"], hashlib.sha256(ASSETS_BYTES).hexdigest())
        self.fx.r.pop("/gh" + ASSETS_PATH)
        self.assertIn("HTTP 404", self.extra(self.run_check(["linux-x64"]), "m70-assets")["detail"])

    def test_cloudflared(self):
        route = "/ghapi/repos/cloudflare/cloudflared/releases/tags/%s" % CF_VERSION
        assets = [{"name": n, "digest": "sha256:" + ("e" * 64 if n == "cloudflared-linux-arm64" else h)} for n, h in CF_PINS.items()]
        self.fx.r[route] = (200, json.dumps({"assets": assets}).encode())
        c = self.extra(self.run_check(["linux-arm64", "windows-arm64"]), "cloudflared")
        self.assertEqual(c["status"], "warn")
        self.assertIn("linux-arm64 digest differs", c["detail"])
        self.assertEqual(next(f for f in c["files"] if f["platform"] == "windows-arm64")["asset"], "cloudflared-windows-amd64.exe")
        self.fx.r[route] = (403, b"rate limited")
        self.assertEqual(self.extra(self.run_check(["linux-x64"]), "cloudflared")["status"], "unknown")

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

    def test_evidence_and_sizes_only_flags(self):
        p = self.cmd("--evidence", "--sizes-only", "--platform", "linux-x64", *self.flags())
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("HTTP 200", p.stdout)
        self.assertIn("expected %s found %s" % ((SH_PINS["sums"]["x86_64-unknown-linux-musl"],) * 2), p.stdout)
        self.assertNotIn("SHA-256 of each matches", p.stdout, "--sizes-only does not hash the binaries")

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
            inst = next(c for c in x["checks"] if c["name"] == "installer")
            if inst["status"] != "unknown":
                self.assertTrue(inst.get("found_sha256"))
        names = {c["name"] for c in d["extras"]}
        self.assertTrue({"api", "brew", "github", "llms.txt", "download"} <= names, names)


if __name__ == "__main__":
    unittest.main()
