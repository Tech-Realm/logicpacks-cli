"""xAI adapter: Grok Imagine images and videos on the person's OWN xAI key (XAI_API_KEY).

Contract (shared by every lp/mediaprov module; see lp/mediaprov/contract.py):

- PROVIDER: {"id", "label", "keys", "base", "env_base"}
- MODELS: [{"id": "own:xai/<model>", "provider", "api", "model", "kind", "label", "note", "ratios", "images", ...}]
- ProviderError(Exception) with .code in contract.CODES ("auth" | "quota" | "refused" | "bad_input" | "timeout" |
  "network" | "provider" | "no_key" | "not_found"), .status, .job and words a person can act on.
- generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600)
  -> {"files": [{"bytes": b"...", "mime": "image/png"} | {"url": "https://...", "kind": "video"}], "job": "<id>"}
  http is (method, url, headers, body) -> (status, headers, bytes). The key is never in an exception, log or result.
- run(model, prompt, opts=None, key=None, out_dir=None, ...) -> the ONE shared result (contract.result_from), raising
  contract.MediaError only: the key comes from XAI_API_KEY (then the lp vault), files land in out_dir (checked first).

xAI REST API (Bearer XAI_API_KEY, JSON):
- images: POST /v1/images/generations {"model", "prompt", "n" 1..10, "response_format": "b64_json"|"url",
  "aspect_ratio"?, "resolution"?} -> {"data": [{"b64_json": "..."} | {"url": "https://..."}, "revised_prompt"?]}
  (synchronous; b64_json is asked for by default so nothing is left on a link).
- videos: POST /v1/videos/generations {"model", "prompt", "duration" 1..15, "aspect_ratio"?, "resolution"?,
  "image": {"url": "<https link or data: URI>"}?} -> {"request_id"}; then GET /v1/videos/<request_id> until
  {"status": "done", "video": {"url"}} ("failed" / "expired" end it; anything else is still running). The video link is
  downloaded by the contract WITHOUT the key.

Models: own:xai/grok-imagine-image-2.0, own:xai/grok-imagine-image, own:xai/grok-2-image (images);
        own:xai/grok-imagine-video-1.5, own:xai/grok-imagine-video (videos). Unknown names -> not_found.

Hardening (same rules as stability.py and its siblings):
- a keyed request never follows a redirect (the Authorization header would go to whatever host Location names);
  a 3xx is an error that says so;
- the base URL is https (plain http only to this computer, for tests); poll URLs are built from the base, never taken
  from the answer, so the key only ever goes to the same https host;
- server text is scrubbed (the key, any Bearer token, any xai-... token) and cut to 300 characters;
- every number option goes through _num (bools, NaN, inf, fractions and junk are bad_input) before any call;
- run() checks out_dir can be written before the paid call.

Key names (env or lp vault): XAI_API_KEY. Base URL: https://api.x.ai (LP_MEDIAPROV_XAI_BASE overrides it, tests only).

HTTP errors: 400/422 -> bad_input (refused when the words say moderation / safety), 401 -> auth, 403 -> quota when the
words say credits / billing, refused when moderated, else auth, 404 -> not_found (model), 429 -> quota,
5xx -> provider (retried twice; the video job create is never retried after it was accepted), 3xx -> provider.

WIRING (for the lead / M4; this branch edits no shared mediaprov file):
- registry.py: add "xai" to ADAPTERS, _SAVE["xai"] = None (the contract writes bytes and downloads links),
  _ALIASES["xai"] = {"ratio": "aspect_ratio", "seconds": "duration"}; then `python -m lp.mediaprov.registry --write`
  (models.json gains 5 models; tests/test_mediaprov_contract.py's model count goes 32 -> 37).
- cmd_gen / own_media_models.json: nothing needed beyond the registry; `lpc keys add xai` already maps to XAI_API_KEY
  (lp/lpc/out.py _VAULT_TO_PROVIDER).
Pricing is NOT included on purpose: xAI bills the person's own account at its own rates.
"""

import base64
import ipaddress
import json
import math
import os
import re
import socket
import sys
import time
import urllib.parse

from . import contract

