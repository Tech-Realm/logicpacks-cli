"""docs/lpc as one bundle, checked against the real lpc of this tree.

The per-page tests (test_docs_lpc_core, _account, _gen_gpu, _ship, _quickstart, _troubleshooting, _generated,
test_docs_sdk_recipes, test_llms_draft) each check their own pages. This file checks what only shows once all the pages
sit together on the release tree:

  * every command the router registers (lp/lpc/main.py COMMANDS, the internal `tool` too) has a page, linked from the
    index's Commands section; every docs/lpc/*.md page is linked from the index and from each OS quick start (the
    quick starts' "All docs" block is docs/lpc/tools/quickstart_links.py --write), and every link resolves;
  * a page of a command that runs does not still call it planned;
  * every `lpc WORD ...` line in a code block names a real command (or sits under a "(planned)" heading);
  * every exit code row uses lpc's one table (lp/lpc/out.py EXIT), with the right name when it gives one;
  * the pack setup files the pages name are the ones lp/lpc/packinit.py writes;
  * end to end: the real `python -m lp.lpc.main` (offline: LPC_API_OFF=1, throwaway HOME and LP_HOME, no keys, no
    binaries) answers --json with one object of lpc's shape, exits with a code its page documents, rejects every option
    a page marks planned (exit 2), and the install wording matches what the installers' binary prefetch really does.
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
sys.path.insert(0, ROOT)

from lp.lpc import main as M  # noqa: E402
from lp.lpc import out as OUT  # noqa: E402
from lp.lpc import packinit  # noqa: E402

INTERNAL = frozenset()                                 # every registered command has a page (tool.md for the agent's `lpc tool`)
QUICKSTARTS = ("quickstart-mac.md", "quickstart-linux.md", "quickstart-windows.md")
PAGE_OF = {"logout": "login", "whoami": "login", "credits": "login"}       # commands documented on another command's page
LINK = re.compile(r"\]\(([^)#\s]+\.md)(?:#[^)]*)?\)")
FENCE = re.compile(r"^```(\w*)\s*$")
SHELL_LANGS = {"sh", "bash", "shell", "powershell", "console", ""}


def read(name):
    with open(os.path.join(DOCS, name), encoding="utf-8") as f:
        return f.read()


def pages():
    return sorted(n for n in os.listdir(DOCS) if n.endswith(".md"))


def section(text, heading):
    """The body of a '## ' (or deeper) heading up to the next heading of the same or a higher level; '' when missing."""
    m = re.search(r"^%s\s*$" % re.escape(heading), text, re.M)
    if not m:
        return ""
    level = len(heading) - len(heading.lstrip("#"))
    nxt = re.search(r"^#{1,%d} " % level, text[m.end():], re.M)
    return text[m.end():m.end() + nxt.start()] if nxt else text[m.end():]


def page_for(cmd):
    return PAGE_OF.get(cmd, cmd) + ".md"


def links(text):
    return set(LINK.findall(text))


def unlinked(names, text, skip=("README.md",)):
    """The page names in `names` that `text` does not link."""
    have = links(text)
    return sorted(n for n in names if n not in have and n not in skip)


def commands_without_page(commands, docs=DOCS, internal=INTERNAL):
    """[(command, page)] for every command with no page file, or whose page never names `lpc <command>`."""
    missing = []
    for cmd in commands:
        if cmd in internal:
            continue
        page = page_for(cmd)
        path = os.path.join(docs, page)
        if not os.path.isfile(path):
            missing.append((cmd, page))
            continue
        with open(path, encoding="utf-8") as f:
            if ("lpc %s" % cmd if cmd != "hub" else "lpc") not in f.read():
                missing.append((cmd, page))
    return missing


def shell_lines(text):
    """[(heading, line)] for every line of a shell-like code block, with the nearest heading above it."""
    out, heading, lang = [], "", None
    for line in text.splitlines():
        m = FENCE.match(line.strip())
        if m:
            lang = None if lang is not None else m.group(1)
            continue
        if lang is None:
            if line.startswith("#"):
                heading = line
            continue
        if lang in SHELL_LANGS:
            out.append((heading, line.strip()))
    return out


def exit_rows(text):
    """[(code, row text)] from the rows of the page's '## Exit codes' table."""
    rows = []
    for line in section(text, "## Exit codes").splitlines():
        m = re.match(r"^\|\s*`?(\d+)`?\s*\|(.*)\|\s*$", line.strip())
        if m:
            rows.append((int(m.group(1)), m.group(2)))
    return rows


