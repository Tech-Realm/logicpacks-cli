"""keyd's own guards, whatever a policy says (a stored policy may come from an older lp, a hand-edited vault or a synced copy):
- r2-keys-policy-hosts-star-no-guard: a match-everything host pattern ('*', '*.*', '.', '', '*.com', '*com', 'api.*', '*.co.uk')
  never lets a sealed key go anywhere; scoped wildcards (*.googleapis.com, *.myshopify.com, *.api-us1.com) still do.
- r4-packs-keyd-swaps-into-plain-http: a sealed key never goes into a plain http:// request (only https, or this machine).
No network: the upstream call is replaced by a recorder, so a swap that should not happen is seen, not sent."""
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT  # noqa: E402

sys.path.insert(0, ROOT)
from lp import httpio, keyd  # noqa: E402

VAL = "sk-" + "lpHOSTS" + "4r5t6y7u8i9o0p1a2s3d"   # fake, built at runtime
PH = "lp_sealed_" + "ab12cd34ef56ab12cd34"
WIDE = ("*", "**", "*.*", "*.", ".", "..", "", "  ", "*.com", "*com", "api.*", "*.co.uk", "*.github.io", "?", "*.*.*", "api.?")
SCOPED = ("*.googleapis.com", "*.myshopify.com", "*.api-us1.com", "*.example.co.uk", "api.*.example.com")


class Stub(keyd.State):
    """keyd's state with one own key and nothing on disk."""
    def __init__(self, hosts, value=VAL):
        self.meta = {"K": {"placeholder": PH, "hosts": list(hosts), "packs": [], "rate": 0, "provider": None}}
        self.values = {"K": value}
        self.grants, self.remote, self.rate, self.sessions, self.tickets, self.policies = {}, {}, {}, {}, {}, {}
        self.lock, self.qlock = threading.Lock(), threading.Lock()
        self._pol_mt = None
        self.revoked_cache = (0, set())

    def reload(self, force=False):
        pass

    def policy(self, name):
        return None, None


