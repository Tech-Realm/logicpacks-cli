"""scripts/lpc_secret_scan.py: the static scanner (CLI and library) the no-secrets audit and CI use. Never prints a secret."""
import json
import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.path.join(ROOT, "scripts", "lpc_secret_scan.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from lpc_secret_scan import Canary, guess_fixed, parse_ps, process_argvs, read_proc, scan_text, scan_tree  # noqa: E402


def rnd(n):
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n))


class Library(unittest.TestCase):
    def setUp(self):
        self.key = "sk-" + rnd(48)
        self.c = Canary("OPENAI_API_KEY", self.key, fixed="sk-")

    def test_whole_prefix_runs_and_encodings(self):
        import base64
        import urllib.parse
        k = self.key
        for txt in (k, "x" + k[:7] + "…", "mid " + k[20:32] + " end", base64.b64encode(b"ab" + k.encode()).decode(),
                    urllib.parse.quote("a=" + k + "&", safe=""), k.encode().hex()):
            self.assertTrue(scan_text(txt, [self.c]), "missed a form")

    def test_six_char_hint_and_other_text_are_fine(self):
        self.assertEqual(scan_text("key %s…%s set (env)" % (self.key[:6], self.key[-4:]), [self.c]), [])
        self.assertEqual(scan_text("sk-proj- is the prefix OpenAI uses", [self.c]), [])

    def test_format_prefix_needs_four_random_chars(self):
        c = Canary("ANTHROPIC_API_KEY", "sk-ant-api03-" + rnd(60), fixed="sk-ant-api03-")
        self.assertEqual(scan_text("keys look like sk-ant-api03-...", [c]), [])
        self.assertTrue(scan_text("hint " + c.value[:17], [c]))

    def test_findings_never_carry_the_secret(self):
        f = scan_text("line1\nleak " + self.key, [self.c], where="out")
        self.assertEqual(f[0]["line"], 2)
        self.assertNotIn(self.key[:7], json.dumps(f) + str(f[0]))

    def test_patterns(self):
        live = ["ghp_" + rnd(36), "sk-ant-api03-" + rnd(40), "r8_" + rnd(37), "AKIA" + rnd(16).upper(), "lpk_" + rnd(30),
                "-----BEGIN OPENSSH " + "PRIVATE KEY-----"]
        for t in live:
            self.assertTrue(scan_text("x = '%s'" % t, patterns=True), t[:4])
        for t in ("sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxx", "ghp_************************************", "lp_sealed_" + rnd(20),  # lp-scan: allow (made-up values the scanner must pass)
                  "sk-test-openai-0123456789abcdef", "OPENAI_API_KEY=<your key>", "sk-…n34", "r8_example_" + rnd(20)):  # lp-scan: allow (made-up values the scanner must pass)
            self.assertEqual(scan_text(t, patterns=True), [], t[:6])

    def test_too_short_canary_refused(self):
        with self.assertRaises(ValueError):
            Canary("X", "short")


class Prefixes(unittest.TestCase):
    def test_guess_fixed(self):
        for pre in ("sk-ant-api03-", "sk-proj-", "sk-", "r8_", "ghp_", "github_pat_", "lpk_", "hf_", "AKIA"):
            self.assertEqual(guess_fixed(pre + rnd(40)), pre)
        self.assertEqual(guess_fixed(rnd(64).lower().replace("s", "a")), "")
        self.assertEqual(guess_fixed("sk-" + rnd(5)), "")          # too short to be a key with that prefix
        self.assertEqual(Canary("K", "ghp_" + rnd(36)).fixed, "ghp_")
        self.assertEqual(Canary("K", "ghp_" + rnd(36), fixed="").fixed, "")


