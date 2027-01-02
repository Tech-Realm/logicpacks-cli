"""Windows packaging for 1.1.0: Scoop autoupdate (resolved the way Scoop does, against a local test index) and the
standalone lpc.exe zip for winget (install/distros/windows/standalone/build_zip.py).

Stdlib only. Fast tests use small stand-in files. Opt-in end-to-end (LPC_STANDALONE_E2E=1): builds the real
logicpacks wheel from this checkout (uv), the real zip (pinned python.org embeddable CPython, distlib launcher,
cryptography Windows wheels via pip download; cached in LPC_WINBUILD_CACHE), runs its lpc.exe zipapp with this
Python, serves the real wheel from a local index to bump Scoop to 1.1.0, and, when `wine` is on PATH
(or LPC_WINE points at it), runs lpc.exe and the embedded python.exe under Wine from a folder with a space.
"""
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WIN = os.path.join(ROOT, "install", "distros", "windows")
SCOOP = os.path.join(WIN, "scoop", "lpc.json")
FILL = os.path.join(WIN, "winget", "fill_manifests.py")
BUILD = os.path.join(WIN, "standalone", "build_zip.py")
sys.path.insert(0, os.path.join(WIN, "winget"))
sys.path.insert(0, os.path.join(WIN, "standalone"))
import build_zip as bz  # noqa: E402
import fill_manifests as fm  # noqa: E402

E2E = os.environ.get("LPC_STANDALONE_E2E") == "1"
WINE = os.environ.get("LPC_WINE") or shutil.which("wine")
VERSION = "1.1.0"


