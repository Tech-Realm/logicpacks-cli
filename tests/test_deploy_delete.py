"""lp deploy delete: the app first, then only its own domains. Fake LogicPacks and Cloudflare; no network."""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-del-"))
from lp import deploy as D  # noqa: E402
from lp.util import LpError  # noqa: E402


class Delete(unittest.TestCase):
    def go(self, refuse=None, cf_fails=(), on=True, tty=False, doms=None, **opts):
        self.log, self.doms = [], doms or [{"id": "1", "hostname": "x.com", "service": "lpd-shop-x-com"}, {"id": "2", "hostname": "y.com", "service": "lpd-shop-admin-y-com"},
                                   {"id": "3", "hostname": "z.com", "service": "lpd-shopping-z-com"}, {"id": "4", "hostname": "w.com", "service": "someone-else"}]

        def lpd(method, path, *a, **k):
            if method != "GET":
                self.log.append((method, path))
                if refuse:
                    e = LpError("LogicPacks Deploy: no")
                    e.http = refuse if refuse > 0 else None
                    raise e
            return {"domains": ["api.x.com"], "ok": True}

        def cf(method, path, *a, **k):
            if method == "GET":
                return self.doms if path.endswith("/workers/domains") else {} if path.endswith("/pages/projects/shop") else []
            if path.endswith(tuple(cf_fails) or ("#",)):
                raise LpError("Cloudflare says no")
            self.log.append((method, path))
        a = argparse.Namespace(**dict({"app": "shop", "branch": None, "yes": True, "frontend": False, "path": "."}, **opts))
        out, err = io.StringIO(), io.StringIO()
        self.e = None
        with mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "cf", side_effect=cf), \
                mock.patch.object(D, "cf_connected", return_value=on), mock.patch.object(D, "cf_token", return_value="t"), mock.patch.object(D, "account_id", return_value="A"), \
                mock.patch.object(D, "secret", return_value="t" if on else None), mock.patch.object(D, "_tunnel_rm", side_effect=lambda acc, n, h: self.log.append(("tunnel", h))), \
                mock.patch.dict(D.OUT, json=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin") as i:
            i.isatty.return_value = tty
            try:
                rc = D.cmd_delete(a)
            except LpError as e:
                self.e, rc = e, None
        self.err = err.getvalue()
        return rc, json.loads(out.getvalue()) if out.getvalue() else None

    def test_the_app_goes_first_and_only_its_own_domains_follow(self):
        rc, d = self.go()
        self.assertEqual((rc, d["domains_removed"]), (0, ["api.x.com", "x.com"]))
        self.assertEqual(self.log, [("DELETE", "/v1/apps/shop"), ("tunnel", "api.x.com"), ("DELETE", "/accounts/A/workers/domains/1"),
                                    ("DELETE", "/accounts/A/workers/scripts/lpd-shop-x-com?force=true")])

    def test_a_refused_delete_touches_nothing_else_and_is_an_error(self):
        for code in (403, 500, -1):
            rc, d = self.go(refuse=code)
            self.assertEqual((rc, d, self.log), (None, None, [("DELETE", "/v1/apps/shop")]))
            self.assertIn("left as they are", str(self.e))
        self.assertEqual(self.go(refuse=404)[1]["domains_removed"], ["api.x.com", "x.com"])      # gone already: finish an earlier try

    def test_what_stays_in_cloudflare_is_said(self):
        rc, d = self.go(cf_fails=("/workers/domains/1",))
        self.assertEqual((rc, d["domains_removed"], [f["what"] for f in d["failed"]]), (1, ["api.x.com"], ["x.com"]))
        self.assertIn("removed from your Cloudflare account: api.x.com. Not removed: x.com (", self.err)
        with mock.patch.object(D, "_pages_ok", return_value=True):
            rc, d = self.go(frontend=True, cf_fails=("/pages/projects/shop",))
        self.assertEqual((rc, [f["what"] for f in d["failed"]]), (1, ["the Pages project shop"]))

    def test_a_worker_that_another_app_uses_too_stays(self):
        self.go(doms=[{"id": "5", "hostname": "admin-x.com", "service": "lpd-shop-admin-x-com"}, {"id": "6", "hostname": "x.com", "service": "lpd-shop-admin-x-com"}])
        self.assertEqual([p for _, p in self.log if "/workers/" in p], ["/accounts/A/workers/domains/5"])

    def test_a_preview_keeps_the_domains(self):
        rc, d = self.go(branch="dev")
        self.assertEqual((rc, self.log), (0, [("DELETE", "/v1/apps/shop?branch=dev")]))


if __name__ == "__main__":
    unittest.main()
