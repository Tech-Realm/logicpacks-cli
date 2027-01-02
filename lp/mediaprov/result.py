"""ONE result shape for every lp/mediaprov provider: MediaResult, built by normalize() (one normalizer per provider).

registry.generate() runs an adapter, contract.result_from() saves its files, then normalize() turns that into a
MediaResult and generate() returns MediaResult.to_dict(). Every model (all 32 in models.json) answers with exactly the
same keys, whatever the provider sent back:

    MediaResult
      kind       "image" | "video"
      files      [MediaFile(path, mime, w, h, duration, bytes, kind, url)]
                 w/h/duration are READ FROM THE SAVED FILE (PNG, JPEG, WebP, GIF, SVG, MP4/MOV headers); when the file
                 says nothing, the provider's own hint (requested size, its meta, the video length it reports) fills
                 in; otherwise None. duration is None for images.
      model      "own:<provider>/<model>" or "local:<server>[/<checkpoint>]"
      provider   adapter id (bfl, ideogram, kling, localgen, luma, minimax, recraft, runway, stability)
      cost_hint  {"route", "billed_by", "credits", "usd", "unit", "quantity", "note"}: who bills this and for what.
                 Own keys bill your own provider account (usd None: we do not guess provider prices); local is free.
      job_id     the provider's job id as a string, or None
      raw_ref    the provider-specific rest of the answer (job detail, signed URLs, meta), JSON-safe, scrubbed, no bytes

to_dict() keeps the older keys too (ok, route, credits, job, job_detail, elapsed_s) so nothing that reads the
round-1 contract breaks. KEYS / FILE_KEYS are the exact key sets. Stdlib only; never holds a key.
"""
import dataclasses
import os
import re
import struct

from . import contract

KEYS = ("ok", "provider", "model", "kind", "route", "files", "job", "job_id", "job_detail", "credits", "cost_hint",
        "raw_ref", "elapsed_s")
FILE_KEYS = ("path", "mime", "kind", "bytes", "w", "h", "duration", "url")
COST_KEYS = ("route", "billed_by", "credits", "usd", "unit", "quantity", "note")


# ------------------------------------------------------------------ the shape
@dataclasses.dataclass
class MediaFile:
    path: str
    mime: str
    kind: str
    bytes: int
    w: int = None
    h: int = None
    duration: float = None
    url: str = None

    def to_dict(self):
        return {k: getattr(self, k) for k in FILE_KEYS}


@dataclasses.dataclass
class MediaResult:
    kind: str
    files: list
    model: str
    provider: str
    cost_hint: dict
    job_id: str = None
    raw_ref: dict = dataclasses.field(default_factory=dict)
    route: str = "own"
    credits: int = 0
    job_detail: dict = None
    elapsed_s: float = None

    def to_dict(self):
        return {"ok": True, "provider": self.provider, "model": self.model, "kind": self.kind, "route": self.route,
                "files": [f.to_dict() for f in self.files], "job": self.job_id, "job_id": self.job_id,
                "job_detail": self.job_detail, "credits": self.credits, "cost_hint": dict(self.cost_hint),
                "raw_ref": self.raw_ref, "elapsed_s": self.elapsed_s}

    @classmethod
    def from_dict(cls, d):
        """A MediaResult from to_dict()'s output (or any dict with its keys), e.g. read back from `--json`."""
        files = [MediaFile(**{k: f.get(k) for k in FILE_KEYS}) for f in d.get("files") or []]
        return cls(kind=d["kind"], files=files, model=d["model"], provider=d["provider"],
                   cost_hint=dict(d.get("cost_hint") or {}), job_id=d.get("job_id", d.get("job")),
                   raw_ref=d.get("raw_ref") or {}, route=d.get("route") or "own", credits=d.get("credits") or 0,
                   job_detail=d.get("job_detail"), elapsed_s=d.get("elapsed_s"))


