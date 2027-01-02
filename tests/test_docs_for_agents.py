"""docs/lpc/for-agents.md: every transcript on the page is run for real and must match.

The transcripts run in page order as child processes of the real router (`python -m lp.lpc.main`, what the `lpc`
console script calls) in a throwaway LP_HOME/HOME, stdin not a TTY, no provider keys in the environment, and the
LogicPacks API pointed at a closed local port, so the "API down" answers are the real ones. For each transcript:
the exit code is the one shown, stdout is exactly one JSON object, its keys are exactly the keys shown (nested too),
and every value is equal, except values written as <placeholder>, which match anything (or, inside a longer string,
any text). The JSON contract is checked on every answer: `ok` is exit_code == 0, `exit_code` is the process exit code,
and on failure `error.code` is the name of that exit code in lp/lpc/out.py.

Also: the page's exit code table is lpc's table (from `lpc agent-help --json`), every `lpc <command>` it names is a
registered command, every --flag it names is a global flag or in that command's spec, every exit code a transcript
shows is listed in that command's spec `exits`, the env table matches the agent-help env list, relative links
resolve, no em or en dash, no key-looking values or home paths. The Python snippet runs (with LPC pointed at the
router) and the sh snippet runs under sh where there is one; the PowerShell snippet runs when pwsh is on PATH.

  python3 -m unittest tests.test_docs_for_agents
"""
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "docs", "lpc", "for-agents.md")
LPC = [sys.executable, "-m", "lp.lpc.main"]
PLACEHOLDER = re.compile(r"<[^<>]+>")
SECRETISH = re.compile(r"lpk_[A-Za-z0-9]{8,}|\bsk-[A-Za-z0-9_-]{16,}|lp_sealed_[A-Za-z0-9]{6,}|ghp_[A-Za-z0-9]{16,}")
KEY_ENV = re.compile(r"(_API_KEY|_TOKEN|_SECRET)$")

sys.path.insert(0, ROOT)
from lp.lpc import out  # noqa: E402


def page():
    with open(PAGE, encoding="utf-8") as f:
        return f.read()


def fences(text, lang):
    return re.findall(r"^```%s\n(.*?)^```\s*$" % re.escape(lang), text, flags=re.M | re.S)


def transcripts(text):
    """[(command line, stdin or None, expected JSON or None, exit code or None)] from the ```console blocks."""
    items = []
    for block in fences(text, "console"):
        lines = block.rstrip("\n").splitlines()
        assert lines and lines[0].startswith("$ "), block
        cmd = lines[0][2:]
        stdin = None
        if " | lpc " in cmd:
            left, cmd = cmd.split(" | ", 1)
            words = shlex.split(left)
            assert words[0] == "echo", left
            stdin = " ".join(words[1:]) + "\n"
        if len(lines) == 1:                       # a command to know, not a transcript
            items.append((cmd, stdin, None, None))
            continue
        m = re.match(r"^\[exit (\d+)\]$", lines[-1])
        assert m, "transcript must end in [exit N]: " + cmd
        items.append((cmd, stdin, json.loads("\n".join(lines[1:-1])), int(m.group(1))))
    return items


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def sandbox_env(home):
    env = {k: v for k, v in os.environ.items()
           if not KEY_ENV.search(k) and not k.startswith(("LOGICPACKS_", "LPC_", "LP_"))}
    env.update({"PYTHONPATH": ROOT, "LP_HOME": os.path.join(home, "lp"), "HOME": home, "USERPROFILE": home,
                "APPDATA": os.path.join(home, "AppData"), "XDG_CONFIG_HOME": os.path.join(home, ".config"),
                "LPC_NO_BROWSER": "1", "LPC_API_BASE": "http://127.0.0.1:%d" % free_port(), "LPC_API_TIMEOUT": "2",
                "PYTHONIOENCODING": "utf-8"})
    return env


def matches(want, got, where="$"):
    """Raise AssertionError where `got` differs from the documented `want`."""
    if isinstance(want, str) and PLACEHOLDER.search(want):
        if PLACEHOLDER.fullmatch(want):
            return
        if not isinstance(got, str):
            raise AssertionError("%s: want a string like %r, got %r" % (where, want, got))
        parts = PLACEHOLDER.split(want)
        rx = ".*".join(re.escape(p) for p in parts)
        if not re.fullmatch(rx, got.replace("\\", "/"), flags=re.S):
            raise AssertionError("%s: %r does not match %r" % (where, got, want))
        return
    if isinstance(want, dict):
        if not isinstance(got, dict):
            raise AssertionError("%s: want an object, got %r" % (where, got))
        if set(want) != set(got):
            raise AssertionError("%s: keys differ: only on the page %s, only in lpc %s"
                                 % (where, sorted(set(want) - set(got)), sorted(set(got) - set(want))))
        for k in want:
            matches(want[k], got[k], "%s.%s" % (where, k))
        return
    if isinstance(want, list):
        if not isinstance(got, list) or len(want) != len(got):
            raise AssertionError("%s: want %r, got %r" % (where, want, got))
        for i, (w, g) in enumerate(zip(want, got)):
            matches(w, g, "%s[%d]" % (where, i))
        return
    if want != got or type(want) is not type(got):
        raise AssertionError("%s: want %r, got %r" % (where, want, got))


