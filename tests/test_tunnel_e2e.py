"""Teammate path end to end over a REAL Cloudflare quick tunnel (needs cloudflared + internet).

alice (owner) and bob (teammate) are two lp users with separate vault dirs and separate keyd instances.
alice: lp key add -> lp share --to bob -> lp host up (trycloudflare.com tunnel to her keyd relay)
bob:   lp run -- python (calls the local echo upstream with the placeholder) -> bob's keyd gets a registry ticket ->
       request goes through alice's tunnel -> alice's keyd checks ticket + grant + policy, injects, forwards, scrubs.
Asserts: the echo upstream received the real value; bob's child output, env and bob's whole LP_HOME never contain it.
Then alice revokes and bob's next call through the tunnel is refused.
Set LP_E2E_UPSTREAM=https://httpbin.org/anything to use httpbin instead of the local echo server.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import Echo, Registry, User  # noqa: E402

VAL = "sk-" + "lpE2E" + "Tq7Wm2Xp9Lk4Vb8Nc3Zr6Ys1Hd5J"


@unittest.skipUnless(shutil.which("cloudflared") and not os.environ.get("LP_SKIP_NET"), "needs cloudflared + network")
class TunnelE2E(unittest.TestCase):
    def test_teammate_over_quick_tunnel(self):
        base = tempfile.mkdtemp(prefix="lp-e2e-")
        reg, echo = Registry(), Echo()
        alice, bob = User("alice", reg.url, base), User("bob", reg.url, base)
        try:
            alice.lp("login", "--handle", "alice")
            bob.lp("login", "--handle", "bob")
            upstream = os.environ.get("LP_E2E_UPSTREAM") or (echo.url + "/anything")
            host = upstream.split("/")[2].split(":")[0]
            alice.lp("key", "add", "TEAM_API_KEY", "--hosts", host, input=VAL + "\n")
            alice.lp("share", "TEAM_API_KEY", "@bob", "--ttl", "30m")
            bob.accept_invites()
            out = alice.lp("host", "up", timeout=150).stdout
            print("\n  alice:", out.strip())
            self.assertIn("trycloudflare.com", out)
            self.assertIn("key host up", out)
            hosturl = json.load(open(os.path.join(alice.home, "host.json")))["url"]

            ov = json.loads(bob.lp("keys", "--json").stdout)
            k = [x for x in ov["keys"] if x["name"] == "TEAM_API_KEY"][0]
            self.assertEqual(k["via"], "grant:alice")
            self.assertTrue(k["usable"])

            child = ("import os,urllib.request,json;k=os.environ['TEAM_API_KEY'];"
                     "r=urllib.request.urlopen(urllib.request.Request('%s?k='+k,headers={'Authorization':'Bearer '+k}),timeout=90);"
                     "print(r.read().decode());print('ENV',k)") % upstream
            n = len(echo.seen)
            p = bob.lp("run", "--keys", "TEAM_API_KEY", "--", sys.executable, "-c", child, timeout=180)
            print("  bob child got:", p.stdout.strip().splitlines()[-1])
            if upstream.startswith(echo.url):
                self.assertIn(VAL, json.dumps(echo.seen[n:]), "upstream did not receive the injected key")
                self.assertEqual(echo.seen[-1]["headers"]["Authorization"], "Bearer " + VAL)
            self.assertIn("Bearer lp_sealed_", p.stdout)     # response scrubbed back to the placeholder
            self.assertNotIn(VAL, p.stdout + p.stderr)          # teammate process never had it
            self.assertNotIn(VAL.encode(), bob.files_text())    # nor anything in bob's vault dir / logs
            log = open(os.path.join(alice.home, "keyd.log")).read()
            self.assertIn("relay-in key=TEAM_API_KEY grantee=bob", log)
            self.assertNotIn(VAL, log)
            self.assertIn(hosturl.split("//")[1], open(os.path.join(bob.home, "remote.json")).read())

            alice.lp("revoke", "TEAM_API_KEY", "--from", "bob")
            n = len(echo.seen)
            p = bob.lp("run", "--keys", "TEAM_API_KEY", "--", sys.executable, "-c", child, check=False, timeout=180)
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn(VAL, json.dumps(echo.seen[n:]))
            print("  after revoke: bob refused (exit %d)" % p.returncode)
        finally:
            alice.stop()
            bob.stop()
            echo.close()
            reg.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
