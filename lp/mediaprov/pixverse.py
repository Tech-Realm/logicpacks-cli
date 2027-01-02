"""PixVerse own-key video adapter (text to video and image to video). Stdlib only.

Contract (shared by every lp/mediaprov module):

    PROVIDER     {"id": "pixverse", "label": "PixVerse", "keys": ["PIXVERSE_API_KEY"], "base", "env_base", "docs"}
    MODELS       [{id: "own:pixverse/<model>", provider, model, kind: "video", label, note, durations, qualities,
                   aspect_ratios, motion_modes, needs_image: False}]
    ProviderError(code, message, status=None, job=None)  code is one of lp/mediaprov/contract.py CODES
                 (auth | quota | refused | bad_input | timeout | network | provider | no_key | not_found), so
                 contract.error_from keeps it as is. .message never holds the key. Every error raised after the
                 create call answered carries .job (a dict with "id"), so a paid video is never lost.
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900)
                 -> {"files": [{"kind": "video", "mime": "video/mp4", "url", "path"?, "bytes"?}], "job": {...}}
    fetch(job, key, opts=None, http=None, sleep=time.sleep, timeout=900)
                 -> the same answer for a video made earlier (job = the id a timeout gave). Never creates anything.

model    "own:pixverse/v4.5" (or the bare "v4.5"); v3.5, v4, v4.5, v5.
prompt   required for text to video, optional motion text for image to video (<= 2048 characters).
opts     image          start image: an http(s) URL, a data: URI or a local file (PNG/JPEG/WEBP, <= 20 MB). It is first
                        uploaded to PixVerse (POST /openapi/v2/image/upload) and the video is made from its img_id.
         aspect_ratio   16:9 | 4:3 | 1:1 | 3:4 | 9:16 (text to video only; default 16:9)
         duration       5 | 8 seconds (default 5; 1080p and fast motion only 5)
         quality        360p | 540p | 720p | 1080p (default 540p)
         motion_mode    normal | fast (default normal; fast not with 1080p)
         negative_prompt, seed (0..2147483647), style (anime | 3d_animation | clay | comic | cyberpunk)
         water_mark     bool (default False)
         out_dir        checked writable BEFORE the paid create; the video is downloaded there (file gets path, bytes)
         poll_every     seconds between polls (default 5, at least 1)
         request_timeout  seconds per HTTP call (default 60)
key      the user's PixVerse key (PIXVERSE_API_KEY; None reads the environment). It goes only into the API-KEY header
         of calls to the API host, never into a download, and is cut out of every message.
http     optional transport: http(method, url, headers, body_bytes_or_None, timeout) -> (status:int, body:bytes).
         Raise OSError for "could not connect". The default one never follows a redirect (it would carry the key).
sleep    injectable; the poll deadline counts the seconds slept (and real time, whichever is more).

Hardening (same checklist as runway.py / kling.py):
  - base https only (http only on loopback); LP_MEDIAPROV_PIXVERSE_BASE points it at a fake server in tests.
  - the create call is NEVER retried (network error, timeout or 5xx): one request never makes two paid videos. Each
    request has its own Ai-trace-id (PixVerse treats a repeated trace id as the same request).
  - polls and downloads retry network blips and 5xx a bounded number of times; the poll loop is bounded by timeout
    and by a hard cap on the number of polls.
  - on timeout the job id (and the status URL and a ready fetch command) is kept in the error, so the user fetches it
    later: python -m lp.mediaprov.pixverse --fetch <id>. PixVerse has no cancel call, so the video may still finish.
  - job states: 5 generating -> 1 done | 7 held by moderation (refused) | 8 failed (provider) | 6 deleted (provider).
  - downloads carry no key, follow only https redirects, are size-capped and written atomically (contract.download).

WIRING (for the owner of the shared lp/mediaprov files; this branch does not touch them):
  registry.py  ADAPTERS += ("pixverse",)
               _ALIASES["pixverse"] = {"ratio": "aspect_ratio", "seconds": "duration", "negative": "negative_prompt"}
               _SAVE["pixverse"] = "out_dir"
  models.json  python -m lp.mediaprov.registry --write   (adds the 4 own:pixverse/* models and the provider entry)
  contract.py  add pixverse to the module docstring list; no code change (ProviderError codes are already CODES).
  keys         vault name PIXVERSE_API_KEY (lpc keys add pixverse); lpc gen video --model own:pixverse/v4.5 then works.
  resume       lpc gen should offer `fetch` for a timed-out job: pixverse.fetch(err.job, key, {"out_dir": ...}).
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
import uuid

try:
    from . import contract as _contract
except Exception:                       # run as a plain file
    _contract = None

DEFAULT_BASE = "https://app-api.pixverse.ai"
BASE_ENV = "LP_MEDIAPROV_PIXVERSE_BASE"
KEY_ENV = "PIXVERSE_API_KEY"

PROVIDER = {
    "id": "pixverse",
    "label": "PixVerse",
    "name": "PixVerse",
    "kind": "video",
    "keys": [KEY_ENV],
    "base": DEFAULT_BASE,
    "env_base": BASE_ENV,
    "docs": "https://docs.platform.pixverse.ai",
}
_PID = PROVIDER["id"]

ASPECTS = ("16:9", "4:3", "1:1", "3:4", "9:16")
DURATIONS = (5, 8)
QUALITIES = ("360p", "540p", "720p", "1080p")
MOTIONS = ("normal", "fast")
STYLES = ("anime", "3d_animation", "clay", "comic", "cyberpunk")


def _m(name, label):
    return {"id": "own:pixverse/" + name, "provider": _PID, "model": name, "kind": "video", "label": label,
            "note": "text or image to video, 5 or 8 s, up to 1080p", "durations": list(DURATIONS),
            "qualities": list(QUALITIES), "aspect_ratios": list(ASPECTS), "motion_modes": list(MOTIONS),
            "needs_image": False}


MODELS = [_m("v3.5", "PixVerse V3.5"), _m("v4", "PixVerse V4"), _m("v4.5", "PixVerse V4.5"), _m("v5", "PixVerse V5")]
_BY_NAME = {m["model"]: m for m in MODELS}

CODES = ("auth", "quota", "refused", "bad_input", "timeout", "network", "provider", "no_key", "not_found")

ST_DONE, ST_RUNNING, ST_DELETED, ST_MODERATED, ST_FAILED = 1, 5, 6, 7, 8
STATUS_WORDS = {ST_DONE: "done", ST_RUNNING: "generating", ST_DELETED: "deleted", ST_MODERATED: "moderated",
                ST_FAILED: "failed"}

TRANSIENT_RETRIES = 4           # extra tries for one poll / download after a network blip or 5xx
BACKOFF_MAX = 30.0
MIN_POLL = 1.0
MAX_IMAGE = 20 * 1024 * 1024
MAX_PROMPT = 2048

_AUTH_WORDS = re.compile(r"api[ -_]?key|apikey|unauthori[sz]ed|invalid key|authenticat|forbidden|permission", re.I)
_QUOTA_WORDS = re.compile(r"credit|balance|insufficient|quota|concurren|rate limit|too many|used up|billing", re.I)
_REFUSE_WORDS = re.compile(r"moderat|sensitive|safety|unsafe|nsfw|policy|prohibited|inappropriate|violat|"
                           r"content (?:filter|check)|flagged", re.I)
# PixVerse ErrCodes seen in its docs / answers (the words above catch the rest)
_ERR_QUOTA = (500043, 500044, 500090)
_ERR_REFUSED = (500054, 500063)
_ERR_AUTH = (10001, 10002, 10003, 10004, 10005, 500100)


class ProviderError(Exception):
    """A PixVerse call that gave no video. code is one of CODES; job is a dict (with "id") once the create answered."""

    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code, self.message, self.status, self.job = code, message, status, job
        self.transient = False

    def __str__(self):
        return self.message

    def to_dict(self):
        return {"code": self.code, "message": self.message, "status": self.status, "job": self.job, "provider": _PID}


# ------------------------------------------------------------------ key, base, redaction
def key_of(key):
    """The key string (from the argument or PIXVERSE_API_KEY). Raises ProviderError('no_key')."""
    if key is None:
        key = os.environ.get(KEY_ENV)
    if isinstance(key, dict):
        key = key.get(KEY_ENV) or key.get("key") or key.get("api_key")
    k = key.strip() if isinstance(key, str) else ""
    if not k:
        raise ProviderError("no_key", "PixVerse needs your own key: set %s" % KEY_ENV)
    if any(ord(c) < 33 or ord(c) > 126 for c in k):
        raise ProviderError("no_key", "the PixVerse key has spaces or odd characters in it (check %s)" % KEY_ENV)
    return k


def redact(text, secrets):
    """text with every secret (and every 8+ character piece of one) cut out, capped at 400 characters."""
    s = "" if text is None else str(text)
    for k in secrets:
        if not k:
            continue
        if len(k) < 8:
            s = re.sub(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(k), "***", s)
            continue
        s = s.replace(k, "***")
        for i in range(len(k) - 7):
            frag = k[i:i + 8]
            if frag in s:
                s = s.replace(frag, "***")
    s = re.sub(r"(?i)(api-key[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*)[^\s\"',}]+", r"\1***", s)
    return s[:400]


def base_url():
    b = (os.environ.get(BASE_ENV) or DEFAULT_BASE).strip().rstrip("/")
    u = urllib.parse.urlsplit(b)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ProviderError("bad_input", "%s is not an http(s) URL" % BASE_ENV)
    if u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ProviderError("bad_input", "only https:// keeps your PixVerse key private (http only on localhost)")
    return b


# ------------------------------------------------------------------ transport
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):      # a redirect would carry the key to another host: refuse it
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_http(method, url, headers, body, timeout):
    """Default transport: (status, body). HTTP errors come back as their status; no redirect is followed."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read() or b""
        finally:
            e.close()


