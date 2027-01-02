"""lpc pack init (lp/lpc/packinit.py) and the hub's account line (lp/lpc/hubinfo.py): local only, what it wrote, idempotent,
undo-able, plain errors, own keys without the API."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(home, *args):
    env = dict(os.environ, HOME=home, PYTHONPATH=ROOT, LOGICPACKS_OFFLINE="1",
               LOGICPACKS_BASE_URL="http://127.0.0.1:9", LOGICPACKS_API="http://127.0.0.1:9")
    r = subprocess.run([sys.executable, "-m"] + list(args), capture_output=True, text=True, env=env, cwd=ROOT, timeout=60)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


class PackInit(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.home = os.path.join(self.d, "home")
        self.proj = os.path.join(self.d, "my app")
        os.makedirs(self.home)
        os.makedirs(self.proj)
        with open(os.path.join(self.proj, "package.json"), "w") as f:
            json.dump({"name": "x", "scripts": {"dev": "vite"}}, f)
        with open(os.path.join(self.proj, "AGENTS.md"), "w") as f:
            f.write("# mine\n")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_writes_pack_and_lists_it(self):
        code, out, err = run(self.home, "lp.lpc.packinit", "--json", self.proj)
        self.assertEqual(code, 0, err)
        r = json.loads(out.splitlines()[-1])
        self.assertTrue(r["ok"])
        self.assertEqual(r["stack"], "node")
        for rel in (".logicpacks/pack.yaml", ".logicpacks/rules.yaml", "AGENTS.md", "CLAUDE.md"):
            self.assertIn(rel, r["wrote"])
            self.assertTrue(os.path.isfile(os.path.join(self.proj, rel)), rel)
        self.assertIn("# mine", open(os.path.join(self.proj, "AGENTS.md")).read())   # the person's text stays
        code, out, _ = run(self.home, "lp.lpc.packinit", "--json", self.proj)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["already"])
        # undo restores the folder byte for byte (lp's own --undo)
        sys.path.insert(0, ROOT)
        old = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        try:
            from lp import repo
            repo.undo_init(self.proj)
        finally:
            if old is None:   # Windows has no HOME
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old
        self.assertFalse(os.path.exists(os.path.join(self.proj, ".logicpacks")))
        self.assertEqual(open(os.path.join(self.proj, "AGENTS.md")).read(), "# mine\n")

    def test_missing_folder_is_a_plain_error(self):
        code, out, _ = run(self.home, "lp.lpc.packinit", "--json", os.path.join(self.d, "nope"))
        self.assertEqual(code, 1)
        r = json.loads(out)
        self.assertFalse(r["ok"])
        self.assertIn("no such folder", r["error"])
        self.assertNotIn("Traceback", out)

    def test_account_is_own_keys_without_api(self):
        code, out, _ = run(self.home, "lp.lpc.hubinfo")
        self.assertEqual(code, 0)
        r = json.loads(out)
        self.assertEqual((r["mode"], r["text"], r["offer"]), ("own", "Using your own keys", True))

    def test_account_credits_from_summary(self):
        import types
        sys.path.insert(0, ROOT)
        from lp.lpc import hubinfo
        fake = types.ModuleType("lp.lpc.account")
        fake.summary = lambda: {"signed_in": True, "handle": "lpqa98", "plan": "access", "credits": {"ai_usd": 4.5}, "api": True}
        old_mod = sys.modules.get("lp.lpc.account")
        sys.modules["lp.lpc.account"] = fake
        import lp.lpc as pkg
        old = getattr(pkg, "account", None)
        pkg.account = fake
        try:
            r = hubinfo.info()
            self.assertEqual((r["mode"], r["text"]), ("credits", "@lpqa98 · 450 AI credits"))
            fake.summary = lambda: {"signed_in": True, "handle": "lpqa98", "credits": {"ai_usd": 4.5}, "api": False}
            r = hubinfo.info()
            self.assertEqual(r["mode"], "own")
            self.assertIn("not answering", r["text"])
            fake.summary = lambda: {"signed_in": False}
            self.assertEqual(hubinfo.info()["text"], "Using your own keys")
        finally:
            if old_mod is None:                 # put back exactly what was there (later tests patch the real one)
                del sys.modules["lp.lpc.account"]
            else:
                sys.modules["lp.lpc.account"] = old_mod
            if old is None:
                del pkg.account
            else:
                pkg.account = old

    def test_ensure_for_lpc_init(self):
        sys.path.insert(0, ROOT)
        old = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        try:
            from lp.lpc import packinit
            r = packinit.ensure(self.proj)
            self.assertTrue(r["created"])
            self.assertIn(".logicpacks/pack.yaml", r["wrote"])
            r = packinit.ensure(self.proj)
            self.assertEqual((r["created"], r["skipped_reason"]), (False, "already a pack"))
            r = packinit.ensure(os.path.join(self.d, "nope"))
            self.assertFalse(r["created"])
            self.assertIn("no such folder", r["skipped_reason"])
        finally:
            if old is None:   # Windows has no HOME
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old


if __name__ == "__main__":
    unittest.main()
