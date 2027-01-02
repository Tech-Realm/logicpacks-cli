"""Together AI images (the FLUX family) on the person's own Together key, called straight from their computer.

Contract (shared by every lp/mediaprov module, see lp/mediaprov/contract.py):
- PROVIDER: {"id", "label", "keys", "base"}: keys = env names that may hold the key, base = API root.
  LP_MEDIAPROV_TOGETHER_BASE overrides the base (tests, proxies): https, or http only to this computer.
- MODELS: entries in the own_models.json shape: id "own:together/<model>", provider, api, model, kind, label, note,
  ratios, images (how many reference images the model takes), plus together (the Together model name), steps
  ([low, high, default] or None when the model takes no steps) and max_side.
- generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=300)
  -> {"files": [{"bytes": ..., "mime": ...} or {"url": ..., "mime": ...}], "job": {...}}
- http(method, url, headers, body) -> (status, headers, bytes) can be injected; the default uses urllib.
- Errors raise ProviderError with .code in auth | quota | refused | bad_input | timeout | network | provider
  (all of them shared contract codes, so contract.error_from keeps them as they are).
- The key never shows up in any output: results, job, error text and repr are scrubbed. Keys with spaces, line breaks
  or non-ASCII characters are refused (code auth) before any call, and the keyed call never follows a redirect, so
  the Authorization header cannot be carried to another host.
- Every option (model, prompt, steps, size / width / height / ratio, n, seed, image_url, response_format, retries,
  timeout, base URL) is checked BEFORE the paid call; a bad one raises bad_input and nothing is sent.

Together specifics:
- POST {base}/v1/images/generations, header Authorization: Bearer <key>, JSON body
  {model, prompt, width, height, n, [steps], [seed], [negative_prompt], [image_url], response_format}.
- response_format "base64" (default: the image comes back inside the answer as data[].b64_json, nothing expires) or
  "url" (data[].url, a short-lived link). URL answers are returned as {"url"}; the contract (result_from) downloads
  them WITHOUT the key. With opts["download"] the adapter fetches them itself, also without the key (fetch()).
- Safety: a 4xx whose text says NSFW / safety, or a 200 where every image is flagged (has_nsfw_concept, nsfw,
  finish_reason content_filter) raises refused. Flagged images among good ones are dropped and counted in job.

WIRING (for the lead / M4; this branch does not touch the shared files):
- lp/mediaprov/registry.py: add "together" to ADAPTERS; _SAVE["together"] = None (the contract saves b64 bytes and
  downloads URL answers without the key); _ALIASES["together"] = {"negative_prompt": "negative", "aspect_ratio": "ratio",
  "image": "image_url"}. Then `python -m lp.mediaprov.registry --write` (models.json gains 8 models) and bump the
  model count in tests/test_mediaprov_contract.py (32 -> 40). "flux-dev" / "flux-schnell" then also exist under bfl,
  so the bare names stop being unique: registry.find needs "together/flux-dev" or the full own:together/ id.
- key name TOGETHER_API_KEY (vault: `lpc keys add together`); fake: tests/fakes/fake_media_together.py.
- stand-alone: python -m lp.mediaprov.together gen --model flux-schnell --prompt "..." [--out DIR] [--json]
  (key from TOGETHER_API_KEY; prints the shared result; exit codes from contract.EXIT_FOR).
"""

import base64
import binascii
import http.client as _httpclient
import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import contract

PROVIDER = {
    "id": "together",
    "label": "Together AI",
    "keys": ["TOGETHER_API_KEY"],
    "base": "https://api.together.xyz",
}

# ratio -> (width, height): every side a multiple of 16 and at most 1440, so each fits every model here
_SIZES = {"1:1": (1024, 1024), "16:9": (1344, 768), "9:16": (768, 1344), "4:3": (1152, 864), "3:4": (864, 1152),
          "3:2": (1216, 832), "2:3": (832, 1216), "4:5": (896, 1120), "5:4": (1120, 896), "21:9": (1344, 576),
          "9:21": (576, 1344)}
