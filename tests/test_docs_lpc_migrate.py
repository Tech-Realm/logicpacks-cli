"""docs/lpc/migrate.md (moving from hosted workspaces / lp to lpc), checked against the real tools of this tree.

  * the lp -> lpc table is exactly what docs/lpc/tools/gen_migrate.py makes from migrate_map.txt (no hand edits);
  * every lp command in the map is a top-level command (or alias) in lp/cmdindex.py, and its second word, when lp's parser
    has a fixed list there, is in that list;
  * every lpc command in the map is registered in lp/lpc/main.py COMMANDS (or is the hub), and end to end the real
    `python -m lp.lpc.main WORDS --help` exits 0 (a bogus subcommand exits 2, so the check can fail);
  * every `lpc ...` line in the page's code blocks runs `--help` the same way, and the page's must-have sections are there;
  * the keys and deploy claims match the code: end to end, a key stored the way `lp key add` stores it is listed by
    `lpc whoami` but not by `lpc keys own ls` (and `lpc keys own rm` says not_found), while a `lp keys own` key is in both;
    plain `lp deploy` is marked "not the same job" and `lp deploy --cloudflare` is the one `lpc deploy` replaces;
  * the page keeps the no-oversharing rule: no prices, hardware, infra names, funders or dates.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(ROOT, "docs", "lpc")
TOOLS = os.path.join(DOCS, "tools")
sys.path.insert(0, ROOT)
sys.path.insert(0, TOOLS)

import gen_migrate as G  # noqa: E402
from lp import cmdindex  # noqa: E402
from lp.lpc import main as M  # noqa: E402

PAGE = os.path.join(DOCS, "migrate.md")
FENCE = re.compile(r"^```(\w*)\s*$")


def page():
    with open(PAGE, encoding="utf-8") as f:
        return f.read()


def lp_parser_choices():
    """{top command: [fixed second words]} from lp's real parser (subparsers, or the first positional with choices)."""
    from lp.cli import build_parser
    p = build_parser()
    sp = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)][0]
    out = {}
    for name, sub in sp.choices.items():
        for a in sub._actions:
            if isinstance(a, argparse._SubParsersAction):
                out[name] = list(a.choices)
                break
            if not a.option_strings and a.choices:
                out[name] = list(a.choices)
                break
            if not a.option_strings:
                break
    return out


class Env:
    """A throwaway HOME / LP_HOME, offline, no keys: the real lpc with nothing of this computer's."""

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-migrate-")
        env = {k: v for k, v in os.environ.items()
               if not (k.startswith(("LPC_", "LP_", "LOGICPACKS_")) or k.endswith(("_API_KEY", "_TOKEN")))}
        env.update(HOME=self.tmp, USERPROFILE=self.tmp, LP_HOME=os.path.join(self.tmp, ".logicpacks"),
                   LPC_API_OFF="1", LPC_OFFLINE="1", PYTHONPATH=ROOT, NO_COLOR="1")
        self.env = env
        return self

    def run(self, argv):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + argv, cwd=self.tmp, env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def __exit__(self, *a):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestMap(unittest.TestCase):
    def setUp(self):
        self.rows = G.rows()

    def test_map_parses_and_is_not_trivial(self):
        self.assertGreaterEqual(len(self.rows), 15)
        lps = [r[0] for r in self.rows]
        self.assertEqual(len(lps), len(set(lps)), "an lp command is mapped twice")
        for need in ("lp workspace up", "lp login", "lp image PROMPT", "lp ledger ls", "lp key add NAME"):
            self.assertIn(need, lps)

    def test_words_stop_at_arguments(self):
        self.assertEqual(G.words("lpc gen image PROMPT"), ["gen", "image"])
        self.assertEqual(G.words("lpc ."), [])
        self.assertEqual(G.words("lpc gpu GPU"), ["gpu"])
        self.assertEqual(G.words("lp key add NAME"), ["key", "add"])

    def test_malformed_line_is_refused(self):
        tmp = tempfile.mkdtemp(prefix="lpc-migrate-map-")
        try:
            bad = os.path.join(tmp, "m.txt")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("lp login | lpc login\n")
            with self.assertRaises(ValueError):
                G.rows(bad)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_every_lp_command_is_in_cmdindex(self):
        names = set()
        for name, aliases, _h, _listed in cmdindex.TOP:
            names.add(name)
            names.update(aliases)
        choices = lp_parser_choices()
        for lp_cmd, _lpc, _n in self.rows:
            w = G.words(lp_cmd)
            self.assertTrue(w, "%r names no lp command" % lp_cmd)
            self.assertIn(w[0], names, "%r: `lp %s` is not in lp/cmdindex.py" % (lp_cmd, w[0]))
            if len(w) > 1 and w[0] in choices:
                self.assertIn(w[1], choices[w[0]], "%r: lp %s has no %r (it has %s)" % (lp_cmd, w[0], w[1], choices[w[0]]))

    def test_cmdindex_check_can_fail(self):
        names = {n for n, _a, _h, _l in cmdindex.TOP}
        self.assertNotIn("no-such-lp-command", names)
        self.assertNotIn("nope", lp_parser_choices().get("workspace", []))

    def test_every_lpc_command_is_registered(self):
        for _lp, lpc_cmd, _n in self.rows:
            w = G.words(lpc_cmd)
            if w:
                self.assertIn(w[0], M.COMMANDS, "%r: lpc %s is not in lp/lpc/main.py COMMANDS" % (lpc_cmd, w[0]))

    def test_every_lpc_command_answers_help(self):
        """End to end: the real lpc, offline in a throwaway home. exit 0 on --help = the command (and sub) exists."""
        seen = set()
        with Env() as e:
            rc, out = e.run(["spaces", "no-such-sub", "--help"])
            self.assertEqual(rc, 2, "a bogus subcommand must exit 2 or this check proves nothing: " + out[-300:])
            for _lp, lpc_cmd, _n in self.rows:
                w = tuple(G.words(lpc_cmd))
                if w in seen:
                    continue
                seen.add(w)
                rc, out = e.run(list(w) + ["--help"])
                self.assertEqual(rc, 0, "%r: `lpc %s --help` exits %d: %s" % (lpc_cmd, " ".join(w), rc, out[-400:]))


