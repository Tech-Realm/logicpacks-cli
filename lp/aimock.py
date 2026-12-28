"""An in-process stand-in for the LogicPacks AI gateway: no network, no key, nothing charged.

    from lp import aiapi, aimock
    aiapi.use_opener(aimock.Opener())        # every aiapi call now answers from here

Used by the SDK's mock mode (LOGICPACKS_MOCK=1), the example notebooks in CI and the tests. The answers have the gateway's shapes
(/models, /check, /chat/completions with streaming and tool calls, /images/generations, /videos, /uploads); the content is made up and says so.
"""
import base64
import io
import json
import re
import struct
import urllib.parse
import zlib

MOCK_BASE = "https://mock.logicpacks.invalid/ai/v1"

CHAT = [
    {"id": "gpt-oss-20b", "label": "Default", "kind": "chat", "vision": False, "unit": "tokens", "price_usd": {},
     "payg_usd": {"in": 0.17, "cached": 0.17, "out": 0.36, "per": "1M tokens"}},
    {"id": "mistral-5-nano", "label": "Smarter", "kind": "chat", "vision": True, "unit": "tokens", "price_usd": {},
     "payg_usd": {"in": 0.105, "cached": 0.0125, "out": 0.30, "per": "1M tokens"}},
]
CREDIT_CHAT = {"id": "mock-credit-chat", "label": "", "kind": "chat", "vision": False, "unit": "tokens", "price_usd": {"in": 1.2, "out": 4.8}}
MEDIA = [
    {"id": "mock-image-fast", "kind": "image", "unit": "image", "price_usd": {"1K": 0.02, "2K": 0.04}, "default_resolution": "1K"},
    {"id": "mock-video-lite", "kind": "video", "unit": "second", "price_usd": {"480p": 0.03, "720p": 0.06}, "default_resolution": "480p"},
]
OWN = {   # what a person's own key adds, per provider (mock): extra chat models and media models
    "openai": {"chat": ["gpt-5-mini", "gpt-4.1-mini"], "media": []},
    "openrouter": {"chat": ["deepseek/deepseek-v3.2", "qwen/qwen3.8-27b"], "media": []},
    "replicate": {"chat": [], "media": [("black-forest-labs/flux-schnell", "image"), ("bytedance/seedance-1-lite", "video")]},
}


def png(w=64, h=64, seed=0):
    """A small gradient PNG, made without any library."""
    rows = b"".join(b"\x00" + b"".join(bytes(((x * 4 + seed * 40) % 256, (y * 4 + seed * 90) % 256, (128 + seed * 60) % 256))
                                         for x in range(w)) for y in range(h))

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00\x00\x00\x08free"


