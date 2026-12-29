"""r2-packs-push-follows-symlinks: `lp push` never follows symlinks. A link to a file or a folder outside the pack (or inside it)
is left out of the upload and of the local space copy, with a warning naming it; the pack's own files still go up."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import Registry, User  # noqa: E402

MARKER = "outside-file-content-r2"


@unittest.skipIf(os.name == "nt", "symlinks need admin rights on Windows")
class PushSkipsSymlinks(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lp-sym-")
        self.reg = Registry()
        self.u = User("lpqa_sym", self.reg.url, self.base)
        self.u.env["LP_NO_NOTICES"] = "1"
        self.u.lp("login", "--handle", "lpqa_sym")
        out = os.path.join(self.base, "outside")
        os.makedirs(os.path.join(out, "deep"))
        for rel in ("private.txt", "deep/creds.txt"):
            with open(os.path.join(out, rel), "w") as f:
                f.write(MARKER + "\n")
        self.d = os.path.join(self.base, "sym1")
        os.makedirs(os.path.join(self.d, "code"))
        with open(os.path.join(self.d, "README.md"), "w") as f:
            f.write("# sym1\n\nPrints hello; used to check that links are never uploaded.\n")
        with open(os.path.join(self.d, "code", "hello.py"), "w") as f:
            f.write("print('hello')\n")
        os.symlink("../outside/private.txt", os.path.join(self.d, "link.txt"))
        os.symlink("../outside", os.path.join(self.d, "linkdir"))
        os.symlink(os.path.join(out, "private.txt"), os.path.join(self.d, "code", "abs.txt"))
        os.symlink("README.md", os.path.join(self.d, "inside.md"))

    def tearDown(self):
        self.u.stop()
        self.reg.close()
        shutil.rmtree(self.base, ignore_errors=True)

    def test_push_leaves_links_out(self):
        p = self.u.lp("push", self.d, "--json", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        r = json.loads(p.stdout)
        rows = self.reg.reg.q("select files from bundles where space=? and pack=?", (r["space"], r["name"]))
        self.assertEqual(len(rows), 1)
        files = json.loads(rows[0]["files"])
        paths = sorted(f["path"] for f in files)
        self.assertNotIn(MARKER, rows[0]["files"], "content from outside the pack folder was uploaded")
        for bad in ("link.txt", "linkdir/private.txt", "linkdir/deep/creds.txt", "code/abs.txt", "inside.md"):
            self.assertNotIn(bad, paths)
        self.assertIn("README.md", paths)
        self.assertIn("code/hello.py", paths)
        self.assertIn("left out 4 symlinks", p.stderr)
        for name in ("link.txt", "linkdir", "code/abs.txt", "inside.md"):
            self.assertIn(name, p.stderr)
        local = r["path"]
        for name in ("link.txt", "linkdir", "code/abs.txt", "inside.md"):
            self.assertFalse(os.path.lexists(os.path.join(local, name)), "local space copy holds " + name)
        for dd, _, fs in os.walk(local):
            for f in fs:
                with open(os.path.join(dd, f), "rb") as fh:
                    self.assertNotIn(MARKER.encode(), fh.read(), os.path.join(dd, f))


if __name__ == "__main__":
    unittest.main()
