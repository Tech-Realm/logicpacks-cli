"""lp deploy --cloudflare for Cloudflare Workers (lp/shipworkers.py) against the fake Cloudflare (tests/fakeconn.py) and the fake
wrangler (tests/fakewrangler.py). No network, no real account: every test has its own LP_HOME and a file-backed vault master.

Unit tests call lp.deploy.run / lp.shipworkers in-process; E2E runs `python -m lp deploy --cloudflare` as a real command.
"""
import argparse
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-sw-"))
os.environ["LP_MASTER_BACKEND"] = "file"

from fakeconn import ACC, CF_TOKEN, FakeConn  # noqa: E402
from lp import deploy as D  # noqa: E402
from lp import shipworkers as W  # noqa: E402
from lp.util import LpError  # noqa: E402

CLEAN_ENV = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "LPD_BRANCH", "GITHUB_HEAD_REF", "GITHUB_REF_NAME", "CF_PAGES_BRANCH",
             "FAKEWRANGLER_FAIL", "LP_CF_API", "LPC_CF_API", "GITHUB_ACTIONS")
MODULE = "export default { fetch() { return new Response('hi') } }\n"


def dead_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="lp-sw-t-")
        self.f = FakeConn()
        self.f.start()
        self.env = dict(self.f.env(), LP_HOME=os.path.join(self.t, "home"), LP_MASTER_BACKEND="file",
                        FAKEWRANGLER_LOG=os.path.join(self.t, "wrangler.log"), LPD_API="http://127.0.0.1:%d" % dead_port(),
                        GIT_CONFIG_GLOBAL=os.path.join(self.t, "gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        self.p = mock.patch.dict(os.environ, self.env)
        self.p.start()
        for k in CLEAN_ENV:
            os.environ.pop(k, None)
        os.environ["CLOUDFLARE_API_TOKEN"] = CF_TOKEN
        from lp import cflogin, vault
        vault._MASTERS.clear()
        vault._READS.clear()
        cflogin._WR = None
        D._CFS.clear()
        self.patches = [mock.patch.object(D, "CF", self.f.base + "/cf/client/v4"), mock.patch("time.sleep", lambda s: None),
                        mock.patch.object(D, "lpd", side_effect=AssertionError("a Workers deploy must not call the LogicPacks API"))]
        for x in self.patches:
            x.start()
        self.addCleanup(self._down)

    def _down(self):
        for x in reversed(self.patches):
            x.stop()
        self.p.stop()
        self.f.stop()
        D._CFS.clear()
        D.OUT["json"] = False
        shutil.rmtree(self.t, ignore_errors=True)

    def folder(self, files, name="proj"):
        d = os.path.join(self.t, name)
        for k, v in files.items():
            p = os.path.join(d, k)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fh:
                fh.write(v)
        return d

    def ns(self, d, **kw):
        base = dict(dcmd=None, sealed_preview=None, path=d, root=None, backend_only=False, frontend_only=False, app=None, branch="main",
                    start=None, cloudflare=True, hosted=False, no_spa=False, env_file=None, size=None, always_on=None, json=True,
                    no_verify=False, worker_wait=5)
        base.update(kw)
        return argparse.Namespace(**base)

    def run_deploy(self, d, **kw):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = D.run(self.ns(d, **kw))
        lines = [json.loads(x) for x in out.getvalue().splitlines() if x.strip().startswith("{")]
        return rc, lines, out.getvalue() + err.getvalue()


class Detect(Base):
    def test_wrangler_config_with_main(self):
        d = self.folder({"wrangler.toml": 'name = "edge-api"\nmain = "src/index.ts"\n', "src/index.ts": "import x from './x'\n"})
        info = W.detect(d)
        self.assertEqual((info["kind"], info["name"]), ("worker", "edge-api"))

    def test_wrangler_jsonc(self):
        d = self.folder({"wrangler.jsonc": '// cfg\n{"name": "jw", "main": "index.js"}\n', "index.js": MODULE})
        self.assertEqual(W.detect(d)["name"], "jw")

    def test_missing_main_is_a_usage_error(self):
        d = self.folder({"wrangler.toml": 'name = "x1"\nmain = "src/gone.ts"\n'})
        with self.assertRaises(LpError) as c:
            W.detect(d)
        self.assertEqual(c.exception.code, 2)
        self.assertIn("src/gone.ts", str(c.exception))

    def test_lone_worker_and_not_a_worker(self):
        self.assertEqual(W.detect(self.folder({"worker.js": MODULE}, "a"))["kind"], "worker-api")
        self.assertIsNone(W.detect(self.folder({"worker.js": MODULE, "index.html": "<h1>x</h1>"}, "b")))   # a site (Pages)
        self.assertIsNone(W.detect(self.folder({"wrangler.toml": 'name = "p"\npages_build_output_dir = "dist"\nmain = "x.js"\n',
                                                "x.js": MODULE}, "c")))
        self.assertIsNone(W.detect(self.folder({"worker.js": "import x from './y'\n"}, "d")))            # needs bundling: wrangler

    def test_names(self):
        d = self.folder({"worker.js": MODULE}, "My_Edge")
        self.assertEqual(W.worker_name(d, W.detect(d)), "my-edge")
        for bad in ("Bad", "-x", "a--b", "x" * 64):
            with self.assertRaises(LpError) as c:
                W.worker_name(d, W.detect(d), bad)
            self.assertEqual(c.exception.code, 2)

    def test_route_rules(self):
        self.assertTrue(D._worker_route(argparse.Namespace(cloudflare=True, hosted=False), {}))
        self.assertFalse(D._worker_route(argparse.Namespace(cloudflare=False, hosted=False), {}))
        self.assertTrue(D._worker_route(argparse.Namespace(cloudflare=False, hosted=False), {"worker_on": "cloudflare"}))
        self.assertFalse(D._worker_route(argparse.Namespace(cloudflare=True, hosted=True), {"worker_on": "cloudflare"}))
        self.assertFalse(D._worker_route(argparse.Namespace(cloudflare=True, hosted=False), {"frontend_on": "cloudflare"}))  # stays on Pages


class Deploy(Base):
    def test_api_upload_module_worker(self):
        d = self.folder({"worker.js": MODULE}, "edge")
        rc, lines, txt = self.run_deploy(d)
        self.assertEqual(rc, 0, txt)
        r = lines[-1]
        self.assertEqual((r["kind"], r["target"], r["url"]), ("worker", "cloudflare", "https://edge.testsub.workers.dev"))
        self.assertEqual(r["worker"]["via"], "api")
        self.assertTrue(r["worker"]["verified"])
        w = self.f.workers["edge"]
        self.assertTrue(w["enabled"])
        self.assertIn(b'"main_module": "worker.js"', w["body"])
        conf = D.load_conf(d)
        self.assertEqual((conf["worker_on"], conf["worker"]), ("cloudflare", "edge"))
        self.assertNotIn(CF_TOKEN, txt)

    def test_service_worker_syntax(self):
        d = self.folder({"worker.js": "addEventListener('fetch', e => e.respondWith(new Response('hi')))\n"}, "sw")
        rc, lines, txt = self.run_deploy(d)
        self.assertEqual(rc, 0, txt)
        self.assertIn(b'"body_part": "script"', self.f.workers["sw"]["body"])

    def test_wrangler_project(self):
        d = self.folder({"wrangler.toml": 'name = "hono-api"\nmain = "src/index.ts"\n[vars]\nname = "other"\n',
                         "src/index.ts": "import { Hono } from 'hono'\nexport default new Hono()\n",
                         "package.json": '{"dependencies": {"hono": "4"}}'}, "api")
        rc, lines, txt = self.run_deploy(d)
        self.assertEqual(rc, 0, txt)
        r = lines[-1]
        self.assertEqual((r["url"], r["worker"]["via"]), ("https://hono-api.testsub.workers.dev", "wrangler"))
        self.assertEqual(self.f.workers["hono-api"]["via"], "wrangler")
        self.assertIn(b"Hono", self.f.workers["hono-api"]["body"])      # the fake wrangler read main like the real one
        with open(os.environ["FAKEWRANGLER_LOG"]) as fh:
            log = fh.read()
        self.assertIn('"deploy", "--name", "hono-api"', log)
        self.assertNotIn(CF_TOKEN, log)                                 # the token went in through the environment only

    def test_remembered_next_deploy_needs_no_flag(self):
        d = self.folder({"worker.js": MODULE}, "again")
        self.assertEqual(self.run_deploy(d)[0], 0)
        rc, lines, txt = self.run_deploy(d, cloudflare=False)
        self.assertEqual(rc, 0, txt)
        self.assertEqual(lines[-1]["kind"], "worker")

    def test_app_flag_names_the_worker(self):
        d = self.folder({"worker.js": MODULE}, "f1")
        rc, lines, _ = self.run_deploy(d, app="named-one")
        self.assertEqual((rc, lines[-1]["url"]), (0, "https://named-one.testsub.workers.dev"))

    def test_preview_branch_says_so(self):
        d = self.folder({"worker.js": MODULE}, "br")
        rc, lines, txt = self.run_deploy(d, branch="feature-x")
        self.assertEqual(rc, 0, txt)
        self.assertFalse(lines[-1]["production"])
        self.assertIn("no branch previews", lines[-1]["worker"]["note"])

    def test_hosted_deploy_of_a_worker_points_to_cloudflare(self):
        d = self.folder({"worker.js": MODULE}, "h")
        rc, lines, txt = self.run_deploy(d, cloudflare=False)
        self.assertEqual(rc, 2)
        self.assertIn("lp deploy --cloudflare", lines[-1]["error"])
        self.assertEqual(self.f.workers, {})

    def test_pages_still_pages(self):
        d = self.folder({"index.html": "<h1>site</h1>", "worker.js": MODULE}, "site")
        with mock.patch.object(D, "deploy_frontend", return_value={"project": "site", "url": "https://site.pages.dev"}) as m, \
                mock.patch.object(D, "new_app_notice"):
            rc, lines, txt = self.run_deploy(d, frontend_only=True)
        self.assertEqual(rc, 0, txt)
        m.assert_called_once()
        self.assertEqual(self.f.workers, {})


class Failures(Base):
    def test_cloudflare_down_exit_12(self):
        D.CF = "http://127.0.0.1:%d/cf/client/v4" % dead_port()
        d = self.folder({"worker.js": MODULE}, "down")
        rc, lines, txt = self.run_deploy(d)
        self.assertEqual(rc, 12, txt)
        self.assertEqual(lines[-1]["event"], "error")
        self.assertIn("Cloudflare is not answering", lines[-1]["error"])

    def test_bad_token_exit_13(self):
        os.environ["CLOUDFLARE_API_TOKEN"] = "wrong_" + "x" * 30
        d = self.folder({"worker.js": MODULE}, "bad")
        rc, lines, txt = self.run_deploy(d)
        self.assertEqual(rc, 13, txt)
        self.assertNotIn("wrong_" + "x" * 30, txt)

    def test_not_signed_in_exit_9(self):
        os.environ.pop("CLOUDFLARE_API_TOKEN")
        from lp import cflogin
        d = self.folder({"worker.js": MODULE}, "nosign")
        with mock.patch.object(cflogin, "ensure", return_value={"state": "signed_out"}):
            rc, lines, txt = self.run_deploy(d)
        self.assertEqual(rc, 9, txt)
        self.assertIn("lp cloudflare login", lines[-1]["error"])

    def test_wrangler_offline_and_refused(self):
        d = self.folder({"wrangler.toml": 'name = "wf"\nmain = "index.js"\n', "index.js": MODULE}, "wf")
        os.environ["CLOUDFLARE_ACCOUNT_ID"] = ACC["id"]
        os.environ["FAKEWRANGLER_FAIL"] = "net"
        self.assertEqual(self.run_deploy(d)[0], 12)
        os.environ["FAKEWRANGLER_FAIL"] = "auth"
        rc, lines, txt = self.run_deploy(d)
        self.assertEqual(rc, 13)
        self.assertNotIn(CF_TOKEN, txt)

    def test_not_live_in_time_exit_11(self):
        from lp.lpc import ship
        d = self.folder({"worker.js": MODULE}, "slow")
        with mock.patch.object(ship, "fetch", return_value=404):
            rc, lines, txt = self.run_deploy(d, worker_wait=0)
        self.assertEqual(rc, 11, txt)
        self.assertEqual(lines[0]["event"], "not_verified")
        self.assertIn("did not answer HTTP 200", lines[-1]["error"])

    def test_no_verify(self):
        d = self.folder({"worker.js": MODULE}, "nv")
        rc, lines, _ = self.run_deploy(d, no_verify=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("verified", lines[-1]["worker"])


class E2E(Base):
    """The real command: `python -m lp deploy --cloudflare --json`, LogicPacks API unreachable, fake Cloudflare + wrangler."""

    def cmd(self, args, **env):
        e = dict(os.environ, LP_CF_API=self.f.base + "/cf/client/v4", PYTHONPATH=ROOT)
        e.update(env)
        return subprocess.run([sys.executable, "-m", "lp"] + args, env=e, capture_output=True, text=True, timeout=120, cwd=self.t)

    def test_deploy_worker_live(self):
        d = self.folder({"worker.js": MODULE}, "e2e-edge")
        r = self.cmd(["deploy", "--cloudflare", "--json", "--path", d, "--branch", "main"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        res = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(res["url"], "https://e2e-edge.testsub.workers.dev")
        self.assertTrue(res["worker"]["verified"])
        req = urllib.request.Request(self.f.base + "/", headers={"Host": "e2e-edge.testsub.workers.dev"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual((resp.status, resp.read()), (200, b"worker e2e-edge"))
        self.assertNotIn(CF_TOKEN, r.stdout + r.stderr)

    def test_deploy_wrangler_project_human_text(self):
        d = self.folder({"wrangler.toml": 'name = "e2e-wr"\nmain = "src/index.js"\n', "src/index.js": MODULE}, "e2e-wr")
        r = self.cmd(["deploy", "--cloudflare", "--path", d, "--branch", "main"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("https://e2e-wr.testsub.workers.dev", r.stdout)
        self.assertIn("HTTP 200", r.stdout)

    def test_cloudflare_down_exit_code(self):
        d = self.folder({"worker.js": MODULE}, "e2e-down")
        r = self.cmd(["deploy", "--cloudflare", "--json", "--path", d], LP_CF_API="http://127.0.0.1:%d/x" % dead_port())
        self.assertEqual(r.returncode, 12, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1])["event"], "error")

    def test_help_mentions_workers(self):
        r = self.cmd(["deploy", "--help"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("Workers", r.stdout)
        self.assertIn("--no-verify", r.stdout)


if __name__ == "__main__":
    unittest.main()
