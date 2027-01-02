"""Alibaba Cloud DashScope (Model Studio) Wan images and videos, straight from this computer with your own DashScope key
(never through LogicPacks, never on credits). Stdlib only.

Contract (shared by the lp/mediaprov modules):
    PROVIDER   {"id": "dashscope", "label", "kind": "image", "kinds", "keys": ["DASHSCOPE_API_KEY"], "base", "env_base"}
    VAULT      the vault name of the key (DASHSCOPE_API_KEY)
    MODELS     [{"id": "own:dashscope/<model>", "provider", "model", "kind", "kinds", "label", "note", "api",
                 "sizes"|"resolutions", "durations", "needs_image"?}]
    ProviderError(code, message, status=None, job=None): code is one of lp/mediaprov/contract.py's CODES (auth, quota,
               refused, bad_input, timeout, network, provider, no_key, not_found), so contract.error_from keeps it as is.
               .message never carries the key (nor a piece of it, nor terminal escapes). .job is a dict with the task id
               once the paid task exists, so a task is never lost.
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900, now=time.monotonic)
        -> {"files": [{"kind", "mime", "url", "path"?, "bytes"?}], "job": {"id", "status", "model", "api", ...}}
        model  "own:dashscope/wan2.2-t2i-flash", "dashscope/wan2.2-t2i-flash" or the bare "wan2.2-t2i-flash".
        key    the DashScope key, or None (then DASHSCOPE_API_KEY from the environment).
        opts   negative_prompt, seed (0..2147483647), prompt_extend (bool), watermark (bool, default false),
               image:  size "W*H" (or "WxH", 512..1440 per side; default 1024*1024), n (1..4)
               t2v:    size "W*H" from the model's list (ratio words 16:9 / 9:16 / 1:1 pick one), duration (seconds)
               i2v:    image (https URL, data: URL or a local file, sent as a data: URL), resolution 480P|720P|1080P,
                       duration. An i2v model needs an image; a t2v model given an image is a bad_input.
               poll_every (s, default 5, min 1), request_timeout (s, default 60), out_dir (checked writable BEFORE the
               paid task; results are downloaded there WITHOUT the key, else files carry only the URL; DashScope's
               links expire after 24 h).
        Every option is checked before anything is sent, so a bad one never leaves a paid task behind.
        http   optional http(method, url, headers, body_bytes_or_None, timeout) -> (status:int, body:bytes). The default
               is urllib that never follows a redirect (a redirect would carry the key to another host).

DashScope flow (async tasks):
    POST {base}/services/aigc/text2image/image-synthesis           (Wan text-to-image)
    POST {base}/services/aigc/video-generation/video-synthesis     (Wan text-to-video and image-to-video)
        headers Authorization: Bearer <key>, X-DashScope-Async: enable -> {"output": {"task_id", "task_status"}}
    GET  {base}/tasks/<task_id> until task_status SUCCEEDED | FAILED | CANCELED (PENDING / RUNNING keep polling;
        UNKNOWN = the task expired or does not exist). Images: output.results[].url (a result may carry its own code
        instead, e.g. DataInspectionFailed); videos: output.video_url.
    Error codes: DataInspectionFailed / IPInfringementSuspect / *InappropriateContent* -> refused; Throttling* /
    Arrearage / *Quota* / AllocationQuota -> quota; InvalidApiKey / AccessDenied* / 401 / 403 -> auth;
    InvalidParameter* / 400 -> bad_input; ModelNotFound / 404 -> not_found; 5xx / InternalError -> provider.

Base URL (https only; http only on loopback, for tests):
    LP_MEDIAPROV_DASHSCOPE_BASE   a full base such as https://dashscope-intl.aliyuncs.com/api/v1
    DASHSCOPE_BASE_HTTP_API_URL   the official SDK's variable, honoured when the first is unset
    DASHSCOPE_REGION (or LP_MEDIAPROV_DASHSCOPE_REGION) intl (default, Singapore) | cn (Beijing). Keys are per region:
    an intl key does not work on cn and the other way round (the error says so).

WIRING (for M4 / the mediaprov owner; not done here because registry.py, models.json and lpc gen are shared files):
    1. lp/mediaprov/registry.py: add "dashscope" to ADAPTERS; _SAVE["dashscope"] = "out_dir";
       _ALIASES["dashscope"] = {"ratio": "size", "aspect_ratio": "size", "seconds": "duration",
       "negative": "negative_prompt"} (this module already turns 16:9 / 9:16 / 1:1 into a size).
    2. python -m lp.mediaprov.registry --write (models.json gains provider "dashscope", label "Alibaba Wan (DashScope)",
       keys [DASHSCOPE_API_KEY], kinds [image, video], base_env LP_MEDIAPROV_DASHSCOPE_BASE, and the MODELS below;
       the i2v models carry needs_image). tests/test_mediaprov_contract.py then covers it.
    3. lpc keys add dashscope -> vault name DASHSCOPE_API_KEY (out.lpc_words map), and the region hint in lpc doctor.
    4. contract.error_from needs nothing: this module raises the shared codes already.
"""
import base64
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from ..util import scrub_keys, term_safe

