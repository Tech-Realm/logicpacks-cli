"""lp/lpc/preview.py (lpc deploy --preview): per-branch previews on fake Cloudflare + fake wrangler (tests/fakeconn.py,
tests/fakewrangler.py), in-process. No network, no real Cloudflare account. The command itself: test_lpc_preview_e2e.py.
"""
import json
import os
import subprocess
import unittest
from unittest import mock

import test_lpc_conn as T   # also puts the repo root and tests/ on sys.path, sets LP_MASTER_BACKEND=file
from lp.lpc import preview, ship  # noqa: E402
from lp.util import LpError  # noqa: E402

WORKER_V1 = "export default { fetch() { return new Response('v1') } }\n"
WORKER_V2 = "export default { fetch() { return new Response('v2 preview') } }\n"
TOML = 'name = "edge"\nmain = "src/index.js"\ncompatibility_date = "2025-01-01"\n'


def git(d, *args):
    r = subprocess.run(["git", "-C", d, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid"] + list(args),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class Base(T.Base):
    def repo(self, files, branch="feature/Login-Page", detached=False):
        d = self.folder(files)
        git(d, "init", "-q", "-b", "main")
        git(d, "add", "-A")
        git(d, "commit", "-q", "-m", "one")
        if branch and branch != "main":
            git(d, "checkout", "-q", "-b", branch)
        if detached:
            git(d, "checkout", "-q", "--detach", "HEAD")
        return d

    def wrangler_calls(self):
        p = os.path.join(self.t, "wrangler.log")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f]


class Branch(Base):
    def test_flag_env_git_detached(self):
        d = self.repo({"index.html": "x"}, branch="feat/x")
        self.assertEqual(preview.branch_of(d, "given"), ("given", "flag"))
        self.assertEqual(preview.branch_of(d), ("feat/x", "git"))
        with mock.patch.dict(os.environ, {"GITHUB_HEAD_REF": "pr-branch"}):
            self.assertEqual(preview.branch_of(d), ("pr-branch", "env"))
        git(d, "checkout", "-q", "--detach", "HEAD")
        sha = git(d, "rev-parse", "--short", "HEAD")
        self.assertEqual(preview.branch_of(d), (sha, "detached"))

    def test_no_git_is_a_usage_error(self):
        d = self.folder({"index.html": "x"})
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": self.t}):
            with self.assertRaises(LpError) as e:
                preview.branch_of(d)
        self.assertEqual(e.exception.code, 2)
        self.assertIn("--branch", str(e.exception))

    def test_unsafe_branch_names_refused(self):
        # cmd.exe metacharacters (wrangler.cmd on Windows): a PR author controls GITHUB_HEAD_REF
        d = self.repo({"index.html": "x"}, branch="feat/ok")
        for bad in ("x&calc", "a|b;c", "50%off", "a^b", "a>b", "a b", '"q"', "-rf"):
            with self.assertRaises(LpError) as e:
                preview.branch_of(d, bad)
            self.assertEqual(e.exception.code, 2, bad)
            with mock.patch.dict(os.environ, {"GITHUB_HEAD_REF": bad}):
                with self.assertRaises(LpError) as e:
                    preview.branch_of(d)
                self.assertEqual(e.exception.code, 2, bad)
                self.assertIn("GITHUB_HEAD_REF", str(e.exception))
        git(d, "checkout", "-q", "-b", "feat&calc")
        with self.assertRaises(LpError) as e:
            preview.branch_of(d)
        self.assertEqual(e.exception.code, 2)
        self.assertEqual(preview.branch_of(d, "feature/Login_Page-1.2"), ("feature/Login_Page-1.2", "flag"))

    def test_more_ci_variables(self):
        d = self.repo({"index.html": "x"}, branch="main", detached=True)
        for var in ("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "CI_COMMIT_REF_NAME", "CIRCLE_BRANCH", "BUILDKITE_BRANCH", "BITBUCKET_BRANCH"):
            with mock.patch.dict(os.environ, {var: "ci/feat"}):
                self.assertEqual(preview.branch_of(d), ("ci/feat", "env"), var)
        with mock.patch.dict(os.environ, {"CI_COMMIT_REF_NAME": "main", "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "mr-src"}):
            self.assertEqual(preview.branch_of(d), ("mr-src", "env"))   # the MR source branch, not the target ref

    def test_production_names_any_case(self):
        for b in ("Main", "MASTER", "Production"):
            with self.assertRaises(LpError) as e:
                preview._refuse_prod(b)
            self.assertEqual(e.exception.code, 2)
        with self.assertRaises(LpError):
            preview._refuse_prod("Develop", "develop")
        preview._refuse_prod("mainline")

    def test_classify(self):
        self.assertEqual(preview._classify("Uploaded 10000 files (10000 KiB)"), 1)
        self.assertEqual(preview._classify("X [ERROR] Authentication error [code: 10000]"), 13)
        self.assertEqual(preview._classify("failed [code: 10000]"), 13)

    def test_aliases(self):
        self.assertEqual(preview.pages_alias("feature/Login-Page"), "feature-login-page")
        self.assertEqual(preview.pages_alias("a" * 40), "a" * 28)
        self.assertEqual(preview.worker_alias("feature//Login_Page", "edge"), "feature-login-page")
        self.assertEqual(preview.worker_alias("123-fix", "edge"), "b-123-fix")
        self.assertEqual(preview.worker_alias("1a2b3c4", "edge", detached=True), "sha-1a2b3c4")
        a = preview.worker_alias("x" * 80, "edge")
        self.assertEqual(len(a) + 1 + len("edge"), 63)
        self.assertIsNone(preview.worker_alias("feat", "w" * 62))


class Pages(Base):
    def test_branch_alias_and_production_untouched(self):
        self.connect(gh=False)
        d = self.repo({"index.html": "<h1>prod</h1>"}, branch="main")
        ship.deploy(d, name="site", out=lambda *a: None)
        git(d, "checkout", "-q", "-b", "feature/Login-Page")
        with open(os.path.join(d, "index.html"), "w") as f:
            f.write("<h1>preview</h1>")
        with open(os.path.join(d, ".env"), "w") as f:
            f.write("A=1")
        lines = []
        res = preview.deploy(d, name="site", out=lines.append)
        self.assertEqual(res["url"], "https://feature-login-page.site.pages.dev")
        self.assertEqual((res["kind"], res["branch"], res["branch_source"], res["alias"]), ("pages", "feature/Login-Page", "git", "feature-login-page"))
        self.assertEqual((res["preview"], res["production"], res["verified"], res["status"]), (True, False, True, 200))
        self.assertTrue(res["deployment_url"].endswith(".site.pages.dev"))
        self.assertNotEqual(res["deployment_url"], res["url"])
        self.assertEqual(self.f.sites["site.pages.dev"]["index.html"], "<h1>prod</h1>")           # production untouched
        self.assertEqual(self.f.sites["feature-login-page.site.pages.dev"]["index.html"], "<h1>preview</h1>")
        self.assertNotIn(".env", self.f.sites["feature-login-page.site.pages.dev"])
        self.assertEqual(self.f.pages_deploys[-1]["production"], False)
        argv = self.wrangler_calls()[-1]
        self.assertEqual(argv[:2], ["pages", "deploy"])
        self.assertEqual(argv[argv.index("--branch") + 1], "feature/Login-Page")
        self.no_token_anywhere(json.dumps(self.wrangler_calls()), "\n".join(lines), json.dumps(res))

    def test_production_deploy_refuses_unsafe_branch_too(self):
        self.connect(gh=False)
        d = self.repo({"index.html": "x"}, branch="feat/ok")
        with self.assertRaises(LpError) as e:
            ship.deploy(d, name="site4", branch="x&calc", out=lambda *a: None)
        self.assertEqual(e.exception.code, 2)
        self.assertEqual(self.wrangler_calls(), [])

    def test_old_wrangler_without_alias_line(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_PAGES_ALIAS"] = "0"
        d = self.repo({"index.html": "x"}, branch="Fix_42")
        res = preview.deploy(d, name="site2", out=lambda *a: None)
        self.assertEqual(res["url"], "https://fix-42.site2.pages.dev")
        self.assertTrue(res["verified"])

    def test_production_branch_refused(self):
        self.connect(gh=False)
        d = self.repo({"index.html": "x"}, branch="main")
        with self.assertRaises(LpError) as e:
            preview.deploy(d, name="site3", out=lambda *a: None)
        self.assertEqual(e.exception.code, 2)
        self.assertIn("production branch", str(e.exception))
        with self.assertRaises(LpError):
            preview.deploy(d, name="site3", branch="master", out=lambda *a: None)
        self.assertEqual(self.f.pages_deploys, [])
        self.assertEqual(self.wrangler_calls(), [])

    def test_project_production_branch_refused(self):
        self.connect(gh=False)
        d = self.repo({"index.html": "x"}, branch="release")
        self.f.pages["rel"] = {"name": "rel", "subdomain": "rel.pages.dev", "domains": [], "production_branch": "release"}
        with self.assertRaises(LpError) as e:
            preview.deploy(d, name="rel", out=lambda *a: None)
        self.assertIn("release is the production branch", str(e.exception))
        self.assertEqual(self.f.pages_deploys, [])

    def test_detached_head_uses_the_short_sha(self):
        self.connect(gh=False)
        d = self.repo({"index.html": "x"}, branch="main", detached=True)
        sha = git(d, "rev-parse", "--short", "HEAD")
        res = preview.deploy(d, name="det", out=lambda *a: None)
        self.assertEqual((res["branch"], res["branch_source"]), (sha, "detached"))
        self.assertEqual(res["url"], "https://%s.det.pages.dev" % sha)
        self.assertTrue(res["verified"])

    def test_auth_and_network_failures_have_codes(self):
        self.connect(gh=False)
        d = self.repo({"index.html": "x"})
        os.environ["FAKEWRANGLER_FAIL"] = "auth"
        with self.assertRaises(LpError) as e:
            preview.deploy(d, name="bad", out=lambda *a: None)
        self.assertEqual(e.exception.code, 13)
        self.no_token_anywhere(str(e.exception))


class Workers(Base):
    def test_version_upload_leaves_production(self):
        self.connect(gh=False)
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V1}, branch="main")
        ship.deploy(d, name="edge", out=lambda *a: None)
        self.assertEqual(self.f.workers["edge"]["body"], WORKER_V1.encode())
        git(d, "checkout", "-q", "-b", "feat/new-api")
        with open(os.path.join(d, "src", "index.js"), "w") as f:
            f.write(WORKER_V2)
        res = preview.deploy(d, out=lambda *a: None)
        self.assertEqual((res["kind"], res["worker"], res["alias"], res["branch"]), ("worker", "edge", "feat-new-api", "feat/new-api"))
        self.assertEqual(res["url"], "https://feat-new-api-edge.testsub.workers.dev")
        self.assertEqual(res["version_url"], "https://%s-edge.testsub.workers.dev" % res["version_id"][:8])
        self.assertEqual((res["verified"], res["preview"], res["production"]), (True, True, False))
        self.assertEqual(self.f.workers["edge"]["body"], WORKER_V1.encode())     # production still serves v1
        self.assertEqual(self.f.versions[-1]["body"], WORKER_V2)
        argv = self.wrangler_calls()[-1]
        self.assertEqual(argv[:2], ["versions", "upload"])
        self.assertEqual(argv[argv.index("--preview-alias") + 1], "feat-new-api")
        self.assertNotIn("deploy", argv[:1])
        self.no_token_anywhere(json.dumps(self.wrangler_calls()), json.dumps(res))

    def test_lone_worker_js(self):
        self.connect(gh=False)
        d = self.repo({"worker.js": WORKER_V2}, branch="try-1")
        res = preview.deploy(d, name="solo", out=lambda *a: None)
        argv = self.wrangler_calls()[-1]
        self.assertEqual(argv[2], "worker.js")
        self.assertIn("--compatibility-date", argv)
        self.assertEqual(res["url"], "https://try-1-solo.testsub.workers.dev")
        self.assertTrue(res["verified"])
        self.assertNotIn("solo", self.f.workers)   # never deployed to production

    def test_detached_alias_starts_with_a_letter(self):
        self.connect(gh=False)
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="main", detached=True)
        sha = git(d, "rev-parse", "--short", "HEAD")
        res = preview.deploy(d, out=lambda *a: None)
        self.assertEqual(res["alias"], "sha-" + sha)
        self.assertEqual(res["url"], "https://sha-%s-edge.testsub.workers.dev" % sha)

    def test_preview_urls_off_says_so(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_PREVIEW"] = "off"
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        res = preview.deploy(d, wait=0, out=lambda *a: None)
        self.assertIn("Preview URLs", res["note"])
        self.assertEqual(res["url"], "https://feat-edge.testsub.workers.dev")
        self.assertFalse(res["verified"])
        self.assertIsNone(res["version_url"])

    def test_no_verify_guessed_url_is_marked(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_PREVIEW"] = "off"
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        res = preview.deploy(d, check=False, out=lambda *a: None)
        self.assertTrue(res["url_guessed"])
        self.assertNotIn("verified", res)
        self.assertIn("may not exist", preview.text(res))

    def test_guessed_url_is_checked_once_not_for_the_full_wait(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_PREVIEW"] = "off"
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        waits = []
        real = ship.verify
        with mock.patch.object(ship, "verify", lambda url, wait=90: waits.append(wait) or real(url, wait)):
            res = preview.deploy(d, wait=90, out=lambda *a: None)
        self.assertEqual(waits, [0])
        self.assertFalse(res["verified"])

    def test_real_url_is_not_marked_guessed(self):
        self.connect(gh=False)
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        self.assertFalse(preview.deploy(d, out=lambda *a: None)["url_guessed"])

    def test_no_url_and_no_version_id_is_an_error_not_a_broken_url(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_PREVIEW"] = "off"
        os.environ["FAKEWRANGLER_VERSION_ID"] = "0"
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        with mock.patch.object(preview, "worker_alias", return_value=None):
            with self.assertRaises(LpError) as e:
                preview.deploy(d, out=lambda *a: None)
        self.assertIn("no version ID", str(e.exception))
        self.assertNotIn("https://-", str(e.exception))

    def test_subdomain_lookup_outage_is_network(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_PREVIEW"] = "off"
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        from lp.lpc import conn
        real = conn.cf

        def cf(method, path, *a, **k):
            if path.endswith("/workers/subdomain"):
                raise LpError("cannot reach api.cloudflare.com: timed out", code=12)
            return real(method, path, *a, **k)
        with mock.patch.object(conn, "cf", cf):
            with self.assertRaises(LpError) as e:
                preview.deploy(d, out=lambda *a: None)
        self.assertEqual(e.exception.code, 12)

    def test_never_deployed_worker_gets_a_clear_hint(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_NEW_WORKER"] = "refuse"
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        with self.assertRaises(LpError) as e:
            preview.deploy(d, out=lambda *a: None)
        self.assertEqual(e.exception.code, 6)
        self.assertIn("lpc deploy", e.exception.hint)
        self.assertIn("does not exist", str(e.exception))
        git(d, "checkout", "-q", "main")
        ship.deploy(d, out=lambda *a: None)          # the production deploy creates it; then previews work
        git(d, "checkout", "-q", "feat")
        res = preview.deploy(d, out=lambda *a: None)
        self.assertTrue(res["verified"])

    def test_network_failure(self):
        self.connect(gh=False)
        os.environ["FAKEWRANGLER_FAIL"] = "net"
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        with self.assertRaises(LpError) as e:
            preview.deploy(d, out=lambda *a: None)
        self.assertEqual(e.exception.code, 12)

    def test_no_wrangler_is_missing_dependency(self):
        self.connect(gh=False)
        d = self.repo({"wrangler.toml": TOML, "src/index.js": WORKER_V2}, branch="feat")
        from lp import cflogin
        with mock.patch.object(cflogin, "wrangler", side_effect=LpError("Node.js is needed")):
            with self.assertRaises(LpError) as e:
                preview.deploy(d, out=lambda *a: None)
        self.assertEqual(e.exception.code, 9)


if __name__ == "__main__":
    unittest.main()
