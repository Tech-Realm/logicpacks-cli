"""lpc.gen: pictures and video, the same as `lpc gen image|video`. Local-first: your own provider key pays (no LogicPacks account
needed); LogicPacks credits are used when you have no key for it and the LogicPacks API answers.

    img = lpc.gen.image("a lighthouse at dawn")              # Image: shows inline, .save("x.png"), .paid_by
    img = lpc.gen.image("logo, flat", pay="own", model="openai/gpt-image-1", out="logo.png")
    vid = lpc.gen.video("waves at dusk", seconds=5)           # Video: a player in Jupyter, .save("x.mp4")
    lpc.gen.how()                                             # who would pay for a picture and a video right now

Own keys (kept in this computer's vault, never sent to LogicPacks): OpenAI (OPENAI_API_KEY: pictures) and Replicate
(REPLICATE_API_TOKEN: pictures and video). Add one with lpc.keys.add_own("openai") or `lp keys own add replicate --media`.
model: "openai/<model>" or "replicate/<owner>/<model>" for own keys; any lpc.models("image") id for credits.
"""
import base64
import json
import time
import urllib.error
import urllib.request

from ._base import Error, Info, mocked
from . import _lpc

__all__ = ["image", "video", "how"]
OPENAI_IMAGE = "gpt-image-1"
REPLICATE_IMAGE = "black-forest-labs/flux-schnell"
REPLICATE_VIDEO = "minimax/video-01"
OWN_IMAGE = ("openai", "replicate")
OWN_VIDEO = ("replicate",)


def _own_have():
    """The own media providers whose key is on this computer: a subset of ("openai", "replicate")."""
    if mocked():
        from ._base import STATE
        return [p for p in ("openai", "replicate") if p in ((STATE.get("mock_ai") and STATE["mock_ai"].own) or {})]
    try:
        from lp import ownproviders as op
        have = op.local_keys()
        return [p for p in ("openai", "replicate") if op.PROVIDERS[p]["vault"] in have]
    except Exception:
        return []


def _pick(kind, pay, model):
    """("own", provider, model) or ("credits", None, model)."""
    pay = (pay or "auto").lower()
    if pay not in ("auto", "own", "credits"):
        raise Error('pay is "auto", "own" (your key) or "credits" (LogicPacks credits)')
    want = None
    if model and "/" in str(model) and str(model).split("/", 1)[0] in ("openai", "replicate"):
        want, model = str(model).split("/", 1)
        pay = "own" if pay == "auto" else pay
    ok = OWN_IMAGE if kind == "image" else OWN_VIDEO
    have = [p for p in _own_have() if p in ok]
    if model and not want and pay == "auto" and _lpc.credits_on(kind):
        return "credits", None, model          # a LogicPacks model id (lpc.models("image")): credits
    if pay == "auto" and not want:
        r, why = _lpc.route(kind)              # the account contract decides own vs credits when it is here
        if r == "credits":
            return "credits", None, model
        if r == "none" and not have:
            raise Error("%s Nothing was made." % (why or "Nothing can pay for this %s." % kind))
    if pay in ("auto", "own"):
        if want:
            if want not in have:
                raise Error("no %s key on this computer for %s (lpc.keys.add_own(%r))" % (want, kind, want))
            return "own", want, model
        if have:
            return "own", have[0], model
        if pay == "own":
            raise Error("no own key for %s on this computer: add %s (lpc.keys.add_own(...)). Nothing was made." % (
                kind, " or ".join(ok)))
    if _lpc.credits_on(kind):
        return "credits", None, model
    if pay == "credits":
        raise Error("LogicPacks credits need the LogicPacks API and a sign-in (lpc.login()); %s. Nothing was made." % (
            "it does not answer right now" if not _lpc.api_up() else "this computer is not signed in"))
    raise Error("Nothing can pay for this %s: add your own key (%s: lpc.keys.add_own(%r)), or sign in to use LogicPacks credits when "
                "the LogicPacks API answers. Nothing was made." % (kind, " or ".join(ok), ok[0]))


def how():
    """Who pays for a picture and for a video right now, and why. Makes nothing."""
    out = Info(api="answers" if _lpc.api_up() else "does not answer", signed_in=_lpc.signed_in(), own_keys=_own_have() or "none")
    for kind in ("image", "video"):
        try:
            r, prov, _ = _pick(kind, "auto", None)
            out[kind] = "your %s key" % prov if r == "own" else "LogicPacks credits"
        except Error:
            out[kind] = "nothing yet: add %s (lpc.keys.add_own) or sign in for credits" % " or ".join(OWN_IMAGE if kind == "image" else OWN_VIDEO)
    return out


def _save(obj, out, paid_by):
    obj.paid_by = paid_by
    if out:
        obj.save(out)
    return obj


