"""lpc spaces import-check: the read-only dry run that says whether a notes folder  maps cleanly into a space.

Every test works on its own temp folder and throwaway LP_HOME. Nothing reads or writes the live notes folder except the last
test, which copies it to a temp folder first (skipped when the folder is not on this computer) and runs the real command on
the copy. No test prints a note body or a secret-looking value."""
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

FAKE = "sk-" + "proj-" + "Q7w" * 16          # secret-looking, built at runtime so the file itself holds no literal
DEAD = "http://127.0.0.1:9"                   # nothing listens: the LogicPacks API "does not answer"
LIVE_NOTES = os.environ.get("LPC_LIVE_NOTES_DIR") or "/nonexistent"   # a real notes folder to check a copy of (opt in)


def write(p, text, mode="w"):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, mode) as f:
        f.write(text)


def snapshot(root):
    """{relative path: (kind, sha256 or link target)} of everything under root, without following links."""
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
                with open(full, "rb") as f:
                    out[rel] = ("file", hashlib.sha256(f.read()).hexdigest(), os.stat(full).st_mtime_ns)
            else:
                out[rel] = ("dir",)
    return out


def fixture(base):
    """A small notes folder with one of each thing the check looks for."""
    n = os.path.join(base, "notes")
    write(os.path.join(n, "alpha.md"), "---\ncategory: Projects\ntags: a, b\n---\n# Alpha\n\nbody one\n")
    write(os.path.join(n, "beta.md"), "---\ncategory: projects\n---\n# Beta\n\nbody two\n")
    write(os.path.join(n, "gamma.md"), "# Gamma\n\nno frontmatter, so no category\n")
    write(os.path.join(n, "delta.md"), "just text, no title, no frontmatter\n")
    write(os.path.join(n, "vault-ish.md"), "---\ncategory: Reference\n---\n# Keys\n\nOPENAI_API_KEY=%s\n" % FAKE)
    write(os.path.join(n, "Alpha_.md"), "---\ncategory: Projects\n---\n# Alpha\n")           # slug + title collide with alpha
    write(os.path.join(n, "task-run-20261201-101010.md"), "---\ncategory: Runs\n---\n# task\n")
    write(os.path.join(n, "task-run-20261201-111111.md"), "---\ncategory: Runs\n---\n# task\n")   # runs may share titles
    write(os.path.join(n, "sub", "inner.md"), "---\ncategory: How-To\n---\n# Inner\n")
    write(os.path.join(n, "INDEX.md"), "# index\n")
    write(os.path.join(n, "comments", "alpha", "c1.md"), "a comment\n")
    write(os.path.join(n, ".backups", "old.md"), "# old\n")
    write(os.path.join(n, "alpha.md.bak-20261201"), "# backup\n")
    write(os.path.join(n, "pic.png"), b"\x89PNG\r\n", "wb")
    outside = os.path.join(base, "outside.md")
    write(outside, "---\ncategory: Memory\n---\n# Outside\n")
    os.symlink(outside, os.path.join(n, "mem-outside.md"))
    os.symlink(os.path.join(base, "missing.md"), os.path.join(n, "mem-broken.md"))
    return n


class _Home(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lpc-imp-")
        self.home = os.path.join(self.base, "home")
        keys = ("LP_HOME", "LP_REGISTRY", "LP_NO_BROWSER", "LPC_OFFLINE", "LPC_JSON", "LPC_API_TIMEOUT", "LPC_NOTES_DIR",
                "LP_NO_UPDATE_CHECK")
        self._env = {k: os.environ.get(k) for k in keys}
        os.environ.update(LP_HOME=self.home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LPC_API_TIMEOUT="2", LP_NO_UPDATE_CHECK="1")
        for k in ("LPC_OFFLINE", "LPC_JSON", "LPC_NOTES_DIR"):
            os.environ.pop(k, None)
        self.notes = fixture(self.base)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.base, ignore_errors=True)

    def set_handle(self, h):
        from lp import util
        c = util.config()
        c["handle"] = h
        util.save_config(c)

    def cli(self, *args, env=None):
        e = dict(os.environ, PYTHONPATH=ROOT, **(env or {}))
        return subprocess.run([sys.executable, "-m", "lp.lpc.main", "spaces", "import-check"] + list(args),
                              capture_output=True, text=True, env=e, cwd=self.base, timeout=120)


