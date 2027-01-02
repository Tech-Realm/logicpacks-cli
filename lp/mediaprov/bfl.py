"""Black Forest Labs (FLUX) image adapter on the person's OWN BFL key, called straight from their computer.

Contract (shared by every lp/mediaprov module):
  PROVIDER        "bfl"
  PROVIDER_ENTRY  own_models.json "providers" entry: label, keys (env/vault names), base
  MODELS          own_models.json "models" entries, id "own:bfl/<model>"
  ProviderError   .code is one of auth | quota | refused | bad_input | timeout | provider; str() is plain words
  generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600) -> {"files": [...], "job": ...}
      model    "own:bfl/flux-pro-1.1", "bfl/flux-pro-1.1" or "flux-pro-1.1"
      opts     ratio ("16:9"), width/height, seed, steps, guidance, safety (0-6), format ("png"|"jpeg"),
               image (path, http(s) URL or data: URI; needed by flux-kontext-pro), out_dir (default: a new temp dir)
      key      the BFL key; sent only as the x-key header to the BFL API host, never logged, redacted from every error
      http     injectable transport: http(method, url, headers, body_bytes_or_None, timeout) -> (status, body_bytes);
               a network failure raises OSError (socket.timeout / TimeoutError = timeout)
      sleep    injectable; time between polls is counted through it, so a fake sleep makes the timeout test instant
      timeout  seconds for the whole job (submit + polls + download)
  Result: files = local paths of the saved images, job = BFL task id, plus urls (signed result URLs, short-lived) and model.
  Env LP_MEDIAPROV_BFL_BASE replaces the API base (tests, regional endpoints).

BFL is async: POST /v1/<model> -> {id, polling_url}; GET polling_url until status Ready (result.sample is a signed URL)
or Error / Request Moderated / Content Moderated / Task not found. Stdlib only.
"""
import base64
from http.client import HTTPException
import json
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PROVIDER = "bfl"
DEFAULT_BASE = "https://api.bfl.ai"
BASE_ENV = "LP_MEDIAPROV_BFL_BASE"
KEY_NAMES = ["BFL_API_KEY", "BFL_KEY"]
PROVIDER_ENTRY = {"label": "Black Forest Labs", "keys": list(KEY_NAMES), "base": DEFAULT_BASE}

_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "9:21"]
MODELS = [
    {"id": "own:bfl/flux-dev", "provider": PROVIDER, "api": "bfl", "model": "flux-dev", "kind": "image",
     "label": "FLUX.1 dev", "note": "cheapest", "ratios": list(_RATIOS), "images": 0, "fix": {"output_format": "png"}},
    {"id": "own:bfl/flux-pro-1.1", "provider": PROVIDER, "api": "bfl", "model": "flux-pro-1.1", "kind": "image",
     "label": "FLUX 1.1 [pro]", "ratios": list(_RATIOS), "images": 0, "fix": {"output_format": "png"}},
    {"id": "own:bfl/flux-kontext-pro", "provider": PROVIDER, "api": "bfl", "model": "flux-kontext-pro", "kind": "image",
     "label": "FLUX.1 Kontext [pro]", "note": "edits an input image", "ratios": list(_RATIOS), "images": 1,
     "refs_field": "input_image", "fix": {"output_format": "png"}},
]
_BY_NAME = {m["model"]: m for m in MODELS}
CODES = ("auth", "quota", "refused", "bad_input", "timeout", "provider")
_POLL_FIRST, _POLL_MAX = 0.5, 3.0
_MAX_IMAGE = 20 * 1024 * 1024
_MAX_DOWNLOAD = 64 * 1024 * 1024


class ProviderError(Exception):
    """A plain-words failure; .code says what kind (see CODES)."""

    def __init__(self, code, message, status=None, job=None):
        if code not in CODES:
            code = "provider"
        super().__init__(message)
        self.code = code
        self.status = status
        self.job = job  # the BFL task id once the paid job exists (shared contract field; lp/mediaprov/contract.py)

    def __repr__(self):
        return "ProviderError(%r, %r)" % (self.code, str(self))


def _redact(text, key):
    text = "" if text is None else str(text)
    if key and len(key) >= 4:
        text = text.replace(key, "***")
    return text


def _err(code, message, key, status=None):
    return ProviderError(code, _redact(message, key), status)


