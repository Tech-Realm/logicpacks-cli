"""Low CLI bugs, sweep round 3 batch A3 (e2e-swarm/bugs/r3-cli-chat-rc0-on-refused-key, r3-cli-ws-settings-read-nothing-changed,
r2-cli-models-use-key-generic-scope-message, r4-cli-plan-exit0-signed-out, r4-cli-credits-creative-as-tokens,
r5-cli-image-media-off-message). No network: mocks only."""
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
os.environ.setdefault("LP_HOME", tempfile.mkdtemp(prefix="lp-low3-a3-"))
os.environ.setdefault("LP_NO_UPDATE_CHECK", "1")
from lp import util  # noqa: E402
from lp.util import LpError  # noqa: E402


def _capture(fn, *a, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a, **kw)
    return rc, out.getvalue(), err.getvalue()


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lp-low3-a3-")
        self.env = mock.patch.dict(os.environ, {"LP_HOME": os.path.join(self.tmp, "lp"), "HOME": self.tmp, "LP_MASTER_BACKEND": "file",
                                                "LP_NO_UPDATE_CHECK": "1", "LP_NO_NOTICES": "1", "LP_MONEY": ""})
        self.env.start()
        os.environ.pop("LOGICPACKS_API_KEY", None)
        util.uncache("")

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------- r3-cli-chat-rc0-on-refused-key
class ChatExitCode(Home):
    def _chat(self, err, lines="hi\n"):
        from lp import chatcmd

        class C:
            model = "m"

            def __init__(self, *a, **k):
                pass

            def send(self, *a, **k):
                raise LpError(err)

        with mock.patch.object(chatcmd, "Conversation", C), mock.patch.object(chatcmd, "_folder_note"), \
                mock.patch.object(sys, "stdin", io.StringIO(lines)):
            return _capture(chatcmd.cmd_chat, argparse.Namespace(model=None))

    def test_a_refused_key_exits_non_zero(self):
        rc, out, err = self._chat("the gateway did not accept the key (401): invalid or revoked LogicPacks token")
        self.assertEqual(rc, 1)
        self.assertIn("did not accept the key", err)

    def test_models_switched_off_exits_non_zero(self):
        rc, _, err = self._chat("AI models is switched off for this key. Switch it on at logicpacks.io/access.", "hi\nagain\n")
        self.assertEqual(rc, 1)

    def test_an_unanswered_last_question_exits_non_zero(self):
        rc, _, _ = self._chat("the gateway is busy, try again")
        self.assertEqual(rc, 1)


# ---------------------------------------------------------------- r3-cli-ws-settings-read-nothing-changed, r2-cli-models-use-key-generic-scope-message
class SettingsRefusals(Home):
    SAY = ("this can't be done from inside a workspace, so nothing was changed. Do it on your launcher, https://logicpacks.io/m, "
           "or with lp on your own computer")
    NOT_HERE = ("A LogicPacks key can't do this. It can use GPUs (launch, status, stop), your own machines (list, start, stop) and your "
                "own apps (deploy, ...)")

    def _call(self, answer, *a, **k):
        from lp import deploy, webapi
        with mock.patch.object(deploy, "lpd_token", return_value="lpk_x"), mock.patch.object(deploy, "workspace_token", return_value=None), \
                mock.patch.object(deploy, "http", return_value=answer):
            with self.assertRaises(LpError) as e:
                webapi.call(*a, **k)
        return str(e.exception)

    def test_a_read_from_a_workspace_says_nothing_about_changes_and_links_once(self):
        t = self._call((403, {"error": self.SAY, "kind": "launcher_only"}), "settings")
        self.assertNotIn("nothing was changed", t)
        self.assertEqual(t.count("https://logicpacks.io/m"), 1)

    def test_a_write_keeps_the_servers_words_once(self):
        t = self._call((403, {"error": self.SAY, "kind": "launcher_only"}), "settings", {"model": "x"})
        self.assertIn("nothing was changed", t)
        self.assertEqual(t.count("https://logicpacks.io/m"), 1)

    def test_a_key_is_told_about_login_and_here_not_gpus(self):
        t = self._call((403, {"error": self.NOT_HERE, "kind": "not_for_keys"}), "settings", {"model": "smarter"})
        self.assertNotIn("GPUs", t)
        self.assertIn("lp login", t)
        self.assertIn("--here", t)


# ---------------------------------------------------------------- r4-cli-plan-exit0-signed-out
class PlanSignedOut(Home):
    def test_signed_out_is_one_line_and_not_zero(self):
        from lp import plan
        msg = "not signed in to LogicPacks on this computer: run `logicpacks login`"
        with mock.patch.object(plan, "status", return_value={"errors": {k: msg for k in ("billing", "balance", "apps", "deploy_credits")}}):
            rc, out, err = _capture(plan.cmd, argparse.Namespace(json=False))
        self.assertEqual(rc, 1)
        self.assertEqual((out + err).count("not signed in"), 1)


# ---------------------------------------------------------------- r4-cli-credits-creative-as-tokens
class CreativeUsage(Home):
    def test_image_calls_are_credits_not_ai_tokens(self):
        from lp import credits
        rows = [{"model": "nanobanana-lite-MF", "calls": 14, "tokens_in": 0, "tokens_out": 0, "charged_usd": 0.623},
                {"model": "deepseek-flash", "calls": 3, "tokens_in": 1000, "tokens_out": 200, "charged_usd": 0.01}]
        with mock.patch.object(credits, "call", return_value={"usage": rows}):
            _, out, _ = _capture(credits.cmd_usage, argparse.Namespace(by="model", days=30, pack=None, json=False))
        line = next(l for l in out.splitlines() if "nanobanana" in l)
        self.assertNotIn("AI tokens", line)
        self.assertIn("credits", line)
        self.assertIn("AI tokens", next(l for l in out.splitlines() if "deepseek" in l))


# ---------------------------------------------------------------- r5-cli-image-media-off-message
class ImageMediaOff(Home):
    def test_media_switched_off_is_said(self):
        from lp import credits, studio
        with mock.patch.object(credits, "ai_key_or_none", return_value="lpk_x"), \
                mock.patch.object(credits, "call", return_value={"key": {"services": ["models"]}}):
            with self.assertRaises(LpError) as e:
                studio.pick([], "image")
        self.assertIn("Images and video is switched off for this key", str(e.exception))

    def test_no_models_without_a_key_reason_keeps_the_old_text(self):
        from lp import credits, studio
        with mock.patch.object(credits, "ai_key_or_none", return_value=None):
            with self.assertRaises(LpError) as e:
                studio.pick([], "image")
        self.assertIn("no image models are open", str(e.exception))


if __name__ == "__main__":
    unittest.main()
