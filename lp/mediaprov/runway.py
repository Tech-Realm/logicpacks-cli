"""Runway own-key adapter (image -> video with gen4_turbo, text -> image with gen4_image). Stdlib only.

Contract (shared by every lp/mediaprov module):

    PROVIDER     {"id": "runway", "label", "keys": [env/vault names], "base"}
    MODELS       [{id: "own:runway/<model>", provider, api, model, kind: "video" | "image", label, note, ratios, images, ...}]
                 shaped like deployd/m-init/m70/web/own_models.json entries (video ones add durations).
    ProviderError(code, message, status=None, job=None)  code is one of CODES: auth | quota | refused | bad_input | timeout | provider.
                 .code, .message (never holds the key), .status (HTTP status or None), .job (Runway task id or None).
                 Every error raised after the task exists carries .job, so the caller can look it up or cancel(job, key).
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900)
                 -> {"files": [{"url", "mime", "path"?}], "job": "<task id>", "provider": "runway",
                     "model": "own:runway/<model>", "kind": "video" | "image", "status": "SUCCEEDED"}
    cancel(job, key, http=None, sleep=time.sleep) -> bool   cancel a running task / delete a finished one (job = task id).

model    "own:runway/gen4_turbo" (or the bare "gen4_turbo"), "own:runway/gen4_image".
prompt   gen4_turbo: optional motion text; gen4_image: required.
opts     image / prompt_image  start image for video: an https URL, a data: URI or a local file path (REQUIRED for gen4_turbo)
         ratio                 e.g. "1280:720" (video default) / "1920:1080" (image default)
         duration              video seconds, 5 or 10 (default 5)
         seed                  int
         reference_images      image: list of https URLs/paths (or {"uri","tag"} dicts)
         out_dir               if set, results are downloaded there and each file gets a "path"
         poll_interval         seconds between task polls (default 5; never less than 5, as Runway asks)
key      the user's Runway API key; it goes only into the Authorization header and is cut out of every error (redact()).
http     optional transport: http(method, url, headers, body_bytes_or_None, timeout) -> (status, headers_dict, body_bytes).
         Raise OSError for "could not connect". The default one never follows a redirect while it carries the key.
sleep    injectable for tests; every second slept (polls and 429 backoff) counts toward timeout. On timeout the task is
         cancelled, best effort, and the message says whether that worked.

The API base is https://api.dev.runwayml.com/v1; LP_MEDIAPROV_RUNWAY_BASE points it elsewhere (a fake server in tests).
Plain http:// is refused except on loopback, so the key never travels in the clear.

Runway task states: PENDING, THROTTLED (queued by Runway's concurrency limit: keep waiting), RUNNING, SUCCEEDED, FAILED, CANCELLED.
HTTP 429 is retried with bounded exponential backoff (Retry-After honoured), then ProviderError("quota").
While polling, 5xx and network failures are retried a bounded number of times too (the task keeps running at Runway).
The create call is never retried on 5xx / network errors, so one request never makes two paid tasks.
"""
import base64
import json
import mimetypes
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BASE = "https://api.dev.runwayml.com/v1"
BASE_ENV = "LP_MEDIAPROV_RUNWAY_BASE"
API_VERSION = "2024-11-06"

PROVIDER = {
    "id": "runway",
    "label": "Runway",
    "keys": ["RUNWAYML_API_SECRET", "RUNWAY_API_KEY"],
    "base": DEFAULT_BASE,
}
_PID = PROVIDER["id"]

_VIDEO_RATIOS = ["1280:720", "720:1280", "1104:832", "832:1104", "960:960", "1584:672"]
_IMAGE_RATIOS = ["1920:1080", "1080:1920", "1024:1024", "1360:768", "1080:1080", "1168:880", "1440:1080", "1080:1440",
                 "1808:768", "2112:912", "1280:720", "720:1280", "720:720", "960:720", "720:960", "1680:720"]