def base_url():
    return (os.environ.get(BASE_ENV) or DEFAULT_BASE).strip().rstrip("/")


def model_name(model):
    m = (model or "").strip()
    for p in ("own:bfl/", "bfl/"):
        if m.startswith(p):
            m = m[len(p):]
    return m


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib would copy x-key to whatever host Location names. The 3xx comes back as the status."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_KEYED_OPENER = urllib.request.build_opener(_NoRedirect)
_PLAIN_OPENER = urllib.request.build_opener()


def _urllib_http(method, url, headers, body, timeout):
    headers = dict(headers or {})
    keyed = any(k.lower() == "x-key" for k in headers)
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    # a request that carries the key never follows a redirect; the keyless signed download may (CDN hops)
    opener = _KEYED_OPENER if keyed else _PLAIN_OPENER
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(_MAX_DOWNLOAD + 1)
    except urllib.error.HTTPError as e:
        try:
            data = e.read()
        except Exception:
            data = b""
        return e.code, data
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise TimeoutError(str(reason))
        raise OSError(str(reason))


def _host(url):
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _same_api(url, base):
    """True when the key may go to url: the base host on the base's scheme (never https -> http), or another BFL
    API host over https (regional api.<x>.bfl.ai)."""
    try:
        u, bu = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base)
    except ValueError:
        return False
    if u.scheme not in ("http", "https"):
        return False
    h, b = _host(url), _host(base)
    if not h:
        return False
    if h == b and u.scheme == bu.scheme:
        return True
    return u.scheme == "https" and (h == "bfl.ai" or h.endswith(".bfl.ai") or h.endswith(".bfl.ml"))


def _check_base(base):
    try:
        u = urllib.parse.urlsplit(base)
        ok = u.scheme in ("http", "https") and bool(u.hostname)
    except ValueError:
        ok = False
    if not ok:
        raise ProviderError("bad_input", "the BFL API address %r is not a http(s) URL (check %s)" % (base, BASE_ENV))
    return base


def _dims(ratio, mp=1024 * 1024, kontext=False):
    try:
        a, b = (float(x) for x in str(ratio).split(":"))
        if a <= 0 or b <= 0:
            raise ValueError
    except ValueError:
        raise ProviderError("bad_input", "ratio must look like 16:9 (got %r)" % (ratio,))
    if kontext and not (3.0 / 7 - 1e-9 <= a / b <= 7.0 / 3 + 1e-9):
        raise ProviderError("bad_input", "flux-kontext-pro takes ratios from 3:7 to 7:3 (got %s)" % (ratio,))
    w = (mp * a / b) ** 0.5
    h = w * b / a

    def r32(v):
        return int(max(256, min(1440, round(v / 32.0) * 32)))
    return r32(w), r32(h)


