"""BytePlus ModelArk own-key adapter: Seedream / SeedEdit images and Seedance video, direct on ModelArk. Stdlib only.

Why: Seedream and Seedance exist in lp/own_media_models.json only through Replicate / fal. Calling ModelArk with the
user's own ARK_API_KEY is a cheaper, shorter route to the same models (no reseller margin, no extra queue).

Contract (shared by every module in lp/mediaprov, results normalised by lp/mediaprov/contract.py):
  PROVIDER   dict: id "ark", name, kind, keys ("ARK_API_KEY",), base, env_base, docs.
  MODELS     dict: 'own:ark/<model>' -> {name, kind, label, ...option ranges...}.
  ProviderError(code, message, status=None, job=None): a contract.MediaError; code is one of contract.CODES
             (auth, quota, refused, bad_input, timeout, network, provider, no_key, not_found). .job is the task id
             (string) and .job_detail the whole task dict, so a paid task can always be found again. Never holds the key.
  generate(model, prompt, opts, key=None, http=None, sleep=time.sleep, timeout=900, now=time.monotonic)
      -> {'files': [{'kind', 'mime', 'url'?, 'path'?, 'bytes'?}], 'job': {...}}
  generate_result(model, prompt, opts=None, key=None, out_dir=None, ...) -> the shared contract result.

ModelArk specifics:
  - Key: ARK_API_KEY (Authorization: Bearer). `key` may be the key string or None (then ARK_API_KEY is read).
  - Base URL: env LP_MEDIAPROV_ARK_BASE, else https://ark.ap-southeast.bytepluses.com/api/v3. https only (plain http is
    accepted only for 127.0.0.1 / localhost, for local fakes). The key never leaves that host: keyed requests refuse
    redirects, result downloads carry no Authorization header and only go to https links.
  - Images: POST {base}/images/generations (synchronous). Seedream 4.0 takes size "1K"/"2K"/"4K" or "WxH" (total pixels
    1280x720 .. 4096x4096, aspect 1/16..16); Seedream 4.5 only "2K"/"4K" or "WxH" with 2560x1440 .. 4096x4096 pixels.
    Both take up to 10 reference images and n 1..15 (sequential generation). The image call waits for every image, so
    its socket timeout is not the 60 s poll default: unless request_timeout is given it scales with n and size
    (about 90 s + 45 s per image, 1.5x at 4K), capped by the overall timeout;
    Seedream 3.0 takes "WxH" with each side 512..2048 and guidance_scale 1..10; SeedEdit 3.0 needs an image and
    size "adaptive". `ratio` ("16:9" ...) picks the model's recommended size.
  - Video: POST {base}/contents/generations/tasks -> {"id"}, poll GET .../tasks/{id} (queued -> running -> succeeded |
    failed | cancelled | expired), then download content.video_url. Options: duration (model range), resolution
    480p/720p/1080p, ratio, seed, camera_fixed, watermark, image (first frame), last_image, reference_images (lite-i2v).
    They go as ModelArk text commands after the prompt (--resolution 720p --ratio 16:9 --duration 5 ...); a prompt
    that already holds such a command is refused so the checks below cannot be bypassed.
  - Every option is checked BEFORE the paid call (size, duration, n, seed, images, out_dir writable).
  - opts common: out_dir (checked writable first; files are saved there, else files carry the URL / bytes),
    request_timeout (s; default 60 for video calls, scaled for images, see above), poll_every (s, default 5, at
    least 2 against a real (non-loopback) base), watermark (default False), seed.
  - Polls and downloads retry network blips, 5xx and 429 (rate limit) with backoff; the submit is never retried
    (it is paid). A video task that fails any other way still reports its task id (job) so it can be found again.
  - Lite I2V reference-image mode is held to 480p/720p and a fixed ratio (no 1080p, no adaptive), conservative until
    checked against a live call. API facts here come from the ModelArk docs and are not yet live-verified.

http (injectable): http(method, url, headers, body_bytes_or_None, timeout) -> (status:int, body:bytes).

WIRING (not done here: those files belong to the media / M4 owners):
  - lp/mediaprov/registry.py: add "ark" to ADAPTERS, _SAVE["ark"] = "out_dir", _ALIASES["ark"] = {"seconds": "duration",
    "aspect_ratio": "ratio"} (ModelArk has no negative prompt); then `python -m lp.mediaprov.registry --write` regenerates models.json.
  - lp/own_media_models.json: Seedream 4.5 / Seedance entries exist only under replicate / fal; an "own:ark/..." route
    (key ARK_API_KEY) is the cheaper direct path when the user has a BytePlus key. lpc gen should prefer it when
    ARK_API_KEY is set and the registry marks the same family.
  - lp keys / vault: ARK_API_KEY as the vault name (lp keys add ARK_API_KEY).
CLI: python -m lp.mediaprov.ark "a prompt" --model own:ark/seedream-4-0-250828 --out-dir out --json
"""
import base64
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import contract

PROVIDER = {
    "id": "ark",
    "name": "BytePlus ModelArk",
    "label": "BytePlus ModelArk",
    "kind": "image+video",
    "keys": ("ARK_API_KEY",),
    "base": "https://ark.ap-southeast.bytepluses.com/api/v3",
    "env_base": "LP_MEDIAPROV_ARK_BASE",
    "docs": "https://docs.byteplus.com/en/docs/ModelArk/",
}
KEY_NAMES = PROVIDER["keys"]
LABEL = PROVIDER["label"]

