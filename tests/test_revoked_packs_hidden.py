"""r2-packs-revoked-packs-still-searchable: once a pack is unshared (or its space left or unshared), its downloaded copy is not
found by `lp pack find`, not returned by MCP search_packs and not run by `lp pack use` / get_pack. Two users, a local registry."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import ROOT, Registry, User  # noqa: E402


class Revoked(unittest.TestCase):
    def test_unshared_pack_is_gone_from_find_search_and_use(self):
        base = tempfile.mkdtemp(prefix="lp-revoked-")
        reg = Registry()
        o, g = User("rvqa_own", reg.url, base), User("rvqa_guest", reg.url, base)
        try:
            for u in (o, g):
                u.env["LP_NO_NOTICES"] = "1"
                u.lp("login", "--handle", u.name)
            for name in ("ok-dot", "keep-me"):
                d = os.path.join(base, "src", name)
                os.makedirs(d)
                with open(os.path.join(d, "README.md"), "w") as f:
                    f.write("# %s\n\nCounts the words in a revoked test file.\n" % name)
                with open(os.path.join(d, "wc.py"), "w") as f:
                    f.write("print(4)\n")
                o.lp("push", d)
                o.lp("share", name, "@rvqa_guest")
            g.accept_invites()
            g.lp("space", "sync", "rvqa-own-packs")

            def found():
                return sorted(p["name"] for p in json.loads(g.lp("pack", "find", "--json").stdout)["packs"] if p.get("space") == "rvqa-own-packs")

            def searched():
                code = "import json, sys; sys.path.insert(0, %r); from lp import mcp; print(json.dumps(mcp.search_packs('keep dot')))" % ROOT
                p = subprocess.run([sys.executable, "-c", code], env=g.env, capture_output=True, text=True, timeout=120, cwd=ROOT)
                return sorted(r["pack"] for r in json.loads(p.stdout.strip().splitlines()[-1])["results"])
            self.assertEqual(found(), ["keep-me", "ok-dot"])
            o.lp("unshare", "ok-dot", "@rvqa_guest")
            g.lp("space", "sync", "rvqa-own-packs")
            self.assertEqual(found(), ["keep-me"])
            self.assertNotIn("rvqa-own-packs/ok-dot", searched())
            self.assertIn("rvqa-own-packs/keep-me", searched())
            r = g.lp("pack", "use", "rvqa-own-packs/ok-dot", check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("removed: you no longer have access", r.stderr)
            self.assertEqual(g.lp("pack", "use", "rvqa-own-packs/keep-me", check=False).returncode, 0)
            o.lp("share", "ok-dot", "@rvqa_guest")          # shared again: found again after the next sync
            g.accept_invites()
            g.lp("space", "sync", "rvqa-own-packs")
            self.assertEqual(found(), ["keep-me", "ok-dot"])
        finally:
            for u in (o, g):
                u.stop()
            reg.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
