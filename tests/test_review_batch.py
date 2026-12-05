"""Agent-authored packs reviewed by their human owner, batch (grid) review, evidence hash binding, stats honesty."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import ROOT, Registry, User  # noqa: E402

NOTE = "Opened the evidence grid row, output matches the goal, checks look independent of the code."


class ReviewBatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-rb-")
        cls.reg = Registry()
        cls.w = User("ada", cls.reg.url, cls.base)
        cls.w.env["LP_NO_NOTICES"] = "1"
        cls.w.lp("login", "--handle", "ada")
        cls.packs = {}
        for name, authored in (("agent-one", "agent:content"), ("agent-two", "agent:content"), ("own-pack", None)):
            d = os.path.join(cls.base, "src", name)
            os.makedirs(d)
            open(os.path.join(d, "README.md"), "w").write("# %s\n\nCounts words in a file for %s.\n" % (name, name))
            open(os.path.join(d, "wc.py"), "w").write("print(4)\n")
            out = cls.w.lp("push", d, *(["--authored-by", authored] if authored else [])).stdout
            cls.packs[name] = out
        cls.db = sqlite3.connect(os.path.join(cls.reg.dir, "r.db"))
        cls.db.execute("update spaces set visibility='public-approved'")
        cls.db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.w.stop()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def stats(self):
        return json.loads(urllib.request.urlopen(self.reg.url + "/v1/stats").read())

    def apply(self, decisions, human):
        f = os.path.join(self.base, "decisions.json")
        json.dump(decisions, open(f, "w"))
        p = self.w.lp_tty("review", "apply", f, "--json", human=human)
        return p.returncode, p.stdout, p.stderr

    def test_grid_review_flow(self):
        for n in ("agent-one", "agent-two", "own-pack"):
            self.assertIn("passed 3 of 3 runs", self.packs[n])
            self.assertIn("Level L2", self.packs[n])
        st = self.stats()
        self.assertEqual(st["headline"], {"verified_outcomes_L2plus": 3, "human_verified_L3plus": 0})
        q = {x["pack"]: x for x in json.loads(self.w.lp("review", "queue", "--json").stdout)["queue"]}
        self.assertEqual(q["agent-one"]["authored_by"], "agent:content")
        self.assertTrue(q["agent-one"]["evidence_hash"].startswith("sha256:"))
        ref = lambda n: "%s/%s@%s" % (q[n]["space"], n, q[n]["version"])   # noqa: E731
        dec = {"mode": "grid", "notes": NOTE, "decisions": [
            {"pack": ref("agent-one"), "verdict": "approve", "evidence_hash": q["agent-one"]["evidence_hash"]},
            {"pack": ref("agent-two"), "verdict": "reject", "evidence_hash": q["agent-two"]["evidence_hash"],
             "notes": "Output is hard-coded: wc.py prints 4 whatever the input is, so it does not count words."},
            {"pack": ref("own-pack"), "verdict": "approve", "evidence_hash": q["own-pack"]["evidence_hash"]}]}
        # an agent (no terminal) cannot record human reviews
        f = os.path.join(self.base, "d0.json")
        json.dump(dec, open(f, "w"))
        p = subprocess.run([sys.executable, "-m", "lp", "review", "apply", f], env=self.w.env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, cwd=ROOT, start_new_session=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("run it yourself in a terminal", p.stderr)
        # at a (pseudo) terminal but nobody touches the passkey (an agent faking a terminal): nothing recorded
        code, out, err = self.apply(dec, None)
        self.assertNotEqual(code, 0)
        self.assertIn("not confirmed with your passkey", err)
        self.assertEqual(self.stats()["headline"]["human_verified_L3plus"], 0)
        # the person confirms with their passkey (first time: it is created, then used)
        code, out, err = self.apply(dec, "confirm")
        self.assertEqual(self.w.confirmed, [["register", "assert"]])
        self.assertEqual(code, 0, err)
        r = json.loads(out[out.index("{"):])
        self.assertEqual(r["recorded"], 3)
        self.assertEqual(r["registry"]["saved"], 3)
        self.assertEqual(r["registry"]["counted"], 1, "agent-one counts; own-pack is the owner's own writing; reject never counts")
        st = self.stats()
        self.assertEqual(st["headline"], {"verified_outcomes_L2plus": 3, "human_verified_L3plus": 1})
        self.assertEqual(st["human_review_modes"], {"single": 0, "grid": 1})
        self.assertEqual(st["owner_reviewed_L3plus"], 1)
        # one source of truth: the space read shows the same L3, and the queue no longer lists it
        sp = json.loads(urllib.request.urlopen(self.reg.url + "/v1/spaces/" + q["agent-one"]["space"]).read())
        lv1 = {x["name"]: x for x in sp["packs"]}
        self.assertEqual(lv1["agent-one"]["verification"], "L3")
        self.assertEqual(lv1["agent-one"]["approvals"], ["ada"])
        self.assertEqual(lv1["own-pack"]["verification"], "L2")
        self.assertNotIn("agent-one", [x["pack"] for x in json.loads(self.w.lp("review", "queue", "--json").stdout)["queue"]])
        # reject reasons visible to the owner
        lst = self.w.lp("review", "list", ref("agent-two").split("@")[0]).stdout
        self.assertIn("hard-coded", lst)
        self.assertIn("grid", lst)
        # the pack changes after the review: L3 drops back to L2, locally and on the registry
        d = json.loads(subprocess.run([sys.executable, "-c", "import json,sys;from lp import verify,packs;"
                                       "print(json.dumps(verify.level(packs.resolve_pack(sys.argv[1]))))", ref("agent-one").split("@")[0]],
                                      env=self.w.env, capture_output=True, text=True, cwd=ROOT).stdout)
        self.assertEqual(d["code"], "L3")
        self.assertEqual(d["review_modes"], ["grid"])
        src = os.path.join(self.base, "src", "agent-one")
        open(os.path.join(src, "wc.py"), "w").write("import sys\nprint(len(open(sys.argv[1]).read().split()) if len(sys.argv) > 1 else 4)\n")
        out = self.w.lp("push", src).stdout
        self.assertIn("Level L2", out)
        self.db.execute("update spaces set visibility='public-approved'")
        self.db.commit()
        st = self.stats()
        self.assertEqual(st["headline"]["human_verified_L3plus"], 0, st)


class StatsHonesty(unittest.TestCase):
    def test_private_and_one_run_claims_do_not_count(self):
        reg = Registry()
        try:
            db = sqlite3.connect(os.path.join(reg.dir, "r.db"))
            three = {"ok": 3, "total": 3}
            pub = [{"name": "a", "version": "1", "verification": "L2", "reliability": three, "outcome_id": "o1"},
                   {"name": "b", "version": "1", "verification": "L2", "reliability": {"ok": 1, "total": 1}, "outcome_id": "o2"},
                   {"name": "c", "version": "1", "verification": "L2", "outcome_id": "o3"},
                   {"name": "d", "version": "1", "verification": "L3", "reliability": three, "outcome_id": "o4"}]
            priv = [{"name": "e", "version": "1", "verification": "L2", "reliability": three, "outcome_id": "o5"}]
            for sid, vis, pk in (("pub", "public-approved", pub), ("priv", "private", priv)):
                db.execute("insert into spaces(id, owner, visibility, packs, category, title, updated) values(?,?,?,?,?,?,?)",
                           (sid, "alice", vis, json.dumps(pk), "data", sid, 0))
            db.commit()
            st = json.loads(urllib.request.urlopen(reg.url + "/v1/stats").read())
            self.assertEqual(st["scope"], "public")
            self.assertEqual(st["packs"], 4)
            self.assertEqual(st["levels"], {"L0": 0, "L1": 2, "L2": 2, "L3": 0, "L4": 0})
            self.assertEqual(st["headline"], {"verified_outcomes_L2plus": 2, "human_verified_L3plus": 0})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(reg.url + "/v1/stats?scope=all")
            self.assertEqual(cm.exception.code, 403)
        finally:
            reg.close()


if __name__ == "__main__":
    unittest.main()
