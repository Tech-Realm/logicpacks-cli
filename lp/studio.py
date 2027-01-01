"""`lp image` and `lp video`: Creative Studio from the terminal. Same models, prices and credits as Creative Studio on the web
(the gateway's /v1/models decides what is on and what it costs; 1 credit = 0.01 of what the gateway charges, Studio's own rule).

    lp image "a red fox in snow"                       the cheapest image model, saved as ./image-<time>.png
    lp image "logo, flat" --model gpt-image-2-MF --size 2K --ratio 1:1 -o logo.png
    lp video "waves at dusk" --seconds 4 -o waves.mp4  the cheapest video model; waits, then saves it
    lp image|video ... --dry-run                       the price in credits; nothing is made or charged
    lp image --models | lp video --models              the models with their credits

Print-free functions for the agent, the MCP server, the TUI and the SDK: media_models(kind), estimate(...), image(...),
video(...), video_status(id), video_save(id, path).

Own keys (lpc, 31 Dec): models "own:<provider>/<model>" run straight from this computer on your own OpenAI, Google, Replicate or
fal key (lp/ownmedia.py), never on credits. They are listed after the gateway's, and they still work when the LogicPacks API does
not answer or you are not signed in.
"""
import base64
import json
import os
import sys
import time

from .util import LpError

CREDIT_USD = 0.01
_CATALOG = None


def catalog():
    """Labels and shapes per model, the same file Creative Studio uses (lp/studio_models.json)."""
    global _CATALOG
    if _CATALOG is None:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "studio_models.json"), encoding="utf-8") as f:
                _CATALOG = json.load(f)
        except (OSError, ValueError):
            _CATALOG = {"models": {}}
    return _CATALOG


def _ai():
    from . import aiapi   # the shared, print-free gateway client (also the SDK's)
    return aiapi


def _credits(usd):
    return round(float(usd) / CREDIT_USD, 3)


def merge(data):
    """The gateway's image and video models as Studio shows them: cheapest first per kind (the first one is the default)."""
    cat = catalog()
    out = []
    for m in data:
        kind = m.get("kind")
        if kind not in ("image", "video"):
            continue
        c = cat.get("models", {}).get(m["id"]) or cat.get("%s_default" % kind) or {}
        own = bool(m.get("own_key")) or str(m.get("provider") or "").startswith("own:")
        prices = {}
        for r, v in (m.get("price_usd") or {}).items():
            if isinstance(v, (int, float)):
                prices[r] = _credits(v)
        pg = m.get("payg_usd") if isinstance(m.get("payg_usd"), dict) else None
        res = sorted(prices, key=lambda r: (prices[r], r))
        out.append({"id": m["id"], "kind": kind, "label": c.get("label") or m["id"], "note": c.get("note"),
                    "per": "second" if m.get("unit") == "second" else "each", "credits": prices, "resolutions": res,
                    "payg_credits": {r: _credits(v) for r, v in pg.items() if isinstance(v, (int, float))} if pg else None,
                    "default_resolution": m.get("default_resolution") or (res[0] if res else None),
                    "seconds": c.get("seconds"), "ratios": c.get("ratios"), "own": own,
                    "available": m.get("available", True) is not False,
                    "off": m.get("unavailable_reason") if m.get("available") is False else None})

    def key(x):
        p = x["credits"].get(x["default_resolution"] or "")
        return (x["kind"], not x["available"], p if p is not None else 1e9)
    out.sort(key=key)
    return out


def media_models(kind=None):
    """The gateway's image/video models (when signed in and it answers), then your own-key ones (lp/ownmedia.py)."""
    err = None
    try:
        ms = merge(_ai().models(kind))
    except (LpError, OSError) as e:
        ms, err = [], e
    try:
        from . import ownmedia
        own = ownmedia.models(kind)
    except Exception:
        own = []
    ms = [m for m in ms if kind in (None, m["kind"])] + own
    if not ms and err is not None:
        raise err if isinstance(err, LpError) else LpError("the AI gateway did not answer, and there is no own image or video key on this computer")
    return ms


def media_off():
    """The key's own reason when it has images and video switched off (the text `lp ai check` gives), else None."""
    try:
        from . import credits
        tok = credits.ai_key_or_none()
        if not tok:
            return None
        return (credits.key_off(credits.call("GET", "/v1/check", token=tok, timeout=15)).get("media") or {}).get("message")
    except Exception:
        return None


