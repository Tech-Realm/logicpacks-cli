"""lp key add / lp key policy refuse host patterns that match every host ('*', '*.com'), URLs, paths and negative rates, with
the reason (r2-keys-policy-hosts-star-no-guard, r2-keys-hosts-wildcard-url): keyd matches hosts with fnmatch, so '*' would send
the real key to any https host. Plain hosts, host:port and *.example.com still work. No network, a temp file vault."""
import argparse
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class HostsGuardTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"LP_HOME": self.home, "LP_MASTER_BACKEND": "file", "LP_MASTER_PASSWORD": "pw-for-tests-only"})
        self.env.start()
        from lp import keycmds
        self.k = keycmds
        self.p = [mock.patch.object(keycmds, "read_value", return_value="v-123456789"), mock.patch.object(keycmds, "_reload_keyd"),
                  mock.patch.object(keycmds, "sync_key", return_value=False)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def add(self, name, hosts=None, rate=60):
        a = argparse.Namespace(name=name, force=False, packs=None, provider="openai", hosts=hosts, rate=rate, no_sync=True)
        with contextlib.redirect_stdout(io.StringIO()):
            return self.k.key_add(a)

    def policy(self, name, hosts=None, rate=None):
        a = argparse.Namespace(name=name, hosts=hosts, packs=None, rate=rate, header=None, query=None)
        with contextlib.redirect_stdout(io.StringIO()):
            return self.k.key_policy(a)

    def test_match_everything_urls_and_paths_are_refused_with_a_reason(self):
        self.add("OPENAI_API_KEY")
        for bad, word in (("*", "every host"), ("*.com", "public suffix"), ("*.co.uk", "public suffix"), ("*.github.io", "public suffix"), ("*.*", "every host"), ("http://evil.example", "not a URL"),
                          ("httpbin.org/anything", "not a URL"), ("api.*.com", "only at the start"), ("bad host", "not a host name")):
            with self.assertRaises(self.k.LpError) as e:
                self.policy("OPENAI_API_KEY", hosts=bad)
            self.assertIn(word, str(e.exception), bad)
            self.assertIn(repr(bad), str(e.exception))
        self.assertEqual(self.k._vault().meta()["OPENAI_API_KEY"]["hosts"], ["api.openai.com"], "nothing was saved")
        with self.assertRaises(self.k.LpError):
            self.add("OTHER_KEY", hosts="*")
        self.assertNotIn("OTHER_KEY", self.k._vault().meta(), "refused before the key is stored")

    def test_negative_rate_is_refused(self):
        self.add("OPENAI_API_KEY")
        with self.assertRaises(self.k.LpError) as e:
            self.policy("OPENAI_API_KEY", rate=-5)
        self.assertIn("--rate -5", str(e.exception))

    def test_plain_hosts_ports_and_subdomain_patterns_work(self):
        self.add("OPENAI_API_KEY")
        self.policy("OPENAI_API_KEY", hosts="API.OpenAI.com, localhost:8080,*.myshopify.com,*.example.co.uk,me.github.io")
        self.assertEqual(self.k._vault().meta()["OPENAI_API_KEY"]["hosts"],
                         ["api.openai.com", "localhost:8080", "*.myshopify.com", "*.example.co.uk", "me.github.io"])
        self.policy("OPENAI_API_KEY", rate=0)


if __name__ == "__main__":
    unittest.main()
