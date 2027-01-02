"""asdf / mise plugin for lpc (install/distros/asdf-lpc). No network: a fake PyPI JSON server on 127.0.0.1 serves the
release list and the wheels; installs run pip offline (--no-index --no-deps) into a temp ASDF_DATA_DIR.

- list-all / latest-stable read the fake index: only versions with lpc (>= 1.1.0), yanked and junk skipped, PEP 440 order.
- download checks sha256 (mismatch = exit 2, nothing left), unknown or pre-lpc versions = exit 2, index down = exit 3.
- latest-stable takes asdf's QUERY (asdf latest lpc 1.1): 1.1 -> newest stable 1.1.x, never 1.10.
- install builds the wheel of THIS repo (lp/ + logicpacks/, the real entry points), serves it, installs it into an isolated
  venv, and the real `lpc --version` runs through an asdf-style shim (.tool-versions, list-bin-paths). There is no exec-env:
  bin/lpc is a `python -I` wrapper, so a shadowing PYTHONPATH / bad PYTHONHOME cannot reach lpc, and nothing leaks under mise.
- the install marks itself for lp's update notice: upgrade_hint() names asdf / mise, not pipx.
- ASDF_LPC_WHEEL installs a local wheel; a wheel without lpc fails and leaves no half install; dependencies resolve from a
  local --find-links folder (a fake cryptography wheel), and without it the install fails cleanly with index logins redacted.
- When a real asdf or mise is on PATH, the plugin also runs through it (skipped otherwise).
    python3 -m unittest tests.test_distro_asdf"""
import base64
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "install", "distros", "asdf-lpc")
BIN = os.path.join(PLUGIN, "bin")
LIB = os.path.join(PLUGIN, "lib")
BASH = shutil.which("bash")
OFFLINE_PIP = "--no-index --no-deps"
sys.path.insert(0, LIB)
import lpc_asdf  # noqa: E402


def repo_version():
    with open(os.path.join(ROOT, "lp", "__init__.py")) as f:
        return re.search(r'__version__\s*=\s*"([^"]+)"', f.read()).group(1)


def _record_line(name, data):
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return "%s,sha256=%s,%d" % (name, digest, len(data))


