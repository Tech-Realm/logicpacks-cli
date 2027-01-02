"""The SDK cookbook's recipes (docs/lpc/recipes/*.py) run end to end in mock mode: each in its own Python process, in a fresh
folder, with LP_HOME/HOME in a temp dir, no LogicPacks key, and the network blocked (a sitecustomize refuses every connection
that is not to this computer). A recipe exits 0 when it worked and 77 when the SDK piece it needs is not in this version yet:
that is a skip with the recipe's own reason, never a pass. Also: docs/lpc/sdk-cookbook.md links every recipe, and no recipe
output looks like a secret."""
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
RECIPES = os.path.join(DOCS, "recipes")
SKIP_RC = 77
# the code the recipes import (default: this checkout). Point it at another tree to check the recipes against it, e.g. a merge.
CODE = os.environ.get("LPC_RECIPES_CODE_ROOT") or ROOT
SECRETISH = re.compile(r"lpk_[A-Za-z0-9]{8,}|\bsk-[A-Za-z0-9_-]{16,}|Bearer [A-Za-z0-9._-]{12,}|LOGICPACKS_API_KEY=\S|-----BEGIN [A-Z ]*PRIVATE KEY")

NO_NET = '''
import socket as _s
_real = _s.socket.connect
def _local(addr):
    host = addr[0] if isinstance(addr, tuple) else addr
    return isinstance(host, str) and (host.startswith("127.") or host in ("::1", "localhost") or host.startswith("/"))
def _connect(self, addr):
    if self.family == getattr(_s, "AF_UNIX", None) or _local(addr):
        return _real(self, addr)
    raise OSError("network blocked by the cookbook test: %r" % (addr,))
_s.socket.connect = _connect
_s.socket.connect_ex = lambda self, addr: (_connect(self, addr), 0)[1]
'''


# Why 02/07/08/09 used to need a "combined tree": the cookbook branch (lpc/wf-docs-sdk-cookbook) was cut from an lpc/main
# that had none of these pieces yet. Each one came with its own milestone branch, and all of them are in release/lpc-1.1.0:
# on that line (and on anything built on it, e.g. lpc/wf-integ111-dryrun) the recipes need nothing else, no fake server and
# no extra checkout. What each recipe that may skip needs: (probe run in a child process, the piece, the branch that brings it).
# When the code under test has the piece, exit 77 is a failure, not a skip. When it lacks it, the skip names both.
NEEDS = {
    "02_open_workspace.py": ("import logicpacks as l; assert hasattr(l, 'open')",
                             "the SDK's lpc.open (local workspaces)", "lpc/sdk (M10)"),
    "07_push.py": ("import logicpacks as l; assert hasattr(l, 'push')",
                   "the SDK's lpc.push (GitHub push)", "lpc/sdk (M10)"),
    "08_spaces_and_notes.py": ("import lp.lpc.spaces",
                               "lp.lpc.spaces (notes behind lpc note)", "lpc/spaces (M15)"),
    "09_cli_json_subprocess.py": ("import lp.lpc.main as m, lp.lpc.spaces; assert {'spaces', 'note'} <= set(m.COMMANDS)",
                                  "the lpc router (lp.lpc.main) listing spaces/note", "lpc/core (M0) + lpc/spaces (M15)"),
}
_HAS = {}


def tree_has(name, code=None):
    """True when the code under test (CODE, or `code`) has what recipe `name` needs (checked in a child process, mock mode)."""
    code = code or CODE
    if name not in NEEDS:
        return False
    if (name, code) not in _HAS:
        env = dict(os.environ, PYTHONPATH=code, LOGICPACKS_MOCK="1", PYTHONDONTWRITEBYTECODE="1")
        with tempfile.TemporaryDirectory(prefix="lpc-recipe-probe-") as d:      # cwd off the checkout: nothing lands in it
            p = subprocess.run([sys.executable, "-c", NEEDS[name][0]], cwd=d, env=env, capture_output=True,
                               timeout=60, stdin=subprocess.DEVNULL)
        _HAS[(name, code)] = p.returncode == 0
    return _HAS[(name, code)]


