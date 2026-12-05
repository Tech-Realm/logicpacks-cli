"""Repo packs: rules.yaml, `logicpacks repo check` (rules from BASE), guard hooks, stale Super Skill refs, init/undo."""
import io
import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import rules  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import repo_fixture as fx  # noqa: E402

CANARY = "sk_" + "live_" + "LPCANARY" + "9f8e7d6c5b4a3210zz"


class Globs(unittest.TestCase):
    def test_globs(self):
        self.assertTrue(rules.match("src/payments/stripe.ts", ["src/payments/**"]))
        self.assertTrue(rules.match("src/payments/a/b.ts", "src/payments/"))
        self.assertTrue(rules.match("migrations/001.sql", "migrations"))
        self.assertFalse(rules.match("src/paymentsx/a.ts", "src/payments/**"))
        self.assertTrue(rules.match("a/b/schema.prisma", "**/schema.prisma"))
        self.assertTrue(rules.match("schema.prisma", "**/schema.prisma"))
        self.assertFalse(rules.match("src/a.ts", "*.ts"))
        self.assertTrue(rules.match("a.ts", "*.ts"))

    def test_parse_errors(self):
        for bad in ("protected: [{paths: [x], level: sometimes}]", "forbidden: [{pattern: anything}]", "limits: {max_lines: -1}",
                    "forbidden: [{regex: \"(\"}]"):
            with self.assertRaises(rules.RulesError):
                rules.parse(bad)
        r = rules.parse("")
        self.assertEqual(r["protected"], [])
        p = rules.protection_for(".logicpacks/rules.yaml", r)
        self.assertEqual(p["level"], "maintainer-review")   # protected by default


class RepoCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = fx.tmpdir()
        cls.env = fx.env_for(os.path.join(cls.base, "home"))
        cls.repo = fx.init_pack(fx.make_repo(cls.base), cls.env)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def branch(self, name, edits, commit=True):
        fx.git(self.repo, "checkout", "-q", "-B", name, "main")
        for rel, txt in edits.items():
            p = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if txt is None:
                os.remove(p)
            else:
                with open(p, "a" if rel.endswith(".ts") and os.path.exists(p) else "w") as f:
                    f.write(txt)
        if commit:
            fx.git(self.repo, "add", "-A")
            fx.git(self.repo, "commit", "-qm", name)

    def tearDown(self):
        fx.git(self.repo, "reset", "-q", "--hard")
        fx.git(self.repo, "clean", "-qfd", "-e", ".logicpacks/.state")
        fx.git(self.repo, "checkout", "-q", "main")

    def check(self, *args, rc=None):
        p = fx.lp(["repo", "check", "--format", "json"] + list(args), self.env, self.repo, check=False)
        if rc is not None:
            self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return json.loads(p.stdout), p

    def test_payments_no_touch_fails_migrations_need_approval(self):
        self.branch("t5", {"src/payments/stripe.ts": "\n// tweak\n", "migrations/002_orders.sql": "alter table staff add column x int;\n"})
        res, _ = self.check("--base", "main", "--head", "t5", rc=1)
        self.assertEqual(res["verdict"], "fail")
        lv = {f["path"]: f["level"] for f in res["findings"] if f["id"].startswith("protected")}
        self.assertEqual(lv["src/payments/stripe.ts"], "failure")
        self.assertEqual(lv["migrations/002_orders.sql"], "needs-approval")
        why = [f["why"] for f in res["findings"] if f["path"] == "src/payments/stripe.ts"][0]
        self.assertIn("moves money", why)
        res2, _ = self.check("--base", "main", "--head", "t5", "--approved", rc=1)
        self.assertEqual({f["path"]: f["level"] for f in res2["findings"] if f["id"].startswith("protected")}["migrations/002_orders.sql"], "info")

    def test_only_migrations_needs_approval_then_passes_with_label(self):
        self.branch("t5b", {"migrations/002_orders.sql": "select 1;\n"})
        res, _ = self.check("--base", "main", "--head", "t5b", rc=1)
        self.assertEqual(res["verdict"], "needs-approval")
        res, _ = self.check("--base", "main", "--head", "t5b", "--approved", rc=0)
        self.assertEqual(res["verdict"], "pass")

    def test_pr_cannot_weaken_its_own_rules(self):
        rp = os.path.join(self.repo, ".logicpacks", "rules.yaml")
        fx.git(self.repo, "checkout", "-q", "-B", "t6", "main")
        txt = open(rp).read().replace("level: no-touch", "level: maintainer-review")
        open(rp, "w").write(txt)
        with open(os.path.join(self.repo, "src", "payments", "stripe.ts"), "a") as f:
            f.write("\n// unprotected now?\n")
        fx.git(self.repo, "add", "-A")
        fx.git(self.repo, "commit", "-qm", "unprotect payments")
        res, _ = self.check("--base", "main", "--head", "t6", rc=1)
        self.assertIn("main:.logicpacks/rules.yaml", res["rules_from"])
        lv = {f["path"]: f["level"] for f in res["findings"] if f["id"].startswith("protected")}
        self.assertEqual(lv["src/payments/stripe.ts"], "failure")
        self.assertEqual(lv[".logicpacks/rules.yaml"], "needs-approval")

    def test_clean_change_passes(self):
        self.branch("clean", {"src/app/orders/note.md": "Orders screen notes\n"})
        res, _ = self.check("--base", "main", "--head", "clean", rc=0)
        self.assertEqual(res["verdict"], "pass")
        p = fx.lp(["repo", "check", "--base", "main", "--head", "clean", "--format", "markdown"], self.env, self.repo)
        self.assertIn("PASS", p.stdout)

    def test_secret_canary_is_masked(self):
        self.branch("t8", {"src/lib/config.ts": 'export const KEY = "%s";\n' % CANARY})
        res, p = self.check("--base", "main", "--head", "t8", rc=1)
        sec = [f for f in res["findings"] if f["id"] == "secret"]
        self.assertTrue(sec)
        for fmt in ("json", "markdown", "github", "text"):
            out = fx.lp(["repo", "check", "--base", "main", "--head", "t8", "--format", fmt], self.env, self.repo, check=False)
            self.assertNotIn(CANARY, out.stdout + out.stderr)
            self.assertNotIn(CANARY[8:], out.stdout + out.stderr)

    def test_forbidden_dependency_lockfile_and_limits(self):
        pj = json.load(open(os.path.join(self.repo, "package.json")))
        pj["dependencies"]["left-pad"] = "1.3.0"
        self.branch("dep", {"package.json": json.dumps(pj, indent=2) + "\n", "package-lock.json": "{}\n"})
        res, _ = self.check("--base", "main", "--head", "dep", rc=1)
        msgs = [f["message"] for f in res["findings"] if f["id"] == "forbidden"]
        self.assertTrue(any("left-pad" in m for m in msgs), msgs)
        self.assertTrue(any("lockfile" in m for m in msgs), msgs)
        self.assertEqual(res["verdict"], "needs-approval")
        r = rules.parse("limits: {max_files_changed: 1}")
        ch = rules.collect(self.repo, "main", "dep")
        f = rules.evaluate(ch, r, scan_secrets=False)
        self.assertTrue(any(x["rule"] == "max_files_changed" and x["level"] == "failure" for x in f))

    def test_regex_forbidden(self):
        r = rules.parse('forbidden: [{name: no-console, regex: "console\\\\.log\\\\(", files: ["src/**"], why: "use the logger"}]')
        self.branch("rx", {"src/lib/x.ts": "export const a = 1;\nconsole.log(a);\n"})
        f = rules.evaluate(rules.collect(self.repo, "main", "rx"), r, scan_secrets=False)
        hit = [x for x in f if x["rule"] == "no-console"]
        self.assertEqual(hit[0]["line"], 2)

    def test_worktree_and_staged_modes(self):
        with open(os.path.join(self.repo, "src", "payments", "stripe.ts"), "a") as f:
            f.write("\n// local edit\n")
        res, _ = self.check(rc=1)
        self.assertEqual(res["verdict"], "fail")
        res, _ = self.check("--staged", rc=0)     # nothing staged yet
        fx.git(self.repo, "add", "-A")
        res, _ = self.check("--staged", rc=1)
        self.assertEqual(res["verdict"], "fail")

    def test_guard_pre_commit_blocks_with_why(self):
        fx.lp(["guard", "install"], self.env, self.repo)
        try:
            with open(os.path.join(self.repo, "src", "payments", "stripe.ts"), "a") as f:
                f.write("\n// blocked\n")
            fx.git(self.repo, "add", "-A")
            p = subprocess.run(["git", "-C", self.repo, "commit", "-m", "touch payments"], capture_output=True, text=True, env=self.env)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("moves money", p.stderr + p.stdout)
            self.assertIn("src/payments/stripe.ts", p.stderr + p.stdout)
            fx.git(self.repo, "reset", "-q", "--hard")
            with open(os.path.join(self.repo, "src", "lib", "ok.ts"), "w") as f:
                f.write("export const ok = true;\n")
            fx.git(self.repo, "add", "-A")
            p = subprocess.run(["git", "-C", self.repo, "commit", "-qm", "fine"], capture_output=True, text=True, env=self.env)
            self.assertEqual(p.returncode, 0, p.stderr)
            fx.git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        finally:
            fx.lp(["guard", "uninstall"], self.env, self.repo)

    def test_claude_pretool_hook(self):
        from lp import guard
        cases = {"src/payments/stripe.ts": "deny", "migrations/9.sql": "ask", "src/lib/orders.ts": None}
        for rel, want in cases.items():
            out = io.StringIO()
            guard.pretool(io.StringIO(json.dumps({"tool_name": "Edit", "cwd": self.repo,
                                                  "tool_input": {"file_path": os.path.join(self.repo, rel)}})), out)
            got = json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] if out.getvalue() else None
            self.assertEqual(got, want, rel)
        fx.lp(["guard", "install", "--claude"], self.env, self.repo)
        cfg = json.load(open(os.path.join(self.repo, ".claude", "settings.json")))
        self.assertIn("logicpacks guard pretool", json.dumps(cfg))
        fx.lp(["guard", "uninstall", "--claude"], self.env, self.repo)

    def test_stale_skill_ref(self):
        fx.git(self.repo, "checkout", "-q", "-B", "t13", "main")
        p = os.path.join(self.repo, "src", "lib", "orders.ts")
        txt = open(p).read().replace("limit: 50", "limit: 20")
        open(p, "w").write(txt)
        out = fx.lp(["repo", "refresh"], self.env, self.repo, check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("STALE", out.stdout)
        self.assertIn("fetch-orders", out.stdout)
        fx.git(self.repo, "commit", "-qam", "change fetchOrders")
        res, _ = self.check("--base", "main", "--head", "t13")
        st = [f for f in res["findings"] if f["id"] == "stale-ref"]
        self.assertTrue(st and "fetch-orders" in st[0]["message"], res)
        # moving code without changing it is not stale
        fx.git(self.repo, "checkout", "-q", "-B", "move", "main")
        old = open(p).read()
        with open(p, "w") as f:
            f.write("// header\n// more\n" + old)
        self.assertFalse([r for r in __import__("lp.repo", fromlist=["x"]).check_refs(self.repo) if r["stale"]])


class InitUndo(unittest.TestCase):
    def test_workflow_templates_match_the_action_repo(self):
        from lp.repo_templates import WORKFLOWS
        for rel, body in WORKFLOWS.items():
            src = os.path.join(fx.ROOT, "integrations", "github-action", "workflows", os.path.basename(rel))
            self.assertEqual(open(src).read(), body, rel)
            self.assertNotIn("pull_request_target", body)


    def test_init_writes_and_undo_restores_byte_for_byte(self):
        base = fx.tmpdir()
        try:
            env = fx.env_for(os.path.join(base, "home"))
            repo = fx.make_repo(base)
            open(os.path.join(repo, "AGENTS.md"), "w").write("# Agents\n\nUse pnpm.\n")
            open(os.path.join(repo, ".gitignore"), "w").write("node_modules\n.env.local")   # no trailing newline on purpose
            open(os.path.join(repo, "CLAUDE.md"), "w").write("Be brief.\n")
            fx.git(repo, "add", "-A")
            fx.git(repo, "commit", "-qm", "docs")
            before = fx.tree_bytes(repo)
            excl_before = open(os.path.join(repo, ".git", "info", "exclude"), "rb").read() if os.path.exists(os.path.join(repo, ".git", "info", "exclude")) else None
            fx.lp(["init", "--repo", "--action", "--mcp"], env, repo)
            for rel in (".logicpacks/pack.yaml", ".logicpacks/rules.yaml", ".logicpacks/demo/stripe.json", ".github/workflows/logicpacks.yml",
                        ".github/workflows/logicpacks-comment.yml", ".mcp.json", ".cursor/mcp.json", "PACK.md"):
                self.assertTrue(os.path.isfile(os.path.join(repo, rel)), rel)
            agents = open(os.path.join(repo, "AGENTS.md")).read()
            self.assertTrue(agents.startswith("# Agents\n\nUse pnpm.\n"))
            self.assertIn("<!-- logicpacks:start -->", agents)
            self.assertIn("src/payments/**", agents)
            self.assertIn(".logicpacks/private/", open(os.path.join(repo, ".gitignore")).read())
            self.assertIn("@AGENTS.md", open(os.path.join(repo, "CLAUDE.md")).read())
            st = fx.git(repo, "status", "--porcelain")
            self.assertNotIn(".lp-backup", st)
            fx.lp(["init", "--repo", "--undo"], env, repo)
            self.assertEqual(fx.tree_bytes(repo), before)
            excl_after = open(os.path.join(repo, ".git", "info", "exclude"), "rb").read() if os.path.exists(os.path.join(repo, ".git", "info", "exclude")) else None
            self.assertEqual(excl_before, excl_after)
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_conformance_files_passes_on_init_output(self):
        pp = os.environ.get("PACK_PROTOCOL_DIR") or os.path.join(fx.ROOT, "..", "pack-protocol-repo")
        if not os.path.isfile(os.path.join(pp, "conformance", "run.py")):
            self.skipTest("pack-protocol checkout not found (set PACK_PROTOCOL_DIR)")
        base = fx.tmpdir()
        try:
            env = fx.env_for(os.path.join(base, "home"))
            repo = fx.init_pack(fx.make_repo(base), env)
            p = subprocess.run([sys.executable, os.path.join(pp, "conformance", "run.py"), "files", os.path.join(repo, ".logicpacks")],
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("repo pack", p.stdout)
        finally:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
