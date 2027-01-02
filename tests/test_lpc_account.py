"""lp.lpc.account: credentials() routing (own key / credits / none), env for lpws / m70 / OpenAI SDKs, the m70 ai file, the cached
account, normalizing both API answers, the account keys in remote.json, refresh's fallback / 401 / offline. No network but loopback."""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

KEYV = "lpk_abcdef0123456789_" + "K" * 40  # gitleaks:allow (a made-up test key)
def _r(p):
    with open(p) as f:
        return f.read()


CLEAR = ("LOGICPACKS_API_KEY", "LP_REGISTRY", "LP_AI_URL", "LPC_API_OFF", "LPC_PREFER", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
         "GEMINI_API_KEY", "REPLICATE_API_TOKEN", "VAST_API_KEY", "OPENROUTER_API_KEY")


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-acct-")
        self._env = mock.patch.dict(os.environ, {"LP_HOME": self.home, "LP_MASTER_BACKEND": "file", "LPC_API_BASE": "http://127.0.0.1:9"})
        self._env.start()
        for k in CLEAR:
            os.environ.pop(k, None)
        from lp.lpc import account
        self.A = account

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.home, ignore_errors=True)

    def sign_in(self, credits=None, keys=(), api=True, handle="lpqa98"):
        from lp.vault import Vault
        Vault().put("LOGICPACKS_API_KEY", KEYV, {"placeholder": "lp_sealed_" + "c3" * 10, "hint": "lpk…KKK", "provider": "logicpacks"})
        self.A._save({"handle": handle, "plan": "access", "credits": credits if credits is not None else
                      {"ai_usd": 4.5, "studio_usd": 2.0, "gpu_credits": 30.0, "compute_credits": 30.0},
                      "keys": list(keys), "api_base": self.A.api_base(), "ai_base": "http://127.0.0.1:9/ai/v1", "key_hint": "lpk_…KKK"})
        self.A._cache_write(api) if api is not None else None

    def own(self, name="OPENAI_API_KEY", provider="openai"):
        from lp.vault import Vault
        Vault().put(name, "sk-own-0123456789abcdef", {"placeholder": "lp_sealed_" + "d4" * 10, "hint": "sk…def", "provider": provider,  # lp-scan: allow (made-up test value)
                                                      "hosts": ["api.openai.com"]})


