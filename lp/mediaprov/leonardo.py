"""Leonardo.ai own-key adapter: text -> image (Phoenix, Lightning XL, Kino XL, Flux) and motion video (Motion 2.0
text -> video, SVD motion of a Leonardo image). Stdlib only; no call to the LogicPacks API.

Speaks lp/mediaprov/contract.py directly: every failure is a contract.MediaError (code in contract.CODES, exit code via
contract.EXIT_FOR, message scrubbed of the key), and run() returns the shared result (contract.result_from).

    PROVIDER   {"id": "leonardo", "label": "Leonardo.ai", "keys": ["LEONARDO_API_KEY"], "base", "env_base"}
    VAULT_KEY  "LEONARDO_API_KEY"
    MODELS     [{id: "own:leonardo/<model>", provider, api, model, kind: "image" | "video", label, note, ...}]
    ProviderError = contract.MediaError (the sibling adapters' name for their error class)
    generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600)
               -> {"files": [{"url", "mime", "kind", "path"?}], "job": "<generation id>", "provider": "leonardo",
                   "model": "own:leonardo/<model>", "kind": "image" | "video", "status": "COMPLETE", "credits_used"?}
    run(model, prompt, opts, key, out_dir, ...) -> contract.result_from(generate(...)) (the one shared result)

opts     ratio         "1:1" (default) "16:9" "9:16" "4:3" "3:4" "3:2" "2:3"; or width + height (multiples of 8, 256..1536)
         n             images per call, 1..4 (num_images works too)
         negative      negative prompt (negative_prompt works too)
         seed          int
         image_id      motion-svd: the id of a Leonardo image (from an earlier generation) to animate (REQUIRED)
         init_image    motion-svd: true when image_id is an uploaded init image
         motion        motion-svd strength 1..10 (default 5)
         resolution    motion2: 480 (default) or 720
         model_id      override the Leonardo platform model UUID (new Leonardo models without a code change)
         out_dir       results are downloaded there (WITHOUT the key); it is checked before the paid call
         poll_interval seconds between status polls (default 3, at least 1)

Safety: the key goes only into the Authorization header of https calls to the API base (LP_MEDIAPROV_LEONARDO_BASE may
point it at a fake server; plain http only on this computer). A keyed request never follows a redirect. The create call is
never retried (one request never makes two paid jobs); polls retry 429/5xx/network a bounded number of times. Results are
URL-only (Leonardo's CDN): they are fetched with contract.download (no key, https only, size cap).

Error mapping: 401/403 -> auth; 402, 429 on create, and "not enough tokens/credits" -> quota; moderation / NSFW words,
or a finished job whose images were all held back as NSFW -> refused; other 400/422 and bad options -> bad_input;
unknown model -> not_found; no key -> no_key; connect failures -> network; poll deadline -> timeout (job id kept);
malformed answers, FAILED jobs and 5xx -> provider.

WIRING (for the integrator; this branch does NOT edit models.json / registry.py / contract.py):
  - registry.py: add "leonardo" to ADAPTERS; _ALIASES["leonardo"] = {"seconds": "duration"} (no other aliases needed:
    ratio / negative / image_id are read natively); _SAVE["leonardo"] = "out_dir" (the adapter downloads into out_dir
    and sets each file's "path"; None also works: the contract then downloads the URL itself).
  - models.json: run `python -m lp.mediaprov.registry --write`; it adds providers.leonardo =
    {"label": "Leonardo.ai", "keys": ["LEONARDO_API_KEY"], "keys_all": false, "kinds": ["image", "video"], "local": false,
     "base_env": "LP_MEDIAPROV_LEONARDO_BASE"} and one row per MODELS entry below (own:leonardo/phoenix, lightning-xl,
    kino-xl, flux-dev, flux-schnell, motion2, motion-svd [needs_image]).
  - lpc keys: vault name LEONARDO_API_KEY (lpc keys add leonardo).
"""
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from . import contract
except ImportError:                                           # run as a file
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    from lp.mediaprov import contract

