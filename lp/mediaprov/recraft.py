"""Recraft images (raster and SVG vector), straight from this computer with your own Recraft key (never through LogicPacks).

Contract (shared by the lp/mediaprov modules; same shape as runway, stability, ideogram, luma):
    PROVIDER   {"id": "recraft", "label", "kind": "image", "keys": [env/vault names], "base", "env_base"}
    VAULT      the vault name of the key (RECRAFT_API_TOKEN)
    MODELS     [{"id": "own:recraft/<model>", "provider", "api", "model", "kind": "image", "label", "note", "ratios",
                 "images", "styles"}]
    ProviderError(code, message, status=None, job=None): code is one of CODES = auth | quota | refused | bad_input |
               timeout | provider; .message never carries the key (nor a piece of it, nor terminal escapes).
               Raised with no exception chain: no traceback holds the key.
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=180)
        -> {"files": [{"url", "mime", "bytes", "ext", "name", "untrusted"?, "path"?}], "job": "<image ids, comma-joined>",
            "provider": "recraft", "model": "own:recraft/<model>", "kind": "image", "status": "done",
            "meta": {"style", "size", "n"}}
               mime is image/webp | image/png | image/jpeg, or image/svg+xml for the vector styles (vector_illustration,
               icon) only. An SVG is accepted only for those styles and always carries "untrusted": True: it is a
               document that can hold script, so show it in an <img> (or sandboxed), never inline in a page.
        model  "own:recraft/recraftv3" or the bare "recraftv3".
        opts   a dict: style (realistic_image | digital_illustration | vector_illustration | icon | any), substyle,
               size ("1024x1024") or ratio ("1:1", "16:9", ...), n (1-6), negative_prompt, out_dir (also save there).
        http   optional callable http(method, url, headers, body, timeout) -> (status, headers, body bytes); the default is
               urllib that never follows a redirect while the key is on the request, and follows a download redirect
               only to https.
        sleep  unused (Recraft answers in one call); kept for the shared signature. timeout is the seconds for that call.
    Base URL: env LP_MEDIAPROV_RECRAFT_BASE (default https://external.api.recraft.ai/v1; https only, except loopback).

Flow: POST <base>/images/generations (OpenAI-style) -> data[].url | data[].b64_json. Image URLs must be https (http only
when the API itself is on this computer); the key is sent with them only on the API's own scheme and host.
"""
import base64
import collections.abc
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from ..util import scrub_keys, term_safe

VAULT = "RECRAFT_API_TOKEN"
BASE_ENV = "LP_MEDIAPROV_RECRAFT_BASE"
DEFAULT_BASE = "https://external.api.recraft.ai/v1"
PROVIDER = {"id": "recraft", "label": "Recraft", "kind": "image", "keys": [VAULT], "base": DEFAULT_BASE, "env_base": BASE_ENV}
_PID = PROVIDER["id"]
CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")
MAX_PROMPT = 1000
MAX_DOWNLOAD = 64 * 1024 * 1024
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STYLES = ("realistic_image", "digital_illustration", "vector_illustration", "icon", "logo_raster", "any")
VECTOR_STYLES = ("vector_illustration", "icon")
SIZES = {"1:1": "1024x1024", "16:9": "1820x1024", "9:16": "1024x1820", "4:3": "1365x1024", "3:4": "1024x1365",
         "3:2": "1536x1024", "2:3": "1024x1536", "2:1": "2048x1024", "1:2": "1024x2048", "5:4": "1280x1024", "4:5": "1024x1280"}
SIZE_RE = re.compile(r"^\d{3,4}x\d{3,4}$")


def _m(model, label, note, styles):
    return {"id": "own:%s/%s" % (_PID, model), "provider": _PID, "api": _PID, "model": model, "kind": "image",
            "label": label, "note": note, "ratios": sorted(SIZES), "images": 0, "styles": list(styles)}


MODELS = [
    _m("recraftv3", "Recraft V3", "photo, illustration or SVG vector",
       ["realistic_image", "digital_illustration", "vector_illustration", "logo_raster", "any"]),
    _m("recraftv2", "Recraft V2", "cheaper, has icons (SVG)",
       ["realistic_image", "digital_illustration", "vector_illustration", "icon", "any"]),
]
_BY_NAME = {m["model"]: m for m in MODELS}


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
            out, n = [], 0
            while True:
                b = r.read(1 << 20)
                if not b:
                    return r.status, dict(r.headers), b"".join(out)
                n += len(b)
                if n > MAX_DOWNLOAD:
                    raise ProviderError("provider", "the answer is bigger than %d MB" % (MAX_DOWNLOAD >> 20))
                out.append(b)
    except urllib.error.HTTPError as e:
        try:
            return e.code, dict(e.headers or {}), e.read(65536) or b""
        finally:
            e.close()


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


_REFUSED = re.compile(r"moderat|inappropriate|nsfw|safety|content polic|prohibited|not allowed content", re.I)
_QUOTA = re.compile(r"credit|balance|insufficient|quota|rate limit|too many", re.I)


def _error(status, raw, key):
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        d = {}
    msg, tag = "", ""
    if isinstance(d, dict):
        err = d.get("error")
        if isinstance(err, dict):
            msg, tag = err.get("message") or "", str(err.get("code") or err.get("type") or "")
        else:
            msg, tag = d.get("message") or d.get("detail") or err or "", str(d.get("code") or "")
    text = "%s %s" % (tag, msg)
    if 300 <= status < 400:
        code, msg = "provider", "a redirect, which is not followed with your key"
    elif status in (401, 403):
        code = "auth"
    elif status in (402, 429) or _QUOTA.search(text):
        code = "quota"
    elif _REFUSED.search(text):
        code = "refused"
    elif status in (408, 504):
        code = "timeout"
    elif status in (400, 404, 413, 422):
        code = "bad_input"
    else:
        code = "provider"
    return ProviderError(code, "Recraft answered %s%s" % (status, (": " + _safe(msg, key)) if msg else ""), status=status)


