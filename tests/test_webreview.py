"""Reviewing in the browser (registry/webreview.py): passkey or password sign-up, a machine run ticket the machine reports
on, approve confirmed with the passkey or the password, pinning either, security reviews kept private."""
import json
import os
import sys
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import Registry  # noqa: E402
from lp import webauthn  # noqa: E402

NOTES = "Ran review-check in the machine, all three runs passed and the journal balanced."
OUT = "check 1/3 ok\ncheck 2/3 ok\ncheck 3/3 ok\nPASSED 3/3"
EH = "sha256:" + "ab" * 32


class WebReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop("LP_TURNSTILE_SECRET", None)
        os.environ.pop("LP_SANDBOX_NETS", None)
        cls.reg = Registry(admins=("admin",))
        r = cls.reg.reg
        r.q("insert into users(handle, pubkey, created) values('author1', 'x', 0)")
        packs = [
            {"name": "books", "version": "1.0.0", "summary": "turn a bank CSV into journal lines", "tools": ["python3"],
             "verification": "L2", "reliability": {"ok": 3, "total": 3}, "evidence_hash": EH, "authored_by": "agent:content"},
            {"name": "needs-key", "version": "1.0.0", "summary": "posts to an API", "tools": ["python3"], "env": ["API_KEY"],
             "verification": "L2", "reliability": {"ok": 3, "total": 3}, "evidence_hash": EH, "authored_by": "agent:content"},
            {"name": "web-app", "version": "2.0.0", "summary": "a node app", "tools": ["node", "npx"],
             "verification": "L2", "reliability": {"ok": 3, "total": 3}, "evidence_hash": EH, "authored_by": "human:@author1"},
        ]
        r.q("insert into spaces(id, owner, title, category, visibility, packs, updated) values(?,?,?,?,?,?,?)",
            ("acct-public", "author1", "Accounting", "data", "public-approved", json.dumps(packs), 0))
        for p in packs:
            r.q("insert into org_evidence(space, pack, version, evidence_hash, ok_runs, total_runs, doc, created) values(?,?,?,?,3,3,'{}',0)",
                ("acct-public", p["name"], p["version"], EH))

    @classmethod
    def tearDownClass(cls):
        cls.reg.close()

    def setUp(self):
        self.reg.reg.RL.clear()   # rate limits are per address; every test here comes from 127.0.0.1

    # -------------------------------------------------------------------------------------------- helpers
    def call(self, path, body=None, expect=200):
        req = urllib.request.Request(self.reg.url + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "text/plain;charset=UTF-8"})
        try:
            with urllib.request.urlopen(req) as r:
                code, out, hdr = r.status, json.loads(r.read()), dict(r.headers)
        except urllib.error.HTTPError as e:
            code, out, hdr = e.code, json.loads(e.read()), dict(e.headers)
        self.assertEqual(code, expect, out)
        self.last_headers = hdr
        return out

    def auth(self):
        return webauthn.SoftAuthenticator("localhost", self.reg.url.replace("127.0.0.1", "localhost"))

    def signup_pw(self, h, pw="correct horse battery"):
        return self.call("/v1/web/signup", {"handle": h, "method": "password", "password": pw, "turnstile": "x"})

    def signup_pk(self, h):
        a = self.auth()
        s = self.call("/v1/web/signup", {"handle": h, "method": "passkey", "turnstile": "x"})
        o = s["passkey"]["options"]
        self.assertEqual(o["mode"], "register")
        self.call("/v1/web/passkey", {"token": s["token"], "presence": s["passkey"]["presence"], "credential": a.create(o["challenge"])})
        return s, a

    def report(self, ticket, ok=True, eh=EH):
        return self.call("/v1/sandbox/report", {"ticket": ticket, "ok": ok, "runs_ok": 3 if ok else 1, "runs_total": 3,
                                                "evidence_hash": eh, "output": "\x1b[32mPASSED\x1b[0m 3/3"})

    def level(self, pack="books"):
        s = self.reg.reg.q("select * from spaces where id='acct-public'", one=True)
        p = [x for x in json.loads(s["packs"]) if x["name"] == pack][0]
        return self.reg.reg.effective_level(s, p)[0]

    def pin(self, data):
        return self.reg.reg.presence_route("POST", ["v1", "admin", "reviewers"], {}, data, "admin", lambda: "admin", {})

    # -------------------------------------------------------------------------------------------- tests
    def test_1_pack_list(self):
        out = self.call("/v1/web/packs")
        names = [p["pack"] for p in out["packs"]]
        self.assertEqual(names, ["books"], "suggestions: no keys, tools a machine has, one per space")
        self.assertEqual(self.last_headers.get("Access-Control-Allow-Origin"), "*")
        allp = self.call("/v1/web/packs?q=node")["packs"]
        self.assertEqual([(p["pack"], p["image"], p["runs_here"]) for p in allp], [("web-app", "node", True)])
        self.assertEqual(self.call("/v1/web/packs?q=api")["packs"][0]["runs_here"], False)
        self.assertEqual(self.call("/v1/web/packs?q=node&me=author1")["packs"], [], "a reviewer never sees their own packs")

    def test_2_signup_rules(self):
        e = self.call("/v1/web/signup", {"handle": "my-name", "method": "password", "password": "x" * 12}, expect=400)
        self.assertIn("No hyphens", e["error"])
        self.assertIn("my_name", e["error"])
        e = self.call("/v1/web/signup", {"handle": "shortpw", "method": "password", "password": "x" * 11}, expect=400)
        self.assertIn("12 characters", e["error"])
        s = self.signup_pw("pwrev", pw="AKIA-not-a-key 12345 é")
        self.assertTrue(s["rid"].startswith("rv_") and len(s["rid"]) == 9)
        a = self.reg.reg.q("select * from web_accounts where handle='pwrev'", one=True)
        self.assertTrue(a["pw_hash"].startswith("scrypt$"))
        self.assertNotIn("12345", a["pw_hash"])
        self.call("/v1/web/signup", {"handle": "pwrev", "method": "password", "password": "y" * 12}, expect=409)
        self.call("/v1/web/login", {"handle": "pwrev", "password": "wrong password!!"}, expect=401)
        t = self.call("/v1/web/login", {"handle": "pwrev", "password": "AKIA-not-a-key 12345 é"})["token"]
        me = self.call("/v1/web/me", {"token": t})
        self.assertEqual((me["handle"], me["method"], me["rid"]), ("pwrev", "password", s["rid"]))
        self.call("/v1/web/me", {"token": "lpw_nope"}, expect=401)
        for _ in range(8):
            self.call("/v1/web/login", {"handle": "pwrev", "password": "wrong password!!"}, expect=401)
        self.call("/v1/web/login", {"handle": "pwrev", "password": "wrong password!!"}, expect=429)

    def test_3_turnstile_required_when_configured(self):
        os.environ["LP_TURNSTILE_SECRET"] = "1x0000000000000000000000000000000AA"
        try:
            e = self.call("/v1/web/signup", {"handle": "botty", "method": "password", "password": "z" * 12}, expect=403)
            self.assertIn("human check", e["error"])
        finally:
            os.environ.pop("LP_TURNSTILE_SECRET")

    def test_4_passkey_signup_and_login(self):
        s, a = self.signup_pk("pkrev")
        self.assertEqual(len(self.reg.reg.passkeys_of("pkrev")), 1)
        lo = self.call("/v1/web/login", {"handle": "pkrev", "method": "passkey"})
        t = self.call("/v1/web/login/passkey", {"presence": lo["presence"], "credential": a.get(lo["options"]["challenge"])})["token"]
        self.assertEqual(self.call("/v1/web/me", {"token": t})["has_passkey"], True)
        # the same confirmation cannot sign in twice
        self.call("/v1/web/login/passkey", {"presence": lo["presence"], "credential": a.get(lo["options"]["challenge"])}, expect=409)

    def test_5_password_approve_needs_the_machine_report(self):
        s = self.signup_pw("pwappr")
        tok = s["token"]
        run = self.call("/v1/web/run", {"token": tok, "space": "acct-public", "pack": "books"})
        self.assertEqual((run["cmd"], run["image"], run["evidence_hash"]), ("review-check", "base", EH))
        body = {"token": tok, "ticket": run["ticket"], "verdict": "approve", "inputs": "fixture bank.csv", "outputs": OUT,
                "notes": NOTES, "password": "correct horse battery"}
        e = self.call("/v1/web/review", body, expect=409)
        self.assertIn("review-check", e["error"])
        # reports only from the machines' addresses when set
        os.environ["LP_SANDBOX_NETS"] = "198.51.100.0/24"
        try:
            self.call("/v1/sandbox/report", {"ticket": run["ticket"], "ok": True, "runs_ok": 3, "runs_total": 3, "evidence_hash": EH},
                      expect=403)
        finally:
            os.environ.pop("LP_SANDBOX_NETS")
        # a report of other files never lets approve through (the hash comes from the machine, not the paste)
        self.report(run["ticket"], eh="sha256:" + "cd" * 32)
        self.assertIn("not pass", self.call("/v1/web/review", body, expect=409)["error"])
        r = self.report(run["ticket"])
        self.assertTrue(r["ok"] and r["evidence_matches"])
        st = self.call("/v1/web/run/status", {"token": tok, "ticket": run["ticket"]})
        self.assertEqual(st["output"], "PASSED 3/3", "terminal colours stripped")
        self.call("/v1/web/review", dict(body, password="wrong password!!"), expect=401)
        self.call("/v1/web/review", dict(body, notes="ok"), expect=400)
        out = self.call("/v1/web/review", body)
        self.assertEqual((out["confirmed_with"], out["rid"], out["counts_now"]), ("password", s["rid"], False))
        pub = self.call("/v1/reviews?space=acct-public&pack=books")["reviews"]
        mine = [x for x in pub if x["reviewer"] == "pwappr"][0]
        self.assertEqual((mine["confirmed_with"], mine["via"], mine["kind"]), ("password", "web", "human"))
        self.assertIn("PASSED 3/3", mine["evidence"])
        # pasted text is still scanned for keys
        e = self.call("/v1/web/review", dict(body, outputs=OUT + "\nAKIAABCDEFGHIJKLMNOP"), expect=422)
        self.assertIn("secret", e["error"])

    def test_6_passkey_approve_and_pinning_to_L3(self):
        os.environ["LP_REVIEWERS_VETTED_ONLY"] = "1"
        try:
            self.assertEqual(self.level(), "L2")
            s, a = self.signup_pk("pkappr")
            run = self.call("/v1/web/run", {"token": s["token"], "space": "acct-public", "pack": "books"})
            self.report(run["ticket"])
            body = {"token": s["token"], "ticket": run["ticket"], "verdict": "approve", "outputs": OUT, "notes": NOTES}
            st = self.call("/v1/web/review/start", body)
            cred = a.get(st["options"]["challenge"])
            # the confirmation binds this exact review: other notes are refused
            self.call("/v1/web/review", dict(body, notes=NOTES + " Changed.", presence=st["presence"], credential=cred), expect=403)
            st = self.call("/v1/web/review/start", body)
            out = self.call("/v1/web/review", dict(body, presence=st["presence"], credential=a.get(st["options"]["challenge"])))
            self.assertEqual(out["confirmed_with"], "passkey")
            self.assertEqual(self.level(), "L2", "not pinned yet: a community review")
            # pin by reviewer id (one passkey on the account) -> L3
            r = self.pin({"rid": s["rid"], "type": "packs"})
            self.assertEqual((r["vetted"], r["method"]), ("pkappr", "passkey"))
            self.assertEqual(self.level(), "L3")
            pub = self.call("/v1/reviewers")
            self.assertIn({"handle": "pkappr", "method": "passkey", "type": "packs"}, pub["details"])
            # a security-only pin does not raise packs
            self.pin({"rid": s["rid"], "type": "security"})
            self.assertEqual(self.level(), "L2")
            self.reg.reg.q("delete from reviewers")
            # a password reviewer: pin the password; their earlier approve then counts
            pw = self.reg.reg.q("select rid from web_accounts where handle='pwappr'", one=True)
            if pw:
                r = self.pin({"handle": "pwappr", "method": "password", "type": "both"})
                self.assertEqual(r["method"], "password")
                self.assertEqual(self.level(), "L3")
                # a passkey user cannot be pinned as a password one
                with self.assertRaises(Exception):
                    self.pin({"handle": "pkappr", "method": "password"})
        finally:
            os.environ.pop("LP_REVIEWERS_VETTED_ONLY", None)
            self.reg.reg.q("delete from reviewers")

    def test_7_author_cannot_review_own_pack(self):
        self.reg.reg.q("insert or ignore into web_accounts(handle, rid, method, created) values('author1', 'rv_author', 'passkey', 0)")
        tok = self.reg.reg._new_session("author1")
        e = self.call("/v1/web/run", {"token": tok, "space": "acct-public", "pack": "web-app"}, expect=403)
        self.assertIn("You wrote this pack", e["error"])

    def test_8_security_reviews_private_counts_public(self):
        s = self.signup_pw("secrev")
        body = {"token": s["token"], "area": "network", "tried": "ping -f 1.1.1.1 -> limited to 5/s; nc 203.0.113.7 22 -> refused",
                "result": "held", "severity": "none", "notes": "egress limits held"}
        self.call("/v1/web/security", dict(body, area="kernel"), expect=400)
        self.call("/v1/web/security", dict(body, tried="x"), expect=400)
        out = self.call("/v1/web/security", body)
        self.assertEqual((out["rid"], out["private"]), (s["rid"], True))
        self.call("/v1/web/security", dict(body, result="finding", severity="high", tried="secret finding details: escape via X"))
        pub = self.call("/v1/security-reviews")
        self.assertEqual(pub["areas"]["network"]["count"], 2)
        self.assertNotIn("escape via X", json.dumps(pub))
        adm = self.reg.reg.web_admin_route("GET", ["v1", "admin", "security-reviews"], {}, "admin", lambda: "admin")
        self.assertEqual(len(adm["security_reviews"]), 2)
        with self.assertRaises(Exception):
            self.reg.reg.web_admin_route("GET", ["v1", "admin", "security-reviews"], {}, "secrev", lambda: "secrev")
        n = self.reg.reg.q("select count(*) n from notifications where handle='admin' and kind='security'", one=True)["n"]
        self.assertEqual(n, 2)

    def test_9_deleting_a_user_removes_web_rows(self):
        s = self.signup_pw("gonerev")
        self.call("/v1/web/run", {"token": s["token"], "space": "acct-public", "pack": "books"})
        r = self.reg.reg
        import types
        try:   # the real route, as an admin
            r.authenticate = types.MethodType(lambda self, *a: "admin", r)
            out = r.handle("DELETE", "/v1/users/gonerev", {}, b"")
        finally:
            del r.authenticate
        self.assertEqual(out["deleted"], "gonerev")
        for t, c in (("web_accounts", "handle"), ("web_sessions", "handle"), ("sandbox_runs", "handle")):
            self.assertEqual(r.q("select count(*) n from %s where %s='gonerev'" % (t, c), one=True)["n"], 0, t)


if __name__ == "__main__":
    unittest.main()
