"""docs/lpc/ pages for the account and notes commands: login (with whoami, logout), init, spaces, note, agent-help.

Always checked: each page exists, starts with an `# lpc ...` title, has the required sections in order with
`## TODO for owners` last, no em-dash or en-dash, no skipped heading levels, every option row says built or planned,
every planned option has a TODO line, exit codes come from lpc's one table (agent-help lists that table exactly),
relative links resolve, code fences name a language and no key-looking value is in the text.

Checked against the code when it is there (this tree, or the trees in LPC_DOCS_SRC, separated by os.pathsep, read-only):
every option marked built is in the command's source and every planned --flag is not; then the real commands run in a
child python (throwaway LP_HOME, LPC_API_OFF=1, LPC_OFFLINE=1, LPC_NO_BROWSER=1, file vault, stdin closed, no network)
and every exit code they give is the one the page documents, and every JSON field they print is named on the page.

  LPC_DOCS_SRC=$PWD/../lpc-login:$PWD/../lpc-spaces:$PWD/../lpc-agentux python3 -m unittest tests.test_docs_lpc_account
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
PAGES = {   # page -> (title start, command modules whose source holds its options)
    "login": ("# lpc login", ("cmd_login.py",)),
    "init": ("# lpc init", ("cmd_init.py",)),
    "spaces": ("# lpc spaces", ("cmd_spaces.py",)),
    "note": ("# lpc note", ("cmd_note.py", "cmd_spaces.py")),     # --json/--offline/--no-open live in cmd_spaces
    "agent-help": ("# lpc agent-help", ("cmd_agent_help.py",)),
}
SECTIONS = ("## Synopsis", "## Options", "## Examples", "### Mac and Linux", "### Windows (PowerShell)",
            "## JSON output", "## Exit codes", "## Offline", "## Related", "## TODO for owners")
DASHES = ("\u2014", "\u2013")
STATUSES = ("built", "built (router)", "planned")
# lp/lpc/out.py EXIT, the documented table (never renumbered, only added to)
EXIT_TABLE = [(0, "ok"), (1, "error"), (2, "usage"), (3, "not_signed_in"), (4, "api_unavailable"), (5, "needs_confirm"),
              (6, "not_found"), (7, "limit"), (8, "conflict"), (9, "missing_dependency"), (10, "unsupported"),
              (11, "timeout"), (12, "network"), (13, "forbidden"), (14, "name_clash"), (130, "interrupted"),
              (143, "terminated")]
SECRETISH = re.compile(r"lpk_[A-Za-z0-9]{8,}|\bsk-[A-Za-z0-9_-]{16,}|lp_sealed_[A-Za-z0-9]{6,}|ghp_[A-Za-z0-9]{16,}")


def read(page):
    with open(os.path.join(DOCS, page + ".md"), encoding="utf-8") as f:
        return f.read()


def prose(text):
    """The page without its fenced code blocks (a `# comment` in a shell block is not a heading)."""
    return re.sub(r"^\s*```.*?^\s*```[ \t]*$", "", text, flags=re.M | re.S)


def section(text, heading):
    start = text.index(heading + "\n") + len(heading) + 1
    nxt = re.search(r"^## ", text[start:], re.M)
    return text[start:start + nxt.start()] if nxt else text[start:]


def option_rows(text):
    """[(first cell without backticks, status)] of every table row in ## Options (all its tables)."""
    rows = []
    for line in section(text, "## Options").splitlines():
        line = line.strip()
        if not line.startswith("| `"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        rows.append((cells[0].replace("`", ""), cells[-1]))
    return rows


def flags_of(cell):
    return re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*|-[A-Za-z])(?![\w-])", cell)


def exit_codes(text):
    out = []
    for line in section(text, "## Exit codes").splitlines():
        m = re.match(r"^\|\s*(\d+)\s*\|", line.strip())
        if m:
            out.append(int(m.group(1)))
    return out


def backticked(text):
    return set(re.findall(r"`([^`\n]+)`", text))


def trees():
    env = os.environ.get("LPC_DOCS_SRC")
    return [t for t in (env.split(os.pathsep) if env else [ROOT]) if t]


def find_src(name):
    for t in trees():
        p = os.path.join(t, "lp", "lpc", name)
        if os.path.isfile(p):
            return t, p
    return None, None


def src_text(name):
    _t, p = find_src(name)
    if not p:
        return None
    with open(p, encoding="utf-8") as f:
        return f.read()


