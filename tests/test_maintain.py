"""Docs build markers, routes (free first), bump/diff, sync (ff + conflict stop), propose/review/accept, hooks, self-update."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT, Registry, User  # noqa: E402

sys.path.insert(0, ROOT)
from lp import maintain, scaffold, yamlish  # noqa: E402

GENV = dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")


def sh(cwd, *cmd, check=True):
    p = subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, env=dict(os.environ, **GENV))
    if check and p.returncode:
        raise AssertionError("%s: %s %s" % (cmd, p.stdout, p.stderr))
    return p


def write(p, s):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(s)


class Maintain(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lp-mt-")
        self.reg = Registry()
        self.u = User("owner1", self.reg.url, self.d)
        self.u.env.update(GENV, LP_NO_UPDATE_CHECK="1")
        self.spaces = os.path.join(self.d, "spaces")
        self.u.env["LP_SPACES_PATH"] = self.spaces
        self.space = os.path.join(self.spaces, "space-demo")
        scaffold.init_space(self.space, "demo", "Demo", "testing", "owner1")
        scaffold.new_pack(self.space, "hello", "testing", "Say hello")

    def tearDown(self):
        self.u.stop()
        self.reg.close()
        shutil.rmtree(self.d, ignore_errors=True)

    def test_docs_build_keeps_hand_text(self):
        with open(os.path.join(self.space, "README.md"), "a") as f:
            f.write("\nHand-written intro.\n\n%s\nold junk\n%s\n\nHand-written footer.\n" % (maintain.START, maintain.END))
        self.u.lp("docs", "build", self.space)
        r = open(os.path.join(self.space, "README.md")).read()
        self.assertIn("Hand-written intro.", r)
        self.assertIn("Hand-written footer.", r)
        self.assertNotIn("old junk", r)
        self.assertIn("| [hello](hello/) | 0.1.0 | Say hello |", r)
        self.assertEqual(r.count(maintain.START), 1)
        a = open(os.path.join(self.space, "AGENTS.md")).read()
        self.assertIn("How an agent uses this space", a)     # template text kept
        self.assertIn(maintain.START, a)                     # block appended
        idx = open(os.path.join(self.space, "INDEX.md")).read()
        self.assertTrue(idx.startswith(maintain.START))
        self.assertIn("### hello 0.1.0", idx)
        self.assertIn("up to date", self.u.lp("docs", "build", self.space).stdout)

    def test_routes_free_first(self):
        pk = os.path.join(self.space, "hello", "pack.yaml")
        d = open(pk).read().replace("needs: {env: [], tools: []}", "needs: {env: [HELLO_API_KEY], tools: []}")
        d += ("routes:\n  - id: api\n    cost: paid\n    needs: {env: [HELLO_API_KEY]}\n"
              "  - id: local\n    cost: local\n    needs: {tools: [sh]}\n    run: echo local-route\n"
              "  - id: gpu\n    needs: {machine: vast-gpu}\n")
        write(pk, d)
        sy = os.path.join(self.space, "space.yaml")
        write(sy, open(sy).read().replace("env: []", "env:\n  - name: HELLO_API_KEY\n    packs: [hello]"))
        lint = json.loads(self.u.lp("pack", "lint", self.space, "--json").stdout)
        self.assertTrue(lint["ok"], lint)
        self.assertTrue(any("free-first" in w["msg"] for w in lint["warnings"]))
        use = json.loads(self.u.lp("pack", "use", "demo/hello", "--json").stdout)
        self.assertEqual(use["route"], "local")      # api needs a key we don't have; local needs sh
        self.assertIn("api route needs key HELLO_API_KEY", use["route_summary"])
        self.assertIn("gpu route needs machine vast-gpu", use["route_summary"])
        p = self.u.lp("run", "--pack", "demo/hello")
        self.assertIn("local-route", p.stdout)
        self.u.lp("machine", "add", "vast-gpu")
        use = json.loads(self.u.lp("pack", "use", "demo/hello", "--json", "--route", "gpu").stdout)
        self.assertEqual(use["route"], "gpu")
        self.u.lp("pack", "check", "demo/hello")
        res = json.load(open(os.path.join(self.space, "hello", "outcome", "results.json")))
        self.assertEqual(res["0.1.0"]["route"], "local")
        self.assertTrue(res["0.1.0"]["ok"])
        ov = json.loads(self.u.lp("keys", "--json").stdout)
        item = [x for x in ov["packs"] if x["pack"] == "hello"][0]
        self.assertEqual(item["route"], "local")
        self.assertIn("this pack runs free via local", item["summary"])
        self.assertIn("api route needs key HELLO_API_KEY", item["summary"])
        self.u.lp("key", "add", "HELLO_API_KEY", "--hosts", "api.example.com", "--no-sync", input="k" * 24)
        use = json.loads(self.u.lp("pack", "use", "demo/hello", "--json").stdout)
        self.assertEqual(use["route"], "api")   # first in list wins once ready (order is the author's free-first order)

    def test_bump_and_diff(self):
        sh(self.space, "git", "init", "-q")
        sh(self.space, "git", "add", "-A")
        sh(self.space, "git", "commit", "-qm", "init")
        write(os.path.join(self.space, "hello", "code", "hi.sh"), "echo hi\n")
        p = self.u.lp("pack", "bump", "demo/hello", "minor", "-m", "add hi.sh", "--commit")
        self.assertIn("0.1.0 -> 0.2.0", p.stdout)
        self.assertIn("PASS 1/1", p.stdout)
        self.assertIn("version: 0.2.0", open(os.path.join(self.space, "hello", "pack.yaml")).read())
        cl = open(os.path.join(self.space, "hello", "CHANGELOG.md")).read()
        self.assertIn("## 0.2.0 - ", cl)
        self.assertIn("- add hi.sh", cl)
        self.assertTrue(json.load(open(os.path.join(self.space, "hello", "outcome", "results.json")))["0.2.0"]["ok"])
        self.assertIn("0.2.0", open(os.path.join(self.space, "README.md")).read())
        d = self.u.lp("pack", "diff", "demo/hello@0.1.0..0.2.0").stdout
        self.assertIn("+echo hi", d)
        self.assertIn("-version: 0.1.0", d)

    def _upstream(self):
        bare = os.path.join(self.d, "upstream.git")
        # the bare repo's HEAD names main itself: with git's own default (master, when no init.defaultBranch is configured,
        # as on a fresh Linux user) clones of it check out an unborn master and see none of the pushed files
        sh(self.d, "git", "init", "-q", "--bare", "-b", "main", bare)
        sh(self.space, "git", "init", "-q", "-b", "main")
        sh(self.space, "git", "add", "-A")
        sh(self.space, "git", "commit", "-qm", "init")
        sh(self.space, "git", "remote", "add", "origin", bare)
        sh(self.space, "git", "push", "-q", "-u", "origin", "main")
        other = os.path.join(self.d, "other")
        sh(self.d, "git", "clone", "-q", bare, other)
        return bare, other

    def test_sync_ff_push_and_conflict_stop(self):
        bare, other = self._upstream()
        write(os.path.join(other, "hello", "spec", "source.md"), "# Source\n\nupstream edit\n")
        sh(other, "git", "commit", "-qam", "upstream edit")
        sh(other, "git", "push", "-q")
        st = json.loads(self.u.lp("status", "--json").stdout)["spaces"][0]
        self.assertEqual((st["ahead"], st["behind"]), (0, 1))
        self.assertTrue(st["lint"]["ok"])
        out = self.u.lp("space", "sync", "--all").stdout
        self.assertIn("pulled 1 commit", out)
        self.assertIn("upstream edit", open(os.path.join(self.space, "hello", "spec", "source.md")).read())
        # local commit is pushed
        write(os.path.join(self.space, "hello", "code", "a.sh"), "echo a\n")
        sh(self.space, "git", "add", "-A")
        sh(self.space, "git", "commit", "-qm", "local a")
        self.assertIn("pushed 1 commit", self.u.lp("space", "sync", "demo").stdout)
        # conflicting edits on both sides: sync stops, nothing overwritten
        sh(other, "git", "pull", "-q")
        write(os.path.join(other, "hello", "spec", "source.md"), "# Source\n\nTHEIRS\n")
        sh(other, "git", "commit", "-qam", "theirs")
        sh(other, "git", "push", "-q")
        write(os.path.join(self.space, "hello", "spec", "source.md"), "# Source\n\nMINE\n")
        sh(self.space, "git", "commit", "-qam", "mine")
        p = self.u.lp("space", "sync", "demo", check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("STOPPED: conflict", p.stdout)
        self.assertIn("MINE", open(os.path.join(self.space, "hello", "spec", "source.md")).read())
        self.assertEqual(sh(self.space, "git", "status", "--porcelain").stdout.strip(), "")
        # uncommitted local edit + upstream change to the same file: ff refused, edit kept
        sh(self.space, "git", "reset", "-q", "--hard", "origin/main")
        write(os.path.join(other, "hello", "spec", "source.md"), "# Source\n\nTHEIRS 2\n")
        sh(other, "git", "commit", "-qam", "theirs2")
        sh(other, "git", "push", "-q")
        write(os.path.join(self.space, "hello", "spec", "source.md"), "# Source\n\nUNSAVED\n")
        p = self.u.lp("space", "sync", "demo", check=False)
        self.assertIn("STOPPED", p.stdout)
        self.assertIn("UNSAVED", open(os.path.join(self.space, "hello", "spec", "source.md")).read())
        st = json.loads(self.u.lp("status", "--json").stdout)["spaces"][0]
        self.assertEqual(st["dirty_packs"], ["hello"])

    def test_propose_review_accept_via_registry(self):
        bare, other = self._upstream()
        self.u.lp("login", "--handle", "owner1")
        self.u.lp("space", "publish", self.space)
        contrib = User("contrib", self.reg.url, self.d)
        contrib.env.update(GENV, LP_NO_UPDATE_CHECK="1", PATH="/usr/bin:/bin")  # no gh on PATH -> registry fallback
        cspaces = os.path.join(self.d, "cspaces")
        os.makedirs(cspaces)
        sh(cspaces, "git", "clone", "-q", bare, "space-demo")
        contrib.env["LP_SPACES_PATH"] = cspaces
        contrib.lp("login", "--handle", "contrib")
        self.u.lp("share", "space:demo", "@contrib")
        contrib.accept_invites()
        write(os.path.join(cspaces, "space-demo", "hello", "code", "better.sh"), "echo better\n")
        p = contrib.lp("pack", "propose", "demo/hello", "-m", "better script")
        self.assertIn("recorded in the registry", p.stdout)
        rv = json.loads(self.u.lp("review", "--json").stdout)["proposals"]
        self.assertEqual(len(rv), 1)
        self.assertEqual(rv[0]["by"], "contrib")
        self.u.lp("accept", rv[0]["id"])
        self.assertTrue(os.path.exists(os.path.join(self.space, "hello", "code", "better.sh")))
        self.assertEqual(json.loads(self.u.lp("review", "--json").stdout)["proposals"], [])
        contrib.stop()

    def test_hooks_regenerate_docs_and_block_secrets(self):
        sh(self.space, "git", "init", "-q")
        self.u.lp("space", "hooks", self.space)
        hook_env = dict(self.u.env, **GENV)
        hook_env.pop("PYTHONPATH", None)
        sh(self.space, "git", "add", "-A")
        p = subprocess.run(["git", "commit", "-qm", "init"], cwd=self.space, env=hook_env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(maintain.START, sh(self.space, "git", "show", "HEAD:README.md").stdout)
        self.assertIn("INDEX.md", sh(self.space, "git", "show", "--name-only", "HEAD").stdout)
        write(os.path.join(self.space, "hello", "code", "leak.py"), "K = '%s'\n" % ("ghp_" + "Z9y8X7w6V5u4T3s2R1q0" * 2))
        sh(self.space, "git", "add", "-A")
        p = subprocess.run(["git", "commit", "-qm", "leak"], cwd=self.space, env=hook_env, capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("blocked", p.stderr)

    def test_self_update(self):
        dist = os.path.join(self.d, "dist")
        os.makedirs(dist)
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "build_pyz.py")], check=True, capture_output=True)
        shutil.copy(os.path.join(ROOT, "dist", "lp.pyz"), os.path.join(dist, "new.pyz"))
        with open(os.path.join(dist, "new.pyz"), "ab") as f:
            f.write(b"")  # same content, new version label in the manifest
        installed = os.path.join(self.d, "bin", "lp.pyz")
        os.makedirs(os.path.dirname(installed))
        shutil.copy(os.path.join(ROOT, "dist", "lp.pyz"), installed)
        h = hashlib.sha256(open(os.path.join(dist, "new.pyz"), "rb").read()).hexdigest()

        class Q(SimpleHTTPRequestHandler):
            def __init__(s, *a, **k):
                super().__init__(*a, directory=dist, **k)

            def log_message(s, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Q)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            env = dict(self.u.env, LP_UPDATE_URL=base + "/latest.json")
            env.pop("PYTHONPATH", None)
            json.dump({"version": "99.0.0", "url": base + "/new.pyz", "sha256": "0" * 64}, open(os.path.join(dist, "latest.json"), "w"))
            p = subprocess.run([sys.executable, installed, "self-update"], env=env, capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("sha256 mismatch", p.stderr)
            json.dump({"version": "99.0.0", "url": base + "/new.pyz", "sha256": h}, open(os.path.join(dist, "latest.json"), "w"))
            p = subprocess.run([sys.executable, installed, "self-update", "--check"], env=env, capture_output=True, text=True)
            self.assertIn("update available", p.stdout)
            p = subprocess.run([sys.executable, installed, "self-update"], env=env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("sha256 ok", p.stdout)
            p = subprocess.run([sys.executable, installed, "--version"], env=env, capture_output=True, text=True)
            self.assertIn("lp ", p.stdout)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