VAULT = "DASHSCOPE_API_KEY"
BASE_ENV = "LP_MEDIAPROV_DASHSCOPE_BASE"
SDK_BASE_ENV = "DASHSCOPE_BASE_HTTP_API_URL"
REGION_ENVS = ("LP_MEDIAPROV_DASHSCOPE_REGION", "DASHSCOPE_REGION")
BASES = {"intl": "https://dashscope-intl.aliyuncs.com/api/v1", "cn": "https://dashscope.aliyuncs.com/api/v1"}
DEFAULT_BASE = BASES["intl"]
PROVIDER = {"id": "dashscope", "label": "Alibaba Wan (DashScope)", "kind": "image", "kinds": ["image", "video"],
            "keys": [VAULT], "base": DEFAULT_BASE, "env_base": BASE_ENV,
            "docs": "https://www.alibabacloud.com/help/en/model-studio/"}
_PID = PROVIDER["id"]
CODES = ("auth", "quota", "refused", "bad_input", "timeout", "network", "provider", "no_key", "not_found")

T2I_PATH = "/services/aigc/text2image/image-synthesis"
VIDEO_PATH = "/services/aigc/video-generation/video-synthesis"
MAX_PROMPT = 800
MAX_NEGATIVE = 500
MAX_IMAGE = 10 * 1024 * 1024
MAX_DOWNLOAD = 512 * 1024 * 1024
MIN_POLL = 1.0
DEFAULT_POLL = 5.0
POLL_RETRIES = 4                 # extra tries for a poll or a download after a network blip / 5xx (never for the create)

_V22_T2V = ["1920*1080", "1080*1920", "1440*1440", "1632*1248", "1248*1632", "832*480", "480*832", "624*624"]
_V21_T2V = ["1280*720", "720*1280", "960*960", "1088*832", "832*1088", "832*480", "480*832", "624*624"]
_RATIO_SIZE = {"16:9": 0, "9:16": 1, "1:1": 2, "4:3": 3, "3:4": 4}


def _img(model, label, note):
    return {"id": "own:%s/%s" % (_PID, model), "provider": _PID, "model": model, "kind": "image", "kinds": ["image"],
            "api": "t2i", "label": label, "note": note, "n": [1, 4], "size_range": [512, 1440]}


def _vid(model, label, note, api, durations, sizes=None, resolutions=None):
    d = {"id": "own:%s/%s" % (_PID, model), "provider": _PID, "model": model, "kind": "video", "kinds": ["video"],
         "api": api, "label": label, "note": note, "durations": list(durations)}
    if sizes:
        d["sizes"] = list(sizes)
    if resolutions:
        d["resolutions"] = list(resolutions)
    if api == "i2v":
        d["needs_image"] = True
    return d


MODELS = [
    _img("wan2.2-t2i-flash", "Wan 2.2 image Flash", "fast text-to-image"),
    _img("wan2.2-t2i-plus", "Wan 2.2 image Plus", "best detail text-to-image"),
    _img("wanx2.1-t2i-turbo", "Wan 2.1 image Turbo", "fast, cheaper"),
    _img("wanx2.1-t2i-plus", "Wan 2.1 image Plus", "rich detail"),
    _vid("wan2.2-t2v-plus", "Wan 2.2 text-to-video Plus", "480P / 1080P, 5 s", "t2v", [5], sizes=_V22_T2V),
    _vid("wanx2.1-t2v-turbo", "Wan 2.1 text-to-video Turbo", "480P / 720P, 5 s", "t2v", [5], sizes=_V21_T2V),
    _vid("wanx2.1-t2v-plus", "Wan 2.1 text-to-video Plus", "720P, 5 s", "t2v", [5], sizes=_V21_T2V[:5]),
    _vid("wan2.2-i2v-plus", "Wan 2.2 image-to-video Plus", "first frame, 480P / 1080P, 5 s", "i2v", [5],
         resolutions=["480P", "1080P"]),
    _vid("wan2.2-i2v-flash", "Wan 2.2 image-to-video Flash", "first frame, fast, 480P / 720P, 5 s", "i2v", [5],
         resolutions=["480P", "720P"]),
    _vid("wanx2.1-i2v-turbo", "Wan 2.1 image-to-video Turbo", "first frame, 480P / 720P, 3-5 s", "i2v", [3, 4, 5],
         resolutions=["480P", "720P"]),
    _vid("wanx2.1-i2v-plus", "Wan 2.1 image-to-video Plus", "first frame, 720P, 5 s", "i2v", [5],
         resolutions=["720P"]),
]
_BY_NAME = {m["model"]: m for m in MODELS}

