"""The lpc Dev Container Feature (install/distros/devcontainer/src/lpc).

- FeatureJsonTest: devcontainer-feature.json has the fields the Dev Container Features spec asks for, the options lpc
  documents (version, withNative, nativeVersion, installer), and install.sh + README agree with it.
- InstallScriptTest: install.sh is POSIX sh (sh -n, dash -n, shellcheck when present), refuses bad option values with
  exit 2 before it touches anything, and refuses to run as a normal user without LPC_FEATURE_PREFIX.
- PrefixInstallTest (Linux, or LPC_DEVC_LOCAL=1): runs the real install.sh into a temp prefix with a wheel built from
  this tree (pip venv, plus pipx/uv when they are on PATH), then test/lpc/test.sh, `lpc --version`, `lpc doctor --json`;
  withNative with a local sha256 manifest of fake binaries (and a tampered one that must fail).
- ContainerTest (LPC_DEVC_DOCKER=1 and docker): builds debian:stable, ubuntu:24.04 (+ the CUPS lpc), ubuntu:22.04 and
  alpine:latest images with the feature (auto/pipx, uv, pip, withNative) as root, then runs test/lpc/test.sh as a
  normal user with --network none. Names: lpc-devc-<run>-*; removes only what it made. Load gate for the build host.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEVC = os.path.join(ROOT, "install", "distros", "devcontainer")
FEAT = os.path.join(DEVC, "src", "lpc")
FEAT_JSON = os.path.join(FEAT, "devcontainer-feature.json")
INSTALL = os.path.join(FEAT, "install.sh")
README = os.path.join(FEAT, "README.md")
TEST_SH = os.path.join(DEVC, "test", "lpc", "test.sh")

# top-level properties of devcontainer-feature.json (containers.dev/implementors/features, schema devContainerFeature)
SPEC_KEYS = {"id", "version", "name", "description", "documentationURL", "licenseURL", "keywords", "options",
             "containerEnv", "privileged", "init", "capAdd", "securityOpt", "entrypoint", "customizations",
             "dependsOn", "installsAfter", "legacyIds", "deprecated", "mounts", "onCreateCommand",
             "updateContentCommand", "postCreateCommand", "postStartCommand", "postAttachCommand"}
OPTION_KEYS = {"type", "default", "description", "proposals", "enum"}


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def lp_version():
    return re.search(r'__version__\s*=\s*"([^"]+)"', _read(os.path.join(ROOT, "lp", "__init__.py"))).group(1)


def bin_version():
    return re.search(r'BIN_VERSION\s*=\s*"([^"]+)"', _read(os.path.join(ROOT, "lp", "lpc", "binaries.py"))).group(1)


def build_wheel(out):
    """A fresh logicpacks wheel of this tree (LP_DISTRO_WHEEL wins): python -m build, else uv build, else pip wheel.
    Returns its path, or None when no builder works here."""
    given = os.environ.get("LP_DISTRO_WHEEL")
    if given:
        return given
    os.makedirs(out, exist_ok=True)
    want = os.path.join(out, "logicpacks-%s-py3-none-any.whl" % lp_version())
    tries = []
    if subprocess.run([sys.executable, "-c", "import build"], capture_output=True).returncode == 0:
        tries.append([sys.executable, "-m", "build", "--wheel", "--outdir", out, ROOT])
    if shutil.which("uv"):
        tries.append([shutil.which("uv"), "build", "--wheel", "-q", "-o", out, ROOT])
    if subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True).returncode == 0:
        tries.append([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", out, ROOT])
    for cmd in tries:
        subprocess.run(cmd, capture_output=True, timeout=600)
        if os.path.isfile(want):
            return want
    return None


def fake_native(folder, tamper=False):
    """A binaries manifest (lpc-manifest format) with fake lpws/m70 for linux/darwin x64/arm64, version BIN_VERSION."""
    os.makedirs(folder, exist_ok=True)
    files = {}
    for name in ("lpws", "m70"):
        body = ("#!/bin/sh\necho %s-fake\n" % name).encode()
        p = os.path.join(folder, name + "-fake")
        with open(p, "wb") as f:
            f.write(body)
        sha = hashlib.sha256(body + (b"x" if tamper and name == "lpws" else b"")).hexdigest()
        for o in ("linux", "darwin"):
            for a in ("x64", "arm64"):
                files["%s-%s-%s" % (name, o, a)] = {"url": name + "-fake", "sha256": sha, "size": len(body)}
    m = os.path.join(folder, "manifest.json")
    with open(m, "w") as f:
        json.dump({"schema": 1, "version": bin_version(), "files": files}, f)
    return m


def doctor_rows(stdout):
    d = json.loads(stdout.strip().splitlines()[-1])
    return d, {(c["group"], c["name"]): c for c in d["checks"]}


class FeatureJsonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.j = json.loads(_read(FEAT_JSON))
        cls.sh = _read(INSTALL)
        cls.readme = _read(README)

    def test_required_fields(self):
        j = self.j
        self.assertEqual(j["id"], "lpc")
        self.assertEqual(os.path.basename(FEAT), j["id"], "the folder name must be the feature id")
        self.assertRegex(j["version"], r"^\d+\.\d+\.\d+$")
        for k in ("name", "description", "documentationURL", "licenseURL"):
            self.assertIsInstance(j.get(k), str, k)
            self.assertTrue(j[k].strip(), k)
        self.assertTrue(j["documentationURL"].startswith("https://"))
        self.assertTrue(j["documentationURL"].endswith("/install/distros/devcontainer/src/lpc"))
        self.assertLessEqual(set(j) - SPEC_KEYS, set(), "unknown top-level keys")
        self.assertIn("lpc", j["keywords"])

    def test_options(self):
        o = self.j["options"]
        self.assertEqual(set(o), {"version", "withNative", "nativeVersion", "installer"})
        self.assertEqual(o["version"]["type"], "string")
        self.assertEqual(o["version"]["default"], "latest")
        self.assertIn("latest", o["version"]["proposals"])
        self.assertEqual(o["withNative"]["type"], "boolean")
        self.assertIs(o["withNative"]["default"], False)
        self.assertIn("lpc update --version", o["withNative"]["description"])
        self.assertEqual(o["nativeVersion"]["default"], "pinned")
        self.assertEqual(o["installer"]["enum"], ["auto", "uv", "pipx", "pip"])
        self.assertEqual(o["installer"]["default"], "auto")
        for name, opt in o.items():
            self.assertRegex(name, r"^[A-Za-z0-9_]+$", "option ids become env var names")
            self.assertLessEqual(set(opt) - OPTION_KEYS, set(), name)
            self.assertIn(opt["type"], ("string", "boolean"), name)
            self.assertTrue(opt["description"].strip(), name)
            self.assertIsInstance(opt["default"], bool if opt["type"] == "boolean" else str, name)
            if "enum" in opt:
                self.assertIn(opt["default"], opt["enum"], name)
                self.assertNotIn("proposals", opt, name)

    def test_install_sh_reads_every_option(self):
        for name in self.j["options"]:
            self.assertIn("${%s:-" % name.upper(), self.sh, "install.sh must read option %s as $%s" % (name, name.upper()))

    def test_container_env(self):
        self.assertEqual(self.j["containerEnv"], {"LP_NO_AUTO_DEPS": "1"})
        for v in self.j["containerEnv"].values():
            self.assertIsInstance(v, str)

    def test_readme_documents_options(self):
        for name, opt in self.j["options"].items():
            row = [ln for ln in self.readme.splitlines() if ln.startswith("| %s |" % name)]
            self.assertEqual(len(row), 1, "README options table needs a row for %s" % name)
            self.assertTrue(row[0].rstrip().endswith("| %s |" % str(opt["default"]).lower()), row[0])
        for s in ("lpc --version", "lpc doctor --json", "LPC_FEATURE_WHEELS", "LPC_FEATURE_OFFLINE", "exit"):
            self.assertIn(s, self.readme)
        self.assertEqual(banned_words.found(self.readme), [])   # private domains, hosts (private list)

    def test_no_secrets_or_pipe_to_shell(self):
        for text in (self.sh, _read(TEST_SH)):
            self.assertNotRegex(text, r"curl[^\n|]*\|\s*(ba)?sh")
            self.assertNotRegex(text, r"(?i)(api[_-]?key|token|password)\s*=")


class InstallScriptTest(unittest.TestCase):
    def test_posix_shell(self):
        sh = _read(INSTALL)
        self.assertTrue(sh.startswith("#!/bin/sh\n"))
        self.assertIn("\nset -eu\n", sh)
        for bashism in ("[[", "function ", "$'", "<<<", "declare ", "pipefail"):
            self.assertNotIn(bashism, sh, bashism)
        self.assertNotIn("[[", _read(TEST_SH))
        for p in (INSTALL, TEST_SH):
            self.assertTrue(os.access(p, os.X_OK), "%s must be executable" % p)
            self.assertEqual(subprocess.run(["sh", "-n", p]).returncode, 0, p)
            if shutil.which("dash"):
                self.assertEqual(subprocess.run(["dash", "-n", p]).returncode, 0, p)

    @unittest.skipUnless(shutil.which("shellcheck"), "no shellcheck")
    def test_shellcheck(self):
        r = subprocess.run(["shellcheck", "-s", "sh", "-S", "warning", INSTALL, TEST_SH], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def _run(self, **env):
        tmp = tempfile.mkdtemp(prefix="lpc-devc-opt-")
        self.addCleanup(shutil.rmtree, tmp, True)
        e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "LPC_FEATURE_PREFIX": os.path.join(tmp, "p"),
             "LPC_FEATURE_NO_PKG": "1"}
        e.update(env)
        e = {k: v for k, v in e.items() if v is not None}
        r = subprocess.run(["sh", INSTALL], env=e, capture_output=True, text=True, timeout=60)
        return r, tmp

    def test_bad_options_exit_2_and_touch_nothing(self):
        cases = [dict(VERSION="1.0;rm -rf /"), dict(VERSION="$(id)"), dict(WITHNATIVE="maybe"),
                 dict(INSTALLER="brew"), dict(NATIVEVERSION="x y"), dict(LPC_FEATURE_PREFIX="relative/path"),
                 dict(LPC_FEATURE_OFFLINE="1"), dict(LPC_FEATURE_WHEELS="/nonexistent/wheels")]
        for env in cases:
            with self.subTest(env=env):
                r, tmp = self._run(**env)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("lpc feature: error:", r.stderr)
                self.assertFalse(os.path.exists(os.path.join(tmp, "p")), "nothing may be created on a bad option")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "running as root")
    def test_needs_root_without_prefix(self):
        r, _tmp = self._run(LPC_FEATURE_PREFIX=None)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("run as root", r.stderr)

    @unittest.skipIf(os.name == "nt", "the feature's install.sh runs in Linux containers; a Windows temp path is no POSIX prefix")
    def test_uv_missing_is_plain_error(self):
        empty = tempfile.mkdtemp(prefix="lpc-devc-path-")
        self.addCleanup(shutil.rmtree, empty, True)
        for t in ("sh", "id", "mktemp", "rm", "mkdir", "cat"):
            w = shutil.which(t)
            if w:
                os.symlink(w, os.path.join(empty, t))
        r, _tmp = self._run(INSTALLER="uv", PATH=empty)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("uv is not on PATH", r.stderr)


def _local_ok():
    return sys.platform.startswith("linux") or os.environ.get("LPC_DEVC_LOCAL") == "1"


@unittest.skipUnless(_local_ok(), "real installs run on Linux (x86 box, build host) or with LPC_DEVC_LOCAL=1")
class PrefixInstallTest(unittest.TestCase):
    """The real install.sh, as a normal user, into a temp prefix; lpc from a wheel of this tree."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-devc-local-")
        cls.wheel = build_wheel(os.path.join(cls.tmp, "wheel"))
        if not cls.wheel:
            shutil.rmtree(cls.tmp, True)
            raise unittest.SkipTest("no wheel builder (build, uv or pip) on this python")
        cls.wheels = os.path.dirname(os.path.abspath(cls.wheel))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _env(self, prefix, home, **extra):
        e = {"PATH": "%s/bin:%s" % (prefix, os.environ.get("PATH", "/usr/bin:/bin")), "HOME": home,
             "LPC_FEATURE_PREFIX": prefix, "LPC_FEATURE_WHEELS": self.wheels, "LP_NO_AUTO_DEPS": "1",
             "LP_NO_UPDATE_CHECK": "1", "VERSION": lp_version(), "LPC_FEATURE_NO_PKG": "1"}
        for k in ("TMPDIR", "UV_PYTHON", "PIP_INDEX_URL"):
            if os.environ.get(k):
                e[k] = os.environ[k]
        e.update(extra)
        return e

    def _install(self, name, **extra):
        prefix = os.path.join(self.tmp, name, "prefix")
        home = os.path.join(self.tmp, name, "home")
        os.makedirs(home)
        env = self._env(prefix, home, **extra)
        r = subprocess.run(["sh", INSTALL], env=env, capture_output=True, text=True, timeout=900)
        return r, prefix, home, env

    def _check(self, prefix, home, env, native=False):
        tenv = dict(env, EXPECT_VERSION=lp_version(), EXPECT_NATIVE="1" if native else "0")
        t = subprocess.run(["sh", TEST_SH], env=tenv, capture_output=True, text=True, timeout=300)
        self.assertEqual(t.returncode, 0, t.stdout + t.stderr)
        self.assertIn("0 checks failed", t.stdout)
        v = subprocess.run([os.path.join(prefix, "bin", "lpc"), "--version"], env=env, capture_output=True, text=True)
        self.assertEqual(v.returncode, 0, v.stderr)
        self.assertTrue(v.stdout.startswith("lpc %s (binaries " % lp_version()), v.stdout)
        d = subprocess.run([os.path.join(prefix, "bin", "lpc"), "doctor", "--json"], env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(d.returncode, 0, d.stderr)
        res, rows = doctor_rows(d.stdout)
        self.assertIs(res["ok"], True)
        self.assertIn(("logicpacks", "api"), rows)
        self.assertIn(("binaries", "lpws"), rows)
        return rows

    def test_pip_venv(self):
        r, prefix, home, env = self._install("pip", INSTALLER="pip")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lpc %s" % lp_version(), r.stderr)
        self.assertTrue(os.path.islink(os.path.join(prefix, "bin", "lpc")))
        self.assertFalse(os.path.exists(os.path.join(home, ".logicpacks")), "the install check must not write HOME")
        rows = self._check(prefix, home, env)
        self.assertFalse(rows[("binaries", "lpws")]["ok"], "no withNative: lpws comes on first use")

    @unittest.skipUnless(shutil.which("pipx"), "no pipx")
    def test_pipx(self):
        r, prefix, home, env = self._install("pipx", INSTALLER="pipx")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(prefix, "lib", "logicpacks", "pipx", "venvs", "logicpacks")))
        self._check(prefix, home, env)

    @unittest.skipUnless(shutil.which("uv"), "no uv")
    def test_uv(self):
        r, prefix, home, env = self._install("uv", INSTALLER="auto")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("with uv", r.stderr)
        self._check(prefix, home, env)

    def test_with_native_pinned(self):
        man = fake_native(os.path.join(self.tmp, "native-ok"))
        remote = os.path.join(self.tmp, "native", "remote-home")
        os.makedirs(remote)
        r, prefix, home, env = self._install("native", INSTALLER="pip", WITHNATIVE="true", LPC_MANIFEST_URL=man,
                                             _REMOTE_USER_HOME=remote, _REMOTE_USER="devc")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("getting the native binaries %s" % bin_version(), r.stderr)
        baked = os.path.join(prefix, "lib", "logicpacks", "native", "bin", bin_version())
        for n in ("lpws", "m70"):
            self.assertTrue(os.access(os.path.join(baked, n), os.X_OK), n)
        for h in (home, remote):
            cur = json.loads(_read(os.path.join(h, ".logicpacks", "bin", "current.json")))
            self.assertEqual(cur["version"], bin_version())
            self.assertTrue(all(e["path"].startswith(baked) for e in cur["files"].values()), cur)
            self.assertEqual(os.stat(os.path.join(h, ".logicpacks")).st_mode & 0o777, 0o700)
        # the remote user's lpc sees the baked binaries, verified by hash, with no manifest and no network
        renv = dict(env, HOME=remote)
        renv.pop("LPC_MANIFEST_URL", None)
        rows = self._check(prefix, remote, renv, native=True)
        self.assertTrue(rows[("binaries", "lpws")]["ok"])
        self.assertTrue(rows[("binaries", "m70")]["ok"])
        self.assertEqual(rows[("binaries", "version")]["detail"], bin_version())
        # a second run keeps the user's own current.json
        r2 = subprocess.run(["sh", INSTALL], env=dict(env, WITHNATIVE="true", LPC_MANIFEST_URL=man,
                                                      _REMOTE_USER_HOME=remote), capture_output=True, text=True,
                            timeout=900)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("kept", r2.stderr)

    def test_with_native_tampered_fails(self):
        man = fake_native(os.path.join(self.tmp, "native-bad"), tamper=True)
        r, prefix, home, _env = self._install("tampered", INSTALLER="pip", WITHNATIVE="true", LPC_MANIFEST_URL=man)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("sha256", r.stderr)
        self.assertIn("lpc update --version %s failed" % bin_version(), r.stderr)
        self.assertFalse(os.path.exists(os.path.join(prefix, "lib", "logicpacks", "native", "bin", bin_version(), "lpws")))
        self.assertFalse(os.path.exists(os.path.join(home, ".logicpacks", "bin", "current.json")))


