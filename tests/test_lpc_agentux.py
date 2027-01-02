"""lpc for coding agents (M14b): lp/lpc/out.py conventions, lpc agent-help, llms.txt.

  * every registered command accepts --json (before or after the command) and prints exactly one JSON object;
  * nothing prompts when stdin is not a TTY: a confirm exits 5 (needs_confirm), --yes passes it;
  * exit codes match the documented table (out.EXIT) in real scenarios;
  * agent-help / llms.txt / the AGENTS.md snippet cover every registered command and are not stale.
"""
import contextlib
import hashlib
import io
import json
import os
import socket
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE = os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_lpws.py")
IS_WIN = sys.platform.startswith("win")
if ROOT not in sys.path:        # runs alone too (pytest tests/test_lpc_agentux.py), not only after a module that adds it
    sys.path.insert(0, ROOT)

from lp.lpc import binaries, cmd_agent_help, main as lpcmain, out, spec  # noqa: E402

REWRITE = "run `python -m lp.lpc.cmd_agent_help --write` and commit lp/lpc/llms.txt and lp/lpc/AGENTS-snippet.md"


class Home(unittest.TestCase):
    """Own LP_HOME, no LPC_* from outside, API off, no browser."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-ax-")
        self.home = os.path.join(self.tmp, "home")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k != "LOGICPACKS_API_KEY"}
        env.update(LP_HOME=self.home, LPC_API_OFF="1")
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # in-process commands without a folder act on the cwd: run them in a temp folder, never in the checkout
        here = os.getcwd()
        os.makedirs(os.path.join(self.tmp, "inproc-cwd"))
        os.chdir(os.path.join(self.tmp, "inproc-cwd"))
        self.addCleanup(os.chdir, here)

    def run_main(self, argv, stdin=None):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e), \
                mock.patch.object(sys, "stdin", stdin if stdin is not None else io.StringIO("")):
            rc = lpcmain.main(argv)
        return rc, o.getvalue(), e.getvalue()


def _one_json(testcase, stdout, where):
    lines = [x for x in stdout.splitlines() if x.strip()]
    testcase.assertEqual(len(lines), 1, "%s: stdout must be exactly one JSON line, got %r" % (where, stdout[:800]))
    obj = json.loads(lines[0])
    testcase.assertIsInstance(obj, dict, where)
    testcase.assertIsInstance(obj.get("ok"), bool, where)
    return obj


def _check_shape(testcase, obj, rc, where):
    if obj["ok"]:
        testcase.assertEqual(rc, 0, where)
    else:
        testcase.assertNotEqual(rc, 0, where)
        err = obj.get("error")
        testcase.assertIsInstance(err, dict, where)
        testcase.assertIn(err.get("code"), out.CODE, where)
        testcase.assertEqual(out.CODE[err["code"]], rc, "%s: error.code %s vs exit %d" % (where, err["code"], rc))
        testcase.assertTrue(err.get("message"), where)
        testcase.assertEqual(obj.get("exit_code"), rc, where)


class TestOut(Home):
    def test_table_is_fixed(self):
        # documented numbers: never renumber (agents and llms.txt depend on them)
        want = {"ok": 0, "error": 1, "usage": 2, "not_signed_in": 3, "api_unavailable": 4, "needs_confirm": 5,
                "not_found": 6, "limit": 7, "conflict": 8, "missing_dependency": 9, "unsupported": 10, "timeout": 11,
                "network": 12, "forbidden": 13, "name_clash": 14, "interrupted": 130, "terminated": 143}
        self.assertEqual(out.CODE, want)
        self.assertEqual(len(set(out.CODE.values())), len(out.CODE))

    def test_emit_now_writes_before_the_command_ends(self):
        os.environ["LPC_JSON"] = "1"
        real = io.StringIO()
        seen = {}

        def long_running(argv):
            self.assertTrue(out.emit_now({"url": "https://x-lpc.example"}))
            seen["early"] = real.getvalue()                  # already out while the command still runs
            print("late noise")
            return 0
        with mock.patch.object(sys, "stdout", real), mock.patch.object(sys, "stderr", io.StringIO()):
            rc = out.run("share", long_running, [])
        self.assertEqual(rc, 0)
        self.assertIn('"url":"https://x-lpc.example"', seen["early"])
        lines = [x for x in real.getvalue().splitlines() if x.strip()]
        self.assertEqual(len(lines), 1)                      # still exactly one JSON object on stdout
        self.assertEqual(json.loads(lines[0])["command"], "share")
        self.assertFalse(out.emit_now({"again": 1}))         # outside out.run: the caller prints for people

    def test_strip_globals(self):
        rest = out.strip_globals(["code", "--json", ".", "-y", "--no-open", "--no-input", "--", "--json"])
        self.assertEqual(rest, ["code", ".", "--", "--json"])
        self.assertTrue(out.json_mode() and out.yes() and out.no_open())
        self.assertEqual(os.environ["LPC_NO_INPUT"], "1")
        self.assertEqual(os.environ["LPC_NO_BROWSER"], "1")

    def test_env_off_values(self):
        for v in ("", "0", "false", "no", "off"):
            os.environ["LPC_JSON"] = v
            self.assertFalse(out.json_mode(), v)
        os.environ["LPC_JSON"] = "1"
        self.assertTrue(out.json_mode())

    def test_fail_codes(self):
        with self.assertRaises(ValueError):
            out.Fail("nope", "x")
        for name, code in out.CODE.items():
            if name == "ok":
                continue
            f = out.Fail(name, "m", hint="h")
            self.assertEqual(f.exit_code, code)
            os.environ.pop("LPC_JSON", None)
            e = io.StringIO()
            with contextlib.redirect_stderr(e):
                rc = out.run("t", lambda a: (_ for _ in ()).throw(f), [])
            self.assertEqual(rc, code, name)
            self.assertIn("lpc t: m", e.getvalue())
            self.assertIn("hint: h", e.getvalue())
            os.environ["LPC_JSON"] = "1"
            o = io.StringIO()
            with contextlib.redirect_stdout(o), contextlib.redirect_stderr(io.StringIO()):
                rc = out.run("t", lambda a: (_ for _ in ()).throw(f), [])
            obj = _one_json(self, o.getvalue(), name)
            self.assertEqual(obj["error"], {"code": name, "message": "m", "hint": "h"})
            _check_shape(self, obj, rc, name)

    def _json_run(self, fn):
        os.environ["LPC_JSON"] = "1"
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            rc = out.run("t", fn, [])
        return rc, _one_json(self, o.getvalue(), "t"), e.getvalue()

    def test_json_normalizes_plain_text(self):
        rc, obj, err = self._json_run(lambda a: print("stopped code /x") or 0)
        self.assertEqual((rc, obj["ok"], obj["text"]), (0, True, "stopped code /x"))
        self.assertIn("stopped code /x", err)      # human text goes to stderr

    def test_json_failure_takes_last_stderr_line(self):
        def f(a):
            sys.stderr.write("lpc t: the thing broke\n")
            return 9
        rc, obj, _ = self._json_run(f)
        self.assertEqual(rc, 9)
        self.assertEqual(obj["error"], {"code": "missing_dependency", "message": "the thing broke"})

    def test_json_string_error_becomes_the_shape(self):
        rc, obj, _ = self._json_run(lambda a: print('{"ok": false, "error": "api_offline", "message": "down"}') or 4)
        self.assertEqual(obj["error"], {"code": "api_unavailable", "message": "down", "detail": "api_offline"})
        self.assertNotIn("message", obj)

    def test_pass_globals(self):
        seen = []
        mod = types.ModuleType("lp.lpc.cmd_zzparse")
        mod.PASS_GLOBALS = ("--json", "--yes")
        mod.run = lambda argv: seen.append(argv) or 0
        with mock.patch.dict(sys.modules, {"lp.lpc.cmd_zzparse": mod}), \
                mock.patch.object(lpcmain, "COMMANDS", lpcmain.COMMANDS + ("zzparse",)):
            self.run_main(["--json", "zzparse", "x", "--no-open", "--", "y"])
            os.environ.pop("LPC_JSON")
            os.environ["LPC_YES"] = "1"
            self.run_main(["zzparse"])
        self.assertEqual(seen, [["x", "--json", "--", "y"], ["--yes"]])

    def test_json_last_object_wins_and_list_wrapped(self):
        rc, obj, err = self._json_run(lambda a: print('{"progress": 1}\n{"done": true}') or 0)
        self.assertTrue(obj["done"])
        self.assertIn("progress", err)
        rc, obj, _ = self._json_run(lambda a: print("[1, 2]") or 0)
        self.assertEqual(obj["result"], [1, 2])

    def test_json_exception_and_exit(self):
        rc, obj, _ = self._json_run(lambda a: 1 / 0)
        self.assertEqual((rc, obj["error"]["code"]), (1, "error"))
        self.assertIn("ZeroDivisionError", obj["error"]["message"])

        def bye(a):
            raise SystemExit(2)
        rc, obj, _ = self._json_run(bye)
        self.assertEqual((rc, obj["error"]["code"]), (2, "usage"))

        def ctrlc(a):
            raise KeyboardInterrupt
        rc, obj, _ = self._json_run(ctrlc)
        self.assertEqual((rc, obj["error"]["code"]), (130, "interrupted"))

    def test_emit(self):
        rc, obj, _ = self._json_run(lambda a: out.emit({"url": "u"}))
        self.assertEqual(obj, {"ok": True, "url": "u", "command": "t", "exit_code": 0})
        os.environ.pop("LPC_JSON")
        o = io.StringIO()
        with contextlib.redirect_stdout(o):
            out.emit({"url": "u"}, human=lambda d: "link " + d["url"])
        self.assertEqual(o.getvalue(), "link u\n")

    def test_say_goes_to_stderr_in_json(self):
        rc, obj, err = self._json_run(lambda a: out.say("hello") or out.emit({"x": 1}))
        self.assertEqual(obj["x"], 1)
        self.assertIn("hello", err)


class _Tty(io.StringIO):
    def isatty(self):
        return True


class TestNoPromptWithoutTty(Home):
    """A command that confirms: exit 5 without a TTY (or with --no-input / --json), passes with --yes."""

    def setUp(self):
        super().setUp()
        mod = types.ModuleType("lp.lpc.cmd_zzrisky")
        self.asked = []

        def run(argv):
            if not out.confirm("rent a GPU at $0.40/h?"):
                out.say("not renting")
                return 0
            v = out.ask("which GPU?", flag="--gpu") if "--ask" in argv else "RTX4090"
            self.asked.append(v)
            out.emit({"rented": v})
            return 0
        mod.run = run
        sys.modules["lp.lpc.cmd_zzrisky"] = mod
        self.addCleanup(sys.modules.pop, "lp.lpc.cmd_zzrisky", None)
        p = mock.patch.object(lpcmain, "COMMANDS", lpcmain.COMMANDS + ("zzrisky",))
        p.start()
        self.addCleanup(p.stop)

    def test_not_a_tty_exits_5(self):
        rc, o, e = self.run_main(["zzrisky"])
        self.assertEqual(rc, 5)
        self.assertEqual(o, "")
        self.assertIn("needs a confirm", e)
        self.assertIn("--yes", e)
        self.assertNotIn("[y/N]", e)
        self.assertEqual(self.asked, [])

    def test_json_exits_5_with_error_shape(self):
        rc, o, e = self.run_main(["--json", "zzrisky"], stdin=_Tty("y\n"))     # --json never prompts, even on a TTY
        obj = _one_json(self, o, "zzrisky")
        self.assertEqual(rc, 5)
        self.assertEqual(obj["error"]["code"], "needs_confirm")
        self.assertIn("--yes", obj["error"]["hint"])
        self.assertNotIn("[y/N]", e)

    def test_no_input_on_a_tty_exits_5(self):
        rc, _, e = self.run_main(["zzrisky", "--no-input"], stdin=_Tty("y\n"))
        self.assertEqual(rc, 5)
        self.assertNotIn("[y/N]", e)

    def test_yes_passes(self):
        rc, o, _ = self.run_main(["zzrisky", "--yes", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(_one_json(self, o, "zzrisky")["rented"], "RTX4090")

    def test_ask_without_tty_names_the_flag(self):
        rc, o, _ = self.run_main(["zzrisky", "-y", "--ask", "--json"])
        obj = _one_json(self, o, "zzrisky")
        self.assertEqual((rc, obj["error"]["code"]), (5, "needs_confirm"))
        self.assertIn("--gpu", obj["error"]["hint"])

    def test_tty_prompts(self):
        rc, o, e = self.run_main(["zzrisky"], stdin=_Tty("y\n"))
        self.assertEqual(rc, 0)
        self.assertIn("[y/N]", e)
        rc, o, e = self.run_main(["zzrisky"], stdin=_Tty("\n"))
        self.assertEqual(rc, 0)
        self.assertIn("not renting", o)


def _fake_bin(d):
    os.makedirs(d, exist_ok=True)
    if IS_WIN:
        return None
    p = os.path.join(d, "lpws")
    with open(p, "w") as f:
        f.write('#!/bin/sh\nif [ "$1" = pair ]; then\n  st="$3"; mkdir -p "$st"\n'
                '  t=$(od -An -N24 -tx1 /dev/urandom | tr -d " \\n"); echo "$t" >> "$st/pairs"; echo "$t"; exit 0\nfi\n'
                'exec "%s" "%s" "$@"\n' % (sys.executable, FAKE))
    os.chmod(p, 0o755)
    return p


class TestEveryCommand(Home):
    """Every registered command, as a real `python -m lp.lpc.main` subprocess with stdin an open pipe nobody writes to
    (a prompt would hang there): one JSON object on stdout, the right shape, and no hang."""

    def setUp(self):
        super().setUp()
        self.proj = os.path.join(self.tmp, "my project")
        os.makedirs(self.proj)
        self.bindir = os.path.join(self.tmp, "bin")
        _fake_bin(self.bindir)
        # No internet from this suite: `lpc share` would fetch the real cloudflared (~40 MB; minutes on a slow link).
        # A proxy on a closed local port makes every outside download fail at once (plain words, exit 12 network).
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        proxy = "http://127.0.0.1:%d" % dead.getsockname()[1]
        dead.close()
        # A temp HOME keeps the person's gh/git/wrangler logins out of every command.
        fake_home = os.path.join(self.tmp, "user-home")
        os.makedirs(fake_home)
        import site
        self.env = dict(os.environ, LPC_BIN_DIR=self.bindir, PYTHONPATH=ROOT, HOME=fake_home, USERPROFILE=fake_home,
                        XDG_CONFIG_HOME=os.path.join(fake_home, ".config"), PYTHONUSERBASE=site.getuserbase(),
                        LPC_MANIFEST_URL="file://" + os.path.join(self.tmp, "no-release", "manifest.json"),
                        HTTPS_PROXY=proxy, https_proxy=proxy, HTTP_PROXY=proxy, http_proxy=proxy,
                        NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        # `lpc share` with no cloudflared downloads the real one from GitHub (~30 MB, up to 120 s) before it can fail or
        # print: the hang this suite saw. The fixture's quick-tunnel stand-in keeps the whole run offline.
        cf = os.path.join(self.bindir, "cloudflared")
        if not IS_WIN:
            with open(cf, "w") as f:
                f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, os.path.join(ROOT, "tests", "fixtures", "llms", "fake_cloudflared.py")))
            os.chmod(cf, 0o755)
            self.env["LPC_CLOUDFLARED"] = cf
        # No GitHub account of the person running the tests: `lpc push` in the every-command run made real empty private
        # repos (lpc-ax-<tmp name>) through a gh login or a GH_TOKEN in the environment. Tokens are dropped, gh gets an
        # empty config folder, and a stand-in gh first on PATH answers "not logged in" (exit 4), so push fails plainly.
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "CLOUDFLARE_API_TOKEN",
                  "CLOUDFLARE_ACCOUNT_ID", "LOGICPACKS_API_KEY"):
            self.env.pop(k, None)
        self.env["GH_CONFIG_DIR"] = os.path.join(fake_home, ".config", "gh")
        self.env["GIT_TERMINAL_PROMPT"] = "0"
        self.env["GH_PROMPT_DISABLED"] = "1"
        if not IS_WIN:
            nogh = os.path.join(self.tmp, "no-github")
            os.makedirs(nogh)
            with open(os.path.join(nogh, "gh"), "w") as f:
                f.write('#!/bin/sh\necho "You are not logged into any GitHub hosts. To log in, run: gh auth login" >&2\nexit 4\n')
            os.chmod(os.path.join(nogh, "gh"), 0o755)
            self.env["PATH"] = nogh + os.pathsep + self.env.get("PATH", "")
        self.addCleanup(lambda: self._lpc(["stop", "--all"]))

    def _lpc(self, args, env=None, timeout=40):
        # cwd: the test's own folder, never the checkout (`lpc init`, push, deploy and share act on "."; with cwd=ROOT
        # `lpc init` wrote AGENTS.md, CLAUDE.md, PACK.md, .logicpacks/ and a .gitignore block into the repo)
        p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + args, cwd=self.proj, env=env or self.env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            o, e = p.communicate(timeout=timeout)      # stdin stays an open, empty pipe until the end
        except subprocess.TimeoutExpired:
            p.kill()
            o, e = p.communicate()
            self.fail("lpc %s hung (waiting for input?) stderr=%r" % (" ".join(args), e[-500:]))
        return p.returncode, o.decode(), e.decode()

    def _args(self, name):
        if name in ("hub", "code", "creative", "init"):
            return [self.proj]
        if name == "stop":
            return ["--all"]
        return []

    def test_every_command_json_before_and_after(self):
        self.assertTrue(set(lpcmain.COMMANDS) >= {"code", "doctor", "stop", "agent-help"})
        for name in lpcmain.COMMANDS:
            for argv in ([name] + self._args(name) + ["--json"], ["--json", name] + self._args(name)):
                rc, o, e = self._lpc(argv)
                where = "lpc %s (rc %d, stderr %r)" % (" ".join(argv), rc, e[-300:])
                obj = _one_json(self, o, where)
                _check_shape(self, obj, rc, where)
                self.assertNotIn("[y/N]", e, where)
                self.assertNotIn("Traceback", e, where)
                if obj["ok"] and name not in ("hub",):
                    s = spec.get(name)
                    missing = [k for k in s["json"] if k not in obj]
                    self.assertEqual(missing, [], "%s: fields in spec.json but not in the output" % where)
        if "init" in lpcmain.COMMANDS:       # `lpc init` set up the temp cwd, not the checkout the tests run from
            self.assertTrue(os.path.isdir(os.path.join(self.proj, ".logicpacks")), os.listdir(self.proj))

    def test_init_and_share_never_touch_the_checkout(self):
        """`lpc init` (pack setup) and the other folder commands act on the test's own folder: the checkout gets no AGENTS.md,
        CLAUDE.md, PACK.md, .logicpacks/, .lp-backup/ or .gitignore block (1 Jan: cwd=ROOT wrote a pack into the repo)."""
        def snap():
            with open(os.path.join(ROOT, ".gitignore"), "rb") as f:
                return sorted(os.listdir(ROOT)), hashlib.sha256(f.read()).hexdigest()
        before = snap()
        for argv in (["init", "--json"], ["init"], ["share", "--json"]):
            self._lpc(argv + self._args(argv[0]))
        self.assertEqual(snap(), before)
        self.assertTrue(os.path.isdir(os.path.join(self.proj, ".logicpacks")), os.listdir(self.proj))

    def test_version_and_help_spellings_json(self):
        # e2e-swarm/bugs/lpc-json-json-output-version.md: `lpc version --json` printed plain text
        for argv in (["version", "--json"], ["--json", "version"], ["--version", "--json"], ["--json", "-V"],
                     ["--help", "--json"], ["help", "--json"]):
            rc, o, e = self._lpc(argv)
            obj = _one_json(self, o, argv)
            self.assertEqual((rc, obj["ok"]), (0, True), argv)
            self.assertTrue(obj.get("version") or obj.get("help"), argv)

    def test_every_command_without_json_does_not_prompt(self):
        for name in lpcmain.COMMANDS:
            rc, o, e = self._lpc([name] + self._args(name))
            where = "lpc %s (rc %d)" % (name, rc)
            self.assertIn(rc, out.NAME, where)
            self.assertNotIn("[y/N]", e, where)
            self.assertNotIn("Traceback", e, where)

    def test_env_json_works_like_the_flag(self):
        rc, o, _ = self._lpc(["version"], env=dict(self.env, LPC_JSON="1"))
        self.assertEqual(rc, 0)
        self.assertTrue(_one_json(self, o, "LPC_JSON version")["version"])

    @unittest.skipIf(IS_WIN, "fake lpws is a shell script")
    def test_code_json_end_to_end(self):
        rc, o, e = self._lpc(["code", self.proj, "--json", "--no-open"])
        obj = _one_json(self, o, e)
        self.assertEqual(rc, 0, e)
        self.assertFalse(obj["opened"])
        self.assertTrue(obj["url"].startswith("http://127.0.0.1:%d/" % obj["port"]))
        rc, o, _ = self._lpc(["--json", "stop", self.proj])
        stopped = _one_json(self, o, "stop")["stopped"]
        self.assertEqual([s["kind"] for s in stopped], ["code"])

    def test_update_json_with_a_local_release(self):
        rel = os.path.join(self.tmp, "rel")
        os.makedirs(rel)
        data = b"#!/bin/sh\necho fake\n"
        k = binaries.key("lpws")
        with open(os.path.join(rel, k), "wb") as f:
            f.write(data)
        with open(os.path.join(rel, "manifest.json"), "w") as f:
            json.dump({"schema": 1, "version": "9.9.9", "files": {
                k: {"url": k, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}}}, f)
        env = {k2: v for k2, v in self.env.items() if k2 != "LPC_BIN_DIR"}
        env["LPC_MANIFEST_URL"] = os.path.join(rel, "manifest.json")
        rc, o, e = self._lpc(["update", "--json"], env=env)
        obj = _one_json(self, o, e)
        self.assertEqual(rc, 0, e)
        self.assertEqual(obj["version"], "9.9.9")
        self.assertEqual([x["name"] for x in obj["files"]], ["lpws"])


class TestExitCodes(Home):
    """Real scenarios give the code the table says."""

    def test_usage(self):
        for argv in (["--bogus"], ["no-such-command-or-folder"], ["stop", "--zzz"], ["stop", "--kind"],
                     ["update", "--zzz"], ["doctor", "--zzz"], ["agent-help", "--zzz"], ["version", "extra"],
                     ["code", self.tmp, "--zzz"]):
            rc, o, e = self.run_main(argv + ["--json"])
            obj = _one_json(self, o, argv)
            self.assertEqual((rc, obj["error"]["code"]), (2, "usage"), argv)
            self.assertTrue(obj["error"].get("hint"), argv)

    def test_not_found(self):
        rc, o, _ = self.run_main(["code", os.path.join(self.tmp, "nope"), "--json"])
        self.assertEqual((rc, json.loads(o)["error"]["code"]), (6, "not_found"))

    def test_missing_binary(self):
        os.environ["LPC_BIN_DIR"] = os.path.join(self.tmp, "empty-bin")
        os.makedirs(os.environ["LPC_BIN_DIR"])
        rc, o, _ = self.run_main(["code", self.tmp, "--json"])
        self.assertEqual((rc, json.loads(o)["error"]["code"]), (9, "missing_dependency"))

    def test_not_in_this_build(self):
        for name in lpcmain.COMMANDS:
            if name == "version":
                continue
            mod = lpcmain._cmd(name)
            with open(mod.__file__, encoding="utf-8") as f:
                if "out.Fail(\"unsupported\"" not in f.read():
                    continue
            rc, o, _ = self.run_main([name, "--json"])
            self.assertEqual((rc, json.loads(o)["error"]["code"]), (10, "unsupported"), name)

    def test_spec_exits_are_known(self):
        for name in spec.registered():
            for e in spec.get(name)["exits"]:
                self.assertIn(e, out.CODE, "%s lists unknown exit %s" % (name, e))


class TestAgentHelp(Home):
    def test_every_registered_command_documented(self):
        missing = [n for n in lpcmain.COMMANDS if spec.get(n) is None]
        self.assertEqual(missing, [], "add a SPEC to lp/lpc/cmd_<name>.py (or lp/lpc/spec.py TABLE) for: %s" % missing)
        for n in lpcmain.COMMANDS:
            s = spec.get(n)
            for k in spec.REQUIRED_KEYS:
                self.assertTrue(k in s and s[k] is not None, "%s: spec lacks %s" % (n, k))
            self.assertIn("lpc", s["usage"], n)

    def test_text_covers_everything(self):
        rc, o, _ = self.run_main(["agent-help"])
        self.assertEqual(rc, 0)
        for n in lpcmain.COMMANDS:
            self.assertIn(spec.get(n)["usage"], o, n)
        for f, _h in out.GLOBAL_FLAGS:
            self.assertIn(f, o)
        for name, code in out.CODE.items():
            self.assertRegex(o, r"\n  %d\s+%s\s" % (code, name))
        # 25 commands incl. gpu, share, mail, keys own, credits (16.2 KB at 1.1.1); 1.1.2 adds spaces import, mail pick/picks,
        # deploy --preview, doctor --timeout/network, exits 14/143 (18.2 KB)
        self.assertLess(len(o), 19000, "agent-help should stay compact")

    def test_json_schema(self):
        rc, o, _ = self.run_main(["agent-help", "--json"])
        s = _one_json(self, o, "agent-help --json")
        self.assertEqual(rc, 0)
        self.assertEqual(s["schema"], "lpc-agent-help/1")
        self.assertEqual(sorted(s["commands"]), sorted(set(lpcmain.COMMANDS)))
        self.assertEqual({e["name"]: e["code"] for e in s["exit_codes"]}, out.CODE)
        self.assertEqual(set(s["error_shape"]["error"]), {"code", "message", "hint"})
        for n, c in s["commands"].items():
            self.assertNotEqual(c["summary"], "(not documented yet)", n)

    def test_help_mentions_agent_help(self):
        rc, o, _ = self.run_main(["--help"])
        self.assertIn("lpc agent-help", o)
        self.assertIn("--json", o)

    def test_shipped_llms_txt_is_current(self):
        with open(cmd_agent_help.LLMS_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), cmd_agent_help.llms(), "lp/lpc/llms.txt is stale: " + REWRITE)
        with open(cmd_agent_help.AGENTS_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), cmd_agent_help.agents_md(), "lp/lpc/AGENTS-snippet.md is stale: " + REWRITE)

    def test_llms_and_agents_cover_commands_and_codes(self):
        t = cmd_agent_help.llms()
        self.assertTrue(t.startswith("# lpc\n\n> "))
        for n in lpcmain.COMMANDS:
            self.assertIn(spec.get(n)["usage"], t, n)
        for name, code in out.CODE.items():
            self.assertIn("- %d `%s`" % (code, name), t)
        a = cmd_agent_help.agents_md()
        self.assertLess(len(a.splitlines()), 15, "the AGENTS.md snippet should stay short")
        for frag in ("0 ok", "2 usage", "3 not signed in", "5 needs confirm", "7 out of credits", "9 missing tool"):
            self.assertIn(frag, a)
        rc, o, _ = self.run_main(["agent-help", "--llms"])
        self.assertEqual(o, t)
        rc, o, _ = self.run_main(["agent-help", "--agents-md"])
        self.assertEqual(o, a)

    def test_module_spec_wins(self):
        mod = lpcmain._cmd("stop")
        with mock.patch.object(mod, "SPEC", {"summary": "custom stop"}, create=True):
            s = spec.get("stop")
        self.assertEqual(s["summary"], "custom stop")
        self.assertIn("usage", s)        # the rest still from TABLE

    def test_llms_shipped_in_package(self):
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "lp", "lpc", "llms.txt")))
        with open(os.path.join(ROOT, "pyproject.toml")) as f:
            t = f.read()
        self.assertIn('"*" = ["*", "**/*"]', t)       # package-data takes every file under lp/


if __name__ == "__main__":
    unittest.main()
