"""docs/lpc pages that come from the code: exit-codes.md (from lp/lpc/out.py's EXIT) and env.md (every LPC_*/LP_* env
var read under lp/, found by docs/lpc/tools/scan_env.py). These tests fail when a page drifts from the code, prove the
generators notice a change, and check the hand-written pages (mail, keys, name-clash) still match the commands they
describe. The end-to-end parts run the real scripts and the real `lpc` router (python -m lp.lpc.main), offline."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
TOOLS = os.path.join(DOCS, "tools")
NEW_PAGES = ("mail.md", "keys.md", "exit-codes.md", "env.md", "name-clash.md")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen_exit = _load("_gen_exit_codes", os.path.join(TOOLS, "gen_exit_codes.py"))
scan_env = _load("_scan_env", os.path.join(TOOLS, "scan_env.py"))
meanings = _load("_env_meanings", os.path.join(TOOLS, "env_meanings.py")).MEANINGS


def _read(name):
    with open(os.path.join(DOCS, name), encoding="utf-8") as f:
        return f.read()


def _env():
    home = tempfile.mkdtemp(prefix="lpc-docs-home-")
    env = dict(os.environ, HOME=home, LP_HOME=os.path.join(home, ".logicpacks"), PYTHONPATH=ROOT, LPC_API_OFF="1",
               LPC_API_BASE="http://127.0.0.1:9", LP_REGISTRY="http://127.0.0.1:9", LP_NO_UPDATE_CHECK="1",
               LP_NO_NOTICES="1", LPC_NO_BROWSER="1")
    for k in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT"):
        env.pop(k, None)
    return home, env


def _run(args, cwd=ROOT, env=None):
    home = None
    if env is None:
        home, env = _env()
    try:
        r = subprocess.run([sys.executable] + list(args), capture_output=True, text=True, cwd=cwd, env=env, timeout=120,
                           stdin=subprocess.DEVNULL)
    finally:
        if home:
            shutil.rmtree(home, ignore_errors=True)
    return r.returncode, r.stdout, r.stderr


# ---------------------------------------------------------------- exit-codes.md
class ExitCodesPage(unittest.TestCase):
    def test_page_matches_out_py(self):
        self.assertEqual(_read("exit-codes.md"), gen_exit.render(),
                         "docs/lpc/exit-codes.md drifted from lp/lpc/out.py: run python docs/lpc/tools/gen_exit_codes.py --write")

    def test_every_code_is_a_row(self):
        out = gen_exit.load_out()
        page = _read("exit-codes.md")
        for name, (code, meaning) in out.EXIT.items():
            self.assertIn("| %d | `%s` | %s |" % (code, name, meaning), page)
        self.assertIn('"exit_code": %d' % out.CODE["not_found"], page)

    def test_generator_notices_a_new_code(self):
        d = tempfile.mkdtemp()
        try:
            with open(gen_exit.OUT_PY, encoding="utf-8") as f:
                src = f.read()
            marker = '    "interrupted": (130,'
            self.assertIn(marker, src)
            changed = src.replace(marker, '    "docs_drift_probe": (99, "a code only this test adds"),\n' + marker)
            p = os.path.join(d, "out.py")
            with open(p, "w", encoding="utf-8") as f:
                f.write(changed)
            page = gen_exit.render(gen_exit.load_out(p))
            self.assertIn("| 99 | `docs_drift_probe` | a code only this test adds |", page)
            self.assertNotEqual(page, _read("exit-codes.md"))
        finally:
            shutil.rmtree(d)

    def test_script_check_end_to_end(self):
        rc, _o, e = _run([os.path.join(TOOLS, "gen_exit_codes.py"), "--check"])
        self.assertEqual(rc, 0, e)
        rc, o, _e = _run([os.path.join(TOOLS, "gen_exit_codes.py")])
        self.assertEqual(rc, 0)
        self.assertEqual(o, _read("exit-codes.md"))

    def test_script_check_fails_on_a_stale_page(self):
        d = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(d, "docs", "lpc", "tools"))
            os.makedirs(os.path.join(d, "lp", "lpc"))
            shutil.copy(os.path.join(TOOLS, "gen_exit_codes.py"), os.path.join(d, "docs", "lpc", "tools"))
            shutil.copy(gen_exit.OUT_PY, os.path.join(d, "lp", "lpc", "out.py"))
            with open(os.path.join(d, "docs", "lpc", "exit-codes.md"), "w", encoding="utf-8") as f:
                f.write(_read("exit-codes.md").replace("| 6 | `not_found`", "| 66 | `not_found`"))
            tool = os.path.join(d, "docs", "lpc", "tools", "gen_exit_codes.py")
            rc, _o, e = _run([tool, "--check"], cwd=d)
            self.assertEqual(rc, 1)
            self.assertIn("out of date", e)
            self.assertEqual(_run([tool, "--write"], cwd=d)[0], 0)
            self.assertEqual(_run([tool, "--check"], cwd=d)[0], 0)
        finally:
            shutil.rmtree(d)

    def test_real_lpc_exit_matches_the_table(self):
        """The router's own usage error: the code and the JSON name the page documents."""
        out = gen_exit.load_out()
        rc, o, e = _run(["-m", "lp.lpc.main", "--json", "no-such-command-for-docs"])
        self.assertEqual(rc, out.CODE["usage"], e)
        d = json.loads(o)
        self.assertEqual((d["ok"], d["error"]["code"], d["exit_code"]), (False, "usage", out.CODE["usage"]))


