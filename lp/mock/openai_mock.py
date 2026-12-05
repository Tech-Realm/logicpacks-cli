"""OpenAI mock: models, chat completions (incl. stream + tool calls), responses, embeddings, images, files.

Deterministic: the same input gives the same output, so tests can assert on it. Stored objects (stored completions,
responses, files) persist in the mock's sqlite like everything else."""
import base64
import hashlib
import json
import math
import re
import struct
import time
import zlib

from .store import new_id

NS = "openai"
MODELS = ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini", "text-embedding-3-small", "text-embedding-3-large",
          "gpt-image-1", "dall-e-3"]


def _err(code, msg, etype="invalid_request_error", param=None, ecode=None):
    return code, {"error": {"message": msg, "type": etype, "param": param, "code": ecode}}


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def reply_for(messages, model):
    last = ""
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") in ("user", "tool"):
            last = _text_of(m.get("content"))
            break
    last = re.sub(r"\s+", " ", last).strip()
    h = hashlib.sha256(("%s|%s" % (model, last)).encode()).hexdigest()[:8]
    return "Mock reply (%s, LogicPacks local mock %s): %s" % (model, h, (last[:160] + ("..." if len(last) > 160 else "")) or "ok")


def _arg_for(schema, name):
    t = (schema or {}).get("type")
    if (schema or {}).get("enum"):
        return schema["enum"][0]
    if t in ("integer", "number"):
        return 1
    if t == "boolean":
        return True
    if t == "array":
        return []
    if t == "object":
        return {k: _arg_for(v, k) for k, v in ((schema or {}).get("properties") or {}).items() if k in ((schema or {}).get("required") or [])}
    return "demo-%s" % name


def png(w=64, h=64, rgb=(91, 108, 255)):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def embed(text, dims):
    out = []
    i = 0
    while len(out) < dims:
        d = hashlib.sha256(("%d|%s" % (i, text)).encode()).digest()
        out += [(b - 127.5) / 127.5 for b in d]
        i += 1
    v = out[:dims]
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [round(x / n, 6) for x in v]


