"""lp deploy: joining a deploy that already runs, env per preview, the rollback note, the plan line and monorepos (--root), and the
always-on question when a domain goes on a sleeping backend. Fake LogicPacks; no network."""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-fu-"))
from lp import deploy as D  # noqa: E402
from lp.util import LpError  # noqa: E402


def capture(fn, *a, js=True, tty=False, answer="n"):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(D.OUT, json=js), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
            mock.patch("sys.stdin") as i, mock.patch("builtins.input", return_value=answer), mock.patch.object(D.time, "sleep"):
        i.isatty.return_value = tty
        try:
            r, e = fn(*a), None
        except LpError as x:
            r, e = None, x
    lines = [json.loads(l) for l in out.getvalue().splitlines() if l.startswith("{")]
    return r, e, lines, out.getvalue(), err.getvalue()


class Join(unittest.TestCase):
    def go(self, final):
        calls = []

        def lpd(method, path, body=None, raw=None, **k):
            calls.append((method, path))
            if method == "POST":
                e = LpError("LogicPacks Deploy: a deploy of this branch is already running")
                e.http, e.kind = 409, "deploy_running"
                e.body = {"kind": "deploy_running", "release": 7, "since": 1797000000, "poll": "/v1/apps/shop/releases/7", "error": "running"}
                raise e
            return dict({"n": 7, "branch": "main", "url": "https://shop-ann.apps.test", "status": final}, log="npm ERR! boom")
        with mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "pack_dir", return_value=(b"x" * 100, [])):
            return capture(D.deploy_backend, {"dir": "."}, "shop", "main") + (calls,)

    def test_joins_the_running_deploy_and_follows_it(self):
        r, e, lines, out, err, calls = self.go("live")
        self.assertIsNone(e)
        self.assertEqual(lines[0], {"event": "joined", "app": "shop", "branch": "main", "release": 7, "since": 1797000000, "poll": "/v1/apps/shop/releases/7"})
        self.assertEqual((r["release"], r["joined"]), (7, True))
        self.assertIn("files were not sent", r["note"])
        self.assertIn(("GET", "/v1/apps/shop/releases/7"), calls)

    def test_the_joined_deploy_failing_is_our_failure(self):
        r, e, lines, out, err, calls = self.go("failed")
        self.assertIn("backend deploy failed", str(e))

    def test_text_mode_says_it(self):
        def lpd(method, path, body=None, raw=None, **k):
            if method == "POST":
                e = LpError("x")
                e.http, e.body = 409, {"kind": "deploy_running", "release": 3, "since": 1797000000, "poll": "/p"}
                raise e
            return {"n": 3, "branch": "main", "url": "u", "status": "live"}
        with mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "pack_dir", return_value=(b"x" * 100, [])):
            r, e, lines, out, err = capture(D.deploy_backend, {"dir": "."}, "shop", "main", js=False)
        self.assertIn("already running since", out)
        self.assertIn("(release 3), following it", out)

    def test_a_long_joined_deploy_prints_still_lines(self):
        clock = [1000.0]

        def lpd(method, path, body=None, raw=None, **k):
            if method == "POST":
                e = LpError("x")
                e.http, e.body = 409, {"kind": "deploy_running", "release": 5, "since": 1797000000, "poll": "/p"}
                raise e
            clock[0] += 25
            return {"n": 5, "branch": "main", "url": "u", "status": "live" if clock[0] > 1100 else "installing"}
        with mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "pack_dir", return_value=(b"x" * 100, [])), \
                mock.patch.object(D.time, "time", side_effect=lambda: clock[0]):
            r, e, lines, out, err = capture(D.deploy_backend, {"dir": "."}, "shop", "main", js=False)
        self.assertIsNone(e)
        self.assertIn("still installing (", out)

    def test_other_409_is_still_an_error(self):
        def lpd(method, path, body=None, raw=None, **k):
            e = LpError("LogicPacks Deploy: name taken")
            e.http, e.body = 409, {"error": "name taken"}
            raise e
        with mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "pack_dir", return_value=(b"x" * 100, [])):
            r, e, *_ = capture(D.deploy_backend, {"dir": "."}, "shop", "main")
        self.assertIn("name taken", str(e))