RATIOS_VIDEO = ("16:9", "4:3", "1:1", "3:4", "9:16", "21:9")
RESOLUTIONS = ("480p", "720p", "1080p")

# Recommended sizes per aspect ratio (ModelArk docs).
_SIZES_4 = {"1:1": "2048x2048", "4:3": "2304x1728", "3:4": "1728x2304", "16:9": "2560x1440", "9:16": "1440x2560",
            "3:2": "2496x1664", "2:3": "1664x2496", "21:9": "3024x1296"}
_SIZES_3 = {"1:1": "1024x1024", "4:3": "1152x864", "3:4": "864x1152", "16:9": "1280x720", "9:16": "720x1280",
            "3:2": "1248x832", "2:3": "832x1248", "21:9": "1512x648"}


def _img(name, label, family, note=""):
    m = {"name": name, "model": name, "kind": "image", "kinds": ["image"], "label": label, "family": family,
         "note": note}
    if family == "seedream4":
        m.update(sizes=["1K", "2K", "4K"], ratios=sorted(_SIZES_4), max_n=15, max_refs=10, default_size="2K",
                 min_pixels=1280 * 720)
    elif family == "seedream45":
        m.update(sizes=["2K", "4K"], ratios=sorted(_SIZES_4), max_n=15, max_refs=10, default_size="2K",
                 min_pixels=2560 * 1440)
    elif family == "seedream3":
        m.update(sizes=sorted(_SIZES_3.values()), ratios=sorted(_SIZES_3), max_n=1, max_refs=0,
                 default_size="1024x1024", guidance=[1, 10])
    else:                                      # seededit
        m.update(sizes=["adaptive"], ratios=[], max_n=1, max_refs=1, default_size="adaptive", guidance=[1, 10],
                 needs_image=True)
    return m


def _vid(name, label, t2v=True, i2v=True, last=False, refs=0, note=""):
    m = {"name": name, "model": name, "kind": "video", "kinds": ["video"], "label": label, "note": note,
         "durations": [2, 12], "resolutions": list(RESOLUTIONS), "ratios": list(RATIOS_VIDEO), "text2video": t2v,
         "image2video": i2v, "last_frame": last, "max_refs": refs, "default_resolution": "720p", "default_duration": 5}
    if not t2v:
        m["needs_image"] = True
    return m


MODELS = {"own:ark/" + m["name"]: m for m in (
    _img("seedream-4-5-251128", "Seedream 4.5 (ModelArk)", "seedream45", "direct, own BytePlus key"),
    _img("seedream-4-0-250828", "Seedream 4.0 (ModelArk)", "seedream4", "direct, own BytePlus key"),
    _img("seedream-3-0-t2i-250415", "Seedream 3.0 (ModelArk)", "seedream3"),
    _img("seededit-3-0-i2i-250628", "SeedEdit 3.0 (ModelArk)", "seededit", "edits an input image"),
    _vid("seedance-1-0-pro-250528", "Seedance 1.0 Pro (ModelArk)", last=True),
    _vid("seedance-1-0-pro-fast-251015", "Seedance 1.0 Pro Fast (ModelArk)", note="quick drafts"),
    _vid("seedance-1-0-lite-t2v-250428", "Seedance 1.0 Lite T2V (ModelArk)", i2v=False),
    _vid("seedance-1-0-lite-i2v-250428", "Seedance 1.0 Lite I2V (ModelArk)", t2v=False, last=True, refs=4,
         note="reference images: 480p/720p, fixed ratio"),
)}

ERROR_CODES = contract.CODES
TRANSIENT_RETRIES = 4
RATE_LIMIT_RETRIES = 6
MIN_POLL_REMOTE = 2.0
_REF_RESOLUTIONS = ("480p", "720p")
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PROMPT = 4000
_CMD = re.compile(r"(^|\s)--(resolution|rs|ratio|rt|duration|dur|frames|seed|camerafixed|cf|watermark|wm|fps)\b", re.I)
_OK_DONE, _RUNNING, _BAD_DONE = ("succeeded",), ("queued", "running"), ("failed", "cancelled", "expired")


class ProviderError(contract.MediaError):
    """A ModelArk call that gave no files. code in contract.CODES; .job = task id, .job_detail = the task dict."""

    def __init__(self, code, message, status=None, job=None, model=None, hint=None):
        detail = dict(job) if isinstance(job, dict) else None
        super().__init__(code, message, provider=PROVIDER["id"], model=model, status=status,
                         job=contract.job_id(job), hint=hint, label=LABEL, keys=KEY_NAMES)
        self.job_detail = detail

    def to_dict(self):
        d = super().to_dict()
        if self.job_detail:
            d["job_detail"] = self.job_detail
        return d


# ------------------------------------------------------------------ key, base, transport
def get_key(key=None):
    k = key if key is not None else os.environ.get("ARK_API_KEY")
    k = k.strip() if isinstance(k, str) else ""
    if not k:
        raise ProviderError("no_key", "no BytePlus ModelArk key: set ARK_API_KEY")
    if any(c in k for c in "\r\n") or not k.isprintable():
        raise ProviderError("auth", "the ARK_API_KEY value is malformed (it holds control characters)")
    return k


