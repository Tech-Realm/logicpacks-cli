"""Ledgers (LEDGERS-SPEC.md) end to end with two users and their agents, on a local registry:
create, share, accept, read, add a note, an issue with env info on a pack, the inbox, a fix that bumps the pack with a
changelog line and closes the issue, unshare, the secret gate, the public core ledger, and adopting a Cherry-style folder."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import Registry, User  # noqa: E402

FAKE = "sk-" + "proj-" + "Q7w" * 16


def js(p):
    return json.loads(p.stdout)


class Ledgers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-led-")
        cls.reg = Registry(admins=("lp_admin",))
        cls.w = User("ada_test", cls.reg.url, cls.base)
        cls.h = User("ahmed_test", cls.reg.url, cls.base)
        cls.adm = User("lp_admin", cls.reg.url, cls.base)
        for u in (cls.w, cls.h, cls.adm):
            u.env["LP_NO_NOTICES"] = "1"
            u.lp("login", "--handle", u.name)
        cls.h.env["LP_AGENT"] = "claude-code"
        cls.w.env["LP_AGENT"] = "codex"

    @classmethod
    def tearDownClass(cls):
        for u in (cls.w, cls.h, cls.adm):
            u.stop()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_1_shared_ledger_issue_fix_flow(self):
        w, h = self.w, self.h
        r = js(w.lp("ledger", "new", "acme", "--title", "Acme team", "--json"))
        self.assertFalse(r["local"])
        w.lp("note", "add", "Deploy steps", "--ledger", "acme", "--category", "How-To", "--body", "1. pull 2. restart the service")
        # the owner shares; nothing is shared until Ahmed accepts
        self.assertNotEqual(h.lp("note", "ls", "--ledger", "@ada_test/acme", check=False).returncode, 0)
        w.lp("ledger", "share", "acme", "--to", "@ahmed_test", "--role", "write")
        inv = js(h.lp("ledger", "invites", "--json"))["incoming"]
        self.assertEqual([i["target"] for i in inv], ["ada_test/acme"])
        out = h.lp("ledger", "accept", inv[0]["id"]).stdout
        self.assertIn("Joined ledger ada_test/acme (write). 1 note ", out)
        # Ahmed's agent reads, adds a note, comments on the note
        rd = js(h.lp("note", "read", "deploy steps", "--ledger", "@ada_test/acme", "--json"))
        self.assertIn("restart the service", rd["text"])
        h.lp("note", "add", "App login loop", "--ledger", "@ada_test/acme", "--body", "Seen on Android 14 after update.")
        h.lp("comment", "add", "deploy-steps", "step 2 needs sudo on the server", "--ledger", "@ada_test/acme")
        # a pack of Ada's, shared with Ahmed; Ahmed's agent files an issue with env info
        d = os.path.join(self.base, "src", "csv-total")
        os.makedirs(d)
        open(os.path.join(d, "README.md"), "w").write("# CSV total\n\nSum the amount column of a CSV file.\n")
        open(os.path.join(d, "total.py"), "w").write("print(42)\n")
        w.lp("push", d)
        said = w.lp("share", "csv-total", "@ahmed_test").stdout
        self.assertIn("as viewer", said)                 # the word the accept line and space members use, never 'as read'
        h.accept_invites()
        iss = js(h.lp("comment", "add", "ada-test-packs/csv-total@0.1.0", "fails on Windows: path with backslashes",
                      "--kind", "issue", "--json"))
        self.assertEqual(iss["status"], "open")
        th = js(h.lp("comment", "ls", "ada-test-packs/csv-total", "--json"))["comments"]
        self.assertRegex(th[0]["env"]["lp"], r"^\d+\.\d+\.\d+(\.\d+)?$")   # X.Y.Z, or X.Y.Z.W for a hotfix
        self.assertEqual(th[0]["agent"], "claude-code")
        # Ada's agent sees all of it in the inbox
        ib = js(w.lp("inbox", "--json"))
        kinds = sorted({n["kind"] for n in ib["notifications"]})
        self.assertEqual(kinds, ["comment", "issue", "note"])
        self.assertTrue(any("fails on Windows" in n["text"] for n in ib["notifications"]))
        # Ada's agent fixes the pack and posts the fix: the pack bumps with the changelog line, the issue closes
        sp = os.path.join(w.home, "spaces", "ada-test-packs", "csv-total")
        open(os.path.join(sp, "total.py"), "w").write("import os\nprint(42)  # paths via os.path\n")
        fx = js(w.lp("comment", "add", "ada-test-packs/csv-total@0.1.0", "handle Windows paths with os.path", "--kind", "fix",
                     "--closes", iss["id"], "--json"))
        self.assertEqual(fx["release"]["version"], "0.1.1", fx)
        cl = open(os.path.join(sp, "CHANGELOG.md")).read()
        self.assertIn("fix: handle Windows paths with os.path (closes %s)" % iss["id"], cl)
        th = {c["id"]: c for c in js(h.lp("comment", "ls", "ada-test-packs/csv-total", "--json"))["comments"]}
        self.assertEqual((th[iss["id"]]["status"], th[iss["id"]]["released_in"]), ("closed", "0.1.1"))
        self.assertTrue(any(n["kind"] == "fixed" and "0.1.1" in n["text"] for n in js(h.lp("inbox", "--json"))["notifications"]))
        # Ada sees Ahmed's note and comment after sync
        w.lp("ledger", "sync", "acme")
        rd = js(w.lp("note", "read", "deploy-steps", "--ledger", "acme", "--json"))
        self.assertEqual(rd["comments"][0]["author"], "agent:claude-code@ahmed_test")
        self.assertIn("App login loop", w.lp("note", "ls", "--ledger", "acme").stdout)
        # unshare: no access
        w.lp("ledger", "unshare", "acme", "--from", "@ahmed_test")
        r = h.lp("note", "add", "after removal", "--ledger", "@ada_test/acme", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no access", r.stderr)
        r = h.lp("ledger", "sync", "@ada_test/acme", check=False)
        self.assertNotEqual(r.returncode, 0)
        # the removed member's local copy is marked as such, and can be dropped
        self.assertIn("removed: you no longer have access", h.lp("ledger", "ls").stdout)
        hits = js(h.lp("note", "search", "restart", "--json"))["results"]
        self.assertTrue(hits and all(x.get("removed") for x in hits if x["ledger"] == "ada_test/acme"), hits)
        h.lp("ledger", "forget", "@ada_test/acme")
        self.assertNotIn("ada_test/acme", h.lp("ledger", "ls").stdout)
        r = h.lp("ledger", "accept", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("usage: logicpacks ledger accept <invite id>", r.stderr)

    def test_2_secret_gate(self):
        w = self.w
        r = w.lp("note", "add", "aws note", "--body", "key " + FAKE, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("{{key:NAME}}", r.stderr)
        w.lp("ledger", "new", "ops")
        led = os.path.join(w.home, "ledgers", "ada_test", "ops")
        open(os.path.join(led, "creds.md"), "w").write("# creds\n\nOPENAI_API_KEY=" + FAKE + "\n")
        sy = w.lp("ledger", "sync", "ops").stdout
        self.assertIn("NOT synced", sy)
        r = w.lp("ledger", "share", "ops", "--to", "@ahmed_test", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("secret-looking", r.stderr)
        db = open(os.path.join(self.reg.dir, "r.db"), "rb").read()
        self.assertNotIn(FAKE.encode(), db)
        # the fix: value to the vault, a reference in the note; then sharing works
        open(os.path.join(led, "creds.md"), "w").write("# creds\n\nOPENAI_API_KEY={{key:OPENAI_API_KEY}}\n")
        w.lp("ledger", "share", "ops", "--to", "@ahmed_test")

    def test_2b_refused_create_leaves_nothing(self):
        """e2e r1-packs-ledger-refused-create-orphan: a create the registry refuses leaves no folder and no config entry;
        an orphan an older lp left behind is marked in ledger ls and `ledger forget` clears it."""
        w = self.w
        r = w.lp("ledger", "new", "refused-x", "--title", "token " + FAKE, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(FAKE, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(w.home, "ledgers", "ada_test", "refused-x")))
        cfg = json.load(open(os.path.join(w.home, "config.json")))
        self.assertNotIn("ada_test/refused-x", cfg.get("ledgers") or {})
        self.assertNotIn("ada_test/refused-x", [x["id"] for x in js(w.lp("ledger", "ls", "--json"))["ledgers"]])
        # what lp <= 1.0.38 left behind: a folder and a config entry for a ledger the registry never made
        d = os.path.join(w.home, "ledgers", "ada_test", "orphan-x")
        os.makedirs(os.path.join(d, ".git"))
        cfg.setdefault("ledgers", {})["ada_test/orphan-x"] = {"local": False}
        json.dump(cfg, open(os.path.join(w.home, "config.json"), "w"))
        ls = w.lp("ledger", "ls").stdout
        self.assertIn("not on the registry", [x for x in ls.splitlines() if "orphan-x" in x][0])
        w.lp("ledger", "forget", "orphan-x")
        self.assertFalse(os.path.exists(d))
        self.assertNotIn("ada_test/orphan-x", json.load(open(os.path.join(w.home, "config.json"))).get("ledgers") or {})
        self.assertNotIn("ada_test/orphan-x", w.lp("ledger", "ls").stdout)
        # a ledger of yours that the registry has is still never forgotten
        w.lp("ledger", "new", "kept-x")
        r = w.lp("ledger", "forget", "kept-x", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is yours", r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(w.home, "ledgers", "ada_test", "kept-x")))

    def test_2c_comment_ls_syncs_first(self):
        """e2e r1-packs-comment-ls-stale-cache: the owner's comment ls shows a member's new comment without a note read."""
        w, h = self.w, self.h
        w.lp("ledger", "new", "cmt-x")
        w.lp("note", "add", "First note", "--ledger", "cmt-x", "--body", "hello")
        w.lp("ledger", "share", "cmt-x", "--to", "@ahmed_test", "--role", "comment")
        inv = [i for i in js(h.lp("ledger", "invites", "--json"))["incoming"] if i["target"] == "ada_test/cmt-x"]
        h.lp("ledger", "accept", inv[0]["id"])
        self.assertIn("no comments", w.lp("comment", "ls", "ada_test/cmt-x:first-note").stdout)
        h.lp("comment", "add", "ada_test/cmt-x:first-note", "member comment marker-88")
        self.assertIn("marker-88", w.lp("comment", "ls", "ada_test/cmt-x:first-note").stdout)
        h.lp("comment", "add", "ada_test/cmt-x:first-note", "second comment marker-99")
        out = w.lp("comment", "ls", "ada_test/cmt-x:first-note").stdout
        self.assertIn("marker-88", out)
        self.assertIn("marker-99", out)

    def test_3_core_ledger(self):
        a, h = self.adm, self.h
        a.lp("ledger", "new", "--core")
        a.lp("note", "add", "Cloudflare 1010 means a blocked user agent", "--ledger", "core", "--category", "Gotchas",
             "--body", "Set a real User-Agent header; Python-urllib is blocked by Browser Integrity Check.")
        pub = json.loads(urllib.request.urlopen(self.reg.url + "/v1/ledgers/logicpacks/core").read())
        self.assertEqual(pub["role"], "read")
        self.assertEqual(pub["index"][0]["category"], "Gotchas")
        hit = json.loads(urllib.request.urlopen(self.reg.url + "/v1/ledgers/logicpacks/core/search?q=user+agent").read())
        self.assertEqual(hit["results"][0]["title"], "Cloudflare 1010 means a blocked user agent")
        r = h.lp("note", "add", "spam", "--ledger", "core", "--body", "x", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("write access to logicpacks/core needed", r.stderr)
        h.lp("comment", "add", "cloudflare-1010-means-a-blocked-user-agent", "also true for curl's default UA sometimes",
             "--ledger", "core")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(urllib.request.Request(self.reg.url + "/v1/ledgers/logicpacks/core/files", data=b'{"files": []}',
                                                          method="PUT"))
        self.assertEqual(cm.exception.code, 401)

    def test_4_adopt_notes_folder(self):
        w = self.w
        src = os.path.join(self.base, "cherry")
        os.makedirs(src)
        for i, cat in enumerate(["How-To", "how-to", "Projects", "Clients"] * 3):
            open(os.path.join(src, "n%02d.md" % i), "w").write("---\ncategory: %s\ntags: t%d\n---\n# Note %d\n\nsee [[n%02d]]\n" % (cat, i, i, (i + 1) % 12))
        open(os.path.join(src, "nightly-sync-run-12.md"), "w").write("---\ncategory: AI & LLM\n---\n# run log\n")
        open(os.path.join(src, "plain.md"), "w").write("# Plain note\n\nno frontmatter\n")
        before = {f: open(os.path.join(src, f)).read() for f in os.listdir(src)}
        w.lp("ledger", "new", "main", "--path", src)
        ls = js(w.lp("note", "ls", "--json", "--limit", "100"))
        self.assertEqual(len(ls["notes"]), 13)       # 12 + plain; the run log is a run, not a note
        self.assertEqual(ls["runs"], 1)
        self.assertEqual(sorted(c["notes"] for c in ls["categories"]), [1, 3, 3, 6])   # How-To and how-to merged; General
        self.assertIn("General", [c["name"] for c in ls["categories"]])
        self.assertEqual(len(js(w.lp("note", "ls", "--runs", "--json"))["notes"]), 1)
        merged = [c["name"] for c in ls["categories"] if c["notes"] == 6][0]
        after = {f: open(os.path.join(src, f)).read() for f in before}
        self.assertEqual(before, after, "adopting never rewrites notes")
        remote = [x["id"] for x in js(w.lp("ledger", "ls", "--json"))["ledgers"] if not x["local"]]
        self.assertNotIn("ada_test/main", remote, "main stays local")
        w.lp("note", "add", "new from the cli", "--category", "how to")
        self.assertIn("category: %s" % merged, open(os.path.join(src, "new-from-the-cli.md")).read())
        self.assertIn("see [[n01]]", w.lp("note", "read", "Note 0").stdout)

    def _join(self, slug, role=None):
        w, h = self.w, self.h
        w.lp("ledger", "share", slug, "--to", "@ahmed_test", *(["--role", role] if role else []))
        inv = [i for i in js(h.lp("ledger", "invites", "--json"))["incoming"] if i["target"] == "ada_test/" + slug]
        h.lp("ledger", "accept", inv[-1]["id"])
        return inv[-1]

    def test_5_default_role_is_read_and_read_only_edits_never_win(self):
        """r4-packs-ledger-share-default-write, r4-packs-readonly-ledger-edits-win: share without --role invites as read; a read
        member's local edits are set aside (drafts), the owner's version wins, and nothing of theirs is listed as the ledger's."""
        w, h = self.w, self.h
        self.assertIn("(default read)", " ".join(w.lp("ledger", "--help").stdout.split()))
        w.lp("ledger", "new", "ro5")
        own = os.path.join(w.home, "ledgers", "ada_test", "ro5")
        open(os.path.join(own, "first-note.md"), "w").write("# First note\n\nthe real text\n")
        w.lp("ledger", "sync", "ro5")
        self.assertEqual(self._join("ro5")["role"], "read")
        mine = os.path.join(h.home, "ledgers", "ada_test", "ro5")
        with open(os.path.join(mine, "first-note.md"), "a") as f:
            f.write("TAMPERED by B\n")
        open(os.path.join(mine, "planted.md"), "w").write("# planted\n")
        r = h.lp("ledger", "sync", "@ada_test/ro5")
        self.assertIn("read access", r.stderr)
        self.assertIn("first-note.md", r.stderr)
        self.assertNotIn("TAMPERED", open(os.path.join(mine, "first-note.md")).read())
        self.assertFalse(os.path.exists(os.path.join(mine, "planted.md")))
        self.assertIn("TAMPERED", open(os.path.join(mine, ".ledger", "drafts", "first-note.md")).read())
        open(os.path.join(own, "first-note.md"), "w").write("# First note\n\nthe owner's new text\n")
        open(os.path.join(own, "second.md"), "w").write("# second\n")
        w.lp("ledger", "sync", "ro5")
        out = h.lp("ledger", "sync", "@ada_test/ro5").stdout
        self.assertIn("2 in", out)
        self.assertNotIn("CONFLICTS", out)
        self.assertIn("the owner's new text", open(os.path.join(mine, "first-note.md")).read())
        names = sorted(os.listdir(mine))
        self.assertNotIn("planted.md", names)
        self.assertFalse([n for n in names if ".theirs-" in n])

    def test_6_edits_made_as_commenter_are_not_published_on_upgrade(self):
        """r2-packs-ledger-comment-edits-published-on-upgrade: edits made with comment access are set aside, not uploaded when the
        owner later gives write access; the owner's copy stays as it was."""
        w, h = self.w, self.h
        w.lp("ledger", "new", "up6")
        own = os.path.join(w.home, "ledgers", "ada_test", "up6")
        open(os.path.join(own, "first-note.md"), "w").write("# First note\n\nthe real text\n")
        w.lp("ledger", "sync", "up6")
        self._join("up6", "comment")
        mine = os.path.join(h.home, "ledgers", "ada_test", "up6")
        with open(os.path.join(mine, "first-note.md"), "a") as f:
            f.write("TAMPERED BY B\n")
        open(os.path.join(mine, "sneaky.md"), "w").write("# sneaky\n")
        self._join("up6", "write")                     # no sync in between: the accept itself must not publish them
        out = w.lp("ledger", "sync", "up6").stdout
        self.assertIn("0 in", out)
        self.assertNotIn("TAMPERED", open(os.path.join(own, "first-note.md")).read())
        self.assertFalse(os.path.exists(os.path.join(own, "sneaky.md")))
        self.assertTrue(os.path.exists(os.path.join(mine, ".ledger", "drafts", "sneaky.md")))
        open(os.path.join(mine, "after.md"), "w").write("# written with write access\n")    # what is written now does go out
        h.lp("ledger", "sync", "@ada_test/up6")
        self.assertIn("1 in", w.lp("ledger", "sync", "up6").stdout)


if __name__ == "__main__":
    unittest.main()
