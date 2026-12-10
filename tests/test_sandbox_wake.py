"""sandbox provider: a sleeping sandbox VM wakes on the first ssh (about 30 s); available() waits up to 90 s for it."""
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp.machine.providers import sandbox  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


def provider():
    p = sandbox.SandboxProvider.__new__(sandbox.SandboxProvider)   # no store/config on disk
    p.host_conn = lambda: {"host": "10.0.0.5", "user": "ubuntu", "jump": None}
    return p


class Wake(unittest.TestCase):
    def run_with(self, up_after):
        """ssh succeeds once up_after (simulated) seconds have passed; each attempt costs its timeout when it fails."""
        clock = Clock()
        start = clock.t
        calls = []

        def ok(c, timeout=25):
            calls.append(timeout)
            if clock.t - start >= up_after:
                return True
            clock.t += timeout
            return clock.t - start >= up_after   # the attempt that spans the wake-up succeeds

        err = io.StringIO()
        with mock.patch.object(sandbox.sshx, "ok", ok), mock.patch.object(sandbox.time, "monotonic", clock.monotonic), \
                mock.patch.object(sandbox.time, "sleep", clock.sleep), contextlib.redirect_stderr(err):
            res = provider().available()
        return res, err.getvalue(), clock.t - start, calls

    def test_awake_sandbox_answers_without_a_message(self):
        res, err, took, calls = self.run_with(0)
        self.assertEqual(res, (True, ""))
        self.assertEqual(err, "")
        self.assertEqual(len(calls), 1)

    def test_cold_sandbox_32s_is_reachable(self):
        res, err, took, _ = self.run_with(32)
        self.assertEqual(res, (True, ""))
        self.assertIn("waking the sandbox", err)
        self.assertLess(took, 90)

    def test_gives_up_after_the_wake_window(self):
        res, err, took, _ = self.run_with(10 ** 6)
        self.assertFalse(res[0])
        self.assertIn("unreachable", res[1])
        self.assertIn("90 s", res[1])
        self.assertGreaterEqual(took, sandbox.WAKE_WAIT)
        self.assertLess(took, sandbox.WAKE_WAIT + 60)

    def test_wait_is_90_seconds(self):
        self.assertEqual(sandbox.WAKE_WAIT, 90)


if __name__ == "__main__":
    unittest.main()
