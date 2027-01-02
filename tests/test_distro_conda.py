"""conda-forge recipe for lpc (install/distros/conda/recipe/meta.yaml).

Static (always): meta.yaml's version, source, entry points, host/run deps, test section and about block agree with
lp/__init__.py, pyproject.toml and install/distros/meta.json; drift in any of them is caught; bump and the local-recipe
rewrite work; a missing build tool gives exit 4 with the reason.
Build (when conda-build is on PATH, or LP_CONDA_FETCH=1, which fetches micromamba + conda-build into a temp dir): build
the recipe with conda-build from a LOCAL sdist of this tree; conda-build then runs the recipe tests (imports, pip check,
lpc --version, logicpacks --version, lpc agent-help --json). tests/conda_e2e.py runs it with LP_CONDA_FETCH=1 (a CI box).
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONDA = os.path.join(ROOT, "install", "distros", "conda")
sys.path.insert(0, CONDA)
import conda_recipe as cr  # noqa: E402

RECIPE = cr.RECIPE


def lp_version():
    with open(os.path.join(ROOT, "lp", "__init__.py"), encoding="utf-8") as f:
        return re.search(r'^__version__\s*=\s*"([^"]+)"', f.read(), re.M).group(1)


def meta_json():
    with open(os.path.join(ROOT, "install", "distros", "meta.json"), encoding="utf-8") as f:
        return json.load(f)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-conda-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def copy_recipe(self, edit=None):
        with open(RECIPE, encoding="utf-8") as f:
            text = f.read()
        if edit:
            new = edit(text)
            self.assertNotEqual(new, text, "the edit did not change the recipe")
            text = new
        p = os.path.join(self.tmp, "meta.yaml")
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p


class TestRecipeInStep(Tmp):
    def test_no_problems(self):
        self.assertEqual(cr.problems(), [])

    def test_fields(self):
        text, v, r = cr.load_recipe()
        self.assertEqual(r["package"]["name"], "logicpacks")
        rel = lambda v: tuple(int(x) for x in str(v).split("."))          # the recipe trails lp between bump and upload
        self.assertLessEqual(rel(r["package"]["version"]), rel(lp_version()))
        self.assertEqual(rel(r["package"]["version"])[0], rel(lp_version())[0])
        self.assertEqual(r["build"]["noarch"], "python")
        self.assertIsInstance(r["build"]["number"], int)
        self.assertEqual(sorted(e.split("=")[0].strip() for e in r["build"]["entry_points"]), ["logicpacks", "lpc"])
        m = meta_json()
        self.assertIn("cryptography >=%s" % m["cryptography_min"], r["requirements"]["run"])
        self.assertIn("python >=%s" % m["python_min"], r["requirements"]["run"])
        self.assertEqual(v["python_min"], m["python_min"])
        for c in ("lpc --version", "logicpacks --version", "lpc agent-help --json", "pip check"):
            self.assertIn(c, r["test"]["commands"])
        self.assertEqual(r["about"]["summary"], m["summary"])
        self.assertRegex(r["source"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(r["source"]["url"].startswith("https://pypi.org/packages/source/l/logicpacks/"))

    def test_conda_forge_python_min_override(self):
        # on conda-forge the global pinning supplies python_min; the recipe must follow it
        _, v, r = cr.load_recipe(overrides={"python_min": "3.10"})
        self.assertEqual(r["requirements"]["host"][0], "python 3.10")
        self.assertIn("python >=3.10", r["requirements"]["run"])

    def test_pyyaml_agrees_when_present(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed (the subset parser is checked by the other tests)")
        with open(RECIPE, encoding="utf-8") as f:
            self.assertEqual(yaml.safe_load(cr.render(f.read())), cr.load_recipe()[2])

    def test_no_windows_only_or_selectors(self):
        with open(RECIPE, encoding="utf-8") as f:
            text = f.read()
        self.assertNotRegex(text, r"#\s*\[", "noarch: python recipes must not use platform selectors")
        self.assertEqual(banned_words.found(text), [])   # private domains, hosts (private list)

    def test_readme_staged_recipes_no_submission(self):
        with open(os.path.join(CONDA, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertIn("staged-recipes", readme)
        self.assertIn("recipes/logicpacks/meta.yaml", readme)
        self.assertIn("not submitted", readme.lower())
        with open(os.path.join(ROOT, "install", "distros", "README.md"), encoding="utf-8") as f:
            self.assertIn("conda/", f.read())


class TestDriftCaught(Tmp):
    def assertDrift(self, edit, needle):
        p = self.copy_recipe(edit)
        probs = cr.problems(path=p)
        self.assertTrue(any(needle in x for x in probs), "%r not in %r" % (needle, probs))

    def test_version(self):
        self.assertDrift(lambda t: re.sub(r'set version = "[^"]+"', 'set version = "0.0.1"', t), "lp/__init__.py")

    def test_crypto_floor(self):
        self.assertDrift(lambda t: t.replace("cryptography >=41", "cryptography >=40"), "requirements.run")

    def test_python_min(self):
        self.assertDrift(lambda t: t.replace('default("3.9")', 'default("3.8")'), "python_min")

    def test_entry_point(self):
        self.assertDrift(lambda t: t.replace("lpc = lp.lpc.main:entry", "lpc = lp.lpc.main:main"), "entry_points")

    def test_missing_test_command(self):
        self.assertDrift(lambda t: t.replace("    - logicpacks --version\n", ""), "logicpacks --version")

    def test_summary(self):
        self.assertDrift(lambda t: t.replace("in one CLI'", "in a CLI'"), "about.summary")

    def test_bad_sha(self):
        self.assertDrift(lambda t: re.sub(r'set sha256 = "[^"]+"', 'set sha256 = "abc"', t), "sha256")

    def test_extra_run_dep(self):
        self.assertDrift(lambda t: t.replace("    - cryptography >=41\n", "    - cryptography >=41\n    - requests\n"), "requirements.run")

    def test_noarch(self):
        self.assertDrift(lambda t: t.replace("noarch: python", "noarch: generic"), "noarch")

    @unittest.skipUnless(os.path.isdir(os.path.join(ROOT, "oss")), "the private tree's layout (oss/LICENSE) is not here")
    def test_pyproject_dep_change_is_caught(self):
        # a new runtime dep in pyproject must show up as drift (simulated on a copy of the tree's files)
        root = os.path.join(self.tmp, "root")
        for rel in ("lp/__init__.py", "pyproject.toml", "install/distros/meta.json", "oss/LICENSE", "oss/NOTICE"):
            os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
            shutil.copy(os.path.join(ROOT, rel), os.path.join(root, rel))
        pp = os.path.join(root, "pyproject.toml")
        with open(pp, encoding="utf-8") as f:
            t = f.read()
        with open(pp, "w", encoding="utf-8") as f:
            f.write(t.replace('dependencies = ["cryptography>=41"]', 'dependencies = ["cryptography>=41", "httpx>=0.27"]'))
        self.assertEqual(cr.problems(root=ROOT), [])
        probs = cr.problems(root=root)
        self.assertTrue(any("requirements.run" in x and "httpx >=0.27" in x for x in probs), probs)


class TestBumpAndLocal(Tmp):
    def test_bump_from_sdist(self):
        p = self.copy_recipe()
        sd = os.path.join(self.tmp, "logicpacks-9.9.9.tar.gz")
        with open(sd, "wb") as f:
            f.write(b"not really a tarball")
        res = cr.bump("9.9.9", sdist=sd, path=p)
        self.assertTrue(res["changed"])
        _, v, r = cr.load_recipe(p)
        self.assertEqual(v["version"], "9.9.9")
        self.assertEqual(v["sha256"], cr.sha256_file(sd))
        self.assertEqual(r["build"]["number"], 0)
        self.assertEqual(r["source"]["url"], "https://pypi.org/packages/source/l/logicpacks/logicpacks-9.9.9.tar.gz")

    def test_bump_same_version_keeps_build_number(self):
        p = self.copy_recipe(lambda t: t.replace("number: 0", "number: 3"))
        cr.bump(str(cr.load_recipe(p)[2]["package"]["version"]), sha="a" * 64, path=p)   # same version as the recipe has
        self.assertEqual(cr.load_recipe(p)[2]["build"]["number"], 3)

    def test_bump_bad_sha_exit_2(self):
        with self.assertRaises(cr.Fail) as cm:
            cr.bump("1.2.3", sha="xyz", path=self.copy_recipe())
        self.assertEqual(cm.exception.code, 2)

    def test_bump_pypi_down_exit_3(self):
        p = self.copy_recipe()
        with open(p, encoding="utf-8") as f:
            before = f.read()
        with mock.patch.object(cr.urllib.request, "urlopen", side_effect=OSError("no route")):
            with self.assertRaises(cr.Fail) as cm:
                cr.bump("1.2.3", path=p)
        self.assertEqual(cm.exception.code, 3)
        self.assertIn("PyPI did not answer", str(cm.exception))
        with open(p, encoding="utf-8") as f:
            self.assertEqual(f.read(), before, "a failed bump must not touch the recipe")

    def test_bump_reads_pypi_sdist_digest(self):
        body = json.dumps({"urls": [{"packagetype": "bdist_wheel", "digests": {"sha256": "1" * 64}},
                                    {"packagetype": "sdist", "digests": {"sha256": "2" * 64}}]}).encode()
        with mock.patch.object(cr.urllib.request, "urlopen", return_value=io.BytesIO(body)) as u:
            res = cr.bump("1.2.3", path=self.copy_recipe())
        self.assertEqual(res["sha256"], "2" * 64)
        self.assertIn("/logicpacks/1.2.3/json", u.call_args[0][0])

    def test_local_recipe_points_at_sdist(self):
        sd = os.path.join(self.tmp, "logicpacks-%s.tar.gz" % lp_version())
        with open(sd, "wb") as f:
            f.write(b"x" * 100)
        d = cr.local_recipe(sd, os.path.join(self.tmp, "r"))
        _, v, r = cr.load_recipe(os.path.join(d, "meta.yaml"))
        self.assertEqual(r["source"]["url"], "file://" + os.path.abspath(sd).replace(os.sep, "/"))
        self.assertEqual(r["source"]["sha256"], cr.sha256_file(sd))
        self.assertEqual(str(r["package"]["version"]), lp_version())      # the sdist's version (the recipe may trail it)
        # the rest stays the published recipe
        pub = cr.load_recipe()[2]
        self.assertEqual(r["package"]["name"], pub["package"]["name"])
        for k in ("build", "requirements", "test", "about", "extra"):
            self.assertEqual(r[k], pub[k])

    def test_no_tool_exit_4(self):
        with mock.patch.object(cr.shutil, "which", return_value=None):
            with self.assertRaises(cr.Fail) as cm:
                cr.find_conda_build(fetch=False)
        self.assertEqual(cm.exception.code, 4)
        self.assertIn("conda-build is not on PATH", str(cm.exception))

    def test_cli_check_json(self):
        p = subprocess.run([sys.executable, os.path.join(CONDA, "conda_recipe.py"), "check", "--json"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), {"ok": True, "problems": []})

    def test_cli_no_command_exit_2(self):
        p = subprocess.run([sys.executable, os.path.join(CONDA, "conda_recipe.py")],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 2)

    def test_cli_build_missing_sdist_json_exit_2(self):
        p = subprocess.run([sys.executable, os.path.join(CONDA, "conda_recipe.py"), "build", "--json", "--sdist",
                            os.path.join(self.tmp, "nope.tar.gz")], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True)
        self.assertEqual(p.returncode, 2)
        d = json.loads(p.stdout)
        self.assertFalse(d["ok"])
        self.assertEqual(d["exit"], 2)


class TestCondaBuild(unittest.TestCase):
    """Real conda-build of the recipe from this tree's sdist; conda-build runs the recipe's test section."""

    def test_build_and_recipe_tests(self):
        fetch = os.environ.get("LP_CONDA_FETCH") == "1"
        if not shutil.which("conda-build") and not fetch:
            self.skipTest("conda-build not on PATH and LP_CONDA_FETCH!=1 (tests/conda_e2e.py runs it with the tool fetched)")
        tool_dir = os.environ.get("LP_CONDA_TOOL_DIR") or tempfile.mkdtemp(prefix="lpc-conda-tool-")
        try:
            res = cr.build(fetch=fetch, tool_dir=tool_dir, log=lambda s: sys.stderr.write("[conda] %s\n" % s))
        except cr.Fail as e:
            if e.code in (3, 4):
                sys.stderr.write("[conda] BUILD TOOL UNAVAILABLE (exit %d): %s\n" % (e.code, e))
                self.skipTest("build tool unavailable: %s" % str(e)[:300])
            raise
        sys.stderr.write("[conda] tool: %s\n[conda] packages: %s\n[conda] log tail:\n%s\n"
                         % (res["tool"], res["packages"], res["log_tail"][-2500:]))
        self.assertTrue(res["ok"])
        self.assertEqual(res["rc"], 0)
        self.assertTrue(res["packages"])
        self.assertTrue(any(os.path.basename(p).startswith("logicpacks-%s-" % lp_version()) for p in res["packages"]))
        self.assertTrue(any("/noarch/" in p.replace(os.sep, "/") for p in res["packages"]), res["packages"])
        for c in cr.TEST_COMMANDS:
            self.assertIn(c, res["tests_seen"], "conda-build did not run %r" % c)


if __name__ == "__main__":
    unittest.main()
