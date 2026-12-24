"""`lp pack use` on a pack that isn't there says so in plain words (24 Dec 2026: the old public packs were archived)."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import packs  # noqa: E402
from lp.util import LpError  # noqa: E402


class Missing(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.env = {k: os.environ.get(k) for k in ("LP_HOME", "LP_NO_FETCH", "LP_SPACES_PATH")}
        os.environ.update(LP_HOME=self.d, LP_NO_FETCH="1", LP_SPACES_PATH=os.path.join(self.d, "spaces"))

    def tearDown(self):
        for k, v in self.env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_space_and_pack(self):
        with self.assertRaises(LpError) as e:
            packs.resolve_pack("old-space/old-pack")
        self.assertIn("no pack old-space/old-pack: it isn't listed", str(e.exception))
        self.assertNotIn("space clone", str(e.exception))

    def test_bare_name(self):
        with self.assertRaises(LpError) as e:
            packs.resolve_pack("nothing-here")
        self.assertIn("no pack named 'nothing-here' on this computer", str(e.exception))


if __name__ == "__main__":
    unittest.main()
