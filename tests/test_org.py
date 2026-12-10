"""Org evidence: LogicPacks re-runs a pack in a sandbox, the registry signs the record with a root-certified subkey, lp checks
the chain; on the public registry L2 needs that re-run (3/3), not the author's own runs."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import zipapp

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import ROOT, Registry, User  # noqa: E402
from lp import ed25519, org, orgkeys  # noqa: E402
from lp.util import LpError  # noqa: E402


class OrgEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-org-")
        cls.rsk, rpk = ed25519.generate()
        cls.roots = [{"kid": "test-root", "pub": rpk.hex(), "dev": True}]
        ssk, spk = ed25519.generate()
        cls.cert = orgkeys.make_cert("test-root", cls.rsk, spk.hex(), days=30, sub_kid="test-sub")
        cls.subfile = os.path.join(cls.base, "sub.json")
        json.dump({"secret": ssk.hex(), "pub": spk.hex(), "cert": cls.cert}, open(cls.subfile, "w"))
        os.environ["LP_ORG_SUBKEY"] = cls.subfile
        cls.reg = Registry(admins=("ops_t",))
        cls.w = User("author_t", cls.reg.url, cls.base)
        cls.ops = User("ops_t", cls.reg.url, cls.base)
        for u in (cls.w, cls.ops):
            u.env["LP_NO_NOTICES"] = "1"
            u.lp("login", "--handle", u.name)
        d = os.path.join(cls.base, "src", "wc")
        os.makedirs(os.path.join(d, "outcome"))
        open(os.path.join(d, "README.md"), "w").write("# Word count\n\nCounts words in a fixture file.\n")
        open(os.path.join(d, "wc.py"), "w").write("print(len(open('README.md').read().split()))\n")
        cls.w.lp("push", d, "--space", "author-tools")
        cls.pdir = os.path.join(cls.w.home, "spaces", "author-tools", "wc")
        cls.pyz = os.path.join(cls.base, "lp.pyz")
        src = os.path.join(cls.base, "pyzsrc")
        shutil.copytree(os.path.join(ROOT, "lp"), os.path.join(src, "lp"), ignore=shutil.ignore_patterns("__pycache__"))
        open(os.path.join(src, "__main__.py"), "w").write("import sys\nfrom lp.cli import main\nsys.exit(main())\n")
        zipapp.create_archive(src, cls.pyz)

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("LP_ORG_SUBKEY", None)
        for u in (cls.w, cls.ops):
            u.stop()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_1_chain(self):
        doc = orgkeys.sign_doc(ed25519.generate()[0], self.cert, {"x": 1, "issued_at": int(time.time())})
        with self.assertRaises(LpError):   # signed by a key that is not the certified subkey
            orgkeys.check_doc(doc, roots=self.roots)
        sk = bytes.fromhex(json.load(open(self.subfile))["secret"])
        doc = orgkeys.sign_doc(sk, self.cert, {"x": 1, "issued_at": int(time.time())})
        self.assertEqual(orgkeys.check_doc(doc, roots=self.roots)[0]["x"], 1)
        bad = dict(doc, payload={"x": 2, "issued_at": doc["payload"]["issued_at"]})
        with self.assertRaises(LpError):
            orgkeys.check_doc(bad, roots=self.roots)
        with self.assertRaises(LpError):   # unknown root
            orgkeys.check_doc(doc, roots=[{"kid": "test-root", "pub": ed25519.generate()[1].hex()}])
        with self.assertRaises(LpError):   # outside the certificate's validity
            orgkeys.check_doc(orgkeys.sign_doc(sk, self.cert, {"issued_at": int(time.time()) + 90 * 86400}), roots=self.roots)

    def test_2_rerun_signs_and_levels(self):
        res = org.run_in_sandbox(self.pdir, "local", 3, local_pyz=self.pyz)
        self.assertEqual([r["ok"] for r in res["runs"]], [True, True, True], res)
        from lp.verify import evidence_hash
        self.assertEqual(res["evidence_hash"], evidence_hash(self.pdir), "computed inside the sandbox from the pristine copy")
        os.environ["LP_REVIEWERS_VETTED_ONLY"] = "1"
        try:
            lv = lambda: [p for p in self.reg.reg.with_levels(*self._space())][0]   # noqa: E731
            self.assertEqual((lv()["verification"], lv()["org_rerun"]), ("L1", False), "author's own 3/3 is not enough")
            rec = {"space": "author-tools", "pack": "wc", "version": "0.1.0", "evidence_hash": res["evidence_hash"],
                   "runs": res["runs"], "runner": res["runner"]}
            import subprocess
            code = ("import json,sys; from lp import client; print(json.dumps(client.Registry().post('/v1/admin/evidence', %r, auth=True)))" % rec)
            p = subprocess.run([sys.executable, "-c", code], env=self.w.env, capture_output=True, text=True, cwd=ROOT)
            self.assertIn("admin only", p.stderr, "only LogicPacks ops can submit evidence")
            p = subprocess.run([sys.executable, "-c", code], env=self.ops.env, capture_output=True, text=True, cwd=ROOT)
            self.assertEqual(json.loads(p.stdout)["ok_runs"], 3, p.stderr)
            self.assertEqual((lv()["verification"], lv()["org_rerun"]), ("L2", True))
            doc = json.loads(self.w.lp("pack", "evidence", "author-tools/wc", "--json", check=False).stdout or "{}") or None
            e = json.loads(self.reg.reg.q("select doc from org_evidence")[0]["doc"])
            payload, root = orgkeys.check_doc(e, roots=self.roots)
            self.assertEqual((payload["ok_runs"], payload["total_runs"], payload["submitted_by"]), (3, 3, "ops_t"))
            del doc
        finally:
            os.environ.pop("LP_REVIEWERS_VETTED_ONLY", None)

    def test_3_org_rerun_lifts_a_low_claim(self):
        """documents-toolkit: pushed from a machine without chrome (claim L0, no local runs), sandbox passed 3/3 -> L2."""
        s, ps = self._space()
        p = [x for x in ps if x["name"] == "wc"][0]
        low = dict(p, verification="L0", reliability={"ok": 0, "total": 0})
        os.environ["LP_REVIEWERS_VETTED_ONLY"] = "1"
        try:
            self.assertTrue(self.reg.reg.org_ok(s, low), "test_2 recorded the org re-run for this evidence")
            self.assertEqual(self.reg.reg.effective_level(s, low)[0], "L2")
            self.assertEqual(self.reg.reg.effective_level(s, dict(low, verification="L1", reliability={"ok": 1, "total": 1}))[0], "L2")
            other = dict(low, evidence_hash="sha256:" + "0" * 64)
            self.assertEqual(self.reg.reg.effective_level(s, other)[0], "L0", "a re-run of different evidence does not count")
            self.assertEqual(self.reg.reg.effective_level(s, dict(low, evidence_hash=None))[0], "L0", "no evidence hash: no lift")
        finally:
            os.environ.pop("LP_REVIEWERS_VETTED_ONLY", None)
        self.assertEqual(self.reg.reg.effective_level(s, low)[0], "L0", "outside the public registry the claim rules as before")

    def _space(self):
        s = self.reg.reg.q("select * from spaces where id='author-tools'", one=True)
        return s, json.loads(s["packs"])


if __name__ == "__main__":
    unittest.main()
