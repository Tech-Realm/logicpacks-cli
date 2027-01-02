"""lpc says lpc's commands: no user-facing `lp login` / `lp cloudflare login` on lpc paths, and the Cloudflare
"not connected" exit code is 9 (missing_dependency) however the connection is missing. Inventory: docs/dev/lpc-wording-fixes.md.

Unit tests call lp.lpc in-process; the E2E class runs `python -m lp.lpc.main` as a real command in its own LP_HOME / HOME
(file-backed vault, API off, no browser, no network, no account).
"""
import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
LPC_DIR = os.path.join(ROOT, "lp", "lpc")

from lp.lpc import conn, out  # noqa: E402
from lp.util import LpError  # noqa: E402

# the drift this file guards against: lp's sign-in commands said to an lpc user
LP_LOGIN = re.compile(r"(?<![\w./-])lp login\b(?! --handle)")
LP_CF_LOGIN = re.compile(r"(?<![\w./-])lp cloudflare login\b")
LP_KEYS_ADD = re.compile(r"(?<![\w./-])lp keys (?:own )?add\b")     # lpc has its own: lpc keys add <provider>


def drift(text):
    return [m.group(0) for rx in (LP_LOGIN, LP_CF_LOGIN, LP_KEYS_ADD) for m in rx.finditer(text or "")]