class Env(unittest.TestCase):
    def go(self, ecmd, pairs=(), branch=None, answer=None):
        calls = []

        def lpd(method, path, body=None, **k):
            calls.append((method, path, body))
            return answer or {"keys": ["A", "B"], "restarted": ["main"], "next_start": ["feat"], "branch": branch, "branch_keys": ["B"]}
        a = argparse.Namespace(ecmd=ecmd, pairs=list(pairs), branch=branch, env_file=None, no_restart=False, app="shop", path=".")
        with mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "_app_for", return_value="shop"):
            return capture(D.cmd_env, a, js=False) + (calls,)

    def test_branch_only_when_given(self):
        *_, calls = self.go("set", ["A=1"])
        self.assertEqual(calls[0][1], "/v1/apps/shop/env")
        r, e, lines, out, err, calls = self.go("set", ["A=1"], branch="feat")
        self.assertEqual(calls[0][1], "/v1/apps/shop/env?branch=feat")
        self.assertIn("at their next start: feat", out)
        self.assertIn("(branch feat)", out)

    def test_ls_marks_the_previews_own(self):
        r, e, lines, out, err, calls = self.go("ls", branch="feat")
        self.assertEqual(calls[0][:2], ("GET", "/v1/apps/shop/env?branch=feat"))
        self.assertIn("B   (this preview's own)", out)
        self.assertNotIn("A   (this", out)


class Rollback(unittest.TestCase):
    def test_note_is_printed(self):
        def lpd(method, path, body=None, **k):
            if "/site/" in path:
                raise LpError("no site")
            return {"ok": True, "release": 4, "url": "u", "env_changed": ["DB_URL"], "note": "env is today's: DB_URL changed since release 4"}
        a = argparse.Namespace(branch=None, to=None, frontend_only=False, backend_only=False, app="shop", path=".", site_to=None)
        with mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "_pages_ok", return_value=False):
            r, e, lines, out, err = capture(D.cmd_rollback, a, js=False)
        self.assertIn("DB_URL changed since release 4", out)


class RollbackParts(unittest.TestCase):
    """r2-deploy-rollback-site-to-moves-both: --site-to N moved the backend too, --to N the frontend too."""
    def go(self, site_none=False, **opts):
        calls = []

        def lpd(method, path, body=None, **k):
            calls.append((path.split("?")[0], body))
            if "/site/" in path:
                if site_none:
                    raise LpError("no earlier site release")
                return {"ok": True, "release": (body or {}).get("release", 1), "url": "u"}
            return {"ok": True, "release": (body or {}).get("release", 1), "url": "u"}
        a = argparse.Namespace(**dict(dict(branch=None, to=None, site_to=None, frontend_only=False, backend_only=False, app="shop", path="."), **opts))
        with mock.patch.object(D, "lpd", side_effect=lpd), mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "_pages_ok", return_value=False):
            r = capture(D.cmd_rollback, a, js=False)
        return r[0], calls

    def test_site_to_moves_only_the_frontend(self):
        r, calls = self.go(site_to=1)
        self.assertEqual((r, calls), (0, [("/v1/apps/shop/site/rollback", {"release": 1})]))

    def test_to_moves_only_the_backend(self):
        r, calls = self.go(to=2)
        self.assertEqual((r, calls), (0, [("/v1/apps/shop/rollback", {"release": 2})]))

    def test_both_or_neither_move_both(self):
        self.assertEqual(len(self.go(to=2, site_to=1)[1]), 2)
        self.assertEqual(len(self.go()[1]), 2)

    def test_the_asked_part_failing_is_not_exit_0(self):
        r, calls = self.go(site_to=1, site_none=True)
        self.assertEqual(r, 1)


def tree(files):
    d = tempfile.mkdtemp(prefix="lp-mono-")
    for p, body in files.items():
        os.makedirs(os.path.dirname(os.path.join(d, p)), exist_ok=True)
        with open(os.path.join(d, p), "w") as f:
            f.write(body)
    return d


EXPRESS = json.dumps({"dependencies": {"express": "4"}, "scripts": {"start": "node server.js"}})
VITE = json.dumps({"devDependencies": {"vite": "5"}, "scripts": {"build": "vite build"}})


