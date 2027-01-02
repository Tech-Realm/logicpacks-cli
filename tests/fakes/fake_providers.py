"""Fake AI / media / GPU provider servers for offline tests (stdlib only, loopback only, no real key ever needed).

One threaded HTTP server on 127.0.0.1 answers, under a path prefix per provider, the calls lp / lpws / m70 make:

    /openai      /v1/models, /v1/chat/completions (incl. SSE stream + tool calls), /v1/images/generations, the rest of
                 lp/mock/openai_mock.py (responses, embeddings, files), which is reused by import
    /anthropic   /v1/messages (incl. SSE stream, tool_use), /v1/messages/count_tokens, /v1/models,
                 /v1/chat/completions (Anthropic's OpenAI-compatible door: lp/ownproviders.py and lpws use it)
    /openrouter  /api/v1/models, /api/v1/chat/completions (OpenAI-compatible)
    /gemini      /v1beta/models, /v1beta/models/<m>:generateContent (text or inline PNG), :streamGenerateContent,
                 :predict (Imagen), :predictLongRunning (Veo) + operation poll + file download,
                 /v1beta/openai/models and /v1beta/openai/chat/completions
    /ollama      /api/tags, /api/version, /api/chat (NDJSON stream by default), /api/generate, /v1/* OpenAI-compatible
    /lmstudio    /v1/models, /v1/chat/completions (OpenAI-compatible, no key)
    /replicate   /v1/models/<owner>/<name>/predictions, /v1/predictions (create), /v1/predictions/<id> (poll),
                 /v1/predictions/<id>/cancel, /v1/files; outputs are tiny real PNG / MP4 files under /files/
    /fal         POST /<model path> (queue submit), GET .../requests/<id>/status, GET .../requests/<id> (result)
    /vast        /api/v0/bundles/ (search), PUT /api/v0/asks/<offer>/ (create), /api/v0/instances/[<id>/] (show),
                 DELETE /api/v0/instances/<id>/ (destroy), /api/v0/instances/<id>/ssh/, /api/v0/users/current/

Use in a test:

    with FakeProviders() as fp:
        env = env_for(fp.base)                 # the base-URL overrides lp / lpws / m70 read, plus fake keys
        fp.fail("openai", 429, retry_after=2)  # the next openai call answers 429 with Retry-After: 2
        fp.slow("anthropic", 0.3)              # every anthropic call waits 0.3 s first
        ...
        fp.requests("openai")                  # what was asked; auth headers and ?key= are "[redacted]"
        fp.has_auth("openai")                  # True when a call carried a credential (has_auth(p, key) checks which)

Other processes (the Rust binaries in an end-to-end test) can drive it over HTTP: GET /_fake/health, GET /_fake/requests,
POST /_fake/fail {"provider", "status", "times", "retry_after", "delay", "path"}, POST /_fake/reset. Or run it alone:
`python -m tests.fakes.fake_providers --port 0` prints one JSON line {"base", "env"} and serves until killed.

Requests are deterministic (same input, same answer). Nothing here talks to the network beyond 127.0.0.1.
"""
import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lp.mock import openai_mock  # noqa: E402  (reused: chat, SSE chunks, images, responses, embeddings, files)
from lp.mock.store import Store  # noqa: E402

PROVIDERS = ("openai", "anthropic", "openrouter", "gemini", "ollama", "lmstudio", "replicate", "fal", "vast")
LOCAL = ("ollama", "lmstudio")          # local model servers: no key
REDACTED = "[redacted]"
AUTH_HEADERS = ("authorization", "x-api-key", "x-goog-api-key", "api-key", "proxy-authorization", "cookie")
AUTH_QUERY = ("key", "api_key")

# Fake keys env_for hands out: long enough for m70's good_key (8+ printable chars), and the OpenAI one is a mock key that
# lp/mock/openai_mock.py itself accepts too.
FAKE_KEYS = {
    "OPENAI_API_KEY": "sk-lpmock-fakeopenai0001",
    "ANTHROPIC_API_KEY": "sk-ant-fake-anthropic-0001",  # fake test value; lp-scan: allow
    "OPENROUTER_API_KEY": "sk-or-fake-openrouter-0001",  # fake test value; lp-scan: allow
    "GEMINI_API_KEY": "fake-gemini-key-0001",
    "REPLICATE_API_TOKEN": "r8_fakereplicate0001",  # fake test value; lp-scan: allow
    "FAL_KEY": "fake-fal-id:fake-fal-secret-0001",
    "VAST_API_KEY": "fake-vast-key-0001",
}