def _sniff(data, vector):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    head = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith(b"<svg") or (head.startswith((b"<?xml", b"<!doctype svg", b"<!--")) and b"<svg" in data[:4096].lower()):
        if not vector:
            raise ProviderError("provider", "Recraft sent an SVG for a raster style; it was not kept")
        return "image/svg+xml", "svg"
    if vector:
        raise ProviderError("provider", "Recraft sent a vector that is not SVG")
    raise ProviderError("provider", "Recraft sent a file that is not an image")


def _model(model, key):
    m = str(model or "").strip()
    if m.startswith("own:%s/" % _PID):
        m = m[len("own:%s/" % _PID):]
    if not MODEL_RE.match(m):
        raise ProviderError("bad_input", "not a Recraft model id: %s" % _safe(model, key))
    return m


def _out_dir(opts, key):
    d = opts.get("out_dir")
    if not d:
        return None
    d = os.path.abspath(os.path.expanduser(str(d)))
    if os.path.exists(d) and not os.path.isdir(d):
        raise ProviderError("bad_input", "out_dir is not a folder: %s" % _safe(d, key))
    return d


def _save(out_dir, name, data, key):
    try:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(data)
    except OSError as e:
        raise ProviderError("provider", "could not save the image in %s: %s" % (_safe(out_dir, key), _safe(e.strerror or e, key))) from None
    return path


def _body(model, prompt, opts, key):
    prompt = str(prompt or "").strip()
    if not prompt:
        raise ProviderError("bad_input", "a prompt is needed")
    if len(prompt) > MAX_PROMPT:
        raise ProviderError("bad_input", "the prompt is over %d characters" % MAX_PROMPT)
    style = str(opts.get("style") or "realistic_image")
    allowed = (_BY_NAME.get(model) or {}).get("styles") or STYLES
    if style not in allowed:
        raise ProviderError("bad_input", "%s takes style %s" % (model, " | ".join(allowed)))
    size = opts.get("size")
    if size:
        size = str(size).lower()
        if not SIZE_RE.match(size):
            raise ProviderError("bad_input", "size is WIDTHxHEIGHT, e.g. 1024x1024")
    elif opts.get("ratio"):
        size = SIZES.get(str(opts["ratio"]))
        if not size:
            raise ProviderError("bad_input", "ratio is one of %s" % ", ".join(sorted(SIZES)))
    else:
        size = "1024x1024"
    try:
        n = int(opts.get("n", 1))
    except (TypeError, ValueError):
        raise ProviderError("bad_input", "n is a whole number") from None
    if not 1 <= n <= 6:
        raise ProviderError("bad_input", "n is 1 to 6")
    body = {"prompt": prompt, "model": model, "style": style, "size": size, "n": n, "response_format": "url"}
    if opts.get("substyle"):
        body["substyle"] = str(opts["substyle"])
    if opts.get("negative_prompt"):
        body["negative_prompt"] = str(opts["negative_prompt"])[:MAX_PROMPT]
    return body


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=180):
    opts = _opts(opts)
    key = _check_key(key, "Recraft")
    http = http or _urllib_http
    base = _base()
    base_loop = _is_loop(urllib.parse.urlsplit(base).hostname)
    model = _model(model, key)
    body = _body(model, prompt, opts, key)
    out_dir = _out_dir(opts, key)
    vector = body["style"] in VECTOR_STYLES

    st, raw = _call(http, "POST", base + "/images/generations", key, body, timeout=timeout)
    if st >= 300:
        raise _error(st, raw, key)
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        raise ProviderError("provider", "Recraft answered %s with something that is not JSON" % st) from None
    items = d.get("data") if isinstance(d, dict) else None
    if not isinstance(items, list) or not items:
        raise ProviderError("provider", "Recraft sent no images")

    files, ids = [], []
    for i, it in enumerate(items[:6]):
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "")
        if it.get("b64_json"):
            try:
                data = base64.b64decode(it["b64_json"], validate=False)
            except (ValueError, TypeError):
                raise ProviderError("provider", "Recraft sent an image that does not decode") from None
        elif url.startswith(("https://", "http://")):
            if not _url_ok(url, base_loop):
                raise ProviderError("provider", "Recraft gave an image link that is not public https; it was not fetched")
            # The key goes only to the API's own scheme and host; image URLs (a CDN) are fetched without it.
            st, data = _call(http, "GET", url, key, timeout=timeout, auth=_same_origin(url, base))
            if st >= 300 or not data:
                raise ProviderError("provider", "the Recraft image download answered %s" % st, status=st)
        else:
            raise ProviderError("provider", "Recraft sent an image without a URL")
        mime, ext = _sniff(data, vector)
        iid = _ident(it.get("image_id") or "", key)
        iid = "" if iid.startswith("(") else re.sub(r"[^A-Za-z0-9_-]", "", iid)
        iid = iid or "image-%d" % (i + 1)
        ids.append(iid)
        item = {"url": url or None, "mime": mime, "bytes": data, "ext": ext, "name": "%s.%s" % (iid, ext)}
        if ext == "svg":
            item["untrusted"] = True
        files.append(item)
    if not files:
        raise ProviderError("provider", "Recraft sent no images")
    if out_dir:
        for item in files:
            item["path"] = _save(out_dir, item["name"], item["bytes"], key)
    return {"files": files, "job": ",".join(ids), "provider": _PID, "model": "own:%s/%s" % (_PID, model), "kind": "image",
            "status": "done", "meta": {"style": body["style"], "size": body["size"], "n": len(files)}}
