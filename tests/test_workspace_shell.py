"""What lp really hands to ssh (and to other programs): the exact arguments, the piped input and the exit code.

`lp workspace ssh` once sent its own name to the workspace as a command ("w o r k s p a c e"), so `w` ran there and the exit
code was 0. Every case here goes through the whole command line, because the fault was between the parser and ssh."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The stand-in for the started program: notes its arguments, then a real child reads the inherited stdin and ends with code 7.
CODE = """
import json, os, subprocess, sys
real = subprocess.call
def call(argv, **kw):
    print("ARGV " + json.dumps(argv)); sys.stdout.flush()
    return real([sys.executable, "-c", "import sys; print('STDIN ' + repr(sys.stdin.read())); sys.exit(7)"])
def execvp(prog, argv):
    sys.exit(call(argv))
from lp import cli, sshcmd
from lp.machine import core, hosted
hosted.key_paths = lambda: ("k", "k.pub")
sshcmd.shutil.which = lambda name, *a, **k: name
core.exec_ = lambda id, cmd, **kw: call(["exec", id, cmd])
subprocess.call, os.execvp = call, execvp
sys.exit(cli.main(sys.argv[1:]))
"""


class HandOver(unittest.TestCase):
    def lp(self, *args, stdin=""):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, HOME=d, USERPROFILE=d, LP_HOME=os.path.join(d, "lp"), LP_NO_NOTICES="1", LP_NO_UPDATE_CHECK="1", PYTHONPATH=ROOT)
            env.pop("LP_MACHINE", None)
            p = subprocess.run([sys.executable, "-c", CODE] + list(args), env=env, input=stdin, capture_output=True, text=True, timeout=60)
        argv = [json.loads(x[5:]) for x in p.stdout.splitlines() if x.startswith("ARGV ")]
        return p, argv[0] if argv else None

    def after_host(self, argv, name):
        host = [i for i, x in enumerate(argv) if x.endswith("m.logicpacks.io")]
        self.assertEqual(len(host), 1, argv)
        self.assertEqual(argv[host[0]], (name + "@" if name else "") + "m.logicpacks.io")
        return argv[host[0] + 1:]

    def test_workspace_ssh_sends_no_command(self):
        for word in ("workspace", "machine"):
            for name in ("calm-otter", None):
                p, argv = self.lp(word, "ssh", *([name] if name else []))
                self.assertIsNotNone(argv, p.stderr[-500:])
                self.assertEqual(self.after_host(argv, name), [], (word, name))

    def test_piped_commands_and_exit_code_pass_through(self):
        p, argv = self.lp("workspace", "ssh", "calm-otter", stdin="echo MARK\nexit 7\n")
        self.assertEqual(self.after_host(argv, "calm-otter"), [])
        self.assertIn("STDIN " + repr("echo MARK\nexit 7\n"), p.stdout.splitlines())
        self.assertEqual(p.returncode, 7)

    def test_workspace_ssh_with_a_command_is_refused_not_changed(self):
        p, argv = self.lp("workspace", "ssh", "calm-otter", "ls")
        self.assertIsNone(argv)
        self.assertEqual(p.returncode, 2)
        self.assertIn("unrecognized arguments: ls", p.stderr)

    def test_lp_ssh(self):
        for args, want in (((), []), (("ls", "-la"), ["ls", "-la"])):
            p, argv = self.lp("ssh", "calm-otter", *args, stdin="echo MARK\n")
            self.assertIsNotNone(argv, p.stderr[-500:])
            self.assertEqual(self.after_host(argv, "calm-otter"), want)
            self.assertIn("STDIN " + repr("echo MARK\n"), p.stdout.splitlines())
            self.assertEqual(p.returncode, 7)

    def test_machine_exec_and_run(self):
        p, argv = self.lp("machine", "exec", "m1", "--", "ls", "a b")
        self.assertEqual((argv, p.returncode), (["exec", "m1", "ls 'a b'"], 7), p.stderr[-500:])
        p, argv = self.lp("machine", "exec", "m1")
        self.assertIsNone(argv)      # no command: an error, not the word "machine"
        self.assertNotEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
