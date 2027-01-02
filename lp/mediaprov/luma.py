"""Luma AI (Dream Machine) with your own key: Ray video and Photon images, called straight from this computer.

Contract (shared by every lp/mediaprov module):

    PROVIDER     "luma"
    MODELS       [{id: "own:luma/<model>", provider, model, kind: "video" | "image", label, ...}] with what each model takes:
                 video: durations, resolutions, aspect_ratios, image_to_video, loop; image: aspect_ratios.
    ProviderError(code, message)  code is one of CODES: auth | quota | refused | bad_input | timeout | provider.
                 .code, .message (never holds the key), .status (HTTP status or None), .job (Luma generation id or None).
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900)
                 -> {"files": [{"url", "mime"}], "job": "<generation id>", "provider": "luma", "model": "own:luma/<model>",
                     "kind": "video" | "image"}

model    "own:luma/ray-2", "own:luma/ray-flash-2", "own:luma/photon-1", "own:luma/photon-flash-1" (the bare name works too).
opts     video: aspect_ratio ("16:9"), duration ("5s" | "9s" or 5 | 9), resolution ("540p" | "720p" | "1080p" | "4k"),
                loop (bool, or "true"/"false"/"1"/"0"/"yes"/"no"), image_url (start keyframe: image-to-video; a prompt
                is still required), end_image_url (end keyframe). A redirect is never followed (the key stays with Luma).
         image: aspect_ratio, image_url (image reference), style_url (style reference).
         both:  poll_interval (seconds between status checks, default 3).
key      the Luma API key (from the user's own vault). It goes only into the Authorization header and is cut out of
         every error message.
http     optional transport for tests: http(method, url, headers, body_bytes_or_None, timeout) -> (status, body).
         body may be bytes, str or an already-parsed dict. Raise OSError for "could not connect".
sleep    injected so tests can run the wait loop without waiting; the time slept counts toward timeout.

The API base is https://api.lumalabs.ai/dream-machine/v1; LP_MEDIAPROV_LUMA_BASE points it elsewhere (a fake server in tests).
Plain http:// is refused except on loopback, so the key never travels in the clear.

Flow: POST /generations (video) or /generations/image, then GET /generations/{id} until state is completed or failed
(queued -> dreaming -> completed). A failed generation raises ProviderError with Luma's failure_reason in plain words.
Standard library only.
"""
import http.client as _httpclient
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

PROVIDER = "luma"
DEFAULT_BASE = "https://api.lumalabs.ai/dream-machine/v1"
BASE_ENV = "LP_MEDIAPROV_LUMA_BASE"
VAULT_KEY = "LUMAAI_API_KEY"   # name of the key in the user's vault (Luma's own SDK reads the same env name)
CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")

_VIDEO_RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "9:21"]
_IMAGE_RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "9:21"]

MODELS = [
    {"id": "own:luma/ray-2", "provider": PROVIDER, "model": "ray-2", "kind": "video", "label": "Luma Ray 2",
     "durations": ["5s", "9s"], "default_duration": "5s",
     "resolutions": ["540p", "720p", "1080p", "4k"], "default_resolution": "720p",
     "aspect_ratios": list(_VIDEO_RATIOS), "default_aspect_ratio": "16:9",
     "image_to_video": True, "loop": True},
    {"id": "own:luma/ray-flash-2", "provider": PROVIDER, "model": "ray-flash-2", "kind": "video", "label": "Luma Ray Flash 2",
     "durations": ["5s", "9s"], "default_duration": "5s",
     "resolutions": ["540p", "720p", "1080p", "4k"], "default_resolution": "720p",
     "aspect_ratios": list(_VIDEO_RATIOS), "default_aspect_ratio": "16:9",
     "image_to_video": True, "loop": True},
    {"id": "own:luma/photon-1", "provider": PROVIDER, "model": "photon-1", "kind": "image", "label": "Luma Photon",
     "aspect_ratios": list(_IMAGE_RATIOS), "default_aspect_ratio": "16:9", "image_reference": True},
    {"id": "own:luma/photon-flash-1", "provider": PROVIDER, "model": "photon-flash-1", "kind": "image", "label": "Luma Photon Flash",
     "aspect_ratios": list(_IMAGE_RATIOS), "default_aspect_ratio": "16:9", "image_reference": True},
]
_BY_NAME = {m["model"]: m for m in MODELS}