DEFAULT_BASE = "https://cloud.leonardo.ai/api/rest/v1"
BASE_ENV = "LP_MEDIAPROV_LEONARDO_BASE"
VAULT_KEY = "LEONARDO_API_KEY"
LABEL = "Leonardo.ai"

PROVIDER = {"id": "leonardo", "label": LABEL, "keys": [VAULT_KEY], "base": DEFAULT_BASE, "env_base": BASE_ENV}
_PID = PROVIDER["id"]
ProviderError = contract.MediaError

_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"]
_SIZE = {"1:1": (1024, 1024), "16:9": (1472, 832), "9:16": (832, 1472), "4:3": (1184, 896), "3:4": (896, 1184),
         "3:2": (1248, 832), "2:3": (832, 1248)}
_MOTION2 = {480: {"16:9": (832, 480), "9:16": (480, 832), "1:1": (480, 480)},
            720: {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (720, 720)}}

MODELS = [
    {"id": "own:leonardo/phoenix", "provider": _PID, "api": _PID, "model": "phoenix", "kind": "image",
     "label": "Leonardo Phoenix 1.0", "note": "text to image, strong prompt following and text in images",
     "model_id": "de7d3faf-762f-48e0-b3b7-9d0ac3a3fcf3", "endpoint": "generations", "ratios": list(_RATIOS), "max_n": 4},
    {"id": "own:leonardo/lightning-xl", "provider": _PID, "api": _PID, "model": "lightning-xl", "kind": "image",
     "label": "Leonardo Lightning XL", "note": "fast text to image",
     "model_id": "b24e16ff-06e3-43eb-8d33-4416c2d75876", "endpoint": "generations", "ratios": list(_RATIOS), "max_n": 4},
    {"id": "own:leonardo/kino-xl", "provider": _PID, "api": _PID, "model": "kino-xl", "kind": "image",
     "label": "Leonardo Kino XL", "note": "cinematic text to image",
     "model_id": "aa77f04e-3eec-4034-9c07-d0f619684628", "endpoint": "generations", "ratios": list(_RATIOS), "max_n": 4},
    {"id": "own:leonardo/flux-dev", "provider": _PID, "api": _PID, "model": "flux-dev", "kind": "image",
     "label": "Flux Dev (Leonardo)", "note": "text to image",
     "model_id": "b2614463-296c-462a-9586-aafdb8f00e36", "endpoint": "generations", "ratios": list(_RATIOS), "max_n": 4},
    {"id": "own:leonardo/flux-schnell", "provider": _PID, "api": _PID, "model": "flux-schnell", "kind": "image",
     "label": "Flux Schnell (Leonardo)", "note": "fast text to image",
     "model_id": "1dd50843-d653-4516-a8e3-f0238ee453ff", "endpoint": "generations", "ratios": list(_RATIOS), "max_n": 4},
    {"id": "own:leonardo/motion2", "provider": _PID, "api": _PID, "model": "motion2", "kind": "video",
     "label": "Leonardo Motion 2.0", "note": "text to video, 480p or 720p", "endpoint": "generations-text-to-video",
     "ratios": ["16:9", "9:16", "1:1"], "resolutions": [480, 720]},
    {"id": "own:leonardo/motion-svd", "provider": _PID, "api": _PID, "model": "motion-svd", "kind": "video",
     "label": "Leonardo Motion (SVD)", "note": "animates a Leonardo image (needs image_id)",
     "endpoint": "generations-motion-svd", "needs_image": True},
]
_BY_NAME = {m["model"]: m for m in MODELS}

CREATE_TIMEOUT = 60
POLL_TIMEOUT = 30
POLL_RETRIES = 4                 # transient 429 / 5xx / network answers in a row while polling
BACKOFF_START = 2.0
BACKOFF_MAX = 30.0
DEFAULT_POLL = 3.0
MIN_POLL = 1.0

_REFUSAL = re.compile(r"moderat|safety|unsafe|nsfw|content policy|prohibited|inappropriate|flagged|content filter", re.I)
_QUOTA = re.compile(r"not enough|insufficient|credit|token balance|api tokens|quota|billing|payment|subscription", re.I)


