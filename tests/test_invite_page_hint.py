"""e2e r1 (packs invite accept refused, page open): when the registry keeps an invite answer or the browser door for the space page,
lp names the person's own space page (logicpacks.io/u/<handle>), never only the command that was just refused."""
import argparse
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import client, identity, simple, util  # noqa: E402
from lp.util import LpError  # noqa: E402

OLD = "This lp sign-in can't change your account, so nothing was changed. Do it on your account page: https://logicpacks.io/access"
NEW = ("This lp sign-in can't change who sees your packs, so nothing was changed. Do it on your space page, signed in "
       "(Google, an emailed code or a passkey): https://logicpacks.io/u/gw_k")


def refuse(text, kind="launcher_only"):
    def request(self, method, path, body=None, params=None, auth=True, **kw):
        e = LpError(text)
        if kind:
            e.kind = kind
        raise e
    return request


class PageHint(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lp-hint-")
        self.old_home, os.environ["LP_HOME"] = os.environ.get("LP_HOME"), self.home
        util.save_config({"handle": "gw_k"})
        self.saved = client.Registry.request

    def tearDown(self):
        client.Registry.request = self.saved
        if self.old_home is None:
            os.environ.pop("LP_HOME", None)
        else:
            os.environ["LP_HOME"] = self.old_home
        shutil.rmtree(self.home, ignore_errors=True)

    def err(self, fn, a):
        with self.assertRaises(LpError) as e:
            fn(a)
        return str(e.exception)

    def test_a_refused_invite_answer_names_the_space_page(self):
        client.Registry.request = refuse(OLD)
        for act in ("accept", "reject"):
            msg = self.err(simple.cmd_invite, argparse.Namespace(action=act, id="i_ffa6e1474f", json=False))
            self.assertTrue(msg.startswith(OLD), msg)
            self.assertIn("You can %s invite i_ffa6e1474f on your space page, signed in: https://logicpacks.io/u/gw_k" % act, msg)

    def test_a_registry_that_names_the_page_is_shown_as_it_is(self):
        client.Registry.request = refuse(NEW)
        self.assertEqual(self.err(simple.cmd_invite, argparse.Namespace(action="accept", id="i_ffa6e1474f", json=False)), NEW)
        self.assertEqual(self.err(identity.cmd_space_web, argparse.Namespace(json=False)), NEW)

    def test_other_errors_are_untouched(self):
        client.Registry.request = refuse("registry POST /v1/invites/i_ffa6e1474f/accept: 404 no such invite", kind=None)
        self.assertNotIn("/u/", self.err(simple.cmd_invite, argparse.Namespace(action="accept", id="i_ffa6e1474f", json=False)))

    def test_space_web_with_a_browser_sign_in_names_the_page(self):
        client.Registry.request = refuse(OLD)
        msg = self.err(identity.cmd_space_web, argparse.Namespace(json=False))
        self.assertIn("https://logicpacks.io/u/gw_k", msg)
        self.assertNotIn("/access", msg)


if __name__ == "__main__":
    unittest.main()
