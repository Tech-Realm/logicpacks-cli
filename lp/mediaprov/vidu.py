"""Vidu own-key adapter: text -> video, image -> video, reference -> video, start/end frames -> video. Stdlib only.

Contract (shared by every lp/mediaprov module, see lp/mediaprov/contract.py):

    PROVIDER     {"id": "vidu", "label": "Vidu", "keys": ["VIDU_API_KEY"], "base"}
    MODELS       [{id: "own:vidu/<model>", provider, model, kind: "video", label, note, modes, durations, resolutions,
                   ratios, refs, needs_image}]
    ProviderError(code, message, status=None, job=None)   code is one of contract.CODES (auth | quota | refused |
                 bad_input | timeout | network | provider | no_key | not_found), so contract.error_from keeps it as is.
                 .message never holds the key. Every error raised after the task exists carries .job (the Vidu task id).
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900)
                 -> {"files": [{"url", "mime": "video/mp4", "kind": "video", "path"?, "bytes"?, "cover_url"?}],
                     "job": "<task id>", "provider": "vidu", "model": "own:vidu/<model>", "kind": "video",
                     "status": "success", "mode": "text|image|reference|start_end", "provider_credits": N?}
    resume(job, key, opts=None, http=None, sleep=time.sleep, timeout=900)   wait for / fetch a task that already exists
                 (a job kept by a timeout); same result as generate. No new paid task.
    cancel(job, key, http=None, sleep=time.sleep) -> bool   Vidu cancels only tasks still queued.

model    "own:vidu/viduq1" (or "vidu/viduq1", "viduq1"), "own:vidu/vidu2.0", "own:vidu/vidu1.5".
prompt   the text; needed for text and reference mode, optional for image / start_end.
opts     mode             text | image | reference | start_end (default: from the images given)
         image            start image: an https URL, a data: URI or a local file path (image / start_end mode)
         end_image        last frame (start_end mode)
         reference_images list of images (reference mode; 1..refs of the model)
         duration         seconds, one of the model's durations (alias seconds)
         resolution       e.g. "720p" / "1080p" (model's list)
         ratio            16:9 | 9:16 | 1:1 (text / reference mode; alias aspect_ratio)
         movement         auto | small | medium | large (alias movement_amplitude)
         style            general | anime (text mode)
         seed             int;  bgm  bool
         out_dir          results are downloaded there (WITHOUT the key); each file gets "path" and "bytes"
         poll_interval    seconds between polls (default 5, at least 2)
key      the user's Vidu API key (VIDU_API_KEY); it goes only into the Authorization header ("Token <key>") of API calls,
         never into a result download, and is cut out of every error.
http     optional transport: http(method, url, headers, body_bytes_or_None, timeout) -> (status, headers_dict, body).
         Raise OSError for "could not connect". The default one never follows a redirect while it carries the key;
         result downloads (no key) follow https redirects only.

Timeouts KEEP the job: Vidu bills a task once it starts, so on timeout nothing is cancelled; the error carries the task id
and the hint says how to pick it up (resume / `python -m lp.mediaprov.vidu fetch <task id>`).
The create call is never retried on 5xx / network failures (one request never makes two paid tasks); 429 on create
(Vidu's concurrency limit: no task was made) and transient poll failures get bounded backoff.

API base: https://api.vidu.com/ent/v2; LP_MEDIAPROV_VIDU_BASE points it elsewhere (a fake server in tests).
Plain http:// is refused except on loopback. Nothing here calls the LogicPacks API.
"""
import base64
import json
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import contract

DEFAULT_BASE = "https://api.vidu.com/ent/v2"
BASE_ENV = "LP_MEDIAPROV_VIDU_BASE"
KEY_ENV = "VIDU_API_KEY"

PROVIDER = {"id": "vidu", "label": "Vidu", "keys": [KEY_ENV], "base": DEFAULT_BASE}
_PID = "vidu"
_LABEL = "Vidu"

_RATIOS = ["16:9", "9:16", "1:1"]
MODES = ("text", "image", "reference", "start_end")
_ENDPOINT = {"text": "text2video", "image": "img2video", "reference": "reference2video", "start_end": "start-end2video"}

