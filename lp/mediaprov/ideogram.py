"""Ideogram (v3) images on the person's own Ideogram API key, called straight from their computer.

Contract (shared by every lp/mediaprov module):
- PROVIDER: {"id", "label", "keys", "base"}: keys = env names that may hold the key, base = API root.
  LP_MEDIAPROV_IDEOGRAM_BASE overrides the base (tests, proxies).
- MODELS: entries in the own_models.json shape: id "own:ideogram/<model>", provider, api, model, kind,
  label, note, ratios, images (how many reference images the model takes).
- generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600)
  -> {"files": [{"url": ..., "mime": ...} or {"bytes": ..., "mime": ...}], "job": {...}}
- http(method, url, headers, body) -> (status, headers, bytes) can be injected; the default uses urllib.
- Errors raise ProviderError with .code in auth | quota | refused | bad_input | timeout | provider.
- The key never shows up in any output: results, job, error text and repr are redacted.
  Keys with spaces, line breaks or non-ASCII characters are refused (code auth) before any call, and the
  keyed API call never follows redirects, so the Api-Key header cannot be carried to another host.
- Bad options (n, retries, timeout, style, base URL) raise bad_input; a broken or cut-off answer raises provider.

Ideogram specifics:
- POST {base}/v1/ideogram-v3/generate, header Api-Key, multipart/form-data.
- rendering_speed TURBO / DEFAULT / QUALITY (the model picks the default; opts["speed"] overrides).
- aspect_ratio is sent as "16x9" (we take "16:9" or "16x9"); style_type AUTO/GENERAL/REALISTIC/DESIGN/FICTION.
- magic_prompt is OFF unless opts["magic_prompt"] says otherwise (the person's prompt is used as written).
- Result URLs are short-lived. We return the URL; with opts["download"] the bytes are fetched inside the
  call (fetch() is the helper, also usable on its own right after generate). An expired URL raises
  ProviderError("provider") with .expired = True and says to generate again.
"""

import http.client as _httpclient
import json
import os
import socket
import time
import uuid
import urllib.error
import urllib.request

PROVIDER = {
    "id": "ideogram",
    "label": "Ideogram",
    "keys": ["IDEOGRAM_API_KEY"],
    "base": "https://api.ideogram.ai",
}

_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "4:5", "5:4", "16:10", "10:16",
           "2:1", "1:2", "3:1", "1:3"]
_SPEEDS = ("TURBO", "DEFAULT", "QUALITY")
_STYLES = ("AUTO", "GENERAL", "REALISTIC", "DESIGN", "FICTION")
_MAGIC = ("AUTO", "ON", "OFF")
MAX_REFS = 3

MODELS = [
    {"id": "own:ideogram/v3-turbo", "provider": "ideogram", "api": "ideogram", "model": "v3-turbo", "kind": "image",
     "label": "Ideogram 3 Turbo", "note": "fast drafts, good text", "ratios": list(_RATIOS), "images": MAX_REFS,
     "speed": "TURBO"},
    {"id": "own:ideogram/v3", "provider": "ideogram", "api": "ideogram", "model": "v3", "kind": "image",
     "label": "Ideogram 3", "note": "text in images, posters, logos", "ratios": list(_RATIOS), "images": MAX_REFS,
     "speed": "DEFAULT"},
    {"id": "own:ideogram/v3-quality", "provider": "ideogram", "api": "ideogram", "model": "v3-quality", "kind": "image",
     "label": "Ideogram 3 Quality", "note": "slowest, best detail", "ratios": list(_RATIOS), "images": MAX_REFS,
     "speed": "QUALITY"},
]

CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")