class TestPage(unittest.TestCase):
    def setUp(self):
        self.text = page()

    def test_table_is_generated_from_the_map(self):
        self.assertIn(G.render(), self.text, "migrate.md drifted: run python docs/lpc/tools/gen_migrate.py --write")
        self.assertEqual(G.main(["--check"]), 0)

    def test_every_row_is_on_the_page(self):
        for lp_cmd, lpc_cmd, _n in G.rows():
            self.assertIn("| `%s` | `%s` |" % (lp_cmd, lpc_cmd), self.text)

    def test_sections(self):
        for h in ("## What changes", "## lp to lpc, command by command", "## Your account, credits and keys carry over",
                  "## Your notes are spaces", "## Sharing from your machine", "## Coming soon"):
            self.assertRegex(self.text, r"(?m)^%s\s*$" % re.escape(h))
        self.assertIn("lpc spaces import-check", self.text)
        self.assertIn("laptop", self.text)

    def test_pack_files_named_are_the_ones_packinit_writes(self):
        from lp.lpc import packinit
        self.assertNotIn("LOGICPACKS.md", self.text)
        for f in ("PACK.md", "AGENTS.md", "CLAUDE.md"):
            self.assertIn(f, packinit.TOP)
            self.assertIn(f, self.text)

    def test_indexed(self):
        with open(os.path.join(DOCS, "README.md"), encoding="utf-8") as f:
            self.assertIn("(migrate.md)", f.read())

    def test_links_resolve(self):
        for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", self.text):
            if "://" not in target:
                self.assertTrue(os.path.exists(os.path.join(DOCS, target)), "migrate.md links to missing " + target)

    def test_code_block_lpc_lines_answer_help(self):
        lines, fence = [], None
        for line in self.text.splitlines():
            m = FENCE.match(line.strip())
            if m:
                fence = None if fence is not None else m.group(1)
                continue
            if fence is not None and line.strip().startswith("lpc "):
                lines.append(line.split("#", 1)[0].strip())
        self.assertGreaterEqual(len(lines), 8)
        seen = set()
        with Env() as e:
            for cmd in lines:
                w = tuple(G.words(cmd))
                if not w or w in seen:
                    continue
                seen.add(w)
                self.assertIn(w[0], M.COMMANDS, cmd)
                rc, out = e.run(list(w) + ["--help"])
                self.assertEqual(rc, 0, "%r: `lpc %s --help` exits %d: %s" % (cmd, " ".join(w), rc, out[-400:]))

    def test_import_check_really_is_read_only(self):
        """The page promises import-check writes nothing: run it on a small notes folder and compare before/after."""
        import json
        with Env() as e:
            notes = os.path.join(e.tmp, "my-notes")
            os.makedirs(os.path.join(notes, "work"))
            with open(os.path.join(notes, "work", "plan.md"), "w", encoding="utf-8") as f:
                f.write("---\ntitle: Plan\ncategory: Work\n---\n# Plan\n\nship it\n")

            def snap():
                out = {}
                for d, _dirs, files in os.walk(e.tmp):
                    for n in files:
                        p = os.path.join(d, n)
                        with open(p, "rb") as f:
                            out[p] = f.read()
                return out

            before = snap()
            rc, out = e.run(["spaces", "import-check", notes, "--no-api", "--json"])
            self.assertEqual(rc, 0, out[-400:])
            doc = json.loads(out[out.index("{"):out.rindex("}") + 1])
            self.assertTrue(doc.get("ok"), doc)
            self.assertEqual(snap(), before, "import-check wrote files")
            rc, _out = e.run(["spaces", "import-check", "--json"])
            self.assertEqual(rc, 2, "import-check with no DIR and no LPC_NOTES_DIR must be a usage error")

    def test_no_oversharing(self):
        banned = [r"\$\s?\d", r"(?i)\busd\b", r"(?i)\bcost", r"(?i)\bprice", r"(?i)\bV" r"PS\b",
                  r"(?i)\bRTX\s?\d", r"(?i)\bA100\b", r"(?i)\bH100\b",
                  r"(?i)\bfund", r"(?i)\binvestor", r"(?i)maintenance", r"(?i)home" r"lab", r"(?i)proxmox",
                  r"\b20[2-3]\d\b", r"(?i)\b(january|february|march|april|june|july|august|september|october|november|december)\b",
                  r"(?i)\bmigrat\w* (window|date)", r"(?i)\bbeta testers?\b \d"]
        banned += ["(?i)" + p.pattern for p in banned_words.patterns()]   # hosts, suppliers (private list)
        for pat in banned:
            self.assertIsNone(re.search(pat, self.text), "migrate.md overshares: /%s/" % pat)
        with open(G.MAP, encoding="utf-8") as f:
            m = f.read()
        for pat in banned:
            self.assertIsNone(re.search(pat, m), "migrate_map.txt overshares: /%s/" % pat)


