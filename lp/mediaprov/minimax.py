"""MiniMax Hailuo video, straight from this computer with your own MiniMax key (never through LogicPacks, never on credits).

Contract (shared by the lp/mediaprov modules; same shape as runway, stability, ideogram, luma):
    PROVIDER   {"id": "minimax", "label", "kind": "video", "keys": [env/vault names], "base", "env_base"}
    VAULT      the vault name of the key (MINIMAX_API_KEY)
    MODELS     [{"id": "own:minimax/<model>", "provider", "api", "model", "kind": "video", "label", "note", "ratios",
                 "images", "videos", "durations", "seconds" [min, max], "frames", "last", "resolutions", "needs_image"?}]
    ProviderError(code, message, status=None, job=None): code is one of CODES = auth | quota | refused | bad_input |
               timeout | provider; .message never carries the key (nor a piece of it, nor terminal escapes); .job is the
               MiniMax task id once the task exists. Raised with no exception chain: no traceback holds the key.
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900)
        -> {"files": [{"url", "mime": "video/mp4", "bytes", "ext": "mp4", "name", "path"?}], "job": "<task id>",
            "provider": "minimax", "model": "own:minimax/<model>", "kind": "video", "status": "done",
            "meta": {"file_id", "width", "height", "waited"}}
        model  "own:minimax/MiniMax-Hailuo-02" or the bare "MiniMax-Hailuo-02".
        opts   a dict: seconds (6 | 10), resolution ("512P" | "768P" | "1080P"), image (first frame: https URL, data: URI
               or a local file path), last_image (last frame, Hailuo-02), prompt_optimizer (bool), poll (seconds between
               checks, default 10, never under MIN_POLL), out_dir (also save the video there; the file gets a "path").
               Every option is checked before anything is sent, so a bad one never leaves a paid task behind.
        http   optional callable http(method, url, headers, body, timeout) -> (status, headers, body bytes); the default is
               urllib that never follows a redirect while the key is on the request, and follows a download redirect
               only to https.
        sleep  called between task checks; timeout is the most seconds spent waiting for the task (the sleeps, and the
               wall clock too).
    Base URL: env LP_MEDIAPROV_MINIMAX_BASE (default https://api.minimax.io; https only, except loopback for tests).

Flow: POST /v1/video_generation -> task_id; GET /v1/query/video_generation?task_id= until Success | Fail;
GET /v1/files/retrieve?file_id= -> download_url; download it. The key is only ever sent to the API's own scheme and host
(https); download links must be https (http only when the API itself is on this computer).
"""
import base64
import collections.abc
import ipaddress
import json
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from ..util import scrub_keys, term_safe

VAULT = "MINIMAX_API_KEY"
BASE_ENV = "LP_MEDIAPROV_MINIMAX_BASE"
DEFAULT_BASE = "https://api.minimax.io"
PROVIDER = {"id": "minimax", "label": "MiniMax Hailuo", "kind": "video", "keys": [VAULT], "base": DEFAULT_BASE,
            "env_base": BASE_ENV}
_PID = PROVIDER["id"]
CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")
MAX_PROMPT = 2000
MAX_DOWNLOAD = 512 * 1024 * 1024
MAX_IMAGE = 20 * 1024 * 1024
MIN_POLL = 2.0
DEFAULT_POLL = 10.0
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _m(model, label, note, seconds, frames, last, resolutions, **extra):
    d = {"id": "own:%s/%s" % (_PID, model), "provider": _PID, "api": _PID, "model": model, "kind": "video", "label": label,
         "note": note, "ratios": ["16:9"], "images": 1 if frames else 0, "videos": 0,
         "durations": sorted({seconds[0], seconds[1]}), "seconds": list(seconds), "frames": frames, "last": last,
         "resolutions": list(resolutions)}
    d.update(extra)
    return d


MODELS = [
    _m("MiniMax-Hailuo-2.3", "Hailuo 2.3", "newest, 768P/1080P", [6, 10], True, False, ["768P", "1080P"]),
    _m("MiniMax-Hailuo-02", "Hailuo 02", "first + last frame", [6, 10], True, True, ["512P", "768P", "1080P"]),
    _m("T2V-01-Director", "Hailuo T2V-01 Director", "camera moves in the prompt", [6, 6], False, False, ["720P"]),
    _m("I2V-01-Director", "Hailuo I2V-01 Director", "needs a first frame", [6, 6], True, False, ["720P"], needs_image=True),
]
_BY_NAME = {m["model"]: m for m in MODELS}