# ---------------------------------------------------------------- env.md
class EnvPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.found = scan_env.scan()

    def test_page_matches_the_code(self):
        self.assertEqual(_read("env.md"), scan_env.render(self.found),
                         "docs/lpc/env.md drifted from the code: run python docs/lpc/tools/scan_env.py --write")

    def test_every_variable_read_has_a_meaning(self):
        missing = sorted(n for n in self.found if not (meanings.get(n) or "").strip())
        self.assertEqual(missing, [], "add these to docs/lpc/tools/env_meanings.py, then scan_env.py --write")

    def test_no_meaning_for_a_variable_no_longer_read(self):
        stale = sorted(n for n in meanings if n not in self.found)
        self.assertEqual(stale, [], "the code no longer reads these: drop them from env_meanings.py, then scan_env.py --write")

    def test_other_names_are_still_used(self):
        other = _load("_env_meanings2", os.path.join(TOOLS, "env_meanings.py")).OTHER
        for n in ("LOGICPACKS_API_KEY", "LPMAIL_BIN", "LPMAIL_GOOGLE_CLIENT_ID", "LPMAIL_MS_CLIENT_ID"):
            self.assertIn(n, other)
        for n, (f, m) in other.items():
            self.assertTrue(m.strip())
            if not os.path.exists(os.path.join(ROOT, f)):
                continue   # the public tree has no deployd/ (native sources): the name is checked in the full repo
            with open(os.path.join(ROOT, f), encoding="utf-8") as fh:
                self.assertIn('"%s"' % n, fh.read(), "%s is no longer read in %s" % (n, f))
        page = _read("env.md")
        for n in re.findall(r"`(LPMAIL_[A-Z_]+|LOGICPACKS_API_KEY)`", _read("mail.md") + _read("keys.md")):
            self.assertIn("`%s`" % n, page, "a page names %s but env.md does not" % n)

    def test_known_reads_are_found(self):
        for n in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT", "LPC_NO_BROWSER", "LPC_API_BASE", "LPC_API_OFF", "LPC_PREFER",
                  "LP_HOME", "LP_REGISTRY", "LP_ASKED_BY", "LP_OWN_BASE_<...>"):
            self.assertIn(n, self.found)
        # set for a child only, never read in Python: not listed
        for n in ("LP_PACK", "LPC_TOOL_CMD", "LP_AI_STATUS"):
            self.assertNotIn(n, self.found)

    def test_every_lpc_env_the_spec_documents_is_on_the_page(self):
        page = _read("env.md")
        with open(os.path.join(ROOT, "lp", "lpc", "spec.py"), encoding="utf-8") as f:
            src = f.read()
        for n in sorted(set(__import__("re").findall(r'"(LPC_[A-Z0-9_]+)"', src))):
            self.assertIn("`%s`" % n, page)

    def test_scanner_rules(self):
        d = tempfile.mkdtemp()
        try:
            pkg = os.path.join(d, "lp")
            os.makedirs(os.path.join(pkg, "lpc"))
            with open(os.path.join(pkg, "lpc", "a.py"), "w") as f:
                f.write(textwrap.dedent('''
                    import os
                    from os import environ
                    def _on(name):
                        return os.environ.get(name, "") not in ("", "0")
                    A = os.environ.get("LPC_A")
                    B = os.getenv("LP_B", "x")
                    C = os.environ["LPC_C"]
                    D = "LP_D" in os.environ
                    E = environ.get("LPC_E")
                    F = _on("LPC_F")
                    G = os.environ.get("LP_G_%s" % "X")
                    H = [os.environ.get(n) for n in ("LPC_H1", "LPC_H2")]
                    for k in ("LP_I",):
                        os.environ.pop(k, None)
                    os.environ["LPC_WRITE_ONLY"] = "1"
                    env = {}
                    env["LP_CHILD_ONLY"] = "1"
                    NOT_ENV = {"LPC_IN_A_DICT": 1}
                    LOWER = os.environ.get("lpc_lower")
                    OTHER = os.environ.get("OPENAI_API_KEY")
                '''))
            found = scan_env.scan(pkg)
            self.assertEqual(sorted(found), ["LPC_A", "LPC_C", "LPC_E", "LPC_F", "LPC_H1", "LPC_H2", "LP_B", "LP_D",
                                             "LP_G_<...>", "LP_I"])
            self.assertEqual(found["LPC_A"], ["lp/lpc/a.py"])
            with self.assertRaises(SystemExit) as cm:
                scan_env.render(found, {"LPC_A": "a"})
            self.assertIn("LPC_C", str(cm.exception))
            page = scan_env.render({"LPC_A": ["lp/lpc/a.py"], "LP_B": ["lp/x.py"]}, {"LPC_A": "the a", "LP_B": "the b"})
            self.assertIn("| `LPC_A` | the a | `lpc/a.py` |", page)
            self.assertIn("| `LP_B` | the b | `x.py` |", page)
            self.assertLess(page.index("LPC_A"), page.index("## Read by the lp CLI"))
            self.assertGreater(page.index("`LP_B`"), page.index("## Read by the lp CLI"))
        finally:
            shutil.rmtree(d)

    def test_script_check_end_to_end(self):
        rc, _o, e = _run([os.path.join(TOOLS, "scan_env.py"), "--check"])
        self.assertEqual(rc, 0, e)
        rc, o, _e = _run([os.path.join(TOOLS, "scan_env.py")])
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(l.split()[0] for l in o.splitlines()), sorted(self.found))

    def test_script_check_fails_when_the_code_reads_a_new_variable(self):
        d = tempfile.mkdtemp()
        try:
            tools = os.path.join(d, "docs", "lpc", "tools")
            os.makedirs(tools)
            for f in ("scan_env.py", "env_meanings.py"):
                shutil.copy(os.path.join(TOOLS, f), tools)
            shutil.copytree(os.path.join(ROOT, "lp"), os.path.join(d, "lp"),
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.json", "*.html", "*.txt", "*.md"))
            shutil.copy(os.path.join(DOCS, "env.md"), os.path.join(d, "docs", "lpc", "env.md"))
            tool = os.path.join(tools, "scan_env.py")
            self.assertEqual(_run([tool, "--check"], cwd=d)[0], 0)
            with open(os.path.join(d, "lp", "lpc", "zz_docs_probe.py"), "w") as f:
                f.write('import os\nX = os.environ.get("LPC_DOCS_DRIFT_PROBE")\n')
            rc, _o, e = _run([tool, "--check"], cwd=d)
            self.assertEqual(rc, 1)
            self.assertIn("LPC_DOCS_DRIFT_PROBE", e)
        finally:
            shutil.rmtree(d)


# ---------------------------------------------------------------- hand-written pages
class HandWrittenPages(unittest.TestCase):
    def test_pages_exist_and_relative_links_resolve(self):
        import re
        for name in NEW_PAGES:
            text = _read(name)
            self.assertTrue(text.startswith("# "), name)
            for target in re.findall(r"\]\(([^)#\s]+\.md)(?:#[^)]*)?\)", text):
                if "://" not in target:
                    self.assertTrue(os.path.isfile(os.path.join(DOCS, target)), "%s links to missing %s" % (name, target))

    def test_no_secret_looking_values(self):
        import re
        for name in NEW_PAGES:
            text = _read(name)
            self.assertIsNone(re.search(r"\b(sk-[A-Za-z0-9]{16,}|lpk_[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|r8_[A-Za-z0-9]{20,})",
                                        text), name)

    def test_mail_page_covers_the_spec(self):
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import cmd_mail
        finally:
            sys.path.pop(0)
        page = _read("mail.md")
        for sub in cmd_mail.SPEC["subcommands"]:
            self.assertIn("lpc mail %s" % sub, page, "mail.md does not show lpc mail %s" % sub)
        for field in cmd_mail.SPEC["json"]:
            self.assertIn("`%s`" % field, page)
        for name in cmd_mail.SPEC["exits"]:
            self.assertIn(name, page)
        for flag in cmd_mail.FIELDS + ("--dry-run", "--password-stdin", "--oauth", "--reply-to", "--forward",
                                           "--with-secrets"):
            self.assertIn(flag, page)
        for preset in ("gmail", "outlook", "icloud", "fastmail", "zoho", "yahoo", "custom"):
            self.assertIn("`%s`" % preset, page)
        self.assertIn("Email", page)

    def test_keys_page_names_every_key_lpc_reads(self):
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import account
            from lp import ownproviders
        finally:
            sys.path.pop(0)
        page = _read("keys.md")
        names = set()
        for _kind, own in account.FEATURES.values():
            names.update(own)
        names.update(p["vault"] for p in ownproviders.PROVIDERS.values())
        names.update(("FAL_KEY", "GOOGLE_API_KEY", "CLOUDFLARE_API_TOKEN", "LPC_GITHUB_TOKEN"))
        for n in sorted(names):
            self.assertIn("`%s`" % n, page, "keys.md does not name %s" % n)
        self.assertIn("LPC_PREFER", page)

    def test_keys_page_matches_lpc_keys_own(self):
        """keys.md documents the real `lpc keys own`: every action, flag, JSON field, provider and exit code."""
        sys.path.insert(0, ROOT)
        try:
            from lp.lpc import cmd_keys, out
            from lp.lpc import main as lpc_main
        finally:
            sys.path.pop(0)
        self.assertIn("keys", lpc_main.COMMANDS)
        page = _read("keys.md")
        self.assertNotIn("not merged yet", page)
        for sub, shape in cmd_keys.SPEC["subcommands"].items():
            self.assertIn("lpc keys %s" % sub, page)
            for field in re.findall(r"[a-z_]+", shape.split("JSON", 1)[1]):
                if field not in ("ok", "unreachable", "skipped"):
                    self.assertIn(field, page, "keys.md does not name the %s field %s" % (sub, field))
        for opt in cmd_keys.SPEC["options"]:
            self.assertIn(opt["flag"].split()[0], page)
        for name in cmd_keys.providers():
            self.assertIn("`%s`" % name, page, "keys.md does not list the provider %s" % name)
        for name in cmd_keys.SPEC["exits"]:
            if name not in ("ok", "error"):
                self.assertIn("%d (`%s`)" % (out.CODE[name], name), page)
        for gone in ("keys own test", "runway"):
            self.assertNotIn(gone, page)

    def test_keys_own_commands_behave_as_documented(self):
        """E2E: the real `lpc keys own` in a throwaway home with a file vault: add (stdin), replace needs --yes, ls, rm."""
        home, env = _env()
        env["LP_MASTER_BACKEND"] = "file"
        for k in ("FAL_KEY", "LOGICPACKS_API_KEY"):
            env.pop(k, None)
        fake = "tk-docs-" + "q7Zx" * 5

        def lpc(*argv, stdin=None):
            r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "keys"] + list(argv) + ["--json"], capture_output=True,
                               text=True, cwd=ROOT, env=env, timeout=120, input=stdin,
                               stdin=None if stdin is not None else subprocess.DEVNULL)
            self.assertNotIn(fake, r.stdout + r.stderr)
            return r.returncode, json.loads(r.stdout)

        try:
            rc, d = lpc("own", "providers")
            self.assertEqual(rc, 0)
            self.assertEqual(set(d["providers"][0]), {"name", "label", "kind", "vault_name"})
            rc, d = lpc("own", "add", "fal", "--no-check")                   # no terminal, no --stdin
            self.assertEqual((rc, d["error"]["code"]), (5, "needs_confirm"))
            rc, d = lpc("own", "add", "fal", "--stdin", "--no-check", stdin=fake)
            self.assertEqual(rc, 0, d)
            self.assertEqual({k: d[k] for k in ("added", "vault_name", "replaced", "check", "where")},
                             {"added": "fal", "vault_name": "FAL_KEY", "replaced": False, "check": "skipped",
                              "where": "this computer"})
            rc, d = lpc("own", "add", "fal", "--stdin", "--no-check", stdin=fake)
            self.assertEqual((rc, d["error"]["code"]), (5, "needs_confirm"))
            rc, d = lpc("own", "ls")
            self.assertEqual(rc, 0)
            self.assertEqual(set(d["keys"][0]), {"provider", "vault_name", "hint", "added", "serves", "checked"})
            rc, d = lpc("own", "rm", "fal")
            self.assertEqual((rc, d["error"]["code"]), (5, "needs_confirm"))
            rc, d = lpc("own", "rm", "fal", "--yes")
            self.assertEqual((rc, d["removed"], d["had"]), (0, "fal", True))
            rc, d = lpc("own", "rm", "fal", "--yes")
            self.assertEqual((rc, d["error"]["code"]), (6, "not_found"))
            rc, d = lpc("own", "add", "runway")
            self.assertEqual((rc, d["error"]["code"]), (2, "usage"))
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_lpc_prefer_values_match_account(self):
        text = meanings["LPC_PREFER"]
        self.assertNotIn("or `own`", text)
        self.assertIn("lpc gen --own", text)
        self.assertNotIn("LPC_PREFER=own", _read("keys.md"))

    def test_name_clash_page(self):
        page = _read("name-clash.md")
        for s in ("/usr/sbin/lpc", "type -a lpc", "which -a lpc", "command -v lpc", "lpc --version", "PATH", "sudo",
                  "secure_path", "On Linux, `sudo lpc", "On macOS the default sudo", "uv tool dir --bin", "# lpc (LogicPacks)"):
            self.assertIn(s, page)
        # the installer's PATH marker the page tells people to look for
        with open(os.path.join(ROOT, "install", "install.sh"), encoding="utf-8") as f:
            self.assertIn('MARK="# lpc (LogicPacks)"', f.read())
        # what our lpc --version prints starts with "lpc ", as the page's agent check expects
        rc, o, e = _run(["-m", "lp.lpc.main", "--version"])
        self.assertEqual(rc, 0, e)
        self.assertTrue(o.startswith("lpc "), o)

    @unittest.skipUnless(os.path.isfile("/usr/sbin/lpc") and os.access("/usr/sbin/lpc", os.X_OK), "no CUPS lpc here")
    def test_cups_lpc_says_what_the_page_quotes(self):
        r = subprocess.run(["/usr/sbin/lpc", "."], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        self.assertIn("is not implemented by the CUPS version of lpc", r.stdout + r.stderr)
        self.assertIn(". is not implemented by the CUPS version of lpc.", _read("name-clash.md"))


if __name__ == "__main__":
    unittest.main()