_RATIOS = list(_SIZES)
MIN_SIDE = 256
SIDE_STEP = 16
MAX_N = 4
MAX_SEED = 2 ** 32 - 1
MAX_PROMPT = 4000
FORMATS = {"base64": "base64", "b64": "base64", "b64_json": "base64", "url": "url"}
MAX_DOWNLOAD = 64 * 1024 * 1024


def _m(model, together, label, note, steps, max_side=1792, images=0):
    return {"id": "own:together/" + model, "provider": "together", "api": "together", "model": model, "kind": "image",
            "label": label, "note": note, "ratios": list(_RATIOS), "images": images, "together": together,
            "steps": steps, "max_side": max_side}


MODELS = [
    _m("flux-schnell", "black-forest-labs/FLUX.1-schnell", "FLUX.1 schnell (Together)", "fastest, cheapest drafts",
       [1, 12, 4]),
    _m("flux-dev", "black-forest-labs/FLUX.1-dev", "FLUX.1 dev (Together)", "good quality, open weights", [1, 50, 28]),
    _m("flux-krea-dev", "black-forest-labs/FLUX.1-krea-dev", "FLUX.1 Krea dev (Together)", "natural photo look",
       [1, 50, 28]),
    _m("flux-pro", "black-forest-labs/FLUX.1-pro", "FLUX.1 pro (Together)", "pro quality", [1, 50, 28], 1440),
    _m("flux-1.1-pro", "black-forest-labs/FLUX.1.1-pro", "FLUX 1.1 pro (Together)", "best FLUX quality, fast", None,
       1440),
    _m("flux-kontext-dev", "black-forest-labs/FLUX.1-kontext-dev", "FLUX.1 Kontext dev (Together)",
       "edit an image with words", [1, 50, 28], 1792, 1),
    _m("flux-kontext-pro", "black-forest-labs/FLUX.1-kontext-pro", "FLUX.1 Kontext pro (Together)",
       "edit an image with words, pro", None, 1440, 1),
    _m("flux-kontext-max", "black-forest-labs/FLUX.1-kontext-max", "FLUX.1 Kontext max (Together)",
       "edit an image with words, best", None, 1440, 1),
]

CODES = ("auth", "quota", "refused", "bad_input", "timeout", "network", "provider")
_REFUSAL = contract._REFUSAL


class ProviderError(Exception):
    """A failed call. .code is one of CODES; .status is the HTTP status when there was one."""

    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.job = job  # Together answers synchronously: the answer id when one came back, else None
        self.provider = PROVIDER["id"]

    def __repr__(self):
        return "ProviderError(%r, %r)" % (self.code, str(self))


