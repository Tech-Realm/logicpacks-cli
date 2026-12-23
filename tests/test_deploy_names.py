"""Tunnel and Worker names in the user's Cloudflare: one per app AND host. "shop" + admin.x.com and "shop-admin" + x.com, or two
long hostnames of one app, used to share one name, so the second `lp deploy domain add` took over the first one's tunnel or Worker
and `lp deploy delete` of one app removed the other's. Fake Cloudflare; no network."""
import argparse
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-names-"))
from lp import deploy as D  # noqa: E402

LONG_A = "api.eu-west-1.customer-portal-production.example.com"
LONG_B = "api.eu-west-1.customer-portal-production.example.org"


class Names(unittest.TestCase):
    def test_different_app_and_host_never_share_a_name(self):
        for f, n in ((D._tunnel_name, 60), (D._worker_name, 63)):
            self.assertNotEqual(f("shop", "admin.example.com"), f("shop-admin", "example.com"))
            self.assertNotEqual(f("portal", LONG_A), f("portal", LONG_B))
            for app, host in (("shop", "x.com"), ("a" * 24, LONG_A)):
                self.assertLessEqual(len(f(app, host)), n)
                self.assertRegex(f(app, host), r"^lpd-[a-z0-9-]+[a-z0-9]$")
                self.assertEqual(f(app, host), f(app, host))

    def test_adding_the_second_domain_makes_its_own_tunnel(self):
        """Fake account with shop's tunnel for admin.example.com; adding example.com to shop-admin must not reuse or rewrite it."""
        tunnels = {}
        calls = []

        def cf(method, path, body=None, *a, **k):
            calls.append((method, path))
            if method == "GET" and "/cfd_tunnel?name=" in path:
                nm = path.split("name=")[1].split("&")[0]
                return [t for t in tunnels.values() if t["name"] == nm]
            if method == "GET" and path.endswith("/configurations"):
                return {"config": tunnels[path.split("/")[-2]].get("config", {})}
            if method == "POST" and path.endswith("/cfd_tunnel"):
                tid = "T%d" % (len(tunnels) + 1)
                tunnels[tid] = {"id": tid, "name": body["name"]}
                return tunnels[tid]
            if method == "PUT" and path.endswith("/configurations"):
                tunnels[path.split("/")[-2]]["config"] = body["config"]
                return {}
            if path.endswith("/token"):
                return "run-token"
            return {}

        def add(app, host):
            a = argparse.Namespace(dcmd2="add", hostname=host, backend=True, cloudflare=False, replace=False, path=".", app=app)
            with mock.patch.object(D, "cf", side_effect=cf), mock.patch.object(D, "cf_token", return_value="t"), \
                    mock.patch.object(D, "account_id", return_value="A"), mock.patch.object(D, "_zone_for", return_value={"id": "Z", "name": "example.com"}), \
                    mock.patch.object(D, "_dns_upsert"), mock.patch.object(D, "lpd", return_value={"attached": True}), \
                    mock.patch.object(D, "app_name", return_value=app), mock.patch.object(D, "_root", return_value="."), \
                    mock.patch.object(D, "secret", return_value="t"), mock.patch.object(D, "detect", return_value=(None, "be")), \
                    mock.patch.object(D, "load_conf", return_value={}), mock.patch.dict(D._CFS, src="token"), mock.patch.dict(D.OUT, json=True):
                import contextlib
                import io
                with contextlib.redirect_stdout(io.StringIO()):
                    D.cmd_domain(a)
        add("shop", "admin.example.com")
        add("shop-admin", "example.com")
        self.assertEqual(len(tunnels), 2, tunnels)
        hosts = sorted(r["hostname"] for t in tunnels.values() for r in t["config"]["ingress"] if r.get("hostname"))
        self.assertEqual(hosts, ["admin.example.com", "example.com"])

    def test_an_old_style_tunnel_of_another_app_is_left_alone(self):
        """lp 1.0.31 named shop-admin's tunnel for example.com lpd-shop-admin-example-com; deleting shop's admin.example.com must not remove it."""
        old = {"id": "OLD", "name": "lpd-shop-admin-example-com"}
        deleted = []

        def cf(method, path, *a, **k):
            if method == "GET" and "/cfd_tunnel?name=lpd-shop-admin-example-com&" in path:
                return [old]
            if method == "GET" and path.endswith("/cfd_tunnel/OLD/configurations"):
                return {"config": {"ingress": [{"hostname": "example.com", "service": "http://localhost:8000"}, {"service": "http_status:404"}]}}
            if method == "DELETE":
                deleted.append(path)
            return []
        with mock.patch.object(D, "cf", side_effect=cf), mock.patch.object(D, "_dns_rm"):
            D._tunnel_rm("A", "shop", "admin.example.com")
        self.assertEqual(deleted, [])


if __name__ == "__main__":
    unittest.main()