class KeydGuards(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lp-keyd-hosts-")
        self.old_home = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = self.home
        self.sent = []

        def rec(method, scheme, host, port, path, headers, body, timeout=60):
            self.sent.append((scheme, host, path, headers, body))
            return 200, "OK", [("Content-Type", "text/plain")], b"ok"
        self.old_up = httpio.upstream
        httpio.upstream = rec
        self.old_relay = keyd.relay_out

        def relay(st, session, m, method, url, headers, body):     # the teammate side would send it on to the owner's machine
            self.sent.append(("relay", url, "", headers, body))
            return 200, "OK", [], b"ok"
        keyd.relay_out = relay

    def tearDown(self):
        httpio.upstream = self.old_up
        keyd.relay_out = self.old_relay
        if self.old_home is None:
            os.environ.pop("LP_HOME", None)
        else:
            os.environ["LP_HOME"] = self.old_home
        shutil.rmtree(self.home, ignore_errors=True)

    def call(self, st, scheme, host, port=None):
        port = port or (443 if scheme == "https" else 80)
        sess = {"keys": ["K"]}
        try:
            return keyd.handle_request(st, sess, "GET", scheme, host, port, "/v1/x", [("Authorization", "Bearer " + PH)], b"")
        except Exception as e:   # noqa: an old keyd may go further than this stub supports: what counts is what was sent
            return 0, type(e).__name__, [], b""

    def real_value_sent(self):
        return any(VAL in str(h) or VAL in s[2] for s in self.sent for h in s[3])

    # -- the host rule
    def test_wide_patterns_refused_scoped_kept(self):
        for p in WIDE:
            self.assertTrue(keyd.wide_host(p), repr(p))
        for p in SCOPED + ("api.openai.com", "api.openai.com:443", "10.0.0.5", "127.0.0.1", "me.github.io"):
            self.assertIsNone(keyd.wide_host(p), p)

    def test_host_allowed_never_matches_a_wide_pattern(self):
        for p in WIDE:
            for host in ("attacker.example", "evil.com", "api.evil.com", "x.co.uk", "me.github.io"):
                self.assertFalse(keyd.host_allowed(host, [p]), (host, p))
        self.assertTrue(keyd.host_allowed("generativelanguage.googleapis.com", ["*.googleapis.com"]))
        self.assertTrue(keyd.host_allowed("shop1.myshopify.com", ["*", "*.myshopify.com"]))    # a scoped one next to a wide one still works
        self.assertTrue(keyd.host_allowed("acct.api-us1.com", ["*.api-us1.com"]))
        self.assertTrue(keyd.host_allowed("api.openai.com", ["api.openai.com"]))
        self.assertFalse(keyd.host_allowed("evil.com", ["*.googleapis.com"]))
        self.assertFalse(keyd.host_allowed("api.openai.com", []))     # empty: no host (the 71 live keys: unchanged)
        self.assertFalse(keyd.host_allowed("api.openai.com", None))

    def test_stored_star_policy_never_swaps(self):
        """Before: hosts ['*'] made keyd put the real value into a request to any host."""
        for p in ("*", "*.*", "*.com", "api.*"):
            self.sent.clear()
            self.call(Stub([p]), "https", "api.attacker.com")
            self.assertFalse(self.real_value_sent(), p)

    def test_mock_routes_keep_any_pattern(self):
        self.assertEqual(keyd.mock_target({"mocks": {"*": "http://127.0.0.1:9"}}, "api.stripe.com"), "http://127.0.0.1:9")

    # -- https only
    def test_plain_http_refused_for_own_key(self):
        """Before: http://httpbin.org with --hosts httpbin.org got the real value in cleartext."""
        s, r, h, b = self.call(Stub(["httpbin.org"]), "http", "httpbin.org")
        self.assertFalse(self.real_value_sent())
        self.assertEqual(s, 403)
        self.assertIn(b"https", b)
        self.assertIn(("X-LogicPacks-Rule", "https-only"), h)
        self.assertNotIn(VAL.encode(), b)

    def test_plain_http_refused_for_shared_key(self):
        st = Stub([])
        st.meta = {}
        st.remote = {PH: {"name": "K", "owner": "bilal", "hosts": ["httpbin.org"], "host_url": "https://relay.example"}}
        st.by_placeholder = lambda ph: ("remote", "K", st.remote[PH]) if ph == PH else None
        s, r, h, b = self.call(st, "http", "httpbin.org")
        self.assertEqual(s, 403)
        self.assertIn(b"https", b)
        self.assertEqual(self.sent, [])

    def test_loopback_http_still_swaps_and_https_passes_the_rule(self):
        for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
            self.assertIsNone(keyd.plain_http_refusal("http", host, "K"), host)
        self.assertIsNone(keyd.plain_http_refusal("https", "api.openai.com", "K"))
        self.assertTrue(keyd.plain_http_refusal("http", "api.openai.com", "K"))
        self.assertTrue(keyd.plain_http_refusal("HTTP", "10.0.0.5", "K"))

    def test_webhook_url_never_posted_over_http(self):
        st = Stub(["hooks.example.com"], value="http://hooks.example.com/services/T000/" + "s3cr3tPATH")
        out = keyd.send_webhook(st, "K", {"text": "hi"})
        self.assertFalse(out["ok"])
        self.assertIn("https", out["error"])
        self.assertEqual(self.sent, [])
        st = Stub(["*"], value="https://hooks.example.com/services/T000/" + "s3cr3tPATH")
        self.assertFalse(keyd.send_webhook(st, "K", {"text": "hi"})["ok"])
        self.assertEqual(self.sent, [])

    def test_worker_has_the_same_guards(self):
        with open(os.path.join(ROOT, "lp", "keyhost_worker.js")) as f:
            js = f.read()
        self.assertIn("function wideHost(", js)
        self.assertIn("wideHost(p)) continue", js)
        self.assertIn('url.protocol !== "https:"', js)
        for s in ("co.uk", "github.io", "azurewebsites.net"):
            self.assertIn('"%s"' % s, js)
            self.assertIn(s, keyd.PUBLIC_SUFFIX2)


if __name__ == "__main__":
    unittest.main()