class StaticPages(unittest.TestCase):
    def test_pages_exist_with_title(self):
        for page, (title, _m) in PAGES.items():
            with self.subTest(page=page):
                first = read(page).splitlines()[0]
                self.assertTrue(first.startswith(title), first)

    def test_sections_in_order_todo_last(self):
        for page in PAGES:
            text = read(page)
            with self.subTest(page=page):
                pos = [text.find("\n" + s + "\n") for s in SECTIONS]
                self.assertNotIn(-1, pos, [s for s, p in zip(SECTIONS, pos) if p < 0])
                self.assertEqual(pos, sorted(pos))
                h2 = re.findall(r"^## .*$", prose(text), re.M)
                self.assertEqual(h2[-1], "## TODO for owners")
                self.assertEqual(len(h2), len(set(h2)), "duplicate ## heading")
                todo = section(text, "## TODO for owners")
                self.assertTrue(re.search(r"^- M\d", todo, re.M), "TODO items name their owner milestone")

    def test_no_em_or_en_dash(self):
        for page in PAGES:
            text = read(page)
            for d in DASHES:
                with self.subTest(page=page, dash=hex(ord(d))):
                    self.assertNotIn(d, text, "line %d" % (text[:text.find(d)].count("\n") + 1) if d in text else "")

    def test_heading_levels(self):
        for page in PAGES:
            levels = [len(m) for m in re.findall(r"^(#+) ", prose(read(page)), re.M)]
            with self.subTest(page=page):
                self.assertEqual(levels[0], 1)
                self.assertEqual(levels.count(1), 1)
                for a, b in zip(levels, levels[1:]):
                    self.assertLessEqual(b, a + 1, "heading level skipped")

    def test_every_option_has_a_status_and_planned_ones_a_todo(self):
        for page in PAGES:
            text = read(page)
            todo = section(text, "## TODO for owners")
            rows = option_rows(text)
            with self.subTest(page=page):
                self.assertTrue(rows)
            for cell, status in rows:
                with self.subTest(page=page, option=cell):
                    self.assertIn(status, STATUSES)
                    if status == "planned":
                        word = (flags_of(cell) or [cell.split()[0]])[0]
                        self.assertIn(word, todo, "planned %s has no TODO line" % cell)

    def test_exit_codes_from_the_one_table(self):
        known = {c for c, _n in EXIT_TABLE}
        for page in PAGES:
            codes = exit_codes(read(page))
            with self.subTest(page=page):
                self.assertIn(0, codes)
                self.assertFalse(set(codes) - known, "codes not in lpc's table")
                self.assertEqual(len(codes), len(set(codes)))

    def test_agent_help_lists_the_whole_table(self):
        rows = re.findall(r"^\|\s*(\d+)\s*\|\s*`([a-z_]+)`\s*\|", section(read("agent-help"), "## Exit codes"), re.M)
        self.assertEqual([(int(c), n) for c, n in rows], EXIT_TABLE)

    def test_relative_links_resolve(self):
        for page in PAGES:
            for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", read(page)):
                if re.match(r"^[a-z]+:", target):
                    continue
                with self.subTest(page=page, link=target):
                    self.assertTrue(os.path.exists(os.path.normpath(os.path.join(DOCS, target))))

    def test_code_fences_name_a_language(self):
        for page in PAGES:
            fences = re.findall(r"^```(.*)$", read(page), re.M)
            with self.subTest(page=page):
                self.assertEqual(len(fences) % 2, 0)
                self.assertTrue(all(f for f in fences[0::2]), "an opening fence without a language")

    def test_no_secret_looking_values(self):
        for page in PAGES:
            with self.subTest(page=page):
                self.assertIsNone(SECRETISH.search(read(page)))

    def test_login_page_says_what_it_pulls(self):
        text = read("login")
        for words in ("credits", "placeholder", "never prints", "--no-open", "--json", "LOGICPACKS_API_KEY", "lpc logout",
                      "lpc whoami", "device", "keyd"):
            with self.subTest(words=words):
                self.assertIn(words.lower(), text.lower())

    def test_spaces_pages_say_local_first(self):
        for page in ("spaces", "note"):
            text = read(page).lower()
            with self.subTest(page=page):
                self.assertIn("local first", text)
                self.assertIn("when it answers", text)


class AgainstSource(unittest.TestCase):
    """Built options are in the code, planned --flags are not (skipped where the command's code is not in reach)."""

    def test_built_options_in_code_planned_not(self):
        router = src_text("out.py") or ""
        checked = 0
        for page, (_t, mods) in PAGES.items():
            srcs = [src_text(m) for m in mods]
            if not all(srcs):
                continue
            src = "\n".join(srcs)
            if page == "login":
                src += "\n" + (src_text("account.py") or "")
            for cell, status in option_rows(read(page)):
                for flag in flags_of(cell):
                    with self.subTest(page=page, flag=flag, status=status):
                        quoted = ('"%s"' % flag) in src or ("'%s'" % flag) in src
                        if status == "built":
                            self.assertTrue(quoted, "%s marked built but not in %s" % (flag, mods))
                        elif status == "built (router)":
                            if router:
                                self.assertIn('"%s"' % flag, router)
                        else:
                            self.assertFalse(quoted, "%s is in the code now: mark it built" % flag)
                        checked += 1
                if re.match(r"^[A-Z][A-Z0-9_]+$", cell) and status == "built":      # env variables (login)
                    with self.subTest(page=page, env=cell):
                        self.assertIn(cell, src + router + (src_text("api.py") or ""))
        if not checked:
            self.skipTest("no lp/lpc command source in reach (set LPC_DOCS_SRC)")


