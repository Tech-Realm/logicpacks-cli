"""lp/lpcmcp.py: the lpc MCP stdio server. Drives initialize / tools/list / tools/call over real pipes against
`python -m lp.lpcmcp`, with a fake `lpc` (LPC_MCP_CMD) that records its argv and environment, plus one end-to-end call
through the real `python -m lp.lpc version --json`.
"""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp import lpcmcp  # noqa: E402
from lp.lpc import spec  # noqa: E402

FAKE_GH = "gh" + "p_" + "A1b2C3d4" * 5          # built at runtime: key-shaped, matches lp.scan's github-token rule

FAKE_LPC = textwrap.dedent('''
    import json, os, sys, time
    argv = sys.argv[1:]
    def stdin_tty():                 # what lpc sees (lp.lpc.out.fix_nul_stdin): on Windows NUL says isatty() too
        if not sys.stdin.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes, msvcrt
        mode = ctypes.c_ulong()
        h = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
        return bool(ctypes.windll.kernel32.GetConsoleMode(h, ctypes.byref(mode)))
    rec = os.environ.get("FAKE_LPC_RECORD")
    if rec:
        with open(rec, "a") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "stdin_tty": stdin_tty(),
                                "stdin": sys.stdin.read(),
                                "env": {k: os.environ.get(k) for k in ("LPC_YES", "LPC_JSON", "LPC_NO_INPUT",
                                                                       "LPC_NO_BROWSER", "LP_MCP_TOKEN")}}) + "\\n")
    cmd = argv[0] if argv else ""
    def emit(obj, rc=0):
        sys.stdout.write(json.dumps(obj)); sys.exit(rc)
    if cmd == "gpu" and "--yes" not in argv:
        sys.stderr.write("renting costs money\\n")
        emit({"ok": False, "command": "gpu", "exit_code": 5, "error": {"code": "needs_confirm",
              "message": "Rent an RTX4090 for 0.40/h?", "hint": "rerun with --yes"}}, 5)
    if cmd == "gpu":
        emit({"ok": True, "id": "m1", "gpu": "RTX4090"})
    if cmd == "doctor":
        sys.stdout.write("all good, not json\\n"); sys.exit(0)
    if cmd == "stop":
        emit({"ok": False, "command": "stop", "exit_code": 6, "error": {"code": "not_found", "message": "no server"}}, 6)
    if cmd == "whoami":
        emit({"ok": True, "handle": "lpqa", "leak": "token " + os.environ["FAKE_GH"]})
    if cmd == "update":
        import subprocess
        kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with open(os.environ["FAKE_LPC_KID"], "w") as f:
            f.write(str(kid.pid))
        time.sleep(30); emit({"ok": True})
    if cmd == "note":
        sys.stdout.write(json.dumps({"ok": True, "notes": ["n%06d" % i for i in range(30000)]})); sys.exit(0)
    if cmd == "credits":
        sys.stderr.write("boom\\n"); sys.exit(4)
    emit({"ok": True, "argv": argv})
''')


