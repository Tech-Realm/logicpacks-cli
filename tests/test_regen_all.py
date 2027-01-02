"""scripts/lpc_regen_all.py: one script regenerates every derived lpc file; --check proves none is stale.

Every test runs the real script as a subprocess (the way CI and the release lead run it) against a temp copy of this
checkout's generator inputs, so the worktree is never written. Offline: no generator touches the network."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "lpc_regen_all.py")

if not os.path.isfile(SCRIPT):  # a tree exported without the script: skip, never a collection error
    raise unittest.SkipTest("scripts/lpc_regen_all.py is not in this tree")
_spec = importlib.util.spec_from_file_location("_lpc_regen_all", SCRIPT)
regen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(regen)

# --check on a clean tree: about 3 s here; shared Windows runners are several times slower (py3.9 there is the slowest)
def _machine_budget():
    """10 s (30 on Windows), or 45x a fixed pure-Python loop on this machine when that is more: a full regen costs ~27 of
    those loops, so a slow runner (the hosted Intel Macs took 15-17 CPU s) gets room and a 2x regression still fails."""
    import time as _t
    def loop():
        t, s = _t.process_time(), 0
        for i in range(3000000):
            s += i * i % 7
        return _t.process_time() - t
    return max(30.0 if os.name == "nt" else 10.0, 45 * min(loop() for _ in range(3)))


LIMIT = _machine_budget()
HAVE_QUICK_ACTION = os.path.isfile(os.path.join(ROOT, "install", "distros", "integrations", "macos", "build_workflow.py"))
HAVE_NOTEBOOKS = os.path.isfile(os.path.join(ROOT, "scripts", "sdk_notebooks.py"))

HAVE_DISTROS = os.path.isfile(os.path.join(ROOT, "install", "distros", "completions", "gen.py")) and \
    os.path.isfile(os.path.join(ROOT, "install", "distros", "aur", "update_aur.py"))


def run(*args, root=None):
    argv = [sys.executable, SCRIPT] + list(args)
    if root:
        argv += ["--root", root]
    env = dict(os.environ)
    env.pop("LPC_JSON", None)
    t = time.time()
    if not hasattr(os, "wait4"):         # Windows: wall time (LIMIT is larger there)
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, env=env, timeout=120)
        wall = time.time() - t
        assert wall < 6 * LIMIT, "regen took %.1f s wall" % wall
        return p, wall
    # the budget is the work regen does, not how busy the machine is: CPU seconds of this one run and the generators it
    # waits for, read from its own wait4() rusage. RUSAGE_CHILDREN of the test process also counted any other child a
    # leftover thread reaped meanwhile, and a full suite on a busy box pushed a 3 s run past 10 s.
    p, cpu = _run_cpu(argv, env, 120)
    wall = time.time() - t
    assert wall < 6 * LIMIT, "regen took %.1f s wall" % wall
    return p, cpu


def _run_cpu(argv, env, timeout):
    """subprocess.run, reaped with os.wait4 so the CPU seconds are exactly this child's (and its waited children's)."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, env=env)
    got = {}
    readers = [threading.Thread(target=lambda k, f: got.__setitem__(k, f.read()), args=(k, f), daemon=True)
               for k, f in (("out", proc.stdout), ("err", proc.stderr))]
    for r in readers:
        r.start()
    deadline = time.time() + timeout
    for r in readers:
        r.join(max(0.0, deadline - time.time()))
    if any(r.is_alive() for r in readers):
        proc.kill()
    _pid, status, ru = os.wait4(proc.pid, 0)
    for r in readers:
        r.join(5)
    proc.returncode = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
    proc.stdout.close()
    proc.stderr.close()
    return subprocess.CompletedProcess(argv, proc.returncode, got.get("out", ""), got.get("err", "")), \
        ru.ru_utime + ru.ru_stime


