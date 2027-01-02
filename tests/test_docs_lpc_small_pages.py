"""docs/lpc pages of the small account commands (whoami, credits, logout) and the agent's `lpc tool`, checked against
lpc's own spec (lp/lpc/spec.py + each cmd module's SPEC) and the real command.

  * every command the router registers (lp.lpc.main.COMMANDS) has its OWN page docs/lpc/<cmd>.md, linked from the index;
  * on whoami.md, credits.md, logout.md and tool.md: the Options table lists exactly the spec's options (built) plus
    --json (built, router), and every row marked planned is still rejected by the real lpc (exit 2);
  * the Exit codes table is exactly the spec's exits (by code and name), plus only the extras listed in EXTRA_EXITS,
    each of which the real command is shown to produce below;
  * every spec --json field is named in the JSON output section;
  * end to end: the real `python -m lp.lpc.main` offline (LPC_API_OFF=1) in a throwaway HOME, signed out and signed in
    (a dummy LOGICPACKS_API_KEY and a cached account file, never a real key): whoami 3 / 0 with a note, credits 3 / 4 with
    the last known numbers / --cached 0, logout 0, tool --list / conn_status / unknown tool 1 / bad argument 2 / a delete
    without the confirm 1; each page's JSON examples have the same keys as the real answer with the same exit code, and
    the text examples are what lpc really prints.
"""
import json
import os
import re
import shutil
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from lp.lpc import main as M  # noqa: E402
from lp.lpc import out as OUT  # noqa: E402
from lp.lpc import spec as SPEC  # noqa: E402
from test_docs_lpc_sync import DOCS, LINK, Lpc, exit_rows, read, section  # noqa: E402

PAGES = ("whoami", "credits", "logout", "tool")
EXTRA_EXITS = {"tool": {2}}     # tool's SPEC says [ok, error]; anything on its command line really exits 2 (usage)
ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|(.*)\|\s*([^|]*?)\s*\|\s*$")
STATE = {"handle": "lpqa_docs_example", "plan": "free", "credits": {"ai_usd": 4.5, "studio_usd": 2.0, "gpu_credits": 30},
         "checked": 1767300000, "source": "gateway", "keys": [{"name": "REPLICATE_API_TOKEN"}],
         "api_base": "https://api.logicpacks.io"}
DUMMY_KEY = "lp_docs_dummy_not_a_key"


def options_table(text):
    """[(flag cell, status)] from the '## Options' table."""
    rows = []
    for line in section(text, "## Options").splitlines():
        m = ROW.match(line.strip())
        if m and m.group(1) != "option":
            rows.append((m.group(1), m.group(3).strip()))
    return rows


def blocks(text, lang):
    out, cur, inside = [], [], None
    for line in text.splitlines():
        m = re.match(r"^```(\w*)\s*$", line.strip())
        if m:
            if inside is None:
                inside, cur = m.group(1), []
            else:
                if inside == lang:
                    out.append("\n".join(cur))
                inside = None
            continue
        if inside is not None:
            cur.append(line)
    return out


class OwnPages(unittest.TestCase):
    def test_every_registered_command_has_its_own_indexed_page(self):
        targets = set(LINK.findall(read("README.md")))
        for cmd in M.COMMANDS:
            with self.subTest(cmd=cmd):
                page = cmd + ".md"
                self.assertTrue(os.path.isfile(os.path.join(DOCS, page)), "lpc %s has no page docs/lpc/%s" % (cmd, page))
                self.assertIn(page, targets, "README.md does not link %s" % page)
                self.assertIn("lpc" if cmd == "hub" else "lpc %s" % cmd, read(page))

    def test_pages_have_the_sections(self):
        for cmd in PAGES:
            text = read(cmd + ".md")
            with self.subTest(cmd=cmd):
                self.assertTrue(text.startswith("# lpc %s" % cmd))
                for h in ("## Synopsis", "## Options", "## Examples", "### Mac and Linux", "### Windows (PowerShell)",
                          "## JSON output", "## Exit codes", "## Offline", "## Related"):
                    self.assertRegex(text, r"(?m)^%s\s*$" % re.escape(h), "%s.md: no %s" % (cmd, h))
                self.assertNotIn("\u2014", text)
                self.assertNotIn("\u2013", text)