# ---------------- containers (build host / any docker host, opt-in) ----------------

CASES = [
    # name, base image, installer, extra Dockerfile lines before the feature, withNative
    ("debian-auto", "debian:stable", "auto", [], False),
    ("ubuntu24-auto-cups", "ubuntu:24.04", "auto",
     ["RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends cups-bsd"
      " >/dev/null && rm -rf /var/lib/apt/lists/* && test -x /usr/sbin/lpc"], False),
    ("ubuntu22-pip", "ubuntu:22.04", "pip", [], False),
    ("alpine-auto-native", "alpine:latest", "auto", [], True),
    ("debian-uv", "debian:stable", "uv", ["COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv"], False),
]


def _docker_ok():
    if os.environ.get("LPC_DEVC_DOCKER") != "1" or not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


def _load1():
    try:
        with open("/proc/loadavg") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return 0.0


def _load_gate(limit=30.0, max_wait=1800):
    t0 = time.time()
    while _load1() >= limit:
        if time.time() - t0 > max_wait:
            raise AssertionError("load stayed >= %s for %d s" % (limit, max_wait))
        time.sleep(20)


@unittest.skipUnless(_docker_ok(), "container runs need LPC_DEVC_DOCKER=1 and a working docker (build host)")
class ContainerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_id = "%s-%d" % (time.strftime("%Y%m%d%H%M%S"), os.getpid())
        cls.prefix = "lpc-devc-%s" % cls.run_id
        cls.tmp = tempfile.mkdtemp(prefix="lpc-devc-ctx-")
        cls.images = []
        cls.cgroup = []
        cls.bases_before = cls._image_names()
        if subprocess.run(["systemctl", "is-active", "-q", "lpd-internal.slice"], capture_output=True).returncode == 0:
            cls.cgroup = ["--cgroup-parent=lpd-internal.slice"]
        wdir = os.path.join(cls.tmp, "ctx", "wheels")
        w = build_wheel(wdir) or cls._docker_wheel(wdir)
        if os.path.dirname(os.path.abspath(w)) != wdir:
            os.makedirs(wdir, exist_ok=True)
            shutil.copy(w, wdir)
        shutil.copytree(FEAT, os.path.join(cls.tmp, "ctx", "feature"))
        shutil.copy(TEST_SH, os.path.join(cls.tmp, "ctx", "test.sh"))
        fake_native(os.path.join(cls.tmp, "ctx", "native"))

    @classmethod
    def _docker_wheel(cls, out):
        """No wheel builder on the host python: build it in a python:3.12-slim container from a copy of the tree."""
        src = os.path.join(cls.tmp, "src")
        shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", "build", "dist", "*.egg-info", "__pycache__",
                                                                 "node_modules", "target"))
        os.makedirs(out, exist_ok=True)
        _load_gate()
        r = subprocess.run(["docker", "run", "--rm", "--name", cls.prefix + "-wheel"] + cls.cgroup +
                           ["-v", src + ":/src", "-v", out + ":/out", "python:3.12-slim", "sh", "-c",
                            "pip wheel -q --no-deps /src -w /out && chown -R %d:%d /out" % (os.getuid(), os.getgid())],
                           capture_output=True, text=True, timeout=900)
        w = os.path.join(out, "logicpacks-%s-py3-none-any.whl" % lp_version())
        if r.returncode != 0 or not os.path.isfile(w):
            raise AssertionError("wheel build failed: %s" % r.stderr[-2000:])
        return w

    @staticmethod
    def _image_names():
        r = subprocess.run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"], capture_output=True, text=True)
        return set(r.stdout.split())

    @classmethod
    def tearDownClass(cls):
        for img in cls.images:
            if img.startswith(cls.prefix):
                subprocess.run(["docker", "rmi", "-f", img], capture_output=True)
        # base images this run pulled (never -f: an image someone started using meanwhile stays)
        bases = {c[1] for c in CASES} | {"ghcr.io/astral-sh/uv:latest", "python:3.12-slim"}
        for b in sorted(bases - cls.bases_before):
            subprocess.run(["docker", "rmi", b], capture_output=True)
        shutil.rmtree(cls.tmp, True)

    def _dockerfile(self, base, installer, pre, native):
        env = ["VERSION=%s" % lp_version(), "INSTALLER=%s" % installer, "WITHNATIVE=%s" % str(native).lower(),
               "NATIVEVERSION=pinned", "LPC_FEATURE_WHEELS=/opt/wheels", "_REMOTE_USER=devc", "_REMOTE_USER_HOME=/home/devc"]
        if native:
            env.append("LPC_MANIFEST_URL=/opt/native/manifest.json")
        adduser = ("adduser -D -s /bin/sh devc" if base.startswith("alpine") else "useradd -m -s /bin/sh devc")
        return "\n".join(["FROM %s" % base] + pre + [
            "RUN %s" % adduser,
            "COPY wheels /opt/wheels",
            "COPY native /opt/native",
            "COPY feature /tmp/lpc-feature",
            "COPY test.sh /opt/lpc-feature-test.sh",
            "RUN cd /tmp/lpc-feature && chmod +x install.sh && env %s ./install.sh && rm -rf /tmp/lpc-feature" % " ".join(env),
            'ENV LP_NO_AUTO_DEPS="1"',   # the feature's containerEnv
            ""])

    def test_images(self):
        results = {}
        for name, base, installer, pre, native in CASES:
            with self.subTest(case=name):
                t0 = time.time()
                img = "%s-%s:test" % (self.prefix, name)
                with open(os.path.join(self.tmp, "ctx", "Dockerfile"), "w") as f:
                    f.write(self._dockerfile(base, installer, pre, native))
                _load_gate()
                self.images.append(img)
                b = subprocess.run(["nice", "-n", "19", "docker", "build", "-q", "-t", img] + self.cgroup +
                                   [os.path.join(self.tmp, "ctx")], capture_output=True, text=True, timeout=1800)
                self.assertEqual(b.returncode, 0, "%s build failed:\n%s" % (name, b.stderr[-4000:]))
                run = ["docker", "run", "--rm", "--network", "none"] + self.cgroup
                t = subprocess.run(run + ["--name", "%s-%s-t" % (self.prefix, name), "--user", "devc", "-w", "/home/devc",
                                          "-e", "HOME=/home/devc", "-e", "EXPECT_VERSION=" + lp_version(),
                                          "-e", "EXPECT_OFFLINE=1", "-e", "EXPECT_NATIVE=%d" % native,
                                          img, "sh", "/opt/lpc-feature-test.sh"],
                                   capture_output=True, text=True, timeout=300)
                self.assertEqual(t.returncode, 0, "%s test.sh:\n%s%s" % (name, t.stdout, t.stderr[-2000:]))
                d = subprocess.run(run + ["--name", "%s-%s-d" % (self.prefix, name), "--user", "devc", "-e",
                                          "HOME=/home/devc", img, "lpc", "doctor", "--json"],
                                   capture_output=True, text=True, timeout=300)
                self.assertEqual(d.returncode, 0, d.stderr)
                res, rows = doctor_rows(d.stdout)
                self.assertFalse(rows[("logicpacks", "api")]["ok"])
                self.assertIn("not answering", rows[("logicpacks", "api")]["detail"])
                self.assertEqual(rows[("binaries", "lpws")]["ok"], native)
                # root gets the same lpc, and the first lpc on PATH is ours even with the CUPS lpc installed
                v = subprocess.run(run + ["--name", "%s-%s-v" % (self.prefix, name), img, "sh", "-c",
                                          "command -v lpc; lpc --version"], capture_output=True, text=True, timeout=120)
                self.assertEqual(v.returncode, 0, v.stderr)
                self.assertEqual(v.stdout.splitlines()[0], "/usr/local/bin/lpc")
                self.assertTrue(v.stdout.splitlines()[1].startswith("lpc %s " % lp_version()), v.stdout)
                results[name] = round(time.time() - t0, 1)
                subprocess.run(["docker", "rmi", "-f", img], capture_output=True)
        sys.stderr.write("\ndevcontainer cases passed (secs): %s\n" % json.dumps(results))


if __name__ == "__main__":
    unittest.main()
