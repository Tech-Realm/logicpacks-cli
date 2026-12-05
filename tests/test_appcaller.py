"""LP_AS_USER=1 counts as the person only when the direct parent is the running, signed LogicPacks app."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE = "from lp import appcaller; %s print(appcaller.from_signed_app())"


def run(code, env):
    return subprocess.run([sys.executable, "-c", CODE % code], env=env, cwd=ROOT, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout.strip()


class AppCaller(unittest.TestCase):
    def test_env_alone_is_not_enough(self):
        env = dict(os.environ, LP_AS_USER="1")
        self.assertEqual(run("", env), "False", "an agent setting LP_AS_USER=1 is still an agent")
        self.assertEqual(run("", dict(os.environ, LP_AS_USER="")), "False")

    @unittest.skipUnless(sys.platform == "darwin", "macOS code signing")
    def test_signed_parent_check_works(self):
        # the same live-pid signature check, pointed at a requirement our (Apple-signed) parent shell meets
        env = dict(os.environ, LP_AS_USER="1", PYTHONPATH=ROOT)
        p = subprocess.run(["/bin/sh", "-c", "%s -c '%s'; true" % (sys.executable, CODE % 'appcaller.REQ = "anchor apple";')],
                           env=env, cwd=ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(p.stdout.strip(), "True")


if __name__ == "__main__":
    unittest.main()