# ------------------------------------------------------------------ helpers
def _is_loopback(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _web_ok(url):
    """https anywhere, plain http only to this computer."""
    try:
        p = urllib.parse.urlsplit(str(url or ""))
    except ValueError:
        return False
    if not p.hostname:
        return False
    return p.scheme == "https" or (p.scheme == "http" and _is_loopback(p.hostname))


def base():
    b = (os.environ.get("LP_MEDIAPROV_TOGETHER_BASE") or PROVIDER["base"]).strip().rstrip("/")
    if not _web_ok(b):
        raise ProviderError("bad_input", "LP_MEDIAPROV_TOGETHER_BASE must be an https address (plain http only to this "
                            "computer); got %r" % b[:100])
    return b


def find_model(model):
    """'flux-dev', 'own:together/flux-dev', 'together/flux-dev' or 'black-forest-labs/FLUX.1-dev' -> MODELS entry."""
    m = str(model or "").strip()
    for p in ("own:", "together/"):
        if m.startswith(p):
            m = m[len(p):]
    for e in MODELS:
        if m == e["model"] or m.lower() == e["together"].lower():
            return e
    return None


MIN_KEY_LEN = 8


def _check_key(key):
    """-> the stripped key. A key that cannot travel in an HTTP header is refused before any call, without the key
    in the message (http.client would otherwise echo it in its ValueError)."""
    if isinstance(key, bytes):
        try:
            key = key.decode("ascii")
        except UnicodeDecodeError:
            raise ProviderError("auth", "the Together AI key has characters that are not plain ASCII; copy it again")
    if not isinstance(key, str) or not key.strip():
        raise ProviderError("auth", "no Together AI key: set TOGETHER_API_KEY (or add it with lpc keys add together)")
    key = key.strip()
    if any(not (0x21 <= ord(c) <= 0x7e) for c in key):
        raise ProviderError("auth", "the Together AI key has spaces, line breaks or characters that are not plain "
                            "ASCII (often from a wrapped or styled paste); copy it again")
    if len(key) < MIN_KEY_LEN:
        raise ProviderError("auth", "the Together AI key is too short to be real; copy it again")
    return key


def _scrub(text, key):
    return contract.scrub(text, contract.secrets_of(key))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status; the key is never resent elsewhere


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Downloads (no key) may follow redirects, but only to https (or http on this computer)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _web_ok(newurl):
            raise urllib.error.URLError("refused a redirect to a non-https address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_http(timeout, follow_redirects=False):
    """follow_redirects=False for the keyed API call (a redirect would carry Authorization to another host)."""
    opener = urllib.request.build_opener(_SafeRedirect if follow_redirects else _NoRedirect)

    def http(method, url, headers, body):
        req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
        try:
            with opener.open(req, timeout=timeout) as r:
                data = r.read(MAX_DOWNLOAD + 1)
                return r.status, dict(r.headers.items()), data
        except urllib.error.HTTPError as e:
            try:
                data = e.read(65536)
            except Exception:
                data = b""
            finally:
                e.close()
            return e.code, dict((e.headers or {}).items()), data
    return http


def _call(http, method, url, headers, body, key):
    try:
        return http(method, url, headers, body)
    except ProviderError:
        raise
    except (socket.timeout, TimeoutError):
        raise ProviderError("timeout", "Together AI did not answer in time")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise ProviderError("timeout", "Together AI did not answer in time")
        raise ProviderError("network", "cannot reach Together AI: %s" % _scrub(reason, key)[:200])
    except _httpclient.HTTPException as e:
        raise ProviderError("provider", "Together AI broke off the answer (%s)" % type(e).__name__)
    except OSError as e:
        raise ProviderError("network", "cannot reach Together AI: %s" % _scrub(getattr(e, "strerror", None) or e,
                                                                              key)[:200])
    except ValueError as e:  # includes UnicodeError: http.client puts header values in these messages, never shown
        raise ProviderError("provider", "the request to Together AI could not be sent (%s); check the key and "
                            "LP_MEDIAPROV_TOGETHER_BASE" % type(e).__name__)


def _err_text(data):
    raw = (data or b"")[:65536].decode("utf-8", "replace")
    try:
        j = json.loads(raw)
    except Exception:
        return " ".join(raw.split())[:300]
    if isinstance(j, dict):
        e = j.get("error")
        if isinstance(e, dict):
            for k in ("message", "code", "type"):
                if isinstance(e.get(k), str) and e[k]:
                    return e[k][:300]
        for k in ("error", "message", "detail"):
            v = j.get(k)
            if isinstance(v, str) and v:
                return v[:300]
            if isinstance(v, (list, dict)) and v:
                return json.dumps(v)[:300]
    return json.dumps(j)[:300]


def _map_status(status, data, key):
    msg = _scrub(_err_text(data), key)
    tail = (": " + msg) if msg else ""
    if status in (401, 403):
        return ProviderError("auth", "Together AI did not accept the key (HTTP %d)%s. Check TOGETHER_API_KEY."
                             % (status, tail), status)
    if status == 402:
        return ProviderError("quota", "the Together AI account is out of credit (HTTP 402)%s. Add credit at "
                             "api.together.ai." % tail, status)
    if status == 429:
        return ProviderError("quota", "Together AI rate limit (HTTP 429)%s. Wait a little and try again." % tail,
                             status)
    if status in (400, 404, 413, 415, 422):
        if _REFUSAL.search(msg):
            return ProviderError("refused", "Together AI held this back as unsafe (HTTP %d)%s" % (status, tail), status)
        if re.search(r"credit|balance|quota", msg, re.I):
            return ProviderError("quota", "Together AI: out of credit (HTTP %d)%s" % (status, tail), status)
        return ProviderError("bad_input", "Together AI rejected the request (HTTP %d)%s" % (status, tail), status)
    if 300 <= status < 400:
        return ProviderError("provider", "Together AI answered with a redirect (HTTP %d); not followed so the key is "
                             "not sent elsewhere. Check LP_MEDIAPROV_TOGETHER_BASE." % status, status)
    if status in (408, 504, 524):
        return ProviderError("timeout", "Together AI timed out (HTTP %d)" % status, status)
    return ProviderError("provider", "Together AI error (HTTP %d)%s" % (status, tail), status)



def _num(v, name, whole=False, low=0.0, high=None):
    if isinstance(v, bool) or v is None or v == "":
        raise ProviderError("bad_input", "%s must be a number (got %r)" % (name, v))
    try:
        x = int(v) if whole and not isinstance(v, float) else float(v)
    except (TypeError, ValueError, OverflowError):
        raise ProviderError("bad_input", "%s must be a %s (got %r)" % (name, "whole number" if whole else "number", v))
    if x != x or x in (float("inf"), float("-inf")):
        raise ProviderError("bad_input", "%s must be a real number (got %r)" % (name, v))
    if whole:
        if float(x) != int(x):
            raise ProviderError("bad_input", "%s must be a whole number (got %r)" % (name, v))
        x = int(x)
    if x < low or (high is not None and x > high):
        rng = ("from %s to %s" % (low, high)) if high is not None else ("%s or more" % low)
        raise ProviderError("bad_input", "%s must be %s (got %r)" % (name, rng, v))
    return x


def _size(opts, entry):
    """-> (width, height) from size "WxH", width/height, or ratio; checked against the model."""
    w, h = opts.get("width"), opts.get("height")
    size = opts.get("size")
    ratio = opts.get("ratio") or opts.get("aspect_ratio")
    if size not in (None, ""):
        if w is not None or h is not None:
            raise ProviderError("bad_input", "give size or width/height, not both")
        parts = str(size).lower().replace(" ", "").split("x")
        if len(parts) != 2:
            raise ProviderError("bad_input", "size must look like 1024x768 (got %r)" % str(size)[:40])
        w, h = parts
    elif ratio not in (None, "") and w is None and h is None:
        r = str(ratio).strip().lower().replace("x", ":")
        if r not in _SIZES:
            raise ProviderError("bad_input", "no %s ratio; use one of %s" % (str(ratio)[:20], ", ".join(_RATIOS)))
        w, h = _SIZES[r]
    if w is None and h is None:
        w, h = _SIZES["1:1"]
    elif w is None or h is None:
        raise ProviderError("bad_input", "give both width and height")
    top = entry["max_side"]
    w = _num(w, "width", whole=True, low=MIN_SIDE, high=top)
    h = _num(h, "height", whole=True, low=MIN_SIDE, high=top)
    if w % SIDE_STEP or h % SIDE_STEP:
        raise ProviderError("bad_input", "width and height must be multiples of %d (got %dx%d)" % (SIDE_STEP, w, h))
    return w, h


def _build(entry, prompt, opts):
    """The request body, every option checked. Raises bad_input before anything is sent."""
    body = {"model": entry["together"], "prompt": prompt}
    body["width"], body["height"] = _size(opts, entry)
    n = opts.get("n", opts.get("num_images"))
    body["n"] = 1 if n is None or n == "" else _num(n, "n", whole=True, low=1, high=MAX_N)
    st = opts.get("steps")
    if st is not None and st != "":
        if entry["steps"] is None:
            raise ProviderError("bad_input", "%s sets its own steps; leave steps out" % entry["id"])
        lo, hi, _ = entry["steps"]
        body["steps"] = _num(st, "steps", whole=True, low=lo, high=hi)
    elif entry["steps"] is not None:
        body["steps"] = entry["steps"][2]
    if opts.get("seed") is not None and opts.get("seed") != "":
        body["seed"] = _num(opts["seed"], "seed", whole=True, low=0, high=MAX_SEED)
    neg = opts.get("negative") if opts.get("negative") is not None else opts.get("negative_prompt")
    if neg not in (None, ""):
        if not isinstance(neg, str):
            raise ProviderError("bad_input", "negative must be text")
        body["negative_prompt"] = neg.strip()[:MAX_PROMPT]
    img = opts.get("image_url") if opts.get("image_url") is not None else opts.get("image")
    if img not in (None, ""):
        if not entry["images"]:
            raise ProviderError("bad_input", "%s takes no input image; use a kontext model" % entry["id"])
        if not isinstance(img, str) or not (img.startswith("data:image/") or _web_ok(img)):
            raise ProviderError("bad_input", "image_url must be an https link or a data:image/ URL")
        body["image_url"] = img
    fmt = opts.get("response_format") or opts.get("format") or "base64"
    if not isinstance(fmt, str) or fmt.strip().lower() not in FORMATS:
        raise ProviderError("bad_input", "response_format must be base64 or url (got %r)" % (fmt,))
    body["response_format"] = FORMATS[fmt.strip().lower()]
    return body


def fetch(url, http=None, timeout=120):
    """Download a result URL now (they expire), WITHOUT the key. -> {'bytes', 'mime', 'url'}."""
    if not _web_ok(url):
        raise ProviderError("provider", "the Together AI result link is not an https address")
    timeout = _num(timeout, "timeout")
    http = http or default_http(timeout, follow_redirects=True)
    status, headers, data = _call(http, "GET", url, {"User-Agent": "logicpacks-lpc"}, None, None)
    if status in (403, 404, 410):
        raise ProviderError("provider", "the Together AI result link has expired (HTTP %d); generate again" % status,
                            status)
    if status != 200:
        raise ProviderError("provider", "could not download the Together AI result (HTTP %d)" % status, status)
    if not data:
        raise ProviderError("provider", "the Together AI result download was empty")
    if len(data) > MAX_DOWNLOAD:
        raise ProviderError("provider", "the Together AI result is bigger than %d MB" % (MAX_DOWNLOAD >> 20))
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    mime = (h.get("content-type") or "").split(";")[0].strip().lower()
    if not mime.startswith("image/"):
        mime = contract._sniff(data) or "image/png"
    return {"bytes": data, "mime": mime, "url": url}


def _retry_after(headers, default):
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    try:
        return max(0.0, min(float(h.get("retry-after", default)), 60.0))
    except (TypeError, ValueError):
        return default


def _flagged(j, i, it):
    nsfw = j.get("has_nsfw_concept") if isinstance(j, dict) else None
    if isinstance(nsfw, list) and i < len(nsfw) and nsfw[i] is True:
        return True
    if nsfw is True:
        return True
    return it.get("nsfw") is True or it.get("is_nsfw") is True or it.get("has_nsfw_concept") is True or \
        it.get("finish_reason") in ("content_filter", "nsfw")


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=300):
    """One Together AI image generation. See the module docstring for the result shape.

    opts: size ("1024x768") or width + height or ratio ("16:9"), steps (model range), n (1-4), seed, negative,
    image_url (kontext models), response_format (base64 | url; default base64), download (fetch URL answers now,
    without the key), retries (429/503 retries, default 1).
    """
    opts = dict(opts or {})
    entry = find_model(model)
    if entry is None:
        raise ProviderError("bad_input", "unknown Together AI model %r; use one of %s"
                            % (str(model)[:80], ", ".join(e["id"] for e in MODELS)))
    if not isinstance(prompt, str) or not prompt.strip():
        raise ProviderError("bad_input", "the prompt is empty")
    prompt = prompt.strip()
    if len(prompt) > MAX_PROMPT:
        raise ProviderError("bad_input", "the prompt is longer than %d characters" % MAX_PROMPT)
    body = _build(entry, prompt, opts)
    timeout = _num(timeout, "timeout")
    if timeout <= 0:
        raise ProviderError("bad_input", "timeout must be more than 0 (got %r)" % (timeout,))
    rv = opts.get("retries")
    retries = 1 if rv is None or rv == "" else _num(rv, "retries", whole=True, low=0, high=10)
    url = base() + "/v1/images/generations"
    key = _check_key(key)                      # after the option checks: a bad option never needs a key to show

    deadline = time.monotonic() + timeout
    http = http or default_http(timeout)
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": "logicpacks-lpc"}
    data_out = json.dumps(body).encode("utf-8")
    attempt = 0
    while True:
        status, rh, data = _call(http, "POST", url, headers, data_out, key)
        if status == 200:
            break
        if status in (429, 503) and attempt < retries:
            wait = _retry_after(rh, 2.0 * (attempt + 1))
            if time.monotonic() + wait < deadline:
                attempt += 1
                sleep(wait)
                continue
        raise _map_status(status, data or b"", key)

    try:
        j = json.loads((data or b"").decode("utf-8"))
    except Exception:
        raise ProviderError("provider", "Together AI answered with something that is not JSON")
    if not isinstance(j, dict):
        raise ProviderError("provider", "Together AI answered with something that is not an image list")
    jid = j.get("id") if isinstance(j.get("id"), str) else None
    jid = _scrub(jid, key)[:100] if jid else None
    items = j.get("data")
    if not isinstance(items, list) or not items:
        if isinstance(j.get("error"), (dict, str)) and _REFUSAL.search(_err_text(data)):
            raise ProviderError("refused", "Together AI held this back as unsafe: %s" % _scrub(_err_text(data), key),
                                job=jid)
        raise ProviderError("provider", "Together AI answered without images", job=jid)
    files, held = [], 0
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise ProviderError("provider", "Together AI answered with a broken image entry", job=jid)
        if _flagged(j, i, it):
            held += 1
            continue
        b64, u = it.get("b64_json"), it.get("url")
        if isinstance(b64, str) and b64:
            try:
                raw = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError):
                raise ProviderError("provider", "Together AI answered with an image that is not valid base64", job=jid)
            if not raw:
                raise ProviderError("provider", "Together AI answered with an empty image", job=jid)
            files.append({"bytes": raw, "mime": contract._sniff(raw) or "image/png"})
        elif isinstance(u, str) and u:
            if not _web_ok(u):
                raise ProviderError("provider", "Together AI answered with an image link that is not https", job=jid)
            ext = os.path.splitext(urllib.parse.urlsplit(u).path)[1].lower()
            files.append({"url": u, "mime": {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                                             ".webp": "image/webp"}.get(ext, "image/png")})
        else:
            raise ProviderError("provider", "Together AI answered with an image entry without b64_json or url",
                                job=jid)
    if not files:
        raise ProviderError("refused", "Together AI held back the image%s as unsafe; change the prompt"
                            % ("s" if held > 1 else ""), job=jid)
    if opts.get("download"):
        dl = []
        for f in files:
            if "url" in f:
                got = fetch(f["url"], timeout=max(5.0, deadline - time.monotonic()))
                f = {"bytes": got["bytes"], "mime": got["mime"], "url": f["url"]}
            dl.append(f)
        files = dl
    job = {"id": jid, "provider": "together", "api": "together", "model": entry["id"], "together": entry["together"],
           "width": body["width"], "height": body["height"], "steps": body.get("steps"), "n": body["n"],
           "format": body["response_format"], "held_unsafe": held, "attempts": attempt + 1}
    return {"files": files, "job": contract.scrub_obj(job, contract.secrets_of(key))}


