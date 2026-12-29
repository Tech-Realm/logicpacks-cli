"""r2-packs-default-space-id-squatting (lp side): when another account took <handle>-packs before the registry kept those ids
(e.g. ada-packs on the live registry), the owner's plain `lp push` no longer dies with "409 ... pick another id" on a space
they never chose: it pushes to <handle>-packs-<4 hex>, says so once, and keeps using it."""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import Registry, User  # noqa: E402


class PushDefaultTaken(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lp-pdt-")
        self.reg = Registry()
        # the squat, as it exists on the live registry: a row owned by someone else (made before ids were kept)
        self.reg.reg.q("insert into spaces(id, owner, title, category, visibility, requested, description, repo, env, packs, updated)"
                       " values(?,?,?,?,?,?,?,?,?,?,?)", ("lpqa-r2pd-packs", "lpqa_squat", "x", "general", "private", "private",
                                                         None, None, "[]", "[]", 0))
        self.u = User("lpqa_r2pd", self.reg.url, self.base)
        self.u.env["LP_NO_NOTICES"] = "1"
        self.u.lp("login", "--handle", "lpqa_r2pd")

    def tearDown(self):
        self.u.stop()
        self.reg.close()
        shutil.rmtree(self.base, ignore_errors=True)

    def folder(self, name, text):
        d = os.path.join(self.base, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "README.md"), "w") as f:
            f.write("# %s\n\n%s\n" % (name, text))
        return d

    def test_first_push_falls_back_and_sticks(self):
        alt = "lpqa-r2pd-packs-" + hashlib.sha256(b"lpqa_r2pd").hexdigest()[:4]
        p = self.u.lp("push", self.folder("zz", "Prints hello for the squat test."), "--json", check=False)
        self.assertNotIn("pick another id", p.stdout + p.stderr)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout)["space"], alt)
        self.assertIn("lpqa-r2pd-packs is held by another account", p.stderr)
        self.assertIn(alt, p.stderr)
        row = self.reg.reg.q("select owner from spaces where id=?", (alt,), one=True)
        self.assertEqual(row and row["owner"], "lpqa_r2pd")
        self.assertEqual(self.reg.reg.q("select owner from spaces where id=?", ("lpqa-r2pd-packs",), one=True)["owner"], "lpqa_squat")
        self.assertFalse(os.path.exists(os.path.join(self.u.home, "spaces", "lpqa-r2pd-packs")), "no local copy of the squat")
        p2 = self.u.lp("push", self.folder("yy", "Second pack goes to the same place."), "--json")
        self.assertEqual(json.loads(p2.stdout)["space"], alt)
        self.assertNotIn("held by another account", p2.stderr, "said once")
        self.u.lp("pack", "use", alt + "/yy")


if __name__ == "__main__":
    unittest.main()