_REFUSAL_WORDS = ("moderation", "moderated", "safety", "unsafe", "blocked", "policy", "prohibited", "nsfw", "inappropriate", "violat")
_POLL_RETRIES = 4          # transient 5xx / 429 / network answers in a row while polling before giving up
_MAX_POLL_INTERVAL = 15.0


class ProviderError(Exception):
    """A Luma call that did not give files. code: auth | quota | refused | bad_input | timeout | provider."""

    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.job = job

    def __str__(self):
        return self.message

    def to_dict(self):
        return {"code": self.code, "message": self.message, "status": self.status, "job": self.job, "provider": PROVIDER}


def _redact(text, key):
    s = "" if text is None else str(text)
    if key:
        s = s.replace(str(key), "[redacted]")
    s = re.sub(r"(?i)(bearer\s+)[^\s\"',}]+", r"\1[redacted]", s)
    s = re.sub(r"\bluma-[A-Za-z0-9_\-]{8,}", "[redacted]", s)
    return s


def _err(code, message, key, status=None, job=None):
    return ProviderError(code, _redact(message, key), status=status, job=job)


def model_info(model):
    """The MODELS entry for 'own:luma/<model>' or '<model>', or None."""
    name = str(model or "").strip()
    if name.startswith("own:"):
        name = name[4:]
    if name.startswith(PROVIDER + "/"):
        name = name[len(PROVIDER) + 1:]
    return _BY_NAME.get(name)


def base_url():
    base = (os.environ.get(BASE_ENV) or DEFAULT_BASE).strip().rstrip("/")
    parts = urllib.parse.urlsplit(base)
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return base
    if parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return base
    raise ProviderError("bad_input", "%s must be an https:// URL (plain http only on this computer), got %r" % (BASE_ENV, base))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the 3xx comes back as an HTTPError and is reported as a provider error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _urllib_http(method, url, headers, body, timeout):
    headers = dict(headers or {})
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in headers.items():
        # add_unredirected_header: even if a redirect were followed, credentials never go with it.
        if k.lower() == "authorization":
            req.add_unredirected_header(k, v)
        else:
            req.add_header(k, v)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            data = e.read()
        except Exception:
            data = b""
        return e.code, data
    except urllib.error.URLError as e:
        raise OSError(str(getattr(e, "reason", e)))
    except socket.timeout as e:
        raise OSError("no answer in %ss (%s)" % (timeout, e))
    except (_httpclient.HTTPException, ValueError) as e:
        # BadStatusLine, IncompleteRead, RemoteDisconnected (also OSError) ...: a broken proxy or half-closed link.
        raise OSError("broken answer (%s: %s)" % (type(e).__name__, str(e)[:200]))


def _parse(body):
    if isinstance(body, dict):
        return body
    if body is None:
        return {}
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    body = body.strip()
    if not body:
        return {}
    try:
        v = json.loads(body)
    except ValueError:
        return {"_text": body[:500]}
    return v if isinstance(v, dict) else {"_value": v}


def _detail(data):
    """Luma's own words from an error body (detail may be a string, a list of {msg} or a dict)."""
    for k in ("detail", "message", "error", "failure_reason", "_text"):
        v = data.get(k)
        if not v:
            continue
        if isinstance(v, list):
            parts = []
            for it in v:
                if isinstance(it, dict):
                    loc = ".".join(str(x) for x in it.get("loc", []) if x != "body")
                    parts.append(("%s: %s" % (loc, it.get("msg")) if loc else str(it.get("msg") or it)))
                else:
                    parts.append(str(it))
            return "; ".join(parts)[:400]
        if isinstance(v, dict):
            return str(v.get("message") or v.get("msg") or json.dumps(v))[:400]
        return str(v)[:400]
    return ""


def _looks_refused(text):
    t = (text or "").lower()
    return any(w in t for w in _REFUSAL_WORDS)


def _status_error(status, data, key, job=None, what="Luma"):
    msg = _detail(data)
    tail = (": " + msg) if msg else ""
    if status in (401, 403):
        return _err("auth", "%s did not accept the API key (HTTP %s)%s. Check the Luma key in your vault." % (what, status, tail),
                    key, status, job)
    if status == 402:
        return _err("quota", "Luma says the account is out of credits (HTTP 402)%s." % tail, key, status, job)
    if status == 429:
        return _err("quota", "Luma is rate limiting this key or the account is out of credits (HTTP 429)%s. Try again later." % tail,
                    key, status, job)
    if status in (400, 422):
        if _looks_refused(msg):
            return _err("refused", "Luma refused the request%s." % tail, key, status, job)
        return _err("bad_input", "Luma did not take the request (HTTP %s)%s." % (status, tail), key, status, job)
    if status == 404:
        return _err("provider", "Luma does not know this generation or endpoint (HTTP 404)%s." % tail, key, status, job)
    return _err("provider", "Luma answered HTTP %s%s." % (status, tail), key, status, job)