class AgainstSpec(unittest.TestCase):
    def test_options_match_spec(self):
        for cmd in PAGES:
            s = SPEC.get(cmd)
            rows = options_table(read(cmd + ".md"))
            with self.subTest(cmd=cmd):
                built = {f.split()[0] for f, st in rows if not st.startswith("planned")}
                want = {o["flag"].split()[0].rstrip(",") for o in s.get("options", [])} | {"--json"}
                self.assertEqual(built, want, "%s.md built options vs spec" % cmd)
                self.assertIn(("--json", "built (router)"), rows)
                for f, st in rows:
                    self.assertIn(st, ("built", "built (router)", "planned"), "%s.md: %s status %r" % (cmd, f, st))

    def test_exit_codes_match_spec(self):
        for cmd in PAGES:
            s = SPEC.get(cmd)
            rows = exit_rows(read(cmd + ".md"))
            with self.subTest(cmd=cmd):
                want = {OUT.CODE[e] for e in s["exits"]} | EXTRA_EXITS.get(cmd, set())
                self.assertEqual({c for c, _ in rows}, want, "%s.md exit table vs spec %s" % (cmd, s["exits"]))
                for code, row in rows:
                    self.assertTrue(row.strip().startswith("`%s`" % OUT.NAME[code]), "%s.md row %d: %r" % (cmd, code, row))

    def test_json_fields_named(self):
        for cmd in PAGES:
            s = SPEC.get(cmd)
            js = section(read(cmd + ".md"), "## JSON output")
            for field in s["json"]:
                with self.subTest(cmd=cmd, field=field):
                    self.assertIn("`%s`" % field, js)

    def test_credits_exit_story(self):
        text = read("credits.md")
        for words in ("exits 4", "exit 3", "`--cached`", "exit 0"):
            self.assertIn(words, text)
        idx = read("README.md")
        self.assertIn("exit 3 signed out, 4 API down, `--cached` 0", idx)


class RealCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lpc = Lpc()
        cls.state = os.path.join(cls.lpc.env["LP_HOME"], "lpc-account.json")

    @classmethod
    def tearDownClass(cls):
        cls.lpc.close()

    def sign_in(self):
        os.makedirs(os.path.dirname(self.state), exist_ok=True)
        with open(self.state, "w") as f:
            json.dump(STATE, f)
        self.lpc.env["LOGICPACKS_API_KEY"] = DUMMY_KEY

    def sign_out(self):
        self.lpc.env.pop("LOGICPACKS_API_KEY", None)
        if os.path.isfile(self.state):
            os.remove(self.state)

    def tearDown(self):
        self.sign_out()

    def assertDocumented(self, cmd, rc, obj, so_far):
        self.assertEqual(obj["command"], cmd)
        self.assertEqual(obj["exit_code"], rc)
        self.assertIn(rc, {c for c, _ in exit_rows(read(cmd + ".md"))})
        self.assertNotIn(DUMMY_KEY, json.dumps(obj))
        so_far.setdefault(cmd, {})[rc] = set(obj)

    def examples_match(self, cmd, real):
        """Every JSON example on the page has the key set of the real answer with the same exit code."""
        seen = 0
        for b in blocks(read(cmd + ".md"), "json"):
            ex = json.loads(b)
            if ex.get("command") != cmd:
                continue                       # the request shape on tool.md
            seen += 1
            with self.subTest(cmd=cmd, exit=ex["exit_code"]):
                self.assertIn(ex["exit_code"], real[cmd], "%s.md shows an exit %d answer the test did not see" % (cmd, ex["exit_code"]))
                self.assertEqual(set(ex), real[cmd][ex["exit_code"]])
        self.assertGreater(seen, 0, cmd)

    def test_account_commands_signed_out_and_in(self):
        real = {}
        # signed out
        rc, obj = self.lpc.json("whoami")
        self.assertEqual((rc, obj["error"]["code"], obj["signed_in"]), (3, "not_signed_in", False))
        self.assertDocumented("whoami", rc, obj, real)
        rc, so, se = self.lpc.run("whoami")
        self.assertEqual(rc, 3)
        self.assertIn(so.strip().splitlines()[0], read("whoami.md"))
        for argv in (["credits"], ["credits", "--cached"]):
            rc, obj = self.lpc.json(*argv)
            self.assertEqual((rc, obj["error"]["code"]), (3, "not_signed_in"))
            self.assertDocumented("credits", rc, obj, real)
        rc, so, se = self.lpc.run("credits")
        self.assertIn(se.strip().splitlines()[0], read("credits.md"))
        rc, obj = self.lpc.json("logout")
        self.assertEqual((rc, obj["was_signed_in"]), (0, False))
        self.assertDocumented("logout", rc, obj, real)
        rc, so, se = self.lpc.run("logout")
        self.assertIn(so.strip(), read("logout.md"))
        # usage
        for cmd in ("whoami", "credits", "logout"):
            rc, obj = self.lpc.json(cmd, "--no-such-flag")
            self.assertEqual((rc, obj["error"]["code"]), (2, "usage"))
        # signed in, API down (LPC_API_OFF=1)
        self.sign_in()
        rc, obj = self.lpc.json("whoami")
        self.assertEqual((rc, obj["signed_in"], obj["api"]), (0, True, False))
        self.assertIn("not answering", obj["note"])
        self.assertEqual(obj["credits"], STATE["credits"])
        self.assertDocumented("whoami", rc, obj, real)
        rc, obj = self.lpc.json("whoami", "--cached")
        self.assertEqual(rc, 0)
        self.assertNotIn("note", obj)
        rc, obj = self.lpc.json("credits")
        self.assertEqual((rc, obj["error"]["code"]), (4, "api_unavailable"))
        self.assertEqual((obj["credits"], obj["checked"]), (STATE["credits"], STATE["checked"]))
        self.assertDocumented("credits", rc, obj, real)
        rc, so, se = self.lpc.run("credits")
        self.assertIn(se.strip().splitlines()[0].replace("lpqa_docs_example", "lpqa_example"), read("credits.md"))
        rc, obj = self.lpc.json("credits", "--cached")
        self.assertEqual((rc, obj["handle"], obj["credits"]), (0, STATE["handle"], STATE["credits"]))
        self.assertDocumented("credits", rc, obj, real)
        rc, so, se = self.lpc.run("credits", "--cached")
        self.assertEqual(rc, 0)
        self.assertIn(so.strip().replace("lpqa_docs_example", "lpqa_example"), read("credits.md"))
        rc, so, se = self.lpc.run("whoami")
        text = read("whoami.md")
        for line in so.strip().splitlines():
            if not line.startswith("Checked "):           # local time of the test machine
                self.assertIn(line.replace("lpqa_docs_example", "lpqa_example"), text)
        rc, obj = self.lpc.json("logout")
        self.assertEqual((rc, obj["handle"], obj["key_switched_off"]), (0, STATE["handle"], False))
        self.assertIn("LOGICPACKS_API_KEY", obj["note"])
        self.assertFalse(os.path.isfile(self.state), "logout left the cached account")
        self.sign_out()
        rc, obj = self.lpc.json("logout")
        self.assertDocumented("logout", rc, obj, real)
        for cmd in ("whoami", "credits", "logout"):
            self.examples_match(cmd, real)

    def test_planned_options_are_rejected(self):
        for cmd in PAGES:
            for flag, st in options_table(read(cmd + ".md")):
                if st == "planned":
                    with self.subTest(cmd=cmd, flag=flag):
                        rc, _so, _se = self.lpc.run(cmd, flag.split()[0])
                        self.assertEqual(rc, 2, "%s.md marks %s planned but lpc answers %d" % (cmd, flag, rc))

    def tool(self, req, *argv):
        env = dict(self.lpc.env)
        env["LPC_TOOL_REQ"] = json.dumps(req)
        import subprocess
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "tool"] + list(argv), cwd=self.lpc.work, env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        lines = [x for x in r.stdout.decode().splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, r.stdout)
        return r.returncode, json.loads(lines[0])

    def test_tool(self):
        text = read("tool.md")
        rc, so, _se = self.lpc.run("tool", "--list")
        self.assertEqual(rc, 0)
        self.assertIn(so.strip(), text)
        rc, obj = self.tool({"name": "conn_status"})
        self.assertEqual((rc, obj["ok"]), (0, True))
        self.assertIn(json.dumps(obj), text)
        rc, obj = self.tool({"name": "cf_zones_list"})
        self.assertEqual((rc, obj["ok"]), (1, False))
        self.assertIn(json.dumps(obj), text)
        rc, obj = self.tool({"name": "cf_dns_delete", "args": {"zone": "example.com"}})
        self.assertEqual(rc, 1)
        self.assertIn(json.dumps(obj), text)
        rc, obj = self.tool({"name": "cf_dns_delete", "args": {"zone": "example.com"}, "confirmed": False})
        self.assertIn("confirms", obj["error"])
        real = {}
        rc, obj = self.tool({"name": "conn_status"}, "--json")
        self.assertDocumented("tool", rc, obj, real)
        rc, obj = self.tool({"name": "nope"}, "--json")
        self.assertEqual((rc, obj["error"]["code"]), (1, "error"))
        self.assertDocumented("tool", rc, obj, real)
        self.examples_match("tool", real)
        rc, obj = self.lpc.json("tool", "--bogus")   # the extra exit 2 the page documents beyond tool's SPEC
        self.assertEqual((rc, obj["error"]["code"]), (2, "usage"))
        self.assertIn(2, EXTRA_EXITS["tool"])
        req = json.loads([b for b in blocks(text, "json") if '"confirmed"' in b][0])
        self.assertEqual(set(req), {"name", "args", "confirmed", "cwd"})
        with open(os.path.join(ROOT, "lp", "lpc", "conntools.py"), encoding="utf-8") as f:
            known = set(re.findall(r'"((?:cf|gh|conn)_[a-z_]+)"', f.read()))   # named only, never run: some deploy or push
        for name in re.findall(r"`((?:cf|gh|conn)_[a-z_]+)`", text):
            with self.subTest(tool=name):
                self.assertIn(name, known, "tool.md names %s, lpc tool does not know it" % name)


if __name__ == "__main__":
    unittest.main()