PROVIDER = {
    "id": "xai",
    "label": "xAI",
    "keys": ["XAI_API_KEY"],
    "base": "https://api.x.ai",
    "env_base": "LP_MEDIAPROV_XAI_BASE",
}
KEYS = PROVIDER["keys"]
LABEL = PROVIDER["label"]
BASE_ENV = PROVIDER["env_base"]

IMAGE_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "2:1", "1:2", "19.5:9", "9:19.5", "20:9", "9:20",
                "auto"]
VIDEO_RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3"]
VIDEO_RES = ["480p", "720p"]
IMAGE_RES = ["1k", "2k"]


def _m(model, kind, label, note, **extra):
    e = {"id": "own:xai/" + model, "provider": "xai", "api": "xai", "model": model, "kind": kind, "label": label,
         "note": note, "ratios": list(IMAGE_RATIOS if kind == "image" else VIDEO_RATIOS),
         "images": 1 if kind == "video" else 0}
    e.update(extra)
    return e


MODELS = [
    _m("grok-imagine-image-2.0", "image", "Grok Imagine Image 2.0", "xAI's newest image model", max_n=10),
    _m("grok-imagine-image", "image", "Grok Imagine Image", "fast images", max_n=10),
    _m("grok-2-image", "image", "Grok 2 Image", "older image model, no aspect ratio", max_n=10, ratio=False),
    _m("grok-imagine-video-1.5", "video", "Grok Imagine Video 1.5", "text or image to video, up to 15 s",
       max_seconds=15),
    _m("grok-imagine-video", "video", "Grok Imagine Video", "text or image to video", max_seconds=15),
]

CODES = contract.CODES
RETRIES = 2
POLL_EVERY = 5.0
MAX_PROMPT = 8000
MAX_IMAGE = 20 * 1024 * 1024
KEY_MIN = 16
_REFUSED = re.compile(r"moderat|safety|unsafe|nsfw|content polic|prohibited|violat|inappropriate", re.I)
_CREDIT = re.compile(r"credit|billing|balance|spending limit|payment|insufficient", re.I)


class ProviderError(Exception):
    """A failure with a shared code (contract.CODES) and words a person can act on."""

    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code, self.message, self.status, self.job = code, message, status, job

    def __str__(self):
        return self.message


# ------------------------------------------------------------------ secrets
def _redact(text, key):
    s = contract.scrub("" if text is None else text, contract.secrets_of(key))
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{6,}", r"\1***", s)
    s = re.sub(r"\bxai-[A-Za-z0-9_\-]{6,}", "***", s)
    return s


def _check_key(key):
    """An empty key is no_key; one that is too short or holds spaces / control characters is refused before any
    request (http.client would otherwise put the raw value into its 'Invalid header value' error)."""
    if key is None or not str(key).strip():
        raise ProviderError("no_key", "No xAI key on this computer. Set XAI_API_KEY or run `lpc keys add xai`.")
    key = str(key).strip()
    if len(key) < KEY_MIN or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in key):
        raise ProviderError("auth", "The xAI key does not look right (too short, or it has spaces, line breaks or "
                                    "other odd characters in it). Copy it again from console.x.ai.")
    return key


# ------------------------------------------------------------------ base / http
def _is_loopback(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _base():
    """The API base: https only (plain http only to this computer, tests), no path tricks, no user:pass@."""
    b = (os.environ.get(BASE_ENV) or PROVIDER["base"]).strip().rstrip("/")
    p = urllib.parse.urlsplit(b)
    ok = p.hostname and not p.username and not p.password and not p.query and not p.fragment and \
        (p.scheme == "https" or (p.scheme == "http" and _is_loopback(p.hostname)))
    if not ok:
        raise ProviderError("bad_input", "%s must be an https address (http only to this computer)." % BASE_ENV)
    return b


def _same_host(url, base):
    a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base)
    return a.scheme == b.scheme and a.hostname == b.hostname and a.port == b.port


def _urllib_http(timeout):
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """Refuse every redirect: urllib would copy Authorization to whatever host Location names."""

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)

    def call(method, url, headers, body):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, dict(r.headers.items()), r.read()
        except urllib.error.HTTPError as e:
            try:
                data = e.read()
            except Exception:
                data = b""
            finally:
                e.close()
            return e.code, dict(e.headers.items()) if e.headers else {}, data
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise TimeoutError("timed out")
            raise ConnectionError(type(e.reason).__name__ if not isinstance(e.reason, str) else "unreachable")

    return call