_RUNNER = r"""
import contextlib, importlib, io, json, sys
tree, mod, fn, argv = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, tree)
out, err = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    try:
        rc = getattr(importlib.import_module(mod), fn)(argv)
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
sys.__stdout__.write(json.dumps({"rc": rc, "out": out.getvalue(), "err": err.getvalue()}))
"""


class RealCommands(unittest.TestCase):
    """The real commands, offline, in a throwaway home: exit codes and JSON fields match the pages."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-docs-acct-")
        cls.home = os.path.join(cls.tmp, "home")
        cls.work = os.path.join(cls.tmp, "work")
        os.makedirs(cls.home)
        os.makedirs(cls.work)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def env(self):
        e = {k: v for k, v in os.environ.items() if not (k.startswith("LPC_") or k.startswith("LP_") or k == "LOGICPACKS_API_KEY")}
        e.update(LP_HOME=self.home, LP_MASTER_BACKEND="file", LPC_API_OFF="1", LPC_OFFLINE="1", LPC_NO_BROWSER="1",
                 LP_NO_BROWSER="1", LPC_API_BASE="http://127.0.0.1:9", LP_REGISTRY="http://127.0.0.1:9",
                 LP_ACCESS_API="http://127.0.0.1:9", PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1")
        return e

    def run_cmd(self, srcfile, mod, fn, argv):
        tree, _p = find_src(srcfile)
        if not tree:
            self.skipTest("lp/lpc/%s not in reach (set LPC_DOCS_SRC)" % srcfile)
        p = subprocess.run([sys.executable, "-I", "-B", "-c", _RUNNER, tree, mod, fn, json.dumps(argv)], cwd=self.work,
                           env=self.env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        r = json.loads(p.stdout)
        r["json"] = None
        lines = [ln for ln in r["out"].splitlines() if ln.strip()]
        if lines and lines[-1].lstrip().startswith("{"):
            r["json"] = json.loads(lines[-1])
        return r

    def documented(self, page, obj, nested=()):
        """Every key of obj (and of the first item of the list fields in nested) is named in backticks on the page."""
        names = backticked(read(page))
        names |= {w for n in list(names) for w in re.findall(r"[a-z_]+", n)}
        missing = [k for k in obj if k not in names]
        for field in nested:
            v = obj.get(field)
            if isinstance(v, list) and v and isinstance(v[0], dict):
                missing += ["%s.%s" % (field, k) for k in v[0] if k not in names]
        self.assertEqual(missing, [], "JSON fields the real command prints but %s.md does not name" % page)

    def assertExit(self, page, r, code):
        self.assertEqual(r["rc"], code, r["out"][-500:] + r["err"][-500:])
        self.assertIn(code, exit_codes(read(page)))

    # ---------------------------------------------------------------- login / whoami / logout / init
    def login(self, *argv):
        return self.run_cmd("cmd_login.py", "lp.lpc.cmd_login", "main", list(argv))

    def test_login_api_down(self):
        r = self.login("login", "--json")
        self.assertExit("login", r, 4)
        err = r["json"]["error"]
        code = err["code"] if isinstance(err, dict) else err
        self.assertIn(code, backticked(read("login")) | {w for b in backticked(read("login")) for w in re.findall(r"[a-z_]+", b)})
        self.assertIs(r["json"]["ok"], False)
        t = self.login("login", "--no-open")
        self.assertExit("login", t, 4)
        self.assertIn("The LogicPacks API is not answering right now", t["err"])
        self.assertIn("The LogicPacks API is not answering right now", read("login"))
        self.assertExit("login", self.login("login", "--start"), 4)

    def test_login_usage(self):
        self.assertExit("login", self.login("login", "--bogus"), 2)

    def test_whoami_signed_out(self):
        r = self.login("whoami", "--json")
        self.assertExit("login", r, 3)
        self.assertIs(r["json"]["signed_in"], False)
        self.documented("login", r["json"])
        self.assertExit("login", self.login("whoami", "--cached", "--json"), 3)

    def test_logout(self):
        r = self.login("logout", "--json")
        self.assertExit("login", r, 0)
        self.documented("login", r["json"])

    def test_init(self):
        r = self.login("init", self.work, "--no-login", "--json")
        self.assertExit("init", r, 0)
        self.documented("init", r["json"])
        self.assertIn(r["json"]["account"], backticked(read("init")))
        off = self.login("init", self.work, "--json")
        self.assertExit("init", off, 0)
        self.assertEqual(off["json"]["account"], "offline")
        self.assertIn("offline", backticked(read("init")))
        self.assertExit("init", self.login("init", os.path.join(self.work, "no-such-dir")), 6)
        self.assertExit("init", self.login("init", "--bogus"), 2)

    # ---------------------------------------------------------------- spaces / note
    def spaces(self, *argv):
        return self.run_cmd("cmd_spaces.py", "lp.lpc.cmd_spaces", "run", list(argv))

    def note(self, *argv):
        return self.run_cmd("cmd_note.py", "lp.lpc.cmd_note", "run", list(argv))

    def test_spaces_and_notes_offline(self):
        r = self.spaces("new", "docsdemo", "--json")
        self.assertExit("spaces", r, 0)
        self.documented("spaces", r["json"])
        n = self.note("new", "Deploy steps", "--body", "lpc deploy then check the url", "--space", "docsdemo", "--json")
        self.assertExit("note", n, 0)
        self.documented("note", n["json"])
        ref = n["json"]["ref"]
        for args, page, nested in ((("ls", "--json"), "spaces", ("spaces",)),
                                   (("open", "docsdemo", "--no-open", "--json"), "spaces", ("notes", "categories")),
                                   (("search", "deploy", "--json"), "spaces", ("results",)),
                                   (("stop", "--json"), "spaces", ())):
            with self.subTest(spaces=args[0]):
                r = self.spaces(*args)
                self.assertExit(page, r, 0)
                self.documented(page, r["json"], nested)
        self.assertEqual(self.spaces("search", "deploy", "--json")["json"]["results"][0]["ref"], ref)
        for args, nested in ((("edit", ref, "--append", "works on Windows too", "--json"), ()),
                             (("comment", ref, "fails on a fresh folder", "--kind", "issue", "--json"), ()),
                             (("read", ref, "--json"), ("comments",)),
                             (("ls", "--space", "docsdemo", "--json"), ("notes", "categories")),
                             (("search", "fresh", "deploy", "--json"), ("results",))):
            with self.subTest(note=args[0]):
                r = self.note(*args)
                self.assertExit("note", r, 0)
                self.documented("note", r["json"], nested)

    def test_spaces_and_notes_errors(self):
        r = self.note("read", "no-such-note", "--json")
        self.assertExit("note", r, 6)
        self.assertEqual(r["json"]["error"]["code"], "not_found")
        self.assertEqual(sorted(r["json"]), ["command", "error", "exit_code", "ok"])
        self.assertExit("spaces", self.spaces("open", "no-such-space", "--json"), 6)
        fake = "sk-" + "proj-" + "Q" * 20 + "7" * 20          # key-looking, made up, never printed
        s = self.note("new", "leak", "--body", "the key " + fake, "--json")
        self.assertExit("note", s, 13)
        self.assertNotIn(fake, s["out"] + s["err"])
        self.assertExit("note", self.note("bogus-action", "--json"), 2)
        self.assertExit("spaces", self.spaces("bogus-action", "--json"), 2)
        self.assertExit("note", self.note("edit", "anything", "--json"), 2)
        self.assertExit("spaces", self.spaces("new", "synced-one", "--sync", "--json"), 4)

    # ---------------------------------------------------------------- agent-help
    def agent_help(self, *argv):
        tree, _p = find_src("cmd_agent_help.py")
        if not tree or not os.path.isfile(os.path.join(tree, "lp", "lpc", "main.py")):
            self.skipTest("lpc agent-help not in reach (set LPC_DOCS_SRC)")
        return self.run_cmd("cmd_agent_help.py", "lp.lpc.main", "main", ["agent-help"] + list(argv))

    def test_agent_help(self):
        r = self.agent_help("--json")
        self.assertExit("agent-help", r, 0)
        d = r["json"]
        self.assertEqual(d["schema"], "lpc-agent-help/1")
        self.documented("agent-help", {k: v for k, v in d.items() if k != "commands"})
        self.assertEqual([(e["code"], e["name"]) for e in d["exit_codes"]], EXIT_TABLE)
        self.assertEqual([g["flag"] for g in d["global_flags"]][:4], ["--json", "--yes", "--no-input", "--no-open"])
        for g in d["global_flags"]:
            self.assertIn("`%s`" % g["flag"], read("agent-help"))
        self.assertTrue(self.agent_help("--llms")["out"].startswith("# lpc"))
        self.assertIn("lpc", self.agent_help("--agents-md")["out"])
        self.assertIn("Commands", self.agent_help()["out"])
        self.assertExit("agent-help", self.agent_help("--bogus", "--json"), 2)


if __name__ == "__main__":
    unittest.main()
