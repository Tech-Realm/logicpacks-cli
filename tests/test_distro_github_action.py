"""install/distros/github-action: the setup-lpc composite action (no act, no Actions runner needed).

- action.yml parses (the YAML subset parser from the winget tools, cross-checked with PyYAML when installed) and is a
  composite with the inputs/outputs the README promises; inputs reach the script only through env (no injection).
- setup-lpc.sh runs under bash with a clean temp HOME/RUNNER_TEMP and GITHUB_PATH/OUTPUT/ENV files:
  * with a fake uv: input checks (exit 2 before any download), pin -> logicpacks==X, cache on/off, outputs,
    PATH/ENV files, exit codes for not found (6) / network (12) / no uv (9), the uv installer fallback, native fetch;
  * end to end with the real uv: installs this checkout as a uv tool, then `lpc --version` works from the PATH the
    script wrote, and native=true fetches sha256-checked binaries from a local manifest (a bad hash fails).
"""
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACTION_DIR = os.path.join(ROOT, "install", "distros", "github-action")
ACTION = os.path.join(ACTION_DIR, "action.yml")
SCRIPT = os.path.join(ACTION_DIR, "setup-lpc.sh")
README = os.path.join(ACTION_DIR, "README.md")
FILL = os.path.join(ROOT, "install", "distros", "windows", "winget", "fill_manifests.py")
BASH = shutil.which("bash")
IS_WIN = sys.platform.startswith("win")


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def _yaml_subset():
    spec = importlib.util.spec_from_file_location("lpc_fill_manifests", FILL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.parse_yaml_subset


def _action():
    return _yaml_subset()(_read(ACTION), "action.yml")


def _write_exe(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


SYS_PATH = os.pathsep.join(p for p in ("/usr/local/bin", "/usr/bin", "/bin") if os.path.isdir(p))
BASE_PATH = os.pathsep.join(p for p in ("/usr/bin", "/bin") if os.path.isdir(p))

# A stand-in for uv: records its argv/env, then makes $UV_TOOL_BIN_DIR/lpc (a stand-in lpc) unless told to fail.
FAKE_UV = r"""#!/usr/bin/env bash
if [ "${1:-}" = --version ]; then echo "uv 0.0.0-fake"; exit 0; fi
{ printf 'ARGS'; printf ' %s' "$@"; printf '\n'; echo "CACHE=${UV_CACHE_DIR:-}"; echo "TOOLBIN=${UV_TOOL_BIN_DIR:-}"; } >>"$FAKE_LOG"
case "${FAKE_UV_MODE:-ok}" in
  nosolution) echo "  x No solution found when resolving dependencies:" >&2; exit 1;;
  network) echo "error: Failed to fetch: https://pypi.org/simple/logicpacks/ (dns error)" >&2; exit 2;;
  boom) echo "error: something else" >&2; exit 3;;
  nolpc) exit 0;;
esac
mkdir -p "$UV_TOOL_BIN_DIR"
cat >"$UV_TOOL_BIN_DIR/lpc" <<'EOF'
#!/usr/bin/env bash
echo "LPC $*" >>"$FAKE_LOG"
case "$*" in
  "version --json") printf '{"ok":true,"version":"%s","binaries":"%s","command":"version","exit_code":0}\n' "${FAKE_LPC_VERSION:-1.1.1}" "${FAKE_BINS:-0.1.0}";;
  "doctor --fetch --json") [ "${FAKE_DOCTOR_RC:-0}" = 0 ] && echo '{"ok":true,"checks":[]}' || echo '{"ok":false}'; exit "${FAKE_DOCTOR_RC:-0}";;
  *) echo "lpc ${FAKE_LPC_VERSION:-1.1.1} (binaries 0.1.0)";;
esac
EOF
chmod +x "$UV_TOOL_BIN_DIR/lpc"
"""


class Sandbox:
    """A temp HOME, RUNNER_TEMP and GITHUB_* files; run() runs setup-lpc.sh under bash there."""

    def __init__(self, tc):
        self.tc = tc
        self.dir = tempfile.mkdtemp(prefix="setup-lpc-test-")
        tc.addCleanup(shutil.rmtree, self.dir, True)
        self.home = self._mk("home")
        self.rt = self._mk("runner-temp")
        self.fake = self._mk("fakebin")
        self.log = os.path.join(self.dir, "fake.log")
        self.gh = {k: os.path.join(self.dir, k.lower()) for k in ("GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_ENV")}
        for p in self.gh.values():
            open(p, "w").close()

    def _mk(self, name):
        p = os.path.join(self.dir, name)
        os.makedirs(p)
        return p

    def env(self, path, **inputs):
        e = {"HOME": self.home, "RUNNER_TEMP": self.rt, "PATH": path, "FAKE_LOG": self.log, "LANG": "C",
             "TMPDIR": self.rt, "LPC_API_OFF": "1", "LP_NO_UPDATE_CHECK": "1"}
        e.update(self.gh)
        for k, v in inputs.items():
            e[k] = v
        return e

    def run(self, path=None, timeout=60, **env):
        e = self.env(path or os.pathsep.join([self.fake, BASE_PATH]), **env)
        return subprocess.run([BASH, SCRIPT], env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=timeout, cwd=self.dir)

    def fake_uv(self, where=None):
        _write_exe(os.path.join(where or self.fake, "uv"), FAKE_UV)

    def fakelog(self):
        return _read(self.log) if os.path.exists(self.log) else ""

    def outputs(self):
        out = {}
        for line in _read(self.gh["GITHUB_OUTPUT"]).splitlines():
            k, _, v = line.partition("=")
            out[k] = v
        return out

    def lines(self, name):
        return [l for l in _read(self.gh[name]).splitlines() if l]


# ---------------------------------------------------------------- action.yml

class ActionYmlTests(unittest.TestCase):
    def setUp(self):
        self.a = _action()

    def test_agrees_with_pyyaml_when_installed(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed (optional cross-check)")
        ref = yaml.safe_load(_read(ACTION))

        def strs(x):
            if isinstance(x, dict):
                return {str(k): strs(v) for k, v in x.items()}
            if isinstance(x, list):
                return [strs(v) for v in x]
            return str(x) if x is not None else None
        self.assertEqual(self.a, strs(ref))

    def test_composite_with_inputs_and_outputs(self):
        a = self.a
        self.assertEqual(a["name"], "setup-lpc")
        self.assertTrue(a["description"])
        self.assertEqual(a["runs"]["using"], "composite")
        ins = a["inputs"]
        for k in ("version", "native", "cache"):
            self.assertIn(k, ins)
            self.assertTrue(ins[k]["description"])
            self.assertEqual(ins[k]["required"], "false")
        self.assertEqual(ins["version"]["default"], "latest")
        self.assertEqual(ins["native"]["default"], "false")
        self.assertEqual(ins["cache"]["default"], "true")
        for k in ("version", "binaries", "lpc-path", "bin-dir"):
            self.assertEqual(a["outputs"][k]["value"], "${{ steps.setup.outputs.%s }}" % k)

    def test_steps(self):
        steps = self.a["runs"]["steps"]
        runs = [s for s in steps if "run" in s]
        uses = [s for s in steps if "uses" in s]
        self.assertEqual(len(runs), 1)
        r = runs[0]
        self.assertEqual(r["id"], "setup")
        self.assertEqual(r["shell"], "bash")          # composite run steps must say their shell
        self.assertEqual(r["run"], 'bash "$GITHUB_ACTION_PATH/setup-lpc.sh"')
        # every input reaches the script through env only
        for k in self.a["inputs"]:
            var = "INPUT_" + k.upper().replace("-", "_")
            self.assertEqual(r["env"][var], "${{ inputs.%s }}" % k)
            self.assertIn(var, _read(SCRIPT))
        # only the cache step uses another action: pinned major, conditional, saving what the script writes to
        self.assertEqual([s["uses"] for s in uses], ["actions/cache@v4"])
        c = uses[0]
        self.assertEqual(c["if"], "inputs.cache == 'true'")
        self.assertLess(steps.index(c), steps.index(r))
        paths = c["with"]["path"].split("\n")
        self.assertEqual(paths, ["~/.cache/setup-lpc/uv", "~/.logicpacks/bin"])
        self.assertIn('UV_CACHE_DIR="$HOME/.cache/setup-lpc/uv"', _read(SCRIPT))
        self.assertIn("${{ inputs.version }}", c["with"]["key"])
        self.assertIn("${{ runner.os }}", c["with"]["key"])

    def test_no_expression_in_run(self):
        txt = _read(ACTION)
        for s in self.a["runs"]["steps"]:
            self.assertNotIn("${{", s.get("run", ""))
        self.assertNotIn("github.event", txt)

    def test_readme(self):
        txt = _read(README)
        self.assertIn("uses: Tech-Realm/", txt)
        self.assertIn("--json", txt)
        self.assertIn("lpc agent-help", txt)
        for k in list(self.a["inputs"]) + list(self.a["outputs"]):
            self.assertIn("`%s`" % k, txt, k)
        for code in ("| 0 ", "| 2 ", "| 6 ", "| 9 ", "| 12 "):
            self.assertIn(code, txt)

    @unittest.skipUnless(BASH, "bash missing")
    def test_script_syntax(self):
        subprocess.run([BASH, "-n", SCRIPT], check=True)
        head = _read(SCRIPT).splitlines()
        self.assertEqual(head[0], "#!/usr/bin/env bash")
        self.assertIn("set -euo pipefail", head)


# ---------------------------------------------------------------- setup-lpc.sh with a fake uv

@unittest.skipUnless(BASH and not IS_WIN, "needs bash on Linux/macOS")
class ScriptFakeUvTests(unittest.TestCase):
    def setUp(self):
        self.s = Sandbox(self)
        self.s.fake_uv()

    def test_pinned_install_outputs_path_env(self):
        r = self.s.run(INPUT_VERSION="1.1.1")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.s.fakelog()
        self.assertIn("ARGS tool install --force logicpacks==1.1.1\n", log)
        bindir = os.path.join(self.s.rt, "setup-lpc", "bin")
        self.assertIn("TOOLBIN=" + bindir, log)
        self.assertIn("CACHE=" + os.path.join(self.s.home, ".cache", "setup-lpc", "uv"), log)
        self.assertEqual(self.s.outputs(), {"version": "1.1.1", "binaries": "0.1.0",
                                            "lpc-path": os.path.join(bindir, "lpc"), "bin-dir": bindir})
        self.assertEqual(self.s.lines("GITHUB_PATH"), [bindir])
        self.assertEqual(self.s.lines("GITHUB_ENV"), ["LPC_NO_INPUT=1", "LPC_NO_BROWSER=1"])
        self.assertNotIn("doctor", log)     # native off by default

    def test_latest_v_prefix_and_no_cache(self):
        r = self.s.run(INPUT_VERSION="latest", INPUT_CACHE="false", INPUT_AGENT_ENV="false", FAKE_LPC_VERSION="9.9.9")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.s.fakelog()
        self.assertIn("ARGS tool install --force --no-cache logicpacks\n", log)
        self.assertIn("CACHE=\n", log)
        self.assertEqual(self.s.outputs()["version"], "9.9.9")
        self.assertEqual(self.s.lines("GITHUB_ENV"), [])
        s2 = Sandbox(self)
        s2.fake_uv()
        r = s2.run(INPUT_VERSION=" v1.2.0 ", INPUT_PYTHON="3.12", FAKE_LPC_VERSION="1.2.0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ARGS tool install --force --python 3.12 logicpacks==1.2.0\n", s2.fakelog())

    def test_source_spec(self):
        r = self.s.run(INPUT_SOURCE="/tmp/x/logicpacks-1.1.1-py3-none-any.whl", INPUT_VERSION="1.1.1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ARGS tool install --force /tmp/x/logicpacks-1.1.1-py3-none-any.whl\n", self.s.fakelog())

    def test_bad_inputs_exit_2_before_anything(self):
        bad = [dict(INPUT_VERSION="1.1.1; rm -rf ~"), dict(INPUT_VERSION="$(id)"), dict(INPUT_NATIVE="yes"),
               dict(INPUT_CACHE="1"), dict(INPUT_PYTHON="python3"), dict(INPUT_UV_VERSION="0.9"),
               dict(INPUT_AGENT_ENV="no"), dict(INPUT_SOURCE="--index-url=http://evil")]
        for inp in bad:
            with self.subTest(**inp):
                r = self.s.run(**inp)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("::error title=setup-lpc::", r.stderr)
        self.assertEqual(self.s.fakelog(), "")          # uv never ran
        self.assertEqual(self.s.outputs(), {})
        self.assertEqual(self.s.lines("GITHUB_PATH"), [])

    def test_uv_failures_map_to_exit_codes(self):
        for mode, code in (("nosolution", 6), ("network", 12), ("boom", 1), ("nolpc", 1)):
            with self.subTest(mode=mode):
                r = self.s.run(INPUT_VERSION="1.1.1", FAKE_UV_MODE=mode)
                self.assertEqual(r.returncode, code, r.stderr)
                self.assertIn("::error title=setup-lpc::", r.stderr)
        self.assertEqual(self.s.lines("GITHUB_PATH"), [])

    def test_version_mismatch_fails(self):
        r = self.s.run(INPUT_VERSION="1.1.1", FAKE_LPC_VERSION="1.0.9")
        self.assertEqual(r.returncode, 1)
        self.assertIn("asked for logicpacks 1.1.1 but lpc reports 1.0.9", r.stderr)
        self.assertEqual(self.s.outputs(), {})

    def test_native_fetch(self):
        r = self.s.run(INPUT_NATIVE="true", FAKE_BINS="0.1.2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LPC doctor --fetch --json", self.s.fakelog())
        self.assertEqual(self.s.outputs()["binaries"], "0.1.2")

    def test_native_fetch_failure_keeps_lpc_exit_code(self):
        r = self.s.run(INPUT_NATIVE="true", FAKE_DOCTOR_RC="12")
        self.assertEqual(r.returncode, 12, r.stderr)
        self.assertIn("could not get the native binaries", r.stderr)
        self.assertEqual(self.s.outputs(), {})

    def test_no_github_files_prints_outputs(self):
        e = self.s.env(os.pathsep.join([self.s.fake, BASE_PATH]), INPUT_VERSION="1.1.1")
        for k in ("GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_ENV"):
            e.pop(k)
        r = subprocess.run([BASH, SCRIPT], env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("version=1.1.1\n", r.stdout)
        self.assertIn("lpc-path=", r.stdout)

    def test_uv_installed_when_missing(self):
        # no uv on PATH: the script fetches astral's installer with curl and runs it with UV_INSTALL_DIR
        s = Sandbox(self)
        stash = os.path.join(s.dir, "stash")
        os.makedirs(stash)
        s.fake_uv(stash)
        _write_exe(os.path.join(s.fake, "curl"), """#!/usr/bin/env bash
echo "CURL $*" >>"$FAKE_LOG"
printf '%%s\\n' 'mkdir -p "$UV_INSTALL_DIR"' 'cp %s "$UV_INSTALL_DIR/uv"' 'echo "NOMODIFY=$UV_NO_MODIFY_PATH" >>"$FAKE_LOG"'
""" % os.path.join(stash, "uv"))
        r = s.run(INPUT_VERSION="1.1.1", INPUT_UV_VERSION="0.9.5")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = s.fakelog()
        self.assertIn("CURL -LsSf https://astral.sh/uv/0.9.5/install.sh", log)
        self.assertIn("NOMODIFY=1", log)
        self.assertIn("ARGS tool install --force logicpacks==1.1.1", log)
        self.assertTrue(os.path.isfile(os.path.join(s.rt, "setup-lpc", "uv", "uv")))

    def test_no_uv_at_all_exit_9(self):
        s = Sandbox(self)
        _write_exe(os.path.join(s.fake, "curl"), "#!/usr/bin/env bash\nexit 6\n")
        for py in ("python3", "python"):
            _write_exe(os.path.join(s.fake, py), "#!/usr/bin/env bash\nexit 1\n")
        r = s.run(INPUT_VERSION="1.1.1")
        self.assertEqual(r.returncode, 9, r.stderr)
        self.assertIn("could not be installed", r.stderr)


# ---------------------------------------------------------------- end to end with the real uv

def _find_uv(tmp):
    """A real uv: on PATH, else pip-installed into tmp (test setup only). None when neither works."""
    u = shutil.which("uv")
    if u:
        return u
    d = os.path.join(tmp, "uv-pip")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--target", d, "uv"],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
    c = os.path.join(d, "bin", "uv")
    return c if r.returncode == 0 and os.path.isfile(c) else None


@unittest.skipUnless(BASH and not IS_WIN, "needs bash on Linux/macOS")
@unittest.skipUnless(os.path.isdir(os.path.join(ROOT, "oss")), "builds a wheel from the private tree's layout (oss/)")
class ScriptRealUvE2E(unittest.TestCase):
    """Installs this checkout for real (uv tool install), then runs the installed lpc the way a later CI step would."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="setup-lpc-e2e-")
        uv = _find_uv(cls.tmp)
        if not uv:
            shutil.rmtree(cls.tmp, True)
            raise unittest.SkipTest("no uv and pip could not install it (offline?)")
        cls.uvdir = os.path.join(cls.tmp, "uvbin")
        os.makedirs(cls.uvdir)
        os.symlink(uv, os.path.join(cls.uvdir, "uv"))
        # a copy of just what the wheel needs, so the build never writes into the checkout
        cls.src = os.path.join(cls.tmp, "src")
        os.makedirs(cls.src)
        ign = shutil.ignore_patterns("__pycache__", "*.pyc")
        for d in ("lp", "logicpacks", "oss"):
            shutil.copytree(os.path.join(ROOT, d), os.path.join(cls.src, d), ignore=ign)
        for f in ("pyproject.toml", "PYPI.md"):
            shutil.copy2(os.path.join(ROOT, f), cls.src)
        sys.path.insert(0, ROOT)
        from lp import __version__
        from lp.lpc import binaries
        cls.version = __version__
        cls.bin_version = binaries.BIN_VERSION
        cls.key = "lpws-%s-%s" % binaries.os_arch()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def _manifest(self, s, good=True):
        d = os.path.join(s.dir, "release")
        os.makedirs(d, exist_ok=True)
        body = b"#!/bin/sh\necho lpws-fake\n"
        with open(os.path.join(d, "lpws-bin"), "wb") as f:
            f.write(body)
        sha = hashlib.sha256(body if good else b"other").hexdigest()
        m = {"version": self.bin_version, "files": {self.key: {"url": "lpws-bin", "sha256": sha, "size": len(body)}}}
        p = os.path.join(d, "manifest.json")
        with open(p, "w") as f:
            json.dump(m, f)
        return p, sha

    def _install(self, s, **inputs):
        path = os.pathsep.join([self.uvdir, SYS_PATH])
        return s.run(path=path, timeout=600, INPUT_SOURCE=self.src, INPUT_VERSION=self.version, **inputs)

    def test_install_then_lpc_works_from_path(self):
        s = Sandbox(self)
        mpath, sha = self._manifest(s)
        r = self._install(s, INPUT_NATIVE="true", LPC_MANIFEST_URL=mpath)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        o = s.outputs()
        bindir = os.path.join(s.rt, "setup-lpc", "bin")
        self.assertEqual(o["version"], self.version)
        self.assertEqual(o["binaries"], self.bin_version)
        self.assertEqual(o["bin-dir"], bindir)
        self.assertEqual(s.lines("GITHUB_PATH"), [bindir])
        # a later step: PATH = what GITHUB_PATH added + the system, HOME the job's, LPC_* from GITHUB_ENV
        env = {"HOME": s.home, "PATH": os.pathsep.join(s.lines("GITHUB_PATH") + [BASE_PATH]), "LPC_API_OFF": "1",
               "LP_NO_UPDATE_CHECK": "1", "LANG": "C"}
        for line in s.lines("GITHUB_ENV"):
            k, _, v = line.partition("=")
            env[k] = v
        self.assertEqual(env.get("LPC_NO_INPUT"), "1")
        v = subprocess.run(["lpc", "--version"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(v.returncode, 0, v.stderr)
        self.assertEqual(v.stdout.strip(), "lpc %s (binaries %s)" % (self.version, self.bin_version))
        j = subprocess.run(["lpc", "version", "--json"], env=env, stdout=subprocess.PIPE, universal_newlines=True,
                           timeout=60)
        d = json.loads(j.stdout)
        self.assertEqual((d["ok"], d["version"], j.returncode), (True, self.version, 0))
        # the agent contract: a bad option is exit 2 with the JSON error shape
        b = subprocess.run(["lpc", "doctor", "--bogus", "--json"], env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(b.returncode, 2, b.stdout + b.stderr)
        self.assertEqual(json.loads(b.stdout)["error"]["code"], "usage")
        # logicpacks (the lp CLI) came along
        self.assertTrue(os.path.isfile(os.path.join(bindir, "logicpacks")))
        # native=true put the sha256-checked lpws in ~/.logicpacks/bin/<version>/
        got = os.path.join(s.home, ".logicpacks", "bin", self.bin_version, "lpws")
        with open(got, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), sha)

    def test_tampered_native_binary_fails(self):
        s = Sandbox(self)
        mpath, _ = self._manifest(s, good=False)
        r = self._install(s, INPUT_NATIVE="true", LPC_MANIFEST_URL=mpath)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not get the native binaries", r.stderr)
        self.assertIn("sha256 does not match", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(s.home, ".logicpacks", "bin", self.bin_version, "lpws")))
        self.assertEqual(s.outputs(), {})


if __name__ == "__main__":
    unittest.main()
