"""tests/fakes/fake_providers.py: every provider family (OpenAI, Anthropic, OpenRouter, Gemini, Ollama, LM Studio, Replicate,
fal, Vast), streaming (OpenAI SSE, Anthropic SSE, Gemini SSE, Ollama NDJSON), configured failures (401, 429 + Retry-After,
500, slow), redacted request records + has_auth(), the HTTP control door, env_for()/ai_json()/own_endpoint(), real lp clients
(lp/machine/vastapi.py, lp/ownproviders.py) against the fakes, and the standalone `python -m tests.fakes.fake_providers` server.
Loopback only, stdlib only."""
import base64
import json
import os
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.fakes import fake_providers as fpm  # noqa: E402
from tests.fakes.fake_providers import FAKE_KEYS, FakeProviders, env_for  # noqa: E402

OAI = FAKE_KEYS["OPENAI_API_KEY"]
ANT = FAKE_KEYS["ANTHROPIC_API_KEY"]
GEM = FAKE_KEYS["GEMINI_API_KEY"]
REP = FAKE_KEYS["REPLICATE_API_TOKEN"]
FAL = FAKE_KEYS["FAL_KEY"]
VAST = FAKE_KEYS["VAST_API_KEY"]
ORK = FAKE_KEYS["OPENROUTER_API_KEY"]


def call(method, url, body=None, headers=None, raw=False, timeout=10):
    """(status, headers, parsed JSON or bytes). HTTP errors come back as values, not exceptions."""
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    h = {"Content-Type": "application/json"} if isinstance(body, (dict, list)) else {}
    h.update(headers or {})
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            b, st, hd = resp.read(), resp.status, dict(resp.headers)
    except urllib.error.HTTPError as e:
        b, st, hd = e.read(), e.code, dict(e.headers)
        e.close()
    if raw:
        return st, hd, b
    try:
        return st, hd, json.loads(b) if b else None
    except ValueError:
        return st, hd, b


def bearer(k):
    return {"Authorization": "Bearer " + k}


def sse_events(b):
    """[(event name or None, data)] of an SSE body."""
    out = []
    for block in b.decode().replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        name, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        out.append((name, "\n".join(data)))
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.fp = FakeProviders().start()
        self.addCleanup(self.fp.stop)
        self.b = self.fp.base


class EnvTests(unittest.TestCase):
    def test_env_for_points_every_consumer_here(self):
        e = env_for("http://127.0.0.1:5555/")
        self.assertEqual(e["OPENAI_BASE_URL"], "http://127.0.0.1:5555/openai/v1")
        self.assertEqual(e["ANTHROPIC_OPENAI_BASE_URL"], "http://127.0.0.1:5555/anthropic/v1")      # lpws
        self.assertEqual(e["ANTHROPIC_BASE_URL"], "http://127.0.0.1:5555/anthropic")                # anthropic SDK
        self.assertEqual(e["GEMINI_OPENAI_BASE_URL"], "http://127.0.0.1:5555/gemini/v1beta/openai")  # lpws
        self.assertEqual(e["OLLAMA_HOST"], "http://127.0.0.1:5555/ollama")                          # lpws adds /v1
        self.assertEqual(e["LMSTUDIO_BASE_URL"], "http://127.0.0.1:5555/lmstudio/v1")
        self.assertEqual(e["LP_OWN_BASE_GOOGLE"], "http://127.0.0.1:5555/gemini/v1beta")            # m70 own.rs
        self.assertEqual(e["LP_OWN_BASE_FAL"], "http://127.0.0.1:5555/fal")
        self.assertEqual(e["LP_OWN_BASE_REPLICATE"], "http://127.0.0.1:5555/replicate/v1")
        self.assertEqual(e["LP_VAST_BASE"], "http://127.0.0.1:5555/vast/api/v0")                    # lp/machine/vastapi.py
        for k, v in FAKE_KEYS.items():
            self.assertEqual(e[k], v)
            self.assertTrue(8 <= len(v) <= 400 and all(33 <= ord(c) <= 126 for c in v))            # m70 good_key
        self.assertNotIn("OPENAI_API_KEY", env_for("http://127.0.0.1:1", keys=False))

    def test_ai_json_and_own_endpoint(self):
        a = fpm.ai_json("http://127.0.0.1:7")
        ids = [p["id"] for p in a["providers"]]
        self.assertEqual(ids, ["openai", "anthropic", "openrouter", "gemini", "ollama", "lmstudio"])
        self.assertTrue(all(p["base"].startswith("http://127.0.0.1:7/") for p in a["providers"]))
        self.assertNotIn("key", a["providers"][4])
        self.assertEqual(a["off"], [])
        ep = fpm.own_endpoint("http://127.0.0.1:7", "lmstudio")
        self.assertEqual(ep["base_url"], "http://127.0.0.1:7/lmstudio/v1")
        self.assertIn("qwen2.5-7b-instruct", ep["models"])

    def test_lp_ownproviders_accepts_the_bases(self):
        from lp import ownproviders
        for p in ("openai", "anthropic", "gemini", "ollama"):
            base = fpm.own_endpoint("http://127.0.0.1:7", p)["base_url"]
            self.assertEqual(ownproviders.check_base_url(base), base)


