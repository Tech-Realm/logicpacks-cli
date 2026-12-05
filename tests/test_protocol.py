"""lp output and the registry must pass the Pack Protocol conformance suite (sibling checkout ../pack-protocol, or PP_DIR)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import ROOT, Registry, User  # noqa: E402

PP = os.environ.get("PP_DIR") or os.path.join(os.path.dirname(ROOT), "pack-protocol")


@unittest.skipUnless(os.path.isfile(os.path.join(PP, "conformance", "run.py")), "pack-protocol checkout not found")
class Protocol(unittest.TestCase):
    def run_pp(self, *args):
        return subprocess.run([sys.executable, os.path.join(PP, "conformance", "run.py")] + list(args),
                              capture_output=True, text=True, timeout=120)

    def test_lp_push_output_and_registry_conform(self):
        base = tempfile.mkdtemp(prefix="lp-pp-")
        reg = Registry()
        u = User("pp_user", reg.url, base)
        try:
            u.lp("login", "--handle", "pp_user")
            f = os.path.join(base, "row-counter")
            os.makedirs(f)
            open(os.path.join(f, "README.md"), "w").write("# Row counter\n\nCount lines in a text file.\n")
            open(os.path.join(f, "count.py"), "w").write("import sys\nprint(len(open(sys.argv[1]).readlines()))\n")
            u.lp("push", f)
            p = self.run_pp("files", os.path.join(u.home, "spaces", "pp-user-packs"))
            self.assertEqual(p.returncode, 0, p.stdout)
            p = self.run_pp("registry", reg.url)
            self.assertEqual(p.returncode, 0, p.stdout)
            p = subprocess.run([sys.executable, "-m", "lp", "pack", "lint", os.path.join(PP, "examples", "valid", "demo-space")],
                               cwd=ROOT, capture_output=True, text=True, env=dict(u.env, PYTHONPATH=ROOT))
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        finally:
            u.stop()
            reg.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