class Plan(unittest.TestCase):
    def go(self, folder, js=True, **opts):
        a = argparse.Namespace(**dict({"path": folder, "app": "shop", "branch": "main", "backend_only": False, "frontend_only": False, "start": None,
                                       "env_file": None, "size": None, "always_on": None, "cloudflare": False, "hosted": False, "no_spa": False,
                                       "root": None}, **opts))
        with mock.patch.object(D, "deploy_backend", return_value={"url": "u", "release": 1}) as b, \
                mock.patch.object(D, "deploy_site", return_value={"hosted": True, "url": "u", "release": 1, "files": 1}), \
                mock.patch.object(D, "new_app_notice"), mock.patch.object(D, "first_run_notice"):
            r = capture(D.cmd_deploy, a, js=js)
            return r + (b,)

    def test_workspaces_repo_stops_with_the_list(self):
        root = tree({"package.json": json.dumps({"workspaces": ["apps/*"]}), "apps/api/package.json": EXPRESS, "apps/web/package.json": VITE})
        r, e, lines, out, err, b = self.go(root)
        self.assertIn("monorepo", str(e))
        self.assertIn("apps/api  (backend)", str(e))
        self.assertIn("--root", str(e))
        self.assertEqual(lines[0]["event"], "plan_needed")
        self.assertEqual({c["dir"] for c in lines[0]["candidates"]}, {"apps/api", "apps/web"})
        b.assert_not_called()

    def test_two_backends_stop_too(self):
        root = tree({"server/package.json": EXPRESS, "api/requirements.txt": "fastapi\n"})
        r, e, *_ = self.go(root)
        self.assertIn("monorepo", str(e))

    def test_root_picks_and_is_remembered(self):
        root = tree({"package.json": json.dumps({"workspaces": ["apps/*"]}), "apps/api/package.json": EXPRESS, "apps/web/package.json": VITE})
        r, e, lines, out, err, b = self.go(root, root="apps/api")
        self.assertIsNone(e)
        self.assertEqual(D._rel(b.call_args[0][0]["dir"], root), "apps/api")
        self.assertEqual(len(lines), 1)                     # one JSON line, as before
        plan = lines[0]["plan"]
        self.assertEqual((plan["backend"]["dir"], plan["backend"]["start"]), ("apps/api", "npm start"))
        self.assertEqual(D.load_conf(root)["backend_dir"], "apps/api")
        r, e, *_ = self.go(root)                            # the next deploy: no question
        self.assertIsNone(e)

    def test_plain_frontend_and_backend_still_deploy_with_a_plan_line(self):
        root = tree({"backend/requirements.txt": "fastapi\n", "frontend/package.json": VITE})
        r, e, lines, out, err, b = self.go(root, js=False)
        self.assertIsNone(e)
        self.assertIn("Plan: backend backend (python: pip install -r requirements.txt; start: detected on the server", out)
        self.assertIn("frontend frontend (vite: npm run build -> dist)", out)

    def test_root_without_a_backend(self):
        root = tree({"docs/readme.md": "x"})
        r, e, *_ = self.go(root, root="docs")
        self.assertIn("no backend in docs", str(e))


class WakeHint(unittest.TestCase):
    def go(self, app, tty=False, answer="n"):
        posts = []

        def lpd(method, path, body=None, **k):
            if method == "POST":
                posts.append((path, body))
                return {}
            return app
        with mock.patch.object(D, "lpd", side_effect=lpd):
            r = capture(D._wake_hint, argparse.Namespace(), "shop", js=not tty, tty=tty, answer=answer)
        return r + (posts,)

    SLEEPY = {"always_on": False, "credits_per_hour_awake": 1, "deployments": [{"branch": "main"}]}

    def test_sleeping_backend_gets_the_sentence_and_command(self):
        r, e, lines, out, err, posts = self.go(self.SLEEPY)
        self.assertEqual((lines[0]["event"], lines[0]["credits_per_day"], posts), ("always_on_suggested", 24, []))
        self.assertIn("--always-on", lines[0]["command"])

    def test_yes_on_a_terminal_switches_it(self):
        r, e, lines, out, err, posts = self.go(self.SLEEPY, tty=True, answer="y")
        self.assertEqual(posts, [("/v1/apps/shop/settings", {"always_on": True})])
        self.assertTrue(r["done"])

    def test_always_on_or_site_only_says_nothing(self):
        for app in (dict(self.SLEEPY, always_on=True), {"always_on": False, "deployments": []}):
            r, e, lines, out, err, posts = self.go(app)
            self.assertIsNone(r)
            self.assertEqual(lines, [])


if __name__ == "__main__":
    unittest.main()