class Isolated(unittest.TestCase):
    """Own LP_HOME and HOME (so no real wrangler sign-in or vault is seen), API off, no LPC_* from outside."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="lpc-wd-")
        self.home = os.path.join(self.t, "home")
        self.user = os.path.join(self.t, "user")
        os.makedirs(self.user)
        drop = ("LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL", "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
                "LP_CLOUDFLARE_WRANGLER", "LP_WRANGLER", "XDG_CONFIG_HOME", "APPDATA")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k not in drop}
        env.update(LP_HOME=self.home, HOME=self.user, USERPROFILE=self.user, XDG_CONFIG_HOME=os.path.join(self.user, ".config"),
                   LP_MASTER_BACKEND="file", LPC_API_OFF="1", LPC_NO_BROWSER="1", LPC_NO_INPUT="1")
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.t, True)
        from lp import cflogin, vault
        vault._MASTERS.clear()
        vault._READS.clear()
        cflogin._WR = None
        conn.reset()
        self.addCleanup(conn.reset)

    def wrangler_record(self):
        """`lpc connect cloudflare` done once with the wrangler sign-in, which is gone now (signed out, or another home)."""
        conn._save_rec("cloudflare", {"how": "wrangler", "account": {"id": "acc-qa", "name": "QA Account"}, "since": 1})


class Words(unittest.TestCase):
    def test_lpc_words(self):
        cases = {
            "the sign-in code expired: run `lp login` again": "the sign-in code expired: run `lpc login` again",
            "Not signed in: run lp login (or set LOGICPACKS_API_KEY)": "Not signed in: run lpc login (or set LOGICPACKS_API_KEY)",
            "not signed in to Cloudflare: run `lp cloudflare login`": "not signed in to Cloudflare: run `lpc connect cloudflare`",
            "lp login --start": "lpc login --start",
            "lp login --handle <name>": "lp login --handle <name>",        # the pack-signing key: lpc has no twin
            "lpc login": "lpc login",
            "lpc connect cloudflare": "lpc connect cloudflare",
            "help lp logins": "help lp logins",
            "/usr/bin/lp login": "/usr/bin/lp login",
        }
        for src, want in cases.items():
            self.assertEqual(out.lpc_words(src), want, src)
        self.assertIsNone(out.lpc_words(None))
        self.assertEqual(out.lpc_words(""), "")

    def test_fail_says_lpc(self):
        f = out.Fail("error", "not signed in to Cloudflare: run `lp cloudflare login`", hint="lp login")
        self.assertEqual(f.message, "not signed in to Cloudflare: run `lpc connect cloudflare`")
        self.assertEqual(str(f), f.message)
        self.assertEqual(f.hint, "lpc login")
        self.assertIsNone(out.Fail("error", "x").hint)


class CfToken(Isolated):
    def test_no_connection_at_all_is_exit_9(self):
        with self.assertRaises(LpError) as e:
            conn.cf_token()
        self.assertEqual(e.exception.code, 9)
        self.assertIn("lpc connect cloudflare", str(e.exception))

    def test_wrangler_signed_out_is_exit_9_and_says_lpc(self):
        """Before: cflogin's LpError went out as is: exit 1 (error), 'run `lp cloudflare login`', and no hint."""
        self.wrangler_record()
        with self.assertRaises(LpError) as e:
            conn.cf_token()
        self.assertEqual(e.exception.code, 9)
        msg = str(e.exception)
        self.assertEqual(drift(msg), [], msg)
        self.assertIn("run `lpc connect cloudflare`", msg)
        self.assertIn("signed out or expired", msg)
        f = conn.fail_from(e.exception)
        self.assertEqual((f.code, f.exit_code, f.hint), ("missing_dependency", 9, "lpc connect cloudflare"))

    def test_wrangler_here_but_not_allowed_is_exit_9_and_says_lpc(self):
        self.wrangler_record()
        from lp import cflogin
        with mock.patch.object(cflogin, "wrangler_config", return_value="/x/default.toml"):
            with self.assertRaises(LpError) as e:
                conn.cf_token()
        self.assertEqual(e.exception.code, 9)
        self.assertEqual(drift(str(e.exception)), [])
        self.assertIn("may not use this computer's wrangler sign-in", str(e.exception))

    def test_wrangler_token_refresh_failed_is_exit_9(self):
        self.wrangler_record()
        from lp import cflogin
        with mock.patch.object(cflogin, "allowed", return_value=True), \
                mock.patch.object(cflogin, "_fresh_oauth", return_value=None), \
                mock.patch.object(cflogin, "_run", return_value=(1, "", "not logged in")):
            with self.assertRaises(LpError) as e:
                conn.cf_token()
        self.assertEqual(e.exception.code, 9)
        self.assertEqual(drift(str(e.exception)), [])

    def test_connect_printer_says_lpc(self):
        from lp import cflogin
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            p = conn._cf_out(cflogin, False)
            p({"event": "status", "state": "signed_out"})
            p({"event": "status", "state": "signed_out", "wrangler_here": True})
            p({"event": "status", "state": "connected", "account": {"id": "a", "name": "QA"}})
        text = buf.getvalue()
        self.assertEqual(drift(text), [], text)
        self.assertIn("lpc connect cloudflare", text)
        self.assertIn("connected, account QA", text)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            conn._cf_out(cflogin, True)({"event": "status", "state": "signed_out"})
        self.assertEqual(json.loads(buf.getvalue()), {"event": "status", "state": "signed_out"})


class Login(Isolated):
    def test_expired_code_says_lpc_login(self):
        from lp.lpc import account, cmd_login

        class L:
            @staticmethod
            def start():
                return {"verify_url": "https://example.invalid/device", "user_code": "ABCD-EFGH", "expires_in": 1}

            @staticmethod
            def wait(d):
                raise LpError("the sign-in code expired: run `lp login` again")   # lp/lplogin.py's own words

            @staticmethod
            def _can_open_browser():
                return False
        with mock.patch.object(account, "signed_in", return_value=False), mock.patch.object(account, "api_up", return_value=True), \
                mock.patch.object(cmd_login, "_lplogin", return_value=L), contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(out.Fail) as e:
                cmd_login.do_login(cmd_login.login_parser().parse_args(["--no-open"]))
        self.assertEqual((e.exception.code, e.exception.exit_code), ("timeout", 11))
        self.assertEqual(e.exception.message, "the sign-in code expired: run `lpc login` again")