class _Tree(unittest.TestCase):
    """A temp copy of the generator inputs (the same paths --check copies), written clean once with --write."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="test-regen-all-")
        cls.root = os.path.join(cls.tmp, "repo")
        os.makedirs(cls.root)
        regen._copy_tree(ROOT, cls.root)
        os.makedirs(os.path.join(cls.root, "scripts"), exist_ok=True)
        shutil.copy2(SCRIPT, os.path.join(cls.root, "scripts", "lpc_regen_all.py"))
        p, _ = run("--write", root=cls.root)
        assert p.returncode == 0, p.stdout + p.stderr

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def path(self, rel):
        return os.path.join(self.root, rel)

    def read(self, rel):
        with open(self.path(rel), encoding="utf-8") as f:
            return f.read()

    def write(self, rel, text):
        with open(self.path(rel), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def check_json(self):
        p, secs = run("--check", "--json", root=self.root)
        self.assertIn(p.returncode, (0, 1), p.stdout + p.stderr)
        return p.returncode, json.loads(p.stdout), secs

    def assert_stale_then_fixed(self, rel, mutate):
        before = self.read(rel)
        self.write(rel, mutate(before))
        try:
            code, out, _ = self.check_json()
            self.assertEqual(code, 1)
            self.assertFalse(out["ok"])
            self.assertEqual(out["exit_code"], 1)
            paths = [e["path"] for e in out["stale"]]
            self.assertIn(rel, paths)
            e = [x for x in out["stale"] if x["path"] == rel][0]
            self.assertEqual(e["kind"], "changed")
            self.assertTrue(e["diff"], "a stale file comes with a diff summary")
            # the human output names the file and says how to fix it
            p, _ = run("--check", root=self.root)
            self.assertEqual(p.returncode, 1)
            self.assertIn("STALE", p.stdout)
            self.assertIn(rel, p.stdout)
            self.assertIn("python3 scripts/lpc_regen_all.py", p.stdout)
            # --check changed nothing in the tree
            self.assertEqual(self.read(rel), mutate(before))
            # one --write makes it current again
            p, _ = run("--write", root=self.root)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.read(rel), before)
            code, out, _ = self.check_json()
            self.assertEqual((code, out["stale"]), (0, []))
        finally:
            self.write(rel, before)


class CleanTree(_Tree):
    def test_clean_tree_passes(self):
        code, out, secs = self.check_json()
        self.assertEqual(code, 0, out["stale"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "check")
        self.assertEqual([s["step"] for s in out["steps"]], [n for n, _f in regen.STEPS])
        self.assertLess(secs, LIMIT)

    def test_write_is_idempotent(self):
        snap = {rel: regen._read_bytes(p) for rel, p in regen._files(self.root).items()}
        p, _ = run("--write", root=self.root)
        self.assertEqual(p.returncode, 0, p.stderr)
        again = {rel: regen._read_bytes(p) for rel, p in regen._files(self.root).items()}
        self.assertEqual(snap, again)

    def test_list_steps(self):
        p, _ = run("--list", "--json")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stdout)["steps"],
                         ["agent-help", "cmdindex", "conv", "sdk-notebooks", "man-completions", "quick-action",
                          "aur-srcinfo", "docs", "parity-doc", "distro-meta"])

    def test_bad_usage_exits_2(self):
        p, _ = run("--only", "nope", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertIn("unknown step", json.loads(p.stdout)["error"])
        p, _ = run("--check", "--write")
        self.assertEqual(p.returncode, 2)

    def test_usage_error_with_json_is_one_json_object(self):
        for args in (("--bogus", "--json"), ("--check", "--write", "--json"), ("--diff-lines", "x", "--json")):
            p, _ = run(*args)
            self.assertEqual(p.returncode, 2, args)
            out = json.loads(p.stdout)
            self.assertEqual((out["ok"], out["exit_code"]), (False, 2))
            self.assertIn("usage", out["error"])


class StaleFiles(_Tree):
    def test_stale_llms_txt(self):
        self.assert_stale_then_fixed("lp/lpc/llms.txt", lambda t: t.replace("lpc", "lpx", 1) + "\nhand edit\n")

    @unittest.skipUnless(HAVE_DISTROS, "no install/distros generators on this branch")
    def test_stale_srcinfo(self):
        rel = "install/distros/aur/logicpacks/.SRCINFO"

        def bump(t):
            self.assertIn("pkgrel = ", t)
            return t.replace("pkgrel = ", "pkgrel = 9", 1)
        self.assert_stale_then_fixed(rel, bump)

    @unittest.skipUnless(HAVE_DISTROS, "no install/distros generators on this branch")
    def test_stale_completion(self):
        self.assert_stale_then_fixed("install/distros/completions/lpc.bash",
                                     lambda t: t + "complete -F _lpc_stale lpc\n")

    @unittest.skipUnless(HAVE_DISTROS, "no install/distros generators on this branch")
    def test_stale_aur_copy_of_the_man_page(self):
        self.assert_stale_then_fixed("install/distros/aur/logicpacks-bin/lpc.1", lambda t: t.replace(".SH", ".SS", 1))

    @unittest.skipUnless(HAVE_QUICK_ACTION, "no macOS Quick Action generator on this branch")
    def test_quick_action_source_edit_makes_the_bundle_stale(self):
        src = "install/distros/integrations/macos/open-with-lpc.sh"
        wflow = "install/distros/integrations/macos/Open with LogicPacks.workflow/Contents/document.wflow"
        before = self.read(src)
        self.write(src, before + "# a new line in the shell body\n")
        try:
            code, out, _ = self.check_json()
            self.assertEqual(code, 1)
            self.assertIn(wflow, [e["path"] for e in out["stale"]])
        finally:
            self.write(src, before)
        code, out, _ = self.check_json()
        self.assertEqual((code, out["stale"]), (0, []))

    @unittest.skipUnless(HAVE_NOTEBOOKS, "no SDK notebook generator on this branch")
    def test_stale_sdk_notebook(self):
        self.assert_stale_then_fixed("logicpacks/examples/01_quickstart.ipynb",
                                     lambda t: t.replace("LogicPacks quickstart", "LogicPacks quickstrat", 1))

    @unittest.skipIf(os.name == "nt", "on Windows line endings alone are not a change (git stores LF)")
    def test_crlf_is_stale_off_windows(self):
        rel = "lp/lpc/llms.txt"
        before = self.read(rel)
        with open(self.path(rel), "wb") as f:
            f.write(before.replace("\n", "\r\n").encode("utf-8"))
        try:
            code, out, _ = self.check_json()
            self.assertEqual(code, 1)
            e = [x for x in out["stale"] if x["path"] == rel][0]
            self.assertEqual(e["diff"], ["(only line endings or the final newline differ)"])
        finally:
            self.write(rel, before)

    def test_missing_generated_file_is_reported(self):
        rel = "lp/lpc/AGENTS-snippet.md"
        before = self.read(rel)
        os.remove(self.path(rel))
        try:
            code, out, _ = self.check_json()
            self.assertEqual(code, 1)
            e = [x for x in out["stale"] if x["path"] == rel][0]
            self.assertEqual(e["kind"], "missing")
        finally:
            self.write(rel, before)

    def test_new_doc_page_needs_the_index(self):
        rel = "docs/lpc/zz-new-page.md"
        self.write(rel, "# A brand new page\n\nText.\n")
        try:
            code, out, _ = self.check_json()
            self.assertEqual(code, 1)
            self.assertEqual([e["path"] for e in out["stale"]], [regen.README_REL])
            p, _ = run("--write", root=self.root)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("- [zz-new-page.md](zz-new-page.md): A brand new page", self.read(regen.README_REL))
            code, _out, _ = self.check_json()
            self.assertEqual(code, 0)
        finally:
            os.remove(self.path(rel))
            run("--write", root=self.root)


class Failures(_Tree):
    @unittest.skipUnless(HAVE_DISTROS, "no install/distros generators on this branch")
    def test_broken_generator_exits_2_and_names_it(self):
        rel = "install/distros/completions/gen.py"
        before = self.read(rel)
        self.write(rel, before.replace("def main(argv=None):", "def main(argv=None):\n    raise SystemExit('boom: table broken')", 1))
        try:
            p, _ = run("--check", "--json", root=self.root)
            self.assertEqual(p.returncode, 2)
            out = json.loads(p.stdout)
            self.assertFalse(out["ok"])
            self.assertIn("man-completions", out["error"])
            self.assertIn("boom", out["error"])
        finally:
            self.write(rel, before)

    def test_generator_with_undecodable_output_exits_2_with_json(self):
        rel = "install/distros/integrations/macos/build_workflow.py" if HAVE_QUICK_ACTION else "scripts/gen_cmdindex.py"
        before = self.read(rel)
        self.write(rel, "import sys\nsys.stdout.buffer.write(b'\\xff\\xfe bad bytes\\n')\nsys.exit(3)\n")
        try:
            p, _ = run("--check", "--json", root=self.root)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual((out["ok"], out["exit_code"]), (False, 2))
            self.assertIn("exited 3", out["error"])
            # the same bytes from a generator that succeeds are no crash either
            self.write(rel, before.replace("import os", "import os\nimport sys as _s\n_s.stdout.buffer.write(b'\\xff\\n')", 1))
            p, _ = run("--check", "--json", root=self.root)
            self.assertIn(p.returncode, (0, 1), p.stdout + p.stderr)
            json.loads(p.stdout)
        finally:
            self.write(rel, before)

    def test_internal_crash_exits_2_not_1(self):
        import contextlib
        import io

        def boom(root):
            raise ValueError("unexpected")
        saved = regen.STEPS
        regen.STEPS = [("agent-help", boom)]
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = regen.main(["--check", "--json", "--root", self.root])
            self.assertEqual(code, 2)
            out = json.loads(buf.getvalue())
            self.assertEqual((out["ok"], out["exit_code"], out["mode"]), (False, 2, "check"))
            self.assertIn("ValueError", out["error"])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = regen.main(["--write", "--root", self.root])
            self.assertEqual(code, 2)
            self.assertIn("internal error", err.getvalue())
        finally:
            regen.STEPS = saved

    def test_missing_generator_is_skipped(self):
        other = tempfile.mkdtemp(prefix="test-regen-min-")
        try:
            for rel in ("lp", "pyproject.toml"):
                src = os.path.join(self.root, rel)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(other, rel))
                else:
                    shutil.copy2(src, os.path.join(other, rel))
            p, _ = run("--check", "--json", root=other)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            st = {s["step"]: s["status"] for s in json.loads(p.stdout)["steps"]}
            self.assertEqual(st["agent-help"], "ok")
            self.assertEqual(st["man-completions"], "skipped")
            self.assertEqual(st["distro-meta"], "skipped")
        finally:
            shutil.rmtree(other, ignore_errors=True)

    def test_half_index_markers_fail(self):
        rel = regen.README_REL
        before = self.read(rel)
        self.write(rel, before.replace(regen.INDEX_END, ""))
        try:
            p, _ = run("--write", "--only", "docs", root=self.root)
            self.assertEqual(p.returncode, 2)
            self.assertIn("markers", p.stderr)
        finally:
            self.write(rel, before)


class LineEndings(unittest.TestCase):
    def test_crlf_blind_compare(self):
        tmp = tempfile.mkdtemp(prefix="test-regen-eol-")
        try:
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            for base, data in ((a, b"x\r\ny\r\n"), (b, b"x\ny\n")):
                os.makedirs(os.path.join(base, "lp", "lpc"))
                with open(os.path.join(base, "lp", "lpc", "llms.txt"), "wb") as f:
                    f.write(data)
            self.assertEqual(regen.compare(a, b, crlf_blind=True), [])
            self.assertEqual([e["path"] for e in regen.compare(a, b, crlf_blind=False)], ["lp/lpc/llms.txt"])
            with open(os.path.join(b, "lp", "lpc", "llms.txt"), "wb") as f:
                f.write(b"x\nz\n")
            self.assertEqual(len(regen.compare(a, b, crlf_blind=True)), 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ThisBranch(unittest.TestCase):
    def test_check_passes_on_this_checkout_under_10s(self):
        p, secs = run("--check", "--json")
        out = json.loads(p.stdout)
        self.assertEqual(p.returncode, 0, "stale: %s" % [e["path"] for e in out.get("stale", [])])
        self.assertLess(secs, LIMIT)

    def test_check_does_not_write_the_checkout(self):
        before = {rel: os.stat(p).st_mtime_ns for rel, p in regen._files(ROOT).items()}
        run("--check")
        after = {rel: os.stat(p).st_mtime_ns for rel, p in regen._files(ROOT).items()}
        self.assertEqual(before, after)

    @unittest.skipUnless(os.path.isfile(os.path.join(ROOT, "docs", "release", "REGEN.md")), "docs/release/ is not exported")
    def test_documented(self):
        with open(os.path.join(ROOT, "docs", "release", "REGEN.md"), encoding="utf-8") as f:
            doc = f.read()
        self.assertIn("scripts/lpc_regen_all.py --check", doc)
        for name, _f in regen.STEPS:
            self.assertIn(name, doc)


if __name__ == "__main__":
    unittest.main()