class OpenAIMock:
    ns = NS
    hosts = ("api.openai.com",)

    def __init__(self, server):
        self.s = server
        self.st = server.store

    def auth(self, headers):
        h = headers.get("Authorization") or ""
        key = h[7:].strip() if h.lower().startswith("bearer ") else ""
        if re.match(r"^sk-lpmock-[A-Za-z0-9]+$", key):
            return None
        return _err(401, "Incorrect API key provided. This is the LogicPacks local OpenAI mock: it only accepts mock keys "
                         "(sk-lpmock-...) and never real ones.", ecode="invalid_api_key")

    def handle(self, method, path, query, body, headers):
        p = path.split("?")[0].rstrip("/")
        if p.startswith("/v1"):
            p = p[3:]
        tpl = "/v1" + re.sub(r"/(chatcmpl|resp|file|img)[-_][A-Za-z0-9_-]+", "/{id}", p)
        data = {}
        ctype = headers.get("Content-Type") or ""
        if body and "json" in ctype:
            try:
                data = json.loads(body)
            except ValueError:
                return _err(400, "We could not parse the JSON body of your request.") + (tpl,)
        if p in ("/models", "/models/") and method == "GET":
            return 200, {"object": "list", "data": [{"id": m, "object": "model", "created": 1700000000, "owned_by": "logicpacks-mock"} for m in MODELS]}, tpl
        if p.startswith("/models/") and method == "GET":
            return 200, {"id": p.split("/")[2], "object": "model", "created": 1700000000, "owned_by": "logicpacks-mock"}, tpl
        if p == "/chat/completions" and method == "POST":
            return self.chat(data) + (tpl,)
        if p == "/chat/completions" and method == "GET":
            items = self.st.list(NS, "chat_completions")
            return 200, {"object": "list", "data": items[:20], "has_more": len(items) > 20}, tpl
        if p.startswith("/chat/completions/") and method in ("GET", "DELETE"):
            o = self.st.get(NS, "chat_completions", p.split("/")[3])
            if not o:
                return _err(404, "No chat completion found with id %s." % p.split("/")[3]) + (tpl,)
            if method == "DELETE":
                self.st.delete(NS, "chat_completions", o["id"])
                return 200, {"object": "chat.completion.deleted", "id": o["id"], "deleted": True}, tpl
            return 200, o, tpl
        if p == "/responses" and method == "POST":
            return self.responses(data) + (tpl,)
        if p.startswith("/responses/") and method in ("GET", "DELETE"):
            o = self.st.get(NS, "responses", p.split("/")[2])
            if not o:
                return _err(404, "Response with id '%s' not found." % p.split("/")[2]) + (tpl,)
            if method == "DELETE":
                self.st.delete(NS, "responses", o["id"])
                return 200, {"id": o["id"], "object": "response.deleted", "deleted": True}, tpl
            return 200, o, tpl
        if p == "/embeddings" and method == "POST":
            inp = data.get("input")
            items = inp if isinstance(inp, list) else [inp]
            dims = int(data.get("dimensions") or (3072 if "large" in str(data.get("model")) else 1536))
            return 200, {"object": "list", "model": data.get("model") or "text-embedding-3-small",
                         "data": [{"object": "embedding", "index": i, "embedding": embed(str(t), dims)} for i, t in enumerate(items)],
                         "usage": {"prompt_tokens": sum(len(str(t).split()) for t in items), "total_tokens": sum(len(str(t).split()) for t in items)}}, tpl
        if p == "/images/generations" and method == "POST":
            n = max(1, min(4, int(data.get("n") or 1)))
            img = png()
            out = []
            for _ in range(n):
                if data.get("response_format") == "url":
                    fid = new_id("img_", 16)
                    self.st.put(NS, "images", {"id": fid, "b64": base64.b64encode(img).decode()})
                    out.append({"url": "%s/_lp/files/%s.png" % (self.s.base_url, fid), "revised_prompt": data.get("prompt")})
                else:
                    out.append({"b64_json": base64.b64encode(img).decode(), "revised_prompt": data.get("prompt")})
            return 200, {"created": int(time.time()), "data": out}, tpl
        if p == "/files" and method == "POST":
            return self.upload(body, ctype) + (tpl,)
        if p == "/files" and method == "GET":
            items = [{k: v for k, v in f.items() if k != "_content"} for f in self.st.list(NS, "files")]
            return 200, {"object": "list", "data": items, "has_more": False}, tpl
        if p.startswith("/files/"):
            parts = p.split("/")
            f = self.st.get(NS, "files", parts[2])
            if not f:
                return _err(404, "No such File object: %s" % parts[2]) + (tpl,)
            if method == "DELETE":
                self.st.delete(NS, "files", f["id"])
                return 200, {"id": f["id"], "object": "file", "deleted": True}, tpl
            if len(parts) > 3 and parts[3] == "content":
                return 200, base64.b64decode(f.get("_content") or ""), tpl
            return 200, {k: v for k, v in f.items() if k != "_content"}, tpl
        return _err(404, "Unrecognized request URL (%s: %s). The LogicPacks OpenAI mock supports models, chat/completions, "
                         "responses, embeddings, images/generations and files." % (method, "/v1" + p)) + (tpl,)

    # ---------------------------------------------------------------- chat
    def chat(self, d):
        model = d.get("model") or "gpt-4o-mini"
        msgs = d.get("messages") or []
        if not msgs:
            return _err(400, "'messages' is a required property", param="messages")
        tools = [t for t in d.get("tools") or [] if isinstance(t, dict) and t.get("type") == "function"]
        last_role = (msgs[-1] or {}).get("role") if isinstance(msgs[-1], dict) else None
        msg = {"role": "assistant", "content": None, "refusal": None}
        finish = "stop"
        if tools and d.get("tool_choice") != "none" and last_role == "user":
            fn = tools[0]["function"]
            if isinstance(d.get("tool_choice"), dict):
                want = (d["tool_choice"].get("function") or {}).get("name")
                fn = next((t["function"] for t in tools if t["function"].get("name") == want), fn)
            args = _arg_for(fn.get("parameters") or {"type": "object"}, fn.get("name"))
            msg["tool_calls"] = [{"id": "call_" + hashlib.sha256(json.dumps(msgs).encode()).hexdigest()[:20], "type": "function",
                                  "function": {"name": fn.get("name"), "arguments": json.dumps(args)}}]
            finish = "tool_calls"
        elif (d.get("response_format") or {}).get("type") in ("json_object", "json_schema"):
            sch = ((d["response_format"].get("json_schema") or {}).get("schema")) or {"type": "object"}
            msg["content"] = json.dumps(_arg_for(sch, "value") if sch.get("properties") else {"mock": True, "reply": reply_for(msgs, model)})
        else:
            msg["content"] = reply_for(msgs, model)
        ptoks = sum(len(_text_of(m.get("content")).split()) for m in msgs if isinstance(m, dict))
        ctoks = len((msg["content"] or "").split()) or 1
        cid = "chatcmpl-" + new_id("", 24)
        out = {"id": cid, "object": "chat.completion", "created": int(time.time()), "model": model, "system_fingerprint": "lpmock",
               "choices": [{"index": 0, "message": msg, "logprobs": None, "finish_reason": finish}],
               "usage": {"prompt_tokens": ptoks, "completion_tokens": ctoks, "total_tokens": ptoks + ctoks}}
        if d.get("store"):
            self.st.put(NS, "chat_completions", dict(out, metadata=d.get("metadata") or {}))
        if d.get("stream"):
            return 200, ("sse", self._chunks(out, bool((d.get("stream_options") or {}).get("include_usage"))))
        return 200, out

    def _chunks(self, out, usage):
        base = {"id": out["id"], "object": "chat.completion.chunk", "created": out["created"], "model": out["model"],
                "system_fingerprint": "lpmock"}
        msg = out["choices"][0]["message"]
        ev = [dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}])]
        if msg.get("tool_calls"):
            tc = msg["tool_calls"][0]
            ev.append(dict(base, choices=[{"index": 0, "delta": {"tool_calls": [dict(tc, index=0)]}, "finish_reason": None}]))
        else:
            words = (msg["content"] or "").split(" ")
            for i, w in enumerate(words):
                ev.append(dict(base, choices=[{"index": 0, "delta": {"content": w + (" " if i < len(words) - 1 else "")}, "finish_reason": None}]))
        ev.append(dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": out["choices"][0]["finish_reason"]}]))
        if usage:
            ev.append(dict(base, choices=[], usage=out["usage"]))
        return "".join("data: %s\n\n" % json.dumps(e) for e in ev) + "data: [DONE]\n\n"

    # ---------------------------------------------------------------- responses
    def responses(self, d):
        model = d.get("model") or "gpt-4o-mini"
        inp = d.get("input")
        msgs = [{"role": "user", "content": inp}] if isinstance(inp, str) else [m for m in (inp or []) if isinstance(m, dict)]
        prev = d.get("previous_response_id")
        if prev and not self.st.get(NS, "responses", prev):
            return _err(404, "Previous response with id '%s' not found." % prev, param="previous_response_id")
        text = reply_for(msgs, model)
        rid = "resp_" + new_id("", 24)
        out = {"id": rid, "object": "response", "created_at": int(time.time()), "status": "completed", "model": model,
               "previous_response_id": prev, "output": [{"type": "message", "id": "msg_" + rid[5:], "status": "completed", "role": "assistant",
                                                         "content": [{"type": "output_text", "text": text, "annotations": []}]}],
               "output_text": text, "usage": {"input_tokens": sum(len(_text_of(m.get("content")).split()) for m in msgs),
                                              "output_tokens": len(text.split()), "total_tokens": 0}}
        out["usage"]["total_tokens"] = out["usage"]["input_tokens"] + out["usage"]["output_tokens"]
        if d.get("store", True):
            self.st.put(NS, "responses", out)
        return 200, out

    def upload(self, body, ctype):
        m = re.search(r"boundary=([^;]+)", ctype or "")
        if not m:
            return _err(400, "files need multipart/form-data")
        content, fname, purpose = b"", "upload", "assistants"
        for part in body.split(b"--" + m.group(1).strip('"').encode()):
            head, _, val = part.partition(b"\r\n\r\n")
            val = val.rsplit(b"\r\n", 1)[0]
            if b'name="file"' in head:
                content = val
                fm = re.search(rb'filename="([^"]*)"', head)
                fname = fm.group(1).decode("utf-8", "replace") if fm else fname
            elif b'name="purpose"' in head:
                purpose = val.decode("utf-8", "replace")
        f = {"id": "file-" + new_id("", 24), "object": "file", "bytes": len(content), "created_at": int(time.time()),
             "filename": fname, "purpose": purpose, "status": "processed", "_content": base64.b64encode(content).decode()}
        self.st.put(NS, "files", f)
        return 200, {k: v for k, v in f.items() if k != "_content"}

    def seed(self, data):
        return 0

    def tick(self):
        return 0
