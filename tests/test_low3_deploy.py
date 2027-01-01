"""Low sweep round 3 (lp-B): lp deploy texts, exit codes and checks. Fake server; no network."""
import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-low3-dep-"))
from lp import deploy as D  # noqa: E402
from lp.util import LpError  # noqa: E402


def run(fn, *a, json_mode=False):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(D.OUT, json=json_mode), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a)
    return rc, out.getvalue(), err.getvalue()


def ns(**kw):
    return argparse.Namespace(**kw)


def parser():
    p = argparse.ArgumentParser(prog="logicpacks")
    D.add_parsers(p.add_subparsers(dest="cmd"))
    return p


CREDITS = {"balance": 30, "monthly_allowance": 0, "resets": "2026-12-29 11:00 UTC", "burn_per_hour_now": 1,
           "runs_out_at_current_rate": "2026-12-30 05:00 UTC", "used_this_month": {"machine:m634f0f42df": 7, "shop (main)": 2},
           "sizes": {"small": {"cpus": 0.25, "ram": "256M", "credits_per_hour": 1}}, "more": "enter a credits code: https://logicpacks.io/access"}


class Texts(unittest.TestCase):
    def test_help_and_credits_name_payments(self):          # r2-billing-deploy-help-no-payments-stale, r2-guest-lp-deploy-stale-help
        self.assertNotIn("no payments", D.__doc__)
        self.assertNotIn("Free monthly credits for everyone", D.__doc__)
        self.assertIn("pay as you go", D.credits_text(CREDITS))

    def test_credits_text_no_reset_to_zero_no_raw_ids(self):  # r2-deploy-credits-reset-text-contradicts, r3-deploy-env-credits-error-texts
        t = D.credits_text(CREDITS)
        self.assertNotIn("resets to the monthly 0", t)
        self.assertNotIn("machine:", t)
        self.assertIn("workspace m634f0f42df", t)
        self.assertIn("1 credit/hour", t)
        t = D.credits_text(dict(CREDITS, monthly_allowance=50))
        self.assertIn("your plan adds 50", t)

    def test_branch_production_named_in_help(self):          # r2-deploy-branch-production-deploys-prod
        self.assertIn("main, master or production = production", next(t["description"] for t in D.MCP_TOOLS if t["name"] == "deploy"))
        h = parser().format_help() + parser()._subparsers._group_actions[0].choices["deploy"].format_help()
        h = " ".join(h.split())     # argparse wraps the help
        self.assertIn("main, master or production = production", h)

    def test_empty_folder_lists_every_folder_looked_in(self):  # r2-deploy-cli-text-nits (6)
        d = tempfile.mkdtemp()
        try:
            a = ns(sealed_preview=None, path=d, root=None, backend_only=False, frontend_only=False, app="shop", branch="main", start=None)
            with self.assertRaises(LpError) as e:
                run(D.cmd_deploy, a)
            for f in ("client/", "server/", "site/", "ui/"):
                self.assertIn(f, str(e.exception))
        finally:
            shutil.rmtree(d)


class Delete(unittest.TestCase):
    def go(self, branch, answer):
        a = ns(app="shop", branch=branch, yes=True, frontend=False, cloudflare_only=False, hostname=None, path=".")
        with mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "lpd", return_value=answer), \
                mock.patch.object(D, "_tunnel_hosts", return_value=[]), mock.patch.object(D, "_cloudflare_cleanup", return_value=([], [])):
            return run(D.cmd_delete, a)

    def test_text_not_json(self):                              # r1-deploy-delete-raw-json-whoami-signin, r5-deploy-delete-raw-json-and-prompt
        rc, out, _ = self.go(None, {"ok": True, "deleted": ["main"], "app_deleted": True, "edge_domains": []})
        self.assertEqual(rc, 0)
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn("Deleted shop", out)
        rc, out, _ = self.go("qa", {"ok": True, "deleted": ["qa"], "app_deleted": False})
        self.assertIn("Deleted the qa preview of shop.", out)

    def test_missing_preview_is_an_error(self):               # r2-deploy-cli-messages-noop-delete-rollback-slots, r2-deploy-cli-text-nits (5)
        with self.assertRaises(LpError) as e:
            self.go("nope", {"ok": True, "deleted": [], "app_deleted": False})
        self.assertIn("no preview nope", str(e.exception))
        self.assertEqual(e.exception.code, 1)

    def test_prompt_no_pages_era_wording(self):                # r5-deploy-delete-raw-json-and-prompt
        a = ns(app="shop", branch=None, yes=False, frontend=False, cloudflare_only=False, hostname=None, path=".")
        with mock.patch.object(D, "_app_for", return_value="shop"), mock.patch("sys.stdin") as i:
            i.isatty.return_value = False
            with self.assertRaises(LpError) as e:
                D.cmd_delete(a)
        self.assertNotIn("frontend project with --frontend", str(e.exception))
        self.assertIn("its site", str(e.exception))