# ------------------------------------------------------------------ options
def _num(v, what, lo, hi, whole=True):
    """A number from an int/float or a numeric string; bools, NaN, inf, fractions (when whole) and junk are bad_input."""
    words = "%s must be a %s from %s to %s (got %r)." % (what, "whole number" if whole else "number", lo, hi, v)
    if isinstance(v, bool) or v is None:
        raise ProviderError("bad_input", words)
    if isinstance(v, (int, float)):
        x = v
    else:
        try:
            x = float(str(v).strip())
        except (TypeError, ValueError):
            raise ProviderError("bad_input", words)
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        raise ProviderError("bad_input", words)
    if whole:
        if x != int(x):
            raise ProviderError("bad_input", words)
        x = int(x)
    if x < lo or x > hi:
        raise ProviderError("bad_input", words)
    return x


def _pick(v, allowed, what):
    s = str(v).strip()
    if s not in allowed:
        raise ProviderError("bad_input", "%s must be one of: %s (got %r)." % (what, ", ".join(allowed), v))
    return s


def _image_ref(v):
    """--image for a video: an https link, a data: URI, or a local file (sent as a data: URI)."""
    s = str(v).strip()
    if s.startswith("data:image/"):
        return s
    p = urllib.parse.urlsplit(s)
    if p.scheme == "https" and p.hostname:
        return s
    if p.scheme in ("http", "ftp", "file"):
        raise ProviderError("bad_input", "The start image must be an https link or a file on this computer.")
    path = os.path.expanduser(s)
    if not os.path.isfile(path):
        raise ProviderError("bad_input", "No such start image: %s" % s)
    size = os.path.getsize(path)
    if size == 0 or size > MAX_IMAGE:
        raise ProviderError("bad_input", "The start image must be 1 byte to %d MB." % (MAX_IMAGE // (1024 * 1024)))
    with open(path, "rb") as f:
        data = f.read()
    mime = contract._sniff(data)
    if mime not in ("image/png", "image/jpeg", "image/webp"):
        raise ProviderError("bad_input", "The start image must be a PNG, JPEG or WEBP file.")
    return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))


def find_model(name):
    """own:xai/<m>, xai/<m> or <m> -> the MODELS entry, or None."""
    if isinstance(name, dict):
        name = name.get("id") or name.get("model")
    n = str(name or "").strip()
    for pre in ("own:xai/", "xai/"):
        if n.startswith(pre):
            n = n[len(pre):]
    for m in MODELS:
        if m["model"] == n or m["id"] == name:
            return m
    return None


def _model(model):
    m = find_model(model)
    if not m:
        raise ProviderError("not_found", "No xAI model %r. Models: %s." % (
            str(model.get("id") if isinstance(model, dict) else model)[:80], ", ".join(x["id"] for x in MODELS)))
    return m


def _body(m, prompt, opts):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError("bad_input", "Write a prompt first.")
    if len(prompt) > MAX_PROMPT:
        raise ProviderError("bad_input", "The prompt is too long for xAI (%d characters max)." % MAX_PROMPT)
    body = {"model": m["model"], "prompt": prompt.strip()}
    ratio = opts.get("aspect_ratio", opts.get("ratio"))
    res = opts.get("resolution")
    if m["kind"] == "image":
        n = opts.get("n")
        body["n"] = 1 if n is None or n == "" else _num(n, "n", 1, m.get("max_n", 10))
        fmt = str(opts.get("response_format") or "b64_json").strip().lower()
        body["response_format"] = _pick(fmt, ["b64_json", "url"], "response_format")
        if ratio not in (None, ""):
            if m.get("ratio") is False:
                raise ProviderError("bad_input", "%s does not take an aspect ratio." % m["label"])
            body["aspect_ratio"] = _pick(ratio, m["ratios"], "aspect ratio")
        if res not in (None, ""):
            if m.get("ratio") is False:
                raise ProviderError("bad_input", "%s does not take a resolution." % m["label"])
            body["resolution"] = _pick(str(res).lower(), IMAGE_RES, "resolution")
        for k in ("seconds", "duration", "image", "image_url"):
            if opts.get(k) not in (None, ""):
                raise ProviderError("bad_input", "%s is a video option; %s makes images." % (k, m["label"]))
    else:
        d = opts.get("duration", opts.get("seconds"))
        if d not in (None, ""):
            if isinstance(d, str) and d.strip().endswith("s"):
                d = d.strip()[:-1]
            body["duration"] = _num(d, "duration (seconds)", 1, m.get("max_seconds", 15))
        if ratio not in (None, ""):
            body["aspect_ratio"] = _pick(ratio, m["ratios"], "aspect ratio")
        if res not in (None, ""):
            body["resolution"] = _pick(str(res).lower(), VIDEO_RES, "resolution")
        img = opts.get("image", opts.get("image_url"))
        if img not in (None, ""):
            body["image"] = {"url": _image_ref(img)}
        n = opts.get("n")
        if n not in (None, "") and _num(n, "n", 1, 1) != 1:
            raise ProviderError("bad_input", "xAI makes one video per request.")
    return body