def _headers(key, ctype="application/json"):
    h = {"API-KEY": key, "Ai-trace-id": str(uuid.uuid4()), "Accept": "application/json", "User-Agent": "lp-mediaprov"}
    if ctype:
        h["Content-Type"] = ctype
    return h


def _classify(status, errcode, msg, what):
    """(code, message) for a failed answer."""
    tail = (": " + msg) if msg else ""
    if status in (401, 403) or errcode in _ERR_AUTH or (errcode and _AUTH_WORDS.search(msg or "")):
        return "auth", "PixVerse refused the key (check %s)%s" % (KEY_ENV, tail)
    if status in (402, 429) or errcode in _ERR_QUOTA or _QUOTA_WORDS.search(msg or ""):
        return "quota", "PixVerse says the account is out of credit or busy (concurrency / rate limit)%s" % tail
    if errcode in _ERR_REFUSED or _REFUSE_WORDS.search(msg or ""):
        return "refused", "PixVerse held %s back as unsafe%s" % (what, tail)
    if status >= 500:
        return "provider", "PixVerse had a server error (%s) on %s%s" % (status, what, tail)
    if status >= 400 or errcode:
        return "bad_input", "PixVerse rejected %s (%s%s)%s" % (
            what, status, ", code %s" % errcode if errcode else "", tail)
    return "provider", "PixVerse answered %s oddly%s" % (what, tail)