class Names(unittest.TestCase):
    def test_given_app_name_is_refused_not_rewritten(self):   # r2-deploy-app-name-silently-rewritten
        for bad in ("../vqf", "R2VF", "vqf/../r2vf", "x" * 70, "a", "a--b"):
            with self.assertRaises(LpError, msg=bad):
                D.app_name("/tmp", ns(app=bad))
        self.assertEqual(D.app_name("/tmp", ns(app="vqf")), "vqf")
        self.assertEqual(D.app_name("/tmp/My Project", ns(app=None)), "my-project")    # a folder name is still made into one

    def test_reserved_and_no_slots_before_upload(self):       # r5-deploy-cli-text-parser-nits (d), r2-guest-lp-deploy-stale-help
        with mock.patch.object(D, "list_apps", return_value={"apps": [], "used": 0, "max": 3}):
            with self.assertRaises(LpError) as e:
                run(D.new_app_notice, "admin", ns(), {})
        self.assertIn("reserved", str(e.exception))
        with mock.patch.object(D, "list_apps", return_value={"apps": [], "used": 0, "max": 0}):
            with self.assertRaises(LpError) as e:
                run(D.new_app_notice, "qax", ns(), {})
        self.assertIn("no app slots", str(e.exception))
        self.assertIn("no app slots", D._apps_text({"apps": [], "used": 0, "max": 0}))

    def test_slot_count_is_after_the_deploy(self):            # r2-deploy-cli-text-nits (4)
        with mock.patch.object(D, "list_apps", return_value={"apps": [{"app": "one"}], "used": 1, "max": 3}):
            rc, out, _ = run(D.new_app_notice, "two", ns(), {})
        self.assertIn("2 of 3 apps used after it", out)


class Env(unittest.TestCase):
    def test_reserved_and_empty_names_said_before_sending(self):  # r2-deploy-cli-text-nits (3), r4-deploy-cli-misleading-messages (1)
        for pair, want in (("PORT=1", "reserved"), ("=val", "missing before"), ("1BAD=x", "not an env name"), ("noequals", "KEY=VALUE")):
            a = ns(app="shop", ecmd="set", pairs=[pair], env_file=None, no_restart=False, branch=None, path=".")
            with mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "lpd", side_effect=AssertionError("sent")):
                with self.assertRaises(LpError) as e:
                    D.cmd_env(a)
            self.assertIn(want, str(e.exception))
            self.assertEqual(e.exception.code, 2)

    def test_unset_of_a_key_that_is_not_set(self):             # r3-deploy-env-credits-error-texts
        sent = []

        def lpd(method, path, body=None, **k):
            sent.append(method)
            return {"keys": ["A"]}
        a = ns(app="shop", ecmd="unset", pairs=["NOPE"], env_file=None, no_restart=False, branch=None, path=".")
        with mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "lpd", side_effect=lpd):
            with self.assertRaises(LpError) as e:
                D.cmd_env(a)
        self.assertIn("not set", str(e.exception))
        self.assertNotIn("POST", sent)

    def test_ls_of_a_preview_that_does_not_exist(self):        # r4-deploy-cli-misleading-messages (2)
        def lpd(method, path, *x, **k):
            return {"keys": ["A"], "branch": "nonexist"} if "/env" in path else {"deployments": [{"branch": "main"}]}
        a = ns(app="shop", ecmd="ls", pairs=[], branch="nonexist", path=".")
        with mock.patch.object(D, "_app_for", return_value="shop"), mock.patch.object(D, "lpd", side_effect=lpd):
            rc, out, _ = run(D.cmd_env, a)
        self.assertIn("no such preview", out)

    def test_logs_tail_must_be_positive(self):                  # r2-deploy-cli-text-nits (8)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser().parse_args(["deploy", "logs", "--tail", "-5"])