PNG = openai_mock.png(8, 8)
# A real 16x16, 1 s H.264 MP4 (1.5 KB; made once with ffmpeg, plays in any player and passes ffprobe).
MP4 = base64.b64decode(
    "AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAALybW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAA+gAAQAAAQAAAAAAAAAAAA"
    "AAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAkF0cmFrAAAAXHRraGQA"
    "AAADAAAAAAAAAAAAAAABAAAAAAAAA+gAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAABAAAAAQAA"
    "AAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAAPoAAAAAAABAAAAAAG5bWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAABAAAAAQABVxAAAAAAALWhk"
    "bHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABZG1pbmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZW"
    "YAAAAAAAAAAQAAAAx1cmwgAAAAAQAAASRzdGJsAAAAwHN0c2QAAAAAAAAAAQAAALBhdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAABAAEABI"
    "AAAASAAAAAAAAAABDExhdmMgbGlieDI2NAAAAAAAAAAAAAAAAAAAAAAAAAAAGP//AAAANmF2Y0MBZAAK/+EAGWdkAAqscgRewEQAAAMABAAAAw"
    "AIPEiWEYABAAZo6EOPLIv9+PgAAAAAEHBhc3AAAAABAAAAAQAAABRidHJ0AAAAAAAAFmAAAAAAAAAAGHN0dHMAAAAAAAAAAQAAAAEAAEAAAAAA"
    "HHN0c2MAAAAAAAAAAQAAAAEAAAABAAAAAQAAABRzdHN6AAAAAAAAAswAAAABAAAAFHN0Y28AAAAAAAAAAQAAAyIAAAA9dWR0YQAAADVtZXRhAA"
    "AAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAAhpbHN0AAAACGZyZWUAAALUbWRhdAAAAq8GBf//q9xF6b3m2Ui3lizYINkj"
    "7u94MjY0IC0gY29yZSAxNjUgcjMyMjIgYjM1NjA1YSAtIEguMjY0L01QRUctNCBBVkMgY29kZWMgLSBDb3B5bGVmdCAyMDAzLTIwMjUgLSBodH"
    "RwOi8vd3d3LnZpZGVvbGFuLm9yZy94MjY0Lmh0bWwgLSBvcHRpb25zOiBjYWJhYz0xIHJlZj0xNiBkZWJsb2NrPTE6MDowIGFuYWx5c2U9MHgz"
    "OjB4MTMzIG1lPXVtaCBzdWJtZT0xMCBwc3k9MSBwc3lfcmQ9MS4wMDowLjAwIG1peGVkX3JlZj0xIG1lX3JhbmdlPTI0IGNocm9tYV9tZT0xIH"
    "RyZWxsaXM9MiA4eDhkY3Q9MSBjcW09MCBkZWFkem9uZT0yMSwxMSBmYXN0X3Bza2lwPTEgY2hyb21hX3FwX29mZnNldD0tMiB0aHJlYWRzPTEg"
    "bG9va2FoZWFkX3RocmVhZHM9MSBzbGljZWRfdGhyZWFkcz0wIG5yPTAgZGVjaW1hdGU9MSBpbnRlcmxhY2VkPTAgYmx1cmF5X2NvbXBhdD0wIG"
    "NvbnN0cmFpbmVkX2ludHJhPTAgYmZyYW1lcz04IGJfcHlyYW1pZD0yIGJfYWRhcHQ9MiBiX2JpYXM9MCBkaXJlY3Q9MyB3ZWlnaHRiPTEgb3Bl"
    "bl9nb3A9MCB3ZWlnaHRwPTIga2V5aW50PTI1MCBrZXlpbnRfbWluPTEgc2NlbmVjdXQ9NDAgaW50cmFfcmVmcmVzaD0wIHJjX2xvb2thaGVhZD"
    "02MCByYz1jcmYgbWJ0cmVlPTEgY3JmPTIzLjAgcWNvbXA9MC42MCBxcG1pbj0wIHFwbWF4PTY5IHFwc3RlcD00IGlwX3JhdGlvPTEuNDAgYXE9"
    "MToxLjAwAIAAAAAVZYiBAAK//uzPfgUvByL8+xh0tW+B"
)

OPENAI_MODELS = list(openai_mock.MODELS)
ANTHROPIC_MODELS = ["claude-sonnet-4-5", "claude-haiku-4-5", "claude-opus-4-1"]
OPENROUTER_MODELS = ["openai/gpt-4o-mini", "anthropic/claude-sonnet-4.5", "google/gemini-2.5-flash", "meta-llama/llama-3.3-70b-instruct"]
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash-image", "imagen-4.0-fast-generate-001",
                 "veo-3.1-fast-generate-preview", "text-embedding-004"]
OLLAMA_MODELS = ["llama3.2:latest", "qwen2.5-coder:7b"]
LMSTUDIO_MODELS = ["qwen2.5-7b-instruct", "llama-3.2-3b-instruct"]
VAST_OFFERS = [
    {"id": 9001, "gpu_name": "RTX 4090", "num_gpus": 1, "gpu_ram": 24564, "dph_total": 0.35, "min_bid": 0.20, "geolocation": "Oslo, NO",
     "reliability2": 0.995, "inet_down": 900.0, "disk_space": 200.0, "cuda_max_good": 12.4, "verified": True, "rentable": True},
    {"id": 9002, "gpu_name": "RTX 3090", "num_gpus": 1, "gpu_ram": 24576, "dph_total": 0.18, "min_bid": 0.10, "geolocation": "Austin, US",
     "reliability2": 0.99, "inet_down": 600.0, "disk_space": 120.0, "cuda_max_good": 12.2, "verified": True, "rentable": True},
    {"id": 9003, "gpu_name": "RTX 4090", "num_gpus": 1, "gpu_ram": 24564, "dph_total": 0.29, "min_bid": 0.15, "geolocation": "Shenzhen, CN",
     "reliability2": 0.99, "inet_down": 800.0, "disk_space": 200.0, "cuda_max_good": 12.4, "verified": True, "rentable": True},
    {"id": 9004, "gpu_name": "H100 SXM", "num_gpus": 1, "gpu_ram": 81559, "dph_total": 2.10, "min_bid": 1.50, "geolocation": "Frankfurt, DE",
     "reliability2": 0.998, "inet_down": 2000.0, "disk_space": 500.0, "cuda_max_good": 12.6, "verified": True, "rentable": True},
]
VIDEO_HINTS = ("video", "seedance", "kling", "veo", "sora", "wan", "hunyuan", "ltx", "minimax")


# ------------------------------------------------------------------ base-URL overrides for lp / lpws / m70
def env_for(base, keys=True):
    """The environment that points lp, lpws and m70 at a FakeProviders server at `base` (http://127.0.0.1:<port>).

    lpws (src/local.rs providers()): OPENAI_BASE_URL, ANTHROPIC_OPENAI_BASE_URL, OPENROUTER_BASE_URL, GEMINI_OPENAI_BASE_URL
      (all OpenAI-compatible bases), OLLAMA_HOST (lpws adds /v1), LMSTUDIO_BASE_URL.
    m70 (src/own.rs base()): LP_OWN_BASE_OPENAI / _GOOGLE / _REPLICATE / _FAL replace web/own_models.json's bases.
    lp: LP_VAST_BASE (lp/machine/vastapi.py), OPENAI_BASE_URL (OpenAI SDK apps, lp/mock conventions). lp/ownproviders.py has
      fixed bases: point it here with own_endpoint() (a custom OpenAI-compatible endpoint record) instead.
    SDK conventions: ANTHROPIC_BASE_URL (anthropic SDK adds /v1/messages), REPLICATE_BASE_URL, GEMINI_BASE_URL.
    keys=True also sets a fake key per provider (FAKE_KEYS), so nothing falls back to a real key in the caller's env."""
    b = str(base).rstrip("/")
    env = {
        "OPENAI_BASE_URL": b + "/openai/v1",
        "ANTHROPIC_BASE_URL": b + "/anthropic",
        "ANTHROPIC_OPENAI_BASE_URL": b + "/anthropic/v1",
        "OPENROUTER_BASE_URL": b + "/openrouter/api/v1",
        "GEMINI_BASE_URL": b + "/gemini/v1beta",
        "GEMINI_OPENAI_BASE_URL": b + "/gemini/v1beta/openai",
        "OLLAMA_HOST": b + "/ollama",
        "LMSTUDIO_BASE_URL": b + "/lmstudio/v1",
        "REPLICATE_BASE_URL": b + "/replicate/v1",
        "FAL_QUEUE_BASE_URL": b + "/fal",
        "LP_OWN_BASE_OPENAI": b + "/openai/v1",
        "LP_OWN_BASE_GOOGLE": b + "/gemini/v1beta",
        "LP_OWN_BASE_REPLICATE": b + "/replicate/v1",
        "LP_OWN_BASE_FAL": b + "/fal",
        "LP_VAST_BASE": b + "/vast/api/v0",
    }
    if keys:
        env.update(FAKE_KEYS)
    return env


