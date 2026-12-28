"""Own keys for everyone, on the CLI side: a custom OpenAI-compatible endpoint and a known provider, called straight from this
computer with the person's key (never through LogicPacks), the client-side URL rules, no redirects, own models in `lp models`,
the ring acts sent to the launcher, and the key never showing anywhere. A local http.server plays the provider."""
import contextlib
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp import actions, agent, aiapi, aimock, chatcmd, cli, ownkeys, settings, webapi  # noqa: E402
from lp import ownproviders as op  # noqa: E402
from lp.util import LpError  # noqa: E402

KEY = ("sk" + "-fake-own-0123456789abcdefWXYZ")
KEY2 = ("sk" + "-fake-openai-9876543210zyxwQRST")


META = ".".join(["169", "254", "169", "254"])     # the cloud metadata address (link-local), built here so no literal sits in the tree

class Fake(http.server.BaseHTTPRequestHandler):
    """An OpenAI-compatible provider: /v1/models, /v1/chat/completions (with and without stream), /bad/models redirects."""
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj, headers=()):
        b = json.dumps(obj).encode()
        self.send_response(code)
        for h in headers:
            self.send_header(*h)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _auth_ok(self):
        return self.headers.get("Authorization") in ("Bearer " + KEY, "Bearer " + KEY2)

    def do_GET(self):
        Fake.seen.append(("GET", self.path, self.headers.get("Authorization"), None))
        if self.path.startswith("/bad/"):
            return self._send(302, {}, [("Location", "http://127.0.0.1:%d/v1/models" % self.server.server_address[1])])
        if not self._auth_ok():
            return self._send(401, {"error": {"message": "Incorrect API key provided: %s" % self.headers.get("Authorization")}})
        if self.path == "/v1/models":
            return self._send(200, {"object": "list", "data": [{"id": "fake-gpt"}, {"id": "fake-mini"}]})
        self._send(404, {"error": "no"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        Fake.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
        if not self._auth_ok():
            return self._send(401, {"error": {"message": "bad key"}})
        text = "pong from %s" % body.get("model")
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for piece in ("pong ", "from ", body.get("model")):
                self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": piece}}]}).encode() + b"\n\n")
            self.wfile.write(b"data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 3}}).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            return
        self._send(200, {"choices": [{"message": {"role": "assistant", "content": text}}], "usage": {"prompt_tokens": 3, "completion_tokens": 3}})


class Recorder:
    def __init__(self, answers=None, fail=None):
        self.calls, self.answers, self.fail = [], answers or {}, fail

    def __call__(self, name, body=None, query=None, method=None, timeout=60):
        self.calls.append((name, body))
        if self.fail:
            raise self.fail
        a = self.answers.get((body or {}).get("act"), self.answers.get(None, {}))
        return json.loads(json.dumps(a))


class Env(unittest.TestCase):
    def setUp(self):
        self.home, self.cwd, self.old_cwd = tempfile.mkdtemp(), tempfile.mkdtemp(), os.getcwd()
        os.chdir(self.cwd)
        self.env = mock.patch.dict(os.environ, {"LP_HOME": self.home, "LP_NO_UPDATE_CHECK": "1", "LP_NO_NOTICES": "1",
                                                "LP_MASTER_BACKEND": "file", "LP_NO_AGENT_OFFER": "1"})
        self.env.start()
        for k in ("LP_MODEL", "LP_AGENT_MODEL", "LPD_TOKEN", "LOGICPACKS_API_KEY", "LP_MACHINE"):
            os.environ.pop(k, None)
        aiapi.use_opener(aimock.Opener())
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d/v1" % self.srv.server_address[1]
        Fake.seen = []
        self.rec = Recorder()
        self.web = mock.patch.object(webapi, "call", self.rec)
        self.web.start()

    def tearDown(self):
        self.web.stop()
        self.srv.shutdown()
        self.srv.server_close()
        aiapi.use_opener(None)
        self.env.stop()
        os.chdir(self.old_cwd)
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.cwd, ignore_errors=True)

    def run_cli(self, argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin or "")):
            try:
                rc = cli.main(argv)
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue(), err.getvalue()

    def files_text(self):
        t = ""
        for d, _, fs in os.walk(self.home):
            for f in fs:
                if not f.endswith(".bin"):
                    with open(os.path.join(d, f), "rb") as fh:
                        t += fh.read().decode("utf-8", "replace")
        return t

    def assertNoKey(self, *texts):
        for t in texts:
            self.assertNotIn(KEY, t)
            self.assertNotIn(KEY2, t)
            self.assertNotIn(KEY[8:24], t)


class CustomEndpoint(Env):
    def test_add_models_ask_direct(self):
        rc, out, err = self.run_cli(["keys", "own", "add", "custom", "--name", "mylitellm", "--base-url", self.base, "--stdin"], stdin=KEY + "\n")
        self.assertEqual(rc, 0, err)
        self.assertIn("2 models", out)
        self.assertEqual(Fake.seen[0][:3], ("GET", "/v1/models", "Bearer " + KEY))
        save = [b for n, b in self.rec.calls if (b or {}).get("act") == "ring-save"]
        self.assertEqual(save, [{"act": "ring-save", "provider": "custom", "key": KEY, "base": self.base, "name": "mylitellm"}])
        self.assertEqual(op.endpoints()["mylitellm"]["models"], ["fake-gpt", "fake-mini"])

        rc, out2, err2 = self.run_cli(["ask", "-m", "own:mylitellm/fake-gpt", "ping"])
        self.assertEqual(rc, 0, err2)
        self.assertIn("pong from fake-gpt", out2)
        post = [s for s in Fake.seen if s[0] == "POST"][-1]
        self.assertEqual((post[1], post[2], post[3]["model"]), ("/v1/chat/completions", "Bearer " + KEY, "fake-gpt"))

        d = chatcmd.ask("ping", "own:mylitellm/fake-mini", on_text=lambda s: None)   # streamed
        self.assertEqual((d["answer"], d["credits"]), ("pong from fake-mini", 0.0))
        self.assertTrue(Fake.seen[-1][3]["stream"])
        rc, out3, err3 = self.run_cli(["ask", "--json", "-m", "own:mylitellm/fake-gpt", "ping"])
        self.assertEqual(json.loads(out3)["credits"], 0.0)

        rc, out4, err4 = self.run_cli(["keys", "own", "ls", "--json"])
        loc = json.loads(out4)["local"]
        self.assertEqual(loc["endpoints"][0]["name"], "mylitellm")
        self.assertTrue(loc["keys"][0]["hint"].startswith("sk-…"))
        rc, out5, _ = self.run_cli(["keys", "own", "ls"])
        self.assertIn("mylitellm", out5)
        tool = actions.run("own_keys_list", {})
        self.assertIn("mylitellm", tool)
        self.assertNoKey(out, err, out2, err2, out3, err3, out4, out5, tool, json.dumps(d), self.files_text())
        self.assertFalse(any(KEY in " ".join(a) for a in [sys.argv]))

    def test_local_only_sends_nothing(self):
        rc, out, err = self.run_cli(["keys", "own", "add", "custom", "--name", "box", "--base-url", self.base + "/", "--local", "--stdin"],
                                    stdin=KEY + "\n")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.calls, [])
        self.assertIn("this computer", out)
        self.assertEqual(ownkeys.test_slot("box")["models"], 2)            # a local-only key is tested from here
        self.assertEqual(self.rec.calls, [])

    def test_server_not_there_yet_keeps_local(self):
        self.rec.fail = webapi.WebError("not found", 404)
        rc, out, err = self.run_cli(["keys", "own", "add", "custom", "--name", "box", "--base-url", self.base, "--stdin"], stdin=KEY + "\n")
        self.assertEqual(rc, 0, err)
        self.assertIn("did not take it", out)
        self.assertIn("not found", out)
        self.assertEqual(chatcmd.ask("hi", "own:box/fake-gpt")["answer"], "pong from fake-gpt")
        self.assertNoKey(out, err)

    def test_bad_key_error_never_echoes_it(self):
        with self.assertRaises(LpError) as e:
            op.list_remote(self.base, "bearer", ("sk" + "-wrong-0000000000000000"))
        self.assertIn("401", str(e.exception))
        self.assertNotIn(("sk" + "-wrong-0000000000000000"), str(e.exception))

    def test_redirect_not_followed(self):
        bad = "http://127.0.0.1:%d/bad" % self.srv.server_address[1]
        with self.assertRaises(LpError) as e:
            ownkeys.add_custom("hop", bad, KEY, local=True)
        self.assertIn("redirect", str(e.exception))
        self.assertEqual([s[1] for s in Fake.seen], ["/bad/models"])          # the Location was never asked for
        self.assertNotIn("hop", op.endpoints())

    def test_rm_slot_removes_both(self):
        ownkeys.add_custom("box", self.base, KEY)
        d = ownkeys.rm_slot("box")
        self.assertEqual(self.rec.calls[-1][1], {"act": "ring-remove", "slot": "box"})
        self.assertTrue(d["removed"]["key_here"] and d["removed"]["endpoint"] and d["removed"]["server"])
        self.assertEqual((op.endpoints(), op.local_keys()), ({}, {}))
        with self.assertRaises(LpError):
            chatcmd.ask("hi", "own:box/fake-gpt")

    def test_key_never_on_argv(self):
        rc, _, err = self.run_cli(["keys", "own", "add", "custom", "--name", "box", "--base-url", self.base, KEY])
        self.assertNotEqual(rc, 0)
        self.assertEqual(op.endpoints(), {})