class Runner:
    def __init__(self):
        self.home = tempfile.mkdtemp(prefix="lpc-docs-agents-")
        self.cwd = os.path.join(self.home, "proj")
        os.makedirs(self.cwd)
        self.env = sandbox_env(self.home)

    def close(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def lpc(self, argv, stdin=None):
        p = subprocess.run(LPC + argv, cwd=self.cwd, env=self.env, input=stdin or "", capture_output=True,
                           text=True, encoding="utf-8", timeout=60)
        return p.returncode, p.stdout, p.stderr


def schema():
    r = Runner()
    try:
        rc, so, se = r.lpc(["agent-help", "--json"])
    finally:
        r.close()
    assert rc == 0, se
    return json.loads(so)


class Transcripts(unittest.TestCase):
    """The end-to-end part: the page's transcripts against the real commands."""

    @classmethod
    def setUpClass(cls):
        cls.runner = Runner()
        cls.results = []
        for cmd, stdin, want, code in transcripts(page()):
            words = shlex.split(cmd)
            assert words[0] == "lpc", cmd
            if want is None:
                continue
            rc, so, se = cls.runner.lpc(words[1:], stdin)
            cls.results.append((cmd, want, code, rc, so, se))

    @classmethod
    def tearDownClass(cls):
        cls.runner.close()

    def test_there_are_transcripts(self):
        self.assertGreaterEqual(len(self.results), 12)
        codes = {c for _cmd, _w, c, _rc, _so, _se in self.results}
        for c in (0, 2, 3, 4, 5, 6):                           # ok, usage, sign-in, API down, confirm, not found
            self.assertIn(c, codes)

    def test_exit_codes(self):
        for cmd, _want, code, rc, _so, se in self.results:
            with self.subTest(cmd=cmd):
                self.assertEqual(rc, code, se[-500:])

    def test_stdout_is_one_json_object(self):
        for cmd, _want, _code, _rc, so, _se in self.results:
            with self.subTest(cmd=cmd):
                self.assertEqual(len(so.strip().splitlines()), 1, so)
                self.assertIsInstance(json.loads(so), dict)

    def test_json_contract(self):
        for cmd, _want, _code, rc, so, _se in self.results:
            d = json.loads(so)
            with self.subTest(cmd=cmd):
                self.assertEqual(d["ok"], rc == 0)
                self.assertEqual(d["exit_code"], rc)
                self.assertEqual(d["command"], shlex.split(cmd.split(" | ")[-1])[1])
                if rc:
                    self.assertEqual(d["error"]["code"], out.NAME[rc])
                    self.assertTrue(d["error"]["message"])
                    self.assertTrue(d["error"].get("hint"))

    def test_output_matches_the_page(self):
        for cmd, want, _code, _rc, so, _se in self.results:
            with self.subTest(cmd=cmd):
                matches(want, json.loads(so))

    def test_api_down_is_said_plainly(self):
        login = [json.loads(so) for cmd, _w, _c, _rc, so, _se in self.results if cmd.startswith("lpc login")]
        self.assertTrue(login)
        self.assertIn("not answering", login[0]["error"]["message"])
        self.assertIn("own keys", login[0]["error"]["message"])


class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = page()
        cls.schema = schema()

    def test_title(self):
        self.assertTrue(self.text.startswith("# lpc for coding agents\n"))

    def test_no_dashes_secrets_or_home_paths(self):
        self.assertNotIn("\u2014", self.text)
        self.assertNotIn("\u2013", self.text)
        self.assertIsNone(SECRETISH.search(self.text))
        for bad in ("/Users/", "/home/", "C:\\Users"):
            self.assertNotIn(bad, self.text)

    def test_fences_name_a_language(self):
        opens = re.findall(r"^```(\S*)\n(?:.*?)^```\s*$", self.text, flags=re.M | re.S)
        self.assertTrue(opens)
        for lang in opens:
            self.assertIn(lang, ("console", "python", "sh", "powershell"))

    def test_exit_table_is_lpcs(self):
        section = self.text.split("## Exit codes\n", 1)[1].split("\n## ", 1)[0]
        rows = re.findall(r"^\|\s*(\d+)\s*\|\s*`([a-z_]+)`\s*\|", section, flags=re.M)
        self.assertEqual([(int(c), n) for c, n in rows], [(e["code"], e["name"]) for e in self.schema["exit_codes"]])

    def test_commands_are_real(self):
        cmds = self.schema["commands"]
        named = set(re.findall(r"`lpc ([a-z][a-z-]*)", self.text))
        named |= {shlex.split(c.split(" | ")[-1])[1] for c, _s, _w, _x in transcripts(self.text)}
        self.assertTrue(named)
        for name in named:
            with self.subTest(name=name):
                self.assertIn(name, cmds)

    def test_flags_are_real(self):
        """Every --flag written next to `lpc NAME` on the page is a global flag or in that command's spec."""
        glob = {g["flag"] for g in self.schema["global_flags"]} | {"-y", "--help"}   # every command takes --help
        for m in re.finditer(r"lpc ([a-z][a-z-]*)((?: [^`\n|]*)?)", self.text):
            name, rest = m.group(1), m.group(2)
            if name not in self.schema["commands"]:
                continue
            spec = self.schema["commands"][name]
            known = json.dumps(spec)
            for flag in re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", rest):
                if flag == "--port-typo":                     # the wrong call on purpose
                    continue
                with self.subTest(cmd=name, flag=flag):
                    self.assertTrue(flag in glob or flag in known, "%s not in lpc %s" % (flag, name))

    def test_shown_exit_codes_are_in_the_specs(self):
        for cmd, _stdin, _want, code in transcripts(self.text):
            if code is None:
                continue
            name = shlex.split(cmd.split(" | ")[-1])[1]
            with self.subTest(cmd=cmd):
                self.assertIn(out.NAME[code], self.schema["commands"][name]["exits"])

    def test_env_table(self):
        section = self.text.split("## Environment switches\n", 1)[1].split("\n## ", 1)[0]
        names = re.findall(r"^\|\s*`([A-Z_]+)(?:=1)?`", section, flags=re.M)
        self.assertTrue(names)
        for n in names:
            with self.subTest(var=n):
                self.assertIn(n, self.schema["env"])

    def test_relative_links_resolve(self):
        for target in re.findall(r"\]\(([^)#]+)\)", self.text):
            if "://" in target:
                continue
            with self.subTest(link=target):
                self.assertTrue(os.path.exists(os.path.normpath(os.path.join(os.path.dirname(PAGE), target))))


class Snippets(unittest.TestCase):
    def setUp(self):
        self.runner = Runner()

    def tearDown(self):
        self.runner.close()

    def test_python_snippet_runs(self):
        code = fences(page(), "python")
        self.assertEqual(len(code), 1)
        src = code[0].replace('LPC = ["lpc"]', "LPC = %r" % LPC)
        self.assertIn("LPC = %r" % LPC, src)
        path = os.path.join(self.runner.home, "snippet.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(src)
        p = subprocess.run([sys.executable, path], cwd=self.runner.cwd, env=self.runner.env, capture_output=True,
                           text=True, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no LogicPacks account here: lpc login", p.stdout)

    def _shim(self):
        """A folder with an `lpc` that runs the router (what the console script does)."""
        d = os.path.join(self.runner.home, "bin")
        os.makedirs(d, exist_ok=True)
        if os.name == "nt":
            with open(os.path.join(d, "lpc.cmd"), "w", encoding="utf-8") as f:
                f.write('@"%s" -m lp.lpc.main %%*\r\n' % sys.executable)
        else:
            path = os.path.join(d, "lpc")
            with open(path, "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\nexec %s -m lp.lpc.main "$@"\n' % shlex.quote(sys.executable))
            os.chmod(path, 0o755)
        env = dict(self.runner.env, PATH=d + os.pathsep + os.environ.get("PATH", ""))
        return env

    @unittest.skipIf(os.name == "nt" or not shutil.which("sh"), "needs a POSIX sh")
    def test_sh_snippet_runs(self):
        # the runnable sh snippet is the one under "Calling lpc from a script" (recipes elsewhere rent, so they are not run)
        code = fences(page().split("## Calling lpc from a script\n", 1)[1].split("\n## ", 1)[0], "sh")
        self.assertEqual(len(code), 1)
        p = subprocess.run(["sh", "-c", code[0]], cwd=self.runner.cwd, env=self._shim(), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("not signed in: own keys only", p.stderr)

    @unittest.skipIf(not (shutil.which("pwsh") or shutil.which("powershell")), "needs PowerShell")
    def test_powershell_snippet_runs(self):
        code = fences(page(), "powershell")
        self.assertEqual(len(code), 1)
        ps = shutil.which("pwsh") or shutil.which("powershell")
        p = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", code[0]], cwd=self.runner.cwd,
                           env=self._shim(), capture_output=True, text=True, timeout=120)
        self.assertIn("not signed in: own keys only", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
