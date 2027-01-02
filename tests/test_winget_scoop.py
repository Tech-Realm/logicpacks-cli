"""winget + Scoop for logicpacks 1.1.0: ready to submit (install/distros/windows).

- Scoop: scoop/lpc.json is bumped to 1.1.0 through its own checkver/autoupdate blocks, with PyPI's real wheel sha256.
- winget: manifests/t/TechRealm/LogicPacks/1.1.0/ (version, installer, defaultLocale; schema 1.10.0) pass the OFFICIAL
  JSON schemas (vendored in winget/schemas/1.10.0, sha256 in SOURCES.json) and winget validate's rules
  (winget/validate_offline.py). The zip sha256 comes from winget/release-1.1.0.lock.json, which rebuilds byte-identical.
- If 1.1.0 is not live on PyPI / GitHub, the live tests skip and SAY SO, and the templates stay parameterized.

Stdlib only. Network tests (read-only HTTP) skip when the host does not answer.
  LPC_WINGET_E2E=1        also rebuild the zip from the lock (about 30 MB of downloads; kept in LPC_WINBUILD_CACHE if set,
                          else in a temp dir that is deleted after)
                          and validate the manifests against the real zip; with `wine` on PATH, run lpc.exe --version.
With jsonschema + PyYAML importable (`uv run --with jsonschema --with pyyaml python -m unittest tests.test_winget_scoop`)
the manifests and every schema-level mutation are cross-checked with the reference implementations too.
"""
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WIN = os.path.join(ROOT, "install", "distros", "windows")
WINGET = os.path.join(WIN, "winget")
STANDALONE = os.path.join(WIN, "standalone")
SCOOP = os.path.join(WIN, "scoop", "lpc.json")
LOCK = os.path.join(WINGET, "release-1.1.0.lock.json")
VALIDATE = os.path.join(WINGET, "validate_offline.py")
REPRO = os.path.join(STANDALONE, "reproduce_zip.py")
FILL = os.path.join(WINGET, "fill_manifests.py")
SUBMIT_DOC = os.path.join(ROOT, "docs", "release", "WINDOWS-SUBMIT.md")
VERSION = "1.1.0"
MANIFESTS = os.path.join(WINGET, "manifests", "t", "TechRealm", "LogicPacks", VERSION)
ID = "TechRealm.LogicPacks"
FILES = {"version": ID + ".yaml", "installer": ID + ".installer.yaml", "defaultLocale": ID + ".locale.en-US.yaml"}
sys.path.insert(0, WINGET)
sys.path.insert(0, STANDALONE)
import fill_manifests as fm  # noqa: E402
import validate_offline as vo  # noqa: E402

try:
    import jsonschema  # noqa: F401
    import yaml  # noqa: F401
    HAVE_REF = True
except ImportError:
    HAVE_REF = False


def _read(p, mode="r"):
    with open(p, mode) as f:
        return f.read()


