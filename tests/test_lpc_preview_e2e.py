"""`lpc deploy --preview` wiring + the real command end to end (python -m lp.lpc.main) on fake Cloudflare + fake wrangler.
The preview URL the command prints is fetched from the fake (LPC_TEST_RESOLVE). No network, no real Cloudflare account.
"""
import json
import os
import subprocess
import sys
import unittest

import test_lpc_conn as T   # puts the repo root and tests/ on sys.path, sets LP_MASTER_BACKEND=file
from fakeconn import ACC, CF_TOKEN  # noqa: E402
from lp.lpc import cmd_deploy, out, ship  # noqa: E402
from test_lpc_preview import TOML, WORKER_V2, Base, git  # noqa: E402


class Wiring(Base):
    def test_preview_refuses_domain(self):
        with self.assertRaises(out.Fail) as e:
            cmd_deploy.run([self.t, "--preview", "--domain", "x.qa-zone.test"])
        self.assertEqual(e.exception.code, "usage")

    def test_spec_documents_preview(self):
        self.assertIn("--preview", cmd_deploy.SPEC["usage"])
        self.assertIn("preview", cmd_deploy.SPEC["json"])


class E2E(Base):
    """The real `lpc deploy --preview` command."""

    def lpc(self, *args, cwd=None, inp=None):
        env = dict(os.environ, PYTHONPATH=T.ROOT)
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), input=inp, capture_output=True, text=True, env=env,
                           cwd=cwd or self.t, timeout=120)
        self.no_token_anywhere(r.stdout, r.stderr)
        return r

    def fetch(self, url):
        return ship.fetch(url)

    def test_pages_and_worker_preview(self):
        r = self.lpc("connect", "cloudflare", "--token-stdin", "--json", inp=CF_TOKEN + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["account"], ACC)

        site = self.repo({"index.html": "<h1>pr</h1>"}, branch="feature/Login-Page")
        r = self.lpc("deploy", site, "--preview", "--name", "e2e-site", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        for k in ("ok", "kind", "url", "branch", "branch_source", "alias", "preview", "production", "project", "deployment_url",
                  "verified", "status"):
            self.assertIn(k, d)
        self.assertEqual((d["ok"], d["kind"], d["url"], d["branch"], d["verified"], d["production"]),
                         (True, "pages", "https://feature-login-page.e2e-site.pages.dev", "feature/Login-Page", True, False))
        self.assertEqual(self.fetch(d["url"]), 200)
        self.assertNotIn("e2e-site.pages.dev", self.f.sites)   # no production deploy happened

        r = self.lpc("deploy", site, "--preview", "--name", "e2e-site")   # human text
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Preview: https://feature-login-page.e2e-site.pages.dev", r.stdout)
        self.assertIn("HTTP 200", r.stdout)

        git(site, "checkout", "-q", "main")
        r = self.lpc("deploy", site, "--preview", "--name", "e2e-site", "--json")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "usage")

        w = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat/api")
        r = self.lpc("deploy", w, "--preview", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual((d["kind"], d["worker"], d["url"], d["verified"]), ("worker", "edge", "https://feat-api-edge.testsub.workers.dev", True))
        self.assertTrue(d["version_id"])
        self.assertEqual(self.fetch(d["url"]), 200)
        self.assertEqual(self.fetch(d["version_url"]), 200)
        self.assertNotIn("edge", self.f.workers)

        r = self.lpc("deploy", w, "--preview", "--branch", "other", "--json", cwd=w)
        self.assertEqual(json.loads(r.stdout)["url"], "https://other-edge.testsub.workers.dev")

    def test_preview_exit_codes(self):
        w = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        r = self.lpc("deploy", w, "--preview", "--json")
        self.assertEqual(r.returncode, 9, r.stdout)       # Cloudflare not connected
        self.assertIn("lpc connect cloudflare", r.stdout)
        r = self.lpc("connect", "cloudflare", "--token-stdin", inp=CF_TOKEN + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        os.environ["FAKEWRANGLER_PREVIEW"] = "off"
        r = self.lpc("deploy", w, "--preview", "--wait", "0", "--json")
        self.assertEqual(r.returncode, 11, r.stdout)      # uploaded, but the preview URL does not answer
        e = json.loads(r.stdout)["error"]
        self.assertEqual(e["code"], "timeout")
        self.assertIn("Preview URLs", e.get("hint", ""))
        r = self.lpc("deploy", w, "--preview", "--no-verify", "--json")
        self.assertEqual(r.returncode, 0, r.stdout)        # uploaded; the URL lpc built is marked as a guess
        d = json.loads(r.stdout)
        self.assertTrue(d["url_guessed"])
        self.assertIn("may not exist", d["note"])
        del os.environ["FAKEWRANGLER_PREVIEW"]
        os.environ["FAKEWRANGLER_NEW_WORKER"] = "refuse"
        r = self.lpc("deploy", w, "--preview", "--json")
        self.assertEqual(r.returncode, 6, r.stdout)        # a Worker never deployed: says to run a plain lpc deploy first
        self.assertIn("lpc deploy", json.loads(r.stdout)["error"]["hint"])
        del os.environ["FAKEWRANGLER_NEW_WORKER"]
        r = self.lpc("deploy", w, "--preview", "--branch", "x&calc", "--json")
        self.assertEqual(r.returncode, 2, r.stdout)        # cmd.exe metacharacters never reach wrangler
        self.assertNotIn("x&calc", json.dumps(self.wrangler_calls()))
        os.environ["FAKEWRANGLER_FAIL"] = "auth"
        r = self.lpc("deploy", w, "--preview", "--json")
        self.assertEqual(r.returncode, 13, r.stdout)
        r = self.lpc("deploy", w, "--preview", "--domain", "a.qa-zone.test", "--json")
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