def _image_input(src, key):
    """input_image for Kontext: an http(s) URL goes as is, a data: URI or a file path is sent as base64."""
    s = str(src)
    if s.startswith(("http://", "https://")):
        return s
    if s.startswith("data:"):
        return s.split(",", 1)[1] if "," in s else ""
    try:
        size = os.path.getsize(s)
        if size > _MAX_IMAGE:
            raise _err("bad_input", "the input image is over 20 MB: %s" % s, key)
        with open(s, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")
    except OSError as e:
        raise _err("bad_input", "cannot read the input image %s: %s" % (s, e.strerror or e), key)


def build_body(model, prompt, opts):
    """The JSON body for POST /v1/<model> (no key in it)."""
    opts = opts or {}
    name = model_name(model)
    if name not in _BY_NAME:
        raise ProviderError("bad_input", "unknown BFL model %r; known: %s" % (model, ", ".join(sorted(_BY_NAME))))
    if not (prompt or "").strip():
        raise ProviderError("bad_input", "a prompt is needed")
    body = {"prompt": prompt}
    fmt = str(opts.get("format") or opts.get("output_format") or _BY_NAME[name]["fix"].get("output_format", "png"))
    fmt = fmt.strip().lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ("png", "jpeg"):
        raise ProviderError("bad_input", "format must be png or jpeg (got %r)" % (fmt,))
    body["output_format"] = fmt
    if name == "flux-kontext-pro":
        if not opts.get("image"):
            raise ProviderError("bad_input", "flux-kontext-pro edits an image: give opts image (a file, URL or data: URI)")
        body["input_image"] = opts["image"]  # resolved to base64 in generate()
        if opts.get("ratio"):
            _dims(opts["ratio"], kontext=True)  # validates
            body["aspect_ratio"] = str(opts["ratio"])
    else:
        if opts.get("image"):
            raise ProviderError("bad_input", "%s takes no input image; use own:bfl/flux-kontext-pro to edit one" % name)
        if opts.get("width") or opts.get("height"):
            try:
                w, h = int(opts.get("width") or 1024), int(opts.get("height") or 1024)
            except (TypeError, ValueError):
                raise ProviderError("bad_input", "width and height must be numbers")
            if not (256 <= w <= 1440 and 256 <= h <= 1440) or w % 32 or h % 32:
                raise ProviderError("bad_input", "width and height must be 256-1440 and multiples of 32 (got %sx%s)" % (w, h))
        else:
            w, h = _dims(opts.get("ratio") or "1:1")
        body["width"], body["height"] = w, h
        if name == "flux-dev":
            if opts.get("steps") is not None:
                body["steps"] = _num(opts["steps"], "steps", int, 1, 50)
            if opts.get("guidance") is not None:
                body["guidance"] = _num(opts["guidance"], "guidance", float, 1.5, 5.0)
    if opts.get("seed") is not None:
        body["seed"] = _num(opts["seed"], "seed", int, 0, 2 ** 63 - 1)
    if opts.get("safety") is not None:
        body["safety_tolerance"] = _num(opts["safety"], "safety", int, 0, 6, "0 (strict) to 6 (loose)")
    return body


def _num(v, what, kind, lo, hi, words=None):
    """opts often arrive as strings (command line, agents): parse, range-check, or say bad_input in plain words."""
    rng = words or "%s to %s" % (lo, hi)
    if isinstance(v, bool):
        raise ProviderError("bad_input", "%s must be a number, %s (got %r)" % (what, rng, v))
    try:
        t = str(v).strip()
        if kind is int:
            n = v if isinstance(v, int) else int(t)
        else:
            n = float(t)
            if n != n:
                raise ValueError
        if not lo <= n <= hi:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ProviderError("bad_input", "%s must be %s %s (got %r)" % (what, "a whole number" if kind is int else "a number", rng, v))
    return n


def _words(data):
    try:
        d = json.loads(data.decode("utf-8", "replace") or "{}")
    except ValueError:
        return (data or b"")[:300].decode("utf-8", "replace").strip()
    if isinstance(d, dict):
        det = d.get("detail") or d.get("message") or d.get("error") or d
        if isinstance(det, list):
            det = "; ".join(str(x.get("msg", x)) if isinstance(x, dict) else str(x) for x in det)
        return str(det)[:300]
    return str(d)[:300]


def _status_error(status, data, key, what):
    w = _words(data)
    if 300 <= status < 400:
        return _err("provider", "BFL answered with a redirect (HTTP %d) %s; it was not followed, so the key went nowhere else"
                    % (status, what), key, status)
    if status in (401, 403):
        return _err("auth", "BFL did not accept the key (HTTP %d) %s: %s. Check BFL_API_KEY." % (status, what, w), key, status)
    if status == 402:
        return _err("quota", "the BFL account is out of credits (HTTP 402): %s" % w, key, status)
    if status == 429:
        return _err("quota", "BFL says too many requests or too many running tasks (HTTP 429); wait and retry: %s" % w, key, status)
    if status in (400, 404, 413, 422):
        return _err("bad_input", "BFL refused the request %s (HTTP %d): %s" % (what, status, w), key, status)
    return _err("provider", "BFL failed %s (HTTP %d): %s" % (what, status, w), key, status)


class _Clock:
    def __init__(self, timeout, sleep):
        self.timeout = float(timeout)
        self.sleep_fn = sleep
        self.t0 = time.monotonic()
        self.slept = 0.0

    def elapsed(self):
        return max(time.monotonic() - self.t0, self.slept)

    def left(self):
        return self.timeout - self.elapsed()

    def sleep(self, s):
        s = max(0.0, min(s, self.left()))
        self.slept += s
        self.sleep_fn(s)


def _call(http, method, url, headers, body, clock, key, what):
    left = clock.left()
    if left <= 0:
        raise _err("timeout", "BFL did not finish within %ds %s" % (clock.timeout, what), key)
    try:
        return http(method, url, headers, body, min(60.0, max(1.0, left)))
    except ProviderError:
        raise
    except (socket.timeout, TimeoutError) as e:
        raise _err("timeout", "BFL did not answer in time %s: %s" % (what, e), key)
    except OSError as e:
        raise _err("provider", "cannot reach BFL %s: %s" % (what, e), key)
    except (HTTPException, ValueError) as e:
        raise _err("provider", "BFL's answer broke off or could not be read %s: %s" % (what, e or type(e).__name__), key)


def _json(data, key, what):
    try:
        d = json.loads((data or b"").decode("utf-8", "replace"))
    except ValueError:
        raise _err("provider", "BFL sent something that is not JSON %s" % what, key)
    if not isinstance(d, dict):
        raise _err("provider", "BFL sent an unexpected answer %s" % what, key)
    return d


def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600):
    opts = dict(opts or {})
    if not key or not str(key).strip():
        raise ProviderError("auth", "no BFL key: set BFL_API_KEY (lp keys add) or pass one")
    key = str(key).strip()
    http = http or _urllib_http
    try:
        body = build_body(model, prompt, opts)
    except ProviderError as e:
        raise _err(e.code, str(e), key)
    name = model_name(model)
    if "input_image" in body:
        body["input_image"] = _image_input(body["input_image"], key)
    base = _check_base(base_url())
    out_dir = _out_dir(opts.get("out_dir"), key)  # before the paid job starts: a bad folder must not waste an image
    clock = _Clock(timeout, sleep)
    hdr = {"x-key": key, "Content-Type": "application/json", "Accept": "application/json"}

    st, data = _call(http, "POST", "%s/v1/%s" % (base, name), hdr, json.dumps(body).encode("utf-8"), clock, key, "starting the job")
    if st >= 300:
        raise _status_error(st, data, key, "starting the job")
    sub = _json(data, key, "starting the job")
    job = sub.get("id")
    poll = sub.get("polling_url") or ("%s/v1/get_result?id=%s" % (base, urllib.parse.quote(str(job))) if job else None)
    if not poll:
        raise _err("provider", "BFL started nothing (no id or polling_url in its answer)", key)
    if not _same_api(poll, base):
        raise _err("provider", "BFL gave a polling address outside its API (%s); the key was not sent there" % _host(poll), key)

    wait = _POLL_FIRST
    pending = 0
    while True:
        st, data = _call(http, "GET", poll, {"x-key": key, "Accept": "application/json"}, None, clock, key, "waiting for job %s" % job)
        if st == 404:
            raise _err("provider", "BFL lost job %s (task not found)" % job, key, st)
        if st == 429 or st >= 500:
            pending += 1  # transient: keep polling until the timeout
            res = {"status": "Pending"}
        elif st >= 300:
            raise _status_error(st, data, key, "waiting for job %s" % job)
        else:
            res = _json(data, key, "waiting for job %s" % job)
        status = str(res.get("status") or "")
        if status == "Ready":
            break
        if status in ("Content Moderated", "Request Moderated"):
            which = "the prompt or input image" if status == "Request Moderated" else "the image it made"
            raise _err("refused", "BFL's safety filter blocked %s (%s). Change the prompt and try again." % (which, status), key)
        if status == "Error":
            det = res.get("details") or res.get("result") or ""
            raise _err("provider", "BFL could not make the image (job %s): %s" % (job, _words(json.dumps(det).encode()) if det else "no details"), key)
        if status == "Task not found":
            raise _err("provider", "BFL lost job %s (task not found)" % job, key)
        if clock.left() <= 0:
            raise _err("timeout", "BFL did not finish job %s within %ds (last status %s). It may still finish on BFL's side." %
                       (job, int(clock.timeout), status or "unknown"), key)
        clock.sleep(wait)
        wait = min(_POLL_MAX, wait * 1.5)

    result = res.get("result") or {}
    samples = result.get("sample") if isinstance(result, dict) else None
    if isinstance(samples, str):
        samples = [samples]
    samples = [s for s in (samples or []) if isinstance(s, str) and s]
    if not samples:
        raise _err("provider", "BFL said Ready but sent no image for job %s" % job, key)

    ext = "jpg" if body.get("output_format") == "jpeg" else "png"
    files = []
    for i, url in enumerate(samples):
        if not url.startswith(("http://", "https://")):
            raise _err("provider", "BFL sent an image address that is not a URL", key)
        # signed delivery URL: no key goes with it
        st, img = _call(http, "GET", url, {"Accept": "image/*"}, None, clock, key, "downloading the image")
        if st >= 300 or not img:
            raise _err("provider", "could not download the image of job %s (HTTP %s); the link expires after 10 minutes" % (job, st), key, st)
        if len(img) > _MAX_DOWNLOAD:
            raise _err("provider", "the image of job %s is over %d MB, not saved; it is at %s for 10 minutes"
                       % (job, _MAX_DOWNLOAD // (1024 * 1024), url), key)
        safe_job = "".join(c for c in str(job or "job") if c.isalnum() or c in "-_")[:40] or "job"
        path = os.path.join(out_dir, "bfl-%s-%s%s.%s" % (name, safe_job, "" if i == 0 else "-%d" % i, ext))
        try:
            with open(path, "wb") as f:
                f.write(img)
        except OSError as e:
            raise _err("bad_input", "job %s made the image but it could not be saved to %s: %s. Fetch it within 10 minutes from %s"
                       % (job, path, e.strerror or e, url), key)
        files.append(path)
    return {"files": files, "job": job, "urls": samples, "model": "own:bfl/" + name}


def _out_dir(out_dir, key):
    try:
        if not out_dir:
            return tempfile.mkdtemp(prefix="lp-bfl-")
        os.makedirs(out_dir, exist_ok=True)
        if not os.access(out_dir, os.W_OK):
            raise OSError(13, "not writable")
        return out_dir
    except OSError as e:
        raise _err("bad_input", "cannot write images to %s: %s" % (out_dir or "a temp folder", e.strerror or e), key)


def _key_from_env():
    for n in KEY_NAMES:
        v = os.environ.get(n)
        if v and v.strip():
            return v.strip()
    return ""


def main(argv=None):
    """python -m lp.mediaprov.bfl MODEL PROMPT [--ratio R] [--image F] [--seed N] [--width W --height H] [--steps N]
    [--guidance G] [--safety 0-6] [--format png|jpeg] [--out DIR] [--timeout S] [--json]; key from BFL_API_KEY.
    Exit codes: 0 ok, 2 bad input, 3 auth, 4 quota, 5 refused, 6 timeout, 7 provider."""
    import argparse
    p = argparse.ArgumentParser(prog="python -m lp.mediaprov.bfl", description="FLUX image on your own BFL key")
    p.add_argument("model")
    p.add_argument("prompt")
    p.add_argument("--ratio")
    p.add_argument("--image")
    p.add_argument("--seed")
    p.add_argument("--width")
    p.add_argument("--height")
    p.add_argument("--steps")
    p.add_argument("--guidance")
    p.add_argument("--safety")
    p.add_argument("--format")
    p.add_argument("--out", dest="out_dir")
    p.add_argument("--timeout", type=float, default=600)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    opts = {k: getattr(a, k) for k in ("ratio", "image", "seed", "width", "height", "steps", "guidance", "safety", "format",
                                       "out_dir") if getattr(a, k) is not None}
    exits = {"bad_input": 2, "auth": 3, "quota": 4, "refused": 5, "timeout": 6, "provider": 7}
    key = _key_from_env()
    try:
        try:
            r = generate(a.model, a.prompt, opts, key, timeout=a.timeout)
        except ProviderError:
            raise
        except Exception as e:  # never a bare traceback for an agent: plain words, exit 7
            raise _err("provider", "unexpected failure: %s: %s" % (type(e).__name__, e), key)
    except ProviderError as e:
        if a.json:
            print(json.dumps({"ok": False, "code": e.code, "error": str(e)}))
        else:
            print("error (%s): %s" % (e.code, e), file=sys.stderr)
        return exits.get(e.code, 7)
    if a.json:
        print(json.dumps({"ok": True, "files": r["files"], "job": r["job"], "model": r["model"]}))
    else:
        for f in r["files"]:
            print(f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
