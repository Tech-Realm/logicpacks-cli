"""lp/lpc/preflight.py: a bad command line for hub, code, creative, mail, share or gpu fails (exit 2, a usage line on stderr,
one JSON error with --json) before any server, tunnel or rental starts and before any lock/state file is written.

End-to-end part: the real `python -m lp.lpc.main` in a subprocess, with its own LP_HOME and HOME, and fake lpws / m70 / lpmail
/ cloudflared binaries that leave a marker file the moment anything runs them. A control run (`lpc code DIR`) shows the same
detectors do see a start.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE = os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_lpws.py")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lp.lpc import out, preflight, spec  # noqa: E402

IS_WIN = os.name == "nt"
STRICT = ("hub", "code", "creative", "mail", "share", "gpu")


class TestProblem(unittest.TestCase):
    """What the preflight accepts and refuses, from each command's SPEC."""

    GOOD = {
        "hub": [[], ["."], [".", "--kind", "code"], ["--kind=creative"]],
        "code": [[], ["."], ["some dir"]],
        "mail": [[], ["."], ["open"], ["open", "."], ["send", "--to", "a@b.c", "--dry-run"], ["ls", "--folder", "INBOX"],
                 ["add", "--password-stdin"], ["search", "x", "--local"], ["--account", "me@x.y"],
                 ["summarize", "--limit", "5"], ["summarize", "123"], ["summarise", "--query", "x", "--uids", "1,2"],
                 ["presets"], ["presets", "--json-extra"]],
        "share": [["."], [".", "--domain", "app.example.com", "--role", "viewer", "--name", "Ali"], ["--stop"], ["--people"],
                  ["--approve", "p1"], ["--kick", "p1"], ["--invite", "developer"]],
        "gpu": [["RTX4090"], ["any", "--max-price", "0.5", "--hours", "2", "--idle", "10", "--image", "cuda", "--open",
                              "--keep", "--provider", "vast", "--disk", "40"],
                ["--no-idle-stop"], ["RTX4090", "--", "nvidia-smi", "--weird-remote-flag"], ["ls", "--all"],
                ["stop", "--all"], ["ssh", "gpu-1", "--ask-stop"], ["prices", "A100"], ["connect", "vast"],
                ["list", "--all"], ["offers", "A100"], ["offers", "A100", "--provider", "vast"], ["help", "x"],
                ["RTX4090", "--max", "0.5"], ["RTX4090", "--max=0.5"], ["--prov", "vast"]],
        "creative": [["."], [".", "--port", "8123"], ["--status"], ["--stop", "."], ["--port=9000"], [".", "--po", "8123"]],
    }
    BAD = {
        "hub": [["--bogus"], [".", "--bogus"], [".", "extra"], ["--kind"]],
        "code": [["--bogus"], [".", "--bogus"], ["a", "b"], [".", "--port", "1"]],
        "creative": [["--bogus"], ["--port"], ["--port", "abc"], ["--status=1"], [".", "x"]],
        "mail": [["--bogus"], [".", "--bogus"], ["open", ".", "--bogus"], ["open", "a", "b"]],
        "share": [["--bogus"], [".", "--bogus"], ["--domain"], ["--stop=yes"], ["a", "b"]],
        "gpu": [["--bogus"], ["RTX4090", "--bogus"], ["--max-price", "cheap"], ["--idle", "1.5x"], ["a", "b"],
                ["--hours"], ["RTX4090", "--max", "cheap"]],
    }

    def test_good_lines_pass(self):
        for name, lines in self.GOOD.items():
            for argv in lines:
                self.assertIsNone(preflight.problem(name, argv), "lpc %s %s" % (name, " ".join(argv)))

    def test_bad_lines_are_refused(self):
        for name, lines in self.BAD.items():
            for argv in lines:
                self.assertIsNotNone(preflight.problem(name, argv), "lpc %s %s" % (name, " ".join(argv)))

    def test_help_and_other_commands_pass_through(self):
        for name in STRICT:
            self.assertIsNone(preflight.problem(name, ["--help"]))
            self.assertIsNone(preflight.problem(name, [".", "-h"]))
        for name in ("gen", "note", "spaces", "doctor", "stop"):
            self.assertIsNone(preflight.problem(name, ["--bogus"]), name)
            self.assertEqual(preflight.guard(name, len, [])[1], len, name)

    def test_secret_words_are_not_echoed(self):
        key = "sk-" + "proj" + "Zq8Wx2Lm5Nb7Vc3Kd9Fg1Hj4"
        self.assertNotIn(key, preflight.problem("code", [".", "--key=" + key]))
        self.assertNotIn(key, preflight.problem("code", [".", key]))

    def test_messages(self):
        self.assertEqual(preflight.problem("hub", [".", "--bogus"]), "unknown option --bogus")
        self.assertEqual(preflight.problem("creative", ["--port"]), "--port needs a value (--port N)")
        self.assertEqual(preflight.problem("code", ["a", "b"]), "unexpected argument b")
        self.assertEqual(preflight.problem("gpu", ["list", "--all", "--json-x"]), None)
        self.assertEqual(preflight.problem("mail", ["summarize", "--limit", "5"]), None)
        # a prefix only counts for the argparse commands, and only when it is unique
        self.assertEqual(preflight.problem("hub", [".", "--ki", "code"]), "unknown option --ki")
        self.assertEqual(preflight.problem("creative", ["--st"]), "ambiguous option --st (--status, --stop)")

    def test_every_strict_spec_takes_one_positional(self):
        # the fast path (no spec loaded for `lpc code .`) relies on it
        for name in STRICT:
            s = spec.get(name)
            self.assertIsNotNone(s, name)
            self.assertGreaterEqual(len(s.get("args") or []), 1, name)

    def test_command_parsers_do_not_accept_more_than_the_preflight(self):
        """Drift guard: every option the commands' own argparse parsers take is accepted by the preflight."""
        from lp.gpurent import cli as gcli
        from lp.lpc import cmd_creative, share
        globs = {f for f, _h in out.GLOBAL_FLAGS} | {"-y", "-h", "--help"}
        for name, parser in (("creative", cmd_creative._parser()), ("share", share._parser()), ("gpu", gcli._p_start())):
            for act in parser._actions:
                for flag in act.option_strings:
                    if flag in globs:
                        continue
                    argv = [flag] if act.nargs == 0 else [flag, "1"]
                    self.assertIsNone(preflight.problem(name, argv), "lpc %s %s" % (name, " ".join(argv)))

    def test_dispatch_words_pass_through(self):
        """Drift guard: every subcommand word the commands dispatch on (not only their SPEC subcommands) hands over."""
        import ast
        import inspect
        from lp.gpurent import cli as gcli
        from lp.lpc import cmd_mail
        tail = ["--anything", "x", "y", "z"]
        for w in gcli.SUBS:
            self.assertIsNone(preflight.problem("gpu", [w] + tail), "lpc gpu %s" % w)
        words = set()
        for node in ast.walk(ast.parse(inspect.getsource(cmd_mail.run))):
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "sub":
                for c in node.comparators:
                    for k in ast.walk(c):
                        if isinstance(k, ast.Constant) and isinstance(k.value, str):
                            words.add(k.value)
        self.assertIn("summarize", words)           # the scan itself works
        for w in sorted(words):
            self.assertIsNone(preflight.problem("mail", [w] + tail), "lpc mail %s" % w)

    def test_hub_and_code_options_pass(self):
        """Drift guard for the non-argparse commands: every --flag cmd_hub.run / folder.parse compares is accepted."""
        import ast
        import inspect
        from lp.lpc import cmd_hub, folder
        globs = {f for f, _h in out.GLOBAL_FLAGS}
        for name, fns in (("hub", (cmd_hub.run, folder.parse)), ("code", (folder.parse,))):
            flags = set()
            for fn in fns:
                for node in ast.walk(ast.parse(inspect.getsource(fn))):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("--") \
                            and len(node.value) > 2 and " " not in node.value:
                        flags.add(node.value)
            for flag in sorted(flags - globs):
                self.assertIsNone(preflight.problem(name, [".", flag, "x"] if flag == "--kind" else [".", flag]),
                                  "lpc %s %s" % (name, flag))

    def test_fast_path_imports_nothing_heavy(self):
        code = ("import sys; from lp.lpc import preflight; assert preflight.problem('code', ['.']) is None; "
                "print(sorted(m for m in sys.modules if m.startswith('lp.')))")
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                           env=dict(os.environ, PYTHONPATH=ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.replace("'", '"')), ["lp.lpc", "lp.lpc.preflight"])