MODELS = [
    {"id": "own:vidu/viduq1", "provider": _PID, "model": "viduq1", "kind": "video", "label": "Vidu Q1",
     "note": "text, image, reference (up to 7) or start/end frames to video; 5 s 1080p",
     "modes": list(MODES), "durations": [5], "default_duration": 5, "resolutions": ["1080p"],
     "default_resolution": "1080p", "ratios": list(_RATIOS), "refs": 7, "needs_image": False},
    {"id": "own:vidu/vidu2.0", "provider": _PID, "model": "vidu2.0", "kind": "video", "label": "Vidu 2.0",
     "note": "image, reference (up to 3) or start/end frames to video; 4 or 8 s",
     "modes": ["image", "reference", "start_end"], "durations": [4, 8], "default_duration": 4,
     "resolutions": ["360p", "720p", "1080p"], "default_resolution": "360p", "ratios": list(_RATIOS), "refs": 3,
     "needs_image": True},
    {"id": "own:vidu/vidu1.5", "provider": _PID, "model": "vidu1.5", "kind": "video", "label": "Vidu 1.5",
     "note": "text, image, reference (up to 3) or start/end frames to video; 4 or 8 s",
     "modes": list(MODES), "durations": [4, 8], "default_duration": 4, "resolutions": ["360p", "720p", "1080p"],
     "default_resolution": "360p", "ratios": list(_RATIOS), "refs": 3, "needs_image": False},
]
_BY_NAME = {m["model"]: m for m in MODELS}

CODES = contract.CODES

MAX_429_RETRIES = 4
BACKOFF_START = 2.0
BACKOFF_MAX = 30.0
POLL_RETRIES = 4                 # transient 5xx / network answers in a row while polling
MIN_POLL_INTERVAL = 2.0
DEFAULT_POLL_INTERVAL = 5.0
MAX_IMAGE_BYTES = 10 * 1024 * 1024   # a local image sent inline (base64 data URI); bigger ones need an https URL
MAX_DOWNLOAD = contract.MAX_DOWNLOAD
DOWNLOAD_RETRIES = 2

_RUNNING = ("created", "queueing", "queued", "pending", "processing", "running", "")
_REFUSAL_WORDS = ("policy", "violation", "audit", "illegal", "sensitive", "moderat", "safety", "unsafe", "nsfw",
                  "prohibited", "inappropriate", "blocked")
_QUOTA_WORDS = ("credit", "quota", "insufficient", "balance", "billing", "payment", "exceed", "too many", "limit")
_AUTH_WORDS = ("unauthori", "invalid token", "invalid api key", "apikey", "api key", "forbidden", "permission")