class Routing(Base):
    def test_signed_out_no_keys(self):
        c = self.A.credentials("chat")
        self.assertEqual((c.route, c.signed_in, c.key, c.env("lpws"), c.headers()), ("none", False, None, {}, {}))
        self.assertIn("lpc login", c.why)
        self.assertEqual(c.status(), "signed_out")

    def test_signed_in_uses_credits(self):
        self.sign_in()
        c = self.A.credentials("chat")
        self.assertEqual((c.route, c.handle, c.credits_left, c.api), ("credits", "lpqa98", 4.5, True))
        self.assertEqual(c.env("lpws"), {"LOGICPACKS_API_KEY": KEYV, "LOGICPACKS_BASE_URL": "http://127.0.0.1:9/ai/v1", "LP_AI_ACCOUNT": "lpqa98"})
        self.assertEqual(c.env("m70"), {"M70_LOGICPACKS_API_KEY": KEYV, "M70_LOGICPACKS_BASE_URL": "http://127.0.0.1:9/ai/v1"})
        self.assertEqual(c.env("openai"), {"OPENAI_API_KEY": KEYV, "OPENAI_BASE_URL": "http://127.0.0.1:9/ai/v1"})
        self.assertEqual(c.headers(), {"Authorization": "Bearer " + KEYV})
        self.assertEqual(self.A.credentials("gpu").credits_left, 30.0)
        self.assertEqual(self.A.credentials("gen").credits_left, 2.0)
        self.assertEqual(self.A.credentials("share").route, "credits")      # share needs the account, not a balance
        with self.assertRaises(ValueError):
            c.env("nope")

    def test_own_key_wins_unless_prefer_credits(self):
        self.sign_in()
        self.own()
        c = self.A.credentials("chat")
        self.assertEqual((c.route, sorted(c.own)), ("own", ["OPENAI_API_KEY"]))
        self.assertEqual(c.env("lpws"), {})                                  # own keys go through keyd, not this env
        self.assertEqual(self.A.credentials("chat", prefer="credits").route, "credits")
        with mock.patch.dict(os.environ, LPC_PREFER="credits"):
            self.assertEqual(self.A.credentials("chat").route, "credits")
        self.assertEqual(self.A.credentials("gpu").route, "credits")        # an OpenAI key does not serve gpu

    def test_api_down_turns_credits_off_own_keys_keep_working(self):
        self.sign_in(api=False)
        c = self.A.credentials("chat")
        self.assertEqual((c.route, c.api, c.status()), ("none", False, "offline"))
        self.assertIn("not answering", c.why)
        self.own()
        self.assertEqual(self.A.credentials("chat").route, "own")
        with mock.patch.dict(os.environ, LPC_API_OFF="1"):
            self.assertEqual(self.A.credentials("gpu").route, "none")

    def test_api_not_known_yet_still_tries_credits(self):
        self.sign_in(api=None)
        self.assertEqual(self.A.credentials("chat").route, "credits")

    def test_no_credits_left(self):
        self.sign_in(credits={"ai_usd": 0.0, "studio_usd": 1.0, "gpu_credits": 0})
        c = self.A.credentials("agent")
        self.assertEqual((c.route, c.status()), ("none", "no_credits"))
        self.assertIn("No ai credits left on @lpqa98", c.why)
        self.assertEqual(self.A.credentials("video").route, "credits")
        self.assertEqual(self.A.credentials("gpu").route, "none")

    def test_env_key_counts_as_signed_in(self):
        with mock.patch.dict(os.environ, LOGICPACKS_API_KEY=KEYV):
            c = self.A.credentials("chat")
            self.assertTrue(c.signed_in)
            self.assertEqual(c.key, KEYV)
        with mock.patch.dict(os.environ, OPENAI_API_KEY="sk-env"):
            self.assertEqual(self.A.credentials("chat").route, "own")

    def test_unknown_feature(self):
        with self.assertRaises(ValueError):
            self.A.credentials("teleport")

    def test_never_shows_the_key(self):
        self.sign_in()
        c = self.A.credentials("chat")
        _ = c.key
        for text in (repr(c), json.dumps(c.to_dict()), json.dumps(self.A.summary()), _r(self.A._state_path())):
            self.assertNotIn(KEYV, text)
        self.assertEqual(c.to_dict()["key_hint"], "lpk_…KKK")

    def test_ai_file_for_m70(self):
        self.sign_in()
        p = os.path.join(self.home, "run", "x", "ai")
        self.A.credentials("gen").write_ai_file(p)
        if os.name != "nt":   # Windows has no Unix modes (the file sits in the user's own profile)
            self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
        vals = dict(l.split("=", 1) for l in _r(p).split())
        self.assertEqual(vals, {"LP_AI_STATUS": "ok", "LOGICPACKS_API_KEY": KEYV, "LOGICPACKS_BASE_URL": "http://127.0.0.1:9/ai/v1",
                                "LP_AI_ACCOUNT": "lpqa98"})
        from lp.vault import Vault
        Vault().delete("LOGICPACKS_API_KEY")
        self.A.credentials("gen").write_ai_file(p)
        self.assertEqual(_r(p), "LP_AI_STATUS=signed_out\n")

    def test_ai_base_rules(self):
        self.assertEqual(self.A.ai_base({}), "http://127.0.0.1:9/ai/v1")
        self.assertEqual(self.A.ai_base({"api_base": "http://127.0.0.1:9", "ai_base": "http://gw:1/ai/v1/"}), "http://gw:1/ai/v1")
        self.assertEqual(self.A.ai_base({"api_base": "http://elsewhere", "ai_base": "http://gw:1/ai/v1"}), "http://127.0.0.1:9/ai/v1")
        # lpd's pass-through (GET /v1/lpc/account names it): an OpenAI base that does not end in /v1, used as it is
        self.assertEqual(self.A.ai_base({"api_base": "http://127.0.0.1:9", "ai_base": "http://127.0.0.1:9/v1/gen"}), "http://127.0.0.1:9/v1/gen")
        with mock.patch.dict(os.environ, LP_AI_URL="https://ai.example/ai"):
            self.assertEqual(self.A.ai_base({}), "https://ai.example/ai/v1")

    def test_fast(self):
        self.sign_in()
        self.own()
        self.A.credentials("chat")
        t0 = time.perf_counter()
        for _ in range(20):
            self.A.credentials("chat").to_dict()
        self.assertLess((time.perf_counter() - t0) / 20, 0.02)               # no vault decrypt, no network