# ------------------------------------------------------------------ errors
def _err(code, message, key=None, status=None, job=None, model=None):
    return contract.MediaError(code, contract.scrub(message, contract.secrets_of(key)), provider=_PID, model=model,
                               status=status, job=job, label=LABEL, keys=[VAULT_KEY])


def model_info(model):
    """The MODELS entry for 'own:leonardo/<model>', 'leonardo/<model>' or '<model>', or None."""
    name = str(model or "").strip()
    if name.startswith("own:"):
        name = name[4:]
    if name.startswith(_PID + "/"):
        name = name[len(_PID) + 1:]
    return _BY_NAME.get(name)


def resolve_model(model):
    info = model_info(model)
    if not info:
        raise _err("not_found", "no Leonardo model %r; known: %s" % (model, ", ".join(m["id"] for m in MODELS)))
    return info


def base_url():
    base = (os.environ.get(BASE_ENV) or DEFAULT_BASE).strip().rstrip("/")
    p = urllib.parse.urlsplit(base)
    host = (p.hostname or "").lower()
    if p.scheme == "https" and host:
        return base
    if p.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return base
    raise _err("bad_input", "%s must be an https:// URL (plain http only on this computer)" % BASE_ENV)


# ------------------------------------------------------------------ transport
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect with the key: it would carry the Authorization header wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_KEYED_OPENER = urllib.request.build_opener(_NoRedirect)


def _urllib_http(method, url, headers, body, timeout):
    """(status, headers, body bytes). Raises OSError when the host could not be reached / did not answer."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _KEYED_OPENER.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        try:
            data = e.read()
        except Exception:
            data = b""
        finally:
            e.close()
        return e.code, dict(e.headers.items()) if e.headers else {}, data
    except urllib.error.URLError as e:
        raise OSError(str(getattr(e, "reason", e)))
    except socket.timeout as e:
        raise OSError("no answer in %ss (%s)" % (timeout, e))


def _headers(key, with_body):
    h = {"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "logicpacks-lpc"}
    if with_body:
        h["Content-Type"] = "application/json"
    return h


def _parse(body):
    """Reply body -> (dict or None). None means not a JSON object."""
    if isinstance(body, dict):
        return body
    try:
        v = json.loads((body or b"").decode("utf-8", "replace") if isinstance(body, bytes) else str(body or ""))
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def _detail(data):
    if not isinstance(data, dict):
        return ""
    for k in ("error", "message", "detail", "errors"):
        v = data.get(k)
        if v:
            return (v if isinstance(v, str) else json.dumps(v))[:300]
    return ""


def _status_error(status, data, key, model, job=None, what="the request"):
    msg = _detail(data)
    tail = (": " + msg) if msg else ""
    if status in (401, 403):
        return _err("auth", "Leonardo.ai refused the API key (HTTP %d)%s" % (status, tail), key, status, job, model)
    if status == 402 or (status in (400, 422) and _QUOTA.search(msg)):
        return _err("quota", "Leonardo.ai says the account is out of API credit (HTTP %d)%s" % (status, tail), key, status,
                    job, model)
    if status == 429:
        return _err("quota", "Leonardo.ai is rate limiting this key (HTTP 429)%s" % tail, key, status, job, model)
    if status in (400, 422):
        if _REFUSAL.search(msg):
            return _err("refused", "Leonardo.ai's content filter refused %s%s" % (what, tail), key, status, job, model)
        return _err("bad_input", "Leonardo.ai rejected %s (HTTP %d)%s" % (what, status, tail), key, status, job, model)
    if 300 <= status < 400:
        return _err("provider", "Leonardo.ai answered with a redirect (HTTP %d); not following it with your key. Check %s."
                    % (status, BASE_ENV), key, status, job, model)
    if status == 404:
        return _err("provider", "Leonardo.ai has no such endpoint or generation (HTTP 404)%s" % tail, key, status, job, model)
    return _err("provider", "Leonardo.ai answered HTTP %d%s" % (status, tail), key, status, job, model)


class _Clock:
    """Seconds slept (polls and backoff) counted against the job's timeout (sleep is injectable in tests)."""

    def __init__(self, sleep):
        self._sleep, self.slept, self.t0 = sleep, 0.0, time.monotonic()

    def sleep(self, s):
        self._sleep(s)
        self.slept += s

    def elapsed(self):
        return max(self.slept, time.monotonic() - self.t0)