def _read(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def _write(path, data, mode="w"):
    with open(path, mode) as f:
        f.write(data)


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in entries.items():
            zi = zipfile.ZipInfo(k, date_time=time.localtime()[:6])
            zi.filename = k     # as given: on Windows ZipInfo(k) would turn a backslash into "/"
            zi.external_attr = (0o40775 << 16 | 0x10) if k.endswith("/") else 0o600 << 16
            z.writestr(zi, v)
    return buf.getvalue()


def _wheel(folder, name, version, tags="py3-none-any", scripts=None, requires=(), files=None):
    di = "%s-%s.dist-info" % (name, version)
    entries = {di + "/METADATA": "Metadata-Version: 2.1\nName: %s\nVersion: %s\n%s\nbody\n"
               % (name, version, "".join("Requires-Dist: %s\n" % r for r in requires)),
               di + "/RECORD": "", di + "/WHEEL": "Wheel-Version: 1.0\n"}
    if scripts is not None:
        entries[di + "/entry_points.txt"] = "[console_scripts]\n" + "".join("%s = %s\n" % kv for kv in scripts.items())
    entries.update(files or {})
    path = os.path.join(folder, "%s-%s-%s.whl" % (name, version, tags))
    _write(path, _zip_bytes(entries), "wb")
    return path


def _lp_wheel(folder, version=VERSION, lpc=True, requires=("cryptography>=41",)):
    scripts = {"logicpacks": "lp.cli:main"}
    if lpc:
        scripts["lpc"] = "lp.lpc.main:entry"
    return _wheel(folder, "logicpacks", version, scripts=scripts, requires=requires,
                  files={"lp/__init__.py": "__version__ = %r\n" % version,
                         "lp/lpc/__init__.py": "",
                         "lp/lpc/main.py": "import sys\ndef entry():\n    print('lpc %s fake')\n    return 0\n" % version})


class _Index:
    """A tiny PyPI stand-in on 127.0.0.1: /pypi/logicpacks/json, /pypi/logicpacks/<v>/json and /packages/... wheels."""

    def __init__(self):
        self.routes = {}
        idx = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = idx.routes.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def publish(self, version, wheel_bytes, json_sha=None, latest=True):
        whl = "logicpacks-%s-py3-none-any.whl" % version
        sha = hashlib.sha256(wheel_bytes).hexdigest()
        self.routes["/packages/py3/l/logicpacks/" + whl] = wheel_bytes
        doc = {"info": {"version": version}, "urls": [
            {"packagetype": "sdist", "filename": "logicpacks-%s.tar.gz" % version, "digests": {"sha256": "0" * 64}},
            {"packagetype": "bdist_wheel", "filename": whl, "digests": {"sha256": json_sha or sha},
             "url": "https://files.pythonhosted.org/packages/ab/cd/" + whl}]}
        self.routes["/pypi/logicpacks/%s/json" % version] = json.dumps(doc).encode()
        if latest:
            self.routes["/pypi/logicpacks/json"] = json.dumps(doc).encode()
        return sha

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class JsonPath(unittest.TestCase):
    def test_subset(self):
        doc = {"info": {"version": "1.1.0"}, "urls": [{"packagetype": "sdist", "d": {"s": "a"}},
                                                      {"packagetype": "bdist_wheel", "d": {"s": "b"}}]}
        self.assertEqual(fm.jsonpath(doc, "$.info.version"), ["1.1.0"])
        self.assertEqual(fm.jsonpath(doc, "$.urls[?(@.packagetype == 'bdist_wheel')].d.s"), ["b"])
        self.assertEqual(fm.jsonpath(doc, "$.urls[0].d.s"), ["a"])
        self.assertEqual(fm.jsonpath(doc, "$.nope.x"), [])
        for bad in ("info.version", "$..x", "$.urls[*]"):
            with self.assertRaises(fm.ManifestError, msg=bad):
                fm.jsonpath(doc, bad)

    def test_the_manifest_paths_resolve_on_pypi_shaped_json(self):
        m = json.loads(_read(SCOOP))
        doc = {"info": {"version": "1.1.0"}, "urls": [{"packagetype": "sdist", "digests": {"sha256": "0" * 64}},
                                                      {"packagetype": "bdist_wheel", "digests": {"sha256": "ab" * 32}}]}
        self.assertEqual(fm.jsonpath(doc, m["checkver"]["jsonpath"]), ["1.1.0"])
        self.assertEqual(fm.jsonpath(doc, m["autoupdate"]["hash"]["jsonpath"]), ["ab" * 32])

    def test_pypi_base_is_https_or_loopback(self):
        for bad in ("http://example.com", "ftp://127.0.0.1", "", "http://127.0.0.1.evil.io"):
            with self.assertRaises(fm.ManifestError, msg=bad):
                fm.set_pypi_base(bad)
        try:
            fm.set_pypi_base("http://127.0.0.1:8123/")
            self.assertEqual(fm._rebase("https://pypi.org/pypi/x/json"), "http://127.0.0.1:8123/pypi/x/json")
            self.assertEqual(fm._rebase("https://files.pythonhosted.org/packages/a.whl"),
                             "http://127.0.0.1:8123/packages/a.whl")
            self.assertEqual(fm._rebase("https://example.com/a"), "https://example.com/a")
        finally:
            fm.PYPI_BASE, fm.FILES_BASE = fm._REAL


class ScoopAutoupdate(unittest.TestCase):
    """fill_manifests.py --scoop resolves url + hash from the manifest's own checkver/autoupdate blocks."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-scoop-au-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.idx = _Index()
        self.addCleanup(self.idx.close)
        self.man = os.path.join(self.tmp, "lpc.json")
        shutil.copy(SCOOP, self.man)

    def _run(self, *args):
        r = subprocess.run([sys.executable, FILL, "--scoop-manifest", self.man, "--pypi-base", self.idx.base, "--json"]
                           + list(args), capture_output=True, text=True, timeout=120)
        return r.returncode, json.loads(r.stdout)

    def test_bump_to_110_and_latest(self):
        wheel = _read(_lp_wheel(self.tmp), "rb")
        sha = self.idx.publish(VERSION, wheel)
        before = _read(self.man)
        code, out = self._run("--scoop", VERSION, "--dry-run")
        self.assertEqual((code, out["has_lpc"], out["sha256"], out["dry_run"]), (0, True, sha, True), out)
        self.assertEqual(_read(self.man), before)
        code, out = self._run("--scoop", "latest")
        self.assertEqual((code, out["version"], out["sha256"]), (0, VERSION, sha), out)
        m = json.loads(_read(self.man))
        whl = "logicpacks-%s-py3-none-any.whl" % VERSION
        self.assertEqual((m["version"], m["hash"]), (VERSION, sha))
        self.assertEqual(m["url"], "https://files.pythonhosted.org/packages/py3/l/logicpacks/%s#/%s" % (whl, whl))
        self.assertEqual(m["url"], out["url"])
        self.assertEqual(fm.validate_scoop(self.man), [])
        # --scoop-status reads the bumped manifest and finds lpc in its wheel
        r = subprocess.run([sys.executable, FILL, "--scoop-manifest", self.man, "--pypi-base", self.idx.base,
                            "--scoop-status", "--json"], capture_output=True, text=True, timeout=120)
        self.assertEqual((r.returncode, json.loads(r.stdout)["has_lpc"]), (0, True), r.stdout)

    def test_refuses_a_wheel_without_lpc(self):
        self.idx.publish(VERSION, _read(_lp_wheel(self.tmp, lpc=False), "rb"))
        before = _read(self.man)
        code, out = self._run("--scoop", VERSION)
        self.assertEqual(code, 2)
        self.assertIn("no lpc command", out["error"])
        self.assertEqual(_read(self.man), before)

    def test_hash_mismatch_is_refused(self):
        self.idx.publish(VERSION, _read(_lp_wheel(self.tmp), "rb"), json_sha="cd" * 32)
        before = _read(self.man)
        code, out = self._run("--scoop", VERSION)
        self.assertEqual(code, 2)
        self.assertIn("expected " + "cd" * 32, out["error"])
        self.assertEqual(_read(self.man), before)

    def test_unpublished_version_says_so(self):
        code, out = self._run("--scoop", VERSION)
        self.assertEqual(code, 2)
        self.assertIn("1.1.0 is not on PyPI", out["error"])
        code, out = self._run("--scoop", "latest")
        self.assertEqual(code, 2)
        self.assertIn("404", out["error"])

    def test_bad_pypi_base_is_bad_input(self):
        r = subprocess.run([sys.executable, FILL, "--pypi-base", "http://example.com", "--scoop", VERSION, "--json"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--pypi-base", json.loads(r.stdout)["error"])


class WingetSchema(unittest.TestCase):
    """The filled manifests use only keys the official 1.10.0 schemas define (network; skips offline)."""

    def test_keys_exist_in_official_schema(self):
        import urllib.request
        tmp = tempfile.mkdtemp(prefix="lp-wg-schema-")
        self.addCleanup(shutil.rmtree, tmp)
        dest = fm.fill(VERSION, "https://example.invalid/lpc.zip", "ab" * 32, out=tmp)
        for kind, (_, doc) in fm.load_set(dest).items():
            url = fm.SCHEMA_URL.format(kind)
            try:
                with urllib.request.urlopen(url, timeout=20) as r:
                    schema = json.load(r)
            except Exception as e:  # offline or GitHub down
                self.skipTest("schema not reachable: %s" % e)
            self.assertEqual(schema["$id"].lower(), url.lower())
            self.assertFalse([k for k in doc if k not in schema["properties"]], kind)
            if kind == "installer":
                inst = schema["definitions"]["Installer"]["properties"]
                self.assertFalse([k for k in doc["Installers"][0] if k not in inst])
                self.assertIn("boolean", schema["definitions"]["ArchiveBinariesDependOnPath"]["type"])


class WheelRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-wheels-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_fits(self):
        ok = ("cryptography-51.0.1-cp311-abi3-win_amd64.whl", "cffi-2.1.1-cp312-cp312-win_amd64.whl",
              "pycparser-3.13-py3-none-any.whl", "six-1.0-py2.py3-none-any.whl")
        bad = ("cffi-2.1.1-cp313-cp313-win_amd64.whl", "cryptography-51.0.1-cp311-abi3-macosx_10_9_universal2.whl",
               "cffi-2.1.1-cp312-cp312-win32.whl", "x-1.0-cp313-abi3-win_amd64.whl")
        for n in ok + bad:
            _write(os.path.join(self.tmp, n), _zip_bytes({"x-1.0.dist-info/METADATA": "Name: x\n"}), "wb")
        for n in ok:
            self.assertTrue(bz.wheel_fits(os.path.join(self.tmp, n)), n)
        for n in bad:
            self.assertFalse(bz.wheel_fits(os.path.join(self.tmp, n)), n)

    def test_markers_for_windows_cpython_312(self):
        self.assertTrue(bz._marker_ok("cffi>=2; platform_python_implementation != 'PyPy'"))
        self.assertFalse(bz._marker_ok('typing-extensions>=4; python_full_version < "3.11"'))
        self.assertTrue(bz._marker_ok("colorama; sys_platform == 'win32'"))
        self.assertFalse(bz._marker_ok("uvloop; sys_platform != 'win32'"))
        self.assertFalse(bz._marker_ok("pytest; extra == 'test'"))

    def test_unsafe_wheel_paths(self):
        for bad in ("../evil.py", "/abs.py", "a/../../b.py", "C:/x.py", "a\\b.py"):
            p = os.path.join(self.tmp, "evil-1.0-py3-none-any.whl")
            _write(p, _zip_bytes({"evil-1.0.dist-info/METADATA": "Name: evil\n", bad: "x"}), "wb")
            with self.assertRaises(bz.BuildError, msg=bad):
                bz.unpack_wheel(p, {})

    def test_data_purelib_is_mapped_and_scripts_dropped(self):
        p = os.path.join(self.tmp, "d-1.0-py3-none-any.whl")
        _write(p, _zip_bytes({"d-1.0.dist-info/METADATA": "Name: d\n", "d-1.0.dist-info/RECORD": "",
                              "d-1.0.data/purelib/d/__init__.py": "x", "d-1.0.data/scripts/d.cmd": "y"}), "wb")
        files = {}
        bz.unpack_wheel(p, files)
        self.assertEqual(sorted(files), ["lib/d-1.0.dist-info/METADATA", "lib/d/__init__.py"])


class StandaloneZip(unittest.TestCase):
    """build_zip.build with stand-in inputs: layout, launcher, _pth, reproducibility, refusals, winget fill."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-standalone-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.embed = os.path.join(self.tmp, "python-3.12.10-embed-amd64.zip")
        _write(self.embed, _zip_bytes({"python.exe": b"MZpython", "python312.dll": b"MZdll", "python312.zip": b"PK",
                                       "python312._pth": "python312.zip\r\n.\r\n\r\n#import site\r\n"}), "wb")
        self.launcher = b"MZ" + b"\0" * 64 + b"stand-in launcher"
        self.deps = os.path.join(self.tmp, "deps")
        os.makedirs(self.deps)
        _wheel(self.deps, "cryptography", "51.0.1", "cp311-abi3-win_amd64", requires=("cffi>=2; platform_python_implementation != 'PyPy'",
               'typing-extensions>=4; python_full_version < "3.11"'), files={"cryptography/__init__.py": ""})
        _wheel(self.deps, "cffi", "2.1.1", "cp312-cp312-win_amd64", files={"_cffi_backend.cp312-win_amd64.pyd": b"MZ"})
        _wheel(self.deps, "unused", "1.0", files={"unused/__init__.py": ""})
        self.wheel = _lp_wheel(self.tmp)

    def _deps(self):
        return sorted(os.path.join(self.deps, f) for f in os.listdir(self.deps))

    def test_layout_and_launcher(self):
        res = bz.build(self.wheel, self.embed, self.launcher, self._deps(), os.path.join(self.tmp, "out"))
        self.assertEqual(os.path.basename(res["path"]), "lpc-1.1.0-windows-x64.zip")
        self.assertEqual(res["sha256"], hashlib.sha256(_read(res["path"], "rb")).hexdigest())
        self.assertEqual([d["file"] for d in res["deps"]],
                         ["cryptography-51.0.1-cp311-abi3-win_amd64.whl", "cffi-2.1.1-cp312-cp312-win_amd64.whl"])
        with zipfile.ZipFile(res["path"]) as z:
            names = z.namelist()
            self.assertEqual(names, sorted(names))
            for n in ("lpc.exe", "build-info.json", "python/python.exe", "python/python312._pth",
                      "lib/lp/lpc/main.py", "lib/cryptography/__init__.py", "lib/_cffi_backend.cp312-win_amd64.pyd"):
                self.assertIn(n, names)
            self.assertFalse([n for n in names if n.startswith("lib/unused")])
            self.assertFalse([n for n in names if n.endswith("/RECORD")])
            self.assertEqual(z.read("python/python312._pth"), b"python312.zip\r\n.\r\n..\\lib\r\n")
            self.assertEqual({i.date_time for i in z.infolist()}, {bz.ZIP_DATE})
            exe = z.read("lpc.exe")
            info = json.loads(z.read("build-info.json"))
        self.assertTrue(exe.startswith(self.launcher + b"#!<launcher_dir>\\python\\python.exe\n"))
        with zipfile.ZipFile(io.BytesIO(exe)) as ez:  # the launcher runs python.exe on this file: a zipapp
            self.assertEqual(ez.namelist(), ["__main__.py"])
            main_py = ez.read("__main__.py").decode()
        self.assertIn("from lp.lpc.main import entry", main_py)
        self.assertIn("sys.exit(entry())", main_py)
        self.assertEqual(info["version"], VERSION)
        self.assertEqual(info["python"]["version"], bz.PY_VERSION)
        self.assertEqual(info["layout"]["exe"], "lpc.exe")

    def test_zipapp_runs_with_this_python(self):
        res = bz.build(self.wheel, self.embed, self.launcher, self._deps(), os.path.join(self.tmp, "out"))
        x = os.path.join(self.tmp, "x y")
        with zipfile.ZipFile(res["path"]) as z:
            z.extractall(x)
        env = dict(os.environ, PYTHONPATH=os.path.join(x, "lib"))
        r = subprocess.run([sys.executable, os.path.join(x, "lpc.exe")], capture_output=True, text=True, env=env,
                           timeout=60, cwd=self.tmp)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "lpc 1.1.0 fake"), r.stderr)

    def test_reproducible(self):
        a = bz.build(self.wheel, self.embed, self.launcher, self._deps(), os.path.join(self.tmp, "a"))
        b = bz.build(self.wheel, self.embed, self.launcher, self._deps(), os.path.join(self.tmp, "b"))
        self.assertEqual(a["sha256"], b["sha256"])

    def test_refusals(self):
        out = os.path.join(self.tmp, "out")
        with self.assertRaisesRegex(bz.BuildError, "no lpc"):
            bz.build(_lp_wheel(os.path.join(self.tmp), version="1.0.46", lpc=False), self.embed, self.launcher,
                     self._deps(), out)
        with self.assertRaisesRegex(bz.BuildError, "no Windows wheel"):
            bz.build(self.wheel, self.embed, self.launcher, [], out)
        mac = os.path.join(self.tmp, "mac")
        os.makedirs(mac)
        _wheel(mac, "cryptography", "51.0.1", "cp311-abi3-macosx_10_9_universal2")
        with self.assertRaisesRegex(bz.BuildError, "does not run on CPython"):
            bz.build(self.wheel, self.embed, self.launcher, sorted(os.path.join(mac, f) for f in os.listdir(mac)), out)
        with self.assertRaisesRegex(bz.BuildError, "not a Windows executable"):
            bz.build(self.wheel, self.embed, b"#!/bin/sh\n", self._deps(), out)
        bad_embed = os.path.join(self.tmp, "bad.zip")
        _write(bad_embed, _zip_bytes({"python.exe": b"MZ"}), "wb")
        with self.assertRaisesRegex(bz.BuildError, "embeddable"):
            bz.build(self.wheel, bad_embed, self.launcher, self._deps(), out)
        self.assertFalse([f for f in os.listdir(out) if f.endswith(".part")] if os.path.isdir(out) else [])

    def test_cli_json_pins_and_winget_fill(self):
        lw = os.path.join(self.tmp, "distlib-0.4.5-py2.py3-none-any.whl")
        _write(lw, _zip_bytes({"distlib/t64.exe": self.launcher}), "wb")
        base = [sys.executable, BUILD, "--wheel", self.wheel, "--embed", self.embed, "--launcher-wheel", lw,
                "--deps-dir", self.deps, "--out", os.path.join(self.tmp, "out"), "--json"]
        r = subprocess.run(base, capture_output=True, text=True, timeout=120)  # stand-ins differ from the pins
        out = json.loads(r.stdout)
        self.assertEqual((r.returncode, out["ok"]), (2, False))
        self.assertIn("pinned", out["error"])
        url = "https://github.com/Tech-Realm/logicpacks-cli/releases/download/v1.1.0/lpc-1.1.0-windows-x64.zip"
        r = subprocess.run(base + ["--no-pin-check", "--winget-url", url, "--winget-out", os.path.join(self.tmp, "wg")],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(fm.validate_set(out["winget"]), [])
        inst = fm.load_set(out["winget"])["installer"][1]
        self.assertEqual(inst["Installers"][0]["InstallerSha256"], out["sha256"].upper())
        self.assertEqual(inst["Installers"][0]["InstallerUrl"], url)
        self.assertEqual(inst["ArchiveBinariesDependOnPath"], "true")
        self.assertEqual(inst["NestedInstallerFiles"], [{"RelativeFilePath": "lpc.exe", "PortableCommandAlias": "lpc"}])
        r = subprocess.run([sys.executable, BUILD, "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, json.loads(r.stdout)["ok"]), (2, False))
        r = subprocess.run([sys.executable, BUILD, "--bogus", "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--bogus", json.loads(r.stdout)["error"])


@unittest.skipUnless(E2E, "set LPC_STANDALONE_E2E=1 (downloads the pinned embeddable CPython + Windows wheels once)")
class RealBuildE2E(unittest.TestCase):
    """The real 1.1.0 wheel from this checkout -> Scoop bump via a local index, and the real standalone zip."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lp-standalone-e2e-")
        uv = shutil.which("uv")
        if not uv:
            raise unittest.SkipTest("needs uv to build the logicpacks wheel")
        leftovers = [p for p in (os.path.join(ROOT, "build"), os.path.join(ROOT, "logicpacks.egg-info"))
                     if not os.path.exists(p)]  # remove only what this build creates
        r = subprocess.run([uv, "build", "--wheel", "--quiet", "-o", cls.tmp, ROOT], capture_output=True, text=True,
                           timeout=600)
        for p in leftovers:
            shutil.rmtree(p, ignore_errors=True)
        if r.returncode != 0:
            raise AssertionError("uv build failed: " + r.stderr[-800:])
        cls.wheel = os.path.join(cls.tmp, "logicpacks-%s-py3-none-any.whl" % VERSION)
        assert os.path.isfile(cls.wheel), os.listdir(cls.tmp)
        cls.cache = os.environ.get("LPC_WINBUILD_CACHE") or os.path.join(cls.tmp, "cache")
        r = subprocess.run([sys.executable, BUILD, "--wheel", cls.wheel, "--cache", cls.cache,
                            "--out", os.path.join(cls.tmp, "out"), "--json"], capture_output=True, text=True, timeout=900)
        cls.res = json.loads(r.stdout)
        assert r.returncode == 0, r.stdout + r.stderr
        cls.dir = os.path.join(cls.tmp, "Program Files", "lpc")
        with zipfile.ZipFile(cls.res["path"]) as z:
            z.extractall(cls.dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_zip_contents(self):
        self.assertEqual(self.res["version"], VERSION)
        self.assertLess(self.res["bytes"], bz.MAX_ZIP_MB << 20)
        self.assertEqual(self.res["python"]["sha256"], bz.EMBED["x64"][1])
        names = {d["file"].split("-")[0] for d in self.res["deps"]}
        self.assertIn("cryptography", names)
        for n in ("lpc.exe", "python/python.exe", "python/python312.dll", "lib/lp/lpc/main.py", "lib/lp/lpc/llms.txt"):
            self.assertTrue(os.path.isfile(os.path.join(self.dir, *n.split("/"))), n)
        self.assertTrue([f for f in os.listdir(os.path.join(self.dir, "lib", "cryptography", "hazmat", "bindings"))
                         if f.endswith(".pyd")])

    def test_lpc_exe_zipapp_runs_here(self):
        env = dict(os.environ, PYTHONPATH=os.path.join(self.dir, "lib"), HOME=self.tmp, USERPROFILE=self.tmp)
        exe = os.path.join(self.dir, "lpc.exe")
        r = subprocess.run([sys.executable, exe, "--version"], capture_output=True, text=True, env=env, timeout=60,
                           cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("lpc %s" % VERSION), r.stdout)
        r = subprocess.run([sys.executable, exe, "no-such-cmd", "--json"], capture_output=True, text=True, env=env,
                           timeout=60, cwd=self.tmp)
        self.assertEqual((r.returncode, json.loads(r.stdout)["exit_code"]), (2, 2))

    def test_scoop_autoupdate_to_110_with_the_real_wheel(self):
        idx = _Index()
        self.addCleanup(idx.close)
        sha = idx.publish(VERSION, _read(self.wheel, "rb"))
        man = os.path.join(self.tmp, "lpc.json")
        shutil.copy(SCOOP, man)
        r = subprocess.run([sys.executable, FILL, "--scoop-manifest", man, "--pypi-base", idx.base, "--scoop", "latest",
                            "--json"], capture_output=True, text=True, timeout=120)
        out = json.loads(r.stdout)
        self.assertEqual((r.returncode, out["version"], out["has_lpc"], out["sha256"]), (0, VERSION, True, sha), out)
        self.assertEqual(fm.validate_scoop(man), [])

    @unittest.skipUnless(WINE, "wine not found (LPC_WINE)")
    def test_under_wine(self):
        env = dict(os.environ, WINEDEBUG="-all", HOME=self.tmp,
                   WINEPREFIX=os.environ.get("LPC_WINEPREFIX") or os.path.join(self.tmp, "wine"))
        exe = os.path.join(self.dir, "lpc.exe")
        r = subprocess.run([WINE, exe, "--version"], capture_output=True, text=True, env=env,
                           timeout=600, cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("lpc %s" % VERSION, r.stdout)
        r = subprocess.run([WINE, exe, "no-such-cmd", "--json"], capture_output=True, text=True, env=env,
                           timeout=300, cwd=self.tmp)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1])["exit_code"], 2)
        r = subprocess.run([WINE, exe, "agent-help", "--json"], capture_output=True, text=True, env=env,
                           timeout=300, cwd=self.tmp)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["program"], "lpc")
        code = ("import sys, cryptography; from cryptography.hazmat.primitives.ciphers.aead import AESGCM; "
                "k = AESGCM.generate_key(128); print(sys.version.split()[0], AESGCM(k).decrypt(b'0'*12, "
                "AESGCM(k).encrypt(b'0'*12, b'ok', None), None).decode())")
        r = subprocess.run([WINE, os.path.join(self.dir, "python", "python.exe"), "-c", code], capture_output=True,
                           text=True, env=env,
                           timeout=300, cwd=self.tmp)
        self.assertEqual((r.returncode, r.stdout.split()), (0, [bz.PY_VERSION, "ok"]), r.stderr[-800:])


if __name__ == "__main__":
    unittest.main()
