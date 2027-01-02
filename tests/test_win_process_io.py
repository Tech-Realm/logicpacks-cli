"""Process liveness and stdin checks that were wrong on Windows (they run on every OS).

- lp.util.pid_alive (and the lpc / share / fake lpws probes that lean on it): os.kill(pid, 0) is a probe on POSIX only. On
  Windows signal 0 is CTRL_C_EVENT: it raised SystemError ("<built-in function kill> returned a result with an error set")
  or interrupted a console group, so `lpc .` failed on a cold start.
- lp.lpc.out.fix_nul_stdin: on Windows the NUL device (stdin < NUL, subprocess.DEVNULL) says isatty() True, so lpc
  prompted and getpass waited forever on a console nobody types into (`lpc connect vast < NUL` hung).
"""
import os
import subprocess
import sys
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from lp import util  # noqa: E402
from lp.lpc import registry, share  # noqa: E402

sys.path.insert(0, os.path.join(REPO, "tests"))
from fakes import fake_lpws  # noqa: E402


def _env():
    return dict(os.environ, PYTHONPATH=REPO)


class PidAlive(unittest.TestCase):
    PROBES = (("lp.util", util.pid_alive), ("lpc registry", registry.pid_alive), ("lpc share", share.pid_alive),
              ("fake lpws", fake_lpws._alive))

    def test_self_is_alive(self):
        for name, f in self.PROBES:
            self.assertTrue(f(os.getpid()), name)

    def test_running_child_then_gone(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL)
        try:
            for name, f in self.PROBES:
                self.assertTrue(f(p.pid), name)
        finally:
            p.kill()
            p.wait(10)
        t0 = time.time()
        for name, f in self.PROBES:
            while f(p.pid) and time.time() - t0 < 5:
                time.sleep(0.05)
            self.assertFalse(f(p.pid), "%s: a process that ended is not alive" % name)

    def test_bad_pids_are_false_and_never_raise(self):
        for name, f in self.PROBES:
            for pid in (None, "", "x", 0, -1, 2 ** 31 - 2):
                self.assertFalse(f(pid), "%s(%r)" % (name, pid))

    def test_probe_does_not_touch_the_probed_process(self):
        """The Windows bug: probing sent CTRL_C_EVENT. A probed child must keep running and exit on its own terms."""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5); print('done')"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE)
        for _ in range(5):
            for _name, f in self.PROBES:
                f(p.pid)
        out, _ = p.communicate(timeout=20)
        self.assertEqual((p.returncode, out.strip()), (0, b"done"))


class NulStdin(unittest.TestCase):
    CODE = "from lp.lpc import out; out.fix_nul_stdin(); out.fix_nul_stdin(); print(out.stdin_tty(), out.interactive())"

    def test_devnull_stdin_is_not_interactive(self):
        r = subprocess.run([sys.executable, "-c", self.CODE], stdin=subprocess.DEVNULL, capture_output=True, env=_env(),
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), [b"False", b"False"])

    def test_piped_stdin_still_reads(self):
        code = "from lp.lpc import out; import sys; out.fix_nul_stdin(); print(sys.stdin.readline().strip()[::-1])"
        r = subprocess.run([sys.executable, "-c", code], input=b"abc\n", capture_output=True, env=_env(), timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, b"cba"), r.stderr)

    def test_confirm_without_tty_needs_yes(self):
        """`lpc mail remove` with stdin from NUL: needs_confirm (exit 5), not a silent 'yes' read from NUL."""
        code = ("from lp.lpc import out; out.fix_nul_stdin()\n"
                "try:\n    out.confirm('remove it?')\nexcept out.Fail as e:\n    print(e.code)\n")
        r = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True, env=_env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), b"needs_confirm", r.stdout)


if __name__ == "__main__":
    unittest.main()