def image(prompt, model=None, size=None, out=None, pay="auto", dry_run=False):
    """Make one picture. pay "auto": your own key if one is on this computer (OpenAI, Replicate), else LogicPacks credits when the API
    answers. out: also save it there. dry_run=True: who would pay and the price when known; nothing is made. Returns an Image."""
    from ._ai import Image
    f = _lpc.impl("gen", "image")
    if f and not dry_run:
        d = f(prompt, model=model, size=size, out=out)
        data = d.get("data")
        if data is None and d.get("path"):
            with open(d["path"], "rb") as fh:
                data = fh.read()
        return _save(Image(data, prompt, d.get("model"), None, d.get("charged_usd")), None, d.get("paid_by") or "?")
    route, prov, model = _pick("image", pay, model)
    if dry_run:
        if route == "credits":
            from ._ai import image as credit_image
            return Info(credit_image(prompt, model=model, size=size, dry_run=True), paid_by="LogicPacks credits")
        return Info(paid_by="your %s key" % prov, model=model or (OPENAI_IMAGE if prov == "openai" else REPLICATE_IMAGE),
                    price="your provider's own price (not LogicPacks credits)")
    if route == "credits":
        from ._ai import image as credit_image
        return _save(credit_image(prompt, model=model, size=size), out, "LogicPacks credits")
    if mocked():
        from lp import aimock
        return _save(Image(aimock.png(96, 64, len(prompt)), prompt, "%s/%s (mock)" % (prov, model or "default"), None, 0.0), out,
                     "your %s key (mock)" % prov)
    if prov == "openai":
        data, m = _openai_image(prompt, model or OPENAI_IMAGE, size)
    else:
        data, m = _replicate("image", prompt, model or REPLICATE_IMAGE, {"aspect_ratio": "1:1"} if not size else {"size": size})
    return _save(Image(data, prompt, m, None, 0.0), out, "your %s key" % prov)


def video(prompt, seconds=None, model=None, out=None, pay="auto", dry_run=False, first_image=None):
    """Make a short video. pay "auto": your own Replicate key if it is on this computer, else LogicPacks credits when the API answers.
    Returns a Video (a player in Jupyter); out: also save it there. dry_run=True: who would pay; nothing is made."""
    from ._ai import Video
    f = _lpc.impl("gen", "video")
    if f and not dry_run:
        d = f(prompt, model=model, seconds=seconds, out=out)
        data = d.get("data")
        if data is None and d.get("path"):
            with open(d["path"], "rb") as fh:
                data = fh.read()
        return _save(Video(data, prompt, d.get("model"), d.get("id"), d.get("charged_usd")), None, d.get("paid_by") or "?")
    route, prov, model = _pick("video", pay, model)
    if dry_run:
        if route == "credits":
            from ._ai import video as credit_video
            return Info(credit_video(prompt, seconds=seconds, model=model, dry_run=True), paid_by="LogicPacks credits")
        return Info(paid_by="your %s key" % prov, model=model or REPLICATE_VIDEO, price="your provider's own price (not LogicPacks credits)")
    if route == "credits":
        from ._ai import video as credit_video
        return _save(credit_video(prompt, seconds=seconds, model=model, first_image=first_image), out, "LogicPacks credits")
    if mocked():
        from lp import aimock
        return _save(Video(aimock.MP4, prompt, "%s/%s (mock)" % (prov, model or REPLICATE_VIDEO), None, 0.0), out, "your %s key (mock)" % prov)
    inp = {}
    if seconds:
        inp["duration"] = int(seconds)
    data, m = _replicate("video", prompt, model or REPLICATE_VIDEO, inp, timeout=900)
    return _save(Video(data, prompt, m, None, 0.0), out, "your %s key" % prov)


# ------------------------------------------------------------------ own-key calls (straight from this computer to the provider)
def _key(provider):
    from lp import ownproviders as op
    return op._key(op.PROVIDERS[provider]["vault"])


def _openai_image(prompt, model, size):
    from lp import ownproviders as op
    key = _key("openai")
    body = {"model": model, "prompt": prompt, "n": 1, "size": size if size and "x" in str(size) else "1024x1024"}
    with op._req("POST", op.PROVIDERS["openai"]["base"], "/images/generations", "bearer", key, body, timeout=300) as r:
        d = json.loads(r.read() or b"{}")
    row = (d.get("data") or [{}])[0]
    if row.get("b64_json"):
        return base64.b64decode(row["b64_json"]), "openai/" + model
    if row.get("url"):
        return _fetch(row["url"]), "openai/" + model
    raise Error("OpenAI gave no picture")


def _fetch(url, timeout=300):
    req = urllib.request.Request(url, headers={"User-Agent": "logicpacks-sdk"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except (urllib.error.URLError, OSError) as e:
        raise Error("could not download the result: %s" % getattr(e, "reason", e)) from None


def _replicate(kind, prompt, model, extra, timeout=300):
    """Run a Replicate model with your token: POST /models/<owner>/<name>/predictions, wait, download the output."""
    from lp import ownproviders as op
    key = _key("replicate")
    base = op.PROVIDERS["replicate"]["base"]
    if model.count("/") != 1:
        raise Error("a Replicate model is owner/name, e.g. %s" % (REPLICATE_IMAGE if kind == "image" else REPLICATE_VIDEO))
    body = {"input": dict(extra or {}, prompt=prompt)}
    with op._req("POST", base, "/models/%s/predictions" % model, "bearer", key, body, timeout=120) as r:
        d = json.loads(r.read() or b"{}")
    t0 = time.time()
    while d.get("status") not in ("succeeded", "failed", "canceled"):
        if time.time() - t0 > timeout:
            raise Error("Replicate is still making it (prediction %s); nothing more was charged here" % d.get("id"))
        time.sleep(2)
        with op._req("GET", base, "/predictions/%s" % d.get("id"), "bearer", key, timeout=60) as r:
            d = json.loads(r.read() or b"{}")
    if d.get("status") != "succeeded":
        raise Error("Replicate: %s" % op._redact(str(d.get("error") or d.get("status"))[:300], key))
    outp = d.get("output")
    url = outp[0] if isinstance(outp, list) and outp else outp
    if not isinstance(url, str) or not url.startswith("https://"):
        raise Error("Replicate gave no file")
    return _fetch(url), "replicate/" + model