class Settings(unittest.TestCase):
    def test_always_on_says_what_it_costs(self):               # r2-deploy-always-on-no-cost-warning
        a = ns(app="vy7", size=None, always_on=True, path=".")
        with mock.patch.object(D, "_app_for", return_value="vy7"), \
                mock.patch.object(D, "lpd", return_value={"app": "vy7", "size": "medium", "credits_per_hour_awake": 2, "always_on": True}):
            rc, out, _ = run(D.cmd_settings, a)
        self.assertIn("48 credits a day", out)
        self.assertIn("limited", out)

    def test_no_flags_shows_the_settings(self):                # r4-deploy-cli-misleading-messages (3)
        a = ns(app="vy7", size=None, always_on=None, path=".")
        with mock.patch.object(D, "_app_for", return_value="vy7"), \
                mock.patch.object(D, "lpd", return_value={"size": "small", "credits_per_hour_awake": 1, "always_on": False}):
            rc, out, _ = run(D.cmd_settings, a)
        self.assertEqual(rc, 0)
        self.assertIn("vy7: size small (1 credit/hour while awake)", out)


class Deploys(unittest.TestCase):
    def test_a_joined_deploy_is_not_a_success(self):           # r4-deploy-concurrent-deploy-false-success
        d = tempfile.mkdtemp()
        try:
            a = ns(sealed_preview=None, path=d, root=None, backend_only=False, frontend_only=False, app="shop", branch="main", start=None,
                   env_file=None, size=None, always_on=None, cloudflare=False, hosted=False, no_spa=False)
            with mock.patch.object(D, "detect", return_value=(None, {"dir": d})), mock.patch.object(D, "_plan", return_value=({}, "plan")), \
                    mock.patch.object(D, "new_app_notice"), mock.patch.object(D, "first_run_notice"), mock.patch.object(D, "_monorepo", return_value=[]), \
                    mock.patch.object(D, "deploy_backend", return_value={"url": "https://u", "release": 2, "joined": True}):
                rc, out, _ = run(D.cmd_deploy, a)
            self.assertNotEqual(rc, 0)
            self.assertIn("NOT deployed", out)
        finally:
            shutil.rmtree(d)

    def test_a_guest_is_refused_before_any_upload(self):       # r1-guest-guest-refusals-raw (lp deploy half)
        d = tempfile.mkdtemp()
        try:
            a = ns(sealed_preview=None, path=d, root=None, backend_only=False, frontend_only=False, app="shop", branch="main", start=None,
                   env_file=None, size=None, always_on=None, cloudflare=False, hosted=False, no_spa=False)
            out = io.StringIO()
            with mock.patch.object(D, "detect", return_value=(None, {"dir": d})), mock.patch.object(D, "_plan", return_value=({}, "plan")), \
                    mock.patch.object(D, "first_run_notice"), mock.patch.object(D, "_monorepo", return_value=[]), \
                    mock.patch.object(D, "list_apps", return_value={"apps": [], "used": 0, "max": 0}), \
                    mock.patch.object(D, "deploy_backend", side_effect=AssertionError("uploaded")), \
                    mock.patch.dict(D.OUT, json=False), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(LpError) as e:
                    D.cmd_deploy(a)
            self.assertIn("no app slots", str(e.exception))
            self.assertNotIn("uploading", out.getvalue())
        finally:
            shutil.rmtree(d)

    def test_mcp_has_stop_and_start(self):                     # r5-deploy-mcp-no-stop-start
        names = {t["name"] for t in D.MCP_TOOLS}
        self.assertTrue({"deploy_stop", "deploy_start"} <= names)
        M = mock.Mock()
        M._json.return_value = {"ok": True}
        h = D.mcp_handlers(M)
        h["deploy_stop"]({"app": "shop", "branch": "qa"})
        self.assertEqual(M._json.call_args[0][0][:2], ["deploy", "stop"])
        desc = next(t["description"] for t in D.MCP_TOOLS if t["name"] == "deploy_delete")
        self.assertNotIn("also deletes the Pages project). Ask", desc)


