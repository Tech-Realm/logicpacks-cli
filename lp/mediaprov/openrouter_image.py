"""Images from OpenRouter's image-output models on the person's own OpenRouter key (the same OPENROUTER_API_KEY they
already add for chat), called straight from their computer. No LogicPacks API in the path: works when it is down.

Contract (shared by every lp/mediaprov module, see lp/mediaprov/contract.py):
- PROVIDER: {"id", "label", "keys", "base"}. LP_MEDIAPROV_OPENROUTER_BASE (then OPENROUTER_BASE_URL, the base the chat
  side already honours) overrides the base, which includes /api/v1. The key only travels over https, or plain http to
  this computer (tests, a local proxy).
- MODELS: known image-capable models, id "own:openrouter/<openrouter model id>". Any other OpenRouter id passes through
  when it looks like one (PASSTHROUGH: "vendor/model" or "vendor/model:variant"); OpenRouter then says if it draws.
- generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=300)
  -> {"files": [{"bytes": ..., "mime": ...} or {"url": ..., "mime": ...}], "job": {...}}
- http(method, url, headers, body) -> (status, headers, bytes) can be injected; the default uses urllib and never
  follows a redirect on the keyed call (a redirect would carry the Authorization header to another host).
- Errors raise ProviderError with .code in CODES: 401 / 403 -> auth, 402 (and 429 after the retries) -> quota,
  moderation (403 with flagged reasons, content_filter, safety words) -> refused, 400 / 413 / 422 -> bad_input,
  404 "no endpoints" -> not_found, 408 / 504 / a slow answer -> timeout, unreachable -> network, the rest -> provider.
- The key never shows up in any output: results, job, error text and repr are scrubbed.

OpenRouter specifics:
- POST {base}/chat/completions {"model", "messages": [{"role": "user", "content": ...}], "modalities": ["image", "text"]}
  (image-only models such as FLUX take ["image"]); opts["ratio"] goes as image_config.aspect_ratio (Gemini image models
  read it; others ignore it). Input images (opts["image"] / opts["images"]: paths, bytes or https links, up to 4) go as
  image_url content parts, local files as data URLs.
- The answer carries the images in choices[0].message.images[] as {"type": "image_url", "image_url": {"url":
  "data:image/png;base64,..."}} (some models put them in message.content parts instead; both are read). Data URLs are
  decoded strictly (base64, size cap, must be an image); an https link is returned as a URL for the contract to fetch
  without the key.
- opts["n"] (1-4) makes that many calls (OpenRouter answers one image set per call). usage.cost is kept in job.cost.

Run it alone (the same result/error JSON as python -m lp.mediaprov):
    python -m lp.mediaprov.openrouter_image gen "a red fox" [--model ID] [--ratio 16:9] [--image PATH] [--n N]
                                                [--out-dir DIR] [--timeout S] [--json]
    python -m lp.mediaprov.openrouter_image list [--json]
"""
import base64
import binascii
import http.client as _httpclient
import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PROVIDER = {
    "id": "openrouter",
    "label": "OpenRouter",
    "keys": ["OPENROUTER_API_KEY"],
    "base": "https://openrouter.ai/api/v1",
}
BASE_ENV = "LP_MEDIAPROV_OPENROUTER_BASE"
CHAT_BASE_ENV = "OPENROUTER_BASE_URL"

_RATIOS = ["1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"]
_BOTH = ["image", "text"]
_IMAGE_ONLY = ["image"]