def _call(http, method, url, key, body, ctype, req_timeout, what):
    """One call. Returns the Resp dict; raises ProviderError (transient=True for network / 5xx)."""
    secrets = [key]
    host = urllib.parse.urlsplit(url).hostname
    try:
        status, raw = http(method, url, _headers(key, ctype), body, req_timeout)
    except ProviderError:
        raise
    except Exception as e:
        err = ProviderError("network", "could not reach PixVerse (%s) for %s: %s" % (
            host, what, redact(getattr(e, "reason", None) or e or type(e).__name__, secrets)))
        err.transient = True
        raise err
    try:
        d = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        d = None
    if not isinstance(d, dict):
        d = {}
    errcode = d.get("ErrCode", d.get("err_code"))
    try:
        errcode = int(errcode) if errcode is not None else 0
    except (TypeError, ValueError):
        errcode = -1
    msg = redact(d.get("ErrMsg") or d.get("message") or d.get("error") or "", secrets)
    if msg.lower() == "success":
        msg = ""
    if 300 <= status < 400:
        raise ProviderError("provider", "PixVerse answered %s with a redirect, which is not followed with your key"
                            % what, status=status)
    if status >= 300 or errcode:
        code, text = _classify(status, errcode, msg, what)
        err = ProviderError(code, text, status=status)
        err.transient = status >= 500 and code == "provider"
        raise err
    resp = d.get("Resp")
    if not isinstance(resp, dict):
        raise ProviderError("provider", "PixVerse answered %s without a Resp object" % what, status=status)
    return resp


