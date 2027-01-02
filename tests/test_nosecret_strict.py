"""Gate for 1.1.1: the no-secrets audit (wf-nosecret-audit / SEC) must run STRICT by default, and no --json output of the e2e command
matrix may carry an lp_sealed_ value, a key-shaped string (sk-, ghp_, a Cloudflare token...) or a vault file path.

  * Strict: tests/lpc_e2e/test_e2e_nosecrets.py is strict when LPC_AUDIT_STRICT is unset, this run does not turn it off, no CI
    file / script turns it off, CI's `unittest discover -s tests` really collects the audit, it is not skipped, and KNOWN_LEAKS
    (the only thing strict changes) is empty for the release.
  * Scanner: scripts/lpc_secret_scan.py has patterns on by default (no flag needed), exits 1 on a hit and never prints the value.
  * --json matrix: every --json run of the audit's scenario (every lpc command, plain failing variants included) is checked
    for the three kinds above, plus the audit's canaries. The scenario runs once per process: when the audit already ran in this
    process (CI's discover runs tests/lpc_e2e first), its recorded runs are reused; otherwise it is run here.

Failure messages name the run (canaries replaced by their NAME) and the kind and count of a hit: never the value.
"""
import importlib
import os
import re
import secrets
import string
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (ROOT, os.path.join(ROOT, "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lpc_secret_scan import scan_text  # noqa: E402

AUDIT_FILE = os.path.join(ROOT, "tests", "lpc_e2e", "test_e2e_nosecrets.py")
AUDIT_MODULES = ("tests.lpc_e2e.test_e2e_nosecrets", "lpc_e2e.test_e2e_nosecrets")
ALNUM = string.ascii_letters + string.digits

SEALED = re.compile(r"lp_sealed_[A-Za-z0-9]{6,}")                                  # any placeholder value (keyd swaps these)
VAULT_PATH = re.compile(r"[\\/](?:vault\.bin|master\.key|master\.dpapi)\b")         # the vault file or its master key file
# Cloudflare API tokens have no prefix: a 40-char token right after a Cloudflare-ish name, in JSON or KEY=value form
CF_TOKEN = re.compile(r"(?i)(?:cloudflare|\bcf)[_\- ]?(?:api[_\- ]?)?token[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{40}(?![A-Za-z0-9_\-])")


def _rand(n):
    return "".join(secrets.choice(ALNUM) for _ in range(n))


def json_output_hits(text, canaries=(), home=None):
    """[(kind, count)] of forbidden things in one --json run's output. Never the matched text."""
    text = text or ""
    hits = []
    for kind, rx in (("lp_sealed value", SEALED), ("vault path", VAULT_PATH), ("cloudflare token", CF_TOKEN)):
        n = len(rx.findall(text))
        if n:
            hits.append((kind, n))
    if home and home in text:
        for name in ("vault.bin", "master.key", "master.dpapi", "keys.json"):
            if os.path.join(home, name) in text:
                hits.append(("vault path (LP_HOME/%s)" % name, text.count(os.path.join(home, name))))
    keys = scan_text(text, patterns=True)
    for kind in sorted({f["name"] for f in keys}):
        hits.append(("key-shaped %s" % kind, sum(1 for f in keys if f["name"] == kind)))
    leaks = scan_text(text, canaries) if canaries else []
    for name in sorted({f["name"] for f in leaks}):
        hits.append(("canary %s" % name, sum(1 for f in leaks if f["name"] == name)))
    return hits


def _audit_module():
    for name in AUDIT_MODULES:
        if name in sys.modules:
            return sys.modules[name]
    return importlib.import_module(AUDIT_MODULES[0])


class StrictByDefault(unittest.TestCase):
    def _strict_in_child(self, env_value):
        env = {k: v for k, v in os.environ.items() if k != "LPC_AUDIT_STRICT"}
        if env_value is not None:
            env["LPC_AUDIT_STRICT"] = env_value
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        code = "import sys; sys.path.insert(0, %r); import tests.lpc_e2e.test_e2e_nosecrets as m; print('STRICT=%%s' %% m.STRICT)" % ROOT
        r = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        return r.stdout.strip().splitlines()[-1]

    def test_audit_is_strict_when_env_unset(self):
        self.assertEqual(self._strict_in_child(None), "STRICT=True", "the no-secrets audit is not strict by default")

    def test_only_an_explicit_zero_turns_it_off(self):
        self.assertEqual(self._strict_in_child("1"), "STRICT=True")
        self.assertEqual(self._strict_in_child(""), "STRICT=True", "an empty LPC_AUDIT_STRICT must not turn strict off")
        self.assertEqual(self._strict_in_child("0"), "STRICT=False", "the switch this gate checks is not the one the audit reads")

    def test_this_run_is_strict(self):
        self.assertNotEqual(os.environ.get("LPC_AUDIT_STRICT"), "0",
                            "LPC_AUDIT_STRICT=0 in this test run: the release gate needs the no-secrets audit strict")
        self.assertTrue(_audit_module().STRICT, "the no-secrets audit loaded in this run is not strict")

    def test_no_ci_file_or_script_turns_it_off(self):
        off = re.compile(r"LPC_AUDIT_STRICT[\"']?\s*[:=]\s*[\"']?(?:0|false|no|off)?[\"']?\s*(?:$|[\s;&|])", re.I | re.M)
        places = []
        for d in (os.path.join(ROOT, "oss", ".github"), os.path.join(ROOT, ".github"), os.path.join(ROOT, "scripts"),
                  os.path.join(ROOT, "perf")):
            for base, _dirs, files in os.walk(d):
                places += [os.path.join(base, f) for f in files if f.endswith((".yml", ".yaml", ".sh", ".ps1", ".py", ".toml", ".cfg", ".mjs"))]
        places += [os.path.join(ROOT, f) for f in ("pyproject.toml", "tox.ini", "setup.cfg", "Makefile") if os.path.exists(os.path.join(ROOT, f))]
        self.assertTrue(any(p.endswith(os.path.join(".github", "workflows", "ci.yml")) for p in places), "the CI workflow was not found")
        bad = []
        for p in places:
            with open(p, encoding="utf-8", errors="replace") as f:
                if off.search(f.read()):
                    bad.append(os.path.relpath(p, ROOT))
        self.assertEqual(bad, [], "these files turn the no-secrets audit's strict mode off")

    def test_ci_collects_the_audit(self):
        with open(os.path.join(ROOT, "oss", ".github", "workflows", "ci.yml"), encoding="utf-8") as f:
            ci = f.read()
        self.assertRegex(ci, r"python -m unittest discover -s tests\b", "CI no longer runs the whole tests/ folder")
        self.assertTrue(os.path.exists(os.path.join(ROOT, "tests", "lpc_e2e", "__init__.py")), "tests/lpc_e2e is not a package: discover skips it")
        with open(os.path.join(ROOT, "scripts", "export-oss.sh"), encoding="utf-8") as f:
            export = f.read()
        self.assertIn('"tests"', export, "the public export drops tests/")
        self.assertIn('"scripts/lpc_secret_scan.py"', export, "the public export drops the scanner the audit imports")
        ids = []

        def walk(s):
            for t in s:
                if isinstance(t, unittest.TestSuite):
                    walk(t)
                else:
                    ids.append(t.id())
        walk(unittest.TestLoader().discover(os.path.join(ROOT, "tests", "lpc_e2e"), pattern="test_e2e_nosecrets.py",
                                            top_level_dir=os.path.join(ROOT, "tests")))
        self.assertTrue(any(i.endswith("NoSecretsE2E.test_1_stdout_and_stderr") for i in ids), "discover does not collect the audit: %s" % ids[:5])
        self.assertFalse([i for i in ids if "ModuleImportFailure" in i or "_FailedTest" in i], ids)

    def test_audit_is_not_skipped_and_has_no_open_known_leak(self):
        m = _audit_module()
        self.assertFalse(getattr(m.NoSecretsE2E, "__unittest_skip__", False), "the no-secrets audit is skipped")
        with open(AUDIT_FILE, encoding="utf-8") as f:
            src = f.read()
        self.assertNotRegex(src, r"@unittest\.skip|raise unittest\.SkipTest|self\.skipTest", "the no-secrets audit can skip itself")
        self.assertEqual([k[0] for k in m.KNOWN_LEAKS], [], "1.1.1 must not ship with an open known leak")

    def test_scanner_cli_has_patterns_on_by_default_and_never_prints_the_value(self):
        tok = "gh" + "p_" + _rand(36)
        with tempfile.TemporaryDirectory(prefix="lpc-strict-") as d:
            with open(os.path.join(d, "leak.txt"), "w") as f:
                f.write("token = %s\n" % tok)
            with open(os.path.join(d, "clean.txt"), "w") as f:
                f.write("key = lp_sealed_%s\nhint = %s\n" % (secrets.token_hex(10), tok[:6] + "…"))
            scan = os.path.join(ROOT, "scripts", "lpc_secret_scan.py")
            for extra in ([], ["--json"]):
                r = subprocess.run([sys.executable, scan, d] + extra, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 1, "a key-shaped token was not a finding without flags (exit %s)" % r.returncode)
                both = r.stdout + r.stderr
                self.assertNotIn(tok[3:], both, "the scanner printed the secret")
                self.assertNotIn(tok[:7], both, "the scanner printed more than 3 characters of the secret")
                self.assertIn("leak.txt", both)
                self.assertNotIn("clean.txt", r.stdout, "a placeholder or a 6-char hint was a finding")


class JsonMatrixNoSecrets(unittest.TestCase):
    """Every --json run of the audit's e2e scenario: no lp_sealed_ value, key-shaped string, Cloudflare token or vault path."""
    ran_here = False

    @classmethod
    def setUpClass(cls):
        m = _audit_module()
        cls.E = m.NoSecretsE2E
        runs = getattr(cls.E, "runs", None)
        if not (runs and len(runs) > 100 and getattr(cls.E, "commands", None)):
            cls.E.setUpClass()
            cls.ran_here = True
        cls.runs = list(cls.E.runs)
        cls.canaries = list(cls.E.canaries)
        cls.home = cls.E.home

    @classmethod
    def tearDownClass(cls):
        if cls.ran_here:
            cls.E.tearDownClass()

    def test_matrix_really_ran_every_command_with_json(self):
        js = [r for r in self.runs if "--json" in r["argv"]]
        self.assertGreater(len(js), 50, "too few --json runs")
        missing = sorted(c for c in self.E.commands if not any(r["argv"][:1] == [c] for r in js))
        self.assertEqual(missing, [], "commands with no --json run in the matrix")
        real = {r["argv"][0] for r in js if "--help" not in r["argv"]}      # a run that did work, not only --help --json
        core = {"login", "whoami", "doctor", "init", "gen", "gpu", "connect", "spaces", "note"} & set(self.E.commands)
        self.assertEqual(sorted(core - real), [], "core commands with no working --json run in the matrix")
        self.assertGreaterEqual(len(real & set(self.E.commands)), int(0.7 * len(self.E.commands)), "most commands have only --help --json runs")

    def test_no_forbidden_value_in_any_json_output(self):
        bad = []
        for r in self.runs:
            if "--json" not in r["argv"] or r["label"] == "seed vault":
                continue
            for stream in ("out", "err"):
                for kind, n in json_output_hits(r[stream], self.canaries, self.home):
                    bad.append("%s of [%s] (exit %s): %s x%d" % ("stdout" if stream == "out" else "stderr", self.E._safe(r["label"]),
                                                                r["rc"], kind, n))
        self.assertEqual(bad, [], "--json output carries secrets or secret handles:\n  " + "\n  ".join(bad[:40]))

    def test_the_check_catches_each_kind(self):
        """A planted --json document with each forbidden kind: the check must see every one (so a clean matrix means something)."""
        home = self.home
        docs = {
            "lp_sealed value": '{"key": "lp_sealed_%s"}' % secrets.token_hex(10),
            "vault path": '{"vault": "%s"}' % os.path.join(home, "vault.bin").replace("\\", "/"),
            "cloudflare token": '{"cloudflare_api_token": "%s"}' % _rand(40),
            "key-shaped openai": '{"k": "%s"}' % ("s" + "k-" + _rand(40)),
            "key-shaped github": '{"k": "%s"}' % ("gh" + "p_" + _rand(36)),
        }
        for want, doc in docs.items():
            kinds = [k for k, _ in json_output_hits(doc, (), home)]
            self.assertTrue(any(k.startswith(want) for k in kinds), "planted %s not caught (got %s)" % (want, kinds))
        self.assertEqual(json_output_hits('{"ok": true, "keys": [{"name": "OPENAI_API_KEY", "hint": "sk-…a1b2", "set": true}]}', (), home), [])
        c = self.canaries[0]
        self.assertTrue(json_output_hits('{"error": "bad %s"}' % c.value[:10] + c.value[10:], self.canaries, home), "a canary was not caught")


class BranchReport(unittest.TestCase):
    """scripts/nosecret_branch_report.py: counts per branch, tests/ apart, never a value; and the committed report is clean."""

    def _git(self, repo, *a):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "-C", repo] + list(a), check=True, capture_output=True, env=env)

    def test_report_counts_and_never_the_value(self):
        import nosecret_branch_report as nbr
        key, sealed = "gh" + "p_" + _rand(36), "lp_sealed_" + secrets.token_hex(10)
        with tempfile.TemporaryDirectory(prefix="lpc-nbr-") as repo:
            self._git(repo, "init", "-q", "-b", "base")
            with open(os.path.join(repo, "a.py"), "w") as f:
                f.write("x = 1\n")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "base")
            self._git(repo, "checkout", "-qb", "lpc/wf-leaky")
            os.makedirs(os.path.join(repo, "tests"))
            with open(os.path.join(repo, "tests", "test_x.py"), "w") as f:
                f.write("T = %r\n" % key)
            with open(os.path.join(repo, "a.py"), "a") as f:
                f.write("PH = %r\nP = %r\nDOC = '~/.logicpacks/vault.bin'\n" % (sealed, "/Users/" + "someone/.logicpacks/vault.bin"))
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "leaky")
            self._git(repo, "checkout", "-qb", "lpc/wf-clean", "base")
            with open(os.path.join(repo, "b.py"), "w") as f:
                f.write("y = 2\n")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-qm", "clean")
            self._git(repo, "branch", "other", "lpc/wf-leaky")          # not lpc/wf-*: not scanned
            rows = {r["branch"]: r for r in nbr.report(repo, "base", "lpc/wf-*")}
            self.assertEqual(sorted(rows), ["lpc/wf-clean", "lpc/wf-leaky"])
            lk = rows["lpc/wf-leaky"]
            self.assertEqual((lk["hits"], lk["test_hits"], lk["code_hits"]), (3, 1, 2))
            self.assertEqual(lk["kinds"], {"github": 1, "lp_sealed-value": 1, "vault-path": 1})
            self.assertEqual(lk["code_files"], ["a.py"])
            self.assertEqual(rows["lpc/wf-clean"]["hits"], 0)
            md = os.path.join(repo, "r.md")
            r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "nosecret_branch_report.py"), "--repo", repo, "--base", "base",
                                "--md", md, "--json"], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            with open(md, encoding="utf-8") as f:
                text = f.read()
            for out in (text, r.stdout, r.stderr):
                self.assertNotIn(key[4:], out)
                self.assertNotIn(sealed[10:], out)
                self.assertNotIn("someone", out)
            self.assertIn("Branches with a hit outside tests/: 1 (lpc/wf-leaky)", text)

    def test_committed_report_exists_and_holds_no_secret(self):
        p = os.path.join(ROOT, "docs", "release", "NOSECRET-1.1.1.md")
        self.assertTrue(os.path.exists(p), "docs/release/NOSECRET-1.1.1.md is missing")
        with open(p, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("## Branches with hits", text)
        self.assertEqual(json_output_hits(text), [], "the report itself carries a secret-shaped value")


if __name__ == "__main__":
    unittest.main()