def pick(models, kind, model=None):
    ms = [m for m in models if m["kind"] == kind]
    if not ms:
        raise LpError(media_off() or "no %s models are open for your account right now (lp %s --models)" % (kind, kind))
    if model:
        m = next((x for x in ms if x["id"] == model or x["label"].lower() == str(model).lower()), None)
        if not m:
            raise LpError("no %s model %r; models: %s" % (kind, model, ", ".join(x["id"] for x in ms)))
        return m
    m = next((x for x in ms if x["available"]), None)
    if not m:
        raise LpError("no %s model is available right now; try again later" % kind)
    return m


def _seconds(m, seconds):
    lo, hi = (m.get("seconds") or [4, 15])[:2]
    hi = min(hi, 15)
    s = int(seconds) if seconds else lo
    if not lo <= s <= hi:
        raise LpError("%s makes videos of %d to %d seconds" % (m["label"], lo, hi))
    return s


def estimate(kind, model=None, size=None, seconds=None, models=None):
    """What one result costs in credits, before anything starts. Nothing is charged."""
    ms = models if models is not None else media_models(kind)
    m = pick(ms, kind, model)
    if m.get("local_own"):
        from . import ownmedia
        out = {"kind": kind, "model": m["id"], "label": m["label"], "resolution": None, "units": 1, "per": "each", "credits_each": 0,
               "credits": 0, "own_key": True, "local_own": True, "available": True, "provider": m.get("provider"),
               "note": "runs on your own %s key straight from this computer: no LogicPacks credits" % ownmedia.label(m.get("provider") or "")}
        if kind == "video":
            out["seconds"] = ownmedia.seconds_for(ownmedia.find(m["id"]) or {}, seconds)
        return out
    res = size or m["default_resolution"]
    if res not in m["credits"]:
        raise LpError("%s takes --size %s" % (m["label"], " / ".join(m["resolutions"]) or "(none)"))
    units = _seconds(m, seconds) if kind == "video" and m["per"] == "second" else 1
    per = m["credits"][res]
    out = {"kind": kind, "model": m["id"], "label": m["label"], "resolution": res, "units": units, "per": m["per"],
           "credits_each": per, "credits": round(per * units, 3), "own_key": m["own"], "available": m["available"]}
    if kind == "video":
        out["seconds"] = units if m["per"] == "second" else _seconds(m, seconds)
    if m.get("payg_credits") and res in m["payg_credits"]:
        out["payg_credits"] = round(m["payg_credits"][res] * units, 3)
    if m["own"]:
        out["note"] = "runs on your own key: no LogicPacks credits"
    return out


def _check_day_limit(cost):
    """The day limit from `lp settings` (day_credits): a start that would go over it is refused here, before the gateway."""
    from . import settings
    if cost is not None:
        settings.check_day(cost, "this")


def _count(credits, own):
    if not own:
        from . import settings
        settings.add_spent(credits)


def _out_path(out, kind, ext):
    if out:
        return os.path.abspath(os.path.expanduser(out))
    return os.path.abspath("%s-%s.%s" % (kind, time.strftime("%Y%m%d-%H%M%S"), ext))


