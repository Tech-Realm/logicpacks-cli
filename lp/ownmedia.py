"""Images and video on your OWN provider keys, straight from this computer: OpenAI (gpt-image, Sora), Google (Gemini images,
Imagen, Veo), Replicate and fal. Never through LogicPacks, never on LogicPacks credits. The same models and calls as Creative
Studio on a laptop (m70 src/own.rs); the list is lp/own_media_models.json (a copy of deployd/m-init/m70/web/own_models.json,
tests check they match; LP_OWN_MODELS=<file> replaces it).

    keys()                       {provider: key} this computer has (env first, then the vault's own keys). Never printed.
    models(kind)                 the own models you have keys for, in lp.studio's model shape (own=True, no credits)
    image(prompt, model, ...)    -> {file, bytes, model, label, provider, own_key: True, credits: 0}
    video(prompt, model, ...)    starts, waits, saves -> {file, ...}; video_start / video_poll / save for the pieces

Keys: OPENAI_API_KEY, GEMINI_API_KEY (or GOOGLE_API_KEY), REPLICATE_API_TOKEN, FAL_KEY in the environment, or in this computer's
vault under those names (lp keys add FAL_KEY, lp keys own add openai). LP_OWN_BASE_<PROVIDER> points a provider elsewhere (tests). Provider words are shown
with any piece of the key taken out.
"""
import base64
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from .util import LpError

IMAGE_WAIT = 300
INLINE_MAX = 256 * 1024
_CAT = None


def catalog():
    global _CAT
    p = os.environ.get("LP_OWN_MODELS")
    if p:
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d.get("models"), list):
                return d
        except (OSError, ValueError):
            pass
    if _CAT is None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "own_media_models.json"), encoding="utf-8") as f:
            _CAT = json.load(f)
    return _CAT


def is_own(model_id):
    return str(model_id or "").startswith("own:")


def find(model_id):
    return next((m for m in catalog()["models"] if m["id"] == model_id), None)


def _good(k):
    return isinstance(k, str) and 8 <= len(k.strip()) <= 400 and all(33 <= ord(c) <= 126 for c in k.strip())


def _vault_get(name):
    """The value of a vault key of that name (lp keys add OPENAI_API_KEY, lp keys own add openai), or None. Never printed."""
    try:
        from .keycmds import _vault
        v = _vault()
        if name in (v.meta() or {}):
            return v.get(name)
    except Exception:
        return None
    return None


def keys(vault=True):
    """{provider: key} for every provider of the catalog this computer has a key for (environment first, then the vault)."""
    out = {}
    for p, x in catalog()["providers"].items():
        for n in x.get("keys") or []:
            v = os.environ.get(n)
            if _good(v):
                out[p] = v.strip()
                break
        if p not in out and vault:
            for n in x.get("keys") or []:
                v = _vault_get(n)
                if _good(v):
                    out[p] = v.strip()
                    break
    return out


def base(p):
    return (os.environ.get("LP_OWN_BASE_%s" % p.upper()) or catalog()["providers"][p]["base"]).rstrip("/")


def label(p):
    return (catalog()["providers"].get(p) or {}).get("label") or p


def models(kind=None, have=None):
    """Own models you have keys for, in lp.studio.merge's shape (own=True, no prices)."""
    have = keys() if have is None else have
    out = []
    for m in catalog()["models"]:
        if m["provider"] not in have or kind not in (None, m["kind"]):
            continue
        out.append({"id": m["id"], "kind": m["kind"], "label": m["label"], "note": m.get("note"), "per": "each", "credits": {}, "resolutions": [],
                    "payg_credits": None, "default_resolution": None, "seconds": m.get("seconds"), "ratios": m.get("ratios"), "own": True,
                    "local_own": True, "provider": m["provider"], "available": True, "off": None})
    return out