class TestCheck(_Home):
    def test_report_shape_and_findings(self):
        from lp.lpc import spaces_import
        r = spaces_import.check(self.notes, api=False)
        self.assertTrue(r["read_only"])
        self.assertEqual(r["space"], "local/notes")
        self.assertEqual(r["verdict"], "maps_with_warnings")
        self.assertEqual(r["counts"]["runs"], 2)
        # alpha, beta, gamma, delta, vault-ish, Alpha_, sub/inner, mem-outside (+ mem-broken is unreadable)
        self.assertEqual(r["counts"]["notes"], 8)
        self.assertEqual(r["counts"]["folders_with_notes"], 1)
        iss = r["issues"]
        self.assertEqual(iss["no_category"]["count"], 2)                       # gamma, delta -> General
        self.assertEqual(iss["no_title"]["count"], 1)                          # delta
        self.assertEqual(iss["secret_looking"]["sample"][0]["note"], "vault-ish.md")
        self.assertEqual(iss["slug_collisions"]["sample"][0]["notes"], ["Alpha_", "alpha"])
        self.assertEqual(iss["title_collisions"]["count"], 1)                  # runs sharing "task" do not count
        self.assertEqual(sorted(iss["symlink_outside"]["sample"]), ["mem-broken.md", "mem-outside.md"])
        self.assertEqual(iss["unreadable"]["sample"], ["mem-broken.md"])
        self.assertIn("INDEX.md", iss["reserved_skipped"]["sample"])
        self.assertIn("comments/alpha/c1.md", iss["reserved_skipped"]["sample"])
        self.assertEqual(iss["hidden_skipped"]["sample"], [{"dir": ".backups/", "md_files": 1}])
        self.assertEqual(r["counts"]["ignored_kinds"], {"backup": 1, ".png": 1})
        cats = {c["key"]: c for c in r["categories"]}
        self.assertEqual(cats["projects"]["spellings"], ["Projects", "projects"])
        self.assertEqual(cats["projects"]["name"], "Projects")
        self.assertEqual(cats["general"]["notes"], 2)
        self.assertEqual(r["api"], "skipped")
        self.assertEqual(r["would_run"], "lpc spaces new notes --path %s" % os.path.abspath(self.notes))

    def test_never_writes_anything(self):
        from lp.lpc import spaces_import
        before_n, before_h = snapshot(self.notes), snapshot(self.home)
        spaces_import.check(self.notes, api=True)
        self.assertEqual(snapshot(self.notes), before_n)
        self.assertEqual(snapshot(self.home), before_h)       # no config, no index cache, no remote cache

    def test_no_secret_or_body_in_output(self):
        r = self.cli(self.notes, "--json", "--limit", "50")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = self.cli(self.notes)
        for out in (r.stdout, r.stderr, t.stdout, t.stderr):
            self.assertNotIn(FAKE, out)
            self.assertNotIn(FAKE[:12], out)
            self.assertNotIn("body one", out)
            self.assertNotIn("no frontmatter, so no category", out)

    def test_clean_folder(self):
        from lp.lpc import spaces_import
        d = os.path.join(self.base, "clean")
        write(os.path.join(d, "one.md"), "---\ncategory: A\n---\n# One\n")
        write(os.path.join(d, "two.md"), "---\ncategory: B\n---\n# Two\n")
        r = spaces_import.check(d, name="notes", api=False)
        self.assertEqual((r["verdict"], r["clean"], r["space"]), ("clean", True, "local/notes"))

    def test_blockers(self):
        from lp.lpc import spaces_import
        d = os.path.join(self.base, "bad")
        write(os.path.join(d, "latin.md"), b"# caf\xe9\n", "wb")
        write(os.path.join(d, "open.md"), "---\ncategory: A\n# never closed\n")
        r = spaces_import.check(d, api=False)
        self.assertEqual(r["verdict"], "blocked")
        self.assertEqual(sorted(r["blockers"]), ["bad_frontmatter", "not_utf8"])

    def test_side_effect_notes(self):
        from lp.lpc import spaces_import
        sh = os.path.join(self.notes, "rebuild.sh")
        write(sh, "#!/bin/sh\nexit 0\n")
        os.chmod(sh, 0o755)
        os.makedirs(os.path.join(self.notes, ".git"))
        side = " ".join(spaces_import.check(self.notes, api=False)["side_effects_after_adopt"])
        for want in ("rebuild.sh", "git repo", "links to files outside", "secret-looking"):
            self.assertIn(want, side)

    def test_sees_existing_adopt(self):
        from lp.lpc import spaces, spaces_import
        spaces.new_space("notes", path=self.notes)      # an adopt made on purpose, in this test's own LP_HOME
        r = spaces_import.check(self.notes, api=False)
        self.assertTrue(r["space_exists"])
        self.assertEqual(r["already_adopted_as"], ["local/notes"])


