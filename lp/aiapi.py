"""AI on the LogicPacks gateway without printing: chat, models, pictures, video, uploads, price estimates.

One core for `lp ask / lp chat / lp image / lp video / lp models` and for the Python SDK (`import logicpacks as lpc`). Nothing here prints,
prompts or reads stdin; errors are LpError (or agent.Allowance when there is no allowance), with a sentence ready to show.

The key is the one `lp agent` uses (agent.Gateway.resolve): LOGICPACKS_API_KEY, else this workspace's own key, else `lp login`'s.
Model names may be ids or the gateway's own labels ("Smarter", "Default"), matched case-insensitively at call time: which model
answers behind a label is the server's business and changes there, so nothing here pins it.
"""
import base64
import json
import mimetypes
import os
import re
import sys
import time
import urllib.parse
import urllib.request

from .util import LpError

DEFAULT_CHAT = None      # none named: default_chat(), a model this account can use
CHAT_PREFER = ("smarter", "default")     # the SDK's order; lp ask / lp chat pass ("default", "smarter")
VIDEO_FINAL = ("completed", "failed", "cancelled", "canceled", "expired")
MAX_INLINE = 20 * 1024 * 1024          # a picture sent inside a chat message
_gw = None
_models = {"at": 0, "rows": None, "key": None}
MODELS_TTL = 60


# ------------------------------------------------------------------ the connection
def gateway(fresh=False):
    """The shared agent.Gateway (key resolved on first use, never printed)."""
    global _gw
    if _gw is None or fresh:
        from .agent import Gateway
        _gw = Gateway(opener=_opener)
    return _gw


_opener = None


def use_opener(opener, key=None, base=None):
    """Send every call through `opener` (urllib's urlopen signature). The SDK's mock mode and tests use this; None goes back to the network."""
    global _opener, _gw
    _opener, _gw = opener, None
    _models.update(at=0, rows=None)
    if opener is not None:
        g = gateway()
        g.key, g.base = key or "lpk_mock", (base or "https://mock.logicpacks.invalid/ai/v1")


def _call(method, path, body=None, stream=False, timeout=300):
    """(parsed JSON or the raw response when stream, response headers)."""
    r = gateway()._req(method, path, body, stream=stream, timeout=timeout)
    if stream:
        return r, getattr(r, "headers", {}) or {}
    with r:
        raw = r.read()
        h = getattr(r, "headers", {}) or {}
    try:
        return json.loads(raw.decode() or "{}"), h
    except ValueError:
        raise LpError("the AI gateway answered something that is not JSON")


def _charged(h):
    try:
        return float(h.get("X-LP-Charged-USD")) if h.get("X-LP-Charged-USD") is not None else None
    except (TypeError, ValueError):
        return None


def check():
    """Is the key valid, what can it use, what is left (the gateway's /check, a free GET)."""
    return gateway().check()


# ------------------------------------------------------------------ models
def models(kind=None, refresh=False):
    """The models this key may use now: [{id, label, kind, vision, unit, price_usd, payg_usd, own_key, default_resolution, available}].
    kind: "chat" | "image" | "video" | "embedding" | None (all). Own-key models say own_key=<provider> and cost no credits."""
    g = gateway()
    if refresh or _models["rows"] is None or time.time() - _models["at"] > MODELS_TTL or _models["key"] != id(g):
        d, _ = _call("GET", "/models", timeout=30)
        rows = []
        for m in d.get("data") or []:
            p = str(m.get("provider") or "")
            rows.append({"id": m.get("id"), "label": m.get("label") or "", "kind": m.get("kind") or "chat", "vision": bool(m.get("vision")),
                         "unit": m.get("unit"), "price_usd": m.get("price_usd") or {}, "payg_usd": m.get("payg_usd"),
                         "own_key": p[4:] if p.startswith("own:") else None, "pack_key": p[5:] if p.startswith("pack:") else None,
                         "default_resolution": m.get("default_resolution"), "available": m.get("available", True) is not False,
                         "left_pct": m.get("left_pct"), "note": m.get("unavailable_reason"),
                         "priority": bool(m.get("priority"))})
        _models.update(at=time.time(), rows=rows, key=id(g), why={k: v for k, v in d.items() if k not in ("object", "data")})
    rows = _models["rows"]
    return [dict(r) for r in rows if kind is None or r["kind"] == kind]