class ProviderError(Exception):
    """A Vidu call that did not give files. code is one of contract.CODES."""

    def __init__(self, code, message, status=None, job=None, hint=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code, self.message, self.status, self.job = code, message, status, job
        self.hint = hint

    def __str__(self):
        return self.message

    @property
    def exit_code(self):
        return contract.EXIT_FOR[self.code][1]

    def to_dict(self):
        return {"code": self.code, "message": self.message, "status": self.status, "job": self.job,
                "provider": _PID, "hint": self.hint}


def redact(text, key):
    """text with the key (and 8+ char pieces of it at the end) and any 'Token xxx' / 'Bearer xxx' value cut out."""
    s = contract.scrub(text, contract.secrets_of(key))
    k = str(key or "").strip()
    if len(k) >= 8:                                   # any 8+ char piece of the key, wherever it is echoed
        mask = [False] * len(s)
        for i in range(len(k) - 7):
            j = s.find(k[i:i + 8])
            while j != -1:
                for q in range(j, j + 8):
                    mask[q] = True
                j = s.find(k[i:i + 8], j + 1)
        if any(mask):
            out, i = [], 0
            while i < len(s):
                if mask[i]:
                    while i < len(s) and mask[i]:
                        i += 1
                    out.append("***")
                else:
                    out.append(s[i])
                    i += 1
            s = "".join(out)
    return re.sub(r"(?i)\b(token|bearer)(\s+)(?!\*\*\*)[^\s\"',}]{6,}", r"\1\2***", s)


def _err(code, message, key, status=None, job=None, hint=None):
    return ProviderError(code, redact(message, key), status=status, job=job, hint=hint)


def model_info(model):
    """The MODELS entry for 'own:vidu/<model>', 'vidu/<model>' or '<model>', or None."""
    name = str(model or "").strip()
    if name.startswith("own:"):
        name = name[4:]
    if name.startswith(_PID + "/"):
        name = name[len(_PID) + 1:]
    return _BY_NAME.get(name)


def resolve_model(model):
    info = model_info(model)
    if not info:
        raise ProviderError("not_found", "no Vidu model %r; known: %s" % (model, ", ".join(m["id"] for m in MODELS)))
    return info


def base_url():
    base = (os.environ.get(BASE_ENV) or DEFAULT_BASE).strip().rstrip("/")
    p = urllib.parse.urlsplit(base)
    host = (p.hostname or "").lower()
    if p.scheme == "https" and host:
        return base
    if p.scheme == "http" and contract._is_loopback(host):
        return base
    raise ProviderError("bad_input", "%s must be an https:// URL (plain http only on this computer), got %r"
                        % (BASE_ENV, base[:120]))


# ------------------------------------------------------------------ transport
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keyed calls never follow a redirect: it would carry the Authorization header to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HttpsRedirect(urllib.request.HTTPRedirectHandler):
    """Result downloads (no key) follow redirects only to https (or loopback in tests)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urllib.parse.urlsplit(newurl)
        if p.scheme.lower() != "https" and not contract._is_loopback(p.hostname):
            raise urllib.error.URLError("refused a redirect to a non-https address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_KEYED = urllib.request.build_opener(_NoRedirect)
_PLAIN = urllib.request.build_opener(_HttpsRedirect)


def _urllib_http(method, url, headers, body, timeout):
    keyed = any(k.lower() == "authorization" for k in (headers or {}))
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with (_KEYED if keyed else _PLAIN).open(req, timeout=timeout) as r:
            data = r.read(MAX_DOWNLOAD + 1)
            return r.status, dict(r.headers.items()), data
    except urllib.error.HTTPError as e:
        try:
            data = e.read(1 << 20)
        except Exception:
            data = b""
        finally:
            e.close()
        return e.code, dict(e.headers.items()) if e.headers else {}, data
    except urllib.error.URLError as e:
        raise OSError(str(getattr(e, "reason", e)))
    except socket.timeout as e:
        raise OSError("no answer in %ss (%s)" % (timeout, e))


def _headers(key, with_body=False):
    h = {"Authorization": "Token " + key, "Accept": "application/json", "User-Agent": "logicpacks-lpc"}
    if with_body:
        h["Content-Type"] = "application/json"
    return h


def _parse(body):
    if isinstance(body, dict):
        return body
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    body = str(body or "").strip()
    if not body:
        return {}
    try:
        v = json.loads(body)
    except ValueError:
        return {"_text": body[:500]}
    return v if isinstance(v, dict) else {"_value": v}


def _detail(data):
    parts = []
    for k in ("reason", "err_code", "error", "message", "detail", "_text"):
        v = data.get(k) if isinstance(data, dict) else None
        if v:
            v = v if isinstance(v, str) else json.dumps(v)
            if v not in parts:
                parts.append(v)
    return ": ".join(parts)[:300]


def _has(text, words):
    t = (text or "").lower()
    return any(w in t for w in words)


def _classify(text):
    """A Vidu reason / err_code text -> a contract code (or None when it says nothing useful)."""
    if _has(text, _REFUSAL_WORDS):
        return "refused"
    if _has(text, ("credit", "quota", "insufficient", "balance", "billing", "payment")):
        return "quota"
    if _has(text, _AUTH_WORDS):
        return "auth"
    return None


def _status_error(status, data, key, job=None, what="the request"):
    msg = _detail(data)
    tail = (" (%s)" % msg) if msg else ""
    if status in (401, 403):
        if status == 403 and _classify(msg) == "quota":
            return _err("quota", "Vidu says the account is out of credits (HTTP 403)%s" % tail, key, status, job)
        return _err("auth", "Vidu refused the API key (HTTP %d)%s" % (status, tail), key, status, job)
    if status == 402 or (status in (400, 422) and _classify(msg) == "quota"):
        return _err("quota", "Vidu says the account is out of credits (HTTP %d)%s" % (status, tail), key, status, job)
    if status == 429:
        return _err("quota", "Vidu kept answering 429 (rate or concurrency limit) after %d retries%s"
                    % (MAX_429_RETRIES, tail), key, status, job)
    if status in (400, 422):
        if _classify(msg) == "refused":
            return _err("refused", "Vidu refused %s%s" % (what, tail), key, status, job)
        if _classify(msg) == "auth":
            return _err("auth", "Vidu refused the API key (HTTP %d)%s" % (status, tail), key, status, job)
        return _err("bad_input", "Vidu rejected %s (HTTP %d)%s" % (what, status, tail), key, status, job)
    if 300 <= status < 400:
        return _err("provider", "Vidu answered with a redirect (HTTP %d); not following it with your key. Check %s."
                    % (status, BASE_ENV), key, status, job)
    if status == 404:
        return _err("provider", "Vidu has no such endpoint or task (HTTP 404)%s" % tail, key, status, job)
    return _err("provider", "Vidu answered HTTP %d%s" % (status, tail), key, status, job)


class _Clock:
    """Seconds slept (polls, backoff) plus wall time, counted against the timeout."""

    def __init__(self, sleep):
        self._sleep = sleep
        self.slept = 0.0
        self.t0 = time.monotonic()

    def sleep(self, s):
        self._sleep(s)
        self.slept += s

    def elapsed(self):
        return max(self.slept, time.monotonic() - self.t0)


def _retry_after(headers, fallback):
    for k, v in (headers or {}).items():
        if k.lower() == "retry-after":
            try:
                return max(0.0, min(float(v), BACKOFF_MAX))
            except ValueError:
                pass
    return fallback


def _call(http, method, url, key, payload, clock, job=None, retry_transient=False, deadline=None, net_timeout=60):
    """One keyed API call -> (status, dict). 429 gets bounded backoff always; 5xx / network only when retry_transient."""
    body = json.dumps(payload).encode() if payload is not None else None
    delay = BACKOFF_START
    r429 = transient = 0

    def room(d):
        return deadline is None or clock.elapsed() + d <= deadline

    while True:
        try:
            status, headers, data = http(method, url, _headers(key, body is not None), body, net_timeout)
            status = int(status)
        except Exception as e:           # never echo the request: it carries the key
            if retry_transient and transient < POLL_RETRIES and room(delay):
                transient += 1
                clock.sleep(delay)
                delay = min(delay * 2, BACKOFF_MAX)
                continue
            host = urllib.parse.urlsplit(url).hostname
            raise _err("network", "could not reach Vidu at %s (%s: %s)" % (host, type(e).__name__, e), key, job=job)
        if status == 429 and r429 < MAX_429_RETRIES and room(delay):
            r429 += 1
            clock.sleep(_retry_after(headers, delay))
            delay = min(delay * 2, BACKOFF_MAX)
            continue
        if status >= 500 and retry_transient and transient < POLL_RETRIES and room(delay):
            transient += 1
            clock.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)
            continue
        parsed = _parse(data)
        if 200 <= status < 300 and ("_text" in parsed or "_value" in parsed):
            raise _err("provider", "Vidu sent a reply that is not a JSON object (HTTP %d)" % status, key, status, job)
        return status, parsed


# ------------------------------------------------------------------ request
def _image(v, what):
    """https URL / data: URI pass through; a local file becomes a base64 data URI."""
    if not isinstance(v, str) or not v.strip():
        raise ProviderError("bad_input", "%s must be an https URL, a data: URI or a file path" % what)
    v = v.strip()
    low = v.lower()
    if low.startswith("https://"):
        return v
    if low.startswith("http://"):
        raise ProviderError("bad_input", "Vidu only takes https image URLs; %s is plain http: use https or a local file"
                            % what)
    if low.startswith("data:"):
        if not low.startswith("data:image/"):
            raise ProviderError("bad_input", "%s data: URI is not an image" % what)
        if len(v) > MAX_IMAGE_BYTES * 4 // 3 + 64:
            raise ProviderError("bad_input", "%s data: URI is too big (over %d MB): use an https URL"
                                % (what, MAX_IMAGE_BYTES // (1024 * 1024)))
        return v
    p = os.path.expanduser(v)
    if not os.path.isfile(p):
        raise ProviderError("bad_input", "%s file not found: %s" % (what, v[:200]))
    mime = mimetypes.guess_type(p)[0] or ""
    if mime not in ("image/png", "image/jpeg", "image/webp"):
        raise ProviderError("bad_input", "%s must be a PNG, JPEG or WebP file: %s" % (what, os.path.basename(p)))
    size = os.path.getsize(p)
    if size > MAX_IMAGE_BYTES:
        raise ProviderError("bad_input", "%s is %.1f MB; Vidu takes up to %d MB inline: use an https URL"
                            % (what, size / 1048576.0, MAX_IMAGE_BYTES // (1024 * 1024)))
    with open(p, "rb") as f:
        return "data:%s;base64,%s" % (mime, base64.b64encode(f.read()).decode())


def _opt(opts, *names):
    for n in names:
        if opts.get(n) is not None:
            return opts[n]
    return None


def _mode(info, opts):
    mode = _opt(opts, "mode")
    if mode is not None:
        mode = str(mode).strip().lower().replace("-", "_").replace("img", "image")
        mode = {"text2video": "text", "t2v": "text", "image2video": "image", "i2v": "image", "ref": "reference",
                "reference2video": "reference", "startend": "start_end", "start_end2video": "start_end",
                "keyframes": "start_end"}.get(mode, mode)
        if mode not in MODES:
            raise ProviderError("bad_input", "mode must be one of %s (got %r)" % (", ".join(MODES), opts.get("mode")))
    elif _opt(opts, "reference_images", "references"):
        mode = "reference"
    elif _opt(opts, "end_image", "last_frame"):
        mode = "start_end"
    elif _opt(opts, "image", "image_url", "start_image", "images"):
        mode = "image"
    else:
        mode = "text"
    if mode not in info["modes"]:
        if mode == "text":
            raise ProviderError("bad_input", "Vidu %s needs a start image (image to video): pass --image, or pick %s"
                                % (info["model"], ", ".join(m["id"] for m in MODELS if "text" in m["modes"])))
        raise ProviderError("bad_input", "Vidu %s has no %s mode (it has: %s)" % (info["model"], mode,
                                                                                 ", ".join(info["modes"])))
    return mode


def build_request(model, prompt, opts=None):
    """(endpoint, payload, mode) for a call; raises ProviderError(bad_input / not_found) before any network call."""
    info = resolve_model(model)
    opts = dict(opts or {})
    prompt = (prompt or "").strip() if isinstance(prompt, str) else ""
    mode = _mode(info, opts)
    payload = {"model": info["model"]}
    if mode in ("text", "reference") and not prompt:
        raise ProviderError("bad_input", "Vidu %s mode needs a text prompt" % mode)
    if prompt:
        if len(prompt) > 1500:
            raise ProviderError("bad_input", "the prompt is %d characters; Vidu takes up to 1500" % len(prompt))
        payload["prompt"] = prompt

    if mode == "image":
        img = _opt(opts, "image", "image_url", "start_image")
        if img is None and isinstance(opts.get("images"), (list, tuple)) and len(opts["images"]) == 1:
            img = opts["images"][0]
        if not img:
            raise ProviderError("bad_input", "image mode needs one start image (--image)")
        payload["images"] = [_image(img, "start image")]
    elif mode == "start_end":
        first = _opt(opts, "image", "start_image", "first_frame")
        last = _opt(opts, "end_image", "last_frame")
        if not first or not last:
            raise ProviderError("bad_input", "start_end mode needs a start image (--image) and an end image (end_image)")
        payload["images"] = [_image(first, "start image"), _image(last, "end image")]
    elif mode == "reference":
        refs = _opt(opts, "reference_images", "references", "images")
        if isinstance(refs, str):
            refs = [refs]
        if not isinstance(refs, (list, tuple)) or not refs:
            raise ProviderError("bad_input", "reference mode needs 1 to %d reference images" % info["refs"])
        if len(refs) > info["refs"]:
            raise ProviderError("bad_input", "Vidu %s takes at most %d reference images (got %d)"
                                % (info["model"], info["refs"], len(refs)))
        payload["images"] = [_image(r, "reference image %d" % (i + 1)) for i, r in enumerate(refs)]

    dur = _opt(opts, "duration", "seconds")
    if dur is None:
        dur = info["default_duration"]
    try:
        dur = int(str(dur).rstrip("s")) if not isinstance(dur, bool) else None
    except (TypeError, ValueError):
        dur = None
    if dur not in info["durations"]:
        raise ProviderError("bad_input", "Vidu %s video length must be %s seconds (got %r)"
                            % (info["model"], " or ".join(str(d) for d in info["durations"]), _opt(opts, "duration", "seconds")))
    payload["duration"] = dur

    res = _opt(opts, "resolution")
    if res is not None:
        res = str(res).strip().lower()
        if not res.endswith("p"):
            res += "p"
        if res not in info["resolutions"]:
            raise ProviderError("bad_input", "Vidu %s resolution must be one of %s (got %r)"
                                % (info["model"], ", ".join(info["resolutions"]), opts.get("resolution")))
        if info["model"] == "vidu2.0" and res == "1080p" and dur != 4:
            raise ProviderError("bad_input", "Vidu 2.0 makes 1080p only for 4 second videos")
        payload["resolution"] = res

    ratio = _opt(opts, "ratio", "aspect_ratio")
    if ratio is not None:
        if mode not in ("text", "reference"):
            raise ProviderError("bad_input", "ratio applies to text and reference mode only (image mode follows the image)")
        if str(ratio) not in info["ratios"]:
            raise ProviderError("bad_input", "Vidu ratio must be one of %s (got %r)" % (", ".join(info["ratios"]), ratio))
        payload["aspect_ratio"] = str(ratio)

    move = _opt(opts, "movement", "movement_amplitude")
    if move is not None:
        move = str(move).strip().lower()
        if move not in ("auto", "small", "medium", "large"):
            raise ProviderError("bad_input", "movement must be auto, small, medium or large (got %r)" % move)
        payload["movement_amplitude"] = move

    style = _opt(opts, "style")
    if style is not None:
        if mode != "text":
            raise ProviderError("bad_input", "style applies to text mode only")
        if str(style).lower() not in ("general", "anime"):
            raise ProviderError("bad_input", "style must be general or anime (got %r)" % style)
        payload["style"] = str(style).lower()

    if opts.get("seed") is not None:
        try:
            if isinstance(opts["seed"], bool):
                raise ValueError
            payload["seed"] = int(opts["seed"])
        except (TypeError, ValueError):
            raise ProviderError("bad_input", "seed must be an integer")
        if not 0 <= payload["seed"] < 2 ** 31:
            raise ProviderError("bad_input", "seed must be between 0 and 2147483647")
    if opts.get("bgm") is not None:
        if not isinstance(opts["bgm"], bool):
            raise ProviderError("bad_input", "bgm must be true or false")
        payload["bgm"] = opts["bgm"]
    return _ENDPOINT[mode], payload, mode


# ------------------------------------------------------------------ out dir + download
def _check_out_dir(out_dir):
    if not out_dir:
        return None
    d = os.path.abspath(os.path.expanduser(str(out_dir)))
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        raise ProviderError("bad_input", "cannot write results to %s: %s" % (d, e.strerror or e))
    if not os.path.isdir(d) or not os.access(d, os.W_OK):
        raise ProviderError("bad_input", "cannot write results to %s: not a writable folder" % d)
    return d


def _download(http, url, out_dir, idx, tid, sleep):
    """GET a result URL WITHOUT the key into out_dir -> (path, bytes). Errors keep the job."""
    try:
        contract._check_url(url)
    except ValueError:
        raise ProviderError("provider", "Vidu gave a result link that is not https; not downloading it (job %s)" % tid,
                            job=tid)
    last = None
    for attempt in range(DOWNLOAD_RETRIES + 1):
        try:
            status, _h, data = http("GET", url, {"User-Agent": "logicpacks-lpc"}, None, contract.DOWNLOAD_TIMEOUT)
        except Exception as e:
            last = ProviderError("network", "could not download the Vidu result (%s); the task %s is done at Vidu, "
                                 "fetch it again with resume" % (type(e).__name__, tid), job=tid)
        else:
            if status == 200 and data:
                if len(data) > MAX_DOWNLOAD:
                    raise ProviderError("provider", "the Vidu result is bigger than %d MB (job %s)"
                                        % (MAX_DOWNLOAD // 1048576, tid), job=tid)
                safe = contract._safe_part(tid, 16) or "task"
                path = contract._free_name(out_dir, "vidu-%s-%d" % (safe, idx),
                                           contract._ext_of("video/mp4", url, "video"))
                tmp = path + ".part"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
                return path, len(data)
            last = ProviderError("provider", "downloading the Vidu result failed (HTTP %s; job %s)" % (status, tid),
                                 status=status, job=tid)
            if status is not None and 400 <= int(status) < 500 and int(status) != 429:
                break                                         # an expired link will not come back
        if attempt < DOWNLOAD_RETRIES:
            sleep(BACKOFF_START * (attempt + 1))
    raise last


# ------------------------------------------------------------------ calls
def _need_key(key):
    if not isinstance(key, str) or not key.strip():
        raise ProviderError("no_key", "no Vidu API key: set %s (or `lpc keys add %s`), or use LogicPacks credits"
                            % (KEY_ENV, KEY_ENV))
    return key.strip()


def _task_id(job):
    tid = job.get("id") or job.get("task_id") if isinstance(job, dict) else job
    if tid is None or not str(tid).strip() or not re.match(r"^[A-Za-z0-9_\-]{1,80}$", str(tid).strip()):
        raise ProviderError("bad_input", "a Vidu task id is letters, digits, - and _ (got %r)" % (str(tid)[:80],))
    return str(tid).strip()


def _interval(opts):
    v = opts.get("poll_interval", opts.get("poll_every", DEFAULT_POLL_INTERVAL))
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "poll_interval must be a number of seconds, got %r" % (v,))
    if v != v or v < 0:
        raise ProviderError("bad_input", "poll_interval must be a positive number of seconds")
    return max(MIN_POLL_INTERVAL, v)


def _timeout(t):
    try:
        t = float(t)
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "timeout must be a number of seconds, got %r" % (t,))
    if t != t or t <= 0:
        raise ProviderError("bad_input", "timeout must be more than 0 seconds")
    return t


def _resume_hint(tid):
    return ("the task is still running at Vidu and is kept (not cancelled): pick it up with "
            "`python -m lp.mediaprov.vidu fetch %s`, or cancel it while queued with `... cancel %s`" % (tid, tid))


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900):
    """Make a Vidu video with the user's own key and wait for it."""
    key = _need_key(key)
    opts = dict(opts or {})
    info = resolve_model(model)
    endpoint, payload, mode = build_request(info["id"], prompt, opts)
    interval, timeout = _interval(opts), _timeout(timeout)
    out_dir = _check_out_dir(opts.get("out_dir"))        # checked before the paid call
    base = base_url()
    http = http or _urllib_http
    clock = _Clock(sleep)

    status, created = _call(http, "POST", "%s/%s" % (base, endpoint), key, payload, clock)
    if not 200 <= status < 300:
        raise _status_error(status, created, key)
    tid = created.get("task_id") or created.get("id")
    if not isinstance(tid, (str, int)) or isinstance(tid, bool) or not str(tid).strip():
        raise _err("provider", "Vidu did not return a task id%s" % ((": " + _detail(created)) if _detail(created) else ""),
                   key, status)
    tid = str(tid).strip()
    st = str(created.get("state") or "").lower()
    if st == "failed":
        raise _failed(created, tid, key)
    return _wait(http, base, key, tid, info, mode, out_dir, clock, interval, timeout, sleep)


def resume(job, key, opts=None, http=None, sleep=time.sleep, timeout=900):
    """Wait for (or just fetch) a Vidu task that already exists, e.g. the job a timeout kept. No new paid task."""
    key = _need_key(key)
    opts = dict(opts or {})
    tid = _task_id(job)
    info = model_info(opts.get("model")) or {"id": "own:vidu/" + str(opts.get("model") or "unknown"), "model": None}
    interval, timeout = _interval(opts), _timeout(timeout)
    out_dir = _check_out_dir(opts.get("out_dir"))
    return _wait(http or _urllib_http, base_url(), key, tid, info, opts.get("mode"), out_dir, _Clock(sleep),
                 interval, timeout, sleep)


def _failed(task, tid, key):
    code = task.get("err_code") or task.get("reason") or ""
    code = code if isinstance(code, str) else json.dumps(code)[:80]
    why = task.get("err_msg") or task.get("message") or ""
    why = why if isinstance(why, str) else json.dumps(why)[:200]
    text = "%s %s" % (code, why)
    ecode = _classify(text)
    if ecode is None:
        low = text.lower()
        if "format" in low or "invalid" in low or "param" in low or "size" in low or "resolution" in low:
            ecode = "bad_input"
        else:
            ecode = "provider"
    if ecode == "auth":
        ecode = "provider"                     # the key worked to make the task; a failure later is not a key problem
    detail = ", ".join(x for x in (code, why) if x) or "no reason given"
    return _err(ecode, "Vidu task %s failed: %s" % (tid, detail[:300]), key, job=tid)


def _wait(http, base, key, tid, info, mode, out_dir, clock, interval, timeout, sleep):
    url = "%s/tasks/%s/creations" % (base, urllib.parse.quote(tid, safe=""))
    last = "created"
    while True:
        status, task = _call(http, "GET", url, key, None, clock, job=tid, retry_transient=True, deadline=timeout)
        if status in (401, 403) and _classify(_detail(task)) != "quota":
            raise _status_error(status, task, key, tid, "the status check")
        if status == 404:
            raise _err("provider", "Vidu has no task %s (expired or another account's)" % tid, key, 404, tid)
        if not 200 <= status < 300:
            raise _status_error(status, task, key, tid, "the status check")
        st = task.get("state")
        st = str(st).lower() if isinstance(st, str) else ""
        last = st or last
        if st == "success":
            return _result(task, info, mode, tid, key, http, out_dir, sleep)
        if st == "failed":
            raise _failed(task, tid, key)
        if st in ("cancelled", "canceled"):
            raise _err("provider", "Vidu task %s was cancelled" % tid, key, job=tid)
        if st not in _RUNNING:
            raise _err("provider", "Vidu task %s has an unknown state %r" % (tid, st[:40]), key, job=tid)
        if clock.elapsed() + interval > timeout:
            raise _err("timeout", "Vidu task %s not done after %ds (last state %s); it is kept, not cancelled"
                       % (tid, int(timeout), last), key, job=tid, hint=_resume_hint(tid))
        clock.sleep(interval)


def _result(task, info, mode, tid, key, http, out_dir, sleep):
    creations = task.get("creations")
    if isinstance(creations, dict):
        creations = [creations]
    if not isinstance(creations, list):
        creations = []
    files = []
    for c in creations:
        if not isinstance(c, dict):
            continue
        url = c.get("url") or c.get("watermarked_url")
        if not isinstance(url, str) or not url.strip():
            continue
        f = {"url": url.strip(), "mime": "video/mp4", "kind": "video"}
        if isinstance(c.get("cover_url"), str) and c["cover_url"].startswith("https://"):
            f["cover_url"] = c["cover_url"]
        if out_dir:
            f["path"], f["bytes"] = _download(http, f["url"], out_dir, len(files), tid, sleep)
        files.append(f)
    if not files:
        raise _err("provider", "Vidu task %s succeeded without a video link" % tid, key, job=tid)
    out = {"files": files, "job": tid, "provider": _PID, "model": info["id"], "kind": "video", "status": "success",
           "mode": mode}
    cr = task.get("credits")
    if isinstance(cr, (int, float)) and not isinstance(cr, bool):
        out["provider_credits"] = cr          # Vidu's own credits this task used (not LogicPacks credits)
    return json.loads(redact(json.dumps(out), key))


def cancel(job, key, http=None, sleep=time.sleep):
    """Cancel a Vidu task. True when Vidu accepted it or the task is gone; Vidu cancels only queued tasks."""
    key = _need_key(key)
    tid = _task_id(job)
    http = http or _urllib_http
    status, data = _call(http, "POST", "%s/tasks/%s/cancel" % (base_url(), urllib.parse.quote(tid, safe="")), key,
                         {"id": tid}, _Clock(sleep), job=tid, retry_transient=True)
    if 200 <= status < 300 or status == 404:
        return True
    if status in (400, 409, 422):
        return False                            # already running or finished: Vidu will not cancel it
    raise _status_error(status, data, key, tid, "the cancel")


# ------------------------------------------------------------------ python -m lp.mediaprov.vidu
def _key_from_env():
    v = os.environ.get(KEY_ENV)
    if isinstance(v, str) and v.strip():
        return v.strip()
    if os.environ.get("LP_MEDIAPROV_NO_VAULT"):
        return None
    try:
        from ..ownmedia import _vault_get
        v = _vault_get(KEY_ENV)
    except Exception:
        return None
    return v.strip() if isinstance(v, str) and v.strip() else None


def _emit(obj, as_json):
    if as_json:
        sys.stdout.write(json.dumps(obj) + "\n")
    elif obj.get("ok"):
        for f in obj.get("files") or []:
            sys.stdout.write("%s\n" % (f.get("path") or f.get("url")))
        if obj.get("models"):
            for m in obj["models"]:
                sys.stdout.write("%-22s %s\n" % (m["id"], m["note"]))
        if "cancelled" in obj:
            sys.stdout.write("cancelled\n" if obj["cancelled"] else "not cancelled (already running or done)\n")
    else:
        e = obj["error"]
        sys.stderr.write("error: %s\n" % e["message"])
        if e.get("hint"):
            sys.stderr.write("hint: %s\n" % e["hint"])
    sys.stdout.flush()


def _fail(e, key, command, as_json):
    me = contract.error_from(e, _PID, getattr(e, "model", None), contract.secrets_of(key), label=_LABEL,
                             keys=PROVIDER["keys"])
    hint = getattr(e, "hint", None) or me.hint
    name, code = contract.EXIT_FOR[me.code]
    _emit({"ok": False, "command": command, "exit_code": code, "provider_code": me.code, "provider": _PID,
           "job": me.job, "error": {"code": name, "message": me.message, "hint": redact(hint, key)}}, as_json)
    return code


def main(argv=None):
    """python -m lp.mediaprov.vidu models | gen MODEL PROMPT [...] | fetch TASK | cancel TASK   (--json everywhere).
    Exit codes follow lp/lpc/out.py: 0 ok, 1 provider/refused, 2 usage, 6 not_found, 7 limit (credits/rate),
    9 no key, 11 timeout (job kept), 12 network, 13 forbidden (key refused)."""
    import argparse
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv

    class _P(argparse.ArgumentParser):
        def error(self, message):
            raise ProviderError("bad_input", message)

    ap = _P(prog="python -m lp.mediaprov.vidu", description="Vidu video on your own key (VIDU_API_KEY)")
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("models")
    s.add_argument("--json", action="store_true")
    g = sub.add_parser("gen")
    g.add_argument("model")
    g.add_argument("prompt", nargs="?", default="")
    for flag in ("--mode", "--image", "--end-image", "--seconds", "--resolution", "--ratio", "--movement", "--style",
                 "--seed", "--out-dir", "--poll-interval"):
        g.add_argument(flag)
    g.add_argument("--reference", action="append")
    g.add_argument("--timeout", default="900")
    g.add_argument("--json", action="store_true")
    for name in ("fetch", "cancel"):
        f = sub.add_parser(name)
        f.add_argument("task")
        f.add_argument("--model")
        f.add_argument("--out-dir")
        f.add_argument("--timeout", default="900")
        f.add_argument("--poll-interval")
        f.add_argument("--json", action="store_true")
    key = None
    try:
        a = ap.parse_args(argv)
        if a.cmd in (None, "models"):
            _emit({"ok": True, "provider": _PID, "models": [dict(m) for m in MODELS]}, as_json)
            return 0
        key = _key_from_env()
        if a.cmd == "gen":
            opts = {"mode": a.mode, "image": a.image, "end_image": a.end_image, "reference_images": a.reference,
                    "duration": a.seconds, "resolution": a.resolution, "ratio": a.ratio, "movement": a.movement,
                    "style": a.style, "seed": a.seed, "out_dir": a.out_dir or os.getcwd(),
                    "poll_interval": a.poll_interval}
            r = generate(a.model, a.prompt, {k: v for k, v in opts.items() if v is not None}, key, timeout=a.timeout)
        elif a.cmd == "fetch":
            opts = {"model": a.model, "out_dir": a.out_dir or os.getcwd(), "poll_interval": a.poll_interval}
            r = resume(a.task, key, {k: v for k, v in opts.items() if v is not None}, timeout=a.timeout)
        else:
            r = {"job": _task_id(a.task), "cancelled": cancel(a.task, key)}
        _emit(dict(r, ok=True, command="vidu " + a.cmd), as_json)
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as e:              # never a traceback for an agent; messages are scrubbed
        return _fail(e, key, "vidu", as_json)


if __name__ == "__main__":
    raise SystemExit(main())