_REFUSED = re.compile(r"DataInspection|IPInfringement|InappropriateContent|data_inspection|GreenNet|sensitive", re.I)
_QUOTA = re.compile(r"^Throttling|Arrearage|Quota|FreeTierOnly|InsufficientBalance|AllocationQuota", re.I)
_AUTH = re.compile(r"InvalidApiKey|AccessDenied|Unauthorized|InvalidAccessKey|Forbidden|Unpurchased", re.I)
_NOTFOUND = re.compile(r"ModelNotFound|Model\.NotFound|NotFound\.Model", re.I)
_BAD = re.compile(r"^InvalidParameter|^BadRequest|InvalidURL|InvalidFile|InvalidImage|InvalidSize", re.I)


class ProviderError(Exception):
    """A DashScope call that gave no files. code is one of CODES; the message never holds the key."""

    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code, self.message, self.status, self.job = code, message, status, job

    def __str__(self):
        return self.message

    def to_dict(self):
        d = {"code": self.code, "message": self.message, "provider": _PID}
        if self.status is not None:
            d["status"] = self.status
        if self.job:
            d["job"] = self.job
        return d


# ------------------------------------------------------------------ key, base, words
def _key(key):
    k = os.environ.get(VAULT) if key is None else key
    if isinstance(k, dict):
        k = k.get(VAULT) or k.get("key")
    k = k.strip() if isinstance(k, str) else ""
    if not k:
        raise ProviderError("no_key", "DashScope needs your own key: set %s (or `lpc keys add dashscope`)" % VAULT)
    if len(k) > 1000 or not all(32 < ord(c) < 127 for c in k):
        raise ProviderError("no_key", "the %s value is not a usable key (spaces or odd characters in it)" % VAULT)
    return k


def _is_loopback(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def region():
    """'intl' or 'cn' from DASHSCOPE_REGION (or LP_MEDIAPROV_DASHSCOPE_REGION); a bad word is a bad_input."""
    for n in REGION_ENVS:
        v = (os.environ.get(n) or "").strip().lower()
        if v:
            v = {"international": "intl", "singapore": "intl", "sg": "intl", "ap-southeast-1": "intl", "china": "cn",
                 "beijing": "cn", "cn-beijing": "cn"}.get(v, v)
            if v not in BASES:
                raise ProviderError("bad_input", "%s must be intl or cn (got %r)" % (n, term_safe(v)[:20]))
            return v
    return "intl"


def base_url():
    """The API base: LP_MEDIAPROV_DASHSCOPE_BASE, else DASHSCOPE_BASE_HTTP_API_URL, else the region's. https only
    (http only on this computer), no user:password, no query: the key goes only there."""
    raw, name = None, None
    for n in (BASE_ENV, SDK_BASE_ENV):
        v = (os.environ.get(n) or "").strip()
        if v:
            raw, name = v, n
            break
    if raw is None:
        return BASES[region()]
    b = raw.rstrip("/")
    u = urllib.parse.urlsplit(b)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ProviderError("bad_input", "%s is not a plain http(s) base URL" % name)
    if u.scheme == "http" and not _is_loopback(u.hostname):
        raise ProviderError("bad_input", "%s must be https:// (only https keeps your DashScope key private; "
                                         "http only on this computer)" % name)
    return b


def _clean(text, key):
    return term_safe(scrub_keys(text, key))[:400]


# ------------------------------------------------------------------ HTTP
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):      # a redirect would carry the key to another host: refuse it
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def urllib_http(method, url, headers, body, timeout):
    """Default transport: (status, body bytes). HTTP errors come back as their status, not as exceptions."""
    r = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _opener.open(r, timeout=timeout) as resp:
            return resp.status, resp.read(MAX_DOWNLOAD + 1)
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(1 << 20) or b""
        finally:
            e.close()


