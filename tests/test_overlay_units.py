"""Overlay pieces that need no second home: stream scrubbing, call log names-only, local ui access, registry summary routes,
explain (plain words -> rule), policy signature failing closed, version gate, the full acceptance run."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT, Registry, User, free_port  # noqa: E402

sys.path.insert(0, ROOT)


class StreamScrub(unittest.TestCase):
    def test_value_split_across_chunks(self):
        from lp.keyd import StreamScrubber
        val, ph = "sk-" + "LPQAabcdefghijklmnop0123", "lp_sealed_aaaaaaaaaaaaaaaaaaaa"
        data = b"data: one\n\ndata: {\"echo\":\"" + val.encode() + b"\"}\n\ndata: [DONE]\n\n"
        for cut in range(1, len(data)):
            for cut2 in (cut, min(len(data), cut + 7)):
                sc = StreamScrubber([(val, ph)])
                out = sc.feed(data[:cut]) + sc.feed(data[cut:cut2]) + sc.feed(data[cut2:]) + sc.flush()
                self.assertNotIn(val.encode(), out)
                self.assertEqual(out, data.replace(val.encode(), ph.encode()))

    def test_no_holdback_without_prefix(self):
        from lp.keyd import StreamScrubber
        sc = StreamScrubber([("sk-" + "LPQAabcdefghijklmnop0123", "lp_sealed_x")])
        self.assertEqual(sc.feed(b"data: hello\n\n"), b"data: hello\n\n")


class Units(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-ovu-")
        cls.reg = Registry()
        cls.u = User("owner", cls.reg.url, cls.base)
        cls.u.lp("login", "--handle", "lpqa_ovu_1")
        cls.d = User("dev", cls.reg.url, cls.base)
        cls.d.lp("login", "--handle", "lpqa_ovu_2")
        cls.u.lp("key", "add", "STRIPE_SECRET_KEY", "--provider", "stripe", "--hosts", "127.0.0.1",
                 input="sk_test_" + "LPQA" + "x8Hk2mQ9vB3nT6rY1wZ5cD7f\n")
        cls.u.lp("key", "add", "OPENAI_API_KEY", "--provider", "openai", "--hosts", "api.openai.com",
                 input="sk-proj-" + "LPQA" + "a8Hk2mQ9vB3nT6rY1wZ5cD7fG4j\n")

    @classmethod
    def tearDownClass(cls):
        cls.u.stop()
        cls.d.stop()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def env_py(self, code):
        p = subprocess.run([sys.executable, "-c", code], env=self.u.env, capture_output=True, text=True, cwd=ROOT, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_calllog_drops_non_names(self):
        fake = "sk_" + "live_" + "AbCdEfGh1234567890XYZ"
        out = self.env_py("from lp.overlay import calllog;r=calllog.record(key='K',who='@a',method='GET',params=['amount',"
                          "%r,'x y','ok.name']);print(r['params'])" % fake)
        self.assertEqual(out.strip(), "['amount', 'ok.name']")

    def test_explain_maps_words(self):
        e = json.loads(self.u.lp("overlay", "explain", "block refunds for ahmed_x", "--json").stdout)
        self.assertEqual(e["args"], ["overlay", "rule", "add", "STRIPE_SECRET_KEY", "--deny", "refunds", "--for", "@ahmed_x"])
        e = json.loads(self.u.lp("overlay", "explain", "allow refunds under 50 dollars for sara_x", "--json").stdout)
        self.assertEqual((e["effect"], e["where"], e["who"]), ("deny", "amount>5000", "@sara_x"))
        e = json.loads(self.u.lp("overlay", "explain", "chat only for sara_x", "--json").stdout)
        self.assertEqual((e["key"], e["profile"]), ("OPENAI_API_KEY", "chat-only"))
        e = json.loads(self.u.lp("overlay", "explain", "no deletes on stripe for everyone", "--json").stdout)
        self.assertEqual((e["key"], e["target"], e["who"]), ("STRIPE_SECRET_KEY", "destructive", "*"))
        p = self.u.lp("overlay", "explain", "make it nice", check=False)
        self.assertNotEqual(p.returncode, 0)

    def test_tampered_policy_fails_closed(self):
        self.u.lp("overlay", "rule", "add", "OPENAI_API_KEY", "--deny", "files", "--name", "no-files")
        f = os.path.join(self.u.home, "overlay", "OPENAI_API_KEY.json")
        pol = json.load(open(f))
        pol["rules"] = []
        json.dump(pol, open(f, "w"))
        code = ("from lp import keyd;st=keyd.State();"
                "d=keyd.overlay_gate(st,'OPENAI_API_KEY','@a','GET','api.openai.com','/v1/models',[],b'');print(d['rule'],d['status'])")
        self.assertEqual(self.env_py(code).strip(), "policy-signature 403")
        p = self.u.lp("overlay", "rule", "add", "OPENAI_API_KEY", "--deny", "files", check=False)
        self.assertIn("does not verify", p.stderr)
        self.u.lp("overlay", "reset", "OPENAI_API_KEY", "--yes")

    def test_old_keyd_refused(self):
        code = ("import json;from lp import overlaycmds,keyd;keyd.control=lambda *a,**k:{'ok':True,'version':'1.0.15'};"
                "\ntry:\n overlaycmds._need_new_keyd();print('no')\nexcept Exception as e:\n print('refused' if 'keyd restart' in str(e) else e)")
        self.assertEqual(self.env_py(code).strip(), "refused")

    def test_ui_one_time_token_and_host_check(self):
        self.u.lp("keyd", "start")
        info = json.load(open(os.path.join(self.u.home, "keyd.json")))
        port = info["proxy_port"]
        r = json.loads(self.u.lp("ui", "--no-open", "--json").stdout)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        try:
            opener.open(r["url"], timeout=10)
            self.fail("expected a redirect")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 303)
            setc = e.headers["Set-Cookie"]
        cookie = setc.split(";")[0]
        self.assertIn("HttpOnly", setc)
        self.assertIn("SameSite=Strict", setc)
        with self.assertRaises(urllib.error.HTTPError) as c:   # one time
            opener.open(r["url"], timeout=10)
        self.assertEqual(c.exception.code, 403)
        req = urllib.request.Request("http://127.0.0.1:%d/_lp/ui/api/state" % port, headers={"Cookie": cookie})
        st = json.loads(opener.open(req, timeout=10).read())
        self.assertEqual({k["name"] for k in st["keys"]}, {"STRIPE_SECRET_KEY", "OPENAI_API_KEY"})
        self.assertNotIn("LPQA", json.dumps(st))
        bad = urllib.request.Request("http://127.0.0.1:%d/_lp/ui/api/state" % port, headers={"Cookie": cookie, "Host": "evil.test:%d" % port})
        with self.assertRaises(urllib.error.HTTPError) as c:
            opener.open(bad, timeout=10)
        self.assertEqual(c.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as c:
            opener.open("http://127.0.0.1:%d/_lp/ui/api/state" % port, timeout=10)
        self.assertEqual(c.exception.code, 403)

    def test_registry_summary_routes(self):
        code = ("from lp import client;import json;h,sk,_=client.identity();r=client.Registry();"
                "print(json.dumps(r.put('/v1/keys/STRIPE_SECRET_KEY/overlay',{'summaries':{'@lpqa_ovu_2':['read-only'],"
                "'@someone_else':['secret-plan'],'*':['no-admin']}})))")
        self.assertIn('"devs": 3', self.env_py(code))
        for bad in ({"summaries": {"@x_y_z": ["amount>5000"]}}, {"summaries": {"bob": ["a"]}}, {"summaries": {"*": "a"}}):
            code = ("from lp import client;import json\ntry:\n client.Registry().put('/v1/keys/STRIPE_SECRET_KEY/overlay',%r);print('took')\n"
                    "except Exception as e:\n print('refused', e)") % (bad,)
            self.assertIn("refused", self.env_py(code))
        code = ("from lp import client\ntry:\n client.Registry().put('/v1/keys/NOT_MINE/overlay',{'summaries':{}});print('took')\n"
                "except Exception as e:\n print('refused', e)")
        self.assertIn("404", self.env_py(code))
        # the dev sees only their own + "*" names once a grant exists
        self.u.lp("share", "STRIPE_SECRET_KEY", "@lpqa_ovu_2", "--ttl", "1h")
        self.d.accept_invites()
        mine = json.loads(self.d.lp("keys", "rules", "--json").stdout)["received"]
        self.assertEqual([(x["key"], sorted(x["rules"])) for x in mine], [("STRIPE_SECRET_KEY", ["no-admin", "read-only"])])
        code = ("from lp import client;import json;print(json.dumps(client.Registry().get('/v1/me/overlay',auth=True)))")
        p = subprocess.run([sys.executable, "-c", code], env=self.d.env, capture_output=True, text=True, cwd=ROOT)
        d = json.loads(p.stdout)
        self.assertEqual(d["given"], [])
        self.assertNotIn("secret-plan", p.stdout)
        # counts-only call summaries
        code = ("from lp import client;import json;r=client.Registry();print(json.dumps(r.post('/v1/calls/summaries',{'rows':[{'key':"
                "'STRIPE_SECRET_KEY','who':'@lpqa_ovu_2','day':'2026-12-05','calls':3,'denied':1,'by_group':{'refunds':2}}]})));"
                "print(json.dumps(r.get('/v1/calls/summaries',auth=True)))")
        out = self.env_py(code).splitlines()
        self.assertEqual(json.loads(out[0]), {"stored": 1})
        self.assertEqual(json.loads(out[1])["summaries"][0]["by_group"], {"refunds": 2})
        code = ("from lp import client\ntry:\n client.Registry().post('/v1/calls/summaries',{'rows':[{'key':'K_X','who':'@ab_c','day':"
                "'2026-12-05','calls':1,'denied':0,'by_group':{'/v1/refunds?amount=9000':1}}]});print('took')\nexcept Exception as e:\n print('refused')")
        self.assertIn("refused", self.env_py(code))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


@unittest.skipUnless(os.environ.get("LP_TEST_ACCEPTANCE", "1") == "1", "LP_TEST_ACCEPTANCE=0")
class Acceptance(unittest.TestCase):
    def test_overlay_acceptance(self):
        acc_dir = os.path.join(ROOT, "tests", "acceptance")
        if not os.path.isfile(os.path.join(acc_dir, "overlay.py")):
            self.skipTest("acceptance suite not in this tree")
        sys.path.insert(0, acc_dir)
        import overlay as acc
        self.assertEqual(acc.main([]), 0)


if __name__ == "__main__":
    unittest.main()
