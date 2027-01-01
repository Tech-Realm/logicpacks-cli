"""lp agent against a fake gateway: multi-step tool use (write, edit, lp), permissions, session save + continue/resume,
and the plain messages when there are no AI tokens (new allowance shape and today's 402/403/429). Usage is shown in tokens."""
import contextlib
import gc
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import agent  # noqa: E402


def call(name, args, cid="c1"):
    return {"tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class Fake:
    """Scripted answers for /chat/completions; each item is a dict (assistant message parts) or (status, body)."""

    def __init__(self):
        self.script, self.requests, self.balance = [], [], "0.500000"
        self.models = [{"id": "deepseek-flash", "kind": "chat", "price_usd": {"in": 1.2, "out": 4.8}}]
        self.check = None           # extra /check fields (providers, market, payg) for the model-choice tests
        self.refuse = set()         # models the gateway answers 403 no_plan for (Default and Smarter without the $1 plan)
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj, headers=None):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer lpk_test":
                    return self._send(401, {"error": {"message": "bad key", "code": "invalid_token"}})
                if self.path.endswith("/models"):
                    return self._send(200, {"data": fake.models})
                if self.path.endswith("/check"):
                    return self._send(200, dict({"ok": True, "balance_usd": float(fake.balance)}, **(fake.check or {})))
                self._send(404, {"error": {"message": "no"}})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.requests.append(body)
                if body.get("model") in fake.refuse:
                    return self._send(403, {"error": {"message": "Default and Smarter come with the $1 plan. Get it at logicpacks.io/access.",
                                                      "type": "permission_error", "code": "no_plan"}})
                item = fake.script.pop(0) if fake.script else {"content": "done"}
                if isinstance(item, tuple):
                    return self._send(item[0], item[1])
                if not body.get("stream"):
                    msg = dict({"role": "assistant", "content": None}, **item)
                    return self._send(200, {"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
                                      {"X-LP-Balance-USD": fake.balance})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("X-LP-Balance-USD", fake.balance)
                self.end_headers()
                chunks = []
                if item.get("content"):
                    for part in (item["content"][:3], item["content"][3:]):
                        chunks.append({"choices": [{"delta": {"content": part}}]})
                for i, tc in enumerate(item.get("tool_calls") or []):
                    a = tc["function"]["arguments"]
                    chunks.append({"choices": [{"delta": {"tool_calls": [{"index": i, "id": tc["id"], "type": "function",
                                                                           "function": {"name": tc["function"]["name"], "arguments": a[:5]}}]}}]})
                    chunks.append({"choices": [{"delta": {"tool_calls": [{"index": i, "function": {"arguments": a[5:]}}]}}]})
                chunks.append({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 50}})
                for c in chunks:
                    self.wfile.write(("data: %s\n\n" % json.dumps(c)).encode())
                self.wfile.write(b"data: [DONE]\n\n")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/ai/v1" % self.srv.server_port