MODELS = [
    {"id": "own:openrouter/google/gemini-2.5-flash-image", "provider": "openrouter", "api": "openrouter",
     "model": "google/gemini-2.5-flash-image", "kind": "image", "label": "Gemini 2.5 Flash Image (OpenRouter)",
     "note": "fast, edits with input images, follows the ratio", "ratios": list(_RATIOS), "images": 4,
     "modalities": _BOTH},
    {"id": "own:openrouter/google/gemini-3-pro-image-preview", "provider": "openrouter", "api": "openrouter",
     "model": "google/gemini-3-pro-image-preview", "kind": "image", "label": "Gemini 3 Pro Image (OpenRouter)",
     "note": "best detail and text in images, slower", "ratios": list(_RATIOS), "images": 4, "modalities": _BOTH},
    {"id": "own:openrouter/openai/gpt-5-image", "provider": "openrouter", "api": "openrouter",
     "model": "openai/gpt-5-image", "kind": "image", "label": "GPT-5 Image (OpenRouter)",
     "note": "strong prompt following", "ratios": [], "images": 4, "modalities": _BOTH},
    {"id": "own:openrouter/openai/gpt-5-image-mini", "provider": "openrouter", "api": "openrouter",
     "model": "openai/gpt-5-image-mini", "kind": "image", "label": "GPT-5 Image Mini (OpenRouter)",
     "note": "cheaper GPT image", "ratios": [], "images": 4, "modalities": _BOTH},
    {"id": "own:openrouter/black-forest-labs/flux.2-pro", "provider": "openrouter", "api": "openrouter",
     "model": "black-forest-labs/flux.2-pro", "kind": "image", "label": "FLUX.2 Pro (OpenRouter)",
     "note": "photo-real, image only (no text answer)", "ratios": list(_RATIOS), "images": 4,
     "modalities": _IMAGE_ONLY},
    {"id": "own:openrouter/black-forest-labs/flux.2-flex", "provider": "openrouter", "api": "openrouter",
     "model": "black-forest-labs/flux.2-flex", "kind": "image", "label": "FLUX.2 Flex (OpenRouter)",
     "note": "typography and detail, image only", "ratios": list(_RATIOS), "images": 4, "modalities": _IMAGE_ONLY},
]
DEFAULT_MODEL = MODELS[0]["id"]

# Any other OpenRouter model id: "vendor/model" with an optional ":variant" (":free", ":beta" ...).
PASSTHROUGH = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._-]{0,127}(?::[a-z0-9._-]{1,32})?$")

CODES = ("auth", "quota", "refused", "bad_input", "timeout", "network", "provider", "not_found")
MIN_KEY_LEN = 8
MAX_IMAGE = 64 * 1024 * 1024          # one decoded image
MAX_ANSWER = 256 * 1024 * 1024        # one whole JSON answer
MAX_INPUTS = 4
_REFUSAL = re.compile(r"moderat|flagged|safety|unsafe|nsfw|content[ _-]?(policy|filter)|prohibited|inappropriate", re.I)


class ProviderError(Exception):
    """A failed call. .code is one of CODES; .status is the HTTP status when there was one."""

    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code, self.status, self.job = code, status, job
        self.message = message
        self.provider = PROVIDER["id"]

    def __repr__(self):
        return "ProviderError(%r, %r)" % (self.code, str(self))


