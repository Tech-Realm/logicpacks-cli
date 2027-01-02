"""Children of lp get THIS lp for `lp`/`logicpacks` (never macOS /usr/bin/lp, the printer), and a pack whose
needs.tools are missing says which tool and how to install it before any run is recorded."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import ROOT, free_port  # noqa: E402


class ChildPath(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lp-path-")
        fake = os.path.join(self.home, "printer-bin")
        os.makedirs(fake)
        with open(os.path.join(fake, "lp"), "w") as f:   # a stand-in for /usr/bin/lp, first on PATH
            f.write("#!/bin/sh\necho 'lp: Error - unable to access \"workflow\" - No such file or directory' >&2; exit 1\n")
        os.chmod(os.path.join(fake, "lp"), 0o755)
        self.env = dict(os.environ, LP_HOME=os.path.join(self.home, "h"), LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1",
                        LP_MASTER_BACKEND="file", PYTHONPATH=ROOT,
                        LP_KEYD_PORT=str(free_port()), LP_RELAY_PORT=str(free_port()), PATH=fake + os.pathsep + "/usr/bin:/bin",
                        LP_KEYD_IDLE="20")     # the keyd `lp run` starts for this temp home ends on its own soon

    def tearDown(self):
        # `lp run` started an on-demand keyd for this temp LP_HOME: stop it before its home goes (it outlived the test)
        try:
            subprocess.run([sys.executable, "-m", "lp", "keyd", "stop"], env=self.env, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(self.home, ignore_errors=True)

    def lp(self, *a, cwd=ROOT):
        return subprocess.run([sys.executable, "-m", "lp"] + list(a), env=self.env, capture_output=True, text=True, cwd=cwd, timeout=120)

    @unittest.skipIf(sys.platform.startswith("win"), "sh")
    def test_children_get_this_lp(self):
        p = self.lp("run", "--", "sh", "-c", "lp --version && logicpacks --version")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.split(), ["lp", p.stdout.split()[1]] * 2)
        self.assertNotIn("unable to access", p.stderr)

    @unittest.skipIf(sys.platform.startswith("win"), "sh")
    def test_missing_tool_named_before_checks(self):
        from lp import scaffold
        os.environ["LP_HOME"] = self.env["LP_HOME"]
        scaffold.init_space(os.path.join(self.home, "sp"), "sp", "Sp", "data", "alice", "private")
        scaffold.new_pack(os.path.join(self.home, "sp"), "pk", "data")
        d = os.path.join(self.home, "sp", "pk")
        y = open(os.path.join(d, "pack.yaml")).read()
        self.assertIn("tools: []", y)
        open(os.path.join(d, "pack.yaml"), "w").write(y.replace("tools: []", "tools: [pandoc-not-installed-xyz]"))
        p = self.lp("pack", "check", d)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("missing tool for this pack: pandoc-not-installed-xyz (install:", p.stdout + p.stderr)
        self.assertFalse(os.path.exists(os.path.join(d, "outcome", "results.json")), "nothing recorded")


if __name__ == "__main__":
    unittest.main()
