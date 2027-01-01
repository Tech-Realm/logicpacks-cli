"""Low sweep round 3 (lp-B): keys, access keys, own keys, billing, plan, sign-in texts, Studio labels. Fakes only; no network."""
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
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-low3-keys-"))
from lp import util  # noqa: E402
from lp.util import LpError  # noqa: E402


def capture(fn, *a, **k):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a, **k)
    return rc, out.getvalue(), err.getvalue()


class LocalKeys(unittest.TestCase):
    def test_known_hosts_for_web_providers(self):            # r2-keys-provider-no-hosts
        from lp import keycmds
        for p in ("mistral", "together", "xai"):
            self.assertTrue(keycmds.PROVIDER_HOSTS.get(p), p)

    def test_short_values_show_nothing(self):                # r2-keys-short-secret-mask
        from lp import scan
        for v in ("12345678", "123456789", "1234567890ab", "sk-12345"):
            self.assertEqual(scan.mask(v), "…***", v)
        self.assertEqual(scan.mask("sk-abcdefghijklmnop243"), "sk-…243")

    def test_empty_states_say_so(self):                       # r2-keys-keys-empty-output
        from lp import keyhost, keyhostcmds
        with mock.patch.object(keyhost, "my_hosts", return_value={}):
            rc, out, _ = capture(keyhostcmds.cmd_managed, argparse.Namespace(mcmd="log"))
        self.assertIn("no managed keys", out)
        p = keyhostcmds.build()
        h = p._subparsers._group_actions[0].choices["managed"].format_help()
        self.assertIn("call log", h)

    def test_value_on_argv_refused_without_echo_and_stdin_flag(self):  # r5-keys-keys-help-stdin-echo
        from lp import cli, keycmds
        a = cli.build_parser(want={"key"}).parse_args(["key", "add", "QA_ARGV", "--stdin"])
        self.assertTrue(a.stdin)
        a = cli.build_parser(want={"key"}).parse_args(["key", "add", "QA_ARGV", "supersecretvalue"])
        with self.assertRaises(LpError) as e:
            keycmds.key_add(a)
        self.assertNotIn("supersecretvalue", str(e.exception))

    def test_keys_help_names_own(self):                       # r3-keys-keys-help-own-exit-codes
        from lp import cli
        p = cli.build_parser(want={"keys"})
        self.assertIn("own", p._subparsers._group_actions[0].choices["keys"].format_usage())


class AccessKeys(unittest.TestCase):
    def test_registry_prefix_dropped(self):                    # r3-keys-keys-help-own-exit-codes, r5-keys-keys-help-stdin-echo
        from lp import accesskeys
        with mock.patch.object(accesskeys, "cmd", side_effect=LpError("registry POST /v1/web/access/keys/create: 403 A LogicPacks key can't do this.")):
            with self.assertRaises(LpError) as e:
                accesskeys._cmd(argparse.Namespace(action="create"))
        self.assertEqual(str(e.exception), "A LogicPacks key can't do this.")
        p = argparse.ArgumentParser()
        accesskeys.add_parsers(p.add_subparsers(dest="cmd"))
        self.assertIs(p.parse_args(["access-keys", "ls"]).fn, accesskeys._cmd)