def why_locked():
    """What the gateway said beside the list (plan needed, a part closed, pay-as-you-go state). {} when nothing."""
    if _models["rows"] is None:
        models()
    return dict(_models.get("why") or {})


def resolve(name, kind="chat"):
    """A model id from an id or a label ("smarter", "Default"); None picks the first usable one of that kind."""
    rows = [m for m in models(kind) if m["available"]]
    if not rows:
        w = why_locked()
        closed = (w.get("closed") or {}).get("media" if kind in ("image", "video") else "coding") or {}
        raise LpError(closed.get("message") or ("No %s models are open for this key%s." % (
            kind, ": " + w["upgrade_url"] if w.get("upgrade_url") else "")))
    if name is None or kind == "chat" and str(name).strip().lower() == "auto":
        return _cheapest(rows, kind)["id"] if kind in ("image", "video") else default_chat()
    n = str(name).strip().lower()
    for m in rows:
        if str(m["id"]).lower() == n:
            return m["id"]
    for m in rows:
        if m["label"].lower() == n or m["label"].lower().split(" (")[0] == n:
            return m["id"]
    for m in models(kind):
        if str(m["id"]).lower() == n or m["label"].lower() == n:
            raise LpError("%s is not available right now%s" % (name, ": " + m["note"] if m.get("note") else "."))
    raise LpError("No %s model called %r for this key. Choose one of: %s" % (kind, name, ", ".join(
        sorted({m["label"] or m["id"] for m in rows}))))


def default_chat(prefer=CHAT_PREFER):
    """The chat model used when none is named: the first of prefer (labels or ids) this account can use, else the first chat model
    it can use (agent.Gateway.default_model reads /models and /check: /models alone lists Default and Smarter to accounts that get
    403 no_plan on them, and Priority models to accounts without them)."""
    g = gateway()
    if time.time() - getattr(g, "_lp_read_at", 0) > MODELS_TTL:
        g.forget()
        g._lp_read_at = time.time()
    return g.default_model(prefer)


def model_row(model_id):
    for m in models():
        if m["id"] == model_id:
            return m
    return None


def _cheapest(rows, kind):
    def low(m):
        p = list(_tiers(m).values()) if kind in ("image", "video") and _nums(m.get("price_usd")) else \
            [v for v in _price_table(m)[0].values() if isinstance(v, (int, float))]
        return (0 if m.get("own_key") else 1, min(p) if p else 9e9)
    return sorted(rows, key=low)[0]


# ------------------------------------------------------------------ prices (estimates; the gateway's own price list)
def _nums(t):
    return {k: v for k, v in (t or {}).items() if isinstance(v, (int, float))}


REFUSED_TTL = 86400


def _refused_path():
    from . import util
    return os.path.join(util.home(), "ai-refused.json")


def refused_tiers():
    """{"model|tier": time} the provider refused lately (not charged); "smallest" skips them for a day."""
    try:
        with open(_refused_path(), encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if isinstance(v, (int, float)) and v > time.time() - REFUSED_TTL}
    except (OSError, ValueError):
        return {}


def _mark_refused(mid, tier):
    d = refused_tiers()
    d["%s|%s" % (mid, tier)] = time.time()
    try:
        from . import util
        util.write_private(_refused_path(), json.dumps(d))
    except Exception:       # only a hint for next time
        pass


def _tiers(m):
    """The resolutions a media model takes, with their list price, minus the ones the provider refused lately."""
    bad = refused_tiers()
    return {k: v for k, v in _nums(m.get("price_usd")).items() if "%s|%s" % (m["id"], k) not in bad}


def _price_table(m):
    """(table, is_own). The model's own price list (its keys are the resolutions the gateway takes); the pay-as-you-go list only when
    there is no other (Default and Smarter): pay-as-you-go media tiers have names of their own ("low", "0.5k") that are no resolution."""
    if m.get("own_key") or m.get("pack_key"):
        return {}, True
    return (m.get("price_usd") if _nums(m.get("price_usd")) else m.get("payg_usd") or {}), False


