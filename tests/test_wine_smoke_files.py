"""The wine smoke (tests/win/wine_smoke.sh + wine_smoke.py): its checking logic without wine, and the files it ships.
The real run (wine + the cross-built .exe files) happens with LPC_WINE_SMOKE_DIST=<dist dir> set, e.g.
  LPC_WINE_SMOKE_DIST=~/Desktop/ada_codes/lp/lpc-build/dist/0.1.0 python3 -m unittest tests.test_wine_smoke_files
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

HERE = os.path.dirname(os.path.abspath(__file__))
WIN = os.path.join(HERE, "win")
sys.path.insert(0, WIN)
import wine_smoke as ws  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)


class Helpers(unittest.TestCase):
    def test_winpath(self):
        self.assertEqual(ws.winpath("/home/agent/a b/c"), "Z:\\home\\agent\\a b\\c")

    def test_verbatim_and_plain_check(self):
        self.assertEqual(ws.verbatim("/home/agent/p"), "\\\\?\\Z:\\home\\agent\\p")
        self.assertIsNone(ws.is_plain_under("Z:\\home\\agent\\p\\creative", "/home/agent/p", "\\creative"))
        self.assertIsNone(ws.is_plain_under("z:\\HOME\\Agent\\P", "/home/agent/p"), "Windows compares without case")
        self.assertIn("verbatim form", ws.is_plain_under(ws.verbatim("/home/agent/p"), "/home/agent/p"))
        self.assertIn("is not", ws.is_plain_under("Z:\\home\\agent\\other", "/home/agent/p"))

    def test_redact_tokens(self):
        s = ws.redact("http://127.0.0.1:5/pair#token=abcDEF_-123 and http://127.0.0.1:6/pair?c=53b87a4b0e66&x=1")
        self.assertNotIn("abcDEF", s)
        self.assertNotIn("53b87a4b0e66", s)
        self.assertIn("token=<redacted>", s)
        self.assertIn("c=<redacted>&x=1", s)

    def test_redact_home_and_lan(self):
        home = "/opt/qa/Me"
        s = ws.redact('%s/p and Z:\\opt\\qa\\me\\p and {"d": "Z:\\\\opt\\\\qa\\\\Me\\\\p"} %s2/x 10.0.0.3 172.31.240.9 '
                      '127.0.0.1 8.8.8.8' % (home, home), home=home)
        self.assertEqual(s.count("qa"), 1, "only the longer name keeps it")
        self.assertIn("/home/agent/p", s)
        self.assertIn("Z:\\home\\agent\\p", s)
        self.assertIn('"Z:\\\\home\\\\agent\\\\p"', s)
        self.assertIn("/opt/qa/Me2/x", s)   # a longer name is not the home folder
        self.assertEqual(s.count("<lan address>"), 2)
        self.assertIn("127.0.0.1 8.8.8.8", s)

    def test_one_json(self):
        self.assertEqual(ws.one_json(b'{"ok":true}\n'), ({"ok": True}, None))
        self.assertIsNone(ws.one_json(b'{"ok":true}\n{"ok":true}\n')[0])
        self.assertIn("2 non-empty lines", ws.one_json(b'{"ok":true}\n{"ok":true}\n')[1])
        self.assertIn("not JSON", ws.one_json(b"lpc 1.0\n")[1])
        self.assertIn("not an object", ws.one_json(b"[1]\n")[1])
        self.assertIn("0 non-empty", ws.one_json(b"")[1])

    def test_clean_stderr_drops_wine_chatter_only(self):
        raw = b"[mvk-info] MoltenVK version 1.4\n\tVK_KHR_16bit_storage v1\nwineserver: failed to load l_intl.nls\n" \
              b"usage: lpws serve --root DIR\n       lpws pair --state DIR\n"
        self.assertEqual(ws.clean_stderr(raw), "usage: lpws serve --root DIR\n       lpws pair --state DIR")

    def test_markdown_escapes_pipes(self):
        rep = {"counts": {"pass": 1, "fail": 0, "finding": 1}, "seconds": 3,
               "results": [{"name": "a", "status": "pass", "detail": "x|y", "ms": 5},
                           {"name": "b", "status": "finding", "detail": "z", "ms": None}]}
        md = ws.markdown(rep, "meta")
        self.assertTrue(md.startswith("1 pass, 0 fail, 1 finding(s) in 3 s. meta"))
        self.assertIn("| a | pass | 5 | x\\|y |", md)
        self.assertIn("| b | finding |  | z |", md)


class JsonCase(unittest.TestCase):
    """json_case: exit code, one-line JSON, exit_code field, ok/error shape, error.code, extra check."""

    def smoke(self, rc, obj, prob=None):
        a = type("A", (), {"prefix": "/p", "bindir": "/b", "work": tempfile.gettempdir(), "py": "/p/python.exe"})()
        s = ws.Smoke(a)
        s.lpc = lambda *args: (rc, obj, prob, "", 7)
        return s

    def last(self, s):
        return s.results[-1]

    def test_pass(self):
        s = self.smoke(0, {"ok": True, "exit_code": 0, "version": "1"})
        s.json_case("v", ["version"], 0, extra=lambda o: None if o.get("version") else "no version")
        self.assertEqual(self.last(s)["status"], "pass")

    def test_exit_code_field_must_match(self):
        s = self.smoke(0, {"ok": True, "exit_code": 1})
        s.json_case("v", ["version"], 0)
        self.assertEqual(self.last(s)["status"], "fail")
        self.assertIn("exit_code field", self.last(s)["detail"])

    def test_wrong_rc(self):
        s = self.smoke(1, {"ok": False, "exit_code": 1, "error": {"code": "error", "message": "m"}})
        s.json_case("x", ["x"], 2, "usage")
        self.assertIn("rc=1 want 2", self.last(s)["detail"])

    def test_error_code_and_shape(self):
        s = self.smoke(4, {"ok": False, "exit_code": 4, "error": {"code": "error", "message": "m"}})
        s.json_case("x", ["login"], 4, "api_unavailable")
        self.assertIn("error.code 'error' want 'api_unavailable'", self.last(s)["detail"])
        s = self.smoke(4, {"ok": False, "exit_code": 4})
        s.json_case("x", ["login"], 4, "api_unavailable")
        self.assertIn("error shape wrong", self.last(s)["detail"])

    def test_not_one_json_fails(self):
        s = self.smoke(0, None, "stdout has 2 non-empty lines, want exactly 1")
        self.assertIsNone(s.json_case("x", ["version"], 0))
        self.assertEqual(self.last(s)["status"], "fail")

    def test_env_never_points_at_the_real_home_or_api(self):
        s = self.smoke(0, {})
        self.assertEqual(s.env["LPC_API_BASE"], ws.DEAD_API)
        self.assertTrue(s.env["LP_HOME"].startswith("Z:"))
        self.assertTrue(s.env["USERPROFILE"].startswith("Z:"))
        for k in ("OPENAI_API_KEY", "LOGICPACKS_API_KEY", "REPLICATE_API_TOKEN"):
            self.assertNotIn(k, s.env)


class Files(unittest.TestCase):
    def test_script_is_valid_bash_and_pins_python(self):
        sh = os.path.join(WIN, "wine_smoke.sh")
        self.assertTrue(os.access(sh, os.X_OK))
        # shutil.which: on Windows a bare "bash" is WSL's System32 launcher, not Git Bash from PATH
        subprocess.run([shutil.which("bash") or "bash", "-n", sh], check=True)
        text = open(sh).read()
        self.assertIn("set -euo pipefail", text)
        self.assertRegex(text, r"PYSHA=[0-9a-f]{64}")
        self.assertIn("sha256 does not match SHA256SUMS", text)
        self.assertEqual(banned_words.found(text), [])

    @unittest.skipUnless(os.path.isfile(os.path.join(os.path.dirname(HERE), "scripts", "export-oss.sh")),
                         "the export script is not exported: this runs in the private tree")
    def test_exported_files_pass_the_export_gate(self):
        """tests/ is exported (scripts/export-oss.sh): its REPLACE list, then DENY and WORDING, must leave no hit here."""
        src = open(os.path.join(os.path.dirname(HERE), "scripts", "export-oss.sh")).read()
        ns = {}
        exec("import re\n" + src[src.index("REPLACE = ["):src.index("IP_OK = [")], ns)
        files = [os.path.join(WIN, f) for f in sorted(os.listdir(WIN)) if f.endswith((".md", ".py", ".sh"))]
        files.append(os.path.abspath(__file__))
        hits = []
        for p in files:
            for i, line in enumerate(open(p, encoding="utf-8", errors="replace"), 1):
                for a, b in ns["REPLACE"]:
                    line = line.replace(a, b)
                m = ns["DENY_RE"].search(line) or (None if "deny-ok" in line else ns["WORDING_RE"].search(line))
                if m:
                    hits.append("%s:%d %r" % (os.path.basename(p), i, m.group(0)))
        self.assertEqual(hits, [])

    @unittest.skipUnless(os.path.exists(os.path.join(WIN, "RESULTS-2027-01.md")), "results record not in this tree")
    def test_results_file_is_green_and_has_no_tokens(self):
        p = os.path.join(WIN, "RESULTS-2027-01.md")
        text = open(p).read()
        self.assertRegex(text, r"\d+ pass, 0 fail")
        self.assertNotRegex(text, r"token=(?!<redacted>)[A-Za-z0-9_\-]{8}")
        self.assertNotRegex(text, r"[?&]c=(?!<redacted>)[0-9a-f]{8}")


@unittest.skipUnless(os.environ.get("LPC_WINE_SMOKE_DIST") and shutil.which("wine"), "set LPC_WINE_SMOKE_DIST and install wine")
class RealWine(unittest.TestCase):
    def test_run(self):
        sh = os.path.join(WIN, "wine_smoke.sh")
        r = subprocess.run(["bash", sh, os.path.expanduser(os.environ["LPC_WINE_SMOKE_DIST"])], capture_output=True,
                           text=True, timeout=1200)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        cache = os.path.expanduser("~/Desktop/ada_codes/lp/.cache/wf-wine-smoke")
        rep = json.load(open(os.path.join(cache, "run", "results.json")))
        self.assertEqual(rep["counts"]["fail"], 0)
        self.assertGreaterEqual(rep["counts"]["pass"], 40)


if __name__ == "__main__":
    unittest.main()
