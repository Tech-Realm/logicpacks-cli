"""lp deploy ci --set-secrets: only a key that can deploy becomes the repo secret. The price of a GPU needs no SSH key of the person."""
import argparse
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from lp import deploy as D, gpu, gpurun
from lp.util import LpError


class CiKey(unittest.TestCase):
    def setUp(self):
        self.d, self.saved, self.asked, self.vault = tempfile.mkdtemp(), [], [], {}
        self.answer = (200, {"handle": "sara"})
        keep = {k: v for k, v in os.environ.items() if k not in ("LOGICPACKS_API_KEY", "LP_MACHINE", "LPD_TOKEN")}
        for p in (mock.patch.dict(os.environ, dict(keep, LPM_RUN=self.d), clear=True), mock.patch.object(D, "_vault", lambda: self.vault),
                  mock.patch.object(D, "http", self.http), mock.patch.object(D.shutil, "which", lambda n: "/bin/" + n),
                  mock.patch.object(D.subprocess, "run", self.gh), mock.patch.object(D, "_out", lambda d, text=None: d)):
            p.start()
            self.addCleanup(p.stop)

    def http(self, method, url, body=None, headers=None, raw=None, timeout=60):
        self.asked.append((method, url, headers["Authorization"][7:]))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def gh(self, cmd, input=None, **kw):
        self.saved.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def ci(self, repo=None):
        return D.cmd_ci_key(argparse.Namespace(pip=None, repo=repo, set_secrets=True), self.d, "app")

    def refused(self, *words):
        with self.assertRaises(LpError) as e:
            self.ci("me/x")
        self.assertEqual(self.saved, [])
        self.assertTrue(os.path.exists(os.path.join(self.d, ".github", "workflows", "logicpacks-deploy.yml")))
        for x in words + ("no secret was saved",):
            self.assertIn(x, str(e.exception))
        self.assertNotIn("lpk_", str(e.exception))

    def test_a_good_key_is_checked_then_saved(self):
        self.vault["LOGICPACKS_API_KEY"] = "lpk_own"
        self.assertTrue(self.ci("me/x")["secrets_set"])
        self.assertEqual(self.asked, [("GET", D.API + "/v1/me", "lpk_own")])
        self.assertEqual(self.saved, [(["gh", "secret", "set", "LOGICPACKS_API_KEY", "--repo", "me/x"], "lpk_own")])

    def test_each_refusal(self):
        self.vault["LOGICPACKS_API_KEY"] = "lpk_own"
        for code, kind, word in ((403, "ai_only", "AI key of a workspace"), (403, "inside_only", "inside its own workspace"), (403, "service_off", "switched off"),
                                 (401, "invalid_token", "not valid"), (401, "key_expired", "expired"), (403, "account_blocked", "blocked"),
                                 (403, "no_account", "logicpacks.io/m"), (429, "key_day_limit", "limit for today")):
            self.answer = (code, {"kind": kind, "error": "a sentence"})
            self.refused(word)

    def test_no_clear_yes_saves_nothing(self):
        self.vault["LOGICPACKS_API_KEY"] = "lpk_own"
        for x in ((403, {"kind": "something_new"}), (401, {}), (503, {"kind": "ai_only"}), (500, {"error": "x"}), (200, {}), (200, ["x"]), LpError("cannot reach")):
            self.answer = x
            self.refused("could not be checked")

    def test_in_a_workspace_its_ai_key_is_never_taken(self):
        os.environ.update(LP_MACHINE="box", LOGICPACKS_API_KEY="lpk_box")
        with open(os.path.join(self.d, "ai"), "w") as f:
            f.write("LOGICPACKS_API_KEY=lpk_box\nLOGICPACKS_BASE_URL=x\n")
        self.refused("only its own AI key", D.KEYS_PAGE, "gh secret set LOGICPACKS_API_KEY --repo me/x")
        self.assertEqual(self.asked, [])
        self.vault["LOGICPACKS_API_KEY"] = "lpk_own"
        self.ci()
        self.assertEqual(self.saved[0][1], "lpk_own")

    def test_no_key_at_all(self):
        self.refused("no LogicPacks key on this computer", D.KEYS_PAGE)

    def test_the_name_lp_sends_has_its_version(self):
        self.assertRegex(D.UA, r"^logicpacks-deploy/\d+\.\d+\.\d+(\.\d+)?$")


class PriceKey(unittest.TestCase):
    def test_a_new_workspace_gets_a_price(self):
        from lp import gpu_session
        with tempfile.TemporaryDirectory() as h, mock.patch.dict(os.environ, {"HOME": h, "USERPROFILE": h}), mock.patch.object(gpu_session, "_key", lambda: ("k", "ssh-ed25519 LPS")):
            os.environ.pop("LP_GPU_KEY", None)
            self.assertEqual(gpu._price_key(None), "ssh-ed25519 LPS")
            with self.assertRaises(LpError):
                gpu._price_key(os.path.join(h, "gone.pub"))       # one the person named must exist
            self.assertEqual(gpu._ssh_key(None), "ssh-ed25519 LPS")   # 1.0.37: a launch takes the same key as its price (lp's own when there is none)
            os.makedirs(os.path.join(h, ".ssh"))
            with open(os.path.join(h, ".ssh", "id_ed25519.pub"), "w") as f:
                f.write("ssh-ed25519 MINE")
            self.assertEqual(gpu._price_key(None), "ssh-ed25519 MINE")


if __name__ == "__main__":
    unittest.main()