def base_url():
    b = (os.environ.get(PROVIDER["env_base"]) or PROVIDER["base"]).strip().rstrip("/")
    u = urllib.parse.urlsplit(b)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ProviderError("bad_input", "%s is not an https URL" % PROVIDER["env_base"])
    if u.scheme == "http" and not contract._is_loopback(u.hostname):
        raise ProviderError("bad_input", "%s must be https:// (only https keeps your ModelArk key private; plain "
                                         "http is allowed only for 127.0.0.1 / localhost)" % PROVIDER["env_base"])
    return b


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):      # a redirect would carry the key to another host: refuse it
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_http(method, url, headers, body, timeout):
    """Default transport: (status, body bytes). HTTP errors come back as their status, not as exceptions."""
    r = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _OPENER.open(r, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read() or b""
        finally:
            e.close()


def _err_of(d):
    e = d.get("error") if isinstance(d, dict) else None
    if isinstance(e, dict):
        return str(e.get("code") or ""), str(e.get("message") or "")
    if isinstance(e, str):
        return "", e
    return "", ""


def classify(status, code, msg):
    """(shared code, words) for a ModelArk error answer."""
    c = (code or "").lower()
    if "sensitive" in c or "risk" in c or contract._REFUSAL.search(msg or ""):
        return "refused", "ModelArk's safety check held this back"
    if "overdue" in c or "quota" in c or "insufficient" in c or status == 402:
        return "quota", "the ModelArk account is out of balance or quota"
    if status == 429 or "ratelimit" in c or "rate_limit" in c:
        return "quota", "ModelArk is rate limiting this key"
    if "modelnotopen" in c or "notactivated" in c:
        return "auth", "this model is not activated for the key's account (activate it in the ModelArk console)"
    if status in (401, 403) or "authentication" in c or "accessdenied" in c or "apikey" in c:
        return "auth", "ModelArk refused the key (check ARK_API_KEY)"
    if status == 404 or "notfound" in c:
        return "not_found", "ModelArk does not know this model or task"
    if status >= 500 or "internal" in c or "serviceunavailable" in c:
        return "provider", "ModelArk had a server error (%s)" % status
    return "bad_input", "ModelArk rejected the request (%s)" % status


class _Ctx(object):
    def __init__(self, key, http, req_timeout, model):
        self.key, self.http, self.req_timeout, self.model = key, http, req_timeout, model

    def scrub(self, text):
        return contract.scrub(text, [self.key])[:400]

    def call(self, method, url, payload=None):
        headers = {"Authorization": "Bearer " + self.key, "Content-Type": "application/json",
                   "Accept": "application/json", "User-Agent": "logicpacks-lpc"}
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        try:
            status, raw = self.http(method, url, headers, body, self.req_timeout)
        except ProviderError:
            raise
        except Exception as e:                 # transport failure: never a traceback, never the key
            raise ProviderError("network", "could not reach ModelArk (%s): %s" % (
                urllib.parse.urlsplit(url).hostname, self.scrub(getattr(e, "reason", None) or type(e).__name__)),
                model=self.model)
        try:
            d = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            d = None
        if 300 <= status < 400:
            raise ProviderError("provider", "ModelArk answered with a redirect, which is not followed with your key",
                                status=status, model=self.model)
        code, msg = _err_of(d)
        if status < 400 and isinstance(d, dict) and isinstance(d.get("status"), str):
            code = ""                          # a task poll: its error belongs to the task (failed), read by the caller
        if status >= 400 or code:
            kind, words = classify(status, code, msg)
            detail = self.scrub(("%s: %s" % (code, msg)) if code else msg).strip(": ")
            raise ProviderError(kind, words + (" [%s]" % detail if detail else ""), status=status, model=self.model)
        if not isinstance(d, dict):
            raise ProviderError("provider", "ModelArk answered something that is not JSON (%s)" % status,
                                status=status, model=self.model)
        return d


def _retry(fn, sleep, tries=TRANSIENT_RETRIES, rate_tries=RATE_LIMIT_RETRIES):
    """fn() again after a network blip, a 5xx or a 429 rate limit (polls and downloads only; never the paid submit).
    A 429 on a poll does not mean the paid task stopped, so it backs off longer instead of ending the run."""
    n = r = 0
    while True:
        try:
            return fn()
        except ProviderError as e:
            if e.status == 429:
                if r >= rate_tries:
                    raise
                r += 1
                sleep(min(60.0, 5.0 * 2 ** (r - 1)))
                continue
            transient = e.code == "network" or (e.code == "provider" and (e.status or 0) >= 500)
            if not transient or n >= tries:
                raise
            n += 1
            sleep(min(30.0, 2.0 * n))


# ------------------------------------------------------------------ option checks (all before the paid call)
def resolve_model(model):
    m = str(model or "").strip()
    for cand in (m, "own:ark/" + m, "own:ark/" + m.split("/", 1)[-1] if m.startswith("ark/") else None):
        if cand and cand in MODELS:
            return cand
    raise ProviderError("not_found", "unknown ModelArk model %r (one of: %s)" % (m, ", ".join(sorted(MODELS))),
                        model=m or None)


def _bad(msg, model=None):
    return ProviderError("bad_input", msg, model=model)


def _int(opts, name, lo, hi, default=None, model=None):
    v = opts.get(name)
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        raise _bad("%s must be a whole number from %s to %s" % (name, lo, hi), model)
    try:
        f = float(v)
        i = int(f)
    except (TypeError, ValueError, OverflowError):
        raise _bad("%s must be a whole number from %s to %s" % (name, lo, hi), model)
    if f != i or not lo <= i <= hi:
        raise _bad("%s must be a whole number from %s to %s" % (name, lo, hi), model)
    return i


def _num(opts, name, default, lo, hi=None, model=None):
    v = opts.get(name)
    if v is None or v == "":
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = float("nan")
    if isinstance(v, bool) or math.isnan(f) or math.isinf(f) or f < lo or (hi is not None and f > hi):
        raise _bad("%s must be a number %s" % (name, ("from %s to %s" % (lo, hi)) if hi is not None else ">= %s" % lo),
                   model)
    return f


def _bool(opts, name, default):
    v = opts.get(name)
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise _bad("%s must be true or false" % name)


def image_ref(v, model=None):
    """An image option -> what ModelArk takes: an https URL or a data: URL (local files are read and inlined)."""
    s = str(v or "").strip()
    if not s:
        raise _bad("an image option is empty", model)
    if s.lower().startswith("https://"):
        return s
    if s.lower().startswith("http://"):
        raise _bad("image links must be https:// (ModelArk fetches them itself)", model)
    if s.startswith("data:image/"):
        if ";base64," not in s[:64]:
            raise _bad("a data: image must be base64", model)
        if len(s) * 3 // 4 > MAX_IMAGE_BYTES:
            raise _bad("the image is bigger than 10 MB", model)
        return s
    path = os.path.expanduser(s)
    if not os.path.isfile(path):
        raise _bad("image file not found (give an https link, a data: URL or an existing file)", model)
    try:
        size = os.path.getsize(path)
        if size > MAX_IMAGE_BYTES:
            raise _bad("the image file is bigger than 10 MB", model)
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        raise _bad("could not read the image file: %s" % (e.strerror or type(e).__name__), model)
    mime = contract._sniff(data)
    if not mime or not mime.startswith("image/") or mime == "image/svg+xml":
        raise _bad("the image file is not a PNG, JPEG, WEBP or GIF", model)
    return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))