# ------------------------------------------------------------------ answers
def _words(data):
    """The provider's own words from an error body, or ''. JSON {"error": "..."|{"message"}}, {"message"}, {"detail"}."""
    try:
        j = json.loads((data or b"").decode("utf-8", "replace"))
    except Exception:
        return (data or b"").decode("utf-8", "replace").strip()[:300]
    if isinstance(j, dict):
        w = j.get("error") or j.get("message") or j.get("detail") or j.get("code") or ""
        if isinstance(w, dict):
            w = w.get("message") or w.get("code") or json.dumps(w)
        elif isinstance(w, list):
            w = "; ".join(str(x.get("msg", x) if isinstance(x, dict) else x) for x in w)
        return str(w)[:300]
    return str(j)[:300]


def _error_for(status, data, key, job=None):
    words = _redact(_words(data), key)
    said = (" xAI said: " + words) if words else ""
    if 300 <= status < 400:
        return ProviderError("provider", "xAI answered with a redirect (HTTP %d); it was not followed, so the key went "
                                         "nowhere else. Check %s." % (status, BASE_ENV), status, job)
    if status == 401:
        return ProviderError("auth", "xAI did not accept the key. Check XAI_API_KEY (console.x.ai)." + said, status, job)
    if status == 403:
        if _CREDIT.search(words):
            return ProviderError("quota", "Your xAI account has no credits left. Add credits at console.x.ai." + said,
                                 status, job)
        if _REFUSED.search(words):
            return ProviderError("refused", "xAI's content filter refused this prompt. Try different words." + said,
                                 status, job)
        return ProviderError("auth", "xAI refused this key for that model." + said, status, job)
    if status in (400, 413, 422):
        if _REFUSED.search(words):
            return ProviderError("refused", "xAI's content filter refused this prompt. Try different words." + said,
                                 status, job)
        if _CREDIT.search(words):
            return ProviderError("quota", "Your xAI account has no credits left. Add credits at console.x.ai." + said,
                                 status, job)
        return ProviderError("bad_input", "xAI rejected the request." + said, status, job)
    if status == 404:
        return ProviderError("not_found", "xAI does not know that model or job." + said, status, job)
    if status == 429:
        return ProviderError("quota", "xAI is rate limiting this key (or it is out of credit). Wait a minute and try "
                                      "again." + said, status, job)
    if status >= 500:
        return ProviderError("provider", "xAI had a problem on its side (HTTP %d). Try again later." % status + said,
                             status, job)
    return ProviderError("provider", "xAI answered HTTP %d." % status + said, status, job)


def _json(data, status, job=None):
    try:
        j = json.loads((data or b"").decode("utf-8"))
    except Exception:
        j = None
    if not isinstance(j, dict):
        raise ProviderError("provider", "xAI sent an answer that could not be read (not a JSON object). A proxy or a "
                                        "wrong address may be in the way.", status, job)
    return j