class Sources(unittest.TestCase):
    """No string lpc prints (docstrings and comments aside) names `lp login` / `lp cloudflare login`."""

    @staticmethod
    def _docstrings(tree):
        ids = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(getattr(first, "value", None), ast.Constant):
                    ids.add(id(first.value))
        return ids

    def test_no_lp_signin_words_in_lpc_strings(self):
        bad = []
        for name in sorted(os.listdir(LPC_DIR)):
            if not name.endswith(".py"):
                continue
            p = os.path.join(LPC_DIR, name)
            with open(p, encoding="utf-8") as f:
                tree = ast.parse(f.read(), p)
            docs = self._docstrings(tree)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                    if name == "out.py" and "(?<!" in node.value:     # lpc_words' own patterns
                        continue
                    for hit in drift(node.value):
                        bad.append("%s:%s %r" % (name, node.lineno, hit))
        self.assertEqual(bad, [], "user-facing lp sign-in words on lpc paths (say lpc login / lpc connect cloudflare)")

    def test_agent_docs(self):
        for name in ("llms.txt", "AGENTS-snippet.md"):
            with open(os.path.join(LPC_DIR, name), encoding="utf-8") as f:
                self.assertEqual(drift(f.read()), [], name)

    def test_doctor_and_creative_docs(self):
        for name in ("cmd_creative.py", "cmd_doctor.py", "cmd_gen.py"):
            with open(os.path.join(LPC_DIR, name), encoding="utf-8") as f:
                self.assertEqual(drift(f.read()), [], name)


class E2E(Isolated):
    """The real command, as a person or an agent runs it."""

    def lpc(self, *args, cwd=None):
        env = dict(os.environ, PYTHONPATH=ROOT)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), capture_output=True, text=True, env=env,
                           cwd=cwd or self.t, timeout=180, stdin=subprocess.DEVNULL)
        return r

    def one_json(self, r):
        lines = [x for x in r.stdout.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, r.stdout + r.stderr)
        return json.loads(lines[0])

    def test_deploy_with_signed_out_wrangler_exits_9(self):
        self.wrangler_record()
        site = os.path.join(self.t, "site")
        os.makedirs(site)
        with open(os.path.join(site, "index.html"), "w") as f:
            f.write("<h1>hi</h1>")
        r = self.lpc("deploy", site, "--json")
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        err = self.one_json(r)["error"]
        self.assertEqual(err["code"], "missing_dependency")
        self.assertEqual(err.get("hint"), "lpc connect cloudflare")
        self.assertEqual(drift(r.stdout + r.stderr), [], r.stdout + r.stderr)
        r = self.lpc("deploy", site)
        self.assertEqual(r.returncode, 9, r.stderr)
        self.assertIn("lpc connect cloudflare", r.stderr)
        self.assertEqual(drift(r.stdout + r.stderr), [])
        self.assertNotIn("Traceback", r.stderr)

    def test_gen_credits_model_not_signed_in_exits_3(self):
        """Before: a traceback (lp.agent.Allowance), exit 1, 'run lp login'."""
        for argv in (("gen", "image", "a red cube", "--model", "gpt-image-1"),
                     ("--json", "gen", "image", "a red cube", "--model", "gpt-image-1")):
            r = self.lpc(*argv)
            self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            self.assertEqual(drift(r.stdout + r.stderr), [], r.stdout + r.stderr)
            self.assertIn("lpc login", r.stdout + r.stderr)
        self.assertEqual(self.one_json(r)["error"]["code"], "not_signed_in")

    def test_gen_credits_only_says_lpc_login(self):
        r = self.lpc("gen", "image", "a red cube", "--credits")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(drift(r.stdout + r.stderr), [], r.stderr)
        self.assertIn("lpc login", r.stderr)

    def test_doctor_says_lpc_login(self):
        r = self.lpc("doctor", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {c["name"]: c for c in self.one_json(r)["checks"]}
        self.assertEqual(rows["signed in"]["detail"], "no (lpc login)")
        self.assertEqual(drift(r.stdout), [])


if __name__ == "__main__":
    unittest.main()