def _image_list(v, model=None):
    if v is None or v == "" or v == []:
        return []
    items = list(v) if isinstance(v, (list, tuple)) else [v]
    return [image_ref(x, model) for x in items]


def _wxh(s):
    m = re.match(r"^\s*(\d{2,5})\s*[xX*]\s*(\d{2,5})\s*$", str(s))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _check_prompt(prompt, model, need, commands=True):
    p = (prompt or "").strip()
    if need and not p:
        raise _bad("a prompt is needed", model)
    if len(p) > MAX_PROMPT:
        raise _bad("the prompt is longer than %d characters" % MAX_PROMPT, model)
    if commands and _CMD.search(p):          # only Seedance reads --commands from the text
        raise _bad("put options in flags (duration, resolution, ratio, seed ...), not as --commands in the prompt",
                   model)
    return p


def build_image_request(model, prompt, opts):
    """(model id, payload) for a Seedream / SeedEdit image call. Raises ProviderError before any call."""
    mid = resolve_model(model)
    m = MODELS[mid]
    if m["kind"] != "image":
        raise _bad("%s makes video, not images" % mid, mid)
    opts = dict(opts or {})
    fam = m["family"]
    p = _check_prompt(prompt, mid, need=True, commands=False)
    refs = _image_list(opts.get("image") or opts.get("images") or opts.get("image_url"), mid)
    if m.get("needs_image") and not refs:
        raise _bad("%s edits an image: pass image" % mid, mid)
    if len(refs) > m["max_refs"]:
        raise _bad("%s takes at most %d input image%s" % (mid, m["max_refs"], "" if m["max_refs"] == 1 else "s")
                   if m["max_refs"] else "%s takes no input image (use seedream-4 or seededit)" % mid, mid)
    n = _int(opts, "n", 1, m["max_n"], 1, mid)
    if n + len(refs) > 15 and fam in ("seedream4", "seedream45"):
        raise _bad("input images plus n must be at most 15", mid)
    size = opts.get("size")
    ratio = opts.get("ratio") or opts.get("aspect_ratio")
    if size and ratio:
        raise _bad("give size or ratio, not both", mid)
    if ratio:
        table = _SIZES_4 if fam in ("seedream4", "seedream45") else _SIZES_3 if fam == "seedream3" else {}
        if str(ratio) not in table:
            raise _bad("ratio must be one of %s for %s" % (", ".join(sorted(table)) or "(none: size adaptive)", mid),
                       mid)
        size = table[str(ratio)]
    size = str(size or m["default_size"]).strip()
    if fam == "seededit":
        if size != "adaptive":
            raise _bad("SeedEdit takes size adaptive only", mid)
    elif fam in ("seedream4", "seedream45") and size.upper() in m["sizes"]:
        size = size.upper()
    else:
        wh = _wxh(size)
        if not wh:
            raise _bad("size must be %sWIDTHxHEIGHT" % ((", ".join(m["sizes"]) + " or ")
                                                         if fam in ("seedream4", "seedream45") else ""), mid)
        w, h = wh
        if fam in ("seedream4", "seedream45"):
            lo_px = m["min_pixels"]
            if not (lo_px <= w * h <= 4096 * 4096) or not (1 / 16.0 <= w / float(h) <= 16):
                raise _bad("size must have %s to 4096x4096 pixels in all and an aspect from 1:16 to 16:1 for %s"
                           % ("2560x1440" if fam == "seedream45" else "1280x720", mid), mid)
        elif not (512 <= w <= 2048 and 512 <= h <= 2048):
            raise _bad("size sides must be 512..2048 for %s" % mid, mid)
        size = "%dx%d" % (w, h)
    body = {"model": m["name"], "prompt": p, "size": size, "response_format": "url",
            "watermark": _bool(opts, "watermark", False)}
    rf = opts.get("response_format")
    if rf:
        if rf not in ("url", "b64_json"):
            raise _bad("response_format must be url or b64_json", mid)
        body["response_format"] = rf
    seed = _int(opts, "seed", -1, 2147483647, None, mid)
    if seed is not None:
        body["seed"] = seed
    if opts.get("guidance_scale") not in (None, ""):
        if not m.get("guidance"):
            raise _bad("%s takes no guidance_scale" % mid, mid)
        body["guidance_scale"] = _num(opts, "guidance_scale", 5.5, 1, 10, mid)
    if refs:
        body["image"] = refs[0] if len(refs) == 1 else refs
    if fam in ("seedream4", "seedream45"):
        if n > 1:
            body["sequential_image_generation"] = "auto"
            body["sequential_image_generation_options"] = {"max_images": n}
        else:
            body["sequential_image_generation"] = "disabled"
    return mid, body