MODELS = [
    {"id": "own:runway/gen4_turbo", "provider": _PID, "api": _PID, "model": "gen4_turbo", "kind": "video",
     "label": "Runway Gen-4 Turbo", "note": "image to video (needs a start image)", "ratios": list(_VIDEO_RATIOS),
     "images": 1, "endpoint": "image_to_video", "needs_image": True, "durations": [5, 10], "default_duration": 5},
    {"id": "own:runway/gen4_image", "provider": _PID, "api": _PID, "model": "gen4_image", "kind": "image",
     "label": "Runway Gen-4 Image", "note": "text to image, up to 3 reference images", "ratios": list(_IMAGE_RATIOS),
     "images": 3, "endpoint": "text_to_image", "needs_image": False},
]
_BY_NAME = {m["model"]: m for m in MODELS}

CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")

MAX_429_RETRIES = 5
BACKOFF_START = 2.0
BACKOFF_MAX = 30.0
POLL_RETRIES = 4            # transient 5xx / network answers in a row while polling before giving up
MIN_POLL_INTERVAL = 5.0     # Runway asks clients to poll no faster than every 5 s
MAX_DATA_URI = 5 * 1024 * 1024  # Runway's limit for a data: URI (encoded size); bigger images need an https URL

_REFUSAL_WORDS = ("moderation", "moderated", "safety", "unsafe", "blocked", "policy", "prohibited", "nsfw",
                  "inappropriate", "violat", "content filter", "flagged")
_QUOTA_WORDS = ("credit", "quota", "insufficient", "balance", "billing", "out of funds", "payment")


class ProviderError(Exception):
    """A Runway call that did not give files. code: auth | quota | refused | bad_input | timeout | provider."""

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
        return {"code": self.code, "message": self.message, "status": self.status, "job": self.job, "provider": _PID}


def redact(text, key):
    """Cut the key, and any 8+ character piece of it (prefix, middle or suffix echoes), out of text."""
    s = "" if text is None else str(text)
    k = str(key or "")
    if k:
        s = s.replace(k, "[redacted]")
        n = 8
        if len(k) >= n:
            mask = [False] * len(s)
            for i in range(len(k) - n + 1):
                frag = k[i:i + n]
                j = s.find(frag)
                while j != -1:
                    for p in range(j, j + n):
                        mask[p] = True
                    j = s.find(frag, j + 1)
            if any(mask):
                out, i = [], 0
                while i < len(s):
                    if mask[i]:
                        while i < len(s) and mask[i]:
                            i += 1
                        out.append("[redacted]")
                    else:
                        out.append(s[i])
                        i += 1
                s = "".join(out)
    s = re.sub(r"(?i)(bearer\s+)(?!\[redacted\])[^\s\"',}]+", r"\1[redacted]", s)
    return s


def _err(code, message, key, status=None, job=None):
    return ProviderError(code, redact(message, key), status=status, job=job)


