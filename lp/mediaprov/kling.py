"""Kling (klingai.com) own-key video adapter. Stdlib only.

Contract (shared by every module in lp/mediaprov):
  PROVIDER   dict: id, name, kind ("video"), keys (the env/vault names the key is made of), base, env_base, docs.
  MODELS     dict: 'own:kling/<model>' -> {name, kind, modes, durations, aspect_ratios, text2video, image2video}.
  ProviderError(code, message, status=None, job=None): code is one of ERROR_CODES; never carries any part of a key.
  generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900, now=time.time)
      -> {'files': [{'kind', 'mime', 'url'[, 'path', 'bytes']}], 'job': {...}}

Kling specifics:
  - The key is two halves, KLING_ACCESS_KEY + KLING_SECRET_KEY. `key` may be 'access:secret', a dict
    ({'KLING_ACCESS_KEY':..., 'KLING_SECRET_KEY':...} or {'access':..., 'secret':...}), a 2-tuple,
    or None (then both env vars are read).
  - Every request is signed with a short-lived HS256 JWT made here with hmac (iss = access key,
    exp = now + 1800 s, nbf = now - 5 s, wall clock), freshly per request, sent as 'Authorization: Bearer <jwt>'.
    The injected `now` drives only the poll deadline (`timeout`), so a fake clock never yields an expired JWT. The JWT never leaves
    the API host: redirects are refused and result downloads carry no Authorization header.
  - Base URL: env LP_MEDIAPROV_KLING_BASE, else https://api-singapore.klingai.com.
  - opts: mode 'std'|'pro' (std), duration 5|10 (5), aspect_ratio '16:9'|'9:16'|'1:1' (16:9, text2video only),
    image (URL, local path or data: URL -> image2video), image_tail, negative_prompt, cfg_scale (0..1),
    poll_every (s, default 5), request_timeout (s, default 60), out_dir (checked writable before submit;
    download the videos there, else files carry only the URL).
  - Polls and downloads retry network blips and 5xx a few times; every error after submit carries job
    (task id, status_url, status, urls once known) so a paid task can always be recovered.
  - Task status: submitted -> processing -> succeed | failed.

http (injectable): http(method, url, headers, body_bytes_or_None, timeout) -> (status:int, body:bytes).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

PROVIDER = {
    "id": "kling",
    "name": "Kling",
    "kind": "video",
    "keys": ("KLING_ACCESS_KEY", "KLING_SECRET_KEY"),
    "base": "https://api-singapore.klingai.com",
    "env_base": "LP_MEDIAPROV_KLING_BASE",
    "docs": "https://app.klingai.com/global/dev/document-api",
}

_MODES = ("std", "pro")
_DURATIONS = (5, 10)
_ASPECTS = ("16:9", "9:16", "1:1")


def _m(name, text2video=True, image2video=True):
    return {"name": name, "kind": "video", "modes": _MODES, "durations": _DURATIONS,
            "aspect_ratios": _ASPECTS, "text2video": text2video, "image2video": image2video}


# Kling's model matrix: kling-v1-5 and kling-v2-1 take image2video only (no text2video endpoint).
MODELS = {"own:kling/" + n: _m(n, text2video=n not in ("kling-v1-5", "kling-v2-1")) for n in (
    "kling-v1", "kling-v1-5", "kling-v1-6", "kling-v2-master", "kling-v2-1", "kling-v2-1-master")}

ERROR_CODES = ("no_key", "bad_model", "bad_request", "auth", "no_credit", "rate_limit",
               "failed", "timeout", "network", "bad_response", "server")

JWT_TTL = 1800
JWT_NBF_SKEW = 5


class ProviderError(Exception):
    def __init__(self, code, message, status=None, job=None):
        assert code in ERROR_CODES, code
        super().__init__(message)
        self.code, self.message, self.status, self.job = code, message, status, job

    def to_dict(self):
        d = {"code": self.code, "message": self.message, "provider": PROVIDER["id"]}
        if self.status is not None:
            d["status"] = self.status
        if self.job:
            d["job"] = self.job
        return d


# ------------------------------------------------------------------ key + JWT
def split_key(key):
    """(access, secret) from any accepted key form. Raises ProviderError('no_key')."""
    a = s = None
    if key is None:
        a, s = os.environ.get("KLING_ACCESS_KEY"), os.environ.get("KLING_SECRET_KEY")
    elif isinstance(key, dict):
        a = key.get("KLING_ACCESS_KEY") or key.get("access") or key.get("access_key")
        s = key.get("KLING_SECRET_KEY") or key.get("secret") or key.get("secret_key")
    elif isinstance(key, (tuple, list)) and len(key) == 2:
        a, s = key
    elif isinstance(key, str) and ":" in key:
        a, s = key.split(":", 1)
    a = a.strip() if isinstance(a, str) else ""
    s = s.strip() if isinstance(s, str) else ""
    if not a or not s:
        raise ProviderError("no_key", "Kling needs both KLING_ACCESS_KEY and KLING_SECRET_KEY "
                            "(key as 'access:secret' or a dict with both)")
    return a, s


def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def make_jwt(access, secret, now=time.time, ttl=JWT_TTL):
    """HS256 JWT Kling accepts: header {alg HS256, typ JWT}, payload {iss, exp, nbf}."""
    t = int(now())
    head = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64url(json.dumps({"iss": access, "exp": t + ttl, "nbf": t - JWT_NBF_SKEW},
                              separators=(",", ":")).encode())
    signing = (head + "." + body).encode("ascii")
    sig = _b64url(hmac.new(secret.encode("utf-8"), signing, hashlib.sha256).digest())
    return head + "." + body + "." + sig


# ------------------------------------------------------------------ HTTP
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):     # a redirect would carry the JWT to another host: refuse it
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def urllib_http(method, url, headers, body, timeout):
    """Default transport: (status, body bytes). HTTP errors come back as their status, not as exceptions."""
    r = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _opener.open(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read() or b""
        finally:
            e.close()


def _base():
    b = (os.environ.get(PROVIDER["env_base"]) or PROVIDER["base"]).strip().rstrip("/")
    u = urllib.parse.urlsplit(b)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ProviderError("bad_request", "%s is not an http(s) URL" % PROVIDER["env_base"])
    if u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ProviderError("bad_request", "only https:// keeps your Kling key private (http only on localhost)")
    return b


def scrub(text, secrets):
    """Mask every secret in text. Long secrets are masked wherever they appear; short ones (under 8 chars)
    only as a whole token, so a tiny key half does not blank out every matching letter of a message."""
    text = str(text)
    for v in secrets:
        if not v:
            continue
        if len(v) >= 8:
            text = text.replace(v, "***")
        else:
            text = re.sub(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(v), "***", text)
    return text[:400]


class _Ctx(object):
    def __init__(self, access, secret, http, now, req_timeout):
        self.access, self.secret, self.http, self.now, self.req_timeout = access, secret, http, now, req_timeout
        self.wall = time.time
        self.tokens = []

    def scrub(self, text):
        return scrub(text, [self.access, self.secret] + self.tokens)

    def call(self, method, url, payload=None):
        tok = make_jwt(self.access, self.secret, now=self.wall)   # Kling checks exp/nbf against real time
        self.tokens = (self.tokens + [tok])[-8:]
        headers = {"Authorization": "Bearer " + tok, "Content-Type": "application/json",
                   "Accept": "application/json", "User-Agent": "lp-mediaprov"}
        body = json.dumps(payload).encode() if payload is not None else None
        host = urllib.parse.urlsplit(url).hostname
        try:
            status, raw = self.http(method, url, headers, body, self.req_timeout)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError("network", "could not reach Kling (%s): %s"
                                % (host, self.scrub(getattr(e, "reason", e))))
        try:
            d = json.loads(raw.decode("utf-8") or "{}") if raw else {}
        except (ValueError, UnicodeDecodeError):
            d = None
        if not isinstance(d, dict):
            d = {}
        kcode, msg = d.get("code"), self.scrub(d.get("message") or "")
        try:
            kcode = int(kcode) if kcode is not None else None
        except (TypeError, ValueError):
            kcode = -1
        if 300 <= status < 400:
            raise ProviderError("bad_response", "Kling answered with a redirect, which is not followed with your key",
                                status=status)
        if kcode == 1304:
            raise ProviderError("auth", "Kling refused this IP: it is not on the key's IP whitelist "
                                "(add it in the Kling console, retrying will not help)%s"
                                % (": " + msg if msg else ""), status=status)
        if kcode == 1103:
            raise ProviderError("auth", "this Kling key has no permission for the model or resource "
                                "(check the account's plan or pick another model)%s"
                                % (": " + msg if msg else ""), status=status)
        if status in (401, 403) or kcode in (1000, 1001, 1002, 1003, 1004):
            raise ProviderError("auth", "Kling refused the key (check KLING_ACCESS_KEY / KLING_SECRET_KEY)%s"
                                % (": " + msg if msg else ""), status=status)
        if kcode in (1100, 1101, 1102) or status == 402:
            raise ProviderError("no_credit", "Kling account has no resource pack or balance left%s"
                                % (": " + msg if msg else ""), status=status)
        if status == 429 or kcode in (1302, 1303):
            raise ProviderError("rate_limit", "Kling is rate limiting this key, try again later%s"
                                % (": " + msg if msg else ""), status=status)
        if status >= 500 or (kcode is not None and 5000 <= kcode < 6000):
            raise ProviderError("server", "Kling had a server error (%s)%s" % (status, ": " + msg if msg else ""),
                                status=status)
        if status >= 400 or (kcode not in (None, 0)):
            raise ProviderError("bad_request", "Kling rejected the request (%s%s)%s"
                                % (status, ", code %s" % kcode if kcode is not None else "", ": " + msg if msg else ""),
                                status=status)
        data = d.get("data")
        if not isinstance(data, dict):
            raise ProviderError("bad_response", "Kling answered without a data object", status=status)
        return data


# ------------------------------------------------------------------ request building
def _image_field(v):
    """Kling takes an image URL or raw base64 (no data: prefix)."""
    v = str(v).strip()
    if re.match(r"^https?://", v):
        return v
    if v.startswith("data:"):
        return v.split(",", 1)[1] if "," in v else ""
    path = os.path.expanduser(v)
    if os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                return base64.b64encode(f.read()).decode("ascii")
        except OSError as e:
            raise ProviderError("bad_request", "could not read the image file: %s" % (e.strerror or e))
    looks_like_path = v.startswith(("/", "~", ".", "\\")) or re.match(r"^[A-Za-z]:[\\/]", v)
    if not looks_like_path and re.match(r"^[A-Za-z0-9+/=\s]{64,}$", v):
        b = re.sub(r"\s", "", v)
        try:
            head = base64.b64decode(b[:64], validate=True)
            base64.b64decode(b, validate=True)
        except (ValueError, TypeError):
            head = b""
        if head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8")) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
            return b   # real image bytes, not a typo'd path that happens to fit the base64 alphabet
    if looks_like_path or "/" in v or "\\" in v or "." in v:
        raise ProviderError("bad_request", "image file not found")   # the path itself is never sent anywhere
    raise ProviderError("bad_request", "image must be an http(s) URL, a data: URL, base64 or an existing file")


def build_request(model, prompt, opts):
    """(endpoint, payload) for a model id + prompt + opts. Raises ProviderError('bad_model'|'bad_request')."""
    opts = dict(opts or {})
    if model not in MODELS:
        short = "own:kling/" + model if not str(model).startswith("own:") else model
        if short not in MODELS:
            raise ProviderError("bad_model", "unknown Kling model %r (one of: %s)" % (model, ", ".join(sorted(MODELS))))
        model = short
    mode = str(opts.get("mode") or "std")
    if mode not in _MODES:
        raise ProviderError("bad_request", "mode must be std or pro")
    try:
        duration = int(opts.get("duration") or 5)
    except (TypeError, ValueError):
        duration = -1
    if duration not in _DURATIONS:
        raise ProviderError("bad_request", "duration must be 5 or 10 seconds")
    image = opts.get("image") or opts.get("image_url")
    prompt = (prompt or "").strip()
    if not prompt and not image:
        raise ProviderError("bad_request", "a prompt is needed")
    if len(prompt) > 2500:
        raise ProviderError("bad_request", "prompt is longer than Kling's 2500 characters")
    p = {"model_name": MODELS[model]["name"], "mode": mode, "duration": str(duration)}
    if prompt:
        p["prompt"] = prompt
    if opts.get("negative_prompt"):
        p["negative_prompt"] = str(opts["negative_prompt"])[:2500]
    if opts.get("cfg_scale") is not None:
        try:
            c = float(opts["cfg_scale"])
        except (TypeError, ValueError):
            c = -1.0
        if not 0.0 <= c <= 1.0:
            raise ProviderError("bad_request", "cfg_scale must be between 0 and 1")
        p["cfg_scale"] = c
    if image:
        p["image"] = _image_field(image)
        if opts.get("image_tail"):
            p["image_tail"] = _image_field(opts["image_tail"])
        return "image2video", model, p
    if not MODELS[model]["text2video"]:
        raise ProviderError("bad_request", "%s only does image2video: pass an image" % model)
    ar = str(opts.get("aspect_ratio") or "16:9")
    if ar not in _ASPECTS:
        raise ProviderError("bad_request", "aspect_ratio must be one of %s" % ", ".join(_ASPECTS))
    p["aspect_ratio"] = ar
    return "text2video", model, p


def _num(opts, name, default, lo=0.0):
    v = opts.get(name)
    if v is None or v == "":
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = float("nan")
    if not f >= lo or f != f or f == float("inf"):
        raise ProviderError("bad_request", "%s must be a number >= %s" % (name, lo))
    return f


def _check_out_dir(out_dir):
    """Fail before the paid task is submitted if the videos could not be saved."""
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        raise ProviderError("bad_request", "out_dir cannot be created: %s" % (e.strerror or e))
    if not os.path.isdir(out_dir) or not os.access(out_dir, os.W_OK):
        raise ProviderError("bad_request", "out_dir is not a writable folder")


TRANSIENT_RETRIES = 4          # extra tries for a poll or download after a network blip / 5xx
TRANSIENT_CODES = ("network", "server")


def _retry(fn, sleep, tries=TRANSIENT_RETRIES, backoff=2.0):
    """fn() with retries on transient errors (network, 5xx). Other errors raise at once."""
    n = 0
    while True:
        try:
            return fn()
        except ProviderError as e:
            if e.code not in TRANSIENT_CODES or n >= tries:
                raise
            n += 1
            sleep(min(30.0, backoff * n))


def _download(http, url, out_dir, n, task_id, timeout):
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https"):
        raise ProviderError("bad_response", "Kling returned a result URL that is not http(s)")
    try:
        status, raw = http("GET", url, {"User-Agent": "lp-mediaprov"}, None, timeout)   # no Authorization here
    except ProviderError:
        raise
    except Exception as e:
        raise ProviderError("network", "could not download the Kling result: %s" % (getattr(e, "reason", e),))
    if status >= 500:
        raise ProviderError("server", "downloading the Kling result answered %s" % status, status=status)
    if status != 200 or not raw:
        raise ProviderError("bad_response", "downloading the Kling result answered %s" % status, status=status)
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(task_id))[:40] or "task"
    path = os.path.join(out_dir, "kling-%s-%d.mp4" % (safe, n))
    try:
        os.makedirs(out_dir, exist_ok=True)
        with open(path, "wb") as f:
            f.write(raw)
    except OSError as e:
        raise ProviderError("bad_request", "could not save the video to out_dir: %s" % (e.strerror or e))
    return path, len(raw)


def _with_job(e, job):
    """Attach the task (id, status, any URLs) to an error raised after submit, so a paid task is never lost."""
    if not e.job:
        e.job = dict(job)
    return e


# ------------------------------------------------------------------ generate
def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900, now=time.time):
    """Submit a Kling text2video / image2video task, poll it to the end, return {'files', 'job'}.
    Only ProviderError is raised. Every error after the submit carries job (task id, status, URLs once known)."""
    opts = dict(opts or {})
    endpoint, model, payload = build_request(model, prompt, opts)
    access, secret = split_key(key)
    http = http or urllib_http
    base = _base()
    req_timeout = _num(opts, "request_timeout", 60, lo=1.0)
    poll_every = _num(opts, "poll_every", 5)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise ProviderError("bad_request", "timeout must be a number of seconds")
    if opts.get("out_dir"):
        _check_out_dir(str(opts["out_dir"]))
    ctx = _Ctx(access, secret, http, now, req_timeout)
    start = now()

    data = ctx.call("POST", "%s/v1/videos/%s" % (base, endpoint), payload)
    task_id = data.get("task_id")
    if not task_id or not isinstance(task_id, str):
        raise ProviderError("bad_response", "Kling did not return a task id")
    job = {"provider": PROVIDER["id"], "model": model, "endpoint": endpoint, "id": task_id,
           "status": str(data.get("task_status") or "submitted"), "mode": payload["mode"],
           "duration": int(payload["duration"]), "polls": 0}
    if "aspect_ratio" in payload:
        job["aspect_ratio"] = payload["aspect_ratio"]
    status_url = "%s/v1/videos/%s/%s" % (base, endpoint, urllib.parse.quote(task_id, safe=""))
    job["status_url"] = status_url
    result = data.get("task_result") if isinstance(data.get("task_result"), dict) else {}

    try:
        while True:
            st = job["status"]
            if st == "succeed":
                break
            if st == "failed":
                job["elapsed"] = round(now() - start, 3)
                raise ProviderError("failed", "Kling task failed%s"
                                    % (": " + job["message"] if job.get("message") else ""), job=dict(job))
            if st not in ("submitted", "processing"):
                raise ProviderError("bad_response", "Kling returned an unknown task status %r" % st[:40],
                                    job=dict(job))
            if now() - start >= timeout:
                job["elapsed"] = round(now() - start, 3)
                raise ProviderError("timeout", "Kling task %s still %s after %ss (it may still finish on Kling's side)"
                                    % (task_id, st, int(timeout)), job=dict(job))
            sleep(poll_every)
            data = _retry(lambda: ctx.call("GET", status_url), sleep)
            job["polls"] += 1
            job["status"] = str(data.get("task_status") or "")
            if data.get("task_status_msg"):
                job["message"] = ctx.scrub(data["task_status_msg"])
            result = data.get("task_result") if isinstance(data.get("task_result"), dict) else {}

        videos = [v for v in (result.get("videos") or []) if isinstance(v, dict) and v.get("url")]
        if not videos:
            raise ProviderError("bad_response", "Kling said the task succeeded but returned no video", job=dict(job))
        job["urls"] = [str(v["url"]) for v in videos]
        files = []
        for n, v in enumerate(videos):
            f = {"kind": "video", "mime": "video/mp4", "url": str(v["url"])}
            if v.get("duration"):
                try:
                    f["duration"] = float(v["duration"])
                except (TypeError, ValueError):
                    pass
            if opts.get("out_dir"):
                f["path"], f["bytes"] = _retry(
                    lambda: _download(http, f["url"], str(opts["out_dir"]), n, task_id, req_timeout * 5), sleep)
            files.append(f)
    except ProviderError as e:
        job.setdefault("elapsed", round(now() - start, 3))
        raise _with_job(e, job)
    job["elapsed"] = round(now() - start, 3)
    return {"files": files, "job": job}


# ------------------------------------------------------------------ python -m lp.mediaprov.kling
def main(argv=None):
    """Agent-friendly one-shot: key from KLING_ACCESS_KEY/KLING_SECRET_KEY, JSON on stdout.
    Exit codes: 0 ok, 2 bad input/model/no key, 3 auth, 4 no credit / rate limit, 5 task failed, 6 timeout, 7 network/server."""
    import argparse
    import sys

    class _JsonArgs(argparse.ArgumentParser):
        def error(self, message):      # usage errors as JSON too, exit 2 like every bad input
            print(json.dumps({"ok": False, "error": {"code": "bad_request", "message": message,
                                                     "provider": PROVIDER["id"]}}))
            sys.stdout.flush()
            raise SystemExit(2)

    ap = _JsonArgs(prog="python -m lp.mediaprov.kling", description="Kling own-key video generation "
                   "(output is always JSON; exit codes: 0 ok, 2 bad input/model/no key, 3 auth, "
                   "4 no credit / rate limit, 5 task failed, 6 timeout, 7 network/server)")
    ap.add_argument("prompt", nargs="?", default="")
    ap.add_argument("--model", default="own:kling/kling-v1-6")
    ap.add_argument("--mode", default="std", choices=_MODES)
    ap.add_argument("--duration", type=int, default=5, choices=_DURATIONS)
    ap.add_argument("--aspect-ratio", default="16:9", choices=_ASPECTS)
    ap.add_argument("--image")
    ap.add_argument("--out-dir")
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--poll-every", type=float, default=5)
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--json", action="store_true", help="accepted for the lpc convention; output is always JSON")
    a = ap.parse_args(argv)
    if a.list_models:
        print(json.dumps({"ok": True, "provider": PROVIDER["id"], "models": sorted(MODELS),
                          "capabilities": {k: dict(v, modes=list(v["modes"]), durations=list(v["durations"]),
                                                   aspect_ratios=list(v["aspect_ratios"]))
                                           for k, v in sorted(MODELS.items())}}))
        return 0
    opts = {"mode": a.mode, "duration": a.duration, "aspect_ratio": a.aspect_ratio, "poll_every": a.poll_every}
    if a.image:
        opts["image"] = a.image
    if a.out_dir:
        opts["out_dir"] = a.out_dir
    try:
        r = generate(a.model, a.prompt, opts, None, timeout=a.timeout)
    except ProviderError as e:
        print(json.dumps({"ok": False, "error": e.to_dict()}))
        return {"no_key": 2, "bad_model": 2, "bad_request": 2, "auth": 3, "no_credit": 4, "rate_limit": 4,
                "failed": 5, "timeout": 6}.get(e.code, 7)
    except Exception as e:     # never a traceback for an agent; nothing here holds a key
        print(json.dumps({"ok": False, "error": {"code": "bad_response", "provider": PROVIDER["id"],
                                                 "message": "unexpected error: %s" % type(e).__name__}}))
        return 7
    print(json.dumps(dict(ok=True, **r)))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