def _create(http, url, key, payload, model):
    """The paid call: exactly one attempt, never retried."""
    try:
        status, _h, body = http("POST", url, _headers(key, True), json.dumps(payload).encode(), CREATE_TIMEOUT)
        status = int(status)
    except Exception as e:                                  # never echo the request (it carries the key)
        raise _err("network", "could not reach Leonardo.ai at %s (%s); not retried, so no second paid job. If it got "
                   "through, the result shows up in your Leonardo.ai library" % (urllib.parse.urlsplit(url).hostname,
                                                                               type(e).__name__), key, model=model)
    data = _parse(body)
    if not 200 <= status < 300:
        raise _status_error(status, data or {}, key, model)
    if data is None:
        raise _err("provider", "Leonardo.ai sent a reply that is not a JSON object (HTTP %d)" % status, key, status,
                   model=model)
    return status, data


def _poll(http, url, key, clock, deadline, job, model):
    """One status read with bounded retries on 429 / 5xx / network. Returns the parsed dict."""
    delay = BACKOFF_START
    tries = 0
    while True:
        try:
            status, headers, body = http("GET", url, _headers(key, False), None, POLL_TIMEOUT)
            status = int(status)
        except Exception as e:
            status, headers, body, exc = None, {}, b"", e
        else:
            exc = None
        transient = exc is not None or status == 429 or (status is not None and status >= 500)
        if transient:
            if tries < POLL_RETRIES and clock.elapsed() + delay <= deadline:
                tries += 1
                clock.sleep(_retry_after(headers, delay))
                delay = min(delay * 2, BACKOFF_MAX)
                continue
            if exc is not None:
                raise _err("network", "lost Leonardo.ai while waiting for generation %s (%s); it may still finish in your "
                           "Leonardo.ai library" % (job, type(exc).__name__), key, job=job, model=model)
            raise _status_error(status, _parse(body) or {}, key, model, job, "the status check")
        data = _parse(body)
        if not 200 <= status < 300:
            raise _status_error(status, data or {}, key, model, job, "the status check")
        if data is None:
            raise _err("provider", "Leonardo.ai sent a status reply that is not a JSON object for generation %s" % job,
                       key, status, job, model)
        return data


def _retry_after(headers, fallback):
    for k, v in (headers or {}).items():
        if k.lower() == "retry-after":
            try:
                return max(0.0, min(float(v), BACKOFF_MAX))
            except ValueError:
                pass
    return fallback


# ------------------------------------------------------------------ requests
def _int(v, what, lo, hi, model):
    if isinstance(v, bool):
        raise _err("bad_input", "%s must be a whole number" % what, model=model)
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise _err("bad_input", "%s must be a whole number, got %r" % (what, v), model=model)
    if n != v and not (isinstance(v, str) and v.strip().lstrip("-").isdigit()):
        raise _err("bad_input", "%s must be a whole number, got %r" % (what, v), model=model)
    if not lo <= n <= hi:
        raise _err("bad_input", "%s must be %d..%d (got %d)" % (what, lo, hi, n), model=model)
    return n


