"""Low-severity CLI bugs from the round-1 E2E hunt (e2e-swarm/bugs/r1-*.md). No network."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-low-sweep-"))
os.environ.setdefault("LP_NO_UPDATE_CHECK", "1")
from lp import cli  # noqa: E402
from lp.util import LpError  # noqa: E402


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    rc = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


class KeysHelp(unittest.TestCase):
    """r1-keys-lp-keys-help-subcommands.md"""

    def test_usage_and_error_list_every_subcommand(self):
        p = cli.build_parser(want={"keys"})
        sub = p._subparsers._group_actions[0].choices["keys"]
        usage = sub.format_usage()
        for w in ("rules",) + cli.KEYS_SUB:
            self.assertIn(w, usage)
        rc, out, err = _run(["keys", "bogus"])
        self.assertEqual(rc, 2)
        choices = err.split("choose from", 1)[1]     # Python 3.12 lists them bare, 3.13+ quoted
        for w in cli.KEYS_SUB:
            self.assertIn(w, choices)

    def test_options_first_still_reach_keyhost(self):
        with mock.patch("lp.keyhostcmds.dispatch", return_value=0) as d:
            rc, _, _ = _run(["keys", "--json", "status"])
        self.assertEqual(rc, 0)
        d.assert_called_once_with(["status", "--json"])


class CreditsRevoke(unittest.TestCase):
    """r1-keys-credits-tokens-vs-revoke.md: `credits revoke` only takes the ids `credits tokens` lists."""

    def _a(self, **kw):
        import argparse
        return argparse.Namespace(json=False, **kw)

    def test_managed_key_id_is_refused_and_not_deleted(self):
        from lp import credits
        calls = []

        def call(method, path, body=None, **kw):
            calls.append((method, path))
            return {"tokens": [{"id": "t_pack1"}]} if method == "GET" else {"ok": True}
        with mock.patch.object(credits, "call", side_effect=call):
            with self.assertRaises(LpError) as e:
                credits.cmd_revoke(self._a(id="68dol4hyt8q0yqy9"))
            self.assertIn("access-keys revoke", str(e.exception))
            self.assertNotIn("DELETE", [m for m, _ in calls])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                credits.cmd_revoke(self._a(id="t_pack1"))
            self.assertIn(("DELETE", "/v1/account/tokens/t_pack1"), calls)
            self.assertIn("revoked t_pack1", out.getvalue())

    def test_empty_token_list_points_at_access_keys(self):
        from lp import credits
        with mock.patch.object(credits, "call", return_value={"tokens": []}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            credits.cmd_tokens(self._a())
        self.assertIn("lp access-keys ls", out.getvalue())


class UsageUnits(unittest.TestCase):
    """r1-billing-cli-web-usage-units-mismatch.md: usage says what a credit is, in the web's AI tokens."""

    def test_usage_shows_ai_tokens_and_explains_units(self):
        import argparse
        from lp import credits
        row = {"day": "2026-12-28", "calls": 16, "tokens_in": 63721, "tokens_out": 1192, "charged_usd": 0.366451, "units": 7.0}
        with mock.patch.dict(os.environ, {"LP_MONEY": ""}), \
                mock.patch.object(credits, "call", return_value={"usage": [row]}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            credits.cmd_usage(argparse.Namespace(by="day", days=30, pack=None, json=False))
        t = out.getvalue()
        self.assertIn("36.6 credits = 164,903 AI tokens", t)
        self.assertIn("1 credit = 4,500 AI tokens", t)
        with mock.patch.dict(os.environ, {"LP_MONEY": ""}), \
                mock.patch.object(credits, "call", return_value={"usage": [row]}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            credits.cmd_usage(argparse.Namespace(by="day", days=30, pack=None, json=True))
        self.assertEqual(json.loads(out.getvalue())["usage"][0]["ai_tokens"], 164903)


class GrantsEmpty(unittest.TestCase):
    """r1-billing-lp-grants-empty-output.md: `lp grants` says so when there are none, and what it covers."""

    def test_empty_grants_print_a_line(self):
        import argparse
        from lp import client, keycmds

        class Reg:
            def get(self, path, auth=False):
                return {"given": [], "received": []}
        with mock.patch.object(client, "have_identity", return_value=True), mock.patch.object(client, "Registry", Reg), \
                mock.patch("lp.util.load_json", return_value={}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(keycmds.grants(argparse.Namespace(json=False)), 0)
        self.assertIn("no key grants", out.getvalue())
        self.assertIn("logicpacks.io/access", out.getvalue())


class GpuStatus(unittest.TestCase):
    """r1-gpu-status-unsigned-no-gpus.md, r1-gpu-status-safe-sdk-text.md"""

    def _parse(self, *argv):
        return cli.build_parser(want={"gpu"}).parse_args(["gpu", "status"] + list(argv))

    def test_unsigned_says_not_signed_in(self):
        from lp import deploy, gpu
        from lp.machine import store
        with mock.patch.object(gpu, "_tok", return_value=None), \
                mock.patch.object(deploy, "lpd_token", side_effect=LpError("not signed in to LogicPacks on this computer: run `lp login`")), \
                mock.patch.object(store, "live_records", return_value=[]), mock.patch.object(gpu, "api") as api, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(LpError) as e:
                gpu.cmd_status(self._parse())
        self.assertIn("lp login", str(e.exception))
        self.assertEqual(e.exception.code, 1)
        self.assertNotIn("no GPUs", out.getvalue())
        api.assert_not_called()

    def test_api_key_sign_in_lists_launches(self):
        from lp import deploy, gpu
        from lp.machine import store
        run = {"id": "gl_abc123", "state": "running", "gpu": "RTX 3060", "dph": 0.06, "billed": 1}
        with mock.patch.object(gpu, "_tok", return_value=None), mock.patch.object(deploy, "lpd_token", return_value="lpk_x"), \
                mock.patch.object(store, "live_records", return_value=[]), \
                mock.patch.object(gpu, "api", return_value={"launches": [run]}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            gpu.cmd_status(self._parse())
        self.assertIn("gl_abc123", out.getvalue())

    def test_safe_on_stopped_gpu_shows_state_in_cli_words(self):
        from lp import gpu, gpu_session as S
        ended = {"id": "gl_170ef7065496", "state": "destroyed", "gpu": "RTX 3060", "end_reason": "stopped by the user", "billed": 2}
        with mock.patch.object(S, "_api", return_value=ended), contextlib.redirect_stdout(io.StringIO()) as out:
            gpu.cmd_status(self._parse("--safe", "gl_170ef7065496"))
        self.assertIn("ended", out.getvalue())
        self.assertNotIn("gpu.start()", out.getvalue())
        self.assertNotIn("gl_170ef7065496", out.getvalue())

    def test_sdk_words_become_commands(self):
        from lp import gpu
        t = gpu._cli_words("This GPU was stopped. Start a new one with gpu.start(); it asks first. Stop it: gpu.current().stop()", "gl_x")
        self.assertNotIn("gpu.", t.replace("logicpacks gpu", ""))
        self.assertIn("logicpacks gpu launch --credits", t)
        self.assertIn("logicpacks gpu stop gl_x", t)


class GpuSshShared(unittest.TestCase):
    """r1-gpu-exec-put-get-slow.md: exec/put/get share one ssh connection per rental instead of a new handshake each call."""

    def test_one_connection_per_rental(self):
        from lp import gpu_session as S
        if S.util.IS_WIN:
            self.skipTest("no ControlMaster on Windows")
        g = S.Gpu({"id": "gl_aaaa1111", "state": "running", "minutes": 30, "started": 0, "deadline": 9e9,
                   "ssh": "ssh -p 41000 root@198.51.100.7"}, bye=False)
        a = g._argv()
        self.assertIn("ControlMaster=auto", a)
        self.assertTrue([o for o in a if o.startswith("ControlPersist=")])
        cp = [o for o in a if o.startswith("ControlPath=")][0]
        self.assertLess(len(cp.split("=", 1)[1].strip('"')), 100)       # room in a unix socket path
        d = os.path.dirname(cp.split("=", 1)[1].strip('"'))
        self.assertEqual(os.stat(d).st_mode & 0o077, 0)
        other = S.Gpu(dict(g._view, id="gl_bbbb2222"), bye=False)._argv()   # a new rental on the same address: its own connection
        self.assertNotEqual(cp, [o for o in other if o.startswith("ControlPath=")][0])
        with mock.patch.object(S, "MUX_S", 0):
            self.assertFalse([o for o in g._argv() if o.startswith("Control")])


class CreditsAfterLogin(unittest.TestCase):
    """r1-signin-credits-no-identity-after-login.md: `credits` right after `lp login` (a key, no signing identity) shows the balance."""

    def test_login_key_reads_balance(self):
        import argparse
        from lp import client, credits, lplogin
        seen = []

        def call(method, path, body=None, token=None, **kw):
            seen.append((path, token))
            return {"account": "lpqa98", "balance_usd": 0.33, "plan": "free", "ok": True}
        with mock.patch.object(credits, "signed_in", return_value=False), mock.patch.object(client, "have_identity", return_value=False), \
                mock.patch.object(credits, "machine", return_value=None), mock.patch.object(lplogin, "stored_key", return_value="lpk_x"), \
                mock.patch.dict(os.environ, {"LOGICPACKS_API_KEY": "", "LP_MONEY": ""}), mock.patch.object(credits, "call", side_effect=call), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            credits.cmd_credits(argparse.Namespace(json=False))
            with self.assertRaises(LpError) as e:
                credits.cmd_usage(argparse.Namespace(json=False, by="day", days=30, pack=None))
        self.assertEqual(seen, [("/v1/check", "lpk_x")])
        self.assertIn("@lpqa98", out.getvalue())
        self.assertIn("33 credits", out.getvalue())
        self.assertNotIn("no identity yet", str(e.exception))


class LogoutSwitchesKeyOff(unittest.TestCase):
    """r1-signin-logout-keeps-key-same-names.md: logout revokes this computer's key when it can sign for the account."""

    def _logout(self, have_identity, handle="lpqa98"):
        import argparse
        from lp import client, credits, lplogin, util

        class V:
            def get(self, k):
                return "lpk_x"

            def delete(self, k):
                pass
        cfg = {"handle": handle, "login": {"handle": "lpqa98", "key_id": "mfl7bpira3rhx1ps", "key_name": "lp login: box (darwin)"}}
        with mock.patch.object(lplogin, "_vault", return_value=V()), mock.patch.object(util, "config", return_value=cfg), \
                mock.patch.object(util, "save_config"), mock.patch.object(client, "have_identity", return_value=have_identity), \
                mock.patch.object(credits, "call", return_value={"ok": True}) as call, contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(lplogin, "_revoke_self", return_value=None):      # the self-revoke route not live: the signing-key way
            lplogin.logout(argparse.Namespace())
        return call, out.getvalue()

    def test_revokes_with_the_signing_key(self):
        call, out = self._logout(True)
        call.assert_called_once()
        self.assertEqual(call.call_args[0][:2], ("DELETE", "/v1/account/tokens/mfl7bpira3rhx1ps"))
        self.assertIn("switched off", out)

    def test_without_signing_key_says_where(self):
        for ident, handle in ((False, "lpqa98"), (True, "someone-else")):
            call, out = self._logout(ident, handle)
            call.assert_not_called()
            self.assertIn("access?tab=keys", out)


class LedgerAndNoteDelete(unittest.TestCase):
    """r1-packs-no-ledger-note-delete.md: an owner deletes a note (`note rm`) or a whole ledger (`ledger delete --yes`)."""

    def test_delete_note_and_ledger_on_a_registry(self):
        import shutil
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from helpers import Registry, User
        base = tempfile.mkdtemp(prefix="lp-low-led-")
        reg = Registry()
        u = User("lowqa_owner", reg.url, base)
        u.env["LP_NO_NOTICES"] = "1"
        try:
            u.lp("login", "--handle", u.name)
            u.lp("ledger", "new", "qa-hunt", "--json")
            u.lp("note", "add", "First note", "--ledger", "qa-hunt", "--body", "one")
            u.lp("note", "add", "Second note", "--ledger", "qa-hunt", "--body", "two")
            self.assertIn("Deleted lowqa_owner/qa-hunt:first-note", u.lp("note", "rm", "first note", "--ledger", "qa-hunt").stdout)
            # the registry no longer has it: a fresh copy has the second note only
            shutil.rmtree(os.path.join(u.home, "ledgers", "lowqa_owner", "qa-hunt"))
            u.lp("ledger", "sync", "qa-hunt")
            ls = u.lp("note", "ls", "--ledger", "qa-hunt").stdout
            self.assertNotIn("first-note", ls)
            self.assertIn("second-note", ls)
            r = u.lp("ledger", "delete", "qa-hunt", check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("--yes", r.stderr)
            self.assertIn("Deleted ledger lowqa_owner/qa-hunt from the registry", u.lp("ledger", "delete", "qa-hunt", "--yes").stdout)
            self.assertFalse(os.path.exists(os.path.join(u.home, "ledgers", "lowqa_owner", "qa-hunt")))
            self.assertNotIn("qa-hunt", u.lp("ledger", "ls").stdout)
            # an adopted folder (the person's own notes) is unlinked, never deleted
            own = os.path.join(base, "my-notes")
            os.makedirs(own)
            open(os.path.join(own, "keep.md"), "w").write("# keep\n")
            u.lp("ledger", "new", "adopted", "--path", own, "--local")
            u.lp("ledger", "delete", "adopted", "--yes")
            self.assertTrue(os.path.exists(os.path.join(own, "keep.md")))
        finally:
            u.stop()
            reg.close()
            shutil.rmtree(base, ignore_errors=True)


class InviteBanner(unittest.TestCase):
    """r1-packs-invite-banner-stale-cache.md: the '1 invite from ...' line goes once the invite is taken or cancelled."""

    def test_ledger_accept_clears_the_cached_count(self):
        import argparse
        from lp import ledger, util
        cfg = {"handle": "lpqa_gw", "invites_pending": 1, "invites_checked": 9e12,
               "invites_first": {"sender": "lpqa98", "kind": "ledger", "target": "lpqa98/x", "role": "write"}}

        class Reg:
            def post(self, path, body):
                return {"kind": "invite-reject", "status": "rejected"}
        with mock.patch.object(util, "config", return_value=cfg), mock.patch.object(util, "save_config", side_effect=cfg.update), \
                mock.patch.object(ledger, "reg", return_value=Reg()), contextlib.redirect_stdout(io.StringIO()):
            ledger.cmd_ledger(argparse.Namespace(action="reject", name="i_bd45768564", json=False))
        self.assertEqual((cfg["invites_pending"], cfg["invites_checked"]), (0, 0))

    def test_a_shown_line_is_rechecked_within_minutes(self):
        import time
        from lp import notices, util
        cfg = {"handle": "lpqa_gw", "invites_pending": 1, "invites_checked": time.time() - 120}
        with mock.patch.object(util, "config", return_value=cfg), mock.patch.object(notices, "_have_identity", return_value=True), \
                mock.patch.object(notices, "background") as bg, mock.patch("lp.simple.pending_notice", return_value=None):
            notices.invites()
        bg.assert_called_once()
        cfg["invites_pending"] = 0
        with mock.patch.object(util, "config", return_value=cfg), mock.patch.object(notices, "_have_identity", return_value=True), \
                mock.patch.object(notices, "background") as bg:
            notices.invites()
        bg.assert_not_called()          # nothing shown: the hourly check is enough


class McpConfigHome(unittest.TestCase):
    """r1-packs-mcp-config-missing-lp-home.md: a non-default LP_HOME goes into the client config's env."""

    def test_lp_home_carried(self):
        from lp import mcp
        h = tempfile.mkdtemp(prefix="lp-low-home-")
        with mock.patch.dict(os.environ, {"LP_HOME": h}):
            for c in ("claude", "cursor", "gemini"):
                self.assertEqual(mcp.client_config(c)["mcpServers"]["logicpacks"]["env"]["LP_HOME"], os.path.abspath(h))
            self.assertEqual(mcp.client_config("opencode")["mcp"]["logicpacks"]["environment"]["LP_HOME"], os.path.abspath(h))
            self.assertIn("LP_HOME = %s" % json.dumps(os.path.abspath(h)), mcp.client_config("codex"))
            self.assertIn("-e LP_HOME=%s" % os.path.abspath(h), mcp.install("claude"))
        with mock.patch.dict(os.environ, {"LP_HOME": os.path.join(os.path.expanduser("~"), ".logicpacks")}):
            self.assertNotIn("LP_HOME", mcp.client_config("claude")["mcpServers"]["logicpacks"]["env"])


class PushRunCounts(unittest.TestCase):
    """r1-packs-push-impossible-run-counts.md: a copied pack folder (with outcome/results.json) says 3 of 3 runs, not 6 of 3."""

    def test_copied_folder_counts_this_push_only(self):
        import re
        import shutil
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from helpers import Registry, User
        base = tempfile.mkdtemp(prefix="lp-low-push-")
        reg = Registry()
        u = User("lowqa_pusher", reg.url, base)
        u.env["LP_NO_NOTICES"] = "1"
        try:
            u.lp("login", "--handle", u.name)
            d = os.path.join(base, "src", "qa-hunt-pack")
            os.makedirs(d)
            with open(os.path.join(d, "README.md"), "w") as f:
                f.write("# qa hunt pack\n\nCounts words in a file for the QA hunt.\n")
            with open(os.path.join(d, "wc.py"), "w") as f:
                f.write("print(4)\n")
            self.assertIn("passed 3 of 3 runs", u.lp("push", d).stdout)
            self.assertTrue(os.path.exists(os.path.join(d, "outcome", "results.json")))
            d2 = os.path.join(base, "src", "qa-verify-pack")
            shutil.copytree(d, d2)
            py = os.path.join(d2, "pack.yaml")
            with open(py) as f:
                t = f.read()
            with open(py, "w") as f:
                f.write(re.sub(r"(?m)^name: .*$", "name: qa-verify-pack", t))
            out = u.lp("push", d2).stdout
            self.assertIn("qa-verify-pack", out)
            self.assertIn("passed 3 of 3 runs", out)
            self.assertNotIn("6 of 3", out)
        finally:
            u.stop()
            reg.close()
            shutil.rmtree(base, ignore_errors=True)


class SpaceSyncAfterUnshare(unittest.TestCase):
    """r1-packs-space-sync-raw-404-after-unshare.md: the guest's space sync says 'removed' in words, pack use marks it."""

    def test_removed_in_words(self):
        import shutil
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from helpers import Registry, User
        base = tempfile.mkdtemp(prefix="lp-low-unshare-")
        reg = Registry()
        o, g = User("lowqa_own", reg.url, base), User("lowqa_guest", reg.url, base)
        try:
            for u in (o, g):
                u.env["LP_NO_NOTICES"] = "1"
                u.lp("login", "--handle", u.name)
            d = os.path.join(base, "src", "qa-hunt-pack")
            os.makedirs(d)
            with open(os.path.join(d, "README.md"), "w") as f:
                f.write("# qa hunt pack\n\nCounts words in a file for the QA hunt.\n")
            with open(os.path.join(d, "wc.py"), "w") as f:
                f.write("print(4)\n")
            o.lp("push", d)
            o.lp("share", "qa-hunt-pack", "@lowqa_guest")
            g.accept_invites()
            self.assertEqual(g.lp("space", "sync", "lowqa-own-packs").returncode, 0)
            o.lp("unshare", "qa-hunt-pack", "@lowqa_guest")
            r = g.lp("space", "sync", "lowqa-own-packs", check=False)
            self.assertNotIn("registry GET", r.stdout + r.stderr)
            self.assertIn("removed: you no longer have access", r.stdout)
            self.assertEqual(r.returncode, 0)
            r = g.lp("pack", "use", "lowqa-own-packs/qa-hunt-pack", check=False)
            self.assertIn("removed: you no longer have access", r.stderr)
        finally:
            for u in (o, g):
                u.stop()
            reg.close()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
