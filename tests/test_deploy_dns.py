"""lp deploy domain add: a DNS record that is already there and is not lp's own is never overwritten without --replace
(it used to be replaced silently, and deleted when the add failed afterwards). Fake Cloudflare; no network."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-dns-"))
from lp import deploy as D  # noqa: E402
from lp.util import LpError  # noqa: E402

Z = {"id": "Z", "name": "example.com"}


class Dns(unittest.TestCase):
    def run_with(self, existing, **kw):
        writes = []

        def cf(method, path, body=None, *a, **k):
            if method == "GET":
                return existing
            writes.append((method, path, body))
            return {}
        with mock.patch.object(D, "cf", side_effect=cf):
            D._dns_upsert(Z, "www.example.com", "T9.cfargotunnel.com", **kw)
        return writes

    def test_someone_elses_cname_stays(self):
        vercel = [{"id": "R1", "type": "CNAME", "content": "cname.vercel-dns.com", "comment": None}]
        with self.assertRaises(LpError) as e:
            self.run_with(vercel)
        self.assertIn("--replace", str(e.exception))
        self.assertIn("cname.vercel-dns.com", str(e.exception))
        self.assertEqual(self.run_with(vercel, replace=True)[0][:2], ("PUT", "/zones/Z/dns_records/R1"))

    def test_an_a_record_is_named_and_kept(self):
        with self.assertRaises(LpError) as e:
            self.run_with([{"id": "R2", "type": "A", "content": "203.0.113.5"}], replace=True)
        self.assertIn("already has an A record", str(e.exception))

    def test_our_own_record_is_updated(self):
        own = [{"id": "R3", "type": "CNAME", "content": "OLD.cfargotunnel.com", "comment": "logicpacks deploy"}]
        self.assertEqual(self.run_with(own)[0][:2], ("PUT", "/zones/Z/dns_records/R3"))
        self.assertEqual(self.run_with([])[0][:2], ("POST", "/zones/Z/dns_records"))


if __name__ == "__main__":
    unittest.main()