# ------------------------------------------------------------------ small helpers
def _is_loopback(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def base(env=None):
    env = os.environ if env is None else env
    name = BASE_ENV if (env.get(BASE_ENV) or "").strip() else CHAT_BASE_ENV
    b = (env.get(name) or PROVIDER["base"]).strip().rstrip("/")
    p = urllib.parse.urlsplit(b)
    if p.scheme == "https" and p.hostname:
        return b
    if p.scheme == "http" and _is_loopback(p.hostname):
        return b
    raise ProviderError("bad_input", "%s must be an https address (plain http only to this computer), got %r"
                        % (name, b[:120]))


def find_model(model):
    """'google/gemini-2.5-flash-image', 'own:openrouter/...', 'openrouter/...' -> a MODELS entry, a passthrough entry
    for any id that looks like an OpenRouter id, or None."""
    m = str(model or "").strip()
    for p in ("own:", "openrouter/"):
        if m.startswith(p):
            m = m[len(p):]
    for e in MODELS:
        if m in (e["model"], e["id"]):
            return e
    if PASSTHROUGH.match(m) and not m.startswith("openrouter/"):
        return {"id": "own:openrouter/" + m, "provider": "openrouter", "api": "openrouter", "model": m, "kind": "image",
                "label": m + " (OpenRouter)", "note": "passthrough: not in the known list", "ratios": [],
                "images": MAX_INPUTS, "modalities": _BOTH, "passthrough": True}
    return None


def _secrets(key):
    if not isinstance(key, str) or not key.strip():
        return []
    k = key.strip()
    return sorted({k, key} - {""}, key=len, reverse=True)


def _scrub(text, key):
    s = "" if text is None else str(text)
    for k in _secrets(key):
        s = s.replace(k, "***")
        if len(k) >= 8:                                   # a cut-off key at the end of a message
            for n in range(len(k) - 1, 7, -1):
                if s.endswith(k[:n]):
                    s = s[:-n] + "***"
                    break
    return s


def _check_key(key):
    """-> the stripped key. A key that cannot travel in an HTTP header is refused before any call, without the key in
    the message (http.client would otherwise echo it in its ValueError)."""
    if isinstance(key, bytes):
        try:
            key = key.decode("ascii")
        except UnicodeDecodeError:
            raise ProviderError("auth", "the OpenRouter key has characters that are not plain ASCII; copy it again")
    if not isinstance(key, str) or not key.strip():
        raise ProviderError("auth", "no OpenRouter key: set OPENROUTER_API_KEY (or add it with lpc keys add openrouter)")
    key = key.strip()
    if any(not (0x21 <= ord(c) <= 0x7e) for c in key):
        raise ProviderError("auth", "the OpenRouter key has spaces, line breaks or characters that are not plain ASCII "
                            "(often from a wrapped paste); copy it again")
    if len(key) < MIN_KEY_LEN:
        raise ProviderError("auth", "the OpenRouter key is too short to be real; copy it again")
    return key


def _num(v, name, lo, hi, whole=True):
    if isinstance(v, bool) or v is None or v == "":
        raise ProviderError("bad_input", "%s must be a number from %s to %s (got %r)" % (name, lo, hi, v))
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        raise ProviderError("bad_input", "%s must be a number from %s to %s (got %r)" % (name, lo, hi, v))
    if x != x or x in (float("inf"), float("-inf")) or (whole and x != int(x)) or not lo <= x <= hi:
        raise ProviderError("bad_input", "%s must be a %s from %s to %s (got %r)"
                            % (name, "whole number" if whole else "number", lo, hi, v))
    return int(x) if whole else x


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None          # urllib raises HTTPError with the 3xx: the key is never resent elsewhere


def default_http(timeout):
    opener = urllib.request.build_opener(_NoRedirect)

    def http(method, url, headers, body):
        req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, dict(r.headers.items()), r.read(MAX_ANSWER + 1)
        except urllib.error.HTTPError as e:
            try:
                data = e.read(1 << 20)
            except Exception:
                data = b""
            finally:
                e.close()
            return e.code, dict((e.headers or {}).items()), data
    return http


def _call(http, url, headers, body, key):
    try:
        return http("POST", url, headers, body)
    except ProviderError:
        raise
    except (socket.timeout, TimeoutError):
        raise ProviderError("timeout", "OpenRouter did not answer in time")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise ProviderError("timeout", "OpenRouter did not answer in time")
        raise ProviderError("network", "cannot reach OpenRouter: %s" % _scrub(reason, key)[:200])
    except _httpclient.HTTPException as e:
        raise ProviderError("provider", "OpenRouter broke off the answer (%s)" % type(e).__name__)
    except OSError as e:
        raise ProviderError("network", "cannot reach OpenRouter: %s" % _scrub(getattr(e, "strerror", None) or e, key)[:200])
    except ValueError as e:   # http.client puts header values (the key) in these: never shown
        raise ProviderError("provider", "the request to OpenRouter could not be sent (%s); check the key and %s"
                            % (type(e).__name__, BASE_ENV))


# ------------------------------------------------------------------ errors
def _error_obj(data):
    """(message, metadata, code) from an OpenRouter error body (or a 200 with an "error" object)."""
    try:
        j = json.loads((data or b"").decode("utf-8", "replace")) if isinstance(data, (bytes, bytearray)) else data
    except ValueError:
        return (data or b"").decode("utf-8", "replace").strip()[:300], {}, None
    if isinstance(j, dict) and isinstance(j.get("error"), dict):
        e = j["error"]
        meta = e.get("metadata") if isinstance(e.get("metadata"), dict) else {}
        msg = e.get("message") if isinstance(e.get("message"), str) else json.dumps(e)[:300]
        raw = meta.get("raw")
        if isinstance(raw, str) and raw and raw not in msg:
            msg = "%s (%s)" % (msg, raw[:200])
        return msg[:400], meta, e.get("code")
    if isinstance(j, dict) and isinstance(j.get("error"), str):
        return j["error"][:300], {}, None
    return (json.dumps(j)[:300] if j is not None else ""), {}, None


def _is_moderation(msg, meta):
    return bool(meta.get("reasons") or meta.get("flagged_input")) or bool(_REFUSAL.search(msg or ""))


def map_status(status, data, key):
    msg, meta, _ = _error_obj(data)
    msg = _scrub(msg, key)
    tail = (": " + msg) if msg else ""
    if status == 403 and _is_moderation(msg, meta):
        return ProviderError("refused", "OpenRouter's moderation held the prompt back (HTTP 403)%s" % tail, status)
    if status in (401, 403):
        return ProviderError("auth", "OpenRouter did not accept the key (HTTP %d)%s. Check OPENROUTER_API_KEY."
                             % (status, tail), status)
    if status == 402:
        return ProviderError("quota", "the OpenRouter account is out of credit (HTTP 402)%s. Add credit at "
                             "openrouter.ai/settings/credits." % tail, status)
    if status == 429:
        return ProviderError("quota", "OpenRouter rate limit (HTTP 429)%s. Wait a little and try again." % tail, status)
    if status == 404:
        return ProviderError("not_found", "OpenRouter has no endpoint for this model (HTTP 404)%s" % tail, status)
    if status in (400, 413, 422):
        if _is_moderation(msg, meta):
            return ProviderError("refused", "OpenRouter refused the prompt (HTTP %d)%s" % (status, tail), status)
        return ProviderError("bad_input", "OpenRouter rejected the request (HTTP %d)%s" % (status, tail), status)
    if 300 <= status < 400:
        return ProviderError("provider", "OpenRouter answered with a redirect (HTTP %d); not followed so the key is not "
                             "sent elsewhere. Check %s." % (status, BASE_ENV), status)
    if status in (408, 504, 524):
        return ProviderError("timeout", "OpenRouter timed out (HTTP %d)" % status, status)
    return ProviderError("provider", "OpenRouter error (HTTP %d)%s" % (status, tail), status)


# ------------------------------------------------------------------ images in and out
def _sniff(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


_DATA_URL = re.compile(r"^data:(image/[a-z0-9.+-]+)?((?:;[a-z0-9-]+=[^;,]*)*)(;base64)?,", re.I)


def decode_data_url(url):
    """'data:image/png;base64,...' -> {"bytes", "mime"}. Raises ProviderError(provider) on anything broken."""
    m = _DATA_URL.match(url)
    if not m or not m.group(3):
        raise ProviderError("provider", "OpenRouter answered with an image that is not a base64 data URL")
    payload = re.sub(r"\s+", "", url[m.end():])
    if len(payload) > (MAX_IMAGE * 4) // 3 + 4:
        raise ProviderError("provider", "an OpenRouter image is bigger than %d MB" % (MAX_IMAGE // (1024 * 1024)))
    try:
        data = base64.b64decode(payload + "=" * (-len(payload) % 4), validate=True)
    except (binascii.Error, ValueError):
        raise ProviderError("provider", "OpenRouter answered with an image whose base64 is broken")
    if not data:
        raise ProviderError("provider", "OpenRouter answered with an empty image")
    sniffed = _sniff(data)
    declared = (m.group(1) or "").lower()
    if not sniffed and not declared:
        raise ProviderError("provider", "OpenRouter answered with data that is not an image")
    return {"bytes": data, "mime": sniffed or declared}


def _image_urls(message):
    """Every image URL in an assistant message (message.images[] first, then image parts of message.content)."""
    urls = []

    def take(item):
        if isinstance(item, str):
            urls.append(item)
        elif isinstance(item, dict):
            iu = item.get("image_url")
            if isinstance(iu, dict):
                iu = iu.get("url")
            if isinstance(iu, str):
                urls.append(iu)
            elif isinstance(item.get("url"), str) and item.get("type") in ("image_url", "image", "output_image"):
                urls.append(item["url"])
            elif isinstance(item.get("b64_json"), str):
                urls.append("data:image/png;base64," + item["b64_json"])

    imgs = message.get("images")
    if isinstance(imgs, list):
        for it in imgs:
            take(it)
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("image_url", "image", "output_image"):
                take(part)
    return urls


def _input_parts(opts):
    items = opts.get("images")
    if items is None:
        items = opts.get("image")
    if items is None or items == "" or items == []:
        return []
    if isinstance(items, (str, bytes, bytearray, dict)):
        items = [items]
    if len(items) > MAX_INPUTS:
        raise ProviderError("bad_input", "OpenRouter image models take at most %d input images (got %d)"
                            % (MAX_INPUTS, len(items)))
    parts = []
    for i, it in enumerate(items):
        if isinstance(it, dict):
            data, mime = it.get("bytes") or b"", it.get("mime")
        elif isinstance(it, (bytes, bytearray)):
            data, mime = bytes(it), None
        elif isinstance(it, str) and it.lower().startswith("https://"):
            parts.append({"type": "image_url", "image_url": {"url": it}})
            continue
        elif isinstance(it, str) and it.lower().startswith(("http://", "data:")):
            raise ProviderError("bad_input", "input image %d: give a file path or an https link" % (i + 1))
        else:
            path = os.path.expanduser(str(it))
            try:
                if os.path.getsize(path) > MAX_IMAGE:
                    raise ProviderError("bad_input", "input image %d is bigger than %d MB"
                                        % (i + 1, MAX_IMAGE // (1024 * 1024)))
                with open(path, "rb") as f:
                    data = f.read()
            except OSError as e:
                raise ProviderError("bad_input", "cannot read input image %s: %s" % (it, e.strerror or e))
            mime = None
        if not data:
            raise ProviderError("bad_input", "input image %d is empty" % (i + 1))
        mime = mime or _sniff(data)
        if not mime:
            raise ProviderError("bad_input", "input image %d is not a PNG, JPEG, WebP or GIF" % (i + 1))
        parts.append({"type": "image_url",
                      "image_url": {"url": "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))}})
    return parts


def _ratio(entry, r):
    if r is None or r == "":
        return None
    s = str(r).strip().lower().replace("x", ":")
    if s not in _RATIOS:
        raise ProviderError("bad_input", "OpenRouter image models take one of %s as the ratio (got %s)"
                            % (", ".join(_RATIOS), r))
    if entry.get("ratios") == [] and not entry.get("passthrough"):
        raise ProviderError("bad_input", "%s has no ratio option; leave --ratio out" % entry["id"])
    return s


def _retry_after(headers, default):
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    try:
        return max(0.0, min(float(h.get("retry-after", default)), 60.0))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ the call
def build_body(entry, prompt, opts):
    parts = _input_parts(opts)
    content = [{"type": "text", "text": prompt}] + parts if parts else prompt
    mods = opts.get("modalities")
    if mods is None or mods == "":
        mods = list(entry.get("modalities") or _BOTH)
    elif mods in ("image", ["image"]):
        mods = ["image"]
    elif mods in ("image,text", "text,image", ["image", "text"], ["text", "image"]):
        mods = ["image", "text"]
    else:
        raise ProviderError("bad_input", "modalities must be image or image,text (got %r)" % (mods,))
    body = {"model": entry["model"], "messages": [{"role": "user", "content": content}], "modalities": mods,
            "stream": False, "usage": {"include": True}}
    r = _ratio(entry, opts.get("ratio") or opts.get("aspect_ratio"))
    if r:
        body["image_config"] = {"aspect_ratio": r}
    if opts.get("seed") is not None and opts.get("seed") != "":
        body["seed"] = _num(opts["seed"], "seed", 0, 2 ** 32 - 1)
    return body


def _one(http, url, headers, payload, key, retries, deadline, sleep):
    attempt = 0
    while True:
        status, rh, data = _call(http, url, headers, payload, key)
        if status == 200:
            return data, attempt + 1
        if (status == 429 or status in (500, 502, 503)) and attempt < retries:
            wait = _retry_after(rh, 2.0 * (attempt + 1))
            if time.monotonic() + wait < deadline:
                attempt += 1
                sleep(wait)
                continue
        raise map_status(status, data or b"", key)


def _parse(data, key):
    if data is not None and len(data) > MAX_ANSWER:
        raise ProviderError("provider", "the OpenRouter answer is bigger than %d MB" % (MAX_ANSWER // (1024 * 1024)))
    try:
        j = json.loads((data or b"").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ProviderError("provider", "OpenRouter answered with something that is not JSON")
    if not isinstance(j, dict):
        raise ProviderError("provider", "OpenRouter answered with something that is not a JSON object")
    if j.get("error") is not None:                       # errors can come inside a 200
        msg, meta, code = _error_obj(j)
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = 502
        raise map_status(code if 300 <= code < 600 else 502, json.dumps({"error": j["error"]}).encode(), key)
    choices = j.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ProviderError("provider", "OpenRouter answered without choices")
    ch = choices[0]
    if isinstance(ch.get("error"), dict):
        msg, meta, code = _error_obj({"error": ch["error"]})
        msg = _scrub(msg, key)
        if _is_moderation(msg, meta):
            raise ProviderError("refused", "OpenRouter's model refused the prompt: %s" % msg)
        raise ProviderError("provider", "the model behind OpenRouter failed: %s" % msg)
    msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
    urls = _image_urls(msg)
    finish = str(ch.get("finish_reason") or ch.get("native_finish_reason") or "")
    text = msg.get("content") if isinstance(msg.get("content"), str) else ""
    if not urls:
        if finish.lower() in ("content_filter", "safety", "prohibited_content", "image_safety") or \
                _REFUSAL.search(msg.get("refusal") or "") or (text and _REFUSAL.search(text)):
            raise ProviderError("refused", "OpenRouter's model held the image back as unsafe; change the prompt")
        raise ProviderError("provider", "OpenRouter answered without an image%s; the model may not draw images "
                            "(pick one from: python -m lp.mediaprov.openrouter_image list)"
                            % ((": " + _scrub(text, key)[:160]) if text else ""))
    files = []
    for u in urls:
        if u.lower().startswith("data:"):
            files.append(decode_data_url(u))
        elif u.lower().startswith("https://"):
            files.append({"url": u, "mime": None})
        else:
            raise ProviderError("provider", "OpenRouter answered with an image link that is not https")
    usage = j.get("usage") if isinstance(j.get("usage"), dict) else {}
    cost = usage.get("cost")
    meta = {"id": j.get("id") if isinstance(j.get("id"), str) else None, "finish": finish or None,
            "cost": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
            "provider": j.get("provider") if isinstance(j.get("provider"), str) else None,
            "text": _scrub(text, key)[:300] or None}
    return files, meta


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=300):
    """One OpenRouter image generation (opts["n"] calls). See the module docstring for opts and the result shape.

    opts: ratio ("16:9"), image / images (input images: paths, bytes, {"bytes","mime"} or https links, up to 4),
    modalities ("image" or "image,text"; the model entry picks the default), seed, n (1-4), retries (429/5xx, default 1).
    """
    opts = dict(opts or {})
    entry = find_model(model)
    if entry is None:
        raise ProviderError("not_found", "unknown OpenRouter model %r: use one of %s, or any OpenRouter id like "
                            "vendor/model" % (str(model)[:80], ", ".join(e["model"] for e in MODELS)))
    key = _check_key(key)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError("bad_input", "the prompt is empty")
    prompt = prompt.strip()
    timeout = _num(timeout, "timeout", 1, 3600, whole=False)
    n = 1 if opts.get("n") in (None, "") else _num(opts.get("n"), "n", 1, 4)
    retries = 1 if opts.get("retries") in (None, "") else _num(opts.get("retries"), "retries", 0, 10)
    body = build_body(entry, prompt, opts)
    url = base() + "/chat/completions"
    payload = json.dumps(body).encode("utf-8")
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": "logicpacks-lpc", "HTTP-Referer": "https://logicpacks.io", "X-Title": "LogicPacks lpc"}
    http = http or default_http(timeout)
    deadline = time.monotonic() + timeout
    files, calls = [], []
    for i in range(n):
        if i and time.monotonic() >= deadline:
            if files:
                break                                    # keep what is done; job says how many calls ran
            raise ProviderError("timeout", "OpenRouter did not finish in time")
        try:
            data, attempts = _one(http, url, headers, payload, key, retries, deadline, sleep)
            got, meta = _parse(data, key)
        except ProviderError as e:
            if files:                                    # a later call failed: the first images still count
                calls.append({"error": e.code})
                break
            raise
        meta["attempts"] = attempts
        calls.append(meta)
        files.extend(got)
    costs = [c["cost"] for c in calls if isinstance(c.get("cost"), (int, float))]
    job = {"provider": "openrouter", "api": "openrouter", "model": entry["id"], "id": calls[0].get("id"),
           "calls": calls, "cost": round(sum(costs), 6) if costs else None, "passthrough": bool(entry.get("passthrough"))}
    return {"files": files, "job": json.loads(_scrub(json.dumps(job), key))}


# ------------------------------------------------------------------ run it alone
def _key_from_env_or_vault():
    v = os.environ.get("OPENROUTER_API_KEY")
    if isinstance(v, str) and v.strip():
        return v.strip()
    if os.environ.get("LP_MEDIAPROV_NO_VAULT"):
        return None
    try:
        from .registry import _vault_get
        return _vault_get("OPENROUTER_API_KEY")
    except Exception:
        return None


def main(argv=None):
    """python -m lp.mediaprov.openrouter_image gen|list ...; exit codes follow lp/lpc/out.py (via the contract)."""
    import argparse
    import tempfile
    from . import contract

    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv

    def fail(err):
        d = {"ok": False, "error": {"code": err.lpc_code, "message": err.message, "hint": err.hint},
             "exit_code": err.exit_code, "command": "media openrouter", "provider_code": err.code,
             "provider": err.provider, "model": err.model, "job": err.job}
        if as_json:
            sys.stdout.write(json.dumps(d) + "\n")
        else:
            sys.stderr.write("error: %s\nhint: %s\n" % (err.message, err.hint))
        return err.exit_code

    class P(argparse.ArgumentParser):
        def error(self, message):
            raise contract.MediaError("bad_input", message, provider="openrouter",
                                      hint="python -m lp.mediaprov.openrouter_image --help")

    p = P(prog="python -m lp.mediaprov.openrouter_image", description="Images from OpenRouter on your own key.")
    sub = p.add_subparsers(dest="cmd")
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    g = sub.add_parser("gen")
    g.add_argument("prompt")
    g.add_argument("--model", default=DEFAULT_MODEL)
    g.add_argument("--ratio")
    g.add_argument("--image", action="append")
    g.add_argument("--seed")
    g.add_argument("--n")
    g.add_argument("--modalities")
    g.add_argument("--out-dir")
    g.add_argument("--timeout", default="300")
    g.add_argument("--json", action="store_true")
    try:
        a = p.parse_args(argv)
        if a.cmd == "list":
            if as_json:
                sys.stdout.write(json.dumps({"ok": True, "provider": "openrouter", "models": MODELS,
                                             "passthrough": PASSTHROUGH.pattern}) + "\n")
            else:
                for m in MODELS:
                    sys.stdout.write("%-50s %s\n" % (m["id"], m["note"]))
                sys.stdout.write("(any other OpenRouter id like vendor/model passes through)\n")
            return 0
        if a.cmd != "gen":
            p.print_help(sys.stderr)
            return 2
        entry = find_model(a.model)
        mid = entry["id"] if entry else "own:openrouter/" + str(a.model)[:80]
        key = _key_from_env_or_vault()
        kw = dict(provider="openrouter", model=mid, label="OpenRouter", keys=PROVIDER["keys"])
        if key is None:
            raise contract.MediaError("no_key", "%s needs your own OpenRouter key (OPENROUTER_API_KEY); none on this "
                                      "computer." % mid, hint="set OPENROUTER_API_KEY, or store it with "
                                      "`lpc keys add openrouter`", **kw)
        out_dir = os.path.abspath(os.path.expanduser(a.out_dir)) if a.out_dir else tempfile.mkdtemp(prefix="lpc-media-")
        try:
            os.makedirs(out_dir, exist_ok=True)
            if not os.access(out_dir, os.W_OK):
                raise OSError(13, "not writable")
        except OSError as e:
            raise contract.MediaError("bad_input", "cannot write results to %s: %s" % (out_dir, e.strerror or e), **kw)
        opts = {"ratio": a.ratio, "images": a.image, "seed": a.seed, "n": a.n, "modalities": a.modalities}
        started = time.monotonic()
        secrets = contract.secrets_of(key)
        try:
            raw = generate(a.model, a.prompt, opts, key, timeout=a.timeout)
        except Exception as e:
            raise contract.error_from(e, "openrouter", mid, secrets, label="OpenRouter", keys=PROVIDER["keys"]) from None
        res = contract.result_from(raw, "openrouter", mid, "image", out_dir, secrets, started=started,
                                   label="OpenRouter", keys=PROVIDER["keys"])
        if as_json:
            sys.stdout.write(json.dumps(res) + "\n")
        else:
            for f in res["files"]:
                sys.stdout.write(f["path"] + "\n")
        return 0
    except contract.MediaError as e:
        return fail(e)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
