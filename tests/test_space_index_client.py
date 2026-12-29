"""lp's side of r2-packs-space-index-leaks-all-packs: fetch_space keeps index entries only for packs the reader can read (even
when an older registry serves the owner's whole index), and lp push no longer uploads the pack index in `_space`."""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import maintain, simple  # noqa: E402

CONF = "Confidential: offer 2.1M to Acme on Jan 9."
OLD_INDEX = ("<!-- lp:generated:start -->\n# s: pack index\n\n## deals\n\n### acme 0.1.0\n\n%s\n\n- keys: ACME_KEY\n\n"
             "### pub1 0.1.0\n\nok pack\n\n- keys: none\n\n## other\n\n### gone 0.2.0\n\nremoved pack\n<!-- lp:generated:end -->\n" % CONF)
OLD_README = ("# s\n\nOwner prose.\n\n<!-- lp:generated:start -->\n## Packs\n\n### deals\n\n| Pack | Version | Summary | Keys | Checks |\n"
              "|---|---|---|---|---|\n| [acme](acme/) | 0.1.0 | %s | ACME_KEY | ok |\n| [pub1](pub1/) | 0.1.0 | ok pack | - | ok |\n"
              "<!-- lp:generated:end -->\n" % CONF)
SERVED = [{"path": "space.yaml", "text": "id: s\nowner: o\n"}, {"path": "README.md", "text": OLD_README},
          {"path": "AGENTS.md", "text": "# a\n"}, {"path": "INDEX.md", "text": OLD_INDEX}]


def info(role, names):
    return {"id": "s", "title": "S", "category": "testing", "visibility": "private", "owner": "o", "role": role,
            "env": ["ACME_KEY", "PUB_KEY"],
            "packs": [{"name": n, "version": "0.1.0", "summary": "ok pack" if n == "pub1" else CONF, "category": "deals",
                       "env": ["PUB_KEY"] if n == "pub1" else ["ACME_KEY"]} for n in names]}


class Client(unittest.TestCase):
    def test_pack_reader_never_writes_served_text(self):
        out = simple.space_top_files(info("pack", ["pub1"]), SERVED)
        self.assertEqual(set(out), set(simple.SPACE_TOP))
        t = "\n".join(out.values())
        self.assertIn("### pub1 0.1.0", t)
        for bad in ("acme", "Confidential", "ACME_KEY", "gone", "Owner prose"):
            self.assertNotIn(bad, t, bad)
        self.assertIn("PUB_KEY", out["space.yaml"])

    def test_whole_space_reader_keeps_prose_drops_removed_packs(self):
        out = simple.space_top_files(info("owner", ["acme", "pub1"]), SERVED)
        self.assertIn("Owner prose.", out["README.md"])
        self.assertIn("### acme 0.1.0", out["INDEX.md"])
        self.assertIn("### pub1 0.1.0", out["INDEX.md"])
        self.assertNotIn("gone", out["INDEX.md"], "a pack the registry no longer lists is dropped")
        self.assertIn("## other", out["INDEX.md"])
        self.assertTrue(out["INDEX.md"].rstrip().endswith(maintain.END))
        out = simple.space_top_files(info("read", ["pub1"]), SERVED)
        self.assertNotIn("acme", out["INDEX.md"] + out["README.md"])
        self.assertIn("| [pub1](pub1/)", out["README.md"])
        self.assertIn("### deals", out["README.md"], "README category headings stay")

    def test_push_uploads_no_index(self):
        d = tempfile.mkdtemp()
        try:
            for f in SERVED:
                with open(os.path.join(d, f["path"]), "w", encoding="utf-8") as fh:
                    fh.write(f["text"])
            up = simple.space_upload_files(d)
            self.assertEqual([f["path"] for f in up], ["space.yaml", "README.md", "AGENTS.md"])
            t = "\n".join(f["text"] for f in up)
            self.assertNotIn("Confidential", t)
            self.assertNotIn("acme", t)
            self.assertIn("Owner prose.", t)
            self.assertIn(maintain.START, t)
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
