"""lpc spaces / lpc note (helper M15): the local notes index, spaces as ledgers, the CLI's --json shapes and exit codes,
the local Spaces API the hub's Spaces tile uses, and a synced space through a local registry (plus the API going away).
Every test runs in its own throwaway LP_HOME and temp folders; nothing reads or writes a real notes folder."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

FAKE = "sk-" + "proj-" + "Q7w" * 16
DEAD = "http://127.0.0.1:9"     # nothing listens: the LogicPacks API "does not answer"


def _bytes(p):
    with open(p, "rb") as f:
        return f.read()


def write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


class _Home(unittest.TestCase):
    """Each test: a fresh LP_HOME, API pointed at a dead port, no browser."""

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lpc-sp-")
        self.home = os.path.join(self.base, "home")
        self._env = {k: os.environ.get(k) for k in ("LP_HOME", "LP_REGISTRY", "LP_NO_BROWSER", "LPC_OFFLINE", "LP_AGENT",
                                                    "LP_NO_UPDATE_CHECK", "LPC_HUB_URL", "LPC_API_TIMEOUT")}
        os.environ.update(LP_HOME=self.home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1", LPC_API_TIMEOUT="2")
        for k in ("LPC_OFFLINE", "LPC_NO_BROWSER", "LP_AGENT", "LPC_HUB_URL"):
            os.environ.pop(k, None)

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


# ------------------------------------------------------------------------------------------------ unit: the index
class IndexUnit(_Home):
    def idx(self, fts=None):
        from lp.lpc import notes_index
        return notes_index.Index(os.path.join(self.base, "ix.sqlite"), fts=fts)

    def test_parse_frontmatter_and_title(self):
        from lp.lpc import notes_index
        fm, body = notes_index.parse("---\ntitle: T1\ncategory: How-To\ntags: a, b\n---\n# Other\n\ntext\n")
        self.assertEqual((fm["title"], fm["category"], fm["tags"]), ("T1", "How-To", "a, b"))
        self.assertTrue(body.startswith("# Other"))
        fm, body = notes_index.parse("# Just a heading\n\nbody")
        self.assertEqual(fm["title"], "Just a heading")

    def test_refresh_is_incremental_and_skips_non_notes(self):
        root = os.path.join(self.base, "sp")
        write(os.path.join(root, "a.md"), "# Alpha\n\napples")
        write(os.path.join(root, "sub", "b.md"), "---\ntitle: Beta\ncategory: Ops\n---\nbananas")
        write(os.path.join(root, "comments", "a", "1.md"), "a comment, not a note")
        write(os.path.join(root, ".git", "x.md"), "git internals")
        write(os.path.join(root, "INDEX.md"), "index")
        write(os.path.join(root, "task-run-2026-12-31-1200.md"), "# run log\n\nran apples")
        write(os.path.join(root, "image.png"), "x")
        ix = self.idx()
        self.assertEqual(ix.refresh("o/s", root), {"added": 3, "changed": 0, "removed": 0})
        self.assertEqual(ix.refresh("o/s", root), {"added": 0, "changed": 0, "removed": 0})
        self.assertEqual(sorted(n["note"] for n in ix.notes("o/s")), ["a", "sub/b"])
        self.assertEqual([n["note"] for n in ix.notes("o/s", runs=True)], ["task-run-2026-12-31-1200"])
        time.sleep(0.01)
        write(os.path.join(root, "a.md"), "# Alpha\n\napples and cherries")
        os.remove(os.path.join(root, "sub", "b.md"))
        self.assertEqual(ix.refresh("o/s", root), {"added": 0, "changed": 1, "removed": 1})
        self.assertEqual(ix.search("cherries", spaces=["o/s"])[0]["note"], "a")
        self.assertEqual(ix.search("bananas", spaces=["o/s"]), [])
        ix.close()

    def _corpus(self, ix):
        root = os.path.join(self.base, "c")
        write(os.path.join(root, "deploy-gizmo.md"), "---\ntitle: Deploy gizmo\ncategory: How-To\n---\n# Deploy gizmo\n\npull, restart\n")
        write(os.path.join(root, "notes-misc.md"), "# Misc\n\nonce we talked about the gizmo deploy in passing\n")
        write(os.path.join(root, "rider.md"), "---\ntitle: Rider app\ncategory: Bugs\ntags: android\n---\nlogin loop after update\n")
        write(os.path.join(root, "t-run-2026-12-01-0101.md"), "# gizmo run\n\ngizmo gizmo gizmo\n")
        ix.refresh("o/c", root)
        return root

    def _ranking(self, fts):
        ix = self.idx(fts=fts)
        self._corpus(ix)
        hits = ix.search("gizmo deploy", spaces=["o/c"])
        self.assertEqual([h["note"] for h in hits], ["deploy-gizmo", "notes-misc"])     # title beats body; run logs apart
        self.assertGreater(hits[0]["score"], hits[1]["score"])
        self.assertIn("gizmo", hits[1]["snippet"])
        self.assertEqual(hits[0]["ref"], "o/c:deploy-gizmo")
        self.assertEqual([h["note"] for h in ix.search("android", spaces=["o/c"])], ["rider"])     # tags count
        self.assertEqual([h["note"] for h in ix.search("gizmo", spaces=["o/c"], category="how to")], ["deploy-gizmo"])
        self.assertEqual([h["note"] for h in ix.search("gizmo", spaces=["o/c"], runs=True)], ["t-run-2026-12-01-0101"])
        self.assertEqual([h["note"] for h in ix.search("login zzzunknown", spaces=["o/c"])], ["rider"])  # no AND hit: any word
        self.assertEqual([h["note"] for h in ix.search("depl", spaces=["o/c"])][:1], ["deploy-gizmo"])   # prefix
        self.assertEqual(ix.search('"; DROP TABLE files; --', spaces=["o/c"]), [])                         # odd input is just words
        self.assertEqual(ix.search("gizmo", spaces=["other/space"]), [])
        ix.close()

    def test_ranking_fts(self):
        from lp.lpc import notes_index
        ix = self.idx()
        if not ix.fts:
            self.skipTest("this SQLite has no FTS5")
        ix.close()
        os.remove(os.path.join(self.base, "ix.sqlite"))
        self._ranking(True)

    def test_ranking_without_fts5(self):
        self._ranking(False)

    def test_index_rebuilds_when_fts_support_changes(self):
        ix = self.idx(fts=False)
        self._corpus(ix)
        ix.close()
        ix = self.idx()
        if ix.fts:     # built without FTS5 earlier, this SQLite has it: rebuilt, nothing stale
            self.assertEqual(ix.count("o/c"), 0)
            self._corpus(ix)
            self.assertEqual(ix.search("rider", spaces=["o/c"])[0]["note"], "rider")
        ix.close()

    def test_search_5000_notes_is_fast(self):
        """A notes folder the size of a long-used Cherry folder: first index once, then each search is a stat walk + a query."""
        from lp.lpc import spaces
        root = os.path.join(self.base, "big")
        words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]
        for i in range(5000):
            write(os.path.join(root, "d%02d" % (i % 50), "note-%04d.md" % i),
                  "---\ntitle: Note %d %s\ncategory: C%d\n---\n# Note %d\n\n%s\n" % (
                      i, words[i % 10], i % 7, i, " ".join(words[(i + k) % 10] for k in range(60)) + (" needle%d" % i)))
        spaces.new_space("big", path=root)
        t0 = time.time()
        r = spaces.search("needle4242")
        first = time.time() - t0
        self.assertEqual(r["results"][0]["note"], "d42/note-4242")
        warm = []
        for q in ("needle17", "golf hotel", "note 3999"):
            t0 = time.time()
            r = spaces.search(q)
            warm.append(time.time() - t0)
            self.assertTrue(r["results"], q)
        sys.stderr.write("\n  5000 notes: first index+search %.0f ms, warm searches %s ms\n" % (
            first * 1000, ", ".join("%.0f" % (w * 1000) for w in warm)))
        self.assertLess(max(warm), 1.0)     # measured ~40-80 ms on the Mac; 1 s leaves room for slow CI runners
        self.assertLess(first, 30)


# ------------------------------------------------------------------------------------------------ unit: spaces + notes
class SpacesUnit(_Home):
    def test_local_first_without_signing_in(self):
        from lp.lpc import spaces
        r = spaces.new_note("First", "hello world")
        self.assertEqual(r["space"], "local/main")
        self.assertNotIn("sync", r)                  # local only: no sync tried
        ls = spaces.list_spaces()
        self.assertEqual(ls["api"], "skipped")
        self.assertEqual([(v["id"], v["notes"], v["local"]) for v in ls["spaces"]], [("local/main", 1, True)])

    def test_resolve_and_refs(self):
        from lp.lpc import spaces
        from lp import util
        self.set_handle("wa")
        self.assertEqual(spaces.resolve(None), "wa/main")
        self.assertEqual(spaces.resolve("core"), "logicpacks/core")
        self.assertEqual(spaces.resolve("@ben/acme"), "ben/acme")
        c = util.config()
        c["ledgers"] = {"ben/acme": {}}
        util.save_config(c)
        self.assertEqual(spaces.resolve("acme"), "ben/acme")        # the one space of that name here
        self.assertEqual(spaces.split_ref("ben/acme:deploy-steps"), ("ben/acme", "deploy-steps"))
        self.assertEqual(spaces.split_ref("acme:x"), ("ben/acme", "x"))
        self.assertEqual(spaces.split_ref("plain title: with colon"), ("wa/main", "plain title: with colon"))
        with self.assertRaises(spaces.NotFound):
            spaces.resolve("nothere", must_exist=True)

    def test_secret_gate_on_every_write(self):
        from lp.lpc import spaces
        from lp.util import LpError
        spaces.new_note("Ok note", "fine")
        for fn in (lambda: spaces.new_note("x", "key " + FAKE),
                   lambda: spaces.edit_note("ok-note", append="key " + FAKE),
                   lambda: spaces.edit_note("ok-note", body="key " + FAKE),
                   lambda: spaces.add_comment("ok-note", "here " + FAKE)):
            with self.assertRaises(LpError) as cm:
                fn()
            self.assertTrue(str(cm.exception).startswith("refused"))
        blob = b""
        for d, _, fs in os.walk(self.home):
            for f in fs:
                with open(os.path.join(d, f), "rb") as fh:
                    blob += fh.read()
        self.assertNotIn(FAKE.encode(), blob)      # not in a note, a comment, the index or the WAL

    def test_adopted_folder_is_never_rewritten(self):
        from lp.lpc import spaces
        notes = os.path.join(self.base, "my-notes")
        write(os.path.join(notes, "a.md"), "---\ncategory: Projects\n---\n# Project A\n\nkiwi plans\n")
        write(os.path.join(notes, "b.md"), "plain text, no frontmatter, banana\n")
        before = {f: _bytes(os.path.join(notes, f)) for f in os.listdir(notes)}
        r = spaces.new_space("mine", path=notes)
        self.assertEqual((r["space"], r["notes"], r["path"]), ("local/mine", 2, notes))
        self.assertEqual(spaces.search("kiwi")["results"][0]["ref"], "local/mine:a")
        self.assertIn("banana", spaces.read_note("mine:b")["body"])
        after = {f: _bytes(os.path.join(notes, f)) for f in os.listdir(notes)}
        self.assertEqual(before, after)
        self.assertFalse(os.path.exists(os.path.join(notes, ".git")))

    def test_edit_keeps_frontmatter_and_comment_thread(self):
        from lp.lpc import spaces
        os.environ["LP_AGENT"] = "codex"
        spaces.new_note("Deploy steps", "1. pull", category="how-to")
        spaces.new_note("Other", "x", category="How-To")
        self.assertEqual(spaces.read_note("other")["category"], "how-to")    # the spelling already used wins
        e = spaces.edit_note("deploy steps", append="2. restart")
        self.assertTrue(e["changed"])
        time.sleep(1.1)     # a no-op edit must not re-stamp `updated` (it did when the clock second ticked)
        self.assertFalse(spaces.edit_note("deploy-steps", append=None, body=None)["changed"])
        n = spaces.read_note("deploy-steps")
        self.assertIn("1. pull", n["body"])
        self.assertIn("2. restart", n["body"])
        self.assertEqual(n["frontmatter"]["author"], "agent:codex@local")
        self.assertIn("updated", n["frontmatter"])
        c = spaces.add_comment("local/main:deploy-steps", "step 2 needs sudo", kind="issue")
        th = spaces.read_note("deploy-steps")["comments"]
        self.assertEqual([(x["id"], x["kind"], x["body"]) for x in th], [(c["id"], "issue", "step 2 needs sudo")])
        self.assertIn('"os"', th[0]["env"])        # issues carry env info, like lp comment add
        with self.assertRaises(spaces.NotFound):
            spaces.read_note("nope")

    def test_shared_space_offline_uses_local_copy(self):
        """Signed in, a space shared by @ben, the API not answering: reads and search use the local copy and say so."""
        from lp.lpc import spaces
        from lp import util
        self.set_handle("wa")
        c = util.config()
        c["ledgers"] = {"ben/acme": {}}
        util.save_config(c)
        write(os.path.join(self.home, "ledgers", "ben", "acme", "plan.md"), "# Plan\n\nship the kiwi\n")
        t0 = time.time()
        r = spaces.read_note("acme:plan")
        self.assertTrue(r["offline"])
        self.assertIn("kiwi", r["body"])
        self.assertLess(time.time() - t0, 5)
        ls = spaces.list_spaces()
        self.assertEqual(ls["api"], "offline")
        self.assertIn("ben/acme", [v["id"] for v in ls["spaces"]])
        self.assertEqual(spaces.search("kiwi")["results"][0]["ref"], "ben/acme:plan")
        w = spaces.new_note("Offline add", "made on a plane", space="ben/acme")      # saved here, syncs later
        self.assertEqual(w["sync"], "later")
        os.environ["LPC_OFFLINE"] = "1"
        self.assertEqual(spaces.list_spaces()["api"], "skipped")


# ------------------------------------------------------------------------------------------------ end to end: the commands
def _env(home, **kw):
    e = dict(os.environ, LP_HOME=home, LP_REGISTRY=DEAD, LP_NO_BROWSER="1", LP_NO_UPDATE_CHECK="1", PYTHONPATH=ROOT, LPC_API_TIMEOUT="2")
    for k in ("LPC_OFFLINE", "LPC_NO_BROWSER", "LP_AGENT", "LPC_HUB_URL", "LPC_SPACES_TOKEN", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
              "ALL_PROXY", "all_proxy"):
        e.pop(k, None)
    e.update(kw)
    return e


def lpc(env, cmd, *args, input=None):
    mod = {"spaces": "lp.lpc.cmd_spaces", "note": "lp.lpc.cmd_note"}[cmd]
    return subprocess.run([sys.executable, "-m", mod] + list(args), env=env, input=input, capture_output=True, text=True,
                          encoding="utf-8", timeout=120, cwd=ROOT)


def js(p):
    assert p.stdout.strip(), p.stderr
    return json.loads(p.stdout)


class CliE2E(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="lpc-sp-e2e-")
        self.env = _env(os.path.join(self.base, "home"))

    def tearDown(self):
        lpc(self.env, "spaces", "stop")
        shutil.rmtree(self.base, ignore_errors=True)

    def test_new_space_notes_search_read_comment_edit(self):
        e = self.env
        self.assertEqual(js(lpc(e, "spaces", "ls", "--json"))["spaces"], [])
        r = js(lpc(e, "spaces", "new", "acme", "--json"))
        self.assertEqual((r["ok"], r["space"], r["local"]), (True, "local/acme", True))
        for t, b in (("Deploy steps", "1. pull 2. restart the gizmo"), ("Invoice flow", "monthly invoices"),
                     ("Gizmo pricing", "gizmo costs 3 per unit")):
            self.assertEqual(js(lpc(e, "note", "new", t, "--space", "acme", "--body", b, "--json"))["space"], "local/acme")
        self.assertEqual(js(lpc(e, "note", "new", "--json", input="Piped title\n\npiped body text"))["note"], "piped-title")
        ls = js(lpc(e, "spaces", "--json"))
        self.assertEqual({v["id"]: v["notes"] for v in ls["spaces"]}, {"local/acme": 3, "local/main": 1})
        hits = js(lpc(e, "note", "search", "gizmo", "--json"))["results"]
        self.assertEqual(hits[0]["ref"], "local/acme:gizmo-pricing")          # in the title beats in the body
        self.assertEqual({h["note"] for h in hits}, {"gizmo-pricing", "deploy-steps"})
        for h in hits:
            self.assertTrue(os.path.isfile(h["path"]), h)
            self.assertIn("gizmo", h["snippet"].lower())
        self.assertEqual(js(lpc(e, "spaces", "search", "piped", "--json"))["results"][0]["ref"], "local/main:piped-title")
        rd = js(lpc(e, "note", "read", hits[0]["ref"], "--json"))
        self.assertIn("3 per unit", rd["body"])
        c = js(lpc(e, "note", "comment", hits[0]["ref"], "is that with tax?", "--json"))
        self.assertEqual(c["kind"], "comment")
        self.assertEqual(js(lpc(e, "note", "read", "gizmo pricing", "--space", "acme", "--json"))["comments"][0]["body"], "is that with tax?")
        ed = js(lpc(e, "note", "edit", "acme:gizmo-pricing", "--append", "plus tax", "--json"))
        self.assertTrue(ed["changed"])
        self.assertEqual(js(lpc(e, "note", "search", "tax", "--space", "acme", "--json"))["results"][0]["note"], "gizmo-pricing")
        txt = lpc(e, "note", "read", "acme:gizmo-pricing").stdout
        self.assertIn("plus tax", txt)
        self.assertIn("-- comment", txt)
        nl = js(lpc(e, "note", "ls", "--space", "acme", "--json"))
        self.assertEqual(len(nl["notes"]), 3)

    def test_exit_codes_and_json_errors(self):
        """lpc's documented table (lp/lpc/out.py): one JSON object on stdout, {ok:false, error:{code,message}, exit_code}."""
        e = self.env

        def err(p, code, name):
            self.assertEqual(p.returncode, code, p.stdout + p.stderr)
            o = js(p)
            self.assertEqual((o["ok"], o["exit_code"], o["error"]["code"]), (False, code, name))
            self.assertEqual(len(p.stdout.strip().splitlines()), 1)
            return o
        err(lpc(e, "note", "read", "nothing-here", "--json"), 6, "not_found")
        p = lpc(e, "note", "new", "leak", "--body", "token " + FAKE, "--json")
        err(p, 13, "forbidden")
        self.assertNotIn(FAKE, p.stdout + p.stderr)
        self.assertEqual(lpc(e, "note", "frobnicate").returncode, 2)
        err(lpc(e, "spaces", "new", "Bad Name!", "--json"), 1, "error")
        err(lpc(e, "note", "search", "--json"), 2, "usage")
        err(lpc(e, "spaces", "new", "team", "--sync", "--json"), 3, "not_signed_in")
        err(lpc(dict(e, LPC_JSON="1"), "note", "read", "nope"), 6, "not_found")       # the router passes --json as LPC_JSON
        self.assertEqual(lpc(e, "spaces", "--help").returncode, 0)
        self.assertIn("lpc note search", lpc(e, "note", "--help").stdout)
        p = lpc(e, "note", "read", "nope")
        self.assertEqual((p.returncode, p.stdout), (6, ""))
        self.assertIn("no note", p.stderr)

    def test_specs_for_agent_help(self):
        from lp.lpc import cmd_note, cmd_spaces
        for m in (cmd_spaces, cmd_note):
            for k in ("summary", "usage", "json", "exits"):
                self.assertIn(k, m.SPEC)
            self.assertTrue(set(m.SPEC["exits"]) <= set(cmd_spaces.EXIT))
        self.assertIn("lpc note search X --json", cmd_note.AGENT_HELP)
        try:
            from lp.lpc import out
        except ImportError:
            return
        for name, code in cmd_spaces.EXIT.items():
            self.assertEqual(out.CODE[name], code, name)

    def test_spaces_open_starts_and_reuses_the_page_server(self):
        e = self.env
        lpc(e, "note", "new", "Hello", "--body", "world")
        t0 = time.time()
        r = js(lpc(e, "spaces", "open", "main", "--json"))       # LP_NO_BROWSER: link only
        cold = time.time() - t0
        self.assertEqual(r["space"], "local/main")
        self.assertIn("url", r, r)          # no page server link: the answer says why (seen on the build host only)
        self.assertIn("#token=", r["url"])
        t0 = time.time()
        r2 = js(lpc(e, "spaces", "open", "--json"))
        warm = time.time() - t0
        self.assertEqual(r["url"].split("#")[0], r2["url"].split("#")[0])      # one server per LP_HOME, reused
        base, frag = r["url"].split("#", 1)
        tok = urllib.parse.parse_qs(frag)["token"][0]
        req = urllib.request.Request(base + "api/notes?space=main", headers={"X-LPC-Token": tok})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual([n["note"] for n in json.loads(resp.read())["notes"]], ["hello"])
        sys.stderr.write("\n  spaces open: cold %.0f ms, reuse %.0f ms\n" % (cold * 1000, warm * 1000))
        self.assertTrue(js(lpc(e, "spaces", "stop", "--json"))["stopped"])
        self.assertIsNone(js(lpc(e, "spaces", "open", "--json", "--no-open")).get("url"))    # agents: no server side effect