def model_info(model):
    """The MODELS entry for 'own:runway/<model>' or '<model>', or None."""
    name = str(model or "").strip()
    if name.startswith("own:"):
        name = name[4:]
    if name.startswith(_PID + "/"):
        name = name[len(_PID) + 1:]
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
    """Never follow a redirect: it would carry the Authorization header to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_KEYED_OPENER = urllib.request.build_opener(_NoRedirect)
_PLAIN_OPENER = urllib.request.build_opener()


def _urllib_http(method, url, headers, body, timeout):
    keyed = any(k.lower() == "authorization" for k in (headers or {}))
    opener = _KEYED_OPENER if keyed else _PLAIN_OPENER  # result downloads carry no key and may redirect to a CDN
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        try:
            data = e.read()
        except Exception:
            data = b""
        return e.code, dict(e.headers.items()) if e.headers else {}, data
    except urllib.error.URLError as e:
        raise OSError(str(getattr(e, "reason", e)))
    except socket.timeout as e:
        raise OSError("no answer in %ss (%s)" % (timeout, e))


def _headers(key, with_body=False):
    h = {"Authorization": "Bearer " + key, "X-Runway-Version": API_VERSION, "Accept": "application/json",
         "User-Agent": "logicpacks-lpc"}
    if with_body:
        h["Content-Type"] = "application/json"
    return h


def _parse(body):
    """Any reply body -> dict (a JSON non-object lands in {"_value": ...}, text in {"_text": ...})."""
    if isinstance(body, dict):
        return body
    if body is None:
        return {}
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    body = str(body).strip()
    if not body:
        return {}
    try:
        v = json.loads(body)
    except ValueError:
        return {"_text": body[:500]}
    return v if isinstance(v, dict) else {"_value": v}


def _detail(data):
    for k in ("error", "message", "failure", "detail", "_text"):
        v = data.get(k) if isinstance(data, dict) else None
        if not v:
            continue
        return (v if isinstance(v, str) else json.dumps(v))[:300]
    return ""


def _has(text, words):
    t = (text or "").lower()
    return any(w in t for w in words)


def _status_error(status, data, key, job=None, what="the request"):
    msg = _detail(data)
    tail = (": " + msg) if msg else ""
    if status in (401, 403):
        return _err("auth", "Runway refused the API key (HTTP %d)%s. Check your Runway key (dev.runwayml.com)." % (status, tail),
                    key, status, job)
    if status == 402 or (status in (400, 422) and _has(msg, _QUOTA_WORDS)):
        return _err("quota", "Runway says the account is out of credits (HTTP %d)%s" % (status, tail), key, status, job)
    if status == 429:
        return _err("quota", "Runway kept answering 429 (rate limited) after %d retries: try again later%s" % (MAX_429_RETRIES, tail),
                    key, status, job)
    if status in (400, 422):
        if _has(msg, _REFUSAL_WORDS):
            return _err("refused", "Runway refused %s%s" % (what, tail), key, status, job)
        return _err("bad_input", "Runway rejected %s (HTTP %d)%s" % (what, status, tail), key, status, job)
    if 300 <= status < 400:
        return _err("provider", "Runway answered with a redirect (HTTP %d); not following it with your key. Check %s."
                    % (status, BASE_ENV), key, status, job)
    if status == 404:
        return _err("provider", "Runway has no such endpoint or task (HTTP 404)%s. Check the API base (%s)." % (tail, BASE_ENV),
                    key, status, job)
    return _err("provider", "Runway answered HTTP %d%s" % (status, tail), key, status, job)


class _Clock:
    """Time spent sleeping (polls and backoff) counted against the task's timeout."""

    def __init__(self, sleep):
        self._sleep = sleep
        self.slept = 0.0
        self.t0 = time.monotonic()

    def sleep(self, s):
        self._sleep(s)
        self.slept += s

    def elapsed(self):
        return max(self.slept, time.monotonic() - self.t0)


def _call(http, method, url, key, payload, clock, job=None, retry_transient=False, net_timeout=60, deadline=None):
    """One API call. 429 always gets bounded backoff; 5xx and network failures get it only when retry_transient
    (polls, cancels), never for a create. Returns (status, dict) for 2xx; raises ProviderError (with job) otherwise."""
    body = json.dumps(payload).encode() if payload is not None else None
    delay = BACKOFF_START
    r429 = transient = 0
    while True:
        try:
            status, headers, data = http(method, url, _headers(key, body is not None), body, net_timeout)
            status = int(status)
        except Exception as e:  # transport failure: never echo the request (it carries the key)
            if retry_transient and transient < POLL_RETRIES and (deadline is None or clock.elapsed() + delay <= deadline):
                transient += 1
                clock.sleep(delay)
                delay = min(delay * 2, BACKOFF_MAX)
                continue
            host = urllib.parse.urlsplit(url).hostname
            raise _err("provider", "could not reach Runway at %s (%s: %s)" % (host, type(e).__name__, e), key, job=job)
        if status == 429:
            if r429 < MAX_429_RETRIES and (deadline is None or clock.elapsed() + delay <= deadline):
                r429 += 1
                clock.sleep(_retry_after(headers, delay))
                delay = min(delay * 2, BACKOFF_MAX)
                continue
            raise _status_error(status, _parse(data), key, job)
        if status >= 500 and retry_transient and transient < POLL_RETRIES and (deadline is None or clock.elapsed() + delay <= deadline):
            transient += 1
            clock.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)
            continue
        parsed = _parse(data)
        if 200 <= status < 300 and "_text" in parsed:
            raise _err("provider", "Runway sent a reply that is not JSON (HTTP %d)" % status, key, status, job)
        return status, parsed


