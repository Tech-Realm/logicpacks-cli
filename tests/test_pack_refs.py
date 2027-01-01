"""Every way lp names a pack reaches the same pack (29 Dec 2026, e2e r1-packs-push-handle-ref-unusable and
r1-packs-key-packs-scope-raw-ref-match): `lp push` prints @handle/pack, and that, handle/pack, space/pack, the bare
name and the folder path all resolve to <handle>-packs/pack; a key's --packs scope matches the pack however it is named."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import packs  # noqa: E402
from lp.util import LpError  # noqa: E402


def _pack(spaces, space, name):
    root = os.path.join(spaces, space)
    os.makedirs(os.path.join(root, name), exist_ok=True)
    with open(os.path.join(root, "space.yaml"), "w") as f:
        f.write("id: %s\ntitle: %s\n" % (space, space))
    with open(os.path.join(root, name, "pack.yaml"), "w") as f:
        f.write("name: %s\nversion: 0.1.0\nsummary: t\n" % name)
    return os.path.join(root, name)


class Home(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.env = {k: os.environ.get(k) for k in ("LP_HOME", "LP_NO_FETCH", "LP_SPACES_PATH")}
        self.spaces = os.path.join(self.d, "spaces")
        os.environ.update(LP_HOME=self.d, LP_NO_FETCH="1", LP_SPACES_PATH=self.spaces)
        with open(os.path.join(self.d, "config.json"), "w") as f:
            json.dump({"handle": "lpqa_98"}, f)
        self.p = _pack(self.spaces, "lpqa-98-packs", "qa-hunt-pack")

    def tearDown(self):
        for k, v in self.env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


class HandleRefs(Home):
    def test_push_ref_and_its_spellings(self):
        for ref in ("@lpqa_98/qa-hunt-pack", "@lpqa-98/qa-hunt-pack", "lpqa_98/qa-hunt-pack", "@lpqa_98/packs/qa-hunt-pack",
                    "lpqa-98-packs/qa-hunt-pack", "qa-hunt-pack", self.p):
            self.assertEqual(os.path.realpath(packs.resolve_pack(ref)), os.path.realpath(self.p), ref)

    def test_own_missing_pack_is_not_called_unshared(self):
        for ref in ("@lpqa_98/nope", "lpqa-98-packs/nope"):
            with self.assertRaises(LpError) as e:
                packs.resolve_pack(ref)
            self.assertNotIn("shared with you", str(e.exception), ref)
            self.assertIn("lpqa-98-packs/nope", str(e.exception), ref)

    def test_someone_elses_missing_pack(self):
        with self.assertRaises(LpError) as e:
            packs.resolve_pack("@someone/nope")
        self.assertIn("no pack @someone/nope (someone-packs/nope): it isn't listed, or isn't shared with you", str(e.exception))


class _St:
    def check_rate(self, name, limit):
        return True


class KeyScope(Home):
    """lp keyd's --packs check (local_policy_ok): one pack, every name for it."""

    def ok(self, scope, pack):
        from lp import keyd
        return keyd.local_policy_ok(_St(), "QAH", {"hosts": ["httpbin.org"], "packs": scope}, "httpbin.org", pack) is True

    def test_every_name_of_the_pack_matches_every_scope_form(self):
        for scope in ("qa-hunt-pack", "lpqa-98-packs/qa-hunt-pack", "@lpqa_98/qa-hunt-pack", self.p):
            for pack in ("qa-hunt-pack", "lpqa-98-packs/qa-hunt-pack", "@lpqa_98/qa-hunt-pack", self.p):
                self.assertTrue(self.ok([scope], pack), "scope %s, run --pack %s" % (scope, pack))
        from lp import packs as pk   # what lp run hands keyd: one id for the pack, however it was typed
        for ref in ("qa-hunt-pack", "@lpqa_98/qa-hunt-pack", self.p):
            self.assertEqual(pk.pack_id(pk.resolve_pack(ref)), "lpqa-98-packs/qa-hunt-pack")

    def test_other_packs_and_no_pack_are_refused(self):
        other = _pack(self.spaces, "other-packs", "qa-hunt-pack")   # same name, someone else's space
        for scope in ("lpqa-98-packs/qa-hunt-pack", "@lpqa_98/qa-hunt-pack", self.p):
            self.assertFalse(self.ok([scope], "other-packs/qa-hunt-pack"), scope)
            self.assertFalse(self.ok([scope], other), scope)
            self.assertFalse(self.ok([scope], None), scope)
            self.assertTrue(self.ok([scope], self.p), scope)
        # a bare name with two local packs of that name is no longer one pack: refused for both (name it space/pack)
        self.assertFalse(self.ok(["qa-hunt-pack"], "other-packs/qa-hunt-pack"))

    def test_key_add_stores_the_resolved_pack(self):
        from lp import keycmds
        self.assertEqual(keycmds.scope_packs("qa-hunt-pack, @lpqa_98/qa-hunt-pack,%s" % self.p),
                         ["lpqa-98-packs/qa-hunt-pack"])
        _pack(self.spaces, "other-packs", "qa-hunt-pack")
        with self.assertRaises(LpError) as e:   # ambiguous now: say so instead of storing a name that could mean either
            keycmds.scope_packs("qa-hunt-pack")
        self.assertIn("space/pack", str(e.exception))
        self.assertEqual(keycmds.scope_packs("someone-packs/x"), ["someone-packs/x"], "a pack not here yet is kept as named")


if __name__ == "__main__":
    unittest.main()
