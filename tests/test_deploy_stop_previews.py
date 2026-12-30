"""lp deploy stop, the kill switch, stops the app's previews too (r3-deploy-stop-leaves-previews-running). A server that does it
itself says so (previews_stopped); against one that stops only production, lp stops each running preview and names any it could
not stop. --branch stops that one only. Fake LogicPacks Deploy; no network."""
import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-stop-"))
from lp import deploy as D  # noqa: E402
from lp.util import LpError  # noqa: E402

DEPS = [{"branch": "main", "state": "running", "release": 3, "url": "https://r3vf"}, {"branch": "feat-x", "state": "running", "release": 1, "url": "u"},
        {"branch": "feat-y", "state": "sleeping", "release": 1, "url": "u"}, {"branch": "old", "state": "stopped", "release": 1, "url": "u"}]


class Stop(unittest.TestCase):
    def go(self, new_server=False, fail=(), **opts):
        self.log = []

        def lpd(method, path, *a, **k):
            self.log.append((method, path))
            if method == "GET":
                return {"deployments": DEPS}
            br = path.split("branch=")[-1]
            if br in fail:
                raise LpError("LogicPacks Deploy: no")
            d = {"ok": True, "branch": br, "state": "stopped"}
            if new_server and br == "main":
                d.update(previews_stopped=["feat-x", "feat-y"], note="Previews stopped too: feat-x, feat-y.")
            return d
        a = argparse.Namespace(**dict({"app": "r3vf", "branch": None, "dcmd": "stop", "path": "."}, **opts))
        out = io.StringIO()
        with mock.patch.object(D, "_app_for", return_value="r3vf"), mock.patch.object(D, "lpd", side_effect=lpd), \
                mock.patch.dict(D.OUT, json=False), contextlib.redirect_stdout(out):
            rc = D.cmd_stop_start(a)
        return rc, out.getvalue()

    def test_an_old_server_gets_each_preview_stopped_by_lp(self):
        rc, out = self.go()
        self.assertEqual(rc, 0)
        posts = [p for m, p in self.log if m == "POST"]
        self.assertEqual(posts, ["/v1/apps/r3vf/stop?branch=main", "/v1/apps/r3vf/stop?branch=feat-x", "/v1/apps/r3vf/stop?branch=feat-y"])
        self.assertIn("main: stopped", out)
        self.assertIn("previews stopped too: feat-x, feat-y", out)

    def test_a_preview_that_does_not_stop_is_named(self):
        rc, out = self.go(fail=("feat-y",))
        self.assertIn("previews stopped too: feat-x", out)
        self.assertIn("still running, NOT stopped: feat-y", out)

    def test_a_server_that_stops_them_itself_is_believed(self):
        rc, out = self.go(new_server=True)
        self.assertEqual([p for m, p in self.log], ["/v1/apps/r3vf/stop?branch=main"])
        self.assertIn("previews stopped too: feat-x, feat-y", out)

    def test_branch_stops_that_one_only(self):
        rc, out = self.go(branch="feat-x")
        self.assertEqual([p for m, p in self.log], ["/v1/apps/r3vf/stop?branch=feat-x"])
        self.assertEqual(out.strip(), "feat-x: stopped")
        rc, out = self.go(dcmd="start")
        self.assertEqual([m for m, p in self.log], ["POST"])


if __name__ == "__main__":
    unittest.main()