class TestApi(_Home):
    def test_api_down_degrades(self):
        """Signed in, API not answering: still a full report, api offline, said plainly, exit 0."""
        self.set_handle("lpqa_gqb191047")
        r = self.cli(self.notes, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["api"], "offline")
        self.assertIn("did not answer", d["api_note"])
        self.assertIn("local only", d["api_note"])
        self.assertEqual(d["space"], "lpqa_gqb191047/notes")
        self.assertEqual(d["counts"]["notes"], 8)
        t = self.cli(self.notes)
        self.assertIn("api: offline", t.stdout)

    def test_offline_flag_skips_api(self):
        self.set_handle("lpqa_gqb191047")
        d = json.loads(self.cli(self.notes, "--json", "--offline").stdout)
        self.assertEqual(d["api"], "skipped")
        self.assertIn("offline", d["api_note"])

    def test_api_online(self):
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hits.append(self.path)
                b = json.dumps({"own": [], "shared": [], "public": []}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.set_handle("lpqa_gqb191047")
            os.environ["LP_REGISTRY"] = "http://127.0.0.1:%d" % srv.server_address[1]
            from lp.lpc import spaces_import
            before = snapshot(self.home)
            r = spaces_import.check(self.notes)
            self.assertEqual(r["api"], "online")
            self.assertEqual(hits, ["/v1/ledgers"])
            self.assertEqual(snapshot(self.home), before)      # no remote cache written either
        finally:
            srv.shutdown()
            srv.server_close()


class TestCli(_Home):
    def test_e2e_json_and_exit_codes(self):
        before = snapshot(self.notes)
        r = self.cli(self.notes, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"] and d["read_only"])
        self.assertEqual(d["verdict"], "maps_with_warnings")
        self.assertEqual(snapshot(self.notes), before)
        self.assertFalse(os.path.exists(os.path.join(self.home, "cache", "notes-index.sqlite")))

        miss = self.cli(os.path.join(self.base, "nope"), "--json")
        self.assertEqual(miss.returncode, 6)
        self.assertEqual(json.loads(miss.stdout)["error"]["code"], "not_found")

        bad = self.cli(self.notes, "--name", "Bad Name!", "--json")
        self.assertNotEqual(bad.returncode, 0)
        self.assertFalse(json.loads(bad.stdout)["ok"])

        usage = self.cli(self.notes, "--bogus")
        self.assertEqual(usage.returncode, 2)

    def test_no_folder_is_a_usage_error(self):
        r = self.cli("--json")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_default_source_env(self):
        r = self.cli("--json", env={"LPC_NOTES_DIR": self.notes})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["source"], os.path.abspath(self.notes))

    def test_listed_in_agent_help(self):
        from lp.lpc import cmd_spaces
        self.assertIn("import-check", cmd_spaces.SPEC["subcommands"])
        with open(os.path.join(ROOT, "lp", "lpc", "llms.txt"), encoding="utf-8") as f:
            self.assertIn("import-check", f.read())


@unittest.skipUnless(os.path.isdir(LIVE_NOTES) and os.environ.get("LPC_SKIP_LIVE_NOTES") != "1",
                     "set LPC_LIVE_NOTES_DIR to a real notes folder to check a copy of it")
class TestLiveCopy(unittest.TestCase):
    """The real command on a temp COPY of a real notes folder: read-only, nothing secret or private in the output."""

    def test_copy(self):
        base = tempfile.mkdtemp(prefix="lpc-imp-live-")
        try:
            src = os.path.join(base, "notes")
            shutil.copytree(LIVE_NOTES, src, symlinks=True, ignore=shutil.ignore_patterns(".backups", "*.png", "*.jpg", "*.pdf",
                                                                                         "*.pptx", "*.ctd*"))
            home = os.path.join(base, "home")
            before = snapshot(src)
            env = dict(os.environ, PYTHONPATH=ROOT, LP_HOME=home, LP_REGISTRY=DEAD, LPC_API_TIMEOUT="2", LP_NO_UPDATE_CHECK="1")
            r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "spaces", "import-check", src, "--json", "--limit", "1000"],
                               capture_output=True, text=True, env=env, timeout=300)
            self.assertEqual(r.returncode, 0, r.stderr[-400:])
            d = json.loads(r.stdout)
            self.assertIn(d["verdict"], ("clean", "maps_with_warnings"))
            self.assertGreater(d["counts"]["notes"], 0)
            self.assertEqual(snapshot(src), before)
            self.assertEqual(snapshot(home), {})
            # no line that holds a secret-looking value shows up in the output (checked in memory, never printed)
            from lp import scan
            leaks = 0
            for it in d["issues"]["secret_looking"]["sample"]:
                with open(os.path.join(src, it["note"]), encoding="utf-8", errors="replace") as f:
                    lines = f.read().split("\n")
                for f_ in scan.find_secrets("\n".join(lines)):
                    line = lines[f_["line"] - 1].strip()
                    if len(line) >= 20 and line in r.stdout + r.stderr:
                        leaks += 1
            self.assertEqual(leaks, 0, "secret-looking lines appeared in the output")
        finally:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
