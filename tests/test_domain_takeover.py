"""lp deploy domain add/adopt/ls through a Worker in the user's own Cloudflare: a host that already has a DNS record (a dead tunnel,
another service) is shown, asked about, replaced only after a yes and put back when attaching fails; which account holds the zone;
nameserver steps for GoDaddy/Namecheap with --wait; adopting a hand-made Worker route; recording on our server; the edge key.
Fake LogicPacks, Cloudflare and public DNS; no network."""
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
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-take-"))
from lp import deploy as D  # noqa: E402
from lp.util import LpError  # noqa: E402

ACC = {"id": "A1", "name": "Wedo's Account"}
ZONE = {"id": "Z1", "name": "example.com", "status": "active", "account": ACC, "name_servers": ["ada.ns.cloudflare.com", "bob.ns.cloudflare.com"]}
TAKEN = LpError("Cloudflare PUT /accounts/A1/workers/domains: 100117 Hostname 'example.com' already has externally managed DNS records")


class Fake:
    def __init__(self, dns=None, dns_rights=True, attach_fails=0, attach_always_fails=False, zones=None, routes=(), wdomains=(), recorded=(),
                 edge_key="k" * 40, ns=("ada.ns.cloudflare.com",), answers=(530, {"text": "error code: 1033"})):
        self.dns = list(dns or [])
        self.dns_rights, self.attach_fails, self.attach_always_fails = dns_rights, attach_fails, attach_always_fails
        self.zones = [ZONE] if zones is None else zones
        self.routes, self.wdomains, self.recorded, self.edge_key, self.ns, self.answers = list(routes), list(wdomains), list(recorded), edge_key, list(ns), answers
        self.cfw, self.lpw, self.uploads = [], [], []

    def cf(self, method, path, body=None, token=None):
        if method == "GET":
            if path.startswith("/zones?name="):
                n = path.split("=")[1]
                return [z for z in self.zones if z["name"] == n]
            if "/dns_records" in path:
                if not self.dns_rights:
                    e = LpError("Cloudflare GET dns_records: 10000 Authentication error")
                    e.http = 403
                    raise e
                return [r for r in self.dns if r["name"] == path.split("name=")[1]]
            if path.endswith("/workers/routes"):
                return self.routes
            if "/workers/domains" in path:
                h = path.split("hostname=")[1] if "hostname=" in path else None
                return [d for d in self.wdomains if not h or d["hostname"] == h]
            return []
        self.cfw.append((method, path, body))
        if method == "PUT" and path.endswith("/workers/domains"):
            if self.attach_always_fails or self.attach_fails > 0 or any(r["name"] == body["hostname"] for r in self.dns):
                self.attach_fails -= 1
                raise TAKEN
            self.wdomains.append({"id": "W%d" % len(self.wdomains), "hostname": body["hostname"], "service": body["service"], "zone_name": "example.com"})
            return {"id": "W"}
        if method == "DELETE" and "/dns_records/" in path:
            self.dns = [r for r in self.dns if r["id"] != path.split("/")[-1]]
        if method == "POST" and path.endswith("/dns_records"):
            self.dns.append(dict(body, id="NEW"))
        return {}

    def cf_raw(self, method, path, raw, ctype):
        self.uploads.append((path, raw.decode()))
        return {}

    def lpd(self, method, path, body=None, *a, **k):
        if method == "GET" and path.endswith("/edge-key"):
            if not self.edge_key:
                e = LpError("LogicPacks Deploy: not found")
                e.http = 404
                raise e
            return {"key": self.edge_key, "header": "X-LP-Edge", "visitor_header": "X-LP-Visitor"}
        if method == "GET" and path.endswith("/domains"):
            return self.recorded
        if method == "GET":
            return {"deployments": [{"branch": "main", "url": "https://shop-ann.apps.test"}]}
        self.lpw.append((method, path, body))
        return {"ok": True}

    def http(self, method, url, body=None, headers=None, raw=None, timeout=60):
        if "dns-query" in url:
            typ = url.split("type=")[1]
            if typ == "NS":
                return 200, {"Answer": [{"data": n + "."} for n in self.ns]}
            if typ == "CNAME":
                return 200, {"Answer": [{"data": "d0691190.cfargotunnel.com."}]}
            return 200, {}
        return self.answers if not self.wdomains else (200, {"text": "ok"})