class Shapes(Base):
    def test_normalize_lpc_account(self):
        st = self.A.normalize({"handle": "a", "plan": "access", "ai_base": "http://x/ai/v1",
                               "credits": {"ai_usd": "1.5", "studio_usd": 2, "gpu": 3, "compute": None},
                               "keys": [{"name": "K", "placeholder": "lp_sealed_" + "e5" * 10, "value": "NEVER"},
                                        {"name": "BAD", "placeholder": "sk-real-value"}]}, "lpc/account")
        self.assertEqual(st["credits"], {"ai_usd": 1.5, "studio_usd": 2.0, "gpu_credits": 3.0, "compute_credits": None})
        self.assertEqual([k["name"] for k in st["keys"]], ["K"])
        self.assertNotIn("value", st["keys"][0])

    def test_normalize_gateway_check(self):
        st = self.A.normalize({"ok": True, "account": "lpqa98", "balance_usd": 0.25, "plan": "free",
                               "gateway": {"base_url": "https://api.logicpacks.io/ai/v1"}}, "gateway check")
        self.assertEqual((st["handle"], st["plan"], st["credits"]["ai_usd"], st["ai_base"]),
                         ("lpqa98", "free", 0.25, "https://api.logicpacks.io/ai/v1"))

    def test_account_keys_merge_into_remote_json(self):
        other = {"lp_sealed_" + "f6" * 10: {"owner": "bob", "name": "BOB_KEY", "grant": "g9"}}
        with open(os.path.join(self.home, "remote.json"), "w") as f:
            json.dump(other, f)
        ph = "lp_sealed_" + "a7" * 10
        with mock.patch("lp.keycmds._reload_keyd") as reload:
            self.A._sync_account_keys([{"name": "MINE", "placeholder": ph, "owner": "lpqa98", "status": "active"},
                                       {"name": "OLD", "placeholder": "lp_sealed_" + "b8" * 10, "status": "revoked"}])
            self.assertTrue(reload.called)
        r = json.loads(_r(os.path.join(self.home, "remote.json")))
        self.assertEqual(sorted(r), sorted(list(other) + [ph]))
        self.assertEqual(r[ph]["source"], "lpc-account")
        self.A.forget()
        self.assertEqual(json.loads(_r(os.path.join(self.home, "remote.json"))), other)