def _code_for(status, dcode):
    """DashScope's error code word (and the HTTP status) -> a shared code."""
    dcode = dcode or ""
    if _REFUSED.search(dcode):
        return "refused"
    if _QUOTA.search(dcode) or status == 429:
        return "quota"
    if _AUTH.search(dcode) or status in (401, 403):
        return "auth"
    if _NOTFOUND.search(dcode) or status == 404:
        return "not_found"
    if _BAD.search(dcode) or status in (400, 413, 415, 422):
        return "bad_input"
    return "provider"


_WHY = {
    "refused": "DashScope's content check held this back (%s): change the prompt or the input image",
    "quota": "DashScope is rate limiting this key or the account is out of quota / overdue (%s): wait, or add funds",
    "auth": "DashScope refused the key (%s): check %s, and that it belongs to this region (%s; keys are per region, "
            "set DASHSCOPE_REGION=intl or cn)",
    "not_found": "DashScope does not know this model or has not enabled it for the key (%s)",
    "bad_input": "DashScope rejected the request (%s)",
    "provider": "DashScope failed (%s)",
}


def _why(code, dcode, msg, status):
    tag = dcode or ("HTTP %s" % status if status else "no code")
    if code == "auth":
        s = _WHY[code] % (tag, VAULT, _region_of_base())
    else:
        s = _WHY[code] % tag
    return s + (": " + msg if msg else "")


def _region_of_base():
    try:
        b = base_url()
    except ProviderError:
        return "custom base"
    for r, u in BASES.items():
        if b == u:
            return r
    return "custom base"