class Parser(unittest.TestCase):
    def test_json_and_app_before_the_subcommand(self):         # r5-deploy-cli-text-parser-nits (c)
        a = parser().parse_args(["deploy", "--json", "--app", "shop", "env", "ls"])
        self.assertTrue(a.json)
        self.assertEqual(a.app, "shop")

    def test_unknown_option_shows_the_subcommands_usage(self):  # r5-deploy-cli-text-parser-nits (b), r5-gpu-wrong-subcommand-usage
        from lp import cli
        for argv, want in ((["deploy", "logs", "-f"], "deploy logs"), (["gpu", "prices", "--bogus"], "gpu prices")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                cli.build_parser(want={argv[0]}).parse_args(argv)
            self.assertIn(want, err.getvalue())
            self.assertNotIn("{%s}" % argv[0], err.getvalue())


class Server(unittest.TestCase):
    def test_401_one_clear_way_back(self):                     # r4-gpu-bad-token-deploy-message
        said = ("missing or unknown deploy token (run: logicpacks deploy login logicpacks). In a LogicPacks workspace: open a new terminal "
                "and run it again. A backend that was already uploaded is still being built.")
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(D, "http", return_value=(401, {"error": said})), \
                mock.patch.object(D, "lpd_token", return_value="t"), mock.patch.object(D, "signin_kind", return_value={"from": "vault LOGICPACKS_API_KEY"}):
            os.environ.pop("LP_MACHINE", None)
            for path, name in (("/v1/apps", "LogicPacks Deploy"), ("/v1/gpu/credits", "LogicPacks GPU")):
                with self.assertRaises(LpError) as e:
                    D.lpd("GET", path)
                t = str(e.exception)
                self.assertTrue(t.startswith(name + ":"), t)
                self.assertNotIn("still being built", t)
                self.assertNotIn("deploy login", t)
                self.assertIn("logicpacks login", t)

    def test_origin_offline_without_message(self):             # r5-gpu-origin-offline-raw-code, r5-deploy-cli-text-parser-nits (e)
        with mock.patch.object(D, "http", return_value=(503, {"error": "origin_offline", "retry_after": 60})), mock.patch.object(D, "lpd_token", return_value="t"):
            with self.assertRaises(LpError) as e:
                D.lpd("GET", "/v1/apps")
        self.assertNotIn("origin_offline", str(e.exception))
        self.assertIn("60 s", str(e.exception))
        import urllib.error
        from lp import lplogin, net
        err = urllib.error.HTTPError("https://x", 503, "down", {}, io.BytesIO(b'{"error": "origin_offline"}'))
        with mock.patch.object(net, "urlopen", side_effect=err):
            with self.assertRaises(LpError) as e:
                lplogin.start()
        self.assertNotIn("origin_offline", str(e.exception))
        self.assertIn("being updated", str(e.exception))

    def test_code_login_never_signs_up_a_taken_handle(self):   # r2-deploy-login-registry-409-device-request, r5-deploy-cli-text-parser-nits (a)
        from lp import client, keycmds, util
        reg = mock.Mock()
        reg.get.return_value = {"available": False}
        with mock.patch.object(util, "config", return_value={}), mock.patch.object(client, "Registry", return_value=reg), \
                mock.patch.object(keycmds, "login", side_effect=AssertionError("signed up again")):
            t = D._registry_login("lpqa98")
        self.assertIn("lp login --handle lpqa98", t)
        self.assertIn("registered already", t)


class Signin(unittest.TestCase):
    def test_whoami_sees_a_deploy_login(self):                 # r1-deploy-delete-raw-json-whoami-signin
        from lp import lplogin
        with mock.patch.object(lplogin, "in_machine", return_value=False), mock.patch.object(lplogin, "stored_key", return_value=None), \
                mock.patch.object(D, "signin_kind", return_value={"kind": "token", "from": "vault LPD_TOKEN"}), mock.patch.dict(os.environ, {}):
            os.environ.pop(lplogin.KEY, None)
            acc = lplogin.account(check=False)
        self.assertEqual(acc["source"], "deploy login")

    def test_moved_home_finds_its_master_key(self):            # r5-deploy-lp-home-move-signs-out
        from lp import util, vault
        with mock.patch.object(util, "config", return_value={"master_account": "master-0123456789ab"}):
            self.assertEqual(vault._account(), "master-0123456789ab")


if __name__ == "__main__":
    unittest.main()