class ProviderError(Exception):
    """A failed call. .code is one of CODES; .status is the HTTP status when there was one."""

    def __init__(self, code, message, status=None, expired=False, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code = code
        self.status = status
        self.expired = expired
        self.job = job  # shared contract field (lp/mediaprov/contract.py); Ideogram answers synchronously, so mostly None
        self.provider = PROVIDER["id"]

    def __repr__(self):
        return "ProviderError(%r, %r)" % (self.code, str(self))


def base():
    b = (os.environ.get("LP_MEDIAPROV_IDEOGRAM_BASE") or PROVIDER["base"]).strip().rstrip("/")
    if not b.lower().startswith(("http://", "https://")) or len(b.split("://", 1)[1]) == 0:
        raise ProviderError("bad_input", "LP_MEDIAPROV_IDEOGRAM_BASE must start with http:// or https:// (got %r)" % b)
    return b


def find_model(model):
    """'v3', 'own:ideogram/v3' or 'ideogram/v3' -> the MODELS entry (None if unknown)."""
    m = str(model or "").strip()
    for p in ("own:", "ideogram/"):
        if m.startswith(p):
            m = m[len(p):]
    for e in MODELS:
        if e["model"] == m:
            return e
    return None


def _redact(text, key):
    s = text if isinstance(text, str) else str(text)
    if key:
        k = str(key)
        s = s.replace(k, "[redacted]")
        ks = k.strip()
        if ks and ks != k:
            s = s.replace(ks, "[redacted]")
    return s


MIN_KEY_LEN = 8


def _check_key(key):
    """-> the stripped key. A key that cannot travel in an HTTP header is refused before any call,
    without the key in the message (http.client would otherwise echo it in its ValueError)."""
    if key is None or not isinstance(key, (str, bytes)):
        raise ProviderError("auth", "no Ideogram key: set IDEOGRAM_API_KEY (or add it with lp keys)")
    if isinstance(key, bytes):
        try:
            key = key.decode("ascii")
        except UnicodeDecodeError:
            raise ProviderError("auth", "the Ideogram key has characters that are not plain ASCII; copy it again")
    key = key.strip()
    if not key:
        raise ProviderError("auth", "no Ideogram key: set IDEOGRAM_API_KEY (or add it with lp keys)")
    if any(not (0x21 <= ord(c) <= 0x7e) for c in key):
        raise ProviderError("auth", "the Ideogram key has spaces, line breaks or characters that are not plain ASCII "
                            "(often from a wrapped or styled paste); copy it again")
    if len(key) < MIN_KEY_LEN:
        raise ProviderError("auth", "the Ideogram key is too short to be real; copy it again")
    return key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status; the key is never resent elsewhere


def default_http(timeout, follow_redirects=False):
    """follow_redirects=False for the keyed API call (a redirect would carry Api-Key to another host)."""
    opener = urllib.request.build_opener() if follow_redirects else urllib.request.build_opener(_NoRedirect)

    def http(method, url, headers, body):
        req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, dict(r.headers.items()), r.read()
        except urllib.error.HTTPError as e:
            try:
                data = e.read()
            except Exception:
                data = b""
            return e.code, dict((e.headers or {}).items()), data
    return http


def _multipart(fields, files):
    """fields: [(name, str)], files: [(name, filename, mime, bytes)] -> (content_type, body)."""
    b = "----lpideogram" + uuid.uuid4().hex
    out = []
    for name, val in fields:
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, name, val)).encode("utf-8"))
    for name, fname, mime, data in files:
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                    % (b, name, fname, mime)).encode("utf-8"))
        out.append(data + b"\r\n")
    out.append(("--%s--\r\n" % b).encode("utf-8"))
    return "multipart/form-data; boundary=" + b, b"".join(out)