def build_video_request(model, prompt, opts):
    """(model id, payload, params) for a Seedance task. Raises ProviderError before any call."""
    mid = resolve_model(model)
    m = MODELS[mid]
    if m["kind"] != "video":
        raise _bad("%s makes images, not video" % mid, mid)
    opts = dict(opts or {})
    first = opts.get("image") or opts.get("image_url") or opts.get("first_frame")
    last = opts.get("last_image") or opts.get("last_frame")
    for name, v in (("image", first), ("last_image", last)):
        if isinstance(v, (list, tuple)):
            if len(v) != 1:
                raise _bad("video takes one %s only (%s); for several images use reference_images"
                           % ("first-frame image" if name == "image" else "last-frame image", name), mid)
            v = v[0]
        if name == "image":
            first = v
        else:
            last = v
    refs = _image_list(opts.get("reference_images"), mid)
    p = _check_prompt(prompt, mid, need=not (first or refs))
    if (first or refs) and not m["image2video"]:
        raise _bad("%s is text-to-video only: drop the image, or pick a Seedance Pro or Lite I2V model" % mid, mid)
    if m.get("needs_image") and not (first or refs):
        raise _bad("%s needs an image (first frame or reference images)" % mid, mid)
    if last and not first:
        raise _bad("last_image needs a first image too", mid)
    if last and not m["last_frame"]:
        raise _bad("%s takes no last frame" % mid, mid)
    if refs and not m["max_refs"]:
        raise _bad("%s takes no reference images" % mid, mid)
    if refs and (first or last):
        raise _bad("give reference_images or first/last frame images, not both", mid)
    if len(refs) > m["max_refs"]:
        raise _bad("%s takes 1 to %d reference images" % (mid, m["max_refs"]), mid)
    lo, hi = m["durations"]
    dur = _int(opts, "duration", lo, hi, m["default_duration"], mid)
    res = str(opts.get("resolution") or m["default_resolution"]).lower()
    res_ok = _REF_RESOLUTIONS if refs else m["resolutions"]
    if res not in res_ok:
        raise _bad("resolution must be one of %s%s" % (", ".join(res_ok), " with reference images" if refs else ""),
                   mid)
    ratio = str(opts.get("ratio") or opts.get("aspect_ratio") or ("adaptive" if first else "16:9"))
    allowed = list(m["ratios"]) + (["adaptive"] if first else [])
    if ratio not in allowed:
        raise _bad("ratio must be one of %s" % ", ".join(allowed), mid)
    params = {"resolution": res, "ratio": ratio, "duration": dur}
    seed = _int(opts, "seed", -1, 2147483647, None, mid)
    if seed is not None:
        params["seed"] = seed
    if opts.get("camera_fixed") not in (None, ""):
        params["camerafixed"] = "true" if _bool(opts, "camera_fixed", False) else "false"
    params["watermark"] = "true" if _bool(opts, "watermark", False) else "false"
    text = " ".join([p] + ["--%s %s" % (k, v) for k, v in params.items()]).strip()
    content = [{"type": "text", "text": text}]
    if first:
        content.append({"type": "image_url", "image_url": {"url": image_ref(first, mid)}, "role": "first_frame"})
        if last:
            content.append({"type": "image_url", "image_url": {"url": image_ref(last, mid)}, "role": "last_frame"})
    for r in refs:
        content.append({"type": "image_url", "image_url": {"url": r}, "role": "reference_image"})
    return mid, {"model": m["name"], "content": content}, params


