"""`lp ai models` prints every /v1/models shape the gateway sends (e2e r1-cli-ai-models-keyerror-in: KeyError 'in')."""
import argparse
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import credits  # noqa: E402

# the live answer for a $1-plan / AI-credits key (29 Dec): plan models carry no price, media models price per resolution
LIVE = {"object": "list", "data": [
    {"id": "gpt-oss-20b", "provider": "logicpacks", "kind": "chat", "label": "Default", "vision": False, "unit": "plan usage",
     "price_usd": {}, "left_pct": 87, "tokens_est": 1000000, "payg_usd": {"in": 0.05, "cached": 0.01, "out": 0.2, "per": "1M tokens"}},
    {"id": "mistral-5-nano", "provider": "logicpacks", "kind": "chat", "label": "Smarter", "vision": True, "unit": "AI credits", "price_usd": {}},
    {"id": "claude-x", "provider": "own:anthropic", "kind": "chat", "unit": "your own key", "price_usd": {}},
    {"id": "deepseek-flash", "provider": "logicpacks", "kind": "chat", "unit": "1M tokens", "price_usd": {"in": 0.3, "out": 1.2}},
    {"id": "gpt-image-2", "provider": "logicpacks", "kind": "image", "unit": "image",
     "price_usd": {"1024x1024": 0.04, "1536x1024": 0.06, "note": "web"}},
    {"id": "seedance-2.5", "provider": "logicpacks", "kind": "video", "unit": "second", "price_usd": {"720p": 0.1}},
    {"id": "odd", "kind": "chat"},
]}


class AiModels(unittest.TestCase):
    def run_models(self, json_out, env):
        out = io.StringIO()
        with mock.patch.object(credits, "call", return_value=json.loads(json.dumps(LIVE))), \
                mock.patch.object(credits, "ai_key", return_value="lpk_test"), mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(out):
            credits.cmd_models(argparse.Namespace(json=json_out, pack=None))
        return out.getvalue()

    def test_every_shape_prints_in_credits_and_usd_and_json(self):
        for env in ({"LP_MONEY": "credits"}, {"LP_MONEY": "usd"}):
            text = self.run_models(False, env)
            for mid in ("gpt-oss-20b", "mistral-5-nano", "claude-x", "deepseek-flash", "gpt-image-2", "seedance-2.5", "odd"):
                self.assertIn(mid, text)
            line = lambda mid: next(l for l in text.splitlines() if (" %s " % mid) in l)
            self.assertIn("in ", line("gpt-oss-20b"))         # the list price when a plan model has one
            self.assertIn("AI credits", line("mistral-5-nano"))
            self.assertIn("your own key", line("claude-x"))
            self.assertIn("1024x1024", line("gpt-image-2"))
            self.assertNotIn("note", line("gpt-image-2"))
            self.assertIn("no price listed", line("odd"))
            if env["LP_MONEY"] == "usd":
                self.assertIn("in 0.3 / out 1.2 per 1M tokens", line("deepseek-flash"))
            else:
                self.assertIn("credits", line("deepseek-flash"))
            d = json.loads(self.run_models(True, env))
            self.assertEqual([m["id"] for m in d["data"]][:2], ["gpt-oss-20b", "mistral-5-nano"])

    def test_empty_list(self):
        out = io.StringIO()
        with mock.patch.object(credits, "call", return_value={"object": "list", "data": []}), \
                mock.patch.object(credits, "ai_key", return_value="lpk_test"), contextlib.redirect_stdout(out):
            credits.cmd_models(argparse.Namespace(json=False, pack=None))
        self.assertIn("no models", out.getvalue())


if __name__ == "__main__":
    unittest.main()