class OwnKeys(unittest.TestCase):
    def test_ls_refusal_is_not_exit_0(self):                   # r3-keys-keys-help-own-exit-codes
        from lp import ownkeys
        with mock.patch.object(ownkeys, "ls", return_value={"server_error": "A LogicPacks key can't do this."}), \
                mock.patch.object(ownkeys, "_text", return_value="x"):
            rc, _, _ = capture(ownkeys.main, ["ls"])
            self.assertEqual(rc, 2)
            rc, _, _ = capture(ownkeys.main, ["ls", "--json"])
            self.assertEqual(rc, 2)

    def test_rm_drops_a_default_model_on_that_key(self):       # r3-keys-own-rm-stale-default-model
        from lp import ownkeys, ownproviders as op, settings
        d = tempfile.mkdtemp()
        f = os.path.join(d, "model.json")
        util.save_json(f, {"model": "own:qamock/qa-mock-1"})
        try:
            with mock.patch.object(settings, "_computer_file", return_value=f):
                self.assertEqual(ownkeys._drop_default("qamock"), "own:qamock/qa-mock-1")
            self.assertFalse(os.path.exists(f))
        finally:
            shutil.rmtree(d)
        with mock.patch.object(op, "endpoints", return_value={}):
            with self.assertRaises(LpError) as e:
                op._where("qamock")
        self.assertIn("add custom --name qamock", str(e.exception))

    def test_endpoint_test_tries_a_chat(self):                 # r4-keys-key-tests-dont-test
        from lp import ownkeys, ownproviders as op
        with mock.patch.object(op, "_where", return_value=("http://127.0.0.1:9/v1", "bearer", "V")), mock.patch.object(op, "_key", return_value="k"), \
                mock.patch.object(op, "list_remote", return_value=["good-model"]), mock.patch.object(op, "remember_models"), \
                mock.patch.object(op, "_req", side_effect=LpError("127.0.0.1 answered 400: Bad request")):
            t = ownkeys.test_local("r4kecho")
        self.assertFalse(t["ok"])
        self.assertIn("chat", t["error"])

    def test_cli_checks_like_the_web(self):                    # r5-keys-cli-web-own-key-check-parity
        from lp import ownkeys, ownproviders as op
        with self.assertRaises(LpError) as e:
            ownkeys.add("anthropic", "sk-ant-" + "x" * 40, workspaces=True)
        self.assertIn("pays in workspaces", str(e.exception))
        with mock.patch.object(op, "list_remote", side_effect=LpError("api.openai.com answered 401: Incorrect API key provided")), \
                mock.patch.object(ownkeys, "_vault_put", side_effect=AssertionError("stored")):
            with self.assertRaises(LpError) as e:
                ownkeys.add("openai", "sk-" + "y" * 40, local=True)
        self.assertIn("refused this key", str(e.exception))

    def test_agent_on_an_own_key_says_so(self):                # r4-keys-agent-local-own-key-grant-text
        from lp import cli
        rc, out, err = capture(cli.main, ["agent", "-m", "own:r4kloc/good-model", "-p", "hi"])
        self.assertNotEqual(rc, 0)
        self.assertIn("own keys", err)
        self.assertNotIn("grant", err.lower())


class Billing(unittest.TestCase):
    def test_topup_range_and_first_line_errors(self):          # r3-billing-cli-signin-messages
        from lp import billing
        a = argparse.Namespace(action="topup", amount=3.0, print_only=True, json=False, to=None, days=30, by="day")
        with self.assertRaises(LpError) as e:
            billing.cmd_billing(a)
        self.assertIn("$5-$500", str(e.exception))
        with mock.patch.object(billing, "_ai_part", side_effect=LpError("Sign in first: lp login\nNo AI tokens yet.\nSubscription: coming soon")), \
                mock.patch.object(billing, "_launcher_part", side_effect=LpError("Sign in first: lp login")):
            with self.assertRaises(LpError) as e:
                billing.summary()
        self.assertNotIn("\n", str(e.exception))

    def test_plan_with_nothing_readable_is_not_exit_0(self):   # r4-billing-cli-exit0-topup-min
        from lp import plan
        with mock.patch.object(plan, "status", return_value={"errors": {"billing": "no", "apps": "no"}}):
            rc, _, _ = capture(plan.cmd, argparse.Namespace(plan_cmd=None, json=False))
        self.assertNotEqual(rc, 0)

    def test_plan_balance_refusal_said_for_a_person(self):     # r5-keys-plan-raw-error
        from lp import plan
        with mock.patch.object(plan, "_web", side_effect=LpError("action: status, code or seen")), \
                mock.patch.object(plan, "_apps", side_effect=LpError("x")), mock.patch("lp.deploy.lpd", side_effect=LpError("x")):
            s = plan.status()
        self.assertNotIn("action:", s["errors"]["balance"])
        self.assertIn("Billing", s["errors"]["balance"])


class Signin(unittest.TestCase):
    def whoami(self, acc, cfg=None, env=None):
        from lp import client, identity, lplogin
        with mock.patch.object(lplogin, "account", return_value=acc), mock.patch.object(client, "have_identity", return_value=False), \
                mock.patch.object(util, "config", return_value=cfg or {}), mock.patch.dict(os.environ, env or {}):
            if not env:
                os.environ.pop("LP_SANDBOXED", None)
            return capture(identity.cmd_whoami, argparse.Namespace(json=False, offline=False))

    def test_sandboxed_terminal_hints(self):                   # r3-share-lp-sandboxed-signin-hints
        rc, out, _ = self.whoami({"source": None}, env={"LP_SANDBOXED": "1"})
        self.assertNotIn("lp join", out)
        self.assertIn("sandboxed", out)

    def test_handle_only_sign_in_is_named(self):               # r3-keys-cli-signin-credits-messages, r5-signin-small-wrong-text (e)
        rc, out, _ = self.whoami({"source": None}, cfg={"handle": "lpqa_v1"})
        self.assertIn("packs are signed as @lpqa_v1", out)
        from lp import credits
        self.assertIn("deploy credits", credits.NOT_ENABLED)


