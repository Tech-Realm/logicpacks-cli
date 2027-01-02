"""lpc keys add|ls|rm|providers: own provider keys in this computer's vault. No network, no real key, no LogicPacks API.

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
sys.path.insert(0, os.path.join(ROOT, "tests"))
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
            self.assertIn("lpc keys add PROVIDER", f.read())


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


class Hints(Base):
    """Every lpc hint that tells people to add a key names `lpc keys add <provider>` (the canonical form since 1.1.1;
    `lpc keys own add` still works but no hint names it) with a provider lpc knows."""
    HINT = __import__("re").compile(r"lpc keys add ([a-z|]+)")

    def providers_in(self, text):
        found = [p for m in self.HINT.finditer(text) for p in m.group(1).split("|")]
        self.assertTrue(found, text)
        for p in found:
            self.assertIn(cmd_keys.canon(p), cmd_keys.providers(), "%r in: %s" % (p, text))
        return found

    def test_no_old_hint_left_in_lpc(self):
        import re
        bad = []
        for top in (os.path.join(ROOT, "lp", "lpc"), os.path.join(ROOT, "docs", "lpc")):
            for root, _d, files in os.walk(top):
                for f in files:
                    if f.endswith((".py", ".md", ".txt", ".html", ".js")):
                        with open(os.path.join(root, f), encoding="utf-8", errors="replace") as fh:
                            for i, line in enumerate(fh, 1):
                                if re.search(r"\blp keys add\b", line):
                                    bad.append("%s:%d" % (os.path.relpath(os.path.join(root, f), ROOT), i))
        self.assertEqual(bad, [])

    def test_account_why_names_lpc_keys_own(self):
        for feature, want in (("image", "replicate"), ("chat", "openai")):
            why = account.credentials(feature).why
            self.assertIn(want, self.providers_in(why), why)
            self.assertNotIn("lp keys add", why)
        for feature, want in (("gpu", "lpc connect vast"),):      # a GPU key is connected, not added (1.1.1 wording)
            why = account.credentials(feature).why
            self.assertIn(want, why)
            self.assertNotIn("lp keys add", why)

    def test_gen_hints(self):
        from lp.lpc import cmd_gen
        with mock.patch.object(cmd_gen, "_credentials", return_value=None), \
                mock.patch.object(cmd_gen, "gateway_models", return_value=[]):
            with self.assertRaises(LpError) as c:
                cmd_gen.pick("image")
        self.assertEqual(set(self.providers_in(str(c.exception))), {"openai", "google", "replicate", "fal"})
        rc, d, _ = self.js("gen", "image", "x")
        self.assertEqual((rc, d["error"]["code"]), (3, "not_signed_in"))
        self.providers_in(d["error"]["hint"])
        rc, o, _ = self.lpc("gen", "image", "--models", "--own")
        self.assertEqual(rc, 0)
        self.providers_in(o)

    def test_doctor_hints(self):
        from lp.lpc import api, cmd_doctor
        with mock.patch.object(api, "state", return_value={"api": False, "base": "x", "signed_in": False}):
            rows = {n: (ok, d) for g, n, ok, d in cmd_doctor.checks() if g in ("keys", "logicpacks")}
        self.assertEqual(rows["VAST_API_KEY"], (False, "not set (lpc keys add vast)"))
        self.assertEqual(rows["signed in"][1], "no (lpc login)")
        for k in cmd_doctor.PROVIDER_KEYS:
            self.assertIn("(lpc ", rows[k][1], k)
            if "keys add" in rows[k][1]:
                p = self.providers_in(rows[k][1])[0]
                self.assertIn(k, (cmd_keys.providers()[cmd_keys.canon(p)]["vault"], "GOOGLE_API_KEY"))


class KeysGenE2E(Base):
    """The real commands end to end: add -> ls --json never shows the value -> doctor sees it -> lpc gen image runs on it
    (stand-in OpenAI, tests/fake_media_providers.py, checks the Bearer key) -> rm -> gen has no key again and says how to add one."""

    @classmethod
    def setUpClass(cls):
        from fake_media_providers import Fake
        cls.fake = Fake().start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def run_lpc(self, *argv, stdin=""):
        env = {k: v for k, v in os.environ.items() if k not in PROVIDER_ENV and k not in ("GOOGLE_API_KEY", "FAL_API_KEY", "REPLICATE_API_KEY")}
        env.update(self.fake.env(keys=False), PYTHONPATH=ROOT, LP_OWN_TICK="0.01", LPC_NO_BROWSER="1")
        feed = {"input": stdin} if stdin else {"stdin": subprocess.DEVNULL}
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(argv), capture_output=True, text=True,
                           env=env, cwd=self.t, timeout=90, **feed)
        return r.returncode, r.stdout, r.stderr

    def test_add_ls_gen_rm(self):
        from fake_media_providers import KEYS
        k = KEYS["openai"]          # made-up value the stand-in accepts
        seen = []

        def lpc(*argv, stdin=""):
            rc, o, e = self.run_lpc(*argv, stdin=stdin)
            seen.append(o + e)
            return rc, o, e

        rc, o, e = lpc("gen", "image", "a red fox", "--own", "--json")          # no key yet
        self.assertNotEqual(rc, 0, o)
        self.assertIn("lpc keys add", o + e)

        rc, o, e = lpc("keys", "own", "add", "openai", "--stdin", "--no-check", "--json", stdin=k + "\n")
        self.assertEqual(rc, 0, e)
        self.assertEqual(json.loads(o)["vault_name"], "OPENAI_API_KEY")

        rc, o, e = lpc("keys", "own", "ls", "--json")
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual([(r["provider"], r["vault_name"]) for r in d["keys"]], [("openai", "OPENAI_API_KEY")])
        self.assertTrue(d["keys"][0]["hint"])
        self.assertNotIn(k, o + e)
        self.assertNotIn(k[6:-4], o + e, "not even a long slice of the value")

        rc, o, e = lpc("doctor", "--json")
        rows = {c["name"]: c for c in json.loads(o)["checks"]}
        self.assertEqual((rows["OPENAI_API_KEY"]["ok"], rows["OPENAI_API_KEY"]["detail"]), (True, "set (vault)"))

        del self.fake.seen[:]
        out_png = os.path.join(self.t, "fox.png")
        rc, o, e = lpc("gen", "image", "a red fox", "-o", out_png, "--json")
        self.assertEqual(rc, 0, o + e)
        d = json.loads(o)
        self.assertEqual((d["own_key"], d["provider"], d["credits"]), (True, "openai", 0))
        self.assertTrue(d["model"].startswith("own:openai/"), d)
        with open(out_png, "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        gens = [r for r in self.fake.seen if "/images/generations" in r["path"]]
        self.assertEqual(len(gens), 1)
        self.assertTrue(gens[0]["auth"], "the stand-in got the vault key (it answers 401 to any other)")

        rc, o, e = lpc("keys", "own", "rm", "openai", "--yes", "--json")
        self.assertEqual((rc, json.loads(o)["removed"]), (0, "openai"))
        rc, o, e = lpc("keys", "own", "ls", "--json")
        self.assertEqual(json.loads(o)["keys"], [])
        rc, o, e = lpc("gen", "image", "a red fox", "--own", "-o", os.path.join(self.t, "again.png"), "--json")
        self.assertNotEqual(rc, 0, o)
        self.assertFalse(os.path.exists(os.path.join(self.t, "again.png")))
        self.assertIn("lpc keys add", o + e)
        self.assertNotIn("lp keys add", o + e)
        for text in seen:
            self.assertNotIn(k, text)
        self.assertNotIn(k, self.home_text())


if __name__ == "__main__":
    unittest.main()