class _Ctx(object):
    def __init__(self, key, http, req_timeout, base):
        self.key, self.http, self.req_timeout, self.base = key, http, req_timeout, base

    def clean(self, text):
        return _clean(text, self.key)

    def call(self, method, path, payload=None, asynchronous=False):
        url = self.base + path
        headers = {"Authorization": "Bearer " + self.key, "Accept": "application/json", "User-Agent": "lp-mediaprov"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        if asynchronous:
            headers["X-DashScope-Async"] = "enable"
        try:
            status, raw = self.http(method, url, headers, body, self.req_timeout)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError("network", "could not reach DashScope (%s): %s" % (
                urllib.parse.urlsplit(url).hostname, self.clean(getattr(e, "reason", None) or type(e).__name__)))
        try:
            d = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            d = None
        if not isinstance(d, dict):
            d = {}
        dcode = self.clean(d.get("code") or "")[:80] if isinstance(d.get("code"), (str, int)) else ""
        msg = self.clean(d.get("message") or "") if isinstance(d.get("message"), str) else ""
        if 300 <= status < 400:
            raise ProviderError("provider", "DashScope answered with a redirect (%s), which is never followed with "
                                            "your key" % status, status=status)
        if status >= 500:
            code = _code_for(status, dcode) if dcode else "provider"
            raise ProviderError(code if code != "bad_input" else "provider", _why(
                code if code != "bad_input" else "provider", dcode, msg, status), status=status)
        if status >= 400 or (dcode and status != 200):
            code = _code_for(status, dcode)
            raise ProviderError(code, _why(code, dcode, msg, status), status=status)
        if status != 200:
            raise ProviderError("provider", "DashScope answered HTTP %s" % status, status=status)
        if not d:
            raise ProviderError("provider", "DashScope answered something that is not JSON", status=status)
        return d


def _transient(e):
    return e.code == "network" or (e.code == "provider" and isinstance(e.status, int) and e.status >= 500)


def _retry(fn, sleep, tries=POLL_RETRIES):
    n = 0
    while True:
        try:
            return fn()
        except ProviderError as e:
            if not _transient(e) or n >= tries:
                raise
            n += 1
            sleep(min(30.0, 2.0 * n))


# ------------------------------------------------------------------ request building
def find_model(model):
    m = str(model or "").strip()
    if m.startswith("own:"):
        m = m[4:]
    if m.startswith(_PID + "/"):
        m = m[len(_PID) + 1:]
    if m not in _BY_NAME:
        raise ProviderError("not_found", "no DashScope Wan model %r (one of: %s)" % (
            term_safe(model)[:80], ", ".join(sorted(_BY_NAME))))
    return _BY_NAME[m]


def _bool(opts, name):
    v = opts.get(name)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ProviderError("bad_input", "%s must be true or false" % name)


def _int(opts, name, lo, hi):
    v = opts.get(name)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ProviderError("bad_input", "%s must be a whole number from %d to %d" % (name, lo, hi))
    try:
        f = float(str(v).strip().rstrip("s")) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        f = float("nan")
    if f != f or f in (float("inf"), float("-inf")) or f != int(f):
        raise ProviderError("bad_input", "%s must be a whole number from %d to %d" % (name, lo, hi))
    i = int(f)
    if not lo <= i <= hi:
        raise ProviderError("bad_input", "%s must be a whole number from %d to %d" % (name, lo, hi))
    return i


def _num(opts, name, default, lo):
    v = opts.get(name)
    if v is None or v == "":
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = float("nan")
    if isinstance(v, bool) or f != f or f in (float("inf"),) or f < lo:
        raise ProviderError("bad_input", "%s must be a number >= %s" % (name, lo))
    return f


def _size_words(s):
    s = str(s).strip().lower().replace("x", "*").replace(" ", "")
    m = re.match(r"^(\d{2,5})\*(\d{2,5})$", s)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _image_size(opts):
    v = opts.get("size")
    if v is None or v == "":
        return "1024*1024"
    if str(v).strip() in _RATIO_SIZE:
        return {"16:9": "1440*810", "9:16": "810*1440", "1:1": "1024*1024", "4:3": "1280*960",
                "3:4": "960*1280"}[str(v).strip()]
    wh = _size_words(v)
    if not wh or not all(512 <= x <= 1440 for x in wh):
        raise ProviderError("bad_input", "size must be W*H with each side from 512 to 1440 (e.g. 1024*1024)")
    return "%d*%d" % wh


def _video_size(opts, m):
    sizes = m["sizes"]
    v = opts.get("size")
    if v is None or v == "":
        return sizes[0]
    w = str(v).strip()
    if w in _RATIO_SIZE and _RATIO_SIZE[w] < len(sizes):
        return sizes[_RATIO_SIZE[w]]
    wh = _size_words(w)
    s = "%d*%d" % wh if wh else None
    if s not in sizes:
        raise ProviderError("bad_input", "size for %s must be one of %s (or 16:9 / 9:16 / 1:1)" % (
            m["model"], ", ".join(sizes)))
    return s


def _image_field(v):
    """An https URL as is; a data: URL or a local file as a data: URL (capped). The path itself is never sent."""
    s = str(v).strip()
    if re.match(r"^https://", s, re.I):
        u = urllib.parse.urlsplit(s)
        if not u.hostname or u.username or u.password:
            raise ProviderError("bad_input", "image must be a plain https:// link")
        return s
    if re.match(r"^http://", s, re.I):
        raise ProviderError("bad_input", "image links must be https:// (or pass a local file)")
    if s.startswith("data:"):
        head, _, data = s.partition(",")
        if not re.match(r"^data:image/(png|jpeg|jpg|webp|bmp);base64$", head, re.I) or not data:
            raise ProviderError("bad_input", "image data: URL must be a base64 PNG, JPEG, WEBP or BMP")
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            raise ProviderError("bad_input", "image data: URL is not valid base64")
        if len(raw) > MAX_IMAGE:
            raise ProviderError("bad_input", "image is bigger than %d MB" % (MAX_IMAGE // (1024 * 1024)))
        return s
    path = os.path.expanduser(s)
    if not os.path.isfile(path):
        raise ProviderError("bad_input", "image file not found (pass an https link, a data: URL or an existing file)")
    try:
        if os.path.getsize(path) > MAX_IMAGE:
            raise ProviderError("bad_input", "image is bigger than %d MB" % (MAX_IMAGE // (1024 * 1024)))
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        raise ProviderError("bad_input", "could not read the image file: %s" % (e.strerror or type(e).__name__))
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    elif raw[:3] == b"\xff\xd8\xff":
        mime = "image/jpeg"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        mime = "image/webp"
    elif raw[:2] == b"BM":
        mime = "image/bmp"
    else:
        raise ProviderError("bad_input", "image file is not a PNG, JPEG, WEBP or BMP")
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


def build_request(model, prompt, opts):
    """(path, entry, payload) for a model + prompt + opts. Raises ProviderError (not_found | bad_input) only."""
    opts = dict(opts or {})
    m = find_model(model)
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    image = opts.get("image") or opts.get("img_url") or opts.get("image_url")
    if not prompt and m["api"] != "i2v":
        raise ProviderError("bad_input", "a prompt is needed")
    if len(prompt) > MAX_PROMPT:
        raise ProviderError("bad_input", "prompt is longer than DashScope's %d characters" % MAX_PROMPT)
    inp = {}
    if prompt:
        inp["prompt"] = prompt
    neg = opts.get("negative_prompt")
    if neg:
        neg = str(neg).strip()
        if len(neg) > MAX_NEGATIVE:
            raise ProviderError("bad_input", "negative_prompt is longer than %d characters" % MAX_NEGATIVE)
        inp["negative_prompt"] = neg
    params = {}
    seed = _int(opts, "seed", 0, 2147483647)
    if seed is not None:
        params["seed"] = seed
    pe = _bool(opts, "prompt_extend")
    if pe is not None:
        params["prompt_extend"] = pe
    wm = _bool(opts, "watermark")
    params["watermark"] = bool(wm)
    if m["api"] == "t2i":
        if image:
            raise ProviderError("bad_input", "%s makes images from text only: drop the image" % m["id"])
        params["size"] = _image_size(opts)
        n = _int(opts, "n", 1, 4)
        params["n"] = 1 if n is None else n
        return T2I_PATH, m, {"model": m["model"], "input": inp, "parameters": params}
    dur = _int(opts, "duration", 1, 60)
    if dur is not None and dur not in m["durations"]:
        raise ProviderError("bad_input", "duration for %s must be %s seconds" % (
            m["model"], " or ".join(str(d) for d in m["durations"])))
    params["duration"] = dur if dur is not None else m["durations"][-1]
    if m["api"] == "t2v":
        if image:
            raise ProviderError("bad_input", "%s is text-to-video: pick an i2v model (e.g. own:dashscope/wan2.2-i2v-flash) "
                                             "to start from an image" % m["id"])
        params["size"] = _video_size(opts, m)
    else:
        if not image:
            raise ProviderError("bad_input", "%s needs a first-frame image (--image)" % m["id"])
        res = str(opts.get("resolution") or m["resolutions"][-1]).strip().upper()
        if res not in m["resolutions"]:
            raise ProviderError("bad_input", "resolution for %s must be one of %s" % (
                m["model"], ", ".join(m["resolutions"])))
        params["resolution"] = res
        inp["img_url"] = _image_field(image)
    return VIDEO_PATH, m, {"model": m["model"], "input": inp, "parameters": params}


def _check_out_dir(out_dir):
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        raise ProviderError("bad_input", "out_dir cannot be created: %s" % (e.strerror or type(e).__name__))
    if not os.path.isdir(out_dir) or not os.access(out_dir, os.W_OK):
        raise ProviderError("bad_input", "out_dir is not a writable folder")


_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "video/mp4": ".mp4"}


def _sniff(data, kind):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    return None


def _result_url(url, base):
    """A result link DashScope gave: https, or http only when the API itself is on this computer (the fake)."""
    u = urllib.parse.urlsplit(str(url or ""))
    if u.scheme == "https" and u.hostname:
        return str(url)
    if u.scheme == "http" and _is_loopback(u.hostname) and _is_loopback(urllib.parse.urlsplit(base).hostname):
        return str(url)
    raise ProviderError("provider", "DashScope returned a result link that is not https")


def _download(http, url, out_dir, stem, n, kind, timeout):
    try:
        status, raw = http("GET", url, {"User-Agent": "lp-mediaprov"}, None, timeout)     # no key on a download
    except ProviderError:
        raise
    except Exception as e:
        raise ProviderError("network", "could not download the DashScope result (%s)" % type(e).__name__)
    if status >= 500:
        raise ProviderError("provider", "downloading the DashScope result answered %s" % status, status=status)
    if status != 200 or not raw:
        raise ProviderError("provider", "downloading the DashScope result answered %s%s" % (
            status, " (the link may have expired: DashScope keeps results 24 h)" if status in (403, 404) else ""),
            status=status)
    if len(raw) > MAX_DOWNLOAD:
        raise ProviderError("provider", "the DashScope result is bigger than %d MB" % (MAX_DOWNLOAD // (1024 * 1024)))
    mime = _sniff(raw, kind)
    if mime is None or not mime.startswith(kind + "/"):
        raise ProviderError("provider", "the DashScope result is not a%s %s file" % ("n" if kind == "image" else "", kind))
    path = os.path.join(out_dir, "%s-%d%s" % (stem, n, _EXT[mime]))
    i = 2
    while os.path.exists(path):
        path = os.path.join(out_dir, "%s-%d-%d%s" % (stem, n, i, _EXT[mime]))
        i += 1
    try:
        with open(path, "wb") as f:
            f.write(raw)
    except OSError as e:
        raise ProviderError("bad_input", "could not save the result to out_dir: %s" % (e.strerror or type(e).__name__))
    return path, len(raw), mime


def _task_error(out, ctx):
    dcode = ctx.clean(out.get("code") or "")[:80] if isinstance(out.get("code"), (str, int)) else ""
    msg = ctx.clean(out.get("message") or "") if isinstance(out.get("message"), str) else ""
    code = _code_for(None, dcode) if dcode else "provider"
    if code in ("bad_input", "not_found", "provider"):
        return "provider" if code != "bad_input" else "bad_input", dcode, msg
    return code, dcode, msg


# ------------------------------------------------------------------ generate
def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=900, now=time.monotonic):
    """Submit a Wan task at DashScope, poll it to the end, return {"files", "job"}. Only ProviderError is raised; every
    error after the submit carries job (task id, status, region) so a paid task is never lost."""
    opts = dict(opts or {})
    path, m, payload = build_request(model, prompt, opts)
    k = _key(key)
    base = base_url()
    req_timeout = _num(opts, "request_timeout", 60, 1.0)
    poll_every = max(MIN_POLL, _num(opts, "poll_every", DEFAULT_POLL, 0.0))
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "timeout must be a number of seconds")
    if not timeout > 0:
        raise ProviderError("bad_input", "timeout must be more than 0 seconds")
    out_dir = str(opts["out_dir"]) if opts.get("out_dir") else None
    if out_dir:
        _check_out_dir(out_dir)
    ctx = _Ctx(k, http or urllib_http, req_timeout, base)
    start = now()

    d = ctx.call("POST", path, payload, asynchronous=True)          # the paid part: never retried
    out = d.get("output") if isinstance(d.get("output"), dict) else {}
    task_id = out.get("task_id")
    if not isinstance(task_id, str) or not re.match(r"^[A-Za-z0-9._:-]{1,128}$", task_id):
        raise ProviderError("provider", "DashScope did not return a task id")
    job = {"provider": _PID, "model": m["id"], "api": m["api"], "id": task_id,
           "status": str(out.get("task_status") or "PENDING").upper(), "polls": 0, "region": _region_of_base()}
    if isinstance(d.get("request_id"), str):
        job["request_id"] = ctx.clean(d["request_id"])[:80]
    status_path = "/tasks/" + urllib.parse.quote(task_id, safe="")
    try:
        while True:
            st = job["status"]
            if st == "SUCCEEDED":
                break
            if st in ("FAILED", "CANCELED"):
                code, dcode, msg = _task_error(out, ctx)
                if dcode:
                    job["error"] = dcode
                if st == "CANCELED":
                    raise ProviderError("provider", "the DashScope task was canceled", job=dict(job))
                if code == "provider":
                    raise ProviderError("provider", "the DashScope task failed%s%s" % (
                        " (%s)" % dcode if dcode else "", ": " + msg if msg else ""), job=dict(job))
                raise ProviderError(code, _why(code, dcode, msg, None), job=dict(job))
            if st == "UNKNOWN":
                raise ProviderError("provider", "DashScope no longer knows task %s (it expired or does not exist)"
                                    % task_id, job=dict(job))
            if st not in ("PENDING", "RUNNING", "SUSPENDED"):
                raise ProviderError("provider", "DashScope returned an unknown task status %r" % term_safe(st)[:40],
                                    job=dict(job))
            if now() - start >= timeout:
                raise ProviderError("timeout", "DashScope task %s still %s after %ss (it may still finish there; the "
                                               "task id is in job)" % (task_id, st, int(timeout)), job=dict(job))
            sleep(poll_every)
            d = _retry(lambda: ctx.call("GET", status_path), sleep)
            job["polls"] += 1
            out = d.get("output") if isinstance(d.get("output"), dict) else {}
            job["status"] = str(out.get("task_status") or "").upper() or "UNKNOWN"

        urls, skipped = [], []
        if m["kind"] == "image":
            for r in out.get("results") or []:
                if not isinstance(r, dict):
                    continue
                if isinstance(r.get("url"), str) and r["url"]:
                    urls.append(_result_url(r["url"], base))
                elif r.get("code"):
                    skipped.append(ctx.clean(r.get("code"))[:80])
        elif isinstance(out.get("video_url"), str) and out["video_url"]:
            urls.append(_result_url(out["video_url"], base))
        if skipped:
            job["skipped"] = skipped
        if not urls:
            if skipped and any(_REFUSED.search(s) for s in skipped):
                raise ProviderError("refused", _why("refused", skipped[0], "", None), job=dict(job))
            raise ProviderError("provider", "DashScope said the task succeeded but gave no %s" % m["kind"], job=dict(job))
        job["urls"] = list(urls)
        usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        if usage:
            job["usage"] = {k2: v for k2, v in usage.items() if isinstance(v, (int, float, str)) and
                            k2 in ("image_count", "video_count", "video_duration", "video_ratio", "duration")}
        files = []
        stem = "dashscope-%s" % (re.sub(r"[^A-Za-z0-9_-]", "", task_id)[:24] or "task")
        for n, url in enumerate(urls):
            f = {"kind": m["kind"], "mime": "video/mp4" if m["kind"] == "video" else "image/png", "url": url}
            if out_dir:
                f["path"], f["bytes"], f["mime"] = _retry(
                    lambda: _download(ctx.http, url, out_dir, stem, n, m["kind"], req_timeout * 5), sleep)
            files.append(f)
    except ProviderError as e:
        job["elapsed"] = round(now() - start, 3)
        if not e.job:
            e.job = dict(job)
        raise
    job["elapsed"] = round(now() - start, 3)
    return {"files": files, "job": job}


# ------------------------------------------------------------------ python -m lp.mediaprov.dashscope
def _exit(code):
    try:
        from .contract import EXIT_FOR
        return EXIT_FOR[code][1]
    except Exception:
        return 1


def main(argv=None):
    """Agent-friendly one-shot: key from DASHSCOPE_API_KEY, JSON on stdout. Exit codes follow lp/lpc/out.py: 0 ok,
    2 bad input, 6 no such model, 7 quota/rate limit, 9 no key, 11 timeout, 12 network, 13 key refused, 1 refused/failed."""
    import argparse
    import sys

    class _JsonArgs(argparse.ArgumentParser):
        def error(self, message):
            print(json.dumps({"ok": False, "error": {"code": "bad_input", "message": term_safe(message)[:300],
                                                     "provider": _PID}}))
            sys.stdout.flush()
            raise SystemExit(2)

    ap = _JsonArgs(prog="python -m lp.mediaprov.dashscope",
                   description="Alibaba Wan images/videos with your own DashScope key (output is always JSON; exit codes: "
                               "0 ok, 1 refused/failed, 2 bad input, 6 no such model, 7 quota, 9 no key, 11 timeout, "
                               "12 network, 13 key refused)")
    ap.add_argument("prompt", nargs="?", default="")
    ap.add_argument("--model", default="own:dashscope/wan2.2-t2i-flash")
    ap.add_argument("--size")
    ap.add_argument("--n", type=int)
    ap.add_argument("--duration", type=int)
    ap.add_argument("--resolution")
    ap.add_argument("--image")
    ap.add_argument("--negative-prompt")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--out-dir")
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--poll-every", type=float, default=DEFAULT_POLL)
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--json", action="store_true", help="accepted for the lpc convention; output is always JSON")
    a = ap.parse_args(argv)
    if a.list_models:
        print(json.dumps({"ok": True, "provider": PROVIDER, "models": MODELS}))
        return 0
    opts = {"poll_every": a.poll_every}
    for name in ("size", "n", "duration", "resolution", "image", "negative_prompt", "seed", "out_dir"):
        v = getattr(a, name)
        if v is not None:
            opts[name] = v
    try:
        r = generate(a.model, a.prompt, opts, None, timeout=a.timeout)
    except ProviderError as e:
        print(json.dumps({"ok": False, "error": e.to_dict()}))
        return _exit(e.code)
    except Exception as e:      # never a traceback for an agent; nothing here holds the key
        print(json.dumps({"ok": False, "error": {"code": "provider", "provider": _PID,
                                                 "message": "unexpected error: %s" % type(e).__name__}}))
        return 1
    print(json.dumps(dict(ok=True, **r)))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