def documented_codes(page):
    """Exit codes a page documents: its exit table, else (the account pages) 'exit N' / '| N |' mentions anywhere."""
    text = read(page)
    codes = {c for c, _ in exit_rows(text)}
    codes |= {int(n) for n in re.findall(r"\bexit(?:s| code)? (\d+)\b", text)}
    codes |= {int(n) for n in re.findall(r"^\|\s*`?(\d+)`?\s*\|", text, re.M)}
    return codes


def _load_quickstart_links():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_lpc_quickstart_links", os.path.join(DOCS, "tools", "quickstart_links.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ the real command, offline and isolated
class Lpc:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="lpcdocs-sync-")
        self.home = os.path.join(self.tmp, "home")
        self.work = os.path.join(self.tmp, "work")
        for d in (self.home, self.work):
            os.makedirs(d)
        keep = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")
        self.env = {k: v for k, v in os.environ.items() if k in keep}
        self.env.update(HOME=self.home, USERPROFILE=self.home, LP_HOME=os.path.join(self.home, ".logicpacks"),
                        PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1", LPC_API_OFF="1", LPC_NO_BROWSER="1",
                        LPC_NO_INPUT="1", LPC_BIN_DIR=os.path.join(self.tmp, "no-bins"),
                        LPC_MANIFEST_URL=os.path.join(self.tmp, "no-such-manifest.json"))
        os.makedirs(self.env["LPC_BIN_DIR"])

    def run(self, *argv, cwd=None):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(argv), cwd=cwd or self.work, env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def json(self, *argv, cwd=None):
        rc, so, se = self.run(*(list(argv) + ["--json"]), cwd=cwd)
        lines = [x for x in so.splitlines() if x.strip()]
        if len(lines) != 1:
            raise AssertionError("lpc %s --json printed %d lines: %r (stderr %r)" % (" ".join(argv), len(lines), so[-600:], se[-600:]))
        return rc, json.loads(lines[0])

    def close(self):
        base = os.path.basename(self.tmp)
        if os.path.dirname(self.tmp) == tempfile.gettempdir().rstrip(os.sep) and base.startswith("lpcdocs-sync-"):
            shutil.rmtree(self.tmp, ignore_errors=True)