class Processes(unittest.TestCase):
    """The argv sampler's process listing (scripts/lpc_secret_scan.py process_argvs): every format, and no silent gaps."""

    def test_parse_ps_formats(self):
        bsd = "  101 /usr/bin/python3 -m lp.lpc.main doctor\n 7 /sbin/launchd\n"
        busybox = "PID   USER     TIME  COMMAND\n    1 root      0:00 /sbin/init\n   42 root      0:00 python3 -m lp.lpc.main gen\n"
        wmic = "\r\nNode,CommandLine,ProcessId\r\nBOX,python.exe -m lp.lpc.main whoami,4242\r\nBOX,,4\r\n"
        self.assertEqual(parse_ps(bsd), [(101, "/usr/bin/python3 -m lp.lpc.main doctor"), (7, "/sbin/launchd")])
        self.assertIn(42, [p for p, _ in parse_ps(busybox)])
        self.assertNotIn("COMMAND", " ".join(c for _, c in parse_ps(busybox)))
        self.assertIn((4242, "python.exe -m lp.lpc.main whoami"), parse_ps(wmic))

    def test_read_proc(self):
        d = tempfile.mkdtemp(prefix="lpc-proc-")
        self.addCleanup(shutil.rmtree, d, True)
        for pid, argv in (("12", b"python3\0-m\0lp.lpc.main\0doctor\0"), ("self", b"x"), ("13", b"")):
            os.makedirs(os.path.join(d, pid))
            with open(os.path.join(d, pid, "cmdline"), "wb") as f:
                f.write(argv)
        rows = dict(read_proc(d))
        self.assertEqual(rows[12], "python3 -m lp.lpc.main doctor")
        self.assertNotIn("self", rows)
        self.assertEqual(read_proc(os.path.join(d, "nope")), [])

    def test_listing_sees_this_process(self):
        # the hosted Windows runners once had no answer from PowerShell's Get-CimInstance (nor wmic) within the
        # default 10 s: a busy WMI service, not a missing method. A longer wait and two more tries before it counts.
        for _try in range(3):
            method, rows = process_argvs(timeout=60)
            if method:
                break
            if _try < 2:
                sys.stderr.write("\nRETRIED secret_scan process listing: no method answered, try %d\n" % (_try + 2))
        self.assertIsNotNone(method, "no process listing method works on this machine")
        me = dict(rows).get(os.getpid(), "")
        self.assertTrue(me, "own pid missing from the listing")

    def test_broken_ps_is_not_coverage(self):
        """A listing that never shows our own pid (ps missing, empty, other users only) returns no method, not an empty pass."""
        import lpc_secret_scan as m
        saved = m.PS_METHODS_POSIX, m.PS_METHODS_WIN
        try:
            m.PS_METHODS_POSIX = m.PS_METHODS_WIN = (("false", [sys.executable, "-c", "print('1 /sbin/init')"]),
                                                     ("missing", ["/no/such/ps-binary"]))
            self.assertEqual(process_argvs(), (None, []))
        finally:
            m.PS_METHODS_POSIX, m.PS_METHODS_WIN = saved


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-scan-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = "r8_" + rnd(37)
        os.makedirs(os.path.join(self.tmp, "d", "sub"))
        with open(os.path.join(self.tmp, "d", "clean.txt"), "w") as f:
            f.write("nothing here, r8_… hint only\n")

    def run_scan(self, *args, env=None):
        return subprocess.run([sys.executable, SCRIPT] + list(args), capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, **(env or {})))

    def test_clean_is_0(self):
        r = self.run_scan(os.path.join(self.tmp, "d"), "--canary-env", "AUDIT_K", env={"AUDIT_K": self.key})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_leak_is_1_and_not_printed(self):
        with open(os.path.join(self.tmp, "d", "sub", "log.txt"), "w") as f:
            f.write("ok\nusing token " + self.key + "\n")
        r = self.run_scan(os.path.join(self.tmp, "d"), "--canary-env", "AUDIT_K", "--json", env={"AUDIT_K": self.key})
        self.assertEqual(r.returncode, 1)
        d = json.loads(r.stdout)
        self.assertEqual(d["findings"][0]["name"], "AUDIT_K")
        self.assertEqual(d["findings"][0]["line"], 2)
        self.assertNotIn(self.key[:7], r.stdout + r.stderr)
        r = self.run_scan(os.path.join(self.tmp, "d"), "--canary-env", "AUDIT_K", env={"AUDIT_K": self.key})
        self.assertEqual(r.returncode, 1)
        self.assertIn("log.txt:2: canary AUDIT_K", r.stdout)
        self.assertNotIn(self.key[:7], r.stdout + r.stderr)
        # --exclude skips it
        r = self.run_scan(os.path.join(self.tmp, "d"), "--canary-env", "AUDIT_K", "--exclude", os.path.join(self.tmp, "d", "sub"),
                          env={"AUDIT_K": self.key})
        self.assertEqual(r.returncode, 0)

    def test_canary_file_and_patterns(self):
        cf = os.path.join(self.tmp, "canaries.txt")
        with open(cf, "w") as f:
            f.write("# test canaries\nMY_KEY=%s\n" % self.key)
        with open(os.path.join(self.tmp, "d", "b64.txt"), "w") as f:
            import base64
            f.write(base64.b64encode(("k=" + self.key).encode()).decode())
        r = self.run_scan(os.path.join(self.tmp, "d"), "--canary-file", cf, "--no-patterns", "--json")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["findings"][0]["name"], "MY_KEY")
        with open(os.path.join(self.tmp, "d", "cfg.py"), "w") as f:
            f.write("TOKEN = 'ghp_%s'\n" % rnd(36))
        r = self.run_scan(os.path.join(self.tmp, "d", "cfg.py"), "--json")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["findings"][0]["name"], "github")
        r = self.run_scan(os.path.join(self.tmp, "d", "cfg.py"), "--allow", "^ghp_")
        self.assertEqual(r.returncode, 0)

    def test_usage_is_2(self):
        self.assertEqual(self.run_scan().returncode, 2)
        self.assertEqual(self.run_scan(os.path.join(self.tmp, "nope")).returncode, 2)
        self.assertEqual(self.run_scan(self.tmp, "--no-patterns").returncode, 2)
        self.assertEqual(self.run_scan(self.tmp, "--canary-env", "AUDIT_EMPTY_X", env={"AUDIT_EMPTY_X": ""}).returncode, 2)

    def test_cli_canaries_know_the_format_prefix(self):
        """--canary-env / --canary-file with a real-shaped key: docs that only name the key format are not a finding."""
        k = "sk-ant-api03-" + rnd(60)
        doc = os.path.join(self.tmp, "d", "README.md")
        with open(doc, "w") as f:
            f.write("Anthropic keys look like sk-ant-api03-... (paste yours with --key-stdin)\n")
        r = self.run_scan(doc, "--canary-env", "AUDIT_K", "--no-patterns", env={"AUDIT_K": k})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cf = os.path.join(self.tmp, "c.txt")
        with open(cf, "w") as f:
            f.write("K=%s\n" % k)
        self.assertEqual(self.run_scan(doc, "--canary-file", cf, "--no-patterns").returncode, 0)
        with open(doc, "a") as f:
            f.write("oops " + k[:17] + "\n")      # the prefix plus 4 random characters is a leak
        r = self.run_scan(doc, "--canary-env", "AUDIT_K", "--no-patterns", env={"AUDIT_K": k})
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(k[:7] + k[13:17], r.stdout + r.stderr)

    def test_scan_tree_counts_files(self):
        f, n = scan_tree(os.path.join(self.tmp, "d"), [Canary("K", self.key, fixed="r8_")])
        self.assertEqual((f, n), ([], 1))


if __name__ == "__main__":
    unittest.main()