class Server:
    """`python -m lp.lpcmcp` on pipes."""

    def __init__(self, env_extra=None, fake=True, tmp=None):
        env = dict(os.environ)
        env.pop("LPC_MCP_CMD", None)
        if fake:
            env["LPC_MCP_CMD"] = "%s %s" % (shlex.quote(sys.executable), shlex.quote(os.path.join(tmp, "fake_lpc.py")))
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env.update(env_extra or {})
        self.p = subprocess.Popen([sys.executable, "-m", "lp.lpcmcp"], cwd=ROOT, env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self.n = 0

    def send(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.n += 1
            msg["id"] = self.n
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if notify:
            return None
        resp = json.loads(self.p.stdout.readline())
        self.assert_id = resp.get("id")
        return resp

    def raw(self, line):
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def call(self, name, args=None):
        return self.send("tools/call", {"name": name, "arguments": args or {}})

    def close(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        rc = self.p.wait(timeout=20)
        self.p.stdout.close()
        self.p.stderr.close()
        return rc


class ToolTable(unittest.TestCase):
    def test_one_tool_per_command(self):
        tools, index = lpcmcp.build_tools()
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        cmds = [c for c in spec.registered() if c not in lpcmcp.SKIP]
        self.assertEqual(sorted(index[n][0] for n in names), sorted(cmds))
        self.assertNotIn("lpc_tool", names)
        for t in tools:
            self.assertRegex(t["name"], r"^[A-Za-z0-9_]{1,64}$")
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertFalse(t["inputSchema"]["additionalProperties"])
            self.assertIn("Usage: lpc", t["description"])

    def test_destructive_and_subcommands_from_spec(self):
        tools, _ = lpcmcp.build_tools()
        by = {t["name"]: t for t in tools}
        self.assertTrue(by["lpc_gpu"]["annotations"]["destructiveHint"])
        self.assertIn("cost money", by["lpc_gpu"]["inputSchema"]["properties"]["yes"]["description"])
        self.assertTrue(by["lpc_version"]["annotations"]["readOnlyHint"])
        self.assertIn("search", by["lpc_spaces"]["inputSchema"]["properties"]["subcommand"]["enum"])
        self.assertIn("lpc_agent_help", by)
        self.assertNotIn("subcommand", by["lpc_version"]["inputSchema"]["properties"])

    def test_check_args_refuses_secrets_and_yes(self):
        ok = lpcmcp.check_args(["--name", "demo", "--json", "--token-env", "GITHUB_TOKEN"])
        self.assertEqual(ok, ["--name", "demo", "--token-env", "GITHUB_TOKEN"])
        for bad in (["--yes"], ["-y"], ["--yes=1"], [FAKE_GH], ["--token", "abc"], ["--token=abc"],
                    ["--api-key", "x"], ["--name=" + FAKE_GH], ["a\nb"], "notalist", [True]):
            with self.assertRaises(lpcmcp.ToolError, msg=repr(bad)):
                lpcmcp.check_args(bad)

    def test_check_args_lets_ordinary_ids_through(self):
        ids = ["3d-printing-stufff", "70mm-sound-library", "550e8400-e29b-41d4-a716-446655440000",
               "4b442621b7d39f8aeda0276521816f3199b247c2", "job_01HZX8K3M9QW2R7T5V", "sp_8fK2mQx9LzR4tW7v",
               "--kick", "a1B2c3D4e5F6g7H8", "--name=notes-2026-12-31-pivot"]
        self.assertEqual(lpcmcp.check_args(ids), ids)

    def test_check_args_after_double_dash(self):
        self.assertEqual(lpcmcp.check_args(["--", "apt-get", "install", "-y", "x", "--key", "v", "--json"]),
                         ["--", "apt-get", "install", "-y", "x", "--key", "v", "--json"])
        for bad in (["--", FAKE_GH], ["-fy"], ["-yq"]):
            with self.assertRaises(lpcmcp.ToolError, msg=repr(bad)):
                lpcmcp.check_args(bad)
        self.assertEqual(lpcmcp.with_flags(["gpu", "--", "nvidia-smi"], ["--yes", "--json"]),
                         ["gpu", "--yes", "--json", "--", "nvidia-smi"])
        from lp.lpc import out
        argv = lpcmcp.with_flags(["gpu", "--", "nvidia-smi"], ["--yes"] + list(lpcmcp.FORCED))
        saved = {k: os.environ.get(k) for k in ("LPC_YES", "LPC_JSON", "LPC_NO_INPUT", "LPC_NO_BROWSER")}
        try:
            for k in saved:
                os.environ.pop(k, None)
            self.assertEqual(out.strip_globals(argv), ["gpu", "--", "nvidia-smi"])
            self.assertTrue(out.yes())
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_long_running_subcommands_left_out(self):
        tools, _ = lpcmcp.build_tools()
        by = {t["name"]: t for t in tools}
        self.assertNotIn("serve", by["lpc_spaces"]["inputSchema"]["properties"]["subcommand"]["enum"])
        self.assertNotIn("ssh", by["lpc_gpu"]["inputSchema"]["properties"]["subcommand"]["enum"])
        self.assertIn("Not over MCP: gpu ssh", by["lpc_gpu"]["description"])
        self.assertIn("Read-only subcommands: ls, read, search", by["lpc_note"]["description"])
        self.assertIn("(default 1800)", by["lpc_gpu"]["inputSchema"]["properties"]["timeout"]["description"])

    def test_windows_cmd_quotes(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"LPC_MCP_CMD": '"C:\\Program Files\\LogicPacks\\lpc.exe" --x'}), \
                mock.patch.object(lpcmcp.os, "name", "nt"):
            self.assertEqual(lpcmcp.lpc_cmd(), ["C:\\Program Files\\LogicPacks\\lpc.exe", "--x"])

    def test_wiring_spec_shape(self):
        for k in spec.REQUIRED_KEYS:
            self.assertIn(k, lpcmcp.SPEC)
        self.assertIn("lpc mcp", lpcmcp.__doc__)
        self.assertIn("llms.txt", lpcmcp.__doc__)


class OverPipes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpcmcp-")
        with open(os.path.join(self.tmp, "fake_lpc.py"), "w") as f:
            f.write(FAKE_LPC)
        self.rec = os.path.join(self.tmp, "calls.jsonl")
        self.kid = os.path.join(self.tmp, "kid.pid")
        self.srv = Server({"FAKE_LPC_RECORD": self.rec, "FAKE_GH": FAKE_GH, "LPC_YES": "1", "FAKE_LPC_KID": self.kid,
                           "LP_MCP_TOKEN": "tok-should-not-pass"}, tmp=self.tmp)

    def tearDown(self):
        self.assertEqual(self.srv.close(), 0)
        for n in ("fake_lpc.py", "calls.jsonl", "kid.pid"):
            p = os.path.join(self.tmp, n)
            if os.path.exists(p):
                os.remove(p)
        sub = os.path.join(self.tmp, "work")
        if os.path.isdir(sub):
            os.rmdir(sub)
        os.rmdir(self.tmp)

    def calls(self):
        if not os.path.exists(self.rec):
            return []
        with open(self.rec) as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_initialize_list_ping(self):
        r = self.srv.send("initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "t"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r["result"]["serverInfo"]["name"], "lpc")
        self.assertIn("needs_confirm", r["result"]["instructions"])
        self.assertIsNone(self.srv.send("notifications/initialized", notify=True))
        r = self.srv.send("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.srv.send("ping")["result"], {})
        tools = self.srv.send("tools/list")["result"]["tools"]
        self.assertIn("lpc_gen", [t["name"] for t in tools])
        self.assertEqual(self.srv.send("nope")["error"]["code"], -32601)
        self.assertEqual(self.srv.raw("{not json")["error"]["code"], -32700)
        batch = self.srv.raw(json.dumps([{"jsonrpc": "2.0", "id": 90, "method": "ping"},
                                         {"jsonrpc": "2.0", "method": "notifications/x"}]))
        self.assertEqual([b["id"] for b in batch], [90])
        self.assertEqual(self.calls(), [])

    def test_call_passes_forced_flags_and_args(self):
        work = os.path.join(self.tmp, "work")
        os.mkdir(work)
        r = self.srv.call("lpc_spaces", {"subcommand": "search", "args": ["deploy", "notes"], "cwd": work})["result"]
        self.assertFalse(r["isError"])
        self.assertTrue(r["structuredContent"]["ok"])
        c = self.calls()[-1]
        self.assertEqual(c["argv"], ["spaces", "search", "deploy", "notes", "--json", "--no-open", "--no-input"])
        self.assertEqual(os.path.realpath(c["cwd"]), os.path.realpath(work))
        self.assertEqual(c["env"], {"LPC_YES": None, "LPC_JSON": "1", "LPC_NO_INPUT": "1", "LPC_NO_BROWSER": "1",
                                    "LP_MCP_TOKEN": None})
        self.assertFalse(c["stdin_tty"])
        self.assertEqual(c["stdin"], "")

    def test_needs_confirm_asks_the_person_then_yes(self):
        r = self.srv.call("lpc_gpu", {"args": ["RTX4090"]})["result"]
        self.assertFalse(r["isError"])
        sc = r["structuredContent"]
        self.assertTrue(sc["needs_confirm"])
        self.assertEqual(sc["exit_code"], 5)
        self.assertIn("Ask the person", sc["ask_user"])
        self.assertIn("Rent an RTX4090", sc["ask_user"])
        self.assertIn("cost money", sc["ask_user"])
        self.assertTrue(r["content"][0]["text"].startswith("Ask the person"))
        self.assertNotIn("--yes", self.calls()[-1]["argv"])
        r = self.srv.call("lpc_gpu", {"args": ["--yes"]})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("ask the person", r["content"][0]["text"])
        self.assertEqual(len(self.calls()), 1)
        r = self.srv.call("lpc_gpu", {"args": ["RTX4090"], "yes": True})["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(r["structuredContent"]["id"], "m1")
        self.assertEqual(self.calls()[-1]["argv"], ["gpu", "RTX4090", "--yes", "--json", "--no-open", "--no-input"])

    def test_gpu_double_dash_flags_go_before_it(self):
        r = self.srv.call("lpc_gpu", {"args": ["any", "--", "apt-get", "install", "-y", "x"], "yes": True})["result"]
        self.assertFalse(r["isError"], r)
        self.assertEqual(self.calls()[-1]["argv"], ["gpu", "any", "--yes", "--json", "--no-open", "--no-input",
                                                    "--", "apt-get", "install", "-y", "x"])

    def test_ordinary_ids_reach_lpc(self):
        r = self.srv.call("lpc_note", {"subcommand": "read", "args": ["70mm-sound-library"]})["result"]
        self.assertEqual(self.calls()[-1]["argv"][:3], ["note", "read", "70mm-sound-library"])
        r = self.srv.call("lpc_share", {"args": ["--kick", "550e8400-e29b-41d4-a716-446655440000"]})["result"]
        self.assertFalse(r["isError"], r)

    def test_refusal_has_the_standard_shape(self):
        r = self.srv.call("lpc_push", {"args": [FAKE_GH]})["result"]
        self.assertTrue(r["isError"])
        sc = r["structuredContent"]
        self.assertEqual((sc["ok"], sc["exit_code"], sc["error"]["code"], sc["command"]), (False, 2, "usage", "push"))
        self.assertNotIn(FAKE_GH, json.dumps(r))

    def test_big_output_is_marked_truncated(self):
        r = self.srv.call("lpc_note", {"subcommand": "ls"})["result"]
        sc = r["structuredContent"]
        self.assertTrue(sc["truncated"])
        self.assertIn("narrow", sc["hint"])
        self.assertEqual(len(sc["output"]), lpcmcp.OUT_CAP)
        self.assertGreater(sc["output_chars"], lpcmcp.OUT_CAP)

    def test_errors_and_plain_output(self):
        r = self.srv.call("lpc_stop")["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["error"]["code"], "not_found")
        r = self.srv.call("lpc_doctor")["result"]
        self.assertFalse(r["isError"])
        self.assertEqual(r["structuredContent"]["output"], "all good, not json")
        r = self.srv.call("lpc_credits")["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["exit_code"], 4)
        self.assertEqual(r["structuredContent"]["error"]["code"], "api_unavailable")
        self.assertEqual(r["structuredContent"]["error"]["message"], "boom")

    def test_secrets_never_pass_and_are_redacted(self):
        r = self.srv.call("lpc_connect", {"subcommand": "github", "args": ["--token", FAKE_GH]})["result"]
        self.assertTrue(r["isError"])
        self.assertNotIn(FAKE_GH, json.dumps(r))
        r = self.srv.call("lpc_push", {"args": [FAKE_GH]})["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(self.calls(), [])
        r = self.srv.call("lpc_whoami")["result"]
        self.assertFalse(r["isError"])
        self.assertNotIn(FAKE_GH, json.dumps(r))
        self.assertIn("[hidden]", r["structuredContent"]["leak"])

    def test_bad_arguments(self):
        self.assertEqual(self.srv.call("lpc_nope")["error"]["code"], -32602)
        self.assertEqual(self.srv.call("lpc_tool")["error"]["code"], -32602)
        for args in ({"subcommand": "rm-everything"}, {"bogus": 1}, {"timeout": 0}, {"timeout": "5"},
                     {"yes": "true"}, {"cwd": "/definitely/not/here"}, {"args": "ls"}):
            r = self.srv.call("lpc_spaces", args)["result"]
            self.assertTrue(r["isError"], args)
            self.assertTrue(r["content"][0]["text"].startswith("error:"), args)
        self.assertEqual(self.calls(), [])

    def test_timeout_stops_the_command(self):
        r = self.srv.call("lpc_update", {"timeout": 1})["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["error"]["code"], "timeout")
        self.assertEqual(r["structuredContent"]["exit_code"], 11)
        self.assertEqual(self.srv.send("ping")["result"], {})
        if os.name != "nt":      # the grandchild lpc started was stopped with it (process group)
            import time
            with open(self.kid) as f:
                pid = int(f.read())
            for _ in range(100):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.kill(pid, 9)
                self.fail("the grandchild %d kept running after the timeout" % pid)


class MissingLpc(unittest.TestCase):
    def test_missing_command_is_missing_dependency(self):
        tmp = tempfile.mkdtemp(prefix="lpcmcp-miss-")
        try:
            srv = Server({"LPC_MCP_CMD": os.path.join(tmp, "no-such-lpc")}, fake=False, tmp=tmp)
            r = srv.call("lpc_version")["result"]
            self.assertEqual(srv.close(), 0)
            self.assertTrue(r["isError"])
            self.assertEqual(r["structuredContent"]["exit_code"], 9)
        finally:
            os.rmdir(tmp)


class RealLpc(unittest.TestCase):
    """End to end: the server runs the real `python -m lp.lpc version --json --no-open --no-input`."""

    def test_real_version_and_agent_help(self):
        home = tempfile.mkdtemp(prefix="lpcmcp-home-")
        try:
            srv = Server({"LP_HOME": home, "LPC_API_BASE": "http://127.0.0.1:9"}, fake=False, tmp=home)
            r = srv.call("lpc_version", {"timeout": 60})["result"]
            h = srv.call("lpc_agent_help", {"timeout": 60})["result"]
            self.assertEqual(srv.close(), 0)
            self.assertFalse(r["isError"], r)
            self.assertTrue(r["structuredContent"]["ok"])
            self.assertEqual(r["structuredContent"]["command"], "version")
            self.assertTrue(r["structuredContent"]["version"])
            self.assertFalse(h["isError"], h)
            self.assertIn("gpu", h["structuredContent"].get("commands", {}))
        finally:
            import shutil
            shutil.rmtree(home, ignore_errors=True)

    def test_list_flag(self):
        p = subprocess.run([sys.executable, "-m", "lp.lpcmcp", "--list"], cwd=ROOT, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(json.loads(p.stdout)["tools"])
        p = subprocess.run([sys.executable, "-m", "lp.lpcmcp", "bogus"], cwd=ROOT, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
