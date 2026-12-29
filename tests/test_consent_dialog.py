"""The first-run consent dialog (e2e r1-packs-run-consent-silent-dialog-keys-none, 29 Dec 2026): lp says on stderr that it
waits for a dialog before it blocks, the dialog names the keys the run gets (--keys too), a second run never stacks a
second dialog, and naming the pack bare (not space/pack) does not skip the OK. No real dialog is shown: gui and _dialog
are stubbed."""
import argparse
import io
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import consent, runner  # noqa: E402
from lp.util import LpError  # noqa: E402


class Dialog(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.env = {k: os.environ.get(k) for k in ("LP_HOME", "LP_NO_FETCH", "LP_SPACES_PATH", "LP_MASTER_BACKEND")}
        os.environ.update(LP_HOME=self.d, LP_NO_FETCH="1", LP_MASTER_BACKEND="file")
        os.environ.pop("LP_SPACES_PATH", None)
        root = os.path.join(self.d, "spaces", "alice-tools")
        os.makedirs(os.path.join(root, "hello"))
        open(os.path.join(root, "space.yaml"), "w").write("id: alice-tools\ntitle: t\nowner: alice\n")
        open(os.path.join(root, "hello", "pack.yaml"), "w").write(
            "name: hello\nversion: 0.1.0\nsummary: says hello\nneeds:\n  env: [HELLO_KEY]\n")
        self.pdir = os.path.join(root, "hello")
        self.pd = {"name": "hello", "version": "0.1.0", "summary": "says hello", "needs": {"env": ["HELLO_KEY"]}}
        self.saved = (consent.gui, consent._dialog, sys.stderr)
        self.err = io.StringIO()
        sys.stderr = self.err
        consent.gui = lambda: True
        self.seen = []

    def tearDown(self):
        consent.gui, consent._dialog, sys.stderr = self.saved
        for k, v in self.env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.d, ignore_errors=True)

    def test_says_it_waits_and_names_the_run_keys(self):
        def dialog(text):
            self.seen.append((text, self.err.getvalue()))
            return False
        consent._dialog = dialog
        with self.assertRaises(LpError):
            consent.ensure("alice-tools/hello", self.pdir, self.pd, keys=["K1"])
        text, err_before = self.seen[0]
        self.assertIn("waiting for your OK in a dialog on screen", err_before, "said before the dialog blocks")
        self.assertIn("alice-tools/hello", err_before)
        keys_line = [x for x in text.splitlines() if x.startswith("Keys it uses")][0]
        self.assertIn("K1", keys_line)
        self.assertIn("HELLO_KEY", keys_line)

    def test_one_dialog_at_a_time(self):
        def dialog(text):
            with self.assertRaises(LpError) as e:   # a second run while this dialog is on screen
                consent.ensure("alice-tools/hello", self.pdir, self.pd)
            self.seen.append(str(e.exception))
            return False
        consent._dialog = dialog
        with self.assertRaises(LpError):
            consent.ensure("alice-tools/hello", self.pdir, self.pd)
        self.assertEqual(len(self.seen), 1, "the second run opened no dialog of its own")
        self.assertIn("already on screen", self.seen[0])
        self.assertIn("alice-tools/hello", self.seen[0])
        consent._dialog = lambda t: self.seen.append("again") or False   # the lock is gone once the dialog is answered
        with self.assertRaises(LpError) as e:
            consent.ensure("alice-tools/hello", self.pdir, self.pd)
        self.assertIn("did not allow", str(e.exception))
        self.assertEqual(self.seen[-1], "again")

    def test_bare_name_does_not_skip_the_ok(self):
        consent._dialog = lambda t: self.seen.append(t) or False
        for ref in ("hello", "alice-tools/hello", self.pdir):
            a = argparse.Namespace(argv=["--", "true"], keys="K1", pack=ref, route=None, space=None, with_=None, mock=None,
                                   inject=False)
            with self.assertRaises(LpError) as e:
                runner.cmd_run(a)
            self.assertIn("did not allow alice-tools/hello", str(e.exception), ref)
        self.assertEqual(len(self.seen), 3)
        self.assertTrue(all("K1" in t for t in self.seen))


if __name__ == "__main__":
    unittest.main()