class _Call:
    def __init__(self, key, http, sleep, deadline):
        self.key, self.http, self.sleep, self.deadline = key, http, sleep, deadline

    def __call__(self, method, url, payload=None, retry=True, job=None):
        headers = {"Authorization": "Bearer " + self.key, "Accept": "application/json", "User-Agent": "logicpacks-lpc"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        attempt = 0
        while True:
            if time.monotonic() >= self.deadline:
                raise ProviderError("timeout", "xAI took too long to answer. Try again with a longer --timeout.",
                                    job=job)
            try:
                status, rh, data = self.http(method, url, headers, body)
            except (TimeoutError, socket.timeout):
                raise ProviderError("timeout", "xAI took too long to answer. Try again.", job=job)
            except ProviderError:
                raise
            except Exception as e:
                raise ProviderError("network", "Could not reach xAI (%s)." % _redact(type(e).__name__, self.key),
                                    job=job)
            if status >= 500 and retry and attempt < RETRIES and time.monotonic() + 2 * (attempt + 1) < self.deadline:
                attempt += 1
                self.sleep(2 * attempt)
                continue
            return status, rh, data


def _images(m, body, call, base):
    status, _, data = call("POST", base + "/v1/images/generations", body)
    if status != 200:
        raise _error_for(status, data, call.key)
    j = _json(data, status)
    items = j.get("data")
    if not isinstance(items, list) or not items:
        raise ProviderError("provider", "xAI sent no image back.", status)
    files = []
    for it in items:
        if not isinstance(it, dict):
            continue
        b64 = it.get("b64_json")
        url = it.get("url")
        if isinstance(b64, str) and b64:
            s = b64.split(",", 1)[1] if b64.startswith("data:") else b64
            try:
                raw = base64.b64decode(s, validate=True)
            except Exception:
                raise ProviderError("provider", "xAI sent an image that could not be decoded.", status)
            mime = contract._sniff(raw)
            if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
                raise ProviderError("provider", "xAI's answer held no PNG, JPEG or WEBP image.", status)
            files.append({"bytes": raw, "mime": mime, "kind": "image"})
        elif isinstance(url, str) and url:
            if urllib.parse.urlsplit(url).scheme != "https" and not _is_loopback(urllib.parse.urlsplit(url).hostname):
                raise ProviderError("provider", "xAI sent an image link that is not https; it was not fetched.", status)
            files.append({"url": url, "kind": "image"})
    if not files:
        raise ProviderError("provider", "xAI sent no image back.", status)
    job = j.get("id") or j.get("request_id")
    return {"files": files, "job": _redact(str(job), call.key) if isinstance(job, (str, int)) and str(job) else None,
            "revised_prompt": next((str(it.get("revised_prompt")) for it in items
                                    if isinstance(it, dict) and it.get("revised_prompt")), None)}


def _video(m, body, call, base, poll_every):
    # The create is never retried on 5xx: a retry after an accepted create would bill twice.
    status, _, data = call("POST", base + "/v1/videos/generations", body, retry=False)
    if status not in (200, 201, 202):
        raise _error_for(status, data, call.key)
    j = _json(data, status)
    rid = j.get("request_id") or j.get("id")
    if not isinstance(rid, (str, int)) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", str(rid)):
        raise ProviderError("provider", "xAI accepted the video but sent no usable request id.", status)
    rid = str(rid)
    poll = base + "/v1/videos/" + urllib.parse.quote(rid, safe="")   # built from the base: same https host always
    while True:
        status, _, data = call("GET", poll, job=rid)
        if status == 202:
            j = {"status": "pending"}
        elif status != 200:
            raise _error_for(status, data, call.key, job=rid)
        else:
            j = _json(data, status, rid)
        st = str(j.get("status") or "").lower()
        video = j.get("video") if isinstance(j.get("video"), dict) else None
        if st == "done" or (not st and video and video.get("url")):
            url = video.get("url") if video else None
            if not isinstance(url, str) or not url:
                raise ProviderError("provider", "xAI finished the video but sent no link.", status, rid)
            p = urllib.parse.urlsplit(url)
            if p.scheme != "https" and not _is_loopback(p.hostname):
                raise ProviderError("provider", "xAI sent a video link that is not https; it was not fetched.", status,
                                    rid)
            if video.get("respect_moderation") is False:
                raise ProviderError("refused", "xAI's content filter held this video back. Try different words.",
                                    status, rid)
            return {"files": [{"url": url, "kind": "video", "mime": "video/mp4"}], "job": rid}
        if st == "failed":
            words = _redact(_words(json.dumps(j.get("error") or j.get("message") or "").encode()), call.key)
            code = "refused" if _REFUSED.search(words) else "provider"
            raise ProviderError(code, "xAI could not make this video." + (" xAI said: " + words if words else ""),
                                status, rid)
        if st == "expired":
            raise ProviderError("provider", "The xAI video job expired before it finished. Try again.", status, rid)
        if time.monotonic() + poll_every >= call.deadline:
            raise ProviderError("timeout", "The xAI video did not finish in time (job %s); it may still finish at xAI. "
                                           "Try again with a longer --timeout." % rid, job=rid)
        call.sleep(poll_every)


def _check_out_dir(out_dir):
    d = os.path.abspath(os.path.expanduser(str(out_dir)))
    if os.path.exists(d) and not os.path.isdir(d):
        raise ProviderError("bad_input", "The output folder is a file: %s" % d)
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        raise ProviderError("bad_input", "Cannot make the output folder %s: %s" % (d, e.strerror or type(e).__name__))
    if not os.access(d, os.W_OK):
        raise ProviderError("bad_input", "Cannot write to the output folder %s (no permission)." % d)
    return d


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600):
    """Make image(s) or a video with one xAI model. See the module docstring. Every option and the key are checked
    (and opts["out_dir"], when given, must be writable) before the first request."""
    opts = dict(opts or {})
    m = _model(model)
    if isinstance(model, dict) and model.get("kind") and model["kind"] != m["kind"]:
        raise ProviderError("bad_input", "%s makes %ss, not %ss." % (m["label"], m["kind"], model["kind"]))
    timeout = _num(timeout, "timeout", 1, 24 * 3600, whole=False)
    poll_every = opts.pop("poll_every", None)
    poll_every = POLL_EVERY if poll_every in (None, "") else _num(poll_every, "poll_every", 0, 300, whole=False)
    out_dir = opts.pop("out_dir", None)
    opts.pop("download", None)
    body = _body(m, prompt, opts)
    base = _base()
    key = _check_key(key)
    if out_dir:
        _check_out_dir(out_dir)
    call = _Call(key, http or _urllib_http(min(float(timeout), 120.0)), sleep, time.monotonic() + float(timeout))
    if m["kind"] == "image":
        return _images(m, body, call, base)
    return _video(m, body, call, base, poll_every)