def _mime_of(name, data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    n = (name or "").lower()
    if n.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if n.endswith(".webp"):
        return "image/webp"
    return "image/png"


def _refs(opts):
    """opts['images']: paths, bytes or {'bytes','mime'} dicts -> multipart style reference files."""
    items = opts.get("images") or []
    if isinstance(items, (str, bytes, dict)):
        items = [items]
    if len(items) > MAX_REFS:
        raise ProviderError("bad_input", "Ideogram takes at most %d reference images (got %d)" % (MAX_REFS, len(items)))
    out = []
    for i, it in enumerate(items):
        if isinstance(it, dict):
            data, mime = it.get("bytes") or b"", it.get("mime")
        elif isinstance(it, bytes):
            data, mime = it, None
        else:
            try:
                with open(str(it), "rb") as f:
                    data = f.read()
            except OSError as e:
                raise ProviderError("bad_input", "cannot read reference image %s: %s" % (it, e.strerror or e))
            mime = None
        if not data:
            raise ProviderError("bad_input", "reference image %d is empty" % (i + 1))
        mime = mime or _mime_of(str(it) if isinstance(it, str) else "", data)
        ext = {"image/jpeg": "jpg", "image/webp": "webp"}.get(mime, "png")
        out.append(("style_reference_images", "ref%d.%s" % (i + 1, ext), mime, data))
    return out


def _ratio(r):
    if not r:
        return None
    s = str(r).strip().lower().replace(":", "x")
    if s.replace("x", ":") not in _RATIOS:
        raise ProviderError("bad_input", "Ideogram has no %s ratio; use one of %s" % (r, ", ".join(_RATIOS)))
    return s


def _pick(opts, name, allowed, default=None):
    v = opts.get(name)
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        if name != "magic_prompt":
            raise ProviderError("bad_input", "%s must be one of %s (got %r)" % (name, ", ".join(allowed), v))
        v = "ON" if v else "OFF"
    v = str(v).strip().upper()
    if v not in allowed:
        raise ProviderError("bad_input", "%s must be one of %s (got %s)" % (name, ", ".join(allowed), v))
    return v


def _err_text(data):
    try:
        j = json.loads(data.decode("utf-8", "replace"))
    except Exception:
        t = data.decode("utf-8", "replace").strip()
        return t[:300]
    if isinstance(j, dict):
        for k in ("detail", "message", "error", "error_message"):
            v = j.get(k)
            if isinstance(v, str) and v:
                return v[:300]
            if isinstance(v, (list, dict)) and v:
                return json.dumps(v)[:300]
    return json.dumps(j)[:300]


def _map_status(status, data, key):
    msg = _redact(_err_text(data), key)
    if status in (401, 403):
        return ProviderError("auth", "Ideogram did not accept the key (HTTP %d)%s. Check IDEOGRAM_API_KEY."
                             % (status, ": " + msg if msg else ""), status)
    if status == 402:
        return ProviderError("quota", "Ideogram account is out of credit (HTTP 402)%s. Top up at ideogram.ai."
                             % (": " + msg if msg else ""), status)
    if status == 429:
        return ProviderError("quota", "Ideogram rate limit (HTTP 429)%s. Wait a little and try again."
                             % (": " + msg if msg else ""), status)
    if status == 422:
        low = msg.lower()
        if any(w in low for w in ("safety", "unsafe", "moderation", "nsfw")):
            return ProviderError("refused", "Ideogram refused the prompt (HTTP 422): %s" % msg, status)
        return ProviderError("bad_input", "Ideogram rejected the request (HTTP 422): %s" % msg, status)
    if status in (400, 404, 413, 415):
        return ProviderError("bad_input", "Ideogram rejected the request (HTTP %d): %s" % (status, msg), status)
    if 300 <= status < 400:
        return ProviderError("provider", "Ideogram answered with a redirect (HTTP %d); not followed so the key is not "
                             "sent elsewhere. Check LP_MEDIAPROV_IDEOGRAM_BASE." % status, status)
    if status in (408, 504):
        return ProviderError("timeout", "Ideogram timed out (HTTP %d)" % status, status)
    return ProviderError("provider", "Ideogram error (HTTP %d)%s" % (status, ": " + msg if msg else ""), status)


def _call(http, method, url, headers, body, key):
    try:
        return http(method, url, headers, body)
    except ProviderError:
        raise
    except (socket.timeout, TimeoutError) as e:
        raise ProviderError("timeout", "Ideogram did not answer in time: %s" % _redact(e, key))
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise ProviderError("timeout", "Ideogram did not answer in time")
        raise ProviderError("provider", "cannot reach Ideogram: %s" % _redact(reason, key))
    except OSError as e:
        raise ProviderError("provider", "cannot reach Ideogram: %s" % _redact(e, key))
    except _httpclient.HTTPException as e:
        raise ProviderError("provider", "Ideogram broke off the answer (%s): %s"
                            % (type(e).__name__, _redact(e, key)[:200]))
    except ValueError as e:  # includes UnicodeError. http.client puts header values (the key, possibly
        # escaped so plain redaction misses it) in these messages, so the message is never shown.
        raise ProviderError("provider", "the request to Ideogram could not be sent (%s); check the key and "
                            "LP_MEDIAPROV_IDEOGRAM_BASE" % type(e).__name__)


def fetch(url, http=None, timeout=120, key=None):
    """Download a result URL now (they expire). -> {'bytes', 'mime', 'url'}. Expired -> ProviderError .expired."""
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ProviderError("provider", "the Ideogram result link is not a web address")
    timeout = _num(timeout, "timeout")
    http = http or default_http(timeout, follow_redirects=True)
    status, headers, data = _call(http, "GET", url, {"User-Agent": "logicpacks-lpc"}, None, key)
    if status in (401, 403, 404, 410) or (status == 400 and b"xpire" in (data or b"")):
        raise ProviderError("provider", "the Ideogram result link has expired (HTTP %d); Ideogram links are short-lived, "
                            "generate again with download on" % status, status, expired=True)
    if status != 200:
        raise ProviderError("provider", "could not download the Ideogram result (HTTP %d)" % status, status)
    if not data:
        raise ProviderError("provider", "the Ideogram result download was empty")
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    mime = (h.get("content-type") or "").split(";")[0].strip()
    if not mime.startswith("image/"):
        mime = _mime_of(url.split("?")[0], data)
    return {"bytes": data, "mime": mime, "url": url}


def _num(v, name, whole=False, low=0):
    if isinstance(v, bool) or v is None:
        raise ProviderError("bad_input", "%s must be a number (got %r)" % (name, v))
    try:
        x = int(v) if whole else float(v)
    except (TypeError, ValueError, OverflowError):
        raise ProviderError("bad_input", "%s must be a %s (got %r)" % (name, "whole number" if whole else "number", v))
    if whole and isinstance(v, float) and v != x:
        raise ProviderError("bad_input", "%s must be a whole number (got %r)" % (name, v))
    if not (x >= low) or x != x or x == float("inf"):
        raise ProviderError("bad_input", "%s must be %s or more (got %r)" % (name, low, v))
    return x


def _retry_after(headers, default):
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    try:
        return max(0.0, min(float(h.get("retry-after", default)), 60.0))
    except (TypeError, ValueError):
        return default


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600):
    """One Ideogram v3 generation. See the module docstring for opts and the result shape.

    opts: ratio ("16:9"), speed (TURBO/DEFAULT/QUALITY), style (AUTO/GENERAL/REALISTIC/DESIGN/FICTION),
    magic_prompt (AUTO/ON/OFF or bool; default OFF), negative, seed, n (1-8), images (style refs, up to 3),
    download (bool: fetch the bytes inside the call), retries (429/5xx retries, default 1).
    """
    opts = dict(opts or {})
    entry = find_model(model)
    if entry is None:
        raise ProviderError("bad_input", "unknown Ideogram model %r; use one of %s"
                            % (str(model), ", ".join(e["id"] for e in MODELS)))
    key = _check_key(key)
    prompt = (prompt or "").strip()
    if not prompt:
        raise ProviderError("bad_input", "the prompt is empty")
    if entry["kind"] != "image":
        raise ProviderError("bad_input", "%s is not an image model" % entry["id"])

    fields = [("prompt", prompt),
              ("rendering_speed", _pick(opts, "speed", _SPEEDS, entry.get("speed", "DEFAULT"))),
              ("magic_prompt", _pick(opts, "magic_prompt", _MAGIC, "OFF"))]
    r = _ratio(opts.get("ratio") or opts.get("aspect_ratio"))
    if r:
        fields.append(("aspect_ratio", r))
    st = _pick(opts, "style", _STYLES)
    if st:
        fields.append(("style_type", st))
    if opts.get("negative"):
        fields.append(("negative_prompt", str(opts["negative"])))
    if opts.get("seed") is not None:
        try:
            fields.append(("seed", str(int(opts["seed"]))))
        except (TypeError, ValueError):
            raise ProviderError("bad_input", "seed must be a whole number")
    n = opts.get("n")
    if n is None:
        n = opts.get("num_images")
    if n is None or n == "":
        n = 1
    if isinstance(n, bool):
        raise ProviderError("bad_input", "n must be a whole number from 1 to 8 (got %r)" % n)
    try:
        n = int(n)
    except (TypeError, ValueError, OverflowError):
        raise ProviderError("bad_input", "n must be a whole number from 1 to 8")
    if not 1 <= n <= 8:
        raise ProviderError("bad_input", "n must be from 1 to 8 (got %d)" % n)
    fields.append(("num_images", str(n)))
    ctype, body = _multipart(fields, _refs(opts))

    timeout = _num(timeout, "timeout")
    if timeout <= 0:
        raise ProviderError("bad_input", "timeout must be more than 0 (got %r)" % timeout)
    rv = opts.get("retries")
    retries = 1 if rv is None or rv == "" else min(_num(rv, "retries", whole=True), 10)
    url = base() + "/v1/ideogram-v3/generate"
    deadline = time.monotonic() + timeout
    http = http or default_http(timeout)
    headers = {"Api-Key": key, "Content-Type": ctype, "Accept": "application/json", "User-Agent": "logicpacks-lpc"}
    attempt = 0
    while True:
        status, rh, data = _call(http, "POST", url, headers, body, key)
        if status == 200:
            break
        if (status == 429 or status in (500, 502, 503)) and attempt < retries:
            wait = _retry_after(rh, 2.0 * (attempt + 1))
            if time.monotonic() + wait < deadline:
                attempt += 1
                sleep(wait)
                continue
        raise _map_status(status, data or b"", key)

    try:
        j = json.loads((data or b"").decode("utf-8"))
    except Exception:
        raise ProviderError("provider", "Ideogram answered with something that is not JSON")
    items = j.get("data") if isinstance(j, dict) else None
    if not isinstance(items, list) or not items:
        raise ProviderError("provider", "Ideogram answered without images")
    files, meta = [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        u = it.get("url")
        if it.get("is_image_safe") is False or not u:
            meta.append({"safe": False})
            continue
        if not isinstance(u, str) or not u.lower().startswith(("http://", "https://")):
            raise ProviderError("provider", "Ideogram answered with an image link that is not a web address")
        files.append({"url": u, "mime": _mime_of(u.split("?")[0], b"")})
        meta.append({k: it[k] for k in ("seed", "resolution", "style_type", "prompt") if k in it})
    if not files:
        raise ProviderError("refused", "Ideogram held back the image(s) as unsafe; change the prompt")
    if opts.get("download"):
        left = max(5.0, deadline - time.monotonic())
        dl = []
        for f in files:
            got = fetch(f["url"], http=http, timeout=left, key=key)
            dl.append({"bytes": got["bytes"], "mime": got["mime"], "url": f["url"]})
        files = dl
    job = {"provider": "ideogram", "api": "ideogram", "model": entry["id"],
           "speed": dict(fields)["rendering_speed"], "created": j.get("created"),
           "items": meta, "attempts": attempt + 1}
    return {"files": files, "job": json.loads(_redact(json.dumps(job), key))}