def check_out_dir(out_dir):
    """Fail before the paid call if the files could not be saved."""
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        raise _bad("out_dir cannot be created: %s" % (e.strerror or type(e).__name__))
    if not os.path.isdir(out_dir) or not os.access(out_dir, os.W_OK):
        raise _bad("out_dir is not a writable folder")


# ------------------------------------------------------------------ downloads (no key)
def _save(http, url, out_dir, stem, kind, timeout, model, job=None):
    try:
        contract._check_url(url)
    except ValueError:
        raise ProviderError("provider", "ModelArk returned a result link that is not https", job=job, model=model)
    ext = ".mp4" if kind == "video" else contract._ext_of(None, url, kind)
    path = contract._free_name(out_dir, stem, ext)
    if http is urllib_http:                    # real network: stream with the contract's capped, https-only fetch
        try:
            n, ctype = contract.download(url, path, timeout=timeout)
        except ValueError as e:
            raise ProviderError("provider", "could not save the ModelArk result: %s" % e, job=job, model=model)
        except OSError as e:
            raise ProviderError("network", "could not download the ModelArk result (%s)" % type(e).__name__,
                                job=job, model=model)
        mime = ctype if ctype.startswith(kind + "/") else None
    else:
        try:
            status, raw = http("GET", url, {"User-Agent": "logicpacks-lpc"}, None, timeout)   # no Authorization
        except Exception as e:
            raise ProviderError("network", "could not download the ModelArk result (%s)" % type(e).__name__,
                                job=job, model=model)
        if status >= 500:
            raise ProviderError("provider", "downloading the ModelArk result answered %s" % status, status=status,
                                job=job, model=model)
        if status != 200 or not raw:
            raise ProviderError("provider", "downloading the ModelArk result answered %s" % status, status=status,
                                job=job, model=model)
        if len(raw) > contract.MAX_DOWNLOAD:
            raise ProviderError("provider", "the ModelArk result is too big", job=job, model=model)
        try:
            with open(path, "wb") as f:
                f.write(raw)
        except OSError as e:
            raise _bad("could not save the result to out_dir: %s" % (e.strerror or type(e).__name__), model)
        n, mime = len(raw), contract._sniff(raw)
    if mime and mime.startswith("image/") and kind == "image":
        right = contract._ext_of(mime, None, kind)
        if not path.endswith(right):
            new = contract._free_name(out_dir, stem, right)
            os.replace(path, new)
            path = new
    return path, n, mime or ("video/mp4" if kind == "video" else contract._mime_of(path, "image/png"))


def _stem(task_id, n):
    return "ark-%s-%d" % (contract._safe_part(task_id, 24) or time.strftime("%Y%m%d-%H%M%S"), n)


# ------------------------------------------------------------------ generate
def image_request_timeout(payload, timeout):
    """Socket timeout for the synchronous image call: it returns only when every image is made, so it grows with n
    and size (a 4K n=15 Seedream 4 call can take minutes). Capped by the overall timeout, never below 60 s."""
    n = 1
    opt = payload.get("sequential_image_generation_options")
    if isinstance(opt, dict) and isinstance(opt.get("max_images"), int):
        n = opt["max_images"]
    t = 90.0 + 45.0 * n
    size = str(payload.get("size") or "")
    wh = _wxh(size)
    if size == "4K" or (wh and wh[0] * wh[1] > 2560 * 2560):
        t *= 1.5
    return max(60.0, min(t, timeout))


def _setup(opts, timeout):
    req_timeout = _num(opts, "request_timeout", 0, 1) if opts.get("request_timeout") not in (None, "") else None
    poll_every = _num(opts, "poll_every", 5, 0)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise _bad("timeout must be a number of seconds")
    if not timeout > 0 or math.isinf(timeout):
        raise _bad("timeout must be a positive number of seconds")
    out_dir = str(opts["out_dir"]) if opts.get("out_dir") else None
    if out_dir:
        check_out_dir(out_dir)
    return req_timeout, poll_every, timeout, out_dir


def generate(model, prompt, opts=None, key=None, http=None, sleep=time.sleep, timeout=900, now=time.monotonic):
    """Run one ModelArk image call or Seedance video task and return {'files', 'job'}. Only ProviderError is raised;
    every error after a video submit carries the task (id + detail) so a paid task is never lost."""
    opts = dict(opts or {})
    mid = resolve_model(model)
    kind = MODELS[mid]["kind"]
    if kind == "image":
        mid, payload = build_image_request(mid, prompt, opts)
        params = None
    else:
        mid, payload, params = build_video_request(mid, prompt, opts)
    req_timeout, poll_every, timeout, out_dir = _setup(opts, timeout)
    k = get_key(key)
    base = base_url()
    if not contract._is_loopback(urllib.parse.urlsplit(base).hostname):
        poll_every = max(poll_every, MIN_POLL_REMOTE)     # a tight poll loop only invites 429s
    if req_timeout is None:
        req_timeout = image_request_timeout(payload, timeout) if kind == "image" else 60.0
    http = http or urllib_http
    ctx = _Ctx(k, http, req_timeout, mid)
    start = now()
    if kind == "image":
        return _run_image(ctx, base, mid, payload, out_dir, sleep, start, now)
    return _run_video(ctx, base, mid, payload, params, out_dir, sleep, timeout, poll_every, start, now)