# ------------------------------------------------------------------ the shared result
def key_from_env(env=None, vault=True):
    """XAI_API_KEY from the environment, then the lp vault (never printed); '' when there is none."""
    env = os.environ if env is None else env
    for k in KEYS:
        v = (env.get(k) or "").strip()
        if v:
            return v
    if vault and not os.environ.get("LP_MEDIAPROV_NO_VAULT"):
        try:
            from ..ownmedia import _vault_get
            for k in KEYS:
                v = _vault_get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        except Exception:
            pass
    return ""


def _media_error(code, message, model=None, status=None, job=None):
    hint = "add your own key: set XAI_API_KEY in the environment, or store it with `lpc keys add xai`" \
        if code == "no_key" else None
    return contract.MediaError(code, message, provider="xai", model=model, status=status, job=job, label=LABEL,
                               keys=KEYS, hint=hint)


def run(model, prompt, opts=None, key=None, out_dir=None, timeout=600, http=None, sleep=time.sleep, fetch=None):
    """One call -> the shared result (contract.result_from), raising contract.MediaError only (see module docstring)."""
    started = time.monotonic()
    m = find_model(model)
    mid = m["id"] if m else None
    if not m:
        raise _media_error("not_found", "No xAI model %r." % str(model)[:80], status=None)
    if key is None:
        key = key_from_env()
    if not key:
        raise _media_error("no_key", "%s needs your own xAI key (XAI_API_KEY); none on this computer." % mid, mid)
    secrets = contract.secrets_of(key)
    try:
        if out_dir is None:
            import tempfile
            out_dir = tempfile.mkdtemp(prefix="lpc-media-")
        out_dir = _check_out_dir(out_dir)
        raw = generate(m, prompt, opts, key, http=http, sleep=sleep, timeout=timeout)
    except ProviderError as e:
        if e.code == "no_key":
            raise _media_error("no_key", _redact(e.message, key), mid)
        raise contract.error_from(e, "xai", mid, secrets, label=LABEL, keys=KEYS) from None
    except KeyboardInterrupt:
        raise
    except Exception as e:
        raise contract.error_from(e, "xai", mid, secrets, label=LABEL, keys=KEYS) from None
    r = contract.result_from(raw, "xai", mid, m["kind"], out_dir, secrets, started=started, label=LABEL, keys=KEYS,
                             fetch=fetch)
    if raw.get("revised_prompt"):
        r["revised_prompt"] = _redact(raw["revised_prompt"], key)
    return r


