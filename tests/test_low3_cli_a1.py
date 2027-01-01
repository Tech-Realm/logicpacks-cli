"""Low CLI bugs, sweep round 3 batch A1 (e2e-swarm/bugs/r1-cli-*, r2-cli-*, r3-cli-ws-login-start-not-json,
r4-cli-signed-out-misleading-messages, r4-cli-access-keys-expired-shown-active, r5-cli-help-text-nits). No network: local stand-in
servers and mocks only."""
import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-low3-a1-"))
os.environ.setdefault("LP_NO_UPDATE_CHECK", "1")
from lp import cli  # noqa: E402
from lp.util import LpError  # noqa: E402


def _run(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    rc = None
    with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def _capture(fn, *a, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a, **kw)
    return rc, out.getvalue(), err.getvalue()


class Server:
    """A tiny HTTP stand-in: handler(method, path, body, headers) -> (code, obj or bytes, content type)."""

    def __init__(self, handler):
        outer = self
        self.seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                outer.seen.append((self.command, self.path, raw, dict(self.headers)))
                code, obj, ctype = handler(self.command, self.path, raw, self.headers)
                b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            do_GET = do_POST = _do

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


class Home(unittest.TestCase):
    """Each test gets its own LP_HOME (file vault) and HOME, and no sign-in from the environment."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-low3-")
        env = {"LP_HOME": os.path.join(self.tmp, "lp"), "HOME": self.tmp, "LP_MASTER_BACKEND": "file", "LP_NO_UPDATE_CHECK": "1",
               "LP_NO_NOTICES": "1", "LP_REGISTRY": "http://127.0.0.1:9"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in ("LOGICPACKS_API_KEY", "LPD_TOKEN", "LOGICPACKS_DEPLOY_TOKEN", "LP_MACHINE", "LP_HANDLE", "LP_MODEL", "LP_AGENT_MODEL",
                  "TERM", "NO_COLOR", "LOGICPACKS_BASE_URL"):
            os.environ.pop(k, None)
        from lp import util
        util.uncache("")

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------- r1-cli-small-workspace-specs-mismatch
class WorkspaceSizeHelp(unittest.TestCase):
    def test_small_size_help_matches_the_server(self):
        from lp.machine import hosted
        p = argparse.ArgumentParser()
        hosted.add_up_args(p)
        h = p.format_help()
        self.assertIn("1 vCPU/1 GB", " ".join(h.split()))
        self.assertNotIn("0.5 vCPU", h)
        self.assertNotIn("512 MB", h)


# ---------------------------------------------------------------- r1-cli-subscription-coming-soon-messages
class NoTokensWording(Home):
    def test_no_coming_soon_and_points_to_the_plan(self):
        from lp import agent
        for status, err in ((403, {"code": "not_enabled"}), (429, {"code": "key_day_limit", "limit": "daily", "subscription": "coming_soon"}),
                            (402, {"code": "out_of_credits", "subscription": {"status": "coming_soon"}})):
            t = agent.allowance_text(status, err)
            self.assertNotIn("coming soon", t.lower())
            self.assertIn("pay-as-you-go", t)
            self.assertNotIn("$", t)

    def test_signed_out_agent_only_says_to_sign_in(self):
        from lp import agent, credits, lplogin
        with mock.patch.object(credits, "machine_token", return_value=None), mock.patch.object(lplogin, "stored_key", return_value=None):
            with self.assertRaises(agent.Allowance) as e:
                agent.Gateway().resolve()
        self.assertIn("Not signed in", str(e.exception))
        self.assertNotIn("No AI tokens", str(e.exception))
        self.assertNotIn("coming soon", str(e.exception))


# ---------------------------------------------------------------- r1-cli-doctor-hangs-on-keychain
class DoctorKeychain(Home):
    def test_keychain_calls_time_out_with_a_clear_error(self):
        from lp import vault
        seen = {}

        def slow(argv, **kw):
            seen["timeout"] = kw.get("timeout")
            raise subprocess.TimeoutExpired(argv, kw.get("timeout") or 0)
        with mock.patch.object(vault.subprocess, "run", side_effect=slow):
            with self.assertRaises(LpError) as e:
                vault.KeychainStore().put(b"k" * 32)
        self.assertTrue(seen["timeout"] and seen["timeout"] <= 60)
        self.assertIn("keychain", str(e.exception))

    def test_doctor_only_reads_the_vault(self):
        from lp import doctor, vault

        class Store:
            name = "keychain"

            def get(self):
                return None

            def put(self, key):
                raise AssertionError("doctor stored a master key")
        with mock.patch.object(vault, "master_store", return_value=Store()), mock.patch.object(doctor, "path_checks", return_value=[]), \
                mock.patch.object(doctor, "signin_check", return_value=(True, "not signed in"), create=True):
            rc, out, _ = _capture(doctor.cmd_doctor, argparse.Namespace(json=True))
        d = json.loads(out)
        v = [c for c in d["checks"] if c["check"] == "vault"][0]
        self.assertTrue(v["ok"], v)
        self.assertIn("no keys yet", v["detail"])


# ---------------------------------------------------------------- r1-cli-small-output-text-problems
class SmallOutput(Home):
    def test_l40s_vram_is_48g(self):
        from lp import gpu
        self.assertEqual(gpu.vram_label(45), 48)
        self.assertEqual(gpu.vram_label(24), 24)
        self.assertEqual(gpu.vram_label(79.6), 80)

    def test_whoami_names_the_account_when_deploy_is_off_for_the_key(self):
        from lp import agent, deploy, lplogin
        e = LpError("LogicPacks Deploy: LogicPacks Deploy is switched off for this key")
        e.http = 403
        os.environ["LOGICPACKS_API_KEY"] = "lpk_" + "q" * 30
        with mock.patch.object(deploy, "me", side_effect=e), mock.patch.object(agent.Gateway, "check", return_value={"account": "lpqa98"}):
            acc = lplogin.account()
        self.assertEqual(acc["handle"], "lpqa98")
        self.assertFalse(acc.get("invalid"))

    def test_options_have_help(self):
        for cmd, opts in (("login", ("--registry", "--json")), ("self-update", ("--check", "--force")), ("doctor", ("--json",))):
            p = cli.build_parser(want={cmd})
            sub = p._subparsers._group_actions[0].choices[cmd]
            for act in sub._actions:
                if set(act.option_strings) & set(opts):
                    self.assertTrue(act.help, "%s %s has no help" % (cmd, act.option_strings))


# ---------------------------------------------------------------- r2-cli-agent-json-no-json-on-error + r2-cli-output-nits (--list --json)
class AgentJson(Home):
    def test_a_refusal_is_one_json_line(self):
        from lp import agent
        with mock.patch.object(agent, "cmd_agent", side_effect=LpError("gateway: Default and Smarter come with the plan. (403)")):
            rc, out, err = _run(["agent", "--json", "-p", "hi"])
        self.assertNotEqual(rc, 0)
        d = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(d["ok"], False)
        self.assertIn("403", d["error"])

    def test_list_json(self):
        from lp import agent, util
        work = os.path.join(self.tmp, "w")
        os.makedirs(work)
        util.save_json(os.path.join(agent.sessions_dir(), "abc123.json"),
                       {"id": "abc123", "cwd": work, "updated": time.time(), "messages": [{"role": "user", "content": "remember 7"}]})
        rc, out, _ = _run(["agent", "--list", "--all", "--json"])
        self.assertEqual(rc, 0)
        rows = json.loads(out)
        self.assertEqual([r["id"] for r in rows], ["abc123"])
        self.assertEqual(rows[0]["title"], "remember 7")


# ---------------------------------------------------------------- r2-cli-stats-board-leaderboard-404
class StatsBoard(unittest.TestCase):
    def test_no_leaderboard_link(self):
        from lp import stats
        self.assertNotIn("/leaderboard", stats.SITE)
        p = cli.build_parser(want={"stats"})
        h = p._subparsers._group_actions[0].choices["stats"].description or ""
        self.assertNotIn("logicpacks.io/leaderboard", cli.build_parser().format_help())
        self.assertNotIn("logicpacks.io/leaderboard", h)


# ---------------------------------------------------------------- r2-cli-lab-setup-accepts-any-lesson
class LabSetup(Home):
    def test_missing_lesson_is_an_error_and_makes_no_folder(self):
        from lp import lab
        srv = Server(lambda m, p, b, h: (404, b"not found", "text/plain"))
        try:
            os.environ["LP_LAB_BASE"] = srv.url + "/labs"
            rc, out, err = _capture(lab.cmd, argparse.Namespace(lcmd="setup", lesson="zzz-no-such-lesson-123", json=False, force=False))
        finally:
            srv.close()
        self.assertEqual(rc, 1)
        self.assertNotIn("ok:", out)
        self.assertIn("no lesson", err)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "labs", "zzz-no-such-lesson-123")))

    def test_lesson_with_only_a_check_sets_up(self):
        from lp import lab
        srv = Server(lambda m, p, b, h: (200, b"exit 0\n", "text/plain") if p.endswith("/check.sh") else (404, b"no", "text/plain"))
        try:
            os.environ["LP_LAB_BASE"] = srv.url + "/labs"
            rc, out, _ = _capture(lab.cmd, argparse.Namespace(lcmd="setup", lesson="intro", json=False, force=False))
        finally:
            srv.close()
        self.assertEqual(rc, 0)
        self.assertIn("no setup", out)


# ---------------------------------------------------------------- r2-cli-stale-cli-copy
class StaleCopy(Home):
    def test_no_redundancy_claim_and_workspace_naming(self):
        from lp import agent, deploy, gpu, lplogin
        from lp.machine import hosted
        for t in (hosted.NOTICE, deploy.NOTICE, json.dumps(hosted.MCP_TOOLS)):
            self.assertNotIn("redundancy", t)
            self.assertNotIn("production-grade", t)
        for doc in (agent.__doc__, deploy.__doc__, lplogin.__doc__):
            self.assertNotIn("LogicPacks machine", doc)
        self.assertNotIn("gpu login", gpu._one_way("LogicPacks Deploy: unknown token (logicpacks gpu login)"))

    def test_workspace_ls_signed_out_says_sign_in(self):
        from lp.machine import cli as mcli
        rc, out, err = _capture(mcli.cmd_ls, argparse.Namespace(json=False, all=False))
        self.assertIn("lp login", out + err)
        self.assertNotIn("no machines (lp machine up", out)


# ---------------------------------------------------------------- r2-cli-agent-write-line-count-off-by-one
class WriteLines(unittest.TestCase):
    def test_preview_counts_like_wc(self):
        from lp import agent
        self.assertIn("(3 lines)", agent.tool_preview("write_file", {"path": "three.txt", "content": "a\nb\nc\n"}, "."))
        self.assertIn("(1 lines)", agent.tool_preview("write_file", {"path": "h.txt", "content": "hi from qa\n"}, "."))
        self.assertIn("(2 lines)", agent.tool_preview("write_file", {"path": "x", "content": "a\nb"}, "."))


# ---------------------------------------------------------------- r2-cli-invalid-choice-prints-list-twice
class UnknownCommand(unittest.TestCase):
    def test_short_error_with_a_hint(self):
        rc, out, err = _run(["stats board"])
        self.assertEqual(rc, 2)
        self.assertLess(len(err), 300, err)
        self.assertIn("did you mean", err)
        self.assertIn("stats board", err)
        rc, _, err = _run(["deplyo"])
        self.assertEqual(rc, 2)
        self.assertIn("deploy", err)
        self.assertLess(len(err), 300, err)


# ---------------------------------------------------------------- r2-cli-device-approve-rejects-login-code
class DeviceApprove(Home):
    def test_login_code_points_to_the_browser(self):
        from lp import client, keycmds
        with mock.patch.object(client, "no_account_key_here"), mock.patch.object(
                client.Registry, "post", side_effect=LpError("registry POST /v1/device/approve: 404 no pending device code QDSB-MXXG for x (codes last 15 min)")):
            with self.assertRaises(LpError) as e:
                keycmds.device_approve(argparse.Namespace(code="QDSB-MXXG"))
        self.assertIn("lp login", str(e.exception))
        self.assertIn("access/device", str(e.exception))
        self.assertNotIn("15 min", str(e.exception))

    def test_help_tells_the_two_codes_apart(self):
        h = " ".join(cli.build_parser().format_help().split())
        self.assertIn("pack-registry signing key", h)


# ---------------------------------------------------------------- lp login: r2-cli-login-finish-silent-single-pending,
# r2-cli-login-edge-cases-json-handle-registry, r3-cli-ws-login-start-not-json, r4-cli-signed-out (--registry --start)
SECRET = "lpk_" + "a" * 16 + "_" + "S" * 43


class Login(Home):
    def setUp(self):
        super().setUp()
        self.n = 0
        self.approve = None

        def h(m, p, raw, hdr):
            if p == "/v1/web/access/device/start":
                self.n += 1
                c = "CODE-%04d" % self.n
                return 200, {"device_code": "dc%d" % self.n, "user_code": c, "interval": 0, "expires_in": 30,
                             "verify_url": "https://logicpacks.io/access/device/?code=" + c}, "application/json"
            if p == "/v1/web/access/device/poll":
                dc = json.loads(raw)["device_code"]
                if dc == self.approve:
                    return 200, {"status": "approved", "handle": "ayesha", "secret": SECRET,
                                 "key": {"id": "k" * 16, "name": "lp login: box", "services": ["compute"]}}, "application/json"
                return 200, {"status": "pending"}, "application/json"
            return 404, {"error": "no"}, "application/json"
        self.srv = Server(h)
        from lp import lplogin
        self.L = lplogin
        self.api = mock.patch.object(lplogin, "API", self.srv.url)
        self.api.start()

    def tearDown(self):
        self.api.stop()
        self.srv.close()
        super().tearDown()

    def ns(self, **kw):
        d = dict(handle=None, registry=None, no_browser=True, start=False, finish=False, json=False, force=False)
        d.update(kw)
        return argparse.Namespace(**d)

    def test_second_start_keeps_the_first_code_and_finish_says_what_it_waits_for(self):
        _capture(self.L.login, self.ns(start=True))
        _capture(self.L.login, self.ns(start=True))
        self.assertEqual([p["user_code"] for p in self.L.pending()], ["CODE-0001", "CODE-0002"])
        self.approve = "dc1"                   # the first link shown is the one the person opened
        with mock.patch.object(self.L.time, "sleep"):
            rc, out, err = _capture(self.L.login, self.ns(finish=True))
        self.assertEqual(rc, 0)
        self.assertIn("Waiting for approval", err)
        self.assertIn("CODE-0001", err)
        self.assertIn("Signed in as @ayesha", out)
        self.assertEqual(self.L.pending(), [])

    def test_finish_json_error_is_json(self):
        rc, out, _ = _capture(self.L.login, self.ns(finish=True, json=True))
        self.assertNotEqual(rc, 0)
        self.assertEqual(json.loads(out)["ok"], False)

    def test_registry_with_start_still_prints_the_link(self):
        rc, out, _ = _capture(self.L.login, self.ns(start=True, registry="http://127.0.0.1:1"))
        self.assertEqual(rc, 0)
        self.assertIn("verify_url", json.loads(out))

    def test_start_in_a_workspace_is_json(self):
        os.environ.update(LP_MACHINE="glad-tiger", LPD_TOKEN="lpd_x", LP_HANDLE="lpqa")
        rc, out, _ = _capture(self.L.login, self.ns(start=True))
        d = json.loads(out)
        self.assertEqual((d["ok"], d["handle"]), (True, "lpqa"))

    def test_bad_handle_hint_is_a_valid_handle(self):
        from lp import keycmds
        self.assertEqual(keycmds.handle_like("UPPER--bad!!"), "upper_bad")
        self.assertEqual(keycmds.handle_like("Bad Handle!"), "bad_handle")
        self.assertTrue(keycmds.HANDLE_RE.match(keycmds.handle_like("9Lives")))
        with mock.patch("lp.client.no_account_key_here"):
            with self.assertRaises(LpError) as e:
                keycmds.login(self.ns(handle="UPPER--bad!!"))
        self.assertIn("--handle upper_bad", str(e.exception))
        self.assertNotIn("upper--bad!!", str(e.exception).split("Try:")[-1])


# ---------------------------------------------------------------- r2-cli-whoami-garbage-key-deploy-token-error
class WhoamiBadKey(Home):
    def test_garbage_key_says_not_valid_and_fails(self):
        from lp import agent, deploy, identity
        e = LpError("LogicPacks Deploy: missing or unknown deploy token (run: logicpacks deploy login logicpacks). In a LogicPacks "
                    "workspace: open a new terminal and run it again. A backend that was already uploaded is still there.")
        e.http = 401
        os.environ["LOGICPACKS_API_KEY"] = "garbage"
        with mock.patch.object(deploy, "me", side_effect=e), \
                mock.patch.object(agent.Gateway, "check", side_effect=LpError("the gateway did not accept the key (401): bad")):
            rc, out, _ = _capture(identity.cmd_whoami, argparse.Namespace(json=False, offline=False))
        self.assertEqual(rc, 1)
        self.assertIn("not valid", out)
        self.assertNotIn("deploy token", out)

    def test_long_reason_is_cut_at_a_sentence(self):
        from lp import lplogin
        t = lplogin._first_sentences("First sentence here is fine. " * 3 + "x" * 300)
        self.assertTrue(t.endswith(".") or t.endswith("..."), t)
        self.assertLessEqual(len(t), 204)


# ---------------------------------------------------------------- r2-cli-agent-escapes-with-term-dumb
class TermDumb(Home):
    def test_no_escapes_for_a_dumb_terminal(self):
        from lp import agent, mdterm

        class TTY(io.StringIO):
            def isatty(self):
                return True
        os.environ["TERM"] = "dumb"
        out = TTY()
        s = mdterm.Stream(out)
        s.feed("| Name | Age |\n|---|---|\n| a | 1 |\n")
        s.finish()
        self.assertNotIn("\033", out.getvalue())
        self.assertIn("| Name | Age |", out.getvalue())
        with mock.patch.object(sys, "stdout", TTY()):
            self.assertEqual(agent.dim("x"), "x")


# ---------------------------------------------------------------- r2-cli-deploy-whoami-raw-json-default
class DeployWhoami(Home):
    def test_human_lines_without_json(self):
        from lp import deploy
        d = {"handle": "qa", "tier": "free", "credits": 30, "app_domain": "apps.example", "left": {"hours": 3}, "token_scope": "account"}
        deploy.OUT["json"] = False
        with mock.patch.object(deploy, "me", return_value=d), mock.patch.object(deploy, "secret", return_value=None):
            rc, out, _ = _capture(deploy.cmd_whoami, argparse.Namespace(json=False))
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("@qa (free)"), out)
        with self.assertRaises(ValueError):
            json.loads(out)


# ---------------------------------------------------------------- r2-cli-concurrent-continue-loses-turn
class ConcurrentSessions(Home):
    def test_a_second_writer_forks_instead_of_losing_a_turn(self):
        from lp import agent, util
        work = os.path.join(self.tmp, "w")
        os.makedirs(work)
        f = os.path.join(agent.sessions_dir(), "s1.json")
        util.save_json(f, {"id": "s1", "cwd": work, "updated": 1000.0, "messages": [{"role": "user", "content": "remember 7"}]})
        a = agent.list_sessions(work)[0]            # two `lp agent -c` read the same session
        b = agent.list_sessions(work)[0]
        a["messages"].append({"role": "user", "content": "remember red"})
        b["messages"].append({"role": "user", "content": "remember cat"})
        agent.save_session(a)
        with contextlib.redirect_stderr(io.StringIO()):
            agent.save_session(b)
        self.assertNotEqual(b["id"], "s1")
        texts = [m["content"] for s in agent.list_sessions(None) for m in s["messages"]]
        self.assertIn("remember red", texts)
        self.assertIn("remember cat", texts)


# ---------------------------------------------------------------- r2-cli-lp-model-env-fallback-inconsistent
class ModelEnvStrict(Home):
    def test_lp_model_is_named_for_the_run(self):
        from lp import agent
        os.environ["LP_MODEL"] = "bogus"
        self.assertTrue(agent.named_for_run())
        os.environ.pop("LP_MODEL")
        self.assertFalse(agent.named_for_run())


# ---------------------------------------------------------------- r2-cli-doctor-passes-with-bad-key
class DoctorBadKey(Home):
    def test_bad_key_fails_the_doctor(self):
        from lp import doctor
        srv = Server(lambda m, p, b, h: (401, {"error": {"message": "invalid or revoked LogicPacks token", "code": "invalid_token"}},
                                         "application/json"))
        try:
            os.environ.update(LOGICPACKS_API_KEY="lpk_bad", LOGICPACKS_BASE_URL=srv.url + "/v1")
            ok, detail = doctor.signin_check()
            with mock.patch.object(doctor, "path_checks", return_value=[]):
                rc, out, _ = _capture(doctor.cmd_doctor, argparse.Namespace(json=False))
        finally:
            srv.close()
        self.assertFalse(ok)
        self.assertIn("not valid", detail)
        self.assertEqual(rc, 1)
        self.assertIn("sign-in", out)

    def test_signed_out_is_fine(self):
        from lp import agent, credits, doctor, lplogin
        with mock.patch.object(credits, "machine_token", return_value=None), mock.patch.object(lplogin, "stored_key", return_value=None):
            ok, detail = doctor.signin_check()
        self.assertTrue(ok)
        self.assertIn("not signed in", detail)


# ---------------------------------------------------------------- r4-cli-signed-out-misleading-messages + r4-cli-access-keys-expired-shown-active
class AccessKeys(Home):
    def test_signed_out_points_to_lp_login(self):
        from lp import accesskeys
        with self.assertRaises(LpError) as e:
            accesskeys.call("list")
        self.assertIn("lp login", str(e.exception))
        self.assertNotIn("--handle", str(e.exception))

    def test_login_key_is_sent_as_bearer_and_rows_show_state(self):
        from lp import accesskeys
        now = time.time()
        keys = [{"id": "8x2xdmxw98aebhps", "name": "glad-tiger, turns in chat", "services": ["models"],
                 "limits": {"total_usd": 2.0, "expires": now - 3600}, "used": {"day_usd": 0, "total_usd": 0.5}, "revoked": False},
                {"id": "k2", "name": "qa-vfy \u202eevil", "services": ["models"], "limits": {"day_usd": 0.01}, "used": {}, "revoked": False}]
        srv = Server(lambda m, p, b, h: (200, {"keys": keys}, "application/json"))
        try:
            os.environ.update(LP_REGISTRY=srv.url, LOGICPACKS_API_KEY="lpk_" + "k" * 30)
            rc, out, _ = _capture(accesskeys.cmd, argparse.Namespace(action="ls", json=False))
        finally:
            srv.close()
        self.assertEqual(rc, 0)
        self.assertEqual(srv.seen[-1][3].get("Authorization"), "Bearer lpk_" + "k" * 30)
        row = [l for l in out.splitlines() if l.startswith("8x2x")][0]
        self.assertIn("expired", row)
        self.assertIn("glad-tiger, turns in chat", row)
        self.assertNotIn("\u202e", out)
        self.assertIn("TOTAL", out)


# ---------------------------------------------------------------- r5-cli-help-text-nits
class HelpNits(Home):
    def test_docs_alone_shows_its_own_help(self):
        rc, out, _ = _run(["docs"])
        self.assertEqual(rc, 2)
        self.assertIn("build", out)
        self.assertNotIn("superskill", out)

    def test_description_and_ledger_help(self):
        self.assertNotIn("LogicPacks Spaces:", cli.build_parser().format_help())
        p = cli.build_parser(want={"ledger"})
        self.assertNotIn("cherry-alias", p._subparsers._group_actions[0].choices["ledger"].format_help())

    def test_whitespace_key(self):
        from lp import agent
        os.environ["LOGICPACKS_API_KEY"] = "   "
        with self.assertRaises(LpError) as e:
            agent.Gateway().resolve()
        self.assertIn("only spaces", str(e.exception))
        self.assertNotIn("Authorization", str(e.exception))

    def test_ask_file_cut_is_said(self):
        from lp import aiapi
        f = os.path.join(self.tmp, "big.txt")
        with open(f, "w") as fh:
            fh.write("x" * 70000)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            aiapi.file_part(f)
        self.assertIn("first 60000", err.getvalue())

    def test_empty_runs_and_channels_say_so(self):
        rc, out, _ = _run(["runs"])
        self.assertEqual(rc, 0)
        self.assertIn("no workflow runs", out)
        rc, out, _ = _run(["channel", "ls"])
        self.assertEqual(rc, 0)
        self.assertIn("no channels", out)


if __name__ == "__main__":
    unittest.main()