import urllib.parse  # noqa: E402


class ApiE2E(unittest.TestCase):
    """The backend of the hub's Spaces tile: the real `lpc spaces serve` process, over HTTP."""

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lpc-sp-api-")
        cls.token = "test-token-" + os.urandom(6).hex()
        cls.env = _env(os.path.join(cls.base, "home"), LPC_SPACES_TOKEN=cls.token)
        lpc(cls.env, "spaces", "new", "team")
        cls.p = subprocess.Popen([sys.executable, "-m", "lp.lpc.cmd_spaces", "serve", "--json", "--port", "0"], env=cls.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT)
        t0 = time.time()
        line = cls.p.stdout.readline()
        cls.ready_ms = (time.time() - t0) * 1000
        cls.info = json.loads(line)
        cls.url = cls.info["url"]

    @classmethod
    def tearDownClass(cls):
        cls.p.terminate()
        try:
            cls.p.wait(10)
        except subprocess.TimeoutExpired:
            cls.p.kill()
        cls.p.stdout.close()
        cls.p.stderr.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def call(self, method, path, body=None, token=True, headers=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["X-LPC-Token"] = self.token if token is True else token
        h.update(headers or {})
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read()), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read()), e.headers

    def test_1_page_health_and_auth(self):
        self.assertEqual(self.info["token"], self.token)
        self.assertEqual(self.info["url"].split(":")[1], "//127.0.0.1")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(self.url, timeout=5) as r:
            html = r.read().decode()
            self.assertEqual(r.status, 200)
            self.assertIn("Search every space", html)
            self.assertIn("frame-ancestors", r.headers["Content-Security-Policy"])
            self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))
        self.assertEqual(self.call("GET", "health", token=False)[1]["service"], "lpc-spaces")
        self.assertEqual(self.call("GET", "api/spaces", token=False)[0], 401)
        self.assertEqual(self.call("GET", "api/spaces", token="wrong")[0], 401)
        self.assertEqual(self.call("GET", "api/search?q=x", token=False, headers={"Authorization": "Bearer " + self.token})[0], 200)
        sys.stderr.write("\n  spaces serve ready in %.0f ms\n" % self.ready_ms)

    def test_2_notes_search_read_comment_edit_over_http(self):
        st, r, _ = self.call("POST", "api/notes", {"space": "team", "title": "Onboarding", "body": "laptop, keys from the vault, kiwi"})
        self.assertEqual((st, r["ref"]), (200, "local/team:onboarding"))
        self.call("POST", "api/notes", {"space": "team", "title": "Kiwi launch", "body": "date tbd", "category": "Plans"})
        st, r, _ = self.call("GET", "api/spaces")
        self.assertEqual({v["id"]: v["notes"] for v in r["spaces"]}["local/team"], 2)
        st, r, _ = self.call("GET", "api/search?q=kiwi")
        self.assertEqual([h["ref"] for h in r["results"]], ["local/team:kiwi-launch", "local/team:onboarding"])
        self.assertTrue(all(h["snippet"] and h["path"] for h in r["results"]))
        st, r, _ = self.call("GET", "api/space?space=team")
        self.assertEqual(r["total"], 2)
        self.assertEqual({c["name"] for c in r["categories"]}, {"Inbox", "Plans"})
        st, n, _ = self.call("GET", "api/note?ref=" + urllib.parse.quote("local/team:onboarding"))
        self.assertIn("kiwi", n["body"])
        self.assertEqual(n["author"], "@local")          # the person, from the page
        st, c, _ = self.call("POST", "api/comment", {"ref": n["ref"], "body": "add the VPN step"}, headers={"X-LPC-Agent": "claude"})
        self.assertEqual(st, 200)
        st, _, _ = self.call("PUT", "api/note", {"ref": n["ref"], "body": n["text"].replace("kiwi", "kiwi, VPN")})
        self.assertEqual(st, 200)
        st, n2, _ = self.call("GET", "api/note?space=team&note=onboarding")
        self.assertIn("kiwi, VPN", n2["text"])
        self.assertEqual(n2["frontmatter"]["title"], "Onboarding")         # the whole file came back with its frontmatter
        self.assertEqual(n2["comments"][0]["author"], "agent:claude@local")
        # what the CLI sees is what the page wrote
        self.assertEqual(js(lpc(self.env, "note", "search", "vpn", "--json"))["results"][0]["ref"], "local/team:onboarding")

    def test_3_errors(self):
        st, r, _ = self.call("POST", "api/notes", {"title": "leak", "body": FAKE})   # noqa
        self.assertEqual((st, r["kind"]), (403, "refused"))
        self.assertNotIn(FAKE, json.dumps(r))
        st, r, _ = self.call("GET", "api/note?ref=local/team:nope")
        self.assertEqual((st, r["kind"]), (404, "not_found"))
        st, r, _ = self.call("POST", "api/spaces", {"name": "Bad Name"})
        self.assertEqual(st, 400)
        st, r, _ = self.call("GET", "api/whatever")
        self.assertEqual(st, 404)
        st, r, _ = self.call("PUT", "api/note", {"ref": "local/team:onboarding", "append": "token " + FAKE})
        self.assertEqual(st, 403)
        st, r, _ = self.call("POST", "api/spaces", {"name": "second"})
        self.assertEqual((st, r["space"]), (200, "local/second"))


