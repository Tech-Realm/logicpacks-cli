"""A workspace gets a new token while lp runs: lp reads it once after a 401 and goes on, only there and only for the workspace's own token."""
import os
import tempfile
import unittest
from unittest import mock

from lp import deploy as D, util
from lp.machine import hosted
from lp.util import LpError


class NewToken(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.mkdtemp()
        self.write("export LPD_TOKEN=lpd_new\nexport LP_MACHINE=box\n")
        self.seen = []
        keep = {k: v for k, v in os.environ.items() if k not in ("LOGICPACKS_DEPLOY_TOKEN", "LOGICPACKS_API_KEY")}
        for p in (mock.patch.dict(os.environ, dict(keep, LP_MACHINE="box", LPD_TOKEN="lpd_old", LPM_RUN=self.run_dir), clear=True),
                  mock.patch.object(D, "secret", lambda name, envs: next((os.environ[e] for e in envs if os.environ.get(e)), None)),
                  mock.patch.object(util, "cached", lambda k, ttl, fn: fn()), mock.patch.object(D, "http", self.http)):
            p.start()
            self.addCleanup(p.stop)

    def write(self, text):
        with open(os.path.join(self.run_dir, "env"), "w") as f:
            f.write(text)

    def http(self, method, url, body=None, headers=None, raw=None, timeout=60):
        t = headers["Authorization"][7:]
        self.seen.append((t, raw))
        return (200, {"ok": True}) if t == "lpd_new" else (401, {"error": "ended"})

    def tokens(self):
        return [t for t, _ in self.seen]

    def test_goes_on_with_the_new_one(self):
        self.assertEqual(D.lpd("POST", "/v1/apps/a/deploy", raw=b"files"), {"ok": True})
        self.assertEqual(self.seen, [("lpd_old", b"files"), ("lpd_new", b"files")])
        D.lpd("GET", "/v1/apps")
        self.assertEqual(self.tokens(), ["lpd_old", "lpd_new", "lpd_new"])       # from then on it is the one in use

    def test_whoami_and_workspaces_too(self):
        for call in (D.me, lambda: hosted.call("GET")):
            os.environ["LPD_TOKEN"] = "lpd_old"
            self.assertEqual(call(), {"ok": True})

    def refused(self, call, tokens):
        self.seen = []
        with self.assertRaises(LpError):
            call()
        self.assertEqual(self.tokens(), tokens)

    def test_asked_once_and_only_for_the_workspaces_own(self):
        get = lambda: D.lpd("GET", "/v1/me")
        self.refused(lambda: D.lpd("GET", "/v1/me", token="lpd_given"), ["lpd_given"])
        with mock.patch.object(D, "lpd_token", lambda: "lpd_from_vault"):
            self.refused(get, ["lpd_from_vault"])
        self.write("export LPD_TOKEN=lpd_old\n")
        self.refused(get, ["lpd_old"])
        self.write("export LPD_TOKEN=lpd_other\n")
        self.refused(get, ["lpd_old", "lpd_other"])
        os.remove(os.path.join(self.run_dir, "env"))
        os.environ["LPD_TOKEN"] = "lpd_old"
        self.refused(get, ["lpd_old"])
        self.write("export LPD_TOKEN=lpd_new\n")
        os.environ.pop("LP_MACHINE")                    # a person's computer, or CI
        self.refused(get, ["lpd_old"])


if __name__ == "__main__":
    unittest.main()