class Response(io.BytesIO):
    def __init__(self, body, status=200, headers=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status, self.headers = status, dict(headers or {})

    def __iter__(self):
        return iter(self.getvalue().splitlines(True))


class Opener:
    """urlopen(request, timeout=...) for the mock gateway. State lives on the instance (own keys, video jobs, uploads)."""

    def __init__(self, balance_usd=4.2, own=None, no_plan=False, refuse=None):
        self.balance = balance_usd
        # no_plan: an account without the $1 plan, as the live gateway answered one (r2 bug, 29 Dec): /models still lists Default and
        # Smarter, /check names only the credit model it can use, and a call on Default or Smarter is 403 no_plan
        self.no_plan = no_plan
        self.refuse = dict(refuse or {})     # model id -> the gateway's refusal code for this account (e.g. "priority_model")
        self.own = dict(own or {})          # provider -> {"kind": "coding"|"media", "last4": "..."}
        self.jobs, self.uploads, self.n = {}, {}, 0
        self.calls = []

    # ---------------------------------------------------------- what the person's keys open
    def model_rows(self):
        rows = [dict(m, provider="logicpacks") for m in CHAT + MEDIA]
        if self.no_plan:
            rows.insert(len(CHAT), dict(CREDIT_CHAT, provider="logicpacks"))
        for prov, v in self.own.items():
            for mid in OWN.get(prov, {}).get("chat", []):
                rows.insert(0, {"id": mid, "kind": "chat", "unit": "your own key", "price_usd": {}, "provider": "own:" + prov})
            for mid, kind in OWN.get(prov, {}).get("media", []):
                rows.append({"id": mid, "kind": kind, "unit": "your own key", "price_usd": {}, "provider": "own:" + prov})
        return rows

    def __call__(self, req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        path = re.sub(r"^/ai", "", u.path)
        method = req.get_method()
        body = json.loads(req.data.decode()) if req.data and (req.get_header("Content-type") or "").startswith("application/json") else req.data
        self.calls.append((method, path))
        h = {"X-LP-Balance-USD": "%.6f" % self.balance}
        if path == "/v1/models":
            return Response({"object": "list", "data": [dict(m, object="model", owned_by=m["provider"]) for m in self.model_rows()]}, headers=h)
        if path == "/v1/check":
            d = {"ok": True, "valid": True, "enabled": True, "balance_usd": self.balance, "mock": True, "models": [m["id"] for m in self.model_rows()]}
            if self.no_plan:
                d.update(providers={"logicpacks": {"configured": True, "models": [CREDIT_CHAT["id"]] + [m["id"] for m in MEDIA]}}, market=None)
            return Response(d, headers=h)
        if path == "/v1/chat/completions":
            return self.chat(body, h)
        if path == "/v1/images/generations":
            self.n += 1
            own = self._own_model(body.get("model"))
            cost = 0 if own else 0.02
            self.balance -= cost
            return Response({"created": 0, "data": [{"b64_json": base64.b64encode(png(256, 256, self.n)).decode(),
                                                      "revised_prompt": "(mock) " + str(body.get("prompt"))}]},
                            headers=dict(h, **{"X-LP-Charged-USD": "%.6f" % cost}))
        if path == "/v1/videos" and method == "POST":
            self.n += 1
            vid = "vid_mock%04d" % self.n
            self.jobs[vid] = {"polls": 0, "model": body.get("model")}
            cost = 0 if self._own_model(body.get("model")) else 0.03 * int(body.get("seconds") or 5)
            self.balance -= cost
            return Response({"id": vid, "object": "video", "model": body.get("model"), "status": "queued"},
                            headers=dict(h, **{"X-LP-Charged-USD": "%.6f" % cost}))
        if path == "/v1/videos" and method == "GET":
            return Response({"object": "list", "data": [{"id": k, "status": "completed", "model": v["model"]} for k, v in self.jobs.items()]})
        m = re.match(r"^/v1/videos/([^/]+)(/content)?$", path)
        if m:
            j = self.jobs.get(m.group(1))
            if not j:
                return self._err(404, "not_found", "no such video")
            if m.group(2):
                return Response(MP4)
            j["polls"] += 1
            st = "completed" if j["polls"] >= 3 else "in_progress"
            out = {"id": m.group(1), "object": "video", "model": j["model"], "status": st, "progress": min(100, j["polls"] * 34)}
            if st == "completed":
                out["content_url"] = "%s/videos/%s/content" % (MOCK_BASE, m.group(1))
            return Response(out)
        if path == "/v1/uploads" and method == "POST":
            uid = "%032x" % (len(self.uploads) + 1)
            self.uploads[uid] = b""
            return Response({"id": uid, "part_max": 1500000, "expires_in": 3600})
        m = re.match(r"^/v1/uploads/([0-9a-f]{32})(/done)?$", path)
        if m:
            if m.group(2):
                return Response({"url": "https://mock.logicpacks.invalid/ai/v1/files/%s.png" % m.group(1), "type": "image/png",
                                 "bytes": len(self.uploads.get(m.group(1), b""))})
            self.uploads[m.group(1)] = self.uploads.get(m.group(1), b"") + (body or b"")
            return Response({"id": m.group(1), "received": len(self.uploads[m.group(1)])})
        if path.startswith("/v1/files/"):
            return Response(png(64, 64, 1))
        return self._err(404, "not_found", "no such endpoint (mock)")

    def _own_model(self, mid):
        return any(r["id"] == mid and str(r["provider"]).startswith("own:") for r in self.model_rows())

    def _err(self, code, kind, msg):
        import urllib.error
        return_body = io.BytesIO(json.dumps({"error": {"code": kind, "message": msg}}).encode())
        raise urllib.error.HTTPError("mock", code, msg, {}, return_body)

    # ---------------------------------------------------------- chat
    def chat(self, body, h):
        if self.no_plan and body.get("model") in [m["id"] for m in CHAT]:
            self._err(403, "no_plan", "Default and Smarter come with the $1 plan. Get it at logicpacks.io/access.")
        if body.get("model") in self.refuse:
            self._err(403, self.refuse[body["model"]], "Model not allowed: %s isn't on for this account." % body.get("model"))
        msgs = body.get("messages") or []
        last = msgs[-1] if msgs else {}
        tools = body.get("tools") or []
        msg = {"role": "assistant", "content": None}
        if tools and last.get("role") == "user":
            t = tools[0]["function"]
            text = _text(last)
            want = [x["function"] for x in tools if x["function"]["name"].lower() in text.lower().replace(" ", "_")]
            calls = []
            for i, f in enumerate(want or [t]):
                args, nums = {}, re.findall(r"-?\d+(?:\.\d+)?", text)
                for k, s in ((f.get("parameters") or {}).get("properties") or {}).items():
                    if s.get("type") in ("number", "integer"):
                        args[k] = (float(nums.pop(0)) if s.get("type") == "number" else int(float(nums.pop(0)))) if nums else 2
                    elif s.get("type") == "boolean":
                        args[k] = True
                    else:
                        words = re.findall(r"\b[A-Z][a-z]+\b", text)
                        args[k] = words[-1] if words else "example"
                calls.append({"id": "call_mock%d" % i, "type": "function", "function": {"name": f["name"], "arguments": json.dumps(args)}})
            msg["tool_calls"] = calls
        elif last.get("role") == "tool":
            got = [m.get("content") for m in msgs if m.get("role") == "tool"]
            msg["content"] = "(mock answer) The tools returned: %s." % "; ".join(str(g) for g in got[-3:])
        else:
            pics = sum(1 for p in (last.get("content") if isinstance(last.get("content"), list) else []) if p.get("type") == "image_url")
            files = [p["text"].split('"')[1] for p in (last.get("content") if isinstance(last.get("content"), list) else [])
                     if p.get("type") == "text" and p["text"].startswith("<file name=")]
            q = _text(last)[:120]
            msg["content"] = "(mock answer from %s) You asked: %s%s%s" % (
                body.get("model"), q, " I see %d picture%s." % (pics, "" if pics == 1 else "s") if pics else "",
                " I read %s." % ", ".join(files) if files else "")
        tin, tout = sum(len(_text(m)) for m in msgs) // 4 + 10, len(msg.get("content") or "x" * 40) // 4 + 5
        usage = {"prompt_tokens": tin, "completion_tokens": tout, "total_tokens": tin + tout}
        cost = 0 if self._own_model(body.get("model")) else round((tin * 0.105 + tout * 0.3) / 1e6, 6)
        self.balance -= cost
        h = dict(h, **{"X-LP-Charged-USD": "%.6f" % cost})
        if not body.get("stream"):
            return Response({"id": "chatcmpl-mock", "model": body.get("model"), "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                             "usage": usage}, headers=h)
        lines = []
        if msg.get("content"):
            for w in re.findall(r"\S+\s*", msg["content"]):
                lines.append({"choices": [{"index": 0, "delta": {"content": w}}]})
        for i, tc in enumerate(msg.get("tool_calls") or []):
            lines.append({"choices": [{"index": 0, "delta": {"tool_calls": [dict(tc, index=i)]}}]})
        lines.append({"choices": [], "usage": usage})
        raw = b"".join(b"data: " + json.dumps(x).encode() + b"\n\n" for x in lines) + b"data: [DONE]\n\n"
        return Response(raw, headers=h)


def _text(m):
    c = m.get("content")
    if isinstance(c, list):
        return " ".join(str(p.get("text") or "") for p in c if p.get("type") == "text")
    return str(c or "")