# MiniMax base_resp.status_code -> contract code.
_STATUS = {1004: "auth", 2049: "auth", 1002: "quota", 1008: "quota", 1039: "quota", 2056: "quota",
           1026: "refused", 1027: "refused", 2013: "bad_input", 1042: "bad_input", 2048: "bad_input", 1001: "timeout"}


class ProviderError(Exception):
    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.job = job
        self.provider = _PID

    def __str__(self):
        return "%s (%s): %s" % (_PID, self.code, self.args[0] if self.args else "")


def _safe(text, key):
    return term_safe(scrub_keys(text, key))[:400]


def _ident(value, key):
    """A server-given id (task id, file id, status) made safe to print: no escapes, no odd characters, no key.
    Ids are often long digit runs, so only the key or a 10+ character piece of it counts as a leak here (a 6-character
    piece, as scrub_keys uses for free text, would hide ordinary task ids)."""
    s = re.sub(r"[^A-Za-z0-9_.:-]", "", term_safe(value))[:96]
    k = str(key or "")
    n = min(10, len(k))
    if n >= 6 and any(k[i:i + n] in s for i in range(len(k) - n + 1)):
        return "(hidden: it held your key)"
    s = re.sub(r"[^A-Za-z0-9_.:() -]", "", scrub_keys(s))[:64]
    return s or "?"


def _check_key(key, name):
    key = str(key or "").strip()
    if not key:
        raise ProviderError("auth", "no %s key (add one: lp keys own add %s)" % (name, name.lower()))
    if any(ord(c) < 0x21 or ord(c) > 0x7e for c in key):
        raise ProviderError("auth", "the %s key has a space, line break or other odd character in it: paste it again" % name)
    return key


def _is_loop(host):
    host = (host or "").lower().strip("[]")
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_private_ip(host):
    try:
        ip = ipaddress.ip_address((host or "").strip("[]"))
    except ValueError:
        return False
    return ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def _url_ok(url, base_loop):
    """A provider-given download URL may be fetched: https to a public host (http and loopback only in local tests)."""
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    if not host or u.username or u.password:
        return False
    if _is_loop(host):
        return base_loop and u.scheme in ("https", "http")
    if u.scheme != "https":
        return False
    return not _is_private_ip(host)


def _same_origin(url, base):
    a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base)
    return (a.scheme, a.netloc.lower()) == (b.scheme, b.netloc.lower())


def _opts(opts):
    if opts is None:
        return {}
    if not isinstance(opts, collections.abc.Mapping):
        raise ProviderError("bad_input", "opts must be a dict of options")
    return dict(opts)