# ------------------------------------------------------------------ HTTP
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):       # a redirect would carry the key to another host
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def scrub(text, key):
    """Provider text made safe to show: no piece of the key (8 characters in a row or more), no key-looking words."""
    t = str(text or "")
    if key and len(key) >= 8:
        t = t.replace(key, "[your key]")
        for w in range(len(key) - 1, 7, -1):
            for i in range(0, len(key) - w + 1):
                piece = key[i:i + w]
                if piece in t:
                    t = t.replace(piece, "[your key]")
    return re.sub(r"\b(sk-|r8_|AIza|fal_)[A-Za-z0-9_\-]{8,}", "[a key]", t)


def _words(raw):
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        return ""
    cands = []
    if isinstance(d, dict):
        e = d.get("error")
        cands += [e.get("message") if isinstance(e, dict) else e, d.get("detail"), d.get("message"), d.get("title")]
        if isinstance(d.get("detail"), list) and d["detail"] and isinstance(d["detail"][0], dict):
            cands.append(d["detail"][0].get("msg"))
    elif isinstance(d, list) and d and isinstance(d[0], dict):
        cands.append((d[0].get("error") or {}).get("message"))
    w = next((c for c in cands if isinstance(c, str) and c.strip()), "")
    w = " ".join(w.split())
    return w[:300] + ("..." if len(w) > 300 else "")


class ProviderError(LpError):
    def __init__(self, msg, status=0, code="byok_down"):
        LpError.__init__(self, msg)
        self.status, self.code = status, code


class _Call:
    def __init__(self, p, have=None):
        have = keys() if have is None else have
        if p not in have:
            n = catalog()["providers"][p]["keys"][0]
            raise ProviderError("no %s key on this computer: lp keys add %s (or set %s)" % (label(p), n, n), 401, "byok_key")
        self.p, self.key = p, have[p]

    def headers(self):
        if self.p == "google":
            return {"x-goog-api-key": self.key}
        if self.p == "fal":
            return {"Authorization": "Key " + self.key}
        return {"Authorization": "Bearer " + self.key}

    def err(self, status, raw):
        said = scrub(_words(raw), self.key)
        lb = label(self.p)
        tail = " (%s said: %s)" % (lb, said) if said else ""
        if status in (401, 403):
            return ProviderError("%s refused your key%s. Check it, or add another: lp keys add %s" % (lb, tail, catalog()["providers"][self.p]["keys"][0]), status, "byok_key")
        if status == 402:
            return ProviderError("%s says your account has no credit left%s. Add credit in your %s account." % (lb, tail, lb), status, "byok_billing")
        if status == 429:
            return ProviderError("%s says too many requests or a spending limit was reached%s. Try again later." % (lb, tail), status, "byok_limit")
        if status == 404:
            return ProviderError("%s doesn't know this model or job%s. It may have been renamed: pick another model." % (lb, tail), status, "byok_model")
        if status in (400, 409, 413, 422):
            return ProviderError("%s refused this request%s. Nothing more was asked." % (lb, tail), status, "byok_input")
        return ProviderError("%s had a problem (%s)%s. Try again in a minute, or pick another model." % (lb, status, tail), status, "byok_down")

    def send(self, method, url, body=None, multipart=None, extra=None, timeout=330):
        h = dict(self.headers(), **{"User-Agent": "lp-ownmedia"})
        data = None
        if multipart is not None:
            data, h["Content-Type"] = multipart
        elif body is not None:
            data, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        h.update(extra or {})
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with _opener.open(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise self.err(e.code, e.read() if hasattr(e, "read") else b"")
        except (urllib.error.URLError, OSError, ValueError):
            # never the library's own text: it can name the address
            raise ProviderError("no answer from %s; check the connection and try again" % label(self.p), 0, "network")
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            raise ProviderError("%s sent an answer this app cannot read" % label(self.p), 502)


def _b64(b):
    return base64.b64encode(b).decode()


def _data_url(r):
    return "data:%s;base64,%s" % (r["mime"], _b64(r["bytes"]))


def _multipart(fields, files):
    boundary = "lp" + secrets.token_hex(12)
    out = bytearray()
    for k, v in fields:
        out += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
    for i, (k, r) in enumerate(files):
        ext = r["mime"].rsplit("/", 1)[-1].replace("jpeg", "jpg")
        out += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"ref%d.%s\"\r\nContent-Type: %s\r\n\r\n" % (boundary, k, i, ext, r["mime"])).encode()
        out += r["bytes"] + b"\r\n"
    out += ("--%s--\r\n" % boundary).encode()
    return bytes(out), "multipart/form-data; boundary=" + boundary