def build_request(model, prompt, opts):
    """(info, endpoint, payload) for a model; raises MediaError(bad_input / not_found) before any network call."""
    info = resolve_model(model)
    mid = info["id"]
    opts = dict(opts or {})
    prompt = (prompt or "").strip() if isinstance(prompt, str) else ""
    ep = info["endpoint"]
    if ep == "generations":
        if not prompt:
            raise _err("bad_input", "Leonardo.ai %s needs a text prompt" % info["model"], model=mid)
        if "width" in opts or "height" in opts:
            w = _int(opts.get("width"), "width", 256, 1536, mid)
            h = _int(opts.get("height"), "height", 256, 1536, mid)
            if w % 8 or h % 8:
                raise _err("bad_input", "width and height must be multiples of 8", model=mid)
        else:
            ratio = opts.get("ratio") or opts.get("aspect_ratio") or "1:1"
            if ratio not in _SIZE:
                raise _err("bad_input", "ratio must be one of %s (got %r)" % (", ".join(_RATIOS), ratio), model=mid)
            w, h = _SIZE[ratio]
        n = _int(opts.get("n", opts.get("num_images", 1)), "n (images per call)", 1, info["max_n"], mid)
        payload = {"prompt": prompt[:1500], "modelId": str(opts.get("model_id") or info["model_id"]), "width": w,
                   "height": h, "num_images": n}
        neg = opts.get("negative") or opts.get("negative_prompt")
        if neg:
            payload["negative_prompt"] = str(neg)[:1000]
    elif ep == "generations-text-to-video":
        if not prompt:
            raise _err("bad_input", "Leonardo.ai Motion 2.0 needs a text prompt", model=mid)
        res = _int(opts.get("resolution", 480), "resolution", 480, 720, mid)
        if res not in _MOTION2:
            raise _err("bad_input", "resolution must be 480 or 720", model=mid)
        ratio = opts.get("ratio") or opts.get("aspect_ratio") or "16:9"
        if ratio not in _MOTION2[res]:
            raise _err("bad_input", "Motion 2.0 ratio must be one of %s (got %r)" % (", ".join(info["ratios"]), ratio),
                       model=mid)
        w, h = _MOTION2[res][ratio]
        payload = {"prompt": prompt[:1500], "model": "MOTION2", "resolution": "RESOLUTION_%d" % res, "width": w, "height": h,
                   "isPublic": False}
        neg = opts.get("negative") or opts.get("negative_prompt")
        if neg:
            payload["negativePrompt"] = str(neg)[:1000]
    else:                                                          # motion-svd
        img = opts.get("image_id") or opts.get("imageId")
        if not isinstance(img, str) or not re.match(r"^[A-Za-z0-9-]{8,64}$", img.strip()):
            raise _err("bad_input", "Leonardo.ai motion-svd needs image_id: the id of a Leonardo image to animate "
                       "(from an earlier Leonardo generation)", model=mid)
        payload = {"imageId": img.strip(), "motionStrength": _int(opts.get("motion", 5), "motion", 1, 10, mid),
                   "isPublic": False}
        if opts.get("init_image"):
            payload["isInitImage"] = True
    if opts.get("seed") is not None:
        payload["seed"] = _int(opts["seed"], "seed", 0, 2 ** 32 - 1, mid)
    return info, ep, payload


def _job_of(data):
    """The generation id from any of Leonardo's create answers, or None."""
    for k in ("sdGenerationJob", "motionVideoGenerationJob", "motionSvdGenerationJob", "generationJob"):
        v = data.get(k)
        if isinstance(v, dict) and isinstance(v.get("generationId"), str) and v["generationId"].strip():
            return v["generationId"].strip(), v
    return None, None


def _check_out_dir(out_dir, model):
    d = os.path.abspath(os.path.expanduser(str(out_dir)))
    try:
        os.makedirs(d, exist_ok=True)
        if not os.access(d, os.W_OK):
            raise OSError(13, "not writable")
    except OSError as e:
        raise _err("bad_input", "cannot write results to %s: %s (checked before any paid call)" % (d, e.strerror or e),
                   model=model)
    return d


def _safe(s, n=12):
    return "".join(c for c in str(s or "") if c.isalnum() or c in "-_")[:n] or "gen"


def _download(url, out_dir, idx, kind, job, key, model, fetch):
    ext = contract._ext_of(None, url, kind)
    path = contract._free_name(out_dir, "leonardo-%s-%d" % (_safe(job), idx), ext)
    try:
        n, ctype = fetch(url, path)
    except (ValueError, OSError) as e:
        raise _err("network" if isinstance(e, urllib.error.URLError) else "provider",
                   "could not download the Leonardo.ai result of generation %s: %s" % (job, e), key, job=job, model=model)
    return path, ctype


