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
                if "/cfd_tunnel?name=lpd-shop-api-x-com&" in path:
                    return [{"id": "T1"}]
                if path.endswith("/cfd_tunnel/T1/configurations"):     # an lp 1.0.31 tunnel: its own settings say which host it serves
                    return {"config": {"ingress": [{"hostname": "api.x.com", "service": "http://localhost:8000"}, {"service": "http_status:404"}]}}
                return self.doms if path.endswith("/workers/domains") else {} if path.endswith("/pages/projects/shop") else []
            if path.endswith(tuple(cf_fails) or ("#",)):
                raise LpError("Cloudflare says no")
            self.log.append((method, path))
        a = argparse.Namespace(**dict({"app": "shop", "branch": None, "yes": True, "frontend": False, "cloudflare_only": False, "path": "."}, **opts))
        out, err = io.StringIO(), io.StringIO()
        self.e = None
        with mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "cf", side_effect=cf), \
                mock.patch.object(D, "cf_connected", return_value=on), mock.patch.object(D, "cf_token", return_value="t"), mock.patch.object(D, "account_id", return_value="A"), \
                mock.patch.object(D, "secret", return_value="t" if on else None), mock.patch.object(D, "_tunnel_rm", side_effect=lambda acc, n, h, *t: self.log.append(("tunnel", h) + t)), \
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
        self.assertEqual(self.log, [("DELETE", "/v1/apps/shop?confirm=shop"), ("tunnel", "api.x.com"), ("DELETE", "/accounts/A/workers/domains/1"),
                                    ("DELETE", "/accounts/A/workers/scripts/lpd-shop-x-com?force=true")])

    def test_a_refused_delete_touches_nothing_else_and_is_an_error(self):
        for code in (403, 500, -1):
            rc, d = self.go(refuse=code)
            self.assertEqual((rc, d, self.log), (None, None, [("DELETE", "/v1/apps/shop?confirm=shop")]))
            self.assertIn("left as they are", str(self.e))
        rc, d = self.go(refuse=404)     # no such app HERE (another account, a typo, or deleted before): Cloudflare is left alone
        self.assertEqual((d["domains_removed"], d["not_found"], self.log), ([], True, [("DELETE", "/v1/apps/shop?confirm=shop")]))
        self.assertIn("--cloudflare-only --hostname", d["note"])
        self.assertIn("nothing was removed in your Cloudflare", self.err)

    def test_a_workspace_shows_the_servers_sentence_word_for_word(self):
        said = "This app is still online. Deleting it needs its owner: use Deployments on your launcher."
        asked, answer = [], {}

        def http(method, url, *a, **k):
            asked.append((method, url.split("/v1/")[-1]))
            return (403, answer) if method == "DELETE" else (200, {"domains": []})
        a = argparse.Namespace(app="shop", branch=None, yes=True, frontend=True, cloudflare_only=False, path=".")
        ws, plain = {"LP_MACHINE": "calm-otter"}, {"error": said}
        both = {"error": said, "kind": "launcher_only"}
        for env, answer, want in ((ws, plain, said), (ws, both, said), ({}, both, said),
                                  ({}, plain, "LogicPacks Deploy: " + said + " Its domains and everything in your Cloudflare account were left as they are.")):
            with mock.patch.dict(os.environ, env), mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "http", side_effect=http), \
                    mock.patch.object(D, "lpd_token", return_value="t"), mock.patch.object(D, "cf", side_effect=AssertionError("nothing in Cloudflare may be touched")):
                if not env:
                    os.environ.pop("LP_MACHINE", None)
                with self.assertRaises(LpError) as e:
                    D.cmd_delete(a)
            self.assertEqual(str(e.exception), want)
        self.assertEqual([x for x in asked if x[0] != "GET"], [("DELETE", "apps/shop?confirm=shop")] * 4)

    def test_the_server_sees_one_name_with_the_version(self):
        import http.server
        import threading
        from lp import __version__
        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                got.append(self.headers.get_all("User-Agent"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = "http://127.0.0.1:%d/" % srv.server_port
        D.http("GET", url)
        from lp import net
        import urllib.request
        net.urlopen(urllib.request.Request(url), timeout=10).read()
        self.assertEqual(got, [["logicpacks-deploy/" + __version__], ["Python-urllib"]])

    def test_a_workspace_is_not_told_to_use_the_command(self):
        tool = next(t for t in D.MCP_TOOLS if t["name"] == "deploy_delete")
        self.assertIn("only previews deployed from that workspace", tool["description"])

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

    def test_cloudflare_only_leaves_the_app(self):
        rc, d = self.go(cloudflare_only=True)
        self.assertEqual((rc, d), (0, {"ok": True, "app": "shop", "app_deleted": False, "cloudflare": "connected", "domains_removed": ["api.x.com", "x.com"], "failed": []}))
        self.assertNotIn(("DELETE", "/v1/apps/shop?confirm=shop"), self.log)
        rc, d = self.go(cloudflare_only=True, cf_fails=("/workers/domains/1",))
        self.assertEqual((rc, d["ok"], d["failed"]), (1, False, [{"what": "x.com", "error": "Cloudflare says no"}]))
        rc, d = self.go(cloudflare_only=True, on=False)
        self.assertEqual((rc, d["cloudflare"], self.log), (0, "not_connected", []))
        for bad in ({"yes": False}, {"branch": "dev"}, {"frontend": True}):
            self.go(cloudflare_only=True, **bad)
            self.assertEqual((self.e.code, self.log), (2, []))

    def test_named_domains_of_an_app_that_is_gone(self):
        rc, d = self.go(cloudflare_only=True, hostname=["API.x.com", "ours.example.com"])
        self.assertEqual((rc, d["domains_removed"], d["nothing_there"]), (0, ["api.x.com", "x.com"], ["ours.example.com"]))
        self.assertEqual(self.log[0], ("tunnel", "api.x.com", "T1" + ".cfargotunnel.com"))      # only the DNS record of this very tunnel
        self.assertEqual([x for x in self.log if "ours" in str(x)], [])
        self.go(hostname=["api.x.com"])
        self.assertEqual((self.e.code, self.log), (2, []))

    def test_no_terminal_and_no_yes_deletes_nothing(self):
        """r1-deploy-delete-no-confirm-without-tty: `lp deploy delete </dev/null` (or `echo n |`) deleted the whole app."""
        for br in (None, "dev"):
            rc, d = self.go(yes=False, tty=False, branch=br)
            self.assertEqual((self.e and self.e.code, self.log), (2, []), br)
            self.assertIn("--yes", str(self.e))
        with mock.patch("builtins.input", return_value="n"):
            rc, d = self.go(yes=False, tty=True)
        self.assertEqual((rc, self.log), (1, []))
        with mock.patch("builtins.input", return_value="y"):
            rc, d = self.go(yes=False, tty=True)
        self.assertEqual(self.log[0], ("DELETE", "/v1/apps/shop?confirm=shop"))

    def test_a_preview_keeps_the_domains(self):
        rc, d = self.go(branch="dev")
        self.assertEqual((rc, self.log), (0, [("DELETE", "/v1/apps/shop?confirm=shop&branch=dev")]))


if __name__ == "__main__":
    unittest.main()