# ------------------------------------------------------------------ CLI
COMMAND = "mediaprov.xai"


def main(argv=None):
    """python -m lp.mediaprov.xai --prompt ... [--model ...] [--n 1..10] [--ratio] [--seconds] [--image] --out-dir DIR [--json]

    A direct entry for this adapter (tests and scripts); people and agents normally use `lpc gen image|video`.
    Exit codes follow lpc (lp/lpc/out.py, via contract.EXIT_FOR): 0 ok, 1 error / refused, 2 usage, 6 not_found,
    7 limit, 9 missing_dependency (no key), 11 timeout, 12 network, 13 forbidden (key refused).
    --json (or LPC_JSON=1): stdout is exactly one JSON object, also for argument errors.
    """
    import argparse

    argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in argv or (os.environ.get("LPC_JSON") or "").strip().lower() not in ("", "0", "false", "no",
                                                                                                "off")

    class _Usage(Exception):
        pass

    class _Parser(argparse.ArgumentParser):
        def error(self, message):
            raise _Usage(message)

    ap = _Parser(prog="python -m lp.mediaprov.xai",
                 description="Make images or a video with your own xAI key (XAI_API_KEY).")
    ap.add_argument("--model", default="grok-imagine-image-2.0")
    ap.add_argument("--prompt", default="")
    ap.add_argument("--n", default=None)
    ap.add_argument("--ratio", default=None)
    ap.add_argument("--resolution", default=None)
    ap.add_argument("--seconds", default=None)
    ap.add_argument("--image", default=None)
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--timeout", default="600")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--list", action="store_true", help="list models and exit")

    def emit(obj, text, err=False):
        if json_mode:
            sys.stdout.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")
        else:
            (sys.stderr if err else sys.stdout).write(text + "\n")

    key = ""
    try:
        try:
            a = ap.parse_args(argv)
        except SystemExit as e:                                  # --help
            return int(e.code or 0)
        if a.list:
            emit({"ok": True, "provider": PROVIDER, "models": MODELS},
                 "\n".join("%s  %s (%s)" % (m["id"], m["label"], m["kind"]) for m in MODELS))
            return 0
        if not a.out_dir:
            raise _Usage("Give --out-dir <folder> for the results.")
        try:
            timeout = _num(a.timeout, "--timeout", 1, 24 * 3600, whole=False)
        except ProviderError as e:
            raise _Usage(e.message)
        opts = {k: v for k, v in (("n", a.n), ("aspect_ratio", a.ratio), ("resolution", a.resolution),
                                  ("duration", a.seconds), ("image", a.image)) if v is not None}
        key = key_from_env()
        r = run(a.model, a.prompt, opts, key=key or "", out_dir=a.out_dir, timeout=timeout)
        emit(r, "\n".join(f["path"] for f in r["files"]))
        return 0
    except _Usage as e:
        err = contract.MediaError("bad_input", _redact(str(e), key), provider="xai", label=LABEL, keys=KEYS,
                                  hint="python -m lp.mediaprov.xai --help")
    except contract.MediaError as e:
        err = e
    except KeyboardInterrupt:
        emit({"ok": False, "error": {"code": "error", "message": "stopped"}, "exit_code": 130, "command": COMMAND},
             "error: stopped", err=True)
        return 130
    d = err.to_dict()
    obj = {"ok": False, "error": {"code": err.lpc_code, "message": _redact(d["message"], key), "hint": d["hint"]},
           "exit_code": err.exit_code, "command": COMMAND, "provider_code": err.code, "status": d["status"],
           "job": d["job"]}
    emit(obj, "error (%s): %s%s" % (err.lpc_code, obj["error"]["message"],
                                    ("\n  hint: " + d["hint"]) if d["hint"] else ""), err=True)
    return err.exit_code


if __name__ == "__main__":
    sys.exit(main())