# ------------------------------------------------------------------ stand-alone command
def main(argv=None):
    """python -m lp.mediaprov.together gen --model M --prompt P [--out DIR] [--steps N] [--size WxH] [--ratio R]
    [--n N] [--seed S] [--format base64|url] [--timeout S] [--json]. Key from TOGETHER_API_KEY. Prints the shared
    result (contract.result_from) or the shared error; exit codes from contract.EXIT_FOR."""
    import argparse
    import tempfile
    ap = argparse.ArgumentParser(prog="python -m lp.mediaprov.together")
    sub = ap.add_subparsers(dest="cmd")
    g = sub.add_parser("gen")
    g.add_argument("--model", required=True)
    g.add_argument("--prompt", required=True)
    g.add_argument("--out")
    g.add_argument("--steps")
    g.add_argument("--size")
    g.add_argument("--ratio")
    g.add_argument("--n")
    g.add_argument("--seed")
    g.add_argument("--negative")
    g.add_argument("--image-url")
    g.add_argument("--format")
    g.add_argument("--timeout", default="300")
    g.add_argument("--json", action="store_true")
    sub.add_parser("models")
    a = ap.parse_args(argv)
    if a.cmd == "models":
        print(json.dumps([{k: e[k] for k in ("id", "label", "note", "steps", "max_side", "images")} for e in MODELS],
                         indent=1))
        return 0
    if a.cmd != "gen":
        ap.print_help()
        return 2
    key = os.environ.get("TOGETHER_API_KEY")
    secrets = contract.secrets_of(key)
    started = time.monotonic()
    entry = find_model(a.model)
    mid = entry["id"] if entry else a.model
    opts = {k: v for k, v in {"steps": a.steps, "size": a.size, "ratio": a.ratio, "n": a.n, "seed": a.seed,
                              "negative": a.negative, "image_url": a.image_url, "response_format": a.format}.items()
            if v is not None}
    try:
        out_dir = os.path.abspath(os.path.expanduser(a.out)) if a.out else tempfile.mkdtemp(prefix="lpc-together-")
        os.makedirs(out_dir, exist_ok=True)
        if not os.access(out_dir, os.W_OK):
            raise contract.MediaError("bad_input", "cannot write results to %s" % out_dir, provider="together",
                                      model=mid, label=PROVIDER["label"], keys=PROVIDER["keys"])
        if not key or not key.strip():
            raise contract.MediaError("no_key", "no Together AI key on this computer (TOGETHER_API_KEY)",
                                      provider="together", model=mid, label=PROVIDER["label"], keys=PROVIDER["keys"])
        try:
            raw = generate(a.model, a.prompt, opts, key, timeout=a.timeout)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            raise contract.error_from(e, "together", mid, secrets, label=PROVIDER["label"], keys=PROVIDER["keys"])
        res = contract.result_from(raw, "together", mid, "image", out_dir, secrets, started=started,
                                   label=PROVIDER["label"], keys=PROVIDER["keys"])
    except contract.MediaError as e:
        d = contract.scrub_obj(dict(e.to_dict(), ok=False, exit=e.exit_code, lpc_code=e.lpc_code), secrets)
        if a.json:
            print(json.dumps(d))
        else:
            sys.stderr.write("error: %s\n  %s\n" % (d["message"], d["hint"]))
        return e.exit_code
    if a.json:
        print(json.dumps(res))
    else:
        for f in res["files"]:
            print(f["path"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
