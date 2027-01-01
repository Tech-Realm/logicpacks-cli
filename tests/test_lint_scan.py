import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import lint, scaffold, scan, yamlish  # noqa: E402

# Fake secrets are assembled at runtime so this file itself never contains one.
FAKE = {
    "openai": "sk-" + "proj-" + "Ab3dE5gH7jK9mN1pQ3sT5vX7z" * 2,
    "anthropic": "sk-ant-" + "api03-" + "Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2" * 2,
    "github": "ghp_" + "A1b2C3d4E5f6G7h8I9j0" * 2,
    "aws": "AKIA" + "QWERTYUIOPASDFGH",
    "stripe": "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "groq": "gsk_" + "aB3dE5gH7jK9mN1pQ3sT5vX7zaB3dE5gH7jK9mN1p",
    "generic": "api_key = '" + "9f8e7d6c5b4a3f2e1d0c9b8a" + "'",
    "pem": "-----BEGIN " + "RSA PRIVATE KEY-----",
}


class TestYamlish(unittest.TestCase):
    def test_subset(self):
        d = yamlish.loads("a: 1\nb: [x, 'y z']\nc:\n  - name: N\n    packs: [p]\n  - k: v\nd: |\n  l1\n  l2\ne: {env: [A], tools: []}\n")
        self.assertEqual(d["a"], 1)
        self.assertEqual(d["b"], ["x", "y z"])
        self.assertEqual(d["c"], [{"name": "N", "packs": ["p"]}, {"k": "v"}])
        self.assertEqual(d["d"], "l1\nl2\n")
        self.assertEqual(d["e"], {"env": ["A"], "tools": []})

    def test_errors(self):
        with self.assertRaises(yamlish.YamlError):
            yamlish.loads("a: 1\na: 2\n")
        with self.assertRaises(yamlish.YamlError):
            yamlish.loads("a: [1, 2\n")

    def test_json_accepted(self):
        self.assertEqual(yamlish.loads('{"a": [1]}'), {"a": [1]})

    def test_roundtrip(self):
        obj = {"id": "x", "env": [{"name": "A_B", "packs": ["p1"]}], "t": "a: b", "n": None}
        self.assertEqual(yamlish.loads(yamlish.dumps(obj)), obj)