def ns(**kw):
    d = dict(task=[], prompt=None, cont=False, resume=None, list=False, all=False, model=None, auto=False, cwd=None, json=False)
    d.update(kw)
    return types.SimpleNamespace(**d)


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.home = tempfile.mkdtemp(prefix="lpagent-home-")
        self.work = os.path.realpath(tempfile.mkdtemp(prefix="lpagent-work-"))
        self.old = {k: os.environ.get(k) for k in ("LP_HOME", "LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL", "LP_MACHINE_AI", "NO_COLOR")}
        os.environ.update({"LP_HOME": self.home, "LOGICPACKS_API_KEY": "lpk_test", "LOGICPACKS_BASE_URL": self.fake.url, "NO_COLOR": "1"})

    def tearDown(self):
        self.fake.srv.shutdown()
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.work, ignore_errors=True)

    def run_agent(self, **kw):
        gc.collect()   # sockets other tests left behind are collected here, not as ResourceWarnings in this command's stderr
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = agent.cmd_agent(ns(cwd=self.work, **kw))
        return rc, out.getvalue(), err.getvalue()

    def test_three_step_task_with_write_edit_and_lp(self):
        f = os.path.join(self.work, "hello.py")
        self.fake.script = [
            call("write_file", {"path": "hello.py", "content": "print('hello')\n"}),
            call("edit_file", {"path": "hello.py", "old_string": "hello", "new_string": "hello lp"}, "c2"),
            call("bash", {"command": "python3 hello.py"}, "c3"),
            call("lp", {"args": "--version"}, "c4"),
            {"content": "Done: hello.py prints hello lp."},
        ]
        rc, out, _ = self.run_agent(prompt="make hello.py", auto=True)
        self.assertEqual(rc, 0)
        with open(f) as fh:
            self.assertEqual(fh.read(), "print('hello lp')\n")
        last = self.fake.requests[-1]["messages"]
        tool_out = [m["content"] for m in last if m["role"] == "tool"]
        self.assertIn("hello lp", tool_out[2])
        self.assertTrue(tool_out[3].startswith("lp "), tool_out[3])
        self.assertIn("Done: hello.py prints hello lp.", out)
        self.assertEqual(last[0]["role"], "system")
        self.assertIn("lp pack find", last[0]["content"])
        self.assertTrue(self.fake.requests[0]["stream"])
        self.assertEqual(self.fake.requests[0]["model"], "deepseek-flash")
        self.assertIn("tokens left", out)
        self.assertNotIn("$", out.split("Done")[1])

    def test_a_bare_refusal_is_asked_once_more(self):
        self.fake.script = [{"content": "I'm sorry, but I cannot assist with that request."}, {"content": "Here it is."}]
        rc, out, _ = self.run_agent(prompt="fix calc.py", auto=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.fake.requests), 2)
        sent = [m for m in self.fake.requests[1]["messages"] if m["role"] == "assistant"]
        self.assertEqual(sent, [])                 # the refusal is not sent back
        self.assertIn("Here it is.", out)
        self.fake.script = [{"content": "I'm sorry, but I cannot assist with that request."}, {"content": "I'm sorry, but I cannot assist with that request."}]
        rc, out, _ = self.run_agent(prompt="again", auto=True)
        self.assertEqual(len(self.fake.requests), 4)      # only once per turn

    def test_dangerous_steps_need_approval(self):
        self.fake.script = [call("write_file", {"path": "x.txt", "content": "no"}), {"content": "I wanted to write x.txt."}]
        rc, out, err = self.run_agent(prompt="write x")
        self.assertEqual(rc, agent.DENIED_EXIT)            # r2-cli-agent-print-denied-exits-zero: a script notices nothing was done
        self.assertIn("1 step was not run without --auto", err)
        self.assertIn("--auto", err)
        self.assertFalse(os.path.exists(os.path.join(self.work, "x.txt")))
        tool = [m for m in self.fake.requests[-1]["messages"] if m["role"] == "tool"][0]
        self.assertTrue(tool["content"].startswith("denied"))
        # read-only tools and read-only lp commands run without asking
        self.fake.script = [call("lp", {"args": "pack find pdf --help"}), call("read_file", {"path": "."}, "c2"), {"content": "ok"}]
        self.run_agent(prompt="look")
        tools = [m["content"] for m in self.fake.requests[-1]["messages"] if m["role"] == "tool"]
        self.assertFalse(any(t.startswith("denied") for t in tools[-2:]), tools)

    def test_denied_steps_in_json(self):
        self.fake.script = [call("write_file", {"path": "x.txt", "content": "no"}), {"content": "I wanted to write x.txt."}]
        rc, out, _ = self.run_agent(prompt="write x", json=True)
        d = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((rc, d["ok"], len(d["denied"])), (agent.DENIED_EXIT, False, 1))
        self.assertIn("--auto", d["error"])

    def test_no_task_and_no_folder_are_refused_before_any_call(self):
        """r3-cli-agent-whitespace-task-charged, r2-cli-agent-cwd-missing-folder-accepted: nothing is sent, nothing saved."""
        for p in ("", "   ", "\n\t "):
            with self.assertRaises(agent.LpError) as e:
                self.run_agent(prompt=p)
            self.assertIn("no task", str(e.exception))
        missing = os.path.join(self.work, "nope", "dir")
        with self.assertRaises(agent.LpError) as e:
            agent.cmd_agent(ns(cwd=missing, prompt="run pwd", auto=True))
        self.assertIn("no such folder", str(e.exception))
        self.assertEqual(self.fake.requests, [])
        self.assertFalse(os.path.exists(os.path.join(self.home, "agent")) and os.listdir(os.path.join(self.home, "agent")))

    def test_interactive_answers(self):
        ui = agent.UI(interactive=True)
        answers = iter(["n", "a"])
        import builtins
        orig = builtins.input
        builtins.input = lambda *_: next(answers)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(ui.approve("bash", {}, "$ rm -rf x"))
                self.assertTrue(ui.approve("bash", {}, "$ ls"))
                self.assertTrue(ui.approve("bash", {}, "$ ls again"))   # always: no question
        finally:
            builtins.input = orig
        self.assertTrue(agent.lp_is_read_only("pack find invoices"))
        self.assertTrue(agent.lp_is_read_only("gpu launch --help"))
        self.assertFalse(agent.lp_is_read_only("gpu launch --gpu 3060"))
        self.assertFalse(agent.lp_is_read_only("deploy"))

    def test_session_continue_and_resume(self):
        self.fake.script = [{"content": "First answer."}]
        self.run_agent(prompt="remember the word kiwi")
        sid = agent.list_sessions(self.work)[0]["id"]
        self.fake.script = [{"content": "kiwi"}]
        rc, out, _ = self.run_agent(prompt="what word?", cont=True)
        msgs = self.fake.requests[-1]["messages"]
        self.assertIn("remember the word kiwi", [m.get("content") for m in msgs])
        self.assertEqual(len(agent.list_sessions(self.work)), 1)
        self.fake.script = [{"content": "still kiwi"}]
        self.run_agent(prompt="again?", resume=sid[-4:])
        s = agent.load_session(sid)
        self.assertEqual([m["content"] for m in s["messages"] if m["role"] == "user"],
                         ["remember the word kiwi", "what word?", "again?"])
        rc, out, _ = self.run_agent(list=True)
        self.assertIn(sid, out)
        if hasattr(os, "symlink"):              # the same folder through a symlink finds the same sessions (--continue)
            link = os.path.join(tempfile.mkdtemp(), "link")
            try:
                os.symlink(self.work, link)
            except OSError:
                return
            self.assertEqual([x["id"] for x in agent.list_sessions(link)], [sid])

    def test_interrupted_tool_round_is_repaired(self):
        s = {"id": "t", "cwd": self.work, "messages": [{"role": "user", "content": "x"}, dict({"role": "assistant"}, **call("bash", {"command": "ls"}))]}
        a = agent.Agent(agent.Gateway(), s, agent.UI(auto=True))
        a._repair()
        self.assertEqual(s["messages"][-1], {"role": "tool", "tool_call_id": "c1", "content": "not run: interrupted"})

    def test_no_tokens_new_shape(self):
        self.fake.script = [(402, {"error": {"message": "allowance used", "code": "allowance_used", "resets_at": 1893456000,
                                             "request_grant_url": "https://logicpacks.io/access#grant",
                                             "subscription": {"status": "coming_soon"}, "tokens_left": 0, "tokens_total": 2000000}})]
        rc, out, err = self.run_agent(prompt="hi")
        self.assertEqual(rc, 3)
        self.assertIn("No AI tokens left.", err)
        self.assertIn("Used 2M of 2M tokens.", err)
        self.assertIn("Usage resets: ", err)
        self.assertIn("Apply for an AI grant: https://logicpacks.io/access#grant", err)
        self.assertIn("More AI: the plan or pay-as-you-go at https://logicpacks.io/access", err)
        self.assertNotIn("coming soon", err)
        self.assertNotIn("$", err)

    def test_no_tokens_todays_errors(self):
        self.fake.script = [(403, {"error": {"message": "AI models ... logicpacks.io/access.", "code": "not_enabled"}})]
        rc, _, err = self.run_agent(prompt="hi")
        self.assertEqual(rc, 3)
        self.assertIn("No AI tokens yet.", err)
        self.assertIn("Apply for an AI grant: https://logicpacks.io/access", err)
        self.assertIn("More AI: the plan or pay-as-you-go at https://logicpacks.io/access", err)
        self.assertNotIn("coming soon", err)
        self.fake.script = [(402, {"error": {"message": "out of credits", "code": "out_of_credits", "balance_usd": 0}})]
        rc, _, err = self.run_agent(prompt="hi")
        self.assertIn("No AI tokens left.", err)
        self.assertNotIn("$", err)
        self.fake.script = [(429, {"error": {"message": "daily limit ($0.25)", "code": "account_day_cap"}})]
        rc, _, err = self.run_agent(prompt="hi")
        self.assertIn("Usage resets: ", err)
        self.assertNotIn("$", err)

    def test_documented_used_up_shape(self):
        # logicpacks-access: {"error": {message, type, code, limit, resets_at, resets_in_s, request_grant_url, subscription}}
        self.fake.script = [(429, {"error": {"message": "This key reached its daily limit.", "type": "rate_limit_error", "code": "key_day_limit",
                                             "limit": "daily", "resets_at": "2026-12-18T00:00:00Z", "resets_in_s": 85750,
                                             "request_grant_url": "https://logicpacks.io/access?request=ai", "subscription": "coming_soon"}})]
        rc, _, err = self.run_agent(prompt="hi")
        self.assertEqual(rc, 3)
        self.assertIn("Today's AI tokens are used up.", err)
        self.assertIn("Usage resets: ", err)
        self.assertIn("Apply for an AI grant: https://logicpacks.io/access?request=ai", err)
        self.assertIn("More AI: the plan or pay-as-you-go at https://logicpacks.io/access", err)
        self.assertNotIn("coming soon", err)
        self.fake.script = [(403, {"error": {"message": "no grant", "code": "not_enabled", "limit": "no_grant", "resets_at": None,
                                             "request_grant_url": "https://logicpacks.io/access?request=ai", "subscription": "coming_soon"}})]
        rc, _, err = self.run_agent(prompt="hi")
        self.assertEqual(err.strip().splitlines()[:2], ["No AI tokens yet.", "Apply for an AI grant: https://logicpacks.io/access?request=ai"])
        self.assertNotIn("Usage resets", err)
        self.fake.script = [(503, {"error": {"message": "daily ceiling", "code": "daily_ceiling", "limit": "daily",
                                             "resets_at": "2026-12-18T00:00:00Z", "subscription": "coming_soon"}})]
        rc, _, err = self.run_agent(prompt="hi")
        self.assertEqual(rc, 3)
        self.assertIn("paused for today", err)
        self.assertEqual(len(self.fake.requests), 3)     # not retried

    def test_tokens_left_uses_the_access_rate(self):
        g = agent.Gateway(key="lpk_test", base=self.fake.url)
        g.balance_usd = 1.0
        self.assertEqual(g.tokens_left(), (450000, None))
        g.allow.update(tokens_left=1200000, tokens_total=2000000)
        self.assertEqual(agent.fmt_tokens(g.tokens_left()[0]), "1.2M")

    def test_rate_limit_is_retried(self):
        self.fake.script = [(429, {"error": {"message": "too many requests", "code": "rate_limited"}}), {"content": "ok after retry"}]
        rc, out, _ = self.run_agent(prompt="hi")
        self.assertEqual(rc, 0)
        self.assertIn("ok after retry", out)

    def test_tools_direct(self):
        t = agent.Tools(self.work, agent.UI())
        p = os.path.join(self.work, "a.txt")
        with open(p, "w") as f:
            f.write("one\ntwo\none\n")
        self.assertIn("appears 2 times", t.run("edit_file", {"path": "a.txt", "old_string": "one", "new_string": "1"}))
        self.assertIn("2 replacements", t.run("edit_file", {"path": "a.txt", "old_string": "one", "new_string": "1", "replace_all": True}))
        self.assertIn("a.txt:2: two", t.run("grep", {"pattern": "tw."}))
        self.assertIn("a.txt", t.run("glob", {"pattern": "*.txt"}))
        self.assertIn("     2\ttwo", t.run("read_file", {"path": "a.txt"}))
        self.assertIn("stopped after 1 s timeout", t.run("bash", {"command": "sleep 5", "timeout": 1}))
        self.assertIn("[exit code 3]", t.run("bash", {"command": "exit 3"}))

    def test_json_and_compact(self):
        self.fake.script = [{"content": "a"}, {"content": "b"}]
        self.run_agent(prompt="one")
        self.run_agent(prompt="two", cont=True)
        s = agent.list_sessions(self.work)[0]
        a = agent.Agent(agent.Gateway(), s, agent.UI(auto=True), quiet=True)
        self.fake.script = [{"content": "SUMMARY: words one and two"}]
        self.assertIn("compacted", a.compact())
        self.assertIn("SUMMARY", agent.load_session(s["id"])["messages"][0]["content"])
        self.fake.script = [{"content": "fine"}]
        rc, out, _ = self.run_agent(prompt="three", cont=True, json=True)
        d = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((d["ok"], d["answer"]), (True, "fine"))


