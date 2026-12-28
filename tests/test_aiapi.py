"""lp/aiapi.py against the in-process mock gateway (lp/aimock.py): no network, no key, nothing charged."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lp import aiapi, aimock  # noqa: E402
from lp.util import LpError  # noqa: E402


class AiApiTest(unittest.TestCase):
    def setUp(self):
        self.op = aimock.Opener()
        aiapi.use_opener(self.op)

    def tearDown(self):
        aiapi.use_opener(None)

    def test_labels_resolve_at_runtime(self):
        self.assertEqual(aiapi.resolve("smarter"), "mistral-5-nano")
        self.assertEqual(aiapi.resolve("DEFAULT"), "gpt-oss-20b")
        self.assertEqual(aiapi.resolve("gpt-oss-20b"), "gpt-oss-20b")
        with self.assertRaises(LpError):
            aiapi.resolve("no-such-model")

    def test_label_follows_the_server(self):
        aimock.CHAT[1]["id"], old = "other-model", aimock.CHAT[1]["id"]
        try:
            aiapi.use_opener(aimock.Opener())
            self.assertEqual(aiapi.resolve("smarter"), "other-model")
        finally:
            aimock.CHAT[1]["id"] = old

    def test_chat_plain_and_stream(self):
        r = aiapi.chat("hello")
        self.assertIn("hello", r["message"]["content"])
        self.assertEqual(r["model"], "mistral-5-nano")
        got = []
        r = aiapi.chat([{"role": "user", "content": "stream me"}], on_text=got.append)
        self.assertEqual("".join(got), r["message"]["content"])
        self.assertTrue(r["usage"]["total_tokens"] > 0)
        self.assertIsNotNone(r["charged_usd"])

    def test_multimodal_parts(self):
        m = aiapi.user("what is this?", aimock.png(4, 4))
        self.assertEqual(m["content"][1]["type"], "image_url")
        self.assertTrue(m["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(aiapi.part("https://example.com/a.jpg")["type"], "image_url")
        r = aiapi.chat([m])
        self.assertIn("1 picture", r["message"]["content"])

    def test_tool_calls(self):
        tools = [{"type": "function", "function": {"name": "add", "parameters": {"type": "object", "properties": {
            "a": {"type": "number"}, "b": {"type": "number"}}}}}]
        r = aiapi.chat("add 2 and 3", tools=tools)
        tc = r["message"]["tool_calls"][0]
        self.assertEqual(json.loads(tc["function"]["arguments"]), {"a": 2.0, "b": 3.0})

    def test_prices(self):
        p = aiapi.media_price("image", n=3)
        self.assertAlmostEqual(p["usd"], 0.06)
        v = aiapi.media_price("video", seconds=4)
        self.assertAlmostEqual(v["usd"], 0.12)
        c = aiapi.chat_price("x" * 400, max_tokens=100)
        self.assertTrue(0 < c["usd_max"] < 0.001)

    def test_image_and_video(self):
        i = aiapi.image("a cat", size="1K")
        self.assertTrue(i["b64_json"])
        self.assertEqual(i["charged_usd"], 0.02)
        v = aiapi.video_start("waves", seconds=2)
        st = v
        for _ in range(5):
            st = aiapi.video_state(v["id"])
            if aiapi.is_final(st):
                break
        self.assertEqual(st["status"], "completed")
        self.assertEqual(aiapi.video_content(v["id"])[4:8], b"ftyp")

    def test_upload(self):
        self.assertTrue(aiapi.upload(aimock.png(4, 4)).startswith("https://"))

    def test_own_key_models(self):
        aiapi.use_opener(aimock.Opener(own={"openai": {"kind": "coding"}}))
        own = [m for m in aiapi.models("chat") if m["own_key"]]
        self.assertEqual(own[0]["own_key"], "openai")
        self.assertEqual(aiapi.chat_price("hi", model=own[0]["id"])["usd_max"], 0.0)


if __name__ == "__main__":
    unittest.main()