# ------------------------------------------------------------------ the call
def generate(model, prompt, opts, key, http=None, sleep=time.sleep, timeout=600, fetch=None):
    """Make a Leonardo.ai image or video with the user's own key and wait for it (see the module docstring)."""
    if not isinstance(key, str) or not key.strip():
        raise _err("no_key", "no Leonardo.ai API key on this computer: set %s or store it with `lpc keys add leonardo`, "
                   "or use LogicPacks credits" % VAULT_KEY)
    key = key.strip()
    opts = dict(opts or {})
    info, ep, payload = build_request(model, prompt, opts)
    mid = info["id"]
    try:
        interval = max(MIN_POLL, float(opts.get("poll_interval", DEFAULT_POLL)))
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise _err("bad_input", "poll_interval and timeout must be numbers of seconds", model=mid)
    if timeout <= 0:
        raise _err("bad_input", "timeout must be more than 0 seconds", model=mid)
    out_dir = _check_out_dir(opts["out_dir"], mid) if opts.get("out_dir") else None
    base = base_url()
    http = http or _urllib_http
    clock = _Clock(sleep)

    status, created = _create(http, "%s/%s" % (base, ep), key, payload, mid)
    job, job_obj = _job_of(created)
    if not job:
        raise _err("provider", "Leonardo.ai accepted the request but sent no generation id (HTTP %d); check your "
                   "Leonardo.ai library before trying again" % status, key, status, model=mid)
    cost = job_obj.get("apiCreditCost") if isinstance(job_obj, dict) else None
    url = "%s/generations/%s" % (base, urllib.parse.quote(job, safe=""))
    last = "PENDING"
    while True:
        if clock.elapsed() + interval > timeout:
            raise _err("timeout", "Leonardo.ai generation %s not done after %ds (last status %s); it may still finish in "
                       "your Leonardo.ai library" % (job, int(timeout), last), key, job=job, model=mid)
        clock.sleep(interval)
        data = _poll(http, url, key, clock, timeout, job, mid)
        g = data.get("generations_by_pk")
        if g is None and isinstance(data.get("generation"), dict):
            g = data["generation"]
        if not isinstance(g, dict):
            raise _err("provider", "Leonardo.ai sent a status reply without the generation for %s" % job, key, job=job,
                       model=mid)
        st = str(g.get("status") or "").upper()
        last = st or last
        if st == "COMPLETE":
            return _result(g, info, job, key, out_dir, cost, fetch or contract.download)
        if st == "FAILED":
            why = _detail(g) or str(g.get("failureReason") or g.get("failure_reason") or "no reason given")[:300]
            code = "refused" if _REFUSAL.search(why) else "quota" if _QUOTA.search(why) else "provider"
            raise _err(code, "Leonardo.ai generation %s failed: %s" % (job, why), key, job=job, model=mid)
        if st not in ("PENDING", "QUEUED", "PROCESSING", "IN_PROGRESS", ""):
            raise _err("provider", "Leonardo.ai generation %s has an unknown status %r" % (job, st[:40]), key, job=job,
                       model=mid)