class TestKeysAndDeployClaims(unittest.TestCase):
    """The review found the page said `lp key ls` = `lpc keys own ls`: false for `lp key add` keys. Pin the real behaviour."""

    def setUp(self):
        self.rows = {r[0]: r for r in G.rows()}
        self.text = page()

    def test_map_rows(self):
        self.assertEqual(self.rows["lp key ls"][1], "lpc whoami")
        self.assertIn("does not list it", self.rows["lp key add NAME"][2])
        self.assertTrue(self.rows["lp deploy"][2].startswith("not the same job"), self.rows["lp deploy"])
        self.assertEqual(self.rows["lp deploy --cloudflare"][1], "lpc deploy")
        self.assertTrue(self.rows["lp deploy --cloudflare"][2].startswith("the same job"))
        m = re.search(r"mean a different job in each tool:([^.]*)", self.text)
        self.assertTrue(m, "the 'different job' sentence is gone")
        for w in ("push", "share", "init", "deploy"):
            self.assertIn("`%s`" % w, m.group(1))
        for lp_cmd, _lpc, note in G.rows():
            if note.startswith("not the same job"):
                self.assertIn("`%s`" % lp_cmd.split()[1], m.group(1), lp_cmd)

    def test_page_does_not_overclaim(self):
        self.assertNotIn("nothing to copy", self.text)
        self.assertNotIn("the same vault `lpc keys own` reads", self.text)
        self.assertRegex(self.text, r"(?m)^## Apps you deployed with lp\s*$")
        self.assertIn("only show keys added through `lp keys own` or `lpc keys own add`", self.text)

    def test_lp_key_add_key_is_in_whoami_not_in_keys_own(self):
        import json
        with Env() as e:
            home = e.env["LP_HOME"]
            os.makedirs(home, exist_ok=True)
            meta = {
                # what lp/keycmds.py key_add writes (no own_key)
                "OPENAI_API_KEY": {"placeholder": "lp_sealed_00000000000000000000", "hint": "sk-...abcd", "provider": "openai",
                                   "hosts": ["api.openai.com"], "packs": [], "rate": None, "created": "2026-01-01T00:00:00Z"},
                # what lp keys own / lpc keys own add write (own_key: True)
                "ANTHROPIC_API_KEY": {"placeholder": "lp_sealed_11111111111111111111", "hint": "sk-...wxyz",
                                      "provider": "anthropic", "hosts": ["api.anthropic.com"], "packs": [], "rate": None,
                                      "created": "2026-01-01T00:00:00Z", "own_key": True},
            }
            with open(os.path.join(home, "keys.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f)

            def js(out):
                return json.loads(out[out.index("{"):out.rindex("}") + 1])

            rc, out = e.run(["keys", "own", "ls", "--json"])
            self.assertEqual(rc, 0, out[-400:])
            names = [k.get("vault_name") for k in js(out)["keys"]]
            self.assertEqual(names, ["ANTHROPIC_API_KEY"], out[-400:])
            rc, out = e.run(["whoami", "--json"])
            self.assertIn(rc, (0, 3), out[-400:])   # 3 = signed out; the key names are still there
            own = js(out).get("own_keys") or []
            self.assertIn("OPENAI_API_KEY", own, out[-400:])
            self.assertIn("ANTHROPIC_API_KEY", own, out[-400:])
            self.assertNotIn("sk-", json.dumps(own))
            rc, out = e.run(["keys", "own", "rm", "openai", "--yes", "--json"])
            self.assertEqual(rc, 6, "lpc keys own rm of an `lp key add` key should be not_found: " + out[-400:])


if __name__ == "__main__":
    unittest.main()