def ai_json(base, keys=True):
    """An lpws ~/.logicpacks/ws/ai.json ({"providers": [{"id", "base", "key"?, "models"?}], "off": []}) for this server."""
    b = str(base).rstrip("/")
    rows = [("openai", b + "/openai/v1", "OPENAI_API_KEY"), ("anthropic", b + "/anthropic/v1", "ANTHROPIC_API_KEY"),
            ("openrouter", b + "/openrouter/api/v1", "OPENROUTER_API_KEY"), ("gemini", b + "/gemini/v1beta/openai", "GEMINI_API_KEY"),
            ("ollama", b + "/ollama/v1", None), ("lmstudio", b + "/lmstudio/v1", None)]
    out = []
    for pid, pbase, kname in rows:
        e = {"id": pid, "base": pbase}
        if keys and kname:
            e["key"] = FAKE_KEYS[kname]
        out.append(e)
    return {"providers": out, "off": []}


def own_endpoint(base, provider="openai"):
    """A lp/ownproviders.py custom endpoint record (own_endpoints.json value) aimed at one OpenAI-compatible fake."""
    b = str(base).rstrip("/")
    bases = {"openai": b + "/openai/v1", "anthropic": b + "/anthropic/v1", "openrouter": b + "/openrouter/api/v1",
             "gemini": b + "/gemini/v1beta/openai", "ollama": b + "/ollama/v1", "lmstudio": b + "/lmstudio/v1"}
    models = {"openai": OPENAI_MODELS, "anthropic": ANTHROPIC_MODELS, "openrouter": OPENROUTER_MODELS,
              "gemini": GEMINI_MODELS, "ollama": OLLAMA_MODELS, "lmstudio": LMSTUDIO_MODELS}
    now = int(time.time())
    return {"base_url": bases[provider], "models": sorted(models[provider]), "added": now, "fetched": now}


# ------------------------------------------------------------------ small helpers
def _h(*parts):
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict):
                out.append(str(p.get("text") or ""))
            elif isinstance(p, str):
                out.append(p)
        return " ".join(out)
    return ""


def _last_user(messages):
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") in ("user", "tool"):
            return _text(m.get("content"))
    return ""


def _reply(provider, model, prompt):
    return openai_mock.reply_for([{"role": "user", "content": prompt}], "%s/%s" % (provider, model))


def _words(text):
    ws = text.split(" ")
    return [w + (" " if i < len(ws) - 1 else "") for i, w in enumerate(ws)]


def _is_video(model, inp=None):
    m = str(model or "").lower()
    return any(h in m for h in VIDEO_HINTS) or bool(inp and ("duration" in inp or "seconds" in inp))


def _tokens(text):
    return max(1, len(str(text).split()))


class Reply:
    """What a route answers: JSON, raw bytes, a stream of byte chunks (SSE / NDJSON), with status and headers."""

    def __init__(self, status=200, body=None, ctype=None, headers=None, stream=None):
        self.status, self.body, self.ctype, self.headers, self.stream = status, body, ctype, dict(headers or {}), stream


def _json(status, obj, headers=None):
    return Reply(status, obj, "application/json", headers)


def _sse(chunks):
    return Reply(200, None, "text/event-stream", {"Cache-Control": "no-cache"}, stream=chunks)


def _ndjson(objs):
    return Reply(200, None, "application/x-ndjson", None, stream=[(json.dumps(o) + "\n").encode() for o in objs])


# Each provider's own error shape, so clients' error parsing is exercised as against the real thing.
_ERR_TYPES = {401: ("authentication_error", "invalid_api_key", "UNAUTHENTICATED"),
              403: ("permission_error", "forbidden", "PERMISSION_DENIED"),
              404: ("not_found_error", "not_found", "NOT_FOUND"),
              429: ("rate_limit_error", "rate_limit_exceeded", "RESOURCE_EXHAUSTED"),
              500: ("api_error", "server_error", "INTERNAL"),
              503: ("overloaded_error", "service_unavailable", "UNAVAILABLE")}


def provider_error(provider, status, msg=None, retry_after=None):
    t = _ERR_TYPES.get(status, ("api_error", "error", "UNKNOWN"))
    msg = msg or "fake %s: HTTP %d (a configured failure of the LogicPacks fake provider server)" % (provider, status)
    if provider == "anthropic":
        body = {"type": "error", "error": {"type": t[0], "message": msg}}
    elif provider == "gemini":
        body = {"error": {"code": status, "message": msg, "status": t[2]}}
    elif provider == "ollama":
        body = {"error": msg}
    elif provider == "replicate":
        body = {"title": t[1].replace("_", " ").title(), "detail": msg, "status": status}
    elif provider == "fal":
        body = {"detail": msg}
    elif provider == "vast":
        body = {"success": False, "error": t[1], "msg": msg}
    else:
        body = {"error": {"message": msg, "type": "invalid_request_error" if status < 500 else "server_error", "param": None, "code": t[1]}}
    headers = {}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
        if provider == "openai":
            headers["x-ratelimit-reset-requests"] = "%ss" % retry_after
    return _json(status, body, headers)


class _MockHost:
    """The two things lp/mock/openai_mock.OpenAIMock needs from its server: a store and a base URL."""

    def __init__(self, base_url):
        self.store = Store(":memory:")
        self.base_url = base_url


