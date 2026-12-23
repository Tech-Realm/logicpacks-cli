"""In a LogicPacks workspace lp makes no key that signs as an account. No network."""
import argparse
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import caps, client, credits, identity, keycmds, lplogin, util  # noqa: E402
from lp.overlay import policy  # noqa: E402
from lp.util import LpError  # noqa: E402


class WorkspaceKey(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lp-wskey-")
        self.addCleanup(shutil.rmtree, self.home, True)
        p = mock.patch.dict(os.environ, LP_HOME=self.home, LP_MASTER_BACKEND="file", LP_MACHINE="calm-fox", LPD_TOKEN="t", LP_HANDLE="ahmed")
        p.start()
        self.addCleanup(p.stop)
        self.sent = []
        p = mock.patch.object(client.Registry, "request", lambda s, m, path, *a, **k: self.sent.append(path) or {"id": "~abc", "approved": "x"})
        p.start()
        self.addCleanup(p.stop)

    def login(self, **o):
        a = argparse.Namespace(**dict({"handle": None, "registry": None, "force": False, "json": False, "start": False, "finish": False, "no_browser": True}, **o))
        with contextlib.redirect_stdout(io.StringIO()):
            return lplogin.login(a)

    def key(self):
        return os.path.exists(os.path.join(self.home, "identity.bin"))

    def test_no_account_key_in_a_workspace(self):
        for what in (lambda: self.login(handle="ahmed"), lambda: self.login(registry="https://r.example"), lambda: self.login(handle="ahmed", force=True),
                     lambda: caps.sign({"v": 1}), lambda: policy.sign({"v": 1}), lambda: client.identity(create=True),
                     lambda: keycmds.device_approve(argparse.Namespace(code="X"))):
            with self.assertRaises(LpError) as e:
                what()
            self.assertEqual((str(e.exception), e.exception.code, self.key(), self.sent), (client.NO_KEY_HERE, 1, False, []))
        self.assertNotIn("registry", util.config())

    def test_a_device_key_is_fine_but_never_becomes_an_account(self):
        identity.ensure_device()
        self.assertTrue(self.key())
        with self.assertRaises(LpError):
            self.login(handle="ahmed", force=True)
        self.assertNotIn("handle", util.config())
        self.assertEqual(client.identity()[0], None)          # a key that is there still works

    def test_elsewhere_as_before(self):
        del os.environ["LP_MACHINE"]
        with mock.patch.object(client, "registry_pub"):
            self.assertEqual(self.login(handle="ahmed"), 0)
        self.assertTrue(self.key())
        self.assertEqual(util.config()["handle"], "ahmed")

    def test_the_servers_sentence_is_shown_as_it_is(self):
        import urllib.error

        def refuse(body):
            return mock.patch("lp.net.urlopen", side_effect=urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(body)))
        with refuse(b'{"error": "Only the launcher can do this.", "kind": "launcher_only"}'):
            with self.assertRaises(LpError) as e:
                REAL(client.Registry("https://r.example"), "GET", "/v1/x")
        self.assertEqual(str(e.exception), "Only the launcher can do this.")


    def test_ai_commands_use_a_key_and_never_make_one(self):
        os.environ.pop("LOGICPACKS_API_KEY", None)
        with mock.patch.object(credits, "machine_token", return_value=None), mock.patch.object(lplogin, "stored_key", side_effect=["lpk_login", None]), \
                mock.patch.object(credits, "call", return_value={"data": []}) as call, contextlib.redirect_stdout(io.StringIO()):
            credits.cmd_models(argparse.Namespace(pack="x/y", json=False))
            call.assert_called_once_with("GET", "/v1/models", token="lpk_login")
            with self.assertRaisesRegex(LpError, "lp login"):
                credits.ai_key()
            with mock.patch.dict(os.environ, LOGICPACKS_API_KEY="lpk_env"):
                self.assertEqual(credits.ai_key(), "lpk_env")


    def test_gpu_launch_that_needs_the_owners_yes(self):
        from lp import deploy, gpu, gpu_session
        text = "Starting a GPU from a workspace needs the owner's yes, which isn't available yet. Nothing was rented or charged. Start it from your own computer instead"
        with mock.patch.object(deploy, "http", return_value=(403, {"error": text, "kind": "needs_yes"})) as http, mock.patch.object(deploy, "lpd_token", return_value="t"):
            with self.assertRaises(LpError) as e:
                gpu.send_launch({"gpu": "RTX 3060"}, lambda *a: None)
            self.assertEqual((str(e.exception), e.exception.code, http.call_count), (text, 2, 1))       # as sent, an error, and no second try
            with self.assertRaises(gpu_session.GpuError) as e:
                gpu_session._api("POST", "/launch", {"gpu": "RTX 3060"})
            self.assertEqual((str(e.exception), e.exception.code), (text, "not_confirmed"))

    def test_no_ssh_key_is_added_from_a_workspace(self):
        from lp import deploy
        from lp.machine import hosted
        no = (403, {"error": "Only the launcher can do this.", "kind": "launcher_only"})
        a = argparse.Namespace(action="add", pubkey="ssh-ed25519 AAAA", label=None)
        with mock.patch.object(deploy, "http", return_value=no) as http, mock.patch.object(deploy, "lpd_token", return_value="t"), mock.patch.object(hosted, "pubkey", return_value="k"):
            hosted.ensure_account()
            with self.assertRaisesRegex(LpError, "in the launcher"):
                hosted.cmd_keys(a)
            http.assert_not_called()
            del os.environ["LP_MACHINE"]
            hosted.ensure_account()                      # refused by the server: go on without the key
            for fn in (lambda: hosted.call("POST", "/keys", {}), lambda: deploy.lpd("DELETE", "/v1/apps/x")):
                with self.assertRaises(LpError) as e:
                    fn()
                self.assertEqual((str(e.exception), e.exception.kind), (no[1]["error"], "launcher_only"))
            http.return_value = (200, {"fp": "x"})
            hosted.ensure_account()
            self.assertEqual(http.call_args[0][1].rsplit("/", 1)[1], "keys")


    def test_a_restarting_server_is_explained(self):
        from lp import deploy
        from lp.machine import hosted
        with mock.patch.object(deploy, "http", return_value=(503, {"error": "origin_offline", "message": "Our servers are restarting."})), mock.patch.object(deploy, "lpd_token", return_value="t"):
            with self.assertRaises(LpError) as e:
                hosted.call("GET")
        self.assertEqual(str(e.exception), "LogicPacks Workspaces: Our servers are restarting. Run the same command again.")

    def test_workspace_up_with_only_lp_login(self):
        from lp import deploy
        from lp.machine import hosted
        os.environ.pop("LP_MACHINE", None)
        ws, sent = [{"name": "calm-otter", "image": "base", "size": "small", "state": "running", "ports": []}], []

        def call(method, path="", body=None, auth=True, timeout=600):
            sent.append((method, path))
            return {"machines": ws}
        up = argparse.Namespace(json=False, source=None, image=None, size=None, name=None, new=False, repo=None, handle=None, accept_terms=False)
        with mock.patch.object(deploy, "secret", side_effect=lambda name, env=None: "lpk_x" if name == "LOGICPACKS_API_KEY" else None), mock.patch.object(hosted, "key_login", return_value=None), \
                mock.patch.object(hosted, "call", call), mock.patch.object(hosted, "out", side_effect=lambda m, t: t), mock.patch.object(hosted.sys.stdin, "isatty", return_value=True, create=True), \
                mock.patch("builtins.input", side_effect=AssertionError("it must not offer a second account")):
            self.assertIn("add it in the launcher", hosted.cmd_up(up))
            for fn in (lambda: hosted.cmd_up(argparse.Namespace(**dict(vars(up), new=True))), lambda: hosted.cmd_keys(argparse.Namespace(action="add", pubkey="ssh-ed25519 AAAA", label=None))):
                with self.assertRaisesRegex(LpError, "in the launcher: https://logicpacks.io/m"):
                    fn()
        self.assertEqual([x for x in sent if x[0] != "GET"], [])


REAL = client.Registry.request

if __name__ == "__main__":
    unittest.main()