# ------------------------------------------------------------------ request building
def resolve_model(model):
    name = str(model or "").strip()
    if name.startswith("own:pixverse/"):
        name = name[len("own:pixverse/"):]
    elif name.startswith("pixverse/"):
        name = name[len("pixverse/"):]
    if name.lower().startswith("pixverse-"):
        name = name[len("pixverse-"):]
    if name not in _BY_NAME:
        raise ProviderError("not_found", "unknown PixVerse model %r (one of: %s)" % (
            str(model)[:60], ", ".join(m["id"] for m in MODELS)))
    return _BY_NAME[name]


def _num(opts, name, default, lo):
    v = opts.get(name)
    if v is None or v == "":
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = float("nan")
    if f != f or f in (float("inf"), float("-inf")) or f < lo:
        raise ProviderError("bad_input", "%s must be a number >= %s" % (name, lo))
    return f


def _image_bytes(v):
    """(bytes, filename, mime) for a local file or data: URI; (None, url, None) for an http(s) URL."""
    s = str(v).strip()
    if re.match(r"^https?://", s, re.I):
        return None, s, None
    if s.startswith("data:"):
        head, _, data = s.partition(",")
        mime = head[5:].split(";")[0] or "image/png"
        try:
            raw = base64.b64decode(data, validate=True) if ";base64" in head else urllib.parse.unquote_to_bytes(data)
        except (ValueError, TypeError):
            raise ProviderError("bad_input", "the image data: URI is not valid base64")
        name = "image" + (mimetypes.guess_extension(mime) or ".png")
    else:
        path = os.path.expanduser(s)
        if not os.path.isfile(path):
            raise ProviderError("bad_input", "image file not found (give a local file, an https URL or a data: URI)")
        try:
            if os.path.getsize(path) > MAX_IMAGE:
                raise ProviderError("bad_input", "the image is bigger than PixVerse's 20 MB")
            with open(path, "rb") as f:
                raw = f.read()
        except OSError as e:
            raise ProviderError("bad_input", "could not read the image file: %s" % (e.strerror or e))
        name = os.path.basename(path)
        mime = mimetypes.guess_type(path)[0]
    if not raw:
        raise ProviderError("bad_input", "the image is empty")
    if len(raw) > MAX_IMAGE:
        raise ProviderError("bad_input", "the image is bigger than PixVerse's 20 MB")
    sniff = ("image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg" if raw[:3] == b"\xff\xd8\xff"
             else "image/webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else None)
    if not sniff:
        raise ProviderError("bad_input", "the image must be a PNG, JPEG or WEBP")
    return raw, re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80] or "image.png", sniff or mime