def est_tokens(messages):
    """A rough token count (4 characters a token; a picture about 1,000)."""
    n = 0
    for x in messages:
        c = x.get("content")
        if isinstance(c, str):
            n += len(c) // 4 + 4
        elif isinstance(c, list):
            for p in c:
                n += 1000 if p.get("type") == "image_url" else len(str(p.get("text") or "")) // 4 + 4
    return n


def chat_price(messages, model=DEFAULT_CHAT, max_tokens=1000):
    """{model, tokens_in, tokens_out_max, usd_max, note}: the most one answer could cost at list price. Plan models are billed as plan usage."""
    mid = resolve(model, "chat")
    m = model_row(mid) or {}
    t, own = _price_table(m)
    tin = est_tokens(to_messages(messages))
    out = {"model": mid, "label": m.get("label") or mid, "tokens_in": tin, "tokens_out_max": max_tokens}
    if own:
        out.update(usd_max=0.0, note="runs on your own key: no LogicPacks credits")
    elif isinstance(t.get("in"), (int, float)) and isinstance(t.get("out"), (int, float)):
        out.update(usd_max=round((tin * t["in"] + max_tokens * t["out"]) / 1e6, 6), note="list price per 1M tokens: in %s, out %s" % (t["in"], t["out"]))
    else:
        out.update(usd_max=None, note="covered by your plan's usage" + (" (%s%% left)" % m["left_pct"] if m.get("left_pct") is not None else ""))
    return out


def smallest(model_id):
    """The cheapest resolution a media model lists (its price tiers), or None."""
    m = model_row(model_id) or {}
    t = _tiers(m) if m else {}
    return min(t, key=lambda k: (t[k], k)) if t else m.get("default_resolution")


def media_price(kind, model=None, size=None, seconds=None, n=1):
    """{model, resolution, unit, each_usd, usd, n}: what n pictures (or one video of `seconds`) cost at list price; 0 on your own key.
    size "smallest": the cheapest resolution the model lists."""
    mid = resolve(model, kind)
    m = model_row(mid) or {}
    t, own = _price_table(m)
    tiers = {k: v for k, v in t.items() if isinstance(v, (int, float))}
    if size == "smallest":
        size = smallest(mid)
    res = size if size in tiers else (m.get("default_resolution") if m.get("default_resolution") in tiers else (min(tiers, key=tiers.get) if tiers else None))
    each = 0.0 if own else tiers.get(res)
    units = (seconds or 5) if (m.get("unit") == "second" or t.get("per") == "second") else 1
    usd = None if each is None else round(each * units * n, 6)
    return {"model": mid, "label": m.get("label") or mid, "resolution": res, "unit": m.get("unit"), "each_usd": each, "n": n,
            "seconds": seconds if units != 1 or kind == "video" else None, "usd": usd, "own_key": m.get("own_key")}


# ------------------------------------------------------------------ messages, pictures and files
def to_messages(x, system=None):
    """A prompt string, one message dict, or a list of them -> a list of OpenAI-format messages."""
    if isinstance(x, str):
        msgs = [{"role": "user", "content": x}]
    elif isinstance(x, dict):
        msgs = [x]
    else:
        msgs = [dict(m) for m in x]
    if system and not any(m.get("role") == "system" for m in msgs):
        msgs.insert(0, {"role": "system", "content": system})
    return msgs


def _is_url(s):
    return isinstance(s, str) and re.match(r"^https?://", s) is not None


def image_part(src, detail=None):
    """A chat content part for a picture: a path, an http(s) URL, raw bytes, a data: URL or a PIL image."""
    if _is_url(src) or (isinstance(src, str) and src.startswith("data:image/")):
        url = src
    else:
        data, mime = image_bytes(src)
        url = "data:%s;base64,%s" % (mime, base64.b64encode(data).decode())
    p = {"type": "image_url", "image_url": {"url": url}}
    if detail:
        p["image_url"]["detail"] = detail
    return p


