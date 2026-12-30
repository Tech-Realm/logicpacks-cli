"""bug r4-packs-push-bad-name-401: a pack name that is not a slug is refused on this computer, before any folder is made or anything
is sent: `lp pack new ../evil` made a folder outside the current one, and push sent PUT .../packs/../../sentinel/bundle."""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from lp import scaffold, simple
from lp.util import LpError

BAD = ["../evil", "../../sentinel", "Bad Name", "x;id", "a/b", "..", ".", "-x", "x" * 64, "x" * 200, "", "UP", "a_b", "a.b"]


class PackNames(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.root = os.path.join(self.d, "here")
        os.makedirs(self.root)

    def test_pack_new_refuses_and_makes_nothing(self):
        for n in BAD:
            with self.assertRaises(LpError, msg=n) as e:
                scaffold.new_pack(self.root, n, "testing")
            self.assertIn("Nothing was created", str(e.exception))
        self.assertEqual(sorted(os.listdir(self.d)), ["here"])
        self.assertEqual(os.listdir(self.root), [])
        d = scaffold.new_pack(self.root, "ok-pack-2", "testing")
        self.assertTrue(os.path.isfile(os.path.join(d, "pack.yaml")))

    def test_push_refuses_before_copying_or_sending(self):
        home = os.path.join(self.d, "home")
        pk = os.path.join(self.d, "trav")
        os.makedirs(pk)
        sent = []
        with mock.patch.dict(os.environ, {"LP_HOME": home}), mock.patch.object(simple, "handle", lambda: "sara"), \
                mock.patch.object(simple, "_check_can_write", lambda sid, h: sent.append(("check", sid))):
            for n in ("../../sentinel", "Bad Name", "x;id"):
                with open(os.path.join(pk, "pack.yaml"), "w") as f:
                    f.write("name: %s\nversion: 0.1.0\ncategory: testing\n" % n)
                with mock.patch("lp.client.Registry") as R:
                    with self.assertRaises(LpError, msg=n) as e:
                        simple._push_rollback(pk, None, None, False, True, None)
                    self.assertEqual(R.mock_calls, [], n)
                self.assertIn("Nothing was pushed", str(e.exception))
                self.assertIn("lowercase slug", str(e.exception))
        self.assertFalse(os.path.exists(os.path.join(self.d, "sentinel")))
        spaces = os.path.join(home, "spaces")
        self.assertFalse(os.path.isdir(spaces) and os.listdir(spaces))
        tmp = os.path.join(home, "tmp")
        self.assertFalse(os.path.isdir(tmp) and os.listdir(tmp), "the push backup folder is not left behind")


if __name__ == "__main__":
    unittest.main()
