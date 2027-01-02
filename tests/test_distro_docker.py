"""install/distros/docker: the lpc image recipe (Dockerfile + build.sh) for headless agents and CI.

Always: lint the Dockerfile (pinned base digest ARG used by every FROM, multi-stage, non-root USER in the final stage,
LP_NO_BROWSER=1, LPC_BIN_BAKED (a soft fallback, never the LPC_BIN_DIR hard pin), the healthcheck script, no secrets, no curl|sh, no ADD from URLs), check the pinned binaries
version against lp/lpc/binaries.py, and check build.sh (never pushes, stages only tracked/unignored files, refuses bad
input). When docker answers (and not on macOS, where the Mac must stay free; LPC_DOCKER_E2E=0 skips, =1 forces): build
the image with build.sh, run `lpc --version`, `lpc doctor --json` and `lpc spaces ls --json` in a temp named volume
(plus `lpc spaces new` to show the volume keeps data), the healthcheck, and a part that is not baked in being fetched
from a mounted file manifest with --network none; also a --no-binaries image (doctor, first-use fetch of lpws). Then
remove the images and the volume. BakedFallback checks LPC_BIN_BAKED in binaries.py without docker.
LPC_DOCKER_LOAD_MAX=<n> waits (up to 30 min) for the 1-min load to drop under n before building (the build host load gate)."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, "install", "distros", "docker")
DOCKERFILE = os.path.join(HERE, "Dockerfile")
BUILD = os.path.join(HERE, "build.sh")


def read(p):
    with open(p) as f:
        return f.read()


def logical_lines(text):
    """Dockerfile instructions with `\\` continuations joined and comments dropped: [(INSTR, args)]."""
    out, cur = [], ""
    for line in text.splitlines():
        s = line.strip()
        if not cur and (not s or s.startswith("#")):
            continue
        if cur and s.startswith("#"):
            continue
        if s.endswith("\\"):
            cur += s[:-1] + " "
            continue
        cur += s
        instr, _, args = cur.partition(" ")
        out.append((instr.upper(), args.strip()))
        cur = ""
    return out


def stages(lines):
    """[(name, [(INSTR, args), ...])] split at FROM; stage 0 is the pre-FROM ARG block."""
    res = [("<global>", [])]
    for ins, args in lines:
        if ins == "FROM":
            m = re.search(r"\bAS\s+(\S+)", args, re.I)
            res.append((m.group(1) if m else "stage%d" % len(res), [(ins, args)]))
        else:
            res[-1][1].append((ins, args))
    return res


def lp_version():
    return re.search(r'__version__\s*=\s*"([^"]+)"', read(os.path.join(ROOT, "lp", "__init__.py"))).group(1)


def bin_version():
    return re.search(r'^BIN_VERSION\s*=\s*"([^"]+)"', read(os.path.join(ROOT, "lp", "lpc", "binaries.py")), re.M).group(1)


SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE)", re.I)
SECRET_VALUE = re.compile(r"(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_|AKIA[0-9A-Z]{16}|xox[bp]-|-----BEGIN [A-Z ]*PRIVATE KEY)")


class DockerfileLint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = read(DOCKERFILE)
        cls.lines = logical_lines(cls.text)
        cls.stages = stages(cls.lines)

    def test_base_pinned_by_digest_var(self):
        glob = dict(a.split("=", 1) for i, a in self.stages[0][1] if i == "ARG" and "=" in a)
        self.assertIn("PYTHON_DIGEST", glob)
        self.assertRegex(glob["PYTHON_DIGEST"], r"^sha256:[0-9a-f]{64}$")
        self.assertRegex(glob.get("PYTHON_IMAGE", ""), r"^python:3\.\d+-slim")
        froms = [a for i, a in self.lines if i == "FROM"]
        self.assertGreaterEqual(len(froms), 3, "multi-stage: wheel, app, runtime")
        for a in froms:
            self.assertTrue(a.startswith("${PYTHON_IMAGE}@${PYTHON_DIGEST}"), "FROM must use the pinned digest: %s" % a)
        self.assertNotRegex(self.text, r"(?m)^FROM\s+\S+:latest")

    def test_final_stage_non_root_and_headless(self):
        name, body = self.stages[-1]
        self.assertEqual(name, "runtime")
        users = [a for i, a in body if i == "USER"]
        self.assertTrue(users, "the final stage sets USER")
        user = users[-1].split(":")[0]
        self.assertNotIn(user, ("0", "root"))
        last_user = max(n for n, (i, _) in enumerate(body) if i == "USER")
        self.assertFalse([a for i, a in body[last_user:] if i == "RUN"], "no RUN after USER drops root")
        env = " ".join(a for i, a in body if i == "ENV")
        self.assertRegex(env, r"\bLP_NO_BROWSER=1\b")
        self.assertRegex(env, r"\bLPC_BIN_BAKED=/opt/lpc/native\b")
        self.assertNotIn("LPC_BIN_DIR=", env, "LPC_BIN_DIR hard-pins the folder: parts not baked in could never be fetched")
        self.assertRegex(env, r"\bHOME=/home/lpc\b")
        self.assertIn(("ENTRYPOINT", '["lpc"]'), body)
        self.assertIn("useradd --uid 10001", " ".join(a for i, a in body if i == "RUN"))

    def test_healthcheck_checks_baked_binaries(self):
        body = self.stages[-1][1]
        hc = [a for i, a in body if i == "HEALTHCHECK"]
        self.assertEqual(len(hc), 1)
        self.assertIn("/opt/lpc/healthcheck.py", hc[0])
        self.assertRegex(hc[0], r"--timeout=\d+s")
        self.assertIn(("COPY", "install/distros/docker/healthcheck.py /opt/lpc/healthcheck.py"), body)
        script = read(os.path.join(HERE, "healthcheck.py"))
        self.assertIn('"doctor", "--json"', script)
        self.assertIn("LPC_BIN_BAKED", script)

    def test_no_secrets_or_remote_scripts(self):
        for ins, args in self.lines:
            if ins in ("ARG", "ENV"):
                for name in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=", args) or [args.split()[0]]:
                    self.assertIsNone(SECRET_NAME.search(name), "no secret-looking %s %s in the image" % (ins, name))
            if ins == "ADD":
                self.fail("use COPY, not ADD: %s" % args)
            if ins == "RUN":
                self.assertNotRegex(args, r"(curl|wget)[^|;&]*\|\s*(sh|bash)", "no curl | sh")
        self.assertIsNone(SECRET_VALUE.search(self.text))
        self.assertIsNone(SECRET_VALUE.search(read(BUILD)))
        self.assertNotRegex(self.text, r"(?m)^\s*COPY\s+\.\s", "no COPY . (only what the wheel needs)")

    @unittest.skipUnless(os.path.isdir(os.path.join(ROOT, "oss")), "the image builds from the private tree (oss/, MANIFEST.in)")
    def test_only_the_wheel_inputs_are_copied(self):
        copies = [a for i, a in self.stages[1][1] if i == "COPY"]
        srcs = {s for a in copies for s in a.split()[:-1]}
        self.assertEqual(srcs, {"pyproject.toml", "PYPI.md", "MANIFEST.in", "oss/", "logicpacks/", "lp/"})
        for s in ("pyproject.toml", "PYPI.md", "MANIFEST.in", "oss", "logicpacks", "lp"):
            self.assertTrue(os.path.exists(os.path.join(ROOT, s)), s)

    def test_binaries_pinned_and_in_sync(self):
        bv = bin_version()
        for name, body in self.stages[2:]:
            for i, a in body:
                if i == "ARG" and a.startswith("LPC_BIN_VERSION="):
                    self.assertEqual(a.split("=", 1)[1], bv, "Dockerfile LPC_BIN_VERSION in %s follows binaries.BIN_VERSION" % name)
        app = dict(self.stages)["app"]
        run = " ".join(a for i, a in app if i == "RUN")
        self.assertIn("b.update(names=sys.argv[2:], ver=sys.argv[1]", run)
        self.assertEqual(run.count("update("), 1, "one manifest read + one download per binary")
        self.assertNotIn("lpc update", run)
        self.assertIn("LP_HOME=/tmp/lphome", run)
        self.assertIn("rm -rf /tmp/lphome", run)
        # every default binary has a linux build name lpc knows
        sys.path.insert(0, ROOT)
        from lp.lpc import binaries
        default = [a.split("=", 1)[1].strip('"').split() for i, a in app if i == "ARG" and a.startswith("LPC_BINARIES=")][0]
        self.assertTrue(default)
        for n in default:
            self.assertIn(n, binaries.NAMES)


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd] + list(args), check=True, capture_output=True, text=True)


# build.sh is a bash helper for Linux/macOS hosts with docker; on a Windows runner `bash` is the WSL launcher
POSIX_BUILD = unittest.skipIf(os.name == "nt", "build.sh is a bash script for Linux/macOS docker hosts")


class BuildScript(unittest.TestCase):
    def run_build(self, *args, cwd_script=BUILD, env=None):
        return subprocess.run(["bash", cwd_script] + list(args), capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, **(env or {})))

    def test_never_pushes(self):
        text = read(BUILD)
        self.assertNotRegex(text, r"docker\s+(push|login)|buildx\s+build[^\n]*--push|--push\b")
        self.assertNotRegex(text, r"(?m)^\s*(rm -rf|rm -r)\s")

    @POSIX_BUILD
    def test_dry_run_and_defaults(self):
        r = self.run_build("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn("-f install/distros/docker/Dockerfile", out)
        self.assertIn("logicpacks/lpc:%s-local" % lp_version(), out)
        self.assertIn("LPC_BIN_VERSION=%s" % bin_version(), out)
        self.assertIn("LPC_VERSION=%s" % lp_version(), out)
        self.assertNotIn("push", out)
        r = self.run_build("--dry-run", "--no-binaries", "--tag", "x/y:z", "--python-digest", "sha256:" + "a" * 64)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LPC_BINARIES= ", r.stdout)
        self.assertIn("PYTHON_DIGEST=sha256:" + "a" * 64, r.stdout)
        self.assertIn("-t x/y:z", r.stdout)

    @POSIX_BUILD
    def test_bad_input_is_refused(self):
        for args in (["--bogus"], ["--python-digest", "latest"], ["--bin-version", "../x"], ["--binaries", "rm"]):
            r = self.run_build("--dry-run", *args)
            self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))
        for opt in ("--tag", "--bin-version", "--binaries", "--python-digest", "--platform", "--manifest-url"):
            for args in ([opt], [opt, "--print-context"]):        # missing value, or the next option taken as one
                r = subprocess.run(["bash", BUILD, "--dry-run"] + args, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))
                self.assertIn("%s needs a value" % opt, r.stderr)
            if opt != "--binaries":
                r = self.run_build("--dry-run", opt, "")
                self.assertEqual(r.returncode, 2, (opt, r.stderr))
        r = self.run_build("--dry-run", "--binaries", "")                 # empty = none, like --no-binaries
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LPC_BINARIES= ", r.stdout)

    @POSIX_BUILD
    def test_help(self):
        r = self.run_build("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("never pushes", r.stdout)

    @POSIX_BUILD
    def test_real_context_is_small_and_clean(self):
        r = self.run_build("--print-context")
        self.assertEqual(r.returncode, 0, r.stderr)
        files = r.stdout.split()
        self.assertIn("pyproject.toml", files)
        self.assertIn("lp/lpc/main.py", files)
        self.assertIn("install/distros/docker/Dockerfile", files)
        for f in files:
            self.assertTrue(f.split("/")[0] in ("pyproject.toml", "PYPI.md", "MANIFEST.in", "oss", "lp", "logicpacks", "install"), f)
            self.assertFalse(f.startswith("tests/") or f.startswith("deployd/"), f)
            self.assertNotRegex(os.path.basename(f), r"^\.env|\.pem$|\.key$|^id_(rsa|ed25519)")

    def _mini_tree(self, d):
        for rel, body in {"pyproject.toml": "[project]\nname='x'\n", "PYPI.md": "x", "MANIFEST.in": "",
                          "oss/LICENSE": "x", "logicpacks/__init__.py": "",
                          "lp/__init__.py": '__version__ = "9.8.7"\n', "lp/lpc/__init__.py": "",
                          "lp/lpc/binaries.py": 'BIN_VERSION = "0.9.1"\n', "lp/lpc/new_untracked.py": "# kept\n",
                          "lp/.env": "OPENAI_API_KEY=not-a-real-key\n", "lp/lpc/id_ed25519": "x", "tests/t.py": "x",
                          ".gitignore": ".env\nid_ed25519*\n*.pyc\n", "lp/lpc/junk.pyc": "x"}.items():
            p = os.path.join(d, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(body)
        dd = os.path.join(d, "install", "distros", "docker")
        os.makedirs(dd)
        shutil.copy(BUILD, dd)
        shutil.copy(DOCKERFILE, dd)
        return os.path.join(dd, "build.sh")

    @POSIX_BUILD
    def test_context_in_git_tree_skips_ignored_and_deleted(self):
        if not shutil.which("git"):
            self.skipTest("no git")
        with tempfile.TemporaryDirectory() as d:
            script = self._mini_tree(d)
            git(d, "init", "-q")
            git(d, "add", "pyproject.toml", "lp/__init__.py", "lp/lpc/binaries.py", "lp/lpc/__init__.py", "PYPI.md")
            os.remove(os.path.join(d, "PYPI.md"))           # tracked but deleted in the tree
            r = self.run_build("--print-context", cwd_script=script)
            self.assertEqual(r.returncode, 0, r.stderr)
            files = set(r.stdout.split())
            self.assertIn("lp/lpc/new_untracked.py", files)
            self.assertIn("lp/lpc/binaries.py", files)
            self.assertIn("install/distros/docker/Dockerfile", files)
            for bad in ("lp/.env", "lp/lpc/id_ed25519", "lp/lpc/junk.pyc", "tests/t.py", "PYPI.md"):
                self.assertNotIn(bad, files)
            r = self.run_build("--dry-run", cwd_script=script)
            self.assertIn("logicpacks/lpc:9.8.7-local", r.stdout)
            self.assertIn("LPC_BIN_VERSION=0.9.1", r.stdout)

    @POSIX_BUILD
    def test_context_without_git_skips_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            script = self._mini_tree(d)
            r = self.run_build("--print-context", cwd_script=script, env={"GIT_CEILING_DIRECTORIES": os.path.dirname(d),
                                                                          "GIT_DIR": os.path.join(d, "no-such-git")})
            self.assertEqual(r.returncode, 0, r.stderr)
            files = set(r.stdout.split())
            self.assertIn("lp/lpc/new_untracked.py", files)
            for bad in ("lp/.env", "lp/lpc/junk.pyc", "tests/t.py"):
                self.assertNotIn(bad, files)


class BakedFallback(unittest.TestCase):
    """LPC_BIN_BAKED (the image's /opt/lpc/native): baked names are used as they are, any other name is fetched."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        from lp.lpc import binaries
        self.b = binaries
        self.tmp = tempfile.mkdtemp(prefix="lpc-baked-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.baked = os.path.join(self.tmp, "native")
        os.makedirs(self.baked)
        self.lpws = os.path.join(self.baked, binaries.exe("lpws"))
        with open(self.lpws, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(self.lpws, 0o755)
        self.manifest = make_manifest(os.path.join(self.tmp, "rel"), ["lpws", "lpmail"], binaries.key)
        env = {"LP_HOME": os.path.join(self.tmp, "home"), "LPC_BIN_BAKED": self.baked, "LPC_MANIFEST_URL": self.manifest}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("LPC_BIN_DIR", None)

    def test_baked_name_is_used_without_network(self):
        with mock.patch.object(self.b, "fetch_manifest", side_effect=AssertionError("no network for a baked name")):
            self.assertEqual(self.b.resolve("lpws"), self.lpws)
            self.assertEqual(self.b.cached("lpws"), self.lpws)
            ok, d = self.b.verify_cached("lpws")
        self.assertTrue(ok)
        self.assertIn("baked in", d)

    def test_name_not_baked_is_fetched_not_refused(self):
        self.assertIsNone(self.b.cached("lpmail"))
        p = self.b.resolve("lpmail", quiet=True)                  # LPC_BIN_DIR would raise BinError here
        self.assertTrue(p.startswith(os.path.join(self.tmp, "home", "bin")), p)
        self.assertEqual(self.b.cached("lpmail"), p)
        self.assertEqual(self.b.verify_cached("lpmail"), (True, p))
        self.assertEqual(self.b.verify_cached("cloudflared"), (False, "not installed"))

    def test_empty_baked_folder_fetches_everything(self):
        os.remove(self.lpws)                                        # the --no-binaries image
        p = self.b.resolve("lpws", quiet=True)
        self.assertTrue(p.startswith(os.path.join(self.tmp, "home", "bin")), p)

    def test_lpc_bin_dir_still_wins_and_pins(self):
        own = os.path.join(self.tmp, "own")
        os.makedirs(own)
        with mock.patch.dict(os.environ, {"LPC_BIN_DIR": own}):
            self.assertIsNone(self.b.cached("lpws"))
            with self.assertRaises(self.b.BinError):
                self.b.resolve("lpws")

    def test_doctor_rows(self):
        from lp.lpc import cmd_doctor
        with mock.patch.object(cmd_doctor.api, "state", return_value={"api": False, "signed_in": False, "base": "x"}):
            rows = {(g, n): (ok, d) for g, n, ok, d in cmd_doctor.checks()}
        self.assertTrue(rows[("binaries", "lpws")][0])
        self.assertIn("LPC_BIN_BAKED", rows[("binaries", "version")][1])
        self.assertIn("fetches it on first use", rows[("binaries", "m70")][1])


def make_manifest(d, names, keyf):
    """A file manifest with small fake binaries for `names` on this platform: its path."""
    import hashlib
    os.makedirs(d, exist_ok=True)
    files = {}
    for n in names:
        body = ("#!/bin/sh\necho fake-%s\n" % n).encode()
        with open(os.path.join(d, n), "wb") as f:
            f.write(body)
        for o, a in (("linux", "x64"), ("linux", "arm64"), ("darwin", "arm64"), ("darwin", "x64")):
            files["%s-%s-%s" % (n, o, a)] = {"url": n, "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
        files.setdefault(keyf(n), files["%s-linux-x64" % n])
    m = os.path.join(d, "manifest.json")
    with open(m, "w") as f:
        json.dump({"schema": 1, "version": bin_version(), "files": files}, f)
    return m


# ---------------------------------------------------------------------------------------------------- docker e2e

def docker_ok():
    flag = os.environ.get("LPC_DOCKER_E2E", "")
    if flag == "0":
        return False, "LPC_DOCKER_E2E=0"
    if sys.platform == "darwin" and flag != "1":
        return False, "no docker builds on macOS (LPC_DOCKER_E2E=1 forces)"
    if not shutil.which("docker"):
        return False, "docker not installed"
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, "docker not answering: %s" % e
    return (r.returncode == 0, "docker daemon not reachable: %s" % (r.stderr or "").strip()[:200])


def wait_load():
    top = os.environ.get("LPC_DOCKER_LOAD_MAX")
    if not top:
        return
    end = time.time() + 1800
    while os.getloadavg()[0] >= float(top):
        if time.time() > end:
            raise unittest.SkipTest("1-min load stayed >= %s for 30 min" % top)
        time.sleep(20)


OK, WHY = docker_ok()


@unittest.skipUnless(OK, WHY)
@unittest.skipUnless(os.path.isdir(os.path.join(ROOT, "oss")), "the image builds from the private tree (oss/, MANIFEST.in)")
class DockerImageE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run_id = uuid.uuid4().hex[:10]
        cls.tag = "lpc-docker-test-%s:t" % run_id
        cls.volume = "lpc-docker-test-%s" % run_id
        cls.built = False
        wait_load()
        t0 = time.time()
        r = subprocess.run(["nice", "-n", "19", "bash", BUILD, "--tag", cls.tag], capture_output=True, text=True, timeout=1800)
        cls.build_s = time.time() - t0
        if r.returncode != 0:
            cls.cleanup()
            raise AssertionError("build.sh failed rc=%s\n%s\n%s" % (r.returncode, r.stdout[-3000:], r.stderr[-6000:]))
        cls.built = True
        subprocess.run(["docker", "volume", "create", cls.volume], check=True, capture_output=True)

    @classmethod
    def cleanup(cls):
        subprocess.run(["docker", "volume", "rm", "-f", cls.volume], capture_output=True)
        subprocess.run(["docker", "image", "rm", "-f", cls.tag], capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.cleanup()
        r = subprocess.run(["docker", "image", "inspect", cls.tag], capture_output=True)
        assert r.returncode != 0, "image %s left behind" % cls.tag

    def lpc(self, *args, network="none", entrypoint=None, volume=True, extra=()):
        cmd = ["docker", "run", "--rm", "--network", network, "-e", "LPC_API_TIMEOUT=2"] + list(extra)
        if volume:
            cmd += ["-v", "%s:/home/lpc/.logicpacks" % self.volume]
        if entrypoint:
            cmd += ["--entrypoint", entrypoint]
        return subprocess.run(cmd + [self.tag] + list(args), capture_output=True, text=True, timeout=180)

    def test_version(self):
        r = self.lpc("--version")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "lpc %s (binaries %s)" % (lp_version(), bin_version()))

    def test_runs_as_non_root_headless(self):
        r = self.lpc("-c", "id -u; id -g; echo $HOME; echo $LP_NO_BROWSER; echo $LPC_BIN_BAKED; pwd; ls /opt/lpc/native",
                     entrypoint="sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.split()
        self.assertEqual(lines[:6], ["10001", "10001", "/home/lpc", "1", "/opt/lpc/native", "/work"])
        self.assertEqual(sorted(lines[6:]), ["lpws", "m70"])
        cfg = json.loads(subprocess.run(["docker", "image", "inspect", self.tag], capture_output=True, text=True,
                                        check=True).stdout)[0]["Config"]
        self.assertEqual(cfg["User"], "10001:10001")
        self.assertIn("/opt/lpc/healthcheck.py", " ".join(cfg["Healthcheck"]["Test"]))
        self.assertFalse([e for e in cfg["Env"] if e.startswith("LPC_BIN_DIR=")], cfg["Env"])
        self.assertEqual(cfg["Entrypoint"], ["lpc"])
        base_env = {"GPG_KEY", "PYTHON_SHA256"}      # python image: the release signing key fingerprint and tarball hash
        self.assertFalse([e for e in cfg["Env"] if e.split("=", 1)[0] not in base_env
                          and SECRET_NAME.search(e.split("=", 1)[0])], cfg["Env"])

    def test_doctor_json(self):
        r = self.lpc("doctor", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        rows = {(c["group"], c["name"]): c for c in d["checks"]}
        self.assertTrue(rows[("binaries", "lpws")]["ok"], rows[("binaries", "lpws")])
        self.assertTrue(rows[("binaries", "m70")]["ok"], rows[("binaries", "m70")])
        self.assertIn("LPC_BIN_BAKED", rows[("binaries", "version")]["detail"])
        self.assertIn("baked in", rows[("binaries", "lpws")]["detail"])
        self.assertTrue(rows[("system", "platform")]["detail"].startswith("linux-"))
        self.assertFalse(rows[("logicpacks", "api")]["ok"])            # --network none: says so plainly
        self.assertIn("not answering", rows[("logicpacks", "api")]["detail"])
        for c in d["checks"]:
            if c["group"] == "keys":
                self.assertIn(c["detail"], ("not set", "set (env)", "set (vault)"))

    def test_native_binaries_load(self):
        # ELF for this arch and every shared library resolves in the slim base (static builds say so and pass)
        r = self.lpc("-c", "for b in /opt/lpc/native/*; do head -c 4 $b | od -An -c | tr -d ' '; ldd $b 2>&1; done; true",
                     entrypoint="sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("177ELF"), 2, r.stdout)
        self.assertNotIn("not found", r.stdout)

    def test_healthcheck(self):
        r = self.lpc("/opt/lpc/healthcheck.py", entrypoint="/opt/lpc/bin/python")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.lpc("-c", "cp -r /opt/lpc/native /tmp/n && chmod -x /tmp/n/m70 && LPC_BIN_BAKED=/tmp/n /opt/lpc/bin/python "
                     "/opt/lpc/healthcheck.py", entrypoint="sh")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("m70", r.stderr)

    def test_part_not_baked_is_fetched_on_first_use(self):
        # lpmail is not baked in: with LPC_BIN_DIR pinned this raised "LPC_BIN_DIR is set but has no lpmail"
        fetch_not_baked(self, "lpmail")

    def test_spaces_in_a_volume(self):
        r = self.lpc("spaces", "ls", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual(d["command"], "spaces")
        self.assertEqual(d["exit_code"], 0)
        self.assertIsInstance(d["spaces"], list)
        name = "ci-%s" % uuid.uuid4().hex[:6]
        r = self.lpc("spaces", "new", name, "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.lpc("spaces", "ls", "--json")                     # a new container, same volume
        self.assertEqual(r.returncode, 0, r.stderr)
        ids = json.dumps(json.loads(r.stdout)["spaces"])
        self.assertIn(name, ids)



def fetch_not_baked(tc, name):
    """In tc's image (--network none): `name` resolves from a mounted file manifest into the volume, then is cached."""
    with tempfile.TemporaryDirectory() as d:
        rel = os.path.join(d, "rel")
        make_manifest(rel, [name], lambda n: "%s-linux-x64" % n)
        os.chmod(d, 0o755)
        os.chmod(rel, 0o755)
        for f in os.listdir(rel):
            os.chmod(os.path.join(rel, f), 0o644)
        code = ("from lp.lpc import binaries as b; p = b.resolve(%r, quiet=True); "
                "print(p); print(b.verify_cached(%r)[0])" % (name, name))
        r = tc.lpc("-c", code, entrypoint="/opt/lpc/bin/python",
                   extra=["-v", "%s:/rel:ro" % rel, "-e", "LPC_MANIFEST_URL=file:///rel/manifest.json"])
        tc.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        path, ok = r.stdout.split()
        tc.assertTrue(path.startswith("/home/lpc/.logicpacks/bin/"), path)
        tc.assertEqual(ok, "True")
    r = tc.lpc("-c", "from lp.lpc import binaries as b; print(b.cached(%r))" % name, entrypoint="/opt/lpc/bin/python")
    tc.assertEqual(r.stdout.strip(), path, r.stderr)              # a new container, same volume: no second fetch


@unittest.skipUnless(OK, WHY)
@unittest.skipUnless(os.path.isdir(os.path.join(ROOT, "oss")), "the image builds from the private tree (oss/, MANIFEST.in)")
class DockerNoBinariesE2E(unittest.TestCase):
    """build.sh --no-binaries: nothing baked in, every native part is fetched on first use (it used to be refused)."""

    @classmethod
    def setUpClass(cls):
        run_id = uuid.uuid4().hex[:10]
        cls.tag = "lpc-docker-test-nobin-%s:t" % run_id
        cls.volume = "lpc-docker-test-nobin-%s" % run_id
        wait_load()
        r = subprocess.run(["nice", "-n", "19", "bash", BUILD, "--no-binaries", "--tag", cls.tag], capture_output=True,
                           text=True, timeout=1800)
        if r.returncode != 0:
            cls.cleanup()
            raise AssertionError("build.sh --no-binaries failed rc=%s\n%s\n%s" % (r.returncode, r.stdout[-3000:],
                                                                                  r.stderr[-6000:]))
        subprocess.run(["docker", "volume", "create", cls.volume], check=True, capture_output=True)

    cleanup = DockerImageE2E.__dict__["cleanup"]
    tearDownClass = DockerImageE2E.__dict__["tearDownClass"]
    lpc = DockerImageE2E.lpc

    def test_nothing_baked(self):
        r = self.lpc("-c", "ls -A /opt/lpc/native | wc -l; echo ${LPC_BIN_DIR:-unset}", entrypoint="sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["0", "unset"])

    def test_doctor_says_fetched_on_first_use(self):
        r = self.lpc("doctor", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {(c["group"], c["name"]): c for c in json.loads(r.stdout)["checks"]}
        for n in ("lpws", "m70"):
            self.assertFalse(rows[("binaries", n)]["ok"])
            self.assertIn("fetches it on first use", rows[("binaries", n)]["detail"])
            self.assertNotIn("LPC_BIN_DIR", rows[("binaries", n)]["detail"])
        r = self.lpc("/opt/lpc/healthcheck.py", entrypoint="/opt/lpc/bin/python")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)          # nothing baked: nothing to be missing

    def test_lpws_fetched_on_first_use(self):
        fetch_not_baked(self, "lpws")


if __name__ == "__main__":
    unittest.main()
