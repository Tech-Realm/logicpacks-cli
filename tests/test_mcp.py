"""lp mcp: stdio + streamable HTTP, tool flow search -> get -> run -> check on a real pushed pack, auth, client configs."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import ROOT, Registry, User, free_port  # noqa: E402

PACK = {
    "pack.yaml": "name: shopify-checkout-link\nversion: 0.1.0\ncategory: ecommerce\n"
                 "summary: Make a Shopify checkout link (cart permalink) for a store, variant and quantity\n"
                 "needs: {env: [], tools: [python3]}\nroutes:\n  - id: local\n    needs: {tools: [python3]}\n"
                 "    run: python3 code/make_link.py\n    cost: free\ntested_with: [test]\nlicense: Apache-2.0\n"
                 "outcome_id: shopify-checkout-link\ninputs: [store, variant, qty]\n",
    "code/make_link.py": "import os\nprint('https://%s/cart/%s:%s' % (os.environ['LP_IN_STORE'], os.environ['LP_IN_VARIANT'],"
                         " os.environ.get('LP_IN_QTY', '1')))\n",
    "spec/SPEC.md": "# x\n## Goal\nlink\n## Steps\nrun\n## Edge cases\nnone\n## Don'ts\nno keys\n",
    "spec/source.md": "notes\n",
    "outcome/checks.yaml": "checks:\n  - name: link\n    run: LP_IN_STORE=d.myshopify.com LP_IN_VARIANT=7 python3 code/make_link.py\n"
                           "    expect_stdout: https://d.myshopify.com/cart/7:1\n",
}


class MCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-mcp-")
        cls.reg = Registry()
        cls.u = User("mcp_user", cls.reg.url, cls.base)
        cls.u.env["LP_NO_NOTICES"] = "1"
        cls.u.lp("login", "--handle", "mcp_user")
        d = os.path.join(cls.base, "shopify-checkout-link")
        for rel, body in PACK.items():
            os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
            open(os.path.join(d, rel), "w").write(body)
        cls.u.lp("push", d)

    @classmethod
    def tearDownClass(cls):
        cls.u.stop()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    def stdio(self, msgs):
        env = dict(self.u.env, PYTHONPATH=ROOT)
        p = subprocess.run([sys.executable, "-m", "lp", "mcp"], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                           capture_output=True, text=True, env=env, timeout=120)
        return [json.loads(l) for l in p.stdout.splitlines() if l.strip()]

    def call(self, i, name, args):
        return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}

    def test_stdio_flow(self):
        out = self.stdio([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                          "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            self.call(3, "search_packs", {"query": "find a pack that makes a Shopify checkout link"}),
            self.call(4, "get_pack", {"pack": "mcp-user-packs/shopify-checkout-link"}),
            self.call(5, "run_pack", {"pack": "mcp-user-packs/shopify-checkout-link",
                                      "inputs": {"store": "demo.myshopify.com", "variant": "40123", "qty": "2"}}),
            self.call(6, "check_pack", {"pack": "mcp-user-packs/shopify-checkout-link"}),
            self.call(7, "nope", {}),
            {"jsonrpc": "2.0", "id": 8, "method": "bogus"},
        ])
        by = {m["id"]: m for m in out}
        self.assertEqual(len(out), 8, "notification must not get a reply")
        self.assertEqual(by[1]["result"]["serverInfo"]["name"], "logicpacks")
        tools = {t["name"]: t for t in by[2]["result"]["tools"]}
        for n in ("search_packs", "get_pack", "run_pack", "check_pack", "push_pack", "share", "list_invites", "accept_invite",
                  "reject_invite", "review_pack", "my_packs"):
            self.assertIn(n, tools)
        self.assertTrue(tools["search_packs"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["run_pack"]["annotations"]["readOnlyHint"])
        self.assertIn("RUNS CODE", tools["run_pack"]["description"])
        res = by[3]["result"]["structuredContent"]["results"]
        self.assertEqual(res[0]["pack"], "mcp-user-packs/shopify-checkout-link")
        self.assertEqual(res[0]["level"], "L2")
        g = by[4]["result"]["structuredContent"]
        self.assertIn("run_pack", g["how_to_run"])
        self.assertIn("code/make_link.py", g["files"])
        r = by[5]["result"]["structuredContent"]
        self.assertEqual(r["exit_code"], 0, r)
        self.assertEqual(r["stdout"].strip(), "https://demo.myshopify.com/cart/40123:2")
        self.assertTrue(by[6]["result"]["structuredContent"]["passed"])
        self.assertEqual(by[7]["error"]["code"], -32602)
        self.assertEqual(by[8]["error"]["code"], -32601)
        log = open(os.path.join(self.u.home, "mcp.log")).read()
        self.assertIn("run_pack", log)

    def test_ledger_tools(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                                            "clientInfo": {"name": "haiku-test", "version": "1"}}}
        out = self.stdio([init,
                          self.call(2, "note_add", {"title": "Server backups", "body": "Registry backups live in /var/backups/registry.",
                                                    "category": "Infra"}),
                          self.call(3, "note_search", {"query": "where are the registry backups"}),
                          self.call(4, "note_read", {"note": "server-backups"}),
                          self.call(5, "comment_add", {"target": "server-backups", "text": "also keep the tunnel config backup"}),
                          self.call(6, "note_dump", {"text": "ERROR 502 from api at 10:02\nretry ok"}),
                          self.call(7, "note_add", {"title": "leak", "body": "sk-" + "proj-" + "Zz9" * 16}),
                          self.call(8, "inbox", {}),
                          self.call(9, "ledger_list", {})])
        by = {m["id"]: m for m in out}
        self.assertFalse(by[2]["result"]["isError"], by[2])
        hit = by[3]["result"]["structuredContent"]["results"][0]
        self.assertEqual(hit["note"], "server-backups")
        r = by[4]["result"]["structuredContent"]
        self.assertIn("author: agent:haiku-test@mcp_user", r["text"])
        self.assertFalse(by[5]["result"]["isError"], by[5])
        self.assertFalse(by[6]["result"]["isError"], by[6])
        self.assertTrue(by[7]["result"]["isError"])
        self.assertIn("{{key:NAME}}", by[7]["result"]["content"][0]["text"])
        self.assertIn("notifications", by[8]["result"]["structuredContent"])
        self.assertIn("mcp_user/main", json.dumps(by[9]["result"]["structuredContent"]))
        rd = self.stdio([init, self.call(2, "note_read", {"note": "server-backups"})])
        self.assertEqual(rd[1]["result"]["structuredContent"]["comments"][0]["body"], "also keep the tunnel config backup")

    def test_http_bearer(self):
        port = free_port()
        tok = os.path.join(self.base, "tok")
        open(tok, "w").write("t0ken-for-test-only\n")
        env = dict(self.u.env, PYTHONPATH=ROOT)
        p = subprocess.Popen([sys.executable, "-m", "lp", "mcp", "--http", "--port", str(port), "--token-file", tok],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            url = "http://127.0.0.1:%d" % port
            for _ in range(50):
                try:
                    urllib.request.urlopen(url + "/health", timeout=1)
                    break
                except Exception:
                    time.sleep(0.1)
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": "2025-03-26", "capabilities": {}}}).encode()
            req = urllib.request.Request(url + "/mcp", data=body, headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(e.exception.code, 401)
            req.add_header("Authorization", "Bearer t0ken-for-test-only")
            r = urllib.request.urlopen(req, timeout=5)
            self.assertTrue(r.headers.get("Mcp-Session-Id"))
            self.assertEqual(json.loads(r.read())["result"]["protocolVersion"], "2025-03-26")
            q = urllib.request.Request(url + "/mcp", data=json.dumps(self.call(2, "my_packs", {})).encode(),
                                       headers={"Content-Type": "application/json", "Authorization": "Bearer t0ken-for-test-only"})
            d = json.loads(urllib.request.urlopen(q, timeout=60).read())
            self.assertEqual(d["result"]["structuredContent"]["count"], 1)
        finally:
            p.terminate()
            p.wait()

    def test_public_bind_needs_token(self):
        env = dict(self.u.env, PYTHONPATH=ROOT)
        env.pop("LP_MCP_TOKEN", None)
        p = subprocess.run([sys.executable, "-m", "lp", "mcp", "--http", "--host", "0.0.0.0", "--port", str(free_port())],
                           env=env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("bearer token", p.stderr)

    def test_client_configs(self):
        env = dict(self.u.env, PYTHONPATH=ROOT)
        for c in ("claude", "codex", "opencode", "cursor", "gemini"):
            out = subprocess.run([sys.executable, "-m", "lp", "mcp", "config", c], env=env, capture_output=True, text=True).stdout
            self.assertIn("logicpacks", out)
            self.assertIn("mcp", out)
        home = os.path.join(self.base, "fakehome")
        os.makedirs(os.path.join(home, ".codex"))
        open(os.path.join(home, ".codex", "config.toml"), "w").write('model = "x"\n')
        env2 = dict(env, HOME=home)
        out = subprocess.run([sys.executable, "-m", "lp", "mcp", "install", "codex", "--apply"], env=env2, capture_output=True,
                             text=True).stdout
        self.assertIn("backup", out)
        txt = open(os.path.join(home, ".codex", "config.toml")).read()
        self.assertTrue(txt.startswith('model = "x"') and "[mcp_servers.logicpacks]" in txt)
        subprocess.run([sys.executable, "-m", "lp", "mcp", "install", "opencode", "--apply"], env=env2, capture_output=True)
        oc = json.load(open(os.path.join(home, ".config", "opencode", "opencode.json")))
        self.assertEqual(oc["mcp"]["logicpacks"]["type"], "local")


if __name__ == "__main__":
    unittest.main()