def _base():
    raw = (os.environ.get(BASE_ENV) or DEFAULT_BASE).strip().rstrip("/")
    u = urllib.parse.urlsplit(raw)
    host = (u.hostname or "").lower()
    loop = _is_loop(host)
    if u.scheme not in ("https", "http") or not host or u.username or u.password or u.query or u.fragment:
        raise ProviderError("bad_input", "%s is not an API root URL (https://host[/path])" % BASE_ENV)
    if u.scheme == "http" and not loop:
        raise ProviderError("bad_input", "%s must be https:// (http:// only for this computer)" % BASE_ENV)
    return raw


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HttpsRedirect(urllib.request.HTTPRedirectHandler):
    """Downloads (no key on them) follow a redirect only to https on a public host."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme != "https" or _is_loop(u.hostname) or _is_private_ip(u.hostname):
            raise ProviderError("provider", "the download redirected to a link that is not public https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_keyed_opener = urllib.request.build_opener(_NoRedirect)
_plain_opener = urllib.request.build_opener(_HttpsRedirect)


def _urllib_http(method, url, headers, body, timeout):
    """Default transport: (status, headers, body). Redirects are refused while an Authorization header is on the request."""
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    opener = _keyed_opener if any(k.lower() == "authorization" for k in (headers or {})) else _plain_opener
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), _read_capped(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, dict(e.headers or {}), e.read(65536) or b""
        finally:
            e.close()


def _read_capped(r):
    out, n = [], 0
    while True:
        b = r.read(1 << 20)
        if not b:
            return b"".join(out)
        n += len(b)
        if n > MAX_DOWNLOAD:
            raise ProviderError("provider", "the answer is bigger than %d MB" % (MAX_DOWNLOAD >> 20))
        out.append(b)


def _http_code(status, msg):
    if status in (401, 403):
        return "auth"
    if status in (402, 429):
        return "quota"
    if status in (408, 504):
        return "timeout"
    if status in (400, 404, 413, 422):
        return "bad_input"
    return "provider"


def _call(http, method, url, key, body=None, timeout=60, auth=True):
    headers = {"Accept": "application/json", "User-Agent": "logicpacks-mediaprov"}
    if auth:
        headers["Authorization"] = "Bearer " + key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    host = urllib.parse.urlsplit(url).hostname
    try:
        status, _h, raw = http(method, url, headers, data, timeout)
    except ProviderError:
        raise
    except TimeoutError:
        err = ProviderError("timeout", "%s did not answer in %ss" % (host, timeout))
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        code = "timeout" if "timed out" in str(reason) else "provider"
        err = ProviderError(code, "could not reach %s: %s" % (host, _safe(reason, key)))
    else:
        return status, raw
    # Raised outside the except block: no __context__ chain that could carry the key (e.g. "Invalid header value").
    raise err


def _json(status, raw, key, what):
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        d = None
    if 300 <= status < 400:
        raise ProviderError("provider", "%s answered with a redirect, which is not followed with your key" % what)
    if not isinstance(d, dict):
        if status >= 400:
            raise ProviderError(_http_code(status, ""), "%s answered %s" % (what, status), status=status)
        raise ProviderError("provider", "%s answered %s with something that is not JSON" % (what, status))
    br = d.get("base_resp") if isinstance(d.get("base_resp"), dict) else {}
    sc = br.get("status_code")
    err = d.get("error")
    msg = br.get("status_msg") or d.get("message") or (err.get("message") if isinstance(err, dict) else err)
    if status >= 400:
        code = _STATUS.get(sc) or _http_code(status, msg)
        raise ProviderError(code, "%s answered %s%s" % (what, status, (": " + _safe(msg, key)) if msg else ""), status=status)
    if sc not in (None, 0):
        raise ProviderError(_STATUS.get(sc, "provider"), "%s refused (%s)%s" % (what, _ident(sc, key), (": " + _safe(msg, key)) if msg else ""))
    return d


def _image(value, key):
    """A first/last frame as MiniMax takes it: an https URL or a data: URI (a local file is read and encoded)."""
    v = str(value or "").strip()
    if v.startswith(("https://", "http://", "data:")):
        return v
    path = os.path.expanduser(v)
    if not os.path.isfile(path):
        raise ProviderError("bad_input", "the frame image is not a URL nor a file here: %s" % _safe(v, key))
    if os.path.getsize(path) > MAX_IMAGE:
        raise ProviderError("bad_input", "the frame image is over %d MB" % (MAX_IMAGE >> 20))
    mime = mimetypes.guess_type(path)[0] or "image/png"
    if not mime.startswith("image/"):
        raise ProviderError("bad_input", "the frame must be an image (jpg, png, webp)")
    with open(path, "rb") as f:
        return "data:%s;base64,%s" % (mime, base64.b64encode(f.read()).decode())


def _model(model, key):
    m = str(model or "").strip()
    if m.startswith("own:%s/" % _PID):
        m = m[len("own:%s/" % _PID):]
    if not MODEL_RE.match(m):
        raise ProviderError("bad_input", "not a MiniMax model id: %s" % _safe(model, key))
    return m


def _poll(opts):
    raw = opts.get("poll", DEFAULT_POLL)
    try:
        poll = float(DEFAULT_POLL if raw is None else raw)
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "poll is a number of seconds") from None
    if poll != poll or poll in (float("inf"), float("-inf")):
        raise ProviderError("bad_input", "poll is a number of seconds")
    return min(max(MIN_POLL, poll), 300.0)


def _out_dir(opts, key):
    d = opts.get("out_dir")
    if not d:
        return None
    d = os.path.abspath(os.path.expanduser(str(d)))
    if os.path.exists(d) and not os.path.isdir(d):
        raise ProviderError("bad_input", "out_dir is not a folder: %s" % _safe(d, key))
    return d


def _body(model, prompt, opts, key):
    prompt = str(prompt or "").strip()
    m = _BY_NAME.get(model, {})
    if not prompt and not opts.get("image"):
        raise ProviderError("bad_input", "a prompt (or a first frame) is needed")
    if len(prompt) > MAX_PROMPT:
        raise ProviderError("bad_input", "the prompt is over %d characters" % MAX_PROMPT)
    if m.get("needs_image") and not opts.get("image"):
        raise ProviderError("bad_input", "%s makes video from a first frame: give opts image" % model)
    body = {"model": model, "prompt": prompt}
    if opts.get("seconds") is not None:
        try:
            s = int(opts["seconds"])
        except (TypeError, ValueError):
            raise ProviderError("bad_input", "seconds is a whole number") from None
        lo, hi = m.get("seconds", [1, 60])
        if not lo <= s <= hi:
            raise ProviderError("bad_input", "%s makes %s-%s second videos" % (model, lo, hi))
        body["duration"] = s
    if opts.get("resolution"):
        r = str(opts["resolution"]).upper()
        if m.get("resolutions") and r not in m["resolutions"]:
            raise ProviderError("bad_input", "%s takes resolution %s" % (model, " | ".join(m["resolutions"])))
        body["resolution"] = r
    if opts.get("image"):
        body["first_frame_image"] = _image(opts["image"], key)
    if opts.get("last_image"):
        if m and not m.get("last"):
            raise ProviderError("bad_input", "%s takes no last frame" % model)
        body["last_frame_image"] = _image(opts["last_image"], key)
    if opts.get("prompt_optimizer") is not None:
        body["prompt_optimizer"] = bool(opts["prompt_optimizer"])
    return body


def _save(out_dir, name, data, key):
    try:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(data)
    except OSError as e:
        raise ProviderError("provider", "could not save the video in %s: %s" % (_safe(out_dir, key), _safe(e.strerror or e, key))) from None
    return path


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900):
    opts = _opts(opts)
    key = _check_key(key, "MiniMax")
    http = http or _urllib_http
    base = _base()
    base_loop = _is_loop(urllib.parse.urlsplit(base).hostname)
    model = _model(model, key)
    body = _body(model, prompt, opts, key)
    poll = _poll(opts)
    out_dir = _out_dir(opts, key)
    try:
        timeout = max(0.0, float(timeout))
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "timeout is a number of seconds") from None

    st, raw = _call(http, "POST", base + "/v1/video_generation", key, body)
    task = str(_json(st, raw, key, "MiniMax video_generation").get("task_id") or "")
    if not task:
        raise ProviderError("provider", "MiniMax gave no task id")
    tid = _ident(task, key)

    def fail(code, msg, status=None):
        return ProviderError(code, msg, status=status, job=tid)

    t0 = time.monotonic()
    waited, q = 0.0, {}
    while True:
        st, raw = _call(http, "GET", base + "/v1/query/video_generation?" + urllib.parse.urlencode({"task_id": task}), key)
        try:
            q = _json(st, raw, key, "MiniMax task %s" % tid)
        except ProviderError as e:
            e.job = tid
            raise
        status = str(q.get("status") or "").lower()
        if status == "success":
            break
        if status in ("fail", "failed"):
            br = q.get("base_resp") if isinstance(q.get("base_resp"), dict) else {}
            code = _STATUS.get(br.get("status_code"), "provider")
            msg = q.get("error_message") or br.get("status_msg") or "the video was not made"
            raise fail(code, "MiniMax task %s failed: %s" % (tid, _safe(msg, key)))
        if waited >= timeout or time.monotonic() - t0 >= timeout:
            raise fail("timeout", "MiniMax task %s still %s after %ss (it may still finish at MiniMax)"
                       % (tid, _ident(status, key) if status else "waiting", int(max(waited, time.monotonic() - t0))))
        sleep(poll)
        waited += poll

    fid = str(q.get("file_id") or "")
    if not fid:
        raise fail("provider", "MiniMax task %s finished without a file" % tid)
    st, raw = _call(http, "GET", base + "/v1/files/retrieve?" + urllib.parse.urlencode({"file_id": fid}), key)
    try:
        f = _json(st, raw, key, "MiniMax files/retrieve").get("file") or {}
    except ProviderError as e:
        e.job = tid
        raise
    url = str((f.get("download_url") if isinstance(f, dict) else "") or "")
    if not url.startswith(("https://", "http://")):
        raise fail("provider", "MiniMax gave no download URL for file %s" % _ident(fid, key))
    if not _url_ok(url, base_loop):
        raise fail("provider", "MiniMax gave a download link that is not public https; it was not fetched")
    # The key goes only to the API's own scheme and host; the download (a signed CDN URL) is fetched without it.
    st, data = _call(http, "GET", url, key, timeout=300, auth=_same_origin(url, base))
    if st >= 400 or not data:
        raise fail("provider", "the MiniMax download answered %s" % st, status=st)
    if data[:1] in (b"<", b"{"):
        raise fail("provider", "the MiniMax download is a page, not a video")
    stem = "" if tid.startswith("(") else re.sub(r"[^A-Za-z0-9_-]", "", tid)
    name = "%s.mp4" % (stem or "video")
    item = {"url": url, "mime": "video/mp4", "bytes": data, "ext": "mp4", "name": name}
    if out_dir:
        item["path"] = _save(out_dir, name, data, key)
    return {
        "files": [item],
        "job": tid, "provider": _PID, "model": "own:%s/%s" % (_PID, model), "kind": "video", "status": "done",
        "meta": {"file_id": _ident(fid, key), "width": q.get("video_width"), "height": q.get("video_height"),
                 "waited": waited},
    }