def _norm_duration(v, info, key):
    if v is None or v == "":
        return info["default_duration"]
    s = str(v).strip().lower()
    if re.fullmatch(r"\d+(\.0+)?", s):
        s = "%ds" % int(float(s))
    elif re.fullmatch(r"\d+\s*(s|sec|secs|seconds)", s):
        s = "%ss" % re.match(r"\d+", s).group(0)
    if s not in info["durations"]:
        raise _err("bad_input", "%s makes %s videos, not %r." % (info["id"], " or ".join(info["durations"]), v), key)
    return s


def _choice(v, allowed, default, what, info, key):
    if v is None or v == "":
        return default
    s = str(v).strip().lower()
    if s not in [a.lower() for a in allowed]:
        raise _err("bad_input", "%s takes %s %s, not %r." % (info["id"], what, ", ".join(allowed), v), key)
    return allowed[[a.lower() for a in allowed].index(s)]


def _check_url(v, what, key):
    s = str(v).strip()
    if not re.match(r"(?i)^https?://", s):
        raise _err("bad_input", "Luma needs %s as a public http(s) URL, got %r." % (what, s[:80]), key)
    return s


_TRUE = ("true", "1", "yes", "y", "on")
_FALSE = ("false", "0", "no", "n", "off")


def _bool(v, what, key):
    """True/False/None from a bool, 0/1 or a CLI string; anything else is bad_input."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    s = str(v).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise _err("bad_input", "%s must be true or false, got %r." % (what, v), key)


def build_request(model, prompt, opts=None, key=None):
    """(path, json body, models entry) for a generation, after checking prompt and opts against MODELS. No network."""
    info = model_info(model)
    if not info:
        raise _err("bad_input", "unknown Luma model %r; known: %s" % (model, ", ".join(m["id"] for m in MODELS)), key)
    opts = dict(opts or {})
    prompt = (prompt or "").strip()
    if not prompt:
        # Luma's generations endpoints require a non-empty prompt, image-to-video included: fail here, not with a 400.
        raise _err("bad_input", "a prompt is needed for %s (also with a start image: say what should happen)." % info["id"], key)
    ratio = _choice(opts.get("aspect_ratio"), info["aspect_ratios"], info["default_aspect_ratio"], "aspect ratios", info, key)
    if info["kind"] == "video":
        body = {"prompt": prompt, "model": info["model"], "aspect_ratio": ratio,
                "duration": _norm_duration(opts.get("duration"), info, key),
                "resolution": _choice(opts.get("resolution"), info["resolutions"], info["default_resolution"], "resolutions",
                                      info, key)}
        loop = _bool(opts.get("loop"), "loop", key)
        if loop is not None:
            body["loop"] = loop
        frames = {}
        if opts.get("image_url"):
            frames["frame0"] = {"type": "image", "url": _check_url(opts["image_url"], "image_url (start keyframe)", key)}
        if opts.get("end_image_url"):
            frames["frame1"] = {"type": "image", "url": _check_url(opts["end_image_url"], "end_image_url (end keyframe)", key)}
        if frames:
            body["keyframes"] = frames
        return "/generations", body, info
    body = {"prompt": prompt, "model": info["model"], "aspect_ratio": ratio}
    if opts.get("image_url"):
        body["image_ref"] = [{"url": _check_url(opts["image_url"], "image_url (image reference)", key), "weight": 0.85}]
    if opts.get("style_url"):
        body["style_ref"] = [{"url": _check_url(opts["style_url"], "style_url (style reference)", key), "weight": 0.8}]
    return "/generations/image", body, info


def _mime_for(url, kind):
    path = urllib.parse.urlsplit(url).path.lower()
    if kind == "video":
        return "video/webm" if path.endswith(".webm") else "video/mp4"
    if path.endswith(".png"):
        return "image/png"
    if path.endswith(".webp"):
        return "image/webp"
    return "image/jpeg"


def generate(model, prompt, opts=None, key=None, http=None, sleep=time.sleep, timeout=900):
    """Make a Luma video or image with the user's own key and wait for it. Returns {files: [{url, mime}], job, ...}."""
    opts = dict(opts or {})
    if not key or not str(key).strip():
        raise ProviderError("auth", "no Luma API key: add one to your vault (%s) to use %s." % (VAULT_KEY, model))
    key = str(key).strip()
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise _err("bad_input", "timeout must be a number of seconds, got %r." % (timeout,), key)
    if not timeout > 0:
        raise _err("bad_input", "timeout must be more than 0 seconds, got %r." % (timeout,), key)
    path, body, info = build_request(model, prompt, opts, key)
    base = base_url()
    http = http or _urllib_http
    try:
        interval = float(opts.get("poll_interval", 3))
    except (TypeError, ValueError):
        raise _err("bad_input", "poll_interval must be a number of seconds, got %r." % (opts.get("poll_interval"),), key)
    interval = max(0.05, interval)
    headers = {"Authorization": "Bearer " + key, "Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": "logicpacks-lpc"}
    call_timeout = max(5.0, min(60.0, timeout))

    def call(method, url, data=None, job=None):
        try:
            status, raw = http(method, url, headers, data, call_timeout)
        except (OSError, _httpclient.HTTPException, ValueError) as e:
            raise _err("provider", "could not reach Luma at %s: %s" % (urllib.parse.urlsplit(url).hostname, e), key, job=job)
        try:
            status = int(status)
        except (TypeError, ValueError):
            raise _err("provider", "Luma gave no usable HTTP status (%r)." % (status,), key, job=job)
        if 300 <= status < 400:
            raise _err("provider", "Luma answered with a redirect (HTTP %s); not followed, so the key stays with Luma." % status,
                       key, status, job)
        return status, _parse(raw)

    status, data = call("POST", base + path, json.dumps(body).encode("utf-8"))
    if status not in (200, 201, 202):
        raise _status_error(status, data, key)
    job = data.get("id")
    if not job:
        raise _err("provider", "Luma answered without a generation id: %s" % (_detail(data) or str(data)[:200]), key, status)
    job = str(job)

    t0 = time.monotonic()
    waited = 0.0
    misses = 0
    wait = interval
    last_state = data.get("state") or "queued"
    while True:
        if data.get("state") == "completed":
            return _result(data, info, job, key)
        if data.get("state") == "failed":
            raise _failed(data, info, job, key)
        elapsed = max(waited, time.monotonic() - t0)
        if elapsed >= timeout:
            raise _err("timeout", "Luma generation %s was still %s after %ds; it may still finish in your Luma account."
                       % (job, last_state, int(elapsed)), key, job=job)
        step = min(wait, max(0.0, timeout - elapsed)) or wait
        sleep(step)
        waited += step
        try:
            status, got = call("GET", base + "/generations/" + urllib.parse.quote(job, safe=""), job=job)
        except ProviderError:
            misses += 1
            if misses > _POLL_RETRIES:
                raise
            wait = min(_MAX_POLL_INTERVAL, wait * 2)
            continue
        if status in (401, 403, 404) or (400 <= status < 500 and status != 429):
            raise _status_error(status, got, key, job)
        if status == 429 or status >= 500:
            misses += 1
            if misses > _POLL_RETRIES:
                raise _status_error(status, got, key, job)
            wait = min(_MAX_POLL_INTERVAL, wait * 2)
            continue
        misses = 0
        data = got
        last_state = data.get("state") or last_state
        wait = min(_MAX_POLL_INTERVAL, max(interval, wait * 1.25)) if last_state == "dreaming" else interval


def _result(data, info, job, key):
    assets = data.get("assets") or {}
    url = None
    if isinstance(assets, dict):
        url = assets.get("video") if info["kind"] == "video" else assets.get("image")
    if not isinstance(url, str) or not re.match(r"(?i)^https?://", url.strip()):
        raise _err("provider", "Luma marked generation %s completed but gave no %s URL." % (job, info["kind"]), key, job=job)
    url = url.strip()
    return {"files": [{"url": url, "mime": _mime_for(url, info["kind"])}], "job": job, "provider": PROVIDER,
            "model": info["id"], "kind": info["kind"]}


def _failed(data, info, job, key):
    reason = data.get("failure_reason") or ""
    reason = (reason if isinstance(reason, str) else json.dumps(reason)).strip()
    words = reason.rstrip(".") if reason else "Luma gave no reason"
    code = "refused" if _looks_refused(reason) else "provider"
    lead = "Luma refused this %s" % info["kind"] if code == "refused" else "Luma could not make this %s" % info["kind"]
    return _err(code, "%s: %s (generation %s)." % (lead, words, job), key, job=job)
