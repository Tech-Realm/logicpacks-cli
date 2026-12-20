"""lp machine t3 / share / shares / unshare / ai-key against a fake machines API: the exact request bodies the machines
server reads, the machine from LP_MACHINE inside a machine, invite links shown when mail is not set up, the AI key never
printed to agents, the MCP tools, and lp agent turning 'make another workspace in ~/x and share it with a@b.c' into them."""
import contextlib
import gc
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import cli  # noqa: E402
from lp.machine import t3  # noqa: E402
from lp.util import LpError  # noqa: E402

TOKEN = "lpd_test_token"
AIKEY = "lpk_" + "s3cr3t" * 6


class FakeMachines:
    """The machines API routes for workspaces, shares and AI keys (Bearer LPD_TOKEN)."""

    def __init__(self):
        self.calls, self.no_open, self.fail_activity_after, self.mailed = [], False, None, False
        self.activity_calls = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"null") if n else None
                u = urllib.parse.urlparse(self.path)
                fake.calls.append({"method": self.command, "path": u.path, "query": urllib.parse.parse_qs(u.query),
                                   "auth": self.headers.get("Authorization"), "body": body})
                if self.headers.get("Authorization") != "Bearer " + TOKEN:
                    return self._send(401, {"error": "sign in"})
                code, obj = fake.route(self.command, u.path, urllib.parse.parse_qs(u.query), body)
                self._send(code, obj)

            do_GET = do_POST = do_DELETE = _any

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_port

    def route(self, method, path, q, b):
        p = path.split("/")[3:]          # /v1/machines/<m>/...
        if not p or p[0] != "box1":
            return 404, {"error": "no machine named %s" % (p[0] if p else "")}
        rest = p[1:]
        inv = {"id": "s1a2b3", "role": "developer", "state": "pending", "opens": 0, "mail": {"sent": self.mailed, "why": "off"},
               "link": "https://box1-8140-ahmed.apps.example/__lpm/share?s=s1a2b3.xyz"}
        if rest == ["t3"] and method == "POST":
            out = {"id": "w1", "port": 8140, "folder": b.get("folder") or "/home/agent/workspace/scratch-1",
                   "url": "https://box1-8140-ahmed.apps.example/__lpm/t?tk=abc#/pair",
                   "address": "box1-8140-ahmed.apps.example"}
            if b.get("share"):
                out["invite"] = dict(inv, email=b["share"].get("email"), role=b["share"]["role"])
            return 200, out
        if rest == ["t3"] and method == "GET":
            return 200, {"instances": [{"id": "w1", "port": 8140, "folder": "/home/agent/x", "title": "x", "state": "running"}]}
        if rest[:1] == ["t3"] and rest[2:] == ["stop"]:
            return 200, {"ok": True, "id": rest[1]}
        if rest[:1] == ["t3"] and rest[2:] == ["open"]:
            if self.no_open:
                return 404, {"error": "no route"}
            return 200, {"url": "https://box1-8140-ahmed.apps.example/__lpm/t?tk=fresh"}
        if rest[:1] == ["t3"] and rest[2:] == ["activity"]:
            self.activity_calls += 1
            if self.fail_activity_after and self.activity_calls > self.fail_activity_after:
                return 500, {"error": "stop here"}
            since = float((q.get("since") or ["0"])[0])
            rows = [r for r in ({"at": 100.0, "client": "@ben", "action": "turn", "detail": "opencode: add tests"},
                                {"at": 200.0 + self.activity_calls, "client": "owner", "action": "terminal", "detail": "git push"})
                    if r["at"] > since]
            return 200, {"activity": rows, "shares": [{"id": "s1a2b3", "accepted_by": "ben", "role": "developer", "opened": 1,
                                                       "opens": 3, "last_seen": "2026-12-17 10:00"}]}
        if rest == ["shares"] and method == "POST":
            return 200, dict(inv, role=b["role"], email=b.get("email"), handle=b.get("handle"))
        if rest == ["shares"] and method == "GET":
            return 200, {"invites": [dict(inv, email="a@b.c", target="t3:w1",
                                          activity=[{"at": 100.0, "client": "@ben", "action": "turn"}] if q.get("activity") else None)],
                         "mail": {"ok": False}}
        if rest == ["shares"] and method == "DELETE":
            return 200, {"ok": True}
        if rest == ["ai-keys"] and method == "POST":
            return 200, {"label": b["label"], "key": AIKEY, "hint": "lpk_s3...cr3t"}
        if rest == ["ai-keys"] and method == "GET":
            return 200, {"keys": [{"label": "ci", "hint": "lpk_s3...cr3t", "created": "2026-12-17"}]}
        if rest == ["ai-keys"] and method == "DELETE":
            return 200, {"ok": True}
        return 404, {"error": "no route"}


