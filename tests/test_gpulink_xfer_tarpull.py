"""xfer.pull(..., only=, prefer="tar") on a real rsync-capable fake box (the ssh fake of test_gpulink_xfer): a few small
event pulls go as one tar exec with the same staging and gates. Owner: M17-watch."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import test_gpulink_xfer as tx  # noqa: E402  (module only: its TestCases are not collected here)
from lp.gpurent.link import xfer  # noqa: E402

D = "~/" + tx.WEIRD_DIR


@unittest.skipUnless(tx.HAVE_RSYNC, "needs rsync >= 3 on this machine")
class PreferTarPull(tx.Base, unittest.TestCase):
    """pull(only=..., prefer="tar"): one ssh exec, the same gates as the tar path."""
    RSYNC = tx.RsyncBoth.RSYNC

    def test_one_exec_and_the_gates(self):
        self.assertTrue(self.push_all().ok)
        self.put(self.rdir(), "a.txt", b"box edit\n")
        self.put(self.rdir(), ".env", b"API_KEY=sk-box-abcdefghijklmnopqrstuvwxyz012345\n")   # lp-scan: allow (made-up test value)
        self.put(self.rdir(), "sub dir/b c.txt", b"box too\n")
        n = len(self.calls())
        res = xfer.pull(self.r, self.local, D, only=["a.txt", ".env", "gone.txt", "../outside.txt"], prefer="tar")
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.method, "tar")
        self.assertEqual(len(self.calls()) - n, 1)                     # one session: the tar exec
        self.assertEqual(self.get(self.local, "a.txt"), b"box edit\n")
        self.assertEqual(self.get(self.local, ".env"), tx.LOCAL_ONLY[".env"])   # the secret gate held
        self.assertEqual(self.get(self.local, "sub dir/b c.txt"), b"spaces\n")  # not asked for
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "local", "outside.txt")))
        self.assertEqual(res.changed, ["a.txt"])


def load_tests(loader, tests, pattern):
    """only the tests written here (tx.Base's shared xfer tests already run in test_gpulink_xfer)."""
    suite = unittest.TestSuite()
    for name in sorted(n for n in PreferTarPull.__dict__ if n.startswith("test_")):
        suite.addTest(PreferTarPull(name))
    return suite


if __name__ == "__main__":
    unittest.main()