def run(fake, action="add", host="example.com", tty=False, answer="n", **opts):
    a = argparse.Namespace(**dict({"dcmd2": action, "hostname": host, "replace": False, "wait": False, "www": False, "path": ".", "app": "shop"}, **opts))
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(D, "cf", side_effect=fake.cf), mock.patch.object(D, "_cf_raw", side_effect=fake.cf_raw), \
            mock.patch.object(D, "lpd", side_effect=fake.lpd), mock.patch.object(D, "http", side_effect=fake.http), \
            mock.patch.object(D, "cf_token", return_value="t"), mock.patch.object(D, "account_id", return_value="A1"), \
            mock.patch.dict(D._CFS, account=ACC, src="oauth"), mock.patch.dict(D.OUT, json=not tty), mock.patch.object(D.time, "sleep"), \
            mock.patch("builtins.input", return_value=answer), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin") as i:
        i.isatty.return_value = tty
        try:
            D.cmd_domain_worker(a, "shop", host)
            e = None
        except LpError as x:
            e = x
    lines = [json.loads(l) for l in out.getvalue().splitlines() if l.startswith("{")]
    return e, lines, out.getvalue()


DEAD = [{"id": "R1", "type": "CNAME", "name": "example.com", "content": "d0691190.cfargotunnel.com", "proxied": True, "ttl": 1}]


class Takeover(unittest.TestCase):
    def test_dead_tunnel_record_is_shown_and_kept_without_a_yes(self):
        f = Fake(dns=DEAD)
        e, lines, _ = run(f)
        self.assertIn("d0691190.cfargotunnel.com", str(e))
        self.assertIn("1033", str(e))
        self.assertIn("--replace", str(e))
        self.assertEqual([r["id"] for r in f.dns], ["R1"])            # nothing deleted
        self.assertIn(("DELETE", "/accounts/A1/workers/scripts/%s?force=true" % D._worker_name("shop", "example.com"), None), f.cfw)
        self.assertEqual(lines[0]["event"], "existing")
        self.assertEqual(f.lpw, [])                                    # not recorded

    def test_replace_removes_the_record_attaches_records_and_checks(self):
        f = Fake(dns=DEAD)
        e, lines, raw = run(f, replace=True)
        self.assertIsNone(e)
        self.assertEqual(f.dns, [])
        res = lines[-1]
        self.assertEqual((res["ok"], res["replaced"], res["status"], res["account"]["name"], res["recorded"]), (True, True, "active", ACC["name"], True))
        rec = [w for w in f.lpw if w[0] == "POST"][0]
        self.assertEqual(rec[1], "/v1/apps/shop/domains")
        self.assertEqual((rec[2]["hostname"], rec[2]["edge"]["kind"], rec[2]["edge"]["account"]["name"], rec[2]["edge"]["adopted"]),
                         ("example.com", "worker", ACC["name"], False))
        self.assertNotIn("k" * 40, raw)                                # the key is never printed

    def test_a_yes_on_the_terminal_works_like_replace(self):
        f = Fake(dns=DEAD)
        e, _, _ = run(f, tty=True, answer="y")
        self.assertIsNone(e)
        self.assertEqual(f.dns, [])

    def test_attach_failing_after_removal_puts_the_record_back(self):
        f = Fake(dns=DEAD, attach_always_fails=True)
        e, _, _ = run(f, replace=True)
        self.assertIn("put back", str(e))
        self.assertEqual([(r["type"], r["content"]) for r in f.dns], [("CNAME", "d0691190.cfargotunnel.com")])

    def test_sign_in_without_dns_rights_gets_the_steps_and_waits(self):
        f = Fake(dns=[], dns_rights=False, attach_fails=3)             # the person deletes the record by hand meanwhile
        e, lines, _ = run(f, replace=True)
        self.assertIsNone(e)
        wait = [l for l in lines if l.get("state") == "dns_record"][0]
        self.assertIn("dash.cloudflare.com/A1/example.com/dns/records", wait["url"])
        self.assertTrue(lines[-1]["ok"])

    def test_edge_key_binding_only_when_the_server_has_one(self):
        f = Fake()
        run(f, host="api.example.com")
        body = f.uploads[0][1]
        self.assertIn('"secret_text"', body)
        self.assertIn("X-LP-Visitor", body)
        self.assertIn('Response.redirect(u.toString(), 308)', body)
        f = Fake(edge_key=None)
        e, lines, _ = run(f, host="api.example.com")
        self.assertIsNone(e)
        self.assertNotIn("secret_text", f.uploads[0][1])

    def test_apex_offers_www_too(self):
        f = Fake()
        e, lines, _ = run(f, www=True)
        self.assertIsNone(e)
        self.assertEqual([l["hostname"] for l in lines if l.get("ok")], ["example.com", "www.example.com"])