class SyncedE2E(unittest.TestCase):
    """A synced space through a local registry: two people, the lpc commands only (after lp login), then the API goes away."""

    @classmethod
    def setUpClass(cls):
        from helpers import Registry, User
        cls.base = tempfile.mkdtemp(prefix="lpc-sp-sync-")
        cls.reg = Registry()
        cls.w = User("wa_lpc", cls.reg.url, cls.base)
        cls.h = User("ah_lpc", cls.reg.url, cls.base)
        for u in (cls.w, cls.h):
            u.env.update(LP_NO_NOTICES="1", LP_NO_BROWSER="1", LPC_API_TIMEOUT="5")
            u.lp("login", "--handle", u.name)

    @classmethod
    def tearDownClass(cls):
        for u in (cls.w, cls.h):
            u.stop()
        try:
            cls.reg.close()
        except Exception:  # noqa: BLE001 (closed by the last test)
            pass
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_synced_space_shared_then_offline(self):
        w, h = self.w, self.h
        r = js(lpc(w.env, "spaces", "new", "crew", "--sync", "--json"))
        self.assertEqual((r["space"], r["synced"]), ("wa_lpc/crew", True))
        n = js(lpc(w.env, "note", "new", "Shift plan", "--space", "crew", "--body", "mango shift at 9", "--json"))
        self.assertEqual(n["sync"], "ok")
        w.lp("ledger", "share", "crew", "--to", "@ah_lpc", "--role", "write")
        inv = js(h.lp("ledger", "invites", "--json"))["incoming"]
        h.lp("ledger", "accept", inv[0]["id"])
        ls = js(lpc(h.env, "spaces", "ls", "--json", "--refresh"))
        self.assertEqual(ls["api"], "online")
        crew = [v for v in ls["spaces"] if v["id"] == "wa_lpc/crew"][0]
        self.assertEqual((crew["role"], crew["group"]), ("write", "shared"))
        hits = js(lpc(h.env, "note", "search", "mango", "--json"))["results"]
        self.assertEqual(hits[0]["ref"], "wa_lpc/crew:shift-plan")
        c = js(lpc(h.env, "note", "comment", "crew:shift-plan", "can we do 10?", "--json"))
        self.assertEqual(c["sync"], "ok")
        rd = js(lpc(w.env, "note", "read", "crew:shift-plan", "--json"))       # Ada's read syncs first
        self.assertEqual([x["body"] for x in rd["comments"]], ["can we do 10?"])
        self.assertTrue(rd["comments"][0]["author"].endswith("@ah_lpc"))
        self.assertFalse(rd.get("offline"))
        # the LogicPacks API goes away: everything keeps working on the local copies
        self.reg.close()
        rd = js(lpc(h.env, "note", "read", "crew:shift-plan", "--json"))
        self.assertTrue(rd["offline"])
        self.assertIn("mango", rd["body"])
        add = js(lpc(h.env, "note", "new", "Offline idea", "--space", "crew", "--body", "papaya", "--json"))
        self.assertEqual(add["sync"], "later")
        self.assertEqual(js(lpc(h.env, "note", "search", "papaya", "--json"))["results"][0]["ref"], "wa_lpc/crew:offline-idea")
        self.assertEqual(js(lpc(h.env, "spaces", "ls", "--json", "--refresh"))["api"], "offline")


if __name__ == "__main__":
    unittest.main()
