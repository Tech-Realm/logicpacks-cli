"""Verification levels L0-L4, evidence lint, and registry stats (unique outcomes, per-level counts)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import lint, maintain, scaffold, verify  # noqa: E402


def ok(name="c"):
    return [{"name": name, "ok": True, "secs": 0.1}]


class Levels(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.environ["LP_HOME"] = os.path.join(self.d, "home")
        scaffold.init_space(os.path.join(self.d, "sp"), "sp", "Sp", "data", "alice", "private")
        scaffold.new_pack(os.path.join(self.d, "sp"), "p1", "data")
        self.p = os.path.join(self.d, "sp", "p1")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_l0_to_l4(self):
        self.assertEqual(verify.level(self.p)["code"], "L0")
        maintain.record_results(self.p, "0.1.0", [{"name": "c", "ok": False}])
        self.assertEqual(verify.level(self.p)["code"], "L1")
        maintain.record_results(self.p, "0.1.0", ok())
        lv = verify.level(self.p)
        self.assertEqual(lv["code"], "L1", "one passing run is not L2")
        self.assertIn("--runs 2", lv["next"])
        for _ in range(2):
            maintain.record_results(self.p, "0.1.0", ok())
        lv = verify.level(self.p)
        self.assertEqual(lv["code"], "L2", "3 of 3 runs in a row")
        self.assertEqual(lv["reliability"], {"ok": 3, "total": 4})
        # 3 distinct inputs, still one environment: not reproducible
        for i in range(3):
            maintain.record_results(self.p, "0.1.0", ok(), extra_env={"LP_IN_FILE": "f%d.csv" % i})
        self.assertFalse(verify.level(self.p)["reproducible"])
        # a second environment's run (another machine) recorded in history
        rp = os.path.join(self.p, "outcome", "results.json")
        d = json.load(open(rp))
        d["0.1.0"]["history"].append(dict(d["0.1.0"]["history"][-1], env="windows-1234abcd", run="r_other"))
        json.dump(d, open(rp, "w"))
        lv = verify.level(self.p)
        self.assertTrue(lv["reproducible"])
        self.assertEqual(lv["code"], "L2", "L4 still needs a human approval (L3) first")

    def test_evidence_lint_warns_never_fails(self):
        rep, _ = lint.lint(self.p)
        self.assertFalse(rep.errors, rep.errors)
        self.assertTrue(any("evidence fields missing" in w["msg"] for w in rep.warnings))
        py = os.path.join(self.p, "pack.yaml")
        with open(py, "a") as f:
            f.write("outcome_id: Not A Slug\n")
        rep, _ = lint.lint(self.p)
        self.assertTrue(any("outcome_id" in e["msg"] for e in rep.errors))


class Stats(unittest.TestCase):
    def test_unique_outcomes_and_levels(self):
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        from helpers import Registry
        import urllib.request
        reg = Registry()
        try:
            from registry import server  # noqa: F401
            import sqlite3
            db = sqlite3.connect(os.path.join(reg.dir, "r.db"))
            three = {"ok": 3, "total": 3}
            packs = [{"name": "store-a", "version": "1", "verification": "L2", "outcome_id": "place-order", "reliability": three},
                     {"name": "store-b", "version": "1", "verification": "L2", "outcome_id": "place-order", "reliability": three},
                     {"name": "store-c", "version": "1", "verification": "L0", "outcome_id": "place-order"},
                     {"name": "solo", "version": "1", "verification": "L1"},
                     {"name": "claims-l3", "version": "1", "verification": "L3", "reliability": three}]
            db.execute("insert into spaces(id, owner, visibility, packs, category, title, updated) values(?,?,?,?,?,?,?)",
                       ("sp", "alice", "public-approved", json.dumps(packs), "data", "Sp", 0))
            db.commit()
            st = json.loads(urllib.request.urlopen(reg.url + "/v1/stats").read())
            self.assertEqual(st["packs"], 5)
            self.assertEqual(st["unique_outcomes"], 3)   # place-order, sp/solo, sp/claims-l3
            # an L3 claim without a registry-recorded non-owner approve counts as L2
            self.assertEqual(st["levels"], {"L0": 1, "L1": 1, "L2": 3, "L3": 0, "L4": 0})
            self.assertEqual(st["headline"], {"verified_outcomes_L2plus": 2, "human_verified_L3plus": 0})
        finally:
            reg.close()


if __name__ == "__main__":
    unittest.main()