class FakeAPI:
    def __init__(self, lpc_account=200):
        outer, self.mode, self.seen = self, lpc_account, []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def js(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                outer.seen.append((self.path, self.headers.get("Authorization") == "Bearer " + KEYV))
                if self.path == "/v1/health":
                    return self.js(200, {"ok": True})
                if self.path == "/v1/lpc/account":
                    if outer.mode == 200:
                        return self.js(200, {"handle": "lpqa98", "plan": "access", "credits": {"ai_usd": 3, "gpu_credits": 5}})
                    if outer.mode == "router-offline":   # deploy/api-routing router.js / lp-edge: lpd down, registry up
                        return self.js(503, {"error": "origin_offline", "message": "The LogicPacks API (lpd) is not answering",
                                             "retry_after": 60, "kind": "origin_offline", "upstream": "lpd"})
                    return self.js(outer.mode, {"error": "x"})
                if self.path == "/ai/v1/check":
                    return self.js(200, {"account": "lpqa98", "balance_usd": 1.25, "plan": "free"})
                self.js(404, {})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Refresh(Base):
    def test_refresh_paths(self):
        f = FakeAPI()
        try:
            os.environ["LPC_API_BASE"] = f.url
            self.assertTrue(self.A.api_up())
            st = self.A.refresh(key=KEYV)
            self.assertEqual((st["handle"], st["credits"]["gpu_credits"], st["source"]), ("lpqa98", 5.0, "lpc/account"))
            self.assertTrue(all(ok for p, ok in f.seen if p != "/v1/health"))
            f.mode = 404
            st = self.A.refresh(key=KEYV)
            self.assertEqual((st["credits"]["ai_usd"], st["source"], st["plan"]), (1.25, "gateway check", "free"))
            f.mode = "router-offline"                                        # lpd down behind the api router: gateway still pays
            st = self.A.refresh(key=KEYV)
            self.assertEqual((st["credits"]["ai_usd"], st["source"]), (1.25, "gateway check"))
            f.mode = 503                                                     # any other 503 is still Offline
            with self.assertRaises(self.A.Offline):
                self.A.refresh(key=KEYV)
            f.mode = 401
            with self.assertRaises(self.A.Revoked):
                self.A.refresh(key=KEYV)
            f.mode = 500
            with self.assertRaises(self.A.Offline):
                self.A.refresh(key=KEYV)
        finally:
            f.close()
        with self.assertRaises(self.A.Offline):
            self.A.refresh(key=KEYV, timeout=1)
        self.assertFalse(self.A.api_up(timeout=1))
        with self.assertRaises(self.A.Revoked):
            self.A.refresh()                                                 # no key at all


class Commands(Base):
    """The commands through lp.lpc.out.run, as the router runs them (global flags stripped first, like main())."""

    def run_cmd(self, name, fn, argv, stdin=""):
        from lp.lpc import out as lpcout
        for k in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT", "LPC_NO_BROWSER"):
            os.environ.pop(k, None)
        o, e = io.StringIO(), io.StringIO()
        with redirect_stdout(o), redirect_stderr(e), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            rc = lpcout.run(name, fn, lpcout.strip_globals(argv))
        return rc, o.getvalue(), e.getvalue()

    def test_login_offline_and_usage(self):
        from lp.lpc import cmd_login, cmd_whoami, cmd_logout, cmd_init
        rc, out, err = self.run_cmd("login", cmd_login.run, [])
        self.assertEqual(rc, 4)
        self.assertIn("not answering right now", err)
        self.assertIn("hint:", err)
        rc, out, err = self.run_cmd("login", cmd_login.run, ["--json"])
        d = json.loads(out)
        self.assertEqual((rc, d["ok"], d["exit_code"], d["error"]["code"]), (4, False, 4, "api_unavailable"))
        self.assertIn("own keys", d["error"]["message"])
        rc, out, err = self.run_cmd("login", cmd_login.run, ["--bogus", "--json"])
        self.assertEqual((rc, json.loads(out)["error"]["code"]), (2, "usage"))
        rc, out, _ = self.run_cmd("whoami", cmd_whoami.run, ["--json"])
        d = json.loads(out)
        self.assertEqual((rc, d["signed_in"], d["ok"], d["error"]["code"]), (3, False, False, "not_signed_in"))
        rc, out, _ = self.run_cmd("logout", cmd_logout.run, [])
        self.assertEqual(rc, 0)
        self.assertIn("had no LogicPacks sign-in", out)
        d = tempfile.mkdtemp(prefix="lpc-init-", dir=self.home)
        rc, out, err = self.run_cmd("init", cmd_init.run, [d, "--json"])
        self.assertEqual((rc, json.loads(out)["account"]), (0, "offline"))
        rc, out, _ = self.run_cmd("init", cmd_init.run, [d, "--json", "--no-login"])
        self.assertEqual(json.loads(out)["account"], "own_keys")
        rc, out, _ = self.run_cmd("init", cmd_init.run, [os.path.join(d, "nope"), "--json"])
        self.assertEqual((rc, json.loads(out)["error"]["code"]), (6, "not_found"))

    def test_init_needs_a_confirm_to_sign_in(self):
        from lp.lpc import cmd_init
        f = FakeAPI()
        try:
            os.environ["LPC_API_BASE"] = f.url
            d = tempfile.mkdtemp(prefix="lpc-init-", dir=self.home)
            rc, out, err = self.run_cmd("init", cmd_init.run, [d, "--json"])         # no TTY, no --yes: exit 5, never a hang
            self.assertEqual((rc, json.loads(out)["error"]["code"]), (5, "needs_confirm"))
            rc, out, err = self.run_cmd("init", cmd_init.run, [d])
            self.assertEqual(rc, 5)
            self.assertIn("--yes", err)
        finally:
            f.close()

    def test_whoami_signed_in_offline_shows_cache(self):
        from lp.lpc import cmd_whoami
        self.sign_in(api=False)
        rc, out, _ = self.run_cmd("whoami", cmd_whoami.run, [])
        self.assertEqual(rc, 0)
        self.assertIn("@lpqa98 (access)", out)
        self.assertIn("AI $4.50, Studio $2.00, GPU 30 credits", out)
        self.assertIn("showing what lpc knew last", out)
        self.assertNotIn(KEYV, out)

    def test_already_signed_in(self):
        from lp.lpc import cmd_login
        self.sign_in()
        rc, out, _ = self.run_cmd("login", cmd_login.run, ["--json"])
        self.assertEqual(rc, 0)
        d = json.loads(out)
        self.assertTrue(d["ok"] and d["already"])
        self.assertEqual(d["handle"], "lpqa98")

    def test_specs_for_agent_help(self):
        from lp.lpc import spec, out as lpcout
        for n in ("login", "logout", "whoami", "init"):
            s = spec.get(n)
            self.assertTrue(all(s.get(k) for k in spec.REQUIRED_KEYS), n)
            self.assertTrue(all(e in lpcout.CODE for e in s["exits"]), n)

    def test_offer_asks_once(self):
        from lp.lpc import cmd_login
        f = FakeAPI()
        try:
            os.environ["LPC_API_BASE"] = f.url
            with mock.patch("sys.stdin", io.StringIO("o\n")), redirect_stderr(io.StringIO()):
                self.assertEqual(cmd_login.offer(interactive=True), "own_keys")
            self.assertEqual(cmd_login.offer(interactive=True), "skipped")
        finally:
            f.close()
        self.assertEqual(cmd_login.offer(interactive=False), "skipped")


if __name__ == "__main__":
    unittest.main()
