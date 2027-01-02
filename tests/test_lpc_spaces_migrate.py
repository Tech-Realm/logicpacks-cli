"""lpc spaces import --from cherry: the lossless, idempotent copy of the Cherry notes into a space of their own.

Every test builds its own synthetic notes folder (one fixture per import-check warning class) and throwaway LP_HOMEs in a temp
dir, removed after. The live test copies the real notes folder to a temp dir first, imports the COPY into a temp LP_HOME,
checks the counts, and deletes both. No test prints a note body or a secret-looking value."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

FAKE = "sk-" + "proj-" + "Z8k" * 16          # secret-looking, built at runtime so this file holds no literal
DEAD = "http://127.0.0.1:9"
LIVE_NOTES = os.environ.get("LPC_LIVE_NOTES_DIR") or ""   # opt-in: a real notes folder to copy and import (no built-in path)


def write(p, data, mode="w"):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    # exact bytes on every OS: text mode on Windows would turn "\n" into "\r\n" and change the line-ending counts
    with open(p, mode, **({} if "b" in mode else {"encoding": "utf-8", "newline": ""})) as f:
        f.write(data)


def read(p, mode="r"):
    with open(p, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        return f.read()


def snapshot(root):
    out = {}
    if not os.path.isdir(root):
        return out
    for d, dirs, fs in os.walk(root):
        for x in dirs + fs:
            full = os.path.join(d, x)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                out[rel] = ("link", os.readlink(full))
            elif os.path.isfile(full):
                out[rel] = ("file", hashlib.sha256(read(full, "rb")).hexdigest(), os.stat(full).st_mtime_ns,
                            stat.S_IMODE(os.stat(full).st_mode))
            else:
                out[rel] = ("dir",)
    return out


def fixture(base):
    """A Cherry-like folder with every warning class import-check reports, plus links, tags and attachments."""
    n = os.path.join(base, "notes")
    # frontmatter fields
    write(os.path.join(n, "alpha.md"), "---\ncategory: Projects\ntags: a, b\nparent: root\npinned: true\n---\n# Alpha\n\n"
                                        "body one [[beta]] [[sub/inner]] [[nowhere]] ![pic](pic.png) [abs](/etc/hosts)\n")
    write(os.path.join(n, "beta.md"), "---\ncategory: projects\n---\n# Beta\n\nbody two [[alpha|the alpha]]\n")   # spelling
    write(os.path.join(n, "gamma.md"), "# Gamma\n\nno frontmatter, so no category\n")                            # no fm
    write(os.path.join(n, "delta.md"), "just text, no title, no frontmatter\n")                                   # no title
    write(os.path.join(n, "skillish.md"), "---\nname: x\ndescription: y\nmetadata:\n  owner: someone\n  level: 2\n"
                                          "category: Tools\n---\n# Skill\n")                                       # nested
    write(os.path.join(n, "listy.md"), "---\ncategory: Projects\ntags:\n  - one\n  - two\n---\n# Listy\n")        # yaml list
    write(os.path.join(n, "flowy.md"), "---\ncategory: Projects\ntags: [x, y]\n---\n# Flowy\n")                   # flow list
    # title collisions (two with a frontmatter title, one via H1)
    write(os.path.join(n, "dup-one.md"), "---\ncategory: Reference\ntitle: Same\n---\nfirst\n")
    write(os.path.join(n, "dup-two.md"), "---\ncategory: Reference\ntitle: Same\n---\nsecond\n")
    write(os.path.join(n, "dup-three.md"), "---\ncategory: Reference\n---\n# Same\n")
    # slug collision with alpha
    write(os.path.join(n, "Alpha_.md"), "---\ncategory: Projects\n---\n# Alpha two\n")
    # convo-* notes
    write(os.path.join(n, "convo-acme.md"), "---\ncategory: Conversations\ntags: convo, acme\n---\n# Acme chat\n")
    write(os.path.join(n, "convo-bare.md"), "# Bare chat\n\nno frontmatter\n")
    # run logs (share a title on purpose)
    write(os.path.join(n, "task-run-20261201-101010.md"), "---\ncategory: Runs\n---\n# task\n")
    write(os.path.join(n, "task-run-20261201-111111.md"), "# task\n")
    # sub folder note + reserved + hidden
    write(os.path.join(n, "sub", "inner.md"), "---\ncategory: How-To\n---\n# Inner\n\n[up](../alpha.md) ![a](../files/doc.pdf)\n")
    write(os.path.join(n, "INDEX.md"), "# index\n")
    write(os.path.join(n, "comments", "alpha", "c1.md"), "a comment\n")
    write(os.path.join(n, ".backups", "old.md"), "# old\n")
    # attachments
    write(os.path.join(n, "pic.png"), b"\x89PNG\r\n\x1a\n" + bytes(range(256)), "wb")
    write(os.path.join(n, "files", "doc.pdf"), b"%PDF-1.4 fake", "wb")
    write(os.path.join(n, "alpha.md.bak-20261201"), "# backup\n")
    write(os.path.join(n, "rebuild.sh"), "#!/bin/sh\nexit 0\n")
    os.chmod(os.path.join(n, "rebuild.sh"), 0o755)
    # excluded
    write(os.path.join(n, ".DS_Store"), b"\0\0", "wb")
    write(os.path.join(n, "__pycache__", "x.cpython-312.pyc"), b"\0", "wb")
    write(os.path.join(n, ".git", "HEAD"), "ref: refs/heads/main\n")
    # secret-looking
    write(os.path.join(n, "vault-ish.md"), "---\ncategory: Reference\n---\n# Keys\n\nOPENAI_API_KEY=%s\n" % FAKE)
    # links to outside the folder (agent memory) + a broken one
    mem = os.path.join(base, "deskboard", "memory", "adnan", "video.md")
    write(mem, "# Video memory\n\nnotes\n")
    os.symlink(mem, os.path.join(n, "mem-adnan-video.md"))
    os.symlink(os.path.join(base, "missing.md"), os.path.join(n, "mem-broken.md"))
    return n


def clean_fixture(base):
    d = os.path.join(base, "clean")
    write(os.path.join(d, "one.md"), "---\ncategory: A\ntags: t\n---\n# One\n\n[[two]]\n")
    write(os.path.join(d, "two.md"), "---\ncategory: B\n---\n# Two\n\n![i](img/x.jpg)\n")
    write(os.path.join(d, "img", "x.jpg"), b"\xff\xd8\xff", "wb")
    return d


class _Base(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lpc-mig-")
        self.home = os.path.join(self.base, "home")          # the "current" LP_HOME (must stay untouched by --into)
        self.into = os.path.join(self.base, "target")        # the LP_HOME the import writes into
        keys = ("LP_HOME", "LP_REGISTRY", "LP_NO_BROWSER", "LPC_OFFLINE", "LPC_JSON", "LPC_API_TIMEOUT", "LPC_NOTES_DIR",
                "LP_NO_UPDATE_CHECK", "LPC_YES", "LPC_NO_INPUT", "LP_NO_REBUILD")
        self._env = {k: os.environ.get(k) for k in keys}
        os.environ.update(LP_HOME=self.home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LPC_API_TIMEOUT="2", LP_NO_UPDATE_CHECK="1",
                          LP_NO_REBUILD="1")
        for k in ("LPC_OFFLINE", "LPC_JSON", "LPC_NOTES_DIR", "LPC_YES", "LPC_NO_INPUT"):
            os.environ.pop(k, None)
        self.notes = fixture(self.base)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.base, ignore_errors=True)

    def imp(self, dry=False, into=None, **kw):
        from lp.lpc import spaces_import
        return spaces_import.run_import(self.notes, into=into or self.into, dry_run=dry, **kw)

    def space(self):
        return os.path.join(self.into, "ledgers", "local", "cherry")

    def cli(self, *args, env=None):
        e = dict(os.environ, PYTHONPATH=ROOT, **(env or {}))
        return subprocess.run([sys.executable, "-m", "lp.lpc.main", "spaces"] + list(args), capture_output=True, text=True,
                              env=e, cwd=self.base, timeout=180, stdin=subprocess.DEVNULL)


class TestMapping(_Base):
    def test_every_warning_class(self):
        r = self.imp()
        sp = self.space()
        self.assertEqual(r["verdict"], "maps_with_leftovers")
        self.assertEqual(r["leftovers"], {"broken_links": 1, "secret_looking": 1, "slug_collisions": 1})
        self.assertTrue(r["verify"]["ok"], r["verify"])
        from lp.lpc import notes_index
        fm = lambda rel: notes_index.parse(read(os.path.join(sp, rel)))[0]   # noqa: E731
        # no frontmatter / no category / no title
        self.assertEqual(fm("gamma.md")["category"], "General")
        self.assertEqual(fm("gamma.md")["title"], "Gamma")
        self.assertEqual((fm("delta.md")["category"], fm("delta.md")["title"]), ("General", "delta"))
        self.assertTrue(read(os.path.join(sp, "gamma.md")).endswith("# Gamma\n\nno frontmatter, so no category\n"))
        # merged category spelling, old value kept
        self.assertEqual((fm("beta.md")["category"], fm("beta.md")["source_category"]), ("Projects", "projects"))
        # unknown + nested frontmatter kept byte for byte
        self.assertEqual(read(os.path.join(sp, "skillish.md")), read(os.path.join(self.notes, "skillish.md")))
        self.assertIn("parent: root\npinned: true\n", read(os.path.join(sp, "alpha.md")))
        self.assertEqual(read(os.path.join(sp, "alpha.md")), read(os.path.join(self.notes, "alpha.md")))   # clean: untouched
        # tags: yaml list and flow list flattened, originals kept
        self.assertEqual(fm("listy.md")["tags"], "one, two")
        self.assertIn("source_tags:\n  - one\n  - two", read(os.path.join(sp, "listy.md")))
        self.assertEqual((fm("flowy.md")["tags"], fm("flowy.md")["source_tags"]), ("x, y", "[x, y]"))
        # title collisions: first keeps it, the others get "(note)", old value kept
        titles = {x: fm(x + ".md")["title"] for x in ("dup-one", "dup-three", "dup-two")}
        self.assertEqual(titles, {"dup-one": "Same", "dup-three": "Same (dup-three)", "dup-two": "Same (dup-two)"})
        self.assertEqual(fm("dup-two.md")["source_title"], "Same")
        # convo-*: explicit Conversations + convo tag when missing, existing ones untouched
        self.assertEqual((fm("convo-bare.md")["category"], fm("convo-bare.md")["tags"]), ("Conversations", "convo"))
        self.assertEqual(read(os.path.join(sp, "convo-acme.md")), read(os.path.join(self.notes, "convo-acme.md")))
        self.assertEqual(r["classes"]["convo"], {"notes": 2, "in_conversations": 2})
        # mem-* link outside: materialised as a file, Agent Memory, agent tag from the link's folder
        p = os.path.join(sp, "mem-adnan-video.md")
        self.assertFalse(os.path.islink(p))
        self.assertEqual((fm("mem-adnan-video.md")["category"], fm("mem-adnan-video.md")["tags"]), ("Agent Memory", "memory, adnan"))
        man = json.loads(read(r["manifest"]))
        self.assertTrue(man["entries"]["mem-adnan-video.md"]["link_target"].endswith(os.path.join("adnan", "video.md")))
        # runs untouched (no category forced), still runs
        self.assertEqual(read(os.path.join(sp, "task-run-20261201-111111.md")), "# task\n")
        self.assertEqual(r["counts"]["runs"], 2)
        # attachments byte-identical, exec bit dropped, private
        for rel in ("pic.png", "files/doc.pdf", "alpha.md.bak-20261201", "rebuild.sh", "INDEX.md", "comments/alpha/c1.md",
                    ".backups/old.md"):
            self.assertEqual(read(os.path.join(sp, rel), "rb"), read(os.path.join(self.notes, rel), "rb"), rel)
        if os.name != "nt":            # Windows has no x bit: os.access(X_OK) is true for every file there
            self.assertFalse(os.access(os.path.join(sp, "rebuild.sh"), os.X_OK))   # lpc note writes never run it
        if os.name != "nt":            # Windows modes are only read-only or not (0o666/0o444): no owner-only bits to check
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(sp, "pic.png")).st_mode), 0o600)
        if os.name != "nt":            # no x bit on Windows, so nothing to drop or count there
            self.assertEqual(r["classes"]["attachments"]["exec_bit_dropped"], 1)
        # excluded
        for rel in (".DS_Store", "__pycache__"):
            self.assertFalse(os.path.exists(os.path.join(sp, rel)), rel)
        self.assertFalse([k for k in man["entries"] if k.startswith((".git/", "__pycache__/")) or k == ".DS_Store"])
        self.assertEqual(r["classes"]["excluded"]["files"], 3)
        # links: resolved in the source = resolved in the space; the one broken in the source is reported as a source issue
        self.assertEqual(r["classes"]["links"]["wikilinks"], 4)
        self.assertEqual(r["classes"]["links"]["wikilinks_resolved"], 3)
        self.assertEqual(r["classes"]["source_issues"]["wikilinks_unresolved"], 1)
        self.assertEqual(r["classes"]["links"]["file_links_resolved"], 3)       # pic.png, ../alpha.md, ../files/doc.pdf
        self.assertEqual(r["classes"]["links"]["file_links_outside_folder"], 1)
        self.assertNotIn("wikilinks_broken_by_import", r["leftovers"])
        # source mtimes kept (newest-first order in the Spaces page stays the same)
        self.assertEqual(int(os.stat(os.path.join(sp, "gamma.md")).st_mtime), int(os.stat(os.path.join(self.notes, "gamma.md")).st_mtime))

    def test_no_loss_on_every_note(self):
        """Every note: body identical; every original frontmatter line present, or its key changed with source_<key> kept."""
        r = self.imp()
        from lp.lpc import notes_index
        sp = self.space()
        checked = 0
        for rel, e in json.loads(read(r["manifest"]))["entries"].items():
            if e["kind"] not in ("note", "run"):
                continue
            old, new = read(os.path.join(self.notes, rel)), read(os.path.join(sp, rel))
            mo, mn = notes_index._FM.match(old), notes_index._FM.match(new)
            if e["kind"] == "run" and not mo:
                self.assertEqual(new, old, rel)       # runs are copied as they are
                continue
            self.assertTrue(mn, rel)
            body_old = old[mo.end():] if mo else old
            self.assertEqual(new[mn.end():], body_old, rel)
            if mo:
                nl = mn.group(1).splitlines()
                for ln in mo.group(1).splitlines():
                    k = ln.split(":", 1)[0]
                    self.assertTrue(ln in nl or any(x.startswith("source_%s:" % k) for x in nl), (rel, k))
            checked += 1
        self.assertGreaterEqual(checked, 15)

    def test_import_check_on_result(self):
        """The imported space passes import-check except the classes kept on purpose."""
        self.imp()
        from lp.lpc import spaces_import
        c = spaces_import.check(self.space(), api=False)
        self.assertEqual(set(c["warnings"]) - {"secret_looking", "hidden_skipped", "reserved_skipped", "slug_collisions"}, set())
        self.assertEqual(c["blockers"], [])

    def test_manifest_maps_source_hash_to_note_id(self):
        r = self.imp()
        man = json.loads(read(r["manifest"]))
        self.assertEqual((man["version"], man["from"], man["space"]), (1, "cherry", "local/cherry"))
        self.assertEqual(os.path.realpath(man["source"]), os.path.realpath(self.notes))
        e = man["entries"]["sub/inner.md"]
        self.assertEqual(e["note_id"], "local/cherry:sub/inner")
        self.assertEqual(e["src_sha256"], hashlib.sha256(read(os.path.join(self.notes, "sub/inner.md"), "rb")).hexdigest())
        self.assertEqual(e["dst_sha256"], hashlib.sha256(read(os.path.join(self.space(), "sub/inner.md"), "rb")).hexdigest())
        self.assertNotIn("note_id", man["entries"]["pic.png"])
        self.assertFalse(man.get("in_progress"))
        self.assertTrue(r["manifest"].startswith(os.path.join(self.space(), ".ledger")))

    def test_blockers_copied_verbatim_as_leftovers(self):
        write(os.path.join(self.notes, "latin.md"), b"# caf\xe9\n", "wb")
        write(os.path.join(self.notes, "open.md"), "---\ncategory: A\n# never closed\n")
        r = self.imp()
        self.assertEqual((r["leftovers"]["not_utf8"], r["leftovers"]["bad_frontmatter"]), (1, 1))
        self.assertEqual(read(os.path.join(self.space(), "latin.md"), "rb"), b"# caf\xe9\n")
        self.assertEqual(read(os.path.join(self.space(), "open.md")), "---\ncategory: A\n# never closed\n")

    def test_clean_folder_maps_clean(self):
        from lp.lpc import spaces_import
        r = spaces_import.run_import(clean_fixture(self.base), into=self.into, dry_run=False, name="notes")
        self.assertEqual((r["verdict"], r["clean"], r["leftovers"]), ("maps_clean", True, {}))
        self.assertTrue(r["verify"]["ok"])
        self.assertEqual(r["classes"]["links"]["wikilinks_resolved"], 1)
        self.assertEqual(r["classes"]["links"]["file_links_resolved"], 1)


class TestSafety(_Base):
    def test_source_and_current_home_untouched(self):
        before_src, before_home = snapshot(self.notes), snapshot(self.home)
        self.imp()
        self.imp()
        self.assertEqual(snapshot(self.notes), before_src)
        self.assertEqual(snapshot(self.home), before_home)       # --into: nothing in the current LP_HOME

    def test_dry_run_writes_nothing(self):
        before = snapshot(self.notes)
        r = self.imp(dry=True)
        self.assertTrue(r["dry_run"])
        self.assertEqual(r["changes"]["added"], r["counts"]["files"] - r["leftovers"]["broken_links"])
        self.assertIsNone(r["verify"])
        self.assertFalse(os.path.exists(self.into))
        self.assertEqual(snapshot(self.notes), before)
        # dry run against an existing import: says what a re-import would do, writes nothing
        self.imp()
        snap = snapshot(self.into)
        write(os.path.join(self.notes, "gamma.md"), "# Gamma\n\nchanged\n")
        r = self.imp(dry=True)
        self.assertEqual((r["changes"]["updated"], r["changes"]["added"]), (1, 0))
        self.assertEqual(snapshot(self.into), snap)

    def test_dry_run_in_own_home_makes_nothing(self):
        from lp.lpc import spaces_import
        r = spaces_import.run_import(self.notes, dry_run=True)
        self.assertEqual(r["space_path"], os.path.join(self.home, "ledgers", "local", "cherry"))
        self.assertEqual(snapshot(self.home), {})

    def test_conflicts(self):
        from lp.lpc import spaces, spaces_import
        # a space with notes that were not imported
        os.environ["LP_HOME"] = self.into
        spaces.new_space("cherry")
        write(os.path.join(self.space(), "mine.md"), "# mine\n")
        os.environ["LP_HOME"] = self.home
        with self.assertRaises(spaces_import.Conflict):
            self.imp()
        self.assertEqual(read(os.path.join(self.space(), "mine.md")), "# mine\n")
        # an adopted folder is never written
        os.environ["LP_HOME"] = self.into
        adopted = os.path.join(self.base, "adopted")
        os.makedirs(adopted)
        spaces.new_space("adopt", path=adopted)
        os.environ["LP_HOME"] = self.home
        with self.assertRaises(spaces_import.Conflict):
            self.imp(name="adopt")
        self.assertEqual(os.listdir(adopted), [])
        # --into inside the notes folder
        with self.assertRaises(spaces_import.Conflict):
            self.imp(into=os.path.join(self.notes, "lp"), name="other")
        # a space imported from another folder
        self.imp(name="fresh")
        other = clean_fixture(self.base)
        with self.assertRaises(spaces_import.Conflict):
            spaces_import.run_import(other, into=self.into, dry_run=False, name="fresh")


class TestIdempotent(_Base):
    def test_reimport(self):
        r1 = self.imp()
        snap = snapshot(self.into)
        r2 = self.imp()
        self.assertEqual(r2["changes"]["unchanged"], r1["changes"]["added"])
        self.assertEqual(sum(v for k, v in r2["changes"].items() if k != "unchanged"), 0)
        keep = lambda d: {k: v for k, v in d.items() if k.startswith("ledgers") and not any(  # noqa: E731
            x.startswith((".git", ".ledger")) for x in k.split(os.sep))}
        self.assertEqual(keep(snapshot(self.into)), keep(snap))       # not one note or attachment rewritten
        sp = self.space()
        # source changed -> updated; edited in the space -> kept; deleted in the space -> not brought back
        write(os.path.join(self.notes, "gamma.md"), "# Gamma\n\nnew text\n")
        write(os.path.join(sp, "beta.md"), "---\ncategory: Projects\n---\n# Beta\n\nmy edit\n")
        write(os.path.join(self.notes, "beta.md"), "---\ncategory: projects\n---\n# Beta\n\nsource edit\n")
        os.remove(os.path.join(sp, "delta.md"))
        write(os.path.join(self.notes, "epsilon.md"), "# Epsilon\n")
        os.remove(os.path.join(self.notes, "flowy.md"))
        r3 = self.imp()
        ch = r3["changes"]
        self.assertEqual((ch["updated"], ch["kept_local_edits"], ch["deleted_here"], ch["added"], ch["source_removed"]),
                         (1, 1, 1, 1, 1))
        self.assertIn("new text", read(os.path.join(sp, "gamma.md")))
        self.assertIn("my edit", read(os.path.join(sp, "beta.md")))
        self.assertFalse(os.path.exists(os.path.join(sp, "delta.md")))
        self.assertTrue(os.path.exists(os.path.join(sp, "flowy.md")))
        self.assertTrue(r3["verify"]["ok"], r3["verify"])
        self.assertEqual((r3["verify"]["missing"], r3["verify"]["edited_here"]), (1, 1))
        r4 = self.imp()
        self.assertEqual(r4["changes"]["updated"] + r4["changes"]["added"], 0)

    def test_resume_after_stop(self):
        """An import stopped half way (stub manifest, some files written) finishes on the next run without conflicts."""
        self.imp()
        man = os.path.join(self.space(), ".ledger", "import-cherry.json")
        d = json.loads(read(man))
        d["entries"] = {}
        d["in_progress"] = True
        write(man, json.dumps(d))
        os.remove(os.path.join(self.space(), "gamma.md"))
        r = self.imp()
        self.assertEqual(r["changes"]["added"], 1)
        self.assertEqual(r["changes"]["not_ours"], 0)
        self.assertTrue(r["verify"]["ok"])


class TestCli(_Base):
    def test_e2e_import_then_use_the_space(self):
        before = snapshot(self.notes)
        d = self.cli("import", "--from", "cherry", "--source", self.notes, "--dry-run", "--json")
        self.assertEqual(d.returncode, 0, d.stderr)
        j = json.loads(d.stdout)
        self.assertEqual((j["ok"], j["dry_run"], j["verdict"]), (True, True, "maps_with_leftovers"))
        self.assertNotIn("samples", j)
        self.assertFalse(os.path.exists(self.into))
        r = self.cli("import", "--from", "cherry", "--source", self.notes, "--into", self.into, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        j = json.loads(r.stdout)
        self.assertTrue(j["verify"]["ok"])
        self.assertEqual(snapshot(self.notes), before)
        # the imported space works with the real lpc commands in that LP_HOME
        env = {"LP_HOME": self.into}
        o = self.cli("open", "cherry", "--json", "--no-open", env=env)
        self.assertEqual(o.returncode, 0, o.stderr)
        oj = json.loads(o.stdout)
        self.assertEqual(oj["total"], j["counts"]["notes"])
        self.assertEqual(oj["runs"], j["counts"]["runs"])
        self.assertNotIn("", [c["name"] for c in oj["categories"]])
        n = subprocess.run([sys.executable, "-m", "lp.lpc.main", "note", "read", "cherry:Same (dup-two)", "--json"],
                           capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=ROOT, **env), timeout=120,
                           stdin=subprocess.DEVNULL)
        self.assertEqual(n.returncode, 0, n.stderr)
        self.assertIn("dup-two", n.stdout)
        # re-run: nothing written
        r2 = json.loads(self.cli("import", "--source", self.notes, "--into", self.into, "--json").stdout)
        self.assertEqual(r2["changes"]["added"] + r2["changes"]["updated"], 0)
        t = self.cli("import", "--source", self.notes, "--into", self.into)
        self.assertEqual(t.returncode, 0, t.stderr)
        self.assertIn("leftovers: broken_links 1, secret_looking 1, slug_collisions 1", t.stdout)
        self.assertIn("verify: ok", t.stdout)

    def test_exit_codes(self):
        need = self.cli("import", "--source", self.notes, "--json")        # own LP_HOME, no --yes, no TTY
        self.assertEqual(need.returncode, 5, need.stdout)
        self.assertEqual(json.loads(need.stdout)["error"]["code"], "needs_confirm")
        self.assertFalse(os.path.exists(os.path.join(self.home, "ledgers")))
        yes = self.cli("import", "--source", self.notes, "--json", "--yes")
        self.assertEqual(yes.returncode, 0, yes.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.home, "ledgers", "local", "cherry")))
        self.imp()
        os.environ["LP_HOME"] = self.into
        from lp.lpc import spaces
        spaces.new_space("taken")
        write(os.path.join(self.into, "ledgers", "local", "taken", "x.md"), "# x\n")
        os.environ["LP_HOME"] = self.home
        conf = self.cli("import", "--source", self.notes, "--into", self.into, "--name", "taken", "--json")
        self.assertEqual(conf.returncode, 8, conf.stdout)
        self.assertEqual(json.loads(conf.stdout)["error"]["code"], "conflict")
        miss = self.cli("import", "--source", os.path.join(self.base, "nope"), "--dry-run", "--json")
        self.assertEqual(miss.returncode, 6)
        self.assertEqual(self.cli("import", "--from", "evernote", "--dry-run").returncode, 2)
        self.assertEqual(self.cli("import", "--dry-run", "--into", self.into).returncode, 2)   # one or the other

    def test_no_secret_or_body_in_output(self):
        outs = []
        for args in (("--dry-run", "--json", "--limit", "50"), ("--dry-run",), ("--into", self.into, "--json", "--limit", "50"),
                     ("--into", self.into)):
            p = self.cli("import", "--source", self.notes, *args)
            self.assertEqual(p.returncode, 0, p.stderr)
            outs += [p.stdout, p.stderr]
        for out in outs:
            self.assertNotIn(FAKE, out)
            self.assertNotIn(FAKE[:12], out)
            self.assertNotIn("body one", out)
            self.assertNotIn("no frontmatter, so no category", out)
        j = json.loads(outs[0])
        self.assertEqual(j["samples"]["secret_looking"], ["vault-ish.md"])     # paths only, with --limit

    def test_listed_in_agent_help(self):
        from lp.lpc import cmd_spaces
        self.assertIn("import", cmd_spaces.SPEC["subcommands"])
        self.assertIn("import --from cherry", read(os.path.join(ROOT, "lp", "lpc", "llms.txt")))


class TestReviewFixes(_Base):
    """The review's cases: sign-in between imports, --json on a failed verify, CRLF, unindented YAML lists, empty keys,
    secrets out of git, a killed write, a folder where a file goes, agent-help completeness."""

    def _signin(self, home, h="qa96"):
        from lp import util
        os.environ["LP_HOME"] = home
        c = util.config()
        c["handle"] = h
        util.save_config(c)
        os.environ["LP_HOME"] = self.home

    def test_login_between_imports_reuses_the_space(self):
        r1 = self.imp()
        self.assertEqual(r1["space"], "local/cherry")
        self._signin(self.into)
        for dry in (True, False):
            r2 = self.imp(dry=dry)
            self.assertEqual(r2["space"], "local/cherry")
            self.assertEqual(r2["changes"]["added"] + r2["changes"]["updated"], 0)
        self.assertFalse(os.path.exists(os.path.join(self.into, "ledgers", "qa96", "cherry")))
        self.assertTrue(r2["verify"]["ok"], r2["verify"])

    def test_signed_in_then_signed_out_reuses_the_space(self):
        self._signin(self.into)
        r1 = self.imp()
        self.assertEqual(r1["space"], "qa96/cherry")
        from lp import util
        os.environ["LP_HOME"] = self.into
        c = util.config()
        c.pop("handle", None)
        util.save_config(c)
        os.environ["LP_HOME"] = self.home
        r2 = self.imp()
        self.assertEqual(r2["space"], "qa96/cherry")
        self.assertEqual(r2["changes"]["added"], 0)
        self.assertFalse(os.path.exists(os.path.join(self.into, "ledgers", "local", "cherry")))

    def test_verify_failure_is_ok_false_exit_1(self):
        from lp.lpc import spaces_import
        real = spaces_import._verify

        def bad(*a, **k):
            v = real(*a, **k)
            v["ok"] = False
            return v
        spaces_import._verify = bad
        try:
            from lp.lpc import cmd_spaces
            import io
            from contextlib import redirect_stdout
            os.environ["LPC_JSON"] = "1"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cmd_spaces._import(["--source", self.notes, "--into", self.into])
        finally:
            spaces_import._verify = real
            os.environ.pop("LPC_JSON", None)
        j = json.loads(buf.getvalue())
        self.assertEqual(rc, 1)
        self.assertEqual((j["ok"], j["exit_code"], j["verdict"], j["error"]["code"]), (False, 1, "import_mismatch", "error"))
        self.assertTrue(j["error"]["message"] and j["error"]["hint"])

    def test_crlf_frontmatter_kept_crlf(self):
        write(os.path.join(self.notes, "win.md"), b"---\r\ncategory: projects\r\ntags: w\r\n---\r\n# Win\r\n\r\nbody\r\n", "wb")
        write(os.path.join(self.notes, "win2.md"), b"# Win two\r\n\r\nno fm\r\n", "wb")
        write(os.path.join(self.notes, "mixed.md"), b"---\r\ncategory: projects\nx: 1\r\n---\n# Mixed\n", "wb")
        r = self.imp()
        self.assertTrue(r["verify"]["ok"], r["verify"])
        for f in ("win.md", "win2.md"):
            out = read(os.path.join(self.space(), f), "rb")
            self.assertEqual(out.replace(b"\r\n", b"").count(b"\n"), 0, (f, out))
        out = read(os.path.join(self.space(), "win.md"), "rb")
        self.assertIn(b"category: Projects\r\n", out)
        self.assertIn(b"source_category: projects\r\n", out)
        self.assertTrue(out.endswith(b"# Win\r\n\r\nbody\r\n"))
        self.assertIn(b"---\r\ncategory: General\r\n---\r\n# Win two", read(os.path.join(self.space(), "win2.md"), "rb"))
        # mixed endings: copied byte for byte and reported
        self.assertEqual(read(os.path.join(self.space(), "mixed.md"), "rb"), read(os.path.join(self.notes, "mixed.md"), "rb"))
        self.assertEqual(r["leftovers"].get("mixed_line_endings"), 1)

    def test_unindented_yaml_list_flattened(self):
        write(os.path.join(self.notes, "flat.md"), "---\ncategory: Projects\ntags:\n- a\n- b\n---\n# Flat\n")
        self.imp()
        from lp.lpc import notes_index
        txt = read(os.path.join(self.space(), "flat.md"))
        fm, _b = notes_index.parse(txt)
        self.assertEqual(fm["tags"], "a, b")
        self.assertIn("source_tags:\n- a\n- b\n", txt)

    def test_empty_keys_filled_not_duplicated(self):
        write(os.path.join(self.notes, "empty.md"), "---\ncategory:\ntitle:\nx: 1\n---\nbody\n")
        write(os.path.join(self.notes, "emptysame.md"), "---\ncategory: Reference\ntitle:\n---\n# Same\n")
        r = self.imp()
        self.assertTrue(r["verify"]["ok"], r["verify"])
        txt = read(os.path.join(self.space(), "empty.md"))
        lines = txt.split("---\n")[1].splitlines()
        self.assertEqual([ln for ln in lines if ln.startswith("category")], ["category: General"])
        self.assertEqual([ln for ln in lines if ln.startswith("title")], ["title: empty"])
        lines = read(os.path.join(self.space(), "emptysame.md")).split("---\n")[1].splitlines()
        self.assertEqual(len([ln for ln in lines if ln.startswith("title:")]), 1, lines)

    def test_secret_looking_notes_stay_out_of_git(self):
        self.imp()
        sp = self.space()
        tracked = subprocess.run(["git", "-C", sp, "ls-files"], capture_output=True, text=True).stdout.split()
        self.assertNotIn("vault-ish.md", tracked)
        self.assertIn("alpha.md", tracked)
        self.assertTrue(os.path.isfile(os.path.join(sp, "vault-ish.md")))
        objs = subprocess.run(["git", "-C", sp, "grep", "-c", FAKE[:12], "HEAD"], capture_output=True, text=True)
        self.assertEqual(objs.stdout.strip(), "")
        # the value leaves the note -> the note is committed on the next run
        write(os.path.join(self.notes, "vault-ish.md"), "---\ncategory: Reference\n---\n# Keys\n\nin the vault now\n")
        r = self.imp()
        self.assertEqual(r["changes"]["updated"], 1)
        tracked = subprocess.run(["git", "-C", sp, "ls-files"], capture_output=True, text=True).stdout.split()
        self.assertIn("vault-ish.md", tracked)

    def test_killed_write_tmp_is_cleaned(self):
        self.imp()
        sp = self.space()
        write(os.path.join(sp, "gamma.md.lpc-import.tmp"), "half")
        write(os.path.join(sp, "sub", "inner.md.lpc-import.tmp"), "half")
        r = self.imp()
        self.assertEqual(r["classes"]["interrupted"]["tmp_files_removed"], 2)
        self.assertFalse(os.path.exists(os.path.join(sp, "gamma.md.lpc-import.tmp")))
        tracked = subprocess.run(["git", "-C", sp, "ls-files"], capture_output=True, text=True).stdout
        self.assertNotIn(".lpc-import.tmp", tracked)

    def test_folder_where_a_file_goes_is_not_ours(self):
        self.imp()
        sp = self.space()
        man = os.path.join(sp, ".ledger", "import-cherry.json")
        self.assertNotIn("epsilon.md", json.loads(read(man))["entries"])
        write(os.path.join(self.notes, "epsilon.md"), "# Epsilon\n")
        os.makedirs(os.path.join(sp, "epsilon.md"))
        r = self.imp()
        self.assertEqual(r["changes"]["not_ours"], 1)
        self.assertIn("not_ours_in_space", r["leftovers"])

    def test_agent_help_documents_import(self):
        from lp.lpc import cmd_spaces
        flags = " ".join(o["flag"] for o in cmd_spaces.SPEC["options"])
        for f in ("--source", "--from", "--yes", "-y", "--limit", "--no-git", "--dry-run", "--into"):
            self.assertIn(f, flags)
        llms = read(os.path.join(ROOT, "lp", "lpc", "llms.txt"))
        for k in ("verdict", "leftovers", "counts", "classes", "changes", "verify", "manifest", "dry_run"):
            self.assertIn(k, cmd_spaces.SPEC["subcommands"]["import"])
            self.assertIn(k, cmd_spaces.SPEC["summary"])
            self.assertIn(k, llms.split("`lpc spaces ", 1)[1].split("\n", 1)[0])
        self.assertTrue(cmd_spaces.SPEC["prompts"])


@unittest.skipUnless(LIVE_NOTES and os.path.isdir(LIVE_NOTES) and os.environ.get("LPC_SKIP_LIVE_NOTES") != "1",
                     "the Cherry notes folder is not on this computer")
class TestLiveCopy(unittest.TestCase):
    """The real command on a temp COPY of the Cherry notes: dry run, then import into a temp LP_HOME, counts checked,
    everything deleted. Only counts are compared; nothing private or secret in the output."""

    KNOWN = {"secret_looking", "broken_links", "slug_collisions", "not_utf8", "bad_frontmatter", "bom", "unreadable",
             "dir_links_outside", "convo_other_category"}

    def test_copy(self):
        base = tempfile.mkdtemp(prefix="lpc-mig-live-")
        try:
            src = os.path.join(base, "notes")
            shutil.copytree(LIVE_NOTES, src, symlinks=True)
            home = os.path.join(base, "home")
            into = os.path.join(base, "target")
            before = snapshot(src)
            env = dict(os.environ, PYTHONPATH=ROOT, LP_HOME=home, LP_REGISTRY=DEAD, LPC_API_TIMEOUT="2", LP_NO_UPDATE_CHECK="1",
                       LP_NO_REBUILD="1")
            run = lambda *a: subprocess.run([sys.executable, "-m", "lp.lpc.main", "spaces", "import", "--from", "cherry",  # noqa: E731
                                             "--source", src, "--json"] + list(a), capture_output=True, text=True, env=env,
                                            timeout=600, stdin=subprocess.DEVNULL)
            d = run("--dry-run")
            self.assertEqual(d.returncode, 0, d.stderr[-400:])
            dj = json.loads(d.stdout)
            self.assertIn(dj["verdict"], ("maps_clean", "maps_with_leftovers"))
            self.assertEqual(set(dj["leftovers"]) - self.KNOWN, set(), "a leftover class the import should have mapped")
            self.assertNotIn("wikilinks_broken_by_import", dj["leftovers"])
            self.assertNotIn("file_links_broken_by_import", dj["leftovers"])
            self.assertNotIn("mapping_mismatch", dj["leftovers"])
            r = run("--into", into)
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            rj = json.loads(r.stdout)
            self.assertTrue(rj["verify"]["ok"], rj["verify"])
            self.assertEqual(rj["counts"], dj["counts"])
            self.assertEqual(rj["verify"]["notes"], dj["counts"]["notes"])
            self.assertEqual(snapshot(src), before)
            self.assertEqual(snapshot(home), {})
            r2 = json.loads(run("--into", into).stdout)
            self.assertEqual(r2["changes"]["added"] + r2["changes"]["updated"], 0)
            from lp import scan
            leaks = 0
            for dp, _ds, fs in os.walk(src):
                for f in fs:
                    if f.endswith(".md"):
                        try:
                            text = read(os.path.join(dp, f))
                        except (OSError, UnicodeDecodeError):
                            continue
                        lines = text.split("\n")
                        for x in scan.find_secrets(text):
                            ln = lines[x["line"] - 1].strip()
                            if len(ln) >= 20 and ln in d.stdout + d.stderr + r.stdout + r.stderr:
                                leaks += 1
            self.assertEqual(leaks, 0, "secret-looking lines appeared in the output")
        finally:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