class SpaceWeb(unittest.TestCase):
    def test_not_open_yet_is_said_not_a_space_link(self):    # r5-signin-small-wrong-text (c)
        from lp import identity
        reg = mock.Mock()
        reg.post.return_value = {"handle": "lpqa_r5", "url": "https://logicpacks.io/m#s=x",
                                 "note": "Spaces on the web are not open for @lpqa_r5 yet"}
        with mock.patch.object(identity, "_reg", return_value=reg):
            rc, out, _ = capture(identity.cmd_space_web, argparse.Namespace(json=False))
        self.assertNotIn("Your space:", out)
        self.assertIn("not open for @lpqa_r5 yet", out)
        reg.post.return_value = {"handle": "lpqa_r5", "url": "https://logicpacks.io/m#s=x"}
        with mock.patch.object(identity, "_reg", return_value=reg):
            rc, out, _ = capture(identity.cmd_space_web, argparse.Namespace(json=False))
        self.assertIn("Your space: ", out)


class Guest(unittest.TestCase):
    def test_agent_tells_a_guest_to_sign_in_first(self):      # r5-guest-claude-codex-raw-errors (lp agent half)
        from lp import agent, deploy
        with mock.patch.dict(os.environ, {"LP_MACHINE": "m1"}), mock.patch.object(deploy, "me", return_value={"tier": "guest"}):
            t = agent.allowance_text(403, {"code": "not_enabled"})
        self.assertIn("Sign in first", t)
        self.assertIn("Then apply for an AI grant", t)
        with mock.patch.dict(os.environ, {"LP_MACHINE": "m1"}), mock.patch.object(deploy, "me", return_value={"tier": "free"}):
            self.assertNotIn("guest workspace", agent.allowance_text(403, {"code": "not_enabled"}))
        os.environ.pop("LP_MACHINE", None)
        with mock.patch.object(deploy, "me", side_effect=AssertionError("asked outside a workspace")):
            self.assertNotIn("guest workspace", agent.allowance_text(403, {"code": "not_enabled"}))


class LogoutRevokesItself(unittest.TestCase):                # r3-signin-logout-key-stays-valid (lp half)
    def go(self, answer):
        import urllib.error
        from lp import lplogin, net

        class V:
            deleted = []

            def get(self, k):
                return "lpk_test"

            def delete(self, k):
                V.deleted.append(k)

        class R:
            status = 200

            def read(self):
                return b'{"ok": true, "revoked": "k1"}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        sent = []

        def urlopen(req, timeout=None):
            sent.append(req)
            if answer == 200:
                return R()
            if answer == "offline":
                raise urllib.error.URLError("no network")
            body = {401: b'{"kind": "relogin"}', 404: b'{"error": "not found"}', 403: b'{"kind": "launcher_only"}'}[answer]
            raise urllib.error.HTTPError(req.full_url, answer, "x", {}, io.BytesIO(body))
        with mock.patch.object(lplogin, "_vault", return_value=V()), mock.patch.object(util, "config", return_value={}), \
                mock.patch.object(util, "save_config"), mock.patch.object(net, "urlopen", side_effect=urlopen), \
                mock.patch.object(lplogin, "_switch_off", return_value=False):
            rc, out, _ = capture(lplogin.logout, argparse.Namespace())
        return rc, out, sent, V.deleted

    def test_200_switches_it_off(self):
        rc, out, sent, deleted = self.go(200)
        self.assertEqual((rc, deleted), (0, ["LOGICPACKS_API_KEY"]))
        self.assertTrue(sent[0].full_url.endswith("/v1/web/access/keys/revoke-self"))
        self.assertEqual(sent[0].get_header("Authorization"), "Bearer lpk_test")
        self.assertIn("switched off", out)

    def test_401_is_already_dead(self):
        rc, out, _, deleted = self.go(401)
        self.assertEqual((rc, deleted), (0, ["LOGICPACKS_API_KEY"]))
        self.assertIn("already switched off", out)

    def test_404_and_offline_never_block(self):
        for answer in (404, "offline", 403):
            rc, out, _, deleted = self.go(answer)
            self.assertEqual(rc, 0)
            self.assertIn("LOGICPACKS_API_KEY", deleted)
            self.assertIn("still valid until it ends or you revoke it", out)


class Studio(unittest.TestCase):
    def test_video_model_has_a_label(self):                    # r5-studio-lp-video-dry-run-raw-model-id
        here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lp", "studio_models.json")
        m = json.load(open(here))["models"]
        self.assertEqual(m["muse-video-2-x-MF"]["label"], "Muse Video 2")


if __name__ == "__main__":
    unittest.main()