def _fake(path, marker_dir, tail):
    with open(path, "w") as f:
        f.write('#!/bin/sh\nmkdir -p "%s"\necho "$0 $*" > "%s/$(basename "$0").$$"\n%s\n' % (marker_dir, marker_dir, tail))
    os.chmod(path, 0o755)


def _files_under(d):
    got = []
    for base, _dirs, files in os.walk(d):
        got += [os.path.join(base, f) for f in files]
    return got


@unittest.skipIf(IS_WIN, "fake binaries are shell scripts")
class TestBogusFlagEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-pf-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lphome = os.path.join(self.tmp, "lphome")
        self.userhome = os.path.join(self.tmp, "userhome")
        self.markers = os.path.join(self.tmp, "ran")
        self.proj = os.path.join(self.tmp, "my project")
        bindir = os.path.join(self.tmp, "bin")
        for d in (self.userhome, self.proj, bindir):
            os.makedirs(d)
        _fake(os.path.join(bindir, "lpws"), self.markers, 'exec "%s" "%s" "$@"' % (sys.executable, FAKE))
        for n in ("m70", "lpmail", "cloudflared"):
            _fake(os.path.join(bindir, n), self.markers, "sleep 30")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LPMAIL_")) and k != "LOGICPACKS_API_KEY"}
        env.update(LP_HOME=self.lphome, HOME=self.userhome, USERPROFILE=self.userhome, PYTHONPATH=ROOT, LPC_API_OFF="1",
                   LPC_BIN_DIR=bindir, LPMAIL_BIN=os.path.join(bindir, "lpmail"),
                   LPC_CLOUDFLARED=os.path.join(bindir, "cloudflared"), LPC_NO_BROWSER="1",
                   LPC_MANIFEST_URL="file://" + os.path.join(self.tmp, "no-release", "manifest.json"))
        self.env = env
        self.before = {pid for pid, _c in self.my_processes()}

    def lpc(self, args, timeout=30):
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + args, cwd=self.proj, env=self.env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            o, e = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            o, e = p.communicate()
            self.fail("lpc %s hung: %r" % (" ".join(args), e[-400:]))
        return p.returncode, o.decode(), e.decode()

    def my_processes(self):
        """Live processes that are my descendants or mention my temp folder (a detached server is reparented, so both),
        leaving out the ones there before this test (other tests in the same run) and zombies."""
        r = subprocess.run(["ps", "-axo", "pid=,ppid=,stat=,command="], capture_output=True, text=True)
        rows = []
        for ln in r.stdout.splitlines():
            parts = ln.split(None, 3)
            if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit() and not parts[2].startswith("Z"):
                rows.append((int(parts[0]), int(parts[1]), parts[3]))
        kids, mine = {os.getpid()}, []
        changed = True
        while changed:
            changed = False
            for pid, ppid, cmd in rows:
                if ppid in kids and pid not in kids:
                    kids.add(pid)
                    changed = True
        for pid, ppid, cmd in rows:
            if pid in getattr(self, "before", ()):
                continue
            if (pid in kids and pid != os.getpid() and not cmd.startswith("ps ")) or self.tmp in cmd:
                mine.append((pid, cmd))
        return mine

    def assert_nothing_started(self, where):
        self.assertFalse(os.path.isdir(self.markers) and os.listdir(self.markers),
                         "%s: a binary ran: %r" % (where, os.path.isdir(self.markers) and os.listdir(self.markers)))
        self.assertEqual(_files_under(self.lphome), [], "%s: LP_HOME got files" % where)
        self.assertEqual(_files_under(os.path.join(self.userhome, ".logicpacks")), [], "%s: ~/.logicpacks got files" % where)
        self.assertEqual(self.my_processes(), [], "%s: processes left" % where)
        self.assertEqual(os.listdir(self.proj), [], "%s: the project folder (the cwd) got files" % where)

    CASES = {
        "hub": [".", "--bogus"],          # `lpc . --bogus` (the router's folder form); cwd is the temp project, not the repo
        "code": ["code", "{proj}", "--bogus"],
        "creative": ["creative", "{proj}", "--bogus"],
        "mail": ["mail", "{proj}", "--bogus"],
        "share": ["share", "{proj}", "--bogus"],
        "gpu": ["gpu", "RTX4090", "--bogus"],
    }

    def argv(self, name):
        return [a.replace("{proj}", self.proj) for a in self.CASES[name]]

    def test_unknown_flag_people(self):
        for name in STRICT:
            argv = self.argv(name)
            if name == "hub":
                argv = [self.proj, "--bogus"]
            rc, o, e = self.lpc(argv)
            where = "lpc %s" % " ".join(argv)
            self.assertEqual(rc, 2, "%s: %s" % (where, e))
            lines = e.splitlines()
            self.assertTrue(any(ln.startswith("usage: lpc") for ln in lines), "%s: no usage line: %r" % (where, e))
            self.assertIn("unknown option --bogus", e, where)
            self.assertNotIn("Traceback", e, where)
            self.assertEqual(o.strip(), "", where)
            self.assert_nothing_started(where)

    def test_unknown_flag_json(self):
        for name in STRICT:
            for argv in (self.argv(name) + ["--json"], ["--json"] + self.argv(name)):
                rc, o, e = self.lpc(argv)
                where = "lpc %s" % " ".join(argv)
                self.assertEqual(rc, 2, "%s: %s" % (where, e))
                lines = [x for x in o.splitlines() if x.strip()]
                self.assertEqual(len(lines), 1, "%s: stdout %r" % (where, o))
                obj = json.loads(lines[0])
                self.assertEqual(obj["ok"], False, where)
                self.assertEqual(obj["exit_code"], 2, where)
                self.assertEqual(obj["command"], name, where)
                self.assertEqual(obj["error"]["code"], "usage", where)
                self.assertEqual(obj["error"]["message"], "unknown option --bogus", where)
                self.assertTrue(any(ln.startswith("usage: lpc") for ln in e.splitlines()), "%s: no usage line: %r" % (where, e))
                self.assert_nothing_started(where)

    def test_the_folder_form_dot(self):
        # literally `lpc . --bogus`, run from inside the project folder
        p = subprocess.run([sys.executable, "-m", "lp.lpc.main", ".", "--bogus", "--json"], cwd=self.proj, env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(json.loads(p.stdout)["command"], "hub")
        self.assertIn("usage: lpc [DIR]", p.stderr)
        self.assert_nothing_started("lpc . --bogus (cwd)")
        self.assertEqual(os.listdir(self.proj), [], "the project folder got files (pack init ran)")

    def test_bad_values_and_extra_words(self):
        for argv in (["creative", self.proj, "--port"], ["creative", self.proj, "--port", "abc"],
                     ["gpu", "RTX4090", "--max-price", "cheap"], ["code", self.proj, "second"], ["share", self.proj, "--stop=1"]):
            rc, o, e = self.lpc(argv + ["--json"])
            where = "lpc %s" % " ".join(argv)
            self.assertEqual(rc, 2, "%s: %s" % (where, e))
            self.assertEqual(json.loads(o)["error"]["code"], "usage", where)
            self.assert_nothing_started(where)

    def test_control_a_good_line_does_start(self):
        """The detectors are real: a valid `lpc code DIR` runs the fake lpws, writes state and leaves a server."""
        rc, o, e = self.lpc(["code", self.proj, "--json"])
        self.assertEqual(rc, 0, e)
        self.addCleanup(self.lpc, ["stop", "--all"])
        obj = json.loads(o)
        self.assertTrue(obj["ok"])
        self.assertTrue(os.listdir(self.markers))
        self.assertTrue(_files_under(self.lphome))
        self.assertTrue(any(str(obj["pid"]) == str(pid) for pid, _c in self.my_processes()), self.my_processes())
        rc, o, e = self.lpc(["stop", "--all", "--json"])
        self.assertEqual(rc, 0, e)
        deadline = time.time() + 5
        while time.time() < deadline and self.my_processes():
            time.sleep(0.05)
        self.assertEqual(self.my_processes(), [])


if __name__ == "__main__":
    unittest.main()