# what the live gateway answered QA 96 (r2 bug, 1.0.39): /v1/models lists Default and Smarter (pay as you go gives them a price) while
# the account has no $1 plan, so a call on them is 403 no_plan; /check (lp ai check) lists only the DeepSeek models it can use
MARKET_ROWS = [{"id": "mistral-5-nano", "kind": "chat", "label": "Smarter", "provider": "logicpacks", "price_usd": {}, "payg_usd": {"in": 0.1}},
               {"id": "gpt-oss-20b", "kind": "chat", "label": "Default", "provider": "logicpacks", "price_usd": {}, "payg_usd": {"in": 0.1}},
               {"id": "deepseek-flash", "kind": "chat", "provider": "logicpacks", "price_usd": {"in": 1.2, "out": 4.8}},
               {"id": "deepseek-v4-pro", "kind": "chat", "provider": "logicpacks", "price_usd": {"in": 2.0, "out": 8.0}}]
NO_PLAN_CHECK = {"providers": {"logicpacks": {"configured": True, "models": ["deepseek-flash", "deepseek-v4-pro", "flux-2"]}},
                 "market": None, "payg": {"left_usd": 0}}


class AgentModelChoiceTest(unittest.TestCase):
    """r2-cli-agent-default-model-unusable: the default comes from the models this account can use, /model list shows only those, and a
    refusal of the picked model says so plainly and moves on to a usable one."""
    tearDown, run_agent = AgentTest.tearDown, AgentTest.run_agent

    def setUp(self):
        AgentTest.setUp(self)
        self.fake.models = [dict(m) for m in MARKET_ROWS]
        self.fake.check = json.loads(json.dumps(NO_PLAN_CHECK))
        self.fake.refuse = {"mistral-5-nano", "gpt-oss-20b"}

    def test_default_is_a_model_the_account_can_use(self):
        self.fake.script = [{"content": "Hi there."}]
        rc, out, err = self.run_agent(prompt="Say hi")
        self.assertEqual(rc, 0, err)
        self.assertEqual([r["model"] for r in self.fake.requests], ["deepseek-flash"])
        self.assertIn("Hi there.", out)
        self.assertNotIn("$1 plan", out + err)

    def test_smarter_stays_the_default_with_the_plan(self):
        self.fake.check["market"] = {"state": "ok", "models": [{"id": "gpt-oss-20b"}, {"id": "mistral-5-nano"}]}
        self.fake.refuse = set()
        self.run_agent(prompt="Say hi")
        self.assertEqual(self.fake.requests[0]["model"], "mistral-5-nano")

    def test_pay_as_you_go_credits_make_the_listed_ones_usable(self):
        self.fake.check["payg"] = {"left_usd": 3.5}
        self.fake.refuse = set()
        self.run_agent(prompt="Say hi")
        self.assertEqual(self.fake.requests[0]["model"], "mistral-5-nano")

    def test_refused_default_moves_on_to_a_usable_model(self):
        self.fake.check = {}        # an older gateway: /check has no providers, so the listed Smarter is tried first
        self.fake.script = [{"content": "Hi there."}]
        rc, out, err = self.run_agent(prompt="Say hi")
        self.assertEqual(rc, 0, err)
        self.assertEqual([r["model"] for r in self.fake.requests], ["mistral-5-nano", "gpt-oss-20b", "deepseek-flash"])
        self.assertIn("mistral-5-nano isn't available to this account: no $1 plan, and no AI credits that pay for it. Using gpt-oss-20b.", out)
        self.assertIn("Using deepseek-flash.", out)
        self.assertIn("Hi there.", out)
        self.assertNotIn("logicpacks.io/access", out + err)
        self.assertEqual(agent.list_sessions(self.work)[0]["model"], "deepseek-flash")   # the session keeps the one that answered

    def test_a_saved_setting_the_account_cant_use_moves_on(self):
        old = agent._chosen_model
        agent._chosen_model = lambda: "mistral-5-nano"
        try:
            self.fake.script = [{"content": "ok"}]
            rc, out, err = self.run_agent(prompt="Say hi")
        finally:
            agent._chosen_model = old
        self.assertEqual(rc, 0, err)
        self.assertEqual([r["model"] for r in self.fake.requests], ["mistral-5-nano", "deepseek-flash"])

    def test_a_chosen_model_gives_a_plain_error_and_names_the_usable_ones(self):
        with self.assertRaises(agent.LpError) as c:
            self.run_agent(prompt="Say hi", model="mistral-5-nano")
        msg = str(c.exception)
        self.assertIn("mistral-5-nano isn't available to this account: no $1 plan, and no AI credits that pay for it.", msg)
        self.assertIn("Models you can use: deepseek-flash, deepseek-v4-pro", msg)
        self.assertNotIn("logicpacks.io/access", msg)
        self.assertEqual([r["model"] for r in self.fake.requests], ["mistral-5-nano"])

    def test_labels_name_the_gateway_ids(self):
        self.fake.refuse = set()
        self.run_agent(prompt="Say hi", model="smarter")
        self.run_agent(prompt="Say hi", model="Default")
        self.assertEqual([r["model"] for r in self.fake.requests], ["mistral-5-nano", "gpt-oss-20b"])

    def test_ai_credits_pay_for_default_and_smarter_when_there_are_some(self):
        # the live gateway since 29 Dec: no DeepSeek on credits, Default and Smarter "AI credits" rows (QA 96, read 22:50 UTC)
        self.fake.models = [{"id": "gpt-oss-20b", "kind": "chat", "label": "Default", "unit": "AI credits", "price_usd": {}, "payg_usd": {"in": 0.1}},
                            {"id": "mistral-5-nano", "kind": "chat", "label": "Smarter", "unit": "AI credits", "price_usd": {}, "payg_usd": {"in": 0.1}}]
        self.fake.check = {"providers": {"logicpacks": {"configured": True, "models": []}}, "market": None, "balance_usd": 0.99,
                           "payg": {"on": True, "left_usd": 0.0, "add_url": "https://logicpacks.io/access/?credits=1"}}
        self.fake.refuse = set()
        self.run_agent(prompt="Say hi")
        self.assertEqual(self.fake.requests[0]["model"], "mistral-5-nano")

    def test_no_usable_model_is_said_plainly(self):
        self.fake.models = [m for m in self.fake.models if m["id"] in self.fake.refuse]
        for m in self.fake.models:
            m["unit"] = "AI credits"
        self.fake.balance = "0"
        self.fake.check = {"providers": {"logicpacks": {"configured": True, "models": []}}, "market": None,
                           "payg": {"on": True, "left_usd": 0.0, "add_url": "https://logicpacks.io/access/?credits=1"}}
        with self.assertRaises(agent.LpError) as c:
            self.run_agent(prompt="Say hi")
        msg = str(c.exception)
        self.assertIn("No model on this account can answer right now. Add credits: https://logicpacks.io/access/?credits=1", msg)
        self.assertNotIn("Get it at", msg)
        self.assertEqual(len(self.fake.requests), 1)       # one try: nothing else to move on to

    def test_model_list_shows_only_usable_models(self):
        s = {"id": "t", "cwd": self.work, "messages": [], "model": "deepseek-flash"}
        a = agent.Agent(agent.Gateway(), s, agent.UI(auto=True))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            agent.slash(a, "/model list")
            agent.slash(a, "/model mistral-5-nano")
        listed = out.getvalue()
        self.assertIn("deepseek-flash", listed)
        self.assertIn("deepseek-v4-pro", listed)
        self.assertNotIn("gpt-oss-20b", listed.split("isn't one")[0])
        self.assertIn("mistral-5-nano isn't one this account can use; models: deepseek-flash, deepseek-v4-pro", listed)
        self.assertEqual(s["model"], "deepseek-flash")


if __name__ == "__main__":
    unittest.main()
