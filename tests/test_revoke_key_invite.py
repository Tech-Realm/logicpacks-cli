"""r2-packs-revoke-leaves-key-invite-open: `lp revoke KEY --from @x` right after `lp key give @x KEY` cancels the pending invite
(as `lp unshare` does), so @x can't accept it later; and the owner's keyd refuses a grant made from an invite the owner revoked,
even when the registry still let it be accepted (an older registry, or one that ignored the cancel)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import Echo, Registry, User  # noqa: E402

VAL = "sk-" + "lpTEST" + "r2Revoke7Invite6Open5x4"   # fake, built at runtime


def probe(url, env_name):
    return ("import os,urllib.request;k=os.environ.get('%s','');"
            "req=urllib.request.Request('%s?q='+k,headers={'Authorization':'Bearer '+k})\n"
            "try:\n print(urllib.request.urlopen(req,timeout=30).read().decode())\n"
            "except Exception as e:\n print('ERR', e)") % (env_name, url)


class RevokeClosesKeyInvite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-rki-")
        cls.reg = Registry()
        cls.echo = Echo()
        cls.alice = User("alice", cls.reg.url, cls.base)
        cls.bob = User("bob", cls.reg.url, cls.base)
        cls.alice.lp("login", "--handle", "alice")
        cls.bob.lp("login", "--handle", "bob")
        cls.alice.lp("key", "add", "QA_R2_KEY", "--provider", "test", "--hosts", "127.0.0.1", input=VAL + "\n")
        cls.alice.lp("keyd", "start")
        cls.bob.lp("keyd", "start")
        with open(os.path.join(cls.alice.home, "keyd.json")) as f:
            info = json.load(f)
        cls.alice.lp("host", "up", "--url", "http://127.0.0.1:%d" % info["relay_port"])

    @classmethod
    def tearDownClass(cls):
        cls.alice.stop()
        cls.bob.stop()
        cls.echo.close()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def incoming(self):
        return json.loads(self.bob.lp("invites", "--json").stdout)["incoming"]

    def test_revoke_before_accept(self):
        self.alice.lp("key", "give", "@bob", "QA_R2_KEY", "--for", "5m")
        inv = self.incoming()
        self.assertEqual(len(inv), 1)
        iid = inv[0]["id"]
        r = self.alice.lp("revoke", "QA_R2_KEY", "--from", "@bob", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cancelled 1 pending invite", r.stdout)
        self.assertEqual(self.incoming(), [], "the invite is closed on the registry")
        out = json.loads(self.alice.lp("invites", "--json").stdout)["outgoing"]
        self.assertEqual([i["status"] for i in out if i["id"] == iid], ["cancelled"])

        # a registry that let it be accepted anyway (re-opened behind the owner's back): the owner's keyd still refuses
        self.reg.reg.q("update invites set status='pending' where id=?", (iid,))
        self.bob.lp("invite", "accept", iid)
        n = len(self.echo.seen)
        p = self.bob.lp("run", "--keys", "QA_R2_KEY", "--", sys.executable, "-c", probe(self.echo.url + "/r2", "QA_R2_KEY"), check=False)
        self.assertNotIn(VAL, json.dumps(self.echo.seen[n:]), "the owner's keyd relayed a revoked key:\n" + p.stdout + p.stderr)
        with open(os.path.join(self.alice.home, "keyd.log"), encoding="utf-8", errors="replace") as f:
            log = f.read()
        self.assertIn("refused grant", log)
        self.assertIn(iid, log)
        self.assertNotIn("grant adopted", log)


if __name__ == "__main__":
    unittest.main()