def build_request(model, prompt, opts):
    """(endpoint, model entry, payload without img_id, image or None). Raises ProviderError before any call."""
    opts = dict(opts or {})
    info = resolve_model(model)
    image = opts.get("image") or opts.get("image_url") or opts.get("prompt_image")
    prompt = (prompt or "").strip() if isinstance(prompt, str) else ""
    if not prompt and not image:
        raise ProviderError("bad_input", "a prompt is needed")
    if len(prompt) > MAX_PROMPT:
        raise ProviderError("bad_input", "the prompt is longer than PixVerse's %d characters" % MAX_PROMPT)
    try:
        duration = int(str(opts.get("duration") or 5).rstrip("s"))
    except (TypeError, ValueError):
        duration = -1
    if duration not in DURATIONS:
        raise ProviderError("bad_input", "duration must be 5 or 8 seconds")
    quality = str(opts.get("quality") or "540p").lower()
    if quality not in QUALITIES:
        raise ProviderError("bad_input", "quality must be one of %s" % ", ".join(QUALITIES))
    motion = str(opts.get("motion_mode") or "normal").lower()
    if motion not in MOTIONS:
        raise ProviderError("bad_input", "motion_mode must be normal or fast")
    if quality == "1080p" and duration != 5:
        raise ProviderError("bad_input", "PixVerse makes 1080p only at 5 seconds")
    if motion == "fast" and (duration != 5 or quality == "1080p"):
        raise ProviderError("bad_input", "fast motion works only at 5 seconds and below 1080p")
    p = {"model": info["model"], "duration": duration, "quality": quality, "motion_mode": motion,
         "water_mark": bool(opts.get("water_mark", False))}
    if prompt:
        p["prompt"] = prompt
    if opts.get("negative_prompt"):
        p["negative_prompt"] = str(opts["negative_prompt"])[:MAX_PROMPT]
    if opts.get("seed") is not None and opts.get("seed") != "":
        try:
            seed = int(opts["seed"])
        except (TypeError, ValueError):
            seed = -1
        if not 0 <= seed <= 2147483647:
            raise ProviderError("bad_input", "seed must be a whole number from 0 to 2147483647")
        p["seed"] = seed
    if opts.get("style"):
        style = str(opts["style"]).lower()
        if style not in STYLES:
            raise ProviderError("bad_input", "style must be one of %s" % ", ".join(STYLES))
        p["style"] = style
    if image:
        return "img", info, p, image
    ar = str(opts.get("aspect_ratio") or "16:9")
    if ar not in ASPECTS:
        raise ProviderError("bad_input", "aspect_ratio must be one of %s" % ", ".join(ASPECTS))
    p["aspect_ratio"] = ar
    return "text", info, p, None


def _multipart(fields, file_field=None):
    boundary = "lpmediaprov" + uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode())
    if file_field:
        name, fname, mime, data = file_field
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                    % (boundary, name, fname, mime)).encode() + data + b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode())
    return b"".join(out), "multipart/form-data; boundary=" + boundary


def _check_out_dir(out_dir):
    """Fail before the paid create if the video could not be saved."""
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        raise ProviderError("bad_input", "out_dir cannot be created: %s" % (e.strerror or e))
    if not os.path.isdir(out_dir) or not os.access(out_dir, os.W_OK):
        raise ProviderError("bad_input", "out_dir is not a writable folder")


class _Clock(object):
    """Seconds spent: what was slept (a fake sleep in tests) or real time, whichever is more."""

    def __init__(self, sleep):
        self._sleep, self.slept, self.t0 = sleep, 0.0, time.monotonic()

    def sleep(self, s):
        self._sleep(s)
        self.slept += s

    def elapsed(self):
        return max(self.slept, time.monotonic() - self.t0)


def _retry(fn, clock, tries=TRANSIENT_RETRIES):
    """fn() again after a transient error (network, 5xx), a bounded number of times with backoff."""
    n = 0
    while True:
        try:
            return fn()
        except ProviderError as e:
            if not e.transient or n >= tries:
                raise
            n += 1
            clock.sleep(min(BACKOFF_MAX, 2.0 * n))


def _fetch_cmd(vid):
    return "python -m lp.mediaprov.pixverse --fetch %s --out-dir <folder>" % vid


