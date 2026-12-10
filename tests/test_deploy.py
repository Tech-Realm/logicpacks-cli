"""logicpacks deploy: detection, token link, upload packing (no .env), CLI parser and MCP tool registration. No network."""
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import deploy  # noqa: E402


def w(root, rel, body=""):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(body)


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_detect_fullstack(self):
        w(self.d, "backend/requirements.txt", "fastapi\n")
        w(self.d, "backend/main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
        w(self.d, "frontend/package.json", json.dumps({"scripts": {"build": "vite build"}, "devDependencies": {"vite": "6"}}))
        fe, be = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "vite")
        self.assertEqual(fe["out"], "dist")
        self.assertTrue(be["dir"].endswith("backend"))
        self.assertEqual(be["runtime"], "python")

    def test_detect_express_and_next_ssr(self):
        w(self.d, "package.json", json.dumps({"dependencies": {"express": "4"}, "scripts": {"start": "node server.js"}}))
        fe, be = deploy.detect(self.d)
        self.assertIsNone(fe)
        self.assertEqual(be["runtime"], "node")
        d2 = tempfile.mkdtemp()
        w(d2, "package.json", json.dumps({"dependencies": {"next": "15"}, "scripts": {"build": "next build"}}))
        fe, _ = deploy.detect(d2)
        self.assertIn("output: 'export'", fe["error"])
        shutil.rmtree(d2)

    def test_static_site(self):
        w(self.d, "index.html", "<h1>hi</h1>")
        fe, be = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "static")
        self.assertIsNone(be)

    def test_static_site_with_package_json(self):
        w(self.d, "index.html", "<h1>hi</h1>")
        w(self.d, "package.json", json.dumps({"scripts": {"dev": "npx serve ."}, "devDependencies": {"prettier": "3"}}))
        fe, be = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "static")
        self.assertIsNone(fe["build"])
        self.assertIsNone(be)

    def test_express_serving_index_html_is_a_backend(self):
        w(self.d, "index.html", "<h1>hi</h1>")
        w(self.d, "package.json", json.dumps({"dependencies": {"express": "4"}}))
        fe, be = deploy.detect(self.d)
        self.assertIsNone(fe)
        self.assertEqual(be["runtime"], "node")

    def test_vite_with_index_html_stays_vite(self):
        w(self.d, "index.html", "<div id=app></div>")
        w(self.d, "package.json", json.dumps({"scripts": {"build": "vite build"}, "devDependencies": {"vite": "6"}}))
        fe, _ = deploy.detect(self.d)
        self.assertEqual(fe["kind"], "vite")

    def test_pack_skips_env_and_junk(self):
        w(self.d, "main.py", "x")
        w(self.d, ".env", "SECRET=1")
        w(self.d, "node_modules/a/index.js", "x")
        w(self.d, ".git/config", "x")
        blob, skipped = deploy.pack_dir(self.d)
        names = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz").getnames()
        self.assertEqual(names, ["main.py"])
        self.assertEqual(skipped, [".env"])

    def test_token_link_permissions(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(deploy.token_link()).query)
        keys = {p["key"]: p["type"] for p in json.loads(q["permissionGroupKeys"][0])}
        self.assertEqual(keys["page"], "edit")
        self.assertEqual(keys["dns"], "edit")
        self.assertEqual(keys["argotunnel"], "edit")

    def test_app_name(self):
        self.assertEqual(deploy.app_name("/x/My_Cool App!!"), "my-cool-app")
        self.assertEqual(deploy.app_name("/x/123"), "app-123")

    def test_parser_and_mcp(self):
        from lp import cli, mcp
        p = cli.build_parser()
        a = p.parse_args(["deploy", "--branch", "feat-x"])
        self.assertEqual((a.cmd, a.dcmd, a.branch), ("deploy", None, "feat-x"))
        a = p.parse_args(["deploy", "domain", "add", "example.com", "--backend"])
        self.assertEqual((a.dcmd, a.dcmd2, a.hostname, a.backend), ("domain", "add", "example.com", True))
        names = {t["name"] for t in mcp.TOOLS}
        for n in ("deploy", "deploy_status", "deploy_logs", "deploy_rollback", "deploy_domain", "deploy_ci"):
            self.assertIn(n, names)
            self.assertIn(n, mcp.HANDLERS)


if __name__ == "__main__":
    unittest.main()