def _run_image(ctx, base, mid, payload, out_dir, sleep, start, now):
    d = ctx.call("POST", base + "/images/generations", payload)
    items = d.get("data") if isinstance(d.get("data"), list) else None
    if items is None:
        raise ProviderError("provider", "ModelArk answered without a data list", model=mid)
    job = {"provider": "ark", "model": mid, "id": None, "status": "succeeded", "size": payload["size"],
           "created": d.get("created")}
    if isinstance(d.get("usage"), dict):
        job["usage"] = {k: v for k, v in d["usage"].items() if isinstance(v, (int, float))}
    files, errors = [], []
    for n, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        if it.get("error"):
            code, msg = _err_of(it)
            errors.append(classify(200, code, msg))
            continue
        f = {"kind": "image"}
        if isinstance(it.get("url"), str) and it["url"]:
            f["url"] = it["url"]
            if out_dir:
                f["path"], f["bytes"], f["mime"] = _retry(
                    lambda: _save(ctx.http, it["url"], out_dir, _stem(d.get("created") or "img", n), "image",
                                  min(ctx.req_timeout, 300.0), mid), sleep)
        elif isinstance(it.get("b64_json"), str) and it["b64_json"]:
            try:
                raw = base64.b64decode(it["b64_json"], validate=True)
            except (ValueError, TypeError):
                raise ProviderError("provider", "ModelArk sent an image that is not valid base64", model=mid)
            f["mime"] = contract._sniff(raw) or "image/png"
            if out_dir:
                path = contract._free_name(out_dir, _stem(d.get("created") or "img", n), contract._ext_of(f["mime"]))
                try:
                    with open(path, "wb") as fh:
                        fh.write(raw)
                except OSError as e:
                    raise _bad("could not save the image to out_dir: %s" % (e.strerror or type(e).__name__), mid)
                f["path"], f["bytes"] = path, len(raw)
            else:
                f["bytes"] = raw
        else:
            continue
        if isinstance(it.get("size"), str):
            f["size"] = it["size"]
        files.append(f)
    if not files:
        if errors:
            code, words = errors[0]
            raise ProviderError(code, words + " (no image came back)", model=mid)
        raise ProviderError("provider", "ModelArk finished but gave no image", model=mid)
    if errors:
        job["partial_errors"] = [c for c, _ in errors]
    job["elapsed"] = round(now() - start, 3)
    return {"files": files, "job": job}


def _run_video(ctx, base, mid, payload, params, out_dir, sleep, timeout, poll_every, start, now):
    d = ctx.call("POST", base + "/contents/generations/tasks", payload)
    tid = d.get("id")
    if not isinstance(tid, str) or not tid.strip() or len(tid) > 200:
        raise ProviderError("provider", "ModelArk did not return a task id", model=mid)
    job = {"provider": "ark", "model": mid, "id": tid, "status": "queued", "polls": 0}
    job.update(params)
    status_url = "%s/contents/generations/tasks/%s" % (base, urllib.parse.quote(tid, safe=""))
    job["status_url"] = status_url
    t = {}
    try:
        while True:
            st = job["status"]
            if st in _OK_DONE:
                break
            if st in _BAD_DONE:
                code, msg = _err_of(t)
                kind, words = classify(200, code, msg) if (code or msg) else ("provider", "")
                if kind == "bad_input":
                    kind = "provider"
                job["elapsed"] = round(now() - start, 3)
                raise ProviderError(kind, "ModelArk task %s %s%s" % (tid, st, (": " + ctx.scrub(
                    "%s %s" % (code, msg)).strip()) if (code or msg) else ""), job=job, model=mid)
            if st not in _RUNNING:
                raise ProviderError("provider", "ModelArk returned an unknown task status %r" % st[:40], job=job,
                                    model=mid)
            if now() - start >= timeout:
                job["elapsed"] = round(now() - start, 3)
                raise ProviderError("timeout", "ModelArk task %s still %s after %ss (it may still finish: job %s)"
                                    % (tid, st, int(timeout), tid), job=job, model=mid)
            sleep(poll_every)
            t = _retry(lambda: ctx.call("GET", status_url), sleep)
            job["polls"] += 1
            job["status"] = str(t.get("status") or "").lower()
        content = t.get("content") if isinstance(t.get("content"), dict) else {}
        url = content.get("video_url")
        if not isinstance(url, str) or not url:
            raise ProviderError("provider", "ModelArk said the task succeeded but gave no video", job=job, model=mid)
        job["urls"] = [url]
        if isinstance(t.get("usage"), dict):
            job["usage"] = {k: v for k, v in t["usage"].items() if isinstance(v, (int, float))}
        f = {"kind": "video", "mime": "video/mp4", "url": url}
        if out_dir:
            f["path"], f["bytes"], f["mime"] = _retry(
                lambda: _save(ctx.http, url, out_dir, _stem(tid, 0), "video", ctx.req_timeout * 5, mid, job=job), sleep)
    except ProviderError as e:
        job.setdefault("elapsed", round(now() - start, 3))
        if not e.job:
            e.job, e.job_detail = tid, dict(job)
        elif not e.job_detail:
            e.job_detail = dict(job)
        raise
    job["elapsed"] = round(now() - start, 3)
    return {"files": [f], "job": job}