def make_wheel(out_dir, version, files, scripts, name="logicpacks", requires=("cryptography>=41",)):
    """A minimal valid wheel: files {arcname: bytes}, scripts {cmd: 'module:func'}."""
    dist = "%s-%s.dist-info" % (name, version)
    meta = {
        dist + "/METADATA": ("Metadata-Version: 2.1\nName: %s\nVersion: %s\nRequires-Python: >=3.9\n%s" % (
            name, version, "".join("Requires-Dist: %s\n" % r for r in requires))).encode(),
        dist + "/WHEEL": b"Wheel-Version: 1.0\nGenerator: test_distro_asdf\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    if scripts:
        meta[dist + "/entry_points.txt"] = ("[console_scripts]\n" + "".join(
            "%s = %s\n" % kv for kv in sorted(scripts.items()))).encode()
    allf = dict(files)
    allf.update(meta)
    path = os.path.join(out_dir, "%s-%s-py3-none-any.whl" % (name, version))
    record = [_record_line(n, d) for n, d in sorted(allf.items())] + [dist + "/RECORD,,"]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in sorted(allf.items()):
            z.writestr(n, d)
        z.writestr(dist + "/RECORD", "\n".join(record) + "\n")
    return path


def repo_wheel(out_dir):
    """The wheel of this repo: every file of lp/ and logicpacks/ (pyproject's package-data '*'), the real entry points."""
    files = {}
    for pkg in ("lp", "logicpacks"):
        for d, dirs, names in os.walk(os.path.join(ROOT, pkg)):
            dirs[:] = sorted(x for x in dirs if x != "__pycache__")
            for n in sorted(names):
                if n.endswith(".pyc"):
                    continue
                p = os.path.join(d, n)
                with open(p, "rb") as f:
                    files[os.path.relpath(p, ROOT).replace(os.sep, "/")] = f.read()
    return make_wheel(out_dir, repo_version(), files, {"lpc": "lp.lpc.main:entry", "logicpacks": "lp.cli:main"})


def tiny_wheel(out_dir, version, with_lpc=True):
    files = {"lp/__init__.py": ('__version__ = "%s"\n' % version).encode(),
             "lp/tiny.py": b"import lp\ndef main():\n    print('tiny lpc ' + lp.__version__)\n"}
    scripts = {"lpc": "lp.tiny:main", "logicpacks": "lp.tiny:main"} if with_lpc else {}
    return make_wheel(out_dir, version, files, scripts)


class FakePyPI(object):
    """PyPI's JSON API shape: /pypi/logicpacks/json -> {"info", "releases": {ver: [file...]}}, files under /files/."""

    def __init__(self):
        self.files = {}  # name -> bytes
        self.releases = {}
        self.hits = []
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                fake.hits.append(self.path)
                if self.path == "/pypi/logicpacks/json":
                    body = json.dumps({"info": {"name": "logicpacks"}, "releases": fake.releases}).encode()
                    ctype = "application/json"
                elif self.path.startswith("/files/") and self.path[7:] in fake.files:
                    body, ctype = fake.files[self.path[7:]], "application/octet-stream"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def add(self, version, path=None, sha=None, yanked=False, name=None):
        entry = []
        if path or name:
            data = b"not a wheel"
            if path:
                with open(path, "rb") as f:
                    data = f.read()
            fname = name or os.path.basename(path)
            self.files[fname] = data
            entry.append({"filename": fname, "url": "%s/files/%s" % (self.url, fname), "packagetype": "bdist_wheel",
                          "digests": {"sha256": sha or hashlib.sha256(data).hexdigest()}, "yanked": yanked})
        self.releases[version] = entry

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# What asdf's shim does (asdf exec): find the version (ASDF_LPC_VERSION, else .tool-versions upward), source the
# plugin's exec-env, then run the command from the install's list-bin-paths folders.
SHIM = r"""#!/usr/bin/env bash
set -euo pipefail
cmd="$(basename "$0")"
plugin="$ASDF_DATA_DIR/plugins/lpc"
ver="${ASDF_LPC_VERSION:-}"
if [ -z "$ver" ]; then
  d="$PWD"
  while :; do
    if [ -f "$d/.tool-versions" ]; then ver="$(awk '$1=="lpc"{print $2; exit}' "$d/.tool-versions")"; [ -n "$ver" ] && break; fi
    [ "$d" = / ] && break
    d="$(dirname "$d")"
  done
fi
[ -n "$ver" ] || { echo "No version is set for command $cmd" >&2; exit 126; }
export ASDF_INSTALL_TYPE=version ASDF_INSTALL_VERSION="$ver" ASDF_INSTALL_PATH="$ASDF_DATA_DIR/installs/lpc/$ver"
[ -f "$plugin/bin/exec-env" ] && source "$plugin/bin/exec-env"
for p in $("$plugin/bin/list-bin-paths"); do
  [ -x "$ASDF_INSTALL_PATH/$p/$cmd" ] && exec "$ASDF_INSTALL_PATH/$p/$cmd" "$@"
done
echo "unknown command: $cmd (lpc $ver not installed?)" >&2
exit 127
"""


@unittest.skipUnless(BASH and os.name == "posix", "asdf and mise plugins run under bash on macOS/Linux")
class AsdfPlugin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="asdf-lpc-test-")
        cls.wheels = os.path.join(cls.tmp, "wheels")
        os.makedirs(cls.wheels)
        cls.version = repo_version()
        cls.real = repo_wheel(cls.wheels)
        cls.pypi = FakePyPI()
        cls.pypi.add("1.0.46", tiny_wheel(cls.wheels, "1.0.46"))  # before lpc: never listed
        cls.pypi.add(cls.version, cls.real)
        cls.pypi.add("7.1.1rc1", tiny_wheel(cls.wheels, "7.1.1rc1"))
        cls.pypi.add("7.1.2", tiny_wheel(cls.wheels, "7.1.2"))
        cls.pypi.add("7.1.3", tiny_wheel(cls.wheels, "7.1.3"), yanked=True)  # only yanked files: not listed
        cls.pypi.add("7.1.4", tiny_wheel(cls.wheels, "7.1.4"), sha="0" * 64)  # index sha256 is wrong
        cls.pypi.add("7.10.0", tiny_wheel(cls.wheels, "7.10.0"))
        cls.pypi.add("7.11.0.dev1", tiny_wheel(cls.wheels, "7.11.0.dev1"))
        cls.pypi.add("7.12.0")  # no files
        cls.pypi.add("not-a-version", tiny_wheel(cls.wheels, "9.9.9"))
        # the asdf data dir: plugin copied in like `asdf plugin add` does, plus a shims folder
        cls.data = os.path.join(cls.tmp, "asdf")
        shutil.copytree(PLUGIN, os.path.join(cls.data, "plugins", "lpc"), symlinks=True)
        cls.shims = os.path.join(cls.data, "shims")
        os.makedirs(cls.shims)
        for c in ("lpc", "logicpacks"):
            p = os.path.join(cls.shims, c)
            with open(p, "w") as f:
                f.write(SHIM)
            os.chmod(p, 0o755)
        cls.home = os.path.join(cls.tmp, "home")
        os.makedirs(cls.home)

    @classmethod
    def tearDownClass(cls):
        cls.pypi.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def env(self, **kw):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("ASDF_", "MISE_", "PYTHON", "VIRTUAL_ENV", "PIP_"))}
        e.update({"ASDF_DATA_DIR": self.data, "ASDF_LPC_PYPI_URL": self.pypi.url + "/pypi", "HOME": self.home,
                  "ASDF_LPC_PIP_ARGS": OFFLINE_PIP, "ASDF_LPC_USE_UV": "0", "LP_NO_UPDATE_CHECK": "1",
                  "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "NO_COLOR": "1",
                  "ASDF_LPC_PYTHON": sys.executable,
                  # any stray real network call fails fast instead of reaching out
                  "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
                  "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        e.update({k: v for k, v in kw.items() if v is not None})
        for k in [k for k, v in kw.items() if v is None]:
            e.pop(k, None)
        return e

    def plugin(self, script, env, cwd=None):
        return subprocess.run([os.path.join(self.data, "plugins", "lpc", "bin", script)], env=env, cwd=cwd or self.tmp,
                              capture_output=True, text=True, timeout=300)

    def install(self, version, **kw):
        """bin/download then bin/install, like `asdf install lpc <version>`."""
        ipath = os.path.join(self.data, "installs", "lpc", version)
        dl = os.path.join(self.data, "downloads", "lpc", version)
        os.makedirs(ipath, exist_ok=True)
        os.makedirs(dl, exist_ok=True)
        env = self.env(ASDF_INSTALL_TYPE="version", ASDF_INSTALL_VERSION=version, ASDF_INSTALL_PATH=ipath,
                       ASDF_DOWNLOAD_PATH=dl, **kw)
        r = self.plugin("download", env)
        if r.returncode == 0:
            r = self.plugin("install", env)
        return r, ipath, dl

    def shim(self, cmd, args, cwd, **kw):
        return subprocess.run([os.path.join(self.shims, cmd)] + args, env=self.env(**kw), cwd=cwd, capture_output=True,
                              text=True, timeout=120)

    # ---- scripts ----
    def test_scripts_are_executable_bash(self):
        # no exec-env: mise would export its variables into the whole environment (PYTHONNOUSERSITE leaking everywhere)
        self.assertFalse(os.path.exists(os.path.join(BIN, "exec-env")))
        for n in ("list-all", "latest-stable", "download", "install", "list-bin-paths", "help.overview",
                  "help.deps", "help.links"):
            p = os.path.join(BIN, n)
            self.assertTrue(os.access(p, os.X_OK), n)
            with open(p) as f:
                self.assertTrue(f.readline().startswith("#!/usr/bin/env bash"), n)
            r = subprocess.run([BASH, "-n", p], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, n + r.stderr)
        r = subprocess.run([BASH, "-n", os.path.join(LIB, "utils.bash")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(os.path.join(PLUGIN, "README.md")))
        r = self.plugin("list-bin-paths", self.env())
        self.assertEqual(r.stdout.strip(), "bin")

    # ---- list-all / latest-stable ----
    def test_list_all_from_fake_pypi(self):
        r = self.plugin("list-all", self.env())
        self.assertEqual(r.returncode, 0, r.stderr)
        # the fake releases live on major 7 (setUpClass), so lp's own version (1.x) always sorts first
        want = [self.version, "7.1.1rc1", "7.1.2", "7.1.4", "7.10.0", "7.11.0.dev1"]
        self.assertEqual(r.stdout.strip().split(" "), want)
        self.assertEqual(r.stdout.count("\n"), 1)  # asdf wants one space-separated line

    def test_latest_stable_skips_pre_and_dev(self):
        r = self.plugin("latest-stable", self.env())
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "7.10.0"), r.stderr)

    def test_latest_stable_query(self):
        """asdf calls bin/latest-stable <query> for `asdf latest lpc 1.1` / `asdf install lpc latest:1.1` (mise too)."""
        # the fakes are 7.x releases; lp's own version (1.x) is in the index too, so "7" and "latest" still mean 7.10.0
        for q, want in (("7.1", "7.1.4"), ("7.1.", "7.1.4"), ("7.10", "7.10.0"), ("7", "7.10.0"), ("latest", "7.10.0"),
                        ("", "7.10.0"), ("7.1.2", "7.1.2"), ("v7.1", "7.1.4")):
            r = subprocess.run([os.path.join(self.data, "plugins", "lpc", "bin", "latest-stable"), q], env=self.env(),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, want), "%r %s" % (q, r.stderr))
        for q in ("7.11", "8", "7.1.9"):  # 7.11 has only a dev release
            r = subprocess.run([os.path.join(self.data, "plugins", "lpc", "bin", "latest-stable"), q], env=self.env(),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stdout), (2, ""), q)
            self.assertIn("matches", r.stderr)
        self.assertFalse(lpc_asdf.in_series("1.10.0", "1.1"))
        self.assertTrue(lpc_asdf.in_series("1.1", "1.1"))

    def test_redact_and_missing_python(self):
        self.assertEqual(lpc_asdf.redact("pip --index-url https://qa:s3cr3t@mirror.example/simple x"),  # trufflehog:ignore (made-up credentials in a redaction case)
                         "pip --index-url https://***@mirror.example/simple x")
        self.assertEqual(lpc_asdf.redact("git+https://github.com/a/b@v1"), "git+https://github.com/a/b@v1")
        r, ipath, _ = self.install("7.1.8", ASDF_LPC_PYTHON=os.path.join(self.tmp, "no-such-python3"))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("not found", r.stderr)
        old = os.environ.get("ASDF_LPC_PYTHON")
        os.environ["ASDF_LPC_PYTHON"] = os.path.join(self.tmp, "no-such-python3")
        try:
            with self.assertRaises(lpc_asdf.Fail) as cm:
                lpc_asdf.find_python()
            self.assertIn("not found", str(cm.exception))
        finally:
            if old is None:
                os.environ.pop("ASDF_LPC_PYTHON", None)
            else:
                os.environ["ASDF_LPC_PYTHON"] = old

    def test_index_down_exit_3(self):
        r = self.plugin("list-all", self.env(ASDF_LPC_PYPI_URL="http://127.0.0.1:%d/pypi" % free_port()))
        self.assertEqual(r.returncode, 3)
        self.assertIn("cannot reach", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_version_order(self):
        vs = ["7.10.0", "1.2.0", "1.2.0rc1", "1.2.0.dev3", "1.2.0.post1", "1.2", "1.2.0a2", "1.2.0b1"]
        got = sorted(vs, key=lpc_asdf.parse_version)  # stable sort: 1.2.0 and 1.2 are equal and keep their order
        self.assertEqual(got, ["1.2.0.dev3", "1.2.0a2", "1.2.0b1", "1.2.0rc1", "1.2.0", "1.2", "1.2.0.post1", "7.10.0"])
        self.assertFalse(lpc_asdf.is_stable("1.2.0rc1") or lpc_asdf.is_stable("1.2.0.dev3"))
        self.assertTrue(lpc_asdf.is_stable("1.2.0.post1"))
        self.assertIsNone(lpc_asdf.parse_version("not-a-version"))
        self.assertTrue(lpc_asdf.same_version("1.1", "1.1.0"))

    # ---- download ----
    def test_download_checks_sha256(self):
        dl = os.path.join(self.tmp, "dl-good")
        env = self.env(ASDF_INSTALL_VERSION="7.1.2", ASDF_DOWNLOAD_PATH=dl, ASDF_INSTALL_PATH=os.path.join(self.tmp, "x"))
        r = self.plugin("download", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = os.path.join(dl, "logicpacks-7.1.2-py3-none-any.whl")
        with open(got, "rb") as a, open(os.path.join(self.wheels, os.path.basename(got)), "rb") as b:
            self.assertEqual(a.read(), b.read())
        dl = os.path.join(self.tmp, "dl-bad")
        r = self.plugin("download", self.env(ASDF_INSTALL_VERSION="7.1.4", ASDF_DOWNLOAD_PATH=dl))
        self.assertEqual(r.returncode, 2)
        self.assertIn("sha256 mismatch", r.stderr)
        self.assertEqual(os.listdir(dl), [])

    def test_download_unknown_and_pre_lpc_versions(self):
        for v, words in (("7.7.7", "is not on"), ("1.0.46", "has no lpc")):
            dl = os.path.join(self.tmp, "dl-" + v)
            r = self.plugin("download", self.env(ASDF_INSTALL_VERSION=v, ASDF_DOWNLOAD_PATH=dl))
            self.assertEqual(r.returncode, 2, v + r.stderr)
            self.assertIn(words, r.stderr)

    # ---- install + shim ----
    def test_install_real_wheel_and_run_lpc_through_shim(self):
        r, ipath, dl = self.install(self.version)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("/files/" + os.path.basename(self.real), self.pypi.hits)
        self.assertTrue(os.path.isfile(os.path.join(ipath, "venv", "pyvenv.cfg")))  # its own venv
        for c in ("lpc", "logicpacks"):
            w = os.path.join(ipath, "bin", c)
            self.assertTrue(os.path.isfile(w) and not os.path.islink(w) and os.access(w, os.X_OK), c)
            with open(w) as f:
                self.assertIn(" -I ", f.read(), c)
        proj = os.path.join(self.tmp, "proj", "deep")
        os.makedirs(proj)
        with open(os.path.join(self.tmp, "proj", ".tool-versions"), "w") as f:
            f.write("python 3.12.0\nlpc %s\n" % self.version)
        r = self.shim("lpc", ["--version"], proj)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("lpc %s " % self.version), r.stdout)
        r = self.shim("lpc", ["version", "--json"], proj)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["version"], self.version)
        # lpc runs from the venv, not from this checkout, with no exec-env: the wrapper itself keeps Python settings out
        r = self.shim("lpc", ["--version"], proj, PYTHONPATH=self.shadow(), PYTHONHOME=os.path.join(self.tmp, "no-home"))
        self.assertTrue(r.stdout.startswith("lpc %s " % self.version), r.stdout + r.stderr)
        # asdf / mise owns this install: lp's update advice says so instead of pipx / pip
        vpy = os.path.join(ipath, "venv", "bin", "python")
        r = subprocess.run([vpy, "-I", "-c", "from lp import selfupdate as s; print(s.upgrade_hint())"],
                           env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("asdf install lpc latest", r.stdout)
        self.assertNotIn("pipx", r.stdout)
        r = self.shim("logicpacks", ["--version"], proj)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(self.version, r.stdout + r.stderr)
        # no version chosen: the shim says so
        r = self.shim("lpc", ["--version"], self.home)
        self.assertEqual(r.returncode, 126)

    def shadow(self):
        """A PYTHONPATH folder with a fake lp package: exec-env must keep it out of lpc's venv."""
        d = os.path.join(self.tmp, "shadow")
        os.makedirs(os.path.join(d, "lp", "lpc"), exist_ok=True)
        with open(os.path.join(d, "lp", "__init__.py"), "w") as f:
            f.write('__version__ = "6.6.6"\n')
        with open(os.path.join(d, "lp", "lpc", "__init__.py"), "w") as f:
            f.write("")
        with open(os.path.join(d, "lp", "lpc", "main.py"), "w") as f:
            f.write("def entry():\n    print('lpc 6.6.6 shadowed')\n")
        return d

    def test_local_wheel_env(self):
        r, ipath, _ = self.install("7.1.2", ASDF_LPC_WHEEL=tiny_wheel(os.path.join(self.tmp), "7.1.2"),
                                   ASDF_LPC_PYPI_URL="http://127.0.0.1:%d/pypi" % free_port())  # index never asked
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.shim("lpc", [], self.tmp, ASDF_LPC_VERSION="7.1.2")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "tiny lpc 7.1.2"), r.stderr)
        r, _, _ = self.install("7.10.0", ASDF_LPC_WHEEL=os.path.join(self.tmp, "logicpacks-7.1.2-py3-none-any.whl"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("but version 7.10.0 was asked for", r.stderr)

    def test_wheel_without_lpc_leaves_no_half_install(self):
        d = os.path.join(self.tmp, "nolpc")
        os.makedirs(d)
        r, ipath, _ = self.install("7.1.9", ASDF_LPC_WHEEL=tiny_wheel(d, "7.1.9", with_lpc=False))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("has no lpc command", r.stderr)
        self.assertEqual(os.listdir(ipath), [])

    def test_dependencies_from_find_links(self):
        """ASDF_LPC_WHEEL plus a --find-links folder resolves the real dependency list offline (no --no-deps)."""
        d = os.path.join(self.tmp, "deps")
        links = os.path.join(d, "links")
        os.makedirs(links)
        wheel = tiny_wheel(d, "7.1.6")  # Requires-Dist: cryptography>=41
        make_wheel(links, "41.0.0", {"cryptography/__init__.py": b"__version__ = '41.0.0'\n"}, {}, name="cryptography",
                   requires=())
        # no local wheels for the deps: fails cleanly, nothing left, and a login in an index URL is not printed
        r, ipath, _ = self.install("7.1.6", ASDF_LPC_WHEEL=wheel,
                                   ASDF_LPC_PIP_ARGS="--no-index --index-url https://qa:s3cr3t@127.0.0.1:9/simple")  # trufflehog:ignore (made-up credentials in a redaction case)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pip install failed", r.stderr)
        self.assertNotIn("s3cr3t", r.stdout + r.stderr)
        self.assertIn("https://***@127.0.0.1:9/simple", r.stderr)
        self.assertEqual(os.listdir(ipath), [])
        r, ipath, _ = self.install("7.1.6", ASDF_LPC_WHEEL=wheel, ASDF_LPC_PIP_ARGS="--no-index --find-links " + links)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run([os.path.join(ipath, "venv", "bin", "python"), "-I", "-c",
                            "import importlib.metadata as m, cryptography; print(m.version('cryptography'))"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "41.0.0"), r.stderr)
        r = self.shim("lpc", [], self.tmp, ASDF_LPC_VERSION="7.1.6")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "tiny lpc 7.1.6"), r.stderr)

    @unittest.skipUnless(shutil.which("uv"), "uv not on PATH")
    def test_install_with_uv(self):
        r, ipath, _ = self.install("7.10.0", ASDF_LPC_USE_UV="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.shim("lpc", [], self.tmp, ASDF_LPC_VERSION="7.10.0")
        self.assertEqual(r.stdout.strip(), "tiny lpc 7.10.0", r.stderr)

    # ---- a real asdf / mise, when installed ----
    @unittest.skipUnless(shutil.which("mise"), "mise not on PATH")
    def test_real_mise(self):
        mdata = os.path.join(self.tmp, "mise")
        env = self.env(MISE_DATA_DIR=mdata, MISE_CONFIG_DIR=os.path.join(mdata, "cfg"), MISE_CACHE_DIR=os.path.join(mdata, "cache"),
                       MISE_YES="1", ASDF_LPC_WHEEL=self.real)
        r = subprocess.run(["mise", "plugins", "link", "lpc", PLUGIN], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["mise", "install", "lpc@" + self.version], env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["mise", "exec", "lpc@" + self.version, "--", "lpc", "--version"], env=env, cwd=self.tmp,
                           capture_output=True, text=True, timeout=120)
        self.assertTrue(r.stdout.startswith("lpc %s " % self.version), r.stdout + r.stderr)

    @unittest.skipUnless(shutil.which("asdf"), "asdf not on PATH")
    def test_real_asdf(self):
        adata = os.path.join(self.tmp, "real-asdf")
        shutil.copytree(PLUGIN, os.path.join(adata, "plugins", "lpc"))
        env = self.env(ASDF_DATA_DIR=adata, ASDF_LPC_WHEEL=self.real)
        r = subprocess.run(["asdf", "install", "lpc", self.version], env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.tmp, ".tool-versions"), "w") as f:
            f.write("lpc %s\n" % self.version)
        try:
            subprocess.run(["asdf", "reshim", "lpc"], env=env, capture_output=True, timeout=60)
            r = subprocess.run([os.path.join(adata, "shims", "lpc"), "--version"], env=env, cwd=self.tmp,
                               capture_output=True, text=True, timeout=120)
            self.assertTrue(r.stdout.startswith("lpc %s " % self.version), r.stdout + r.stderr)
        finally:
            os.remove(os.path.join(self.tmp, ".tool-versions"))


if __name__ == "__main__":
    unittest.main()