def _download(url, out_dir, vid, n, req_timeout):
    """GET the video with no key into out_dir (contract.download: https / loopback only, capped, atomic)."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(vid))[:40] or "video"
    path = os.path.join(out_dir, "pixverse-%s-%d.mp4" % (safe, n))
    i = 2
    while os.path.exists(path):
        path = os.path.join(out_dir, "pixverse-%s-%d-%d.mp4" % (safe, n, i))
        i += 1
    try:
        if _contract is None:
            raise ImportError
        size, _ = _contract.download(url, path, timeout=max(60.0, req_timeout * 5))
    except ImportError:
        raise ProviderError("provider", "lp.mediaprov.contract is needed to download the video")
    except ValueError as e:
        raise ProviderError("provider", "could not save the PixVerse video: %s" % e)
    except urllib.error.HTTPError as e:
        err = ProviderError("provider", "downloading the PixVerse video answered %s" % e.code, status=e.code)
        err.transient = e.code >= 500
        raise err
    except urllib.error.URLError as e:
        err = ProviderError("network", "could not download the PixVerse video: %s" % (getattr(e, "reason", e),))
        err.transient = True
        raise err
    except OSError as e:
        if isinstance(e, (socket.timeout, TimeoutError, ConnectionError)):
            err = ProviderError("network", "could not download the PixVerse video: %s" % type(e).__name__)
            err.transient = True
            raise err
        raise ProviderError("bad_input", "could not save the video to out_dir: %s" % (e.strerror or e))
    return path, size


def _poll(http, key, base, job, opts, clock, timeout, req_timeout, wait_first=True):
    """Poll job to the end (or the deadline), then download. Returns the adapter answer; errors carry job."""
    vid = job["id"]
    poll_every = max(MIN_POLL, _num(opts, "poll_every", 5, 0))
    url = "%s/openapi/v2/video/result/%s" % (base, urllib.parse.quote(str(vid), safe=""))
    job["status_url"] = url
    job["fetch"] = _fetch_cmd(vid)
    max_polls = int(timeout / poll_every) + 2            # hard bound even if the clock is odd
    resp = {}
    try:
        while True:
            if job["polls"] >= max_polls or clock.elapsed() + poll_every > timeout:
                raise ProviderError("timeout", "PixVerse video %s is still %s after %ds; it may still finish: fetch it "
                                    "later with `%s`" % (vid, job.get("state") or "generating", int(timeout),
                                                         job["fetch"]))
            if job["polls"] or wait_first:
                clock.sleep(poll_every)
            resp = _retry(lambda: _call(http, "GET", url, key, None, None, req_timeout, "the status check"), clock)
            job["polls"] += 1
            try:
                st = int(resp.get("status"))
            except (TypeError, ValueError):
                st = -1
            job["status"] = st
            job["state"] = STATUS_WORDS.get(st, "unknown (%s)" % str(resp.get("status"))[:20])
            if st == ST_DONE:
                break
            if st == ST_MODERATED:
                raise ProviderError("refused", "PixVerse held video %s back in moderation (change the prompt or the "
                                    "image); PixVerse usually does not charge for it" % vid)
            if st == ST_FAILED:
                raise ProviderError("provider", "PixVerse could not make video %s (generation failed)" % vid)
            if st == ST_DELETED:
                raise ProviderError("provider", "PixVerse video %s was deleted" % vid)
            # 5 = generating; an unknown state keeps polling, bounded by the deadline.
        out_url = resp.get("url")
        if not isinstance(out_url, str) or not out_url.strip():
            raise ProviderError("provider", "PixVerse said video %s is done but gave no link" % vid)
        out_url = out_url.strip()
        pu = urllib.parse.urlsplit(out_url)
        if not (pu.scheme == "https" or (pu.scheme == "http" and pu.hostname in ("127.0.0.1", "localhost", "::1"))):
            raise ProviderError("provider", "PixVerse gave a video link that is not https")
        job["url"] = out_url
        for k in ("outputWidth", "outputHeight", "seed", "size"):
            if isinstance(resp.get(k), (int, float)) and not isinstance(resp.get(k), bool):
                job[k] = resp[k]
        f = {"kind": "video", "mime": "video/mp4", "url": out_url}
        out_dir = opts.get("out_dir")
        if out_dir:
            f["path"], f["bytes"] = _retry(lambda: _download(out_url, str(out_dir), vid, 0, req_timeout), clock)
        job["elapsed"] = round(clock.elapsed(), 3)
        return {"files": [f], "job": job}
    except ProviderError as e:
        job.setdefault("elapsed", round(clock.elapsed(), 3))
        e.message = redact(e.message, [key])
        if not e.job:
            e.job = dict(job)
        raise


def _setup(opts, key, http, timeout):
    opts = dict(opts or {})
    k = key_of(key)
    base = base_url()
    req_timeout = _num(opts, "request_timeout", 60, 1.0)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "timeout must be a number of seconds")
    if not timeout > 0 or timeout != timeout:
        raise ProviderError("bad_input", "timeout must be more than 0 seconds")
    _num(opts, "poll_every", 5, 0)
    if opts.get("out_dir"):
        opts["out_dir"] = os.path.abspath(os.path.expanduser(str(opts["out_dir"])))
        _check_out_dir(opts["out_dir"])
    return opts, k, base, http or urllib_http, req_timeout, timeout


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900):
    """Create a PixVerse video, poll it to the end, return {'files', 'job'}. Raises ProviderError only."""
    endpoint, info, payload, image = build_request(model, prompt, opts)
    opts, key, base, http, req_timeout, timeout = _setup(opts, key, http, timeout)
    clock = _Clock(sleep)
    try:
        if image is not None:
            data, name, mime = _image_bytes(image)
            if data is None:
                body, ctype = _multipart({"image_url": name})
            else:
                body, ctype = _multipart({}, ("image", name, mime, data))
            up = _call(http, "POST", base + "/openapi/v2/image/upload", key, body, ctype, req_timeout,
                       "the image upload")
            img_id = up.get("img_id")
            if not isinstance(img_id, (int, str)) or isinstance(img_id, bool) or str(img_id) == "":
                raise ProviderError("provider", "PixVerse took the image but gave no img_id")
            payload["img_id"] = int(img_id) if str(img_id).isdigit() else img_id
        url = "%s/openapi/v2/video/%s/generate" % (base, endpoint)
        # The create: called once, never retried (a retry after a lost answer could make and bill a second video).
        try:
            resp = _call(http, "POST", url, key, json.dumps(payload).encode(), "application/json", req_timeout,
                         "the create call")
        except ProviderError as e:
            if e.transient:
                e.message += ("; the create call is not retried, so no second video is made: check your PixVerse "
                              "account before trying again")
            raise
    except ProviderError as e:
        e.message = redact(e.message, [key])
        raise
    vid = resp.get("video_id")
    if not isinstance(vid, (int, str)) or isinstance(vid, bool) or str(vid) == "":
        raise ProviderError("provider", "PixVerse did not return a video id")
    job = {"provider": _PID, "model": info["id"], "endpoint": "image_to_video" if endpoint == "img" else "text_to_video",
           "id": str(vid), "status": ST_RUNNING, "state": "generating", "polls": 0, "duration": payload["duration"],
           "quality": payload["quality"]}
    if "aspect_ratio" in payload:
        job["aspect_ratio"] = payload["aspect_ratio"]
    if isinstance(resp.get("credits"), (int, float)) and not isinstance(resp.get("credits"), bool):
        job["credits"] = resp["credits"]
    return _poll(http, key, base, job, opts, clock, timeout, req_timeout)


def fetch(job, key, opts=None, http=None, sleep=time.sleep, timeout=900):
    """The result of a video made earlier (job = its id, or the job dict a timeout error carried). Polls (the first
    check at once) and downloads; never creates a video."""
    vid = job.get("id") if isinstance(job, dict) else job
    vid = str(vid).strip() if isinstance(vid, (int, str)) and not isinstance(vid, bool) else ""
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", vid):
        raise ProviderError("bad_input", "fetch needs the PixVerse video id (letters, digits, - and _)")
    opts, key, base, http, req_timeout, timeout = _setup(opts, key, http, timeout)
    j = {"provider": _PID, "id": vid, "status": None, "state": "generating", "polls": 0}
    if isinstance(job, dict):
        for k in ("model", "endpoint", "duration", "quality", "aspect_ratio"):
            if k in job:
                j[k] = job[k]
    return _poll(http, key, base, j, opts, _Clock(sleep), timeout, req_timeout, wait_first=False)


# ------------------------------------------------------------------ python -m lp.mediaprov.pixverse
_EXIT = {"auth": 13, "quota": 7, "refused": 1, "bad_input": 2, "timeout": 11, "network": 12, "provider": 1,
         "no_key": 9, "not_found": 6}


def main(argv=None):
    """Agent-friendly one-shot: key from PIXVERSE_API_KEY, JSON on stdout, lpc exit codes
    (0 ok, 1 refused/provider, 2 bad input, 6 no such model, 7 quota, 9 no key, 11 timeout, 12 network, 13 auth)."""
    import argparse
    import sys

    class _JsonArgs(argparse.ArgumentParser):
        def error(self, message):
            print(json.dumps({"ok": False, "error": {"code": "bad_input", "message": message, "provider": _PID}}))
            sys.stdout.flush()
            raise SystemExit(2)

    ap = _JsonArgs(prog="python -m lp.mediaprov.pixverse",
                   description="PixVerse own-key video generation (output is always JSON). Exit codes: 0 ok, "
                               "1 refused/provider, 2 bad input, 6 no such model, 7 quota, 9 no key, 11 timeout "
                               "(the job id is in the answer: --fetch it later), 12 network, 13 auth")
    ap.add_argument("prompt", nargs="?", default="")
    ap.add_argument("--model", default="own:pixverse/v4.5")
    ap.add_argument("--image")
    ap.add_argument("--aspect-ratio", default="16:9", choices=ASPECTS)
    ap.add_argument("--duration", type=int, default=5, choices=DURATIONS)
    ap.add_argument("--quality", default="540p", choices=QUALITIES)
    ap.add_argument("--motion-mode", default="normal", choices=MOTIONS)
    ap.add_argument("--negative-prompt")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--style", choices=STYLES)
    ap.add_argument("--out-dir")
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--poll-every", type=float, default=5)
    ap.add_argument("--fetch", metavar="VIDEO_ID", help="get a video made earlier (after a timeout); creates nothing")
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--json", action="store_true", help="accepted for the lpc convention; output is always JSON")
    a = ap.parse_args(argv)
    if a.list_models:
        print(json.dumps({"ok": True, "provider": _PID, "models": MODELS}))
        return 0
    opts = {"aspect_ratio": a.aspect_ratio, "duration": a.duration, "quality": a.quality, "motion_mode": a.motion_mode,
            "poll_every": a.poll_every}
    for k in ("image", "negative_prompt", "seed", "style", "out_dir"):
        if getattr(a, k) is not None:
            opts[k] = getattr(a, k)
    try:
        if a.fetch:
            r = fetch(a.fetch, None, {k: opts[k] for k in ("out_dir", "poll_every") if k in opts}, timeout=a.timeout)
        else:
            r = generate(a.model, a.prompt, opts, None, timeout=a.timeout)
    except ProviderError as e:
        print(json.dumps({"ok": False, "error": e.to_dict()}))
        return _EXIT.get(e.code, 1)
    except Exception as e:      # never a traceback for an agent; nothing here holds the key
        print(json.dumps({"ok": False, "error": {"code": "provider", "provider": _PID,
                                                 "message": "unexpected error: %s" % type(e).__name__}}))
        return 1
    print(json.dumps(dict(ok=True, **r)))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
