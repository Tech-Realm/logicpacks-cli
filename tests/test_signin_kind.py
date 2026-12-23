"""`lp whoami --json` names the sign-in that lp deploy and lp gpu really use, and never its value."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import deploy, lplogin  # noqa: E402

NAMES = ("LP_MACHINE", "LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN", "LOGICPACKS_API_KEY")


class SigninKind(unittest.TestCase):
    def check(self, env, stored, want):
        """want: (kind, from, the token lpd_token() must pick). Both must always agree."""
        with tempfile.TemporaryDirectory() as d:
            own = os.path.join(d, "env")
            with open(own, "w") as f:
                f.write("export LPD_TOKEN='tok-workspace'\nexport LP_MACHINE='warm-otter'\n")
            clean = {k: v for k, v in os.environ.items() if k not in NAMES}
            with mock.patch.dict(os.environ, dict(clean, LP_HOME=d, **env), clear=True), \
                    mock.patch.object(deploy, "_vault", return_value=mock.Mock(get=stored.get)):
                k = deploy.signin_kind(own)
                self.assertEqual((k["kind"], k["from"]), want[:2])
                if want[2]:
                    self.assertEqual(deploy.lpd_token(), want[2])
                else:
                    self.assertRaises(deploy.LpError, deploy.lpd_token)
                said = json.dumps(lplogin.account(check=False))
                self.assertNotIn("tok-", said)
                self.assertIn("signin", json.loads(said))

    def test_the_order_is_the_one_lp_uses(self):
        ws = {"LP_MACHINE": "warm-otter", "LPD_TOKEN": "tok-workspace"}
        self.check(ws, {}, ("workspace", "env LPD_TOKEN", "tok-workspace"))
        self.check(ws, {"LPD_TOKEN": "tok-person"}, ("token", "vault LPD_TOKEN", "tok-person"))            # made inside the workspace: it wins
        self.check(dict(ws, LPD_TOKEN="tok-other"), {}, ("token", "env LPD_TOKEN", "tok-other"))            # set for one command: not the workspace's own
        self.check(ws, {"LOGICPACKS_API_KEY": "tok-key"}, ("workspace", "env LPD_TOKEN", "tok-workspace"))
        self.check({"LPD_TOKEN": "tok-ci"}, {"LPD_TOKEN": "tok-person"}, ("token", "env LPD_TOKEN", "tok-ci"))
        self.check({"LOGICPACKS_DEPLOY_TOKEN": "tok-ci"}, {}, ("token", "env LOGICPACKS_DEPLOY_TOKEN", "tok-ci"))
        self.check({}, {"LPD_TOKEN": "tok-person", "LOGICPACKS_API_KEY": "tok-key"}, ("token", "vault LPD_TOKEN", "tok-person"))
        self.check({"LOGICPACKS_API_KEY": "tok-env"}, {"LOGICPACKS_API_KEY": "tok-key"}, ("key", "env LOGICPACKS_API_KEY", "tok-env"))
        self.check({}, {"LOGICPACKS_API_KEY": "tok-key"}, ("key", "vault LOGICPACKS_API_KEY", "tok-key"))
        self.check({}, {}, (None, None, None))


if __name__ == "__main__":
    unittest.main()