def image_bytes(src):
    """(bytes, mime) of a path, bytes or a PIL image (PNG)."""
    if hasattr(src, "save") and hasattr(src, "size"):      # PIL.Image
        import io
        b = io.BytesIO()
        src.save(b, format="PNG")
        return b.getvalue(), "image/png"
    if isinstance(src, (bytes, bytearray)):
        data = bytes(src)
    else:
        p = os.path.expanduser(str(src))
        if not os.path.isfile(p):
            raise LpError("no such picture: %s" % src)
        if os.path.getsize(p) > MAX_INLINE:
            raise LpError("%s is bigger than 20 MB" % src)
        with open(p, "rb") as f:
            data = f.read()
    return data, sniff(data) or "image/png"


def sniff(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[4:8] == b"ftyp":
        return "video/mp4"
    if b[:4] == b"%PDF":
        return "application/pdf"
    return None


IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def is_binary(path, probe=8192):
    """True for a program, an archive or other non-text file: a NUL byte, or more than 2% of the first bytes not UTF-8."""
    with open(path, "rb") as f:
        b = f.read(probe)
    if b"\x00" in b:
        return True
    t = b.decode("utf-8", errors="replace")
    if len(b) == probe:              # a character cut at the end of the probe is no sign of anything
        t = t[:-1]
    return bool(t) and t.count("\ufffd") > max(2, len(t) // 50)


def file_part(path, max_chars=60000):
    """A text part for a document: PDF text (needs the pypdf package), or a text file. Pictures go through image_part."""
    p = os.path.expanduser(str(path))
    if not os.path.isfile(p):
        raise LpError("no such file: %s" % path)
    name = os.path.basename(p)
    with open(p, "rb") as f:
        head = f.read(8)
    if head[:4] == b"%PDF":
        try:
            import pypdf
        except ImportError:
            raise LpError("reading a PDF needs the pypdf package: pip install pypdf")
        r = pypdf.PdfReader(p)
        text = "\n\n".join("[page %d]\n%s" % (i + 1, (pg.extract_text() or "").strip()) for i, pg in enumerate(r.pages))
    else:
        if is_binary(p):                 # r3-cli-ask-binary-file-upload: refused before anything is sent or charged
            raise LpError("%s is not a text file, a PDF or a picture, so it was not sent (nothing was charged). Ask about it in words, "
                          "or send its text (for example: strings %s | head -200 | lp ask \"...\")" % (path, json.dumps(str(path))))
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    cut = len(text) > max_chars
    if cut:                      # the person is told too, not only the model
        sys.stderr.write("lp: %s is %d characters; only the first %d were sent\n" % (name, len(text), max_chars))
    return {"type": "text", "text": "<file name=%s%s>\n%s\n</file>" % (json.dumps(name), " cut=\"first %d chars\"" % max_chars if cut else "",
                                                                    text[:max_chars])}


def part(x):
    """Any one thing in a message: text, a picture (path, URL, bytes, PIL) or a document path (PDF, text)."""
    if isinstance(x, dict) and x.get("type"):
        return x
    if hasattr(x, "save") and hasattr(x, "size") or isinstance(x, (bytes, bytearray)):
        return image_part(x)
    if hasattr(x, "_lp_image_part"):
        return x._lp_image_part()
    s = str(x) if isinstance(x, os.PathLike) else x
    if isinstance(s, str):
        if _is_url(s) or s.startswith("data:image/"):
            return image_part(s) if _is_url(s) and not re.search(r"\.(pdf|txt|md|csv|json)(\?|$)", s, re.I) or s.startswith("data:") else {
                "type": "text", "text": s}
        if os.path.isfile(os.path.expanduser(s)):
            with open(os.path.expanduser(s), "rb") as f:
                head = f.read(16)
            return image_part(s) if s.lower().endswith(IMAGE_EXT) or sniff(head) in ("image/png", "image/jpeg", "image/webp", "image/gif") \
                else file_part(s)
        return {"type": "text", "text": s}
    raise LpError("cannot put %s into a message" % type(x).__name__)


def user(*items):
    """One user message from text, pictures and files: user("What is in this?", "cat.png")."""
    parts = [part(x) for x in items]
    if len(parts) == 1 and parts[0]["type"] == "text":
        return {"role": "user", "content": parts[0]["text"]}
    return {"role": "user", "content": parts}


# ------------------------------------------------------------------ chat
def chat(messages, model=DEFAULT_CHAT, on_text=None, tools=None, fallback=None, prefer=CHAT_PREFER, **opts):
    """One completion. on_text(chunk) streams the answer. Returns {message, usage, model, charged_usd, note}.
    model None (or "auto"): default_chat(prefer). When the gateway refuses the model for this account (no $1 plan, a Priority model,
    a model off for this key: agent.ModelRefused), a default one (fallback, by default when no model was named; also a saved setting)
    moves on to the next usable model and note says so; a named one raises ModelRefused with a sentence naming the usable ones.
    opts: any OpenAI chat field the gateway passes on (temperature, max_tokens, tool_choice, response_format, ...)."""
    from .agent import ModelRefused
    auto = (model is None or str(model).strip().lower() == "auto") if fallback is None else bool(fallback)
    mid = default_chat(prefer) if model is None or str(model).strip().lower() == "auto" else resolve(model, "chat")
    body = dict(opts, messages=to_messages(messages))
    if tools:
        body["tools"] = tools
    body = {k: v for k, v in body.items() if v is not None}
    g = gateway()
    tried, notes = set(), []
    while True:
        body["model"] = mid
        try:
            if on_text:
                body["stream"] = True
                body.setdefault("stream_options", {"include_usage": True})
                r, h = _call("POST", "/chat/completions", body, stream=True)
                with r:
                    msg, usage = g._read_stream(r, on_text)
            else:
                body["stream"] = False
                d, h = _call("POST", "/chat/completions", body)
                msg = (d.get("choices") or [{}])[0].get("message") or {}
                usage = d.get("usage") or {}
            break
        except ModelRefused as e:       # an HTTP refusal: nothing was streamed yet
            alt, text = g.next_usable(e, mid, tried, auto)
            if not alt:
                raise ModelRefused(text, e.code, e.status, mid)
            notes.append(text)
            mid = alt
    return {"message": msg, "usage": usage, "model": mid, "charged_usd": _charged(h), "note": " ".join(notes) or None}


# ------------------------------------------------------------------ uploads (reference files for pictures and video)
def upload(src, mime=None):
    """Put a local picture or clip where the provider can fetch it (a few hours). Returns its https URL. Nothing is charged."""
    if _is_url(src):
        return src
    if isinstance(src, (bytes, bytearray)) or hasattr(src, "save"):
        data, mime = image_bytes(src)
    else:
        p = os.path.expanduser(str(src))
        with open(p, "rb") as f:
            data = f.read()
        mime = mime or sniff(data) or mimetypes.guess_type(p)[0]
    if not mime:
        raise LpError("unknown file type: PNG, JPEG, WebP, MP4, MOV or WebM")
    d, _ = _call("POST", "/uploads", {"type": mime, "bytes": len(data)}, timeout=60)
    step = int(d.get("part_max") or 1500000)
    for off in range(0, len(data), step):
        g = gateway()
        req = urllib.request.Request("%s/uploads/%s?offset=%d" % (g.base, d["id"], off), data=data[off:off + step], method="PUT",
                                     headers={"Authorization": "Bearer " + g.key, "Content-Type": "application/octet-stream"})
        with (g.opener or urllib.request.urlopen)(req, timeout=120) as r:
            r.read()
    done, _ = _call("POST", "/uploads/%s/done" % d["id"], {}, timeout=60)
    return done["url"]


# ------------------------------------------------------------------ pictures
def image(prompt, model=None, size=None, ref=None, idempotency_key=None, **opts):
    """One picture. size: a resolution the model lists ("1K", "2K", ...) or WxH where the model takes it. ref: a picture to start from
    (path, URL, bytes, PIL). Returns {model, url, b64_json, revised_prompt, charged_usd}."""
    cheapest = size == "smallest"
    refs = [upload(r) for r in (ref if isinstance(ref, (list, tuple)) else [ref])] if ref is not None else None
    for attempt in range(4 if cheapest else 1):
        mid = resolve(model, "image")
        body = dict(opts, model=mid, prompt=prompt)
        if cheapest:
            size = smallest(mid)
        if size:
            body["size" if re.match(r"^\d+x\d+$", str(size)) else "resolution"] = size     # a tier the model lists ("web", "1K") is a resolution
        if refs:
            body["image"] = refs
        body["idempotency_key"] = (idempotency_key or "sdk-" + os.urandom(12).hex()) if attempt == 0 else "sdk-" + os.urandom(12).hex()
        try:
            d, h = _image_call(body)
            break
        except LpError as e:
            # "smallest": a tier the provider refuses (not charged) is remembered and the next cheapest is tried
            if not cheapest or "refused these settings" not in str(e) or attempt == 3:
                raise
            _mark_refused(mid, size)
    x = (d.get("data") or [{}])[0]
    return {"model": mid, "url": x.get("url"), "b64_json": x.get("b64_json"), "revised_prompt": x.get("revised_prompt"),
            "charged_usd": _charged(h), "idempotency_key": body["idempotency_key"]}


def _image_call(body):
    for _ in range(40):          # 503 gateway_still_making: ask again with the same key; it never makes a second picture
        try:
            return _call("POST", "/images/generations", body, timeout=200)
        except LpError as e:
            if "still" not in str(e).lower():
                raise
            time.sleep(5)
    raise LpError("the picture is still being made; ask again later with idempotency_key=%r (it is not charged twice)" % body["idempotency_key"])


def fetch(url, timeout=120):
    """The bytes behind a result URL: the gateway's own (with the key) or a provider's public one."""
    g = gateway()
    g.resolve()
    headers = {"User-Agent": "logicpacks-sdk"}
    u, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(g.base)
    if (u.scheme, u.netloc) == (b.scheme, b.netloc):      # the key goes only to the gateway's own host, never a look-alike
        headers["Authorization"] = "Bearer " + g.key
    req = urllib.request.Request(url, headers=headers)
    with (g.opener or urllib.request.urlopen)(req, timeout=timeout) as r:
        return r.read()


# ------------------------------------------------------------------ video
def video_start(prompt, model=None, seconds=None, resolution=None, ratio=None, first_image=None, idempotency_key=None, **opts):
    """Start a video. Returns the gateway's job {id, status, model, ...}; poll video_state(id)."""
    mid = resolve(model, "video")
    body = dict(opts, model=mid, prompt=prompt)
    if resolution == "smallest":
        resolution = smallest(mid)
    for k, v in (("seconds", seconds), ("resolution", resolution), ("ratio", ratio)):
        if v is not None:
            body[k] = v
    if first_image is not None:
        body["first_image_url"] = upload(first_image)
    body["idempotency_key"] = idempotency_key or "sdk-" + os.urandom(12).hex()
    d, h = _call("POST", "/videos", body, timeout=120)
    d = dict(d)
    d.setdefault("model", mid)
    d["charged_usd"] = _charged(h)
    d["idempotency_key"] = body["idempotency_key"]
    return d


def video_state(vid):
    """{id, status, progress?, content_url?, error?}. status ends in one of VIDEO_FINAL."""
    if not re.match(r"^[A-Za-z0-9_.:-]{4,120}$", str(vid)) or ".." in str(vid):
        raise LpError("that is not a video id")
    d, _ = _call("GET", "/videos/%s" % urllib.parse.quote(vid, safe=""), timeout=60)
    return d


def video_content(vid):
    """The finished video's bytes (MP4)."""
    if not re.match(r"^[A-Za-z0-9_.:-]{4,120}$", str(vid)) or ".." in str(vid):
        raise LpError("that is not a video id")
    r = gateway()._req("GET", "/videos/%s/content" % urllib.parse.quote(vid, safe=""), timeout=300)
    with r:
        return r.read()


def videos(limit=20):
    """Your recent video jobs."""
    d, _ = _call("GET", "/videos?limit=%d" % int(limit), timeout=30)
    return d.get("data") or []


def is_final(state):
    return str((state or {}).get("status")) in VIDEO_FINAL