# ------------------------------------------------------------------ reading sizes out of files
def _png(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n" and b[12:16] == b"IHDR" and len(b) >= 24:
        return struct.unpack(">II", b[16:24])
    return None


def _gif(b):
    if b[:6] in (b"GIF87a", b"GIF89a") and len(b) >= 10:
        return struct.unpack("<HH", b[6:10])
    return None


def _webp(b):
    if not (b[:4] == b"RIFF" and b[8:12] == b"WEBP") or len(b) < 30:
        return None
    t = b[12:16]
    if t == b"VP8X":
        return (1 + int.from_bytes(b[24:27], "little"), 1 + int.from_bytes(b[27:30], "little"))
    if t == b"VP8 " and b[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", b[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if t == b"VP8L" and b[20:21] == b"\x2f":
        v = int.from_bytes(b[21:25], "little")
        return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1
    return None


def _jpeg(b):
    if b[:3] != b"\xff\xd8\xff":
        return None
    i = 2
    while i + 9 < len(b):
        if b[i] != 0xFF:
            i += 1
            continue
        marker = b[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        if marker == 0xD9:
            return None
        seg = struct.unpack(">H", b[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h, w = struct.unpack(">HH", b[i + 5:i + 9])
            return w, h
        i += 2 + seg
    return None


_SVG_NUM = r"\s*=\s*[\"']\s*([0-9.]+)\s*(?:px)?\s*[\"']"


def _svg(b):
    s = b[:8192].decode("utf-8", "replace")
    m = re.search(r"<svg\b[^>]*>", s, re.S)
    if not m:
        return None
    tag = m.group(0)
    w, h = re.search(r"\swidth" + _SVG_NUM, tag), re.search(r"\sheight" + _SVG_NUM, tag)
    if w and h:
        return int(float(w.group(1))), int(float(h.group(1)))
    vb = re.search(r"viewBox\s*=\s*[\"']\s*[-0-9.]+[\s,]+[-0-9.]+[\s,]+([0-9.]+)[\s,]+([0-9.]+)", tag)
    if vb:
        return int(float(vb.group(1))), int(float(vb.group(2)))
    return None


_MP4_MAX_BOX = 64 * 1024 * 1024          # a moov bigger than this is not read (sizes then come from the hints)


def _boxes(f, start, end):
    """(type, payload start, payload end) of the ISO-BMFF boxes between start and end, without reading payloads."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        head = f.read(8)
        if len(head) < 8:
            return
        size, typ = struct.unpack(">I4s", head)
        hdr = 8
        if size == 1:
            big = f.read(8)
            if len(big) < 8:
                return
            size, hdr = struct.unpack(">Q", big)[0], 16
        elif size == 0:
            size = end - pos
        if size < hdr:
            return
        yield typ, pos + hdr, min(pos + size, end)
        pos += size


def _mp4(f, length):
    """(w, h, seconds) from moov/mvhd + the first trak/tkhd with a picture size, or None."""
    f.seek(4)
    if f.read(4) != b"ftyp":
        return None
    for typ, a, z in _boxes(f, 0, length):
        if typ != b"moov":
            continue
        if z - a > _MP4_MAX_BOX:
            return None
        f.seek(a)
        moov = f.read(z - a)
        return _moov(moov)
    return None


def _moov(moov):
    import io
    f = io.BytesIO(moov)
    secs, w, h = None, None, None
    for typ, a, z in _boxes(f, 0, len(moov)):
        if typ == b"mvhd" and z - a >= 20:
            v = moov[a]
            if v == 1 and z - a >= 32:
                scale, dur = struct.unpack(">IQ", moov[a + 20:a + 32])
            else:
                scale, dur = struct.unpack(">II", moov[a + 12:a + 20])
            if scale and dur and dur != 0xFFFFFFFF:
                secs = round(dur / float(scale), 3)
        elif typ == b"trak" and w is None:
            for t2, a2, z2 in _boxes(f, a, z):
                if t2 == b"tkhd":
                    off = a2 + (88 if moov[a2] == 1 else 76)
                    if off + 8 <= z2:
                        tw, th = struct.unpack(">II", moov[off:off + 8])
                        if tw >> 16 and th >> 16:
                            w, h = tw >> 16, th >> 16
    if secs is None and w is None:
        return None
    return w, h, secs


def probe(path, mime=None):
    """(w, h, duration) read from the file's own header; each None when the file does not say. Never raises."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(65536)
            if head[4:8] == b"ftyp":
                got = _mp4(f, size)
                return got if got else (None, None, None)
        for fn in (_png, _gif, _webp, _jpeg, _svg):
            wh = fn(head)
            if wh and wh[0] and wh[1]:
                return int(wh[0]), int(wh[1]), None
    except (OSError, ValueError, struct.error, IndexError):
        pass
    return None, None, None


# ------------------------------------------------------------------ small helpers for the normalizers
def _wh_of(v):
    """(w, h) from "1024x768", "1280:720", "1024*1024" or a (w, h) pair; None otherwise."""
    if isinstance(v, (list, tuple)) and len(v) == 2:
        try:
            w, h = int(v[0]), int(v[1])
            return (w, h) if w > 0 and h > 0 else None
        except (TypeError, ValueError):
            return None
    m = re.match(r"^\s*(\d{2,5})\s*[x:*]\s*(\d{2,5})\s*$", str(v or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _secs(v):
    """Seconds from 5, "5", "5s", "5.0"; None otherwise."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*s?\s*$", str(v))
    return float(m.group(1)) if m and float(m.group(1)) > 0 else None


def _pos_int(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _no_bytes(obj):
    """obj without bytes values (they are never part of raw_ref)."""
    if isinstance(obj, dict):
        return {k: _no_bytes(v) for k, v in obj.items() if not isinstance(v, (bytes, bytearray))}
    if isinstance(obj, (list, tuple)):
        return [_no_bytes(v) for v in obj if not isinstance(v, (bytes, bytearray))]
    return obj


def _raw_rest(raw, drop=("files",)):
    return {k: v for k, v in (raw or {}).items() if k not in drop}


# ------------------------------------------------------------------ one normalizer per provider
# Each takes (raw, base, opts) where raw is what the adapter returned, base is contract.result_from()'s dict and opts
# the options the adapter got. It returns {"files": [hint per base file], "raw_ref": {...}, "quantity": n?}; a hint is
# {"w", "h", "duration"} (any may be missing) and is used only where the saved file itself says nothing.
def _per_file(base, hint):
    return [dict(hint) for _ in base["files"]]


def _norm_bfl(raw, base, opts):
    wh = (_pos_int(opts.get("width")), _pos_int(opts.get("height")))
    hint = {"w": wh[0], "h": wh[1]} if all(wh) else {}
    return {"files": _per_file(base, hint), "raw_ref": {"urls": list(raw.get("urls") or [])}}


def _norm_ideogram(raw, base, opts):
    job = raw.get("job") if isinstance(raw.get("job"), dict) else {}
    items = [m for m in (job.get("items") or []) if isinstance(m, dict) and m.get("safe") is not False]
    hints = []
    for i, _f in enumerate(base["files"]):
        wh = _wh_of(items[i].get("resolution")) if i < len(items) else None
        hints.append({"w": wh[0], "h": wh[1]} if wh else {})
    held = sum(1 for m in (job.get("items") or []) if isinstance(m, dict) and m.get("safe") is False)
    ref = {"job": job}
    if held:
        ref["held_back"] = held                            # images Ideogram kept back as unsafe
    return {"files": hints, "raw_ref": ref}


def _norm_kling(raw, base, opts):
    job = raw.get("job") if isinstance(raw.get("job"), dict) else {}
    rfiles = [f for f in raw.get("files") or [] if isinstance(f, dict)]
    hints = []
    for i, _f in enumerate(base["files"]):
        d = _secs(rfiles[i].get("duration")) if i < len(rfiles) else None
        hints.append({"duration": d or _secs(job.get("duration"))})
    ref = {"job": {k: v for k, v in job.items() if k != "status_url"}}
    return {"files": hints, "raw_ref": ref}


def _norm_localgen(raw, base, opts):
    hint = {"w": _pos_int(raw.get("width")), "h": _pos_int(raw.get("height")), "duration": _secs(opts.get("seconds"))}
    return {"files": _per_file(base, hint),
            "raw_ref": {k: raw.get(k) for k in ("server", "url", "seed") if raw.get(k) is not None}}


def _norm_luma(raw, base, opts):
    return {"files": _per_file(base, {"duration": _secs(opts.get("duration"))}), "raw_ref": _raw_rest(raw, (
        "files", "provider", "model", "kind"))}


def _norm_minimax(raw, base, opts):
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    hint = {"w": _pos_int(meta.get("width")), "h": _pos_int(meta.get("height")), "duration": _secs(opts.get("seconds"))}
    return {"files": _per_file(base, hint), "raw_ref": {"meta": meta, "status": raw.get("status")}}


def _norm_recraft(raw, base, opts):
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    wh = _wh_of(meta.get("size"))
    ref = {"meta": meta, "image_ids": [x for x in str(raw.get("job") or "").split(",") if x]}
    untrusted = [i for i, f in enumerate(raw.get("files") or []) if isinstance(f, dict) and f.get("untrusted")]
    if untrusted:
        ref["untrusted"] = untrusted                       # SVGs: open them as files, never inline in a page
    return {"files": _per_file(base, {"w": wh[0], "h": wh[1]} if wh else {}), "raw_ref": ref}


def _norm_runway(raw, base, opts):
    wh = _wh_of(opts.get("ratio"))
    hint = {"w": wh[0], "h": wh[1]} if wh else {}
    hint["duration"] = _secs(opts.get("duration"))
    return {"files": _per_file(base, hint), "raw_ref": {"status": raw.get("status")}}


def _norm_stability(raw, base, opts):
    return {"files": _per_file(base, {}),
            "raw_ref": {"request_ids": [x for x in str(raw.get("job") or "").split(",") if x]}}


NORMALIZERS = {"bfl": _norm_bfl, "ideogram": _norm_ideogram, "kling": _norm_kling, "localgen": _norm_localgen,
               "luma": _norm_luma, "minimax": _norm_minimax, "recraft": _norm_recraft, "runway": _norm_runway,
               "stability": _norm_stability}


def _generic(raw, base, opts):
    return {"files": _per_file(base, {}), "raw_ref": _raw_rest(raw)}


# ------------------------------------------------------------------ the one entry point
def cost_hint(provider, kind, files, label=None, local=False, quantity=None):
    """Who bills this call and for what, without guessing a price. LogicPacks credits are never used here."""
    if kind == "video":
        secs = [f.duration for f in files if f.duration]
        unit, q = "second", quantity if quantity is not None else (round(sum(secs), 3) if secs else None)
    else:
        unit, q = "image", quantity if quantity is not None else len(files)
    if local:
        return {"route": "local", "billed_by": "this computer", "credits": 0, "usd": 0.0, "unit": unit, "quantity": q,
                "note": "made on this computer: no charge"}
    who = label or provider
    return {"route": "own", "billed_by": who, "credits": 0, "usd": None, "unit": unit, "quantity": q,
            "note": "billed to your own %s account at its prices; no LogicPacks credits used" % who}


def normalize(provider, raw, base, opts=None, label=None, secrets=(), local=None):
    """The adapter's raw answer + contract.result_from()'s base dict -> MediaResult (the one shape)."""
    raw = raw if isinstance(raw, dict) else {}
    opts = dict(opts or {})
    fn = NORMALIZERS.get(provider, _generic)
    try:
        got = fn(raw, base, opts) or {}
    except Exception:                                      # a hint is never worth failing a finished job over
        got = {}
    hints = list(got.get("files") or [])
    files = []
    for i, f in enumerate(base["files"]):
        hint = hints[i] if i < len(hints) and isinstance(hints[i], dict) else {}
        w, h, dur = probe(f["path"], f.get("mime"))
        if not (w and h):
            w, h = _pos_int(hint.get("w")), _pos_int(hint.get("h"))
            if not (w and h):
                w = h = None
        if f["kind"] == "video":
            dur = dur or _secs(hint.get("duration"))
        else:
            dur = None
        files.append(MediaFile(path=f["path"], mime=f["mime"], kind=f["kind"], bytes=int(f["bytes"]), w=w, h=h,
                               duration=dur, url=f.get("url")))
    if local is None:
        local = provider == "localgen"
    ref = got.get("raw_ref") if isinstance(got.get("raw_ref"), dict) else {}
    ref = contract.scrub_obj(_no_bytes(ref), list(secrets))
    job_detail = base.get("job_detail") if isinstance(base.get("job_detail"), dict) else None
    kinds = {f.kind for f in files}
    kind = kinds.pop() if len(kinds) == 1 else base["kind"]          # a ComfyUI video workflow on an image entry
    return MediaResult(kind=kind, files=files, model=base["model"], provider=base["provider"],
                       cost_hint=cost_hint(provider, kind, files, label=label, local=local,
                                           quantity=got.get("quantity")),
                       job_id=base.get("job"), raw_ref=ref, route=base.get("route", "own"),
                       credits=0, job_detail=job_detail, elapsed_s=base.get("elapsed_s"))