class Zones(unittest.TestCase):
    def test_zone_in_another_cloudflare_account(self):
        e, _, _ = run(Fake(zones=[], ns=("kim.ns.cloudflare.com", "lou.ns.cloudflare.com")))
        self.assertIn("another Cloudflare account", str(e))
        self.assertIn(ACC["name"], str(e))

    def test_godaddy_and_namecheap_steps(self):
        e, _, _ = run(Fake(zones=[], ns=("ns51.domaincontrol.com",)))
        self.assertIn("GoDaddy", str(e))
        self.assertIn("--wait", str(e))
        e, _, _ = run(Fake(zones=[], ns=("dns1.registrar-servers.com",)))
        self.assertIn("Namecheap", str(e))

    def test_wait_checks_until_the_zone_is_active(self):
        f = Fake(zones=[], ns=("ns51.domaincontrol.com",))
        seen = []

        def later():
            seen.append(1)
            if len(seen) == 2:
                f.zones = [ZONE]
        orig = f.cf

        def cf(method, path, *a, **k):
            if path.startswith("/zones?name=") and path.endswith("example.com"):
                later()
            return orig(method, path, *a, **k)
        f.cf = cf
        e, lines, _ = run(f, wait=True)
        self.assertIsNone(e)
        self.assertTrue(any(l.get("event") == "waiting" and l.get("state") == "not_on_cloudflare" for l in lines))
        self.assertTrue(lines[-1]["ok"])


class Adopt(unittest.TestCase):
    def test_a_hand_made_route_is_recorded_and_nothing_changes(self):
        f = Fake(routes=[{"id": "r1", "pattern": "example.com/*", "script": "studio-backend-1"}])
        e, lines, _ = run(f, action="adopt")
        self.assertIsNone(e)
        self.assertEqual(f.cfw, [])
        rec = f.lpw[0][2]["edge"]
        self.assertEqual((rec["kind"], rec["worker"], rec["route"], rec["adopted"]), ("route", "studio-backend-1", "example.com/*", True))
        self.assertEqual(lines[-1]["kind"], "route")

    def test_nothing_to_adopt(self):
        e, _, _ = run(Fake(), action="adopt")
        self.assertIn("nothing to adopt", str(e))

    def test_ls_shows_recorded_and_cloudflare(self):
        f = Fake(wdomains=[{"id": "W1", "hostname": "api.example.com", "service": D._worker_name("shop", "api.example.com"), "zone_name": "example.com"}],
                 recorded=[{"hostname": "example.com", "status": "edge", "kind": "route", "worker": "studio-backend-1", "zone": "example.com",
                            "route": "example.com/*", "adopted": 1},
                           {"hostname": "api.example.com", "status": "edge", "kind": "worker"}])
        e, lines, _ = run(f, action="ls", host="")
        doms = {d["hostname"]: d for d in lines[-1]["domains"]}
        self.assertEqual(set(doms), {"api.example.com", "example.com"})
        self.assertTrue(doms["api.example.com"]["recorded"])
        self.assertTrue(doms["example.com"]["adopted"])

    def test_rm_unrecords(self):
        f = Fake(wdomains=[{"id": "W1", "hostname": "api.example.com", "service": D._worker_name("shop", "api.example.com")}])
        e, _, _ = run(f, action="rm", host="api.example.com")
        self.assertIsNone(e)
        self.assertIn(("DELETE", "/v1/apps/shop/domains/api.example.com", None), f.lpw)


if __name__ == "__main__":
    unittest.main()