ENV_KEYS = ("LPM_API", "LPD_TOKEN", "LP_MACHINE", "LP_HOME", "HOME", "USERPROFILE", "LP_MASTER_BACKEND", "LP_AGENT", "LP_T3_FOLLOW_SEC",
            "LP_NO_UPDATE_CHECK", "LP_NO_NOTICES", "LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL", "NO_COLOR")


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = FakeMachines()
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpt3-"))
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.old = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ("LP_AGENT", "LOGICPACKS_API_KEY", "LOGICPACKS_BASE_URL"):
            os.environ.pop(k, None)
        os.environ.update({"LPM_API": self.fake.url, "LPD_TOKEN": TOKEN, "LP_MACHINE": "box1", "HOME": self.home, "USERPROFILE": self.home,   # ~ on Windows
                           "LP_HOME": os.path.join(self.tmp, "lphome"), "LP_MASTER_BACKEND": "file",
                           "LP_NO_UPDATE_CHECK": "1", "LP_NO_NOTICES": "1"})

    def tearDown(self):
        self.fake.srv.shutdown()
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lp(self, *args):
        gc.collect()   # sockets other tests left behind are collected here, not as ResourceWarnings in this command's stderr
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def last(self):
        return self.fake.calls[-1]


class WorkspaceTest(Base):
    def test_new_folder_share_json_exact_body(self):
        rc, out, err = self.lp("machine", "t3", "new", "--folder", "~/x", "--share", "a@b.c", "--json")
        self.assertEqual(rc, 0, err)
        c = self.last()
        self.assertEqual((c["method"], c["path"], c["auth"]), ("POST", "/v1/machines/box1/t3", "Bearer " + TOKEN))
        self.assertEqual(c["body"], {"folder": os.path.join(self.home, "x"), "share": {"email": "a@b.c", "role": "developer"}})
        d = json.loads(out)
        self.assertTrue(d["url"].startswith("https://box1-8140-"))
        self.assertIn("/__lpm/share?s=", d["invite"]["link"])

    def test_new_text_prints_url_and_link_when_not_mailed(self):
        rc, out, _ = self.lp("machine", "t3", "new", "--folder", "~/x", "--share", "@Ben", "--role", "viewer", "--title", "X app")
        self.assertEqual(rc, 0)
        self.assertEqual(self.last()["body"], {"folder": os.path.join(self.home, "x"), "title": "X app",
                                               "share": {"handle": "ben", "role": "viewer"}})
        self.assertIn("open (sign-in link, 10 min): https://box1-8140-ahmed.apps.example/__lpm/t?tk=abc#/pair", out)
        self.assertIn("invite link for @ben (viewer): https://box1-8140-ahmed.apps.example/__lpm/share?s=s1a2b3.xyz", out)
        self.assertIn("not emailed", out)
        self.fake.mailed = True
        rc, out, _ = self.lp("machine", "t3", "new", "--folder", "~/x", "--share", "a@b.c")
        self.assertIn("emailed to a@b.c", out)
        self.assertIn("invite link for a@b.c", out)

    def test_other_sources(self):
        self.lp("machine", "t3", "new", "--scratch", "--json")
        self.assertEqual(self.last()["body"], {"scratch": True})
        self.lp("machine", "t3", "new", "--git", "https://github.com/o/r", "--json")
        self.assertEqual(self.last()["body"], {"git": "https://github.com/o/r"})
        self.lp("machine", "t3", "new", "--zip", "~/up/p.zip", "--json")
        self.assertEqual(self.last()["body"], {"zip": os.path.join(self.home, "up", "p.zip")})
        n = len(self.fake.calls)
        rc, _, err = self.lp("machine", "t3", "new", "--scratch", "--git", "https://x/y")
        self.assertNotEqual(rc, 0)
        self.assertIn("pick one", err)
        self.assertEqual(len(self.fake.calls), n)
        rc, _, err = self.lp("machine", "t3", "new", "--folder", "/tmp", "--share", "not an address")
        self.assertNotEqual(rc, 0)
        self.assertEqual(len(self.fake.calls), n)

    def test_from_a_laptop_paths_are_the_machines_home(self):
        os.environ.pop("LP_MACHINE")
        self.lp("machine", "t3", "new", "--machine", "box1", "--folder", os.path.join(self.home, "proj", "a"), "--json")
        self.assertEqual(self.last()["path"], "/v1/machines/box1/t3")
        self.assertEqual(self.last()["body"], {"folder": "~/proj/a"})
        self.lp("machine", "t3", "new", "--machine", "box1", "--folder", "/srv/data", "--json")
        self.assertEqual(self.last()["body"], {"folder": "/srv/data"})

    def test_default_folder_inside_a_machine_is_here(self):
        d = os.path.join(self.home, "here")
        os.makedirs(d)
        cwd = os.getcwd()
        os.chdir(d)
        try:
            self.lp("machine", "t3", "new", "--json")
        finally:
            os.chdir(cwd)
        self.assertEqual(self.last()["body"], {"folder": d})

    def test_ls_stop_open(self):
        rc, out, _ = self.lp("machine", "t3", "ls")
        self.assertEqual(rc, 0)
        self.assertIn("w1", out)
        self.assertIn("/home/agent/x", out)
        self.assertEqual(self.last()["method"] + " " + self.last()["path"], "GET /v1/machines/box1/t3")
        rc, out, _ = self.lp("machine", "t3", "stop", "w1")
        self.assertEqual(self.last()["method"] + " " + self.last()["path"], "POST /v1/machines/box1/t3/w1/stop")
        rc, out, _ = self.lp("machine", "t3", "open", "w1")
        self.assertIn("tk=fresh", out)
        self.assertEqual(self.last()["path"], "/v1/machines/box1/t3/w1/open")

    def test_open_without_an_open_route_reuses_the_folder(self):
        self.fake.no_open = True
        rc, out, _ = self.lp("machine", "t3", "open", "w1", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(self.last()["method"] + " " + self.last()["path"], "POST /v1/machines/box1/t3")
        self.assertEqual(self.last()["body"], {"folder": "/home/agent/x"})
        self.assertIn("url", json.loads(out))
        rc, _, err = self.lp("machine", "t3", "open", "nope")
        self.assertNotEqual(rc, 0)
        self.assertIn("no project nope", err)

    def test_activity_and_follow(self):
        rc, out, _ = self.lp("machine", "t3", "activity", "w1")
        self.assertEqual(rc, 0)
        self.assertIn("@ben", out)
        self.assertIn("opencode: add tests", out)
        self.assertIn("3 opens", out)
        os.environ["LP_T3_FOLLOW_SEC"] = "0"
        self.fake.fail_activity_after, self.fake.activity_calls = 3, 1
        n = len(self.fake.calls)
        rc, out, err = self.lp("machine", "t3", "activity", "w1", "--follow")
        self.assertNotEqual(rc, 0)          # the fake stops answering on the 3rd poll
        polls = [c for c in self.fake.calls[n:] if c["path"].endswith("/activity")]
        self.assertEqual(polls[0]["query"], {})
        self.assertEqual(polls[1]["query"], {"since": ["202.0"]})
        self.assertIn("git push", out)

    def test_workspace_is_machine(self):   # lp workspace = lp machine (the new name): same calls, same JSON
        for args in (("t3", "ls", "--json"), ("ai-key", "ls", "--json"), ("shares", "--json")):
            n = len(self.fake.calls)
            r1 = self.lp("machine", *args)
            c1 = [(c["method"], c["path"]) for c in self.fake.calls[n:]]
            n = len(self.fake.calls)
            r2 = self.lp("workspace", *args)
            c2 = [(c["method"], c["path"]) for c in self.fake.calls[n:]]
            self.assertEqual(r1, r2, args)
            self.assertEqual(c1, c2, args)
        from lp import cli as lpcli
        self.assertIn("workspace (machine)", lpcli.build_parser().format_help())

    def test_foreign_machine(self):
        rc, _, err = self.lp("machine", "t3", "ls", "--machine", "other")
        self.assertNotEqual(rc, 0)
        self.assertIn("no machine named other", err)


class ShareTest(Base):
    def test_share_workspace_and_port(self):
        rc, out, _ = self.lp("machine", "share", "t3:w1", "@Ben")
        self.assertEqual(rc, 0)
        c = self.last()
        self.assertEqual((c["method"], c["path"]), ("POST", "/v1/machines/box1/shares"))
        self.assertEqual(c["body"], {"target": "t3:w1", "t3": "w1", "handle": "ben", "role": "viewer"})
        self.assertIn("/__lpm/share?s=", out)
        self.lp("machine", "share", "3000", "a@b.c", "--role", "developer", "--json")
        self.assertEqual(self.last()["body"], {"target": "3000", "port": 3000, "email": "a@b.c", "role": "developer"})
        rc, _, err = self.lp("machine", "share", "w1", "a@b.c")
        self.assertNotEqual(rc, 0)
        self.assertIn("t3:<id>", err)

    def test_shares_and_unshare(self):
        rc, out, _ = self.lp("machine", "shares", "--activity")
        self.assertEqual(rc, 0)
        self.assertEqual(self.last()["query"], {"activity": ["1"]})
        self.assertIn("a@b.c", out)
        self.assertIn("@ben", out)
        self.assertIn("mail is not set up", out)
        rc, out, _ = self.lp("machine", "shares", "--json")
        self.assertEqual(self.last()["query"], {})
        self.assertEqual(json.loads(out)["invites"][0]["id"], "s1a2b3")
        rc, out, _ = self.lp("machine", "unshare", "s1a2b3")
        self.assertEqual((self.last()["method"], self.last()["body"]), ("DELETE", {"id": "s1a2b3"}))


class AiKeyTest(Base):
    def test_new_goes_to_a_file_not_the_output(self):
        rc, out, err = self.lp("machine", "ai-key", "new", "ci")
        self.assertEqual(rc, 0, err)
        self.assertEqual((self.last()["method"], self.last()["path"], self.last()["body"]),
                         ("POST", "/v1/machines/box1/ai-keys", {"label": "ci"}))
        self.assertNotIn(AIKEY, out + err)
        f = os.path.join(os.environ["LP_HOME"], "ai-keys", "ci.env")
        self.assertIn(f, out)
        with open(f) as fh:
            self.assertEqual(fh.read(), "LOGICPACKS_API_KEY=%s\n" % AIKEY)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)
        rc, out, _ = self.lp("machine", "ai-key", "new", "ci2", "--json")
        d = json.loads(out)
        self.assertNotIn("key", d)
        self.assertNotIn(AIKEY, out)
        self.assertTrue(d["file"].endswith("ci2.env"))

    def test_show_prints_once(self):
        rc, out, _ = self.lp("machine", "ai-key", "new", "ci", "--show")
        self.assertIn(AIKEY, out)
        self.assertIn("shown once", out)

    def test_ls_and_revoke(self):
        rc, out, _ = self.lp("machine", "ai-key", "ls")
        self.assertIn("ci", out)
        self.assertEqual(self.last()["method"], "GET")
        self.lp("machine", "ai-key", "revoke", "ci")
        self.assertEqual((self.last()["method"], self.last()["body"]), ("DELETE", {"label": "ci"}))