def _retry_after(headers, fallback):
    for k, v in (headers or {}).items():
        if k.lower() == "retry-after":
            try:
                return max(0.0, min(float(v), BACKOFF_MAX))
            except ValueError:
                pass
    return fallback


def _image_uri(v, what="image"):
    """https URL / data URI pass through; a local file becomes a data URI (within Runway's size limit)."""
    if not isinstance(v, str) or not v.strip():
        raise ProviderError("bad_input", "%s must be an https URL, a data: URI or a file path" % what)
    v = v.strip()
    low = v.lower()
    if low.startswith("https://"):
        return v
    if low.startswith("http://"):
        raise ProviderError("bad_input", "Runway only takes https image URLs; %s is plain http: use https or a local file" % what)
    if low.startswith("data:"):
        if len(v) > MAX_DATA_URI:
            raise ProviderError("bad_input", "%s data: URI is bigger than Runway's %d MB limit: use an https URL"
                                % (what, MAX_DATA_URI // (1024 * 1024)))
        return v
    p = os.path.expanduser(v)
    if not os.path.isfile(p):
        raise ProviderError("bad_input", "%s file not found: %s" % (what, v))
    mime = mimetypes.guess_type(p)[0] or "image/png"
    if not mime.startswith("image/"):
        raise ProviderError("bad_input", "not an image file: %s" % v)
    size = os.path.getsize(p)
    prefix = "data:%s;base64," % mime
    if len(prefix) + 4 * ((size + 2) // 3) > MAX_DATA_URI:
        raise ProviderError("bad_input", "%s file is too big to send inline (%.1f MB; Runway takes up to %d MB encoded): "
                            "use an https URL" % (what, size / (1024.0 * 1024), MAX_DATA_URI // (1024 * 1024)))
    with open(p, "rb") as f:
        return prefix + base64.b64encode(f.read()).decode()


def resolve_model(model):
    """The full model id for 'own:runway/<model>' or '<model>'; ProviderError(bad_input) for an unknown one."""
    info = model_info(model)
    if not info:
        raise ProviderError("bad_input", "unknown Runway model %r; known: %s" % (model, ", ".join(m["id"] for m in MODELS)))
    return info["id"]


def build_request(model, prompt, opts):
    """(endpoint, payload) for a model; raises bad_input before any network call."""
    info = model_info(resolve_model(model))
    name = info["model"]
    opts = opts or {}
    prompt = (prompt or "").strip()
    if info["endpoint"] == "image_to_video":
        img = opts.get("image") or opts.get("prompt_image") or opts.get("promptImage")
        if not img:
            raise ProviderError("bad_input", "Runway %s needs a start image (image to video): pass an image URL or file "
                                "(opts image / --image)" % name)
        payload = {"model": name, "promptImage": _image_uri(img, "start image"), "ratio": opts.get("ratio") or "1280:720"}
        dur = opts.get("duration", info["default_duration"])
        try:
            dur = int(dur)
        except (TypeError, ValueError):
            raise ProviderError("bad_input", "duration must be 5 or 10 seconds")
        if dur not in info["durations"]:
            raise ProviderError("bad_input", "Runway video duration must be 5 or 10 seconds (got %s)" % dur)
        payload["duration"] = dur
        if prompt:
            payload["promptText"] = prompt[:1000]
    else:
        if not prompt:
            raise ProviderError("bad_input", "Runway %s needs a text prompt" % name)
        payload = {"model": name, "promptText": prompt[:1000], "ratio": opts.get("ratio") or "1920:1080"}
        refs = []
        for i, r in enumerate(opts.get("reference_images") or []):
            if isinstance(r, dict):
                ref = {"uri": _image_uri(r.get("uri") or r.get("url"), "reference image"), "tag": r.get("tag") or "ref%d" % (i + 1)}
            else:
                ref = {"uri": _image_uri(r, "reference image"), "tag": "ref%d" % (i + 1)}
            refs.append(ref)
        if len(refs) > info["images"]:
            raise ProviderError("bad_input", "Runway %s takes at most %d reference images" % (name, info["images"]))
        if refs:
            payload["referenceImages"] = refs
    if opts.get("seed") is not None:
        try:
            payload["seed"] = int(opts["seed"])
        except (TypeError, ValueError):
            raise ProviderError("bad_input", "seed must be an integer")
    return info["endpoint"], payload


def _ext_for(kind, url):
    path = urllib.parse.urlsplit(url).path
    ext = os.path.splitext(path)[1].lower()
    if ext and len(ext) <= 5 and ext[1:].isalnum():
        return ext
    return ".mp4" if kind == "video" else ".png"


def _download(http, url, out_dir, idx, kind, job_id):
    os.makedirs(out_dir, exist_ok=True)
    try:
        status, _h, data = http("GET", url, {"User-Agent": "logicpacks-lpc"}, None, 300)
    except Exception as e:
        raise ProviderError("provider", "could not download the Runway result (%s)" % type(e).__name__, job=job_id)
    if status != 200 or not data:
        raise ProviderError("provider", "downloading the Runway result failed (HTTP %s)" % status, status, job=job_id)
    safe = "".join(c for c in job_id if c.isalnum() or c in "-_")[:12] or "task"
    path = os.path.join(out_dir, "runway-%s-%d%s" % (safe, idx, _ext_for(kind, url)))
    with open(path, "wb") as f:
        f.write(data)
    return path


def _out_url(u):
    if isinstance(u, str) and u.strip():
        return u.strip()
    if isinstance(u, dict):
        for k in ("url", "uri"):
            if isinstance(u.get(k), str) and u[k].strip():
                return u[k].strip()
    return None


def cancel(job, key, http=None, sleep=time.sleep):
    """Cancel a running task (or delete a finished one). True when Runway accepted it or the task is already gone."""
    if not key or not str(key).strip():
        raise ProviderError("auth", "no Runway API key (add one: lpc keys own add runway, or set RUNWAYML_API_SECRET)")
    key = str(key).strip()
    tid = job.get("id") if isinstance(job, dict) else job
    if not tid:
        raise ProviderError("bad_input", "cancel needs a Runway task id")
    tid = str(tid)
    base = (job.get("base") if isinstance(job, dict) else None) or base_url()
    http = http or _urllib_http
    status, data = _call(http, "DELETE", "%s/tasks/%s" % (base, urllib.parse.quote(tid, safe="")), key, None, _Clock(sleep),
                         job=tid, retry_transient=True)
    if status in (200, 202, 204, 404):
        return True
    raise _status_error(status, data, key, tid, "the cancel")


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900):
    """Make a Runway video or image with the user's own key and wait for it."""
    if not key or not str(key).strip():
        raise ProviderError("auth", "no Runway API key: add yours (lpc keys own add runway, or set RUNWAYML_API_SECRET) "
                            "or use LogicPacks credits")
    key = str(key).strip()
    opts = dict(opts or {})
    mid = resolve_model(model)
    info = model_info(mid)
    endpoint, payload = build_request(mid, prompt, opts)
    http = http or _urllib_http
    base = base_url()
    try:
        interval = float(opts.get("poll_interval", MIN_POLL_INTERVAL))
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "poll_interval must be a number of seconds, got %r" % (opts.get("poll_interval"),))
    interval = max(MIN_POLL_INTERVAL, interval)
    timeout = float(timeout)
    clock = _Clock(sleep)

    status, created = _call(http, "POST", "%s/%s" % (base, endpoint), key, payload, clock)
    if not 200 <= status < 300:
        raise _status_error(status, created, key)
    tid = created.get("id")
    if not tid or not isinstance(tid, (str, int)):
        raise _err("provider", "Runway did not return a task id: %s" % (_detail(created) or str(created)[:200]), key, status)
    tid = str(tid)
    last = "PENDING"
    task_url = "%s/tasks/%s" % (base, urllib.parse.quote(tid, safe=""))

    while True:
        status, task = _call(http, "GET", task_url, key, None, clock, job=tid, retry_transient=True, deadline=timeout)
        if status == 404:
            raise _err("provider", "Runway task %s disappeared (deleted or expired)" % tid, key, 404, tid)
        if not 200 <= status < 300:
            raise _status_error(status, task, key, tid, "the status check")
        if "_value" in task or "_text" in task:
            raise _err("provider", "Runway sent a task reply that is not an object for task %s" % tid, key, status, tid)
        st = task.get("status")
        st = str(st).upper() if isinstance(st, str) else ""
        last = st or last
        if st == "SUCCEEDED":
            return _result(task, info, tid, key, http, opts)
        if st == "FAILED":
            why = task.get("failure") or "no reason given"
            why = why if isinstance(why, str) else json.dumps(why)[:300]
            code = task.get("failureCode")
            code = code if isinstance(code, str) else ""
            low = code + " " + why
            if _has(low, _REFUSAL_WORDS) or code.upper().startswith("SAFETY"):
                ecode = "refused"
            elif _has(low, _QUOTA_WORDS):
                ecode = "quota"
            elif code.upper().startswith("INPUT") or "input" in low.lower():
                ecode = "bad_input"
            else:
                ecode = "provider"
            raise _err(ecode, "Runway task %s failed: %s%s" % (tid, why, " (%s)" % code if code else ""), key, job=tid)
        if st == "CANCELLED":
            raise _err("provider", "Runway task %s was cancelled" % tid, key, job=tid)
        if st not in ("PENDING", "THROTTLED", "RUNNING", ""):
            raise _err("provider", "Runway task %s has unknown status %r" % (tid, st[:40]), key, job=tid)
        if clock.elapsed() + interval > timeout:
            try:
                gone = cancel(tid, key, http, sleep)
            except ProviderError:
                gone = False
            tail = "cancelled it" if gone else "could not cancel it, so it may still finish (and bill) in your Runway account"
            raise _err("timeout", "Runway task %s not done after %ds (last status %s); %s" % (tid, int(timeout), last, tail),
                       key, job=tid)
        clock.sleep(interval)


def _result(task, info, tid, key, http, opts):
    outs = task.get("output")
    if isinstance(outs, (str, dict)):
        outs = [outs]
    if not isinstance(outs, list) or not outs:
        raise _err("provider", "Runway task %s succeeded without output" % tid, key, job=tid)
    kind = info["kind"]
    files = []
    for i, u in enumerate(outs):
        url = _out_url(u)
        if not url:
            raise _err("provider", "Runway task %s gave an output that is not a URL" % tid, key, job=tid)
        f = {"url": url, "mime": mimetypes.guess_type(urllib.parse.urlsplit(url).path)[0]
             or ("video/mp4" if kind == "video" else "image/png")}
        if opts.get("out_dir"):
            f["path"] = _download(http, url, opts["out_dir"], i, kind, tid)
        files.append(f)
    return {"files": files, "job": tid, "provider": _PID, "model": info["id"], "kind": kind, "status": "SUCCEEDED"}
