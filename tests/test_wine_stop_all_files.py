"""The Windows `lpc stop --all` wine e2e (tests/win/wine_stop_all.sh + .py): its files are sound everywhere; the run itself
only when asked (LPC_WINE_STOP_DIST=<dist dir with the windows .exe files>, and wine installed), since it needs wine and
the cross-built binaries.

    LPC_WINE_STOP_DIST=~/Desktop/ada_codes/lp/lpc-build/dist/0.1.0-pub python3 -m unittest tests.test_wine_stop_all_files
"""
import ast
import os
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SH = os.path.join(ROOT, "tests", "win", "wine_stop_all.sh")
PY = os.path.join(ROOT, "tests", "win", "wine_stop_all.py")


class TestFiles(unittest.TestCase):
    def test_python_parses_and_checks_every_kind(self):
        with open(PY, encoding="utf-8") as f:
            src = f.read()
        ast.parse(src)
        for k in ("code", "creative", "mail", "spaces", "hub"):
            self.assertIn('"%s"' % k, src)
        self.assertIn("tasklist", src)                  # leftovers are judged by wine's own process list

    @unittest.skipIf(sys.platform.startswith("win") or not shutil.which("bash"), "bash script")
    def test_shell_script_is_strict_and_guarded(self):
        with open(SH, encoding="utf-8") as f:
            src = f.read()
        self.assertIn("set -euo pipefail", src)
        self.assertIn('[ "$(cd "$RUN/.." && pwd -P)" = "$CACHE" ] || exit 1', src)   # the only rm -rf is guarded
        self.assertIn("sha256", src.lower())
        self.assertEqual(subprocess.run(["bash", "-n", SH]).returncode, 0)

    @unittest.skipUnless(os.environ.get("LPC_WINE_STOP_DIST") and shutil.which("wine"), "set LPC_WINE_STOP_DIST and install wine")
    def test_run_under_wine(self):
        r = subprocess.run(["bash", SH, os.path.expanduser(os.environ["LPC_WINE_STOP_DIST"])], timeout=1200)
        self.assertEqual(r.returncode, 0, "see the results.md path printed above")


if __name__ == "__main__":
    unittest.main()