def _json(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _get(url, timeout=20, method="GET"):
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "lpc-winget-test"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _answers(url):
    try:
        _get(url, timeout=10, method="HEAD")
        return True
    except urllib.error.HTTPError:
        return True  # it answered (even 404)
    except (urllib.error.URLError, OSError):
        return False


PYPI = _answers("https://pypi.org/simple/")
GITHUB = _answers("https://api.github.com/")


def _live_1_1_0():
    """(pypi sha256 or None, github SHA256SUMS text or None): None means 1.1.0 is not live there."""
    pypi = gh = None
    try:
        d = json.loads(_get("https://pypi.org/pypi/logicpacks/%s/json" % VERSION))
        pypi = [u["digests"]["sha256"] for u in d["urls"] if u["filename"] == "logicpacks-%s-py3-none-any.whl" % VERSION][0]
    except (urllib.error.HTTPError, IndexError, KeyError):
        pass
    try:
        gh = _get("https://github.com/Tech-Realm/logicpacks-cli/releases/download/v%s/SHA256SUMS" % VERSION).decode()
    except urllib.error.HTTPError:
        pass
    return pypi, gh


def _copy_set(tmp, version=VERSION, src=MANIFESTS):
    dest = os.path.join(tmp, "manifests", "t", "TechRealm", "LogicPacks", version)
    shutil.copytree(src, dest)
    return dest


def _edit(folder, kind, fn):
    p = os.path.join(folder, FILES[kind])
    with open(p, encoding="utf-8") as f:
        text = f.read()
    new = fn(text)
    assert new != text, "mutation did not change %s" % kind
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(new)


def _ref_errors(folder):
    """Reference check: PyYAML + jsonschema Draft7 against the vendored official schemas."""
    import jsonschema as js
    import yaml as y
    out = []
    for n in sorted(os.listdir(folder)):
        doc = y.safe_load(_read(os.path.join(folder, n)))
        kind = doc.get("ManifestType")
        schema = vo.load_schema(kind)
        v = js.Draft7Validator(schema, format_checker=js.Draft7Validator.FORMAT_CHECKER)
        out += ["%s: %s" % (n, e.message) for e in v.iter_errors(doc)]
    return out


# ---------------------------------------------------------------------------------------------------- Scoop

class ScoopBump(unittest.TestCase):
    def setUp(self):
        self.m = _json(SCOOP)
        self.lock = _json(LOCK)

    def test_manifest_is_bumped_to_1_1_0_with_the_real_wheel_hash(self):
        self.assertEqual(self.m["version"], VERSION)
        self.assertEqual(self.m["hash"], self.lock["inputs"]["wheel"]["sha256"])
        self.assertEqual(self.m["url"], "https://files.pythonhosted.org/packages/py3/l/logicpacks/"
                         "logicpacks-1.1.0-py3-none-any.whl#/logicpacks-1.1.0-py3-none-any.whl")
        self.assertEqual(fm.validate_scoop(SCOOP), [])

    def test_checkver_autoupdate_flow_writes_exactly_this_manifest(self):
        """A PyPI-shaped index says 1.1.0 + the wheel sha256: checkver/autoupdate must give the committed url + hash."""
        sha, ver = self.m["hash"], VERSION

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/pypi/logicpacks/json":
                    body = {"info": {"version": ver}}
                elif self.path == "/pypi/logicpacks/%s/json" % ver:
                    body = {"info": {"version": ver}, "urls": [
                        {"packagetype": "sdist", "digests": {"sha256": "0" * 64}},
                        {"packagetype": "bdist_wheel", "digests": {"sha256": sha}}]}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old = (fm.PYPI_BASE, fm.FILES_BASE)
        try:
            fm.set_pypi_base("http://127.0.0.1:%d" % srv.server_address[1])
            self.assertEqual(fm.scoop_checkver(SCOOP), VERSION)
            url, h = fm.scoop_autoupdate(VERSION, SCOOP)
        finally:
            fm.PYPI_BASE, fm.FILES_BASE = old
            srv.shutdown()
            srv.server_close()
        self.assertEqual((url, h), (self.m["url"], self.m["hash"]))

    @unittest.skipUnless(PYPI, "PyPI does not answer: live Scoop check skipped")
    def test_live_pypi_checkver_autoupdate_dry_run_matches(self):
        pypi, _ = _live_1_1_0()
        if pypi is None:
            self.skipTest("logicpacks 1.1.0 is NOT live on PyPI: keep scoop/lpc.json on its pin; after the release run "
                          "fill_manifests.py --scoop 1.1.0")
        before = _read(SCOOP)
        r = subprocess.run([sys.executable, FILL, "--scoop", VERSION, "--dry-run", "--json"],
                           capture_output=True, text=True, timeout=300)
        out = json.loads(r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((out["sha256"], out["url"], out["has_lpc"]), (self.m["hash"], self.m["url"], True))
        self.assertEqual(pypi, self.m["hash"])
        self.assertEqual(_read(SCOOP), before, "--dry-run must not write")

    @unittest.skipUnless(PYPI and GITHUB, "PyPI or GitHub does not answer")
    def test_live_release_hashes_agree(self):
        pypi, gh = _live_1_1_0()
        if pypi is None or gh is None:
            self.skipTest("logicpacks 1.1.0 is NOT live (PyPI %s, GitHub release %s): the winget/Scoop manifests stay "
                          "parameterized (templates + fill_manifests.py)" % (pypi is not None, gh is not None))
        sums = dict(reversed(ln.split()) for ln in gh.splitlines() if ln.strip())
        self.assertEqual(sums.get("logicpacks-1.1.0-py3-none-any.whl"), pypi)
        self.assertEqual(self.m["hash"], pypi)


# ---------------------------------------------------------------------------------------------------- winget

class WingetSchemas(unittest.TestCase):
    def test_vendored_schemas_are_the_official_files(self):
        src = _json(os.path.join(vo.SCHEMA_DIR, "SOURCES.json"))
        self.assertEqual(sorted(src["files"]), sorted(vo.SCHEMA_FILES.values()))
        for f, meta in src["files"].items():
            data = _read(os.path.join(vo.SCHEMA_DIR, f), "rb")
            self.assertEqual(hashlib.sha256(data).hexdigest(), meta["sha256"], f)
            doc = json.loads(data)
            self.assertEqual(doc["$schema"], "http://json-schema.org/draft-07/schema#")
            self.assertTrue(doc["$id"].lower().endswith(".1.10.0.schema.json"), doc["$id"])

    def test_validator_implements_every_keyword_the_schemas_use(self):
        union = set()
        for kind in vo.SCHEMA_FILES:
            used = vo.schema_keywords(vo.load_schema(kind))
            self.assertLessEqual(used, vo.KNOWN_KEYWORDS, kind)
            union |= used
        for k in ("pattern", "enum", "$ref", "required", "maxLength", "oneOf", "not", "format", "uniqueItems"):
            self.assertIn(k, union)

    @unittest.skipUnless(_answers("https://aka.ms/"), "aka.ms does not answer")
    def test_upstream_schemas_unchanged(self):
        src = _json(os.path.join(vo.SCHEMA_DIR, "SOURCES.json"))
        for f, meta in src["files"].items():
            try:
                data = _get(meta["url"], timeout=30)
            except (urllib.error.URLError, OSError) as e:
                self.skipTest("could not fetch %s: %s" % (meta["url"], e))
            if hashlib.sha256(data).hexdigest() != meta["sha256"]:
                # a whitespace-only upstream change is fine; a content change is not
                self.assertEqual(json.loads(data), _json(os.path.join(vo.SCHEMA_DIR, f)), f)


class WingetManifests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-winget-")
        self.lock = _json(LOCK)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _inst(self, folder=MANIFESTS):
        return vo.load_yaml(os.path.join(folder, FILES["installer"]))[1]

    def test_committed_set_passes_official_schema_and_winget_rules(self):
        errs, warns, checks = vo.validate_folder(MANIFESTS)
        self.assertEqual(errs, [])
        self.assertEqual(warns, [])
        self.assertEqual(checks, {"schema": "pass", "winget": "pass", "layout": "pass", "lpc": "pass"})
        self.assertEqual(sorted(os.listdir(MANIFESTS)), sorted(FILES.values()))

    def test_committed_set_has_real_url_and_sha_from_the_lock(self):
        inst = self._inst()
        self.assertEqual(len(inst["Installers"]), 1)
        x = inst["Installers"][0]
        self.assertEqual(x["InstallerUrl"], self.lock["installer_url"])
        self.assertEqual(x["InstallerSha256"], self.lock["sha256"].upper())
        self.assertEqual(x["Architecture"], "x64")
        self.assertIs(inst["ArchiveBinariesDependOnPath"], True)
        self.assertEqual(inst["ManifestVersion"], "1.10.0")
        self.assertEqual(self.lock["version"], VERSION)
        self.assertEqual(self.lock["inputs"]["wheel"]["sha256"], _json(SCOOP)["hash"])
        self.assertTrue(self.lock["inputs"]["wheel"]["url"].endswith("/logicpacks-1.1.0-py3-none-any.whl"))
        for text in (_read(os.path.join(MANIFESTS, f)) for f in FILES.values()):
            self.assertNotRegex(text, r"\{\{[A-Z0-9_]+\}\}")

    def test_committed_set_is_exactly_what_fill_manifests_writes(self):
        rd = self._inst()["ReleaseDate"]
        out = fm.fill(VERSION, self.lock["installer_url"], self.lock["sha256"], os.path.join(self.tmp, "o"),
                      release_date=rd)
        for f in FILES.values():
            self.assertEqual(_read(os.path.join(out, f)), _read(os.path.join(MANIFESTS, f)), f)
        self.assertEqual(fm.validate_set(MANIFESTS), [])

    def test_templates_stay_parameterized_for_any_version(self):
        for f in FILES.values():
            self.assertIn("{{VERSION}}", _read(os.path.join(fm.TEMPLATES, f)))
        self.assertEqual(fm.validate_set(fm.TEMPLATES, allow_placeholders=True), [])
        v = "1.2.3"
        url = "https://github.com/Tech-Realm/logicpacks-cli/releases/download/v%s/lpc-%s-windows-x64.zip" % (v, v)
        out = fm.fill(v, url, "ab" * 32, self.tmp, release_date="2027-02-01")
        errs, _, checks = vo.validate_folder(out)
        self.assertEqual(errs, [])
        self.assertEqual(checks["lpc"], "pass")

    @unittest.skipUnless(HAVE_REF, "jsonschema/PyYAML not importable: reference cross-check skipped")
    def test_reference_jsonschema_and_pyyaml_agree(self):
        import yaml as y
        self.assertEqual(_ref_errors(MANIFESTS), [])
        for f in FILES.values():
            text = _read(os.path.join(MANIFESTS, f))
            self.assertEqual(vo.load_yaml(os.path.join(MANIFESTS, f))[1], y.safe_load(text), f)

    # each mutation: (kind, transform, substring of an expected error, schema-level?)
    MUTATIONS = [
        ("version", lambda t: t.replace('PackageVersion: "1.1.0"', "PackageVersion: 1.10"), "must be string", True),
        ("installer", lambda t: re.sub(r'InstallerSha256: "([0-9A-F]{63})[0-9A-F]"', r'InstallerSha256: "\1"', t),
         "InstallerSha256", True),
        ("installer", lambda t: t.replace("Architecture: \"x64\"", "Architecture: \"x65\""), "is not one of", True),
        ("installer", lambda t: t.replace('ReleaseDate: "2027-01-01"', 'ReleaseDate: "2027-13-01"'), "not a date",
         True),
        ("installer", lambda t: t.replace("InstallerUrl: \"https://", "InstallerUrl: \"ftp://"), "InstallerUrl", True),
        ("installer", lambda t: t.replace("UpgradeBehavior: install", "UpgradeBehavior: sideways"), "is not one of",
         True),
        ("defaultLocale", lambda t: t.replace("License: Apache-2.0\n", ""), "License is required", True),
        ("version", lambda t: t.replace("DefaultLocale: en-US", "DefaultLocale: en-GB"), "PackageLocale", False),
        ("installer", lambda t: t.replace("Commands:", "Foo: bar\nCommands:"), "unknown field Foo", False),
        ("version", lambda t: t.replace("DefaultLocale:", 'packageVersion: "1.1.0"\nDefaultLocale:'),
         "duplicate field", False),
        ("installer", lambda t: re.sub(r"NestedInstallerFiles:\n(  .*\n)+", "", t), "needs NestedInstallerFiles",
         False),
        ("installer", lambda t: t.replace('RelativeFilePath: "lpc.exe"', 'RelativeFilePath: "..\\\\lpc.exe"'),
         "inside the archive", False),
        ("installer", lambda t: t.replace("InstallerUrl: \"https://", "InstallerUrl: \"http://"), "must be https",
         False),
        ("installer", lambda t: t.replace("InstallerType: zip", "InstallerType: exe"), "only for zip", False),
        ("installer", lambda t: t.replace("ManifestType: installer", "  - Architecture: \"x64\"\n"
                                          "    InstallerUrl: \"https://example.com/a.zip\"\n"
                                          "    InstallerSha256: \"" + "A" * 64 + "\"\nManifestType: installer"),
         "duplicate installer", False),
        ("installer", lambda t: re.sub(r'InstallerSha256: "[0-9A-F]{64}"', 'InstallerSha256: "{{SHA256}}"', t),
         "placeholder", False),
        ("installer", lambda t: t.split("\n", 1)[1], "first line", False),
        ("installer", lambda t: t.replace("/v1.1.0/", "/v1.0.0/"), "InstallerUrl must be", False),
        ("installer", lambda t: t.replace("ArchiveBinariesDependOnPath: true", "ArchiveBinariesDependOnPath: false"),
         "must be true", False),
        ("installer", lambda t: t.replace("ManifestVersion: 1.10.0", "ManifestVersion: 1.6.0").replace(
            "installer.1.10.0.schema", "installer.1.6.0.schema"), "1.9.0 or newer", False),
    ]

    def test_every_mutation_is_caught(self):
        for i, (kind, fn, want, schema_level) in enumerate(self.MUTATIONS):
            with self.subTest(i=i, want=want):
                d = _copy_set(os.path.join(self.tmp, str(i)))
                _edit(d, kind, fn)
                try:
                    errs = vo.validate_folder(d)[0]
                except vo.Invalid as e:
                    errs = [str(e)]
                self.assertTrue(any(want in e for e in errs), "%r not in %s" % (want, errs))
                if schema_level and HAVE_REF:
                    self.assertTrue(_ref_errors(d), "jsonschema missed mutation %d (%s)" % (i, want))

    def test_layout_rules(self):
        d = _copy_set(self.tmp, version="1.1.1")  # folder says 1.1.1, manifests say 1.1.0
        errs = vo.validate_folder(d)[0]
        self.assertTrue(any("winget-pkgs layout" in e for e in errs), errs)
        d2 = _copy_set(os.path.join(self.tmp, "b"))
        os.rename(os.path.join(d2, FILES["defaultLocale"]), os.path.join(d2, ID + ".locale.en-us.yaml"))
        errs = vo.validate_folder(d2)[0]
        self.assertTrue(any("must be named" in e for e in errs), errs)
        d3 = _copy_set(os.path.join(self.tmp, "c"))
        os.remove(os.path.join(d3, FILES["version"]))
        self.assertTrue(any("exactly one version" in e for e in vo.validate_folder(d3)[0]))

    def test_yaml_core_typing(self):
        self.assertIs(vo.typed_scalar("true", "x"), True)
        self.assertEqual(vo.typed_scalar("1.10", "x"), 1.1)
        self.assertEqual(vo.typed_scalar("1.10.0", "x"), "1.10.0")
        self.assertEqual(vo.typed_scalar('"1.10"', "x"), "1.10")
        self.assertEqual(vo.typed_scalar("10.0.17763.0", "x"), "10.0.17763.0")
        self.assertIsNone(vo.typed_scalar("~", "x"))
        self.assertEqual(vo.typed_scalar("0x1F", "x"), 31)

    def test_zip_check_catches_sha_and_layout(self):
        zp = os.path.join(self.tmp, "lpc.zip")
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("lpc.exe", b"MZ" + b"\0" * 64)
            z.writestr("python/python.exe", b"MZ")
        sha = hashlib.sha256(_read(zp, "rb")).hexdigest()
        url = "https://github.com/Tech-Realm/logicpacks-cli/releases/download/v9.9.9/lpc-9.9.9-windows-x64.zip"
        out = fm.fill("9.9.9", url, sha, os.path.join(self.tmp, "m"), release_date="2027-01-01")
        self.assertEqual(vo.check_zip(out, zp)[1], [])
        with zipfile.ZipFile(zp, "a") as z:
            z.writestr("extra.txt", b"x")  # new bytes -> new sha
        self.assertTrue(any("sha256" in e for e in vo.check_zip(out, zp)[1]))
        bad = os.path.join(self.tmp, "bad.zip")
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("lpc.exe", b"#!not a PE")
        errs = vo.check_zip(out, bad)[1]
        self.assertTrue(any("not a Windows executable" in e for e in errs), errs)
        self.assertTrue(any("python/python.exe" in e for e in errs), errs)

    def test_cli_end_to_end(self):
        r = subprocess.run([sys.executable, VALIDATE, MANIFESTS, "--json"], capture_output=True, text=True, timeout=60)
        out = json.loads(r.stdout)
        self.assertEqual((r.returncode, out["ok"], out["errors"]), (0, True, []), r.stderr)
        r = subprocess.run([sys.executable, VALIDATE, MANIFESTS], capture_output=True, text=True, timeout=60)
        self.assertIn("Manifest validation succeeded", r.stdout)
        d = _copy_set(self.tmp)
        _edit(d, "installer", lambda t: t.replace("Commands:", "Bogus: 1\nCommands:"))
        r = subprocess.run([sys.executable, VALIDATE, d, "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertFalse(json.loads(r.stdout)["ok"])

    def test_cli_no_installer_manifest_reports_instead_of_crashing(self):
        """--zip / --live on a folder without an installer manifest: one JSON object, exit 2, no traceback."""
        zp = os.path.join(self.tmp, "any.zip")
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("lpc.exe", b"MZ")
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        partial = _copy_set(self.tmp)
        os.remove(os.path.join(partial, FILES["installer"]))
        for folder in (empty, partial):
            for extra in (["--zip", zp], ["--live"], ["--live", "--require-live"], ["--zip", zp, "--live"]):
                r = subprocess.run([sys.executable, VALIDATE, folder, "--json"] + extra, capture_output=True,
                                   text=True, timeout=60)
                self.assertNotIn("Traceback", r.stderr, (folder, extra))
                out = json.loads(r.stdout)
                self.assertEqual((r.returncode, out["ok"]), (2, False), (folder, extra, r.stdout))
                self.assertTrue(any("installer manifest" in e for e in out["errors"]), out["errors"])
                self.assertIsNone(out["live"])
        with self.assertRaises(vo.Invalid):
            vo.installers(empty)

    def test_require_live_compares_the_downloaded_sha256(self):
        """--require-live does not stop at HTTP 200: the downloaded bytes must hash to InstallerSha256."""
        real = (vo.live_status, vo.live_sha256)
        want = self.lock["sha256"].upper()
        try:
            vo.live_status = lambda url, timeout=20: {"url": url, "state": "live", "status": 200, "bytes": 1}
            for served, code in ((want, 0), ("0" * 64, 2)):
                vo.live_sha256 = lambda url, timeout=60, _s=served: (_s, self.lock["bytes"])
                buf = io.StringIO()
                old, sys.stdout = sys.stdout, buf
                try:
                    rc = vo.main([MANIFESTS, "--live", "--require-live", "--json"])
                finally:
                    sys.stdout = old
                out = json.loads(buf.getvalue())
                self.assertEqual(rc, code, out)
                self.assertEqual(out["live"][0]["sha256_ok"], served == want)
                if code:
                    self.assertIn("the manifest says " + want, out["error"])
            # plain --live stays a HEAD: no download
            vo.live_sha256 = lambda *a, **k: self.fail("--live without --require-live must not download")
            buf = io.StringIO()
            old, sys.stdout = sys.stdout, buf
            try:
                self.assertEqual(vo.main([MANIFESTS, "--live", "--json"]), 0)
            finally:
                sys.stdout = old
        finally:
            vo.live_status, vo.live_sha256 = real

    @unittest.skipUnless(GITHUB, "GitHub does not answer")
    def test_installer_url_state(self):
        """The zip must be uploaded by the lead. Until it is, say so plainly (skip); once it is, check its bytes."""
        st = vo.live_status(self.lock["installer_url"])
        if st["state"] == "unreachable":
            self.skipTest("InstallerUrl unreachable: %s" % st)
        if st["state"] == "not-uploaded":
            self.skipTest("lpc-1.1.0-windows-x64.zip is NOT on the v1.1.0 GitHub release yet (404): the lead uploads "
                          "the exact zip (sha256 %s), see docs/release/WINDOWS-SUBMIT.md" % self.lock["sha256"])
        data = _get(self.lock["installer_url"], timeout=300)
        self.assertEqual(hashlib.sha256(data).hexdigest(), self.lock["sha256"])

    @unittest.skipUnless(os.path.isfile(SUBMIT_DOC), "docs/release/ is not exported")
    def test_submit_doc_names_the_real_values(self):
        doc = _read(SUBMIT_DOC)
        for needle in (self.lock["sha256"], self.lock["sha256"].upper(), self.lock["installer_url"],
                       _json(SCOOP)["hash"], "validate_offline.py", "reproduce_zip.py", "winget-pkgs",
                       "winget validate", "wingetcreate", "scoop", "manifests/t/TechRealm/LogicPacks/1.1.0"):
            self.assertIn(needle, doc)

    def test_public_export_gate_passes_on_these_files(self):
        """docs/ and install/ are exported to the public repo: scripts/export-oss.sh DENY + WORDING must not hit."""
        script = os.path.join(ROOT, "scripts", "export-oss.sh")
        if not os.path.exists(script):
            self.skipTest("scripts/export-oss.sh is not in this tree (public export)")
        src = _read(script)
        pats = {}
        for name in ("DENY", "WORDING"):
            m = re.search(r"^%s = (\[.*?\])\n" % name, src, re.M | re.S)
            self.assertIsNotNone(m, name)
            pats[name] = re.compile("|".join("(?:%s)" % p for p in eval(m.group(1), {})), re.I)  # noqa: S307
        paths = [SUBMIT_DOC, os.path.join(WIN, "README.md"), os.path.join(WIN, "DECISION-winget.md"), SCOOP,
                 os.path.abspath(__file__)]
        for base in (WINGET, STANDALONE):
            for d, _, fs in os.walk(base):
                paths += [os.path.join(d, f) for f in fs if f.endswith((".py", ".md", ".json", ".yaml"))]
        hits = []
        for p in paths:
            if not os.path.exists(p):
                continue
            for i, line in enumerate(_read(p).splitlines(), 1):
                if "deny-ok" in line:
                    continue
                for name, rx in pats.items():
                    m = rx.search(line)
                    if m:
                        hits.append("%s:%d %s %r" % (os.path.relpath(p, ROOT), i, name, m.group(0)))
        self.assertEqual(hits, [])


@unittest.skipUnless(os.environ.get("LPC_WINGET_E2E") == "1", "set LPC_WINGET_E2E=1 to rebuild the zip from the lock")
class ZipEndToEnd(unittest.TestCase):
    def test_rebuild_is_byte_identical_and_validates_with_the_zip(self):
        lock = _json(LOCK)
        out = tempfile.mkdtemp(prefix="lpc-winzip-e2e-")
        # downloads go to a throwaway cache inside `out` (deleted below) unless LPC_WINBUILD_CACHE keeps them
        cache = os.environ.get("LPC_WINBUILD_CACHE") or os.path.join(out, "cache")
        try:
            r = subprocess.run([sys.executable, REPRO, LOCK, "--cache", cache, "--out", out, "--json"],
                               capture_output=True, text=True, timeout=1200)
            res = json.loads(r.stdout)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual((res["sha256"], res["bytes"]), (lock["sha256"], lock["bytes"]))
            r = subprocess.run([sys.executable, VALIDATE, MANIFESTS, "--zip", res["path"], "--json"],
                               capture_output=True, text=True, timeout=120)
            v = json.loads(r.stdout)
            self.assertEqual((r.returncode, v["checks"].get("zip")), (0, "pass"), r.stdout)
            if shutil.which("wine"):
                run = os.path.join(out, "Program Files", "lpc")
                with zipfile.ZipFile(res["path"]) as z:
                    z.extractall(run)
                env = dict(os.environ, WINEDEBUG="-all", WINEPREFIX=os.path.join(out, "wineprefix"))
                w = subprocess.run(["wine", os.path.join(run, "lpc.exe"), "--version"], capture_output=True,
                                   text=True, env=env, timeout=600, cwd=run)
                self.assertEqual(w.returncode, 0, w.stderr[-800:])
                self.assertIn("lpc 1.1.0", w.stdout)
        finally:
            shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
