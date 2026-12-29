"""`lp ai check` / `lp ai models` with a managed key (logicpacks.io/access) whose AI parts are switched off (E2E r1, 28 Dec):
check said OK and listed the account's models for a GPU-only key, and models printed one blank line with exit 0.
The answers below are the live gateway's shapes for such a key."""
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

OFF = {"coding": {"code": "service_off", "message": "AI models is switched off for this key. Switch it on at logicpacks.io/access."},
       "media": {"code": "service_off", "message": "Images and video is switched off for this key. Switch it on at logicpacks.io/access."}}


def check_answer(services):
    return {"ok": True, "valid": True, "enabled": True, "token": {"hint": "lpk_s6q1b1_…", "scopes": ["ai"]}, "account": "lpqa98",
            "key": {"id": "s6q1b1", "services": services}, "pack": "~key:s6q1b1", "balance_usd": 2.53,
            "providers": {"logicpacks": {"configured": True, "models": ["deepseek-flash", "gpt-image-2-MF"]}},
            "gateway": {"base_url": "https://api.logicpacks.io/ai/v1"}}


def run(fn, answer, **kw):
    out = io.StringIO()
    a = argparse.Namespace(**dict(dict(json=False, token=None, live=False, pack=None), **kw))
    with mock.patch.object(credits, "call", return_value=answer), mock.patch.object(credits, "ai_key", return_value="lpk_x"), \
            contextlib.redirect_stdout(out):
        rc = fn(a)
    return rc, out.getvalue()


class KeyServices(unittest.TestCase):
    def test_check_with_models_off_is_not_ok_and_says_why(self):
        rc, out = run(credits.cmd_check, check_answer(["gpu"]))
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.startswith("NOT READY"), out)
        self.assertIn("AI models is switched off for this key", out)
        self.assertIn("Images and video is switched off for this key", out)
        self.assertNotIn("deepseek-flash", out)          # no models listed that the key cannot call
        rc, out = run(credits.cmd_check, check_answer(["gpu"]), json=True)
        d = json.loads(out)
        self.assertIs(d["ok"], False)
        self.assertEqual(set(d["closed"]), {"coding", "media"})

    def test_check_with_models_on_is_unchanged(self):
        rc, out = run(credits.cmd_check, check_answer(["models"]))
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("OK"), out)
        self.assertIn("deepseek-flash", out)
        self.assertIn("Images and video is switched off for this key", out)
        self.assertNotIn("AI models is switched off", out)
        a = check_answer(None)
        a["key"] = None                      # a pack token: no services, nothing switched off
        rc, out = run(credits.cmd_check, a)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("switched off", out)

    def test_models_prints_the_gateways_reason_not_a_blank_line(self):
        rc, out = run(credits.cmd_models, {"object": "list", "data": [], "closed": OFF})
        self.assertEqual(rc, 1)
        self.assertIn("AI models is switched off for this key. Switch it on at logicpacks.io/access.", out)
        self.assertIn("Images and video is switched off for this key", out)
        rc, out = run(credits.cmd_models, {"object": "list", "data": []})
        self.assertEqual(rc, 1)
        self.assertTrue(out.strip(), "never a blank answer")

    def test_models_lists_models_and_rows_without_a_price(self):
        ms = [{"id": "deepseek-flash", "kind": "chat", "unit": "tokens", "price_usd": {"in": "0.3", "out": "1.2"}},
              {"id": "smarter", "kind": "chat", "unit": "plan usage", "price_usd": {}}]
        rc, out = run(credits.cmd_models, {"object": "list", "data": ms, "closed": {"media": OFF["media"]}})
        self.assertEqual(rc, 0, out)
        self.assertIn("deepseek-flash", out)
        self.assertIn("plan usage", out)
        self.assertIn("  Images and video is switched off for this key", out)


if __name__ == "__main__":
    unittest.main()