def _origin(url):
    u = urllib.parse.urlsplit(url)
    return "%s://%s" % (u.scheme, u.netloc)


def seconds_for(m, asked):
    lo, hi = (m.get("seconds") or [4, 15])[:2]
    want = min(max(int(asked or lo), lo), hi)
    allowed = m.get("allowed_seconds")
    if allowed:
        return min(allowed, key=lambda x: (abs(x - want), x))
    return want


def _openai_size(ratio, video=False):
    try:
        w, h = (float(x) for x in (ratio or "1:1").split(":"))
    except ValueError:
        w = h = 1.0
    if video:
        return "720x1280" if w < h else "1280x720"
    return "1536x1024" if w > h else "1024x1536" if w < h else "1024x1024"


def ref_of(path, role="ref"):
    """A reference file as the adapters take it: {bytes, mime, kind, role}."""
    try:
        with open(path, "rb") as f:
            b = f.read()
    except OSError:
        raise LpError("can't read %s" % path)
    mime = _mime(b)
    if not mime:
        raise LpError("%s is not a PNG, JPEG, WebP, MP4, MOV or WebM file" % path)
    return {"bytes": b, "mime": mime, "kind": mime.split("/")[0], "role": role}


def _mime(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[4:8] == b"ftyp":
        return "video/quicktime" if b[8:10] == b"qt" else "video/mp4"
    if b[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    return None


def _ext(b, default):
    m = _mime(b) or ""
    return {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm"}.get(m, default)


def _refs(refs, role):
    return [r for r in refs or [] if r["kind"] == "image" and r["role"] == role]


def _first_url(o):
    if isinstance(o, str):
        return o
    if isinstance(o, list):
        for x in o:
            u = _first_url(x)
            if u:
                return u
    if isinstance(o, dict):
        for k in ("url", "video", "image"):
            if k in o:
                u = _first_url(o[k])
                if u:
                    return u
    return None


def _failed(who, why, key):
    w = scrub(why, key).strip() if isinstance(why, str) else ""
    return "%s could not make this: %s." % (who, w.rstrip(".")) if w else "%s could not make this and gave no reason. Try another prompt or model." % who


# ------------------------------------------------------------------ Replicate / fal bodies
def _replicate_input(c, b, m, prompt, ratio, seconds, refs):
    inp = dict(m.get("fix") or {}, prompt=prompt)
    if ratio:
        inp["aspect_ratio"] = ratio

    def up(r):
        if len(r["bytes"]) <= INLINE_MAX:
            return _data_url(r)
        d = c.send("POST", b + "/files", multipart=_multipart([], [("content", r)]))
        u = (d.get("urls") or {}).get("get")
        if not u:
            raise ProviderError("Replicate did not take the reference file", 502)
        return u
    if m["kind"] == "video":
        inp[m.get("seconds_field") or "duration"] = seconds_for(m, seconds)
        s = _refs(refs, "start")
        if s:
            inp[m.get("start_field") or "image"] = up(s[0])
        e = _refs(refs, "end")
        if e:
            inp[m.get("end_field") or "last_frame_image"] = up(e[0])
    rs = _refs(refs, "ref")
    if rs:
        if not m.get("refs_field"):
            raise LpError("%s takes no reference pictures" % m["label"])
        inp[m["refs_field"]] = [up(r) for r in rs]
    return inp


def _replicate_state(c, b, d):
    st = d.get("status")
    if st == "succeeded":
        u = _first_url(d.get("output"))
        return ("done", ("url", u)) if u else ("failed", "Replicate finished but sent no file.")
    if st in ("failed", "canceled"):
        return ("failed", _failed("Replicate", d.get("error"), c.key))
    return ("making", 0)


def _fal_submit(c, b, m, prompt, ratio, seconds, refs):
    inp = dict(m.get("fix") or {}, prompt=prompt)
    if ratio:
        inp[m.get("ratio_field") or "aspect_ratio"] = (m.get("ratio_map") or {}).get(ratio, ratio)
    if m["kind"] == "video":
        n = seconds_for(m, seconds)
        inp[m.get("seconds_field") or "duration"] = str(n) if m.get("seconds_as") == "string" else n
        s = _refs(refs, "start")
        if s:
            inp[m.get("start_field") or "image_url"] = _data_url(s[0])
    rs = _refs(refs, "ref")
    if rs:
        if not m.get("refs_field"):
            raise LpError("%s takes no reference pictures" % m["label"])
        inp[m["refs_field"]] = [_data_url(r) for r in rs]
    d = c.send("POST", "%s/%s" % (b, m["model"]), inp)
    st, rs_ = d.get("status_url") or "", d.get("response_url") or ""
    if not st or not rs_ or _origin(st) != _origin(b) or _origin(rs_) != _origin(b):     # the key goes back to fal's own host only
        raise ProviderError("fal answered without its usual job addresses", 502)
    return {"api": "fal", "status_url": st, "response_url": rs_}


def _fal_state(c, b, job):
    if _origin(job["status_url"]) != _origin(b) or _origin(job["response_url"]) != _origin(b):
        return ("failed", "This job's addresses are not fal's.")
    d = c.send("GET", job["status_url"])
    st = d.get("status")
    if st in ("FAILED", "ERROR"):
        return ("failed", _failed("fal", d.get("error"), c.key))
    if st != "COMPLETED":
        return ("making", 0)
    try:
        r = c.send("GET", job["response_url"])
    except ProviderError as e:
        if 400 <= e.status < 500:
            return ("failed", str(e))
        raise
    u = _first_url(r.get("images")) or _first_url(r.get("video")) or _first_url(r.get("image"))
    return ("done", ("url", u)) if u else ("failed", "fal finished but sent no file.")


def _wait(fn, secs, tick=2.0):
    t0, misses = time.time(), 0
    tick = float(os.environ.get("LP_OWN_TICK", tick))
    while True:
        try:
            st, x = fn()
            misses = 0
        except ProviderError as e:
            if e.status == 0 or e.status >= 500:
                misses += 1
                if misses > 5:
                    raise
                st, x = "making", 0
            else:
                raise
        if st == "done":
            return x
        if st == "failed":
            raise ProviderError(x, 422, "byok_failed")
        if time.time() - t0 > secs:
            raise ProviderError("the provider did not finish in %d minutes; look in your provider account, it may still arrive there" % (secs // 60), 504)
        time.sleep(tick)


# ------------------------------------------------------------------ pictures
def make_image(m, prompt, ratio=None, refs=None, have=None):
    """One picture. Returns ("bytes", b) or ("url", u) / ("keyed", u)."""
    p, ratio = m["provider"], ratio or ""
    c, b = _Call(p, have), base(p)
    api = m["api"]
    rs = _refs(refs, "ref")
    if api == "openai-image":
        size = _openai_size(ratio)
        if not rs:
            d = c.send("POST", b + "/images/generations", dict(m.get("fix") or {}, model=m["model"], prompt=prompt, n=1, size=size))
        else:
            fields = [("model", m["model"]), ("prompt", prompt), ("n", "1"), ("size", size)] + [(k, str(v)) for k, v in (m.get("fix") or {}).items()]
            d = c.send("POST", b + "/images/edits", multipart=_multipart(fields, [("image[]", r) for r in rs]))
        x = (d.get("data") or [{}])[0]
        if x.get("b64_json"):
            return ("bytes", base64.b64decode(x["b64_json"]))
        if x.get("url"):
            return ("url", x["url"])
        raise ProviderError("OpenAI sent no picture", 502)
    if api == "gemini-image":
        parts = [{"text": prompt}] + [{"inline_data": {"mime_type": r["mime"], "data": _b64(r["bytes"])}} for r in rs]
        cfg = {"responseModalities": ["IMAGE"]}
        if ratio:
            cfg["imageConfig"] = {"aspectRatio": ratio}
        d = c.send("POST", "%s/models/%s:generateContent" % (b, m["model"]), {"contents": [{"parts": parts}], "generationConfig": cfg})
        for part in (((d.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []):
            inl = part.get("inlineData") or part.get("inline_data") or {}
            if inl.get("data"):
                return ("bytes", base64.b64decode(inl["data"]))
        why = (d.get("promptFeedback") or {}).get("blockReason") or (d.get("candidates") or [{}])[0].get("finishReason") or "no reason given"
        raise ProviderError("Google made no picture (%s). Change the prompt and try again." % str(why).lower().replace("_", " "), 422, "byok_refused")
    if api == "imagen":
        params = {"sampleCount": 1}
        if ratio:
            params["aspectRatio"] = ratio
        d = c.send("POST", "%s/models/%s:predict" % (b, m["model"]), {"instances": [{"prompt": prompt}], "parameters": params})
        data = ((d.get("predictions") or [{}])[0]).get("bytesBase64Encoded")
        if not data:
            raise ProviderError("Google made no picture (its filter may have held it back). Change the prompt and try again.", 422, "byok_refused")
        return ("bytes", base64.b64decode(data))
    if api == "replicate":
        d = c.send("POST", "%s/models/%s/predictions" % (b, m["model"]), {"input": _replicate_input(c, b, m, prompt, ratio, None, refs)},
                   extra={"Prefer": "wait=55"})
        pid = d.get("id") or ""
        if not re.match(r"^[A-Za-z0-9_-]+$", pid):
            raise ProviderError("Replicate gave no job id", 502)
        first = [d]

        def look():
            x = first.pop() if first and first[0].get("status") in ("succeeded", "failed", "canceled") else c.send("GET", "%s/predictions/%s" % (b, pid))
            first.clear()
            return _replicate_state(c, b, x)
        return _wait(look, IMAGE_WAIT)
    if api == "fal":
        job = _fal_submit(c, b, m, prompt, ratio, None, refs)
        return _wait(lambda: _fal_state(c, b, job), IMAGE_WAIT)
    raise LpError("this lp can't call %s models (%s); lp update" % (label(p), api))


# ------------------------------------------------------------------ video
def video_start(m, prompt, seconds=None, ratio=None, refs=None, have=None):
    p, ratio = m["provider"], ratio or ""
    c, b = _Call(p, have), base(p)
    api, secs = m["api"], seconds_for(m, seconds)
    if api == "openai-video":
        d = c.send("POST", b + "/videos", {"model": m["model"], "prompt": prompt, "seconds": str(secs), "size": _openai_size(ratio, True)})
        if not d.get("id"):
            raise ProviderError("OpenAI gave the video no id", 502)
        return {"api": api, "id": d["id"]}
    if api == "veo":
        inst = {"prompt": prompt}
        s = _refs(refs, "start")
        if s:
            inst["image"] = {"bytesBase64Encoded": _b64(s[0]["bytes"]), "mimeType": s[0]["mime"]}
        params = {"durationSeconds": secs}
        if ratio:
            params["aspectRatio"] = ratio
        d = c.send("POST", "%s/models/%s:predictLongRunning" % (b, m["model"]), {"instances": [inst], "parameters": params})
        name = d.get("name") or ""
        if not name or ".." in name or "://" in name:
            raise ProviderError("Google gave the video no id", 502)
        return {"api": api, "name": name}
    if api == "replicate":
        d = c.send("POST", "%s/models/%s/predictions" % (b, m["model"]), {"input": _replicate_input(c, b, m, prompt, ratio, seconds, refs)})
        if not re.match(r"^[A-Za-z0-9_-]+$", d.get("id") or ""):
            raise ProviderError("Replicate gave the video no id", 502)
        return {"api": api, "id": d["id"]}
    if api == "fal":
        return _fal_submit(c, b, m, prompt, ratio, seconds, refs)
    raise LpError("this lp can't call %s video models (%s); lp update" % (label(p), api))


def video_poll(m, job, have=None):
    """("making", progress) | ("done", ("url"|"keyed", u)) | ("failed", words)."""
    p = m["provider"]
    c, b = _Call(p, have), base(p)
    api = job.get("api")
    if api == "openai-video":
        d = c.send("GET", "%s/videos/%s" % (b, urllib.parse.quote(job["id"], safe="")))
        st = d.get("status")
        if st == "completed":
            return ("done", ("keyed", "%s/videos/%s/content" % (b, urllib.parse.quote(job["id"], safe=""))))
        if st in ("failed", "cancelled", "canceled"):
            return ("failed", _failed("OpenAI", (d.get("error") or {}).get("message"), c.key))
        return ("making", d.get("progress") or 0)
    if api == "veo":
        d = c.send("GET", "%s/%s" % (b, job["name"]))
        if d.get("done") is not True:
            return ("making", 0)
        if isinstance(d.get("error"), dict):
            return ("failed", _failed("Google", d["error"].get("message"), c.key))
        r = (d.get("response") or {}).get("generateVideoResponse") or {}
        u = ((((r.get("generatedSamples") or [{}])[0]).get("video")) or {}).get("uri")
        if u and _origin(u) == _origin(b):
            return ("done", ("keyed", u))
        if u:
            return ("failed", "Google gave the video at an address that is not Google's API, so your key was not sent there.")
        return ("failed", "Google made no video. Change the prompt and try again.")
    if api == "replicate":
        return _replicate_state(c, b, c.send("GET", "%s/predictions/%s" % (b, job["id"])))
    if api == "fal":
        return _fal_state(c, b, job)
    return ("failed", "this video was started by another version of lp")


def save(m, out, path, have=None, max_bytes=400 * 1024 * 1024):
    """Writes ("bytes", b) / ("url", u) / ("keyed", u) to path (via .part); returns the bytes written. A keyed address gets the key only
    on the provider's own host."""
    kind, x = out
    part = path + ".part"
    if kind == "bytes":
        data = x
    else:
        p = m["provider"]
        c = _Call(p, have)
        keyed = kind == "keyed" and _origin(x) == _origin(base(p))
        if not (x.startswith("https://") or x.startswith("http://127.0.0.1:") or keyed):
            raise ProviderError("the provider gave the file at an address lp does not fetch", 502)
        url = x
        for _ in range(6):
            req = urllib.request.Request(url, headers=dict(c.headers() if keyed else {}, **{"User-Agent": "lp-ownmedia"}))
            try:
                with _opener.open(req, timeout=330) as r:
                    data = r.read(max_bytes + 1)
                break
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location") if 300 <= e.code < 400 else None
                if not loc:
                    raise c.err(e.code, e.read())
                loc = urllib.parse.urljoin(url, loc)
                if not (loc.startswith("https://") or loc.startswith("http://127.0.0.1:")):
                    raise ProviderError("the file moved to an address lp does not follow", 502)
                keyed = keyed and _origin(loc) == _origin(base(p))
                url = loc
            except (urllib.error.URLError, OSError):
                raise ProviderError("no answer from %s while fetching the file" % label(p), 0, "network")
        else:
            raise ProviderError("too many redirects", 502)
        if len(data) > max_bytes:
            raise ProviderError("the file is bigger than lp keeps", 502)
    if not data:
        raise ProviderError("the file came back empty", 502)
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    with open(part, "wb") as f:
        f.write(data)
    os.replace(part, path)
    return len(data)


# ------------------------------------------------------------------ the whole thing
def _slug(prompt):
    s = re.sub(r"[^a-z0-9]+", "-", (prompt or "").lower()).strip("-")[:40].strip("-")
    return s or "untitled"


def out_path(out, kind, prompt, ext, folder=None):
    """-o as given, else <folder or .>/creative/images|videos/<time>-<words>.<ext> (where Creative Studio keeps its own)."""
    if out:
        return os.path.abspath(os.path.expanduser(out))
    d = os.path.join(os.path.abspath(folder or "."), "creative", "images" if kind == "image" else "videos")
    base_ = "%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), _slug(prompt))
    p, n = os.path.join(d, "%s.%s" % (base_, ext)), 2
    while os.path.exists(p):
        p, n = os.path.join(d, "%s-%d.%s" % (base_, n, ext)), n + 1
    return p


def _model(model_id, kind):
    m = find(model_id)
    if not m or m["kind"] != kind:
        ids = ", ".join(x["id"] for x in catalog()["models"] if x["kind"] == kind)
        raise LpError("no own %s model %r; models: %s" % (kind, model_id, ids))
    return m


def image(prompt, model, ratio=None, out=None, refs=None, folder=None, have=None):
    m = _model(model, "image")
    if ratio and m.get("ratios") and ratio not in m["ratios"]:
        raise LpError("%s takes the shapes %s" % (m["label"], ", ".join(m["ratios"])))
    res = make_image(m, prompt, ratio, refs, have)
    ext = _ext(res[1], "png") if res[0] == "bytes" else "png"
    path = out_path(out, "image", prompt, ext, folder)
    n = save(m, res, path, have)
    if not out and res[0] != "bytes":
        with open(path, "rb") as f:
            real = _ext(f.read(16), "png")
        if real != "png":
            new = path[:-3] + real
            os.replace(path, new)
            path = new
    return {"file": path, "bytes": n, "model": m["id"], "label": m["label"], "provider": m["provider"], "own_key": True, "credits": 0}


def video(prompt, model, seconds=None, ratio=None, out=None, refs=None, wait=True, timeout=3 * 3600, on_progress=None, folder=None, have=None):
    m = _model(model, "video")
    if ratio and m.get("ratios") and ratio not in m["ratios"]:
        raise LpError("%s takes the shapes %s" % (m["label"], ", ".join(m["ratios"])))
    job = video_start(m, prompt, seconds, ratio, refs, have)
    st = {"job": job, "model": m["id"], "label": m["label"], "provider": m["provider"], "seconds": seconds_for(m, seconds), "own_key": True,
          "credits": 0, "status": "making"}
    if not wait:
        return st
    t0, last, misses = time.time(), None, 0
    tick = float(os.environ.get("LP_OWN_TICK", 5))
    while time.time() - t0 < timeout:
        try:
            state, x = video_poll(m, job, have)
            misses = 0
        except ProviderError as e:
            if (e.status == 0 or e.status >= 500) and misses < 60:
                misses += 1
                time.sleep(tick)
                continue
            raise
        if on_progress and (state, x) != last:
            on_progress(state, x if state == "making" else None)
            last = (state, x)
        if state == "done":
            path = out_path(out, "video", prompt, "mp4", folder)
            n = save(m, x, path, have)
            return dict(st, file=path, bytes=n, status="completed")
        if state == "failed":
            raise ProviderError(x, 422, "byok_failed")
        time.sleep(tick)
    return dict(st, status="still making", hint="look in your %s account" % label(m["provider"]))


def chat_provider(have=None):
    have = keys() if have is None else have
    return next((p for p in ("openai", "google") if p in have), None)