def _result(g, info, job, key, out_dir, cost, fetch):
    mid, kind = info["id"], info["kind"]
    imgs = g.get("generated_images")
    if not isinstance(imgs, list) or not imgs:
        raise _err("provider", "Leonardo.ai generation %s finished without any result" % job, key, job=job, model=mid)
    files, held = [], 0
    for it in imgs:
        if not isinstance(it, dict):
            continue
        if kind == "video":
            u = it.get("motionMP4URL") or it.get("motionMp4Url") or it.get("videoUrl") or \
                (it.get("url") if str(it.get("url") or "").lower().split("?")[0].endswith((".mp4", ".webm")) else None)
        else:
            u = it.get("url")
        if not isinstance(u, str) or not u.strip():
            if it.get("nsfw"):
                held += 1
            continue
        u = u.strip()
        try:
            contract._check_url(u)
        except ValueError:
            raise _err("provider", "Leonardo.ai gave a result link that is not https for generation %s" % job, key,
                       job=job, model=mid)
        f = {"url": u, "kind": kind, "mime": contract._mime_of(urllib.parse.urlsplit(u).path,
                                                              "video/mp4" if kind == "video" else "image/png")}
        if it.get("id"):
            f["leonardo_id"] = str(it["id"])[:64]
        files.append(f)
    if not files:
        if held:
            raise _err("refused", "Leonardo.ai held back every result of generation %s as NSFW: change the prompt" % job,
                       key, job=job, model=mid)
        raise _err("provider", "Leonardo.ai generation %s finished but gave no %s link" % (job, kind), key, job=job,
                   model=mid)
    if out_dir:
        for i, f in enumerate(files):
            f["path"], ctype = _download(f["url"], out_dir, i, kind, job, key, mid, fetch)
            if ctype and ctype.split("/")[0] in ("image", "video"):
                f["mime"] = ctype
    out = {"files": files, "job": job, "provider": _PID, "model": mid, "kind": kind, "status": "COMPLETE"}
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        out["credits_used"] = cost
    return contract.scrub_obj(out, contract.secrets_of(key))


def run(model, prompt, opts, key, out_dir, http=None, sleep=time.sleep, timeout=600, fetch=None):
    """generate() into out_dir -> the shared contract result. Raises contract.MediaError only."""
    started = time.monotonic()
    info = resolve_model(model)
    secrets = contract.secrets_of(key)
    o = dict(opts or {}, out_dir=out_dir)
    try:
        raw = generate(info["id"], prompt, o, key, http=http, sleep=sleep, timeout=timeout, fetch=fetch)
    except KeyboardInterrupt:
        raise
    except Exception as e:
        raise contract.error_from(e, _PID, info["id"], secrets, label=LABEL, keys=[VAULT_KEY]) from None
    return contract.result_from(raw, _PID, info["id"], info["kind"], _check_out_dir(out_dir, info["id"]), secrets,
                                started=started, label=LABEL, keys=[VAULT_KEY], fetch=fetch)


# ------------------------------------------------------------------ command (agent-friendly)
def main(argv=None):
    """python -m lp.mediaprov.leonardo MODEL PROMPT [--out DIR] [--ratio R] [--n N] [--seed S] [--image-id ID]
    [--resolution 480|720] [--timeout S] [--json]. Key from LEONARDO_API_KEY. Exit codes: contract.EXIT_FOR."""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m lp.mediaprov.leonardo", description="Leonardo.ai with your own key")
    ap.add_argument("model", nargs="?")
    ap.add_argument("prompt", nargs="?", default="")
    ap.add_argument("--out", default=".")
    ap.add_argument("--ratio")
    ap.add_argument("--n", type=int)
    ap.add_argument("--seed", type=int)
    ap.add_argument("--negative")
    ap.add_argument("--image-id")
    ap.add_argument("--resolution", type=int)
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--poll-interval", type=float)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args(argv)
    if a.list:
        rows = [{k: m[k] for k in ("id", "kind", "label", "note")} for m in MODELS]
        print(json.dumps(rows, indent=1) if a.json else "\n".join("%-28s %-5s %s" % (m["id"], m["kind"], m["label"])
                                                                  for m in rows))
        return 0
    key = os.environ.get(VAULT_KEY)
    opts = {k: v for k, v in {"ratio": a.ratio, "n": a.n, "seed": a.seed, "negative": a.negative, "image_id": a.image_id,
                              "resolution": a.resolution, "poll_interval": a.poll_interval}.items() if v is not None}
    try:
        if not a.model:
            raise _err("bad_input", "name a model (python -m lp.mediaprov.leonardo --list)")
        r = run(a.model, a.prompt, opts, key, a.out, timeout=a.timeout)
    except contract.MediaError as e:
        if a.json:
            print(json.dumps({"ok": False, "error": dict(e.to_dict(), exit=e.exit_code, lpc_code=e.lpc_code)}))
        else:
            sys.stderr.write("error: %s\nhint: %s\n" % (e.message, e.hint))
        return e.exit_code
    print(json.dumps(r) if a.json else "\n".join(f["path"] for f in r["files"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