class OpenAITests(Base):
    def test_models_chat_and_tools(self):
        st, _, d = call("GET", self.b + "/openai/v1/models", headers=bearer(OAI))
        self.assertEqual(st, 200)
        self.assertIn("gpt-4o-mini", [m["id"] for m in d["data"]])
        st, _, d = call("POST", self.b + "/openai/v1/chat/completions", {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
                        bearer(OAI))
        self.assertEqual(st, 200)
        self.assertEqual(d["object"], "chat.completion")
        self.assertIn("hi", d["choices"][0]["message"]["content"])
        tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                                                                                         "required": ["city"]}}}]
        st, _, d = call("POST", self.b + "/openai/v1/chat/completions",
                        {"model": "gpt-4o", "messages": [{"role": "user", "content": "weather?"}], "tools": tools}, bearer(OAI))
        self.assertEqual(d["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(d["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "get_weather")

    def test_chat_stream_sse(self):
        body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "stream me please"}], "stream": True,
                "stream_options": {"include_usage": True}}
        st, hd, raw = call("POST", self.b + "/openai/v1/chat/completions", body, bearer(OAI), raw=True)
        self.assertEqual(st, 200)
        self.assertIn("text/event-stream", hd.get("Content-Type"))
        evs = sse_events(raw)
        self.assertEqual(evs[-1][1], "[DONE]")
        chunks = [json.loads(d) for _, d in evs[:-1]]
        text = "".join((c["choices"][0]["delta"].get("content") or "") for c in chunks if c["choices"])
        self.assertGreater(len(chunks), 4)
        _, _, full = call("POST", self.b + "/openai/v1/chat/completions", dict(body, stream=False), bearer(OAI))
        self.assertEqual(text, full["choices"][0]["message"]["content"])
        self.assertTrue(chunks[-1]["usage"]["total_tokens"] > 0)

    def test_images_b64_and_url(self):
        st, _, d = call("POST", self.b + "/openai/v1/images/generations", {"model": "gpt-image-1", "prompt": "a cube"}, bearer(OAI))
        self.assertEqual(st, 200)
        self.assertEqual(base64.b64decode(d["data"][0]["b64_json"])[:8], b"\x89PNG\r\n\x1a\n")
        st, _, d = call("POST", self.b + "/openai/v1/images/generations", {"prompt": "a cube", "response_format": "url", "n": 2}, bearer(OAI))
        self.assertEqual(len(d["data"]), 2)
        st, _, png = call("GET", d["data"][0]["url"], headers=bearer(OAI), raw=True)
        self.assertEqual((st, png[:4]), (200, b"\x89PNG"))

    def test_no_key_is_401_in_openai_shape(self):
        st, _, d = call("POST", self.b + "/openai/v1/chat/completions", {"model": "x", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(st, 401)
        self.assertEqual(d["error"]["code"], "invalid_api_key")
        self.assertFalse(self.fp.has_auth("openai"))


class AnthropicTests(Base):
    H = {"x-api-key": ANT, "anthropic-version": "2023-06-01"}

    def test_messages_and_stream_agree(self):
        body = {"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": [{"role": "user", "content": "hello claude"}]}
        st, _, d = call("POST", self.b + "/anthropic/v1/messages", body, self.H)
        self.assertEqual(st, 200)
        self.assertEqual((d["type"], d["role"], d["stop_reason"]), ("message", "assistant", "end_turn"))
        text = d["content"][0]["text"]
        self.assertIn("hello claude", text)
        st, hd, raw = call("POST", self.b + "/anthropic/v1/messages", dict(body, stream=True), self.H, raw=True)
        self.assertEqual(st, 200)
        evs = sse_events(raw)
        names = [n for n, _ in evs]
        self.assertEqual(names[0], "message_start")
        self.assertEqual(names[-2:], ["message_delta", "message_stop"])
        got = "".join(json.loads(d)["delta"]["text"] for n, d in evs if n == "content_block_delta")
        self.assertEqual(got, text)
        self.assertEqual(json.loads(evs[-2][1])["delta"]["stop_reason"], "end_turn")

    def test_tool_use_count_tokens_models_and_openai_door(self):
        tools = [{"name": "lookup", "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}]
        st, _, d = call("POST", self.b + "/anthropic/v1/messages",
                        {"model": "claude-haiku-4-5", "max_tokens": 32, "tools": tools, "messages": [{"role": "user", "content": "find"}]}, self.H)
        self.assertEqual((d["stop_reason"], d["content"][0]["type"], d["content"][0]["name"]), ("tool_use", "tool_use", "lookup"))
        self.assertEqual(d["content"][0]["input"], {"q": "demo-q"})
        st, _, d = call("POST", self.b + "/anthropic/v1/messages/count_tokens", {"messages": [{"role": "user", "content": "a b c"}]}, self.H)
        self.assertEqual(d["input_tokens"], 3)
        st, _, d = call("GET", self.b + "/anthropic/v1/models", headers=self.H)
        self.assertIn("claude-sonnet-4-5", [m["id"] for m in d["data"]])
        # lp/ownproviders.py and lpws call Anthropic's OpenAI-compatible /chat/completions with Bearer + x-api-key
        st, _, d = call("POST", self.b + "/anthropic/v1/chat/completions",
                        {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "compat"}]}, dict(self.H, **bearer(ANT)))
        self.assertEqual(st, 200)
        self.assertIn("compat", d["choices"][0]["message"]["content"])

    def test_missing_version_or_key(self):
        st, _, d = call("POST", self.b + "/anthropic/v1/messages", {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]},
                        {"x-api-key": ANT})
        self.assertEqual((st, d["type"]), (400, "error"))
        st, _, d = call("POST", self.b + "/anthropic/v1/messages", {"model": "m", "max_tokens": 5, "messages": []},
                        {"anthropic-version": "2023-06-01"})
        self.assertEqual((st, d["error"]["type"]), (401, "authentication_error"))


class OpenRouterAndLMStudioTests(Base):
    def test_openrouter(self):
        st, _, d = call("GET", self.b + "/openrouter/api/v1/models", headers=bearer(ORK))
        self.assertIn("anthropic/claude-sonnet-4.5", [m["id"] for m in d["data"]])
        self.assertIn("pricing", d["data"][0])
        st, _, d = call("POST", self.b + "/openrouter/api/v1/chat/completions",
                        {"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "route"}]},
                        dict(bearer(ORK), **{"HTTP-Referer": "https://logicpacks.io", "X-Title": "LogicPacks"}))
        self.assertEqual(st, 200)
        self.assertEqual(d["model"], "openai/gpt-4o-mini")
        self.assertEqual(self.fp.last("openrouter")["headers"]["x-title"], "LogicPacks")

    def test_lmstudio_needs_no_key_and_streams(self):
        st, _, d = call("GET", self.b + "/lmstudio/v1/models")
        self.assertEqual([m["id"] for m in d["data"]], fpm.LMSTUDIO_MODELS)
        st, _, raw = call("POST", self.b + "/lmstudio/v1/chat/completions",
                          {"model": "qwen2.5-7b-instruct", "messages": [{"role": "user", "content": "local"}], "stream": True}, raw=True)
        self.assertEqual(st, 200)
        self.assertEqual(sse_events(raw)[-1][1], "[DONE]")
        self.assertFalse(self.fp.has_auth("lmstudio"))


class GeminiTests(Base):
    H = {"x-goog-api-key": GEM}

    def test_text_image_and_stream(self):
        u = self.b + "/gemini/v1beta/models/gemini-2.5-flash:generateContent"
        st, _, d = call("POST", u, {"contents": [{"parts": [{"text": "hi gemini"}]}]}, self.H)
        self.assertEqual(st, 200)
        text = d["candidates"][0]["content"]["parts"][0]["text"]
        self.assertIn("hi gemini", text)
        # m70's "gemini-image" adapter: responseModalities IMAGE, reads inlineData
        st, _, d = call("POST", self.b + "/gemini/v1beta/models/gemini-2.5-flash-image:generateContent",
                        {"contents": [{"parts": [{"text": "a cat"}]}], "generationConfig": {"responseModalities": ["IMAGE"]}}, self.H)
        part = d["candidates"][0]["content"]["parts"][0]
        self.assertEqual(part["inlineData"]["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(part["inlineData"]["data"])[:4], b"\x89PNG")
        st, hd, raw = call("POST", self.b + "/gemini/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
                           {"contents": [{"parts": [{"text": "hi gemini"}]}]}, self.H, raw=True)
        self.assertIn("text/event-stream", hd["Content-Type"])
        chunks = [json.loads(d) for _, d in sse_events(raw)]
        self.assertEqual("".join(c["candidates"][0]["content"]["parts"][0]["text"] for c in chunks), text)
        self.assertEqual(chunks[-1]["candidates"][0]["finishReason"], "STOP")

    def test_imagen_veo_and_query_key_redacted(self):
        st, _, d = call("POST", self.b + "/gemini/v1beta/models/imagen-4.0-fast-generate-001:predict?key=" + GEM,
                        {"instances": [{"prompt": "x"}], "parameters": {"sampleCount": 2}})
        self.assertEqual(st, 200)
        self.assertEqual(len(d["predictions"]), 2)
        self.assertEqual(base64.b64decode(d["predictions"][0]["bytesBase64Encoded"])[:4], b"\x89PNG")
        rec = self.fp.last("gemini")
        self.assertEqual(rec["query"]["key"], ["[redacted]"])
        self.assertTrue(self.fp.has_auth("gemini", GEM))
        st, _, op = call("POST", self.b + "/gemini/v1beta/models/veo-3.1-fast-generate-preview:predictLongRunning",
                         {"instances": [{"prompt": "waves"}]}, self.H)
        name = op["name"]
        self.assertIn("/operations/", name)
        st, _, d = call("GET", self.b + "/gemini/v1beta/" + name, headers=self.H)
        self.assertFalse(d["done"])
        st, _, d = call("GET", self.b + "/gemini/v1beta/" + name, headers=self.H)
        self.assertTrue(d["done"])
        uri = d["response"]["generateVideoResponse"]["generatedSamples"][0]["video"]["uri"]
        self.assertTrue(uri.startswith(self.b + "/gemini/v1beta/files/"))
        st, _, mp4 = call("GET", uri, headers=self.H, raw=True)
        self.assertEqual((st, mp4[4:8]), (200, b"ftyp"))

    def test_models_and_openai_door(self):
        st, _, d = call("GET", self.b + "/gemini/v1beta/models", headers=self.H)
        self.assertIn("models/gemini-2.5-flash", [m["name"] for m in d["models"]])
        st, _, d = call("GET", self.b + "/gemini/v1beta/openai/models", headers=bearer(GEM))
        self.assertIn("gemini-2.5-flash", [m["id"] for m in d["data"]])
        st, _, d = call("POST", self.b + "/gemini/v1beta/openai/chat/completions",
                        {"model": "gemini-2.5-flash-lite", "messages": [{"role": "user", "content": "door"}]}, bearer(GEM))
        self.assertEqual(st, 200)


class OllamaTests(Base):
    def test_tags_chat_stream_generate_and_v1(self):
        st, _, d = call("GET", self.b + "/ollama/api/tags")
        self.assertEqual([m["name"] for m in d["models"]], fpm.OLLAMA_MODELS)
        st, hd, raw = call("POST", self.b + "/ollama/api/chat",
                           {"model": "llama3.2:latest", "messages": [{"role": "user", "content": "local llama"}]}, raw=True)
        self.assertEqual(st, 200)
        self.assertIn("ndjson", hd["Content-Type"])
        lines = [json.loads(x) for x in raw.decode().splitlines() if x.strip()]
        self.assertTrue(lines[-1]["done"] and not lines[0]["done"])
        streamed = "".join(x["message"]["content"] for x in lines)
        st, _, one = call("POST", self.b + "/ollama/api/chat",
                          {"model": "llama3.2:latest", "stream": False, "messages": [{"role": "user", "content": "local llama"}]})
        self.assertEqual(one["message"]["content"], streamed)
        st, _, g = call("POST", self.b + "/ollama/api/generate", {"model": "llama3.2", "prompt": "gen", "stream": False})
        self.assertIn("gen", g["response"])
        st, _, d = call("POST", self.b + "/ollama/api/chat", {"model": "nope", "messages": []})
        self.assertEqual((st, d["error"]), (404, "model 'nope' not found"))
        st, _, d = call("GET", self.b + "/ollama/v1/models")
        self.assertIn("qwen2.5-coder:7b", [m["id"] for m in d["data"]])
        st, _, d = call("POST", self.b + "/ollama/v1/chat/completions", {"model": "llama3.2:latest", "messages": [{"role": "user", "content": "v1"}]})
        self.assertEqual(st, 200)
        self.assertFalse(self.fp.has_auth("ollama"))


class ReplicateTests(Base):
    def test_create_poll_png_list(self):
        st, _, d = call("POST", self.b + "/replicate/v1/models/black-forest-labs/flux-schnell/predictions",
                        {"input": {"prompt": "a fox", "num_outputs": 2}}, bearer(REP))
        self.assertEqual((st, d["status"]), (201, "starting"))
        get = d["urls"]["get"]
        st, _, d = call("GET", get, headers=bearer(REP))
        self.assertEqual(d["status"], "processing")
        st, _, d = call("GET", get, headers=bearer(REP))
        self.assertEqual(d["status"], "succeeded")
        self.assertEqual(len(d["output"]), 2)
        st, _, png = call("GET", d["output"][0], raw=True)          # delivery URLs need no key, like replicate.delivery
        self.assertEqual((st, png[:4]), (200, b"\x89PNG"))
        self.assertTrue(d["output"][0].startswith("http://127.0.0.1:"))   # m70 save() fetches only https:// or loopback

    def test_video_with_prefer_wait_and_cancel(self):
        st, _, d = call("POST", self.b + "/replicate/v1/models/bytedance/seedance-2.0-mini/predictions",
                        {"input": {"prompt": "waves", "duration": 5}}, dict(bearer(REP), Prefer="wait=55"))
        self.assertEqual(d["status"], "succeeded")
        st, _, mp4 = call("GET", d["output"], raw=True)
        self.assertEqual(mp4[4:8], b"ftyp")
        self.assertEqual(mp4, fpm.MP4)
        st, _, d = call("POST", self.b + "/replicate/v1/predictions", {"version": "abc123", "input": {"prompt": "p"}}, bearer(REP))
        st, _, c = call("POST", d["urls"]["cancel"], {}, bearer(REP))
        self.assertEqual(c["status"], "canceled")
        st, _, d = call("GET", self.b + "/replicate/v1/predictions/nope", headers=bearer(REP))
        self.assertEqual((st, d["status"]), (404, 404))
        st, _, d = call("POST", self.b + "/replicate/v1/models/a/b/predictions", {"nope": 1}, bearer(REP))
        self.assertEqual(st, 422)


class FalTests(Base):
    H = {"Authorization": "Key " + FAL}

    def test_queue_image(self):
        st, _, d = call("POST", self.b + "/fal/fal-ai/flux/schnell", {"prompt": "a tree", "num_images": 1}, self.H)
        self.assertEqual((st, d["status"]), (200, "IN_QUEUE"))
        for k in ("status_url", "response_url"):     # m70 only follows job addresses on fal's own origin
            self.assertTrue(d[k].startswith(self.b + "/fal/"))
        st, _, r = call("GET", d["response_url"], headers=self.H)
        self.assertEqual(st, 400)                    # not done yet
        st, _, s = call("GET", d["status_url"], headers=self.H)
        self.assertIn(s["status"], ("IN_QUEUE", "IN_PROGRESS"))
        st, _, s = call("GET", d["status_url"], headers=self.H)
        self.assertEqual(s["status"], "COMPLETED")
        st, _, r = call("GET", d["response_url"], headers=self.H)
        st, _, png = call("GET", r["images"][0]["url"], raw=True)
        self.assertEqual(png[:4], b"\x89PNG")
        self.assertTrue(self.fp.has_auth("fal", FAL))

    def test_queue_video_and_cancel(self):
        st, _, d = call("POST", self.b + "/fal/fal-ai/kling-video/v2.1/master/text-to-video", {"prompt": "run", "duration": "5"}, self.H)
        for _ in range(2):
            call("GET", d["status_url"], headers=self.H)
        st, _, r = call("GET", d["response_url"], headers=self.H)
        self.assertEqual(r["video"]["content_type"], "video/mp4")
        st, _, mp4 = call("GET", r["video"]["url"], raw=True)
        self.assertEqual(mp4[4:8], b"ftyp")
        st, _, d = call("POST", self.b + "/fal/fal-ai/flux/schnell", {"prompt": "x"}, self.H)
        st, _, c = call("PUT", d["cancel_url"], {}, self.H)
        self.assertEqual(c["status"], "CANCELLATION_REQUESTED")
        st, _, s = call("GET", d["status_url"], headers=self.H)
        self.assertEqual(s["status"], "CANCELLED")


class VastTests(Base):
    def test_raw_rest(self):
        v = self.b + "/vast/api/v0"
        st, _, d = call("POST", v + "/bundles/", {"gpu_name": {"eq": "RTX 4090"}, "dph_total": {"lte": 1.0}}, bearer(VAST))
        self.assertEqual([o["id"] for o in d["offers"]], [9003, 9001])
        st, _, d = call("PUT", v + "/asks/9001/", {"image": "ubuntu", "label": "t"}, bearer(VAST))
        iid = d["new_contract"]
        self.assertTrue(d["success"])
        st, _, d = call("GET", v + "/instances/%d/" % iid, headers=bearer(VAST))
        self.assertEqual(d["instances"]["actual_status"], "loading")
        st, _, d = call("GET", v + "/instances/%d/" % iid, headers=bearer(VAST))
        self.assertEqual((d["instances"]["actual_status"], d["instances"]["ssh_port"]), ("running", 2222))
        st, _, d = call("DELETE", v + "/instances/%d/" % iid, {}, bearer(VAST))
        self.assertTrue(d["success"])
        st, _, d = call("GET", v + "/instances/", headers=bearer(VAST))
        self.assertEqual(d["instances"], [])
        st, _, d = call("PUT", v + "/asks/1/", {}, bearer(VAST))
        self.assertEqual((st, d["success"]), (400, False))

    def test_real_lp_vast_client(self):
        from lp.machine import vastapi
        c = vastapi.Vast(base=env_for(self.b)["LP_VAST_BASE"], key=VAST)
        self.assertEqual(c.credit(), 10.0)
        offers = c.search(gpu="4090")
        self.assertEqual([o["id"] for o in offers], [9001])          # the CN offer is dropped by the client
        iid = c.create(offers[0]["id"], "ubuntu:22.04", 40, "fake-test", "echo hi")
        c.attach_ssh(iid, "ssh-ed25519 AAAA test")
        self.assertEqual(c.instance(iid)["actual_status"], "loading")
        self.assertEqual(c.instance(iid)["actual_status"], "running")
        self.assertFalse(c.gone(iid))
        c.destroy(iid)
        self.assertTrue(c.gone(iid))
        self.assertTrue(self.fp.has_auth("vast", VAST))
        # a 429 is retried by the client (sleep patched out), a 401 is not
        self.fp.fail("vast", 429, retry_after=1, path="/bundles")
        with mock.patch("lp.machine.vastapi.time.sleep"):
            self.assertEqual(len(c.search(gpu="3090")), 1)
        self.fp.require_key("vast", "another-key-entirely")
        with self.assertRaises(vastapi.VastError) as cm:
            c.credit()
        self.assertIn("401", str(cm.exception))
        self.assertNotIn(VAST, str(cm.exception))


class LpOwnProvidersTests(Base):
    def test_list_remote_and_streamed_chat_through_real_lp_code(self):
        from lp import ownproviders
        base = fpm.own_endpoint(self.b, "openai")["base_url"]
        ids = ownproviders.list_remote(base, "bearer", OAI)
        self.assertIn("gpt-4o-mini", ids)
        ab = env_for(self.b)["ANTHROPIC_OPENAI_BASE_URL"]
        self.assertIn("claude-sonnet-4-5", ownproviders.list_remote(ab, "anthropic", ANT))
        got = []
        with mock.patch.object(ownproviders, "_where", return_value=(ab, "anthropic", "ANTHROPIC_API_KEY")), \
                mock.patch.object(ownproviders, "_key", return_value=ANT):
            r = ownproviders.chat([{"role": "user", "content": "own key stream"}], "own:anthropic/claude-sonnet-4-5", on_text=got.append)
        self.assertIn("own key stream", r["message"]["content"])
        self.assertEqual("".join(got), r["message"]["content"])
        self.assertEqual(r["charged_usd"], 0.0)
        rec = self.fp.last("anthropic")
        self.assertEqual(rec["headers"]["x-api-key"], "[redacted]")
        self.assertTrue(rec["body"]["stream"])
        # a provider error surfaces as LpError without the key
        self.fp.fail("openai", 500)
        with self.assertRaises(Exception) as cm:
            ownproviders.list_remote(base, "bearer", OAI)
        self.assertIn("500", str(cm.exception))
        self.assertNotIn(OAI, str(cm.exception))


class FailureTests(Base):
    CHAT = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "x"}]}

    def test_429_retry_after_then_ok(self):
        self.fp.fail("openai", 429, retry_after=7)
        st, hd, d = call("POST", self.b + "/openai/v1/chat/completions", self.CHAT, bearer(OAI))
        self.assertEqual((st, hd.get("Retry-After"), d["error"]["code"]), (429, "7", "rate_limit_exceeded"))
        st, _, _ = call("POST", self.b + "/openai/v1/chat/completions", self.CHAT, bearer(OAI))
        self.assertEqual(st, 200)

    def test_500_times_and_shapes_per_provider(self):
        self.fp.fail("anthropic", 500, times=2)
        h = {"x-api-key": ANT, "anthropic-version": "2023-06-01"}
        body = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
        for _ in range(2):
            st, _, d = call("POST", self.b + "/anthropic/v1/messages", body, h)
            self.assertEqual((st, d["type"], d["error"]["type"]), (500, "error", "api_error"))
        self.assertEqual(call("POST", self.b + "/anthropic/v1/messages", body, h)[0], 200)
        shapes = {"gemini": lambda d: d["error"]["status"] == "RESOURCE_EXHAUSTED", "ollama": lambda d: isinstance(d["error"], str),
                  "replicate": lambda d: d["status"] == 429 and d["detail"], "fal": lambda d: d["detail"],
                  "vast": lambda d: d["success"] is False, "openrouter": lambda d: d["error"]["code"] == "rate_limit_exceeded",
                  "lmstudio": lambda d: d["error"]["message"]}
        for p, ok in shapes.items():
            self.fp.fail(p, 429, retry_after=3)
            st, hd, d = call("GET", self.b + "/%s/anything" % p, headers=bearer("k-123456789"))
            self.assertEqual((st, hd.get("Retry-After")), (429, "3"), p)
            self.assertTrue(ok(d), (p, d))

    def test_401_wrong_key_via_require_key(self):
        self.fp.require_key("replicate", REP)
        st, _, d = call("GET", self.b + "/replicate/v1/predictions/x", headers=bearer("r8_wrongwrongwrong"))
        self.assertEqual(st, 401)
        self.assertEqual(call("GET", self.b + "/replicate/v1/account", headers=bearer(REP))[0], 200)
        self.assertTrue(self.fp.has_auth("replicate", REP))
        self.assertTrue(self.fp.has_auth("replicate", "r8_wrongwrongwrong"))     # it was sent, even if refused
        self.assertFalse(self.fp.has_auth("replicate", "r8_never_sent"))
        self.fp.fail("openai", 401)
        st, _, d = call("GET", self.b + "/openai/v1/models", headers=bearer(OAI))
        self.assertEqual((st, d["error"]["code"]), (401, "invalid_api_key"))

    def test_slow_path_filter_persistent_and_clear(self):
        self.fp.slow("ollama", 0.3, path="/api/tags")
        t = time.time()
        self.assertEqual(call("GET", self.b + "/ollama/api/version")[0], 200)
        self.assertLess(time.time() - t, 0.25)
        t = time.time()
        self.assertEqual(call("GET", self.b + "/ollama/api/tags")[0], 200)
        self.assertGreaterEqual(time.time() - t, 0.3)
        self.fp.clear()
        self.fp.slow("ollama", 2.0)
        with self.assertRaises(Exception):          # a client timeout fires on a slow provider
            call("GET", self.b + "/ollama/api/tags", timeout=0.3)
        self.fp.clear()
        self.fp.fail("lmstudio", 503, times=None)
        for _ in range(3):
            self.assertEqual(call("GET", self.b + "/lmstudio/v1/models")[0], 503)
        self.fp.clear()
        self.assertEqual(call("GET", self.b + "/lmstudio/v1/models")[0], 200)
        with self.assertRaises(ValueError):
            self.fp.fail("nope", 500)


class RecordTests(Base):
    def test_credentials_never_in_records(self):
        call("GET", self.b + "/openai/v1/models", headers=bearer(OAI))
        call("POST", self.b + "/anthropic/v1/messages", {"model": "m", "max_tokens": 3, "messages": [{"role": "user", "content": "x"}]},
             {"x-api-key": ANT, "anthropic-version": "2023-06-01", "Authorization": "Bearer " + ANT})
        call("GET", self.b + "/gemini/v1beta/models?key=" + GEM)
        call("POST", self.b + "/fal/fal-ai/flux/schnell", {"prompt": "x"}, {"Authorization": "Key " + FAL})
        call("GET", self.b + "/vast/api/v0/users/current/?api_key=" + VAST)
        dump = json.dumps(self.fp.requests())
        for k in (OAI, ANT, GEM, FAL, VAST):
            self.assertNotIn(k, dump)
        self.assertNotIn("fake-fal-secret", dump)
        rec = self.fp.requests("openai")[0]
        self.assertEqual((rec["method"], rec["path"], rec["status"], rec["headers"]["authorization"]), ("GET", "/v1/models", 200, "[redacted]"))
        for p, k in (("openai", OAI), ("anthropic", ANT), ("gemini", GEM), ("fal", FAL), ("vast", VAST)):
            self.assertTrue(self.fp.has_auth(p), p)
            self.assertTrue(self.fp.has_auth(p, k), p)
        self.assertFalse(self.fp.has_auth("openai", ANT))
        self.assertFalse(self.fp.has_auth("replicate"))
        self.assertEqual(self.fp.requests("anthropic")[0]["body"]["max_tokens"], 3)
        self.fp.reset()
        self.assertEqual(self.fp.requests(), [])
        self.assertFalse(self.fp.has_auth("openai"))

    def test_unknown_prefix_and_control_door(self):
        st, _, d = call("GET", self.b + "/nope/v1")
        self.assertEqual(st, 404)
        st, _, d = call("GET", self.b + "/_fake/health")
        self.assertTrue(d["ok"])
        st, _, d = call("POST", self.b + "/_fake/fail", {"provider": "openai", "status": 500, "times": 1})
        self.assertEqual(st, 200)
        self.assertEqual(call("GET", self.b + "/openai/v1/models", headers=bearer(OAI))[0], 500)
        st, _, d = call("POST", self.b + "/_fake/fail", {"provider": "zzz", "status": 500})
        self.assertEqual(st, 400)
        st, _, d = call("GET", self.b + "/_fake/requests")
        self.assertEqual(d["requests"][-1]["status"], 500)
        self.assertNotIn(OAI, json.dumps(d))
        call("POST", self.b + "/_fake/reset", {})
        self.assertEqual(self.fp.requests(), [])

    def test_concurrent_requests(self):
        import threading
        errs = []

        def one(i):
            try:
                st, _, d = call("POST", self.b + "/openai/v1/chat/completions",
                                {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "n%d" % i}]}, bearer(OAI))
                assert st == 200 and ("n%d" % i) in d["choices"][0]["message"]["content"]
            except Exception as e:      # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=one, args=(i,)) for i in range(16)]
        [t.start() for t in ts]
        [t.join(10) for t in ts]
        self.assertEqual(errs, [])
        self.assertEqual(len(self.fp.requests("openai")), 16)