def missing(name):
    """'<piece> (brought by <branch>)' for a recipe's skip message."""
    _, piece, branch = NEEDS.get(name, ("", "an unknown piece", "an unknown branch"))
    return "missing %s; brought by %s, in release/lpc-1.1.0" % (piece, branch)


def recipes():
    return sorted(f for f in os.listdir(RECIPES) if f.endswith(".py") and f[:2].isdigit())


def _remove(tmp, wait=10.0):
    """rmtree that gives a just-exited recipe's helpers a few seconds: on Windows a folder that is some process's cwd (or
    holds an open file) cannot be removed. Still in use after `wait`: an error that says so, not the RecursionError
    TemporaryDirectory's cleanup raises on Windows."""
    import shutil
    import stat
    import time

    def writable(func, path, _exc):        # git's objects are read-only: Windows will not delete them as they are
        os.chmod(path, stat.S_IWRITE)
        func(path)

    kw = {"onexc": writable} if sys.version_info >= (3, 12) else {"onerror": writable}
    t0 = time.time()
    while True:
        try:
            shutil.rmtree(tmp, **kw)
            return
        except FileNotFoundError:
            return
        except OSError as e:
            if time.time() - t0 > wait:
                raise RuntimeError("a process the recipe started still holds its temp folder after %gs: %s" % (wait, e))
            time.sleep(0.2)


def run_recipe(name, extra_env=None, args=(), timeout=180, code=None):
    tmp = tempfile.mkdtemp(prefix="lpc-recipe-")
    try:
        return _run_recipe_in(tmp, name, extra_env, args, timeout, code)
    finally:
        _remove(tmp)