# ------------------------------------------------------------------ the server
class FakeProviders:
    """The fake provider server. start()/stop() or use it as a context manager."""

    def __init__(self, port=0, require_auth=True, polls_until_done=2):
        self.port = port
        self.require_auth = require_auth
        self.polls_until_done = polls_until_done      # GETs a Replicate / fal job / Veo op / Vast instance takes to finish
        self._lock = threading.RLock()
        self._records = []
        self._creds = {}         # provider -> [sha256 of each credential seen]; values themselves are never kept
        self._rules = []
        self._keys = {}          # provider -> the only key accepted (set via require_key), else any non-empty one
        self._jobs = {}          # replicate predictions / fal requests / gemini operations / vast instances by id
        self._files = {}         # id -> (bytes, content type)
        self._seq = 0
        self._httpd = None
        self._thread = None
        self._oai = {}

    # -------------------------------------------------------------- lifecycle
    def start(self):
        fp = self

        class H(_Handler):
            server_ref = fp
        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        for p in ("openai", "anthropic", "openrouter", "gemini", "ollama", "lmstudio"):
            self._oai[p] = openai_mock.OpenAIMock(_MockHost(self.base + "/" + p))
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, name="fake-providers",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        for m in self._oai.values():
            try:
                m.st.db.close()
            except Exception:
                pass
        self._oai = {}

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.stop()

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.port

    def url(self, provider, path=""):
        return "%s/%s%s" % (self.base, provider, path)

    def env(self, keys=True):
        return env_for(self.base, keys)

    # -------------------------------------------------------------- failures
    def fail(self, provider, status, times=1, retry_after=None, path=None, delay=0.0, message=None):
        """The next `times` calls to `provider` (whose path contains `path`, if given) answer `status` in the provider's own
        error shape. times=None: every call until clear(). retry_after adds a Retry-After header. delay waits first."""
        if provider not in PROVIDERS:
            raise ValueError("unknown provider %r" % provider)
        with self._lock:
            self._rules.append({"provider": provider, "status": int(status), "times": times, "retry_after": retry_after,
                                "path": path, "delay": float(delay or 0), "message": message})

    def slow(self, provider, seconds, times=None, path=None):
        """Calls to `provider` wait `seconds` before answering normally (times=None: until clear())."""
        if provider not in PROVIDERS:
            raise ValueError("unknown provider %r" % provider)
        with self._lock:
            self._rules.append({"provider": provider, "status": None, "times": times, "retry_after": None, "path": path,
                                "delay": float(seconds), "message": None})

    def clear(self):
        with self._lock:
            self._rules = []

    def require_key(self, provider, key):
        """Only this key opens `provider` (others get 401). None: any non-empty key again."""
        with self._lock:
            if key is None:
                self._keys.pop(provider, None)
            else:
                self._keys[provider] = _h(key)

    def reset(self):
        with self._lock:
            self._records, self._creds, self._rules, self._keys, self._jobs, self._files = [], {}, [], {}, {}, {}

    def _rule_for(self, provider, path):
        with self._lock:
            for r in self._rules:
                if r["provider"] != provider or (r["path"] and r["path"] not in path):
                    continue
                if r["times"] is not None:
                    r["times"] -= 1
                    if r["times"] <= 0:
                        self._rules.remove(r)
                return dict(r)
        return None

    # -------------------------------------------------------------- records
    def requests(self, provider=None):
        """Recorded requests (oldest first): provider, method, path, query, headers (names lower-cased), body, status.
        Credentials are "[redacted]" in headers and query; has_auth() checks them."""
        with self._lock:
            return [json.loads(json.dumps(r)) for r in self._records if provider is None or r["provider"] == provider]

    def last(self, provider=None):
        rs = self.requests(provider)
        return rs[-1] if rs else None

    def has_auth(self, provider, key=None):
        """True when some request to `provider` carried a credential (header or ?key=). With `key`: that exact key."""
        with self._lock:
            seen = self._creds.get(provider) or []
            return bool(seen) if key is None else _h(key) in seen

    def _record(self, rec, creds):
        with self._lock:
            self._records.append(rec)
            if creds:
                self._creds.setdefault(rec["provider"], []).extend(_h(c) for c in creds)

    # -------------------------------------------------------------- state
    def _new_id(self, prefix):
        with self._lock:
            self._seq += 1
            return "%s%s%04d" % (prefix, _h(prefix, self._seq, id(self))[:12], self._seq)

    def _add_file(self, data, ctype, ext):
        fid = self._new_id("f")
        with self._lock:
            self._files[fid] = (data, ctype)
        return "%s/files/%s.%s" % (self.base, fid, ext)

    def _job(self, jid):
        with self._lock:
            return self._jobs.get(jid)

    def _put_job(self, jid, job):
        with self._lock:
            self._jobs[jid] = job

    def _tick(self, jid):
        """One poll of a job: returns how many polls it has had (the caller decides its state from that)."""
        with self._lock:
            j = self._jobs.get(jid)
            if j is None:
                return None
            j["polls"] = j.get("polls", 0) + 1
            return j["polls"]

    # -------------------------------------------------------------- dispatch
    def handle(self, method, raw_path, headers, body):
        u = urllib.parse.urlsplit(raw_path)
        parts = u.path.split("/", 2)
        provider = parts[1] if len(parts) > 1 else ""
        rest = "/" + (parts[2] if len(parts) > 2 else "")
        query = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        if provider == "_fake":
            return self._control(method, rest, body), None
        if provider == "files":
            f = self._files.get(rest.strip("/").split(".")[0])
            return (Reply(200, f[0], f[1]) if f else _json(404, {"error": "no such file"})), None
        if provider not in PROVIDERS:
            return _json(404, {"error": "fake providers: unknown prefix /%s (one of %s)" % (provider, ", ".join(PROVIDERS))}), None
        creds = self._creds_of(provider, headers, query)
        data = None
        ctype = headers.get("Content-Type") or ""
        if body:
            try:
                data = json.loads(body) if ("json" in ctype or body[:1] in (b"{", b"[")) else None
            except ValueError:
                data = None
        rec = {"provider": provider, "method": method, "path": rest, "query": self._redact_query(query),
               "headers": self._redact_headers(headers), "body": data if data is not None else ({"bytes": len(body)} if body else None),
               "ts": time.time(), "status": None}
        rule = self._rule_for(provider, rest)
        if rule and rule["delay"]:
            time.sleep(rule["delay"])
        if rule and rule["status"]:
            rep = provider_error(provider, rule["status"], rule["message"], rule["retry_after"])
        elif self.require_auth and provider not in LOCAL and not self._auth_ok(provider, creds):
            rep = provider_error(provider, 401, "fake %s: missing or wrong API key" % provider)
        elif body and data is None and "json" in ctype:
            rep = provider_error(provider, 400, "fake %s: the body is not JSON" % provider)
        else:
            try:
                rep = getattr(self, "_" + provider)(method, rest, query, data if data is not None else {}, headers, body)
            except Exception as e:      # a bug in a fake must show as a 500, not a hung test
                rep = provider_error(provider, 500, "fake %s crashed: %s: %s" % (provider, type(e).__name__, e))
        rec["status"] = rep.status
        self._record(rec, creds)
        return rep, rec

    @staticmethod
    def _creds_of(provider, headers, query):
        out = []
        for name in AUTH_HEADERS[:5]:
            v = (headers.get(name) or "").strip()
            if v:
                for pre in ("bearer ", "key ", "token "):
                    if v.lower().startswith(pre):
                        v = v[len(pre):].strip()
                        break
                if v:
                    out.append(v)
        for q in AUTH_QUERY:
            for v in query.get(q) or []:
                if v.strip():
                    out.append(v.strip())
        return out

    def _auth_ok(self, provider, creds):
        if not creds:
            return False
        want = self._keys.get(provider)
        return want is None or any(_h(c) == want for c in creds)

    @staticmethod
    def _redact_headers(headers):
        return {k.lower(): (REDACTED if k.lower() in AUTH_HEADERS else v) for k, v in headers.items()}

    @staticmethod
    def _redact_query(query):
        return {k: ([REDACTED] * len(v) if k.lower() in AUTH_QUERY else v) for k, v in query.items()}

    def _control(self, method, rest, body):
        p = rest.rstrip("/")
        if p == "/health":
            return _json(200, {"ok": True, "providers": list(PROVIDERS), "base": self.base})
        if p == "/requests" and method == "GET":
            return _json(200, {"requests": self.requests()})
        if p == "/fail" and method == "POST":
            d = json.loads(body or b"{}")
            try:
                if d.get("status"):
                    self.fail(d["provider"], d["status"], d.get("times", 1), d.get("retry_after"), d.get("path"), d.get("delay", 0))
                else:
                    self.slow(d["provider"], d.get("delay", 0), d.get("times"), d.get("path"))
            except (KeyError, ValueError) as e:
                return _json(400, {"error": str(e)})
            return _json(200, {"ok": True})
        if p == "/reset" and method == "POST":
            self.reset()
            return _json(200, {"ok": True})
        return _json(404, {"error": "fake control: GET /_fake/health, GET /_fake/requests, POST /_fake/fail, POST /_fake/reset"})

    # -------------------------------------------------------------- OpenAI-compatible families
    def _openai_compat(self, provider, method, path, data, headers, body, models):
        """Through lp/mock/openai_mock.OpenAIMock, with this provider's own model list."""
        p = path.rstrip("/")
        if p.startswith("/v1"):
            p = p[3:]
        if p == "/models" and method == "GET":
            return _json(200, {"object": "list", "data": [{"id": m, "object": "model", "created": 1700000000, "owned_by": provider}
                                                          for m in models]})
        if p.startswith("/_lp/files/"):
            img = self._oai[provider].st.get(openai_mock.NS, "images", p.rsplit("/", 1)[1].split(".")[0])
            return Reply(200, base64.b64decode(img["b64"]), "image/png") if img else _json(404, {"error": "no such image"})
        mh = {"Content-Type": headers.get("Content-Type") or "application/json"}
        out = self._oai[provider].handle(method, "/v1" + p, {}, body, mh)
        status, obj = out[0], out[1]
        if isinstance(obj, tuple) and obj and obj[0] == "sse":
            return _sse([(ev + "\n\n").encode() for ev in obj[1].split("\n\n") if ev.strip()])
        if isinstance(obj, (bytes, bytearray)):
            return Reply(status, bytes(obj), "application/octet-stream")
        return _json(status, obj)

    def _openai(self, method, path, query, data, headers, body):
        return self._openai_compat("openai", method, path, data, headers, body, OPENAI_MODELS)

    def _openrouter(self, method, path, query, data, headers, body):
        p = path[4:] if path.startswith("/api/") else path
        if p.rstrip("/") in ("/v1/models", "/models") and method == "GET":
            return _json(200, {"data": [{"id": m, "name": m, "context_length": 128000, "pricing": {"prompt": "0.000001", "completion": "0.000002"}}
                                        for m in OPENROUTER_MODELS]})
        return self._openai_compat("openrouter", method, p, data, headers, body, OPENROUTER_MODELS)

    def _lmstudio(self, method, path, query, data, headers, body):
        return self._openai_compat("lmstudio", method, path, data, headers, body, LMSTUDIO_MODELS)

    # -------------------------------------------------------------- Anthropic
    def _anthropic(self, method, path, query, data, headers, body):
        p = path.rstrip("/")
        if p in ("/v1/models", "/models") and method == "GET":
            rows = [{"type": "model", "id": m, "display_name": m.replace("-", " ").title(), "created_at": "2025-09-29T00:00:00Z"}
                    for m in ANTHROPIC_MODELS]
            return _json(200, {"data": rows, "has_more": False, "first_id": rows[0]["id"], "last_id": rows[-1]["id"]})
        if p in ("/v1/chat/completions", "/chat/completions"):
            return self._openai_compat("anthropic", method, p, data, headers, body, ANTHROPIC_MODELS)
        if p == "/v1/messages/count_tokens" and method == "POST":
            return _json(200, {"input_tokens": sum(_tokens(_text(m.get("content"))) for m in data.get("messages") or [] if isinstance(m, dict))})
        if p != "/v1/messages" or method != "POST":
            return provider_error("anthropic", 404, "fake anthropic: no route %s %s" % (method, path))
        if not headers.get("anthropic-version"):
            return provider_error("anthropic", 400, "anthropic-version: header is required")
        msgs = data.get("messages") or []
        if not msgs or not data.get("max_tokens"):
            return provider_error("anthropic", 400, "messages and max_tokens are required")
        model = data.get("model") or ANTHROPIC_MODELS[0]
        prompt = _last_user(msgs)
        tools = [t for t in data.get("tools") or [] if isinstance(t, dict) and t.get("name")]
        mid = "msg_" + _h("anthropic", model, json.dumps(msgs, sort_keys=True))[:24]
        last_role = msgs[-1].get("role") if isinstance(msgs[-1], dict) else None
        tool_turn = bool(tools) and last_role == "user" and not any(
            isinstance(c, dict) and c.get("type") == "tool_result" for c in (msgs[-1].get("content") if isinstance(msgs[-1].get("content"), list) else []))
        if tool_turn:
            t = tools[0]
            block = {"type": "tool_use", "id": "toolu_" + mid[4:20], "name": t["name"],
                     "input": openai_mock._arg_for(t.get("input_schema") or {"type": "object"}, t["name"])}
            content, stop = [block], "tool_use"
        else:
            content, stop = [{"type": "text", "text": _reply("anthropic", model, prompt)}], "end_turn"
        itoks = sum(_tokens(_text(m.get("content"))) for m in msgs if isinstance(m, dict))
        otoks = _tokens(content[0].get("text") or json.dumps(content[0].get("input")))
        msg = {"id": mid, "type": "message", "role": "assistant", "model": model, "content": content, "stop_reason": stop,
               "stop_sequence": None, "usage": {"input_tokens": itoks, "output_tokens": otoks}}
        if not data.get("stream"):
            return _json(200, msg)

        def ev(name, obj):
            return ("event: %s\ndata: %s\n\n" % (name, json.dumps(obj))).encode()
        start = dict(msg, content=[], stop_reason=None, usage={"input_tokens": itoks, "output_tokens": 1})
        out = [ev("message_start", {"type": "message_start", "message": start}), ev("ping", {"type": "ping"})]
        if tool_turn:
            b0 = dict(content[0], input={})
            out.append(ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": b0}))
            out.append(ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                  "delta": {"type": "input_json_delta", "partial_json": json.dumps(content[0]["input"])}}))
        else:
            out.append(ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}))
            for w in _words(content[0]["text"]):
                out.append(ev("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": w}}))
        out.append(ev("content_block_stop", {"type": "content_block_stop", "index": 0}))
        out.append(ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                        "usage": {"output_tokens": otoks}}))
        out.append(ev("message_stop", {"type": "message_stop"}))
        return _sse(out)

    # -------------------------------------------------------------- Gemini
    def _gemini(self, method, path, query, data, headers, body):
        p = path.rstrip("/")
        m = re.match(r"^/(v1beta|v1)(/.*)?$", p)
        if not m:
            return provider_error("gemini", 404, "fake gemini: paths start with /v1beta")
        p = m.group(2) or ""
        if p.startswith("/openai"):
            return self._openai_compat("gemini", method, p[len("/openai"):], data, headers, body, GEMINI_MODELS)
        if p == "/models" and method == "GET":
            return _json(200, {"models": [{"name": "models/" + x, "displayName": x, "inputTokenLimit": 1048576,
                                           "supportedGenerationMethods": ["predict"] if "imagen" in x else ["predictLongRunning"] if "veo" in x
                                           else ["embedContent"] if "embedding" in x else ["generateContent", "countTokens"]}
                                          for x in GEMINI_MODELS]})
        mf = re.match(r"^/files/([A-Za-z0-9_-]+)(:download)?$", p)
        if mf and method == "GET":
            f = self._files.get(mf.group(1))
            return Reply(200, f[0], f[1]) if f else provider_error("gemini", 404, "file not found")
        mo = re.match(r"^/((?:models/[^/]+/)?operations/[A-Za-z0-9_-]+)$", p)
        if mo and method == "GET":
            return self._gemini_op(mo.group(1))
        mm = re.match(r"^/models/([^/:]+):(generateContent|streamGenerateContent|predict|predictLongRunning|countTokens)$", p)
        if not mm or method != "POST":
            return provider_error("gemini", 404, "fake gemini: no route %s %s" % (method, path))
        model, verb = mm.group(1), mm.group(2)
        if verb == "countTokens":
            return _json(200, {"totalTokens": sum(_tokens(pt.get("text") or "") for c in data.get("contents") or [] for pt in c.get("parts") or [])})
        if verb == "predict":
            prompt = ((data.get("instances") or [{}])[0] or {}).get("prompt") or ""
            n = int((data.get("parameters") or {}).get("sampleCount") or 1)
            return _json(200, {"predictions": [{"bytesBase64Encoded": base64.b64encode(PNG).decode(), "mimeType": "image/png",
                                                "prompt": prompt} for _ in range(max(1, min(4, n)))]})
        if verb == "predictLongRunning":
            oid = self._new_id("op")
            name = "models/%s/operations/%s" % (model, oid)
            self._put_job(name, {"kind": "veo", "model": model, "polls": 0})
            return _json(200, {"name": name})
        prompt = " ".join(pt.get("text") or "" for c in data.get("contents") or [] if isinstance(c, dict)
                          for pt in c.get("parts") or [] if isinstance(pt, dict)).strip()
        mods = [str(x).upper() for x in (data.get("generationConfig") or {}).get("responseModalities") or []]
        image = "IMAGE" in mods or "image" in model
        text = _reply("gemini", model, prompt)
        usage = {"promptTokenCount": _tokens(prompt), "candidatesTokenCount": _tokens(text), "totalTokenCount": _tokens(prompt) + _tokens(text)}
        if image:
            parts = [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}}]
            if "TEXT" in mods:
                parts.insert(0, {"text": text})
        else:
            parts = [{"text": text}]
        cand = {"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}
        full = {"candidates": [cand], "usageMetadata": usage, "modelVersion": model, "responseId": _h("gemini", model, prompt)[:20]}
        if verb == "generateContent":
            return _json(200, full)
        chunks = []
        if image:
            chunks.append(full)
        else:
            ws = _words(text)
            for i, w in enumerate(ws):
                c = {"candidates": [{"content": {"role": "model", "parts": [{"text": w}]}, "index": 0}], "modelVersion": model}
                if i == len(ws) - 1:
                    c["candidates"][0]["finishReason"] = "STOP"
                    c["usageMetadata"] = usage
                chunks.append(c)
        if (query.get("alt") or [""])[0] == "sse":
            return _sse([("data: %s\r\n\r\n" % json.dumps(c)).encode() for c in chunks])
        return _json(200, chunks)

    def _gemini_op(self, name):
        n = self._tick(name)
        if n is None:
            return provider_error("gemini", 404, "operation %s not found" % name)
        if n < self.polls_until_done:
            return _json(200, {"name": name, "done": False, "metadata": {"progress": int(100 * n / self.polls_until_done)}})
        url = self._add_file(MP4, "video/mp4", "mp4").replace("/files/", "/gemini/v1beta/files/").rsplit(".", 1)[0] + ":download?alt=media"
        return _json(200, {"name": name, "done": True, "response": {
            "@type": "type.googleapis.com/google.ai.generativelanguage.v1beta.PredictLongRunningResponse",
            "generateVideoResponse": {"generatedSamples": [{"video": {"uri": url}}]}}})

    # -------------------------------------------------------------- Ollama
    def _ollama(self, method, path, query, data, headers, body):
        p = path.rstrip("/")
        if p.startswith("/v1/") or p == "/v1":
            return self._openai_compat("ollama", method, p, data, headers, body, OLLAMA_MODELS)
        if p == "/api/version":
            return _json(200, {"version": "0.6.0-fake"})
        if p == "/api/tags" and method == "GET":
            return _json(200, {"models": [{"name": m, "model": m, "modified_at": "2025-12-01T00:00:00Z", "size": 2019393189,
                                           "digest": _h("ollama", m), "details": {"format": "gguf", "family": m.split(":")[0],
                                                                                  "parameter_size": "3B", "quantization_level": "Q4_K_M"}}
                                          for m in OLLAMA_MODELS]})
        if p in ("/api/chat", "/api/generate") and method == "POST":
            model = data.get("model") or OLLAMA_MODELS[0]
            if model not in OLLAMA_MODELS and model + ":latest" not in OLLAMA_MODELS:
                return Reply(404, {"error": "model '%s' not found" % model}, "application/json")
            chat = p == "/api/chat"
            prompt = _last_user(data.get("messages")) if chat else str(data.get("prompt") or "")
            text = _reply("ollama", model, prompt)
            stamp = "2025-12-31T00:00:00.000000Z"
            fin = {"model": model, "created_at": stamp, "done": True, "done_reason": "stop", "total_duration": 1000000,
                   "load_duration": 1000, "prompt_eval_count": _tokens(prompt), "eval_count": _tokens(text), "eval_duration": 900000}
            if data.get("stream", True) is False:
                one = dict(fin, message={"role": "assistant", "content": text}) if chat else dict(fin, response=text)
                return _json(200, one)
            objs = []
            for w in _words(text):
                objs.append({"model": model, "created_at": stamp, "done": False,
                             **({"message": {"role": "assistant", "content": w}} if chat else {"response": w})})
            objs.append(dict(fin, **({"message": {"role": "assistant", "content": ""}} if chat else {"response": ""})))
            return _ndjson(objs)
        return Reply(404, {"error": "fake ollama: no route %s %s" % (method, path)}, "application/json")

    # -------------------------------------------------------------- Replicate
    def _replicate(self, method, path, query, data, headers, body):
        p = path.rstrip("/")
        if p.startswith("/v1"):
            p = p[3:]
        mm = re.match(r"^/models/([^/]+/[^/]+)/predictions$", p)
        if (mm or p == "/predictions") and method == "POST":
            model = mm.group(1) if mm else str(data.get("version") or data.get("model") or "")
            if not model:
                return provider_error("replicate", 422, "version or model is required")
            inp = data.get("input")
            if not isinstance(inp, dict):
                return provider_error("replicate", 422, "input is required")
            pid = self._new_id("r")
            job = {"kind": "replicate", "model": model, "input": inp, "polls": 0, "created_at": "2025-12-31T00:00:00Z", "status": "starting"}
            self._put_job(pid, job)
            if "wait" in (headers.get("Prefer") or "") or self.polls_until_done <= 0:
                job["polls"] = self.polls_until_done
                return _json(201, self._replicate_view(pid, done=True))
            return _json(201, self._replicate_view(pid))
        mp = re.match(r"^/predictions/([A-Za-z0-9_-]+)(/cancel)?$", p)
        if mp:
            pid = mp.group(1)
            if not self._job(pid):
                return provider_error("replicate", 404, "prediction %s not found" % pid)
            if mp.group(2) and method == "POST":
                self._job(pid)["status"] = "canceled"
                return _json(200, self._replicate_view(pid))
            if method == "GET":
                n = self._tick(pid)
                return _json(200, self._replicate_view(pid, done=n >= self.polls_until_done))
        if p == "/files" and method == "POST":
            fid = self._new_id("file")
            return _json(201, {"id": fid, "name": "upload", "content_type": "application/octet-stream", "size": len(body or b""),
                               "urls": {"get": "%s/replicate/v1/files/%s" % (self.base, fid)}})
        if p == "/account" and method == "GET":
            return _json(200, {"type": "user", "username": "fake", "name": "Fake Replicate"})
        return provider_error("replicate", 404, "fake replicate: no route %s %s" % (method, path))

    def _replicate_view(self, pid, done=False):
        j = self._job(pid)
        st = j["status"]
        if st not in ("canceled", "failed", "succeeded"):
            st = "succeeded" if done else ("processing" if j["polls"] else "starting")
        out = None
        if st == "succeeded":
            if "output" not in j:
                if _is_video(j["model"], j["input"]):
                    j["output"] = self._add_file(MP4, "video/mp4", "mp4")
                else:
                    n = max(1, min(4, int(j["input"].get("num_outputs") or 1)))
                    j["output"] = [self._add_file(PNG, "image/png", "png") for _ in range(n)]
            out = j["output"]
        j["status"] = st
        get = "%s/replicate/v1/predictions/%s" % (self.base, pid)
        return {"id": pid, "model": j["model"], "version": j["model"], "input": j["input"], "status": st, "output": out,
                "error": None, "logs": "", "created_at": j["created_at"], "urls": {"get": get, "cancel": get + "/cancel"},
                "metrics": {"predict_time": 0.1} if st == "succeeded" else {}}

    # -------------------------------------------------------------- fal (queue)
    def _fal(self, method, path, query, data, headers, body):
        p = path.rstrip("/")
        mr = re.match(r"^/(.+?)/requests/([A-Za-z0-9_-]+)(/status|/cancel)?$", p)
        if mr:
            rid, tail = mr.group(2), mr.group(3)
            j = self._job(rid)
            if not j:
                return provider_error("fal", 404, "request %s not found" % rid)
            if tail == "/cancel" and method == "PUT":
                j["state"] = "CANCELLED"
                return _json(202, {"status": "CANCELLATION_REQUESTED"})
            if tail == "/status" and method == "GET":
                n = self._tick(rid)
                if j.get("state") == "CANCELLED":
                    return _json(200, {"status": "CANCELLED", "request_id": rid})
                if n >= self.polls_until_done:
                    j["state"] = "COMPLETED"
                    return _json(200, {"status": "COMPLETED", "request_id": rid, "response_url": j["response_url"],
                                       "logs": [], "metrics": {"inference_time": 0.1}})
                st = "IN_QUEUE" if n == 1 and self.polls_until_done > 2 else "IN_PROGRESS"
                return _json(202, {"status": st, "request_id": rid, "queue_position": 0, "response_url": j["response_url"]})
            if tail is None and method == "GET":
                if j.get("state") != "COMPLETED":
                    return provider_error("fal", 400, "Request is still in progress")
                if _is_video(j["model"], j["input"]):
                    return _json(200, {"video": {"url": self._add_file(MP4, "video/mp4", "mp4"), "content_type": "video/mp4",
                                                 "file_name": "output.mp4", "file_size": len(MP4)}, "seed": 42})
                n = max(1, min(4, int(j["input"].get("num_images") or 1)))
                return _json(200, {"images": [{"url": self._add_file(PNG, "image/png", "png"), "width": 8, "height": 8,
                                               "content_type": "image/png"} for _ in range(n)],
                                   "seed": 42, "prompt": j["input"].get("prompt"), "has_nsfw_concepts": [False] * n})
            return provider_error("fal", 405, "fake fal: %s not allowed on %s" % (method, path))
        if method != "POST" or not p.strip("/"):
            return provider_error("fal", 404, "fake fal: POST /<owner>/<model> submits a job")
        model = p.strip("/")
        if not data.get("prompt") and not data.get("image_url"):
            return provider_error("fal", 422, "prompt is required")
        rid = self._new_id("fal")
        app = "/".join(model.split("/")[:2])      # fal's job addresses use the app (owner/name), not the full model path
        root = "%s/fal/%s/requests/%s" % (self.base, app, rid)
        self._put_job(rid, {"kind": "fal", "model": model, "input": data, "polls": 0, "state": "IN_QUEUE", "response_url": root})
        return _json(200, {"request_id": rid, "status": "IN_QUEUE", "queue_position": 0, "status_url": root + "/status",
                           "response_url": root, "cancel_url": root + "/cancel"})

    # -------------------------------------------------------------- Vast
    def _vast(self, method, path, query, data, headers, body):
        p = path.rstrip("/")
        if p.startswith("/api/v0"):
            p = p[len("/api/v0"):]
        if p == "/users/current" and method == "GET":
            return _json(200, {"id": 4242, "username": "fake", "credit": 10.0, "balance": 0.0})
        if p == "/bundles" and method in ("POST", "PUT", "GET"):
            q = data or {}
            offers = [dict(o) for o in VAST_OFFERS]
            g = (q.get("gpu_name") or {}).get("eq")
            if g:
                offers = [o for o in offers if o["gpu_name"] == g]
            cap = (q.get("dph_total") or {}).get("lte")
            if cap is not None:
                offers = [o for o in offers if o["dph_total"] <= float(cap)]
            offers.sort(key=lambda o: o["dph_total"])
            return _json(200, {"offers": offers})
        ma = re.match(r"^/asks/(\d+)$", p)
        if ma and method == "PUT":
            offer = next((o for o in VAST_OFFERS if o["id"] == int(ma.group(1))), None)
            if not offer:
                return _json(400, {"success": False, "error": "invalid_args", "msg": "no such offer %s" % ma.group(1)})
            with self._lock:
                iid = 70000 + len([j for j in self._jobs.values() if j.get("kind") == "vast"]) + 1
            self._put_job("vast-%d" % iid, {"kind": "vast", "id": iid, "offer": offer, "polls": 0, "label": data.get("label"),
                                             "image": data.get("image"), "destroyed": False, "price": data.get("price")})
            return _json(200, {"success": True, "new_contract": iid})
        if p == "/instances" and method == "GET":
            rows = [self._vast_view(j, tick=False) for j in list(self._jobs.values()) if j.get("kind") == "vast" and not j["destroyed"]]
            return _json(200, {"instances": rows})
        mi = re.match(r"^/instances/(\d+)(/ssh)?$", p)
        if mi:
            j = self._job("vast-%s" % mi.group(1))
            if not j or j["destroyed"]:
                if method == "DELETE":
                    return _json(200, {"success": True, "msg": "already gone"})
                return _json(404, {"success": False, "error": "no_such_instance", "msg": "instance %s not found" % mi.group(1)})
            if mi.group(2) and method == "POST":
                j["ssh_key"] = bool(data.get("ssh_key"))
                return _json(200, {"success": True})
            if method == "GET":
                return _json(200, {"instances": self._vast_view(j, tick=True)})
            if method == "DELETE":
                j["destroyed"] = True
                return _json(200, {"success": True})
            if method == "PUT":
                j["state"] = data.get("state") or j.get("state")
                return _json(200, {"success": True})
        return _json(404, {"success": False, "error": "not_found", "msg": "fake vast: no route %s %s" % (method, path)})

    def _vast_view(self, j, tick):
        if tick:
            j["polls"] += 1
        running = j["polls"] >= self.polls_until_done
        o = j["offer"]
        return {"id": j["id"], "label": j["label"], "image_uuid": j["image"], "gpu_name": o["gpu_name"], "num_gpus": o["num_gpus"],
                "dph_total": j["price"] or o["dph_total"], "geolocation": o["geolocation"],
                "actual_status": "running" if running else "loading", "cur_state": "running" if running else "loading",
                "intended_status": "running", "ssh_host": "127.0.0.1" if running else None, "ssh_port": 2222 if running else None,
                "public_ipaddr": "127.0.0.1" if running else None, "ports": {"22/tcp": [{"HostPort": "2222"}]} if running else {}}


class _Handler(BaseHTTPRequestHandler):
    server_ref = None
    protocol_version = "HTTP/1.0"      # one request per connection; streams end when the connection closes

    def log_message(self, *a):
        pass

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n > 0 else b""
        headers = {k: v for k, v in self.headers.items()}
        # case-insensitive lookups for the fakes, original names in the record
        hv = _CI(headers)
        rep, _ = self.server_ref.handle(self.command, self.path, hv, body)
        try:
            self.send_response(rep.status)
            for k, v in rep.headers.items():
                self.send_header(k, v)
            if rep.stream is not None:
                self.send_header("Content-Type", rep.ctype or "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in rep.stream:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                return
            data = rep.body
            if not isinstance(data, (bytes, bytearray)):
                data = json.dumps(data).encode()
            self.send_header("Content-Type", rep.ctype or "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _go


class _CI(dict):
    """A dict of headers with case-insensitive get()."""

    def __init__(self, d):
        super().__init__(d)
        self._low = {k.lower(): v for k, v in d.items()}

    def get(self, k, default=None):
        return self._low.get(k.lower(), default)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="LogicPacks fake AI / media / GPU providers on 127.0.0.1 (for tests)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-auth", action="store_true", help="answer without a key too")
    ap.add_argument("--polls", type=int, default=2, help="polls a job takes to finish")
    a = ap.parse_args(argv)
    fp = FakeProviders(port=a.port, require_auth=not a.no_auth, polls_until_done=a.polls).start()
    print(json.dumps({"base": fp.base, "env": fp.env()}), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        fp.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