class Index(unittest.TestCase):
    def setUp(self):
        self.text = read("README.md")
        self.targets = set(LINK.findall(self.text))

    def test_every_registered_command_has_an_indexed_page(self):
        for cmd in M.COMMANDS:
            if cmd in INTERNAL:
                continue
            with self.subTest(cmd=cmd):
                page = page_for(cmd)
                self.assertTrue(os.path.isfile(os.path.join(DOCS, page)), "lpc %s has no page %s" % (cmd, page))
                self.assertIn(page, self.targets, "README.md does not link %s (lpc %s)" % (page, cmd))
                self.assertIn("lpc %s" % cmd if cmd != "hub" else "lpc", read(page))

    def test_every_page_is_indexed_and_every_link_resolves(self):
        for name in pages():
            if name != "README.md":
                self.assertIn(name, self.targets, "%s is not in the index" % name)
        for target in self.targets:
            self.assertTrue(os.path.isfile(os.path.join(DOCS, target)), "README.md links to missing %s" % target)

    def test_every_command_has_a_page_in_the_commands_section(self):
        self.assertEqual(commands_without_page(M.COMMANDS), [], "lpc commands with no page (or a page that never names them)")
        cmds = links(section(self.text, "## Commands"))
        for cmd in M.COMMANDS:
            with self.subTest(cmd=cmd):
                self.assertIn(page_for(cmd), cmds, "README.md's Commands table does not link %s (lpc %s)" % (page_for(cmd), cmd))

    def test_every_page_is_linked_from_each_quickstart(self):
        for name in QUICKSTARTS:
            with self.subTest(quickstart=name):
                self.assertEqual(unlinked(pages(), read(name), skip=()), [],
                                 "%s does not link these pages: run python docs/lpc/tools/quickstart_links.py --write" % name)
                for target in links(read(name)):
                    self.assertTrue(os.path.isfile(os.path.join(DOCS, target)), "%s links to missing %s" % (name, target))

    def test_quickstart_blocks_are_current(self):
        r = subprocess.run([sys.executable, os.path.join(DOCS, "tools", "quickstart_links.py"), "--check"],
                           capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-400:])

    def test_the_checks_fail_on_an_unlinked_page_and_a_command_without_page(self):
        """The helpers above really catch the two mistakes (a fake docs folder, a fake command list)."""
        self.assertEqual(unlinked(["a.md", "b.md", "README.md"], "[a](a.md) [c](c.md#x)"), ["b.md"])
        self.assertEqual(unlinked(["a.md"], "[a](a.md)"), [])
        tmp = tempfile.mkdtemp(prefix="lpcdocs-sync-")
        try:
            with open(os.path.join(tmp, "alpha.md"), "w", encoding="utf-8") as f:
                f.write("# lpc alpha\n")
            with open(os.path.join(tmp, "beta.md"), "w", encoding="utf-8") as f:
                f.write("# something else\n")
            self.assertEqual(commands_without_page(("alpha", "beta", "gamma"), docs=tmp, internal=frozenset()),
                             [("beta", "beta.md"), ("gamma", "gamma.md")])
            self.assertEqual(commands_without_page(("gamma",), docs=tmp, internal=frozenset({"gamma"})), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        ql = _load_quickstart_links()
        idx = "## Start here\n[q](quickstart-mac.md)\n## Commands\n| [hub](hub.md) |\n| [new](new-page.md) |\n"
        blk = ql.block(idx)
        self.assertIn("[new-page](new-page.md)", blk)
        self.assertEqual(ql.with_block("x\n" + ql.BEGIN + "\nold\n" + ql.END + "\ny\n", blk), "x\n" + blk + "\ny\n")

    def test_index_rows_are_ready_when_the_page_is_there(self):
        for line in self.text.splitlines():
            for target in LINK.findall(line):
                if os.path.isfile(os.path.join(DOCS, target)) and line.rstrip().endswith("|"):
                    self.assertNotRegex(line, r"\|\s*planned\s*\|\s*$", "%s is written but the index still says planned" % target)


class Pages(unittest.TestCase):
    def test_built_commands_are_not_called_planned(self):
        for cmd in M.COMMANDS:
            if cmd in INTERNAL:
                continue
            head = read(page_for(cmd)).split("## Options")[0]
            with self.subTest(cmd=cmd):
                self.assertNotRegex(head, r"(?i)status: planned", "%s: lpc %s is registered, the page calls it planned" % (page_for(cmd), cmd))
                self.assertNotIn("coming in this build", head.replace("the LogicPacks page is coming in this build", ""))

    def test_lpc_lines_in_code_blocks_name_real_commands(self):
        ok_words = set(M.COMMANDS) | {f for f, _h in OUT.GLOBAL_FLAGS} | {"-y", "--version", "-V", "--help", "-h"}
        for name in pages():
            for heading, line in shell_lines(read(name)):
                if not re.match(r"^(?:\$ |PS> )?lpc(?:\s|$)", line) or line.startswith("lpc is "):
                    continue                  # not a call; `lpc is /usr/sbin/lpc` is what `type -a lpc` prints
                words = re.sub(r"^(?:\$ |PS> )", "", line).split()
                word = words[1] if len(words) > 1 else ""
                if word in ok_words or word == "" or word[0] in ".~/$[<\\\"'#|&;" or "planned" in heading.lower():
                    continue
                with self.subTest(page=name, line=line):
                    self.fail("%s: `%s` names no lpc command (%r)" % (name, line, word))

    def test_exit_rows_use_the_one_table(self):
        for name in pages():
            for code, row in exit_rows(read(name)):
                with self.subTest(page=name, code=code):
                    self.assertIn(code, OUT.NAME, "%s: exit code %d is not in lp/lpc/out.py EXIT" % (name, code))
                    for named in re.findall(r"`([a-z_]+)`", row):
                        if named in OUT.CODE and row.strip().startswith("`%s`" % named):
                            self.assertEqual(OUT.CODE[named], code, "%s: row %d says %s" % (name, code, named))

    def test_pack_setup_files_are_the_real_ones(self):
        for name in pages():
            self.assertNotIn("LOGICPACKS.md", read(name), "%s names LOGICPACKS.md; packinit writes %s" % (name, ", ".join(packinit.TOP)))
        self.assertIn("PACK.md", packinit.TOP)
        for name in ("init.md", "hub.md", "quickstart-mac.md", "quickstart-linux.md", "quickstart-windows.md"):
            self.assertIn("PACK.md", read(name), name)

    def test_global_flags_in_the_index_match_out(self):
        idx = section(read("README.md"), "## The same for every command")
        for flag, _h in OUT.GLOBAL_FLAGS:
            self.assertIn("`%s`" % flag, idx)
        for env in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT", "LPC_NO_BROWSER"):
            self.assertIn(env, idx)


class RealCommands(unittest.TestCase):
    """The real lpc, offline, in a throwaway HOME."""

    @classmethod
    def setUpClass(cls):
        cls.lpc = Lpc()

    @classmethod
    def tearDownClass(cls):
        cls.lpc.close()

    def check_shape(self, rc, obj, cmd):
        self.assertEqual(obj.get("command"), cmd, obj)
        if obj.get("ok") is True:
            self.assertEqual(rc, 0, obj)
            if cmd != "share":                       # share writes its object before it exits (share.md says so)
                self.assertEqual(obj.get("exit_code"), 0, obj)
        else:
            self.assertIs(obj.get("ok"), False, obj)
            self.assertEqual(obj.get("exit_code"), rc, obj)
            self.assertIn(obj["error"]["code"], OUT.CODE, obj)
            self.assertEqual(OUT.CODE[obj["error"]["code"]], rc, obj)

    def test_harmless_forms_answer_json_with_a_documented_exit(self):
        forms = [("version", []), ("doctor", []), ("stop", ["--all"]), ("whoami", []), ("logout", []),
                 ("spaces", ["ls"]), ("note", ["ls"]), ("agent-help", []), ("connect", ["ls"]), ("update", []),
                 ("code", ["."]), ("hub", ["."]), ("creative", ["--status"]), ("init", [".", "--no-login"]),
                 ("login", ["--no-open"]), ("share", ["--stop"]), ("mail", ["--help"]), ("keys", ["own", "ls"])]
        for cmd, args in forms:
            with self.subTest(cmd=cmd, args=args):
                if args == ["--help"]:
                    rc, so, _se = self.lpc.run(cmd, *args)
                    self.assertEqual(rc, 0)
                    continue
                rc, obj = self.lpc.json(cmd, *args)
                self.check_shape(rc, obj, cmd)
                if rc:
                    self.assertIn(rc, documented_codes(page_for(cmd)), "lpc %s %s exits %d: not on %s" % (cmd, " ".join(args), rc, page_for(cmd)))

    def test_tool_page_matches_the_real_lpc_tool(self):
        """tool.md: the confirm list is what `lpc tool --list` prints; an unknown tool exits 1 with ok false; every tool the
        page names is one conntools runs."""
        page = read("tool.md")
        rc, so, _se = self.lpc.run("tool", "--list")
        self.assertEqual(rc, 0)
        listed = json.loads(so)["destructive"]
        self.assertIn(json.dumps(listed), page, "tool.md shows another confirm list than lpc tool --list")
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "tool"], input=b'{"name": "lpcdocs_no_such_tool"}',
                           cwd=self.lpc.work, env=self.lpc.env, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIs(json.loads(r.stdout)["ok"], False)
        self.assertIsInstance(json.loads(r.stdout)["error"], str)
        # with the global --json flag the error is the usual object, and the page says so
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "tool", "--json"], input=b'{"name": "lpcdocs_no_such_tool"}',
                           cwd=self.lpc.work, env=self.lpc.env, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        d = json.loads(r.stdout)
        self.assertEqual((d["ok"], d["command"], d["exit_code"]), (False, "tool", 1))
        self.assertLessEqual({"code", "message"}, set(d["error"]))
        self.assertIn('"error": {"code": "error", "message":', page)
        self.assertIn('"command": "tool", "exit_code": 1', page)
        self.assertEqual({c for c, _ in exit_rows(page)}, {0, 1, 2})      # 2: an option lpc tool does not know
        with open(os.path.join(ROOT, "lp", "lpc", "conntools.py"), encoding="utf-8") as f:
            names = set(re.findall(r'"((?:cf|gh)_[a-z_]+)"', f.read()))
        named = set(re.findall(r"`((?:cf|gh)_[a-z_]+)`", page))
        self.assertEqual(named, names, "tool.md and lp/lpc/conntools.py name different tools")

    def test_missing_folder_exit_code_is_documented(self):
        missing = os.path.join(self.lpc.tmp, "no-such-folder")
        for cmd in ("hub", "code", "creative", "init"):
            with self.subTest(cmd=cmd):
                rc, obj = self.lpc.json(cmd, missing)
                self.check_shape(rc, obj, cmd)
                self.assertEqual(rc, OUT.CODE["not_found"], obj)
                self.assertIn(rc, documented_codes(page_for(cmd)))
        rc, obj = self.lpc.json(missing)                # the router cannot tell a folder from a mistyped command
        self.assertEqual((rc, obj["error"]["code"]), (2, "usage"))
        self.assertIn("`lpc /nope` exits 2", read("hub.md"))

    def test_options_marked_planned_are_still_rejected(self):
        """Every flag an Options table marks planned exits 2 (usage) in the real lpc. When one starts working, its page must
        say built. Subcommands marked planned (note rm, spaces share ...) are checked the same way."""
        checks = [   # (page, the option cell the row starts with, a call that uses it)
            ("agent-help.md", "`--command", ["agent-help", "--command", "code"]),
            ("init.md", "`--no-pack`", ["init", ".", "--no-login", "--no-pack"]),
            ("init.md", "`--force`", ["init", ".", "--no-login", "--force"]),
            ("login.md", "`--timeout", ["login", "--timeout", "5"]),
            ("login.md", "`--all-computers`", ["logout", "--all-computers"]),
            ("note.md", "`dump", ["note", "dump", "lpcdocs sync check"]),
            ("note.md", "`rm", ["note", "rm", "lpcdocs-no-such-note"]),
            ("spaces.md", "`share", ["spaces", "share", "lpcdocs-no-such-space", "--to", "@nobody"]),
            ("spaces.md", "`rm", ["spaces", "rm", "lpcdocs-no-such-space"]),
        ]
        for page, cell, argv in checks:
            row = [ln for ln in read(page).splitlines() if ln.startswith("| " + cell)]
            with self.subTest(page=page, argv=argv):
                self.assertTrue(row and row[0].rstrip().rstrip("|").rstrip().endswith("planned"),
                                "%s has no planned row for %s" % (page, cell))
                rc, so, se = self.lpc.run(*argv)
                self.assertEqual(rc, 2, "%s marks `%s` planned but lpc answers %d: %s" % (page, " ".join(argv), rc, (so + se)[-400:]))

    def test_install_wording_matches_the_binary_prefetch(self):
        """The installers end with `lpc doctor --fetch`. If that form is not accepted (exit 2), the binaries come on first
        use, and the quick starts must not promise that the installer downloads them."""
        install_sh = os.path.join(ROOT, "install", "install.sh")
        if not os.path.isfile(install_sh):
            self.skipTest("no install/install.sh in this tree")
        with open(install_sh, encoding="utf-8") as f:
            uses_fetch = "doctor --fetch" in f.read()
        rc, _so, _se = self.lpc.run("doctor", "--fetch")
        fetch_works = rc != 2
        for name in ("quickstart-mac.md", "quickstart-linux.md", "quickstart-windows.md"):
            text = " ".join(read(name).split())
            with self.subTest(page=name):
                if uses_fetch and not fetch_works:
                    self.assertNotRegex(text, r"\band downloads the native parts\b")
                    self.assertIn("lpc fetches them on first use", text)
                self.assertRegex(text, r"native parts (?:for this Mac )?\(SHA-256 checked\)")


if __name__ == "__main__":
    unittest.main()