def generate_result(model, prompt, opts=None, key=None, out_dir=None, timeout=900, http=None, sleep=time.sleep,
                    now=time.monotonic):
    """generate() in the shared contract shape (lp/mediaprov/contract.py): files on disk, MediaError on failure."""
    opts = dict(opts or {})
    if out_dir:
        opts["out_dir"] = out_dir
    out_dir = opts.get("out_dir") or os.getcwd()
    opts["out_dir"] = out_dir
    secrets = contract.secrets_of(key if key is not None else os.environ.get("ARK_API_KEY"))
    started = time.monotonic()
    try:
        mid = resolve_model(model)
        raw = generate(mid, prompt, opts, key=key, http=http, sleep=sleep, timeout=timeout, now=now)
    except ProviderError:
        raise
    except Exception as e:                     # a bug: shared shape, no raw text
        raise contract.error_from(e, "ark", model=model, secrets=secrets, label=LABEL, keys=KEY_NAMES)
    return contract.result_from(raw, "ark", mid, MODELS[mid]["kind"], out_dir, secrets=secrets, started=started,
                                label=LABEL, keys=KEY_NAMES)


# ------------------------------------------------------------------ python -m lp.mediaprov.ark
def main(argv=None):
    """One-shot, agent-friendly: key from ARK_API_KEY, one JSON object on stdout, exit codes from lp/lpc/out.py
    (0 ok, 1 provider/refused, 2 bad input, 6 not found, 7 quota, 9 no key, 11 timeout, 12 network, 13 auth)."""
    import argparse
    import sys

    class _JsonArgs(argparse.ArgumentParser):
        def error(self, message):
            print(json.dumps({"ok": False, "error": ProviderError("bad_input", message).to_dict()}))
            sys.stdout.flush()
            raise SystemExit(2)

    ap = _JsonArgs(prog="python -m lp.mediaprov.ark", description="BytePlus ModelArk own-key Seedream images and "
                   "Seedance video (output is always JSON; exit 0 ok, 1 provider/refused, 2 bad input, 6 not found, "
                   "7 quota, 9 no key, 11 timeout, 12 network, 13 auth)")
    ap.add_argument("prompt", nargs="?", default="")
    ap.add_argument("--model", default="own:ark/seedream-4-0-250828")
    ap.add_argument("--size")
    ap.add_argument("--ratio")
    ap.add_argument("--n", type=int)
    ap.add_argument("--seed", type=int)
    ap.add_argument("--image", action="append", help="input / first-frame image (https, data: URL or file); repeat "
                                                     "for several Seedream 4 references")
    ap.add_argument("--last-image")
    ap.add_argument("--reference-image", action="append")
    ap.add_argument("--duration", type=int)
    ap.add_argument("--resolution")
    ap.add_argument("--camera-fixed", action="store_true", default=None)
    ap.add_argument("--watermark", action="store_true", default=None)
    ap.add_argument("--out-dir", help="folder for the files (default: the current directory)")
    ap.add_argument("--guidance-scale", type=float, help="Seedream 3.0 / SeedEdit 3.0 only, 1..10")
    ap.add_argument("--response-format", choices=("url", "b64_json"), help="image answer format (default url)")
    ap.add_argument("--timeout", type=float, default=900, help="overall seconds for the run (default 900)")
    ap.add_argument("--request-timeout", type=float, help="seconds per HTTP call (default: 60 for video calls; for "
                                                          "images it scales with n and size, up to --timeout)")
    ap.add_argument("--poll-every", type=float, default=5, help="seconds between video polls (at least 2 against "
                                                                "the real API)")
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--json", action="store_true", help="accepted for the lpc convention; output is always JSON")
    a = ap.parse_args(argv)
    if a.list_models:
        print(json.dumps({"ok": True, "provider": PROVIDER["id"], "label": LABEL, "keys": list(KEY_NAMES),
                          "models": sorted(MODELS), "capabilities": MODELS}))
        return 0
    opts = {"poll_every": a.poll_every}
    if a.request_timeout is not None:
        opts["request_timeout"] = a.request_timeout
    for name in ("size", "ratio", "n", "seed", "last_image", "duration", "resolution", "camera_fixed", "watermark",
                 "guidance_scale", "response_format"):
        v = getattr(a, name)
        if v is not None:
            opts[name] = v
    if a.image:
        opts["image"] = a.image if len(a.image) > 1 else a.image[0]
    if a.reference_image:
        opts["reference_images"] = a.reference_image
    try:
        r = generate_result(a.model, a.prompt, opts, out_dir=a.out_dir, timeout=a.timeout)
    except contract.MediaError as e:
        print(json.dumps({"ok": False, "error": e.to_dict()}))
        return e.exit_code
    except Exception as e:                     # never a traceback for an agent; nothing here holds a key
        print(json.dumps({"ok": False, "error": {"code": "provider", "provider": "ark",
                                                 "message": "unexpected error: %s" % type(e).__name__}}))
        return 1
    print(json.dumps(r))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