class McpTest(unittest.TestCase):
    def test_tools_listed_and_mapped(self):
        from lp import mcp
        names = {t["name"] for t in mcp.TOOLS}
        for n in ("machine_t3_new", "machine_t3_list", "machine_share", "machine_shares", "machine_ai_key_new"):
            self.assertIn(n, names)
            self.assertIn(n, mcp.HANDLERS)
        seen = []
        M = types.SimpleNamespace(_json=lambda args, **kw: seen.append(args) or {})
        h = t3.mcp_handlers(M)
        h["machine_t3_new"]({"folder": "~/x", "share": "a@b.c", "role": "developer"})
        h["machine_share"]({"target": "t3:w1", "who": "@ben"})
        h["machine_shares"]({"activity": True})
        h["machine_ai_key_new"]({"label": "ci", "machine": "box1"})
        h["machine_t3_list"]({})
        self.assertEqual(seen, [["machine", "t3", "new", "--folder", "~/x", "--share", "a@b.c", "--role", "developer"],
                                ["machine", "share", "t3:w1", "@ben"], ["machine", "shares", "--activity"],
                                ["machine", "ai-key", "new", "ci", "--machine", "box1"], ["machine", "t3", "ls"]])

    def test_who_and_target(self):
        self.assertEqual(t3.who_body("A@B.co", "developer"), {"email": "a@b.co", "role": "developer"})
        self.assertEqual(t3.who_body("@x_y"), {"handle": "x_y", "role": "viewer"})
        with self.assertRaises(LpError):
            t3.who_body("a@b.c", "admin")
        with self.assertRaises(LpError):
            t3.target_body("t3:")
        self.assertEqual(t3.target_body("8140"), {"target": "8140", "port": 8140})


