"""Windows distro manifests (install/distros/windows): Scoop lpc.json and the winget 1.10 templates + fill script.

Stdlib only. Network tests (PyPI) skip when PyPI does not answer. The PowerShell end-to-end runs the embedded Scoop
installer for real (uv and pip --user legs, into temp dirs) when pwsh is on PATH or LPC_PWSH points at it.
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WIN = os.path.join(ROOT, "install", "distros", "windows")
WINGET = os.path.join(WIN, "winget")
SCOOP = os.path.join(WIN, "scoop", "lpc.json")
FILL = os.path.join(WINGET, "fill_manifests.py")
sys.path.insert(0, WINGET)
import fill_manifests as fm  # noqa: E402

SHA = "ab" * 32
URL = "https://github.com/Tech-Realm/logicpacks-cli/releases/download/v1.0.47/lpc-1.0.47-windows-x64.zip"


def _read(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def _write(path, data, mode="w"):
    with open(path, mode) as f:
        f.write(data)


def _get(url, timeout=60):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def _pypi_ok():
    try:
        urllib.request.urlopen("https://pypi.org/pypi/logicpacks/json", timeout=10).close()
        return True
    except Exception:
        return False


PYPI = _pypi_ok()
PWSH = os.environ.get("LPC_PWSH") or shutil.which("pwsh")
NT = os.name == "nt"
EXE = ".exe" if NT else ""  # uv/pip console scripts are .exe launchers on Windows
SYS_PATH = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32") if NT else "/usr/bin:/bin"


def _python():
    """A real Python for the pip leg: python3, else python (setup-python on Windows has no python3.exe)."""
    for name in ("python3", "python"):
        p = shutil.which(name)
        if p and "WindowsApps" not in p:
            return p
    return None


def _wrapper_target(text, env):
    """Resolve the program a .cmd wrapper runs, as cmd.exe would: last line '"<path>" %*', %VAR% expanded."""
    last = text.rstrip("\r\n").split("\r\n")[-1]
    m = re.match(r'^"(.+)" %\*$', last)
    assert m, last
    envi = {k.upper(): v for k, v in env.items()}

    def var(mm):
        if mm.group(0) == "%%":
            return "%"
        return envi[mm.group(1).upper()]
    return re.sub(r"%%|%([A-Za-z_][A-Za-z0-9_]*)%", var, m.group(1))


def _fake_wheel(scripts):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("logicpacks-9.9.9.dist-info/METADATA", "Name: logicpacks\n")
        if scripts is not None:
            z.writestr("logicpacks-9.9.9.dist-info/entry_points.txt",
                       "[console_scripts]\n" + "".join("%s = lp.x:main\n" % n for n in scripts))
    return buf.getvalue()


class YamlSubset(unittest.TestCase):
    def test_parses_nested_blocks(self):
        doc = fm.parse_yaml_subset(
            "# c\nA: 1.6.0\nB: \"x: y\"\nC: 'it''s'\nL:\n  - a\n  - b\nM:\n  - K: v\n    J: \"w\"\n  - K: v2\n"
            "N:\n  P: https://x.io/a#b\nE:\n")
        self.assertEqual(doc, {"A": "1.6.0", "B": "x: y", "C": "it's", "L": ["a", "b"],
                               "M": [{"K": "v", "J": "w"}, {"K": "v2"}], "N": {"P": "https://x.io/a#b"}, "E": None})

    def test_list_at_same_indent_and_comments(self):
        self.assertEqual(fm.parse_yaml_subset("T:\n- a # note\n- \"b\"\n"), {"T": ["a", "b"]})

    def test_rejects_outside_subset(self):
        for bad in ("A: [1, 2]\n", "A: {x: 1}\n", "A: |\n  x\n", "A: 1\nA: 2\n", "A: 1\n   B: 2\n",
                    "\tA: 1\n", "A: b: c\n", "just text\n", "A: \"open\n"):
            with self.assertRaises(fm.ManifestError, msg=bad):
                fm.parse_yaml_subset(bad)

    def test_agrees_with_pyyaml_when_installed(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed (optional cross-check)")
        for fname in fm.FILES.values():
            text = _read(os.path.join(fm.TEMPLATES, fname))
            ref = json.loads(json.dumps(yaml.safe_load(text), default=str))
            ours = fm.parse_yaml_subset(text, fname)
            self.assertEqual(json.dumps(ours, sort_keys=True), json.dumps(_strs(ref), sort_keys=True))


def _strs(x):
    if isinstance(x, dict):
        return {k: _strs(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_strs(v) for v in x]
    if isinstance(x, bool):
        return "true" if x else "false"
    return x if x is None else str(x)


class WingetTemplates(unittest.TestCase):
    def test_three_files_schema_160(self):
        self.assertEqual(sorted(os.listdir(fm.TEMPLATES)), sorted(fm.FILES.values()))
        self.assertEqual(fm.validate_set(fm.TEMPLATES, allow_placeholders=True), [])

    def test_templates_are_placeholders_not_submittable(self):
        errs = fm.validate_set(fm.TEMPLATES)
        self.assertTrue(any("placeholder" in e for e in errs), errs)
        for tok in ("{{VERSION}}", "{{URL}}", "{{SHA256}}"):
            self.assertIn(tok, "".join(_read(os.path.join(fm.TEMPLATES, f)) for f in fm.FILES.values()))

    def test_required_fields_per_schema(self):
        docs = {k: d for k, (_, d) in fm.load_set(fm.TEMPLATES).items()}
        need = {"version": ["PackageIdentifier", "PackageVersion", "DefaultLocale", "ManifestType", "ManifestVersion"],
                "installer": ["PackageIdentifier", "PackageVersion", "Installers", "ManifestType", "ManifestVersion"],
                "defaultLocale": ["PackageIdentifier", "PackageVersion", "PackageLocale", "Publisher", "PackageName",
                                  "License", "ShortDescription", "ManifestType", "ManifestVersion"]}
        for kind, keys in need.items():
            for k in keys:
                self.assertIn(k, docs[kind], (kind, k))
                broken = dict(docs[kind])
                del broken[k]
                broken = json.loads(fm.PLACEHOLDER.sub(lambda m: fm._SAMPLE[m.group(0)], json.dumps(broken)))
                self.assertTrue(fm.CHECKS[kind](broken), "%s without %s should fail" % (kind, k))
        inst = docs["installer"]
        self.assertEqual((inst["InstallerType"], inst["NestedInstallerType"]), ("zip", "portable"))
        self.assertEqual(inst["NestedInstallerFiles"][0]["PortableCommandAlias"], "lpc")

    def test_checks_catch_bad_values(self):
        ok = json.loads(fm.PLACEHOLDER.sub(lambda m: fm._SAMPLE[m.group(0)],
                                           json.dumps(fm.load_set(fm.TEMPLATES)["installer"][1])))
        self.assertEqual(fm.check_installer(ok), [])
        for path, val in ((("Installers", 0, "InstallerSha256"), "xyz"), (("Installers", 0, "InstallerUrl"), "ftp://a"),
                          (("Installers", 0, "Architecture"), "mips"), (("InstallerType",), "tarball"),
                          (("ReleaseDate",), "31/12/2026"), (("PackageIdentifier",), "NoDot"),
                          (("ManifestType",), "version")):
            bad = json.loads(json.dumps(ok))
            tgt = bad
            for p in path[:-1]:
                tgt = tgt[p]
            tgt[path[-1]] = val
            self.assertTrue(fm.check_installer(bad), path)
        bad = json.loads(json.dumps(ok))
        del bad["NestedInstallerType"]
        self.assertTrue(any("NestedInstallerType" in e for e in fm.check_installer(bad)))


class FillRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-winget-")
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_fill_then_parse_back(self):
        dest = fm.fill("1.0.47", URL, SHA, out=self.tmp, exe="bin\\lpc.exe", arch="arm64", release_date="2026-12-31")
        self.assertEqual(dest, os.path.join(self.tmp, "manifests", "t", "TechRealm", "LogicPacks", "1.0.47"))
        self.assertEqual(fm.validate_set(dest), [])
        docs = {k: d for k, (_, d) in fm.load_set(dest).items()}
        for d in docs.values():
            self.assertEqual(d["PackageVersion"], "1.0.47")
            self.assertEqual(d["ManifestVersion"], "1.10.0")
        inst = docs["installer"]
        self.assertEqual(inst["Installers"], [{"Architecture": "arm64", "InstallerUrl": URL, "InstallerSha256": SHA.upper()}])
        self.assertEqual(inst["NestedInstallerFiles"][0]["RelativeFilePath"], "bin\\lpc.exe")
        self.assertEqual(inst["ReleaseDate"], "2026-12-31")
        for f in os.listdir(dest):
            text = _read(os.path.join(dest, f))
            self.assertNotIn("{{", text)
            self.assertNotIn("# Template:", text)
            self.assertTrue(text.startswith("# yaml-language-server: $schema=https://aka.ms/winget-manifest."))
        # filling again is idempotent
        self.assertEqual(fm.fill("1.0.47", URL, SHA, out=self.tmp, exe="bin\\lpc.exe", arch="arm64",
                                 release_date="2026-12-31"), dest)
        self.assertEqual(fm.validate_set(dest), [])

    def test_fill_rejects_bad_input(self):
        for args in (("1.0", "http://x/a.zip", SHA), ("1.0", URL, "nothex"), ("", URL, SHA), ("1.0", URL, SHA[:-2]),
                     ('1.0"x', URL, SHA), ("1.0", URL + '"', SHA)):
            with self.assertRaises(fm.ManifestError, msg=args):
                fm.fill(*args, out=self.tmp)
        for exe in ("lpc", "..\\lpc.exe", "C:\\lpc.exe", '"a.exe', "bin/../../evil.exe", "bin\\..\\x.exe", "a//b.exe"):
            with self.assertRaises(fm.ManifestError, msg=exe):
                fm.fill("1.0.47", URL, SHA, out=self.tmp, exe=exe)

    def test_cli_with_file_json_and_exit_codes(self):
        z = os.path.join(self.tmp, "lpc.zip")
        _write(z, b"PK\x05\x06" + b"\0" * 18, "wb")
        want = hashlib.sha256(_read(z, "rb")).hexdigest()
        r = subprocess.run([sys.executable, FILL, "--version", "1.0.47", "--url", URL, "--file", z, "--out", self.tmp,
                            "--json"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["sha256"], want.upper())
        r = subprocess.run([sys.executable, FILL, "--check", out["path"], "--json"], capture_output=True, text=True)
        self.assertEqual((r.returncode, json.loads(r.stdout)["errors"]), (0, []))
        r = subprocess.run([sys.executable, FILL, "--check", fm.TEMPLATES, "--json"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertFalse(json.loads(r.stdout)["ok"])
        r = subprocess.run([sys.executable, FILL, "--version", "1.0.47", "--url", URL, "--file", z, "--sha256", SHA,
                            "--out", self.tmp], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("does not match", r.stderr)
        r = subprocess.run([sys.executable, FILL, "--version", "1.0.47"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        r = subprocess.run([sys.executable, FILL, "--version", "1.0.47", "--url", URL, "--file",
                            os.path.join(self.tmp, "missing.zip")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        # argparse errors are JSON too with --json, and every JSON answer has error + errors[]
        r = subprocess.run([sys.executable, FILL, "--nope", "--json"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        out = json.loads(r.stdout)
        self.assertEqual((out["ok"], len(out["errors"])), (False, 1))
        self.assertIn("--nope", out["error"])
        r = subprocess.run([sys.executable, FILL, "--version", "1.0.47", "--json"], capture_output=True, text=True)
        out = json.loads(r.stdout)
        self.assertEqual((r.returncode, out["errors"], out["error"]), (2, [out["error"]], out["error"]))
        self.assertTrue(out["error"])


class ScoopManifest(unittest.TestCase):
    def setUp(self):
        self.m = json.loads(_read(SCOOP))

    def test_valid(self):
        self.assertEqual(fm.validate_scoop(SCOOP), [])

    def test_shape(self):
        m = self.m
        self.assertEqual(m["bin"], ["lpc.cmd", "logicpacks.cmd"])
        self.assertEqual(m["license"], "Apache-2.0")
        self.assertTrue(m["url"].endswith("#/logicpacks-%s-py3-none-any.whl" % m["version"]))
        body = "\n".join(m["installer"]["script"])
        self.assertIn("tool install --force", body)
        self.assertIn("-m pip install --user", body)
        self.assertIn("'lpc', 'logicpacks'", body)
        self.assertNotIn("\t", body)
        au = m["autoupdate"]
        self.assertEqual(au["url"].replace("$version", m["version"]), m["url"])

    def test_validator_catches_breakage(self):
        tmp = tempfile.mkdtemp(prefix="lp-scoop-")
        self.addCleanup(shutil.rmtree, tmp)
        for key, val in (("hash", "nope"), ("bin", ["lpc.exe"]), ("url", "http://x/y.whl"), ("checkver", {"github": "x"}),
                         ("uninstaller", {"script": ["uv tool uninstall logicpacks"]}), ("version", "$version")):
            m = dict(self.m, **{key: val})
            p = os.path.join(tmp, "lpc.json")
            _write(p, json.dumps(m))
            self.assertTrue(fm.validate_scoop(p), key)

    def test_bump_round_trip(self):
        tmp = tempfile.mkdtemp(prefix="lp-scoop-")
        self.addCleanup(shutil.rmtree, tmp)
        p = os.path.join(tmp, "lpc.json")
        shutil.copy(SCOOP, p)
        fm.bump_scoop("1.0.99", SHA.upper(), p)
        m = json.loads(_read(p))
        self.assertEqual((m["version"], m["hash"]), ("1.0.99", SHA))
        self.assertEqual(m["autoupdate"]["url"].replace("$version", "1.0.99"), m["url"])
        self.assertEqual(m["installer"], self.m["installer"])
        self.assertEqual(fm.validate_scoop(p), [])

    def test_bump_validates_before_writing(self):
        tmp = tempfile.mkdtemp(prefix="lp-scoop-")
        self.addCleanup(shutil.rmtree, tmp)
        p = os.path.join(tmp, "lpc.json")
        m = dict(self.m, bin=["lpc.exe"])  # invalid manifest: the bump must fail and leave the file as it was
        _write(p, json.dumps(m))
        before = _read(p)
        with self.assertRaises(fm.ManifestError):
            fm.bump_scoop("1.0.99", SHA, p)
        self.assertEqual(_read(p), before)
        self.assertEqual(os.listdir(tmp), ["lpc.json"])

    def test_wheel_console_scripts(self):
        self.assertEqual(fm.wheel_console_scripts(_fake_wheel(["logicpacks", "lpc"])), ["logicpacks", "lpc"])
        self.assertEqual(fm.wheel_console_scripts(_fake_wheel(["logicpacks"])), ["logicpacks"])
        self.assertEqual(fm.wheel_console_scripts(_fake_wheel(None)), [])
        with self.assertRaises(fm.ManifestError):
            fm.wheel_console_scripts(b"not a zip")

    @unittest.skipUnless(PYPI, "PyPI does not answer")
    def test_pypi_errors_are_bad_input(self):
        with self.assertRaises(fm.ManifestError):
            fm.pypi_wheel_sha256("9.9.9")
        r = subprocess.run([sys.executable, FILL, "--scoop", "9.9.9", "--json"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("not on PyPI", json.loads(r.stdout)["error"])

    @unittest.skipUnless(PYPI, "PyPI does not answer")
    def test_scoop_status_flags_a_wheel_without_lpc(self):
        st = fm.wheel_status("1.0.46", "833907355d67ef0d2adbae2529cc74cda138ec30bb5e8f81b63f43f970023193")
        self.assertEqual((st["has_logicpacks"], st["has_lpc"]), (True, False))
        r = subprocess.run([sys.executable, FILL, "--scoop-status", "--json"], capture_output=True, text=True)
        out = json.loads(r.stdout)
        st = fm.wheel_status(self.m["version"], self.m["hash"])
        self.assertEqual((r.returncode, out["has_lpc"]), (0 if st["has_lpc"] else 2, st["has_lpc"]))
        # bumping to a wheel without lpc is refused unless forced, and leaves lpc.json alone
        before = _read(SCOOP)
        r = subprocess.run([sys.executable, FILL, "--scoop", "1.0.46", "--json"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("no lpc command", json.loads(r.stdout)["error"])
        self.assertEqual(_read(SCOOP), before)

    @unittest.skipUnless(PYPI, "PyPI does not answer")
    def test_hash_matches_pypi_and_checkver_paths(self):
        self.assertEqual(fm.pypi_wheel_sha256(self.m["version"]), self.m["hash"])
        d = json.loads(_get(self.m["checkver"]["url"]))
        self.assertRegex(d["info"]["version"], r"^\d+\.\d+")

    @unittest.skipUnless(PYPI, "PyPI does not answer")
    def test_download_url_serves_the_hashed_wheel(self):
        data = _get(self.m["url"].split("#/")[0])
        self.assertEqual(hashlib.sha256(data).hexdigest(), self.m["hash"])


@unittest.skipUnless(PWSH and PYPI, "needs pwsh (PATH or LPC_PWSH) and PyPI")
class ScoopInstallerE2E(unittest.TestCase):
    """Runs the embedded installer/uninstaller scripts as Scoop would ($dir, $version, $cmd set), for real."""

    @classmethod
    def setUpClass(cls):
        cls.m = json.loads(_read(SCOOP))
        cls.tmp = tempfile.mkdtemp(prefix="lp-scoop-e2e-")
        cls.whl_name = "logicpacks-%s-py3-none-any.whl" % cls.m["version"]
        cls.whl = os.path.join(cls.tmp, cls.whl_name)
        data = _get(cls.m["url"].split("#/")[0])
        assert hashlib.sha256(data).hexdigest() == cls.m["hash"]
        _write(cls.whl, data, "wb")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def _app_dir(self, name):
        d = os.path.join(self.tmp, name, "app")
        os.makedirs(d)
        shutil.copy(self.whl, os.path.join(d, self.whl_name))
        return d

    def _run(self, part, app, env, cmd="install"):
        script = "\n".join(self.m[part]["script"])
        pre = "$dir = '%s'; $version = '%s'; $cmd = '%s'\n" % (app, self.m["version"], cmd)
        ps1 = os.path.join(os.path.dirname(app), part + ".ps1")
        _write(ps1, pre + script + "\n")
        return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", ps1], capture_output=True, text=True,
                              env=env, timeout=600)

    def _check_installed(self, app, method, env):
        with open(os.path.join(app, "install-method.txt"), encoding="utf-8-sig") as f:
            lines = f.read().split("\n")
        self.assertEqual(lines[0], method)
        bin_dir = lines[1]
        if method == "pip":
            self.assertTrue(os.path.isfile(lines[2]), lines)  # the interpreter the uninstaller will use
        for name in ("lpc", "logicpacks"):
            cmd = _read(os.path.join(app, name + ".cmd"), "rb").decode("ascii")  # user folders are %VARS%: ASCII
            self.assertIn("\r\n", cmd)
            self.assertIn("exit /b 9009", cmd)
            target = _wrapper_target(cmd, env)
            self.assertEqual(os.path.normcase(target), os.path.normcase(os.path.join(bin_dir, name + EXE)))
        self.assertTrue(os.path.exists(_wrapper_target(_read(os.path.join(app, "logicpacks.cmd"), "rb").decode("ascii"), env)))
        r = subprocess.run([os.path.join(bin_dir, "logicpacks" + EXE), "--version"], capture_output=True, text=True,
                           env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(self.m["version"], r.stdout + r.stderr)
        if NT:  # run the real wrapper through cmd.exe
            r = subprocess.run(["cmd", "/d", "/c", os.path.join(app, "logicpacks.cmd"), "--version"],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(self.m["version"], r.stdout + r.stderr)
        return bin_dir

    def _uv_env(self, uv, base, **extra):
        return dict(os.environ, LPC_SCOOP_METHOD="uv", UV_TOOL_DIR=os.path.join(base, "tools"),
                    UV_TOOL_BIN_DIR=os.path.join(base, "bin"), PATH=os.path.dirname(uv) + os.pathsep + SYS_PATH,
                    **extra)

    def test_uv_leg(self):
        uv = shutil.which("uv")
        if not uv:
            self.skipTest("uv not on PATH")
        app = self._app_dir("uv")
        base = os.path.dirname(app)
        env = self._uv_env(uv, base)
        r = self._run("installer", app, env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        bin_dir = self._check_installed(app, "uv", env)
        self.assertEqual(os.path.realpath(bin_dir), os.path.realpath(os.path.join(base, "bin")))
        r = self._run("uninstaller", app, env, cmd="update")  # update must keep the program
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(bin_dir, "logicpacks" + EXE)))
        r = self._run("uninstaller", app, env, cmd="uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("removed the logicpacks program", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(bin_dir, "logicpacks" + EXE)))

    def test_non_ascii_user_folder(self):
        """C:\\Users\\J\u00fcrgen: the wrapper names the folder as %USERPROFILE%, so it stays ASCII and still resolves."""
        uv = shutil.which("uv")
        if not uv:
            self.skipTest("uv not on PATH")
        app = self._app_dir("uv-u")
        home = os.path.join(os.path.dirname(app), "J\u00fcrgen")
        os.makedirs(home)
        env = self._uv_env(uv, home, USERPROFILE=home)
        for k in ("LOCALAPPDATA", "APPDATA"):
            env.pop(k, None)
        r = self._run("installer", app, env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        bin_dir = self._check_installed(app, "uv", env)
        self.assertIn("J\u00fcrgen", bin_dir)
        self.assertIn('"%USERPROFILE%' + os.sep + "bin" + os.sep + "lpc" + EXE + '" %*',
                      _read(os.path.join(app, "lpc.cmd"), "rb").decode("ascii"))
        r = self._run("uninstaller", app, env, cmd="uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(bin_dir, "logicpacks" + EXE)))

    def test_uninstall_failure_is_reported(self):
        app = self._app_dir("bad-un")
        with open(os.path.join(app, "install-method.txt"), "w", encoding="utf-8-sig") as f:
            f.write("pip\n%s\n%s\n" % (app, os.path.join(app, "gone", "python" + EXE)))
        r = self._run("uninstaller", app, dict(os.environ, PATH=SYS_PATH), cmd="uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout + r.stderr
        self.assertIn("could not remove the logicpacks program", out)
        self.assertIn("-m pip uninstall logicpacks", out)
        self.assertNotIn("lpc: removed", out)
        _write(os.path.join(app, "install-method.txt"), "uv\n%s\n\n" % app)
        r = self._run("uninstaller", app, dict(os.environ, PATH=os.path.join(app, "nothing")), cmd="uninstall")
        self.assertIn("uv tool uninstall logicpacks", r.stdout + r.stderr)
        self.assertNotIn("lpc: removed", r.stdout + r.stderr)

    def test_pip_user_leg(self):
        py = _python()
        if not py:
            self.skipTest("no python3/python on PATH")
        app = self._app_dir("pip")
        base = os.path.dirname(app)
        userbase = os.path.join(base, "userbase")
        env = dict(os.environ, LPC_SCOOP_METHOD="pip", PYTHONUSERBASE=userbase, PIP_NO_INPUT="1",
                   PATH=os.path.dirname(py) + os.pathsep + SYS_PATH)
        env.pop("VIRTUAL_ENV", None)
        r = self._run("installer", app, env)
        if r.returncode != 0 and ("externally-managed" in (r.stdout + r.stderr)
                                  or "not visible in this virtualenv" in (r.stdout + r.stderr)):
            self.skipTest("this python refuses pip --user (externally managed or a virtualenv)")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        bin_dir = self._check_installed(app, "pip", env)
        self.assertTrue(os.path.realpath(bin_dir).startswith(os.path.realpath(userbase)), bin_dir)
        # uninstall must use the recorded interpreter even when PATH no longer has any Python
        r = self._run("uninstaller", app, dict(env, PATH=SYS_PATH), cmd="uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("removed the logicpacks program", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(bin_dir, "logicpacks" + EXE)))

    def test_no_tool_found_fails_plainly(self):
        app = self._app_dir("none")
        env = dict(os.environ, LPC_SCOOP_METHOD="pip", PATH="/nonexistent")
        r = self._run("installer", app, env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("scoop install uv", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