class StandaloneE2E(unittest.TestCase):
    """The real command: `python -m tests.fakes.fake_providers --port 0` as its own process, driven over HTTP."""

    def test_module_server(self):
        p = subprocess.Popen([sys.executable, "-m", "tests.fakes.fake_providers", "--port", "0", "--polls", "1"], cwd=ROOT,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            line = p.stdout.readline()
            info = json.loads(line)
            b, env = info["base"], info["env"]
            self.assertTrue(b.startswith("http://127.0.0.1:"))
            self.assertEqual(env["OPENAI_BASE_URL"], b + "/openai/v1")
            st, _, d = call("GET", b + "/_fake/health")
            self.assertEqual(st, 200)
            st, _, raw = call("POST", env["OPENAI_BASE_URL"] + "/chat/completions",
                              {"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "e2e"}]},
                              bearer(env["OPENAI_API_KEY"]), raw=True)
            self.assertEqual((st, sse_events(raw)[-1][1]), (200, "[DONE]"))
            st, _, d = call("POST", env["LP_OWN_BASE_REPLICATE"] + "/models/a/b/predictions", {"input": {"prompt": "x"}},
                            bearer(env["REPLICATE_API_TOKEN"]))
            st, _, d = call("GET", d["urls"]["get"], headers=bearer(env["REPLICATE_API_TOKEN"]))
            self.assertEqual(d["status"], "succeeded")             # --polls 1
            st, _, d = call("GET", b + "/_fake/requests")
            self.assertEqual(len(d["requests"]), 3)
            self.assertNotIn(env["OPENAI_API_KEY"], json.dumps(d))
        finally:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(5)
            p.stdout.close()
            p.stderr.close()
        self.assertIsNotNone(p.returncode)


if __name__ == "__main__":
    unittest.main()