def _sniff(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if b[:3] == b"\xff\xd8\xff":
        return "jpg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"
    return "png"


def image(prompt, model=None, size=None, ratio=None, out=None, dry_run=False):
    """Make one picture and save it. dry_run: the estimate only. Returns {file, model, credits, ...}."""
    if not (prompt or "").strip():
        raise LpError("a prompt is needed: lp image \"what the picture shows\"")
    ms = media_models("image")
    est = estimate("image", model, size, None, ms)
    if dry_run:
        return dict(est, dry_run=True, charged=False)
    if est.get("local_own"):
        from . import ownmedia
        d = ownmedia.image(prompt, est["model"], ratio, out)
        return dict(d, resolution=None, estimated=False)
    _check_day_limit(est["credits"] if not est["own_key"] else None)
    ai = _ai()
    opts = {"pays": "own" if est["own_key"] else "credits"}
    if ratio:
        opts["aspect_ratio"] = ratio
    d = ai.image(prompt, est["model"], est["resolution"], **opts)
    charged = d.get("charged_usd")
    if d.get("b64_json"):
        raw = base64.b64decode(d["b64_json"])
    elif d.get("url"):
        raw = ai.fetch(d["url"], timeout=300)
    else:
        raise LpError("no picture came back (nothing more is charged for a retry with the same request)")
    path = _out_path(out, "image", _sniff(raw))
    with open(path, "wb") as f:
        f.write(raw)
    _count(_credits(charged) if charged is not None else est["credits"], est["own_key"])
    return {"file": path, "bytes": len(raw), "model": est["model"], "label": est["label"], "resolution": est["resolution"],
            "credits": _credits(charged) if charged is not None else est["credits"], "estimated": charged is None}


def video_start(prompt, model=None, seconds=None, size=None, ratio=None, dry_run=False):
    if not (prompt or "").strip():
        raise LpError("a prompt is needed: lp video \"what happens\"")
    ms = media_models("video")
    est = estimate("video", model, size, seconds, ms)
    if dry_run:
        return dict(est, dry_run=True, charged=False)
    if est.get("local_own"):
        from . import ownmedia
        return dict(ownmedia.video(prompt, est["model"], seconds, ratio, wait=False), resolution=None, estimated=False)
    _check_day_limit(est["credits"] if not est["own_key"] else None)
    d = _ai().video_start(prompt, est["model"], est["seconds"], est["resolution"], ratio, pays="own" if est["own_key"] else "credits")
    if not d.get("id"):
        raise LpError("the video job got no id")
    c = d.get("charged_usd")
    _count(_credits(c) if isinstance(c, (int, float)) else est["credits"], est["own_key"])
    return {"id": d["id"], "status": d.get("status") or "queued", "model": est["model"], "label": est["label"],
            "seconds": est["seconds"], "resolution": est["resolution"],
            "credits": _credits(c) if isinstance(c, (int, float)) else est["credits"], "estimated": not isinstance(c, (int, float))}


def _own_default(kind):
    """The model picked without --model is an own-key one (the gateway lists none for this kind right now)."""
    try:
        return bool(pick(media_models(kind), kind).get("local_own"))
    except LpError:
        return False


def video_status(vid):
    return _ai().video_state(vid)


def video_save(vid, out=None):
    raw = _ai().video_content(vid)
    path = _out_path(out, "video", "mp4")
    with open(path + ".part", "wb") as f:
        f.write(raw)
    os.replace(path + ".part", path)
    return {"id": vid, "file": path, "bytes": len(raw)}


def video(prompt, model=None, seconds=None, size=None, ratio=None, out=None, dry_run=False, wait=True, timeout=1800, on_progress=None):
    """Start a video; wait=True waits for it and saves it (videos take minutes)."""
    from . import ownmedia
    if ownmedia.is_own(model) or (not model and not dry_run and _own_default("video")):
        est = estimate("video", model, size, seconds)
        if est.get("local_own"):
            if dry_run:
                return dict(est, dry_run=True, charged=False)
            return dict(ownmedia.video(prompt, est["model"], seconds, ratio, out, wait=wait, timeout=timeout, on_progress=on_progress),
                        resolution=None, estimated=False)
    st = video_start(prompt, model, seconds, size, ratio, dry_run)
    if dry_run or not wait:
        return st
    t0, last = time.time(), None
    while time.time() - t0 < timeout:
        s = video_status(st["id"])
        state = s.get("status")
        if on_progress and (state, s.get("progress")) != last:
            on_progress(state, s.get("progress"))
            last = (state, s.get("progress"))
        if state == "completed":
            return dict(st, **video_save(st["id"], out), status="completed")
        if state == "failed":
            e = s.get("error")
            raise LpError("the video failed: %s" % ((e or {}).get("message") if isinstance(e, dict) else e or "no reason given"))
        time.sleep(5)
    return dict(st, status="still making", hint="lp video --status %s; then lp video --save %s -o file.mp4" % (st["id"], st["id"]))


# ------------------------------------------------------------------ CLI
def _print(a, d, text):
    if getattr(a, "json", False):
        print(json.dumps(d, indent=2))
    else:
        print(text)
    return 0


def _models_text(ms):
    lines = []
    for m in ms:
        pr = ("your own %s key" % m.get("provider") if m.get("local_own") else "your own key") if m["own"] else ", ".join("%s %s" % (r, m["credits"][r]) for r in m["resolutions"])
        lines.append("%-28s %-22s %s credits%s%s" % (m["id"], m["label"][:22], pr, " a second" if m["per"] == "second" else "",
                                                  "" if m["available"] else "  (not available now)"))
    return "\n".join(lines) or "no models open for your account"


def _est_text(e):
    if e.get("own_key"):
        return "%s (%s): runs on your own key, no LogicPacks credits. Nothing was made." % (e["label"], e["model"])
    what = "%d s at %s" % (e["seconds"], e["resolution"]) if e["kind"] == "video" else e["resolution"]
    return "%s (%s), %s: about %s credits. Nothing was made or charged (--dry-run)." % (e["label"], e["model"], what, e["credits"])


def cmd_image(a):
    if a.models:
        ms = media_models("image")
        return _print(a, {"models": ms}, _models_text(ms))
    if not a.prompt:
        raise LpError("lp image \"prompt\" [--model M] [--size 1K] [--ratio 1:1] [-o file.png] [--dry-run]")
    d = image(" ".join(a.prompt), a.model, a.size, a.ratio, a.output, a.dry_run)
    if a.dry_run:
        return _print(a, d, _est_text(d))
    return _print(a, d, "saved %s (%s, %s%s credits)" % (d["file"], d["label"], "about " if d["estimated"] else "", d["credits"]))


def cmd_video(a):
    if a.models:
        ms = media_models("video")
        return _print(a, {"models": ms}, _models_text(ms))
    if a.status:
        return _print(a, video_status(a.status), json.dumps(video_status(a.status)))
    if a.save:
        d = video_save(a.save, a.output)
        return _print(a, d, "saved %s" % d["file"])
    if not a.prompt:
        raise LpError("lp video \"prompt\" [--seconds 4] [--model M] [--size 480p] [-o file.mp4] [--dry-run] [--no-wait]")
    tty = sys.stderr.isatty() and not a.json

    def prog(state, p):
        if tty:
            sys.stderr.write("\r%s %s%%   " % (state, p if p is not None else "?"))
            sys.stderr.flush()
    d = video(" ".join(a.prompt), a.model, a.seconds, a.size, a.ratio, a.output, a.dry_run, wait=not a.no_wait, on_progress=prog)
    if tty and not a.dry_run:
        sys.stderr.write("\n")
    if a.dry_run:
        return _print(a, d, _est_text(d))
    if d.get("file"):
        return _print(a, d, "saved %s (%s, %d s, %s%s credits)" % (d["file"], d["label"], d["seconds"], "about " if d["estimated"] else "", d["credits"]))
    return _print(a, d, "video %s is %s (%s%s credits). Check: lp video --status %s" % (d["id"], d["status"], "about " if d["estimated"] else "",
                                                                                     d["credits"], d["id"]))


def add_parsers(sub):
    x = sub.add_parser("image", help="make a picture with Creative Studio's models: image \"prompt\" [--model] [--size] [-o file] [--dry-run]")
    x.add_argument("prompt", nargs="*")
    x.add_argument("--model", "-m", help="a model id or name (default: the cheapest, as in Studio; lp image --models)")
    x.add_argument("--size", help="resolution, e.g. 1K or 2K (each model lists its own)")
    x.add_argument("--ratio", help="aspect ratio, e.g. 1:1, 16:9, 9:16")
    x.add_argument("-o", "--output", help="file to save (default ./image-<time>.png)")
    x.add_argument("--dry-run", action="store_true", help="show the price in credits; nothing is made or charged")
    x.add_argument("--models", action="store_true", help="list image models with their credits")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_image)
    x = sub.add_parser("video", help="make a video with Creative Studio's models: video \"prompt\" [--seconds] [--model] [-o file] [--dry-run]")
    x.add_argument("prompt", nargs="*")
    x.add_argument("--seconds", "-s", type=int, help="length (default: the model's shortest)")
    x.add_argument("--model", "-m", help="a model id or name (default: the cheapest, as in Studio; lp video --models)")
    x.add_argument("--size", help="resolution, e.g. 480p or 720p")
    x.add_argument("--ratio", help="aspect ratio, e.g. 16:9, 9:16, 1:1")
    x.add_argument("-o", "--output", help="file to save (default ./video-<time>.mp4)")
    x.add_argument("--dry-run", action="store_true", help="show the price in credits; nothing is made or charged")
    x.add_argument("--no-wait", action="store_true", help="start it and print its id (videos take minutes)")
    x.add_argument("--status", metavar="ID", help="where a started video is")
    x.add_argument("--save", metavar="ID", help="save a finished video (with -o)")
    x.add_argument("--models", action="store_true", help="list video models with their credits")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_video)