class AgentWorkspaceTest(Base):
    """lp agent, asked to make another workspace and share it, runs `lp machine t3 new ... --share` against the machine."""

    def test_agent_makes_and_shares_a_workspace(self):
        from lp import agent
        from tests.test_agent import Fake, call, ns
        gw = Fake()
        os.environ.update({"LOGICPACKS_API_KEY": "lpk_test", "LOGICPACKS_BASE_URL": gw.url, "NO_COLOR": "1"})
        work = os.path.join(self.home, "work")
        os.makedirs(work)
        gw.script = [call("lp", {"args": "machine t3 new --folder ~/x --share a@b.c --role developer"}),
                     {"content": "Workspace ready: https://box1-8140-ahmed.apps.example/__lpm/t?tk=abc#/pair"}]
        real = agent.in_machine
        agent.in_machine = lambda: True
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = agent.cmd_agent(ns(cwd=work, prompt="make another workspace in ~/x and share it with a@b.c", auto=True))
        finally:
            agent.in_machine = real
            gw.srv.shutdown()
        self.assertEqual(rc, 0, err.getvalue())
        system = gw.requests[0]["messages"][0]["content"]
        self.assertIn("workspace t3 new --folder X", system)
        self.assertIn("--share Y --role developer", system)
        posts = [c for c in self.fake.calls if c["method"] == "POST" and c["path"] == "/v1/machines/box1/t3"]
        self.assertEqual(len(posts), 1, self.fake.calls)
        self.assertEqual(posts[0]["body"], {"folder": os.path.join(self.home, "x"), "share": {"email": "a@b.c", "role": "developer"}})
        tool_out = [m["content"] for m in gw.requests[-1]["messages"] if m["role"] == "tool"][0]
        self.assertIn("https://box1-8140-ahmed.apps.example/__lpm/t?tk=abc#/pair", tool_out)
        self.assertIn("invite link for a@b.c", tool_out)

    def test_read_only_lp_commands(self):
        from lp import agent
        for c in ("machine t3 ls", "machine shares --activity", "machine ai-key ls", "access-keys ls"):
            self.assertTrue(agent.lp_is_read_only(c), c)
        for c in ("machine t3 new --folder x", "machine share t3:w1 a@b.c", "machine ai-key new ci", "access-keys create k"):
            self.assertFalse(agent.lp_is_read_only(c), c)


if __name__ == "__main__":
    unittest.main()
