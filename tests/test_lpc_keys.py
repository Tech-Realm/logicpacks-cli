"""lpc keys own add|ls|rm|providers: own provider keys in this computer's vault. No network, no real key, no LogicPacks API.

Every test has its own LP_HOME with a file-backed vault master (LP_MASTER_BACKEND=file): the OS keychain is never touched.
Unit tests call lp.lpc.main in-process; the E2E class runs `python -m lp.lpc.main keys ...` as a real command.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["LP_MASTER_BACKEND"] = "file"

from lp.lpc import account, cmd_keys  # noqa: E402
from lp.lpc import main as lpcmain  # noqa: E402
from lp.util import LpError  # noqa: E402

PROVIDER_ENV = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY",
                "OPENROUTER_API_KEY", "XAI_API_KEY", "REPLICATE_API_TOKEN", "VAST_API_KEY", "FAL_KEY", "LOGICPACKS_API_KEY",
                "LPC_JSON", "LPC_YES", "LPC_NO_INPUT", "LPC_NO_BROWSER")


def fake_key(tag="a"):
    """A made-up key value, built at run time (this file holds none)."""
    return "tk-" + tag + "-" + "q7Zx" * 6


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="lpc-keys-")
        self.home = os.path.join(self.t, "home")
        self.p = mock.patch.dict(os.environ, {"LP_HOME": self.home, "LP_MASTER_BACKEND": "file", "LPC_API_OFF": "1"})
        self.p.start()
        for k in PROVIDER_ENV:
            os.environ.pop(k, None)
        from lp import vault
        vault._MASTERS.clear()
        vault._READS.clear()

    def tearDown(self):
        self.p.stop()
        shutil.rmtree(self.t, ignore_errors=True)

    def lpc(self, *argv, stdin=""):
        """Runs lpc in-process: (exit code, stdout, stderr). Global env flags are reset after each call."""
        o, e = io.StringIO(), io.StringIO()
        saved = {k: os.environ.get(k) for k in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT")}
        with mock.patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(o), redirect_stderr(e):
            rc = lpcmain.main(list(argv))
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return rc, o.getvalue(), e.getvalue()

    def js(self, *argv, stdin=""):
        rc, o, e = self.lpc(*argv, "--json", stdin=stdin)
        lines = [x for x in o.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, "stdout must be one JSON line: %r / %r" % (o, e))
        return rc, json.loads(lines[0]), e

    def home_text(self):
        t = ""
        for root, _d, files in os.walk(self.home):
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    t += fh.read().decode("latin-1")
        return t


class KeysUnit(Base):
    def test_ls_empty(self):
        rc, d, _ = self.js("keys")
        self.assertEqual(rc, 0)
        self.assertEqual(d["keys"], [])
        self.assertTrue(d["ok"])

    def test_add_stdin_then_ls_masked_and_vault_holds_it(self):
        k = fake_key()
        with mock.patch.object(cmd_keys, "check", return_value="ok") as ch:
            rc, d, e = self.js("keys", "own", "add", "openai", "--stdin", stdin=k + "\n")
        self.assertEqual(rc, 0, e)
        ch.assert_called_once_with("openai", k)
        self.assertEqual((d["added"], d["vault_name"], d["check"], d["replaced"]), ("openai", "OPENAI_API_KEY", "ok", False))
        self.assertIn("chat", d["serves"])
        self.assertIn("gen", d["serves"])
        self.assertNotIn(k, json.dumps(d) + e)
        rc, d, _ = self.js("keys", "own", "ls")
        self.assertEqual([r["provider"] for r in d["keys"]], ["openai"])
        self.assertNotIn(k, json.dumps(d))
        self.assertNotIn(k, self.home_text(), "the value must only be in the encrypted vault")
        from lp.vault import Vault
        self.assertEqual(Vault().get("OPENAI_API_KEY"), k)
        m = Vault().meta()["OPENAI_API_KEY"]
        self.assertTrue(m["own_key"])
        self.assertTrue(m["placeholder"].startswith("lp_sealed_"))
        self.assertEqual(m["hosts"], ["api.openai.com"])

    def test_alias_gemini_and_from_env(self):
        os.environ["MY_T_KEY"] = fake_key("g")
        try:
            rc, d, e = self.js("keys", "own", "add", "gemini", "--from-env", "MY_T_KEY", "--no-check")
        finally:
            os.environ.pop("MY_T_KEY")
        self.assertEqual(rc, 0, e)
        self.assertEqual((d["added"], d["vault_name"], d["check"]), ("google", "GEMINI_API_KEY", "skipped"))

    def test_vast_and_fal_serve_gpu_and_media(self):
        rc, d, _ = self.js("keys", "own", "add", "vast", "--stdin", stdin=fake_key("v"))
        self.assertEqual((rc, d["vault_name"], d["serves"], d["check"]), (0, "VAST_API_KEY", ["gpu"], "skipped"))
        rc, d, _ = self.js("keys", "own", "add", "fal.ai", "--stdin", stdin=fake_key("f"))
        self.assertEqual((rc, d["added"], d["vault_name"]), (0, "fal", "FAL_KEY"))
        self.assertIn("image", d["serves"])

    def test_features_route_to_own_key_without_signin(self):
        self.assertEqual(account.credentials("gpu").route, "none")
        self.js("keys", "own", "add", "vast", "--stdin", stdin=fake_key("v"))
        self.js("keys", "own", "add", "replicate", "--stdin", "--no-check", stdin=fake_key("r"))
        self.assertEqual(account.credentials("gpu").route, "own")
        c = account.credentials("image")
        self.assertEqual(c.route, "own")
        self.assertIn("REPLICATE_API_TOKEN", c.own)

    def test_replace_needs_confirm_then_yes(self):
        self.js("keys", "own", "add", "openai", "--stdin", "--no-check", stdin=fake_key("1"))
        rc, d, _ = self.js("keys", "own", "add", "openai", "--stdin", "--no-check", stdin=fake_key("2"))
        self.assertEqual((rc, d["error"]["code"]), (5, "needs_confirm"))
        from lp.vault import Vault
        self.assertEqual(Vault().get("OPENAI_API_KEY"), fake_key("1"))
        rc, d, _ = self.js("keys", "own", "add", "openai", "--stdin", "--no-check", "--yes", stdin=fake_key("2"))
        self.assertEqual((rc, d["replaced"]), (0, True))
        self.assertEqual(Vault().get("OPENAI_API_KEY"), fake_key("2"))

    def test_rm_confirm_not_found(self):
        rc, d, _ = self.js("keys", "own", "rm", "openai", "--yes")
        self.assertEqual((rc, d["error"]["code"]), (6, "not_found"))
        self.js("keys", "own", "add", "openai", "--stdin", "--no-check", stdin=fake_key())
        rc, d, _ = self.js("keys", "own", "rm", "openai")
        self.assertEqual((rc, d["error"]["code"]), (5, "needs_confirm"))
        rc, d, _ = self.js("keys", "own", "rm", "openai", "--yes")
        self.assertEqual((rc, d["removed"], d["had"]), (0, "openai", True))
        self.assertEqual(self.js("keys", "own", "ls")[1]["keys"], [])

    def test_rm_leaves_non_own_keys_alone(self):
        from lp.vault import Vault
        Vault().put("OPENAI_API_KEY", fake_key(), {"placeholder": "lp_sealed_x", "provider": "openai"})   # lp key add, not own
        rc, d, _ = self.js("keys", "own", "rm", "openai", "--yes")
        self.assertEqual(rc, 6)
        self.assertEqual(Vault().get("OPENAI_API_KEY"), fake_key())

    def test_no_value_no_prompt_exit5(self):
        rc, d, _ = self.js("keys", "own", "add", "openai")
        self.assertEqual((rc, d["error"]["code"]), (5, "needs_confirm"))
        self.assertIn("--stdin", d["error"]["hint"])

    def test_usage_errors(self):
        for argv in (["keys", "own", "add"], ["keys", "own", "add", "nope", "--stdin"], ["keys", "own", "ls", "openai"],
                     ["keys", "own", "rm", "openai", "--stdin"], ["keys", "other"], ["keys", "own", "add", "openai", "--from-env", "1bad"]):
            rc, d, _ = self.js(*argv, stdin=fake_key())
            self.assertEqual((rc, d["error"]["code"]), (2, "usage"), argv)
        rc, d, _ = self.js("keys", "own", "add", "openai", "--stdin", stdin="short")
        self.assertEqual(rc, 2)
        rc, d, _ = self.js("keys", "own", "add", "openai", "--from-env", "LPC_T_UNSET_VAR")
        self.assertEqual(rc, 2)

    def test_refused_key_not_kept(self):
        with mock.patch("lp.ownproviders.list_remote", side_effect=LpError("OpenAI answered 401: bad key")):
            rc, d, e = self.js("keys", "own", "add", "openai", "--stdin", stdin=fake_key())
        self.assertEqual((rc, d["error"]["code"]), (13, "forbidden"))
        self.assertEqual(self.js("keys", "own", "ls")[1]["keys"], [])

    def test_unreachable_provider_keeps_key(self):
        with mock.patch("lp.ownproviders.list_remote", side_effect=LpError("could not reach api.openai.com")):
            rc, d, _ = self.js("keys", "own", "add", "openai", "--stdin", stdin=fake_key())
        self.assertEqual((rc, d["check"]), (0, "unreachable"))
        with mock.patch("lp.ownproviders.list_remote", return_value=["gpt-x"]):
            rc, d, _ = self.js("keys", "own", "add", "anthropic", "--stdin", stdin=fake_key("b"))
        self.assertEqual((rc, d["check"]), (0, "ok"))

    def test_providers_and_env(self):
        rc, d, _ = self.js("keys", "own", "providers")
        names = {r["name"] for r in d["providers"]}
        self.assertTrue({"openai", "anthropic", "google", "openrouter", "replicate", "vast", "fal"} <= names)
        os.environ["VAST_API_KEY"] = fake_key()
        try:
            rc, d, _ = self.js("keys", "ls")
        finally:
            os.environ.pop("VAST_API_KEY")
        self.assertEqual(d["env"], ["VAST_API_KEY"])
        self.assertNotIn(fake_key(), json.dumps(d))

    def test_human_output(self):
        rc, o, _ = self.lpc("keys", "own", "add", "openai", "--stdin", "--no-check", stdin=fake_key())
        self.assertEqual(rc, 0)
        self.assertIn("openai key kept on this computer", o)
        self.assertNotIn(fake_key(), o)
        rc, o, _ = self.lpc("keys", "own", "ls")
        self.assertIn("OPENAI_API_KEY", o)

    def test_registered_and_documented(self):
        self.assertIn("keys", lpcmain.COMMANDS)
        from lp.lpc import spec
        self.assertEqual(spec.get("keys")["usage"], cmd_keys.SPEC["usage"])
        with open(os.path.join(ROOT, "lp", "lpc", "llms.txt"), encoding="utf-8") as f:
            self.assertIn("lpc keys own", f.read())


class KeysE2E(Base):
    """The real command, as a coding agent would run it."""

    def run_lpc(self, *argv, stdin="", extra_env=None):
        env = dict(os.environ, PYTHONPATH=ROOT, **(extra_env or {}))
        feed = {"input": stdin} if stdin else {"stdin": subprocess.DEVNULL}     # nothing handed in: stdin is /dev/null, not a pipe
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(argv), capture_output=True, text=True,
                           env=env, cwd=self.t, timeout=60, **feed)
        return r.returncode, r.stdout, r.stderr

    def test_add_ls_rm_roundtrip(self):
        k = fake_key("e2e")
        rc, o, e = self.run_lpc("keys", "own", "add", "openrouter", "--stdin", "--no-check", "--json", stdin=k + "\n")
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual((d["ok"], d["added"], d["vault_name"]), (True, "openrouter", "OPENROUTER_API_KEY"))
        rc, o, e = self.run_lpc("keys", "own", "add", "vast", "--from-env", "T_VAST", "--json", extra_env={"T_VAST": fake_key("v")})
        self.assertEqual(rc, 0, e)
        rc, o, e = self.run_lpc("keys", "own", "ls", "--json")
        d = json.loads(o)
        self.assertEqual(sorted(r["provider"] for r in d["keys"]), ["openrouter", "vast"])
        self.assertNotIn(k, o + e)
        rc, o, e = self.run_lpc("whoami", "--cached", "--json")
        self.assertIn("OPENROUTER_API_KEY", json.loads(o)["own_keys"])
        rc, o, e = self.run_lpc("keys", "own", "rm", "openrouter", "--json")      # stdin not a TTY: no prompt, exit 5
        self.assertEqual(rc, 5)
        self.assertEqual(json.loads(o)["error"]["code"], "needs_confirm")
        rc, o, e = self.run_lpc("keys", "own", "rm", "openrouter", "--yes", "--json")
        self.assertEqual((rc, json.loads(o)["had"]), (0, True))
        rc, o, e = self.run_lpc("keys", "own", "rm", "openrouter", "--yes", "--json")
        self.assertEqual(rc, 6)
        self.assertNotIn(k, self.home_text())

    def test_pipe_without_flag_and_human(self):
        rc, o, e = self.run_lpc("keys", "own", "add", "groq", "--no-check", stdin=fake_key("p") + "\n")
        self.assertEqual(rc, 0, e)
        self.assertIn("groq key kept on this computer", o)
        rc, o, e = self.run_lpc("keys", "own", "add", "groq", "--no-check")       # nothing handed in, no TTY: exit 5
        self.assertEqual(rc, 5)
        self.assertIn("--stdin", e)

    def test_agent_help_lists_keys(self):
        rc, o, e = self.run_lpc("agent-help", "--json")
        self.assertEqual(rc, 0, e)
        self.assertIn("keys", o)


if __name__ == "__main__":
    unittest.main()