def _run_recipe_in(tmp, name, extra_env, args, timeout, code=None):
    site = os.path.join(tmp, "site")
    work = os.path.join(tmp, "work")
    os.makedirs(site)
    os.makedirs(work)
    with open(os.path.join(site, "sitecustomize.py"), "w") as f:
        f.write(NO_NET)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOGICPACKS_", "LPC_", "LP_", "OPENAI_", "REPLICATE_", "VAST_"))}
    env.update(LOGICPACKS_MOCK="1", LP_HOME=os.path.join(tmp, "lphome"), HOME=os.path.join(tmp, "home"), LP_NO_UPDATE_CHECK="1",
               LP_NO_NOTICES="1", PYTHONPATH=os.pathsep.join([site, code or CODE]), PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8",
               BROWSER="true")                      # a device sign-in must never open a real browser here
    env.update(extra_env or {})
    os.makedirs(env["HOME"], exist_ok=True)
    script = os.path.join(RECIPES, name)        # name may also be an absolute path (the harness self-test)
    p = subprocess.run([sys.executable, script] + list(args), cwd=work, env=env, capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    made = sorted(os.listdir(os.path.join(work, "lpc-cookbook-out"))) if os.path.isdir(os.path.join(work, "lpc-cookbook-out")) else []
    return p, made


class RecipesRun(unittest.TestCase):
    def check(self, name, **kw):
        p, made = run_recipe(name, **kw)
        out = p.stdout + p.stderr
        if p.returncode == SKIP_RC:
            reason = next((ln[5:].strip() for ln in p.stdout.splitlines() if ln.startswith("SKIP:")), "")
            self.assertTrue(reason, "%s exited 77 without a SKIP: reason" % name)
            self.assertFalse(tree_has(name), "%s skipped (%s) but %s has what it needs" % (name, reason, CODE))
            self.skipTest("%s: %s [%s]" % (name, reason, missing(name)))
        self.assertEqual(p.returncode, 0, "%s failed (exit %s):\n%s" % (name, p.returncode, out[-3000:]))
        self.assertNotIn("network blocked by the cookbook test", out, "%s tried the network" % name)
        self.assertIsNone(SECRETISH.search(out), "%s printed something that looks like a secret" % name)
        return p.stdout, made

    def test_01_login_and_credits(self):
        out, _ = self.check("01_login_and_credits.py")
        self.assertIn("mock-user", out)
        self.assertIn("gpu_credits", out)

    def test_02_open_workspace(self):
        out, _ = self.check("02_open_workspace.py")
        self.assertRegex(out, r"coding workspace: http://127\.0\.0\.1:\d+/")
        self.assertIn("second open reused it: True", out)

    def test_03_image(self):
        out, made = self.check("03_image.py")
        self.assertIn("credits.png", made)
        if "own-key.png" in made:
            self.assertIn("openai key", out)

    def test_04_video(self):
        _, made = self.check("04_video.py")
        self.assertIn("waves.mp4", made)

    def test_05_gpu(self):
        out, _ = self.check("05_gpu.py")
        self.assertIn("NVIDIA", out)
        self.assertIn("exit code 0", out)
        self.assertRegex(out, r"(?i)stopped")

    def test_06_deploy(self):
        out, made = self.check("06_deploy.py")
        self.assertIn("hello-site", made)
        self.assertRegex(out, r"live at: https://")

    def test_07_push(self):
        out, _ = self.check("07_push.py")
        self.assertIn("nothing was pushed", out)        # the mock says so
        self.assertIn("repo: https://github.com/me/hello-site", out)

    def test_08_spaces_and_notes(self):
        out, _ = self.check("08_spaces_and_notes.py")
        self.assertIn("added: local/main:", out)
        self.assertIn("1 comment(s)", out)

    def test_09_cli_json_subprocess(self):
        out, _ = self.check("09_cli_json_subprocess.py", extra_env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
        self.assertRegex(out, r"(?m)^lpc ")
        if tree_has("09_cli_json_subprocess.py"):        # this lpc has spaces/note: the recipe must use them, not fall back
            self.assertNotIn("has no `spaces` command", out)
            self.assertRegex(out, r"(?m)^note: local/main:from-a-subprocess$")
            self.assertRegex(out, r"(?m)^found: local/main:from-a-subprocess$")
            self.assertIn("missing note -> exit 6 not_found", out)
        self.assertRegex(out, r"(?m)^doctor: \d+ of \d+ checks ok$")

    def test_real_mode_needs_yes_for_paid_recipes(self):
        """--real without --yes only shows prices/plans: with the network blocked and no key, the paid recipes must not try to
        generate or rent. They may fail to read a price (no network) but must never print a made/rented result."""
        for name, made_marker in (("03_image.py", "wrote:"), ("04_video.py", "wrote:"), ("05_gpu.py", "exit code")):
            with self.subTest(recipe=name):
                p, made = run_recipe(name, extra_env={"LOGICPACKS_MOCK": "0", "LOGICPACKS_API": "off"}, args=["--real"], timeout=120)
                self.assertNotIn(made_marker, p.stdout)
                self.assertFalse([f for f in made if f.endswith((".png", ".mp4"))], made)


class Pieces(unittest.TestCase):
    def test_pieces_found_when_present(self):
        """The skip guard's probes are not dead: on a tree with lp/lpc/spaces.py and the SDK's open/push, every probe says yes."""
        if not os.path.isfile(os.path.join(CODE, "lp", "lpc", "spaces.py")):
            self.skipTest("this tree has no lp/lpc/spaces.py: %s" % missing("08_spaces_and_notes.py"))
        for name in NEEDS:
            self.assertTrue(tree_has(name), "%s: probe failed on %s (%s)" % (name, CODE, missing(name)))

    def test_release_line_needs_nothing_else(self):
        """On the 1.1.0 line (lp.__version__ 1.1.x or later) every piece is in the tree itself: no recipe may skip there."""
        m = re.search(r'(?m)^__version__\s*=\s*"(\d+)\.(\d+)', _read(os.path.join(CODE, "lp", "__init__.py")))
        if not m or (int(m.group(1)), int(m.group(2))) < (1, 1):
            self.skipTest("%s is older than the 1.1.0 line (%s)" % (CODE, m.group(0) if m else "no lp.__version__"))
        self.assertEqual([n for n in NEEDS if not tree_has(n)], [])


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


# A stand-in for an older logicpacks (before 1.1.0): the SDK without open/push, no lp.lpc at all.
OLD_SDK = '''
import os
class Error(Exception):
    pass
class _Spaces:
    def search(self, q):
        return ["mock space about %s" % q]
spaces = _Spaces()
def mock(on=True):
    os.environ["LOGICPACKS_MOCK"] = "1" if on else "0"
'''


class OlderTree(unittest.TestCase):
    """The conditional skips are honest: on a tree that really lacks a piece, 02/07/08/09 exit 77 with a SKIP: reason that
    says what to install, the probe says the piece is missing, and the test's skip text names the branch that brings it."""

    def test_recipes_skip_cleanly_without_the_pieces(self):
        with tempfile.TemporaryDirectory(prefix="lpc-old-tree-") as old:
            os.makedirs(os.path.join(old, "logicpacks"))
            os.makedirs(os.path.join(old, "lp"))
            with open(os.path.join(old, "logicpacks", "__init__.py"), "w") as f:
                f.write(OLD_SDK)
            with open(os.path.join(old, "lp", "__init__.py"), "w") as f:
                f.write("")
            for name in sorted(NEEDS):
                with self.subTest(recipe=name):
                    self.assertFalse(tree_has(name, code=old), name)
                    p, made = run_recipe(name, code=old, extra_env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, timeout=60)
                    self.assertEqual(p.returncode, SKIP_RC, "%s on an older tree: exit %s\n%s" % (name, p.returncode, p.stdout + p.stderr))
                    reason = next((ln[5:].strip() for ln in p.stdout.splitlines() if ln.startswith("SKIP:")), "")
                    self.assertIn("pip install -U logicpacks", reason, name)
                    self.assertIn("1.1.0", reason, name)
                    self.assertNotIn("Traceback", p.stderr, name)
                    self.assertRegex(missing(name), r"brought by lpc/\S+ \(M\d+\)", name)


class Harness(unittest.TestCase):
    def test_network_is_blocked(self):
        """The guard the recipe runs rely on: a connection off this computer fails inside the child process."""
        with tempfile.TemporaryDirectory() as d:
            probe = os.path.join(d, "probe.py")
            with open(probe, "w") as f:
                f.write("import socket\ntry:\n    socket.create_connection(('192.0.2.1', 443), timeout=1)\nexcept OSError as e:\n"
                        "    print('blocked' if 'cookbook test' in str(e) else 'other: %s' % e)\n")
            p, _ = run_recipe(probe)
            self.assertEqual(p.stdout.strip(), "blocked", p.stdout + p.stderr)


class CookbookDoc(unittest.TestCase):
    def test_every_recipe_is_tested_and_linked(self):
        with open(os.path.join(DOCS, "sdk-cookbook.md"), encoding="utf-8") as f:
            doc = f.read()
        names = recipes()
        self.assertGreaterEqual(len(names), 9)
        tested = {m[5:] for m in dir(RecipesRun) if m.startswith("test_") and m[5:7].isdigit()}
        for n in names:
            self.assertIn("recipes/" + n, doc, "sdk-cookbook.md does not link %s" % n)
            self.assertIn(n[:-3], tested, "no test runs %s" % n)

    def test_recipes_default_to_mock_mode(self):
        for n in recipes():
            with open(os.path.join(RECIPES, n), encoding="utf-8") as f:
                src = f.read()
            self.assertIn('REAL = "--real" in sys.argv', src, n)
            self.assertIn("LOGICPACKS_MOCK", src, n)


if __name__ == "__main__":
    unittest.main()