class KnownProvider(Env):
    def setUp(self):
        super().setUp()
        self.p = mock.patch.dict(op.PROVIDERS["openai"], {"base": self.base})
        self.p.start()

    def tearDown(self):
        self.p.stop()
        super().tearDown()

    def test_ring_save_and_direct_call(self):
        rc, out, err = self.run_cli(["keys", "own", "add", "openai", "--stdin"], stdin=KEY2 + "\n")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.calls[0][1], {"act": "ring-save", "provider": "openai", "key": KEY2})
        self.assertIn("with LogicPacks", out)
        self.assertTrue(op.local_keys()["OPENAI_API_KEY"]["registered"])
        d = chatcmd.ask("hi", "own:openai/fake-gpt")
        self.assertEqual(d["answer"], "pong from fake-gpt")
        self.assertEqual(Fake.seen[-1][2], "Bearer " + KEY2)
        self.assertNoKey(out, err)

    def test_own_calls_skip_day_limit_and_spent(self):
        ownkeys.add("openai", KEY2, local=True)
        settings.put({"day_credits": 0}, here=True)
        with mock.patch.object(settings, "check_day") as cd, mock.patch.object(settings, "add_spent") as sp:
            self.assertEqual(chatcmd.ask("hi", "own:openai/fake-gpt")["credits"], 0.0)
            c = chatcmd.Conversation("own:openai/fake-mini")
            self.assertEqual(c.send("hi")["answer"], "pong from fake-mini")
        cd.assert_not_called()
        sp.assert_not_called()

    def test_server_failure_keeps_local_and_reports(self):
        self.rec.fail = LpError("the launcher is busy")
        d = ownkeys.add("openai", KEY2)
        self.assertEqual(d["saved"]["server_error"], "the launcher is busy")
        self.assertFalse(d["saved"]["registered"])
        self.assertEqual(chatcmd.ask("hi", "own:openai/fake-mini")["answer"], "pong from fake-mini")
        self.assertNoKey(json.dumps(d))

    def test_models_section_and_use(self):
        ownkeys.add("openai", KEY2, local=True)
        self.assertEqual(self.rec.calls, [])
        rc, out, err = self.run_cli(["models"])
        self.assertEqual(rc, 0, err)
        self.assertIn("Your own keys", out)
        self.assertIn("own:openai/fake-gpt", out)
        self.assertLess(out.index("mock"), out.index("Your own keys"))
        n = len(Fake.seen)
        self.run_cli(["models"])
        self.assertEqual(len(Fake.seen), n)                                   # cached
        rc, out, _ = self.run_cli(["models", "--refresh", "--json"])
        self.assertEqual(len(Fake.seen), n + 1)
        self.assertIn("own:openai/fake-mini", [m["id"] for m in json.loads(out)["own"]])
        rc, out, err = self.run_cli(["models", "use", "own:openai/fake-mini", "--here"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(settings.default_model(), "own:openai/fake-mini")
        self.assertEqual(chatcmd.ask("hi")["answer"], "pong from fake-mini")
        self.assertIsNone(agent._chosen_model())       # the agent falls back to Smarter/Default
        self.assertNoKey(out, err)

    def test_test_and_rm_slot_and_old_acts(self):
        ownkeys.add("openai", KEY2)
        ownkeys.test_slot("openai")
        self.assertEqual(self.rec.calls[-1][1], {"act": "ring-test", "slot": "openai"})
        rc, _, err = self.run_cli(["keys", "own", "rm", "openai"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.calls[-1][1], {"act": "ring-remove", "slot": "openai"})
        self.assertNotIn("OPENAI_API_KEY", op.local_keys())
        self.run_cli(["keys", "own", "rm", "--media"])
        self.assertEqual(self.rec.calls[-1][1], {"act": "remove", "kind": "media"})
        self.run_cli(["keys", "own", "test"])
        self.assertEqual(self.rec.calls[-1][1], {"act": "test", "kind": "coding"})
        self.run_cli(["keys", "own", "add", "openai", "--workspaces", "--stdin"], stdin=KEY2 + "\n")
        self.assertEqual(self.rec.calls[-1][1], {"act": "save", "kind": "coding", "provider": "openai", "key": KEY2})
        self.run_cli(["keys", "own", "add", "replicate", "--media", "--stdin"], stdin=KEY2 + "\n")
        self.assertEqual(self.rec.calls[-1][1], {"act": "save", "kind": "media", "provider": "replicate", "key": KEY2})

    def test_ring_in_ls_is_filtered(self):
        self.rec.answers = {None: {"key": None, "pays": "credits", "ring": [
            {"slot": "openai", "provider": "openai", "hint": "sk-…QRST", "key": KEY2, "sealed": "xx"},
            {"slot": "box", "provider": "custom", "name": "box", "base": "https://llm.example.com/v1", "key": KEY2}]}}
        v = ownkeys.ls()
        self.assertEqual(v["ring"][0], {"slot": "openai", "provider": "openai", "hint": "sk-…QRST"})
        rc, out, _ = self.run_cli(["keys", "own", "ls"])
        self.assertIn("llm.example.com", out)
        self.assertNoKey(json.dumps(v), out, actions.run("own_keys_list", {}))

    def test_providers_table(self):
        names = [r["name"] for r in ownkeys.providers()["providers"]]
        for p in ("openai", "anthropic", "google", "deepseek", "mistral", "groq", "openrouter", "custom"):
            self.assertIn(p, names)
        rc, out, _ = self.run_cli(["keys", "own", "providers"])
        self.assertIn("OpenRouter", out)
        self.assertEqual(ownkeys.VAULT_NAME["gemini"], "GEMINI_API_KEY")
        self.assertEqual(ownkeys.MEDIA_PROVIDERS, ("replicate",))

    def test_add_tool_still_refuses_values(self):
        out = actions.run("own_keys_add", {"provider": "openai", "key": KEY2})
        self.assertTrue(out.startswith("error:"))
        self.assertNoKey(out)


class BaseUrlRules(unittest.TestCase):
    def ok(self, u):
        return op.check_base_url(u)

    def bad(self, u):
        with self.assertRaises(LpError):
            op.check_base_url(u)

    def test_rules(self):
        self.assertEqual(self.ok("https://llm.example.com/v1/"), "https://llm.example.com/v1")
        self.bad("http://llm.example.com/v1")                    # http to a public host
        self.bad("http://8.8.8.8/v1")
        self.ok("http://localhost:11434/v1")
        self.ok("http://127.0.0.1:4000/v1")
        self.ok("http://[::1]:4000/v1")
        self.ok("http://box.tail1234.ts.net:11434/v1")
        self.bad("https://user:pw@llm.example.com/v1")          # userinfo
        self.bad("https://tok@llm.example.com/v1")
        self.bad("https://llm.example.com/v1?x=1")              # query
        self.bad("https://llm.example.com/v1#x")
        self.bad("https://%s/latest" % META)              # link-local (cloud metadata)
        self.bad("http://%s/latest" % META)
        self.bad("https://[fe80::1]/v1")
        self.bad("https://0.0.0.0/v1")
        self.bad("https://[::ffff:%s]/v1" % META)
        self.bad("ftp://llm.example.com/v1")
        self.bad("https://llm.example.com/../v1")
        self.bad("https://llm.example.com:99999/v1")

    def test_resolving_to_link_local_is_refused(self):
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", (META, 0))]):
            with self.assertRaises(LpError):
                op.check_base_url("https://sneaky.example.com/v1", resolve=True)



class RingHiddenTest(unittest.TestCase):
    def test_ring_hidden_says_login(self):
        from lp import ownkeys
        v = ownkeys.view({"ring_hidden": True, "key": None, "pays": "credits"})
        self.assertEqual(v["ring"], [])
        self.assertIn("lp login", ownkeys._text(v))


if __name__ == "__main__":
    unittest.main()
