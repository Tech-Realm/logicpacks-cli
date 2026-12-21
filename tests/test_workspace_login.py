"""`lp workspace up` after `lp login` uses that account and never offers a second one."""
import argparse
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp import deploy  # noqa: E402
from lp.machine import hosted  # noqa: E402
from lp.util import LpError  # noqa: E402


class WorkspaceLogin(unittest.TestCase):
    def test_workspace_up_with_only_lp_login(self):
        os.environ.pop("LP_MACHINE", None)
        ws, sent = [{"name": "calm-otter", "image": "base", "size": "small", "state": "running", "ports": []}], []

        def call(method, path="", body=None, auth=True, timeout=600):
            sent.append((method, path))
            return {"machines": ws}
        up = argparse.Namespace(json=False, source=None, image=None, size=None, name=None, new=False, repo=None, handle=None, accept_terms=False)
        with mock.patch.object(deploy, "secret", side_effect=lambda name, env=None: "lpk_x" if name == "LOGICPACKS_API_KEY" else None), mock.patch.object(hosted, "key_login", return_value=None), \
                mock.patch.object(hosted, "call", call), mock.patch.object(hosted, "out", side_effect=lambda m, t: t), mock.patch.object(hosted.sys, "stdin", mock.Mock(isatty=lambda: True)), \
                mock.patch("builtins.input", side_effect=AssertionError("it must not offer a second account")):
            self.assertIn("add it in the launcher", hosted.cmd_up(up))
            for fn in (lambda: hosted.cmd_up(argparse.Namespace(**dict(vars(up), new=True))), lambda: hosted.cmd_keys(argparse.Namespace(action="add", pubkey="ssh-ed25519 AAAA", label=None))):
                with self.assertRaisesRegex(LpError, "in the launcher: https://logicpacks.io/m"):
                    fn()
        self.assertEqual([x for x in sent if x[0] != "GET"], [])


if __name__ == "__main__":
    unittest.main()
