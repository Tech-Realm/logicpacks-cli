"""pip/pipx install only `logicpacks`; on macOS /usr/bin/lp is the printer command. lp told such people to run
`lp login --finish`, `lp deploy` and printed "usage: lp" (E2E r1, 28 Dec). Run as `logicpacks` where `lp` is not LogicPacks,
every command to type says `logicpacks`; anywhere `lp` is LogicPacks nothing changes."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import util  # noqa: E402


class CmdName(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpcmd-")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        util._CMD_NAME.clear()

    def put(self, name, body):
        f = os.path.join(self.bin, name)
        with open(f, "w") as fh:
            fh.write(body)
        os.chmod(f, 0o755)
        return f

    def name(self, argv0, env=None):
        util._CMD_NAME.clear()
        e = {"PATH": self.bin, "LP_HOME": self.home}
        e.update(env or {})
        with mock.patch.object(sys, "argv", [argv0]), mock.patch.dict(os.environ, e):
            if "LP_CMD_NAME" not in e:
                os.environ.pop("LP_CMD_NAME", None)
            return util.cmd_name()

    @unittest.skipIf(os.name == "nt", "POSIX: fake `lp` / `logicpacks` are #! scripts with no extension (Windows finds lp.cmd/lp.exe)")
    def test_which_name(self):
        self.assertEqual(self.name("/opt/venv/bin/logicpacks"), "logicpacks")       # no lp at all
        self.put("lp", "#!/bin/sh\necho 'lp: Error - unable to access'\n")                  # the printer
        self.assertEqual(self.name("/opt/venv/bin/logicpacks"), "logicpacks")
        self.assertEqual(self.name("/x/lp.pyz"), "lp")                                      # run as lp / lp.pyz / python -m lp
        self.assertEqual(self.name("/x/lp/__main__.py"), "lp")
        self.put("lp", "#!/bin/sh\nexec python3 \"$HOME/.logicpacks/bin/lp.pyz\" \"$@\"\n")   # the curl installer's wrapper
        self.assertEqual(self.name("/opt/venv/bin/logicpacks"), "lp")
        self.assertEqual(self.name("/opt/venv/bin/logicpacks", {"LP_CMD_NAME": "logicpacks"}), "logicpacks")

    def test_say_cmd(self):
        util._CMD_NAME[:] = ["logicpacks"]
        self.assertEqual(util.say_cmd("then run `lp login --finish`. Next: `lp deploy`\nusage: lp login [-h]\n"),
                         "then run `logicpacks login --finish`. Next: `logicpacks deploy`\nusage: logicpacks login [-h]\n")
        self.assertEqual(util.say_cmd("lp.pyz, help/lp x, clip art"), "lp.pyz, help/lp x, clip art")
        util._CMD_NAME[:] = ["lp"]
        self.assertEqual(util.say_cmd("run `lp login`"), "run `lp login`")

    @unittest.skipIf(os.name == "nt", "POSIX: fake `lp` / `logicpacks` are #! scripts with no extension (Windows finds lp.cmd/lp.exe)")
    def test_installed_as_logicpacks_with_the_printer_first(self):
        self.put("lp", "#!/bin/sh\necho 'lp: Error - unable to access'\nexit 1\n")
        exe = self.put("logicpacks", "#!%s\nimport sys\nsys.path.insert(0, %r)\nfrom lp.cli import main\nsys.exit(main())\n" % (sys.executable, ROOT))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LOGICPACKS_", "LP_"))}
        env.update(PATH=self.bin + os.pathsep + "/usr/bin:/bin", LP_HOME=self.home, LP_NO_UPDATE_CHECK="1", LP_NO_NOTICES="1",
                   LP_MACHINE_AI=os.path.join(self.tmp, "none"))
        r = subprocess.run([exe, "login", "--help"], capture_output=True, text=True, env=env, timeout=60)
        self.assertIn("usage: logicpacks login", r.stdout)
        r = subprocess.run([exe, "ai", "check"], capture_output=True, text=True, env=env, timeout=60)
        self.assertIn("`logicpacks login`", r.stderr)
        self.assertNotIn("`lp ", r.stderr)
        self.assertTrue(r.stderr.startswith("logicpacks: "), r.stderr)


if __name__ == "__main__":
    unittest.main()
