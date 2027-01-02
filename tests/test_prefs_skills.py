"""Preferences (`logicpacks me`) and personal skills (`logicpacks skill`): learn, dedupe, confirm, share only what the user
picks, steer route choice, reach agents (pack use, MCP), draft skills from preferences/notes and install them into agents."""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import Registry, User  # noqa: E402

FAKE = "sk-" + "proj-" + "Q7w" * 16


def js(p):
    return json.loads(p.stdout)


class PrefsSkills(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-prefs-")
        cls.reg = Registry()
        cls.w = User("ada_test", cls.reg.url, cls.base)
        cls.h = User("ahmed_test", cls.reg.url, cls.base)
        cls.fake_home = os.path.join(cls.base, "home")
        for d in (".claude", ".codex"):
            os.makedirs(os.path.join(cls.fake_home, d))
        for u in (cls.w, cls.h):
            u.env["LP_NO_NOTICES"] = "1"
            u.lp("login", "--handle", u.name)
        cls.w.env["HOME"] = cls.fake_home

    @classmethod
    def tearDownClass(cls):
        for u in (cls.w, cls.h):
            u.stop()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def me(self, *a, agent=None):
        """The user at a terminal (agent=None) or an agent (no terminal)."""
        if agent:
            env = dict(self.w.env, LP_AGENT=agent)
            old, self.w.env = self.w.env, env
            try:
                return self.w.lp(*a, check=False)
            finally:
                self.w.env = old
        return self.w.lp_tty(*a, human=None)

    def test_prefs_and_skills_end_to_end(self):
        """One scenario, steps in order (each builds on what the one before learned). As five test_N methods sharing class
        state, pytest -n (xdist) ran them on different workers, each with its own setUpClass: test_4/test_5 red under -n6
        (a ledger entry that step 1 never wrote there), green alone."""
        steps = sorted(n for n in dir(self) if n.startswith("step_"))
        self.assertEqual(len(steps), 5, steps)
        for name in steps:
            try:
                getattr(self, name)()
            except unittest.SkipTest:
                raise                   # a step that skips skips the scenario; it is not a failure
            except Exception as e:
                raise AssertionError("step %s failed: %s" % (name, e)) from e

    def step_1_learn_dedupe_confirm(self):
        w = self.w
        self.assertIn("No preferences yet", w.lp("me").stdout)
        self.me("me", "learn", "Prefer free and self-hosted tools first; ask me before any paid API", "--section", "budget")
        self.me("me", "learn", "Explain like to a senior engineer, skip basics", "--section", "level")
        r = js(self.me("me", "learn", "No em-dashes in anything you write for me", "--why", "corrected a draft", "--json", agent="codex"))
        self.assertEqual((r["section"], r["status"]), ("donts", "proposed"))
        m = js(self.me("me", "learn", "never use em-dashes in what you write for me", "--json", agent="claude-code"))
        self.assertEqual(m["merged"], r["added"])
        self.assertEqual(m["entry"]["seen"], 2)
        o = js(self.me("me", "learn", "Use em-dashes for asides", "--section", "style", "--json", agent="codex"))
        self.assertIn("added", o, "opposites are never merged")
        # an agent cannot confirm or delete; the user can
        p = self.me("me", "confirm", r["added"], agent="codex")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("only the user", p.stderr)
        self.me("me", "confirm", r["added"])
        self.me("me", "rm", o["added"])
        out = w.lp("me").stdout
        self.assertLess(out.index("Don'ts"), out.index("Budget"), "most important sections first")
        self.assertIn("No em-dashes", out)
        self.assertNotIn("write for me (proposed)", out)
        self.assertNotIn("Use em-dashes for asides", out)
        # secrets are refused
        p = self.me("me", "learn", "my key is " + FAKE, agent="codex")
        self.assertNotEqual(p.returncode, 0)
        md = open(os.path.join(w.home, "ledgers", "ada_test", "main", "me.md")).read()
        self.assertIn("category: Preferences", md)
        self.assertNotIn(FAKE, md)

    def step_2_cap_and_suggestion(self):
        last = None
        for i, t in enumerate(["Reply in the language the client wrote in", "Sign emails with just my first name",
                               "Put the action item in the first line"]):
            last = js(self.me("me", "learn", t, "--section", "style", "--json", agent="codex"))
        self.assertIn("skill draft --section style", last["suggest"])
        self.assertIn("suggested skill", self.w.lp("me").stdout)

    def step_3_reaches_agents_and_routes(self):
        w = self.w
        d = os.path.join(self.base, "src", "img-gen")
        os.makedirs(d)
        open(os.path.join(d, "README.md"), "w").write("# Image gen\n\nMake an image from a prompt.\n")
        open(os.path.join(d, "gen.py"), "w").write("print('ok')\n")
        w.lp("push", d)
        pk = os.path.join(w.home, "spaces", "ada-test-packs", "img-gen", "pack.yaml")
        y = open(pk).read()
        y += "routes:\n  - id: paid-api\n    cost: paid\n    needs: {env: []}\n  - id: local\n    cost: free\n    needs: {env: []}\n"
        open(pk, "w").write(y)
        u = js(w.lp("pack", "use", "ada-test-packs/img-gen", "--json"))
        self.assertEqual(u["route"], "local", "free-first preference beats the listed order")
        self.assertIn("No em-dashes", u["user_preferences"])
        self.assertIn("Follow your user's preferences", w.lp("pack", "use", "ada-test-packs/img-gen").stdout)
        r = w.lp("run", "--pack", "ada-test-packs/img-gen", "--", "sh", "-c", "cat \"$LP_USER_PREFS\"; echo LEVEL=$LP_USER_TECH_LEVEL")
        self.assertIn("No em-dashes", r.stdout)
        self.assertIn("LEVEL=Explain like to a senior engineer", r.stdout)
        # only a paid route is ready: the "ask before paid" rule stops it unless the user picks it
        open(pk, "w").write(y.replace("  - id: local\n    cost: free\n    needs: {env: []}\n", ""))
        u = js(w.lp("pack", "use", "ada-test-packs/img-gen", "--json"))
        self.assertIsNone(u["route"])
        self.assertIn("your OK first", u["route_summary"])
        # MCP: preferences in the initialize instructions, and the tools
        from helpers import ROOT
        import subprocess
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_preferences", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "learn_preference",
                                                                               "arguments": {"text": "Always show the exact command you ran", "section": "work"}}}]
        p = subprocess.run([sys.executable, "-m", "lp", "mcp"], input="\n".join(json.dumps(m) for m in msgs) + "\n", env=w.env,
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        res = {m["id"]: m for m in map(json.loads, p.stdout.strip().splitlines())}
        self.assertIn("No em-dashes", res[1]["result"]["instructions"])
        self.assertIn("No em-dashes", res[2]["result"]["structuredContent"]["compact"])
        self.assertEqual(res[3]["result"]["structuredContent"]["status"], "proposed")

    def step_4_share_only_picked_entries(self):
        w, h = self.w, self.h
        w.lp("ledger", "new", "team")
        w.lp("ledger", "share", "team", "--to", "@ahmed_test")
        h.lp("ledger", "accept", js(h.lp("ledger", "invites", "--json"))["incoming"][0]["id"])
        self.assertIn("has not shared", h.lp("me", "--of", "@ada_test").stdout, "default: nothing shared")
        es = js(w.lp("me", "ls", "--json"))
        dash = [e for e in es if "em-dashes" in e["text"]][0]
        p = self.me("me", "share", dash["id"], "--ledger", "team", agent="codex")
        self.assertIn("only the user decides", p.stderr)
        self.me("me", "share", dash["id"], "--ledger", "team")
        h.lp("ledger", "sync", "@ada_test/team")
        got = h.lp("me", "--of", "@ada_test").stdout
        self.assertIn("No em-dashes", got)
        self.assertNotIn("senior engineer", got, "only the picked entry is shared")
        self.me("me", "unshare", dash["id"], "--ledger", "team")
        h.lp("ledger", "sync", "@ada_test/team")
        self.assertIn("has not shared", h.lp("me", "--of", "@ada_test").stdout)

    def step_5_skills(self):
        w = self.w
        main = os.path.join(w.home, "ledgers", "ada_test", "main")
        open(os.path.join(main, "how-i-deploy.md"), "w").write(
            "---\ncategory: How-To\n---\n# How to deploy the api\n\n1. pull\n2. restart\n\n```bash\nset -e\ngit pull\nsystemctl restart api\n```\n")
        r = self.me("skill", "draft", "--section", "style", "--note", "how-i-deploy", "--json", agent="codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        sk = js(r)
        self.assertEqual((sk["name"], sk["status"]), ("write-as-ada-test", "proposed"))
        self.assertNotIn("suggested skill", w.lp("me").stdout, "drafting clears the suggestion")
        # nothing of theirs is installed until the user confirms (only the built-in logicpacks skill)
        self.assertEqual({o["skill"] for o in js(w.lp("skill", "sync", "--json"))}, {"logicpacks"})
        self.assertNotEqual(self.me("skill", "confirm", "write-as-ada-test", agent="codex").returncode, 0)
        self.me("skill", "confirm", "write-as-ada-test")
        # an unmanaged skill folder with the same kind of name is never touched
        mine = os.path.join(self.fake_home, ".claude", "skills", "my-own")
        os.makedirs(mine)
        open(os.path.join(mine, "SKILL.md"), "w").write("---\nname: my-own\ndescription: mine\n---\n")
        out = js(w.lp("skill", "sync", "--json"))
        self.assertEqual(sorted({o["agent"] for o in out if o["result"] == "installed"}), ["agents", "claude", "codex"])
        self.assertIn("logicpacks me", open(os.path.join(self.fake_home, ".claude", "skills", "logicpacks", "SKILL.md")).read())
        f = os.path.join(self.fake_home, ".claude", "skills", "write-as-ada-test", "SKILL.md")
        text = open(f).read()
        self.assertIn("No em-dashes", text)
        self.assertTrue(text.startswith("---\nname: write-as-ada-test\ndescription: \""))
        self.assertTrue(os.path.isfile(os.path.join(self.fake_home, ".codex", "skills", "write-as-ada-test", "scripts",
                                                    "how-to-deploy-the-api-1.sh")))
        # an agent proposes one; it stays out of the agents until confirmed
        p = self.me("skill", "propose", "review-prs", "--description", "Use when reviewing a pull request for ada_test",
                    "--body", "# Review PRs\n\n- Run the tests first\n- Comment on behaviour, not style", agent="codex")
        self.assertEqual(p.returncode, 0, p.stderr)
        w.lp("skill", "sync")
        self.assertFalse(os.path.exists(os.path.join(self.fake_home, ".claude", "skills", "review-prs")))
        # delete: gone from every agent folder, unmanaged folder untouched
        self.me("skill", "rm", "write-as-ada-test")
        self.assertFalse(os.path.exists(os.path.dirname(f)))
        self.assertTrue(os.path.isfile(os.path.join(mine, "SKILL.md")))
        # promote a skill with scripts into a pack folder
        self.me("skill", "draft", "deploy-api", "--note", "how-i-deploy")
        self.me("skill", "confirm", "deploy-api")
        d = w.lp("skill", "promote", "deploy-api", "--to", self.base).stdout
        self.assertIn("logicpacks push", d)
        self.assertTrue(os.path.isfile(os.path.join(self.base, "deploy-api", "README.md")))
        # the built-in skill can be removed and stays removed
        w.lp("skill", "rm", "logicpacks")
        self.assertFalse(os.path.exists(os.path.join(self.fake_home, ".claude", "skills", "logicpacks")))
        w.lp("skill", "sync")
        self.assertFalse(os.path.exists(os.path.join(self.fake_home, ".claude", "skills", "logicpacks")))
        # skills are not notes
        self.assertNotIn("skills/", w.lp("note", "ls", "--limit", "500").stdout)


if __name__ == "__main__":
    unittest.main()