class TestScan(unittest.TestCase):
    def test_detects_each(self):
        for k, v in FAKE.items():
            f = scan.find_secrets("x = %s\n" % v if k != "generic" else v)
            self.assertTrue(f, "not detected: %s" % k)
            for x in f:
                self.assertNotIn(v[6:-4], x["masked"])

    def test_allows_placeholders_and_names(self):
        ok = ["OPENAI_API_KEY=lp_sealed_3f9a8b7c6d5e4f30", "api_key: ${OPENAI_API_KEY}", "token: <your-token>",
              "needs: {env: [OPENAI_API_KEY, STRIPE_SECRET_KEY]}", "hint: sk…243", "password = changeme_please_123",
              "api_key: xxxxxxxxxxxxxxxxxxxx", "secret_name: SOME_LONG_ENV_VAR_NAME_HERE"]
        for line in ok:
            self.assertEqual(scan.find_secrets(line), [], line)

    def test_allow_mark(self):
        self.assertEqual(scan.find_secrets(FAKE["github"] + "  # lp-scan: allow"), [])

    def test_mask(self):
        self.assertEqual(scan.mask("sk-abcdefghijklmnop243"), "sk-…243")
        self.assertEqual(scan.mask("abcdefghijklmn243"), "abc…243")
        self.assertEqual(scan.mask("abcdefghij243"), "…***")       # under 16 characters nothing is shown (r2-keys-short-secret-mask)
        self.assertEqual(scan.mask("short"), "…***")

    def test_cli_exit_and_masked_output(self):
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, "a.env"), "w") as f:
                f.write("OPENAI_API_KEY=%s\n" % FAKE["openai"])
            p = subprocess.run([sys.executable, "-m", "lp", "scan", d], capture_output=True, text=True,
                               cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            self.assertEqual(p.returncode, 1)
            self.assertIn("openai-key", p.stdout)
            self.assertNotIn(FAKE["openai"], p.stdout + p.stderr)
        finally:
            shutil.rmtree(d)

    def test_hook_blocks_commit(self):
        d = tempfile.mkdtemp()
        try:
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
            subprocess.run(["git", "init", "-q", d], check=True)
            scan.install_hook(d)
            with open(os.path.join(d, "x.py"), "w") as f:
                f.write("TOKEN = '%s'\n" % FAKE["github"])
            subprocess.run(["git", "-C", d, "add", "x.py"], check=True)
            self.assertEqual(len(scan.scan_staged(d)), 1)
        finally:
            shutil.rmtree(d, onerror=lambda f, p, e: (os.chmod(p, 0o700), f(p)))   # git objects are read-only on Windows


class TestLint(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.space = os.path.join(self.d, "space-web")
        scaffold.init_space(self.space, "web-development", "Web development", "web-development", "ada")
        scaffold.new_pack(self.space, "hero-section", "web-development", "Build a hero section")

    def tearDown(self):
        shutil.rmtree(self.d)

    def lint(self, p=None):
        rep, _ = lint.lint(p or self.space)
        return rep

    def msgs(self, rep):
        return " | ".join(e["path"] + ": " + e["msg"] for e in rep.errors)

    def test_skeleton_is_valid(self):
        rep = self.lint()
        self.assertTrue(rep.ok, rep.text())
        self.assertEqual(rep.packs[0]["name"], "hero-section")
        self.assertTrue(self.lint(os.path.join(self.space, "hero-section")).ok)

    def _edit(self, rel, fn):
        p = os.path.join(self.space, rel)
        with open(p) as f:
            s = f.read()
        with open(p, "w") as f:
            f.write(fn(s))

    def test_env_must_be_declared(self):
        self._edit("hero-section/pack.yaml", lambda s: s.replace("env: []", "env: [OPENAI_API_KEY]"))
        self.assertIn("not declared in space.yaml", self.msgs(self.lint()))
        self._edit("space.yaml", lambda s: s.replace("env: []", "env:\n  - name: OPENAI_API_KEY\n    packs: [hero-section]"))
        self.assertTrue(self.lint().ok, self.lint().text())

    def test_env_value_rejected(self):
        self._edit("space.yaml", lambda s: s.replace("env: []", "env:\n  - name: OPENAI_API_KEY\n    value: abc"))
        self.assertIn("NAMES only", self.msgs(self.lint()))

    def test_secret_in_pack(self):
        with open(os.path.join(self.space, "hero-section", "code", "x.py"), "w") as f:
            f.write("KEY = '%s'\n" % FAKE["anthropic"])
        rep = self.lint()
        self.assertIn("secret-looking", self.msgs(rep))
        self.assertNotIn(FAKE["anthropic"], rep.text())

    def test_required_fields_and_files(self):
        self._edit("hero-section/pack.yaml", lambda s: s.replace("tested_with:", "tested:").replace("license: proprietary", ""))
        os.remove(os.path.join(self.space, "hero-section", "spec", "source.md"))
        self._edit("hero-section/spec/SPEC.md", lambda s: s.replace("## Edge cases", "## Other"))
        os.remove(os.path.join(self.space, "AGENTS.md"))
        m = self.msgs(self.lint())
        for want in ("tested_with", "license", "source.md", "Edge cases", "AGENTS.md"):
            self.assertIn(want, m)

    def test_name_must_match_folder_and_visibility(self):
        self._edit("hero-section/pack.yaml", lambda s: s.replace("name: hero-section", "name: hero"))
        self._edit("space.yaml", lambda s: s.replace("visibility: private", "visibility: public"))
        m = self.msgs(self.lint())
        self.assertIn("folder name", m)
        self.assertIn("visibility", m)

    def test_big_file(self):
        with open(os.path.join(self.space, "hero-section", "refs", "big.bin"), "wb") as f:
            f.write(b"\0" * (1024 * 1024 + 1))
        self.assertIn("max 1 MB", self.msgs(self.lint()))

    def test_checks_and_refs(self):
        self._edit("hero-section/outcome/checks.yaml", lambda s: "checks: []\n")
        with open(os.path.join(self.space, "hero-section", "refs", "refs.yaml"), "w") as f:
            f.write("refs:\n  - url: https://example.com/x.mp4\n")
        m = self.msgs(self.lint())
        self.assertIn("non-empty list", m)
        self.assertIn("rights", m)

    def test_json_output(self):
        p = subprocess.run([sys.executable, "-m", "lp", "pack", "lint", self.space, "--json"], capture_output=True, text=True,
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(json.loads(p.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
